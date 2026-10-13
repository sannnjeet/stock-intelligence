/* The ETFs tab: the screener (every NSE ETF against its NAV - premium / discount, momentum,
 * distance from the 52-week high, liquidity, by kind) and one ETF's analysis (price vs NAV,
 * tracking against its index, liquidity, returns, chart, the most traded of its kind and an
 * AI report). Premium / discount alerts are price alerts (price_alerts.js).
 * Server: backend/api/routes/etf.py, backend/analysis/etf.py, etf_service.py. */

const ETF_KEY = "etfs.v1";
const ETF_RANKS = [
  ["discount", "Biggest discount to NAV"],
  ["premium", "Biggest premium to NAV"],
  ["momentum", "Momentum (3M, 6M, 1Y)"],
  ["near_high", "Nearest its 52-week high"],
  ["traded", "Most traded"],
  ["r_1M", "1-month return"],
  ["r_1Y", "1-year return"],
];
const ETF_VIEW_TONE = { cheap: "up", fair: "warn", rich: "down", tight: "up", acceptable: "warn", poor: "down",
  liquid: "up", adequate: "warn", thin: "down", up: "up", sideways: "warn", down: "down", unclear: "muted" };
const ETF_CALL_TONE = { Accumulate: "up", Hold: "warn", Avoid: "down" };

function etfState() {
  if (!state.etf) {
    let saved = {};
    try { saved = JSON.parse(localStorage.getItem(ETF_KEY) || "{}") || {}; } catch (error) { saved = {}; }
    state.etf = {
      view: saved.view || "screener", symbol: saved.symbol || null, q: saved.symbol || "",
      kinds: saved.kinds || [], liquidOnly: saved.liquidOnly !== false, navOnly: saved.navOnly !== false,
      rank: saved.rank || "discount", search: "", showAll: false, period: "1Y",
      screener: null, screenerLoading: false, screenerError: null, pricesJob: null,
      data: null, loading: false, error: null, reportJob: null, reportError: null,
    };
  }
  return state.etf;
}

function etfSave(st) {
  try {
    localStorage.setItem(ETF_KEY, JSON.stringify({ view: st.view, symbol: st.symbol, kinds: st.kinds,
      liquidOnly: st.liquidOnly, navOnly: st.navOnly, rank: st.rank }));
  } catch (error) { /* a remembered view is a convenience */ }
}

function etfPct(value, digits = 2) {
  return value === null || value === undefined ? "—" : `${value > 0 ? "+" : ""}${Charts.fmt(value, digits)}%`;
}

function etfTone(value) {
  return value === null || value === undefined ? "" : value > 0 ? "up" : value < 0 ? "down" : "";
}

/* The premium shown for a line: today's (estimated) when there is a live price, else at the last close. */
function etfPremium(r) {
  return r.premium_live_pct !== null && r.premium_live_pct !== undefined ? r.premium_live_pct : r.premium_close_pct;
}

function etfPremiumText(value) {
  if (value === null || value === undefined) return "—";
  return `${value < 0 ? "discount" : "premium"} ${Charts.fmt(Math.abs(value), 2)}%`;
}

/* A job's progress, asked every 2 seconds until it is done. */
function etfPoll(jobId, onStage, onDone) {
  const poll = async () => {
    let job;
    try {
      job = await getJson(`/api/etf/jobs/${jobId}`);
    } catch (error) {
      onDone({ status: "error", error: error.message });
      return;
    }
    if (job.status === "running") {
      onStage(job);
      setTimeout(poll, 2000);
    } else onDone(job);
  };
  setTimeout(poll, 1200);
}

async function etfLoadScreener(st, redraw) {
  st.screenerLoading = true;
  st.screenerError = null;
  redraw();
  try {
    st.screener = await getJson("/api/etf/screener");
    if (st.screener.prices_job && !st.pricesJob) etfFollowPrices(st, st.screener.prices_job, redraw);
  } catch (error) {
    st.screenerError = error.message;
  }
  st.screenerLoading = false;
  redraw();
}

