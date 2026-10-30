/* The Stock Analysis tab: search a stock, press Analyse, and see its price
 * summary (returns, range, trend, volatility, volume), chart, the last
 * week's news, filings, corporate actions, brokers' calls - and an AI
 * outlook on them (an outlook, never a buy or sell call). Its Day Trader
 * view is day_trader.js.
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
  Object.assign(sa, { symbol: pick, q: pick, data: null, ai: null, company: null, error: null, didYouMean: null, loading: true,
    research: null, researchError: null, researchFiles: [] });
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
    saLoadResearch(sa, redraw);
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
    ai.by === "ai" ? `${ai.ai === "claude" ? "Claude" : "Gemini"} · ${ai.model || ""}${ai.cached ? " · today's answer, kept" : ""}` : "", el("div", { class: "sa-ai" }, [
      el("div", { class: "row-actions" }, [el("span", { class: `sa-outlook tone-${tone}`, text: label }), el("span", { class: "bt-grow" }), refresh]),
      ai.summary ? el("p", { text: ai.summary }) : null,
      el("div", { class: "sa-lists" }, [list("Why", ai.reasons), list("Risks", ai.risks), list("Watch", ai.watch)]),
      ai.note ? el("p", { class: "hint", text: ai.note }) : null,
      el("p", { class: "hint small", text: "An outlook on the last week's news and price from the data shown here - not advice, not a buy or sell call." +
        (ai.sent ? ` Sent to ${ai.sent_to || "Google"}: ${ai.sent}.` : "") }),
    ]));
}

/* --- the analyst report (Claude, else Gemini): written in the background, kept, shown again --- */

const SA_CALL_TONE = { Buy: "up", Hold: "warn", Avoid: "down" };
const SA_PART_NAMES = { documents: "Documents", management: "Management", fundamentals: "Fundamentals",
  valuation: "Valuation", technical: "Chart", verdict: "Verdict" };
const SA_RATING_TONE = { healthy: "up", mixed: "warn", weak: "down", confident: "up", measured: "warn", defensive: "down",
  cheap: "up", fair: "warn", expensive: "down", accumulation: "up", markup: "up", distribution: "warn", markdown: "down",
  confirming: "up", diverging: "down", unclear: "muted" };

async function saLoadResearch(sa, redraw) {
  const symbol = sa.symbol;
  try {
    const found = await getJson(`/api/stock-analysis/${encodeURIComponent(symbol)}/research`);
    if (sa.symbol !== symbol) return;
    sa.research = found;
    if (found.running_job && !(sa.researchJob && sa.researchJob.id === found.running_job)) saPollResearch(sa, found.running_job, redraw);
  } catch (error) {
    sa.research = { error: error.message };
  }
  redraw();
}

function saBase64(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result).split(",", 2)[1] || "");
    reader.onerror = () => reject(new Error(`${file.name} could not be read`));
    reader.readAsDataURL(file);
  });
}

async function saStartResearch(sa, redraw) {
  sa.researchError = null;
  try {
    const documents = await Promise.all((sa.researchFiles || []).map(async (file) => ({ name: file.name, data: await saBase64(file) })));
    const started = await postJson(`/api/stock-analysis/${encodeURIComponent(sa.symbol)}/research`, { documents });
    saPollResearch(sa, started.job, redraw);
  } catch (error) {
    sa.researchError = error.message;
    redraw();
  }
}

function saPollResearch(sa, job, redraw) {
  sa.researchJob = { id: job, symbol: sa.symbol, stage: "Starting", seconds: 0 };
  redraw();
  const poll = async () => {
    if (!sa.researchJob || sa.researchJob.id !== job) return;
    let status;
    try {
      status = await getJson(`/api/stock-analysis/research-jobs/${job}`);
    } catch (error) {
      sa.researchJob = null;
      sa.researchError = error.message;
      redraw();
      return;
    }
    if (status.status === "running") {
      Object.assign(sa.researchJob, { stage: status.stage, seconds: status.seconds });
      const line = document.getElementById("sa-research-stage");
      if (line) line.textContent = `${status.stage || "Working"} · ${status.seconds} s`;
      setTimeout(poll, 2000);
      return;
    }
    const symbol = sa.researchJob.symbol;
    sa.researchJob = null;
    if (status.status === "done" && sa.symbol === symbol) {
      sa.research = { ...(sa.research || {}), report: status.result, reports_today: ((sa.research || {}).reports_today || 0) + 1 };
      sa.researchFiles = [];
    } else if (status.status !== "done") {
      sa.researchError = status.error || "The report was not written.";
    }
    redraw();
  };
  setTimeout(poll, 1500);
}

