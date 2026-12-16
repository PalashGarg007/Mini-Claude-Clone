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
  projects: [], project: null, projectChats: [], instrMax: 500,   // project = the open project page
  files: [], fileLimits: null, hasMore: false, summary: null,       // hasMore: the chat has earlier messages not loaded yet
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
    var reason = (body.detail && body.detail.reason) || body.error, resetAt = body.detail && body.detail.reset_at;
  } catch (_) { /* not JSON */ }
  const err = new Error(detail || "HTTP " + res.status);
  err.status = res.status;
  err.reason = reason; err.resetAt = resetAt;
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
  Object.assign(state, { token: null, username: null, refreshToken: null, chats: [], current: null, messages: [], usage: null,
                         projects: [], project: null, projectChats: [] });
  renderChatList(); renderMessages(); renderUsage(null);
  showLogin();
}

// ------------------------------------------------------------------ chats
async function loadChats() {
  const [data, pj] = await Promise.all([json("/api/chats?limit=100"), json("/api/projects")]);
  state.chats = data.chats;
  state.projects = pj.projects; state.instrMax = pj.instructions_max_tokens;
  renderChatList();
  refreshUsage();
}

function renderChatList(results) {
  // background refreshes (titles, usage) must not wipe the results of an active search
  if (results === undefined && $("#search").value.trim() && state.searchResults) results = state.searchResults;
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
  const ph = document.createElement("div");
  ph.className = "chat-section with-action";
  const phLabel = document.createElement("span"); phLabel.textContent = "Projects";
  ph.append(phLabel, iconButton("+", "New project", createProject));
  nav.appendChild(ph);
  for (const p of state.projects) nav.appendChild(projectItem(p));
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

function chatItem(chat, snippetHtml, { showProject = true, date = false } = {}) {
  const row = document.createElement("div");
  row.className = "chat-item" + (state.current && state.current.chat_id === chat.chat_id ? " active" : "");
  const open = document.createElement("button");
  open.className = "open"; open.type = "button"; open.textContent = chat.title || "New chat";
  open.onclick = () => openChat(chat.chat_id);
  const project = showProject && projectOf(chat);
  if (project) {
    const t = document.createElement("span");
    t.className = "project-tag"; t.textContent = project.name;
    open.appendChild(t);
  }
  if (date && chat.updated) {
    const d = document.createElement("span");
    d.className = "date"; d.textContent = new Date(chat.updated).toLocaleDateString();
    row.appendChild(d);
  }
  if (snippetHtml) {
    const s = document.createElement("span");
    s.className = "snippet";
    s.innerHTML = DOMPurify.sanitize(snippetHtml, { ALLOWED_TAGS: ["em"] });
    open.appendChild(s);
  }
  row.prepend(open);
  row.append(rowMenu("Chat options", [
    { icon: "✎", label: "Rename", fn: () => renameChat(chat) },
    { icon: "⇄", label: "Move to project", fn: () => moveChat(chat) },
    { icon: "⤓", label: "Export", fn: () => exportChat(chat) },
    { icon: "🗑", label: "Delete", fn: () => deleteChat(chat), danger: true },
  ]));
  return row;
}

function projectItem(p) {
  const row = document.createElement("div");
  row.className = "chat-item project-item" + (state.project && state.project.project_id === p.project_id ? " active" : "");
  const open = document.createElement("button");
  open.className = "open"; open.type = "button"; open.textContent = p.name;
  open.onclick = () => openProject(p.project_id);
  row.append(open, rowMenu("Project options", [
    { icon: "✎", label: "Rename", fn: () => renameProject(p) },
    { icon: "🗑", label: "Delete", fn: () => deleteProject(p), danger: true },
  ]));
  return row;
}

// ------------------------------------------------------------------ row menu (⋯)
// One "⋯" button per row opens a small menu. It is placed with position: fixed next to the
// button (so the sidebar's scrolling never clips it) and closes on an outside click, Escape,
// scrolling or resizing. Arrow keys move between items.
let openMenu = null;

function closeRowMenu(refocus) {
  if (!openMenu) return;
  const { btn, pop } = openMenu;
  openMenu = null;
  pop.remove();
  btn.setAttribute("aria-expanded", "false");
  const row = btn.closest(".chat-item");
  if (row) row.classList.remove("menu-open");
  if (refocus) btn.focus();
}

function rowMenu(label, items) {
  const btn = document.createElement("button");
  btn.type = "button"; btn.className = "icon-btn more-btn"; btn.textContent = "⋯";
  btn.title = label; btn.setAttribute("aria-label", label);
  btn.setAttribute("aria-haspopup", "menu"); btn.setAttribute("aria-expanded", "false");
  btn.onclick = (e) => {
    e.stopPropagation();
    const same = openMenu && openMenu.btn === btn;
    closeRowMenu();
    if (!same) showRowMenu(btn, items);
  };
  return btn;
}

function showRowMenu(btn, items) {
  const pop = document.createElement("div");
  pop.className = "row-menu"; pop.setAttribute("role", "menu");
  items.forEach((it, i) => {
    if (it.danger && i > 0) { const sep = document.createElement("div"); sep.className = "row-menu-sep"; pop.appendChild(sep); }
    const b = document.createElement("button");
    b.type = "button"; b.className = "row-menu-item" + (it.danger ? " danger" : ""); b.setAttribute("role", "menuitem");
    const ico = document.createElement("span"); ico.className = "ico"; ico.setAttribute("aria-hidden", "true"); ico.textContent = it.icon;
    const txt = document.createElement("span"); txt.textContent = it.label;
    b.append(ico, txt);
    b.onclick = (e) => { e.stopPropagation(); closeRowMenu(); it.fn(); };
    pop.appendChild(b);
  });
  pop.addEventListener("keydown", (e) => {
    const all = [...pop.querySelectorAll(".row-menu-item")], i = all.indexOf(document.activeElement);
    if (e.key === "ArrowDown" || e.key === "ArrowUp") {
      e.preventDefault();
      all[(i + (e.key === "ArrowDown" ? 1 : all.length - 1)) % all.length].focus();
    } else if (e.key === "Escape") { e.preventDefault(); closeRowMenu(true); }
    else if (e.key === "Tab") closeRowMenu();
  });
  document.body.appendChild(pop);
  const r = btn.getBoundingClientRect(), w = pop.offsetWidth, h = pop.offsetHeight;
  const left = Math.min(Math.max(8, r.right - w), window.innerWidth - w - 8);
  const top = r.bottom + 4 + h > window.innerHeight - 8 ? r.top - h - 4 : r.bottom + 4;   // open upward near the bottom
  pop.style.left = left + "px"; pop.style.top = Math.max(8, top) + "px";
  btn.setAttribute("aria-expanded", "true");
  const row = btn.closest(".chat-item");
  if (row) row.classList.add("menu-open");
  openMenu = { btn, pop };
  pop.querySelector(".row-menu-item").focus();
}

document.addEventListener("click", (e) => { if (openMenu && !openMenu.pop.contains(e.target)) closeRowMenu(); });
document.addEventListener("keydown", (e) => { if (e.key === "Escape" && openMenu) closeRowMenu(true); });
window.addEventListener("resize", () => closeRowMenu());
document.addEventListener("scroll", () => closeRowMenu(), true);

const projectOf = (chat) => chat && chat.project_id ? state.projects.find((p) => p.project_id === chat.project_id) : null;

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
  state.hasMore = !!data.has_more;
  state.summary = data.summary || null;
  state.project = null;
  $("#search").value = "";
  renderChatList(); renderMessages(); refreshUsage();
  $("#app").classList.remove("sidebar-open");
  $("#input").focus();
}

