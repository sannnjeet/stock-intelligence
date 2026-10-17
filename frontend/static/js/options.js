/* Options on the Market tab: the live Option Chain, the Strategy Builder and
 * the historical Simulator.
 *
 * Loaded before app.js; uses app.js's helpers (el, cell, table, getJson,
 * commit, state, chartCard, statGridOf) only when called. Nothing here can
 * place an order - Buy and Sell build a paper strategy.
 */

"use strict";

const OPTION_UNDERLYINGS = [
  ["NIFTY", "NIFTY 50"], ["BANKNIFTY", "BANK NIFTY"], ["FINNIFTY", "FIN NIFTY"],
  ["MIDCPNIFTY", "MIDCAP SELECT"], ["SENSEX", "SENSEX"], ["BANKEX", "BANKEX"],
];
const SIM_UNDERLYINGS = [["NIFTY", "NIFTY 50"], ["SENSEX", "SENSEX"], ["CRUDEOIL", "Crude oil (MCX)"]];
/* Tick by tick: what the tick recorder follows (BANKNIFTY too). */
const SIM_TICK_UNDERLYINGS = [["NIFTY", "NIFTY 50"], ["SENSEX", "SENSEX"], ["BANKNIFTY", "BANK NIFTY"], ["CRUDEOIL", "Crude oil (MCX)"]];

function optionsState() {
  if (!state.options) {
    state.options = {
      chain: { underlying: "NIFTY", expiry: null, showAll: false },
      live: { underlying: "NIFTY", legs: [], spot: null, expiry: null, days: 0, iv: null, lot: null, result: null },
      sim: { underlying: "NIFTY", series: "WEEK", day: null, time: "09:30", days: null, chain: null, showAll: false,
             legs: [], result: null, replay: null },
    };
  }
  return state.options;
}

async function postJson(path, body) {
  const response = await fetch(path, {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
  });
  const payload = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(payload.detail || `HTTP ${response.status}`);
  return payload;
}

function daysUntil(expiry) {
  if (!expiry) return 0;
  const close = new Date(`${expiry}T15:30:00+05:30`).getTime();
  return Math.max(0, (close - Date.now()) / 86400000);
}

function money(value) {
  return value == null ? "—" : `₹${Charts.fmt(value, 0)}`;
}

/* --- the chain table (live and historical) --------------------------------- */

