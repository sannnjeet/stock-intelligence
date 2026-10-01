/* Market -> Backtest: replay an options strategy over many past days from the
 * stored minute prices - entry/exit times, legs by ATM offset, per-leg
 * stop-loss / target / Wait & Trade, overall stop-loss / target, a Range
 * Breakout on each leg's premium, and slippage. Paper only: nothing here can
 * place an order.
 *
 * Loaded before app.js; uses its helpers (el, cell, table, getJson, commit,
 * state, statGridOf, chartCard, longDate, changeCell) only when called, and
 * postJson / toast from options.js.
 */

"use strict";

const BT_OFFSETS = Array.from({ length: 21 }, (_, i) => i - 10);
const BT_WEEKDAYS = [[0, "Mon"], [1, "Tue"], [2, "Wed"], [3, "Thu"], [4, "Fri"]];
const BT_MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
const BT_STORE_KEY = "backtest-form-v2";

/* A breakout leg enters when its own premium breaks the range: by default a
 * bought option on the high, a sold one on the low. */
function btLeg(side, type, offset, extra = {}) {
  return { side, option_type: type, offset, lots: 1, sl: "", sl_kind: "pct", target: "", target_kind: "pct",
    wait: "", wait_kind: "pct", wait_dir: "up", on: side === "BUY" ? "high" : "low", ...extra };
}

const BT_PRESETS = [
  ["Short straddle", () => ({ legs: [btLeg("SELL", "CE", 0, { sl: 30 }), btLeg("SELL", "PE", 0, { sl: 30 })], breakoutOn: false })],
  ["Short strangle", () => ({ legs: [btLeg("SELL", "CE", 2, { sl: 40 }), btLeg("SELL", "PE", -2, { sl: 40 })], breakoutOn: false })],
  ["Iron condor", () => ({ legs: [btLeg("SELL", "CE", 2), btLeg("BUY", "CE", 4), btLeg("SELL", "PE", -2), btLeg("BUY", "PE", -4)], breakoutOn: false })],
  ["Long straddle", () => ({ legs: [btLeg("BUY", "CE", 0), btLeg("BUY", "PE", 0)], breakoutOn: false })],
  ["Bull call spread", () => ({ legs: [btLeg("BUY", "CE", 0), btLeg("SELL", "CE", 2)], breakoutOn: false })],
  ["Opening range breakout (buy)", () => ({
    legs: [btLeg("BUY", "CE", 0, { on: "high", sl: 25, target: 50 }), btLeg("BUY", "PE", 0, { on: "high", sl: 25, target: 50 })],
    breakoutOn: true, breakout: { start: "09:15", end: "09:30" } })],
  ["Range breakdown straddle (sell)", () => ({
    legs: [btLeg("SELL", "CE", 0, { on: "low", sl: 30 }), btLeg("SELL", "PE", 0, { on: "low", sl: 30 })],
    breakoutOn: true, breakout: { start: "09:15", end: "09:30" } })],
];

function btState() {
  if (!state.backtest) {
    let saved = null;
    try { saved = JSON.parse(localStorage.getItem(BT_STORE_KEY) || "null"); } catch (error) { saved = null; }
    state.backtest = {
      underlying: "NIFTY", series: "WEEK", start: "", end: "", entry: "09:20", exit: "15:15",
      weekdays: [0, 1, 2, 3, 4], days: "all", lot_size: "", overall_sl: "", overall_target: "", slippage_pct: "",
      breakoutOn: false, breakout: { start: "09:15", end: "09:30" },
      legs: [btLeg("SELL", "CE", 0, { sl: 30 }), btLeg("SELL", "PE", 0, { sl: 30 })],
      ...(saved || {}),
      range: null, job: null, status: null, result: null, error: null,
    };
  }
  return state.backtest;
}

function btSave(bt) {
  const keep = ["underlying", "series", "start", "end", "entry", "exit", "weekdays", "days", "lot_size",
    "overall_sl", "overall_target", "slippage_pct", "breakoutOn", "breakout", "legs"];
  try { localStorage.setItem(BT_STORE_KEY, JSON.stringify(Object.fromEntries(keep.map((k) => [k, bt[k]])))); } catch (error) { /* private window */ }
}

