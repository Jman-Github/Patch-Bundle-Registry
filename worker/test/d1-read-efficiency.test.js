import test from "node:test";
import assert from "node:assert/strict";
import {createHash} from "node:crypto";
import {d1Fixture} from "./d1-fixture.js";
import {D1Catalog} from "../src/d1-catalog.js";
import {runGraphQL} from "../src/graphql.js";
import worker from "../src/index.js";

function template(f, kind) {
  return JSON.parse(f.sqlite.prepare("SELECT data FROM catalog_records WHERE kind=? LIMIT 1").get(kind).data);
}

// Each bundle belongs to its own source so per-row hydration would be visible.
function fanout(f, count) {
  const source = template(f, "source"), bundle = template(f, "bundle");
  f.sqlite.exec("DELETE FROM catalog_records WHERE kind IN ('source','source_metadata','bundle','patch','patch_package')");
  const bundles = [];
  for (let i = 0; i < count; i++) {
    const sourceId = "s" + i, bundleId = i.toString(16).padStart(24, "0");
    f.add("source", sourceId, {...source, id: i + 1, catalog_id: sourceId,
      url: "https://github.com/owner/repo" + i, enabled: true, availability: "available",
      source_metadatum: {...source.source_metadatum,
        owner_avatar_url: "https://example.test/avatar" + i + ".png"}});
    f.add("bundle", bundleId, {...bundle, id: i + 1, catalog_id: bundleId, source_fk: i + 1,
      source_id: sourceId, version: "v" + i, is_latest: true, metadata_status: "verified",
      availability: "available", channels: ["latest"]});
    bundles.push(bundleId);
  }
  return bundles;
}

// Explain the actual SQL with its bindings, including the kind used by partial indexes.
function queryPlans(f) {
  const plans = [], prepare = f.env.DB.prepare;
  f.env.DB.prepare = sql => {
    const statement = prepare(sql), bind = statement.bind;
    statement.bind = (...values) => {
      plans.push(f.sqlite.prepare("EXPLAIN QUERY PLAN " + sql).all(...values).map(row => row.detail));
      return bind(...values);
    };
    return statement;
  };
  return plans;
}

test("batch hydration matches single rows with shared, missing and archived owners", async t => {
  const f = d1Fixture();
  t.after(()=>f.sqlite.close());
  const catalog = await new D1Catalog(f.env).initialize();
  const bundle = {...template(f,"bundle"),__kind:"bundle"};
  const rows = [bundle,{...bundle,__archived:true},{...bundle,source_fk:900},
    {...template(f,"source"),__kind:"source"}];
  const expected = await Promise.all(rows.map(row=>catalog.restRow(row)));
  const grouped = await catalog.restRows(rows);
  assert.deepEqual(grouped,expected);
  assert.ok(grouped[0].source);
  assert.notEqual(grouped[0].source,grouped[1].source);
  assert.equal(grouped[2].source,null);
});

test("imports check source visibility once and reject disabled owners", async t => {
  const f = d1Fixture();
  t.after(()=>f.sqlite.close());
  const source=template(f,"source");
  const catalog=await new D1Catalog(f.env).initialize();
  const bundles=await catalog.importBundles(source.url);
  assert.ok(bundles.length);
  const query=f.queryLog.find(sql=>sql.includes("$.enabled"));
  f.sqlite.exec("UPDATE catalog_records SET data=json_set(data,'$.enabled',0) WHERE kind='source'");
  assert.deepEqual(await (await new D1Catalog(f.env).initialize()).importBundles(source.url),[]);
  assert.equal(query.match(/\$\.enabled/g).length,1);
});

test("RegistryBundles discovery seeks latest releases and batches metadata by source key", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  fanout(f, 120);
  for (let i = 0; i < 120; i++)
    f.add("source_metadata", "s" + i, {id:i + 1, source_fk:i + 1, repo_name:"repo" + i});
  // Put current releases at the far end of numeric ID order.
  f.sqlite.exec(`UPDATE catalog_records SET data=json_set(data,'$.id',json_extract(data,'$.id')+18000)
    WHERE kind='bundle';
    WITH RECURSIVE n(i) AS (VALUES(1) UNION ALL SELECT i+1 FROM n WHERE i<18000)
    INSERT INTO catalog_records SELECT 'bundle','old'||i,1,NULL,
      json_object('id',i,'source_fk',1+i%120,'is_latest',0),'old' FROM n`);
  const plans = queryPlans(f);
  for (const analyze of [false, true]) await t.test(analyze ? "with statistics" : "without statistics", async () => {
    if (analyze) f.sqlite.exec("ANALYZE");
    plans.length = 0;
    const result = await f.graph(`query RegistryBundles { catalog_generation
      bundle(where:{is_latest:{_eq:true}},limit:100,offset:0,order_by:[{id:asc}]) {
        id patch_count icon_url source { url source_metadatum { repo_name } }
      } }`);
    assert.equal(result.errors, undefined);
    assert.deepEqual(result.data.bundle.map(row => [row.id, row.source.source_metadatum.repo_name]),
      Array.from({length:100}, (_, i) => [18001 + i, "repo" + i]));
    assert.match(plans[0].join("\n"), /SEARCH r USING INDEX catalog_latest_sparse .*<expr>=/);
    for (const plan of plans.slice(-2))
      assert.match(plan.join("\n"), /SEARCH r USING INDEX catalog_source_fk_sparse .*<expr>=/);
    plans.length = 0;
    const next = await f.graph(`{bundle(where:{is_latest:{_eq:true}},limit:100,offset:100,order_by:[{id:asc}]) {
      id source { source_metadatum { repo_name } }
    }}`);
    assert.deepEqual(next.data?.bundle.map(row => [row.id,row.source.source_metadatum.repo_name]),
      Array.from({length:20}, (_, i) => [18101 + i,"repo" + (100 + i)]));
    assert.match(plans[0].join("\n"), /SEARCH r USING INDEX catalog_latest_sparse .*<expr>=/);
    assert.match(plans.at(-1).join("\n"), /SEARCH r USING INDEX catalog_source_fk_sparse .*<expr>=/);
  });
});

test("RegistryBundles source lookups filter before sorting text dates and paging", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  const bundle = template(f, "bundle");
  const add = (id, fields, seq = 1) => f.add("bundle", "b" + id, {...bundle, id, catalog_id:"b" + id,
    is_prerelease:false, is_latest:false, created_at:"2026-03-01T01:00:00+02:00", ...fields}, seq);
  add(3, {});
  add(4, {is_latest:true, is_prerelease:true, created_at:"2026-03-01T00:00:00Z"});
  add(5, {});
  add(6, {availability:"unavailable", created_at:null, is_latest:true});
  add(7, {created_at:null, is_latest:true}, 2);
  const source = template(f, "source");
  f.add("source", "disabled", {...source, id:2, catalog_id:"disabled", enabled:false});
  f.add("source_metadata", "disabled", {...source.source_metadatum, id:2, source_fk:2});
  add(8, {source_fk:2, source_id:"disabled", created_at:null, is_latest:true});
  f.add("source", "other", {...source, id:3, catalog_id:"other", url:"https://example.test/other",
    source_metadatum:{owner_name:"other", repo_name:"repo"}});
  f.add("source_metadata", "other", {id:3, source_fk:3, owner_name:"other", repo_name:"repo"});
  for (let i = 10; i < 610; i++) add(i, {source_fk:3, source_id:"other", created_at:null, is_latest:true});
  const plans = queryPlans(f);
  for (const selector of [`source_metadatum:{owner_name:{_eq:"owner"},repo_name:{_eq:"repo"}}`,
    `url:{_in:["https://github.com/owner/repo","http://github.com/owner/repo/"]}`]) {
    for (const [filter, offset, id] of [["is_prerelease:{_eq:false}",0,3], ["is_prerelease:{_eq:true}",0,4],
      ["is_latest:{_eq:true}",0,4], ["is_prerelease:{_eq:false}",1,5], ['version:{_eq:"missing"}',0,null]]) {
      plans.length = f.queryLog.length = 0;
      const result = await f.graph(`query RegistryBundles { catalog_generation
        bundle(where:{source:{${selector}},${filter}},limit:1,offset:${offset},order_by:[{created_at:desc},{id:asc}]) {
          id patch_count description source { url source_metadatum { owner_name repo_name } }
        } }`);
      assert.equal(result.errors, undefined);
      assert.deepEqual(result.data.bundle.map(row => [row.id, row.source.source_metadatum.owner_name]),
        id == null ? [] : [[id, "owner"]]);
      assert.ok(f.queryLog.length <= 5, `single-source lookup used ${f.queryLog.length} queries`);
      assert.match(plans[0].join("\n"), /SEARCH r USING INDEX catalog_(source_fk|latest)_sparse .*<expr>=/);
    }
  }
});