// ------------------------------------------------------------------ dialogs
// One styled modal for every rename / create / confirm / move (instead of the browser's
// prompt() and confirm()). onSubmit runs while the dialog stays open: if it throws (the
// server said 409, 413, ...), the error shows in the dialog and nothing is lost.
// Enter saves (Ctrl/Cmd+Enter in a text area), Escape or a click outside cancels.
function modal({ title, message = "", fields = [], confirm = "Save", danger = false, onSubmit = null }) {
  return new Promise((resolve) => {
    const dlg = $("#modal"), form = $("#modal-form"), box = $("#modal-fields"), ok = $("#modal-ok"), err = $("#modal-error");
    $("#modal-title").textContent = title;
    $("#modal-message").textContent = message;
    $("#modal-message").hidden = !message;
    err.hidden = true; err.textContent = "";
    box.textContent = "";
    ok.textContent = confirm;
    ok.className = "btn " + (danger ? "btn-danger" : "btn-primary");
    let busy = false, done = false;
    const inputs = fields.map((f) => {
      const label = document.createElement("label");
      const caption = document.createElement("span");
      caption.className = "field-label"; caption.textContent = f.label;
      if (!f.required && f.type !== "select") {
        const opt = document.createElement("span"); opt.className = "muted"; opt.textContent = " (optional)"; caption.appendChild(opt);
      }
      let el;
      if (f.type === "select") {
        el = document.createElement("select");
        for (const [value, text] of f.options) {
          const o = document.createElement("option"); o.value = value; o.textContent = text; el.appendChild(o);
        }
      } else if (f.multiline) {
        el = document.createElement("textarea"); el.rows = f.rows || 4;
      } else {
        el = document.createElement("input"); el.type = "text"; el.autocomplete = "off";
      }
      el.name = f.name;
      el.value = f.value || "";
      if (f.placeholder) el.placeholder = f.placeholder;
      if (f.maxLength) el.maxLength = f.maxLength;
      label.append(caption, el);
      if (f.hint) { const h = document.createElement("span"); h.className = "muted small"; h.textContent = f.hint; label.appendChild(h); }
      box.appendChild(label);
      return [f, el];
    });
    const values = () => Object.fromEntries(inputs.map(([f, el]) => [f.name, f.type === "select" ? el.value : el.value.trim()]));
    const valid = () => inputs.every(([f, el]) => !f.required || el.value.trim());
    const update = () => { ok.disabled = busy || !valid(); dlg.classList.toggle("busy", busy); };
    const finish = (result) => {
      if (done) return;
      done = true;
      form.onsubmit = dlg.oncancel = dlg.onclick = null;
      dlg.close();
      resolve(result);
    };
    inputs.forEach(([, el]) => {
      el.addEventListener("input", () => { err.hidden = true; update(); });
      if (el.tagName === "TEXTAREA") {
        el.addEventListener("keydown", (e) => { if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) { e.preventDefault(); form.requestSubmit(); } });
      }
    });
    form.onsubmit = async (e) => {
      e.preventDefault();
      if (busy || !valid()) return;
      if (!onSubmit) { finish(fields.length ? values() : true); return; }
      busy = true; update();
      try {
        const r = await onSubmit(values());
        finish(r == null ? true : r);
      } catch (e2) {
        err.textContent = e2.message || "Something went wrong"; err.hidden = false;
        busy = false; update();
      }
    };
    $("#modal-cancel").onclick = () => { if (!busy) finish(null); };
    dlg.oncancel = (e) => { e.preventDefault(); if (!busy) finish(null); };       // Escape
    dlg.onclick = (e) => { if (e.target === dlg && !busy) finish(null); };         // click on the backdrop
    update();
    dlg.showModal();
    const first = inputs.length && inputs[0][1];
    if (first) { first.focus(); if (first.select && first.tagName === "INPUT") first.select(); } else ok.focus();
  });
}

