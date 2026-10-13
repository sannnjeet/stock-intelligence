/* Price alerts: each person's own levels for a stock or ETF, an index or an MCX
 * commodity. The server checks them against Dhan's live prices while the
 * market is open and sends a Telegram message (backend/alerts/prices.py).
 * Shown as Hot Stocks → Price alerts; the dialog also opens from the bell on
 * a Hot Stock and in Stock Analysis. */

const PA_CONDITIONS = [
  ["above", "Rises to"],
  ["below", "Falls to"],
  ["up_pct", "Up % today"],
  ["down_pct", "Down % today"],
  ["discount_below", "ETF: discount to NAV ≥ %"],
  ["premium_above", "ETF: premium to NAV ≥ %"],
];
const PA_NAV = ["discount_below", "premium_above"];

function paMoney(value, kind) {
  if (value === null || value === undefined) return "—";
  return `${kind === "index" ? "" : "₹"}${Charts.fmt(value, 2)}`;
}

function paPct(value) {
  if (value === null || value === undefined) return "—";
  return `${value > 0 ? "+" : ""}${Number(value).toFixed(2)}%`;
}

/* Why alerts would not arrive, if they would not: Telegram, live prices, switched off. */
function paWarnings(data, sayWhereSent) {
  const tg = data.telegram || {};
  const out = [];
  if (!data.enabled) out.push(el("p", { class: "warn-line", text: "Price alerts are switched off in this dashboard's settings." }));
  if (!tg.available) {
    out.push(el("p", { class: "warn-line", text:
      "Telegram is not set up on this dashboard yet - its owner needs to add a Telegram bot to the server's settings." }));
  } else if (!tg.connected) {
    out.push(el("p", { class: "info-line telegram-banner" }, [
      el("span", { text: "📲 Price alerts are sent to your Telegram - connect it first, or nothing will arrive." }),
      el("button", { class: "btn-small", type: "button", text: "Connect Telegram", onclick: openTelegramDialog }),
    ]));
  } else if (tg.paused) {
    out.push(el("p", { class: "warn-line telegram-banner" }, [
      el("span", { text: `Your Telegram alerts are paused${tg.last_error ? ` - ${tg.last_error}` : ""}. Price alerts wait until they are back on.` }),
      el("button", { class: "btn-small", type: "button", text: "Turn back on", onclick: openTelegramDialog }),
    ]));
  }
  if (!(data.live_source ?? data.dhan)) {
    out.push(el("p", { class: "warn-line", text:
      "Live prices need a Dhan token or an Upstox analytics token on the server (COMMANDS.txt, N1 / N6) - " +
      "until then levels are not checked." }));
  }
  if (sayWhereSent && out.length === 0 && tg.connected) {
    out.push(el("p", { class: "hint", text: `📲 Sent to ${tg.chat_name || "your Telegram chat"}. In Telegram, /alerts lists the ones that are on.` }));
  }
  return out;
}

