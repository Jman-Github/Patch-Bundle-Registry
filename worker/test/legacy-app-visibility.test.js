import assert from "node:assert/strict";
import test from "node:test";
import { readFile } from "node:fs/promises";
import { runInNewContext } from "node:vm";
import { ApiCatalog } from "../../shared/api-catalog.js";
import { Catalog, compareReleaseDates, mayHaveInternalPatches, releaseTimestamp } from "../../shared/catalog.js";
import { appBundleIds, filterApps } from "../../shared/apps.js";
import worker from "../src/index.js";
import { d1Fixture } from "./d1-fixture.js";
import { fixture } from "./fixture.js";

const books = "com.example.books", id = "a".repeat(24), page = "patches/00000.json";
const info = {package_name: books, app_name: "Reader", icon_url: null, metadata_source: "manual"};
const pkg = (...versions) => ({name: books, app_name: info.app_name, icon_url: null, versions});
const hidden = {hidden: true, packages: [pkg("1.0")]};
const mixed = [hidden, {hidden: true, packages: [pkg()]}, {loader_excluded: true, packages: [pkg("4.0")]},
  {packages: [pkg("2.0"), pkg("2.0", "3.0")]}, {packages: [pkg("3.0")]}];

// The pre-isolation publisher counted a patch once per package, including hidden exports.
function snapshot(exports, extra = {}, type = "ReSeam:v1") {
  const base = fixture();
  const names = [...new Set(exports.flatMap(patch => patch.packages.map(pkg => pkg.name)))].sort();
  const bundle = {...base.bundle, bundle_type: type, ecosystem: type.split(":")[0].toLowerCase(),
    packages: names, patch_count: exports.length};
  const patches = exports.map((row, index) => ({...JSON.parse(base.bodies[page])[0], id: id + ":" + index,
    legacy_id: index + 1, hidden: false, ...row}));
  const packages = patches.flatMap(patch => patch.packages);
  const versions = [...new Set(packages.flatMap(row => row.versions))].sort();
  const unrestricted = packages.some(row => !row.versions.length);
  const ref = {bundle_id: id, versions, unrestricted, patch_count: patches.length};
  const app = {...info, versions, unrestricted, patch_count: patches.length, bundle_count: 1, bundles: [ref]};
  const records = [...versions, ...(unrestricted ? [null] : [])].map((version, i) =>
    ({id: i + 1, name: books, app_name: info.app_name, icon_url: null, version}));
  const postings = {[id]: [page]};
  return fixture({"bundles.json": [bundle], "app-bundles.json": [bundle], ["bundles/" + id + ".json"]: bundle,
    "apps.json": [app], ["bundle-apps/" + id + ".json"]: [{...info, ...ref}],
    "packages.json": [pkg(...versions)], "package-records.json": records, [page]: patches,
    "patch-bundle-index.json": postings, "patch-index.json": {pages: [page], bundles: postings, packages: {[books]: [page]},
      patch_ids: Object.fromEntries(patches.map(p => [p.legacy_id, [page]]))},
    "patch-statistics.json": {count: patches.length, aggregate: {max: {hidden: true}}}, ...extra});
}

function database(t, state) {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  const read = name => JSON.parse(state.bodies[name]);
  const files = {};
  for (const [name, {sha256}] of Object.entries(state.manifest.files)) {
    files[name] = sha256;
    f.objects.set("objects/" + sha256, state.bodies[name]);
  }
  f.objects.set("generations/test.json", JSON.stringify({manifest: state.manifest, files}));
  f.sqlite.exec("DELETE FROM catalog_records WHERE kind IN ('bundle','patch','patch_package','package')");
  f.add("bundle", id, {...read("bundles.json")[0], catalog_id: id, id: 1, source_fk: 1});
  f.add("app", books, read("apps.json")[0]);
  const records = read("package-records.json");
  for (const row of records) f.add("package", String(row.id), row);
  for (const patch of read(page)) {
    f.add("patch", patch.id, {...patch, id: patch.legacy_id, catalog_id: patch.id, bundle_fk: 1,
      compatiblePackages: patch.packages});
    for (const row of records) if (patch.packages.some(p => p.versions.length ? p.versions.includes(row.version) : row.version === null))
      f.add("patch_package", patch.legacy_id + ":" + row.id, {patch_id: patch.id, patch_fk: patch.legacy_id, package_fk: row.id});
  }
  return f;
}

async function get(state, path, status = 200) {
  const response = await worker.fetch(new Request("https://api.test" + path), state.env);
  const body = await response.json();
  assert.equal(response.status, status, path + ": " + JSON.stringify(body));
  return body;
}

for (const backend of ["snapshot", "D1"]) {
  const prepare = (t, rows) => backend === "snapshot" ? snapshot(rows) : database(t, snapshot(rows));
  test(backend + " excludes hidden-only legacy Reseam apps from both sides of the relationship", async t => {
    const state = prepare(t, [hidden]);
    assert.equal((await get(state, "/apps/" + books + "/patches?app_version=1.0")).total, 0);
    assert.equal((await get(state, "/packages?q=books")).total, 0);
    assert.equal((await get(state, "/apps?package=Reader@1.0")).total, 0);
    assert.equal((await get(state, "/apps")).total, 0);
    await get(state, "/apps/" + books, 404);
    await get(state, "/apps/" + books + "/bundles?package=Reader@1.0", 404);
    assert.equal((await get(state, "/bundles/" + id + "/apps")).total, 0);
    assert.equal((await get(state, "/bundles/" + id)).app_count, 0);
  });

  test(backend + " rebuilds legacy app compatibility from distinct public patches", async t => {
    const state = prepare(t, mixed);
    for (const query of ["package=Reader@1.0", "package=Reader@9", "app_version=4.0", "app_version=1.0"])
      assert.equal((await get(state, "/apps?" + query)).total, 0, query);
    const expected = {versions: ["2.0", "3.0"], unrestricted: false, patch_count: 2};
    const summary = await get(state, "/apps/" + books);
    assert.deepEqual(summary, {...info, ...expected, source_count: 1, bundle_count: 1,
      bundles_url: "/apps/" + books + "/bundles", patches_url: "/apps/" + books + "/patches"});
    const supporting = await get(state, "/apps/" + books + "/bundles?package=reader@2.0");
    const ref = {...expected, bundle_id: id, metadata_status: "verified"};
    assert.deepEqual(supporting.data[0].app_compatibility, ref);
    assert.deepEqual((await get(state, "/bundles/" + id + "/apps")).data, [{...info, ...ref}]);
    const any = prepare(t, [...mixed, {packages: [pkg()]}]);
    const [app] = (await get(any, "/apps?app_version=9")).data;
    assert.deepEqual(app.versions, expected.versions);
    assert.equal(app.unrestricted, true);
    assert.equal(app.patch_count, 3);
  });
}

