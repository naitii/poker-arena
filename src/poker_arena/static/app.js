"use strict";

// All server data reaches the page through textContent, never innerHTML.
const $ = (id) => document.getElementById(id);
const store = {
  get: (k) => JSON.parse(sessionStorage.getItem(k) || "null"),
  set: (k, v) => sessionStorage.setItem(k, JSON.stringify(v)),
  del: (k) => sessionStorage.removeItem(k),
};

let auth = store.get("auth");
let seat = store.get("seat"); // {code, session_id, ws_url}
let hosting = store.get("hosting");
let socket = null;
let view = null; // table state built from welcome + events

const notice = (text) => { $("notice").textContent = text || ""; };

function el(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  return node;
}

const SUITS = { c: "♣", d: "♦", h: "♥", s: "♠" };
const rankOf = (c) => c[0].replace("T", "10");
const pretty = (codes) => codes.map((c) => rankOf(c) + SUITS[c[1]]).join(" ");

function card(code) {
  if (!code) return el("span", undefined, "card back");
  const node = el("span", rankOf(code), "card" + ("dh".includes(code[1]) ? " red" : ""));
  node.append(el("i", SUITS[code[1]]));
  return node;
}

// Rebuild only when the cards change, so the deal animation plays once.
function setCards(node, codes) {
  const key = JSON.stringify(codes);
  if (node.dataset.key === key) return;
  node.dataset.key = key;
  node.replaceChildren(...codes.map(card));
}

// Break an amount into stacks of coloured chips (at most three stacks of six).
const CHIP_VALUES = [[500, "#6d3bbd"], [100, "#22252d"], [25, "#1d8a52"], [5, "#bd2438"], [1, "#3a6fb5"]];
function setChips(node, amount) {
  if (node.dataset.amount === String(amount)) return;
  node.dataset.amount = String(amount);
  const columns = [];
  let rest = amount;
  for (const [value, colour] of CHIP_VALUES) {
    const count = Math.floor(rest / value);
    rest %= value;
    if (!count || columns.length === 3) continue;
    const column = el("div", undefined, "column");
    for (let i = 0; i < Math.min(count, 6); i++) {
      const chip = el("span", undefined, "chip");
      chip.style.setProperty("--c", colour);
      column.append(chip);
    }
    columns.push(column);
  }
  node.className = "chips";
  node.replaceChildren(...columns);
}

async function api(method, path, body) {
  const headers = { "Content-Type": "application/json" };
  if (auth) headers.Authorization = "Bearer " + auth.token;
  const res = await fetch(path, { method, headers, body: body && JSON.stringify(body) });
  const data = res.status === 204 ? null : await res.json().catch(() => null);
  if (!res.ok) {
    if (res.status === 401 && auth && path !== "/auth/login") signOut();
    const detail = data && data.detail;
    const text = Array.isArray(detail) ? detail.map((d) => d.msg).join("; ") : detail && detail.message;
    throw new Error(text || res.statusText);
  }
  return data;
}

const guard = (fn) => async (event) => {
  if (event) event.preventDefault();
  notice("");
  try { await fn(event); } catch (e) { notice(e.message); }
};

function show() {
  $("auth").hidden = !!auth;
  $("logout").hidden = !auth;
  $("who").textContent = auth ? auth.username : "";
  $("room-info").hidden = !auth || !seat;
  $("lobby").hidden = !auth || !!seat;
  $("table").hidden = !auth || !seat;
  $("host").hidden = !auth || !hosting;
  $("host-code").textContent = hosting || "";
}

function signOut() {
  auth = seat = hosting = null;
  ["auth", "seat", "hosting"].forEach(store.del);
  if (socket) socket.close();
  show();
}

function leftTable() {
  seat = view = null;
  store.del("seat");
  $("log").replaceChildren();
  $("hands").replaceChildren();
  $("hand-detail").hidden = true;
  $("actions").replaceChildren();
  show();
}

// ---- forms ----

