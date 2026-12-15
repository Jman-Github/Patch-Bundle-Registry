import assert from "node:assert/strict";
import {createHash} from "node:crypto";
import test from "node:test";
import {d1Fixture} from "./d1-fixture.js";

function snapshotFile(f, document, name, value) {
  const body = JSON.stringify(value);
  const digest = createHash("sha256").update(body).digest("hex");
  document.manifest.files[name] = {bytes: Buffer.byteLength(body), sha256: digest};
  document.files[name] = digest;
  f.objects.set("objects/" + digest, body);
}

function compatibilityFixture(t) {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  const document = JSON.parse(f.objects.get("generations/test.json"));
  const page = "patches/00000.json";
  const [template] = JSON.parse(f.old.bodies[page]);
  const video = {name: "com.video", versions: ["1.0", "2.0"]};
  // The D1 publisher stores searchable links, not the original compatibility JSON.
  const cases = [
    [{"com.video": video.versions}, [video]],
    [null, []],
    [{"com.any": null}, [{name: "com.any", versions: []}]],
    [{"com.none": []}, []],
    [[{name: video.name, versions: null}, video], [{name: video.name, versions: []}, video]],
    [{"com.video": video.versions, "com.none": []}, [video]],
    [[], []], [{}, []]
  ];
  f.sqlite.exec("DELETE FROM catalog_records WHERE kind='patch'");
  const patches = cases.map(([compatiblePackages, packages], index) => {
    const id = index + 1;
    const row = {...template, id: template.bundle_id + ":" + index, legacy_id: id,
      packages: packages.map(pkg => ({...pkg, app_name: "Video", icon_url: null})), compatiblePackages};
    f.add("patch", row.id, {...row, id, bundle_fk: 1, catalog_id: row.id,
      compatiblePackages: row.packages, ...(id === 4 ? {universal: false} : {})});
    return row;
  });
  snapshotFile(f, document, page, patches);
  snapshotFile(f, document, "patch-bundle-index.json", {[template.bundle_id]: [page]});
  document.manifest.counts.patches = patches.length;
  f.objects.set("generations/test.json", JSON.stringify(document));
  return {f, document, patches};
}

test("D1 public patch aliases preserve the publisher's compatibility JSON regardless of lookup order", async t => {
  const {f, patches} = compatibilityFixture(t);
  const expected = patches.map(({legacy_id: id, compatiblePackages}) => ({id, compatiblePackages}));
  const byPackage = 'byPackage:patch(package_name:"com.video",limit:1){id compatiblePackages}';
  const byText = 'byText:patch(package_name:"com.video",q:"ads",limit:1){id compatiblePackages}';
  for (const fields of [[byPackage], [byText], [byPackage, byText], [byText, byPackage]]) {
    const result = await f.graph(`{${fields.join(" ")}}`);
    assert.equal(result.errors, undefined, JSON.stringify(result.errors));
    for (const rows of Object.values(result.data)) assert.deepEqual(rows, expected.slice(0, 1));
  }
  for (const extra of ["", "refresh_jobs_by_pk(id:7){status}"]) {
    const result = await f.graph(`{patch(limit:8){id compatiblePackages} ${extra}}`);
    assert.deepEqual(result.data?.patch, expected, JSON.stringify(result.errors));
  }
  const searched = await f.graph('{patch(q:"ads",limit:8){id compatiblePackages}}');
  assert.deepEqual(searched.data?.patch, expected, JSON.stringify(searched.errors));
  const rest = await f.request("/catalog/patches?bundle_id=" + f.old.bundle.id +
    "&generation=" + f.old.manifest.generation + "&compact=true&limit=8");
  assert.deepEqual(rest.rows.map(row => row.compatiblePackages), patches.map(row => row.packages));
  const archived = await f.graph("{historical_patches(limit:8){id compatiblePackages}}");
  assert.deepEqual(archived.data?.historical_patches,
    patches.map(({legacy_id: id, packages: compatiblePackages}) => ({id, compatiblePackages})));
});

test("D1 compatibility lookups use the bundle index only when the JSON field is selected", async t => {
  const {f, document, patches} = compatibilityFixture(t);
  document.manifest.files["patch-index.json"].bytes = 24 * 1024 * 1024;
  f.objects.set("generations/test.json", JSON.stringify(document));
  const key = name => "objects/" + document.files[name];
  const scalar = await f.graph('{patch(package_name:"com.video",limit:1){id compatiblePackages @skip(if:true)}}');
  assert.deepEqual(scalar.data, {patch: [{id: 1}]});
  assert.ok(!f.reads.includes(key("patch-bundle-index.json")));
  assert.ok(!f.reads.includes(key("patches/00000.json")));
  const result = await f.graph(`{patch(package_name:"com.video",order_by:{id:desc},limit:2){id compatiblePackages}
    patch_by_pk(id:4){compatiblePackages} historical_patches(where:{id:{_eq:4}}){compatiblePackages}}`);
  assert.deepEqual(result.data, {
    patch: [6, 5].map(id => ({id, compatiblePackages: patches[id - 1].compatiblePackages})),
    patch_by_pk: {compatiblePackages: {"com.none": []}}, historical_patches: [{compatiblePackages: []}]
  }, JSON.stringify(result.errors));
  assert.ok(!f.reads.includes(key("patch-index.json")));
  assert.equal(f.reads.filter(value => value === key("patches/00000.json")).length, 1);
});

