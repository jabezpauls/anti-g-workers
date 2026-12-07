"use strict";
// Everything agents write is untrusted: it only ever reaches the page through textContent (see h()).

const $ = (selector) => document.querySelector(selector);
const ENGINE = { agy: "Gemini", codex: "Codex" };
const PLANNER = { claude: "Claude Code", codex: "Codex", app: "This app", terminal: "Terminal" };
const WINDOW = { five_hour: "5 hours", weekly: "Week" };

const state = {
  token: "", data: null, usage: null, view: "sessions", session: "", agent: null, tab: "activity",
  detail: null, keys: {},
};

// ---- small helpers ----------------------------------------------------------------------------------------------
function h(tag, props, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props || {})) {
    if (key === "class") node.className = value;
    else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else if (key === "width") node.style.width = value;     // set through the DOM, which the CSP allows
    else if (value !== false && value !== null) node.setAttribute(key, value === true ? "" : value);
  }
  node.append(...children.flat().filter((c) => c !== null && c !== undefined && c !== false));
  return node;
}

// replaceChildren() would print a skipped (null) child as the word "null".
const fill = (node, ...children) => node.replaceChildren(...children.flat().filter(Boolean));

// Re-render only when something actually changed, so scrolling, focus and selections survive polling.
function changed(key, value) {
  const next = JSON.stringify(value);
  if (state.keys[key] === next) return false;
  state.keys[key] = next;
  return true;
}

function duration(seconds) {
  const s = Math.max(0, Math.round(seconds));
  if (s < 60) return `${s}s`;
  if (s < 3600) return `${Math.floor(s / 60)}m ${s % 60}s`;
  if (s < 86400) return `${Math.floor(s / 3600)}h ${Math.floor((s % 3600) / 60)}m`;
  return `${Math.floor(s / 86400)}d ${Math.floor((s % 86400) / 3600)}h`;
}
const ago = (iso) => {
  const s = (Date.now() - new Date(iso).getTime()) / 1000;
  if (!Number.isFinite(s)) return "";
  return s < 60 ? "just now" : s < 3600 ? `${Math.floor(s / 60)}m ago` : s < 86400 ? `${Math.floor(s / 3600)}h ago`
    : `${Math.floor(s / 86400)}d ago`;
};
const count = (n) => (n >= 1e6 ? `${(n / 1e6).toFixed(1)}M` : n >= 1000 ? `${Math.round(n / 1000)}k` : `${n}`);
const resetIn = (epoch) => (epoch ? `resets in ${duration(epoch - Date.now() / 1000)}` : "");

// ---- talking to the server ---------------------------------------------------------------------------------------
async function api(path, body) {
  const options = { headers: { "X-AGW-Token": state.token } };
  if (body !== undefined) {
    options.method = "POST";
    options.headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(body);
  }
  const response = await fetch(path, options);
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || `HTTP ${response.status}`);
  return data;
}

async function signIn() {
  const ticket = new URLSearchParams(location.hash.slice(1)).get("ticket");
  if (ticket) {
    history.replaceState(null, "", location.pathname);
    try {
      localStorage.setItem("agw-token", (await api("/api/redeem", { ticket })).token);
    } catch (error) { /* a used ticket: an earlier sign-in may still be stored */ }
  }
  state.token = localStorage.getItem("agw-token") || "";
}

function banner(message) {
  const node = $("#banner");
  node.textContent = message;
  node.hidden = !message;
}

// ---- header meters ------------------------------------------------------------------------------------------------
function lowest(account) {
  return account.windows.length ? account.windows.reduce((a, b) => (a.left <= b.left ? a : b)) : null;
}
const accountLabel = (a) => (a.engine === "codex" ? "Codex" : `Gemini ${a.name}`);

function renderMeters() {
  const accounts = state.usage ? state.usage.accounts : [];
  if (!changed("meters", accounts)) return;
  $("#meters").replaceChildren(...accounts.map((a) => {
    const low = lowest(a);
    return h("div", { class: `mini ${a.engine}`, title: a.windows.map((w) =>
      `${WINDOW[w.window]}: ${w.left}% left, ${resetIn(w.reset)}`).join("\n") || a.note },
      h("div", { class: "row" }, h("span", {}, accountLabel(a)),
        h("span", { class: "num muted" }, low ? `${low.left}% left` : a.signed_in ? "?" : "signed out")),
      h("div", { class: "track" }, h("div", { class: "fill", width: `${low ? low.left : 0}%` })));
  }));
}

