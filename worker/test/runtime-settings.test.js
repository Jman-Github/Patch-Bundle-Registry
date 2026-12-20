import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import test from "node:test";
import {insertRows, runtimeOptions} from "../../scripts/worker_runtime.mjs";

test("both runtime checks use Wrangler compatibility settings and SQLite bindings", () => {
  const config = JSON.parse(readFileSync(new URL("../wrangler.jsonc", import.meta.url), "utf8"));
  const options = runtimeOptions();
  assert.equal(options.compatibilityDate, config.compatibility_date);
  assert.deepEqual(options.compatibilityFlags, config.compatibility_flags);
  for (const binding of config.env.production.durable_objects.bindings) {
    assert.deepEqual(options.durableObjects[binding.name], {className:binding.class_name, useSQLite:true});
  }
  for (const backend of ["live", "d1"]) {
    const script = readFileSync(new URL(`../../scripts/test_${backend}_worker.mjs`, import.meta.url), "utf8");
    assert.match(script, /\.\.\.runtimeOptions\(\)/);
    assert.doesNotMatch(script, /compatibilityDate:/);
  }
});

test("D1 inserts preserve order across bounded batches and reject incomplete results", async () => {
  const rows = Array.from({length:237}, (_, id) => ({id, value:`row-${id}`}));
  const batches = [];
  const db = {
    prepare: () => ({bind: (...values) => values}),
    async batch(items) {
      batches.push(items);
      return items.map(([, , ordinal]) => ({success:true, results:[{ordinal}]}));
    }
  };
  await insertRows(db, "catalog_records", rows);
  assert.ok(batches.length > 1 && batches.every(batch => batch.length <= 100));
  assert.deepEqual(batches.flat(), rows.map(({id,value}) => [id,value,id]));
  const ok = {success:true, results:[{ordinal:0}]};
  const next = {success:true, results:[{ordinal:1}]};
  for (const results of [[ok], [next,ok], [ok,{...next,success:false}]]) {
    await assert.rejects(insertRows({...db, batch:async () => results}, "catalog_records", rows.slice(0,2)),
      assert.AssertionError);
  }
});