function etfFollowPrices(st, jobId, redraw) {
  st.pricesJob = { id: jobId, stage: "Starting" };
  redraw();
  etfPoll(jobId, (job) => {
    st.pricesJob = { id: jobId, stage: job.stage, seconds: job.seconds };
    const line = document.getElementById("etf-prices-stage");
    if (line) line.textContent = `${job.stage || "Working"} · ${job.seconds} s`;
  }, (job) => {
    st.pricesJob = null;
    st.pricesResult = job.status === "done" ? job.result : null;
    st.screenerError = job.status === "done" ? null : (job.error || "The prices were not fetched.");
    etfLoadScreener(st, redraw);
  });
}

async function etfFetchPrices(st, redraw) {
  try {
    const started = await postJson("/api/etf/fetch-prices", {});
    if (started.job) etfFollowPrices(st, started.job, redraw);
  } catch (error) {
    st.screenerError = error.message;
    redraw();
  }
}

function etfOpen(st, symbol, redraw) {
  st.view = "analysis";
  st.q = symbol;
  etfAnalyse(st, symbol, redraw);
}

async function etfAnalyse(st, symbol, redraw) {
  const wanted = String(symbol || "").trim().toUpperCase();
  if (!wanted) return;
  Object.assign(st, { symbol: wanted, q: wanted, loading: true, error: null, data: null, reportError: null });
  etfSave(st);
  redraw();
  try {
    const data = await getJson(`/api/etf/${encodeURIComponent(wanted)}`);
    if (st.symbol !== wanted) return;
    st.data = data;
    if (data.running_job && !(st.reportJob && st.reportJob.id === data.running_job)) etfFollowReport(st, data.running_job, redraw);
  } catch (error) {
    if (st.symbol === wanted) st.error = error.message;
  }
  if (st.symbol === wanted) st.loading = false;
  redraw();
}

function etfFollowReport(st, jobId, redraw) {
  const symbol = st.symbol;
  st.reportJob = { id: jobId, stage: "Starting", seconds: 0 };
  redraw();
  etfPoll(jobId, (job) => {
    st.reportJob = { id: jobId, stage: job.stage, seconds: job.seconds };
    const line = document.getElementById("etf-report-stage");
    if (line) line.textContent = `${job.stage || "Working"} · ${job.seconds} s`;
  }, (job) => {
    st.reportJob = null;
    if (job.status === "done" && st.data && st.symbol === symbol) {
      st.data = { ...st.data, report: job.result, reports_today: (st.data.reports_today || 0) + 1 };
    } else if (job.status !== "done") st.reportError = job.error || "The report was not written.";
    redraw();
  });
}

async function etfStartReport(st, redraw) {
  st.reportError = null;
  try {
    const started = await postJson(`/api/etf/${encodeURIComponent(st.symbol)}/report`, {});
    etfFollowReport(st, started.job, redraw);
  } catch (error) {
    st.reportError = error.message;
    redraw();
  }
}

/* --- the screener ----------------------------------------------------- */

function etfFiltered(st) {
  const s = st.screener;
  const q = st.search.trim().toLowerCase();
  let rows = (s.rows || []).filter((r) => r.has_prices
    && (!st.kinds.length || st.kinds.includes(r.kind))
    && (!st.liquidOnly || (r.value_20d_cr || 0) >= s.liquid_crore)
    && (!st.navOnly || r.nav !== null)
    && (!q || r.symbol.toLowerCase().includes(q) || (r.name || "").toLowerCase().includes(q)));
  const key = {
    discount: (r) => etfPremium(r) ?? Infinity,
    premium: (r) => -(etfPremium(r) ?? -Infinity),
    momentum: (r) => -(r.momentum_pct ?? -Infinity),
    near_high: (r) => -(r.from_high_pct ?? -Infinity),
    traded: (r) => -(r.value_20d_cr ?? -Infinity),
    r_1M: (r) => -(r.r_1M ?? -Infinity),
    r_1Y: (r) => -(r.r_1Y ?? -Infinity),
  }[st.rank] || ((r) => r.symbol);
  rows = rows.map((r) => [key(r), r]).sort((a, b) => a[0] - b[0]).map(([, r]) => r);
  return rows;
}

