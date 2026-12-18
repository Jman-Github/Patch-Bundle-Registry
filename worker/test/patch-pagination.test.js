import test from "node:test";
import assert from "node:assert/strict";
import worker from "../src/index.js";
import {D1Catalog} from "../src/d1-catalog.js";
import {ApiCatalog} from "../../shared/api-catalog.js";
import {d1Fixture} from "./d1-fixture.js";

function largeBundle(count, descriptionBytes = 32000, patchBytes = 0) {
  const f = d1Fixture();
  const template = JSON.parse(f.old.bodies["patches/00000.json"])[0];
  f.sqlite.exec("DELETE FROM catalog_records WHERE kind='patch'");
  f.sqlite.prepare("UPDATE catalog_records SET data=json_set(data,'$.description',?,'$.patch_count',?) WHERE kind='bundle'")
    .run("x".repeat(descriptionBytes),count);
  for (let i=0;i<count;i++) {
    const id=f.old.bundle.id+":"+String(i).padStart(4,"0");
    f.add("patch",id,{...template,id:i+1,catalog_id:id,bundle_fk:f.old.bundle.legacy_id,name:"Patch "+i,
      description:"\u00e9".repeat(patchBytes),options:[{key:"setting",default:"value"}]});
  }
  return f;
}
const patchPath = f => "/catalog/patches?bundle_id="+f.old.bundle.id+
  "&generation="+f.old.manifest.generation;

test("Large bundle pages stay within the byte budget without losing patches or relationships",async()=>{
  const f=largeBundle(180);
  try {
    const ids=[],counts=[];
    let cursor=0;
    do {
      const response=await worker.fetch(new Request("https://api.test"+patchPath(f)+"&page_cursor="+cursor),f.env);
      assert.equal(response.status,200,await response.clone().text());
      const body=await response.text();
      assert.ok(Buffer.byteLength(body)<=2*1024*1024);
      const page=JSON.parse(body);
      counts.push(page.rows.length);
      for (const row of page.rows) {
        assert.equal(row.bundle.description.length,32000);
        assert.ok(row.patch_packages.length);
        ids.push(row.id);
      }
      if (page.next_cursor!==null) assert.equal(page.next_cursor,cursor+page.rows.length);
      cursor=page.next_cursor;
    } while(cursor!==null);
    assert.equal(ids.length,180);
    assert.equal(new Set(ids).size,180);
    assert.ok(counts[0]<100);
    const limited=await f.request(patchPath(f)+"&limit=7");
    assert.equal(limited.rows.length,7);
    assert.equal(limited.next_cursor,7);
    for (const limit of ["0","101","1.5","nope"]) {
      const response=await worker.fetch(new Request("https://api.test"+patchPath(f)+"&limit="+limit),f.env);
      assert.equal(response.status,400);
    }
  } finally {f.sqlite.close();}
});

test("Compact website patch pages preserve all patch metadata and compatibility",async()=>{
  const f=largeBundle(180);
  const original=globalThis.fetch,calls=[];
  globalThis.fetch=async (url,options)=>{
    calls.push(new URL(url));
    return worker.fetch(new Request(url,options),f.env);
  };
  try {
    const api=new ApiCatalog("https://api.test");
    api.manifest=f.old.manifest;
    const result=await api.patchRows({bundle_id:f.old.bundle.id,all:true,compact:true,include_unverified:true});
    assert.equal(result.rows.length,180);
    assert.equal(new Set(result.rows.map(row=>row.id)).size,180);
    assert.equal(calls.length,2);
    for (const url of calls) assert.equal(url.searchParams.get("compact"),"true");
    for (const row of result.rows) {
      assert.equal(row.metadata_status,"verified");
      assert.deepEqual(row.packages,JSON.parse(f.old.bodies["patches/00000.json"])[0].packages);
      assert.deepEqual(row.options,[{key:"setting",default:"value"}]);
      assert.equal(Object.hasOwn(row,"bundle"),false);
      assert.equal(Object.hasOwn(row,"patch_packages"),false);
    }
  } finally {globalThis.fetch=original;f.sqlite.close();}
});

test("Compact pages also shorten for large individual patch metadata using UTF-8 byte sizes",async()=>{
  const f=largeBundle(12,32000,100000);
  try {
    const page=await f.request(patchPath(f)+"&compact=true&limit=12");
    assert.ok(page.rows.length<12);
    assert.equal(page.next_cursor,page.rows.length);
    assert.ok(Buffer.byteLength(JSON.stringify(page))<=2*1024*1024);
    const next=await f.request(patchPath(f)+"&compact=true&page_cursor="+page.next_cursor);
    assert.equal(page.rows.length+next.rows.length,12);
    assert.equal(next.next_cursor,null);
  } finally {f.sqlite.close();}
});