test("Scoped date aliases share a request budget and reuse identical windows", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  f.sqlite.exec(`DELETE FROM catalog_records WHERE kind='bundle';
    WITH RECURSIVE n(i) AS (VALUES(1) UNION ALL SELECT i+1 FROM n WHERE i<16000)
    INSERT INTO catalog_records SELECT 'bundle','b'||i,1,NULL,
      json_object('id',i,'source_fk',1,'is_prerelease',0,'created_at','2026-01-01'),'test' FROM n`);
  const window = filter => `bundle(where:{source:{url:{_eq:"https://github.com/owner/repo"}} ${filter}},
    limit:1,order_by:[{created_at:desc},{id:asc}]){id}`;
  const same = await f.graph(`{a:${window("")} b:${window("")}}`);
  assert.deepEqual(same.data, {a:[{id:1}],b:[{id:1}]});
  const inverse = await f.graph(`{a:${window("_not:{is_prerelease:{_eq:true}}")}
    b:${window("is_prerelease:{_neq:true}")}}`);
  assert.deepEqual(inverse.data, same.data);
  const over = await f.graph(`{a:${window("")} b:${window("is_prerelease:{_eq:false}")}}`);
  assert.match(over.errors?.[0]?.message ?? "", /database budget/);
});

test("Opposite date orders scan the same filtered candidates only once", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  fanout(f, 80);
  f.sqlite.exec(`DELETE FROM catalog_records WHERE kind='bundle';
    WITH RECURSIVE n(i) AS (VALUES(1) UNION ALL SELECT i+1 FROM n WHERE i<16000)
    INSERT INTO catalog_records SELECT 'bundle','b'||i,1,NULL,
      json_object('id',i,'source_fk',1+(i-1)%80,'created_at',printf('%05d',i)),'test' FROM n`);
  const urls = Array.from({length:80}, (_, i) => `https://github.com/owner/repo${i}`);
  const page = direction => `bundle(where:{source:{url:{_in:${JSON.stringify(urls)}}}},
    limit:1,order_by:{created_at:${direction}}){id}`;
  const catalog = await new D1Catalog(f.env).initialize();
  const result = await runGraphQL(catalog, {query:`{a:${page("asc")} b:${page("desc")}}`});
  assert.equal(result.errors, undefined);
  assert.deepEqual(result.data.a.map(row => row.id), [1]);
  assert.deepEqual(result.data.b.map(row => row.id), [16000]);
  assert.equal(catalog.remainingBundleKeys, 14000);
  assert.equal(f.queryLog.length, 4); // Generation, one scan and two pages.
});

test("Sharing a bundle page preserves the first concurrent inventory filter error", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  const source = 'b:source(where:{url:{_regex:"("}}){id}';
  for (const kind of ["bundle", "release"]) {
    const page = `a:${kind}(where:{version:{_regex:"["}}){id}`;
    const alias = page.replace("a:", "c:");
    for (const roots of [[page,source], [source,page], [page,alias,source], [source,page,alias]]) {
      const result = await f.graph(`{${roots.join(" ")}}`);
      const first = roots[0] === source ? "b" : "a";
      assert.equal(result.data, null);
      assert.deepEqual(result.errors.map(error => error.path), [[first]]);
      assert.match(result.errors[0].message, first === "b" ? /unclosed group/ : /unclosed bracket/);
    }
  }
});

test("Inventory aliases prepare each order before sharing a selection", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  const slow = 'a:bundle(where:{version:{_regex:"["}},order_by:[{},{},{created_at:desc}]){id}';
  const other = 'b:source(where:{url:{_regex:"("}},order_by:[{id:asc},{}]){id}';
  const fast = 'c:release(where:{version:{_regex:"["}},order_by:{created_at:desc}){id}';
  for (const roots of [[slow, other, fast], [fast, other, slow]]) {
    const result = await f.graph(`{${roots.join(" ")}}`);
    assert.deepEqual(result.errors.map(error => error.path), [["c"]]);
    assert.match(result.errors[0].message, /unclosed bracket/);
  }
});

test("Wide logical date filters work alone and in either alias order", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  const variables = {xs:Array.from({length:1100}, () => ({id:{_is_null:false}}))};
  const wide = "a:bundle(where:{id:{_eq:1},_and:$xs},order_by:{created_at:desc}){id}";
  const short = "b:release(where:{id:{_eq:1,_is_null:false}},order_by:{created_at:desc}){id}";
  for (const roots of [[wide], [wide, short], [short, wide]]) {
    await t.test(roots.map(field => field[0]).join(","), async () => {
      const query = `query($xs:[bundle_bool_exp!]){${roots.join(" ")}}`;
      const body = JSON.stringify({query, variables});
      assert.ok(Buffer.byteLength(body) <= 32768);
      const response = await worker.fetch(new Request("https://api.test/graphql", {
        method:"POST", headers:{"Content-Type":"application/json"}, body
      }), f.env);
      const result = await response.json();
      assert.equal(response.status, 200, JSON.stringify(result.errors));
      assert.equal(result.errors, undefined);
      assert.deepEqual(result.data, Object.fromEntries(roots.map(field => [field[0], [{id:1}]])));
    });
  }
});

test("Scoped dates check expanded legacy count filters against the D1 statement limit", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  const prepare = f.env.DB.prepare;
  f.env.DB.prepare = sql => {
    const bytes = Buffer.byteLength(sql);
    assert.ok(bytes <= 100 * 1024, `SQL statement is ${bytes} bytes`);
    return prepare(sql);
  };
  const variables = {xs:Array.from({length:400}, () => ({patch_count:{_is_null:false}}))};
  const query = `query($xs:[bundle_bool_exp!]){
    bundle(where:{id:{_eq:1},_and:$xs},order_by:{created_at:desc},limit:1){id}}`;
  const body = JSON.stringify({query, variables});
  assert.ok(Buffer.byteLength(body) <= 32768);
  const response = await worker.fetch(new Request("https://api.test/graphql", {
    method:"POST", headers:{"Content-Type":"application/json"}, body
  }), f.env);
  const result = await response.json();
  assert.equal(response.status, 200, JSON.stringify(result.errors));
  assert.equal(result.errors, undefined);
  assert.deepEqual(result.data.bundle, [{id:1}]);
});

