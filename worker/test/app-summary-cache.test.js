import assert from "node:assert/strict";
import test from "node:test";
import worker from "../src/index.js";
import {d1Fixture} from "./d1-fixture.js";

test("public app pages share only the same generation and selectors", async () => {
  const f = d1Fixture();
  const key = "generations/test.json";
  const doc = JSON.parse(f.objects.get(key));
  doc.patch_indexes_aligned = true;
  f.objects.set(key, JSON.stringify(doc));
  const add = (name, seq = 1) => f.add("app", "com." + name, {
    package_name:"com." + name, app_name:name, icon_url:null, metadata_source:null,
    bundles:[{bundle_id:f.old.bundle.id, patch_count:1, versions:["1"], unrestricted:false}]
  }, seq);
  add("alpha"); add("beta");
  const page = async (search, headers = {}) => {
    const response = await worker.fetch(new Request("https://api.test/apps?" + search, {headers}),
      f.env, {waitUntil() {}});
    assert.equal(response.status, 200);
    return response.json();
  };
  const scans = () => f.queryLog.filter(sql => sql.includes("WITH links AS")).length;
  try {
    assert.equal((await page("limit=1")).data[0].app_name, "alpha");
    assert.equal((await page("limit=1&offset=1")).data[0].app_name, "beta");
    assert.equal((await page("sort=app_name&order=desc")).data[0].app_name, "beta");
    assert.equal(scans(), 1);
    assert.equal((await page("limit=1", {Cookie:"private=1"})).total, 2);
    assert.equal(scans(), 2);
    assert.equal((await page("limit=1", {Authorization:"Bearer fixture"})).total, 2);
    assert.equal(scans(), 3);
    assert.equal((await page("limit=1", {Origin:f.env.CORS_ORIGINS})).total, 2);
    assert.equal(scans(), 4);
    assert.equal((await page("app_version=2")).total, 0);
    assert.equal((await page("q=alpha")).total, 1);
    assert.equal((await page("package=com.beta@1")).total, 1);
    assert.equal((await page("limit=1")).total, 2);
    add("gamma", 2);
    doc.manifest.generation = "e".repeat(24);
    f.objects.set("generations/next.json", JSON.stringify(doc));
    f.sqlite.prepare("INSERT INTO catalog_generations VALUES(2,?,'generations/next.json','ready','now')").run(doc.manifest.generation);
    f.sqlite.exec("UPDATE catalog_state SET active_seq=2");
    assert.equal((await page("limit=1")).total, 3);
    f.sqlite.exec("UPDATE catalog_state SET active_seq=1");
    assert.equal((await page("limit=1")).total, 2);
  } finally { f.sqlite.close(); }
});

function searchFixture(t) {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  const key = "generations/test.json";
  f.objects.set(key, JSON.stringify({...JSON.parse(f.objects.get(key)), patch_indexes_aligned:true}));
  for (const [id,label] of [["one","Café Kitten"],["two","Café 猫"],["three","Kitten"]]) {
    f.add("app", "com." + id, {package_name:"com." + id, app_name:label,
      bundles:[{bundle_id:f.old.bundle.id, patch_count:1, versions:["1"]}]});
  }
  const page = async (q, extra = "", status = 200) => {
    f.queryLog.length = 0;
    const response = await worker.fetch(new Request("https://api.test/apps?release=latest&source=demo&q=" +
      encodeURIComponent(q) + extra), f.env, {waitUntil() {}});
    assert.equal(response.status, status);
    return response.json();
  };
  const records = () => f.queryLog.filter(sql => sql.includes("catalog_records")).length;
  return {page, records};
}

test("complete public app list filters sibling searches before pagination without new reads", async t => {
  const {page, records} = searchFixture(t);
  assert.equal((await page("", "&limit=1")).total, 3);
  assert.equal(records(), 3);
  const result = await page(" KITTEN ", "&sort=package_name&order=desc&offset=1&limit=1");
  assert.equal(result.total, 2);
  assert.equal(result.data[0].package_name, "com.one");
  assert.equal(records(), 0);
  assert.equal((await page("猫")).data[0].package_name, "com.two");
  assert.equal(records(), 0);
  assert.equal((await page("猫 kitten")).total, 0);
  assert.equal(records(), 0);
  await page("猫", "&limit=0", 400);
  await page("x".repeat(513), "", 400);
  assert.equal((await page("")).total, 3);
  assert.equal(records(), 0);
});

test("normalized app terms cover refinements but not wider searches or different selectors", async t => {
  const {page, records} = searchFixture(t);
  assert.equal((await page("CAFÉ com")).total, 2);
  assert.equal(records(), 3);
  assert.equal((await page("com  café\tCOM")).total, 2);
  assert.equal(records(), 0);
  assert.equal((await page("com.one café kitten")).total, 1);
  assert.equal(records(), 0);
  assert.equal((await page("café com 猫")).total, 1);
  assert.equal(records(), 0);
  assert.equal((await page("com")).total, 3);
  assert.equal(records(), 3);
  assert.equal((await page("com.one", "&app_version=2")).total, 0);
  assert.equal(records(), 3);
});

