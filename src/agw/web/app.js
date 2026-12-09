"use strict";
// Everything agents write is untrusted: it only ever reaches the page through textContent (see h()).

const $ = (selector) => document.querySelector(selector);
const ENGINE = { agy: "Gemini", codex: "Codex" };
const PLANNER = { claude: "Claude Code", codex: "Codex", app: "This app", terminal: "Terminal" };
const WINDOW = { five_hour: "5 hours", weekly: "Week" };

const state = {
  token: "", data: null, usage: null, view: "sessions", session: "", agent: null, tab: "activity",
  detail: null, detailError: "", note: "", filter: "all", show: "all", opener: "", armed: {}, keys: {},
};
const TABS = ["activity", "result", "changes", "brief", "logs"];
const QUIET_AFTER = 180;   // seconds without an event before a running agent is worth a glance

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

// Replace a panel's content without throwing away the keyboard user's place in it.
function swap(node, ...children) {
  const key = node.contains(document.activeElement) ? document.activeElement.dataset.key : "";
  fill(node, ...children);
  if (key) focusKey(key, node);
}
function focusKey(key, root = document) {
  const target = root.querySelector(`[data-key="${CSS.escape(key)}"]`);
  if (target) target.focus({ preventScroll: true });
}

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
// A running clock updates its own text, so the cards around it are not rebuilt every second.
const clock = (since, cls = "") => h("span", { class: `num ${cls}`, "data-since": since },
  duration(Date.now() / 1000 - since));
function tickClocks() {
  for (const node of document.querySelectorAll("[data-since]")) {
    node.textContent = duration(Date.now() / 1000 - Number(node.dataset.since));
  }
}
const plural = (n, word) => `${n} ${word}${n === 1 ? "" : "s"}`;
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

// The banner is for the connection; the notice is for the result of an action, which the next poll must not wipe.
function banner(message) {
  const node = $("#banner");
  if (node.textContent !== message) node.textContent = message;
  node.hidden = !message;
}

let noticeTimer = 0;
function notice(message, failed) {
  const node = $("#notice");
  clearTimeout(noticeTimer);
  node.hidden = !message;
  node.classList.toggle("failed", Boolean(failed));
  fill(node, h("span", {}, message),
    h("button", { type: "button", class: "ghost", onclick: () => notice("") }, "Dismiss"));
  if (message && !failed) noticeTimer = setTimeout(() => notice(""), 8000);
}

// ---- header meters ------------------------------------------------------------------------------------------------
function lowest(account) {
  return account.windows.length ? account.windows.reduce((a, b) => (a.left <= b.left ? a : b)) : null;
}
const accountLabel = (a) => (a.engine === "codex" ? "Codex" : `Gemini ${a.name}`);

function renderMeters() {
  const accounts = state.usage ? state.usage.accounts : [];
  if (!changed("meters", accounts)) return;
  swap($("#meters"), accounts.map((a) => {
    const low = lowest(a);
    const title = a.windows.map((w) => `${WINDOW[w.window]}: ${w.left}% left, ${resetIn(w.reset)}`).join("\n") || a.note;
    return h("button", { type: "button", class: `mini ${a.engine} ${low && low.left < 15 ? "is-low" : ""}`, title,
      "data-key": `meter:${a.engine}:${a.name}`, onclick: () => showView("usage") },
      h("span", { class: "row" }, h("span", {}, accountLabel(a)),
        h("span", { class: "num left" }, low ? `${low.left}% ${low.window === "weekly" ? "week" : "5h"}`
          : a.signed_in ? "no reading" : "signed out")),
      h("span", { class: "track" }, h("span", { class: "fill", width: `${low ? low.left : 0}%` })));
  }));
}

// ---- session list and session page --------------------------------------------------------------------------------
const currentSession = () => (state.data ? state.data.sessions.find((s) => s.id === state.session) : null);
const allAgents = (session) => session.runs.flatMap((run) => run.agents.map((agent) => ({ run, agent })));
const same = (a, b) => a && b && a.repo === b.repo && a.run === b.run && a.task === b.task;

