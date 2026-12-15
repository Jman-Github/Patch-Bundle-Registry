import test from "node:test";
import assert from "node:assert/strict";
import worker from "../src/index.js";
import {d1Fixture} from "./d1-fixture.js";
import {fixture} from "./fixture.js";

test("Retired bundles and their patches stay in history and leave public queries",async()=>{
  const f=d1Fixture();
  try {
    const row=f.sqlite.prepare("SELECT record_key FROM catalog_records WHERE kind='bundle' LIMIT 1").get();
    f.sqlite.prepare("UPDATE catalog_records SET data=json_set(data,'$.availability','unavailable','$.is_latest',json('false')) WHERE kind='bundle' AND record_key=?").run(row.record_key);
    const publicBundles=await f.request("/bundles?limit=100");
    assert.ok(publicBundles.data.every(b=>b.id!==row.record_key));
    const allBundles=await f.request("/history/bundles?limit=100");
    assert.ok(allBundles.data.some(b=>b.id===row.record_key));
    const publicPatches=await f.request("/bundles/"+row.record_key+"/patches?include_unverified=true");
    assert.equal(publicPatches.data.length,0);
    const history=await f.request("/history/patches?bundle_id="+row.record_key);
    assert.ok(history.data.length>0);
    const query="{bundle(where:{catalog_id:{_eq:\""+row.record_key+"\"}}){id} patch(where:{bundle_id:{_eq:\""+row.record_key+"\"}}){id}}";
    const graph=await f.graph(query);
    assert.deepEqual(graph.data,{bundle:[],patch:[]});
  } finally {f.sqlite.close();}
});

test("Packages referenced only by retired patches remain historical",async()=>{
  const f=d1Fixture();
  try {
    f.sqlite.exec("UPDATE catalog_records SET data=json_set(data,'$.availability','unavailable') WHERE kind='bundle'");
    const graph=await f.graph("{package{id} patch_package{patch_fk package_fk}}");
    assert.deepEqual(graph.data,{package:[],patch_package:[]});
    assert.ok((await f.request("/history/packages")).data.length>0);
  } finally {f.sqlite.close();}
});


test("Retired patches cannot consume public page limits or GraphQL hydration budgets",async()=>{
  const f=d1Fixture();
  try {
    f.sqlite.prepare("UPDATE catalog_records SET data=json_set(data,'$.availability','unavailable') WHERE kind='bundle' AND record_key=?")
      .run(f.old.bundle.id);
    const template=JSON.parse(f.sqlite.prepare("SELECT data FROM catalog_records WHERE kind='patch' ORDER BY record_key LIMIT 1").get().data);
    for (let index=0;index<5001;index++) {
      const key="retired-"+index;
      f.add("patch",key,{...template,id:index+3,catalog_id:key});
    }
    const page=await f.request("/catalog/patches?bundle_id="+f.old.bundle.id+
      "&generation="+f.old.manifest.generation+"&limit=1");
    assert.deepEqual(page.rows,[]);
    assert.equal(page.next_cursor,null);
    // Text filters use GraphQL's fallback planner and its bounded patch hydration.
    const graph=await f.graph('{patch(where:{name:{_ilike:"%ads%"}}){id}}');
    assert.equal(graph.errors,undefined,JSON.stringify(graph));
    assert.deepEqual(graph.data.patch.map(row=>row.id),[2]);
    assert.ok((await f.request("/history/patches?bundle_id="+f.old.bundle.id)).data.length>0);
  } finally {f.sqlite.close();}
});

async function get(state, path) {
  const response = await worker.fetch(new Request("https://api.test" + path), state.env);
  return {status: response.status, body: await response.json()};
}

const pin = "?source_url=https://github.com/owner/repo&version=v1";
const signed = {...fixture().bundle, bundle_type: "ReSeam:v1", channels: [], is_latest: false,
  reseam_bundle: {name: "patches", author: "owner", description: "", public_key: "a".repeat(64)}};