// ---- session list and session page --------------------------------------------------------------------------------
const currentSession = () => (state.data ? state.data.sessions.find((s) => s.id === state.session) : null);
const allAgents = (session) => session.runs.flatMap((run) => run.agents.map((agent) => ({ run, agent })));
const same = (a, b) => a && b && a.repo === b.repo && a.run === b.run && a.task === b.task;

function renderList() {
  const sessions = state.data.sessions;
  if (!changed("list", [sessions.map((s) => [s.id, s.title, s.running, s.agents, ago(s.updated)]), state.session])) {
    return;
  }
  $("#list").replaceChildren(...(sessions.length ? sessions.map((s) => h("button", {
    type: "button", class: `item ${s.id === state.session ? "on" : ""}`,
    onclick: () => { state.session = s.id; closeDrawer(); render(); },
  },
    h("div", { class: "name" }, s.title),
    h("div", { class: "meta" }, h("span", { class: "planner" }, PLANNER[s.planner] || s.planner),
      s.projects.join(", ")),
    h("div", { class: "meta" },
      s.running ? h("span", { class: "state running" }, h("span", { class: "dot" }), `${s.running} running`)
        : h("span", {}, `${s.agents} agent${s.agents === 1 ? "" : "s"}`),
      h("span", {}, ago(s.updated))),
  )) : [h("p", { class: "empty" }, "No sessions yet.")]));
}

function stateBadge(value) {
  return h("span", { class: `state ${value}` }, h("span", { class: "dot" }), value);
}

function agentTime(agent) {
  if (agent.state === "running" && agent.started_at) return duration(Date.now() / 1000 - agent.started_at);
  return agent.duration ? duration(agent.duration) : "";
}

function card(run, agent) {
  const ref = { repo: run.repo, run: run.run_id, task: agent.id };
  const facts = [
    agent.tier, agent.model || "default model",
    agent.engine === "codex" && agent.effort ? `${agent.effort} effort` : "",
    agent.account ? `account ${agent.account}` : "",
    agentTime(agent),
    agent.tokens_in ? `${count(agent.tokens_in)} in / ${count(agent.tokens_out)} out` : "",
    agent.files ? `${agent.files} file${agent.files === 1 ? "" : "s"} +${agent.added} -${agent.removed}` : "",
    agent.applied ? "applied" : "",
  ].filter(Boolean);
  const line = agent.state === "running" ? agent.last : agent.reason || (agent.flags.length ? agent.flags.join(", ") : "");
  return h("button", { type: "button", class: `card ${same(ref, state.agent) ? "on" : ""}`,
    onclick: () => openDrawer(ref) },
    h("div", { class: "head" }, h("span", { class: "name" }, agent.title || agent.id), stateBadge(agent.state)),
    h("div", { class: "facts num" }, facts.map((f) => h("span", {}, f))),
    line ? h("div", { class: "last" }, line) : null);
}