// What an agent asks of you. Cleaning a run or applying its patch is how you say you have seen it.
function kind(run, agent) {
  if (agent.state === "running" || agent.state === "pending") return agent.state;
  if (run.archived || agent.applied) return "done";
  if (["failed", "error", "timeout", "abandoned"].includes(agent.state)) return "failed";
  if (agent.state !== "ok") return "look";
  return agent.has_patch ? "ready" : "done";
}
// In the order they are listed: what is working now, then what is waiting on you.
const KINDS = [["running", "running"], ["pending", "waiting"], ["failed", "failed"], ["look", "to check"],
  ["ready", "to apply"], ["done", "finished"]];
const RANK = Object.fromEntries(KINDS.map(([name], i) => [name, i]));
const needsLook = (session) => allAgents(session).some((x) => ["failed", "look"].includes(kind(x.run, x.agent)));

function tally(session) {
  const totals = {};
  for (const { run, agent } of allAgents(session)) totals[kind(run, agent)] = (totals[kind(run, agent)] || 0) + 1;
  return h("span", { class: "tally num" }, KINDS.filter(([name]) => totals[name]).map(([name, word]) =>
    h("span", { class: `count ${name}` }, h("span", { class: "mark" }), `${totals[name]} ${word}`)));
}

// One lamp per agent, in the same order as the cards, so a long list can be read by colour before words.
function lamps(session) {
  const kinds = allAgents(session).map((x) => kind(x.run, x.agent)).sort((a, b) => RANK[a] - RANK[b]);
  return h("span", { class: "lamps", "aria-hidden": "true" }, kinds.map((k) => h("span", { class: k })));
}

function renderList() {
  const sessions = state.data.sessions;
  if (!changed("list", [sessions.map((s) => [s.id, s.title, s.projects, ago(s.updated),
    allAgents(s).map((x) => kind(x.run, x.agent))]), state.session, state.filter])) return;
  const filters = [["all", "All", sessions], ["look", "Needs a look", sessions.filter(needsLook)],
    ["running", "Running", sessions.filter((s) => s.running)]];
  const shown = filters.find(([name]) => name === state.filter)[2];
  swap($("#list"),
    sessions.length ? h("div", { class: "filters", role: "group", "aria-label": "Filter sessions" },
      filters.map(([name, label, found]) => h("button", { type: "button", "data-key": `filter:${name}`,
        "aria-pressed": String(state.filter === name), onclick: () => { state.filter = name; renderList(); } },
        label, h("span", { class: "num" }, `${found.length}`)))) : null,
    shown.map((s) => h("button", {
      type: "button", class: `item ${s.id === state.session ? "on" : ""}`, "data-key": `session:${s.id}`,
      "aria-current": s.id === state.session ? "true" : null,
      onclick: () => { state.session = s.id; state.show = "all"; closeDrawer(); render(); },
    },
      h("span", { class: "name", title: s.title }, s.title),
      h("span", { class: "meta" }, h("span", { class: "where" },
        `${PLANNER[s.planner] || s.planner} · ${s.projects.join(", ")}`), h("span", {}, ago(s.updated))),
      lamps(s),
      tally(s),
    )),
    shown.length ? null : h("p", { class: "empty small" }, !sessions.length ? "No sessions yet."
      : state.filter === "look" ? "Nothing needs a look." : "Nothing is running."));
}

// Which agents the session page lists. "Running" includes those still waiting to start.
const SHOWS = [["all", "All"], ["running", "Running"], ["failed", "Failed"], ["look", "To check"],
  ["ready", "To apply"], ["done", "Finished"]];
const shows = (name, k) => name === "all" || k === name || (name === "running" && k === "pending");

function showPicker(agents) {
  return h("fieldset", { class: "show" }, h("legend", {}, "Show"), SHOWS.map(([name, label]) => {
    const found = agents.filter((x) => shows(name, kind(x.run, x.agent))).length;
    return h("label", { class: `${name} ${found ? "" : "none"}` },
      h("input", { type: "radio", name: "show", value: name, checked: state.show === name, "data-key": `show:${name}`,
        onchange: () => { state.show = name; renderSession(); } }),
      name === "all" ? null : h("span", { class: "mark" }), label, h("span", { class: "num muted" }, `${found}`));
  }));
}

function stateBadge(value) {
  return h("span", { class: `state ${value}` }, h("span", { class: "mark" }), value === "timeout" ? "timed out" : value);
}

