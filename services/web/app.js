// Mini Claude web UI: plain JS, no build step.
//
// Streaming: POST /api/chats/{id}/messages returns server-sent events; we read the
// body with fetch + ReadableStream (EventSource cannot POST). Stop = abort the fetch
// (the gateway sees the disconnect and frees the model slot) + POST /stop as a backstop
// for proxies that do not pass the disconnect through.
"use strict";

const $ = (sel) => document.querySelector(sel);
const state = {
  config: null, token: null, username: null, refreshToken: null,
  chats: [], current: null, messages: [], streaming: null, searchTimer: null, usage: null,
};

// ------------------------------------------------------------------ API
async function api(path, opts = {}) {
  const headers = Object.assign({ "Content-Type": "application/json" }, opts.headers || {});
  if (state.token) headers.Authorization = "Bearer " + state.token;
  const res = await fetch(path, Object.assign({}, opts, { headers }));
  if (res.status === 401 && !opts._retried && (await reauth())) {
    return api(path, Object.assign({}, opts, { _retried: true }));
  }
  return res;
}

async function json(path, opts) {
  const res = await api(path, opts);
  if (!res.ok) throw await httpError(res);
  return res.status === 204 ? null : res.json();
}

async function httpError(res) {
  let detail = res.statusText;
  try {
    const body = await res.json();
    detail = typeof body.detail === "string" ? body.detail : (body.detail && (body.detail.detail || body.detail.reason)) || body.error || detail;
  } catch (_) { /* not JSON */ }
  const err = new Error(detail || "HTTP " + res.status);
  err.status = res.status;
  err.retryAfter = Number(res.headers.get("Retry-After")) || 0;
  return err;
}

// ------------------------------------------------------------------ auth
const cognito = (target, body) =>
  fetch("https://cognito-idp." + state.config.region + ".amazonaws.com/", {
    method: "POST",
    headers: { "Content-Type": "application/x-amz-json-1.1", "X-Amz-Target": "AWSCognitoIdentityProviderService." + target },
    body: JSON.stringify(body),
  }).then(async (r) => { const j = await r.json(); if (!r.ok) throw new Error(j.message || j.__type); return j; });

function saveSession() {
  localStorage.setItem("mcc.session", JSON.stringify({ token: state.token, username: state.username, refreshToken: state.refreshToken }));
}

async function reauth() {
  try {
    if (state.config.mode === "local" && state.username) {          // dev tokens die with the gateway process
      const r = await fetch("/auth/dev-login", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ username: state.username }) });
      if (!r.ok) return false;
      state.token = (await r.json()).token; saveSession(); return true;
    }
    if (state.config.mode === "cognito" && state.refreshToken) {
      const out = await cognito("InitiateAuth", { AuthFlow: "REFRESH_TOKEN_AUTH", ClientId: state.config.client_id, AuthParameters: { REFRESH_TOKEN: state.refreshToken } });
      state.token = out.AuthenticationResult.AccessToken; saveSession(); return true;
    }
  } catch (_) { /* fall through to the login dialog */ }
  showLogin();
  return false;
}

function showLogin(message) {
  const local = state.config.mode === "local";
  $("#login-mode").textContent = local ? "Local development mode: pick any name. Your chats are stored under it." : "Sign in with your email and password.";
  $("#email-row").firstChild.textContent = local ? "Name " : "Email ";
  $("#password-row").hidden = local;
  $("#signup").hidden = local;
  $("#login-error").hidden = !message;
  $("#login-error").textContent = message || "";
  if (!$("#login").open) $("#login").showModal();
}

async function submitLogin(ev) {
  ev.preventDefault();
  const user = $("#login-user").value.trim(), pass = $("#login-pass").value, code = $("#login-code").value.trim();
  try {
    if (state.config.mode === "local") {
      const r = await fetch("/auth/dev-login", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ username: user }) });
      if (!r.ok) throw await httpError(r);
      const j = await r.json();
      state.token = j.token; state.username = j.username;
    } else {
      if (!$("#code-row").hidden && code) {
        await cognito("ConfirmSignUp", { ClientId: state.config.client_id, Username: user, ConfirmationCode: code });
        $("#code-row").hidden = true;
      }
      const out = await cognito("InitiateAuth", { AuthFlow: "USER_PASSWORD_AUTH", ClientId: state.config.client_id, AuthParameters: { USERNAME: user, PASSWORD: pass } });
      state.token = out.AuthenticationResult.AccessToken; state.refreshToken = out.AuthenticationResult.RefreshToken; state.username = user;
    }
    saveSession();
    $("#login").close();
    $("#user-name").textContent = state.username;
    await loadChats();
  } catch (e) {
    showLogin(e.message);
  }
}

