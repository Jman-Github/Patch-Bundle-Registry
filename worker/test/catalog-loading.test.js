import test from "node:test";
import assert from "node:assert/strict";
import {readFile} from "node:fs/promises";
import {runInNewContext} from "node:vm";
import {Catalog, filterResult, selectRows, packageQueryMatcher} from "../../shared/catalog.js";
import {ApiCatalog} from "../../shared/api-catalog.js";
import {patchMatchesSearch,patchDisplayName,reseamInternalSearchAlias} from "../../shared/site.js";
import {d1Fixture} from "./d1-fixture.js";

test("Catalog selection keeps nested date, null, distinct and filter semantics",()=>{
  const rows=Object.freeze([
    {id:4, job:{started_at:"2026-01-01T02:00:00+03:00"}, name:"a"},
    {id:3, job:null, name:"b"},
    {id:2, job:{started_at:"2026-01-01T00:00:00Z"}, name:"a"},
    {id:1, job:{started_at:null}, name:"c"}
  ]);
  const order_by=[{job:{started_at:"desc_nulls_last"}},{id:"desc"}];
  const page=selectRows(rows,{order_by, distinct_on:["name"],offset:1,limit:2});
  assert.deepEqual(page,{data:[rows[1],rows[3]],offset:1,limit:2,total:3});
  assert.deepEqual(selectRows(rows,{order_by}).data.map(row=>row.id),[2,4,3,1]);
  const text=rows.map(row=>({...row,job:{...row.job,__kind:"bundle"}}));
  assert.deepEqual(selectRows(text,{order_by}).data.map(row=>row.id),[4,2,3,1]);
  assert.equal(filterResult(rows[0],{job:{started_at:{_in:["2025-12-31T23:00:00Z"]}}}),true);
  assert.equal(filterResult({started_at:"bad"},{started_at:{_eq:"bad"}}),true);
  assert.throws(()=>selectRows([],{order_by:{id:"bad"}}),/Invalid order direction/);
  assert.throws(()=>selectRows(rows,{where:false}),/Invalid or excessively nested filter/);
});

test("Unicode search intersects postings without reordering cached shards",async()=>{
  const catalog=new Catalog("https://catalog.test");
  const q="😀abc", pages=Object.freeze(["b","a","c"]);
  const files={"search-unicode-v2/0-0.json":{},"search-unicode-v2/0-1.json":{"😀ab":["c","a","b"]},
    "search-unicode-v2/1-2.json":{abc:["a","b"]}};
  for (const page of pages) files[page]=Object.freeze([1,2].map(i=>({id:page+i,bundle_id:"x",
    metadata_status:"verified",name:q,packages:[]})));
  catalog.manifest={files};
  catalog.patchIndex=async()=>({pages});
  catalog.file=async name=>files[name];
  for (const reverse_pages of [true,false]) {
    const result=await catalog.patchRows({q,reverse_pages,bundle_rows:[{id:"x"}]});
    assert.equal(result.candidate_pages,2);
    assert.deepEqual(result.rows.map(row=>row.id),reverse_pages?["a2","a1","b2","b1"]:["b1","b2","a1","a2"]);
  }
});

test("Scoped search honors both a bundle ID and a bundle list",async()=>{
  const catalog=new Catalog("https://catalog.test");
  catalog.manifest={files:{"patch-bundle-index.json":{}}};
  const index={a:["first","shared"],b:["shared","last"]};
  catalog.file=async name=>name==="patch-bundle-index.json" ? index :
    ["a","b"].map(bundle_id=>({bundle_id,name,metadata_status:"verified",packages:[]}));
  const args={bundle_rows:[{id:"a"},{id:"b"}],bundle_id:"a"};
  assert.equal((await catalog.patchRows(args)).candidate_pages,2);
  const result=await catalog.patchRows({...args,bundle_ids:["a","b"]});
  assert.deepEqual(result.rows.map(row=>row.name),["first","shared"]);
  const disjoint=await catalog.patchRows({...args,bundle_ids:["b"]});
  assert.equal(disjoint.candidate_pages,1);
  assert.deepEqual(disjoint.rows,[]);
});

