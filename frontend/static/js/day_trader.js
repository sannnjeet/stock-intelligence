/* Stock Analysis -> Day Trader: the Day Trader skill's rules (MIT, Jake Schincariol) on NSE
 * prices - scan, entry timer, exit plan, Time Machine, size and risk check, one card each.
 * Nothing here places an order: a plan, a size and a PASS are information.
 *
 * Loaded before app.js; uses its helpers (el, getJson, commit, statGridOf, chartCard, table,
 * cell, skeleton, debounce, state) and postJson (options.js) only when called.
 */

"use strict";

const DT_KEY = "day-trader-v1";
const DT_UNIVERSES = [["nifty50", "NIFTY 50"], ["fno", "F&O stocks"], ["nifty500", "NIFTY 500"]];
const DT_STOPS = [["or-mid", "Range midpoint"], ["or-low", "Range low"], ["pct", "% under the entry"], ["atr", "ATR × K"], ["price", "My price"]];
const DT_TARGETS = [["1R", "1R"], ["1.5R", "1.5R"], ["2R", "2R"], ["3R", "3R"], ["price", "My price"]];
const DT_VOLUME = [["", "Any volume"], ["1", "1× the range's volume"], ["1.5", "1.5×"], ["2", "2×"]];
const DT_LIMITS = [
  ["budget", "Budget ₹"], ["cash_buffer_pct", "Cash kept %"], ["max_loss_per_trade", "Max loss a trade ₹"],
  ["max_position_pct", "Max position %"], ["max_order", "Max order ₹"], ["min_order", "Min order ₹"],
  ["max_daily_loss", "Max loss a day ₹"], ["max_trades_per_day", "Trades a day"], ["min_reward_risk", "Min reward:risk"],
  ["no_entries_before", "No entries before"], ["no_entries_after", "No entries after"], ["flat_by", "Out by"],
];
const DT_DEFAULTS = {
  budget: 100000, cash_buffer_pct: 10, max_loss_per_trade: 1000, max_position_pct: 75, max_order: 80000, min_order: 500,
  max_daily_loss: 3000, max_trades_per_day: 3, min_reward_risk: 1, no_entries_before: "09:30", no_entries_after: "15:00", flat_by: "15:15",
};
const DT_STATUS = {
  triggered: ["TRIGGERED", "up"], waiting: ["WAITING", "warn"], expired: ["EXPIRED", "muted"], forming: ["RANGE FORMING", "warn"],
  "not-open": ["NOT OPEN YET", "muted"], "no-data": ["NO DATA", "down"],
};

function dtState() {
  if (!state.dt) {
    let saved = {};
    try { saved = JSON.parse(localStorage.getItem(DT_KEY) || "{}") || {}; } catch (error) { saved = {}; }
    state.dt = {
      view: saved.view || "analysis", universe: saved.universe || "nifty50", symbol: saved.symbol || "", day: "",
      stop: saved.stop || "or-mid", stop_value: saved.stop_value || "", target: saved.target || "2R", target_price: "",
      min_volume_x: saved.min_volume_x || "", entry: "", entry_time: "", trades_today: 0, risk_today: 0,
      limits: { ...DT_DEFAULTS, ...(saved.limits || {}) },
      daily: null, dailyLoading: false, dailyError: null, orb: null, orbJob: null, orbError: null,
      trade: null, tradeLoading: false, tradeError: null, tm: null, tmLoading: false, tmError: null,
    };
  }
  return state.dt;
}

function dtSave(dt) {
  try {
    localStorage.setItem(DT_KEY, JSON.stringify({ view: dt.view, universe: dt.universe, symbol: dt.symbol, stop: dt.stop,
      stop_value: dt.stop_value, target: dt.target, min_volume_x: dt.min_volume_x, limits: dt.limits }));
  } catch (error) { /* private window */ }
}

/* The server's reason only, without the request's address ("/api/... -> HTTP 400: ..."). */
function dtReason(error) {
  const text = String((error && error.message) || error || "");
  const found = text.match(/^\S+ -> (HTTP \d+)(?:: ([\s\S]*))?$/);
  return found ? (found[2] || found[1]) : text;
}

function dtMoney(value, digits = 2) {
  return value === null || value === undefined ? "—" : `₹${Charts.fmt(value, digits)}`;
}