function etfScreenerView(st, redraw) {
  const s = st.screener;
  if (!s && (st.screenerLoading || !st.screenerError)) return [skeleton(8)];
  if (!s) return [el("p", { class: "warn-line", text: `Could not load the screener: ${st.screenerError}` })];
  const rows = etfFiltered(st);
  const shown = st.showAll ? rows : rows.slice(0, 100);
  const kindChips = el("div", { class: "chips" }, [
    el("button", { class: `chip${st.kinds.length ? "" : " on"}`, type: "button", text: "All kinds",
      onclick: () => { st.kinds = []; etfSave(st); redraw(); } }),
    ...(s.kinds || []).map((kind) => el("button", { class: `chip${st.kinds.includes(kind) ? " on" : ""}`, type: "button", text: kind,
      onclick: () => { st.kinds = st.kinds.includes(kind) ? st.kinds.filter((k) => k !== kind) : [...st.kinds, kind]; etfSave(st); redraw(); } })),
  ]);
  const rank = el("select", { class: "text-input", "aria-label": "Rank by",
    onchange: (event) => { st.rank = event.target.value; etfSave(st); redraw(); } },
    ETF_RANKS.map(([value, text]) => el("option", { value, text, selected: st.rank === value ? "selected" : null })));
  const checkbox = (label, key, title) => el("label", { class: "check", title }, [
    el("input", { type: "checkbox", checked: st[key] ? "checked" : null,
      onchange: (event) => { st[key] = event.target.checked; etfSave(st); redraw(); } }), ` ${label}`]);
  const filters = el("div", { class: "row-actions etf-filters" }, [
    el("input", { class: "text-input etf-find", type: "search", placeholder: "Find an ETF (symbol or name)", value: st.search,
      "aria-label": "Find an ETF", oninput: debounce((event) => { st.search = event.target.value; st.refocus = true; redraw(); }, 300) }),
    el("span", { class: "hint", text: "Rank by" }), rank,
    checkbox(`Liquid only (≥ ₹${Charts.fmt(s.liquid_crore, 1)} cr a day)`, "liquidOnly", "Average traded value of the last 20 sessions"),
    checkbox("With a NAV", "navOnly", "ETFs whose NAV AMFI's file has"),
  ]);
  const missing = s.count - s.with_prices;
  const fetchLine = st.pricesJob
    ? el("div", {}, [el("p", { class: "info-line", id: "etf-prices-stage", text: `${st.pricesJob.stage || "Working"}` }),
      el("p", { class: "hint", text: "Fetching from Dhan / Upstox, one ETF after another - the screener refreshes when it is done." })])
    : missing > 0 ? el("p", { class: "info-line" }, [
      el("span", { text: `${missing} of ${s.count} ETFs have no prices stored yet${s.can_fetch ? "" : " (fetching them needs a Dhan or Upstox token)"}. ` }),
      s.can_fetch ? el("button", { class: "btn-small", type: "button", text: `Fetch their prices`,
        title: "Daily candles from Dhan / Upstox, six years each - 10-20 minutes the first time; then kept up to date each evening",
        onclick: () => etfFetchPrices(st, redraw) }) : null]) : null;
  const table_ = el("div", { class: "table-wrap" }, el("table", { class: "compact etf-table" }, table(
    ["#", "ETF", "Kind", "Price", "NAV", "Premium / discount", "1M", "3M", "1Y", "Momentum", "From 52w high", "Traded ₹ cr/day", ""],
    shown.map((r, i) => {
      const premium = etfPremium(r);
      return [
        cell(i + 1, "num hint"),
        el("td", {}, [el("button", { class: "sym", type: "button", text: r.symbol, title: "Open its analysis",
          onclick: () => etfOpen(st, r.symbol, redraw) }), el("div", { class: "hint small etf-name", text: r.name })]),
        cell(r.kind, "hint small"),
        el("td", { class: "num" }, [
          el("span", { ...tickAttrs(`eq:${r.symbol}`, "last", "inr"), text: r.price == null ? "—" : `₹${Charts.fmt(r.price, 2)}` }),
          r.change_pct != null ? el("div", { class: `small ${etfTone(r.change_pct)}`, ...tickAttrs(`eq:${r.symbol}`, "change_pct"),
            text: etfPct(r.change_pct) }) : null]),
        el("td", { class: "num", title: r.nav_date ? `AMFI NAV of ${r.nav_date}` : "No NAV in AMFI's file" },
          r.nav == null ? "—" : `₹${Charts.fmt(r.nav, 2)}`),
        el("td", { class: `num ${etfTone(premium === null ? null : -premium)}`,
          title: r.premium_live_pct != null ? `Now, against today's NAV ${r.premium_estimated ? "estimated from its index's move" : "(the last NAV as it is)"}; at the last close ${etfPct(r.premium_close_pct, 2)}`
            : r.premium_close_pct != null ? `At the close of ${r.nav_date}` : null },
          [etfPremiumText(premium), r.premium_estimated && r.premium_live_pct != null ? el("span", { class: "hint small", text: " est." }) : null]),
        changeCell(r.r_1M), changeCell(r.r_3M), changeCell(r.r_1Y), changeCell(r.momentum_pct),
        el("td", { class: "num" }, r.from_high_pct == null ? "—" : etfPct(r.from_high_pct)),
        el("td", { class: "num" }, r.value_20d_cr == null ? "—" : Charts.fmt(r.value_20d_cr, 2)),
        el("td", {}, el("button", { class: "btn-small", type: "button", text: "🔔", title: "Alert me on Telegram at a discount (or premium) to its NAV",
          onclick: () => paOpenDialog(r.symbol, "discount_below") })),
      ];
    }), "No ETF matches - widen the filters.")));
  return [
    el("p", { class: "hint", text: [`${s.count} NSE ETFs`, `${s.with_prices} with prices stored`, `${s.with_nav} with a NAV`,
      s.nav_date ? `NAVs of ${longDate(s.nav_date)} (AMFI)` : "no NAVs yet",
      s.live ? (s.market_open ? "live prices" : "last prices - market closed") : "closing prices (no live source)"].join(" · ") }),
    s.note ? el("p", { class: "warn-line", text: s.note }) : null,
    st.screenerError ? el("p", { class: "warn-line", text: st.screenerError }) : null,
    st.pricesResult ? el("p", { class: "hint", text: `Fetched ${st.pricesResult.fetched} of ${st.pricesResult.symbols} ETFs' prices${st.pricesResult.failed_count ? ` - ${st.pricesResult.failed_count} could not be fetched` : ""}.` }) : null,
    fetchLine,
    filters,
    kindChips,
    el("p", { class: "hint small", text: "Premium / discount: the price against the NAV - now against today's NAV estimated from AMFI's last NAV and the move today of what it follows (NIFTY 50, SENSEX, BANK NIFTY, FIN NIFTY, MIDCAP SELECT, MCX gold / silver: marked est.), else at the last close. A discount (green) means it costs less than what it holds." }),
    table_,
    rows.length > shown.length ? el("button", { class: "btn-small", type: "button", text: `Show all ${rows.length}`, onclick: () => { st.showAll = true; redraw(); } }) : null,
  ];
}