async function renameChat(chat) {
  const updated = await modal({
    title: "Rename chat",
    fields: [{ name: "title", label: "Title", value: chat.title, required: true, maxLength: 120 }],
    onSubmit: ({ title }) => title === chat.title ? null
      : json("/api/chats/" + chat.chat_id, { method: "PATCH", body: JSON.stringify({ title }) }),
  });
  if (!updated || updated === true) return;
  if (state.current && state.current.chat_id === chat.chat_id) state.current = updated;
  await loadChats(); renderTitle(); await refreshProjectView();
}

// ------------------------------------------------------------------ export
// The download needs the Authorization header, so it is fetched and saved from a blob
// (a plain <a href> cannot carry the token).
async function download(path, fallbackName) {
  const res = await api(path);
  if (!res.ok) throw await httpError(res);
  const blob = await res.blob();
  const name = ((res.headers.get("Content-Disposition") || "").match(/filename="([^"]+)"/) || [])[1] || fallbackName;
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob); a.download = name;
  document.body.appendChild(a); a.click(); a.remove();
  setTimeout(() => URL.revokeObjectURL(a.href), 10000);
}

async function exportChat(chat) {
  await modal({
    title: "Export chat", confirm: "Download", message: "“" + chat.title + "”",
    fields: [{ name: "format", label: "Format", type: "select", value: "md",
               options: [["md", "Markdown (.md): easy to read"], ["json", "JSON (.json): every field, for other tools"]] }],
    onSubmit: ({ format }) => download("/api/chats/" + chat.chat_id + "/export?format=" + format, "chat." + format),
  });
}

async function exportAccount() {
  await modal({
    title: "Export your data", confirm: "Download",
    message: "One JSON file with every chat (all messages) and every project (instructions and file text).",
    onSubmit: () => download("/api/export", "mini-claude-export.json"),
  });
}

