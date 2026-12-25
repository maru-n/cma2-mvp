"use strict";
// Data from Modules is untrusted: it only ever enters the page as text, never as HTML.

const $ = (id) => document.getElementById(id);
const POLL_MS = 500;
const NODE = { w: 160, h: 62, gapX: 40, gapY: 64, margin: 20 };
const SMALL = { w: 18, h: 18, gapX: 6, gapY: 12 }; // descendants in a large population
const CROWD = 24;

let S = null; // the latest state from the server
let view = { kind: "none" }; // none | module | board | create | policy | save
let pictureOffered = false; // the first scene or conversation opens by itself, once
let refreshPanel = () => {};
let request = 0;
let timer = 0;

function el(tag, props = {}, ...children) {
  const node = Object.assign(document.createElement(tag), props);
  node.append(...children.filter((c) => c != null));
  return node;
}
const show = (value) => JSON.stringify(value, null, 2);

// --- server ------------------------------------------------------------------

async function call(path, options) {
  const response = await fetch(path, options);
  const body = await response.json();
  if (!response.ok) throw Object.assign(new Error(body.error), { refused: true });
  return body.result;
}

async function refresh() {
  clearTimeout(timer);
  const mine = ++request;
  const query = new URLSearchParams({ v: S ? S.version : "" });
  if (view.kind === "module" || view.kind === "board") query.set(view.kind, view.id);
  try {
    const next = await call(`/api/state?${query}`);
    if (mine !== request) return; // the selection changed meanwhile
    notice("connection", null);
    if (!next.unchanged) {
      if (S && S.run !== next.run) return location.reload();
      draw(next);
    }
  } catch (error) {
    if (mine !== request) return;
    const text = error.refused ? error.message : "Runtime に接続できない。端末で cma2 gui が動いているか確認する。";
    notice("connection", text, true);
  }
  timer = setTimeout(refresh, POLL_MS);
}