/* --- one ETF ------------------------------------------------------------ */

function etfReportView(saved) {
  const x = saved.report || {};
  const v = x.verdict || {};
  const t = x.trend || {};
  const part = (title, p, extra) => el("div", { class: "sa-rsec" }, [
    el("div", { class: "sa-rsec-head" }, [el("b", { text: title }),
      el("span", { class: `sa-outlook small tone-${ETF_VIEW_TONE[p.view] || "muted"}`, text: p.view || "unclear" })]),
    p.summary ? el("p", { text: p.summary }) : null, extra || null, saReportList(p.points)]);
  const at = saved.created_at ? new Date(saved.created_at) : null;
  return el("div", { class: "sa-report" }, [
    el("div", { class: `sa-verdict tone-${ETF_CALL_TONE[v.call] || "muted"}` }, [
      el("div", { class: "sa-verdict-call", text: v.call || "—" }),
      el("div", { class: "sa-verdict-body" }, [
        v.one_line ? el("div", { class: "sa-verdict-line", text: v.one_line }) : null,
        el("div", { class: "sa-conviction" }, [el("span", { text: `Conviction ${v.conviction ?? "—"}/10` }),
          el("span", { class: "sa-conviction-bar" }, el("i", { style: `width:${(v.conviction || 0) * 10}%` }))]),
      ]),
    ]),
    el("div", { class: "sa-rgrid" }, [
      part("Premium / discount", x.premium || {}),
      part("Tracking", x.tracking || {}),
      part("Liquidity", x.liquidity || {}),
      part("Trend", t, el("div", { class: "sa-rtech" }, [
        t.support && t.support.length ? el("span", { class: "sa-levels" }, [el("b", { text: "Support: " }), ...t.support.map((p) => el("span", { class: "chip", text: `₹${Charts.fmt(p, 2)}` }))]) : null,
        t.resistance && t.resistance.length ? el("span", { class: "sa-levels" }, [el("b", { text: "Resistance: " }), ...t.resistance.map((p) => el("span", { class: "chip", text: `₹${Charts.fmt(p, 2)}` }))]) : null])),
    ]),
    x.alternatives && x.alternatives.length ? el("div", { class: "sa-rsec" }, [el("b", { text: "Better of its kind" }),
      el("ul", {}, x.alternatives.map((a) => el("li", {}, [el("b", { text: a.symbol }), ` - ${a.why}`])))]) : null,
    x.risks && x.risks.length ? el("div", { class: "sa-rsec" }, [el("b", { text: "Risks" }), saReportList(x.risks)]) : null,
    x.data_gaps && x.data_gaps.length ? el("div", { class: "sa-gaps" }, [el("b", { text: "Not in the data" }), saReportList(x.data_gaps)]) : null,
    saved.note ? el("p", { class: "warn-line", text: saved.note }) : null,
    el("p", { class: "hint small", text: `Written by ${saved.by} (${saved.model})${at ? ` ${longDate(at.toISOString().slice(0, 10))} ${at.toLocaleTimeString("en-IN", { hour: "2-digit", minute: "2-digit" })}` : ""}` }),
    el("p", { class: "hint small sa-disclaimer", text: "An AI's opinion from the figures shown - not investment advice, not from a SEBI-registered adviser, and it can be wrong." }),
  ]);
}