function renderSession() {
  const session = currentSession();
  const node = $("#session");
  const tick = session && session.running ? Math.floor(Date.now() / 1000) : 0;   // live clocks
  if (!changed("session", [session, state.agent, tick])) return;
  if (!session) {
    node.replaceChildren(h("div", { class: "empty" },
      h("h2", {}, "Nothing to show yet"),
      h("p", {}, "Ask Claude Code or Codex to use Gemini or Codex agents, or press New agent. Opening agw from "
        + "inside a project adds that project here.")));
    return;
  }
  const agents = allAgents(session);
  const sum = (engine, key) => agents.filter((x) => x.agent.engine === engine).reduce((n, x) => n + x.agent[key], 0);
  const stat = (value, label) => h("div", { class: "stat" }, h("b", {}, value), h("span", {}, label));
  const column = (engine) => {
    const mine = agents.filter((x) => x.agent.engine === engine);
    return h("div", { class: `column ${engine}` },
      h("h2", {}, h("span", { class: "dot engine" }), `${ENGINE[engine]} agents`,
        h("span", { class: "muted" }, `${mine.length}`)),
      mine.length ? mine.map((x) => card(x.run, x.agent))
        : h("p", { class: "muted small" }, `No ${ENGINE[engine]} agents in this session.`));
  };
  fill(node,
    h("h1", {}, session.title),
    h("div", { class: "muted small" }, `${PLANNER[session.planner] || session.planner}`
      + (session.session ? `, session ${session.session.slice(0, 8)}` : "") + ` in ${session.projects.join(", ")}`),
    h("div", { class: "stats num" },
      stat(session.running, "running"), stat(agents.length, "agents"),
      stat(agents.filter((x) => x.agent.state === "ok").length, "succeeded"),
      stat(count(sum("agy", "tokens_in") + sum("agy", "tokens_out")), "Gemini tokens"),
      stat(count(sum("codex", "tokens_in") + sum("codex", "tokens_out")), "Codex tokens")),
    h("div", { class: "columns" }, column("agy"), column("codex")),
    h("div", { class: "runs" }, h("h3", {}, "Runs"), session.runs.map((run) => h("div", { class: "run-row num" },
      h("code", {}, run.run_id), h("span", {}, run.repo_name), h("span", { class: "muted" }, ago(run.started)),
      h("span", {}, run.archived ? "cleaned" : run.status),
      run.flags.length ? h("span", { class: "muted", title: run.flags.join("\n") }, `${run.flags.length} warning(s)`)
        : null,
      !run.archived && run.status !== "running" ? confirmButton("Clean up", "Delete branches and files?",
        () => act("/api/clean", { repo: run.repo, run: run.run_id })) : null))));
}

// A destructive action needs a second click.
function confirmButton(label, question, run, extra = "") {
  const button = h("button", { type: "button", class: extra }, label);
  let timer = 0;
  button.addEventListener("click", () => {
    if (button.dataset.armed) {
      clearTimeout(timer);
      delete button.dataset.armed;
      button.textContent = label;
      run();
      return;
    }
    button.dataset.armed = "1";
    button.textContent = question;
    timer = setTimeout(() => { delete button.dataset.armed; button.textContent = label; }, 4000);
  });
  return button;
}

async function act(path, body) {
  let message;
  try { message = (await api(path, body)).ok; } catch (error) { message = error.message; }
  const note = $("#drawer .note");
  if (note && state.agent) note.textContent = message;
  else banner(message);
  await poll();
}

// ---- one agent ------------------------------------------------------------------------------------------------------
function findAgent(ref) {
  for (const session of state.data ? state.data.sessions : []) {
    for (const { run, agent } of allAgents(session)) {
      if (run.repo === ref.repo && run.run_id === ref.run && agent.id === ref.task) return { run, agent };
    }
  }
  return null;
}

function closeDrawer() {
  state.agent = null;
  state.detail = null;
  $("#drawer").hidden = true;
  $("#sessions-view").classList.remove("open");
}

function openDrawer(ref) {
  state.agent = ref;
  state.detail = null;
  state.tab = "activity";
  for (const key of ["head", "body", "controls"]) delete state.keys[key];
  const drawer = $("#drawer");
  drawer.replaceChildren(
    h("header", {}),
    h("div", { class: "subtabs" }, ["activity", "result", "changes", "brief", "logs"].map((tab) =>
      h("button", { type: "button", "data-tab": tab, class: tab === state.tab ? "on" : "", onclick: () => {
        state.tab = tab;
        for (const b of drawer.querySelectorAll(".subtabs button")) b.classList.toggle("on", b.dataset.tab === tab);
        delete state.keys.body;
        renderBody(true);
      } }, tab[0].toUpperCase() + tab.slice(1)))),
    h("div", { class: "body" }),
    h("div", { class: "controls" }));
  drawer.hidden = false;
  $("#sessions-view").classList.add("open");
  render();
  pollDetail();
}

