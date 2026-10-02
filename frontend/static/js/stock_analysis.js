/* The Stock Analysis tab: search a stock, press Analyse, and see its price
 * summary (returns, range, trend, volatility, volume), chart, the last
 * week's news, filings, corporate actions, brokers' calls - and an AI
 * outlook on them (an outlook, never a buy or sell call).
 *
 * Loaded before app.js; uses its helpers (el, getJson, commit, statGridOf,
 * chartCard, table, cell, longDate, statusTag, state) only when called.
 */

"use strict";

const SA_KEY = "stock-analysis-v1";
const SA_PERIODS = [["1W", "1 week"], ["1M", "1 month"], ["3M", "3 months"], ["6M", "6 months"], ["1Y", "1 year"], ["3Y", "3 years"], ["5Y", "5 years"]];
const SA_OUTLOOK = {
  positive: ["Positive", "up"], mixed: ["Mixed", "warn"], negative: ["Negative", "down"], insufficient: ["Too little to go on", "muted"],
};

function saState() {
  if (!state.sa) {
    let saved = {};
    try { saved = JSON.parse(localStorage.getItem(SA_KEY) || "{}") || {}; } catch (error) { saved = {}; }
    state.sa = { q: saved.symbol || "", symbol: saved.symbol || null, data: null, ai: null, loading: false, aiLoading: false,
      error: null, period: "1Y", suggestions: [] };
  }
  return state.sa;
}

function saPct(value) {
  return value === null || value === undefined ? "—" : `${value > 0 ? "+" : ""}${Charts.fmt(value, 2)}%`;
}

function saTone(value) {
  return value > 0 ? "up" : value < 0 ? "down" : "";
}

async function saAnalyse(sa, symbol, redraw) {
  const pick = (symbol || "").trim().toUpperCase().split(/\s/)[0];
  if (!pick) return;
  Object.assign(sa, { symbol: pick, q: pick, data: null, ai: null, company: null, error: null, didYouMean: null, loading: true });
  try { localStorage.setItem(SA_KEY, JSON.stringify({ symbol: pick })); } catch (error) { /* private window */ }
  redraw();
  try {
    sa.data = await getJson(`/api/stock-analysis/${encodeURIComponent(pick)}`);
  } catch (error) {
    sa.error = error.message;
    // Not a symbol as typed: offer the closest matches (close spellings and names too).
    try {
      sa.didYouMean = (await getJson(`/api/stock-analysis/search?q=${encodeURIComponent(symbol)}`)).results;
    } catch (inner) { sa.didYouMean = null; }
  }
  sa.loading = false;
  redraw();
  if (sa.data) {
    saLoadAi(sa, false, redraw);
    saLoadCompany(sa, redraw);
  }
}

async function saLoadCompany(sa, redraw) {
  sa.companyLoading = true;
  redraw();
  try {
    sa.company = await getJson(`/api/stock-analysis/${encodeURIComponent(sa.symbol)}/company`);
  } catch (error) {
    sa.company = { error: error.message };
  }
  sa.companyLoading = false;
  redraw();
}

/* --- the company: profile (Wikipedia / Wikidata) and fundamentals (BharatStock) --- */

function saNum(value, digits = 2) {
  return value === null || value === undefined || value === "" ? "—" : Charts.fmt(Number(value), digits);
}

function saAbout(c, d) {
  const p = (c && c.profile) || {};
  if (p.error) return chartCard("About the company", "", el("p", { class: "warn-line", text: p.error }));
  const people = [["Chief executive", p.ceo], ["Chair", p.chair], ["Management", p.managers], ["Board", p.board],
    ["Founders", p.founders], ["Owned by", p.owners]].filter(([, list]) => list && list.length);
  const facts = [
    ["Sector", d.stock.sector], ["Industry", (p.industry || []).join(", ")], ["Founded", p.founded],
    ["Headquarters", (p.headquarters || []).join(", ")], ["Employees", p.employees ? Charts.fmt(Number(p.employees), 0) : null],
  ].filter(([, v]) => v);
  return chartCard("About the company", p.missing ? "" : "From Wikipedia (CC BY-SA 4.0) and Wikidata - encyclopaedia entries, which can be out of date",
    el("div", { class: "sa-about" }, [
      p.missing ? el("p", { class: "hint", text: "Wikipedia / Wikidata have no entry for this company's ISIN." }) : null,
      p.about ? el("p", { text: p.about }) : null,
      facts.length ? el("div", { class: "sa-facts" }, facts.map(([k, v]) => el("div", {}, [el("span", { class: "hint", text: k }), el("b", { text: v })]))) : null,
      people.length ? el("div", { class: "sa-facts" }, people.map(([k, list]) => el("div", {}, [el("span", { class: "hint", text: k }), el("b", { text: list.slice(0, 6).join(", ") })]))) : null,
      el("div", { class: "row-actions" }, [
        p.website ? el("a", { href: p.website, target: "_blank", rel: "noopener", text: "Company website ↗" }) : null,
        p.website ? el("span", { class: "hint", text: "Annual reports and investor presentations are on the company's own website (Investors section)." }) : null,
        p.wikipedia ? el("a", { href: p.wikipedia, target: "_blank", rel: "noopener", text: "Wikipedia ↗" }) : null,
      ]),
      p.short && !p.about ? el("p", { class: "hint", text: p.short }) : null,
    ]));
}

