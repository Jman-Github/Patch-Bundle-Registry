import test from "node:test";
import {createHash} from "node:crypto";
import assert from "node:assert/strict";
import {ApiCatalog} from "../../shared/api-catalog.js";
import {D1Catalog} from "../src/d1-catalog.js";
import worker from "../src/index.js";
import {d1Fixture} from "./d1-fixture.js";

test("Website retries temporary manifest and snapshot failures without losing integrity checks", async()=>{
  const f=d1Fixture(), original=globalThis.fetch, calls=new Map();
  globalThis.fetch=async (url,options)=>{
    const path=new URL(url).pathname, count=(calls.get(path)??0)+1;
    calls.set(path,count);
    if(count===1) return Response.json({error:"Temporary outage"},{status:503});
    return worker.fetch(new Request(url,options),f.env);
  };
  try {
    const api=await new ApiCatalog("https://api.test").initialize();
    assert.ok((await api.apps()).length>0);
    assert.ok(calls.size>=2);
    assert.ok([...calls.values()].every(count=>count===2));
    assert.equal(api.manifest.generation,f.old.manifest.generation);
  } finally {globalThis.fetch=original;f.sqlite.close();}
});

async function flushTimers() {
  await new Promise(resolve => setImmediate(resolve));
}

async function settledState(promise) {
  return Promise.race([
    promise.then(() => "fulfilled", () => "rejected"),
    new Promise(resolve => setImmediate(() => resolve("pending")))
  ]);
}

test("Website retries pinned bundles and apps after the D1 cooldown", {timeout:5000}, async t => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  t.mock.method(Math, "random", () => 0.5);
  const fixture = d1Fixture(), calls = new Map();
  t.after(() => fixture.sqlite.close());
  const document = JSON.parse(fixture.objects.get("generations/test.json"));
  const apps = JSON.stringify([{package_name:"com.video", bundles:[]}]);
  const sha256 = createHash("sha256").update(apps).digest("hex");
  document.manifest.files["apps.json"] = {bytes:Buffer.byteLength(apps), sha256};
  document.files["apps.json"] = sha256;
  fixture.objects.set("objects/" + sha256, apps);
  fixture.objects.set("generations/test.json", JSON.stringify(document));
  t.mock.method(globalThis, "fetch", async (url, options) => {
    const key = String(url);
    if (new URL(url).pathname !== "/catalog/data/manifest.json") {
      const count = (calls.get(key) ?? 0) + 1;
      calls.set(key, count);
      if (count === 1) return new Response(null, {status:503, headers:{"Retry-After":"11"}});
    }
    return worker.fetch(new Request(url, options), fixture.env);
  });
  const api = await new ApiCatalog("https://api.test").initialize();
  const loading = Promise.allSettled([api.bundles(), api.apps({deferCompatibility:true})]);
  await flushTimers();
  t.mock.timers.tick(11124);
  await flushTimers();
  assert.deepEqual([...calls.values()], [1, 1]);
  assert.ok([...calls.keys()].every(url => url.includes(api.manifest.generation)));
  t.mock.timers.tick(1);
  const results = await loading;
  assert.deepEqual([...calls.values()], [2, 2]);
  for (const result of results) assert.ok(result.value?.length > 0, result.reason?.message);
});

test("Website allows a recovery probe after overload but stops on repeated long waits", {timeout:5000}, async t => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  t.mock.method(Math, "random", () => 0.5);
  const hints = [11, 30, null, 30, 30];
  t.mock.method(globalThis, "fetch", async () => {
    assert.ok(hints.length, "unexpected catalog request");
    const seconds = hints.shift();
    return seconds === null ? Response.json({data:[{id:"recovered", bundle_type:"ReVanced:v22"}]}) :
      new Response(null, {status:503, headers:{"Retry-After":String(seconds)}});
  });
  const api = new ApiCatalog("https://api.test");
  api.manifest = {generation:"a".repeat(24)};
  const loading = api.bundles();
  loading.catch(() => {});
  await flushTimers();
  assert.deepEqual(hints, [30, null, 30, 30]);
  t.mock.timers.tick(11124);
  await flushTimers();
  assert.deepEqual(hints, [30, null, 30, 30]);
  t.mock.timers.tick(1);
  await flushTimers();
  assert.deepEqual(hints, [null, 30, 30]);
  t.mock.timers.tick(30124);
  await flushTimers();
  assert.deepEqual(hints, [null, 30, 30]);
  t.mock.timers.tick(1);
  assert.equal((await loading)[0].id, "recovered");
  assert.deepEqual(hints, [30, 30]);
  const failed = assert.rejects(api.bundlePages(), error => error.status === 503);
  await flushTimers();
  assert.deepEqual(hints, [30]);
  t.mock.timers.tick(30124);
  await flushTimers();
  assert.deepEqual(hints, [30]);
  t.mock.timers.tick(1);
  await failed;
  assert.deepEqual(hints, []);
});

