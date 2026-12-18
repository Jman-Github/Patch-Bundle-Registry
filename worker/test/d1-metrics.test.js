import assert from "node:assert/strict";
import {spawnSync} from "node:child_process";
import {mkdtempSync, readFileSync, rmSync, writeFileSync} from "node:fs";
import {tmpdir} from "node:os";
import {join} from "node:path";
import test from "node:test";
import {metrics} from "../../scripts/d1_metrics.mjs";

const env = {CLOUDFLARE_ACCOUNT_ID:"secret-account",CATALOG_D1_ID:"secret-db",CLOUDFLARE_API_TOKEN:"secret-token"};
const sample = {sum:{readQueries:5,writeQueries:2,rowsRead:400,rowsWritten:4,queryBatchResponseBytes:900},
  avg:{queryBatchTimeMs:3},quantiles:{queryBatchTimeMsP90:8}};
const statement = {dimensions:{query:"SELECT 'secret'\n```\n::warning::<script>"},count:7,
  sum:{rowsRead:90,rowsWritten:0,rowsReturned:4,queryDurationMs:23,other:"secret"}};
const account = {d1AnalyticsAdaptiveGroups:[sample],previous:[{max:{databaseSizeBytes:150}}],
  current:[{max:{databaseSizeBytes:100}}],expensive:[statement],frequent:[statement]};
const payload = data => ({data:{viewer:{accounts:[data]}}});

