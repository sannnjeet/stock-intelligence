/* The Market tab's Analysis view: the indices, the VIX regime, expiry days,
 * seasonality and sectors.
 *
 * Everything comes from stored history (the Dhan download and NSE's
 * end-of-day file), so it works without a Dhan plan. Every figure describes
 * what happened - none of it is a forecast or advice.
 *
 * Loaded before app.js; uses its helpers (el, cell, table, getJson, commit,
 * state, chartCard, statGridOf, changeCell, longDate) only when called.
 */

"use strict";

const ANALYSIS_INDICES = [["NIFTY", "NIFTY 50"], ["BANKNIFTY", "BANK NIFTY"], ["SENSEX", "SENSEX"], ["INDIAVIX", "INDIA VIX"]];
const ANALYSIS_PERIODS = [["6M", "6M"], ["1Y", "1Y"], ["3Y", "3Y"], ["5Y", "5Y"], ["ALL", "All"]];
const ANALYSIS_EXPIRY = [["NIFTY", "NIFTY weekly"], ["SENSEX", "SENSEX weekly"]];
const ANALYSIS_REFRESH_MS = 5 * 60 * 1000;

function analysisState() {
  if (!state.analysis) {
    state.analysis = { symbol: "NIFTY", period: "1Y", expiry: "NIFTY", sort: "1D", data: {}, at: {}, loading: {} };
  }
  return state.analysis;
}

/* Each piece is fetched at most every 5 minutes; the server keeps results
 * until the stored data changes. */
async function analysisFetch(key, path) {
  const a = analysisState();
  // A live today moves: fetched again every minute while the server says it is live.
  const keep = a.data[key] && a.data[key].live ? 60000 : ANALYSIS_REFRESH_MS;
  if (a.data[key] && Date.now() - a.at[key] < keep) return a.data[key];
  a.data[key] = await getJson(path);
  a.at[key] = Date.now();
  return a.data[key];
}

/* The expiry study reads hundreds of days of minute prices - a few seconds
 * the first time - so it loads in the background and the view is redrawn
 * when it arrives. */
function analysisInBackground(key, path, redraw) {
  const a = analysisState();
  const fresh = a.data[key] && Date.now() - a.at[key] < ANALYSIS_REFRESH_MS;
  if (!fresh && !a.loading[key]) {
    a.loading[key] = getJson(path)
      .then((data) => { a.data[key] = data; })
      .catch((error) => { a.data[key] = { available: false, note: `Could not load: ${error.message}` }; })
      .finally(() => { a.at[key] = Date.now(); a.loading[key] = null; redraw(); });
  }
  return a.data[key] || null;
}

function signedPct(value, digits = 2) {
  return value === null || value === undefined ? "—" : `${value > 0 ? "+" : ""}${Charts.fmt(value, digits)}%`;
}

function signedPoints(value) {
  return value === null || value === undefined ? "—" : `${value > 0 ? "+" : ""}${Charts.fmt(value, 1)}`;
}

function toneOf(value) {
  return value === null || value === undefined ? "" : value > 0 ? "up" : value < 0 ? "down" : "";
}

function chipRow(options, current, onPick, label) {
  return el("div", { class: "chips", role: "group", "aria-label": label }, options.map(([value, text]) =>
    el("button", { class: `chip${value === current ? " on" : ""}`, type: "button", text, onclick: () => onPick(value) })));
}

/* Swatches use the same colour tokens as the chart lines. */
function legend(items) {
  return el("div", { class: "legend" }, items.map(([text, token]) =>
    el("span", { style: `--swatch: var(${token})`, text })));
}

/* --- the four index cards ----------------------------------------------------- */

const TREND_TEXT = {
  up: ["Up-trend", "up", "Close above its 50-day average, which is above its 200-day average."],
  down: ["Down-trend", "down", "Close below its 50-day average, which is below its 200-day average."],
  mixed: ["Mixed", "", "The close and its 50- and 200-day averages are not in order either way."],
};

function rsiGauge(value) {
  if (value === null || value === undefined) return el("span", { text: "—" });
  const zone = value >= 70 ? "above 70" : value <= 30 ? "below 30" : "between 30 and 70";
  return el("span", { class: "rsi", title: `RSI ${value}: ${zone}. Above 70 and below 30 are the usual "stretched" levels.` }, [
    el("span", { class: "rsi-value", text: Charts.fmt(value, 0) }),
    el("span", { class: "rsi-bar" }, el("i", { style: `left:${Math.max(0, Math.min(100, value))}%` })),
  ]);
}