async function shallowFilterQuery(f, fields) {
  // More than 512 logical operators, but no group is more than 23 terms deep.
  const variables = {xs:Array.from({length:23}, () => ({_and:Array.from({length:23}, () => ({}))}))};
  const query = `query($xs:[bundle_bool_exp!]){${fields}}`;
  const body = JSON.stringify({query, variables});
  assert.ok(Buffer.byteLength(body) <= 32768);
  const response = await worker.fetch(new Request("https://api.test/graphql", {
    method:"POST", headers:{"Content-Type":"application/json"}, body
  }), f.env);
  assert.equal(response.status, 200);
  return response.json();
}

test("Shallow logical filters keep patch existence checks in SQL", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  const patch = template(f, "patch");
  for (let id = 3; id <= 5003; id++) f.add("patch", `visible-${id}`, {
    ...patch, id, catalog_id:`visible-${id}`, bundle_fk:1, bundle_id:f.old.bundle.id
  });
  const result = await shallowFilterQuery(f, "bundle(where:{id:{_eq:1},patches:{},_and:$xs},limit:1){id}");
  assert.equal(result.errors, undefined);
  assert.deepEqual(result.data.bundle, [{id:1}]);
});

test("Shallow logical filters preserve SQL offset charges", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  const fields = Array.from({length:11}, (_, i) =>
    `p${i}:bundle(where:{_and:$xs},order_by:{id:asc},limit:1,offset:${9990+i}){id}`);
  const result = await shallowFilterQuery(f, fields.join(" "));
  assert.deepEqual(result.errors?.map(error => error.path), [["p10"]]);
  assert.match(result.errors[0].message, /database budget/);
});

test("Scoped date aliases preserve nested directive error order", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  for (const selection of ["id @include(if:$x)", "... @skip(if:$x){id}", "...Details @include(if:$x)",
    "version id @skip(if:$x) @include(if:false)", "version id @include(if:false) @skip(if:$x)"]) {
    const slow = `a:bundle(where:{id:{_eq:1},_and:[{},{},{}]},order_by:{created_at:desc}){${selection}}`;
    const fast = `b:release(where:{id:{_eq:1}},order_by:{created_at:desc}){${selection}}`;
    for (const roots of [[slow, fast], [fast, slow]]) await t.test(`${selection}, ${roots[0][0]} first`, async () => {
      const fragment = selection.startsWith("...Details") ? "fragment Details on bundle {id}" : "";
      const query = `query($x:Boolean=true){${roots.join(" ")}}${fragment}`;
      const run = async plan => {
        const catalog = await new D1Catalog(f.env).initialize();
        if (!plan) catalog.graph = undefined;
        const result = await runGraphQL(catalog, {query, variables:{x:null}});
        return result.errors.map(error => error.toJSON());
      };
      const expected = await run(false);
      assert.deepEqual(expected.map(error => error.path), [["b", 0]]);
      assert.deepEqual(await run(true), expected);
    });
  }
  for (const directives of ["@skip(if:true) @include(if:$x)", "@include(if:$x) @skip(if:true)"]) {
    const query = `query($x:Boolean=true){bundle(where:{id:{_eq:1}},order_by:{created_at:desc}){id version ${directives}}}`;
    const result = await runGraphQL(await new D1Catalog(f.env).initialize(), {query, variables:{x:null}});
    assert.equal(result.errors, undefined);
    assert.equal(JSON.stringify(result.data), JSON.stringify({bundle:[{id:1}]}));
  }
});

test("Bundle aliases cannot skip patch hydration for an empty aggregate order", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  const patch = template(f, "patch");
  for (let id = 3; id <= 5001; id++) f.add("patch", `ordered-${id}`, {...patch, id, catalog_id:`ordered-${id}`});
  const plain = "a:bundle(order_by:{created_at:desc}){id}";
  assert.equal((await f.graph(`{${plain}}`)).errors, undefined);
  for (const order of ["null", "{}", "{count:null}"]) {
    const aggregate = `b:release(order_by:{created_at:desc,patches_aggregate:${order}}){id}`;
    for (const roots of [[plain, aggregate], [aggregate, plain]]) {
      await t.test(`${order}, ${roots[0][0]} first`, async () => {
        const result = await f.graph(`{${roots.join(" ")}}`);
        assert.deepEqual(result.errors?.map(error => error.path), [["b"]]);
        assert.match(result.errors[0].message, /catalog budget/);
      });
    }
  }
});

test("Invalid scoped date pages preserve relationship preparation before pagination errors", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  for (const invalid of ["offset:10001", "offset:-1", "limit:-1"]) {
    const related = `a:bundle(where:{id:{_eq:1},patches:{}},order_by:{created_at:desc},${invalid}){id}`;
    const plain = `b:release(where:{id:{_eq:2}},order_by:{created_at:desc},${invalid}){id}`;
    for (const roots of [[related, plain], [plain, related]]) {
      await t.test(`${invalid}, ${roots[0][0]} first`, async () => {
        const query = `{${roots.join(" ")}}`;
        const inventory = await new D1Catalog(f.env).initialize();
        inventory.graph = undefined;
        const expected = await runGraphQL(inventory, {query});
        assert.deepEqual(expected.errors.map(error => error.path), [["b"]]);
        const result = await runGraphQL(await new D1Catalog(f.env).initialize(), {query});
        assert.deepEqual(result.errors.map(error => error.toJSON()), expected.errors.map(error => error.toJSON()));
      });
    }
  }
});

test("Bundle aliases keep nonfinite aggregate operands separate from null", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  const page = (value, id = 1, offset = 0) => `bundle(where:{id:{_eq:${id}},
    source:{bundles_aggregate:{max:{arguments:id,predicate:{_lt:${value}}}}}},
    order_by:{created_at:desc},offset:${offset},limit:1){id}`;
  for (const roots of [["1e309", "null"], ["null", "1e309"], ["1e309", "-1e309"]]) {
    await t.test(roots.join(" then "), async () => {
      const result = await f.graph(`{a:${page(roots[0])} b:${page(roots[1])}}`);
      assert.equal(result.errors, undefined);
      const expected = value => value === "1e309" ? [{id:1}] : [];
      assert.deepEqual(result.data, {a:expected(roots[0]), b:expected(roots[1])});
    });
  }
  await t.test("distinct windows charge separately", async () => {
    const pages = Array.from({length:10}, (_, i) => `w${i}:${page("1e309", i+1, 10000)}`).join(" ");
    const result = await f.graph(`{${pages} extra:${page("null", 1, 10000)}}`);
    assert.match(result.errors?.[0]?.message ?? "", /database budget/);
    assert.deepEqual(result.errors[0].path, ["extra"]);
  });
});

test("Inventory date aliases evaluate an expensive filter only once per page", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  // One pass fits the request's regex budget, two independent passes do not.
  f.sqlite.exec(`DELETE FROM catalog_records WHERE kind='bundle';
    WITH RECURSIVE n(i) AS (VALUES(1) UNION ALL SELECT i+1 FROM n WHERE i<1500)
    INSERT INTO catalog_records SELECT 'bundle','b'||i,1,NULL,
      json_object('id',i,'catalog_id','b'||i,'source_fk',1,'source_id','s1',
        'description',printf('%0250d',i),'created_at','2026-01-01'),'test' FROM n`);
  await checkBundleAliases(f, t);
});