function agentTime(agent) {
  if (agent.state === "running" && agent.started_at) return clock(agent.started_at);
  return agent.duration ? h("span", { class: "num" }, duration(agent.duration)) : null;
}

const quietFor = (agent) => {
  const seconds = agent.state === "running" && agent.last_at ? Date.now() / 1000 - agent.last_at : 0;
  return seconds > QUIET_AFTER ? Math.floor(seconds / 60) : 0;
};

// One sentence on why this agent is where it is.
function why(agent) {
  if (agent.state === "running") return agent.last;
  if (agent.state === "partial") return "Checks did not fail, but the worker left open items";
  if (agent.state === "abandoned") return "The run stopped before this agent finished";
  return agent.reason || agent.flags.join(", ");
}

function card(run, agent) {
  const ref = { repo: run.repo, run: run.run_id, task: agent.id };
  const group = kind(run, agent);
  const line = why(agent);
  const quiet = quietFor(agent);
  const facts = [
    agentTime(agent), agent.model || "default model",
    agent.engine === "codex" && agent.effort ? `${agent.effort} effort` : "", agent.tier,
    agent.account ? `account ${agent.account}` : "",
    agent.files ? h("span", {}, `${plural(agent.files, "file")} `, h("span", { class: "plus" }, `+${agent.added}`), " ",
      h("span", { class: "minus" }, `-${agent.removed}`)) : "",
    agent.tokens_in ? `${count(agent.tokens_in)} in / ${count(agent.tokens_out)} out` : "",
    agent.applied ? "applied" : group === "ready" ? h("span", { class: "to-apply" }, "ready to apply") : "",
    run.archived ? "cleaned" : "",
  ].filter(Boolean);
  return h("button", { type: "button", class: `card ${group} ${same(ref, state.agent) ? "on" : ""}`,
    "data-key": `agent:${ref.repo}:${ref.run}:${ref.task}`, onclick: () => openDrawer(ref) },
    h("span", { class: "head" }, h("span", { class: "name" }, agent.title || agent.id), stateBadge(agent.state)),
    line ? h("span", { class: "why", title: line }, line) : null,
    quiet ? h("span", { class: "quiet" }, `No activity for ${quiet}m`) : null,
    h("span", { class: "facts num" }, facts.map((f) => h("span", {}, f))));
}

function emptyPage(title, text, action) {
  return h("div", { class: "empty" }, h("h2", {}, title), h("p", {}, text), action);
}

function renderSession() {
  const session = currentSession();
  const node = $("#session");
  const times = session ? [allAgents(session).map((x) => quietFor(x.agent)), session.runs.map((r) => ago(r.started))] : [];
  if (!changed("session", [session, state.agent, state.show, times])) return;
  if (!session) {
    swap(node, emptyPage("No agents yet",
      "Ask Claude Code or Codex to use Gemini or Codex agents, or start one here. Opening agw from inside a "
        + "project adds that project.",
      h("button", { type: "button", class: "primary", "data-key": "empty:new",
        onclick: () => $("#new").click() }, "New agent")));
    return;
  }
  const agents = allAgents(session);
  const sum = (engine) => agents.filter((x) => x.agent.engine === engine)
    .reduce((n, x) => n + x.agent.tokens_in + x.agent.tokens_out, 0);
  // Running agents come first; within a group the newest run stays on top.
  const column = (engine) => {
    const mine = agents.filter((x) => x.agent.engine === engine)
      .sort((a, b) => RANK[kind(a.run, a.agent)] - RANK[kind(b.run, b.agent)]);
    const listed = mine.filter((x) => shows(state.show, kind(x.run, x.agent)));
    return h("div", { class: `column ${engine}` },
      h("h2", {}, h("span", { class: "dot engine" }), `${ENGINE[engine]} agents`,
        h("span", { class: "muted num" }, `${mine.length} · ${count(sum(engine))} tokens`)),
      listed.length ? listed.map((x) => card(x.run, x.agent))
        : h("p", { class: "muted small" }, mine.length ? `No ${ENGINE[engine]} agents match this choice.`
          : `No ${ENGINE[engine]} agents in this session.`));
  };
  swap(node,
    h("h1", {}, session.title),
    h("div", { class: "muted small" }, `${PLANNER[session.planner] || session.planner}`
      + (session.session ? `, session ${session.session.slice(0, 8)}` : "") + ` in ${session.projects.join(", ")}`),
    showPicker(agents),
    h("div", { class: "columns" }, column("agy"), column("codex")),
    h("div", { class: "runs" }, h("h3", {}, "Runs"), session.runs.map((run) => h("div", { class: "run-row num" },
      h("code", {}, run.run_id), h("span", {}, run.repo_name), h("span", { class: "muted" }, ago(run.started)),
      h("span", {}, run.archived ? "cleaned" : run.status),
      !run.archived && run.status !== "running" ? confirmButton(`clean:${run.repo}:${run.run_id}`, "Clean up",
        "Delete branches and files?", () => act("/api/clean", { repo: run.repo, run: run.run_id })) : null,
      run.flags.length ? h("details", {}, h("summary", { "data-key": `flags:${run.run_id}` },
        plural(run.flags.length, "warning")), h("ul", {}, run.flags.map((f) => h("li", {}, f)))) : null))));
}