function btSpec(bt) {
  // With a Range Breakout the legs enter on their premium's break, not by Wait & Trade.
  const legs = bt.legs.map((leg) => (bt.breakoutOn ? { ...leg, wait: "" } : leg));
  return {
    underlying: bt.underlying, series: bt.series, start: bt.start, end: bt.end, entry: bt.entry, exit: bt.exit,
    weekdays: bt.weekdays, days: bt.days, lot_size: Number(bt.lot_size) || 1, legs,
    overall_sl: bt.overall_sl || null, overall_target: bt.overall_target || null,
    slippage_pct: Number(bt.slippage_pct) || 0,
    breakout: bt.breakoutOn ? { start: bt.breakout.start, end: bt.breakout.end } : null,
  };
}

function offsetLabel(offset) {
  return offset === 0 ? "ATM" : `ATM${offset > 0 ? "+" : ""}${offset}`;
}

function rupees(value) {
  return value === null || value === undefined ? "—" : `${value < 0 ? "-" : ""}₹${Charts.fmt(Math.abs(value), 0)}`;
}

/* --- the form ---------------------------------------------------------------- */

function btInput(bt, key, attrs = {}) {
  return el("input", { class: "text-input", value: bt[key] ?? "", ...attrs,
    onchange: (event) => { bt[key] = event.target.value; btSave(bt); } });
}

function btSelect(value, options, onPick, label) {
  return el("select", { class: "select", "aria-label": label, onchange: (event) => onPick(event.target.value) },
    options.map(([v, text]) => el("option", { value: String(v), text, selected: String(v) === String(value) ? "selected" : null })));
}

function legRow(bt, leg, index, redraw) {
  const number = (key, attrs = {}) => el("input", { class: "text-input bt-num", type: "number", min: "0", step: "any",
    value: leg[key] ?? "", ...attrs, onchange: (event) => { leg[key] = event.target.value; btSave(bt); } });
  const kind = (key) => btSelect(leg[key], [["pct", "%"], ["points", "pts"]], (v) => { leg[key] = v; btSave(bt); }, "Unit");
  return [
    el("td", {}, el("button", { class: `bs ${leg.side === "BUY" ? "buy" : "sell"}`, type: "button", text: leg.side,
      onclick: () => { leg.side = leg.side === "BUY" ? "SELL" : "BUY"; btSave(bt); redraw(); } })),
    el("td", {}, el("button", { class: "chip on", type: "button", text: leg.option_type,
      onclick: () => { leg.option_type = leg.option_type === "CE" ? "PE" : "CE"; btSave(bt); redraw(); } })),
    el("td", {}, btSelect(leg.offset, BT_OFFSETS.map((o) => [o, offsetLabel(o)]), (v) => { leg.offset = Number(v); btSave(bt); }, "Strike")),
    el("td", {}, number("lots", { min: "1", step: "1" })),
    el("td", {}, el("div", { class: "bt-pair" }, [number("sl"), kind("sl_kind")])),
    el("td", {}, el("div", { class: "bt-pair" }, [number("target"), kind("target_kind")])),
    bt.breakoutOn ? null : el("td", {}, el("div", { class: "bt-pair" }, [
      btSelect(leg.wait ? leg.wait_dir : "off", [["off", "Off"], ["up", "Up"], ["down", "Down"]], (v) => {
        if (v === "off") leg.wait = ""; else { leg.wait_dir = v; if (!leg.wait) leg.wait = 10; }
        btSave(bt); redraw();
      }, "Wait & Trade"),
      leg.wait ? number("wait") : null,
      leg.wait ? kind("wait_kind") : null,
    ])),
    bt.breakoutOn ? el("td", {}, btSelect(leg.on === "low" ? "low" : "high",
      [["high", "Premium breaks range high"], ["low", "Premium breaks range low"]],
      (v) => { leg.on = v; btSave(bt); }, "Enters when")) : null,
    el("td", {}, el("button", { class: "btn-small", type: "button", text: "✕", title: "Remove leg",
      onclick: () => { bt.legs.splice(index, 1); btSave(bt); redraw(); } })),
  ].filter(Boolean);
}

/* --- running ----------------------------------------------------------------- */

async function btRun(bt, redraw) {
  bt.error = null;
  bt.result = null;
  try {
    const started = await postJson("/api/backtest/start", btSpec(bt));
    bt.job = started.job;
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
      status = await getJson(`/api/backtest/job/${bt.job}`);
    } catch (error) {
      bt.error = error.message;
      bt.job = null;
      redraw();
      return;
    }
    bt.status = status;
    const bar = document.getElementById("bt-progress");
    if (bar && status.total) {
      bar.querySelector("i").style.width = `${Math.round((status.done / status.total) * 100)}%`;
      bar.querySelector("span").textContent = `Day ${status.done} of ${status.total} · ${Math.round(status.seconds)} s`;
    }
    if (status.status === "running") {
      setTimeout(poll, 1000);
      return;
    }
    bt.job = null;
    if (status.status === "done") bt.result = status.result;
    else if (status.status === "error") bt.error = status.error;
    else bt.error = "Stopped.";
    redraw();
  };
  setTimeout(poll, 600);
}

