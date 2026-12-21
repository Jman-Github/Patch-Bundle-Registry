import assert from "node:assert/strict";
import test from "node:test";
import {beginBrowse,browseState,endBrowse,readActive,remember,staleBrowse} from "../src/browse-cache.js";
import {D1Catalog} from "../src/d1-catalog.js";
import {Lexer} from "graphql";
import worker from "../src/index.js";
import {d1Fixture} from "./d1-fixture.js";

function setup(t) {
  const f = d1Fixture(), original = globalThis.caches;
  t.after(() => {globalThis.caches = original; f.sqlite.close();});
  // Force edge misses. The isolate must never rely on another request's streams.
  globalThis.caches = {default:{async match() {}, async put() {}}};
  const {DB} = f.env, prepare = DB.prepare;
  let probes = 0, failure;
  DB.prepare = sql => {
    const statement = prepare(sql);
    if (sql.includes("catalog_state")) {
      const first = statement.first;
      statement.first = async () => {
        probes++;
        if (failure) throw failure;
        return first();
      };
    }
    return statement;
  };
  const fetch = (path = "/bundles", headers, method = "GET", body) => worker.fetch(
    new Request("https://api.test" + path,{headers,method,body}), f.env, {waitUntil(){}});
  const post = query => fetch("/graphql",{"Content-Type":"application/json"},"POST",JSON.stringify({query}));
  const offline = () => {failure = Object.assign(new Error("D1_ERROR: overloaded"),{code:7429});};
  return {...f,fetch,post,offline,probes:()=>probes,fail:error=>{failure=error;}};
}

async function finishBurst(t, requests) {
  // The leader publishes before followers wake for their first poll.
  await Promise.race(requests);
  t.mock.timers.tick(8);
  return Promise.all(requests);
}

function publish(f) {
  const next = "e".repeat(24), doc = JSON.parse(f.objects.get("generations/test.json"));
  doc.manifest.generation = next;
  f.objects.set("generations/next.json",JSON.stringify(doc));
  f.sqlite.prepare("INSERT INTO catalog_generations VALUES(2,?,'generations/next.json','ready','now')").run(next);
  f.sqlite.exec("UPDATE catalog_state SET active_seq=2");
  return next;
}

test("an earlier request that retries first fences a delayed older snapshot", async t => {
  t.mock.timers.enable({apis:["Date"],now:10000});
  const f = setup(t), {DB} = f.env, state = browseState(DB), prepare = DB.prepare;
  const writes = [];
  globalThis.caches.default.put = async (_,response) => {writes.push(response.headers.get("X-Catalog-Generation"));};
  const retry = Promise.withResolvers(), captured = Promise.withResolvers(), release = Promise.withResolvers();
  let reads = 0;
  DB.withSession = () => ({getBookmark:()=>"marker",prepare(sql) {
    const statement = prepare(sql), first = statement.first;
    if (sql.includes("catalog_state")) statement.first = async () => {
      if (++reads === 1) {
        await retry.promise;
        throw Object.assign(Error("unavailable"),{code:"D1_UNAVAILABLE",total_attempts:1});
      }
      const row = await first();
      if (reads === 2) {
        captured.resolve();
        await release.promise;
      }
      return row;
    };
    return statement;
  }});
  const earlier = f.fetch("/sources"), later = f.fetch();
  await captured.promise;
  const next = publish(f);
  retry.resolve();
  try {
    assert.equal((await earlier).headers.get("X-Catalog-Generation"),next);
    assert.equal(reads,3);
  } finally {release.resolve();}
  assert.equal((await later).headers.get("X-Catalog-Generation"),f.old.manifest.generation);
  assert.deepEqual(writes,[next]);
  assert.equal(state.ready,null);
  assert.equal(state.entries.size,0);
  f.offline();
  assert.equal((await f.fetch()).status,503);
  f.fail(null);
  t.mock.timers.tick(11001);
  assert.equal((await f.fetch()).headers.get("X-Catalog-Generation"),next);
  assert.equal(state.ready.active.generation,next);
  assert.equal(state.entries.size,1);
});

function otherArchive(f,path="/bundles") {
  return worker.fetch(new Request("https://api.test"+path),{...f.env,ARCHIVE:{async get(){return null;}}},{waitUntil(){}});
}

test("different archives on one DB cannot join a browse flight", async t => {
  const f = setup(t);
  const [first,second] = await Promise.all([f.fetch(),otherArchive(f)]);
  assert.equal(first.status,200);
  assert.equal(second.status,503);
  assert.equal(f.probes(),2);
});

test("different archives on one DB cannot replay stale responses", async t => {
  const f = setup(t);
  assert.equal((await f.fetch()).status,200);
  f.offline();
  assert.equal((await otherArchive(f)).status,503);
  assert.equal((await f.fetch()).headers.get("X-Catalog-Stale"),"1");
});

test("archive variants share DB cache bounds and invalidation", async t => {
  const f = setup(t), state = browseState(f.env.DB);
  const request = () => worker.fetch(new Request("https://api.test/bundles"),
    {...f.env,ARCHIVE:{...f.env.ARCHIVE}},{waitUntil(){}});
  const burst = Array.from({length:34},request);
  assert.equal(state.flights.size,32);
  assert.ok((await Promise.all(burst)).every(response=>response.status===200));
  assert.equal(state.entries.size,32);
  assert.equal(state.flights.size,0);
  const next = publish(f);
  assert.equal((await f.fetch("/health")).headers.get("X-Catalog-Generation"),next);
  assert.equal(state.entries.size,0);
});

