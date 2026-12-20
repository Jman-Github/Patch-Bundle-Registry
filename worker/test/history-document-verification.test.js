import test from "node:test";
import assert from "node:assert/strict";
import worker from "../src/index.js";
import {d1Fixture} from "./d1-fixture.js";
import {verifyHistoryApi} from "../../scripts/verify_history_api.mjs";

for (const fault of ["truncated", "skipped", "resized", "valid"]) {
  test(`Verify matching REST and GraphQL document chunks: ${fault}`, async t => {
    const f = d1Fixture(1);
    t.after(() => f.sqlite.close());
    f.sqlite.exec(`UPDATE catalog_records SET data=json_set(data,'$.metadata_document_url','/doc')
                   WHERE kind='history_release'`);
    const calls = [];
    const fetcher = async (url, options) => {
      const path = new URL(url);
      const graph = options.body && JSON.parse(options.body);
      if (!path.pathname.endsWith("/document") && !graph?.query.includes("document(offset:")) {
        return worker.fetch(new Request(url, options), f.env);
      }
      const offset = graph ? graph.variables.offset : Number(path.searchParams.get("offset"));
      calls.push(offset);
      const chunk = {encoding:"base64", data:"YQ==", total_bytes:2, next_offset:offset ? null : 1};
      if (fault === "truncated") chunk.next_offset = null;
      if (fault === "skipped" && !offset) chunk.next_offset = 2;
      if (fault === "resized" && offset) chunk.total_bytes = 3;
      return Response.json(graph ? {data:{historical_release:{document:chunk}}} : chunk);
    };
    const result = verifyHistoryApi("https://api.test", null, fetcher, null, {log:()=>{}});
    if (fault === "valid") await result;
    else await assert.rejects(result, /Document (size|offset|length)/);
    assert.deepEqual(calls, ["valid", "resized"].includes(fault) ? [0,0,1,1] : [0,0]);
  });
}
