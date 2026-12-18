import test from "node:test";
import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {runInNewContext} from "node:vm";
import worker from "../src/index.js";
import {compareReleaseDates, releaseTimestamp} from "../../shared/catalog.js";
import {D1Catalog} from "../src/d1-catalog.js";
import {runGraphQL} from "../src/graphql.js";
import {CatalogSubscriptions} from "../src/subscriptions.js";
import {handleAdmission} from "../src/subscription-admission.js";
import {d1Fixture} from "./d1-fixture.js";

test("D1 aliases, filters, sorts, patches and legacy imports avoid oversized R2 catalog indexes",async()=>{
  const f=d1Fixture();
  try {
    const document=JSON.parse(f.objects.get("generations/test.json"));
    for (const name of ["bundles.json","patch-index.json"]) document.manifest.files[name].bytes=24*1024*1024;
    f.objects.set("generations/test.json",JSON.stringify(document));
    for (const path of ["/bundles?limit=1","/api/v1/bundles?limit=1","/api/v1/releases?limit=1",
      "/bundles?q=video&limit=1","/bundles?package=com.video","/bundles?channel=stable",
      "/bundles?sort=version&order=desc","/api/v1/sources?q=owner",
      "/api/v1/bundle/1","/api/v1/bundle/owner/repo/latest","/api/v2/bundle/owner/repo/latest?channel=stable",
      "/patches?limit=1","/api/v1/patches?q=ads","/bundles/"+f.old.bundle.id+"/patches?package=com.video"])
      await f.request(path);
    const forbidden=["bundles.json","patch-index.json"].map(name=>"objects/"+document.files[name]);
    assert.ok(f.reads.every(key=>!forbidden.includes(key)),JSON.stringify(f.reads));
    assert.equal((await f.request("/bundles?q=not-present")).total,0);
    assert.equal((await f.request("/patches?q=not-present")).total,0);
  } finally {f.sqlite.close();}
});

test("D1 app history summary batches enforce visibility, generation and ID bounds",async()=>{
  const f=d1Fixture();
  try {
    const path="/catalog/bundles?generation="+f.old.manifest.generation+"&ids=";
    const ids=[f.old.bundle.id,f.old.dev.id];
    const status=async path=>(await worker.fetch(new Request("https://api.test"+path),f.env)).status;
    assert.equal(await status(path.replace(f.old.manifest.generation,"expired")+ids[0]),409);
    for (const invalid of ["","invalid",ids[0]+"&source=demo",Array(81).fill(ids[0]).join(",")])
      assert.equal(await status(path+invalid),400);
    f.sqlite.prepare("UPDATE catalog_records SET data=json_set(data,'$.availability','unavailable') WHERE kind='bundle' AND record_key=?").run(ids[1]);
    const page=await f.request(path+ids.join(","));
    assert.equal(page.total,1);
    assert.deepEqual(page.data.map(row=>row.id),[ids[0]]);
    f.sqlite.exec("UPDATE catalog_records SET data=json_set(data,'$.enabled',json('false')) WHERE kind='source'");
    assert.equal((await f.request(path+ids.join(","))).total,0);
  } finally {f.sqlite.close();}
});

test("D1 public relationship filters ignore archived bundles and non-public patches",async()=>{
  const f=d1Fixture();
  try {
    const template=JSON.parse(f.sqlite.prepare("SELECT data FROM catalog_records WHERE kind='patch' LIMIT 1").get().data);
    for (const [id,flag] of [[3,"hidden"],[4,"loader_excluded"]]) {
      f.add("patch","private-"+id,{...template,id,catalog_id:"private-"+id,[flag]:true});
      f.add("patch_package","private-"+id+":1",{package_fk:1,patch_fk:id,patch_id:"private-"+id});
    }
    f.sqlite.exec("UPDATE catalog_records SET data=json_set(data,'$.availability','unavailable') WHERE kind='bundle' AND json_extract(data,'$.id')=2");
    const result=await f.graph(`{
      source(where:{bundles:{id:{_eq:2}}}){id}
      bundle(where:{patches:{id:{_in:[3,4]}}}){id}
      bundle_aggregate(where:{_not:{patches:{id:{_gte:3}}}}){aggregate{count}}
      package(where:{patch_packages:{patch_fk:{_in:[2,3,4]}}}){id}
      historical_bundles(where:{patches:{id:{_gte:3}}}){id patches(order_by:{id:asc}){id}}
    }`);
    assert.equal(result.errors,undefined,JSON.stringify(result.errors));
    assert.deepEqual(result.data,{source:[],bundle:[],bundle_aggregate:{aggregate:{count:1}},package:[],
      historical_bundles:[{id:1,patches:[{id:1},{id:3},{id:4}]}]});
  } finally {f.sqlite.close();}
});