test("Website app history and filtering ignore hidden-only legacy compatibility", async () => {
  const state = snapshot(mixed);
  const catalog = await new Catalog(state.env.DATA_BASE_URL, state.env.FETCH, false).initialize();
  const apps = await catalog.apps(), bundles = await catalog.bundles();
  const filters = {packageQuery: "Reader@1.0"};
  assert.deepEqual([...appBundleIds(apps, filters)], []);
  assert.deepEqual(filterApps(apps, bundles, filters), []);
  assert.deepEqual([...appBundleIds(apps, {packageQuery: "Reader@2.0"})], [id]);
  assert.equal(filterApps(apps, bundles)[0].patch_count, 2);
  assert.deepEqual(filterApps(apps, bundles)[0].versions, ["2.0", "3.0"]);
});

test("Legacy verification reads only selected bundle postings and respects the shard budget", async () => {
  const one = snapshot([hidden]);
  const other = "b".repeat(24), history = Array.from({length: 25}, (_, i) => `patches/${i + 1}.json`);
  const [app] = JSON.parse(one.bodies["apps.json"]), [bundle] = JSON.parse(one.bodies["bundles.json"]);
  const rows = [bundle, {...bundle, id: other, is_latest: false, channels: []}];
  const state = snapshot([hidden], {"bundles.json": rows, "app-bundles.json": rows,
    "apps.json": [app, {...app, app_name: "Other", package_name: "com.other", bundles: [{...app.bundles[0], bundle_id: other}]}],
    "patch-bundle-index.json": {[id]: [page], [other]: history}});
  for (const path of ["/apps?release=latest", "/apps?package=Reader@1.0", "/apps?q=books"])
    assert.equal((await get(state, path)).total, 0, path);
  await get(state, "/apps/" + books + "/bundles", 404);
  assert.equal(state.requests.filter(url => url.endsWith(page)).length, 4);
  assert.ok(!state.requests.some(url => url.endsWith("/patch-index.json")));
  assert.match((await get(state, "/apps", 422)).error, /too many shards/);
});

for (const [label, query, expected] of [
  ["membership", "bundle(where:{id:{_in:[1]},patch_count:{_eq:1}}){id}", {bundle: [{id: 1}]}],
  ["aggregate filter", `source(where:{bundles_aggregate:{count:{filter:{id:{_eq:1},patch_count:{_eq:1}},
    predicate:{_gt:0}}}}){id}`, {source: [{id: 1}]}],
  ["aggregate argument", `source(where:{bundles_aggregate:{sum:{arguments:patch_count,
    filter:{_and:[{id:{_in:[1,2]}},{id:{_in:[1]}}]},predicate:{_eq:1}}}}){id}`, {source: [{id: 1}]}],
]) test("Static legacy counts narrow before checking " + label, async () => {
  const exports = [hidden, {packages: []}];
  const [bundle] = JSON.parse(snapshot(exports).bodies["bundles.json"]);
  const history = Array.from({length: 25}, (_, i) => `patches/${i + 1}.json`);
  const rows = [bundle, {...bundle, id: other, legacy_id: 2, is_latest: false, channels: []}];
  const state = snapshot(exports, {"bundles.json": rows,
    "patch-bundle-index.json": {[id]: [page], [other]: history}});
  assert.deepEqual(await graph(state, query), expected);
  assert.equal(state.requests.filter(url => url.endsWith(page)).length, 1);
  assert.ok(!state.requests.some(url => history.some(name => url.endsWith(name))));
});

test("Empty bundle equalities stop before loading legacy counts and relationships", async () => {
  const state = snapshot(mixed);
  assert.deepEqual(await graph(state, `bundle(where:{id:{_eq:99},patch_count:{_eq:2},patches:{id:{_eq:1}}}){id}
    bundle_aggregate(where:{version:{_eq:"absent"}}){aggregate{count sum{patch_count}}}`),
    {bundle: [], bundle_aggregate: {aggregate: {count: 0, sum: {patch_count: null}}}});
  assert.ok(!state.requests.some(url => url.endsWith(page)));
});

test("Static startup checks 25 indexed current shards without lifting the Worker limit", async () => {
  const rows = [...Array(24).fill(hidden), {packages: [pkg("2.0")]}];
  const patches = JSON.parse(snapshot(rows).bodies[page]);
  const pages = patches.map((_, i) => "patches/" + String(i).padStart(5, "0") + ".json");
  const state = snapshot(rows, {"patch-bundle-index.json": {[id]: pages},
    ...Object.fromEntries(pages.map((name, i) => [name, [patches[i]]]))});
  assert.match((await get(state, "/bundles?limit=1", 422)).error, /too many shards/);
  assert.ok(!state.requests.some(url => url.includes("/patches/")));
  const catalog = await new Catalog(state.env.DATA_BASE_URL, state.env.FETCH, false).initialize();
  const [[bundle], apps] = await Promise.all([catalog.bundles(), catalog.apps({deferCompatibility: true})]);
  assert.deepEqual([bundle.patch_count, bundle.packages], [1, [books]]);
  assert.deepEqual((await catalog.checkedApps(apps, [bundle]))[0].versions, ["2.0"]);
  assert.equal(state.requests.filter(url => url.includes("/patches/")).length, 25);
});

test("Missing apps.json reconstructs version-only app and supporting-bundle queries", async () => {
  const bundle = {...fixture().bundle, bundle_type: "Reseam"};
  const state = fixture({"bundles.json": [bundle], ["bundles/" + id + ".json"]: bundle});
  for (const path of ["/apps?app_version=1.0", "/apps?package=com.video@1.0", "/apps?package=1.0",
    "/apps/com.video/bundles?app_version=1.0"]) {
    const result = await get(state, path);
    assert.equal(result.total, 1, path);
    assert.deepEqual((result.data[0].app_compatibility ?? result.data[0]).versions, ["1.0", "2.0"]);
  }
  assert.equal((await get(state, "/apps?app_version=9.0")).total, 0);
});