function renderDrawer() {
  if (!state.agent) return;
  const found = findAgent(state.agent);
  if (!found) { closeDrawer(); return; }
  const { run, agent } = found;
  if (changed("head", [agent.title, agent.state, agent.goal, agent.model, agentTime(agent)])) {
    $("#drawer header").replaceChildren(
      h("div", { class: "head" }, h("h2", {}, agent.title || agent.id),
        h("button", { type: "button", class: "ghost", onclick: () => { closeDrawer(); render(); } }, "Close")),
      h("div", { class: `small ${agent.engine}` }, h("span", { class: "dot engine" }),
        ` ${ENGINE[agent.engine]} · ${agent.model || "default model"} · ${agent.mode === "edit" ? "edits files"
          : "read only"} · ${run.run_id} · `, stateBadge(agent.state)),
      h("div", { class: "goal small" }, agent.goal));
  }
  const running = agent.state === "running" && !run.archived;
  const canApply = agent.has_patch && agent.state !== "running" && !agent.applied;
  if (changed("controls", [state.agent, running, canApply, agent.applied])) {
    const message = h("textarea", { rows: "2", placeholder: "Tell this agent to do something differently",
      "aria-label": "Message to the agent" });
    const send = h("button", { type: "button", class: "primary", onclick: () => {
      if (!message.value.trim()) return;
      act("/api/say", { ...state.agent, message: message.value });
      message.value = "";
    } }, "Redirect");
    fill($("#drawer .controls"), 
      h("p", { class: "note", role: "status" }),
      running ? h("div", { class: "inline" }, message, send,
        confirmButton("Stop", "Really stop?", () => act("/api/stop", state.agent), "danger")) : null,
      canApply ? h("div", { class: "actions" }, h("span", { class: "muted small" }, "Review the changes first."),
        confirmButton("Apply changes", "Apply to your working tree?", () => act("/api/apply", state.agent), "primary"))
        : null,
      !running && !canApply ? h("span", { class: "muted small" },
        agent.applied ? "Applied to the working tree. Not committed." : "This agent has finished.") : null);
  }
  renderBody();
}

function diffView(text) {
  return h("div", { class: "diff" }, text.split("\n").map((line) => {
    const kind = line.startsWith("diff --git") ? "file" : line.startsWith("@@") ? "hunk"
      : line.startsWith("+") && !line.startsWith("+++") ? "add"
        : line.startsWith("-") && !line.startsWith("---") ? "del" : "";
    return h("div", { class: kind }, line || " ");
  }));
}

function reportView(detail) {
  const report = detail.report;
  const list = (title, items) => (items && items.length
    ? h("section", {}, h("h3", {}, title), h("ul", {}, items.map((i) => h("li", {}, i)))) : null);
  if (!report) return h("p", { class: "muted" }, "The report appears when the agent finishes.");
  return h("div", { class: "report" },
    h("section", {}, h("h3", {}, `Reported ${report.status}`), h("p", {}, report.summary || "No summary.")),
    report.findings ? h("section", {}, h("h3", {}, "Findings"), h("p", {}, report.findings)) : null,
    detail.accept.length ? h("section", {}, h("h3", {}, "Checks"), h("ul", {}, detail.accept.map((a) =>
      h("li", {}, a.exit_code === 0 ? "passed: " : `failed (${a.exit_code}): `, h("code", {}, a.command))))) : null,
    list("Warnings", detail.flags.map((f) => `${f.code}: ${f.detail}`)),
    list("Files changed", report.files_changed), list("Concerns", report.concerns),
    list("Blocked actions", report.blocked_actions));
}

// A worker's last message is its JSON report (possibly cut short): show the sentence, not the JSON.
function feedText(line) {
  const summary = line.tag === "says" && line.text.startsWith('{"status"')
    && /"summary":\s*"((?:[^"\\]|\\.)*)/.exec(line.text);
  return summary ? `Report: ${summary[1].replace(/\\(["\\])/g, "$1")}` : line.text;
}

