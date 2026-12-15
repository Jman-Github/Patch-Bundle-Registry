import assert from "node:assert/strict";
import test from "node:test";
import {Catalog} from "../../shared/catalog.js";
import {D1Catalog} from "../src/d1-catalog.js";
import {runGraphQL} from "../src/graphql.js";
import {d1Fixture} from "./d1-fixture.js";
import {fixture} from "./fixture.js";

function legacySnapshot() {
  const base = fixture();
  const [source] = JSON.parse(base.bodies["sources.json"]);
  const disabled = {...source, id: "s2", legacy_id: 2, enabled: false};
  const retired = {...base.dev, availability: "unavailable"};
  const off = {...base.bundle, id: "c".repeat(24), legacy_id: 3, source_id: disabled.id};
  const [patch] = JSON.parse(base.bodies["patches/00000.json"]);
  const restricted = [{name: "com.video", versions: ["private"]}];
  const patches = [
    {hidden: true, compatiblePackages: {"private": null}}, {loader_excluded: true}, {bundle_id: retired.id},
    {bundle_id: off.id, source_id: disabled.id}, {packages: patch.packages},
    {packages: patch.packages, metadata_status: "stale"}, {hidden: true}
  ].map((row, i) => ({...patch, packages: restricted, ...row, legacy_id: i + 1,
    id: (row.bundle_id ?? patch.bundle_id) + ":" + i}));
  const pages = ["patches/00000.json", "patches/00001.json", "patches/00002.json"];
  const files = {"sources.json": [source, disabled], "bundles.json": [base.bundle, retired, off],
    "packages.json": [{name: "com.video", versions: ["1.0", "2.0", "private"]}],
    "patch-index.json": {pages, packages: {"com.video": pages},
      bundles: {[base.bundle.id]: pages, [retired.id]: [pages[0]], [off.id]: [pages[0]]}},
    [pages[0]]: patches.slice(0, 4), [pages[1]]: patches.slice(4, 6), [pages[2]]: patches.slice(6)};
  const name = patch.name.toLowerCase();
  for (let i = 0; i < name.length - 2; i++) {
    const bucket = "search-v2/" + (name.charCodeAt(i) % 16) + "-" + (name.charCodeAt(i + 1) % 16) + ".json";
    (files[bucket] ??= {})[name.slice(i, i + 3)] = pages;
  }
  return {files, patches};
}

function legacyD1(t) {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  const {files, patches} = legacySnapshot();
  const {manifest, bodies} = fixture(files);
  manifest.counts = {sources: 2, bundles: 3, patches: patches.length};
  const document = {manifest, files: {}};
  for (const [name, body] of Object.entries(bodies)) {
    const digest = document.files[name] = manifest.files[name].sha256;
    f.objects.set("objects/" + digest, body);
  }
  f.objects.set("generations/test.json", JSON.stringify(document));
  f.sqlite.exec("DELETE FROM catalog_records WHERE kind IN ('bundle','patch','patch_package')");
  f.add("source", "s2", {...files["sources.json"][1], catalog_id: "s2", id: 2});
  for (const bundle of files["bundles.json"]) f.add("bundle", bundle.id, {...bundle, id: bundle.legacy_id,
    catalog_id: bundle.id, source_fk: bundle.source_id === "s1" ? 1 : 2});
  f.add("package", "3", {id: 3, name: "com.video", version: "private"});
  for (const patch of patches) {
    const bundle = files["bundles.json"].find(row => row.id === patch.bundle_id);
    f.add("patch", patch.id, {...patch, id: patch.legacy_id, catalog_id: patch.id, bundle_fk: bundle.legacy_id});
    for (const version of patch.packages[0].versions) {
      const id = version === "private" ? 3 : Number(version);
      f.add("patch_package", patch.id + ":" + id, {package_fk: id, patch_fk: patch.legacy_id, patch_id: patch.id});
    }
  }
  return f;
}

const publicIds = [{id: 5}, {id: 6}];
const windows = `{
  first:patch(q:"ADS",limit:1){id}
  next:patch(q:"ads",offset:1,limit:1){id}
  last:patch(q:"ads",package_name:"com.video",order_by:{id:desc},limit:1){id}
  scoped:patch(q:"ads",where:{name:{_ilike:"%ads%"}}){id}
  named:patch(where:{name:{_eq:"Hide ads"}}){id}
  patch_aggregate(package_name:"com.video"){aggregate{count sum{id}} nodes{id}}
}`;
const expectedWindows = {first: [{id: 5}], next: [{id: 6}], last: [{id: 6}], scoped: publicIds,
  named: publicIds, patch_aggregate: {aggregate: {count: 2, sum: {id: 11}}, nodes: publicIds}};

test("D1 text windows exclude internal and retired rows before either offset or ordering", async t => {
  const f = legacyD1(t);
  const result = await f.graph(windows);
  assert.deepEqual(result.data, expectedWindows, JSON.stringify(result.errors));
});

test("D1 text aliases join only public package versions while historical links remain available", async t => {
  const f = legacyD1(t);
  const text = 'searched:patch(q:"ads"){id patch_packages{package_fk}}';
  const plain = 'ordinary:patch{ id patch_packages_aggregate{aggregate{count}} }';
  for (const order of [[text, plain], [plain, text]]) {
    const result = await f.graph(`{${order.join(" ")}
      package_by_pk(id:3){id}
      historical_packages(where:{id:{_eq:3}}){patch_packages(order_by:{patch_fk:asc}){patch_fk}}}`);
    assert.deepEqual(result.data, {
      searched: publicIds.map(row => ({...row, patch_packages: [{package_fk: 1}, {package_fk: 2}]})),
      ordinary: publicIds.map(row => ({...row, patch_packages_aggregate: {aggregate: {count: 2}}})),
      package_by_pk: null, historical_packages: [{patch_packages: [1, 2, 3, 4, 7].map(patch_fk => ({patch_fk}))}]
    }, JSON.stringify(result.errors));
  }
});