function fact(label, value, cls) {
  return el("div", { class: "fact" }, [el("dt", { text: label }), el("dd", { class: cls || null }, value)]);
}

function indexCard(ix) {
  if (!ix.available) {
    return el("div", { class: "ix-card" }, [el("div", { class: "ix-name", text: ix.name }), el("p", { class: "hint", text: "No stored history." })]);
  }
  const vix = ix.symbol === "INDIAVIX";
  const change = ix.change_pct || {};
  const trend = TREND_TEXT[ix.trend];
  const badge = vix
    ? el("span", { class: "tag", text: `VIX ${ix.band}` })
    : el("span", { class: `tag trend ${trend ? trend[1] : ""}`, title: trend ? trend[2] : "Needs 200 sessions of history.", text: trend ? trend[0] : "—" });
  const facts = vix
    ? [
        fact("Higher than", `${ix.percentile_1y ?? "—"}% of the last year`),
        fact("Higher than", `${ix.percentile_5y ?? "—"}% of the last 5 years`),
        fact("vs 50-day average", signedPct(ix.vs_sma_pct?.["50"], 1), toneOf(ix.vs_sma_pct?.["50"])),
        fact("52-week range", `${Charts.fmt(ix.low_52w, 2)} – ${Charts.fmt(ix.high_52w, 2)}`),
      ]
    : [
        fact("vs 50-day average", signedPct(ix.vs_sma_pct?.["50"], 1), toneOf(ix.vs_sma_pct?.["50"])),
        fact("vs 200-day average", signedPct(ix.vs_sma_pct?.["200"], 1), toneOf(ix.vs_sma_pct?.["200"])),
        fact("RSI (14 days)", rsiGauge(ix.rsi14)),
        fact("From 52-week high", signedPct(ix.from_high_pct, 1), toneOf(ix.from_high_pct)),
        fact("Volatility, last 20 days", ix.realised_vol_20d === null ? "—" : `${Charts.fmt(ix.realised_vol_20d, 1)}% a year`),
      ];
  return el("div", { class: "ix-card" }, [
    el("div", { class: "ix-head" }, [el("div", { class: "ix-name", text: ix.name }), badge]),
    el("div", { class: "ix-price" }, [
      el("span", { class: "ix-last", text: Charts.fmt(ix.close, 2) }),
      el("span", { class: `ix-change ${toneOf(change["1D"])}`, text: signedPct(change["1D"]) }),
    ]),
    el("div", { class: "ix-returns" }, [["1W", "1W"], ["1M", "1M"], ["3M", "3M"], ["1Y", "1Y"], ["YTD", "YTD"]].map(([key, label]) =>
      el("span", { class: `ix-ret ${toneOf(change[key])}` }, [el("b", { text: label }), signedPct(change[key], 1)]))),
    el("dl", { class: "ix-facts" }, facts),
  ]);
}

/* --- the VIX regime -------------------------------------------------------------- */

function vixCard(regime) {
  if (!regime || !regime.available) return null;
  const now = regime.current;
  const since = (regime.since || "").slice(0, 4);
  const rows = regime.bands.map((band) => {
    const five = band.next_5_sessions;
    const month = band.next_21_sessions;
    const tr = el("tr", { class: band.band === now.band ? "current" : null }, [
      cell(band.band === now.band ? `${band.band}  ◀ now` : band.band),
      cell(Charts.fmt(band.days, 0), "num"),
      el("td", { class: `num ${toneOf(five.average)}` }, five.average === null ? "—" : `${signedPct(five.average)} · ${five.up_pct}% up`),
      el("td", { class: `num ${toneOf(month.average)}` }, month.average === null ? "—" : `${signedPct(month.average)} · ${month.up_pct}% up`),
      cell(band.average_abs_21_pct === null ? "" : `${Charts.fmt(band.average_abs_21_pct, 2)}%`, "num"),
      cell(band.within_implied_pct === null ? "" : `${band.within_implied_pct}%`, "num"),
    ]);
    return tr;
  });
  return chartCard(
    "VIX and what NIFTY did next",
    `Every session since ${since}, grouped by that day's INDIA VIX`,
    el("div", {}, [
      el("p", { class: "lead-line" }, [
        `INDIA VIX is ${Charts.fmt(now.vix, 2)} (${now.band}): it prices a NIFTY move of about `,
        el("b", { text: `±${Charts.fmt(now.implied_1m_move_pct, 1)}% (±${Charts.fmt(now.implied_1m_move_points, 0)} points)` }),
        " over the next month. ",
        regime.within_implied_pct === null ? "" : `Since ${since}, NIFTY's month-ahead move stayed inside VIX's range ${regime.within_implied_pct}% of the time.`,
      ]),
      el("div", { class: "table-wrap" }, el("table", { class: "compact" }, [
        el("thead", {}, el("tr", {}, ["VIX that day", "Sessions", "NIFTY, next 5 sessions", "NIFTY, next 21 sessions", "Typical 21-session move", "Inside VIX's range"]
          .map((h) => el("th", { text: h })))),
        el("tbody", {}, rows),
      ])),
      el("p", { class: "hint", text: `${regime.note} Averages of the past, not a forecast.` }),
    ]),
    { span: 2 },
  );
}