async function renderPriceAlerts(body, tabs) {
  const data = await getJson("/api/price-alerts");
  const redraw = () => renderHotStocksSection().catch(() => {});
  const alerts = data.alerts || [];
  const on = alerts.filter((a) => a.active).length;
  const markets = data.markets || {};

  const act = async (button, path, payload, method) => {
    button.disabled = true;
    try {
      await telegramPost(path, payload, method);
      redraw();
    } catch (error) {
      button.disabled = false;
      window.alert(error.message);
    }
  };

  const rows = alerts.map((a) => {
    const p = a.price;
    // The price changes with each live tick while the alert is on (live_ticks.js).
    const tickRef = a.kind === "index" ? `ix:${a.symbol}` : a.kind === "commodity" ? `mcx:${a.symbol}` : `eq:${a.symbol}`;
    const toGo = p && p.last && (a.condition === "above" || a.condition === "below")
      ? ((a.value - p.last) / p.last) * 100 : null;
    const status = a.active
      ? el("span", { class: "tag scheduled", text: a.repeat === "daily" && a.triggered_at ? "on - daily" : "on" })
      : el("span", { class: "tag disabled", text: a.triggered_at ? "sent - off" : "off" });
    const toggle = el("button", { class: "btn-small", type: "button", text: a.active ? "Switch off" : "Turn on",
      onclick: (event) => act(event.currentTarget, `/api/price-alerts/${a.id}/active`, { active: !a.active }) });
    const remove = el("button", { class: "btn-small", type: "button", text: "Delete",
      onclick: (event) => {
        if (window.confirm(`Delete the alert on ${a.symbol}?`)) act(event.currentTarget, `/api/price-alerts/${a.id}`, undefined, "DELETE");
      } });
    return [
      el("td", {}, [el("strong", { text: a.symbol }), el("div", { class: "hint", text: a.name || "" })]),
      cell(a.level),
      cell(a.repeat === "daily" ? "Once a day" : "Once"),
      el("td", { class: "num", title: p && p.contract ? p.contract : (p && p.basis ? `vs ${p.basis}` : null) }, [
        el("span", { ...tickAttrs(a.active ? tickRef : null, "last", a.kind === "index" ? null : "inr"),
          text: p ? paMoney(p.last, a.kind) : "—" }),
        p && p.premium_pct != null ? el("div", { class: `hint ${p.premium_pct < 0 ? "tone-down" : "tone-up"}`,
          text: `${p.premium_pct < 0 ? "discount" : "premium"} ${Math.abs(p.premium_pct).toFixed(2)}%` }) : null]),
      a.active ? liveChangeCell(p ? p.change_pct : null, tickRef) : changeCell(p ? p.change_pct : null),
      el("td", { class: "num", title: "From the price now to the level" }, toGo === null ? "—" : paPct(toGo)),
      el("td", {}, [
        status,
        a.triggered_at ? el("div", { class: "hint", text: `Sent ${ist(a.triggered_at, true)} at ${paMoney(a.triggered_price, a.kind)}` }) : null,
        a.last_error ? el("div", { class: "hint warn-text", text: `Telegram: ${a.last_error}` }) : null,
      ]),
      cell(a.note),
      el("td", { class: "pa-actions" }, [toggle, remove]),
    ];
  });

  const newButton = el("button", { class: "btn primary", type: "button", text: "🔔 New price alert", onclick: () => paOpenDialog() });
  commit(body, [
    tabs,
    el("div", { class: "row-actions" }, [newButton]),
    ...paWarnings(data, true),
    el("p", { class: "hint", text:
      `${on} on, ${alerts.length - on} off. Checked every ${data.check_seconds} seconds while the market is open ` +
      `(NSE ${markets.nse ? "open now" : "closed now"} · MCX ${markets.mcx ? "open now" : "closed now"}). ` +
      "A one-time alert switches itself off once sent; a daily one fires at most once a day. Your alerts are private to you." }),
    alerts.length
      ? el("div", { class: "table-wrap" }, el("table", { class: "compact" },
          table(["Instrument", "Alert when", "Repeat", "Price now", "Today", "To go", "Status", "Note", ""], rows, "")))
      : el("p", { class: "placeholder", text:
          "No price alerts yet. Press New price alert, or the 🔔 on a Hot Stock or in Stock Analysis." }),
  ], [data, "price-alerts"]);
}

