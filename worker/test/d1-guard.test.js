import test from "node:test";
import assert from "node:assert/strict";
import {D1Catalog} from "../src/d1-catalog.js";
import {d1Fixture} from "./d1-fixture.js";

const unavailable = () => Object.assign(new Error("private"), {status:503,meta:{total_attempts:1}});
const active = {seq:1,generation:"ready"};
const guard = () => import("../src/d1-guard.js");

test("one fast retry is charged and shared by concurrent catalog readers", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  const prepare = f.env.DB.prepare;
  let calls = 0;
  f.env.DB.prepare = sql => ({async first() {
    if (++calls === 1) throw unavailable();
    return prepare(sql).first();
  }});
  const catalog = new D1Catalog(f.env);
  const rows = await Promise.all([catalog.activeGeneration(), catalog.activeGeneration()]);
  assert.equal(rows[0].generation, f.old.manifest.generation);
  assert.equal(rows[1], rows[0]);
  assert.equal(calls, 2);
  assert.equal(catalog.remainingQueries(), 298);
});

test("a stale bookmark never determines the current generation or rollback", async t => {
  const f = d1Fixture(), calls = [];
  t.after(() => f.sqlite.close());
  f.env.DB.withSession = mode => ({getBookmark:()=>"fresh", prepare(sql) {
    calls.push(mode);
    return mode === "stale" ? {first:async()=>active} : f.env.DB.prepare(sql);
  }});
  const catalog = new D1Catalog(f.env,{bookmark:"stale"});
  const row = await catalog.activeGeneration();
  assert.equal(row.generation, f.old.manifest.generation);
  assert.equal(catalog.bookmark(), "fresh");
  await catalog.db.prepare("SELECT 1").all();
  assert.deepEqual(calls, ["first-primary", "fresh"]);
});

function database(first) {
  return {prepare:()=>({first,all:first,bind(){return this;}})};
}

test("guard brands only recognized D1 boundary errors, including nested failures", async t => {
  const {d1Failure} = await guard();
  t.mock.method(console,"warn",()=>{});
  for (const [error,code] of [
    [new Error("private",{cause:{code:"7429"}}),"D1_OVERLOADED"],
    [{errors:[{code:7429}]} ,"D1_OVERLOADED"],
    [new Error("D1_ERROR: D1 DB is overloaded. Requests queued for too long."),"D1_OVERLOADED"],
    [new Error("D1_ERROR: D1 storage operation timed out"),"D1_TIMEOUT"],
    [new Error("SQLITE_ERROR: no such column: storage timeout"),null],
    [{status:504},"D1_TIMEOUT"], [{code:"ETIMEDOUT"},"D1_TIMEOUT"],
    [{status:503},"D1_UNAVAILABLE"], [{meta:{total_attempts:3},status:502},"D1_UNAVAILABLE"],
    [new Error("SQLITE_ERROR: no such column: 7429"),null],
    [new Error("overloaded"),null], [{code:74290},null], [{status:400},null]
  ]) {
    let calls = 0;
    assert.equal(d1Failure(error),null);
    const DB = database(async()=>{calls++; throw error;});
    await assert.rejects(new D1Catalog({DB}).activeGeneration(), caught => {
      const failure = d1Failure(caught);
      if (!code) { assert.equal(caught,error); assert.equal(failure,null); }
      else {
        assert.deepEqual(failure,{code,retryAfter:failure.retryAfter});
        assert.ok(Number.isInteger(failure.retryAfter) && failure.retryAfter > 0);
        assert.doesNotMatch(caught.message,/private/);
      }
      return true;
    });
    assert.equal(calls,1);
  }
});

test("storage timeouts retain the 7429 cooldown and report D1_TIMEOUT",async t=>{
  const {guardD1Read,d1Failure,isD1Open}=await guard();
  t.mock.method(console,"warn",()=>{});
  t.mock.timers.enable({apis:["Date"],now:1000});
  const message="D1_ERROR: D1 DB is overloaded. Storage operation timed out.";
  for (const error of [{code:7429,message},{errors:[{code:"7429",message}]},
      {error:{code:7429,message}},new Error(message,{cause:{code:7429}}),
      {code:7429,message:"D1 DB is overloaded. Storage caused object to reset because its timeout was exceeded."}]) {
    const db={};
    let calls=0;
    const read=()=>guardD1Read(db,()=>{calls++;throw error;});
    await assert.rejects(read(),caught=>{
      assert.deepEqual(d1Failure(caught),{code:"D1_TIMEOUT",retryAfter:11});
      return true;
    });
    t.mock.timers.tick(10000);
    assert.ok(isD1Open(db));
    await assert.rejects(read(),{message:"D1_TIMEOUT"});
    assert.equal(calls,1);
    t.mock.timers.tick(1000);
    assert.equal(isD1Open(db),false);
  }
});