test("Aligned date aliases evaluate an expensive filter only once per page", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  const key = "generations/test.json";
  const document = JSON.parse(f.objects.get(key));
  document.patch_indexes_aligned = true;
  const columns = ["id", "legacy_id", "source_id", "created_at", "availability"];
  const rows = Array.from({length:1500}, (_, i) => ["b" + i, i + 1, "s1", "2026-01-01", "available"]);
  const descriptions = Object.fromEntries(rows.map(([id]) => [id, "0".repeat(250)]));
  for (const [name, data] of [["graphql-bundles.json", {columns, rows}],
                              ["graphql-bundle-descriptions.json", descriptions]]) {
    const body = JSON.stringify(data);
    const digest = createHash("sha256").update(body).digest("hex");
    document.manifest.files[name] = {bytes:Buffer.byteLength(body), sha256:digest};
    document.files[name] = digest;
    f.objects.set("objects/" + digest, body);
  }
  f.objects.set(key, JSON.stringify(document));
  await checkBundleAliases(f, t);
  assert.equal(f.queryLog.length, 12, "only the generation lookup needs D1 per request");
});

async function checkBundleAliases(f, t) {
  for (const order of ["[{created_at:desc},{id:asc}]", "{id:asc}", "[{source:{url:asc}},{id:asc}]"])
    await t.test(order, () => checkAliasSelection(f, order));
}

async function checkAliasSelection(f, order) {
  const page = (pattern, sort = order) => `(where:{source:{url:{_eq:"https://github.com/owner/repo"}},
    description:{_nregex:"${pattern}"}},order_by:${sort},offset:1,limit:1)`;
  const single = await f.graph(`{bundle${page("Z")}{id}}`);
  assert.deepEqual(single.data, {bundle:[{id:2}]});
  const different = await f.graph(`{a:bundle${page("Z")}{id} b:release${page("Y")}{id}}`);
  assert.match(different.errors?.[0]?.message ?? "", /Regex matching exceeds work budget/);
  const same = await f.graph(`{a:bundle${page("Z")}{id} b:release${page("Z")}{id source{id}}}`);
  assert.equal(same.errors, undefined);
  assert.deepEqual(same.data, {a:[{id:2}],b:[{id:2,source:{id:1}}]});
  const explicit = order.replace("desc", "desc_nulls_first").replace("asc", "asc_nulls_last");
  const equivalent = await f.graph(`{a:bundle${page("Z")}{id} b:release${page("Z", explicit)}{id source{id}}}`);
  assert.equal(equivalent.errors, undefined);
  assert.deepEqual(equivalent.data, same.data);
}

test("Scoped dates preserve shared inventory for mixed relationship queries", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  fanout(f, 100);
  const result = await f.graph(`{bundle(where:{id:{_eq:1}},order_by:{created_at:desc}){id}
    source(limit:100){id a:bundles(limit:1){id} b:bundles(limit:1,offset:1){id} c:bundles(limit:1,offset:2){id}}}`);
  assert.equal(result.errors, undefined);
  assert.deepEqual(result.data.bundle, [{id:1}]);
  assert.deepEqual(result.data.source, Array.from({length:100}, (_, i) => ({id:i+1,a:[{id:i+1}],b:[],c:[]})));
  assert.ok(f.queryLog.length <= 5);
});

test("Bundle planner leaves invalid argument coercion to GraphQL", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  for (const field of ["bundle", "release"]) {
    const query = `query($x:Int=1){${field}(where:{id:{_in:[$x]}}){id}
      valid:${field}(where:{id:{_eq:1}},order_by:{created_at:desc}){id}}`;
    const response = await worker.fetch(new Request("https://api.test/graphql", {
      method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify({query,variables:{x:null}})
    }), f.env);
    assert.equal(response.status, 200);
    const result = await response.json();
    assert.match(result.errors[0].message, /invalid value/i);
    assert.deepEqual(result.errors[0].path, [field]);
  }
});

test("Date preflight preserves root argument errors in GraphQL execution order", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  for (const [first, paths] of [
    ["source(where:{id:{_in:[$x]}})", ["earlier"]],
    ["source_by_pk(id:$x)", ["earlier", "later"]],
    ["source_by_pk(id:$x){id} earlier:source_by_pk(id:$x)", ["earlier", "later"]],
    ["source(limit:1)", ["later"]]
  ]) await t.test(first, async () => {
    const catalog = await new D1Catalog(f.env).initialize();
    const result = await runGraphQL(catalog, {query:`query($x:Int=1){earlier:${first}{id}
      later:bundle(where:{id:{_in:[$x]}},order_by:{created_at:desc}){id}}`, variables:{x:null}});
    assert.equal(result.data, null);
    assert.deepEqual(result.errors.map(error => error.path), paths.map(key => [key]));
    for (const error of result.errors) assert.match(error.message, /invalid value|must not be null/i);
  });
});

test("An unreachable invalid filter still preserves the nested date inventory plan", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  fanout(f, 100);
  const query = `query($x:Int=1,$id:Int!){
    source_by_pk(id:$id){bundles(where:{id:{_in:[$x]}},order_by:{created_at:desc}){id}}
    source(limit:100){a:bundles(limit:1){id} b:bundles(limit:1,offset:1){id} c:bundles(limit:1,offset:2){id}}
  }`;
  const run = async id => runGraphQL(await new D1Catalog(f.env).initialize(), {query,variables:{id,x:null}});
  const result = await run(101);
  assert.equal(result.errors, undefined);
  assert.equal(result.data.source_by_pk, null);
  assert.deepEqual(JSON.parse(JSON.stringify(result.data.source)),
    Array.from({length:100}, (_, i) => ({a:[{id:i+1}],b:[],c:[]})));
  assert.ok(f.queryLog.length < 10);
  const reached = await run(1);
  assert.deepEqual(reached.errors.map(error => error.path), [["source_by_pk","bundles"]]);
  assert.match(reached.errors[0].message, /invalid value/i);
});

test("Date planning preserves nested and directive errors from GraphQL", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  for (const [name, query] of [
    ["nullable sibling", `query($x:Int=1){earlier:source_by_pk(id:1){bundles(where:{id:{_in:[$x]}}){id}}
      later:bundle(where:{id:{_in:[$x]}},order_by:{created_at:desc}){id}}`],
    ["directive", `query($x:Boolean=true){bundle(where:{is_latest:{_in:[$x]}},order_by:{created_at:desc})
      @include(if:$x){id}}`]
  ]) await t.test(name, async () => {
    const run = async plan => {
      const catalog = await new D1Catalog(f.env).initialize();
      if (!plan) catalog.graph = undefined;
      const result = await runGraphQL(catalog, {query,variables:{x:null}});
      return result.errors.map(error => error.toJSON());
    };
    const expected = await run(false);
    assert.equal(expected.length, name === "directive" ? 1 : 2);
    assert.deepEqual(await run(true), expected);
  });
});

test("A date budget error does not replace synchronous root coercion errors", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  const pages = Array.from({length:11}, (_, i) => `w${i}:bundle(where:{id:{_eq:${i+1}}},
    order_by:{created_at:desc},offset:10000,limit:1){id}`).join(" ");
  const directive = await runGraphQL(await new D1Catalog(f.env).initialize(), {
    query:`query($x:Boolean=true){${pages} source @include(if:$x){id}}`, variables:{x:null}
  });
  assert.match(directive.errors?.[0]?.message ?? "", /must not be null/i);
  for (const [last, path] of [["", "w10"], ["last:source(where:{id:{_in:[$x]}}){id}", "last"]]) {
    const catalog = await new D1Catalog(f.env).initialize();
    const result = await runGraphQL(catalog, {query:`query($x:Int=1){first:source_by_pk(id:$x){id} ${pages} ${last}}`,
      variables:{x:null}});
    assert.deepEqual(result.errors.map(error => error.path), [["first"], [path]]);
    assert.match(result.errors[1].message, last ? /invalid value/i : /database budget/);
    assert.equal(catalog.bundleDateOrders.size, 0);
  }
});