function chainTable(rows, { spot, atm, showAll, onPick, onToggle }) {
  const index = rows.findIndex((row) => row.strike === atm);
  const shown = showAll || index < 0 ? rows : rows.slice(Math.max(0, index - 12), index + 13);
  const num = (value, digits = 2) => (value == null ? "—" : Charts.fmt(value, digits));
  const oiChange = (value) => el("td", { class: `num ${value > 0 ? "up" : value < 0 ? "down" : ""}` }, value == null ? "—" : Charts.compact(value));
  const build = (label) => el("td", { class: "hint chain-build" }, label || "");
  const actions = (row, type) => {
    const sideData = row[type === "CE" ? "ce" : "pe"];
    const price = sideData && sideData.ltp;
    if (price == null) return el("td", {});
    const pick = (side) => el("button", {
      class: `bs ${side === "BUY" ? "buy" : "sell"}`, type: "button", text: side === "BUY" ? "B" : "S",
      title: `${side === "BUY" ? "Buy" : "Sell"} ${Charts.fmt(row.strike, 0)} ${type} at ${Charts.fmt(price, 2)}`,
      onclick: () => onPick({ side, option_type: type, strike: row.strike, premium: price, lots: 1, iv: sideData.iv || null }),
    });
    // The buttons sit in a wrapper: a flex <td> stops being a table cell and
    // shifts every column after it away from its header.
    return el("td", { class: "chain-actions" }, el("div", { class: "chain-buttons" }, [pick("BUY"), pick("SELL")]));
  };
  const body = shown.map((row) => {
    const ce = row.ce || {};
    const pe = row.pe || {};
    // Each option's LTP, volume and OI change with its live ticks (live_ticks.js), by its Upstox key.
    const tick = (side, field, format) => tickAttrs(side.key ? `key:${side.key}` : null, field, format);
    // The Greeks, where the chain has them (the live chain; the recorded ticks from 17 Oct 2026), on the IV.
    const greeks = (side) => (side.delta == null ? null
      : `Delta ${num(side.delta, 3)} · Theta ${num(side.theta, 2)} · Gamma ${num(side.gamma, 5)} · Vega ${num(side.vega, 2)}`);
    const tr = [
      oiChange(ce.oi_change), el("td", { class: "num", ...tick(ce, "oi", "compact") }, ce.oi == null ? "—" : Charts.compact(ce.oi)),
      build(row.ce_buildup),
      el("td", { class: "num", ...tick(ce, "volume", "compact") }, ce.volume == null ? "—" : Charts.compact(ce.volume)),
      el("td", { class: `num${greeks(ce) ? " has-greeks" : ""}`, title: greeks(ce) }, num(ce.iv)),
      el("td", { class: "num chain-ltp", ...tick(ce, "last") }, num(ce.ltp)), actions(row, "CE"),
      el("td", { class: "chain-strike" }, Charts.fmt(row.strike, 0)),
      actions(row, "PE"), el("td", { class: "num chain-ltp", ...tick(pe, "last") }, num(pe.ltp)), el("td", { class: `num${greeks(pe) ? " has-greeks" : ""}`, title: greeks(pe) }, num(pe.iv)),
      el("td", { class: "num", ...tick(pe, "volume", "compact") }, pe.volume == null ? "—" : Charts.compact(pe.volume)),
      build(row.pe_buildup),
      el("td", { class: "num", ...tick(pe, "oi", "compact") }, pe.oi == null ? "—" : Charts.compact(pe.oi)), oiChange(pe.oi_change),
    ];
    return tr;
  });
  const tableEl = el("table", { class: "chain-table" }, table(
    ["OI chg", "OI", "Build-up", "Volume", "IV", "LTP", "", "Strike", "", "LTP", "IV", "Volume", "Build-up", "OI", "OI chg"],
    body, "No strikes."));
  // Shade in-the-money halves and mark the ATM row after the rows exist.
  const trs = tableEl.querySelectorAll("tbody tr");
  shown.forEach((row, i) => {
    const tr = trs[i];
    if (!tr) return;
    if (row.strike === atm) tr.classList.add("chain-atm");
    if (spot != null) {
      const cells = tr.children;
      for (let k = 0; k < 7; k++) cells[k].classList.toggle("itm", row.strike < spot);
      for (let k = 8; k < 15; k++) cells[k].classList.toggle("itm", row.strike > spot);
    }
  });
  return el("div", {}, [
    el("div", { class: "chain-head" }, [
      el("span", { class: "chain-side", text: "CALLS" }),
      el("button", { class: "btn-small", type: "button", text: showAll ? "Show near the money" : `Show all ${rows.length} strikes`, onclick: onToggle }),
      el("span", { class: "chain-side", text: "PUTS" }),
    ]),
    el("div", { class: "table-wrap chain-wrap" }, tableEl),
  ]);
}

/* --- the strategy panel (live and simulator) -------------------------------- */

const PRESETS = [
  ["Long straddle", (atm) => [["BUY", "CE", atm], ["BUY", "PE", atm]]],
  ["Short straddle", (atm) => [["SELL", "CE", atm], ["SELL", "PE", atm]]],
  ["Bull call spread", (atm, step) => [["BUY", "CE", atm], ["SELL", "CE", atm + 2 * step]]],
  ["Bear put spread", (atm, step) => [["BUY", "PE", atm], ["SELL", "PE", atm - 2 * step]]],
  ["Iron condor", (atm, step) => [["BUY", "PE", atm - 4 * step], ["SELL", "PE", atm - 2 * step],
                                   ["SELL", "CE", atm + 2 * step], ["BUY", "CE", atm + 4 * step]]],
];

function presetLegs(name, rows, atm) {
  const preset = PRESETS.find(([label]) => label === name);
  if (!preset || atm == null || !rows.length) return null;
  const strikes = rows.map((row) => row.strike);
  const step = strikes.length > 1 ? Math.min(...strikes.slice(1).map((s, i) => s - strikes[i]).filter((d) => d > 0)) : 50;
  const legs = [];
  for (const [side, type, strike] of preset[1](atm, step)) {
    const row = rows.find((r) => r.strike === strike);
    const data = row && row[type === "CE" ? "ce" : "pe"];
    if (!data || data.ltp == null) return null;
    legs.push({ side, option_type: type, strike, premium: data.ltp, lots: 1, iv: data.iv || null });
  }
  return legs;
}

async function analyseStrategy(strat, underlying) {
  if (!strat.legs.length || strat.spot == null) {
    strat.result = null;
    return;
  }
  strat.result = await postJson("/api/options/analyse", {
    underlying, spot: strat.spot, days_to_expiry: strat.days, iv: strat.iv, lot_size: strat.lot, legs: strat.legs,
  });
}

/* A leg's price from a chain: the strike's call or put LTP and IV. */
function priceLeg(leg, rows) {
  const row = (rows || []).find((r) => r.strike === leg.strike);
  const data = row && row[leg.option_type === "CE" ? "ce" : "pe"];
  if (!data || data.ltp == null) return false;
  leg.premium = data.ltp;
  leg.iv = data.iv || null;
  return true;
}

