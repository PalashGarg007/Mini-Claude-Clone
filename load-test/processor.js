// Artillery processor: streaming /v1/chat with time-to-first-token measurement.
// Artillery's HTTP engine only sees the whole response, so this uses Node's fetch
// to read the SSE stream and emits custom histograms per request.
"use strict";

async function streamChat(context, events) {
  const target = process.env.TARGET || context.vars.target || "http://localhost:8000";
  const start = Date.now();
  let first = null;
  let done = null;
  try {
    const res = await fetch(target + "/v1/chat", {
      method: "POST",
      headers: { "Content-Type": "application/json", "x-api-key": process.env.LLM_API_KEY || "" },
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

module.exports = { streamChat };