function etfReportCard(st, redraw) {
  const d = st.data;
  const running = st.reportJob;
  return chartCard("AI report", d.report ? "the latest, kept" : "", el("div", { class: "sa-research" }, [
    el("p", { class: "hint", text: d.writer
      ? `A blunt view of this ETF - premium or discount against its own usual, tracking, liquidity, trend, a better ETF of its kind if there is one, risks and Accumulate / Hold / Avoid. By ${d.writer}; about a minute. ${d.reports_today || 0} of ${d.reports_per_day} today.`
      : "Needs an AI key on the server: GEMINI_API_KEY in .env (free at aistudio.google.com/app/apikey). Never paste a key anywhere else." }),
    el("div", { class: "row-actions" }, [el("button", { class: "btn primary", type: "button", text: d.report ? "Write a new report" : "Write the AI report",
      disabled: running || !d.writer || d.reports_today >= d.reports_per_day ? "disabled" : null, onclick: () => etfStartReport(st, redraw) })]),
    st.reportError ? el("p", { class: "warn-line", text: st.reportError }) : null,
    running ? el("div", {}, [el("p", { class: "info-line", id: "etf-report-stage", text: `${running.stage || "Working"} · ${running.seconds || 0} s` }), skeleton(3)]) : null,
    d.report ? etfReportView(d.report) : running ? null : el("p", { class: "placeholder", text: "No report on this ETF yet." }),
  ]));
}