test("concurrent failures extend the same cooldown without shortening it or retrying", async t => {
  const {guardD1Read,d1Failure,isD1Open} = await guard();
  t.mock.timers.enable({apis:["Date"],now:1000});
  t.mock.method(console,"warn",()=>{});
  const db = {};
  const pending = Array.from({length:7},()=>{
    const {promise,reject} = Promise.withResolvers();
    const read = guardD1Read(db,()=>promise,{retry:()=>assert.fail("retry while open")});
    return async error => {
      reject(error);
      await assert.rejects(read,e=>Boolean(d1Failure(e)));
    };
  });
  const blocked = (code,retryAfter) => assert.rejects(guardD1Read(db,()=>assert.fail("early probe")),e=>{
    assert.deepEqual(d1Failure(e),{code,retryAfter});
    return true;
  });
  for (const fail of pending.slice(0,3)) await fail({status:503});
  await blocked("D1_UNAVAILABLE",2);
  await pending[3]({code:7429});
  await blocked("D1_OVERLOADED",11);
  await pending[4](unavailable());
  t.mock.timers.tick(2000);
  await blocked("D1_OVERLOADED",9);
  await pending[5]({status:504,retryAfter:20});
  await pending[6]({code:7429});
  await blocked("D1_TIMEOUT",20);
  t.mock.timers.tick(19999);
  assert.ok(isD1Open(db));
  t.mock.timers.tick(1);
  assert.equal(await guardD1Read(db,()=>active),active);
});

test("overload sheds per binding, with one half-open probe and no stale reset", async t => {
  const {d1Failure,isD1Open} = await guard();
  t.mock.timers.enable({apis:["Date"],now:1000});
  t.mock.method(console,"warn",()=>{});
  let calls = 0, release;
  const DB = database(async()=>{
    if (++calls === 2) throw {code:7429};
    return new Promise(resolve=>{release=resolve;});
  });
  const read = () => new D1Catalog({DB}).activeGeneration();
  const pending = read();
  let wait;
  await assert.rejects(read(), e => {wait=d1Failure(e).retryAfter;return true;});
  release(active); await pending;
  assert.equal(isD1Open(DB),true);
  assert.equal(isD1Open(database(()=>active)),false);
  await assert.rejects(read(), e=>d1Failure(e)?.code==="D1_OVERLOADED");
  assert.equal(calls,2);
  t.mock.timers.tick(wait*1000);
  assert.equal(isD1Open(DB),false);
  const probe = read();
  assert.equal(isD1Open(DB),true);
  await assert.rejects(read(),e=>{
    const failure=d1Failure(e);
    return failure?.code==="D1_OVERLOADED" && failure.retryAfter===30 && failure.probing===true;
  });
  assert.equal(calls,3);
  release(active); await probe;
  assert.equal(isD1Open(DB),false);
});

for (const outcome of ["success","unknown error","overload"]) test(`expired probe cannot reset a successor on late ${outcome}`, async t => {
  const {guardD1Read,isD1Open,d1Failure} = await guard();
  t.mock.timers.enable({apis:["Date"],now:1000});
  t.mock.method(console,"warn",()=>{});
  t.mock.method(console,"info",()=>{});
  const db = {}, old = Promise.withResolvers(), next = Promise.withResolvers();
  const overloaded = e => d1Failure(e)?.code === "D1_OVERLOADED";
  await assert.rejects(guardD1Read(db,()=>{throw {code:7429};}),overloaded);
  t.mock.timers.tick(11000);
  const pending = guardD1Read(db,()=>old.promise);
  t.mock.timers.tick(29999);
  assert.equal(isD1Open(db),true);
  t.mock.timers.tick(1);
  assert.equal(isD1Open(db),false);
  const successor = guardD1Read(db,()=>next.promise);
  if (outcome === "success") {
    old.resolve(active); assert.equal(await pending,active);
  } else {
    old.reject(outcome === "overload" ? {code:7429,retryAfter:60} : Error("unknown"));
    if (outcome === "overload") {
      const late = await pending.then(() => assert.fail("expected rejection"), error => error);
      assert.deepEqual(d1Failure(late), {code:"D1_OVERLOADED",retryAfter:30,probing:true});
    } else {
      await assert.rejects(pending, /unknown/);
    }
  }
  await assert.rejects(guardD1Read(db,()=>assert.fail("second probe")),
    e=>overloaded(e) && d1Failure(e).retryAfter===30);
  next.resolve(active); assert.equal(await successor,active);
  assert.equal(isD1Open(db),false);
});