test("Patch pages pin the ready D1 generation without requiring the R2 index", async()=>{
  const f=largeBundle(3);
  try {
    f.objects.delete("generations/test.json");
    for (const suffix of ["", "&compact=true"]) {
      const page=await f.request(patchPath(f)+"&limit=1&page_cursor=1"+suffix);
      assert.deepEqual(page.rows.map(p=>p.name),["Patch 1"]);
      assert.equal(page.next_cursor,2);
    }
    const stale=patchPath(f).replace(f.old.manifest.generation,"0".repeat(24));
    const response=await worker.fetch(new Request("https://api.test"+stale),f.env);
    assert.equal(response.status,409);
    assert.deepEqual(f.reads,[]);
  } finally {f.sqlite.close();}
});

test("Retry resumes a failed inventory without exposing or mixing partial rows",async()=>{
  const args={bundle_id:"a".repeat(24),all:true,compact:true};
  for (const change of [null,"package","generation"]) {
    const api=new ApiCatalog("https://api.test");api.manifest={generation:"d".repeat(24)};
    const cursors=[];
    let fail=true;
    api.fetcher=async input=>{
      const url=new URL(input), cursor=Number(url.searchParams.get("page_cursor"));
      cursors.push(cursor);
      if (cursor && fail) return Response.json({error:"Retry shortly"},{status:503});
      const scope=url.searchParams.get("package") || url.searchParams.get("generation");
      return Response.json({rows:[{id:scope+cursor}],next_cursor:cursor?null:1});
    };
    await assert.rejects(api.patchRows(args),error=>error.status===503);
    fail=false;
    if (change==="generation") api.manifest={generation:"e".repeat(24)};
    const retry=change==="package"?{...args,package:"com.video"}:args;
    const result=await api.patchRows(retry);
    const scope=retry.package || api.manifest.generation;
    assert.deepEqual(result.rows.map(row=>row.id),[scope+"0",scope+"1"]);
    assert.deepEqual(cursors,change?[0,1,0,1]:[0,1,1]);
  }
});

test("Retry preserves complete pages when a successful response body disconnects",async()=>{
  const api=new ApiCatalog("https://api.test");
  api.manifest={generation:"d".repeat(24)};
  const args={bundle_id:"a".repeat(24),all:true,compact:true};
  const cursors=[];
  let interruptions=2;
  api.fetcher=async input=>{
    const cursor=Number(new URL(input).searchParams.get("page_cursor"));
    cursors.push(cursor);
    if (cursor===1 && interruptions-- > 0)
      return new Response(new ReadableStream({pull(controller){
        controller.error(new TypeError("connection closed while reading page"));
      }}));
    return Response.json({rows:[{id:cursor}],next_cursor:cursor===0?1:null});
  };
  for (let i=0;i<2;i++) await assert.rejects(api.patchRows(args),/connection closed/);
  const result=await api.patchRows(args);
  assert.deepEqual(result.rows,[{id:0},{id:1}]);
  assert.deepEqual(cursors,[0,1,1,1]);
});

test("Frontend retries oversized pages at the same cursor and retains every patch",async()=>{
  const original=globalThis.fetch,calls=[];
  globalThis.fetch=async input=>{
    const url=new URL(input),limit=Number(url.searchParams.get("limit"));
    const cursor=Number(url.searchParams.get("page_cursor"));
    calls.push([cursor,limit]);
    if(limit>25) return Response.json({error:"Response too large; reduce the query limit"},{status:422});
    const length=Math.min(limit,136-cursor);
    return Response.json({rows:Array.from({length},(_,i)=>({id:cursor+i})),
      next_cursor:cursor+length<136?cursor+length:null,candidate_pages:1});
  };
  try {
    const api=new ApiCatalog("https://api.test");api.manifest={generation:"d".repeat(24)};
    const result=await api.patchRows({bundle_id:"a".repeat(24),all:true});
    assert.deepEqual(calls.slice(0,3),[[0,100],[0,50],[0,25]]);
    assert.deepEqual(result.rows.map(row=>row.id),Array.from({length:136},(_,i)=>i));
  } finally {globalThis.fetch=original;}
});

test("An oversized single patch fails clearly after bounded retries",async()=>{
  const f=largeBundle(1,0,1100000);
  const original=globalThis.fetch;let calls=0;
  globalThis.fetch=async (url,options)=>{
    calls++;return worker.fetch(new Request(url,options),f.env);
  };
  try {
    const response=await worker.fetch(new Request("https://api.test"+patchPath(f)+"&compact=true&limit=1"),f.env);
    assert.equal(response.status,422);
    assert.equal((await response.json()).code,"response_too_large");
    const api=new ApiCatalog("https://api.test");api.manifest=f.old.manifest;
    await assert.rejects(api.patchRows({bundle_id:f.old.bundle.id,all:true,compact:true}),
      error=>error.status===422 && /exceeds the API size limit/.test(error.message));
    assert.equal(calls,8);
  } finally {globalThis.fetch=original;f.sqlite.close();}
});