/* --- expiry days -------------------------------------------------------------------- */

function expiryCard(study, loading, pick, current) {
  const controls = chipRow(ANALYSIS_EXPIRY, current, pick, "Which expiry");
  let body;
  if (!study) {
    body = el("p", { class: "placeholder", text: loading
      ? "Working out every expiry day from the stored minute prices - a few seconds the first time…"
      : "Not loaded yet." });
  } else if (!study.available) {
    body = el("p", { class: "info-line", text: study.note });
  } else if (!study.expiries) {
    const skipped = Object.entries(study.skipped || {}).map(([why, n]) => `${n} ${why}`).join(", ");
    body = el("p", { class: "info-line", text: `No expiry day could be studied (${study.estimated_expiries} estimated; left out: ${skipped || "none"}). ${study.note}` });
  } else {
    const m = study.move;
    const s = study.straddle;
    const skipped = Object.entries(study.skipped || {}).map(([why, n]) => `${n} (${why})`).join(", ");
    const decay = el("div", { class: "chart-body" });
    const recent = study.recent.map((r) => [
      cell(longDate(r.day)),
      cell(r.weekday.slice(0, 3)),
      changeCell(r.move_pct),
      cell(r.range_pct === null ? "" : `${Charts.fmt(r.range_pct, 2)}%`, "num"),
      cell(Charts.fmt(r.strike, 0), "num"),
      cell(Charts.fmt(r.entry, 1), "num"),
      cell(`${Charts.fmt(r.exit, 1)}${r.intrinsic_exit ? "*" : ""}`, "num"),
      el("td", { class: `num ${toneOf(r.seller_points)}`, text: signedPoints(r.seller_points) }),
    ]);
    const years = study.by_year.map((y) => [
      cell(y.year), cell(y.expiries, "num"), cell(Charts.fmt(y.avg_entry_points, 1), "num"),
      cell(y.seller_win_pct === null ? "" : `${y.seller_win_pct}%`, "num"),
      el("td", { class: `num ${toneOf(y.avg_seller_points)}`, text: signedPoints(y.avg_seller_points) }),
    ]);
    body = el("div", {}, [
      statGridOf([
        ["Expiry days studied", study.expiries, { delta: `${longDate(study.first)} – ${longDate(study.last)}` }],
        ["Move on expiry day", m.expiry_avg_abs_pct === null ? "—" : `${Charts.fmt(m.expiry_avg_abs_pct, 2)}%`,
          { delta: `other days ${Charts.fmt(m.other_avg_abs_pct, 2)}% (average size)` }],
        ["High–low range", m.expiry_avg_range_pct === null ? "—" : `${Charts.fmt(m.expiry_avg_range_pct, 2)}%`,
          { delta: `other days ${Charts.fmt(m.other_avg_range_pct, 2)}%` }],
        ["Closed within ±0.5%", m.expiry_within_half_pct === null ? "—" : `${m.expiry_within_half_pct}%`,
          { delta: `other days ${m.other_within_half_pct ?? "—"}%` }],
        [`ATM straddle at ${study.entry_time}`, `${Charts.fmt(s.avg_entry_points, 1)} pts`,
          { delta: `${Charts.fmt(s.avg_entry_pct, 2)}% of the index · worth ${Charts.fmt(100 - s.avg_decay_pct, 0)}% of that at ${study.exit_time}` }],
        ["Straddle seller won", `${s.seller_win_pct}%`,
          { tone: s.avg_seller_points > 0 ? "up" : "down",
            delta: `average ${signedPoints(s.avg_seller_points)} pts, median ${signedPoints(s.median_seller_points)}` }],
        ["Worst day for the seller", `${signedPoints(s.worst.points)} pts`,
          { tone: "down", delta: `${longDate(s.worst.day)} (index ${signedPct(s.worst.move_pct)})` }],
      ]),
      el("div", { class: "chart-row" }, [
        chartCard("How the straddle lost value through the day",
          `Average of the ${study.entry_time} ATM straddle's value, in % of what it was at ${study.entry_time}`, decay),
        chartCard("By year", "Selling the ATM straddle at entry, buying back at exit",
          el("div", { class: "table-wrap" }, el("table", { class: "compact" },
            table(["Year", "Expiries", "Straddle (pts)", "Seller won", "Average (pts)"], years, "No years.")))),
      ]),
      chartCard(`Latest ${study.recent.length} expiry days`, "Index move vs previous close; straddle prices in index points",
        el("div", { class: "table-wrap" }, el("table", { class: "compact" },
          table(["Day", "", "Index", "Range", "Strike", `Straddle ${study.entry_time}`, `At ${study.exit_time}`, "Seller"], recent, "None.")))),
      el("p", { class: "hint", text:
        `${study.note} ${study.estimated_expiries} expiry days estimated${skipped ? `; left out: ${skipped}` : ""}.` +
        (s.intrinsic_exits ? ` * ${s.intrinsic_exits} day(s): the strike left the stored ATM±10 range, so its intrinsic value is used.` : "") +
        " What happened, not a forecast - before brokerage, taxes and slippage." }),
    ]);
    body.dataset.decay = "1";
    body._decay = { node: decay, points: study.decay_curve };
  }
  return chartCard(`Expiry days - ${current === "SENSEX" ? "SENSEX" : "NIFTY"}`,
    "How the index and the ATM straddle behaved on weekly expiry days (stored minute prices)",
    el("div", {}, [controls, body]), { span: 2 });
}

