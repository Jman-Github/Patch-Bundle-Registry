import test from "node:test";
import assert from "node:assert/strict";
import worker, {CatalogSubscriptions} from "../src/index.js";
import {D1Catalog} from "../src/d1-catalog.js";
import {d1Fixture} from "./d1-fixture.js";

test("public browsing reuses a bounded primary bookmark; strict routes stay fresh", async t => {
  const f = d1Fixture(), modes = [], cache = new Map(), original = globalThis.caches;
  t.after(() => {globalThis.caches = original; f.sqlite.close();});
  t.mock.timers.enable({apis:["Date"], now:10000});
  globalThis.caches = {default:{match: key => Promise.resolve(cache.get(key.url)?.clone()),
    put: async (key,response) => {cache.set(key.url,response.clone());}}};
  f.env.DB.withSession = mode => {
    modes.push(mode);
    return {prepare:f.env.DB.prepare, getBookmark:()=>"primary-marker"};
  };
  const get = (path,headers) => worker.fetch(new Request("https://api.test"+path,{headers}),f.env,{waitUntil(){}});
  const reads = () => f.queryLog.filter(sql=>sql.includes("catalog_state")).length;
  assert.equal((await get("/bundles")).status,200);
  const cold = f.queryLog.length;
  assert.equal((await get("/bundles")).status,200);
  assert.equal(f.queryLog.length,cold);
  assert.equal(reads(),1);
  const next = "e".repeat(24), doc = JSON.parse(f.objects.get("generations/test.json"));
  doc.manifest.generation = next;
  f.objects.set("generations/next.json",JSON.stringify(doc));
  f.sqlite.prepare("INSERT INTO catalog_generations VALUES(2,?,'generations/next.json','ready','now')").run(next);
  f.sqlite.exec("UPDATE catalog_state SET active_seq=2");
  // A different cache key must not reconstruct a response from a retired sequence.
  const miss = await get("/sources");
  assert.equal(miss.status,200);
  assert.equal(miss.headers.get("X-Catalog-Generation"),next);
  assert.equal(modes.at(-1),"primary-marker");
  assert.equal((await get("/bundles")).headers.get("X-Catalog-Generation"),next);
  const current = reads();
  await get("/bundles");assert.equal(reads(),current);
  t.mock.timers.tick(2001);
  f.sqlite.exec("UPDATE catalog_state SET active_seq=1");
  assert.equal((await get("/bundles")).headers.get("X-Catalog-Generation"),f.old.manifest.generation);
  assert.equal(reads(),current+1);
  for (const [path,headers] of [["/health"],["/catalog/data/manifest.json"],["/history/releases"],
    ["/catalog/patches?generation=old"],["/bundles",{Cookie:"session=test"}],
    ["/bundles",{"Cache-Control":"no-cache"}],["/graphql?query=%7Bcatalog_generation%7D"]]) {
    const before=reads(); await get(path,headers);
    assert.equal(reads(),before+1,path);assert.equal(modes.at(-1),"first-primary");
  }
});

test("settled subscriptions share one probe, recover after failure, and skip idle alarms", async t => {
  let probes=0, evaluations=0, fail=false, generation="old";
  t.mock.timers.enable({apis:["Date"], now:10000});
  const env={CATALOG_BACKEND:"d1",DB:{prepare:()=>({first:async()=>{
    probes++; if(fail) throw Error("unavailable"); return {generation};
  }})}};
  const coordinator=new CatalogSubscriptions({},env);
  env.SUBSCRIPTIONS={idFromName:x=>x,get:name=>({fetch:async (url,init)=>{
    if(name.startsWith("query-")) {evaluations++;return Response.json({data:{},extensions:{registryGeneration:generation}});}
    return coordinator.fetch(new Request(url,init));
  }})};
  const connection=(id,idle=false)=>{
    const state={id,initialized:true}, ws={deserializeAttachment:()=>state,send(){}};
    let ops=idle?{}:{one:{payload:{query:"subscription { source { id } }"},token:id,settled:true,generation}};
    return new CatalogSubscriptions({getWebSockets:()=>[ws],storage:{get:async()=>ops,
      put:async(_,value)=>{ops=value;},setAlarm:async()=>{}}},env);
  };
  await connection("idle",true).alarm();assert.equal(probes,0);
  const clients=Array.from({length:20},(_,i)=>connection(String(i)));
  const tick=()=>Promise.all(clients.map(c=>c.alarm()));
  await tick();await tick();assert.equal(probes,1);assert.equal(evaluations,0);
  t.mock.timers.tick(1100);fail=true;await tick();await tick();
  assert.equal(probes,2);assert.equal(evaluations,0);
  t.mock.timers.tick(15000);fail=false;generation="new";await tick();
  assert.equal(probes,3);assert.equal(evaluations,20);
});

