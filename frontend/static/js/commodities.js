/* The Commodities tab: Commodity Market (live MCX futures prices) and
 * Commodity News (commodity stories from every feed, grouped).
 *
 * Loaded before app.js; uses its helpers (el, cell, table, getJson, commit,
 * state, ist, ago, outletName, globalHeadlineCell, filterState) only when
 * called.
 */

"use strict";

function commoditiesView() {
  if (!state.commodities) state.commodities = { view: "market", family: "all", days: 3 };
  return state.commodities;
}

function setCommoditiesView(change) {
  Object.assign(commoditiesView(), change);
  renderCommoditiesSection().catch(() => {});
}

async function renderCommoditiesSection() {
  const body = document.getElementById("body-commodities");
  if (!body) return;
  const view = commoditiesView();
  const tabs = el("div", { class: "subtabs", role: "tablist" }, [["market", "Commodity Market"], ["news", "Commodity News"]].map(([id, title]) =>
    el("button", {
      class: `subtab${id === view.view ? " on" : ""}`, type: "button", role: "tab",
      "aria-selected": id === view.view ? "true" : "false",
      onclick: () => setCommoditiesView({ view: id }),
    }, title)));
  if (view.view === "news") await renderCommodityNews(body, tabs, view);
  else await renderCommodityMarket(body, tabs);
}

/* --- Commodity Market ----------------------------------------------------------- */

function commodityCard(item) {
  const priced = item.last !== null && item.last !== undefined;
  const tone = !priced ? "" : item.change_pct > 0 ? "up" : item.change_pct < 0 ? "down" : "";
  return el("div", { class: `commodity-card ${tone}` }, [
    el("div", { class: "commodity-head" }, [
      el("span", { class: "commodity-name", text: item.name }),
      el("span", { class: "hint small", text: item.unit }),
    ]),
    // The contract shown changes with each live tick (live_ticks.js): mcx:GOLD is the same pick.
    el("div", { class: "commodity-price" }, [
      el("span", { class: "commodity-last", ...tickAttrs(item.contract ? `mcx:${item.symbol}` : null),
        text: priced ? Charts.fmt(item.last, 2) : "—" }),
      priced && item.change_pct !== null
        ? el("span", { class: `commodity-change ${tone}`, ...tickAttrs(item.contract ? `mcx:${item.symbol}` : null, "chg"),
            text: `${item.change > 0 ? "+" : ""}${Charts.fmt(item.change, 2)} (${item.change_pct > 0 ? "+" : ""}${Charts.fmt(item.change_pct, 2)}%)` })
        : null,
    ]),
    el("div", { class: "commodity-meta" }, [
      item.contract ? el("span", { title: `Expires ${item.expiry}`, text: item.contract }) : el("span", { text: "no contract listed" }),
      priced && item.low !== null ? el("span", { text: `Day ${Charts.fmt(item.low, 2)} – ${Charts.fmt(item.high, 2)}` }) : null,
      priced && item.oi ? el("span", { text: `OI ${Charts.compact(item.oi)}` }) : null,
    ]),
  ]);
}

async function renderCommodityMarket(body, tabs) {
  const data = await getJson("/api/commodities/market");
  const groups = (data.groups || []).map((group) => {
    const items = data.items.filter((item) => item.group === group);
    return items.length ? el("div", { class: "commodity-group" }, [
      el("h3", { class: "commodity-group-title", text: group }),
      el("div", { class: "commodity-grid" }, items.map(commodityCard)),
    ]) : null;
  });
  commit(body, [
    tabs,
    el("div", { class: "info-line" }, [
      el("span", { class: `pill ${data.live ? "ok" : ""}` }, [el("span", { class: "dot" }), data.live ? "Live · MCX" : "No live prices"]),
      data.note,
    ]),
    ...groups,
    el("p", { class: "hint", text: "MCX futures, in rupees. Change is against the previous close. Each commodity shows its nearest " +
      "contract with more than 3 days to expiry (MCX contracts enter delivery in their last days)." }),
  ], [data.items, data.live, "market"]);
}

/* --- Commodity News --------------------------------------------------------------- */

async function renderCommodityNews(body, tabs, view) {
  const q = filterState("commodities").q.trim();
  const params = new URLSearchParams({ family: view.family, days: String(view.days), limit: "150" });
  if (q) params.set("q", q);
  const data = await getJson(`/api/commodities/news?${params}`);
  const families = el("div", { class: "chips" }, data.families.map((f) =>
    el("button", { class: `chip${f.id === view.family ? " on" : ""}`, type: "button",
      onclick: () => setCommoditiesView({ family: f.id }) }, [f.title, el("span", { class: "count", text: ` ${f.count}` })])));
  const days = el("select", { class: "select", "aria-label": "How far back",
    onchange: (event) => setCommoditiesView({ days: Number(event.target.value) }) },
    [1, 3, 7, 14].map((d) => el("option", { value: String(d), text: d === 1 ? "Last 24 hours" : `Last ${d} days`,
      selected: d === view.days ? "selected" : null })));
  const rows = data.items.map((item) => [
    el("td", {}, [
      el("div", { text: item.at ? ist(item.at, true) : "time not published" }),
      item.at ? el("div", { class: "hint small", text: ago(item.at) }) : null,
    ]),
    el("td", {}, el("span", { class: "tag outlet", title: item.source, text: outletName(item.source) })),
    el("td", {}, item.families.map((id) => el("span", { class: `tag family-${id}`,
      text: (data.families.find((f) => f.id === id) || { title: id }).title }))),
    globalHeadlineCell(item),
  ]);
  commit(body, [
    tabs,
    el("div", { class: "row-actions" }, [families, days]),
    el("p", { class: "hint", text: `${data.note} Showing ${data.count} of ${data.total}${q ? ` matching “${q}”` : ""}. Click a headline for the summary and the original.` }),
    el("div", { class: "table-wrap server-all global-list" }, el("table", {},
      table(["Published (IST)", "Source", "About", "Headline"], rows,
        q ? "Nothing matches. Try a longer period or clear the search." : "No commodity stories in this period yet."))),
  ], [data, view]);
}
