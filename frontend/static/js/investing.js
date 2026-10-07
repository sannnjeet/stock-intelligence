/* Backtest -> ETF / Stocks: a SIP replayed, and the months' and years' returns,
 * from the symbol's daily prices (backend/backtest/investing.py).
 *
 * Loaded before app.js, after backtest.js; uses their helpers (el, cell, table,
 * getJson, commit, statGridOf, chartCard, longDate, btFetch, btSelect, btIso,
 * rupees, debounce, BT_MONTHS, BT_EQUITY_DEFAULTS) only when called. */

"use strict";

const INV_FREQUENCIES = [["month", "Every month"], ["year", "Every year"]];

function invState(bt) {
  if (!bt.inv) {
    const today = new Date();
    bt.inv = {
      symbol: (BT_EQUITY_DEFAULTS[bt.kind] || ["NIFTYBEES"])[0], amount: 10000, frequency: "month", day: 5, step: 0,
      from: btIso(new Date(today.getFullYear() - 10, today.getMonth(), 1)), to: btIso(today),
      sip: null, returns: null, loading: false, error: null,
    };
  }
  return bt.inv;
}

function invPct(value, digits = 2) {
  return value === null || value === undefined ? "—" : `${value > 0 ? "+" : ""}${Charts.fmt(value, digits)}%`;
}

function invTone(value) {
  return value > 0 ? "up" : value < 0 ? "down" : "";
}

/* The symbol, with suggestions from Dhan's list of ETFs or stocks. */
function invSymbolField(bt, inv, onChange) {
  const listId = `inv-symbols-${bt.kind}`;
  const list = el("datalist", { id: listId });
  const suggest = debounce(async (q) => {
    try {
      const found = await getJson(`/api/backtest/symbols?kind=${bt.kind}&q=${encodeURIComponent(q)}`);
      list.replaceChildren(...found.symbols.map((x) => el("option", { value: x.symbol, label: x.name })));
    } catch (error) { /* suggestions only */ }
  }, 250);
  suggest(inv.symbol || "");
  return el("label", { class: "bt-field" }, [bt.kind === "etf" ? "ETF (NSE symbol)" : "Stock (NSE symbol)",
    el("input", { class: "text-input", list: listId, value: inv.symbol, autocomplete: "off", maxlength: "25",
      oninput: (event) => suggest(event.target.value),
      onchange: (event) => { inv.symbol = event.target.value.trim().toUpperCase(); if (onChange) onChange(); } }), list]);
}

async function invLoad(inv, what, redraw) {
  inv.loading = true;
  inv.error = null;
  redraw();
  try {
    if (what === "sip") {
      inv.sip = await btFetch("POST", "/api/backtest/sip", { symbol: inv.symbol, amount: inv.amount, frequency: inv.frequency,
        day: inv.day, step_up_pct: inv.step, start: inv.from, end: inv.to });
    } else {
      inv.returns = await getJson(`/api/backtest/returns?symbol=${encodeURIComponent(inv.symbol)}`);
    }
  } catch (error) {
    inv.error = error.message.replace(/^\/api\/\S+ -> /, "");
    if (what === "sip") inv.sip = null; else inv.returns = null;
  }
  inv.loading = false;
  redraw();
}

/* --- SIP ------------------------------------------------------------------------ */

