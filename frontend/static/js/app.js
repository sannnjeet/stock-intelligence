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
};

/* --- helpers ------------------------------------------------------------ */

async function getJson(path) {
  const response = await fetch(path, { headers: { Accept: "application/json" } });
  if (!response.ok) {
    throw new Error(`${path} -> HTTP ${response.status}`);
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
  const head = el("thead", {}, el("tr", {}, headers.map((h) => el("th", { text: h }))));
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

/* --- header ------------------------------------------------------------- */

function renderHeader(health) {
  document.getElementById("clock").textContent = health.now_ist;

  const phasePill = document.getElementById("phase-pill");
  phasePill.textContent = `Phase ${health.phase}`;
  phasePill.className = "pill";

  const marketPill = document.getElementById("market-pill");
  const open = health.scheduler_running;
  marketPill.textContent = open ? "scheduler running" : "scheduler stopped";
  marketPill.className = `pill ${open ? "ok" : "warn"}`;

  // Only a device that had to sign in has anything to log out of.
  const logout = document.getElementById("logout-link");
  if (logout) logout.hidden = !(health.access && health.access.local === false);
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

  /* Config that is read and then ignored is worse than no config: it tells
   * the user they turned a panel off while it stays on screen. These three
   * flags had never been acted on. */
  state.separateRumourSection = payload.separate_rumour_section !== false;
  applyPanelFlags(payload);

  /* Rebuild only when what the tabs are made of has changed. Rebuilding on
   * every refresh wiped whatever the user was typing into a panel. */
  const signature = JSON.stringify([
    payload.sections.map((s) => [s.id, s.available, s.title]),
    state.separateRumourSection,
  ]);
  if (signature === state.tabSignature && document.querySelector("[data-panel]")) {
    selectTab(state.activeTab);
    return;
  }
  state.tabSignature = signature;

  const tabs = document.getElementById("tabs");
  const panels = document.getElementById("panels");
  tabs.replaceChildren();
  panels.replaceChildren();

  if (!state.activeTab) {
    state.activeTab = payload.default_tab || payload.sections[0]?.id;
  }
  // A tab the config just removed would otherwise leave every panel hidden.
  if (state.activeTab === "rumours" && !state.separateRumourSection) {
    state.activeTab = payload.default_tab === "rumours"
      ? payload.sections[0]?.id
      : payload.default_tab || payload.sections[0]?.id;
  }

  for (const section of payload.sections) {
    /* separate_rumour_section: false means "do not give rumours their own
     * tab". It does not, and cannot, mean "mix them into the confirmed
     * lists" - the spec forbids that outright - so they are rendered inside
     * the News Feed tab under their own heading instead. */
    if (section.id === "rumours" && !state.separateRumourSection) continue;

    const tab = el("button", { class: "tab", type: "button", "data-tab": section.id, onclick: () => selectTab(section.id) }, [
      section.title,
      section.available ? null : el("span", { class: "phase-tag", text: `P${section.phase}` }),
    ]);
    tabs.append(tab);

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

    const panel = el("section", { class: "panel", "data-panel": section.id, hidden: "hidden" }, [
      el("h2", { text: section.title }),
      el("p", { class: "hint", text: section.description }),
      body,
    ]);
    panels.append(panel);
  }
  selectTab(state.activeTab);
}

/* The two system-panel flags. Hidden rather than skipped on render, so
 * turning one back on does not need a reload. */
function applyPanelFlags(payload) {
  const coverage = document.getElementById("coverage-wrap");
  if (coverage) coverage.hidden = payload.show_coverage_panel === false;
  const sources = document.getElementById("sources-wrap");
  if (sources) sources.hidden = payload.show_source_status_panel === false;
}

function selectTab(id) {
  state.activeTab = id;
  for (const tab of document.querySelectorAll(".tab")) {
    tab.classList.toggle("active", tab.dataset.tab === id);
    // On a phone the tabs are one sideways-scrolling row; keep the chosen one in view.
    if (tab.dataset.tab === id && tab.scrollIntoView) {
      tab.scrollIntoView({ block: "nearest", inline: "nearest" });
    }
  }
  for (const panel of document.querySelectorAll("[data-panel]")) {
    panel.hidden = panel.dataset.panel !== id;
  }
  const renderer = SECTION_RENDERERS[id];
  if (renderer) {
    renderer().catch((error) => {
      const body = document.getElementById(`body-${id}`);
      if (body) {
        body.replaceChildren(el("p", { class: "hint", text: `Could not load: ${error.message}` }));
      }
    });
  }
}

/* --- news feed (Phase 2) ----------------------------------------------- */

async function renderNewsSection() {
  const body = document.getElementById("body-news");
  if (!body) return;
  await refreshWatchedSymbols();

  const [events, articles, undated] = await Promise.all([
    getJson("/api/events?limit=60"),
    getJson("/api/articles?limit=60"),
    getJson("/api/articles/undated?limit=10"),
  ]);

  const stats = articles.stats || {};
  const eventStats = events.stats || {};
  const statGrid = el("div", { class: "grid" },
    [
      ["Articles stored", stats.total ?? 0],
      ["Relevant", stats.relevant ?? 0],
      ["Filtered out", stats.filtered_out ?? 0],
      ["No published time", stats.undated ?? 0],
      ["Events", eventStats.total ?? 0],
      ["Multi-source events", eventStats.multi_source ?? 0],
      ["Confirmed", eventStats.confirmed ?? 0],
      ["Reported", eventStats.reported ?? 0],
      ["Unconfirmed", eventStats.unconfirmed ?? 0],
      ["Rumour", eventStats.rumour ?? 0],
      ["Denied", eventStats.denied ?? 0],
    ].map(([label, value]) =>
      el("div", { class: "cell" }, [
        el("div", { class: "label", text: label }),
        el("div", { class: "value", text: String(value) }),
      ])
    )
  );

  const eventTable = el("div", { class: "table-wrap" }, el("table", {},
    table(
      ["Time (IST)", "Status", "Sentiment", "Event type", "Symbol", "Headline", "Value", "Sources", ""],
      (events.events || []).map((event) => [
        cell(event.at_display),
        el("td", {}, el("span", { class: `tag status-${event.status}`, text: event.status })),
        cell(event.sentiment),
        cell(event.event_type),
        // "not identified" rather than blank: an event whose subject the
        // entity layer could not settle is a different thing from one with
        // no subject.
        cell(event.nse_symbol || (event.company_name ? event.company_name : "not identified"),
             event.nse_symbol ? "mono" : "hint"),
        headlineCell(event.headline, event.ai),
        cell(event.financial_value_text),
        cell(event.source_count, "num"),
        hotStockCell(event.nse_symbol, event.isin),
      ]),
      "No events yet. Run: python run.py --collect"
    )
  ));

  const articleTable = el("div", { class: "table-wrap" }, el("table", {},
    table(
      ["Time (IST)", "Source", "Status", "Sentiment", "Event type", "Headline"],
      (articles.articles || []).map((article) => [
        cell(article.at_display),
        cell(article.source, "mono"),
        el("td", {}, el("span", { class: `tag status-${article.status}`, text: article.status })),
        cell(article.sentiment),
        cell(article.event_type),
        article.url
          ? el("td", {}, el("a", { href: article.url, target: "_blank", rel: "noopener", text: article.headline }))
          : cell(article.headline),
      ]),
      "No articles yet."
    )
  ));

  const children = [
    statGrid,
    el("h3", { text: "Events (deduplicated across sources)" }),
    el("p", { class: "hint", text: "One row per real-world event. Every source that carried it is kept; nothing is deleted." }),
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

  body.replaceChildren(...children);

  if (!state.separateRumourSection) {
    await renderRumoursInto(document.getElementById("news-rumours"));
  }
}

/* The rumour table, rendered into whichever container is passed. Used by the
 * Rumours tab and, when that tab is switched off, by the News Feed tab. */
async function renderRumoursInto(target) {
  if (!target) return;
  const payload = await getJson("/api/rumours?limit=80");
  target.replaceChildren(
    el("p", { class: "warn-line", text: payload.note }),
    el("p", {
      class: "hint",
      text:
        `Statuses included: ${(payload.statuses_included || []).join(", ")}. ` +
        "Confirmed items are in Official Announcements and the News Feed, never here.",
    }),
    el("div", { class: "table-wrap" }, el("table", {},
      table(
        ["Event time (IST)", "Status", "Event type", "Sentiment", "Symbol", "Headline", "Sources", "Official", ""],
        (payload.events || []).map((row) => [
          cell(ist(row.event_at, true)),
          el("td", {}, el("span", { class: `tag status-${row.status}`, text: row.status })),
          cell(row.event_type),
          cell(row.sentiment),
          cell(row.nse_symbol || (row.company_name || "not identified"),
               row.nse_symbol ? "mono" : "hint"),
          cell(row.headline),
          cell(row.source_count, "num"),
          cell(row.official_source_count, "num"),
          hotStockCell(row.nse_symbol, row.isin),
        ]),
        "Nothing unconfirmed right now. No unofficial sources are configured yet, so this reflects news-tier reports only."
      )
    ))
  );
}

/* --- official announcements (Phase 3) ---------------------------------- */

async function renderAnnouncementsSection() {
  const body = document.getElementById("body-announcements");
  if (!body) return;
  await refreshWatchedSymbols();

  const [filings, clarifications, lag, actions] = await Promise.all([
    getJson("/api/announcements?limit=80"),
    getJson("/api/announcements/clarifications?limit=25"),
    getJson("/api/announcements/dissemination-lag?limit=25"),
    getJson("/api/corporate-actions?limit=40"),
  ]);

  const stats = filings.stats || {};
  const statGrid = el("div", { class: "grid" },
    [
      ["Filings stored", stats.total ?? 0],
      ["NSE", stats.nse ?? 0],
      ["BSE", stats.bse ?? 0],
      ["SEBI", stats.sebi ?? 0],
      ["RBI", stats.rbi ?? 0],
      ["Clarifications", stats.clarifications ?? 0],
      ["Both exchange times", stats.with_both_times ?? 0],
      ["With attachment", stats.with_attachment ?? 0],
      ["Corporate actions", (actions.stats || {}).total ?? 0],
    ].map(([label, value]) =>
      el("div", { class: "cell" }, [
        el("div", { class: "label", text: label }),
        el("div", { class: "value", text: String(value) }),
      ])
    )
  );

  const filingTable = el("div", { class: "table-wrap" }, el("table", {},
    table(
      ["Disseminated (IST)", "Exchange", "Company", "Symbol", "Category", "Subject", "Lag", ""],
      (filings.announcements || []).map((row) => [
        cell(row.filed_at_display),
        cell(row.exchange, "mono"),
        cell(row.company_name),
        cell(row.symbol, "mono"),
        cell(row.category),
        row.attachment_url
          ? el("td", {}, el("a", { href: row.attachment_url, target: "_blank", rel: "noopener", text: row.subject }))
          : cell(row.subject),
        cell(row.dissemination_lag_seconds ? `+${row.dissemination_lag_seconds}s` : "", "num"),
        hotStockCell(row.symbol, row.isin),
      ]),
      "No official filings yet. Run: python run.py --collect"
    )
  ));

  const actionTable = el("div", { class: "table-wrap" }, el("table", {},
    table(
      ["Ex-date", "Type", "Company", "Symbol", "Purpose", "Per share", "Ratio", "Record date", ""],
      (actions.corporate_actions || []).map((row) => [
        cell(row.ex_date),
        el("td", {}, el("span", { class: "tag", text: row.action_type })),
        cell(row.company_name),
        cell(row.symbol, "mono"),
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

  body.replaceChildren(...children);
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

/* --- hot stocks watchlist (Phase 4) ------------------------------------ */

async function renderHotStocksSection() {
  const body = document.getElementById("body-hot_stocks");
  if (!body) return;
  // Kept across the periodic re-render, so a half-typed symbol survives it.
  const typed = document.getElementById("hot-add-input")?.value || "";
  const hadFocus = document.activeElement?.id === "hot-add-input";

  const payload = await getJson("/api/watchlist");
  const entries = payload.entries || [];

  const children = [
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
    el("p", {
      class: "hint",
      text:
        `${payload.stats.active} watched, ${payload.stats.pinned} pinned. ` +
        "Watched stocks are always monitored and always alerted, whatever their " +
        "importance score. Removing one keeps the row so later research can ask " +
        "how it behaved after being added.",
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
          ["", "Symbol", "Company", "Sector", "ISIN", "Tags", "Note", "Added (IST)", "Price", ""],
          entries.map((entry) => [
            cell(entry.pinned ? "PIN" : "", "num"),
            cell(entry.nse_symbol, "mono"),
            cell(entry.company_name),
            cell(entry.sector),
            cell(entry.isin, "mono"),
            cell((entry.tags || []).join(", ")),
            cell(entry.note),
            cell(ist(entry.added_at, true)),
            // Not a blank cell: a blank one would read as a stock with no price.
            cell(entry.price_status, "hint"),
            el("td", {}, el("button", {
              class: "btn-small",
              type: "button",
              text: "Remove",
              onclick: () => removeHotStock(entry.security_id),
            })),
          ]),
          ""
        )
      ))
    );
  }

  body.replaceChildren(...children);
  const input = document.getElementById("hot-add-input");
  if (input && typed) input.value = typed;
  if (input && hadFocus) input.focus();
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

  const [actions, events] = await Promise.all([
    getJson("/api/corporate-actions?upcoming_only=false&limit=200"),
    getJson("/api/events?category=corporate_action&limit=80"),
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

  const children = [
    el("p", {
      class: "hint",
      text:
        `${actions.stats.total} published schedules. These are dated schedules ` +
        "rather than news, taken from the exchange's own corporate-action feed.",
    }),
  ];

  for (const [label, rows] of groups) {
    if (!rows.length) {
      children.push(
        el("h3", { text: `${label} (0)` }),
        el("p", { class: "hint", text: "None published in the collected set." })
      );
      continue;
    }
    children.push(
      el("h3", { text: `${label} (${rows.length})` }),
      el("div", { class: "table-wrap" }, el("table", {},
        table(
          ["Ex-date", "Record date", "Company", "Symbol", "Per share", "Ratio", "Purpose", "Announced (IST)", ""],
          rows.map((action) => [
            cell(action.ex_date),
            cell(action.record_date),
            cell(action.company_name),
            cell(action.symbol, "mono"),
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
      el("p", { class: "placeholder", text: "No corporate actions collected yet." })
    );
  }

  children.push(
    el("h3", { text: "Corporate-action news and filings" }),
    el("p", {
      class: "hint",
      text: "Events classified as corporate actions, with the security each is about.",
    }),
    el("div", { class: "table-wrap" }, el("table", {},
      table(
        ["Time (IST)", "Status", "Type", "Symbol", "Company", "Headline", "Value", ""],
        (events.events || []).map((event) => [
          cell(event.at_display),
          el("td", {}, el("span", { class: `tag status-${event.status}`, text: event.status })),
          cell(event.event_type),
          cell(event.nse_symbol, "mono"),
          cell(event.company_name || "not identified", event.company_name ? "" : "hint"),
          cell(event.headline),
          cell(event.financial_value_text),
          hotStockCell(event.nse_symbol, event.isin),
        ]),
        "No corporate-action events yet."
      )
    ))
  );

  body.replaceChildren(...children);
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

  const payload = await getJson("/api/events?category=business_event&limit=150");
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
    el("div", { class: "grid" },
      BUSINESS_EVENT_KINDS.map(([label, types]) =>
        el("div", { class: "cell" }, [
          el("div", { class: "label", text: label }),
          el("div", {
            class: "value",
            text: String(types.reduce((total, type) => total + (counts[type] || 0), 0)),
          }),
        ])
      )
    ),
    el("p", {
      class: "hint",
      text:
        `${events.length} business events. Grouped by NSE sector where one is ` +
        "published; NSE states an industry only for index constituents, so the " +
        "rest are grouped as unpublished rather than given a guessed sector.",
    }),
  ];

  for (const key of keys) {
    children.push(
      el("h3", { text: `${key} (${bySector[key].length})` }),
      el("div", { class: "table-wrap" }, el("table", {},
        table(
          ["Time (IST)", "Status", "Type", "Symbol", "Company", "Headline", "Value", "Srcs", ""],
          bySector[key].map((event) => [
            cell(event.at_display),
            el("td", {}, el("span", { class: `tag status-${event.status}`, text: event.status })),
            cell(event.event_type),
            cell(event.nse_symbol, "mono"),
            cell(event.company_name),
            cell(event.headline),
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
      el("p", { class: "placeholder", text: "No business events collected yet." })
    );
  }

  body.replaceChildren(...children);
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
    el("div", { class: "grid" },
      [
        ["Window start", window_.start_display || "—"],
        ["Window end", window_.end_display || "—"],
        ["Events shown", report.event_count ?? 0],
        ["Stocks", report.stock_count ?? 0],
        ["Sectors", report.sector_count ?? 0],
        // Window-wide, so these deliberately exceed "events shown": the
        // compliance filings counted below are in the window but not news.
        ["Confirmed in window", (report.status_counts || {}).CONFIRMED ?? 0],
        ["Reported in window", (report.status_counts || {}).REPORTED ?? 0],
        ["Set aside (compliance)", report.procedural_filings ?? 0],
        ["Coverage", report.complete ? "complete" : "INCOMPLETE"],
      ].map(([label, value]) =>
        el("div", { class: "cell" }, [
          el("div", { class: "label", text: label }),
          el("div", { class: "value", text: String(value) }),
        ])
      )
    )
  );

  // Anything that qualifies the report goes above the news.
  // The report's own notes lead with the coverage sentence, so this is just
  // the heading - repeating the explanation read as two separate warnings.
  if (!report.complete) {
    children.push(el("p", { class: "warn-line", text: "WINDOW INCOMPLETE" }));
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

  body.replaceChildren(...children);
}

/* Display caps. The numbers above the tables are the real totals; these only
 * bound how many rows the page builds at once, and every cap states what it
 * left out. A 1,900-row DOM rebuilt on each auto-refresh locked the page. */
const PREMARKET_MAX_STOCKS = 15;
const PREMARKET_MAX_ITEMS = 2;

function premarketStockTable(stocks, options = {}) {
  const maxStocks = options.maxStocks ?? PREMARKET_MAX_STOCKS;
  const maxItems = options.maxItems ?? PREMARKET_MAX_ITEMS;
  const all = stocks || [];
  const shown = all.slice(0, maxStocks);

  const rows = [];
  let hiddenItems = 0;
  for (const stock of shown) {
    const items = stock.items || [];
    for (const item of items.slice(0, maxItems)) {
      rows.push([
        cell(stock.nse_symbol, "mono"),
        cell((stock.watched ? "📌 " : "") + (stock.company_name || "")),
        headlineCell(item.headline, item.ai),
        cell(item.at_display),
        el("td", {}, el("span", { class: `tag status-${item.status}`, text: item.status })),
        cell(item.sentiment),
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
        el("td", {}, el("span", { class: `tag status-${item.status}`, text: item.status })),
        cell(item.sentiment),
        cell(item.event_type_display),
        headlineCell(item.headline, item.ai),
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
    el("div", { class: "grid" },
      [
        ["Market", payload.market_open ? "OPEN" : "closed"],
        ["Quotes", payload.count],
        ["Provider", (payload.data || {}).active_provider || "—"],
        ["Feed", (payload.data || {}).delayed ? "DELAYED" : "live"],
        ["Not covered", (payload.not_covered || []).length],
      ].map(([label, value]) =>
        el("div", { class: "cell" }, [
          el("div", { class: "label", text: label }),
          el("div", { class: "value", text: String(value) }),
        ])
      )
    )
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
          cell(q.symbol, "mono"),
          cell(q.company_name),
          cell(q.last_price == null ? "" : q.last_price.toFixed(2), "num"),
          cell(pctText(q.change_from_prev_close_pct), "num"),
          cell(pctText(q.change_from_open_pct), "num"),
          cell(q.volume == null ? "" : q.volume.toLocaleString("en-IN"), "num"),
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

  body.replaceChildren(...children);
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
    el("div", { class: "grid" },
      [
        ["Alerts", stats.total ?? 0],
        ["Up", stats.up ?? 0],
        ["Down", stats.down ?? 0],
        ["On watchlist", stats.on_watchlist ?? 0],
        ["Notified", stats.notified ?? 0],
        ["Stocks", stats.securities ?? 0],
      ].map(([label, value]) =>
        el("div", { class: "cell" }, [
          el("div", { class: "label", text: label }),
          el("div", { class: "value", text: String(value) }),
        ])
      )
    )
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
          cell(a.symbol, "mono"),
          cell(a.company_name),
          el("td", {}, el("span", { class: "tag", text: a.trigger_type })),
          cell(a.change_pct == null ? "" : pctText(a.change_pct), "num"),
          cell(pctText(a.change_from_prev_close_pct), "num"),
          cell(pctText(a.change_from_open_pct), "num"),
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

  body.replaceChildren(...children);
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

async function renderInvestigationSection() {
  const body = document.getElementById("body-investigation");
  if (!body) return;

  const payload = await getJson("/api/investigations?limit=60");
  const children = [
    // The disclaimer sits above the findings, not beneath them: every line
    // below describes evidence, and none of it establishes cause.
    el("p", { class: "hint", text: payload.note }),
  ];

  const stats = payload.stats || {};
  children.push(
    el("div", { class: "grid" },
      [
        ["Investigations", stats.total ?? 0],
        ["Stocks", stats.securities ?? 0],
        ["Complete", stats.complete ?? 0],
        ["Failed", stats.failed ?? 0],
      ].map(([label, value]) =>
        el("div", { class: "cell" }, [
          el("div", { class: "label", text: label }),
          el("div", { class: "value", text: String(value) }),
        ])
      )
    )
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
    children.push(
      el("div", { class: "table-wrap" }, el("table", {},
        table(
          ["Symbol", "Company", "Move", "Volume", "Window start (IST)", "Timing", "Conclusion", ""],
          payload.investigations.map((inv) => [
            cell(inv.symbol, "mono"),
            cell(inv.company_name),
            cell(inv.change_pct == null ? "" : `${inv.change_pct > 0 ? "+" : ""}${inv.change_pct.toFixed(2)}%`, "num"),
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
          ""
        )
      ))
    );
  }

  children.push(el("div", { id: "investigation-detail" }));
  body.replaceChildren(...children);

  // The auto-refresh rebuilds this whole panel, which would wipe an open
  // report out from under the reader. Re-render it instead.
  if (openInvestigationId !== null) {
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
    ? button.closest("[data-panel]")
    : document.querySelector("[data-panel]:not([hidden])");
  const body = panel && panel.querySelector(".section-body");
  if (!body) return;
  let holder = body.querySelector(".row-notice");
  if (!holder) {
    holder = el("div", { class: "row-notice" });
    body.prepend(holder);
  }
  holder.replaceChildren(...nodes.filter(Boolean));
}

/* --- history (Phase 9) ------------------------------------------------- */

/* Signed percentage, or a dash. Never a zero for a missing value. */
function pctCell(value, cls) {
  return cell(value == null ? "" : `${value > 0 ? "+" : ""}${Number(value).toFixed(2)}%`, cls || "num");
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
    el("div", { class: "grid" },
      [
        ["Price history", c.price_sessions_stored ? `${c.price_sessions_stored} sessions` : "none"],
        ["From", c.first_session || "—"],
        ["To", c.last_session || "—"],
        ["Events considered", c.events_considered],
        ["Reaction measured", c.measured_events],
        ["Stock-sessions", c.observations],
        ["...with other events", c.confounded_observations],
        ["Set aside: listing", c.excluded_listing_sessions],
        ["Set aside: paperwork", c.excluded_procedural],
      ].map(([label, value]) =>
        el("div", { class: "cell" }, [
          el("div", { class: "label", text: label }),
          el("div", { class: "value", text: String(value ?? "—") }),
        ])
      )
    ),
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
    cell(r.nse_symbol || r.company_name || "not identified", r.nse_symbol ? "mono" : "hint"),
    cell(r.headline),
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
    el("div", { class: "grid" },
      [
        ["Events matched", r.events_matched],
        ["Stock-sessions", r.observations],
        ["...with other events", r.confounded_observations],
        ["Measured at horizon", r.measured_at_horizon],
        ["Median", ret.sufficient ? `${ret.median.toFixed(2)}%` : `n=${ret.n}`],
        ["Mean", ret.sufficient ? `${ret.mean.toFixed(2)}%` : "—"],
        ["Rose", ret.sufficient ? shareText(ret.share_positive) : "—"],
        ["Median beyond market", xs && xs.sufficient ? `${xs.median.toFixed(2)}%` : "—"],
      ].map(([label, value]) =>
        el("div", { class: "cell" }, [
          el("div", { class: "label", text: label }),
          el("div", { class: "value", text: String(value) }),
        ])
      )
    ),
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
          cell(e.nse_symbol, "mono"),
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
function headlineCell(headline, ai) {
  if (!ai) return cell(headline);
  const shown = ai.display_headline || headline;
  const notes = (ai.notes || []).join("; ");
  return el("td", { title: ai.display_headline ? `Original headline: ${headline}` : "" }, [
    shown,
    " ",
    el("span", { class: "tag ai-tag", title: `Local model: ${notes}`, text: "AI" }),
    ai.summary
      ? el("div", { class: "ai-summary", text: `AI summary (local model, not a source): ${ai.summary}` })
      : null,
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

/* --- which sections have a renderer ------------------------------------ */

const SECTION_RENDERERS = {
  premarket: renderPremarketSection,
  live: renderLiveSection,
  movers: renderMoversSection,
  investigation: renderInvestigationSection,
  news: renderNewsSection,
  announcements: renderAnnouncementsSection,
  rumours: renderRumoursSection,
  hot_stocks: renderHotStocksSection,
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
    ["DB size", `${(system.database.size_bytes / 1024).toFixed(0)} KB`],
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
  try {
    const [health, system, sources, jobs, sections] = await Promise.all([
      getJson("/api/health"),
      getJson("/api/system"),
      getJson("/api/sources"),
      getJson("/api/jobs"),
      getJson("/api/sections"),
    ]);
    renderHeader(health);
    renderWarnings(health.warnings);
    renderTabs(sections);
    renderSystem(system, health);
    renderSources(sources);
    renderJobs(jobs);
    await renderLocalAi();
    await renderWindow(document.getElementById("window-date").value);
    // renderTabs has already re-rendered the active section; nothing else
    // needs fetching for a tab that is not on screen.
  } catch (error) {
    renderWarnings([`Dashboard could not load: ${error.message}`]);
  }
}

function scheduleRefresh() {
  if (state.timer) clearInterval(state.timer);
  if (state.refreshSeconds > 0) {
    state.timer = setInterval(refresh, state.refreshSeconds * 1000);
  }
}

document.addEventListener("DOMContentLoaded", async () => {
  document.getElementById("refresh-btn").addEventListener("click", refresh);
  document.getElementById("window-btn").addEventListener("click", () => renderWindow(document.getElementById("window-date").value));
  await refresh();
  scheduleRefresh();
});
