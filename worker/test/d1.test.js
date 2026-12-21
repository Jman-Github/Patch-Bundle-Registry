import test from "node:test";
import assert from "node:assert/strict";
import worker from "../src/index.js";
import {d1Fixture} from "./d1-fixture.js";
import {ApiCatalog} from "../../shared/api-catalog.js";

test("The browser normalizes versioned API summaries, history, and details", async () => {
  const catalog = new ApiCatalog("https://api.test");
  catalog.manifest = {generation:"a".repeat(24)};
  const item = {id:"b".repeat(24),bundle_type:"Morphe:v2"};
  catalog.fetcher = async url => Response.json(url.includes("/catalog/") ? {data:[item]} : item,
    {headers:{"X-Catalog-Generation":catalog.manifest.generation}});
  assert.equal((await catalog.bundles())[0].bundle_type,"Morphe:V1");
  assert.equal((await catalog.historyBundles("https://github.com/team/patches"))[0].bundle_type,"Morphe:V1");
  assert.equal((await catalog.file("bundles/"+item.id+".json")).bundle_type,"Morphe:V1");
});

test("The changelog index reads historical releases without loading full notes", async () => {
  const catalog = new ApiCatalog("https://api.test");
  catalog.manifest = {files: {"changelogs.json": {}}};
  const source = {id:"source", url:"https://github.com/team/patches", enabled:true};
  const files = [];
  catalog.file = async name => {
    files.push(name);
    if (name === "sources.json") return [source,{id:"disabled",enabled:false}];
    assert.equal(name,"changelogs.json");
    return {columns:["id","source_id","version","bundle_type"],rows:[
      ["new","source","v2","Morphe:V1"],["old","source","v1","Morphe:V1"],
      ["disabled","disabled","v1","Morphe:V1"]
    ]};
  };
  const [rows, concurrent] = await Promise.all([catalog.changelogBundles(),catalog.changelogBundles()]);
  assert.deepEqual(rows.map(row=>row.id),["new","old"]);
  assert.equal(rows[1].source,source);
  assert.equal(rows,concurrent);
  assert.deepEqual(files,["changelogs.json","sources.json"]);
});

test("Older D1 snapshots include historical changelogs through the full bundle index", async () => {
  const catalog = new ApiCatalog("https://api.test");
  catalog.manifest = {files: {}};
  catalog.file = async name => {
    if (name === "sources.json") return [{id:"s",url:"https://github.com/a/b"}];
    assert.equal(name,"bundles.json");
    return [{id:"old",source_id:"s",description:"Older notes",is_latest:false},
      {id:"empty",source_id:"s",description:"  "},
      {id:"retired",source_id:"s",description:"Notes",availability:"unavailable"}];
  };
  assert.deepEqual((await catalog.changelogBundles()).map(row=>row.id),["old"]);
});

test("D1 REST and GraphQL page all 237 releases with identical metadata",async()=>{
  const fixture=d1Fixture(237);
  for (const order of ["asc","desc"]) {
    let cursor=null;
    const ids=[];
    do {
      const args="limit=37&order="+order+(cursor?"&after="+encodeURIComponent(cursor):"");
      const rest=await fixture.request("/history/releases?"+args);
      const graph=await fixture.graph(`{historical_releases(limit:37,order:"${order}"${cursor?',after:'+JSON.stringify(cursor):''}) {
        generation next_cursor data { id source_id source_url upstream_id name tag version
          is_prerelease draft published_at changelog release_notes assets raw_metadata
          availability binary_archived bundle_ids runtimes bundle_types }
      }}`);
      assert.equal(graph.errors,undefined,JSON.stringify(graph.errors));
      const selected=graph.data.historical_releases;
      assert.equal(selected.next_cursor,rest.next_cursor);
      for (let i=0;i<rest.data.length;i++)
        assert.deepEqual(selected.data[i],rest.data[i]);
      ids.push(...rest.data.map(row=>row.id));
      cursor=rest.next_cursor;
    } while(cursor);
    assert.equal(ids.length,237);assert.equal(new Set(ids).size,237);
  }
  const stable=await fixture.request("/history/releases?prerelease=false&limit=100");
  assert.ok(stable.data.every(row=>!row.is_prerelease));
  const id="0".repeat(24);
  const rest=await fixture.request("/history/releases/"+id);
  const graph=await fixture.graph(`{historical_release(id:"${id}"){id availability changelog assets}}`);
  assert.deepEqual(graph.data.historical_release,{
    id,availability:rest.availability,changelog:rest.changelog,assets:rest.assets});
});

test("Reused history rows respect the request budget and four read slots",async t=>{
  const f=d1Fixture();t.after(()=>f.sqlite.close());
  const {D1Catalog}=await import("../src/d1-catalog.js");
  for(let i=0;i<6;i++) {
    const id=String(i).padStart(24,"b");
    f.add("history_release",id,{id,document_key:id});
  }
  const catalog=await new D1Catalog(f.env).initialize();
  const {data}=await catalog.history();
  assert.equal(data.length,6);
  let active=0, peak=0, heads=0;
  f.env.ARCHIVE.head=async()=>{
    heads++;peak=Math.max(peak,++active);
    await new Promise(resolve=>setImmediate(resolve));
    active--;return {size:0};
  };
  const read=row=>catalog.historyDocument(row.id,{},row);
  const before=catalog.remainingQueries();
  await Promise.all([...data.slice(0,5),data[0]].map(read));
  assert.equal(peak,4);
  assert.equal(catalog.remainingQueries(),before-5);
  while(catalog.remainingQueries()>0) await catalog.db.prepare(`SELECT ${catalog.remainingQueries()}`).all();
  await read(data[0]);
  await assert.rejects(read(data[5]),/database budget/);
  assert.equal(heads,5);
});