function invSip(bt, inv, redraw, curveBody) {
  const number = (key, attrs) => el("input", { class: "text-input bt-num", type: "number", value: inv[key], ...attrs,
    onchange: (event) => { inv[key] = Number(event.target.value) || 0; } });
  const form = el("div", { class: "bt-dates" }, [
    el("div", { class: "row-actions" }, [
      invSymbolField(bt, inv),
      el("label", { class: "bt-field" }, ["Amount ₹", number("amount", { min: "100", max: "1000000", step: "100" })]),
      el("label", { class: "bt-field" }, ["", btSelect(inv.frequency, INV_FREQUENCIES, (v) => { inv.frequency = v; }, "How often")]),
      el("label", { class: "bt-field", title: "When it is not a trading day, the next one" }, ["on date",
        number("day", { min: "1", max: "28", step: "1" })]),
      el("label", { class: "bt-field", title: "The amount goes up this % every year" }, ["Step-up % a year",
        number("step", { min: "0", max: "50", step: "1" })]),
    ]),
    el("div", { class: "row-actions" }, [
      el("label", { class: "bt-field" }, ["From", el("input", { class: "text-input", type: "date", value: inv.from,
        onchange: (event) => { inv.from = event.target.value; } })]),
      el("label", { class: "bt-field" }, ["To", el("input", { class: "text-input", type: "date", value: inv.to,
        onchange: (event) => { inv.to = event.target.value; } })]),
      ...[[3, "3 years"], [5, "5 years"], [10, "10 years"], [15, "15 years"]].map(([years, text]) => el("button", {
        class: "chip", type: "button", text, onclick: () => {
          const end = new Date();
          inv.to = btIso(end);
          inv.from = btIso(new Date(end.getFullYear() - years, end.getMonth(), 1));
          redraw();
        } })),
      el("button", { class: "btn primary", type: "button", text: inv.loading ? "Working…" : "Run SIP", disabled: inv.loading ? "disabled" : null,
        onclick: () => invLoad(inv, "sip", redraw) }),
    ]),
  ]);
  const r = inv.sip;
  if (!r) {
    return [form, el("p", { class: "hint", text:
      "A fixed amount every month (or year) on a chosen date, bought at that day's close - the next trading day's when the date is not one - in whole units, as an ETF or stock is bought on the exchange; what a unit costs more than the amount waits as cash for the next instalment. From the symbol's daily prices (back to 2010; fetched from Dhan the first time)." })];
  }
  const years = r.by_year.map((y) => [cell(y.year), cell(rupees(y.invested), "num"), cell(rupees(y.invested_total), "num"),
    cell(rupees(y.value), "num"), el("td", { class: `num ${invTone(y.gain)}`, text: rupees(y.gain) }),
    el("td", { class: `num ${invTone(y.return_pct)}`, text: invPct(y.return_pct), title: "The year's gain over what was in it at the start plus what was put in" })]);
  const buys = [...r.purchases].reverse().slice(0, 400).map((p) => [cell(longDate(p.date)), cell(Charts.fmt(p.price, 2), "num"),
    cell(rupees(p.amount), "num"), cell(p.units, "num"), cell(p.total_units, "num"), cell(rupees(p.invested), "num"),
    el("td", { class: `num ${invTone(p.value - p.invested)}`, text: rupees(p.value) })]);
  const lump = r.lump_sum;
  return [
    form,
    el("h3", { class: "inv-title", text: `${r.name || r.symbol} · ${rupees(r.amount)} ${r.frequency === "month" ? "a month" : "a year"}` +
      `${r.step_up_pct ? ` (+${r.step_up_pct}% a year)` : ""} · ${longDate(r.first_date)} – ${longDate(r.last_date)}` }),
    r.note ? el("p", { class: "warn-line", text: r.note }) : null,
    statGridOf([
      ["Invested", rupees(r.invested), { delta: `${r.instalments} instalments` }],
      ["Value", rupees(r.value), { tone: invTone(r.profit), delta: `${r.units} units × ₹${Charts.fmt(r.last_price, 2)}${r.cash ? ` + ${rupees(r.cash)} cash` : ""}` }],
      ["Profit", rupees(r.profit), { tone: invTone(r.profit), cls: invTone(r.profit), delta: `${invPct(r.return_pct)} on the money put in` }],
      ["XIRR", invPct(r.xirr_pct), { tone: invTone(r.xirr_pct), title: "The yearly return that matches every instalment's date and the value now", delta: `over ${Charts.fmt(r.years, 1)} years` }],
      ["Deepest below the money put in", r.worst.gap < 0 ? rupees(r.worst.gap) : "never below", { tone: r.worst.gap < 0 ? "down" : "up",
        delta: r.worst.date ? `${invPct(r.worst.pct)} on ${longDate(r.worst.date)}` : "" }],
      ["The same money at once", rupees(lump.value), { tone: invTone(lump.profit),
        title: "All of the money put in, invested on the first instalment's day instead",
        delta: `on ${longDate(lump.date)} at ₹${Charts.fmt(lump.price, 2)} · ${invPct(lump.cagr_pct)} a year` }],
    ]),
    chartCard("Invested and value", "Month by month: the value (line) against the money put in (dashed)", curveBody),
    chartCard("Year by year", "", el("div", { class: "table-wrap" }, el("table", { class: "compact" },
      table(["Year", "Put in", "Invested so far", "Value at the year's end", "Gain", "Return"], years, "")))),
    chartCard(`Purchases (${r.purchases.length}${r.purchases.length > 400 ? ", latest 400 shown" : ""})`, "Latest first", el("div", { class: "table-wrap bt-log" },
      el("table", { class: "compact" }, table(["Date", "Price", "Amount", "Units", "Units held", "Invested", "Value"], buys, "")))),
    el("p", { class: "hint small", text: `${r.source === "daily candles" ? "Daily candles (NSE, from Dhan or Upstox)" : "Days built from the stored minutes"}; bought at the close, whole units. Before brokerage, taxes and charges. What would have happened - not a forecast or advice.` }),
  ];
}

/* --- monthly and yearly returns ------------------------------------------------------ */

function invHeatCell(value, partial, scale) {
  if (value === null || value === undefined) return el("td", { class: "num hint" }, "");
  const strength = Math.min(60, Math.round((Math.abs(value) / scale) * 60)) + 8;
  const colour = value >= 0 ? "var(--up)" : "var(--down)";
  return el("td", { class: `num inv-heat${partial ? " inv-partial" : ""}`, title: partial ? "Part of the period (the data starts or it is still running)" : null,
    style: `background: color-mix(in srgb, ${colour} ${strength}%, transparent)` }, `${invPct(value, 1)}${partial ? "*" : ""}`);
}

