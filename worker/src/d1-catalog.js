import {readArchive} from "./availability.js";
import {browseState, readActive, withdrawActive} from "./browse-cache.js";
import {guardD1Read} from "./d1-guard.js";
import { ARCHIVE_OFFSET_BUDGET, Catalog, CatalogError, bundleImages, canonicalBundleType, compareValues, isInternalPatch, matches, mayHaveInternalPatches, normalizeSource, pagination, patchMatchesText, patchPackages, selectRows, sortKeys } from "../../shared/catalog.js";
import { execute, getArgumentValues, getNamedType, GraphQLError, valueFromAST } from "graphql";

const relations = {
  source: { bundles: ["bundle", "id", "source_fk"], source_metadatum: ["source_metadata", "id", "source_fk"] },
  source_metadata: { source: ["source", "source_fk", "id"] },
  bundle: { source: ["source", "source_fk", "id"], patches: ["patch", "id", "bundle_fk"] },
  patch: { bundle: ["bundle", "bundle_fk", "id"], patch_packages: ["patch_package", "id", "patch_fk"] },
  package: { patch_packages: ["patch_package", "id", "package_fk"] },
  patch_package: { package: ["package", "package_fk", "id"], patch: ["patch", "patch_fk", "id"] }
};
const kinds = new Set(["source", "source_metadata", "bundle", "patch", "package",
  "patch_package", "app", "refresh_jobs", "history_release", "history_source"]);
const aggregateOperations = ["min","max","avg","sum","stddev","stddev_pop","stddev_samp","variance","var_pop","var_samp"];
// Singular relationships resolve to exactly one visible row per parent value,
// so concurrent GraphQL lookups can share one IN query per microtask.
const singleRelations = new Set(["source:source_metadata", "source_metadata:source",
  "bundle:source", "patch:bundle", "patch_package:package", "patch_package:patch"]);
const imageColumn = field => field === "icon_url" || field === "owner_avatar_url";
function scopedBundleDate({where, order_by}) {
  const source = where?.source, metadata = source?.source_metadatum;
  const scoped = where?.id?._eq != null || source?.url?._eq != null || source?.url?._in?.length ||
    (metadata?.owner_name?._eq != null && metadata?.repo_name?._eq != null);
  return scoped && order_by.every(order => Object.keys(order).every(key => key === "created_at" || key === "id"));
}

// Float literals can overflow during coercion. JSON would collapse both signs
// of infinity into null. A GraphQL input field name cannot contain '$'.
export function queryKey(value) {
  return JSON.stringify(value, (_, item) => typeof item === "number" && !Number.isFinite(item) ?
    {$number:String(item)} : item);
}

// Normalize only the cache key. The query still runs with the original filter.
// AND and OR are unordered, including the implicit AND between sibling fields.
function dateLogicalKey(op, terms) {
  const identity = op === "_and";
  const unique = new Map();
  for (const term of terms) {
    if (term === identity) continue;
    if (term === !identity) return !identity;
    for (const part of term[0] === op ? term[1] : [term]) unique.set(queryKey(part), part);
  }
  if (!unique.size) return identity;
  if (unique.size === 1) return unique.values().next().value;
  return [op, [...unique.keys()].sort().map(key => unique.get(key))];
}

const inverseComparison = {
  _eq:"_neq", _neq:"_eq", _in:"_nin", _nin:"_in", _lt:"_gte", _gte:"_lt", _gt:"_lte", _lte:"_gt",
  _like:"_nlike", _nlike:"_like", _ilike:"_nilike", _nilike:"_ilike", _similar:"_nsimilar", _nsimilar:"_similar",
  _regex:"_nregex", _nregex:"_regex", _iregex:"_niregex", _niregex:"_iregex"
};
function negateDateKey(term) {
  if (typeof term === "boolean") return !term;
  if (term[0] === "_not") return term[1];
  if (term[0] === "_and" || term[0] === "_or")
    return dateLogicalKey(term[0] === "_and" ? "_or" : "_and", term[1].map(negateDateKey));
  // NOT EXISTS is not EXISTS with a negated child. Only invert scalar comparisons.
  const op = term.at(-2);
  if (op === "_is_null") return [...term.slice(0,-1), !term.at(-1)];
  if (inverseComparison[op]) return [...term.slice(0,-2), inverseComparison[op], term.at(-1)];
  return ["_not", term];
}

function dateComparisonTerms(key, comparison) {
  const terms = [];
  for (const [op, value] of Object.entries(comparison)) {
    // Null comparison operands other than _is_null still produce SQL UNKNOWN.
    if (op === "_is_null" && value == null) continue;
    if ((op === "_in" || op === "_nin") && Array.isArray(value)) {
      const members = [...new Set(value)].sort();
      if (!members.length) terms.push(op === "_nin");
      else if (members.length === 1) terms.push([...key, op === "_in" ? "_eq" : "_neq", members[0]]);
      else terms.push([...key, op, members]);
    } else terms.push([...key, op, value]);
  }
  return terms;
}

function dateFilterKey(where, kind) {
  const terms = [];
  for (const [field, condition] of Object.entries(where)) {
    if (condition == null) continue;
    const target = relations[kind]?.[field]?.[0];
    if (field === "_and" || field === "_or") {
      terms.push(dateLogicalKey(field, condition.map(item => dateFilterKey(item, kind))));
    } else if (field === "_not") {
      terms.push(negateDateKey(dateFilterKey(condition, kind)));
    } else if (target) {
      // Keep each EXISTS separate: two predicates may match different children.
      terms.push([field, dateFilterKey(condition, target)]);
    } else if (field.endsWith("_aggregate")) {
      const child = relations[kind][field.slice(0,-10)][0];
      for (const [op, args] of Object.entries(condition)) {
        if (args == null) continue;
        // Count tests column tuples for equality. Without columns it counts rows.
        const columns = op === "count" ? [...new Set(args.arguments ?? [])].sort() : args.arguments;
        const distinct = Boolean(args.distinct && columns.length && !["min","max","bool_and","bool_or"].includes(op));
        const key = [field, op, columns, distinct, dateFilterKey(args.filter ?? {}, child)];
        terms.push(...dateComparisonTerms(key, args.predicate));
      }
    } else {
      terms.push(...dateComparisonTerms([field], condition));
    }
  }
  return dateLogicalKey("_and", terms);
}

function bundleOrderKey(orderBy) {
  // A repeated column can only compare rows that tied on its first occurrence.
  const order = new Map();
  for (const {path, direction} of sortKeys(orderBy)) {
    const field = path.join(".");
    if (!order.has(field)) order.set(field,
      direction === "asc_nulls_last" ? "asc" : direction === "desc_nulls_first" ? "desc" : direction);
  }
  return order.size ? [...order] : [["id", "asc"]];
}

function bundleDateKey({where, order_by}) {
  return [dateFilterKey(where ?? {}, "bundle"), bundleOrderKey(order_by)];
}

function distinctKey(columns) {
  return columns?.length ? [...new Set(columns)].sort() : null;
}

export function bundlePageKey({where, order_by, distinct_on, offset, limit}) {
  return queryKey([where ?? {}, bundleOrderKey(order_by),
    distinctKey(distinct_on), offset ?? 0, limit ?? 25]);
}

function usesBundleImages(kind, expression) {
  if (Array.isArray(expression)) return expression.some(item=>usesBundleImages(kind,item));
  if (!expression || typeof expression !== "object") return false;
  return Object.entries(expression).some(([key,value])=>{
    if (kind === "bundle" && (imageColumn(key) ||
        (["arguments","distinct_on"].includes(key) && Array.isArray(value) && value.some(imageColumn)))) return true;
    const target = relations[kind]?.[key.replace(/_aggregate$/,"")]?.[0];
    return usesBundleImages(target ?? kind,value);
  });
}
const safe = /^[a-zA-Z_][a-zA-Z_0-9]*$/;
const col = (alias, field) => {
  if (!safe.test(field)) throw new CatalogError("Invalid query field");
  return "json_extract(" + alias + ".data,'$." + field + "')";
};
// Public family filters must also match older rows published before normalization.
// Keep the accepted suffix alphabet in sync with canonicalBundleType.
export function bundleFamilyColumn(alias) {
  const type = col(alias, "bundle_type");
  const suffix = `substr(${type},8) NOT GLOB '*[^A-Za-z0-9._-]*'`;
  return `(CASE WHEN ${type}='ReSeam' OR (${type} GLOB 'Re[Ss]eam:?*' AND ${suffix}) THEN 'Reseam'
    WHEN ${type} GLOB 'Morphe:?*' AND ${suffix} THEN 'Morphe:V1'
    WHEN ${type}='ReVanced:V3' THEN 'ReVanced:v21'
    WHEN ${type}='ReVanced:V4' THEN 'ReVanced:v22' ELSE ${type} END)`;
}
function recordRow(data, kind, archived, patchCount) {
  const row = JSON.parse(data);
  if (patchCount !== undefined) row.patch_count = patchCount;
  if (!archived && kind === "bundle") row.bundle_type = canonicalBundleType(row.bundle_type);
  // Legacy imports copied the full version list onto every single-version row.
  if (!archived && kind === "package") delete row.versions;
  return {...row, __kind: kind, __archived: archived};
}
// These kinds store their public catalog ID as the primary-key record_key.
// Matching the key column avoids scanning every visible row's JSON body.
const keyedKinds = new Set(["source", "bundle", "patch"]);
export const catalogIdColumn = (kind, alias) =>
  keyedKinds.has(kind) ? alias + ".record_key" : col(alias, "catalog_id");
const wideFilter = sql => sql.length > 65536 || (sql.match(/ AND | OR /g)?.length ?? 0) > 512;

class Unsupported extends CatalogError {
  constructor() {super("Historical query uses an unsupported filter or ordering; use equality, membership and numeric ordering",422);}
}

const patchQuery = q => (q ?? "").toLowerCase();

// SQLite lower() folds ASCII only. Keep non-ASCII candidates for the exact JS check.
function patchTextFilter(q, bindings) {
  if (q.length > 512) throw new CatalogError("Search text too long");
  if (!q) return "";
  const text = "COALESCE(" + col("r","name") + ",'')||' '||COALESCE(" + col("r","description") + ",'')";
  const nonAscii = text + " GLOB '*[^ -~]*'";
  if (/[^\x00-\x7f]/.test(q)) return " AND " + nonAscii;
  bindings.push(q);
  return " AND (instr(lower(" + text + "),?)>0 OR " + nonAscii + ")";
}

const MAX_PATCH_ROWS = 5000;
function recordPageSQL(from, order, projection, probeLimit, preferFilter = false) {
  // A shortened reservation has no room for a sentinel body. Count only the
  // requested keys plus one, then drop the extra key before loading any JSON.
  let keys = `SELECT r.kind,r.record_key,r.from_seq${from} ORDER BY ${preferFilter ? "+" : ""}${order} LIMIT ? OFFSET ?`;
  if (probeLimit) {
    keys = `SELECT *, count(*) OVER () > ${probeLimit} AS overflow FROM (${keys}) LIMIT ${probeLimit}`;
    projection += ", page.overflow";
  }
  return `SELECT r.data${projection} FROM (${keys}) AS page ` +
    "CROSS JOIN catalog_records r ON r.kind=page.kind AND r.record_key=page.record_key AND r.from_seq=page.from_seq " +
    "ORDER BY " + order;
}

function checkedPatchRows(rows, previous = 0) {
  if (rows.length + previous > MAX_PATCH_ROWS)
    throw new CatalogError("Query exceeds catalog budget; narrow the source or package filter",422);
  return rows;
}

const documentCaches = new WeakMap();
const MAX_CACHED_DOCUMENT_BYTES = 12 * 1024 * 1024;

export async function readCatalogDocument(object, generation) {
  const stored = await readArchive(object,"json");
  if (stored?.manifest?.generation !== generation)
    throw new CatalogError("Catalog generation mismatch",503);
  // Compact generations omit the copy of manifest digests and list only extra files.
  const {manifest} = stored;
  const files = stored.files ?? stored.extra_files;
  if ([manifest.files, files].some(index => !index || typeof index !== "object" || Array.isArray(index)))
    throw new CatalogError("Catalog file index unavailable",503);
  return {manifest, files, compact: !stored.files, patchIndexesAligned: stored.patch_indexes_aligned === true};
}