test("D1 text search uses current public records even when the snapshot has the same number of matches", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  f.sqlite.exec("UPDATE catalog_records SET data=json_set(data,'$.hidden',json('true')) WHERE kind='patch' AND json_extract(data,'$.id')=1");
  const [, template] = JSON.parse(f.old.bodies["patches/00000.json"]);
  for (const id of [3, 4]) f.add("patch", "recovered" + id, {...template, id, legacy_id: id,
    catalog_id: "recovered" + id, bundle_fk: 2, name: "Recovered ads", description: "CAF\u00c9"}, id === 3 ? 1 : 2);
  const result = await f.graph(`{patch(q:"ads"){id} byText:patch(q:"caf\u00e9",bundle_id:"${template.bundle_id}"){id}
    ordinary:patch{id} patch_aggregate{aggregate{count} nodes{id}}}`);
  const nodes = [{id: 2}, {id: 3}];
  assert.deepEqual(result.data, {patch: nodes, byText: [{id: 3}], ordinary: nodes,
    patch_aggregate: {aggregate: {count: 2}, nodes}}, JSON.stringify(result.errors));
});

test("Static text searches keep shard cursors but exclude private rows before paging and joining", async () => {
  const {files} = legacySnapshot();
  const {env} = fixture(files);
  const catalog = await new Catalog(env.DATA_BASE_URL, env.FETCH).initialize();
  const args = {q: "ads", page_count: 1, include_unverified: true};
  const first = await catalog.patchRows(args);
  assert.deepEqual(first, {rows: [], next_cursor: 1, candidate_pages: 3});
  const second = await catalog.patchRows({...args, page_cursor: first.next_cursor});
  assert.deepEqual(second.rows.map(row => row.legacy_id), [5, 6]);
  const last = await catalog.patchRows({...args, page_cursor: second.next_cursor});
  assert.deepEqual(last, {rows: [], next_cursor: null, candidate_pages: 3});
  const result = await runGraphQL(catalog, {query: windows});
  assert.deepEqual(structuredClone(result.data), expectedWindows, JSON.stringify(result.errors));
  const links = await runGraphQL(catalog, {query: `{
    patch(q:"ads"){id patch_packages{package_fk}}
    patch_package_aggregate{aggregate{count}} bundle{ id patches_aggregate{aggregate{count}} }
  }`});
  assert.deepEqual(structuredClone(links.data), {patch: publicIds.map(row => ({...row, patch_packages: [{package_fk: 1}, {package_fk: 2}]})),
    patch_package_aggregate: {aggregate: {count: 4}}, bundle: [{id: 1, patches_aggregate: {aggregate: {count: 2}}}]},
    JSON.stringify(links.errors));
});

test("D1 keeps the indexed shard path when the published public inventory matches", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  const key = "generations/test.json";
  const document = JSON.parse(f.objects.get(key));
  document.patch_indexes_aligned = true;
  f.objects.set(key, JSON.stringify(document));
  const result = await f.graph('{patch(q:"ads",order_by:{id:desc},limit:1){id}}');
  assert.deepEqual(result.data, {patch: [{id: 2}]}, JSON.stringify(result.errors));
  assert.ok(f.reads.includes("objects/" + document.files["patch-index.json"]));
  assert.ok(!f.queryLog.some(sql => sql.includes("loader_excluded")));
});

test("D1 text aliases share one bounded window without masking broken public links", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  const query = `{one:patch(q:"ads",offset:1,limit:1){id}
    two:patch(q:"ads",offset:1,limit:1){id patch_packages{package_fk}}}`;
  const result = await f.graph(query);
  assert.deepEqual(result.data, {one: [{id: 2}], two: [{id: 2, patch_packages: [{package_fk: 1}, {package_fk: 2}]}]},
    JSON.stringify(result.errors));
  assert.equal(f.queryLog.filter(sql => sql.includes("instr(lower(")).length, 1);
  f.sqlite.exec("DELETE FROM catalog_records WHERE kind='package' AND record_key='1'");
  assert.match((await f.graph(query)).errors[0].message, /Package relationship index unavailable/);
});

function textPageFixture(t) {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  const template = JSON.parse(f.sqlite.prepare("SELECT data FROM catalog_records WHERE kind='patch' LIMIT 1").get().data);
  for (let id = 3; id <= 152; id++) f.add("patch", "p" + id, {...template,
    id, catalog_id: "p" + id, name: id % 25 ? "Player controls" : "Other", description: "Café"});
  return f;
}

test("D1 small text pages bound the first scan and share it across aliases", async t => {
  const f = textPageFixture(t);
  const catalog = await new D1Catalog(f.env).initialize();
  const scanned = [];
  const read = catalog.patchRows.bind(catalog);
  catalog.patchRows = async args => {
    const page = await read(args);
    scanned.push(page.scanned);
    return page;
  };
  const args = 'q:"Player", offset:2, limit:3';
  const result = await runGraphQL(catalog, {query: `{ a:patch(${args}) { id } b:patch(${args}) { id } }`});
  assert.equal(result.errors, undefined);
  for (const list of [result.data.a, result.data.b]) assert.deepEqual(list.map(row => row.id), [5, 6, 7]);
  assert.equal(scanned.length, 1);
  assert.ok(scanned[0] <= 100, `scanned ${scanned[0]} candidates for a small page`);
  const sql = f.queryLog.find(sql => sql.includes("instr(lower("));
  const plan = f.sqlite.prepare("EXPLAIN QUERY PLAN " + sql).all("patch", "player", 101);
  assert.ok(plan.some(row => row.detail.includes("catalog_numeric_id") && row.detail.startsWith("SEARCH r ")),
    plan.map(row => row.detail).join("; "));
  assert.ok(plan.every(row => !row.detail.includes("TEMP B-TREE FOR ORDER BY")));
});