$("auth-form").addEventListener("submit", guard(async (event) => {
  const { username, password } = Object.fromEntries(new FormData(event.target));
  if (event.submitter.value === "register") {
    await api("POST", "/auth/register", { username, password, player_type: "human" });
  }
  const res = await api("POST", "/auth/login", { username, password });
  if (res.player_type !== "human") throw new Error("That is a bot account.");
  auth = { token: res.token, username };
  store.set("auth", auth);
  event.target.reset();
  show();
}));

$("logout").addEventListener("click", guard(async () => {
  try { await api("POST", "/auth/logout"); } finally { signOut(); }
}));

$("create-form").addEventListener("submit", guard(async (event) => {
  const { variant, deadline_s, ...numbers } = Object.fromEntries(new FormData(event.target));
  const config = Object.fromEntries(Object.entries(numbers).map(([k, v]) => [k, Number(v)]));
  const room = await api("POST", "/rooms", { ...config, variant, deadline_ms: Number(deadline_s) * 1000 });
  hosting = room.code;
  store.set("hosting", hosting);
  $("created-code").textContent = room.code;
  $("created-password").textContent = room.password;
  $("created").hidden = false;
  $("join-form").code.value = room.code;
  $("join-form").password.value = room.password;
  show();
}));

$("join-form").addEventListener("submit", guard(async (event) => {
  const form = Object.fromEntries(new FormData(event.target));
  const code = form.code.toUpperCase();
  const body = { password: form.password };
  if (form.buy_in) body.buy_in = Number(form.buy_in);
  const res = await api("POST", `/rooms/${encodeURIComponent(code)}/join`, body);
  seat = { code, session_id: res.session_id, ws_url: res.ws_url };
  store.set("seat", seat);
  show();
  connect();
}));

$("start").addEventListener("click", guard(() => api("POST", `/rooms/${hosting}/start`)));
$("stop").addEventListener("click", guard(() => api("POST", `/rooms/${hosting}/stop`)));
$("sit").addEventListener("click", () => send({ type: view && view.sittingOut ? "sit_in" : "sit_out" }));
$("leave").addEventListener("click", guard(async () => {
  await api("POST", `/rooms/${seat.code}/leave`);
  if (!socket || socket.readyState !== WebSocket.OPEN) leftTable();
  else notice("Leaving after this hand.");
}));

for (const tab of document.querySelectorAll("[data-tab]")) {
  tab.addEventListener("click", () => {
    for (const t of document.querySelectorAll("[data-tab]")) t.classList.toggle("active", t === tab);
    for (const pane of document.querySelectorAll("[data-pane]")) pane.hidden = pane.dataset.pane !== tab.dataset.tab;
    if (tab.dataset.tab === "history") $("load-hands").click();
  });
}

$("load-hands").addEventListener("click", guard(async () => {
  const { hands } = await api("GET", `/rooms/${seat.code}/hands`);
  $("hands").replaceChildren(...hands.map((h) => {
    const item = el("li");
    const button = el("button", `Hand #${h.hand_no}`);
    button.addEventListener("click", guard(async () => {
      const hand = await api("GET", `/hands/${h.hand_id}`);
      $("hand-detail").textContent = hand.events.map(describe).filter(Boolean).join("\n");
      $("hand-detail").hidden = false;
    }));
    item.append(button);
    return item;
  }));
}));

// ---- socket ----

function send(message) {
  if (socket && socket.readyState === WebSocket.OPEN) socket.send(JSON.stringify(message));
}

function connect() {
  const ws = new WebSocket((location.protocol === "https:" ? "wss://" : "ws://") + location.host + "/ws");
  socket = ws;
  ws.onopen = () => send({ type: "hello", player_type: "human", session_id: seat.session_id });
  ws.onmessage = (event) => { if (ws === socket) receive(JSON.parse(event.data)); };
  ws.onclose = () => {
    if (ws !== socket || !seat) return;
    notice("Disconnected. Reconnecting…");
    setTimeout(() => { if (ws === socket && seat) connect(); }, 1500);
  };
}