test("D1 fallback hides disabled-only packages without hiding their history",async()=>{
  const f=d1Fixture();
  try {
    f.sqlite.exec("UPDATE catalog_records SET data=json_set(data,'$.enabled',json('false')) WHERE kind='source'");
    const document=JSON.parse(f.objects.get("generations/test.json"));
    const key="objects/"+document.files["sources.json"];
    const sources=JSON.parse(f.objects.get(key));
    sources[0].enabled=false;
    f.objects.set(key,JSON.stringify(sources));
    const fields=`package{id} package_aggregate{aggregate{count} nodes{id}} package_by_pk(id:1){id}
      patch_package{patch_fk} patch_package_by_pk(package_fk:1,patch_fk:1){patch_fk}
      historical_packages(limit:2){id patch_packages(limit:2){patch_fk}}`;
    const direct=await f.graph(`{${fields}}`);
    assert.deepEqual(direct.data,{package:[],package_aggregate:{aggregate:{count:0},nodes:[]},
      package_by_pk:null,patch_package:[],patch_package_by_pk:null,
      historical_packages:[1,2].map(id=>({id,patch_packages:[{patch_fk:1},{patch_fk:2}]}))});
    for (const extra of ["bundle_aggregate{aggregate{count(columns:[icon_url])}}","refresh_jobs_by_pk(id:1){status}"]) {
      const result=await f.graph(`{${fields} extra:${extra}}`);
      assert.equal(result.errors,undefined,JSON.stringify(result.errors));
      const {extra:ignored,...mixed}=result.data;
      assert.deepEqual(mixed,direct.data);
    }
  } finally {f.sqlite.close();}
});

test("D1 fallback keeps only package versions with a public patch on both sides of a link",async()=>{
  const f=d1Fixture();
  try {
    f.sqlite.exec(`UPDATE catalog_records SET data=json_set(data,'$.packages[0].versions',json('["1.0"]'))
      WHERE kind='patch' AND json_extract(data,'$.id')=1;
      DELETE FROM catalog_records WHERE kind='patch_package' AND json_extract(data,'$.patch_fk')=1
        AND json_extract(data,'$.package_fk')=2;
      UPDATE catalog_records SET data=json_set(data,'$.hidden',json('true'))
        WHERE kind='patch' AND json_extract(data,'$.id')=2`);
    const document=JSON.parse(f.objects.get("generations/test.json"));
    document.manifest.files["patch-index.json"].bytes=24*1024*1024;
    f.objects.set("generations/test.json",JSON.stringify(document));
    const result=await f.graph(`{
      package(limit:2){id patch_packages(limit:2){patch_fk package{id}}}
      linked:package(where:{name:{_eq:"com.video"},patch_packages:{patch_fk:{_eq:1}}}){id}
      package_aggregate{aggregate{count sum{id}} nodes{id}}
      package_by_pk(id:2){id}
      patch_package_by_pk(package_fk:1,patch_fk:1){package{id} patch{id}}
      historical_packages(where:{id:{_eq:2}}){id patch_packages(limit:2){patch_fk}}
    }`);
    assert.deepEqual(result.data,{
      package:[{id:1,patch_packages:[{patch_fk:1,package:{id:1}}]}],linked:[{id:1}],
      package_aggregate:{aggregate:{count:1,sum:{id:1}},nodes:[{id:1}]},package_by_pk:null,
      patch_package_by_pk:{package:{id:1},patch:{id:1}},
      historical_packages:[{id:2,patch_packages:[{patch_fk:2}]}]
    },JSON.stringify(result.errors));
  } finally {f.sqlite.close();}
});

test("D1 package-only patch pages use exact SQL windows without loading the snapshot index",async()=>{
  const f=d1Fixture();
  try {
    const document=JSON.parse(f.objects.get("generations/test.json"));
    document.manifest.files["patch-index.json"].bytes=24*1024*1024;
    f.objects.set("generations/test.json",JSON.stringify(document));
    const template=JSON.parse(f.sqlite.prepare("SELECT data FROM catalog_records WHERE kind='patch' LIMIT 1").get().data);
    f.add("patch","extra",{...template,id:10,catalog_id:"extra"});
    f.add("patch","hidden",{...template,id:11,catalog_id:"hidden",hidden:true});
    const orders=["[]","[{}]","{id:null}","{id:asc_nulls_first}","{id:asc_nulls_last}",
      "{id:desc_nulls_first}","[{}, {id:desc_nulls_last}, {}]"];
    const fields=orders.map((order,i)=>`p${i}:patch(package_name:"com.video",limit:1,order_by:${order}){id}`);
    const result=await f.graph(`{${fields.join(" ")}
      next:patch(package_name:"com.video",offset:1,limit:2,order_by:{id:desc}){id bundle{id}}
      last:patch(package_name:"com.video",offset:2,limit:1){id}
      wrongCase:patch(package_name:"com.Video",limit:1){id}
      prefix:patch(package_name:"com.vid",limit:1){id}
      refresh_jobs_by_pk(id:1){status}
    }`);
    assert.equal(result.errors,undefined,JSON.stringify(result.errors));
    assert.deepEqual(orders.map((_,i)=>result.data["p"+i][0].id),[1,1,1,1,1,10,10]);
    assert.deepEqual(result.data.next,[{id:2,bundle:{id:2}},{id:1,bundle:{id:1}}]);
    assert.deepEqual(result.data.last,[{id:10}]);
    assert.deepEqual(result.data.wrongCase,[]);
    assert.deepEqual(result.data.prefix,[]);
    const standalone=await f.graph('{patch(package_name:"com.video",limit:1,order_by:[]){id}}');
    assert.deepEqual(standalone.data,{patch:[{id:1}]},JSON.stringify(standalone.errors));
    assert.ok(!f.reads.includes("objects/"+document.files["patch-index.json"]));
    const windows=Array.from({length:11},(_,i)=>`p${i}:patch(package_name:"com.video${i}",offset:10000,limit:1){id}`);
    const over=await f.graph(`{${windows.join(" ")}}`);
    assert.match(over.errors[0].message,/database budget/);
  } finally {f.sqlite.close();}
});