test("D1 text pages leave room for Unicode false positives before requesting another batch", async t => {
  const f = textPageFixture(t);
  const catalog = await new D1Catalog(f.env).initialize();
  const read = catalog.patchRows.bind(catalog);
  let scanned = 0;
  catalog.patchRows = async args => {
    const page = await read(args);
    scanned += page.scanned;
    return page;
  };
  const result = await runGraphQL(catalog, {query:`{ patch(q:"Player", offset:15, limit:90) { id } }`});
  assert.equal(result.errors, undefined);
  assert.equal(result.data.patch.length, 90);
  assert.equal(f.queryLog.filter(sql => sql.includes("instr(lower(")).length, 1);
  assert.ok(scanned < 150);
});

test("D1 sparse text searches preserve the query budget for scans and package links", async t => {
  const f = textPageFixture(t);
  for (const [used, fields] of [[296, "id"], [295, "id patch_packages { package_fk }"]]) {
    f.queryLog.length = 0;
    const catalog = await new D1Catalog(f.env).initialize();
    // Simulate a large inventory leaving just enough queries for the original window.
    for (let i = 0; i < used; i++) await catalog.db.prepare("SELECT ?").bind(i).first();
    const result = await runGraphQL(catalog, {query:`{ patch(q:"ads", order_by:{id:desc}, limit:1) { ${fields} } }`});
    assert.equal(result.errors, undefined);
    assert.equal(result.data.patch[0].id, 2);
    assert.equal(f.queryLog.length, 300);
    assert.throws(() => catalog.db.prepare("SELECT 1").first(), /database budget/);
  }
});

test("D1 a sparse text window leaves the original scan budget for a non-text root", async t => {
  const f = textPageFixture(t);
  const catalog = await new D1Catalog(f.env).initialize();
  const {rows} = await catalog.patchRows({q:"Player", limit:1, compact:true, keyset:true});
  let text = 0, other = 0;
  catalog.patchRows = async ({q,limit}) => {
    if (q) {
      text += limit;
      return {rows:text > 100 ? rows : [], scanned:limit, next_cursor:text};
    }
    other += limit;
    const last = {...rows[0], id:"last", legacy_id:99000, name:"Last"};
    return {rows:other >= 99000 ? [last] : [], scanned:limit, next_cursor:other};
  };
  const result = await runGraphQL(catalog, {query:`{
    a:patch(q:"Player",limit:1){id} b:patch(where:{name:{_like:"Last"}},limit:1){id}
  }`});
  assert.equal(result.errors, undefined);
  assert.deepEqual([result.data.a[0].id, result.data.b[0].id], [3, 99000]);
  assert.deepEqual([text, other], [1000, 99000]);
});

test("D1 nested bundle filters keep their query after a full text scan", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  const catalog = await new D1Catalog(f.env).initialize();
  for (let i = 0; i < 196; i++) await catalog.db.prepare("SELECT ?").bind(i).first();
  const read = catalog.patchRows.bind(catalog);
  let scanned = 0;
  catalog.patchRows = async args => {
    if (!args.keyset) return read(args);
    // Charge each real D1 scan but model a match only at the last candidate.
    const {rows} = await read({...args, min_id:undefined});
    scanned += args.limit;
    return {rows:scanned === 100000 ? rows : [], scanned:args.limit, next_cursor:scanned};
  };
  const result = await runGraphQL(catalog, {query:`{
    patch(q:"ads",limit:1){bundle{source{bundles(where:{patches:{id:{_gte:1}}}){id}}}}
  }`});
  assert.equal(result.errors, undefined);
  assert.equal(result.data.patch[0].bundle.source.bundles.length, 2);
  assert.equal(f.queryLog.length, 300);
});

test("D1 small text windows can still reach the last candidate in the scan budget", async t => {
  const f = textPageFixture(t);
  const catalog = await new D1Catalog(f.env).initialize();
  const {rows} = await catalog.patchRows({q:"Player", limit:1, compact:true, keyset:true});
  let scanned = 0;
  catalog.patchRows = async ({limit}) => {
    scanned += limit;
    return {rows:scanned >= 100000 ? rows : [], scanned:limit, next_cursor:scanned};
  };
  const result = await runGraphQL(catalog, {query:`{ patch(q:"Player", limit:1) { id } }`});
  assert.equal(result.errors, undefined);
  assert.equal(result.data.patch.length, 1);
  assert.equal(scanned, 100000);
});

test("D1 distinct text aliases keep full batches for sparse candidates", async t => {
  const f = textPageFixture(t);
  const result = await f.graph(`{ a:patch(q:"ads", limit:3) { id } b:patch(q:"missing", limit:3) { id } }`);
  assert.equal(result.errors, undefined);
  assert.equal(result.data.a.length, 2);
  assert.equal(result.data.b.length, 0);
  assert.equal(f.queryLog.filter(sql => sql.includes("instr(lower(")).length, 2);
});

test("D1 text pages continue past nonmatching Unicode candidates in reverse order", async t => {
  const f = textPageFixture(t);
  const result = await f.graph(`{ patch(q:"ads", order_by:{id:desc}, offset:1, limit:1) { id } }`);
  assert.equal(result.errors, undefined);
  assert.deepEqual(result.data.patch.map(row => row.id), [1]);
});

test("D1 text cursors advance even when exact Unicode matching rejects a full candidate window", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  f.sqlite.exec("UPDATE catalog_records SET data=json_set(data,'$.name',CASE json_extract(data,'$.id') " +
    "WHEN 1 THEN 'caf\u00e9' ELSE 'r\u00e9sum\u00e9' END) WHERE kind='patch'");
  const catalog = await new D1Catalog(f.env).initialize();
  for (const reverse of [false, true]) {
    const args = {q: reverse ? "CAF\u00c9" : "R\u00c9SUM\u00c9", include_unverified: true, compact: true,
      limit: 1, keyset: true, reverse};
    const first = await catalog.patchRows(args);
    assert.deepEqual(first.rows, []);
    assert.equal(first.next_cursor, reverse ? 2 : 1);
    const second = await catalog.patchRows({...args, [reverse ? "max_id" : "min_id"]: first.next_cursor});
    assert.deepEqual(second.rows.map(row => row.legacy_id), [reverse ? 1 : 2]);
    assert.equal(second.next_cursor, null);
  }
  await assert.rejects(catalog.patchRows({q: "a".repeat(513)}), /Search text too long/);
});