test("Website retries a repeated 11-second D1 cooldown while the wait budget allows", {timeout:5000}, async t => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  t.mock.method(Math, "random", () => 0.5);
  let calls = 0;
  t.mock.method(globalThis, "fetch", async () => {
    calls++;
    return calls <= 3 ? new Response(null, {status:503, headers:{"Retry-After":"11"}}) :
      Response.json({data:[{id:"recovered", bundle_type:"ReVanced:v22"}]});
  });
  const api = new ApiCatalog("https://api.test");
  api.manifest = {generation:"a".repeat(24)};
  const loading = api.bundles();
  loading.catch(() => {});
  await flushTimers();
  assert.equal(calls, 1);
  for (let attempt = 1; attempt <= 3; attempt++) {
    t.mock.timers.tick(11124);
    await flushTimers();
    assert.equal(calls, attempt);
    t.mock.timers.tick(1);
    await flushTimers();
    assert.equal(calls, attempt + 1);
  }
  assert.equal((await loading)[0].id, "recovered");
});

test("Website returns a 503 above the single-wait cap without sleeping", {timeout:5000}, async t => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  let calls = 0;
  t.mock.method(globalThis, "fetch", async () => {
    calls++;
    return new Response(null, {status:503, headers:{"Retry-After":"31"}});
  });
  const api = new ApiCatalog("https://api.test");
  api.manifest = {generation:"a".repeat(24)};
  const failed = assert.rejects(api.bundles(), error => error.status === 503);
  await flushTimers();
  assert.equal(await settledState(failed), "fulfilled");
  assert.equal(calls, 1);
});

test("Website retries a 30-second manifest cooldown and validates the manifest", {timeout:5000}, async t => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  t.mock.method(Math, "random", () => 0.5);
  const generation = "a".repeat(24);
  let calls = 0;
  t.mock.method(globalThis, "fetch", async () => {
    calls++;
    return calls === 1 ? new Response(null, {status:503, headers:{"Retry-After":"30"}}) :
      Response.json({schema_version:1, generation, snapshot:"snapshots/" + generation, files:{}});
  });
  const loading = new ApiCatalog("https://api.test").initialize();
  loading.catch(() => {});
  await flushTimers();
  assert.equal(calls, 1);
  t.mock.timers.tick(30124);
  await flushTimers();
  assert.equal(calls, 1);
  t.mock.timers.tick(1);
  assert.equal((await loading).manifest.generation, generation);
  assert.equal(calls, 2);
});

test("Website does not extend retries for malformed or nonpositive Retry-After hints", {timeout:5000}, async t => {
  t.mock.timers.enable({ apis:["Date", "setTimeout"], now:Date.UTC(2025,11,31,23,59,0) });
  t.mock.method(Math, "random", () => 0.5);
  let calls = 0, hint = "";
  t.mock.method(globalThis, "fetch", async () => {
    calls++;
    return new Response(null, {status:503, headers:{"Retry-After":hint}});
  });
  for (const value of [
    "1e-1", "0", "-5", "not-a-date",
    "Thu, 31 Dec 2025 24:00:02 GMT", "Thu, 32 Dec 2025 00:00:00 GMT"
  ]) {
    hint = value;
    calls = 0;
    const api = new ApiCatalog("https://api.test");
    api.manifest = {generation:"a".repeat(24)};
    const failed = assert.rejects(api.bundles(), error => error.status === 503);
    await flushTimers();
    assert.equal(calls, 1, value);
    t.mock.timers.tick(325);
    await flushTimers();
    assert.equal(calls, 2, value);
    t.mock.timers.tick(525);
    await flushTimers();
    assert.equal(calls, 3, value);
    assert.equal(await settledState(failed), "fulfilled", value);
  }
});