test("D1 compatibility searches older numbered shards and keeps D1-only patches intact", async t => {
  const {f, document, patches} = compatibilityFixture(t);
  delete document.manifest.files["patch-bundle-index.json"];
  delete document.files["patch-bundle-index.json"];
  document.manifest.files["patch-index.json"].bytes = 24 * 1024 * 1024;
  for (let i = 0; i < 4; i++)
    snapshotFile(f, document, "patches/0000" + i + ".json", patches.slice(i * 2, i * 2 + 2));
  f.objects.set("generations/test.json", JSON.stringify(document));
  f.add("patch", "retained", {...patches[0], id: 90, legacy_id: 90, bundle_fk: 1,
    catalog_id: "retained", compatiblePackages: patches[0].packages});
  const result = await f.graph(`{patch(where:{id:{_in:[1,3,8,90]}},order_by:{id:desc}){id compatiblePackages}
    refresh_jobs_by_pk(id:7){status}}`);
  assert.deepEqual(result.data?.patch, [
    {id: 90, compatiblePackages: patches[0].packages},
    ...[8, 3, 1].map(id => ({id, compatiblePackages: patches[id - 1].compatiblePackages}))
  ], JSON.stringify(result.errors));
  assert.ok(!f.reads.includes("objects/" + document.files["patch-index.json"]));
});

test("D1 compatibility shard reads share one GraphQL budget", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  const document = JSON.parse(f.objects.get("generations/test.json"));
  const [template] = JSON.parse(f.old.bodies["patches/00000.json"]);
  const bundles = [], pages = [], byBundle = {};
  const original = {"com.video": ["1.0", "2.0"]};
  f.sqlite.exec("DELETE FROM catalog_records WHERE kind IN ('bundle','patch','patch_package')");
  for (let i = 0; i < 25; i++) {
    const id = (i + 1).toString(16).padStart(24, "0");
    const bundle = {...f.old.bundle, id, legacy_id: i + 1, patch_count: 100};
    bundles.push(bundle);
    f.add("bundle", id, {...bundle, id: i + 1, catalog_id: id, source_fk: 1});
    const page = "patches/" + String(i).padStart(5, "0") + ".json";
    pages.push(page);
    byBundle[id] = [page];
    const rows = Array.from({length: 100}, (_, j) => {
      const row = {...template, id: id + ":" + j, legacy_id: i * 100 + j + 1, bundle_id: id,
        name: j ? "Other" : "Hide ads", packages: j ? [] : template.packages,
        compatiblePackages: j ? null : original};
      f.add("patch", row.id, {...row, id: row.legacy_id, catalog_id: row.id, bundle_fk: i + 1,
        compatiblePackages: row.packages});
      return row;
    });
    snapshotFile(f, document, page, rows);
  }
  snapshotFile(f, document, "bundles.json", bundles);
  snapshotFile(f, document, "patch-bundle-index.json", byBundle);
  snapshotFile(f, document, "patch-index.json", {pages, bundles: byBundle});
  snapshotFile(f, document, "search/1.json", {ads: pages});
  Object.assign(document.manifest.counts, {bundles: 25, patches: 2500});
  const keys = new Set(pages.map(page => "objects/" + document.files[page]));
  const where = 'where:{name:{_eq:"Hide ads"}}';
  const fields = "{id compatiblePackages}";
  const first = `patch(${where},limit:24)${fields}`;
  async function check(label, query, allowed = false) {
    await t.test(label, async () => {
      f.objects.set("generations/test.json", JSON.stringify(document));
      f.reads.length = 0;
      const result = await f.graph(`{${query}}`);
      assert.equal(f.reads.filter(key => keys.has(key)).length, 24, JSON.stringify(result.errors));
      if (!allowed) return assert.match(result.errors?.[0]?.message ?? "", /too many shards/);
      assert.equal(result.errors, undefined);
      assert.deepEqual(result.data.a, Array.from({length: 24}, (_, i) =>
        ({id: i * 100 + 1, compatiblePackages: original})));
      assert.deepEqual(result.data.b, result.data.a);
    });
  }
  await check("optimized root", `patch(${where})${fields}`);
  await check("overlapping aliases", `a:${first} b:${first}`, true);
  await check("distinct aliases", `a:${first} b:patch(${where},offset:24,limit:1)${fields}`);
  await check("mixed SQL page", `patch(${where})${fields} refresh_jobs_by_pk(id:7){status}`);
  await check("joined D1 rows", `patch(q:"ads")${fields}`);
  document.patch_indexes_aligned = true;
  await check("SQL page plus snapshot scan", `a:${first} b:patch(q:"ads",order_by:{id:desc},limit:1){id}`);
  // The binary search probes the middle shard even though its match was excluded.
  delete document.manifest.files["patch-bundle-index.json"];
  delete document.files["patch-bundle-index.json"];
  await check("legacy binary search", `patch(where:{name:{_eq:"Hide ads"},id:{_neq:1201}})${fields}`);
});