test("D1 historical aggregate counts use the same distinct window as nodes and sums",async()=>{
  const f=d1Fixture();
  try {
    const template=JSON.parse(f.sqlite.prepare("SELECT data FROM catalog_records WHERE kind='patch' LIMIT 1").get().data);
    f.add("patch","duplicate",{...template,id:3,catalog_id:"duplicate",hidden:true});
    const result=await f.graph(`{historical_bundles(limit:1){
      patches_aggregate(distinct_on:[name]){aggregate{count sum{id}} nodes{id}}
      skipped:patches_aggregate(distinct_on:[name],offset:1){aggregate{count} nodes{id}}
    }}`);
    assert.equal(result.errors,undefined,JSON.stringify(result.errors));
    assert.deepEqual(result.data.historical_bundles,[{
      patches_aggregate:{aggregate:{count:1,sum:{id:1}},nodes:[{id:1}]},
      skipped:{aggregate:{count:0},nodes:[]}
    }]);
  } finally {f.sqlite.close();}
});

test("Historical statistics use the exact limited nodes even with an empty ordering",async()=>{
  const f=d1Fixture();
  try {
    for (const id of [3,10]) f.add("patch","extra"+id,{id,bundle_fk:1,name:"Test"+id});
    for (const order of ["[]","{}","[{id:desc}]"]) {
      const result=await f.graph(`{historical_bundles(limit:1){
        patches_aggregate(order_by:${order},limit:2){aggregate{count sum{id}} nodes{id}}
      }}`);
      assert.equal(result.errors,undefined,JSON.stringify(result.errors));
      const {aggregate,nodes}=result.data.historical_bundles[0].patches_aggregate;
      assert.deepEqual(nodes.map(row=>row.id),order.includes("desc")?[10,3]:[1,3]);
      assert.deepEqual(aggregate,{count:2,sum:{id:nodes[0].id+nodes[1].id}});
    }
  } finally {f.sqlite.close();}
});

test("Patch-package ties use numeric keys in SQL and in-memory aggregates",async()=>{
  const f=d1Fixture();
  try {
    // The publisher encodes numeric pairs as unpadded text, so 10:1 sorts before 1:1.
    f.sqlite.exec(`UPDATE catalog_records SET record_key=json_extract(data,'$.patch_fk')||':'||
      json_extract(data,'$.package_fk') WHERE kind='patch_package'`);
    const row=JSON.parse(f.sqlite.prepare("SELECT data FROM catalog_records WHERE kind='patch' LIMIT 1").get().data);
    f.add("patch","extra",{...row,id:10,catalog_id:"extra"});
    for(const fk of [1,2]) f.add("patch_package","10:"+fk,{patch_fk:10,package_fk:fk,patch_id:"extra"});
    for (const operation of ["","sum{patch_fk}"]) {
      const result=await f.graph(`{patch_package_aggregate(order_by:{package_fk:asc},limit:2){
        aggregate{count ${operation}} nodes{patch_fk package_fk}
      }}`);
      assert.equal(result.errors,undefined,JSON.stringify(result.errors));
      const {nodes,aggregate}=result.data.patch_package_aggregate;
      assert.deepEqual(nodes,[{patch_fk:1,package_fk:1},{patch_fk:2,package_fk:1}]);
      if (operation) assert.equal(aggregate.sum.patch_fk,3);
    }
  } finally {f.sqlite.close();}
});

test("Historical aliases share candidates across limits but charge different offsets",async()=>{
  const f=d1Fixture();
  try {
    for(let id=3;id<=403;id++) f.add("patch","extra"+id,{id,bundle_fk:1,name:"Test"+id});
    const catalog=await new D1Catalog(f.env).initialize();
    let scans=0;
    const scan=catalog.scan.bind(catalog);
    catalog.scan=(kind,...args)=>{
      if (kind==="patch") scans++;
      return scan(kind,...args);
    };
    const where='where:{name:{_ilike:"%test%"}}';
    const aliases=Array.from({length:8},(_,i)=>`a${i}:patches(${where},limit:${i+1}){id}`);
    const result=await runGraphQL(catalog,{query:`{historical_bundles(limit:1){${aliases.join(" ")}}}`});
    assert.equal(result.errors,undefined,JSON.stringify(result.errors));
    assert.deepEqual(Object.values(result.data.historical_bundles[0]).map(rows=>rows.length),[1,2,3,4,5,6,7,8]);
    assert.equal(scans,1);
    const over=await f.graph(`{historical_bundles(limit:1){
      a:patches(${where},offset:60000,limit:1){id} b:patches(${where},offset:40001,limit:1){id}
    }}`);
    assert.match(over.errors[0].message,/database budget/);
  } finally {f.sqlite.close();}
});

test("Repeated historical SQL statistics reuse the same suffix but not distinct windows",async()=>{
  const f=d1Fixture();
  try {
    for (const id of [3,4,5]) f.add("patch","more"+id,{id,bundle_fk:1,name:"N"+id});
    const catalog=await new D1Catalog(f.env).initialize();
    const result=await runGraphQL(catalog,{query:`{historical_bundles(limit:1){
      a:patches_aggregate(offset:1){aggregate{sum{id}}}
      b:patches_aggregate(offset:1){aggregate{sum{id} max{id}} nodes{id}}
      c:patches_aggregate(offset:1){aggregate{min{id}}}
      d:patches_aggregate(offset:2){aggregate{sum{id}}}
      e:patches_aggregate(offset:1,order_by:{id:desc}){aggregate{sum{id}}}
      f:patches_aggregate(offset:1,where:{id:{_lt:5}}){aggregate{sum{id}}}
    }}`});
    assert.equal(result.errors,undefined,JSON.stringify(result.errors));
    const {a,b,c,d,e,f:filtered}=result.data.historical_bundles[0];
    assert.equal(a.aggregate.sum.id,12);
    assert.deepEqual([b.aggregate.sum.id,b.aggregate.max.id],[12,5]);
    assert.deepEqual(b.nodes.map(row=>row.id),[3,4,5]);
    assert.equal(c.aggregate.min.id,3);
    assert.deepEqual([d,e,filtered].map(row=>row.aggregate.sum.id),[9,8,7]);
    assert.equal(catalog.materializedArchiveRows,3+2+3+2);
  } finally {f.sqlite.close();}
});