const nameOf = (id) => (view && view.names[id]) || id;

function describe(m) {
  switch (m.type) {
    case "hand_started": return `— Hand #${m.hand_no} —`;
    case "cards_dealt": return `You were dealt ${pretty(m.cards)}`;
    case "player_acted":
      return `${nameOf(m.player_id)} ${m.action}${m.action === "raise" ? " to " + m.street_total : ""}` +
        `${m.action === "call" ? " " + m.amount : ""}${m.all_in ? " (all-in)" : ""}${m.auto ? " (timeout)" : ""}`;
    case "board_revealed": return `${m.street}: ${pretty(m.board)}`;
    case "showdown":
      return m.hands.map((h) => `${nameOf(h.player_id)} shows ${pretty(h.cards)} (${h.rank.replaceAll("_", " ")})`).join("; ");
    case "hand_finished":
      return m.payouts.map((p) => `${nameOf(p.player_id)} wins ${p.amount}`).join("; ");
    case "player_busted": return `${nameOf(m.player_id)} is busted`;
    case "seat_update": return `${m.name}: ${m.change.replace("_", " ")}`;
    case "room_status": return m.running ? "Game started" : "Game stopped";
    default: return null;
  }
}

function log(text) {
  if (!text) return;
  $("log").append(el("li", text, text.startsWith("—") ? "head" : ""));
  while ($("log").children.length > 200) $("log").firstChild.remove();
  $("log").scrollTop = $("log").scrollHeight;
}

function applyStacks(stacks, pot) {
  view.pot = pot;
  for (const s of stacks) Object.assign(view.players[s.player_id] || {}, s);
}

function receive(m) {
  if (m.type === "error") {
    notice(m.message);
    if (m.code === "invalid_session") leftTable();
    return;
  }
  if (m.type === "welcome") {
    notice("");
    view = {
      me: m.player_id, config: m.config, running: m.running, players: {}, names: {},
      board: [], pot: 0, mine: [], turn: null, acting: null, result: "",
      spectator: m.seat === null, sittingOut: false,
    };
    newHand();
    for (const p of m.players) {
      view.players[p.player_id] = { ...p };
      view.names[p.player_id] = p.name;
      if (p.player_id === view.me) view.sittingOut = p.sitting_out;
    }
    for (const row of m.leaderboard) view.names[row.player_id] = row.name;
    if (m.hand) {
      const h = m.hand;
      Object.assign(view, { board: h.board, mine: h.hole_cards || [], acting: h.to_act,
        dealer: h.dealer_seat, sb: h.sb_seat, bb: h.bb_seat });
      for (const s of h.stacks) if (view.players[s.player_id]) view.players[s.player_id].inHand = true;
      applyStacks(h.stacks, h.pot);
    }
    board(m.leaderboard);
    buildSeats();
    return render();
  }
  if (!view) return;
  log(describe(m));
  switch (m.type) {
    case "seat_update":
      view.names[m.player_id] = m.name;
      if (m.player_id === view.me) {
        if (m.change === "left") return leftTable();
        view.sittingOut = m.sitting_out;
        if (m.seat !== null && view.spectator) { view.spectator = false; buildSeats(); }
      }
      if (m.change === "left") delete view.players[m.player_id];
      else view.players[m.player_id] = { ...view.players[m.player_id], ...m };
      if (m.player_id === view.me && m.change === "joined") buildSeats();
      break;
    case "room_status": view.running = m.running; break;
    case "hand_started":
      newHand();
      for (const p of m.players) view.names[p.player_id] = p.name;
      for (const s of m.stacks) if (view.players[s.player_id]) view.players[s.player_id].inHand = true;
      Object.assign(view, { dealer: m.dealer_seat, sb: m.sb_seat, bb: m.bb_seat });
      applyStacks(m.stacks, m.pot);
      break;
    case "cards_dealt": view.mine = m.cards; break;
    case "your_turn":
      view.turn = { ...m, ends: Date.now() + m.deadline_ms };
      view.acting = m.seat;
      break;
    case "player_acted": {
      if (m.player_id === view.me) view.turn = null;
      view.acting = null;
      applyStacks(m.stacks, m.pot);
      const p = view.players[m.player_id];
      if (p) p.last = m.all_in ? "all-in" : m.action;
      break;
    }
    case "board_revealed":
      view.board = m.board;
      for (const p of Object.values(view.players)) p.last = "";
      applyStacks(m.stacks, m.pot);
      break;
    case "showdown":
      for (const h of m.hands) {
        const p = view.players[h.player_id];
        if (p) Object.assign(p, { shown: h.cards, last: h.rank.replaceAll("_", " ") });
      }
      break;
    case "hand_finished":
      view.turn = view.acting = null;
      view.result = m.payouts.map((w) => `${nameOf(w.player_id)} wins ${w.amount}`).join(" · ");
      for (const c of m.chips) Object.assign(view.players[c.player_id] || {}, { stack: c.stack, bet: 0 });
      for (const w of m.payouts) if (view.players[w.player_id]) view.players[w.player_id].won = w.amount;
      view.pot = 0;
      break;
    case "player_busted":
      if (view.players[m.player_id]) view.players[m.player_id].seat = null;
      if (m.player_id === view.me) { view.spectator = true; view.mine = []; }
      break;
    case "leaderboard": board(m.standings); break;
  }
  render();
}