test("D1 mixed GraphQL roots page visible patch IDs without the snapshot index", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  const document = JSON.parse(f.objects.get("generations/test.json"));
  document.manifest.files["patch-index.json"].bytes = 24 * 1024 * 1024;
  f.objects.set("generations/test.json", JSON.stringify(document));
  const template = JSON.parse(f.sqlite.prepare("SELECT data FROM catalog_records WHERE kind='patch' LIMIT 1").get().data);
  for (const id of [4, 7, 10, 99]) f.add("patch", "p" + id, {...template, id, catalog_id: "p" + id, hidden: id === 7});
  const single = await f.graph("{patch(where:{id:{_eq:1}},limit:1){id} refresh_jobs_by_pk(id:7){status}}");
  assert.deepEqual(single.data, {patch: [{id: 1}], refresh_jobs_by_pk: null}, JSON.stringify(single.errors));
  const orders = ["[]", "[{}]", "{id:null}", "{id:asc_nulls_last}", "{id:desc_nulls_first}", "[{}, {id:desc_nulls_last}, {}]"];
  const windows = orders.map((order, i) => `p${i}:patch(where:{id:{_in:[99,4,7,10,2,2]}},
    order_by:${order},offset:1,limit:2){id}`);
  const result = await f.graph(`{${windows.join(" ")}
    same:patch(where:{_and:[{id:{_eq:1}}]},limit:1){id}
    range:patch(where:{id:{_gte:2,_lt:99,_neq:4}},order_by:{id:desc},limit:2){id}
    logical:patch(where:{_and:[{_or:[{id:{_eq:2}},{id:{_gt:4}}]},{_not:{id:{_gte:99}}}]},
      order_by:{id:desc_nulls_last},limit:2){id}
    empty:patch(where:{id:{_in:[]}},limit:1){id}
    all:patch(offset:2,limit:2){id}
    zero:patch(where:{id:{_eq:1}},limit:0){id}
    refresh_jobs_by_pk(id:7){status}
  }`);
  assert.equal(result.errors, undefined, JSON.stringify(result.errors));
  for (const [i, order] of orders.entries()) assert.deepEqual(result.data["p" + i].map(row => row.id),
    order.includes("desc") ? [10, 4] : [4, 10]);
  assert.deepEqual(result.data.same, single.data.patch);
  assert.deepEqual(result.data.range, [{id: 10}, {id: 2}]);
  assert.deepEqual(result.data.logical, result.data.range);
  assert.deepEqual(result.data.all, [{id: 4}, {id: 10}]);
  assert.deepEqual(result.data.empty, []);
  assert.deepEqual(result.data.zero, []);
  assert.ok(!f.reads.includes("objects/" + document.files["patch-index.json"]));
  const ids = [99, 4, ...Array.from({length: 80}, (_, i) => i + 200)];
  const large = await f.graph("{patch(where:{id:{_in:[" + ids.join(",") + "]}},order_by:{id:desc},limit:2){id}}");
  assert.deepEqual(large.data?.patch, [{id: 99}, {id: 4}], JSON.stringify(large.errors));
  assert.ok(f.queryLog.some(sql => sql.includes("json_extract(r.data,'$.id') IN (SELECT value FROM json_each(?))")));
  const costly = Array.from({length: 11}, (_, i) => `p${i}:patch(where:{id:{_gt:${i}}},offset:10000,limit:1){id}`);
  costly[0] = "p0:patch(where:{_and:[{id:{_gt:0}}]},offset:10000,limit:1){id}";
  const over = await f.graph(`{${costly.join(" ")} refresh_jobs_by_pk(id:7){status}}`);
  assert.match(over.errors[0].message, /database budget/);
});