/* --- results ----------------------------------------------------------------- */

function monthGrid(byMonth) {
  const years = [...new Set(byMonth.map((m) => m.key.slice(0, 4)))].sort();
  const cellFor = (value) => {
    if (value === undefined) return el("td", { class: "num hint" }, "");
    return el("td", { class: `num month-cell ${value > 0 ? "up" : value < 0 ? "down" : ""}` }, rupees(value));
  };
  const rows = years.map((year) => {
    const values = BT_MONTHS.map((_, i) => byMonth.find((m) => m.key === `${year}-${String(i + 1).padStart(2, "0")}`));
    const total = values.reduce((sum, m) => sum + (m ? m.pnl : 0), 0);
    return [cell(year), ...values.map((m) => cellFor(m ? m.pnl : undefined)),
      el("td", { class: `num ${total > 0 ? "up" : total < 0 ? "down" : ""}` }, el("b", { text: rupees(total) }))];
  });
  return el("div", { class: "table-wrap" }, el("table", { class: "compact month-grid" }, table(["Year", ...BT_MONTHS, "Total"], rows, "")));
}

function tradeCsv(result) {
  const lines = [["date", "weekday", "entry", "exit", "exit_reason", "points", "pnl", "slippage", "margin_est", "legs"].join(",")];
  for (const t of result.trades) {
    const legs = t.legs.filter((l) => l.entry !== null)
      .map((l) => `${l.side} ${l.strike} ${l.option_type} ${l.entry}->${l.exit} (${l.reason})`).join(" | ");
    lines.push([t.date, t.weekday, t.entry_time, t.exit_time, `"${t.exit_reason}"`, t.points, t.pnl, t.slippage, t.margin ?? "", `"${legs}"`].join(","));
  }
  const blob = new Blob([lines.join("\n")], { type: "text/csv" });
  const link = el("a", { href: URL.createObjectURL(blob), download: `backtest-${result.underlying}-${result.start}-${result.end}.csv` });
  document.body.append(link);
  link.click();
  link.remove();
}