test("archive isolation includes edge hits with a shared ready bookmark", async t => {
  const f = setup(t), stored = new Map(), {DB} = f.env;
  DB.withSession = () => ({prepare:DB.prepare,getBookmark:()=>"marker"});
  globalThis.caches.default = {async match(key){return stored.get(key.url)?.clone();},
    async put(key,response){stored.set(key.url,response);}};
  for (const path of ["/bundles","/catalog/data/snapshots/"+f.old.manifest.generation+"/sources.json"]) {
    assert.equal((await f.fetch(path)).status,200);
    const before = f.probes();
    assert.equal((await f.fetch(path)).status,200);
    assert.equal(f.probes(),before);
    assert.equal((await otherArchive(f,path)).status,503);
  }
});

for (const method of ["GET","HEAD"]) {
  test(`a missed ready hint rechecks the published edge response for ${method}`, async t => {
    t.mock.timers.enable({apis:["Date"],now:10000});
    const f = setup(t), {DB,ARCHIVE} = f.env, matches = [];
    DB.withSession = () => ({prepare:DB.prepare,getBookmark:()=>"marker"});
    assert.equal((await f.fetch()).status,200);
    const next = publish(f);
    let reads = 0;
    ARCHIVE.get = async () => {reads++; return null;};
    globalThis.caches.default.match = async key => {
      const generation = new URL(key.url).searchParams.get("__catalog_generation");
      matches.push(generation);
      if (generation === next) return new Response("published",{headers:{"X-Catalog-Generation":next,ETag:'"new"'}});
    };
    const response = await f.fetch("/bundles",{},method);
    assert.equal(response.status,200);
    assert.equal(await response.text(),method === "HEAD" ? "" : "published");
    assert.equal(response.headers.get("X-Catalog-Generation"),next);
    assert.deepEqual(matches,[f.old.manifest.generation,next]);
    assert.equal(f.probes(),2);
    assert.equal(reads,0);
    f.offline();
    t.mock.timers.tick(1999);
    const repeat = await f.fetch("/bundles",{},method);
    assert.equal(repeat.status,200);
    assert.equal(await repeat.text(),method === "HEAD" ? "" : "published");
    assert.equal(repeat.headers.get("X-Catalog-Generation"),next);
    assert.equal(f.probes(),2);
    f.fail(null);
    assert.equal((await f.fetch("/bundles",{"If-None-Match":'"new"'})).status,304);
    assert.equal(f.probes(),3);
    f.offline();
    t.mock.timers.tick(1);
    assert.equal((await f.fetch("/bundles",{},method)).status,503);
    assert.equal(f.probes(),4);
  });
}

for (const [path,delay] of [["/bundles?sort=bogus",2000],["/api/v1/bundles?sort=bogus",1999]]) {
  test(`REST rejection at ${path} cannot renew a shared browse hint`, async t => {
    t.mock.timers.enable({apis:["Date"],now:10000});
    const f = setup(t), {DB} = f.env, stored = new Map();
    DB.withSession = () => ({prepare:DB.prepare,getBookmark:()=>"marker"});
    globalThis.caches.default = {async match(key){return stored.get(key.url)?.clone();},
      async put(key,response){stored.set(key.url,response);}};
    const generation = response => response.headers.get("X-Catalog-Generation");
    assert.equal(generation(await f.fetch()),f.old.manifest.generation);
    assert.equal(generation(await f.fetch()),f.old.manifest.generation);
    assert.equal(f.probes(),1);
    t.mock.timers.tick(delay);
    const rejected = await f.fetch(path);
    assert.equal(rejected.status,400);
    assert.equal(rejected.headers.get("Cache-Control"),"no-store");
    assert.match((await rejected.json()).error,/sort/i);
    assert.equal(stored.size,1);
    assert.equal(f.probes(),2);
    const next = publish(f);
    t.mock.timers.tick(2000-delay);
    assert.equal(generation(await f.fetch()),next);
    assert.equal(f.probes(),3);
    t.mock.timers.tick(2000);
    assert.equal(generation(await f.fetch()),next);
    assert.equal(generation(await f.fetch()),next);
    assert.equal(f.probes(),4);
  });
}

for (const scenario of ["an old hint miss","a cold isolate without bookmarks","a cold isolate with bookmarks"]) {
  test(`a prewarmed edge burst shares one primary read after ${scenario}`, async t => {
    t.mock.timers.enable({apis:["Date","setTimeout"],now:10000});
    const f = setup(t), {DB,ARCHIVE} = f.env;
    if (scenario !== "a cold isolate without bookmarks")
      DB.withSession = () => ({prepare:DB.prepare,getBookmark:()=>"marker"});
    if (scenario === "an old hint miss") assert.equal((await f.fetch()).status,200);
    const next = publish(f), before = f.probes(), matches = [];
    let reads = 0;
    ARCHIVE.get = async () => {reads++; return null;};
    globalThis.caches.default.match = async key => {
      const generation = new URL(key.url).searchParams.get("__catalog_generation");
      matches.push(generation);
      if (generation === next) return new Response("published",{headers:{"X-Catalog-Generation":next}});
    };
    const methods = ["HEAD","GET","HEAD","GET"];
    const responses = await finishBurst(t,methods.map(method=>f.fetch("/bundles",{},method)));
    for (const [i,response] of responses.entries()) {
      assert.equal(response.status,200);
      assert.equal(response.headers.get("X-Catalog-Generation"),next);
      assert.equal(await response.text(),methods[i] === "HEAD" ? "" : "published");
    }
    assert.equal(reads,0);
    assert.equal(matches.filter(generation=>generation === next).length,methods.length);
    assert.equal(f.probes()-before,1);
    if (scenario === "a cold isolate without bookmarks") {
      f.offline();
      assert.equal((await f.fetch()).status,503);
      assert.equal(f.probes()-before,2);
    }
  });
}