function nearestStrike(rows, spot) {
  if (!rows || !rows.length) return null;
  if (spot == null) return rows[Math.floor(rows.length / 2)].strike;
  return rows.reduce((best, r) => (Math.abs(r.strike - spot) < Math.abs(best - spot) ? r.strike : best), rows[0].strike);
}

/* rows (the chain the legs are priced from) make strikes and call/put editable. */
function strategyPanel(strat, { underlying, onChange, extra, rows, atm }) {
  const result = strat.result;
  const editable = Boolean(rows && rows.length);
  const legRows = strat.legs.map((leg, index) => {
    const lots = el("input", { class: "text-input leg-input", type: "number", min: "1", max: "1000", value: String(leg.lots) });
    lots.addEventListener("change", () => { leg.lots = Math.max(1, Math.min(1000, Number(lots.value) || 1)); onChange(); });
    const premium = el("input", { class: "text-input leg-input", type: "number", min: "0", step: "0.05", value: String(leg.premium) });
    premium.addEventListener("change", () => { leg.premium = Math.max(0, Number(premium.value) || 0); onChange(); });
    return [
      el("td", {}, el("button", { class: `bs ${leg.side === "BUY" ? "buy" : "sell"}`, type: "button", text: leg.side,
        title: "Switch buy / sell", onclick: () => { leg.side = leg.side === "BUY" ? "SELL" : "BUY"; onChange(); } })),
      editable
        ? el("td", {}, el("div", { class: "leg-option" }, [
            el("select", { class: "select leg-strike", "aria-label": "Strike", onchange: (event) => {
              leg.strike = Number(event.target.value);
              if (!priceLeg(leg, rows)) toast("This chain has no price for that strike - enter the premium yourself.");
              onChange();
            } }, rows.map((r) => el("option", { value: String(r.strike), text: Charts.fmt(r.strike, 0),
              selected: r.strike === leg.strike ? "selected" : null }))),
            el("button", { class: "chip on", type: "button", text: leg.option_type, title: "Switch call / put",
              onclick: () => { leg.option_type = leg.option_type === "CE" ? "PE" : "CE"; priceLeg(leg, rows); onChange(); } }),
          ]))
        : cell(`${Charts.fmt(leg.strike, 0)} ${leg.option_type}`),
      el("td", {}, premium),
      el("td", {}, lots),
      cell(leg.iv == null ? "—" : Charts.fmt(leg.iv, 2), "num"),
      el("td", {}, el("button", { class: "btn-small", type: "button", text: "Remove", onclick: () => { strat.legs.splice(index, 1); onChange(); } })),
    ];
  });
  const chartBody = el("div", { class: "chart-body" });
  const kpis = result ? statGridOf([
    ["Max profit", result.unlimited_profit ? "Unlimited" : money(result.max_profit), { tone: "up", cls: "up", small: true }],
    ["Max loss", result.unlimited_loss ? "Unlimited" : money(result.max_loss), { tone: "down", cls: "down", small: true }],
    ["Break-even", result.breakevens.length ? result.breakevens.map((b) => Charts.fmt(b, 0)).join(" / ") : "—", { small: true }],
    ["Probability of profit", result.probability_of_profit == null ? "—" : `${Charts.fmt(result.probability_of_profit, 1)}%`,
      { small: true, title: result.note }],
    ["Reward : risk", result.reward_to_risk == null ? "—" : `${Charts.fmt(result.reward_to_risk, 2)} : 1`,
      { small: true, title: result.return_on_risk_pct == null ? "" : `Return on maximum risk: ${result.return_on_risk_pct}%` }],
    [`Premium ${result.premium_kind}`, money(Math.abs(result.net_premium)), { small: true, tone: "muted" }],
    ["P&L now", money(result.payoff_now), { small: true, tone: result.payoff_now >= 0 ? "up" : "down" }],
  ]) : null;
  const panel = el("div", { class: "strategy-panel" }, [
    el("div", { class: "row-actions" }, [
      el("span", { class: "hint", text: "Ready-made:" }),
      ...PRESETS.map(([name]) => el("button", { class: "chip", type: "button", text: name, onclick: () => strat.applyPreset && strat.applyPreset(name) })),
      editable ? el("button", { class: "btn-small", type: "button", text: "+ Add leg", title: "Adds a bought ATM call - then change side, strike and call/put", onclick: () => {
        const leg = { side: "BUY", option_type: "CE", strike: atm ?? nearestStrike(rows, strat.spot), premium: 0, lots: 1, iv: null };
        priceLeg(leg, rows);
        strat.legs.push(leg);
        onChange();
      } }) : null,
      strat.legs.length ? el("button", { class: "btn-small", type: "button", text: "Clear", onclick: () => { strat.legs.length = 0; onChange(); } }) : null,
    ]),
    strat.legs.length
      ? el("div", { class: "table-wrap" }, el("table", {}, table(["Side", "Option", "Premium", "Lots", "IV", ""], legRows, "")))
      : el("p", { class: "placeholder", text: editable
        ? "No legs yet - pick a ready-made strategy, press + Add leg, or click B / S next to a strike in the chain."
        : "No legs yet - click B (buy) or S (sell) next to a strike, or pick a ready-made strategy." }),
    result ? el("p", { class: "hint", text:
      `${underlying} at ${Charts.fmt(strat.spot, 2)} · lot size ${result.lot_size} · ${Charts.fmt(result.days_to_expiry, 2)} days to expiry · ` +
      `IV ${Charts.fmt(result.iv_used, 2)}%. ${result.note}` }) : null,
    kpis,
    result ? chartCard("Payoff", "solid: at expiry · dashed: today (model)", chartBody) : null,
    extra || null,
  ]);
  if (result) {
    setTimeout(() => Charts.payoff(chartBody, {
      expiry: result.curve_expiry, today: result.curve_today, spot: strat.spot,
      breakevens: result.breakevens, label: underlying,
    }));
  }
  return panel;
}