async function signup() {
  const user = $("#login-user").value.trim(), pass = $("#login-pass").value;
  try {
    await cognito("SignUp", { ClientId: state.config.client_id, Username: user, Password: pass, UserAttributes: [{ Name: "email", Value: user }] });
    $("#code-row").hidden = false;
    showLogin("Check your email for a confirmation code, enter it, then Sign in.");
  } catch (e) { showLogin(e.message); }
}

function logout() {
  localStorage.removeItem("mcc.session");
  Object.assign(state, { token: null, username: null, refreshToken: null, chats: [], current: null, messages: [], usage: null });
  renderChatList(); renderMessages(); renderUsage(null);
  showLogin();
}

// ------------------------------------------------------------------ chats
async function loadChats() {
  const data = await json("/api/chats?limit=100");
  state.chats = data.chats;
  renderChatList();
  refreshUsage();
}

function renderChatList(results) {
  const nav = $("#chat-list");
  nav.textContent = "";
  if (results) {
    const head = document.createElement("div");
    head.className = "chat-section";
    head.textContent = results.length ? "Search results" : "No matches";
    nav.appendChild(head);
    results.forEach((r) => nav.appendChild(chatItem({ chat_id: r.chat_id, title: r.title }, r.snippet)));
    return;
  }
  let lastGroup = null;
  for (const chat of state.chats) {
    const group = dayGroup(chat.updated);
    if (group !== lastGroup) {
      const head = document.createElement("div");
      head.className = "chat-section"; head.textContent = group; nav.appendChild(head); lastGroup = group;
    }
    nav.appendChild(chatItem(chat));
  }
}

function dayGroup(iso) {
  const days = (Date.now() - new Date(iso).getTime()) / 86400000;
  return days < 1 ? "Today" : days < 2 ? "Yesterday" : days < 7 ? "Previous 7 days" : "Older";
}

function chatItem(chat, snippetHtml) {
  const row = document.createElement("div");
  row.className = "chat-item" + (state.current && state.current.chat_id === chat.chat_id ? " active" : "");
  const open = document.createElement("button");
  open.className = "open"; open.type = "button"; open.textContent = chat.title || "New chat";
  open.onclick = () => openChat(chat.chat_id);
  if (snippetHtml) {
    const s = document.createElement("span");
    s.className = "snippet";
    s.innerHTML = DOMPurify.sanitize(snippetHtml, { ALLOWED_TAGS: ["em"] });
    open.appendChild(s);
  }
  const menu = document.createElement("span");
  menu.className = "menu";
  const ren = iconButton("✎", "Rename", () => renameChat(chat));
  const del = iconButton("🗑", "Delete", () => deleteChat(chat));
  menu.append(ren, del);
  row.append(open, menu);
  return row;
}

function iconButton(label, title, fn) {
  const b = document.createElement("button");
  b.type = "button"; b.className = "icon-btn"; b.textContent = label; b.title = title; b.setAttribute("aria-label", title);
  b.onclick = (e) => { e.stopPropagation(); fn(); };
  return b;
}

async function openChat(chatId) {
  if (state.streaming) stopGeneration();
  const data = await json("/api/chats/" + chatId);
  state.current = data.chat;
  state.messages = data.messages;
  $("#search").value = "";
  renderChatList(); renderMessages(); refreshUsage();
  $("#app").classList.remove("sidebar-open");
  $("#input").focus();
}

async function renameChat(chat) {
  const title = prompt("Rename chat", chat.title);
  if (!title || !title.trim()) return;
  const updated = await json("/api/chats/" + chat.chat_id, { method: "PATCH", body: JSON.stringify({ title: title.trim() }) });
  if (state.current && state.current.chat_id === chat.chat_id) state.current = updated;
  await loadChats(); renderTitle();
}

