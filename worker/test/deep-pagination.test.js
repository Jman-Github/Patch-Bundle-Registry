import test from "node:test";
import assert from "node:assert/strict";
import {d1Fixture} from "./d1-fixture.js";

test("D1 deep history pages sort identities before loading generation-bound bodies",async()=>{
  const f=d1Fixture();
  try {
    f.sqlite.exec("DELETE FROM catalog_records WHERE kind IN ('patch','patch_package'); BEGIN");
    for(let id=1;id<=12005;id++) f.add("patch","p"+id,{
      id,catalog_id:"p"+id,bundle_fk:f.old.bundle.legacy_id,
      name:"Patch "+id,description:"metadata ".repeat(64)
    });
    f.sqlite.exec("COMMIT");
    f.add("patch","p11002",{id:90000,catalog_id:"p11002",name:"Future"},2);
    const page=await f.request("/history/patches?offset=11000&limit=3");
    assert.deepEqual(page.data.map(row=>row.legacy_id),[11001,11002,11003]);
    assert.equal(page.data[1].name,"Patch 11002");
    assert.equal(page.total,12005);
    const sql=f.queryLog.find(sql=>sql.includes("OFFSET ?") && !sql.includes("COUNT(*)"));
    const plan=f.sqlite.prepare("EXPLAIN QUERY PLAN "+sql).all("patch",3,11000).map(row=>row.detail);
    assert.ok(plan.some(detail=>/SEARCH r .*record_key=.*from_seq=/.test(detail)),JSON.stringify(plan));
    const graph=await f.graph("{historical_patches(offset:11000,limit:3,order_by:{id:asc}){id name}}");
    assert.equal(graph.errors,undefined,JSON.stringify(graph));
    assert.deepEqual(graph.data.historical_patches.map(row=>row.id),[11001,11002,11003]);
    const descending=await f.graph("{historical_patches(offset:11000,limit:3,order_by:{id:desc}){id}}");
    assert.deepEqual(descending.data.historical_patches.map(row=>row.id),[1005,1004,1003]);
    const nested=await f.graph(`{historical_bundles(limit:1){
      patches_aggregate(where:{name:{_like:"Patch %"}},offset:11000,limit:3){
        aggregate{count sum{id}} nodes{id}
      }
    }}`);
    assert.equal(nested.errors,undefined,JSON.stringify(nested.errors));
    assert.deepEqual(nested.data.historical_bundles[0].patches_aggregate,{
      aggregate:{count:3,sum:{id:33006}},nodes:[{id:11001},{id:11002},{id:11003}]
    });
  } finally {f.sqlite.close();}
});

test("Historical fallbacks share the offset budget without lifting the public limit",async()=>{
  const f=d1Fixture();
  try {
    const window="where:{name:{_ilike:\"%ads%\"}},offset:60000,limit:1";
    const aggregate=await f.graph(`{historical_bundles(limit:1){
      patches_aggregate(${window}){aggregate{count sum{id}} nodes{id}}
    }}`);
    assert.equal(aggregate.errors,undefined,JSON.stringify(aggregate.errors));
    assert.deepEqual(aggregate.data.historical_bundles[0].patches_aggregate,
      {aggregate:{count:0,sum:{id:null}},nodes:[]});
    const over=await f.graph(`{historical_bundles(limit:1){
      a:patches(${window}){id} b:patches(distinct_on:[name],offset:40001,limit:1){id}
    }}`);
    assert.match(over.errors[0].message,/database budget/);
    const ordinary=await f.graph(`{patch(${window}){id}}`);
    assert.match(ordinary.errors[0].message,/10000/);
  } finally {f.sqlite.close();}
});

test("A cached historical window and its bounded aggregate share a single offset charge",async()=>{
  const f=d1Fixture();
  try {
    const window="offset:60000,limit:1";
    const aliases=await f.graph(`{a:historical_patches(${window}){id} b:historical_patches(${window}){name}}`);
    assert.deepEqual(aliases.data,{a:[],b:[]},JSON.stringify(aliases.errors));
    assert.equal(f.queryLog.filter(sql=>sql.includes("OFFSET ?")).length,1);
    f.queryLog.length=0;
    const nested=await f.graph(`{historical_bundles(limit:1){
      patches_aggregate(${window}){aggregate{count} nodes{id}}
    }}`);
    assert.equal(nested.errors,undefined,JSON.stringify(nested.errors));
    assert.deepEqual(nested.data.historical_bundles[0].patches_aggregate,{aggregate:{count:0},nodes:[]});
    assert.equal(f.queryLog.filter(sql=>sql.includes("OFFSET ?")).length,2);
    const over=await f.graph(`{a:historical_patches(${window}){id} b:historical_patches(offset:40001,limit:1){id}}`);
    assert.match(over.errors[0].message,/database budget/);
  } finally {f.sqlite.close();}
});

