import assert from "node:assert/strict";
import test from "node:test";
import {D1Catalog} from "../src/d1-catalog.js";
import {runGraphQL} from "../src/graphql.js";
import {d1Fixture} from "./d1-fixture.js";

async function fixture(t) {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  return {catalog:await new D1Catalog(f.env).initialize(), log:f.queryLog};
}

for (const field of ["patches", "patches_aggregate"]) {
  test(`${field} argument errors only surface on reachable children`, async t => {
    const {catalog} = await fixture(t);
    const run = ids => runGraphQL(catalog, {
      query:`query($x:Int=1) {
        source(limit:1){bundles(where:{id:{_in:[${ids}]}}){
          ${field}(where:{id:{_in:[$x]}}){${field === "patches" ? "id" : "aggregate{count}"}}
        }} patch(q:"ads",limit:0){id}
      }`, variables:{x:null}
    });
    const empty = await run("");
    assert.equal(empty.errors, undefined);
    assert.deepEqual(empty.data.source[0].bundles, []);
    const reached = await run("1");
    assert.match(reached.errors[0].message, /Argument .*invalid value/);
  });
}

for (const field of ["bundles", "bundles_aggregate"]) {
  test(`linked ${field} pagination only applies to reached children`, async t => {
    const links = "patches(limit:1){patch_packages(limit:1){patch_fk}}";
    const selection = field === "bundles" ? links : `aggregate{count} nodes{${links}}`;
    const run = async (threshold, limit = 1, directive = "", sibling = "") => {
      const {catalog} = await fixture(t);
      const filter = `where:{patches:{id:{_gt:${threshold}}}}`;
      return runGraphQL(catalog, {query:`{
        source(limit:1){
          bundles(limit:1,${filter}){source{${field}(limit:${limit},offset:-1,${filter}) ${directive}{${selection}}}}
          ${sibling}
        } patch(q:"ads",limit:0){id}
      }`});
    };
    await t.test("empty parent", async () => {
      const result = await run(999);
      assert.equal(result.errors, undefined);
      assert.deepEqual(result.data.source[0].bundles, []);
    });
    await t.test("valid sibling", async () => {
      const result = await run(999, 1, "", `other:bundles(limit:1,where:{patches:{id:{_gt:0}}}){${links}}`);
      assert.equal(result.errors, undefined);
      assert.deepEqual(result.data.source[0].bundles, []);
      assert.equal(result.data.source[0].other[0].patches[0].patch_packages[0].patch_fk, 1);
    });
    await t.test("reached child", async () => {
      const result = await run(0);
      assert.match(result.errors[0].message, /offset must be/);
      assert.deepEqual(result.errors[0].path, ["source", 0, "bundles", 0, "source", field]);
    });
    await t.test("skipped child", async () => {
      const result = await run(0, 1, "@skip(if:true)");
      assert.equal(result.errors, undefined);
      assert.deepEqual(Object.keys(result.data.source[0].bundles[0].source), []);
    });
    await t.test("zero limit ignores offset", async () => {
      const result = await run(0, 0);
      assert.equal(result.errors, undefined);
      const child = result.data.source[0].bundles[0].source[field];
      assert.deepEqual(JSON.parse(JSON.stringify(child)), field === "bundles" ? [] : {aggregate:{count:0}, nodes:[]});
    });
  });
}

test("planning patch children does not evaluate bundle description predicates", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  f.sqlite.exec(`UPDATE catalog_records SET data=json_set(data,'$.description','visible') WHERE kind='bundle'`);
  const run = ids => f.graph(`{
    source(limit:1){bundles(where:{id:{_in:[${ids}]}}){
      patches(where:{bundle:{description:{_regex:"["}}}){id}
    }} patch(q:"ads",limit:0){id}
  }`);
  const empty = await run("");
  assert.equal(empty.errors, undefined);
  assert.deepEqual(empty.data.source[0].bundles, []);
  const reached = await run("1");
  assert.match(reached.errors[0].message, /regex|regular expression/i);
});

test("aligned fallback text filters use certified postings even with many Unicode candidates", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  const key = "generations/test.json", document = JSON.parse(f.objects.get(key));
  document.patch_indexes_aligned = true;
  f.objects.set(key, JSON.stringify(document));
  for (let id = 3; id <= 5003; id++)
    f.add("patch", `unicode:${id}`, {id, name:"Café", bundle_fk:1, bundle_id:f.old.bundle.catalog_id});
  const result = await f.graph('{patch(q:"zzzz",where:{id:{_gt:0}},limit:1){id}}');
  assert.equal(result.errors, undefined);
  assert.deepEqual(result.data.patch, []);
  assert.ok(f.reads.includes("objects/" + document.files["patch-index.json"]));
  assert.ok(!f.queryLog.some(sql => sql.includes("instr(lower(")));
});

test("case variants share one complete SQLite patch read across distinct selections", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  for (let id = 3; id < 4903; id++)
    f.add("patch", String(id), {id, catalog_id:String(id), name:`abcde ${id}`, bundle_fk:1,
      bundle_id:f.old.bundle.id, packages:[]});
  const catalog = await new D1Catalog(f.env).initialize();
  const read = catalog.patchRows.bind(catalog);
  const scans = [];
  catalog.patchRows = async args => {
    const page = await read(args);
    scans.push(page.scanned);
    return page;
  };
  const fields = Array.from({length:21}, (_, i) => {
    const q = [..."abcde"].map((c, bit) => i & (1 << bit) ? c.toUpperCase() : c).join("");
    return `p${i}:patch(q:"${q}",order_by:{name:asc},limit:1){id}`;
  });
  const result = await runGraphQL(catalog, {query:`{${fields.join(" ")}
    other:patch(q:"ads",order_by:{name:asc},limit:1){id}
    last:patch(q:"ABCDE",order_by:{name:desc},limit:1){id}
  }`});
  assert.equal(result.errors?.[0]?.message, undefined);
  for (const i of fields.keys()) assert.equal(result.data[`p${i}`][0].id, 10);
  assert.equal(result.data.other[0].id, 1);
  assert.equal(result.data.last[0].id, 999);
  assert.deepEqual(scans.sort((a,b) => a-b), [2,4900]);
});

test("SQLite patch membership filters share reads without folding exact names or packages", async t => {
  const {catalog} = await fixture(t);
  const read = catalog.patchRows.bind(catalog);
  let calls = 0;
  catalog.patchRows = args => { calls++; return read(args); };
  const result = await runGraphQL(catalog, {query:`{
    a:patch(q:"ads",where:{id:{_in:[1,2,1]}},order_by:{name:asc}){id}
    b:patch(q:"ADS",where:{id:{_in:[2,1]}},order_by:{name:asc}){id}
    c:patch(q:"ads",where:{id:{_eq:1}},order_by:{name:asc}){id}
    d:patch(q:"ads",where:{id:{_in:[1]}},order_by:{name:asc}){id}
    e:patch(q:"ads",package_name:"com.video",order_by:{name:asc}){id}
    f:patch(q:"ads",package_name:"COM.VIDEO",order_by:{name:asc}){id}
    g:patch(q:"ads",where:{name:{_eq:"Hide ads"}},order_by:{name:asc}){id}
    h:patch(q:"ads",where:{name:{_eq:"hide ads"}},order_by:{name:asc}){id}
  }`});
  assert.equal(result.errors, undefined);
  assert.deepEqual(Object.values(result.data).map(rows => rows.map(row => row.id)),
    [[1,2],[1,2],[1],[1],[1,2],[],[1,2],[]]);
  assert.equal(calls, 6);
});

test("overlapping search windows share candidate reads but not direction or filter", async t => {
  const {catalog, log} = await fixture(t);
  const result = await runGraphQL(catalog, {query:`{
    first:patch(q:"ads",limit:1){id}
    next:patch(q:"ADS",package_name:"",offset:1,limit:1){id}
    last:patch(q:"ads",order_by:{id:desc},limit:1){id}
    absent:patch(q:"absent",limit:1){id}
  }`});
  assert.equal(result.errors, undefined);
  assert.deepEqual(Object.values(result.data).map(rows => rows.map(row => row.id)), [[1],[2],[2],[]]);
  assert.equal(log.filter(sql => sql.includes("instr(lower(")).length, 3);
});

test("independent GraphQL searches bound concurrent reads without dropping aliases", async t => {
  const {catalog} = await fixture(t);
  const read = catalog.patchRows.bind(catalog);
  let active = 0, peak = 0, calls = 0;
  catalog.patchRows = async args => {
    calls++;
    peak = Math.max(peak, ++active);
    try { return await read(args); }
    finally { active--; }
  };
  const fields = Array.from({length:16}, (_, i) => `p${i}:patch(q:"other${i}",limit:1){id}`);
  const result = await runGraphQL(catalog, {query:`{${fields.join(" ")}}`});
  assert.equal(result.errors, undefined);
  assert.equal(Object.keys(result.data).length, fields.length);
  assert.equal(calls, fields.length);
  assert.ok(peak <= 4, `peak ${peak}`);
});

function trackDispatch(db, beforeRead = () => {}) {
  const stats = {active:0, peak:0, calls:[]};
  async function dispatch(mode, read) {
    stats.calls.push(mode);
    stats.peak = Math.max(stats.peak, ++stats.active);
    try {
      await new Promise(resolve => setImmediate(resolve));
      beforeRead();
      return await read();
    } finally { stats.active--; }
  }
  const prepare = db.prepare.bind(db);
  const all = new WeakMap();
  db.batch = statements => dispatch("batch", () => Promise.all(statements.map(statement => all.get(statement)())));
  db.prepare = sql => {
    const statement = prepare(sql);
    all.set(statement, statement.all.bind(statement));
    for (const mode of ["all", "first"]) {
      const read = statement[mode].bind(statement);
      statement[mode] = () => dispatch(mode, read);
    }
    return statement;
  };
  return stats;
}

for (const plan of ["normal", "fallback", "mixed"]) {
  test(`D1 dispatch bounds ${plan} GraphQL aliases at the binding`, async t => {
    const {catalog} = await fixture(t);
    const stats = trackDispatch(catalog.env.DB);
    const graph = catalog.graph.bind(catalog);
    let planned;
    catalog.graph = async (...args) => {
      const result = await graph(...args);
      planned = Boolean(result);
      return result;
    };
    const fields = Array.from({length:16}, (_, i) => plan === "fallback" ?
      `p${i}:patch(q:"other${i}",limit:1){id}` : `p${i}:patch(where:{id:{_eq:${i+1}}},limit:1){id}`);
    if (plan === "mixed") fields.push('text:patch(q:"ads",limit:1){id}');
    const result = await runGraphQL(catalog, {query:`{${fields.join(" ")}}`});
    assert.equal(result.errors, undefined);
    assert.equal(planned, plan === "normal");
    assert.equal(Object.keys(result.data).length, fields.length);
    for (let i = 0; i < 16; i++) assert.deepEqual(result.data[`p${i}`].map(row => row.id),
      plan !== "fallback" && i < 2 ? [i+1] : []);
    if (plan === "mixed") assert.equal(result.data.text[0].id, 1);
    t.diagnostic(`${stats.calls.length} binding calls, peak ${stats.peak}`);
    assert.equal(stats.calls.length, fields.length + (planned ? 0 : 2));
    assert.equal(stats.peak, 4);
  });
}

test("D1 dispatch checks the breaker after waiting for capacity", async t => {
  const {catalog} = await fixture(t);
  const stats = trackDispatch(catalog.env.DB, () => { throw Object.assign(new Error(), {code:7429}); });
  const reads = Array.from({length:8}, (_, i) => catalog.db.prepare(`SELECT ${i}`).first());
  const results = await Promise.allSettled(reads);
  for (const result of results) assert.equal(result.reason?.message, "D1_OVERLOADED");
  assert.equal(stats.calls.length, 4);
});

test("D1 dispatch releases failed slots and shares queued batch statements", async t => {
  const {catalog} = await fixture(t);
  const db = catalog.env.DB;
  let failures = 0;
  const stats = trackDispatch(db, () => {
    if (failures++ < 4) throw new Error("read failed");
  });
  const budget = catalog.remainingQueries();
  const failed = Array.from({length:4}, (_, i) => assert.rejects(catalog.db.prepare(`SELECT ${i}`).first(), /read failed/));
  const pair = catalog.readPair(["SELECT ? AS id", "SELECT ? AS n"], 1);
  const shared = catalog.db.prepare("SELECT ? AS id").bind(1).all();
  const scan = catalog.db.prepare("SELECT 2 AS id").scan();
  assert.equal(catalog.remainingQueries(), budget - 7);
  await Promise.all(failed);
  assert.equal((await pair)[0], await shared);
  assert.equal((await pair)[1].results[0].n, 1);
  assert.equal((await scan).results[0].id, 2);
  assert.deepEqual(stats.calls, ["first", "first", "first", "first", "batch", "all"]);
  assert.equal(stats.peak, 4);
});

test("wide nested patch predicates stay in the inventory resolver", async t => {
  const {catalog,log} = await fixture(t);
  const query = `query($xs:[patch_bool_exp!]){
    source(limit:1){bundles(where:{patches:{_and:$xs}}){id}}
    patch(q:"ads",limit:1){id}
  }`;
  const result = await runGraphQL(catalog, {query,variables:{xs:Array(1100).fill({id:{_is_null:false}})}});
  assert.equal(result.errors,undefined);
  assert.equal(result.data.source[0].bundles[0].id,1);
  assert.ok(!log.some(sql => (sql.match(/ AND /g)?.length ?? 0) > 512));
});

test("nested patch ID aliases share lookups when most bundles belong to another source", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  f.add("source", "s2", {id:2, catalog_id:"s2", enabled:true});
  f.sqlite.exec(`WITH RECURSIVE ids(n) AS (VALUES(3) UNION ALL SELECT n+1 FROM ids WHERE n < 20000)
    INSERT INTO catalog_records SELECT 'bundle',printf('%024d',n),1,NULL,
      json_object('id',n,'catalog_id',printf('%024d',n),'source_fk',2,'source_id','s2'),'test' FROM ids`);
  f.add("patch", "other", {id:3, bundle_fk:3, bundle_id:String(3).padStart(24,"0")});
  const catalog = await new D1Catalog(f.env).initialize();
  const fields = Array.from({length:100}, (_, i) => `b${i+1}:bundles(limit:1,where:{patches:{id:{_eq:${i+1}}}}){id}`);
  const result = await runGraphQL(catalog, {query:`{
    source(limit:1){${fields.join(" ")}} patch(q:"ads",limit:1){id}
  }`});
  const pages = f.queryLog.filter(sql => sql.includes("ORDER BY r.record_key LIMIT 100")).length;
  t.diagnostic(`${f.queryLog.length} statements including ${pages} inventory pages`);
  assert.equal(result.errors?.[0]?.message, undefined);
  assert.equal(result.data.patch[0].id, 1);
  for (let id = 1; id <= fields.length; id++)
    assert.deepEqual(result.data.source[0][`b${id}`].map(row => row.id), id <= 2 ? [id] : []);
  assert.ok(f.queryLog.length <= pages + 3);
  const lookup = f.queryLog.find(sql => sql.includes("json_each(?)") && sql.includes("$.bundle_fk"));
  const plan = f.sqlite.prepare("EXPLAIN QUERY PLAN " + lookup).all("[1,2,3]");
  assert.ok(plan.some(row => row.detail.includes("catalog_numeric_id")), JSON.stringify(plan));
});