function resultsView(result, equityBody) {
  const tone = (v) => (v > 0 ? "up" : v < 0 ? "down" : "");
  const notTraded = Object.entries(result.not_traded || {}).map(([why, n]) => `${n} × ${why}`).join("; ");
  const trades = result.trades.slice(0, 400).map((t) => {
    const legs = t.legs.filter((l) => l.entry !== null)
      .map((l) => `${l.side} ${Charts.fmt(l.strike, 0)} ${l.option_type} ${Charts.fmt(l.entry, 2)}→${Charts.fmt(l.exit, 2)} (${l.reason})`).join("; ");
    return [cell(longDate(t.date)), cell(t.weekday), cell(t.entry_time), cell(t.exit_time),
      el("td", { class: "hint small", title: legs, text: t.exit_reason + (t.carried ? " · price carried" : "") }),
      el("td", { class: "num hint", text: rupees(t.margin) }),
      el("td", { class: `num ${tone(t.pnl)}`, text: rupees(t.pnl) })];
  });
  const grouped = (rows, label) => rows.map((g) => [cell(label(g.key)), cell(g.days, "num"), cell(`${g.win_rate}%`, "num"),
    el("td", { class: `num ${tone(g.pnl)}`, text: rupees(g.pnl) })]);
  const pct = (v) => (v === null || v === undefined ? "" : `${v > 0 ? "+" : ""}${Charts.fmt(v, 1)}% of margin`);
  const days = (n) => `${n} day${n === 1 ? "" : "s"}`;
  return el("div", { class: "bt-results" }, [
    statGridOf([
      ["Margin required (est.)", rupees(result.margin), {
        title: "Estimated, SPAN-style: worst loss of the sold options if the index moves up to ±7% (IV ±4 points), plus 2% exposure margin, plus premium of bought options. Median day; brokers' figures differ.",
        delta: result.margin_max ? `up to ${rupees(result.margin_max)} on some days` : "" }],
      ["Overall profit", rupees(result.total_pnl), { tone: tone(result.total_pnl), cls: tone(result.total_pnl), delta: pct(result.return_on_margin_pct) }],
      ["Strategies run", result.days_traded, { delta: `${result.wins} won · ${result.losses} lost · ${result.win_rate ?? "—"}% won` }],
      ["Average day profit", rupees(result.average_pnl), { tone: tone(result.average_pnl), delta: `win ${rupees(result.average_win)} · loss ${rupees(result.average_loss)}` }],
      ["Average month P&L", rupees(result.average_month), { tone: tone(result.average_month),
        delta: `${result.months} months · best ${rupees(result.best_month)} · worst ${rupees(result.worst_month)}` }],
      ["Max drawdown", rupees(-result.max_drawdown), { tone: "down",
        delta: `${result.max_drawdown_pct === null ? "" : `${Charts.fmt(result.max_drawdown_pct, 1)}% of margin · `}${result.drawdown_from === "start" ? "from the start" : result.drawdown_from ? longDate(result.drawdown_from) : ""}${result.drawdown_to ? ` → ${longDate(result.drawdown_to)}` : ""}` }],
      ["Drawdown / recovery days", `${days(result.drawdown_days)} / ${result.recovered ? days(result.recovery_days) : "not yet"}`, {
        small: true, title: "Trading days from the peak to the bottom of the worst fall, and from that bottom until the peak was regained" }],
      ["Expectancy", rupees(result.expectancy), { tone: tone(result.expectancy),
        title: "Win rate × average win − loss rate × average loss: what an average day made",
        delta: result.expectancy_ratio === null ? "" : `ratio ${Charts.fmt(result.expectancy_ratio, 2)} (÷ average loss)` }],
      ["Return to MDD", result.return_to_mdd === null ? "—" : Charts.fmt(result.return_to_mdd, 2), {
        title: "Average yearly profit ÷ max drawdown", delta: result.yearly_pnl === null ? "" : `${rupees(result.yearly_pnl)} a year` }],
      ["Max winning streak", days(result.longest_win_streak), { tone: "up", small: true }],
      ["Max losing streak", days(result.longest_loss_streak), { tone: "down", small: true }],
      ["Best / worst day", `${rupees(result.best_pnl)} / ${rupees(result.worst_pnl)}`, { small: true,
        delta: `${result.best_day ? longDate(result.best_day) : ""} / ${result.worst_day ? longDate(result.worst_day) : ""}` }],
      ["Profit factor", result.profit_factor === null ? "—" : Charts.fmt(result.profit_factor, 2), { small: true, title: "Total won ÷ total lost" }],
      ["Slippage paid", rupees(result.slippage_cost), { small: true, tone: "muted", delta: `${result.slippage_pct}% per fill` }],
    ]),
    el("p", { class: "hint", text: `${result.underlying} ${result.series === "WEEK" ? "weekly" : "monthly"} · ${longDate(result.start)} – ${longDate(result.end)} · ` +
      `${result.days_in_range} days in range${notTraded ? `; not traded: ${notTraded}` : ""}. ${result.note}` }),
    chartCard("Equity curve", "Cumulative P&L, day by day", equityBody),
    chartCard("Month by month", "P&L per calendar month", monthGrid(result.by_month)),
    el("div", { class: "chart-row" }, [
      chartCard("By year", "", el("div", { class: "table-wrap" }, el("table", { class: "compact" },
        table(["Year", "Days", "Won", "P&L"], grouped(result.by_year, (k) => k), "")))),
      chartCard("By weekday", "", el("div", { class: "table-wrap" }, el("table", { class: "compact" },
        table(["Day", "Days", "Won", "P&L"], grouped(result.by_weekday, (k) => k.split("-")[1]), "")))),
    ]),
    chartCard(`Trade log (${result.trades.length} days${result.trades.length > 400 ? ", latest 400 shown" : ""})`, "Hover a reason for each leg's prices",
      el("div", {}, [
        el("div", { class: "row-actions" }, [el("button", { class: "btn-small", type: "button", text: "Download CSV", onclick: () => tradeCsv(result) })]),
        el("div", { class: "table-wrap bt-log" }, el("table", { class: "compact" },
          table(["Date", "Day", "Entry", "Exit", "Exit reason", "Margin (est.)", "P&L"], trades, "No trades."))),
      ])),
  ]);
}

/* --- the view ---------------------------------------------------------------- */