test("Different historical fallback predicates still consume the decoded row budget",async()=>{
  const f=d1Fixture();
  try {
    const catalog=await new D1Catalog(f.env).initialize();
    // One candidate remains in the budget. The second predicate reuses its SQL page.
    catalog.materializedArchiveRows=29999;
    const result=await runGraphQL(catalog,{query:`{historical_bundles(limit:1){
      a:patches(where:{name:{_like:"A%"}}){id} b:patches(where:{name:{_like:"B%"}}){id}
    }}`});
    assert.match(result.errors[0].message,/database budget/);
    assert.equal(catalog.materializedArchiveRows,30001);
  } finally {f.sqlite.close();}
});

test("D1 historical fallback resolves relationships for text filters and aggregate ordering",async()=>{
  const f=d1Fixture();
  try {
    const template=JSON.parse(f.sqlite.prepare("SELECT data FROM catalog_records WHERE kind='patch' LIMIT 1").get().data);
    f.add("patch","other",{...template,id:3,catalog_id:"other",hidden:true});
    f.add("patch_package","other:1",{package_fk:1,patch_fk:3,patch_id:"other"});
    const result=await f.graph(`{historical_bundles(limit:1){
      patches(where:{patch_packages:{package:{name:{_ilike:"%VIDEO%"}}}},
        order_by:{patch_packages_aggregate:{count:asc}}){id}
      patches_aggregate(where:{patch_packages:{package:{version:{_like:"2.%"}}}}){
        aggregate{count sum{id}} nodes{id}
      }
    }}`);
    assert.equal(result.errors,undefined,JSON.stringify(result.errors));
    assert.deepEqual(result.data.historical_bundles,[{patches:[{id:3},{id:1}],
      patches_aggregate:{aggregate:{count:1,sum:{id:1}},nodes:[{id:1}]}}]);
  } finally {f.sqlite.close();}
});

test("D1 fallback keeps mandatory patch ID filters in the SQL lookup",async()=>{
  const f=d1Fixture();
  try {
    const result=await f.graph(`{patch(where:{_and:[{id:{_eq:1}},{name:{_ilike:"%ads%"}}]}){id}}`);
    assert.deepEqual(result.data,{patch:[{id:1}]},JSON.stringify(result.errors));
    const lookups=f.queryLog.filter(sql=>sql.includes("SELECT r.data FROM catalog_records r") &&
      sql.includes("loader_excluded") && sql.includes("LIMIT ?"));
    assert.equal(lookups.length,1);
    assert.ok(lookups[0].includes("AND json_extract(r.data,'$.id')=?"));
    const alternatives=await f.graph(`{patch(where:{name:{_ilike:"%ads%"},_or:[{id:{_eq:1}},{id:{_eq:2}}]}){id}}`);
    assert.deepEqual(alternatives.data,{patch:[{id:1},{id:2}]});
  } finally {f.sqlite.close();}
});

test("D1 sparse patch scans normalize empty and null-placement ID orderings",async()=>{
  const f=d1Fixture();
  try {
    const template=JSON.parse(f.sqlite.prepare("SELECT data FROM catalog_records WHERE kind='patch' LIMIT 1").get().data);
    for (let id=3;id<=5001;id++) {
      const key="ordered-"+id;
      f.add("patch",key,{...template,id,catalog_id:key,name:id===5001?"Needle":id<=4?"Early":"Other"});
    }
    const orders=["[]","[{}]","{id:asc_nulls_first}","{id:asc_nulls_last}",
      "{id:desc_nulls_first}","[{}, {id:desc_nulls_last}, {}]"];
    const query=orders.map((order,i)=>
      `p${i}:patch(where:{name:{_ilike:"${order.includes("desc")?"Early":"Needle"}"}},limit:1,order_by:${order}){id}`);
    const result=await f.graph("{"+query.join(" ")+"}");
    assert.equal(result.errors,undefined,JSON.stringify(result.errors));
    assert.deepEqual(Object.values(result.data).map(rows=>rows[0].id),[5001,5001,5001,5001,4,4]);
    const sorted=await f.graph(`{patch(where:{name:{_ilike:"Needle"}},limit:1,order_by:[{name:asc},{id:desc}]){id}}`);
    assert.match(sorted.errors[0].message,/catalog budget/);
  } finally {f.sqlite.close();}
});