function largePatchFixture(t) {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  const template = JSON.parse(f.sqlite.prepare("SELECT data FROM catalog_records WHERE kind='patch' LIMIT 1").get().data);
  for (let id = 3; id <= 5003; id++) f.add("patch", "p" + id, {...template, id, catalog_id: "p" + id,
    hidden: id === 5003, loader_excluded: id === 5002, description: id === 5000 ? null : template.description});
  return f;
}

function snapshotPatchIndexes(f, ids) {
  const document = JSON.parse(f.objects.get("generations/test.json"));
  const text = {name: "Hide ads", description: "Remove video advertisements"};
  const extrema = {min: text, max: text};
  snapshotFile(f, document, "patch-statistics.json", {
    count: ids.length, aggregate: {min: {id: ids[0]}, max: {id: ids.at(-1)},
      sum: {id: ids.reduce((total, id) => total + id, 0)}},
    text_extrema: {C: extrema, "en_US.utf8": extrema}
  });
  snapshotFile(f, document, "patch-name-ids.json", {"Hide ads": ids});
  const page = "patches/00000.json";
  snapshotFile(f, document, page, JSON.parse(f.old.bodies[page]).filter(row => ids.includes(row.legacy_id)));
  document.manifest.counts.patches = ids.length;
  f.objects.set("generations/test.json", JSON.stringify(document));
}

test("D1 uses compact statistics when publication confirmed the public inventory", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  snapshotPatchIndexes(f, [1, 2]);
  const key = "generations/test.json";
  const document = JSON.parse(f.objects.get(key));
  document.patch_indexes_aligned = true;
  f.objects.set(key, JSON.stringify(document));
  const fields = "aggregate{sum{id} min{name} max{id}}";
  const result = await f.graph(`{all:patch_aggregate{${fields}}
    named:patch_aggregate(where:{name:{_eq:"Hide ads"}}){${fields}}}`);
  const expected = {aggregate: {sum: {id: 3}, min: {name: "Hide ads"}, max: {id: 2}}};
  assert.deepEqual(result.data, {all: expected, named: expected}, JSON.stringify(result.errors));
  for (const name of ["patch-statistics.json", "patch-name-ids.json"])
    assert.ok(f.reads.includes("objects/" + document.files[name]));
  assert.ok(!f.queryLog.some(sql => sql.includes("loader_excluded")));
});

test("D1 recovered patch statistics use the same visible inventory as counts and nodes", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  snapshotPatchIndexes(f, [1]);
  const fields = "aggregate{count sum{id bundle_fk} min{id name} max{id} avg{id} variance{id} var_pop{id}} nodes{id}";
  const nodes = [{id: 1}, {id: 2}];
  const expected = {aggregate: {count: 2, sum: {id: 3, bundle_fk: 3}, min: {id: 1, name: "Hide ads"},
    max: {id: 2}, avg: {id: 1.5}, variance: {id: 0.5}, var_pop: {id: 0.25}}, nodes};
  for (const extra of ["", "refresh_jobs_by_pk(id:7){status}"]) {
    const result = await f.graph(`{
      all:patch_aggregate{${fields}}
      named:patch_aggregate(where:{name:{_eq:"Hide ads"}}){${fields}}
      patch(where:{name:{_eq:"Hide ads"}}){id} ${extra}
    }`);
    assert.deepEqual(result.data?.all, expected, JSON.stringify(result.errors));
    assert.deepEqual(result.data.named, expected);
    assert.deepEqual(result.data.patch, nodes);
  }
  const fallback = await f.graph(`{
    patch(where:{name:{_eq:"Hide ads",_ilike:"%ads%"}}){id}
    patch_aggregate(where:{name:{_eq:"Hide ads",_ilike:"%ads%"}}){aggregate{count sum{id}} nodes{id}}
  }`);
  assert.deepEqual(fallback.data, {patch: nodes, patch_aggregate: {aggregate: {count: 2, sum: {id: 3}}, nodes}},
    JSON.stringify(fallback.errors));
});

test("D1 indexed patch statistics reject equal-sized but different public inventories", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  snapshotPatchIndexes(f, [1, 2]);
  f.sqlite.exec(`UPDATE catalog_records SET data=json_set(data,'$.availability','unavailable')
      WHERE kind='bundle' AND json_extract(data,'$.id')=2;
    UPDATE catalog_records SET data=json_set(data,'$.description','Zed') WHERE kind='patch'`);
  const template = JSON.parse(f.sqlite.prepare("SELECT data FROM catalog_records WHERE kind='patch' AND json_extract(data,'$.id')=1").get().data);
  for (const id of [3, 4, 5, 6]) f.add("patch", "p" + id, {...template, id, catalog_id: "p" + id,
    description: "apple", hidden: id === 3, loader_excluded: id === 4}, id === 6 ? 2 : 1);
  for (const [locale, min, max] of [["en_US.utf8", "apple", "Zed"], ["C", "Zed", "apple"]]) {
    f.env.POSTGRES_LOCALE = locale;
    const fields = "aggregate{count sum{id} min{description} max{id description}} nodes{id}";
    const result = await f.graph(`{all:patch_aggregate{${fields}}
      named:patch_aggregate(where:{name:{_eq:"Hide ads"}}){${fields}} refresh_jobs_by_pk(id:7){status}}`);
    const expected = {aggregate: {count: 2, sum: {id: 6}, min: {description: min}, max: {id: 5, description: max}},
      nodes: [{id: 1}, {id: 5}]};
    assert.deepEqual(result.data?.all, expected, JSON.stringify(result.errors));
    assert.deepEqual(result.data.named, expected);
  }
});