async function renderMarketBacktest() {
  const box = document.getElementById("market-view-backtest");
  if (!box) return;
  const bt = btState();
  const redraw = () => { state.signatures[box.id] = null; renderMarketBacktest().catch((e) => showViewError(box, e)); };
  if (!bt.range || bt.range.underlying !== bt.underlying || bt.range.series !== bt.series) {
    bt.range = await getJson(`/api/backtest/range?underlying=${bt.underlying}&series=${bt.series}`);
    if (!bt.lot_size) bt.lot_size = String(bt.range.lot_size);
    if (bt.range.last && (!bt.end || bt.end > bt.range.last || bt.end < bt.range.first)) bt.end = bt.range.last;
    if (bt.range.first && (!bt.start || bt.start < bt.range.first || bt.start > bt.end)) {
      const yearAgo = new Date(new Date(`${bt.end}T00:00:00`).getTime() - 365 * 86400000).toISOString().slice(0, 10);
      bt.start = yearAgo < bt.range.first ? bt.range.first : yearAgo;
    }
  }
  const range = bt.range;
  if (!range.days) {
    commit(box, [el("p", { class: "info-line", text: "No stored option history for this index yet - the backtest needs the Dhan history download (COMMANDS.txt, N3)." })],
      ["bt-empty", bt.underlying, bt.series]);
    return;
  }
  const running = Boolean(bt.job);
  const equityBody = el("div", { class: "chart-body" });
  const legRows = bt.legs.map((leg, i) => legRow(bt, leg, i, redraw));
  const headers = ["Side", "Type", "Strike", "Lots", "Stop-loss", "Target", bt.breakoutOn ? "Enters when" : "Wait & Trade", ""];
  const form = el("fieldset", { class: "bt-form", disabled: running ? "disabled" : null }, [
    el("div", { class: "row-actions" }, [
      btSelect(bt.underlying, [["NIFTY", "NIFTY 50"], ["SENSEX", "SENSEX"]], (v) => { bt.underlying = v; bt.range = null; bt.lot_size = ""; btSave(bt); redraw(); }, "Index"),
      btSelect(bt.series, [["WEEK", "Weekly expiry"], ["MONTH", "Monthly expiry"]], (v) => { bt.series = v; bt.range = null; btSave(bt); redraw(); }, "Expiry"),
      el("label", { class: "bt-field" }, ["From", btInput(bt, "start", { type: "date", min: range.first, max: range.last })]),
      el("label", { class: "bt-field" }, ["To", btInput(bt, "end", { type: "date", min: range.first, max: range.last })]),
      el("label", { class: "bt-field", title: `Today's lot size is ${range.lot_size}; lot sizes have changed over the years` },
        ["Lot size", btInput(bt, "lot_size", { type: "number", min: "1", step: "1", class: "text-input bt-num" })]),
      el("label", { class: "bt-field", title: "Every fill moved against the trade by this %: a buy fills higher, a sell lower, on entry and exit" },
        ["Slippage %", btInput(bt, "slippage_pct", { type: "number", min: "0", max: "5", step: "0.05", class: "text-input bt-num", placeholder: "0" })]),
    ]),
    el("div", { class: "row-actions" }, [
      bt.breakoutOn ? null : el("label", { class: "bt-field" }, ["Entry", btInput(bt, "entry", { type: "time", min: "09:15", max: "15:29", step: "60" })]),
      el("label", { class: "bt-field" }, ["Exit", btInput(bt, "exit", { type: "time", min: "09:16", max: "15:30", step: "60" })]),
      btSelect(bt.days, [["all", "All days"], ["expiry", "Expiry days only"], ["non_expiry", "Not on expiry days"]], (v) => { bt.days = v; btSave(bt); }, "Days"),
      el("div", { class: "chips" }, BT_WEEKDAYS.map(([d, text]) => el("button", {
        class: `chip${bt.weekdays.includes(d) ? " on" : ""}`, type: "button", text,
        onclick: () => { bt.weekdays = bt.weekdays.includes(d) ? bt.weekdays.filter((x) => x !== d) : [...bt.weekdays, d].sort(); btSave(bt); redraw(); },
      }))),
    ]),
    el("div", { class: "row-actions" }, [
      el("span", { class: "hint", text: "Ready-made:" }),
      ...BT_PRESETS.map(([name, make]) => el("button", { class: "chip", type: "button", text: name,
        onclick: () => { Object.assign(bt, make()); btSave(bt); redraw(); } })),
    ]),
    el("div", { class: "table-wrap" }, el("table", { class: "compact bt-legs" }, table(headers, legRows, "No legs."))),
    el("div", { class: "row-actions" }, [
      bt.legs.length < 6 ? el("button", { class: "btn-small", type: "button", text: "+ Add leg",
        onclick: () => { bt.legs.push(btLeg("SELL", "CE", 0)); btSave(bt); redraw(); } }) : null,
      el("label", { class: "bt-field" }, ["Overall stop-loss ₹", btInput(bt, "overall_sl", { type: "number", min: "0", class: "text-input bt-num" })]),
      el("label", { class: "bt-field" }, ["Overall target ₹", btInput(bt, "overall_target", { type: "number", min: "0", class: "text-input bt-num" })]),
    ]),
    el("div", { class: "row-actions" }, [
      el("label", { class: "bt-check" }, [
        el("input", { type: "checkbox", checked: bt.breakoutOn ? "checked" : null,
          onchange: (event) => { bt.breakoutOn = event.target.checked; btSave(bt); redraw(); } }),
        "Range breakout on each leg's premium",
      ]),
      bt.breakoutOn ? el("label", { class: "bt-field" }, ["Range from", el("input", { class: "text-input", type: "time", value: bt.breakout.start,
        onchange: (event) => { bt.breakout.start = event.target.value; btSave(bt); } })]) : null,
      bt.breakoutOn ? el("label", { class: "bt-field" }, ["to", el("input", { class: "text-input", type: "time", value: bt.breakout.end,
        onchange: (event) => { bt.breakout.end = event.target.value; btSave(bt); } })]) : null,
      bt.breakoutOn ? el("span", { class: "hint", text: "Each leg's strike is fixed when the range starts; it enters when its premium breaks that range's high or low (see the legs). Wait & Trade is off meanwhile." }) : null,
    ]),
  ]);
  const progress = running ? el("div", { class: "row-actions" }, [
    el("div", { id: "bt-progress", class: "bt-progress" }, [el("i", { style: `width:${bt.status && bt.status.total ? Math.round((bt.status.done / bt.status.total) * 100) : 2}%` }),
      el("span", { text: bt.status && bt.status.total ? `Day ${bt.status.done} of ${bt.status.total}` : "Starting…" })]),
    el("button", { class: "btn-small", type: "button", text: "Stop", onclick: () => postJson(`/api/backtest/job/${bt.job}/stop`, {}).catch(() => {}) }),
  ]) : null;
  const drawn = commit(box, [
    el("p", { class: "hint", text: `Stored history: ${range.days} days, ${longDate(range.first)} – ${longDate(range.last)}. ` +
      "Strikes are chosen by distance from ATM at entry (the history keeps ATM-10 to ATM+10). Stop-loss, target and Wait & Trade are in % of the leg's entry price or in points. " +
      "Paper only - nothing is ordered." }),
    form,
    el("div", { class: "row-actions" }, [
      el("button", { class: "btn primary", type: "button", text: running ? "Running…" : "Run backtest", disabled: running ? "disabled" : null,
        onclick: () => btRun(bt, redraw) }),
      el("span", { class: "hint", text: "Years of minute prices take a minute or two." }),
    ]),
    progress,
    bt.error ? el("p", { class: "warn-line", text: bt.error }) : null,
    bt.result ? resultsView(bt.result, equityBody) : null,
  ], [bt.underlying, bt.series, bt.legs, bt.breakoutOn, bt.weekdays, bt.days, running, bt.result, bt.error, range]);
  if (drawn && bt.result && bt.result.equity_curve.length) {
    setTimeout(() => Charts.line(equityBody, bt.result.equity_curve.map((p) => ({ x: p.date, y: p.equity })), {
      label: "Cumulative P&L (₹)", baseline: 0, format: (v) => rupees(v), height: 240,
      xFormat: (d) => (bt.result.equity_curve.length > 300 ? d.slice(0, 7) : Charts.shortDate(d)),
    }), 0);
  }
}

/* Strategy Builder -> Backtest: the same legs, as distances from ATM. */
function backtestLegs(legs, atm, rows) {
  const strikes = (rows || []).map((r) => r.strike);
  const step = strikes.length > 1 ? Math.min(...strikes.slice(1).map((s, i) => s - strikes[i]).filter((d) => d > 0)) : 50;
  return legs.map((leg) => btLeg(leg.side, leg.option_type,
    Math.max(-10, Math.min(10, Math.round((leg.strike - atm) / step))), { lots: leg.lots || 1 }));
}