test("Missing apps.json defers version filters until the selected public links are known", async () => {
  const base = fixture(), bundle = {...base.bundle, bundle_type: "Reseam"};
  const [patch] = JSON.parse(base.bodies[page]);
  const history = Array.from({length: 25}, (_, i) => "patches/old" + i + ".json");
  const unrelated = {...bundle, id: other, packages: ["com.other"], is_latest: false, version: "old"};
  const state = fixture({"bundles.json": [bundle, unrelated], ["bundles/" + id + ".json"]: bundle,
    "packages.json": [...patch.packages, {name: "com.other", versions: ["9.0"]}],
    "patch-bundle-index.json": {[id]: [page], [other]: history},
    [page]: [patch, {...patch, id: id + ":1", hidden: true, packages: [{name: "com.video", versions: []}]}]});
  const versions = ["1.0", "2.0"];
  assert.deepEqual((await get(state, "/apps/com.video")).versions, versions);
  assert.deepEqual((await get(state, "/bundles/" + id + "/apps")).data[0].versions, versions);
  for (const filter of ["app_version=1.0&release=latest", "package=com.video@1.0", "package=1.0&version=v1",
    "app_version=2.0&q=video", "package=com.video"]) {
    const result = await get(state, "/apps?" + filter);
    assert.deepEqual(result.data.map(row => row.versions), [versions], filter);
  }
  const result = await get(state, "/apps/com.video/bundles?app_version=1.0");
  assert.deepEqual(result.data[0].app_compatibility.versions, versions);
  for (const filter of ["app_version=1&q=video", "package=com.video@9.0", "package=missing@1.0", "q=missing&app_version=2.0"])
    assert.equal((await get(state, "/apps?" + filter)).total, 0, filter);
  await get(state, "/apps/com.video/bundles?app_version=9.0", 404);
  const catalog = await new Catalog(state.env.DATA_BASE_URL, state.env.FETCH, false).initialize();
  const bundles = await catalog.bundles(), apps = await catalog.apps({deferCompatibility: true});
  const filters = {packageQuery: "com.video@1.0"};
  assert.deepEqual(filterApps(apps, bundles, filters), []);
  const checked = await catalog.checkedApps(apps, bundles, () => appBundleIds(apps, filters));
  assert.deepEqual(filterApps(checked, bundles, filters)[0].versions, versions);
  assert.ok(!state.requests.some(url => history.some(shard => url.endsWith(shard))));
});

test("An exact app lookup reuses compact package names when apps.json is missing", async () => {
  const bundle = {...fixture().bundle, availability: "available", bundle_type: "Morphe:V1"};
  const state = fixture({"app-bundles.json": [bundle], ["bundles/" + id + ".json"]: bundle});
  state.manifest.files["bundles.json"].bytes = 24 * 1024 * 1024;
  const result = await get(state, "/apps/com.video/bundles?app_version=2.0");
  assert.deepEqual(result.data.map(row => row.id), [id]);
  assert.ok(!state.requests.some(url => url.endsWith("/bundles.json")));
});

function legacyVersions() {
  const base = fixture(), [patch, sibling] = JSON.parse(base.bodies[page]);
  const second = {name: "com.other", versions: ["3.0"]};
  const packages = [{name: "com.video", versions: []}, second];
  const bundle = {...base.bundle, bundle_type: "Reseam", packages: packages.map(pkg => pkg.name)};
  return fixture({"packages.json": [...patch.packages, second], "bundles.json": [bundle],
    [page]: [{...patch, packages}, {...sibling, bundle_id: id, id: id + ":1", hidden: true}],
    "patch-index.json": {pages: [page], packages: {"com.video": [page], "com.other": [page]}}});
}

test("Missing app and package records do not turn hidden versions into public restrictions", async () => {
  const state = legacyVersions();
  for (const selector of ["package=com.video@9.0", "app_version=9.0&q=video"]) {
    const [app] = (await get(state, "/apps?" + selector)).data;
    assert.deepEqual([app.versions, app.unrestricted, app.patch_count], [[], true, 1]);
  }
  assert.equal((await get(state, "/apps?package=1.0")).total, 0);
});

test("Missing package records append verified null versions without renumbering concrete IDs", async () => {
  const state = legacyVersions();
  assert.deepEqual((await get(state, "/packages?q=video")).data, [{name: "com.video", versions: []}]);
  const rows = [{id: 3, name: "com.other", version: "3.0"}, {id: 4, name: "com.video", version: null}];
  assert.deepEqual(await graph(state, `package(order_by:{id:asc}){id name version} package_by_pk(id:1){id}
    package_aggregate{aggregate{count}} any:package(where:{version:{_is_null:true}}){id}`),
    {package: rows, package_by_pk: null, package_aggregate: {aggregate: {count: 2}}, any: [{id: 4}]});
});

test("Missing package records resolve unrestricted links in both directions", async () => {
  const state = legacyVersions();
  assert.deepEqual(await graph(state, `patch{id patch_packages(order_by:{package_fk:asc}){package_fk package{version}}}
    package_by_pk(id:4){patch_packages{patch_fk}} patch_package_by_pk(patch_fk:1,package_fk:4){package{name}}`),
    {patch: [{id: 1, patch_packages: [{package_fk: 3, package: {version: "3.0"}}, {package_fk: 4, package: {version: null}}]}],
      package_by_pk: {patch_packages: [{patch_fk: 1}]}, patch_package_by_pk: {package: {name: "com.video"}}});
  assert.equal(state.requests.filter(url => url.endsWith(page)).length, 1);
});

for (const backend of ["snapshot", "D1"]) {
  function morphe(t, rows) {
    const state = snapshot(rows, {}, "Morphe:V1");
    return backend === "D1" ? database(t, state) : state;
  }
  const helper = {loader_excluded: true, packages: [pkg("1.0")]};
  test(backend + " Morphe helper-only summaries grant no public links or counts", async t => {
    const state = morphe(t, [helper]);
    for (const path of ["/apps?app_version=1.0", "/bundles?package=" + books, "/bundles/" + id + "/apps"])
      assert.equal((await get(state, path)).total, 0, path);
    await get(state, "/apps/" + books, 404);
    const detail = await get(state, "/bundles/" + id);
    assert.deepEqual([detail.app_count, detail.patch_count, detail.packages], [0, 0, []]);
  });
  test(backend + " Morphe GraphQL counts agree with public aggregates and filters", async t => {
    const state = morphe(t, [helper]);
    const query = `bundle_by_pk(id:1){patch_count patches_aggregate{aggregate{count}}}
      bundle(where:{patch_count:{_eq:0}}){id}`;
    const expected = {bundle_by_pk: {patch_count: 0, patches_aggregate: {aggregate: {count: 0}}}, bundle: [{id: 1}]};
    assert.deepEqual(await graph(state, query), expected);
    assert.deepEqual(await graph(state, query + " bundle_aggregate{aggregate{sum{patch_count}}}"),
      {...expected, bundle_aggregate: {aggregate: {sum: {patch_count: 0}}}});
  });
  test(backend + " Morphe mixed summaries remove helper versions and retain public links", async t => {
    const state = morphe(t, [helper, {packages: [pkg("2.0")]}]);
    const [app] = (await get(state, "/apps?package=Reader@2.0")).data;
    assert.deepEqual([app.versions, app.patch_count], [["2.0"], 1]);
    assert.equal((await get(state, "/apps?package=Reader@1.0")).total, 0);
    assert.equal((await get(state, "/apps/" + books + "/bundles")).data[0].patch_count, 1);
  });
}