for (const external of [false,true]) {
  test(`GraphQL reuses the ${external ? "R2" : "inline"} history row without exposing document keys`,async t=>{
    const f=d1Fixture();t.after(()=>f.sqlite.close());
    const id="b".repeat(24), row={id,name:"demo",...(external ? {document_key:"private-key"} : {})};
    f.add("history_release",id,row);
    const body=Buffer.from(external ? "stored release" : JSON.stringify(row));
    const archive=f.env.ARCHIVE, get=archive.get, ranges=[];
    let heads=0;
    archive.head=async key=>{heads++;assert.equal(key,"objects/private-key");return {size:body.length};};
    archive.get=async (key,options)=>{
      if (!options) return get(key);
      assert.equal(key,"objects/private-key");
      const {offset,length}=options.range;
      ranges.push([offset,length]);
      return {arrayBuffer:async()=>body.subarray(offset,offset+length)};
    };
    const fields=`id document(offset:1,limit:5){data next_offset total_bytes} full:document{data}`;
    for (const root of [`historical_release(id:"${id}"){${fields}}`,
      // A live root forces the inventory executor instead of the direct D1 plan.
      `historical_releases(limit:2){data{${fields}}} refresh_jobs(limit:1){id}`]) {
      f.queryLog.length=0;
      const result=await f.graph(`{${root}}`);
      assert.equal(result.errors,undefined);
      const item=result.data.historical_release ?? result.data.historical_releases.data[0];
      assert.deepEqual(item.document,{data:body.subarray(1,6).toString("base64"),next_offset:6,total_bytes:body.length});
      assert.equal(item.full.data,body.toString("base64"));
      assert.equal(f.queryLog.filter(sql=>sql.includes("catalog_records")).length,1);
    }
    assert.equal(heads,external ? 2 : 0);
    assert.deepEqual(ranges,external ? [[1,5],[0,65536],[1,5],[0,65536]] : []);
    assert.deepEqual(await f.request("/history/releases/"+id),{id,name:"demo"});
    assert.equal((await f.request(`/history/releases/${id}/document`)).data,body.toString("base64"));
  });
}

test("D1 Android discovery and package relations avoid catalog shard reads",async()=>{
  const f=d1Fixture();
  const query=`{bundle(where:{is_latest:{_eq:true},source:{enabled:{_eq:true}}},
    order_by:{id:asc},limit:10){id catalog_id version description source{url}
      patches(where:{patch_packages:{package:{name:{_eq:"com.video"}}}},limit:10){
        id name patch_packages{package{name version}}
      }
    } bundle_aggregate(where:{is_latest:{_eq:true}}){aggregate{count}}}`;
  const newResult=await f.graph(query);
  const response=await worker.fetch(new Request("https://api.test/graphql",{
    method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({query})
  }),f.old.env);
  assert.deepEqual(newResult,await response.json());
  assert.ok(f.queryLog.some(sql=>sql.includes("EXISTS")));
  assert.deepEqual(f.reads,["generations/test.json"]);
});

test("D1 history cursor pins generation and staging rows cannot leak",async()=>{
  const f=d1Fixture(120);
  const first=await f.request("/history/releases?limit=100");
  f.add("history_release","future",{id:"future",published_at:"2026"},2);
  assert.equal((await f.request("/history/releases?limit=100&after="+encodeURIComponent(first.next_cursor))).data.length,20);
  f.sqlite.prepare("INSERT INTO catalog_generations VALUES(2,?,'generations/test.json','ready','now')")
    .run("e".repeat(24));
  f.sqlite.exec("UPDATE catalog_state SET active_seq=2");
  const response=await worker.fetch(new Request("https://api.test/history/releases?after="+
    encodeURIComponent(first.next_cursor)),f.env);
  assert.equal(response.status,503); // deliberately mismatched R2 manifest is rejected
});

test("D1 count windows, retired relationships and app history keep equivalent coverage",async()=>{
  const f=d1Fixture();
  const counts=await f.graph('{bundle_aggregate(limit:1){aggregate{count(columns:[source_fk],distinct:true)} nodes{id}}}');
  assert.equal(counts.errors,undefined,JSON.stringify(counts));
  assert.equal(counts.data.bundle_aggregate.aggregate.count,1);
  f.sqlite.exec("UPDATE catalog_records SET data=json_set(data,'$.enabled',json('false')) WHERE kind='source'");
  assert.equal((await f.graph("{bundle{ id }}")).data.bundle.length,0);
  const archived=await f.graph('{historical_patches(limit:100){id bundle{catalog_id} patch_packages{package{name version}}}}');
  assert.equal(archived.errors,undefined,JSON.stringify(archived));
  assert.equal(archived.data.historical_patches.length,2);
  assert.equal(archived.data.historical_patches[0].patch_packages.length,2);
  const mixed=await f.graph('{source(where:{url:{_regex:"github"}}){id} historical_patches(limit:1){id bundle{catalog_id} patch_packages{package{name}}}}');
  assert.equal(mixed.errors,undefined,JSON.stringify(mixed));
  assert.equal(mixed.data.historical_patches[0].patch_packages.length,2);
  f.add("app","com.video",{package_name:"com.video",app_name:"Video"});
  const rest=await f.request("/history/apps");
  const graph=await f.graph("{historical_apps(limit:100)}");
  assert.deepEqual(graph.data.historical_apps,rest.data);
  f.sqlite.close();
});