// A destructive action needs a second click. The armed state lives outside the button, which polling may rebuild.
function confirmButton(key, label, question, run, extra = "") {
  const armed = () => state.armed.key === key && Date.now() < state.armed.until;
  const button = h("button", { type: "button", class: extra, "data-key": key }, armed() ? question : label);
  button.addEventListener("click", () => {
    if (armed()) {
      state.armed = {};
      button.textContent = label;
      run();
      return;
    }
    state.armed = { key, until: Date.now() + 4000 };
    button.textContent = question;
    setTimeout(() => {
      if (armed()) return;
      for (const node of document.querySelectorAll(`[data-key="${CSS.escape(key)}"]`)) node.textContent = label;
    }, 4100);
  });
  return button;
}

async function act(path, body) {
  let message;
  let ok = true;
  try { message = (await api(path, body)).ok; } catch (error) { message = error.message; ok = false; }
  if (state.agent && path !== "/api/clean") {
    state.note = message;
    const note = $("#drawer .note");
    if (note) note.textContent = message;
  } else notice(message, !ok);
  await poll();
  return ok;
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

function closeDrawer(restoreFocus) {
  state.agent = null;
  state.detail = null;
  $("#drawer").hidden = true;
  $("#sessions-view").classList.remove("open");
  if (restoreFocus) { render(); focusKey(state.opener); }
}

function selectTab(tab) {
  state.tab = tab;
  for (const b of document.querySelectorAll("#drawer .subtabs button")) {
    const on = b.dataset.tab === tab;
    b.classList.toggle("on", on);
    b.setAttribute("aria-selected", String(on));
    b.tabIndex = on ? 0 : -1;
  }
  renderBody(true);
}

function openDrawer(ref) {
  const found = findAgent(ref);
  state.agent = ref;
  state.detail = null;
  state.detailError = "";
  state.note = "";
  state.opener = `agent:${ref.repo}:${ref.run}:${ref.task}`;
  for (const key of ["head", "body", "controls"]) delete state.keys[key];
  const drawer = $("#drawer");
  drawer.replaceChildren(
    h("header", {}),
    h("div", { class: "subtabs", role: "tablist", onkeydown: (event) => {
      const step = { ArrowLeft: -1, ArrowRight: 1 }[event.key];
      if (!step) return;
      selectTab(TABS[(TABS.indexOf(state.tab) + step + TABS.length) % TABS.length]);
      drawer.querySelector(".subtabs button.on").focus();
    } }, TABS.map((tab) => h("button", { type: "button", role: "tab", "data-tab": tab,
      onclick: () => selectTab(tab) }, tab[0].toUpperCase() + tab.slice(1)))),
    h("div", { class: "body", role: "tabpanel", tabindex: "0" }),
    h("div", { class: "controls" }));
  drawer.hidden = false;
  $("#sessions-view").classList.add("open");
  // A working agent is watched; a finished one is judged.
  selectTab(found && !["running", "pending"].includes(found.agent.state) ? "result" : "activity");
  render();
  drawer.querySelector(".close").focus({ preventScroll: true });
  pollDetail();
}

function renderDrawer() {
  if (!state.agent) return;
  const found = findAgent(state.agent);
  if (!found) { closeDrawer(); return; }
  const { run, agent } = found;
  if (changed("head", [agent.title, agent.state, agent.goal, agent.model, agent.started_at, agent.duration])) {
    swap($("#drawer header"),
      h("div", { class: "head" }, h("h2", {}, agent.title || agent.id),
        h("button", { type: "button", class: "ghost close", "data-key": "close", title: "Close (Esc)",
          onclick: () => closeDrawer(true) }, "Close")),
      h("div", { class: `facts small ${agent.engine}` }, stateBadge(agent.state), agentTime(agent),
        h("span", {}, h("span", { class: "dot engine" }), ` ${ENGINE[agent.engine]}`),
        h("span", {}, agent.model || "default model"),
        h("span", {}, agent.mode === "edit" ? "edits files" : "read only")),
      h("div", { class: "muted small" }, h("code", {}, `${run.run_id} / ${agent.id}`)),
      h("div", { class: "goal small", tabindex: "0" }, agent.goal));
  }
  const running = agent.state === "running" && !run.archived;
  const canApply = agent.has_patch && agent.state !== "running" && !agent.applied;
  if (changed("controls", [state.agent, agent.state, running, canApply, agent.applied])) {
    const ref = state.agent;
    const key = `${ref.repo}:${ref.run}:${ref.task}`;
    let controls = null;
    if (running) {
      const message = h("textarea", { rows: "2", placeholder: "Tell this agent to do something differently",
        "aria-label": "Message to the agent", "data-key": `message:${key}` });
      const send = async () => {
        const text = message.value.trim();
        if (text && await act("/api/say", { ...ref, message: text })) message.value = "";
      };
      message.addEventListener("keydown", (event) => {
        if (event.key === "Enter" && (event.ctrlKey || event.metaKey)) send();
      });
      controls = h("div", { class: "inline" }, message,
        h("button", { type: "button", class: "primary", title: "Ctrl+Enter", onclick: send }, "Redirect"),
        confirmButton(`stop:${key}`, "Stop", "Really stop?", () => act("/api/stop", ref), "danger"));
    } else if (canApply) {
      const warning = agent.state === "ok" ? "Review the changes first."
        : agent.state === "partial" ? "It left open items. Check them before applying."
          : "This agent did not succeed. Check before applying.";
      controls = h("div", { class: "actions" }, h("span", { class: "muted small" }, warning),
        confirmButton(`apply:${key}`, "Apply changes", "Apply to your working tree?", () => act("/api/apply", ref),
          agent.state === "ok" ? "primary" : ""));
    } else {
      controls = h("span", { class: "muted small" }, agent.applied ? "Applied to the working tree. Not committed."
        : agent.state === "pending" ? "Waiting to start." : run.archived ? "This run was cleaned up; this is its history."
          : agent.state === "abandoned" ? "This agent is not running any more." : "This agent has finished.");
    }
    swap($("#drawer .controls"), h("p", { class: "note", role: "status" }, state.note), controls);
  }
  renderBody();
}

// One block per file, with new-side line numbers drawn by CSS so that copying the code does not copy them.
function diffView(text) {
  const files = [];
  let file = null;
  let line = 0;
  let hunk = false;
  const lines = text.replace(/\n$/, "").split("\n");
  for (const raw of lines) {
    if (raw.startsWith("diff --git") || !file) {
      const name = / b\/(.*)$/.exec(raw);
      file = { name: raw.startsWith("diff --git") && name ? name[1] : "(start of the diff is cut off)",
        added: 0, removed: 0, rows: [] };
      files.push(file);
      hunk = false;
      if (raw.startsWith("diff --git")) continue;
    }
    let cls = hunk ? "" : "meta";
    let number = "";
    if (raw.startsWith("@@")) {
      const start = /\+(\d+)/.exec(raw);
      line = start ? Number(start[1]) : 0;
      hunk = true;
      cls = "hunk";
    } else if (hunk && raw.startsWith("+")) { cls = "add"; file.added += 1; number = line++; }
    else if (hunk && raw.startsWith("-")) { cls = "del"; file.removed += 1; }
    else if (hunk && !raw.startsWith("\\")) number = line++;
    file.rows.push(h("div", { class: cls, "data-n": number }, raw || " "));
  }
  return h("div", { class: "diff" }, files.map((f) => h("section", {},
    h("h3", {}, h("span", {}, f.name), h("span", { class: "num" },
      h("span", { class: "plus" }, `+${f.added}`), " ", h("span", { class: "minus" }, `-${f.removed}`))),
    f.rows)));
}

// The verdict first: why it stopped here, which checks failed, what is still open. The worker's story comes after.
function reportView(detail, agent) {
  const report = detail.report;
  const list = (title, items, cls) => (items && items.length
    ? h("section", { class: cls }, h("h3", {}, title), h("ul", {}, items.map((i) => h("li", {}, i)))) : null);
  const working = ["running", "pending"].includes(agent.state);
  const verdict = !working && agent.state !== "ok"
    ? h("section", { class: `verdict ${agent.state}` }, stateBadge(agent.state), h("p", {}, why(agent) || "No reason given."))
    : null;
  const checks = detail.accept.length ? h("section", {}, h("h3", {}, "Checks"), detail.accept.map((a) => {
    const passed = a.exit_code === 0;
    return h("div", { class: `check ${passed ? "passed" : "failed"}` },
      h("div", {}, h("span", { class: "result" }, passed ? "passed" : a.exit_code === -1 ? "timed out"
        : `failed (${a.exit_code})`), " ", h("code", {}, a.command)),
      !passed && a.tail && a.tail.length ? h("pre", {}, a.tail.join("\n")) : null);
  })) : null;
  const warnings = list("Warnings", detail.flags.map((f) => `${f.code}: ${f.detail}`));
  if (!report) {
    return h("div", { class: "report" }, verdict, checks, warnings, h("p", { class: "muted" },
      working ? "The report appears when the agent finishes."
        : "There is no report from this agent. Activity and Logs show what happened."));
  }
  return h("div", { class: "report" }, verdict, checks,
    list(agent.state === "partial" ? "Open items" : "Concerns", report.concerns, agent.state === "partial" ? "open" : ""),
    list("Blocked actions", report.blocked_actions),
    h("section", {}, h("h3", {}, `Worker reported ${report.status}`), h("p", {}, report.summary || "No summary.")),
    report.findings ? h("section", {}, h("h3", {}, "Findings"), h("p", {}, report.findings)) : null,
    list("Files changed", report.files_changed), warnings);
}

// A worker's last message is its JSON report (possibly cut short): show the sentence, not the JSON.
function feedText(line) {
  const summary = line.tag === "says" && line.text.startsWith('{"status"')
    && /"summary":\s*"((?:[^"\\]|\\.)*)/.exec(line.text);
  return summary ? `Report: ${summary[1].replace(/\\(["\\])/g, "$1")}` : line.text;
}

