import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {fileURLToPath} from "node:url";

export function runtimeOptions() {
  const config = JSON.parse(readFileSync(new URL("../worker/wrangler.jsonc", import.meta.url), "utf8"));
  const production = config.env.production;
  const sqlite = new Set(config.migrations.flatMap(migration => migration.new_sqlite_classes ?? []));
  return {
    modules:true,
    scriptPath:fileURLToPath(new URL("../worker/dist/index.js", import.meta.url)),
    compatibilityDate:production.compatibility_date ?? config.compatibility_date,
    compatibilityFlags:production.compatibility_flags ?? config.compatibility_flags,
    durableObjects:Object.fromEntries(production.durable_objects.bindings.map(({name,class_name}) =>
      [name, {className:class_name, useSQLite:sqlite.has(class_name)}]))
  };
}

export async function insertRows(db, table, rows) {
  if (!rows.length) return;
  const fields = Object.keys(rows[0]);
  // Return the source ordinal so a dropped or reordered batch result fails the fixture setup.
  const sql = `INSERT INTO ${table}(${fields.join(",")}) VALUES(${fields.map(()=>"?").join(",")}) RETURNING ? AS ordinal`;
  const size = 100;
  for (let start = 0; start < rows.length; start += size) {
    const statements = rows.slice(start, start + size).map((row, index) =>
      db.prepare(sql).bind(...fields.map(field => row[field]), start + index));
    const results = await db.batch(statements);
    assert.equal(results.length, statements.length, `${table}: incomplete batch at ${start}`);
    for (const [index, result] of results.entries()) {
      assert.equal(result.success, true, `${table}: insert failed at ${start + index}`);
      assert.equal(result.results.length, 1);
      assert.equal(result.results[0].ordinal, start + index);
    }
  }
}