test("activity uses complete minutes and includes latency and bytes",async()=>{
  let body;
  const result = await metrics(env,async(_,init)=>{
    body=JSON.parse(init.body);return Response.json(payload(account));
  });
  assert.match(body.query,/avg\s*\{\s*queryBatchTimeMs/);
  assert.match(body.query,/datetime_geq:\s*\$start/);
  assert.match(body.query,/datetime_lt:\s*\$end/);
  assert.equal(Date.parse(body.variables.end)%60000,0);
  assert.equal(Date.parse(body.variables.end)-Date.parse(body.variables.start),900000);
  assert.deepEqual(result,{...sample.sum,...sample.quantiles,queryBatchTimeMsAvg:3});
});

test("oversized responses are cancelled before parsing",async()=>{
  let cancelled=false;
  const response = new Response(new ReadableStream({start(controller){
    controller.enqueue(new Uint8Array(262145));
    setTimeout(()=>{if(!cancelled) controller.close();},20);
  },cancel(){cancelled=true;}}));
  const result=await metrics(env,async()=>response);
  assert.equal(cancelled,true);
  assert.equal(result.status,"unavailable");
});

test("missing credentials skip fetch and HTTP failures never echo the body",async()=>{
  let calls=0;
  const deny=async()=>{calls++;return new Response("secret",{status:403});};
  assert.deepEqual(await metrics({},deny),{status:"not_configured"});
  assert.equal(calls,0);
  assert.deepEqual(await metrics(env,deny),{status:"http_error",code:403});
  assert.equal(calls,1);
});

function run(t,data,invalidPath=false,denyStatements=false){
  const dir=mkdtempSync(join(tmpdir(),"d1-metrics-"));
  t.after(()=>rmSync(dir,{recursive:true,force:true}));
  const file=join(dir,"summary");
  writeFileSync(file,"existing\n");
  const mock=`const signals=new Set();globalThis.fetch=async(url,init)=>{
    signals.add(init.signal);
    const {query,variables}=JSON.parse(init.body);
    console.error(JSON.stringify({query,signals:signals.size,redirect:init.redirect,
      scoped:variables.accountTag==='secret-account'&&variables.databaseId==='secret-db',
      span:Date.parse(variables.end)-Date.parse(variables.start),
      previous:Date.parse(variables.start)-Date.parse(variables.previous)}));
    if (${denyStatements} && query.includes('d1QueriesAdaptiveGroups')) return Response.json({errors:[{message:'secret'}]});
    return Response.json(${JSON.stringify(payload(data))});
  }`;
  const cli=spawnSync(process.execPath,["--import","data:text/javascript,"+encodeURIComponent(mock),"scripts/d1_metrics.mjs"],{
    cwd:new URL("../../",import.meta.url),env:{...env,GITHUB_STEP_SUMMARY:invalidPath?dir:file},encoding:"utf8",timeout:10000});
  assert.equal(cli.status,0,cli.stderr);
  const summary=readFileSync(file,"utf8");
  assert.doesNotMatch(summary+cli.stdout+cli.stderr,/secret|SELECT|::warning::|<script>/);
  return {summary,report:JSON.parse(cli.stdout),calls:cli.stderr.trim().split("\n").map(line=>JSON.parse(line))};
}

test("CLI isolates three bounded datasets and appends only sanitized diagnostics",t=>{
  const {summary,report,calls}=run(t,account);
  assert.equal(calls.length,3);
  for(const call of calls){
    assert.ok(call.scoped && call.signals===1 && call.redirect==="error");
    assert.match(call.query,/accountTag:\s*\$accountTag/);
    assert.match(call.query,/databaseId:\s*\$databaseId/);
    if(call.query.includes("d1QueriesAdaptiveGroups")){
      assert.match(call.query,/datetimeHour_geq:/);assert.match(call.query,/datetimeHour_leq:/);
      assert.equal(call.span,3599000);continue;
    }
    assert.match(call.query,/datetime_lt:/);
    if(call.query.includes("d1StorageAdaptiveGroups")){
      assert.equal(call.previous,86400000);assert.equal(call.span,86400000);
      assert.match(call.query,/max\s*\{\s*databaseSizeBytes/);
    }else assert.equal(call.span,900000);
  }
  const statements=calls.find(c=>c.query.includes("d1QueriesAdaptiveGroups")).query;
  assert.match(statements,/sum_queryDurationMs_DESC/);assert.match(statements,/count_DESC/);
  assert.equal(statements.match(/limit:\s*5\b/g).length,2);
  assert.equal(report.d1_last_15_minutes.rowsRead,400);
  assert.deepEqual(report.d1_storage,{previousPeakBytes:150,currentPeakBytes:100,peakGrowthBytes:-50});
  const {expensive,frequent}=report.d1_statements_last_complete_hour;
  assert.match(expensive[0].fingerprint,/^[a-f0-9]{16}$/);
  assert.deepEqual(expensive,frequent);assert.equal(expensive[0].count,7);
  assert.equal(expensive[0].queryDurationMs,23);
  assert.ok(summary.startsWith("existing\n"));assert.ok(summary.includes(expensive[0].fingerprint));
  assert.equal(summary.match(/^---(?:\|---:){5}\n`[a-f0-9]{16}` \| 7 \| 23 \|/gm)?.length,2);
  assert.match(summary,/queue/i);assert.match(summary,/-50/);assert.match(summary,/P90/i);
});

test("statement access errors are isolated and redacted",t=>{
  const {report,summary}=run(t,account,false,true);
  assert.equal(report.d1_last_15_minutes.readQueries,5);
  assert.equal(report.d1_statements_last_complete_hour.status,"analytics_error");
  assert.match(summary,/analytics_error/);
});

test("missing baseline, malformed rows and summary write failures do not lose activity",t=>{
  const data={...account,previous:[],expensive:[{...statement,count:"secret"}],frequent:Array(10).fill(statement)};
  const {report}=run(t,data,true);
  assert.equal(report.d1_last_15_minutes.readQueries,5);
  assert.equal(report.d1_storage.currentPeakBytes,100);
  assert.equal(report.d1_storage.peakGrowthBytes,undefined);
  assert.equal(report.d1_statements_last_complete_hour.expensive.status,"incomplete");
  assert.equal(report.d1_statements_last_complete_hour.frequent.length,5);
});
