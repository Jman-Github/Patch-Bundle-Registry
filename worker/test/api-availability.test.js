import assert from "node:assert/strict";
import test from "node:test";
import worker, {CatalogSubscriptions, RefreshStatus} from "../src/index.js";
import {failureCode} from "../src/availability.js";
import {CatalogError} from "../../shared/catalog.js";
import {d1Fixture} from "./d1-fixture.js";
import {fixture} from "./fixture.js";

test("missing Reseam signing metadata is local, unlike a failed native index fetch",async t=>{
  const bundle={...fixture().bundle,bundle_type:"Reseam"};
  const {env}=fixture({"bundles.json":[bundle],["bundles/"+bundle.id+".json"]:bundle});
  const warn=t.mock.method(console,"warn",()=>{});
  let calls=0;
  env.RESEAM_RELEASE_FETCH=async()=>{calls++;return new Response(null,{status:503});};
  for(const [route,code,count] of [["bundle","CATALOG_UNAVAILABLE",0],["patches.json","UPSTREAM_UNAVAILABLE",1]]) {
    const response=await worker.fetch(new Request("https://api.test/api/reseam/"+route+
      "?source_url=https://github.com/owner/repo&version=latest&channel=stable"),env);
    assert.equal(response.status,503);
    assert.equal(calls,count);
    assert.equal((await response.json()).code,code);
    assert.equal(warn.mock.calls.at(-1).arguments[0].catalog_failure,code);
  }
});

test("Reseam redirect and upstream failures classify as upstream unavailable",()=>{
  for (const message of [
    "Reseam release asset redirect is invalid",
    "Reseam release asset redirected to an untrusted host",
    "Too many Reseam release asset redirects",
    "Reseam native release index is temporarily unavailable",
    "Reseam native release index is unavailable",
    "Reseam release index is invalid",
    "Reseam release index does not match the verified publisher and version"
  ]) assert.equal(failureCode(new CatalogError(message,503)),"UPSTREAM_UNAVAILABLE",message);
  for (const message of ["Reseam publisher metadata is invalid","Reseam signing metadata is not available yet"])
    assert.equal(failureCode(new CatalogError(message,503)),"CATALOG_UNAVAILABLE",message);
});

test("Reseam redirect limit stops after five trusted hops as an upstream failure",async t=>{
  const original=fixture();
  const publisher={name:"reseam-patches",public_key:"a".repeat(64)};
  const bundle={...original.bundle,bundle_type:"Reseam",reseam_bundle:publisher};
  const {env}=fixture({"bundles.json":[bundle],["bundles/"+bundle.id+".json"]:bundle});
  const warn=t.mock.method(console,"warn",()=>{});
  const requested=[];
  env.RESEAM_RELEASE_FETCH=async (url,options)=>{
    requested.push(url);
    assert.equal(options.redirect,"manual");
    return Response.redirect("https://github.com/owner/repo/hop/"+requested.length,302);
  };
  const response=await worker.fetch(new Request("https://api.test/api/reseam/patches.json"+
    "?source_url=https://github.com/owner/repo&version=v1"),env);
  assert.deepEqual(requested,[
    "https://github.com/owner/repo/releases/download/v1/patches.json",
    "https://github.com/owner/repo/hop/1",
    "https://github.com/owner/repo/hop/2",
    "https://github.com/owner/repo/hop/3",
    "https://github.com/owner/repo/hop/4"
  ]);
  assert.equal(response.status,503);
  assert.equal(response.headers.get("Cache-Control"),"no-store");
  const data=await response.json();
  assert.equal(data.code,"UPSTREAM_UNAVAILABLE");
  assert.equal(data.error,"Too many Reseam release asset redirects");
  assert.equal(warn.mock.calls.at(-1).arguments[0].catalog_failure,"UPSTREAM_UNAVAILABLE");
});