test("nested patch siblings share the last SQLite statement after 29600 bundles", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  f.sqlite.exec(`WITH RECURSIVE ids(n) AS (VALUES(3) UNION ALL SELECT n+1 FROM ids WHERE n < 29600)
    INSERT INTO catalog_records SELECT 'bundle',printf('%024d',n),1,NULL,
      json_object('id',n,'catalog_id',printf('%024d',n),'source_fk',1,'source_id','s1'),'test' FROM ids`);
  const exact = "a:bundles(where:{patches:{id:{_eq:1}}}){id}";
  const range = "b:bundles(where:{patches:{id:{_gt:0}}}){id}";
  const many = Array.from({length:100}, (_, i) => `r${i}:bundles(limit:1,where:{patches:{id:{_gt:${i}}}}){id}`);
  for (const [name, fields, expected] of [
    ["exact and range", [exact, range], {a:[1], b:[1,2]}],
    ["range and exact", [range, exact], {a:[1], b:[1,2]}],
    ["wrapped exact", [exact, "b:bundles(where:{_and:[{patches:{id:{_eq:1}}}]}){id}"], {a:[1], b:[1]}],
    ["wrapped inventory first", ["b:bundles(where:{_or:[{patches:{bundle_fk:{_eq:2}}}]}){id}", exact],
      {a:[1], b:[2]}],
    ["mixed predicates", [exact, `b:bundles(where:{source_fk:{_eq:1},_not:{_not:{patches:{id:{_eq:2}}}}}){id}`],
      {a:[1], b:[2]}],
    ["aggregate order", [exact, `b:bundles(limit:2,where:{source_fk:{_eq:1}},
      order_by:[{patches_aggregate:{count:desc}},{id:asc}]){id}`], {a:[1], b:[1,2]}],
    ["subset before complete source", ["b:bundles(where:{id:{_eq:2},patches:{id:{_gt:0}}}){id}",
      "c:bundles(where:{patches:{bundle_fk:{_eq:1}}}){id}", exact], {a:[1], b:[2], c:[1]}],
    ["multiple batches", [exact, ...many], {a:[1], r0:[1], r1:[2], r99:[]}],
    ["range batches alone", many, {r0:[1], r1:[2], r99:[]}],
    ["oversized membership", [exact, `b:bundles(where:{patches:{id:{_in:[${Array(81).fill(2)}]}}}){id}`],
      {a:[1], b:[2]}],
    ["inventory sibling", [exact, "b:bundles(where:{patches:{bundle_fk:{_eq:2}}}){id}"], {a:[1], b:[2]}]
  ]) await t.test(name, async () => {
    f.queryLog.length = 0;
    const catalog = await new D1Catalog(f.env).initialize();
    const result = await runGraphQL(catalog, {query:`{
      source(limit:1){${fields.join(" ")}} patch(q:"ads",limit:0){id}
    }`});
    assert.equal(result.errors?.[0]?.message, undefined);
    assert.deepEqual(result.data.patch, []);
    for (const [key, ids] of Object.entries(expected))
      assert.deepEqual(result.data.source[0][key].map(row => row.id), ids);
    assert.equal(f.queryLog.length, 300);
    assert.ok((f.queryLog.at(-1).match(/\?/g)?.length ?? 0) <= 100);
  });
});

test("ordinary bundle children reuse complete patch relations on statement 300", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  f.sqlite.exec(`WITH RECURSIVE ids(n) AS (VALUES(3) UNION ALL SELECT n+1 FROM ids WHERE n < 29600)
    INSERT INTO catalog_records SELECT 'bundle',printf('%024d',n),1,NULL,
      json_object('id',n,'catalog_id',printf('%024d',n),'source_fk',1,'source_id','s1'),'test' FROM ids`);
  const check = async (fields, expected) => {
    f.queryLog.length = 0;
    const result = await runGraphQL(await new D1Catalog(f.env).initialize(), {query:`{
      source(limit:1,where:{bundles:{patches:{id:{_gt:0}}}}){${fields}} patch(q:"ads",limit:0){id}
    }`});
    assert.equal(result.errors?.[0]?.message, undefined);
    assert.deepEqual(JSON.parse(JSON.stringify(result.data)), {source:[expected], patch:[]});
    assert.equal(f.queryLog.length, 300);
    assert.equal(f.queryLog.filter(sql => sql.includes("loader_excluded")).length, 1);
  };
  await t.test("list", () => check("bundles(limit:2){patches{id}}",
    {bundles:[{patches:[{id:1}]},{patches:[{id:2}]}]}));
  f.add("patch", "peer", {id:3, catalog_id:"peer", bundle_id:f.old.bundle.id, bundle_fk:1, packages:[]});
  const picked = "picked:patches(where:{id:{_eq:1}}){id}";
  for (const [name, whole, all] of [
    ["list", "all:patches{id}", [{id:1},{id:3}]],
    ["aggregate", "all:patches_aggregate(order_by:{id:desc},limit:1){aggregate{count} nodes{id}}",
      {aggregate:{count:1}, nodes:[{id:3}]}]
  ]) for (const fields of [[picked, whole], [whole, picked]]) {
    await t.test(`unprefetched ${name}, ${fields[0].split(":")[0]} first`, async () => {
      f.queryLog.length = 0;
      const result = await f.graph(`{bundle(where:{id:{_eq:1}}){${fields.join(" ")}} patch(q:"ads",limit:0){id}}`);
      assert.equal(result.errors, undefined);
      assert.deepEqual(result.data, {bundle:[{picked:[{id:1}], all}], patch:[]});
      assert.equal(f.queryLog.length, 300);
      assert.equal(f.queryLog.filter(sql => sql.includes("loader_excluded")).length, 1);
    });
  }
  await t.test("ordered and filtered aggregate nodes include empty bundles", () => check(`
    bundles_aggregate(limit:3){nodes{
      picked:patches(where:{id:{_eq:3}}){id}
      all:patches_aggregate(order_by:{id:desc}){aggregate{count} nodes{id}}
    }}`, {bundles_aggregate:{nodes:[
      {picked:[{id:3}], all:{aggregate:{count:2}, nodes:[{id:3},{id:1}]}},
      {picked:[], all:{aggregate:{count:1}, nodes:[{id:2}]}},
      {picked:[], all:{aggregate:{count:0}, nodes:[]}}
    ]}}));
});