for (const reason of ["expiry","withdrawal","eviction"]) {
  test(`a follower rechecks the primary after edge hint ${reason}`, async t => {
    t.mock.timers.enable({apis:["Date","setTimeout"],now:10000});
    const f = setup(t), generation = f.old.manifest.generation;
    let hits = 0;
    globalThis.caches.default.match = async () => {
      if (++hits > 1 && reason === "eviction") return;
      return new Response("edge",{headers:{"X-Catalog-Generation":generation}});
    };
    const leader = f.fetch(), follower = f.fetch();
    assert.equal(await (await leader).text(),"edge");
    if (reason === "expiry") t.mock.timers.setTime(Date.now()+2000);
    if (reason === "withdrawal") {
      f.sqlite.exec("UPDATE catalog_state SET active_seq=NULL");
      assert.equal((await f.fetch("/health")).status,503);
    }
    t.mock.timers.tick(8);
    const response = await follower;
    assert.equal(response.status,reason === "withdrawal" ? 503 : 200);
    assert.equal(f.probes(),reason === "withdrawal" ? 3 : 2);
    if (reason === "eviction") assert.notEqual(await response.text(),"edge");
  });
}

for (const reason of ["wrong generation","withdrawal","cache error"]) {
  test(`a fresh edge lookup falls back to the bookmarked read after ${reason}`, async t => {
    t.mock.timers.enable({apis:["Date"],now:10000});
    const f = setup(t), {DB} = f.env, matches = [];
    DB.withSession = () => ({prepare:DB.prepare,getBookmark:()=>"marker"});
    assert.equal((await f.fetch()).status,200);
    const next = publish(f);
    globalThis.caches.default.match = async key => {
      const generation = new URL(key.url).searchParams.get("__catalog_generation");
      matches.push(generation);
      if (generation !== next) return;
      if (reason === "cache error") throw Error("cache unavailable");
      if (reason === "withdrawal") {
        f.sqlite.exec("UPDATE catalog_state SET active_seq=NULL");
        await f.fetch("/health");
      }
      return new Response("invalid",{headers:{"X-Catalog-Generation":reason === "withdrawal" ? next : f.old.manifest.generation}});
    };
    const response = await f.fetch();
    assert.equal(response.status,200);
    assert.equal(response.headers.get("X-Catalog-Generation"),next);
    assert.notEqual(await response.text(),"invalid");
    assert.deepEqual(matches,[f.old.manifest.generation,next]);
    assert.equal(browseState(DB).entries.size,reason === "withdrawal" ? 0 : 1);
  });
}

test("an unverified hint cannot label an error after generation withdrawal", async t => {
  t.mock.timers.enable({apis:["Date"],now:10000});
  const f = setup(t), {DB} = f.env;
  DB.withSession = () => ({prepare:DB.prepare,getBookmark:()=>"marker"});
  assert.equal((await f.fetch("/bundles")).status,200);
  assert.ok(browseState(DB).ready);
  f.sqlite.exec("UPDATE catalog_state SET active_seq=NULL");
  const response = await f.fetch("/sources");
  assert.equal(response.status,503);
  assert.equal(response.headers.has("X-Catalog-Generation"),false);
});

function holdPrimary(f) {
  const {DB} = f.env;
  const prepare = DB.prepare, pauses = [];
  DB.withSession = () => ({getBookmark:()=>"marker",prepare(sql) {
    const statement = prepare(sql);
    if (sql.includes("catalog_state") && pauses.length) {
      const pause = pauses.shift(), first = statement.first;
      statement.first = async () => {
        const row = await first();
        pause.entered.resolve();
        await pause.release.promise;
        return row;
      };
    }
    return statement;
  }});
  async function hold(path) {
    const pause = {entered:Promise.withResolvers(),release:Promise.withResolvers()};
    pauses.push(pause);
    const result = f.fetch(path);
    await pause.entered.promise;
    return error => {
      if (error) pause.release.reject(error);
      else pause.release.resolve();
      return result;
    };
  }
  return hold;
}

for (const arrival of ["waiting","new"]) {
  test(`cold ${arrival} followers stay together when health observes the same generation first`, async t => {
    t.mock.timers.enable({apis:["Date","setTimeout"],now:10000});
    const f = setup(t), finish = await holdPrimary(f)("/bundles");
    const burst = () => Array.from({length:8},()=>f.fetch());
    const waiting = arrival === "waiting" && burst();
    assert.equal((await f.fetch("/health")).status,200);
    const followers = waiting || burst();
    // Let the first follower poll run while the primary is still blocked.
    t.mock.timers.tick(8);
    await new Promise(resolve=>setImmediate(resolve));
    const beforeRelease = f.probes();
    const leader = await finish();
    t.mock.timers.tick(16);
    const responses = await Promise.all([leader,...followers]);
    assert.equal(beforeRelease,2);
    assert.equal(f.probes(),2);
    assert.ok(responses.every(r=>r.status===200));
    const bodies = await Promise.all(responses.map(r=>r.text()));
    assert.ok(bodies.every(body=>body && body===bodies[0]));
  });
}

for (const scenario of ["conflict","withdrawal","primary failure"]) {
  test(`cold followers recheck after ${scenario}`, async t => {
    t.mock.timers.enable({apis:["Date","setTimeout"],now:10000});
    const f = setup(t), finish = await holdPrimary(f)("/bundles");
    const waiting = f.fetch();
    if (scenario === "withdrawal") f.sqlite.exec("UPDATE catalog_state SET active_seq=NULL");
    const expected = scenario === "conflict" ? publish(f) : f.old.manifest.generation;
    assert.equal((await f.fetch("/health")).status,scenario === "withdrawal" ? 503 : 200);
    if (scenario === "withdrawal") f.sqlite.exec("UPDATE catalog_state SET active_seq=1");
    const later = f.fetch();
    const failure = scenario === "primary failure" && Object.assign(Error("unavailable"),{code:"D1_UNAVAILABLE"});
    const leader = await finish(failure);
    assert.equal(leader.status,failure ? 503 : 200);
    t.mock.timers.tick(8);
    for (const response of await Promise.all([waiting,later])) {
      assert.equal(response.status,200);
      assert.equal(response.headers.get("X-Catalog-Generation"),expected);
    }
    assert.equal(f.probes(),4);
  });
}