/* --- seasonality and gaps ----------------------------------------------------------- */

function seasonalCard(season, bars) {
  if (!season || !season.available) return null;
  const gaps = season.gaps;
  const weekdays = el("div", { class: "chart-body" });
  const months = el("div", { class: "chart-body" });
  bars.push([weekdays, season.weekdays.map((d) => ({
    label: d.label, value: d.average_pct, display: signedPct(d.average_pct, 3),
    tip: [["Sessions", d.count], ["Up days", `${d.up_pct}%`]],
  }))]);
  bars.push([months, season.months.map((d) => ({
    label: d.label, value: d.average_pct, display: signedPct(d.average_pct, 2),
    tip: [["Years", d.count], ["Up years", `${d.up_pct}%`]],
  }))]);
  return el("div", { class: "chart-row" }, [
    chartCard("NIFTY by weekday", `Average daily change since ${season.since.slice(0, 4)}`, weekdays),
    chartCard("NIFTY by month", `Average monthly change since ${season.since.slice(0, 4)}`, months),
    chartCard("Opening gaps", `NIFTY, last ${Charts.fmt(gaps.sessions, 0)} sessions (since ${longDate(gaps.since)})`, el("div", {}, [
      statGridOf([
        [`Gap-up opens (≥${gaps.threshold_pct}%)`, gaps.gap_up.days,
          { tone: "up", delta: `${gaps.gap_up.share_pct ?? "—"}% of sessions · ${gaps.gap_up.filled_pct ?? "—"}% filled the same day` }],
        [`Gap-down opens (≥${gaps.threshold_pct}%)`, gaps.gap_down.days,
          { tone: "down", delta: `${gaps.gap_down.share_pct ?? "—"}% of sessions · ${gaps.gap_down.filled_pct ?? "—"}% filled the same day` }],
      ]),
      el("p", { class: "hint", text: gaps.note }),
    ])),
  ]);
}

/* --- sectors ------------------------------------------------------------------------ */

function sectorCard(data, sort, pick) {
  if (!data) return null;
  if (!data.available) return chartCard("Sectors", "NSE end-of-day file", el("p", { class: "info-line", text: data.note }));
  const median = (s, key) => (s[key] && s[key].median_pct !== null ? s[key].median_pct : null);
  const sorted = [...data.sectors].sort((a, b) => (median(b, sort) ?? -1e9) - (median(a, sort) ?? -1e9));
  const periodCell = (s, key) => {
    const v = median(s, key);
    const td = changeCell(v);
    if (s[key]) td.title = `${s[key].up} up, ${s[key].down} down`;
    return td;
  };
  const unavailable = data.periods.filter((p) => !p.available).map((p) => p.key);
  return chartCard("Sectors", `Median change of each sector's stocks · ${data.universe} · closes of ${longDate(data.as_of)}`, el("div", {}, [
    el("div", { class: "row-actions" }, [el("span", { class: "hint", text: "Sort by" }),
      chipRow(data.periods.map((p) => [p.key, p.key]), sort, pick, "Sort sectors by")]),
    el("div", { class: "table-wrap" }, el("table", { class: "compact" }, table(
      ["Sector", "Stocks", "1 day", "5 days", "20 days"],
      sorted.map((s) => [cell(s.sector), cell(s.stocks, "num"), periodCell(s, "1D"), periodCell(s, "5D"), periodCell(s, "20D")]),
      "No sector has enough stocks with prices."))),
    el("p", { class: "hint", text: data.note + (unavailable.length
      ? ` ${unavailable.join(" and ")} need more stored sessions (${data.sessions_stored} so far).` : "") }),
  ]), { span: 2 });
}