test("D1 indexed patch statistics include names missing from the snapshot and exclude retired names", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  snapshotPatchIndexes(f, [1, 2]);
  f.sqlite.exec("UPDATE catalog_records SET data=json_set(data,'$.name','Recovered') WHERE kind='patch'");
  const fields = "aggregate{count sum{id} min{name} max{id name} stddev_samp{id}}";
  const result = await f.graph(`{all:patch_aggregate{${fields}}
    restored:patch_aggregate(where:{name:{_eq:"Recovered"}}){${fields}}
    absent:patch_aggregate(where:{name:{_eq:"Hide ads"}}){${fields}}}`);
  const expected = {aggregate: {count: 2, sum: {id: 3}, min: {name: "Recovered"},
    max: {id: 2, name: "Recovered"}, stddev_samp: {id: Math.sqrt(0.5)}}};
  assert.deepEqual(result.data?.all, expected, JSON.stringify(result.errors));
  assert.deepEqual(result.data.restored, expected);
  assert.deepEqual(result.data.absent, {aggregate: {count: 0, sum: {id: null}, min: {name: null},
    max: {id: null, name: null}, stddev_samp: {id: null}}});
});

test("D1 indexed patch statistics keep large IDs precise and compare legacy keys in the request locale", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  snapshotPatchIndexes(f, [1, 2]);
  f.sqlite.exec(`UPDATE catalog_records SET data=json_set(data,'$.id',2147483645+json_extract(data,'$.id'))
    WHERE kind='patch'`);
  const result = await f.graph(`{patch_aggregate{aggregate{sum{id} variance{id} stddev_pop{id}
    min{catalog_id} max{catalog_id}}}}`);
  assert.deepEqual(result.data?.patch_aggregate.aggregate, {
    sum: {id: 4294967293}, variance: {id: 0.5}, stddev_pop: {id: 0.5},
    min: {catalog_id: f.old.bundle.id + ":0"}, max: {catalog_id: f.old.dev.id + ":0"}
  }, JSON.stringify(result.errors));
  assert.ok(!f.queryLog.some(sql => sql.startsWith("SELECT DISTINCT r.record_key")));
  f.add("patch", "Zed", {id: 3, catalog_id: "Zed", bundle_fk: 1, bundle_id: f.old.bundle.id});
  const legacy = await f.graph("{patch_aggregate{aggregate{min{catalog_id} max{catalog_id}}}}");
  assert.deepEqual(legacy.data?.patch_aggregate.aggregate,
    {min: {catalog_id: f.old.bundle.id + ":0"}, max: {catalog_id: "Zed"}}, JSON.stringify(legacy.errors));
});

test("D1 indexed patch statistics stay bounded above the patch body ceiling and share aliases", async t => {
  const f = largePatchFixture(t);
  snapshotPatchIndexes(f, Array.from({length: 5001}, (_, i) => i + 1));
  const fields = "aggregate{count sum{id} min{name} max{id}}";
  const result = await f.graph(`{all:patch_aggregate{${fields}} again:patch_aggregate{${fields}}
    named:patch_aggregate(where:{name:{_eq:"Hide ads"}}){${fields}} refresh_jobs_by_pk(id:7){status}}`);
  const expected = {aggregate: {count: 5001, sum: {id: 12507501}, min: {name: "Hide ads"}, max: {id: 5001}}};
  assert.deepEqual(result.data?.all, expected, JSON.stringify(result.errors));
  assert.deepEqual(result.data.again, expected);
  assert.deepEqual(result.data.named, expected);
  assert.ok(!f.queryLog.some(sql => sql.startsWith("SELECT r.data")));
  assert.ok(!f.reads.some(key => key.startsWith("objects/")));
  assert.ok(f.queryLog.filter(sql => sql.includes("loader_excluded")).length <= 5);
  f.sqlite.exec(`UPDATE catalog_records SET data=json_set(data,'$.description',printf('item%04d',json_extract(data,'$.id')))
    WHERE kind='patch'`);
  const text = await f.graph("{patch_aggregate{aggregate{min{description} max{description}}}}");
  assert.deepEqual(text.data?.patch_aggregate.aggregate,
    {min: {description: "item0001"}, max: {description: "item5001"}}, JSON.stringify(text.errors));
  assert.equal(f.queryLog.filter(sql => sql.startsWith("SELECT DISTINCT json_extract(r.data,'$.description')")).length, 2);
  const broad = await f.graph("{patch_aggregate(where:{id:{_gt:0}}){aggregate{count sum{id}}}}");
  assert.match(broad.errors[0].message, /catalog budget/);
  assert.equal(broad.data.patch_aggregate.aggregate.count, 5001);
});