test("Static indexes that counted hidden patches cannot supply public pages or aggregates", async () => {
  const {files, patches} = legacySnapshot();
  const index = files["patch-index.json"];
  index.patch_ids = Object.fromEntries(patches.map(({legacy_id: id}) =>
    [id, index.pages.filter(page => files[page].some(row => row.legacy_id === id))]));
  files["patch-name-ids.json"] = {"Hide ads": [1, 2, 3, 5, 6, 7]};
  files["patch-statistics.json"] = {count: 6, columns: ["id", "hidden"], aggregate: {max: {hidden: true}}};
  files["patch-package-counts.json"] = {"com.video": Object.fromEntries(index.pages.map((page, i) => [page, [3, 2, 1][i]]))};
  const {env} = fixture(files);
  const catalog = await new Catalog(env.DATA_BASE_URL, env.FETCH).initialize();
  const result = await runGraphQL(catalog, {query: `{
    first:patch(limit:1){id} next:patch(where:{name:{_eq:"Hide ads"}},offset:1,limit:1){id}
    last:patch(package_name:"com.video",order_by:{id:desc},offset:1,limit:1){id}
    patch_aggregate{aggregate{count} nodes{id}}
    named:patch_aggregate(where:{name:{_eq:"Hide ads"}}){aggregate{count} nodes{id}}
    package_aggregate{aggregate{count} nodes{version}}
  }`});
  const summary = {aggregate: {count: 2}, nodes: publicIds};
  assert.deepEqual(structuredClone(result.data), {first: [{id: 5}], next: [{id: 6}], last: [{id: 5}],
    patch_aggregate: summary, named: summary,
    package_aggregate: {aggregate: {count: 2}, nodes: [{version: "1.0"}, {version: "2.0"}]}}, JSON.stringify(result.errors));
});

test("D1 search can join a recovered public bundle missing from snapshot metadata", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  const bundleId = "c".repeat(24);
  f.add("bundle", bundleId, {...f.old.bundle, id: 3, legacy_id: 3, catalog_id: bundleId, source_fk: 1});
  const [patch] = JSON.parse(f.old.bodies["patches/00000.json"]);
  f.add("patch", "recovered", {...patch, id: 3, legacy_id: 3, catalog_id: "recovered", bundle_fk: 3, bundle_id: bundleId});
  const result = await f.graph(`{patch(q:"ads",order_by:{id:desc},limit:1){id bundle{id description source{id}}}
    plain:patch(limit:1,order_by:{id:desc}){id bundle{id}}}`);
  assert.deepEqual(result.data, {patch: [{id: 3, bundle: {id: 3, description: f.old.bundle.description, source: {id: 1}}}],
    plain: [{id: 3, bundle: {id: 3}}]}, JSON.stringify(result.errors));
});

test("D1 explicit shard cursors preserve empty pages and recheck current visibility", async t => {
  const f = legacyD1(t);
  f.sqlite.exec("UPDATE catalog_records SET data=json_set(data,'$.hidden',json('true')) WHERE kind='patch' AND json_extract(data,'$.id')=5");
  const catalog = await new D1Catalog(f.env).initialize();
  for (const reverse_pages of [false, true]) {
    const args = {q: "ads", page_count: 1, reverse_pages, include_unverified: true};
    const first = await catalog.patchRows(args);
    assert.deepEqual(first, {rows: [], next_cursor: 1, candidate_pages: 3});
    const second = await catalog.patchRows({...args, page_cursor: first.next_cursor});
    assert.deepEqual(second.rows.map(row => row.legacy_id), [6]);
    assert.equal(second.next_cursor, 2);
    const last = await catalog.patchRows({...args, page_cursor: second.next_cursor});
    assert.deepEqual(last, {rows: [], next_cursor: null, candidate_pages: 3});
  }
});

test("D1 compatibility lookup never restores an older internal patch's private metadata", async t => {
  const f = legacyD1(t);
  f.sqlite.exec(`UPDATE catalog_records SET data=json_set(data,'$.hidden',json('false'),
    '$.packages',json('[]'),'$.compatiblePackages',json('[]')) WHERE kind='patch' AND json_extract(data,'$.id')=1`);
  const result = await f.graph('{patch(q:"ads",limit:1){id compatiblePackages}}');
  assert.deepEqual(result.data, {patch: [{id: 1, compatiblePackages: []}]}, JSON.stringify(result.errors));
});

function wideLegacySnapshot() {
  const base = fixture();
  const [patch] = JSON.parse(base.bodies["patches/00000.json"]);
  const pages = Array.from({length: 32}, (_, i) => `patches/${String(i).padStart(5, "0")}.json`);
  const ids = pages.map((_, i) => i + 1);
  const files = {
    "patch-statistics.json": {count: pages.length, columns: ["id"], aggregate: {}},
    "patch-name-ids.json": {[patch.name]: ids},
    "patch-index.json": {pages, bundles: {[base.bundle.id]: pages},
      patch_ids: Object.fromEntries(ids.map(id => [id, [pages[id - 1]]])),
      packages: {"com.private": [pages[0]], "com.video": pages.slice(1)}},
    "package-records.json": [{id: 1, name: "com.private", version: null},
      {id: 2, name: "com.video", version: "1.0"}, {id: 3, name: "com.video", version: "2.0"}]
  };
  for (const [i, page] of pages.entries()) files[page] = [{...patch, id: patch.bundle_id + ":" + i,
    legacy_id: i + 1, hidden: i === 0, loader_excluded: i === pages.length - 1,
    packages: i ? patch.packages : [{name: "com.private", versions: []}]}];
  return {files, pages};
}