async function deleteChat(chat) {
  if (!confirm('Delete "' + chat.title + '"? This cannot be undone.')) return;
  await json("/api/chats/" + chat.chat_id, { method: "DELETE" });
  if (state.current && state.current.chat_id === chat.chat_id) newChat();
  await loadChats();
}

function newChat() {
  if (state.streaming) stopGeneration();
  state.current = null; state.messages = [];
  renderChatList(); renderMessages(); refreshUsage();
  $("#input").focus();
}

// ------------------------------------------------------------------ rendering
function renderTitle() {
  $("#chat-title").textContent = state.current ? state.current.title : "New chat";
  document.title = (state.current ? state.current.title + " · " : "") + "Mini Claude";
}

function renderMessages() {
  renderTitle();
  const box = $("#messages");
  box.querySelectorAll(".msg, .notice").forEach((n) => n.remove());
  $("#empty").hidden = state.messages.length > 0 || !!state.streaming;
  const lastAssistant = [...state.messages].reverse().find((m) => m.role === "assistant");
  for (const m of state.messages) box.appendChild(messageNode(m, m === lastAssistant));
  scrollDown(true);
}

function markdown(text) {
  const html = marked.parse(text || "", { gfm: true, breaks: false });
  return DOMPurify.sanitize(html);
}

function highlight(node) {
  node.querySelectorAll("pre code").forEach((el) => {
    if (!el.dataset.hl) { hljs.highlightElement(el); el.dataset.hl = "1"; }
    const pre = el.parentElement;
    if (!pre.querySelector(".copy-code")) {
      const b = document.createElement("button");
      b.className = "copy-code"; b.type = "button"; b.textContent = "Copy";
      b.onclick = () => { navigator.clipboard.writeText(el.innerText); b.textContent = "Copied"; setTimeout(() => (b.textContent = "Copy"), 1200); };
      pre.appendChild(b);
    }
  });
}

function messageNode(m, isLastAssistant) {
  const wrap = document.createElement("div");
  wrap.className = "msg " + m.role;
  wrap.dataset.id = m.message_id || "";
  if (m.role === "user") {
    const b = document.createElement("div");
    b.className = "bubble"; b.textContent = m.content;
    wrap.appendChild(b);
    return wrap;
  }
  const body = document.createElement("div");
  body.className = "body";
  body.innerHTML = markdown(m.content);
  highlight(body);
  wrap.appendChild(body);
  wrap.appendChild(metaRow(m, isLastAssistant));
  return wrap;
}

function metaRow(m, withActions) {
  const row = document.createElement("div");
  row.className = "meta-row";
  if (m.status === "stopped") row.appendChild(tag("stopped", "warn"));
  if (m.status === "error") row.appendChild(tag("interrupted", "err"));
  if (m.status === "blocked") row.appendChild(tag("blocked", "err"));
  if (m.ttft_ms != null) row.appendChild(tag("first token " + (m.ttft_ms / 1000).toFixed(1) + " s"));
  if (m.tokens_per_second) row.appendChild(tag(Number(m.tokens_per_second).toFixed(1) + " tok/s"));
  if (m.content) row.appendChild(iconButton("⧉", "Copy", () => navigator.clipboard.writeText(m.content)));
  if (withActions && !state.streaming) row.appendChild(iconButton("↻", "Regenerate", () => send({ regenerate: true })));
  return row;
}

function tag(text, cls) {
  const t = document.createElement("span");
  t.className = "tag" + (cls ? " " + cls : ""); t.textContent = text;
  return t;
}

function notice(text) {
  const n = document.createElement("div");
  n.className = "notice"; n.textContent = text;
  $("#messages").appendChild(n);
}

function scrollDown(force) {
  const box = $("#messages");
  if (force || box.scrollHeight - box.scrollTop - box.clientHeight < 160) box.scrollTop = box.scrollHeight;
}