/* BharatStock gives statement amounts in rupees: shown in ₹ crore (1 crore = 1,00,00,000). */
const SA_CRORE = 1e7;

/* A Screener-style table: one row per item, one column per period. Amounts in ₹ crore;
 * a row with a number of digits given (EPS, NPA %) is shown as it comes. */
function saStatement(periods, rows, label) {
  if (!periods || !periods.length) return el("p", { class: "hint", text: "No figures." });
  const ordered = [...periods].reverse();  // oldest first, left to right
  const head = [label, ...ordered.map((p) => p.quarter ? `${p.quarter} ${p.fiscal_year}` : p.fiscal_year)];
  const show = (value, digits) => (digits === undefined
    ? saNum(value === null || value === undefined || value === "" ? value : Number(value) / SA_CRORE, 0)
    : saNum(value, digits));
  const body = rows.filter(([key]) => ordered.some((p) => p[key] !== null && p[key] !== undefined)).map(([key, name, digits]) =>
    [cell(name), ...ordered.map((p) => cell(show(p[key], digits), "num"))]);
  return el("div", { class: "table-wrap" }, el("table", { class: "compact sa-statement" }, table(head, body, "No figures.")));
}

const SA_PL = [["revenue", "Revenue"], ["other_income", "Other income"], ["total_expenses", "Total expenses"],
  ["operating_profit", "Operating profit"], ["ebitda", "EBITDA"], ["finance_costs", "Finance costs"],
  ["depreciation_and_amortisation", "Depreciation"], ["profit_before_tax", "Profit before tax"], ["tax_expense", "Tax"],
  ["net_profit", "Net profit"], ["eps", "EPS (₹)", 2],
  // banks
  ["interest_earned", "Interest earned"], ["net_interest_income", "Net interest income"], ["gross_npa_pct", "Gross NPA %", 2], ["net_npa_pct", "Net NPA %", 2]];
const SA_BS = [["total_assets", "Total assets"], ["non_current_assets", "Non-current assets"], ["property_plant_equipment", "Property, plant & equipment"],
  ["current_assets", "Current assets"], ["inventories", "Inventories"], ["trade_receivables_current", "Receivables"],
  ["cash_and_cash_equivalents", "Cash & equivalents"], ["total_equity", "Total equity"], ["paid_up_equity_capital", "Equity capital"],
  ["other_equity", "Reserves (other equity)"], ["total_liabilities", "Total liabilities"], ["borrowings_non_current", "Long-term borrowings"],
  ["borrowings_current", "Short-term borrowings"], ["trade_payables_current", "Payables"], ["deposits", "Deposits"], ["advances", "Advances"]];
const SA_CF = [["cash_flow_operating", "Cash from operations"], ["cash_flow_investing", "Cash from investing"],
  ["cash_flow_financing", "Cash from financing"], ["net_change_in_cash", "Net change in cash"], ["capex", "Capital expenditure"]];
const SA_RATIOS = [["market_cap", "Market cap (₹ cr)", 0], ["pe_ratio", "P/E", 2], ["pb_ratio", "P/B", 2], ["book_value_per_share", "Book value / share", 2],
  ["roe", "ROE %", 2], ["roce", "ROCE %", 2], ["debt_to_equity", "Debt / equity", 2], ["dividend_yield", "Dividend yield %", 2],
  ["eps", "EPS (TTM)", 2], ["net_margin", "Net margin %", 2], ["revenue_growth_yoy", "Sales growth (YoY) %", 2],
  ["profit_growth_yoy", "Profit growth (YoY) %", 2], ["current_ratio", "Current ratio", 2], ["interest_coverage", "Interest coverage", 2],
  ["cfo_to_net_profit", "Cash from ops / profit", 2]];