test("nested source predicates reuse statement 300 across resolver depths", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  f.sqlite.exec(`WITH RECURSIVE ids(n) AS (VALUES(3) UNION ALL SELECT n+1 FROM ids WHERE n < 29600)
    INSERT INTO catalog_records SELECT 'bundle',printf('%024d',n),1,NULL,
      json_object('id',n,'catalog_id',printf('%024d',n),'source_fk',1,'source_id','s1'),'test' FROM ids`);
  const check = async (fields, expected, {fragment = "", variables = {}, scoped = true, statements = 300} = {}) => {
    f.queryLog.length = 0;
    const query = `query${Object.keys(variables).length ? "($x:Int=1)" : ""} {
      source(limit:1){${fields}} patch(q:"ads",limit:0){id}
    } ${fragment}`;
    const result = await runGraphQL(await new D1Catalog(f.env).initialize(), {query, variables});
    assert.equal(result.errors?.[0]?.message, undefined);
    assert.deepEqual(JSON.parse(JSON.stringify(result.data)), {source:[expected], patch:[]});
    assert.equal(f.queryLog.length, statements);
    assert.equal(f.queryLog.at(-1).includes("AS fk"), scoped);
  };
  const first = "where:{patches:{id:{_eq:1}}}";
  const second = "where:{patches:{id:{_eq:2}}}";
  const siblings = `bundles(${first}){id} source_metadatum{source{bundles(${second}){id}}}`;
  const both = {bundles:[{id:1}], source_metadatum:{source:{bundles:[{id:2}]}}};
  assert.equal(f.sqlite.prepare(`SELECT json_extract(data,'$.owner_name') AS owner FROM catalog_records
    WHERE kind='source_metadata' AND json_extract(data,'$.source_fk')=1`).get().owner, "owner");
  await t.test("metadata sibling returns to the same source", () => check(siblings, both));
  await t.test("metadata owner and aggregate alias share one complete read", () => check(
    `meta:source_metadatum{id owner_name src:source{b:bundles_aggregate(${second}){nodes{patches{id}}}}}
     a:bundles(${first}){id}`,
    {meta:{id:1, owner_name:"owner", src:{b:{nodes:[{patches:[{id:2}]}]}}}, a:[{id:1}]}, {scoped:false}));
  const roots = async () => {
    f.queryLog.length = 0;
    const result = await runGraphQL(await new D1Catalog(f.env).initialize(), {query:`{
      direct:source_by_pk(id:1){bundles(${first}){id}}
      other:source_metadata_aggregate(limit:1){nodes{source{bundles(${second}){id}}}}
      viaBundle:bundle(limit:1){source{bundles(${first}){id}}}
      missing:source_by_pk(id:99){bundles(where:{patches:{bundle_fk:{_eq:1}}}){patches{id}}}
      patch(q:"ads",limit:0){id}
    }`});
    assert.equal(result.errors?.[0]?.message, undefined);
    assert.deepEqual(JSON.parse(JSON.stringify(result.data)), {
      direct:{bundles:[{id:1}]}, other:{nodes:[both.source_metadatum]},
      viaBundle:[{source:{bundles:[{id:1}]}}], missing:null, patch:[]
    });
    assert.equal(f.queryLog.length, 300);
    assert.match(f.queryLog.at(-1), /AS fk/);
  };
  await t.test("independent roots share scoped predicates", roots);
  for (const id of [1,2]) await t.test(`nested exact ${id}`, () => check(
    `bundles(${first}){source{bundles(where:{patches:{id:{_eq:${id}}}}){id}}}`,
    {bundles:[{source:{bundles:[{id}]}}]}));
  await t.test("aggregate nodes and aliased fragment", () => check(
    `outer:bundles_aggregate(${first}){nodes{again:source{...Inner}}}`,
    {outer:{nodes:[{again:{same:[{id:1}], later:{nodes:[{id:2}],aggregate:{count:1}}}}]}},
    {fragment:`fragment Inner on source {
      same:bundles(where:{_and:[{patches:{id:{_eq:1}}}]}){id}
      later:bundles_aggregate(where:{patches:{id:{_gt:1}}}){nodes{id} aggregate{count}}
    }`}));
  await t.test("invalid argument below empty parent", () => check(
    `bundles(where:{patches:{id:{_eq:99}}}){source{bundles(where:{patches:{id:{_in:[$x]}}}){id}}}`,
    {bundles:[]}, {variables:{x:null}}));
  await t.test("nested predicate and patch rows share a complete read", () => check(
    `bundles(${first}){source{bundles(where:{patches:{id:{_eq:2}}}){patches{id}}}}`,
    {bundles:[{source:{bundles:[{patches:[{id:2}]}]}}]}, {scoped:false}));
  // Keep these beyond the bounded-ID normalization window even after deduplication.
  const large = Array.from({length:96}, (_, i) => i+2);
  const oversized = `where:{patches:{id:{_in:[${large}]}}}`;
  const overBindings = `where:{patches:{_or:[{id:{_in:[${large.slice(0,48)}]}},{id:{_in:[${large.slice(48)}]}}]}}`;
  for (const [name, filter] of [["oversized membership", oversized], ["excess bindings", overBindings]])
    await t.test(`nested ${name} shares the source read`, () => check(
      `bundles(${first}){source{bundles(${filter}){id}}}`,
      {bundles:[{source:{bundles:[{id:2}]}}]}, {scoped:false}));
  await t.test("nested sibling aliases share one fallback across depths", () => check(
    `bundles(${first},limit:1){source{
      a:bundles_aggregate(${oversized}){nodes{id}}
      b:bundles(${first},limit:1){source{bundles(${overBindings}){id}}}
    }}`, {bundles:[{source:{a:{nodes:[{id:2}]}, b:[{source:{bundles:[{id:2}]}}]}}]}, {scoped:false}));
  await t.test("skipped oversized predicate keeps exact lookup scoped", () => check(
    `bundles(${first}){id source{bundles(${oversized}) @skip(if:true){id}}}`,
    {bundles:[{id:1, source:{}}]}));
  const deep = "{_not:".repeat(10) + `{id:{_nin:[${Array(81).fill(1)}]}}` + "}".repeat(10);
  await t.test("deep nested exclusion shares the source read", () => check(
    `bundles(${first}){source{bundles(where:{patches:${deep}}){id}}}`,
    {bundles:[{source:{bundles:[{id:2}]}}]}, {scoped:false}));
  await t.test("wide SQL without bindings shares the source read", () => check(
    `bundles(${first}){source{bundles(where:{patches:{_and:[${Array(514).fill("{}")}]}}){id}}}`,
    {bundles:[{source:{bundles:[{id:1},{id:2}]}}]}, {scoped:false}));
  const wide = id => `where:{patches:{id:{_in:[${id},${large.slice(1,48)}]}}}`;
  await t.test("nested predicates exceeding one batch share a complete read", () => check(
    `bundles(${wide(1)}){source{bundles(${wide(2)}){id}}}`,
    {bundles:[{source:{bundles:[{id:2}]}}]}, {scoped:false}));
  f.sqlite.exec(`WITH RECURSIVE ids(n) AS (VALUES(3) UNION ALL SELECT n+1 FROM ids WHERE n < 6000)
    INSERT INTO catalog_records SELECT 'patch',printf('p%d',n),1,NULL,
      json_object('id',n,'bundle_fk',1,'bundle_id','${f.old.bundle.id}','packages',json_array()),'test' FROM ids`);
  await t.test("large source keeps metadata sibling scoped", () => check(siblings, both));
  await t.test("large source keeps independent roots scoped", roots);
  const repeated = `b:bundles(where:{patches:{id:{_in:[${Array(81).fill(1)}]}}}){id}`;
  const exact = `a:bundles(${first}){id}`;
  for (const [name, fields] of [["exact first", `${exact} ${repeated}`], ["exact last", `${repeated} ${exact}`]])
    await t.test(`oversized equivalent alias keeps indexed lookup: ${name}`, async () => {
      await check(fields, {a:[{id:1}], b:[{id:1}]});
      assert.match(f.queryLog.at(-1), /IN \(SELECT value FROM json_each/);
    });
  const members = Array.from({length:95}, (_, i) => i+1);
  await t.test("a bounded union beyond one IN list stays scoped", () => check(
    `bundles(where:{patches:{_or:[{id:{_in:[${members.slice(0,80)}]}},{id:{_in:[${members.slice(80)}]}}]}}){id}`,
    {bundles:[{id:1},{id:2}]}));
  await t.test("large source keeps scoped predicates", () => check(
    `bundles(${first}){source{b:bundles(where:{patches:{id:{_gt:5999}}}){id}}}`,
    {bundles:[{source:{b:[{id:1}]}}]}));
  f.sqlite.exec(`DELETE FROM catalog_records WHERE kind='bundle' AND json_extract(data,'$.id') > 29500`);
  const hydrated = "bundle(limit:1,where:{id:{_eq:2},patches:{id:{_eq:2}}})";
  const ownerPage = async (fields, expected, lookup, partial = false) => {
    f.queryLog.length = 0;
    const selection = `source{${fields}}`;
    const root = partial ? `picked:patch(where:{id:{_eq:1}}){bundle{${selection}}}` : `${hydrated}{${selection}}`;
    const result = await runGraphQL(await new D1Catalog(f.env).initialize(), {query:`{
      ${root} patch(q:"ads",limit:0){id}
    }`});
    assert.equal(result.errors?.[0]?.message, undefined);
    const data = partial ? {picked:[{bundle:{source:expected}}]} : {bundle:[{source:expected}]};
    assert.deepEqual(JSON.parse(JSON.stringify(result.data)), {...data, patch:[]});
    assert.equal(f.queryLog.length, 300);
    assert.equal(f.queryLog.filter(sql => sql.includes("AS fk")).length, lookup);
  };
  await t.test("a hydrated patch owner leaves statement 300 for the scoped lookup", () => ownerPage(
    `bundles(${second}){patches{id}}`, {bundles:[{patches:[{id:2}]}]}, 1));
  const all = "all:patches{id}";
  const picked = "picked:patches(where:{id:{_eq:2}}){id}";
  const miss = "miss:patches(where:{id:{_eq:1}}){id}";
  const rows = [{id:2}];
  for (const [name, fields, expected] of [
    ["whole first", `bundles(${second}){${all} ${picked}}`, {bundles:[{all:rows, picked:rows}]}],
    ["filtered first", `bundles_aggregate(${second}){nodes{${picked} ${miss} all:patches_aggregate{nodes{id}}}}`,
      {bundles_aggregate:{nodes:[{picked:rows, miss:[], all:{nodes:rows}}]}}],
    ["whole in later window alias", `a:bundles(${second}){${miss}} b:bundles_aggregate(${second},limit:1){nodes{${all}}}`,
      {a:[{miss:[]}], b:{nodes:[{all:rows}]}}],
    ["whole in earlier window alias", `a:bundles(${second}){${all}} b:bundles(${second}){${miss}}`,
      {a:[{all:rows}], b:[{miss:[]}]}]
  ]) await t.test(`${name} shares the last child statement`, async () => {
    await check(fields, expected, {scoped:false});
    assert.match(f.queryLog.at(-2), /AS fk/);
    assert.match(f.queryLog.at(-1), /loader_excluded/);
  });
  for (const [name, filter] of [
    ["explicit limit", `${second},limit:1`],
    ["exact ID", second],
    ["singleton", "where:{patches:{id:{_in:[2]}}}"],
    ["repeated ID", "where:{patches:{id:{_in:[2,2]}}}"],
    ["wrapped", "where:{_or:[{patches:{_and:[{id:{_gt:1}},{id:{_eq:2}}]}}]}"],
    ["bounded disjunction", "where:{patches:{_or:[{id:{_eq:2}},{id:{_in:[2]}}]}}"],
    ["offset", "where:{patches:{id:{_in:[1,2]}}},offset:1"]
  ]) await t.test(`${name} leaves room for the selected bundle's patches`, async () => {
    await check(`bundles(${filter}){patches{id}}`, {bundles:[{patches:[{id:2}]}]}, {scoped:false});
    assert.match(f.queryLog.at(-2), /AS fk/);
  });
  await t.test("offset consumes the exact aggregate window", () => check(
    `bundles_aggregate(${second},offset:1){nodes{patches{id}}}`,
    {bundles_aggregate:{nodes:[]}}, {statements:299}));
  for (const [name, filter] of [["same", second], ["wrapped", "where:{_and:[{patches:{id:{_eq:2}}}]}"]])
    await t.test(`${name} bundle windows reserve one child read across metadata aliases`, () => check(
      `a:bundles(${second},limit:1){patches{id}}
       meta:source_metadatum{source{b:bundles_aggregate(${filter},limit:1){nodes{patches{id}}}}}`,
      {a:[{patches:[{id:2}]}], meta:{source:{b:{nodes:[{patches:[{id:2}]}]}}}}, {scoped:false}));
  const pair = (left, right) => `a:bundles(${left}){patches{id}} b:bundles(${right}){patches{id}}`;
  const selected = id => [{patches:[{id}]}];
  const page = "where:{patches:{id:{_in:[1,2]}}},limit:1";
  for (const [name, left, right, id] of [
    ["singleton membership", second, "where:{patches:{id:{_in:[2]}}}", 2],
    ["bounded intersection", second, "where:{patches:{_and:[{id:{_in:[1,2]}},{id:{_gt:1}}]}}", 2],
    ["reordered union", `${page},offset:1`, "where:{patches:{_or:[{id:{_in:[2,2]}},{id:{_eq:1}}]}},offset:1", 2]
  ]) await t.test(`${name} aliases share one scoped child read`, async () => {
    await check(pair(left, right), {a:selected(id), b:selected(id)}, {scoped:false});
    assert.match(f.queryLog.at(-2), /AS fk/);
  });
  await t.test("two fallback aliases reserve one read without loading an unreachable source", () => check(
    `bundles(where:{patches:{id:{_eq:9999}}}){source{
      a:bundles(${oversized}){id} b:bundles(${overBindings}){id}
    }}`, {bundles:[]}, {statements:299}));
  // Two distinct child reads cannot fit after a scoped lookup. Make the
  // complete source fallback affordable and verify both aliases independently.
  f.sqlite.exec(`DELETE FROM catalog_records WHERE kind='patch' AND json_extract(data,'$.id') > 2`);
  for (const [name, fields, expected] of [
    ["skipped whole", `all:patches @skip(if:true){id} ${picked} ${miss}`, {picked:rows, miss:[]}],
    ["implicit sibling hydration", "patches(where:{id:{_eq:2},bundle:{patches:{id:{_eq:2}}}}){id}", {patches:rows}],
    ["later bundle traversal", "patches(where:{id:{_eq:2}}){bundle{patches{id}}}", {patches:[{bundle:{patches:rows}}]}],
    ["source hydration", `${all} p:patches(where:{id:{_eq:2},bundle:{source:{bundles:{patches:{id:{_eq:1}}}}}}){id}`,
      {all:rows, p:rows}]
  ]) await t.test(`${name} still reserves two reads`, () => check(
    `bundles(${second}){${fields}}`, {bundles:[expected]}, {statements:299, scoped:false}));
  for (const [name, left, right] of [
    ["different IDs", first, second],
    ["same candidate bound with exclusion", page, "where:{patches:{id:{_in:[1,2],_neq:1}}},limit:1"],
    ["different offset", page, `${page},offset:1`],
    ["different order", page, `${page},order_by:{id:desc}`]
  ]) await t.test(`${name} keeps distinct child reservations`, () => check(
    pair(left, right), {a:selected(1), b:selected(2)}, {statements:299, scoped:false}));
  const mixed = "where:{patches:{id:{_in:[1,2]}}}";
  await t.test("an offset can skip the covered owner instead of the uncovered one", () => ownerPage(
    `bundles(${mixed},order_by:{id:desc},offset:1){patches{id}}`, {bundles:selected(1)}, 0));
  await t.test("a covered owner still needs source peers for a child predicate", () => ownerPage(
    `bundles(${second}){patches(where:{bundle:{source:{bundles:{patches:{id:{_eq:1}}}}}}){id}}`,
    {bundles:selected(2)}, 0));
  f.add("patch", "peer", {id:3, catalog_id:"peer", bundle_fk:1, bundle_id:f.old.bundle.id, packages:[]});
  await t.test("a filtered parent patch does not cover the owner's other patches", () => ownerPage(
    `bundles(${first}){patches(order_by:{id:asc}){id}}`, {bundles:[{patches:[{id:1},{id:3}]}]}, 0,
    true));
  f.sqlite.exec(`DELETE FROM catalog_records WHERE kind='bundle' AND json_extract(data,'$.id') > 29400`);
  await t.test("mixed aliases reserve only the uncovered owner after a scoped lookup", () => ownerPage(
    `a:bundles(${mixed},order_by:{id:asc}){patches(order_by:{id:asc}){id}}
     b:bundles_aggregate(${second}){nodes{patches{id}}}`,
    {a:[{patches:[{id:1},{id:3}]}, ...selected(2)], b:{nodes:selected(2)}}, 1));
});

test("bundle aggregate child reads follow the node page, not the statistics window", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  for (let id = 3; id <= 400; id++) {
    const bundle = String(id).padStart(24,"0");
    f.add("bundle", bundle, {id, catalog_id:bundle, source_fk:1, source_id:"s1"});
    f.add("patch", `p${id}`, {id, catalog_id:`p${id}`, bundle_fk:id, bundle_id:bundle, packages:[]});
  }
  // Hydrating the whole source would exceed the candidate budget.
  f.sqlite.exec(`WITH RECURSIVE ids(n) AS (VALUES(401) UNION ALL SELECT n+1 FROM ids WHERE n < 5500)
    INSERT INTO catalog_records SELECT 'patch',printf('p%d',n),1,NULL,
      json_object('id',n,'bundle_fk',400,'bundle_id',printf('%024d',400),'packages',json_array()),'test' FROM ids`);
  for (const [name, args, offset, count] of [
    ["explicit limit", ",limit:25", 0, 25],
    ["default limit", "", 0, 400],
    ["default limit with offset", ",offset:5", 5, 395]
  ]) await t.test(name, async () => {
    f.queryLog.length = 0;
    const result = await runGraphQL(await new D1Catalog(f.env).initialize(), {query:`{
      source(limit:1){b:bundles_aggregate(where:{patches:{id:{_gt:0}}}${args}){
        aggregate{count} page:nodes{patches{id}}
      }} patch(q:"ads",limit:0){id}
    }`});
    assert.equal(result.errors?.[0]?.message, undefined);
    const page = Array.from({length:25}, (_, i) => ({patches:[{id:offset+i+1}]}));
    assert.deepEqual(JSON.parse(JSON.stringify(result.data)), {source:[{b:{aggregate:{count}, page}}], patch:[]});
    assert.equal(f.queryLog.filter(sql => sql.includes("AS fk")).length, 1);
  });
});

test("source predicates share statement 300 with nested patch children", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  f.add("source", "s2", {id:2, catalog_id:"s2", enabled:true});
  f.sqlite.exec(`WITH RECURSIVE ids(n) AS (VALUES(4) UNION ALL SELECT n+1 FROM ids WHERE n < 29600)
    INSERT INTO catalog_records SELECT 'bundle',printf('%024d',n),1,NULL,
      json_object('id',n,'catalog_id',printf('%024d',n),'source_fk',1,'source_id','s1'),'test' FROM ids`);
  const bundle = String(3).padStart(24,"0");
  f.add("bundle", bundle, {id:3, catalog_id:bundle, source_fk:2, source_id:"s2"});
  f.add("patch", "other", {id:3, catalog_id:"other", bundle_fk:3, bundle_id:bundle, packages:[]});
  const exact = "where:{patches:{id:{_eq:3}}}";
  for (const [name, fields, expected] of [
    ["list", `bundles(${exact}){id patches{id}}`, {bundles:[{id:3, patches:[{id:3}]}]}],
    ["filtered child aliases", `a:bundles(${exact}){... on bundle {
      yes:patches(where:{id:{_eq:3}}){id} no:patches(where:{id:{_eq:2}}){id}}}`,
      {a:[{yes:[{id:3}], no:[]}]}],
    ["aggregate aliases", `a:bundles(${exact}){id}
      b:bundles_aggregate(where:{patches:{id:{_gt:2}}}){nodes{c:patches_aggregate{aggregate{count}}}}`,
      {a:[{id:3}], b:{nodes:[{c:{aggregate:{count:1}}}]}}],
    ["skipped child", `bundles(${exact}){id patches @skip(if:true){id}}`, {bundles:[{id:3}]}]
  ]) await t.test(name, async () => {
    f.queryLog.length = 0;
    const catalog = await new D1Catalog(f.env).initialize();
    const result = await runGraphQL(catalog, {query:`{
      source(limit:1,where:{id:{_eq:2}}){${fields}} patch(q:"ads",limit:0){id}
    }`});
    assert.equal(result.errors?.[0]?.message, undefined);
    assert.deepEqual(JSON.parse(JSON.stringify(result.data)), {source:[expected], patch:[]});
    assert.equal(f.queryLog.length, 300);
    if (name === "skipped child") assert.match(f.queryLog.at(-1), /AS fk/);
  });

  f.sqlite.exec(`DELETE FROM catalog_records WHERE kind='bundle' AND json_extract(data,'$.id') > 29500`);
  const checkPath = async (fields, expected, statements, fragment = "") => {
    f.queryLog.length = 0;
    const operation = fields.includes("$x") ? "query($x:Int=1)" : "";
    const result = await runGraphQL(await new D1Catalog(f.env).initialize(), {variables:{x:null}, query:`${operation}{
      patch(q:"ads",limit:0){id}
      source(limit:1,where:{id:{_eq:2}}){${fields}}
    } ${fragment}`});
    assert.equal(result.errors?.[0]?.message, undefined);
    assert.deepEqual(JSON.parse(JSON.stringify(result.data)), {patch:[], source:[expected]});
    assert.equal(f.queryLog.length, statements);
    assert.equal(f.queryLog.some(sql => sql.includes("AS fk")), statements === 300);
  };
  const outer = `bundles(limit:1,${exact})`;
  const inner = "patches(where:{id:{_eq:3}})";
  await t.test("patch returns to its bundle", () => checkPath(
    `${outer}{patches(limit:1){bundle{${inner}{id}}}}`,
    {bundles:[{patches:[{bundle:{patches:[{id:3}]}}]}]}, 299));
  await t.test("aggregate nodes preserve scope through a fragment", () => checkPath(
    `bundles_aggregate(limit:1,${exact}){nodes{patches_aggregate(limit:1){nodes{...Owner}}}}`,
    {bundles_aggregate:{nodes:[{patches_aggregate:{nodes:[{owner:{patches:[{id:3}]}}]}}]}}, 299,
    `fragment Owner on patch {owner:bundle{... on bundle {${inner}{id}}}}`));
  await t.test("patch returns to its source and selects bundles again", () => checkPath(
    `${outer}{patches(limit:1){bundle{source{${outer}{${inner}{id}}}}}}`,
    {bundles:[{patches:[{bundle:{source:{bundles:[{patches:[{id:3}]}]}}}]}]}, 299));
  await t.test("patch package links retain their owning patch scope", () => checkPath(
    `${outer}{patches(limit:1){patch_packages(limit:1){patch{bundle{${inner}{id}}}}}}`,
    {bundles:[{patches:[{patch_packages:[]}]}]}, 299));
  await t.test("unreachable bundle arguments stay unevaluated", () => checkPath(
    `${outer}{patches(limit:1,where:{id:{_eq:9}}){bundle{patches(where:{id:{_in:[$x]}}){id}}}}`,
    {bundles:[{patches:[]}]}, 300));
  await t.test("skipped descendants keep the scoped lookup", () => checkPath(
    `${outer}{patches(limit:1){bundle{id ${inner} @skip(if:true){id} ...Hidden @include(if:false)}}}`,
    {bundles:[{patches:[{bundle:{id:3}}]}]}, 300,
    `fragment Hidden on bundle {other:patches(where:{id:{_eq:2}}){id}}`));
  const order = "order_by:{bundle:{patches_aggregate:{count:desc}}}";
  const nested = "where:{id:{_eq:3},bundle:{patches:{id:{_eq:3}}}}";
  for (const [name, child, statements] of [
    ["sibling predicate", nested, 299],
    ["sibling count", "where:{id:{_eq:3},bundle:{patches_aggregate:{count:{predicate:{_eq:1}}}}}", 299],
    ["sibling order", `where:{id:{_eq:3}},${order}`, 299],
    ["unfiltered sibling order shares its read", order, 300],
    ["filtered child alone", "where:{id:{_eq:3}}", 300]
  ]) await t.test(name, () => checkPath(`bundles(${exact}){patches(${child}){id}}`,
    {bundles:[{patches:[{id:3}]}]}, statements));
});

