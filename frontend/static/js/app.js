/* Dashboard shell.
 *
 * Phase 1 renders the system state honestly: which sources exist and whether
 * they are collecting, which scheduled jobs are real and which are pending a
 * later phase, the exact pre-market window, and per-source window coverage.
 *
 * Nothing here invents data. A section with no backend yet says so.
 */

"use strict";

const state = {
  sections: [],
  activeTab: null,
  refreshSeconds: 15,
  timer: null,
  // Per-tab search text and chosen filters; see FILTERS below.
  filters: {},
  // What each panel was last drawn from, so an unchanged refresh redraws nothing.
  signatures: {},
  overview: null,
};

/* --- helpers ------------------------------------------------------------ */

async function getJson(path) {
  const response = await fetch(path, { headers: { Accept: "application/json" } });
  if (!response.ok) {
    // The server's own reason ("Dhan rejected the access token ...") says what to do;
    // the status stays in the message for the checks that read it.
    const detail = await response.json().then((body) => body && body.detail).catch(() => null);
    throw new Error(`${path} -> HTTP ${response.status}${typeof detail === "string" && detail ? `: ${detail}` : ""}`);
  }
  return response.json();
}

function el(tag, attrs = {}, children = []) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs)) {
    if (value === null || value === undefined) continue;
    if (key === "class") node.className = value;
    else if (key === "text") node.textContent = value;
    else if (key.startsWith("on") && typeof value === "function") {
      node.addEventListener(key.slice(2), value);
    } else node.setAttribute(key, value);
  }
  for (const child of [].concat(children)) {
    if (child === null || child === undefined) continue;
    node.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return node;
}

function table(headers, rows, emptyMessage) {
  const frag = document.createDocumentFragment();
  if (!rows.length) {
    frag.append(el("tbody", {}, el("tr", {}, el("td", { colspan: headers.length, class: "empty", text: emptyMessage }))));
    return frag;
  }
  // A column of numbers (right-aligned cells) gets a right-aligned title, so each
  // figure sits under its own heading.
  const first = rows[0] || [];
  const head = el("thead", {}, el("tr", {}, headers.map((h, i) => el("th", { text: h,
    class: first[i] && first[i].classList && first[i].classList.contains("num") ? "num" : null }))));
  const body = el("tbody", {}, rows.map((cells) => el("tr", {}, cells)));
  frag.append(head, body);
  return frag;
}

function cell(value, cls) {
  return el("td", { class: cls || null, text: value === null || value === undefined || value === "" ? "—" : String(value) });
}

function tagCell(value, cls) {
  return el("td", {}, el("span", { class: `tag ${cls || value || ""}`, text: value || "—" }));
}

/* Render a stored UTC timestamp as IST. Never guesses when it is missing. */
function ist(value, withDate) {
  if (!value) return "—";
  const when = new Date(value);
  if (Number.isNaN(when.getTime())) return "—";
  const options = {
    timeZone: "Asia/Kolkata",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  };
  if (withDate) {
    options.weekday = "short";
    options.day = "2-digit";
    options.month = "short";
  } else {
    options.weekday = "short";
  }
  return new Intl.DateTimeFormat("en-IN", options).format(when);
}

function ago(value) {
  if (!value) return "never";
  const seconds = Math.max(0, Math.round((Date.now() - new Date(value).getTime()) / 1000));
  if (seconds < 60) return `${seconds}s ago`;
  const minutes = Math.round(seconds / 60);
  if (minutes < 60) return `${minutes}m ago`;
  const hours = Math.round(minutes / 60);
  if (hours < 48) return `${hours}h ago`;
  return `${Math.round(hours / 24)}d ago`;
}

function debounce(fn, ms) {
  let timer = null;
  return (...args) => {
    clearTimeout(timer);
    timer = setTimeout(() => fn(...args), ms);
  };
}

/* Replace a panel's content - unless it would be drawn from exactly the same
 * data as last time. An unchanged refresh then costs nothing on screen: no
 * flicker, no lost hover, no restarted animations, no jump in a long table. */
function commit(body, children, data) {
  const signature = JSON.stringify(data);
  if (body.dataset.drawn === "1" && state.signatures[body.id] === signature) {
    applyClientFilter(body.closest("[data-panel]")?.dataset.panel);
    return false;
  }
  state.signatures[body.id] = signature;
  body.dataset.drawn = "1";
  const page = document.scrollingElement || document.documentElement;
  const readingAt = page.scrollTop;
  body.replaceChildren(...children.filter(Boolean));
  if (page.scrollTop !== readingAt) page.scrollTop = readingAt;
  countUpIn(body);
  applyClientFilter(body.closest("[data-panel]")?.dataset.panel);
  // Prices drawn here change with each live tick from now on (live_ticks.js).
  if (typeof LiveTicks !== "undefined") LiveTicks.scan();
  return true;
}

/* A stock symbol that opens the stock's own view (chart, figures, events).
 * No symbol means no identified security: a plain dash, never a guess.
 * `nifty500` marks a stock in NSE's Nifty 500 list: a tag beside the symbol,
 * and its row is highlighted (CSS, tr:has(td.n500)). */
function symbolCell(symbol, isin, securityId, nifty500 = false) {
  if (!symbol && !isin) return cell("not identified", "hint");
  const button = el("button", {
    class: "sym",
    type: "button",
    title: "Open chart and analysis",
    text: symbol || isin,
    onclick: () => openStock({ securityId, symbol, isin }),
  });
  return nifty500 ? el("td", { class: "n500" }, [button, n500Tag()]) : el("td", {}, button);
}

function n500Tag() {
  return el("span", { class: "n500-tag", title: "In NSE's Nifty 500 index", text: "Nifty 500" });
}

/* Above a highlighted list: how many of its rows are about Nifty 500 stocks. */
function n500Legend(...lists) {
  const rows = lists.flat();
  const marked = rows.filter((row) => row && row.nifty500).length;
  return el("p", { class: "hint n500-legend" }, [
    n500Tag(),
    ` ${marked} of ${rows.length} row${rows.length === 1 ? "" : "s"} here ${marked === 1 ? "is" : "are"} about Nifty 500 stocks - highlighted.`,
  ]);
}

/* A signed percentage in the up/down colour. Blank - not zero - when missing. */
function changeCell(value) {
  if (value === null || value === undefined || Number.isNaN(Number(value))) return cell("", "num");
  const n = Number(value);
  return el("td", { class: `num ${n > 0 ? "up" : n < 0 ? "down" : ""}` },
    `${n > 0 ? "▲ +" : n < 0 ? "▼ " : ""}${n.toFixed(2)}%`);
}

/* changeCell, changing with the instrument's live ticks (live_ticks.js). */
function liveChangeCell(value, ref) {
  const td = changeCell(value);
  for (const [key, val] of Object.entries(tickAttrs(ref, "change_pct", "arrow"))) if (val) td.setAttribute(key, val);
  return td;
}

function statusTag(status) {
  return el("td", {}, el("span", { class: `tag status-${status}`, text: status || "—" }));
}

function sentimentCell(sentiment) {
  if (!sentiment) return cell("");
  return el("td", {}, el("span", { class: `tag sentiment-${sentiment}`, text: sentiment }));
}

/* One figure card. `tone` colours its edge: up, down, warn or muted. */
function kpi(label, value, options = {}) {
  return el("div", { class: `cell${options.tone ? ` tone-${options.tone}` : ""}`, title: options.title || null }, [
    el("div", { class: "label", text: label }),
    el("div", {
      class: `value${options.small ? " small" : ""}${options.cls ? ` ${options.cls}` : ""}`,
      "data-count": typeof value === "number" && Number.isFinite(value) ? String(value) : null,
      text: value === null || value === undefined ? "—" : String(value),
    }),
    options.delta ? el("div", { class: `delta ${options.deltaCls || ""}`, text: options.delta }) : null,
  ]);
}

function statGridOf(pairs) {
  return el("div", { class: "grid" }, pairs.map(([label, value, options]) => kpi(label, value, options || {})));
}

/* Numbers count up when a panel is drawn. Skipped for reduced motion. */
function countUpIn(root) {
  if (!root || (window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches)) return;
  for (const node of root.querySelectorAll("[data-count]")) {
    const target = Number(node.dataset.count);
    if (!Number.isFinite(target) || Math.abs(target) < 2) continue;
    const decimals = String(node.dataset.count).includes(".") ? 2 : 0;
    const start = performance.now();
    const step = (now) => {
      // A frame's timestamp can be a little before `start`: never below 0,
      // or the first frame shows a negative number.
      const t = Math.max(0, Math.min(1, (now - start) / 700));
      const eased = 1 - Math.pow(1 - t, 3);
      node.textContent = (target * eased).toLocaleString("en-IN", {
        minimumFractionDigits: decimals, maximumFractionDigits: decimals,
      });
      if (t < 1) requestAnimationFrame(step);
    };
    requestAnimationFrame(step);
  }
}

function chartCard(title, subtitle, body, options = {}) {
  return el("div", { class: "chart-card", style: options.span ? `grid-column: span ${options.span}` : null }, [
    el("div", { class: "chart-card-head" }, [
      el("div", { class: "chart-card-title", text: title }),
      subtitle ? el("div", { class: "chart-card-sub", text: subtitle }) : null,
    ]),
    body,
  ]);
}

function skeleton(rows = 4) {
  return el("div", {}, [
    el("span", { class: "skeleton tall" }),
    ...Array.from({ length: rows }, () => el("span", { class: "skeleton" })),
  ]);
}

const TAB_ICONS = {
  market: "M3 17l5-5 4 4 8-8M15 8h5v5",
  news: "M4 5h13v14H6a2 2 0 0 1-2-2zM17 9h3v8a2 2 0 0 1-2 2M8 9h5M8 13h5",
  nifty500: "M4 20V10M10 20V4M16 20v-7M22 20H2",
  global: "M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18zM3.6 9h16.8M3.6 15h16.8M12 3a14 14 0 0 1 0 18M12 3a14 14 0 0 0 0 18",
  premarket: "M12 3v2M5.6 5.6 7 7M3 12h2M12 8a4 4 0 0 0-4 4h8a4 4 0 0 0-4-4zM3 16h18M6 20h12",
  live: "M3 12h4l3-7 4 14 3-7h4",
  corporate_actions: "M12 3v18M17 7H9.5a3 3 0 0 0 0 6h5a3 3 0 0 1 0 6H6",
  business_events: "M4 8h16v11H4zM9 8V5h6v3M4 13h16",
  announcements: "M4 10v4h3l6 4V6L7 10zM17 9a4 4 0 0 1 0 6",
  rumours: "M12 3a9 9 0 1 0 9 9M12 8v5M12 16v.5",
  movers: "M4 18l6-6 3 3 7-8M14 7h6v6",
  investigation: "M11 4a7 7 0 1 0 0 14 7 7 0 0 0 0-14zM20 20l-4-4",
  history: "M3 12a9 9 0 1 0 3-6.7L3 8M3 3v5h5M12 8v4l3 2",
  backtest: "M4 4v16h16M8 16l3-4 3 2 5-7M17 7h2v2",
  stock_analysis: "M10 4a6 6 0 1 0 0 12 6 6 0 0 0 0-12zM20 20l-5.6-5.6M7 12l2-2 2 1.5L13 8",
  etfs: "M4 6h16v12H4zM4 10h16M8 14h3M13 14l2-2 2 2",
  hot_stocks: "M12 3c2 4-2 5 0 9 1-2 3-2 3-2 2 3 1 8-3 9-4-1-6-4-5-8 1 2 2 2 2 2-1-4 1-8 3-10z",
  accounts: "M9 11a4 4 0 1 0 0-8 4 4 0 0 0 0 8zM2 21a7 7 0 0 1 14 0M17 11a3 3 0 1 0 0-6M22 21a6 6 0 0 0-4-5.6",
  system: "M12 9a3 3 0 1 0 0 6 3 3 0 0 0 0-6zM19 12l2-1-1-3-2 .3-1.5-1.5.3-2-3-1-1 2h-2l-1-2-3 1 .3 2L6.7 7.3 4.7 7l-1 3 2 1v2l-2 1 1 3 2-.3 1.5 1.5-.3 2 3 1 1-2h2l1 2 3-1-.3-2 1.5-1.5 2 .3 1-3-2-1z",
};

function tabIcon(id) {
  const path = TAB_ICONS[id];
  if (!path) return null;
  const node = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  node.setAttribute("width", "15");
  node.setAttribute("height", "15");
  node.setAttribute("viewBox", "0 0 24 24");
  node.setAttribute("fill", "none");
  node.setAttribute("stroke", "currentColor");
  node.setAttribute("stroke-width", "2");
  node.setAttribute("stroke-linecap", "round");
  node.setAttribute("stroke-linejoin", "round");
  const p = document.createElementNS("http://www.w3.org/2000/svg", "path");
  p.setAttribute("d", path);
  node.append(p);
  return node;
}

/* --- header ------------------------------------------------------------- */

function revealTab(id) {
  const strip = document.getElementById("tabs");
  const tab = strip && strip.querySelector(`[data-tab="${id}"]`);
  if (!tab || strip.scrollWidth <= strip.clientWidth) return;
  const stripBox = strip.getBoundingClientRect();
  const tabBox = tab.getBoundingClientRect();
  const offset = tabBox.left - stripBox.left - (stripBox.width - tabBox.width) / 2;
  strip.scrollBy({ left: offset, behavior: "smooth" });
}

function renderHeader(health) {
  document.getElementById("clock").textContent = health.now_ist;

  const phasePill = document.getElementById("phase-pill");
  phasePill.textContent = `Phase ${health.phase}`;
  phasePill.className = "pill";

  const marketPill = document.getElementById("market-pill");
  const open = health.scheduler_running;
  const label = marketPill.querySelector("span:last-child") || marketPill;
  label.textContent = open ? "collecting" : "not collecting";
  marketPill.title = open ? "The scheduler is running: news and filings are being collected."
    : "The scheduler is stopped on this copy: nothing new is being collected here.";
  marketPill.className = `pill ${open ? "ok" : "warn"}`;
}

function renderWarnings(warnings) {
  const box = document.getElementById("warnings");
  // Keep whatever the user chose across the periodic refresh.
  const previous = box.querySelector("details");
  const open = previous ? previous.open : window.innerWidth > 640;
  box.replaceChildren();
  if (!warnings || !warnings.length) {
    box.hidden = true;
    return;
  }
  box.hidden = false;
  /* Always shown, never suppressed; on a phone it starts as one line with the
   * count, so the dashboard is not hidden below the warnings. */
  box.append(
    el("details", open ? { open: "open" } : {}, [
      el("summary", { text: `${warnings.length} startup warning${warnings.length === 1 ? "" : "s"}` }),
      el("ul", {}, warnings.map((w) => el("li", { text: w }))),
    ])
  );
}

/* --- tabs and section placeholders ------------------------------------- */

function renderTabs(payload) {
  state.sections = payload.sections;
  state.refreshSeconds = payload.refresh_seconds || 0;
  if ((payload.live_refresh_seconds || 0) !== (state.liveRefreshSeconds || 0)) {
    state.liveRefreshSeconds = payload.live_refresh_seconds || 0;
    scheduleLiveRefresh();
  }

  /* Config that is read and then ignored is worse than no config: it tells
   * the user they turned a panel off while it stays on screen. These three
   * flags had never been acted on. */
  state.separateRumourSection = payload.separate_rumour_section !== false;
  applyPanelFlags(payload);

  /* Rebuild only when what the tabs are made of has changed. Rebuilding on
   * every refresh wiped whatever the user was typing into a panel. */
  const signature = JSON.stringify([
    payload.sections.map((s) => [s.id, s.available, s.title, s.paused, s.parent]),
    state.separateRumourSection,
    Boolean(state.me && state.me.is_admin),
  ]);
  if (signature === state.tabSignature && document.querySelector("[data-panel]")) {
    selectTab(state.activeTab);
    return;
  }
  state.tabSignature = signature;

  const tabs = document.getElementById("tabs");
  const panels = document.getElementById("panels");
  // The System panel is static markup; held on to so a rebuild keeps it.
  state.systemPanel = state.systemPanel || document.getElementById("system-panel");
  tabs.replaceChildren();
  panels.replaceChildren();
  state.signatures = {};

  if (!state.activeTab) {
    state.activeTab = payload.default_tab || payload.sections[0]?.id;
  }
  // Paused tabs (dashboard.paused_sections) - the live-price ones while no
  // broker API is set up - are left off the dashboard altogether.
  const shown = payload.sections.filter((section) =>
    !section.paused && !(section.id === "rumours" && !state.separateRumourSection));
  // A tab the config just removed would otherwise leave every panel hidden.
  const reachable = new Set([...shown.map((s) => s.id), "system", ...(state.me?.is_admin ? ["accounts"] : [])]);
  if (!reachable.has(state.activeTab)) {
    state.activeTab = reachable.has(payload.default_tab) && payload.default_tab !== "system"
      ? payload.default_tab
      : shown[0]?.id;
  }

  for (const section of payload.sections) {
    if (section.paused) continue;
    /* separate_rumour_section: false means "do not give rumours their own
     * tab". It does not, and cannot, mean "mix them into the confirmed
     * lists" - the spec forbids that outright - so they are rendered inside
     * the News Feed tab under their own heading instead. */
    if (section.id === "rumours" && !state.separateRumourSection) continue;

    // A sub-section (News Feed's Corporate Actions, Big Orders, Official
    // Announcements, Rumours) has no tab in the top row: it is reached from
    // its parent's sub-tab bar.
    if (!section.parent) {
      const tab = el("button", { class: "tab", type: "button", "data-tab": section.id, onclick: () => selectTab(section.id, { userChose: true }) }, [
        tabIcon(section.id),
        section.title,
        section.available ? null : el("span", { class: "phase-tag", text: `P${section.phase}` }),
      ]);
      tabs.append(tab);
    }

    const body = section.available
      ? el("div", { class: "section-body", id: `body-${section.id}` }, [
          el("p", { class: "hint", text: "Loading..." }),
        ])
      : el("div", { class: "placeholder" }, [
          el("div", { class: "phase-line", text: `Not collecting yet — delivered in Phase ${section.phase}.` }),
          el("p", {
            text:
              "This panel is empty because the phase that fills it has not been built, " +
              "not because there is no news. It will never show blank data as if it were a real result.",
          }),
        ]);

    const children = subsections(section.parent || section.id, shown);
    const panel = el("section", { class: "panel", "data-panel": section.id, "data-parent": section.parent || null, hidden: "hidden" }, [
      children.length ? subtabBar(section.parent || section.id, children) : null,
      el("h2", { text: section.title }),
      el("p", { class: "hint", text: section.description }),
      section.available ? filterBar(section.id) : null,
      body,
    ]);
    panels.append(panel);
  }

  // Accounts: the owner's list of who has an account - never their stocks.
  if (state.me && state.me.is_admin) {
    tabs.append(el("button", { class: "tab", type: "button", "data-tab": "accounts", onclick: () => selectTab("accounts", { userChose: true }) }, [
      tabIcon("accounts"), "Accounts",
    ]));
    panels.append(el("section", { class: "panel", "data-panel": "accounts", hidden: "hidden" }, [
      el("h2", { text: "Accounts" }),
      el("p", {
        class: "hint",
        text: "Everyone who has created an account, when they joined and last signed in, and how many " +
          "Hot Stocks each has. You see the count, never which stocks - their lists are private.",
      }),
      filterBar("accounts"),
      el("div", { class: "section-body", id: "body-accounts" }, el("p", { class: "hint", text: "Loading..." })),
    ]));
  }

  // System: sources, jobs, the window - its own tab, fetched only when open.
  tabs.append(el("button", { class: "tab", type: "button", "data-tab": "system", onclick: () => selectTab("system", { userChose: true }) }, [
    tabIcon("system"), "System",
  ]));
  const system = state.systemPanel;
  if (system) {
    system.dataset.panel = "system";
    if (!system.querySelector(".filterbar")) system.querySelector(".hint")?.after(filterBar("system"));
    panels.append(system);
  }
  selectTab(state.activeTab);
}

/* --- search and filters on every tab ----------------------------------- */

/* Each chip names the event types (and corporate-action types) it covers,
 * and the words that mark a row as that kind where a table has no type. */
const ACTION_CHIPS = [
  { id: "dividend", label: "Dividend", types: ["dividend", "special_dividend"], words: ["dividend"] },
  { id: "bonus", label: "Bonus", types: ["bonus_issue"], words: ["bonus"] },
  { id: "split", label: "Split", types: ["stock_split"], words: ["split", "sub-division"] },
  { id: "buyback", label: "Buyback", types: ["buyback"], words: ["buyback", "buy-back", "buy back"] },
  { id: "rights", label: "Rights", types: ["rights_issue"], words: ["rights issue", "rights_issue"] },
  { id: "results", label: "Results", types: ["results", "guidance"], words: ["result", "earnings", "guidance"] },
  { id: "orders", label: "Orders & contracts",
    types: ["big_order", "export_order", "order_loss", "major_contract", "government_order"],
    words: ["order", "contract"] },
  { id: "mna", label: "M&A",
    types: ["acquisition", "merger", "merger_acquisition", "demerger", "stake_purchase", "stake_sale", "joint_venture"],
    words: ["acquisition", "acquire", "merger", "amalgamation", "demerger", "stake"] },
  { id: "funds", label: "Fund raising", types: ["fund_raising", "qip", "preferential_issue", "ipo"],
    words: ["fund raising", "fund_raising", "qip", "preferential", "ipo"] },
  { id: "board", label: "Board meeting", types: ["board_meeting"], words: ["board meeting", "board_meeting"] },
  { id: "management", label: "Management", types: ["management_change", "promoter_activity"],
    words: ["management_change", "appoint", "resign", "promoter"] },
  { id: "rating", label: "Rating", types: ["credit_rating_change"], words: ["rating"] },
  { id: "legal", label: "Legal & regulatory", types: ["court_legal", "insolvency_nclt", "regulatory_decision", "sebi"],
    words: ["court", "nclt", "insolvency", "sebi", "penalty"] },
];

const chipsFor = (...ids) => ACTION_CHIPS.filter((chip) => ids.includes(chip.id));

const STATUSES = ["CONFIRMED", "REPORTED", "UNCONFIRMED", "RUMOUR", "DENIED"];
const SENTIMENTS = ["Positive", "Negative", "Neutral", "Mixed"];

/* Which tabs search on the server (so every stored row is searched, not just
 * the ones on screen) and which filter the rows already drawn. */
const FILTERS = {
  market: { placeholder: "Filter stocks and sectors on this tab" },
  news: { server: true, chips: ACTION_CHIPS, status: true, sentiment: true },
  nifty500: { server: true, chips: ACTION_CHIPS, status: true, sentiment: true,
    placeholder: "Search Nifty 500 news: stock, company or headline" },
  global: { server: true, placeholder: "Search world news: Fed, tariffs, oil, Nvidia, Trump, rupee" },
  commodities: { server: true, placeholder: "Search commodity news: gold, crude, OPEC, copper, cotton" },
  premarket: { chips: ACTION_CHIPS, status: true, sentiment: true, placeholder: "Filter this report by stock or headline" },
  live: { placeholder: "Filter by stock" },
  corporate_actions: { server: true, chips: chipsFor("dividend", "bonus", "split", "buyback", "rights", "mna", "funds") },
  business_events: { server: true, status: true, sentiment: true },
  announcements: { server: true, chips: ACTION_CHIPS, placeholder: "Search filings: company, symbol, subject" },
  rumours: { server: true, chips: ACTION_CHIPS, placeholder: "Search unconfirmed items" },
  movers: { placeholder: "Filter movers by stock" },
  investigation: { server: true, placeholder: "Search investigations: symbol or company (all of them)" },
  history: { placeholder: "Filter the tables below (use the search form for older events)" },
  hot_stocks: { placeholder: "Filter your watchlist" },
  system: { placeholder: "Filter sources and jobs" },
  accounts: { placeholder: "Filter accounts by username" },
};

function filterState(sectionId) {
  if (!state.filters[sectionId]) {
    state.filters[sectionId] = { q: "", chips: new Set(), status: "", sentiment: "" };
  }
  return state.filters[sectionId];
}

function chosenChips(sectionId) {
  const config = FILTERS[sectionId] || {};
  const chips = config.chips || (sectionId === "business_events" ? BUSINESS_CHIPS() : []);
  const f = filterState(sectionId);
  return chips.filter((chip) => f.chips.has(chip.id));
}

function isFiltering(sectionId) {
  const f = filterState(sectionId);
  return Boolean(f.q.trim() || f.chips.size || f.status || f.sentiment);
}

/* The Business Events tab filters by the seven kinds it is built around. */
function BUSINESS_CHIPS() {
  return BUSINESS_EVENT_KINDS.map(([label, types]) => ({
    id: `biz-${label}`, label, types, words: [label.toLowerCase(), ...types],
  }));
}

/* Query parameters for the /api/events-backed tabs. */
function eventParams(sectionId, base = {}) {
  const f = filterState(sectionId);
  const params = new URLSearchParams(base);
  if (f.q.trim()) params.set("q", f.q.trim());
  const types = chosenChips(sectionId).flatMap((chip) => chip.types);
  if (types.length) params.set("event_types", types.join(","));
  if (f.status) params.set("status", f.status);
  if (f.sentiment) params.set("sentiment", f.sentiment);
  if (isFiltering(sectionId)) params.set("limit", "300");
  return params.toString();
}

function searchIcon() {
  const node = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  node.setAttribute("width", "15");
  node.setAttribute("height", "15");
  node.setAttribute("viewBox", "0 0 24 24");
  node.setAttribute("fill", "none");
  node.setAttribute("stroke", "currentColor");
  node.setAttribute("stroke-width", "2");
  node.setAttribute("stroke-linecap", "round");
  const circle = document.createElementNS("http://www.w3.org/2000/svg", "circle");
  circle.setAttribute("cx", "11");
  circle.setAttribute("cy", "11");
  circle.setAttribute("r", "7");
  const handle = document.createElementNS("http://www.w3.org/2000/svg", "path");
  handle.setAttribute("d", "m20 20-3.5-3.5");
  node.append(circle, handle);
  return node;
}