function newHand() {
  for (const p of Object.values(view.players)) {
    Object.assign(p, { bet: 0, folded: false, all_in: false, inHand: false, shown: null, last: "", won: 0 });
  }
  Object.assign(view, { board: [], mine: [], result: "", turn: null, acting: null, sb: null, bb: null });
}

function board(rows) {
  $("leaderboard").replaceChildren(...rows.map((r) => {
    const tr = el("tr");
    tr.append(el("td", r.name + (r.busted ? " (busted)" : "")), el("td", r.stack),
      el("td", (r.net > 0 ? "+" : "") + r.net, r.net > 0 ? "up" : r.net < 0 ? "down" : ""));
    return tr;
  }));
}

// ---- table ----

// Seats sit on an ellipse, rotated so that you are always at the bottom.
function buildSeats() {
  const count = view.config.seats;
  const mine = view.players[view.me];
  const offset = mine && mine.seat !== null && mine.seat !== undefined ? mine.seat : 0;
  view.nodes = Array.from({ length: count }, (_, n) => {
    const angle = (2 * Math.PI * ((n - offset + count) % count)) / count;
    const at = (node, rx, ry) => {
      // Clamped so side seats never hang off a narrow screen.
      node.style.left = `clamp(var(--half), ${50 - rx * Math.sin(angle)}%, 100% - var(--half))`;
      node.style.top = `${50 + ry * Math.cos(angle)}%`;
      return node;
    };
    const box = at(el("div", undefined, "seat"), 40, 38);
    const hole = el("div", undefined, "cards hole");
    const plate = el("div", undefined, "plate");
    const who = el("div", undefined, "who");
    const avatar = el("span", undefined, "avatar");
    const name = el("span");
    const stack = el("div", undefined, "stack-size");
    const state = el("div", undefined, "state");
    const clock = el("div");
    const badge = el("span", undefined, "badge");
    const bet = at(el("div", undefined, "bet"), 24, 23);
    const betChips = el("div");
    const betText = el("b");
    bet.append(betChips, betText);
    bet.style.setProperty("--side", Math.abs(Math.sin(angle)).toFixed(2));
    who.append(avatar, name);
    plate.append(who, stack, state, clock);
    box.append(hole, plate, badge);
    return { box, hole, plate, avatar, name, stack, state, clock, badge, bet, betChips, betText };
  });
  $("seats").replaceChildren(...view.nodes.flatMap((s) => [s.box, s.bet]));
}