function dtQuery(dt, extra = {}) {
  const q = new URLSearchParams();
  const put = (key, value) => { if (value !== null && value !== undefined && value !== "") q.set(key, value); };
  put("day", dt.day);
  put("stop", dt.stop);
  if (["pct", "atr", "price"].includes(dt.stop)) put("stop_value", dt.stop_value);
  if (dt.target === "price") put("target_price", dt.target_price); else put("target", dt.target);
  put("min_volume_x", dt.min_volume_x);
  put("entry", dt.entry);
  put("entry_time", dt.entry ? dt.entry_time : "");
  put("trades_today", dt.trades_today);
  put("risk_today", dt.risk_today);
  for (const [key] of DT_LIMITS) put(key, dt.limits[key]);
  for (const [key, value] of Object.entries(extra)) put(key, value);
  return q.toString();
}

async function dtScanDaily(dt, redraw) {
  Object.assign(dt, { dailyLoading: true, dailyError: null });
  redraw();
  try {
    dt.daily = await getJson(`/api/day-trader/scan/daily?universe=${dt.universe}`);
  } catch (error) { dt.dailyError = dtReason(error); }
  dt.dailyLoading = false;
  redraw();
}

async function dtScanOrb(dt, redraw) {
  Object.assign(dt, { orbError: null, orb: null });
  try {
    const started = await postJson(`/api/day-trader/scan/orb?universe=${dt.universe}${dt.day ? `&day=${dt.day}` : ""}`, {});
    dt.orbJob = { id: started.job, stage: "Starting" };
  } catch (error) { dt.orbError = dtReason(error); redraw(); return; }
  redraw();
  const poll = async () => {
    if (!dt.orbJob) return;
    try {
      const job = await getJson(`/api/day-trader/jobs/${dt.orbJob.id}`);
      if (job.status === "running") { dt.orbJob.stage = job.stage; redraw(); setTimeout(poll, 1500); return; }
      if (job.status === "done") dt.orb = job.result; else dt.orbError = job.error;
    } catch (error) { dt.orbError = dtReason(error); }
    dt.orbJob = null;
    redraw();
  };
  setTimeout(poll, 1000);
}

async function dtCheck(dt, redraw, symbol) {
  const pick = (symbol || dt.symbol || "").trim().toUpperCase().split(/\s/)[0];
  if (!pick) return;
  Object.assign(dt, { symbol: pick, tradeLoading: true, tradeError: null, tm: null, tmError: null });
  dtSave(dt);
  redraw();
  try {
    dt.trade = await getJson(`/api/day-trader/stock/${encodeURIComponent(pick)}?${dtQuery(dt)}`);
    if (dt.trade.moved_from) dt.day = dt.trade.day;           // a weekend or holiday: the session shown
  } catch (error) { dt.tradeError = dtReason(error); dt.trade = null; }
  dt.tradeLoading = false;
  redraw();
}

async function dtRunTimeMachine(dt, redraw) {
  if (!dt.trade || !dt.trade.plan) return;
  Object.assign(dt, { tmLoading: true, tmError: null, tm: null });
  redraw();
  try {
    dt.tm = await getJson(`/api/day-trader/stock/${encodeURIComponent(dt.trade.symbol)}/time-machine?${dtQuery(dt, { day: dt.trade.day })}`);
  } catch (error) { dt.tmError = dtReason(error); }
  dt.tmLoading = false;
  redraw();
}

function dtPick(dt, redraw, symbol) {
  dt.entry = "";
  dt.entry_time = "";
  dtCheck(dt, redraw, symbol);
  setTimeout(() => document.querySelector(".dt-trade")?.scrollIntoView({ behavior: "smooth", block: "start" }), 50);
}

function dtSymbolButton(dt, redraw, symbol) {
  return el("td", {}, el("button", { class: "linklike", type: "button", text: symbol, title: `Plan a day trade in ${symbol}`,
    onclick: () => dtPick(dt, redraw, symbol) }));
}