function filterBar(sectionId) {
  const config = FILTERS[sectionId];
  if (!config) return null;
  const f = filterState(sectionId);
  const changed = debounce(() => refilter(sectionId), config.server ? 350 : 100);
  const children = [
    el("label", { class: "search-box" }, [
      searchIcon(),
      el("input", {
        type: "search",
        placeholder: config.placeholder || "Search stock, company or headline",
        value: f.q,
        oninput: (event) => {
          f.q = event.target.value;
          changed();
        },
      }),
    ]),
  ];
  const chips = config.chips || (sectionId === "business_events" ? BUSINESS_CHIPS() : null);
  if (chips) {
    children.push(el("div", { class: "chips" }, chips.map((chip) =>
      el("button", {
        class: `chip${f.chips.has(chip.id) ? " on" : ""}`,
        type: "button",
        text: chip.label,
        onclick: (event) => {
          if (f.chips.has(chip.id)) f.chips.delete(chip.id);
          else f.chips.add(chip.id);
          event.currentTarget.classList.toggle("on", f.chips.has(chip.id));
          changed();
        },
      })
    )));
  }
  const select = (key, values, label) => el("select", {
    class: "select",
    "aria-label": label,
    onchange: (event) => {
      f[key] = event.target.value;
      changed();
    },
  }, [el("option", { value: "", text: label }), ...values.map((v) => el("option", { value: v, text: v }))]);
  if (config.status) children.push(select("status", STATUSES, "Any status"));
  if (config.sentiment) children.push(select("sentiment", SENTIMENTS, "Any sentiment"));
  children.push(
    el("span", { class: "filter-count", id: `filter-count-${sectionId}` }),
    el("button", {
      class: "filter-clear",
      type: "button",
      text: "Clear",
      onclick: (event) => {
        const bar = event.currentTarget.closest(".filterbar");
        state.filters[sectionId] = { q: "", chips: new Set(), status: "", sentiment: "" };
        bar.replaceWith(filterBar(sectionId));
        refilter(sectionId);
      },
    }),
  );
  return el("div", { class: "filterbar", "data-filter": sectionId }, children);
}

function refilter(sectionId) {
  if ((FILTERS[sectionId] || {}).server && SECTION_RENDERERS[sectionId]) {
    SECTION_RENDERERS[sectionId]().catch(() => {});
  } else {
    applyClientFilter(sectionId);
  }
}

/* Hide the rows already drawn that do not match. In a table marked
 * server-filtered the server has already applied the search text, matching
 * fields (a company's full name) the row may not show, so only the chips and
 * selects are checked there; in one marked server-all it applied every
 * filter, and its rows are left as they are. */
function applyClientFilter(sectionId) {
  if (!sectionId) return;
  const panel = document.querySelector(`[data-panel="${sectionId}"]`);
  if (!panel) return;
  const f = filterState(sectionId);
  const q = f.q.trim().toLowerCase();
  const chips = chosenChips(sectionId);
  const status = f.status ? new RegExp(`\\b${f.status}\\b`, "i") : null;
  const sentiment = f.sentiment ? new RegExp(`\\b${f.sentiment}\\b`, "i") : null;
  let shown = 0;
  let total = 0;
  for (const row of panel.querySelectorAll("tbody tr")) {
    if (row.querySelector("td.empty")) continue;
    if (row.classList.contains("detail-row")) {
      // An opened source panel follows its headline row.
      row.classList.toggle("filtered-out", Boolean(row.previousElementSibling?.classList.contains("filtered-out")));
      continue;
    }
    total += 1;
    if (row.closest(".server-all")) {
      row.classList.remove("filtered-out");
      shown += 1;
      continue;
    }
    const text = row.textContent.toLowerCase();
    let keep = !q || Boolean(row.closest(".server-filtered")) || text.includes(q);
    if (keep && chips.length) {
      keep = chips.some((chip) => [...chip.types, ...chip.words].some((word) => {
        const w = word.toLowerCase();
        return text.includes(w) || text.includes(w.replace(/_/g, " "));
      }));
    }
    if (keep && status) keep = status.test(row.textContent);
    if (keep && sentiment) keep = sentiment.test(row.textContent);
    row.classList.toggle("filtered-out", !keep);
    if (keep) shown += 1;
  }
  for (const tile of panel.querySelectorAll(".heat-tile")) {
    tile.hidden = Boolean(q) && !tile.textContent.toLowerCase().includes(q);
  }
  const counter = document.getElementById(`filter-count-${sectionId}`);
  if (counter) {
    counter.textContent = isFiltering(sectionId) ? `${shown} of ${total} rows match` : `${total} rows`;
  }
}

/* The two system-panel flags. Hidden rather than skipped on render, so
 * turning one back on does not need a reload. */
function applyPanelFlags(payload) {
  const coverage = document.getElementById("coverage-wrap");
  if (coverage) coverage.hidden = payload.show_coverage_panel === false;
  const sources = document.getElementById("sources-wrap");
  if (sources) sources.hidden = payload.show_source_status_panel === false;
}

/* Every refresh re-selects the open tab, so selecting must never move the
 * page: it used to scroll the tab into view, which yanked a reader back to
 * the tab bar every 15 seconds. Only a tab the user taps is brought into
 * view - and only sideways, inside the tab row (a phone's tabs scroll). */
/* The sections shown as sub-tabs of a tab (News Feed's four), in order. */
function subsections(parentId, shown) {
  return (shown || state.sections || []).filter((s) => s.parent === parentId && !s.paused &&
    !(s.id === "rumours" && !state.separateRumourSection));
}

/* The sub-tab bar at the top of a tab and of each of its sub-sections. */
function subtabBar(parentId, children) {
  const parent = (state.sections || []).find((s) => s.id === parentId);
  const items = [[parentId, parentId === "news" ? "All news" : (parent ? parent.title : parentId)],
    ...children.map((s) => [s.id, s.title])];
  return el("div", { class: "subtabs section-subtabs", role: "tablist", "data-subtabs": parentId }, items.map(([id, title]) =>
    el("button", { class: "subtab", type: "button", role: "tab", "data-sub": id,
      onclick: () => { state.subView = { ...(state.subView || {}), [parentId]: id }; selectTab(id, { userChose: true }); } },
      [tabIcon(id), title])));
}

function selectTab(id, options = {}) {
  // A sub-section opens its parent tab, showing that sub-section.
  const section = (state.sections || []).find((s) => s.id === id);
  if (section && section.parent) {
    state.subView = { ...(state.subView || {}), [section.parent]: id };
    id = section.parent;
  }
  state.activeTab = id;
  const sub = (state.subView || {})[id] || id;
  for (const tab of document.querySelectorAll(".tab")) {
    tab.classList.toggle("active", tab.dataset.tab === id);
  }
  if (options.userChose) revealTab(id);
  for (const panel of document.querySelectorAll("[data-panel]")) {
    const parent = panel.dataset.parent;
    panel.hidden = parent ? !(parent === id && sub === panel.dataset.panel) : panel.dataset.panel !== id || sub !== id;
  }
  for (const button of document.querySelectorAll(`[data-subtabs="${id}"] .subtab`)) {
    button.classList.toggle("on", button.dataset.sub === sub);
    button.setAttribute("aria-selected", button.dataset.sub === sub ? "true" : "false");
  }
  const target = sub;
  const renderer = SECTION_RENDERERS[target];
  if (renderer) {
    renderer().catch((error) => {
      const body = document.getElementById(`body-${target}`);
      if (body) {
        // Not "drawn": the next successful load must replace this message.
        body.dataset.drawn = "";
        body.replaceChildren(el("p", { class: "warn-line", text: `Could not load: ${error.message}` }));
      }
    });
  }
}

/* --- news feed (Phase 2) ----------------------------------------------- */

async function renderNewsSection() {
  const body = document.getElementById("body-news");
  if (!body) return;
  await refreshWatchedSymbols();

  const filtering = isFiltering("news");
  const [events, articles, undated] = await Promise.all([
    getJson(`/api/events?${eventParams("news", { limit: "60" })}`),
    getJson("/api/articles?limit=60"),
    getJson("/api/articles/undated?limit=10"),
  ]);

  const stats = articles.stats || {};
  const eventStats = events.stats || {};
  const statGrid = statGridOf([
    ["Articles stored", stats.total ?? 0],
    ["Relevant", stats.relevant ?? 0, { tone: "up" }],
    ["Filtered out", stats.filtered_out ?? 0, { tone: "muted" }],
    ["No published time", stats.undated ?? 0, { tone: "warn" }],
    ["Events", eventStats.total ?? 0],
    ["Multi-source events", eventStats.multi_source ?? 0],
    ["Confirmed", eventStats.confirmed ?? 0, { tone: "up" }],
    ["Reported", eventStats.reported ?? 0],
    ["Unconfirmed", eventStats.unconfirmed ?? 0, { tone: "warn" }],
    ["Rumour", eventStats.rumour ?? 0, { tone: "warn" }],
    ["Denied", eventStats.denied ?? 0, { tone: "down" }],
  ]);

  const eventTable = el("div", { class: "table-wrap server-all" }, el("table", {},
    table(
      ["Time (IST)", "Status", "Sentiment", "Event type", "Symbol", "Headline", "Value", "Sources", ""],
      (events.events || []).map((event) => [
        cell(event.at_display),
        statusTag(event.status),
        sentimentCell(event.sentiment),
        cell(event.event_type ? event.event_type.replace(/_/g, " ") : ""),
        // "not identified" rather than blank: an event whose subject the
        // entity layer could not settle is a different thing from one with
        // no subject.
        event.nse_symbol
          ? symbolCell(event.nse_symbol, event.isin, event.security_id)
          : cell(event.company_name || "not identified", "hint"),
        headlineCell(event.headline, event.ai, event.id),
        cell(event.financial_value_text),
        cell(event.source_count, "num"),
        hotStockCell(event.nse_symbol, event.isin),
      ]),
      filtering ? "Nothing matches these filters." : "No events yet. Run: python run.py --collect"
    )
  ));

  const articleTable = el("div", { class: "table-wrap" }, el("table", {},
    table(
      ["Time (IST)", "Source", "Status", "Sentiment", "Event type", "Headline"],
      (articles.articles || []).map((article) => [
        cell(article.at_display),
        cell(article.source, "mono"),
        statusTag(article.status),
        sentimentCell(article.sentiment),
        cell(article.event_type ? article.event_type.replace(/_/g, " ") : ""),
        article.url
          ? el("td", {}, el("a", { href: article.url, target: "_blank", rel: "noopener", text: article.headline }))
          : cell(article.headline),
      ]),
      "No articles yet."
    )
  ));

  const children = [
    statGrid,
    el("h3", { text: filtering ? `Events matching your search (${events.count})` : "Events (deduplicated across sources)" }),
    el("p", {
      class: "hint",
      text: filtering
        ? "Searched across every stored event, not just the latest ones."
        : "One row per real-world event. Every source that carried it is kept; nothing is deleted.",
    }),
    eventTable,
    el("h3", { text: "Articles as collected" }),
    el("p", { class: "hint", text: "Original headlines, with each source's own timestamp shown only as precisely as it is actually known." }),
    articleTable,
  ];

  if ((undated.count || 0) > 0) {
    children.push(
      el("h3", { text: `No published time (${undated.count})` }),
      el("p", { class: "hint", text: undated.note }),
      el("div", { class: "table-wrap" }, el("table", {},
        table(
          ["Detected (IST)", "Source", "Headline"],
          (undated.articles || []).map((a) => [
            cell(ist(a.detected_at, true)),
            cell(a.source, "mono"),
            cell(a.headline),
          ]),
          ""
        )
      ))
    );
  }

  if (!state.separateRumourSection) {
    /* The config asked for no separate rumour tab. It cannot ask for rumours
     * to be mixed into the confirmed lists - the spec forbids that - so they
     * come here, below everything else, under their own warning. */
    children.push(
      el("h3", { text: "Unofficial / Rumours" }),
      el("p", {
        class: "warn-line",
        text:
          "Nothing below this line is confirmed. Shown in this tab because " +
          "separate_rumour_section is off in config; still never mixed into " +
          "the lists above.",
      }),
      el("div", { id: "news-rumours" }, el("p", { class: "hint", text: "Loading..." }))
    );
  }

  const redrawn = commit(body, children, [events, articles, undated, state.separateRumourSection]);

  if (!state.separateRumourSection && redrawn) {
    await renderRumoursInto(document.getElementById("news-rumours"));
  }
}

/* --- Nifty 500 (News Feed sub-tab) ------------------------------------- */

/* The News Feed's events, only those whose linked stock is in NSE's Nifty 500
 * list. An event with no identified stock is never here: nothing is placed in
 * the index from a headline. */
async function renderNifty500Section() {
  const body = document.getElementById("body-nifty500");
  if (!body) return;
  await refreshWatchedSymbols();

  const filtering = isFiltering("nifty500");
  const payload = await getJson(`/api/events?${eventParams("nifty500", { nifty500: "true", limit: "100" })}`);
  const s = payload.nifty500_stats || {};
  const children = [
    statGridOf([
      ["Nifty 500 stocks", s.members ?? 0, { tone: "muted" }],
      ["With news", s.stocks ?? 0, { tone: "up" }],
      ["Events", s.total ?? 0],
      ["Multi-source", s.multi_source ?? 0],
      ["Confirmed", s.confirmed ?? 0, { tone: "up" }],
      ["Reported", s.reported ?? 0],
      ["Unconfirmed", s.unconfirmed ?? 0, { tone: "warn" }],
      ["Rumour", s.rumour ?? 0, { tone: "warn" }],
      ["Denied", s.denied ?? 0, { tone: "down" }],
    ]),
  ];
  if (!s.members) {
    children.push(el("p", {
      class: "warn-line",
      text: "The Nifty 500 list is not loaded yet. It comes from NSE's index file with the security master, " +
        "refreshed at 07:45 IST on trading days, or now: run.py --once refresh_security_master.",
    }));
  }
  children.push(
    el("h3", { text: filtering ? `Nifty 500 events matching your search (${payload.count})` : "Nifty 500 events" }),
    el("p", {
      class: "hint",
      text: (filtering ? "Searched across every stored Nifty 500 event. " : "The newest first. ") +
        "Each row's status says how far it is confirmed - a rumour stays marked as one.",
    }),
    el("div", { class: "table-wrap server-all" }, el("table", {},
      table(
        ["Time (IST)", "Status", "Sentiment", "Event type", "Symbol", "Company", "Headline", "Value", "Sources", ""],
        (payload.events || []).map((event) => [
          cell(event.at_display),
          statusTag(event.status),
          sentimentCell(event.sentiment),
          cell(event.event_type ? event.event_type.replace(/_/g, " ") : ""),
          symbolCell(event.nse_symbol, event.isin, event.security_id),
          cell(event.company_name),
          headlineCell(event.headline, event.ai, event.id),
          cell(event.financial_value_text),
          cell(event.source_count, "num"),
          hotStockCell(event.nse_symbol, event.isin),
        ]),
        filtering ? "No Nifty 500 event matches these filters." : "No news about a Nifty 500 stock yet."
      )
    )),
  );
  commit(body, children, [payload]);
}

/* The rumour table, rendered into whichever container is passed. Used by the
 * Rumours tab and, when that tab is switched off, by the News Feed tab. */
/* Rumours come only from their own endpoint - never from a widened events
 * query - so nothing confirmed can appear in this list. */
const RUMOURS_ENDPOINT = "/api/rumours";

async function renderRumoursInto(target) {
  if (!target) return;
  const q = target.id === "body-rumours" ? filterState("rumours").q.trim() : "";
  const payload = await getJson(`${RUMOURS_ENDPOINT}?limit=80${q ? `&q=${encodeURIComponent(q)}` : ""}`);
  commit(target, [
    el("p", { class: "warn-line", text: payload.note }),
    el("p", {
      class: "hint",
      text:
        `Statuses included: ${(payload.statuses_included || []).join(", ")}. ` +
        "Confirmed items are in Official Announcements and the News Feed, never here.",
    }),
    n500Legend(payload.events || []),
    el("div", { class: `table-wrap${q ? " server-filtered" : ""}` }, el("table", {},
      table(
        ["Event time (IST)", "Status", "Event type", "Sentiment", "Symbol", "Headline", "Sources", "Official", ""],
        (payload.events || []).map((row) => [
          cell(ist(row.event_at, true)),
          statusTag(row.status),
          cell(row.event_type ? row.event_type.replace(/_/g, " ") : ""),
          sentimentCell(row.sentiment),
          row.nse_symbol
            ? symbolCell(row.nse_symbol, row.isin, row.security_id, row.nifty500)
            : cell(row.company_name || "not identified", "hint"),
          headlineCell(row.headline, null, row.id),
          cell(row.source_count, "num"),
          cell(row.official_source_count, "num"),
          hotStockCell(row.nse_symbol, row.isin),
        ]),
        q ? "No unconfirmed item matches." :
          "Nothing unconfirmed right now. No unofficial sources are configured yet, so this reflects news-tier reports only."
      )
    )),
  ], [payload, q]);
}

/* --- official announcements (Phase 3) ---------------------------------- */

async function renderAnnouncementsSection() {
  const body = document.getElementById("body-announcements");
  if (!body) return;
  await refreshWatchedSymbols();

  const q = filterState("announcements").q.trim();
  const [filings, clarifications, lag, actions] = await Promise.all([
    getJson(`/api/announcements?limit=${q ? 300 : 80}${q ? `&q=${encodeURIComponent(q)}` : ""}`),
    getJson("/api/announcements/clarifications?limit=25"),
    getJson("/api/announcements/dissemination-lag?limit=25"),
    getJson("/api/corporate-actions?limit=40"),
  ]);

  const stats = filings.stats || {};
  const statGrid = statGridOf([
    ["Filings stored", stats.total ?? 0],
    ["NSE", stats.nse ?? 0],
    ["BSE", stats.bse ?? 0],
    ["SEBI", stats.sebi ?? 0, { tone: "warn" }],
    ["RBI", stats.rbi ?? 0, { tone: "warn" }],
    ["Clarifications", stats.clarifications ?? 0, { tone: "muted" }],
    ["Both exchange times", stats.with_both_times ?? 0, { tone: "muted" }],
    ["With attachment", stats.with_attachment ?? 0, { tone: "muted" }],
    ["Corporate actions", (actions.stats || {}).total ?? 0, { tone: "up" }],
  ]);

  const filingTable = el("div", { class: `table-wrap${q ? " server-filtered" : ""}` }, el("table", {},
    table(
      ["Disseminated (IST)", "Exchange", "Company", "Symbol", "Category", "Subject", "Lag", ""],
      (filings.announcements || []).map((row) => [
        cell(row.filed_at_display),
        cell(row.exchange, "mono"),
        cell(row.company_name),
        row.symbol ? symbolCell(row.symbol, row.isin, row.security_id, row.nifty500) : cell(""),
        cell(row.category),
        row.attachment_url
          ? el("td", {}, el("a", { href: row.attachment_url, target: "_blank", rel: "noopener", text: row.subject }))
          : cell(row.subject),
        cell(row.dissemination_lag_seconds ? `+${row.dissemination_lag_seconds}s` : "", "num"),
        hotStockCell(row.symbol, row.isin),
      ]),
      q ? "No filing matches your search." : "No official filings yet. Run: python run.py --collect"
    )
  ));

  const actionTable = el("div", { class: "table-wrap" }, el("table", {},
    table(
      ["Ex-date", "Type", "Company", "Symbol", "Purpose", "Per share", "Ratio", "Record date", ""],
      (actions.corporate_actions || []).map((row) => [
        cell(row.ex_date),
        el("td", {}, el("span", { class: "tag", text: (row.action_type || "").replace(/_/g, " ") })),
        cell(row.company_name),
        row.symbol ? symbolCell(row.symbol, row.isin, row.security_id, row.nifty500) : cell(""),
        cell(row.purpose),
        cell(row.amount_per_share == null ? "" : row.amount_per_share, "num"),
        cell(row.ratio),
        cell(row.record_date),
        hotStockCell(row.symbol, row.isin),
      ]),
      "No corporate actions collected yet."
    )
  ));

  const children = [
    statGrid,
    n500Legend(filings.announcements || [], actions.corporate_actions || []),
    el("h3", { text: "Official filings" }),
    el("p", {
      class: "hint",
      text:
        "The primary record. Where the exchange states both when it received a filing " +
        "and when it published it, the gap is shown - a price move that began inside " +
        "that gap is a different thing from one that followed the filing.",
    }),
    filingTable,
    el("h3", { text: "Corporate action schedules" }),
    el("p", {
      class: "hint",
      text:
        "Dated schedules rather than news, ordered by ex-date. NSE's API returns no " +
        "broadcast date for these, so the announcement time is often genuinely " +
        "unknown while the schedule itself is complete.",
    }),
    actionTable,
  ];

  if ((lag.filings_with_a_lag || 0) > 0) {
    children.push(
      el("h3", { text: `Receipt to dissemination gaps (${lag.filings_with_a_lag})` }),
      el("p", {
        class: "hint",
        text: `Largest gap so far: ${lag.max_lag_seconds}s, across ${lag.filings_with_both_times} filings that carry both times.`,
      }),
      el("div", { class: "table-wrap" }, el("table", {},
        table(
          ["Lag", "Exchange", "Received (IST)", "Disseminated (IST)", "Subject"],
          (lag.lags || []).map((row) => [
            cell(`+${row.lag_seconds}s`, "num"),
            cell(row.exchange, "mono"),
            cell(ist(row.received_at, true)),
            cell(ist(row.disseminated_at, true)),
            cell(row.subject),
          ]),
          ""
        )
      ))
    );
  }

  children.push(
    el("h3", { text: `Clarifications (${clarifications.count || 0})` }),
    el("p", {
      class: "hint",
      text:
        "An exchange query or a company reply - the mechanism by which a reported " +
        "item becomes confirmed or denied." +
        (clarifications.unlinked
          ? ` ${clarifications.unlinked} of these answer a report that is not in the collected set.`
          : ""),
    }),
    el("div", { class: "table-wrap" }, el("table", {},
      table(
        ["Filed (IST)", "Exchange", "Subject", "Answers"],
        (clarifications.clarifications || []).map((row) => [
          cell(row.filed_at_display),
          cell(row.exchange, "mono"),
          cell(row.subject),
          row.answers
            ? el("td", {}, el("span", { class: `tag status-${row.answers.status}`, text: row.answers.headline }))
            : cell("not in collected set", "hint"),
        ]),
        "No clarification filings collected yet."
      )
    ))
  );

  commit(body, children, [filings, clarifications, lag, actions, q]);
}

/* --- unofficial / rumours (Phase 3) ------------------------------------ */

async function renderRumoursSection() {
  const body = document.getElementById("body-rumours");
  if (!body) return;
  await refreshWatchedSymbols();

  // Deliberately its own panel fed by its own endpoint: nothing confirmed is
  // rendered here, so a rumour can never be read as established fact. The
  // table itself is the shared one, so there is only one place the
  // never-mix-with-confirmed rule lives.
  await renderRumoursInto(body);
}

/* --- global news -------------------------------------------------------- */

/* Readable outlet names for the global feeds; anything else shows as stored. */
const GLOBAL_OUTLETS = [
  ["cnbc_", "CNBC"],
  ["bbc_", "BBC"],
  ["guardian_", "Guardian"],
  ["economic_times_", "Economic Times"],
  ["business_standard_", "Business Standard"],
  ["businessline_", "BusinessLine"],
  ["mint_", "Mint"],
  ["moneycontrol_", "Moneycontrol"],
  ["financial_express_", "Financial Express"],
  ["commodity_economic_times", "Economic Times"],
  ["commodity_businessline", "BusinessLine"],
  ["commodity_oilprice", "OilPrice.com"],
  ["whitehouse_", "White House"],
  ["federal_reserve_", "US Fed"],
];

function outletName(source) {
  const match = GLOBAL_OUTLETS.find(([prefix]) => (source || "").startsWith(prefix));
  return match ? match[1] : source || "";
}

/* Which list is open, how far back and whether only India-linked items show.
 * Kept across refreshes so the periodic redraw does not jump back to News. */
function globalView() {
  if (!state.globalView) state.globalView = { section: "news", days: 3, india: false };
  return state.globalView;
}

function setGlobalView(change) {
  Object.assign(globalView(), change);
  renderGlobalSection().catch(() => {});
}

async function renderGlobalSection() {
  const body = document.getElementById("body-global");
  if (!body) return;
  const view = globalView();
  const q = filterState("global").q.trim();
  const params = new URLSearchParams({ section: view.section, days: String(view.days), limit: "150" });
  if (q) params.set("q", q);
  if (view.india) params.set("india", "true");
  const payload = await getJson(`/api/global?${params}`);

  const subtabs = el("div", { class: "subtabs", role: "tablist" }, (payload.sections || []).map((section) =>
    el("button", {
      class: `subtab subtab-${section.id}${section.id === view.section ? " on" : ""}`,
      type: "button",
      role: "tab",
      "aria-selected": section.id === view.section ? "true" : "false",
      onclick: () => setGlobalView({ section: section.id }),
    }, [section.title, el("span", { class: "count", text: String(section.count) })])
  ));

  const controls = el("div", { class: "row-actions global-controls" }, [
    el("select", {
      class: "select",
      "aria-label": "How far back",
      onchange: (event) => setGlobalView({ days: Number(event.target.value) }),
    }, [1, 3, 7, 14].map((days) => el("option", {
      value: String(days),
      text: days === 1 ? "Last 24 hours" : `Last ${days} days`,
      selected: days === view.days ? "selected" : null,
    }))),
    el("button", {
      class: `chip${view.india ? " on" : ""}`,
      type: "button",
      title: "Only items that name India, the rupee, Sensex/Nifty, RBI or a large Indian group",
      text: "India angle only",
      onclick: () => setGlobalView({ india: !view.india }),
    }),
  ]);

  const sources = payload.sources || {};
  const feedLine = `${sources.enabled ?? 0} world feeds, ${sources.collecting ?? 0} collected so far` +
    ((sources.not_collected || []).length ? ` · ${sources.not_collected.length} not collectable` : "");

  const notice = view.section === "rumours"
    ? el("p", { class: "warn-line", text: `Nothing in this list is confirmed. ${payload.note}` })
    : el("p", { class: view.section === "trump" ? "info-line" : "hint", text: payload.note });

  const unavailable = (sources.unavailable || []).length
    ? el("p", {
        class: "warn-line",
        text: `Not reachable right now: ${sources.unavailable.map((s) => outletName(s.name) + ` (${s.name})`).join(", ")}. ` +
          "Their items will be missing until they recover.",
      })
    : null;

  const rows = (payload.items || []).map((item) => [
    el("td", { title: item.at ? `Detected ${ist(item.detected_at, true)}` : "The source published no time" }, [
      el("div", { text: item.at ? ist(item.at, true) : "time not published" }),
      item.at ? el("div", { class: "hint small", text: ago(item.at) }) : null,
    ]),
    el("td", {}, el("span", { class: "tag outlet", title: item.source, text: outletName(item.source) })),
    statusTag(item.status),
    globalHeadlineCell(item),
  ]);

  const emptyMessage = q || view.india
    ? "Nothing in this list matches. Try a longer period, or clear the search."
    : view.section === "rumours"
      ? "No unconfirmed world items in this period."
      : "Nothing collected for this list yet. The world feeds are read with every news collection.";

  const listTable = el("div", { class: "table-wrap server-all global-list" }, el("table", {},
    table(["Published (IST)", "Source", "Status", "Headline"], rows, emptyMessage)
  ));

  commit(body, [
    subtabs,
    controls,
    notice,
    unavailable,
    el("p", {
      class: "hint",
      text: `${feedLine}. Showing ${payload.count} of ${payload.total} item${payload.total === 1 ? "" : "s"}` +
        `${q ? ` matching “${q}”` : ""}. Click a headline for the summary and the original.`,
    }),
    listTable,
  ], [payload, view]);
}