test("Website parses all HTTP-date Retry-After formats as GMT", {timeout:5000}, async t => {
  const now = Date.UTC(2026,0,1);
  t.mock.timers.enable({ apis:["Date", "setTimeout"], now });
  t.mock.method(Math, "random", () => 0.5);
  const deadlines = [
    new Date(now + 2000).toUTCString(),
    "Thursday, 01-Jan-26 00:00:02 GMT",
    "Thu Jan  1 00:00:02 2026"
  ];
  let deadline = deadlines[0], calls = 0;
  t.mock.method(globalThis, "fetch", async () => {
    calls++;
    return calls === 1 ? new Response(null, {status:503, headers:{"Retry-After":deadline}}) :
      Response.json({data:[{id:"recovered", bundle_type:"ReVanced:v22"}]});
  });
  for (deadline of deadlines) {
    t.mock.timers.setTime(now);
    calls = 0;
    const api = new ApiCatalog("https://api.test");
    api.manifest = {generation:"a".repeat(24)};
    const loading = api.bundles();
    loading.catch(() => {});
    await flushTimers();
    assert.equal(calls, 1, deadline);
    t.mock.timers.tick(2124);
    await flushTimers();
    assert.equal(calls, 1, deadline);
    t.mock.timers.tick(1);
    assert.equal((await loading)[0].id, "recovered", deadline);
    assert.equal(calls, 2, deadline);
  }
});

test("Website parses case-insensitive HTTP-date Retry-After values", {timeout:5000}, async t => {
  const now = Date.UTC(2026,0,1);
  t.mock.timers.enable({ apis:["Date", "setTimeout"], now });
  t.mock.method(Math, "random", () => 0.5);
  const deadlines = [
    "thu, 01 jan 2026 00:00:02 gmt",
    "thursday, 01-jan-26 00:00:02 gmt",
    "THU JAN  1 00:00:02 2026"
  ];
  let deadline = deadlines[0], calls = 0;
  t.mock.method(globalThis, "fetch", async () => {
    calls++;
    return calls === 1 ? new Response(null, {status:503, headers:{"Retry-After":deadline}}) :
      Response.json({data:[{id:"recovered", bundle_type:"ReVanced:v22"}]});
  });
  for (deadline of deadlines) {
    t.mock.timers.setTime(now);
    calls = 0;
    const api = new ApiCatalog("https://api.test");
    api.manifest = {generation:"a".repeat(24)};
    const loading = api.bundles();
    loading.catch(() => {});
    await flushTimers();
    assert.equal(calls, 1, deadline);
    t.mock.timers.tick(2124);
    await flushTimers();
    assert.equal(calls, 1, deadline);
    t.mock.timers.tick(1);
    assert.equal((await loading)[0].id, "recovered", deadline);
    assert.equal(calls, 2, deadline);
  }
});

test("Website backs off on repeated HTTP-date manifest hints instead of using base delays", {timeout:5000}, async t => {
  t.mock.timers.enable({apis:["Date","setTimeout"], now:Date.UTC(2026,0,1,0,0,0,500)});
  t.mock.method(Math,"random",()=>0);
  const generation="a".repeat(24), paths=[];
  t.mock.method(globalThis,"fetch",async input=>{
    paths.push(new URL(input).pathname);
    if (paths.length<=3) return new Response(null,{status:503,
      headers:{"Retry-After":new Date(Date.now()+2000).toUTCString()}});
    return Response.json({schema_version:1,generation,snapshot:"snapshots/"+generation,files:{}});
  });
  const loading=new ApiCatalog("https://api.test").initialize();
  loading.catch(()=>{});
  await flushTimers();
  for (const [i,delay] of [2000,4000,8000].entries()) {
    t.mock.timers.tick(delay-1);
    await flushTimers();
    assert.equal(paths.length,i+1);
    t.mock.timers.tick(1);
    await flushTimers();
    assert.equal(paths.length,i+2);
  }
  assert.deepEqual(paths,Array(4).fill("/catalog/data/manifest.json"));
  assert.equal((await loading).manifest.generation,generation);
});

