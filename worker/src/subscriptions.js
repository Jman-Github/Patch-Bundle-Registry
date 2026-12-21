import {getDirectiveValues, getOperationAST, getVariableValues, GraphQLIncludeDirective,
  GraphQLSkipDirective, parse} from "graphql";
import {schema, subscriptionPayload} from "./graphql.js";
import {d1Failure, guardD1Read, PROBE_RETRY_AFTER_SECONDS} from "./d1-guard.js";
import {CatalogError} from "../../shared/catalog.js";
import { executeCatalogQuery } from "./index.js";
import {admission,handleAdmission,SESSION_MS} from "./subscription-admission.js";

const INTERVAL = 1000;

function sameOperation(saved, next) {
  // Storage clones the two JSON objects. Compare every own field, including
  // absent versus undefined flags on subscriptions restored after hibernation.
  const keys = Object.keys(next);
  return keys.length === Object.keys(saved).length && keys.every(key =>
    Object.hasOwn(saved,key) && (Object.is(saved[key],next[key]) ||
      ((key === "cursor" || key === "payload") && JSON.stringify(saved[key]) === JSON.stringify(next[key]))));
}

const jobRoots = new Set(["refresh_jobs","refresh_jobs_by_pk","refresh_jobs_stream"]);
// Only visit the selected operation's root, never aliases or nested result fields.
function selectsJobs({query,operationName,variables},document = parse(query,{maxTokens:4000}),
  operation = getOperationAST(document,operationName)) {
  const values = getVariableValues(schema,operation.variableDefinitions ?? [],variables ?? {});
  if (values.errors) return true; // Let the evaluator report invalid variables.
  const fragments = Object.create(null);
  for (const node of document.definitions) {
    if (node.kind === "FragmentDefinition") fragments[node.name.value] = node;
  }
  const seen = new Set();
  const pending = [operation.selectionSet];
  while (pending.length) {
    for (const node of pending.pop().selections) {
      if (getDirectiveValues(GraphQLSkipDirective,node,values.coerced)?.if ||
          getDirectiveValues(GraphQLIncludeDirective,node,values.coerced)?.if === false) continue;
      if (node.kind === "Field") {
        if (jobRoots.has(node.name.value)) return true;
      } else if (node.kind === "InlineFragment") pending.push(node.selectionSet);
      else if (!seen.has(node.name.value)) {
        seen.add(node.name.value);
        pending.push(fragments[node.name.value].selectionSet);
      }
    }
  }
  return false;
}
const bytes = value => new TextEncoder().encode(value).length;
async function fingerprint(text) {
  return [...new Uint8Array(await crypto.subtle.digest("SHA-256",new TextEncoder().encode(text)))]
    .map(n => n.toString(16).padStart(2,"0")).join("");
}
export class CatalogSubscriptions {
  constructor(ctx,env) { this.ctx = ctx; this.env = env; this.evaluating = new Set(); }
  // A single named object coalesces settled subscription checks. Never turn a
  // failed probe into an evaluation of every operation on every connection.
  async probe() {
    const now = Date.now();
    if (now < this.nextProbe) return this.generation;
    if (!this.pendingProbe) {
      this.pendingProbe = this.readGeneration().finally(() => { this.pendingProbe = null; });
    }
    return this.pendingProbe;
  }
  async readGeneration() {
    try {
      const db = this.env.DB.withSession?.("first-primary") ?? this.env.DB;
      const row = await guardD1Read(this.env.DB, () => db.prepare(
        "SELECT g.generation FROM catalog_state s JOIN catalog_generations g " +
        "ON g.seq=s.active_seq WHERE s.id=1 AND g.status='ready'").first());
      if (!row?.generation) throw new Error("No ready generation");
      this.generation = row.generation;
      this.nextProbe = Date.now() + INTERVAL;
    } catch {
      this.generation = null;
      this.nextProbe = Date.now() + 11000;
      console.warn({d1_subscription_probe:"unavailable"});
    }
    return this.generation;
  }
  async fetch(request) {
    if (new URL(request.url).pathname === "/generation" && request.method === "GET")
      return Response.json({generation:await this.probe()});
    // This path is reachable only through the namespace binding, not the public
    // router. Give each evaluation its own invocation and subrequest budget.
    if (new URL(request.url).pathname === "/admission" && request.method === "POST")
      return handleAdmission(this.ctx,this.env,await request.json());
    if (new URL(request.url).pathname === "/evaluate" && request.method === "POST") {
      try {
        const {payload,cursor} = await request.json();
        return await executeCatalogQuery(this.env,this.ctx,payload,
          {subscription:true,cursor,asResponse:true});
      } catch(error) {
        const failure = d1Failure(error);
        if (failure) {
          const {code, retryAfter, probing} = failure;
          return Response.json({error:"Catalog temporarily unavailable", code,
            retryAfter:probing ? PROBE_RETRY_AFTER_SECONDS : retryAfter},{status:503});
        }
        if (error instanceof CatalogError) return Response.json({error:error.message},{status:error.status});
        return Response.json({error:"Subscription evaluation failed"},{status:503});
      }
    }
    if (request.headers.get("Upgrade")?.toLowerCase() !== "websocket")
      return new Response("Expected WebSocket upgrade",{status:426});
    const offered = (request.headers.get("Sec-WebSocket-Protocol") ?? "").split(",").map(s => s.trim());
    const protocol = offered.includes("graphql-transport-ws") ? "graphql-transport-ws" :
      offered.includes("graphql-ws") ? "graphql-ws" : null;
    if (!protocol) return new Response("Unsupported GraphQL WebSocket protocol",{status:400});
    if (this.ctx.getWebSockets().length >= 32) return new Response("Subscription capacity reached; retry",{status:503});
    const id=crypto.randomUUID();
    const clientKey=await fingerprint(request.headers.get("CF-Connecting-IP") ?? "unknown");
    const lease=await admission(this.env,"reserve",id,clientKey);
    if (!lease.ok) return lease;
    try {
      const [client,server] = Object.values(new WebSocketPair());
      this.ctx.acceptWebSocket(server);
      server.serializeAttachment({id,protocol,initialized:false,opened:Date.now(),lease:true,renewed:Date.now()});
      await this.schedule();
      return new Response(null,{status:101,webSocket:client,headers:{"Sec-WebSocket-Protocol":protocol}});
    } catch (error) { await admission(this.env,"release",id);throw error; }
  }
  async schedule() {
    const due=Date.now()+INTERVAL;
    const alarm=await this.ctx.storage.getAlarm();
    if (alarm===null || alarm>due) await this.ctx.storage.setAlarm(due);
  }
  send(ws,type,id,payload) { ws.send(JSON.stringify({type,...(id === undefined ? {} : {id}),...(payload === undefined ? {} : {payload})})); }
  sendError(ws,id,message) {
    this.send(ws,"error",id,[{message}]);
  }
  async terminate(ws,state,code = 1000,reason) {
    try {
      if (state?.id) {
        const release = state.lease;
        state.lease = false;
        try { ws.serializeAttachment(state); } catch {}
        // A failed storage write must not prevent release of the shared admission slot.
        try { await this.ctx.storage.delete("connection:" + state.id); } catch {}
        if (release) {
          try { await admission(this.env,"release",state.id); } catch { /* Lease expires automatically. */ }
        }
      }
    } finally {
      const safeCode = Number.isInteger(code) &&
        (code === 1000 || [1001,1011,1012,1013].includes(code) || (code >= 3000 && code <= 4999)) ?
        code : 1000;
      try {
        if (reason === undefined) ws.close(safeCode);
        else ws.close(safeCode,reason);
      } catch {
        try { ws.close(1000); } catch {}
      }
    }
  }
  async webSocketMessage(ws,message) {
    const state = ws.deserializeAttachment();
    if (state.lease === false) return;
    const key = "connection:" + state.id;
    try {
      if (typeof message !== "string" || bytes(message) > 32768) return await this.terminate(ws,state,4400,"Message exceeds 32 KiB");
      const msg = JSON.parse(message);
      if (!msg || typeof msg !== "object" || typeof msg.type !== "string") return await this.terminate(ws,state,4400,"Invalid message");
      if (msg.type === "connection_init") {
        if (state.initialized) return await this.terminate(ws,state,4429,"Already initialized");
        state.initialized = true; ws.serializeAttachment(state);
        this.send(ws,"connection_ack"); return;
      }
      if (msg.type === "ping") { this.send(ws,"pong",undefined,msg.payload); return; }
      if (msg.type === "pong") return;
      if (msg.type === "connection_terminate" && state.protocol === "graphql-ws") return await this.terminate(ws,state,1000,"Complete");
      if (!state.initialized) return await this.terminate(ws,state,4401,"Initialize connection first");
      const operations = await this.ctx.storage.get(key) ?? Object.create(null);
      if (typeof msg.id !== "string" || !msg.id || msg.id.length > 128 || ["__proto__","constructor","prototype"].includes(msg.id)) return await this.terminate(ws,state,4400,"Invalid operation ID");
      const modern = state.protocol === "graphql-transport-ws";
      if (msg.type === (modern ? "complete" : "stop")) {
        delete operations[msg.id]; await this.ctx.storage.put(key,operations); return;
      }
      if (msg.type !== (modern ? "subscribe" : "start")) return await this.terminate(ws,state,4400,"Unexpected message type");
      if (Object.hasOwn(operations,msg.id)) return await this.terminate(ws,state,4409,"Operation already exists");
      if (Object.keys(operations).length >= 4) {
        this.sendError(ws,msg.id,"At most four operations per connection"); return;
      }
      let operation;
      try {
        const {payload,stream,document,operation:selection} = subscriptionPayload(msg.payload);
        operation = {payload,token:crypto.randomUUID(),live:stream,volatile:stream && selectsJobs(payload,document,selection)};
      } catch(error) { this.sendError(ws,msg.id,error.message); return; }
      operations[msg.id] = operation;
      await this.ctx.storage.put(key,operations);
      await this.emit(ws,state,msg.id,operation);
      await this.schedule();
    } catch { await this.terminate(ws,state,4400,"Invalid subscription message"); }
  }
  async emit(ws,state,id,operation,stream = operation.live ?? true) {
    const key = "connection:" + state.id;
    const evaluation = JSON.stringify([state.id,id,operation.token]);
    // Alarm events can arrive while the initial query is awaiting I/O. Avoid
    // delivering out-of-order results or evaluating a one-shot query twice.
    if (this.evaluating.has(evaluation)) return;
    this.evaluating.add(evaluation);
    try {
      const evaluator = this.env.SUBSCRIPTIONS.get(this.env.SUBSCRIPTIONS.idFromName("query-" + state.id + "-" + id));
      const response = await evaluator.fetch("https://subscription.internal/evaluate",{
        method:"POST",headers:{"Content-Type":"application/json"},
        body:JSON.stringify({payload:operation.payload,cursor:operation.cursor})
      });
      const result = await response.json();
      if (!response.ok) {
        // Only defer live reads. Never advance a cursor or revive a cancelled
        // operation when the evaluator reports transient database pressure.
        if (stream && response.status === 503 &&
            ["D1_OVERLOADED","D1_TIMEOUT","D1_UNAVAILABLE"].includes(result.code) &&
            (operation.deferrals ?? 0) < (Number.isFinite(result.retryAfter) && result.retryAfter > 0 ? 5 : 4)) {
          const operations = await this.ctx.storage.get(key);
          if (operations?.[id]?.token !== operation.token) return;
          const count = (operation.deferrals ?? 0) + 1;
          operations[id].deferrals = count;
          const advice = Number.isFinite(result.retryAfter) ? Math.min(60,result.retryAfter)*1000 : 0;
          const backoff = Math.min(16000, INTERVAL * 2 ** count) + Math.floor(Math.random()*INTERVAL);
          operations[id].retryAt = Date.now() + Math.max(advice,backoff);
          await this.ctx.storage.put(key,operations);
          return;
        }
        throw new Error(result.error ?? "Subscription evaluation failed");
      }
      delete operation.retryAt;
      delete operation.deferrals;
      const cursorStream = result.extensions?.registryStream;
      operation.generation=result.extensions?.registryGeneration;
      operation.settled=!cursorStream || cursorStream.empty;
      if (result.extensions) {
        delete result.extensions.registryStream;delete result.extensions.registryGeneration;
        if (!Object.keys(result.extensions).length) delete result.extensions;
      }
      const digest = stream && !result.errors && !cursorStream ? await fingerprint(JSON.stringify(result)) : undefined;
      // Check ownership after the last await. Nothing yields between this read,
      // sending the result and submitting the update.
      const operations = await this.ctx.storage.get(key);
      if (operations?.[id]?.token !== operation.token) return;
      if (result.errors || (cursorStream ? !cursorStream.empty : !stream || digest !== operation.digest)) {
        this.send(ws,state.protocol === "graphql-transport-ws" ? "next" : "data",id,result);
        if (digest !== undefined) operation.digest = digest;
      }
      if (cursorStream && !result.errors) operation.cursor = cursorStream.cursor;
      if (!stream || result.errors) {
        this.send(ws,"complete",id); delete operations[id];
      } else {
        if (sameOperation(operations[id],operation)) return;
        operations[id] = operation;
      }
      await this.ctx.storage.put(key,operations);
    } catch(error) {
      const operations = await this.ctx.storage.get(key) ?? Object.create(null);
      if (operations[id]?.token !== operation.token) return;
      this.sendError(ws,id,error.message);
      delete operations[id]; await this.ctx.storage.put(key,operations);
    } finally { this.evaluating.delete(evaluation); }
  }
  async alarm() {
    const sockets = this.ctx.getWebSockets();
    let active = false, busy = false;
    let generation;
    for (const ws of sockets) {
      let state = ws.deserializeAttachment();
      if (state.lease === false) continue;
      try {
        if (state.lease) {
          if (Date.now()-state.opened>=SESSION_MS) {await this.terminate(ws,state,1000,"Session expired; reconnect");continue;}
          if (Date.now()-state.renewed>=60000) {
            const renewed=await admission(this.env,"renew",state.id);
            state = ws.deserializeAttachment();
            if (!state.lease) continue;
            if (!renewed.ok) {await this.terminate(ws,state,1013,"Subscription capacity changed; reconnect");continue;}
            state.renewed=Date.now();ws.serializeAttachment(state);
          }
          active=true;
        }
        if (!state.initialized && Date.now()-state.opened > 30000) { await this.terminate(ws,state,4408,"Initialization timeout"); continue; }
        const key = "connection:" + state.id;
        let operations = await this.ctx.storage.get(key) ?? Object.create(null);
        if (!state.initialized || Object.keys(operations).length) active = true;
        if (!state.initialized) busy=true;
        // Only identities survive an await. An initial evaluation may advance a
        // cursor or set a cooldown while another operation is being polled.
        for (const [id,{token}] of Object.entries(operations)) {
          busy=true;
          operations ??= await this.ctx.storage.get(key);
          let operation = operations?.[id];
          if (!operation || operation.token !== token || operation.retryAt > Date.now()) continue;
          // Hibernated operations admitted before this flag was stored still need classification.
          if (operation.settled && this.env.CATALOG_BACKEND === "d1" && this.env.DB &&
              !(operation.volatile ??= selectsJobs(operation.payload))) {
            if (generation === undefined) {
              generation = null;
              try {
                const ns = this.env.SUBSCRIPTIONS;
                const response = await ns.get(ns.idFromName("generation")).fetch("https://subscription.internal/generation");
                if (response.ok) generation = (await response.json()).generation ?? null;
              } catch { /* Retry on the next alarm without dropping the subscription. */ }
              operations = await this.ctx.storage.get(key);
              operation = operations?.[id];
              if (!operation || operation.token !== token || operation.retryAt > Date.now()) continue;
            }
            if (operation.settled && (!generation || operation.generation === generation)) continue;
          }
          await this.emit(ws,state,id,operation);
          operations = null;
        }
        if (state.initialized) this.send(ws,state.protocol === "graphql-transport-ws" ? "ping" : "ka");
      } catch {
        // A socket can close during an awaited fetch. Keep other clients running.
        await this.terminate(ws,state,1011,"Connection failed");
      }
    }
    if (active && this.ctx.getWebSockets().length) await this.ctx.storage.setAlarm(Date.now()+(busy?INTERVAL:30000));
  }
  async webSocketClose(ws,code) {
    await this.terminate(ws,ws.deserializeAttachment(),code);
  }
  async webSocketError(ws) {
    await this.terminate(ws,ws.deserializeAttachment(),1011,"Connection failed");
  }
}