test("D1 fallback scans sparse patch matches in both directions without deep offsets",async()=>{
  const f=d1Fixture();
  try {
    const template=JSON.parse(f.sqlite.prepare("SELECT data FROM catalog_records WHERE kind='patch' LIMIT 1").get().data);
    for (let id=3;id<=5010;id++) {
      const key="scan-"+id;
      f.add("patch",key,{...template,id,catalog_id:key,name:[3,4,1000,1001,5009,5010].includes(id)?"Needle":"Other"});
    }
    const result=await f.graph(`{
      forward:patch(where:{name:{_ilike:"%needle%"}},offset:4,limit:2,order_by:[{id:asc}]){id bundle{id}}
      backward:patch(where:{name:{_ilike:"%needle%"}},offset:4,limit:2,order_by:[{id:desc}]){id}
      edge:patch(where:{name:{_ilike:"%needle%"},id:{_gt:4,_lt:5009}},limit:2){id}
    }`);
    assert.equal(result.errors,undefined,JSON.stringify(result.errors));
    assert.deepEqual(result.data.forward,[{id:5009,bundle:{id:1}},{id:5010,bundle:{id:1}}]);
    assert.deepEqual(result.data.backward,[{id:4},{id:3}]);
    assert.deepEqual(result.data.edge,[{id:1000},{id:1001}]);
    const scans=f.queryLog.filter(sql=>sql.includes("ORDER BY json_extract(r.data,'$.id')"));
    assert.ok(scans.length>=12);
    assert.ok(scans.every(sql=>!sql.includes("OFFSET")),"fallback must advance by id");

    const query=`subscription {patch_stream(batch_size:2,
      where:{name:{_ilike:"%needle%"},patch_packages:{package:{name:{_eq:"com.video"}}}},
      cursor:[{initial_value:{id:5010},ordering:DESC}]){id patch_packages{package{name}}}}`;
    let cursor;
    for (const expected of [[5009,1001],[1000,4],[3],[]]) {
      const catalog=await new D1Catalog(f.env).initialize();
      const batch=await runGraphQL(catalog,{query},{subscription:true,cursor});
      assert.equal(batch.errors,undefined,JSON.stringify(batch.errors));
      assert.deepEqual(batch.data.patch_stream.map(row=>row.id),expected);
      for (const row of batch.data.patch_stream) assert.equal(row.patch_packages.length,2);
      assert.ok(![...catalog.queryCache.keys()].some(key=>key.includes("ORDER BY json_extract(r.data,'$.id')")));
      cursor=batch.extensions.registryStream.cursor;
    }
  } finally {f.sqlite.close();}
});

test("Avatar fallback accepts a full emoji or an unpaired surrogate",()=>{
  const source=readFileSync(new URL("../../web/app.js",import.meta.url),"utf8");
  const context={escapeHtml:String};
  runInNewContext(source.slice(source.indexOf("function installAvatarFallback("),
    source.indexOf("\nfunction transformBundle(")),context);
  for (const [label,expected] of [["\uD83D\uDE03 owner","\uD83D\uDE03"],["\uD800broken","?"]]) {
    const image={getAttribute:()=>null,addEventListener:()=>{}};
    context.installAvatarFallback({querySelector:()=>image},label);
    assert.ok(decodeURIComponent(image.src).includes(">"+expected+"</text>"));
  }
});

test("D1 filtered pagination remains complete across more than one database scan page",async()=>{
  const f=d1Fixture();
  try {
    const template=JSON.parse(f.sqlite.prepare("SELECT data FROM catalog_records WHERE kind='bundle' LIMIT 1").get().data);
    f.sqlite.exec("DELETE FROM catalog_records WHERE kind='bundle'");
    for (let i=0;i<237;i++) {
      const id=i.toString(16).padStart(24,"0");
      f.add("bundle",id,{...template,id:i+1,catalog_id:id,version:"v"+i,description:"Find me "+i});
    }
    const ids=[];
    for (let offset=0;offset<237;offset+=37) {
      const page=await f.request("/bundles?q=find%20me&limit=37&offset="+offset);
      assert.equal(page.total,237);ids.push(...page.data.map(row=>row.id));
    }
    assert.equal(new Set(ids).size,237);
  } finally {f.sqlite.close();}
});

test("D1 browsing preserves JavaScript Unicode search and source URL normalization",async()=>{
  const f=d1Fixture();
  try {
    f.sqlite.prepare("UPDATE catalog_records SET data=json_set(data,'$.url',?) WHERE kind='source'")
      .run("https://github.com/Owner/Repo");
    f.sqlite.prepare("UPDATE catalog_records SET data=json_set(data,'$.description',?) WHERE kind='bundle'")
      .run("Unicode \u212aelvin and \u00c9clair");
    assert.equal((await f.request("/bundles?q=kelvin")).total,2);
    assert.equal((await f.request("/bundles?q="+encodeURIComponent("\u00e9clair"))).total,2);
    const history=await f.request("/catalog/bundles?generation="+f.old.manifest.generation+
      "&source=https://github.com/owner/repo");
    assert.equal(history.data.length,2);
  } finally {f.sqlite.close();}
});

test("D1 REST and GraphQL compute identical bundle images",async()=>{
  const f=d1Fixture();
  try {
    f.sqlite.prepare("UPDATE catalog_records SET data=json_set(data,'$.source_metadatum.owner_avatar_url',?,'$.source_metadatum.bundle_icon_url',?) WHERE kind='source'")
      .run("https://example.test/avatar.png","https://example.test/bundle.png");
    f.sqlite.exec("UPDATE catalog_records SET data=json_set(data,'$.bundle_type','Morphe:V1') WHERE kind='bundle'");
    const rest=await f.request("/bundles/"+f.old.bundle.id);
    const graph=await f.graph("{bundle(where:{id:{_eq:1}}){icon_url owner_avatar_url}}");
    assert.deepEqual(graph.data.bundle[0],{icon_url:rest.icon_url,owner_avatar_url:rest.owner_avatar_url});
  } finally {f.sqlite.close();}
});