function dtScanner(dt, redraw) {
  const chips = el("div", { class: "chips" }, DT_UNIVERSES.map(([key, label]) => el("button", {
    class: `chip${dt.universe === key ? " on" : ""}`, type: "button", text: label,
    onclick: () => { dt.universe = key; dtSave(dt); redraw(); } })));
  const actions = el("div", { class: "row-actions" }, [
    el("button", { class: "btn", type: "button", text: dt.dailyLoading ? "Scanning…" : "Daily setups",
      title: "On NSE's daily closes: 20-day breakout, bull flag, reclaimed the 20-day average, oversold, oversold bounce",
      disabled: dt.dailyLoading ? "disabled" : null, onclick: () => dtScanDaily(dt, redraw) }),
    el("button", { class: "btn", type: "button", text: dt.orbJob ? "Scanning…" : "Opening-range breakouts",
      title: dt.universe === "nifty500" ? "Over the NIFTY 50 or the F&O stocks (each chart is one request)"
        : "Which charts closed a 5-minute bar above their first 15 minutes' high - after 09:35",
      disabled: dt.orbJob || dt.universe === "nifty500" ? "disabled" : null, onclick: () => dtScanOrb(dt, redraw) }),
  ]);
  const parts = [chips, actions];
  if (dt.dailyError) parts.push(el("p", { class: "warn-line", text: dt.dailyError }));
  const d = dt.daily;
  if (d) {
    parts.push(el("p", { class: "hint", text: d.as_of
      ? `${d.hits.length} of ${d.scanned} ${d.label} charts matched a rule on NSE's closes to ${longDate(d.as_of)}`
        + (d.short ? ` · ${d.short} with fewer than 30 days of closes kept (${d.days_kept} kept so far)` : "")
        + (d.illiquid ? ` · ${d.illiquid} under ₹20 or 1 lakh shares left out` : "")
        + ". Matched a rule - not a buy."
      : "No NSE daily closes stored yet." }));
    if (d.hits.length) parts.push(el("div", { class: "table-wrap" }, el("table", { class: "compact" }, table(
      ["Stock", "Close", "Setups", "RSI 14", "20-day high", "20-day avg", "Traded ₹ cr"],
      d.hits.map((h) => [dtSymbolButton(dt, redraw, h.symbol), cell(dtMoney(h.close), "num"), cell(h.names.join(", ")),
        cell(h.rsi == null ? "—" : Charts.fmt(h.rsi, 1), "num"), cell(dtMoney(h.high20), "num"), cell(dtMoney(h.ma20), "num"),
        cell(Charts.fmt(h.value_cr, 1), "num")]), "No chart matched."))));
  }
  if (dt.orbJob) parts.push(el("p", { class: "hint", text: `Opening-range scan: ${dt.orbJob.stage}…` }));
  if (dt.orbError) parts.push(el("p", { class: "warn-line", text: dt.orbError }));
  const o = dt.orb;
  if (o) {
    parts.push(el("p", { class: "hint", text: `${o.hits.length} of ${o.usable} usable ${o.label} charts closed above their `
      + `15-minute opening-range high by ${o.time} on ${longDate(o.day)} (${o.fetched} of ${o.requested} charts read`
      + `${o.failed.length ? `, ${o.failed.length} failed` : ""}). A later hit is closer to the price now; re-run before acting.`
      + (o.replay ? ` ${o.note}` : "") }));
    if (o.hits.length) parts.push(el("div", { class: "table-wrap" }, el("table", { class: "compact" }, table(
      ["When", "Stock", "Close", "Opening range", "Over the high"],
      o.hits.map((h) => [cell(h.time), dtSymbolButton(dt, redraw, h.symbol), cell(dtMoney(h.price), "num"),
        cell(`${dtMoney(h.range_low)} – ${dtMoney(h.range_high)}`), cell(`+${Charts.fmt(h.pct_over, 2)}%`, "num up")]),
      "None yet."))));
  }
  return chartCard("1 · Scanner", "Charts that match a rule - a list to look at, never a list of stocks to buy", el("div", {}, parts));
}

function dtSelect(options, value, onchange, label) {
  return el("select", { class: "text-input", "aria-label": label, onchange: (event) => onchange(event.target.value) },
    options.map(([key, text]) => el("option", { value: key, text, selected: key === value ? "selected" : null })));
}

function dtInput(value, onchange, attrs = {}) {
  return el("input", { class: "text-input dt-num", value: value ?? "", onchange: (event) => onchange(event.target.value), ...attrs });
}