async function browseCatalog(catalog, bundles, search, packageQuery = "", setup = () => {}) {
  const source = await readFile(new URL("../../web/app.js",import.meta.url),"utf8");
  const progress = [];
  const env = {catalog, allBundles:bundles, currentTab:"bundles", currentSearchQuery:search,
    currentPackageFilter:packageQuery, currentFilter:"all", currentSourceUrl:"", currentBundleType:"",
    currentBundleVersion:"", searchSequence:0, filteredBundles:[], resetFilters:{}, searchRetry:{},
    status:{set textContent(value){progress.push(value);}}, historyWarning:{}, progress,
    matchesReleaseFilter:()=>true, patchDisplayName, packageQueryMatcher, reseamInternalSearchAlias,
    resetResultsScroll(){}, saveBrowsePreferences(){}, setupVirtualizer(){}, updateStatus(){}, clearVirtualizer(){},
    recoverGeneration(error){throw error;}};
  runInNewContext(source.slice(source.indexOf("function transformPatch("), source.indexOf("async function bundlePatches(")) +
    source.slice(source.indexOf("async function renderFilteredBundles("), source.indexOf("function renderFilteredApps(")),env);
  setup(env);
  await env.renderFilteredBundles();
  return env;
}

test("Browse keeps text and package matches on one patch unless bundle text matches",async()=>{
  const bundles = ["split","same","metadata","disabled","hidden","no-package"].map(id=>({id,
    description:id==="metadata" || id==="no-package" ? "Video" : ""}));
  const catalog = new Catalog("https://catalog.test");
  catalog.manifest={files:{"patch-bundle-index.json":{}}};
  catalog.bundles=async()=>bundles.map(b=>({...b,source:{enabled:b.id!=="disabled"}}));
  const row=(bundle_id,name,pkg)=>({id:name,bundle_id,name,hidden:bundle_id==="hidden",packages:[{name:pkg,versions:["1"]}]});
  catalog.file=async name=>name==="patch-bundle-index.json" ? Object.fromEntries(bundles.map(b=>[b.id,["page"]])) :
    [row("split","Video","wrong"),row("split","Audio","com.app"),row("metadata","Audio","com.app"),
      row("same","Video","com.app"),row("hidden","Video","com.app"),row("disabled","Video","com.app")];
  const env=await browseCatalog(catalog,bundles,"video","com.app@1");
  assert.deepEqual(env.filteredBundles.map(b=>b.id),["same","metadata"]);
});

test("Browse prepares one plan across cursors without expanding packages or retaining patch rows",async()=>{
  const catalog=new ApiCatalog("https://catalog.test");
  const pages=Array.from({length:13},(_,i)=>String(i).padStart(2,"0"));
  const bundles=[{id:"ok"}];
  let plans=0, postings=0, inventories=0, expansions=0;
  const row={bundle_id:"ok",id:"one",name:"ABC",packages:[{name:"pkg",versions:["1","2"],
    get icon_url(){expansions++;return null;}}]};
  catalog.manifest={files:{"patch-bundle-index.json":{},"search/1.json":{}}};
  catalog.bundles=async()=>{inventories++;return [...bundles,{id:"other"}];};
  catalog.file=async name=>{
    if(name==="patch-bundle-index.json"){plans++;return {ok:pages};}
    if(name==="search/1.json"){postings++;return {abc:pages};}
    return name==="12" ? [row] : [{...row,bundle_id:"other"}];
  };
  const env=await browseCatalog(catalog,bundles,"abc");
  assert.deepEqual(env.filteredBundles.map(b=>b.id),["ok"]);
  assert.equal(env.progress.at(-1),"Searching patches... 12 of 13 index pages checked.");
  assert.deepEqual({plans,postings,inventories,expansions},{plans:1,postings:1,inventories:1,expansions:0});
  assert.equal(env.filteredBundles[0],bundles[0]);
  const page=await catalog.patchRows({bundle_ids:["ok"],q:"abc",page_cursor:12,include_unverified:true});
  assert.deepEqual(page.rows.map(p=>p.patch_packages.map(item=>item.package.version)),[["1","2"]]);
  assert.equal(page.rows[0].bundle,bundles[0]);
  assert.equal(expansions,2);
});

