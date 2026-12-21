import assert from "node:assert/strict";
import test from "node:test";
import { RefreshStatus, refreshJob } from "../src/jobs.js";
import {Lexer} from "graphql";
import { CatalogSubscriptions } from "../src/subscriptions.js";

function memoryStorage(values = new Map()) {
  return { get:async key => structuredClone(values.get(key)),
    put:async (key,value) => values.set(key,structuredClone(value)),
    list:async () => new Map(), delete:async key => values.delete(key),
    transaction:async callback => callback(memoryStorage(values)) };
}
const running = refreshJob({id:12345678900,status:"in_progress"});
const completed = {...running,status:"COMPLETED"};
test("individual job lookups do not extend the freshness of a shared status",async()=>{
  const actualNow=Date.now;
  let now=actualNow(),requests=0;
  Date.now=()=>now;
  const values=new Map([["recent",{rows:[running],expires:now+100}]]);
  const object=new RefreshStatus({storage:memoryStorage(values)},{JOBS_FETCH:async()=>{
    requests++;
    return Response.json({id:12345678900,path:".github/workflows/catalog-updater.yml",
      status:"completed",conclusion:"success"});
  }});
  try {
    const request=new Request("https://internal/?id="+running.job_id);
    assert.equal((await (await object.fetch(request)).json())[0].status,"STARTED");
    now+=101;
    assert.equal((await (await object.fetch(request)).json())[0].status,"COMPLETED");
    assert.equal(requests,1);
  } finally {Date.now=actualNow;}
});
test("a refreshed job list supersedes an older cached individual status",async()=>{
  const now=Date.now();
  const values=new Map([["recent",{rows:[completed],expires:now+120000}],
    ["job:"+running.job_id,{rows:[running],expires:now+60000}]]);
  const object=new RefreshStatus({storage:memoryStorage(values)},{JOBS_FETCH:async()=>{
    throw new Error("Expected a cached response");
  }});
  const response=await object.fetch(new Request("https://internal/?id="+running.job_id));
  assert.equal((await response.json())[0].status,"COMPLETED");
});
test("subscription admission parses once without persisting or forwarding the AST",async t=>{
  const values=new Map(),storage=memoryStorage(values), lexers=new Set(), advance=Lexer.prototype.advance;
  t.mock.method(Lexer.prototype,"advance",function(...args) {
    if (this.source.body.includes("WatchJobs")) lexers.add(this);
    return advance.apply(this,args);
  });
  storage.getAlarm=async()=>Date.now();
  const payload={query:"subscription WatchJobs { ...Live } fragment Live on subscription_root { refresh_jobs { id } }"};
  const state={id:"client",initialized:true,protocol:"graphql-transport-ws"};
  const ws={deserializeAttachment:()=>state,send(){}};
  let body;
  const socket=new CatalogSubscriptions({storage},{SUBSCRIPTIONS:{idFromName:x=>x,get:()=>({fetch:async(_,init)=>{
    body=JSON.parse(init.body);return Response.json({data:{refresh_jobs:[]}});
  }})}});
  await socket.webSocketMessage(ws,JSON.stringify({type:"subscribe",id:"watch",payload}));
  const operation=values.get("connection:client").watch;
  assert.equal(operation.volatile,true);
  assert.deepEqual(operation.payload,payload);
  assert.deepEqual(body,{payload});
  assert.doesNotMatch(JSON.stringify(operation),/selectionSet|definitions/);
  assert.equal(lexers.size,1);
});

test("subscription evaluation sends the size-checked JSON without encoding the result twice",async t=>{
  const {d1Fixture}=await import("./d1-fixture.js");
  const f=d1Fixture();
  t.after(()=>f.sqlite.close());
  const evaluator=new CatalogSubscriptions({},f.env);
  const request=new Request("https://subscription.internal/evaluate",{method:"POST",
    body:JSON.stringify({payload:{query:"subscription {bundle(limit:1){id}}"}})});
  const encode=t.mock.method(Response,"json");
  const response=await evaluator.fetch(request);
  assert.equal(response.status,200);
  assert.match(response.headers.get("Content-Type"),/^application\/json/);
  const result=await response.json();
  assert.equal(result.errors,undefined);
  assert.equal(result.extensions.registryGeneration,f.old.manifest.generation);
  assert.equal(result.data.bundle.length,1);
  assert.equal(encode.mock.callCount(),0);
});