function etfAnalysisView(st, redraw, chartBody, premiumBody) {
  const listId = "etf-symbols";
  const options = el("datalist", { id: listId }, ((st.screener || {}).rows || []).map((r) => el("option", { value: r.symbol, label: r.name })));
  const search = el("div", { class: "row-actions sa-search" }, [
    el("input", { class: "text-input", type: "search", list: listId, placeholder: "ETF: NSE symbol (e.g. NIFTYBEES, GOLDBEES)",
      value: st.q, "aria-label": "ETF", autocomplete: "off", oninput: (event) => { st.q = event.target.value; },
      onkeydown: (event) => { if (event.key === "Enter") etfAnalyse(st, event.target.value, redraw); } }),
    options,
    el("button", { class: "btn primary", type: "button", text: st.loading ? "Analysing…" : "Analyse", disabled: st.loading ? "disabled" : null,
      onclick: () => etfAnalyse(st, st.q, redraw) }),
  ]);
  const d = st.data;
  if (st.error) return [search, el("p", { class: "warn-line", text: st.error })];
  if (st.loading) return [search, el("p", { class: "hint", text: `Analysing ${st.symbol}… (the first time, its prices are fetched)` }), skeleton(6)];
  if (!d) return [search, el("p", { class: "placeholder", text: "Type an ETF's symbol, or pick one in the screener." })];
  const e = d.etf;
  const f = d.figures || {};
  const pr = d.premium || {};
  const live = pr.live;
  const close = pr.close;
  const sum = pr.summary;
  const liq = d.liquidity || {};
  const tr = d.tracking;
  const price = (d.live && d.live.last) || f.close;
  const header = el("div", { class: "sa-head" }, [
    el("div", {}, [
      el("h3", { text: e.name || e.symbol }),
      el("p", { class: "hint", text: [e.symbol, e.kind, e.follows ? `follows ${e.follows.name}` : null, e.amc, e.isin].filter(Boolean).join(" · ") }),
      el("div", { class: "row-actions" }, [
        el("button", { class: "btn-small", type: "button", text: "🔔 Discount alert", title: "A Telegram message when it trades at a discount to its NAV",
          onclick: () => paOpenDialog(e.symbol, "discount_below") }),
        el("button", { class: "btn-small", type: "button", text: "🔔 Premium alert", title: "A Telegram message when it trades at a premium to its NAV",
          onclick: () => paOpenDialog(e.symbol, "premium_above") }),
        el("button", { class: "btn-small", type: "button", text: "🔔 Price alert", onclick: () => paOpenDialog(e.symbol) }),
      ]),
    ]),
    price ? el("div", { class: "sa-price" }, [
      el("div", { class: "sa-close", ...tickAttrs(`eq:${e.symbol}`, "last", "inr"), text: `₹${Charts.fmt(price, 2)}` }),
      d.live && d.live.change_pct != null
        ? el("div", {}, [el("span", { class: etfTone(d.live.change_pct), ...tickAttrs(`eq:${e.symbol}`, "change_pct"),
            text: etfPct(d.live.change_pct) }), el("span", { class: "hint", text: ` today${d.market_open ? "" : " (market closed)"}` })])
        : el("div", { class: "hint", text: f.as_of ? `close of ${longDate(f.as_of)}` : "" }),
    ]) : null,
  ]);
  const navGrid = statGridOf([
    ["NAV (AMFI)", d.nav ? `₹${Charts.fmt(d.nav.nav, 4)}` : "—", { small: true, delta: d.nav ? `of ${longDate(d.nav.date)}` : (d.nav_note || "") }],
    ["Now vs NAV", live ? etfPremiumText(live.premium_pct) : "—", { small: true, tone: live ? (live.premium_pct < 0 ? "up" : live.premium_pct > 0.5 ? "down" : null) : null,
      delta: live ? `vs ₹${Charts.fmt(live.nav, 2)}${live.estimated ? " (estimated)" : ""}` : "no live price", title: live ? live.basis : null }],
    ["At the last close", close ? etfPremiumText(close.premium_pct) : "—", { small: true, delta: close ? `${longDate(close.date)}: ₹${Charts.fmt(close.close, 2)} vs NAV ₹${Charts.fmt(close.nav, 2)}` : "" }],
    ["Its usual", sum ? etfPremiumText(sum.median) : "—", { small: true, delta: sum ? `median of ${sum.days} days · ${etfPct(sum.lowest)} to ${etfPct(sum.highest)}` : "too few NAVs kept yet" }],
  ]);
  const returns = statGridOf([
    ...SA_PERIODS.map(([key, label]) => [label, etfPct((f.returns_pct || {})[key]), { small: true, cls: etfTone((f.returns_pct || {})[key]) }]),
    ["52-week high / low", f.high_52w ? `₹${Charts.fmt(f.high_52w, 2)} / ₹${Charts.fmt(f.low_52w, 2)}` : "—", { small: true, delta: `${etfPct(f.from_high_pct)} from the high` }],
    ["Volatility (1 year)", f.volatility_1y_pct == null ? "—" : `${Charts.fmt(f.volatility_1y_pct, 1)}%`, { small: true }],
  ]);
  const liquidity = statGridOf([
    ["Traded a day (20 days)", liq.value_20d_cr == null ? "—" : `₹${Charts.fmt(liq.value_20d_cr, 2)} cr`, { small: true,
      tone: liq.value_20d_cr == null ? null : liq.value_20d_cr >= liq.liquid_crore ? "up" : "warn", delta: `1 year: ₹${Charts.fmt(liq.value_1y_cr, 2)} cr` }],
    ["Volume (20 days)", liq.volume_20d == null ? "—" : Charts.fmt(liq.volume_20d, 0), { small: true, delta: `traded ${liq.traded_days_20d ?? "—"} of 20 days` }],
    ["Volume today", liq.volume_today == null ? "—" : Charts.fmt(liq.volume_today, 0), { small: true, delta: liq.today_vs_20d_pct == null ? "" : `${liq.today_vs_20d_pct}% of a usual day` }],
    ["Bid / ask spread", liq.spread && liq.spread.spread_pct != null ? `${Charts.fmt(liq.spread.spread_pct, 3)}%` : "—", { small: true,
      delta: liq.spread ? `₹${Charts.fmt(liq.spread.bid, 2)} / ₹${Charts.fmt(liq.spread.ask, 2)}` : "no order book in the quote" }],
  ]);
  const tracking = tr ? statGridOf([
    ["ETF vs index (1 year)", `${etfPct(tr.etf_return_pct)} vs ${etfPct(tr.index_return_pct)}`, { small: true, delta: `${tr.from} to ${tr.to} · ${tr.basis}` }],
    ["Difference", etfPct(tr.difference_pct), { small: true, cls: etfTone(tr.difference_pct), delta: `${etfPct(tr.difference_a_year_pct)} a year (dividends count for the ETF)` }],
    ["Tracking error", `${Charts.fmt(tr.tracking_error_pct, 2)}%`, { small: true, tone: tr.tracking_error_pct < 0.5 ? "up" : tr.tracking_error_pct < 2 ? "warn" : "down",
      delta: "yearly spread of daily differences" }],
  ]) : el("p", { class: "hint", text: d.tracking_note || "Tracking could not be measured." });
  const periodChips = el("div", { class: "chips" }, ["1Y", "5Y"].map((key) => el("button", { class: `chip${st.period === key ? " on" : ""}`, type: "button", text: key,
    onclick: () => { st.period = key; redraw(); } })));
  const peers = (d.peers || []).length ? el("div", { class: "table-wrap" }, el("table", { class: "compact" }, table(
    ["ETF", "Price", "Premium / discount", "1M", "3M", "1Y", "Traded ₹ cr/day"],
    d.peers.map((r) => [
      el("td", {}, [el("button", { class: "sym", type: "button", text: r.symbol, onclick: () => etfAnalyse(st, r.symbol, redraw) }),
        el("div", { class: "hint small etf-name", text: r.name })]),
      el("td", { class: "num", ...tickAttrs(`eq:${r.symbol}`, "last", "inr") }, r.price == null ? "—" : `₹${Charts.fmt(r.price, 2)}`),
      el("td", { class: `num ${etfTone(etfPremium(r) == null ? null : -etfPremium(r))}` }, etfPremiumText(etfPremium(r))),
      changeCell(r.r_1M), changeCell(r.r_3M), changeCell(r.r_1Y),
      el("td", { class: "num" }, r.value_20d_cr == null ? "—" : Charts.fmt(r.value_20d_cr, 2)),
    ]), ""))) : el("p", { class: "hint", text: "No other ETF of its kind with prices stored." });
  return [
    search,
    header,
    d.prices_note ? el("p", { class: "hint", text: d.prices_note }) : null,
    d.nav_note ? el("p", { class: "warn-line", text: d.nav_note }) : null,
    chartCard("Price against NAV", live ? live.basis : "AMFI's daily NAV", navGrid),
    (pr.history || []).length > 1 ? chartCard("Premium (+) or discount (-) at each close", `${pr.history.length} days with both a close and a NAV kept`, premiumBody) : null,
    chartCard("Returns", f.as_of ? `to ${longDate(f.as_of)}` : "", f.available ? returns : el("p", { class: "warn-line", text: "No prices stored for this ETF yet." })),
    d.chart ? chartCard("Price", f.as_of ? `daily, to ${longDate(f.as_of)}` : "", el("div", {}, [periodChips, chartBody])) : null,
    el("div", { class: "chart-row" }, [
      chartCard("Tracking", e.follows ? `against ${e.follows.name}` : "", tracking),
      chartCard("Liquidity", "Can it be bought and sold near its NAV?", liquidity),
    ]),
    chartCard(`The most traded ${e.kind} ETFs`, "Compare before you pick", peers),
    etfReportCard(st, redraw),
  ];
}