test("Static website details skip expansion but retain compatibility versions", async()=>{
  const source=await readFile(new URL("../../web/app.js",import.meta.url),"utf8");
  const catalog=new Catalog("https://catalog.test");
  const bundle={id:"bundle"};
  let expansions=0;
  const patch={id:"patch",name:"Video",bundle_id:bundle.id,packages:[{name:"pkg",versions:["1","2"],
    get icon_url(){expansions++;return null;}}]};
  catalog.manifest={files:{"patch-bundle-index.json":{}}};
  catalog.bundles=async()=>[bundle];
  catalog.file=async name=>name==="patch-bundle-index.json" ? {bundle:["page"]} : [patch];
  const env={catalog};
  runInNewContext(source.slice(source.indexOf("function transformPatch("),source.indexOf("async function comparisonReleases(")),env);
  const patches=await env.bundlePatches(bundle);
  assert.deepEqual(patches[0].compatiblePackages[0].versions,["1","2"]);
  assert.equal(expansions,0);
  const full=await catalog.patchRows({bundle_id:bundle.id,include_unverified:true,compact:true});
  assert.equal(full.rows[0].patch_packages.length,2);
  assert.equal(expansions,2);
});

test("Browse ignores superseded plans, pages and stale catalog errors",async()=>{
  for (const stage of ["plan","page","error"]) {
    const cursors=[];
    const env=await browseCatalog({},[{id:"ok"}],"abc","",state=>{
      state.catalog.preparePatchRows=async()=>{
        if(stage==="plan") state.searchSequence++;
        return async cursor=>{
          cursors.push(cursor);
          state.catalog={};
          if(stage==="error") throw new Error("old catalog");
          return {rows:[],next_cursor:12,candidate_pages:13};
        };
      };
    });
    assert.deepEqual(cursors,stage==="plan" ? [] : [0]);
    assert.deepEqual(env.progress,["Searching bundles and patches..."]);
  }
});

test("Parallel pages start at the actual first page length and keep comparison overrides",async()=>{
  const api=new ApiCatalog("https://api.test");
  api.manifest={generation:"a".repeat(24)};
  api.fetcher=async input=>{
    const params=new URL(input).searchParams, offset=Number(params.get("offset"));
    const length=offset ? Number(params.get("limit")) : 7;
    if (offset===7) await new Promise(resolve=>setImmediate(resolve));
    return Response.json({total:109,data:Array.from({length},(_,i)=>({id:offset+i,patch_count:5,
      comparison_patch_count:i===0?0:null}))});
  };
  assert.deepEqual((await api.bundles()).map(row=>row.id),Array.from({length:109},(_,i)=>i));
  assert.deepEqual(await api.comparisonCounts(new Set([7,8,107,109])),new Map([[7,0],[8,5],[107,0]]));
});

test("Bundle summaries omit repeated inventories and load full changelogs on demand",async()=>{
  const f=d1Fixture();
  try {
    f.sqlite.exec("UPDATE catalog_records SET data=json_set(data,'$.bundles',json('["+Array.from({length:800},(_,i)=>JSON.stringify("bundle"+i)).join(",")+"]')) WHERE kind='source'");
    const page=await f.request("/catalog/bundles?limit=100&generation="+f.old.manifest.generation);
    assert.equal(page.total,page.data.length);
    assert.ok(page.data.every(b=>!("bundles" in b.source)));
    assert.ok(page.data.every(b=>!b.description || b.description==="Available"));
    const detail=await f.request("/bundles/"+f.old.bundle.id);
    assert.equal(detail.description,f.old.bundle.description);
    assert.ok(detail.source.bundles.length>=800);
  } finally {f.sqlite.close();}
});

test("Bundle pages load concurrently in order, share bootstrap and obey a three-request cap",async()=>{
  const original=globalThis.fetch;
  let active=0, peak=0;
  const calls=[];
  globalThis.fetch=async input=>{
    const u=new URL(input), offset=Number(u.searchParams.get("offset")),limit=Number(u.searchParams.get("limit"));
    calls.push(offset);peak=Math.max(peak,++active);
    await new Promise(resolve=>setTimeout(resolve,offset===100?20:5));
    active--;
    return Response.json({total:650,data:Array.from({length:Math.min(limit,650-offset)},(_,i)=>({id:offset+i}))});
  };
  try {
    const api=new ApiCatalog("https://api.test");api.manifest={generation:"a".repeat(24)};
    const [a,b]=await Promise.all([api.bundles(),api.bundles()]);
    assert.deepEqual(a.map(row=>row.id),Array.from({length:650},(_,i)=>i));
    assert.deepEqual(a,b);assert.equal(peak,3);assert.equal(calls.length,7);
    await api.bundles();assert.equal(calls.length,7);
  } finally {globalThis.fetch=original;}
});