function dtTradeCard(dt, redraw) {
  const again = () => dtCheck(dt, redraw);
  const listId = "dt-suggestions";
  const suggest = debounce(async (q) => {
    if (!q || q.length < 2) return;
    try {
      const found = await getJson(`/api/stock-analysis/search?q=${encodeURIComponent(q)}`);
      const list = document.getElementById(listId);
      if (list) list.replaceChildren(...(found.results || []).map((s) => el("option", { value: s.symbol, label: s.name })));
    } catch (error) { /* suggestions only */ }
  }, 250);
  const find = el("div", { class: "row-actions" }, [
    el("input", { class: "text-input", type: "search", list: listId, placeholder: "Stock (NSE symbol)", value: dt.symbol,
      "aria-label": "Stock", autocomplete: "off", oninput: (event) => { dt.symbol = event.target.value; suggest(event.target.value); },
      onkeydown: (event) => { if (event.key === "Enter") dtPick(dt, redraw, event.target.value); } }),
    el("datalist", { id: listId }),
    el("input", { class: "text-input", type: "date", value: dt.day, max: new Date(Date.now() + 5.5 * 3600000).toISOString().slice(0, 10),
      title: "A past session to replay (empty: today, or the last session; a weekend or holiday: the session before it)",
      "aria-label": "Day", onchange: (event) => { dt.day = event.target.value; again(); } }),
    el("button", { class: "btn primary", type: "button", text: dt.tradeLoading ? "Checking…" : "Check",
      disabled: dt.tradeLoading ? "disabled" : null, onclick: () => dtPick(dt, redraw, dt.symbol) }),
  ]);
  const settings = el("div", { class: "row-actions dt-settings" }, [
    el("label", { class: "hint" }, ["Stop ", dtSelect(DT_STOPS, dt.stop, (v) => { dt.stop = v; dtSave(dt); again(); }, "Stop")]),
    ["pct", "atr", "price"].includes(dt.stop) ? dtInput(dt.stop_value, (v) => { dt.stop_value = v; dtSave(dt); again(); },
      { type: "number", step: "any", min: "0", placeholder: dt.stop === "pct" ? "%" : dt.stop === "atr" ? "K, e.g. 1.5" : "₹", "aria-label": "Stop value" }) : null,
    el("label", { class: "hint" }, ["Target ", dtSelect(DT_TARGETS, dt.target, (v) => { dt.target = v; dtSave(dt); again(); }, "Target")]),
    dt.target === "price" ? dtInput(dt.target_price, (v) => { dt.target_price = v; again(); },
      { type: "number", step: "any", min: "0", placeholder: "₹", "aria-label": "Target price" }) : null,
    el("label", { class: "hint" }, ["Volume ", dtSelect(DT_VOLUME, dt.min_volume_x, (v) => { dt.min_volume_x = v; dtSave(dt); again(); }, "Volume")]),
    el("label", { class: "hint", title: "Plan ahead: the entry you expect (and the time of that bar's close), before it triggers" }, [
      "Plan ahead at ₹", dtInput(dt.entry, (v) => { dt.entry = v; again(); }, { type: "number", step: "any", min: "0", "aria-label": "Entry" }),
      " at ", dtInput(dt.entry_time, (v) => { dt.entry_time = v; again(); }, { type: "time", "aria-label": "Entry time" })]),
  ]);
  const parts = [find, settings];
  if (dt.tradeError) parts.push(el("p", { class: "warn-line", text: dt.tradeError }));
  if (dt.tradeLoading && !dt.trade) parts.push(skeleton(3));
  const t = dt.trade;
  if (t) {
    const e = t.entry || {};
    const [word, tone] = DT_STATUS[e.status] || [String(e.status || "").toUpperCase(), "muted"];
    const range = e.opening_range;
    parts.push(el("div", { class: "dt-head" }, [
      el("h3", { text: `${t.name || t.symbol} · ${t.symbol}` }),
      el("p", { class: "hint", text: `${longDate(t.day)} · ${t.replay ? (t.note || "a replay") : `live, ${t.now} IST`}`
        + ` · 5-minute bars from ${t.source || "—"} (${t.bars} so far)${t.last_price ? ` · last ₹${Charts.fmt(t.last_price, 2)}` : ""}` }),
    ]));
    if ((t.errors || []).length && !t.bars) parts.push(el("p", { class: "warn-line", text: t.errors.join(" · ") }));
    parts.push(el("p", { class: "dt-status" }, [el("span", { class: `tag ${tone}`, text: word }), " ",
      e.status === "triggered" ? `${e.trigger.time} at ₹${Charts.fmt(e.trigger.price, 2)}: ${e.reason} `
        + `(+${Charts.fmt(e.trigger.pct_over, 2)}%${e.trigger.volume_x ? `, ${Charts.fmt(e.trigger.volume_x, 2)}× the range's volume` : ""}).`
        + (e.minutes_since > 5 ? ` That was ${e.minutes_since} minutes ago: a late entry is a different trade.` : "")
        : (e.reason || "")]));
    if (range) parts.push(el("p", { class: "hint", text: `Opening range 09:15–${dtClock(555 + e.or_minutes)}: high ₹${Charts.fmt(range.high, 2)}, `
      + `low ₹${Charts.fmt(range.low, 2)} (${range.bars} of ${range.of} bars). New entries ${e.no_entries_before}–${e.no_entries_after}.`
      + (e.forming ? ` The ${e.forming.bar_start} bar is still forming (₹${Charts.fmt(e.forming.so_far, 2)} so far, closes ${e.forming.closes}); it does not count until it closes.` : "") }));
    if (t.plan_error) parts.push(el("p", { class: "warn-line", text: `Exit plan: ${t.plan_error}` }));
    const p = t.plan;
    if (p) {
      parts.push(statGridOf([
        ["Entry", dtMoney(p.entry), { small: true, delta: p.planned_ahead ? "planned ahead - not triggered" : (p.entry_time ? `at ${p.entry_time}` : "") }],
        ["Stop", dtMoney(p.stop), { small: true, tone: "down", delta: p.stop_why }],
        ["Target", dtMoney(p.target), { small: true, tone: "up", delta: p.target_why }],
        ["Risk a share", dtMoney(p.risk_per_share), { small: true, delta: `${Charts.fmt(p.risk_pct, 2)}% of the entry` }],
        ["Reward : risk", Charts.fmt(p.reward_risk, 2), { small: true }],
        ["Out by", p.flat_by, { small: true, delta: "win or lose - no overnight hold" }],
      ]));
      parts.push(el("p", { class: "hint small", text: "Set before the entry, never moved further away once on. A stop is a plan, not a guarantee: a gap or a fast market can fill past it." }));
    }
  }
  return el("div", { class: "dt-trade" }, chartCard("2 · Entry timer and exit plan",
    "The first finished 5-minute bar to CLOSE above the 15-minute opening range's high - a wick is not an entry", el("div", {}, parts)));
}