test("Immutable document caching saves R2 reads while active generation is checked on every request",async()=>{
  const f=d1Fixture();
  try {
    for(let i=0;i<2;i++) await new D1Catalog(f.env,{cacheDocuments:true}).initialize();
    assert.equal(f.reads.length,1);
    assert.equal(f.queryLog.filter(sql=>sql.includes("catalog_state")).length,2);
    const next="e".repeat(24),document=JSON.parse(f.objects.get("generations/test.json"));
    document.manifest.generation=next;
    f.objects.set("generations/next.json",JSON.stringify(document));
    f.sqlite.prepare("INSERT INTO catalog_generations VALUES(2,?,'generations/next.json','ready','now')").run(next);
    f.sqlite.exec("UPDATE catalog_state SET active_seq=2");
    assert.equal((await new D1Catalog(f.env,{cacheDocuments:true}).initialize()).manifest.generation,next);
    assert.equal(f.reads.length,2);
  } finally {f.sqlite.close();}
});

test("Failed document reads are evicted and can retry",async()=>{
  const f=d1Fixture();let calls=0;
  const get=f.env.ARCHIVE.get;
  f.env.ARCHIVE.get=async key=>{if(++calls===1)throw Error("temporary");return get(key);};
  try {
    await assert.rejects(new D1Catalog(f.env,{cacheDocuments:true}).initialize(),/temporary/);
    await new D1Catalog(f.env,{cacheDocuments:true}).initialize();
    assert.equal(calls,2);
  } finally {f.sqlite.close();}
});

test("A repaired catalog file index is retried within the same generation",async()=>{
  const f=d1Fixture();
  try {
    const key="generations/test.json";
    const original=f.objects.get(key);
    for(const missing of ["manifest.files","files"]) {
      const broken=JSON.parse(original);
      if (missing==="manifest.files") delete broken.manifest.files;
      else delete broken.files;
      f.objects.set(key,JSON.stringify(broken));
      const archive={get:f.env.ARCHIVE.get};
      const env={...f.env,ARCHIVE:archive};
      const context={waitUntil(){}};
      const request=()=>worker.fetch(new Request("https://api.test/catalog/data/manifest.json"),env,context);
      const failure=await request();
      assert.equal(failure.status,503);
      assert.equal((await failure.json()).error,"Catalog file index unavailable");

      f.objects.set(key,original);
      const retry=await request();
      assert.equal(retry.status,200);
      assert.deepEqual(await retry.json(),f.old.manifest);
    }
    assert.deepEqual(f.reads,Array(4).fill(key));
  } finally {f.sqlite.close();}
});

test("Bundle details recover from a changed generation once and retain all filters",async()=>{
  const source=readFileSync(new URL("../../web/app.js",import.meta.url),"utf8");
  const code=source.slice(source.indexOf("async function bundlePatches("),source.indexOf("\nasync function bundleChangelog("));
  let calls=0,recoveries=0;
  const context={catalog:{patchRows:async args=>{
    assert.equal(args.package,"com.video");assert.equal(args.compact,true);
    if(++calls===1)throw Object.assign(Error("changed"),{generationUnavailable:true});
    return {rows:[{name:"Recovered"}]};
  }},recoverGeneration:async()=>{recoveries++;return true;},transformPatch:row=>row};
  runInNewContext(code,context);
  assert.equal((await context.bundlePatches({id:"bundle",appPackage:"com.video"}))[0].name,"Recovered");
  assert.equal(recoveries,1);assert.equal(calls,2);
  calls=0;context.catalog.patchRows=async()=>{calls++;throw Error("permanent");};
  await assert.rejects(context.bundlePatches({id:"missing"}),/permanent/);
  assert.equal(calls,2); // Recovery is attempted once; the second failure is returned.
});

test("Comparisons use verified inventories even after browsing an unverified row", async () => {
  const source = readFileSync(new URL("../../web/app.js", import.meta.url), "utf8");
  const code = source.slice(source.indexOf("async function bundlePatches("), source.indexOf("\nasync function bundleChangelog("));
  const calls = [];
  const catalog = {manifest: {generation: "g"}, patchRows: async args => {
    calls.push([args.bundle_id, args.include_unverified]);
    return {rows: args.include_unverified ? [{name: "Retained"}] : []};
  }};
  const context = {catalog, transformPatch: row => row};
  runInNewContext(code, context);
  await context.bundlePatches({id: "new"});
  const lists = await context.comparisonPatches({id: "new"}, {id: "old"}, "g");
  assert.equal(lists.flat().length, 0);
  assert.deepEqual(calls, [["new", true], ["new", false], ["old", false]]);
});

test("A partial verified inventory cannot produce a diff or poison a retry", async () => {
  const source = readFileSync(new URL("../../web/app.js", import.meta.url), "utf8");
  const code = source.slice(source.indexOf("async function bundlePatches("), source.indexOf("\nasync function bundleChangelog("));
  let available = false;
  const catalog = {manifest: {generation: "g"}, patchRows: async ({bundle_id}) => ({
    rows: bundle_id === "new" && available ? [{name: "Ads"}] : []
  })};
  const context = {catalog, transformPatch: row => row};
  runInNewContext(code, context);
  const compare = () => context.comparisonPatches({id: "new", patchCount: 1}, {id: "old", patchCount: 0}, "g");
  await assert.rejects(compare(), /expected 1.*received 0/i);
  available = true;
  const [current, previous] = await compare();
  assert.deepEqual(Array.from(current, row => row.name), ["Ads"]);
  assert.equal(previous.length, 0);
});

