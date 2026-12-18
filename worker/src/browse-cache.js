// Isolate-local only. Store plain data, never a pending promise, binding,
// Request, Response, or stream owned by another request's I/O context.
const databases = new WeakMap();
const MAX_KEYS = 32, MAX_BODY = 128 * 1024, MAX_AGE = 120000;

export function browseState(db) {
  let state = databases.get(db);
  if (!state) {
    state = {entries:new Map(), flights:new Map(), epoch:0, observed:0, fenced:0,
      archives:new WeakMap(), nextArchive:0};
    databases.set(db,state);
  }
  return state;
}

// Keep the limits and generation observations per DB, without retaining bindings.
export function archiveId(state,archive) {
  if (!state.archives.has(archive)) state.archives.set(archive,state.nextArchive++);
  return state.archives.get(archive);
}

function invalidate(state) {
  state.entries.clear();
  state.ready = null;
  state.epoch++;
  state.generation = state.seq = undefined;
}

// A primary read with no usable pointer is an observation, even on a cold
// cache. An overlapping read may still return the withdrawn generation.
export function withdrawActive(state) {
  invalidate(state);
  state.fenced = ++state.observed;
}

// Neither issue order nor sequence numbers establish publication order:
// overlapping reads can finish in either order, and rollback is valid.
export async function readActive(state, load) {
  const before = state.observed;
  const active = await load();
  // Count every successful observation, even an unchanged pointer. Another
  // read could have retried while this one's result was in transit.
  const overlap = before !== state.observed;
  state.observed++;
  if (state.generation !== active.generation || state.seq !== active.seq) {
    invalidate(state);
    // Keep the comparison pointer even on conflict. Matching completions
    // must not renew the fence, but only a read begun after it gets an epoch.
    state.generation = active.generation;
    state.seq = active.seq;
    if (overlap) state.fenced = state.observed;
  }
  if (before < state.fenced) return {active};
  return {active,epoch:state.epoch};
}

function canWait(state,flight) {
  // The first ready pointer establishes a baseline, not a change. A cold
  // leader can still confirm it. Keep its original epoch until then so a
  // failed primary cannot share an error across that observation.
  return flight.epoch === state.epoch ||
    (flight.epoch === 0 && state.epoch === 1 && !state.fenced);
}

export function beginBrowse(state,key) {
  const now = Date.now();
  for (const [id,flight] of state.flights) {
    if (!canWait(state,flight) || now < flight.start || now-flight.start >= 2000) state.flights.delete(id);
  }
  const pending = state.flights.get(key);
  if (pending) return {pending};
  if (state.flights.size >= MAX_KEYS) return {};
  const flight = {start:now,epoch:state.epoch};
  state.flights.set(key,flight);
  return {flight};
}

export function endBrowse(state,key,flight) {
  flight.done = true;
  if (state.flights.get(key) === flight) state.flights.delete(key);
}

export function remember(state,key,flight,epoch,body,headers) {
  if (!flight || epoch !== state.epoch || state.flights.get(key) !== flight ||
      body.length > MAX_BODY || headers["X-Catalog-Generation"] !== state.generation) return;
  state.entries.delete(key);
  if (state.entries.size >= MAX_KEYS) state.entries.delete(state.entries.keys().next().value);
  flight.token = Symbol();
  state.entries.set(key,{body,headers,start:flight.start,token:flight.token});
}

function replay(state,key,head,stale,token) {
  const entry = state.entries.get(key);
  if (!entry || entry.token !== token) return;
  const age = Date.now() - entry.start;
  if (age < 0 || age >= MAX_AGE) return;
  const headers = new Headers(entry.headers);
  if (stale) {
    headers.set("Cache-Control","no-store");
    headers.set("X-Catalog-Stale","1");
  }
  return new Response(head ? null : entry.body,{headers});
}

export function staleBrowse(state,key,flight,epoch,head) {
  if (epoch !== state.epoch || state.flights.get(key) !== flight) return;
  const token = state.entries.get(key)?.token;
  const response = replay(state,key,head,true,token);
  if (response) {
    flight.token = token;
    flight.stale = true;
  }
  return response;
}

export async function followBrowse(state,key,pending,head) {
  // Each follower owns its timers. A cancelled leader cannot strand it,
  // even if the clock stops advancing. On timeout read independently.
  for (const delay of [8,16,32,64,128,250]) {
    if (pending.done || !canWait(state,pending)) break;
    await new Promise(resolve=>setTimeout(resolve,delay));
  }
  if (pending.done && pending.token)
    return replay(state,key,head,pending.stale,pending.token);
}
