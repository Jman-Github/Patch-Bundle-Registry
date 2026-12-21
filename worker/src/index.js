import {readArchive, failureCode, routeGroup} from "./availability.js";
import {currentD1Advice, d1Failure, PROBE_RETRY_AFTER_SECONDS} from "./d1-guard.js";
import {archiveId, beginBrowse, browseState, endBrowse, followBrowse, remember, staleBrowse} from "./browse-cache.js";
import { browseApps } from "./d1-apps.js";
import site from "../../config/site.json" with { type: "json" };
import { D1Catalog, readCatalogDocument } from "./d1-catalog.js";
import { Catalog, CatalogError, bundleImages, canonicalBundleType, catalogOrigins, checkPatchShardCount,
  compareReleaseDates, isPublicPatch, isReseamBundleType, normalizeSource, packagePages, pagination, selectRows } from "../../shared/catalog.js";
import { appBundleIds, filterApps } from "../../shared/apps.js";
import { latestReleaseIds } from "../../shared/site.js";
import { getDirectiveValues, GraphQLIncludeDirective, GraphQLSkipDirective } from "graphql";
import { prepareGraphQL, runGraphQL, withPostgresLocale } from "./graphql.js";
import { openapi } from "./openapi.js";
import { liveJobs, mergeJobs } from "./jobs.js";
import { gitHosts } from "../../shared/hosts.js";
export { RefreshStatus } from "./jobs.js";
export { CatalogSubscriptions } from "./subscriptions.js";

const MAX_RESPONSE = 2 * 1024 * 1024;
const CATALOG_CACHE_CONTROL = "public, max-age=60";
const encoder = new TextEncoder();