test("nested package links share complete patch reads before spending the SQL budget", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  f.add("source", "s2", {id:2, catalog_id:"s2", enabled:true});
  f.sqlite.exec(`WITH RECURSIVE ids(n) AS (VALUES(4) UNION ALL SELECT n+1 FROM ids WHERE n < 29500)
    INSERT INTO catalog_records SELECT 'bundle',printf('%024d',n),1,NULL,
      json_object('id',n,'catalog_id',printf('%024d',n),'source_fk',1,'source_id','s1'),'test' FROM ids`);
  const bundle = String(3).padStart(24,"0");
  f.add("bundle", bundle, {id:3, catalog_id:bundle, source_fk:2, source_id:"s2"});
  f.add("patch", "other", {id:3, catalog_id:"other", bundle_fk:3, bundle_id:bundle,
    packages:[{name:"com.video", versions:["1.0"]}]});
  f.add("patch_package", "other:1", {patch_fk:3, patch_id:"other", package_fk:1});
  const check = async (fields, expected, batches, scoped = false) => {
    f.queryLog.length = 0;
    const result = await runGraphQL(await new D1Catalog(f.env).initialize(), {query:`{
      patch(q:"ads",limit:0){id}
      source(limit:1,where:{id:{_eq:2}}){${fields}}
    }`});
    assert.equal(result.errors?.[0]?.message, undefined);
    assert.deepEqual(JSON.parse(JSON.stringify(result.data)), {patch:[], source:[expected]});
    assert.equal(f.queryLog.length, 300);
    assert.equal(f.queryLog.some(sql => sql.includes("AS fk")), scoped);
    assert.equal(f.queryLog.filter(sql => sql.includes("patch_package")).length, batches);
  };
  const parent = "bundles(limit:1,where:{patches:{id:{_eq:3}}})";
  const child = "patches(limit:1){patch_packages{patch_fk}}";
  const linked = {patches:[{patch_packages:[{patch_fk:3}]}]};
  await t.test("one visible package", () => check(`${parent}{${child}}`, {bundles:[linked]}, 1));
  await t.test("sibling predicate and aggregate nodes", () => check(
    `a:${parent}{id} b:bundles_aggregate(where:{patches:{id:{_gt:2}}}){nodes{${child}}}`,
    {a:[{id:3}], b:{nodes:[linked]}}, 1));
  await t.test("skipped links keep scoped lookup", () => check(
    `${parent}{patches{id patch_packages @skip(if:true){patch_fk}}}`, {bundles:[{patches:[{id:3}]}]}, 0, true));

  f.sqlite.exec(`DELETE FROM catalog_records WHERE kind='bundle' AND json_extract(data,'$.id') > 29400`);
  const versions = Array.from({length:41}, (_, i) => `${i+1}.0`);
  for (let id=2; id<=versions.length; id++) {
    if (id > 2) f.add("package", String(id), {id, name:"com.video", version:versions[id-1]});
    f.add("patch_package", `other:${id}`, {patch_fk:3, patch_id:"other", package_fk:id});
  }
  f.sqlite.prepare(`UPDATE catalog_records SET data=json_set(data,'$.packages[0].versions',json(?))
    WHERE kind='patch' AND record_key='other'`).run(JSON.stringify(versions));
  const last = "patch_packages(order_by:{package_fk:desc},limit:1){package_fk}";
  const lastLink = {patch_packages:[{package_fk:41}]};
  await t.test("two package batches", () => check(
    `${parent}{patches{${last}}}`, {bundles:[{patches:[lastLink]}]}, 2));
  await t.test("filtered child needs its complete siblings", () => check(
    `${parent}{patches(where:{id:{_eq:3},bundle:{patches:{id:{_eq:3}}}}){${last}}}`,
    {bundles:[{patches:[lastLink]}]}, 2));

  f.sqlite.exec(`DELETE FROM catalog_records WHERE kind='bundle' AND json_extract(data,'$.id') > 29300;
    WITH RECURSIVE ids(n) AS (VALUES(4) UNION ALL SELECT n+1 FROM ids WHERE n < 6000)
    INSERT INTO catalog_records SELECT 'patch',printf('p%d',n),1,NULL,
      json_object('id',n,'bundle_fk',3,'bundle_id','${bundle}','packages',json_array()),'test' FROM ids`);
  await t.test("filtered child alone stays scoped on a large bundle", () => check(
    `${parent}{patches(where:{id:{_eq:3}}){${last}}}`, {bundles:[{patches:[lastLink]}]}, 2, true));
});

test("exact patch parents leave room for package links on a multi-bundle source", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  f.sqlite.exec(`WITH RECURSIVE ids(n) AS (VALUES(3) UNION ALL SELECT n+1 FROM ids WHERE n < 29500)
    INSERT INTO catalog_records SELECT 'bundle',printf('%024d',n),1,NULL,
      json_object('id',n,'catalog_id',printf('%024d',n),'source_fk',1,'source_id','s1'),'test' FROM ids`);
  const checkFields = async (fields, expected, statements, batches) => {
    f.queryLog.length = 0;
    const result = await runGraphQL(await new D1Catalog(f.env).initialize(), {query:`{
      source(limit:1){${fields}}
      patch(q:"ads",limit:0){id}
    }`});
    assert.equal(result.errors?.[0]?.message, undefined);
    assert.deepEqual(JSON.parse(JSON.stringify(result.data)), {source:[expected], patch:[]});
    assert.equal(f.queryLog.length, statements);
    assert.equal(f.queryLog.filter(sql => sql.includes("patch_package")).length, batches);
  };
  const parent = (id, children) => `bundles(limit:1,where:{patches:{id:{_eq:${id}}}}){${children}}`;
  const check = (id, children, expected, statements, batches) =>
    checkFields(parent(id, children), {bundles:expected}, statements, batches);
  const links = "patches(limit:1){patch_packages{patch_fk}}";
  const linked = [{patches:[{patch_packages:[{patch_fk:1},{patch_fk:1}]}]}];
  await t.test("populated links on statement 300", () => check(1, links, linked, 300, 1));
  const other = "other:bundles(limit:1,where:{patches:{id:{_in:[1]}}}){id}";
  for (const [name, fields] of [
    ["linked first", `${parent(1, links)} ${other}`],
    ["linked last", `${other} ${parent(1, links)}`],
    ["filtered intersection", `${parent(1, links)}
      other:bundles(where:{patches:{_and:[{id:{_in:[2,1,1]}},{_not:{id:{_eq:2}}}]}}){id}`]
  ]) await t.test(name, () => checkFields(fields, {bundles:linked, other:[{id:1}]}, 300, 1));
  await t.test("nested equivalent parent reuses the match", () => check(1, `${links} source{${other}}`,
    [{...linked[0], source:{other:[{id:1}]}}], 300, 1));
  await t.test("reordered union shares the linked page with aggregate nodes", () => checkFields(`
    bundles(limit:1,where:{patches:{id:{_in:[1,2]}}}){${links}}
    other:bundles_aggregate(limit:1,where:{patches:{_or:[{id:{_eq:2}},{id:{_in:[1,1]}}]}}){
      nodes{${links}} aggregate{count}
    }
    next:bundles(limit:1,offset:1,where:{patches:{id:{_in:[2,1]}}}){id}`,
    {bundles:linked, other:{nodes:linked, aggregate:{count:1}}, next:[{id:2}]}, 300, 1));
  await t.test("different intersections keep distinct matches", () => checkFields(`
    other:bundles(where:{patches:{id:{_in:[1,2],_gt:1}}}){id}
    bundles(where:{patches:{id:{_in:[1,2],_lt:2}}}){id}`, {other:[{id:2}], bundles:[{id:1}]}, 299, 0));
  f.add("patch", "peer", {id:3, catalog_id:"peer", bundle_fk:1, bundle_id:f.old.bundle.id, packages:[]});
  f.add("patch", "hidden", {id:4, catalog_id:"hidden", bundle_fk:1, bundle_id:f.old.bundle.id, hidden:true});
  f.sqlite.exec(`WITH RECURSIVE ids(n) AS (VALUES(5) UNION ALL SELECT n+1 FROM ids WHERE n < 6000)
    INSERT INTO catalog_records SELECT 'patch',printf('p%d',n),1,NULL,
      json_object('id',n,'bundle_fk',2,'bundle_id','${f.old.dev.id}','packages',json_array()),'test' FROM ids`);
  const active = `a:${parent(1, links)}`;
  const nested = `source{${parent(2, links)}}`;
  for (const [name, outer] of [
    ["no match", parent(99999, nested)],
    ["offset past one matching bundle", `bundles(limit:1,offset:1,where:{patches:{id:{_in:[1,3]}}}){${nested}}`],
    ["zero limit", `bundles(limit:0,where:{patches:{id:{_eq:1}}}){${nested}}`]
  ]) {
    for (const [order, fields] of [["first", `${active} b:${outer}`], ["last", `b:${outer} ${active}`]])
      await t.test(`active linked page ${order} with unreachable large child: ${name}`, () =>
        checkFields(fields, {a:linked, b:[]}, 300, 1));
  }
  await t.test("reachable nested page supplies links on statement 300", () =>
    check(2, `source{${parent(1, links)}}`, [{source:{bundles:linked}}], 300, 1));
  await t.test("reachable large nested page falls back to a filtered child", () =>
    check(1, `source{${parent(2, "patches(where:{id:{_eq:5}}){patch_packages{patch_fk}}")}}`,
      [{source:{bundles:[{patches:[{patch_packages:[]}]}]}}], 300, 0));
  await t.test("a sibling supplies the links without loading a large unrelated bundle", () =>
    check(3, links, linked, 300, 1));
  await t.test("hidden parent does not resolve its child", () => check(4, links, [], 299, 0));
  await t.test("filtered empty links stay scoped inside a large bundle", () =>
    check(2, "patches(where:{id:{_eq:5}}){patch_packages{patch_fk}}", [{patches:[{patch_packages:[]}]}], 300, 0));
  f.sqlite.exec(`UPDATE catalog_records SET data=json_set(data,'$.packages',json('[]'))
    WHERE kind='patch' AND json_extract(data,'$.id')=1`);
  await t.test("empty links need no package lookup", () => check(1, links, [{patches:[{patch_packages:[]}]}], 299, 0));
});