for (const kind of ["warm edge","stale fallback","invalid sequence"]) {
  test(`withdrawal retires ${kind} data`, async t => {
    t.mock.timers.enable({apis:["Date"],now:10000});
    const f = setup(t), {DB} = f.env, stored = new Map();
    DB.withSession = () => ({prepare:DB.prepare,getBookmark:()=>"marker"});
    if (kind === "warm edge") globalThis.caches.default = {
      async match(key){return stored.get(key.url)?.clone();},
      async put(key,response){stored.set(key.url,response);}
    };
    assert.equal((await f.fetch()).status,200);
    assert.equal((await f.fetch()).status,200);
    assert.equal(f.probes(),kind === "warm edge" ? 1 : 2);
    f.sqlite.exec("UPDATE catalog_state SET active_seq=NULL");
    if (kind === "invalid sequence") f.sqlite.exec(`
      UPDATE catalog_generations SET seq=0 WHERE seq=1;
      UPDATE catalog_state SET active_seq=0`);
    assert.equal((await f.fetch("/health")).status,503);
    if (kind !== "warm edge") f.offline();
    assert.equal((await f.fetch()).status,503);
    assert.equal(browseState(DB).ready,null);
    assert.equal(browseState(DB).entries.size,0);
  });
}

for (const first of ["ready","withdrawn"]) {
  test(`overlapping withdrawal fences cache fills when ${first} returns first`, async t => {
    const f = setup(t), hold = holdPrimary(f), state = browseState(f.env.DB);
    const finishReady = await hold("/bundles");
    f.sqlite.exec("UPDATE catalog_state SET active_seq=NULL");
    const finishWithdrawal = await hold("/health");
    if (first === "ready") {
      assert.equal((await finishReady()).status,200);
      assert.ok(state.ready && state.entries.size);
      assert.equal((await finishWithdrawal()).status,503);
    } else {
      assert.equal((await finishWithdrawal()).status,503);
      assert.equal((await finishReady()).status,200);
    }
    assert.equal(state.ready,null);
    assert.equal(state.entries.size,0);
    const next = publish(f);
    assert.equal((await f.fetch()).headers.get("X-Catalog-Generation"),next);
    assert.equal(state.ready.active.generation,next);
    assert.equal(state.entries.size,1);
  });
}

for (const first of ["old","new","withdrawal"]) {
  test(`stable overlapping reads restore both caches after ${first} returns first`, async t => {
    const f = setup(t), hold = holdPrimary(f), state = browseState(f.env.DB);
    const old = await hold("/bundles"), next = publish(f), fresh = await hold("/sources");
    const delayed = await hold("/apps");
    if (first === "withdrawal") {
      f.sqlite.exec("UPDATE catalog_state SET active_seq=NULL");
      assert.equal((await f.fetch("/health")).status,503);
      f.sqlite.exec("UPDATE catalog_state SET active_seq=2");
    }
    for (const finish of first === "new" ? [fresh,old] : [old,fresh])
      assert.equal((await finish()).status,200);
    assert.equal(state.ready,null);
    assert.equal(state.entries.size,0);

    // Each new read starts before the previous one completes. The delayed
    // result matches the stable pointer but predates the original fence.
    const probe = await hold("/health");
    assert.equal((await delayed()).headers.get("X-Catalog-Generation"),next);
    assert.equal(state.ready,null);
    assert.equal(state.entries.size,0);
    const refill = await hold("/bundles");
    assert.equal((await probe()).status,200);
    const pending = await hold("/health");
    assert.equal((await refill()).headers.get("X-Catalog-Generation"),next);
    assert.equal(state.ready?.active.generation,next);
    assert.equal(state.entries.size,1);
    assert.equal((await pending()).status,200);
    f.offline();
    const stale = await f.fetch();
    assert.equal(stale.headers.get("X-Catalog-Stale"),"1");
    assert.equal(stale.headers.get("X-Catalog-Generation"),next);
  });
}

test("a distinct late sequence fences reads started after the first conflict", async () => {
  const state = browseState({});
  function hold(seq) {
    const pause = Promise.withResolvers(), result = readActive(state,()=>pause.promise);
    return () => {pause.resolve({generation:"same",seq}); return result;};
  }
  const first = hold(1), second = hold(2), third = hold(3);
  await first();
  assert.equal((await second()).epoch,undefined);
  const outstanding = hold(3);
  assert.equal((await third()).epoch,undefined);
  const confirm = hold(3);
  assert.equal((await outstanding()).epoch,undefined);
  assert.equal((await confirm()).epoch,state.epoch);
});

test("conflicting late primary reads retire fallback and hints and fence outstanding reads", async t => {
  const f = setup(t), hold = holdPrimary(f), state = browseState(f.env.DB);
  const next = publish(f), finishB = await hold("/sources");
  f.sqlite.exec("UPDATE catalog_state SET active_seq=1");
  assert.equal((await f.fetch()).status,200);
  assert.ok(state.ready && state.entries.size);
  const finishA = await hold("/apps");
  assert.equal((await finishB()).headers.get("X-Catalog-Generation"),next);
  assert.equal(state.ready,null);
  assert.equal(state.entries.size,0);
  assert.equal((await finishA()).status,200);
  assert.equal(state.ready,null);
  assert.equal(state.entries.size,0);
  f.offline();
  assert.equal((await f.fetch()).status,503);
});