test("API frontend pages source history once and loads details on demand",async()=>{
  const {ApiCatalog}=await import("../../shared/api-catalog.js");
  const original=globalThis.fetch;
  const calls=[];
  globalThis.fetch=async input=>{
    const url=new URL(input);calls.push(url);
    if(url.pathname.endsWith("/manifest.json")) return Response.json({schema_version:1,generation:"d".repeat(24),snapshot:"snapshots/"+"d".repeat(24),files:{}});
    if(url.pathname==="/catalog/bundles") {
      const offset=Number(url.searchParams.get("offset"));
      const count=url.searchParams.has("source")?237:2;
      return Response.json({data:Array.from({length:Math.min(100,count-offset)},(_,i)=>({id:String(offset+i)}))});
    }
    throw new Error("Unexpected eager fetch: "+url);
  };
  try {
    const api=await new ApiCatalog("https://api.test").initialize();
    assert.equal((await api.bundles()).length,2);
    const [a,b]=await Promise.all([api.historyBundles("https://github.com/owner/repo"),api.historyBundles("https://github.com/owner/repo")]);
    assert.equal(a.length,237);assert.deepEqual(a,b);
    await api.historyBundles("https://github.com/owner/repo");
    assert.equal(calls.filter(url=>url.searchParams.has("source")).length,3);
  } finally {globalThis.fetch=original;}
});


test("D1 keeps REST source aliases, case-insensitive imports, patch links and bundle app details",async()=>{
  const f=d1Fixture();
  const {createHash}=await import("node:crypto");
  const put=(name,value)=>{
    const body=JSON.stringify(value),digest=createHash("sha256").update(body).digest("hex");
    f.old.bodies[name]=body;
    const metadata={bytes:Buffer.byteLength(body),sha256:digest};
    f.old.manifest.files[name]=metadata;
    f.objects.set("objects/"+digest,body);
    const document=JSON.parse(f.objects.get("generations/test.json"));
    document.files[name]=digest;document.manifest.files[name]=metadata;
    f.objects.set("generations/test.json",JSON.stringify(document));
  };
  const sources=JSON.parse(f.old.bodies["sources.json"]);
  sources[0].url="https://github.com/Owner/Repo";
  put("sources.json",sources);
  f.sqlite.prepare("UPDATE catalog_records SET data=json_set(data,'$.url',?) WHERE kind='source'")
    .run(sources[0].url);
  put("bundle-apps/"+f.old.bundle.id+".json",[{package_name:"com.video",app_name:"Video",versions:["1.0"],patch_count:1}]);
  function contains(actual,expected) {
    if(expected && typeof expected==="object") {
      for(const key of Object.keys(expected)) {assert.ok(Object.hasOwn(actual,key),"missing "+key);contains(actual[key],expected[key]);}
    } else assert.deepEqual(actual,expected);
  }
  for(const path of ["/bundles?source=demo","/bundles?source_url=https://github.com/owner/repo",
    "/sources?source_url=https://github.com/owner/repo",
    "/bundles/"+f.old.bundle.id,"/patches?bundle_id="+f.old.bundle.id,
    "/api/v3/bundle?source_url=https://github.com/owner/repo&version=latest&channel=stable"]) {
    const response=await worker.fetch(new Request("https://api.test"+path),f.old.env);
    const old=await response.json();
    assert.equal(response.status,200,JSON.stringify(old));
    contains(await f.request(path),old);
  }
  f.sqlite.close();
});


test("Historical publication ordering compares instants and retains original timezone spelling",async()=>{
  const f=d1Fixture();
  const early="1".repeat(24),late="2".repeat(24);
  for(const [id,date] of [[early,"2026-01-01T01:00:00+02:00"],[late,"2025-12-31T23:30:00Z"]])
    f.add("history_release",id,{id,source_id:"s1",source_url:"https://github.com/owner/repo",
      is_prerelease:false,draft:false,availability:"available",binary_archived:false,
      published_at:date,bundle_ids:[],runtimes:[],bundle_types:[]});
  const first=await f.request("/history/releases?limit=1");
  assert.equal(first.data[0].id,early);
  assert.equal(first.data[0].published_at,"2026-01-01T01:00:00+02:00");
  const second=await f.request("/history/releases?limit=1&after="+encodeURIComponent(first.next_cursor));
  assert.equal(second.data[0].id,late);assert.equal(second.next_cursor,null);
  const graph=await f.graph('{historical_releases(from:"2025-12-31T23:15:00Z"){data{id published_at}}}');
  assert.deepEqual(graph.data.historical_releases.data,[{id:late,published_at:"2025-12-31T23:30:00Z"}]);
  f.sqlite.close();
});


test("Entity history pagination rejects generation changes in both protocols",async()=>{
  const f=d1Fixture();
  const generation=f.old.manifest.generation;
  const first=await f.request("/history/patches?limit=1");
  assert.equal(first.generation,generation);
  const next="e".repeat(24);
  const document=JSON.parse(f.objects.get("generations/test.json"));
  document.manifest.generation=next;
  f.objects.set("generations/test.json",JSON.stringify(document));
  f.sqlite.prepare("UPDATE catalog_generations SET generation=?").run(next);
  const rest=await worker.fetch(new Request("https://api.test/history/patches?generation="+generation),f.env);
  assert.equal(rest.status,409);
  const graph=await f.graph('{catalog_generation historical_patches(generation:"'+generation+'"){id}}');
  assert.ok(graph.errors.some(row=>row.message.includes("Catalog changed")));
  f.sqlite.close();
});