/* A world headline that opens its summary, a link to the original and the
 * other outlets that ran the same story. */
function globalHeadlineCell(item) {
  const td = el("td", { class: "expandable", tabIndex: 0, title: "Click for the summary and the original" }, [
    item.headline || "—",
    item.india_angle ? el("span", { class: "tag india-tag", title: "Names India directly", text: "India" }) : null,
    (item.also_in || []).length
      ? el("span", { class: "tag muted-tag", text: `+${item.also_in.length} outlet${item.also_in.length === 1 ? "" : "s"}` })
      : null,
  ]);
  const toggle = (event) => {
    if (event.target.closest("a, button")) return;
    const row = td.closest("tr");
    const next = row.nextElementSibling;
    if (next && next.classList.contains("detail-row")) {
      next.remove();
      row.classList.remove("open");
      return;
    }
    row.classList.add("open");
    row.after(el("tr", { class: "detail-row" }, el("td", { colspan: String(row.children.length) }, globalDetail(item))));
  };
  td.addEventListener("click", toggle);
  td.addEventListener("keydown", (event) => {
    if (event.key === "Enter") toggle(event);
  });
  return td;
}

function globalDetail(item) {
  const link = (url, text) => url
    ? el("a", { class: "source-link", href: url, target: "_blank", rel: "noopener noreferrer", text })
    : el("span", { class: "hint", text: "The source published no link." });
  return el("div", { class: "event-detail" }, [
    el("div", { class: "event-detail-head", text: item.original_headline || item.headline }),
    item.summary && item.summary !== item.original_headline
      ? el("p", { class: "hint", text: item.summary.length > 700 ? `${item.summary.slice(0, 700)}…` : item.summary })
      : null,
    el("div", { class: "source-meta" }, [
      el("span", { class: "tag", text: outletName(item.source) }),
      item.source_tier ? el("span", { class: "tag tier", text: String(item.source_tier).replace(/_/g, " ") }) : null,
      item.status ? el("span", { class: `tag status-${item.status}`, text: item.status }) : null,
      el("span", { class: "when", text: item.at_display }),
    ]),
    item.source_status && item.source_status !== item.status
      ? el("div", {
          class: "hint",
          text: `${outletName(item.source)} is a ${String(item.source_tier || "").replace(/_/g, " ")} source ` +
            `(${item.source_status}), but this story rests on unnamed sources or a plan not yet decided, ` +
            "so the claim itself is unconfirmed.",
        })
      : null,
    link(item.url, `Read it on ${outletName(item.source)} ↗`),
    (item.also_in || []).length
      ? el("div", { class: "also-in" }, [
          el("span", { class: "hint", text: "Also reported by: " }),
          ...item.also_in.map((other) => other.url
            ? el("a", { class: "source-link", href: other.url, target: "_blank", rel: "noopener noreferrer", text: `${outletName(other.source)} ↗` })
            : el("span", { class: "tag", text: outletName(other.source) })),
        ])
      : null,
  ]);
}

/* --- hot stocks watchlist (Phase 4) ------------------------------------ */

/* Hot Stocks has three views: your own watchlist, your price alerts, and brokers' calls. */
function hotStocksTabs() {
  if (!state.hotView) state.hotView = "mine";
  return el("div", { class: "subtabs", role: "tablist" }, [["mine", "My Hot Stocks"], ["alerts", "Price alerts"], ["calls", "Upgrades & Downgrades"]].map(([id, title]) =>
    el("button", {
      class: `subtab${id === state.hotView ? " on" : ""}`, type: "button", role: "tab",
      "aria-selected": id === state.hotView ? "true" : "false",
      onclick: () => { state.hotView = id; renderHotStocksSection().catch(() => {}); },
    }, title)));
}

async function renderHotStocksSection() {
  const body = document.getElementById("body-hot_stocks");
  if (!body) return;
  const tabs = hotStocksTabs();
  if (state.hotView === "calls") {
    await renderBrokerCalls(body, tabs);
    return;
  }
  if (state.hotView === "alerts") {
    await renderPriceAlerts(body, tabs);
    return;
  }
  // Kept across the periodic re-render, so a half-typed symbol survives it.
  const typed = document.getElementById("hot-add-input")?.value || "";
  const hadFocus = document.activeElement?.id === "hot-add-input";

  const [payload, telegram] = await Promise.all([getJson("/api/watchlist"), telegramStatus()]);
  const entries = payload.entries || [];
  // Each watched stock's last 30 closes, for its price and trend columns.
  const prices = await Promise.all(entries.slice(0, 40).map((entry) =>
    entry.security_id
      ? getJson(`/api/securities/${entry.security_id}/prices?days=30`).catch(() => null)
      : Promise.resolve(null)
  ));

  const children = [
    tabs,
    el("div", { class: "row-actions" }, [
      el("input", {
        id: "hot-add-input",
        class: "text-input",
        type: "text",
        placeholder: "NSE symbol, BSE code, ISIN or company name",
      }),
      el("button", {
        class: "btn",
        type: "button",
        text: "Add to Hot Stocks",
        onclick: () => addHotStock(),
      }),
    ]),
    el("div", { id: "hot-add-result" }),
    telegramBanner(telegram),
    el("p", {
      class: "hint",
      text:
        `${payload.stats.active} watched, ${payload.stats.pinned} pinned. ` +
        "This list is yours alone - nobody else can see it. Your watched stocks are " +
        "pinned at the top of your Pre-Market report. Removing one keeps the row so " +
        "later research can ask how it behaved after being added.",
    }),
  ];

  if (!entries.length) {
    children.push(
      el("p", {
        class: "placeholder",
        text: "Nothing watched yet. Add a stock above, by symbol, BSE code, ISIN or name.",
      })
    );
  } else {
    children.push(
      el("div", { class: "table-wrap" }, el("table", {},
        table(
          ["", "Symbol", "Company", "Sector", "Last close", "Day", "Last 30 sessions", "30-session change", "Tags", "Note", "Added (IST)", ""],
          entries.map((entry, index) => {
            const history = prices[index];
            const stats = (history && history.stats) || {};
            const closes = ((history && history.bars) || []).map((bar) => bar.close);
            return [
              cell(entry.pinned ? "📌" : ""),
              symbolCell(entry.nse_symbol, entry.isin, entry.security_id),
              cell(entry.company_name),
              cell(entry.sector),
              // Not a blank cell: a blank one would read as a stock with no price.
              stats.last_close == null
                ? cell(entry.price_status || "no end-of-day price stored", "hint")
                : el("td", { class: "num", title: `NSE close, ${stats.last_date} - live while it trades`,
                    ...tickAttrs(entry.nse_symbol ? `eq:${entry.nse_symbol}` : null) }, Charts.fmt(stats.last_close, 2)),
              liveChangeCell(stats.change_pct, entry.nse_symbol ? `eq:${entry.nse_symbol}` : null),
              el("td", {}, closes.length > 1 ? Charts.spark(closes, { width: 110, height: 30 }) : "—"),
              changeCell(stats.return_period_pct),
              cell((entry.tags || []).join(", ")),
              cell(entry.note),
              cell(ist(entry.added_at, true)),
              el("td", { class: "pa-actions" }, [
                entry.nse_symbol ? el("button", {
                  class: "btn-small", type: "button", text: "🔔", title: `Set a price alert on ${entry.nse_symbol}`,
                  "aria-label": `Set a price alert on ${entry.nse_symbol}`,
                  onclick: () => paOpenDialog(entry.nse_symbol),
                }) : null,
                el("button", {
                  class: "btn-small",
                  type: "button",
                  text: "Remove",
                  onclick: () => removeHotStock(entry.security_id),
                }),
              ]),
            ];
          }),
          ""
        )
      ))
    );
  }

  if (commit(body, children, [payload, prices, telegram, "mine"])) {
    const input = document.getElementById("hot-add-input");
    if (input && typed) input.value = typed;
    if (input && hadFocus) input.focus();
  }
}

async function addHotStock(query) {
  const input = document.getElementById("hot-add-input");
  const value = (query || (input && input.value) || "").trim();
  const result = document.getElementById("hot-add-result");
  if (!value) return;

  const response = await fetch("/api/watchlist", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ query: value }),
  });
  const payload = await response.json();

  if (response.status === 409) {
    // Ambiguous input is never resolved for the user: the candidates are
    // offered and one has to be chosen.
    const detail = payload.detail || {};
    result.replaceChildren(
      el("p", { class: "warn-line", text: detail.message || "More than one security matches." }),
      el("div", { class: "candidates" },
        (detail.candidates || []).map((candidate) =>
          el("button", {
            class: "btn-small",
            type: "button",
            text: `${candidate.company_name} (${candidate.nse_symbol || candidate.isin})`,
            onclick: () => addHotStock(candidate.isin || candidate.nse_symbol),
          })
        )
      )
    );
    return;
  }

  if (!response.ok) {
    const detail = payload.detail || {};
    result.replaceChildren(
      el("p", { class: "warn-line", text: detail.message || "Could not add that stock." }),
      detail.reason ? el("p", { class: "hint", text: detail.reason }) : null
    );
    return;
  }

  if (input) input.value = "";
  result.replaceChildren(
    el("p", {
      class: "hint",
      text: payload.created
        ? `Added ${payload.entry.company_name}.`
        : `${payload.entry.company_name} was already on the list.`,
    })
  );
  await renderHotStocksSection();
}

async function removeHotStock(securityId) {
  await fetch(`/api/watchlist/${securityId}`, { method: "DELETE" });
  await renderHotStocksSection();
}

/* The nine groups section 15.3 asks to be kept separate, and which stored
 * action types belong to each. A group with nothing in it is still shown:
 * "no buyback was announced in this window" and "buybacks were never looked
 * for" are different statements, and only the first one is true. */
const CORPORATE_ACTION_GROUPS = [
  ["M&A", ["merger_acquisition", "merger", "acquisition", "demerger",
           "stake_purchase", "stake_sale", "joint_venture"]],
  ["Split", ["stock_split"]],
  ["Bonus", ["bonus_issue"]],
  ["Dividend", ["dividend", "special_dividend"]],
  ["Buyback", ["buyback"]],
  ["Rights", ["rights_issue"]],
  ["Preferential", ["preferential_issue"]],
  ["QIP", ["qip"]],
  ["Fund raising", ["fund_raising"]],
];

/* --- corporate actions (Phase 4) --------------------------------------- */

async function renderCorporateActionsSection() {
  const body = document.getElementById("body-corporate_actions");
  if (!body) return;
  await refreshWatchedSymbols();

  const filtering = isFiltering("corporate_actions");
  const actionParams = new URLSearchParams({ upcoming_only: "false", limit: "200" });
  const q = filterState("corporate_actions").q.trim();
  if (q) actionParams.set("q", q);
  const types = chosenChips("corporate_actions").flatMap((chip) => chip.types);
  if (types.length) actionParams.set("action_type", types.join(","));
  const [actions, events] = await Promise.all([
    getJson(`/api/corporate-actions?${actionParams}`),
    getJson(`/api/events?${eventParams("corporate_actions", { category: "corporate_action", limit: "80" })}`),
  ]);

  // Grouped into the nine the spec separates, by stored action type.
  const byType = {};
  for (const action of actions.corporate_actions || []) {
    (byType[action.action_type] = byType[action.action_type] || []).push(action);
  }

  // Anything the exchange published that none of the nine claim is still
  // shown, under its own type, rather than dropped.
  const claimed = new Set(CORPORATE_ACTION_GROUPS.flatMap(([, types]) => types));
  const groups = CORPORATE_ACTION_GROUPS.map(([label, types]) => [
    label,
    types.flatMap((type) => byType[type] || []),
  ]);
  for (const type of Object.keys(byType).sort()) {
    if (!claimed.has(type)) groups.push([type.replace(/_/g, " "), byType[type]]);
  }

  const byGroup = Object.fromEntries(groups.map(([label, rows]) => [label, rows.length]));
  const children = [
    statGridOf([
      ["Schedules stored", actions.stats.total ?? 0],
      ["Dividends", byGroup.Dividend ?? 0, { tone: "up" }],
      ["Bonus", byGroup.Bonus ?? 0, { tone: "up" }],
      ["Splits", byGroup.Split ?? 0],
      ["Buybacks", byGroup.Buyback ?? 0],
      ["Rights", byGroup.Rights ?? 0, { tone: "warn" }],
      ["M&A", byGroup["M&A"] ?? 0, { tone: "warn" }],
    ]),
    el("p", {
      class: "hint",
      text:
        `${actions.stats.total} published schedules. These are dated schedules ` +
        "rather than news, taken from the exchange's own corporate-action feed." +
        (filtering ? " Showing only what matches your search and filters." : ""),
    }),
    n500Legend(actions.corporate_actions || [], events.events || []),
  ];

  for (const [label, rows] of groups) {
    if (!rows.length) {
      // While filtering, an empty group is the filter's doing, not the
      // exchange's, so it is left out rather than reported as "none published".
      if (filtering) continue;
      children.push(
        el("h3", { text: `${label} (0)` }),
        el("p", { class: "hint", text: "None published in the collected set." })
      );
      continue;
    }
    children.push(
      el("h3", { text: `${label} (${rows.length})` }),
      el("div", { class: "table-wrap server-all" }, el("table", {},
        table(
          ["Ex-date", "Record date", "Company", "Symbol", "Per share", "Ratio", "Purpose", "Announced (IST)", ""],
          rows.map((action) => [
            cell(action.ex_date),
            cell(action.record_date),
            cell(action.company_name),
            action.symbol ? symbolCell(action.symbol, action.isin, action.security_id, action.nifty500) : cell(""),
            cell(action.amount_per_share == null ? "" : action.amount_per_share, "num"),
            cell(action.ratio),
            cell(action.purpose),
            // Often genuinely unknown: NSE's API returns no broadcast date.
            cell(action.announced_at_display),
            hotStockCell(action.symbol, action.isin),
          ]),
          ""
        )
      ))
    );
  }

  if (!groups.some(([, rows]) => rows.length)) {
    children.push(
      el("p", {
        class: "placeholder",
        text: filtering ? "No corporate action matches your search and filters." : "No corporate actions collected yet.",
      })
    );
  }

  children.push(
    el("h3", { text: "Corporate-action news and filings" }),
    el("p", {
      class: "hint",
      text: "Events classified as corporate actions, with the security each is about.",
    }),
    el("div", { class: "table-wrap server-all" }, el("table", {},
      table(
        ["Time (IST)", "Status", "Type", "Symbol", "Company", "Headline", "Value", ""],
        (events.events || []).map((event) => [
          cell(event.at_display),
          statusTag(event.status),
          cell(event.event_type ? event.event_type.replace(/_/g, " ") : ""),
          event.nse_symbol ? symbolCell(event.nse_symbol, event.isin, event.security_id, event.nifty500) : cell(""),
          cell(event.company_name || "not identified", event.company_name ? "" : "hint"),
          headlineCell(event.headline, event.ai, event.id),
          cell(event.financial_value_text),
          hotStockCell(event.nse_symbol, event.isin),
        ]),
        filtering ? "No corporate-action news matches." : "No corporate-action events yet."
      )
    ))
  );

  commit(body, children, [actions, events]);
}

/* The seven kinds section 15.4 names, and the stored event types behind each.
 * Shown as counts above the sector grouping so a reader can tell at a glance
 * whether any orders came in, without reading every sector. */
const BUSINESS_EVENT_KINDS = [
  ["Orders", ["big_order", "export_order", "order_loss"]],
  ["Contracts", ["major_contract"]],
  ["Government orders", ["government_order"]],
  ["Projects", ["new_project", "new_plant"]],
  ["Expansion", ["expansion"]],
  ["Capex", ["capex"]],
  ["Partnerships", ["partnership", "mou", "strategic_investment"]],
];

/* --- business events (Phase 4) ----------------------------------------- */

async function renderBusinessEventsSection() {
  const body = document.getElementById("body-business_events");
  if (!body) return;
  await refreshWatchedSymbols();

  const filtering = isFiltering("business_events");
  const payload = await getJson(`/api/events?${eventParams("business_events", { category: "business_event", limit: "150" })}`);
  const events = payload.events || [];

  // Grouped by sector, which is what makes this readable; everything the
  // entity layer could not place goes in its own honest bucket.
  const bySector = {};
  for (const event of events) {
    const key = event.sector || (event.company_name ? "Sector not published by NSE" : "Subject not identified");
    (bySector[key] = bySector[key] || []).push(event);
  }
  const keys = Object.keys(bySector).sort((a, b) => bySector[b].length - bySector[a].length);

  // The seven kinds section 15.4 names, counted. A zero is shown rather
  // than omitted: it says the kind was looked for and nothing was found.
  const counts = {};
  for (const event of events) {
    counts[event.event_type] = (counts[event.event_type] || 0) + 1;
  }

  const children = [
    statGridOf(BUSINESS_EVENT_KINDS.map(([label, types], i) => [
      label,
      types.reduce((total, type) => total + (counts[type] || 0), 0),
      { tone: ["up", "up", "up", "warn", "warn", "muted", "muted"][i] },
    ])),
    el("p", {
      class: "hint",
      text:
        `${events.length} business events${filtering ? " matching your filters" : ""}. Grouped by NSE sector where one is ` +
        "published; NSE states an industry only for index constituents, so the " +
        "rest are grouped as unpublished rather than given a guessed sector.",
    }),
    n500Legend(events),
  ];

  for (const key of keys) {
    children.push(
      el("h3", { text: `${key} (${bySector[key].length})` }),
      el("div", { class: "table-wrap server-all" }, el("table", {},
        table(
          ["Time (IST)", "Status", "Type", "Symbol", "Company", "Headline", "Value", "Srcs", ""],
          bySector[key].map((event) => [
            cell(event.at_display),
            statusTag(event.status),
            cell(event.event_type ? event.event_type.replace(/_/g, " ") : ""),
            event.nse_symbol ? symbolCell(event.nse_symbol, event.isin, event.security_id, event.nifty500) : cell(""),
            cell(event.company_name),
            headlineCell(event.headline, event.ai, event.id),
            cell(event.financial_value_text),
            cell(event.source_count, "num"),
            hotStockCell(event.nse_symbol, event.isin),
          ]),
          ""
        )
      ))
    );
  }

  if (!keys.length) {
    children.push(
      el("p", {
        class: "placeholder",
        text: filtering ? "No business event matches your search and filters." : "No business events collected yet.",
      })
    );
  }

  commit(body, children, [payload]);
}

/* --- pre-market report (Phase 5) --------------------------------------- */

async function renderPremarketSection() {
  const body = document.getElementById("body-premarket");
  if (!body) return;
  await refreshWatchedSymbols();

  /* A preview of a newer, still-open window is generated on demand and not
   * stored, so a partial weekend report never replaces the final one. */
  const report = await getJson(
    state.premarketPreview ? "/api/premarket?refresh=true&store=false" : "/api/premarket"
  );
  const window_ = report.window || {};

  const children = [
    el("div", { class: "row-actions" }, [
      el("button", {
        class: "btn",
        type: "button",
        text: "Regenerate now",
        onclick: () => regeneratePremarket(),
      }),
      el("a", { class: "btn", href: "/api/premarket/markdown", target: "_blank", rel: "noopener", text: "Markdown" }),
      el("a", { class: "btn", href: "/api/daybook", target: "_blank", rel: "noopener", text: "India Daybook" }),
      el("span", {
        class: "hint",
        text: report.stored
          ? `Stored report, generated ${ist(report.generated_at, true)}`
          : "Generated just now, not stored",
      }),
    ]),
  ];

  if (report.newer_window) {
    const next = report.newer_window;
    children.push(
      el("div", { class: "warn-line" }, [
        `${next.note} Window: ${next.start_display} → ${next.end_display}. `,
        el("button", {
          class: "btn-small",
          type: "button",
          text: "Preview this window now",
          onclick: () => {
            state.premarketPreview = true;
            renderPremarketSection();
          },
        }),
      ])
    );
  }
  if (state.premarketPreview) {
    children.push(
      el("div", { class: "warn-line" }, [
        "Preview of a window that may still be open - generated now, not stored. ",
        el("button", {
          class: "btn-small",
          type: "button",
          text: "Back to the stored report",
          onclick: () => {
            state.premarketPreview = false;
            renderPremarketSection();
          },
        }),
      ])
    );
  }

  // The exact window the spec defines: previous trading day 15:00 -> 08:30.
  children.push(
    statGridOf([
      ["Window start", window_.start_display || "—", { small: true, tone: "muted" }],
      ["Window end", window_.end_display || "—", { small: true, tone: "muted" }],
      ["Events shown", report.event_count ?? 0],
      ["Stocks", report.stock_count ?? 0],
      ["Sectors", report.sector_count ?? 0],
      // Window-wide, so these deliberately exceed "events shown": the
      // compliance filings counted below are in the window but not news.
      ["Confirmed in window", (report.status_counts || {}).CONFIRMED ?? 0, { tone: "up" }],
      ["Reported in window", (report.status_counts || {}).REPORTED ?? 0],
      ["Set aside (compliance)", report.procedural_filings ?? 0, { tone: "muted" }],
      ["Coverage", report.complete ? "complete" : "INCOMPLETE",
        { tone: report.complete ? "up" : "down", cls: report.complete ? "up" : "down" }],
    ])
  );

  // Anything that qualifies the report goes above the news.
  // The report's own notes lead with the coverage sentence, so this is just
  // the heading - repeating the explanation read as two separate warnings.
  if (!report.complete) {
    // Which sources left a gap, and why - so "incomplete" is never a mystery.
    const coverageRows = (report.coverage || {}).sources || [];
    const gaps = coverageRows.filter((row) => !row.complete);
    children.push(el("div", { class: "warn-line" }, [
      el("strong", {
        text: gaps.length
          ? `WINDOW INCOMPLETE - ${gaps.length} of ${coverageRows.length} sources did not cover the whole window:`
          : "WINDOW INCOMPLETE",
      }),
      gaps.length
        ? el("ul", { class: "gap-list" }, gaps.slice(0, 12).map((row) => el("li", {}, [
            el("b", { text: row.source }),
            `: ${row.gap_reason || "partly covered"}${row.item_count ? ` (${row.item_count} items collected)` : ""}`,
          ])))
        : null,
      gaps.length > 12 ? el("div", { text: `...and ${gaps.length - 12} more in Source coverage below.` }) : null,
      el("div", {
        class: "gap-note",
        text: "Shown on purpose: a source that missed part of the night could have missed news. " +
          "It clears once every source covers a whole window with the system running.",
      }),
    ]));
  }
  for (const note of report.notes || []) {
    children.push(el("p", { class: "hint", text: note }));
  }
  if ((window_.non_trading_days || []).length) {
    children.push(
      el("p", {
        class: "hint",
        text: "Non-trading days in window: " +
          window_.non_trading_days.map((d) => d.reason).join("; "),
      })
    );
  }

  // --- pinned hot stocks ------------------------------------------------
  children.push(el("h3", { text: "📌 Hot Stocks" }));
  if ((report.hot_stocks || []).length) {
    // Never capped: the spec requires every item for a watched stock.
    children.push(
      premarketStockTable(report.hot_stocks, { maxStocks: 500, maxItems: 500 })
    );
  }
  if ((report.hot_stocks_quiet || []).length) {
    // For a watched stock, "nothing happened" is useful information.
    children.push(
      el("p", { class: "hint", text: `No new items in window: ${report.hot_stocks_quiet.join(", ")}` })
    );
  }
  if (!(report.hot_stocks || []).length && !(report.hot_stocks_quiet || []).length) {
    children.push(el("p", { class: "hint", text: "Nothing on the Hot Stocks watchlist yet." }));
  }

  // --- Nifty 500 stocks ----------------------------------------------------
  // Every Nifty 500 stock with news in the window, from the sector listing
  // below (where they are highlighted too), most important first.
  const n500 = report.nifty500_stocks || [];
  children.push(el("h3", { text: "Nifty 500 stocks" }));
  if (n500.length) {
    children.push(
      el("p", {
        class: "hint",
        text: `${n500.length} Nifty 500 stock${n500.length === 1 ? "" : "s"} had news in this window, most important first.`,
      }),
      premarketStockTable(n500, { maxStocks: 30, maxItems: 3, markNifty500: false })
    );
  } else {
    children.push(el("p", {
      class: "hint",
      text: report.nifty500_members === 0
        ? "The Nifty 500 list is not loaded yet - it comes with the security master (refresh_security_master)."
        : "No Nifty 500 stock had news in this window.",
    }));
  }

  // --- sector -> stock -> news ------------------------------------------
  children.push(el("h3", { text: "Sector → Stock → News → Timestamp" }));
  if (!(report.sectors || []).length) {
    children.push(el("p", { class: "placeholder", text: "No stock-specific events in this window." }));
  }
  let openSectors = 3;
  for (const sector of report.sectors || []) {
    children.push(
      // Only the few most consequential sectors open by default; 18 of 23
      // open at once is not a summary.
      el("details", { class: "sector-block", ...(openSectors-- > 0 ? { open: "open" } : {}) }, [
        el("summary", {
          text: `${sector.display_name} — ${sector.stock_count} stock(s), ${sector.item_count} item(s)`,
        }),
        premarketStockTable(sector.stocks),
      ])
    );
  }

  // --- key risks --------------------------------------------------------
  children.push(el("h3", { text: "Key Risks" }));
  if ((report.key_risks || []).length) {
    children.push(
      el("p", { class: "hint", text: "Negative events that occurred in this window - not forecasts." }),
      premarketItemTable(report.key_risks)
    );
  } else {
    children.push(el("p", { class: "hint", text: "No negative events recorded in this window." }));
  }

  // --- unofficial, kept separate ----------------------------------------
  children.push(el("h3", { text: "Unofficial / Rumours" }));
  if ((report.unofficial || []).length) {
    children.push(
      el("p", { class: "warn-line", text: "Nothing in this section is confirmed." }),
      premarketItemTable(report.unofficial)
    );
  } else {
    children.push(el("p", { class: "hint", text: "No unconfirmed or rumoured items in this window." }));
  }

  // --- global factors ---------------------------------------------------
  // Its own item in section 15.1's list, and its own heading even when
  // empty: a missing section would read as "not part of this report".
  children.push(el("h3", { text: "Global Factors" }));
  if ((report.global_factors || []).length) {
    children.push(
      el("p", {
        class: "hint",
        text: "Overnight moves outside India - global indices, currency, commodities, geopolitics, rate decisions.",
      }),
      premarketItemTable(report.global_factors.slice(0, 15))
    );
    if (report.global_factors.length > 15) {
      children.push(
        el("p", {
          class: "hint",
          text: `${report.global_factors.length - 15} more global item(s) in the Markdown report.`,
        })
      );
    }
  } else {
    children.push(
      el("p", { class: "hint", text: "No global-factor items were collected in this window." })
    );
  }

  // --- market context ---------------------------------------------------
  children.push(el("h3", { text: "Market Context" }));
  if ((report.market_context || []).length) {
    children.push(premarketItemTable(report.market_context.slice(0, 15)));
  } else {
    children.push(el("p", { class: "hint", text: "No market-wide items in this window." }));
  }

  // --- coverage ---------------------------------------------------------
  const coverage = report.coverage || {};
  children.push(el("h3", { text: "Source coverage" }));
  children.push(
    el("div", { class: "table-wrap" }, el("table", {},
      table(
        ["Source", "Covered", "Items", "Gap"],
        (coverage.sources || []).map((row) => [
          cell(row.source, "mono"),
          row.complete
            ? cell("complete")
            : el("td", {}, el("span", { class: "tag status-RUMOUR", text: "PARTIAL" })),
          cell(row.item_count, "num"),
          cell(row.gap_reason),
        ]),
        "No coverage recorded for this window."
      )
    ))
  );

  commit(body, children, [report, state.premarketPreview]);
}