for (const route of ["/refresh-jobs","activeGeneration","initialize"]) {
  test(`${route} observes changes before a subsequent browse outage`, async t => {
    const f = setup(t), {DB} = f.env;
    DB.withSession = () => ({prepare:DB.prepare,getBookmark:()=>"marker"});
    f.env.JOBS_FETCH = async () => Response.json({workflow_runs:[]});
    assert.equal((await f.fetch()).status,200);
    const next = publish(f), catalog = new D1Catalog(f.env);
    if (route === "/refresh-jobs") assert.equal((await f.fetch(route)).status,200);
    else if (route === "initialize") assert.equal((await catalog.initialize()).manifest.generation,next);
    else assert.equal((await catalog.activeGeneration()).generation,next);
    f.offline();
    assert.equal((await f.fetch()).status,503);
    assert.equal(browseState(DB).ready,null);
  });
}

test("CORS preflight permits the Cache-Control browse opt-out", async t => {
  const f = setup(t), Origin = "https://client.test";
  f.env.CORS_ORIGINS = Origin;
  const response = await f.fetch("/bundles",{Origin,"Access-Control-Request-Method":"GET",
    "Access-Control-Request-Headers":"cache-control"},"OPTIONS");
  assert.equal(response.status,204);
  assert.equal(response.headers.get("Access-Control-Allow-Origin"),Origin);
  assert.ok(response.headers.get("Access-Control-Allow-Headers").toLowerCase().split(/,\s*/).includes("cache-control"));
});

test("reordered public browse parameters share a flight without reordering duplicates", async t => {
  t.mock.timers.enable({apis:["Date","setTimeout"],now:10000});
  const f = setup(t);
  // Only the shared flight's leader can wake its follower. The control may finish first.
  const [shared,control] = await Promise.all([
    finishBurst(t,[f.fetch("/apps?offset=0&limit=2&limit=1"),f.fetch("/apps?limit=2&offset=0&limit=1")]),
    f.fetch("/apps?limit=1&limit=2&offset=0"),
  ]);
  const responses = [...shared,control];
  const bodies = await Promise.all(responses.map(response=>response.json()));
  assert.ok(responses.every(response=>response.status===200));
  assert.deepEqual(bodies[0],bodies[1]);
  assert.deepEqual(bodies.map(body=>body.limit),[1,1,2]);
  assert.equal(f.probes(),2);
});

test("reordered browse parameters reuse the public edge response", async t => {
  const f = setup(t), stored = new Map();
  let puts = 0;
  globalThis.caches.default = {async put(key,response){puts++; stored.set(key.url,response);},
    async match(key){return stored.get(key.url)?.clone();}};
  const before = await f.fetch("/bundles?offset=0&limit=1");
  assert.equal(before.status,200);
  const body = await before.text();
  assert.equal(stored.size,1);
  assert.equal(puts,1);
  const after = await f.fetch("/bundles?limit=1&offset=0");
  assert.equal(await after.text(),body);
  assert.equal(stored.size,1);
  assert.equal(puts,1);
  await f.fetch("/bundles?limit=2&offset=0");
  assert.equal(stored.size,2);
  assert.equal(puts,2);
});

test("a cold browse burst does one primary read and gives every caller its own body", async t => {
  t.mock.timers.enable({apis:["Date","setTimeout"],now:10000});
  const f = setup(t);
  const responses = await finishBurst(t,Array.from({length:24},()=>f.fetch()));
  const bodies = await Promise.all(responses.map(response=>response.text()));
  assert.ok(responses.every(response=>response.status===200));
  assert.ok(bodies.every(body=>body && body===bodies[0]));
  assert.equal(f.probes(),1);
  await f.fetch();
  assert.equal(f.probes(),2,"a later miss still checks the ready pointer");
});

test("only transient D1 failures reuse bounded public data, without renewing its age", async t => {
  t.mock.timers.enable({apis:["Date","setTimeout"],now:10000});
  const f = setup(t), headers = {Origin:f.env.CORS_ORIGINS};
  const fresh = await f.fetch("/bundles",headers), body = await fresh.text();
  assert.equal(fresh.status,200);
  f.fail(new Error("unexpected"));
  assert.equal((await f.fetch("/bundles",headers)).status,503);
  f.offline();
  t.mock.timers.tick(61000);
  const burst = await finishBurst(t,Array.from({length:8},()=>f.fetch("/bundles",headers)));
  for (const stale of burst) {
    assert.equal(stale.status,200);
    assert.equal(await stale.text(),body);
    for (const name of ["ETag","Vary","X-Catalog-Generation","Access-Control-Allow-Origin","Content-Type"])
      assert.equal(stale.headers.get(name),fresh.headers.get(name));
    assert.equal(stale.headers.get("Cache-Control"),"no-store");
    assert.equal(stale.headers.get("X-Catalog-Stale"),"1");
  }
  const head = await f.fetch("/bundles",headers,"HEAD");
  assert.equal(head.status,200);
  assert.equal(await head.text(),"");
  for (const extra of [{Origin:"https://elsewhere.test"},{Cookie:"private"},{Authorization:"private"},
    {"If-None-Match":fresh.headers.get("ETag")},{Pragma:"no-cache"},{"Cache-Control":"no-cache"}])
    assert.equal((await f.fetch("/bundles",{...headers,...extra})).status,503);
  t.mock.timers.tick(60000);
  assert.equal((await f.fetch("/bundles",headers)).status,503);
});