test("Operator verifier traverses complete REST/GraphQL release and entity histories",async()=>{
  const {verifyHistoryApi}=await import("../../scripts/verify_history_api.mjs");
  const f=d1Fixture(237);
  const result=await verifyHistoryApi("https://api.test",null,(url,options)=>
    worker.fetch(new Request(url,options),f.env));
  assert.equal(result.releases,237);
  assert.equal(result.prereleases,118);
  assert.equal(result.entities.patches,2);
  assert.equal(result.entities["patch-packages"],4);
  f.sqlite.close();
});


test("Operator verification reduces oversized REST and GraphQL pages without losing history",async()=>{
  const {verifyHistoryApi}=await import("../../scripts/verify_history_api.mjs");
  const f=d1Fixture(237);
  let restRetries=0,graphRetries=0;
  const result=await verifyHistoryApi("https://api.test",null,(url,options)=>{
    const path=new URL(url);
    if(path.pathname.startsWith("/history/") && Number(path.searchParams.get("limit"))>13) {
      restRetries++;return Response.json({error:"Response too large"},{status:422});
    }
    if(path.pathname==="/graphql" && JSON.parse(options.body).variables.limit>6) {
      graphRetries++;return Response.json({error:"Response too large"},{status:422});
    }
    return worker.fetch(new Request(url,options),f.env);
  });
  assert.equal(result.releases,237);
  assert.equal(result.entities.patches,2);
  assert.ok(restRetries>0);assert.ok(graphRetries>0);
  f.sqlite.close();
});

test("Frontend reduces oversized history pages and retains every version",async()=>{
  const {ApiCatalog}=await import("../../shared/api-catalog.js");
  const original=globalThis.fetch;let retries=0;
  globalThis.fetch=async input=>{
    const url=new URL(input),limit=Number(url.searchParams.get("limit"));
    if(limit>25) {retries++;return Response.json({error:"Response too large"},{status:422});}
    const offset=Number(url.searchParams.get("offset"));
    return Response.json({data:Array.from({length:Math.min(limit,237-offset)},
      (_,i)=>({id:String(offset+i)}))});
  };
  try {
    const api=new ApiCatalog("https://api.test");
    api.manifest={generation:"d".repeat(24)};
    const rows=await api.historyBundles("https://github.com/owner/repo");
    assert.equal(rows.length,237);
    assert.equal(new Set(rows.map(row=>row.id)).size,237);
    assert.equal(retries,2);
  } finally {globalThis.fetch=original;}
});

test("D1 bundle detail hides disabled sources while history stays available",async()=>{
  const f=d1Fixture();
  f.sqlite.exec("UPDATE catalog_records SET data=json_set(data,'$.enabled',json('false')) WHERE kind='source'");
  for(const prefix of ["","/api/v1"]) {
    const response=await worker.fetch(new Request("https://api.test"+prefix+"/bundles/"+f.old.bundle.id),f.env);
    assert.equal(response.status,404);
  }
  const history=await f.request("/history/bundles?limit=100");
  assert.ok(history.data.some(row=>row.id===f.old.bundle.id));
  f.sqlite.close();
});

test("D1 falls back before combined filters exceed its parameter limit",async()=>{
  const f=d1Fixture();
  const ids=Array.from({length:60},(_,i)=>i+1).join(",");
  const query="{bundle(where:{_and:[{id:{_in:["+ids+"]}},{source_fk:{_in:["+ids+"]}}]}){id}}";
  const response=await worker.fetch(new Request("https://api.test/graphql",{
    method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({query})
  }),f.old.env);
  const expected=await response.json();
  assert.equal(expected.errors,undefined);
  assert.deepEqual(await f.graph(query),expected);
  f.sqlite.close();
});

test("API patch pagination flags a changed generation for automatic recovery",async()=>{
  const {ApiCatalog}=await import("../../shared/api-catalog.js");
  const original=globalThis.fetch;
  globalThis.fetch=async()=>Response.json({error:"Catalog changed"},{status:409});
  try {
    const api=new ApiCatalog("https://api.test");
    api.manifest={generation:"d".repeat(24)};
    await assert.rejects(api.patchRows({bundle_id:"a".repeat(24)}),
      error=>error.status===409 && error.generationUnavailable===true);
  } finally {globalThis.fetch=original;}
});

test("API bootstrap restores remembered source history without fetching unrelated histories",async()=>{
  const {ApiCatalog}=await import("../../shared/api-catalog.js");
  const original=globalThis.fetch,calls=[];
  globalThis.fetch=async input=>{
    const url=new URL(input);calls.push(url);
    assert.equal(url.pathname,"/catalog/bundles");
    return Response.json({data:url.searchParams.has("source")?
      [{id:"new",version:"v2"},{id:"old",version:"v1"}]:[{id:"new",version:"v2"}]});
  };
  try {
    const api=new ApiCatalog("https://api.test");
    api.manifest={generation:"d".repeat(24)};
    const source="https://github.com/owner/repo";
    const rows=await api.bundles({sources:[source,source]});
    assert.deepEqual(rows.map(row=>row.version),["v2","v1"]);
    assert.equal(calls.length,2);
    assert.equal(calls[1].searchParams.get("source"),source);
    await api.bundles({sources:[source]});
    assert.equal(calls.length,2);
  } finally {globalThis.fetch=original;}
});