function banner(text, kind, action) {
  const b = $("#banner");
  if (!text) { b.hidden = true; return; }
  b.className = "banner" + (kind ? " " + kind : "");
  b.textContent = text;
  if (action) {
    const btn = document.createElement("button");
    btn.className = "btn btn-small"; btn.type = "button"; btn.textContent = action.label; btn.onclick = action.fn;
    b.appendChild(btn);
  }
  b.hidden = false;
}

// ------------------------------------------------------------------ send + stream
function setStreaming(on) {
  $("#send").hidden = on; $("#stop").hidden = !on;
}

async function send({ regenerate = false, text = null, attempt = 0, clientMsgId = null } = {}) {
  if (state.streaming) return;
  const input = $("#input");
  const content = regenerate ? "" : (text != null ? text : input.value.trim());
  if (!regenerate && !content) return;
  banner(null);
  if (!state.current) {
    state.current = await json("/api/chats", { method: "POST", body: JSON.stringify({}) });
    state.chats.unshift(state.current); renderChatList();
  }
  const chatId = state.current.chat_id;
  const id = clientMsgId || (crypto.randomUUID ? crypto.randomUUID() : String(Date.now()) + Math.random().toString(16).slice(2));
  if (!regenerate && attempt === 0) {
    input.value = ""; autosize();
    state.messages.push({ role: "user", content, message_id: "pending-" + id });
  }
  if (regenerate) {
    while (state.messages.length && state.messages[state.messages.length - 1].role === "assistant") state.messages.pop();
  }
  const controller = new AbortController();
  const assistant = { role: "assistant", content: "", status: "streaming" };
  state.streaming = { controller, chatId, assistant };
  renderMessages();
  const node = messageNode(assistant, false);
  const body = node.querySelector(".body");
  body.innerHTML = '<div class="waiting"><span class="spinner"></span>Waiting for a free model slot…</div>';
  node.querySelector(".meta-row").textContent = "";
  $("#messages").appendChild(node);
  setStreaming(true); scrollDown(true);

  let retry = null, firstExchange = state.messages.filter((m) => m.role === "user").length === 1, finalMsg = null;
  try {
    const res = await api("/api/chats/" + chatId + "/messages", {
      method: "POST", signal: controller.signal,
      body: JSON.stringify({ content, client_msg_id: id, regenerate }),
    });
    if (!res.ok) {
      const err = await httpError(res);
      if (err.status === 429 || err.status === 503) retry = { after: err.retryAfter || 3, reason: err.message };
      else throw err;
    } else {
      let pending = false;
      const paint = () => { pending = false; body.innerHTML = markdown(assistant.content); body.classList.add("cursor"); scrollDown(); };
      for await (const ev of sseEvents(res)) {
        if (ev.type === "meta") {
          if (ev.dropped > 0) notice(ev.dropped + " earlier message" + (ev.dropped > 1 ? "s are" : " is") + " not in the model's context window.");
          const um = state.messages.find((m) => m.message_id === "pending-" + id);
          if (um && ev.user_message_id) um.message_id = ev.user_message_id;
          refreshUsage();                                  // limits were just charged for this answer
        } else if (ev.type === "delta") {
          assistant.content += ev.text;
          if (!pending) { pending = true; requestAnimationFrame(paint); }
        } else if (ev.type === "error") {
          if (ev.retryable && (ev.status === 429 || ev.reason === "loading" || ev.reason === "unreachable") && !assistant.content) {
            retry = { after: ev.retry_after || 5, reason: ev.reason, persisted: true };   // user turn already saved
          } else {
            banner(errorText(ev), "error", ev.retryable ? { label: "Retry", fn: () => send({ regenerate: true }) } : null);
          }
        } else if (ev.type === "done") {
          finalMsg = ev.message;
        }
      }
    }
  } catch (e) {
    if (e.name !== "AbortError") banner(e.message || "Request failed", "error");
  } finally {
    state.streaming = null;
    setStreaming(false);
  }

  if (retry && attempt < 3) {                       // retry with jitter: no synchronized stampede
    const wait = Math.round((retry.after + Math.random() * 3) * 1000);
    banner("The model is busy (" + retry.reason + "). Retrying in " + Math.round(wait / 1000) + " s…");
    renderMessages();                                  // the user turn stays on screen; same client_msg_id
    // Refused before streaming: resend the same message (same id = idempotent).
    // Refused mid-stream: the user turn is saved already, so regenerate instead of duplicating it.
    const again = retry.persisted ? { regenerate: true, attempt: attempt + 1 }
                                  : { text: content, regenerate, attempt: attempt + 1, clientMsgId: id };
    setTimeout(() => send(again), wait);
    return;
  }
  if (retry) banner("The model is still busy. Please try again in a minute.", "error");
  try {
    const data = await json("/api/chats/" + chatId);   // the server is the source of truth
    if (state.current && state.current.chat_id === chatId) { state.current = data.chat; state.messages = data.messages; renderMessages(); }
  } catch (_) {
    if (finalMsg) { state.messages.push(finalMsg); renderMessages(); }
  }
  await loadChats();
  if (firstExchange) pollTitle(chatId);
}