/* Display caps. The numbers above the tables are the real totals; these only
 * bound how many rows the page builds at once, and every cap states what it
 * left out. A 1,900-row DOM rebuilt on each auto-refresh locked the page. */
const PREMARKET_MAX_STOCKS = 15;
const PREMARKET_MAX_ITEMS = 2;

function premarketStockTable(stocks, options = {}) {
  const maxStocks = options.maxStocks ?? PREMARKET_MAX_STOCKS;
  const maxItems = options.maxItems ?? PREMARKET_MAX_ITEMS;
  // Highlighted wherever the list is not already the Nifty 500 one.
  const mark = options.markNifty500 ?? true;
  const all = stocks || [];
  const shown = all.slice(0, maxStocks);

  const rows = [];
  let hiddenItems = 0;
  for (const stock of shown) {
    const items = stock.items || [];
    for (const item of items.slice(0, maxItems)) {
      rows.push([
        symbolCell(stock.nse_symbol, stock.isin, stock.security_id, mark && stock.nifty500),
        cell((stock.watched ? "📌 " : "") + (stock.company_name || "")),
        headlineCell(item.headline, item.ai, item.event_id),
        cell(item.at_display),
        statusTag(item.status),
        sentimentCell(item.sentiment),
        cell(item.event_type_display),
        cell(item.financial_value_text),
        cell((item.sources || []).join(", "), "mono"),
        cell(Math.round(item.importance), "num"),
        hotStockCell(stock.nse_symbol, stock.isin),
      ]);
    }
    hiddenItems += Math.max(0, items.length - maxItems);
  }

  const children = [
    el("div", { class: "table-wrap" }, el("table", {},
      table(
        ["Symbol", "Company", "News", "Timestamp (IST)", "Status", "Sentiment", "Type", "Value", "Source", "Imp", ""],
        rows,
        ""
      )
    )),
  ];

  const hiddenStocks = all.length - shown.length;
  if (hiddenStocks > 0 || hiddenItems > 0) {
    const parts = [];
    if (hiddenStocks > 0) parts.push(`${hiddenStocks} more stock(s)`);
    if (hiddenItems > 0) parts.push(`${hiddenItems} more item(s)`);
    children.push(
      el("p", {
        class: "hint",
        text: `Not shown here: ${parts.join(" and ")}. Open the Markdown report for the full list.`,
      })
    );
  }
  return el("div", {}, children);
}

function premarketItemTable(items) {
  return el("div", { class: "table-wrap" }, el("table", {},
    table(
      ["Timestamp (IST)", "Status", "Sentiment", "Type", "Headline", "Value", "Source"],
      (items || []).map((item) => [
        cell(item.at_display),
        statusTag(item.status),
        sentimentCell(item.sentiment),
        cell(item.event_type_display),
        headlineCell(item.headline, item.ai, item.event_id),
        cell(item.financial_value_text),
        cell((item.sources || []).join(", "), "mono"),
      ]),
      ""
    )
  ));
}

async function regeneratePremarket() {
  const body = document.getElementById("body-premarket");
  if (body) {
    body.dataset.drawn = "";
    body.replaceChildren(el("p", { class: "hint", text: "Generating..." }));
  }
  await getJson("/api/premarket?refresh=true");
  await renderPremarketSection();
}

/* --- live market (Phase 6) --------------------------------------------- */

function dataSourceBanner(data) {
  /* The data situation goes above the numbers, every time. A closing price
   * shown without this banner would read as a live one. */
  if (!data) return null;
  const children = [
    el("p", {
      class: data.has_live_prices ? "hint" : "warn-line",
      text: data.summary,
    }),
  ];
  if (data.action_required) {
    children.push(el("p", { class: "hint", text: data.action_required }));
  }
  if (!data.has_live_prices && data.why_no_free_live_feed) {
    children.push(el("p", { class: "hint", text: data.why_no_free_live_feed }));
  }
  return el("div", {}, children);
}

async function renderLiveSection() {
  const body = document.getElementById("body-live");
  if (!body) return;
  await refreshWatchedSymbols();

  const payload = await getJson("/api/live?limit=60");
  const children = [];

  const banner = dataSourceBanner(payload.data);
  if (banner) children.push(banner);

  children.push(
    statGridOf([
        ["Market", payload.market_open ? "OPEN" : "closed"],
        ["Quotes", payload.count],
        ["Provider", (payload.data || {}).active_provider || "—"],
        ["Feed", (payload.data || {}).delayed ? "DELAYED" : "live"],
        ["Not covered", (payload.not_covered || []).length],
      ])
  );

  children.push(
    el("div", { class: "table-wrap" }, el("table", {},
      table(
        // Section 15.2's full list: price, change %, volume, volume anomaly,
        // volatility, alerts and related news.
        ["", "Symbol", "Company", "Last", "vs prev close", "vs open", "Volume",
         "Vol vs 20d", "Daily σ", "Alerts", "Related news", "As of (IST)", "Feed", ""],
        (payload.quotes || []).map((q) => [
          cell(q.watched ? "📌" : ""),
          symbolCell(q.symbol, q.isin, q.security_id),
          cell(q.company_name),
          el("td", { class: "num", ...tickAttrs(q.symbol ? `eq:${q.symbol}` : null) },
            q.last_price == null ? "" : q.last_price.toFixed(2)),
          liveChangeCell(q.change_from_prev_close_pct, q.symbol ? `eq:${q.symbol}` : null),
          changeCell(q.change_from_open_pct),
          el("td", { class: "num", ...tickAttrs(q.symbol ? `eq:${q.symbol}` : null, "volume") },
            q.volume == null ? "" : q.volume.toLocaleString("en-IN")),
          // Blank where no 20-day baseline exists. An anomaly measured
          // against nothing is not an anomaly.
          cell(q.volume_ratio == null ? "" : `${q.volume_ratio.toFixed(1)}x`, "num"),
          // Titled with what it actually is, so nobody reads a daily figure
          // as an intraday one.
          el("td", { class: "num", title: q.volatility_basis || "" },
             q.volatility_pct == null ? "—" : `${q.volatility_pct.toFixed(2)}%`),
          cell(q.alert_count ? q.alert_count : "", "num"),
          q.related_news
            ? el("td", { title: q.related_news.headline || "" }, [
                el("span", {
                  class: `tag status-${q.related_news.status}`,
                  text: q.related_news.status,
                }),
                " ",
                el("span", { text: (q.related_news.headline || "").slice(0, 60) }),
              ])
            : cell("", "hint"),
          cell(ist(q.as_of, true)),
          // Never blank: a delayed quote must say so on its own row.
          q.delayed
            ? el("td", {}, el("span", { class: "tag status-RUMOUR", text: "DELAYED" }))
            : cell("live"),
          hotStockCell(q.symbol, q.isin),
        ]),
        "No quotes. With no broker token configured there are no live prices."
      )
    ))
  );

  const derived = payload.derived_from || {};
  if (derived.note) {
    children.push(
      el("p", {
        class: "hint",
        text:
          `${derived.note} Baseline: ${derived.baseline_days} trading days, ` +
          `minimum ${derived.min_days}. Latest stored session: ${derived.latest_trading_date || "none"}.`,
      })
    );
  }

  if ((payload.not_covered || []).length) {
    children.push(
      el("p", {
        class: "hint",
        text:
          `Not covered by the provider (${payload.not_covered.length}): ` +
          payload.not_covered.slice(0, 30).join(", "),
      })
    );
  }
  if ((payload.trimmed_for_provider_cap || []).length) {
    children.push(
      el("p", {
        class: "hint",
        text:
          `Trimmed to fit the provider's symbol cap (${payload.trimmed_for_provider_cap.length}). ` +
          "Watchlist stocks are never trimmed.",
      })
    );
  }
  for (const error of payload.errors || []) {
    children.push(el("p", { class: "warn-line", text: error }));
  }
  // A source that gave nothing before another answered: said, but not a warning.
  for (const note of payload.notes || []) {
    children.push(el("p", { class: "hint", text: note }));
  }

  commit(body, children, [payload]);
}

function pctText(value) {
  if (value == null) return "";
  const sign = value > 0 ? "+" : "";
  return `${sign}${value.toFixed(2)}%`;
}

/* --- stock movers (Phase 6) -------------------------------------------- */

async function renderMoversSection() {
  const body = document.getElementById("body-movers");
  if (!body) return;
  await refreshWatchedSymbols();

  const payload = await getJson("/api/movers?limit=120");
  const children = [];

  const banner = dataSourceBanner(payload.data);
  if (banner) children.push(banner);

  if (payload.note) {
    children.push(el("p", { class: "warn-line", text: payload.note }));
  }

  const config = payload.config || {};
  children.push(
    el("p", {
      class: "hint",
      text:
        `Reference: ${config.reference} · direction: ${config.direction} · ` +
        `windows: ${(config.windows || []).map((w) => `+${w.price_change_pct}% in ${w.minutes}m`).join(", ")} · ` +
        `cooldown: ${config.cooldown_minutes}m`,
    })
  );

  const stats = payload.stats || {};
  children.push(
    statGridOf([
        ["Alerts", stats.total ?? 0],
        ["Up", stats.up ?? 0],
        ["Down", stats.down ?? 0],
        ["On watchlist", stats.on_watchlist ?? 0],
        ["Notified", stats.notified ?? 0],
        ["Stocks", stats.securities ?? 0],
      ])
  );

  children.push(
    el("div", { class: "table-wrap" }, el("table", {},
      table(
        // All three change measures, because a gap-up that drifted to +7% is a
        // different event from a climb off an intraday low.
        ["", "Symbol", "Company", "Trigger", "Move", "vs prev close", "vs open",
         "Vol ratio", "Band", "Window", "Trigger time (IST)", "Notified",
         // Section 15.7 asks for investigation status alongside the movement.
         "Investigation", "", ""],
        (payload.alerts || []).map((a) => [
          cell(a.on_watchlist ? "📌" : ""),
          symbolCell(a.symbol, a.isin, a.security_id),
          cell(a.company_name),
          el("td", {}, el("span", { class: "tag", text: a.trigger_type })),
          changeCell(a.change_pct),
          changeCell(a.change_from_prev_close_pct),
          changeCell(a.change_from_open_pct),
          cell(a.volume_ratio == null ? "" : `${a.volume_ratio.toFixed(1)}x`, "num"),
          cell(a.price_band_pct == null ? "" : `${a.price_band_pct}%`, "num"),
          cell(a.window_minutes == null ? "" : `${a.window_minutes}m`, "num"),
          cell(ist(a.trigger_time, true)),
          cell(a.notified_at ? "yes" : "no"),
          // "not investigated" is stated, so an un-investigated move never
          // reads as one where nothing was found.
          a.investigation
            ? el("td", {},
                el("button", {
                  class: "btn-small",
                  type: "button",
                  title: a.investigation.conclusion || "",
                  text: a.investigation.conclusion_code || a.investigation.status,
                  onclick: () => showInvestigation(a.investigation.id),
                }))
            : cell("not investigated", "hint"),
          el("td", {}, el("button", {
            class: "btn-small",
            type: "button",
            text: "Why?",
            onclick: () => investigateAlert(a.id),
          })),
          hotStockCell(a.symbol, a.isin),
        ]),
        "No movement alerts yet."
      )
    ))
  );

  children.push(
    el("div", { class: "row-actions" }, [
      el("button", {
        class: "btn",
        type: "button",
        text: "Run a scan now",
        onclick: () => runScan(false),
      }),
      el("button", {
        class: "btn-small",
        type: "button",
        text: "Force (outside market hours)",
        onclick: () => runScan(true),
      }),
    ]),
    el("div", { id: "scan-result" })
  );

  commit(body, children, [payload]);
}

async function investigateAlert(alertId) {
  const target = document.getElementById("scan-result");
  if (target) target.replaceChildren(el("p", { class: "hint", text: "Investigating..." }));

  const response = await fetch("/api/investigations", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ movement_alert_id: alertId }),
  });
  const payload = await response.json();
  if (!target) return;

  if (!response.ok) {
    target.replaceChildren(
      el("p", { class: "warn-line", text: payload.detail || "Could not investigate." })
    );
    return;
  }

  const text = await (
    await fetch(`/api/investigations/${payload.investigation_id}?format=text`)
  ).text();
  target.replaceChildren(el("pre", { class: "report-text", text }));
}

async function runScan(force) {
  const target = document.getElementById("scan-result");
  if (target) target.replaceChildren(el("p", { class: "hint", text: "Scanning..." }));
  const response = await fetch(`/api/market/scan?force=${force ? "true" : "false"}`, {
    method: "POST",
  });
  const payload = await response.json();
  if (target) {
    target.replaceChildren(
      el("p", { class: "hint", text: payload.summary }),
      ...(payload.notes || []).map((note) => el("p", { class: "hint", text: note }))
    );
  }
  await renderMoversSection();
}

/* --- investigations (Phase 7) ------------------------------------------ */

/* "Investigate now": a stock's move today, live, checked against the news from when it began. */
function investigateNowForm() {
  const input = el("input", { class: "text-input", type: "search", placeholder: "NSE symbol, e.g. PVRINOX",
    "aria-label": "Stock to investigate", value: state.investigateSymbol || "" });
  // The last outcome is kept in the state: the tab redraws after an investigation.
  const status = el("span", { class: state.investigateStatusClass || "hint", text: state.investigateStatus || "" });
  const go = async () => {
    const symbol = input.value.trim().toUpperCase();
    if (!symbol) { input.focus(); return; }
    state.investigateSymbol = symbol;
    status.className = "hint";
    status.textContent = `Investigating ${symbol} from live prices...`;
    try {
      const response = await fetch("/api/investigations/now", { method: "POST",
        headers: { "Content-Type": "application/json" }, body: JSON.stringify({ symbol }) });
      const payload = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(payload.detail || `HTTP ${response.status}`);
      const lv = payload.live || {};
      state.investigateStatusClass = "hint";
      state.investigateStatus = `${symbol} ${lv.change_pct == null ? "" : pctText(lv.change_pct)} at ${lv.as_of} (live from ${lv.source}) - ` +
        `the move dated from ${lv.move_began}. The report is below.`;
      status.textContent = state.investigateStatus;
      const body = document.getElementById("body-investigation");
      if (body) body.dataset.drawn = "";
      openInvestigationId = payload.investigation_id ?? null;
      await renderInvestigationSection();
    } catch (error) {
      status.className = "warn-line";
      status.textContent = `Could not investigate ${symbol}: ${error.message}`;
    }
  };
  input.addEventListener("keydown", (event) => { if (event.key === "Enter") go(); });
  return el("div", { class: "row-actions" }, [
    el("b", { text: "Investigate a stock now" }), input,
    el("button", { class: "btn primary", type: "button", text: "Investigate now", onclick: go,
      title: "Its move today from the previous close, live; dated from the minute it began (today's low, or high for a fall); then news, filings and peers checked against that time" }),
    status,
  ]);
}

async function renderInvestigationSection() {
  const body = document.getElementById("body-investigation");
  if (!body) return;

  const q = filterState("investigation").q.trim();
  const payload = await getJson(`/api/investigations?limit=${q ? 200 : 60}${q ? `&q=${encodeURIComponent(q)}` : ""}`);
  const children = [
    investigateNowForm(),
    // The disclaimer sits above the findings, not beneath them: every line
    // below describes evidence, and none of it establishes cause.
    el("p", { class: "hint", text: payload.note }),
  ];

  const stats = payload.stats || {};
  children.push(
    statGridOf([
        ["Investigations", stats.total ?? 0],
        ["Stocks", stats.securities ?? 0],
        ["Complete", stats.complete ?? 0],
        ["Failed", stats.failed ?? 0],
      ])
  );

  if (Object.keys(stats.by_conclusion || {}).length) {
    children.push(
      el("h3", { text: "Conclusions reached" }),
      el("div", { class: "table-wrap" }, el("table", {},
        table(
          ["Conclusion", "Count"],
          Object.entries(stats.by_conclusion).map(([code, count]) => [
            cell((payload.conclusion_codes || {})[code] || code),
            cell(count, "num"),
          ]),
          ""
        )
      ))
    );
  }

  children.push(el("h3", { text: "Recent investigations" }));
  if (!(payload.investigations || []).length) {
    children.push(
      el("p", {
        class: "placeholder",
        text:
          "No investigations yet. One runs automatically whenever a movement " +
          "alert fires, and you can start one from the Stock Movers tab.",
      })
    );
  } else {
    if (payload.live_as_of) {
      children.push(el("p", { class: "hint", text: `"Move (then)" is the move when the alert fired; "Now" is the stock's change from yesterday's close, live at ${payload.live_as_of}. A stock still moving gets a new alert at each step (5%, 7%, 10% ...) - or press Investigate now.` }));
    }
    children.push(
      el("div", { class: `table-wrap${q ? " server-filtered" : ""}` }, el("table", {},
        table(
          ["Symbol", "Company", "Move (then)", "Now", "Volume", "Window start (IST)", "Timing", "Conclusion", ""],
          payload.investigations.map((inv) => [
            symbolCell(inv.symbol, inv.isin, inv.security_id),
            cell(inv.company_name),
            changeCell(inv.change_pct),
            inv.now ? changeCell(inv.now.change_pct) : cell("—", "hint"),
            // Never blank: no baseline is not "normal volume".
            cell(inv.volume_ratio == null ? "no baseline" : `${inv.volume_ratio.toFixed(1)}x`, inv.volume_ratio == null ? "hint" : "num"),
            cell(ist(inv.movement_start_at, true)),
            cell(inv.timing_relation ? inv.timing_relation.replace(/_/g, " ") : ""),
            cell(inv.conclusion),
            el("td", {}, el("button", {
              class: "btn-small",
              type: "button",
              text: "Open",
              onclick: () => showInvestigation(inv.id),
            })),
          ]),
          q ? `No investigation of a stock matching "${q}" - press Investigate now to run one.` : ""
        )
      ))
    );
  }

  children.push(el("div", { id: "investigation-detail" }));
  const redrawn = commit(body, children, [payload]);

  // A rebuild of the panel would wipe an open report out from under the
  // reader. Re-render it then; an unchanged refresh leaves it alone.
  if (redrawn && openInvestigationId !== null) {
    await showInvestigation(openInvestigationId);
  }
}

/* Which investigation the reader currently has open, so a refresh keeps it. */
let openInvestigationId = null;

async function showInvestigation(investigationId) {
  openInvestigationId = investigationId;
  const target = document.getElementById("investigation-detail");
  if (!target) return;
  target.replaceChildren(el("p", { class: "hint", text: "Loading..." }));

  const response = await fetch(`/api/investigations/${investigationId}?format=text`);
  const text = await response.text();
  target.replaceChildren(
    el("h3", { text: "Investigation detail" }),
    // Rendered as preformatted text: this is the spec's own report layout,
    // and reflowing it would lose the alignment that makes it readable.
    el("pre", { class: "report-text", text }),
  );
}

/* --- Hot Stocks, addable from every tab (section 15.10) ----------------- */

/* Which symbols are already watched, so a row can show the right control
 * without every table querying for itself. Refreshed by the renderers. */
let watchedSymbols = new Set();

async function refreshWatchedSymbols() {
  try {
    const payload = await getJson("/api/watchlist");
    watchedSymbols = new Set(
      (payload.entries || []).map((entry) => (entry.nse_symbol || "").toUpperCase()).filter(Boolean)
    );
  } catch {
    /* A failed refresh must not break the table that asked for it. The row
     * then offers to add, and adding an already-watched stock is harmless -
     * the endpoint reports it as already present. */
    watchedSymbols = new Set();
  }
}

/* One table cell offering to watch the stock this row is about.
 * A row with no identified security gets a dash, not a button that would
 * silently resolve to whatever the headline happened to mention. */
function hotStockCell(symbol, isin) {
  const key = symbol || isin;
  if (!key) return cell("");
  if (symbol && watchedSymbols.has(String(symbol).toUpperCase())) {
    return el("td", {}, el("span", { class: "tag", title: "On the Hot Stocks watchlist", text: "📌" }));
  }
  return el("td", {}, el("button", {
    class: "btn-small",
    type: "button",
    title: `Add ${key} to Hot Stocks`,
    text: "+ Hot",
    onclick: (event) => addToHotStocksFromRow(key, event.currentTarget),
  }));
}

async function addToHotStocksFromRow(query, button) {
  const restore = () => {
    if (button) {
      button.disabled = false;
      button.textContent = "+ Hot";
    }
  };
  if (button) {
    button.disabled = true;
    button.textContent = "...";
  }

  let response;
  let payload;
  try {
    response = await fetch("/api/watchlist", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ query }),
    });
    payload = await response.json();
  } catch (error) {
    rowNotice(button, [el("p", { class: "warn-line", text: `Could not add: ${error.message}` })]);
    restore();
    return;
  }

  if (response.status === 409) {
    /* Ambiguous. The candidates are offered and nothing is chosen for the
     * user - the same rule the Hot Stocks tab follows. */
    const detail = payload.detail || {};
    rowNotice(button, [
      el("p", { class: "warn-line", text: detail.message || "More than one security matches." }),
      el("div", { class: "candidates" },
        (detail.candidates || []).map((candidate) =>
          el("button", {
            class: "btn-small",
            type: "button",
            text: `${candidate.company_name} (${candidate.nse_symbol || candidate.isin})`,
            onclick: () => addToHotStocksFromRow(candidate.isin || candidate.nse_symbol, null),
          })
        )
      ),
    ]);
    restore();
    return;
  }

  if (!response.ok) {
    const detail = payload.detail || {};
    rowNotice(button, [
      el("p", { class: "warn-line", text: detail.message || "Could not add that stock." }),
      detail.reason ? el("p", { class: "hint", text: detail.reason }) : null,
    ]);
    restore();
    return;
  }

  if (payload.entry && payload.entry.nse_symbol) {
    watchedSymbols.add(String(payload.entry.nse_symbol).toUpperCase());
  }
  const name = (payload.entry || {}).company_name || query;
  rowNotice(button, [
    el("p", {
      class: "hint",
      text: payload.created ? `Added ${name} to Hot Stocks.` : `${name} was already on the list.`,
    }),
  ]);
  if (button) {
    button.replaceWith(
      el("span", { class: "tag", title: "On the Hot Stocks watchlist", text: "📌" })
    );
  }
}

/* Where a row-level message goes: the top of the panel the row is in, so it
 * is visible without scrolling back to whichever table was clicked. */
function rowNotice(button, nodes) {
  const panel = button
    ? button.closest("[data-panel]") || button.closest(".drawer")
    : document.querySelector("[data-panel]:not([hidden])");
  const body = panel && (panel.querySelector(".section-body") || panel.querySelector(".drawer-inner"));
  if (!body) return;
  let holder = body.querySelector(".row-notice");
  if (!holder) {
    holder = el("div", { class: "row-notice" });
    body.prepend(holder);
  }
  holder.replaceChildren(...nodes.filter(Boolean));
}