test("late failure uses newer cooldown advice instead of stale seconds", async t => {
  const {guardD1Read,d1Failure} = await guard();
  t.mock.timers.enable({apis:["Date"],now:1000});
  const warns = [];
  t.mock.method(console,"warn",row => warns.push(row));
  const db = {}, old = Promise.withResolvers();
  await assert.rejects(guardD1Read(db,()=>{throw {code:7429};}),e=>d1Failure(e)?.code==="D1_OVERLOADED");
  t.mock.timers.tick(11000);
  const pending = guardD1Read(db,()=>old.promise);
  t.mock.timers.tick(30000);
  await assert.rejects(guardD1Read(db,()=>Promise.reject({status:504,retryAfter:20})),
    e=>d1Failure(e)?.code==="D1_TIMEOUT" && d1Failure(e).retryAfter===20);
  const warningCount = warns.length;
  old.reject({code:7429,retryAfter:60});
  const late = await pending.then(() => assert.fail("expected rejection"), error => error);
  assert.deepEqual(d1Failure(late), {code:"D1_TIMEOUT",retryAfter:20});
  assert.equal(warns.length, warningCount + 1);
  assert.equal(warns.at(-1)?.d1_read, "D1_TIMEOUT");
});

test("same-origin longer sibling extends the deadline and changes the reported code", async t => {
  const {guardD1Read,d1Failure} = await guard();
  t.mock.timers.enable({apis:["Date"],now:1000});
  const warns = t.mock.method(console,"warn",()=>{});
  const db = {}, first = Promise.withResolvers(), second = Promise.withResolvers();
  const initial = guardD1Read(db,()=>first.promise);
  const late = guardD1Read(db,()=>second.promise);
  first.reject({code:7429});
  await assert.rejects(initial,error=>{
    assert.deepEqual(d1Failure(error),{code:"D1_OVERLOADED",retryAfter:11});return true;
  });
  t.mock.timers.tick(2000);
  const before = warns.mock.callCount();
  second.reject({status:504,retryAfter:20});
  await assert.rejects(late,error=>{
    assert.deepEqual(d1Failure(error),{code:"D1_TIMEOUT",retryAfter:20});return true;
  });
  assert.equal(warns.mock.callCount(),before+1);
  assert.equal(warns.mock.calls.at(-1).arguments[0].d1_read,"D1_TIMEOUT");
  t.mock.timers.tick(19999);
  await assert.rejects(guardD1Read(db,()=>assert.fail("early probe")),error=>{
    assert.deepEqual(d1Failure(error),{code:"D1_TIMEOUT",retryAfter:1});return true;
  });
  t.mock.timers.tick(1);
  assert.equal(await guardD1Read(db,async()=>"ready"),"ready");
});

test("same-origin shorter sibling failure reports the active cooldown", async t => {
  const {guardD1Read,d1Failure} = await guard();
  t.mock.timers.enable({apis:["Date"],now:1000});
  const warns = [];
  t.mock.method(console,"warn",row => warns.push(row));
  const db = {}, first = Promise.withResolvers(), second = Promise.withResolvers();
  const pending = guardD1Read(db,()=>first.promise);
  const longer = guardD1Read(db,()=>second.promise);
  second.reject({status:504,retryAfter:60});
  const longerError = await longer.then(() => assert.fail("expected rejection"), error => error);
  assert.deepEqual(d1Failure(longerError), {code:"D1_TIMEOUT",retryAfter:60});
  const warningCount = warns.length;
  first.reject({status:503});
  const late = await pending.then(() => assert.fail("expected rejection"), error => error);
  assert.deepEqual(d1Failure(late), {code:"D1_TIMEOUT",retryAfter:60});
  assert.equal(warns.length, warningCount + 1);
  assert.equal(warns.at(-1)?.d1_read, "D1_TIMEOUT");
});