function errorText(ev) {
  const reasons = {
    interrupted: "The model server restarted mid-answer. The partial answer was saved.",
    timeout_first_token: "The model took too long to start answering.",
    timeout_inter_token: "The model stopped responding mid-answer.",
    context_exceeded: "This conversation no longer fits the model's context window.",
    blocked: "The answer was blocked by the safety filter.",
  };
  return reasons[ev.reason] || ("Error: " + (ev.detail || ev.reason || "unknown"));
}

async function* sseEvents(res) {
  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buf = "";
  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    buf += decoder.decode(value, { stream: true });
    let idx;
    while ((idx = buf.indexOf("\n\n")) >= 0) {
      const chunk = buf.slice(0, idx); buf = buf.slice(idx + 2);
      for (const line of chunk.split("\n")) {
        if (line.startsWith("data: ")) yield JSON.parse(line.slice(6));   // ": ping" comments are skipped
      }
    }
  }
}

function stopGeneration() {
  const s = state.streaming;
  if (!s) return;
  s.controller.abort();
  api("/api/chats/" + s.chatId + "/stop", { method: "POST" }).catch(() => {});
}

function pollTitle(chatId) {
  [4000, 10000, 20000].forEach((ms) => setTimeout(async () => {
    await loadChats();
    const c = state.chats.find((x) => x.chat_id === chatId);
    if (c && state.current && state.current.chat_id === chatId && c.title !== state.current.title) { state.current = c; renderTitle(); }
  }, ms));
}

// ------------------------------------------------------------------ usage meter
// GET /api/usage: what is left of the per-minute limits (token buckets, read without
// spending) and how full this chat's context window is. Output tokens are reserved at
// the answer's maximum while it streams; the unused part comes back when it ends.
const fmtTokens = (n) => (n >= 10000 ? Math.round(n / 1000) + "k" : n >= 1000 ? (n / 1000).toFixed(1) + "k" : String(n));

async function refreshUsage() {
  if (!state.token) return;
  const chatId = state.current && state.current.chat_id;
  try {
    state.usage = await json("/api/usage" + (chatId ? "?chat_id=" + encodeURIComponent(chatId) : ""));
  } catch (_) { return; }                             // the meter is best effort
  renderUsage(state.usage);
}

function meterRow(label, value, frac, title) {
  const row = document.createElement("div");
  row.className = "usage-row" + (frac <= 0 ? " empty-bucket" : frac < 0.2 ? " low" : "");
  row.title = title;
  const head = document.createElement("div");
  head.className = "usage-label";
  const name = document.createElement("span"); name.textContent = label;
  const val = document.createElement("span"); val.className = "muted"; val.textContent = value;
  head.append(name, val);
  const bar = document.createElement("div"); bar.className = "meter";
  const fill = document.createElement("span"); fill.style.width = Math.max(0, Math.min(1, frac)) * 100 + "%";
  bar.appendChild(fill);
  row.append(head, bar);
  return row;
}

