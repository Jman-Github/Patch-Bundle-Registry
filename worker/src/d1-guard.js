// Share only breaker state, never sessions, statements or pending I/O across requests.
const breakers = new WeakMap();
const failures = new WeakMap();
const RETRY_WINDOW_MS = 250;
const PROBE_LEASE_MS = 30000;
// A probe usually finishes well before its 30s cancellation lease. Keep the
// lease closed to new D1 reads, but let browsers poll briefly instead of sleeping 30s.
export const PROBE_RETRY_AFTER_SECONDS = 2;
const regions = new Set(["WNAM","ENAM","WEUR","EEUR","APAC","OC","SAM","AFR","ME"]);

export function d1Failure(error) {
  return failures.get(error) ?? null;
}

function unavailable(code, seconds, probing = false) {
  const error = new Error(code);
  const failure = {code,retryAfter:Math.max(1,Math.ceil(seconds))};
  if (probing) failure.probing = true;
  failures.set(error,Object.freeze(failure));
  return error;
}

export function isD1Open(db) {
  const state = breakers.get(db);
  return Boolean(state && state.until > Date.now());
}

export function currentD1Advice(db) {
  const state = breakers.get(db);
  const now = Date.now();
  if (!state || state.until <= now) return null;
  const retryAfter = state.probing ? PROBE_RETRY_AFTER_SECONDS : Math.max(1,Math.ceil((state.until-now)/1000));
  return {code:state.code, retryAfter};
}

function storageTimeout(message) {
  if (typeof message !== "string") return false;
  const detail = message.replace(/^(?:D1_ERROR: )?(?:D1 DB is overloaded[.:] )?(?:D1 (?:DB )?)?/i,"");
  return /^(?:(?:A )?request to )?storage\b[^.\n]{0,96}\b(?:timed out|timeout)\b/i.test(detail);
}

// D1 bindings can wrap a structured provider error in a D1_ERROR. Do not
// search arbitrary messages for numbers, SQL fragments or generic keywords.
function classify(error) {
  let code, attempts = 0, retryAfter = 0, timedOut = false;
  for (let e = error, depth = 0; e && depth < 5; e = e.cause, depth++) {
    const n = e.meta?.total_attempts ?? e.total_attempts;
    if (Number.isSafeInteger(n)) attempts = Math.max(attempts,n);
    if (Number.isFinite(e.retryAfter)) retryAfter = Math.max(retryAfter,Math.min(60,e.retryAfter));
    const id = e.code ?? e.error?.code;
    const status = e.status ?? e.statusCode;
    const message = typeof e.message === "string" ? e.message : typeof e.error === "string" ? e.error : "";
    timedOut ||= storageTimeout(message) || storageTimeout(e.error?.message) ||
      (Array.isArray(e.errors) && e.errors.some(item=>storageTimeout(item?.message)));
    if (id === 7429 || id === "7429" || id === "D1_OVERLOADED" || status === 429 ||
        (Array.isArray(e.errors) && e.errors.some(item=>item?.code===7429 || item?.code==="7429")) ||
        /^(?:D1_ERROR: )?D1 DB is overloaded(?:[.: ]|$)/i.test(message)) code = "D1_OVERLOADED";
    else if (code !== "D1_OVERLOADED" && (status === 408 || status === 504 ||
        ["ETIMEDOUT","D1_TIMEOUT","D1_QUERY_TIMEOUT"].includes(id) ||
        /^(?:D1_ERROR: )?(?:D1 DB|D1 query|D1 request) (?:timed out|timeout)\b/i.test(message)))
      code = "D1_TIMEOUT";
    else if ([502,503].includes(status) || ["ECONNRESET","D1_UNAVAILABLE"].includes(id) ||
        /^(?:D1_ERROR: )?(?:Network connection lost|The D1 database is temporarily unavailable|D1 DB is unavailable)\b/i.test(message))
      code ??= "D1_UNAVAILABLE";
  }
  // 7429 still opens the breaker immediately, even when the provider names a storage timeout.
  const overloaded = code === "D1_OVERLOADED";
  if (timedOut) code = "D1_TIMEOUT";
  return code && {code,attempts,retryAfter,overloaded};
}