test("multi-bundle patch predicates share the selected page before package batches", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  f.sqlite.exec(`WITH RECURSIVE ids(n) AS (VALUES(3) UNION ALL SELECT n+1 FROM ids WHERE n < 29500)
    INSERT INTO catalog_records SELECT 'bundle',printf('%024d',n),1,NULL,
      json_object('id',n,'catalog_id',printf('%024d',n),'source_fk',1,'source_id','s1'),'test' FROM ids`);
  const checkFields = async (predicate, page, fields, expected, batches, statements) => {
    f.queryLog.length = 0;
    const result = await runGraphQL(await new D1Catalog(f.env).initialize(), {query:`{
      source(limit:1){bundles(limit:1,${page} where:{patches:{id:{${predicate}}}}){${fields}}}
      patch(q:"ads",limit:0){id}
    }`});
    assert.equal(result.errors?.[0]?.message, undefined);
    assert.deepEqual(JSON.parse(JSON.stringify(result.data)), {source:[{bundles:expected}], patch:[]});
    assert.equal(f.queryLog.length, statements);
    assert.equal(f.queryLog.filter(sql => sql.includes("patch_package")).length, batches);
  };
  const check = (predicate, page, expected, batches, statements = 300, child = "", sibling = "") =>
    checkFields(predicate, page,
      `id patches(limit:1 ${child}){patch_packages(order_by:{package_fk:desc},limit:1){package_fk}} ${sibling}`,
      expected, batches, statements);
  const linked = id => [{id:1, patches:[{patch_packages:[{package_fk:id}]}]}];
  await t.test("range with populated links", () => check("_gt:0", "", linked(2), 1));
  const aliases = async (kind, whole, filtered, expected) => {
    for (const [name, fields] of [["whole first", `${whole} ${filtered}`], ["filtered first", `${filtered} ${whole}`]])
      await t.test(`prefetched ${kind} aliases on statement 300: ${name}`, () =>
        checkFields("_gt:0", "", fields, [expected], 1, 300));
  };
  const all = "all:patches{patch_packages{patch_fk}}";
  const picked = "picked:patches(where:{id:{_eq:1}}){id}";
  const first = {patch_packages:[{patch_fk:1},{patch_fk:1}]};
  await aliases("list", all, picked, {all:[first], picked:[{id:1}]});
  f.add("patch", "peer", {id:6001, catalog_id:"peer", bundle_fk:1, bundle_id:f.old.bundle.id, packages:[]});
  const totals = "all:patches_aggregate(order_by:{id:asc}){nodes{patch_packages{patch_fk}} aggregate{count}}";
  const subset = `picked:patches_aggregate(where:{id:{_eq:6001}}){nodes{id} aggregate{count}}
    empty:patches(where:{id:{_eq:2}}){id}`;
  await aliases("aggregate", totals, subset, {
    all:{nodes:[first,{patch_packages:[]}], aggregate:{count:2}},
    picked:{nodes:[{id:6001}], aggregate:{count:1}}, empty:[]
  });
  f.sqlite.exec(`DELETE FROM catalog_records WHERE kind='patch' AND record_key='peer'`);
  for (const [name, scope, match] of [
    ["source ID", "source_fk:{_eq:1}", true],
    ["different source ID", "source_fk:{_eq:2}", false],
    ["source URL", 'source:{url:{_eq:"https://github.com/owner/repo"}}', true],
    ["different source URL", 'source_fk:{_eq:1},source:{url:{_eq:"https://github.com/other/repo"}}', false]
  ]) await t.test(`linked child checks inventory: ${name}`, () =>
    check("_gt:0", "", match ? linked(2) : [{id:1, patches:[]}], match ? 1 : 0, match ? 300 : 299,
      `where:{bundle:{${scope}}}`));
  f.add("patch", "excluded", {id:3, catalog_id:"excluded", bundle_fk:1, bundle_id:f.old.bundle.id, loader_excluded:true});
  f.sqlite.exec(`WITH RECURSIVE ids(n) AS (VALUES(4) UNION ALL SELECT n+1 FROM ids WHERE n < 6000)
    INSERT INTO catalog_records SELECT 'patch',printf('p%d',n),1,NULL,
      json_object('id',n,'bundle_fk',2,'bundle_id','${f.old.dev.id}','packages',json_array()),'test' FROM ids`);
  await t.test("descending offset skips a large matching bundle", () =>
    check("_gt:0", "order_by:{id:desc},offset:1,", linked(2), 1));
  await t.test("filtered linked child only reads the selected parent page", () =>
    check("_gt:0", "", linked(2), 1, 300, "where:{id:{_eq:1}}"));
  await t.test("filtered page ignores skipped siblings and a large earlier match", () =>
    check("_gt:0", "order_by:{id:desc},offset:1,", linked(2), 1, 300, "where:{id:{_in:[1,2]}}",
      "unused:patches @skip(if:true){patch_packages{patch_fk}}"));
  await t.test("oversized selected bundle falls back to its scoped child read", () =>
    check("_gt:0", "offset:1,", [{id:2, patches:[{patch_packages:[]}]}], 0, 300, "where:{id:{_eq:5}}"));
  await t.test("excluded matches cannot select siblings", () => check("_gt:2,_lt:4", "", [], 0, 299));
  await t.test("offset past the matches", () => check("_gt:0", "offset:2,", [], 0, 299));
  f.sqlite.exec(`DELETE FROM catalog_records WHERE kind='bundle' AND json_extract(data,'$.id') > 29400`);
  const versions = Array.from({length:41}, (_, i) => `${i+1}.0`);
  const patch = f.sqlite.prepare(`SELECT record_key FROM catalog_records WHERE kind='patch' AND json_extract(data,'$.id')=1`).get();
  for (let id=3; id<=versions.length; id++) {
    f.add("package", String(id), {id, name:"com.video", version:versions[id-1]});
    f.add("patch_package", `${patch.record_key}:${id}`, {patch_fk:1, patch_id:patch.record_key, package_fk:id});
  }
  f.sqlite.prepare(`UPDATE catalog_records SET data=json_set(data,'$.packages[0].versions',json(?))
    WHERE kind='patch' AND record_key=?`).run(JSON.stringify(versions), patch.record_key);
  await t.test("exact parent with two package batches", () => check("_eq:1", "", linked(41), 2));
  await t.test("range parent with two package batches", () => check("_gt:0", "", linked(41), 2));
});

test("concurrent bundle children batch overlapping package versions before the statement cap", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  f.add("source", "s2", {id:2, catalog_id:"s2", enabled:true});
  f.sqlite.exec(`WITH RECURSIVE ids(n) AS (VALUES(3) UNION ALL SELECT n+1 FROM ids WHERE n < 29000)
    INSERT INTO catalog_records SELECT 'bundle',printf('%024d',n),1,NULL,
      json_object('id',n,'catalog_id',printf('%024d',n),'source_fk',2,'source_id','s2'),'test' FROM ids;
    DELETE FROM catalog_records WHERE kind='patch_package'`);
  const versions = Array.from({length:122}, (_, i) => `${i+1}.0`);
  for (let id=3; id<=versions.length; id++) f.add("package", String(id), {id, name:"com.video", version:versions[id-1]});
  for (const {record_key:key, id} of f.sqlite.prepare(
    `SELECT record_key,json_extract(data,'$.id') AS id FROM catalog_records WHERE kind='patch'`).all()) {
    f.sqlite.prepare(`UPDATE catalog_records SET data=json_set(data,'$.packages[0].versions',json(?))
      WHERE kind='patch' AND record_key=?`).run(JSON.stringify(versions.slice(id-1,id+120)), key);
    for (let fk=id; fk<=id+120; fk++) f.add("patch_package", `${key}:${fk}`, {patch_fk:id, patch_id:key, package_fk:fk});
  }
  const run = async (limit, fields, failBatch = 0) => {
    f.queryLog.length = 0;
    const catalog = await new D1Catalog(f.env).initialize();
    const scan = catalog.scan.bind(catalog);
    const batches = [];
    catalog.scan = (kind, where, ...rest) => {
      if (kind === "package") {
        batches.push(where._or.map(pair => pair.version._eq));
        if (batches.length === failBatch) return Promise.reject(new Error("package scan failed"));
      }
      return scan(kind, where, ...rest);
    };
    const result = await runGraphQL(catalog, {query:`{
      source(limit:1,where:{id:{_eq:1}}){bundles(limit:${limit},where:{patches:{id:{_gt:0}}}){
        patches(limit:1){${fields}}
      }} patch(q:"ads",limit:0){id}
    }`});
    return {result, batches};
  };
  const links = "patch_packages(limit:1){package_fk}";
  await t.test("shifted ranges share four visible package reads", async () => {
    const {result, batches} = await run(2, links);
    assert.equal(result.errors?.[0]?.message, undefined);
    assert.deepEqual(JSON.parse(JSON.stringify(result.data)), {patch:[], source:[{bundles:[1,2].map(package_fk =>
      ({patches:[{patch_packages:[{package_fk}]}]}))}]});
    assert.equal(f.queryLog.length, 298);
    assert.equal(f.queryLog.filter(sql => sql.includes("patch_package")).length, 4);
    assert.deepEqual(batches.flat().sort(), [...versions].sort());
  });
  await t.test("a shared read failure stops subsequent batches", async () => {
    const {result, batches} = await run(2, links, 2);
    assert.equal(result.errors?.[0]?.message, "package scan failed");
    assert.equal(batches.length, 2);
  });
  await t.test("a skipped relationship needs no package scan", async () => {
    const {result, batches} = await run(2, "id patch_packages @skip(if:true){package_fk}");
    assert.equal(result.errors, undefined);
    assert.deepEqual(result.data.source[0].bundles.map(b => b.patches[0].id), [1,2]);
    assert.deepEqual(batches, []);
  });
  f.sqlite.exec(`DELETE FROM catalog_records WHERE kind='patch_package' AND json_extract(data,'$.package_fk')=122`);
  await t.test("an unselected parent cannot trigger a missing link", async () => {
    const {result, batches} = await run(1, links);
    assert.equal(result.errors, undefined);
    assert.deepEqual(batches.flat(), versions.slice(0,121));
  });
  await t.test("a package with no visible link fails the selected parent", async () => {
    const {result} = await run(2, links);
    assert.equal(result.errors?.[0]?.message, "Package relationship index unavailable");
  });
});