test("D1 verifies legacy links by indexed bundle ID without reading R2 app or patch shards", async t => {
  const state = snapshot(mixed), f = database(t, state);
  assert.equal((await get(f, "/apps")).data[0].patch_count, 2);
  const sql = f.queryLog.find(query => query.includes("AS packages FROM catalog_records p"));
  assert.ok(sql);
  const plan = f.sqlite.prepare("EXPLAIN QUERY PLAN " + sql).all(JSON.stringify([id])).map(row => row.detail);
  assert.ok(plan.some(line => line.includes("USING INDEX catalog_bundle ") && line.includes("<expr>=")), JSON.stringify(plan));
  const allowed = "objects/" + state.manifest.files["patch-statistics.json"].sha256;
  assert.ok(f.reads.every(key => key === "generations/test.json" || key === allowed), JSON.stringify(f.reads));
  for (const update of ["UPDATE catalog_records SET data=json_set(data,'$.availability','unavailable') WHERE kind='bundle'",
    "UPDATE catalog_records SET data=json_set(data,'$.availability','available') WHERE kind='bundle';" +
    "UPDATE catalog_records SET data=json_set(data,'$.enabled',json('false')) WHERE kind='source'"]) {
    f.sqlite.exec(update);
    f.queryLog.length = 0;
    assert.equal((await get(f, "/apps")).total, 0);
    assert.ok(!f.queryLog.includes(sql));
  }
});

test("Certified indexes use precomputed app summaries, including D1 SQL aggregation", async t => {
  const current = snapshot([{packages: [pkg("1.0")]}], {"patch-statistics.json": {public_index_version: 1}});
  const f = database(t, current);
  assert.equal((await get(current, "/apps")).data[0].patch_count, 1);
  assert.equal((await get(f, "/apps")).data[0].patch_count, 1);
  assert.ok(f.queryLog.some(sql => sql.includes("GROUP BY app_key")));
  assert.ok(!f.queryLog.some(sql => sql.includes("p.kind='patch'")));
  assert.ok(!current.requests.some(url => url.includes("/patches/") || url.includes("patch-bundle-index")));
});

test("A pre-index snapshot keeps unknown compatibility without granting a version match", async () => {
  const state = snapshot([hidden]);
  for (const name of ["patch-statistics.json", "patch-bundle-index.json", "patch-index.json", page,
    "apps.json", "bundle-apps/" + id + ".json"]) delete state.manifest.files[name];
  const [app] = (await get(state, "/apps")).data;
  assert.equal(app.patch_count, null);
  assert.equal(app.unrestricted, false);
  assert.deepEqual(app.versions, []);
  assert.equal((await get(state, "/apps?package=Reader@1.0")).total, 0);
  assert.equal((await get(state, "/packages?q=books")).total, 0);
  assert.deepEqual(await graph(state, "package{id version} package_by_pk(id:1){version}"),
    {package: [], package_by_pk: null});
});

test("Website validates only selected legacy app history, not startup or unrelated latest releases", async t => {
  const state = snapshot(mixed), f = database(t, state);
  f.sqlite.exec("UPDATE catalog_records SET data=json_set(data,'$.is_latest',json('false'),'$.channels',json('[]')) WHERE kind='bundle'");
  const latest = f.old.dev;
  f.add("bundle", latest.id, {...latest, id: 2, catalog_id: latest.id, source_fk: 1});
  const catalog = new ApiCatalog("https://api.test"), urls = [];
  catalog.fetcher = async (url, options) => {
    urls.push(String(url));
    return worker.fetch(new Request(url, options), f.env);
  };
  await catalog.initialize();
  const context = {catalog, appBundleIds, currentSourceUrl: "", currentFilter: "latest", currentTab: "apps",
    currentSearchQuery: "", currentPackageFilter: "Reader@1.0", status: {}, clearVirtualizer() {}, populateBundleTypeOptions() {},
    summaries: await catalog.bundles(), applications: await catalog.apps({deferCompatibility: true}),
    eligibleAppBundles: () => context.summaries.filter(bundle => context.currentFilter !== "latest" || bundle.is_latest)};
  const source = await readFile(new URL("../../web/app.js", import.meta.url), "utf8");
  runInNewContext(source.slice(source.indexOf("function mergeBundles("), source.indexOf("function showHistoryWarning(")), context);
  const visible = async () => filterApps(await context.loadAppHistory(() => true), context.eligibleAppBundles(),
    {packageQuery: context.currentPackageFilter});
  assert.deepEqual(await visible(), []);
  assert.ok(!urls.some(url => url.includes("ids=") || url.includes("/patches/")));
  context.currentFilter = "all";
  assert.deepEqual(await visible(), []);
  context.currentPackageFilter = "Reader@2.0";
  assert.equal((await visible())[0].patch_count, 2);
  context.currentFilter = "latest";
  assert.deepEqual(await visible(), []);
  assert.equal(urls.filter(url => url.endsWith(page)).length, 1);
  assert.equal(urls.filter(url => url.includes("ids=" + id)).length, 1);
});

test("The combined legacy patch index preserves a public historical match but not a hidden latest release", async () => {
  const original = snapshot([hidden]), old = "b".repeat(24);
  const [app] = JSON.parse(original.bodies["apps.json"]), [latest] = JSON.parse(original.bodies["bundles.json"]);
  const history = {...latest, id: old, is_latest: false, channels: [], version: "v0"};
  const [internal] = JSON.parse(original.bodies[page]);
  const state = snapshot([hidden], {
    "apps.json": [{...app, bundles: [...app.bundles, {...app.bundles[0], bundle_id: old}]}],
    "bundles.json": [latest, history], "app-bundles.json": [latest, history], ["bundles/" + old + ".json"]: history,
    [page]: [internal, {...internal, id: old + ":0", legacy_id: 2, hidden: false, bundle_id: old}],
    "patch-index.json": {pages: [page], bundles: {[id]: [page], [old]: [page]}, packages: {[books]: [page]}}
  });
  delete state.manifest.files["patch-bundle-index.json"];
  delete state.manifest.files["patch-statistics.json"];
  delete state.manifest.files["bundle-apps/" + id + ".json"];
  assert.equal((await get(state, "/apps?release=latest")).total, 0);
  assert.equal((await get(state, "/bundles/" + id + "/apps")).total, 0);
  const [summary] = (await get(state, "/apps?package=Reader@1.0")).data;
  assert.equal(summary.bundle_count, 1);
  assert.equal(summary.patch_count, 1);
  assert.deepEqual((await get(state, "/apps/" + books + "/bundles")).data.map(row => row.id), [old]);
});