for (const index of ["full", "compact", "legacy compact"]) {
  test(`Manager pins reject retired releases before publisher fetches (${index})`, async () => {
    const retired = {...signed, availability: "unavailable"};
    const state = fixture({"bundles.json": [retired], ["bundles/" + retired.id + ".json"]: retired,
      ...(index === "full" ? {} : {"imports/s1.json": [index === "compact" ? retired : signed]})});
    let requests = 0;
    state.env.RESEAM_RELEASE_FETCH = async () => { requests++; return new Response(null, {status: 404}); };
    const paths = ["/bundles/" + retired.id, "/api/v1/bundle/1", "/api/v1/bundle/owner/repo/v1",
      "/api/reseam/bundle" + pin, "/api/v3/bundle" + pin, "/api/reseam/patches.json" + pin];
    const results = [];
    for (const path of paths) {
      const {status, body} = await get(state, path);
      results.push([path, status, body.download_url ?? body.releases?.[0]?.download_url]);
    }
    assert.deepEqual(results, paths.map(path => [path, 404, undefined]));
    assert.equal(requests, 0);
  });
}

test("Manager pins skip retired details without losing available history or reading unrelated releases", async () => {
  const current = {...signed, id: "e".repeat(24), availability: "available", created_at: "2025-01-01",
    download_url: "https://example.test/history.reseam"};
  const retired = {...signed, availability: "unavailable"};
  const {dev} = fixture();
  const state = fixture({"imports/s1.json": [signed, current, dev],
    ["bundles/" + signed.id + ".json"]: retired, ["bundles/" + current.id + ".json"]: current});
  for (const path of ["/api/reseam/bundle", "/api/v3/bundle"]) {
    const {status, body} = await get(state, path + pin);
    assert.equal(status, 200);
    assert.equal(body.download_url ?? body.releases[0].download_url, current.download_url);
  }
  assert.ok(!state.requests.some(url => url.endsWith("/bundles.json") || url.includes(dev.id)));
});

test("Legacy REST packages hide loader-only versions just like public patches and GraphQL", async () => {
  const [patch, excluded] = JSON.parse(fixture().bodies["patches/00000.json"]);
  excluded.loader_excluded = true;
  excluded.packages = [{name: "com.video", versions: ["private"]}];
  const state = fixture({"patches/00000.json": [patch, excluded],
    "packages.json": [{name: "com.video", versions: ["1.0", "2.0", "private"]}]});
  const graph = await get(state, "/graphql?query=" + encodeURIComponent("{package{version}}"));
  assert.deepEqual(graph.body.data.package, [{version: "1.0"}, {version: "2.0"}]);
  assert.deepEqual((await get(state, "/patches?include_unverified=true")).body.data.map(p => p.packages), [patch.packages]);
  for (const path of ["/packages", "/api/v1/packages?q=VIDEO"]) {
    const {status, body} = await get(state, path);
    assert.equal(status, 200);
    assert.deepEqual(body.data, patch.packages);
  }
});

test("Legacy REST packages count only visible names and preserve public any-version links", async () => {
  const [patch, stale] = JSON.parse(fixture().bodies["patches/00000.json"]);
  const summaries = [{name: "a.hidden", versions: []}, {name: "b.any", versions: []},
    {name: "c.mixed", versions: ["private"], app_name: "Player"}, {name: "d.video", versions: ["2", "1"]}];
  const mixed = {...summaries[2], versions: []};
  const state = fixture({"patch-index.json": {pages: ["patches/00000.json"]}, "packages.json": summaries,
    "patch-statistics.json": {aggregate: {max: {hidden: false}}},
    "patches/00000.json": [{...patch, hidden: true, packages: [summaries[0], summaries[2]]},
      {...stale, packages: [summaries[1], mixed, summaries[3]]}]});
  const page = await get(state, "/packages?sort=name&order=desc&offset=1&limit=1");
  assert.deepEqual(page.body, {data: [mixed], total: 3, offset: 1, limit: 1});
  assert.deepEqual((await get(state, "/packages?q=player")).body.data, [mixed]);
  assert.deepEqual((await get(state, "/packages")).body.data, [summaries[1], mixed, summaries[3]]);
});

test("Legacy REST packages skip unindexed shards and reject disabled or retired bundle links", async () => {
  const base = fixture();
  const [source] = JSON.parse(base.bodies["sources.json"]);
  const [patch] = JSON.parse(base.bodies["patches/00000.json"]);
  const off = {...base.bundle, id: "c".repeat(24), source_id: "s2"};
  const bundles = [base.bundle, {...base.dev, availability: "unavailable"}, off];
  const pages = ["patches/unrelated.json", "patches/00000.json"];
  const state = fixture({"bundles.json": bundles, "sources.json": [source, {...source, id: "s2", enabled: false}],
    "app-bundles.json": bundles.map(({id, source_id}) => ({id, source_id})),
    "patch-index.json": {pages, packages: {"com.video": pages}, patch_ids: {1: [pages[1]]}},
    "patches/00000.json": bundles.map((bundle, i) => ({...patch, bundle_id: bundle.id,
      packages: [{name: "com.video", versions: [i === 0 ? "2.0" : "1.0"]}]}))});
  assert.deepEqual((await get(state, "/packages")).body.data, [{name: "com.video", versions: ["2.0"]}]);
  assert.ok(!state.requests.some(url => url.includes("unrelated")));
});