/* --- Option Chain (live) ------------------------------------------------------- */

async function renderMarketChain() {
  const box = document.getElementById("market-view-chain");
  if (!box) return;
  const o = optionsState();
  const view = o.chain;
  const redraw = () => { state.signatures[box.id] = null; renderMarketChain().catch((e) => showViewError(box, e)); };
  const pickUnderlying = el("select", { class: "select", "aria-label": "Index", onchange: (event) => {
    view.underlying = event.target.value; view.expiry = null; redraw(); } },
    OPTION_UNDERLYINGS.map(([value, text]) => el("option", { value, text, selected: value === view.underlying ? "selected" : null })));

  let expiries;
  try {
    expiries = (await getJson(`/api/options/expiries?underlying=${view.underlying}`)).expiries || [];
  } catch (error) {
    commit(box, [
      el("div", { class: "row-actions" }, [pickUnderlying]),
      el("p", { class: "info-line", text: /409/.test(error.message)
        ? "The live option chain needs a Dhan token or an Upstox analytics token. Until then, the Simulator shows past option chains from stored history."
        : `The option chain could not be loaded: ${error.message}` }),
    ], ["chain-unavailable", view.underlying, error.message]);
    return;
  }
  if (!view.expiry || !expiries.includes(view.expiry)) view.expiry = expiries[0] || null;
  const pickExpiry = el("select", { class: "select", "aria-label": "Expiry", onchange: (event) => { view.expiry = event.target.value; redraw(); } },
    expiries.map((value) => el("option", { value, text: value, selected: value === view.expiry ? "selected" : null })));
  if (!view.expiry) {
    commit(box, [el("div", { class: "row-actions" }, [pickUnderlying]), el("p", { class: "hint", text: "No expiries listed." })], ["no-expiry"]);
    return;
  }
  const data = await getJson(`/api/options/chain?underlying=${view.underlying}&expiry=${view.expiry}`);
  const a = data.analysis || {};
  const live = o.live;
  // Ready-made strategies use the latest chain; an unused builder follows it.
  if (!live.legs.length || (live.underlying === data.underlying && live.expiry === data.expiry)) {
    Object.assign(live, { underlying: data.underlying, expiry: data.expiry, spot: data.spot, lot: data.lot_size,
                          days: daysUntil(data.expiry), iv: a.atm_iv, rows: data.rows, atm: a.atm_strike });
  }
  const onPick = (leg) => {
    if (live.underlying !== data.underlying || live.expiry !== data.expiry) live.legs = [];
    Object.assign(live, { underlying: data.underlying, expiry: data.expiry, spot: data.spot, lot: data.lot_size,
                          days: daysUntil(data.expiry), iv: a.atm_iv, rows: data.rows, atm: a.atm_strike });
    live.legs.push(leg);
    toast(`${leg.side === "BUY" ? "Bought" : "Sold"} ${Charts.fmt(leg.strike, 0)} ${leg.option_type} at ${Charts.fmt(leg.premium, 2)} - ${live.legs.length} leg(s) in the Strategy Builder`,
      "Open Strategy Builder", () => { state.marketView = "strategy"; renderMarketSection(); });
  };
  commit(box, [
    el("div", { class: "row-actions" }, [pickUnderlying, pickExpiry,
      el("span", { class: "pill ok", title: data.source || "" },
        [el("span", { class: "dot" }), `Live${data.source ? ` · ${data.source.split(",")[0]}` : ""}`])]),
    statGridOf([
      ["Spot", Charts.fmt(data.spot, 2), { small: true }],
      ["ATM strike", Charts.fmt(a.atm_strike, 0), { small: true }],
      ["ATM IV", a.atm_iv == null ? "—" : `${Charts.fmt(a.atm_iv, 2)}%`, { small: true }],
      ["PCR (OI)", a.pcr_oi == null ? "—" : Charts.fmt(a.pcr_oi, 2), { small: true, tone: a.pcr_oi >= 1 ? "up" : "down" }],
      ["PCR (volume)", a.pcr_volume == null ? "—" : Charts.fmt(a.pcr_volume, 2), { small: true }],
      ["Max pain", Charts.fmt(a.max_pain, 0), { small: true, tone: "muted" }],
      ["Support (top put OI)", Charts.fmt(a.support, 0), { small: true, tone: "up" }],
      ["Resistance (top call OI)", Charts.fmt(a.resistance, 0), { small: true, tone: "down" }],
    ]),
    el("p", { class: "hint", text: `${a.note} Lot size ${data.lot_size}. Click B or S to put that option in the Strategy Builder (paper only - no order is placed).` }),
    chainTable(data.rows, { spot: data.spot, atm: a.atm_strike, showAll: view.showAll, onPick,
      onToggle: () => { view.showAll = !view.showAll; redraw(); } }),
  ], [data, view.showAll]);
}

