import {createHash} from "node:crypto";
import {appendFileSync} from "node:fs";

// Use half-open intervals so adjacent storage samples cannot overlap.
const args = "$accountTag: string!, $databaseId: string!, $start: Time!, $end: Time!";
const filter = "{databaseId:$databaseId,datetime_geq:$start,datetime_lt:$end}";
const activityQuery = `query Pressure(${args}) {
  viewer { accounts(filter:{accountTag:$accountTag}) {
    d1AnalyticsAdaptiveGroups(limit:1,filter:${filter}) {
      sum {readQueries writeQueries rowsRead rowsWritten queryBatchResponseBytes}
      avg {queryBatchTimeMs}
      quantiles {queryBatchTimeMsP90}
    }
  } }
}`;
const storageQuery = `query Storage(${args}, $previous: Time!) {
  viewer { accounts(filter:{accountTag:$accountTag}) {
    previous: d1StorageAdaptiveGroups(limit:1,filter:{databaseId:$databaseId,datetime_geq:$previous,datetime_lt:$start}) {
      max {databaseSizeBytes}
    }
    current: d1StorageAdaptiveGroups(limit:1,filter:${filter}) {max {databaseSizeBytes}}
  } }
}`;
const hourFilter = "{databaseId:$databaseId,datetimeHour_geq:$start,datetimeHour_leq:$end}";
const fields = "{dimensions {query} count sum {queryDurationMs rowsRead rowsWritten rowsReturned}}";
const statementsQuery = `query Statements(${args}) {
  viewer { accounts(filter:{accountTag:$accountTag}) {
    expensive: d1QueriesAdaptiveGroups(limit:5,filter:${hourFilter},orderBy:[sum_queryDurationMs_DESC]) ${fields}
    frequent: d1QueriesAdaptiveGroups(limit:5,filter:${hourFilter},orderBy:[count_DESC]) ${fields}
  } }
}`;

async function boundedJson(response) {
  const buffer = Buffer.alloc(256 * 1024);
  let used = 0;
  for await (const chunk of response.body) {
    if (used + chunk.length > buffer.length) throw Error("analytics response too large");
    buffer.set(chunk,used);
    used += chunk.length;
  }
  return JSON.parse(buffer.toString("utf8",0,used));
}

function reader(env, request) {
  const {CLOUDFLARE_ACCOUNT_ID:accountTag, CATALOG_D1_ID:databaseId, CLOUDFLARE_API_TOKEN:token} = env;
  const signal = AbortSignal.timeout(5000);
  const now = Math.floor(Date.now()/60000)*60000;
  const timestamp = ms => new Date(ms).toISOString().slice(0,19)+"Z";
  const ago = minutes => timestamp(now-minutes*60000);
  return async (query,parse) => {
    if (!accountTag || !databaseId || !token) return {status:"not_configured"};
    const variables = {accountTag,databaseId,start:ago(15),end:ago(0)};
    if (query===statementsQuery) {
      const hour = Math.floor(now/3600000)*3600000;
      variables.start = timestamp(hour-3600000);
      variables.end = timestamp(hour-1000);
    }
    if (query===storageQuery) Object.assign(variables,{previous:ago(2880),start:ago(1440)});
    try {
      const response = await request("https://api.cloudflare.com/client/v4/graphql", {
        method:"POST", redirect:"error", signal,
        headers:{Authorization:`Bearer ${token}`,"Content-Type":"application/json"},
        body:JSON.stringify({query,variables})
      });
      if (!response.ok) {
        await response.body?.cancel();
        return {status:"http_error",code:response.status};
      }
      const body = await boundedJson(response);
      const account = body?.data?.viewer?.accounts?.[0];
      if (body?.errors?.length || !account) return {status:"analytics_error"};
      return parse(account);
    } catch {
      // Never expose raw API errors, credentials or query text.
      return {status:"unavailable"};
    }
  };
}

const valid = value => Number.isFinite(value) && value>=0;
function activity({d1AnalyticsAdaptiveGroups:groups}) {
  if (!Array.isArray(groups)) return {status:"analytics_error"};
  if (!groups.length) return {status:"no_samples"};
  const {sum,quantiles,avg} = groups[0] ?? {};
  const {readQueries,writeQueries,rowsRead,rowsWritten} = sum ?? {};
  const values = {readQueries,writeQueries,rowsRead,rowsWritten,queryBatchTimeMsP90:quantiles?.queryBatchTimeMsP90};
  if (!Object.values(values).every(valid)) return {status:"incomplete"};
  if (valid(sum.queryBatchResponseBytes)) values.queryBatchResponseBytes = sum.queryBatchResponseBytes;
  if (valid(avg?.queryBatchTimeMs)) values.queryBatchTimeMsAvg = avg.queryBatchTimeMs;
  return values;
}