function saReportList(items, cls = "") {
  return items && items.length ? el("ul", { class: cls }, items.map((x) => el("li", { text: x }))) : null;
}

/* Who wrote a part of a team's report: "by Groq", the model on hover. */
function saWrittenBy(by) {
  return by ? el("span", { class: "hint small sa-by", title: by.model || "", text: `by ${by.by}` }) : null;
}

function saReportSection(title, part, extra = null, by = null) {
  return el("div", { class: "sa-rsec" }, [
    el("div", { class: "sa-rsec-head" }, [el("b", { text: title }),
      el("span", { class: `sa-outlook small tone-${SA_RATING_TONE[part.rating || part.phase] || "muted"}`, text: part.rating || part.phase }),
      saWrittenBy(by)]),
    part.summary ? el("p", { text: part.summary }) : null,
    extra,
    saReportList(part.points),
    part.red_flags && part.red_flags.length ? el("div", { class: "sa-flags" }, [el("b", { text: "Red flags" }), saReportList(part.red_flags)]) : null,
  ]);
}

function saReportView(saved) {
  const x = saved.report || {};
  const v = x.verdict || {};
  const t = x.technical || {};
  const price = (value) => `₹${Charts.fmt(value, 2)}`;
  const levels = (name, values) => (values && values.length ? el("span", { class: "sa-levels" }, [el("b", { text: `${name}: ` }),
    ...values.map((value) => el("span", { class: "chip", text: price(value) }))]) : null);
  const at = saved.created_at ? new Date(saved.created_at) : null;
  const when = at ? `${longDate(at.toISOString().slice(0, 10))} ${at.toLocaleTimeString("en-IN", { hour: "2-digit", minute: "2-digit" })}` : "";
  const writer = saved.by === "team" ? `a team of AIs - ${saved.model}` : saved.by === "claude" ? `Claude (${saved.model})`
    : saved.by === "gemini" ? `Gemini (${saved.model})` : saved.model;
  const by = x.by_part || {};
  const docs = x.documents_read || [];
  return el("div", { class: "sa-report" }, [
    el("div", { class: `sa-verdict tone-${SA_CALL_TONE[v.call] || "muted"}` }, [
      el("div", { class: "sa-verdict-call", text: v.call || "—" }),
      el("div", { class: "sa-verdict-body" }, [
        v.one_line ? el("div", { class: "sa-verdict-line", text: v.one_line }) : null,
        el("div", { class: "sa-conviction", title: "How sure the analyst is, out of 10" }, [
          el("span", { text: `Conviction ${v.conviction ?? "—"}/10` }),
          el("span", { class: "sa-conviction-bar" }, el("i", { style: `width:${(v.conviction || 0) * 10}%` }))]),
        v.interesting_at || v.interesting_why ? el("div", { class: "sa-interesting", text:
          `${v.interesting_at ? `Interesting at ${price(v.interesting_at)}` : "Interesting"}${v.interesting_why ? ` - ${v.interesting_why}` : ""}` }) : null,
        saWrittenBy(by.verdict),
      ]),
    ]),
    el("div", { class: "sa-rgrid" }, [
      saReportSection("Fundamentals", x.fundamentals || {}, null, by.fundamentals),
      saReportSection("Management DNA", x.management || {}, null, by.management),
      saReportSection("Valuation reality", x.valuation || {}, null, by.valuation),
      saReportSection("Technical structure", t, el("div", { class: "sa-rtech" }, [
        levels("Support", t.support), levels("Resistance", t.resistance),
        t.volume ? el("span", { class: `sa-outlook small tone-${SA_RATING_TONE[t.volume] || "muted"}`, text: `volume ${t.volume}` }) : null]),
        by.technical),
    ]),
    x.risks && x.risks.length ? el("div", { class: "sa-rsec" }, [el("b", { text: "What could destroy the thesis" }),
      el("ol", { class: "sa-risks" }, x.risks.map((r) => el("li", {}, [el("span", { class: "tag", text: r.kind }), ` ${r.risk}`])))]) : null,
    docs.length ? el("div", { class: "sa-rsec sa-docs" }, [el("b", { text: `The documents, read one by one (${docs.length})` }),
      ...docs.map((d) => el("details", { class: "sa-doc" }, [
        el("summary", {}, [el("b", { text: d.name }), " ",
          d.error ? el("span", { class: "hint small warn-text", text: `not read - ${d.error}` })
            : el("span", { class: "hint small", text: [d.kind, d.period, d.tone ? `tone ${d.tone}` : null, d.read, `by ${d.by}`].filter(Boolean).join(" · ") })]),
        d.summary ? el("p", { text: d.summary }) : null,
        ...[["Guidance", d.guidance], ["Numbers", d.numbers], ["Promises against delivery", d.promises_vs_delivery],
          ["Red flags", d.red_flags], ["In their words", (d.quotes || []).map((q) => `“${q}”`)]]
          .filter(([, items]) => items && items.length).map(([name, items]) => el("div", {}, [el("b", { class: "small", text: name }), saReportList(items)])),
      ]))]) : null,
    x.data_gaps && x.data_gaps.length ? el("div", { class: "sa-gaps" }, [el("b", { text: "Not in the data" }), saReportList(x.data_gaps)]) : null,
    saved.note ? el("p", { class: "warn-line", text: saved.note }) : null,
    el("p", { class: "hint small", text: [`Written by ${writer} ${when}`,
      saved.documents && saved.documents.length ? `read ${saved.documents.map((d) => d.name).join(", ")}` : "no documents attached",
      saved.cost_usd != null ? `about $${Charts.fmt(saved.cost_usd, 2)}` : null].filter(Boolean).join(" · ") }),
    el("p", { class: "hint small sa-disclaimer", text: "An AI's opinion from the data shown and the documents attached - not investment advice, not from a SEBI-registered research analyst, and it can be wrong. Check the numbers yourself before acting on it." }),
  ]);
}