test("a Unicode search cannot cache an incomplete list across an embedded NUL", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  const key = "generations/test.json";
  f.objects.set(key, JSON.stringify({...JSON.parse(f.objects.get(key)), patch_indexes_aligned:true}));
  const name = "Kit\0猫Key";
  f.add("app", "com.one", {package_name:"com.one", app_name:name,
    bundles:[{bundle_id:f.old.bundle.id, patch_count:1, versions:["1"]}]});
  // Node 24 truncates TEXT at NUL on readback. Preserve D1's full string
  // only for rows the real SQL selected, without changing its predicates.
  if (f.sqlite.prepare("SELECT char(65,0,66) AS s").get().s === "A") {
    const prepare = f.env.DB.prepare;
    f.env.DB.prepare = sql => {
      const statement = prepare(sql), all = statement.all;
      statement.all = async () => {
        const result = await all();
        for (const row of result.results) if (row.app_name === "Kit") row.app_name = name;
        return result;
      };
      return statement;
    };
  }
  const page = async (q, headers = {}) => {
    const response = await worker.fetch(new Request("https://api.test/apps?q=" + encodeURIComponent(q),
      {headers}), f.env, {waitUntil() {}});
    assert.equal(response.status, 200);
    return response.json();
  };
  const fresh = await page("猫 kit", {Cookie:"private=1"});
  assert.equal(fresh.total, 1);
  const first = await page("猫");
  const reads = () => f.queryLog.filter(sql => sql.includes("WITH links AS")).length;
  assert.equal(reads(), 2);
  assert.deepEqual(await page("猫 kit"), fresh);
  assert.equal(reads(), 2);
  assert.equal(first.total, 1);
  assert.equal((await page("key")).total, 1);
  assert.equal((await page("missing")).total, 0);
});

test("app summaries isolate Unicode terms and bindings and cap UTF-8 bytes", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  const key = "generations/test.json";
  const doc = JSON.parse(f.objects.get(key));
  f.objects.set(key, JSON.stringify({...doc, patch_indexes_aligned:true}));
  for (const [name,label] of [["one","Café"],["two","猫"],["large","界".repeat(360000)]]) {
    f.add("app", "com." + name, {package_name:"com." + name, app_name:label,
      bundles:[{bundle_id:f.old.bundle.id, patch_count:1, versions:[]}]});
  }
  const page = async (term, env = f.env) => {
    const response = await worker.fetch(new Request("https://api.test/apps?limit=1&q=" + encodeURIComponent(term)),
      env, {waitUntil() {}});
    assert.equal(response.status, 200);
    return (await response.json()).data[0].package_name;
  };
  const scans = () => f.queryLog.filter(sql => sql.includes("WITH links AS")).length;
  assert.equal(await page("é"), "com.one");
  assert.equal(await page("猫"), "com.two");
  assert.equal(await page("猫"), "com.two");
  assert.equal(scans(), 2);
  await page("猫", {...f.env, DB:{...f.env.DB}});
  await page("猫", {...f.env, ARCHIVE:{...f.env.ARCHIVE}});
  assert.equal(scans(), 4);
  assert.equal(await page("界"), "com.large");
  assert.equal(await page("界"), "com.large");
  assert.equal(scans(), 6);
});

for (const selector of ["channel", "source"]) {
  test(`Equivalent ${selector} selectors share the app aggregate`, async t => {
    const f = d1Fixture();
    t.after(() => f.sqlite.close());
    const key = "generations/test.json";
    f.objects.set(key, JSON.stringify({...JSON.parse(f.objects.get(key)), patch_indexes_aligned:true}));
    f.add("app", "com.test", {package_name:"com.test", app_name:"Test",
      bundles:[{bundle_id:f.old.bundle.id, patch_count:1, versions:[]}]});
    const values = selector === "channel" ? ["any", "latest", "dev"] :
      ["demo", JSON.parse(f.old.bodies["sources.json"])[0].id, "missing"];
    const scans = () => f.queryLog.filter(sql => sql.includes("WITH links AS")).length;
    for (const [i,value] of values.entries()) {
      const response = await worker.fetch(new Request(`https://api.test/apps?${selector}=${value}`),
        f.env, {waitUntil() {}});
      assert.equal(response.status, 200);
      assert.equal((await response.json()).total, i === 2 ? 0 : 1);
      assert.equal(scans(), i === 2 ? 2 : 1);
    }
  });
}

test("App summary hits skip latest and source lookups without conflating selectors", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  const key = "generations/test.json";
  f.objects.set(key,JSON.stringify({...JSON.parse(f.objects.get(key)),patch_indexes_aligned:true}));
  f.add("app","com.test",{package_name:"com.test",app_name:"Test",
    bundles:[{bundle_id:f.old.bundle.id,patch_count:1,versions:[]}]});
  const request = search => worker.fetch(new Request("https://api.test/apps?"+search),f.env,{waitUntil(){}});
  const page = async search => {
    f.queryLog.length=0;
    const response=await request(search);
    assert.equal(response.status,200);
    return (await response.json()).total;
  };
  const records=()=>f.queryLog.filter(sql=>sql.includes("catalog_records")).length;
  const query="release=latest&source=demo";
  assert.equal(await page(query),1);
  assert.equal(records(),3);
  assert.equal(await page(query+"&offset=1"),1);
  assert.equal(records(),0);
  assert.equal((await request(query+"&channel=invalid")).status,400);
  assert.equal((await request(query+"&limit=0")).status,400);
  assert.equal(await page("release=latest&source=missing"),0);
  assert.equal(await page("release=all&source=demo"),1);
  assert.equal(await page(query),1);
  assert.equal(records(),3);
  const large="source="+"a".repeat(9000);
  assert.equal(await page(large),0);
  assert.equal(await page(large+"&offset=1"),0);
  assert.equal(records(),2);
});