test("Date window charging preserves GraphQL argument errors at the offset limit", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  const args = "order_by:{created_at:desc},offset:10000,limit:1";
  const pages = Array.from({length:10}, (_, i) => `w${i}:bundle(where:{id:{_eq:${i+1}}},${args}){id}`).join(" ");
  for (const field of ["bundle", "release"]) {
    const query = `query($x:Int=11){${pages} last:${field}(where:{id:{_in:[$x]}},${args}){id}}`;
    for (const [name, variables, error] of [["invalid", {x:null}, /invalid value/i], ["valid", {}, /database budget/]]) {
      await t.test(`${field} ${name}`, async () => {
        const response = await worker.fetch(new Request("https://api.test/graphql", {
          method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify({query, variables})
        }), f.env);
        assert.equal(response.status, 200);
        const result = await response.json();
        assert.match(result.errors?.[0]?.message ?? "", error);
        assert.deepEqual(result.errors[0].path, ["last"]);
      });
    }
  }
});

test("Release shares scoped date lookups and offset charges with bundle", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  const page = (kind, offset) => `${kind}(where:{id:{_eq:1}},offset:${offset},limit:1,order_by:{created_at:desc}){id}`;
  const windows = Array.from({length:11}, (_, i) => `w${i}:${page(i ? "bundle" : "release",9990+i)}`);
  const over = await f.graph(`{${windows.join(" ")}}`);
  assert.match(over.errors?.[0]?.message ?? "", /database budget/);
  const mixed = await f.graph(`{${windows.join(" ")} source(limit:1){bundles(limit:1){id}}}`);
  assert.match(mixed.errors?.[0]?.message ?? "", /database budget/);
  f.queryLog.length = 0;
  const same = await f.graph(`{a:${page("bundle",0)} b:${page("release",0)}}`);
  assert.deepEqual(same.data, {a:[{id:1}],b:[{id:1}]});
  assert.equal(f.queryLog.length, 3);
});

test("Many scoped date lookups can use a single shared inventory", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  fanout(f, 100);
  const pages = Array.from({length:100}, (_, i) =>
    `w${i}:bundle(where:{id:{_eq:${i+1}}},limit:1,order_by:{created_at:desc}){source{id}}`);
  const result = await f.graph(`{${pages.join(" ")}}`);
  assert.equal(result.errors, undefined);
  assert.deepEqual(Object.values(result.data).map(([row]) => row.source.id),
    Array.from({length:100}, (_, i) => i + 1));
  assert.ok(f.queryLog.length <= 5);
});

test("Distinct date aliases share inventory even without a source projection", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  fanout(f, 100);
  const pages = Array.from({length:100}, (_, i) =>
    `w${i}:bundle(where:{id:{_eq:${i+1}}},limit:1,order_by:{created_at:desc}){id}`);
  const result = await f.graph(`{${pages.join(" ")}}`);
  assert.equal(result.errors, undefined);
  assert.deepEqual(Object.values(result.data).map(([row]) => row.id),
    Array.from({length:100}, (_, i) => i + 1));
  assert.ok(f.queryLog.length <= 5, `distinct lookups used ${f.queryLog.length} queries`);
});

test("Repeated date aliases plan the shared page instead of reading the inventory", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  fanout(f, 100);
  const catalog = await new D1Catalog(f.env).initialize();
  const pages = Array.from({length:100}, (_, i) =>
    `w${i}:${i % 2 ? "bundle" : "release"}(where:{id:{_eq:1}},limit:1,order_by:{created_at:desc}){source{id}}`);
  const result = await runGraphQL(catalog, {query:`{${pages.join(" ")}}`});
  assert.equal(result.errors, undefined);
  assert.deepEqual(Object.values(result.data).map(([row]) => row.source.id), Array(100).fill(1));
  assert.equal(catalog.bundleDateOrders.size, 1);
  assert.equal(f.queryLog.length, 4); // Generation, matching keys, page and source.
});

test("Repeated date aliases decode each bundle body once", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  f.sqlite.exec(`DELETE FROM catalog_records WHERE kind='bundle';
    WITH RECURSIVE n(i) AS (VALUES(1) UNION ALL SELECT i+1 FROM n WHERE i<80)
    INSERT INTO catalog_records SELECT 'bundle','b'||i,1,NULL,
      json_object('id',i,'source_fk',1,'created_at',printf('%03d',i)),'test' FROM n`);
  const prepare = f.env.DB.prepare;
  let bodies = 0;
  f.env.DB.prepare = sql => {
    const stmt = prepare(sql), all = stmt.all;
    if (sql.includes("FROM json_each(?) page")) stmt.all = async () => {
      const result = await all();
      for (const item of result.results) {
        const data = item.data;
        Object.defineProperty(item, "data", {get() { bodies++; return data; }});
      }
      return result;
    };
    return stmt;
  };
  const pages = Array.from({length:100}, (_, i) => `w${i}:bundle(
    where:{source:{url:{_eq:"https://github.com/owner/repo"}}},limit:80,
    order_by:{created_at:asc}){id}`);
  const result = await f.graph(`{${pages.join(" ")}}`);
  assert.equal(result.errors, undefined);
  assert.equal(Object.keys(result.data).length, 100);
  const ids = Array.from({length:80}, (_, i) => i + 1);
  for (const page of Object.values(result.data)) assert.deepEqual(page.map(row => row.id), ids);
  assert.equal(f.queryLog.length, 3);
  assert.equal(bodies, 80);
});

test("An empty distinct list reuses the same scoped date offset window", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  const catalog = await new D1Catalog(f.env).initialize();
  const page = (id, extra = "") => `bundle(where:{id:{_eq:${id}}},order_by:{created_at:desc},
    offset:10000,limit:1${extra}){id}`;
  const windows = Array.from({length:10}, (_, i) => `w${i}:${page(i + 1)}`);
  const result = await runGraphQL(catalog, {query:`{${windows.join(" ")} again:${page(1, ",distinct_on:[]")}}`});
  assert.equal(result.errors, undefined);
  assert.deepEqual(result.data.again, []);
  assert.equal(catalog.scannedOffsetRows, 100000);
  const over = await runGraphQL(catalog, {query:`{${page(11)}}`});
  assert.match(over.errors?.[0]?.message ?? "", /database budget/);
});

test("Date windows share the offset budget across equivalent inventory filters and orders", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  const page = (where, order) => `release(where:{${where}},offset:10000,limit:1,order_by:${order}){id}`;
  const id = i => `id:{_eq:${i}}`;
  const windows = Array.from({length:10}, (_, i) => `w${i}:${page(id(i + 1), "{created_at:desc}")}`).join(" ");
  for (const [name, variant] of [
    ["null order", i => page(id(i), "{created_at:desc,version:null}")],
    ["wrapped where", i => page(`_and:[{${id(i)}}]`, "{created_at:desc}")],
    ["mixed fallback", i => page(`_and:[{_and:{${id(i)}}}]`, "[{}, {created_at:desc}, {id:null}]")]
  ]) await t.test(name, async () => {
    const same = await f.graph(`{${windows} again:${variant(1)}}`);
    assert.equal(same.errors, undefined);
    assert.deepEqual(same.data.again, []);
    const over = await f.graph(`{${windows} extra:${variant(11)}}`);
    assert.match(over.errors?.[0]?.message ?? "", /database budget/);
    assert.deepEqual(over.errors[0].path, ["extra"]);
  });
});