test("multi-batch source predicates leave room for active patch children", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  f.add("source", "s2", {id:2, catalog_id:"s2", enabled:true});
  f.add("source", "s3", {id:3, catalog_id:"s3", enabled:true});
  f.sqlite.exec(`WITH RECURSIVE ids(n) AS (VALUES(5) UNION ALL SELECT n+1 FROM ids WHERE n < 29500)
    INSERT INTO catalog_records SELECT 'bundle',printf('%024d',n),1,NULL,
      json_object('id',n,'catalog_id',printf('%024d',n),'source_fk',2,'source_id','s2'),'test' FROM ids`);
  for (const id of [3,4]) {
    const bundle = String(id).padStart(24,"0");
    f.add("bundle", bundle, {id, catalog_id:bundle, source_fk:3, source_id:"s3"});
    f.add("patch", `p${id}`, {id, catalog_id:`p${id}`, bundle_fk:id, bundle_id:bundle, packages:[]});
  }
  const ids = Array.from({length:48}, (_, i) => 2*i+1);
  const first = `where:{patches:{id:{_in:[${ids}]}}}`;
  const second = `where:{patches:{id:{_in:[${ids.map(id => id+1)}]}}}`;
  const ranges = `where:{patches:{_or:[${ids.map(id => `{id:{_gt:${id}}}`)}]}}`;
  const check = async (sources, fields, expected, statements, batches) => {
    f.queryLog.length = 0;
    const result = await runGraphQL(await new D1Catalog(f.env).initialize(), {query:`{
      patch(q:"ads",limit:0){id}
      source(limit:${sources.length},where:{id:{_in:[${sources}]}}){${fields}}
    }`});
    assert.equal(result.errors?.[0]?.message, undefined);
    assert.deepEqual(JSON.parse(JSON.stringify(result.data)), {patch:[], source:expected});
    assert.equal(f.queryLog.length, statements);
    assert.equal(f.queryLog.filter(sql => sql.includes("AS flags")).length, batches);
  };
  const children = `a:bundles(${first}){patches{id}} b:bundles(${second}){id}`;
  const expected = id => ({a:[{patches:[{id}]}], b:[{id:id+1}]});
  await t.test("one active child", () => check([1], children, [expected(1)], 299, 0));
  for (const predicate of ["id:{_in:[1,2]}", "_or:[{id:{_eq:1}},{id:{_gt:1}}]", "_not:{id:{_eq:3}}"])
    await t.test(`both child reads remain reserved for ${predicate}`, () => check([1],
      `a:bundles(where:{patches:{${predicate}}}){patches{id}}`,
      [{a:[{patches:[{id:1}]},{patches:[{id:2}]}]}], 299, 0));
  await t.test("two sources", () => check([1,3], children, [expected(1),expected(3)], 300, 0));
  await t.test("skipped children keep both predicate batches", () => check([1],
    `a:bundles(${first}){id patches @skip(if:true){id}} b:bundles(${second}){id patches @include(if:false){id}}`,
    [{a:[{id:1}], b:[{id:2}]}], 300, 2));
  const other = JSON.parse(f.old.bodies["bundles.json"]).find(bundle => bundle.legacy_id === 2);
  const largeSibling = `WITH RECURSIVE ids(n) AS (VALUES(100) UNION ALL SELECT n+1 FROM ids WHERE n < 6100)
    INSERT INTO catalog_records SELECT 'patch',printf('p%d',n),1,NULL,
      json_object('id',n,'bundle_fk',2,'bundle_id','${other.id}','packages',json_array()),'test' FROM ids`;
  const filtered = (id = 1) => `a:bundles(${first},limit:1){patches(limit:1,where:{id:{_eq:${id}}}){patch_packages{patch_fk}}}`;
  const metadata = `b:bundles(${second}){id}`;
  const selected = {a:[{patches:[{patch_packages:[{patch_fk:1},{patch_fk:1}]}]}]};
  await t.test("two statements still serve a small linked source", () =>
    check([1], `${filtered()} ${metadata}`, [{...selected, b:[{id:2}]}], 300, 0));
  f.sqlite.exec("SAVEPOINT tight");
  f.sqlite.exec(largeSibling);
  for (const [name, fields, b] of [
    ["filtered child", `${filtered()} ${metadata}`, [{id:2}]],
    ["metadata first", `${metadata} ${filtered()}`, [{id:2}]],
    ["aggregate sibling", `${filtered()} b:bundles_aggregate(${second}){nodes{id}}`, {nodes:[{id:2}]}]
  ]) await t.test(`two statements fuse linked predicates: ${name}`, async () => {
    await check([1], fields, [{...selected, b}], 300, 0);
    assert.equal(f.queryLog.filter(sql => sql.includes("AS hits")).length, 1);
    assert.equal(f.queryLog.filter(sql => sql.includes("patch_package")).length, 1);
  });
  for (const remaining of [1, 0]) {
    const end = 29700 - remaining * 100;
    f.sqlite.exec(`WITH RECURSIVE ids(n) AS (VALUES(${end-99}) UNION ALL SELECT n+1 FROM ids WHERE n < ${end})
      INSERT INTO catalog_records SELECT 'bundle',printf('%024d',n),1,NULL,
        json_object('id',n,'catalog_id',printf('%024d',n),'source_fk',2,'source_id','s2'),'test' FROM ids`);
    if (remaining) await t.test("one statement serves a filtered child without package rows", () => check([1],
      `${filtered(2)} ${metadata}`, [{a:[{patches:[]}], b:[{id:2}]}], 300, 0));
    await t.test(`${remaining} statements cannot also load packages`, async () => {
      f.queryLog.length = 0;
      const result = await runGraphQL(await new D1Catalog(f.env).initialize(), {query:`{
        patch(q:"ads",limit:0){id} source(limit:1,where:{id:{_in:[1]}}){${filtered()} ${metadata}}
      }`});
      assert.match(result.errors[0].message, /database budget/);
      assert.equal(f.queryLog.length, 300);
      assert.equal(f.queryLog.filter(sql => sql.includes("AS hits")).length, remaining);
      assert.equal(f.queryLog.filter(sql => sql.includes("patch_package")).length, 0);
    });
  }
  f.sqlite.exec("ROLLBACK TO tight; RELEASE tight");
  f.sqlite.exec(`DELETE FROM catalog_records WHERE kind='bundle' AND json_extract(data,'$.id') > 29400`);
  const links = "patches(limit:1){patch_packages{patch_fk}}";
  const linked = id => [{patches:[{patch_packages:[{patch_fk:id},{patch_fk:id}]}]}];
  const parents = `a:bundles(${first},limit:1){${links}} b:bundles(${second}){id}`;
  const multi = async (fields, expected, batches) => {
    await check([1,3], fields, expected, 298 + batches, 0);
    assert.equal(f.queryLog.filter(sql => sql.includes("patch_package")).length, batches);
  };
  const empty = [{patches:[{patch_packages:[]}]}];
  const range = "limit:1,where:{patches:{id:{_gt:0}}}";
  await t.test("one linked page per source shares a predicate and body read", () => multi(
    `bundles(${range}){${links}}`, [{bundles:linked(1)}, {bundles:empty}], 1));
  await t.test("empty links and unmatched sources skip package reads", () => multi(
    `bundles(limit:1,where:{patches:{id:{_gt:2}}}){${links}}`, [{bundles:[]}, {bundles:empty}], 0));
  const withLinks = async (fields, expected, batches, source = 1) => {
    await check([source], fields, [expected], 298 + batches, 0);
    assert.equal(f.queryLog.filter(sql => sql.includes("patch_package")).length, batches);
  };
  await t.test("distinct predicates leave room for links", () =>
    withLinks(parents, {a:linked(1), b:[{id:2}]}, 1));
  const fallbackPages = [
    ["distinct", ",distinct_on:[id]", ""],
    ["relationship order", ",order_by:{source:{id:asc}}", ""],
    ["filtered child", "", ",where:{id:{_eq:1}}"]
  ];
  const fallbackPage = (page, child, selection) => `a:bundles(${first},limit:1${page}){
    patches(limit:1${child}){${selection}}} b:bundles(${second}){id}`;
  for (const [name, page, child] of fallbackPages)
    await t.test(`${name} leaves room for package links`, () => withLinks(
      fallbackPage(page, child, "patch_packages{patch_fk}"), {a:linked(1), b:[{id:2}]}, 1));
  await t.test("distinct page with empty links needs no package read", () => withLinks(
    fallbackPage(",distinct_on:[id]", "", "patch_packages{patch_fk}"), {a:empty, b:[{id:4}]}, 0, 3));
  await t.test("two linked parents share the selected bodies", () =>
    withLinks(`b:bundles(${second},limit:1){${links}} a:bundles(${first},limit:1){${links}}`,
      {a:linked(1), b:linked(2)}, 1));
  await t.test("empty links do not consume a package batch", () =>
    withLinks(parents, {a:[{patches:[{patch_packages:[]}]}], b:[{id:4}]}, 0, 3));
  await t.test("skipped links keep the ordinary scoped lookup", () => check([1],
    `a:bundles(${first},limit:1){patches(limit:1){id patch_packages @skip(if:true){patch_fk}}} b:bundles(${second}){id}`,
    [expected(1)], 300, 2));
  const versions = Array.from({length:41}, (_, i) => `${i+1}.0`);
  const patch = f.sqlite.prepare(`SELECT record_key FROM catalog_records WHERE kind='patch' AND json_extract(data,'$.id')=1`).get();
  for (let id=3; id<=versions.length; id++) {
    f.add("package", String(id), {id, name:"com.video", version:versions[id-1]});
    f.add("patch_package", `${patch.record_key}:${id}`, {patch_fk:1, patch_id:patch.record_key, package_fk:id});
  }
  f.sqlite.prepare(`UPDATE catalog_records SET data=json_set(data,'$.packages[0].versions',json(?))
    WHERE kind='patch' AND record_key=?`).run(JSON.stringify(versions), patch.record_key);
  const lastLink = `b:bundles(${second}){id} a:bundles(${first},limit:1){
    patches(limit:1){patch_packages(order_by:{package_fk:desc},limit:1){package_fk}}}`;
  const lastExpected = {a:[{patches:[{patch_packages:[{package_fk:41}]}]}], b:[{id:2}]};
  await t.test("distinct predicates leave room for two package batches", () =>
    withLinks(lastLink, lastExpected, 2));
  const checkFallbackBatches = async size => {
    for (const [name, page, child] of fallbackPages)
      await t.test(`${name} leaves two package batches on a ${size} source`, () => withLinks(
        fallbackPage(page, child, "patch_packages(order_by:{package_fk:desc},limit:1){package_fk}"), lastExpected, 2));
  };
  await checkFallbackBatches("small");
  const siblings = `a:bundles(${first},limit:1){
    yes:patches(where:{id:{_eq:1},bundle:{patches:{id:{_eq:1}}}}){id}
    again:patches_aggregate(where:{id:{_eq:1}},order_by:{bundle:{patches_aggregate:{count:asc}}}){nodes{id}}
  } b:bundles(${second}){id}`;
  const shared = [{a:[{yes:[{id:1}], again:{nodes:[{id:1}]}}], b:[{id:2}]}];
  await t.test("sibling aliases leave room across batches", () => check([1], siblings, shared, 298, 0));
  await t.test("range predicates with two child windows", () => check([1],
    `a:bundles(${first},limit:1){patches{id}} b:bundles_aggregate(${ranges},limit:1){nodes{patches{id}}}`,
    [{a:[{patches:[{id:1}]}], b:{nodes:[{patches:[{id:2}]}]}}], 298, 0));
  await t.test("two filtered children on one bundle", () => check([1],
    `a:bundles(${first},limit:1){yes:patches(where:{id:{_eq:1}}){id} no:patches(where:{id:{_eq:2}}){id}}
      b:bundles(${second}){id}`, [{a:[{yes:[{id:1}], no:[]}], b:[{id:2}]}], 298, 0));
  await t.test("offset leaves only one child", () => check([1],
    `a:bundles(${first}){id} b:bundles(where:{patches:{id:{_in:[${ids.slice(1)},1,2]}}},offset:1){patches{id}}`,
    [{a:[{id:1}], b:[{patches:[{id:2}]}]}], 300, 2));
  f.sqlite.exec(`DELETE FROM catalog_records WHERE kind='bundle' AND json_extract(data,'$.id') > 29300`);
  await t.test("headroom keeps child reads scoped", () => check([1], children, [expected(1)], 299, 2));
  f.sqlite.exec(largeSibling);
  await t.test("sibling aliases share both reads on a large source", () => check([1], siblings, shared, 300, 2));
  await t.test("two package batches avoid the large metadata-only bundle", () => {
    f.sqlite.exec(`WITH RECURSIVE ids(n) AS (VALUES(29301) UNION ALL SELECT n+1 FROM ids WHERE n < 29400)
      INSERT INTO catalog_records SELECT 'bundle',printf('%024d',n),1,NULL,
        json_object('id',n,'catalog_id',printf('%024d',n),'source_fk',2,'source_id','s2'),'test' FROM ids`);
    return withLinks(lastLink, lastExpected, 2);
  });
  await checkFallbackBatches("large");
  f.add("patch", "hidden", {id:5, bundle_fk:4, hidden:true});
  f.add("patch", "excluded", {id:6, bundle_fk:4, loader_excluded:true});
  f.add("patch", "future", {id:7, bundle_fk:4}, 2);
  await t.test("per-source offset skips a large bundle and leaves two package batches", () => multi(`
    a:bundles(${range},order_by:{id:desc},offset:1){id patches(limit:1){
      patch_packages(order_by:{package_fk:desc},limit:1){package_fk}}}
    b:bundles(where:{patches:{id:{_in:[5,6,7]}}}){id}`,
    [{a:[{id:1,...lastExpected.a[0]}], b:[]}, {a:[{id:3,...empty[0]}], b:[]}], 2));
  f.sqlite.exec(`UPDATE catalog_records SET data=json_set(data,'$.source_fk',2,'$.source_id','s2')
    WHERE kind='bundle' AND json_extract(data,'$.id')=4`);
  await t.test("a single-bundle source joins the same page as its larger peer", () => multi(`
    a:bundles(${range}){patches(limit:1){patch_packages(order_by:{package_fk:desc},limit:1){package_fk}}}`,
    [{a:lastExpected.a}, {a:empty}], 2));
});

test("nested patch ranges check only selected bundles without loading all their patches", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  f.sqlite.exec(`WITH RECURSIVE ids(n) AS (VALUES(3) UNION ALL SELECT n+1 FROM ids WHERE n < 6000)
    INSERT INTO catalog_records SELECT 'patch',printf('p%d',n),1,NULL,
      json_object('id',n,'bundle_fk',1,'bundle_id','${f.old.bundle.id}','packages',json_array()),'test' FROM ids`);
  f.add("patch", "hidden", {id:6001, bundle_fk:1, hidden:true});
  f.add("patch", "excluded", {id:6002, bundle_fk:1, loader_excluded:true});
  f.add("patch", "future", {id:6003, bundle_fk:1}, 2);
  const catalog = await new D1Catalog(f.env).initialize();
  const fields = Array.from({length:100}, (_, i) => `b${i}:bundles(limit:1,where:{patches:{id:{_gt:${5950+i}}}}){id}`);
  const result = await runGraphQL(catalog, {query:`{
    source(limit:1){
      exact:bundles(where:{patches:{id:{_eq:2}}}){id}
      wrapped:bundles(where:{_and:[{_or:[{patches:{id:{_eq:1}}}]}]}){id}
      hidden:bundles(where:{patches:{id:{_eq:6001}}}){id}
      ${fields.join(" ")}
    } patch(q:"ads",limit:1){id}
  }`});
  assert.equal(result.errors, undefined);
  assert.deepEqual(result.data.source[0].exact.map(row => row.id), [2]);
  assert.deepEqual(result.data.source[0].wrapped.map(row => row.id), [1]);
  assert.deepEqual(result.data.source[0].hidden, []);
  for (let i = 0; i < fields.length; i++)
    assert.deepEqual(result.data.source[0][`b${i}`].map(row => row.id), i < 50 ? [1] : []);
  assert.ok(f.queryLog.length <= 6, `${f.queryLog.length} queries`);
  for (const sql of f.queryLog) assert.ok((sql.match(/\?/g)?.length ?? 0) <= 100);

  const scoped = await runGraphQL(await new D1Catalog(f.env).initialize(), {query:`{
    source(limit:1){
      exact:bundles(where:{patches:{id:{_eq:1}}}){id}
      child:bundles(where:{patches:{id:{_eq:2}}}){patches{id}}
      subset:bundles(where:{_and:[{id:{_eq:2}},{patches:{bundle_fk:{_eq:2}}}]}){id}
    } patch(q:"ads",limit:0){id}
  }`});
  assert.equal(scoped.errors, undefined);
  assert.deepEqual(scoped.data.source[0].exact.map(row => row.id), [1]);
  assert.deepEqual(scoped.data.source[0].child[0].patches.map(row => row.id), [2]);
  assert.deepEqual(scoped.data.source[0].subset.map(row => row.id), [2]);
});

test("skipped whole reads leave distinct partial bundle aliases scoped", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  f.add("patch", "peer", {id:3, catalog_id:"peer", bundle_id:f.old.bundle.id, bundle_fk:1, packages:[]});
  const catalog = await new D1Catalog(f.env).initialize();
  const read = catalog.scheduledPatchRows.bind(catalog);
  const ids = [];
  catalog.scheduledPatchRows = (args, ...rest) => {
    ids.push(args.patch_id);
    return read(args, ...rest);
  };
  const result = await runGraphQL(catalog, {query:`{bundle(where:{id:{_eq:1}}){
    picked:patches(where:{id:{_eq:1}}){id}
    all:patches @skip(if:true){id}
    other:patches_aggregate(where:{id:{_eq:3}}){nodes{id}}
  } patch(q:"ads",limit:0){id}}`});
  assert.equal(result.errors, undefined);
  assert.deepEqual(result.data.bundle[0].picked.map(row => row.id), [1]);
  assert.deepEqual(result.data.bundle[0].other.nodes.map(row => row.id), [3]);
  assert.deepEqual(ids.sort(), [1,3]);
});

for (const first of ["picked", "all"]) test(`filtered aliases await a whole bundle on failure or empty: ${first} first`, async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  const fields = ["picked:patches(where:{id:{_eq:1}}){id}", "all:patches{id}"];
  if (first === "all") fields.reverse();
  const query = `{bundle(where:{id:{_eq:1}}){${fields.join(" ")}}
    patch(q:"ads",limit:0){id}}`;
  await t.test("failed whole read does not launch a filtered read", async () => {
    const catalog = await new D1Catalog(f.env).initialize();
    const reads = [];
    catalog.scheduledPatchRows = async args => {
      reads.push(args.patch_id);
      throw new Error("whole bundle failed");
    };
    const failed = await runGraphQL(catalog, {query});
    assert.equal(failed.errors?.[0]?.message, "whole bundle failed");
    assert.deepEqual(reads, [undefined]);
  });
  await t.test("empty whole read covers the filtered alias", async () => {
    f.sqlite.exec(`DELETE FROM catalog_records WHERE kind='patch'`);
    f.queryLog.length = 0;
    const empty = await f.graph(query);
    assert.equal(empty.errors, undefined);
    assert.deepEqual(empty.data, {bundle:[{all:[], picked:[]}], patch:[]});
    assert.equal(f.queryLog.filter(sql => sql.includes("loader_excluded")).length, 1);
  });
});