/** Run one command. Returns undefined if the Kernel refused it. */
async function command(name, args = {}) {
  notice("command", null);
  try {
    return await call(`/api/${name}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(args),
    });
  } catch (error) {
    notice("command", error.refused ? `${name}: ${error.message}` : `${name}: Runtime に接続できない。`, true);
  } finally {
    refresh();
  }
}

const notices = new Map();
function notice(key, text, isError = false) {
  if ((notices.get(key)?.text ?? null) === text) return;
  notices.get(key)?.node.remove();
  notices.delete(key);
  if (text === null) return;
  const node = el("div", { className: `notice ${isError ? "error" : ""}` }, el("span", { textContent: text }));
  if (key === "command") node.append(el("button", { className: "link", textContent: "閉じる", onclick: () => notice(key, null) }));
  $("notices").append(node);
  notices.set(key, { node, text });
}

// --- header --------------------------------------------------------------------

function draw(next) {
  const previous = S;
  S = next;
  document.title = `${S.name} – CMA 2.0`;
  $("name").textContent = S.name;
  $("system-id").textContent = $("system-id").title = S.system_id;
  $("status").textContent = S.status;
  $("status").className = `status ${S.status}`;
  $("run").textContent = S.status === "paused" ? "Resume" : "Pause";
  $("run").disabled = S.status === "pausing";
  budget("events", "events_started", "max_events");
  budget("llm-calls", "llm_calls_started", "max_llm_calls");
  if (S.llm_scripted) $("llm-calls").textContent += "(台本)";
  if (!S.llm && !S.usage.llm_calls_started) $("llm-calls").textContent = "無効";
  $("save").textContent = S.dirty ? "保存(未保存の変更あり)" : "保存";
  notice("budget", S.exhausted.includes("max_events")
    ? "max_events を使い切ったので、Module は動かない。続けるには Pause して Policy で上限を上げる。" : null);
  notice("llm", S.llm_missing
    ? "llm の Module があるが LLM は無効である。Resume すると、その Event は失敗として消費される。動かすには --live-llm を付けて起動する。"
    : S.llm_scripted ? "LLM は呼んでいない。llm の Module には、用意した台本の応答を返している。" : null);
  drawMap(previous);
  drawHistory();
  refreshPanel();
  const pictured = S.modules.find((m) => m.scene || m.talk);
  if (!pictureOffered && pictured) pictureOffered = true;
  else return;
  if (view.kind === "none") open({ kind: "module", id: pictured.id });
}

function budget(id, used, limit) {
  $(id).textContent = `${S.usage[used]} / ${S.policy[limit]}`;
  $(id).className = S.exhausted.includes(limit) ? "spent" : "";
}

// --- map -------------------------------------------------------------------------

const nodes = new Map();

function drawMap(previous) {
  const showAll = $("show-terminated").checked;
  const modules = S.modules.filter((m) => showAll || m.lifecycle !== "terminated");
  const spots = layout(modules);
  const before = new Map((previous?.modules ?? []).map((m) => [m.id, m.revision]));

  for (const [key, node] of nodes) {
    if (!spots.has(key)) { node.remove(); nodes.delete(key); }
  }
  for (const m of modules) {
    const node = place(`module:${m.id}`, spots, () => open({ kind: "module", id: m.id }));
    const small = spots.get(`module:${m.id}`).w === SMALL.w;
    node.className = `node ${m.lifecycle} ${m.active ? "active" : ""} ${small ? "small" : ""}`;
    paint(node, m.color);
    if (previous && before.get(m.id) !== m.revision) {
      void node.offsetWidth; // restart the animation
      node.classList.add("changed");
    }
    node.title = node.ariaLabel = `${m.name} (${m.id}) ${m.lifecycle}`;
    if (small) { node.replaceChildren(); continue; }
    node.replaceChildren(
      el("span", { className: "title", textContent: m.name }),
      el("span", { className: "sub life", textContent: `${m.id}  ${m.behavior}` }),
      el("span", { className: "sub", textContent: m.lifecycle === "terminated" ? "terminated" : `Mailbox ${m.mailbox}` }),
    );
  }
  for (const [name, count] of Object.entries(S.boards)) {
    const node = place(`board:${name}`, spots, () => open({ kind: "board", id: name }));
    node.className = "node board";
    node.title = name;
    node.replaceChildren(
      el("span", { className: "title", textContent: name }),
      el("span", { className: "sub", textContent: "Blackboard" }),
      el("span", { className: "sub", textContent: `${count} 件` }),
    );
  }
  drawEdges(modules, spots);
  $("canvas").querySelector(".empty")?.remove();
  if (!S.modules.length) {
    $("canvas").append(el("p", { className: "empty", textContent: "Module はまだない。右上の「Module を作る」で追加する。" }));
  }
  markSelected();
}

function place(key, spots, onclick) {
  let node = nodes.get(key);
  if (!node) {
    node = el("button", { type: "button", onclick });
    nodes.set(key, node);
    $("sheet").append(node);
  }
  const spot = spots.get(key);
  node.style.left = `${spot.x}px`;
  node.style.top = `${spot.y}px`;
  return node;
}

/** Only a plain hex color from a State reaches the style. */
const hex = (color) => (typeof color === "string" && /^#[0-9a-f]{6}$/i.test(color) ? color : null);

function paint(node, color) {
  node.classList.toggle("colored", hex(color) !== null);
  node.style.setProperty("--own", hex(color) ?? "transparent");
}

function markSelected() {
  for (const [key, node] of nodes) node.setAttribute("aria-pressed", key === `${view.kind}:${view.id}`);
}

/** One row per generation, each parent above the middle of its children, Blackboards below. */
function layout(modules) {
  const spots = new Map();
  const byId = new Map(S.modules.map((m) => [m.id, m]));
  const shown = new Set(modules.map((m) => m.id));
  const children = new Map();
  const roots = [];
  for (const m of modules) {
    if (shown.has(m.parent)) children.set(m.parent, [...(children.get(m.parent) ?? []), m]);
    else roots.push(m);
  }
  const depth = (m) => { let d = 0; for (let p = m.parent; p; p = byId.get(p).parent) d++; return d; };
  // In a crowd only the first generation keeps its text; the rest become a colored tree.
  const crowded = modules.length > CROWD;
  const size = (m) => (crowded && m.parent ? SMALL : NODE);
  const top = (row) => NODE.margin + (row && NODE.h + NODE.gapY + (row - 1) * (crowded ? SMALL.h + SMALL.gapY : NODE.h + NODE.gapY));
  const offset = S.modules.length ? 0 : 60;
  const boards = Object.keys(S.boards);
  const stepX = NODE.w + NODE.gapX;
  let right = NODE.margin + (crowded ? boards.length * stepX : 0); // where the next free column starts
  let rows = 0;
  const walk = (m) => { // returns the center of m
    const { w, h, gapX } = size(m);
    const left = right;
    const centers = (children.get(m.id) ?? []).map(walk);
    const x = Math.max(left, centers.length ? (centers[0] + centers.at(-1)) / 2 - w / 2 : left);
    right = Math.max(right, x + w + gapX);
    const row = depth(m);
    rows = Math.max(rows, row + 1);
    spots.set(`module:${m.id}`, { x, y: top(row), w, h });
    return x + w / 2;
  };
  roots.forEach(walk);
  const indent = Math.max(0, (right - NODE.margin - boards.length * stepX) / 2);
  boards.forEach((name, i) => spots.set(`board:${name}`, {
    x: NODE.margin + (crowded ? 0 : indent) + stepX * i, y: crowded ? top(0) : offset + top(rows), w: NODE.w, h: NODE.h,
  }));
  return spots;
}

function drawEdges(modules, spots) {
  const svg = $("edges");
  const parts = [];
  let width = 0;
  let height = 0;
  for (const { x, y, w, h } of spots.values()) {
    width = Math.max(width, x + w + NODE.margin);
    height = Math.max(height, y + h + NODE.margin);
  }
  svg.setAttribute("width", width);
  svg.setAttribute("height", height);
  const { clientWidth, clientHeight } = $("canvas");
  const fit = Math.min(1, clientWidth / width, clientHeight / height);
  $("sheet").style.zoom = modules.length > CROWD ? Math.max(0.5, fit) : 1;
  for (const m of modules) {
    const parent = spots.get(`module:${m.parent}`);
    if (!parent) continue;
    const child = spots.get(`module:${m.id}`);
    const [x1, y1, x2, y2] = [parent.x + parent.w / 2, parent.y + parent.h, child.x + child.w / 2, child.y];
    const middle = (y1 + y2) / 2;
    parts.push(svgEl("path", { class: "lineage", d: `M${x1} ${y1}V${middle}H${x2}V${y2}` }));
  }
  for (const edge of S.edges) {
    const from = spots.get(`module:${edge.from}`);
    const to = spots.get(`${edge.kind === "message" ? "module" : "board"}:${edge.to}`);
    if (from === to && from?.w === SMALL.w) continue; // a crowd talking to itself is only noise
    if (from && to) parts.push(...arrow(from, to, edge));
  }
  svg.replaceChildren(...parts);
}

function arrow(from, to, edge) {
  const center = (s) => [s.x + s.w / 2, s.y + s.h / 2];
  const [x1, y1] = center(from);
  const [x2, y2] = center(to);
  let start, bend, end;
  if (from === to) {
    const right = from.x + from.w;
    [start, bend, end] = [[right, y1 - 16], [right + 44, y1], [right, y1 + 16]];
  } else {
    // Bent to one side, so that both directions and the lineage line stay apart.
    const length = Math.hypot(x2 - x1, y2 - y1);
    let side = edge.kind === "message" ? 48 : 16;
    // Past its neighbors in the same row an arrow has to pass below them.
    if (y1 === y2 && length > 1.5 * NODE.w + NODE.gapX) side = Math.sign(x2 - x1) * Math.min(120, length / 4);
    bend = [(x1 + x2) / 2 - ((y2 - y1) / length) * side, (y1 + y2) / 2 + ((x2 - x1) / length) * side];
    start = border(from, [x1, y1], bend);
    end = border(to, [x2, y2], bend);
  }
  const angle = Math.atan2(end[1] - bend[1], end[0] - bend[0]);
  const wing = (a) => `${end[0] - 9 * Math.cos(angle + a)} ${end[1] - 9 * Math.sin(angle + a)}`;
  const label = [0, 1].map((i) => start[i] / 4 + bend[i] / 2 + end[i] / 4);
  const text = svgEl("text", { x: label[0], y: label[1] });
  text.textContent = edge.count;
  return [
    svgEl("path", { class: edge.kind, d: `M${start.join(" ")}Q${bend.join(" ")} ${end.join(" ")}` }),
    svgEl("path", { class: `head-${edge.kind}`, d: `M${end.join(" ")}L${wing(0.4)}L${wing(-0.4)}Z` }),
    text,
  ];
}

/** Where the line from the center of a node towards a point leaves the node. */
function border({ w, h }, [cx, cy], [px, py]) {
  const [dx, dy] = [px - cx, py - cy];
  const scale = Math.min(w / 2 / Math.abs(dx || 1e-9), h / 2 / Math.abs(dy || 1e-9));
  return [cx + dx * scale, cy + dy * scale];
}

function svgEl(tag, attributes) {
  const node = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const [key, value] of Object.entries(attributes)) node.setAttribute(key, value);
  return node;
}

// --- scene ---------------------------------------------------------------------------
// A Module may keep a drawing in State.scene:
//   {"size": [w, h], "items": [{"type": "rect" | "circle" | "line", "color": "#rrggbb", ...}]}
// Circles with an id are kept between updates, so that they glide to their next place.

function drawScene(svg, scene) {
  const number = (...values) => values.every(Number.isFinite);
  if (!Array.isArray(scene?.size) || !number(...scene.size) || !Array.isArray(scene.items)) return false;
  svg.setAttribute("viewBox", `0 0 ${scene.size[0]} ${scene.size[1]}`);
  const kept = new Map([...svg.children].filter((n) => n.dataset.id).map((n) => [n.dataset.id, n]));
  const parts = [];
  for (const item of scene.items) {
    const color = hex(item?.color) ?? "#888888";
    if (item?.type === "rect" && number(item.x, item.y, item.w, item.h)) {
      parts.push(svgEl("rect", { x: item.x, y: item.y, width: item.w, height: item.h, fill: color }));
    } else if (item?.type === "line" && Array.isArray(item.points)) {
      parts.push(svgEl("polyline", { points: item.points.map(String).join(" "), stroke: color }));
    } else if (item?.type === "circle" && number(item.x, item.y, item.r)) {
      const id = `${item.id ?? ""}`;
      const node = kept.get(id) ?? svgEl("g", { "data-id": id });
      node.replaceChildren(svgEl("circle", { r: item.r, fill: color }));
      if (number(item.heading)) node.append(svgEl("line", { x2: item.r, class: "heading" }));
      node.style.transform = `translate(${item.x}px, ${item.y}px) rotate(${item.heading ?? 0}deg)`;
      parts.push(node);
    }
  }
  svg.replaceChildren(...parts);
  return true;
}

// --- conversation ----------------------------------------------------------------------
// A Module may keep a conversation with the human in State.talk: [{"from": name, "text": "..."}].
// What is typed here reaches that Module as the Message {"text": "..."}.

function conversation(id) {
  const log = el("ol", { className: "talk" });
  const hint = el("p", { className: "dim" });
  const failure = el("p", { className: "failure" });
  const input = el("textarea", { rows: 3, ariaLabel: "Agent への入力", placeholder: "例：研究室の忘年会を、予算3万円で企画して" });
  const send = form("送る", [input], async () => {
    const text = input.value.trim();
    if (text && await command("send", { target: id, data: JSON.stringify({ text }) })) input.value = "";
  });
  input.addEventListener("keydown", (event) => {
    if (event.key === "Enter" && (event.metaKey || event.ctrlKey) && !event.isComposing) send.node.requestSubmit();
  });
  const node = el("div", { className: "conversation", hidden: true }, log, failure, hint, send.node);
  let drawn = "";
  return { node, update(m) {
    node.hidden = !Array.isArray(m.state.talk);
    if (node.hidden) return;
    send.node.hidden = m.lifecycle === "terminated";
    const lines = m.state.talk.filter((t) => typeof t?.text === "string").map((t) => ({ from: `${t.from}`, text: t.text }));
    for (const e of m.mailbox) if (e.source === "human") lines.push({ from: "human", text: e.payload?.text ?? show(e.payload), waiting: true });
    if (JSON.stringify(lines) !== drawn) {
      drawn = JSON.stringify(lines);
      log.replaceChildren(...lines.map((t) => el("li", { className: `${t.from === "human" ? "mine" : ""} ${t.waiting ? "waiting" : ""}` },
        el("span", { className: "dim", textContent: t.from === "human" ? "あなた" : t.from }), el("div", { textContent: t.text }))));
      log.scrollTop = log.scrollHeight;
    }
    const asked = S.history.findLast((h) => h.kind === "human.message")?.seq ?? 0;
    const failed = S.history.findLast((h) => h.kind === "turn.failed" && h.seq > asked);
    failure.textContent = failed ? `失敗した Turn がある。${label(failed.module)}: ${failed.error}` : "";
    const busy = S.modules.filter((x) => x.active).map((x) => x.name);
    hint.textContent = S.status !== "running" ? "Resume すると、送った内容が届く。"
      : busy.length ? `活動中：${busy.join("、")}` : "活動中の Module はない。";
  } };
}

// --- history -----------------------------------------------------------------------

let lastSeq = 0;

function drawHistory() {
  const list = $("history");
  for (const entry of S.history) {
    if (entry.seq <= lastSeq) continue;
    lastSeq = entry.seq;
    const { seq, time, kind, ...rest } = entry;
    const failed = kind === "turn.failed" || kind === "budget.exhausted" || kind === "event.dropped";
    const details = el("details", { className: failed ? "failed" : "" },
      el("summary", {},
        el("span", { className: "time", textContent: new Date(time).toLocaleTimeString("ja-JP") }),
        el("span", { className: "kind", textContent: kind }),
        el("span", { className: "what", textContent: summary(kind, rest) })));
    details.addEventListener("toggle", () => {
      if (details.children.length === 1) details.append(el("pre", { textContent: show(entry) }));
    });
    list.prepend(el("li", {}, details));
  }
  while (list.children.length > 200) list.lastChild.remove();
}

function label(id) {
  const m = S.modules.find((x) => x.id === id);
  return m ? `${m.name} (${id})` : id;
}

function summary(kind, e) {
  if (kind === "turn.committed") {
    const cause = e.event.type === "birth" ? "birth" : `${label(e.event.source)} からの Message`;
    const ops = Array.isArray(e.actions) ? e.actions.map((a) => a.op).join(", ") : "Action の内容は省略";
    return `${label(e.module)}: ${cause}${ops ? ` → ${ops}` : ""}`;
  }
  if (kind === "turn.failed") return `${label(e.module)}: ${e.error}`;
  if (kind === "human.message") return `→ ${label(e.target)}: ${JSON.stringify(e.data)}`;
  if (kind === "human.append") return `→ ${e.board}: ${JSON.stringify(e.data)}`;
  if (kind === "module.created" || kind === "module.cloned") return `${e.name} (${e.module})、実行者 ${label(e.by)}`;
  if (e.module) return label(e.module) + (e.by ? `、実行者 ${label(e.by)}` : "");
  return Object.keys(e).length ? JSON.stringify(e) : "";
}

// --- panel -------------------------------------------------------------------------
// A panel is built once when it is opened. Later updates only touch its data, never its forms.

function open(next) {
  view = next;
  if (S) Object.assign(S, { version: "", module: null, board: null }); // the new panel needs its data
  const panel = $("panel");
  panel.scrollTop = 0;
  panel.replaceChildren();
  refreshPanel = panels[view.kind](panel) ?? (() => {});
  markSelected();
  refresh();
}

const section = (title, ...children) => el("section", {}, el("h3", { textContent: title }), ...children);

/** Changes need a paused System; the Kernel checks this too. */
function pausedOnly(...buttons) {
  const hint = el("p", { className: "dim", textContent: "変更するには Pause する。" });
  const update = () => {
    const paused = S?.status === "paused";
    for (const button of buttons) button.disabled = !paused;
    hint.hidden = paused;
  };
  update();
  return { hint, update };
}

function form(buttonText, fields, submit) {
  const button = el("button", { textContent: buttonText });
  const node = el("form", { onsubmit: async (event) => {
    event.preventDefault();
    button.disabled = true;
    try { await submit(); } finally { button.disabled = false; refreshPanel(); }
  } }, ...fields, button);
  return { node, button };
}

function jsonField(name, value, rows) {
  return el("textarea", { value, rows, spellcheck: false, ariaLabel: `${name} (JSON)` });
}

const panels = {
  none(panel) {
    panel.append(
      el("h2", { textContent: "詳細" }),
      el("p", { className: "dim", textContent: "Map の Module か Blackboard を選ぶと、ここに内容が出る。" }),
      el("p", { className: "dim", textContent: "Resume で Module が動き始め、Pause で止まる。変更と保存は Pause 中にできる。" }));
  },

  module(panel) {
    const id = view.id;
    const title = el("h2");
    const facts = el("dl", { className: "facts" });
    const [behavior, state, mailbox] = [el("pre"), el("pre"), el("pre")];

    const message = jsonField("Message", '{"text": ""}', 3);
    const send = form("送る", [message], () => command("send", { target: id, data: message.value }));

    const lifecycle = el("button", { onclick: () => command(S.module?.lifecycle === "sleeping" ? "wake" : "sleep", { module_id: id }) });
    const terminate = el("button", { className: "danger", textContent: "Terminate" });
    terminate.onclick = () => {
      if (terminate.dataset.armed) return command("terminate", { module_id: id });
      terminate.dataset.armed = "1";
      terminate.textContent = "もう一度押すと終了する";
      setTimeout(() => { delete terminate.dataset.armed; terminate.textContent = "Terminate"; }, 4000);
    };
    const inherit = el("input", { type: "checkbox" });
    const clone = el("button", { textContent: "Clone", onclick: async () => {
      const child = await command("clone", { source: id, inherit_state: inherit.checked });
      if (child) open({ kind: "module", id: child });
    } });

    const draft = jsonField("Behavior", "", 10);
    const modify = form("Behavior を置き換える", [draft], async () => {
      if (await command("modify", { id, behavior: draft.value }) !== undefined) editor.open = false;
    });
    const editor = el("details", { ontoggle: () => { if (editor.open && S.module) draft.value = show(S.module.behavior); } },
      el("summary", { textContent: "編集" }), modify.node);

    const gate = pausedOnly(lifecycle, clone, terminate, modify.button);
    const controls = el("div", { className: "actions" }, lifecycle, clone,
      el("label", { className: "check" }, inherit, "State も引き継ぐ"), terminate);
    const picture = svgEl("svg", { class: "scene", role: "img", "aria-label": "State.scene の絵" });
    const talk = conversation(id);
    const sendSection = section("Message を送る", send.node);
    const manage = section("管理", gate.hint, controls);

    panel.append(title, picture, talk.node, facts, sendSection, manage, section("Behavior", behavior, editor),
      section("State", state), section("Mailbox", mailbox));
    return () => {
      const m = S.module;
      if (m?.id !== id) return;
      title.textContent = m.name;
      const parent = m.lineage.parent_id;
      facts.replaceChildren(...[
        ["ID", m.id], ["Lifecycle", m.lifecycle], ["Revision", m.revision], ["世代", m.lineage.generation],
        ["親", parent ? el("button", { className: "link", textContent: label(parent), onclick: () => open({ kind: "module", id: parent }) }) : "なし"],
        ["Capabilities", m.capabilities.join(", ") || "なし"],
      ].flatMap(([k, v]) => [el("dt", { textContent: k }), el("dd", {}, v instanceof Node ? v : String(v))]));
      behavior.textContent = show(m.behavior);
      picture.toggleAttribute("hidden", !drawScene(picture, m.state.scene));
      talk.update(m);
      const shown = { ...m.state };
      if (shown.scene) shown.scene = "(上の絵)";
      if (Array.isArray(shown.talk)) shown.talk = "(上の会話)";
      state.textContent = show(shown);
      mailbox.textContent = m.mailbox.length ? show(m.mailbox) : "空";
      lifecycle.textContent = m.lifecycle === "sleeping" ? "Wake" : "Sleep";
      const dead = m.lifecycle === "terminated";
      manage.hidden = editor.hidden = dead;
      sendSection.hidden = dead || Array.isArray(m.state.talk);
      gate.update();
    };
  },

  board(panel) {
    const name = view.id;
    const data = jsonField("エントリ", '{"text": ""}', 3);
    const append = form("追記する", [data], () => command("append", { board: name, data: data.value }));
    const gate = pausedOnly(append.button);
    const count = el("p", { className: "dim" });
    const entries = el("ol", { className: "entries" });
    panel.append(el("h2", { textContent: name }), count, section("追記", gate.hint, append.node), section("エントリ", entries));
    return () => {
      gate.update();
      if (!S.board) return;
      const total = S.boards[name];
      count.textContent = `Blackboard、${total} 件${total > S.board.length ? `(新しい ${S.board.length} 件を表示)` : ""}`;
      entries.replaceChildren(...S.board.toReversed().map((e) => el("li", {},
        el("div", { className: "dim", textContent: `${e.id}  ${label(e.author)}` }), el("pre", { textContent: show(e.data) }))));
      if (!total) entries.append(el("li", { className: "dim", textContent: "まだ書き込みはない。" }));
    };
  },

  create(panel) {
    const spec = jsonField("spec", show({
      name: "New", behavior: { type: "rule", handler: "counter", config: {} }, state: {}, capabilities: [],
    }), 14);
    const create = form("作る", [spec], async () => {
      const id = await command("create", { spec: spec.value });
      if (id) open({ kind: "module", id });
    });
    const gate = pausedOnly(create.button);
    panel.append(el("h2", { textContent: "Module を作る" }), section("spec", gate.hint, create.node),
      section("使える rule handler", el("p", { className: "mono", textContent: S?.handlers.join(", ") ?? "" })),
      section("使える capability", el("p", { className: "mono", textContent: S?.capabilities.join(", ") ?? "" })),
      section("LLM の Behavior", el("pre", { textContent: show({ type: "llm", prompt: "...", model: "default" }) })));
    return gate.update;
  },

  policy(panel) {
    const rows = Object.entries(S?.policy ?? {}).map(([key, value]) => {
      const input = el("input", { value, inputMode: "decimal", ariaLabel: key });
      const button = el("button", { textContent: "変更" });
      const row = el("form", { className: "policy-row", onsubmit: (event) => {
        event.preventDefault();
        command("policy", { key, value: input.value });
      } }, el("span", { className: "mono", textContent: key }), input, button);
      return { row, button };
    });
    const gate = pausedOnly(...rows.map((r) => r.button));
    panel.append(el("h2", { textContent: "Policy" }),
      el("p", { className: "dim", textContent: "System 全体の上限。Module からは変更できない。" }),
      section("上限", gate.hint, ...rows.map((r) => r.row)));
    return gate.update;
  },

  save(panel) {
    const name = (S?.name ?? "system").replace(/[^\p{L}\p{N}_-]+/gu, "-");
    const path = el("input", { value: `${name}.cmaimage.json`, ariaLabel: "保存先" });
    const overwrite = el("input", { type: "checkbox" });
    const result = el("p");
    const reopen = el("pre");
    const quoted = (text) => `'${text.replaceAll("'", "'\\''")}'`;
    const showReopen = (text) => { reopen.textContent = `uv run cma2 gui --image ${quoted(text)}`; };
    showReopen(path.value);
    const save = form("Image を保存する", [path, el("label", { className: "check" }, overwrite, "同名のファイルを上書きする")], async () => {
      const saved = await command("snapshot", { path: path.value, overwrite: overwrite.checked });
      if (saved) showReopen(saved);
      result.textContent = saved ? `保存した: ${saved}` : "";
    });
    const gate = pausedOnly(save.button);
    const dirty = el("p", { className: "dim" });
    panel.append(el("h2", { textContent: "保存" }), dirty, section("保存先", gate.hint, save.node, result),
      section("開き直す", el("p", { textContent: "端末から次のように開く。--fork を付けると別の System として分岐する。" }),
        reopen));
    return () => {
      dirty.textContent = S.dirty ? "未保存の変更がある。" : "未保存の変更はない。";
      gate.update();
    };
  },
};

$("run").onclick = () => command(S.status === "paused" ? "resume" : "pause");
$("show-terminated").onchange = () => S && drawMap(S);
for (const button of document.querySelectorAll("[data-open]")) button.onclick = () => S && open({ kind: button.dataset.open });
open({ kind: "none" });