test("Nested logical wrappers reuse date windows without merging different sources", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  const source = `url:{_eq:"https://github.com/owner/repo"}`;
  const page = (field, id, filter, offset = 10000) => `${field}(where:{id:{_eq:${id}},source:{${filter}}},
    order_by:{created_at:desc},offset:${offset},limit:1){id}`;
  const windows = Array.from({length:10}, (_, i) => `w${i}:${page("bundle", i + 1, source)}`).join(" ");
  for (const [name, other] of [["scoped", ""], ["inventory", "source(limit:1){id}"]]) {
    await t.test(name, async () => {
      const same = await f.graph(`{${windows} again:${page("release", 1, `_and:[{_or:{${source}}}]`)} ${other}}`);
      assert.equal(same.errors, undefined);
      assert.deepEqual(same.data.again, []);
      const over = await f.graph(`{${windows} extra:${page("release", 1, `_and:{url:{_eq:"other"}}`)} ${other}}`);
      assert.match(over.errors?.[0]?.message ?? "", /database budget/);
      assert.deepEqual(over.errors[0].path, ["extra"]);
    });
  }
  const catalog = await new D1Catalog(f.env).initialize();
  const result = await runGraphQL(catalog, {query:`{a:${page("bundle", 1, source, 0)}
    b:${page("release", 1, `_and:{${source}}`, 0)} c:${page("release", 1, `_not:{_or:{${source}}}`, 0)}}`});
  assert.equal(result.errors, undefined);
  assert.deepEqual([result.data.a, result.data.b, result.data.c].map(rows => rows.map(row => row.id)), [[1],[1],[]]);
  assert.equal(catalog.bundleDateOrders.size, 2);
});

test("Date windows ignore null predicates but preserve null comparisons", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  const page = (id, source) => `bundle(where:{id:{_eq:${id}},source:{${source}}},
    order_by:{created_at:desc},offset:10000,limit:1){id}`;
  const url = `url:{_eq:"https://github.com/owner/repo"}`;
  const windows = Array.from({length:10}, (_, i) => `w${i}:${page(i + 1, url)}`).join(" ");
  for (const [plan, sibling] of [["scoped", ""], ["inventory", "source(limit:1){id}"]]) {
    await t.test(plan, async () => {
      const duplicate = page(1, `_and:[{${url},enabled:null}],repo:null,_not:null`);
      const same = await f.graph(`{${windows} again:${duplicate} ${sibling}}`);
      assert.equal(same.errors, undefined);
      assert.deepEqual(same.data.again, []);
      const different = page(1, `${url},repo:{_eq:null}`);
      const over = await f.graph(`{${windows} extra:${different} ${sibling}}`);
      assert.match(over.errors?.[0]?.message ?? "", /database budget/);
    });
  }
  const result = await f.graph(`{a:bundle(where:{id:{_eq:1},source:{repo:null}},order_by:{created_at:asc}){id}
    b:release(where:{id:{_eq:1},source:{repo:{_eq:null}}},order_by:{created_at:asc}){id}}`);
  assert.deepEqual(result.data, {a:[{id:1}], b:[]});
});

test("Date windows omit empty scalar comparisons but keep relationship existence", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  const page = (kind, id, extra = "", offset = 10000) => `${kind}(where:{id:{_eq:${id}} ${extra}},
    order_by:{created_at:desc},offset:${offset},limit:1){id}`;
  const windows = Array.from({length:10}, (_, i) => `w${i}:${page("bundle", i + 1)}`).join(" ");
  for (const [plan, sibling] of [["scoped", ""], ["inventory", "source(limit:1){id}"]]) {
    await t.test(plan, async () => {
      const same = await f.graph(`{${windows} again:${page("release", 1, "version:{_is_null:null}")}
        empty:${page("bundle", 1, "version:{}")} ${sibling}}`);
      assert.equal(same.errors, undefined);
      assert.deepEqual(same.data.again, []);
      assert.deepEqual(same.data.empty, []);
      for (const extra of ["patches:{}", "version:{_is_null:false}", "_not:{}", "_or:[]"]) {
        const over = await f.graph(`{${windows} extra:${page("release", 1, extra)} ${sibling}}`);
        assert.match(over.errors?.[0]?.message ?? "", /database budget/, extra);
        assert.deepEqual(over.errors[0].path, ["extra"]);
      }
    });
  }
  f.sqlite.exec("DELETE FROM catalog_records WHERE kind='patch'");
  const catalog = await new D1Catalog(f.env).initialize();
  const result = await runGraphQL(catalog, {query:`{original:${page("bundle", 1, "", 0)}
    empty:${page("release", 1, "version:{}", 0)}
    exists:${page("bundle", 1, "patches:{name:{_is_null:null}}", 0)}
    sameExists:${page("release", 1, "patches:{}", 0)}}`});
  assert.equal(result.errors, undefined);
  assert.deepEqual(JSON.parse(JSON.stringify(result.data)), {original:[{id:1}], empty:[{id:1}], exists:[], sameExists:[]});
  assert.equal(catalog.bundleDateOrders.size, 2);
});

test("Date aliases share no-op predicates and default null placement", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  const page = (i, extra, sort) => `bundle(where:{id:{_eq:${i}},${extra}},
    order_by:{created_at:${sort}},offset:10000,limit:1){id}`;
  for (const [sort, same, different] of [["asc", "asc_nulls_last", "asc_nulls_first"],
    ["desc", "desc_nulls_first", "desc_nulls_last"]]) {
    const windows = Array.from({length:10}, (_, i) => `w${i}:${page(i + 1, "", sort)}`).join(" ");
    for (const extra of ["_and:[]", "_and:[{version:{_is_null:null}}]", "_or:[{}]", "patches_aggregate:{}", ""]) {
      await t.test(`${sort} ${extra || same}`, async () => {
        for (const sibling of ["", "source(limit:1){id}"]) {
          const result = await f.graph(`{${windows} again:${page(1, extra, extra ? sort : same)} ${sibling}}`);
          assert.equal(result.errors, undefined);
          assert.deepEqual(result.data.again, []);
        }
      });
    }
    const over = await f.graph(`{${windows} extra:${page(1, "", different)}}`);
    assert.match(over.errors?.[0]?.message ?? "", /database budget/);
    assert.deepEqual(over.errors[0].path, ["extra"]);
  }
});

test("Date windows ignore empty exclusions and repeated sort columns", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  const page = (i, extra = "", order = "{created_at:desc}", offset = 10000) =>
    `bundle(where:{id:{_eq:${i}},${extra}},order_by:${order},offset:${offset},limit:1){id}`;
  const windows = Array.from({length:10}, (_, i) => `w${i}:${page(i + 1)}`).join(" ");
  for (const [plan, sibling] of [["scoped", ""], ["inventory", "source(limit:1){id}"]]) {
    for (const [name, again] of [
      ["empty exclusion", page(1, "version:{_nin:[]}")],
      ["repeated sort", page(1, "", "[{created_at:desc},{created_at:asc}]")],
      ["mixed comparison", page(1).replace("_eq:1", "_eq:1,_nin:[]")]
    ]) await t.test(`${plan} ${name}`, async () => {
      const result = await f.graph(`{${windows} again:${again} ${sibling}}`);
      assert.equal(result.errors, undefined);
      assert.deepEqual(result.data.again, []);
    });
    await t.test(`${plan} different windows`, async () => {
      for (const extra of [page(1, "version:{_in:[]}"), page(1, "version:{_nin:null}"),
        page(1, "version:{_nin:[\"other\"]}"), page(1, "", "[{created_at:asc},{created_at:desc}]"),
        page(1, "", "[{created_at:desc},{id:asc},{created_at:asc}]")]) {
        const result = await f.graph(`{${windows} extra:${extra} ${sibling}}`);
        assert.match(result.errors?.[0]?.message ?? "", /database budget/);
        assert.deepEqual(result.errors[0].path, ["extra"]);
      }
    });
  }
  const catalog = await new D1Catalog(f.env).initialize();
  const result = await runGraphQL(catalog, {query:`{a:${page(1, "", undefined, 0)}
    b:${page(1, "version:{_nin:[]}", "[{created_at:desc},{created_at:asc}]", 0)}
    c:${page(1, "version:{_in:[]}", undefined, 0)} d:${page(1, "version:{_nin:null}", undefined, 0)}}`});
  assert.equal(result.errors, undefined);
  assert.deepEqual(Object.values(result.data).map(rows => rows.map(row => row.id)), [[1],[1],[],[]]);
  assert.equal(catalog.bundleDateOrders.size, 3);
});