test("Repeated archived fallback selections share work across nodes and aliases",async()=>{
  const f=d1Fixture();
  try {
    for(const filter of ['where:{name:{_ilike:"%ads%"}}','distinct_on:[name]']) {
      const window=`${filter},offset:60000,limit:1`;
      const graph=await f.graph(`{historical_bundles(limit:1){
        a:patches(${window}){id} b:patches(${window}){name}
        stats:patches_aggregate(${window}){aggregate{count} nodes{id}}
      }}`);
      assert.equal(graph.errors,undefined,JSON.stringify(graph.errors));
      assert.deepEqual(graph.data.historical_bundles[0],{
        a:[],b:[],stats:{aggregate:{count:0},nodes:[]}
      });
    }
  } finally {f.sqlite.close();}
});

test("Unbounded historical count skips the offset once and keeps the default node page",async()=>{
  const f=d1Fixture();
  try {
    for(let id=3;id<=34;id++) f.add("patch","more"+id,{id,catalog_id:"more"+id,bundle_fk:1});
    const graph=await f.graph(`{historical_bundles(limit:1){
      first:patches_aggregate(offset:1){aggregate{count} nodes{id}}
      last:patches_aggregate(offset:60000){aggregate{count} nodes{id}}
    }}`);
    assert.equal(graph.errors,undefined,JSON.stringify(graph.errors));
    const {first,last}=graph.data.historical_bundles[0];
    assert.equal(first.aggregate.count,32);
    assert.equal(first.nodes.length,25);
    assert.equal(first.nodes[0].id,3);
    assert.deepEqual(last,{aggregate:{count:0},nodes:[]});
  } finally {f.sqlite.close();}
});

test("Historical count columns and statistics respect the same offset as nodes",async()=>{
  const f=d1Fixture();
  try {
    for(let id=3;id<=34;id++) f.add("patch","more"+id,{id,name:id%2?"A":"B",bundle_fk:1});
    for(const extra of ["", "sum{id}"]) {
      const result=await f.graph(`{historical_bundles(limit:1){
        stats:patches_aggregate(offset:1){aggregate{count names:count(columns:[name],distinct:true) ${extra}} nodes{id}}
        empty:patches_aggregate(offset:60000){aggregate{count names:count(columns:[name],distinct:true) ${extra}} nodes{id}}
      }}`);
      assert.equal(result.errors,undefined,JSON.stringify(result.errors));
      const {stats,empty}=result.data.historical_bundles[0];
      assert.deepEqual(stats.aggregate,{count:32,names:2,...(extra?{sum:{id:592}}:{})});
      assert.equal(stats.nodes.length,25);
      assert.deepEqual(empty,{aggregate:{count:0,names:0,...(extra?{sum:{id:null}}:{})},nodes:[]});
    }
  } finally {f.sqlite.close();}
});

test("A nonempty deep archive window serves distinct counts, statistics and a default page",async()=>{
  const f=d1Fixture();
  try {
    f.sqlite.exec(`WITH RECURSIVE seq(n) AS (VALUES(3) UNION ALL SELECT n+1 FROM seq WHERE n<60121)
      INSERT INTO catalog_records SELECT 'patch','m'||n,1,NULL,
        json_object('id',n,'name','P'||(n%2),'bundle_fk',1),'fixture' FROM seq`);
    for(const extra of ["", "sum{id}"]) {
      const graph=await f.graph(`{historical_bundles(limit:1){
        stats:patches_aggregate(offset:60000){aggregate{count names:count(columns:[name],distinct:true) ${extra}} nodes{id}}
      }}`);
      assert.equal(graph.errors,undefined,JSON.stringify(graph.errors));
      const {stats}=graph.data.historical_bundles[0];
      assert.deepEqual(stats.aggregate,{count:120,names:2,...(extra?{sum:{id:7207380}}:{})});
      assert.deepEqual(stats.nodes.map(r=>r.id),Array.from({length:25},(_,i)=>60002+i));
    }
  } finally {f.sqlite.close();}
});