async function graph(state, fields) {
  const result = await get(state, "/graphql?query=" + encodeURIComponent("{" + fields + "}"));
  assert.equal(result.errors, undefined, JSON.stringify(result.errors));
  return result.data;
}

for (const compact of [true, false]) {
  const label = compact ? "Compact-only postings" : "Numbered shards without postings";
  function withoutIndex() {
    const state = snapshot(mixed);
    delete state.manifest.files["patch-index.json"];
    if (!compact) delete state.manifest.files["patch-bundle-index.json"];
    return state;
  }
  test(label + " verify REST package versions and exact patch filters", async () => {
    const state = withoutIndex();
    assert.deepEqual((await get(state, "/packages?q=books")).data, [pkg("2.0", "3.0")]);
    assert.equal((await get(state, "/apps/" + books + "/patches?app_version=1.0")).total, 0);
    assert.equal((await get(state, "/apps/" + books + "/patches?app_version=3.0")).total, 2);
    assert.equal((await get(state, "/apps")).data[0].patch_count, 2);
  });
  test(label + " retain GraphQL IDs, public package windows and links", async () => {
    const state = withoutIndex();
    const result = await graph(state, `package{id name version} private:package_by_pk(id:1){id}
      package_by_pk(id:2){id patch_packages{patch_fk}} next:package(offset:1,limit:1){id}
      patch(package_name:"${books}"){id} package_aggregate{aggregate{count}}`);
    assert.deepEqual(result, {package: [{id: 2, name: books, version: "2.0"}, {id: 3, name: books, version: "3.0"}],
      private: null, package_by_pk: {id: 2, patch_packages: [{patch_fk: 4}]}, next: [{id: 3}],
      patch: [{id: 4}, {id: 5}], package_aggregate: {aggregate: {count: 2}}});
    assert.equal(state.requests.filter(url => url.endsWith(page)).length, 1);
  });
}

const privateName = "com.hidden";
const withPrivate = [{...hidden, packages: [pkg("1.0"), {name: privateName, versions: ["1.0"]}]}, ...mixed.slice(1)];
const other = "b".repeat(24);
function pair(t, backend) {
  const base = snapshot(withPrivate);
  const [bundle] = JSON.parse(base.bodies["bundles.json"]);
  const second = {...bundle, id: other, legacy_id: 2, version: "v2", is_latest: false,
    channels: [], packages: [], patch_count: 3};
  const patches = JSON.parse(base.bodies[page]);
  const universal = [6, 7, 8].map(n => ({...patches.at(-1), id: other + ":" + n,
    bundle_id: other, legacy_id: n, packages: []}));
  if (backend === "D1") {
    const state = database(t, base);
    state.add("bundle", other, {...second, catalog_id: other, id: 2, source_fk: 1});
    for (const row of universal)
      state.add("patch", row.id, {...row, catalog_id: row.id, id: row.legacy_id, bundle_fk: 2});
    return state;
  }
  const postings = {[id]: [page], [other]: [page]};
  return snapshot(withPrivate, {"bundles.json": [bundle, second], "app-bundles.json": [bundle, second],
    [page]: [...patches, ...universal], "patch-bundle-index.json": postings,
    "patch-index.json": {pages: [page], bundles: postings, packages: {[books]: [page]}}});
}

for (const backend of ["snapshot", "D1"]) {
  test(backend + " hidden-only bundles have no public packages or patches", async t => {
    const state = backend === "D1" ? database(t, snapshot([hidden])) : snapshot([hidden]);
    const detail = await get(state, "/bundles/" + id);
    assert.deepEqual([detail.app_count, detail.patch_count, detail.packages], [0, 0, []]);
    assert.equal((await get(state, "/bundles?package=" + books)).total, 0);
    assert.deepEqual(await graph(state, "bundle_by_pk(id:1){patch_count patches_aggregate{aggregate{count}}}"),
      {bundle_by_pk: {patch_count: 0, patches_aggregate: {aggregate: {count: 0}}}});
  });

  test(backend + " public bundle summaries drive REST filters, order and nested details", async t => {
    const state = pair(t, backend);
    assert.equal((await get(state, "/releases?package=" + privateName)).total, 0);
    const sorted = await get(state, "/bundles?sort=patch_count&order=desc&offset=1&limit=1");
    assert.deepEqual([sorted.total, sorted.data[0].id, sorted.data[0].patch_count], [2, id, 2]);
    const rows = [await get(state, "/bundles/" + id), (await get(state, "/bundles")).data[0],
      (await get(state, "/bundles?package=" + books)).data[0], (await get(state, "/apps/" + books + "/bundles")).data[0],
      (await get(state, "/bundles/" + id + "/patches")).data[0].bundle];
    if (backend === "D1") {
      const generation = state.old.manifest.generation;
      rows.push((await get(state, "/catalog/bundles?generation=" + generation)).data[0],
        (await get(state, "/catalog/patches?bundle_id=" + id + "&generation=" + generation)).rows[0].bundle);
      assert.equal((await get(state, "/history/bundles?catalog_id=" + id)).data[0].patch_count, 5);
    }
    for (const row of rows) assert.deepEqual([row.id, row.patch_count, row.packages], [id, 2, [books]]);
  });

  test(backend + " GraphQL uses public bundle counts in scalar, relationship and aggregate plans", async t => {
    const state = pair(t, backend);
    const fields = `bundle_by_pk(id:1){patch_count patches_aggregate{aggregate{count}}}
      bundle(order_by:{patch_count:desc},offset:1,limit:1){id patch_count}
      release(where:{patch_count:{_eq:2}}){id} patch(where:{bundle:{patch_count:{_eq:2}}}){id bundle{patch_count}}`;
    const expected = {bundle_by_pk: {patch_count: 2, patches_aggregate: {aggregate: {count: 2}}},
      bundle: [{id: 1, patch_count: 2}], release: [{id: 1}], patch: [4, 5].map(id => ({id, bundle: {patch_count: 2}}))};
    assert.deepEqual(await graph(state, fields), expected);
    assert.deepEqual(await graph(state, fields + " bundle_aggregate{aggregate{sum{patch_count}}}"),
      {...expected, bundle_aggregate: {aggregate: {sum: {patch_count: 5}}}});
  });
}