function renderUsage(u) {
  const box = $("#usage"), ctx = $("#context-meter");
  box.hidden = !u || !u.limits_enabled;
  ctx.hidden = !u || !u.context;
  if (!u) return;
  const list = $("#usage-limits");
  list.textContent = "";
  let refill = 0;
  for (const l of u.limits) {
    const frac = l.limit ? l.remaining / l.limit : 1;
    refill = Math.max(refill, l.full_in_s);
    const title = l.full_in_s > 0 ? l.label + ": full again in " + Math.ceil(l.full_in_s) + " s" : l.label + ": full";
    list.appendChild(meterRow(l.label, fmtTokens(l.remaining) + " / " + fmtTokens(l.limit) + " left", frac, title));
  }
  $("#usage-reset").textContent = refill > 0 ? "Fully refilled in " + Math.ceil(refill) + " s" : "All limits available";
  if (u.context) {
    const c = u.context, frac = c.used / c.budget;
    ctx.className = "context-meter" + (c.dropped > 0 || frac >= 0.95 ? " full" : frac >= 0.75 ? " warn" : "");
    ctx.querySelector(".meter > span").style.width = Math.min(1, frac) * 100 + "%";
    const m = ctx.querySelector(".meter");
    m.setAttribute("aria-valuemax", String(c.budget)); m.setAttribute("aria-valuenow", String(c.used));
    ctx.querySelector(".ctx-label").textContent = "Context " + fmtTokens(c.used) + " / " + fmtTokens(c.budget)
      + (c.dropped > 0 ? " · " + c.dropped + " older message" + (c.dropped > 1 ? "s" : "") + " trimmed" : "");
    ctx.title = "This chat uses " + c.total + " tokens. Each message can carry " + c.budget + " tokens of history ("
      + c.ctx_per_slot + "-token window minus " + c.max_tokens + " reserved for the answer). Older messages are trimmed beyond that.";
  }
}

// ------------------------------------------------------------------ misc
function autosize() {
  const t = $("#input");
  t.style.height = "auto"; t.style.height = Math.min(t.scrollHeight, 240) + "px";
  const n = t.value.length;
  $("#token-hint").textContent = n > 2000 ? "~" + Math.ceil(n / 3) + " tokens" : "";
}

async function pollStatus() {
  const el = $("#model-status");
  try {
    const r = await fetch("/ready");
    const j = await r.json();
    el.className = "model-status " + (r.ok ? "ready" : "loading");
    el.querySelector(".label").textContent = r.ok ? "Model ready · " + j.free_slots + " free slot" + (j.free_slots === 1 ? "" : "s") : "Model loading…";
  } catch (_) {
    el.className = "model-status down";
    el.querySelector(".label").textContent = "Gateway unreachable";
  }
}

function onSearch() {
  clearTimeout(state.searchTimer);
  const q = $("#search").value.trim();
  if (!q) { renderChatList(); return; }
  state.searchTimer = setTimeout(async () => {
    try { renderChatList((await json("/api/search?q=" + encodeURIComponent(q))).results); }
    catch (e) { banner("Search failed: " + e.message, "error"); }
  }, 300);
}

async function init() {
  state.config = await (await fetch("/auth/config")).json();
  $("#search").hidden = !state.config.search_enabled;
  $("#composer").addEventListener("submit", (e) => { e.preventDefault(); send(); });
  $("#input").addEventListener("keydown", (e) => { if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); send(); } });
  $("#input").addEventListener("input", autosize);
  $("#stop").addEventListener("click", stopGeneration);
  $("#new-chat").addEventListener("click", newChat);
  $("#logout").addEventListener("click", logout);
  $("#search").addEventListener("input", onSearch);
  $("#login-form").addEventListener("submit", submitLogin);
  $("#signup").addEventListener("click", signup);
  $("#toggle-sidebar").addEventListener("click", () => {
    const app = $("#app");
    app.classList.toggle(window.innerWidth <= 760 ? "sidebar-open" : "sidebar-collapsed");
  });
  document.querySelectorAll(".chip").forEach((c) => c.addEventListener("click", () => send({ text: c.textContent })));
  pollStatus(); setInterval(pollStatus, 10000);
  setInterval(() => { if (!document.hidden && !state.streaming) refreshUsage(); }, 15000);

  const saved = JSON.parse(localStorage.getItem("mcc.session") || "null");
  if (saved && saved.token) {
    Object.assign(state, saved);
    $("#user-name").textContent = state.username;
    try { await loadChats(); } catch (_) { showLogin(); }
  } else {
    showLogin();
  }
}

document.addEventListener("DOMContentLoaded", init);