test("Certified REST packages use exact public records without loading bundles or patch shards", async () => {
  const state = fixture({"packages.json": [{name: "com.video", versions: ["private", "1.0"]}],
    "package-records.json": [{id: 1, name: "com.video", version: "1.0"}, {id: 2, name: "com.video", version: "private"}],
    "patch-statistics.json": {public_index_version: 1, excluded_package_ids: [2]}});
  assert.deepEqual((await get(state, "/packages")).body.data, [{name: "com.video", versions: ["1.0"]}]);
  assert.ok(!state.requests.some(url => /\/(?:patches\/|patch-index|bundles|sources)/.test(url)));
});

test("Legacy REST packages share a shard limit and resolve all versions only for the requested page", async () => {
  const [patch] = JSON.parse(fixture().bodies["patches/00000.json"]);
  const pages = Array.from({length: 25}, (_, i) => `patches/${String(i).padStart(5, "0")}.json`);
  const other = {name: "com.other", versions: []};
  const files = {"packages.json": [other, {name: "com.video", versions: ["1.0", "2.0", "private"]}],
    "patch-index.json": {pages, packages: {"com.other": [pages[0]], "com.video": pages.slice(1)}},
    [pages[0]]: [{...patch, packages: [other]}], [pages[1]]: [patch]};
  for (const page of pages.slice(2)) files[page] = [{...patch, loader_excluded: true}];
  const reads = state => state.requests.filter(url => url.includes("/patches/")).length;
  const first = fixture(files);
  assert.deepEqual((await get(first, "/packages?limit=1")).body, {data: [other], total: 2, offset: 0, limit: 1});
  assert.equal(reads(first), 2);
  const filtered = fixture(files);
  assert.deepEqual((await get(filtered, "/packages?q=other")).body.data, [other]);
  assert.equal(reads(filtered), 1);
  const next = fixture(files);
  assert.equal((await get(next, "/packages?limit=1&offset=1")).status, 422);
  assert.equal(reads(next), 24);
});

function largePackageCatalog(t) {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  const link = f.sqlite.prepare("SELECT data FROM catalog_records WHERE kind='patch_package' LIMIT 1").get();
  const patch = JSON.parse(link.data);
  f.sqlite.exec("BEGIN");
  for (let id = 3; id <= 30000; id++) {
    const name = id === 30000 ? "com.target" : "com.pkg" + Math.floor(id / 10);
    f.add("package", String(id), {id, name, version: String(id), app_name: id === 30000 ? "TÉST App" : "App"});
    f.add("patch_package", patch.patch_id + ":" + id, {...patch, package_fk: id});
  }
  f.sqlite.exec("COMMIT");
  return f;
}

test("D1 REST package search and paging stay bounded across 30000 visible versions", async t => {
  const f = largePackageCatalog(t);
  for (const q of ["target", "tést"]) {
    const result = await f.request("/packages?limit=1&q=" + encodeURIComponent(q));
    assert.deepEqual(result, {limit: 1, offset: 0, total: 1,
      data: [{name: "com.target", versions: ["30000"], app_name: "TÉST App"}]});
  }
  const page = await f.request("/packages?limit=1&sort=name&order=desc&offset=1");
  assert.equal(page.total, 3002);
  assert.equal(page.data[0].name, "com.target");
  assert.ok(f.queryLog.length < 40, String(f.queryLog.length));
});