test("Legacy patch pages verify indexed IDs before applying offsets in either direction", async () => {
  const {files, pages} = wideLegacySnapshot();
  const {env} = fixture(files);
  const catalog = await new Catalog(env.DATA_BASE_URL, env.FETCH).initialize();
  const result = await runGraphQL(catalog, {query: `{
    first:patch(limit:1){id} next:patch(offset:1,limit:1){id}
    last:patch(order_by:{id:desc},limit:1){id}
    sparse:patch(where:{id:{_in:[1,30,32]}},limit:1){id}
    named:patch(where:{name:{_eq:"Hide ads"}},order_by:{id:desc},offset:1,limit:1){id}
    patch_aggregate(limit:1){aggregate{count sum{id}} nodes{id}}
  }`});
  assert.deepEqual(structuredClone(result.data), {first: [{id: 2}], next: [{id: 3}], last: [{id: 31}],
    sparse: [{id: 30}], named: [{id: 30}], patch_aggregate: {aggregate: {count: 1, sum: {id: 2}}, nodes: [{id: 2}]}},
    JSON.stringify(result.errors));
  assert.deepEqual(pages.filter(page => catalog.loaded.has(page)), [...pages.slice(0, 3), ...pages.slice(-3)]);
});

test("Legacy package windows stop at public versions without reading unrelated shards", async () => {
  const {files, pages} = wideLegacySnapshot();
  const {env} = fixture(files);
  const catalog = await new Catalog(env.DATA_BASE_URL, env.FETCH).initialize();
  const result = await runGraphQL(catalog, {query: `{
    package(limit:1){id} next:package(offset:1,limit:1){id} last:package(order_by:{id:desc},limit:1){id}
    package_by_pk(id:1){id} package_aggregate(limit:1){aggregate{count} nodes{id}}
  }`});
  assert.deepEqual(structuredClone(result.data), {package: [{id: 2}], next: [{id: 3}], last: [{id: 3}],
    package_by_pk: null, package_aggregate: {aggregate: {count: 1}, nodes: [{id: 2}]}}, JSON.stringify(result.errors));
  assert.deepEqual(pages.filter(page => catalog.loaded.has(page)), pages.slice(0, 2));
});

test("Legacy windows fail closed when proving visibility would exceed the shard budget", async () => {
  const {files, pages} = wideLegacySnapshot();
  for (const page of pages) files[page][0].hidden = true;
  for (const field of ["patch(limit:1){id}", "package(limit:1){id}", "patch_aggregate{aggregate{count}}"]) {
    const {env} = fixture(files);
    const catalog = await new Catalog(env.DATA_BASE_URL, env.FETCH).initialize();
    const result = await runGraphQL(catalog, {query: `{${field}}`});
    assert.match(result.errors?.[0]?.message ?? "", /too many shards/);
    assert.ok(pages.filter(page => catalog.loaded.has(page)).length <= 24);
  }
});

test("Static packages without patch statistics require a public link to the exact version", async () => {
  const {files} = legacySnapshot();
  const {env} = fixture(files);
  const catalog = await new Catalog(env.DATA_BASE_URL, env.FETCH).initialize();
  const result = await runGraphQL(catalog, {query: `{
    patch{id} package_by_pk(id:3){id version} package(order_by:{id:desc},limit:1){id}
    package_aggregate{aggregate{count} nodes{id version}}
    private:package(where:{version:{_eq:"private"}}){id}
  }`});
  assert.deepEqual(structuredClone(result.data), {patch: publicIds, package_by_pk: null, package: [{id: 2}],
    package_aggregate: {aggregate: {count: 2}, nodes: [{id: 1, version: "1.0"}, {id: 2, version: "2.0"}]}, private: []},
    JSON.stringify(result.errors));
});

test("A hidden column alone does not certify the public package inventory", async () => {
  const {files} = legacySnapshot();
  files["patch-statistics.json"] = {columns: ["id", "hidden"], aggregate: {}};
  const {env} = fixture(files);
  const catalog = await new Catalog(env.DATA_BASE_URL, env.FETCH).initialize();
  const result = await runGraphQL(catalog, {query: `{
    package_by_pk(id:3){id} package(distinct_on:[name],order_by:{id:desc}){id}
    linked:package(where:{patch_packages_aggregate:{count:{predicate:{_gte:0}}}}){id}
  }`});
  assert.deepEqual(structuredClone(result.data), {package_by_pk: null, package: [{id: 2}], linked: [{id: 1}, {id: 2}]},
    JSON.stringify(result.errors));
});

test("D1 recovered bundle predicates use current records for text windows and aggregates", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  const bundleId = "c".repeat(24);
  f.add("bundle", bundleId, {...f.old.bundle, id: 3, legacy_id: 3, catalog_id: bundleId, source_fk: 1,
    description: "Recovered bundle"});
  const [patch] = JSON.parse(f.old.bodies["patches/00000.json"]);
  f.add("patch", "recovered", {...patch, id: 3, legacy_id: 3, catalog_id: "recovered", bundle_fk: 3,
    bundle_id: bundleId, name: "Recovered"});
  const rows = [{id: 3}];
  for (const filter of ['q:"Recovered"', 'where:{bundle_fk:{_eq:3}}', `q:"Recovered",bundle_id:"${bundleId}"`])
    assert.deepEqual((await f.graph(`{patch(${filter}){id}}`)).data, {patch: rows});
  const fk = 'patch(q:"Recovered",where:{bundle_fk:{_eq:3}})';
  const related = 'patch(q:"Recovered",where:{bundle:{id:{_eq:3}}})';
  for (const aliases of [`a:${fk}{id} b:${related}{id}`, `b:${related}{id} a:${fk}{id}`]) {
    const result = await f.graph(`{${aliases}
      nested:patch(q:"Recovered",where:{_and:[{bundle_fk:{_in:[1,3]}},{bundle:{_and:[{id:{_in:[2,3]}}]}}]}){id}
      owner:patch(q:"Recovered",where:{bundle:{source_fk:{_eq:1},description:{_eq:"Recovered bundle"}}}){id}
      conflict:patch(q:"Recovered",where:{bundle_fk:{_eq:3},bundle:{id:{_eq:1}}}){id}
      patch_aggregate(where:{name:{_ilike:"Recovered"},bundle:{id:{_eq:3}}}){aggregate{count} nodes{id}}
      historical_patches(where:{id:{_eq:3}}){id bundle{id}}
    }`);
    assert.deepEqual(result.data, {a: rows, b: rows, nested: rows, owner: rows, conflict: [],
      patch_aggregate: {aggregate: {count: 1}, nodes: rows}, historical_patches: [{id: 3, bundle: {id: 3}}]},
      JSON.stringify(result.errors));
  }
  assert.ok(f.queryLog.some(sql => sql.includes("instr(lower(") && sql.includes("json_extract(r.data,'$.bundle_fk')=?")));
});