async function sha256Hex(bytes) {
  const digest = new Uint8Array(await crypto.subtle.digest("SHA-256", bytes));
  return Array.from(digest, byte => byte.toString(16).padStart(2, "0")).join("");
}
async function limitedText(response, maximum) {
  if (+response.headers.get("content-length") > maximum)
    throw new CatalogError("Payload exceeds size limit", 413);
  const reader = response.body?.getReader();
  if (!reader) return "";
  let length = 0;
  const chunks = [];
  try {
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      length += value.length;
      if (length > maximum) throw new CatalogError("Payload exceeds size limit", 413);
      chunks.push(value);
    }
  } finally {
    await reader.cancel();
  }
  const bytes = new Uint8Array(length);
  let offset = 0;
  for (const chunk of chunks) { bytes.set(chunk, offset); offset += chunk.length; }
  return new TextDecoder().decode(bytes);
}
function allowedCorsOrigin(request, env) {
  const origin = request.headers.get("Origin");
  const allowed = (env.CORS_ORIGINS ?? site.website).split(",").map(s => s.trim());
  return origin && allowed.includes(origin) ? origin : null;
}
function corsHeaders(request, env) {
  const origin = allowedCorsOrigin(request, env);
  const headers = { "Vary": "Origin", "Access-Control-Expose-Headers": "ETag, X-Catalog-Generation, X-Catalog-Stale, Retry-After" };
  if (origin) headers["Access-Control-Allow-Origin"] = origin;
  return headers;
}
function matchesEtag(request, etag) {
  if (!["GET", "HEAD"].includes(request.method)) return false;
  const condition = request.headers.get("If-None-Match");
  if (!condition || !etag) return false;
  if (condition.trim() === "*") return true;
  // If-None-Match uses weak comparison; proxies can weaken tags on compression.
  const opaque = tag => tag.replace(/^W\//, "");
  const tags = condition.match(/(?:W\/)?"[\x21\x23-\x7e\x80-\xff]*"/g) ?? [];
  return tags.some(tag => opaque(tag) === opaque(etag));
}
async function jsonResponse(request, env, data, status, generation, cacheable = true, save) {
  const body = JSON.stringify(data);
  const prefix = generation ?? "";
  const prefixBytes = prefix.length ? encoder.encode(prefix).length : 0;
  let bytes = encoder.encode(prefix + body);
  if (bytes.length - prefixBytes > MAX_RESPONSE) {
    status = 422;
    bytes = encoder.encode(prefix + JSON.stringify({
      error: "Response too large; reduce the query limit", code: "response_too_large"
    }));
    cacheable = false;
  }
  const headers = { ...corsHeaders(request, env), "Content-Type": "application/json; charset=utf-8",
    "X-Content-Type-Options": "nosniff",
    "Cache-Control": cacheable && status === 200 ? CATALOG_CACHE_CONTROL : "no-store" };
  if (generation) headers["X-Catalog-Generation"] = generation;
  headers.ETag = '"' + await sha256Hex(bytes) + '"';
  if (status === 200 && matchesEtag(request, headers.ETag))
    return new Response(null, { status: 304, headers });
  if (status === 200 && cacheable && body !== undefined) save?.(body,headers);
  return new Response(body === undefined || request.method === "HEAD" ? null : bytes.subarray(prefixBytes), { status, headers });
}
async function browseUnavailable(request,env,generation,{code,retryAfter,probing}) {
  const response = await jsonResponse(request,env,
    {error:"Catalog request failed; retry shortly",code},503,generation,false);
  response.headers.set("Retry-After",String(probing ? PROBE_RETRY_AFTER_SECONDS : retryAfter));
  return response;
}
function manifestResponse(request, env, manifest, cacheable = true) {
  // This immutable generation's file index is a static document, not a query page.
  const headers = { ...corsHeaders(request, env), "Content-Type": "application/json; charset=utf-8",
    "X-Content-Type-Options": "nosniff", "Cache-Control": cacheable ? CATALOG_CACHE_CONTROL : "no-store",
    "X-Catalog-Generation": manifest.generation, "ETag": '"manifest-' + manifest.generation + '"' };
  if (matchesEtag(request, headers.ETag))
    return new Response(null, { status: 304, headers });
  return new Response(request.method === "HEAD" ? null : JSON.stringify(manifest), { headers });
}
async function cacheMatch(cache, key) {
  try { return await cache.match(key); }
  catch { return undefined; }
}
async function cachePut(cache, key, response) {
  try { await cache.put(key,response); }
  catch { /* An optional cache write cannot change the response. */ }
}
function cacheFetcher(env, context) {
  let cacheReads = 0;
  return async url => {
    // Cache API calls share the Free plan's 50-call quota with fetch.
    // At most 37 fetches plus five match/put pairs = 47 calls on a cold cache.
    const cache = /\/manifest\.json$/.test(String(url)) ? null :
      cacheReads++ < 5 ? globalThis.caches?.default : null;
    const key = new Request(url);
    const cached = cache && await cacheMatch(cache,key);
    if (cached) return cached;
    const upstream = await (env.FETCH?.fetch?.bind(env.FETCH) ?? env.FETCH ?? fetch)(url, {
      redirect: "manual", signal: AbortSignal.timeout(10000), cache: "no-store"
    });
    if (!upstream.ok) return upstream;
    const immutable = /\/snapshots\/[a-f0-9]{24}\//.test(String(url));
    const text = await limitedText(upstream, 12 * 1024 * 1024);
    const response = new Response(text, { headers: {
      "Content-Type": "application/json",
      "Cache-Control": immutable ? "public, max-age=31536000, immutable" : "public, max-age=60"
    } });
    if (cache && context?.waitUntil) context.waitUntil(cachePut(cache,key,response.clone()));
    return response;
  };
}
function channel(value) {
  value = value.trim().toLowerCase();
  const aliases = { any: "latest", latest: "latest", stable: "stable", dev: "dev", prerelease: "dev" };
  if (!Object.hasOwn(aliases, value)) throw new CatalogError("channel must be any, latest, stable, dev, or prerelease");
  return aliases[value];
}
function dto(bundle) {
  return { created_at: String(bundle.created_at ?? "").split("Z")[0], description: bundle.description,
    version: bundle.version, download_url: bundle.download_url,
    signature_download_url: bundle.signature_download_url === "N/A" ? "" : (bundle.signature_download_url ?? ""),
    bundle_type: bundle.bundle_type, ...bundleImages(bundle),
    source: { url: bundle.source.url, host: bundle.source.host,
      namespace: bundle.source.namespace, repo: bundle.source.repo },
    file_hash: bundle.file_hash, need_patches_update: bundle.need_patches_update,
    metadata_status: bundle.metadata_status, patcher_runtime: bundle.patcher_runtime };
}
function legacyDto(bundle) {
  return { created_at: String(bundle.created_at ?? "").split("Z")[0],
    description: bundle.description ?? "", version: bundle.version,
    download_url: bundle.download_url, signature_download_url:
      bundle.signature_download_url === "N/A" ? "" : (bundle.signature_download_url ?? ""),
    ...bundleImages(bundle) };
}
async function importBundle(catalog, candidates, missing = "Bundle not found") {
  for (const bundle of candidates) {
    if (catalog.rows) return bundle;
    // Older import indexes can omit availability. Check the selected detail
    // before exposing a download or contacting the publisher.
    const detail = await catalog.file("bundles/" + bundle.id + ".json");
    if (detail.availability !== "unavailable") return {...bundle, ...detail, source: bundle.source};
  }
  throw new CatalogError(missing, 404);
}

/** Retrieve the publisher's native index, checking cached identity when available. */
async function fetchReseamIndex(releaseUrl, env) {
  const origin = new URL(releaseUrl);
  let current = origin;
  const signal = AbortSignal.timeout(12000);
  const fetcher = env.RESEAM_RELEASE_FETCH ?? fetch;
  for (let redirects = 0; redirects < 5; redirects++) {
    const response = await fetcher(current.href, { redirect: "manual", signal });
    if (![301, 302, 303, 307, 308].includes(response.status)) return response;
    const location = response.headers.get("Location");
    let next;
    try { next = new URL(location, current); }
    catch { throw new CatalogError("Reseam release asset redirect is invalid", 503); }
    // Publishers serve native indexes through these HTTPS object hosts.
    // Never follow arbitrary redirects from a publisher's origin.
    const trustedCdn = (origin.hostname === "github.com" &&
      ["release-assets.githubusercontent.com", "objects.githubusercontent.com"].includes(next.hostname)) ||
      (origin.hostname === "gitlab.com" && next.hostname === "storage.googleapis.com") ||
      (origin.hostname === "api.reseam.app" && next.hostname === "cdn.reseam.app");
    if (!location || next.protocol !== "https:" || next.username || next.password ||
        next.hash || (next.origin !== origin.origin && (!trustedCdn || next.port)) ||
        next.href === current.href)
      throw new CatalogError("Reseam release asset redirected to an untrusted host", 503);
    current = next;
  }
  throw new CatalogError("Too many Reseam release asset redirects", 503);
}
async function reseamReleaseIndex(bundle, env) {
  const publisher = bundle.reseam_bundle;
  if (!isReseamBundleType(bundle.bundle_type)) throw new CatalogError("Source has no matching Reseam bundle",404);
  // A native index remains usable by Reseam Manager even if this catalog's
  // binary inspector does not yet support the publisher's newest engine.
  // When verified identity is available, require the upstream index to match.
  if (publisher && (typeof publisher.name !== "string" ||
      !/^[a-f0-9]{64}$/i.test(publisher.public_key ?? "")))
    throw new CatalogError("Reseam publisher metadata is invalid",503);
  const source = new URL(normalizeSource(bundle.source.url));
  if (source.protocol !== "https:")
    throw new CatalogError("Reseam release source must use HTTPS", 422);
  const tag = String(bundle.version ?? "");
  if (!/^[A-Za-z0-9][A-Za-z0-9._+\-]{0,127}$/.test(tag))
    throw new CatalogError("Unsupported release tag for Reseam native index",422);
  // Official native indexes moved from Git release assets to the Reseam API.
  // Build every URL from the canonical source and tag, never caller-provided URLs.
  const root = source.href.replace(/\/$/, "");
  const releaseUrl = root === "https://git.reseam.app/reseam/patches" ?
    "https://api.reseam.app/patches/" + encodeURIComponent("v" + tag.replace(/^v/, "")) + "/patches.json" :
    root + (gitHosts[source.host] === "gitlab" ?
      "/-/releases/" + encodeURIComponent(tag) + "/downloads/patches.json" :
      "/releases/download/" + encodeURIComponent(tag) + "/patches.json");
  let response;
  try { response = await fetchReseamIndex(releaseUrl, env); }
  catch (error) {
    if (error instanceof CatalogError) throw error;
    throw new CatalogError("Reseam native release index is temporarily unavailable",503);
  }
  if (response.status === 404) throw new CatalogError("This release has no patches.json asset",404);
  if (!response.ok) throw new CatalogError("Reseam native release index is unavailable",503);
  let document;
  try { document = JSON.parse(await limitedText(response, MAX_RESPONSE)); }
  catch (error) {
    if (error instanceof CatalogError) throw error;
    throw new CatalogError("Reseam release index is invalid",502);
  }
  const releases = document?.releases;
  if (!document || typeof document !== "object" || !document.bundle ||
      !/^[a-f0-9]{64}$/i.test(document.bundle.public_key ?? "") ||
      typeof document.bundle.name !== "string" ||
      (publisher && (document.bundle.public_key.toLowerCase() !== publisher.public_key.toLowerCase() ||
        document.bundle.name !== publisher.name)) || !Array.isArray(releases) ||
      !releases.length || !releases.every(row => row && typeof row.version === "string" &&
        typeof row.download_url === "string" && typeof row.prerelease === "boolean" &&
        typeof row.description === "string" && typeof row.created_at === "string" &&
        (!Object.hasOwn(row, "patches") || Array.isArray(row.patches))) ||
      releases.filter(row => row.version.replace(/^v/, "") === tag.replace(/^v/, "")).length !== 1)
    throw new CatalogError("Reseam release index does not match the verified publisher and version",502);
  return document;
}
function bundlePredicate(params) {
  const q = (params.get("q") ?? "").toLowerCase();
  const source = params.get("source") ?? params.get("source_url");
  const canonical = source?.includes("/") ? normalizeSource(source).toLowerCase() : null;
  const selectedChannel = params.has("channel") ? channel(params.get("channel")) : null;
  const ecosystem = params.get("ecosystem"), type = canonicalBundleType(params.get("bundle_type"));
  const version = params.get("version"), pkg = params.get("package"), status = params.get("metadata_status");
  return b =>
    (!q || (b.description + " " + b.version + " " + b.source.url + " " +
      b.source.aliases.join(" ")).toLowerCase().includes(q)) &&
    (!source || b.source_id === source || b.source.aliases.includes(source) ||
      b.source.url.toLowerCase() === canonical) &&
    (ecosystem === null || b.ecosystem === ecosystem) &&
    (type === null || canonicalBundleType(b.bundle_type) === type) &&
    (version === null || b.version === version) &&
    (pkg === null || b.packages.includes(pkg)) &&
    (!selectedChannel || b.channels.includes(selectedChannel)) &&
    (status === null || b.metadata_status === status);
}
function filteredBundles(bundles, params) {
  return bundles.filter(bundlePredicate(params));
}
function restArgs(params, fields) {
  const args = pagination(Object.fromEntries(params));
  if (params.has("sort")) {
    const sort = params.get("sort");
    if (!fields.includes(sort)) throw new CatalogError("Unsupported sort field");
    const direction = params.get("order") ?? "asc";
    args.order_by = { [sort]: direction };
  } else if (params.has("order")) {
    const direction = params.get("order");
    if (!["asc", "desc", "asc_nulls_first", "asc_nulls_last", "desc_nulls_first", "desc_nulls_last"].includes(direction))
      throw new CatalogError("Invalid order direction");
    args.order_by = { [fields[0] ?? "id"]: direction };
  }
  return args;
}
function appSummary(app) {
  const { bundles, id, ...summary } = app;
  return summary;
}
async function bundleApplications(catalog, bundle) {
  const {id} = bundle;
  // Imports retain their compact read path, including on older snapshots.
  if (!catalog.manifest.files["bundle-apps/" + id + ".json"]) return {};
  const apps = await catalog.bundleApps(id, bundle);
  return { apps: apps.slice(0, 100), app_count: apps.length,
    apps_url: "/bundles/" + id + "/apps" };
}
async function selectedApps(catalog, params, packageName) {
  const release = params.get("release") ?? "all";
  if (!["all", "latest", "release", "prerelease"].includes(release))
    throw new CatalogError("release must be all, latest, release, or prerelease");
  const bundleParams = new URLSearchParams([...params].filter(([key]) =>
    ["source", "source_url", "ecosystem", "bundle_type", "version", "channel", "metadata_status"].includes(key)));
  const filters = {
    q: params.get("q") ?? "", packageQuery: params.get("package") ?? "",
    appVersion: params.get("app_version") ?? "", exactAppVersion: true
  };
  let apps, matchingIds;
  const candidates = async rows => {
    const eligible = filteredBundles(rows, bundleParams).filter(bundle =>
      (params.get("include_unverified") === "true" || bundle.metadata_status === "verified") &&
      (release === "all" || (release === "latest" ? bundle.is_latest :
        bundle.is_prerelease === (release === "prerelease"))));
    apps = await catalog.apps({bundleRows: eligible, deferCompatibility: true});
    if (packageName != null) apps = apps.filter(app => app.package_name === packageName);
    const references = appBundleIds(apps, filters);
    const matches = eligible.filter(row => references.has(row.id));
    if (release !== "latest") return matches;
    // Latest is per source, not per app. A newer visible channel can win even
    // if it does not match the package, metadata or version filter.
    matchingIds = new Set(matches.map(row => row.id));
    const sources = new Set(matches.map(row => row.source_id));
    return rows.filter(row => row.is_latest && sources.has(row.source_id));
  };
  let bundles = await catalog.bundles({compact: true, candidates});
  if (release === "latest") {
    const latest = latestReleaseIds(bundles);
    bundles = bundles.filter(row => latest.has(row.id) && matchingIds.has(row.id));
  }
  apps = await catalog.checkedApps(apps, bundles);
  return { apps: filterApps(apps, bundles, filters), bundles };
}
async function legacyPackageVerifier(catalog, links) {
  const index = await catalog.patchIndex();
  const scope = index.patch_ids && new Set();
  if (scope) for (const id of Object.keys(index.patch_ids))
    for (const page of index.patch_ids[id]) scope.add(page);
  const fallback = index.packages || index.packageBundles ? null : index.pages.filter(page => !scope || scope.has(page));
  const read = new Set();
  let bundles;
  return async (row, satisfied) => {
    const pages = fallback ?? packagePages(index, row.name);
    for (const page of pages) {
      if (read.has(page) || (scope && !scope.has(page))) continue;
      checkPatchShardCount(read.size + 1);
      read.add(page);
      bundles ??= new Set((await catalog.bundles({compact: true, graphql: true})).map(b => b.id));
      // One shard can prove links for many names. Visit it only once across
      // the total count and the exact versions needed for the selected page.
      for (const patch of await catalog.file(page)) {
        if (!isPublicPatch(patch, bundles)) continue;
        for (const pkg of patch.packages) {
          const versions = links.get(pkg.name);
          if (versions) for (const version of pkg.versions.length ? pkg.versions : [null]) versions.add(version);
        }
      }
      if (satisfied(row)) break;
    }
  };
}
async function packagePage(catalog, params) {
  const args = restArgs(params, ["name"]);
  const q = (params.get("q") ?? "").toLowerCase();
  const matches = p => !q || (p.name + " " + (p.app_name ?? "")).toLowerCase().includes(q);
  if (catalog.packagePage) return catalog.packagePage(args, matches);
  const rows = (await catalog.file("packages.json")).filter(matches);
  if (!rows.length) return selectRows(rows, args);
  const links = new Map(rows.map(row => [row.name, new Set()]));
  // An unrestricted link keeps the name visible, not every listed version.
  const visible = row => {
    const versions = links.get(row.name);
    return versions.has(null) || row.versions.some(v => versions.has(v));
  };
  let verify;
  const {files} = catalog.manifest;
  const stats = files["package-records.json"] && files["patch-statistics.json"] &&
    await catalog.file("patch-statistics.json");
  if (stats?.public_index_version === 1 && Array.isArray(stats.excluded_package_ids)) {
    const excluded = new Set(stats.excluded_package_ids);
    for (const row of await catalog.file("package-records.json"))
      if (!excluded.has(row.id)) links.get(row.name)?.add(row.version);
  } else {
    verify = await legacyPackageVerifier(catalog, links);
    for (const row of rows) if (!visible(row)) await verify(row, visible);
  }
  const page = selectRows(rows.filter(visible), args);
  if (verify) {
    const complete = row => row.versions.every(v => links.get(row.name).has(v));
    for (const row of page.data) if (!complete(row)) await verify(row, complete);
  }
  page.data = page.data.map(row => ({...row, versions: row.versions.filter(v => links.get(row.name).has(v))}));
  return page;
}
// Use the validated SQL window, before hydration or response trimming. An
// empty page after a skip cannot distinguish an exact end from an overshoot.
function pageTotal(catalog, kind, {limit,offset,where,include_archived}, rows) {
  if (rows.length < limit && (rows.length || offset === 0)) return offset + rows.length;
  return catalog.count(kind,{where,include_archived});
}

async function rest(catalog, url, env = {}, summaryOrigin = undefined) {
  const originalPath = url.pathname.replace(/\/$/, "");
  if (/^\/api\/v1\/api(?:\/|$)/.test(originalPath)) throw new CatalogError("Endpoint not found", 404);
  const path = originalPath.replace(/^\/api\/v1(?=\/(?:sources|bundles|releases|packages|patches|availability|apps)(?:\/|$))/, "");
  const params = url.searchParams;
  if (catalog.rows && path === "/catalog/bundles") {
    if (params.get("generation") !== catalog.manifest.generation)
      throw new CatalogError("Catalog changed; restart pagination",409);
    const where = {}; // D1 public bundle visibility already requires an enabled source.
    if (params.has("ids")) {
      const ids = params.get("ids").split(",");
      if (params.has("source") || ids.length > 80 || ids.some(id => !/^[a-f0-9]{1,64}$/.test(id)))
        throw new CatalogError("Expected 1-80 bundle IDs without a source");
      where.catalog_id = {_in:ids};
    } else if (params.has("source")) where.source_fk = {_in:await catalog.sourceIds(params.get("source"))};
    else where.is_latest = {_eq:true};
    const args = {limit:Number(params.get("limit") ?? 100),offset:Number(params.get("offset") ?? 0),where,allowDeepOffset:true};
    const rows = await catalog.rows("bundle",args);
    const data = await catalog.browserBundles(await catalog.restRows(rows));
    // Browsing needs summaries; changelogs and full source inventories are loaded on demand.
    for (const row of data) {
      row.description = row.description ? "Available" : "";
      if (row.source) {
        const {bundles,...source} = row.source;
        row.source = source;
      }
    }
    const total = await pageTotal(catalog,"bundle",args,rows);
    return {data,total,generation:catalog.manifest.generation};
  }
  if (catalog.rows && path === "/catalog/patches") {
    if (params.get("generation") !== catalog.manifest.generation)
      throw new CatalogError("Catalog changed; restart pagination",409);
    if (!params.has("bundle_id")) throw new CatalogError("bundle_id is required");
    const {limit} = pagination({limit:params.get("limit") ?? 100});
    const offset = Number(params.get("page_cursor") ?? 0);
    const compact = params.get("compact") === "true";
    const page = await catalog.patchRows({bundle_id:params.get("bundle_id"),package:params.get("package"),
      include_unverified:params.get("include_unverified")==="true",page_cursor:offset,limit,compact});
    if (compact)
      page.rows = page.rows.map(({bundle,patch_packages,...patch})=>patch);
    // Keep complete patch records, but shorten pages to fit the response budget.
    // Preserve the offset of the first omitted row so no patches are skipped.
    const original = page.rows;
    const bytes = value => new TextEncoder().encode(JSON.stringify(value)).length;
    let size = bytes({...page,rows:[],next_cursor:offset+original.length}), count = 0;
    for (const row of original) {
      const added = bytes(row) + (count ? 1 : 0);
      if (count && size + added > MAX_RESPONSE) break;
      size += added;
      count++;
      if (size > MAX_RESPONSE) break; // A single oversized patch still returns a clear 422.
    }
    if (count < original.length) {
      page.rows = original.slice(0,count);
      page.next_cursor = offset + count;
    }
    return page;
  }
  const direct = path.match(/^\/(bundles|sources)\/([a-f0-9]+)$/);
  if (catalog.rows && direct) {
    const kind = direct[1] === "bundles" ? "bundle" : "source";
    const row = (await catalog.rows(kind,{where:{catalog_id:{_eq:direct[2]}},limit:1}))[0];
    if (!row) throw new CatalogError("Record not found",404);
    const result = await catalog.restRow(row);
    if (kind !== "bundle") return result;
    const [bundle] = await catalog.checkedBundles([result]);
    return {...bundle,...(await bundleApplications(catalog,bundle))};
  }
  const historicalKind = {"/history/bundles":"bundle","/history/patches":"patch",
    "/history/apps":"app", "/history/packages":"package","/history/patch-packages":"patch_package"}[path];
  if (catalog.rows && historicalKind) {
    const where = {};
    for (const field of ["source_id","bundle_id","name","version","patcher_runtime","metadata_status","catalog_id"])
      if (params.has(field)) where[field] = {_eq:params.get(field)};
    for (const field of ["package_fk","patch_fk","bundle_fk","source_fk"]) {
      if (!params.has(field)) continue;
      const raw = params.get(field)?.trim() ?? "";
      const value = Number(raw);
      if (!/^\d+$/.test(raw) || !Number.isSafeInteger(value))
        throw new CatalogError("Invalid " + field + " filter");
      where[field] = {_eq:value};
    }
    const args = {where,limit:Number(params.get("limit") ?? 25),offset:Number(params.get("offset") ?? 0),
      include_archived:true,generation:params.get("generation")};
    const rows = await catalog.rows(historicalKind,args);
    return {generation:catalog.manifest.generation,data:await catalog.restRows(rows),
      total:await pageTotal(catalog,historicalKind,args,rows),limit:args.limit,offset:args.offset};
  }
  if (catalog.history && path.startsWith("/history/")) {
    const documentMatch = path.match(/^\/history\/releases\/([a-f0-9]{24})\/document$/);
    if (documentMatch) return catalog.historyDocument(documentMatch[1],Object.fromEntries(params));
    const match = path.match(/^\/history\/releases(?:\/([a-f0-9]{24}))?$/);
    if (match) {
      const args = Object.fromEntries(params);
      if (match[1]) args.id = match[1];
      const result = await catalog.history(args);
      if (match[1] && !result.data.length) throw new CatalogError("Release not found",404);
      return match[1] ? result.data[0] : result;
    }
    if (path === "/history/sources") {
      const args = {limit:Number(params.get("limit") ?? 25),offset:Number(params.get("offset") ?? 0),generation:params.get("generation")};
      const rows = await catalog.rows("history_source",args);
      return {data:await catalog.restRows(rows),total:await pageTotal(catalog,"history_source",args,rows),...args,generation:catalog.manifest.generation};
    }
  }
  if (catalog.rows && ["/sources","/bundles","/releases"].includes(path)) {
    const kind = path === "/sources" ? "source" : "bundle";
    const where = {};
    if (kind === "bundle") {
      for (const field of ["source_id","version","ecosystem","metadata_status"])
        if (params.has(field)) where[field] = {_eq:params.get(field)};
      if (params.has("bundle_type")) where.bundle_family = {_eq:canonicalBundleType(params.get("bundle_type"))};
    }
    if (params.has("source") || params.has("source_url")) {
      const source = params.get("source") ?? params.get("source_url");
      const ids = await catalog.sourceIds(source);
      if (kind === "source") where.id = {_in:ids};
      else where.source_fk = {_in:ids};
    }

    const simple = !["q","package","channel","sort"].some(key=>params.has(key));
    if (simple) {
      const restOrder = restArgs(params,["id"]);
      const direction = restOrder.order_by?.id ?? "asc";
      const args = {...restOrder,where,order_by:{catalog_id:direction}};
      const rows = await catalog.rows(kind,args);
      const hydrated = await catalog.restRows(rows);
      const data = kind === "bundle" ? await catalog.checkedBundles(hydrated) : hydrated;
      return {data,total:await pageTotal(catalog,kind,args,rows),limit:args.limit,offset:args.offset};
    }
    const args={...restArgs(params,kind==="bundle"?["id","version","created_at","patch_count"]:["id","url","repo"]),where};
    // D1 validates SQL filters before testing candidates. Keep that error order.
    if (kind === "bundle") {
      let accept;
      return catalog.browse(kind,params,args,row => (accept ??= bundlePredicate(params))(row));
    }
    const q = (params.get("q") ?? "").toLowerCase();
    return catalog.browse(kind,params,args,row => !q || (row.url+" "+row.aliases.join(" ")).toLowerCase().includes(q));
  }
  if (path === "/health") return { ok: true, generation: catalog.manifest.generation,
                                  counts: catalog.manifest.counts };
  if (path === "/api/v3/bundle" || path === "/api/reseam/bundle" || path === "/api/reseam/patches.json") {
    const sourceUrl = params.get("source_url");
    const version = params.get("version")?.trim();
    if (!sourceUrl || !version) throw new CatalogError("source_url and version are required");
    const source = normalizeSource(sourceUrl).toLowerCase();
    const latest = version.toLowerCase() === "latest";
    const mode = params.get("channel")?.trim() || "any";
    if (latest && !params.get("channel")?.trim())
      throw new CatalogError("channel is required for version=latest");
    const selectedChannel = channel(mode);
    const bundles = (await catalog.importBundles(source,{version,latest,mode})).filter(b => b.source.url.toLowerCase() === source &&
      (path === "/api/v3/bundle" || isReseamBundleType(b.bundle_type)) &&
      (latest ? b.is_latest : b.version === version) &&
      (mode === "any" || selectedChannel === "latest" ||
        (selectedChannel === "stable" ? !b.is_prerelease : b.is_prerelease)));
    bundles.sort((a, b) =>
      compareReleaseDates(a, b) ||
      Number(b.channels.length > 0) - Number(a.channels.length > 0));
    const bundle = await importBundle(catalog, bundles, "No cached bundle matches source and version");
    if (path === "/api/reseam/patches.json") return reseamReleaseIndex(bundle, env);
    if (path === "/api/reseam/bundle") {
      if (!isReseamBundleType(bundle.bundle_type)) throw new CatalogError("Source has no matching Reseam bundle", 404);
      const publisher = bundle.reseam_bundle;
      if (bundle.metadata_status !== "verified" || !publisher ||
          !["name", "author", "description", "public_key"].every(key => typeof publisher[key] === "string") ||
          !/^[a-f0-9]{64}$/i.test(publisher.public_key))
        throw new CatalogError("Reseam signing metadata is not available yet", 503);
      return {
        ...bundleImages(bundle),
        bundle: { ...publisher, homepage: bundle.source.url },
        releases: [{ version: bundle.version, created_at: bundle.created_at,
          description: bundle.description ?? "", download_url: bundle.download_url,
          prerelease: bundle.is_prerelease }]
      };
    }
    return { ...dto(bundle), ...(await bundleApplications(catalog, bundle)) };
  }
  const numeric = path.match(/^\/api\/v1\/bundle\/([0-9]+)$/);
  if (numeric) {
    const bundle = catalog.rows ? await catalog.rows("bundle",{where:{id:{_eq:Number(numeric[1])}},limit:1})
      .then(rows=>rows[0] && catalog.restRow(rows[0])) :
      (await catalog.bundles()).find(b => b.legacy_id === Number(numeric[1]));
    return legacyDto(await importBundle(catalog, bundle ? [bundle] : []));
  }
  const compatibility = path.match(/^\/api\/v[12]\/bundle\/([^/]+)\/([^/]+)\/([^/]+)$/);
  if (compatibility) {
    const owner = decodeURIComponent(compatibility[1]), repo = decodeURIComponent(compatibility[2]);
    const version = decodeURIComponent(compatibility[3]);
    const v2 = path.startsWith("/api/v2/");
    if (v2 && version !== "latest") throw new CatalogError("Endpoint not found", 404);
    if (v2 && !params.has("channel")) throw new CatalogError("channel is required");
    const mode = v2 ? channel(params.get("channel").trim().toLowerCase()) :
      params.get("prerelease") === "true" ? "dev" : "stable";
    // Reference v1/v2 lookups join repository metadata, regardless of host.
    // In particular, renamed repositories use their recorded current name.
    const bundles = (catalog.legacyBundles ? await catalog.legacyBundles(owner,repo,version,mode) : await catalog.bundles()).filter(bundle => {
      const metadata = bundle.source.source_metadatum ?? {};
      return (metadata.owner_name ?? bundle.source.namespace) === owner &&
        (metadata.repo_name ?? bundle.source.repo) === repo &&
        (version === "latest" ? bundle.is_latest &&
          (mode === "latest" || bundle.is_prerelease === (mode === "dev")) :
          bundle.version === version);
    });
    if (version === "latest") bundles.sort(compareReleaseDates);
    return legacyDto(await importBundle(catalog, bundles));
  }
  const normalized = path;
  const appMatch = normalized.match(/^\/apps\/([^/]+)(?:\/(bundles|patches))?$/);
  const bundleAppsMatch = normalized.match(/^\/bundles\/([a-f0-9]{24})\/apps$/);
  if (bundleAppsMatch) {
    const bundle = catalog.rows ? await catalog.rows("bundle",{where:{catalog_id:{_eq:bundleAppsMatch[1]}},limit:1}).then(rows=>rows[0] && catalog.restRow(rows[0])) :
      (await catalog.bundles({ compact: true, id: bundleAppsMatch[1] }))[0];
    if (!bundle) throw new CatalogError("Bundle not found", 404);
    const q = (params.get("q") ?? "").toLowerCase();
    const apps = (await catalog.bundleApps(bundle.id, bundle)).filter(app =>
      (!q || (app.app_name + " " + app.package_name).toLowerCase().includes(q)) &&
      (!params.has("app_version") || app.unrestricted || app.versions.includes(params.get("app_version"))));
    return selectRows(apps.map(app => ({ ...app, metadata_status: bundle.metadata_status })),
      restArgs(params, ["package_name", "app_name", "patch_count"]));
  }
  if (normalized === "/apps" || (appMatch && appMatch[2] !== "patches")) {
    if (catalog.rows) return browseApps(catalog,params,
      restArgs(params,appMatch?.[2] === "bundles" ? ["id","version","created_at","patch_count"] :
        ["package_name","app_name","bundle_count","patch_count"]),
      appMatch ? decodeURIComponent(appMatch[1]) : null,appMatch?.[2] === "bundles",summaryOrigin);
    const { apps, bundles } = await selectedApps(catalog, params, appMatch && decodeURIComponent(appMatch[1]));
    if (!appMatch)
      return selectRows(apps.map(appSummary), restArgs(params, ["package_name", "app_name", "bundle_count", "patch_count"]));
    const app = apps[0];
    if (!app) throw new CatalogError("App not found", 404);
    if (appMatch[2] === "bundles") {
      const references = new Map(app.bundles.map(reference => [reference.bundle_id, reference]));
      const result = selectRows(bundles.filter(bundle => references.has(bundle.id)).map(bundle => ({
        ...catalog.checkedBundle(bundle), app_compatibility: references.get(bundle.id)
      })), restArgs(params, ["id", "version", "created_at", "patch_count"]));
      result.data = await Promise.all(result.data.map(async bundle => catalog.checkedBundle({
        ...bundle, ...(await catalog.file("bundles/" + bundle.id + ".json"))
      })));
      return result;
    }
    return { ...appSummary(app), bundles_url: "/apps/" + encodeURIComponent(app.package_name) + "/bundles",
      patches_url: "/apps/" + encodeURIComponent(app.package_name) + "/patches" };
  }
  if (appMatch?.[2] === "patches") params.set("package", decodeURIComponent(appMatch[1]));
  if (normalized === "/sources") {
    const q = (params.get("q") ?? "").toLowerCase();
    const source = params.get("source_url");
    let canonical;
    const rows = (await catalog.sources()).filter(s =>
      (!source || s.url.toLowerCase() === (canonical ??= normalizeSource(source).toLowerCase())) &&
      (!q || (s.url + " " + s.aliases.join(" ")).toLowerCase().includes(q)));
    return selectRows(rows, restArgs(params, ["id", "url", "repo"]));
  }
  if (normalized === "/bundles" || normalized === "/releases") {
    const args = restArgs(params, ["id", "version", "created_at", "patch_count"]);
    let rows = filteredBundles(await catalog.bundles(), params);
    // A legacy package hit is only a candidate. Verify before computing totals
    // or ordering by count; other queries need only the selected page.
    if (params.has("package") || args.order_by?.patch_count) {
      rows = await catalog.checkedBundles(rows);
      if (params.has("package")) rows = rows.filter(row => row.packages.includes(params.get("package")));
      return selectRows(rows, args);
    }
    const page = selectRows(rows, args);
    page.data = await catalog.checkedBundles(page.data);
    return page;
  }
  if (normalized === "/packages") return packagePage(catalog, params);
  if (normalized === "/availability") return catalog.file("availability.json");
  const patchesMatch = normalized.match(/^\/bundles\/([a-f0-9]{24})\/patches$/);
  if (normalized === "/patches" || patchesMatch || appMatch?.[2] === "patches") {
    const bundleId = patchesMatch?.[1] ?? params.get("bundle_id");
    if (catalog.patchWindow) {
      const page=await catalog.patchWindow(params,bundleId);
      const selected=selectRows(page.rows,restArgs(params,["id","name"]));
      selected.data=await catalog.decoratePatches(selected.data.map(row=>row.id));
      return {...selected,next_cursor:page.next_cursor,candidate_pages:page.candidate_pages};
    }
    const compact = Boolean(appMatch || (bundleId && catalog.manifest.files["app-bundles.json"]));
    const bundleParams = new URLSearchParams([...params].filter(([key]) =>
      ["source", "source_url", "ecosystem", "bundle_type", "channel"].includes(key)));
    const eligibleBundles = await catalog.bundles({
      compact, id: bundleId || undefined, preferDetail: Boolean(bundleId),
      candidates: rows => filteredBundles(rows, bundleParams).filter(row =>
        !appMatch || !Array.isArray(row.packages) || row.packages.includes(params.get("package")))
    });
    const result = await catalog.patchRows({ q: params.get("q") ?? "",
      bundle_ids: eligibleBundles.map(b => b.id),
      package: params.get("package"), bundle_id: bundleId,
      page_cursor: params.get("page_cursor") ?? 0,
      include_unverified: params.get("include_unverified") === "true",
      compact_bundles: compact, bundle_rows: eligibleBundles });
    let rows = result.rows;
    if (params.has("app_version")) rows = rows.filter(p =>
      p.packages.some(pkg => (!params.has("package") || pkg.name === params.get("package")) &&
        (!pkg.versions.length || pkg.versions.includes(params.get("app_version")))));
    const selected = selectRows(rows, restArgs(params, ["id", "name"]));
    const bundles = new Map(selected.data.map(patch => [patch.bundle_id, patch.bundle]));
    await catalog.bundleInventory([...bundles.values()]);
    selected.data = await Promise.all(selected.data.map(async patch => ({
      ...patch, bundle: catalog.checkedBundle(compact ?
        {...patch.bundle, ...(await catalog.file("bundles/" + patch.bundle_id + ".json"))} : patch.bundle)
    })));
    return { ...selected, next_cursor: result.next_cursor, candidate_pages: result.candidate_pages };
  }
  const detail = normalized.match(/^\/(sources|bundles)\/([a-f0-9]+)$/);
  if (detail) {
    const row = detail[1] === "sources" ? (await catalog.sources()).find(source => source.id === detail[2]) :
      (await catalog.bundles({ compact: true, id: detail[2], preferDetail: true }))[0];
    if (!row) throw new CatalogError("Record not found", 404);
    if (detail[1] !== "bundles") return row;
    const [bundle] = await catalog.checkedBundles([{
      ...row, ...(await catalog.file("bundles/" + row.id + ".json")), source: row.source
    }]);
    return {...bundle, ...(await bundleApplications(catalog, bundle))};
  }
  throw new CatalogError("Endpoint not found", 404);
}
// Reuse only completed primary reads, never a session or pending I/O across
// requests. A bookmark keeps a replica from reading before the ready flip.
const READY_MS = 2000;
function getQueryPayload(url) {
  return { query: url.searchParams.get("query"),
    variables: parseRequestJSON(url.searchParams.get("variables") || "{}"),
    operationName: url.searchParams.get("operationName") || undefined };
}
function browseQuery({document,operation,variables,errors}) {
  if (errors) return false;
  const {coerced} = variables;
  // Eligibility depends only on active fields, so expand each named fragment
  // once, even if many different paths reach it. A skipped spread does not count.
  const fragments = new Map(document.definitions.filter(node=>node.kind === "FragmentDefinition")
    .map(node=>[node.name.value,node.selectionSet]));
  const pending = [operation.selectionSet];
  while (pending.length) {
    for (const node of pending.pop().selections) {
      if (getDirectiveValues(GraphQLSkipDirective,node,coerced)?.if === true ||
        getDirectiveValues(GraphQLIncludeDirective,node,coerced)?.if === false) continue;
      if (node.kind === "FragmentSpread") {
        const name = node.name.value;
        if (fragments.has(name)) pending.push(fragments.get(name));
        fragments.delete(name);
        continue;
      }
      if (node.kind === "Field" && (/historical_|generation|refresh_jobs|_stream|subscription|cursor/.test(node.name.value) ||
        node.arguments?.some(arg=>["generation","after","page_cursor","cursor"].includes(arg.name.value)))) return false;
      if (node.selectionSet) pending.push(node.selectionSet);
    }
  }
  return true;
}
function browseRequest(request, url, prepareQuery) {
  if (["If-None-Match","If-Modified-Since","If-Match","If-Unmodified-Since","If-Range","Range",
    "Cache-Control","Pragma"].some(name=>request.headers.has(name)) ||
    ["no-store","no-cache","reload"].includes(request.cache) ||
    ["generation","after","page_cursor","cursor"].some(key=>url.searchParams.has(key))) return false;
  if (prepareQuery) {
    // Leave malformed requests to the normal executor and its HTTP error handling.
    try { return browseQuery(prepareQuery()); }
    catch { return false; }
  }
  return /^\/(?:api\/v1\/)?(?:sources|bundles|apps|packages|patches|releases)\/?$/.test(url.pathname);
}
function createD1Catalog(env, context, bookmark) {
  if (!env.DB || !env.ARCHIVE) throw new CatalogError("D1/R2 bindings are required",503);
  const catalog = new D1Catalog(env,{cacheDocuments:Boolean(context?.waitUntil),bookmark});
  catalog.regexLocale = env.POSTGRES_LOCALE ?? site.postgres_locale;
  if (env.REFRESH_STATUS || env.JOBS_FETCH) catalog.liveJobs = () => liveJobs(env);
  return catalog;
}
async function createCatalog(env, context) {
  if (env.CATALOG_BACKEND === "d1") return createD1Catalog(env,context).initialize();
  const base = env.DATA_BASE_URL ?? site.website + "/" + site.database_path + "/";
  const parsedBase = new URL(base);
  if (parsedBase.protocol !== "https:" && !["localhost", "127.0.0.1"].includes(parsedBase.hostname))
    throw new CatalogError("Invalid data origin configuration", 503);
  const origins = env.DATA_BASE_URL ? [base] : catalogOrigins(site,base);
  let failure;
  for (const origin of origins) {
    try {
      const catalog = await new Catalog(origin,cacheFetcher(env,context)).initialize();
      catalog.regexLocale = env.POSTGRES_LOCALE ?? site.postgres_locale;
      if (env.REFRESH_STATUS || env.JOBS_FETCH) catalog.liveJobs = () => liveJobs(env);
      return catalog;
    } catch(error) { failure = error; }
  }
  throw failure;
}
export async function executeCatalogQuery(env, context, payload, options = {}) {
  const catalog=await createCatalog({...env,LIVE_SUBSCRIPTION:true},context);
  const result = await runGraphQL(catalog,payload,options);
  if (options.subscription) result.extensions={...result.extensions,registryGeneration:catalog.manifest.generation};
  const bytes = encoder.encode(JSON.stringify(result));
  if (bytes.length > MAX_RESPONSE)
    throw new CatalogError("Response too large; reduce the query limit",422);
  if (options.asResponse) return new Response(bytes,{headers:{"Content-Type":"application/json"}});
  return result;
}
function parseRequestJSON(text) {
  try { return JSON.parse(text); }
  catch { throw new CatalogError("Invalid request JSON",400); }
}

export default {
  async fetch(request, env = {}, context) {
    const url = new URL(request.url);
    const received = Date.now();
    let generation, state, key, flight, epoch, edgeHint;
    try {
      if (url.href.length > 12000) throw new CatalogError("Request URL too long", 414);
      if (request.method === "OPTIONS") {
        return new Response(null, { status: 204, headers: {
          ...corsHeaders(request, env), "Access-Control-Allow-Methods": "GET, HEAD, POST, OPTIONS",
          "Access-Control-Allow-Headers": "Content-Type, If-None-Match, Cache-Control", "Access-Control-Max-Age": "86400"
        } });
      }
      const graphql = ["/graphql", "/v1/graphql", "/hasura/v1/graphql"].includes(url.pathname);
      if (graphql && request.headers.get("Upgrade")?.toLowerCase() === "websocket") {
        const origin = request.headers.get("Origin");
        const allowed = (env.CORS_ORIGINS ?? site.website).split(",").map(s => s.trim());
        if (origin && !allowed.includes(origin)) throw new CatalogError("Origin not allowed",403);
        if (!env.SUBSCRIPTIONS) throw new CatalogError("Subscriptions unavailable",503);
        // Isolate each connection so alarm work scales with connected clients.
        return env.SUBSCRIPTIONS.get(env.SUBSCRIPTIONS.idFromName("connection-" + crypto.randomUUID())).fetch(request);
      }
      const isHead = request.method === "HEAD";
      const headSafe = response => isHead && response.body ?
        new Response(null, { status: response.status, headers: response.headers }) : response;
      if (!["GET", "HEAD", "POST"].includes(request.method) || (request.method === "POST" && !graphql))
        throw new CatalogError("Read-only endpoint; method not allowed", 405);
      const publicRequest = !["Authorization", "Cookie", "CF-Access-Jwt-Assertion",
        "CF-Access-Client-Id", "CF-Access-Client-Secret"].some(header => request.headers.has(header));
      if (url.pathname === "/api.json" || url.pathname === "/openapi.json")
        return jsonResponse(request, env, openapi, 200, undefined, publicRequest);
      if (["/swagger", "/swagger/", "/graphiql", "/graphiql/"].includes(url.pathname)) {
        const page = url.pathname.startsWith("/swagger") ? "/api-docs/" : "/graphiql/";
        return Response.redirect(site.website + page, 302);
      }
      const jobMatch = url.pathname.match(/^\/api\/v1\/refresh\/status\/([^/]+)$/);
      if (url.pathname === "/refresh-jobs" || jobMatch) {
        let rows;
        if (jobMatch && /^[1-9][0-9]{0,15}$/.test(jobMatch[1])) {
          rows = mergeJobs(await liveJobs(env,jobMatch[1]),[]);
        } else {
          if (jobMatch && !/^(?:[a-f0-9]{24}|[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12})$/i.test(jobMatch[1]))
            throw new CatalogError("Invalid refresh job ID");
          const catalog = await createCatalog(env,context);
          const recorded = catalog.manifest.files["refresh-jobs.json"] ?
            await catalog.file("refresh-jobs.json") : [];
          if (jobMatch) {
            const phases = recorded.filter(row => row.job_id === jobMatch[1]);
            let live = [];
            if (phases[0]?.actions_run_id && ["STARTED","PENDING","RUNNING"].includes(phases[0].status)) {
              // Recover phase status after abrupt runner cancellation.
              try { live = await liveJobs(env,phases[0].actions_run_id); }
              catch { /* Retain the published status during a GitHub outage. */ }
            }
            rows = mergeJobs(phases,live).filter(row => row.job_id === jobMatch[1]);
          } else {
            let live = [];
            try { live = await liveJobs(env); }
            catch (error) { if (!recorded.length) throw error; }
            rows = mergeJobs(recorded,live);
          }
          if (jobMatch && !rows.length) throw new CatalogError("Refresh job not found",404);
        }
        const running = jobMatch && ["STARTED","PENDING","RUNNING"].includes(rows[0].status);
        const dto = jobMatch ? {jobId:rows[0].job_id,type:rows[0].job_type,status:rows[0].status,
          startedAt:rows[0].started_at,completedAt:rows[0].completed_at,error:rows[0].error} :
          selectRows(rows,restArgs(url.searchParams,["id","status","started_at","completed_at"]));
        return jsonResponse(request,env,dto,running ? 202 : 200,undefined,false);
      }
      const post = graphql && request.method === "POST";
      let postBody;
      if (post) {
        if (!request.headers.get("Content-Type")?.includes("application/json"))
          throw new CatalogError("Expected application/json", 415);
        postBody = await limitedText(request, 32768);
      }

      const postPayload = post ? parseRequestJSON(postBody) : null;
      if (env.CATALOG_BACKEND === "d1" && env.DB && env.ARCHIVE) state = browseState(env.DB);
      const archive = state && archiveId(state,env.ARCHIVE);
      // The deployed archive uses stable edge keys. Alternate bindings have
      // isolate-local IDs only, so never send those requests to the shared cache.
      const edge = archive ? null : globalThis.caches?.default;
      let payload = postPayload, preparedQuery;
      const browse = state && publicRequest && context?.waitUntil && browseRequest(request,url,graphql && (() => {
        if (!post) payload = getQueryPayload(url);
        preparedQuery = prepareGraphQL(payload);
        return preparedQuery;
      }));
      let bodyHash;
      if (browse) {
        // REST lists read named fields. Stable sorting preserves first/last
        // duplicate semantics and gives the flight and edge the same URL.
        if (!graphql && url.search.includes("&")) url.searchParams.sort();
        if (post) bodyHash = await sha256Hex(encoder.encode(postBody));
        key = JSON.stringify([archive,url.href,bodyHash,allowedCorsOrigin(request,env),env.POSTGRES_LOCALE]);
        let slot = beginBrowse(state,key);
        flight = slot.flight;
        let rejoined = false;
        while (slot.pending) {
          const pending = slot.pending;
          const shared = await followBrowse(state,key,pending,isHead);
          if (shared) return shared;
          let probeFailure = false;
          if (pending.failure && pending.epoch === state.epoch) {
            probeFailure = Boolean(pending.failure.probing);
            if (!pending.failure.probing)
              return browseUnavailable(request,env,pending.generation,pending.failure);
            const advice = currentD1Advice(env.DB);
            if (advice !== null)
              return browseUnavailable(request,env,pending.generation,
                {...pending.failure, code:advice.code, retryAfter:advice.retryAfter, probing:false});
          } else probeFailure = Boolean(pending.failure?.probing);
          if (pending.done && pending.edgeHint?.epoch === state.epoch) edgeHint = pending.edgeHint;
          if (!probeFailure || rejoined) break;
          // The probe cleared while we waited (possibly across a generation
          // change). Join or start a recovery flight instead of letting every
          // parked follower read D1 independently.
          rejoined = true;
          slot = beginBrowse(state,key);
          flight = slot.flight;
        }
        epoch = state.epoch;
      }
      const started = Date.now();
      const previous = browse && edge && (edgeHint ?? state.ready);
      const ready = previous && started >= previous.started && started - previous.started < READY_MS ? previous : null;
      const d1 = env.CATALOG_BACKEND === "d1" ? createD1Catalog(env,context,ready?.bookmark) : null;
      const catalogData = d1 && url.pathname.startsWith("/catalog/data/");
      const manifest = catalogData && url.pathname === "/catalog/data/manifest.json";
      const snapshot = catalogData && !manifest;
      const snapshotMatch = snapshot && url.pathname.match(/^\/catalog\/data\/snapshots\/([a-f0-9]{24})\/(.+)$/);
      // Generation-addressed files never change. Serve repeats from the edge
      // before touching D1, the generation index, or R2.
      const snapshotCache = snapshotMatch && publicRequest && ["GET", "HEAD"].includes(request.method) && context?.waitUntil ?
        edge : null;
      let snapshotKey;
      if (snapshotCache) {
        const cacheUrl = new URL(url);
        cacheUrl.search = "";
        cacheUrl.searchParams.set("__catalog_origin",allowedCorsOrigin(request,env) ?? "");
        snapshotKey = new Request(cacheUrl);
        const cached = await cacheMatch(snapshotCache,snapshotKey);
        if (cached) {
          if (matchesEtag(request, cached.headers.get("ETag")))
            return new Response(null, {status:304,headers:cached.headers});
          return headSafe(cached);
        }
      }
      let active = ready?.active, bookmark;
      const publishReady = () => {
        if (bookmark && state.epoch === epoch && (!state.ready || state.ready.started < started))
          state.ready = {started,active,bookmark};
      };
      const acceptPrimary = result => {
        ({active,epoch} = result);
        // A primary read can advance the epoch itself. An overlapping,
        // fenced result has no epoch and cannot authorize shared failures.
        if (flight) flight.epoch = epoch;
        // REST and GraphQL can still reject the request after the primary read.
        bookmark = browse && d1.bookmark();
      };
      if (d1 && !ready) acceptPrimary(await d1.readActive(snapshotMatch?.[1]));
      const fallback = d1 ? null : await createCatalog(env,context);
      if (!ready) generation = active?.generation ?? fallback.manifest.generation;

      // A browser holding this exact manifest needs only the ready pointer
      // to revalidate it. Do not load the archive again on a cold edge.
      if (manifest && request.headers.get("If-None-Match")?.trim() !== "*" &&
          matchesEtag(request, '"manifest-' + generation + '"'))
        return manifestResponse(request,env,{generation},publicRequest);

      // The ready generation partitions completed responses, including POSTs.
      const responseCache = !snapshot && publicRequest && (["GET", "HEAD"].includes(request.method) || (post && d1)) &&
        context?.waitUntil ? edge : null;
      let responseKey;
      if (responseCache) {
        const cacheUrl = new URL(url);
        if (manifest || post) cacheUrl.search = "";
        // Keep POST bodies separate from caller-controlled GET parameters.
        if (post) cacheUrl.searchParams.set("__catalog_body",bodyHash ?? await sha256Hex(encoder.encode(postBody)));
        else cacheUrl.searchParams.delete("__catalog_body");
        if (graphql) cacheUrl.searchParams.set("__catalog_graphql","v2");
        let cacheGeneration = ready?.active.generation ?? generation;
        cacheUrl.searchParams.set("__catalog_generation",cacheGeneration);
        cacheUrl.searchParams.set("__catalog_origin",allowedCorsOrigin(request,env) ?? "");
        responseKey = new Request(cacheUrl);
        const usable = response => response && (!browse || (state.epoch === epoch &&
          response.headers.get("X-Catalog-Generation") === cacheGeneration));
        let cached = await cacheMatch(responseCache,responseKey);
        if (ready && !usable(cached)) {
          // A hint can locate a completed response, never authorize building
          // one. Resolve the current sequence in the bookmarked read session.
          cached = undefined;
          acceptPrimary(await d1.readActive());
          generation = active.generation;
          if (generation !== cacheGeneration) {
            cacheGeneration = generation;
            cacheUrl.searchParams.set("__catalog_generation",generation);
            responseKey = new Request(cacheUrl);
            cached = await cacheMatch(responseCache,responseKey);
          }
        }
        if (usable(cached)) {
          if (cached.status === 200) publishReady();
          // Followers repeat the edge lookup in their own I/O context. Only a
          // fresh primary read can supply a new start time for this flight.
          if (cached.status === 200 && flight && active !== ready?.active)
            flight.edgeHint = {epoch,started,active,bookmark};
          const conditional = matchesEtag(request, cached.headers.get("ETag"));
          if (manifest) {
            const headers = new Headers(cached.headers);
            headers.set("Cache-Control", CATALOG_CACHE_CONTROL);
            // The edge entry is keyed by generation. Start the public TTL when served.
            headers.delete("Age");
            headers.delete("Date");
            return new Response(conditional || isHead ? null : cached.body, {status: conditional ? 304 : 200, headers});
          }
          if (conditional) return new Response(null, {status:304,headers:cached.headers});
          return headSafe(cached);
        }
      }

      if (snapshot) {
        if (!snapshotMatch) throw new CatalogError("Catalog file not found",404);
        const [, requestedGeneration, name] = snapshotMatch;
        let document;
        if (requestedGeneration === generation) {
          document = (await d1.initialize(active)).document;
        } else {
          if (!active.requested_manifest_key) throw new CatalogError("Catalog generation unavailable",404);
          const stored = await readArchive(env.ARCHIVE,"get",active.requested_manifest_key);
          if (!stored) throw new CatalogError("Catalog snapshot unavailable",503);
          document = await readCatalogDocument(stored,requestedGeneration);
        }
        if (!Object.hasOwn(document.manifest.files,name)) throw new CatalogError("Catalog file not found",404);
        const digest = d1.fileDigest(document,name);
        const objectKey = "objects/" + digest;
        const headers = {...corsHeaders(request,env),"Content-Type":"application/json",
          "Cache-Control":publicRequest ? "public,max-age=31536000,immutable" : "no-store","ETag":'"'+digest+'"',
          "X-Catalog-Generation":requestedGeneration,"X-Content-Type-Options":"nosniff"};
        const conditional = matchesEtag(request, headers.ETag);
        if ((conditional || isHead) && env.ARCHIVE.head) {
          if (!await readArchive(env.ARCHIVE,"head",objectKey)) throw new CatalogError("Catalog object unavailable",503);
          return new Response(null,{status:conditional ? 304 : 200,headers});
        }
        const object = await readArchive(env.ARCHIVE,"get",objectKey);
        if (!object) throw new CatalogError("Catalog object unavailable",503);
        if (conditional || isHead) return new Response(null,{status:conditional ? 304 : 200,headers});
        const response = new Response(object.body ?? JSON.stringify(await readArchive(object,"json")),{headers});
        if (snapshotCache)
          context.waitUntil(cachePut(snapshotCache,snapshotKey,response.clone()));
        return response;
      }

      const patchPage = ["/catalog/patches", "/catalog/patches/"].includes(url.pathname);
      const catalog = d1 ? await d1.initialize(active, {patchPage}) : fallback;
      if (manifest) {
        const response = manifestResponse(request,env,catalog.manifest,publicRequest);
        if (responseCache && !isHead && response.status === 200) {
          const cached = new Response(response.clone().body, response);
          cached.headers.set("Cache-Control", "public, max-age=900");
          context.waitUntil(cachePut(responseCache,responseKey,cached));
        }
        return response;
      }
      let result;
      let cacheable = !graphql && publicRequest;
      if (graphql) {
        if (!post && !payload) payload = getQueryPayload(url);
        result = await runGraphQL(catalog, payload, {
          preparedQuery,
          onCacheableQuery: () => { cacheable = publicRequest; }
        });
      } else result = await withPostgresLocale(catalog.regexLocale ?? "en_US.utf8",
        () => rest(catalog, url, env, d1 && publicRequest && context?.waitUntil ?
          allowedCorsOrigin(request,env) ?? "" : undefined));
      cacheable &&= !result.errors;
      const response = await jsonResponse(request, env, result, 200, generation, cacheable,
        flight && ((body,headers)=>remember(state,key,flight,epoch,body,headers)));
      if (cacheable && response.status === 200) publishReady();
      if (responseCache && !isHead && response.status === 200 && cacheable && (!browse || state.epoch === epoch))
        context.waitUntil(cachePut(responseCache,responseKey,response.clone()));
      return response;
    } catch (error) {
      const failure = d1Failure(error);
      if (failure) {
        const stale = flight && staleBrowse(state,key,flight,epoch,request.method === "HEAD");
        console.warn({catalog_failure:failure.code,route:routeGroup(url.pathname),
          status:stale ? 200 : 503,stale:Boolean(stale),elapsed_ms:Date.now()-received});
        if (stale) return stale;
        // A replacement can finish in the same epoch before followers poll.
        // Only the current owner may publish a failure to those followers.
        if (flight && state.flights.get(key) === flight) {
          flight.failure = failure;
          flight.generation = generation;
        }
        return browseUnavailable(request,env,generation,failure);
      }
      const status = error instanceof CatalogError ? error.status : 503;
      const message = error instanceof CatalogError ? error.message : "Catalog request failed; retry shortly";
      if (status < 500) return jsonResponse(request, env, { error: message }, status, generation, false);
      const code = failureCode(error);
      console.warn({catalog_failure:code,route:routeGroup(url.pathname),status,elapsed_ms:Date.now()-received});
      return jsonResponse(request, env, {error:message,code}, status, generation, false);
    } finally {
      if (flight) endBrowse(state,key,flight);
    }
  }
};