function saShareholding(rows) {
  if (!rows || !rows.length) return el("p", { class: "hint", text: "No shareholding pattern." });
  const latest = rows[0];
  const parts = [["Promoters", latest.promoter_pct, "accent"], ["FII", latest.fii_pct, "warn"], ["DII", latest.dii_pct, "up"],
    ["Retail & others", Math.max(0, (latest.public_pct ?? 0) - (latest.fii_pct ?? 0) - (latest.dii_pct ?? 0)), "muted"]];
  const bar = el("div", { class: "sa-holdbar" }, parts.filter(([, v]) => v > 0).map(([name, v, tone]) =>
    el("span", { class: `tone-${tone}`, style: `width:${v}%`, title: `${name} ${Charts.fmt(v, 2)}%` })));
  const head = ["Quarter", "Promoters %", "FII %", "DII %", "Mutual funds %", "Public %"];
  const body = rows.map((r) => [cell(longDate(r.as_on_date)), cell(saNum(r.promoter_pct), "num"), cell(saNum(r.fii_pct), "num"),
    cell(saNum(r.dii_pct), "num"), cell(saNum(r.mutual_funds_pct), "num"), cell(saNum(r.public_pct), "num")]);
  const legend = el("div", { class: "sa-legend" }, parts.map(([name, v, tone]) =>
    el("span", {}, [el("i", { class: `tone-${tone}` }), `${name} ${saNum(v)}%`])));
  return el("div", {}, [
    bar,
    legend,
    el("p", { class: "hint", text: `${longDate(latest.as_on_date)}: promoters ${saNum(latest.promoter_pct)}% · FII ${saNum(latest.fii_pct)}% · DII ${saNum(latest.dii_pct)}% · public ${saNum(latest.public_pct)}% - promoters and public make 100%; public includes FII and DII, as the filing groups them` }),
    el("div", { class: "table-wrap" }, el("table", { class: "compact sa-statement" }, table(head, body, ""))),
  ]);
}

function saFundamentals(c) {
  if (!c) return [];
  if (c.needs_key) return [chartCard("Shareholding, results, balance sheet, cash flow", "", el("div", {}, [
    el("p", { text: "These come from the BharatStock API (companies' statutory filings), which needs a key - free for 50 requests a day." }),
    el("p", { class: "hint", text: "On the server: sign up at bharatstockapi.com, create an API key, run  notepad .env  and add the line  BHARATSTOCK_API_KEY=<your key>. No restart needed. Never paste the key anywhere else." }),
  ]))];
  const f = c.fundamentals;
  if (!f) return [];
  const metrics = (f.detail && f.detail.metrics) || {};
  const ratios = statGridOf(SA_RATIOS.filter(([key]) => metrics[key] !== null && metrics[key] !== undefined)
    .map(([key, name, digits]) => [name, saNum(metrics[key], digits), { small: true }]));
  const units = "₹ crore (EPS in ₹), from the companies' filings";
  return [
    f.problems && f.problems.length ? el("p", { class: "warn-line", text: f.problems.join(" · ") }) : null,
    chartCard("Key ratios", f.detail && f.detail.metrics && f.detail.metrics.computed_at ? `as of ${longDate(String(f.detail.metrics.computed_at).slice(0, 10))}` : "", ratios),
    chartCard("Shareholding pattern", "Promoters, foreign (FII) and domestic (DII) institutions, public - by quarter", saShareholding(f.shareholding)),
    chartCard("Quarterly results", units, saStatement(f.quarterly, [["revenue", "Revenue"], ["operating_profit", "Operating profit"],
      ["net_profit", "Net profit"], ["eps", "EPS (₹)", 2]], "Quarter")),
    chartCard("Profit & loss (yearly)", units, saStatement(f.annual, SA_PL, "Year")),
    chartCard("Balance sheet (yearly)", units, saStatement(f.annual, SA_BS, "Year")),
    chartCard("Cash flow (yearly)", units, saStatement(f.annual, SA_CF, "Year")),
    el("p", { class: "hint small", text: `${f.credit}. ${(f.annual && f.annual[0] && f.annual[0].consolidation_type) ? `Yearly figures: ${f.annual[0].consolidation_type}.` : ""}` }),
  ];
}