test("Expired comparison inventories are retried with the new release counts", async () => {
  const source = readFileSync(new URL("../../web/app.js", import.meta.url), "utf8");
  const code = source.slice(source.indexOf("async function bundlePatches("), source.indexOf("\nasync function bundleChangelog("));
  const expired = Object.assign(new Error("Expired generation"), {generationUnavailable: true});
  const freshReads = [];
  const fresh = {manifest: {generation: "g2"}, patchRows: async ({bundle_id}) => {
    freshReads.push(bundle_id);
    return {rows: bundle_id === "selected" ? [{name: "New inventory"}] : []};
  }};
  const context = {catalog: {manifest: {generation: "g1"}, patchRows: async ({bundle_id}) => {
    if (bundle_id === "selected") throw expired;
    return {rows: []};
  }}, transformPatch: row => row, recoverGeneration: async () => {
    context.catalog = fresh;
    context.bundlePatches.cache.clear();
    return true;
  }};
  runInNewContext(code, context);
  const baseline = {id: "baseline", patchCount: 0};
  const compare = (generation, patchCount) => context.comparisonPatches({id: "selected", patchCount}, baseline, generation);
  await assert.rejects(compare("g1", 2), /catalog changed/i);
  assert.deepEqual(freshReads, []);
  const [selected] = await compare("g2", 1);
  assert.equal(selected[0].name, "New inventory");
  assert.deepEqual(freshReads, ["selected", "baseline"]);
});

test("Comparison history recovers once when the catalog generation expires", async () => {
  const source = readFileSync(new URL("../../web/app.js", import.meta.url), "utf8");
  const code = source.slice(source.indexOf("async function comparisonReleases("), source.indexOf("\nasync function comparisonPatches("));
  const expired = Object.assign(new Error("Expired generation"), {generationUnavailable: true});
  const selected = {id: "release", source: {url: "repo"}, bundle_type: "family",
    metadata_status: "verified", patch_list_available: true};
  const requested = [];
  const stale = {historyBundles: async sourceUrl => { requested.push(sourceUrl); throw expired; }};
  const fresh = {manifest: {generation: "new"}, historyBundles: async sourceUrl => {
    requested.push(sourceUrl);
    return [selected];
  }};
  let recoveries = 0;
  const context = {catalog: stale, transformBundle: row => row, compareReleaseDates, releaseTimestamp,
    recoverGeneration: async error => {
      assert.equal(error, expired);
      recoveries++;
      context.catalog = fresh;
      return true;
    }};
  runInNewContext(code, context);
  const load = () => context.comparisonReleases({id: "release", sourceUrl: "repo", bundleType: "family"});
  const result = await load();
  assert.equal(result.generation, "new");
  assert.equal(result.selected, selected);
  assert.deepEqual(requested, ["repo", "repo"]);
  assert.equal(recoveries, 1);

  context.catalog = stale;
  fresh.historyBundles = async () => { throw expired; };
  await assert.rejects(load(), expired);
  assert.equal(recoveries, 2);
});

test("Default baseline requires a known earlier date and verified metadata", async () => {
  const source = readFileSync(new URL("../../web/app.js", import.meta.url), "utf8");
  const code = source.slice(source.indexOf("async function comparisonReleases("), source.indexOf("\nasync function comparisonPatches("));
  const row = (id, date, status = "verified") => ({
    id, created_at: date, source: {url: "repo"}, bundle_type: "family",
    patch_list_available: true, metadata_status: status
  });
  const rows = [row("selected", "2026-05-02"), row("tie", "2026-05-02"),
    row("fallback", "2026-05-01", "unverified"), row("older", "2026-04-30"), row("undated", null)];
  const context = {catalog: {manifest: {}, historyBundles: async () => rows},
    transformBundle: item => item, compareReleaseDates, releaseTimestamp};
  runInNewContext(code, context);
  const load = id => context.comparisonReleases({id, bundleType: "family", sourceUrl: "repo"});
  const {defaultId, candidates, selected} = await load("selected");
  assert.equal(selected, rows[0]);
  assert.equal(defaultId, "older");
  assert.ok(candidates.some(item => item.id === "tie"));
  assert.equal((await load("older")).defaultId, undefined);
  assert.equal((await load("undated")).defaultId, undefined);
});

function storage(values=new Map()) {
  const result={get:async key=>structuredClone(values.get(key)),
    put:async(key,value)=>values.set(key,structuredClone(value)),delete:async key=>values.delete(key),
    getAlarm:async()=>null,setAlarm:async()=>{}};
  result.transaction=async callback=>callback(result);
  return result;
}
test("Shared subscription admission enforces per-client and global limits and releases expired leases",async()=>{
  const ctx={storage:storage()},env={CATALOG_SUBSCRIPTION_MAX_CONNECTIONS:"2",CATALOG_SUBSCRIPTION_CONNECTIONS_PER_IP:"1"};
  const call=(action,id,client)=>handleAdmission(ctx,env,{action,id,client});
  assert.equal((await call("reserve","a","a".repeat(64))).status,200);
  assert.equal((await call("reserve","b","a".repeat(64))).status,429);
  assert.equal((await call("reserve","b","b".repeat(64))).status,200);
  assert.equal((await call("reserve","c","c".repeat(64))).status,429);
  await call("release","a");
  assert.equal((await call("reserve","c","c".repeat(64))).status,200);
  const leases=await ctx.storage.get("leases");
  await ctx.storage.put("leases",leases.map(row=>({...row,expires:0})));
  assert.equal((await call("reserve","d","d".repeat(64))).status,200);
  assert.equal((await call("renew","absent")).status,429);
});