function disabledSourceSnapshot() {
  const base = fixture();
  const [source] = JSON.parse(base.bodies["sources.json"]);
  const disabled = {...source, id: "s2", legacy_id: 2, enabled: false, bundles: [base.dev.id]};
  const off = {...base.dev, source_id: disabled.id};
  const [patch] = JSON.parse(base.bodies["patches/00000.json"]);
  const pages = Array.from({length: 27}, (_, i) => `patches/${String(i).padStart(5, "0")}.json`);
  const files = {
    "sources.json": [{...source, bundles: [base.bundle.id]}, disabled], "bundles.json": [base.bundle, off],
    "patch-index.json": {pages, packages: {"com.video": pages}, patch_ids: {27: pages.slice(-1)},
      bundles: {[off.id]: pages.slice(0, -1), [base.bundle.id]: pages.slice(-1)}},
    "package-records.json": [{id: 1, name: "com.video", version: "private"}, {id: 2, name: "com.video", version: "1.0"}]
  };
  for (const [i, page] of pages.entries()) {
    const bundle = i === pages.length - 1 ? base.bundle : off;
    files[page] = [{...patch, id: bundle.id + ":" + i, legacy_id: i + 1, source_id: bundle.source_id,
      bundle_id: bundle.id, packages: [{name: "com.video", versions: [bundle === off ? "private" : "1.0"]}]}];
  }
  return {files, pages};
}

test("Legacy patch and package windows skip shards with no indexed candidate", async () => {
  const {files, pages} = disabledSourceSnapshot();
  for (const stats of [undefined, {count: 1, columns: ["id"], aggregate: {}}]) {
    if (stats) files["patch-statistics.json"] = stats;
    const {env, manifest} = fixture(files);
    manifest.counts = {sources: 2, bundles: 2, patches: 27};
    const catalog = await new Catalog(env.DATA_BASE_URL, env.FETCH).initialize();
    const result = await runGraphQL(catalog, {query: `{
      patch(limit:1){id} scoped:patch(where:{id:{_gt:0}},limit:1){id}
      pkg:patch(package_name:"com.video",limit:1){id}
      last:patch(order_by:{id:desc},limit:1){id} empty:patch(offset:1,limit:1){id}
    }`});
    const rows = [{id: 27}];
    assert.deepEqual(structuredClone(result.data), {patch: rows, scoped: rows, pkg: rows, last: rows, empty: []},
      JSON.stringify(result.errors));
    assert.deepEqual(pages.filter(page => catalog.loaded.has(page)), pages.slice(-1));
  }
});

test("D1 fallback resolves recovered sources and bundles before any sibling reads their relationships", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  const [source] = JSON.parse(f.old.bodies["sources.json"]);
  const metadata = {...source.source_metadatum, id: 9, owner_name: "Recovered"};
  f.add("source", "s4", {...source, id: 4, legacy_id: 4, catalog_id: "s4", source_metadatum: metadata});
  f.add("source_metadata", "s4", {...metadata, source_fk: 4});
  const recovered = "c".repeat(24);
  for (const [id, catalog_id, source_fk] of [[3, recovered, 1], [4, "d".repeat(24), 4]])
    f.add("bundle", catalog_id, {...f.old.bundle, id, legacy_id: id, catalog_id, source_fk,
      source_id: "s" + source_fk, description: "Recovered " + id});
  const [patch] = JSON.parse(f.old.bodies["patches/00000.json"]);
  f.add("patch", "recovered", {...patch, id: 3, legacy_id: 3, catalog_id: "recovered", bundle_fk: 3, bundle_id: recovered});
  const roots = `bundle_by_pk(id:3){id description patches(limit:1){id}}
    source_by_pk(id:1){bundles(limit:4,order_by:{id:asc}){id}}
    recovered:source_by_pk(id:4){id source_metadatum{id} bundles(limit:1){id source{id}}}
    source_metadata_by_pk(id:9){source{id}} bundle_aggregate{aggregate{count}}`;
  const patches = `patch(where:{id:{_eq:3}},limit:1){bundle{id source{bundles(limit:4,order_by:{id:asc}){id}}}}`;
  const direct = await f.graph(`{${roots} ${patches}}`);
  assert.equal(direct.errors, undefined);
  assert.deepEqual(direct.data.source_by_pk.bundles, [{id: 1}, {id: 2}, {id: 3}]);
  assert.equal(direct.data.recovered.bundles[0].id, 4);
  for (const fields of [`${roots} ${patches}`, `${patches} ${roots}`]) {
    const result = await f.graph(`{${fields} refresh_jobs_by_pk(id:7){status}}`);
    assert.deepEqual(result.data, {...direct.data, refresh_jobs_by_pk: null}, JSON.stringify(result.errors));
  }
});