async function deleteChat(chat) {
  const ok = await modal({
    title: "Delete chat?", confirm: "Delete", danger: true,
    message: "“" + chat.title + "” and all of its messages will be deleted. This cannot be undone.",
    onSubmit: () => json("/api/chats/" + chat.chat_id, { method: "DELETE" }),
  });
  if (!ok) return;
  if (state.current && state.current.chat_id === chat.chat_id) newChat();
  await loadChats(); await refreshProjectView();
}

async function loadEarlier() {
  const chat = state.current, first = state.messages.find((m) => m.message_id && !m.message_id.startsWith("pending-"));
  if (!chat || !first) return;
  const box = $("#messages"), fromBottom = box.scrollHeight - box.scrollTop;
  const data = await json("/api/chats/" + chat.chat_id + "?before=" + encodeURIComponent(first.message_id));
  if (!state.current || state.current.chat_id !== chat.chat_id) return;
  state.messages = data.messages.concat(state.messages);
  state.hasMore = !!data.has_more;
  renderMessages();
  box.scrollTop = box.scrollHeight - fromBottom;     // keep the view where it was
}

function newChat() {
  if (state.streaming) stopGeneration();
  state.current = null; state.messages = []; state.project = null; state.hasMore = false; state.summary = null;
  renderChatList(); renderMessages(); refreshUsage();
  $("#input").focus();
}

// ------------------------------------------------------------------ projects
// A project groups chats and adds its instructions to the system prompt of each of
// them. The gateway counts the instructions exactly when they are saved and refuses
// them (413) above the cap, because they share the 4,096-token window with the chat.
async function openProject(projectId) {
  if (state.streaming) stopGeneration();
  const data = await json("/api/projects/" + projectId);
  state.project = data.project; state.projectChats = data.chats; state.instrMax = data.instructions_max_tokens;
  state.files = data.files; state.fileLimits = data.knowledge_limits;
  state.current = null; state.messages = [];
  $("#search").value = "";
  renderChatList(); renderMessages(); refreshUsage();
  $("#app").classList.remove("sidebar-open");
}

async function refreshProjectView() {
  if (!state.project || state.current) return;
  try { await openProject(state.project.project_id); } catch (_) { newChat(); }   // deleted meanwhile
}

async function createProject() {
  const p = await modal({
    title: "New project", confirm: "Create project",
    fields: [
      { name: "name", label: "Name", required: true, maxLength: 80, placeholder: "e.g. Database course" },
      { name: "instructions", label: "Instructions", multiline: true, rows: 4, maxLength: 8000,
        placeholder: "How should the model behave in this project? e.g. “You are a SQL tutor. Answer with short examples.”",
        hint: "Added to every chat in the project. You can change them later." },
    ],
    onSubmit: (v) => json("/api/projects", { method: "POST", body: JSON.stringify(v) }),
  });
  if (!p || p === true) return;
  await loadChats();
  await openProject(p.project_id);
}

async function renameProject(p) {
  const updated = await modal({
    title: "Rename project",
    fields: [{ name: "name", label: "Name", value: p.name, required: true, maxLength: 80 }],
    onSubmit: ({ name }) => name === p.name ? null
      : json("/api/projects/" + p.project_id, { method: "PATCH", body: JSON.stringify({ name }) }),
  });
  if (!updated || updated === true) return;
  if (state.project && state.project.project_id === p.project_id) state.project = updated;
  await loadChats(); renderMessages();
}

async function deleteProject(p) {
  const ok = await modal({
    title: "Delete project?", confirm: "Delete project", danger: true,
    message: "“" + p.name + "” will be deleted with all of its chats and files. This cannot be undone.",
    onSubmit: () => json("/api/projects/" + p.project_id, { method: "DELETE" }),
  });
  if (!ok) return;
  const here = (state.project && state.project.project_id === p.project_id)
    || (state.current && state.current.project_id === p.project_id);
  if (here) newChat();
  await loadChats();
  setTimeout(loadChats, 2500);                       // the worker removes the chats in the background
}

// rough until saved; + the ~26-token header the gateway puts before the instructions
const estimateTokens = (text) => ((text || "").trim() ? Math.ceil(text.trim().length / 3.5) + 26 : 0);