test("Date window membership uses sets without merging different filters", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  for (const op of ["_in", "_nin"]) {
    const page = (i, ids) => `bundle(where:{id:{_eq:${i},${op}:${ids}}},order_by:{created_at:desc},offset:10000,limit:1){id}`;
    const pages = Array.from({length:10}, (_, i) => `w${i}:${page(i + 1, "[1,2]")}`).join(" ");
    for (const [plan, sibling] of [["scoped", ""], ["inventory", "source(limit:1){id}"]]) {
      await t.test(`${op} ${plan}`, async () => {
        const same = await f.graph(`{${pages} last:${page(1, "[2,1,2]")} ${sibling}}`);
        assert.equal(same.errors, undefined);
        const extra = await f.graph(`{${pages} last:${page(1, "[2,3]")} ${sibling}}`);
        assert.match(extra.errors?.[0]?.message ?? "", /database budget/);
        assert.deepEqual(extra.errors[0].path, ["last"]);
      });
    }
  }
});

test("Date windows normalize aggregate predicates and child filters", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  const page = (kind, i, count) => `${kind}(where:{id:{_eq:${i}},patches_aggregate:{count:{${count}}}},
    order_by:{created_at:desc},offset:10000,limit:1){id}`;
  const pred = "predicate:{_in:[0,1]}";
  for (const [name, original, same, different] of [
    ["membership", pred, "predicate:{_in:[1,0,1]}", "predicate:{_in:[0,2]}"],
    ["filter", `filter:{id:{_in:[1,2]}},${pred}`, `${pred},filter:{_and:[{id:{_in:[2,1,2]}}]}`,
      `${pred},filter:{id:{_in:[2,3]}}`],
    ["nested aggregate", `filter:{patch_packages_aggregate:{sum:{arguments:patch_fk,${pred}}}},${pred}`,
      `${pred},filter:{patch_packages_aggregate:{sum:{predicate:{_in:[1,0]},arguments:patch_fk}}}`,
      `${pred},filter:{patch_packages_aggregate:{sum:{arguments:package_fk,${pred}}}}`],
    ["columns", `arguments:[id,name],distinct:true,${pred}`, `${pred},distinct:true,arguments:[name,id,id]`,
      `${pred},arguments:[name,id],distinct:false`],
    ["defaults", pred, `${pred},filter:{},arguments:[],distinct:false`, `${pred},arguments:[name]`]
  ]) await t.test(name, async () => {
    const pages = Array.from({length:10}, (_, i) => `w${i}:${page("bundle", i+1, original)}`).join(" ");
    const result = await f.graph(`{${pages} again:${page("release", 1, same)}}`);
    assert.equal(result.errors, undefined);
    const over = await f.graph(`{${pages} extra:${page("release", 1, different)}}`);
    assert.match(over.errors?.[0]?.message ?? "", /database budget/);
    assert.deepEqual(over.errors[0].path, ["extra"]);
  });
});

test("Date windows ignore distinct only for idempotent aggregate operations", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  for (const op of ["min", "max", "bool_or", "bool_and", "sum", "avg"]) await t.test(op, async () => {
    const args = op.startsWith("bool") ? "arguments:hidden,predicate:{_eq:false}" : "arguments:bundle_fk,predicate:{_gt:0}";
    const page = (id, distinct) => `bundle(where:{id:{_eq:${id}},patches_aggregate:{${op}:{${args},distinct:${distinct}}}},
      order_by:{created_at:desc},offset:10000,limit:1){id}`;
    const pages = Array.from({length:10}, (_, i) => `w${i}:${page(i+1,false)}`).join(" ");
    const result = await f.graph(`{${pages} again:${page(1,true)}}`);
    if (op === "sum" || op === "avg") assert.match(result.errors?.[0]?.message ?? "", /database budget/);
    else assert.equal(result.errors, undefined);
  });
});

test("Date windows share unordered conditions but keep logical and relationship boundaries", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  const a = `version:{_neq:"x"}`, b = "is_prerelease:{_eq:false}";
  const page = (i, filter, distinct = "") => `bundle(where:{id:{_eq:${i}},${filter}},
    order_by:{created_at:desc},offset:10000,limit:1,${distinct}){id}`;
  for (const [name, filter, same, different, cols, reordered, changed] of [
    ["conjunction", `${a},${b}`, `_and:[{${b}},{${a}},{${b}}]`, `_or:[{${a}},{${b}}]`],
    ["disjunction", `_or:[{${a}},{${b}}]`, `_or:[{${b}},{${a}},{${b}}]`, `_or:[{${a}}]`],
    ["singleton", a, `_and:{version:{_nin:["x","x"]}}`, `version:{_in:["x"]}`],
    ["negation", a, `_not:{version:{_eq:"x"}}`, `_not:{version:{_neq:"x"}}`],
    ["negated disjunction", `${a},${b}`, `_not:{_or:[{version:{_eq:"x"}},{is_prerelease:{_neq:false}}]}`,
      `_not:{_and:[{version:{_eq:"x"}},{is_prerelease:{_neq:false}}]}`],
    ["negative membership", `source_fk:{_nin:[2,3]}`, `_not:{source_fk:{_in:[3,2]}}`, `_not:{source_fk:{_nin:[2,3]}}`],
    ["negated null test", `version:{_is_null:false}`, `_not:{version:{_is_null:true}}`, `version:{_is_null:true}`],
    ["negated range", `source_fk:{_gte:2}`, `_not:{source_fk:{_lt:2}}`, `_not:{source_fk:{_lte:2}}`],
    ["negated pattern", `version:{_nilike:"x%"}`, `_not:{version:{_ilike:"x%"}}`, `_not:{version:{_like:"x%"}}`],
    ["negated existence", `_not:{patches:{id:{_eq:2}}}`, `_not:{patches:{_not:{id:{_neq:2}}}}`, `patches:{id:{_neq:2}}`],
    ["relations", "patches:{id:{_eq:1},hidden:{_eq:false}}", "patches:{_and:[{hidden:{_eq:false}},{id:{_eq:1}}]}",
      "_and:[{patches:{id:{_eq:1}}},{patches:{hidden:{_eq:false}}}]"],
    ["distinct columns", "", "", "", "distinct_on:[id,version]", "distinct_on:[version,id,id]", "distinct_on:[version]"]
  ]) await t.test(name, async () => {
    const pages = Array.from({length:10}, (_, i) => `w${i}:${page(i+1,filter,cols)}`).join(" ");
    for (const sibling of ["", "source(limit:1){id}"]) {
      const result = await f.graph(`{${pages} again:${page(1,same,reordered)} ${sibling}}`);
      assert.equal(result.errors, undefined);
      const over = await f.graph(`{${pages} extra:${page(1,different,changed)} ${sibling}}`);
      assert.match(over.errors?.[0]?.message ?? "", /database budget/);
      assert.deepEqual(over.errors[0].path, ["extra"]);
    }
  });
});