test("Parallel bundle pagination splits oversized pages without dropping or duplicating rows",async()=>{
  const original=globalThis.fetch;
  globalThis.fetch=async input=>{
    const u=new URL(input),offset=Number(u.searchParams.get("offset")),limit=Number(u.searchParams.get("limit"));
    if (limit>17) return Response.json({error:"Response too large"},{status:422});
    return Response.json({total:237,data:Array.from({length:Math.max(0,Math.min(limit,237-offset))},(_,i)=>({id:offset+i}))});
  };
  try {
    const api=new ApiCatalog("https://api.test");api.manifest={generation:"a".repeat(24)};
    assert.deepEqual((await api.bundles()).map(row=>row.id),Array.from({length:237},(_,i)=>i));
  } finally {globalThis.fetch=original;}
});

test("Failed parallel bootstrap is discarded and can be retried",async()=>{
  const original=globalThis.fetch;let fail=true;
  globalThis.fetch=async input=>{
    const offset=Number(new URL(input).searchParams.get("offset"));
    if (fail && offset===100) return Response.json({error:"Catalog changed"},{status:409});
    return Response.json({total:200,data:Array.from({length:100},(_,i)=>({id:offset+i}))});
  };
  try {
    const api=new ApiCatalog("https://api.test");api.manifest={generation:"a".repeat(24)};
    await assert.rejects(api.bundles(),e=>e.generationUnavailable);
    assert.deepEqual(api.bundleRows,[]);
    fail=false;
    assert.equal((await api.bundles()).length,200);
  } finally {globalThis.fetch=original;}
});

test("Internal display labels are searchable without replacing publisher names",()=>{
  assert.ok(patchMatchesSearch({name:null,display_name:"Enable Android Debugging Patch"},"Android debugging"));
  assert.ok(patchMatchesSearch({name:"Hide ads",display_name:"Helper"},"Hide ads"));
});

test("Patch headings fall back from whitespace names while preserving publisher titles",()=>{
  for (const name of [null,undefined,"","  ","\t\n"]) {
    assert.equal(patchDisplayName({name,display_name:"Enable Android Debugging Patch"}),
      "Enable Android Debugging Patch");
  }
  assert.equal(patchDisplayName({name:"  Hide ads  ",display_name:"Helper"}),"  Hide ads  ");
  assert.equal(patchDisplayName({name:" ",display_name:"\t"}),"Name unavailable");
  assert.equal(patchDisplayName({name:null,hidden:true}),"Internal patch");
});

test("Reseam internal IDs render readable labels without changing patch identity",()=>{
  const settings={name:"app.reseam.patches.tiktok.core.tiktokSettings",hidden:true};
  const filter={name:"app.reseam.patches.tiktok.feed.feedFilter",hidden:true};
  assert.equal(patchDisplayName(settings),"TikTok Settings");
  assert.equal(patchDisplayName(filter),"Feed Filter");
  assert.ok(patchMatchesSearch(filter,"Feed Filter"));
  assert.ok(patchMatchesSearch(settings,"TikTok Settings"));
  assert.equal(settings.name,"app.reseam.patches.tiktok.core.tiktokSettings");
  assert.equal(patchDisplayName({...settings,display_name:"TikTok settings override"}),"TikTok settings override");
  assert.equal(patchDisplayName({...settings,hidden:false}),settings.name);
  assert.equal(patchDisplayName({name:"Hide ads",hidden:true}),"Hide ads");
});

test("Reseam Browse search generates bounded index aliases for readable internal labels",()=>{
  assert.equal(reseamInternalSearchAlias("Feed Filter"),"feedfilter");
  assert.equal(reseamInternalSearchAlias("TikTok Settings"),"tiktoksettings");
  assert.equal(reseamInternalSearchAlias("Filter"),null);
  assert.equal(reseamInternalSearchAlias("Settings   "),null);
  assert.equal(reseamInternalSearchAlias("Feed / Filter"),null);
  assert.equal(reseamInternalSearchAlias("x ".repeat(100)),null);
});