test("Historical source filters index both optional patch metadata and empty lookups",async t=>{
  const f=d1Fixture();
  t.after(()=>f.sqlite.close());
  // Fallback patch metadata can retain fields beyond the public GraphQL schema.
  f.sqlite.exec("UPDATE catalog_records SET data=json_set(data,'$.source_fk',1) " +
    "WHERE kind='patch' AND json_extract(data,'$.id')=1");
  const matched=await f.request("/history/patches?source_fk=1");
  assert.equal(matched.total,1);
  assert.deepEqual(matched.data.map(row=>[row.legacy_id,row.source_fk]),[[1,1]]);
  for(const [path,kind] of [["patches","patch"],["patch-packages","patch_package"],["packages","package"],["apps","app"]]) {
    f.queryLog.length=0;
    const page=await f.request(`/history/${path}?source_fk=2&limit=3&offset=10`);
    assert.deepEqual(page,{generation:f.old.manifest.generation,data:[],total:0,limit:3,offset:10});
    const queries=f.queryLog.filter(sql=>sql.includes("source_fk"));
    assert.equal(queries.length,2,kind);
    for(const sql of queries) {
      const params=sql.includes("OFFSET") ? [kind,2,3,10] : [kind,2];
      const plan=f.sqlite.prepare("EXPLAIN QUERY PLAN "+sql).all(...params);
      assert.ok(plan.some(row=>row.detail.includes("catalog_source_fk_sparse")),kind);
    }
  }
  assert.equal((await f.request("/history/bundles?source_fk=1")).total,2);
  for(const [params,status] of [["generation=stale",409],["offset=-1",400],["limit=0",400],["patch_fk=x",400]]) {
    const url="https://api.test/history/patch-packages?source_fk=1&"+params;
    assert.equal((await worker.fetch(new Request(url),f.env)).status,status,params);
  }
});

test("Historical entity filters reject malformed numeric values",async()=>{
  const f=d1Fixture();
  for(const [path,message] of [["/history/patches?patch_fk=abc","patch_fk"],
    ["/history/bundles?source_fk=-2","source_fk"],["/history/packages?package_fk=1.5","package_fk"],
    ["/history/patch-packages?patch_fk=","patch_fk"]]) {
    const response=await worker.fetch(new Request("https://api.test"+path),f.env);
    assert.equal(response.status,400,path);
    assert.match((await response.json()).error,new RegExp("Invalid "+message+" filter"));
  }
  const valid=await worker.fetch(new Request("https://api.test/history/patches?bundle_fk=1"),f.env);
  assert.equal(valid.status,200,await valid.clone().text());
  f.sqlite.close();
});

test("Transient catalog detail failures can retry instead of sticking to the session",async()=>{
  const {ApiCatalog}=await import("../../shared/api-catalog.js");
  const original=globalThis.fetch;
  const id="a".repeat(24);
  let details=0;
  globalThis.fetch=async input=>{
    const url=new URL(input);
    if(url.pathname.endsWith("/manifest.json"))
      return Response.json({schema_version:1,generation:"d".repeat(24),
        snapshot:"snapshots/"+"d".repeat(24),files:{}});
    assert.equal(url.pathname,"/bundles/"+id);
    details++;
    if(details<=3) return Response.json({error:"Temporary failure"},{status:503});
    return Response.json({id,description:"Release notes"},
      {headers:{"X-Catalog-Generation":"d".repeat(24)}});
  };
  try {
    const api=await new ApiCatalog("https://api.test").initialize();
    await assert.rejects(api.file("bundles/"+id+".json"),error=>error.status===503 && !error.generationUnavailable);
    const detail=await api.file("bundles/"+id+".json");
    assert.equal(detail.description,"Release notes");
    assert.equal(details,4);
  } finally {globalThis.fetch=original;}
});

test("D1 catalog file reads retry after a transient archive failure",async()=>{
  const f=d1Fixture();
  const {D1Catalog}=await import("../src/d1-catalog.js");
  const catalog=await new D1Catalog(f.env).initialize();
  const name=Object.keys(catalog.manifest.files)[0];
  const key="objects/"+catalog.document.files[name];
  const original=f.env.ARCHIVE.get.bind(f.env.ARCHIVE);
  let reads=0;
  f.env.ARCHIVE.get=async requested=>{
    if(requested===key && (reads+=1)===1) return null;
    return original(requested);
  };
  await assert.rejects(catalog.file(name),/Catalog object unavailable/);
  assert.deepEqual(await catalog.file(name),JSON.parse(f.objects.get(key)));
  assert.equal(reads,2);
  f.sqlite.close();
});

test("Operator verifier retries temporary failures on the same REST and GraphQL page",async()=>{
  const {verifyHistoryApi}=await import("../../scripts/verify_history_api.mjs");
  const f=d1Fixture(30),waits=[],logs=[],failures=new Map(),retried=[];
  const result=await verifyHistoryApi("https://api.test",null,async(url,options)=>{
    const parsed=new URL(url),body=options?.body && JSON.parse(options.body);
    const rest=parsed.pathname==="/history/releases" && parsed.searchParams.has("after");
    const graph=parsed.pathname==="/graphql" && body.query.includes("historical_patches(");
    if(rest || graph) {
      const key=JSON.stringify([url,options?.body]),attempt=failures.get(key)??0;
      failures.set(key,attempt+1);
      if(attempt===0) {
        retried.push(key);
        return Response.json({error:"Temporary upstream failure"},{status:rest?429:503,
          headers:{"Retry-After":"2"}});
      }
    }
    return worker.fetch(new Request(url,options),f.env);
  },null,{wait:async delay=>waits.push(delay),log:message=>logs.push(message)});
  assert.equal(result.releases,30);
  assert.equal(result.entities.patches,2);
  assert.equal(retried.length,2);
  assert.deepEqual(waits,[2000,2000]);
  assert.ok(retried.every(key=>failures.get(key)===2));
  assert.ok(logs.some(line=>line.includes("patches offset=0 limit=25")));
  f.sqlite.close();
});