function renderBody(force) {
  const body = $("#drawer .body");
  const detail = state.detail;
  if (!body) return;
  if (!changed("body", [state.tab, detail]) && !force) return;
  const pinned = body.scrollHeight - body.scrollTop - body.clientHeight < 40;
  const empty = (text) => h("p", { class: "muted" }, text);
  let content;
  if (!detail) content = empty("Loading.");
  else if (state.tab === "activity") {
    content = detail.feed.length ? h("div", {}, detail.feed.map((l) => h("div", { class: `line ${l.tag}` },
      h("span", { class: "tag", title: l.tag }, l.tag), h("span", { class: "text" }, feedText(l)))))
      : empty("No activity yet.");
  } else if (state.tab === "result") content = reportView(detail);
  else if (state.tab === "changes") content = detail.diff ? diffView(detail.diff) : empty("No file changes.");
  else if (state.tab === "brief") content = detail.brief ? h("pre", {}, detail.brief) : empty("No brief.");
  else content = detail.log ? h("pre", {}, detail.log) : empty("No logs.");
  body.replaceChildren(content);
  if (state.tab === "activity" && (pinned || force)) body.scrollTop = body.scrollHeight;
}

async function pollDetail() {
  if (!state.agent) return;
  const ref = state.agent;
  try {
    const detail = await api(`/api/task?${new URLSearchParams(ref)}`);
    if (!same(ref, state.agent)) return;
    const first = state.detail === null;
    state.detail = detail;
    renderBody(first);
  } catch (error) { /* the next state poll closes the drawer if the agent is gone */ }
}

// ---- usage page ----------------------------------------------------------------------------------------------------
function renderUsage() {
  const usage = state.usage || { accounts: [], refreshing: true, error: "" };
  const agents = (state.data ? state.data.sessions : []).flatMap(allAgents).map((x) => x.agent);
  if (!changed("usage", [usage, agents.map((a) => [a.engine, a.model, a.tokens_in, a.tokens_out])])) return;
  const models = new Map();
  for (const a of agents) {
    const key = `${a.engine}|${a.model || "default model"}`;
    const row = models.get(key) || { engine: a.engine, model: a.model || "default model", agents: 0, input: 0, output: 0 };
    row.agents += 1; row.input += a.tokens_in; row.output += a.tokens_out;
    models.set(key, row);
  }
  const rows = [...models.values()].sort((a, b) => b.input + b.output - (a.input + a.output));
  const top = Math.max(1, ...rows.map((r) => r.input + r.output));
  fill($("#usage-view"), 
    h("div", { class: "usage-head" }, h("h1", {}, "Usage"),
      h("span", { class: "muted small" }, usage.refreshing ? "Reading quotas, this takes a few seconds."
        : `Read ${duration(Date.now() / 1000 - usage.fetched)} ago`),
      h("button", { type: "button", onclick: () => pollUsage(true), disabled: usage.refreshing }, "Refresh")),
    usage.error ? h("p", { class: "error" }, usage.error) : null,
    h("div", { class: "accounts" }, usage.accounts.map((a) => h("div", { class: `account ${a.engine}` },
      h("h2", {}, h("span", { class: "dot engine" }), accountLabel(a),
        a.next ? h("span", { class: "planner" }, "next task") : null),
      a.windows.map((w) => h("div", { class: "window" },
        h("div", { class: "row" }, h("span", {}, WINDOW[w.window]),
          h("span", {}, w.left < 15 ? h("span", { class: "low" }, "low ") : null,
            h("b", { class: "num" }, `${w.left}%`), " left")),
        h("div", { class: "track" }, h("div", { class: "fill", width: `${w.left}%` })),
        h("div", { class: "muted small" }, resetIn(w.reset)))),
      !a.windows.length ? h("p", { class: "muted" }, a.signed_in ? "No quota reading." : "Not signed in.") : null,
      a.note ? h("p", { class: "muted small" }, a.note) : null))),
    h("div", { class: "panel" }, h("h2", {}, "Tokens used by your agents"),
      rows.length ? h("table", {},
        h("thead", {}, h("tr", {}, ["Agent", "Model", "Share"].map((t) => h("th", {}, t)),
          ["Agents", "Input", "Output"].map((t) => h("th", { class: "num" }, t)))),
        h("tbody", {}, rows.map((r) => h("tr", { class: r.engine },
          h("td", {}, h("span", { class: "dot engine" }), ` ${ENGINE[r.engine]}`), h("td", {}, r.model),
          h("td", {}, h("div", { class: "track" }, h("div", { class: "fill", width: `${(100 * (r.input + r.output)) / top}%` }))),
          h("td", { class: "num" }, `${r.agents}`), h("td", { class: "num" }, count(r.input)),
          h("td", { class: "num" }, count(r.output))))))
        : h("p", { class: "muted" }, "No agents have run yet.")));
}

