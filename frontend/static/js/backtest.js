/* The Backtest tab: Options, ETF, Stocks and Crude sub-tabs. Options is
 * basket style: saved strategies (legs by a strike rule, entry/exit, per-leg
 * stop-loss / target / Wait & Trade, what follows a stop-loss or target -
 * re-entry, re-cost, re-execute or a journey's next leg - overall stop-loss
 * / target, Range Breakout on each leg's premium or the index), each with a
 * multiplier, slippage and Day or DTE choice; run the selected ones over a
 * date range (and India VIX range) and see each one and the basket
 * combined. Baskets and settings are saved to the account. Paper only.
 *
 * Loaded before app.js; uses its helpers (el, cell, table, getJson, commit,
 * state, statGridOf, chartCard, longDate) only when called, and postJson /
 * toast / showViewError from options.js.
 */

"use strict";

const BT_OFFSETS = Array.from({ length: 21 }, (_, i) => i - 10);
const BT_WEEKDAYS = [[0, "Mon"], [1, "Tue"], [2, "Wed"], [3, "Thu"], [4, "Fri"]];
const BT_DTES = [4, 3, 2, 1, 0];
const BT_MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
const BT_SLIPPAGES = [0, 0.1, 0.25, 0.5, 0.75, 1, 1.5, 2];
const BT_VIEW_KEY = "backtest-view-v3";
const BT_TRADE_TYPES = [["intraday", "Intraday"], ["overnight", "Overnight (BTST / STBT)"], ["positional", "Positional"]];
const BT_HOLD_UNITS = [["day", "trading days"], ["month", "months"], ["year", "years"]];
const BT_HOLD_MOST = { day: 60, month: 24, year: 10 };
const BT_NEXT_CHECKS = [[0, "At the open"], [1, "1 minute after the open"], [2, "2 minutes after the open"],
  [5, "5 minutes after the open"], [15, "15 minutes after the open"], [30, "30 minutes after the open"]];

/* Held for months or years: a stock or ETF replayed on its daily prices. */
function btByDay(s) {
  return btKindOf(s) === "equity" && (s.trade_type || "intraday") === "positional" && ["month", "year"].includes(s.hold_unit);
}

/* How long a strategy holds, for its row: [pill text, its explanation]. */
function btHoldPill(s) {
  const type = s.trade_type || "intraday";
  if (type === "intraday") return ["INTRA", "Intraday: in and out the same day"];
  if (type === "overnight") return ["BTST/STBT", "Overnight: out at the exit time of the next trading day"];
  const kind = btKindOf(s);
  if (kind === "options" || kind === "crude") {
    const n = Number(s.exit_dte || 0);
    return [`POS · ${n} DTE`, n ? `Positional: out ${n} trading day${n === 1 ? "" : "s"} before expiry` : "Positional: out on the expiry day"];
  }
  const unit = kind === "equity" ? (s.hold_unit || "day") : "day";
  const n = Number(s.hold || 1);
  const word = { day: "day", month: "month", year: "year" }[unit];
  return [`POS · ${n} ${word}${n === 1 ? "" : "s"}`,
    unit === "day" ? `Positional: out at the exit time ${n} trading day${n === 1 ? "" : "s"} later` : `Positional: held ${n} ${word}${n === 1 ? "" : "s"}, from daily prices`];
}

/* The strategy editor's holding: intraday, overnight or positional, and for how long. */
function holdingBlock(s, draw) {
  const type = s.trade_type || "intraday";
  const kind = btKindOf(s);
  const options = kind === "options" || kind === "crude";
  const field = (label, child) => el("label", { class: "bt-field" }, [label, child]);
  const whole = (key, most, fallback) => el("input", { class: "text-input bt-num", type: "number", min: "1", max: String(most), step: "1",
    value: s[key] ?? fallback, onchange: (event) => { s[key] = Math.max(1, Math.min(most, Math.round(Number(event.target.value) || fallback))); draw(); } });
  const parts = [field("Trade", btSelect(type, BT_TRADE_TYPES, (v) => { s.trade_type = v; draw(); }, "Trade type"))];
  const unit = kind === "equity" ? (s.hold_unit || "day") : "day";
  if (type === "positional") {
    if (options) {
      parts.push(field("Exit on", btSelect(s.exit_dte ?? 0, Array.from({ length: 11 }, (_, n) => [n,
        n === 0 ? "the expiry day (0 DTE)" : `${n} trading day${n === 1 ? "" : "s"} before expiry`]), (v) => { s.exit_dte = Number(v); draw(); }, "Exit day")));
    } else {
      parts.push(field("Hold for", el("span", { class: "bt-pair" }, [
        whole("hold", BT_HOLD_MOST[unit], 1),
        kind === "equity"
          ? btSelect(unit, BT_HOLD_UNITS, (v) => { s.hold_unit = v; s.hold = 1; if (v !== "day") s.breakout = null; draw(); }, "Unit")
          : el("span", { class: "hint", text: "trading days" })])));
      if (unit !== "day") {
        parts.push(field(`Enter on the ${unit}'s`, el("span", { class: "bt-pair" }, [whole("period_day", 20, 1),
          el("span", { class: "hint", text: "th trading day" })])));
      }
    }
  }
  const carry = " Stop-loss, target, Wait & Trade and re-entries carry on until the exit; each later day is first checked at the open (or later - Settings), and a level crossed overnight fills at the price then.";
  const hint = type === "intraday" ? "In and out the same day."
    : type === "overnight"
      ? `In at the entry time, out at the exit time of the next trading day (BTST when buying, STBT when selling).${options ? " On an expiry day the trade is in the next expiry (Settings), from its prices downloaded for the expiry days." : ""}${carry}`
      : options
        ? `The entry days are the row's Day / DTE chips (e.g. 4 DTE); out at the exit time on the chosen day before the same expiry.${carry}`
        : unit !== "day"
          ? `In at the open of each ${unit}'s chosen trading day, out at the close of the last trading day ${s.hold > 1 ? `${s.hold} ${unit}s on (counting the first)` : `of the ${unit}`} - from daily prices, back to 2010. The stop-loss and target are watched on each day's high and low; a day opening past a level fills at its open. Entry and exit times do not apply.`
          : `The entry days are the row's weekday chips; out at the exit time ${s.hold || 1} trading day${(s.hold || 1) === 1 ? "" : "s"} later.${kind === "future" ? " A trade the near-month contract's expiry would cut short is left out." : ""}${carry}`;
  return el("div", { class: "bt-holding" }, [el("div", { class: "row-actions" }, parts), el("p", { class: "hint", text: hint })]);
}

/* A breakout leg enters when its own premium breaks the range: by default a
 * bought option on the high, a sold one on the low - and Wait & Trade waits for a
 * bought one to rise, a sold one to fall (btFollowSide keeps both with the side). */
function btLeg(side, type, offset, extra = {}) {
  return { side, option_type: type, offset, lots: 1, sl: "", sl_kind: "pct", target: "", target_kind: "pct",
    wait: "", wait_kind: "pct", wait_dir: side === "SELL" ? "down" : "up", on: side === "BUY" ? "high" : "low", ...extra };
}

/* A leg's side changed: its Wait & Trade direction and its range-break edge follow -
 * SELL: wait for the premium to fall, enter on the range low; BUY: rise, range high.
 * Either can still be set by hand afterwards. */
function btFollowSide(leg) {
  leg.wait_dir = leg.side === "SELL" ? "down" : "up";
  leg.on = leg.side === "SELL" ? "low" : "high";
}

/* What differs between the basket sub-tabs: the underlying, its expiry
 * series, trading hours and stored strikes each side of the ATM. */
const BT_KIND_INFO = {
  options: { underlyings: [["NIFTY", "NIFTY 50"], ["SENSEX", "SENSEX"]], series: [["WEEK", "Weekly expiry"], ["MONTH", "Monthly expiry"]],
    opens: "09:15", closes: "15:30", entry: "09:20", exit: "15:15", side: 10, vix: true },
  crude: { underlyings: [["CRUDEOIL", "Crude oil (MCX)"]], series: [["MONTH", "Monthly expiry"]],
    opens: "09:00", closes: "23:55", entry: "10:00", exit: "23:00", side: 3, vix: false },
  // Crude oil futures' own price: no strikes, MCX hours, lots of 100 barrels.
  future: { underlyings: [["CRUDEOIL", "Crude oil (MCX)"]], series: [["FUT", "Futures"]], opens: "09:00", closes: "23:55",
    entry: "10:00", exit: "23:00", side: 0, vix: false, noStrikes: true },
  // An NSE ETF's or stock's own price: no strikes, no expiry; quantity in shares.
  equity: { underlyings: [], series: [["EQ", "NSE"]], opens: "09:15", closes: "15:30", entry: "09:20", exit: "15:15",
    side: 0, vix: true, equity: true, noStrikes: true },
};
const BT_EQUITY_DEFAULTS = { etf: ["NIFTYBEES", 100, "ETF"], stocks: ["RELIANCE", 10, "stock"] };

function btKindOf(strategy) {
  return strategy.series === "EQ" ? "equity" : strategy.series === "FUT" ? "future"
    : strategy.underlying === "CRUDEOIL" ? "crude" : "options";
}

/* A stock, ETF or future: its own price is traded (no option type, no strike). */
function btOwnPrice(strategy) {
  return Boolean(BT_KIND_INFO[btKindOf(strategy)].noStrikes);
}

function btInfo(kind) {
  return BT_KIND_INFO[BT_EQUITY_DEFAULTS[kind] ? "equity" : kind];
}

function btNewStrategy(name = "New strategy", legs = null, kind = "options") {
  const info = btInfo(kind);
  const base = {
    id: `s${Date.now().toString(36)}${Math.floor(Math.random() * 1000)}`, name, underlying: info.underlyings.length ? info.underlyings[0][0] : "",
    series: info.series[0][0], entry: info.entry, exit: info.exit,
    legs: legs || [btLeg("SELL", "CE", 0, { sl: 30 }), btLeg("SELL", "PE", 0, { sl: 30 })],
    multiplier: 1, slippage_pct: null, day_mode: "day", weekdays: [0, 1, 2, 3, 4], dte: [0, 1, 2, 3, 4],
    overall_sl: "", overall_target: "", breakout: null,
  };
  if (BT_EQUITY_DEFAULTS[kind]) {
    const [symbol, quantity] = BT_EQUITY_DEFAULTS[kind];
    // Rule-based to begin with; the timed legs are kept for switching to Timed.
    Object.assign(base, { underlying: symbol, quantity, slippage_pct: 0.05, style: "rules", rules: btDefaultRules(),
      legs: legs || [btLeg("BUY", "CE", 0, { sl: 0.5, target: 1 })] });
  }
  return base;
}

/* Ready-made strategies on an ETF's or stock's own price. */
const BT_EQUITY_PRESETS = [
  ["Buy at entry", () => ({ legs: [btLeg("BUY", "CE", 0, { sl: 0.5, target: 1 })], breakout: null })],
  ["Sell at entry", () => ({ legs: [btLeg("SELL", "CE", 0, { sl: 0.5, target: 1 })], breakout: null })],
  ["Opening range breakout (buy)", () => ({ legs: [btLeg("BUY", "CE", 0, { on: "high", sl: 0.5, target: 1 })],
    breakout: { start: "09:15", end: "09:30", on: "premium" } })],
  ["Opening range breakdown (sell)", () => ({ legs: [btLeg("SELL", "CE", 0, { on: "low", sl: 0.5, target: 1 })],
    breakout: { start: "09:15", end: "09:30", on: "premium" } })],
];

const BT_PRESETS = [
  ["Short straddle", () => ({ legs: [btLeg("SELL", "CE", 0, { sl: 30 }), btLeg("SELL", "PE", 0, { sl: 30 })], breakout: null })],
  ["Short strangle", () => ({ legs: [btLeg("SELL", "CE", 2, { sl: 40 }), btLeg("SELL", "PE", -2, { sl: 40 })], breakout: null })],
  ["Iron condor", () => ({ legs: [btLeg("SELL", "CE", 2), btLeg("BUY", "CE", 4), btLeg("SELL", "PE", -2), btLeg("BUY", "PE", -4)], breakout: null })],
  ["Long straddle", () => ({ legs: [btLeg("BUY", "CE", 0), btLeg("BUY", "PE", 0)], breakout: null })],
  ["Bull call spread", () => ({ legs: [btLeg("BUY", "CE", 0), btLeg("SELL", "CE", 2)], breakout: null })],
  ["Opening range breakout (buy)", () => ({
    legs: [btLeg("BUY", "CE", 0, { on: "high", sl: 25, target: 50 }), btLeg("BUY", "PE", 0, { on: "high", sl: 25, target: 50 })],
    breakout: { start: "09:15", end: "09:30" } })],
  ["Range breakdown straddle (sell)", () => ({
    legs: [btLeg("SELL", "CE", 0, { on: "low", sl: 30 }), btLeg("SELL", "PE", 0, { on: "low", sl: 30 })],
    breakout: { start: "09:15", end: "09:30" } })],
];

function offsetLabel(offset) {
  return offset === 0 ? "ATM" : `ATM${offset > 0 ? "+" : ""}${offset}`;
}

function rupees(value) {
  return value === null || value === undefined ? "—" : `${value < 0 ? "-" : ""}₹${Charts.fmt(Math.abs(value), 0)}`;
}

function btIso(d) {
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
}