/* --- the tab --------------------------------------------------------- */

async function renderEtfSection() {
  const body = document.getElementById("body-etfs");
  if (!body) return;
  const st = etfState();
  const redraw = () => { state.signatures[body.id] = null; renderEtfSection().catch((e) => showViewError(body, e)); };
  const tabs = el("div", { class: "chips etf-views" }, [["screener", "Screener"], ["analysis", "Analysis"]].map(([key, label]) =>
    el("button", { class: `chip${st.view === key ? " on" : ""}`, type: "button", text: label,
      onclick: () => { st.view = key; etfSave(st); redraw(); } })));
  if (!st.screener && !st.screenerLoading && !st.screenerError) etfLoadScreener(st, redraw);
  const chartBody = el("div", { class: "chart-body" });
  const premiumBody = el("div", { class: "chart-body" });
  const blocks = st.view === "screener" ? etfScreenerView(st, redraw) : etfAnalysisView(st, redraw, chartBody, premiumBody);
  const drawn = commit(body, [tabs, ...blocks], [st.view, st.screener, st.screenerLoading, st.screenerError, st.pricesJob && st.pricesJob.id,
    st.kinds, st.liquidOnly, st.navOnly, st.rank, st.search, st.showAll, st.data, st.loading, st.error, st.period,
    st.reportJob && st.reportJob.id, st.reportError]);
  if (st.refocus) {
    // Typing in the find box redraws the table: the box keeps the caret.
    st.refocus = false;
    const find = body.querySelector(".etf-find");
    if (find) { find.focus(); find.setSelectionRange(find.value.length, find.value.length); }
  }
  const d = st.data;
  if (drawn && st.view === "analysis" && d) {
    const points = (d.chart || {})[st.period] || [];
    if (points.length) setTimeout(() => Charts.line(chartBody, points.map((x) => ({ x: x.date, y: x.close, sma50: x.sma50, sma200: x.sma200 })), {
      height: 260, label: d.etf.symbol, color: "accent", xFormat: (day) => (st.period === "1Y" ? Charts.shortDate(day) : day.slice(0, 7)),
      format: (v) => `₹${Charts.fmt(v, 2)}`,
      overlays: [{ key: "sma50", label: "50-day avg", color: "warn" }, { key: "sma200", label: "200-day avg", color: "accent2" }],
    }), 0);
    const history = (d.premium || {}).history || [];
    if (history.length > 1) setTimeout(() => Charts.line(premiumBody, history.map((h) => ({ x: h.date, y: h.premium_pct })), {
      height: 200, label: "premium %", color: "accent2", xFormat: (day) => Charts.shortDate(day), format: (v) => `${Charts.fmt(v, 2)}%`,
    }), 0);
  }
  // A remembered ETF: analyse it on the first visit to the Analysis view.
  if (st.view === "analysis" && !d && !st.loading && !st.error && st.symbol && !st.tried) {
    st.tried = true;
    etfAnalyse(st, st.symbol, redraw);
  }
}