function saResearchCard(sa, redraw) {
  const r = sa.research;
  if (!r) return null;
  if (r.error) return chartCard("Analyst report", "", el("p", { class: "warn-line", text: `Could not load it: ${r.error}` }));
  const writer = r.writer;
  const running = sa.researchJob && sa.researchJob.symbol === sa.symbol;
  const files = sa.researchFiles || [];
  const most = r.max_documents || 10;
  const picker = el("input", { type: "file", multiple: "multiple", accept: ".pdf,.txt,application/pdf,text/plain",
    onchange: (event) => {
      // Picked again: added to the ones already attached (same name: the new one), up to the limit.
      const picked = [...event.target.files];
      const kept = files.filter((f) => !picked.some((p) => p.name === f.name));
      const all = [...kept, ...picked];
      sa.researchFilesDropped = Math.max(0, all.length - most);
      sa.researchFiles = all.slice(0, most);
      redraw();
    } });
  const totalMb = files.reduce((sum, f) => sum + f.size, 0) / 1048576;
  const controls = el("div", { class: "row-actions sa-research-run" }, [
    el("label", { class: "btn-small bt-import", title: "The annual report, MD&A, concall transcripts - PDF or text; the only way the report can read management's tone" },
      ["📎 Attach documents", picker]),
    el("span", { class: "hint", text: files.length
      ? `${files.length} of ${most}: ${files.map((f) => `${f.name} (${(f.size / 1048576).toFixed(1)} MB)`).join(", ")}`
      : `none attached (up to ${most})` }),
    files.length ? el("button", { class: "btn-small", type: "button", text: "Clear", onclick: () => { sa.researchFiles = []; sa.researchFilesDropped = 0; redraw(); } }) : null,
    el("span", { class: "bt-grow" }),
    el("button", { class: "btn primary", type: "button", text: r.report ? "Write a new report" : "Write the analyst report",
      disabled: running || !writer || r.reports_today >= r.reports_per_day || totalMb > r.max_document_mb ? "disabled" : null,
      onclick: () => saStartResearch(sa, redraw) }),
  ]);
  const intro = el("p", { class: "hint", text: writer
    ? `A seasoned analyst's blunt take - fundamentals, management, valuation, the chart (with today's live price and minutes), three risks and a Buy / Hold / Avoid verdict - from this stock's filings, ratios, shareholding, price history, peers, news and the documents you attach. By ${writer}; a minute or a few. ${r.reports_today || 0} of ${r.reports_per_day} reports today; up to ${most} documents, ${r.max_document_mb} MB together.`
    : "Needs an AI key on the server: GEMINI_API_KEY in .env (free at aistudio.google.com/app/apikey). Never paste a key anywhere else." });
  const plan = r.team_plan ? el("p", { class: "hint small", text: `Who writes what: ${Object.entries(r.team_plan)
    .map(([part, label]) => `${SA_PART_NAMES[part] || part} - ${label}`).join(" · ")} (another stands in when one does not answer).` }) : null;
  const unset = (r.workers || []).filter((w) => !w.set && w.name !== "claude");
  const team = (r.workers || []).length ? el("p", { class: "hint small sa-workers" }, [
    "AIs: ", ...(r.workers || []).map((w) => el("span", { class: `chip ${w.set ? "tone-up" : "muted"}`,
      title: w.set ? `${w.key_env} is set` : `Not set up: ${w.key_env} in .env on the server${w.signup ? ` (free key: ${w.signup})` : ""}`,
      text: `${w.label} ${w.set ? "✓" : "-"}` })),
    unset.length ? ` More free AIs share the work when their keys are in .env on the server: ${unset.map((w) => `${w.key_env} (${w.signup})`).join(", ")}. Never paste a key here or in chat.` : "",
  ]) : null;
  return chartCard("Analyst report", r.report ? "the latest, kept" : "", el("div", { class: "sa-research" }, [
    intro,
    team,
    plan,
    controls,
    sa.researchFilesDropped ? el("p", { class: "warn-line", text: `Only ${most} documents a report: ${sa.researchFilesDropped} left out.` }) : null,
    totalMb > r.max_document_mb ? el("p", { class: "warn-line", text: `The documents are ${totalMb.toFixed(1)} MB together - at most ${r.max_document_mb} MB.` }) : null,
    sa.researchError ? el("p", { class: "warn-line", text: sa.researchError }) : null,
    running ? el("div", {}, [el("p", { class: "info-line", id: "sa-research-stage", text: `${sa.researchJob.stage || "Working"} · ${sa.researchJob.seconds || 0} s` }), skeleton(4)]) : null,
    r.report ? saReportView(r.report) : running ? null : el("p", { class: "placeholder", text: "No report on this stock yet." }),
  ]));
}

