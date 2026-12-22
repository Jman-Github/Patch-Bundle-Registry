import { canonicalBundleType, Catalog, CatalogError, pagination } from "./catalog.js";

function normalizeBundle(row) {
  const type = canonicalBundleType(row.bundle_type);
  return type === row.bundle_type ? row : {...row, bundle_type:type};
}

// Allow the manifest read to span a short publication outage. Other reads
// keep fewer base delays; valid 503 hints share one 43s wait budget per read.
const manifestRetryDelays = [1000, 3000, 7000];
const pageRetryDelays = [200, 400];
const maxServerWaitRetries = 4;
const maxShortRetries = 4;
const imfDate = /^(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun), (\d{2}) (Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec) (\d{4}) (\d{2}):(\d{2}):(\d{2}) GMT$/i;
const rfc850Date = /^(?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday), (\d{2})-(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)-(\d{2}) (\d{2}):(\d{2}):(\d{2}) GMT$/i;
const asctimeDate = /^(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun) (Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec) ([ \d]\d) (\d{2}):(\d{2}):(\d{2}) (\d{4})$/i;
const monthNames = ["Jan","Feb","Mar","Apr","May","Jun","Jul","Aug","Sep","Oct","Nov","Dec"];
const monthIndex = value => monthNames.indexOf(value.slice(0,1).toUpperCase()+value.slice(1).toLowerCase());

function utcTimestamp(year, month, day, hour, minute, second) {
  if (hour > 23 || minute > 59 || second > 59 || day < 1) return NaN;
  const time = Date.UTC(year, month, day, hour, minute, second);
  const date = new Date(time);
  if (date.getUTCFullYear() !== year || date.getUTCMonth() !== month || date.getUTCDate() !== day ||
      date.getUTCHours() !== hour || date.getUTCMinutes() !== minute || date.getUTCSeconds() !== second)
    return NaN;
  return time;
}

function retryAfterMilliseconds(value) {
  const text = value.trim();
  if (/^\d+$/.test(text)) return Number(text)*1000;
  let match = text.match(imfDate);
  if (match) {
    const time = utcTimestamp(+match[3],monthIndex(match[2]),+match[1],+match[4],+match[5],+match[6]);
    return Number.isFinite(time) ? dateDelay(time) : NaN;
  }
  match = text.match(rfc850Date);
  if (match) {
    const nowMs = Date.now();
    const now = new Date(nowMs);
    const build = year => utcTimestamp(year,monthIndex(match[2]),+match[1],+match[4],+match[5],+match[6]);
    const offset = years => Date.UTC(now.getUTCFullYear()+years,now.getUTCMonth(),now.getUTCDate(),
      now.getUTCHours(),now.getUTCMinutes(),now.getUTCSeconds());
    let year = Math.floor(now.getUTCFullYear()/100)*100 + Number(match[3]);
    let time = build(year);
    if (!Number.isFinite(time)) {
      const future = build(year + 100);
      if (Number.isFinite(future)) { year += 100; time = future; }
      else { const past = build(year - 100); if (Number.isFinite(past)) { year -= 100; time = past; } }
    }
    if (Number.isFinite(time)) {
      if (time > offset(50)) {
        const past = build(year - 100);
        if (Number.isFinite(past)) time = past;
      } else if (time < offset(-50)) {
        const future = build(year + 100);
        if (Number.isFinite(future)) time = future;
      }
    }
    return Number.isFinite(time) ? dateDelay(time, nowMs) : NaN;
  }
  match = text.match(asctimeDate);
  if (match) {
    const time = utcTimestamp(+match[6],monthIndex(match[1]),+match[2],+match[3],+match[4],+match[5]);
    return Number.isFinite(time) ? dateDelay(time) : NaN;
  }
  return NaN;
}

// HTTP-dates have one-second resolution. Round a positive remainder up to a
// whole second so a 3s date at .500 does not become a 2.5s short poll.
function dateDelay(time, now = Date.now()) {
  const remaining = time - now;
  return remaining > 0 ? Math.ceil(remaining / 1000) * 1000 : remaining;
}

