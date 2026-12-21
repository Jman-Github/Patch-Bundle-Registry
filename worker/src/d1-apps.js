import {CatalogError, canonicalBundleType, mayHaveInternalPatches, packageQueryMatcher, selectRows} from "../../shared/catalog.js";
import {bundleFamilyColumn, catalogIdColumn} from "./d1-catalog.js";
import {latestReleaseIds} from "../../shared/site.js";

// One completed public list per binding. Never share a pending D1 request
// between Worker invocations or retain an unbounded set of searches.
const appLists = new WeakMap();

function matchesTerms(row, terms) {
  if (!terms.length) return true;
  const text = (row.app_name + " " + row.package_name).toLowerCase();
  return terms.every(term => text.includes(term));
}

// Every cached substring must be implied by at least one requested term.
function covers(cached, terms) {
  return cached.terms.every(old => terms.some(term => term.includes(old)));
}

// App browsing reads filtered D1 relationships, never the full R2 bundle/app indexes.
export async function browseApps(catalog, params, args, packageName = null, bundlesOnly = false, summaryOrigin) {
  const release = params.get("release") ?? "all";
  if (!["all","latest","release","prerelease"].includes(release))
    throw new CatalogError("release must be all, latest, release, or prerelease");
  const q = params.get("q") ?? "", packageQuery = params.get("package") ?? "", version = params.get("app_version") ?? "";
  if ([q,packageQuery,version].some(value=>value.length>512)) throw new CatalogError("Search text too long");
  const bindings = [];
  let filter = catalog.visible("a") + " AND " + catalog.visible("b") + " AND " + catalog.visible("s") +
    " AND json_extract(s.data,'$.enabled')=1"+
    " AND COALESCE(json_extract(b.data,'$.availability'),'available')<>'unavailable'";
  const equal = (expression,value) => {filter+=" AND "+expression+"=?";bindings.push(value);};
  if (packageName !== null) equal("a.record_key",packageName);
  for (const field of ["ecosystem","version","metadata_status"]) if (params.has(field))
    equal("json_extract(b.data,'$."+field+"')",params.get(field));
  if (params.has("bundle_type")) equal(bundleFamilyColumn("b"),canonicalBundleType(params.get("bundle_type")));
  if (params.get("include_unverified") !== "true") equal("json_extract(b.data,'$.metadata_status')","verified");
  const source = params.get("source") ?? params.get("source_url");
  const terms = [...new Set(q.toLowerCase().trim().split(/\s+/).filter(Boolean))];
  const channel = params.has("channel") ?
    {any:"latest",latest:"latest",stable:"stable",prerelease:"dev",dev:"dev"}[params.get("channel").trim().toLowerCase()] : null;
  let listKey, keyLength, legacy, sourceIds;
  if (packageName === null && !bundlesOnly && !packageQuery.trim() && summaryOrigin !== undefined) {
    // Key the remaining selectors by input, before expanding latest and source
    // IDs. Only a successful, validated public query can populate this entry.
    const key = JSON.stringify([catalog.manifest.generation,catalog.seq,summaryOrigin,
      filter,bindings,release,source !== null,channel,version]);
    // Keep the original key budget, including the comma before the terms.
    keyLength = key.length + 1 + JSON.stringify(terms).length;
    if ((channel === null || typeof channel === "string") && keyLength + (source?.length ?? 0) <= 8192) {
      listKey = key;
      const cached = appLists.get(catalog.env.DB);
      if (cached?.key === key && cached.archive === catalog.env.ARCHIVE && covers(cached,terms)) {
        legacy = await catalog.legacyAppIndex();
        if (!legacy) {
          // Different aliases can resolve to the same exact SQL binding.
          sourceIds = source === cached.source ? cached.sourceIds : JSON.stringify(await catalog.sourceIds(source));
          if (sourceIds === cached.sourceIds && keyLength + (source?.length ?? 0) + (sourceIds?.length ?? 0) <= 8192) {
            const rows = terms.length === cached.terms.length && terms.every(term => cached.terms.includes(term))
              ? cached.rows : cached.rows.filter(row => matchesTerms(row,terms));
            const page = selectRows(rows,args);
            if (source !== null && cached.keyLength + source.length + sourceIds.length <= 8192) cached.source = source;
            return page;
          }
        }
      }
    }
  }
  if (release === "latest") {
    const fields=["catalog_id","source_id","created_at","channels","is_latest"];
    const projection="json_object("+fields.map(field=>"'"+field+"',json_extract(data,'$."+field+"')").join(",")+")";
    const candidates=(await catalog.db.prepare("SELECT "+projection+" AS data FROM catalog_records n WHERE kind='bundle' AND "+
      catalog.visible("n")+" AND json_extract(data,'$.is_latest')=1 ORDER BY record_key").all()).results
      .map(item=>{const row=JSON.parse(item.data);return {...row,id:row.catalog_id};});
    filter+=" AND b.record_key IN (SELECT value FROM json_each(?))";
    bindings.push(JSON.stringify([...latestReleaseIds(candidates)]));
  }
  if (release === "release" || release === "prerelease") equal("json_extract(b.data,'$.is_prerelease')",Number(release==="prerelease"));
  if (source !== null) {
    filter+=" AND json_extract(b.data,'$.source_fk') IN (SELECT value FROM json_each(?))";
    sourceIds ??= JSON.stringify(await catalog.sourceIds(source));
    bindings.push(sourceIds);
  }
  if (params.has("channel")) {
    if (typeof channel!=="string") throw new CatalogError("Invalid channel");
    filter+=" AND EXISTS(SELECT 1 FROM json_each(b.data,'$.channels') WHERE value=?)";bindings.push(channel);
  }
  if (version) {
    filter+=" AND (json_extract(ref.value,'$.unrestricted')=1 OR EXISTS("+
      "SELECT 1 FROM json_each(ref.value,'$.versions') WHERE value=?))";bindings.push(version);
  }
  const asciiTerms = terms.filter(item => /^[\x00-\x7f]*$/.test(item)).slice(0, 16);
  const appText = "COALESCE(json_extract(a.data,'$.app_name'),'')||' '||json_extract(a.data,'$.package_name')";
  if (terms.length) {
    // GLOB stops at NUL. Keep those candidates for exact JS matching, even
    // when the only non-ASCII character follows the NUL in an app name.
    const exact = asciiTerms.map(() => "instr(lower(" + appText + "),?)>0").join(" AND ");
    filter += " AND (" + (exact ? "(" + exact + ") OR " : "") + appText +
      " GLOB '*[^ -~]*' OR instr(json_extract(a.data,'$.app_name'),char(0))>0)";
    bindings.push(...asciiTerms);
  }
  // SQL lower() is ASCII-only. Version matching below uses exact JS semantics
  // through a bounded projection whenever a package/version query is supplied.
  legacy ??= await catalog.legacyAppIndex();
  const links = "SELECT a.record_key AS app_key,json_extract(a.data,'$.package_name') AS package_name,"+
    "json_extract(a.data,'$.app_name') AS app_name,json_extract(a.data,'$.icon_url') AS icon_url,"+
    "json_extract(a.data,'$.metadata_source') AS metadata_source,ref.value AS reference,"+
    (legacy ? "json_extract(b.data,'$.bundle_type') AS bundle_type," : "")+
    "json_extract(b.data,'$.source_id') AS source_id,json_extract(b.data,'$.metadata_status') AS metadata_status "+
    // Keep json_each before its keyed joins: reordering b before ref scans every
    // bundle for every app and times out once the historical catalog grows.
    "FROM catalog_records a CROSS JOIN json_each(a.data,'$.bundles') ref "+
    "CROSS JOIN catalog_records b ON b.kind='bundle' AND b.record_key=json_extract(ref.value,'$.bundle_id') "+
    "CROSS JOIN catalog_records s ON s.kind='source' AND s.record_key=json_extract(b.data,'$.source_id') "+
    "WHERE a.kind='app' AND "+filter;
  const matchesPackage = packageQueryMatcher(packageQuery);
  let summaries;
  if (legacy || packageQuery.trim() || bundlesOnly) {
    const rows=(await catalog.db.prepare("WITH links AS ("+links+") SELECT * FROM links ORDER BY app_key")
      .bind(...bindings).all()).results;
    const candidates = new Map();
    const matches = (row, ref) => matchesPackage(row.package_name, row.app_name, ref.versions ?? [], ref.unrestricted);
    // Legacy references are a superset. Narrow the patch lookup first, then
    // recheck both selectors after removing internal versions and wildcards.
    for (const row of rows) {
      row.reference = JSON.parse(row.reference);
      if (legacy && mayHaveInternalPatches(row.bundle_type) && matches(row, row.reference) &&
          matchesTerms(row,terms)) {
        const id = row.reference.bundle_id;
        candidates.set(id, {id, bundle_type: row.bundle_type});
      }
    }
    const verified = await catalog.bundleInventory([...candidates.values()]);
    const grouped=new Map();
    for (const row of rows) {
      const prior = row.reference, apps = verified.get(prior.bundle_id)?.apps;
      const reference = apps ? apps.get(row.package_name) : prior;
      if (!reference || !matches(row, reference) ||
          (version && !reference.unrestricted && !reference.versions.includes(version))) continue;
      if (!grouped.has(row.app_key)) grouped.set(row.app_key,{...row,references:[]});
      grouped.get(row.app_key).references.push({...reference,source_id:row.source_id,metadata_status:row.metadata_status});
    }
    summaries=[...grouped.values()].map(row=>({...row,
      bundle_count:row.references.length, source_count:new Set(row.references.map(r=>r.source_id)).size,
      patch_count:row.references.some(r=>r.compatibility_unknown)?null:row.references.reduce((n,r)=>n+r.patch_count,0),
      versions:[...new Set(row.references.flatMap(r=>r.versions))].sort(), unrestricted:row.references.some(r=>r.unrestricted)}));
  } else {
    // Expand each reference's versions once. The first element (or the empty
    // LEFT JOIN row) contributes the bundle and patch counts exactly once.
    const oncePerBundle = " FILTER (WHERE v.key=0 OR v.key IS NULL)";
    const sql="WITH links AS ("+links+") SELECT app_key,package_name,app_name,icon_url,metadata_source,"+
      "COUNT(*)"+oncePerBundle+" AS bundle_count,COUNT(DISTINCT source_id)"+oncePerBundle+" AS source_count,"+
      "CASE WHEN MAX(COALESCE(json_extract(reference,'$.compatibility_unknown'),0))"+oncePerBundle+" THEN NULL "+
      "ELSE SUM(json_extract(reference,'$.patch_count'))"+oncePerBundle+" END AS patch_count,"+
      "MAX(COALESCE(json_extract(reference,'$.unrestricted'),0))"+oncePerBundle+" AS unrestricted,"+
      "json_group_array(DISTINCT v.value) FILTER (WHERE v.type IS NOT NULL) AS versions "+
      "FROM links LEFT JOIN json_each(reference,'$.versions') v ON TRUE GROUP BY app_key";
    const {results} = await catalog.db.prepare(sql).bind(...bindings).all();
    summaries=results.map(row=>({...row,versions:JSON.parse(row.versions).sort(),unrestricted:Boolean(row.unrestricted)}));
  }
  summaries=summaries.filter(row=>/^[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z0-9_]+)+$/.test(row.package_name) &&
    matchesTerms(row,terms))
    .sort((a,b)=>a.app_name.localeCompare(b.app_name)||a.package_name.localeCompare(b.package_name));
  const clean=row=>{const {app_key,reference,references,source_id,metadata_status,bundle_type,...rest}=row;return rest;};
  if (packageName !== null) {
    const app=summaries[0];
    if (!app) throw new CatalogError("App not found",404);
    if (!bundlesOnly) return {...clean(app),bundles_url:"/apps/"+encodeURIComponent(packageName)+"/bundles",
      patches_url:"/apps/"+encodeURIComponent(packageName)+"/patches"};
    const references=new Map(app.references.map(row=>[row.bundle_id,row]));
    const ids=[...references.keys()];
    // Sort only scalar release fields, and fetch complete records for the selected page.
    const fields=["catalog_id","version","created_at","patch_count"];
    const projection="json_object("+fields.map(field=>"'"+field+"',json_extract(data,'$."+field+"')").join(",")+")";
    const candidates=(await catalog.db.prepare("SELECT "+projection+" AS data FROM catalog_records b WHERE kind='bundle' AND "+
      catalog.visible("b")+" AND "+catalogIdColumn("bundle","b")+" IN (SELECT value FROM json_each(?))")
      .bind(JSON.stringify(ids)).all()).results.map(item=>{const row=JSON.parse(item.data);return {...row,id:row.catalog_id};});
    const page=selectRows(candidates.map(row=>catalog.checkedBundle(row)),args);
    // Hydrate the selected page with one bundle batch and one source batch.
    const bundles=await catalog.hydratedBundles(page.data.map(row=>row.id));
    page.data=page.data.map(row=>{
      const bundle=bundles.get(row.id);
      if (!bundle) throw new CatalogError("Bundle not found",503);
      const {source_id,...compatibility}=references.get(row.id);
      return {...bundle,app_compatibility:compatibility};
    });
    return page;
  }
  const rows = summaries.map(clean);
  const page = selectRows(rows,args);
  if (!legacy && listKey && rows.length <= 5000 &&
      keyLength + (source?.length ?? 0) + (sourceIds?.length ?? 0) <= 8192 &&
      // SQL coalesces null names, unlike JS string concatenation.
      rows.every(row => typeof row.app_name === "string")) {
    // A broader request may have completed while this query was running.
    const current = appLists.get(catalog.env.DB);
    if (current?.key === listKey && current.archive === catalog.env.ARCHIVE &&
        current.sourceIds === sourceIds && covers(current,terms)) return page;
    const json = JSON.stringify(rows), maxBytes = 1024 * 1024;
    // Each UTF-16 code unit encodes to at most three UTF-8 bytes.
    if (json.length * 3 <= maxBytes || (json.length <= maxBytes && new TextEncoder().encode(json).length <= maxBytes))
      appLists.set(catalog.env.DB,{key:listKey,keyLength,terms,source,sourceIds,archive:catalog.env.ARCHIVE,rows});
  }
  return page;
}