/* --- Download PDF: the analysis on its own page, in the dashboard's colours, charts and all ---
 * Laid out in a hidden frame (no pop-up for a blocker to stop), the browser draws it (vector
 * charts, every colour kept) and "Save as PDF" saves it, named after the stock and the day.
 * Buttons and inputs are left out. */
function saDownloadPdf(sa) {
  const body = document.getElementById("body-stock_analysis");
  const d = sa.data;
  if (!body || !d) return;
  const day = new Date().toLocaleDateString("en-CA", { timeZone: "Asia/Kolkata" });
  const title = `${d.stock.symbol} stock analysis ${day}`;
  document.getElementById("sa-print-frame")?.remove();
  const frame = el("iframe", { id: "sa-print-frame", title: "PDF", "aria-hidden": "true",
    style: "position:fixed;right:0;bottom:0;width:0;height:0;border:0;visibility:hidden" });
  document.body.append(frame);
  const page = frame.contentWindow;
  const styles = [...document.querySelectorAll('link[rel="stylesheet"], style')].map((node) => node.outerHTML).join("\n");
  const content = body.cloneNode(true);
  content.querySelectorAll(".sa-search, button, input, select, datalist, .skeleton, .sa-research-run, .chips, .sa-workers").forEach((node) => node.remove());
  content.querySelectorAll("details").forEach((node) => node.setAttribute("open", ""));
  const stamp = new Date().toLocaleString("en-IN", { timeZone: "Asia/Kolkata", day: "2-digit", month: "short", year: "numeric",
    hour: "2-digit", minute: "2-digit" });
  const theme = document.documentElement.getAttribute("data-theme");
  page.document.open();
  page.document.write(`<!doctype html><html lang="en"${theme ? ` data-theme="${theme}"` : ""}><head><meta charset="utf-8">
<title>${title.replace(/[<>&"]/g, "")}</title>${styles}
<style>
  body { margin: 0; padding: 18px 22px; background: var(--bg); }
  *, *::before, *::after { animation: none !important; transition: none !important;
    -webkit-print-color-adjust: exact !important; print-color-adjust: exact !important; }
  .sa-print-head { display: flex; justify-content: space-between; align-items: baseline; gap: 12px;
    border-bottom: 2px solid var(--accent); padding-bottom: 8px; margin-bottom: 14px; }
  .sa-print-head h1 { font-size: 20px; margin: 0; }
  .sa-print-head span { color: var(--muted); font-size: 12px; }
  svg.chart, svg.spark { width: 100% !important; height: auto !important; }
  .table-wrap, .bt-log { max-height: none !important; overflow: visible !important; }
  .chart-card, .sa-rsec, .sa-verdict, .stat, tr, .sa-head { break-inside: avoid; page-break-inside: avoid; }
  @page { size: A4; margin: 12mm; }
  @media print { body { padding: 0; } }
</style></head><body>
<div class="sa-print-head"><h1>${(d.stock.name || d.stock.symbol).replace(/[<>&]/g, "")} (${d.stock.symbol}) - stock analysis</h1>
<span>${stamp} IST · Stock Market Intelligence</span></div>
${content.innerHTML}
<p class="hint small">Prices, figures and news as stored by the dashboard at the time above. Any AI text is an AI's opinion from the data shown - not investment advice.</p>
</body></html>`);
  page.document.close();
  // The saved file takes the page's title: the stock and the day, while the dialog is open.
  const before = document.title;
  const done = () => { document.title = before; setTimeout(() => frame.remove(), 500); };
  const print = () => setTimeout(() => {
    document.title = title;
    page.addEventListener("afterprint", done, { once: true });
    page.focus();
    page.print();
    setTimeout(() => { if (document.title === title) document.title = before; }, 60000);
  }, 400);
  if (page.document.readyState === "complete") print(); else frame.addEventListener("load", print, { once: true });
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
  // Two views: the stock's analysis, and the Day Trader (day_trader.js).
  const dt = dtState();
  const views = el("div", { class: "chips sa-views" }, [["analysis", "Analysis"], ["daytrader", "Day Trader"]].map(([key, label]) =>
    el("button", { class: `chip${dt.view === key ? " on" : ""}`, type: "button", text: label,
      onclick: () => { dt.view = key; dtSave(dt); redraw(); } })));
  if (dt.view === "daytrader") {
    const fanBody = el("div", { class: "chart-body" });
    if (commit(body, [views, ...dtView(dt, redraw, fanBody)], ["daytrader", ...dtSignature(dt)])) {
      setTimeout(() => dtDrawFan(dt, fanBody), 0);
    }
    return;
  }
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
        el("div", { class: "row-actions" }, [
          el("button", { class: "btn-small", type: "button", text: "🔔 Price alert", title: "Get a Telegram message when it reaches a price",
            onclick: () => paOpenDialog(d.stock.symbol) }),
          el("button", { class: "btn-small", type: "button", text: "⬇ Download PDF",
            title: "The whole analysis - chart, figures, AI outlook, analyst report, results, news - in its colours; choose 'Save as PDF' in the window that opens",
            onclick: () => saDownloadPdf(sa) }),
        ]),
      ]),
      // With live ticks: the price, today's change and "live 11:23:05" change as it trades (live_ticks.js).
      p.available ? el("div", { class: "sa-price" }, [
        el("div", { class: "sa-close", ...tickAttrs(`eq:${d.stock.symbol}`, "last", "inr"), text: `₹${Charts.fmt(p.close, 2)}` }),
        el("div", {}, [
          el("span", { class: saTone(ch["1D"]), ...tickAttrs(`eq:${d.stock.symbol}`, "change_pct"), text: saPct(ch["1D"]) }),
          " ",
          el("span", { class: "hint", ...tickAttrs(`eq:${d.stock.symbol}`, "ts"), text: `on ${longDate(p.as_of)}` }),
        ]),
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
      saResearchCard(sa, redraw),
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
  const drawn = commit(body, [views, search, ...blocks], ["analysis", sa.data, sa.ai, sa.loading, sa.aiLoading, sa.error, sa.period,
    sa.company, sa.companyLoading, sa.didYouMean, sa.research, sa.researchJob && sa.researchJob.id, sa.researchError,
    (sa.researchFiles || []).map((f) => f.name)]);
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