test("subscription delivery hashes only comparable results and checks ownership once after I/O",async t=>{
  const state={id:"client",protocol:"graphql-transport-ws"}, key="connection:client";
  const values=new Map(), storage=memoryStorage(values), sent=[];
  const ws={send:message=>sent.push(JSON.parse(message).type)};
  const digest=t.mock.method(crypto.subtle,"digest"), get=t.mock.method(storage,"get");
  let result;
  const socket=new CatalogSubscriptions({storage},{SUBSCRIPTIONS:{idFromName:x=>x,
    get:()=>({fetch:async()=>Response.json(result)})}});
  async function emit(next,operation={token:"a",live:true}) {
    result=next;
    values.set(key,{watch:structuredClone(operation)});
    get.mock.resetCalls();
    await socket.emit(ws,state,"watch",operation);
    assert.equal(get.mock.callCount(),1);
    return values.get(key).watch;
  }
  assert.equal((await emit({data:{},extensions:{registryStream:{empty:false,cursor:"next"}}})).cursor,"next");
  await emit({data:{},extensions:{registryStream:{empty:true,cursor:"next"}}});
  assert.equal(await emit({errors:[{message:"bad"}]}),undefined);
  assert.equal(await emit({data:{}},{token:"a",live:false}),undefined);
  assert.equal(digest.mock.callCount(),0);
  const first=await emit({data:{value:1}});
  await emit({data:{value:1}},first);
  assert.equal(digest.mock.callCount(),2);
  assert.deepEqual(sent,["next","next","complete","next","complete","next"]);
});

test("a cancellation or replacement during a result hash prevents both send and write",async t=>{
  const state={id:"client"}, key="connection:client", values=new Map(), storage=memoryStorage(values);
  const sent=[], ws={send:message=>sent.push(message)}, put=t.mock.method(storage,"put");
  const socket=new CatalogSubscriptions({storage},{SUBSCRIPTIONS:{idFromName:x=>x,
    get:()=>({fetch:async()=>Response.json({data:{}})})}});
  const hash=crypto.subtle.digest.bind(crypto.subtle);
  let replacement;
  t.mock.method(crypto.subtle,"digest",(...args)=>{values.set(key,replacement);return hash(...args);});
  for (replacement of [{},{watch:{token:"new"}}]) {
    values.set(key,{watch:{token:"old"}});
    await socket.emit(ws,state,"watch",{token:"old",live:true});
    assert.deepEqual(values.get(key),replacement);
  }
  assert.deepEqual(sent,[]);
  assert.equal(put.mock.callCount(),0);
});

test("subscription polling waits for an in-flight evaluation of the same operation",async()=>{
  const operation={payload:{query:"{source{id}}"},token:"same"};
  const values=new Map([["connection:client",{watch:operation}]]);
  const messages=[],state={id:"client",protocol:"graphql-transport-ws"};
  let release,fetches=0;
  const gate=new Promise(resolve=>{release=resolve;});
  const env={SUBSCRIPTIONS:{idFromName:name=>name,get:()=>({fetch:async()=>{
    fetches++;await gate;return Response.json({data:{source:[]}});
  }})}};
  const object=new CatalogSubscriptions({storage:memoryStorage(values)},env);
  const ws={send:message=>messages.push(JSON.parse(message))};
  const first=object.emit(ws,state,"watch",structuredClone(operation));
  const poll=object.emit(ws,state,"watch",structuredClone(operation));
  try {assert.equal(fetches,1);}
  finally {release();await Promise.all([first,poll]);}
  assert.equal(messages.length,1);
});

test("Concurrent refresh job aliases share one read per operation",async()=>{
  const {runGraphQL}=await import("../src/graphql.js");
  let files=0,live=0;
  const catalog={manifest:{files:{"refresh-jobs.json":{}}},
    async file(){files++;return [running];},
    async liveJobs(){live++;throw new Error("offline");}};
  const query=`{a:refresh_jobs(limit:1){job_id} b:refresh_jobs(offset:1){job_id}}`;
  for (const count of [1,2]) {
    const result=await runGraphQL(catalog,{query});
    assert.equal(result.errors,undefined);
    assert.equal(result.data.a[0].job_id,running.job_id);
    assert.deepEqual(result.data.b,[]);
    assert.deepEqual([files,live],[count,count]);
  }
});

test("Unchanged subscription results skip puts but persist progress and recovery",async t=>{
  const values=new Map(),storage=memoryStorage(values),put=t.mock.method(storage,"put");
  const key="connection:client",sent=[],ws={send:message=>sent.push(message)};
  let generation="a",cursor;
  const socket=new CatalogSubscriptions({storage},{SUBSCRIPTIONS:{idFromName:x=>x,
    get:()=>({fetch:async()=>Response.json({data:{},extensions:{registryGeneration:generation,
      registryStream:cursor && {empty:true,cursor}}})})}});
  values.set(key,{watch:{token:"a",live:true,payload:{query:"test"}}});
  async function emit(expected,changes={}) {
    put.mock.resetCalls();
    const {watch}=await storage.get(key);
    await socket.emit(ws,{id:"client"},"watch",Object.assign(watch,changes));
    assert.equal(put.mock.callCount(),expected);
  }
  await emit(1);
  await emit(0);
  generation="b";
  await emit(1);
  await emit(1,{volatile:true});
  await emit(1,{generationMarker:undefined});
  await emit(0);
  Object.assign(values.get(key).watch,{retryAt:1,deferrals:1});
  await emit(1);
  assert.equal(Object.hasOwn(values.get(key).watch,"retryAt"),false);
  assert.equal(Object.hasOwn(values.get(key).watch,"deferrals"),false);
  cursor={items:[1]};
  await emit(1);
  await emit(0);
  cursor.items=[2];
  await emit(1);
  assert.deepEqual(values.get(key).watch.cursor,cursor);
  assert.equal(sent.length,1);
});