test("nested predicates reuse complete source hydration but not partial reads", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  const bundle = String(3).padStart(24, "0");
  f.add("source", "s2", {id:2, catalog_id:"s2", enabled:true});
  f.add("bundle", bundle, {id:3, catalog_id:bundle, source_fk:2, source_id:"s2"});
  f.add("patch", "other", {id:3, catalog_id:"other", bundle_fk:3, bundle_id:bundle, packages:[]});
  const run = async (fields, expected, lookups, scans) => {
    f.queryLog.length = 0;
    const result = await f.graph(`{${fields} patch(q:"ads",limit:0){id}}`);
    assert.equal(result.errors, undefined);
    assert.deepEqual(result.data, {...expected, patch:[]});
    assert.equal(f.queryLog.filter(sql => sql.includes("AS flags")).length, lookups);
    assert.equal(f.queryLog.filter(sql => sql.includes("loader_excluded") && !sql.includes("AS flags")).length, scans);
  };
  const one = "source(where:{id:{_eq:1},bundles:{patches:{id:{_eq:1}}}})";
  await t.test("root and nested exact predicate", () => run(`${one}{bundles(where:{patches:{id:{_eq:1}}}){id}}`,
    {source:[{bundles:[{id:1}]}]}, 0, 1));
  await t.test("global hydration covers aliases and children of both sources", () => run(`
    source(where:{bundles:{patches:{id:{_gt:0}}}},order_by:{id:asc}){
      a:bundles(where:{patches:{id:{_eq:2}}}){id}
      b:bundles(where:{patches:{id:{_gt:2}}}){patches{id}}
    }`, {source:[{a:[{id:2}], b:[]}, {a:[], b:[{patches:[{id:3}]}]}]}, 0, 1));
  await t.test("separate sibling loads cover every bundle", () => run(`
    a:bundle(where:{id:{_eq:1},patches:{id:{_eq:1}}}){source{bundles(where:{patches:{id:{_eq:2}}}){id}}}
    b:bundle(where:{id:{_eq:2},patches:{id:{_eq:2}}}){id}`,
    {a:[{source:{bundles:[{id:2}]}}], b:[{id:2}]}, 0, 2));
  await t.test("another source still needs its own predicate", () => run(`
    ${one}{bundles(where:{patches:{id:{_eq:2}}}){id}}
    other:source(where:{id:{_eq:2}}){bundles(where:{patches:{id:{_gt:2}}}){id}}`,
    {source:[{bundles:[{id:2}]}], other:[{bundles:[{id:3}]}]}, 1, 1));
  await t.test("one bundle does not cover its peers", () => run(`
    bundle(where:{id:{_eq:1},patches:{id:{_eq:1}}}){source{bundles(where:{patches:{id:{_eq:2}}}){id}}}`,
    {bundle:[{source:{bundles:[{id:2}]}}]}, 1, 1));
  await t.test("covered bundle children still hydrate peers for cross-bundle predicates", () => run(`
    bundle(where:{id:{_eq:1},patches:{id:{_eq:1}}}){
      patches(where:{bundle:{source:{bundles:{patches:{id:{_eq:2}}}}}}){id}
    }`, {bundle:[{patches:[{id:1}]}]}, 0, 2));
  await t.test("filtered child sharing an active whole alias still sees peers", () => run(`
    bundle(where:{id:{_eq:1}}){
      picked:patches(where:{id:{_eq:1},bundle:{source:{bundles:{patches:{id:{_eq:2}}}}}},
        order_by:{bundle:{patches_aggregate:{count:desc}}}){id}
      all:patches{id}
    }`, {bundle:[{picked:[{id:1}], all:[{id:1}]}]}, 0, 2));
  f.add("patch", "peer", {id:4, catalog_id:"peer", bundle_fk:3, bundle_id:bundle, packages:[]});
  await t.test("filtered parent patches do not cover ordinary bundle children", () => run(`
    picked:patch(bundle_id:"${bundle}",where:{id:{_eq:3}}){bundle{patches{id}}}`,
    {picked:[{bundle:{patches:[{id:3},{id:4}]}}]}, 0, 2));
  await t.test("an ID filter does not cover a single-bundle source", async () => {
    await run(`picked:patch(bundle_id:"${bundle}",where:{id:{_eq:3}}){
      bundle{source{bundles(where:{patches:{id:{_eq:4}}}){id}}}}`,
      {picked:[{bundle:{source:{bundles:[{id:3}]}}}]}, 1, 1);
  });
});

test("nested patch predicates share bounded SQL reads across sources", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  for (let id = 2; id <= 25; id++) {
    const source = `s${id}`, bundle = String(id).padStart(24, "0");
    f.add("source", source, {id, catalog_id:source, enabled:true});
    f.add("bundle", bundle, {...f.old.bundle, id:id+1, catalog_id:bundle, source_fk:id, source_id:source});
    f.add("patch", bundle + ":0", {id:id+1, bundle_fk:id+1, bundle_id:bundle,
      catalog_id:bundle + ":0", packages:[], hidden:id === 3, loader_excluded:id === 4});
  }
  const catalog = await new D1Catalog(f.env).initialize();
  const prepare = f.env.DB.prepare;
  let active = 0, peak = 0;
  f.env.DB.prepare = sql => {
    const statement = prepare(sql), all = statement.all;
    statement.all = async () => {
      peak = Math.max(peak, ++active);
      try { return await all(); }
      finally { active--; }
    };
    return statement;
  };
  const fields = Array.from({length:12}, (_, i) => `b${i+1}:bundles(limit:1,where:{patches:{id:{_eq:${i+1}}}}){id}`);
  const result = await runGraphQL(catalog, {query:`{
    source(limit:25){id ${fields.join(" ")}} patch(q:"ads",limit:1){id}
  }`});
  t.diagnostic(`${f.queryLog.length} queries, peak ${peak}`);
  assert.equal(result.errors, undefined);
  assert.equal(result.data.patch[0].id, 1);
  assert.equal(result.data.source.length, 25);
  for (const source of result.data.source) for (let id = 1; id <= fields.length; id++) {
    const matches = (id <= 2 ? source.id === 1 : source.id === id-1) && id !== 4 && id !== 5;
    assert.deepEqual(source[`b${id}`].map(row => row.id), matches ? [id] : []);
  }
  assert.ok(f.queryLog.length <= fields.length + 6, `${f.queryLog.length} queries`);
  assert.ok(peak <= 4, `peak ${peak}`);
});

test("SQLite keyset searches return at most 100000 patch bodies including lookahead", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  f.sqlite.prepare(`WITH RECURSIVE ids(n) AS (VALUES(3) UNION ALL SELECT n+1 FROM ids WHERE n < 100003)
    INSERT INTO catalog_records SELECT 'patch', 'unicode:' || n,1,NULL,
      json_object('id',n,'catalog_id','unicode:' || n,'bundle_fk',1,'bundle_id',?,
        'name',CASE WHEN n=99002 THEN 'Café target' ELSE 'Café' END,'packages',json_array()),'test' FROM ids`)
    .run(f.old.bundle.id);
  const prepare = f.env.DB.prepare;
  const pages = [];
  f.env.DB.prepare = sql => {
    const statement = prepare(sql), bind = statement.bind;
    statement.bind = (...args) => {
      const bound = bind(...args), all = bound.all;
      if (args[0] === "patch") bound.all = async () => {
        const page = await all();
        pages.push({sql, args, bodies:page.results.filter(row => row.data != null).length});
        return page;
      };
      return bound;
    };
    return statement;
  };
  async function search(args, expectedPages, expectedBodies) {
    pages.length = 0;
    const result = await f.graph(`{patch(${args},limit:1){id}}`);
    assert.equal(pages.length, expectedPages);
    assert.equal(pages.reduce((sum, page) => sum + page.bodies, 0), expectedBodies);
    const last = pages.at(-1);
    const plan = f.sqlite.prepare("EXPLAIN QUERY PLAN " + last.sql).all(...last.args).map(row => row.detail);
    assert.ok(plan.some(line => line.includes("catalog_numeric_id")), plan.join("; "));
    assert.ok(!plan.some(line => line.includes("TEMP B-TREE FOR ORDER BY")), plan.join("; "));
    return result;
  }
  const over = await search('q:"absent",where:{id:{_gt:0}}', 100, 100000);
  assert.match(over.errors?.[0]?.message ?? "", /database budget/);
  const reverse = 'where:{id:{_lt:100003}},order_by:{id:desc}';
  const fit = await search(`q:"absent",${reverse}`, 100, 100000);
  assert.equal(fit.errors, undefined);
  assert.deepEqual(fit.data.patch, []);
  const sparse = await search(`q:"target",${reverse}`, 2, 2000);
  assert.equal(sparse.errors, undefined);
  assert.deepEqual(sparse.data.patch, [{id:99002}]);
});

test("concurrent sparse searches stop before dispatch beyond the candidate budget", async t => {
  const {catalog} = await fixture(t);
  let scanned = 0;
  catalog.patchRows = async ({limit}) => {
    scanned += limit;
    return {rows:[], scanned:limit, next_cursor:scanned};
  };
  const result = await runGraphQL(catalog, {query:`{
    a:patch(q:"one"){id} b:patch(q:"two"){id} c:patch(q:"three"){id}
  }`});
  assert.match(result.errors?.[0]?.message ?? "", /database budget/);
  assert.equal(scanned, 100000);
});

test("whole-bundle reads distinguish 5000 candidates from overflow on statement 300", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  const bundle = f.old.bundle.id;
  // Generation and inventory consume 299 statements, leaving one patch read.
  f.sqlite.prepare(`WITH RECURSIVE ids(n) AS (VALUES(3) UNION ALL SELECT n+1 FROM ids WHERE n < 29600)
    INSERT INTO catalog_records SELECT 'bundle', printf('%024d',n),1,NULL,
      json_set(?,'$.id',n,'$.catalog_id',printf('%024d',n),'$.source_fk',1),'test' FROM ids`)
    .run(JSON.stringify(f.old.bundle));
  f.sqlite.prepare(`WITH RECURSIVE ids(n) AS (VALUES(3) UNION ALL SELECT n+1 FROM ids WHERE n < 5001)
    INSERT INTO catalog_records SELECT 'patch', 'peer:' || n,1,NULL,
      json_object('id',n,'catalog_id','peer:' || n,'bundle_fk',1,'bundle_id',?,'packages',json_array()),'test' FROM ids`)
    .run(bundle);
  const query = `{patch_aggregate(bundle_id:"${bundle}"){aggregate{count}}}`;
  for (const count of [5000, 5001]) {
    if (count === 5001) f.add("patch", "extra", {id:5002, catalog_id:"extra", bundle_fk:1, bundle_id:bundle, packages:[]});
    f.queryLog.length = 0;
    const catalog = await new D1Catalog(f.env).initialize();
    const read = catalog.patchRows.bind(catalog), scans = [];
    catalog.patchRows = async args => {
      const page = await read(args);
      scans.push(page.scanned);
      return page;
    };
    const result = await runGraphQL(catalog, {query});
    t.diagnostic(`${count} candidates: ${f.queryLog.length} statements`);
    assert.equal(f.queryLog.length, 300);
    assert.match(f.queryLog.at(-1), /^SELECT r.data FROM catalog_records r/);
    assert.deepEqual(scans, [count]);
    if (count === 5000) {
      assert.equal(result.errors?.[0]?.message, undefined);
      assert.equal(result.data.patch_aggregate.aggregate.count, count);
    } else {
      assert.match(result.errors?.[0]?.message ?? "", /catalog budget/);
      assert.equal(result.data, null);
    }
  }
});

for (const mode of ["sum", "bundle", "siblings"]) test(`shortened ${mode} fits both budgets on statement 300`, async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  const bundle = f.old.bundle.id;
  const siblings = mode === "siblings";
  f.sqlite.prepare(`WITH RECURSIVE ids(n) AS (VALUES(3) UNION ALL SELECT n+1 FROM ids WHERE n < ?)
    INSERT INTO catalog_records SELECT 'bundle', printf('%024d',n),1,NULL,
      json_set(?,'$.id',n,'$.catalog_id',printf('%024d',n),'$.source_fk',1),'test' FROM ids`)
    .run(siblings ? 27600 : 27700, JSON.stringify(f.old.bundle));
  f.sqlite.exec("DELETE FROM catalog_records WHERE kind='patch'");
  f.sqlite.prepare(`WITH RECURSIVE ids(n) AS (VALUES(1) UNION ALL SELECT n+1 FROM ids WHERE n < 5000)
    INSERT INTO catalog_records SELECT 'patch', 'peer:' || n,1,NULL,
      json_object('id',n,'catalog_id','peer:' || n,'bundle_fk',1,'bundle_id',?,'packages',json_array()),'test' FROM ids`)
    .run(bundle);
  const fields = Array.from({length:mode === "sum" ? 20 : 19}, (_, i) =>
    `p${i}:patch_aggregate(where:{id:{_gt:${siblings && !i ? 1 : -i}}}){aggregate{sum{id}}}`);
  const where = siblings ? ",where:{id:{_eq:1},bundle:{patches:{id:{_eq:5000}}}}" : "";
  const last = mode === "sum" ? "" : `last:patch_aggregate(bundle_id:"${bundle}"${where}){aggregate{count}}`;
  const query = `{source(limit:1){id} ${fields.join(" ")} ${last}}`;
  for (const overflow of [false, true]) {
    // Only the last filter can see this extra row.
    if (overflow) f.add("patch", "extra", {id:-18, catalog_id:"extra", bundle_fk:1, bundle_id:bundle, packages:[]});
    let bodies = 0;
    const prepare = f.env.DB.prepare;
    f.env.DB.prepare = sql => {
      const statement = prepare(sql), bind = statement.bind;
      statement.bind = (...args) => {
        const bound = bind(...args), all = bound.all;
        if (args[0] === "patch") bound.all = async () => {
          const page = await all();
          bodies += page.results.filter(row => row.data != null).length;
          return page;
        };
        return bound;
      };
      return statement;
    };
    f.queryLog.length = 0;
    const catalog = await new D1Catalog(f.env).initialize();
    const result = await runGraphQL(catalog, {query});
    f.env.DB.prepare = prepare;
    t.diagnostic(`${mode} overflow=${overflow}: ${f.queryLog.length} statements, ${bodies} bodies`);
    assert.equal(f.queryLog.length, 300);
    assert.equal(catalog.remainingQueries(), 0);
    assert.equal(bodies, 100000);
    if (overflow) {
      assert.match(result.errors?.[0]?.message ?? "", mode === "sum" ? /database budget/ : /catalog budget/);
      if (mode === "sum") assert.equal(result.data.p19.aggregate.sum, null);
      else assert.equal(result.data, null);
    } else {
      assert.equal(result.errors?.[0]?.message, undefined);
      fields.forEach((_, i) => assert.equal(result.data[`p${i}`].aggregate.sum.id, 5000 * 5001 / 2 - Number(siblings && !i)));
      if (last) assert.equal(result.data.last.aggregate.count, siblings ? 1 : 5000);
    }
  }
});

test("whole-bundle sibling predicates charge each SQLite candidate once", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  const insert = f.sqlite.prepare(`WITH RECURSIVE ids(n) AS (VALUES(1) UNION ALL SELECT n+1 FROM ids WHERE n < 4900)
    INSERT INTO catalog_records SELECT 'patch', ? || ':' || n,1,NULL,
      json_object('id',?+n,'catalog_id',? || ':' || n,'bundle_fk',?,'bundle_id',?,'packages',json_array()),'test' FROM ids`);
  const fields = Array.from({length:11}, (_, i) => {
    const id = i+3, bundle = String(id).padStart(24, "0");
    f.add("bundle", bundle, {...f.old.bundle, id, catalog_id:bundle, source_fk:1});
    insert.run(bundle, id*5000, bundle, id, bundle);
    return `p${i}:patch_aggregate(bundle_id:"${bundle}",where:{bundle:{patches:{id:{_gt:0}}}}){aggregate{count}}`;
  });
  const catalog = await new D1Catalog(f.env).initialize();
  const read = catalog.patchRows.bind(catalog);
  let scanned = 0;
  catalog.patchRows = async args => {
    const page = await read(args);
    scanned += page.scanned;
    return page;
  };
  const result = await runGraphQL(catalog, {query:`{${fields.join(" ")}}`});
  t.diagnostic(`${scanned} candidates`);
  assert.equal(result.errors?.[0]?.message, undefined);
  assert.deepEqual(Object.values(result.data).map(row => row.aggregate.count), fields.map(() => 4900));
  assert.equal(scanned, fields.length * 4900);
});