test("slow reads, batches and non-selects do not replay", async t => {
  const {d1Failure} = await guard();
  t.mock.timers.enable({apis:["Date"],now:1000});
  t.mock.method(console,"warn",()=>{});
  let calls = 0;
  const DB = database(async()=>{if (++calls === 1) t.mock.timers.tick(1500);throw unavailable();});
  DB.batch = async()=>{calls++; throw unavailable();};
  const catalog = new D1Catalog({DB});
  const fails = promise => assert.rejects(promise,e=>d1Failure(e)?.code==="D1_UNAVAILABLE");
  await fails(catalog.activeGeneration());
  await fails(catalog.db.prepare("DELETE FROM t").all());
  await fails(catalog.readPair(["SELECT ?","SELECT ? + 1"],1));
  assert.equal(calls,3);
});

test("sampled reads report bounded plan labels and provider rows only", async t => {
  const logs=[];
  t.mock.method(console,"info",event=>logs.push(event));
  t.mock.method(Math,"random",()=>0);
  let rows=123456;
  const DB=database(async()=>({meta:{rows_read:rows},results:[]}));
  const {db}=new D1Catalog({DB});
  await db.prepare("WITH links AS (private) SELECT private").all();
  await db.prepare("SELECT r.record_key,r.data,private AS public_count FROM catalog_records r WHERE r.record_key>? ORDER BY r.record_key LIMIT 100").bind("private").all();
  await db.prepare("SELECT private").first();
  rows="private";
  await db.prepare("SELECT private").all();
  assert.doesNotMatch(JSON.stringify(logs),/SELECT|private/);
  assert.deepEqual(logs.map(event=>[event.plan,event.rowsRead]),
    [["apps",123456],["counted_scan",123456],[undefined,undefined],[undefined,undefined]]);
});

test("metrics include routing and retry counts but not SQL, bindings or error text", async t => {
  const logs = [];
  t.mock.method(console,"info",row=>logs.push(row));
  t.mock.method(console,"warn",row=>logs.push(row));
  let calls = 0;
  const DB = database(async()=>{
    if (++calls===1) throw unavailable();
    return {meta:{served_by_primary:false,served_by_region:"WEUR",total_attempts:2,other:"private"},results:[]};
  });
  await new D1Catalog({DB}).db.prepare("SELECT ? AS private").bind("private").scan();
  assert.equal(calls,2);
  assert.doesNotMatch(JSON.stringify(logs),/SELECT|private/);
  assert.ok(logs.some(row=>row.primary===false && row.region==="WEUR" && row.latencyMs>=0 &&
    row.retries===1 && row.providerRetries===1));
});

test("failed provider results cannot masquerade as empty successful reads", async t => {
  t.mock.method(console,"warn",()=>{});
  const {d1Failure} = await guard();
  const DB = database(async()=>({success:false,error:{code:7429}}));
  DB.batch = async()=>[{success:true,results:[]},{success:false,code:7429}];
  const overloaded = e=>d1Failure(e)?.code==="D1_OVERLOADED";
  await assert.rejects(new D1Catalog({DB}).db.prepare("SELECT 1").all(),overloaded);
  await assert.rejects(new D1Catalog({DB:{...DB}}).readPair(["SELECT ?","SELECT ? + 1"],1),overloaded);
});

test("one retry per catalog, then open on repeated failures and re-open on failed probe", async t => {
  t.mock.timers.enable({apis:["Date"],now:1000});
  t.mock.method(console,"warn",()=>{});
  const {d1Failure,isD1Open} = await guard();
  let calls = 0;
  const DB = database(async()=>{calls++;throw unavailable();});
  const catalog = new D1Catalog({DB});
  const fails = () => assert.rejects(catalog.db.prepare("SELECT 1").scan(),e=>d1Failure(e)?.code==="D1_UNAVAILABLE");
  await fails(); await fails(); await fails();
  assert.equal(calls,4);
  assert.equal(isD1Open(DB),true);
  t.mock.timers.tick(3000);
  await assert.rejects(new D1Catalog({DB}).activeGeneration(),e=>d1Failure(e)?.code==="D1_UNAVAILABLE");
  assert.equal(calls,5);
  assert.equal(isD1Open(DB),true);
});

test("invalid primary markers never enable unconstrained reads", async () => {
  for (const marker of [null,"", "first-unconstrained", "first-primary"]) {
    const modes = [];
    const DB = {withSession(mode) {
      modes.push(mode);
      return {...database(async()=>active),getBookmark:()=>marker};
    }};
    const catalog = new D1Catalog({DB},{bookmark:"stale"});
    await catalog.activeGeneration("pinned");
    await catalog.db.prepare("SELECT 1").first();
    assert.equal(catalog.bookmark(),undefined);
    assert.deepEqual(modes,["first-primary"]);
  }
});