test("D1 narrows patch reads by mandatory descriptions from current visible bundles", async t => {
  const f = largePatchFixture(t);
  // Both snapshot bundles match, but only patch 2 still belongs to a matching D1 bundle.
  f.sqlite.exec(`UPDATE catalog_records SET data=json_set(data,'$.description','Audio patches')
    WHERE kind='bundle' AND json_extract(data,'$.id')=1`);
  const result = await f.graph(`{
    patch_aggregate(where:{bundle:{description:{_ilike:"%video%"}}}){aggregate{count}}
    patch(where:{_and:[{bundle:{description:{_ilike:"%patches%"}}},
      {bundle:{_and:[{description:{_ilike:"%video%"}}]}}]},order_by:{name:asc}){id}
  }`);
  assert.deepEqual(result.data, {patch_aggregate: {aggregate: {count: 1}}, patch: [{id: 2}]},
    JSON.stringify(result.errors));
});

test("D1 mixed unbounded patch aggregates push each supported predicate into the visible query", async t => {
  const f = largePatchFixture(t);
  const predicates = [
    ["id:{_in:[1]}", [1]],
    ["id:{_in:[5001,5002,5003,5001]}", [5001]],
    ["id:{_in:[]}", []],
    ["_and:[{_or:[{id:{_lte:2}},{id:{_gte:5000}}]},{_not:{id:{_eq:2}}}],id:{_nin:[5000]}", [1, 5001]],
    ['catalog_id:{_eq:"p4999"}', [4999]],
    ["bundle:{is_prerelease:{_eq:true}}", [2]],
    ["description:{_is_null:true}", [5000]]
  ];
  for (const [where, ids] of predicates) {
    const field = `patch_aggregate(where:{${where}}){aggregate{count} nodes{id}}`;
    const expected = {aggregate: {count: ids.length}, nodes: ids.map(id => ({id}))};
    const direct = await f.graph(`{${field}}`);
    assert.deepEqual(direct.data?.patch_aggregate, expected, JSON.stringify(direct.errors));
    const mixed = await f.graph(`{${field} refresh_jobs_by_pk(id:7){status}}`);
    assert.deepEqual(mixed.data, {patch_aggregate: expected, refresh_jobs_by_pk: null},
      JSON.stringify({where, errors: mixed.errors}));
  }
});

test("D1 mixed scalar patch nodes do not load the graph for SQL relationship predicates", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  const document = JSON.parse(f.objects.get("generations/test.json"));
  for (const key of ["sources.json", "bundles.json", "patch-index.json"])
    document.manifest.files[key].bytes = 24 * 1024 * 1024;
  f.objects.set("generations/test.json", JSON.stringify(document));
  const result = await f.graph(`{
    patch_aggregate(where:{patch_packages:{package:{version:{_eq:"1.0"}}}}){
      aggregate{count} nodes{id bundle @skip(if:true){id} compatiblePackages @skip(if:true)}}
    refresh_jobs_by_pk(id:7){status}
  }`);
  assert.deepEqual(result.data, {patch_aggregate: {aggregate: {count: 2}, nodes: [{id: 1}, {id: 2}]},
    refresh_jobs_by_pk: null}, JSON.stringify(result.errors));
  assert.ok(!f.queryLog.some(sql => sql.startsWith("SELECT r.record_key,r.data FROM catalog_records")));
  assert.ok(!f.reads.some(key => key.startsWith("objects/")));
});