test("Website classifies HTTP-date Retry-After by whole-second resolution", {timeout:5000}, async t => {
  const start = Date.UTC(2026,0,1,0,0,0,500);
  t.mock.timers.enable({ apis:["Date", "setTimeout"], now:start });
  t.mock.method(Math, "random", () => 0.5);
  let deadline = "", calls = 0;
  t.mock.method(globalThis, "fetch", async () => {
    calls++;
    return calls === 1 ? new Response(null, {status:503, headers:{"Retry-After":deadline}}) :
      Response.json({data:[{id:"recovered", bundle_type:"ReVanced:v22"}]});
  });
  for (const [time, delay] of [
    [Date.UTC(2026,0,1,0,0,2), 2125],
    [Date.UTC(2026,0,1,0,0,3), 3125]
  ]) {
    t.mock.timers.setTime(start);
    deadline = new Date(time).toUTCString();
    calls = 0;
    const api = new ApiCatalog("https://api.test");
    api.manifest = {generation:"a".repeat(24)};
    const loading = api.bundles();
    loading.catch(() => {});
    await flushTimers();
    assert.equal(calls, 1, deadline);
    t.mock.timers.tick(delay - 1);
    await flushTimers();
    assert.equal(calls, 1, deadline);
    t.mock.timers.tick(1);
    assert.equal((await loading)[0].id, "recovered", deadline);
    assert.equal(calls, 2, deadline);
  }
});

test("Website applies the RFC 850 50-year pivot to the full timestamp", {timeout:5000}, async t => {
  t.mock.timers.enable({ apis:["Date", "setTimeout"], now:Date.UTC(2026,11,19) });
  t.mock.method(Math, "random", () => 0.5);
  let hint = "", calls = 0;
  t.mock.method(globalThis, "fetch", async () => {
    calls++;
    return new Response(null, {status:503, headers:{"Retry-After":hint}});
  });
  for (const [now, value, expected] of [
    [Date.UTC(2026,11,19), "Thursday, 31-Dec-76 00:00:00 GMT", 3],
    [Date.UTC(2026,11,19), "Saturday, 19-Dec-76 00:00:00 GMT", 1],
    [Date.UTC(2099,0,1), "Friday, 01-Jan-00 00:00:02 GMT", 1],
    [Date.UTC(2399,11,19), "Tuesday, 29-Feb-00 00:00:00 GMT", 1]
  ]) {
    t.mock.timers.setTime(now);
    hint = value; calls = 0;
    const api = new ApiCatalog("https://api.test");
    api.manifest = {generation:"a".repeat(24)};
    const failed = assert.rejects(api.bundles(), error => error.status === 503);
    await flushTimers();
    if (expected === 3) {
      t.mock.timers.tick(325);
      await flushTimers();
      assert.equal(calls, 2, value);
      t.mock.timers.tick(525);
      await flushTimers();
    }
    assert.equal(calls, expected, value);
    assert.equal(await settledState(failed), "fulfilled", value);
  }
});

test("Website keeps non-503 Retry-After caps and base attempt limits", {timeout:5000}, async t => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  let status = 429, hint = "11", calls = 0;
  t.mock.method(globalThis, "fetch", async () => {
    calls++;
    return new Response(null, {status, headers:{"Retry-After":hint}});
  });
  for (const [code, value, expected, wait] of [
    [429,"11",1,0],[502,"11",1,0],[429,"6",1,0],[502,"6",1,0],[429,"5",3,5000],[502,"4",3,4000]
  ]) {
    status = code; hint = value; calls = 0;
    const api = new ApiCatalog("https://api.test");
    api.manifest = {generation:"a".repeat(24)};
    const failed = assert.rejects(api.bundles(), error => error.status === code);
    await flushTimers();
    assert.equal(calls, 1, `${code} ${value}`);
    if (expected === 3) {
      t.mock.timers.tick(wait);
      await flushTimers();
      assert.equal(calls, 2, `${code} ${value}`);
      t.mock.timers.tick(wait);
      await flushTimers();
    }
    assert.equal(calls, expected, `${code} ${value}`);
    assert.equal(await settledState(failed), "fulfilled", `${code} ${value}`);
  }
});

test("Website keeps the manifest non-503 Retry-After cap", {timeout:5000}, async t => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  t.mock.method(Math, "random", () => 0.5);
  const generation = "a".repeat(24);
  let status = 429, hint = "12", calls = 0;
  t.mock.method(globalThis, "fetch", async () => {
    calls++;
    if (status === 429 && hint === "12" && calls === 2)
      return Response.json({schema_version:1, generation, snapshot:"snapshots/" + generation, files:{}});
    return new Response(null, {status, headers:{"Retry-After":hint}});
  });
  const loading = new ApiCatalog("https://api.test").initialize();
  loading.catch(() => {});
  await flushTimers();
  assert.equal(calls, 1);
  t.mock.timers.tick(12124);
  await flushTimers();
  assert.equal(calls, 1);
  t.mock.timers.tick(1);
  assert.equal((await loading).manifest.generation, generation);
  status = 502; hint = "13"; calls = 0;
  const failed = assert.rejects(new ApiCatalog("https://api.test").initialize(),
    error => error.status === 503);
  await flushTimers();
  assert.equal(await settledState(failed), "fulfilled");
  assert.equal(calls, 1);
});

