/* Hot Stocks -> Upgrades & Downgrades: brokers' ratings and targets as the
 * news reported them, each linked to its article.
 *
 * Loaded before app.js; uses its helpers (el, getJson, commit, state,
 * statGridOf, chartCard, longDate, outletName, openStock) only when called.
 */

"use strict";

const CALL_KINDS = [
  ["all", "All calls"], ["buy", "Buy"], ["sell", "Sell / Reduce"], ["upgrades", "Upgrades"],
  ["downgrades", "Downgrades"], ["initiations", "New coverage"], ["upside", "Highest upside"],
];
const CALL_PERIODS = [["1W", "1W"], ["1M", "1M"], ["3M", "3M"], ["6M", "6M"], ["1Y", "1Y"]];
const ACTION_TEXT = {
  initiate: "New coverage", upgrade: "Upgrade", downgrade: "Downgrade", maintain: "Maintained",
  target_raised: "Target raised", target_cut: "Target cut", call: "Call",
};

function callsView() {
  if (!state.calls) state.calls = { period: "1M", kind: "all", broker: "", q: "" };
  return state.calls;
}

function ratingClass(rank) {
  if (rank === null || rank === undefined) return "rating-none";
  return rank >= 1 ? "rating-buy" : rank <= -1 ? "rating-sell" : "rating-hold";
}

function callCard(call) {
  const stock = call.symbol
    ? el("button", { class: "sym call-stock", type: "button", title: call.company_name || call.stock, text: call.stock,
        onclick: () => openStock({ securityId: call.security_id, symbol: call.symbol, isin: call.isin }) })
    : el("span", { class: "call-stock", title: "Not matched to a listed stock", text: call.stock });
  const upside = call.upside_pct === null || call.upside_pct === undefined ? null
    : el("span", { class: call.upside_pct >= 0 ? "up" : "down",
        title: call.upside_from === "last close" ? `Target against the last NSE close (${Charts.fmt(call.last_close, 2)} on ${call.close_date})` : "As stated in the report",
        text: `${call.upside_pct >= 0 ? "+" : ""}${Charts.fmt(call.upside_pct, 1)}%` });
  // The broker's previous call, when this one changed its rating or target.
  const changed = call.previous && ((call.rating && call.previous.rating !== call.rating) ||
    (call.target && call.previous.target && call.previous.target !== call.target));
  const previous = changed
    ? `before: ${call.previous.rating || "—"}${call.previous.target ? ` · ₹${Charts.fmt(call.previous.target, 0)}` : ""} (${call.previous.called_at.slice(0, 10)})`
    : null;
  return el("div", { class: "call-card" }, [
    el("div", { class: "call-head" }, [
      el("span", { class: `call-rating ${ratingClass(call.rank)}`, text: call.rating || "VIEW" }),
      el("span", { class: `tag call-action action-${call.action}`, title: call.derived ? "Worked out from this broker's previous call seen here" : "",
        text: ACTION_TEXT[call.action] + (call.derived ? " *" : "") }),
      el("span", { class: "hint small call-date", text: longDate(call.called_at.slice(0, 10)) }),
    ]),
    el("div", { class: "call-title" }, [stock, call.symbol ? el("span", { class: "hint small", text: ` ${call.symbol}` }) : null]),
    el("div", { class: "call-line" }, [
      el("span", {}, ["by ", el("b", { text: call.broker })]),
      call.target ? el("span", {}, [" · Target ", el("b", { text: `₹${Charts.fmt(call.target, 2)}` })]) : null,
      upside ? el("span", {}, [" · Upside ", upside]) : null,
    ]),
    previous ? el("div", { class: "hint small", text: previous }) : null,
    el("div", { class: "call-source" }, [
      call.url ? el("a", { class: "source-link", href: call.url, target: "_blank", rel: "noopener noreferrer",
        title: call.headline, text: `${outletName(call.source)} ↗` }) : null,
      ...(call.also_in || []).map((other) => other.url
        ? el("a", { class: "source-link", href: other.url, target: "_blank", rel: "noopener noreferrer", text: `${outletName(other.source)} ↗` })
        : null),
    ]),
  ]);
}

function topList(rows, emptyText) {
  return rows.length
    ? el("ol", { class: "top-list" }, rows.map((r) => el("li", {}, [el("span", { text: r.stock }), el("b", { text: String(r.calls) })])))
    : el("p", { class: "hint", text: emptyText });
}

async function renderBrokerCalls(body, tabs) {
  const view = callsView();
  const params = new URLSearchParams({ period: view.period, kind: view.kind, limit: "200" });
  if (view.broker) params.set("broker", view.broker);
  if (view.q) params.set("q", view.q);
  const data = await getJson(`/api/brokers/calls?${params}`);
  const redraw = () => renderHotStocksSection().catch(() => {});
  const search = el("input", { class: "text-input", type: "search", placeholder: "Stock or broker", value: view.q,
    onchange: (event) => { view.q = event.target.value.trim(); redraw(); } });
  const brokers = el("select", { class: "select", "aria-label": "Broker", onchange: (event) => { view.broker = event.target.value; redraw(); } },
    [el("option", { value: "", text: "All brokers" }), ...data.brokers.map((b) =>
      el("option", { value: b.name, text: `${b.name} (${b.calls})`, selected: b.name === view.broker ? "selected" : null }))]);
  const sentimentBody = el("div", { class: "chart-body" });
  const most = (key) => topList(data.most[key], "None in this period.");
  const mostBox = el("div", { class: "most-researched" }, [
    el("div", {}, [el("h4", { text: "Most Buy calls" }), most("buys")]),
    el("div", {}, [el("h4", { text: "Most Sell calls" }), most("sells")]),
    el("div", {}, [el("h4", { text: "Most calls" }), most("reports")]),
  ]);
  const drawn = commit(body, [
    tabs,
    el("div", { class: "row-actions" }, [
      el("div", { class: "chips" }, CALL_KINDS.map(([id, text]) => el("button", {
        class: `chip${id === view.kind ? " on" : ""}`, type: "button", onclick: () => { view.kind = id; redraw(); },
      }, [text, el("span", { class: "count", text: ` ${data.counts[id] ?? 0}` })]))),
    ]),
    el("div", { class: "row-actions" }, [
      el("div", { class: "chips" }, CALL_PERIODS.map(([id, text]) => el("button", {
        class: `chip${id === data.period ? " on" : ""}`, type: "button", text, onclick: () => { view.period = id; redraw(); } }))),
      search, brokers,
    ]),
    el("p", { class: "hint", text: `${data.note}${data.since ? ` Collected since ${longDate(data.since.slice(0, 10))}.` : ""}` }),
    el("div", { class: "calls-layout" }, [
      el("div", { class: "calls-list" }, data.calls.length
        ? data.calls.map(callCard)
        : [el("p", { class: "placeholder", text: "No broker calls match - try a longer period or another filter." })]),
      el("div", { class: "calls-side" }, [
        chartCard("Broker call sentiment", `Calls in the last ${data.period}`, sentimentBody),
        chartCard("Most researched stocks", `Last ${data.period}`, mostBox),
      ]),
    ]),
  ], [data, view]);
  if (drawn) {
    setTimeout(() => Charts.hbars(sentimentBody, data.sentiment.map((s) => ({
      label: s.rating, value: s.calls, display: String(s.calls),
      color: s.rating === "BUY" || s.rating === "ACCUMULATE" ? "up" : s.rating === "SELL" || s.rating === "REDUCE" ? "down" : "muted",
    })), { labelWidth: 110 }), 0);
  }
}