test("D1 mixed unbounded patch aliases share counts and pages without capping the count", async t => {
  const f = largePatchFixture(t);
  const window = "where:{id:{_gt:0}},order_by:{id:desc}";
  const result = await f.graph(`{
    patch(${window}){id}
    first:patch_aggregate(${window}){aggregate{count} nodes{id}}
    second:patch_aggregate(${window}){aggregate{count} nodes{id}}
    bundle_aggregate{aggregate{count(columns:[icon_url])}}
  }`);
  const nodes = Array.from({length: 25}, (_, i) => ({id: 5001 - i}));
  const expected = {aggregate: {count: 5001}, nodes};
  assert.deepEqual(result.data?.first, expected, JSON.stringify(result.errors));
  assert.deepEqual(result.data.second, expected);
  assert.deepEqual(result.data.patch, nodes);
  assert.equal(f.queryLog.filter(sql => sql.includes("loader_excluded")).length, 2);
  const ordered = await f.graph(`{
    patch(order_by:{bundle_fk:desc},limit:1){id}
    ranked:patch_aggregate(order_by:{bundle_fk:desc},limit:1){aggregate{count} nodes{id}}
    refresh_jobs_by_pk(id:7){status}
  }`);
  assert.deepEqual(ordered.data, {patch: [{id: 2}], ranked: {aggregate: {count: 1}, nodes: [{id: 2}]},
    refresh_jobs_by_pk: null}, JSON.stringify(ordered.errors));
});

test("D1 mixed unbounded statistics use the whole filtered suffix and preserve offset charges", async t => {
  const f = largePatchFixture(t);
  const result = await f.graph(`{
    stats:patch_aggregate(where:{id:{_lte:33}},offset:2,order_by:{id:desc}){
      aggregate{count names:count(columns:[name],distinct:true) sum{id bundle_fk} min{id} max{id}} nodes{id}}
    all:patch_aggregate{aggregate{count described:count(columns:[description]) owners:count(columns:[bundle_fk],distinct:true)}}
    empty:patch_aggregate(where:{id:{_gt:5001}}){aggregate{count sum{id}} nodes{id}}
    refresh_jobs_by_pk(id:7){status}
  }`);
  assert.deepEqual(result.data, {
    stats: {aggregate: {count: 31, names: 1, sum: {id: 496, bundle_fk: 32}, min: {id: 1}, max: {id: 31}},
      nodes: Array.from({length: 25}, (_, i) => ({id: 31 - i}))},
    all: {aggregate: {count: 5001, described: 5000, owners: 2}},
    empty: {aggregate: {count: 0, sum: {id: null}}, nodes: []}, refresh_jobs_by_pk: null
  }, JSON.stringify(result.errors));
  const broad = await f.graph("{patch_aggregate(where:{id:{_gt:0}}){aggregate{count sum{id}}}}");
  assert.match(broad.errors[0].message, /catalog budget/);
  assert.equal(broad.data.patch_aggregate.aggregate.count, 5001);
  const costly = Array.from({length: 11}, (_, i) =>
    `p${i}:patch_aggregate(where:{id:{_gt:${i}}},offset:10000){aggregate{count}}`);
  const over = await f.graph(`{${costly.join(" ")} refresh_jobs_by_pk(id:7){status}}`);
  assert.match(over.errors[0].message, /database budget/);
});

test("D1 mixed unbounded patch aggregates keep fallback membership and snapshot compatibility", async t => {
  const f = largePatchFixture(t);
  const ids = [1, 5001, ...Array.from({length: 80}, (_, i) => i + 6000)];
  const result = await f.graph(`{patch_aggregate(where:{id:{_in:[${ids}]},name:{_ilike:"%ads%"}}){
    aggregate{count sum{id}} nodes{id}} refresh_jobs_by_pk(id:7){status}}`);
  assert.deepEqual(result.data?.patch_aggregate, {aggregate: {count: 2, sum: {id: 5002}}, nodes: [{id: 1}, {id: 5001}]},
    JSON.stringify(result.errors));
  const {f: small, patches} = compatibilityFixture(t);
  const mixed = await small.graph(`{patch_aggregate(where:{id:{_in:[1,3]}}){
    aggregate{count} nodes{id compatiblePackages bundle{id}}} refresh_jobs_by_pk(id:7){status}}`);
  assert.deepEqual(mixed.data?.patch_aggregate, {aggregate: {count: 2},
    nodes: [1, 3].map(id => ({id, compatiblePackages: patches[id - 1].compatiblePackages, bundle: {id: 1}}))},
    JSON.stringify(mixed.errors));
});