test("Reseam local metadata, missing assets and invalid tags keep their behavior",async t=>{
  t.mock.method(console,"warn",()=>{});
  const original=fixture();
  const publisher={name:"reseam-patches",public_key:"a".repeat(64)};
  const bundle={...original.bundle,bundle_type:"Reseam",reseam_bundle:publisher};
  const path="/api/reseam/patches.json?source_url=https://github.com/owner/repo&version=v1";
  const invalid={...bundle,reseam_bundle:{...publisher,public_key:"bad"}};
  const bad=fixture({"bundles.json":[invalid],["bundles/"+invalid.id+".json"]:invalid});
  let calls=0;
  bad.env.RESEAM_RELEASE_FETCH=async()=>{calls++;return new Response(null,{status:503});};
  let response=await worker.fetch(new Request("https://api.test"+path),bad.env);
  assert.equal(response.status,503);
  let data=await response.json();
  assert.equal(data.error,"Reseam publisher metadata is invalid");
  assert.equal(data.code,"CATALOG_UNAVAILABLE");
  assert.equal(calls,0);

  const missing=fixture({"bundles.json":[bundle],["bundles/"+bundle.id+".json"]:bundle});
  missing.env.RESEAM_RELEASE_FETCH=async()=>new Response("missing",{status:404});
  response=await worker.fetch(new Request("https://api.test"+path),missing.env);
  assert.equal(response.status,404);
  data=await response.json();
  assert.equal(data.error,"This release has no patches.json asset");
  assert.equal(data.code,undefined);

  const tagged={...bundle,version:"bad tag"};
  const invalidTag=fixture({"bundles.json":[tagged],["bundles/"+tagged.id+".json"]:tagged});
  let tagFetches=0;
  invalidTag.env.RESEAM_RELEASE_FETCH=async()=>{tagFetches++;return Response.json({});};
  response=await worker.fetch(new Request("https://api.test/api/reseam/patches.json"+
    "?source_url=https://github.com/owner/repo&version=bad%20tag"),invalidTag.env);
  assert.equal(response.status,422);
  data=await response.json();
  assert.equal(data.error,"Unsupported release tag for Reseam native index");
  assert.equal(data.code,undefined);
  assert.equal(tagFetches,0);
});

function cachedStatus(upstream) {
  const values=new Map();
  const storage={get:key=>values.get(key),put:(key,value)=>values.set(key,value),
    transaction:fn=>fn(storage),list:()=>new Map()};
  return new RefreshStatus({storage},{JOBS_FETCH:upstream});
}

const run={id:123,path:".github/workflows/catalog-updater.yml",status:"completed",conclusion:"success"};
const unrelated={...run,id:456,path:".github/workflows/other.yml"};
for (const [kind,path] of [["individual","/api/v1/refresh/status/123"],["list","/refresh-jobs"]]) {
  const malformed=[["null run",null],["numeric path",{...run,path:42}],
    ["null path",{...run,path:null}],["missing path",{id:123}],["string ID",{...run,id:"123"}],
    ["missing status",{id:run.id,path:run.path}],["blank status",{...run,status:" "}],
    ["numeric status",{...run,status:42}],["unknown status",{...run,status:"bogus"}]];
  for (const [name,conclusion] of [["object",{}],["array",["success"]],["numeric",42],
    ["missing",undefined],["null",null],["blank"," "],["unknown","bogus"]])
    malformed.push([name+" conclusion",{...run,conclusion}]);
  if (kind==="individual") malformed.push(["mismatched ID",{...run,id:456}],["mismatched unrelated ID",unrelated]);
  for (const [name,bad] of malformed)
    test(`refresh ${kind} retries after a malformed ${name}`,async t=>{
      t.mock.method(console,"warn",()=>{});
      const {env}=fixture({"refresh-jobs.json":[]});
      let calls=0;
      const object=cachedStatus(async()=>{
        const row=++calls===1 ? bad : run;
        return Response.json(kind==="individual" ? row : {workflow_runs:[unrelated,row]});
      });
      env.REFRESH_STATUS={idFromName:x=>x,get:()=>({fetch:url=>object.fetch(new Request(url))})};
      const request=()=>worker.fetch(new Request("https://api.test"+path),env);
      const failed=await request();
      assert.equal(failed.status,503);
      assert.equal(failed.headers.get("Cache-Control"),"no-store");
      assert.equal((await failed.json()).code,"UPSTREAM_UNAVAILABLE");
      assert.equal(calls,1);
      for (let i=0;i<2;i++) {
        const recovered=await request();
        assert.equal(recovered.status,200);
        const body=await recovered.json();
        if (kind==="individual") assert.equal(body.jobId,"123");
        else assert.deepEqual(body.data.map(row=>row.job_id),["123"]);
        assert.equal((kind==="individual" ? body : body.data[0]).status,"COMPLETED");
        assert.equal(calls,2);
      }
    });
}