test("Compact postings scope package, bundle and website reads to the selected releases", async () => {
  const [bundle] = JSON.parse(snapshot(mixed).bodies["bundles.json"]);
  const rows = [bundle, {...bundle, id: other, legacy_id: 2, is_latest: false, version: "old", packages: ["com.other"]}];
  const history = Array.from({length: 25}, (_, i) => `patches/${i + 1}.json`);
  const state = snapshot(mixed, {"bundles.json": rows, "app-bundles.json": rows,
    "patch-bundle-index.json": {[id]: [page], [other]: history}});
  delete state.manifest.files["patch-index.json"];
  assert.deepEqual((await get(state, "/packages?q=books")).data, [pkg("2.0", "3.0")]);
  for (const path of ["/bundles?version=v1", "/bundles?package=" + books, "/bundles?limit=1"])
    assert.equal((await get(state, path)).data[0].patch_count, 2, path);
  assert.deepEqual(await graph(state, `bundle_by_pk(id:1){patch_count} bundle(limit:1){patch_count}
    package(where:{name:{_eq:"${books}"}}){id}`), {bundle_by_pk: {patch_count: 2},
    bundle: [{patch_count: 2}], package: [{id: 2}, {id: 3}]});
  assert.deepEqual(await graph(state, `all:bundle_aggregate{aggregate{count}}
    one:bundle_aggregate(where:{id:{_eq:1}}){aggregate{sum{patch_count}}}`),
    {all: {aggregate: {count: 2}}, one: {aggregate: {sum: {patch_count: 2}}}});
  const catalog = await new Catalog(state.env.DATA_BASE_URL, state.env.FETCH, false).initialize();
  assert.equal((await catalog.bundles())[0].patch_count, 2);
  assert.ok(!state.requests.some(url => history.some(shard => url.endsWith(shard))));
  assert.match((await get(state, "/bundles?sort=patch_count", 422)).error, /too many shards/);
});

test("Certified bundle counts and package names never require patch postings", async t => {
  const state = snapshot([{packages: [pkg("2.0")]}], {"patch-statistics.json": {public_index_version: 1}});
  const f = database(t, state);
  for (const backend of [state, f]) {
    assert.equal((await get(backend, "/bundles?package=" + books)).data[0].patch_count, 1);
    assert.deepEqual(await graph(backend, "bundle(where:{patch_count:{_eq:1}}){patch_count}"),
      {bundle: [{patch_count: 1}]});
  }
  assert.ok(!state.requests.some(url => /\/(patches\/|patch-(bundle-)?index)/.test(url)));
  assert.ok(!f.queryLog.some(query => query.includes("p.kind='patch'")));
});

test("Noncompact D1 patch pages hydrate large public inventories without reading R2", async t => {
  const state = snapshot([{packages: [pkg("2.0")]}], {"patch-statistics.json": {public_index_version: 1}});
  const f = database(t, state);
  const count = 5001;
  f.sqlite.prepare("UPDATE catalog_records SET data=json_set(data,'$.patch_count',?) WHERE kind='bundle'").run(count);
  for (let n = 2; n <= count; n++) {
    const key = id + ":" + n;
    f.add("patch", key, {id: n, catalog_id: key, bundle_id: id, bundle_fk: 1, name: "Patch " + n,
      metadata_status: "verified", packages: [pkg("2.0")]});
  }
  const url = "/catalog/patches?generation=" + state.manifest.generation + "&bundle_id=" + id + "&limit=1";
  const result = await get(f, url);
  assert.equal(result.next_cursor, 1);
  assert.equal(result.rows[0].bundle.patch_count, count);
  assert.deepEqual(result.rows[0].bundle.packages, [books]);
  assert.deepEqual(f.reads, []);
});

test("Noncompact D1 patch pages omit private package names and hidden counts", async t => {
  const state = snapshot(withPrivate);
  const f = database(t, state);
  const url = "/catalog/patches?generation=" + state.manifest.generation + "&bundle_id=" + id + "&limit=1";
  const result = await get(f, url);
  assert.equal(result.rows[0].bundle.patch_count, 2);
  assert.deepEqual(result.rows[0].bundle.packages, [books]);
  assert.deepEqual(f.reads, []);
});

test("Certified Morphe summaries skip both static shards and D1 inventory queries", async t => {
  const state = snapshot([{packages: [pkg("2.0")]}], {"patch-statistics.json": {public_index_version: 1}}, "Morphe:V1");
  const f = database(t, state);
  for (const backend of [state, f]) {
    assert.equal((await get(backend, "/apps?app_version=2.0")).total, 1);
    assert.equal((await get(backend, "/bundles?package=" + books)).total, 1);
    assert.deepEqual(await graph(backend, "bundle_by_pk(id:1){patch_count}"), {bundle_by_pk: {patch_count: 1}});
  }
  assert.ok(!state.requests.some(url => /\/(patches\/|patch-(bundle-)?index)/.test(url)));
  assert.ok(!f.queryLog.some(query => query.includes("p.kind='patch'")));
});

test("Without patch evidence old summaries cannot grant private versions or wildcards", async () => {
  const state = snapshot(mixed);
  for (const name of ["patch-statistics.json", "patch-bundle-index.json", "patch-index.json", page])
    delete state.manifest.files[name];
  for (const path of ["/apps?app_version=1.0", "/apps?package=Reader@9", "/bundles/" + id + "/apps?app_version=1.0"])
    assert.equal((await get(state, path)).total, 0, path);
  assert.equal((await get(state, "/packages")).total, 0);
  assert.deepEqual(await graph(state, "package{id version} package_aggregate{aggregate{count}}"),
    {package: [], package_aggregate: {aggregate: {count: 0}}});
});

test("Legacy GraphQL package verification can use compact visibility without release notes", async () => {
  const [bundle] = JSON.parse(snapshot(mixed).bodies["bundles.json"]);
  const state = snapshot(mixed, {"app-bundles.json": [{...bundle, availability: "available"}]});
  state.manifest.files["bundles.json"].bytes = 15 * 1024 * 1024;
  delete state.manifest.files["patch-index.json"];
  assert.deepEqual(await graph(state, "package{id version}"),
    {package: [{id: 2, version: "2.0"}, {id: 3, version: "3.0"}]});
  assert.ok(!state.requests.some(url => url.endsWith("/bundles.json")));
});