function renderInstructionCount() {
  const ta = $("#project-instructions"), p = state.project;
  if (!p) return;
  const changed = ta.value.trim() !== (p.instructions || "");
  const n = changed ? estimateTokens(ta.value) : p.instructions_tokens;
  const el = $("#instr-count");
  el.textContent = (changed ? "~" : "") + n + " / " + state.instrMax + " tokens" + (changed ? " (estimate)" : "");
  el.classList.toggle("over", n > state.instrMax);
  $("#instr-save").disabled = !changed;
}

async function saveInstructions() {
  const p = state.project, status = $("#instr-status");
  if (!p) return;
  status.textContent = "Saving…"; status.classList.remove("over");
  try {
    const updated = await json("/api/projects/" + p.project_id, {
      method: "PATCH", body: JSON.stringify({ instructions: $("#project-instructions").value }) });
    state.project = updated;
    $("#project-instructions").value = updated.instructions;
    status.textContent = "Saved. New messages in this project use them.";
    const i = state.projects.findIndex((x) => x.project_id === updated.project_id);
    if (i >= 0) state.projects[i] = updated;
  } catch (e) {
    status.textContent = e.message; status.classList.add("over");
  }
  renderInstructionCount();
}

function renderProject() {
  const p = state.project;
  $("#project-name").textContent = p.name;
  const ta = $("#project-instructions");
  if (ta.dataset.project !== p.project_id) {        // keep unsaved edits while the view re-renders
    ta.value = p.instructions || ""; ta.dataset.project = p.project_id; $("#instr-status").textContent = "";
  }
  renderInstructionCount();
  renderFiles();
  const list = $("#project-chats");
  list.textContent = "";
  for (const c of state.projectChats) list.appendChild(chatItem(c, null, { showProject: false, date: true }));
  if (!state.projectChats.length) {
    const n = document.createElement("div");
    n.className = "empty-note"; n.textContent = "No chats yet. Type below to start the first one.";
    list.appendChild(n);
  }
}

// ------------------------------------------------------------------ project files
const fmtBytes = (n) => (n >= 1048576 ? (n / 1048576).toFixed(1) + " MB" : n >= 1024 ? Math.ceil(n / 1024) + " KB" : n + " B");

function renderFiles() {
  const list = $("#file-list"), lim = state.fileLimits;
  list.textContent = "";
  for (const f of state.files) {
    const row = document.createElement("div");
    row.className = "file-row";
    const name = document.createElement("span"); name.className = "fname"; name.textContent = f.name; name.title = f.name;
    const meta = document.createElement("span"); meta.className = "fmeta";
    meta.textContent = f.status === "ready" ? fmtBytes(f.bytes) + " · " + f.chunks + " passage" + (f.chunks === 1 ? "" : "s") : "processing…";
    row.append(name, meta, iconButton("🗑", "Delete file", () => deleteFile(f)));
    list.appendChild(row);
  }
  if (!state.files.length) {
    const n = document.createElement("div"); n.className = "empty-note"; n.textContent = "No files yet.";
    list.appendChild(n);
  }
  if (lim) {
    const used = state.files.reduce((a, f) => a + f.bytes, 0);
    $("#files-usage").textContent = fmtBytes(used) + " / " + fmtBytes(lim.max_project_kb * 1024) + " · "
      + state.files.length + " / " + lim.max_files + " files";
    $("#file-add").disabled = state.files.length >= lim.max_files;
  }
}

async function uploadFiles(fileList) {
  const p = state.project, status = $("#files-status"), lim = state.fileLimits;
  if (!p) return;
  const errors = [];
  for (const file of fileList) {
    if (lim && file.size > lim.max_file_kb * 1024) { errors.push(file.name + ": larger than " + lim.max_file_kb + " KB"); continue; }
    status.classList.remove("over"); status.textContent = "Uploading " + file.name + "…";
    try {
      const content = await file.text();
      if (content.includes("\u0000")) { errors.push(file.name + ": not a text file"); continue; }
      await json("/api/projects/" + p.project_id + "/files", { method: "POST", body: JSON.stringify({ name: file.name, content }) });
    } catch (e) { errors.push(file.name + ": " + e.message); }
  }
  $("#file-input").value = "";
  if (state.project && state.project.project_id === p.project_id) await openProject(p.project_id);
  status.textContent = errors.length ? errors.join("; ") : "Added. New messages in this project can use them.";
  status.classList.toggle("over", errors.length > 0);
}