test("an unrelated workflow remains a cacheable refresh miss",async()=>{
  let calls=0;
  const object=cachedStatus(async()=>{calls++;return Response.json(unrelated);});
  for (let i=0;i<2;i++) assert.equal((await object.fetch(new Request("https://internal/?id=456"))).status,404);
  assert.equal(calls,1);
});

for (const source of ["direct","object","binding"]) {
  for (const [failure,fail] of [
    ["transport",()=>{throw new TypeError("private transport details");}],
    ["HTTP",()=>Response.json({error:"private HTTP details"},{status:503})],
    ["invalid JSON",()=>new Response("private invalid JSON")]
  ]) test(`refresh status sanitizes ${source} ${failure} failures`,async t=>{
    const warn=t.mock.method(console,"warn",()=>{});
    const {env}=fixture({"refresh-jobs.json":[]});
    const calls=[],internal=[];
    const upstream=async url=>{calls.push(String(url));return fail();};
    if (source==="direct") env.JOBS_FETCH=upstream;
    else {
      const object=cachedStatus(upstream);
      env.REFRESH_STATUS={idFromName:x=>x,get:()=>({fetch:source==="binding" ? upstream : async url=>{
        const response=await object.fetch(new Request(url));
        internal.push(await response.clone().text());
        return response;
      }})};
    }
    for (const [i,path] of ["/api/v1/refresh/status/123","/refresh-jobs"].entries()) {
      const response=await worker.fetch(new Request("https://api.test"+path),env);
      // A GitHub HTTP failure sets a shared cooldown for the second lookup.
      assert.equal(calls.length,source==="object" && failure==="HTTP" ? 1 : i+1);
      assert.equal(response.status,503);
      assert.equal(response.headers.get("Cache-Control"),"no-store");
      const data=await response.json();
      assert.equal(data.code,"UPSTREAM_UNAVAILABLE");
      assert.equal(warn.mock.calls.at(-1).arguments[0].catalog_failure,data.code);
      assert.doesNotMatch(JSON.stringify([internal,data,warn.mock.calls.map(c=>c.arguments)]),/private/);
    }
  });
}

test("refresh status preserves invalid and missing job responses",async()=>{
  const env={REFRESH_STATUS:{idFromName:x=>x,get:()=>({fetch:async url=>
    Response.json({error:"private"},{status:url.endsWith("123") ? 404 : 400})})}};
  for (const [id,status] of [["9999999999999999",400],["123",404]]) {
    const response=await worker.fetch(new Request("https://api.test/api/v1/refresh/status/"+id),env);
    assert.equal(response.status,status);
    assert.deepEqual(await response.json(),{error:status===400 ? "Invalid refresh job ID" : "Refresh job not found"});
  }
});

for (const [code,setup] of [
  ["R2_UNAVAILABLE",f=>{f.env.ARCHIVE.get=async()=>{throw Error("private path, 7429");};}],
  ["CATALOG_UNAVAILABLE",f=>{f.objects.clear();}],
  ["GENERATION_MISMATCH",f=>{f.sqlite.exec("UPDATE catalog_generations SET generation='different'");}],
  ["INTERNAL_ERROR",f=>{f.env.DB.prepare=()=>{throw Error("private path, 7429");};}]
]) test(`API classifies ${code} without exposing private context`,async t=>{
  const f=d1Fixture();t.after(()=>f.sqlite.close());setup(f);
  const warn=t.mock.method(console,"warn",()=>{});
  const response=await worker.fetch(new Request("https://api.test/bundles?search=private"),f.env);
  assert.equal(response.status,503);
  assert.equal(response.headers.get("Cache-Control"),"no-store");
  const data=await response.json();
  assert.equal(data.code,code);
  assert.equal(warn.mock.calls.at(-1).arguments[0].catalog_failure,code);
  assert.doesNotMatch(JSON.stringify([data,warn.mock.calls.map(c=>c.arguments)]),/private/);
});