async function fetchCatalog(url, options) {
  const isManifest = new URL(url).pathname === "/catalog/data/manifest.json";
  const delays = isManifest ? manifestRetryDelays : pageRetryDelays;
  // A D1 overload can ask for 11s, then a concurrent recovery probe for
  // another 30s (older Workers) or 2s polls. Short-hint retries and other
  // server hints have separate four-retry caps within the 43s budget.
  let remainingWait = 43000, serverRetries = 0, shortRetries = 0;
  for (let attempt=0; ; attempt++) {
    let response, networkError;
    try { response=await fetch(url,options); }
    catch (error) {
      networkError = error;
      if (attempt>=delays.length || !(error instanceof TypeError || error.name==="TimeoutError")) throw error;
    }
    let retryAfter, requested = NaN, serverWait = false, shortWait = false;
    if (response) {
      if (![408,429,500,502,503,504].includes(response.status)) return response;
      retryAfter=response.headers.get("Retry-After");
      if (retryAfter) {
        requested=retryAfterMilliseconds(retryAfter);
        // Do not retry earlier than a long server-requested cooldown. Caps are
        // 30s for 503, 12s for manifest non-503, 5s for other non-503; jitter adds up to 250ms.
        const maxRetryAfter = response.status === 503 ? 30000 : isManifest ? 12000 : 5000;
        if (requested>maxRetryAfter) return response;
        serverWait=response.status===503 && requested>0;
        shortWait=serverWait && requested<3000;
      }
      if (attempt>=delays.length && (!serverWait ||
          (shortWait ? shortRetries>=maxShortRetries : serverRetries>=maxServerWaitRetries)))
        return response;
    }
    let delay=shortWait ? 0 : attempt<delays.length ? delays[attempt] : 0;
    if (!shortWait && Number.isFinite(requested)) delay=Math.max(delay,requested);
    if (shortWait) {
      delay=Math.max(requested,Math.min(30000,requested*2**shortRetries));
      shortRetries++;
    }
    if (isManifest || response?.status === 503) delay += Math.random()*250;
    if (delay > remainingWait) {
      if (response) return response;
      throw networkError;
    }
    if (serverWait && !shortWait) serverRetries++;
    remainingWait -= delay;
    await response?.body?.cancel().catch(()=>{});
    await new Promise(resolve=>setTimeout(resolve,delay));
  }
}