function renderBody(force) {
  const body = $("#drawer .body");
  const found = state.agent && findAgent(state.agent);
  if (!body || !found) return;
  const { agent } = found;
  const detail = state.detail;
  if (!changed("body", [state.tab, detail, state.detailError, agent.state, agent.reason]) && !force) return;
  const pinned = body.scrollHeight - body.scrollTop - body.clientHeight < 40;
  const empty = (text) => h("p", { class: "muted" }, text);
  let content;
  if (!detail) content = state.detailError ? h("p", { class: "error" }, `Could not read this agent: ${state.detailError}`)
    : empty("Loading.");
  else if (state.tab === "activity") {
    content = detail.feed.length ? h("div", {}, detail.feed.map((l) => h("div", { class: `line ${l.tag}` },
      h("span", { class: "tag", title: l.tag }, l.tag), h("span", { class: "text" }, feedText(l)))))
      : empty(agent.state === "pending" ? "Waiting to start." : "No activity yet.");
  } else if (state.tab === "result") content = reportView(detail, agent);
  else if (state.tab === "changes") content = detail.diff ? diffView(detail.diff) : empty("No file changes.");
  else if (state.tab === "brief") content = detail.brief ? h("pre", {}, detail.brief) : empty("No brief.");
  else content = detail.log ? h("pre", {}, detail.log) : empty("No logs.");
  body.replaceChildren(content);
  if (state.tab === "activity" && (pinned || force)) body.scrollTop = body.scrollHeight;
  else if (force) body.scrollTop = 0;
}