test("Website caps repeated two-second server hints on page and manifest reads", {timeout:5000}, async t => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  t.mock.method(Math, "random", () => 0.5);
  let calls = 0;
  t.mock.method(globalThis, "fetch", async () => {
    calls++;
    return new Response(null, {status:503, headers:{"Retry-After":"2"}});
  });
  const api = new ApiCatalog("https://api.test");
  api.manifest = {generation:"a".repeat(24)};
  const pageFailure = assert.rejects(api.bundles(), error => error.status === 503);
  await flushTimers();
  assert.equal(calls, 1);
  for (const [attempt, delay] of [[2,2125],[3,4125],[4,8125],[5,16125]]) {
    t.mock.timers.tick(delay);
    await flushTimers();
    assert.equal(calls, attempt);
  }
  assert.equal(await settledState(pageFailure), "fulfilled");
  calls = 0;
  const manifestFailure = assert.rejects(new ApiCatalog("https://api.test").initialize(),
    error => error.status === 503);
  await flushTimers();
  assert.equal(calls, 1);
  for (const [attempt, delay] of [[2,2125],[3,4125],[4,8125],[5,16125]]) {
    t.mock.timers.tick(delay);
    await flushTimers();
    assert.equal(calls, attempt);
  }
  assert.equal(await settledState(manifestFailure), "fulfilled");
  assert.equal(calls, 5);
});

test("Website recovers after a probe lease longer than eight seconds", {timeout:5000}, async t => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  t.mock.method(Math, "random", () => 0.5);
  let calls = 0;
  t.mock.method(globalThis, "fetch", async () => {
    calls++;
    return calls <= 4 ? new Response(null, {status:503, headers:{"Retry-After":"2"}}) :
      Response.json({data:[{id:"recovered", bundle_type:"ReVanced:v22"}]});
  });
  const api = new ApiCatalog("https://api.test");
  api.manifest = {generation:"a".repeat(24)};
  const loading = api.bundles();
  loading.catch(() => {});
  await flushTimers();
  for (const [attempt, delay] of [[2,2125],[3,4125],[4,8125],[5,16125]]) {
    t.mock.timers.tick(delay);
    await flushTimers();
    assert.equal(calls, attempt);
  }
  assert.equal((await loading)[0].id, "recovered");
  assert.equal(calls, 5);
});

test("Website combines a long cooldown with four short probe polls", {timeout:5000}, async t => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  t.mock.method(Math, "random", () => 0.5);
  let calls = 0;
  t.mock.method(globalThis, "fetch", async () => {
    calls++;
    const hint = [11,2,2,2,2][calls - 1];
    return hint ? new Response(null, {status:503, headers:{"Retry-After":String(hint)}}) :
      Response.json({data:[{id:"recovered", bundle_type:"ReVanced:v22"}]});
  });
  const api = new ApiCatalog("https://api.test");
  api.manifest = {generation:"a".repeat(24)};
  const loading = api.bundles();
  loading.catch(() => {});
  await flushTimers();
  for (const [attempt, delay] of [[2,11125],[3,2125],[4,4125],[5,8125],[6,16125]]) {
    t.mock.timers.tick(delay);
    await flushTimers();
    assert.equal(calls, attempt);
  }
  assert.equal((await loading)[0].id, "recovered");
  assert.equal(calls, 6);
});

test("Website accepts a failed-probe cooldown after four short polls", {timeout:5000}, async t => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  t.mock.method(Math, "random", () => 0.5);
  let calls = 0;
  t.mock.method(globalThis, "fetch", async () => {
    calls++;
    const hint = [2,2,2,2,11][calls - 1];
    return hint ? new Response(null, {status:503, headers:{"Retry-After":String(hint)}}) :
      Response.json({data:[{id:"recovered", bundle_type:"ReVanced:v22"}]});
  });
  const api = new ApiCatalog("https://api.test");
  api.manifest = {generation:"a".repeat(24)};
  const loading = api.bundles();
  loading.catch(() => {});
  await flushTimers();
  for (const [attempt, delay] of [[2,2125],[3,4125],[4,8125],[5,16125],[6,11125]]) {
    t.mock.timers.tick(delay);
    await flushTimers();
    assert.equal(calls, attempt);
  }
  assert.equal((await loading)[0].id, "recovered");
  assert.equal(calls, 6);
});