test("D1 mixed patch aggregates share a bounded visible window with lists and aliases", async t => {
  const f = largePatchFixture(t);
  for (const extra of ["", "refresh_jobs_by_pk(id:7){status}", "bundle_aggregate{aggregate{count(columns:[icon_url])}}"]) {
    const result = await f.graph(`{patch_aggregate(limit:1){aggregate{count} nodes{id}} ${extra}}`);
    assert.deepEqual(result.data?.patch_aggregate, {aggregate: {count: 1}, nodes: [{id: 1}]}, JSON.stringify(result.errors));
  }
  f.queryLog.length = 0;
  const window = "offset:1,limit:2,order_by:[{}, {id:desc_nulls_last}]";
  const result = await f.graph(`{
    patch(${window}){id}
    first:patch_aggregate(${window}){aggregate{count names:count(columns:[name],distinct:true)
      detailed:count(columns:[description]) sum{id}} nodes{id}}
    second:patch_aggregate(${window}){aggregate{count} nodes{id}}
    zero:patch_aggregate(limit:0){aggregate{count} nodes{id}}
    historical_patches(limit:2,order_by:{id:desc}){id}
    refresh_jobs_by_pk(id:7){status}
  }`);
  const nodes = [{id: 5000}, {id: 4999}];
  assert.deepEqual(result.data, {
    patch: nodes,
    first: {aggregate: {count: 2, names: 1, detailed: 1, sum: {id: 9999}}, nodes},
    second: {aggregate: {count: 2}, nodes},
    zero: {aggregate: {count: 0}, nodes: []},
    historical_patches: [{id: 5003}, {id: 5002}], refresh_jobs_by_pk: null
  }, JSON.stringify(result.errors));
  assert.equal(f.queryLog.filter(sql => sql.includes("loader_excluded")).length, 1);
  const costly = Array.from({length: 11}, (_, i) =>
    `p${i}:patch_aggregate(where:{id:{_gt:${i}}},offset:10000,limit:1){aggregate{count}}`);
  const over = await f.graph(`{${costly.join(" ")} refresh_jobs_by_pk(id:7){status}}`);
  assert.match(over.errors[0].message, /database budget/);
});

test("D1 mixed patch aggregates distinguish an explicit limit from the default node page", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  for (let id = 3; id <= 33; id++) f.add("patch", "p" + id, {id, catalog_id: "p" + id,
    bundle_fk: 1, bundle_id: f.old.bundle.id, packages: []});
  const result = await f.graph(`{
    page:patch_aggregate(offset:2,limit:28,order_by:{id:desc}){aggregate{count} nodes{id}}
    tail:patch_aggregate(offset:2,order_by:{id:desc}){aggregate{count} nodes{id}}
    refresh_jobs_by_pk(id:7){status}
  }`);
  const nodes = Array.from({length: 28}, (_, i) => ({id: 31 - i}));
  assert.deepEqual(result.data?.page, {aggregate: {count: 28}, nodes}, JSON.stringify(result.errors));
  assert.deepEqual(result.data.tail, {aggregate: {count: 31}, nodes: nodes.slice(0, 25)});
});

test("D1 repeated compatibility entries keep their JSON but link each patch and package only once", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  const document = JSON.parse(f.objects.get("generations/test.json"));
  const page = "patches/00000.json";
  const patches = JSON.parse(f.old.bodies[page]);
  const [patch] = patches;
  patch.compatiblePackages = [...patch.packages, {name: "com.video", versions: ["2.0"]}];
  patch.packages = patch.compatiblePackages.map(pkg => ({...pkg, app_name: "Video", icon_url: null}));
  snapshotFile(f, document, page, patches);
  f.objects.set("generations/test.json", JSON.stringify(document));
  f.sqlite.prepare("UPDATE catalog_records SET data=? WHERE kind='patch' AND record_key=?").run(
    JSON.stringify({...patch, id: 1, catalog_id: patch.id, bundle_fk: 1, compatiblePackages: patch.packages}), patch.id);
  const fields = `
    patch(where:{id:{_eq:1}}){compatiblePackages patch_packages{package_fk} patch_packages_aggregate{aggregate{count}}}
    package_by_pk(id:2){patch_packages{patch_fk} patch_packages_aggregate{aggregate{count}}}
    patch_package(where:{patch_fk:{_eq:1}}){package_fk}
    historical_patches(where:{id:{_eq:1}}){compatiblePackages patch_packages{package_fk}}`;
  const links = [{package_fk: 1}, {package_fk: 2}];
  const count = {aggregate: {count: 2}};
  const direct = await f.graph(`{${fields}}`);
  assert.deepEqual(direct.data, {
    patch: [{compatiblePackages: patch.compatiblePackages, patch_packages: links, patch_packages_aggregate: count}],
    package_by_pk: {patch_packages: [{patch_fk: 1}, {patch_fk: 2}], patch_packages_aggregate: count},
    patch_package: links,
    historical_patches: [{compatiblePackages: patch.packages, patch_packages: links}]
  }, JSON.stringify(direct.errors));
  const mixed = await f.graph(`{${fields} refresh_jobs_by_pk(id:7){status}}`);
  assert.deepEqual(mixed.data, {...direct.data, refresh_jobs_by_pk: null}, JSON.stringify(mixed.errors));
  const filtered = await f.graph(`{patch(where:{patch_packages_aggregate:{count:{predicate:{_eq:2}}}},limit:1){id}}`);
  assert.deepEqual(filtered.data, {patch: [{id: 1}]}, JSON.stringify(filtered.errors));
});