test("filtered reads still hydrate all siblings once across predicate and selection", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  const bundle = f.old.bundle.id;
  f.add("patch", "peer", {id:3, catalog_id:"peer", bundle_id:bundle, bundle_fk:1, packages:[]});
  const catalog = await new D1Catalog(f.env).initialize();
  const read = catalog.patchRows.bind(catalog);
  const scans = [];
  catalog.patchRows = async args => {
    const page = await read(args);
    scans.push(page.scanned);
    return page;
  };
  const result = await runGraphQL(catalog, {query:`{
    patch(bundle_id:"${bundle}",where:{id:{_eq:1},bundle:{patches:{id:{_eq:3}}}}){id bundle{patches(order_by:{id:asc}){id}}}
  }`});
  assert.equal(result.errors, undefined);
  assert.deepEqual(result.data.patch.map(row => [row.id, row.bundle.patches.map(peer => peer.id)]), [[1,[1,3]]]);
  assert.deepEqual(scans, [1,2]);
});

test("empty package filters share whole-bundle reads without hiding other package scopes", async t => {
  const {catalog} = await fixture(t);
  const read = catalog.patchRows.bind(catalog);
  const scopes = [];
  catalog.patchRows = async args => {
    scopes.push(args.package || "whole");
    return read(args);
  };
  const result = await runGraphQL(catalog, {query:`{
    patch_aggregate(bundle_id:"${"a".repeat(24)}",package_name:"",where:{bundle:{patches:{id:{_gt:0}}}}){aggregate{count}}
    package(where:{name:{_eq:"com.video"},patch_packages:{patch_fk:{_eq:1}}}){id patch_packages{patch_fk}}
  }`});
  assert.equal(result.errors, undefined);
  assert.equal(result.data.patch_aggregate.aggregate.count, 1);
  assert.deepEqual(result.data.package.map(row => row.patch_packages.length), [2,2]);
  assert.deepEqual(scopes.sort(), ["com.video", "whole"]);
});

for (const boundary of ["exact", "overflow", "exhausted"]) test(`bundle aggregates reserve candidates before dispatch: ${boundary}`, async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  const bundle = f.old.bundle.id;
  for (let id = 3; id <= (boundary === "overflow" ? 4901 : 2001); id++)
    f.add("patch", String(id), {id, catalog_id:String(id), bundle_id:bundle, bundle_fk:1, packages:[]});
  const catalog = await new D1Catalog(f.env).initialize();
  const read = catalog.patchRows.bind(catalog);
  const {rows} = await read({bundle_id:bundle, limit:1, include_unverified:true});
  const batch = Array(4900).fill(rows[0]);
  let scanned = 0;
  const limits = [];
  catalog.patchRows = async args => {
    limits.push(args.limit);
    const page = args.bundle_ids[0].startsWith("scope") ?
      {rows:batch, next_cursor:null} : await read(args);
    scanned += page.scanned ?? page.rows.length;
    return page;
  };
  const field = (name, id) => `${name}:patch_aggregate(bundle_id:"${id}"){aggregate{count}}`;
  const fields = Array.from({length:20}, (_, i) => field(`p${i}`, `scope${i}`));
  fields.push(`last:patch_aggregate(bundle_id:"${bundle}",where:{bundle:{patches:{id:{_gt:0}}}}){aggregate{count}}`,
    field("empty", "missing"));
  if (boundary === "exhausted") fields.push(field("extra", "b".repeat(24)));
  const result = await runGraphQL(catalog, {query:`{${fields.join(" ")}}`});
  assert.equal(scanned, 100000);
  assert.equal(limits.length, 21);
  assert.equal(limits.at(-1), 2000);
  if (boundary !== "exact") {
    assert.match(result.errors?.[0]?.message ?? "", /database budget/);
    assert.deepEqual(result.errors[0].path, [boundary === "overflow" ? "last" : "extra"]);
    assert.equal(result.data, null);
  } else {
    assert.equal(result.errors, undefined);
    assert.equal(result.data.p0.aggregate.count, 4900);
    assert.equal(result.data.last.aggregate.count, 2000);
    assert.equal(result.data.empty.aggregate.count, 0);
  }
});

test("equivalent aggregate plans share reads before the scheduler shortens a page", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  for (let id = 3; id <= 15000; id++) f.add("patch", String(id), {id, bundle_fk:1});
  const catalog = await new D1Catalog(f.env).initialize();
  const fields = ["", ",order_by:{id:asc}"].flatMap((order, group) =>
    Array.from({length:10}, (_, i) =>
      `p${group}_${i}:patch_aggregate(where:{id:{_gt:${-i}}},offset:10000${order}){aggregate{sum{id}}}`));
  const result = await runGraphQL(catalog, {query:`{${fields.join(" ")}}`});
  assert.equal(result.errors, undefined);
  for (const field of fields)
    assert.equal(result.data[field.split(":")[0]].aggregate.sum.id, 5000 * (10001 + 15000) / 2);
  assert.equal(f.queryLog.filter(sql => sql.includes("OFFSET ?")).length, 10);
});

test("aggregate reads share compiled order but distinguish direction, bindings and offset", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  const catalog = await new D1Catalog(f.env).initialize();
  const rows = t.mock.method(catalog, "rows");
  const result = await runGraphQL(catalog, {query:`{
    a:patch_aggregate(where:{id:{_gt:0}},offset:1,order_by:{bundle_fk:asc}){aggregate{sum{id}}}
    b:patch_aggregate(where:{id:{_gt:0}},offset:1,order_by:{bundle_fk:asc_nulls_last}){aggregate{sum{id}}}
    c:patch_aggregate(where:{id:{_gt:0}},offset:1,order_by:{bundle_fk:desc}){aggregate{sum{id}}}
    d:patch_aggregate(where:{id:{_gt:1}},offset:1,order_by:{bundle_fk:asc}){aggregate{sum{id}}}
    e:patch_aggregate(where:{id:{_gt:0}},offset:0,order_by:{bundle_fk:asc}){aggregate{sum{id}}}
  }`});
  assert.equal(result.errors, undefined);
  assert.deepEqual(Object.values(result.data).map(row => row.aggregate.sum.id), [2,2,1,null,3]);
  assert.equal(rows.mock.callCount(), 4);
});

test("filtered aggregate aliases reserve the same candidate budget without partial sums", async t => {
  const {catalog} = await fixture(t);
  let scanned = 0, active = 0, peak = 0;
  catalog.rows = async (kind, {limit}, extra, maximum, onOverflow) => {
    assert.equal(kind, "patch");
    peak = Math.max(peak, ++active);
    await Promise.resolve();
    active--;
    const size = Math.min(limit, 4900);
    scanned += size;
    if (size < 4900) onOverflow();
    return Array(size).fill({__kind:"patch", id:1});
  };
  const fields = Array.from({length:21}, (_, i) =>
    `p${i}:patch_aggregate(where:{id:{_gt:${i}}}){aggregate{sum{id}}}`);
  const result = await runGraphQL(catalog, {query:`{${fields.join(" ")}}`});
  assert.match(result.errors?.[0]?.message ?? "", /database budget/);
  assert.equal(scanned, 100000);
  assert.ok(peak <= 4, `peak ${peak}`);
  assert.equal(result.data.p0.aggregate.sum.id, 4900);
  assert.equal(result.data.p20.aggregate.sum, null);
});

for (const overflow of [false, true]) test(`filtered sums charge each offset once (overflow: ${overflow})`, async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  for (let id = 3; id <= 10019 + Number(overflow); id++) f.add("patch", String(id), {id, bundle_fk:1});
  const catalog = await new D1Catalog(f.env).initialize();
  const fields = Array.from({length:20}, (_, i) => {
    const end = i + 10000 + Number(overflow && i === 19);
    return `p${i}:patch_aggregate(where:{id:{_gt:${i},_lte:${end}}},offset:5000){aggregate{sum{id}}}`;
  });
  catalog.manifest.files["patch-statistics.json"] = {};
  if (!overflow) {
    f.sqlite.exec(`UPDATE catalog_records SET data=json_remove(data,'$.description')
      WHERE kind='patch' AND json_extract(data,'$.description') IS NOT NULL`);
  }
  fields.push(`extra:patch_aggregate(where:{id:{_gt:10019}}){aggregate{sum{id}}}
    distinct:patch_aggregate{aggregate{min{description}}}
    search:patch(q:"absent"){id}`);
  const result = await runGraphQL(catalog, {query:`{${fields.join(" ")}}`});
  if (overflow) {
    assert.deepEqual(result.errors?.map(error => error.path[0]).sort(), ["distinct", "extra", "p19"]);
    for (const error of result.errors) assert.match(error.message, /database budget/);
    assert.equal(result.data.p19.aggregate.sum, null);
  } else {
    assert.equal(result.errors, undefined);
    assert.equal(result.data.extra.aggregate.sum.id, null);
    assert.equal(result.data.distinct.aggregate.min.description, null);
  }
  assert.deepEqual(result.data.search, []);
  for (let i = 0; i < (overflow ? 19 : 20); i++)
    assert.equal(result.data[`p${i}`].aggregate.sum.id, 5000 * (5001 + 10000 + 2 * i) / 2);
  assert.equal(f.queryLog.filter(sql => sql.includes("OFFSET ?")).length, 20);
});

test("shortened DISTINCT extrema fit both budgets on statement 300", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  f.sqlite.prepare(`WITH RECURSIVE ids(n) AS (VALUES(3) UNION ALL SELECT n+1 FROM ids WHERE n < 27600)
    INSERT INTO catalog_records SELECT 'bundle', printf('%024d',n),1,NULL,
      json_set(?,'$.id',n,'$.catalog_id',printf('%024d',n),'$.source_fk',1),'test' FROM ids`)
    .run(JSON.stringify(f.old.bundle));
  f.sqlite.exec(`DELETE FROM catalog_records WHERE kind='patch';
    WITH RECURSIVE ids(n) AS (VALUES(1) UNION ALL SELECT n+1 FROM ids WHERE n < 99999)
    INSERT INTO catalog_records SELECT 'patch','peer:' || n,1,NULL,
      json_object('id',n,'bundle_fk',1,'name',printf('item%05d',n),'description','shared'),'test' FROM ids`);
  const pages = [], prepare = f.env.DB.prepare;
  f.env.DB.prepare = sql => {
    const statement = prepare(sql), all = statement.all;
    if (sql.includes("SELECT DISTINCT")) statement.all = async () => {
      const page = await all();
      pages.push(page.results.length);
      return page;
    };
    return statement;
  };
  for (const overflow of [false, true]) {
    if (overflow) f.add("patch", "extra", {id:100000, bundle_fk:1, name:"zzz", description:"shared"});
    pages.length = f.queryLog.length = 0;
    const catalog = await new D1Catalog(f.env).initialize();
    catalog.manifest.files["patch-statistics.json"] = {};
    const result = await runGraphQL(catalog, {query:`{
      source(limit:1){id} patch_aggregate{aggregate{min{name description} max{name}}}
    }`});
    const values = pages.reduce((sum, count) => sum + count, 0);
    t.diagnostic(`overflow=${overflow}: ${f.queryLog.length} statements, ${values} values`);
    assert.equal(f.queryLog.length, 300);
    assert.equal(pages.length, 21);
    assert.equal(pages.at(-1), 4999);
    assert.equal(values, 100000);
    const {min, max} = result.data.patch_aggregate.aggregate;
    assert.equal(min.description, "shared");
    if (overflow) {
      assert.match(result.errors?.[0]?.message ?? "", /database budget/);
      assert.equal(min.name, null);
      assert.equal(max.name, null);
    } else {
      assert.equal(result.errors?.[0]?.message, undefined);
      assert.equal(min.name, "item00001");
      assert.equal(max.name, "item99999");
    }
    assert.equal(catalog.remainingQueries(), 0);
  }
});

for (const overflow of [true, false]) test(`distinct statistics share keyset capacity and aliases (overflow: ${overflow})`, async t => {
  const {catalog} = await fixture(t);
  catalog.manifest.files["patch-statistics.json"] = {};
  let scanned = 0, pages = 0;
  catalog.patchRows = async ({limit}) => {
    scanned += limit;
    return {rows:[], scanned:limit, next_cursor:null};
  };
  const prepare = catalog.db.prepare;
  catalog.db.prepare = sql => {
    if (!sql.includes("SELECT DISTINCT ")) return prepare(sql);
    const limit = Number(sql.match(/LIMIT (\d+)$/)[1]);
    return {bind:() => ({scan:async () => {
      pages++;
      scanned += limit;
      const row = {value:"z" + String(pages).padStart(2, "0")};
      if (sql.includes(" AS overflow")) row.overflow = Number(overflow);
      return {results:Array(limit).fill(row)};
    }})};
  };
  const result = await runGraphQL(catalog, {query:`{
    patch(q:"ads"){id}
    a:patch_aggregate{aggregate{min{name}}} b:patch_aggregate{aggregate{max{name}}}
  }`});
  if (overflow) assert.match(result.errors?.[0]?.message ?? "", /database budget/);
  else {
    assert.equal(result.errors, undefined);
    assert.equal(result.data.a.aggregate.min.name, "z01");
    assert.equal(result.data.b.aggregate.max.name, "z20");
  }
  assert.equal(scanned, 100000);
  assert.equal(pages, 20);
});

test("skipped fragment trees stay empty while active spreads still count per parent", async t => {
  const {catalog} = await fixture(t);
  const fragments = Array.from({length:14}, (_, i) =>
    `fragment F${i} on patch { ...F${i+1} ...F${i+1} }`);
  const query = `query Read($show:Boolean!) {
    a:patch(q:"ads",limit:1){id ...F0} b:patch(q:"ads",offset:1,limit:1){id ...F0}
  } ${fragments.join(" ")} fragment F14 on patch { name @include(if:$show) }`;
  const result = await runGraphQL(catalog, {query, variables:{show:false}});
  assert.equal(result.errors, undefined);
  assert.deepEqual([result.data.a[0].id, result.data.b[0].id], [1,2]);
  await assert.rejects(runGraphQL(catalog, {query, variables:{show:true}}), /field count exceeds 300/);
});