test("Operator verifier bounds retries and reports the failed entity page",async()=>{
  const {verifyHistoryApi}=await import("../../scripts/verify_history_api.mjs");
  const f=d1Fixture(),waits=[];
  let failures=0;
  try {
    await assert.rejects(verifyHistoryApi("https://api.test",null,(url,options)=>{
      if(new URL(url).pathname==="/graphql" &&
          JSON.parse(options.body).query.includes("historical_patches(")) {
        failures++;
        return Response.json({error:"D1 unavailable"},{status:503});
      }
      return worker.fetch(new Request(url,options),f.env);
    },null,{wait:async delay=>waits.push(delay),log:()=>{}}),
    /HTTP 503 at \/graphql \(patches offset=0 limit=25\): D1 unavailable/);
    assert.equal(failures,4);
    assert.deepEqual(waits,[1000,2000,4000]);
  } finally {f.sqlite.close();}
});

test("Operator verifier never retries permanent HTTP errors",async()=>{
  const {verifyHistoryApi}=await import("../../scripts/verify_history_api.mjs");
  let calls=0;
  await assert.rejects(verifyHistoryApi("https://api.test",null,()=>{
    calls++;
    return Response.json({error:"Wrong API route"},{status:404});
  },null,{wait:async()=>assert.fail("Permanent errors must not retry"),log:()=>{}}),/HTTP 404/);
  assert.equal(calls,1);
});

test("Operator verifier honors HTTP-date Retry-After without retrying early",async()=>{
  const {verifyHistoryApi}=await import("../../scripts/verify_history_api.mjs");
  const deadline=new Date(Math.ceil(Date.now()/1000)*1000+60000).toUTCString();
  let calls=0;
  await assert.rejects(verifyHistoryApi("https://api.test",null,()=>{
    calls++;
    return Response.json({error:"Cooling down"},{status:503,headers:{"Retry-After":deadline}});
  },null,{wait:async delay=>{
    assert.ok(delay>0);
    assert.ok(Date.now()+delay>=Date.parse(deadline));
    throw new Error("Observed server-requested delay");
  },log:()=>{}}),/Observed server-requested delay/);
  assert.equal(calls,1);
});

for(const phase of ["connect","body","timeout"])test("Operator verifier retries temporary network failures during "+phase,async()=>{
  const {verifyHistoryApi}=await import("../../scripts/verify_history_api.mjs");
  const f=d1Fixture(),waits=[],attempts=[];
  try {
    const result=await verifyHistoryApi("https://api.test",null,(url,options)=>{
      if(new URL(url).pathname==="/graphql" &&
          JSON.parse(options.body).query.includes("historical_patches(")) {
        attempts.push(options.body);
        if(attempts.length===1) {
          const error=phase==="timeout"?new DOMException("Request timed out","TimeoutError"):
            new TypeError("fetch failed",{cause:Object.assign(new Error("reset"),{code:"ECONNRESET"})});
          if(phase!=="body")throw error;
          return {ok:true,json:async()=>{throw error;}};
        }
      }
      return worker.fetch(new Request(url,options),f.env);
    },null,{wait:async delay=>waits.push(delay),log:()=>{}});
    assert.equal(result.entities.patches,2);
    assert.equal(attempts.length,2);
    assert.equal(attempts[0],attempts[1]);
    assert.deepEqual(waits,[1000]);
  } finally {f.sqlite.close();}
});

test("Operator verifier bounds network retries and preserves page context",async()=>{
  const {verifyHistoryApi}=await import("../../scripts/verify_history_api.mjs");
  let calls=0;
  await assert.rejects(verifyHistoryApi("https://api.test",null,()=>{
    calls++;
    throw new TypeError("fetch failed",{cause:Object.assign(new Error("reset"),{code:"ECONNRESET"})});
  },null,{wait:async()=>{},log:()=>{}}),/request failed at \/history\/releases .*ECONNRESET/);
  assert.equal(calls,4);
});

test("Operator verifier does not retry certificate failures",async()=>{
  const {verifyHistoryApi}=await import("../../scripts/verify_history_api.mjs");
  let calls=0;
  await assert.rejects(verifyHistoryApi("https://api.test",null,()=>{
    calls++;
    throw new TypeError("fetch failed",{cause:{code:"ERR_TLS_CERT_ALTNAME_INVALID"}});
  },null,{wait:async()=>assert.fail("Certificate failures must not retry"),log:()=>{}}),/ERR_TLS_CERT_ALTNAME_INVALID/);
  assert.equal(calls,1);
});