test("Narrow legacy app lookups verify only relevant release details", async () => {
  const base = snapshot(mixed);
  const [source] = JSON.parse(base.bodies["sources.json"]);
  const [bundle] = JSON.parse(base.bodies["bundles.json"]);
  const [app] = JSON.parse(base.bodies["apps.json"]);
  const rows = [bundle, ...Array.from({length: 42}, (_, i) => ({...bundle, source_id: "s2",
    id: String(i + 1).padStart(24, "0"), packages: ["com.other"]}))];
  const columns = Object.keys(bundle);
  const state = snapshot(mixed, {
    "sources.json": [source, {...source, id: "s2", url: "https://github.com/owner/other", aliases: []}],
    "app-bundles.json": rows,
    "graphql-bundles.json": {columns, rows: rows.map(row => columns.map(key => row[key]))},
    "apps.json": [app, {...app, package_name: "com.other", app_name: "Other",
      bundles: rows.slice(1).map(row => ({...app.bundles[0], bundle_id: row.id}))}],
    ...Object.fromEntries(rows.map(row => ["bundles/" + row.id + ".json", {...row, availability: "available"}]))
  });
  state.manifest.files["bundles.json"].bytes = 13 * 1024 * 1024;
  for (const path of ["/apps/" + books + "?source=s1", "/apps/" + books, "/apps?source=demo",
    "/apps?package=Reader@2.0", "/api/v1/apps?q=books", "/apps/" + books + "/bundles"]) {
    state.requests.length = 0;
    const result = await get(state, path);
    assert.equal((result.data?.[0] ?? result).patch_count, 2, path);
    assert.deepEqual(state.requests.filter(url => url.includes("/bundles/")).map(url => url.split("/").at(-1)),
      [id + ".json"], path);
    assert.ok(!state.requests.some(url => url.endsWith("/bundles.json")));
  }
  await get(state, "/apps/" + books + "?source=s2", 404);
  await get(state, "/apps", 422);
});

test("A package filter cannot promote an older release to latest or expose retired apps", async () => {
  const base = snapshot(mixed);
  const [bundle] = JSON.parse(base.bodies["bundles.json"]);
  const newer = {...bundle, id: other, created_at: "2026-01-03", packages: []};
  for (const retired of [id, other, null]) {
    const state = snapshot(mixed, {"app-bundles.json": [bundle, newer],
      "bundles.json": [bundle, newer].map(row => ({...row,
        availability: row.id === retired ? "unavailable" : "available"}))});
    await get(state, "/apps/" + books + "?release=latest", retired === other ? 200 : 404);
    await get(state, "/apps/" + books, retired === id ? 404 : 200);
  }
});

test("Without apps.json, exact app routes use the compact package lists before visibility checks", async () => {
  const {bundle} = fixture();
  const rows = [bundle, ...Array.from({length: 42}, (_, i) => ({...bundle,
    id: String(i + 1).padStart(24, "0"), packages: ["com.other"]}))];
  const columns = Object.keys(bundle);
  const state = fixture({"app-bundles.json": rows,
    "graphql-bundles.json": {columns, rows: rows.map(row => columns.map(key => row[key]))},
    "patch-bundle-index.json": {[id]: [page]},
    ...Object.fromEntries(rows.map(row => ["bundles/" + row.id + ".json", {...row, availability: "available"}]))});
  state.manifest.files["bundles.json"].bytes = 13 * 1024 * 1024;
  assert.equal((await get(state, "/apps/com.video")).bundle_count, 1);
  assert.deepEqual((await get(state, "/apps/com.video/bundles")).data.map(row => row.id), [id]);
  for (const combined of [true, false]) {
    if (!combined) delete state.manifest.files["patch-index.json"];
    const result = await get(state, "/apps/com.video/patches");
    assert.deepEqual(result.data.map(row => row.bundle.id), [id]);
  }
  assert.ok(state.requests.every(url => !url.includes("/bundles/") || url.endsWith(id + ".json")));
});

test("GraphQL patch aggregates keep package postings when scalar bundle rows omit packages", async () => {
  const [bundle] = JSON.parse(snapshot(mixed).bodies["bundles.json"]);
  const rows = [bundle, {...bundle, id: other, legacy_id: 2, packages: ["com.other"]}];
  const columns = Object.keys(bundle).filter(key => key !== "packages");
  const history = Array.from({length: 25}, (_, i) => `patches/other-${i}.json`);
  const state = snapshot(mixed, {"bundles.json": rows, "app-bundles.json": rows,
    "graphql-bundles.json": {columns, rows: rows.map(row => columns.map(key => row[key]))},
    "patch-bundle-index.json": {[id]: [page], [other]: history},
    ...Object.fromEntries(history.map(name => [name, []]))});
  delete state.manifest.files["patch-index.json"];
  assert.deepEqual(await graph(state, `patch_aggregate(package_name:"${books}"){aggregate{count}}`),
    {patch_aggregate: {aggregate: {count: 2}}});
  assert.equal(state.requests.filter(url => url.includes("/patches/")).length, 1);
});

for (const type of ["ReSeam:v1", "Morphe:V1"]) {
  for (const truncated of [false, true]) test("D1 " + type + " browser comparison " +
    (truncated ? "rejects missing public rows" : "deducts only stored internal rows"), async t => {
    const base = snapshot([type === "Morphe:V1" ? mixed[2] : hidden, {packages: []}], {}, type);
    const f = database(t, base);
    const [bundle] = JSON.parse(base.bodies["bundles.json"]);
    f.sqlite.exec("UPDATE catalog_records SET data=json_set(data,'$.patch_list_available',json('true')) WHERE kind='bundle'");
    f.add("bundle", other, {...bundle, catalog_id: other, id: 2, source_fk: 1, version: "v0",
      patch_list_available: true, is_latest: false, created_at: "2025-01-01T00:00:00", patch_count: truncated ? 2 : 1});
    const row = JSON.parse(base.bodies[page])[1];
    f.add("patch", other + ":0", {...row, catalog_id: other + ":0", id: 3, bundle_id: other, bundle_fk: 2});
    const catalog = new ApiCatalog("https://api.test");
    catalog.fetcher = (url, options) => worker.fetch(new Request(url, options), f.env);
    await catalog.initialize();
    const [summary] = await catalog.bundles();
    const transformBundle = row => ({id: row.id, version: row.version, patchCount: row.patch_count,
      bundleType: row.bundle_type, sourceUrl: row.source.url});
    const context = {catalog, transformBundle, compareReleaseDates, releaseTimestamp};
    const source = await readFile(new URL("../../web/app.js", import.meta.url), "utf8");
    runInNewContext(source.slice(source.indexOf("function transformPatch("),
      source.indexOf("async function bundleChangelog(")), context);
    const comparison = await context.comparisonReleases(transformBundle(summary));
    assert.equal(comparison.defaultId, other);
    assert.equal(comparison.selected.patchCount, 1);
    const compare = () => context.comparisonPatches(comparison.selected, comparison.candidates[0], comparison.generation);
    if (truncated) {
      await assert.rejects(compare(), /Verified patch count mismatch.*Expected 2, received 1/);
      await assert.rejects(compare(), /Verified patch count mismatch/);
    } else {
      const [current, previous] = await compare();
      assert.deepEqual([current.length, previous.length], [1, 1]);
    }
  });
}