function dtClock(minutes) {
  return `${String(Math.floor(minutes / 60)).padStart(2, "0")}:${String(minutes % 60).padStart(2, "0")}`;
}

function dtSizeCard(dt, redraw) {
  const again = () => { dtSave(dt); if (dt.symbol) dtCheck(dt, redraw); };
  const inputs = el("div", { class: "dt-limits" }, [
    ...DT_LIMITS.map(([key, label]) => el("label", { class: "hint" }, [label, dtInput(dt.limits[key], (v) => { dt.limits[key] = v; again(); },
      key.startsWith("no_") || key === "flat_by" ? { type: "time", "aria-label": label } : { type: "number", step: "any", min: "0", "aria-label": label })])),
    el("label", { class: "hint" }, ["Trades taken today", dtInput(dt.trades_today, (v) => { dt.trades_today = v; again(); }, { type: "number", min: "0", "aria-label": "Trades today" })]),
    el("label", { class: "hint" }, ["Risked today ₹", dtInput(dt.risk_today, (v) => { dt.risk_today = v; again(); }, { type: "number", min: "0", "aria-label": "Risked today" })]),
    el("button", { class: "btn-small", type: "button", text: "Reset limits", onclick: () => { dt.limits = { ...DT_DEFAULTS }; again(); } }),
  ]);
  const parts = [el("p", { class: "hint", text: "Your rules, kept in this browser. Only money you can afford to lose." }), inputs];
  const t = dt.trade;
  if (t && t.size_error) parts.push(el("p", { class: "warn-line", text: `Size: ${t.size_error}` }));
  if (t && t.size) {
    const s = t.size;
    parts.push(statGridOf([
      ["Shares", s.qty, { small: true, delta: `bound by your ${s.decided_by}` }],
      ["Order", dtMoney(s.value), { small: true, delta: `at ₹${Charts.fmt(s.price, 2)}${s.fresher_price ? " (the price now, above the entry)" : ""}` }],
      ["Loss at the stop", dtMoney(s.max_loss), { small: true, tone: "down", delta: `${s.qty} × ₹${Charts.fmt(s.risk_per_share, 2)}` }],
      ["Reward : risk", Charts.fmt(s.reward_risk, 2), { small: true }],
    ]));
    parts.push(el("div", { class: "table-wrap" }, el("table", { class: "compact" }, table(["Limit", "The math", "Shares"],
      s.limits.map((r) => [cell(r.limit + (r.decides ? " - decides it" : ""), r.decides ? "up" : null), cell(r.math), cell(r.shares, "num")]), ""))));
  }
  if (t && t.risk) {
    const r = t.risk;
    parts.push(el("p", { class: "dt-status" }, [el("span", { class: `tag ${r.verdict === "PASS" ? "up" : "down"}`, text: r.verdict }), " ",
      r.verdict === "PASS" ? "The plan keeps to every limit." : `Blocked by: ${r.blocked.join(", ")}.`]));
    parts.push(el("ul", { class: "dt-checks" }, r.checks.map((c) => el("li", { class: c.ok ? "" : "down", text: `${c.ok ? "✓" : "✗"} ${c.check}: ${c.text}` }))));
    parts.push(el("p", { class: "hint small", text: "A PASS only means the plan keeps to your limits - it is not a yes. Nothing here places an order; your broker's price is the one that fills." }));
  }
  if (!t) parts.push(el("p", { class: "placeholder", text: "Check a stock to size it." }));
  return chartCard("4 · Size and risk check", "Whole shares inside your max loss, position cap, max order and cash - then PASS or BLOCK", el("div", {}, parts));
}