async function saLoadAi(sa, refresh, redraw) {
  sa.aiLoading = true;
  redraw();
  try {
    sa.ai = await getJson(`/api/stock-analysis/${encodeURIComponent(sa.symbol)}/ai${refresh ? "?refresh=true" : ""}`);
  } catch (error) {
    sa.ai = { error: error.message };
  }
  sa.aiLoading = false;
  redraw();
}

function saAiCard(sa, redraw) {
  const ai = sa.ai;
  const refresh = el("button", { class: "btn-small", type: "button", text: "↻ Ask again", disabled: sa.aiLoading ? "disabled" : null,
    title: "Ask the AI again (it keeps one answer per stock per day)", onclick: () => saLoadAi(sa, true, redraw) });
  if (sa.aiLoading && !ai) return chartCard("AI outlook", "Reading the last week's news and price…", el("div", { class: "chart-body" }, skeleton(3)));
  if (!ai) return null;
  if (ai.error) return chartCard("AI outlook", "", el("p", { class: "warn-line", text: `Could not get it: ${ai.error}` }));
  const [label, tone] = SA_OUTLOOK[ai.outlook] || SA_OUTLOOK.insufficient;
  const list = (title, items) => (items && items.length ? el("div", { class: "sa-list" }, [el("b", { text: title }),
    el("ul", {}, items.map((x) => el("li", { text: x })))]) : null);
  return chartCard(ai.by === "ai" ? "AI outlook" : "Outlook (plain reading)",
    ai.by === "ai" ? `${ai.model || "Gemini"}${ai.cached ? " · today's answer, kept" : ""}` : "", el("div", { class: "sa-ai" }, [
      el("div", { class: "row-actions" }, [el("span", { class: `sa-outlook tone-${tone}`, text: label }), el("span", { class: "bt-grow" }), refresh]),
      ai.summary ? el("p", { text: ai.summary }) : null,
      el("div", { class: "sa-lists" }, [list("Why", ai.reasons), list("Risks", ai.risks), list("Watch", ai.watch)]),
      ai.note ? el("p", { class: "hint", text: ai.note }) : null,
      el("p", { class: "hint small", text: "An outlook on the last week's news and price from the data shown here - not advice, not a buy or sell call." +
        (ai.sent ? ` Sent to Google: ${ai.sent}.` : "") }),
    ]));
}

function saNews(items) {
  const rows = items.map((n) => [cell(n.at ? longDate(n.at.slice(0, 10)) : "—"),
    el("td", { title: n.summary || "" }, [el("span", { text: n.headline }), n.value ? el("span", { class: "hint", text: ` · ${n.value}` }) : null]),
    el("td", {}, statusTag(n.status)),
    el("td", { class: (n.sentiment || "").toLowerCase() === "positive" ? "up" : (n.sentiment || "").toLowerCase() === "negative" ? "down" : "hint", text: n.sentiment || "—" }),
    cell(n.sources ? String(n.sources) : "—", "num")]);
  return el("div", { class: "table-wrap" }, el("table", { class: "compact" },
    table(["Date", "Headline", "Status", "Tone", "Sources"], rows, "No news linked to this stock in the last 7 days.")));
}

function saFilings(items) {
  const rows = items.map((f) => [cell(f.at ? longDate(f.at.slice(0, 10)) : "—"), cell(f.exchange || ""),
    el("td", {}, f.attachment_url ? el("a", { href: f.attachment_url, target: "_blank", rel: "noopener", text: f.subject }) : el("span", { text: f.subject })),
    cell(f.category || "", "hint")]);
  return el("div", { class: "table-wrap" }, el("table", { class: "compact" }, table(["Date", "Exchange", "Filing", "Category"], rows, "No filings in the last 30 days.")));
}

function saActions(items) {
  const rows = items.map((a) => [cell(a.ex_date ? longDate(a.ex_date) : "—"), cell(a.action_type || ""), cell(a.purpose || "", "hint"),
    cell(a.amount_per_share ? `₹${Charts.fmt(a.amount_per_share, 2)}` : (a.ratio || "—"), "num")]);
  return el("div", { class: "table-wrap" }, el("table", { class: "compact" }, table(["Ex-date", "Action", "Purpose", "Amount / ratio"], rows, "None in the last year.")));
}