async function deleteFile(f) {
  const pid = state.project.project_id;
  const ok = await modal({
    title: "Remove file?", confirm: "Remove", danger: true,
    message: "“" + f.name + "” will be removed from this project. Chats in the project stop using it right away.",
    onSubmit: () => json("/api/projects/" + pid + "/files/" + f.file_id, { method: "DELETE" }),
  });
  if (ok && state.project && state.project.project_id === pid) await openProject(pid);
}

function sourcesRow(list) {
  const row = document.createElement("div");
  row.className = "sources";
  row.appendChild(document.createTextNode("Sources:"));
  for (const s of list) {
    const t = document.createElement("span");
    t.className = "src"; t.textContent = s.name + " · part " + s.part;
    t.title = "Passage " + s.part + " of " + s.name + " was added to the prompt (keyword score " + s.score + ")";
    row.appendChild(t);
  }
  return row;
}

async function moveChat(chat) {
  if (!state.projects.length) {
    const go = await modal({ title: "No projects yet", confirm: "New project",
                             message: "Create a project first, then move chats into it." });
    if (go) await createProject();
    return;
  }
  const updated = await modal({
    title: "Move chat", confirm: "Move", message: "“" + chat.title + "”",
    fields: [{ name: "project_id", label: "Project", type: "select", value: chat.project_id || "",
               options: [["", "No project"], ...state.projects.map((p) => [p.project_id, p.name])] }],
    onSubmit: ({ project_id }) => (project_id || null) === (chat.project_id || null) ? null
      : json("/api/chats/" + chat.chat_id, { method: "PATCH", body: JSON.stringify({ project_id: project_id || null }) }),
  });
  if (!updated || updated === true) return;
  if (state.current && state.current.chat_id === chat.chat_id) state.current = updated;
  await loadChats(); renderTitle(); await refreshProjectView();
}

// ------------------------------------------------------------------ rendering
function renderTitle() {
  const onProject = state.project && !state.current;
  const project = onProject ? null : projectOf(state.current);
  const title = onProject ? state.project.name : state.current ? state.current.title : "New chat";
  $("#chat-title").textContent = title;
  $("#crumb-project").hidden = $("#crumb-sep").hidden = !project;
  if (project) $("#crumb-project").textContent = project.name;
  document.title = (state.current || onProject ? title + " · " : "") + "Mini Claude";
}