test("Website recovers under maximum 503 jitter across both mixed sequences", {timeout:5000}, async t => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  t.mock.method(Math, "random", () => 1);
  let hints = [], calls = 0;
  t.mock.method(globalThis, "fetch", async () => {
    calls++;
    const hint = hints[calls - 1];
    return hint !== undefined ?
      new Response(null, {status:503, headers:{"Retry-After":String(hint)}}) :
      Response.json({data:[{id:"recovered", bundle_type:"ReVanced:v22"}]});
  });
  for (const [sequence, delays] of [
    [[11,2,2,2,2], [11250,2250,4250,8250,16250]],
    [[2,2,2,2,11], [2250,4250,8250,16250,11250]]
  ]) {
    hints = sequence; calls = 0;
    const api = new ApiCatalog("https://api.test");
    api.manifest = {generation:"a".repeat(24)};
    const loading = api.bundles();
    loading.catch(() => {});
    await flushTimers();
    for (const [index, delay] of delays.entries()) {
      t.mock.timers.tick(delay);
      await flushTimers();
      assert.equal(calls, index + 2);
    }
    assert.equal((await loading)[0].id, "recovered");
    assert.equal(calls, 6);
  }
});

test("Website recovers a manifest after a long cooldown and four short polls", {timeout:5000}, async t => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  t.mock.method(Math, "random", () => 1);
  const generation = "a".repeat(24);
  let calls = 0;
  t.mock.method(globalThis, "fetch", async () => {
    calls++;
    const hint = [11,2,2,2,2][calls - 1];
    return hint !== undefined ? new Response(null, {status:503, headers:{"Retry-After":String(hint)}}) :
      Response.json({schema_version:1, generation, snapshot:"snapshots/" + generation, files:{}});
  });
  const loading = new ApiCatalog("https://api.test").initialize();
  loading.catch(() => {});
  await flushTimers();
  for (const [attempt, delay] of [[2,11250],[3,2250],[4,4250],[5,8250],[6,16250]]) {
    t.mock.timers.tick(delay);
    await flushTimers();
    assert.equal(calls, attempt);
  }
  assert.equal((await loading).manifest.generation, generation);
  assert.equal(calls, 6);
});

test("Website caps separate long server hints at four retries", {timeout:5000}, async t => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  t.mock.method(Math, "random", () => 0.5);
  let calls = 0;
  t.mock.method(globalThis, "fetch", async () => {
    calls++;
    return new Response(null, {status:503, headers:{"Retry-After":"3"}});
  });
  const api = new ApiCatalog("https://api.test");
  api.manifest = {generation:"a".repeat(24)};
  const failed = assert.rejects(api.bundles(), error => error.status === 503);
  await flushTimers();
  for (let attempt = 2; attempt <= 5; attempt++) {
    t.mock.timers.tick(3125);
    await flushTimers();
    assert.equal(calls, attempt);
  }
  assert.equal(await settledState(failed), "fulfilled");
  assert.equal(calls, 5);
});

test("Website applies the 30-second Retry-After cap to manifest reads", {timeout:5000}, async t => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  let calls = 0;
  t.mock.method(globalThis, "fetch", async () => {
    calls++;
    return new Response(null, {status:503, headers:{"Retry-After":"31"}});
  });
  const failed = assert.rejects(new ApiCatalog("https://api.test").initialize(),
    error => error.status === 503);
  await flushTimers();
  assert.equal(await settledState(failed), "fulfilled");
  assert.equal(calls, 1);
});

test("Website allows a retry wait equal to the remaining sleep budget", {timeout:5000}, async t => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  t.mock.method(Math, "random", () => 0);
  let calls = 0;
  t.mock.method(globalThis, "fetch", async () => {
    calls++;
    if (calls === 1) return new Response(null, {status:503, headers:{"Retry-After":"13"}});
    if (calls === 2) return new Response(null, {status:503, headers:{"Retry-After":"30"}});
    return Response.json({data:[{id:"recovered", bundle_type:"ReVanced:v22"}]});
  });
  const api = new ApiCatalog("https://api.test");
  api.manifest = {generation:"a".repeat(24)};
  const loading = api.bundles();
  loading.catch(() => {});
  await flushTimers();
  t.mock.timers.tick(13000);
  await flushTimers();
  assert.equal(calls, 2);
  t.mock.timers.tick(29999);
  await flushTimers();
  assert.equal(calls, 2);
  t.mock.timers.tick(1);
  assert.equal((await loading)[0].id, "recovered");
  assert.equal(calls, 3);
});

