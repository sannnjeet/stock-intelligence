/* Live ticks: each price the server's Upstox feed receives is pushed to this page at once
 * over one WebSocket (/api/live/ws; backend/market_data/live_hub.py) and written straight
 * into the cells showing it - no waiting for the next refresh.
 *
 * A page marks a cell with tickAttrs(ref, field, format): data-tick="eq:RELIANCE" (ix:NIFTY,
 * mcx:GOLD, key:<Upstox key>), data-tick-field (last, change, change_pct, chg - "+12.30
 * (+0.84%)" -, open, high, low, volume, oi, ts - "live 11:23:05") and data-tick-format (inr: ₹1,234.50; arrow:
 * "▲ +0.84%"; plain). After each redraw the page's refs are sent again when they changed;
 * a cell drawn anew shows the latest tick at once. A price that moves flashes green or red. */

const LiveTicks = (() => {
  const latest = new Map();
  let ws = null;
  let sentKey = null;
  let retry = 1000;
  let timer = null;
  let feed = null;
  let lastTick = 0;
  let pending = false;

  const url = () => `${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/api/live/ws`;
  const refsOnPage = () => [...new Set([...document.querySelectorAll("[data-tick]")].map((n) => n.dataset.tick))].sort();
  const num = (v, d = 2) => Number(v).toLocaleString("en-IN", { minimumFractionDigits: d, maximumFractionDigits: d });
  const signed = (v, d = 2) => `${v > 0 ? "+" : ""}${num(v, d)}`;

  function text(field, view, fmt) {
    const v = view[field === "chg" ? "change" : field];
    if (v === null || v === undefined) return null;
    if (field === "ts") {
      return `live ${new Date(v).toLocaleTimeString("en-IN", { timeZone: "Asia/Kolkata", hour12: false })}`;
    }
    if (field === "chg") return view.change_pct == null ? signed(v) : `${signed(v)} (${signed(view.change_pct)}%)`;
    if (field === "change_pct") return fmt === "arrow" ? `${v > 0 ? "▲ " : v < 0 ? "▼ " : ""}${signed(v)}%` : `${signed(v)}%`;
    if (field === "change") return signed(v);
    if (field === "volume" || field === "oi") return fmt === "compact" && typeof Charts !== "undefined" ? Charts.compact(v) : Number(v).toLocaleString("en-IN");
    return fmt === "inr" ? `₹${num(v)}` : num(v);
  }

  function paint(ref, view, before, quiet) {
    for (const node of document.querySelectorAll(`[data-tick="${CSS.escape(ref)}"]`)) {
      const field = node.dataset.tickField || "last";
      const shown = text(field, view, node.dataset.tickFormat);
      if (shown === null) continue;
      if (node.textContent !== shown) node.textContent = shown;
      if (["change", "change_pct", "chg"].includes(field)) {
        const move = view.change ?? view.change_pct ?? 0;
        node.classList.toggle("up", move > 0);
        node.classList.toggle("down", move < 0);
      }
      if (!quiet && field === "last" && before && before.last != null && view.last !== before.last) {
        node.classList.remove("tick-up", "tick-down");
        void node.offsetWidth;   // restart the flash
        node.classList.add(view.last > before.last ? "tick-up" : "tick-down");
      }
    }
  }

  function badge() {
    const pill = document.getElementById("ticks-pill");
    if (!pill) return;
    const open = ws && ws.readyState === 1;
    const flowing = open && Date.now() - lastTick < 20000;
    const label = pill.querySelector("span:last-child");
    label.textContent = flowing ? "live ticks" : open ? (feed && feed.connected ? "ticks · quiet" : "ticks · waiting") : "ticks off";
    pill.className = `pill ${flowing ? "ok" : open && feed && feed.connected ? "" : "warn"}`;
    pill.title = !open ? "Not connected to the server's live ticks - reconnecting."
      : !feed || !feed.configured ? "No Upstox analytics token on the server: prices update with the page's refresh."
      : !feed.connected ? `Upstox's live feed is not connected${feed.error ? ` (${feed.error})` : ""} - outside market hours it waits.`
      : flowing ? "Prices on this page change with each tick from Upstox's live feed."
      : "Connected to Upstox's live feed; nothing on this page has traded for a while.";
    pill.hidden = false;
  }

  function connect() {
    if (ws) return;
    let socket;
    try {
      socket = new WebSocket(url());
    } catch {
      later();
      return;
    }
    ws = socket;
    socket.onopen = () => { retry = 1000; sentKey = null; send(); badge(); };
    socket.onmessage = (event) => {
      let message;
      try { message = JSON.parse(event.data); } catch { return; }
      if (message.feed) feed = message.feed;
      apply(message.ticks || {});
    };
    socket.onclose = () => { ws = null; badge(); later(); };
    socket.onerror = () => {};
  }

  /* Ticks as the server sends them: {ref: {last, change, change_pct, ...}}. */
  function apply(ticks) {
    for (const [ref, view] of Object.entries(ticks)) {
      const before = latest.get(ref);
      latest.set(ref, view);
      paint(ref, view, before, false);
    }
    if (Object.keys(ticks).length) lastTick = Date.now();
    badge();
  }

  function later() {
    clearTimeout(timer);
    timer = setTimeout(connect, retry);
    retry = Math.min(retry * 2, 30000);
  }

  function send() {
    const refs = refsOnPage();
    for (const ref of refs) {
      const view = latest.get(ref);
      if (view) paint(ref, view, null, true);   // a cell drawn anew: the latest tick at once
    }
    if (!ws) { if (refs.length) connect(); return; }
    if (ws.readyState !== 1) return;
    const key = refs.join("|");
    if (key !== sentKey) {
      sentKey = key;
      ws.send(JSON.stringify({ want: refs }));
    }
  }

  /* After a redraw (many in a row: once, at the next frame). */
  function scan() {
    if (pending) return;
    pending = true;
    requestAnimationFrame(() => { pending = false; send(); });
  }

  setInterval(() => { scan(); badge(); }, 5000);
  return { scan, apply, latest };
})();

/* The attributes that mark a cell for live ticks; none without a ref. */
function tickAttrs(ref, field = "last", format = null) {
  return ref ? { "data-tick": ref, "data-tick-field": field, "data-tick-format": format } : {};
}