export class D1Catalog extends Catalog {
  #releaseRows;
  #readSavedDocument;
  #documentSizes;
  constructor(env, {cacheDocuments = false, bookmark = "first-primary"} = {}) {
    super("https://catalog.invalid/", fetch);
    this.env = env;
    this.cacheDocuments = cacheDocuments;
    const db = env.DB;
    let session, primary, verified, retried = false;
    const open = mode => db.withSession ? db.withSession(mode) : db;
    // An incoming hint permits replica routing, but cannot establish freshness.
    // Only the bookmark issued by this request's primary read can pin data reads.
    this.bookmark = () => verified;
    this.pinGeneration = () => {
      const marker = primary?.getBookmark?.();
      verified = undefined;
      if (typeof marker === "string" && marker.trim() && !/^first-(primary|unconstrained)$/i.test(marker.trim()))
        verified = marker;
      session = bookmark !== "first-primary" && verified ? undefined : primary;
    };
    const connection = freshness => {
      if (freshness) return primary = open("first-primary");
      return session ??= open(verified ?? "first-primary");
    };
    this.queryCache = new Map();
    this.relationLoads = new Map();
    this.historicalFallbacks = new Map();
    this.archiveStats = new Map();
    this.fallbackWindows = new Set();
    this.materializedArchiveRows = 0;
    this.bundleDateCandidates = new Map();
    this.bundleDateOrders = new Map();
    this.bundleDateResults = new Map();
    this.bundleDateQueue = Promise.resolve();
    this.remainingBundleKeys = 30000;
    this.scannedOffsetRows = 0;
    let remainingQueries = 300;
    this.remainingQueries = () => remainingQueries;
    // Reserve budget and cache promises immediately, but check the breaker
    // only when a binding call can start. A batch takes one slot.
    const waiting = [];
    let activeReads = 0;
    async function withReadSlot(read) {
      if (activeReads < 4) activeReads++;
      else await new Promise(resolve => waiting.push(resolve));
      try {
        return await read();
      } finally {
        const next = waiting.shift();
        if (next) next(); // Transfer the slot directly to the oldest waiter.
        else activeReads--;
      }
    }
    const dispatch = (read,options) => withReadSlot(() => guardD1Read(db,read,options));
    // Preserve the budget of the displaced, request-cached lookup. Archive
    // failures must never count against the D1 circuit breaker.
    let documents;
    this.#readSavedDocument = (row,offset,limit) => {
      if (!(documents ??= new Set()).has(row.id)) {
        if (remainingQueries < 1) throw new CatalogError("Query exceeds database budget",422);
        remainingQueries--;
        documents.add(row.id);
      }
      return withReadSlot(() => this.#documentRange(row,offset,limit));
    };
    // Only group independent reads. Charge both statements before dispatch and
    // share their results with ordinary all() calls in this request.
    this.readPair = (queries, binding) => {
      const keys = queries.map(sql => queryKey([sql,[binding],"all"]));
      if (!(session ?? db).batch || keys.some(key => this.queryCache.has(key)))
        return Promise.all(queries.map(sql => this.db.prepare(sql).bind(binding).all()));
      if (remainingQueries < queries.length) throw new CatalogError("Query exceeds database budget",422);
      remainingQueries -= queries.length;
      const result = dispatch(() => {
        const reader = connection(false);
        return reader.batch(queries.map(sql => reader.prepare(sql).bind(binding)));
      }, {mode:"batch"});
      return Promise.all(keys.map((key,index) => {
        const row = result.then(rows => rows[index]);
        this.queryCache.set(key,row);
        return row;
      }));
    };
    this.db = {prepare: (sql, freshness = false) => {
      let bindings = [];
      const run = (mode, cache = true, offset = 0) => {
        const key = cache && queryKey([sql,bindings,mode]);
        if (cache && this.queryCache.has(key)) return this.queryCache.get(key);
        if (offset) this.chargeOffset(offset);
        if (--remainingQueries < 0) throw new CatalogError("Query exceeds database budget",422);
        const args = bindings;
        const retry = () => {
          if (retried || remainingQueries < 1 || !/^\s*SELECT\b/i.test(sql) || sql.includes(";")) return false;
          retried = true;
          remainingQueries--;
          return true;
        };
        const result = dispatch(() => {
          const statement = connection(freshness).prepare(sql);
          return (args.length ? statement.bind(...args) : statement)[mode]();
        }, {mode,retry,sql});
        if (cache) this.queryCache.set(key,result);
        return result;
      };
      const wrapper = {bind(...args) {bindings=args;return wrapper;},
        all:offset=>run("all",true,offset), first:offset=>run("first",true,offset),
        scan:()=>run("all",false)};
      return wrapper;
    }};
  }
  async activeGeneration(requestedGeneration) {
    return (await this.readActive(requestedGeneration)).active;
  }
  readActive(requestedGeneration) {
    // A repeated request-local lookup is not a new primary observation.
    const key = "active:" + (requestedGeneration || "");
    if (!this.queryCache.has(key)) this.queryCache.set(key,
      readActive(browseState(this.env.DB), () => this.#loadActive(requestedGeneration)));
    return this.queryCache.get(key);
  }
  async #loadActive(requestedGeneration) {
    const select = "SELECT g.seq,g.generation,g.manifest_key";
    const from = " FROM catalog_state s JOIN catalog_generations g ON g.seq=s.active_seq";
    const where = " WHERE s.id=1 AND g.status='ready'";
    const active = requestedGeneration ? await this.db.prepare(
      select + ",r.manifest_key AS requested_manifest_key" + from +
      " LEFT JOIN catalog_generations r ON r.generation=? AND r.status='ready'" + where, true
    ).bind(requestedGeneration).first() : await this.db.prepare(select + from + where, true).first();
    if (!active || !Number.isSafeInteger(active.seq) || active.seq < 1) {
      withdrawActive(browseState(this.env.DB));
      throw new CatalogError(active ? "Invalid catalog sequence" : "D1 catalog has not been imported",503);
    }
    this.pinGeneration();
    return active;
  }

  async initialize(active, {patchPage = false} = {}) {
    active ??= await this.activeGeneration();
    this.seq = active.seq;
    // The bundle patch endpoint reads only versioned D1 rows. Pin the ready
    // sequence and generation without downloading the R2 file index per page.
    if (patchPage) {
      this.manifest = {generation:active.generation};
      return this;
    }
    const archive = this.env.ARCHIVE;
    const key = active.generation + ":" + active.manifest_key;
    let entry;
    if (this.cacheDocuments) {
      entry = documentCaches.get(archive);
      if (entry?.key !== key) {
        entry = {key};
        documentCaches.set(archive, entry);
      }
    }
    if (entry?.document) {
      this.document = entry.document;
    } else {
      const object = await readArchive(archive,"get",active.manifest_key);
      if (!object) throw new CatalogError("Catalog snapshot unavailable",503);
      this.document = await readCatalogDocument(object,active.generation);
      // Share only resolved data between requests. Keep one ready document per
      // binding, bounded by its stored size, without retaining publication metadata.
      if (entry && object.size <= MAX_CACHED_DOCUMENT_BYTES) entry.document = this.document;
    }
    this.manifest = this.document.manifest;
    return this;
  }

  fileDigest(document, name) {
    const metadata = document.manifest.files;
    const digest = document.compact && Object.hasOwn(metadata,name) ?
      metadata[name]?.sha256 : document.files[name];
    if (typeof digest === "string" && /^[a-f0-9]{64}$/.test(digest) &&
        (!Object.hasOwn(metadata,name) || digest === metadata[name]?.sha256))
      return digest;
    const archive = this.env.ARCHIVE;
    if (documentCaches.get(archive)?.document === document) documentCaches.delete(archive);
    throw new CatalogError("Catalog file index mismatch",503);
  }

  visible(alias, orderedScan = false) { return (orderedScan ? "+" : "") + alias + ".from_seq<=" + this.seq +
    " AND (" + alias + ".to_seq IS NULL OR " + alias + ".to_seq>" + this.seq + ")"; }
  async file(name) {
    if (!this.loaded.has(name)) this.loaded.set(name, (async () => {
      const digest = this.fileDigest(this.document,name);
      const metadata = this.manifest.files[name];
      this.requests++;
      this.bytes += metadata?.bytes ?? 0;
      if (this.requests > 36 || this.remainingBytes < 0)
        throw new CatalogError("Query exceeds catalog budget; narrow the source or package filter",422);
      const object = await readArchive(this.env.ARCHIVE,"get","objects/" + digest);
      if (!object) throw new CatalogError("Catalog object unavailable", 503);
      return readArchive(object,"json");
    })());
    try { return await this.loaded.get(name); }
    catch (error) { this.loaded.delete(name); throw error; }
  }
  publicInventoryFilter() {
    return "p.kind='patch' AND " + this.visible("p") +
      " AND json_extract(p.data,'$.hidden') IS NOT 1 AND json_extract(p.data,'$.loader_excluded') IS NOT 1";
  }
  queryColumn(kind, alias, field, publicOnly) {
    if (kind === "bundle" && (field === "bundle_family" || publicOnly && field === "bundle_type"))
      return bundleFamilyColumn(alias);
    const column = col(alias, field);
    if (kind !== "bundle" || field !== "patch_count" || !publicOnly || !this.deriveBundleCounts) return column;
    // Unary + removes the key's TEXT affinity. Without it SQLite scans every
    // visible patch instead of using the catalog_bundle expression index.
    return `(CASE WHEN ${bundleFamilyColumn(alias)} IN ('Reseam','Morphe:V1') AND
      (${col(alias,"metadata_status")}='verified' OR ${column}>0) THEN
      (SELECT COUNT(*) FROM catalog_records p WHERE ${this.publicInventoryFilter()}
       AND json_extract(p.data,'$.bundle_id')=+${alias}.record_key) ELSE ${column} END)`;
  }
  countProjection(kind, archived) {
    return this.deriveBundleCounts && kind === "bundle" && !archived ?
      "," + this.queryColumn(kind, "r", "patch_count", true) + " AS public_count" : "";
  }
  where(kind, where = {}, alias = "r", bindings = [], depth = 0, publicOnly = false) {
    if (depth > 12) throw new CatalogError("Filter nesting limit exceeded");
    if (where != null && (typeof where !== "object" || Array.isArray(where)))
      throw new CatalogError("Invalid filter");
    const terms = [];
    for (const [field, condition] of Object.entries(where ?? {})) {
      if (condition == null) continue;
      if (field === "_and" || field === "_or") {
        if (!Array.isArray(condition)) throw new CatalogError("Logical filters must be arrays");
        const items = condition.map(item => item == null ? "1" : this.where(kind, item, alias, bindings, depth + 1, publicOnly));
        terms.push("(" + (items.join(field === "_and" ? " AND " : " OR ") ||
          (field === "_and" ? "1" : "0")) + ")");
      } else if (field === "_not") {
        terms.push("NOT (" + this.where(kind, condition, alias, bindings, depth + 1, publicOnly) + ")");
      } else if (relations[kind]?.[field]) {
        const [target, parentKey, childKey] = relations[kind][field];
        // Alias scope follows SQL nesting, independent of the user filter depth.
        const child = alias + "r";
        terms.push("EXISTS(SELECT 1 FROM catalog_records " + child +
          " WHERE " + child + ".kind='" + target + "' AND " + this.visible(child) +
          " AND " + col(child, childKey) + "=" + col(alias, parentKey) +
          " AND " + this.filter(target, {where:condition,include_archived:!publicOnly},
            bindings, child, depth + 1, kind) + ")");
      } else {
        // Images are derived from the source, not stored in the bundle JSON.
        if (field.endsWith("_aggregate") || (kind === "bundle" && imageColumn(field))) throw new Unsupported();
        const expression = this.queryColumn(kind, alias, field, publicOnly);
        // String IDs compare identically against record_key and use the primary key.
        const keyed = field === "catalog_id" && keyedKinds.has(kind) ? alias + ".record_key" : null;
        for (const [op, value] of Object.entries(condition ?? {})) {
          if (value === undefined) continue;
          if (op === "_is_null") {
            if (value == null) continue;
            terms.push(expression + (value ? " IS NULL" : " IS NOT NULL"));
          } else if (op === "_in" || op === "_nin") {
            if (value == null) { terms.push("CAST(NULL AS INTEGER)"); continue; }
            if (!Array.isArray(value) || value.length > 80) throw new Unsupported();
            if (!value.length) terms.push(op === "_in" ? "0" : "1");
            else {
              bindings.push(...value.map(v => typeof v === "boolean" ? Number(v) : v));
              terms.push((keyed && value.every(v => typeof v === "string") ? keyed : expression) +
                (op === "_in" ? " IN (" : " NOT IN (") +
                value.map(() => "?").join(",") + ")");
            }
          } else if (["_eq", "_neq", "_gt", "_gte", "_lt", "_lte"].includes(op)) {
            // Text ordering must keep the existing PostgreSQL locale semantics.
            if (typeof value === "string" && !["_eq", "_neq"].includes(op))
              throw new Unsupported();
            bindings.push(typeof value === "boolean" ? Number(value) : value);
            const target = keyed && typeof value === "string" && ["_eq", "_neq"].includes(op) ? keyed : expression;
            terms.push(target + ({_eq:"=",_neq:"<>",_gt:">",_gte:">=",_lt:"<",_lte:"<="}[op]) + "?");
          } else throw new Unsupported();
        }
      }
    }
    return terms.join(" AND ") || "1";
  }
  orderTerms(args, alias, kind) {
    const result = new Map();
    for (const order of Array.isArray(args.order_by) ? args.order_by : args.order_by ? [args.order_by] : []) {
      for (const [field, direction] of Object.entries(order)) {
        if (typeof direction !== "string") throw new Unsupported();
        // Numeric IDs and ISO/text dates cover Android discovery. Locale sorts use fallback.
        if (!["id", "catalog_id", "source_fk", "bundle_fk", "patch_fk", "package_fk", "patch_count"].includes(field))
          throw new Unsupported();
        if (!/^(asc|desc)(_nulls_(first|last))?$/.test(direction)) throw new Unsupported();
        const descending = direction.startsWith("desc");
        const nulls = direction.endsWith("first") || direction === "desc" ? "FIRST" : "LAST";
        const column = field === "catalog_id" ? catalogIdColumn(kind, alias) :
          this.queryColumn(kind, alias, field, !args.include_archived);
        if (!result.has(column)) result.set(column,{column,descending,nulls});
      }
    }
    if (kind === "patch_package") {
      // Match selectRows: the text record key does not preserve numeric pair order.
      for (const field of ["patch_fk","package_fk"]) {
        const column = col(alias,field);
        if (!result.has(column)) result.set(column,{column});
      }
      return [...result.values(),{column:alias+".record_key"}];
    }
    const terms = [...result.values()];
    if (!terms.length) terms.push({column:col(alias,"id"),nulls:"LAST"});
    terms.push({column:"CAST(" + col(alias,"id") + " AS TEXT)"},{column:alias + ".record_key"});
    return terms;
  }
  order(args, alias = "r", kind = null) {
    return this.orderTerms(args,alias,kind).map(({column,descending,nulls}) =>
      column + (descending ? " DESC" : " ASC") + (nulls ? " NULLS " + nulls : "")).join(",");
  }
  filter(kind, args, bindings, alias = "r", depth = 0, parent = null) {
    const predicate = this.where(kind, args.where, alias, bindings, depth, !args.include_archived);
    // A visible row already guarantees visibility of its ancestors and its own
    // package links. Reverse lookups can also match retired or hidden siblings.
    if (args.include_archived || singleRelations.has(parent + ":" + kind) ||
        (parent === "patch" && kind === "patch_package")) return predicate;
    const visibility = this.visibilityFilter(kind);
    return visibility ? predicate + " AND " + this.where(kind, visibility, alias, bindings) : predicate;
  }
  visibilityFilter(kind) {
    const bundle = {source:{enabled:{_eq:true}},_or:[
      {availability:{_is_null:true}}, {availability:{_neq:"unavailable"}}
    ]};
    const patch = {
      bundle,
      _and: [
        {_or:[{hidden:{_is_null:true}}, {hidden:{_neq:true}}]},
        {_or:[{loader_excluded:{_is_null:true}}, {loader_excluded:{_neq:true}}]}
      ]
    };
    return kind === "bundle" ? bundle :
      kind === "patch" ? patch :
      kind === "patch_package" ? {patch} :
      kind === "package" ? {patch_packages:{patch}} : null;
  }
  relationRows(kind, args, extra, parentKind) {
    if (!extra || extra.value == null || !singleRelations.has(parentKind + ":" + kind))
      return this.rows(kind, args, extra);
    // Filters, ordering and pagination are uncommon on singular GraphQL
    // relationships; fall back to the exact rows() path when present.
    if (Object.keys(args ?? {}).some(key => key !== "include_archived" && key !== "allowZeroLimit"))
      return this.rows(kind, args, extra);
    const archived = Boolean(args?.include_archived);
    const key = kind + ":" + extra.field + ":" + archived;
    let batch = this.relationLoads.get(key);
    if (!batch) {
      batch = {kind, field: extra.field, archived, pending: new Map(), scheduled: false};
      this.relationLoads.set(key, batch);
    }
    return new Promise((resolve, reject) => {
      const waiting = batch.pending.get(extra.value);
      if (waiting) waiting.push({resolve, reject});
      else batch.pending.set(extra.value, [{resolve, reject}]);
      if (!batch.scheduled) {
        batch.scheduled = true;
        queueMicrotask(() => this.flushRelationRows(key, batch));
      }
    });
  }
  async flushRelationRows(key, batch) {
    // Replace the batch before yielding so later lookups join a fresh one.
    this.relationLoads.delete(key);
    const found = new Map();
    try {
      const values = [...batch.pending.keys()];
      for (let offset = 0; offset < values.length; offset += 80) {
        const chunk = values.slice(offset, offset + 80);
        const rows = await this.rows(batch.kind, {where: {[batch.field]: {_in: chunk}},
          include_archived: batch.archived, limit: chunk.length});
        for (const row of rows) {
          const value = row[batch.field];
          if (!found.has(value)) found.set(value, []);
          found.get(value).push(row);
        }
      }
      for (const [value, waiting] of batch.pending)
        for (const waiter of waiting) waiter.resolve(found.get(value) ?? []);
    } catch (error) {
      for (const waiting of batch.pending.values())
        for (const waiter of waiting) waiter.reject(error);
    }
  }
  chargeOffset(offset) {
    if (this.scannedOffsetRows + offset > ARCHIVE_OFFSET_BUDGET)
      throw new CatalogError("Query exceeds database budget",422);
    this.scannedOffsetRows += offset;
  }
  rowFilter(kind, args, bindings, extra) {
    let filter = this.filter(kind,args,bindings);
    // Match preflight: reserve the remaining slots for the cursor, limit and offset.
    if (bindings.length + (extra ? 1 : 0) > 95) throw new Unsupported();
    if (extra) {
      filter += " AND (" + (extra.sql ?? col("r",extra.field)+"=?") + ")";
      bindings.push(...(extra.bindings ?? [extra.value]));
    }
    return filter;
  }
  async rows(kind, args = {}, extra = null, maximum = 100, onOverflow = null) {
    if (!kinds.has(kind)) throw new Unsupported();
    if (args.generation && args.generation !== this.manifest.generation)
      throw new CatalogError("Catalog changed; restart history pagination",409);
    if (args.distinct_on?.length || args.q || args.package_name || args.bundle_id) throw new Unsupported();
    const limit = Number(args.limit ?? 25), offset = Number(args.offset ?? 0);
    const archived = Boolean(args.include_archived) || kind === "history_source";
    if (!Number.isSafeInteger(offset) || offset < 0 || (!archived && !args.allowDeepOffset && offset > 10000))
      throw new CatalogError("limit must be 1–" + maximum + "; offset must be 0–10000");
    if (args.allowZeroLimit && limit === 0) return [];
    if (!Number.isSafeInteger(limit) || limit < 1 || limit > maximum)
      throw new CatalogError("Invalid pagination");
    const bindings = [kind];
    const filter = this.rowFilter(kind,args,bindings,extra);
    const order = this.order(args, "r", kind);
    // Unary + keeps SQLite from walking every numeric ID for sparse latest releases
    // or a batch of source metadata. Sort the matching keys, not the whole history.
    const preferFilter = order.startsWith(col("r","id")) &&
      ((kind === "bundle" && args.where?.is_latest?._eq === true) ||
       (kind === "source_metadata" && args.where?.source_fk?._in?.length));
    // Sort only record identities: retaining full JSON bodies up to a deep offset
    // exhausts D1's sorter memory. Load bodies after the requested page is known.
    const from = " FROM catalog_records r WHERE r.kind=? AND " + this.visible("r") + " AND " + filter;
    const query = recordPageSQL(from, order, this.countProjection(kind, archived), onOverflow && limit, preferFilter);
    // A single top-level archive page must remain reachable even for large tables.
    // Charge its full budget only on execution, not on a repeated cached lookup.
    const cost = archived && !extra ? Math.min(offset, ARCHIVE_OFFSET_BUDGET) : offset;
    const result = await this.db.prepare(query).bind(...bindings, onOverflow ? limit + 1 : limit, offset).all(cost);
    if (result.results[0]?.overflow) onOverflow();
    return result.results.map(item => recordRow(item.data, kind, Boolean(args.include_archived), item.public_count));
  }
  chargeFallbackWindow(key, {distinct_on, offset, limit}) {
    // selectRows compares tuples for equality. Only the set of columns matters.
    const window = queryKey([key, distinctKey(distinct_on), offset, limit]);
    if (!this.fallbackWindows.has(window)) {
      this.chargeOffset(offset);
      this.fallbackWindows.add(window);
    }
  }
  chargeBundleDateWindow(args) {
    // Charge the same window once, even when other fields require the inventory plan.
    // Leave invalid pagination to the field resolver.
    const {offset, limit, distinct_on} = args;
    if (!(offset > 0 && offset <= 10000) || limit != null && (limit <= 0 || limit > 100)) return;
    if (this.document?.patchIndexesAligned || !args.order_by?.some(order => order.created_at)) return;
    this.chargeFallbackWindow(["bundleDate", ...bundleDateKey(args)], {distinct_on, offset, limit:limit ?? 25});
  }
  async bundleDatePage(args) {
    if (args.limit === 0) return [];
    const {offset, limit} = pagination(args);
    this.chargeBundleDateWindow(args);
    const [filter, order] = bundleDateKey(args);
    const scan = queryKey([filter, this.deriveBundleCounts]);
    const key = queryKey([scan, order]);
    // Serialize distinct scans against the remaining key budget. Different
    // orders can sort the same candidates without charging for a second scan.
    if (!this.bundleDateCandidates.has(scan)) {
      const candidates = this.bundleDateQueue.then(() => this.scanBundleDates(args.where));
      this.bundleDateCandidates.set(scan, candidates);
      this.bundleDateQueue = candidates.then(() => undefined, () => undefined);
    }
    if (!this.bundleDateOrders.has(key)) {
      this.bundleDateOrders.set(key, this.bundleDateCandidates.get(scan).then(candidates => {
        // GraphQL dates are collated strings, not timestamps or SQLite binary text.
        const limit = Math.max(1, candidates.length);
        return selectRows(candidates, {order_by:args.order_by, limit}, limit).data.map(row => row.record_key);
      }));
    }
    const keys = await this.bundleDateOrders.get(key);
    const page = keys.slice(offset, offset + limit);
    if (!page.length) return [];
    const body = JSON.stringify(page);
    const projection = this.countProjection("bundle", false);
    const resultKey = projection + body;
    // Cache the decoded rows instead of holding their raw JSON as well.
    if (!this.bundleDateResults.has(resultKey)) {
      const result = this.db.prepare(`SELECT r.data${projection}
        FROM json_each(?) page CROSS JOIN catalog_records r ON r.kind='bundle'
          AND r.record_key=page.value AND ${this.visible("r")} ORDER BY page.key`)
        .bind(body).scan();
      this.bundleDateResults.set(resultKey, result.then(({results}) =>
        results.map(item => recordRow(item.data, "bundle", false, item.public_count))));
    }
    return this.bundleDateResults.get(resultKey);
  }
  async scanBundleDates({source, ...where}) {
    const bindings = [];
    let filter = this.filter("bundle", {where}, bindings);
    // Resolve the source once. A correlated source predicate alone would still
    // walk the entire bundle history for a single stable or prerelease lookup.
    if (source) {
      const selector = this.filter("source", {where:source}, bindings, "s");
      filter += ` AND ${col("r","source_fk")} IN (SELECT ${col("s","id")} FROM catalog_records s
        WHERE s.kind='source' AND ${this.visible("s")} AND ${selector})`;
    }
    // Keep the old scan ceiling of 300 pages of 100 rows without truncating a sort.
    const keys = await this.db.prepare(`SELECT r.record_key, ${col("r","id")} AS id,
      ${col("r","created_at")} AS created_at FROM catalog_records r
      WHERE r.kind='bundle' AND ${this.visible("r")} AND ${filter} LIMIT ?`)
      .bind(...bindings, this.remainingBundleKeys + 1).scan();
    if (keys.results.length > this.remainingBundleKeys) {
      this.remainingBundleKeys = 0;
      throw new CatalogError("Query exceeds database budget",422);
    }
    this.remainingBundleKeys -= keys.results.length;
    return keys.results.map(row => ({...row, __kind:"bundle"}));
  }
  async count(kind, args = {}, extra = null, countArgs = {}) {
    if (args.distinct_on?.length) throw new Unsupported();
    const bindings = [kind];
    const filter = this.rowFilter(kind,args,bindings,extra);
    const columns = countArgs.columns ?? [];
    if (kind === "bundle" && columns.some(imageColumn)) throw new Unsupported();
    const projection = columns.length ?
      columns.map((field,index)=>this.queryColumn(kind,"r",field,!args.include_archived)+" AS v"+index).join(",") : "1";
    const inner = "SELECT " + projection + " FROM catalog_records r WHERE r.kind=? AND " +
      this.visible("r") + " AND " + filter;
    const constrained = args.limit != null || args.offset;
    const archived = Boolean(args.include_archived) || kind === "history_source";
    if (args.limit != null && (!Number.isInteger(args.limit) || args.limit < 0 || args.limit > 100))
      throw new CatalogError("Invalid aggregate limit");
    if (args.offset != null && (!Number.isSafeInteger(args.offset) || args.offset < 0 || (!archived && args.offset > 10000)))
      throw new CatalogError("Invalid aggregate offset");
    const window = inner + (constrained ? " ORDER BY " + this.order(args, "r", kind) + " LIMIT ? OFFSET ?" : "");
    if (constrained) bindings.push(args.limit ?? -1, args.offset ?? 0);
    const projected = columns.length ? "SELECT " + (countArgs.distinct ? "DISTINCT " : "") +
      columns.map((_,index)=>"v"+index).join(",") + " FROM ("+window+") WHERE " +
      columns.map((_,index)=>"v"+index+" IS NOT NULL").join(" AND ") : window;
    return (await this.db.prepare("SELECT COUNT(*) AS n FROM ("+projected+")")
      .bind(...bindings).first(args.offset)).n;
  }
  async scan(kind, where = {}, extra = null, {includeArchived = false} = {}) {
    const bindings=[kind];
    let filter=this.filter(kind,{where,include_archived:includeArchived},bindings);
    if (extra) {filter+=" AND ("+extra.sql+")";bindings.push(...extra.bindings);}
    const result=[];
    let after="";
    while (true) {
      const page=(await this.db.prepare("SELECT r.record_key,r.data"+this.countProjection(kind,includeArchived)+
        " FROM catalog_records r WHERE r.kind=? AND "+this.visible("r")+" AND "+filter+
        " AND r.record_key>? ORDER BY r.record_key LIMIT 100").bind(...bindings,after).all()).results;
      if (includeArchived) {
        // Cached SQL pages can be decoded again for different relationship predicates.
        // Give those copies the same ceiling as 300 uncached pages of 100 records.
        this.materializedArchiveRows += page.length;
        if (this.materializedArchiveRows > 30000) throw new CatalogError("Query exceeds database budget",422);
      }
      for (const item of page) result.push(recordRow(item.data, kind, includeArchived, item.public_count));
      if (page.length<100) break;
      after=page.at(-1).record_key;
    }
    return result;
  }
  async packagePage(args, matches) {
    const bindings = ["package"];
    const from = " FROM catalog_records r WHERE r.kind=? AND " + this.visible("r") + " AND " +
      this.filter("package", {}, bindings);
    const name = col("r", "name"), app = col("r", "app_name");
    // SQLite takes the bare app_name from the row selected by MIN. Match the first
    // non-null label in record-key order, including names retained only in D1.
    const summaries = await this.db.prepare(`SELECT ${name} AS name, ${app} AS app_name,
      MIN(CASE WHEN ${app} IS NOT NULL THEN r.record_key END) AS first_key${from} GROUP BY ${name}`)
      .bind(...bindings).scan();
    // Keep the same Unicode search and ordering as the static catalog.
    const page = selectRows(summaries.results.filter(matches), args);
    if (!page.data.length) return page;
    const selected = new Map(page.data.map(({name}) => [name, {name, versions: new Set()}]));
    // Project only public fields. Some legacy rows carry a full versions array per record.
    const rows = await this.db.prepare(`SELECT ${name} AS name, ${col("r", "version")} AS version,
      ${app} AS app_name, ${col("r", "icon_url")} AS icon_url,
      json_type(r.data,'$.app_name') AS has_label, json_type(r.data,'$.icon_url') AS has_icon${from}
      AND ${name} IN (SELECT value FROM json_each(?)) ORDER BY r.record_key`)
      .bind(...bindings, JSON.stringify([...selected.keys()])).scan();
    for (const item of rows.results) {
      const row = selected.get(item.name);
      if (item.has_label) row.app_name ??= item.app_name;
      if (item.has_icon) row.icon_url ??= item.icon_url;
      if (item.version != null) row.versions.add(String(item.version));
    }
    page.data = [...selected.values()].map(row => ({...row, versions: [...row.versions].sort()}));
    return page;
  }
  async browse(kind, params, args, accept) {
    if (kind==="source") {
      // Apply legacy ID filters in SQL before sorting by public ID. Keep the
      // full rows for alias matching and return the page without another read.
      const sources=await this.scan("source",args.where);
      const candidates=[];
      for (const row of sources) {
        if (accept({...row,id:row.catalog_id,legacy_id:row.id}))
          candidates.push({id:row.catalog_id,url:row.url,repo:row.repo,row});
      }
      const selected=selectRows(candidates,{...args,where:undefined});
      selected.data=await this.restRows(selected.data.map(item=>item.row));
      return selected;
    }
    const sources=await this.scan("source");
    const byId=new Map(sources.map(row=>[row.id,row]));
    const bindings=[kind];
    let filter=this.filter(kind,{where:args.where},bindings);
    if (kind==="bundle") {
      for (const [param,field] of [["package","packages"],["channel","channels"]]) if (params.has(param)) {
        const aliases={any:"latest",latest:"latest",stable:"stable",dev:"dev",prerelease:"dev"};
        const raw=params.get(param),value=param==="channel"?aliases[raw.trim().toLowerCase()]:raw;
        if (typeof value!=="string") throw new CatalogError("Invalid channel");
        filter+=" AND EXISTS(SELECT 1 FROM json_each(r.data,'$."+field+"') WHERE value=?)";
        bindings.push(value);
      }
      const q=(params.get("q")??"").toLowerCase();
      if (q) {
        const sourceIds=sources.filter(row=>(row.url+" "+(row.aliases??[]).join(" ")).toLowerCase().includes(q)).map(row=>row.id);
        const text="COALESCE("+col("r","description")+",'')||' '||COALESCE("+col("r","version")+",'')";
        if (/^[\x00-\x7f]*$/.test(q)) {
          // SQLite lower() folds ASCII only. Include non-ASCII candidates and
          // apply the exact JavaScript predicate below to preserve Unicode matches.
          filter+=" AND (instr(lower("+text+"),?)>0 OR "+text+" GLOB '*[^ -~]*' OR "+
            col("r","source_fk")+" IN (SELECT value FROM json_each(?)))";
          bindings.push(q,JSON.stringify(sourceIds));
        } else {
          filter+=" AND ("+text+" GLOB '*[^ -~]*' OR "+
            col("r","source_fk")+" IN (SELECT value FROM json_each(?)))";
          bindings.push(JSON.stringify(sourceIds));
        }
      }
    }
    const candidates=[];
    let after="";
    while (true) {
      const page=(await this.db.prepare("SELECT r.record_key,r.data FROM catalog_records r WHERE r.kind=? AND "+
        this.visible("r")+" AND "+filter+" AND r.record_key>? ORDER BY r.record_key LIMIT 100")
        .bind(...bindings,after).all()).results;
      const rows=page.map(item=>{
        const raw={...JSON.parse(item.data),__kind:kind};
        const row={...raw,id:raw.catalog_id,legacy_id:raw.id};
        if (kind==="bundle") row.source=byId.get(raw.source_fk);
        return row;
      });
      const verify=kind==="bundle" && (params.has("package") || args.order_by?.patch_count);
      for (const row of verify ? await this.checkedBundles(rows) : rows) {
        if (!accept(row)) continue;
        // Sorting needs only scalar fields; do not retain growing release notes.
        const {description,source,packages,channels,...small}=row;
        candidates.push({id:small.id,version:small.version,created_at:small.created_at,
          patch_count:small.patch_count,url:small.url,repo:small.repo});
      }
      if (page.length<100) break;
      after=page.at(-1).record_key;
    }
    // SQL and accept already applied the filters before reducing rows to sort fields.
    const selected=selectRows(candidates,{...args,where:undefined});
    const wanted=selected.data.map(row=>row.id);
    if (!wanted.length) return selected;
    const data=(await this.db.prepare("SELECT r.data FROM catalog_records r WHERE r.kind=? AND "+
      this.visible("r")+" AND "+catalogIdColumn(kind,"r")+" IN (SELECT value FROM json_each(?))")
      .bind(kind,JSON.stringify(wanted)).all()).results;
    const rows=new Map(data.map(item=>{const row=JSON.parse(item.data);return [row.catalog_id,{...row,__kind:kind}];}));
    // The initial source scan already loaded these rows.
    selected.data=await this.restRows(wanted.map(id=>rows.get(id)),byId);
    if (kind==="bundle") selected.data=await this.checkedBundles(selected.data);
    return selected;
  }
  async legacyBundles(owner, repo, version, mode) {
    const sources=(await this.scan("source")).filter(source=>
      (source.source_metadatum?.owner_name??source.namespace)===owner &&
      (source.source_metadatum?.repo_name??source.repo)===repo && source.enabled!==false);
    const where={};
    if (version==="latest") {
      where.is_latest={_eq:true};
      if (mode!=="latest") where.is_prerelease={_eq:mode==="dev"};
    } else where.version={_eq:version};
    const rows=await this.scan("bundle",where,{sql:col("r","source_fk")+" IN (SELECT value FROM json_each(?))",
      bindings:[JSON.stringify(sources.map(row=>row.id))]});
    return this.restRows(rows,new Map(sources.map(source=>[source.id,source])));
  }
  async sourceIds(identifier) {
    const url = identifier.includes("/") ? normalizeSource(identifier).toLowerCase() : identifier.toLowerCase();
    const rows = await this.db.prepare("SELECT json_extract(r.data,'$.id') AS id FROM catalog_records r " +
      "WHERE r.kind='source' AND " + this.visible("r") +
      " AND (LOWER(json_extract(r.data,'$.url'))=? OR json_extract(r.data,'$.catalog_id')=?" +
      " OR EXISTS(SELECT 1 FROM json_each(r.data,'$.aliases') WHERE value=?))")
      .bind(url,identifier,identifier).all();
    return rows.results.map(row=>row.id);
  }
  async importBundles(sourceUrl, selection = {}) {
    const ids = await this.sourceIds(sourceUrl);
    // rows() applies the public bundle filter, including source visibility.
    const where = {source_fk:{_in:ids}};
    if (selection.latest) where.is_latest = {_eq:true};
    else if (selection.version) where.version = {_eq:selection.version};
    const rows = await this.rows("bundle",{where,limit:100});
    return this.restRows(rows);
  }
  // D1 can verify public inventory even without an R2 manifest on pinned patch pages.
  hasPatchInventory() { return true; }
  async legacyAppIndex() {
    return !this.document?.patchIndexesAligned && !await this.certifiedIndexes();
  }
  async browserBundles(rows) {
    const summaries = await this.checkedBundles(rows);
    // The legacy publisher counted internal exports. A smaller public inventory
    // is complete only if those exports actually account for the difference.
    const changed = rows.filter((row, i) => row.metadata_status === "verified" &&
      Number.isSafeInteger(row.patch_count) && row.patch_count !== summaries[i].patch_count);
    if (!changed.length) return summaries;
    const id = "json_extract(p.data,'$.bundle_id')";
    const {results} = await this.db.prepare(`SELECT ${id} AS id, COUNT(*) AS n FROM catalog_records p
      WHERE p.kind='patch' AND ${this.visible("p")} AND ${id} IN (SELECT value FROM json_each(?))
      AND (json_extract(p.data,'$.hidden') IS 1 OR json_extract(p.data,'$.loader_excluded') IS 1)
      GROUP BY ${id}`).bind(JSON.stringify(changed.map(row => row.id))).all();
    const internal = new Map(results.map(row => [row.id, row.n]));
    const expected = new Map(changed.map(row => [row.id, row.patch_count - (internal.get(row.id) ?? 0)]));
    for (const summary of summaries) {
      if (expected.has(summary.id) && expected.get(summary.id) !== summary.patch_count)
        summary.comparison_patch_count = expected.get(summary.id);
    }
    return summaries;
  }
  async appPatches(ids) {
    // The parent query already checked visibility. Use catalog_bundle for the
    // selected IDs and keep descriptions and options out of the result.
    const previous = this.inventoryRows ?? 0;
    const projection = "SELECT json_extract(p.data,'$.bundle_id') AS bundle_id,json_extract(p.data,'$.packages') AS packages";
    const query = projection + " FROM catalog_records p WHERE " + this.publicInventoryFilter() +
      " AND json_extract(p.data,'$.bundle_id') IN (SELECT value FROM json_each(?))" +
      " LIMIT " + (MAX_PATCH_ROWS - previous + 1);
    const {results} = await this.db.prepare(query).bind(JSON.stringify(ids)).scan();
    this.inventoryRows = previous + results.length;
    return checkedPatchRows(results, previous).map(row => ({bundle_id: row.bundle_id, packages: JSON.parse(row.packages)}));
  }
  async patchWindow(params, bundleId) {
    const bindings=["patch"];
    let filter=this.where("patch",this.visibilityFilter("patch"),"r",bindings);
    filter += " AND " + col("r","hidden") + " IS NOT 1 AND " + col("r","loader_excluded") + " IS NOT 1";
    const same=(field,value)=>{filter+=" AND "+col("r",field)+"=?";bindings.push(value);};
    if (bundleId) same("bundle_id",bundleId);
    if (params.get("include_unverified")!=="true") same("metadata_status","verified");
    if (params.has("package")) {
      filter+=" AND EXISTS(SELECT 1 FROM json_each(r.data,'$.packages') WHERE json_extract(value,'$.name')=?)";
      bindings.push(params.get("package"));
    }
    const bundleWhere={};
    if (params.has("ecosystem")) bundleWhere.ecosystem={_eq:params.get("ecosystem")};
    if (params.has("bundle_type")) bundleWhere.bundle_family={_eq:canonicalBundleType(params.get("bundle_type"))};
    let bundleFilter=this.where("bundle",bundleWhere,"b",bindings);
    if (params.has("source") || params.has("source_url")) {
      bundleFilter+=" AND "+col("b","source_fk")+" IN (SELECT value FROM json_each(?))";
      bindings.push(JSON.stringify(await this.sourceIds(params.get("source")??params.get("source_url"))));
    }
    if (params.has("channel")) {
      const aliases={any:"latest",latest:"latest",stable:"stable",dev:"dev",prerelease:"dev"};
      const channel=aliases[params.get("channel").trim().toLowerCase()];
      if (typeof channel!=="string") throw new CatalogError("Invalid channel");
      bundleFilter+=" AND EXISTS(SELECT 1 FROM json_each(b.data,'$.channels') WHERE value=?)";
      bindings.push(channel);
    }
    // Patch visibility already requires a visible bundle. Only look it up
    // again when the request adds a bundle predicate.
    if (bundleFilter!=="1")
      filter+=" AND EXISTS(SELECT 1 FROM catalog_records b WHERE b.kind='bundle' AND "+this.visible("b")+
        " AND "+col("b","id")+"="+col("r","bundle_fk")+" AND "+bundleFilter+")";
    const q=(params.get("q")??"").toLowerCase();
    filter += patchTextFilter(q, bindings);
    const offset=Number(params.get("page_cursor")??0);
    if (!Number.isSafeInteger(offset) || offset<0) throw new CatalogError("Invalid patch cursor");
    const fields=["id","catalog_id","bundle_id","name","description","packages","metadata_status"];
    const projection="json_object("+fields.map(field=>"'"+field+"',"+col("r",field)).join(",")+")";
    // Charge legacy REST windows against the request offset budget before SQL
    // dispatch. Over-budget cursors are rejected and repeated cached pages skip
    // the charge.
    const raw=(await this.db.prepare("SELECT "+projection+" AS data FROM catalog_records r WHERE r.kind=? AND "+
      this.visible("r")+" AND "+filter+" ORDER BY "+col("r","id")+" LIMIT 1001 OFFSET ?")
      .bind(...bindings,offset).all(offset)).results;
    const rows=raw.slice(0,1000).map(item=>JSON.parse(item.data)).filter(row=>
      patchMatchesText(row, q) &&
      (!params.has("app_version") || row.packages.some(pkg=>(!params.has("package") || pkg.name===params.get("package")) &&
        (!pkg.versions.length || pkg.versions.includes(params.get("app_version"))))))
      .map(row=>({...row,id:row.catalog_id,legacy_id:row.id}));
    return {rows,next_cursor:raw.length>1000?offset+1000:null,candidate_pages:1};
  }
  async decoratePatches(ids) {
    if (!ids.length) return [];
    const raw=(await this.db.prepare("SELECT r.data FROM catalog_records r WHERE r.kind='patch' AND "+
      this.visible("r")+" AND "+catalogIdColumn("patch","r")+" IN (SELECT value FROM json_each(?))")
      .bind(JSON.stringify(ids)).all()).results;
    const rows=new Map(raw.map(item=>{const row=JSON.parse(item.data);return [row.catalog_id,row];}));
    // Hydrate every referenced bundle and source in two batches instead of 2× page size.
    const bundles=await this.hydratedBundles([...rows.values()].map(row=>row.bundle_id));
    const result=[];
    for (const id of ids) {
      const row=rows.get(id);
      if (!row || !bundles.has(row.bundle_id)) continue;
      result.push({...row,id,legacy_id:row.id,
        bundle:bundles.get(row.bundle_id),patch_packages:patchPackages({...row,id})});
    }
    return result;
  }
  async patchCompatibility(row, chargeShards) {
    // D1 stores the searchable package links. Only the snapshot retains empty
    // restrictions, repeated entries and the original JSON object or array.
    const files = this.manifest.files;
    let pages;
    if (files["patch-bundle-index.json"]) {
      const index = await this.file("patch-bundle-index.json");
      pages = Object.hasOwn(index, row.bundle_id) ? index[row.bundle_id] : [];
    } else {
      // Older generations lack the compact bundle index. Their numbered shards
      // are still sorted by numeric patch ID, so the full index is unnecessary.
      pages = this.numberedPatchPages();
    }
    const id = row.legacy_id ?? row.id;
    let low = 0, high = pages.length;
    while (low < high) {
      const mid = Math.floor((low + high) / 2);
      chargeShards([pages[mid]]);
      const page = await this.file(pages[mid]);
      if (page.at(-1)?.legacy_id < id) low = mid + 1;
      else if (page[0]?.legacy_id > id) high = mid;
      else {
        const patch = page.find(p => p.legacy_id === id && p.id === row.catalog_id && p.bundle_id === row.bundle_id);
        if (patch && !isInternalPatch(patch)) return patch.compatiblePackages ?? null;
        break;
      }
    }
    // D1 may retain a patch that is absent from the current snapshot.
    return row.compatiblePackages;
  }
  graphPatchPlan(args) {
    // A live or unsupported sibling can rule out graph() for the entire operation.
    // Check this root independently before exposing lazy count and node resolvers.
    if (args.q || args.package_name != null || args.bundle_id != null || args.patch_ids || args.distinct_on?.length)
      return null;
    const bindings = ["patch"];
    let filter, order;
    try {
      filter = this.rowFilter("patch", args, bindings);
      order = this.order(args, "r", "patch");
    } catch (error) {
      if (!(error instanceof Unsupported)) throw error;
      return null;
    }
    const from = " FROM catalog_records r WHERE r.kind=? AND " + this.visible("r") + " AND " + filter;
    return {
      count: countArgs => this.count("patch", args, null, countArgs),
      summary: totals => this.patchSummary(from, bindings, totals),
      extrema: (field, binary, scheduleRead) => this.patchExtrema(from, bindings, field, binary, scheduleRead),
      page: () => this.rows("patch", {...args, allowZeroLimit:true}),
      statRowsKey: () => queryKey([from, bindings, order, args.offset ?? 0]),
      // Statistics outside the indexed shapes still need matching bodies.
      // Apply the patchRows({all:true}) ceiling after filtering.
      statRows: async scheduleRead => {
        let overflow = false;
        const rows = await scheduleRead(MAX_PATCH_ROWS + 1, limit => {
          return this.rows("patch", {...args, limit}, null, limit,
            limit <= MAX_PATCH_ROWS ? () => { overflow = true; } : null);
        }, async () => {
          // A new offset must still be validated and charged, even for an empty window.
          const more = args.offset ? await this.count("patch", {...args, limit:1}) : await this.hasPatchRows(from, bindings);
          return more ? null : [];
        });
        checkedPatchRows(rows);
        if (overflow) throw new CatalogError("Query exceeds database budget",422);
        return rows;
      }
    };
  }
  async hasPatchRows(from, bindings) {
    return (await this.db.prepare(`SELECT EXISTS(SELECT 1${from}) AS more`).bind(...bindings).first()).more;
  }
  patchSummary(from, bindings, totals) {
    const centers = [];
    const columns = ["id", "bundle_fk"].flatMap(field => {
      const value = col("r", field);
      if (!totals) return ["count", "sum", "min", "max"].map(op => `${op}(${value}) AS ${op}_${field}`);
      // Center first: subtracting two large raw moments loses small differences between nearby IDs.
      const mean = totals["sum_" + field] / (totals["count_" + field] || 1);
      centers.push(mean, mean);
      return `total((${value}-?)*(${value}-?)) AS ${field}`;
    });
    return this.db.prepare("SELECT " + columns.join(",") + from).bind(...centers, ...bindings).first();
  }
  async patchExtrema(from, bindings, field, binary, scheduleRead) {
    const value = field === "catalog_id" ? "r.record_key" : col("r", field);
    // The published hex IDs and fixed-position colon sort identically in both
    // locales. Verify the format in SQL before skipping the locale comparison.
    const canonical = field === "catalog_id" ?
      `length(${value})>25 AND substr(${value},25,1)=':' AND substr(${value},1,24) NOT GLOB '*[^0-9a-f]*'` +
      ` AND substr(${value},26) NOT GLOB '*[^0-9]*'` :
      ["bundle_id", "source_id"].includes(field) ? `${value} NOT GLOB '*[^0-9a-f]*'` : null;
    if (binary || canonical) {
      const check = binary ? "" : `,min(${canonical}) AS canonical`;
      const bounds = await this.db.prepare(`SELECT min(${value}) AS min,max(${value}) AS max` + check + from)
        .bind(...bindings).first();
      if (bounds.canonical !== 0) return bounds;
    }
    // SQLite's binary order is only a paging cursor. Compare each distinct value
    // in the request's PostgreSQL locale, without caching pages or patch bodies.
    let min = null, max = null, after = null;
    while (true) {
      const where = from + ` AND ${value}` + (after == null ? " IS NOT NULL" : ">?");
      const params = after == null ? bindings : [...bindings, after];
      // At the shared ceiling check an exact fit without fetching another value.
      const emptyPage = async () => await this.hasPatchRows(where, params) ? null : [];
      // Reserve one extra slot to recognize even a full-sized final page.
      // Keep the lookahead inside SQLite so only charged values cross the binding.
      const page = await scheduleRead(MAX_PATCH_ROWS + 1, async capacity => {
        const limit = Math.min(capacity, MAX_PATCH_ROWS);
        const final = capacity <= MAX_PATCH_ROWS || this.remainingQueries() === 1;
        const distinct = `SELECT DISTINCT ${value} AS value${where} ORDER BY value`;
        const sql = final ? `SELECT value, count(*) OVER () > ${limit} AS overflow ` +
          `FROM (${distinct} LIMIT ${limit + 1}) ORDER BY value LIMIT ${limit}` : `${distinct} LIMIT ${limit}`;
        return (await this.db.prepare(sql).bind(...params).scan()).results;
      }, emptyPage);
      if (page[0]?.overflow) throw new CatalogError("Query exceeds database budget",422);
      for (const {value} of page) {
        if (min == null || compareValues(value, min) < 0) min = value;
        if (max == null || compareValues(value, max) > 0) max = value;
      }
      if (page.length < MAX_PATCH_ROWS || page[0].overflow === 0) return {min, max};
      after = page.at(-1).value;
    }
  }
  async patchCandidates(pages, reverse) {
    const candidates = await super.patchCandidates(pages, reverse);
    if (this.document?.patchIndexesAligned || !candidates.length) return candidates;
    // A shard cursor identifies pages, not a row offset. Recheck those identities
    // against this generation without changing the page boundaries or order.
    const page = await this.patchRows({patch_ids:candidates.map(row => row.legacy_id),
      all:true, compact:true, include_unverified:true});
    const current = new Map(page.rows.map(row => [row.id, row]));
    return candidates.flatMap(patch => {
      const row = current.get(patch.id);
      return row && row.legacy_id === patch.legacy_id && row.bundle_id === patch.bundle_id ? [row] : [];
    });
  }
  patchSelection(args) {
    const bindings = ["patch"];
    const visibility = this.visibilityFilter("patch");
    if (args.bundle_where) visibility.bundle = {_and:[visibility.bundle, args.bundle_where]};
    // For unscoped text windows, +from_seq keeps the visibility range from
    // displacing the numeric ID index and sorting every match before LIMIT.
    const orderedScan = args.keyset && args.q && !args.bundle_id && !args.bundle_ids &&
      !args.bundle_fks && !args.bundle_where && !args.patch_ids && !args.patch_names && !args.package;
    let filter = this.visible("r", orderedScan) + " AND " + this.where("patch",visibility,"r",bindings);
    filter += " AND " + col("r","hidden") + " IS NOT 1 AND " + col("r","loader_excluded") + " IS NOT 1";
    const same = (field, value) => {
      bindings.push(value);
      filter += " AND " + col("r",field) + "=?";
    };
    const many = (field, values) => {
      if (values.length === 1) {
        same(field, values[0]);
      } else {
        bindings.push(JSON.stringify(values));
        filter += " AND " + col("r",field) + " IN (SELECT value FROM json_each(?))";
      }
    };
    if (args.bundle_id) same("bundle_id", args.bundle_id);
    if (args.bundle_ids) many("bundle_id", args.bundle_ids);
    if (args.bundle_fks) many("bundle_fk", args.bundle_fks);
    if (args.sibling_of) {
      // Check ownership once by record key, not once per sibling by source.
      bindings.push(args.sibling_of.patch, args.sibling_of.source);
      filter += ` AND ${col("r","bundle_id")}=(SELECT ${col("p","bundle_id")} FROM catalog_records p
        WHERE ${this.publicInventoryFilter()} AND ${col("p","id")}=?
        AND (SELECT ${col("b","source_fk")} FROM catalog_records b WHERE b.kind='bundle'
          AND b.record_key=${col("p","bundle_id")} AND ${this.visible("b")})=?)`;
    }
    if (args.patch_id != null) same("id", args.patch_id);
    if (args.patch_ids) many("id", args.patch_ids);
    if (args.patch_names) many("name", args.patch_names);
    if (args.min_id != null) {
      bindings.push(args.min_id);
      filter += " AND " + col("r","id") + ">?";
    }
    if (args.max_id != null) {
      bindings.push(args.max_id);
      filter += " AND " + col("r","id") + "<?";
    }
    if (!args.include_unverified) filter += " AND " + col("r","metadata_status") + "='verified'";
    if (args.package) {
      bindings.push(args.package);
      filter += " AND EXISTS(SELECT 1 FROM json_each(r.data,'$.packages') p" +
        " WHERE json_extract(p.value,'$.name')=?)";
    }
    const q = patchQuery(args.q);
    filter += patchTextFilter(q, bindings);
    return {from:" FROM catalog_records r WHERE r.kind=? AND " + filter, bindings, q};
  }
  async sourceBundlePage(filters, scopes, scheduleRead) {
    const fk = col("p", "bundle_fk"), visible = this.publicInventoryFilter();
    const values = [], columns = [], keys = [...filters.keys()];
    try {
      for (const where of filters.values()) {
        const filter = this.where("patch", where, "p", values, 1);
        columns.push(`EXISTS(SELECT 1 FROM catalog_records p WHERE ${visible} AND ${fk}=b.value AND ${filter})`);
        if (wideFilter(columns.join("||"))) return;
      }
    } catch (error) {
      if (error instanceof Unsupported) return;
      throw error;
    }
    // ID-only predicates can span several binding batches. Pack their scalar
    // arguments into one JSON array when the page would exceed D1's limit.
    let hits = columns.join("||"), params = "", bindings = values;
    if (values.length + 4 > 100) {
      let index = 0;
      params = "args(v) AS (VALUES (?)),";
      hits = hits.replaceAll("?", () => `(SELECT json_extract(v,'$[${index++}]') FROM args)`);
      if (index !== values.length || wideFilter(hits)) return;
      bindings = [JSON.stringify(values)];
    }
    // Keep a separate position and matching rank for each source and alias.
    // Bind the windows together so the source count cannot exhaust parameters.
    const windows = scopes.flatMap((scope, i) => scope.windows.map(({key, limit, offset, paths}) => {
      const window = [i, keys.indexOf(key)+1, offset, offset+limit];
      const guards = [];
      for (const parents of paths?.values() ?? []) {
        const path = parents.filter(parent => filters.has(parent.key))
          .map(parent => [keys.indexOf(parent.key)+1, parent.offset]);
        if (!path.length) return window;
        guards.push(path);
      }
      if (guards.length) window.push(guards);
      return window;
    }));
    // A nested page needs bodies only if one path has matches past every
    // ancestor's offset. Check the same source's flags before the shared cap.
    // Distinct may narrow the page further, so leave final selection to GraphQL.
    const reachable = windows.some(window => window.length > 4) ? `WHERE json_array_length(w.value)=4 OR EXISTS (
      SELECT 1 FROM json_each(w.value,'$[4]') path WHERE NOT EXISTS (
        SELECT 1 FROM json_each(path.value) parent WHERE (
          SELECT count(*) FROM matches m WHERE m.scope=json_extract(w.value,'$[0]')
            AND substr(m.hits,json_extract(parent.value,'$[0]'),1)='1'
        )<=json_extract(parent.value,'$[1]')
      )
    )` : "";
    bindings.push(JSON.stringify(scopes.map(scope => scope.ids)), JSON.stringify(windows));
    // The ordered inventory already excludes non-public sources and bundles.
    // Keep every matching ID for aggregates and aliases, but only hydrate the
    // node page. Bound keys before reading bodies so an oversized combined
    // page can still use the ordinary per-bundle reads without charging twice.
    const sql = `WITH ${params} matches AS MATERIALIZED (
        SELECT s.key AS scope, b.key AS position, b.value AS fk, ''||${hits} AS hits
        FROM json_each(?) s CROSS JOIN json_each(s.value) b
      ), windows AS MATERIALIZED (
        SELECT key AS slot, json_extract(value,'$[0]') AS scope, json_extract(value,'$[1]') AS flag,
          json_extract(value,'$[2]') AS start, json_extract(value,'$[3]') AS stop FROM json_each(?) w ${reachable}
      ), ranked AS (
        SELECT fk, start, stop, row_number() OVER (PARTITION BY slot ORDER BY position) AS n
        FROM matches JOIN windows USING(scope) WHERE substr(hits,flag,1)='1'
      ), page AS (SELECT DISTINCT fk FROM ranked WHERE n>start AND n<=stop),
      siblings AS MATERIALIZED (
        SELECT p.record_key,p.from_seq FROM page CROSS JOIN catalog_records p
        WHERE ${visible} AND ${fk}=page.fk LIMIT ?
      )
      SELECT fk,hits,NULL AS data FROM matches WHERE instr(hits,'1')>0 UNION ALL
      SELECT NULL,NULL,r.data FROM siblings s CROSS JOIN catalog_records r
      WHERE (SELECT count(*) FROM siblings)<=? AND r.kind='patch'
        AND r.record_key=s.record_key AND r.from_seq=s.from_seq`;
    const read = async maximum => {
      const {results} = await this.db.prepare(sql).bind(...bindings, maximum+1, maximum).all();
      const matches = new Map(keys.map(key => [key, new Set()])), rows = [];
      for (const {fk, hits, data} of results) {
        if (data == null) keys.forEach((key, i) => { if (hits[i] === "1") matches.get(key).add(fk); });
        else {
          const row = JSON.parse(data);
          rows.push({...row, id:row.catalog_id, legacy_id:row.id});
        }
      }
      rows.sort((a,b) => a.legacy_id - b.legacy_id);
      return {matches, rows};
    };
    return scheduleRead(MAX_PATCH_ROWS, read, () => read(0));
  }
  async sourceBundleKeys(filters, sources, childReads, nested, scheduleRead, linkedFallback) {
    // The parent inventory already enforces source and bundle visibility. Only
    // visible patches can contribute a bundle_fk to a parent's own bundle list.
    const matches = new Map(), exact = new Map(), checks = [], fallback = [];
    for (const [key, where] of [...filters, ...nested]) {
      const ids = new Set();
      if (where.id?._eq != null && Object.keys(where).length === 1 && Object.keys(where.id).length === 1) {
        exact.set(where.id._eq, ids);
      } else {
        const bindings = [];
        try {
          const filter = this.where("patch", where, "p", bindings, 1);
          if (bindings.length > 95 || wideFilter(filter)) {
            fallback.push(key);
            continue;
          }
          checks.push({key, ids, bindings, filter});
        } catch (error) {
          // Descendants may never execute. Defer their filter errors to the resolver.
          if (error instanceof Unsupported) fallback.push(key);
          else if (!(nested.has(key) && error instanceof CatalogError)) throw error;
          continue;
        }
      }
      matches.set(key, ids);
    }
    const fk = col("p", "bundle_fk"), id = col("p", "id");
    const from = " FROM catalog_records p WHERE " + this.publicInventoryFilter();
    // A sibling that needs all patches already pays for the shared graph read.
    if (!matches.size || [...sources.values()].every(predicates =>
      [...predicates.keys()].some(key => !matches.has(key)))) return new Map();
    // Keep the indexed exact lookup independent of the number of bundles, but
    // dispatch it with the first EXISTS batch so mixed aliases cost no extra read.
    const batches = [];
    const scope = checks.length && JSON.stringify([...sources.keys()].flatMap(source => source.bundles.map(bundle => bundle.id)));
    do {
      const columns = [], bindings = [], selects = [];
      // Keep EXISTS short-circuiting even for bundles with a large patch history.
      for (const check of checks) {
        const column = `EXISTS(SELECT 1${from} AND ${fk}=b.value AND ${check.filter})`;
        if (columns.length && (bindings.length + check.bindings.length > 95 ||
            wideFilter(columns.join("||") + column))) break;
        columns.push(column);
        bindings.push(...check.bindings);
      }
      if (columns.length) {
        // Return one flag per predicate, not dozens of named columns per bundle.
        selects.push(`SELECT b.value AS fk, NULL AS id, ''||${columns.join("||")} AS flags FROM json_each(?) b`);
        bindings.push(scope);
      }
      if (!batches.length && exact.size) {
        selects.push(`SELECT ${fk} AS fk, ${id} AS id, NULL AS flags${from}
          AND ${id} IN (SELECT value FROM json_each(?))`);
        bindings.push(JSON.stringify([...exact.keys()]));
      }
      const batch = checks.splice(0, columns.length);
      // Account for later batches, but don't dispatch them until a parent matches.
      const deferred = batches.length > 0 && nested.has(batch[0].key);
      if (deferred) for (const {key} of batch) matches.delete(key);
      batches.push({sql:selects.join(" UNION ALL "), bindings, batch, deferred});
    } while (checks.length);
    // Decide before spending any statements. The inventory resolver can share
    // one bounded patch read per source even when the flags need several batches.
    const remaining = this.remainingQueries();
    const reads = batches.filter(({sql, bindings}) => !this.queryCache.has(queryKey([sql, bindings, "all"]))).length;
    const children = childReads(fallback);
    // A linked page can fuse several flag batches and the child bodies into
    // one statement. Only charge the separate reads if that plan declines.
    // Oversized scopes still return their matches without any patch bodies.
    if (remaining > 0 && linkedFallback && reads && children && !fallback.length &&
        matches.size === filters.size + nested.size) {
      const linked = await linkedFallback(new Map([...filters, ...nested]));
      if (linked) return linked;
    }
    if (reads > remaining || (sources.size <= remaining && reads + children > remaining)) return new Map();
    for (const {sql, bindings, batch, deferred} of batches) {
      if (deferred) break;
      const {results} = await scheduleRead(0, () => this.db.prepare(sql).bind(...bindings).all());
      for (const row of results) {
        if (row.flags == null) exact.get(row.id).add(row.fk);
        else batch.forEach(({ids}, i) => { if (row.flags[i] === "1") ids.add(row.fk); });
      }
    }
    return matches;
  }
  filterBundlePatches(rows, filter, bundle) {
    // Only a complete, public bundle can substitute for a scoped SQL read.
    if (!rows || filter.q) return;
    // patchBundleScope derives only source_fk and source.url equalities here.
    // Both relationships are complete in the operation's public inventory.
    if (filter.bundle_where) {
      if (!bundle?.source || bundle.catalog_id !== filter.bundle_ids[0]) return;
      if (!matches(bundle, filter.bundle_where)) return [];
    }
    return rows.filter(row => (!filter.bundle_fks || filter.bundle_fks.includes(row.bundle_fk)) &&
      (filter.patch_id == null || filter.patch_id === row.legacy_id) &&
      (!filter.patch_ids || filter.patch_ids.includes(row.legacy_id)) &&
      (!filter.patch_names || filter.patch_names.includes(row.name)) &&
      (!filter.package || row.packages.some(pkg => pkg.name === filter.package)));
  }
  async emptyPatchPage(args) {
    const {from, bindings} = this.patchSelection(args);
    const offset = args.page_cursor ?? 0;
    const more = offset ? (await this.db.prepare(`SELECT EXISTS(SELECT 1${from} LIMIT 1 OFFSET ?) AS more`)
      .bind(...bindings, offset).first(offset)).more : await this.hasPatchRows(from, bindings);
    return more ? null : {rows:[], next_cursor:null, scanned:0};
  }
  usesPatchShards(args) {
    // Unaligned searches must also find recovered D1 rows missing from old postings.
    return args.reverse_pages || args.page_count && args.page_count !== 12 ||
      args.q && (this.document?.patchIndexesAligned || args.page_count != null);
  }
  patchReadKey(args) {
    // Shard routing can depend on the original spelling before case folding.
    if (this.usesPatchShards(args)) return queryKey(args);
    const {q, package:pkg, bundle_ids, bundle_fks, patch_id, patch_ids, patch_names, ...rest} = args;
    // SQL membership ignores repetitions and order. Keep exact names and
    // package bindings case-sensitive, and retain every keyset and page bound.
    const members = values => values && [...new Set(values)].sort();
    const ids = patch_id == null ? members(patch_ids) :
      patch_ids && !patch_ids.includes(patch_id) ? [] : [patch_id];
    return queryKey([patchQuery(q), pkg || null, members(bundle_ids), members(bundle_fks),
      ids, members(patch_names), rest]);
  }
  async scheduledPatchRows(args, scheduleRead, firstPage) {
    // Snapshot page counts are shard windows, not SQL row limits.
    if (this.usesPatchShards(args)) return scheduleRead(0, () => this.patchRows(args));
    // Reserve the overflow row with a complete read so an exact fit needs no probe.
    const maximum = args.all ? MAX_PATCH_ROWS + (args.keyset ? 0 : 1) : args.limit;
    const page = await scheduleRead(maximum, limit =>
      this.patchRows({...args, limit, bounded:!args.keyset, probe:!args.keyset && limit < maximum}),
      !args.keyset || firstPage ? () => this.emptyPatchPage(args) : undefined);
    // Reject only after the scheduler has charged every returned body.
    const scanned = page.scanned ?? page.rows.length;
    if (args.all && (scanned > MAX_PATCH_ROWS || page.overflow && scanned === MAX_PATCH_ROWS))
      throw new CatalogError("Query exceeds catalog budget; narrow the source or package filter",422);
    if (page.overflow) throw new CatalogError("Query exceeds database budget",422);
    return page;
  }
  async patchRows(args = {}) {
    if (this.usesPatchShards(args)) return super.patchRows(args);
    const {from, bindings, q} = this.patchSelection(args);
    const offset = Number(args.page_cursor ?? 0);
    if (!Number.isSafeInteger(offset) || offset < 0) throw new CatalogError("Invalid patch cursor");
    const maximum = args.all && !args.bounded ? MAX_PATCH_ROWS : Number(args.limit ?? 1000);
    const sentinel = args.all && args.bounded && maximum === MAX_PATCH_ROWS + 1;
    if (!Number.isSafeInteger(maximum) || maximum < 1 || (maximum > MAX_PATCH_ROWS && !sentinel))
      throw new CatalogError("Invalid patch page size");
    const direction = args.reverse ? "DESC" : "ASC";
    const order = col("r","id") + " " + direction;
    // Keep the indexed page and its lookahead in one statement. Number only
    // the bounded page so a scoped search never sorts an unbounded window.
    let sql = "SELECT r.data" + from + " ORDER BY " + order + " LIMIT ?" + (offset ? " OFFSET ?" : "");
    if (args.keyset) sql = `SELECT CASE WHEN row_number() OVER () <= ${maximum} THEN data END AS data FROM (${sql})`;
    const query = args.probe ? this.db.prepare(recordPageSQL(from, order, "", maximum)).bind(...bindings, maximum+1, offset) :
      this.db.prepare(sql).bind(...bindings,args.bounded ? maximum : maximum+1,...(offset ? [offset] : []));
    // Sequential scans must not retain every page in the request's query cache.
    // Charge distinct GraphQL windows while keeping a single deep REST cursor reachable.
    const result = args.keyset ? await query.scan() : await query.all(Math.min(offset, ARCHIVE_OFFSET_BUDGET));
    if (result.results[0]?.overflow) return {rows:[], scanned:maximum, overflow:true, next_cursor:null};
    // Charge the sentinel before rejecting overflow, without hydrating a discarded page.
    if (sentinel && result.results.length === maximum) return {rows:[], scanned:maximum, next_cursor:null};
    if (args.all) checkedPatchRows(result.results);
    const candidates = result.results.slice(0,maximum).map(item=>JSON.parse(item.data));
    // Advance over the last SQL candidate even if Unicode matching rejects the whole page.
    const next = result.results.length > maximum ? (args.keyset ? candidates.at(-1).id : offset + maximum) : null;
    const rows = q ? candidates.filter(row => patchMatchesText(row, q)) : candidates;
    const stats = args.bounded || args.keyset ? {scanned:candidates.length} : {};
    if (args.compact) {
      const data = rows.map(row=>({...row,id:row.catalog_id,legacy_id:row.id}));
      return {rows:data,next_cursor:next,candidate_pages:1,...stats};
    }
    const bundles = args.bundle_rows ? new Map(args.bundle_rows.map(row=>[row.id,row])) : new Map();
    const missing = [...new Set(rows.map(row=>row.bundle_id))].filter(id=>!bundles.has(id));
    for (const [id,bundle] of await this.hydratedBundles(missing)) bundles.set(id,bundle);
    const data = rows.filter(row=>bundles.has(row.bundle_id))
      .map(row=>({...row,id:row.catalog_id,legacy_id:row.id,bundle:bundles.get(row.bundle_id),patch_packages:patchPackages({...row,id:row.catalog_id})}));
    return {rows:data,next_cursor:next,candidate_pages:1,...stats};
  }
  async graphInventory() {
    const [sources, bundles] = await Promise.all([this.scan("source"), this.scan("bundle")]);
    const owners = new Map(sources.map(row => [row.id, row]));
    return {sources: await this.restRows(sources), bundles: await this.restRows(bundles, owners)};
  }
  async sourceRecords(rows) {
    const ids=[...new Set([...rows].map(row=>row.source_fk))];
    const sources=new Map();
    // Stay below the filter binding limit and avoid one D1 query per bundle.
    for (let offset=0;offset<ids.length;offset+=80)
      for (const source of await this.rows("source",{where:{id:{_in:ids.slice(offset,offset+80)}},limit:80}))
        sources.set(source.id,source);
    return sources;
  }
  async patchPageBundles(rows) {
    // Pinned pages have no R2 index certificate. Count public patches separately
    // from their package links so universal and multi-package patches count once.
    const ids = rows.filter(row => mayHaveInternalPatches(row.bundle_type)).map(row => row.id);
    if (!ids.length) return rows;
    const id = col("p", "bundle_id"), keys = JSON.stringify(ids);
    const filter = this.publicInventoryFilter() + ` AND ${id} IN (SELECT value FROM json_each(?))`;
    const [counts, packages] = await this.readPair([
      `SELECT ${id} AS id, COUNT(*) AS n FROM catalog_records p WHERE ${filter} GROUP BY ${id}`,
      `SELECT DISTINCT ${id} AS id, json_extract(pkg.value,'$.name') AS name
       FROM catalog_records p CROSS JOIN json_each(p.data,'$.packages') pkg WHERE ${filter}`
    ],keys);
    const byId = new Map(ids.map(id => [id, {patch_count: 0, packages: []}]));
    for (const row of counts.results) byId.get(row.id).patch_count = row.n;
    for (const row of packages.results) byId.get(row.id).packages.push(row.name);
    return rows.map(row => {
      const summary = byId.get(row.id);
      if (!summary) return row;
      const patch_count = row.metadata_status === "verified" || row.patch_count ? summary.patch_count : row.patch_count;
      return {...row, patch_count, packages: summary.packages.sort()};
    });
  }
  async hydratedBundles(ids) {
    const unique=[...new Set(ids)], records=new Map();
    for (let offset=0;offset<unique.length;offset+=80)
      for (const bundle of await this.rows("bundle",{where:{catalog_id:{_in:unique.slice(offset,offset+80)}},limit:80}))
        records.set(bundle.catalog_id,bundle);
    if (!records.size) return records;
    const sources=await this.sourceRecords(records.values());
    const bundles=new Map();
    // Hydrate and verify in batches rather than querying each bundle.
    const rows = await this.restRows([...records.values()], sources);
    const checked = this.document ? await this.checkedBundles(rows) : await this.patchPageBundles(rows);
    for (const bundle of checked) bundles.set(bundle.id, bundle);
    return bundles;
  }
  async restRows(rows, sources = null) {
    sources ??= await this.sourceRecords(rows.filter(row=>row.__kind==="bundle"));
    // All owners are loaded. Avoid a promise chain for each inventory row.
    return rows.map(row=>this.#formatRow(row,row.__kind==="bundle" ? sources.get(row.source_fk) : null));
  }
  async restRow(row, sources = null) {
    const source = row.__kind!=="bundle" ? null : sources ? sources.get(row.source_fk) :
      (await this.rows("source", {where:{id:{_eq:row.source_fk}},limit:1}))[0];
    return this.#formatRow(row,source);
  }
  #formatRow(row, source) {
    const { __kind, __archived, catalog_id, ...result } = row;
    if (catalog_id) { result.legacy_id = row.id; result.id = catalog_id; }
    if (__kind === "bundle") {
      if (!__archived) result.bundle_type = canonicalBundleType(result.bundle_type);
      result.source = source ? this.#formatRow(source) : null;
      Object.assign(result, bundleImages(result));
    }
    return result;
  }
  async historyDocument(id, args = {}, source) {
    const offset = Number(args.offset ?? 0), limit = Number(args.limit ?? 65536);
    if (!Number.isSafeInteger(offset) || offset < 0 || !Number.isSafeInteger(limit) ||
        limit < 1 || limit > 65536) throw new CatalogError("Invalid document byte range");
    const saved = this.#releaseRows?.get(source);
    if (saved && saved.id === id) return this.#readSavedDocument(saved,offset,limit);
    const row = (await this.rows("history_release",{where:{id:{_eq:id}},limit:1}))[0];
    if (!row) throw new CatalogError("Release not found",404);
    return this.#documentRange(row,offset,limit);
  }
  async #documentRange(row,offset,limit) {
    let bytes, total;
    if (row.document_key) {
      const key = "objects/"+row.document_key;
      // Only the immutable size is shared. Each range keeps its own read slot.
      const sizes = this.#documentSizes ??= new Map();
      if (!sizes.has(key)) {
        const size = readArchive(this.env.ARCHIVE,"head",key).then(metadata => {
          if (!metadata) throw new CatalogError("Release document unavailable",503);
          return metadata.size;
        });
        sizes.set(key,size);
        size.catch(() => sizes.delete(key));
      }
      total = await sizes.get(key);
      if (offset >= total) bytes = new Uint8Array();
      else {
        const object = await readArchive(this.env.ARCHIVE,"get",key,{range:{offset,length:limit}});
        if (!object) throw new CatalogError("Release document unavailable",503);
        bytes = new Uint8Array(await readArchive(object,"arrayBuffer"));
      }
    } else {
      const {__kind,__archived,...inline} = row;
      const body = new TextEncoder().encode(JSON.stringify(inline));
      bytes = body.slice(offset,offset+limit);
      total = body.length;
    }
    let binary = "";
    for (let i=0;i<bytes.length;i+=8192)
      binary += String.fromCharCode(...bytes.slice(i,i+8192));
    return {encoding:"base64",data:btoa(binary),total_bytes:total,
      next_offset:offset+bytes.length < total ? offset+bytes.length : null};
  }
  async history(args = {}) {
    const limit = Number(args.limit ?? 25);
    if (!Number.isSafeInteger(limit) || limit < 1 || limit > 100)
      throw new CatalogError("limit must be 1–100");
    const where = {};
    for (const key of ["source_id", "version", "availability", "id"])
      if (args[key] != null) where[key] = {_eq:args[key]};

    if (args.prerelease != null) where.is_prerelease = {_eq:args.prerelease === true || args.prerelease === "true"};
    const bindings = ["history_release"];
    let filter = this.where("history_release",where,"r",bindings);
    if (args.source) {
      bindings.push(normalizeSource(args.source).toLowerCase());
      filter += " AND LOWER("+col("r","source_url")+")=?";
    }
    const date = "COALESCE(julianday("+col("r","published_at")+"),0)";
    const direction = args.order === "desc" ? "DESC" : "ASC";
    if (args.order && !["asc","desc"].includes(args.order)) throw new CatalogError("Invalid order");
    let cursor = null;
    if (args.after) {
      try { cursor = JSON.parse(atob(args.after)); }
      catch { throw new CatalogError("Invalid history cursor"); }
      if (!Array.isArray(cursor) || cursor.length !== 3 || cursor[0] !== this.manifest.generation)
        throw new CatalogError("Catalog changed; restart history pagination",409);
      if (typeof cursor[1] !== "number" || !Number.isFinite(cursor[1]) || typeof cursor[2] !== "string")
        throw new CatalogError("Invalid history cursor");
      bindings.push(cursor[1], cursor[1], cursor[2]);
      const op = direction === "ASC" ? ">" : "<";
      filter += " AND (" + date + op + "? OR (" + date + "=? AND r.record_key" + op + "?))";
    }
    for (const [name, op] of [["from",">="],["to","<="]]) if (args[name]) {
      if (!/^\d{4}-\d{2}-\d{2}/.test(args[name]) || !Number.isFinite(Date.parse(args[name])))
        throw new CatalogError("Invalid publication date bound");
      bindings.push(args[name]); filter += " AND " + date + op + "julianday(?)";
    }
    if (args.runtime) {
      bindings.push(args.runtime);
      filter += " AND EXISTS(SELECT 1 FROM json_each(r.data,'$.runtimes') WHERE value=?)";
    }
    if (args.bundle_id) {
      bindings.push(args.bundle_id);
      filter += " AND EXISTS(SELECT 1 FROM json_each(r.data,'$.bundle_ids') WHERE value=?)";
    }
    const query = "SELECT r.data," + date + " AS sort_date FROM catalog_records r WHERE r.kind=? AND " + this.visible("r") +
      " AND " + filter + " ORDER BY " + date + " " + direction + ",r.record_key " + direction + " LIMIT ?";
    const result = (await this.db.prepare(query).bind(...bindings, limit + 1).all()).results;
    const rows = result.map(item => JSON.parse(item.data));
    const more = rows.length > limit;
    const data = rows.slice(0,limit).map(row=>{
      const {document_key,...publicRow} = row;
      // Only the original result object can recover its private archive key.
      (this.#releaseRows ??= new WeakMap()).set(publicRow,row);
      return publicRow;
    });
    const last = data.at(-1);
    return {data, generation:this.manifest.generation, next_cursor:more ?
      btoa(JSON.stringify([this.manifest.generation,result[limit-1].sort_date,last.id])) : null};
  }
  async hydrateBundleImages(rows, parent, expression) {
    if (expression !== undefined && !usesBundleImages("bundle",expression)) return;
    const sources = parent ? null : await this.sourceRecords(rows);
    for (const row of rows) {
      const source = parent ?? sources.get(row.source_fk);
      Object.assign(row,bundleImages({bundle_type:row.bundle_type,source}));
    }
  }
  async hydrateHistorical(rows, field, graphRow) {
    const parent = rows[0].__kind;
    const [kind, parentKey, childKey] = relations[parent][field];
    const ids = [...new Set(rows.map(row => row[parentKey]).filter(id => id != null))];
    const groups = new Map();
    // Load just the referenced keys, in batches rather than one scan per parent.
    for (let start = 0; start < ids.length; start += 1000) {
      const related = await this.scan(kind, {}, {
        sql:col("r",childKey) + " IN (SELECT value FROM json_each(?))",
        bindings:[JSON.stringify(ids.slice(start, start + 1000))]
      }, {includeArchived:true});
      for (const row of related) {
        const id = row[childKey];
        if (!groups.has(id)) groups.set(id, []);
        groups.get(id).push(graphRow(kind,row));
      }
    }
    const single = singleRelations.has(parent + ":" + kind);
    for (const row of rows) {
      const matches = groups.get(row[parentKey]) ?? [];
      row[field] = single ? matches[0] ?? null : matches;
    }
  }
  async archiveTail(kind, args, extra) {
    if (args.distinct_on?.length) throw new Unsupported();
    // Seek once to the first retained row. Counts need the whole suffix, while
    // nodes still have a default page size. Both must use the same tie breakers.
    const {offset} = pagination(args);
    const bindings = [kind];
    const filter = this.rowFilter(kind,args,bindings,extra);
    const terms = this.orderTerms(args,"r",kind);
    const keys = terms.map(term=>term.column).join(",");
    const anchor = await this.db.prepare("SELECT json_array("+keys+") AS bound FROM catalog_records r " +
      "WHERE r.kind=? AND "+this.visible("r")+" AND "+filter+" ORDER BY "+this.order(args,"r",kind)+
      " LIMIT 1 OFFSET ?").bind(...bindings,offset).first(offset);
    if (!anchor) return null;
    const values = JSON.parse(anchor.bound);
    let suffix = "1";
    for (let i=terms.length-1; i>=0; i--) {
      const {column,descending,nulls} = terms[i];
      const key = "json_extract(bound,'$["+i+"]')";
      const nullsFirst = nulls !== "LAST";
      const after = values[i] == null ? (nullsFirst ? column+" IS NOT NULL" : "0") :
        column+(descending ? "<" : ">")+key+(nullsFirst ? "" : " OR "+column+" IS NULL");
      suffix = "("+after+" OR ("+column+" IS "+key+" AND "+suffix+"))";
    }
    // Bind the cursor once even for multi-column orderings near D1's parameter limit.
    return {sql:col("r",extra.field)+"=? AND (SELECT "+suffix+" FROM (SELECT ? AS bound))",
      bindings:[extra.value,anchor.bound]};
  }
  async aggregatePage(kind, args, extra, aggregate, parent) {
    if (args.limit != null) {
      const rows = await this.rows(kind,args,extra);
      if (kind === "bundle" && parent) await this.hydrateBundleImages(rows,parent);
      return {aggregate:aggregate(rows).aggregate,nodes:()=>rows};
    }
    const tail = await this.archiveTail(kind,args,extra);
    if (!tail) return aggregate([]);
    const remaining = {...args,offset:0};
    // The suffix contains the parent binding, order comparisons and seek position.
    const key = queryKey([kind,args.where,tail]);
    const stats = () => {
      if (!this.archiveStats.has(key)) {
        const result = this.scan(kind,args.where,tail,{includeArchived:true}).then(async rows=>{
          if (kind === "bundle" && parent) await this.hydrateBundleImages(rows,parent);
          return aggregate(rows).aggregate;
        });
        this.archiveStats.set(key,result);
      }
      return this.archiveStats.get(key);
    };
    return {
      aggregate:{
        count:async countArgs=>kind === "bundle" && countArgs.columns?.some(imageColumn) ?
          (await stats()).count(countArgs) : this.count(kind,remaining,tail,countArgs),
        ...Object.fromEntries(aggregateOperations.map(op=>[op,async()=> (await stats())[op]]))
      },
      nodes:()=>this.rows(kind,remaining,tail)
    };
  }
  async historicalRows(kind, args, helpers) {
    args = {...args,include_archived:true,allowZeroLimit:true};
    try { return await this.rows(kind,args); }
    catch (error) {
      if (!(error instanceof Unsupported) || !usesBundleImages(kind,args)) throw error;
      const candidates = await this.historicalCandidates(kind,args,null,helpers);
      return args.limit === 0 ? [] : selectRows(candidates,args).data;
    }
  }
  async historicalCandidates(kind,args,extra,helpers,parent) {
    const prepareFallback = async () => {
      const scope = extra && {sql:col("r",extra.field)+"=?",bindings:[extra.value]};
      // Push mandatory identifiers down before decoding an archive-wide image filter.
      const where = {};
      if (!extra) {
        for (const field of ["catalog_id","id","source_fk","bundle_fk","patch_fk","package_fk"]) {
          const values = helpers.mandatoryIn(args.where,[field]);
          if (values && values.length <= 80) { where[field] = {_in:values}; break; }
        }
      }
      const raw = await this.scan(kind,where,scope,{includeArchived:true});
      if (kind === "bundle") await this.hydrateBundleImages(raw,parent);
      const rows = helpers.graphRow ? raw.map(row=>helpers.graphRow(kind,row)) : raw;
      return helpers.prepared ? helpers.prepared(rows,args) : rows;
    };
    // Charge each skip once while sharing hydration across different windows.
    if (args.limit === 0) return [];
    const {offset} = pagination(args);
    const key = queryKey([kind,extra,args.where,args.order_by]);
    if (offset) this.chargeFallbackWindow(key, args);
    if (!this.historicalFallbacks.has(key)) this.historicalFallbacks.set(key,prepareFallback());
    return this.historicalFallbacks.get(key);
  }
  async historicalField(source,args,info,helpers = {}) {
    if (source.__kind === "bundle" && imageColumn(info.fieldName)) {
      const rows = await this.relationRows("source",{include_archived:true},
        {field:"id",value:source.source_fk},source.__kind);
      return {handled:true,value:bundleImages({...source,source:rows[0] ?? null})[info.fieldName]};
    }
    const aggregate = info.fieldName.endsWith("_aggregate");
    const relation = relations[source.__kind]?.[aggregate ? info.fieldName.slice(0,-10) : info.fieldName];
    if (!relation) return {handled:false};
    const [kind,parentKey,childKey] = relation;
    args = {...args,include_archived:true,allowZeroLimit:true};
    const extra = {field:childKey,value:source[parentKey]};
    const fallbackRows = () => this.historicalCandidates(kind,args,extra,helpers,source);
    if (aggregate) {
      let cachedFallback;
      const loadFallback = () => cachedFallback ??= fallbackRows().then(rows => helpers.aggregate(rows,args));
      if (helpers.aggregate && (args.limit != null || args.offset)) {
        try {
          return {handled:true,value:await this.aggregatePage(kind,args,extra,helpers.aggregate,source)};
        } catch (error) {
          if (!(error instanceof Unsupported)) throw error;
          return {handled:true,value:await loadFallback()};
        }
      }
      return {
        handled:true,
        value:{
          aggregate:{
            count: async countArgs => {
              try { return await this.count(kind,args,extra,countArgs); }
              catch (error) {
                if (error instanceof Unsupported && helpers.aggregate)
                  return (await loadFallback()).aggregate.count(countArgs);
                throw error;
              }
            },
            ...(helpers.aggregate ? Object.fromEntries(
              aggregateOperations.map(op => [op, async () => (await loadFallback()).aggregate[op]])
            ) : {})
          },
          nodes: async () => {
            try { return await this.rows(kind,args,extra); }
            catch (error) {
              if (error instanceof Unsupported && helpers.aggregate)
                return (await loadFallback()).nodes();
              throw error;
            }
          }
        }
      };
    }
    try {
      const rows = await this.relationRows(kind,args,extra,source.__kind);
      return {handled:true,value:getNamedType(info.returnType).name === kind &&
        !String(info.returnType).includes("[") ? rows[0] ?? null : rows};
    } catch (error) {
      if (error instanceof Unsupported && helpers.selectRows) {
        const rows = args.limit === 0 ? [] : helpers.selectRows(await fallbackRows(),args).data;
        return {handled:true,value:getNamedType(info.returnType).name === kind &&
          !String(info.returnType).includes("[") ? rows[0] ?? null : rows};
      }
      throw error;
    }
  }
  async graph(schema, document, fields, variables, payload, aggregate, chargeShards, usesBundleCounts, invalidDirective) {
    // Validate the complete executed query before any I/O so fallback never mixes plans.
    let supported = true;
    const bundleDatePages = new Map();
    const countFilters = [];
    const dateFilters = new Set(), dateWindows = new Set(), dateRelations = new Set();

    // A nested directive can fail only when its parent returns rows. Preserve
    // inventory execution order rather than preempting that error in a shared sort.
    let inventoryRequired = invalidDirective;
    for (const {node, fieldDef, root, parentType} of fields) {
      const field = node.name.value;
      let bundleRoot = node === root && (field === "bundle" || field === "release");
      let args;
      try {
        args = fieldDef && node.arguments?.length ? getArgumentValues(fieldDef, node, variables) : {};
      } catch (error) {
        if (!(error instanceof GraphQLError)) throw error;
        // A missing parent can leave this error unreachable. Preserve the plan
        // implied by the other arguments, but leave errors and charges to execute().
        bundleRoot = false;
        inventoryRequired = true;
        args = {};
        for (const arg of node.arguments ?? []) {
          const type = fieldDef.args.find(item => item.name === arg.name.value)?.type;
          if (type) args[arg.name.value] = valueFromAST(arg.value, type, variables);
        }
      }
      if (field.endsWith("_stream") || field === "refresh_jobs" || field === "refresh_jobs_by_pk" ||
          aggregateOperations.includes(field)) supported = false;
      for (const arg of node.arguments ?? []) {
        const argType = fieldDef?.args.find(item=>item.name===arg.name.value)?.type;
        if (!argType) continue;
        const value = args[arg.name.value];
        try {
          if (arg.name.value === "where") {
            const kind = getNamedType(argType).name.replace(/_bool_exp$/,"");
            const archived = root.name.value.startsWith("historical_");
            const bindings = [kind];
            const sql = this.filter(kind,{where:value,include_archived:archived},bindings);
            if (bindings.length + (node === root ? 0 : 1) > 95) supported = false;
            // Only the date plan needs this limit. Other roots still use SQL
            // existence checks and charge their own offsets.
            if (wideFilter(sql)) inventoryRequired = true;
            if (bundleRoot && usesBundleCounts) countFilters.push(value);
          }
          if (arg.name.value === "columns" && getNamedType(argType).name === "bundle_select_column" &&
              value?.some(imageColumn)) supported = false;
          if (["distinct_on","q","package_name","bundle_id"].includes(arg.name.value) &&
              value != null && (!Array.isArray(value) || value.length)) supported = false;
        } catch (error) { if (error instanceof Unsupported) supported = false; else throw error; }
      }
      // Aligned snapshots use the published index.
      const datePage = !this.document?.patchIndexesAligned && bundleRoot && args.order_by?.some(order => order.created_at);

      if (datePage && scopedBundleDate(args)) {
        // The inventory resolver prepares relationships before reporting a bad
        // window. Let it preserve error precedence across concurrent fields.
        if (args.limit !== 0) {
          try { pagination(args); }
          catch (error) { if (error instanceof CatalogError) inventoryRequired = true; else throw error; }
        }
        const [filter, order] = bundleDateKey(args);
        const window = queryKey([filter, order, args.offset ?? 0, args.limit ?? 25]);
        bundleDatePages.set(node, window);
        dateFilters.add(queryKey(filter));
        dateWindows.add(window);
      } else {
        if (args.order_by) {
          try { this.order(args); }
          catch (error) { if (error instanceof Unsupported) supported = false; else throw error; }
        }
        // A date lookup must not switch unrelated roots or per-parent lists
        // from one shared inventory to hundreds of individual SQL queries.
        if (node === root && field !== "catalog_generation" && field !== "__typename") inventoryRequired = true;
        const parent = parentType?.name;
        const relation = relations[parent]?.[field.replace(/_aggregate$/, "")];
        if (relation && !singleRelations.has(parent + ":" + relation[0])) inventoryRequired = true;
        const target = relation?.[0] ?? (parent === "bundle" && imageColumn(field) ? "source" : null);
        if (target && bundleDatePages.has(root))
          dateRelations.add(JSON.stringify([bundleDatePages.get(root), parent, target]));
      }
    }

    this.deriveBundleCounts = usesBundleCounts && await this.legacyAppIndex();
    // On uncertified snapshots each public patch_count can expand into a
    // subquery. Measure the SQL that will run, before sharing any alias's sort.
    if (this.deriveBundleCounts && bundleDatePages.size && supported && !inventoryRequired)
      inventoryRequired = countFilters.some(where => wideFilter(this.filter("bundle", {where}, [])));
    // Count each shared scan, page and singular lookup once, regardless of aliases.
    // Public pages have at most 100 rows and singular lookups batch 80 at a time.
    const dateQueries = dateFilters.size + dateWindows.size + 2 * dateRelations.size;
    if (bundleDatePages.size) {
      // The inventory reads sources and bundles in pages of 100, including
      // the final short page. Counts on recovered generations are estimates.
      // Keep small indexed lookups, but avoid a separate scan per alias when
      // the whole request could share a cheaper inventory.
      const pages = n => Number.isSafeInteger(n) && n >= 0 ? Math.floor(n / 100) + 1 : 1;
      const counts = this.manifest.counts;
      const inventoryQueries = pages(counts?.sources) + pages(counts?.bundles);
      const singlePage = 2 + 2 * singleRelations.size;
      if (inventoryRequired || dateQueries > this.remainingQueries() ||
          dateQueries > Math.max(singlePage, inventoryQueries)) return null;
    }
    if (!supported) return null;
    return execute({schema, document, variableValues:variables, operationName:payload.operationName,
      fieldResolver: async (source, args, context, info) => {
        if (["query_root","subscription_root"].includes(info.parentType.name)) {
          let kind = info.fieldName === "release" ? "bundle" : info.fieldName;
          if (kind === "catalog_generation") return this.manifest.generation;
          if (bundleDatePages.has(info.fieldNodes[0])) return this.bundleDatePage(args);
          if (kind === "historical_releases") return this.history(args);
          if (kind === "historical_release") return (await this.history({id:args.id,limit:1})).data[0] ?? null;
          if (kind === "historical_apps") return (await this.rows("app",{...args,include_archived:true,allowZeroLimit:true})).map(({__kind,__archived,...row})=>row);
          if (kind === "historical_sources") return (await this.rows("history_source", {...args,allowZeroLimit:true}));
          if (["historical_bundles","historical_patches","historical_packages","historical_patch_packages"].includes(kind)) {
            kind = {historical_bundles:"bundle",historical_patches:"patch",
              historical_packages:"package",historical_patch_packages:"patch_package"}[kind];
            return this.rows(kind,{...args,include_archived:true,allowZeroLimit:true});
          }
          if (kind.endsWith("_by_pk")) {
            kind = kind.slice(0,-6);
            const where = Object.fromEntries(Object.entries(args).map(([key,value])=>[key,{_eq:value}]));
            return (await this.rows(kind,{where,limit:1}))[0] ?? null;
          }
          if (kind.endsWith("_aggregate")) {
            kind = kind.slice(0,-10);
            return {aggregate:{count:countArgs=>this.count(kind,args,null,countArgs)},
              nodes:()=>this.rows(kind,{...args,allowZeroLimit:true})};
          }
          if (!kinds.has(kind)) return undefined;
          return this.rows(kind,{...args,allowZeroLimit:true});
        }
        const aggregateRelation = info.fieldName.endsWith("_aggregate");
        const relation = relations[source?.__kind]?.[aggregateRelation ?
          info.fieldName.slice(0,-10) : info.fieldName];
        if (relation) {
          const [kind, parentKey, childKey] = relation;
          args = {...args,include_archived:source.__archived,allowZeroLimit:true};
          const extra = {field:childKey,value:source[parentKey]};
          if (aggregateRelation && args.include_archived && (args.limit != null || args.offset))
            return this.aggregatePage(kind,args,extra,aggregate);
          if (aggregateRelation) return {aggregate:{count:countArgs=>this.count(kind,args,extra,countArgs)},
            nodes:()=>this.rows(kind,args,extra)};
          const rows = await this.relationRows(kind,args,extra,source?.__kind);
          return getNamedType(info.returnType).name === kind &&
            !String(info.returnType).includes("[") ? rows[0] ?? null : rows;
        }
        if (info.parentType.name === "historical_release" && info.fieldName === "document")
          return this.historyDocument(source.id,args,source);
        if (source?.__kind === "patch" && !source.__archived && info.fieldName === "compatiblePackages")
          return this.patchCompatibility(source, chargeShards);
        if (source?.__kind === "bundle" && imageColumn(info.fieldName)) {
          // Icon fields share the batched source lookup used by bundle.source.
          const rows = await this.relationRows("source", {include_archived: source.__archived},
            {field: "id", value: source.source_fk}, source.__kind);
          return bundleImages({...source, source: rows[0] ?? null})[info.fieldName];
        }
        const value = source?.[info.fieldName];
        return typeof value === "function" ? value(args) : value;
      }
    });
  }
}