function renderSeat(node, n) {
  const p = Object.values(view.players).find((x) => x.seat === n);
  node.box.className = "seat";
  node.bet.hidden = !p || !p.bet;
  for (const part of [node.hole, node.stack, node.state, node.avatar, node.badge]) part.hidden = !p;
  if (!p) {
    node.box.classList.add("empty");
    node.name.textContent = "Empty seat";
    node.clock.className = "";
    return;
  }
  const me = p.player_id === view.me;
  const flags = { me, acting: view.acting === n, folded: p.folded, winner: p.won > 0 };
  for (const [flag, on] of Object.entries(flags)) node.box.classList.toggle(flag, !!on);

  node.name.textContent = p.name + (p.player_type === "bot" ? " 🤖" : "");
  node.avatar.textContent = p.name.slice(0, 1);
  const hue = [...p.name].reduce((h, ch) => (h * 31 + ch.charCodeAt(0)) % 360, 0);
  node.avatar.style.background = `hsl(${hue} 55% 42%)`;
  node.stack.textContent = p.stack.toLocaleString();
  setChips(node.betChips, p.bet || 0);
  node.betText.textContent = p.bet || "";
  node.badge.textContent = view.dealer === n ? "D" : view.sb === n ? "SB" : view.bb === n ? "BB" : "";
  node.state.textContent = p.won ? `+${p.won}`
    : p.sitting_out ? "sitting out" : p.last || (p.folded ? "fold" : p.all_in ? "all-in" : "");

  let hole = [];
  if (me && view.mine.length) hole = view.mine;
  else if (p.shown) hole = p.shown;
  else if (p.inHand && !p.folded) hole = [null, null];
  setCards(node.hole, hole);

  // A countdown bar; only your own clock is known to the client.
  const turn = me && view.turn && view.acting === n ? view.turn : null;
  const key = turn ? turn.turn_id : "";
  if (node.clock.dataset.turn !== key) {
    node.clock.dataset.turn = key;
    node.clock.className = turn ? "clock" : "";
    if (turn) node.clock.style.animationDuration = `${turn.deadline_ms}ms`;
  }
}

function render() {
  const c = view.config;
  const tags = [
    el("span", `Room ${seat.code}`, "tag"),
    el("span", `${c.variant === "nl" ? "No-Limit" : "Limit"} ${c.sb}/${c.bb}`, "tag"),
    el("span", view.running ? "● Live" : "Paused", "tag" + (view.running ? " live" : "")),
  ];
  if (view.spectator) tags.push(el("span", "Spectating", "tag"));
  $("room-info").replaceChildren(...tags);
  $("sit").hidden = view.spectator;
  $("sit").textContent = view.sittingOut ? "Sit in" : "Sit out";

  view.nodes.forEach(renderSeat);
  setCards($("board"), view.board);
  $("pot").textContent = view.pot ? `Pot ${view.pot.toLocaleString()}` : "";
  setChips($("pot-chips"), view.pot || 0);
  renderStatus();
  renderActions();
}

function renderStatus() {
  const status = $("status");
  status.className = "status" + (view.result ? " win" : "");
  if (view.result) return status.replaceChildren(view.result);
  if (view.running) {
    const ready = Object.values(view.players).filter((p) => p.seat !== null && !p.sitting_out).length;
    return status.replaceChildren(ready < 2 ? "Waiting for more players…" : "");
  }
  const nodes = [el("div", "Waiting for the host to start")];
  if (hosting === seat.code) {
    const go = el("button", "▶ Start game", "primary");
    go.addEventListener("click", () => $("start").click());
    nodes.push(go);
  }
  status.replaceChildren(...nodes);
}

// ---- actions ----