for (const route of ["manifest","file","snapshot","document"]) {
  for (const code of route==="document" ? ["R2_UNAVAILABLE"] : ["R2_UNAVAILABLE","CATALOG_UNAVAILABLE"]) {
    test(`R2 ${route} body failure returns sanitized ${code}`,async t=>{
      const f=d1Fixture();t.after(()=>f.sqlite.close());
      const warn=t.mock.method(console,"warn",()=>{});
      const id="a".repeat(24);
      const paths={manifest:"/catalog/data/manifest.json",file:"/availability",
        snapshot:`/catalog/data/snapshots/${f.old.manifest.generation}/sources.json`,
        document:`/history/releases/${id}/document`};
      const archive=f.env.ARCHIVE, get=archive.get;
      if (route==="document") {
        f.add("history_release",id,{id,document_key:"doc"});
        archive.head=async()=>({size:42});
      }
      let reads=0;
      archive.get=async key=>{
        if (route!=="manifest" && key.startsWith("generations/")) return get(key);
        return {async [route==="document" ? "arrayBuffer" : "json"](){
          reads++;
          if (code==="CATALOG_UNAVAILABLE") throw new SyntaxError("private stored JSON");
          throw new TypeError("private R2 transport details");
        }};
      };
      const response=await worker.fetch(new Request("https://api.test"+paths[route]),f.env);
      assert.equal(reads,1);
      assert.equal(response.status,503);
      assert.equal(response.headers.get("Cache-Control"),"no-store");
      const data=await response.json();
      assert.equal(data.code,code);
      assert.equal(warn.mock.calls.at(-1).arguments[0].catalog_failure,code);
      assert.doesNotMatch(JSON.stringify([data,warn.mock.calls.map(c=>c.arguments)]),/private/);
    });
  }
}

test("snapshot responses pass the R2 body stream through without decoding it",async t=>{
  const f=d1Fixture();t.after(()=>f.sqlite.close());
  const body=new Response(f.old.bodies["sources.json"]).body;
  const get=f.env.ARCHIVE.get;
  f.env.ARCHIVE.get=async key=>key.startsWith("objects/") ? {body} : get(key);
  const response=await worker.fetch(new Request(
    `https://api.test/catalog/data/snapshots/${f.old.manifest.generation}/sources.json`),f.env);
  assert.equal(response.status,200);
  assert.equal(response.body,body);
  assert.equal(await response.text(),f.old.bodies["sources.json"]);
});

test("malformed caller JSON remains a bad request without echoing input",async t=>{
  const f=d1Fixture();t.after(()=>f.sqlite.close());
  for (const request of [new Request("https://api.test/graphql?variables=private"),
    new Request("https://api.test/graphql",{method:"POST",headers:{"Content-Type":"application/json"},body:"private"})]) {
    const response=await worker.fetch(request,f.env);
    assert.equal(response.status,400);
    assert.doesNotMatch(await response.text(),/private/);
  }
});

test("an overloaded subscription pauses without losing its cursor, then resumes",async t=>{
  t.mock.timers.enable({apis:["Date"],now:10000});
  let attempts=0;
  const state={id:"demo",initialized:true}, ws={deserializeAttachment:()=>state,send(){}};
  let ops={one:{payload:{query:"subscription {source {id}}"},cursor:"current",token:"a",live:true}};
  const env={SUBSCRIPTIONS:{idFromName:x=>x,get:()=>({fetch:async(_,init)=>{
    assert.equal(JSON.parse(init.body).cursor,"current");
    if (++attempts===1) return Response.json({error:"busy",code:"D1_OVERLOADED"},{status:503});
    return Response.json({data:{},extensions:{registryStream:{empty:false,cursor:"next"}}});
  }})}};
  const socket=new CatalogSubscriptions({getWebSockets:()=>[ws],storage:{get:async()=>structuredClone(ops),
    put:async(_,next)=>{ops=next;},setAlarm:async()=>{}}},env);
  await socket.alarm();await socket.alarm();
  assert.equal(ops.one?.cursor,"current");assert.equal(attempts,1);
  t.mock.timers.tick(10000);await socket.alarm();
  assert.equal(attempts,2);assert.equal(ops.one.cursor,"next");
});