test("strict requests never seed fallback and an observed rollback retires all old keys", async t => {
  t.mock.timers.enable({apis:["Date"],now:10000});
  const f = setup(t), next = publish(f);
  for (const path of ["/bundles","/health","/sources?generation="+next,"/sources?page_cursor=0"])
    assert.equal((await f.fetch(path)).status,200);
  f.offline();
  for (const path of ["/health","/sources?generation="+next,"/sources?page_cursor=0"])
    assert.equal((await f.fetch(path)).status,503);
  assert.equal((await f.fetch()).headers.get("X-Catalog-Generation"),next);
  f.fail(null);
  f.sqlite.exec("UPDATE catalog_state SET active_seq=1");
  assert.equal((await f.fetch("/health")).status,503,"the breaker is still open");
  t.mock.timers.tick(11001);
  assert.equal((await f.fetch("/health")).headers.get("X-Catalog-Generation"),f.old.manifest.generation);
  f.offline();
  assert.equal((await f.fetch()).status,503);
});

for (const method of ["GET","POST"]) {
  test(`GraphQL ${method} limit errors cannot renew an expired hint across rotation`, async t => {
    t.mock.timers.enable({apis:["Date"],now:10000});
    const f = setup(t), {DB} = f.env, stored = new Map();
    DB.withSession = () => ({prepare:DB.prepare,getBookmark:()=>"marker"});
    globalThis.caches.default = {async match(key){return stored.get(key.url)?.clone();},
      async put(key,response){stored.set(key.url,response);}};
    const send = (query = "{bundle(limit:1){id}}") => method === "POST" ? f.post(query) :
      f.fetch("/graphql?"+new URLSearchParams({query}));
    const generation = response => response.headers.get("X-Catalog-Generation");
    assert.equal(generation(await send()),f.old.manifest.generation);
    assert.equal(stored.size,1);
    t.mock.timers.tick(2000);
    const rejected = await send("{bundle(limit:101){id}}");
    assert.equal(rejected.status,400);
    assert.match((await rejected.json()).error,/GraphQL list limit/);
    assert.equal(rejected.headers.get("Cache-Control"),"no-store");
    assert.equal(stored.size,1);
    const next = publish(f);
    assert.equal(generation(await send()),next);
    assert.equal(f.probes(),3);
  });

  test(`GraphQL ${method} prewarmed hits share a primary read without extending its TTL`, async t => {
    t.mock.timers.enable({apis:["Date","setTimeout"],now:10000});
    const f = setup(t), {DB} = f.env, generation = f.old.manifest.generation;
    DB.withSession = () => ({prepare:DB.prepare,getBookmark:()=>"marker"});
    globalThis.caches.default.match = async () => new Response("published",{headers:{"X-Catalog-Generation":generation}});
    const query = "{bundle(limit:1){id}}";
    const send = () => method === "POST" ? f.post(query) : f.fetch("/graphql?"+new URLSearchParams({query}));
    for (const response of await finishBurst(t,[send(),send()])) assert.equal(await response.text(),"published");
    assert.equal(f.probes(),1);
    t.mock.timers.tick(1999-8);
    assert.equal(await (await send()).text(),"published");
    assert.equal(f.probes(),1);
    t.mock.timers.tick(1);
    assert.equal(await (await send()).text(),"published");
    assert.equal(f.probes(),2);
  });

  test(`GraphQL ${method} browse reuse follows the selected operation and directives`, async t => {
    t.mock.timers.enable({apis:["Date","setTimeout"],now:10000});
    const f = setup(t), {DB} = f.env, stored = new Map();
    DB.withSession = () => ({prepare:DB.prepare,getBookmark:()=>"marker"});
    globalThis.caches.default = {async match(key){return stored.get(key.url)?.clone();},
      async put(key,response){stored.set(key.url,response);}};
    const query = `query Read($live:Boolean! = false, $skip:Boolean! = true) {
      bundle_by_pk(id:1) { id }
      ...Live @include(if:$live)
      ... on query_root @skip(if:$skip) { version:catalog_generation }
    }
    query Other { ...Live }
    fragment Live on query_root { ...Jobs }
    fragment Jobs on query_root { job:refresh_jobs_by_pk(id:7) { status } }`;
    const send = (operationName = "Read",variables = {}) => method === "POST" ?
      f.fetch("/graphql",{"Content-Type":"application/json"},method,JSON.stringify({query,operationName,variables})) :
      f.fetch("/graphql?"+new URLSearchParams({query,operationName,variables:JSON.stringify(variables)}));
    const expected = {data:{bundle_by_pk:{id:1}}};
    for (const response of await finishBurst(t,[send(),send()])) assert.deepEqual(await response.json(),expected);
    assert.equal(f.probes(),1);
    assert.deepEqual(await (await send()).json(),expected);
    assert.equal(f.probes(),1,"the warm edge hit should not probe D1");
    for (const response of [await send("Other"),await send("Read",{live:true})]) {
      assert.equal(response.headers.get("Cache-Control"),"no-store");
      assert.equal((await response.json()).data.job,null);
    }
    assert.equal((await (await send("Read",{skip:false})).json()).data.version,f.old.manifest.generation);
    assert.equal(f.probes(),4);
    t.mock.timers.tick(2001);
    f.offline();
    const stale = await send();
    assert.equal(stale.headers.get("X-Catalog-Stale"),"1");
    assert.deepEqual(await stale.json(),expected);
    assert.equal((await send("Read",{skip:false})).status,503);
    assert.equal((await send("Read",{live:true})).status,503);
    assert.equal((await send("Other")).status,503);
  });
}