function renderActions() {
  const turn = view.turn;
  const box = $("actions");
  // Keep the controls (and the chosen raise size) while the turn is unchanged.
  const current = turn ? turn.turn_id : "";
  if (box.dataset.turn === current && !!box.childElementCount === !!turn) return;
  box.dataset.turn = current;
  if (!turn) return box.replaceChildren();

  const act = (action, amount) => {
    send({ type: "action", turn_id: turn.turn_id, action, amount });
    view.turn = null;
    renderActions();
  };
  const buttons = el("div", undefined, "buttons");
  const rows = [buttons];
  const button = (label, key, className, onClick) => {
    const node = el("button", label, className);
    node.dataset.key = key;
    node.append(el("kbd", key.toUpperCase()));
    node.addEventListener("click", onClick);
    buttons.append(node);
    return node;
  };

  for (const a of turn.legal_actions) {
    if (a.action === "fold") button("Fold", "f", "fold", () => act("fold"));
    else if (a.action === "check") button("Check", "c", "call", () => act("check"));
    else if (a.action === "call") button(`Call ${a.amount}`, "c", "call", () => act("call"));
    else {
      let amount = a.min;
      const raise = button("", "r", "raise", () => act("raise", amount));
      const label = document.createTextNode("");
      raise.prepend(label);
      const slider = el("input");
      const number = el("input");
      Object.assign(slider, { type: "range", min: a.min, max: a.max, ariaLabel: "Raise size" });
      Object.assign(number, { type: "number", min: a.min, max: a.max, ariaLabel: "Raise amount" });
      const set = (value, from) => {
        amount = Math.min(a.max, Math.max(a.min, Math.round(value) || a.min));
        label.textContent = `Raise to ${amount}`;
        if (from !== slider) slider.value = amount;
        if (from !== number) number.value = amount;
      };
      slider.addEventListener("input", () => set(Number(slider.value), slider));
      number.addEventListener("input", () => set(Number(number.value), number));
      set(a.min);
      if (a.max > a.min) {
        const sizing = el("div", undefined, "sizing");
        const myBet = (turn.stacks.find((s) => s.player_id === view.me) || {}).bet || 0;
        // A pot-sized raise: call first, then raise by what is in the middle.
        const potTo = (fraction) => myBet + turn.to_call + (turn.pot + turn.to_call) * fraction;
        for (const [name, value] of [["Min", a.min], ["½ pot", potTo(0.5)], ["Pot", potTo(1)], ["All-in", a.max]]) {
          const preset = el("button", name, "small");
          preset.addEventListener("click", () => set(value));
          sizing.append(preset);
        }
        sizing.append(slider, number);
        rows.unshift(sizing);
      }
    }
  }
  box.replaceChildren(...rows);
}

document.addEventListener("keydown", (event) => {
  if (event.ctrlKey || event.metaKey || event.altKey || event.repeat) return;
  if (event.target.matches("input, textarea") || !view || !view.turn) return;
  const node = $("actions").querySelector(`[data-key="${CSS.escape(event.key.toLowerCase())}"]`);
  if (node) node.click();
});

// ---- theme and table tilt ----

function setTheme(name) {
  document.documentElement.dataset.theme = name;
  localStorage.setItem("theme", name);
  for (const b of document.querySelectorAll("[data-theme-name]")) {
    b.classList.toggle("active", b.dataset.themeName === name);
  }
}
for (const b of document.querySelectorAll("[data-theme-name]")) {
  b.addEventListener("click", () => setTheme(b.dataset.themeName));
}
setTheme(localStorage.getItem("theme") || "emerald");

// The table leans a few degrees towards the mouse.
$("stage").addEventListener("pointermove", (event) => {
  if (event.pointerType !== "mouse") return;
  const box = $("stage").getBoundingClientRect();
  const x = (event.clientX - box.left) / box.width - 0.5;
  const y = (event.clientY - box.top) / box.height - 0.5;
  $("stage").style.setProperty("--tx", `${(x * 5).toFixed(2)}deg`);
  $("stage").style.setProperty("--ty", `${(-y * 5).toFixed(2)}deg`);
});
$("stage").addEventListener("pointerleave", () => $("stage").removeAttribute("style"));

show();
if (auth && seat) connect();