function dtTimeMachineCard(dt, redraw, fanBody) {
  const t = dt.trade;
  const parts = [el("div", { class: "row-actions" }, [
    el("button", { class: "btn primary", type: "button", text: dt.tmLoading ? "Replaying 10,000 sessions…" : "Run the Time Machine",
      disabled: !t || !t.plan || dt.tmLoading ? "disabled" : null, onclick: () => dtRunTimeMachine(dt, redraw),
      title: "The rest of the day replayed 10,000 times from the stock's own last 60 sessions, and the same rule on each of them" }),
    !t || !t.plan ? el("span", { class: "hint", text: "Needs an exit plan first." }) : null,
  ])];
  if (dt.tmError) parts.push(el("p", { class: "warn-line", text: dt.tmError }));
  if (dt.tmLoading) parts.push(el("p", { class: "hint", text: "The first run for a stock fetches its last 100 days of 1-minute prices (Dhan, else Upstox) - up to a minute." }));
  const tm = dt.tm;
  if (tm) {
    const mc = tm.mc;
    const h = tm.history;
    const pct = (v) => `${Charts.fmt(v * 100, 1)}%`;
    parts.push(el("p", { class: "hint", text: `${Charts.fmt(mc.replays, 0)} replays of ${tm.symbol}'s session from ${mc.from} to ${mc.until} `
      + `(${mc.bars_left} five-minute bars), seed ${mc.seed}, from its ${tm.sessions} full sessions ${longDate(tm.first_session)} – ${longDate(tm.last_session)}.` }));
    parts.push(statGridOf([
      ["Target first", pct(mc.p_target), { small: true, tone: "up" }],
      ["Stop first", pct(mc.p_stop), { small: true, tone: "down" }],
      ["Neither", pct(mc.p_neither), { small: true, delta: `still open at ${mc.until}` }],
      ["Green", pct(mc.p_green), { small: true, delta: `target first, or above the entry at ${mc.until}` }],
      [`Price at ${mc.until}`, dtMoney(mc.median_close), { small: true, delta: `median; 90% between ₹${Charts.fmt(mc.p5_close, 2)} and ₹${Charts.fmt(mc.p95_close, 2)}` }],
      ["Average R", `${mc.avg_R > 0 ? "+" : ""}${Charts.fmt(mc.avg_R, 3)}`, { small: true }],
    ]));
    parts.push(el("p", { class: "hint", text: `History: the same rule on each of those ${h.sessions} real sessions fired ${h.triggered} times: `
      + `${h.target} target, ${h.stop} stop, ${h.close} neither.${h.avg_R == null ? "" : ` Average R ${h.avg_R > 0 ? "+" : ""}${Charts.fmt(h.avg_R, 3)}.`}` }));
    parts.push(el("p", { class: "dt-verdict", text: tm.verdict }));
    for (const note of tm.notes || []) parts.push(el("p", { class: "hint", text: note }));
    parts.push(chartCard("The replays, bar by bar", "Median, with the middle half and 90% of the replays", fanBody));
    parts.push(el("p", { class: "hint small", text: `Built from its last ${tm.sessions} sessions: a simulation, not a prediction - results, news and halts can do what those sessions never did. `
      + "A gap through the stop counts as -1R here; a real fill can be worse." + (tm.note ? ` ${tm.note}` : "") }));
  }
  return chartCard("3 · Time Machine", "How often the plan hits the target first, the stop first, or neither - before you risk a rupee", el("div", {}, parts));
}