test("Static package versions need a public bundle even when patch statistics report no hidden rows", async () => {
  const {files, pages} = disabledSourceSnapshot();
  files["patch-statistics.json"] = {count: 1, columns: ["id", "hidden"], aggregate: {max: {hidden: false}}};
  const {env, manifest} = fixture(files);
  manifest.counts = {sources: 2, bundles: 2, patches: 27};
  const catalog = await new Catalog(env.DATA_BASE_URL, env.FETCH).initialize();
  const result = await runGraphQL(catalog, {query: `{
    package(limit:1){id version} package_by_pk(id:1){id} package_aggregate{aggregate{count} nodes{id version}}
  }`});
  const rows = [{id: 2, version: "1.0"}];
  assert.deepEqual(structuredClone(result.data), {package: rows, package_by_pk: null,
    package_aggregate: {aggregate: {count: 1}, nodes: rows}}, JSON.stringify(result.errors));
  assert.deepEqual(pages.filter(page => catalog.loaded.has(page)), pages.slice(-1));
});

test("Public patch statistics do not certify package links to unavailable bundles", async () => {
  const base = fixture();
  const patches = JSON.parse(base.bodies["patches/00000.json"]);
  patches[1].packages = [{name: "com.video", versions: ["retired"]}];
  const {env} = fixture({"bundles.json": [base.bundle, {...base.dev, availability: "unavailable"}],
    "patches/00000.json": patches, "packages.json": [{name: "com.video", versions: ["1.0", "2.0", "retired"]}],
    "patch-statistics.json": {count: 2, columns: ["id", "hidden"], aggregate: {max: {hidden: false}}}});
  const catalog = await new Catalog(env.DATA_BASE_URL, env.FETCH).initialize();
  const result = await runGraphQL(catalog, {query: "{package_by_pk(id:3){id} package_aggregate{aggregate{count}}}"});
  assert.deepEqual(structuredClone(result.data), {package_by_pk: null, package_aggregate: {aggregate: {count: 2}}},
    JSON.stringify(result.errors));
});

test("Healthy static package roots do not read oversized release bodies or patch shards", async () => {
  const {files, pages} = disabledSourceSnapshot();
  files["sources.json"][1].enabled = true;
  files["patch-index.json"].patch_ids = Object.fromEntries(pages.map((page, i) => [i + 1, [page]]));
  files["package-records.json"].push({id: 3, name: "com.video", version: "unlinked"});
  files["patch-statistics.json"] = {count: 27, public_index_version: 1, excluded_package_ids: [3]};
  const columns = ["id", "legacy_id", "source_id", "availability"];
  files["graphql-bundles.json"] = {columns, rows: files["bundles.json"].map(row => columns.map(key => row[key]))};
  const {env, manifest} = fixture(files);
  manifest.counts = {sources: 2, bundles: 2, patches: 27};
  manifest.files["bundles.json"].bytes = 24 * 1024 * 1024;
  const catalog = await new Catalog(env.DATA_BASE_URL, env.FETCH).initialize();
  const result = await runGraphQL(catalog, {query: "{package(limit:1){id} package_aggregate{aggregate{count}}}"});
  assert.deepEqual(structuredClone(result.data), {package: [{id: 1}], package_aggregate: {aggregate: {count: 2}}},
    JSON.stringify(result.errors));
  assert.ok(!catalog.loaded.has("bundles.json") && !catalog.loaded.has("patch-index.json"));
  assert.ok(!pages.some(page => catalog.loaded.has(page)));
});

test("D1 public bundle types agree across SQL, fallback and relationships without changing history", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  f.sqlite.exec(`UPDATE catalog_records SET data=json_set(data,'$.bundle_type',
    CASE json_extract(data,'$.id') WHEN 1 THEN 'ReSeam:v1' ELSE 'Reseam' END) WHERE kind='bundle'`);
  const query = `bundle_by_pk(id:1){bundle_type}
    bundle(where:{bundle_type:{_eq:"Reseam"}}){id bundle_type}
    raw:bundle(where:{bundle_type:{_in:["ReSeam:v1"]}}){id}
    patch(where:{bundle:{bundle_type:{_eq:"Reseam"}}}){id bundle{bundle_type}}
    bundle_aggregate{aggregate{count(columns:[bundle_type],distinct:true)}}
    historical_bundles(where:{bundle_type:{_eq:"ReSeam:v1"}}){id bundle_type}
    historical_patches(where:{bundle:{bundle_type:{_eq:"ReSeam:v1"}}}){id bundle{bundle_type}}`;
  const family = {bundle_type: "Reseam"}, raw = {bundle_type: "ReSeam:v1"};
  const expected = {bundle_by_pk: family, bundle: [1, 2].map(id => ({id, ...family})), raw: [],
    patch: [1, 2].map(id => ({id, bundle: family})), bundle_aggregate: {aggregate: {count: 1}},
    historical_bundles: [{id: 1, ...raw}], historical_patches: [{id: 1, bundle: raw}]};
  for (const extra of ["", "sum:bundle_aggregate{aggregate{sum{id}}}"]) {
    const result = await f.graph(`{${query} ${extra}}`);
    assert.deepEqual(result.data, {...expected, ...(extra ? {sum: {aggregate: {sum: {id: 3}}}} : {})},
      JSON.stringify(result.errors));
  }
});

test("Legacy package arrays are not public evidence for sibling versions on static or D1", async t => {
  const {files} = legacySnapshot();
  const {env} = fixture(files);
  const catalog = await new Catalog(env.DATA_BASE_URL, env.FETCH).initialize();
  const query = `package_by_pk(id:3){id} package(limit:1){version versions}
    patch(limit:1){patch_packages(limit:1){package{version versions}}}`;
  const pkg = {version: "1.0", versions: null};
  const expected = {package_by_pk: null, package: [pkg], patch: [{patch_packages: [{package: pkg}]}]};
  const result = await runGraphQL(catalog, {query: `{${query}}`});
  assert.deepEqual(structuredClone(result.data), expected, JSON.stringify(result.errors));
  const f = legacyD1(t);
  const versions = ["1.0", "2.0", "private"];
  f.sqlite.prepare("UPDATE catalog_records SET data=json_set(data,'$.versions',json(?)) WHERE kind='package'")
    .run(JSON.stringify(versions));
  for (const extra of ["", "refresh_jobs_by_pk(id:7){status}"]) {
    const response = await f.graph(`{${query} historical_packages(where:{id:{_eq:1}}){versions} ${extra}}`);
    assert.deepEqual(response.data, {...expected, historical_packages: [{versions}],
      ...(extra ? {refresh_jobs_by_pk: null} : {})}, JSON.stringify(response.errors));
  }
});