test("settled alarms poll only selected refresh job roots across hibernation",async()=>{
  const state={id:"demo",initialized:true,protocol:"graphql-transport-ws"};
  const messages=[], calls=[];
  const ws={deserializeAttachment:()=>state,send:text=>messages.push(JSON.parse(text))};
  let ops={};
  const storage={get:async()=>structuredClone(ops),put:async(_,value)=>{ops=structuredClone(value);},
    getAlarm:async()=>null,setAlarm:async()=>{}};
  const env={CATALOG_BACKEND:"d1",DB:{},SUBSCRIPTIONS:{idFromName:x=>x,get:name=>({fetch:async()=>{
    calls.push(name);
    return Response.json(name==="generation"?{generation:"same"}:{data:{},extensions:{registryGeneration:"same"}});
  }})}};
  const wake=()=>new CatalogSubscriptions({storage,getWebSockets:()=>[ws]},env);
  const query=`subscription refresh_jobs { refresh_jobs: source { id } }
    subscription Off { source { id } ...JobsRoot @skip(if: true) }
    subscription Jobs { ...JobsRoot @include(if: true) }
    fragment JobsRoot on subscription_root { ... on subscription_root { live: refresh_jobs_by_pk(id:1) {id} } }`;
  for (const [id,operationName] of [["catalog","refresh_jobs"],["off","Off"],["on","Jobs"]]) {
    await wake().webSocketMessage(ws,JSON.stringify({id,type:"subscribe",payload:{query,operationName}}));
    assert.equal(ops[id]?.settled,true,JSON.stringify(messages));
  }
  // Operations stored before the selection flag existed must work too.
  ops.legacy={token:"old",settled:true,generation:"same",payload:{query:`subscription {
    events: refresh_jobs_stream(batch_size:1,cursor:[{initial_value:{id:0}}]) { id }
  }`}};
  calls.length=0;
  await wake().alarm();
  assert.deepEqual(calls,["generation","query-demo-on","query-demo-legacy"]);
});

for (const change of ["advance","defer","cancel","replace"]) test(`alarm rechecks operations after a probe: ${change}`,async()=>{
  const state={id:"demo",initialized:true,protocol:"graphql-transport-ws"};
  const ws={deserializeAttachment:()=>state,send(){}}, cursors=[];
  const payload={query:"subscription {source {id}}"};
  let ops={first:{payload,token:"a",settled:true,generation:"old"},
    second:{payload,token:"b",cursor:"old",live:true}};
  const storage={get:async()=>structuredClone(ops),put:async(_,value)=>{ops=value;},setAlarm:async()=>{}};
  const env={CATALOG_BACKEND:"d1",DB:{},SUBSCRIPTIONS:{idFromName:x=>x,get:name=>({fetch:async(_,init)=>{
    if (name==="generation") {
      if (change==="cancel") await socket.webSocketMessage(ws,JSON.stringify({type:"complete",id:"first"}));
      if (change==="advance" || change==="defer") await socket.emit(ws,state,"second",structuredClone(ops.second));
      return Response.json({generation:"new"});
    }
    if (name==="query-demo-first") {
      if (change==="replace") ops.second={...ops.second,token:"new"};
      cursors.push("first");return Response.json({data:{},extensions:{registryGeneration:"new"}});
    }
    cursors.push(JSON.parse(init.body).cursor);
    if (change==="defer") return Response.json({code:"D1_TIMEOUT"},{status:503});
    return Response.json({data:{},extensions:{registryStream:{empty:false,cursor:"next"}}});
  }})}};
  const socket=new CatalogSubscriptions({storage,getWebSockets:()=>[ws]},env);
  await socket.alarm();
  if (change==="advance") assert.deepEqual(cursors,["old","first","next"]);
  if (change==="defer") assert.deepEqual(cursors,["old","first"]);
  if (change==="cancel") assert.deepEqual(cursors,["old"]);
  if (change==="replace") assert.deepEqual(cursors,["first"]);
});

test("patch summary batches independent reads once and charges both statements",async t=>{
  const f=d1Fixture();t.after(()=>f.sqlite.close());
  let batches=0;
  f.env.DB.batch=async statements=>{batches++;return Promise.all(statements.map(s=>s.all()));};
  const catalog=await new D1Catalog(f.env).initialize();
  const rows=[{id:"bundle",bundle_type:"Morphe:V1",metadata_status:"verified"}];
  const before=catalog.remainingQueries();
  const result=await catalog.patchPageBundles(rows);
  assert.equal(result[0].patch_count,0);assert.equal(batches,1);
  assert.equal(catalog.remainingQueries(),before-2);
  assert.deepEqual(await catalog.patchPageBundles(rows),result);assert.equal(batches,1);
});