function report(start, retries, meta, outcome, sql) {
  const latencyMs = Math.max(0,Date.now()-start);
  const providerRetries = Number.isSafeInteger(meta?.total_attempts) && meta.total_attempts > 0 ?
    meta.total_attempts - 1 : null;
  if (outcome === "ok" && !retries && !providerRetries && latencyMs < 250 && Math.random() >= 0.01) return;
  const event = {d1_read:outcome,latencyMs,retries,providerRetries,
    primary:typeof meta?.served_by_primary === "boolean" ? meta.served_by_primary : null,
    region:regions.has(meta?.served_by_region) ? meta.served_by_region : null};
  // Classify only sampled single-statement results. Never emit SQL or bindings.
  if (sql && Number.isSafeInteger(meta?.rows_read) && meta.rows_read >= 0) {
    event.rowsRead = meta.rows_read;
    if (sql.startsWith("WITH links AS (")) event.plan = "apps";
    else if (sql.startsWith("SELECT r.record_key,r.data") && sql.includes("r.record_key>? ORDER BY r.record_key"))
      event.plan = sql.includes(" AS public_count") ? "counted_scan" : "scan";
  }
  if (outcome === "ok") console.info(event);
  else console.warn(event);
}

// retry is a reservation against the caller's read budget. D1 may already
// have retried a read, so require positive evidence of a single attempt.
export async function guardD1Read(db, read, {retry, mode = "first", sql} = {}) {
  const start = Date.now();
  let state = breakers.get(db);
  if (!state) {
    state = {until:0,failures:0};
    breakers.set(db,state);
  }
  if (isD1Open(db)) throw unavailable(state.code,(state.until-start)/1000,state.probing);
  const probe = state.until > 0;
  if (probe) {
    // A cancelled request may never settle. Give each probe its own expiring lease.
    state = {code:state.code,until:start+PROBE_LEASE_MS,failures:0,probing:true};
    breakers.set(db,state);
  }
  let retries = 0;
  for (;;) {
    let result;
    try {
      result = await read();
      const failed = mode === "batch" ? result.find(entry => entry?.success === false) :
        mode === "all" && result?.success === false ? result : null;
      if (failed) throw new Error("D1 read failed", {cause:failed});
    } catch (error) {
      const failure = classify(error);
      if (!failure) {
        if (probe && breakers.get(db) === state) breakers.delete(db);
        throw error;
      }
      const {code,attempts,retryAfter,overloaded} = failure;
      if (!probe && !retries && retry && code === "D1_UNAVAILABLE" && attempts === 1 &&
          !retryAfter && Date.now()-start < RETRY_WINDOW_MS-75 && breakers.get(db) === state && retry()) {
        await new Promise(resolve=>setTimeout(resolve,25+Math.floor(Math.random()*50)));
        if (breakers.get(db) === state && Date.now()-start < RETRY_WINDOW_MS) {
          retries++;
          continue;
        }
      }
      const seconds = Math.max(retryAfter,overloaded ? 11 : 2);
      const current = breakers.get(db);
      const now = Date.now();
      if (current && current !== state && current.origin !== state && current.until > now) {
        // This read or probe was superseded by a newer breaker. Report the
        // active probe/cooldown advice instead of its own stale delay.
        report(start,retries,{total_attempts:attempts}, current.code);
        throw unavailable(current.code, Math.max(1, Math.ceil((current.until - now) / 1000)),
          Boolean(current.probing));
      }
      const until = now + seconds * 1000;
      if (current === state && (probe || ++state.failures >= 3 || overloaded || retryAfter)) {
        // Retire the state for retries, but let sibling reads extend this cooldown.
        breakers.set(db,{code,until,failures:0,origin:state});
      } else if (current?.origin === state) {
        if (until > current.until) {
          current.code = code;
          current.until = until;
        }
        if (current.until > now) {
          report(start,retries,{total_attempts:attempts}, current.code);
          throw unavailable(current.code, Math.max(1, Math.ceil((current.until - now) / 1000)),
            Boolean(current.probing));
        }
      }
      report(start,retries,{total_attempts:attempts}, code);
      throw unavailable(code,seconds);
    }
    if (probe && breakers.get(db) === state) breakers.delete(db);
    else state.failures = 0;
    // first() returns user rows, not a D1Result. Never inspect row fields for metadata.
    const meta = mode === "batch" ? result[0]?.meta : mode === "all" ? result?.meta : null;
    report(start,retries,meta,"ok",mode === "all" ? sql : undefined);
    return result;
  }
}
