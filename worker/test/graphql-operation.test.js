import assert from "node:assert/strict";
import test from "node:test";
import worker from "../src/index.js";
import {d1Fixture} from "./d1-fixture.js";

async function post(f, query, operationName, variables, status = 200) {
  const response = await worker.fetch(new Request("https://api.test/graphql", {
    method: "POST", headers: {"Content-Type": "application/json"},
    body: JSON.stringify({query, operationName, variables})
  }), f.env);
  const body = await response.json();
  assert.equal(response.status, status, JSON.stringify(body));
  return {body, cache: response.headers.get("Cache-Control")};
}

test("D1 preflight only applies variable types from the selected operation", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  const query = `query One($filter:Int!) { patch_by_pk(id:$filter) { id name } }
    query Two($filter:patch_bool_exp!) { patch(where:$filter) { id } }`;
  const one = await post(f, query, "One", {filter: 1});
  assert.deepEqual(one.body, {data: {patch_by_pk: {id: 1, name: "Hide ads"}}});
  const two = await post(f, query, "Two", {filter: {id: {_eq: 2}}});
  assert.deepEqual(two.body, {data: {patch: [{id: 2}]}});
});

test("D1 ignores count columns in fragments reachable only from another operation", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  const query = `query One($columns:Int!) { bundle_by_pk(id:$columns) { id } }
    query Summary($columns:[bundle_select_column!]) { bundle_aggregate { aggregate { ...Totals } } }
    fragment Totals on bundle_aggregate_fields { count(columns:$columns, distinct:true) }`;
  const one = await post(f, query, "One", {columns: 1});
  assert.deepEqual(one.body, {data: {bundle_by_pk: {id: 1}}});
  const summary = await post(f, query, "Summary", {columns: ["id"]});
  assert.deepEqual(summary.body, {data: {bundle_aggregate: {aggregate: {count: 2}}}});
});

test("D1 fallback and caching follow included fragments on each execution", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  const query = `query Read($skip:Boolean! = true, $include:Boolean! = false) {
      bundle_by_pk(id:1) { id }
      ... on query_root @skip(if:$skip) { bundle_aggregate { aggregate { max { id } } } }
      ...Live @include(if:$include)
    }
    query Other { ...Live }
    fragment Live on query_root { ...Jobs }
    fragment Jobs on query_root { refresh_jobs_by_pk(id:7) { status } }`;
  const simple = await post(f, query, "Read");
  assert.deepEqual(simple.body, {data: {bundle_by_pk: {id: 1}}});
  assert.equal(f.queryLog.filter(sql => sql.includes("catalog_records")).length, 1);
  assert.match(simple.cache, /public/);
  const both = await post(f, query, "Read", {skip: false, include: true});
  assert.deepEqual(both.body, {data: {bundle_by_pk: {id: 1},
    bundle_aggregate: {aggregate: {max: {id: 2}}}, refresh_jobs_by_pk: null}});
  assert.equal(both.cache, "no-store");
});

test("GraphQL still validates the whole document and charges repeated selected spreads", async t => {
  const f = d1Fixture();
  t.after(() => f.sqlite.close());
  const invalid = await post(f, "query One { catalog_generation } query Bad { patch { missing } }", "One");
  assert.match(invalid.body.errors[0].message, /Cannot query field "missing"/);
  const fields = Array.from({length: 151}, (_, i) => `g${i}:catalog_generation`).join(" ");
  const query = `query One { catalog_generation } query Many { ...Batch ...Batch }
    fragment Batch on query_root { ${fields} }`;
  const one = await post(f, query, "One");
  assert.deepEqual(one.body, {data: {catalog_generation: f.old.manifest.generation}});
  const many = await post(f, query, "Many", {}, 400);
  assert.match(many.body.error, /field count exceeds 300/);
});