async function pollDetail() {
  if (!state.agent) return;
  const ref = state.agent;
  try {
    const detail = await api(`/api/task?${new URLSearchParams(ref)}`);
    if (!same(ref, state.agent)) return;
    const first = state.detail === null;
    state.detail = detail;
    state.detailError = "";
    renderBody(first);
  } catch (error) {
    if (!same(ref, state.agent)) return;
    state.detailError = error.message;
    renderBody();
  }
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
  swap($("#usage-view"),
    h("div", { class: "usage-head" }, h("h1", {}, "Usage"),
      h("span", { class: "muted small" }, usage.refreshing ? "Reading quotas, this takes a few seconds."
        : `Read ${duration(Date.now() / 1000 - usage.fetched)} ago`),
      h("button", { type: "button", "data-key": "usage:refresh", onclick: () => pollUsage(true), disabled: usage.refreshing },
        "Refresh")),
    usage.error ? h("p", { class: "error" }, usage.error) : null,
    !usage.accounts.length && !usage.refreshing && !usage.error
      ? h("p", { class: "muted" }, "No accounts found. Sign in with agy or codex login, then refresh.") : null,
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
  try { await loadTiers(); } catch (error) { $("#new-error").textContent = error.message; }
}

async function loadTiers() {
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
    if (!state.data || !state.data.projects.length) fail("No project yet. Add one by its full path.");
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

function showView(view) {
  state.view = view;
  for (const b of document.querySelectorAll(".tabs button")) {
    b.classList.toggle("on", b.dataset.view === view);
    if (b.dataset.view === view) b.setAttribute("aria-current", "page");
    else b.removeAttribute("aria-current");
  }
  delete state.keys.usage;
  render();
}

async function poll() {
  try {
    state.data = await api("/api/state");
    banner("");
    render();
  } catch (error) {
    const stopped = error instanceof TypeError;       // fetch could not reach the server
    banner(stopped ? "The agw server stopped. Run `agw` to start it again." : error.message);
    if (!state.data) {
      delete state.keys.session;
      swap($("#session"), emptyPage("Cannot show your agents",
        stopped ? "The server is not answering. This page retries by itself." : error.message));
    }
  }
}

async function pollUsage(fresh) {
  try {
    state.usage = await api(`/api/usage${fresh ? "?fresh=1" : ""}`);
    render();
    if (state.usage.refreshing) setTimeout(() => pollUsage(false), 1500);
  } catch (error) { /* the state poll already reports connection problems */ }
}

const isDark = () => (document.documentElement.dataset.theme
  ? document.documentElement.dataset.theme === "dark" : matchMedia("(prefers-color-scheme: dark)").matches);

async function main() {
  const theme = localStorage.getItem("agw-theme");
  if (theme) document.documentElement.dataset.theme = theme;
  const themeButton = $("#theme");
  const label = () => { themeButton.textContent = isDark() ? "Light" : "Dark"; };
  label();
  themeButton.addEventListener("click", () => {
    document.documentElement.dataset.theme = isDark() ? "light" : "dark";
    localStorage.setItem("agw-theme", document.documentElement.dataset.theme);
    label();
  });
  for (const button of document.querySelectorAll(".tabs button")) {
    button.addEventListener("click", () => showView(button.dataset.view));
  }
  document.addEventListener("keydown", (event) => {
    if (event.key !== "Escape" || !state.agent || state.view !== "sessions" || $("#new-dialog").open) return;
    if (event.target.tagName === "TEXTAREA" && event.target.value) return;     // do not lose a half-written message
    closeDrawer(true);
  });
  wireDialog();
  await signIn();
  await poll();
  pollUsage(false);
  setInterval(() => { if (!document.hidden) poll(); }, 2000);
  setInterval(() => { if (!document.hidden) pollDetail(); }, 1500);
  setInterval(() => { if (!document.hidden) pollUsage(false); }, 60000);
  setInterval(() => { if (!document.hidden) tickClocks(); }, 1000);
}

main();