// Bootstrap only current bundles. Fetch source and app history on demand.
export class ApiCatalog extends Catalog {
  constructor(api) {
    super(api.replace(/\/$/,"") + "/catalog/data/",fetchCatalog,false);
    this.api = api.replace(/\/$/,"");
    this.bundleRows = [];
    this.histories = new Map();
  }
  async bundlePages(source = null, ids = null) {
    let limit = 100;
    const read = async (start, size, partial = false) => {
      // Leave one spare slot for the complete ID batch so D1 can infer the
      // total without COUNT. Split pages must keep their exact boundaries.
      const windowSize = ids && start === 0 && size === ids.length ? size + 1 : size;
      const params = new URLSearchParams({limit:String(windowSize),offset:String(start),
        generation:this.manifest.generation});
      if (source) params.set("source",source);
      if (ids) params.set("ids",ids.join(","));
      const response = await this.fetcher(this.api + "/catalog/bundles?" + params);
      if (response.status === 422 && size > 1) {
        const left = Math.ceil(size / 2);
        if (partial) return read(start,left,true);
        const first = await read(start,left);
        if (first.data.length < left) return first;
        const second = await read(start+left,size-left);
        first.data.push(...second.data);
        return first;
      }
      if (!response.ok) {
        const error = new CatalogError("Catalog changed or unavailable; reload the page",response.status);
        error.generationUnavailable = response.status === 409;
        throw error;
      }
      const page = await response.json();
      if (!Array.isArray(page.data) || page.data.length > size)
        throw new CatalogError("Invalid bundle pagination response",502);
      return {...page,data:page.data.map(normalizeBundle),pageLimit:size};
    };
    if (ids) {
      const page = await read(0,ids.length);
      if (page.total !== page.data.length || page.data.some(row => !ids.includes(row.id)))
        throw new CatalogError("Invalid app history response",502);
      return page.data;
    }
    const first = await read(0,limit,true);
    limit = first.pageLimit;
    const rows = first.data;
    if (Number.isSafeInteger(first.total) && first.total >= rows.length) {
      let next = rows.length;
      if (!next && first.total) throw new CatalogError("Invalid bundle pagination response",502);
      let failed = false;
      const worker = async () => {
        while (!failed && next < first.total) {
          const start = next, size = Math.min(limit,first.total-start);
          next += size;
          try {
            const page = await read(start,size);
            if (page.total !== first.total || page.data.length !== size)
              throw new CatalogError("Invalid bundle pagination response",502);
            // Each worker owns a disjoint range, regardless of completion order.
            for (let i=0; i<size; i++) rows[start+i] = page.data[i];
          } catch (error) { failed = true;throw error; }
        }
      };
      await Promise.all(Array.from({length:Math.min(3,Math.ceil((first.total-next)/limit))},worker));
      return rows;
    }
    if (rows.length < limit) return rows;
    let offset = rows.length;
    // Older API deployments do not expose a total; retain sequential pagination.
    while (true) {
      const params = new URLSearchParams({limit:String(limit),offset:String(offset),
        generation:this.manifest.generation});
      if (source) params.set("source",source);
      const response = await this.fetcher(this.api + "/catalog/bundles?" + params);
      if (response.status === 422 && limit > 1) {
        limit = Math.ceil(limit / 2);
        continue;
      }
      if (!response.ok) {
        const error = new CatalogError("Catalog changed or unavailable; reload the page",response.status);
        error.generationUnavailable = response.status === 409;
        throw error;
      }
      const page = await response.json();
      rows.push(...page.data.map(normalizeBundle));
      if (page.data.length < limit) break;
      offset += page.data.length;
    }
    return rows;
  }
  async file(name) {
    const match = name.match(/^bundles\/([a-f0-9]+)\.json$/);
    if (!match) return super.file(name);
    if (!this.loaded.has(name)) this.loaded.set(name,(async()=>{
      const response=await this.fetcher(this.api+"/bundles/"+match[1]);
      if (!response.ok) {
        const detail=await response.json().catch(()=>({}));
        const error=new CatalogError(detail?.error || "Unable to load bundle; retry",response.status);
        const generation=response.headers.get("X-Catalog-Generation");
        error.generationUnavailable=response.status===409 ||
          Boolean(generation && generation!==this.manifest.generation);
        throw error;
      }
      if (response.headers.get("X-Catalog-Generation") !== this.manifest.generation) {
        const error=new CatalogError("Catalog generation unavailable",409);
        error.generationUnavailable=true;
        throw error;
      }
      return normalizeBundle(await response.json());
    })());
    try { return await this.loaded.get(name); }
    catch (error) { this.loaded.delete(name); throw error; }
  }
  async patchRows(args = {}) {
    if (!args.bundle_id || args.q) return super.patchRows(args);
    let cursor=args.page_cursor ?? 0;
    let {limit}=pagination({limit:args.limit ?? 100});
    const generation=this.manifest.generation;
    const key=JSON.stringify([generation,args.bundle_id,args.package || "",cursor,limit,
      Boolean(args.include_unverified),Boolean(args.compact)]);
    // Keep at most one interrupted full inventory. A manual retry must still
    // fetch the next page against the same generation before returning any rows.
    let rows=[];
    if (args.all && this.interruptedPatches?.key===key) {
      ({rows,cursor,limit}=this.interruptedPatches);
      this.interruptedPatches=null;
    }
    const checkpoint=()=>{
      if (args.all && rows.length) this.interruptedPatches={key,rows,cursor,limit};
    };
    do {
      const params=new URLSearchParams({bundle_id:args.bundle_id,generation,
        page_cursor:String(cursor),limit:String(limit),
        include_unverified:String(Boolean(args.include_unverified))});
      if (args.compact) params.set("compact","true");
      if (args.package) params.set("package",args.package);
      let response,page;
      try {
        response=await this.fetcher(this.api+"/catalog/patches?"+params);
        // Fetch resolves at the headers; the page body can still disconnect.
        if (response.ok) page=await response.json();
      } catch (error) { checkpoint();throw error; }
      if (!response.ok) {
        if ([408,429,500,502,503,504].includes(response.status)) checkpoint();
        const detail=(await response.json().catch(()=>({}))) ?? {};
        const oversized=response.status===422 && (detail.code==="response_too_large" ||
          /^Response too large/.test(detail.error ?? ""));
        if (oversized && limit>1) {
          limit=Math.ceil(limit/2);
          continue;
        }
        const message=response.status===409 ? "Catalog changed; reload the page" :
          oversized ? "Patch metadata response exceeds the API size limit" :
          detail.error || "Unable to load patches; retry";
        const error = new CatalogError(message,response.status);
        error.generationUnavailable = response.status === 409;
        throw error;
      }
      if (!Array.isArray(page.rows) || (page.next_cursor!==null &&
          (!Number.isSafeInteger(page.next_cursor) || page.next_cursor<=Number(cursor) || !page.rows.length)))
        throw new CatalogError("Invalid patch pagination response",502);
      rows.push(...page.rows);cursor=page.next_cursor;
      if (!args.all) return {...page,rows};
    } while(cursor !== null);
    return {rows,next_cursor:null,candidate_pages:1};
  }
  async bundles({sources = []} = {}) {
    if (!this.bootstrap) this.bootstrap = this.bundlePages().then(rows=>{
      const merged = new Map();
      for (const row of rows) merged.set(row.id,row);
      for (const row of this.bundleRows) merged.set(row.id,row);
      this.bundleRows = [...merged.values()];
    }).catch(error=>{this.bootstrap = null;throw error;});
    await this.bootstrap;
    for (const source of new Set(sources)) await this.historyBundles(source);
    return this.bundleRows;
  }
  async legacyAppIndex() {
    try { return await super.legacyAppIndex(); }
    catch (error) {
      // Without the statistics certificate, verify compatibility against the
      // public patch inventory just as we do for pre-certificate snapshots.
      if (error?.transportFailure && this.hasPatchInventory()) return true;
      throw error;
    }
  }
  async appHistoryIndex() {
    // A broad Apps search can span hundreds of ID pages. The snapshot's
    // scalar index includes download links, unlike app-bundles.json.
    const files = this.manifest.files;
    if (!files?.["graphql-bundles.json"] || !files["sources.json"] || !files["patch-statistics.json"]) return null;
    this.appIndexLoad ??= (async () => {
      if (!await this.certifiedIndexes()) return null;
      // Validate the cached scalar table before decoding can turn a missing
      // availability or prerelease value into an apparently usable release.
      const {columns, rows} = await this.file("graphql-bundles.json");
      if (!Array.isArray(columns) || !Array.isArray(rows) || !columns.every(key => typeof key === "string") ||
          new Set(columns).size !== columns.length || rows.some(row => !Array.isArray(row) || row.length !== columns.length))
        throw new CatalogError("Invalid bundle index", 503);
      const required = ["id", "source_id", "availability", "bundle_type", "version", "is_prerelease", "download_url", "metadata_status"];
      if (!required.every(key => columns.includes(key))) return null;
      const bundles = await super.bundles({graphql:true});
      return new Map(bundles.map(bundle => [bundle.id, bundle]));
    })().catch(error => {
      this.appIndexLoad = null;
      if (error?.transportFailure) return null;
      throw error;
    });
    return this.appIndexLoad;
  }
  async appHistory(ids, current = () => true) {
    const rows = [];
    // D1 membership filters accept at most 80 values. Stop between batches
    // if the reader changes filters instead of fetching the rest of the archive.
    for (let i=0; i<ids.length; i+=80) {
      if (!current()) return [];
      rows.push(...await this.bundlePages(null,ids.slice(i,i+80)));
    }
    return rows;
  }
  async comparisonCounts(ids) {
    // D1 history can include releases absent from the static snapshot.
    const counts = new Map();
    for (const row of this.bundleRows) {
      if (ids.has(row.id)) counts.set(row.id, row.comparison_patch_count ?? row.patch_count);
    }
    return counts;
  }
  async historyBundles(source) {
    if (!this.histories.has(source)) this.histories.set(source,(async()=>{
      const rows = await this.bundlePages(source);
      const merged = new Map(this.bundleRows.map(row=>[row.id,row]));
      for (const row of rows) merged.set(row.id,row);
      this.bundleRows = [...merged.values()];
      return rows;
    })().catch(error=>{this.histories.delete(source);throw error;}));
    return this.histories.get(source);
  }
}