test("Browse includes Reseam internal patches found by readable-name search alias",async()=>{
  const source=await readFile(new URL("../../web/app.js",import.meta.url),"utf8");
  const code=source.slice(source.indexOf("async function renderFilteredBundles("),
    source.indexOf("\nfunction renderFilteredApps("));
  const bundle={id:"reseam-release",bundleType:"Reseam",version:"v0.37.0"};
  const calls=[];
  const env={currentTab:"bundles",currentSearchQuery:"feed filter",currentPackageFilter:"",
    currentSourceUrl:"",currentBundleType:"",currentBundleVersion:"",currentFilter:"latest",
    allBundles:[bundle],filteredBundles:[],searchSequence:0,status:{textContent:""},historyWarning:{textContent:""},resetFilters:{hidden:true},searchRetry:{hidden:true},
    resetResultsScroll(){},saveBrowsePreferences(){},setupVirtualizer(){},updateStatus(){},
    matchesReleaseFilter(){return true;},reseamInternalSearchAlias,patchDisplayName,
    catalog:{preparePatchRows:args=>async()=>{
      calls.push({q:args.q,ids:args.bundle_ids});
      return {rows:args.q==="feedfilter" ? [{id:"patch-id",bundle_id:bundle.id,
        name:"app.reseam.patches.tiktok.feed.feedFilter",description:"",packages:[],hidden:true}] : [],
        next_cursor:null};
    }}
  };
  runInNewContext(code+"\nthis.runBrowse=renderFilteredBundles;",env);
  await env.runBrowse();
  assert.deepEqual(calls.map(call=>call.q),["feed filter","feedfilter"]);
  assert.equal(calls[1].ids.length,1);
  assert.equal(env.filteredBundles.length,1);
  assert.equal(env.filteredBundles[0],bundle);

  const ordinaryCalls=[];
  const ordinary={...env,searchSequence:0,filteredBundles:[],
    catalog:{preparePatchRows:args=>async()=>{
      ordinaryCalls.push(args.q);
      return {rows:[{id:"named",bundle_id:bundle.id,name:"Feed filter",
        description:"",packages:[],hidden:false}],next_cursor:null};
    }}};
  runInNewContext(code+"\nthis.runBrowse=renderFilteredBundles;",ordinary);
  await ordinary.runBrowse();
  assert.deepEqual(ordinaryCalls,["feed filter","feedfilter"]);
  assert.deepEqual(ordinary.filteredBundles,[bundle]);

  // A normal hit from another publisher must not suppress the internal Reseam hit.
  const otherBundle={id:"ordinary-release",bundleType:"ReVanced:v22",version:"v1"};
  const mixed={...env,searchSequence:0,filteredBundles:[],allBundles:[bundle,otherBundle],
    catalog:{preparePatchRows:args=>async()=>{
      return {rows:args.q==="feed filter" ? [{id:"public-patch",bundle_id:otherBundle.id,
        name:"Feed filter",description:"",packages:[],hidden:false}] :
        [{id:"internal-patch",bundle_id:bundle.id,
          name:"app.reseam.patches.tiktok.feed.feedFilter",description:"",packages:[],hidden:true}],
        next_cursor:null};
    }}};
  runInNewContext(code+"\nthis.runBrowse=renderFilteredBundles;",mixed);
  await mixed.runBrowse();
  assert.deepEqual(mixed.filteredBundles.map(item=>item.id),[bundle.id,otherBundle.id]);
  assert.equal(mixed.filteredBundles[0],bundle);

  let cleared = false;
  const failed = {...env, filteredBundles:[bundle], recoverGeneration:async()=>false,
    clearVirtualizer(){ cleared = true; },
    catalog:{async preparePatchRows(){ throw new Error("Temporary failure"); }}};
  runInNewContext(code+"\nthis.runBrowse=renderFilteredBundles;",failed);
  await failed.runBrowse();
  assert.equal(failed.filteredBundles.length,0);
  assert.equal(cleared,true);
  assert.equal(failed.status.textContent,"Search failed: Temporary failure");
  assert.equal(failed.searchRetry.hidden,false);
  assert.equal(failed.resetFilters.hidden,false);

  const spaced={...env,searchSequence:0,filteredBundles:[],currentSearchQuery:"feed  filter"};
  runInNewContext(code+"\nthis.runBrowse=renderFilteredBundles;",spaced);
  await spaced.runBrowse();
  assert.deepEqual(spaced.filteredBundles,[bundle]);
});

test("A missing public name does not turn a patch into an internal patch",async()=>{
  const source = await readFile(new URL("../../web/app.js",import.meta.url),"utf8");
  const code = source.slice(source.indexOf("function transformPatch("),source.indexOf("\nasync function bundlePatches("));
  const context = {};
  runInNewContext(code,context);
  assert.equal(context.transformPatch({name:null,packages:[]}).hidden,false);
  assert.equal(context.transformPatch({name:null,hidden:true,packages:[]}).hidden,true);
});