function renderMessages() {
  renderTitle();
  const onProject = !!(state.project && !state.current);
  $("#project-view").hidden = !onProject;
  $("#messages").hidden = onProject;
  $("#input").placeholder = onProject ? "Start a chat in " + state.project.name + "…" : "Message Mini Claude…";
  if (onProject) renderProject();
  const box = $("#messages");
  box.querySelectorAll(".msg, .notice").forEach((n) => n.remove());
  $("#empty").hidden = state.messages.length > 0 || !!state.streaming;
  const lastAssistant = [...state.messages].reverse().find((m) => m.role === "assistant");
  if (state.summary && state.current) {               // what the model gets instead of the trimmed turns
    const d = document.createElement("details");
    d.className = "notice summary-note";
    const sm = document.createElement("summary");
    sm.textContent = "Earlier messages, summarized for the model";
    const p = document.createElement("p");
    p.textContent = state.summary.text;
    const small = document.createElement("span");
    small.className = "muted small"; small.textContent = "Written automatically by the model; it may miss details.";
    d.append(sm, p, small);
    box.appendChild(d);
  }
  if (state.hasMore && state.current) {
    const b = document.createElement("button");
    b.type = "button"; b.className = "btn btn-small notice earlier"; b.textContent = "Show earlier messages";
    b.onclick = () => loadEarlier().catch((e) => banner(e.message, "error"));
    box.appendChild(b);
  }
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
  if (m.sources && m.sources.length) wrap.appendChild(sourcesRow(m.sources));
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
    const projectId = state.project ? state.project.project_id : undefined;   // started from a project page
    state.current = await json("/api/chats", { method: "POST", body: JSON.stringify({ project_id: projectId }) });
    state.project = null;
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
      if (err.reason === "quota" || err.reason === "read_only") throw err;      // hours, or maintenance: no auto-retry
      if (err.status === 429 || err.status === 503) retry = { after: err.retryAfter || 3, reason: err.message };
      else throw err;
    } else {
      let pending = false, deltas = 0, gotDone = false, metaSeen = false;
      const paint = () => { pending = false; body.innerHTML = markdown(assistant.content); body.classList.add("cursor"); scrollDown(); };
      const consume = async (r) => { for await (const ev of sseEvents(r)) handle(ev); };
      const handle = (ev) => {
        if (ev.type === "meta") {
          if (metaSeen) return;                            // sent again on resume
          metaSeen = true;
          if (ev.dropped > 0) notice(ev.dropped + " earlier message" + (ev.dropped > 1 ? "s are" : " is") + " not in the model's context window.");
          else if (ev.older) notice("Earlier messages are not in the model's context window.");
          if (ev.summary) notice("The model sees an automatic summary of the earlier messages.");
          if (ev.brownout >= 2) notice("The model is busy, so this answer is lighter: "
            + ["", "", "without project files.", "without project files, with less history.",
               "shorter, without project files, with less history."][Math.min(4, ev.brownout)]);
          const um = state.messages.find((m) => m.message_id === "pending-" + id);
          if (um && ev.user_message_id) um.message_id = ev.user_message_id;
          if (ev.sources && ev.sources.length) node.insertBefore(sourcesRow(ev.sources), node.querySelector(".meta-row"));
          refreshUsage();                                  // limits were just charged for this answer
        } else if (ev.type === "delta") {
          deltas = ev.resumed ? ev.upto : deltas + 1;      // the missed text block covers `upto` server deltas
          assistant.content += ev.text;
          if (!pending) { pending = true; requestAnimationFrame(paint); }
        } else if (ev.type === "error") {
          if (ev.retryable && (ev.status === 429 || ev.reason === "loading" || ev.reason === "unreachable") && !assistant.content) {
            retry = { after: ev.retry_after || 5, reason: ev.reason, persisted: true };   // user turn already saved
          } else {
            banner(errorText(ev), "error", ev.retryable ? { label: "Retry", fn: () => send({ regenerate: true }) } : null);
          }
        } else if (ev.type === "done") {
          gotDone = true;
          finalMsg = ev.message;
        }
      };
      try { await consume(res); } catch (e) { if (e.name === "AbortError") throw e; }
      // The connection dropped before "done" (network blip, sleep, proxy): the answer keeps
      // generating on the server for a few seconds, so reconnect and pick up where we left off.
      for (let k = 0; k < 3 && !gotDone && !controller.signal.aborted; k++) {
        await new Promise((r) => setTimeout(r, 800 * 2 ** k));
        try {
          const r = await api("/api/chats/" + chatId + "/stream?after=" + deltas, { signal: controller.signal });
          if (r.status === 404) break;                     // finished (or given up) meanwhile: reload below
          if (r.ok) await consume(r);
        } catch (e) { if (e.name === "AbortError") throw e; }
      }
      if (!gotDone && !controller.signal.aborted) banner("The connection was lost. The answer was saved as far as it got.", "error");
    }
  } catch (e) {
    if (e.name !== "AbortError") banner(e.reason === "quota" ? quotaText(e.resetAt) : (e.message || "Request failed"), "error");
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
    if (state.current && state.current.chat_id === chatId) { state.current = data.chat; state.messages = data.messages; state.hasMore = !!data.has_more; state.summary = data.summary || null; renderMessages(); }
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

const clock = (iso) => new Date(iso).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
const quotaText = (resetAt) => "You've reached the usage limit for this 5-hour window."
  + (resetAt ? " It resets at " + clock(resetAt) + "." : "");

// The usage panel can be collapsed to one line (remembered in this browser).
function setUsageCollapsed(collapsed) {
  $("#usage").classList.toggle("collapsed", collapsed);
  $("#usage-body").hidden = collapsed;
  $("#usage-toggle").setAttribute("aria-expanded", String(!collapsed));
  localStorage.setItem("mcc.usageCollapsed", collapsed ? "1" : "0");
  renderUsageSummary(state.usage);
}

// One line for the collapsed header: the tightest limit, or when the 5-hour window resets.
function renderUsageSummary(u) {
  const el = $("#usage-summary");
  el.className = "muted";
  if (!u || !$("#usage").classList.contains("collapsed")) { el.textContent = ""; return; }
  const q = u.quota && u.quota.enabled ? u.quota : null;
  const fracs = u.limits.map((l) => (l.limit ? l.remaining / l.limit : 1));
  if (q) for (const v of [q.messages, q.output_tokens]) if (v.limit) fracs.push(Math.max(0, v.limit - v.used) / v.limit);
  const low = fracs.length ? Math.min(...fracs) : 1;
  if (q && low <= 0 && q.resets_at) el.textContent = "limit reached · resets " + clock(q.resets_at);
  else el.textContent = Math.round(low * 100) + "% left";
  if (low < 0.2) el.className = low <= 0 ? "error" : "warn-text";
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
  renderUsageSummary(u);
  const q = u.quota, win = $("#usage-window");
  win.textContent = "";
  if (q && q.enabled) {                                        // the 5-hour window (like Claude's usage limit)
    const head = document.createElement("div");
    head.className = "usage-head window-head";
    const a = document.createElement("span"); a.textContent = "This " + q.window_h + "-hour window";
    const b = document.createElement("span"); b.className = "muted";
    b.textContent = q.resets_at ? "resets " + clock(q.resets_at) : "starts with your next message";
    head.append(a, b);
    win.appendChild(head);
    for (const [label, v] of [["Messages", q.messages], ["Output tokens", q.output_tokens]]) {
      if (!v.limit) continue;
      const left = Math.max(0, v.limit - v.used);
      win.appendChild(meterRow(label, fmtTokens(left) + " / " + fmtTokens(v.limit) + " left", left / v.limit,
                                label + ": " + v.used + " used in this window" + (u.today ? "; today: " + u.today.messages + " messages, "
                                + fmtTokens(u.today.output_tokens) + " output tokens" : "")));
    }
  }
  if (u.context) {
    const c = u.context, frac = c.used / c.budget;
    const trimmed = c.dropped > 0 || c.older;
    ctx.className = "context-meter" + (trimmed || frac >= 0.95 ? " full" : frac >= 0.75 ? " warn" : "");
    ctx.querySelector(".meter > span").style.width = Math.min(1, frac) * 100 + "%";
    const m = ctx.querySelector(".meter");
    m.setAttribute("aria-valuemax", String(c.budget)); m.setAttribute("aria-valuenow", String(c.used));
    ctx.querySelector(".ctx-label").textContent = "Context " + fmtTokens(c.used) + " / " + fmtTokens(c.budget)
      + (c.dropped > 0 ? " · " + c.dropped + " older message" + (c.dropped > 1 ? "s" : "") + " trimmed"
         : c.older ? " · older messages trimmed" : "");
    ctx.title = "This chat uses " + c.total + " tokens. Each message can carry " + c.budget + " tokens of history ("
      + c.ctx_per_slot + "-token window minus " + c.max_tokens + " reserved for the answer). Older messages are trimmed beyond that."
      + (c.instructions ? " Project instructions take " + c.instructions + " of them." : "")
      + (c.knowledge_max ? " Passages from project files can add up to " + c.knowledge_max + " more per message." : "");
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
    // runtime switches: an operator message, and read-only maintenance
    const sys = $("#sysbanner"), text = j.banner || (j.read_only ? "Read-only maintenance: you can read your chats, but not send or change anything right now." : "");
    sys.textContent = text; sys.hidden = !text;
    $("#send").disabled = !!j.read_only;
    $("#send").title = j.read_only ? "Read-only maintenance" : "";
  } catch (_) {
    el.className = "model-status down";
    el.querySelector(".label").textContent = "Gateway unreachable";
  }
}

function onSearch() {
  clearTimeout(state.searchTimer);
  const q = $("#search").value.trim();
  if (!q) { state.searchResults = null; renderChatList(); return; }
  state.searchTimer = setTimeout(async () => {
    try { state.searchResults = (await json("/api/search?q=" + encodeURIComponent(q))).results; renderChatList(state.searchResults); }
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
  $("#export-all").addEventListener("click", exportAccount);
  $("#usage-toggle").addEventListener("click", () => setUsageCollapsed(!$("#usage").classList.contains("collapsed")));
  setUsageCollapsed(localStorage.getItem("mcc.usageCollapsed") === "1");
  $("#search").addEventListener("input", onSearch);
  $("#login-form").addEventListener("submit", submitLogin);
  $("#signup").addEventListener("click", signup);
  $("#crumb-project").addEventListener("click", () => state.current && state.current.project_id && openProject(state.current.project_id));
  $("#project-rename").addEventListener("click", () => state.project && renameProject(state.project));
  $("#project-delete").addEventListener("click", () => state.project && deleteProject(state.project));
  $("#project-instructions").addEventListener("input", renderInstructionCount);
  $("#instr-save").addEventListener("click", saveInstructions);
  $("#file-add").addEventListener("click", () => $("#file-input").click());
  $("#file-input").addEventListener("change", (e) => uploadFiles([...e.target.files]));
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