test("Socket teardown releases admission even when deletion fails and another close arrives",async()=>{
  let state={id:"client",lease:true,initialized:true},releases=0;
  const codes=[],st=storage();
  st.delete=async()=>{throw Error("storage unavailable");};
  const ws={deserializeAttachment:()=>structuredClone(state),serializeAttachment:s=>{state=structuredClone(s);},
    close:code=>codes.push(code)};
  const env={SUBSCRIPTIONS:{idFromName:x=>x,get:()=>({fetch:async(_,options)=>{
    if (JSON.parse(options.body).action==="release") releases++;
    return Response.json({ok:true});
  }})}};
  const object=new CatalogSubscriptions({storage:st,getWebSockets:()=>[ws]},env);
  await Promise.all([object.webSocketClose(ws,1006),object.webSocketClose(ws,1005)]);
  assert.equal(releases,1);
  assert.equal(state.lease,false);
  assert.deepEqual(codes,[1000,1000]);
});

test("An in-flight admission renewal cannot revive a closed subscription",async()=>{
  let state={id:"client",initialized:true,lease:true,renewed:0,opened:Date.now()},renew;
  const ws={deserializeAttachment:()=>structuredClone(state),serializeAttachment:s=>{state=structuredClone(s);},
    close:()=>{},send:()=>{}};
  const env={SUBSCRIPTIONS:{idFromName:x=>x,get:()=>({fetch:async(_,options)=>{
    if (JSON.parse(options.body).action==="renew") await new Promise(resolve=>{renew=resolve;});
    return Response.json({ok:true});
  }})}};
  const object=new CatalogSubscriptions({storage:storage(),getWebSockets:()=>[ws]},env);
  const polling=object.alarm();
  await object.webSocketClose(ws,1000);
  renew();await polling;
  assert.equal(state.lease,false);
});

test("Generation-aware polling skips settled data, but drains streams and polls live jobs",async()=>{
  const values=new Map(),st=storage(values);
  let generation="g1",fetches=0;
  const state={id:"client",protocol:"graphql-transport-ws",initialized:true};
  const ws={deserializeAttachment:()=>state,send:()=>{}};
  const operations={
    settled:{token:"a",payload:{query:"subscription {source{id}}"},generation,settled:true},
    stream:{token:"b",payload:{query:"subscription {source_stream{id}}"},generation,settled:false},
    jobs:{token:"c",payload:{query:"subscription {refresh_jobs{id}}"},generation,settled:true}
  };
  values.set("connection:client",operations);
  const env={CATALOG_BACKEND:"d1",DB:{prepare:()=>({first:async()=>({generation})})},
    SUBSCRIPTIONS:{idFromName:x=>x,get:name=>({fetch:async()=>{
      if (name === "generation") return Response.json({generation});
      fetches++;return Response.json({data:{},extensions:{registryGeneration:generation}});
    }})}};
  const object=new CatalogSubscriptions({storage:st,getWebSockets:()=>[ws]},env);
  await object.alarm();assert.equal(fetches,2);
  generation="g2";await object.alarm();assert.equal(fetches,5);
});

test("Detail recovery coalesces with an in-flight generation refresh without blocking search recovery",async()=>{
  const source=readFileSync(new URL("../../web/app.js",import.meta.url),"utf8");
  const code=source.slice(source.indexOf("async function recoverGeneration("),source.indexOf("\nasync function selectSource("));
  let release,opened=0;
  const context={refreshingCatalog:true,activeCatalogRefresh:new Promise(resolve=>{release=resolve;}),
    catalog:{manifest:{generation:"old"}},openCatalog:async()=>{opened++;return {manifest:{generation:"new"}};},
    loadBundles:async()=>true};
  runInNewContext(code,context);
  const error={generationUnavailable:true};
  const waiting=context.recoverGeneration(error,true);
  assert.equal(await context.recoverGeneration(error),false);
  release(true);assert.equal(await waiting,true);assert.equal(opened,0);
  context.refreshingCatalog=false;
  const first=context.recoverGeneration(error,true),second=context.recoverGeneration(error,true);
  assert.equal(await first,true);assert.equal(await second,true);assert.equal(opened,1);
});


test("D1 browse combines search, channel and sort with SQL source and metadata filters",async()=>{
  const f=d1Fixture();
  try {
    for(const path of [
      "/bundles?q=video&source=demo",
      "/bundles?sort=version&metadata_status=verified",
      "/bundles?channel=stable&ecosystem=revanced",
      "/bundles?package=com.video&bundle_type=ReVanced:v22",
      "/sources?q=owner&source=demo"
    ]) {
      const expected=await worker.fetch(new Request("https://api.test"+path),f.old.env);
      const actual=await worker.fetch(new Request("https://api.test"+path),f.env);
      assert.equal(actual.status,expected.status,path);
      const a=await actual.json(),e=await expected.json();
      assert.ok(e.total>0,path);
      assert.equal(a.total,e.total,path);
      assert.deepEqual(a.data.map(row=>row.id),e.data.map(row=>row.id),path);
    }
  } finally {f.sqlite.close();}
});


test("D1 channel selectors reject inherited object properties as invalid input",async()=>{
  const f=d1Fixture();
  try {
    for(const path of ["/bundles","/apps","/patches"]) {
      for(const channel of ["constructor","__proto__","not-a-channel"]) {
        const response=await worker.fetch(new Request("https://api.test"+path+"?channel="+channel),f.env);
        assert.equal(response.status,400,path+" "+channel);
        assert.match((await response.json()).error,/channel/i);
      }
    }
  } finally {f.sqlite.close();}
});
