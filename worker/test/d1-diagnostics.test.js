import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {spawnSync} from "node:child_process";
import test from "node:test";

test("analytics reports only numeric metrics and separates missing data from outages",async()=>{
  const {metrics}=await import("../../scripts/d1_metrics.mjs");
  const env={CLOUDFLARE_ACCOUNT_ID:"account",CATALOG_D1_ID:"db",CLOUDFLARE_API_TOKEN:"private"};
  let options;
  const sums={readQueries:5,writeQueries:2,rowsRead:400,rowsWritten:4};
  const sample={sum:{...sums,other:"private"},quantiles:{queryBatchTimeMsP90:8}};
  const load=groups=>metrics(env,async(url,init)=>{
    options={url,...init};return Response.json({data:{viewer:{accounts:[{d1AnalyticsAdaptiveGroups:groups}]}}});
  });
  const result=await load([sample]);
  assert.deepEqual(result,{...sums,queryBatchTimeMsP90:8});
  assert.equal(options.url,"https://api.cloudflare.com/client/v4/graphql");
  assert.equal(options.redirect,"error");assert.ok(options.signal);
  assert.equal(JSON.parse(options.body).variables.databaseId,"db");
  assert.deepEqual(await load([]),{status:"no_samples"});
  assert.deepEqual(await metrics(env,async()=>Response.json({errors:[{message:"private"}]})),{status:"analytics_error"});
  assert.deepEqual(await metrics(env,async()=>{throw Error("private");}),{status:"unavailable"});
});

const workflow = name => readFileSync(new URL(`../../.github/workflows/catalog-${name}.yml`,import.meta.url),"utf8")
  .replaceAll("\r\n","\n");

test("migration retries use bounded jitter and preserve non-overload failures",{skip:process.platform==="win32"},()=>{
  const block=workflow("cloudflare").split("          set -euo pipefail")[1].split("      - name:")[0];
  const run=code=>spawnSync("bash",["-c",`set -euo pipefail
    node() { :; }
    npx() { echo 'code: ${code}'; return 17; }
    sleep() { echo wait:$1; }
    RUNNER_TEMP=$(mktemp -d)
    trap 'rm -f "$RUNNER_TEMP/d1-migrations.log"; rmdir "$RUNNER_TEMP"' EXIT
    RANDOM=44
    ${block}`],{encoding:"utf8"});
  const failed=run("74290");assert.equal(failed.status,17);assert.doesNotMatch(failed.stdout,/wait:/);
  const overloaded=run(7429);assert.equal(overloaded.status,17);
  const delays=[...overloaded.stdout.matchAll(/wait:(\d+)/g)].map(m=>Number(m[1]));
  assert.equal(delays.length,7);
  assert.ok(delays[0]>=30 && delays[0]<=40);
  assert.ok(delays.slice(1).every(n=>n>=60 && n<=75));
  assert.ok(new Set(delays.slice(1)).size>1);
});

test("management and publication emit bounded D1 diagnostics even on failure",()=>{
  for(const name of ["cloudflare","updater"]) assert.ok(workflow(name).includes(
    "if: ${{ !cancelled() }}\n        continue-on-error: true\n        run: node scripts/d1_metrics.mjs"));
});