/* --- Strategy Builder (live) ------------------------------------------------- */

/* The live chain the Strategy Builder prices legs from. */
async function loadBuilderChain(live, underlying, expiry) {
  const listed = (await getJson(`/api/options/expiries?underlying=${underlying}`)).expiries || [];
  const chosen = expiry && listed.includes(expiry) ? expiry : listed[0];
  if (!chosen) throw new Error(`No expiry is listed for ${underlying}`);
  const data = await getJson(`/api/options/chain?underlying=${underlying}&expiry=${chosen}`);
  const a = data.analysis || {};
  Object.assign(live, { underlying, expiry: chosen, expiries: listed, spot: data.spot, lot: data.lot_size,
                        days: daysUntil(chosen), iv: a.atm_iv, rows: data.rows, atm: a.atm_strike, loadError: null });
}

async function renderMarketStrategy() {
  const box = document.getElementById("market-view-strategy");
  if (!box) return;
  const live = optionsState().live;
  const reload = async (underlying, expiry, keepLegs) => {
    try {
      await loadBuilderChain(live, underlying, expiry);
      if (keepLegs) live.legs.forEach((leg) => priceLeg(leg, live.rows));
      else live.legs.length = 0;
      live.result = null;
    } catch (error) {
      live.underlying = underlying;
      live.loadError = /409/.test(error.message)
        ? "The live Strategy Builder needs a Dhan or Upstox token for today's prices. The Simulator builds strategies from stored history."
        : `Could not load the option chain: ${error.message}`;
    }
    state.signatures[box.id] = null;
    renderMarketStrategy().catch((e) => showViewError(box, e));
  };
  if (!live.rows && !live.loadError && !live.loading) {
    live.loading = true;
    await reload(live.underlying || "NIFTY", null, true);
    live.loading = false;
    return;
  }
  const rerun = async () => {
    try {
      await analyseStrategy(live, live.underlying);
    } catch (error) {
      live.result = null;
      toast(`Could not work it out: ${error.message}`);
    }
    state.signatures[box.id] = null;
    renderMarketStrategy().catch((e) => showViewError(box, e));
  };
  live.applyPreset = (name) => {
    const legs = presetLegs(name, live.rows || [], live.atm);
    if (!legs) {
      toast("Open the Option Chain first, so the strategy can use today's prices.");
      return;
    }
    live.legs.splice(0, live.legs.length, ...legs);
    rerun();
  };
  if (live.legs.length && !live.result) await analyseStrategy(live, live.underlying).catch(() => {});
  const controls = el("div", { class: "row-actions" }, [
    el("select", { class: "select", "aria-label": "Index", onchange: (event) => reload(event.target.value, null, false) },
      OPTION_UNDERLYINGS.map(([value, text]) => el("option", { value, text, selected: value === live.underlying ? "selected" : null }))),
    live.expiries && !live.loadError ? el("select", { class: "select", "aria-label": "Expiry", onchange: (event) => reload(live.underlying, event.target.value, false) },
      live.expiries.map((value) => el("option", { value, text: value, selected: value === live.expiry ? "selected" : null }))) : null,
    live.rows && !live.loadError ? el("button", { class: "btn-small", type: "button", text: "Refresh prices",
      title: "Re-price every leg at the latest live prices", onclick: () => reload(live.underlying, live.expiry, true) }) : null,
    live.legs.length && live.atm != null ? el("button", {
      class: "btn-small", type: "button", text: "Backtest these legs →",
      disabled: ["NIFTY", "SENSEX"].includes(live.underlying) ? null : "disabled",
      title: ["NIFTY", "SENSEX"].includes(live.underlying)
        ? "Open Backtest with these legs, as distances from today's ATM"
        : "The stored history - and so the backtest - covers NIFTY and SENSEX",
      // A new strategy in your current basket, opened for editing.
      onclick: () => btAddFromBuilder(live.underlying, backtestLegs(live.legs, live.atm, live.rows)).catch((e) => toast(e.message)),
    }) : null,
  ]);
  commit(box, [
    controls,
    live.loadError ? el("p", { class: "info-line", text: live.loadError }) : null,
    live.expiry && !live.loadError
      ? el("p", { class: "hint", text: `${live.underlying} at ${Charts.fmt(live.spot, 2)} · expiry ${live.expiry} · ` +
          "legs are priced from the live option chain; change side, strike or call/put on any leg. Paper only - no order is placed." })
      : null,
    strategyPanel(live, { underlying: live.underlying, onChange: rerun, rows: live.loadError ? null : live.rows, atm: live.atm }),
  ], [live.legs, live.result, live.expiry, live.underlying, live.loadError, live.expiries]);
}