test("Archived cursors preserve nulls and ties at the filter binding boundary",async()=>{
  const f=d1Fixture();
  try {
    for(let id=3;id<=9;id++) f.add("bundle","more"+id,{
      id,catalog_id:"more"+id,source_fk:1,patch_count:id%3===0?null:id%2
    });
    const ids=n=>Array.from({length:n},(_,i)=>i+1);
    for(const order of ["patch_count:desc_nulls_last,id:asc","patch_count:asc_nulls_first,id:desc"]) {
      const window=`offset:1,order_by:{${order}},where:{id:{_in:[${ids(80)}]},source_fk:{_in:[${ids(13)}]}}`;
      const graph=await f.graph(`{historical_bundles(limit:1){source{
        rows:bundles(${window}){id} stats:bundles_aggregate(${window}){aggregate{count} nodes{id}}
      }}}`);
      assert.equal(graph.errors,undefined,JSON.stringify(graph.errors));
      const {rows,stats}=graph.data.historical_bundles[0].source;
      assert.ok(rows.length>1);
      assert.deepEqual(stats,{aggregate:{count:rows.length},nodes:rows});
    }
  } finally {f.sqlite.close();}
});

test("A single historical page remains reachable beyond the cumulative offset budget",async()=>{
  const f=d1Fixture();
  try {
    const page=await f.request("/history/patch-packages?limit=100&offset=100100");
    assert.deepEqual(page.data,[]);
    assert.equal(page.total,4);
    const graph=await f.graph("{historical_patch_packages(offset:100100,limit:100){patch_fk}}");
    assert.deepEqual(graph.data,{historical_patch_packages:[]},JSON.stringify(graph.errors));
    const over=await f.graph("{a:historical_patches(offset:100100){id} b:historical_patches(offset:1){id}}");
    assert.match(over.errors[0].message,/database budget/);
  } finally {f.sqlite.close();}
});

test("Historical relationship filters inside OR and NOT do not depend on conjunct order",async()=>{
  const f=d1Fixture();
  try {
    f.add("patch","extra",{id:3,catalog_id:"extra",name:"Extra",bundle_fk:f.old.bundle.legacy_id});
    const video=`{patch_packages:{package:{name:{_like:"%video%"}}}}`, first="{id:{_eq:1}}";
    for (const terms of [[video,first],[first,video]]) {
      const and=`{_and:[${terms}]}`;
      const result=await f.graph(`{historical_bundles(limit:1){
        either:patches(where:{_or:[${and},{id:{_eq:3}}]}){id}
        other:patches(where:{_not:${and}}){id}
      }}`);
      assert.equal(result.errors,undefined,JSON.stringify(result.errors));
      assert.deepEqual(result.data.historical_bundles[0],{either:[{id:1},{id:3}],other:[{id:3}]});
    }
  } finally {f.sqlite.close();}
});

test("D1 preflight coerces inline singleton filters like GraphQL execution",async()=>{
  const f=d1Fixture();
  try {
    const result=await f.graph(`{
      single:patch(where:{_or:{_and:{id:{_in:1}}}}){id}
      list:patch(where:{_or:[{_and:[{id:{_in:[1]}}]}]}){id}
      historical_bundles(where:{_and:{id:{_eq:1}}}){
        patches(where:{_or:{id:{_eq:1}}}){id}
      }
    }`);
    assert.equal(result.errors,undefined,JSON.stringify(result.errors));
    assert.deepEqual(result.data.single,[{id:1}]);
    assert.deepEqual(result.data.list,result.data.single);
    assert.deepEqual(result.data.historical_bundles,[{patches:result.data.single}]);
  } finally {f.sqlite.close();}
});

test("D1 preflight counts visibility bindings without charging generated filter depth",async()=>{
  const f=d1Fixture();
  try {
    const ids=n=>Array.from({length:n},(_,i)=>i+1);
    const nested=await f.graph(`{bundle(limit:1){patches(where:{
      id:{_in:[${ids(80)}]},bundle_fk:{_in:[${ids(10)}]}
    },limit:1){id}}}`);
    assert.equal(nested.errors,undefined,JSON.stringify(nested.errors));
    assert.deepEqual(nested.data.bundle,[{patches:[{id:1}]}]);
  } finally {f.sqlite.close();}
});

test("Visibility does not count toward the public or archived relationship nesting limit",async()=>{
  const f=d1Fixture();
  try {
    let where="{patches:{id:{_eq:1}}}";
    for(let i=0;i<10;i++) where=`{_not:${where}}`;
    for(const root of ["historical_bundles","bundle"]) {
      const result=await f.graph(`{${root}(where:${where}){id}}`);
      assert.deepEqual(result.data,{[root]:[{id:1}]},JSON.stringify(result.errors));
    }
  } finally {f.sqlite.close();}
});