test("Legacy patch pages reject cursors beyond the offset budget before SQL and keep valid cursors working", async () => {
  const f = d1Fixture();
  try {
    const template = JSON.parse(f.old.bodies["patches/00000.json"])[0];
    f.add("patch", "extra", {...template, id: 3, legacy_id: 3, catalog_id: "extra",
      bundle_fk: f.old.bundle.legacy_id, bundle_id: f.old.bundle.id, name: "Extra"});
    const bundleId = f.old.bundle.id;
    const query = "bundle_id=" + bundleId + "&include_unverified=true&limit=1&page_cursor=1";
    for (const path of ["/api/v1/patches?" + query, "/patches?" + query,
      "/bundles/" + bundleId + "/patches?include_unverified=true&limit=1&page_cursor=1"]) {
      const response = await worker.fetch(new Request("https://api.test" + path), f.env);
      assert.equal(response.status, 200, path + " " + await response.clone().text());
      const page = await response.json();
      assert.deepEqual(page.data.map(row => row.legacy_id), [3], path);
    }
    for (const path of ["/api/v1/patches?page_cursor=9000000000", "/patches?page_cursor=9000000000",
      "/bundles/" + bundleId + "/patches?page_cursor=9000000000"]) {
      f.queryLog.length = 0;
      const response = await worker.fetch(new Request("https://api.test" + path), f.env);
      assert.equal(response.status, 422, path);
      assert.match((await response.json()).error, /database budget/, path);
      assert.equal(f.queryLog.filter(sql => sql.includes("OFFSET ?")).length, 0, path);
    }
  } finally { f.sqlite.close(); }
});

test("Legacy patch windows charge offsets once per distinct query and reject over-budget cursors before dispatch", async () => {
  const f = d1Fixture();
  try {
    const template = JSON.parse(f.old.bodies["patches/00000.json"])[0];
    f.add("patch", "extra", {...template, id: 3, legacy_id: 3, catalog_id: "extra",
      bundle_fk: f.old.bundle.legacy_id, bundle_id: f.old.bundle.id, name: "Extra"});
    const catalog = await new D1Catalog(f.env).initialize();
    const charges = [], charge = catalog.chargeOffset.bind(catalog);
    catalog.chargeOffset = offset => { charges.push(offset); return charge(offset); };
    const params = () => new URLSearchParams({bundle_id: f.old.bundle.id,
      include_unverified: "true", page_cursor: "1", limit: "1"});
    f.queryLog.length = 0;
    const first = await catalog.patchWindow(params(), f.old.bundle.id);
    assert.deepEqual(first.rows.map(row => row.legacy_id), [3]);
    assert.deepEqual(charges, [1]);
    assert.equal(catalog.scannedOffsetRows, 1);
    const queries = f.queryLog.length;
    const second = await catalog.patchWindow(params(), f.old.bundle.id);
    assert.deepEqual(second.rows.map(row => row.legacy_id), [3]);
    assert.equal(f.queryLog.length, queries);
    assert.deepEqual(charges, [1]);
    assert.equal(catalog.scannedOffsetRows, 1);

    const fresh = await new D1Catalog(f.env).initialize();
    const freshCharges = [], freshCharge = fresh.chargeOffset.bind(fresh);
    fresh.chargeOffset = offset => { freshCharges.push(offset); return freshCharge(offset); };
    f.queryLog.length = 0;
    await assert.rejects(fresh.patchWindow(new URLSearchParams({page_cursor: "9000000000"}), undefined),
      error => error.status === 422 && /database budget/.test(error.message));
    assert.deepEqual(freshCharges, [9000000000]);
    assert.equal(fresh.scannedOffsetRows, 0);
    assert.equal(f.queryLog.filter(sql => sql.includes("OFFSET ?")).length, 0);

    const nearLimit = await new D1Catalog(f.env).initialize();
    nearLimit.scannedOffsetRows = 99999;
    await assert.rejects(nearLimit.patchWindow(new URLSearchParams({page_cursor: "2"}), undefined),
      error => error.status === 422 && /database budget/.test(error.message));
    assert.equal(nearLimit.scannedOffsetRows, 99999);
  } finally { f.sqlite.close(); }
});

test("Frontend preserves generation and non-size errors, and rejects stalled cursors", async () => {
  const original=globalThis.fetch;
  try {
    const api=new ApiCatalog("https://api.test");api.manifest={generation:"d".repeat(24)};
    for (const [status,message] of [[409,"Catalog changed"],[422,"Query exceeds catalog budget"],[503,"Backend unavailable"]]) {
      let calls=0;
      globalThis.fetch=async()=>{calls++;return Response.json({error:message},{status});};
      await assert.rejects(api.patchRows({bundle_id:"a".repeat(24),all:true}),
        error=>error.status===status && error.message.includes(message) && error.generationUnavailable===(status===409));
      assert.equal(calls,status===503?3:1);
    }
    globalThis.fetch=async()=>Response.json({rows:[{id:1}],next_cursor:0});
    await assert.rejects(api.patchRows({bundle_id:"a".repeat(24),all:true}),/Invalid patch pagination/);
  } finally {globalThis.fetch=original;}
});