/* --- history (Phase 9) ------------------------------------------------- */

/* Signed percentage in the up/down colour, or a dash. Never a zero for a
 * missing value. */
function pctCell(value, cls) {
  if (value == null) return cell("", cls || "num");
  const n = Number(value);
  return cell(`${n > 0 ? "+" : ""}${n.toFixed(2)}%`, `${cls || "num"} ${n > 0 ? "up" : n < 0 ? "down" : ""}`);
}

function shareText(value) {
  return value == null ? "" : `${Math.round(value * 100)}%`;
}

/* A summary from backend/history/stats.describe(): the median, or - below the
 * minimum sample - the count and why nothing more is shown. */
function statCell(stat, key) {
  if (!stat) return cell("");
  if (!stat.sufficient) {
    return el("td", { class: "hint", title: stat.warning || "" }, `n=${stat.n}`);
  }
  const value = stat[key || "median"];
  return el("td", { class: "num", title: stat.warning || "" }, [
    `${value > 0 ? "+" : ""}${Number(value).toFixed(2)}%`,
    stat.warning ? el("span", { class: "small-sample", text: " *" }) : null,
  ]);
}

function historyOptionList(select, values, labels) {
  select.replaceChildren(
    ...values.map((value, i) => el("option", { value, text: labels ? labels[i] : value }))
  );
}

const historyState = { horizon: 0, detailId: null };

async function renderHistorySection() {
  const body = document.getElementById("body-history");
  if (!body) return;
  if (body.dataset.built === "1") {
    // Forms and results stay as the user left them; only coverage refreshes.
    await renderHistorySummary();
    return;
  }
  body.dataset.built = "1";

  const horizonSelect = el("select", {
    id: "history-horizon",
    onchange: (e) => {
      historyState.horizon = Number(e.target.value);
      renderHistoryTypes();
      renderHistoryCalibration();
      if (historyState.detailId) showHistoryEvent(historyState.detailId);
    },
  });
  historyOptionList(horizonSelect, ["0", "1", "3", "5", "10"],
    ["reaction session", "+1 session", "+3 sessions", "+5 sessions", "+10 sessions"]);

  const search = el("div", { class: "history-form" }, [
    el("input", { id: "hs-q", class: "text-input", type: "text", placeholder: "Words in the headline" }),
    el("input", { id: "hs-symbol", class: "text-input narrow", type: "text", placeholder: "Symbol / ISIN" }),
    el("select", { id: "hs-type" }, el("option", { value: "", text: "Any event type" })),
    el("select", { id: "hs-status" }, el("option", { value: "", text: "Any status" })),
    el("label", {}, ["From ", el("input", { id: "hs-from", type: "date" })]),
    el("label", {}, ["To ", el("input", { id: "hs-to", type: "date" })]),
    el("label", {}, [el("input", { id: "hs-measured", type: "checkbox" }), " measured reactions only"]),
    el("button", { class: "btn", type: "button", text: "Search", onclick: () => runHistorySearch() }),
  ]);

  const backtest = el("div", { class: "history-form" }, [
    el("label", { class: "stack" }, ["Event types", el("select", { id: "bt-types", multiple: "multiple", size: "6" })]),
    el("div", { class: "stack", id: "bt-statuses" }, el("span", { class: "label", text: "Status" })),
    el("div", { class: "stack", id: "bt-sentiments" }, el("span", { class: "label", text: "Sentiment" })),
    el("div", { class: "stack", id: "bt-timings" }, el("span", { class: "label", text: "When published" })),
    el("div", { class: "stack" }, [
      el("label", {}, ["Min importance ", el("input", { id: "bt-min", type: "number", min: "0", max: "100", step: "1", class: "narrow-num" })]),
      el("label", {}, ["From ", el("input", { id: "bt-from", type: "date" })]),
      el("label", {}, ["To ", el("input", { id: "bt-to", type: "date" })]),
      el("label", {}, [el("input", { id: "bt-watched", type: "checkbox" }), " watched stocks only"]),
      el("label", {}, [el("input", { id: "bt-clean", type: "checkbox" }), " leave out sessions with other events"]),
    ]),
    el("div", { class: "stack" }, [
      el("label", {}, ["Measure at ", el("select", { id: "bt-horizon" })]),
      el("label", {}, ["From ", el("select", { id: "bt-basis" })]),
      el("button", { class: "btn", type: "button", text: "Run backtest", onclick: () => runHistoryBacktest() }),
    ]),
  ]);

  body.replaceChildren(
    el("div", { id: "history-summary" }, el("p", { class: "hint", text: "Loading..." })),

    el("h3", { text: "The five research questions" }),
    el("p", { class: "hint", text: "Spec section 11's questions, answered only from stored data. Each answer says what it rests on." }),
    el("div", { id: "history-questions" }),

    el("h3", { text: "Search previous events" }),
    search,
    el("div", { id: "history-search-results" }),
    el("div", { id: "history-detail" }),

    el("h3", { text: "What followed each kind of event" }),
    el("div", { class: "row-actions" }, [el("span", { class: "hint", text: "Measured at" }), horizonSelect]),
    el("div", { id: "history-types" }),

    el("h3", { text: "Backtest a rule" }),
    el("p", {
      class: "hint",
      text:
        "Across past events matching the rule, what did the stock do next? A description " +
        "of the past - not a forecast, not a recommendation, no costs included.",
    }),
    backtest,
    el("div", { id: "history-backtest" }),

    el("h3", { text: "Did the ranking line up with what followed?" }),
    el("div", { id: "history-calibration" }),

    el("h3", { text: "Hot Stocks after they were added" }),
    el("div", { id: "history-watchlist" })
  );

  await refreshWatchedSymbols();
  await Promise.all([
    renderHistorySummary(),
    loadHistoryOptions(),
    renderHistoryQuestions(),
    renderHistoryTypes(),
    renderHistoryCalibration(),
    renderHistoryWatchlist(),
  ]);
}

async function renderHistorySummary() {
  const target = document.getElementById("history-summary");
  if (!target) return;
  const c = await getJson("/api/history/summary");
  const rules = c.rules || {};
  target.replaceChildren(
    statGridOf([
        ["Price history", c.price_sessions_stored ? `${c.price_sessions_stored} sessions` : "none"],
        ["From", c.first_session || "—"],
        ["To", c.last_session || "—"],
        ["Events considered", c.events_considered],
        ["Reaction measured", c.measured_events],
        ["Stock-sessions", c.observations],
        ["...with other events", c.confounded_observations],
        ["Set aside: listing", c.excluded_listing_sessions],
        ["Set aside: paperwork", c.excluded_procedural],
      ]),
    c.price_sessions_stored < 60
      ? el("p", {
          class: "warn-line",
          text:
            `Only ${c.price_sessions_stored} trading sessions of prices are stored, so every ` +
            "statistic here rests on a short period. They become more meaningful as NSE's " +
            "daily files accumulate.",
        })
      : null,
    el("p", { class: "hint", text: c.note }),
    el("p", {
      class: "hint",
      text:
        `Rules: statistics need at least ${rules.min_sample} observations (under ` +
        `${rules.small_sample} they are marked *). Unusual volume = ${rules.unusual_volume_ratio}x ` +
        `the stock's 20-session average. Market = ${rules.market_proxy}.`,
    }),
    el("details", {}, [
      el("summary", { text: "Why some events have no reaction" }),
      el("div", { class: "table-wrap" }, el("table", {},
        table(["Status", "Events", "Meaning"],
          (c.by_status || []).map((row) => [cell(row.status, "mono"), cell(row.count, "num"), cell(row.meaning)]),
          "Reactions have not been computed yet.")
      )),
    ]),
    el("div", { class: "row-actions" }, [
      el("span", { class: "hint", text: `Last computed ${c.last_computed_at ? ist(c.last_computed_at, true) : "never"}. Recomputed nightly at 19:30 IST after NSE's close file.` }),
      el("button", { class: "btn-small", type: "button", text: "Recompute now", onclick: () => recomputeHistory() }),
    ])
  );
}

async function recomputeHistory() {
  const target = document.getElementById("history-summary");
  if (target) target.prepend(el("p", { class: "hint", text: "Recomputing..." }));
  await fetch("/api/history/recompute", { method: "POST" });
  const body = document.getElementById("body-history");
  if (body) body.dataset.built = "";
  await renderHistorySection();
}

async function loadHistoryOptions() {
  const o = await getJson("/api/history/options");
  const typeSelect = document.getElementById("hs-type");
  typeSelect.replaceChildren(
    el("option", { value: "", text: "Any event type" }),
    ...(o.event_types || []).map((t) => el("option", { value: t.event_type, text: `${t.display} (${t.measured})` }))
  );
  const statusSelect = document.getElementById("hs-status");
  statusSelect.replaceChildren(
    el("option", { value: "", text: "Any status" }),
    ...(o.confirmation_statuses || []).map((v) => el("option", { value: v, text: v }))
  );
  historyOptionList(document.getElementById("bt-types"),
    (o.event_types || []).map((t) => t.event_type),
    (o.event_types || []).map((t) => `${t.display} (${t.measured})`));

  const checks = (id, name, values) => {
    const box = document.getElementById(id);
    box.append(...values.map((v) =>
      el("label", {}, [el("input", { type: "checkbox", name, value: v }), ` ${v.replace(/_/g, " ")}`])
    ));
  };
  checks("bt-statuses", "bt-status", o.confirmation_statuses || []);
  checks("bt-sentiments", "bt-sentiment", o.sentiments || []);
  checks("bt-timings", "bt-timing", o.timings || []);

  historyOptionList(document.getElementById("bt-horizon"), (o.horizons || []).map(String),
    (o.horizons || []).map((h) => (h === 0 ? "reaction session" : `+${h} session(s)`)));
  document.getElementById("bt-horizon").value = "1";
  historyOptionList(document.getElementById("bt-basis"), o.bases || [],
    (o.bases || []).map((b) => (b === "open" ? "the reaction session's open" : "the last close before the event")));
}

async function renderHistoryQuestions() {
  const target = document.getElementById("history-questions");
  const payload = await getJson("/api/history/questions");
  target.replaceChildren(
    ...(payload.questions || []).map((q) =>
      el("div", { class: "question" }, [
        el("div", { class: "question-q", text: q.question }),
        el("div", { class: "question-a", text: q.answer }),
        el("div", { class: "hint", text: `Basis: ${q.basis}` }),
      ])
    )
  );
}

async function renderHistoryTypes() {
  const target = document.getElementById("history-types");
  const payload = await getJson(`/api/history/event-types?horizon=${historyState.horizon}`);
  target.replaceChildren(
    el("p", { class: "hint", text: payload.rule }),
    el("div", { class: "table-wrap" }, el("table", {},
      table(
        ["Event type", "Stock-sessions", "With other events", "Median beyond market", "Mean beyond market",
         "Above market", "Middle half", "Median gap", "Unusual volume"],
        (payload.groups || []).map((g) => {
          const x = g.excess_return || {};
          return [
            cell(g.event_type_display),
            cell(g.observations, "num"),
            cell(g.confounded, "num"),
            statCell(x, "median"),
            statCell(x, "mean"),
            cell(x.sufficient ? shareText(x.share_positive) : "", "num"),
            cell(x.sufficient ? `${x.p25.toFixed(2)}% to ${x.p75.toFixed(2)}%` : "", "num"),
            statCell(g.gap, "median"),
            cell(g.unusual_volume && g.unusual_volume.sufficient ? shareText(g.unusual_volume.share) : "", "num"),
          ];
        }),
        "No measured reactions yet."
      )
    )),
    el("p", { class: "hint", text: "* small sample - indicative only. n=… means too few to show a figure." })
  );
}

function historySearchParams() {
  const params = new URLSearchParams();
  const put = (key, id) => {
    const value = (document.getElementById(id)?.value || "").trim();
    if (value) params.set(key, value);
  };
  put("q", "hs-q");
  put("symbol", "hs-symbol");
  put("event_type", "hs-type");
  put("status", "hs-status");
  put("date_from", "hs-from");
  put("date_to", "hs-to");
  if (document.getElementById("hs-measured")?.checked) params.set("measured_only", "true");
  params.set("limit", "200");
  return params;
}

function reactionRows(rows) {
  return rows.map((r) => [
    cell(r.event_at_display),
    (r.nse_symbol ? symbolCell(r.nse_symbol, r.isin, r.security_id) : cell(r.company_name || "not identified", "hint")),
    headlineCell(r.headline, null, r.event_id),
    cell(r.event_type_display),
    el("td", {}, el("span", { class: `tag status-${r.confirmation_status}`, text: r.confirmation_status || "—" })),
    cell((r.event_timing || "").replace(/_/g, " ") + (r.timing_ambiguous ? " ?" : "")),
    pctCell(r.gap_pct),
    pctCell(r.ret_d0),
    pctCell(r.excess_ret_d0),
    cell(r.volume_ratio_d0 == null ? "" : `${r.volume_ratio_d0.toFixed(1)}x`, "num"),
    pctCell(r.ret_d1),
    pctCell(r.ret_d5),
    el("td", { class: "hint", title: r.reaction_status_reason || "" },
       r.reaction_status === "complete" || r.reaction_status === "partial"
         ? (r.cluster_size > 1 ? `shared with ${r.cluster_size - 1}` : "")
         : (r.reaction_status || "").replace(/_/g, " ")),
    el("td", {}, el("button", { class: "btn-small", type: "button", text: "Details", onclick: () => showHistoryEvent(r.event_id) })),
    hotStockCell(r.nse_symbol, r.isin),
  ]);
}

const REACTION_HEADERS = ["Event (IST)", "Symbol", "Headline", "Type", "Status", "Published",
  "Gap", "Session", "Beyond market", "Volume", "+1", "+5", "Note", "", ""];

async function runHistorySearch() {
  const target = document.getElementById("history-search-results");
  target.replaceChildren(el("p", { class: "hint", text: "Searching..." }));
  const payload = await getJson(`/api/history/search?${historySearchParams()}`);
  target.replaceChildren(
    el("p", { class: "hint", text: `${payload.count} result(s). Returns are from the last close before the event; hover a note for why a reaction is missing.` }),
    el("div", { class: "table-wrap" }, el("table", {},
      table(REACTION_HEADERS, reactionRows(payload.results || []), "Nothing matches.")
    ))
  );
}

async function showHistoryEvent(eventId) {
  historyState.detailId = eventId;
  const target = document.getElementById("history-detail");
  target.replaceChildren(el("p", { class: "hint", text: "Loading..." }));
  const d = await getJson(`/api/history/events/${eventId}?horizon=${historyState.horizon}`);
  const e = d.event || {};
  const r = d.reaction;
  const children = [
    el("div", { class: "row-actions" }, [
      el("strong", { text: `${e.nse_symbol || e.company_name || "Not identified"} — ${e.headline}` }),
      el("button", { class: "btn-small", type: "button", text: "Close", onclick: () => {
        historyState.detailId = null;
        target.replaceChildren();
      } }),
    ]),
  ];
  if (!r || !["complete", "partial"].includes(r.reaction_status)) {
    children.push(el("p", { class: "hint", text: `No measured reaction: ${r ? r.reaction_status_reason : "not computed"}.` }));
  } else {
    children.push(
      el("p", {
        class: "hint",
        text:
          `${(r.event_timing || "").replace(/_/g, " ")}${r.timing_ambiguous ? " (time known only roughly)" : ""}; ` +
          `first session that could react: ${r.reaction_date}, measured from the ${r.ref_date} close of ${r.ref_close}.` +
          (r.cluster_size > 1 ? ` ${r.cluster_size - 1} other event(s) for this stock fell on the same session.` : ""),
      }),
      el("div", { class: "table-wrap" }, el("table", {},
        table(["", "Session", "+1", "+3", "+5", "+10"], [
          [cell("Stock"), pctCell(r.ret_d0), pctCell(r.ret_d1), pctCell(r.ret_d3), pctCell(r.ret_d5), pctCell(r.ret_d10)],
          [cell("Beyond market"), pctCell(r.excess_ret_d0), pctCell(r.excess_ret_d1), pctCell(r.excess_ret_d3), pctCell(r.excess_ret_d5), pctCell(r.excess_ret_d10)],
        ], "")
      )),
      el("p", {
        class: "hint",
        text:
          `Gap ${r.gap_pct?.toFixed(2)}%, open-to-close ${r.intraday_d0?.toFixed(2)}%, volume ` +
          `${r.volume_ratio_d0 == null ? "without a baseline" : r.volume_ratio_d0.toFixed(1) + "x normal"}. ` +
          `Session before: ${r.pre_ret == null ? "no price" : r.pre_ret.toFixed(2) + "%"}` +
          `${r.pre_volume_ratio == null ? "" : ", " + r.pre_volume_ratio.toFixed(1) + "x volume"}.`,
      })
    );
  }

  const sim = d.similar || {};
  children.push(el("h4", { text: "Earlier events like this one" }));
  if (!sim.available) {
    children.push(el("p", { class: "hint", text: sim.reason }));
  } else {
    children.push(
      el("p", { class: "hint", text: `Similar = ${sim.rule}.` }),
      el("div", { class: "table-wrap" }, el("table", {},
        table(["Compared with", "Stock-sessions", "Median", "Median beyond market", "Above market"],
          (sim.tiers || []).map((t) => [
            cell(t.tier),
            cell(t.observations, "num"),
            statCell(t.return, "median"),
            statCell(t.excess_return, "median"),
            cell(t.excess_return && t.excess_return.sufficient ? shareText(t.excess_return.share_positive) : "", "num"),
          ]), "")
      ))
    );
    const widest = (sim.tiers || [])[sim.tiers.length - 1];
    if (widest && widest.examples.length) {
      children.push(
        el("details", {}, [
          el("summary", { text: `Most recent ${widest.examples.length} of them` }),
          el("div", { class: "table-wrap" }, el("table", {}, table(REACTION_HEADERS, reactionRows(widest.examples), ""))),
        ])
      );
    }
  }
  target.replaceChildren(el("div", { class: "detail-box" }, children));
  target.scrollIntoView({ behavior: "smooth", block: "nearest" });
}

function checkedValues(name) {
  return [...document.querySelectorAll(`input[name="${name}"]:checked`)].map((i) => i.value);
}

async function runHistoryBacktest() {
  const target = document.getElementById("history-backtest");
  target.replaceChildren(el("p", { class: "hint", text: "Running..." }));
  const min = document.getElementById("bt-min").value;
  const rule = {
    event_types: [...document.getElementById("bt-types").selectedOptions].map((o) => o.value),
    confirmation_statuses: checkedValues("bt-status"),
    sentiments: checkedValues("bt-sentiment"),
    timings: checkedValues("bt-timing"),
    min_importance: min === "" ? null : Number(min),
    watched_only: document.getElementById("bt-watched").checked,
    exclude_confounded: document.getElementById("bt-clean").checked,
    date_from: document.getElementById("bt-from").value || null,
    date_to: document.getElementById("bt-to").value || null,
    horizon: Number(document.getElementById("bt-horizon").value),
    basis: document.getElementById("bt-basis").value,
  };
  const response = await fetch("/api/history/backtest", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(rule),
  });
  const r = await response.json();
  if (!response.ok) {
    target.replaceChildren(el("p", { class: "warn-line", text: (r.detail && (r.detail.message || r.detail)) || "Backtest failed." }));
    return;
  }
  const ret = r.return || {};
  const xs = r.excess_return;
  target.replaceChildren(
    el("p", { class: "hint", text: r.rule_text }),
    statGridOf([
        ["Events matched", r.events_matched],
        ["Stock-sessions", r.observations],
        ["...with other events", r.confounded_observations],
        ["Measured at horizon", r.measured_at_horizon],
        ["Median", ret.sufficient ? `${ret.median.toFixed(2)}%` : `n=${ret.n}`],
        ["Mean", ret.sufficient ? `${ret.mean.toFixed(2)}%` : "—"],
        ["Rose", ret.sufficient ? shareText(ret.share_positive) : "—"],
        ["Median beyond market", xs && xs.sufficient ? `${xs.median.toFixed(2)}%` : "—"],
      ]),
    ret.warning ? el("p", { class: "warn-line", text: ret.warning }) : null,
    el("ul", { class: "caveats" }, (r.caveats || []).map((c) => el("li", { text: c }))),
    el("h4", { text: "Average path" }),
    el("div", { class: "table-wrap" }, el("table", {},
      table(["Measured at", "Observations", "Mean", "Mean beyond market"],
        (r.path || []).map((p) => [
          cell(p.horizon === 0 ? "reaction session" : `+${p.horizon}`),
          cell(p.n, "num"),
          p.mean == null ? cell(p.n ? "too few" : "", "hint") : pctCell(p.mean),
          p.mean_excess == null ? cell("") : pctCell(p.mean_excess),
        ]), "")
    )),
    el("details", {}, [
      el("summary", { text: `The ${r.examples.length} most recent observations` }),
      el("div", { class: "table-wrap" }, el("table", {}, table(REACTION_HEADERS, reactionRows(r.examples || []), ""))),
    ])
  );
}

async function renderHistoryCalibration() {
  const target = document.getElementById("history-calibration");
  const c = await getJson(`/api/history/calibration?horizon=${historyState.horizon}`);
  target.replaceChildren(
    el("p", { class: "question-a", text: c.reading }),
    el("p", { class: "hint", text: c.note }),
    c.buckets && c.buckets.length
      ? el("div", { class: "table-wrap" }, el("table", {},
          table(["Importance fifth", "Score range", "Stock-sessions", "Median size of move beyond market", "Unusual volume"],
            c.buckets.map((b) => [
              cell(b.bucket === 1 ? "1 (lowest)" : b.bucket === 5 ? "5 (highest)" : b.bucket, "num"),
              cell(`${b.importance_from.toFixed(0)}–${b.importance_to.toFixed(0)}`, "num"),
              cell(b.abs_excess.n, "num"),
              cell(b.abs_excess.sufficient ? `${b.abs_excess.median.toFixed(2)}%` : `n=${b.abs_excess.n}`, "num"),
              cell(b.unusual_volume.sufficient ? shareText(b.unusual_volume.share) : "", "num"),
            ]), "")
        ))
      : null,
    el("h4", { text: "Did the sentiment label match the direction?" }),
    el("div", { class: "table-wrap" }, el("table", {},
      table(["Sentiment", "Stock-sessions", "Median beyond market", "Moved the way the label reads"],
        (c.sentiment || []).map((row) => [
          cell(row.sentiment),
          cell(row.excess_return.n, "num"),
          statCell(row.excess_return, "median"),
          cell(row.direction_agreed ? (row.direction_agreed.sufficient ? shareText(row.direction_agreed.share) : `n=${row.direction_agreed.n}`) : "—", "num"),
        ]), "")
    ))
  );
}

async function renderHistoryWatchlist() {
  const target = document.getElementById("history-watchlist");
  const w = await getJson("/api/history/watchlist");
  target.replaceChildren(
    el("p", { class: "hint", text: w.note }),
    el("div", { class: "table-wrap" }, el("table", {},
      table(["Symbol", "Company", "Added (IST)", "Removed", "+1", "+5", "+20", "Beyond market +5", "Note"],
        (w.entries || []).map((e) => [
          symbolCell(e.nse_symbol, e.isin, e.security_id),
          cell(e.company_name),
          cell(ist(e.added_at, true)),
          cell(e.removed_at ? ist(e.removed_at, true) : ""),
          pctCell(e.ret_s1),
          pctCell(e.ret_s5),
          pctCell(e.ret_s20),
          pctCell(e.excess_s5),
          cell(e.reason, "hint"),
        ]), "Nothing has been added to Hot Stocks yet.")
    ))
  );
}

/* --- local AI (Phase 10) ---------------------------------------------- */

/* A headline cell that shows what the optional local model added, labelled.
 * The source's own headline is always there: as the text, or - when the
 * model shortened it - as the tooltip. An AI summary goes on its own line,
 * marked, never in place of a source. */
function headlineCell(headline, ai, eventId) {
  const shown = (ai && ai.display_headline) || headline;
  const notes = ai ? (ai.notes || []).join("; ") : "";
  const td = el("td", { title: ai && ai.display_headline ? `Original headline: ${headline}` : null }, [
    shown || "—",
    ai ? " " : null,
    ai ? el("span", { class: "tag ai-tag", title: `Local model: ${notes}`, text: "AI" }) : null,
    ai && ai.summary
      ? el("div", { class: "ai-summary", text: `AI summary (local model, not a source): ${ai.summary}` })
      : null,
  ]);
  if (!eventId) return td;
  // Click for the full headline from every source, with links to the originals.
  td.classList.add("expandable");
  td.title = td.title || "Click for the full headline and where it came from";
  td.tabIndex = 0;
  const open = (event) => {
    if (event.target.closest("a, button")) return;
    toggleEventDetail(td.closest("tr"), eventId);
  };
  td.addEventListener("click", open);
  td.addEventListener("keydown", (event) => {
    if (event.key === "Enter") open(event);
  });
  return td;
}

/* The row under a headline: every source that carried the event, its full
 * original headline, when it published it and a link to the original. */
async function toggleEventDetail(row, eventId) {
  if (!row) return;
  const next = row.nextElementSibling;
  if (next && next.classList.contains("detail-row")) {
    next.remove();
    row.classList.remove("open");
    return;
  }
  row.classList.add("open");
  const holder = el("td", { colspan: String(row.children.length) }, el("span", { class: "skeleton" }));
  row.after(el("tr", { class: "detail-row" }, holder));
  try {
    holder.replaceChildren(eventSources(await getJson(`/api/events/${eventId}`)));
  } catch (error) {
    holder.replaceChildren(el("p", { class: "warn-line", text: `Could not load the sources: ${error.message}` }));
  }
}

/* The same source list, inside a card (the stock view's news items). */
async function toggleSourcesIn(card, eventId, event) {
  if (event && event.target.closest("a, button")) return;
  const open = card.querySelector(".event-detail, .skeleton");
  if (open) {
    open.remove();
    return;
  }
  const holder = el("span", { class: "skeleton" });
  card.append(holder);
  try {
    holder.replaceWith(eventSources(await getJson(`/api/events/${eventId}`)));
  } catch (error) {
    holder.replaceWith(el("p", { class: "warn-line", text: `Could not load the sources: ${error.message}` }));
  }
}