for (const padding of [0,4200]) {
  test(`browse eligibility parses a valid query once with ${padding} spaces`,async t=>{
    const f=setup(t), lexers=new Set(), advance=Lexer.prototype.advance;
    t.mock.method(Lexer.prototype,"advance",function(...args) {
      if (this.source.body.includes("ReadBundles")) lexers.add(this);
      return advance.apply(this,args);
    });
    const query=`query ReadBundles { bundle(limit:1){id} }`+" ".repeat(padding);
    for (const count of [1,2]) {
      const response=await f.post(query);
      assert.equal(response.status,200);
      assert.equal((await response.json()).data.bundle.length,1);
      assert.equal(lexers.size,padding ? count : 1);
    }
  });
}

for (const sync of [false,true])
test(`an unavailable file cache still reads and verifies the static snapshot (sync=${sync})`,async t=>{
  const f=setup(t);
  const cache=globalThis.caches.default;
  let misses=0;
  const fail=()=>{misses++;throw new Error("unavailable");};
  cache.match=sync ? fail : async()=>fail();
  const response=await worker.fetch(new Request("https://api.test/bundles"),f.old.env);
  assert.equal(response.status,200);
  assert.equal((await response.json()).total,2);
  assert.ok(misses>0);
  const fetch=f.old.env.FETCH;
  f.old.env.FETCH=url=>String(url).endsWith("/bundles.json") ? Response.json([]) : fetch(url);
  const corrupt=await worker.fetch(new Request("https://api.test/bundles"),f.old.env);
  assert.equal(corrupt.status,503);
});

test("optional cache failures do not hide a primary failure or discard a verified response",async t=>{
  const f=setup(t), cache=globalThis.caches.default;
  let matches=0, writes=0;
  cache.match=()=>{matches++;throw new Error("cache unavailable");};
  cache.put=()=>{writes++;throw new Error("cache unavailable");};
  const response=await f.fetch();
  assert.equal(response.status,200);
  assert.equal((await response.json()).total,2);
  f.offline();
  const unavailable=await f.fetch("/sources");
  assert.equal(unavailable.status,503);
  assert.equal((await unavailable.json()).code,"D1_OVERLOADED");
  assert.equal(matches,1);
  assert.equal(writes,1);
});

test("D1 REST predicates keep source and bundle matching separate and preserve SQL validation",async t=>{
  const f=setup(t);
  for (const [route,total] of [["/sources?q=GITHUB",1],["/bundles?q=GITHUB",2],["/bundles?q=absent",0]]) {
    const response=await f.fetch(route);
    assert.equal((await response.json()).total,total);
  }
  const bad=await f.fetch("/bundles?channel=invalid&q=absent");
  assert.equal(bad.status,400);
  assert.equal((await bad.json()).error,"Invalid channel");
});

test("invalid GraphQL requests keep their errors without warming browse hints", async t => {
  const f = setup(t), {DB} = f.env;
  DB.withSession = () => ({prepare:DB.prepare,getBookmark:()=>"marker"});
  for (const response of [await f.post("{bundle{"),await f.fetch("/graphql?query=%7Bbundle%7Bid%7D%7D&variables=bad")]) {
    assert.equal(response.status,400);
    assert.ok((await response.json()).error);
  }
  for (const query of ["{bundle{missing}}","query Read($show:Boolean!) { bundle @include(if:$show) { id } }"]){
    const response = await f.post(query);
    assert.equal(response.status,200);
    assert.ok((await response.json()).errors.length);
    assert.equal(response.headers.get("Cache-Control"),"no-store");
  }
  assert.equal(browseState(DB).ready,null);
  assert.equal(browseState(DB).entries.size,0);
});

test("GraphQL flights partition POST bodies and never share strict operations", async t => {
  t.mock.timers.enable({apis:["Date","setTimeout"],now:10000});
  const f = setup(t), a = "{bundle(limit:1){id}}", b = "{source(limit:1){id}}";
  const [firstA,firstB,secondA,secondB] = [a,b,a,b].map(f.post);
  await Promise.all([Promise.race([firstA,secondA]),Promise.race([firstB,secondB])]);
  t.mock.timers.tick(8);
  const responses = await Promise.all([firstA,firstB,secondA,secondB]);
  for (const [index,response] of responses.entries())
    assert.ok((await response.json()).data[index%2 ? "source" : "bundle"]);
  assert.equal(f.probes(),2);
  await f.post("{catalog_generation}");
  f.offline();
  assert.equal((await f.post(a)).status,200);
  assert.equal((await f.post("{catalog_generation}")).status,503);
  assert.equal((await f.post("{bundle(limit:2){id}}")).status,503);
});

for (const scenario of ["waiting", "new", "overlap", "completed", "unchanged"]) {
  test(`browse failure sharing: ${scenario}`, async t => {
    t.mock.timers.enable({apis:["Date","setTimeout"],now:10000});
    const f = setup(t), {DB} = f.env, prepare = DB.prepare;
    const entered = Promise.withResolvers(), release = Promise.withResolvers();
    let held = false;
    DB.prepare = sql => {
      const statement = prepare(sql), all = statement.all;
      statement.all = async () => {
        if (held) return all();
        held = true;
        entered.resolve();
        await release.promise;
        throw Object.assign(Error("unavailable"),{code:"D1_UNAVAILABLE"});
      };
      return statement;
    };
    const overlap = scenario === "overlap";
    const finish = overlap && await holdPrimary(f)("/bundles");
    let leader = !overlap && f.fetch();
    if (!overlap) await entered.promise;
    let follower = scenario !== "new" && f.fetch();
    const observe = async () => {
      const next = scenario === "unchanged" ? f.old.manifest.generation : publish(f);
      assert.equal((await f.fetch("/health")).headers.get("X-Catalog-Generation"),next);
      return next;
    };
    let next;
    try {
      if (scenario !== "completed") next = await observe();
      if (overlap) {
        leader = finish();
        await entered.promise;
      }
      if (!follower) follower = f.fetch();
    } finally {release.resolve();}
    const failed = await leader;
    assert.equal(failed.status,503);
    assert.equal(failed.headers.get("X-Catalog-Generation"),f.old.manifest.generation);
    if (scenario === "completed") next = await observe();
    t.mock.timers.tick(8);
    const response = await follower;
    assert.equal(response.status,scenario === "unchanged" ? 503 : 200);
    assert.equal(response.headers.get("X-Catalog-Generation"),next);
    assert.equal(f.probes(),scenario === "unchanged" ? 2 : 3);
  });
}

