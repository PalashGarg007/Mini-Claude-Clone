// Artillery processor: streaming /v1/chat with time-to-first-token measurement.
// Artillery's HTTP engine only sees the whole response, so this uses Node's fetch
// to read the SSE stream and emits custom histograms per request.
//
// Auth for every load test (addAuth / authHeaders), picked from the environment:
//   LLM_TOKEN                          -> Authorization: Bearer <token>
//   LLM_CLIENT_ID + LLM_CLIENT_SECRET  -> OAuth2 client-credentials token fetched once from
//                                         OAUTH_TOKEN_URL (default <target>/oauth2/token;
//                                         on AWS the Cognito domain's /oauth2/token)
//   LLM_API_KEY                        -> x-api-key
//   none of them                       -> no header (the gateway's V1_AUTH=open mode)
//
// checkBody counts answers that are HTTP 200 but carry {"error": ...}: once a slow
// non-streaming answer has committed to 200 (to keep the ALB's idle timer alive), a
// later failure can only show up in the body, and Artillery alone would count it as ok.
"use strict";

let tokenPromise = null;
let tokenExpiry = 0;

async function fetchToken(target) {
  const url = process.env.OAUTH_TOKEN_URL || target + "/oauth2/token";
  const basic = Buffer.from(process.env.LLM_CLIENT_ID + ":" + process.env.LLM_CLIENT_SECRET).toString("base64");
  const body = new URLSearchParams({ grant_type: "client_credentials" });
  if (process.env.OAUTH_SCOPE) body.set("scope", process.env.OAUTH_SCOPE);
  const res = await fetch(url, {
    method: "POST", body,
    headers: { Authorization: "Basic " + basic, "Content-Type": "application/x-www-form-urlencoded" },
  });
  if (res.status !== 200) throw new Error("token endpoint returned " + res.status);
  const data = await res.json();
  tokenExpiry = Date.now() + Math.max(60, (data.expires_in || 3600) - 60) * 1000;
  return data.access_token;
}

async function authHeaders(target) {
  if (process.env.LLM_TOKEN) return { Authorization: "Bearer " + process.env.LLM_TOKEN };
  if (process.env.LLM_CLIENT_ID && process.env.LLM_CLIENT_SECRET) {
    if (!tokenPromise || Date.now() > tokenExpiry) {
      tokenPromise = fetchToken(target);
      tokenPromise.catch(() => { tokenPromise = null; });
    }
    return { Authorization: "Bearer " + (await tokenPromise) };
  }
  if (process.env.LLM_API_KEY) return { "x-api-key": process.env.LLM_API_KEY };
  return {};
}

function addAuth(req, context, events, done) {
  authHeaders(context.vars.target || process.env.TARGET || "http://localhost:8000")
    .then((h) => { req.headers = Object.assign({}, req.headers, h); done(); })
    .catch((err) => { events.emit("counter", "auth.token_errors", 1); done(err); });
}

function checkBody(req, res, context, events, done) {
  if (res.statusCode === 200) {
    try {
      const data = JSON.parse(res.body);
      if (data && data.error) events.emit("counter", "v1.error_body." + (data.kind || data.error), 1);
      else events.emit("counter", "v1.ok_body", 1);
    } catch (err) {
      events.emit("counter", "v1.unparsable_body", 1);
    }
  }
  return done();
}

async function streamChat(context, events) {
  const target = process.env.TARGET || context.vars.target || "http://localhost:8000";
  const start = Date.now();
  let first = null;
  let done = null;
  try {
    const res = await fetch(target + "/v1/chat", {
      method: "POST",
      headers: Object.assign({ "Content-Type": "application/json" }, await authHeaders(target)),
      body: JSON.stringify({
        messages: [{ role: "user", content: context.vars.prompt || "Explain a load balancer." }],
        max_tokens: Number(context.vars.maxTokens || 120), stream: true, user_id: "artillery-ttft",
      }),
    });
    events.emit("counter", "stream.codes." + res.status, 1);
    if (res.status !== 200) {
      await res.text();
      return;
    }
    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buf = "";
    for (;;) {
      const { value, done: end } = await reader.read();
      if (end) break;
      buf += decoder.decode(value, { stream: true });
      let i;
      while ((i = buf.indexOf("\n\n")) >= 0) {
        const chunk = buf.slice(0, i); buf = buf.slice(i + 2);
        if (!chunk.startsWith("data: ")) continue;                 // ": ping" heartbeats
        const ev = JSON.parse(chunk.slice(6));
        if (ev.type === "delta" && first === null) first = Date.now() - start;
        if (ev.type === "done" || ev.type === "error") done = ev;
      }
    }
    const total = Date.now() - start;
    if (first !== null) events.emit("histogram", "ttft_ms", first);
    events.emit("histogram", "total_ms", total);
    if (done && done.type === "done" && done.tokens_per_second) {
      events.emit("histogram", "tokens_per_second", done.tokens_per_second);
      events.emit("counter", "output_tokens", done.output_tokens || 0);
    } else {
      events.emit("counter", "stream_errors", 1);
    }
  } catch (err) {
    events.emit("counter", "stream_errors", 1);
  }
}

module.exports = { streamChat, addAuth, checkBody, authHeaders };