function eventSources(detail) {
  const sources = detail.sources || [];
  // The longest original is the fullest statement of the headline.
  const full = sources.map((s) => s.headline || "").sort((a, b) => b.length - a.length)[0] || detail.canonical_headline;
  return el("div", { class: "event-detail" }, [
    el("div", { class: "event-detail-head", text: full }),
    detail.canonical_summary && detail.canonical_summary !== full
      ? el("p", { class: "hint", text: detail.canonical_summary })
      : null,
    el("div", { class: "hint", text: `${sources.length} source${sources.length === 1 ? "" : "s"} carried this` }),
    el("div", { class: "source-list" }, sources.map((s) => el("div", { class: "source-item" }, [
      el("div", { class: "source-meta" }, [
        el("span", { class: "tag", text: s.source }),
        s.tier ? el("span", { class: "tag tier", text: String(s.tier).replace(/_/g, " ") }) : null,
        s.status ? el("span", { class: `tag status-${s.status}`, text: s.status }) : null,
        el("span", { class: "when", text: s.at ? ist(s.at, true) : "time not published" }),
      ]),
      el("div", { class: "source-headline", text: s.headline || "" }),
      s.summary && s.summary !== s.headline && s.summary !== detail.canonical_summary
        ? el("div", { class: "hint", text: s.summary.length > 400 ? `${s.summary.slice(0, 400)}…` : s.summary })
        : null,
      s.url
        ? el("a", {
            class: "source-link",
            href: s.url,
            target: "_blank",
            rel: "noopener noreferrer",
            text: /\.pdf($|\?)/i.test(s.url) ? "Open the filing (PDF) ↗" : "Open the original ↗",
          })
        : el("span", { class: "hint", text: "The source published no link." }),
    ]))),
  ]);
}

async function renderLocalAi() {
  const target = document.getElementById("ai-wrap");
  if (!target) return;
  let status;
  try {
    status = await getJson("/api/ai/status");
  } catch (error) {
    target.replaceChildren(el("p", { class: "hint", text: `Local AI status unavailable: ${error.message}` }));
    return;
  }
  const server = status.server || {};
  const tasks = Object.entries(status.tasks || {});
  const children = [
    el("h3", { text: "Local AI (optional)" }),
    el("p", {
      class: status.enabled && !status.usable ? "warn-line" : "hint",
      text: !status.enabled
        ? "Off (local_ai.enabled: false). Everything runs on deterministic processing; no model is called."
        : status.usable
          ? `On: ${status.model} at ${status.base_url}${server.local ? "" : " - NOT this machine: article text leaves it"}. ${status.apply_changes ? "Verified answers are applied." : "Suggestions only - nothing is changed."}`
          : `On, but not usable: ${server.error || "no answer from the server"}. The system carries on without it.`,
    }),
    el("p", {
      class: "hint",
      text:
        "Tasks: " + tasks.map(([name, on]) => `${name.replace(/_/g, " ")} ${on ? "on" : "off"}`).join(" · ") +
        `. At most ${status.max_calls_per_run} model calls per run, only for cases the pipeline could not settle.`,
    }),
  ];
  if (status.enabled) {
    children.push(el("div", { class: "row-actions" }, [
      el("button", { class: "btn-small", type: "button", text: "Run now", onclick: () => runLocalAi() }),
      el("span", { id: "ai-run-result", class: "hint" }),
    ]));
  }
  const payload = await getJson("/api/ai/decisions?limit=40");
  if ((payload.decisions || []).length) {
    children.push(el("div", { class: "table-wrap" }, el("table", {},
      table(["When (IST)", "Task", "Subject", "Outcome", "Reason", ""],
        payload.decisions.map((d) => [
          cell(ist(d.created_at, true)),
          cell(d.task.replace(/_/g, " ")),
          cell(`${d.subject_type} ${d.subject_id}`, "mono"),
          el("td", {}, el("span", {
            class: `tag ${d.reverted_at ? "" : d.outcome === "applied" ? "status-CONFIRMED" : d.outcome === "rejected" ? "status-DENIED" : ""}`,
            text: d.reverted_at ? "reverted" : d.outcome,
          })),
          cell(d.reason),
          (d.outcome === "applied" || d.outcome === "suggested") && !d.reverted_at
            ? el("td", {}, el("button", { class: "btn-small", type: "button", text: "Revert", onclick: () => revertAiDecision(d.id) }))
            : cell(""),
        ]), "")
    )));
  } else if (status.enabled) {
    children.push(el("p", { class: "hint", text: "No decisions yet." }));
  }
  target.replaceChildren(...children);
}

async function runLocalAi() {
  const out = document.getElementById("ai-run-result");
  if (out) out.textContent = "Running...";
  const response = await fetch("/api/ai/run", { method: "POST" });
  const payload = await response.json();
  if (out) out.textContent = payload.summary || payload.detail || "Done.";
  await renderLocalAi();
}

async function revertAiDecision(id) {
  const response = await fetch(`/api/ai/decisions/${id}/revert`, { method: "POST" });
  if (!response.ok) {
    const payload = await response.json();
    alert(payload.detail || "Could not revert.");
  }
  await renderLocalAi();
}

/* --- market overview --------------------------------------------------- */

/* The overview changes once a day, when NSE's file lands; the ticker and the
 * Market tab share one copy, refreshed at most once a minute. */
async function loadOverview(force) {
  if (!force && state.overview && Date.now() - state.overviewAt < 60000) return state.overview;
  state.overview = await getJson("/api/market/overview");
  state.overviewAt = Date.now();
  return state.overview;
}

function longDate(value) {
  if (!value) return "—";
  const d = new Date(`${value}T00:00:00`);
  return Number.isNaN(d.getTime()) ? value
    : d.toLocaleDateString("en-IN", { weekday: "short", day: "2-digit", month: "short", year: "numeric" });
}

function median(values) {
  const sorted = values.filter((v) => v !== null && v !== undefined).sort((a, b) => a - b);
  if (!sorted.length) return null;
  const mid = Math.floor(sorted.length / 2);
  return sorted.length % 2 ? sorted[mid] : (sorted[mid - 1] + sorted[mid]) / 2;
}

function moverTable(rows, columns) {
  return el("div", { class: "table-wrap" }, el("table", {},
    table(
      ["Symbol", "Company", "Close", "Change", columns.label, ""],
      rows.map((row) => [
        symbolCell(row.symbol, null, row.security_id),
        cell(row.company_name),
        cell(row.close == null ? "" : Charts.fmt(row.close, 2), "num"),
        changeCell(row.change_pct),
        cell(columns.value(row), "num"),
        hotStockCell(row.symbol, null),
      ]),
      "Nothing to show for this session."
    )
  ));
}

async function renderMarketOverview() {
  const body = document.getElementById("market-view-overview");
  if (!body) return;
  const o = await loadOverview();
  if (!o.trading_date) {
    commit(body, [el("p", { class: "placeholder", text: `No prices yet: ${o.note}.` })], [o]);
    return;
  }
  const b = o.breadth;
  const ratio = b.declining ? b.advancing / b.declining : null;
  const n50 = median((o.ticker || []).map((t) => t.change_pct));
  const ew = o.equal_weight_nifty50;
  const ewPoints = ew ? ew.points : [];
  const ewLast = ewPoints.length ? ewPoints[ewPoints.length - 1].level : null;
  const total = b.advancing + b.declining + b.unchanged || 1;

  const lineBody = el("div", { class: "chart-body" });
  const donutBody = el("div", { class: "chart-body center" });
  const breadthBody = el("div", { class: "chart-body" });
  const gainBody = el("div", { class: "chart-body" });
  const loseBody = el("div", { class: "chart-body" });
  const heatBody = el("div", {});

  const children = [
    el("div", { class: "info-line" }, [
      el("span", { class: "pill ok" }, [el("span", { class: "dot" }), o.live ? `Live · ${o.live_as_of}` : "NSE close"]),
      `${o.live ? "Today" : "Session of"} ${longDate(o.trading_date)}. ${o.note}`,
    ]),
    statGridOf([
      ["Advancing", b.advancing, { tone: "up", cls: "up" }],
      ["Declining", b.declining, { tone: "down", cls: "down" }],
      ["Unchanged", b.unchanged, { tone: "muted" }],
      ["Advance / decline", ratio == null ? "—" : ratio.toFixed(2),
        { tone: ratio == null ? "muted" : ratio >= 1 ? "up" : "down", cls: ratio == null ? "" : ratio >= 1 ? "up" : "down" }],
      ["NIFTY 50 median move", n50 == null ? "—" : Charts.pct(n50),
        { tone: n50 > 0 ? "up" : n50 < 0 ? "down" : "muted", cls: n50 > 0 ? "up" : n50 < 0 ? "down" : "",
          title: "The middle change among NIFTY 50 members on this session - not the index's own change." }],
      ["Equal-weight NIFTY 50", ewLast == null ? "—" : ewLast.toFixed(2),
        { tone: ewLast == null ? "muted" : ewLast >= 100 ? "up" : "down", title: ew ? ew.label : "" }],
      ["Sessions stored", o.sessions.length, { tone: "muted" }],
    ]),
    el("div", { class: "chart-row wide-left" }, [
      chartCard("NIFTY 50 members, equal-weight",
        ew ? `${ew.members} members · base 100 on ${Charts.shortDate(o.sessions[0])} · not the official index` : "",
        lineBody),
      chartCard("Market breadth", longDate(o.trading_date), el("div", {}, [
        donutBody,
        el("div", { class: "breadth-bar" }, [
          el("span", { class: "adv", style: `width:${(b.advancing / total) * 100}%` }),
          el("span", { class: "unc", style: `width:${(b.unchanged / total) * 100}%` }),
          el("span", { class: "dec", style: `width:${(b.declining / total) * 100}%` }),
        ]),
        el("div", { class: "legend" }, [
          el("span", { style: "--swatch: var(--up)", text: `${b.advancing} up` }),
          el("span", { style: "--swatch: var(--border-strong)", text: `${b.unchanged} flat` }),
          el("span", { style: "--swatch: var(--down)", text: `${b.declining} down` }),
        ]),
      ])),
    ]),
    el("div", { class: "chart-row" }, [
      chartCard("Advancing and declining stocks, session by session",
        `${o.sessions.length} sessions · hover a bar for the numbers`, breadthBody),
    ]),
    el("div", { class: "chart-row" }, [
      chartCard("Top gainers", o.universe, gainBody),
      chartCard("Top losers", o.universe, loseBody),
    ]),
    el("h3", { text: "Sectors" }),
    el("p", { class: "hint", text: o.sector_note }),
    heatBody,
    el("div", { class: "chart-row" }, [
      chartCard("Most active by traded value", "₹ crore traded on the session",
        moverTable(o.most_active || [], { label: "Value (₹ cr)", value: (r) => (r.value_cr == null ? "" : Charts.fmt(r.value_cr, 1)) })),
      chartCard("Unusual volume", "volume against the stock's 20-session average",
        moverTable(o.unusual_volume || [], { label: "Volume", value: (r) => (r.volume_ratio == null ? "" : `${Charts.fmt(r.volume_ratio, 1)}x`) })),
    ]),
  ];

  if (!commit(body, children, [o])) return;
  const pick = (d) => openStock({ securityId: d.id, symbol: d.label });
  const moverBars = (rows) => rows.map((r) => ({
    label: r.symbol, value: r.change_pct, id: r.security_id,
    tip: [["Company", r.company_name || ""], ["Close", Charts.fmt(r.close, 2)], ["Change", Charts.pct(r.change_pct)],
          ["Volume", Charts.compact(r.volume)]],
  }));
  if (ewPoints.length) {
    Charts.line(lineBody, ewPoints.map((p) => ({ x: p.date, y: p.level, extra: [["Members that day", String(p.members)]] })), {
      label: "Level", baseline: 100, xFormat: Charts.shortDate, format: (v) => Charts.fmt(v, 1), height: 240,
    });
  } else {
    lineBody.append(el("p", { class: "chart-empty", text: "Needs at least two sessions with NIFTY 50 members." }));
  }
  Charts.donut(donutBody, [
    { label: "Advancing", value: b.advancing, color: "up" },
    { label: "Unchanged", value: b.unchanged, color: "muted" },
    { label: "Declining", value: b.declining, color: "down" },
  ], { centerValue: ratio == null ? "—" : ratio.toFixed(2), centerLabel: "adv / dec" });
  Charts.breadth(breadthBody, o.breadth_history, { height: 190 });
  Charts.hbars(gainBody, moverBars(o.gainers || []), { onClick: pick, emptyText: "No stock rose on this session." });
  Charts.hbars(loseBody, moverBars(o.losers || []), { onClick: pick, emptyText: "No stock fell on this session." });
  Charts.heatmap(heatBody, (o.sectors || []).map((s) => ({
    label: s.sector, value: s.median_change_pct,
    sub: `${s.advancing} up · ${s.declining} down · ${s.stocks} stocks`,
  })), { emptyText: "No sector assignments published for these stocks." });
  applyClientFilter("market");
}

/* --- the Market tab: a live strip and sub-views ------------------------------ */

const MARKET_VIEWS = [
  ["overview", "Overview"],
  ["gainers", "Top Gainers"],
  ["watchlist", "Watchlist"],
  ["global", "Global Index"],
  ["analysis", "Analysis"],
  ["chain", "Option Chain"],
  ["strategy", "Strategy Builder"],
  ["simulator", "Simulator"],
];

const MARKET_RENDERERS = {
  overview: renderMarketOverview,
  gainers: renderMarketGainers,
  watchlist: renderMarketWatchlist,
  global: renderMarketGlobal,
  analysis: renderMarketAnalysis,
  chain: renderMarketChain,
  strategy: renderMarketStrategy,
  simulator: renderMarketSimulator,
};

/* Built once; each sub-view keeps its own box, so a half-built strategy
 * survives switching to Top Gainers and back. */
function marketShell() {
  const body = document.getElementById("body-market");
  if (!body) return null;
  let shell = body.querySelector(".market-shell");
  if (!shell) {
    shell = el("div", { class: "market-shell" }, [
      el("div", { class: "market-strip section-body", id: "market-strip" }),
      el("div", { class: "subtabs market-views", id: "market-views", role: "tablist" }),
      ...MARKET_VIEWS.map(([id]) => el("div", { class: "market-view section-body", id: `market-view-${id}`, "data-view": id, hidden: "hidden" })),
    ]);
    body.replaceChildren(shell);
    body.dataset.drawn = "1";
  }
  return shell;
}

function drawMarketViewTabs() {
  const bar = document.getElementById("market-views");
  if (!bar) return;
  const active = state.marketView;
  if (bar.dataset.active === active && bar.childElementCount) return;
  bar.dataset.active = active;
  bar.replaceChildren(...MARKET_VIEWS.map(([id, title]) => el("button", {
    class: `subtab${id === active ? " on" : ""}`,
    type: "button",
    role: "tab",
    "aria-selected": id === active ? "true" : "false",
    onclick: () => {
      state.marketView = id;
      renderMarketSection().catch(() => {});
    },
  }, title)));
  for (const view of document.querySelectorAll("#body-market .market-view")) {
    view.hidden = view.dataset.view !== active;
  }
}

async function renderMarketSection() {
  if (!marketShell()) return;
  state.marketView = state.marketView || "overview";
  drawMarketViewTabs();
  const renderer = MARKET_RENDERERS[state.marketView] || renderMarketComingSoon;
  await Promise.all([renderMarketStrip().catch(() => {}), renderer()]);
}

async function renderMarketStrip() {
  const box = document.getElementById("market-strip");
  if (!box) return;
  const data = await getJson("/api/market/strip");
  const cards = (data.items || []).map((item) => {
    const tone = item.change_pct > 0 ? "up" : item.change_pct < 0 ? "down" : "muted";
    // GIFT Nifty is not on Upstox's feed: it keeps the strip's refresh; the indices tick.
    const ref = item.key && item.key !== "GIFTNIFTY" ? `ix:${item.key}` : null;
    return el("div", { class: `strip-card tone-${item.last == null ? "muted" : tone}`, title: item.note || "" }, [
      el("div", { class: "strip-label", text: item.label }),
      el("div", { class: "strip-value", ...tickAttrs(ref), text: item.last == null ? "—" : Charts.fmt(item.last, 2) }),
      item.last == null
        ? el("div", { class: "strip-sub", text: item.note || "" })
        : el("div", { class: `strip-sub ${tone}`, ...tickAttrs(ref, "chg"), text: `${item.change > 0 ? "+" : ""}${Charts.fmt(item.change, 2)} (${Charts.pct(item.change_pct)})` }),
      el("div", { class: "strip-src", text: [item.source, item.as_of].filter(Boolean).join(" · ") }),
    ]);
  });
  const indication = data.indication;
  commit(box, [
    el("div", { class: "strip-row" }, cards),
    indication
      ? el("p", { class: "hint strip-note", title: indication.note, text:
          `GIFT Nifty points to a NIFTY 50 open about ${indication.points > 0 ? "+" : ""}${Charts.fmt(indication.points, 0)} points ` +
          `(${Charts.pct(indication.pct)}) from its last level - an indication only.` })
      : null,
    data.live ? null : el("p", { class: "hint strip-note", text: stripSourceNote(data) }),
  ], [data.items, data.indication, data.live, data.dhan && data.dhan.last_error, data.upstox && data.upstox.last_error]);
}

/* Why the strip has no live prices: which source is set up, and what it last said. */
function stripSourceNote(data) {
  const sources = [["Dhan", data.dhan], ["Upstox", data.upstox]].filter(([, s]) => s && s.configured);
  if (!sources.length) {
    return "GIFT Nifty and India VIX come from NSE. Live NIFTY, SENSEX and stock prices need a Dhan token or an Upstox analytics token.";
  }
  const errors = sources.filter(([, s]) => s.last_error).map(([name, s]) => `${name}: ${s.last_error}`);
  return `Live prices from ${sources.map(([name]) => name).join(" or ")} are not coming through${errors.length ? ` - ${errors.join("; ")}` : "."}`;
}

function renderMarketComingSoon() {
  const view = document.getElementById(`market-view-${state.marketView}`);
  if (!view || view.dataset.drawn) return;
  view.dataset.drawn = "1";
  view.replaceChildren(el("p", { class: "placeholder", text: "This view is being built." }));
}

/* Global Index: other countries' big indices, the rupee and crude oil - from Upstox
 * (backend/market_data/global_indices.py), live where its feed streams them. */
async function renderMarketGlobal() {
  const box = document.getElementById("market-view-global");
  if (!box) return;
  const data = await getJson("/api/market/global");
  const today = new Date().toLocaleDateString("en-CA", { timeZone: "Asia/Kolkata" });
  const card = (item) => {
    const tone = item.change > 0 ? "up" : item.change < 0 ? "down" : "muted";
    const ref = `key:${item.key}`;
    const day = item.as_of ? item.as_of.slice(0, 10) : null;
    const at = item.as_of ? item.as_of.slice(11, 16) : "";
    // Its own market's hours are not India's: a price from an earlier day is its last close.
    const when = !item.as_of ? "" : day === today ? (at ? `as of ${at} IST` : "today")
      : `closed · last ${Charts.shortDate(day)}${at ? ` ${at} IST` : ""}`;
    return el("div", { class: `strip-card global-card tone-${item.last == null ? "muted" : tone}` }, [
      el("div", { class: "strip-label", text: item.name }),
      el("div", { class: "strip-src", text: item.country }),
      el("div", { class: "strip-value", ...tickAttrs(ref), text: item.last == null ? "—" : Charts.fmt(item.last, 2) }),
      item.last == null
        ? el("div", { class: "strip-sub", text: "no price from Upstox" })
        : el("div", { class: `strip-sub ${tone}`, ...tickAttrs(ref, "chg"),
            text: item.change == null ? "" : `${item.change > 0 ? "+" : ""}${Charts.fmt(item.change, 2)}${item.change_pct == null ? "" : ` (${Charts.pct(item.change_pct)})`}` }),
      item.low != null && item.high != null ? el("div", { class: "strip-src", text: `Day ${Charts.fmt(item.low, 2)} – ${Charts.fmt(item.high, 2)}` }) : null,
      el("div", { class: "strip-src", text: when }),
    ]);
  };
  const regions = [...new Set(data.items.map((item) => item.region))];
  const priced = data.items.filter((item) => item.change_pct != null);
  const up = priced.filter((item) => item.kind !== "currency" && item.kind !== "commodity" && item.change_pct > 0).length;
  const down = priced.filter((item) => item.kind !== "currency" && item.kind !== "commodity" && item.change_pct < 0).length;
  commit(box, [
    data.error ? el("p", { class: "warn-line", text: data.error }) : null,
    priced.length ? el("p", { class: "hint", text: `World indices: ${up} up, ${down} down. ` +
      `From ${data.source || "Upstox"} - each price as its own market left it (a market that has closed shows its last close).` }) : null,
    ...regions.map((region) => el("div", { class: "global-region" }, [
      el("h3", { class: "global-region-title", text: region }),
      el("div", { class: "strip-row" }, data.items.filter((item) => item.region === region).map(card)),
    ])),
    el("p", { class: "hint small", text: `${data.note}: the sites that show them forbid automated reading, so they are not shown.` }),
  ], [data.items, data.error, data.source]);
}

/* Top Gainers: live from Dhan or Upstox when set up, else the last NSE close. */
function gainersView() {
  if (!state.gainers) state.gainers = { universe: "nifty500", min: 0 };
  return state.gainers;
}

async function renderMarketGainers() {
  const box = document.getElementById("market-view-gainers");
  if (!box) return;
  const view = gainersView();
  const data = await getJson(`/api/market/movers?universe=${view.universe}&min_move=${view.min}&limit=60`);
  const redraw = () => renderMarketGainers().catch(() => {});
  const controls = el("div", { class: "row-actions" }, [
    el("select", {
      class: "select", "aria-label": "Which stocks",
      onchange: (event) => { view.universe = event.target.value; redraw(); },
    }, [["nifty50", "NIFTY 50"], ["nifty500", "NIFTY 500"], ["fno", "F&O stocks"], ["all", "All NSE stocks"]].map(([value, text]) =>
      el("option", { value, text, selected: value === view.universe ? "selected" : null }))),
    el("div", { class: "chips" }, [[0, "Any move"], [2, "2%+"], [3, "3%+"], [5, "5%+"], [7, "7%+"]].map(([value, text]) =>
      el("button", { class: `chip${view.min === value ? " on" : ""}`, type: "button", text, onclick: () => { view.min = value; redraw(); } }))),
    el("span", { class: `pill ${data.live ? "ok" : ""}` }, [el("span", { class: "dot" }), data.live ? "Live" : "Closing prices"]),
  ]);
  const moverRows = (rows) => rows.map((row) => [
    symbolCell(row.symbol, null, row.security_id),
    cell(row.company_name),
    el("td", { class: "num", ...tickAttrs(`eq:${row.symbol}`) }, Charts.fmt(row.last, 2)),
    liveChangeCell(row.change_pct, `eq:${row.symbol}`),
    cell(row.low == null ? "" : `${Charts.fmt(row.low, 2)} - ${Charts.fmt(row.high, 2)}`, "num"),
    cell(row.volume == null ? "" : Charts.compact(row.volume), "num"),
    cell(row.sector, "hint"),
  ]);
  const headers = ["Symbol", "Company", "Last", "Change", "Day range", "Volume", "Sector"];
  commit(box, [
    controls,
    el("p", { class: "hint", text: `${data.note} ${data.priced} ${data.universe} priced: ${data.advancing} up, ${data.declining} down.` }),
    el("div", { class: "chart-row" }, [
      chartCard(`Top gainers (${data.gainers.length})`, data.universe, el("div", { class: "table-wrap" },
        el("table", {}, table(headers, moverRows(data.gainers), "No stock is up by that much.")))),
      chartCard(`Top losers (${data.losers.length})`, data.universe, el("div", { class: "table-wrap" },
        el("table", {}, table(headers, moverRows(data.losers), "No stock is down by that much.")))),
    ]),
  ], [data, view]);
}

/* Watchlist: your Hot Stocks with prices, and a way to their news. */
function openStockNews(symbol) {
  state.subView = { ...(state.subView || {}), news: "news" };  // the main feed, not a sub-tab
  filterState("news").q = symbol;
  const input = document.querySelector('[data-filter="news"] input');
  if (input) input.value = symbol;
  selectTab("news", { userChose: true });
  document.querySelector('[data-panel="news"]')?.scrollIntoView({ block: "start" });
}

async function renderMarketWatchlist() {
  const box = document.getElementById("market-view-watchlist");
  if (!box) return;
  const typed = document.getElementById("market-add-input")?.value || "";
  const data = await getJson("/api/market/watchlist");
  const input = el("input", { id: "market-add-input", class: "text-input", type: "text", placeholder: "Add a stock: symbol, name or ISIN" });
  const result = el("div", { id: "market-add-result" });
  const add = async () => {
    const query = input.value.trim();
    if (!query) return;
    const response = await fetch("/api/watchlist", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ query }),
    });
    const payload = await response.json().catch(() => ({}));
    if (!response.ok) {
      const detail = payload.detail || {};
      result.replaceChildren(el("p", { class: "warn-line", text: detail.message || detail || `Could not add it (HTTP ${response.status})` }));
      return;
    }
    input.value = "";
    result.replaceChildren();
    state.signatures = {};
    renderMarketWatchlist().catch(() => {});
  };
  input.addEventListener("keydown", (event) => { if (event.key === "Enter") add(); });
  const stocks = data.stocks || [];
  const rows = stocks.map((stock) => {
    const price = stock.price || {};
    const news = stock.news || {};
    return [
      symbolCell(stock.symbol, null, stock.security_id),
      cell(stock.company_name),
      el("td", { class: "num", ...tickAttrs(`eq:${stock.symbol}`) }, price.last == null ? "—" : Charts.fmt(price.last, 2)),
      liveChangeCell(price.change_pct, `eq:${stock.symbol}`),
      el("td", {}, news.count
        ? el("button", { class: "btn-small news-badge", type: "button", title: "Open this stock's news",
            text: `${news.count} news this week`, onclick: () => openStockNews(stock.symbol) })
        : el("button", { class: "btn-small", type: "button", title: "Open this stock's news", text: "News", onclick: () => openStockNews(stock.symbol) })),
      el("td", { class: "hint" }, news.headline
        ? [el("span", { class: `tag status-${news.status}`, text: news.status }), " ", news.headline.length > 90 ? `${news.headline.slice(0, 90)}…` : news.headline]
        : "No news stored yet."),
    ];
  });
  commit(box, [
    el("div", { class: "row-actions" }, [input, el("button", { class: "btn", type: "button", text: "Add", onclick: add }),
      el("span", { class: `pill ${data.live ? "ok" : ""}` }, [el("span", { class: "dot" }), data.live ? "Live" : "Closing prices"])]),
    result,
    el("p", { class: "hint", text: `Your Hot Stocks list - private to you. ${data.note} Click a news button to read that stock's news.` }),
    el("div", { class: "table-wrap" }, el("table", {}, table(
      ["Symbol", "Company", "Last", "Change", "News", "Latest headline"], rows,
      "Nothing on your list yet - add a stock above."))),
  ], [data]);
  const again = document.getElementById("market-add-input");
  if (again && typed) again.value = typed;
}