/* The new-alert dialog. `symbol` fills the instrument in; `preset` the condition. */
function paOpenDialog(symbol, preset) {
  const dialog = el("dialog", { class: "dialog pa-dialog" });
  const message = el("div");
  const priceLine = el("p", { class: "hint pa-price" });
  const options = el("datalist", { id: "pa-symbols" });
  const symbolInput = el("input", { name: "symbol", type: "text", list: "pa-symbols", autocomplete: "off", required: "required",
    placeholder: "RELIANCE, GOLDBEES, NIFTY, CRUDEOIL…", value: symbol || null });
  const condition = el("select", { name: "condition" }, PA_CONDITIONS.map(([value, text]) => el("option", { value, text })));
  const level = el("input", { name: "value", type: "number", step: "any", min: "0", required: "required", inputmode: "decimal" });
  const levelLabel = el("span", { text: "Price" });
  const repeat = el("select", { name: "repeat" }, [
    el("option", { value: "once", text: "Once - then it switches off" }),
    el("option", { value: "daily", text: "Once a day - each day it is reached" }),
  ]);
  const note = el("input", { name: "note", type: "text", maxlength: "200", placeholder: "Optional - why you want to know" });
  const submit = el("button", { class: "btn primary", type: "submit", text: "Set alert" });
  const cancel = el("button", { class: "btn", type: "button", text: "Cancel", onclick: () => dialog.close() });
  let looked = null;
  let levelTyped = false;

  if (preset) condition.value = preset;
  const isNav = () => PA_NAV.includes(condition.value);
  const isPct = () => condition.value === "up_pct" || condition.value === "down_pct" || isNav();
  const suggest = () => {
    levelLabel.textContent = isNav() ? "Premium / discount, %" : isPct() ? "Move today, %"
      : (looked && looked.instrument.kind === "index" ? "Level (points)" : "Price, ₹");
    if (levelTyped) return;
    const last = looked && looked.price && looked.price.last;
    if (isNav()) level.value = "0.5";
    else if (isPct()) level.value = "2";
    else if (last) {
      const target = condition.value === "above" ? last * 1.02 : last * 0.98;
      level.value = String(Number(target.toFixed(target >= 100 ? 1 : 2)));
    } else level.value = "";
  };

  const lookup = async () => {
    const q = symbolInput.value.trim();
    if (!q) {
      looked = null;
      priceLine.replaceChildren();
      return;
    }
    priceLine.className = "hint pa-price";
    priceLine.textContent = "Looking it up…";
    try {
      const data = await getJson(`/api/price-alerts/lookup?q=${encodeURIComponent(q)}`);
      if (symbolInput.value.trim() !== q) return;
      if (!data.instrument) {
        looked = null;
        priceLine.className = "warn-line pa-price";
        priceLine.replaceChildren(
          el("span", { text: `${data.error}.` }),
          ...(data.suggestions || []).slice(0, 5).map((s) => el("button", { class: "chip", type: "button", text: s.symbol, title: s.name,
            onclick: () => { symbolInput.value = s.symbol; lookup(); } })),
        );
        return;
      }
      looked = data;
      const inst = data.instrument;
      const p = data.price;
      if (inst.symbol !== q.toUpperCase()) symbolInput.value = inst.symbol;
      priceLine.className = "hint pa-price";
      priceLine.textContent = `${inst.name} · ` + (p
        ? `now ${paMoney(p.last, inst.kind)}, ${paPct(p.change_pct)} today${p.contract ? ` (${p.contract})` : ""}` +
          `${data.market_open ? "" : " - market closed, last price"}`
        : ((data.live_source ?? data.dhan) ? "no live price right now"
          : "live prices need a Dhan or Upstox token on the server"));
      suggest();
    } catch (error) {
      priceLine.className = "warn-line pa-price";
      priceLine.textContent = error.message;
    }
  };

  let searchTimer = null;
  symbolInput.addEventListener("input", () => {
    clearTimeout(searchTimer);
    const q = symbolInput.value.trim();
    if (q.length < 2) return;
    searchTimer = setTimeout(async () => {
      try {
        const data = await getJson(`/api/price-alerts/search?q=${encodeURIComponent(q)}`);
        options.replaceChildren(...(data.results || []).map((r) => el("option", { value: r.symbol, label: `${r.name}${r.kind === "stock" ? "" : ` · ${r.kind}`}` })));
      } catch { /* suggestions are a convenience */ }
    }, 250);
  });
  symbolInput.addEventListener("change", lookup);
  level.addEventListener("input", () => { levelTyped = level.value !== ""; });
  let wasKind = isNav() ? "nav" : isPct() ? "pct" : "price";
  condition.addEventListener("change", () => {
    // A price typed for "rises to" means nothing as a percentage, and back.
    const kindNow = isNav() ? "nav" : isPct() ? "pct" : "price";
    if (kindNow !== wasKind) levelTyped = false;
    wasKind = kindNow;
    suggest();
  });

  const form = el("form", {
    onsubmit: async (event) => {
      event.preventDefault();
      submit.disabled = true;
      message.replaceChildren();
      try {
        const made = await telegramPost("/api/price-alerts", {
          symbol: symbolInput.value.trim(), condition: condition.value, value: level.value, repeat: repeat.value, note: note.value,
        });
        const tg = made.telegram || {};
        const a = made.alert;
        if (state.activeTab === "hot_stocks") renderHotStocksSection().catch(() => {});
        if (!tg.connected || tg.paused) {
          message.replaceChildren(el("p", { class: "warn-line telegram-banner" }, [
            el("span", { text: `Alert set on ${a.symbol}. ${tg.connected ? "Your Telegram alerts are paused" : "Connect Telegram"} so it can reach you.` }),
            tg.available ? el("button", { class: "btn-small", type: "button", text: tg.connected ? "Turn back on" : "Connect Telegram",
              onclick: () => { dialog.close(); openTelegramDialog(); } }) : null,
          ]));
          // Set already: another press would set it twice.
          cancel.textContent = "Close";
          return;
        }
        message.replaceChildren(el("p", { class: "info-line", text: `Alert set on ${a.symbol} - a Telegram message comes when it is reached.` }));
        setTimeout(() => dialog.close(), 1200);
      } catch (error) {
        message.replaceChildren(el("p", { class: "warn-line", text: error.message }));
        submit.disabled = false;
      }
    },
  }, [
    el("h3", { text: "🔔 New price alert" }),
    el("label", { class: "dialog-field" }, [el("span", { text: "Stock, ETF, index or MCX commodity" }), symbolInput]),
    options,
    priceLine,
    el("div", { class: "pa-pair" }, [
      el("label", { class: "dialog-field" }, [el("span", { text: "Alert when it" }), condition]),
      el("label", { class: "dialog-field" }, [levelLabel, level]),
    ]),
    el("label", { class: "dialog-field" }, [el("span", { text: "Repeat" }), repeat]),
    el("label", { class: "dialog-field" }, [el("span", { text: "Note" }), note]),
    el("p", { class: "hint", text: "Checked against live prices while the market is open; the message goes to your Telegram. " +
      "An ETF's premium / discount is its live price against today's NAV estimated from AMFI's last NAV (moved by its index's " +
      "move today where it follows NIFTY 50, SENSEX, BANK NIFTY or MCX gold / silver)." }),
    message,
    el("div", { class: "row-actions" }, [submit, cancel]),
  ]);
  dialog.append(form);
  dialog.addEventListener("close", () => { clearTimeout(searchTimer); dialog.remove(); });
  document.body.append(dialog);
  dialog.showModal();
  if (symbol) lookup();
  else symbolInput.focus();
  suggest();
}