test("Date budget counts inventory sorts without changing their ordering", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  const catalog = await new D1Catalog(f.env).initialize();
  const result = await runGraphQL(catalog, {query:`{
    a:bundle(order_by:[{created_at:desc},{version:asc}],offset:1,limit:1){id}
    b:release(order_by:[{created_at:desc},{version:desc}],offset:1,limit:1){id}
    c:bundle(where:{_or:[{id:{_eq:1}},{id:{_eq:2}}]},order_by:{created_at:desc},offset:1){id}
  }`});
  assert.equal(result.errors, undefined);
  assert.equal(catalog.bundleDateOrders.size, 0);
  assert.equal(catalog.scannedOffsetRows, 3);
  assert.deepEqual([result.data.a, result.data.b, result.data.c].map(rows => rows.map(row => row.id)),
    [[2], [1], [2]]);
});

test("An empty distinct list also reuses a historical image fallback window", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  const catalog = await new D1Catalog(f.env).initialize();
  const page = "where:{icon_url:{_is_null:true}},offset:60000,limit:1";
  const result = await runGraphQL(catalog, {query:`{a:historical_bundles(${page}){id}
    b:historical_bundles(${page},distinct_on:[]){id}}`});
  assert.equal(result.errors, undefined);
  assert.deepEqual({...result.data}, {a:[], b:[]});
  assert.equal(catalog.scannedOffsetRows, 60000);
});

test("Empty scoped date pages charge once per distinct offset window", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  const catalog = await new D1Catalog(f.env).initialize();
  catalog.scannedOffsetRows = 99998;
  const window = n => `bundle(where:{id:{_eq:1}},offset:${n},limit:1,order_by:{created_at:desc}){id}`;
  const same = await runGraphQL(catalog,{query:`{a:${window(2)} b:${window(2)}}`});
  assert.deepEqual({...same.data}, {a:[], b:[]});
  assert.equal(catalog.scannedOffsetRows, 100000);
  const over = await runGraphQL(catalog,{query:`{c:${window(1)}}`});
  assert.match(over.errors?.[0]?.message ?? "", /database budget/);
});

test("Scoped exact versions preserve text order even when offsets reverse instant order", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  const bundle = template(f,"bundle");
  for (const [id,date] of [[3,"2026-03-01T01:00:00+02:00"],[4,"2026-03-01T00:00:00Z"]])
    f.add("bundle","b" + id,{...bundle,id,version:"exact",created_at:date,is_prerelease:false});
  const result = await f.graph(`{bundle(where:{source:{url:{_eq:"https://github.com/owner/repo"}},
    version:{_eq:"exact"},is_prerelease:{_eq:false}},order_by:[{created_at:desc},{id:asc}]){id}}`);
  assert.deepEqual(result.data?.bundle,[{id:3},{id:4}]);
});

test("RegistryBundles by ID does not scan unrelated releases for date order", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  for (let id = 3; id < 405; id++)
    f.add("bundle", "b" + id, {id, catalog_id:"b" + id, source_fk:1, source_id:"s1"});
  const plans = queryPlans(f);
  const result = await f.graph(`{bundle(where:{id:{_eq:1}},limit:1,order_by:[{created_at:desc},{id:asc}]){id}}`);
  assert.deepEqual(result.data?.bundle, [{id:1}]);
  assert.ok(f.queryLog.length <= 3, `ID lookup used ${f.queryLog.length} queries`);
  assert.match(plans[0].join("\n"), /SEARCH r USING INDEX catalog_numeric_id .*<expr>=/);
});

test("RegistryBundles keeps aligned source lookups on the published index", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  const key = "generations/test.json";
  f.objects.set(key, JSON.stringify({...JSON.parse(f.objects.get(key)), patch_indexes_aligned:true}));
  const result = await f.graph(`{bundle(where:{source:{url:{_eq:"https://github.com/owner/repo"}},
    is_latest:{_eq:true}},order_by:[{created_at:desc},{id:asc}],limit:1){id}}`);
  assert.deepEqual(result.data?.bundle, [{id:1}]);
  assert.equal(f.queryLog.length, 1, "only the generation lookup needs D1");
});

async function queriesFor(f, path) {
  const before = f.queryLog.length;
  const result = await f.request(path);
  return {result, queries: f.queryLog.length - before};
}

test("D1 collection hydration batches source rows instead of querying each bundle", async () => {
  const f = d1Fixture();
  try {
    fanout(f, 60);
    const {result, queries} = await queriesFor(f, "/bundles?limit=60");
    assert.equal(result.data.length, 60);
    assert.ok(result.data.every(row => row.source?.url));
    assert.ok(queries <= 8, "expected batched hydration, used " + queries + " queries");
  } finally { f.sqlite.close(); }
});

test("D1 patch pages batch bundle and source hydration", async () => {
  const f = d1Fixture();
  try {
    const bundles = fanout(f, 40);
    const base = JSON.parse(f.old.bodies["patches/00000.json"])[0];
    for (let i = 0; i < 40; i++) {
      const id = "0".repeat(20) + i.toString(16).padStart(4, "0");
      f.add("patch", id, {...base, id: i + 1, catalog_id: id, bundle_fk: i + 1,
        bundle_id: bundles[i], name: "Patch " + i, description: "Patch " + i,
        metadata_status: "verified", hidden: false, loader_excluded: false,
        packages: [{name: "com.video", versions: ["1.0"]}]});
    }
    const {result, queries} = await queriesFor(f, "/patches?include_unverified=true&limit=40");
    assert.equal(result.data.length, 40);
    assert.ok(result.data.every(row => row.bundle?.source?.url));
    assert.ok(queries <= 9, "expected batched hydration, used " + queries + " queries");
  } finally { f.sqlite.close(); }
});

test("GraphQL singular relationships share one batch per request", async () => {
  const f = d1Fixture();
  try {
    fanout(f, 60);
    const before = f.queryLog.length;
    const graph = await f.graph("{bundle(limit:100){id icon_url owner_avatar_url source{id url}}}");
    const queries = f.queryLog.length - before;
    assert.equal(graph.data.bundle.length, 60);
    assert.deepEqual(new Set(graph.data.bundle.map(row => row.source?.id)),
      new Set(Array.from({length: 60}, (_, i) => i + 1)));
    for (const row of graph.data.bundle)
      assert.equal(row.icon_url, "https://example.test/avatar" + (row.id - 1) + ".png");
    assert.ok(queries <= 5, "expected one relationship batch, used " + queries + " queries");
  } finally { f.sqlite.close(); }
});

test("D1 imports reuse complete bundle rows without R2 detail reads", async () => {
  const f = d1Fixture();
  try {
    for (const path of ["/api/v3/bundle?source_url=https://github.com/owner/repo&version=v1",
      "/api/v1/bundle/1", "/api/v1/bundle/owner/repo/v1"]) await f.request(path);
    assert.ok(f.reads.every(key => key === "generations/test.json"), JSON.stringify(f.reads));
  } finally { f.sqlite.close(); }
});

test("D1 app bundle pages batch bundle and source hydration", async () => {
  const f = d1Fixture();
  try {
    const bundles = fanout(f, 40);
    f.add("app", "com.fanout", {package_name: "com.fanout", app_name: "Fanout",
      icon_url: null, metadata_source: null, bundles: bundles.map(bundleId => ({
        bundle_id: bundleId, patch_count: 1, versions: ["1.0"], unrestricted: false
      }))});
    const {result, queries} = await queriesFor(f,
      "/apps/com.fanout/bundles?include_unverified=true&limit=40");
    assert.equal(result.data.length, 40);
    assert.ok(result.data.every(row => row.source?.url && row.app_compatibility));
    assert.ok(queries <= 9, "expected batched hydration, used " + queries + " queries");
  } finally { f.sqlite.close(); }
});