function invReturns(bt, inv, redraw) {
  const form = el("div", { class: "row-actions" }, [
    invSymbolField(bt, inv, () => invLoad(inv, "returns", redraw)),
    el("button", { class: "btn primary", type: "button", text: inv.loading ? "Working…" : "Show", disabled: inv.loading ? "disabled" : null,
      onclick: () => invLoad(inv, "returns", redraw) }),
  ]);
  const r = inv.returns;
  if (!r) {
    return [form, el("p", { class: "hint", text: "Each calendar month's and year's % change - the close of its last trading day over the previous one's - from the symbol's daily prices (back to 2010; fetched from Dhan the first time), with each month's average and how often it was up." })];
  }
  const all = r.years.flatMap((y) => y.months.filter((v) => v !== null));
  const scale = Math.max(1, ...all.map((v) => Math.abs(v)));
  const rows = [...r.years].reverse().map((y) => [cell(y.year),
    ...y.months.map((v, i) => invHeatCell(v, y.partial[i], scale)),
    el("td", { class: `num ${invTone(y.year_pct)}` }, el("b", { text: `${invPct(y.year_pct, 1)}${y.year_partial ? "*" : ""}` }))]);
  rows.push([el("td", {}, el("b", { text: "Average" })), ...r.by_month.map((m) => el("td", { class: `num ${invTone(m.average)}`,
    title: m.count ? `median ${invPct(m.median)} · best ${invPct(m.best)} · worst ${invPct(m.worst)}` : null }, invPct(m.average, 1))), cell("")]);
  rows.push([el("td", {}, el("b", { text: "Up" })), ...r.by_month.map((m) => cell(m.count ? `${m.up} of ${m.count}` : "", "num")), cell("")]);
  const s = r.summary;
  return [
    form,
    el("h3", { class: "inv-title", text: `${r.name || r.symbol} · ${longDate(r.first)} – ${longDate(r.last)}` }),
    r.note ? el("p", { class: "warn-line", text: r.note }) : null,
    statGridOf([
      ["Yearly growth (CAGR)", invPct(s.cagr_pct), { tone: invTone(s.cagr_pct), delta: `${invPct(s.total_pct, 1)} in all` }],
      ["Months up", s.months ? `${s.months_up} of ${s.months}` : "—", { delta: s.months ? `${Charts.fmt((s.months_up / s.months) * 100, 0)}% of whole months` : "" }],
      ["Best / worst month", `${invPct(s.best_month, 1)} / ${invPct(s.worst_month, 1)}`, { small: true }],
      ["Best / worst year", `${invPct(s.best_year, 1)} / ${invPct(s.worst_year, 1)}`, { small: true, title: "Whole calendar years" }],
    ]),
    chartCard("Monthly and yearly returns", "* part of the period: the data starts in it, or it is still running", el("div", { class: "table-wrap" },
      el("table", { class: "compact month-grid inv-grid" }, table(["Year", ...BT_MONTHS, "Year"], rows, "")))),
    el("p", { class: "hint small", text: `${r.source === "daily candles" ? "Daily candles (NSE, from Dhan or Upstox)" : "Days built from the stored minutes"}; price changes only - dividends are not added back. The averages and "Up" count whole months. What happened - not a forecast or advice.` }),
  ];
}

async function renderInvesting(box, bt, kind, modes, renderPage) {
  const inv = invState(bt);
  const curveBody = el("div", { class: "chart-body" });
  const body = bt.mode === "sip" ? invSip(bt, inv, renderPage, curveBody) : invReturns(bt, inv, renderPage);
  const drawn = commit(box, [
    modes,
    ...body,
    inv.error ? el("p", { class: "warn-line", text: inv.error }) : null,
  ], [bt.mode, inv.symbol, inv.loading, inv.error, bt.mode === "sip" ? inv.sip : inv.returns, inv.from, inv.to]);
  if (drawn && bt.mode === "sip" && inv.sip && inv.sip.curve.length > 1) {
    const curve = inv.sip.curve;
    setTimeout(() => Charts.line(curveBody, curve.map((p) => ({ x: p.date, y: p.value, invested: p.invested })), {
      label: "Value (₹)", format: (v) => rupees(v), height: 260, trendColor: true,
      overlays: [{ key: "invested", color: "muted", dash: "5 4" }],
      xFormat: (d) => (curve.length > 36 ? d.slice(0, 7) : Charts.shortDate(d)),
    }), 0);
  }
  if (bt.mode === "returns" && !inv.returns && !inv.loading && !inv.error && !inv.tried) {
    inv.tried = true;
    invLoad(inv, "returns", renderPage);
  }
}