test("API smoke samples first middle and last pages with explicit partial coverage",async()=>{
  const {verifyHistoryApi}=await import("../../scripts/verify_history_api.mjs");
  const f=d1Fixture(237),offsets=[];
  const template=JSON.parse(f.sqlite.prepare("SELECT data FROM catalog_records WHERE kind='patch' LIMIT 1").get().data);
  for(let i=0;i<237;i++) {
    const id=(i+1000).toString(16).padStart(24,"0");
    f.add("patch",id,{...template,id:i+1000,catalog_id:id});
  }
  try {
    const result=await verifyHistoryApi("https://api.test",null,(url,options)=>{
      const parsed=new URL(url);
      if(parsed.pathname==="/history/patches")offsets.push(Number(parsed.searchParams.get("offset")));
      return worker.fetch(new Request(url,options),f.env);
    },null,{mode:"smoke",log:()=>{}});
    assert.equal(result.mode,"smoke");assert.equal(result.coverage,"sampled");
    assert.equal(result.releases,50);assert.equal(result.releases_complete,false);
    assert.deepEqual(offsets,[0,100,225]);
    assert.equal(result.entities.patches,239);
    assert.equal(result.entity_rows_checked.patches,64);
    assert.ok(result.requests<50);
  } finally {f.sqlite.close();}
});

for(const [protocol,threshold] of [["REST",100],["REST",200],["GraphQL",100],["GraphQL",200]])
test("API smoke retains the final rows after "+protocol+" page resizing at "+threshold,async()=>{
  const {verifyHistoryApi}=await import("../../scripts/verify_history_api.mjs");
  const f=d1Fixture(),pages=[];
  const template=JSON.parse(f.sqlite.prepare("SELECT data FROM catalog_records WHERE kind='patch' LIMIT 1").get().data);
  for(let i=0;i<237;i++) {
    const id=(i+1000).toString(16).padStart(24,"0");
    f.add("patch",id,{...template,id:i+1000,catalog_id:id});
  }
  try {
    const result=await verifyHistoryApi("https://api.test",null,(url,options)=>{
      const parsed=new URL(url),offset=Number(parsed.searchParams.get("offset"));
      if(parsed.pathname==="/history/patches") {
        const limit=Number(parsed.searchParams.get("limit"));
        pages.push({offset,limit});
        if(protocol==="REST" && offset>=threshold && limit>13)
          return Response.json({error:"Response too large"},{status:422});
      }
      if(protocol==="GraphQL" && options?.body) {
        const {query,variables}=JSON.parse(options.body);
        if(query.includes("historical_patches(") && variables.offset>=threshold && variables.limit>13)
          return Response.json({error:"Response too large"},{status:422});
      }
      return worker.fetch(new Request(url,options),f.env);
    },null,{mode:"smoke",log:()=>{}});
    const expected=threshold===100?[{offset:0,limit:25},{offset:100,limit:25},
      {offset:100,limit:13},{offset:234,limit:13}]:[{offset:0,limit:25},{offset:100,limit:25},
      {offset:225,limit:25},{offset:234,limit:13}];
    assert.deepEqual(pages,expected);
    assert.equal(result.entity_rows_checked.patches,threshold===100?43:55);
  } finally {f.sqlite.close();}
});


test("large D1 manifest bootstraps the website while query responses stay bounded",async()=>{
  const f=d1Fixture(2);
  try {
    const document=JSON.parse(f.objects.get("generations/test.json"));
    for(let i=0;i<20000;i++) document.manifest.files["bundle-apps/"+i.toString(16).padStart(24,"0")+".json"]={
      bytes:1234,sha256:"a".repeat(64)
    };
    assert.ok(Buffer.byteLength(JSON.stringify(document.manifest))>2*1024*1024);
    f.objects.set("generations/test.json",JSON.stringify(document));
    const origin="https://patch-bundles.jmancentral.com";
    f.env.CORS_ORIGINS=origin;
    const url="https://api.test/catalog/data/manifest.json";
    const response=await worker.fetch(new Request(url,{headers:{Origin:origin}}),f.env);
    assert.equal(response.status,200,await response.clone().text());
    assert.deepEqual(await response.json(),document.manifest);
    assert.equal(response.headers.get("Access-Control-Allow-Origin"),origin);
    assert.equal(response.headers.get("X-Catalog-Generation"),document.manifest.generation);
    assert.equal(response.headers.get("Cache-Control"),"public, max-age=60");
    const conditional=await worker.fetch(new Request(url,{headers:{Origin:origin,
      "If-None-Match":response.headers.get("ETag")}}),f.env);
    assert.equal(conditional.status,304);
    assert.equal(await conditional.text(),"");
    assert.equal(conditional.headers.get("Access-Control-Allow-Origin"),origin);
    assert.equal(conditional.headers.get("X-Catalog-Generation"),document.manifest.generation);
    const {ApiCatalog}=await import("../../shared/api-catalog.js");
    const originalFetch=globalThis.fetch;
    globalThis.fetch=(url,options)=>worker.fetch(new Request(url,options),f.env);
    try {
      const catalog=await new ApiCatalog("https://api.test").initialize();
      assert.equal(catalog.manifest.generation,document.manifest.generation);
      assert.ok((await catalog.bundles()).length>0);
      assert.ok((await catalog.apps()).length>0);
    } finally {globalThis.fetch=originalFetch;}
    f.sqlite.prepare("UPDATE catalog_records SET data=json_set(data,'$.changelog',?) WHERE kind='history_release'")
      .run("x".repeat(1100000));
    const oversized=await worker.fetch(new Request("https://api.test/history/releases?limit=2"),f.env);
    assert.equal(oversized.status,422);
    assert.match((await oversized.json()).error,/Response too large/);
  } finally {f.sqlite.close();}
});