test("Website surfaces the network error when a retry wait exceeds the remaining budget", {timeout:5000}, async t => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  t.mock.method(Math, "random", () => 0);
  let calls = 0;
  const seen = new Set();
  t.mock.method(globalThis, "fetch", async input => {
    calls++;
    seen.add(new URL(input).pathname);
    if (calls === 1) return new Response(null, {status:503, headers:{"Retry-After":"30"}});
    if (calls === 2) return new Response(null, {status:503, headers:{"Retry-After":"7"}});
    throw new TypeError("offline");
  });
  const failed = assert.rejects(new ApiCatalog("https://api.test").initialize(),
    error => error instanceof TypeError && error.message === "offline");
  await flushTimers();
  assert.equal(calls, 1);
  t.mock.timers.tick(30000);
  await flushTimers();
  assert.equal(calls, 2);
  t.mock.timers.tick(7000);
  await flushTimers();
  await failed;
  assert.equal(calls, 3);
  assert.equal(seen.size, 1);
  assert.equal(seen.values().next().value, "/catalog/data/manifest.json");
});

test("Website retries TimeoutError but not other fetch errors", {timeout:5000}, async t => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  let error, calls = 0;
  t.mock.method(globalThis, "fetch", async () => {
    calls++;
    throw error;
  });
  for (const [kind, expected] of [
    [Object.assign(new Error("slow"), {name:"TimeoutError"}), 3],
    [new Error("failed"), 1]
  ]) {
    error = kind; calls = 0;
    const api = new ApiCatalog("https://api.test");
    api.manifest = {generation:"a".repeat(24)};
    const failed = assert.rejects(api.bundles(), problem => problem === error);
    await flushTimers();
    if (expected === 3) {
      t.mock.timers.tick(200);
      await flushTimers();
      assert.equal(calls, 2);
      t.mock.timers.tick(400);
      await flushTimers();
    }
    assert.equal(calls, expected);
    assert.equal(await settledState(failed), "fulfilled");
  }
});

test("Website startup can recover after the first three manifest requests fail", async t => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const fixture = d1Fixture();
  const original = globalThis.fetch;
  const requests = [];
  globalThis.fetch = async (url, options) => {
    requests.push(String(url));
    if (requests.length <= 3) return Response.json({ error: "Temporarily unavailable" }, { status: 503 });
    return worker.fetch(new Request(url,options), fixture.env);
  };
  try {
    const loading = new ApiCatalog("https://api.test").initialize();
    for (const delay of [1250, 3250, 7250]) {
      await new Promise(resolve => setImmediate(resolve));
      t.mock.timers.tick(delay);
    }
    const catalog = await loading;
    assert.equal(catalog.manifest.generation, fixture.old.manifest.generation);
    assert.deepEqual(requests, Array(4).fill("https://api.test/catalog/data/manifest.json"));
  } finally {
    globalThis.fetch = original;
    fixture.sqlite.close();
  }
});

test("Website retries the same bundle and patch page once after a temporary failure", async()=>{
  const original=globalThis.fetch, calls=[];
  let bundleCalls=0, patchCalls=0;
  globalThis.fetch=async input=>{
    const url=new URL(input);calls.push(url.href);
    if(url.pathname==="/catalog/bundles") {
      if(++bundleCalls===1) throw new TypeError("Network unavailable");
      return Response.json({data:[{id:"bundle"}]});
    }
    if(++patchCalls===1) return Response.json({error:"Upstream unavailable"},{status:502});
    return Response.json({rows:[{id:1}],next_cursor:null,candidate_pages:1});
  };
  try {
    const api=new ApiCatalog("https://api.test");api.manifest={generation:"a".repeat(24)};
    assert.equal((await api.bundles()).length,1);
    assert.equal((await api.patchRows({bundle_id:"bundle",all:true})).rows.length,1);
    assert.equal(calls[0],calls[1]);assert.equal(calls[2],calls[3]);
  } finally {globalThis.fetch=original;}
});