function storage({previous,current}) {
  const previousPeakBytes = previous?.[0]?.max?.databaseSizeBytes;
  const currentPeakBytes = current?.[0]?.max?.databaseSizeBytes;
  if (valid(previousPeakBytes) && valid(currentPeakBytes)) {
    return {previousPeakBytes,currentPeakBytes,peakGrowthBytes:currentPeakBytes-previousPeakBytes};
  }
  if (previous?.length===0 && current?.length===0) return {status:"no_samples"};
  const result = {status:"incomplete"};
  if (valid(previousPeakBytes)) result.previousPeakBytes = previousPeakBytes;
  if (valid(currentPeakBytes)) result.currentPeakBytes = currentPeakBytes;
  return result;
}

function ranking(groups) {
  if (!Array.isArray(groups)) return {status:"analytics_error"};
  if (!groups.length) return {status:"no_samples"};
  const results = [];
  for (const row of groups.slice(0,5)) {
    const query = row?.dimensions?.query;
    const {queryDurationMs,rowsRead,rowsWritten,rowsReturned} = row?.sum ?? {};
    const values = {count:row?.count,queryDurationMs,rowsRead,rowsWritten,rowsReturned};
    if (typeof query!=="string" || !query || !Object.values(values).every(valid)) return {status:"incomplete"};
    const fingerprint = createHash("sha256").update(query).digest("hex").slice(0,16);
    results.push({fingerprint,...values});
  }
  return results;
}

export function metrics(env, request = fetch) {
  return reader(env,request)(activityQuery,activity);
}

function summary({d1_last_15_minutes:a,d1_storage:s,d1_statements_last_complete_hour:q}) {
  const lines = ["\n## D1 analytics", "Database-wide activity and latency for the last 15 complete minutes. SQL time excludes queue and routing delays. Failures before SQL execution are absent.",
    a.status ? `Activity: ${a.status}` : `Queries: ${a.readQueries} reads, ${a.writeQueries} writes. Rows: ${a.rowsRead} read, ${a.rowsWritten} written. Response bytes: ${a.queryBatchResponseBytes ?? "n/a"}.`,
    `Batch latency in ms: mean ${a.queryBatchTimeMsAvg ?? "n/a"}, P90 ${a.queryBatchTimeMsP90 ?? "n/a"}.`,
    `Peak storage in bytes over consecutive 24-hour windows: previous ${s.previousPeakBytes ?? "n/a"}, latest ${s.currentPeakBytes ?? "n/a"}, change ${s.peakGrowthBytes ?? "n/a"}. ${s.status ?? ""}`];
  for (const [title,rows] of [["total duration",q.expensive],["execution count",q.frequent]]) {
    lines.push(`### Statements by ${title} for the last complete UTC hour`);
    if (!Array.isArray(rows)) { lines.push(q.status ?? rows.status); continue; }
    lines.push("Fingerprint | Runs | Total ms | Rows read | Written | Returned\n---|---:|---:|---:|---:|---:\n" +
      rows.map(r=>`\`${r.fingerprint}\` | ${r.count} | ${r.queryDurationMs} | ${r.rowsRead} | ${r.rowsWritten} | ${r.rowsReturned}`).join("\n"));
  }
  return lines.join("\n\n")+"\n";
}

if (import.meta.main) {
  const read = reader(process.env,fetch);
  const [d1_last_15_minutes,d1_storage,d1_statements_last_complete_hour] = await Promise.all([
    read(activityQuery,activity), read(storageQuery,storage),
    read(statementsQuery,({expensive,frequent})=>({expensive:ranking(expensive),frequent:ranking(frequent)}))
  ]);
  const report = {d1_last_15_minutes,d1_storage,d1_statements_last_complete_hour};
  console.log(JSON.stringify(report));
  if (process.env.GITHUB_STEP_SUMMARY) {
    try { appendFileSync(process.env.GITHUB_STEP_SUMMARY,summary(report)); }
    catch { /* Diagnostics must not fail the job. */ }
  }
}