function unverifiedPostings(reason, compact) {
  const base = fixture();
  const bundles = [{...base.bundle, ...(reason === "retired" ? {availability: "unavailable"} : {})},
    {...base.dev, bundle_type: "ReSeam:v1"}];
  const [first, last] = JSON.parse(base.bodies["patches/00000.json"]);
  first.loader_excluded = reason === "excluded";
  first.packages = [{name: "com.video", versions: ["private"]}];
  const pages = ["patches/00000.json", "patches/00001.json"];
  const files = {"bundles.json": bundles, [pages[0]]: [first], [pages[1]]: [last],
    "packages.json": [{name: "com.video", versions: ["1.0", "2.0", "private"]}],
    "patch-index.json": {pages, patch_ids: {1: [pages[0]], 2: [pages[1]]}, packages: {"com.video": pages},
      bundles: {[first.bundle_id]: [pages[0]], [last.bundle_id]: [pages[1]]}},
    "patch-name-ids.json": {"Hide ads": [1, 2]},
    "patch-package-counts.json": {"com.video": {[pages[0]]: 1, [pages[1]]: 1}},
    "patch-statistics.json": {count: 2, columns: ["id", "hidden"], aggregate: {max: {hidden: false}}}};
  if (compact) {
    const columns = ["id", "source_id", "legacy_id", "bundle_type"];
    if (compact === "current") columns.push("availability");
    const rows = bundles.map(bundle => columns.map(key => bundle[key] ?? null));
    files["graphql-bundles.json"] = {columns, rows};
    files["app-bundles.json"] = rows.map(row => Object.fromEntries(columns.map((key, i) => [key, row[i]])));
  }
  return fixture(files);
}

test("A false hidden maximum cannot certify retired bundles or loader exclusions for static windows", async () => {
  for (const reason of ["retired", "excluded"]) for (const compact of [null, "legacy", "current"]) {
    const {env, manifest} = unverifiedPostings(reason, compact);
    if (compact === "current") manifest.files["bundles.json"].bytes = 24 * 1024 * 1024;
    if (compact === "legacy" && reason === "excluded") delete manifest.files["patch-statistics.json"];
    const catalog = await new Catalog(env.DATA_BASE_URL, env.FETCH).initialize();
    const result = await runGraphQL(catalog, {query: `{
      bundle{id} family:bundle(where:{bundle_type:{_eq:"Reseam"}}){id bundle_type}
      patch{id} first:patch(limit:1){id} next:patch(offset:1,limit:1){id}
      named:patch(where:{name:{_eq:"Hide ads"}},limit:1){id}
      pkg:patch(package_name:"com.video",offset:1,limit:1){id}
      last:patch(package_name:"com.video",offset:1,order_by:{id:desc},limit:1){id}
      package_by_pk(id:3){id} package_aggregate{aggregate{count}}
      patch_aggregate{aggregate{count sum{id}} nodes{id}}
      exact:patch_aggregate(where:{name:{_eq:"Hide ads"}}){aggregate{count sum{id}} nodes{id}}
    }`});
    const rows = [{id: 2}], summary = {aggregate: {count: 1, sum: {id: 2}}, nodes: rows};
    const bundle = reason === "retired" ? rows : [{id: 1}, ...rows];
    assert.deepEqual(structuredClone(result.data), {bundle, family: [{id: 2, bundle_type: "Reseam"}],
      patch: rows, first: rows, next: [], named: rows, pkg: [], last: [], package_by_pk: null,
      package_aggregate: {aggregate: {count: 2}}, patch_aggregate: summary, exact: summary},
      JSON.stringify({reason, compact, errors: result.errors}));
    assert.deepEqual((await catalog.bundles({compact: true})).map(row => row.legacy_id), bundle.map(row => row.id));
    if (compact === "current") assert.ok(!catalog.loaded.has("bundles.json"));
  }
});

test("Static patch windows charge distinct shards across package, text and ordinary aliases", async () => {
  const {files, pages} = wideLegacySnapshot();
  for (const page of pages) files[page][0].hidden = true;
  files[pages[26]][0].hidden = false;
  files["search-v2/1-4.json"] = {ads: pages};
  for (const fields of ['patch(package_name:"com.video",limit:1){id}', 'patch(q:"ads",limit:1){id}',
    `a:patch(where:{id:{_in:[1,2,3,4,5,6,7,8,9,10,11,12]}},limit:1){id}
     b:patch(package_name:"com.video",q:"ads",order_by:{id:desc},offset:1,limit:1){id}`]) {
    // Each alias alone fits (12 and 17 shards), but their union exceeds 24.
    if (fields.startsWith("a:")) files[pages[15]][0].hidden = false;
    const {env} = fixture(files);
    const catalog = await new Catalog(env.DATA_BASE_URL, env.FETCH).initialize();
    const result = await runGraphQL(catalog, {query: `{${fields}}`});
    assert.match(result.errors?.[0]?.message ?? "", /too many shards/, fields);
    assert.equal(pages.filter(page => catalog.loaded.has(page)).length, 24);
  }
});

test("Reusing the same 24 static shards for package aliases costs one window", async () => {
  const {files, pages} = wideLegacySnapshot();
  for (const [i, page] of pages.entries()) files[page][0].hidden = i < 24;
  const {env} = fixture(files);
  const catalog = await new Catalog(env.DATA_BASE_URL, env.FETCH).initialize();
  const result = await runGraphQL(catalog, {query: `{
    first:patch(package_name:"com.video",limit:1){id}
    same:patch(package_name:"com.video",limit:1){id}
  }`});
  assert.deepEqual(structuredClone(result.data), {first: [{id: 25}], same: [{id: 25}]}, JSON.stringify(result.errors));
  assert.equal(pages.filter(page => catalog.loaded.has(page)).length, 24);
});