test("subscription retry waits for the later of capped evaluator advice and jittered backoff",async t=>{
  t.mock.timers.enable({apis:["Date"],now:10000});
  t.mock.method(Math,"random",()=>0.5);
  const state={id:"demo",initialized:true}, ws={deserializeAttachment:()=>state,send(){}};
  let ops={one:{payload:{query:"subscription {source {id}}"},token:"a",live:true}}, attempts=0;
  const env={SUBSCRIPTIONS:{idFromName:x=>x,get:()=>({fetch:async()=>{
    const retryAfter=[11,120,1][attempts++];
    return Response.json({code:"D1_OVERLOADED",retryAfter},{status:503});
  }})}};
  const socket=new CatalogSubscriptions({getWebSockets:()=>[ws],storage:{get:async()=>structuredClone(ops),
    put:async(_,next)=>{ops=next;},setAlarm:async()=>{}}},env);
  for (const [i,delay] of [11000,60000,8500].entries()) {
    await socket.alarm();
    assert.equal(ops.one.retryAt,Date.now()+delay);
    t.mock.timers.tick(delay-1);await socket.alarm();assert.equal(attempts,i+1);
    t.mock.timers.tick(1);
  }
});

test("D1 pressure returns safe retry advice on strict routes, never a stale health check",async t=>{
  const f=d1Fixture();t.after(()=>f.sqlite.close());
  const failed=async()=>{throw Object.assign(Error("D1_ERROR: Database is overloaded. private"),{code:7429});};
  f.env.DB.prepare=()=>({first:failed,all:failed});
  const res=await worker.fetch(new Request("https://api.test/health"),f.env);
  assert.equal(res.status,503);
  const data=await res.json();assert.equal(data.code,"D1_OVERLOADED");
  assert.doesNotMatch(JSON.stringify(data),/private/);
  assert.match(res.headers.get("Retry-After"),/^[1-9]\d*$/);
  assert.equal(res.headers.get("Cache-Control"),"no-store");
});

test("D1 overload inside a GraphQL field keeps retry guidance",async t=>{
  const f=d1Fixture();t.after(()=>f.sqlite.close());
  const prepare=f.env.DB.prepare;
  let calls=0;
  f.env.DB.prepare=sql=>{
    const statement=prepare(sql);
    if (!sql.includes("catalog_state")) statement.all=statement.first=async()=>{
      calls++;throw Object.assign(Error("unavailable"),{code:7429});
    };
    return statement;
  };
  const response=await worker.fetch(new Request("https://api.test/graphql",{method:"POST",
    headers:{"Content-Type":"application/json"},body:JSON.stringify({query:"{bundle(limit:1){id}}"})}),f.env);
  assert.ok(calls>0);
  assert.equal(response.status,503);
  assert.equal((await response.json()).code,"D1_OVERLOADED");
});

test("sustained overload terminates a live operation after bounded retries",async t=>{
  t.mock.timers.enable({apis:["Date"],now:10000});
  const state={id:"demo",initialized:true,protocol:"graphql-transport-ws"}, sent=[];
  const ws={deserializeAttachment:()=>state,send:value=>sent.push(JSON.parse(value))};
  let attempts=0, ops={one:{payload:{query:"subscription {source {id}}"},token:"a",live:true}};
  const env={SUBSCRIPTIONS:{idFromName:x=>x,get:()=>({fetch:async()=>{
    attempts++;return Response.json({error:"busy",code:"D1_OVERLOADED"},{status:503});
  }})}};
  const socket=new CatalogSubscriptions({getWebSockets:()=>[ws],storage:{get:async()=>structuredClone(ops),
    put:async(_,next)=>{ops=next;},setAlarm:async()=>{}}},env);
  for(let i=0;i<8;i++){await socket.alarm();t.mock.timers.tick(20000);}
  assert.equal(attempts,5);assert.deepEqual(ops,{});
  assert.equal(sent.filter(m=>m.type==="error").length,1);
});