/* --- ticker tape ------------------------------------------------------- */

async function renderTicker() {
  const box = document.getElementById("ticker");
  if (!box) return;
  let o;
  try {
    o = await loadOverview();
  } catch {
    return;
  }
  const items = (o && o.ticker) || [];
  if (!items.length) {
    box.hidden = true;
    return;
  }
  const signature = JSON.stringify([o.trading_date, items.map((t) => [t.symbol, t.change_pct])]);
  if (box.dataset.sig === signature) return;
  box.dataset.sig = signature;
  const make = () => items.map((t) => el("button", {
    class: "ticker-item",
    type: "button",
    title: `${t.company_name || t.symbol} - open chart`,
    onclick: () => openStock({ securityId: t.security_id, symbol: t.symbol }),
  }, [
    el("b", { text: t.symbol }),
    el("span", { class: "price", ...tickAttrs(`eq:${t.symbol}`), text: Charts.fmt(t.close, 2) }),
    el("span", {
      class: `chg ${t.change_pct > 0 ? "up" : t.change_pct < 0 ? "down" : ""}`,
      ...tickAttrs(`eq:${t.symbol}`, "change_pct", "arrow"),
      text: `${t.change_pct > 0 ? "▲" : t.change_pct < 0 ? "▼" : "•"} ${Charts.pct(t.change_pct)}`,
    }),
  ]));
  // Two copies side by side scroll as one endless tape.
  box.style.setProperty("--ticker-duration", `${Math.max(45, items.length * 2.4)}s`);
  box.replaceChildren(
    el("div", { class: "ticker-track" }, [...make(), ...make()]),
    el("span", { class: "ticker-note", text: o.live ? `Live · ${o.live_as_of}` : `NSE close · ${Charts.shortDate(o.trading_date)}` })
  );
  box.hidden = false;
  LiveTicks.scan();
}

/* --- one stock: chart, figures, news ------------------------------------ */

function closeStock() {
  const drawer = document.getElementById("stock-drawer");
  const backdrop = document.getElementById("drawer-backdrop");
  if (!drawer || drawer.hidden) return;
  drawer.hidden = true;
  backdrop.hidden = true;
  document.body.style.overflow = "";
  state.drawerId = null;
  Charts.hideTip();
  LiveTicks.scan();
}

async function openStock({ securityId, symbol, isin }) {
  const drawer = document.getElementById("stock-drawer");
  const backdrop = document.getElementById("drawer-backdrop");
  drawer.hidden = false;
  backdrop.hidden = false;
  document.body.style.overflow = "hidden";
  drawer.scrollTop = 0;
  drawer.replaceChildren(drawerTop({ symbol: symbol || isin || "…", company_name: "Loading…" }), el("div", { class: "drawer-inner" }, skeleton(6)));
  const token = Symbol("drawer");
  state.drawerToken = token;
  try {
    let id = securityId;
    if (!id) {
      // Resolved exactly as everywhere else: two matches are offered, never guessed.
      const found = await getJson(`/api/securities/resolve?q=${encodeURIComponent(symbol || isin)}`);
      if (state.drawerToken !== token) return;
      if (!found.resolved) {
        drawer.replaceChildren(
          drawerTop({ symbol: symbol || isin, company_name: "" }),
          el("div", { class: "drawer-inner" }, [
            el("p", {
              class: "warn-line",
              text: found.ambiguous
                ? "More than one security matches this - choose one:"
                : `No security in the master matches ${symbol || isin}. ${found.reason || ""}`,
            }),
            found.ambiguous
              ? el("div", { class: "candidates" }, (found.candidates || []).map((c) => el("button", {
                  class: "btn-small",
                  type: "button",
                  text: `${c.company_name} (${c.nse_symbol || c.isin})`,
                  onclick: () => openStock({ securityId: c.security_id }),
                })))
              : null,
          ])
        );
        return;
      }
      id = found.security_id;
    }
    state.drawerId = id;
    const [data, history] = await Promise.all([
      getJson(`/api/securities/${id}/prices?days=250`),
      getJson(`/api/history/securities/${id}`).catch(() => null),
    ]);
    if (state.drawerToken !== token) return;
    renderStock(data, history);
    if (data.live) refreshStockSoon(id, token);
  } catch (error) {
    if (state.drawerToken !== token) return;
    drawer.replaceChildren(
      drawerTop({ symbol: symbol || isin || "", company_name: "" }),
      el("div", { class: "drawer-inner" }, el("p", { class: "warn-line", text: `Could not load this stock: ${error.message}` }))
    );
  }
}

/* While the quick view is open and today is live, its prices are read again every few seconds:
 * only the price parts are redrawn, so an opened news item stays open. */
const STOCK_REFRESH_MS = 10000;

function refreshStockSoon(id, token) {
  setTimeout(async () => {
    const drawer = document.getElementById("stock-drawer");
    if (state.drawerToken !== token || !drawer || drawer.hidden) return;
    if (document.hidden) { refreshStockSoon(id, token); return; }
    try {
      const data = await getJson(`/api/securities/${id}/prices?days=250`);
      const old = drawer.querySelector(".drawer-prices");
      if (state.drawerToken !== token || !old) return;
      const prices = stockPriceBlock(data);
      drawer.querySelector(".drawer-top").replaceWith(drawerTop(data.security, data.stats || {}, data.live));
      old.replaceWith(prices.node);
      prices.draw();
      if (data.live) refreshStockSoon(id, token);
    } catch {
      refreshStockSoon(id, token);
    }
  }, STOCK_REFRESH_MS);
}

function drawerTop(security, stats, live = null) {
  const change = stats ? stats.change_pct : null;
  const tone = change > 0 ? "up" : change < 0 ? "down" : "flat";
  return el("div", { class: "drawer-top" }, [
    el("div", {}, [
      el("div", { class: "drawer-sym", text: security.symbol || security.isin || "" }),
      el("div", { class: "drawer-name", text: security.company_name || "" }),
      // With live ticks the price, its change and the time move as it trades (live_ticks.js).
      stats && stats.last_close != null
        ? el("div", { class: "drawer-price" }, [
            el("span", { class: "last", ...tickAttrs(security.symbol ? `eq:${security.symbol}` : null, "last", "inr"),
              text: `₹${Charts.fmt(stats.last_close, 2)}` }),
            el("span", {
              class: `badge ${tone}`, ...tickAttrs(security.symbol ? `eq:${security.symbol}` : null, "change_pct", "arrow"),
              text: change == null ? "no previous close" : `${change > 0 ? "▲" : change < 0 ? "▼" : "•"} ${Charts.pct(change)}`,
            }),
            live
              ? el("span", { class: "pill ok", title: "Today so far: each live tick as it trades (the chart refreshes every 10 seconds)" },
                  [el("span", { class: "dot" }), el("span", { ...tickAttrs(security.symbol ? `eq:${security.symbol}` : null, "ts"),
                    text: `Live · ${live.as_of}` }), ` · ${live.source}`])
              : el("span", { class: "hint", text: `Close, ${longDate(stats.last_date)}` }),
          ])
        : null,
      security.id
        ? el("div", { class: "drawer-tags" }, [
            security.sector ? el("span", { class: "tag", text: security.sector }) : null,
            ...(security.indices || []).slice(0, 4).map((index) => el("span", { class: "tag", text: index })),
            security.in_fno ? el("span", { class: "tag startup", text: "F&O" }) : null,
            security.listed === false ? el("span", { class: "tag pending", text: "not on the equity list" }) : null,
            security.watched ? el("span", { class: "tag complete", text: "📌 Hot Stock" }) : null,
          ])
        : null,
    ]),
    el("div", { class: "row-actions" }, [
      security.id && !security.watched
        ? el("button", {
            class: "btn",
            type: "button",
            text: "+ Hot Stocks",
            onclick: (event) => addToHotStocksFromRow(security.isin || security.symbol, event.currentTarget),
          })
        : null,
      el("button", { class: "btn icon", type: "button", title: "Close (Esc)", text: "✕", onclick: closeStock }),
    ]),
  ]);
}

/* The quick view's prices - its note, chart, range and figures: what a live refresh redraws. */
function stockPriceBlock(data) {
  const s = data.stats || {};
  const chartBody = el("div", { class: "chart-body" });
  const figures = [];
  const add = (label, value, options) => figures.push([label, value, options || {}]);
  const tone = (v) => (v > 0 ? "up" : v < 0 ? "down" : "muted");
  if (s.sessions) {
    add("Day change", Charts.pct(s.change_pct), { tone: tone(s.change_pct), cls: tone(s.change_pct) });
    add("5 sessions", s.return_5d_pct == null ? "—" : Charts.pct(s.return_5d_pct), { tone: tone(s.return_5d_pct), cls: tone(s.return_5d_pct) });
    add(`${s.sessions} sessions`, s.return_period_pct == null ? "—" : Charts.pct(s.return_period_pct),
      { tone: tone(s.return_period_pct), cls: tone(s.return_period_pct) });
    add("Period high", s.period_high == null ? "—" : Charts.fmt(s.period_high, 2), { tone: "up" });
    add("Period low", s.period_low == null ? "—" : Charts.fmt(s.period_low, 2), { tone: "down" });
    add("Average volume", Charts.compact(s.avg_volume), { tone: "muted" });
    add("Volume vs 20d", s.last_volume_ratio == null ? "—" : `${Charts.fmt(s.last_volume_ratio, 1)}x`,
      { tone: s.last_volume_ratio >= 2 ? "warn" : "muted" });
    add("Avg delivery", s.avg_delivery_pct == null ? "—" : `${Charts.fmt(s.avg_delivery_pct, 1)}%`, { tone: "muted" });
    add("Daily volatility", s.daily_volatility_pct == null ? "needs 5 sessions" : `${Charts.fmt(s.daily_volatility_pct, 2)}%`,
      { tone: "warn", small: s.daily_volatility_pct == null, title: "Standard deviation of daily % changes over the sessions shown." });
    add("Up / down sessions", `${s.up_sessions} / ${s.down_sessions}`, { tone: "muted" });
  }

  const position = s.period_high != null && s.period_low != null && s.period_high > s.period_low
    ? ((s.last_close - s.period_low) / (s.period_high - s.period_low)) * 100 : null;

  const events = data.events || [];
  const plotted = events.filter((e) => e.date && s.first_date && e.date >= s.first_date);
  const node = el("div", { class: "drawer-prices" }, [
    el("p", { class: "info-line", text: `${data.note} ${s.sessions ? `${s.sessions} sessions shown, ${Charts.shortDate(s.first_date)} to ${Charts.shortDate(s.last_date)}.` : "No sessions stored for this stock yet."}` }),
    data.prices_note ? el("p", { class: "hint", text: data.prices_note }) : null,
    chartCard("Price and volume", `${plotted.length} confirmed event${plotted.length === 1 ? "" : "s"} marked · hover for details`, chartBody),
    position == null ? null : el("div", {}, [
      el("div", { class: "range" }, el("span", { class: "marker", style: `left:${Math.max(0, Math.min(100, position))}%` })),
      el("div", { class: "range-labels" }, [
        el("span", { text: `Low ${Charts.fmt(s.period_low, 2)}` }),
        el("span", { text: data.live ? `Where the price sits now in the ${s.sessions}-session range` : `Where the last close sits in the ${s.sessions}-session range` }),
        el("span", { text: `High ${Charts.fmt(s.period_high, 2)}` }),
      ]),
    ]),
    figures.length ? statGridOf(figures) : null,
  ]);
  return { node, draw: () => Charts.candles(chartBody, data.bars || [], { events: plotted, height: 360 }) };
}

function renderStock(data, history) {
  const drawer = document.getElementById("stock-drawer");
  const s = data.stats || {};
  const security = data.security;
  const events = data.events || [];
  const prices = stockPriceBlock(data);
  const children = [prices.node];

  // How this stock moved after its own kinds of news (History, Phase 9).
  if (history && (history.by_event_type || []).length) {
    children.push(
      el("h3", { text: "How it moved after its news" }),
      el("p", { class: "hint", text: "Median move beyond the market on the reaction session, per kind of event. Past behaviour, not a forecast." }),
      el("div", { class: "table-wrap" }, el("table", {}, table(
        ["Event type", "Times", "Median beyond market"],
        history.by_event_type.map((g) => [cell(g.event_type_display), cell(g.observations, "num"), statCell(g.excess_return, "median")]),
        ""
      )))
    );
  }

  children.push(el("h3", { text: `Confirmed and official news (${events.length})` }));
  children.push(events.length
    ? el("div", { class: "event-list" }, events.slice(0, 40).map((e, i) => el("div", {
        class: "event-item clickable",
        style: `animation-delay:${Math.min(i, 12) * 30}ms`,
        title: "Click for the full headline and where it came from",
        onclick: (event) => toggleSourcesIn(event.currentTarget, e.id, event),
      }, [
        el("span", { class: "when", text: e.at_display }),
        el("span", { class: "what", text: e.headline }),
        el("div", { class: "meta" }, [
          el("span", { class: `tag status-${e.status}`, text: e.status }),
          e.sentiment ? el("span", { class: `tag sentiment-${e.sentiment}`, text: e.sentiment }) : null,
          e.event_type ? el("span", { class: "tag", text: e.event_type.replace(/_/g, " ") }) : null,
          e.value ? el("span", { class: "tag", text: e.value }) : null,
        ]),
      ])))
    : el("p", { class: "hint", text: "No confirmed or official news stored for this stock." }));

  const actions = data.corporate_actions || [];
  if (actions.length) {
    children.push(
      el("h3", { text: "Corporate actions" }),
      el("div", { class: "table-wrap" }, el("table", {}, table(
        ["Type", "Ex-date", "Record date", "Per share", "Ratio", "Purpose"],
        actions.map((a) => [
          el("td", {}, el("span", { class: "tag", text: (a.action_type || "").replace(/_/g, " ") })),
          cell(a.ex_date), cell(a.record_date),
          cell(a.amount_per_share == null ? "" : a.amount_per_share, "num"), cell(a.ratio), cell(a.purpose),
        ]),
        ""
      )))
    );
  }

  const rumours = data.unconfirmed_events || [];
  if (rumours.length) {
    children.push(
      el("h3", { text: `Unconfirmed / rumours (${rumours.length})` }),
      el("p", { class: "warn-line", text: data.unconfirmed_note }),
      el("div", { class: "event-list" }, rumours.slice(0, 20).map((e) => el("div", { class: "event-item" }, [
        el("span", { class: "when", text: e.at_display }),
        el("span", { class: "what", text: e.headline }),
        el("div", { class: "meta" }, [el("span", { class: `tag status-${e.status}`, text: e.status })]),
      ])))
    );
  }

  drawer.replaceChildren(drawerTop(security, s, data.live), el("div", { class: "drawer-inner" }, children.filter(Boolean)));
  countUpIn(drawer);
  LiveTicks.scan();
  // Only confirmed items are drawn on the chart; rumours are listed apart.
  prices.draw();
}

/* --- theme, search box, keys ------------------------------------------- */

function currentTheme() {
  const chosen = document.documentElement.getAttribute("data-theme");
  if (chosen) return chosen;
  return window.matchMedia && window.matchMedia("(prefers-color-scheme: light)").matches ? "light" : "dark";
}

function applyThemeChange() {
  // Charts and sparklines take their colours when drawn, so redraw.
  state.signatures = {};
  for (const body of document.querySelectorAll("[data-drawn]")) body.dataset.drawn = "";
  const ticker = document.getElementById("ticker");
  if (ticker) ticker.dataset.sig = "";
  requestAnimationFrame(() => {
    Charts.redrawAll();
    if (state.activeTab) selectTab(state.activeTab);
    renderTicker();
  });
}

function initTheme() {
  const button = document.getElementById("theme-btn");
  if (button) {
    button.addEventListener("click", () => {
      const next = currentTheme() === "light" ? "dark" : "light";
      document.documentElement.setAttribute("data-theme", next);
      try {
        localStorage.setItem("si-theme", next);
      } catch {
        /* private window: the choice lasts for this page only */
      }
      applyThemeChange();
    });
  }
  if (window.matchMedia) {
    const query = window.matchMedia("(prefers-color-scheme: light)");
    if (query.addEventListener) query.addEventListener("change", () => {
      if (!document.documentElement.getAttribute("data-theme")) applyThemeChange();
    });
  }
}

function initSearch() {
  const input = document.getElementById("stock-search");
  const list = document.getElementById("stock-suggest");
  if (!input || !list) return;
  let results = [];
  let active = -1;

  const choose = (row) => {
    list.hidden = true;
    input.value = "";
    input.blur();
    openStock({ securityId: row.id, symbol: row.nse_symbol, isin: row.isin });
  };
  const draw = () => {
    const q = input.value.trim();
    if (!q) {
      list.hidden = true;
      return;
    }
    list.replaceChildren(...(results.length
      ? results.map((row, i) => el("button", {
          type: "button",
          class: i === active ? "active" : "",
          onclick: () => choose(row),
        }, [
          el("span", { class: "s-sym", text: row.nse_symbol || row.isin }),
          el("span", { class: "s-name", text: row.company_name }),
          el("span", { class: "s-meta", text: [row.in_fno ? "F&O" : null, row.sector_display || row.sector].filter(Boolean).join(" · ") }),
        ]))
      : [el("div", { class: "s-empty", text: `No stock matches "${q}".` })]));
    list.hidden = false;
  };
  const lookup = debounce(async () => {
    const q = input.value.trim();
    if (!q) {
      list.hidden = true;
      return;
    }
    try {
      const payload = await getJson(`/api/securities?q=${encodeURIComponent(q)}&limit=8`);
      if (input.value.trim() !== q) return;
      results = payload.securities || [];
    } catch {
      results = [];
    }
    active = results.length ? 0 : -1;
    draw();
  }, 180);

  input.addEventListener("input", lookup);
  input.addEventListener("focus", () => {
    if (input.value.trim() && results.length) draw();
  });
  input.addEventListener("keydown", (event) => {
    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      if (!results.length) return;
      event.preventDefault();
      active = (active + (event.key === "ArrowDown" ? 1 : -1) + results.length) % results.length;
      draw();
    } else if (event.key === "Enter") {
      if (active >= 0 && results[active]) choose(results[active]);
    } else if (event.key === "Escape") {
      list.hidden = true;
      input.blur();
    }
  });
  document.addEventListener("click", (event) => {
    if (!event.target.closest(".topbar-search")) list.hidden = true;
  });
  document.addEventListener("keydown", (event) => {
    const typing = event.target.closest("input, textarea, select, [contenteditable]");
    if (event.key === "/" && !typing) {
      event.preventDefault();
      input.focus();
    } else if (event.key === "Escape") {
      const drawer = document.getElementById("stock-drawer");
      if (drawer && !drawer.hidden) closeStock();
      else if (!document.getElementById("assistant")?.hidden) toggleAssistant(false);
    }
  });
  document.getElementById("drawer-backdrop")?.addEventListener("click", closeStock);
}

/* --- help assistant ------------------------------------------------------- */

const ASSISTANT_SUGGESTIONS = [
  "What does the Market tab show?",
  "How do I find dividend news?",
  "Why does Pre-Market say INCOMPLETE?",
  "How do I see a stock's chart?",
  "What does REPORTED mean?",
  "How do I add a stock to Hot Stocks?",
];

const assistantState = { status: null, messages: [], busy: false };

/* The reply as text nodes - bold, bullets and paragraphs - never as HTML. */
function formatReply(text) {
  const inline = (line) => {
    const nodes = [];
    const parts = line.split(/(\*\*[^*]+\*\*)/g);
    for (const part of parts) {
      if (part.startsWith("**") && part.endsWith("**") && part.length > 4) nodes.push(el("strong", { text: part.slice(2, -2) }));
      else if (part) nodes.push(part);
    }
    return nodes;
  };
  const out = [];
  let list = null;
  for (const raw of String(text || "").split("\n")) {
    const line = raw.trim();
    const bullet = line.match(/^(?:[-*•]|\d+[.)])\s+(.*)$/);
    if (bullet) {
      if (!list) {
        list = el("ul", {});
        out.push(list);
      }
      list.append(el("li", {}, inline(bullet[1])));
      continue;
    }
    list = null;
    if (line) out.push(el("p", {}, inline(line)));
  }
  return out;
}

function renderAssistant() {
  const box = document.getElementById("assistant");
  const status = assistantState.status || {};
  const gemini = status.mode !== "guide" && Boolean(status.mode);
  const log = el("div", { class: "assistant-log", id: "assistant-log" }, [
    el("div", { class: "bubble bot" }, formatReply(
      "Hi! I can explain what each tab shows and how to use the dashboard - searching, filters, " +
      "charts, Hot Stocks, the Pre-Market report and more. I can't see prices or news, and I don't give " +
      "investment advice."
    )),
    ...assistantState.messages.map((m) => el("div", { class: `bubble ${m.role === "user" ? "me" : "bot"}` }, [
      ...(m.role === "user" ? [m.text] : formatReply(m.text)),
      m.note ? el("div", { class: "bubble-note", text: m.note }) : null,
    ])),
    assistantState.busy ? el("div", { class: "bubble bot typing" }, [el("span"), el("span"), el("span")]) : null,
    !assistantState.messages.length
      ? el("div", { class: "suggestions" }, ASSISTANT_SUGGESTIONS.map((q) =>
          el("button", { class: "chip", type: "button", text: q, onclick: () => askAssistant(q) })))
      : null,
  ]);
  const input = el("textarea", {
    id: "assistant-input",
    rows: "1",
    placeholder: "Ask how to use the dashboard…",
    maxlength: "1500",
    onkeydown: (event) => {
      if (event.key === "Enter" && !event.shiftKey) {
        event.preventDefault();
        askAssistant(event.target.value);
      }
    },
  });
  box.replaceChildren(
    el("div", { class: "assistant-head" }, [
      el("div", {}, [
        el("div", { class: "assistant-title", text: "Assistant" }),
        el("div", { class: "assistant-mode" }, [
          el("span", { class: `pill ${gemini ? "ok" : ""}`, title: (status.answering || []).join(" → ") },
            [el("span", { class: "dot" }), gemini ? ((status.answering || [])[0] || "Gemini") + ((status.answering || []).length > 1 ? ` +${status.answering.length - 1}` : "") : "Built-in guide"]),
        ]),
      ]),
      el("div", { class: "row-actions" }, [
        assistantState.messages.length
          ? el("button", { class: "btn-small", type: "button", text: "New chat", onclick: () => {
              assistantState.messages = [];
              renderAssistant();
            } })
          : null,
        el("button", { class: "btn icon", type: "button", text: "✕", title: "Close", onclick: () => toggleAssistant(false) }),
      ]),
    ]),
    log,
    el("form", {
      class: "assistant-form",
      onsubmit: (event) => {
        event.preventDefault();
        askAssistant(input.value);
      },
    }, [input, el("button", { class: "btn primary", type: "submit", text: "Send", disabled: assistantState.busy ? "disabled" : null })]),
    el("div", { class: "assistant-foot", text: status.note || "" }),
  );
  log.scrollTop = log.scrollHeight;
  if (!assistantState.busy) input.focus();
}

async function toggleAssistant(force) {
  const box = document.getElementById("assistant");
  const show = force === undefined ? box.hidden : force;
  box.hidden = !show;
  document.getElementById("brand-mark")?.classList.toggle("open", show);
  if (show) hideBrandHint(true);
  if (show) {
    try {
      assistantState.status = await getJson("/api/assistant/status");
    } catch {
      /* keep the last status; the chat still works in guide mode */
    }
    renderAssistant();
  }
}

async function askAssistant(text) {
  const question = String(text || "").trim();
  if (!question || assistantState.busy) return;
  assistantState.messages.push({ role: "user", text: question });
  assistantState.busy = true;
  renderAssistant();
  try {
    const response = await fetch("/api/assistant/chat", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        tab: state.activeTab,
        messages: assistantState.messages.slice(-20).map((m) => ({ role: m.role, text: m.text })),
      }),
    });
    const payload = await response.json();
    if (!response.ok) throw new Error(payload.detail || `HTTP ${response.status}`);
    // A note when the guide answered, or another AI because the first could not.
    assistantState.messages.push({ role: "assistant", text: payload.reply, note: payload.note || null });
  } catch (error) {
    assistantState.messages.push({ role: "assistant", text: `Sorry - I could not answer: ${error.message}` });
  } finally {
    assistantState.busy = false;
    renderAssistant();
  }
}

/* The assistant lives in the logo: double-click it (double-tap on a phone),
 * or focus it and press Enter. A phone may report a double-tap both as two
 * taps and as a double-click, so a second toggle right after the first is
 * ignored rather than closing what just opened. */
let lastAssistantToggle = 0;

function assistantFromLogo(event) {
  if (event) event.preventDefault();
  const now = Date.now();
  if (now - lastAssistantToggle < 500) return;
  lastAssistantToggle = now;
  toggleAssistant();
}