function saCalls(items) {
  const rows = items.map((c) => [cell(c.called_at ? longDate(c.called_at.slice(0, 10)) : "—"), cell(c.broker), cell(c.rating || c.action || ""),
    cell(c.target ? `₹${Charts.fmt(c.target, 0)}` : "—", "num")]);
  return el("div", { class: "table-wrap" }, el("table", { class: "compact" }, table(["Date", "Broker", "Call", "Target"], rows, "No brokers' calls in the last 6 months.")));
}

async function renderStockAnalysisSection() {
  const body = document.getElementById("body-stock_analysis");
  if (!body) return;
  const sa = saState();
  const redraw = () => { state.signatures[body.id] = null; renderStockAnalysisSection().catch((e) => showViewError(body, e)); };
  const listId = "sa-suggestions";
  const suggest = debounce(async (q) => {
    if (!q || q.length < 2) return;
    try {
      const found = await getJson(`/api/stock-analysis/search?q=${encodeURIComponent(q)}`);
      const list = document.getElementById(listId);
      if (list) list.replaceChildren(...(found.results || []).map((s) => el("option", { value: s.symbol,
        label: `${s.name}${s.sector ? ` · ${s.sector}` : ""}${s.close_spelling ? " (did you mean?)" : ""}` })));
    } catch (error) { /* suggestions only */ }
  }, 250);
  const search = el("div", { class: "row-actions sa-search" }, [
    el("input", { class: "text-input", type: "search", list: listId, placeholder: "Stock: NSE symbol or company name (e.g. TCS, Reliance)",
      value: sa.q, "aria-label": "Stock", autocomplete: "off",
      oninput: (event) => { sa.q = event.target.value; suggest(event.target.value); },
      onkeydown: (event) => { if (event.key === "Enter") saAnalyse(sa, event.target.value, redraw); } }),
    el("datalist", { id: listId }),
    el("button", { class: "btn primary", type: "button", text: sa.loading ? "Analysing…" : "Analyse", disabled: sa.loading ? "disabled" : null,
      onclick: () => saAnalyse(sa, sa.q, redraw) }),
  ]);
  const d = sa.data;
  const chartBody = el("div", { class: "chart-body" });
  let blocks = [];
  if (sa.error) blocks = [
    el("p", { class: "warn-line", text: sa.didYouMean && sa.didYouMean.length ? `No stock "${sa.symbol}".` : sa.error }),
    sa.didYouMean && sa.didYouMean.length ? el("div", { class: "row-actions" }, [el("span", { class: "hint", text: "Did you mean:" }),
      ...sa.didYouMean.slice(0, 6).map((s) => el("button", { class: "chip", type: "button", text: `${s.symbol} · ${s.name}`,
        onclick: () => saAnalyse(sa, s.symbol, redraw) }))]) : null,
  ];
  else if (sa.loading) blocks = [el("p", { class: "hint", text: `Analysing ${sa.symbol}… (the first time, its prices are fetched from Dhan)` }), skeleton(6)];
  else if (!d) blocks = [el("p", { class: "placeholder", text: "Type a stock and press Analyse." })];
  else {
    const p = d.price || {};
    const ch = p.change_pct || {};
    const header = el("div", { class: "sa-head" }, [
      el("div", {}, [
        el("h3", { text: `${d.stock.name}` }),
        el("p", { class: "hint", text: [d.stock.symbol, d.stock.sector, d.stock.in_fno ? "F&O" : null, d.stock.isin].filter(Boolean).join(" · ") }),
        el("button", { class: "btn-small", type: "button", text: "🔔 Price alert", title: "Get a Telegram message when it reaches a price",
          onclick: () => paOpenDialog(d.stock.symbol) }),
      ]),
      p.available ? el("div", { class: "sa-price" }, [
        el("div", { class: "sa-close", text: `₹${Charts.fmt(p.close, 2)}` }),
        el("div", { class: saTone(ch["1D"]), text: `${saPct(ch["1D"])} on ${longDate(p.as_of)}` }),
      ]) : null,
    ]);
    const figures = p.available ? statGridOf([
      ...SA_PERIODS.map(([key, label]) => [label, saPct(ch[key]), { small: true, cls: saTone(ch[key]) }]),
      ["52-week high / low", `₹${Charts.fmt(p.high_52w, 2)} / ₹${Charts.fmt(p.low_52w, 2)}`, { small: true, delta: `${saPct(p.from_high_pct)} from the high` }],
      ["Trend", p.trend || "—", { small: true, delta: `vs 50-day ${saPct((p.vs_sma_pct || {})["50"])} · 200-day ${saPct((p.vs_sma_pct || {})["200"])}` }],
      ["RSI (14)", p.rsi14 == null ? "—" : Charts.fmt(p.rsi14, 1), { small: true }],
      ["Volatility (1 year)", p.volatility_1y_pct == null ? "—" : `${Charts.fmt(p.volatility_1y_pct, 1)}%`, { small: true, title: "Yearly, from daily moves" }],
      ["Worst fall (1 year)", p.max_fall_1y_pct == null ? "—" : `${Charts.fmt(p.max_fall_1y_pct, 1)}%`, { small: true, tone: "down" }],
      ["Volume (20 days vs 1 year)", p.volume_20d_vs_1y == null ? "—" : `${Charts.fmt(p.volume_20d_vs_1y, 2)}×`, { small: true }],
      ["Dividend yield", d.dividend_yield_pct == null ? "—" : `${Charts.fmt(d.dividend_yield_pct, 2)}%`, { small: true, title: "Dividends with an ex-date in the last year, over the price" }],
      ["Face value", d.stock.face_value ? `₹${Charts.fmt(d.stock.face_value, 2)}` : "—", { small: true }],
    ]) : el("p", { class: "warn-line", text: "No prices stored for this stock yet." });
    const periodChips = el("div", { class: "chips" }, ["1Y", "5Y"].map((key) => el("button", { class: `chip${sa.period === key ? " on" : ""}`, type: "button", text: key,
      onclick: () => { sa.period = key; redraw(); } })));
    blocks = [
      header,
      d.prices_note ? el("p", { class: "hint", text: d.prices_note }) : null,
      figures,
      p.available ? chartCard("Price", `${p.source}${p.first ? `, from ${longDate(p.first)}` : ""}`, el("div", {}, [periodChips, chartBody])) : null,
      saAiCard(sa, redraw),
      sa.companyLoading && !sa.company ? chartCard("About the company", "Reading the company's profile and figures…", skeleton(3)) : null,
      sa.company && !sa.company.error ? saAbout(sa.company, d) : null,
      ...(sa.company && !sa.company.error ? saFundamentals(sa.company) : []),
      sa.company && sa.company.error ? el("p", { class: "warn-line", text: `Company data: ${sa.company.error}` }) : null,
      chartCard(`News, last 7 days (${d.news.length})`, `${d.news_tone.positive} positive · ${d.news_tone.negative} negative · ${d.news_tone.neutral} neutral - the tone of the news, not a forecast`, saNews(d.news)),
      chartCard(`Filings, last 30 days (${d.filings.length})`, "", saFilings(d.filings)),
      el("div", { class: "chart-row" }, [
        chartCard("Corporate actions", "", saActions(d.corporate_actions)),
        chartCard("Brokers' calls", "From news headlines (Hot Stocks → Upgrades & Downgrades)", saCalls(d.broker_calls)),
      ]),
      el("p", { class: "hint small", text: d.fundamentals_note }),
    ];
  }
  const drawn = commit(body, [search, ...blocks], [sa.data, sa.ai, sa.loading, sa.aiLoading, sa.error, sa.period,
    sa.company, sa.companyLoading, sa.didYouMean]);
  const input = body.querySelector(".sa-search input");
  if (input && !sa.data && !sa.loading && document.activeElement === document.body) input.focus();
  if (drawn && d && d.price && d.price.available) {
    const points = (d.chart || {})[sa.period] || [];
    setTimeout(() => Charts.line(chartBody, points.map((x) => ({ x: x.date, y: x.close, sma50: x.sma50, sma200: x.sma200 })), {
      height: 280, label: d.stock.symbol, color: "accent", xFormat: (day) => (sa.period === "1Y" ? Charts.shortDate(day) : day.slice(0, 7)),
      format: (v) => `₹${Charts.fmt(v, 2)}`,
      overlays: [{ key: "sma50", label: "50-day avg", color: "warn" }, { key: "sma200", label: "200-day avg", color: "accent2" }],
    }), 0);
  }
  // First visit with a remembered stock: analyse it.
  if (!d && !sa.loading && !sa.error && sa.symbol && !sa.tried) {
    sa.tried = true;
    saAnalyse(sa, sa.symbol, redraw);
  }
}