test("A D1 outage never switches to a potentially stale static snapshot", async () => {
  const source = await readFile(new URL("../../web/app.js", import.meta.url), "utf8");
  const code = source.slice(source.indexOf("async function openCatalog("), source.indexOf("retry.addEventListener("));
  const outage = new Error("Manifest unavailable"), requests = [];
  const env = {
    URL, location: {href:"https://site.test/"}, fetch() {},
    siteConfig: {catalog_backend:"d1", api:"https://api.test", catalog_api:"https://preview.test"},
    ApiCatalog: class {
      constructor(origin) { requests.push(origin); }
      async initialize() { throw outage; }
    },
    catalogOrigins: (_, local) => ["https://remote.test/", local],
    Catalog: class {
      constructor(origin) { requests.push(origin); this.origin = origin; }
      async initialize() {
        if (this.origin === "https://remote.test/") throw outage;
        return this.origin;
      }
    }
  };
  runInNewContext(code, env);
  await assert.rejects(env.openCatalog(), error => error === outage);
  assert.deepEqual(requests, ["https://preview.test"]);
  delete env.siteConfig.catalog_backend;
  assert.equal(await env.openCatalog(), "https://site.test/database/");
  assert.deepEqual(requests.slice(1), ["https://remote.test/", "https://site.test/database/"]);
});

test("A late changelog failure retries the catalog that already replaced it", async () => {
  const source = await readFile(new URL("../../web/app.js", import.meta.url), "utf8");
  const code = source.slice(source.indexOf("async function bundleChangelog("), source.indexOf("\nfunction sourceOptionLabel("));
  let rejectOld;
  const old = new Promise((_, reject) => { rejectOld = reject; });
  const env = {catalog:{file:() => old}, recoverGeneration:() => assert.fail("Already refreshed")};
  runInNewContext(code, env);
  const pending = env.bundleChangelog({id:"a"});
  env.catalog = {async file(path) {
    assert.equal(path, "bundles/a.json");
    return {description:"Current changelog"};
  }};
  rejectOld(Object.assign(new Error("Generation unavailable"), {generationUnavailable:true}));
  assert.equal(await pending, "Current changelog");
});

test("A second catalog rollover during a refresh render cannot wait on its own refresh", async () => {
  const source = await readFile(new URL("../../web/app.js", import.meta.url), "utf8");
  const part = (start, end) => source.slice(source.indexOf(start), source.indexOf(end, source.indexOf(start)));
  const code = part("async function recoverGeneration(", "async function selectSource(") +
    part("async function renderReleaseFeed(", "function renderReleaseDay(") +
    part("async function renderFilteredBundles(", "function renderFilteredApps(");
  const stale = Object.assign(new Error("Generation unavailable"), {generationUnavailable:true});
  const fail = async () => { throw stale; };
  for (const currentTab of ["bundles", "changelogs"]) {
    const env = {
      currentTab, currentSourceUrl:"", currentBundleVersion:"", currentBundleType:"", currentFilter:"all",
      currentSearchQuery:"video", currentPackageFilter:"", allBundles:[{id:"a"}], searchSequence:0,
      refreshingCatalog:false, activeCatalogRefresh:null, catalog:{manifest:{generation:"old"}},
      openCatalog:async () => ({manifest:{generation:"new"}, preparePatchRows:fail, changelogBundles:fail}),
      async loadBundles(next) {
        env.catalog = next;
        await env.renderFilteredBundles({resetScroll:false});
        return true;
      },
      saveBrowsePreferences() {}, matchesReleaseFilter:() => true, clearVirtualizer() {},
      resetFilters:{}, searchRetry:{}, status:{}, displayedChangelogFilters:undefined,
      document:{createElement:() => ({addEventListener() {}})},
      releaseFeed:{hasChildNodes:() => false, querySelector:() => null, replaceChildren() {}, append() {}}
    };
    runInNewContext(code, env);
    const refreshed = await Promise.race([env.recoverGeneration(stale), new Promise(resolve => setImmediate(resolve))]);
    assert.equal(refreshed, true, currentTab);
    assert.equal(env.refreshingCatalog, false);
    assert.match(env.status.textContent, /Search failed|Unable to load changelog history/);
  }
});