// ---- new agent -------------------------------------------------------------------------------------------------------
function fillProjects(selected) {
  const select = $("#new-form [name=repo]");
  const projects = state.data ? state.data.projects : [];
  select.replaceChildren(...projects.map((p) => h("option", { value: p.id }, `${p.name}  (${p.path})`)));
  const session = currentSession();
  select.value = selected || (session ? session.runs[0].repo : projects.length ? projects[0].id : "");
}

async function fillTiers() {
  const select = $("#new-form [name=tier]");
  const engine = $("#new-form [name=engine]:checked").value;
  const { tiers } = await api("/api/tiers");
  const previous = select.value || "standard";
  select.replaceChildren(...Object.entries(tiers[engine]).map(([tier, spec]) =>
    h("option", { value: tier }, `${tier}  (${spec.replace("@", ", ")})`)));
  select.value = previous;
}

function wireDialog() {
  const dialog = $("#new-dialog");
  const form = $("#new-form");
  const fail = (message) => { $("#new-error").textContent = message; };
  $("#new").addEventListener("click", async () => {
    fail("");
    fillProjects();
    await fillTiers();
    dialog.showModal();
  });
  $("#new-cancel").addEventListener("click", () => dialog.close());
  for (const radio of form.querySelectorAll("[name=engine]")) radio.addEventListener("change", fillTiers);
  $("#add-project").addEventListener("click", async () => {
    try {
      const { id } = await api("/api/projects", { path: form.elements.path.value });
      await poll();
      fillProjects(id);
      form.elements.path.value = "";
      fail("");
    } catch (error) { fail(error.message); }
  });
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const values = Object.fromEntries(new FormData(form));
    const submit = form.querySelector("[type=submit]");
    submit.disabled = true;
    try {
      await api("/api/run", { ...values, include_changes: form.elements.include_changes.checked });
      form.elements.goal.value = "";
      form.elements.title.value = "";
      dialog.close();
      state.session = `app:${values.repo}`;
      await poll();
    } catch (error) { fail(error.message); }
    submit.disabled = false;
  });
}

// ---- loop ------------------------------------------------------------------------------------------------------------
function render() {
  $("#sessions-view").hidden = state.view !== "sessions";
  $("#usage-view").hidden = state.view !== "usage";
  renderMeters();
  if (!state.data) return;
  if (state.view === "usage") { renderUsage(); return; }
  if (!currentSession() && state.data.sessions.length) state.session = state.data.sessions[0].id;
  renderList();
  renderSession();
  renderDrawer();
}

async function poll() {
  try {
    state.data = await api("/api/state");
    banner("");
    render();
  } catch (error) {
    banner(error.message === "Failed to fetch" ? "The agw server stopped. Run `agw` to start it again." : error.message);
  }
}

async function pollUsage(fresh) {
  try {
    state.usage = await api(`/api/usage${fresh ? "?fresh=1" : ""}`);
    render();
    if (state.usage.refreshing) setTimeout(() => pollUsage(false), 1500);
  } catch (error) { /* the state poll already reports connection problems */ }
}

async function main() {
  const theme = localStorage.getItem("agw-theme");
  if (theme) document.documentElement.dataset.theme = theme;
  $("#theme").addEventListener("click", () => {
    const dark = document.documentElement.dataset.theme
      ? document.documentElement.dataset.theme === "dark" : matchMedia("(prefers-color-scheme: dark)").matches;
    document.documentElement.dataset.theme = dark ? "light" : "dark";
    localStorage.setItem("agw-theme", document.documentElement.dataset.theme);
  });
  for (const button of document.querySelectorAll(".tabs button")) {
    button.addEventListener("click", () => {
      state.view = button.dataset.view;
      for (const b of document.querySelectorAll(".tabs button")) b.classList.toggle("on", b === button);
      delete state.keys.usage;
      render();
    });
  }
  wireDialog();
  await signIn();
  await poll();
  pollUsage(false);
  setInterval(() => { if (!document.hidden) poll(); }, 2000);
  setInterval(() => { if (!document.hidden) pollDetail(); }, 1500);
  setInterval(() => { if (!document.hidden) pollUsage(false); }, 60000);
}

main();