/* --- Simulator (stored history) ---------------------------------------------- */

async function renderMarketSimulator() {
  const box = document.getElementById("market-view-simulator");
  if (!box) return;
  const sim = optionsState().sim;
  const redraw = () => { state.signatures[box.id] = null; renderMarketSimulator().catch((e) => showViewError(box, e)); };
  // Prices: the stored 1-minute history, or the tick recorder's ticks - second by second.
  const ticks = sim.source === "ticks";
  if (!ticks && !SIM_UNDERLYINGS.some(([u]) => u === sim.underlying)) sim.underlying = "NIFTY";
  if (!sim.days) {
    sim.days = await getJson(`/api/simulator/days?underlying=${sim.underlying}&series=${sim.series}${ticks ? "&source=ticks" : ""}`);
    if (!sim.day || !(sim.days.days || []).includes(sim.day)) sim.day = sim.days.last || sim.day;
  }
  const days = sim.days.days || [];
  const crude = sim.underlying === "CRUDEOIL";
  const atTime = () => (ticks ? (sim.time.length === 5 ? `${sim.time}:00` : sim.time) : sim.time.slice(0, 5));
  const load = async () => {
    try {
      sim.chain = await getJson(`/api/simulator/chain?underlying=${sim.underlying}&series=${sim.series}&day=${sim.day}&time=${atTime()}`
        + (ticks ? `&source=ticks${sim.expiry ? `&expiry=${sim.expiry}` : ""}` : ""));
      if (ticks) sim.expiry = sim.chain.expiry;
      sim.error = null;
      // Legs were priced at another minute; a new chain starts a new strategy.
      sim.legs = [];
      sim.result = null;
    } catch (error) {
      sim.chain = null;
      sim.error = error.message;
    }
    sim.replay = null;
    redraw();
  };
  const controls = el("div", { class: "row-actions" }, [
    el("select", { class: "select", "aria-label": "Prices", title: "Tick by tick: the days the tick recorder kept (from 9 Oct 2026), any second, replayed second by second",
      onchange: (event) => { sim.source = event.target.value; sim.days = null; sim.chain = null; sim.legs = []; sim.result = null; sim.replay = null; sim.expiry = null; redraw(); } },
      [["minutes", "1-minute history"], ["ticks", "Tick by tick (recorded)"]].map(([value, text]) =>
        el("option", { value, text, selected: value === (sim.source || "minutes") ? "selected" : null }))),
    el("select", { class: "select", "aria-label": "Index", onchange: (event) => {
      sim.underlying = event.target.value; sim.days = null; sim.day = null; sim.chain = null; sim.legs = []; sim.result = null;
      // Crude oil options are monthly, traded 09:00-23:30.
      if (sim.underlying === "CRUDEOIL") sim.series = "MONTH";
      else if (sim.series === "MONTH" && crude) sim.series = "WEEK";
      redraw(); } },
      (ticks ? SIM_TICK_UNDERLYINGS : SIM_UNDERLYINGS).map(([value, text]) => el("option", { value, text, selected: value === sim.underlying ? "selected" : null }))),
    ticks
      ? (sim.chain && (sim.chain.expiries || []).length ? el("select", { class: "select", "aria-label": "Expiry", title: "The expiries recorded that day",
          onchange: (event) => { sim.expiry = event.target.value; load(); } },
          sim.chain.expiries.map((e) => el("option", { value: e, text: `Expiry ${e}`, selected: e === sim.expiry ? "selected" : null }))) : null)
      : el("select", { class: "select", "aria-label": "Expiry", onchange: (event) => {
      sim.series = event.target.value; sim.days = null; sim.chain = null; sim.legs = []; sim.result = null; redraw(); } },
      (crude ? [["MONTH", "Nearest monthly expiry"]] : [["WEEK", "Nearest weekly expiry"], ["MONTH", "Nearest monthly expiry"]]).map(([value, text]) =>
        el("option", { value, text, selected: value === sim.series ? "selected" : null }))),
    el("input", { class: "text-input sim-day", type: "date", value: sim.day || "", min: sim.days.first || null, max: sim.days.last || null,
      "aria-label": "Day", onchange: (event) => { sim.day = event.target.value; } }),
    el("input", { class: "text-input sim-time", type: "time", value: atTime(), min: crude ? "09:00" : "09:15", max: crude ? "23:29" : "15:29",
      step: ticks ? "1" : "60", "aria-label": "Time", onchange: (event) => { sim.time = event.target.value; } }),
    el("button", { class: "btn primary", type: "button", text: "Show chain", onclick: load }),
  ]);
  if (!days.length && ticks) {
    commit(box, [controls, el("p", { class: "info-line", text:
      `No ${sim.underlying} ticks recorded yet. The tick recorder keeps them on the server from the day it starts (Upstox's live feed): ` +
      ".venv\\Scripts\\python.exe run.py --ticks-status lists the days." })], ["sim-empty-ticks", sim.underlying]);
    return;
  }
  if (!days.length) {
    commit(box, [controls, el("p", { class: "info-line", text:
      "No stored option history yet. While the Dhan plan is active, run on the server: " +
      ".venv\\Scripts\\python.exe run.py --dhan-history  - it downloads past option prices (NIFTY from 2021, " +
      "SENSEX from 2023, crude oil as far back as Dhan keeps it, minute by minute) so the simulator keeps working after the plan ends." })], ["sim-empty", sim.underlying, sim.series]);
    return;
  }
  const chain = sim.chain;
  const onPick = (leg) => {
    if (!chain) return;
    if (sim.legsFrom !== `${chain.day} ${chain.time}`) {
      sim.legs = [];
      sim.legsFrom = `${chain.day} ${chain.time}`;
    }
    sim.legs.push(leg);
    rerun();
  };
  const strat = {
    get legs() { return sim.legs; },
    get spot() { return chain ? chain.spot : null; },
    get days() { return chain ? chain.days_to_expiry : 0; },
    get iv() { return chain ? chain.atm_iv : null; },
    get lot() { return chain ? chain.lot_size : null; },
    result: sim.result,
    applyPreset: (name) => {
      if (!chain) return;
      const legs = presetLegs(name, chain.rows, chain.atm_strike);
      if (!legs) { toast("That strategy needs strikes this chain does not have."); return; }
      sim.legs = legs;
      sim.legsFrom = `${chain.day} ${chain.time}`;
      rerun();
    },
  };
  async function rerun() {
    try {
      await analyseStrategy(strat, sim.underlying);
      sim.result = strat.result;
    } catch (error) {
      sim.result = null;
      toast(`Could not work it out: ${error.message}`);
    }
    sim.replay = null;
    redraw();
  }
  const replayBody = el("div", { class: "chart-body" });
  const replayButton = el("button", { class: "btn", type: "button", text: "Replay the rest of the day", onclick: async () => {
    try {
      sim.replay = await postJson("/api/simulator/replay", {
        underlying: sim.underlying, series: sim.series, day: chain.day, time: chain.time, legs: sim.legs,
        ...(ticks ? { source: "ticks", expiry: chain.expiry } : {}) });
    } catch (error) {
      toast(error.message);
    }
    redraw();
  } });
  const replay = sim.replay;
  const extra = sim.legs.length && chain ? el("div", {}, [
    el("div", { class: "row-actions" }, [replayButton,
      el("span", { class: "hint", text: ticks ? "What this strategy did from that second to the close, second by second, from the recorded ticks."
        : "What this strategy actually did from that minute to the close, from stored prices." })]),
    replay ? statGridOf([
      [ticks ? `P&L at ${replay.end_time}` : "P&L at the close", money(replay.close_pnl), { small: true, tone: replay.close_pnl >= 0 ? "up" : "down", cls: replay.close_pnl >= 0 ? "up" : "down" }],
      ["Best during the day", money(replay.best), { small: true, tone: "up", delta: replay.best_time ? `at ${replay.best_time}` : "" }],
      ["Worst during the day", money(replay.worst), { small: true, tone: "down", delta: replay.worst_time ? `at ${replay.worst_time}` : "" }],
      replay.seconds ? ["Seconds replayed", replay.seconds.toLocaleString("en-IN"), { small: true, tone: "muted", delta: `${replay.updates.toLocaleString("en-IN")} price updates` }] : null,
      replay.expiry_day ? ["Settled at expiry", money(replay.settled_at_expiry), { small: true }] : null,
    ].filter(Boolean)) : null,
    replay ? chartCard("P&L through the day", replay.note, replayBody) : null,
  ]) : null;
  commit(box, [
    controls,
    el("p", { class: "hint", text: ticks
      ? `Recorded ticks: ${days.length} days, ${sim.days.first} to ${sim.days.last}. Pick a day and a second, then build a strategy from that moment's prices; the replay follows it second by second. The strikes recorded that day only (ATM ±5 as the market moved); IV worked out from each price.`
      : `Stored history: ${days.length} days, ${sim.days.first} to ${sim.days.last}. ` +
      "Pick a day and a minute, then build a strategy from that moment's prices. " + (crude
        ? "Crude oil: MCX monthly options, 09:00-23:30, strikes ATM-3..+3 (what Dhan keeps), 100 barrels per lot; the expiry by MCX's rule (two business days before the futures, which expire a business day before NYMEX WTI's last trading day)."
        : "Expiry dates are estimated from the exchanges' weekdays.") }),
    sim.error ? el("p", { class: "warn-line", text: sim.error }) : null,
    chain ? statGridOf([
      [`${chain.underlying} at ${chain.time}`, Charts.fmt(chain.spot, 2), { small: true }],
      ["Day", chain.day, { small: true }],
      [ticks ? "Expiry" : "Expiry (estimated)", chain.expiry, { small: true }],
      ["Days to expiry", Charts.fmt(chain.days_to_expiry, 2), { small: true }],
      ["ATM IV", chain.atm_iv == null ? "—" : `${Charts.fmt(chain.atm_iv, 2)}%`, { small: true }],
      [crude ? "Lot (barrels)" : "Lot size (today's)", String(chain.lot_size), { small: true, tone: "muted" }],
    ]) : el("p", { class: "placeholder", text: "Pick a day and time and press Show chain." }),
    chain ? chainTable(chain.rows, { spot: chain.spot, atm: chain.atm_strike, showAll: sim.showAll, onPick,
      onToggle: () => { sim.showAll = !sim.showAll; redraw(); } }) : null,
    chain ? el("h3", { text: "Your strategy" }) : null,
    chain ? strategyPanel(strat, { underlying: sim.underlying, onChange: rerun, extra, rows: chain.rows, atm: chain.atm_strike }) : null,
  ], [sim.days, chain, sim.legs, sim.result, replay, sim.showAll, sim.error, sim.source, sim.expiry]);
  if (replay) {
    // Tick by tick: each point's legs at their prices then, on hover.
    const legName = (leg) => `${leg.side} ${leg.strike} ${leg.option_type}`;
    setTimeout(() => Charts.line(replayBody, replay.path.map((p) => ({
      x: p.time, y: p.pnl, extra: [[`${sim.underlying}`, Charts.fmt(p.spot, 2)],
        ...(p.legs || []).map((price, k) => [legName(sim.legs[k] || {}), Charts.fmt(price, 2)])],
    })), { label: "P&L (₹)", baseline: 0, format: (v) => Charts.fmt(v, 0), height: 230 }));
  }
}

/* --- small helpers ---------------------------------------------------------------- */

function showViewError(box, error) {
  box.replaceChildren(el("p", { class: "warn-line", text: `Could not load: ${error.message}` }));
}

function toast(message, actionLabel, action) {
  let holder = document.getElementById("toast");
  if (!holder) {
    holder = el("div", { id: "toast", class: "toast", role: "status" });
    document.body.append(holder);
  }
  // replaceChildren would write a null as the text "null": the button only when there is one.
  holder.replaceChildren(...[el("span", { text: message }),
    actionLabel ? el("button", { class: "btn-small", type: "button", text: actionLabel, onclick: () => { holder.hidden = true; action(); } }) : null]
    .filter(Boolean));
  holder.hidden = false;
  clearTimeout(holder.timer);
  holder.timer = setTimeout(() => { holder.hidden = true; }, 6000);
}
