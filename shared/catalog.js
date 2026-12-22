import { gitHosts } from "./hosts.js";

export class CatalogError extends Error {
  constructor(message, status = 400) { super(message); this.status = status; }
}
export function normalizeSource(value) {
  let url;
  try { url = new URL(value.includes("://") ? value : "https://" + value); }
  catch { throw new CatalogError("Invalid source URL"); }
  let host = url.hostname.toLowerCase();
  let path;
  try { path = decodeURIComponent(url.pathname).replace(/^\/+|\/+$/g, "").replace(/\.git$/, ""); }
  catch { throw new CatalogError("Invalid encoded source URL"); }
  if (host === "api.github.com") { host = "github.com"; path = path.replace(/^repos\//, ""); }
  const kind = gitHosts[host === "github.com" && url.hostname === "api.github.com" ?
    "github.com" : url.host.toLowerCase()];
  if (kind === "gitlab") path = path.replace(/^api\/v4\/projects\//, "").split("/-/")[0];
  if (kind === "github") path = path.replace(/^api\/v3\/repos\//, "").replace(/^repos\//, "");
  if (kind === "gitea") path = path.replace(/^api\/v1\/repos\//, "");
  let parts = path.split("/");
  if (!kind || parts.length < 2 ||
      parts.some(p => !p || p === "." || p === ".."))
    throw new CatalogError("Expected a repository URL on a configured Git host");
  if (kind !== "gitlab") parts = parts.slice(0, 2);
  if (!["http:", "https:"].includes(url.protocol) || url.username || url.password)
    throw new CatalogError("Expected a repository URL without credentials");
  return (host === "github.com" ? "https://github.com" : url.origin) + "/" + parts.join("/");
}
export function catalogOrigins(config, fallback) {
  if (!config.live_data) return [fallback];
  const repo = config.repository.split("/").map(encodeURIComponent).join("/");
  return ["https://raw.githubusercontent.com/" + repo + "/" +
    encodeURIComponent(config.data_branch) + "/" + (config.database_path ?? "database") + "/", fallback];
}
export function canonicalBundleType(value) {
  if (value === "ReSeam") return "Reseam";
  if (typeof value === "string" && /^(?:Reseam|ReSeam|Morphe):[A-Za-z0-9._-]+$/.test(value))
    return value.startsWith("Morphe:") ? "Morphe:V1" : "Reseam";
  if (value === "ReVanced:V3") return "ReVanced:v21";
  if (value === "ReVanced:V4") return "ReVanced:v22";
  return value;
}
export function bundleTypeLabel(value) {
  value = canonicalBundleType(value);
  if (value === "ReVanced:v21") return "ReVanced v21";
  if (value === "ReVanced:v22") return "ReVanced v22";
  if (value?.startsWith("Morphe:")) return "Morphe";
  if (value === "Reseam" || value?.startsWith("Reseam:")) return "Reseam";
  return value;
}
export function bundleImages(bundle) {
  const source = bundle.source ?? {};
  const metadata = source.source_metadatum ?? {};
  const valid = value => {
    try {
      const url = new URL(value);
      return ["https:", "http:"].includes(url.protocol) && !url.username && !url.password ? url.href : null;
    } catch { return null; }
  };
  let owner = valid(metadata.owner_avatar_url);
  // Public GitHub owner images remain usable without repository metadata.
  if (!owner) {
    try {
      const url = new URL(source.url);
      const namespace = metadata.owner_name || source.namespace || url.pathname.split("/")[1];
      if (url.hostname === "github.com" && namespace)
        owner = "https://github.com/" + encodeURIComponent(namespace) + ".png?size=96";
    } catch { /* Unknown host: use the website's initials fallback. */ }
  }
  const morphe = bundle.bundle_type?.startsWith("Morphe:");
  return { icon_url: (morphe && valid(metadata.bundle_icon_url)) || owner,
    owner_avatar_url: owner };
}
export function isReseamBundleType(value) {
  const type = canonicalBundleType(value);
  return type === "Reseam" || Boolean(type?.startsWith("Reseam:"));
}
export function bundleImportPath(bundle, pinned = false) {
  const params = new URLSearchParams({ source_url: bundle.sourceUrl,
    version: pinned ? bundle.version : "latest",
    channel: bundle.isPrerelease ? "prerelease" : "stable" });
  return (isReseamBundleType(bundle.bundleType ?? bundle.bundle_type) ? "/api/reseam/bundle?" : "/api/v3/bundle?") + params;
}
export function reseamNativeImportPath(bundle, pinned = false) {
  if (!isReseamBundleType(bundle.bundleType ?? bundle.bundle_type)) return null;
  return bundleImportPath(bundle, pinned).replace(/^\/api\/reseam\/bundle\?/, "/api/reseam/patches.json?");
}
export function releaseTimestamp(value) {
  let date = String(value ?? "");
  // Legacy snapshots store UTC dates without a timezone suffix.
  if (/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?$/.test(date)) date += "Z";
  const parsed = Date.parse(date);
  return Number.isFinite(parsed) ? parsed : -Infinity;
}
export function compareReleaseDates(a, b) {
  const left = releaseTimestamp(a.created_at), right = releaseTimestamp(b.created_at);
  return left === right ? 0 : right - left;
}
export const ARCHIVE_OFFSET_BUDGET = 100000;
export function pagination(args = {}, maximum = 100) {
  const limit = Number(args.limit ?? 25), offset = Number(args.offset ?? 0);
  const maxOffset = args.include_archived === true ? ARCHIVE_OFFSET_BUDGET : 10000;
  if (!Number.isInteger(limit) || limit < 1 || limit > maximum ||
      !Number.isInteger(offset) || offset < 0 || offset > maxOffset)
    throw new CatalogError("limit must be 1–" + maximum + "; offset must be 0–" + maxOffset);
  return { limit, offset };
}
let regexMatcher = () => { throw new CatalogError("Regex filters are available through the API"); };
export function configureRegexMatcher(matcher) { regexMatcher = matcher; }
let aggregateMatcher = () => { throw new CatalogError("Aggregate filters are available through the API"); };
export function configureAggregateMatcher(matcher) { aggregateMatcher = matcher; }
let textComparator = (a,b) => a < b ? -1 : a > b ? 1 : 0;
export function configureTextComparator(compare) { textComparator = compare; }
export function isTimestampField(row, key) {
  // GraphQL follows the upstream column types: release and repository dates
  // are text; only refresh-job dates are timestamps. REST keeps date sorting.
  const kind = row?.__kind ?? row?.__aggregateKind;
  return kind ? kind === "refresh_jobs" &&
    ["started_at", "completed_at"].includes(key) : key.endsWith("_at");
}
export function compareValues(left, right, timestamp = false) {
  if (timestamp) { left = Date.parse(left); right = Date.parse(right); }
  if (typeof left === "string" && typeof right === "string") return textComparator(left,right);
  return left < right ? -1 : left > right ? 1 : 0;
}
let caseFolder = value => value.toLowerCase();
export function configureCaseFolder(folder) { caseFolder = folder; }
function like(value, pattern, insensitive) {
  if (value == null) return false;
  pattern = String(pattern);
  if (pattern.length > 512) throw new CatalogError("Search pattern too long");
  const text = Array.from(insensitive ? caseFolder(String(value)) : String(value));
  const glob = [];
  const characters = Array.from(insensitive ? caseFolder(pattern) : pattern);
  for (let position = 0; position < characters.length; position++) {
    if (characters[position] === "\\") {
      if (++position === characters.length) throw new CatalogError("Incomplete LIKE escape");
      glob.push({ literal: characters[position] });
    } else glob.push({ value: characters[position] });
  }
  // SQL wildcards with bounded greedy matching; avoid regex backtracking.
  let i = 0, j = 0, star = -1, checkpoint = 0;
  while (i < text.length) {
    if (glob[j]?.value === "%") { star = j++; checkpoint = i; }
    else if (glob[j]?.value === "_" || (glob[j]?.literal ?? glob[j]?.value) === text[i]) { i++; j++; }
    else if (star >= 0) { j = star + 1; i = ++checkpoint; }
    else return false;
  }
  while (glob[j]?.value === "%") j++;
  return j === glob.length;
}
function combineConditions(items, predicate, disjunction = false) {
  let unknown = false;
  for (const item of items) {
    const result = predicate(item);
    if (result === disjunction) return disjunction;
    if (result == null) unknown = true;
  }
  return unknown ? null : !disjunction;
}
export function matches(row, where = {}, depth = 0) {
  return filterResult(row, where, depth) === true;
}
export function filterResult(row, where, depth = 0) {
  if (!where || typeof where !== "object" || Array.isArray(where) || depth > 12)
    throw new CatalogError("Invalid or excessively nested filter");
  // Keep SQL UNKNOWN until the complete condition has been evaluated. Collapsing
  // a missing value to false early would make NOT include it incorrectly.
  return combineConditions(Object.entries(where), ([key, condition]) => {
    if (condition == null) return true;
    if (key === "_and" || key === "_or") {
      if (!Array.isArray(condition)) throw new CatalogError("Logical filters must be arrays");
      return combineConditions(condition, c => c == null ? true : filterResult(row, c, depth + 1), key === "_or");
    }
    if (key === "_not") {
      const result = filterResult(row, condition, depth + 1);
      return result == null ? null : !result;
    }
    if (key.endsWith("_aggregate") && Array.isArray(row[key.slice(0,-10)]))
      return aggregateMatcher(row[key.slice(0,-10)], condition);
    if (!(key in row)) throw new CatalogError("Unsupported filter field: " + key);
    const rawValue = row[key];
    const parsed = isTimestampField(row, key) && typeof rawValue === "string" ? Date.parse(rawValue) : NaN;
    const timestamp = Number.isFinite(parsed);
    const value = timestamp ? parsed : rawValue;
    // Relationship predicates use EXISTS: unknown comparisons in a related
    // row cannot satisfy the relation, and an empty relation is false.
    if (Array.isArray(value)) return value.some(v => matches(v, condition, depth + 1));
    if (value && typeof value === "object") return matches(value, condition, depth + 1);
    return combineConditions(Object.entries(condition), ([op, input]) => {
      const expected = timestamp && input != null && op !== "_is_null" ?
        Array.isArray(input) ? input.map(v => Date.parse(v)) : Date.parse(input) : input;
      switch (op) {
        case "_eq": return value == null || expected == null ? null : value === expected;
        case "_neq": return value == null || expected == null ? null : value !== expected;
        case "_in": case "_nin": {
          if (expected == null) return null;
          if (!Array.isArray(expected)) throw new CatalogError("Membership filters must be arrays");
          const found = !expected.length ? false : value == null ? null :
            expected.includes(value) ? true : expected.includes(null) ? null : false;
          return op === "_in" || found == null ? found : !found;
        }
        case "_is_null": return input == null ? true : (value == null) === expected;
        case "_ilike": case "_like":
          return value == null || expected == null ? null : like(value, expected, op === "_ilike");
        case "_nlike": case "_nilike":
          return value == null || expected == null ? null : !like(value, expected, op === "_nilike");
        case "_regex": case "_iregex": case "_nregex": case "_niregex":
        case "_similar": case "_nsimilar": {
          if (value == null || expected == null) return null;
          const found = regexMatcher(String(value), expected, op);
          return op.startsWith("_n") ? !found : found;
        }
        case "_gt": return value == null || expected == null ? null : compareValues(value, expected) > 0;
        case "_gte": return value == null || expected == null ? null : compareValues(value, expected) >= 0;
        case "_lt": return value == null || expected == null ? null : compareValues(value, expected) < 0;
        case "_lte": return value == null || expected == null ? null : compareValues(value, expected) <= 0;
        default: throw new CatalogError("Unsupported filter operator: " + op);
      }
    });
  });
}
export function sortKeys(order, prefix = []) {
  return (Array.isArray(order) ? order : [order]).flatMap(part =>
    Object.entries(part ?? {}).flatMap(([key, direction]) =>
      typeof direction === "object" ? sortKeys(direction, [...prefix, key]) :
        [{ path: [...prefix, key], direction }]));
}
function sortTimestamp(value, cache) {
  if (value == null) return value;
  if (typeof value !== "string") return Date.parse(value);
  let parsed = cache.get(value);
  if (parsed === undefined) {
    parsed = Date.parse(value);
    cache.set(value, parsed);
  }
  return parsed;
}
export function selectRows(rows, args = {}, maximum = 100) {
  const { limit, offset } = pagination(args, maximum);
  const where = args.where;
  let result = rows.filter(row => where == null || matches(row, where));
  const keys = args.order_by == null ? [] : sortKeys(args.order_by);
  if (!keys.length) keys.push({path:["id"],direction:"asc"});
  const specs = keys.map(({path, direction}) => {
    if (!["asc", "desc", "asc_nulls_first", "asc_nulls_last",
          "desc_nulls_first", "desc_nulls_last"].includes(direction))
      throw new CatalogError("Invalid order direction");
    const ascending = direction.startsWith("asc");
    const nullsFirst = direction.endsWith("nulls_first") ||
      (!ascending && !direction.endsWith("nulls_last"));
    const field = path.at(-1);
    return { parents: path.slice(0, -1), field, dateField: field.endsWith("_at"), ascending, nullsFirst };
  });
  let timestamps;
  result.sort((a, b) => {
    for (const { parents, field, dateField, ascending, nullsFirst } of specs) {
      let leftParent = a, rightParent = b;
      for (const key of parents) {
        leftParent = leftParent?.[key];
        rightParent = rightParent?.[key];
      }
      let left = leftParent?.[field], right = rightParent?.[field];
      if (dateField && isTimestampField(leftParent, field)) {
        timestamps ??= new Map();
        left = sortTimestamp(left, timestamps);
        right = sortTimestamp(right, timestamps);
      }
      if (left == null && right == null) continue;
      if (left == null || right == null) return left == null ? (nullsFirst ? -1 : 1) :
        (nullsFirst ? 1 : -1);
      const compared = compareValues(left,right);
      if (compared) return ascending ? compared : -compared;
    }
    if (a.__kind === "patch_package") return a.patch_fk - b.patch_fk || a.package_fk - b.package_fk;
    return String(a.id ?? a.name).localeCompare(String(b.id ?? b.name));
  });
  if (args.distinct_on?.length) {
    const seen = new Set();
    result = result.filter(row => {
      const key = JSON.stringify(args.distinct_on.map(field => row[field]));
      if (seen.has(key)) return false;
      seen.add(key); return true;
    });
  }
  const data = !offset && limit >= result.length ? result : result.slice(offset, offset + limit);
  return { data, total: result.length, limit, offset };
}
export function packageQueryMatcher(query) {
  const value = query.trim().toLowerCase();
  const atIndex = value.indexOf("@");
  const name = atIndex >= 0 ? value.slice(0, atIndex) : value;
  const version = atIndex >= 0 ? value.slice(atIndex + 1) : undefined;
  return (packageName, appName, versions, unrestricted) => {
    if (!value) return true;
    const nameMatches = (packageName + " " + (appName || "")).toLowerCase().includes(name);
    if (version !== undefined) return nameMatches && (!version || unrestricted ||
      versions.some(v => String(v).toLowerCase() === version));
    return nameMatches || versions.some(v => String(v).toLowerCase().includes(value));
  };
}
export function packageFilterMatches(packages, query) {
  const matchesPackage = packageQueryMatcher(query);
  return packages.some(pkg => matchesPackage(pkg.name, pkg.app_name, pkg.versions, !pkg.versions.length));
}
export function appWithReferences(app, bundles) {
  return {...app, bundles, bundle_count: bundles.length,
    patch_count: bundles.some(ref => ref.compatibility_unknown) ? null :
      bundles.reduce((total, ref) => total + ref.patch_count, 0),
    versions: [...new Set(bundles.flatMap(ref => ref.versions))].sort(),
    unrestricted: bundles.some(ref => ref.unrestricted)};
}
function unknownCompatibility(ref) {
  return {...ref, patch_count: 0, versions: [], unrestricted: false, compatibility_unknown: true};
}
export function mayHaveInternalPatches(type) {
  return isReseamBundleType(type) || canonicalBundleType(type) === "Morphe:V1";
}
export function isInternalPatch(patch) {
  return patch.hidden === true || patch.loader_excluded === true;
}
export function isPublicPatch(patch, publicBundles) {
  return !isInternalPatch(patch) && publicBundles.has(patch.bundle_id);
}
export function checkPatchShardCount(count) {
  if (count > 24)
    throw new CatalogError("Patch query spans too many shards; filter by bundle or package", 422);
}
export function packagePages(index, name) {
  if (index.packages) return Object.hasOwn(index.packages, name) ? index.packages[name] : [];
  if (!index.packageBundles) return index.pages;
  return [...new Set((index.packageBundles.get(name) ?? []).flat())].sort();
}
export function patchMatchesText(patch, query) {
  return !query || ((patch.name ?? "") + " " + (patch.description ?? "")).toLowerCase().includes(query);
}
export function patchPackages(patch) {
  return patch.packages.flatMap(p => (p.versions.length ? p.versions : [null]).map(version =>
    ({ package: { name: p.name, version, app_name: p.app_name ?? p.name, icon_url: p.icon_url ?? null }, patch_id: patch.id })));
}
// Only transport failures can fall back to an alternate index. Keep decoding
// and integrity checks outside this boundary, even when they throw TypeError.
async function snapshotBytes(fetcher, url) {
  try {
    const response = await fetcher(url);
    if (response.ok) return new Uint8Array(await response.arrayBuffer());
    const {status} = response;
    const detail = status >= 500 && response.json ? await response.json().catch(() => null) : null;
    const error = new CatalogError("Catalog generation unavailable; retry shortly", 503);
    error.generationUnavailable = [404, 409, 410].includes(status) || detail?.code === "GENERATION_MISMATCH";
    error.transportFailure = !error.generationUnavailable && (status === 408 || status === 429 ||
      (status >= 500 && (!detail?.code || ["R2_UNAVAILABLE", "UPSTREAM_UNAVAILABLE"].includes(detail.code))));
    throw error;
  } catch (error) {
    if (error instanceof TypeError || error?.name === "TimeoutError") error.transportFailure = true;
    throw error;
  }
}

export class Catalog {
  constructor(base, fetcher = fetch, enforceBudget = true) {
    this.enforceBudget = enforceBudget;
    this.base = base.endsWith("/") ? base : base + "/";
    this.fetcher = (...args) => fetcher.call(globalThis, ...args);
    this.loaded = new Map();
    this.bytes = 0;
    this.requests = 0;
  }
  async initialize() {
    const response = await this.fetcher(new URL("manifest.json", this.base), { cache: "no-cache" });
    if (!response.ok) throw new CatalogError("Catalog manifest unavailable", 503);
    const manifest = await response.json();
    if (manifest.schema_version !== 1 ||
        !/^snapshots\/[a-f0-9]{24}$/.test(manifest.snapshot) ||
        manifest.snapshot !== "snapshots/" + manifest.generation)
      throw new CatalogError("Invalid catalog generation", 503);
    if (manifest.snapshot_ref !== undefined && !/^[a-f0-9]{40}$/.test(manifest.snapshot_ref))
      throw new CatalogError("Invalid catalog snapshot reference",503);
    this.manifest = manifest;
    this.snapshotBase = new URL(this.base);
    // The branch manifest can outlive retention at HEAD. Commit URLs keep
    // lazy reads available even after that generation is pruned from the branch.
    if (manifest.snapshot_ref && this.snapshotBase.hostname === "raw.githubusercontent.com") {
      const parts = this.snapshotBase.pathname.split("/");
      if (parts.length < 5) throw new CatalogError("Invalid GitHub catalog origin",503);
      parts[3] = manifest.snapshot_ref;
      this.snapshotBase.pathname = parts.join("/");
    }
    return this;
  }
  get remainingBytes() { return 12 * 1024 * 1024 - this.bytes; }
  async file(name) {
    if (!this.loaded.has(name)) {
      const metadata = this.manifest.files[name];
      if (!metadata || name.includes("..") || name.startsWith("/"))
        throw new CatalogError("Unknown catalog index", 503);
      this.requests++;
      this.bytes += metadata.bytes;
      if (this.enforceBudget && (this.requests > 36 || this.remainingBytes < 0))
        throw new CatalogError("Query exceeds catalog budget; narrow the source or package filter", 422);
      this.loaded.set(name, (async () => {
        const bytes = await snapshotBytes(this.fetcher, new URL(this.manifest.snapshot + "/" + name, this.snapshotBase));
        if (bytes.length !== metadata.bytes) throw new CatalogError("Catalog size mismatch", 503);
        const hash = [...new Uint8Array(await crypto.subtle.digest("SHA-256", bytes))]
          .map(n => n.toString(16).padStart(2, "0")).join("");
        if (hash !== metadata.sha256) throw new CatalogError("Catalog integrity mismatch", 503);
        const data = JSON.parse(new TextDecoder().decode(bytes));
        if (name === "bundles.json" || name === "app-bundles.json" ||
            name.startsWith("imports/")) return data.map(row => ({
          ...row, bundle_type: canonicalBundleType(row.bundle_type)
        }));
        if (/^bundles\//.test(name)) data.bundle_type = canonicalBundleType(data.bundle_type);
        return data;
      })());
    }
    try { return await this.loaded.get(name); }
    catch (error) { this.loaded.delete(name); throw error; }
  }
  async sources() { return this.file("sources.json"); }
  numberedPatchPages() {
    return this.patchPages ??= Object.keys(this.manifest.files).filter(name => /^patches\/\d+\.json$/.test(name)).sort();
  }
  async patchIndex(bundleRows) {
    const {files} = this.manifest;
    if (files["patch-index.json"]) return this.file("patch-index.json");
    if (!files["patch-bundle-index.json"]) return {pages: this.numberedPatchPages()};
    if (this.compactPatchIndex) return this.compactPatchIndex;
    // Old bundle package lists are supersets, not proof of a public link.
    // Keep references to the postings instead of expanding every name × page pair.
    const bundles = await this.file("patch-bundle-index.json");
    const visible = bundleRows ?? await this.bundles({compact: true, graphql: !files["app-bundles.json"]});
    const packageBundles = visible.every(row => Array.isArray(row.packages)) ? new Map() : null;
    const pages = new Set();
    for (const row of visible) {
      if (!Object.hasOwn(bundles, row.id)) continue;
      const postings = bundles[row.id];
      for (const page of postings) pages.add(page);
      if (packageBundles) for (const name of row.packages) {
        if (!packageBundles.has(name)) packageBundles.set(name, []);
        packageBundles.get(name).push(postings);
      }
    }
    const index = {bundles, pages: [...pages].sort(), packageBundles};
    if (!bundleRows) this.compactPatchIndex = index;
    return index;
  }
  async certifiedIndexes() {
    return this.manifest.files?.["patch-statistics.json"] &&
      (await this.file("patch-statistics.json")).public_index_version === 1;
  }
  hasPatchInventory() {
    const {files} = this.manifest;
    return Boolean(files["patch-bundle-index.json"] || files["patch-index.json"] || this.numberedPatchPages().length);
  }
  async legacyAppIndex() {
    return this.hasPatchInventory() && !await this.certifiedIndexes();
  }
  async appPatches(ids, current, chargeShards) {
    const index = this.manifest.files["patch-bundle-index.json"] ?
      {bundles: await this.file("patch-bundle-index.json")} : await this.patchIndex();
    const pages = new Set(index.bundles ? ids.flatMap(id =>
      Object.hasOwn(index.bundles, id) ? index.bundles[id] : []) : index.pages);
    if (chargeShards) chargeShards(pages);
    else if (this.enforceBudget || !index.bundles) checkPatchShardCount(pages.size);
    const rows = [];
    for (const page of pages) {
      if (!current()) return null;
      for (const patch of await this.file(page)) rows.push(patch);
    }
    return rows;
  }
  async bundleInventory(bundles, candidates, current = () => true, chargeShards) {
    // Legacy summaries can include hidden Reseam patches and Morphe loader helpers.
    // Check selected releases once per generation, not the entire archive.
    const selected = bundles.filter(bundle => mayHaveInternalPatches(bundle.bundle_type));
    if (!selected.length || !await this.legacyAppIndex() || !current()) return new Map();
    const ids = candidates?.();
    this.inventories ??= new Map();
    const missing = [...new Set(selected.map(row => row.catalog_id ?? row.id))]
      .filter(id => (!ids || ids.has(id)) && !this.inventories.has(id));
    if (missing.length) {
      const patches = await this.appPatches(missing, current, chargeShards);
      if (!patches || !current()) return new Map();
      const links = new Map(missing.map(id => [id, {apps: new Map(), patch_count: 0, internal: 0}]));
      for (const patch of patches) {
        const inventory = links.get(patch.bundle_id);
        if (!inventory) continue;
        if (isInternalPatch(patch)) {
          inventory.internal++;
          continue;
        }
        // Universal patches count even without apps. Multiple links still count once.
        inventory.patch_count++;
        const {apps} = inventory;
        const seen = new Set();
        for (const pkg of patch.packages) {
          if (!apps.has(pkg.name)) apps.set(pkg.name, {bundle_id: patch.bundle_id,
            patch_count: 0, versions: new Set(), unrestricted: false});
          const ref = apps.get(pkg.name);
          if (!seen.has(pkg.name)) ref.patch_count++;
          seen.add(pkg.name);
          for (const version of pkg.versions) ref.versions.add(version);
          ref.unrestricted ||= pkg.unrestricted ?? !pkg.versions.length;
        }
      }
      for (const [id, inventory] of links) {
        for (const ref of inventory.apps.values()) ref.versions = [...ref.versions].sort();
        inventory.packages = [...inventory.apps.keys()].sort();
        this.inventories.set(id, inventory);
      }
    }
    return this.inventories;
  }
  checkedBundle(bundle) {
    const inventory = this.inventories?.get(bundle.catalog_id ?? bundle.id);
    if (!inventory) return bundle;
    // An unverified list does not establish a verified patch count.
    const patch_count = bundle.metadata_status === "verified" || bundle.patch_count ?
      inventory.patch_count : bundle.patch_count;
    return {...bundle, patch_count, packages: inventory.packages};
  }
  async comparisonCounts(ids) {
    // Static cards may already show recounted totals. Start with the publisher's
    // cached counts and deduct only the internal rows actually present.
    const rows = (await this.file("bundles.json")).filter(row => ids.has(row.id));
    const inventory = await this.bundleInventory(rows);
    const counts = new Map();
    for (const row of rows) {
      const internal = inventory.get(row.id)?.internal ?? 0;
      counts.set(row.id, Number.isSafeInteger(row.patch_count) ? row.patch_count - internal : row.patch_count);
    }
    return counts;
  }
  async checkedBundles(bundles) {
    const inventory = await this.bundleInventory(bundles);
    return inventory.size ? bundles.map(bundle => this.checkedBundle(bundle)) : bundles;
  }
  async checkedApps(apps, bundles, candidates, current) {
    const links = await this.bundleInventory(bundles, candidates, current);
    if (!links.size) return apps;
    return apps.flatMap(app => {
      if (!app.bundles.some(ref => links.has(ref.bundle_id))) return [app];
      const refs = app.bundles.map(ref => links.has(ref.bundle_id) ?
        links.get(ref.bundle_id).apps.get(app.package_name) : ref).filter(Boolean);
      return refs.length ? [appWithReferences(app, refs)] : [];
    });
  }
  async apps({ bundleId, bundleRows, deferCompatibility = false } = {}) {
    if (this.manifest.files["apps.json"]) {
      const apps = await this.file("apps.json");
      if (!this.hasPatchInventory() && !await this.certifiedIndexes())
        return apps.map(app => appWithReferences(app, app.bundles.map(unknownCompatibility)));
      if (deferCompatibility || !await this.legacyAppIndex()) return apps;
      return this.checkedApps(apps, await this.bundles({compact: true, id: bundleId}));
    }
    // Reuse selected compact rows when they carry package names. Older indexes
    // need the full summaries, or the detail for an exact bundle lookup.
    const bundles = bundleRows?.every(row => Array.isArray(row.packages)) ? bundleRows :
      await this.bundles({ compact: bundleId != null, id: bundleId });
    const apps = (await this.file("packages.json")).map(packageRow => ({
      package_name: packageRow.name, app_name: packageRow.app_name || packageRow.name,
      icon_url: packageRow.icon_url || null, metadata_source: null, bundles: [],
      // Global versions can narrow candidate searches, never prove a bundle link.
      ...(deferCompatibility && {versions: packageRow.versions})
    }));
    const byPackage = new Map(apps.map(app => [app.package_name, app]));
    for (const bundle of bundles) {
      const names = bundle.packages ?? (await this.file("bundles/" + bundle.id + ".json")).packages;
      for (const name of names) byPackage.get(name)?.bundles.push(unknownCompatibility({bundle_id: bundle.id}));
    }
    return apps;
  }
  async bundleApps(id, bundle) {
    const name = "bundle-apps/" + id + ".json";
    if (this.manifest.files[name]) {
      const rows = await this.file(name);
      if (!rows.length) return rows;
      if (!this.hasPatchInventory() && !await this.certifiedIndexes()) return rows.map(unknownCompatibility);
      const bundles = bundle ? [bundle] : await this.bundles({compact: true, id});
      const links = (await this.bundleInventory(bundles)).get(id)?.apps;
      if (!links) return rows;
      return rows.flatMap(row => {
        const ref = links.get(row.package_name);
        return ref ? [{...row, ...ref}] : [];
      });
    }
    let apps = await this.apps({bundleId: id, deferCompatibility: Boolean(bundle)});
    if (bundle) apps = await this.checkedApps(apps, [bundle]);
    return apps.flatMap(app => app.bundles
      .filter(reference => reference.bundle_id === id)
      .map(reference => ({ package_name: app.package_name, app_name: app.app_name,
        icon_url: app.icon_url, metadata_source: app.metadata_source ?? null, ...reference })));
  }
  async importBundles(sourceUrl) {
    const canonical = normalizeSource(sourceUrl).toLowerCase();
    const source = (await this.sources()).find(row => row.url.toLowerCase() === canonical);
    if (!source || source.enabled === false) return [];
    const name = "imports/" + source.id + ".json";
    // Older published snapshots predate the compact source index.
    const rows = await this.file(this.manifest.files[name] ? name : "bundles.json");
    return rows.filter(bundle => bundle.source_id === source.id && bundle.availability !== "unavailable")
      .map(bundle => ({ ...bundle, source }));
  }
  async bundleIndex(name) {
    const data = await this.file(name);
    return name === "graphql-bundles.json" ? data.rows.map(values =>
      Object.fromEntries(data.columns.map((key, index) => [key, values[index]]))) : data;
  }
  async legacyBundleVisibility(rows, index, detailId) {
    // Decide which indexes can verify visibility before reading the required
    // detail. Missing availability must not become proof if that read uses up the budget.
    const remaining = this.remainingBytes;
    const fits = name => this.loaded.has(name) || this.manifest.files[name] &&
      (!this.enforceBudget || this.manifest.files[name].bytes <= remaining);
    const requested = detailId == null ? null : "bundles/" + detailId + ".json";
    if (requested && fits(requested)) {
      const detail = await this.file(requested);
      if (Object.hasOwn(detail, "availability")) return [detail];
    }
    if (fits("bundles.json")) return this.file("bundles.json");
    const other = index === "app-bundles.json" ? "graphql-bundles.json" : "app-bundles.json";
    if (fits(other)) {
      const alternate = await this.bundleIndex(other);
      if (alternate.every(row => Object.hasOwn(row, "availability"))) return alternate;
    }
    // Small catalogs can have oversized release notes. Bound the detail fallback
    // before scheduling any requests, even for a catalog with thousands of rows.
    const details = rows.map(row => "bundles/" + row.id + ".json");
    const missing = details.filter(name => !this.loaded.has(name));
    if (missing.length + this.requests > 36 || missing.reduce((bytes, name) =>
      bytes + (this.manifest.files[name]?.bytes ?? Infinity), 0) > this.remainingBytes)
      throw new CatalogError("Query exceeds catalog budget; narrow the source or package filter", 422);
    return Promise.all(details.map(name => this.file(name)));
  }
  async bundles({ compact = false, graphql = false, id, preferDetail = false, candidates } = {}) {
    const sources = new Map((await this.sources()).filter(row => row.enabled !== false).map(row => [row.id, row]));
    const {files} = this.manifest;
    const index = graphql && files["graphql-bundles.json"] ? "graphql-bundles.json" :
      compact && files["app-bundles.json"] ? "app-bundles.json" : "bundles.json";
    // Narrow candidates before legacy visibility checks can fetch unrelated details.
    let rows = (await this.bundleIndex(index)).filter(row =>
      (id == null || row.id === id) && sources.has(row.source_id) && row.availability !== "unavailable")
      .map(row => ({...row, source: sources.get(row.source_id), bundle_type: canonicalBundleType(row.bundle_type)}));
    if (candidates) rows = await candidates(rows);
    if (index !== "bundles.json") {
      const unknown = rows.filter(row => !Object.hasOwn(row, "availability"));
      if (unknown.length) {
        const reference = await this.legacyBundleVisibility(unknown, index, preferDetail ? id : undefined);
        const visible = new Set(reference.filter(row => row.availability !== "unavailable").map(row => row.id));
        rows = rows.filter(row => Object.hasOwn(row, "availability") || visible.has(row.id));
      }
    }
    const bundles = rows.map(row => ({...row, ...bundleImages(row)}));
    // The static site shows only current releases at startup. API queries
    // select their candidates before checking any patch postings.
    if (this.enforceBudget || compact || graphql) return bundles;
    await this.checkedBundles(bundles.filter(bundle => bundle.is_latest || id != null));
    return bundles.map(bundle => this.checkedBundle(bundle));
  }
  async changelogBundles() {
    this.changelogIndex ??= (async () => {
      // D1 bootstraps only current bundles. Read the full index on older snapshots.
      const compact = Boolean(this.manifest.files["changelogs.json"]);
      const [index, sources] = await Promise.all([
        this.file(compact ? "changelogs.json" : "bundles.json"), this.sources()
      ]);
      const byId = new Map(sources.filter(source => source.enabled !== false)
        .map(source => [source.id, source]));
      const rows = compact ? index.rows.map(values =>
        Object.fromEntries(index.columns.map((column, i) => [column, values[i]]))
      ) : index.filter(bundle => bundle.availability !== "unavailable" && bundle.description?.trim());
      return rows.flatMap(bundle => {
        const source = byId.get(bundle.source_id);
        return source ? [{ ...bundle, source, bundle_type: canonicalBundleType(bundle.bundle_type) }] : [];
      });
    })().catch(error => {
      this.changelogIndex = null;
      throw error;
    });
    return this.changelogIndex;
  }
  async patchCandidates(pages, reverse) {
    const shards = await Promise.all(pages.map(page => this.file(page)));
    // Reverse only local arrays, never the cached shard contents.
    return reverse ? shards.reverse().flat().reverse() : shards.flat();
  }
  async patchRows(args = {}, options) {
    const cursor = args.page_cursor;
    const readPage = await this.preparePatchRows(args, options);
    return readPage(cursor);
  }
  // One reader per query and snapshot. Website callers consume raw matches immediately;
  // API callers still receive the related bundle and expanded package rows.
  async preparePatchRows({ q = "", package: packageName, bundle_id: bundleId, bundle_ids: bundleIds,
                    page_count = 12, all = false, include_unverified = false, patch_id: patchId, patch_ids: patchIds,
                    compact_bundles = false, bundle_rows: bundleRows, reverse_pages = false, chargeShards } = {}, { website = false } = {}) {
    const scoped = (bundleId || bundleIds) && !packageName && patchId == null &&
      !patchIds && this.manifest.files["patch-bundle-index.json"];
    let index, pages;
    if (scoped) {
      const bundles = await this.file("patch-bundle-index.json");
      const ids = bundleIds ?? [bundleId];
      pages = [...new Set(ids.flatMap(id =>
        Object.hasOwn(bundles,id) ? bundles[id] : []))].sort();
      index = { bundles };
    } else {
      // REST app rows already carry the selected package lists. GraphQL's
      // scalar rows do not, so it still needs the separate app index.
      index = await this.patchIndex(compact_bundles ? bundleRows : undefined);
      pages = index.pages;
    }
    function intersect(candidate, extra) {
      if (candidate === pages) return;
      const selected = new Set(candidate ?? []);
      if (extra) for (const page of extra) selected.add(page);
      pages = pages.filter(page => selected.has(page));
    }
    function own(indexRows, key) {
      return indexRows && Object.hasOwn(indexRows,key) ? indexRows[key] : [];
    }
    if (patchId != null && index.patch_ids) intersect(own(index.patch_ids,String(patchId)));
    if (patchIds && index.patch_ids)
      intersect(patchIds.flatMap(id => own(index.patch_ids,String(id))));
    // Scoped pages already cover bundleIds, or bundleId when no list was supplied.
    if (bundleId && index.bundles && (!scoped || bundleIds)) intersect(own(index.bundles,bundleId));
    if (bundleIds && index.bundles && !scoped) intersect(bundleIds.flatMap(id => own(index.bundles,id)));
    if (packageName) intersect(packagePages(index, packageName));
    const unicodeSearch = /[^\x00-\x7F]/.test(q);
    q = q.toLowerCase();
    if (q.length > 512) throw new CatalogError("Search text too long");
    const characters = Array.from(q);
    // Unicode postings are generated with JavaScript lowercase semantics,
    // independently of Python's Unicode tables. Read a few small buckets,
    // without loading the full Unicode patch text on every search.
    const modernUnicode = unicodeSearch && this.manifest.files["search-unicode-v2/0-0.json"];
    let unicodePages = null;
    if (modernUnicode && characters.length < 3) {
      const bucket = characters.length === 1 ?
        "search-unicode-short/1-" + (characters[0].codePointAt(0) % 16) + ".json" :
        "search-unicode-short/2-" + (characters[0].codePointAt(0) % 16) + "-" +
          (characters[1].codePointAt(0) % 16) + ".json";
      unicodePages = this.manifest.files[bucket] ? (await this.file(bucket))[q] ?? [] : [];
    } else if (modernUnicode) {
      const grams = new Map();
      for (let i = 0; i < characters.length - 2; i++) {
        const gram = characters[i] + characters[i+1] + characters[i+2];
        const bucket = "search-unicode-v2/" + (characters[i].codePointAt(0) % 16) +
          "-" + (characters[i+1].codePointAt(0) % 16) + ".json";
        grams.set(gram,bucket);
      }
      const cheapest = [...grams].sort((a,b) =>
        (this.manifest.files[a[1]]?.bytes ?? Infinity) -
        (this.manifest.files[b[1]]?.bytes ?? Infinity));
      const loaded = new Map();
      let bytes = 0, chosen = 0;
      for (const [gram,bucket] of cheapest) {
        const added = loaded.has(bucket) ? 0 : this.manifest.files[bucket]?.bytes ?? 0;
        if (chosen && bytes + added > 2 * 1024 * 1024) continue;
        if (!loaded.has(bucket)) loaded.set(bucket, await this.file(bucket));
        const postings = loaded.get(bucket)[gram] ?? [];
        if (unicodePages === null) unicodePages = postings;
        else {
          const selected = new Set(postings);
          unicodePages = unicodePages.filter(page => selected.has(page));
        }
        bytes += added;
        if (++chosen === 3 || !unicodePages.length) break;
      }
      unicodePages ??= [];
    } else if (unicodeSearch && this.manifest.files["search-unicode-text.json"]) {
      // Snapshots written before the sharded index use original text.
      unicodePages = Object.entries(await this.file("search-unicode-text.json"))
        .filter(([,texts]) => texts.some(text => text.toLowerCase().includes(q)))
        .map(([page]) => page);
    }
    function intersectSearch(candidate) {
      intersect(candidate, unicodePages);
    }
    if (unicodeSearch && !unicodePages) {
      // Older snapshots without a Unicode index must scan scoped pages.
    } else if (unicodeSearch && /[^\x00-\x7F]/.test(q)) {
      intersect(unicodePages);
    } else if (characters.length && characters.length < 3) {
      const bucket = characters.length === 1 ?
        "search-short/1-" + (characters[0].codePointAt(0) % 16) + ".json" :
        "search-short/2-" + (characters[0].codePointAt(0) % 16) + "-" +
          (characters[1].codePointAt(0) % 16) + ".json";
      if (this.manifest.files[bucket]) intersectSearch((await this.file(bucket))[q]);
      else if (this.manifest.files["search-v2/0-0.json"]) {
        // New snapshots intentionally omit empty short-search buckets. Their
        // absence means no public matches, unlike older snapshots without a
        // short-search index, which must retain the full-scan fallback.
        intersectSearch([]);
      }
    } else if (characters.length >= 3) {
      const buckets = new Map();
      const candidateGrams = new Map();
      for (let i = 0; i < characters.length - 2; i++) {
        const gram = characters[i] + characters[i+1] + characters[i+2];
        const first = characters[i].codePointAt(0) % 16;
        const second = characters[i + 1].codePointAt(0) % 16;
        const v2 = "search-v2/" + first + "-" + second + ".json";
        const bucket = this.manifest.files[v2] ? v2 : "search/" + first + ".json";
        candidateGrams.set(gram, bucket);
      }
      // A few indexed trigrams form a safe superset of the matches. The
      // complete substring check below retains exact results, without loading
      // dozens of large index files for long searches.
      const cheapest = [...candidateGrams].sort((a,b) =>
        (this.manifest.files[a[1]]?.bytes ?? Infinity) -
        (this.manifest.files[b[1]]?.bytes ?? Infinity));
      let indexBytes = 0, chosen = 0;
      for (const [gram,bucket] of cheapest) {
        const added = buckets.has(bucket) ? 0 : this.manifest.files[bucket]?.bytes ?? 0;
        if (chosen && indexBytes + added > 2 * 1024 * 1024) continue;
        if (!buckets.has(bucket)) buckets.set(bucket, await this.file(bucket));
        intersectSearch(buckets.get(bucket)[gram]);
        indexBytes += added;
        if (++chosen === 3 || !pages.length) break;
      }
    }
    if (all) checkPatchShardCount(pages.length);
    if (reverse_pages) pages = pages.slice().reverse();
    const allowedBundles = bundleIds && new Set(bundleIds);
    let bundles;
    return async (page_cursor = 0) => {
      if (!Number.isInteger(+page_cursor) || +page_cursor < 0 || +page_cursor > pages.length)
        throw new CatalogError("Invalid page_cursor");
      const selected = all ? pages : pages.slice(+page_cursor, +page_cursor + page_count);
      if (!selected.length) return { rows: [], next_cursor: null, candidate_pages: pages.length };
      bundles ??= new Map((bundleRows ?? await this.bundles({ compact: compact_bundles }))
        .filter(b => b.availability !== "unavailable" && b.source?.enabled !== false)
        .map(b => [b.id, b]));
      chargeShards?.(selected);
      const candidates = await this.patchCandidates(selected, reverse_pages);
      const matches = candidates
        .filter(p => isPublicPatch(p, bundles) &&
          (!patchIds || patchIds.includes(p.legacy_id)) &&
          (include_unverified || p.metadata_status === "verified") && patchMatchesText(p, q) &&
          (!bundleId || p.bundle_id === bundleId) &&
          (!allowedBundles || allowedBundles.has(p.bundle_id)) &&
          (!packageName || p.packages.some(pkg => pkg.name === packageName)));
      const rows = website ? matches : matches.map(p =>
        ({ ...p, bundle: bundles.get(p.bundle_id), patch_packages: patchPackages(p) }));
      const next = +page_cursor + selected.length;
      return { rows, next_cursor: next < pages.length ? next : null,
               candidate_pages: pages.length };
    };
  }
}