test("Derived image columns participate in public and historical counts and predicates",async()=>{
  const f=d1Fixture();
  try {
    const url="https://github.com/owner.png?size=96";
    const count=`aggregate{icons:count(columns:icon_url) owners:count(columns:[owner_avatar_url],distinct:true)}`;
    const result=await f.graph(`{bundle_aggregate{${count}}
      historical_bundles(limit:1){source{bundles_aggregate{${count}}}}}`);
    assert.equal(result.errors,undefined,JSON.stringify(result.errors));
    const expected={aggregate:{icons:2,owners:1}};
    assert.deepEqual(result.data.bundle_aggregate,expected);
    assert.deepEqual(result.data.historical_bundles[0].source.bundles_aggregate,expected);
    for(const root of ["bundle","historical_bundles"]) {
      const filtered=await f.graph(`{${root}(where:{icon_url:{_is_null:false},owner_avatar_url:{_eq:"${url}"}}){id icon_url}}`);
      assert.equal(filtered.errors,undefined,JSON.stringify(filtered.errors));
      assert.deepEqual(filtered.data[root],[{id:1,icon_url:url},{id:2,icon_url:url}]);
    }
    const related=await f.graph(`{historical_patches(where:{bundle:{icon_url:{_like:"%github.com%"}}}){id}}`);
    assert.deepEqual(related.data?.historical_patches,[{id:1},{id:2}],JSON.stringify(related.errors));
    const repeated=await f.graph(`{historical_patches(where:{_and:[
      {bundle:{id:{_eq:1}}},{bundle:{icon_url:{_is_null:false}}}
    ]}){id}}`);
    assert.deepEqual(repeated.data?.historical_patches,[{id:1}],JSON.stringify(repeated.errors));
  } finally {f.sqlite.close();}
});

test("A keyed image predicate avoids decoding the full archive",async()=>{
  const f=d1Fixture();
  try {
    f.sqlite.exec(`WITH RECURSIVE seq(n) AS (VALUES(3) UNION ALL SELECT n+1 FROM seq WHERE n<30100)
      INSERT INTO catalog_records SELECT 'bundle','key'||n,1,NULL,
        json_object('id',n,'source_fk',1),'fixture' FROM seq`);
    const result=await f.graph(`{historical_bundles(where:{_and:[
      {id:{_eq:30100}},{icon_url:{_is_null:false}}
    ]}){id}}`);
    assert.deepEqual(result.data?.historical_bundles,[{id:30100}],JSON.stringify(result.errors));
    assert.ok(f.queryLog.length<=4);
  } finally {f.sqlite.close();}
});

test("Historical bundle image aggregates use the same URLs as each window's nodes",async()=>{
  const f=d1Fixture();
  try {
    const owner="https://github.com/owner.png?size=96", icon="https://assets.test/morphe.png";
    f.sqlite.prepare("UPDATE catalog_records SET data=json_set(data,'$.source_metadatum.bundle_icon_url',?) WHERE kind='source'").run(icon);
    f.sqlite.exec("UPDATE catalog_records SET data=json_set(data,'$.bundle_type','Morphe:V1') WHERE kind='bundle' AND json_extract(data,'$.id')=2");
    for(const [window,ids] of [["(limit:1)",[1]],["(offset:1)",[2]],["",[1,2]],
        ['(where:{icon_url:{_like:"%assets%"}})',[2]],["(order_by:{icon_url:asc},limit:1)",[2]]]) {
      const rows=await f.graph(`{historical_bundles(limit:1){source{bundles_aggregate${window}{
        aggregate{count(columns:[icon_url]) max{icon_url owner_avatar_url}} nodes{id icon_url owner_avatar_url}
      }}}}`);
      assert.equal(rows.errors,undefined,JSON.stringify(rows.errors));
      assert.deepEqual(rows.data.historical_bundles[0].source.bundles_aggregate,{
        aggregate:{count:ids.length,max:{icon_url:ids.includes(1)?owner:icon,owner_avatar_url:owner}},
        nodes:ids.map(id=>({id,icon_url:id===1?owner:icon,owner_avatar_url:owner}))
      },window);
    }
    f.add("source","private",{id:3,url:"https://gitlab.com/team/repo",enabled:false,
      source_metadatum:{owner_avatar_url:"javascript:invalid"}});
    f.add("bundle","private",{id:3,source_fk:3,bundle_type:"Reseam",availability:"unavailable"});
    const sorted=await f.graph(`{historical_bundles(order_by:{icon_url:asc_nulls_last}){id icon_url}
      missing:historical_bundles(where:{icon_url:{_is_null:true}}){id}
      nested:historical_bundles(limit:1){source{bundles(where:{icon_url:{_eq:"${icon}"}}){id}}}}`);
    assert.equal(sorted.errors,undefined,JSON.stringify(sorted.errors));
    assert.deepEqual(sorted.data.historical_bundles,[{id:2,icon_url:icon},{id:1,icon_url:owner},{id:3,icon_url:null}]);
    assert.deepEqual(sorted.data.missing,[{id:3}]);
    assert.deepEqual(sorted.data.nested,[{source:{bundles:[{id:2}]}}]);
  } finally {f.sqlite.close();}
});