test("Website temporary retries stop, and permanent errors are not retried", async()=>{
  const original=globalThis.fetch;
  try {
    for(const status of [503,404,409,422,429]) {
      let calls=0;
      globalThis.fetch=async()=>{
        calls++;
        return Response.json({error:"Backend unavailable"},{status,
          headers:status===429?{"Retry-After":"60"}:{}});
      };
      const api=new ApiCatalog("https://api.test");api.manifest={generation:"a".repeat(24)};
      await assert.rejects(api.patchRows({bundle_id:"bundle"}),error=>error.status===status);
      assert.equal(calls,status===503?3:1);
    }
  } finally {globalThis.fetch=original;}
});

test("A page with 100 different sources uses bounded batched lookups",async()=>{
  const f=d1Fixture();
  try {
    const source=JSON.parse(f.sqlite.prepare("SELECT data FROM catalog_records WHERE kind='source' LIMIT 1").get().data);
    const bundle=JSON.parse(f.sqlite.prepare("SELECT data FROM catalog_records WHERE kind='bundle' LIMIT 1").get().data);
    f.sqlite.exec("DELETE FROM catalog_records WHERE kind IN ('source','bundle')");
    for(let i=1;i<=100;i++) {
      const id=i.toString(16).padStart(24,"0");
      f.add("source",id,{...source,id:i,catalog_id:id,url:"https://github.com/owner/repo"+i});
      f.add("bundle",id,{...bundle,id:i,catalog_id:id,source_fk:i,is_latest:true});
    }
    const page=await f.request("/catalog/bundles?limit=100&generation="+f.old.manifest.generation);
    assert.equal(page.data.length,100);
    assert.equal(new Set(page.data.map(row=>row.source.url)).size,100);
    assert.ok(f.queryLog.length<=5,"Expected at most five queries, got "+f.queryLog.length);
  } finally {f.sqlite.close();}
});

test("Current large catalog documents are retained by the bounded cache",async()=>{
  const f=d1Fixture();
  try {
    const document=JSON.parse(f.objects.get("generations/test.json"));
    document.padding="x".repeat(9*1024*1024);
    f.objects.set("generations/test.json",JSON.stringify(document));
    await new D1Catalog(f.env,{cacheDocuments:true}).initialize();
    await new D1Catalog(f.env,{cacheDocuments:true}).initialize();
    assert.equal(f.reads.length,1);
    assert.equal(f.queryLog.length,2);
  } finally {f.sqlite.close();}
});

test("Website automatically recovers a transient bundle detail failure",async()=>{
  const original=globalThis.fetch;let calls=0;
  globalThis.fetch=async()=>{
    if(++calls===1) return Response.json({error:"Temporary"},{status:503});
    return Response.json({description:"Recovered"},{headers:{"X-Catalog-Generation":"a".repeat(24)}});
  };
  try {
    const api=new ApiCatalog("https://api.test");api.manifest={generation:"a".repeat(24)};
    assert.equal((await api.file("bundles/"+"b".repeat(24)+".json")).description,"Recovered");
    assert.equal(calls,2);
  } finally {globalThis.fetch=original;}
});

test("Oversized catalog documents are not retained indefinitely",async()=>{
  const f=d1Fixture();
  try {
    const document=JSON.parse(f.objects.get("generations/test.json"));
    document.padding="x".repeat(12*1024*1024);
    f.objects.set("generations/test.json",JSON.stringify(document));
    for(let i=0;i<2;i++) await new D1Catalog(f.env,{cacheDocuments:true}).initialize();
    assert.equal(f.reads.length,2);
  } finally {f.sqlite.close();}
});

test("Removed bundle details trigger recovery only when the API generation changed",async()=>{
  const original=globalThis.fetch;
  try {
    for(const generation of ["a".repeat(24),"c".repeat(24)]) {
      let calls=0;
      globalThis.fetch=async()=>{
        calls++;
        return Response.json({error:"Record not found"},{status:404,
          headers:{"X-Catalog-Generation":generation}});
      };
      const api=new ApiCatalog("https://api.test");api.manifest={generation:"a".repeat(24)};
      await assert.rejects(api.file("bundles/"+"b".repeat(24)+".json"),
        error=>error.status===404 && error.generationUnavailable===(generation!==api.manifest.generation));
      assert.equal(calls,1);
    }
  } finally {globalThis.fetch=original;}
});
