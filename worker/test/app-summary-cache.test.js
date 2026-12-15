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