test("D1 fallback joins only the package versions needed by selected patches", async t => {
  const f = largePackageCatalog(t);
  const result = await f.graph(`{
    patch(q:"ads",limit:1){id patch_packages(limit:1){package_fk package{version}}}
    second: package_by_pk(id:2){id patch_packages(order_by:{patch_fk:asc},limit:1){patch_fk}}
    first: patch_package_by_pk(patch_fk:1,package_fk:1){package{version}}
    last: package_aggregate(where:{id:{_eq:30000}}){aggregate{sum{id}}}
  }`);
  assert.deepEqual(result, {data: {
    patch: [{id: 1, patch_packages: [{package_fk: 1, package: {version: "1.0"}}]}],
    second: {id: 2, patch_packages: [{patch_fk: 1}]},
    first: {package: {version: "1.0"}}, last: {aggregate: {sum: {id: 30000}}}
  }});
  assert.ok(f.queryLog.length < 40, String(f.queryLog.length));
  f.sqlite.exec("UPDATE catalog_records SET data=json_set(data,'$.hidden',json('true')) WHERE kind='patch'");
  const hidden = await f.graph(`{
    patch(q:"ads",limit:1){id patch_packages(limit:1){package_fk}}
    package_by_pk(id:1){id} patch_package_by_pk(patch_fk:1,package_fk:1){package{version}}
  }`);
  assert.deepEqual(hidden, {data: {patch: [], package_by_pk: null, patch_package_by_pk: null}});
});

test("D1 package aggregates bound exact fallback lookups without sharing filtered rows", async t => {
  const f = largePackageCatalog(t);
  const result = await f.graph(`{
    first: package_aggregate(where:{id:{_eq:1}}){aggregate{sum{id}}}
    last: package_aggregate(where:{_and:[{name:{_eq:"com.target"}},{id:{_in:[29999,30000]}}]}){
      aggregate{sum{id}} nodes{id version}
    }
    second: package_by_pk(id:2){id}
  }`);
  assert.deepEqual(result, {data: {first: {aggregate: {sum: {id: 1}}},
    last: {aggregate: {sum: {id: 30000}}, nodes: [{id: 30000, version: "30000"}]}, second: {id: 2}}});
  assert.ok(f.queryLog.length < 20, String(f.queryLog.length));
  f.sqlite.exec("UPDATE catalog_records SET data=json_set(data,'$.hidden',json('true')) WHERE kind='patch'");
  const hidden = await f.graph(`{package_aggregate(where:{id:{_eq:1}}){aggregate{count sum{id}} nodes{id}}}`);
  assert.deepEqual(hidden, {data: {package_aggregate: {aggregate: {count: 0, sum: {id: null}}, nodes: []}}});
});

test("D1 REST packages discover names and versions retained only by fallback patches", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  const retained = {name: "com.retained", versions: ["1.0"], app_name: "Archive Player",
    icon_url: "https://images.test/archive.png"};
  const any = {name: "com.any", versions: [], app_name: "Any App", icon_url: null};
  const video = {name: "com.video", versions: ["3.0", "10.0"]};
  const packages = [video, retained, any];
  const key = f.old.dev.id + ":1";
  f.add("patch", key, {id: 3, catalog_id: key, bundle_id: f.old.dev.id, bundle_fk: 2,
    metadata_status: "stale", packages});
  let id = 3;
  for (const {name, versions, ...metadata} of packages) {
    for (const version of versions.length ? versions : [null]) {
      f.add("package", String(id), {id, name, version, ...metadata});
      f.add("patch_package", "3:" + id, {patch_id: key, patch_fk: 3, package_fk: id++});
    }
  }
  const all = [any, retained, {...video, versions: ["1.0", "10.0", "2.0", "3.0"]}];
  assert.deepEqual(await f.request("/packages"), {data: all, total: 3, limit: 25, offset: 0});
  assert.deepEqual(await f.request("/api/v1/packages?q=ARCHIVE"), {data: [retained], total: 1, limit: 25, offset: 0});
  assert.deepEqual(await f.request("/packages?sort=name&order=desc&limit=1&offset=2"),
    {data: [any], total: 3, limit: 1, offset: 2});
  assert.ok(f.reads.every(key => key === "generations/test.json"));
  f.sqlite.prepare("UPDATE catalog_records SET data=json_set(data,'$.availability','unavailable') WHERE kind='bundle' AND record_key=?")
    .run(f.old.dev.id);
  assert.deepEqual((await f.request("/packages")).data, JSON.parse(f.old.bodies["packages.json"]));
});

test("D1 REST packages and imports reject retired rows even when the snapshot still lists them", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  assert.deepEqual((await f.request("/packages")).data, JSON.parse(f.old.bodies["packages.json"]));
  f.sqlite.exec("UPDATE catalog_records SET data=json_set(data,'$.availability','unavailable','$.bundle_type','ReSeam:v1') WHERE kind='bundle'");
  for (const path of ["/api/reseam/bundle", "/api/v3/bundle"]) assert.equal((await get(f, path + pin)).status, 404);
  assert.deepEqual((await f.request("/packages")).data, []);
});