test("D1 public counts use indexed bundle lookups without changing archived counts", async t => {
  const f = database(t, snapshot(mixed));
  const result = await graph(f, `bundle_by_pk(id:1){patch_count}
    historical_bundles(where:{patch_count:{_eq:5}}){patch_count}`);
  assert.deepEqual(result, {bundle_by_pk: {patch_count: 2}, historical_bundles: [{patch_count: 5}]});
  const sql = f.queryLog.find(query => query.includes("AS public_count"));
  const plan = f.sqlite.prepare("EXPLAIN QUERY PLAN " + sql).all().map(row => row.detail);
  assert.ok(plan.some(line => line.includes("USING INDEX catalog_bundle ") && line.includes("<expr>=")), JSON.stringify(plan));
});

for (const type of ["ReSeam:v1", "Morphe:V1"]) test("Static website verifies selected " + type + " history only", async () => {
  const [bundle] = JSON.parse(snapshot(withPrivate, {}, type).bodies["bundles.json"]);
  const old = {...bundle, is_latest: false, channels: [], patch_list_available: true};
  const internal = {...old, id: other, version: "unselected", patch_count: 1};
  const [helper] = JSON.parse(snapshot([type === "Morphe:V1" ? mixed[2] : hidden], {}, type).bodies[page]);
  const state = snapshot(withPrivate, {"bundles.json": [old, internal],
    "patch-bundle-index.json": {[id]: [page], [other]: ["patches/00001.json"]},
    "patches/00001.json": [{...helper, id: other + ":0", bundle_id: other, legacy_id: 6}]}, type);
  const catalog = await new Catalog(state.env.DATA_BASE_URL, state.env.FETCH, false).initialize();
  const sourceVersions = await catalog.bundles();
  assert.ok(!state.requests.some(url => url.endsWith(page)));
  const transformBundle = row => ({id: row.id, version: row.version, bundleType: row.bundle_type, sourceUrl: row.source.url,
    patchCount: row.patch_count, appCount: row.packages.length});
  const context = {catalog, sourceVersions, summaries: sourceVersions, compareReleaseDates, releaseTimestamp,
    transformBundle, mayHaveInternalPatches, allBundles: sourceVersions.map(transformBundle),
    currentSourceUrl: sourceVersions[0].source.url, currentTab: "bundles", currentFilter: "all", currentBundleVersion: old.version,
    currentBundleType: "", currentSearchQuery: "", currentPackageFilter: "", filteredBundles: [], searchSequence: 0,
    resetFilters: {}, searchRetry: {}, status: {}, bundleVersionFilter: {disabled: false},
    matchesReleaseFilter: () => true, reseamInternalSearchAlias: () => null,
    saveBrowsePreferences() {}, resetResultsScroll() {}, setupVirtualizer() {}, updateStatus() {}};
  const source = await readFile(new URL("../../web/app.js", import.meta.url), "utf8");
  runInNewContext(source.slice(source.indexOf("async function renderFilteredBundles("),
    source.indexOf("function renderFilteredApps(")), context);
  await context.renderFilteredBundles();
  assert.equal(context.filteredBundles.length, 1, context.status.textContent);
  const [card] = context.filteredBundles;
  assert.deepEqual([card.patchCount, card.appCount], [2, 1]);
  runInNewContext(source.slice(source.indexOf("function transformPatch("),
    source.indexOf("async function bundleChangelog(")), context);
  const comparison = await context.comparisonReleases(card);
  const patches = await context.bundlePatches(comparison.selected, {verifiedOnly: true});
  assert.equal(patches.length, 2);
  assert.equal(comparison.selected.patchCount, 2);
  assert.ok(!state.requests.some(url => url.endsWith("patches/00001.json")));
  assert.equal(state.requests.filter(url => url.endsWith(page)).length, 1);
  const [current, previous] = await context.comparisonPatches(comparison.selected,
    comparison.candidates.find(row => row.id === other), comparison.generation);
  assert.equal(current.length, 2);
  assert.equal(previous.length, 0);
  assert.equal(state.requests.filter(url => url.endsWith("patches/00001.json")).length, 1);
});

for (const type of ["ReSeam:v1", "Morphe:V1"]) {
  for (const current of [false, true]) test(type + " comparisons reject incomplete " +
    (current ? "current" : "historical") + " verified shards", async () => {
    const base = snapshot(mixed, {}, type);
    const [bundle] = JSON.parse(base.bodies["bundles.json"]);
    const second = {...bundle, id: other, is_latest: false, version: "v0"};
    const rows = JSON.parse(base.bodies[page]);
    const secondPage = "patches/00001.json";
    const state = snapshot(mixed, {"bundles.json": [bundle, second],
      "patch-bundle-index.json": {[id]: [page], [other]: [secondPage]},
      [page]: current ? rows.slice(0, -1) : rows,
      [secondPage]: current ? rows.map((row, i) => ({...row, id: other + ":" + i,
        bundle_id: other, legacy_id: row.legacy_id + rows.length})) : []}, type);
    const catalog = await new Catalog(state.env.DATA_BASE_URL, state.env.FETCH, false).initialize();
    const summaries = await catalog.bundles();
    assert.ok(!state.requests.some(url => url.endsWith(secondPage)));
    const context = {catalog, summaries};
    const source = await readFile(new URL("../../web/app.js", import.meta.url), "utf8");
    runInNewContext(source.slice(source.indexOf("function transformPatch("),
      source.indexOf("async function bundleChangelog(")), context);
    const [selected, baseline] = summaries.map(row => ({id: row.id, patchCount: row.patch_count}));
    const compare = () => context.comparisonPatches(selected, baseline, catalog.manifest.generation);
    await assert.rejects(compare(), /verified patch count mismatch/i);
    await assert.rejects(compare(), /verified patch count mismatch/i);
    assert.equal(state.requests.filter(url => url.endsWith(secondPage)).length, 1);
  });
}