/* --- the view ------------------------------------------------------------------------ */

async function renderMarketAnalysis() {
  const box = document.getElementById("market-view-analysis");
  if (!box) return;
  const a = analysisState();
  const redraw = () => { state.signatures[box.id] = null; renderMarketAnalysis().catch((e) => showViewError(box, e)); };
  const [overview, chart, sectorData] = await Promise.all([
    analysisFetch("indices", "/api/analysis/indices"),
    analysisFetch(`chart:${a.symbol}:${a.period}`, `/api/analysis/chart?symbol=${a.symbol}&period=${a.period}`).catch(() => null),
    analysisFetch("sectors", "/api/analysis/sectors").catch(() => null),
  ]);
  const pickSort = (key) => { a.sort = key; redraw(); };

  if (!overview.available) {
    commit(box, [el("p", { class: "info-line", text: overview.note }), sectorCard(sectorData, a.sort, pickSort)],
      [overview, sectorData, a.sort]);
    return;
  }

  const expiryKey = `expiry:${a.expiry}`;
  const study = analysisInBackground(expiryKey, `/api/analysis/expiry?underlying=${a.expiry}`, redraw);
  const loading = Boolean(a.loading[expiryKey]);

  const chartBody = el("div", { class: "chart-body" });
  const chartName = (ANALYSIS_INDICES.find(([k]) => k === a.symbol) || [a.symbol, a.symbol])[1];
  const expiryBox = expiryCard(study, loading, (key) => { a.expiry = key; redraw(); }, a.expiry);
  const bars = [];
  const children = [
    el("div", { class: "info-line" }, [
      el("span", { class: overview.live ? "pill ok" : "pill" }, [el("span", { class: "dot" }),
        overview.live ? `Live · ${overview.live_as_of}` : "Stored history"]),
      `${overview.live ? "Up to today" : `Closes up to ${longDate(overview.as_of)}`}. ${overview.note} ` +
        "What happened in the past - not a forecast or advice.",
    ]),
    el("div", { class: "ix-grid" }, overview.indices.map(indexCard)),
    chartCard(`${chartName} with its 50- and 200-day averages`, chart ? `${chart.points.length} points${chart.every > 1 ? ` (one every ${chart.every} sessions)` : ""}` : "", el("div", {}, [
      el("div", { class: "row-actions" }, [
        chipRow(ANALYSIS_INDICES, a.symbol, (key) => { a.symbol = key; redraw(); }, "Index"),
        chipRow(ANALYSIS_PERIODS, a.period, (key) => { a.period = key; redraw(); }, "Period"),
      ]),
      legend([[chartName, "--accent"], ["50-day average", "--warn"], ["200-day average", "--accent-2"]]),
      chartBody,
    ]), { span: 2 }),
    vixCard(overview.vix_regime),
    expiryBox,
    seasonalCard(overview.seasonality, bars),
    sectorCard(sectorData, a.sort, pickSort),
  ];
  const drawn = commit(box, children, [overview, chart, sectorData, study, loading, a.symbol, a.period, a.expiry, a.sort]);
  if (!drawn) return;
  // Charts measure their box, so they are drawn once it is in the page.
  setTimeout(() => {
    if (chart) {
      Charts.line(chartBody, chart.points.map((p) => ({ x: p.date, y: p.close, sma50: p.sma50, sma200: p.sma200 })), {
        height: 280, label: chartName, color: "accent", xFormat: (d) => (a.period === "6M" || a.period === "1Y" ? Charts.shortDate(d) : d.slice(0, 7)),
        overlays: [{ key: "sma50", label: "50-day avg", color: "warn" }, { key: "sma200", label: "200-day avg", color: "accent2" }],
      });
    }
    const decay = expiryBox.querySelector("[data-decay]");
    if (decay && decay._decay) {
      Charts.line(decay._decay.node, decay._decay.points.map((p) => ({ x: p.time, y: p.pct_of_entry })), {
        height: 200, label: "Straddle value", format: (v) => `${Charts.fmt(v, 0)}%`, color: "accent", baseline: 0,
      });
    }
    for (const [node, items] of bars) Charts.hbars(node, items, { labelWidth: 90 });
  }, 0);
}