function dtView(dt, redraw, fanBody) {
  if (!dt.symbol && state.sa && state.sa.symbol) dt.symbol = state.sa.symbol;
  if (dt.symbol && !dt.trade && !dt.tradeLoading && !dt.tradeError && !dt.tried) {
    dt.tried = true;
    setTimeout(() => dtCheck(dt, redraw), 0);
  }
  const steps = [
    ["Before 09:15", "1 · Scanner → Daily setups: stocks whose daily closes match a rule (breakout, bull flag, back above the 20-day average, oversold). A list to look at, not to buy."],
    ["After 09:35", "1 · Scanner → Opening-range breakouts: stocks whose 5-minute bar closed above their first 15 minutes' high, and when. Click a stock to plan it."],
    ["The entry", "2 · Type a stock (or click one) → Check. WAITING says how far it is from the range high; TRIGGERED gives the time and price - the first 5-minute close above it, never a wick. Press Check again as bars close."],
    ["The exit", "Choose the stop (range midpoint is the default) and the target (2R = twice the risk). Out by 15:15 whatever happens. 'Plan ahead' plans at your own price before it triggers."],
    ["The odds", "3 · Run the Time Machine: the rest of the day replayed 10,000 times from the stock's own last 60 sessions, and the same rule on each of them. Close to a coin flip means no edge."],
    ["The size", "4 · Put in your budget and the most you will lose on one trade: it says how many shares, which limit decided it, and PASS or BLOCK against your rules."],
    ["Practise", "Pick a past date to replay that whole session (a weekend or holiday shows the session before it). On a holiday or before 09:15 it replays the last session by itself."],
  ];
  return [
    el("p", { class: "hint", text: "The Day Trader skill's rules (Jake Schincariol, MIT licence) on NSE prices: scan, entry, exit plan, Time Machine, size, risk check. "
      + "Long trades only, 5-minute bars, out by the close. Most people who day trade lose money; nothing here is advice and nothing here places an order." }),
    el("details", { class: "dt-how" }, [
      el("summary", { text: "How to use it" }),
      el("ol", {}, steps.map(([when, what]) => el("li", {}, [el("b", { text: `${when}: ` }), what]))),
    ]),
    dtScanner(dt, redraw),
    dtTradeCard(dt, redraw),
    dtTimeMachineCard(dt, redraw, fanBody),
    dtSizeCard(dt, redraw),
  ];
}

function dtSignature(dt) {
  return [dt.universe, dt.daily, dt.dailyLoading, dt.dailyError, dt.orb, dt.orbJob && dt.orbJob.stage, dt.orbError, dt.trade, dt.tradeLoading,
    dt.tradeError, dt.tm, dt.tmLoading, dt.tmError, dt.stop, dt.target, dt.min_volume_x, dt.limits];
}

function dtDrawFan(dt, fanBody) {
  const mc = dt.tm && dt.tm.mc;
  if (!mc || !mc.bands || !fanBody.isConnected) return;
  const [hh, mm] = mc.from.split(":").map(Number);
  const start = hh * 60 + mm;
  const points = mc.bands.map((b, j) => ({ x: dtClock(start + 5 * j), y: b[2], p5: b[0], p25: b[1], p75: b[3], p95: b[4] }));
  Charts.line(fanBody, points, { height: 240, label: "median", color: "accent", trendColor: false, format: (v) => `₹${Charts.fmt(v, 2)}`,
    baseline: dt.tm.plan.entry,
    overlays: [{ key: "p95", label: "95th", color: "up" }, { key: "p75", label: "75th", color: "accent2" },
      { key: "p25", label: "25th", color: "accent2" }, { key: "p5", label: "5th", color: "down" }] });
}