async function initAssistant() {
  const mark = document.getElementById("brand-mark");
  if (!mark) return;
  try {
    assistantState.status = await getJson("/api/assistant/status");
  } catch {
    return;
  }
  if (!assistantState.status.enabled) {
    mark.removeAttribute("role");
    mark.removeAttribute("tabindex");
    mark.removeAttribute("title");
    return;
  }
  mark.classList.add("assistant-ready");
  mark.addEventListener("dblclick", assistantFromLogo);
  let lastTap = 0;
  mark.addEventListener("pointerup", (event) => {
    if (event.pointerType === "mouse") return;
    const now = Date.now();
    if (now - lastTap < 350) {
      lastTap = 0;
      assistantFromLogo(event);
    } else {
      lastTap = now;
    }
  });
  mark.addEventListener("keydown", (event) => {
    if (event.key === "Enter" || event.key === " ") assistantFromLogo(event);
  });
  showBrandHint();
}

/* A new place for the assistant needs saying once or twice: a small note
 * under the logo, shown on the first few visits until the assistant is used. */
const BRAND_HINT_KEY = "si-assistant-hint";

function showBrandHint() {
  let seen = 0;
  try {
    seen = Number(localStorage.getItem(BRAND_HINT_KEY) || 0);
  } catch {
    /* no storage: show it this time */
  }
  if (seen >= 3) return;
  try {
    localStorage.setItem(BRAND_HINT_KEY, String(seen + 1));
  } catch {
    /* ignore */
  }
  const hint = document.getElementById("brand-hint");
  if (!hint) return;
  hint.hidden = false;
  hint.onclick = () => hideBrandHint(false);
  setTimeout(() => hideBrandHint(false), 8000);
}

function hideBrandHint(used) {
  const hint = document.getElementById("brand-hint");
  if (hint) hint.hidden = true;
  if (used) {
    try {
      localStorage.setItem(BRAND_HINT_KEY, "99");
    } catch {
      /* ignore */
    }
  }
}

/* --- your account --------------------------------------------------------- */

async function initAccount() {
  try {
    state.me = await getJson("/api/me");
  } catch {
    return;
  }
  const box = document.getElementById("account");
  const button = document.getElementById("account-btn");
  const menu = document.getElementById("account-menu");
  if (!box || !button || !menu) return;
  document.getElementById("account-name").textContent = state.me.username;
  button.title = state.me.is_admin ? "Master account" : "Your account";
  box.hidden = false;

  const close = () => {
    menu.hidden = true;
    button.setAttribute("aria-expanded", "false");
  };
  const item = (text, onclick, cls) => el("button", {
    class: `account-item${cls ? ` ${cls}` : ""}`, type: "button", role: "menuitem", text,
    onclick: () => {
      close();
      onclick();
    },
  });
  menu.replaceChildren(...[
    el("div", { class: "account-who" }, [
      el("div", { class: "hint", text: "Signed in as" }),
      el("div", { class: "account-user", text: state.me.username }),
      el("div", {
        class: "hint",
        text: state.me.is_admin
          ? (state.me.local ? "Master account - on this PC, no sign-in needed" : "Master account")
          : "Your Hot Stocks are private to you",
      }),
    ]),
    item("Telegram alerts", openTelegramDialog),
    state.me.is_admin ? item("Accounts", () => selectTab("accounts", { userChose: true })) : null,
    state.me.can_change_password ? item("Change password", openPasswordDialog) : null,
    state.me.can_sign_out ? item("Sign out", () => { window.location.href = "/logout"; }, "danger") : null,
  ].filter(Boolean));
  button.addEventListener("click", (event) => {
    event.stopPropagation();
    menu.hidden = !menu.hidden;
    button.setAttribute("aria-expanded", String(!menu.hidden));
  });
  document.addEventListener("click", (event) => {
    if (!box.contains(event.target)) close();
  });
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape") close();
  });
}

function openPasswordDialog() {
  const message = el("p", { class: "hint" });
  const field = (name, label) => el("label", { class: "dialog-field" }, [
    el("span", { text: label }),
    el("input", { name, type: "password", required: "required", autocomplete: name === "current" ? "current-password" : "new-password" }),
  ]);
  const dialog = el("dialog", { class: "dialog" });
  const form = el("form", {
    onsubmit: async (event) => {
      event.preventDefault();
      const data = new FormData(form);
      if (data.get("new") !== data.get("confirm")) {
        message.className = "warn-line";
        message.textContent = "The two new passwords are not the same.";
        return;
      }
      try {
        const response = await fetch("/api/me/password", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ current: data.get("current"), new: data.get("new") }),
        });
        const payload = await response.json();
        if (!response.ok) throw new Error(payload.detail || `HTTP ${response.status}`);
        message.className = "info-line";
        message.textContent = "Password changed. Sign in again with the new one…";
        setTimeout(() => { window.location.href = "/login"; }, 1500);
      } catch (error) {
        message.className = "warn-line";
        message.textContent = error.message;
      }
    },
  }, [
    el("h3", { text: "Change password" }),
    field("current", "Current password"),
    field("new", "New password"),
    field("confirm", "New password again"),
    message,
    el("div", { class: "row-actions" }, [
      el("button", { class: "btn primary", type: "submit", text: "Change password" }),
      el("button", { class: "btn", type: "button", text: "Cancel", onclick: () => dialog.close() }),
    ]),
  ]);
  dialog.append(form);
  dialog.addEventListener("close", () => dialog.remove());
  document.body.append(dialog);
  dialog.showModal();
}

/* --- Telegram alerts -------------------------------------------------------- */

/* Your Telegram connection, fetched at most once a minute for the Hot Stocks
 * banner; the dialog always asks afresh. */
async function telegramStatus(force) {
  const cached = state.telegram;
  if (!force && cached && Date.now() - cached.at < 60000) return cached.data;
  try {
    const data = await getJson("/api/me/telegram");
    state.telegram = { at: Date.now(), data };
    return data;
  } catch {
    return null;
  }
}

function telegramBanner(telegram) {
  if (!telegram || !telegram.available) return null;
  const link = telegram.link;
  const open = el("button", { class: "btn-small", type: "button", onclick: openTelegramDialog });
  if (!link) {
    open.textContent = "Connect Telegram";
    return el("p", { class: "info-line telegram-banner" }, [
      el("span", { text: "📲 Get a Telegram message when news or a filing arrives for these stocks." }), open,
    ]);
  }
  if (link.paused) {
    open.textContent = "Turn back on";
    return el("p", { class: "warn-line telegram-banner" }, [
      el("span", { text: `Telegram alerts are paused${link.last_error ? ` - ${link.last_error}` : ""}.` }), open,
    ]);
  }
  open.textContent = "Settings";
  return el("p", { class: "hint telegram-banner" }, [
    el("span", { text: `📲 Telegram alerts on - sent to ${link.chat_name || "your chat"}.` }), open,
  ]);
}

async function telegramPost(path, body, method = "POST") {
  const response = await fetch(path, {
    method,
    headers: { "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  const payload = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(payload.detail || `HTTP ${response.status}`);
  return payload;
}

function openTelegramDialog() {
  const dialog = el("dialog", { class: "dialog telegram-dialog" });
  const content = el("div");
  dialog.append(content);
  let watcher = null;
  dialog.addEventListener("close", () => {
    if (watcher) clearInterval(watcher);
    dialog.remove();
    state.telegram = null;
    if (state.activeTab === "hot_stocks") renderHotStocksSection().catch(() => {});
  });
  document.body.append(dialog);
  dialog.showModal();

  const close = el("button", { class: "btn", type: "button", text: "Close", onclick: () => dialog.close() });
  const note = (cls, text) => el("p", { class: cls, text });

  const draw = async () => {
    let status;
    try {
      status = await telegramStatus(true);
    } catch {
      status = null;
    }
    if (!status) {
      content.replaceChildren(el("h3", { text: "Telegram alerts" }), note("warn-line", "Could not load your Telegram settings."), close);
      return;
    }
    const head = el("h3", { text: "Telegram alerts" });
    if (!status.available) {
      content.replaceChildren(head, note("hint",
        "Telegram alerts are not switched on for this dashboard yet - its owner needs to add a Telegram bot to the server's settings."), close);
      return;
    }
    const serviceWarning = status.service_running ? null : note("warn-line",
      "The alert service is not running on this copy of the dashboard, so nothing will be sent from here. " +
      "Alerts are sent by the server." + (status.service_error ? ` (${status.service_error})` : ""));

    if (!status.link) {
      const result = el("div");
      const connect = el("button", {
        class: "btn primary", type: "button", text: "Connect Telegram",
        onclick: async () => {
          connect.disabled = true;
          if (watcher) clearInterval(watcher);
          try {
            const made = await telegramPost("/api/me/telegram/connect");
            // A fresh link replaces the last one; the old one stops working.
            connect.textContent = "Make a new link";
            connect.disabled = false;
            result.replaceChildren(
              el("a", { class: "btn primary telegram-open", href: made.url, target: "_blank", rel: "noopener", text: `Open @${made.bot_username} in Telegram` }),
              note("hint", `Then press Start in Telegram. This link works once and for ${status.link_minutes} minutes. ` +
                "This window notices by itself when you are connected."),
            );
            // Watch for the bot to confirm the connection.
            watcher = setInterval(async () => {
              const now = await telegramStatus(true);
              if (now && now.link) {
                clearInterval(watcher);
                watcher = null;
                draw();
              }
            }, 3000);
          } catch (error) {
            result.replaceChildren(note("warn-line", error.message));
            connect.disabled = false;
          }
        },
      });
      content.replaceChildren(
        head,
        note("hint", `Get a message in Telegram when news or a filing arrives for your Hot Stocks ` +
          `(${status.hot_stocks} now). Only your own stocks - nobody else's list is ever sent to you, or yours to them.`),
        serviceWarning,
        el("div", { class: "row-actions" }, [connect, close]),
        result,
      );
      return;
    }

    const link = status.link;
    const toggle = (key, label, hint) => {
      const box = el("input", { type: "checkbox", checked: link[key] ? "checked" : null });
      box.addEventListener("change", async () => {
        box.disabled = true;
        try {
          await telegramPost("/api/me/telegram/preferences", { [key]: box.checked });
        } catch (error) {
          box.checked = !box.checked;
          window.alert(error.message);
        } finally {
          box.disabled = false;
        }
      });
      return el("label", { class: "check-row" }, [box, el("span", {}, [el("strong", { text: label }), hint ? el("small", { text: hint }) : null])]);
    };
    const message = el("p", { class: "hint" });
    content.replaceChildren(
      head,
      note(link.paused ? "warn-line" : "info-line",
        link.paused
          ? `Paused${link.last_error ? ` - ${link.last_error}` : ""}. Untick "Pause all alerts" to turn them back on.`
          : `Connected to ${link.chat_name || "your chat"} since ${ist(link.linked_at, true)}.`),
      serviceWarning,
      note("hint", `Alerts cover your ${status.hot_stocks} Hot Stock${status.hot_stocks === 1 ? "" : "s"}, ` +
        "about a minute after something new arrives. Routine compliance filings are left out. " +
        "Price alerts you set (Hot Stocks → Price alerts) come here too; pausing pauses them as well."),
      toggle("send_confirmed", "Official filings and confirmations", "CONFIRMED and DENIED - from NSE, BSE, SEBI, RBI or the company"),
      toggle("send_reported", "News reports", "REPORTED - credible outlets, not yet confirmed officially"),
      toggle("send_unconfirmed", "Unconfirmed items and rumours", "Sent in their own message, clearly marked as not verified"),
      toggle("paused", "Pause all alerts"),
      message,
      el("div", { class: "row-actions" }, [
        el("button", { class: "btn", type: "button", text: "Send a test message", onclick: async () => {
          try {
            await telegramPost("/api/me/telegram/test");
            message.className = "info-line";
            message.textContent = "Sent - check Telegram.";
          } catch (error) {
            message.className = "warn-line";
            message.textContent = error.message;
          }
        } }),
        el("button", { class: "btn", type: "button", text: "Disconnect", onclick: async () => {
          if (!window.confirm("Stop Telegram alerts and disconnect this chat?")) return;
          await telegramPost("/api/me/telegram", undefined, "DELETE").catch(() => {});
          draw();
        } }),
        close,
      ]),
      note("hint", "In Telegram: /stop pauses alerts, /link gives the current dashboard link, /alerts lists your price alerts, /status shows what is connected."),
    );
  };
  content.replaceChildren(el("h3", { text: "Telegram alerts" }), el("span", { class: "skeleton" }));
  draw();
}

/* --- accounts (master account only) --------------------------------------- */

async function renderAccountsSection() {
  const body = document.getElementById("body-accounts");
  if (!body) return;
  const data = await getJson("/api/admin/users");
  const s = data.summary || {};
  const rows = (data.users || []).map((user) => [
    el("td", {}, [
      el("strong", { text: user.username }),
      user.is_admin ? " " : null,
      user.is_admin ? el("span", { class: "tag", text: "master - you" }) : null,
    ]),
    cell(user.created_at ? ist(user.created_at, true) : "—"),
    el("td", {}, [
      el("div", { text: user.last_login_at ? ist(user.last_login_at, true) : "never" }),
      user.last_login_at ? el("div", { class: "hint small", text: ago(user.last_login_at) }) : null,
    ]),
    cell(user.hot_stocks ?? 0, "num"),
    el("td", {}, el("span", {
      class: `tag ${user.blocked ? "unavailable" : "available"}`,
      text: user.is_admin ? "owner" : user.blocked ? "blocked" : "active",
    })),
    el("td", {}, user.is_admin ? el("span", { class: "hint", text: "change with run.py --set-password" }) : el("div", { class: "row-actions" }, [
      el("button", { class: "btn-small", type: "button", text: "Reset password",
        onclick: (event) => toggleResetRow(event.currentTarget.closest("tr"), user) }),
      el("button", { class: "btn-small", type: "button", text: user.blocked ? "Unblock" : "Block",
        onclick: () => setBlocked(user, !user.blocked) }),
    ])),
  ]);
  commit(body, [
    statGridOf([
      ["Accounts", s.total ?? 0],
      ["New today", s.new_24h ?? 0, { tone: "up" }],
      ["New this week", s.new_7d ?? 0, { tone: "up" }],
      ["Signed in this week", s.active_7d ?? 0],
      ["Blocked", s.blocked ?? 0, { tone: s.blocked ? "warn" : "muted" }],
      ["Limit", data.limit ?? "—", { tone: "muted" }],
    ]),
    el("p", {
      class: data.signup_open ? "hint" : "warn-line",
      text: data.signup_open
        ? "Anyone with the link can create an account from the sign-in page. Turn that off with " +
          "accounts.allow_signup: false in config.yaml."
        : "Sign-ups are closed (accounts.allow_signup: false). Only existing accounts can sign in.",
    }),
    el("div", { class: "table-wrap" }, el("table", {},
      table(["Username", "Joined (IST)", "Last sign-in", "Hot Stocks", "Status", ""], rows, "No accounts yet."))),
    el("p", {
      class: "hint",
      text: "Nobody has an email address here, so a forgotten password can only be reset by you: set a new " +
        "one and give it to them. Resetting or blocking signs that person out everywhere.",
    }),
  ], [data]);
}

function toggleResetRow(row, user) {
  if (!row) return;
  const next = row.nextElementSibling;
  if (next && next.classList.contains("detail-row")) {
    next.remove();
    return;
  }
  const minimum = 8;
  const input = el("input", { class: "text-input", type: "text", placeholder: `New password for ${user.username}`, minlength: String(minimum), autocomplete: "off" });
  const message = el("span", { class: "hint" });
  const form = el("form", {
    class: "row-actions",
    onsubmit: async (event) => {
      event.preventDefault();
      try {
        const response = await fetch(`/api/admin/users/${user.id}/password`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ password: input.value }),
        });
        const payload = await response.json();
        if (!response.ok) throw new Error(payload.detail || `HTTP ${response.status}`);
        message.className = "info-line";
        message.textContent = `Done - give ${user.username} the new password. They have been signed out.`;
        input.value = "";
      } catch (error) {
        message.className = "warn-line";
        message.textContent = error.message;
      }
    },
  }, [input, el("button", { class: "btn primary", type: "submit", text: "Set password" }), message]);
  row.after(el("tr", { class: "detail-row" }, el("td", { colspan: String(row.children.length) }, form)));
  input.focus();
}

async function setBlocked(user, blocked) {
  const question = blocked
    ? `Block ${user.username}? They are signed out and cannot sign in until you unblock them.`
    : `Unblock ${user.username}? They can sign in again with their password.`;
  if (!window.confirm(question)) return;
  const response = await fetch(`/api/admin/users/${user.id}/block`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ blocked }),
  });
  if (!response.ok) {
    const payload = await response.json().catch(() => ({}));
    window.alert(payload.detail || `Could not change it: HTTP ${response.status}`);
  }
  await renderAccountsSection();
}

/* --- system tab --------------------------------------------------------- */

/* Sources, jobs, the window and local AI: fetched only while the tab is open. */
async function renderSystemTab() {
  const [system, sources, jobs, health] = await Promise.all([
    getJson("/api/system"),
    getJson("/api/sources"),
    getJson("/api/jobs"),
    getJson("/api/health"),
  ]);
  renderSystem(system, health);
  renderSources(sources);
  renderJobs(jobs);
  await renderLocalAi();
  await renderWindow(document.getElementById("window-date").value);
  applyClientFilter("system");
}

/* --- which sections have a renderer ------------------------------------ */

const SECTION_RENDERERS = {
  market: renderMarketSection,
  system: renderSystemTab,
  premarket: renderPremarketSection,
  live: renderLiveSection,
  movers: renderMoversSection,
  investigation: renderInvestigationSection,
  news: renderNewsSection,
  nifty500: renderNifty500Section,
  global: renderGlobalSection,
  commodities: renderCommoditiesSection,
  backtest: renderBacktestSection,
  stock_analysis: renderStockAnalysisSection,
  etfs: renderEtfSection,
  announcements: renderAnnouncementsSection,
  rumours: renderRumoursSection,
  hot_stocks: renderHotStocksSection,
  accounts: renderAccountsSection,
  corporate_actions: renderCorporateActionsSection,
  business_events: renderBusinessEventsSection,
  history: renderHistorySection,
};

/* --- system panel ------------------------------------------------------ */

function renderSystem(system, health) {
  const grid = document.getElementById("system-grid");
  const counts = system.database.row_counts || {};
  const cells = [
    ["Database", `${system.database.backend} v${system.database.schema_version}`],
    ["Tables", system.database.tables.length],
    ["DB size", system.database.size_bytes >= 1048576
      ? `${(system.database.size_bytes / 1048576).toFixed(1)} MB`
      : `${(system.database.size_bytes / 1024).toFixed(0)} KB`],
    ["Uptime", `${Math.round(system.app.uptime_seconds / 60)} min`],
    ["Timezone", system.app.timezone],
    ["Sources", counts.sources ?? "—"],
    ["Articles", counts.articles ?? "—"],
    ["Events", counts.events ?? "—"],
    ["Watchlist", counts.watchlist ?? "—"],
    ["Handlers live", (system.handlers.implemented || []).length],
    ["Handlers pending", Object.keys(system.handlers.pending || {}).length],
    ["Market data", system.market_data.status],
    ["Last heartbeat", ago(system.last_heartbeat_at)],
    ["Collector mode", system.app.collector_mode ? "yes" : "no"],
  ];
  grid.replaceChildren(
    ...cells.map(([label, value]) =>
      el("div", { class: "cell" }, [el("div", { class: "label", text: label }), el("div", { class: "value", text: String(value) })])
    )
  );
}

function renderSources(payload) {
  const rows = payload.sources.map((source) => [
    cell(source.name, "mono"),
    cell(source.group),
    cell(source.tier),
    cell(source.backfill_capability, "mono"),
    tagCell(source.health, source.health),
    el("td", {}, el("span", { class: `tag ${source.adapter_implemented ? "scheduled" : "pending"}`, text: source.adapter_implemented ? "implemented" : `pending (${source.pending_adapter})` })),
    cell(source.verified ? "yes" : "no"),
    cell(ago(source.last_success_at)),
    cell(source.last_error ? String(source.last_error).slice(0, 120) : null),
  ]);
  const node = document.getElementById("sources-table");
  node.replaceChildren(
    table(
      ["Source", "Group", "Tier", "Backfill", "Health", "Adapter", "Verified", "Last success", "Last error"],
      rows,
      "No sources configured. Add them in config/sources.yaml."
    )
  );
}

function renderJobs(payload) {
  const jobs = payload.scheduler.jobs || [];
  const rows = jobs.map((job) => [
    cell(job.name, "mono"),
    cell(job.handler, "mono"),
    cell(job.trigger),
    tagCell(job.state, job.state),
    cell(job.pending_phase),
    cell([job.trading_days_only ? "trading days" : null, job.market_hours_only ? "market hours" : null].filter(Boolean).join(", ") || "always"),
    cell(job.next_run_ist),
    job.last_run ? tagCell(job.last_run.status, job.last_run.status === "success" ? "available" : job.last_run.status === "failed" ? "unavailable" : "unknown") : cell(null),
    cell(job.last_run ? ago(job.last_run.started_at) : null),
  ]);
  document.getElementById("jobs-table").replaceChildren(
    table(
      ["Job", "Handler", "Trigger", "State", "Arrives in", "Gating", "Next run", "Last run", "When"],
      rows,
      "No jobs configured."
    )
  );
}

async function renderWindow(dateValue) {
  const query = dateValue ? `?date=${encodeURIComponent(dateValue)}` : "";
  const block = document.getElementById("window-block");
  const coverageNode = document.getElementById("coverage-table");
  try {
    const payload = await getJson(`/api/calendar/premarket-window${query}`);
    const lines = [payload.block];
    lines.push("");
    lines.push(`Trading date:          ${payload.trading_date} (${payload.current_session})`);
    lines.push(`Previous trading day:  ${payload.previous_trading_date}`);
    lines.push(`Duration:              ${payload.duration_hours} hours`);
    lines.push(`Spans weekend:         ${payload.spans_weekend ? "yes" : "no"}`);
    lines.push(`Spans holiday:         ${payload.spans_holiday ? "yes" : "no"}`);
    lines.push(`Long weekend:          ${payload.is_long_weekend ? "yes" : "no"}`);
    block.textContent = lines.join("\n");

    const rows = (payload.coverage || []).map((row) => [
      cell(row.source, "mono"),
      cell(row.backfill_capability, "mono"),
      cell(row.covered_from ? ist(row.covered_from, true) : null),
      cell(row.covered_to ? ist(row.covered_to, true) : null),
      el("td", {}, el("span", { class: `tag ${row.complete ? "complete" : "gap"}`, text: row.complete ? "complete" : "GAP" })),
      cell(row.gap_reason),
      cell(row.item_count, "num"),
    ]);
    coverageNode.replaceChildren(
      table(
        ["Source", "Backfill", "Covered from", "Covered to", "Status", "Detail", "Items"],
        rows,
        payload.coverage_note || "No coverage recorded for this window yet."
      )
    );
  } catch (error) {
    block.textContent = `Could not build the window: ${error.message}`;
    coverageNode.replaceChildren();
  }
}

/* --- refresh loop ------------------------------------------------------ */

async function refresh() {
  const button = document.getElementById("refresh-btn");
  if (button) button.classList.add("loading");
  try {
    const [health, sections] = await Promise.all([
      getJson("/api/health"),
      getJson("/api/sections"),
    ]);
    renderHeader(health);
    renderWarnings(health.warnings);
    // Re-renders only the tab on screen - including System, whose sources,
    // jobs and window are fetched only while it is open.
    renderTabs(sections);
    renderTicker();
  } catch (error) {
    renderWarnings([`Dashboard could not load: ${error.message}`]);
  } finally {
    if (button) setTimeout(() => button.classList.remove("loading"), 400);
  }
}

/* The tabs that show live prices: while Upstox's live feed is up they refresh every few seconds
 * (dashboard.live_refresh_seconds) - only that tab and the ticker, not the whole page. */
function liveTabOpen() {
  if (state.activeTab === "live" || state.activeTab === "commodities") return true;
  return state.activeTab === "market" && ["gainers", "watchlist", "global"].includes(state.marketView);
}

function scheduleLiveRefresh() {
  if (state.liveTimer) clearInterval(state.liveTimer);
  state.liveTimer = null;
  if (state.liveRefreshSeconds > 0) {
    state.liveTimer = setInterval(() => {
      if (document.hidden || !liveTabOpen()) return;
      const renderer = SECTION_RENDERERS[state.activeTab];
      if (renderer) renderer().catch(() => {});
      renderTicker();
    }, state.liveRefreshSeconds * 1000);
  }
}

/* Back from a background tab: Chrome may have let go of the page's drawn layers (it then showed only
 * the background colour). Changing the page's opacity for a frame makes it draw every layer again. */
function redrawPage() {
  const root = document.documentElement;
  root.classList.add("repaint");
  const done = () => root.classList.remove("repaint");
  requestAnimationFrame(() => requestAnimationFrame(done));
  setTimeout(done, 300);          // a throttled tab may draw its next frame late
}

function scheduleRefresh() {
  if (state.timer) clearInterval(state.timer);
  if (state.refreshSeconds > 0) {
    // Nothing is fetched while the page is in a background tab.
    state.timer = setInterval(() => {
      if (!document.hidden) refresh();
    }, state.refreshSeconds * 1000);
  }
}

document.addEventListener("DOMContentLoaded", async () => {
  initTheme();
  initSearch();
  initAssistant();
  await initAccount();
  document.getElementById("refresh-btn").addEventListener("click", () => {
    loadOverview(true).catch(() => {});
    refresh();
  });
  document.getElementById("window-btn").addEventListener("click", () => renderWindow(document.getElementById("window-date").value));
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) {
      redrawPage();
      refresh();
    }
  });
  // Restored from the back/forward cache, or a frozen tab woken: drawn again too.
  window.addEventListener("pageshow", (event) => { if (event.persisted) { redrawPage(); refresh(); } });
  document.addEventListener("resume", redrawPage);
  await refresh();
  scheduleRefresh();
});