for (const replace of [false,true]) {
  test(`same-generation followers ${replace ? "ignore a retired" : "share a current"} primary failure`, async t => {
    t.mock.timers.enable({apis:["Date","setTimeout"],now:10000});
    const f = setup(t), state = browseState(f.env.DB);
    assert.equal((await f.fetch("/health")).status,200);
    const epoch = state.epoch, finish = await holdPrimary(f)("/bundles");
    t.mock.timers.tick(1999);
    const follower = f.fetch();
    assert.equal(f.probes(),2);
    // Cross the expiry boundary before the follower's first poll. Only a
    // new browse evicts the old flight, not the passage of time alone.
    t.mock.timers.tick(1);
    let replacement;
    if (replace) {
      replacement = await f.fetch();
      assert.equal(replacement.status,200);
      assert.equal(state.entries.size,1);
    }
    const leader = await finish(Object.assign(Error("unavailable"),{code:"D1_UNAVAILABLE"}));
    assert.equal(leader.status,503);
    assert.equal(state.epoch,epoch);
    assert.equal(state.flights.size,0);
    t.mock.timers.tick(7);
    const response = await follower;
    assert.equal(response.status,replace ? 200 : 503);
    if (replace) {
      assert.equal(response.headers.get("X-Catalog-Generation"),f.old.manifest.generation);
      assert.equal(await response.text(),await replacement.text());
    } else {
      assert.equal(response.headers.get("Cache-Control"),"no-store");
      assert.equal(f.probes(),2);
    }
  });
}

test("a cold outage coalesces transient failures and returns non-cacheable errors", async t => {
  t.mock.timers.enable({apis:["Date","setTimeout"],now:10000});
  const f = setup(t);
  f.offline();
  const responses = await finishBurst(t,Array.from({length:24},()=>f.fetch()));
  assert.ok(responses.every(r=>r.status===503 && r.headers.get("Cache-Control")==="no-store"));
  assert.ok(f.probes()<24,"a concurrent outage should not hit D1 once per caller");
});

test("a follower can finish independently when the original request stalls", {timeout:4000}, async t => {
  t.mock.timers.enable({apis:["Date","setTimeout"],now:10000});
  const f = setup(t), {ARCHIVE} = f.env, get = ARCHIVE.get;
  const entered = Promise.withResolvers(), release = Promise.withResolvers();
  ARCHIVE.get = async key => {
    ARCHIVE.get = get;
    entered.resolve();
    await release.promise;
    return get(key);
  };
  const leader = f.fetch();
  await entered.promise;
  try {
    const pending = f.fetch();
    for (const delay of [8,16,32,64,128,249]) {
      t.mock.timers.tick(delay);
      await new Promise(resolve=>setImmediate(resolve));
      assert.equal(f.probes(),1);
    }
    t.mock.timers.tick(1);
    const follower = await pending;
    assert.equal(follower.status,200);
    assert.equal(f.probes(),2);
  } finally {release.resolve();}
  assert.equal((await leader).status,200);
});

for (const change of ["generation change","withdrawal"]) test(`an old in-flight response cannot repopulate fallback after a ${change}`, async t => {
  const f = setup(t), {ARCHIVE} = f.env, get = ARCHIVE.get;
  const entered = Promise.withResolvers(), release = Promise.withResolvers();
  ARCHIVE.get = async key => {
    ARCHIVE.get = get;
    entered.resolve();
    await release.promise;
    return get(key);
  };
  const leader = f.fetch();
  await entered.promise;
  try {
    if (change === "withdrawal") {
      f.sqlite.exec("UPDATE catalog_state SET active_seq=NULL");
      assert.equal((await f.fetch("/health")).status,503);
      f.sqlite.exec("UPDATE catalog_state SET active_seq=1");
      assert.equal((await f.fetch("/health")).status,200);
    } else {
      const next = publish(f);
      assert.equal((await f.fetch("/health")).headers.get("X-Catalog-Generation"),next);
    }
  } finally {release.resolve();}
  assert.equal((await leader).status,200);
  f.offline();
  assert.equal((await f.fetch()).status,503);
});


test("entry size, key count and abandoned flights are bounded", () => {
  const state = browseState({});
  state.generation = "one";
  const save = (key,body) => {
    const {flight} = beginBrowse(state,key);
    remember(state,key,flight,state.epoch,body,{"X-Catalog-Generation":"one"});
    endBrowse(state,key,flight);
  };
  save("large","x".repeat(128*1024+1));
  assert.equal(state.entries.size,0);
  for (let i=0;i<33;i++) save(String(i),"{}");
  assert.equal(state.entries.size,32);
  assert.equal(state.entries.has("0"),false);
  const {flight} = beginBrowse(state,"1");
  assert.equal(staleBrowse(state,"1",flight,state.epoch,true).status,200);
  for (let i=2;i<40;i++) beginBrowse(state,String(i));
  assert.equal(state.flights.size,32);
  assert.equal(beginBrowse(state,"overflow").flight,undefined);
});