test("REST counts only full or out-of-range D1 pages",async t=>{
  const f=d1Fixture();t.after(()=>f.sqlite.close());
  const catalog=`/catalog/bundles?generation=${f.old.manifest.generation}`;
  for (const [path,total,length,counts] of [
    ["/bundles?limit=2",2,2,1], ["/bundles?offset=3",2,0,1],
    ["/bundles?limit=10&limit=1",2,1,1], ["/history/packages?limit=1&limit=10",2,1,1],
    ["/history/packages?limit=1",2,1,1], ["/history/packages?offset=2",2,0,1],
    [catalog+"&limit=1",2,1,1], ["/sources",1,1,0], ["/releases?offset=1",2,1,0],
    ["/bundles?version=missing",0,0,0], ["/history/packages?offset=1",2,1,0],
    ["/history/sources",0,0,0], [catalog,2,2,0]
  ]) {
    f.queryLog.length=0;
    const page=await f.request(path);
    assert.deepEqual([page.total,page.data.length], [total,length],path);
    assert.equal(f.queryLog.filter(sql=>sql.startsWith("SELECT COUNT(*) AS n FROM (")).length,counts,path);
  }
});

test("Source browsing reads each page once and returns complete aliases",async t=>{
  const f=d1Fixture();t.after(()=>f.sqlite.close());
  const [source]=JSON.parse(f.old.bodies["sources.json"]);
  f.add("source","s2",{...source,id:2,catalog_id:"s2",repo:"z",aliases:["demo2","other"]});
  f.add("source","s3",{...source,id:3,catalog_id:"s3"},2);
  const page=await f.request("/sources?q=DEMO&sort=repo&order=desc&offset=1&limit=1");
  assert.equal(page.total,2);
  assert.deepEqual(page.data,[source]);
  assert.equal(f.queryLog.filter(sql=>sql.includes("FROM catalog_records")).length,1);
});

test("Source browsing keeps the alias lookup and filtered scan",async t=>{
  const f=d1Fixture();t.after(()=>f.sqlite.close());
  const [source]=JSON.parse(f.old.bodies["sources.json"]);
  f.add("source","s2",{...source,id:2,catalog_id:"s2",aliases:["other","second"]});
  const page=await f.request("/sources?source=other&q=second");
  assert.deepEqual(page.data,[{...source,id:"s2",legacy_id:2,aliases:["other","second"]}]);
  const reads=f.queryLog.filter(sql=>sql.includes("FROM catalog_records"));
  assert.equal(reads.filter(sql=>sql.includes("$.aliases")).length,1);
  assert.equal(reads.length,2);
});

test("Patch windows use only the visibility lookup without bundle filters",async t=>{
  const f=d1Fixture();t.after(()=>f.sqlite.close());
  const page=await f.request("/patches?bundle_id="+f.old.bundle.id+"&package=com.video");
  assert.deepEqual(page.data.map(row=>row.name),["Hide ads"]);
  const sql=f.queryLog.find(sql=>sql.includes("LIMIT 1001 OFFSET"));
  assert.equal(sql.match(/\.kind='bundle'/g).length,1);
});

test("Patch windows retain bundle restrictions, validation and visibility",async t=>{
  const f=d1Fixture();t.after(()=>f.sqlite.close());
  assert.equal((await f.request("/patches?channel=stable&source=demo")).total,1);
  for (const filter of ["channel=dev","source=missing","ecosystem=other","bundle_type=other"])
    assert.equal((await f.request("/patches?"+filter)).total,0,filter);
  for (const filter of ["channel=bad","page_cursor=-1"]) {
    const response=await worker.fetch(new Request("https://api.test/patches?"+filter),f.env);
    assert.equal(response.status,400,filter);
  }
  f.sqlite.exec(`UPDATE catalog_records SET data=json_set(data,'$.availability','unavailable') WHERE kind='bundle'`);
  assert.equal((await f.request("/patches")).total,0);
  f.sqlite.exec(`UPDATE catalog_records SET data=json_remove(data,'$.availability') WHERE kind='bundle';
    UPDATE catalog_records SET data=json_set(data,'$.enabled',0) WHERE kind='source'`);
  assert.equal((await f.request("/patches")).total,0);
});

test("Public bundle pages check enabled sources once and exclude disabled sources",async t=>{
  const f=d1Fixture();t.after(()=>f.sqlite.close());
  f.sqlite.exec(`UPDATE catalog_records SET data=json_set(data,'$.enabled',0) WHERE kind='source'`);
  for (const path of ["/bundles",`/catalog/bundles?generation=${f.old.manifest.generation}`]) {
    f.queryLog.length=0;
    assert.equal((await f.request(path)).total,0);
    const sql=f.queryLog.find(sql=>sql.includes("$.enabled"));
    assert.equal(sql.match(/\$\.enabled/g).length,1);
  }
  assert.equal((await f.request("/history/bundles")).total,2);
});

test("History size retries failed HEADs and shares by object, not release budget",async t=>{
  const f=d1Fixture();t.after(()=>f.sqlite.close());
  const {D1Catalog}=await import("../src/d1-catalog.js");
  for (const id of ["a".repeat(24),"b".repeat(24)]) f.add("history_release",id,{id,document_key:"shared"});
  const catalog=await new D1Catalog(f.env).initialize();
  const {data}=await catalog.history();
  const before=catalog.remainingQueries();
  let heads=0;
  f.env.ARCHIVE.head=async()=>{
    if (++heads===1) throw new Error("temporary");
    return {size:3};
  };
  const read=row=>catalog.historyDocument(row.id,{offset:3},row);
  await assert.rejects(read(data[0]),/temporary archive failure/);
  const pages=await Promise.all(data.map(read));
  assert.deepEqual(pages.map(page=>[page.total_bytes,page.data]),[[3,""],[3,""]]);
  assert.equal(heads,2);
  assert.equal(catalog.remainingQueries(),before-2);
});