async function btFetch(method, path, body) {
  const response = await fetch(path, { method, headers: { "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body) });
  const payload = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(payload.detail || `HTTP ${response.status}`);
  return payload;
}

/* A minute reaching both a stop-loss and a target: which came first (engine.INSIDE_MINUTE). */
const BT_INSIDE = [["sl_first", "Stop-loss first (worst case)"], ["shape", "By the candle's shape"],
  ["seconds", "1-second prices, else the candle's shape"], ["tg_first", "Target first (best case)"]];

function btSelect(value, options, onPick, label, cls = "select") {
  return el("select", { class: cls, "aria-label": label, onchange: (event) => onPick(event.target.value) },
    options.map(([v, text]) => el("option", { value: String(v), text, selected: String(v) === String(value) ? "selected" : null })));
}

/* --- state --------------------------------------------------------------------- */

function btViewKey(kind) {
  return kind === "options" ? BT_VIEW_KEY : `${BT_VIEW_KEY}-${kind}`;
}

function btState(kind = "options") {
  state.btKinds = state.btKinds || {};
  if (!state.btKinds[kind]) {
    let saved = {};
    try { saved = JSON.parse(localStorage.getItem(btViewKey(kind)) || "{}") || {}; } catch (error) { saved = {}; }
    const today = new Date();
    state.btKinds[kind] = {
      kind, loaded: false, baskets: [], basketId: saved.basketId || null, settings: null, coverage: null,
      selected: null, from: saved.from || btIso(new Date(today.getFullYear() - 1, today.getMonth(), today.getDate())),
      to: saved.to || btIso(today), vixMin: saved.vixMin || "", vixMax: saved.vixMax || "", prices: saved.prices || "minutes",
      bulk: { multiplier: 1, slippage: "", mode: "day", weekdays: [0, 1, 2, 3, 4], dte: [0, 1, 2, 3, 4] },
      job: null, status: null, results: null, view: "combined", error: null, showNotes: false,
    };
  }
  return state.btKinds[kind];
}

function btRemember(bt) {
  try {
    localStorage.setItem(btViewKey(bt.kind), JSON.stringify({ basketId: bt.basketId, from: bt.from, to: bt.to, vixMin: bt.vixMin, vixMax: bt.vixMax,
      prices: bt.prices }));
  } catch (error) { /* private window */ }
}

function btBasket(bt) {
  return bt.baskets.find((b) => b.id === bt.basketId) || bt.baskets[0] || null;
}

async function btLoad(bt) {
  const [baskets, settings, coverage] = await Promise.all([
    getJson(`/api/backtest/baskets?kind=${bt.kind}`), getJson("/api/backtest/settings"), getJson("/api/backtest/coverage")]);
  bt.baskets = baskets.baskets;
  bt.maxStrategies = baskets.max_strategies || 30;
  bt.maxBaskets = baskets.max_baskets || 20;
  bt.settings = settings;
  bt.coverage = coverage;
  if (!bt.baskets.some((b) => b.id === bt.basketId)) bt.basketId = bt.baskets[0] ? bt.baskets[0].id : null;
  const basket = btBasket(bt);
  bt.selected = new Set(basket ? basket.strategies.map((s) => s.id) : []);
  bt.loaded = true;
}

async function btSaveBasket(bt, change) {
  const basket = btBasket(bt);
  if (!basket) return;
  try {
    const saved = await btFetch("PUT", `/api/backtest/baskets/${basket.id}`, change);
    // The page keeps its own strategy objects (rows hold references to them,
    // and the server stored exactly what was sent); only the rest is taken.
    Object.assign(basket, { name: saved.name, notes: saved.notes, updated_at: saved.updated_at });
    if (change.strategies) basket.strategies = change.strategies;
    return true;
  } catch (error) {
    toast(`Could not save: ${error.message}`);
    return false;
  }
}

/* --- the strategy editor (a dialog) ------------------------------------------------ */

const BT_STRIKE_MODES = [
  ["offset", "ATM points"], ["atm_pct", "ATM %"], ["premium", "Closest premium"],
  ["straddle_width", "Straddle width"], ["straddle_premium", "% of straddle premium"]];
const BT_STRIKE_DEFAULTS = { atm_pct: 1, premium: 100, straddle_width: 0.5, straddle_premium: 50 };
const BT_FOLLOW = [["stop", "Stop"], ["re_entry", "Re-entry"], ["re_cost", "Re-cost"], ["re_execute", "Re-execute"],
  ["next_leg", "Next leg (journey)"]];
const BT_FOLLOW_HINTS = {
  re_entry: "Same strike, when its premium comes back to the previous entry price (with Wait & Trade: W&T again from the exit minute's close).",
  re_cost: "Same strike, when its premium comes back to the first entry price (with Wait & Trade: W&T from the previous entry).",
  re_execute: "The leg's entry logic again at the close of the exit minute: a new strike by its rule, Wait & Trade as set.",
  next_leg: "A new leg starts at the close of the exit minute, with its own strike rule, stop-loss, target and what follows them.",
};
const BT_MAX_DEPTH = 5;

/* One leg as a card; a journey's next legs are cards inside it. ``remove``
 * takes the leg out of wherever it sits (the strategy, or its parent's rule). */
/* A stock's, ETF's or future's leg adding to its position: a pyramid (as the price goes its
 * way) or a reverse pyramid (averaging, as it goes against it). Off until ticked. */
function ladderBlock(leg, key, label, hint, redraw) {
  const ladder = leg[key] || { on: false, step: 2, step_kind: "pct", max_adds: 3, size: 1 };
  const save = () => { leg[key] = ladder; };
  const box = el("input", { type: "checkbox", checked: ladder.on ? "checked" : null,
    onchange: (event) => { ladder.on = event.target.checked; save(); redraw(); } });
  const num = (field, attrs) => el("input", { class: "text-input bt-num", type: "number", step: "any", value: ladder[field], ...attrs,
    onchange: (event) => { ladder[field] = Number(event.target.value); save(); } });
  const field = (text, ...children) => el("label", { class: "bt-legfield" }, [el("span", { text }), ...children]);
  return el("div", { class: "bt-legline bt-ladder" }, [
    el("label", { class: "bt-check", title: hint }, [box, `${label} - ${hint}`]),
    ladder.on ? field("Every", el("span", { class: "bt-pair" }, [num("step", { min: "0.01" }),
      btSelect(ladder.step_kind || "pct", [["pct", "%"], ["points", "₹"]], (v) => { ladder.step_kind = v; save(); }, "Step unit")])) : null,
    ladder.on ? field("Up to", el("span", { class: "bt-pair" }, [num("max_adds", { min: "1", max: "20", step: "1" }),
      el("span", { class: "bt-unit", text: "adds" })])) : null,
    ladder.on ? field("Each add ×", num("size", { min: "0.1", max: "5", step: "0.1",
      title: "Each add's size, times the one before: 1 = equal, 0.8 = shrinking (100, 80, 64...), 2 = doubling" })) : null,
  ]);
}

/* --- rule-based ETF / stock strategies (backend/backtest/rules.py) -------------------------------- */

const BT_RULE_KINDS = [["price", "Price vs its average / high / low"], ["ma_cross", "Moving-average cross"],
  ["rsi", "RSI"], ["breakout", "Breakout"]];
const BT_ENTRY_RULES = {
  price: () => ({ kind: "price", ref: "ma", average: "sma", days: 20, side: "below", pct: 3 }),
  ma_cross: () => ({ kind: "ma_cross", fast: 20, slow: 50, average: "sma", side: "above" }),
  rsi: () => ({ kind: "rsi", days: 14, side: "below", level: 30 }),
  breakout: () => ({ kind: "breakout", days: 20, side: "above" }),
};
const BT_EXIT_RULES = {
  price: () => ({ kind: "price", ref: "ma", average: "sma", days: 20, side: "above", pct: 0 }),
  ma_cross: () => ({ kind: "ma_cross", fast: 20, slow: 50, average: "sma", side: "below" }),
  rsi: () => ({ kind: "rsi", days: 14, side: "above", level: 70 }),
  breakout: () => ({ kind: "breakout", days: 10, side: "below" }),
};
/* Main ETFs the server keeps up to date daily: a list to rotate among. */
const BT_ROTATION_ETFS = ["NIFTYBEES", "BANKBEES", "JUNIORBEES", "MID150BEES", "ITBEES", "PSUBNKBEES", "PHARMABEES",
  "AUTOBEES", "CPSEETF", "GOLDBEES", "SILVERBEES", "MON100"];
const BT_PLAIN = { stop_pct: "", trail_pct: "", max_days: "", fill: "close", target_net: false, pyramid: null, reverse_pyramid: null };
const BT_RULE_PRESETS = [
  // The ETF dip routine: buy when 1% below the previous close (at that level), 3 more buys each 4%
  // below the previous one, out when the sale after slippage is 5% above the average price paid.
  ["ETF dip: buy −1%, average every −4%, sell +5% net", () => ({ ...BT_PLAIN,
    entry: [{ kind: "price", ref: "close", days: 1, side: "below", pct: 1 }], exit: [], target_pct: 5, target_net: true,
    fill: "level", reverse_pyramid: { on: true, step: 4, step_kind: "pct", max_adds: 3, size: 1 } })],
  ["Buy the dip (20-day average)", () => ({ ...BT_PLAIN, entry: [BT_ENTRY_RULES.price()], exit: [], target_pct: 6 })],
  ["Golden cross (50 / 200)", () => ({ ...BT_PLAIN, entry: [{ ...BT_ENTRY_RULES.ma_cross(), fast: 50, slow: 200 }],
    exit: [{ ...BT_EXIT_RULES.ma_cross(), fast: 50, slow: 200 }], target_pct: "" })],
  ["RSI oversold (30 → 70)", () => ({ ...BT_PLAIN, entry: [BT_ENTRY_RULES.rsi()], exit: [BT_EXIT_RULES.rsi()], target_pct: "", stop_pct: 10 })],
  ["20-day breakout", () => ({ ...BT_PLAIN, entry: [BT_ENTRY_RULES.breakout()], exit: [BT_EXIT_RULES.breakout()], target_pct: "" })],
];
const BT_ROTATION_PRESET = ["ETF rotation (furthest below its 20-day average)", () => ({ ...BT_PLAIN, pick: "list", symbols: [...BT_ROTATION_ETFS],
  entry: [{ ...BT_ENTRY_RULES.price(), pct: 0 }], exit: [], target_pct: 6,
  max_positions: 5, new_per_day: 1, reverse_pyramid: { on: true, step: 3, step_kind: "pct", max_adds: 3, size: 1 } })];

function btDefaultRules() {
  return { pick: "one", symbols: [], entry: [BT_ENTRY_RULES.price()], exit: [], target_pct: 6, stop_pct: "", trail_pct: "",
    max_days: "", fill: "close", size_kind: "amount", size: 10000, max_positions: 5, new_per_day: 1 };
}

/* An ETF or stock strategy bought and sold by rules on daily prices (not by the clock). */
function btIsRules(s) {
  return btKindOf(s) === "equity" && s.style === "rules";
}

function btRulesOf(s) {
  if (!s.rules) s.rules = btDefaultRules();
  return s.rules;
}

/* A rule in a few characters, for the strategy row. */
function btRuleShort(rule) {
  const avg = rule.average === "ema" ? "EMA" : "MA";
  if (rule.kind === "price") {
    const one = Number(rule.days) === 1;
    const ref = rule.ref === "close" ? (one ? "prev close" : `close ${rule.days}D ago`)
      : rule.ref === "high" ? (one ? "day high" : `${rule.days}D high`) : rule.ref === "low" ? (one ? "day low" : `${rule.days}D low`)
      : `${rule.days}D ${avg}`;
    return `${Number(rule.pct) ? `${rule.pct}% ` : ""}${rule.side === "above" ? ">" : "<"} ${ref}`;
  }
  if (rule.kind === "ma_cross") return `${Number(rule.fast) === 1 ? "price" : rule.fast}/${rule.slow} ${avg} ${rule.side === "below" ? "↓" : "↑"}`;
  if (rule.kind === "rsi") return `RSI${rule.days} ${rule.side === "above" ? ">" : "<"} ${rule.level}`;
  return `${rule.days}D ${rule.side === "below" ? "low ↓" : "high ↑"}`;
}

/* How a rule-based strategy sells, in a few characters. */
function btExitShort(r) {
  return [r.target_pct ? `+${r.target_pct}%${r.target_net ? " net" : ""}` : null, r.stop_pct ? `−${r.stop_pct}% SL` : null, r.trail_pct ? `trail ${r.trail_kind === "points" ? `₹${r.trail_pct}` : `${r.trail_pct}%`}${r.trail_after ? ` after +${r.trail_after_kind === "points" ? `₹${r.trail_after}` : `${r.trail_after}%`}` : ""}` : null,
    r.max_days ? `${r.max_days} days` : null, ...(r.exit || []).map(btRuleShort)].filter(Boolean).join(" · ") || "no exit";
}

/* One rule, as a sentence of fields. ``defaults``: what each kind starts as. */
function ruleRow(rule, defaults, remove, draw) {
  const num = (key, attrs = {}, again = false) => el("input", { class: "text-input bt-num", type: "number", step: "any", value: rule[key] ?? "", ...attrs,
    onchange: (event) => { rule[key] = event.target.value === "" ? "" : Number(event.target.value); if (again) draw(); } });
  const word = (text) => el("span", { class: "bt-unit", text });
  const pick = (key, options, label, after = null) => btSelect(rule[key], options, (v) => { rule[key] = v; if (after) after(v); }, label);
  const kind = btSelect(rule.kind, BT_RULE_KINDS, (v) => {
    for (const key of Object.keys(rule)) delete rule[key];
    Object.assign(rule, defaults[v]());
    draw();
  }, "Rule");
  let parts;
  if (rule.kind === "price") {
    const refs = [["ma:sma", "average over"], ["ma:ema", "EMA over"], rule.side === "above" ? ["low", "low over"] : ["high", "high over"],
      ["close", "close"]];
    const one = Number(rule.days) === 1;
    parts = [word("close"), num("pct", { min: "0", max: "90", title: "0 = simply below (or above) it" }), word("%"),
      pick("side", [["below", "below"], ["above", "above"]], "Below or above", (v) => {
        if ((v === "above" && rule.ref === "high") || (v === "below" && rule.ref === "low")) rule.ref = "ma";
        draw();
      }),
      word("its"),
      btSelect(rule.ref === "ma" ? `ma:${rule.average || "sma"}` : rule.ref, refs, (v) => {
        const was = rule.ref;
        if (v.startsWith("ma:")) { rule.ref = "ma"; rule.average = v.slice(3); } else rule.ref = v;
        if ((rule.ref === "close") !== (was === "close")) rule.days = rule.ref === "close" ? 1 : 20;
        if (rule.ref === "ma" && Number(rule.days) < 2) rule.days = 20;
        draw();
      }, "Measured from"),
      num("days", { min: rule.ref === "ma" ? "2" : "1", max: "250", step: "1" }, true),
      word(rule.ref === "close" ? (one ? "day before (the previous close)" : "days before")
        : one ? "day (the day's own)" : "days")];
  } else if (rule.kind === "ma_cross") {
    parts = [word("the"), num("fast", { min: "1", max: "249", step: "1", title: "1 = the price itself" }), word("-day"),
      pick("average", [["sma", "average"], ["ema", "EMA"]], "Average"), word("crosses"),
      pick("side", [["above", "above"], ["below", "below"]], "Above or below"),
      word("the"), num("slow", { min: "2", max: "250", step: "1" }), word("-day one")];
  } else if (rule.kind === "rsi") {
    parts = [word("RSI over"), num("days", { min: "2", max: "50", step: "1" }), word("days is"),
      pick("side", [["below", "below"], ["above", "above"]], "Below or above"), num("level", { min: "1", max: "99" })];
  } else {
    parts = [word("close"), pick("side", [["above", "above the previous"], ["below", "below the previous"]], "Above or below", () => draw()),
      num("days", { min: "2", max: "250", step: "1" }), word(rule.side === "below" ? "days' lowest low" : "days' highest high")];
  }
  return el("div", { class: "bt-legline bt-rule" }, [kind, ...parts,
    el("button", { class: "btn-small bt-remove", type: "button", text: "✕", title: "Remove this rule", onclick: remove })]);
}

/* The editor of a rule-based strategy: what it trades, when it buys and sells, how much, adding more. */
function rulesEditor(bt, s, draw) {
  const r = btRulesOf(s);
  const noun = BT_EQUITY_DEFAULTS[bt.kind][2];
  const listed = r.pick === "list";
  const optional = (key, label, title) => el("label", { class: "bt-legfield", title }, [el("span", { text: label }),
    el("input", { class: "text-input bt-num", type: "number", min: "0", step: "any", value: r[key] ?? "", placeholder: "off",
      onchange: (event) => { r[key] = event.target.value === "" ? "" : Number(event.target.value); } })]);
  const whole = (key, label, low, high, after) => el("label", { class: "bt-legfield" }, [el("span", { text: label }),
    el("input", { class: "text-input bt-num", type: "number", min: String(low), max: String(high), step: "1", value: r[key] ?? low,
      onchange: (event) => { r[key] = Math.max(low, Math.min(high, Math.round(Number(event.target.value) || low))); } }),
    el("span", { class: "bt-unit", text: after })]);
  const what = el("div", { class: "row-actions" }, [
    el("label", { class: "bt-field" }, ["Trade", btSelect(listed ? "list" : "one",
      [["one", `One ${noun}`], ["list", `The best of a list of ${noun}s (rotation)`]], (v) => {
        r.pick = v;
        if (v === "list" && !(r.symbols || []).length) r.symbols = bt.kind === "etf" ? [...BT_ROTATION_ETFS] : [s.underlying].filter(Boolean);
        draw();
      }, "What it trades")]),
    listed ? null : symbolFields(bt, s)[0],
  ]);
  const list = listed ? el("div", { class: "bt-leg" }, [
    el("div", { class: "row-actions" }, [
      el("label", { class: "bt-field bt-grow" }, [`${noun === "ETF" ? "ETFs" : "Stocks"} (NSE symbols, up to 50)`,
        el("textarea", { class: "text-input bt-symbols", rows: "2", onchange: (event) => {
          r.symbols = [...new Set(event.target.value.toUpperCase().split(/[\s,;]+/).filter(Boolean))].slice(0, 50);
          draw();
        } }, (r.symbols || []).join(", "))]),
      bt.kind === "etf" ? el("button", { class: "btn-small", type: "button", text: "The main ETFs", title: BT_ROTATION_ETFS.join(", "),
        onclick: () => { r.symbols = [...BT_ROTATION_ETFS]; draw(); } }) : null,
    ]),
    el("div", { class: "bt-legline" }, [whole("max_positions", "Hold at most", 1, 50, "at once"), whole("new_per_day", "Buy at most", 1, 10, "new a day")]),
    el("p", { class: "hint small", text: "Each day the symbols whose buy rules are all true, and that are not held, are ranked by the first rule - the deepest dip, the lowest RSI, the biggest breakout or cross - and the top ones bought. Each holding is then sold, averaged or pyramided on its own." }),
  ]) : null;
  const presets = el("div", { class: "row-actions" }, [el("span", { class: "hint", text: "Ready-made:" }),
    ...[...BT_RULE_PRESETS, ...(bt.kind === "etf" ? [BT_ROTATION_PRESET] : [])].map(([name, make]) => el("button", {
      class: "chip", type: "button", text: name,
      onclick: () => { Object.assign(r, make()); if (s.name === "New strategy") s.name = name; draw(); } }))]);
  const entry = r.entry || (r.entry = []);
  const exits = r.exit || (r.exit = []);
  const buyBlock = el("div", { class: "bt-leg bt-rules" }, [
    el("div", { class: "bt-legline" }, [el("b", { text: "Buy when" }), el("span", { class: "hint small", text: "every rule is true at a day's close" })]),
    ...entry.map((rule, i) => ruleRow(rule, BT_ENTRY_RULES, () => { entry.splice(i, 1); draw(); }, draw)),
    entry.length ? null : el("p", { class: "warn-line small", text: "Add a rule: when to buy." }),
    entry.length < 4 ? el("button", { class: "btn-small", type: "button", text: "+ Add a rule",
      title: "All of them must be true together - e.g. a dip, and above the 200-day average",
      onclick: () => { entry.push(entry.length ? { ...BT_ENTRY_RULES.price(), side: "above", pct: 0, days: 200 } : BT_ENTRY_RULES.price()); draw(); } }) : null,
  ]);
  const sellBlock = el("div", { class: "bt-leg bt-rules" }, [
    el("div", { class: "bt-legline" }, [el("b", { text: "Sell when" }), el("span", { class: "hint small", text: "whichever comes first" })]),
    el("div", { class: "bt-legline" }, [
      optional("target_pct", "Target %", "Above the average buying price - it moves as averaging or pyramiding buys more"),
      el("label", { class: "bt-check", title: "Ticked: sold where what the sale brings in - after slippage, and the charges when Settings take them - is the target % above everything paid (slippage and the buys' charges included): a net profit. Unticked: the target is the % above the average market price." }, [
        el("input", { type: "checkbox", checked: r.target_net ? "checked" : null, onchange: (event) => { r.target_net = event.target.checked; } }),
        "net (after slippage and charges)"]),
      optional("stop_pct", "Stop-loss %", "Below the average buying price"),
      el("label", { class: "bt-legfield", title: "A stock's trailing stop: sold when the price falls this far below the highest price since buying (it never moves down). 'Start after': only once the price has been this far above the average buy (blank: at once)." }, [
        el("span", { text: "Trailing stop" }),
        el("span", { class: "bt-pair" }, [
          el("input", { class: "text-input bt-num", type: "number", min: "0", step: "any", value: r.trail_pct ?? "", placeholder: "off",
            onchange: (event) => { r.trail_pct = event.target.value === "" ? "" : Number(event.target.value); draw(); } }),
          btSelect(r.trail_kind || "pct", [["pct", "%"], ["points", "₹"]], (v) => { r.trail_kind = v; }, "Unit"),
          r.trail_pct ? el("span", { class: "bt-unit", text: "below the high, start after" }) : null,
          r.trail_pct ? el("input", { class: "text-input bt-num", type: "number", min: "0", step: "any", value: r.trail_after || "",
            placeholder: "at once", onchange: (event) => { r.trail_after = event.target.value === "" ? "" : Number(event.target.value); } }) : null,
          r.trail_pct ? btSelect(r.trail_after_kind || "pct", [["pct", "%"], ["points", "₹"]], (v) => { r.trail_after_kind = v; }, "Unit") : null,
          r.trail_pct ? el("span", { class: "bt-unit", text: "profit" }) : null,
        ]),
      ]),
      optional("max_days", "After trading days", "Sold at the close of that trading day held"),
    ]),
    ...exits.map((rule, i) => ruleRow(rule, BT_EXIT_RULES, () => { exits.splice(i, 1); draw(); }, draw)),
    exits.length < 4 ? el("button", { class: "btn-small", type: "button", text: "+ Add an exit rule", title: "Any one of them true at a close sells",
      onclick: () => { exits.push(BT_EXIT_RULES.rsi()); draw(); } }) : null,
  ]);
  // A level known before the day opens: X% below the close N days before - a limit order can wait there.
  const levelOk = entry.length === 1 && entry[0].kind === "price" && entry[0].ref === "close" && entry[0].side !== "above";
  const sizing = el("div", { class: "row-actions" }, [
    el("label", { class: "bt-field" }, ["Each buy", el("span", { class: "bt-pair" }, [
      btSelect(r.size_kind || "amount", [["amount", "₹"], ["qty", "shares"]], (v) => {
        r.size_kind = v; r.size = v === "amount" ? 10000 : (s.quantity || 10); draw();
      }, "Rupees or shares"),
      el("input", { class: "text-input bt-num", type: "number", min: "1", step: "1", value: r.size ?? 10000,
        onchange: (event) => { r.size = Number(event.target.value) || 0; } })])]),
    el("label", { class: "bt-field" }, ["Signals fill at", btSelect(r.fill || "close",
      [["close", "that day's close"], ["next_open", "the next day's open"],
        ...(levelOk || r.fill === "level" ? [["level", "the level, during the day (limit order)"]] : [])],
      (v) => { r.fill = v; draw(); }, "Fill")]),
  ]);
  const levelHint = r.fill !== "level" ? null : el("p", { class: levelOk ? "hint small" : "warn-line small", text: levelOk
    ? "Bought the moment the price reaches the level (at the open when the day opens below it), and the rest of that day is watched for adds and the target. Exit rules sell at the close."
    : "Buying at the level needs one buy rule: the close X% below its close N days before - that level is known when the day opens." });
  return [what, list, presets, buyBlock, sellBlock, sizing, levelHint,
    ladderBlock(r, "pyramid", "Pyramid", "buy more as the price rises", draw),
    ladderBlock(r, "reverse_pyramid", "Reverse pyramid (average)", "buy more as the price falls", draw),
    el("p", { class: "hint", text: `From each ${noun}'s daily candles (back to 2010; fetched from Dhan, or Upstox, the first time). The rules are read on a day's close and fill at that close, the next day's open or - for a fall from an earlier close - at the level during the day; target, stop-loss, trailing stop and adds fill at their level during the day (at the open when the day opened past one). A rupee amount buys whole shares; the row's multiplier multiplies it.` }),
  ];
}

/* A leg's associated hedge (StockMock's): a protective option of the leg's type and expiry, usually
 * bought, entering with the leg and exiting with it - by its own strike rule. Beyond the stored
 * ATM±10 its premium is estimated from the index (marked in the results). */
const BT_HEDGE_OFFSETS = Array.from({ length: 81 }, (_, i) => i - 40);
/* A hedge's ATM %: of its leg's own strike (StockMock's) - CE sold at 22700, +2.5% -> 23267.5 -> 23250. */
const BT_HEDGE_PCTS = Array.from({ length: 81 }, (_, i) => (i - 40) / 4);

function hedgeRow(leg, name, redraw) {
  const h = leg.hedge || (leg.hedge = { side: "BUY", lots: 1, strike_mode: "premium", strike_value: 5, strike_match: "near", offset: 0 });
  const field = (label, ...children) => el("label", { class: "bt-legfield" }, [el("span", { text: label }), ...children]);
  const number = (key, attrs = {}) => el("input", { class: "text-input bt-num", type: "number", step: "any", value: h[key] ?? "", ...attrs,
    onchange: (event) => { h[key] = event.target.value === "" ? "" : Number(event.target.value); } });
  const mode = h.strike_mode || "offset";
  const pcts = BT_HEDGE_PCTS.includes(Number(h.strike_value)) ? BT_HEDGE_PCTS : [...BT_HEDGE_PCTS, Number(h.strike_value)].sort((a, b) => a - b);
  const strike = mode === "offset"
    ? btSelect(h.offset ?? 0, BT_HEDGE_OFFSETS.map((o) => [o, offsetLabel(o)]), (v) => { h.offset = Number(v); }, "Hedge strike")
    : mode === "atm_pct"
    ? el("span", { class: "bt-pair", title: "Of the leg's own strike, to the nearest strike: a CE sold at 22700 with +2.5% hedges at 23250 (22700 + 567.5); a PE sold at 22600 with -2.5% at 22050 (22600 - 565). + is above the leg's strike, - below: + for a CE and - for a PE are out of the money." }, [
        btSelect(Number(h.strike_value) || 0, pcts.map((p) => [p, p ? `ATM${p > 0 ? "+" : ""}${p}%` : "ATM"]), (v) => { h.strike_value = Number(v); }, "Hedge ATM %"),
        el("span", { class: "bt-unit", text: "of the leg's strike" }),
      ])
    : el("span", { class: "bt-pair" }, [
        ["premium", "straddle_premium"].includes(mode)
          ? btSelect(h.strike_match || "near", [["near", "≈"], ["gte", "≥"], ["lte", "≤"]], (v) => { h.strike_match = v; }, "Match") : null,
        number("strike_value", { title: { atm_pct: "% from the index: +5 = the strike nearest index + 5%", premium: "The premium to match (₹)",
          straddle_width: "× the ATM straddle", straddle_premium: "% of the ATM straddle's premium" }[mode] }),
        el("span", { class: "bt-unit", text: { atm_pct: "%", premium: "₹", straddle_width: "× straddle", straddle_premium: "% of SP" }[mode] }),
      ]);
  return el("div", { class: "bt-legline bt-hedge" }, [
    el("span", { class: "bt-hedge-tag", text: `↳ ${name} Hedge` }),
    field("Lots", number("lots", { min: "1", step: "1" })),
    el("button", { class: `bs ${h.side === "SELL" ? "sell" : "buy"}`, type: "button", text: h.side || "BUY",
      onclick: () => { h.side = h.side === "SELL" ? "BUY" : "SELL"; redraw(); } }),
    field("Strike by", btSelect(mode, BT_STRIKE_MODES, (v) => {
      h.strike_mode = v;
      if (v === "atm_pct") h.strike_value = leg.option_type === "PE" ? -2.5 : 2.5;   // out of the money, each side
      else if (v !== "offset") h.strike_value = v === "premium" ? 5 : BT_STRIKE_DEFAULTS[v];
      redraw();
    }, "Hedge strike by"), strike),
    el("span", { class: "chip on", text: leg.option_type, title: "The leg's type and expiry" }),
    el("span", { class: "hint small", text: "enters and exits with the leg" }),
  ]);
}

/* A leg's trailing stop-loss: StockMock's two kinds for options, a stock's for ETFs, stocks and futures. */
const BT_TRAIL_HINTS = {
  peak: "A stock's trailing stop: the stop-loss follows X (% or ₹) below the highest price since buying - above the lowest, for a sell - and never moves back. 'Start after' waits until the price is that far in profit (blank: at once). It works on its own; with a stop-loss as well, the tighter of the two holds. E.g. buy @100, trail 5%: high 110 -> stop 104.5; falls to 104.5 -> out.",
  xy: "Every time the price moves X in the profit direction (from the entry), the stop-loss moves Y the same way - % of the entry price, or points. It never moves back.",
  close: "Every minute that closes better than the entry / the last revised close (lower for a sell, higher for a buy), the stop-loss is set again at the same SL % / points from that close. It never moves back. E.g. sell @100 with SL 25% -> SL 125; close 90 -> SL 112.5; close 98 -> stays 112.5.",
};

function trailField(leg, redraw, ownPrice = false) {
  const trail = leg.trail || null;
  const kind = trail ? trail.kind : "off";
  const unit = (key) => btSelect(trail[key] || "pct", [["pct", "%"], ["points", ownPrice ? "₹" : "pts"]], (v) => { trail[key] = v; }, "Unit");
  const num = (key, placeholder) => el("input", { class: "text-input bt-num", type: "number", min: "0", step: "any",
    value: trail[key] || (placeholder ? "" : trail[key] ?? ""), placeholder: placeholder || null,
    onchange: (event) => { trail[key] = Number(event.target.value) || 0; } });
  // ETFs, stocks and futures trail their own price the way a stock's trailing stop does;
  // options keep StockMock's two kinds (an older strategy's choice is still offered).
  const kinds = ownPrice ? [["off", "Off"], ["peak", "Below the best price"]] : [["off", "Off"], ["xy", "Move by X & Y"], ["close", "Revise SL on close"]];
  if (kind !== "off" && !kinds.some(([value]) => value === kind)) {
    kinds.push([kind, { peak: "Below the best price", xy: "Move by X & Y", close: "Revise SL on close" }[kind]]);
  }
  const parts = [btSelect(kind, kinds, (v) => {
    leg.trail = v === "off" ? null : v === "close" ? { kind: "close" }
      : v === "peak" ? { kind: "peak", x: 5, x_kind: "pct", y: 0, y_kind: "pct" }
      : { kind: "xy", x: 10, x_kind: "pct", y: 5, y_kind: "pct" };
    redraw();
  }, "Trailing stop-loss")];
  if (kind === "xy") parts.push(el("span", { class: "bt-unit", text: "every" }), num("x"), unit("x_kind"), el("span", { class: "bt-unit", text: "move SL" }), num("y"), unit("y_kind"));
  if (kind === "peak") parts.push(num("x"), unit("x_kind"), el("span", { class: "bt-unit", text: leg.side === "SELL" ? "above the low, start after" : "below the high, start after" }),
    num("y", "at once"), unit("y_kind"), el("span", { class: "bt-unit", text: "profit" }));
  if (kind !== "off" && kind !== "peak" && !leg.sl) parts.push(el("span", { class: "warn-line small", text: "set a stop-loss for this" }));
  return el("label", { class: "bt-legfield", title: BT_TRAIL_HINTS[kind] || "A trailing stop-loss moves the stop-loss as the trade goes your way" },
    [el("span", { text: "Trail SL" }), el("span", { class: "bt-pair" }, parts)]);
}

/* --- Protect The Profits (StockMock's): lock a minimum profit, trail it, or both - on the whole P&L --- */

const BT_PROTECT_HINT = "Protects the strategy's profit (all legs together, in ₹). Lock Minimum Profit: once the profit reaches an amount, everything exits if it falls back to the profit locked. Trail Profits: for every rise in profit by an amount, the profit kept rises by another. Lock & Trail: both. The profit kept follows the best P&L at a minute's close and is checked from the next minute.";
const BT_PROTECT_KINDS = [["lock", "Lock Minimum Profit"], ["trail", "Trail Profits"], ["lock_trail", "Lock & Trail Profits"]];

/* The limits StockMock shows: the profit to reach at least ₹500, the increase ₹500 (₹100 after a lock),
 * the profit locked and the trail at most half of what they follow. */
function btProtectLimits(p) {
  return { reach: 500, every: p.kind === "lock_trail" ? 100 : 500,
    lock: Math.floor((Number(p.reach) || 0) / 2), trail: Math.floor((Number(p.every) || 0) / 2) };
}

function btTidyProtect(p) {
  const whole = (v, d) => (Number.isFinite(Number(v)) && v !== "" && v !== null ? Math.round(Number(v)) : d);
  let limits = btProtectLimits(p);
  p.reach = Math.max(limits.reach, whole(p.reach, 1000));
  p.every = Math.max(limits.every, whole(p.every, 1000));
  limits = btProtectLimits(p);
  p.lock = Math.min(limits.lock, Math.max(0, whole(p.lock, 0)));
  p.trail = Math.min(limits.trail, Math.max(1, whole(p.trail, 500)));
  return p;
}

/* The profit kept after a best P&L, as the engine works it out (backend/backtest/engine.py Protect.kept). */
function btProtectKept(p, peak) {
  if (p.kind === "lock") return peak >= p.reach ? p.lock : null;
  if (p.kind === "trail") { const steps = Math.floor(peak / p.every); return steps >= 1 ? steps * p.trail : null; }
  return peak >= p.reach ? p.lock + Math.floor((peak - p.reach) / p.every) * p.trail : null;
}

function btProtectBlock(s, draw) {
  if (!s.protect) {
    return el("div", { class: "row-actions" }, [
      el("button", { class: "bt-plus", type: "button", title: BT_PROTECT_HINT,
        onclick: () => { s.protect = btTidyProtect({ kind: "lock", reach: 1000, lock: 0, every: 1000, trail: 500 }); draw(); } },
        ["+ Protect The Profits ", el("span", { class: "bt-info", text: "ⓘ" })]),
    ]);
  }
  // Kept as saved (an imported strategy's amounts too); StockMock's limits apply to what is typed here.
  const p = s.protect;
  const limits = btProtectLimits(p);
  const rupees = (key, label, note) => el("div", { class: "bt-protect-row" }, [
    el("span", { class: "bt-protect-label", text: label }),
    el("span", { class: "bt-rupee" }, [el("span", { text: "₹" }),
      el("input", { class: "text-input bt-num", type: "number", step: "1", value: p[key], "aria-label": label,
        onchange: (event) => { p[key] = event.target.value; btTidyProtect(p); draw(); } })]),
    el("span", { class: "hint", text: note }),
  ]);
  const lockRows = [rupees("reach", "If Profit Reaches", `(Min ₹${limits.reach})`),
    rupees("lock", "Lock Minimum Profit at", `(Max ₹${limits.lock})`)];
  const trailRows = [rupees("every", p.kind === "lock_trail" ? "Then For every Increase in Profit by" : "For every Increase in Profit by", `(Min ₹${limits.every})`),
    rupees("trail", "Trail Minimum Profit By", `(Max ₹${limits.trail})`)];
  // An example with these numbers: the best P&L so far, and where everything would exit.
  const peak = p.kind === "lock" ? p.reach : p.kind === "trail" ? 3 * p.every : p.reach + 2 * p.every;
  const kept = btProtectKept(p, peak);
  const inr = (v) => `₹${Number(v).toLocaleString("en-IN")}`;
  return el("div", { class: "bt-protect" }, [
    el("div", { class: "bt-protect-head" }, [
      el("strong", { text: "Protect The Profits:" }), el("span", { class: "bt-info", title: BT_PROTECT_HINT, text: "ⓘ" }),
      el("button", { class: "bt-x", type: "button", title: "Remove Protect The Profits", "aria-label": "Remove Protect The Profits",
        text: "×", onclick: () => { s.protect = null; draw(); } }),
    ]),
    el("div", { class: "bt-protect-kinds", role: "radiogroup", "aria-label": "Protect The Profits" },
      BT_PROTECT_KINDS.map(([kind, text]) => el("label", { class: "bt-check" }, [
        el("input", { type: "radio", name: "bt-protect-kind", value: kind, checked: p.kind === kind ? "checked" : null,
          onchange: () => { p.kind = kind; btTidyProtect(p); draw(); } }), text]))),
    ...(p.kind === "lock" ? lockRows : p.kind === "trail" ? trailRows : [...lockRows, ...trailRows]),
    el("p", { class: "hint", text: kept === null ? ""
      : `e.g. once the profit has reached ${inr(peak)}, everything exits if it falls back to ${inr(kept)}.` }),
  ]);
}

/* --- Create Variations (StockMock's, with RBO and W&T too): every combination of the ranges ticked,
 * each a new strategy in the basket - the strategy being edited stays as it is. --- */

const BT_VARY_MOST = 10000;          // combinations worked out at most (a basket holds 1,000; more go into new ones)

/* Where N variations go: what this basket has room for, the rest into new baskets of up to ``most`` each. */
function btVarySplit(count, room, most, basketsLeft) {
  const here = Math.max(0, Math.min(count, room));
  const sizes = [];
  for (let left = count - here; left > 0; left -= most) sizes.push(Math.min(most, left));
  return { here, sizes, fits: sizes.length <= basketsLeft };
}
const BT_VARY_BOXES = [
  ["sl", "Stop Loss", "number"], ["tp", "Take Profit", "number"], ["entry", "Entry Time", "time"], ["exit", "Exit Time", "time"],
  ["wait", "Wait & Trade (W&T)", "number"], ["rbo", "RBO range end", "time"],
];

function btVaryDefaults(s) {
  const info = BT_KIND_INFO[btKindOf(s)];
  const saved = (() => { try { return JSON.parse(localStorage.getItem(`bt-vary-${btKindOf(s)}`) || "null"); } catch { return null; } })();
  const fresh = {
    sl: { on: false, from: "", to: "", gap: 5, kind: "pct" }, tp: { on: false, from: "", to: "", gap: 5, kind: "pct" },
    entry: { on: false, from: info.entry, to: "", gap: 5 }, exit: { on: false, from: "", to: info.exit, gap: 5 },
    wait: { on: false, from: "", to: "", gap: 5, kind: "pct" },
    rbo: { on: false, from: btKindOf(s) === "options" ? "09:20" : "09:15", to: "", gap: 5 },
  };
  const out = { on: false, base: s.name };
  // The last ranges made on this sub-tab (ticks too); the switch itself starts off.
  for (const [key] of BT_VARY_BOXES) out[key] = { ...fresh[key], ...((saved && saved[key]) || {}) };
  return out;
}

function btVaryRemember(s, vary) {
  try { localStorage.setItem(`bt-vary-${btKindOf(s)}`, JSON.stringify(vary)); } catch { /* a convenience only */ }
}

const btMinutes = (t) => { const m = /^(\d{1,2}):(\d{2})$/.exec(String(t || "")); return m ? Number(m[1]) * 60 + Number(m[2]) : null; };
const btClock = (m) => `${String(Math.floor(m / 60)).padStart(2, "0")}:${String(m % 60).padStart(2, "0")}`;

/* One ticked box's values, or {error}. */
function btVaryValues(box, type) {
  const gap = Number(box.gap);
  if (type === "time") {
    const a = btMinutes(box.from), b = btMinutes(box.to);
    if (a === null || b === null || !(gap > 0)) return { error: "set From, To and the gap (minutes)" };
    if (b < a) return { error: "To is before From" };
    const out = [];
    for (let m = a; m <= b && out.length <= 500; m += gap) out.push(btClock(Math.round(m)));
    return { values: out };
  }
  if (box.from === "" || box.to === "" || !(gap > 0) || !Number.isFinite(Number(box.from)) || !Number.isFinite(Number(box.to))) {
    return { error: "set From, To and the gap" };
  }
  const a = Number(box.from), b = Number(box.to);
  if (b < a) return { error: "To is below From" };
  if (a < 0) return { error: "From is 0 or more" };
  const out = [];
  for (let n = 0; a + n * gap <= b + 1e-9 && out.length <= 500; n += 1) out.push(Math.round((a + n * gap) * 10000) / 10000);
  return { values: out };
}

/* Every combination of the ticked ranges as new strategies: {strategies, count, errors, skipped, capped}. */
function btVariations(s, vary, { build = true } = {}) {
  const ticked = BT_VARY_BOXES.filter(([key]) => vary[key].on && !(key === "entry" && vary.rbo.on));
  const errors = [];
  const axes = [];
  for (const [key, label, type] of ticked) {
    const got = btVaryValues(vary[key], type);
    if (got.error) errors.push(`${label}: ${got.error}`);
    else if (!got.values.length) errors.push(`${label}: no values`);
    else axes.push([key, got.values]);
  }
  if (errors.length || !axes.length) return { strategies: [], count: 0, errors, skipped: 0, capped: false };
  const unit = (kind, own) => (kind === "pct" ? "%" : own ? " ₹" : " pts");
  const own = btOwnPrice(s);
  const intraday = (s.trade_type || "intraday") === "intraday";
  const out = [];
  let skipped = 0;
  let capped = false;
  const idBase = btNewStrategy().id;
  const walk = (i, chosen) => {
    if (capped) return;
    if (i === axes.length) {
      const pick = Object.fromEntries(chosen);
      const entry = pick.entry ?? s.entry;
      const exit = pick.exit ?? s.exit;
      const breakout = pick.rbo !== undefined || s.breakout;
      const start = (s.breakout && s.breakout.start) || (btKindOf(s) === "options" ? "09:15" : "09:00");
      // What cannot run is left out: an intraday exit not after the entry (or the range's end), a range ending at its start.
      if (intraday && !breakout && btMinutes(exit) <= btMinutes(entry)) { skipped += 1; return; }
      if (pick.rbo !== undefined && (btMinutes(pick.rbo) <= btMinutes(start) || (intraday && btMinutes(exit) <= btMinutes(pick.rbo)))) { skipped += 1; return; }
      if (out.length >= BT_VARY_MOST) { capped = true; return; }
      if (!build) { out.push(null); return; }
      const v = JSON.parse(JSON.stringify(s));
      v.id = `${idBase}v${out.length.toString(36)}`;
      const parts = [];
      for (const leg of v.legs) {
        if (pick.sl !== undefined) { leg.sl = pick.sl; leg.sl_kind = vary.sl.kind; }
        if (pick.tp !== undefined) { leg.target = pick.tp; leg.target_kind = vary.tp.kind; }
        if (pick.wait !== undefined) { leg.wait = pick.wait; leg.wait_kind = vary.wait.kind; leg.wait_dir = leg.wait_dir || (leg.side === "SELL" ? "down" : "up"); }
        if (pick.rbo !== undefined) leg.on = leg.on || (leg.side === "BUY" ? "high" : "low");
      }
      if (pick.sl !== undefined) parts.push(`SL ${pick.sl}${unit(vary.sl.kind, own)}`);
      if (pick.tp !== undefined) parts.push(`TP ${pick.tp}${unit(vary.tp.kind, own)}`);
      if (pick.entry !== undefined) { v.entry = pick.entry; parts.push(`In ${pick.entry}`); }
      if (pick.exit !== undefined) { v.exit = pick.exit; parts.push(`Out ${pick.exit}`); }
      if (pick.rbo !== undefined) {
        v.breakout = { start, end: pick.rbo, on: (s.breakout && s.breakout.on) || "premium" };
        parts.push(`RBO ${start}-${pick.rbo}`);
      }
      if (pick.wait !== undefined) parts.push(`W&T ${pick.wait}${unit(vary.wait.kind, own)}`);
      const suffix = ` · ${parts.join(" · ")}`;
      const base = String(vary.base || s.name || "Strategy").trim() || "Strategy";
      v.name = `${base.slice(0, Math.max(8, 80 - suffix.length))}${suffix}`.slice(0, 80);
      out.push(v);
      return;
    }
    const [key, values] = axes[i];
    for (const value of values) walk(i + 1, [...chosen, [key, value]]);
  };
  walk(0, []);
  return { strategies: out, count: out.length, errors, skipped, capped };
}

/* The editor's "Configure Variations (All Combinations)" panel. */
function btVaryPanel(s, vary, room, most, basketsLeft, redraw) {
  const counted = btVariations(s, vary, { build: false });
  const split = btVarySplit(counted.count, room, most, basketsLeft);
  const n = (v) => v.toLocaleString("en-IN");
  const box = ([key, label, type]) => {
    const b = vary[key];
    const blocked = key === "entry" && vary.rbo.on;
    const input = (field, attrs = {}) => el("input", { class: `text-input${type === "time" ? "" : " bt-num"}`, type, value: b[field] ?? "",
      placeholder: field === "from" ? "From" : "To", "aria-label": `${label} ${field}`, step: type === "time" ? "60" : "any", ...attrs,
      onchange: (event) => { b[field] = event.target.value; redraw(); } });
    return el("div", { class: `bt-vary-box${b.on && !blocked ? " on" : ""}` }, [
      el("label", { class: "bt-check", title: blocked ? "With a range breakout the entry is the breakout - not a time" : "" }, [
        el("input", { type: "checkbox", checked: b.on && !blocked ? "checked" : null, disabled: blocked ? "disabled" : null,
          onchange: (event) => { b.on = event.target.checked; redraw(); } }),
        el("strong", { text: label })]),
      b.on && !blocked ? el("div", { class: "bt-vary-range" }, [
        input("from"), el("span", { text: "to" }), input("to"), el("span", { class: "hint", text: "| Gap:" }),
        el("input", { class: "text-input bt-num bt-vary-gap", type: "number", min: "0", step: "any", value: b.gap, "aria-label": `${label} gap`,
          onchange: (event) => { b.gap = event.target.value; redraw(); } }),
        type === "time" ? el("span", { class: "hint", text: "mins" })
          : btSelect(b.kind || "pct", [["pct", "%"], ["points", btOwnPrice(s) ? "₹" : "pts"]], (v) => { b.kind = v; redraw(); }, `${label} unit`),
      ]) : null,
      b.on && key === "rbo" ? el("p", { class: "hint small", text: `The range starts at ${(s.breakout && s.breakout.start) || (btKindOf(s) === "options" ? "09:15" : "09:00")}${s.breakout ? "" : " (turned on, on each leg's premium)"}; each variation's range ends at one of these times.` }) : null,
      b.on && key === "wait" ? el("p", { class: "hint small", text: "Every leg: a SELL waits for its premium to fall, a BUY to rise (or the leg's own direction)." }) : null,
    ]);
  };
  const over = !split.fits;
  return el("div", { class: "bt-vary" }, [
    el("h4", { text: "Configure Variations (All Combinations)" }),
    el("div", { class: "bt-vary-grid" }, BT_VARY_BOXES.map(box)),
    el("label", { class: "bt-field bt-grow" }, ["Base strategy name (variations will be suffixed)",
      el("input", { class: "text-input", maxlength: "60", value: vary.base ?? "", onchange: (event) => { vary.base = event.target.value; redraw(); } })]),
    counted.errors.length ? el("p", { class: "warn-line", text: counted.errors.join(" · ") })
      : el("p", { class: `bt-vary-count${over || !counted.count ? " warn" : ""}`, text: counted.capped
        ? `More than ${BT_VARY_MOST.toLocaleString("en-IN")} combinations - narrow the ranges or widen the gaps`
        : !counted.count ? (BT_VARY_BOXES.some(([key]) => vary[key].on) ? "No variation can run with these ranges" : "Tick at least one box above")
        : `${n(counted.count)} strategy variation${counted.count === 1 ? "" : "s"} will be created`
          + (counted.skipped ? ` (${counted.skipped} left out: the exit not after the entry, or the range end)` : "")
          + (split.sizes.length ? ` - ${split.here ? `${n(split.here)} in this basket, ` : ""}${n(counted.count - split.here)} in `
            + `${split.sizes.length} new basket${split.sizes.length === 1 ? "" : "s"} (up to ${n(most)} each)` : "")
          + (over ? ` - but only ${basketsLeft} more basket${basketsLeft === 1 ? "" : "s"} can be made on this sub-tab: narrow the ranges` : "") }),
  ]);
}

/* --- options legs, StockMock's way: one row each; Smart Journey's tree of paths beside the journey's legs --- */

const BT_SMART_HINT = "Adds more control to Journey: wait before the next leg (Next Min or till premium moves X%), Repeat a leg up to 3 times, and a separate path when a trailing SL exits in profit (SL on Profit). Off = Journey works as before.";
const BT_REPEAT_HINT = "Repeat ×N: enter that leg again and follow its paths (set above) again - up to N times a day. No repeat: enter it once, then the paths set below it.";
const BT_SMART_LEGS = 9;
/* A leg's own expiry, by index: what the history stores (SENSEX's monthly is not; crude is monthly only).
 * Next Weekly needs every day's next weekly prices: run.py --next-week-history once, then the daily top-up. */
const BT_LEG_EXPIRIES = {
  NIFTY: [["WEEK", "Weekly"], ["NEXT_WEEK", "Next Weekly"], ["MONTH", "Monthly"]],
  SENSEX: [["WEEK", "Weekly"], ["NEXT_WEEK", "Next Weekly"]],
};
const BT_SMART_SHOWN_DEPTH = 6;
const BT_STRIKE_LABELS = [["offset", "ATM Point"], ["atm_pct", "ATM %"], ["premium", "Closest Premium"],
  ["straddle_width", "Straddle Width"], ["straddle_premium", "% of Straddle"]];

function btHas(value) {
  return value !== "" && value !== null && value !== undefined && Number(value) > 0;
}

function btTrailOn(leg) {
  return Boolean(leg.trail && leg.trail.kind && leg.trail.kind !== "off");
}

/* A leg's journey on a Smart Journey: its own legs and its paths (Stop until set). */
function btSmartPaths(leg) {
  if (!Array.isArray(leg.journey_legs)) leg.journey_legs = [];
  if (!leg.paths) leg.paths = { sl: { to: "stop" }, tp: { to: "stop" } };
  return leg.paths;
}

/* Each branch of a tree of paths, with the leg whose exit it follows: fn(branch, paths, key, exiting). */
function btEachBranch(leg, byName, fn) {
  const walk = (exiting, paths, depth) => {
    if (!paths || depth > 12) return;
    for (const key of ["sl", "sl_profit", "tp"]) {
      const b = paths[key];
      if (!b) continue;
      fn(b, paths, key, exiting);
      // Every path set below, whether or not its leg is known by that name (yet).
      if (b.paths && !b.repeat) walk(byName[b.to] || null, b.paths, depth + 1);
    }
  };
  walk(leg, leg.paths, 0);
}

/* Journey legs are named after their leg (L1-1, L1-2...): after a leg is added, copied, moved or
 * removed, its journey's names - and every path's reference to them - follow its place. */
function btJourneyNames(s) {
  s.legs.forEach((leg, i) => {
    if (!leg.paths && !(leg.journey_legs || []).length) return;
    const name = `L${i + 1}`;
    const map = {};
    if (leg.jname && leg.jname !== name) map[leg.jname] = name;
    (leg.journey_legs || []).forEach((j, k) => {
      const fresh = `${name}-${k + 1}`;
      if (j.name !== fresh) map[j.name] = fresh;
      j.name = fresh;
    });
    leg.jname = name;
    if (Object.keys(map).length) btEachBranch(leg, {}, (b) => { if (map[b.to]) b.to = map[b.to]; });
  });
}

/* Before saving: no path from an exit the leg does not have, no SL Profit without a trailing
 * stop-loss, no repeat to a leg not met earlier on its path. */
function btTidyJourneys(s) {
  btJourneyNames(s);
  if (!s.smart_journey) return;
  s.legs.forEach((leg, i) => {
    if (!leg.paths) return;
    const name = `L${i + 1}`;
    const byName = { [name]: leg, ...Object.fromEntries((leg.journey_legs || []).map((j) => [j.name, j])) };
    const walk = (exiting, paths, ancestors, depth) => {
      if (!paths) return;
      if (!btHas(exiting.sl)) { paths.sl = { to: "stop" }; delete paths.sl_profit; }
      if (!btTrailOn(exiting)) delete paths.sl_profit;
      if (!btHas(exiting.target)) paths.tp = { to: "stop" };
      for (const key of ["sl", "sl_profit", "tp"]) {
        const b = paths[key];
        if (!b) continue;
        if (!byName[b.to]) { paths[key] = { to: "stop" }; continue; }
        if (b.repeat && !ancestors.includes(b.to)) b.repeat = 0;
        if (b.repeat) delete b.paths;
        else if (depth < 12) { b.paths = b.paths || {}; walk(byName[b.to], b.paths, [...ancestors, b.to], depth + 1); }
      }
    };
    walk(leg, leg.paths, [name], 0);
  });
}

/* One option leg's fields, in StockMock's order: lots, side, strike, type, target, stop-loss,
 * trailing stop-loss (and, for the strategy's own legs, Wait & Trade and the breakout's edge). */
function btLegFields(s, leg, redraw, { journey = false, top = false } = {}) {
  const field = (label, ...kids) => el("div", { class: "bt-smfield" }, [el("div", { class: "bt-smlabel" }, label),
    el("div", { class: "bt-smbody" }, kids)]);
  // A value set or cleared changes what the journey can follow: the page is drawn again then.
  const num = (key, attrs = {}) => el("input", { class: "text-input bt-num", type: "number", min: "0", step: "any",
    value: leg[key] ?? "", ...attrs, onchange: (event) => {
      const had = btHas(leg[key]);
      leg[key] = event.target.value;
      if (had !== btHas(leg[key])) redraw();
    } });
  const clear = (title, fn) => el("button", { class: "bt-x", type: "button", text: "×", title, onclick: () => { fn(); redraw(); } });
  const mode = leg.strike_mode || "offset";
  const side = BT_KIND_INFO[btKindOf(s)].side;
  const strike = mode === "offset"
    ? btSelect(leg.offset ?? 0, BT_OFFSETS.filter((o) => Math.abs(o) <= side).map((o) => [o, offsetLabel(o)]),
        (v) => { leg.offset = Number(v); }, "Strike")
    : el("span", { class: "bt-pair" }, [
        ["premium", "straddle_premium"].includes(mode)
          ? btSelect(leg.strike_match || "near", [["near", "≈"], ["gte", "≥"], ["lte", "≤"]], (v) => { leg.strike_match = v; }, "Match")
          : null,
        el("input", { class: "text-input bt-num", type: "number", step: "any", value: leg.strike_value ?? "",
          onchange: (event) => { leg.strike_value = event.target.value; } }),
        el("span", { class: "hint", text: { atm_pct: "%", premium: "₹", straddle_width: "×", straddle_premium: "% SP" }[mode] }),
      ]);
  const out = [
    field("Lots:", num("lots", { min: "1", step: "1" })),
    field("", el("button", { class: `bs ${leg.side === "BUY" ? "buy" : "sell"}`, type: "button", text: leg.side,
      onclick: () => { leg.side = leg.side === "BUY" ? "SELL" : "BUY"; btFollowSide(leg); redraw(); } })),
    field(btSelect(mode, BT_STRIKE_LABELS, (v) => {
      leg.strike_mode = v;
      if (v !== "offset" && (leg.strike_value === undefined || leg.strike_value === null || leg.strike_value === "")) {
        leg.strike_value = BT_STRIKE_DEFAULTS[v];
      }
      redraw();
    }, "Strike by", "select bt-labelselect"), strike),
    field("", el("button", { class: "chip on bt-type", type: "button", text: leg.option_type === "PE" ? "PUT" : "CALL",
      onclick: () => { leg.option_type = leg.option_type === "CE" ? "PE" : "CE"; redraw(); } })),
  ];
  if (journey && !btHas(leg.target)) {
    out.push(el("button", { class: "bt-plus", type: "button", text: "+ Target Profit",
      onclick: () => { leg.target = 50; leg.target_kind = leg.target_kind || "pct"; redraw(); } }));
  } else {
    out.push(field(btSelect(leg.target_kind || "pct", [["pct", "TP %"], ["points", "TP pts"]], (v) => { leg.target_kind = v; }, "Target in",
      "select bt-labelselect"), num("target"), clear("No target", () => { leg.target = ""; })));
  }
  out.push(field(btSelect(leg.sl_kind || "pct", [["pct", "SL %"], ["points", "SL pts"]], (v) => { leg.sl_kind = v; }, "Stop-loss in",
    "select bt-labelselect"), num("sl"), clear("No stop-loss (and no trailing)", () => { leg.sl = ""; leg.trail = null; })));
  const trail = leg.trail || null;
  const kind = btTrailOn(leg) ? trail.kind : "off";
  if (journey && kind === "off") {
    out.push(el("button", { class: "bt-plus", type: "button", text: "+ Trail Stop Loss", title: BT_TRAIL_HINTS.close,
      onclick: () => { leg.trail = { kind: "close" }; if (!btHas(leg.sl)) leg.sl = 50; redraw(); } }));
  } else {
    const tnum = (key) => el("input", { class: "text-input bt-num", type: "number", min: "0", step: "any", value: trail[key] ?? "",
      onchange: (event) => { trail[key] = Number(event.target.value) || 0; } });
    const tunit = (key) => btSelect(trail[key] || "pct", [["pct", "%"], ["points", "pts"]], (v) => { trail[key] = v; }, "Unit");
    out.push(el("div", { class: "bt-smfield", title: BT_TRAIL_HINTS[kind] || "A trailing stop-loss moves the stop-loss as the trade goes your way" }, [
      el("div", { class: "bt-smlabel" }, btSelect(kind, [["off", "TSL Off"], ["close", "TSL Close"], ["xy", "TSL X & Y"]], (v) => {
        leg.trail = v === "off" ? null : v === "close" ? { kind: "close" } : { kind: "xy", x: 10, x_kind: "pct", y: 5, y_kind: "pct" };
        if (v !== "off" && !btHas(leg.sl)) leg.sl = 50;
        redraw();
      }, "Trailing stop-loss", "select bt-labelselect")),
      el("div", { class: "bt-smbody" }, kind === "close" ? [el("span", { class: "bt-chipval", text: "On Close" }), clear("No trailing stop-loss", () => { leg.trail = null; })]
        : kind === "xy" ? [el("span", { class: "bt-unit", text: "every" }), tnum("x"), tunit("x_kind"), el("span", { class: "bt-unit", text: "move" }),
          tnum("y"), tunit("y_kind"), clear("No trailing stop-loss", () => { leg.trail = null; })]
        : [el("span", { class: "bt-chipval muted", text: "Off" })]),
    ]));
  }
  // The leg's own expiry (StockMock's per-leg Weekly / Next Weekly / Monthly): what the history stores.
  const expiries = BT_LEG_EXPIRIES[s.underlying] || [];
  if (expiries.length > 1) {
    const own = leg.expiry || s.series;
    const carried = (s.trade_type || "intraday") !== "intraday" && own !== s.series;
    out.push(field("Expiry", btSelect(own, expiries, (v) => { leg.expiry = v === s.series ? "" : v; redraw(); }, "Expiry",
      `select${own !== s.series ? " bt-own-expiry" : ""}`),
      carried ? el("span", { class: "warn-line small", text: "intraday only" }) : null));
  }
  if (top && s.breakout) {
    out.push(field("Enters when", btSelect(leg.on === "low" ? "low" : "high", s.breakout.on === "underlying"
      ? [["high", "Index breaks range high"], ["low", "Index breaks range low"]]
      : [["high", "Premium breaks range high"], ["low", "Premium breaks range low"]], (v) => { leg.on = v; }, "Enters when")));
  }
  if (!journey) {
    out.push(field(btSelect(leg.wait ? leg.wait_dir : "off", [["off", "W&T Off"], ["up", "W&T Up ↑"], ["down", "W&T Down ↓"]], (v) => {
      if (v === "off") leg.wait = ""; else { leg.wait_dir = v; if (!leg.wait) leg.wait = 10; }
      redraw();
    }, "Wait & Trade", "select bt-labelselect"), ...(leg.wait ? [num("wait"), btSelect(leg.wait_kind || "pct", [["pct", "%"], ["points", "pts"]],
      (v) => { leg.wait_kind = v; }, "Unit")] : [el("span", { class: "bt-chipval muted", text: "Off" })])));
  }
  return out;
}

/* A Smart Journey's tree: each exit of a leg (SL - or SL Loss and SL Profit - and TP) and what
 * follows it, as deep as set; the journey's own legs as cards beside it. */
function btJourneyTree(s, leg, name, redraw) {
  const paths = btSmartPaths(leg);
  const byName = { [name]: leg, ...Object.fromEntries(leg.journey_legs.map((j) => [j.name, j])) };
  const targets = [["stop", "Stop"], [name, name], ...leg.journey_legs.map((j) => [j.name, j.name]),
    ...(leg.journey_legs.length < BT_SMART_LEGS ? [["+new", "+ New leg"]] : [])];
  const newLeg = () => {
    const fresh = { ...btLeg(leg.side, leg.option_type, leg.offset ?? 0), name: `${name}-${leg.journey_legs.length + 1}`,
      lots: leg.lots || 1, strike_mode: leg.strike_mode || "offset", strike_value: leg.strike_value, strike_match: leg.strike_match,
      sl: btHas(leg.sl) ? leg.sl : 50, sl_kind: leg.sl_kind || "pct", target: "", trail: null, wait: "" };
    leg.journey_legs.push(fresh);
    return fresh.name;
  };
  const row = (exiting, p, key, label, tone, ancestors, depth) => {
    const b = p[key] || (p[key] = { to: "stop" });
    const target = byName[b.to] ? b.to : "stop";
    const loops = ancestors.includes(target);
    if (!loops && b.repeat) b.repeat = 0;
    const parts = [el("span", { class: `bt-jlabel ${tone}`, text: label }),
      btSelect(target, targets, (v) => {
        b.to = v === "+new" ? newLeg() : v;
        if (b.to === "stop") { delete b.paths; b.repeat = 0; }
        redraw();
      }, `After ${label}`, "select bt-jselect")];
    if (target !== "stop") {
      if (loops) {
        parts.push(btSelect(b.repeat || 0, [[0, "No repeat"], [1, "Repeat ×1"], [2, "Repeat ×2"], [3, "Repeat ×3"]], (v) => {
          b.repeat = Number(v);
          redraw();
        }, "Repeat"), el("span", { class: "bt-info", title: BT_REPEAT_HINT, text: "ⓘ" }));
      }
      const selling = (byName[target].side || "SELL") === "SELL";
      parts.push(btSelect(b.wait || "next", [["next", "Next Min"], ["prem", selling ? "Prem ↓%" : "Prem ↑%"]], (v) => {
        b.wait = v;
        if (v === "prem" && !btHas(b.wait_pct)) b.wait_pct = 10;
        redraw();
      }, "Wait before entering", "select bt-jselect"));
      if (b.wait === "prem") {
        parts.push(el("input", { class: "text-input bt-num", type: "number", min: "0.1", max: "99", step: "any", value: b.wait_pct ?? 10,
          title: selling ? "Enter once its premium has fallen this % from its price at the exit" : "Enter once its premium has risen this % from its price at the exit",
          onchange: (event) => { b.wait_pct = Number(event.target.value) || 10; } }));
      }
      parts.push(el("button", { class: "bt-x", type: "button", text: "×", title: "Back to Stop",
        onclick: () => { p[key] = { to: "stop" }; redraw(); } }));
    }
    if (key === "sl" && !p.sl_profit && btTrailOn(exiting)) {
      parts.push(el("button", { class: "bt-plus", type: "button", text: "+ SL on Profit?",
        title: "A separate path for a trailing stop-loss that exits in profit", onclick: () => { p.sl_profit = { to: "stop" }; redraw(); } }));
    }
    if (key === "sl_profit") {
      parts.push(el("button", { class: "bt-x", type: "button", text: "⊖", title: "No separate SL on Profit path",
        onclick: () => { delete p.sl_profit; redraw(); } }));
    }
    let kids = null;
    if (target !== "stop" && !b.repeat) {
      kids = depth < BT_SMART_SHOWN_DEPTH ? rows(byName[target], b.paths || (b.paths = {}), [...ancestors, target], depth + 1)
        : [el("p", { class: "hint small", text: "Deeper paths are not shown here." })];
    } else if (target !== "stop") {
      kids = [el("p", { class: "hint small", text: `then ${target}'s paths above again` })];
    }
    return el("div", { class: "bt-jnode" }, [el("div", { class: "bt-jrow" }, parts), kids ? el("div", { class: "bt-jkids" }, kids) : null]);
  };
  const rows = (exiting, p, ancestors, depth) => {
    const out = [];
    if (btHas(exiting.sl)) out.push(row(exiting, p, "sl", p.sl_profit ? "SL Loss" : "SL", "down", ancestors, depth));
    if (btHas(exiting.sl) && p.sl_profit) out.push(row(exiting, p, "sl_profit", "SL Profit", "up", ancestors, depth));
    if (btHas(exiting.target)) out.push(row(exiting, p, "tp", "TP", "up", ancestors, depth));
    if (!out.length) out.push(el("p", { class: "hint small", text: "No stop-loss or target on this leg - nothing follows it." }));
    return out;
  };
  const removeLeg = (j) => {
    leg.journey_legs = leg.journey_legs.filter((x) => x !== j);
    btEachBranch(leg, byName, (b, p, key) => { if (b.to === j.name) p[key] = { to: "stop" }; });
    btJourneyNames(s);
    redraw();
  };
  return el("div", { class: "bt-journey" }, [
    el("div", { class: "bt-jtree" }, rows(leg, paths, [name], 0)),
    el("div", { class: "bt-jlegs" }, leg.journey_legs.length
      ? leg.journey_legs.map((j) => el("div", { class: "bt-jcard" }, [
          el("div", { class: "bt-jcard-head" }, [el("b", { text: j.name }),
            el("button", { class: "bt-icon", type: "button", text: "🗑", title: `Remove ${j.name}`, onclick: () => removeLeg(j) })]),
          el("div", { class: "bt-smrow" }, btLegFields(s, j, redraw, { journey: true })),
          s.hedge ? hedgeRow(j, j.name, redraw) : null,
        ]))
      : [el("p", { class: "hint small", text: "Pick “+ New leg” on a path to add the journey's own legs here." })]),
  ]);
}

/* Every path the journey can take, repeats expanded - as the backtest plays it. */
function btJourneyPreview(s, leg, name) {
  const byName = { [name]: leg, ...Object.fromEntries((leg.journey_legs || []).map((j) => [j.name, j])) };
  const most = Number(s.smart_moves) || 2;
  const lines = [];
  const walk = (exiting, p, stack, used, moves, depth) => {
    p = p || {};
    const keys = [];
    if (btHas(exiting.sl)) keys.push(["sl", p.sl_profit ? "SL Loss" : "SL", "down"]);
    if (btHas(exiting.sl) && p.sl_profit) keys.push(["sl_profit", "SL Profit", "up"]);
    if (btHas(exiting.target)) keys.push(["tp", "TP", "up"]);
    for (const [key, label, tone] of keys) {
      const b = p[key];
      if (lines.length > 200) return;
      if (!b || !byName[b.to]) { lines.push({ depth, label, tone, text: "Stop" }); continue; }
      if (moves >= most) { lines.push({ depth, label, tone, text: `Stop - ${most} move${most === 1 ? "" : "s"} a day reached` }); continue; }
      const wait = b.wait === "prem" ? `after premium moves ${b.wait_pct || 10}%` : "next minute";
      if (b.repeat) {
        const n = used.get(b) || 0;
        if (n >= b.repeat) { lines.push({ depth, label, tone, text: `Stop - repeat ×${b.repeat} used up` }); continue; }
        lines.push({ depth, label, tone, to: b.to, text: `repeat ${n + 1} of ${b.repeat} · ${wait}` });
        const back = [...stack].reverse().find((x) => x.name === b.to);
        if (back) walk(byName[b.to], back.paths, stack, new Map(used).set(b, n + 1), moves + 1, depth + 1);
      } else {
        lines.push({ depth, label, tone, to: b.to, text: wait });
        walk(byName[b.to], b.paths, [...stack, { name: b.to, paths: b.paths || {} }], used, moves + 1, depth + 1);
      }
    }
  };
  walk(leg, leg.paths, [{ name, paths: leg.paths }], new Map(), 0, 1);
  return el("details", { class: "bt-jpreview" }, [
    el("summary", { text: "Preview the journey - every path, repeats expanded" }),
    el("p", { class: "hint small", text: `Each row is what happens when the leg above exits. Repeats are expanded; paths end at Stop, when a repeat is used up, or after ${most} move${most === 1 ? "" : "s"} in a day.` }),
    el("div", { class: "bt-jprev" }, [
      el("div", { class: "bt-jprow" }, [el("span", { class: "bt-tag", text: `${name} entry` })]),
      ...lines.map((l) => el("div", { class: "bt-jprow", style: `padding-left:${l.depth * 22}px` }, [
        el("span", { class: `bt-jlabel ${l.tone}`, text: l.label }), " → ",
        ...(l.to ? ["enter ", el("span", { class: "bt-tag", text: l.to }), ` ${l.text}`] : [l.text])])),
    ]),
  ]);
}

/* What follows a leg's stop-loss / target without Smart Journey: stop, re-entry, re-cost,
 * re-execute or a journey's next leg (a card inside it). */
function btFollowBlock(s, leg, key, label, needs, name, depth, redraw) {
  const rule = leg[key] || { action: "stop" };
  const child = rule.action === "next_leg" && rule.leg
    ? legCard(s, rule.leg, `${name}>${key === "on_sl" ? "SL" : "TP"}`, depth + 1, redraw, () => { leg[key] = { action: "stop" }; redraw(); })
    : null;
  const choices = depth + 1 >= BT_MAX_DEPTH ? BT_FOLLOW.filter(([v]) => v !== "next_leg") : BT_FOLLOW;
  const field = (text, ...children) => el("label", { class: "bt-legfield" }, [el("span", { text }), ...children]);
  return el("div", { class: "bt-follow" }, [
    el("div", { class: "bt-legline" }, [
      field(label, btSelect(rule.action, choices, (v) => {
        leg[key] = v === "next_leg" ? { action: v, leg: btLeg(leg.side === "BUY" ? "SELL" : "BUY", leg.option_type, 0) }
          : v === "stop" ? { action: "stop" } : { action: v, count: rule.count || 1 };
        redraw();
      }, label)),
      ["re_entry", "re_cost", "re_execute"].includes(rule.action)
        ? field("times", el("input", { class: "text-input bt-num", type: "number", min: "1", max: "20", step: "1", value: rule.count || 1,
            onchange: (event) => { rule.count = Math.max(1, Math.min(20, Number(event.target.value) || 1)); leg[key] = rule; } }))
        : null,
      rule.action !== "stop" && !leg[needs] ? el("span", { class: "warn-line small", text: `set a ${needs === "sl" ? "stop-loss" : "target"} for this` }) : null,
      rule.action !== "stop" ? el("span", { class: "hint small", text: BT_FOLLOW_HINTS[rule.action] }) : null,
    ]),
    child,
  ]);
}

/* An option leg (index or crude options): StockMock's row, then what follows its exits - the
 * journey's tree with Smart Journey, else stop / re-entry / re-cost / re-execute / next leg. */
function optionLegCard(s, leg, name, depth, redraw, remove, copy) {
  const smart = Boolean(s.smart_journey) && depth === 0;
  const journeyOn = smart && Boolean(leg.paths);
  return el("div", { class: `bt-smleg${depth ? " bt-child" : ""}` }, [
    el("div", { class: "bt-smhead" }, [el("span", { class: "bt-tag", text: name })]),
    el("div", { class: "bt-smrow" }, [
      ...btLegFields(s, leg, redraw, { top: depth === 0 }),
      el("span", { class: "bt-grow" }),
      smart ? el("button", { class: `bt-jtoggle${journeyOn ? " on" : ""}`, type: "button", text: journeyOn ? "✖ Journey" : "+ Journey",
        title: journeyOn ? "Remove this leg's journey" : "What follows this leg's stop-loss and target",
        onclick: () => { if (journeyOn) { leg.paths = null; leg.journey_legs = []; } else btSmartPaths(leg); redraw(); } }) : null,
      copy ? el("button", { class: "bt-icon", type: "button", text: "⧉", title: "Copy this leg", onclick: copy }) : null,
      el("button", { class: "bt-icon", type: "button", text: "🗑", title: "Remove this leg", onclick: remove }),
    ]),
    s.hedge ? hedgeRow(leg, name, redraw) : null,
    smart ? null : btFollowBlock(s, leg, "on_sl", "After stop-loss", "sl", name, depth, redraw),
    smart ? null : btFollowBlock(s, leg, "on_tp", "After target", "target", name, depth, redraw),
    journeyOn ? btJourneyTree(s, leg, name, redraw) : null,
    journeyOn ? btJourneyPreview(s, leg, name) : null,
  ]);
}

function legCard(s, leg, name, depth, redraw, remove, copy) {
  if (!btOwnPrice(s)) return optionLegCard(s, leg, name, depth, redraw, remove, copy);
  const number = (key, attrs = {}) => el("input", { class: "text-input bt-num", type: "number", min: "0", step: "any",
    value: leg[key] ?? "", ...attrs, onchange: (event) => { leg[key] = event.target.value; } });
  const kind = (key) => btSelect(leg[key], [["pct", "%"], ["points", "pts"]], (v) => { leg[key] = v; }, "Unit");
  const field = (label, ...children) => el("label", { class: "bt-legfield" }, [el("span", { text: label }), ...children]);
  const mode = leg.strike_mode || "offset";
  const equity = btOwnPrice(s);
  const strike = equity ? null : mode === "offset"
    ? btSelect(leg.offset ?? 0, BT_OFFSETS.filter((o) => Math.abs(o) <= BT_KIND_INFO[btKindOf(s)].side).map((o) => [o, offsetLabel(o)]),
        (v) => { leg.offset = Number(v); }, "Strike")
    : el("span", { class: "bt-pair" }, [
        ["premium", "straddle_premium"].includes(mode)
          ? btSelect(leg.strike_match || "near", [["near", "≈"], ["gte", "≥"], ["lte", "≤"]], (v) => { leg.strike_match = v; }, "Match")
          : null,
        number("strike_value", { min: mode === "premium" || mode === "straddle_premium" ? "0" : "-100",
          title: { atm_pct: "% from the index: +1 = the strike nearest index + 1%", premium: "The premium to match (₹)",
            straddle_width: "× the ATM straddle: +0.5 = ATM + half the straddle", straddle_premium: "% of the ATM straddle's premium" }[mode] }),
        el("span", { class: "hint", text: { atm_pct: "%", premium: "₹", straddle_width: "× straddle", straddle_premium: "% of SP" }[mode] }),
      ]);
  const followBlock = (key, label, needs) => {
    const rule = leg[key] || { action: "stop" };
    const child = rule.action === "next_leg" && rule.leg
      ? legCard(s, rule.leg, `${name}>${key === "on_sl" ? "SL" : "TP"}`, depth + 1, redraw, () => { leg[key] = { action: "stop" }; redraw(); })
      : null;
    const choices = depth + 1 >= BT_MAX_DEPTH ? BT_FOLLOW.filter(([v]) => v !== "next_leg") : BT_FOLLOW;
    return el("div", { class: "bt-follow" }, [
      el("div", { class: "bt-legline" }, [
        field(label, btSelect(rule.action, choices, (v) => {
          leg[key] = v === "next_leg" ? { action: v, leg: btLeg(leg.side === "BUY" ? "SELL" : "BUY", leg.option_type, 0) }
            : v === "stop" ? { action: "stop" } : { action: v, count: rule.count || 1 };
          redraw();
        }, label)),
        ["re_entry", "re_cost", "re_execute"].includes(rule.action)
          ? field("times", el("input", { class: "text-input bt-num", type: "number", min: "1", max: "20", step: "1", value: rule.count || 1,
              onchange: (event) => { rule.count = Math.max(1, Math.min(20, Number(event.target.value) || 1)); leg[key] = rule; } }))
          : null,
        rule.action !== "stop" && !leg[needs] ? el("span", { class: "warn-line small", text: `set a ${needs === "sl" ? "stop-loss" : "target"} for this` }) : null,
        rule.action !== "stop" ? el("span", { class: "hint small", text: BT_FOLLOW_HINTS[rule.action] }) : null,
      ]),
      child,
    ]);
  };
  return el("div", { class: `bt-leg${depth ? " bt-child" : ""}` }, [
    el("div", { class: "bt-legline" }, [
      el("span", { class: "bt-tag", text: name }),
      el("button", { class: `bs ${leg.side === "BUY" ? "buy" : "sell"}`, type: "button", text: leg.side,
        onclick: () => { leg.side = leg.side === "BUY" ? "SELL" : "BUY"; btFollowSide(leg); redraw(); } }),
      equity ? null : el("button", { class: "chip on", type: "button", text: leg.option_type,
        onclick: () => { leg.option_type = leg.option_type === "CE" ? "PE" : "CE"; redraw(); } }),
      equity ? null : field("Strike by", btSelect(mode, BT_STRIKE_MODES, (v) => {
        leg.strike_mode = v;
        if (v !== "offset" && (leg.strike_value === undefined || leg.strike_value === "" || leg.strike_value === null)) leg.strike_value = BT_STRIKE_DEFAULTS[v];
        redraw();
      }, "Strike by"), strike),
      btKindOf(s) === "equity" && Number(leg.lots || 1) === 1 ? null
        : field(btKindOf(s) === "equity" ? "× quantity" : "Lots", number("lots", { min: "1", step: "1" })),
      el("button", { class: "btn-small bt-remove", type: "button", text: "✕", title: "Remove this leg", onclick: remove }),
    ]),
    el("div", { class: "bt-legline" }, [
      field("Stop-loss", el("span", { class: "bt-pair" }, [number("sl"), kind("sl_kind")])),
      field("Target", el("span", { class: "bt-pair" }, [number("target"), kind("target_kind")])),
      trailField(leg, redraw, equity),
      s.breakout && depth === 0
        ? field("Enters when", btSelect(leg.on === "low" ? "low" : "high", equity
            ? [["high", "Price breaks range high"], ["low", "Price breaks range low"]]
            : s.breakout.on === "underlying"
            ? [["high", "Index breaks range high"], ["low", "Index breaks range low"]]
            : [["high", "Premium breaks range high"], ["low", "Premium breaks range low"]],
            (v) => { leg.on = v; }, "Enters when"))
        : null,
      field(s.breakout && depth === 0 ? (s.breakout.on === "underlying" && !equity ? "Wait & Trade (premium, after the break)" : "Wait & Trade from the edge")
        : equity ? "Wait & Trade (price)" : "Wait & Trade (premium)", el("span", { class: "bt-pair" }, [
        btSelect(leg.wait ? leg.wait_dir : "off", [["off", "Off"], ["up", "Up ↑"], ["down", "Down ↓"]], (v) => {
          if (v === "off") leg.wait = ""; else { leg.wait_dir = v; if (!leg.wait) leg.wait = 10; }
          redraw();
        }, "Wait & Trade"),
        leg.wait ? number("wait") : null,
        leg.wait ? kind("wait_kind") : null,
      ])),
    ]),
    !equity && s.hedge ? hedgeRow(leg, name, redraw) : null,
    equity ? ladderBlock(leg, "pyramid", "Pyramid", leg.side === "BUY" ? "buy more as the price rises" : "sell more as the price falls", redraw) : null,
    equity ? ladderBlock(leg, "reverse_pyramid", "Reverse pyramid (average)", leg.side === "BUY" ? "buy more as the price falls" : "sell more as the price rises", redraw) : null,
    !equity || (leg.on_sl && leg.on_sl.action !== "stop") ? followBlock("on_sl", "After stop-loss", "sl") : null,
    !equity || (leg.on_tp && leg.on_tp.action !== "stop") ? followBlock("on_tp", "After target", "target") : null,
  ]);
}

/* The symbol (with suggestions from Dhan's list) and quantity of an ETF or stock strategy. */
function symbolFields(bt, s) {
  const listId = `bt-symbols-${bt.kind}`;
  const list = el("datalist", { id: listId });
  const suggest = debounce(async (q) => {
    try {
      const found = await getJson(`/api/backtest/symbols?kind=${bt.kind}&q=${encodeURIComponent(q)}`);
      list.replaceChildren(...found.symbols.map((x) => el("option", { value: x.symbol,
        label: `${x.name}${x.stored_from ? ` · stored ${x.stored_from} – ${x.stored_to}` : ""}` })));
    } catch (error) { /* suggestions only */ }
  }, 250);
  suggest(s.underlying || "");
  return [
    el("label", { class: "bt-field" }, [BT_EQUITY_DEFAULTS[bt.kind][2] === "ETF" ? "ETF (NSE symbol)" : "Stock (NSE symbol)",
      el("input", { class: "text-input", list: listId, value: s.underlying || "", autocomplete: "off", maxlength: "25",
        oninput: (event) => suggest(event.target.value),
        onchange: (event) => { s.underlying = event.target.value.trim().toUpperCase(); } }), list]),
    el("label", { class: "bt-field" }, ["Quantity", el("input", { class: "text-input bt-num", type: "number", min: "1", step: "1",
      value: s.quantity || 1, onchange: (event) => { s.quantity = Math.max(1, Math.round(Number(event.target.value) || 1)); } })]),
  ];
}

function openStrategyEditor(bt, original, renderPage) {
  const s = JSON.parse(JSON.stringify(original));
  const dialog = el("dialog", { class: "dialog bt-editor" });
  const body = el("div", {});
  const input = (key, attrs = {}) => el("input", { class: "text-input", value: s[key] ?? "", ...attrs,
    onchange: (event) => { s[key] = event.target.value; } });
  // The overall stop-loss / target: rupees, or a % of the legs' entry premiums x the lot.
  const mtmField = (key, label) => el("label", { class: "bt-field", title: "% of the legs' entry premiums × the lot size (NIFTY 65, SENSEX 20, crude oil 100): (CE + PE) × MTM % × lot - NIFTY: (200 + 200) × 2% × 65 = ₹520; crude: (200 + 200) × 2% × 100 = ₹800. More lots or a multiplier count too." }, [label,
    el("span", { class: "bt-pair" }, [input(key, { type: "number", min: "0", class: "text-input bt-num" }),
      btSelect(s[`${key}_kind`] || "points", [["points", "₹"], ["pct", "% of premium"]], (v) => { s[`${key}_kind`] = v; }, `${label} in`)])]);
  // Create Variations (Options and Crude): every combination of the ranges ticked, each a new strategy.
  const canVary = btKindOf(s) !== "equity";
  const vary = btVaryDefaults(s);
  const most = bt.maxStrategies || 1000;
  const room = () => most - btBasket(bt).strategies.length;
  const basketsLeft = () => (bt.maxBaskets || 20) - bt.baskets.length;
  const createVariations = async () => {
    if (!btOwnPrice(s)) btTidyJourneys(s);
    const made = btVariations(s, vary);
    if (made.errors.length || !made.count || made.capped) { toast(made.errors.join(" · ") || "No variations to create"); return; }
    const split = btVarySplit(made.count, room(), most, basketsLeft());
    if (!split.fits) { toast(`Only ${basketsLeft()} more baskets can be made on this sub-tab - narrow the ranges.`); return; }
    const basket = btBasket(bt);
    btVaryRemember(s, vary);
    // This basket's room first (after the strategy they come from); the rest in new baskets of up to 1,000.
    const here = made.strategies.slice(0, split.here);
    if (here.length) {
      const list = [...basket.strategies];
      const at = list.findIndex((x) => x.id === s.id);
      list.splice(at < 0 ? list.length : at + 1, 0, ...here);
      if (!(await btSaveBasket(bt, { strategies: list }))) return;
    }
    const base = String(vary.base || s.name || "Variations").trim().slice(0, 40) || "Variations";
    const placed = here.length ? [`${here.length.toLocaleString("en-IN")} in ${basket.name}`] : [];
    let rest = made.strategies.slice(split.here);
    let part = here.length ? 2 : 1;
    let first = null;
    try {
      for (const size of split.sizes) {
        const chunk = rest.slice(0, size);
        rest = rest.slice(size);
        const created = await btFetch("POST", "/api/backtest/baskets", { name: `${base} · variations ${part}`, kind: bt.kind, strategies: chunk });
        bt.baskets.push(created);
        first = first || created;
        placed.push(`${chunk.length.toLocaleString("en-IN")} in "${created.name}"`);
        part += 1;
      }
    } catch (error) {
      toast(`Could not make a new basket: ${error.message}`);
    }
    for (const v of made.strategies) bt.selected.add(v.id);
    // None fitted here: show the first new basket, all its strategies ticked.
    if (!here.length && first) {
      bt.basketId = first.id;
      bt.selected = new Set(first.strategies.map((x) => x.id));
      bt.results = null;
      btRemember(bt);
    }
    toast(`${made.count.toLocaleString("en-IN")} variations: ${placed.join(", ")}.`);
    dialog.close(); dialog.remove();
    renderPage();
  };
  const saveRow = () => el("div", { class: "row-actions bt-saverow" }, [
    canVary ? el("label", { class: "bt-switch", title: "Make many strategies at once: every combination of stop-loss, target, entry and exit times, W&T and the range end" }, [
      el("input", { type: "checkbox", checked: vary.on ? "checked" : null, onchange: (event) => { vary.on = event.target.checked; draw(); } }),
      el("span", { class: "bt-switch-track" }), "Create Variations"]) : null,
    vary.on ? (() => {
      const counted = btVariations(s, vary, { build: false });
      const blocked = counted.errors.length || !counted.count || counted.capped
        || !btVarySplit(counted.count, room(), most, basketsLeft()).fits;
      return el("button", { class: "btn primary bt-vary-go", type: "button", disabled: blocked ? "disabled" : null,
        text: `⧉ Create ${counted.count.toLocaleString("en-IN")} variation${counted.count === 1 ? "" : "s"}`, onclick: createVariations });
    })() : null,
    vary.on ? null : el("button", { class: "btn primary", type: "button", text: "Save strategy", onclick: async () => {
      if (!btOwnPrice(s)) btTidyJourneys(s);
      const basket = btBasket(bt);
      const list = basket.strategies.map((x) => (x.id === s.id ? s : x));
      if (!basket.strategies.some((x) => x.id === s.id)) { list.push(s); bt.selected.add(s.id); }
      await btSaveBasket(bt, { strategies: list });
      dialog.close(); dialog.remove();
      renderPage();
    } }),
    el("button", { class: "btn", type: "button", text: "Cancel", onclick: () => { dialog.close(); dialog.remove(); } }),
  ]);
  // An ETF or stock: bought and sold by rules on daily prices, or by the clock (intraday, BTST, holding).
  const styleChips = () => (btKindOf(s) !== "equity" ? null : el("div", { class: "row-actions" }, [
    el("span", { class: "hint", text: "Strategy" }),
    el("div", { class: "chips" }, [["rules", "Rule-based (signals on daily prices)"], ["timed", "Timed (intraday · BTST · holding)"]].map(([v, text]) =>
      el("button", { class: `chip${(btIsRules(s) ? "rules" : "timed") === v ? " on" : ""}`, type: "button", text,
        onclick: () => { s.style = v; if (v === "rules") btRulesOf(s); draw(); } }))),
  ]));
  // The DOM's replaceChildren writes a null as the text "null": leave the empty parts out.
  const fill = (...nodes) => body.replaceChildren(...nodes.filter((node) => node !== null && node !== undefined));
  const draw = () => {
    if (btIsRules(s)) {
      fill(
        el("h3", { text: "Strategy" }),
        styleChips(),
        el("div", { class: "row-actions" }, [el("label", { class: "bt-field bt-grow" }, ["Name", input("name", { maxlength: "80" })])]),
        ...rulesEditor(bt, s, draw),
        saveRow(),
      );
      return;
    }
    if (!btOwnPrice(s)) btJourneyNames(s);
    fill(
      el("h3", { text: "Strategy" }),
      styleChips(),
      el("div", { class: "row-actions" }, [
        el("label", { class: "bt-field bt-grow" }, ["Name", input("name", { maxlength: "80" })]),
        ...(btKindOf(s) === "equity" ? symbolFields(bt, s) : [
          btSelect(s.underlying, BT_KIND_INFO[btKindOf(s)].underlyings, (v) => { s.underlying = v; }, "Index"),
          bt.kind === "crude"
            ? btSelect(s.series, [["MONTH", "Options · monthly expiry"], ["FUT", "Futures · own price"]], (v) => {
                s.series = v;
                if (s.breakout) s.breakout.on = "premium";
                // A future's own price moves less than a premium: start at the ETFs' 0.05% slippage.
                if (v === "FUT" && (s.slippage_pct === null || s.slippage_pct === undefined || s.slippage_pct === "")) s.slippage_pct = 0.05;
                draw();
              }, "Options or futures")
            : btSelect(s.series, BT_KIND_INFO[btKindOf(s)].series, (v) => { s.series = v; }, "Expiry")]),
      ]),
      holdingBlock(s, draw),
      btByDay(s) ? null : el("div", { class: "row-actions" }, [
        s.breakout ? null : el("label", { class: "bt-field" }, [(s.trade_type || "intraday") === "intraday" ? "Entry" : "Entry (on the entry day)", input("entry", { type: "time", min: BT_KIND_INFO[btKindOf(s)].opens,
          max: BT_KIND_INFO[btKindOf(s)].closes, step: "60" })]),
        el("label", { class: "bt-field" }, [(s.trade_type || "intraday") === "intraday" ? "Exit" : "Exit (on the exit day)", input("exit", { type: "time", min: BT_KIND_INFO[btKindOf(s)].opens,
          max: BT_KIND_INFO[btKindOf(s)].closes, step: "60" })]),
        el("label", { class: "bt-check" }, [
          el("input", { type: "checkbox", checked: s.breakout ? "checked" : null,
            onchange: (event) => { s.breakout = event.target.checked ? { start: "09:15", end: "09:30", on: "premium" } : null; draw(); } }),
          btOwnPrice(s) ? "Range breakout (RBO) on the price" : "Range breakout (RBO)",
        ]),
        btOwnPrice(s) ? null : el("label", { class: "bt-check", title: "StockMock's Move SL to cost (trail to cost): when any leg's stop-loss is hit, every other open leg's stop-loss moves to its own entry price - its cost. A leg already past its cost then exits at the next minute's open." }, [
          el("input", { type: "checkbox", checked: s.move_sl_to_cost ? "checked" : null, onchange: (event) => { s.move_sl_to_cost = event.target.checked; } }),
          "Move SL to cost",
        ]),
        btOwnPrice(s) ? null : el("label", { class: "bt-check", title: "Each leg (journey legs too) gets a protective option - usually bought - of its type and expiry, entering with it and exiting with it; its P&L is the strategy's, and the results show it as the associated hedge cost" }, [
          el("input", { type: "checkbox", checked: s.hedge ? "checked" : null, onchange: (event) => { s.hedge = event.target.checked; draw(); } }),
          "Associated hedge",
        ]),
        btOwnPrice(s) ? null : el("label", { class: "bt-check", title: BT_SMART_HINT }, [
          el("input", { type: "checkbox", checked: s.smart_journey ? "checked" : null, onchange: (event) => {
            s.smart_journey = event.target.checked;
            if (s.smart_journey && !s.smart_moves) s.smart_moves = 2;
            draw();
          } }),
          "Smart Journey ", el("span", { class: "bt-info", text: "ⓘ" }),
        ]),
        s.smart_journey && !btOwnPrice(s) ? el("label", { class: "bt-field", title: "A journey's path stops after this many moves (journey legs or repeats entered) in a day" }, [
          "Moves a day", el("input", { class: "text-input bt-num", type: "number", min: "1", max: "10", step: "1", value: s.smart_moves || 2,
            onchange: (event) => { s.smart_moves = Math.max(1, Math.min(10, Math.round(Number(event.target.value) || 2))); draw(); } })]) : null,
        s.breakout && !btOwnPrice(s) ? btSelect(s.breakout.on || "premium", [["premium", "on each leg's premium"], ["underlying", "on the index"]],
          (v) => { s.breakout.on = v; draw(); }, "Range of") : null,
        s.breakout ? el("label", { class: "bt-field" }, ["Range from", el("input", { class: "text-input", type: "time", value: s.breakout.start,
          onchange: (event) => { s.breakout.start = event.target.value; } })]) : null,
        s.breakout ? el("label", { class: "bt-field" }, ["to", el("input", { class: "text-input", type: "time", value: s.breakout.end,
          onchange: (event) => { s.breakout.end = event.target.value; } })]) : null,
      ]),
      el("p", { class: "hint", text: btOwnPrice(s)
        ? (s.breakout
          ? "The price's high and low from the first tick of the start time to the first tick of the end time; each leg enters at the level when the price goes beyond the range high (or low). With Wait & Trade, the range edge is its reference."
          : btKindOf(s) === "future"
            ? "Crude oil futures (MCX, the near month) traded on their own price, 09:00-23:55; a lot is 100 barrels (Settings). Times are their first second; stop-loss, target and Wait & Trade are % of the price (or ₹ points). Needs the futures' minutes stored by run.py --crude-futures."
            : "Times are their first second: entry at 09:20 is the price at 09:20:00, and Wait & Trade measures from it. Stop-loss, target and Wait & Trade are % of the price (or ₹ points). Lots multiply the quantity.")
        : s.breakout
        ? (s.breakout.on === "underlying"
          ? "The index's high and low from the first tick of the start time to the first tick of the end time. When the index goes beyond the range high (or low), each leg takes the strike nearest the index at the end of that minute and enters at its premium then - or, with Wait & Trade (always on the premium), waits for that premium to move the set % or points from its price at the breakout."
          : "Each leg's strike is fixed at the range start (the ATM is the strike nearest the index then); its premium's high and low are recorded until the end time, and it enters when the premium goes beyond the range high (or low), at that level. With Wait & Trade, the range edge is its reference (range high + 10%).")
        : "Times are their first second, as StockMock: entry at 09:20 is the price at 09:20:00, the ATM is the strike nearest the index then, and Wait & Trade measures from that price. Stop-loss and target are watched from the entry minute on." }),
      el("div", { class: "row-actions" }, [el("span", { class: "hint", text: "Ready-made:" }),
        ...(btOwnPrice(s) ? BT_EQUITY_PRESETS : BT_PRESETS).map(([name, make]) => el("button", { class: "chip", type: "button", text: name,
          onclick: () => { Object.assign(s, make()); if (s.name === "New strategy") s.name = name; draw(); } }))]),
      el("div", { class: "bt-legs" }, s.legs.length
        ? s.legs.map((leg, i) => legCard(s, leg, `L${i + 1}`, 0, draw, () => { s.legs.splice(i, 1); btJourneyNames(s); draw(); },
            btOwnPrice(s) || s.legs.length >= 6 ? null : () => {
              // The copy keeps the name its paths use (L1): renamed with them to its place (L2).
              const twin = JSON.parse(JSON.stringify(leg));
              s.legs.splice(i + 1, 0, twin);
              btJourneyNames(s);
              draw();
            }))
        : [el("p", { class: "hint", text: "No legs." })]),
      // One ETF, stock or future is one position: one leg, and its own stop-loss and target (an
      // overall rupee stop or target, made for several option legs, shows only when already set).
      el("div", { class: "row-actions" }, [
        (btOwnPrice(s) ? !s.legs.length : s.legs.length < 6) ? el("button", { class: "btn-small", type: "button", text: "+ Add leg",
          onclick: () => { s.legs.push(btOwnPrice(s) ? btLeg("BUY", "CE", 0) : btLeg("SELL", "CE", 0)); draw(); } }) : null,
        !btOwnPrice(s) || s.overall_sl ? mtmField("overall_sl", "Overall stop-loss") : null,
        !btOwnPrice(s) || s.overall_target ? mtmField("overall_target", "Overall target") : null,
      ]),
      // Options and crude oil (options or futures): the whole strategy's profit, StockMock's way.
      btKindOf(s) === "equity" ? null : btProtectBlock(s, draw),
      canVary && vary.on ? btVaryPanel(s, vary, room(), most, basketsLeft(), draw) : null,
      saveRow(),
    );
  };
  draw();
  dialog.append(body);
  dialog.addEventListener("close", () => dialog.remove());
  document.body.append(dialog);
  dialog.showModal();
}

/* --- settings (a dialog) ------------------------------------------------------------- */

function scheduleText(lots) {
  if (!lots) return "";
  if (lots.mode === "fixed") return `fixed ${lots.fixed} throughout`;
  return `variable (${lots.schedule.map((r) => (r.until ? `${r.lot} till ${longDate(r.until)}` : `${r.lot} after that`)).join(", ")})`;
}

/* Settings: the charges taken from backtests - each segment's rates, three ticks for which kinds. */
const BT_DEFAULT_CHARGES = { on: true, on_timed: true, on_options: true,
  brokerage_pct: 0, brokerage_max: 0, stt_stock_pct: 0.1, stt_etf_pct: 0.001, stamp_pct: 0.015, exchange_pct: 0.00307,
  sebi_pct: 0.0001, gst_pct: 18, dp: 12.5,
  intraday: { brokerage_pct: 0.03, brokerage_max: 20, stt_sell_pct: 0.025, stamp_pct: 0.003 },
  options: { brokerage_flat: 20, stt_sell_pct: 0.15, stamp_pct: 0.003, exchange_nse_pct: 0.03553, exchange_bse_pct: 0.0325 },
  mcx_futures: { brokerage_pct: 0.03, brokerage_max: 20, ctt_sell_pct: 0.01, stamp_pct: 0.002, exchange_pct: 0.0021 },
  mcx_options: { brokerage_flat: 20, ctt_sell_pct: 0.05, stamp_pct: 0.003, exchange_pct: 0.0418 } };

/* Which kinds take charges, for a sub-tab's notes: pairs of [setting, words], then what they are. */
function btChargesText(settings, noun, ...kinds) {
  const ch = (settings && settings.charges) || {};
  const taken = kinds.filter(([key]) => ch[key] !== false).map(([, words]) => words);
  return taken.length ? `taken from ${taken.join(" and ")} ${noun}` : "off";
}

function chargesBlock(draft, draw) {
  const ch = draft.charges || (draft.charges = JSON.parse(JSON.stringify(BT_DEFAULT_CHARGES)));
  for (const group of ["intraday", "options", "mcx_futures", "mcx_options"]) ch[group] = { ...BT_DEFAULT_CHARGES[group], ...(ch[group] || {}) };
  for (const key of ["on", "on_timed", "on_options"]) if (ch[key] === undefined) ch[key] = true;
  const rate = (holder, key, label, title) => el("label", { class: "bt-legfield", title }, [el("span", { text: label }),
    el("input", { class: "text-input bt-num bt-rate", type: "number", min: "0", step: "any", value: holder[key] ?? 0,
      onchange: (event) => { holder[key] = event.target.value === "" ? 0 : Number(event.target.value); } })]);
  const tick = (key, text, title) => el("label", { class: "bt-check", title }, [
    el("input", { type: "checkbox", checked: ch[key] ? "checked" : null, onchange: (event) => { ch[key] = event.target.checked; draw(); } }), text]);
  const part = (title, ...fields) => [el("div", { class: "bt-charge-head", text: title }), el("div", { class: "bt-legline" }, fields)];
  const capped = (holder, what) => [rate(holder, "brokerage_pct", "Brokerage %", `Of each order's value (${what})`),
    rate(holder, "brokerage_max", "at most ₹", "A cap per order; 0 = no cap")];
  const any = ch.on || ch.on_timed || ch.on_options;
  return el("div", { class: "bt-setting" }, [
    el("div", { class: "bt-setting-head" }, [el("b", { text: "Charges: brokerage, taxes and fees" })]),
    el("div", { class: "row-actions" }, [
      tick("on", "ETF & stock rule-based", "Delivery charges on every buy and sale"),
      tick("on_timed", "Timed ETF / stock and crude futures", "Intraday rates for an intraday trade, delivery rates for one held overnight"),
      tick("on_options", "Options (NIFTY, SENSEX, crude)", "Untick to see options results before charges"),
    ]),
    ...(ch.on || ch.on_timed ? part("Equity delivery - rule-based, and timed trades held overnight",
      ...capped(ch, "0 at Dhan and Zerodha"), rate(ch, "dp", "DP ₹ a sale", "Plus GST, once per scrip per day sold (Dhan ₹12.50, Zerodha ₹13)"),
      rate(ch, "stt_stock_pct", "STT stocks %", "On buys and on sales"),
      rate(ch, "stt_etf_pct", "STT ETFs %", "On sales only; gold, silver, liquid and gilt ETFs pay none"),
      rate(ch, "stamp_pct", "Stamp %", "On buys"), rate(ch, "exchange_pct", "NSE %", "The transaction charge, also used intraday")) : []),
    ...(ch.on_timed ? part("Equity intraday", ...capped(ch.intraday, "₹20 or 0.03%, whichever is lower"),
      rate(ch.intraday, "stt_sell_pct", "STT %", "On sales"), rate(ch.intraday, "stamp_pct", "Stamp %", "On buys")) : []),
    ...(ch.on_timed ? part("Crude futures (MCX)", ...capped(ch.mcx_futures, "₹20 or 0.03%, whichever is lower"),
      rate(ch.mcx_futures, "ctt_sell_pct", "CTT %", "On sales"), rate(ch.mcx_futures, "stamp_pct", "Stamp %", "On buys"),
      rate(ch.mcx_futures, "exchange_pct", "MCX %", "The transaction charge")) : []),
    ...(ch.on_options ? part("Index options (on the premium)",
      rate(ch.options, "brokerage_flat", "Brokerage ₹ an order", "Flat, per executed order"),
      rate(ch.options, "stt_sell_pct", "STT %", "Of the premium sold"), rate(ch.options, "stamp_pct", "Stamp %", "On buys"),
      rate(ch.options, "exchange_nse_pct", "NSE %", "NIFTY: the transaction charge on the premium"),
      rate(ch.options, "exchange_bse_pct", "BSE %", "SENSEX: the transaction charge on the premium")) : []),
    ...(ch.on_options ? part("Crude options (MCX, on the premium)",
      rate(ch.mcx_options, "brokerage_flat", "Brokerage ₹ an order", "Flat, per executed order"),
      rate(ch.mcx_options, "ctt_sell_pct", "CTT %", "Of the premium sold"), rate(ch.mcx_options, "stamp_pct", "Stamp %", "On buys"),
      rate(ch.mcx_options, "exchange_pct", "MCX %", "The transaction charge on the premium")) : []),
    ...(any ? part("Everywhere", rate(ch, "sebi_pct", "SEBI %", "₹10 a crore = 0.0001%"),
      rate(ch, "gst_pct", "GST %", "On brokerage + transaction charge + SEBI fee (+ DP)")) : []),
    el("p", { class: "hint", text: any
      ? "Taken from each order: every leg's opening order (and each pyramid add), and its closing one - the trade's P&L is after them, its points before. Defaults as Dhan's and Zerodha's charges pages list them (October 2026), set your broker's; today's rates are used for every past day (STT on options, for one, was lower before October 2024). Untick a kind to see it before charges - e.g. to set it beside a backtester's figures that leave them out."
      : "Off: every backtest is before brokerage, taxes and charges." }),
  ]);
}

function openSettings(bt, renderPage) {
  const draft = JSON.parse(JSON.stringify(bt.settings));
  const dialog = el("dialog", { class: "dialog bt-editor" });
  const body = el("div", {});
  const message = el("p", { class: "hint" });
  const draw = () => {
    const lotsBlock = (index, label) => {
      const lots = draft.lots[index];
      return el("div", { class: "bt-setting" }, [
        el("div", { class: "bt-setting-head" }, [
          el("b", { text: `${label} lot size` }),
          btSelect(lots.mode, [["fixed", `Fixed ${lots.fixed} throughout`], ["variable", "Variable (by date)"]], (v) => { lots.mode = v; draw(); }, `${label} lot size`),
        ]),
        lots.mode === "fixed"
          ? el("label", { class: "bt-field" }, ["Lot", el("input", { class: "text-input bt-num", type: "number", min: "1", value: lots.fixed,
              onchange: (event) => { lots.fixed = Number(event.target.value) || 1; draw(); } })])
          : el("div", {}, [
              ...lots.schedule.map((row, i) => el("div", { class: "row-actions" }, [
                el("label", { class: "bt-field" }, [i === lots.schedule.length - 1 && !row.until ? "After that, lot" : "Lot",
                  el("input", { class: "text-input bt-num", type: "number", min: "1", value: row.lot, onchange: (event) => { row.lot = Number(event.target.value) || 1; } })]),
                el("label", { class: "bt-field" }, ["till", el("input", { class: "text-input", type: "date", value: row.until || "",
                  onchange: (event) => { row.until = event.target.value || null; } })]),
                el("button", { class: "btn-small", type: "button", text: "✕", onclick: () => { lots.schedule.splice(i, 1); draw(); } }),
              ])),
              el("button", { class: "btn-small", type: "button", text: "+ Add a period",
                onclick: () => { lots.schedule.splice(Math.max(0, lots.schedule.length - 1), 0, { until: "", lot: lots.fixed }); draw(); } }),
              el("p", { class: "hint", text: "Best-known history, pre-filled - check the dates against the NSE/BSE circulars; every row can be changed. A row with no date applies after the last dated one." }),
            ]),
      ]);
    };
    body.replaceChildren(
      el("h3", { text: "Backtest settings" }),
      lotsBlock("NIFTY", "NIFTY 50"),
      lotsBlock("SENSEX", "SENSEX"),
      draft.lots.CRUDEOIL ? lotsBlock("CRUDEOIL", "Crude oil (barrels per lot)") : null,
      el("div", { class: "bt-setting" }, [el("div", { class: "bt-setting-head" }, [
        el("b", { text: "Include inbuilt slippage (%)" }),
        btSelect(draft.slippage_pct, BT_SLIPPAGES.map((v) => [v, String(v)]), (v) => { draft.slippage_pct = Number(v); }, "Slippage"),
      ]), el("p", { class: "hint", text: "Used by every strategy that does not set its own on its row." })]),
      chargesBlock(draft, draw),
      el("label", { class: "bt-check" }, [
        el("input", { type: "checkbox", checked: draft.mtm_on_close ? "checked" : null, onchange: (event) => { draft.mtm_on_close = event.target.checked; } }),
        "Check strategy MTM only on candle close",
      ]),
      el("p", { class: "hint", text: "Unticked, the overall stop-loss and target are also checked on each minute's high and low (worst case for the stop-loss, best for the target), exiting where the MTM met the level." }),
      el("label", { class: "bt-check" }, [
        el("input", { type: "checkbox", checked: draft.trigger_slippage !== false ? "checked" : null, onchange: (event) => { draft.trigger_slippage = event.target.checked; } }),
        "Entries fill at the price plus the slippage, and the stop-loss and target are set from that fill (as StockMock)",
      ]),
      el("p", { class: "hint", text: "StockMock fills every entry - at the entry time, Wait & Trade or a breakout - at the price less the inbuilt slippage for a sell (plus for a buy), sets the stop-loss and target from that fill, and counts the slippage on the P&L again: its exports show each entry 2 × the slippage from the price, and a short's 30% stop-loss reached at 1.2935 × the price (5 years of a NIFTY straddle compared, 2,778 legs). Untick to fill at the price itself, the slippage then once each way." }),
      el("label", { class: "bt-check" }, [
        el("input", { type: "checkbox", checked: draft.gap_fills ? "checked" : null, onchange: (event) => { draft.gap_fills = event.target.checked; } }),
        "Fill at the open when a minute opens past a level",
      ]),
      el("p", { class: "hint", text: "StockMock fills stop-loss, target, Wait & Trade and breakouts exactly at their level (leave this unticked to compare with it). Ticked, a minute that opened past the level fills at that open - closer to what a real order would get." }),
      el("div", { class: "bt-setting" }, [el("div", { class: "bt-setting-head" }, [
        el("b", { text: "A minute reaching both the stop-loss and the target" }),
        btSelect(draft.inside_minute || "sl_first", BT_INSIDE, (v) => { draft.inside_minute = v; }, "A minute reaching both"),
      ]), el("p", { class: "hint", text: "A 1-minute candle cannot say which came first. Stop-loss first is the worst case (StockMock's way - keep it to compare with StockMock); the candle's shape takes the level nearer the minute's open first; 1-second prices use those kept - the tick recorder's, and Breeze's fetched for just these minutes - else the shape; target first is the best case. Every run lists these minutes and its P&L both ways." })]),
      el("div", { class: "bt-setting" }, [el("div", { class: "bt-setting-head" }, [
        el("b", { text: "Positions carried overnight: first checked each later day" }),
        btSelect(draft.next_day_check || 0, BT_NEXT_CHECKS, (v) => { draft.next_day_check = Number(v); }, "Next day's first check"),
      ]), el("p", { class: "hint", text: "Overnight and positional trades: the minutes before this pass unwatched (Quantiply's 'check condition next day after', AlgoTest's delayed restart - skips the erratic first ticks), and a stop-loss, target or Wait & Trade level crossed overnight fills at the price then." })]),
      el("label", { class: "bt-check" }, [
        el("input", { type: "checkbox", checked: draft.regular_days !== false ? "checked" : null,
          onchange: (event) => { draft.regular_days = event.target.checked; } }),
        "Leave out special sessions and halts",
      ]),
      el("p", { class: "hint", text: "Days the exchanges did not trade a regular session, though Dhan has their prices: weekend sessions (Budget days 1 Feb 2025 and 2026; the disaster-recovery drills of 2 Mar and 18 May 2024, F&O 09:15-10:00 and 11:30-12:30 only; 20 Jan 2024), Diwali Muhurat evenings, the NSE halt of 24 Feb 2021 (11:40-15:45), and any index options day whose prices stop for 45+ minutes and start again. Weekend and Muhurat sessions never count as trading days to expiry, either way. Each run lists the days it left out and why." }),
      el("label", { class: "bt-check" }, [
        el("input", { type: "checkbox", checked: draft.next_expiry !== false ? "checked" : null,
          onchange: (event) => { draft.next_expiry = event.target.checked; } }),
        "On an expiry day, carry STBT / positional trades into the next expiry (StockMock's 'consider next week for STBT')",
      ]),
      el("p", { class: "hint", text: "Expiring options cannot be held overnight. Ticked, an expiry day's overnight trade - and a positional one out days before an expiry - is in the next expiry: that day from the next expiry's prices downloaded for the expiry days (run.py --next-expiry-history; kept up to date by the daily history job), the days after from the history. Unticked, expiry days carry nothing overnight." }),
      message,
      el("div", { class: "row-actions" }, [
        el("button", { class: "btn primary", type: "button", text: "Save", onclick: async () => {
          try {
            bt.settings = await btFetch("PUT", "/api/backtest/settings", draft);
            for (const other of Object.values(state.btKinds || {})) other.settings = bt.settings;  // shared by the sub-tabs
            dialog.close(); dialog.remove();
            renderPage();
          } catch (error) {
            message.className = "warn-line";
            message.textContent = error.message;
          }
        } }),
        el("button", { class: "btn", type: "button", text: "Cancel", onclick: () => { dialog.close(); dialog.remove(); } }),
      ]),
    );
  };
  draw();
  dialog.append(body);
  dialog.addEventListener("close", () => dialog.remove());
  document.body.append(dialog);
  dialog.showModal();
}

/* --- compare with StockMock (a dialog) ------------------------------------------------- */

/* StockMock's Excel export, uploaded and replayed on the server against the stored
 * minutes under each reading of the rules (backend/backtest/stockmock_check.py). */
function openStockmockCheck() {
  const dialog = el("dialog", { class: "dialog bt-editor" });
  const file = el("input", { type: "file", accept: ".xlsx,application/vnd.openxmlformats-officedocument.spreadsheetml.sheet" });
  const number = el("input", { class: "text-input bt-num", type: "number", min: "1", max: "50", step: "1", value: "1" });
  const status = el("p", { class: "hint" });
  const results = el("div");
  const run = el("button", { class: "btn primary", type: "button", text: "Compare" });
  let polling = null;
  const pct = (n, of) => (of ? `${Math.round((n / of) * 100)}%` : "—");
  const best = (rows, score) => {
    const top = Math.max(...rows.map(score));
    return (row) => (score(row) === top && top > 0 ? " ✓" : "");
  };
  const show = (r) => {
    const s = r.summary;
    const atm = Object.entries(r.atm).map(([name, v]) => ({ name, ...v }));
    const atmMark = best(atm, (row) => row.same_strike);
    const sl = Object.entries(r.stop_loss || {}).map(([name, v]) => ({ name, ...v,
      total: Object.values(v).reduce((a, b) => a + b, 0) }));
    const slMark = best(sl, (row) => row.agree || 0);
    const wt = Object.entries(r.wait_and_trade || {}).map(([name, v]) => ({ name, ...v,
      total: Object.values(v).reduce((a, b) => a + b, 0) }));
    const wtMark = best(wt, (row) => row.agree || 0);
    results.replaceChildren(
      el("p", { class: "info-line", text: `${s.underlying} ${s.series === "WEEK" ? "weekly" : "monthly"} · #S-${s.strategy}: ${s.legs.toLocaleString("en-IN")} legs over ${s.days.toLocaleString("en-IN")} days · entry ${s.entry}, exit ${s.exit}` +
        `${s.sl_pct ? ` · stop-loss ${s.sl_pct}%` : ""}${s.wait_pct ? ` · Wait & Trade ${s.wait_pct}%` : ""} · slippage ${s.slippage_pct}%` }),
      chartCard("ATM - which index price picks StockMock's strike", "Days with one strike for every leg", el("div", { class: "table-wrap" }, el("table", { class: "compact" },
        table(["Index price at the entry time", "Same strike as StockMock", "Median gap from its spot"], atm.map((row) => [
          cell(row.name + atmMark(row)), cell(`${row.same_strike} of ${row.of} (${pct(row.same_strike, row.of)})`, "num"),
          cell(row.median_diff_from_stockmocks_spot, "num")]), "No index minutes stored for these days.")))),
      sl.length ? chartCard("Stop-loss - where its level comes from", "Legs StockMock entered, checked on the stored minutes' highs (a sold leg) from the entry minute on",
        el("div", { class: "table-wrap" }, el("table", { class: "compact" },
          table(["Level from", "Agree", "StockMock stopped, not here", "Stopped here, not StockMock", "Both, another minute"], sl.map((row) => [
            cell(row.name + slMark(row)), cell(`${row.agree || 0} (${pct(row.agree || 0, row.total)})`, "num"),
            cell(row["StockMock's stop-loss, not here"] || 0, "num"), cell(row["stop-loss here, not StockMock's"] || 0, "num"),
            cell(row["both, other minute"] || 0, "num")]), "")))) : null,
      wt.length ? chartCard("Wait & Trade - what it measures from", "The entry minute it gives against StockMock's",
        el("div", { class: "table-wrap" }, el("table", { class: "compact" },
          table(["Reference price", "Same entry minute", "Different"], wt.map((row) => [
            cell(row.name + wtMark(row)), cell(`${row.agree || 0} (${pct(row.agree || 0, row.total)})`, "num"),
            cell(row.differ || 0, "num")]), "")))) : null,
      el("p", { class: "hint", text: "✓ = the reading that agrees with StockMock most often. Send a screenshot of this to have the backtest follow it." }),
    );
  };
  run.addEventListener("click", async () => {
    if (!file.files.length) { status.className = "warn-line"; status.textContent = "Choose StockMock's Excel file first."; return; }
    run.disabled = true;
    results.replaceChildren();
    status.className = "hint";
    status.textContent = "Uploading…";
    try {
      const response = await fetch(`/api/backtest/stockmock-check?strategy=${Number(number.value) || 1}`, {
        method: "POST", headers: { "Content-Type": "application/octet-stream" }, body: file.files[0] });
      const payload = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(payload.detail || `HTTP ${response.status}`);
      const poll = async () => {
        let job;
        try { job = await getJson(`/api/backtest/job/${payload.job}`); } catch (error) { status.className = "warn-line"; status.textContent = error.message; run.disabled = false; return; }
        if (job.status === "running") {
          status.textContent = `${job.stage || "Working"}… ${Math.round(job.seconds)} s (a minute or two)`;
          polling = setTimeout(poll, 1500);
          return;
        }
        run.disabled = false;
        if (job.status === "done") { status.textContent = `Done in ${Math.round(job.seconds)} s.`; show(job.result); }
        else { status.className = "warn-line"; status.textContent = job.error || "Stopped."; }
      };
      poll();
    } catch (error) {
      status.className = "warn-line";
      status.textContent = error.message;
      run.disabled = false;
    }
  });
  dialog.append(el("div", {}, [
    el("h3", { text: "Compare with StockMock" }),
    el("p", { class: "hint", text: "In StockMock, run the same strategy and export it (Basket → Export → Excel), then choose that file here. Each of its trades is replayed against our stored minutes of the same strike under each way of reading the rules - which index price picks the ATM, where the stop-loss level comes from, what Wait & Trade measures from - and the counts show which agrees with StockMock most often. Nothing is saved." }),
    el("div", { class: "row-actions" }, [
      el("label", { class: "bt-field" }, ["StockMock's Excel export", file]),
      el("label", { class: "bt-field", title: "#S-1 is the first strategy in its basket" }, ["Strategy #S-", number]),
      run,
      el("button", { class: "btn", type: "button", text: "Close", onclick: () => dialog.close() }),
    ]),
    status,
    results,
  ]));
  dialog.addEventListener("close", () => { if (polling) clearTimeout(polling); dialog.remove(); });
  document.body.append(dialog);
  dialog.showModal();
}

/* --- strategies in an Excel / CSV template (backend/backtest/template.py) ---------------- */

async function btDownload(response, name) {
  if (!response.ok) throw new Error((await response.json().catch(() => ({}))).detail || `HTTP ${response.status}`);
  const link = el("a", { href: URL.createObjectURL(await response.blob()), download: name });
  document.body.append(link);
  link.click();
  link.remove();
}

/* Each file becomes a basket (1,000 strategies a basket on Options and Crude), then a report of every row. */
async function importTemplate(bt, kind, file, renderPage) {
  if (!file) return;
  try {
    const response = await fetch(`/api/backtest/template/import?kind=${kind}`, { method: "POST",
      headers: { "Content-Type": "application/octet-stream" }, body: file });
    const payload = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(payload.detail || `HTTP ${response.status}`);
    const name = file.name.replace(/\.(xlsx|csv)$/i, "").slice(0, 50) || "Imported";
    const created = [];
    const most = bt.maxStrategies || 30;
    for (let i = 0; i < payload.strategies.length; i += most) {
      const label = payload.strategies.length > most ? `${name} (${i / most + 1})` : name;
      created.push(await btFetch("POST", "/api/backtest/baskets", { name: label, kind, strategies: payload.strategies.slice(i, i + most) }));
    }
    if (created.length) {
      bt.baskets.push(...created);
      bt.basketId = created[0].id;
      bt.selected = new Set(created[0].strategies.map((s) => s.id));
      bt.results = null;
      btRemember(bt);
    }
    renderPage();
    const dialog = el("dialog", { class: "dialog bt-editor" });
    const done = payload.report.filter((r) => !r.error).length;
    dialog.append(el("div", {}, [
      el("h3", { text: "Imported strategies" }),
      el("p", { class: done ? "hint" : "warn-line", text: done
        ? `${done} strateg${done === 1 ? "y" : "ies"} into ${created.map((b) => `"${b.name}"`).join(", ")} - ticked and ready: Run all strategies.`
        : "No strategy could be used - see why below." }),
      el("div", { class: "table-wrap" }, el("table", { class: "compact" }, table(["Row", "Strategy", "Imported", "Notes"],
        payload.report.map((r) => [cell(r.row, "num"), cell(r.name || "—"), cell(r.error ? "✕" : "✓", r.error ? "down" : "up"),
          el("td", { class: r.error ? "warn-line small" : "hint small", text: r.error || (r.notes || []).join(" · ") || "as written" })]), ""))),
      el("div", { class: "row-actions" }, [el("button", { class: "btn primary", type: "button", text: "Close", onclick: () => dialog.close() })]),
    ]));
    dialog.addEventListener("close", () => dialog.remove());
    document.body.append(dialog);
    dialog.showModal();
  } catch (error) {
    toast(`Could not import: ${error.message}`);
  }
}

async function exportTemplate(bt, kind) {
  const basket = btBasket(bt);
  if (!basket || !basket.strategies.length) { toast("This basket has no strategies."); return; }
  try {
    const response = await fetch("/api/backtest/template/export", { method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ kind, basket: basket.name, strategies: basket.strategies }) });
    await btDownload(response, `strategies-${basket.name.replace(/[^\w-]+/g, "_")}.xlsx`);
  } catch (error) {
    toast(`Could not export: ${error.message}`);
  }
}

async function downloadTemplate(kind) {
  try {
    // The template and its guide (BACKTEST_TEMPLATE.md), one .zip.
    await btDownload(await fetch(`/api/backtest/template?kind=${kind}&guide=true`), `backtest-template-${kind}.zip`);
  } catch (error) {
    toast(`Could not download: ${error.message}`);
  }
}

/* --- running -------------------------------------------------------------------------- */

/* What a basket run has finished so far, in the basket's order, with its total so far. */
function btPartialResults(bt) {
  const where = new Map(bt.order.map((id, i) => [id, i]));
  const done = [...bt.partial].sort((a, b) => (where.get(a.id) ?? 0) - (where.get(b.id) ?? 0));
  return { strategies: done, combined: bt.partialCombined, notes: [], partial: true };
}

/* The progress line: strategies done, running and waiting, then the days. */
function btProgressText(status) {
  const days = status.total ? ` · day ${status.done.toLocaleString("en-IN")} of ${status.done === status.total ? "" : "~"}${status.total.toLocaleString("en-IN")}` : "";
  const seconds = ` · ${Math.round(status.seconds || 0)} s`;
  if (status.stage) return `${status.stage}${seconds}`;
  if (status.strategies_total > 1) {
    const running = (status.running || []).length;
    const waiting = status.strategies_total - (status.finished || 0) - running;
    return `${status.finished || 0} of ${status.strategies_total} strategies done · ${running} running${waiting > 0 ? ` · ${waiting} waiting` : ""}` +
      `${status.workers > 1 ? ` (${status.workers} at a time)` : ""}${days}${seconds}`;
  }
  return status.total ? `Day ${status.done} of ${status.total}${seconds}` : `Starting…${seconds}`;
}

async function btRun(bt, strategies, redraw) {
  if (!strategies.length) { toast("Select at least one strategy."); return; }
  bt.error = null;
  bt.results = null;
  // Each strategy's result as it finishes (they arrive once each), and the basket's total so far.
  bt.order = strategies.map((s) => s.id);
  bt.partial = [];
  bt.partialCombined = null;
  bt.combinedN = null;
  bt.runningNow = new Set();
  bt.details = {};
  btRemember(bt);
  try {
    const started = await postJson("/api/backtest/run-basket", {
      kind: bt.kind, strategies, start: bt.from, end: bt.to, vix_min: bt.vixMin || null, vix_max: bt.vixMax || null,
      prices: btInfo(bt.kind).equity ? "minutes" : (bt.prices || "minutes") });
    bt.job = started.job;
    bt.lastJob = started.job;
    bt.running = new Set(strategies.map((s) => s.id));
    bt.status = { status: "running", done: 0, total: null, seconds: 0 };
  } catch (error) {
    bt.error = error.message;
    redraw();
    return;
  }
  redraw();
  const poll = async () => {
    if (!bt.job) return;
    let status;
    try {
      status = await getJson(`/api/backtest/job/${bt.job}?since=${bt.partial.length}${bt.combinedN === null ? "" : `&combined=${bt.combinedN}`}`);
    } catch (error) {
      bt.error = error.message;
      bt.job = null;
      if (bt.partial.length) bt.results = btPartialResults(bt);
      redraw();
      return;
    }
    bt.status = status;
    const fresh = status.strategies || [];
    if (fresh.length) {
      bt.partial.push(...fresh);
      for (const item of fresh) bt.running.delete(item.id);
    }
    if (status.combined) { bt.partialCombined = status.combined; bt.combinedN = status.combined_n; }
    const before = [...bt.runningNow].join();
    bt.runningNow = new Set((status.running || []).map((i) => bt.order[i]));
    const bar = document.getElementById("bt-progress");
    if (bar) {
      if (status.total && !status.stage) bar.querySelector("i").style.width = `${Math.round((status.done / status.total) * 100)}%`;
      bar.querySelector("span").textContent = btProgressText(status);
    }
    if (status.status === "running") {
      // New results (or which ones are running) redraw the page; otherwise only the bar moves.
      if (fresh.length || status.combined || before !== [...bt.runningNow].join()) {
        if (bt.partial.length && bt.partialCombined) {
          bt.results = btPartialResults(bt);
          if (!bt.view) bt.view = "combined";
        }
        redraw();
      }
      setTimeout(poll, 1000);
      return;
    }
    bt.job = null;
    bt.runningNow = new Set();
    if (status.status === "done") {
      const sent = status.result && status.result.strategies;
      bt.results = sent ? status.result : { ...status.result, strategies: btPartialResults(bt).strategies };
      if (!bt.view || !bt.results.strategies.some((s) => s.id === bt.view)) bt.view = strategies.length === 1 ? strategies[0].id : "combined";
    } else {
      bt.error = status.status === "error" ? status.error
        : bt.partial.length ? `Stopped after ${bt.partial.length} of ${strategies.length} strategies - their results are below.` : "Stopped.";
      if (bt.partial.length && bt.partialCombined) bt.results = btPartialResults(bt);
    }
    redraw();
  };
  setTimeout(poll, 600);
}

/* --- results ---------------------------------------------------------------------------- */

function btPct(value) {
  return value === null || value === undefined ? "—" : `${value > 0 ? "+" : ""}${Charts.fmt(value, 2)}%`;
}

/* P&L per calendar month, in rupees or (``pct``) as the trades' % returns added up. */
function monthGrid(byMonth, pct = false) {
  const years = [...new Set(byMonth.map((m) => m.key.slice(0, 4)))].sort();
  const show = (value) => (pct ? btPct(value) : rupees(value));
  const pick = (m) => (m ? (pct ? m.pct : m.pnl) : undefined);
  const cellFor = (value) => (value === undefined
    ? el("td", { class: "num hint" }, "")
    : el("td", { class: `num month-cell ${value > 0 ? "up" : value < 0 ? "down" : ""}` }, show(value)));
  const rows = years.map((year) => {
    const values = BT_MONTHS.map((_, i) => byMonth.find((m) => m.key === `${year}-${String(i + 1).padStart(2, "0")}`));
    const total = values.reduce((sum, m) => sum + (pick(m) || 0), 0);
    return [cell(year), ...values.map((m) => cellFor(pick(m) === null ? undefined : pick(m))),
      el("td", { class: `num ${total > 0 ? "up" : total < 0 ? "down" : ""}` }, el("b", { text: show(total) }))];
  });
  return el("div", { class: "table-wrap" }, el("table", { class: "compact month-grid" }, table(["Year", ...BT_MONTHS, "Total"], rows, "")));
}

function figures(r, extra = [], equity = r.instrument === "equity") {
  const tone = (v) => (v > 0 ? "up" : v < 0 ? "down" : "");
  const base = equity ? "capital" : "margin";
  const pct = (v) => (v === null || v === undefined ? "" : `${v > 0 ? "+" : ""}${Charts.fmt(v, 1)}% of ${base}`);
  const days = (n) => `${n} day${n === 1 ? "" : "s"}`;
  return statGridOf([
    equity
      ? ["Capital (price × qty)", rupees(r.margin), { title: "What the position takes at its entry price (median day), no leverage counted",
          delta: r.margin_max ? `up to ${rupees(r.margin_max)} on some days` : "" }]
      : ["Margin required (est.)", rupees(r.margin), {
      title: "Estimated, SPAN-style: worst loss of the sold options if the index moves up to ±7% (IV ±4 points), plus 2% exposure margin, plus premium of bought options. Brokers' figures differ.",
      delta: r.margin_max ? `up to ${rupees(r.margin_max)} on some days` : "" }],
    ["Overall profit", rupees(r.total_pnl), { tone: tone(r.total_pnl), cls: tone(r.total_pnl), delta: pct(r.return_on_margin_pct) }],
    ["Strategies run", r.days_traded, { delta: `${r.wins} won · ${r.losses} lost · ${r.win_rate ?? "—"}% won` }],
    ["Average day profit", rupees(r.average_pnl), { tone: tone(r.average_pnl), delta: `win ${rupees(r.average_win)} · loss ${rupees(r.average_loss)}` }],
    ["Average month P&L", rupees(r.average_month), { tone: tone(r.average_month),
      delta: `${r.months} months · best ${rupees(r.best_month)} · worst ${rupees(r.worst_month)}` }],
    ["Max drawdown", rupees(-r.max_drawdown), { tone: "down",
      title: `MDD % = (trough value - peak value) / peak value, the value being the account: the ${base} plus the P&L so far (Investopedia's formula). The rupee figure is the largest fall of the P&L from a peak.`,
      delta: `${r.max_drawdown_pct === null || r.max_drawdown_pct === undefined ? "" : `MDD ${Charts.fmt(r.max_drawdown_pct, 1)}% · `}${r.drawdown_from === "start" ? "from the start" : r.drawdown_from ? longDate(r.drawdown_from) : ""}${r.drawdown_to ? ` → ${longDate(r.drawdown_to)}` : ""}` }],
    ["Drawdown / recovery days", `${days(r.drawdown_days)} / ${r.recovered ? days(r.recovery_days) : "not yet"}`, {
      small: true, title: "Trading days from the peak to the bottom of the worst fall, and from that bottom until the peak was regained" }],
    ["Expectancy", rupees(r.expectancy), { tone: tone(r.expectancy), title: "Win rate × average win − loss rate × average loss",
      delta: r.expectancy_ratio === null || r.expectancy_ratio === undefined ? "" : `ratio ${Charts.fmt(r.expectancy_ratio, 2)}` }],
    ["Return to MDD", r.return_to_mdd === null || r.return_to_mdd === undefined ? "—" : Charts.fmt(r.return_to_mdd, 2), {
      title: "Average yearly profit ÷ max drawdown", delta: r.yearly_pnl === null || r.yearly_pnl === undefined ? "" : `${rupees(r.yearly_pnl)} a year` }],
    ["Max winning streak", days(r.longest_win_streak), { tone: "up", small: true }],
    ["Max losing streak", days(r.longest_loss_streak), { tone: "down", small: true }],
    ["Best / worst day", `${rupees(r.best_pnl)} / ${rupees(r.worst_pnl)}`, { small: true,
      delta: `${r.best_day ? longDate(r.best_day) : ""} / ${r.worst_day ? longDate(r.worst_day) : ""}` }],
    ["Profit factor", r.profit_factor === null || r.profit_factor === undefined ? "—" : Charts.fmt(r.profit_factor, 2), { small: true, title: "Total won ÷ total lost" }],
    ["Slippage paid", rupees(r.slippage_cost), { small: true, tone: "muted" }],
    r.charges_text || r.charges_paid ? ["Charges paid", rupees(r.charges_paid), { small: true, tone: "muted",
      title: r.charges_text ? `From Settings: ${r.charges_text}` : "Brokerage, taxes and fees of the trades (Settings)" }]
      : r.charges_text === null ? ["Charges paid", "not taken", { small: true, tone: "muted", title: "Settings can take brokerage, taxes and fees from each trade" }] : null,
    r.hedge_cost === null || r.hedge_cost === undefined ? null
      : ["Associated hedge cost", rupees(r.hedge_cost), { small: true, tone: r.hedge_cost > 0 ? "up" : r.hedge_cost < 0 ? "down" : "",
          title: `The associated hedges' P&L, already in the profit${r.hedges_estimated ? ` - ${r.hedges_estimated} hedge${r.hedges_estimated === 1 ? "" : "s"} beyond the stored ATM±10 priced from the index` : ""}` }],
    r.returns_added_pct === null || r.returns_added_pct === undefined ? null
      : ["Returns added", btPct(r.returns_added_pct), { small: true, tone: tone(r.returns_added_pct),
          title: `Each trade's P&L over its own ${base} (at its entry), added up`,
          delta: r.average_return_pct === null || r.average_return_pct === undefined ? "" : `average ${btPct(r.average_return_pct)} a trade` }],
    ...extra,
  ].filter(Boolean));
}

function groupedTables(r) {
  const tone = (v) => (v > 0 ? "up" : v < 0 ? "down" : "");
  const rows = (list, label) => list.map((g) => [cell(label(g.key)), cell(g.days, "num"), cell(`${g.win_rate}%`, "num"),
    el("td", { class: `num ${tone(g.pnl)}`, text: rupees(g.pnl) }),
    el("td", { class: `num ${tone(g.pct)}`, text: btPct(g.pct), title: "The trades' % returns added up" })]);
  return el("div", { class: "chart-row" }, [
    chartCard("By year", "", el("div", { class: "table-wrap" }, el("table", { class: "compact" },
      table(["Year", "Trades", "Won", "P&L", "Return"], rows(r.by_year, (k) => k), "")))),
    chartCard("By weekday", "Of the entry day", el("div", { class: "table-wrap" }, el("table", { class: "compact" },
      table(["Day", "Trades", "Won", "P&L", "Return"], rows(r.by_weekday, (k) => k.split("-")[1]), "")))),
  ]);
}

/* ₹ or % for the month-by-month grid. */
function btUnitChips(bt, renderPage) {
  return el("div", { class: "chips" }, [[false, "₹"], [true, "%"]].map(([pct, text]) => el("button", {
    class: `chip${Boolean(bt.pct) === pct ? " on" : ""}`, type: "button", text,
    title: pct ? "Each trade's P&L over its own margin (capital), added up per month" : "P&L in rupees",
    onclick: () => { bt.pct = pct; renderPage(); } })));
}

/* A trade's exit: its time, with the date when it was not the entry day. */
function btExitText(t) {
  return t.exit_date && t.exit_date !== t.date ? `${Charts.shortDate(t.exit_date)} ${t.exit_time}` : t.exit_time;
}

/* Pyramid / reverse pyramid: how often each added, what that bought, how far the price went. */
function ladderCard(l) {
  const unit = l.unit === "shares" ? "shares" : "lots";
  const n = (v, one, many) => `${Charts.fmt(v, 0)} ${v === 1 ? one : many}`;
  const qty = (v) => `${Charts.fmt(v, Number.isInteger(v) ? 0 : 2)} ${unit}`;
  const block = (kind, title) => {
    const s = l[kind];
    if (!s) return null;
    const averaging = kind === "averaged";
    // Averaging adds as the price goes against the first fill; a pyramid as it goes its way.
    const down = s.side ? (s.side === "BUY") === averaging : null;
    const where = down === null ? (averaging ? "against the first fill" : "in the first fill's favour")
      : `${down ? "below" : "above"} the first ${s.side === "BUY" ? "buy" : "sell"}`;
    const spread = Object.entries(s.by_count).map(([adds, trades]) => `${adds} add${adds === "1" ? "" : "s"}: ${n(trades, "trade", "trades")}`).join(" · ");
    return el("div", { class: "bt-ladder-result" }, [
      el("div", { class: "bt-ladder-title", text: title }),
      statGridOf([
        [averaging ? "Times it averaged" : "Times it pyramided", Charts.fmt(s.adds, 0), {
          delta: `in ${n(s.trades_with_adds, "trade", "trades")} · up to ${s.most_in_a_trade} in one`,
          title: `Adds per trade - ${spread}` }],
        [averaging ? `${unit[0].toUpperCase()}${unit.slice(1)} bought averaging` : `${unit[0].toUpperCase()}${unit.slice(1)} added`, qty(s[unit]), {
          delta: s.average_per_trade === null ? "" : `${Charts.fmt(s.average_per_trade, 2)} adds a trade on average` }],
        [`Price a step ${where}`, n(s.steps, "time", "times"), {
          delta: `in ${n(s.trades_reaching_a_step, "trade", "trades")} · at most ${Charts.fmt(s.furthest_pct, 2)}% ${where}`,
          title: `Each step of the ladder the price reached ${where}, counted once per trade (beyond the most adds too). The furthest is from the first fill to the ${averaging ? "worst" : "best"} price while the trade was open.` }],
      ]),
      el("p", { class: "hint small", text: `Adds per trade: ${spread}` }),
    ]);
  };
  return chartCard("Pyramid & reverse pyramid", `At most ${qty(l.most_held)} held at once in a trade, after its adds`,
    el("div", {}, [block("averaged", "Reverse pyramid (averaging)"), block("pyramided", "Pyramid")]));
}

/* A rule-based trade on the daily chart: each buy (▲) and the sale (✕) on its day. */
function btShowRuleTrade(bt, t, renderPage) {
  const ch = btChartState(bt);
  const at = (day) => Math.floor(new Date(`${day}T15:29:00+05:30`).getTime() / 1000);
  const verb = { buy: "Bought", average: "Averaged: bought", pyramid: "Pyramided: bought" };
  const marks = t.fills.map((f) => ({ ts: at(f.date), price: f.price, kind: "buy",
    tip: `${verb[f.kind] || "Bought"} ${f.shares} at ${Charts.fmt(f.price, 2)} on ${longDate(f.date)}` }));
  marks.push({ ts: at(t.exit_date), price: t.exit, kind: "exit",
    tip: `${t.open ? "Still held" : `Sold ${t.shares}`} at ${Charts.fmt(t.exit, 2)} on ${longDate(t.exit_date)} (${t.exit_reason})` });
  const span = Math.round((new Date(`${t.exit_date}T00:00:00`) - new Date(`${t.entry_date}T00:00:00`)) / 86400000);
  Object.assign(ch, { symbol: t.symbol, interval: "1d", days: Math.min(3650, span + 90), day: t.exit_date, marks, markedDay: t.exit_date,
    markLabel: `${t.symbol}: ${longDate(t.entry_date)} → ${longDate(t.exit_date)}` });
  btLoadChart(bt, renderPage).then(() => setTimeout(() => {
    const card = document.querySelector(`#bt-view-${bt.kind} .bt-chart`);
    if (card) card.scrollIntoView({ block: "start" });
  }, 60));
}

function rulesResults(r, equityBody, onTrade = null, unit = null) {
  const tone = (v) => (v > 0 ? "up" : v < 0 ? "down" : "");
  const none = (v) => v === null || v === undefined;
  const hold = r.buy_hold;
  const noted = Object.entries(r.not_traded || {}).map(([why, n]) => `${n} × ${why}`).join("; ");
  const grid = statGridOf([
    ["Capital needed", rupees(r.capital), { title: "The most money in positions at once, at cost - every add included",
      delta: r.rotation ? `up to ${r.max_positions} held at once` : "" }],
    ["Overall profit", rupees(r.total_pnl), { tone: tone(r.total_pnl), cls: tone(r.total_pnl),
      delta: `${none(r.return_on_margin_pct) ? "" : `${r.return_on_margin_pct > 0 ? "+" : ""}${Charts.fmt(r.return_on_margin_pct, 1)}% of capital`}${r.still_held ? ` · open positions ${rupees(r.open_pnl)}` : ""}` }],
    ["CAGR", none(r.cagr_pct) ? "—" : btPct(r.cagr_pct), { tone: tone(r.cagr_pct),
      title: "Yearly growth of the capital needed, as if it were set aside for the whole run (not shown for less than a year)",
      delta: hold && !none(hold.cagr_pct) ? `buy & hold ${btPct(hold.cagr_pct)}` : "" }],
    ["XIRR", none(r.xirr_pct) ? "—" : btPct(r.xirr_pct), { tone: tone(r.xirr_pct),
      title: "The yearly return on the money actually put in and taken out, on the days it was" }],
    ["Trades", r.days_traded, { delta: `${r.wins} won · ${r.losses} lost · ${r.win_rate ?? "—"}% won${r.still_held ? ` · ${r.still_held} still held` : ""}` }],
    ["Average trade", rupees(r.average_pnl), { tone: tone(r.average_pnl),
      delta: `${btPct(r.average_return_pct)}${none(r.average_days_held) ? "" : ` · held ${Charts.fmt(r.average_days_held, 1)} trading days`}` }],
    ["Max drawdown", rupees(-r.max_drawdown), { tone: "down",
      title: "The deepest fall of the daily value - the P&L of the trades sold plus the open positions at each close - from a peak. MDD % = (trough value - peak value) / peak value of the account: the capital plus the P&L so far (Investopedia's formula).",
      delta: `${none(r.max_drawdown_pct) ? "" : `MDD ${Charts.fmt(r.max_drawdown_pct, 1)}% · `}${r.drawdown_from === "start" ? "from the start" : r.drawdown_from ? longDate(r.drawdown_from) : ""}${r.drawdown_to ? ` → ${longDate(r.drawdown_to)}` : ""}` }],
    ["Buy & hold", hold ? rupees(hold.pnl) : "—", { tone: hold ? tone(hold.pnl) : "",
      title: "The same capital split evenly over the symbols on the first day, held to the last",
      delta: hold ? `${btPct(hold.return_pct)} · MDD ${Charts.fmt(hold.max_drawdown_pct, 1)}%` : "" }],
    ["Time in the market", none(r.time_in_market_pct) ? "—" : `${Charts.fmt(r.time_in_market_pct, 1)}%`, { small: true,
      title: "Days that ended with a position held" }],
    ["Best / worst trade", `${rupees(r.best_pnl)} / ${rupees(r.worst_pnl)}`, { small: true }],
    ["Profit factor", none(r.profit_factor) ? "—" : Charts.fmt(r.profit_factor, 2), { small: true, title: "Total won ÷ total lost" }],
    ["Expectancy", rupees(r.expectancy), { small: true, tone: tone(r.expectancy), title: "Win rate × average win − loss rate × average loss" }],
    ["Slippage paid", rupees(r.slippage_cost), { small: true, tone: "muted" }],
    ["Charges paid", r.charges_text ? rupees(r.charges_paid) : "not taken", { small: true, tone: "muted",
      title: r.charges_text ? `From Settings: ${r.charges_text}` : "Settings can take brokerage, STT, stamp duty, exchange and DP charges from each trade" }],
  ]);
  const adds = (t) => [t.averaged ? `${t.averaged}× averaged` : null, t.pyramided ? `${t.pyramided}× pyramided` : null].filter(Boolean).join(" · ") || "—";
  const fills = (t) => t.fills.map((f) => `${f.kind === "buy" ? "bought" : f.kind === "average" ? "averaged" : "pyramided"} ${f.shares} at ${Charts.fmt(f.price, 2)} on ${longDate(f.date)}`).join("; ");
  const rows = r.trades.slice(0, 400).map((t) => [
    r.rotation ? cell(t.symbol) : null,
    onTrade ? el("td", {}, el("button", { class: "linklike", type: "button", text: longDate(t.entry_date), title: "Show this trade on the daily chart",
      onclick: () => onTrade(t) })) : cell(longDate(t.entry_date)),
    el("td", { class: "num", text: Charts.fmt(t.entry, 2), title: `First buy ${Charts.fmt(t.first_fill, 2)} · the average, slippage included` }),
    el("td", { class: "num", text: Charts.fmt(t.shares, 0) }),
    el("td", { class: "hint small", text: adds(t), title: fills(t) }),
    cell(t.open ? "still held" : longDate(t.exit_date)),
    el("td", { class: "num", text: Charts.fmt(t.exit, 2) }),
    el("td", { class: "hint small", text: t.exit_reason, title: `Went ${Charts.fmt(t.against_pct, 2)}% below the first buy and ${Charts.fmt(t.with_pct, 2)}% above it while held` }),
    el("td", { class: "num hint", text: `${t.days_held}` }),
    el("td", { class: "num hint", text: rupees(t.capital), title: "Paid for the shares, with the buys' charges" }),
    el("td", { class: `num ${tone(t.pnl)}`, text: rupees(t.pnl), title: t.charges ? `After ₹${Charts.fmt(t.charges, 2)} of charges` : "" }),
    el("td", { class: `num ${tone(t.return_pct)}`, text: btPct(t.return_pct) }),
  ].filter(Boolean));
  const groups = (list, label) => list.map((g) => [cell(label(g.key)), cell(g.days, "num"), cell(`${g.win_rate}%`, "num"),
    el("td", { class: `num ${tone(g.pnl)}`, text: rupees(g.pnl) }), el("td", { class: `num ${tone(g.pct)}`, text: btPct(g.pct) })]);
  return el("div", { class: "bt-results" }, [
    grid,
    (r.missing || []).length ? el("p", { class: "warn-line", text: `No prices stored in this range for ${r.missing.join(", ")} - they are fetched from Dhan or Upstox when a token is set.` }) : null,
    (r.left_out_days || []).length ? el("details", { class: "bt-leftout" }, [
      el("summary", { text: `${r.left_out_days.length} special session${r.left_out_days.length === 1 ? "" : "s"} left out (Settings can include them)` }),
      el("ul", {}, r.left_out_days.map((d) => el("li", { text: `${longDate(d.date)} - ${d.why}` }))),
    ]) : null,
    el("p", { class: "hint", text: `${r.rotation ? `${r.symbols.length} symbols (${r.symbols.join(", ")}), the strongest signals bought first, at most ${r.max_positions} held and ${r.new_per_day} new a day` : r.underlying} · ${longDate(r.start)} – ${longDate(r.end)} · ${r.days_in_range} trading days. Buy when ${r.entry_rules.join(" and ")}; sell on ${r.exit_rules.join(", ")} - whichever comes first.${noted ? ` Not bought: ${noted}.` : ""} ${r.note}` }),
    chartCard("Value", "Profit or loss each day: the trades sold plus the open positions at the close · dashed: buying and holding the same capital", equityBody),
    r.ladders ? ladderCard(r.ladders) : null,
    chartCard("Month by month", unit && unit.pct ? "The trades' % returns added up, by the month they were sold" : "P&L by the month the trades were sold",
      el("div", {}, [unit ? unit.chips : null, monthGrid(r.by_month, Boolean(unit && unit.pct))])),
    el("div", { class: "chart-row" }, [
      chartCard("By year", "Of the sale", el("div", { class: "table-wrap" }, el("table", { class: "compact" },
        table(["Year", "Trades", "Won", "P&L", "Return"], groups(r.by_year, (k) => k), "")))),
      r.rotation ? chartCard("By symbol", "", el("div", { class: "table-wrap" }, el("table", { class: "compact" },
        table(["Symbol", "Trades", "Won", "P&L", "Return"], groups(r.by_symbol, (k) => k), "")))) : null,
    ]),
    chartCard(`Trade log (${r.trades.length} trades${r.trades.length > 400 ? ", latest 400 shown" : ""})`,
      "Hover the adds for each buy, the reason for how far the price went while held",
      el("div", { class: "table-wrap bt-log" }, el("table", { class: "compact" },
        table([...(r.rotation ? ["Symbol"] : []), "Bought", "Avg price", "Shares", "Adds", "Sold", "Price", "Reason", "Days",
          "Capital", "P&L", "Return"], rows, "No trades - no day met every buy rule.")))),
  ]);
}

/* Minutes that reached both a stop-loss and a target: how they were decided, the run both ways. */
function btInsideCard(r) {
  const x = r.inside_minute;
  if (!x || !x.minutes) return null;
  const rows = (x.events || []).slice(0, 100).map((e) => [cell(longDate(e.date)), cell(e.clock || ""), cell(e.leg || ""),
    cell(e.strike ? `${Charts.fmt(e.strike, 0)} ${e.type || ""}` : (e.type || "")), cell(Charts.fmt(e.sl, 2), "num"),
    cell(Charts.fmt(e.target, 2), "num"), el("td", { class: e.first === "sl" ? "down" : "up", text: e.first === "sl" ? "Stop-loss" : "Target" }),
    cell(e.by, "hint small")]);
  const status = el("span", { class: "hint", text: "" });
  const fetch = x.policy === "seconds" && (x.unsettled || []).length
    ? el("button", { class: "btn-small", type: "button", text: `Fetch 1-second prices for ${x.unsettled.length} minute${x.unsettled.length === 1 ? "" : "s"} (Breeze)`,
        title: "Only these minutes, from ICICI Breeze (needs ICICI_BREEZE_API_KEY and today's session key on the server); kept for every later run",
        onclick: (event) => btSettle(x.unsettled, event.currentTarget, status) })
    : null;
  return chartCard("Stop-loss and target in the same minute",
    `${x.minutes} minute${x.minutes === 1 ? "" : "s"} in ${x.trades} trade${x.trades === 1 ? "" : "s"} - decided by ${x.words}`, el("div", {}, [
      el("p", { class: "hint", text: `A 1-minute candle reached both levels, so it cannot say which came first. This run: ${rupees(x.pnl)} · had every one been the stop-loss (worst case): ${rupees(x.worst_case_pnl)} · the target (best case): ${rupees(x.best_case_pnl)}.`
        + (x.policy === "seconds" ? ` ${x.settled} settled by the prices (1-second ones, or the minute opened past a level), ${x.minutes - x.settled} by the candle's shape.`
          : " Settings → 'A minute reaching both the stop-loss and the target' chooses how they are decided.") }),
      fetch ? el("div", { class: "row-actions" }, [fetch, status]) : null,
      el("div", { class: "table-wrap bt-log" }, el("table", { class: "compact" },
        table(["Date", "Time", "Leg", "Strike", "Stop-loss", "Target", "First", "Decided by"], rows, ""))),
    ]));
}

/* Fetch the 1-second prices of the minutes a run could not settle (a background job on the server). */
async function btSettle(minutes, button, status) {
  button.disabled = true;
  status.className = "hint";
  status.textContent = "Starting…";
  try {
    const started = await postJson("/api/backtest/settle-seconds", { minutes });
    if (!started.job) { status.textContent = started.note; button.disabled = false; return; }
    const poll = async () => {
      let job;
      try { job = await getJson(`/api/backtest/job/${started.job}`); } catch (error) { status.textContent = error.message; button.disabled = false; return; }
      if (job.status === "running") {
        status.textContent = `${job.stage || "Fetching"} · ${job.done || 0} of ${job.total || minutes.length}`;
        setTimeout(poll, 3000);
        return;
      }
      const r = job.result || {};
      status.textContent = job.status === "done"
        ? `Fetched ${r.asked}: ${r.with_prices} with 1-second prices, ${r.without} without${r.left ? `, ${r.left} left for later (Breeze's daily limit)` : ""}`
          + `${(r.errors || []).length ? ` - Breeze said: ${r.errors[0]}` : ""}. Run the backtest again to use them.`
        : (job.error || "Stopped.");
      button.disabled = false;
    };
    setTimeout(poll, 1500);
  } catch (error) {
    status.className = "warn-line";
    status.textContent = error.message;
    button.disabled = false;
  }
}

function strategyResults(r, equityBody, onTrade = null, unit = null) {
  const tone = (v) => (v > 0 ? "up" : v < 0 ? "down" : "");
  const notes = [...Object.entries(r.filtered_out || {}), ...Object.entries(r.not_traded || {})].map(([why, n]) => `${n} × ${why}`).join("; ");
  const trades = r.trades.slice(0, 400).map((t) => {
    const legs = t.legs.filter((l) => l.entry !== null)
      .map((l) => `${l.label || ""} ${l.side}${r.instrument && r.instrument !== "option" ? "" : ` ${Charts.fmt(l.strike, 0)} ${l.option_type}`} ${l.entry_date && l.entry_date !== t.date ? `${l.entry_date} ` : ""}${l.entry_time} ${Charts.fmt(l.entry, 2)} → ${l.exit_date && l.exit_date !== t.date ? `${l.exit_date} ` : ""}${l.exit_time} ${Charts.fmt(l.exit, 2)} (${l.reason})`
        + (l.first_fill === undefined ? "" : ` [first ${Charts.fmt(l.first_fill, 2)}, average ${Charts.fmt(l.entry, 2)}, ${r.instrument === "equity" ? `${Charts.fmt(l.lots * t.lot, 0)} shares` : `${Charts.fmt(l.lots, 2)} lot${l.lots === 1 ? "" : "s"}`}${l.averaged ? `, averaged ${l.averaged}×` : ""}${l.pyramided ? `, pyramided ${l.pyramided}×` : ""}]`)).join("; ");
    const dateCell = onTrade
      ? el("td", {}, el("button", { class: "linklike", type: "button", text: longDate(t.date), title: "Show this day on the chart, with its trades",
          onclick: () => onTrade(t) }))
      : cell(longDate(t.date));
    return [dateCell, cell(t.weekday), cell(t.entry_time), cell(btExitText(t)),
      el("td", { class: "hint small", title: `${t.expiry ? `Expiry ${longDate(t.expiry)}. ` : ""}${legs}`,
        text: t.exit_reason + (t.follow_ups ? ` · ${t.follow_ups} more entr${t.follow_ups === 1 ? "y" : "ies"}` : "") + (t.carried ? " · price carried" : "")
          + (t.next_expiry ? " · next expiry" : "") + (t.estimated ? " · price estimated" : "")
          + (t.averaged ? ` · averaged ${t.averaged}×` : "") + (t.pyramided ? ` · pyramided ${t.pyramided}×` : "") }),
      el("td", { class: "num hint", text: `${t.lot}` }),
      el("td", { class: "num hint", text: rupees(t.margin) }),
      el("td", { class: `num ${tone(t.pnl)}`, text: rupees(t.pnl), title: [t.charges ? `After ₹${Charts.fmt(t.charges, 2)} of charges` : "",
        t.hedge_pnl ? `hedges ${rupees(t.hedge_pnl)}` : ""].filter(Boolean).join(" · ") }),
      el("td", { class: `num ${tone(t.return_pct)}`, text: btPct(t.return_pct) })];
  });
  return el("div", { class: "bt-results" }, [
    figures(r),
    btInsideCard(r),
    r.estimated_trades ? el("p", { class: "hint", text: `${r.estimated_trades} trade${r.estimated_trades === 1 ? "" : "s"} marked "price estimated": the index moved so far that a held strike left the stored ATM±10 (all Dhan keeps), so its exit is priced from the index and its last implied volatility.` }) : null,
    (r.left_out_days || []).length ? el("details", { class: "bt-leftout" }, [
      el("summary", { text: `${r.left_out_days.length} special session${r.left_out_days.length === 1 ? "" : "s"} / halt${r.left_out_days.length === 1 ? "" : "s"} left out (Settings can include them)` }),
      el("ul", {}, r.left_out_days.map((d) => el("li", { text: `${longDate(d.date)} - ${d.why}` }))),
    ]) : null,
    el("p", { class: "hint", text: `${r.underlying} ${r.instrument === "equity" ? "(NSE)" : r.instrument === "future" ? "futures (MCX)" : r.series === "WEEK" ? "weekly" : "monthly"} · ${longDate(r.start)} – ${longDate(r.end)} · ` +
      `${r.days_in_range} ${r.trade_type && r.trade_type !== "intraday" ? "entry " : ""}days in range${notes ? `; left out: ${notes}` : ""}. ${r.note}` }),
    chartCard("Equity curve", "Cumulative P&L, trade by trade (each on its entry day)", equityBody),
    chartCard("Month by month", unit && unit.pct ? "The trades' % returns added up, per calendar month of entry" : "P&L per calendar month of entry",
      el("div", {}, [unit ? unit.chips : null, monthGrid(r.by_month, Boolean(unit && unit.pct))])),
    groupedTables(r),
    r.ladders ? ladderCard(r.ladders) : null,
    chartCard(`Trade log (${r.trades.length} trades${r.trades.length > 400 ? ", latest 400 shown" : ""})`, "Hover an exit reason for each leg's prices",
      el("div", { class: "table-wrap bt-log" }, el("table", { class: "compact" },
        table(["Date", "Day", "Entry", "Exit", "Exit reason", r.instrument === "equity" ? "Qty" : "Lot",
          r.instrument === "equity" ? "Capital" : "Margin (est.)", "P&L", "Return"], trades, "No trades.")))),
  ]);
}

/* The strategies side by side - every column sorts (best first), a name opens that strategy. */
const BT_COMPARE = [["total_pnl", "P&L"], ["win_rate", "Win %"], ["days_traded", "Days"], ["max_drawdown", "Max drawdown"],
  ["return_to_mdd", "Return / MDD"], ["profit_factor", "Profit factor"], ["expectancy", "Expectancy"], ["margin", "Margin (est.)"]];

function btCompareTable(results, table_) {
  const tone = (v) => (v > 0 ? "up" : v < 0 ? "down" : "");
  const sort = table_.sort || { key: "total_pnl", desc: true };
  // A smaller drawdown is better: "best first" puts it first.
  const value = (s) => { const v = s.result[sort.key]; return v === null || v === undefined ? -Infinity : sort.key === "max_drawdown" ? -v : v; };
  const ordered = [...results.strategies].sort((a, b) => (sort.desc ? value(b) - value(a) : value(a) - value(b)));
  const rows = (table_.all ? ordered : ordered.slice(0, 100)).map((s) => {
    const r = s.result;
    const number = table_.place && table_.place.has(s.id) ? `#S-${table_.place.get(s.id) + 1}` : "";
    return [cell(number, "hint"),
      el("td", {}, table_.onOpen ? el("button", { class: "linklike", type: "button", text: s.name, title: "Show this strategy's results",
        onclick: () => table_.onOpen(s.id) }) : s.name),
      el("td", { class: `num ${tone(r.total_pnl)}`, text: rupees(r.total_pnl) }), cell(`${r.win_rate ?? "—"}%`, "num"), cell(r.days_traded, "num"),
      cell(rupees(-r.max_drawdown), "num down"), cell(r.return_to_mdd === null || r.return_to_mdd === undefined ? "—" : Charts.fmt(r.return_to_mdd, 2), "num"),
      cell(r.profit_factor === null || r.profit_factor === undefined ? "—" : Charts.fmt(r.profit_factor, 2), "num"),
      el("td", { class: `num ${tone(r.expectancy)}`, text: rupees(r.expectancy) }), cell(rupees(r.margin), "num")];
  });
  const head = el("tr", {}, [el("th", { text: "#" }), el("th", { text: "Strategy" }), ...BT_COMPARE.map(([key, label]) => el("th", { class: "num" },
    table_.onSort ? el("button", { class: `linklike bt-sort${sort.key === key ? " on" : ""}`, type: "button", title: "Sort by this (again: the other way)",
      text: `${label}${sort.key === key ? (sort.desc ? " ▼" : " ▲") : ""}`, onclick: () => table_.onSort(key) }) : label))]);
  const more = !table_.all && ordered.length > 100;
  return chartCard(`Strategies compared (${results.strategies.length})`, more ? "The best 100 by the column sorted on" : "Sorted best first by the column chosen", el("div", {}, [
    el("div", { class: "table-wrap bt-compare" }, el("table", { class: "compact" }, [el("thead", {}, head), el("tbody", {}, rows.map((r) => el("tr", {}, r)))])),
    more ? el("button", { class: "btn-small", type: "button", text: `Show all ${ordered.length}`, onclick: table_.onAll }) : null,
  ]));
}

/* A big run's strategy: its figures, months, years and weekdays came with the run - its trades and
 * curve stay on the server until asked for (GET /api/backtest/job/{job}/strategy/{n}). */
function btLeanResults(bt, item, unit, renderPage) {
  const r = item.result;
  const index = item.index ?? (bt.order || []).indexOf(item.id);
  const load = async () => {
    bt.detailLoading = item.id;
    renderPage();
    try {
      const got = await getJson(`/api/backtest/job/${bt.lastJob}/strategy/${index}`);
      bt.details = { ...(bt.details || {}), [item.id]: got };
    } catch (error) {
      toast(`Could not load its trades: ${error.message}`);
    }
    bt.detailLoading = null;
    renderPage();
  };
  return el("div", { class: "bt-results" }, [
    figures(r),
    el("div", { class: "row-actions bt-lean" }, [
      el("span", { class: "hint", text: "This run had more than 30 strategies, so each one's trade log and equity curve stay on the server until you open them." }),
      el("button", { class: "btn-small primary", type: "button", disabled: bt.detailLoading === item.id || !bt.lastJob ? "disabled" : null,
        text: bt.detailLoading === item.id ? "Loading…" : "Load its trades and equity curve", onclick: load }),
    ]),
    chartCard("Month by month", unit && unit.pct ? "The trades' % returns added up, per calendar month of entry" : "P&L per calendar month of entry",
      el("div", {}, [unit ? unit.chips : null, monthGrid(r.by_month, Boolean(unit && unit.pct))])),
    groupedTables(r),
  ]);
}

function combinedResults(results, equityBody, equity = false, unit = null, compare = {}) {
  const c = results.combined;
  const tone = (v) => (v > 0 ? "up" : v < 0 ? "down" : "");
  const dayCount = c.days_total ?? c.days.length;
  const days = c.days.slice(0, 400).map((d) => [cell(longDate(d.date)), cell(d.weekday),
    el("td", { class: "hint small", text: d.strategies ? d.strategies.map((s) => `${s.name} ${rupees(s.pnl)}`).join(" · ")
      : `${d.traded ?? ""} strateg${d.traded === 1 ? "y" : "ies"} traded` }),
    el("td", { class: `num ${tone(d.pnl)}`, text: rupees(d.pnl) })]);
  const inside = results.strategies.map((s) => s.result && s.result.inside_minute).filter((x) => x && x.minutes);
  const both = inside.length ? {
    minutes: inside.reduce((n, x) => n + x.minutes, 0), trades: inside.reduce((n, x) => n + x.trades, 0),
    worst: (c.total_pnl || 0) + inside.reduce((n, x) => n + x.worst_case_pnl - x.pnl, 0),
    best: (c.total_pnl || 0) + inside.reduce((n, x) => n + x.best_case_pnl - x.pnl, 0) } : null;
  return el("div", { class: "bt-results" }, [
    figures(c, [], equity),
    both ? el("p", { class: "hint", text: `Stop-loss and target in the same minute: ${both.minutes} minutes in ${both.trades} trades across ${inside.length} strateg${inside.length === 1 ? "y" : "ies"}. The basket had every one been the stop-loss (worst case): ${rupees(both.worst)} · the target (best case): ${rupees(both.best)}. Each strategy's view lists them.` }) : null,
    el("p", { class: "hint", text: `The basket: every chosen strategy over the same dates, their P&L added day by day. ${equity ? "Capital" : "Margin"} is the sum of the strategies' ${equity ? "figures" : "estimates"}.` }),
    btCompareTable(results, compare),
    chartCard("Equity curve", "The basket's cumulative P&L", equityBody),
    chartCard("Month by month", unit && unit.pct ? `% of the basket's ${equity ? "capital" : "margin"}` : "",
      el("div", {}, [unit ? unit.chips : null, monthGrid(c.by_month, Boolean(unit && unit.pct))])),
    groupedTables(c),
    chartCard(`Days (${dayCount}${dayCount > 400 ? ", latest 400 shown" : ""})`, "",
      el("div", { class: "table-wrap bt-log" }, el("table", { class: "compact" }, table(["Date", "Day", "Strategies", "P&L"], days, "No days.")))),
  ]);
}

function exportCsv(bt) {
  const r = bt.results;
  const lines = [];
  const lean = r.strategies.some((s) => s.result.lean);
  const opened = (s) => (s.result.lean ? ((bt.details || {})[s.id] || null) : s);
  if (bt.view === "combined" && lean) {
    // A big run: its strategies side by side (each one's trades: open it, then CSV).
    lines.push(["strategy", ...BT_COMPARE.map(([key]) => key), "wins", "losses"].join(","));
    for (const s of r.strategies) lines.push([`"${String(s.name).replace(/"/g, "'")}"`, ...BT_COMPARE.map(([key]) => s.result[key] ?? ""), s.result.wins, s.result.losses].join(","));
  } else if (bt.view !== "combined" && !opened(r.strategies.find((x) => x.id === bt.view))) {
    toast("Load its trades first (the button above), then CSV.");
    return;
  } else if (bt.view === "combined") {
    lines.push(["date", "weekday", "pnl", ...r.strategies.map((s) => `"${s.name}"`)].join(","));
    for (const d of [...r.combined.days].reverse()) {
      lines.push([d.date, d.weekday, d.pnl, ...r.strategies.map((s) => (d.strategies.find((x) => x.id === s.id) || {}).pnl ?? "")].join(","));
    }
  } else {
    const s = opened(r.strategies.find((x) => x.id === bt.view));
    if (s.result.style === "rules") {
      lines.push(["symbol", "bought", "first_buy", "average_price", "shares", "averaged", "pyramided", "sold", "price", "reason",
        "days_held", "capital", "charges", "pnl", "return_pct", "still_held", "buys"].join(","));
      for (const t of [...s.result.trades].reverse()) {
        const buys = t.fills.map((f) => `${f.date} ${f.kind} ${f.shares}@${f.price}`).join(" | ");
        lines.push([t.symbol, t.entry_date, t.first_fill, t.entry, t.shares, t.averaged, t.pyramided, t.exit_date, t.exit,
          `"${t.exit_reason}"`, t.days_held, t.capital, t.charges ?? 0, t.pnl, t.return_pct ?? "", t.open ? "yes" : "", `"${buys}"`].join(","));
      }
    } else {
      lines.push(["date", "weekday", "entry", "exit_date", "exit", "exit_reason", "lot", "points", "charges", "pnl", "return_pct", "slippage", "margin_est", "legs"].join(","));
      for (const t of [...s.result.trades].reverse()) {
        const legs = t.legs.filter((l) => l.entry !== null)
          .map((l) => `${l.label || ""} ${l.side}${s.result.instrument && s.result.instrument !== "option" ? "" : ` ${l.strike} ${l.option_type}`} ${l.entry_time} ${l.entry}->${l.exit_time} ${l.exit} (${l.reason})`).join(" | ");
        lines.push([t.date, t.weekday, t.entry_time, t.exit_date || t.date, t.exit_time, `"${t.exit_reason}"`, t.lot, t.points, t.charges ?? 0, t.pnl,
          t.return_pct ?? "", t.slippage, t.margin ?? "", `"${legs}"`].join(","));
      }
    }
  }
  const link = el("a", { href: URL.createObjectURL(new Blob([lines.join("\n")], { type: "text/csv" })),
    download: `backtest-${bt.view === "combined" ? "basket" : bt.view}-${bt.from}-${bt.to}.csv` });
  document.body.append(link);
  link.click();
  link.remove();
}

/* The run as an Excel workbook laid out like StockMock's: settings, the day-by-day basket,
 * each strategy's settings, figures and trades with every leg (made on the server). */
async function exportExcel(bt) {
  const basket = btBasket(bt);
  const ran = new Set(bt.results.strategies.map((s) => s.id));
  const first = (bt.results.strategies[0] || {}).result || {};
  const body = { basket: basket ? basket.name : "", kind: bt.kind, start: first.start || bt.from, end: first.end || bt.to,
    settings: bt.settings, strategies: (basket ? basket.strategies : []).filter((s) => ran.has(s.id)), results: bt.results };
  try {
    const response = await fetch("/api/backtest/excel", { method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body) });
    if (!response.ok) throw new Error((await response.json().catch(() => ({}))).detail || `HTTP ${response.status}`);
    const link = el("a", { href: URL.createObjectURL(await response.blob()),
      download: `backtest-${(body.basket || "basket").replace(/[^\w-]+/g, "_")}-${body.start}-${body.end}.xlsx` });
    document.body.append(link);
    link.click();
    link.remove();
  } catch (error) {
    toast(`Could not export: ${error.message}`);
  }
}

function exportPdf() {
  document.body.classList.add("print-backtest");
  const done = () => { document.body.classList.remove("print-backtest"); window.removeEventListener("afterprint", done); };
  window.addEventListener("afterprint", done);
  window.print();
  setTimeout(done, 1000);
}

/* --- the page ---------------------------------------------------------------------------- */

let btRefilterTimer = null;
function btRefilter(renderPage) {
  clearTimeout(btRefilterTimer);
  btRefilterTimer = setTimeout(renderPage, 200);
}

/* --- Bulk Edit (StockMock's, and more): the ticked strategies at once - Options and Crude -----------------
 * The index; adding or removing the associated hedges; for calls and puts apart: stop-loss, target,
 * Wait & Trade and the strike (ATM, OTM, ITM, closest premium); the entry, exit and range times. With
 * "Apply to journey legs" the journeys' legs change too (a journey's next legs, a Smart Journey's legs). */

const BT_BULK = [
  ["index", "⇄", "Change Index", "Change Index for all selected strategies"],
  ["hedge_add", "🛡", "Add Associated Hedge", "Add a closest-premium (or %, or strikes-away) hedge to every SELL-only strategy"],
  ["hedge_remove", "⊗", "Remove Associated Hedge", "Remove hedge legs from selected strategies"],
  ["sl", "SL", "Stop-loss", "A stop-loss for the CE legs and one for the PE legs"],
  ["tp", "TG", "Target", "A target for the CE legs and one for the PE legs"],
  ["wait", "W&T", "Wait & Trade", "Wait & Trade for the CE legs and for the PE legs"],
  ["strike", "⌖", "Strike: ATM / OTM / ITM / closest premium", "The strike rule of the CE legs and of the PE legs"],
  ["times", "⏱", "Entry, exit and range times", "Entry time, exit time, range breakout start and end"],
];

/* Every journey leg under a leg: a journey's next legs (after SL / after target, as deep as they go)
 * and a Smart Journey's legs. */
function btJourneyLegsOf(leg) {
  const out = [];
  const walk = (node, depth) => {
    if (!node || depth > 8) return;
    for (const key of ["on_sl", "on_tp"]) {
      const rule = node[key];
      if (rule && rule.action === "next_leg" && rule.leg) { out.push(rule.leg); walk(rule.leg, depth + 1); }
    }
  };
  walk(leg, 0);
  for (const j of leg.journey_legs || []) out.push(j);
  return out;
}

/* The legs a bulk edit changes: [leg, is a journey leg]. */
function btBulkLegs(s, journey) {
  const out = [];
  for (const leg of s.legs || []) {
    out.push([leg, false]);
    if (journey) for (const j of btJourneyLegsOf(leg)) out.push([j, true]);
  }
  return out;
}

function btBulkCount(counts) {
  const types = [counts.CE ? `${counts.CE} CE` : "", counts.PE ? `${counts.PE} PE` : ""].filter(Boolean);
  if (!types.length) return "no legs";
  const total = (counts.CE || 0) + (counts.PE || 0);
  return `${types.join(" and ")} leg${total === 1 ? "" : "s"}`
    + (counts.journey ? ` (${counts.journey} of them journey leg${counts.journey === 1 ? "" : "s"})` : "");
}

function openBulkEdit(bt, chosen, renderPage) {
  const dialog = el("dialog", { class: "dialog bt-bulkedit" });
  const body = el("div", {});
  const info = BT_KIND_INFO[bt.kind === "crude" ? "crude" : "options"];
  const f = {
    open: null, journey: false, done: {},
    index: (chosen.find((s) => !btOwnPrice(s)) || {}).underlying || info.underlyings[0][0],
    hedge: { mode: "premium", premium: 5, match: "near", pct: 2.5, strikes: 6 },
    sl: { CE: "", PE: "", CE_kind: "pct", PE_kind: "pct" },
    tp: { CE: "", PE: "", CE_kind: "pct", PE_kind: "pct" },
    wait: { CE: "", PE: "", CE_kind: "pct", PE_kind: "pct" },
    strike: { CE: "keep", PE: "keep", CE_n: 1, PE_n: 1, CE_value: 100, PE_value: 100, CE_match: "near", PE_match: "near" },
    times: { entry: "", exit: "", start: "", end: "", turn_on: false },
  };
  // The ticked strategies as the basket holds them now (a refused change puts copies back).
  const ids = new Set(chosen.map((s) => s.id));
  const picked = () => btBasket(bt).strategies.filter((s) => ids.has(s.id));
  const optionsOf = () => picked().filter((s) => !btOwnPrice(s));
  const own = chosen.filter((s) => btOwnPrice(s)).length;
  const ownNote = own ? ` (${own} futures strateg${own === 1 ? "y" : "ies"} - their own price, no CE / PE - left as they are)` : "";

  // Each change goes to the ticked strategies, is tidied and saved; one that fails or is refused
  // puts them back as they were.
  const apply = async (key, change) => {
    const basket = btBasket(bt);
    const before = JSON.parse(JSON.stringify(basket.strategies));
    const putBack = () => basket.strategies.splice(0, basket.strategies.length, ...before);
    let text;
    try {
      text = change();
    } catch (error) {
      putBack();
      f.done[key] = { warn: true, text: `${error.message} Nothing changed.` };
      draw();
      return;
    }
    for (const s of picked()) if (!btOwnPrice(s)) btTidyJourneys(s);
    if (await btSaveBasket(bt, { strategies: basket.strategies })) {
      f.done[key] = { text: `✓ ${text}` };
    } else {
      putBack();
      f.done[key] = { warn: true, text: "Not saved - nothing changed (see the message)." };
    }
    draw();
  };

  const changes = {
    index: () => {
      const options = optionsOf();
      let moved = 0;
      for (const s of options) {
        if (s.underlying === f.index) continue;
        s.underlying = f.index;
        // SENSEX has no monthly history stored: its weekly, and no leg in a monthly expiry.
        if (f.index === "SENSEX") {
          if (s.series === "MONTH") s.series = "WEEK";
          for (const [leg] of btBulkLegs(s, true)) if (leg.expiry === "MONTH") leg.expiry = "";
        }
        moved += 1;
      }
      return `${moved} strateg${moved === 1 ? "y" : "ies"} now on ${f.index}${moved < options.length ? ` (${options.length - moved} were already)` : ""}${ownNote}.`;
    },
    hedge_add: () => {
      const h = f.hedge;
      const options = optionsOf();
      let strategies = 0;
      let legs = 0;
      for (const s of options) {
        if (!(s.legs || []).every((leg) => leg.side === "SELL")) continue;
        s.hedge = true;
        strategies += 1;
        for (const [leg] of btBulkLegs(s, f.journey)) {
          if (leg.side !== "SELL") continue;
          const up = leg.option_type === "CE";   // a sold call is hedged above, a sold put below
          leg.hedge = h.mode === "premium"
            ? { side: "BUY", lots: leg.lots || 1, strike_mode: "premium", offset: 0, strike_value: Number(h.premium), strike_match: h.match }
            : h.mode === "pct"
              ? { side: "BUY", lots: leg.lots || 1, strike_mode: "atm_pct", offset: 0, strike_value: (up ? 1 : -1) * Math.abs(Number(h.pct)), strike_match: "near" }
              : { side: "BUY", lots: leg.lots || 1, strike_mode: "offset", offset: (up ? 1 : -1) * Math.abs(Math.round(Number(h.strikes))), strike_value: null, strike_match: "near" };
          legs += 1;
        }
      }
      const skipped = options.length - strategies;
      return `Hedged ${legs} SELL leg${legs === 1 ? "" : "s"} in ${strategies} strateg${strategies === 1 ? "y" : "ies"}`
        + (skipped ? `; ${skipped} with a BUY leg left as they are (SELL-only strategies get the hedge)` : "") + `${ownNote}.`;
    },
    hedge_remove: () => {
      const options = optionsOf();
      let legs = 0;
      for (const s of options) {
        s.hedge = false;
        for (const [leg] of btBulkLegs(s, true)) if (leg.hedge) { delete leg.hedge; legs += 1; }
      }
      return `Removed ${legs} hedge${legs === 1 ? "" : "s"}; Associated hedge is off in ${options.length} strateg${options.length === 1 ? "y" : "ies"}${ownNote}.`;
    },
    // Stop-loss, target and Wait & Trade: empty keeps a leg's own; 0 removes it.
    sl: () => btBulkLevels(optionsOf(), f.sl, f.journey, "sl", "stop-loss", ownNote),
    tp: () => btBulkLevels(optionsOf(), f.tp, f.journey, "target", "target", ownNote),
    wait: () => btBulkLevels(optionsOf(), f.wait, f.journey, "wait", "Wait & Trade", ownNote),
    strike: () => {
      const st = f.strike;
      if (st.CE === "keep" && st.PE === "keep") throw new Error("Choose a strike for the CE legs, the PE legs or both.");
      const options = optionsOf();
      const counts = { CE: 0, PE: 0, journey: 0 };
      const side = BT_KIND_INFO[bt.kind === "crude" ? "crude" : "options"].side;
      for (const s of options) {
        for (const [leg, journey] of btBulkLegs(s, f.journey)) {
          const type = leg.option_type === "PE" ? "PE" : "CE";
          const mode = st[type];
          if (mode === "keep") continue;
          if (mode === "premium") {
            Object.assign(leg, { strike_mode: "premium", strike_value: Number(st[`${type}_value`]), strike_match: st[`${type}_match`], offset: 0 });
          } else {
            const n = mode === "atm" ? 0 : Math.max(1, Math.min(side, Math.round(Number(st[`${type}_n`]) || 1)));
            // OTM: a call above the ATM, a put below it; ITM the other way.
            const sign = (mode === "otm") === (type === "CE") ? 1 : -1;
            Object.assign(leg, { strike_mode: "offset", offset: mode === "atm" ? 0 : sign * n, strike_value: null });
          }
          counts[type] += 1;
          if (journey) counts.journey += 1;
        }
      }
      return `Strike changed on ${btBulkCount(counts)} in ${options.length} strateg${options.length === 1 ? "y" : "ies"}${ownNote}.`;
    },
    times: () => {
      const t = f.times;
      if (!t.entry && !t.exit && !t.start && !t.end) throw new Error("Set at least one time.");
      const changed = [];
      const refused = [];
      for (const s of picked()) {
        const k = BT_KIND_INFO[btKindOf(s)];
        const intraday = (s.trade_type || "intraday") === "intraday";
        const entry = t.entry && !s.breakout ? t.entry : s.entry;
        const exit = t.exit || s.exit;
        let breakout = s.breakout ? { ...s.breakout } : null;
        if ((t.start || t.end) && (breakout || t.turn_on)) {
          breakout = { on: "premium", start: k.opens, end: s.entry, ...(breakout || {}), ...(t.start ? { start: t.start } : {}), ...(t.end ? { end: t.end } : {}) };
        }
        const inHours = (x) => x >= k.opens && x <= k.closes;
        const why = !inHours(entry) || !inHours(exit) ? `times outside ${k.opens}-${k.closes}`
          : breakout && !(breakout.start < breakout.end) ? "the range ends before it starts"
          : breakout && intraday && !(breakout.end < exit) ? "the exit is not after the range end"
          : !breakout && intraday && !(entry < exit) ? "the exit is not after the entry" : null;
        if (why) { refused.push(`${s.name} (${why})`); continue; }
        s.entry = entry;
        s.exit = exit;
        if (breakout) s.breakout = breakout;
        changed.push(s);
      }
      const names = `${refused.slice(0, 5).join("; ")}${refused.length > 5 ? ` and ${refused.length - 5} more` : ""}`;
      if (!changed.length) throw new Error(`No strategy could take these times: ${names}.`);
      return `Times changed in ${changed.length} strateg${changed.length === 1 ? "y" : "ies"}`
        + (refused.length ? `; left as they were: ${refused.slice(0, 5).join("; ")}${refused.length > 5 ? ` and ${refused.length - 5} more` : ""}` : "") + ".";
    },
  };

  const unit = (box, type) => btSelect(box[`${type}_kind`], [["pct", "%"], ["points", "pts"]], (v) => { box[`${type}_kind`] = v; }, `${type} unit`);
  const levelRows = (box, label) => ["CE", "PE"].map((type) => el("div", { class: "bt-bulk-row" }, [
    el("span", { class: `bt-bulk-type ${type.toLowerCase()}`, text: `${type} legs` }),
    el("input", { class: "text-input bt-num", type: "number", min: "0", step: "any", value: box[type], placeholder: "keep",
      "aria-label": `${label} for the ${type} legs`, onchange: (event) => { box[type] = event.target.value; } }),
    unit(box, type),
  ]));
  const strikeRow = (type) => {
    const st = f.strike;
    const mode = st[type];
    return el("div", { class: "bt-bulk-row" }, [
      el("span", { class: `bt-bulk-type ${type.toLowerCase()}`, text: `${type} legs` }),
      btSelect(mode, [["keep", "Keep as they are"], ["atm", "ATM"], ["otm", "OTM"], ["itm", "ITM"], ["premium", "Closest premium"]],
        (v) => { st[type] = v; draw(); }, `${type} strike`),
      mode === "otm" || mode === "itm" ? el("input", { class: "text-input bt-num", type: "number", min: "1", max: String(info.side), step: "1",
        value: st[`${type}_n`], "aria-label": `${type} strikes away`, onchange: (event) => { st[`${type}_n`] = event.target.value; } }) : null,
      mode === "otm" || mode === "itm" ? el("span", { class: "hint", text: `strike${Number(st[`${type}_n`]) === 1 ? "" : "s"} ${mode === "otm" ? (type === "CE" ? "above" : "below") : (type === "CE" ? "below" : "above")} the ATM` }) : null,
      mode === "premium" ? btSelect(st[`${type}_match`], [["near", "≈ closest to"], ["gte", "≥ at or above"], ["lte", "≤ at or below"]],
        (v) => { st[`${type}_match`] = v; }, `${type} premium match`) : null,
      mode === "premium" ? el("span", { class: "bt-rupee" }, [el("span", { text: "₹" }), el("input", { class: "text-input bt-num", type: "number", min: "0.05", step: "any",
        value: st[`${type}_value`], "aria-label": `${type} premium`, onchange: (event) => { st[`${type}_value`] = event.target.value; } })]) : null,
    ]);
  };
  const time = (key, label) => el("label", { class: "bt-field" }, [label, el("input", { class: "text-input", type: "time", step: "60",
    value: f.times[key], min: info.opens, max: info.closes, onchange: (event) => { f.times[key] = event.target.value; } })]);

  const forms = {
    index: () => [el("div", { class: "bt-bulk-row" }, [el("span", { class: "hint", text: "Move them to" }),
      btSelect(f.index, info.underlyings, (v) => { f.index = v; }, "Index")]),
      el("p", { class: "hint small", text: "Their legs, times and strike rules stay; moved to SENSEX, a monthly strategy (or leg) takes the weekly - SENSEX's monthly prices are not stored." })],
    hedge_add: () => [
      el("div", { class: "bt-bulk-row" }, [el("span", { class: "hint", text: "Hedge each SELL leg with a BUY of" }),
        btSelect(f.hedge.mode, [["premium", "the closest premium"], ["pct", "a % away from its strike"], ["strikes", "strikes away from the ATM"]],
          (v) => { f.hedge.mode = v; draw(); }, "Hedge strike")]),
      el("div", { class: "bt-bulk-row" }, f.hedge.mode === "premium"
        ? [btSelect(f.hedge.match, [["near", "≈ closest to"], ["gte", "≥ at or above"], ["lte", "≤ at or below"]], (v) => { f.hedge.match = v; }, "Premium match"),
          el("span", { class: "bt-rupee" }, [el("span", { text: "₹" }), el("input", { class: "text-input bt-num", type: "number", min: "0.05", step: "any",
            value: f.hedge.premium, "aria-label": "Hedge premium", onchange: (event) => { f.hedge.premium = event.target.value; } })])]
        : f.hedge.mode === "pct"
          ? [el("input", { class: "text-input bt-num", type: "number", min: "0.1", max: "10", step: "any", value: f.hedge.pct, "aria-label": "Hedge %",
              onchange: (event) => { f.hedge.pct = event.target.value; } }), el("span", { class: "hint", text: "% of the leg's strike - above a sold CE, below a sold PE" })]
          : [el("input", { class: "text-input bt-num", type: "number", min: "1", max: "40", step: "1", value: f.hedge.strikes, "aria-label": "Hedge strikes away",
              onchange: (event) => { f.hedge.strikes = event.target.value; } }), el("span", { class: "hint", text: "strikes from the ATM - above for a CE, below for a PE" })]),
      el("p", { class: "hint small", text: "Same expiry and lots as its leg. Only strategies whose legs are all SELL get the hedge (as StockMock's); Associated hedge is ticked in them." })],
    hedge_remove: () => [el("p", { class: "hint small", text: "Every hedge goes - journey legs' too - and Associated hedge is unticked." })],
    sl: () => [...levelRows(f.sl, "Stop-loss"), el("p", { class: "hint small", text: "Empty: each leg keeps its own. 0: no stop-loss (what followed it - a re-entry, a journey - then has nothing to follow)." })],
    tp: () => [...levelRows(f.tp, "Target"), el("p", { class: "hint small", text: "Empty: each leg keeps its own. 0: no target." })],
    wait: () => [...levelRows(f.wait, "Wait & Trade"), el("p", { class: "hint small", text: "Empty: each leg keeps its own. 0: no Wait & Trade. A SELL waits for its premium to fall, a BUY to rise (or the leg's own direction)." })],
    strike: () => [strikeRow("CE"), strikeRow("PE"), el("p", { class: "hint small", text: `OTM / ITM: strikes from the ATM (at most ${info.side} - what is stored). Closest premium: among the stored strikes.` })],
    times: () => [el("div", { class: "row-actions" }, [time("entry", "Entry time"), time("exit", "Exit time"), time("start", "Range start"), time("end", "Range end")]),
      el("label", { class: "bt-check" }, [el("input", { type: "checkbox", checked: f.times.turn_on ? "checked" : null, onchange: (event) => { f.times.turn_on = event.target.checked; } }),
        "Range times also turn the range breakout on where it is off"]),
      el("p", { class: "hint small", text: "Empty: unchanged. A strategy with a range breakout enters at the break - its entry time is not used. One whose times would not work is left as it was, and named." })],
  };

  const draw = () => {
    body.replaceChildren(
      el("div", { class: "bt-bulk-head" }, [el("h3", { text: `Bulk Edit (${chosen.length} Strateg${chosen.length === 1 ? "y" : "ies"})` }),
        el("button", { class: "bt-x", type: "button", text: "×", "aria-label": "Close", onclick: () => dialog.close() })]),
      el("label", { class: "bt-check bt-bulk-journey", title: "A journey's next legs (after SL / after target) and a Smart Journey's legs change as the strategies' own legs do" }, [
        el("input", { type: "checkbox", checked: f.journey ? "checked" : null, onchange: (event) => { f.journey = event.target.checked; } }),
        "Apply to journey legs too"]),
      ...BT_BULK.filter(([key]) => key !== "index" || info.underlyings.length > 1).map(([key, icon, title, text]) => el("div", { class: `bt-bulk-card${f.open === key ? " open" : ""}` }, [
        el("button", { class: "bt-bulk-title", type: "button", "aria-expanded": f.open === key ? "true" : "false",
          onclick: () => { f.open = f.open === key ? null : key; draw(); } }, [
          el("span", { class: "bt-bulk-icon", text: icon }),
          el("span", { class: "bt-bulk-text" }, [el("strong", { text: title }), el("span", { class: "hint small", text })]),
          el("span", { class: "bt-bulk-chev", text: f.open === key ? "▾" : "›" })]),
        f.open === key ? el("div", { class: "bt-bulk-form" }, [
          ...forms[key](),
          el("div", { class: "row-actions" }, [el("button", { class: "btn primary", type: "button", text: `Apply to ${chosen.length} strateg${chosen.length === 1 ? "y" : "ies"}`,
            onclick: () => apply(key, changes[key]) })]),
        ]) : null,
        f.done[key] ? el("p", { class: f.done[key].warn ? "warn-line" : "hint bt-bulk-done", text: f.done[key].text }) : null,
      ])),
      el("div", { class: "row-actions bt-bulk-foot" }, [el("button", { class: "btn", type: "button", text: "Close", onclick: () => dialog.close() })]),
    );
  };
  draw();
  dialog.append(body);
  dialog.addEventListener("close", () => { dialog.remove(); renderPage(); });
  document.body.append(dialog);
  dialog.showModal();
}

/* Stop-loss, target or Wait & Trade for the CE legs and the PE legs: empty keeps, 0 removes. */
function btBulkLevels(strategies, box, journey, key, label, note) {
  if (box.CE === "" && box.PE === "") throw new Error(`Set a ${label} for the CE legs, the PE legs or both (empty keeps a leg's own).`);
  for (const type of ["CE", "PE"]) {
    if (box[type] !== "" && !(Number.isFinite(Number(box[type])) && Number(box[type]) >= 0)) throw new Error(`The ${type} ${label} is a number, 0 or more.`);
  }
  const counts = { CE: 0, PE: 0, journey: 0 };
  let removed = 0;
  for (const s of strategies) {
    for (const [leg, isJourney] of btBulkLegs(s, journey)) {
      const type = leg.option_type === "PE" ? "PE" : "CE";
      const value = box[type];
      if (value === "" || value === null || value === undefined) continue;
      const number = Number(value);
      if (!Number.isFinite(number) || number < 0) throw new Error(`The ${type} ${label} is a number, 0 or more.`);
      if (number === 0) {
        leg[key] = "";
        // What followed a stop-loss or target now has nothing to follow.
        if (key === "sl" && leg.on_sl && leg.on_sl.action !== "stop") { leg.on_sl = { action: "stop" }; removed += 1; }
        if (key === "target" && leg.on_tp && leg.on_tp.action !== "stop") { leg.on_tp = { action: "stop" }; removed += 1; }
        if (key === "sl" && leg.trail) leg.trail = { kind: "off" };
      } else {
        leg[key] = number;
        leg[`${key}_kind`] = box[`${type}_kind`];
        if (key === "wait") leg.wait_dir = leg.wait_dir || (leg.side === "SELL" ? "down" : "up");
      }
      counts[type] += 1;
      if (isJourney) counts.journey += 1;
    }
  }
  return `${label[0].toUpperCase()}${label.slice(1)} changed on ${btBulkCount(counts)} in ${strategies.length} strateg${strategies.length === 1 ? "y" : "ies"}`
    + (removed ? `; ${removed} re-entr${removed === 1 ? "y / journey that followed it" : "ies / journeys that followed them"} turned off` : "") + `${note}.`;
}

function strategyRow(bt, s, index, renderPage) {
  const result = bt.resultById ? bt.resultById.get(s.id) : null;
  const running = bt.job && bt.running && bt.running.has(s.id);
  // In a basket run the strategies not yet begun wait their turn.
  const waiting = running && bt.order && bt.order.length > 1 && bt.runningNow && !bt.runningNow.has(s.id);
  const status = running
    ? el("span", { class: `bt-status running${waiting ? " waiting" : ""}`, text: waiting ? "Waiting…" : "Running…" })
    : result
      ? el("button", { class: `bt-status done ${result.result.total_pnl >= 0 ? "up" : "down"}`, type: "button",
          title: "Show this strategy's results", onclick: () => { bt.view = s.id; renderPage(); } },
          ["✓ ", rupees(result.result.total_pnl)])
      : el("button", { class: "bt-status run", type: "button", text: "RUN", title: "Run this strategy alone",
          onclick: () => btRun(bt, [s], renderPage) });
  const save = () => btSaveBasket(bt, { strategies: btBasket(bt).strategies });
  const equity = btOwnPrice(s);
  const ruled = btIsRules(s) ? btRulesOf(s) : null;
  const chips = ruled
    ? [el("span", { class: "hint", text: `sell: ${btExitShort(ruled)}` })]
    : btByDay(s)
    ? [el("span", { class: "hint", text: s.hold_unit === "month" ? "every month" : "every year" })]
    : s.day_mode === "dte" && !equity
    ? BT_DTES.map((d) => el("button", { class: `chip${(s.dte || []).includes(d) ? " on" : ""}`, type: "button", text: `${d} DTE`,
        title: d === 0 ? "The expiry day" : `${d} trading day${d === 1 ? "" : "s"} before expiry`,
        onclick: () => { s.dte = (s.dte || []).includes(d) ? s.dte.filter((x) => x !== d) : [...(s.dte || []), d]; save(); renderPage(); } }))
    : BT_WEEKDAYS.map(([d, text]) => el("button", { class: `chip${(s.weekdays || []).includes(d) ? " on" : ""}`, type: "button", text,
        onclick: () => { s.weekdays = (s.weekdays || []).includes(d) ? s.weekdays.filter((x) => x !== d) : [...(s.weekdays || []), d].sort(); save(); renderPage(); } }));
  const window_ = ruled ? (ruled.entry || []).map(btRuleShort).join(" & ") || "no buy rule"
    : btByDay(s) ? "open → close"
    : s.breakout
      ? `RBO${s.breakout.on === "underlying" ? " index" : ""} ${s.breakout.start}–${s.breakout.end} · till ${s.exit}`
      : `${s.entry} - ${s.exit}`;
  const [holdText, holdTitle] = ruled ? ["RULES", "Bought and sold by rules on daily prices (✎ to see them)"] : btHoldPill(s);
  const noun = (BT_EQUITY_DEFAULTS[bt.kind] || [])[2] || "symbol";
  return el("div", { class: `bt-row${bt.view === s.id ? " viewing" : ""}` }, [
    el("input", { type: "checkbox", "aria-label": "Select", checked: bt.selected.has(s.id) ? "checked" : null,
      onchange: (event) => { if (event.target.checked) bt.selected.add(s.id); else bt.selected.delete(s.id); renderPage(); } }),
    status,
    el("span", { class: "bt-tag", text: `#S-${index + 1}` }),
    el("span", { class: "bt-name", title: s.name, text: s.name }),
    el("span", { class: "bt-pill", text: window_ }),
    el("span", { class: `bt-pill${holdText === "INTRA" ? "" : " bt-pill-carry"}`, title: holdTitle, text: holdText }),
    ruled ? el("span", { class: "bt-pill", title: ruled.pick === "list" ? (ruled.symbols || []).join(", ") : "",
      text: `${ruled.pick === "list" ? `${(ruled.symbols || []).length} ${noun}s` : s.underlying} · ${ruled.size_kind === "qty"
        ? `${ruled.size} sh` : `₹${Charts.fmt(Number(ruled.size) || 0, 0)}`} a buy` })
    : el("span", { class: "bt-pill", text: btKindOf(s) === "equity" ? `${s.underlying} × ${s.quantity || 1}`
      : btKindOf(s) === "future" ? `${s.underlying} FUT` : `${s.underlying} ${s.series === "WEEK" ? "W" : "M"}${s.hedge ? " · hedged" : ""}` }),
    el("label", { class: "bt-mini", title: "Multiplier: every leg's lots × this" }, [
      el("input", { class: "text-input", type: "number", min: "1", max: "50", value: s.multiplier || 1,
        onchange: (event) => { s.multiplier = Math.max(1, Math.min(50, Number(event.target.value) || 1)); save(); } }), "x"]),
    el("label", { class: "bt-mini", title: `Slippage % for this strategy (empty: the settings' ${bt.settings.slippage_pct}%)` }, [
      el("span", { class: "bt-mini-label", text: "Slip %" }),
      el("input", { class: "text-input", type: "number", min: "0", max: "5", step: "0.05", value: s.slippage_pct ?? "",
        placeholder: String(bt.settings.slippage_pct), onchange: (event) => { s.slippage_pct = event.target.value === "" ? null : Number(event.target.value); save(); } })]),
    ruled ? el("span", { class: "hint", text: "Daily" }) : equity ? el("span", { class: "hint", text: "Days" }) : btSelect(s.day_mode || "day", [["day", "Day"], ["dte", "DTE"]], (v) => { s.day_mode = v; save(); renderPage(); }, "Day or DTE"),
    el("div", { class: "chips bt-days" }, chips),
    el("div", { class: "bt-icons" }, [
      el("button", { class: "btn-small", type: "button", text: "✎", title: "Edit", onclick: () => openStrategyEditor(bt, s, renderPage) }),
      el("button", { class: "btn-small", type: "button", text: "⧉", title: "Copy", onclick: async () => {
        const copy = { ...JSON.parse(JSON.stringify(s)), id: btNewStrategy().id, name: `${s.name} (copy)` };
        const list = [...btBasket(bt).strategies];
        list.splice(index + 1, 0, copy);
        bt.selected.add(copy.id);
        await btSaveBasket(bt, { strategies: list });
        renderPage();
      } }),
      el("button", { class: "btn-small", type: "button", text: "🗑", title: "Delete", onclick: async () => {
        if (!window.confirm(`Delete "${s.name}"?`)) return;
        bt.selected.delete(s.id);
        await btSaveBasket(bt, { strategies: btBasket(bt).strategies.filter((x) => x.id !== s.id) });
        renderPage();
      } }),
    ]),
  ]);
}

const BT_KINDS = [["options", "Options Backtest"], ["etf", "ETF Backtest"], ["stocks", "Stocks Backtest"], ["crude", "Crude Backtest"]];
const BT_KIND_RENDERERS = {
  options: () => renderBasketBacktest("options"),
  etf: () => renderBasketBacktest("etf"),
  stocks: () => renderBasketBacktest("stocks"),
  crude: () => renderBasketBacktest("crude"),
};

/* Built once; each sub-tab keeps its own box. */
function backtestShell() {
  const body = document.getElementById("body-backtest");
  if (!body) return null;
  let shell = body.querySelector(".bt-shell");
  if (!shell) {
    shell = el("div", { class: "bt-shell" }, [
      el("div", { class: "subtabs market-views", id: "bt-kinds", role: "tablist" }),
      ...BT_KINDS.map(([id]) => el("div", { class: "section-body bt-kind", id: `bt-view-${id}`, "data-kind": id, hidden: "hidden" })),
    ]);
    body.replaceChildren(shell);
    body.dataset.drawn = "1";
  }
  return shell;
}

async function renderBacktestSection() {
  if (!backtestShell()) return;
  state.btKind = state.btKind || "options";
  const bar = document.getElementById("bt-kinds");
  if (bar.dataset.active !== state.btKind || !bar.childElementCount) {
    bar.dataset.active = state.btKind;
    bar.replaceChildren(...BT_KINDS.map(([id, title]) => el("button", {
      class: `subtab${id === state.btKind ? " on" : ""}`, type: "button", role: "tab",
      "aria-selected": id === state.btKind ? "true" : "false",
      onclick: () => { state.btKind = id; renderBacktestSection().catch(() => {}); },
    }, title)));
  }
  for (const view of document.querySelectorAll("#body-backtest .bt-kind")) view.hidden = view.dataset.kind !== state.btKind;
  await BT_KIND_RENDERERS[state.btKind]();
}

/* --- the ETF / stock chart: candles from the stored Dhan prices, a backtest day's trades on it --- */

const BT_CHART_INTERVALS = [["1m", "1 min", 1], ["5m", "5 min", 1], ["15m", "15 min", 5], ["1h", "1 hour", 20], ["1d", "1 day", 365]];
const BT_CHART_SPANS = { intraday: [[1, "1 day"], [2, "2 days"], [5, "5 days"], [10, "10 days"], [20, "20 days"]],
  daily: [[90, "3 months"], [180, "6 months"], [365, "1 year"], [1095, "3 years"], [1825, "5 years"], [3650, "10 years"]] };

function btChartState(bt) {
  if (!bt.chart) {
    const basket = btBasket(bt);
    const first = basket && basket.strategies.find((s) => s.underlying);
    bt.chart = { symbol: first ? first.underlying : (BT_EQUITY_DEFAULTS[bt.kind] || [""])[0], interval: "1d", days: 365, day: "",
      marks: null, data: null, loading: false, error: null };
  }
  return bt.chart;
}

async function btLoadChart(bt, renderPage) {
  const ch = btChartState(bt);
  if (!ch.symbol) return;
  ch.loading = true;
  renderPage();
  try {
    ch.data = await getJson(`/api/backtest/candles?symbol=${encodeURIComponent(ch.symbol)}&interval=${ch.interval}&days=${ch.days}${ch.day ? `&day=${ch.day}` : ""}`);
    ch.error = null;
  } catch (error) {
    ch.data = null;
    ch.error = error.message;
  }
  ch.loading = false;
  renderPage();
}

function btShowTrade(bt, result, t, renderPage) {
  const ch = btChartState(bt);
  const at = (day, clock) => Math.floor(new Date(`${day}T${clock}:00+05:30`).getTime() / 1000);
  const marks = [];
  for (const leg of t.legs.filter((l) => l.entry !== null)) {
    const entryDay = leg.entry_date || t.date;
    const exitDay = leg.exit_date || t.date;
    marks.push({ ts: at(entryDay, leg.entry_time), price: leg.entry, kind: leg.side === "BUY" ? "buy" : "sell",
      tip: `${leg.label || ""} ${leg.side} ${entryDay !== t.date ? `${entryDay} ` : ""}at ${leg.entry_time}: ${Charts.fmt(leg.entry, 2)}` });
    if (leg.exit_time) marks.push({ ts: at(exitDay, leg.exit_time), price: leg.exit, kind: "exit",
      tip: `${leg.label || ""} exit ${exitDay !== t.date ? `${exitDay} ` : ""}at ${leg.exit_time}: ${Charts.fmt(leg.exit, 2)} (${leg.reason})` });
  }
  const last = t.exit_date || t.date;
  const span = Math.round((new Date(`${last}T00:00:00`) - new Date(`${t.date}T00:00:00`)) / 86400000);
  const sessions = t.sessions || 1;
  const view = result.by_day ? { interval: "1d", days: Math.min(3650, span + 30) }
    : sessions > 20 ? { interval: "1h", days: Math.min(120, sessions + 2) }
    : sessions > 5 ? { interval: "15m", days: sessions } : { interval: "5m", days: sessions };
  Object.assign(ch, { symbol: result.underlying, ...view, day: last, marks, markedDay: last,
    markLabel: last === t.date ? `The trades of ${longDate(t.date)}` : `The trade of ${longDate(t.date)} → ${longDate(last)}` });
  btLoadChart(bt, renderPage).then(() => setTimeout(() => {
    // After the redraw (the card is rebuilt when its candles arrive).
    const card = document.querySelector(`#bt-view-${bt.kind} .bt-chart`);
    if (card) card.scrollIntoView({ block: "start" });
  }, 60));
}

function btChartCard(bt, renderPage) {
  const ch = btChartState(bt);
  const intraday = ch.interval !== "1d";
  const spans = intraday ? BT_CHART_SPANS.intraday : BT_CHART_SPANS.daily;
  const body = el("div", { class: "chart-body" });
  const controls = el("div", { class: "row-actions" }, [
    el("input", { class: "text-input bt-chart-symbol", value: ch.symbol, maxlength: "25", "aria-label": "Symbol",
      onchange: (event) => { ch.symbol = event.target.value.trim().toUpperCase(); ch.marks = null; btLoadChart(bt, renderPage); } }),
    el("div", { class: "chips" }, BT_CHART_INTERVALS.map(([value, label, days]) => el("button", {
      class: `chip${ch.interval === value ? " on" : ""}`, type: "button", text: label,
      onclick: () => { ch.interval = value; ch.days = days; if (value === "1d") ch.day = ""; btLoadChart(bt, renderPage); } }))),
    btSelect(spans.some(([d]) => d === ch.days) ? ch.days : spans[0][0], spans, (v) => { ch.days = Number(v); btLoadChart(bt, renderPage); }, "Span"),
    intraday ? el("label", { class: "bt-field" }, ["to", el("input", { class: "text-input", type: "date", value: ch.day,
      onchange: (event) => { ch.day = event.target.value; btLoadChart(bt, renderPage); } })]) : null,
  ]);
  const marked = ch.marks && ch.marks.length && ch.day && ch.day === ch.markedDay;
  const bars = (ch.data && ch.data.bars) || [];
  const card = el("div", { class: "bt-chart" }, chartCard(`${ch.symbol || "Chart"} ${intraday ? "· intraday" : "· daily"}`,
    marked ? `${ch.markLabel || `The trades of ${longDate(ch.day)}`}: ▲ buy, ▼ sell, ✕ exit` : "From the stored Dhan prices (fetched the first time if missing)",
    el("div", {}, [
      controls,
      ch.loading ? el("p", { class: "hint", text: "Loading…" }) : null,
      ch.error ? el("p", { class: "warn-line", text: ch.error }) : null,
      ch.data && ch.data.note ? el("p", { class: "hint", text: ch.data.note }) : null,
      body,
    ])));
  card._draw = () => {
    if (!bars.length) return;
    const days = new Set(bars.map((b) => b.date)).size;
    Charts.candles(body, bars, { height: 360,
      label: intraday ? (b) => (days > 1 ? `${b.date.slice(8)}/${b.date.slice(5, 7)} ${b.time}` : b.time) : (b) => Charts.shortDate(b.date),
      marks: marked ? ch.marks : [] });
  };
  return card;
}

async function renderBasketBacktest(kind) {
  const box = document.getElementById(`bt-view-${kind}`);
  if (!box) return;
  const bt = btState(kind);
  const info_ = btInfo(kind);
  const renderPage = () => { state.signatures[box.id] = null; renderBasketBacktest(kind).catch((e) => showViewError(box, e)); };
  // ETF and Stocks: a strategy backtest, a SIP, or the months' and years' returns.
  const modes = info_.equity ? el("div", { class: "chips bt-modes" }, [["strategies", "Strategy backtest"], ["sip", "SIP backtest"],
    ["returns", "Monthly & yearly returns"]].map(([id, text]) => el("button", {
    class: `chip${(bt.mode || "strategies") === id ? " on" : ""}`, type: "button", text,
    onclick: () => { bt.mode = id; renderPage(); } }))) : null;
  if (info_.equity && bt.mode && bt.mode !== "strategies") {
    await renderInvesting(box, bt, kind, modes, renderPage);
    return;
  }
  if (!bt.loaded) await btLoad(bt);
  const basket = btBasket(bt);
  if (!basket) {
    commit(box, [el("p", { class: "info-line", text: "No basket - reload the page." })], ["bt-none"]);
    return;
  }
  const strategies = basket.strategies;
  const chosen = strategies.filter((s) => bt.selected.has(s.id));
  const running = Boolean(bt.job);

  // basket bar
  const basketBar = el("div", { class: "row-actions bt-basketbar" }, [
    el("span", { class: "hint", text: "Basket" }),
    btSelect(basket.id, bt.baskets.map((b) => [b.id, `${b.name} (${b.strategies.length})`]), (v) => {
      bt.basketId = Number(v); bt.selected = new Set(btBasket(bt).strategies.map((s) => s.id)); bt.results = null; btRemember(bt); renderPage();
    }, "Basket"),
    el("button", { class: "btn-small", type: "button", text: "+ New basket", onclick: async () => {
      const name = window.prompt("Name of the new basket", "New basket");
      if (!name) return;
      try {
        const created = await btFetch("POST", "/api/backtest/baskets", { name, kind });
        bt.baskets.push(created); bt.basketId = created.id; bt.selected = new Set(); bt.results = null; btRemember(bt); renderPage();
      } catch (error) { toast(error.message); }
    } }),
    el("button", { class: "btn-small", type: "button", text: "Rename basket", onclick: async () => {
      const name = window.prompt("New name", basket.name);
      if (name) { await btSaveBasket(bt, { name }); renderPage(); }
    } }),
    el("button", { class: "btn-small danger", type: "button", text: "Remove basket", disabled: bt.baskets.length < 2 ? "disabled" : null,
      title: bt.baskets.length < 2 ? "Your only basket stays" : "", onclick: async () => {
        if (!window.confirm(`Remove the basket "${basket.name}" and its ${strategies.length} strategies?`)) return;
        await btFetch("DELETE", `/api/backtest/baskets/${basket.id}`);
        bt.baskets = bt.baskets.filter((b) => b.id !== basket.id); bt.basketId = bt.baskets[0].id;
        bt.selected = new Set(bt.baskets[0].strategies.map((s) => s.id)); bt.results = null; btRemember(bt); renderPage();
      } }),
    el("button", { class: "btn-small", type: "button", text: "Share basket", title: "Download it as a file anyone can import",
      onclick: () => {
        const link = el("a", { href: URL.createObjectURL(new Blob([JSON.stringify({ kind: "backtest-basket", name: basket.name, notes: basket.notes, strategies }, null, 2)], { type: "application/json" })),
          download: `basket-${basket.name.replace(/[^\w-]+/g, "_")}.json` });
        document.body.append(link); link.click(); link.remove();
      } }),
    el("label", { class: "btn-small bt-import", title: "Import a shared basket file" }, ["Import basket",
      el("input", { type: "file", accept: ".json,application/json", onchange: async (event) => {
        const file = event.target.files[0];
        if (!file) return;
        try {
          const data = JSON.parse(await file.text());
          if (!Array.isArray(data.strategies)) throw new Error("not a basket file");
          const list = data.strategies.map((s) => ({ ...btNewStrategy("Imported", null, kind), ...s, style: s.style || "timed", id: btNewStrategy().id }));
          if (list.some((s) => btKindOf(s) !== kind)) throw new Error(`this file holds ${kind === "crude" ? "index" : "crude"} strategies - import it on that sub-tab`);
          const created = await btFetch("POST", "/api/backtest/baskets", { name: `${data.name || "Imported"}`.slice(0, 60), strategies: list, kind });
          if (data.notes) Object.assign(created, await btFetch("PUT", `/api/backtest/baskets/${created.id}`, { notes: String(data.notes) }));
          bt.baskets.push(created); bt.basketId = created.id; bt.selected = new Set(list.map((s) => s.id)); bt.results = null; btRemember(bt); renderPage();
        } catch (error) { toast(`Could not import: ${error.message}`); }
      } })]),
    info_.equity ? null : el("label", { class: "btn-small bt-import", title: "An Excel (.xlsx) or CSV file of strategies in the template - each row a strategy; it becomes a new basket" }, [
      "Import strategies",
      el("input", { type: "file", accept: ".xlsx,.csv,text/csv,application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        onchange: (event) => importTemplate(bt, kind, event.target.files[0], renderPage) })]),
    info_.equity ? null : el("button", { class: "btn-small", type: "button", text: "Export strategies",
      title: "This basket's strategies in the template (Excel) - change them there and import them back", onclick: () => exportTemplate(bt, kind) }),
    info_.equity ? null : el("button", { class: "btn-small", type: "button", text: "Template",
      title: "A .zip: the Excel template with an example of every feature, and BACKTEST_TEMPLATE.md - the guide to every column and value",
      onclick: () => downloadTemplate(kind) }),
    el("button", { class: "btn-small", type: "button", text: bt.showNotes ? "Hide notes" : (basket.notes ? "Notes ✎" : "Add notes"),
      onclick: () => { bt.showNotes = !bt.showNotes; renderPage(); } }),
  ]);
  const notes = bt.showNotes ? el("textarea", { class: "text-input bt-notes", rows: "3", placeholder: "Notes for this basket",
    onchange: (event) => { btSaveBasket(bt, { notes: event.target.value }); } }, basket.notes || "") : null;

  // bulk row: every change applies at once to the ticked strategies (and is saved)
  // The list: hidden or shown, found by name, the first rows drawn (more on asking) in a box that scrolls.
  const filter = (bt.filter || "").trim().toLowerCase();
  const shown = filter ? strategies.filter((s) => String(s.name).toLowerCase().includes(filter)) : strategies;
  const listOpen = bt.listOpen !== false;
  const limit = bt.listLimit || 100;
  const place = new Map(strategies.map((s, i) => [s.id, i]));
  bt.resultById = bt.results ? new Map(bt.results.strategies.map((x) => [x.id, x])) : null;
  const allSelected = shown.length && shown.every((s) => bt.selected.has(s.id));
  const bulk = bt.bulk;
  const applyToSelected = async (change) => {
    if (!chosen.length) { toast("Tick the strategies to change first."); renderPage(); return; }
    for (const s of chosen) change(s);
    await btSaveBasket(bt, { strategies });
    renderPage();
  };
  const applyDays = () => applyToSelected((s) => {
    s.day_mode = info_.equity || btOwnPrice(s) ? "day" : bulk.mode;
    if (s.day_mode === "dte") s.dte = [...bulk.dte]; else s.weekdays = [...bulk.weekdays];
  });
  const bulkRow = el("div", { class: "bt-row bt-bulk" }, [
    el("input", { type: "checkbox", "aria-label": filter ? "Select all shown" : "Select all", checked: allSelected ? "checked" : null,
      title: filter ? "Tick (or untick) the strategies the search shows" : "Tick (or untick) every strategy",
      onchange: (event) => {
        for (const s of shown) { if (event.target.checked) bt.selected.add(s.id); else bt.selected.delete(s.id); }
        renderPage();
      } }),
    el("span", { class: "hint", text: `${chosen.length} of ${strategies.length} ticked - changes here apply to them:` }),
    el("label", { class: "bt-mini", title: "Multiplier for the ticked strategies" }, [el("input", { class: "text-input", type: "number", min: "1", max: "50", value: bulk.multiplier,
      onchange: (event) => {
        bulk.multiplier = Math.max(1, Math.min(50, Number(event.target.value) || 1));
        applyToSelected((s) => { s.multiplier = bulk.multiplier; });
      } }), "x"]),
    el("label", { class: "bt-mini", title: "Slippage % for the ticked strategies (empty: the settings' inbuilt slippage)" }, [
      el("span", { class: "bt-mini-label", text: "Slip %" }),
      el("input", { class: "text-input", type: "number", min: "0", max: "5", step: "0.05", value: bulk.slippage,
        placeholder: String(bt.settings.slippage_pct), onchange: (event) => {
          bulk.slippage = event.target.value;
          applyToSelected((s) => { s.slippage_pct = bulk.slippage === "" ? null : Number(bulk.slippage); });
        } })]),
    info_.equity ? null : btSelect(bulk.mode, [["day", "Day"], ["dte", "DTE"]], (v) => { bulk.mode = v; applyDays(); }, "Day or DTE for the ticked"),
    el("div", { class: "chips bt-days" }, (bulk.mode === "dte" && !info_.equity ? BT_DTES.map((d) => [d, `${d} DTE`]) : BT_WEEKDAYS).map(([d, text]) => {
      const list = bulk.mode === "dte" && !info_.equity ? bulk.dte : bulk.weekdays;
      return el("button", { class: `chip${list.includes(d) ? " on" : ""}`, type: "button", text, onclick: () => {
        const next = (list.includes(d) ? list.filter((x) => x !== d) : [...list, d]).sort((a, b) => a - b);
        if (bulk.mode === "dte" && !info_.equity) bulk.dte = next; else bulk.weekdays = next;
        applyDays();
      } });
    })),
    info_.equity ? null : el("button", { class: "btn-small", type: "button", text: `✎ Bulk edit (${chosen.length})`,
      disabled: chosen.length ? null : "disabled", title: chosen.length ? "Change the ticked strategies at once: index, hedges, CE / PE stop-loss, target, W&T and strikes, times"
        : "Tick the strategies to change first", onclick: () => openBulkEdit(bt, chosen, renderPage) }),
    chosen.length > 1 ? el("button", { class: "btn-small danger", type: "button", text: `🗑 Delete ${chosen.length} ticked`,
      title: "Remove the ticked strategies from this basket", onclick: async () => {
        if (!window.confirm(`Delete the ${chosen.length} ticked strategies from "${basket.name}"?`)) return;
        const gone = new Set(chosen.map((s) => s.id));
        if (await btSaveBasket(bt, { strategies: strategies.filter((s) => !gone.has(s.id)) })) {
          for (const id of gone) bt.selected.delete(id);
        }
        renderPage();
      } }) : null,
  ]);

  // notes on data and settings
  const names = info_.underlyings.map(([u]) => u);
  const coverage = Object.fromEntries(Object.entries(bt.coverage.indices).filter(([index]) => names.includes(index)));
  const missing = Object.entries(coverage).filter(([, c]) => !c.days);
  const info = info_.equity ? el("div", { class: "bt-info" }, [
    el("p", { text: `Rule-based strategies buy and sell one ${kind === "etf" ? "ETF" : "stock"} - or the best of a list - by rules on its daily prices (back to 2010, up to 20 years a run). Timed ones trade by the clock on its 1-minute candles (the last 5 years). Prices are fetched from Dhan (or Upstox) the first time a strategy runs (needs either token) and kept.` }),
    el("p", { text: `Charges (Settings): ${btChargesText(bt.settings, "strategies", ["on", "rule-based"], ["on_timed", "timed"])}. Each buy is set per strategy (× the multiplier). Inbuilt slippage ${bt.settings.slippage_pct}% unless a row sets its own (new ${kind === "etf" ? "ETF" : "stock"} strategies start at 0.05%) · strategy MTM checked ${bt.settings.mtm_on_close ? "on candle close" : "on candle high/low too"}.` }),
    el("button", { class: "btn-small", type: "button", text: "⚙ Change settings", onclick: () => openSettings(bt, renderPage) }),
  ]) : el("div", { class: "bt-info" }, [
    el("p", { text: Object.entries(coverage).map(([index, c]) => `${index} data available ${c.first ? `from ${longDate(c.first)} to ${longDate(c.last)}` : "- none stored yet"}`).join(", ") + "." }),
    ...missing.map(([index, c]) => el("p", { class: "warn-line", text: c.dhan_said
      ? `${index}: Dhan does not give its expired options (${c.dhan_said}), so there is no ${index} history to replay yet.`
      : `${index}: no history stored yet - it downloads with the daily history job (16:05) or 'run.py --dhan-history' (COMMANDS.txt N3), from ${index === "CRUDEOIL" ? "2022" : "2021"} if Dhan has it.` })),
    kind === "crude" ? el("p", { text: (() => {
      const f = (bt.coverage.futures || {}).CRUDEOIL;
      if (!f || !f.first) return "Crude oil futures (for Futures strategies): no prices stored yet.";
      return f.from_options
        ? `Crude oil futures (for Futures strategies): one price a minute from ${longDate(f.first)} to ${longDate(f.last)} - the crude options' underlying (Dhan has no older futures minutes); a level counts when a minute's price crosses it.`
        : `Crude oil futures (for Futures strategies): minutes stored from ${longDate(f.first)} to ${longDate(f.last)}.`;
    })() }) : null,
    ...Object.entries(coverage).filter(([, c]) => c.next_expiry).map(([index, c]) => {
      const n = c.next_expiry;
      if (n.check && n.check.status === "unavailable") {
        return el("p", { class: "warn-line", text: `${index} next-expiry prices (STBT on expiry days): not downloaded - ${n.check.said}.` });
      }
      if (!n.stored) {
        return el("p", { text: `${index} next-expiry prices (STBT on expiry days): not downloaded yet - run.py --next-expiry-history on the server (COMMANDS.txt N3e).` });
      }
      return el("p", { text: `${index} next-expiry prices (STBT on expiry days): ${n.stored} of ${n.expiry_days} expiry days, ${longDate(n.first)} to ${longDate(n.last)}.` });
    }),
    el("p", { text: names.map((u) => `${u} lot size is ${scheduleText(bt.settings.lots[u])}${u === "CRUDEOIL" ? " (barrels per lot)" : ""}.`).join(" ") }),
    el("p", { text: `Inbuilt slippage ${bt.settings.slippage_pct}% (each row can set its own) · charges ${btChargesText(bt.settings, "trades", ["on_options", "options"], ...(kind === "crude" ? [["on_timed", "futures"]] : []))} · strategy MTM checked ${bt.settings.mtm_on_close ? "on candle close" : "on candle high/low too"}.` }),
    el("div", { class: "row-actions bt-info-actions" }, [
      el("button", { class: "btn-small", type: "button", text: "⚙ Change settings", onclick: () => openSettings(bt, renderPage) }),
      el("button", { class: "btn-small", type: "button", text: "⇄ Compare with StockMock", title: "Upload StockMock's Excel export of the same strategy",
        onclick: () => openStockmockCheck() }),
    ]),
  ]);

  // dates and VIX
  const latest = Object.values(coverage).map((c) => c.last).filter(Boolean).sort().pop() || btIso(new Date());
  const firstYear = info_.equity ? new Date().getFullYear() - 5
    : Number((Object.values(coverage).map((c) => c.first).filter(Boolean).sort()[0] || "2021").slice(0, 4));
  const setRange = (from, to = latest) => { bt.from = from; bt.to = to; btRemember(bt); renderPage(); };
  const back = (months) => { const d = new Date(`${latest}T00:00:00`); d.setMonth(d.getMonth() - months); return btIso(d); };
  const ranges = [["1 Month", 1], ["3 Months", 3], ["6 Months", 6], ["1 Year", 12], ["2 Years", 24], ["3 Years", 36],
    ...(info_.equity ? [["5 Years", 60], ["10 Years", 120], ["15 Years", 180]] : [])];
  const years = [];
  for (let y = Math.max(firstYear + 1, 2022); y <= Number(latest.slice(0, 4)); y += 1) years.push(y);
  // Prices: the stored 1-minute history, or the tick recorder's ticks (recorded days only, intraday).
  const recorded = info_.equity ? [] : names.map((u) => [u, (bt.coverage.ticks || {})[u]]).filter(([, t]) => t && t.days);
  const tickWise = !info_.equity && bt.prices === "ticks";
  const firstTick = recorded.map(([, t]) => t.first).sort()[0];
  const lastTick = recorded.map(([, t]) => t.last).sort().pop();
  const pricesPick = info_.equity ? null : el("label", { class: "bt-field", title: "Tick by tick: every second of the days the tick recorder kept (Upstox's live feed, from 9 Oct 2026) - intraday strategies, times to the second. Results differ from minute-based backtesters like StockMock." }, [
    "Prices", btSelect(bt.prices || "minutes", [["minutes", "1-minute (stored history)"],
      ["ticks", `Tick by tick (recorded: ${recorded.length ? recorded.map(([u, t]) => `${u} ${t.days} days`).join(", ") : "none yet"})`]],
      (v) => { bt.prices = v; btRemember(bt); renderPage(); }, "Prices")]);
  const dates = el("div", { class: "bt-dates" }, [
    tickWise ? el("p", { class: "hint", text: recorded.length
      ? `Tick by tick: the recorded days only - ${recorded.map(([u, t]) => `${u} ${longDate(t.first)} to ${longDate(t.last)} (${t.days} days)`).join("; ")}. Intraday strategies; stop-loss, target, W&T and range breaks watched every second, times to the second.`
      : "Tick by tick: no ticks recorded yet - the tick recorder keeps them on the server from the day it starts (run.py --ticks-status)." }) : null,
    el("div", { class: "row-actions" }, [
      pricesPick,
      el("label", { class: "bt-field" }, ["From date", el("input", { class: "text-input", type: "date", value: bt.from, onchange: (e) => { bt.from = e.target.value; btRemember(bt); } })]),
      el("label", { class: "bt-field" }, ["To date", el("input", { class: "text-input", type: "date", value: bt.to, onchange: (e) => { bt.to = e.target.value; btRemember(bt); } })]),
      !info_.vix ? null : el("label", { class: "bt-field", title: "India VIX at each day's open: only days inside the range are traded" }, ["VIX from",
        el("input", { class: "text-input bt-num", type: "number", min: "1", max: "99", value: bt.vixMin, placeholder: "1", onchange: (e) => { bt.vixMin = e.target.value; btRemember(bt); } }),
        "to", el("input", { class: "text-input bt-num", type: "number", min: "1", max: "99", value: bt.vixMax, placeholder: "99", onchange: (e) => { bt.vixMax = e.target.value; btRemember(bt); } })]),
    ]),
    el("div", { class: "row-actions" }, [el("span", { class: "hint", text: "Select range:" }),
      tickWise && firstTick ? el("button", { class: "chip on", type: "button", text: "All recorded days", title: `${firstTick} to ${lastTick}`,
        onclick: () => setRange(firstTick, lastTick) }) : null,
      ...ranges.map(([text, months]) => el("button", { class: "chip", type: "button", text, onclick: () => setRange(back(months)) })),
      ...years.map((y) => el("button", { class: "chip", type: "button", text: `Jan ${y}`, title: `From 1 Jan ${y} to the latest stored day`,
        onclick: () => setRange(`${y}-01-01`) }))]),
  ]);

  const actions = el("div", { class: "row-actions bt-actions" }, [
    el("button", { class: "btn", type: "button", text: "+ Add strategy", onclick: () => openStrategyEditor(bt, btNewStrategy("New strategy", null, kind), renderPage) }),
    el("button", { class: "btn", type: "button", text: `Run selected strategies (${chosen.length})`, disabled: running || !chosen.length ? "disabled" : null,
      title: chosen.length > 30 ? "More than 30 strategies: each one's figures come at once, its trades when you open it" : "",
      onclick: () => btRun(bt, chosen, renderPage) }),
    el("button", { class: "btn primary", type: "button", text: "Run all strategies", disabled: running || !strategies.length ? "disabled" : null,
      onclick: () => { bt.selected = new Set(strategies.map((s) => s.id)); btRun(bt, strategies, renderPage); } }),
  ]);
  const progress = running ? el("div", { class: "row-actions" }, [
    el("div", { id: "bt-progress", class: "bt-progress" }, [el("i", { style: `width:${bt.status && bt.status.total ? Math.round((bt.status.done / bt.status.total) * 100) : 2}%` }),
      el("span", { text: bt.status ? btProgressText(bt.status) : "Starting…" })]),
    el("button", { class: "btn-small", type: "button", text: "Stop", onclick: () => postJson(`/api/backtest/job/${bt.job}/stop`, {}).catch(() => {}) }),
  ]) : null;

  // results
  const equityBody = el("div", { class: "chart-body" });
  let resultBlock = null;
  let curve = null;
  let holdLine = false;
  if (bt.results) {
    const partial = Boolean(bt.results.partial);
    const views = [["combined", partial ? `Basket so far (${bt.results.strategies.length} of ${bt.order.length})` : `Basket (${bt.results.strategies.length})`],
      ...bt.results.strategies.map((s) => [s.id, s.name])];
    if (!views.some(([id]) => id === bt.view)) bt.view = "combined";
    const viewing = bt.view === "combined" ? null : bt.resultById.get(bt.view);
    // A big run's strategy came lean: its trades and curve are fetched when it is opened.
    const full = viewing && viewing.result.lean ? (bt.details || {})[viewing.id] : null;
    const shownResult = viewing ? (full ? full.result : viewing.result) : null;
    curve = viewing ? shownResult.equity_curve : bt.results.combined.equity_curve;
    holdLine = Boolean(viewing && shownResult.style === "rules" && shownResult.buy_hold);
    const open = (id) => { bt.view = id; renderPage(); };
    resultBlock = el("div", { id: "bt-print" }, [
      el("div", { class: "row-actions bt-result-head" }, [
        views.length > 13
          ? el("label", { class: "bt-field bt-viewpick" }, ["Results of", btSelect(bt.view, views.map(([id, label], i) => [id, i ? `#S-${(place.get(id) ?? i - 1) + 1} ${label}` : label]),
              (v) => open(v), "Results of")])
          : el("div", { class: "chips" }, views.map(([id, label]) => el("button", { class: `chip${bt.view === id ? " on" : ""}`, type: "button", text: label,
              onclick: () => open(id) }))),
        el("span", { class: "bt-grow" }),
        ...(partial && bt.job ? [el("span", { class: "hint small", text: "Exports when the run finishes" })] : [
          el("button", { class: "btn-small", type: "button", text: "Export as Excel",
            title: "Like StockMock's export: settings, the day-by-day basket with DTE, each strategy's settings, figures and every trade's legs",
            onclick: () => exportExcel(bt) }),
          el("button", { class: "btn-small", type: "button", text: "CSV", title: "The trades as a CSV file", onclick: () => exportCsv(bt) }),
          el("button", { class: "btn-small", type: "button", text: "Export as PDF", title: "Opens the print dialog - choose 'Save as PDF'", onclick: exportPdf }),
        ]),
      ]),
      partial && bt.job ? el("p", { class: "info-line", text: `Results so far: each strategy appears here as it finishes, the basket's total adds them up - ${bt.order.length - bt.results.strategies.length} still to come.` }) : null,
      el("h3", { class: "bt-print-title", text: `${basket.name} · ${viewing ? viewing.name : "basket"} · ${longDate(bt.from)} – ${longDate(bt.to)}` }),
      ...(bt.results.notes || []).map((note) => el("p", { class: "warn-line", text: note })),
      viewing && viewing.result.lean && !full
        ? btLeanResults(bt, viewing, { pct: Boolean(bt.pct), chips: btUnitChips(bt, renderPage) }, renderPage)
        : viewing && shownResult.style === "rules"
        ? rulesResults(shownResult, equityBody, (t) => btShowRuleTrade(bt, t, renderPage), { pct: Boolean(bt.pct), chips: btUnitChips(bt, renderPage) })
        : viewing ? strategyResults(shownResult, equityBody, info_.equity ? (t) => btShowTrade(bt, shownResult, t, renderPage) : null,
          { pct: Boolean(bt.pct), chips: btUnitChips(bt, renderPage) })
        : combinedResults(bt.results, equityBody, Boolean(info_.equity), { pct: Boolean(bt.pct), chips: btUnitChips(bt, renderPage) },
          { sort: bt.sort, place, all: Boolean(bt.allRows), onSort: (key) => { bt.sort = { key, desc: bt.sort && bt.sort.key === key ? !bt.sort.desc : true }; renderPage(); },
            onOpen: open, onAll: () => { bt.allRows = true; renderPage(); } }),
    ]);
  }

  const chartBlock = info_.equity ? btChartCard(bt, renderPage) : null;
  const drawn = commit(box, [
    modes,
    basketBar,
    notes,
    el("div", { class: "bt-list" }, [
      el("div", { class: "bt-list-head" }, [
        el("button", { class: "bt-list-toggle", type: "button", "aria-expanded": listOpen ? "true" : "false",
          title: listOpen ? "Hide the strategies (the dates and Run stay)" : "Show the strategies",
          text: `${listOpen ? "▾" : "▸"} STRATEGIES (${basket.name}) · ${strategies.length}`,
          onclick: () => { bt.listOpen = !listOpen; renderPage(); } }),
        listOpen && strategies.length > 10 ? el("input", { class: "text-input bt-filter", type: "search", placeholder: "Find a strategy…",
          value: bt.filter || "", "aria-label": "Find a strategy by name",
          oninput: (event) => { bt.filter = event.target.value; bt.listLimit = 100; bt.focusFilter = true; btRefilter(renderPage); } }) : null,
        listOpen ? null : el("span", { class: "bt-list-note", text: `${chosen.length} ticked` }),
      ]),
      ...(listOpen ? [
        bulkRow,
        strategies.length ? el("div", { class: `bt-rows${shown.length > 12 ? " bt-rows-scroll" : ""}` }, [
          ...shown.slice(0, limit).map((s) => strategyRow(bt, s, place.get(s.id), renderPage)),
          shown.length > limit ? el("button", { class: "btn-small bt-more", type: "button",
            text: `Show ${Math.min(200, shown.length - limit)} more (${shown.length - limit} not shown)`,
            onclick: () => { bt.listLimit = limit + 200; renderPage(); } }) : null,
          filter && !shown.length ? el("p", { class: "placeholder", text: "No strategy's name has that." }) : null,
        ]) : el("p", { class: "placeholder", text: "No strategies in this basket - press + Add strategy." }),
      ] : []),
    ]),
    info,
    dates,
    actions,
    progress,
    bt.error ? el("p", { class: "warn-line", text: bt.error }) : null,
    chartBlock,
    el("p", { class: "hint small", text: info_.equity
      ? "Real results may differ from backtests. Rule-based strategies read each symbol's daily candles (NSE, from Dhan or Upstox): rules on a day's close, levels during the day. Timed ones read its 1-minute candles - daily candles for holds of months or years - as StockMock does: a time is its first second, fills are at the level (a level crossed overnight at the next price). Before brokerage, taxes and charges. Paper only - nothing is ordered."
      : kind === "crude"
      ? "Real results may differ from backtests. Prices are stored 1-minute bars of the nearest monthly MCX crude oil option expiry (strikes ATM-3..+3 - what Dhan keeps), read as StockMock does: a time is its first second, fills are at the level. Expiry days are those the stored history rolled on (MCX's rule - two business days before the futures, which follow NYMEX WTI's calendar - after it). P&L per point is the lot in barrels (100). Overnight and positional trades stay within one expiry. Paper only - nothing is ordered."
      : "Real results may differ from backtests. Prices are stored 1-minute bars of the nearest weekly or monthly expiry (strikes ATM-10..+10), read as StockMock does: a time is its first second, fills are at the level. Overnight and positional trades stay within one expiry (a level crossed overnight fills at the next price). Paper only - nothing is ordered." }),
    resultBlock,
  ], [bt.mode, bt.pct, bt.baskets, bt.basketId, [...bt.selected], bt.settings, bt.from, bt.to, bt.vixMin, bt.vixMax, bt.bulk, running, bt.results, bt.view, bt.error, bt.showNotes,
    bt.prices,
    bt.filter, listOpen, limit, bt.sort, bt.allRows, Object.keys(bt.details || {}), bt.detailLoading, strategies.length,
    bt.runningNow && [...bt.runningNow], bt.partial && bt.partial.length,
    bt.chart && [bt.chart.symbol, bt.chart.interval, bt.chart.days, bt.chart.day, bt.chart.data, bt.chart.loading, bt.chart.error, bt.chart.marks]]);
  if (drawn && chartBlock) setTimeout(() => chartBlock._draw(), 0);
  if (bt.focusFilter) {
    // The search box was drawn again: back to it, the caret at the end.
    bt.focusFilter = false;
    const search = box.querySelector(".bt-filter");
    if (search) { search.focus(); search.setSelectionRange(search.value.length, search.value.length); }
  }
  if (info_.equity && bt.chart && !bt.chart.data && !bt.chart.loading && !bt.chart.error && !bt.chart.tried) {
    bt.chart.tried = true;
    btLoadChart(bt, renderPage);
  }
  if (drawn && curve && curve.length) {
    // A rule-based run: its value each day, and buying and holding the same capital (dashed).
    setTimeout(() => Charts.line(equityBody, curve.map((p) => ({ x: p.date, y: p.equity, hold: p.hold })), {
      label: holdLine ? "Strategy P&L (₹)" : "Cumulative P&L (₹)", baseline: 0, format: (v) => rupees(v), height: 240,
      overlays: holdLine ? [{ key: "hold", label: "Buy & hold (₹)", color: "muted", dash: "5 4" }] : [],
      xFormat: (d) => (curve.length > 300 ? d.slice(0, 7) : Charts.shortDate(d)),
    }), 0);
  }
}

/* Strategy Builder -> Backtest: the same legs as a new strategy, as distances from ATM. */
function backtestLegs(legs, atm, rows) {
  const strikes = (rows || []).map((r) => r.strike);
  const step = strikes.length > 1 ? Math.min(...strikes.slice(1).map((s, i) => s - strikes[i]).filter((d) => d > 0)) : 50;
  return legs.map((leg) => btLeg(leg.side, leg.option_type,
    Math.max(-10, Math.min(10, Math.round((leg.strike - atm) / step))), { lots: leg.lots || 1 }));
}

async function btAddFromBuilder(underlying, legs) {
  const bt = btState("options");
  if (!bt.loaded) await btLoad(bt);
  const strategy = { ...btNewStrategy(`From the Strategy Builder (${underlying})`, legs), underlying };
  const basket = btBasket(bt);
  bt.selected.add(strategy.id);
  await btSaveBasket(bt, { strategies: [...basket.strategies, strategy] });
  state.btKind = "options";
  selectTab("backtest", { userChose: true });
  openStrategyEditor(bt, strategy, () => renderBacktestSection().catch(() => {}));
}
