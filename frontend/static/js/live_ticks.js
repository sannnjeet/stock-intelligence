/* Live ticks: each price the server's Upstox feed receives is pushed to this page at once
 * over one WebSocket (/api/live/ws; backend/market_data/live_hub.py) and written straight
 * into the cells showing it - no waiting for the next refresh.
 *
 * A page marks a cell with tickAttrs(ref, field, format): data-tick="eq:RELIANCE" (ix:NIFTY,
 * mcx:GOLD, key:<Upstox key>), data-tick-field (last, change, change_pct, chg - "+12.30
 * (+0.84%)" -, open, high, low, volume, oi, ts - "live 11:23:05") and data-tick-format (inr: ₹1,234.50; arrow:
 * "▲ +0.84%"; plain). After each redraw the page's refs are sent again when they changed;
 * a cell drawn anew shows the latest tick at once. A price that moves flashes green or red.
 *
 * In a background tab the connection is closed (after HIDDEN_CLOSE_MS): Chrome freezes such a
 * tab and kept the ticks arriving for it, thousands, to be worked through all at once on coming
 * back - the page stayed blank meanwhile. Back on the tab it connects again and the server sends
 * every instrument's latest at once. Ticks are written at most once a frame, each instrument's
 * newest only. */

const LiveTicks = (() => {
  const HIDDEN_CLOSE_MS = 20000;
  const latest = new Map();
  const pending = new Map();      // ref -> [view, the view before] waiting for the next frame
  let nodes = new Map();          // ref -> the cells showing it (found again after each redraw)
  let ws = null;
  let sentKey = null;
  let retry = 1000;
  let timer = null;
  let hiddenTimer = null;
  let frame = 0;
  let feed = null;
  let lastTick = 0;
  let pending_scan = false;

  const url = () => `${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/api/live/ws`;
  const num = (v, d = 2) => Number(v).toLocaleString("en-IN", { minimumFractionDigits: d, maximumFractionDigits: d });
  const signed = (v, d = 2) => `${v > 0 ? "+" : ""}${num(v, d)}`;

  /* The page's cells by ref, found once per redraw (not once per tick). */
  function index() {
    const found = new Map();
    for (const node of document.querySelectorAll("[data-tick]")) {
      const ref = node.dataset.tick;
      if (!found.has(ref)) found.set(ref, []);
      found.get(ref).push(node);
    }
    nodes = found;
    return [...found.keys()].sort();
  }

  function cellsOf(ref) {
    const known = nodes.get(ref);
    if (known && known.length && known[0].isConnected) return known;
    const fresh = [...document.querySelectorAll(`[data-tick="${CSS.escape(ref)}"]`)];
    nodes.set(ref, fresh);
    return fresh;
  }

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
    for (const node of cellsOf(ref)) {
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
    pill.title = !open ? (document.hidden ? "Paused while the tab is in the background - back on it, the latest prices come at once."
      : "Not connected to the server's live ticks - reconnecting.")
      : !feed || !feed.configured ? "No Upstox analytics token on the server: prices update with the page's refresh."
      : !feed.connected ? `Upstox's live feed is not connected${feed.error ? ` (${feed.error})` : ""} - outside market hours it waits.`
      : flowing ? "Prices on this page change with each tick from Upstox's live feed."
      : "Connected to Upstox's live feed; nothing on this page has traded for a while.";
    pill.hidden = false;
  }

  function connect() {
    if (ws || document.hidden) return;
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
      if (socket !== ws) return;           // a connection closed on hiding: what it still brings is not needed
      let message;
      try { message = JSON.parse(event.data); } catch { return; }
      if (message.feed) feed = message.feed;
      apply(message.ticks || {});
    };
    socket.onclose = () => { if (ws === socket) ws = null; badge(); later(); };
    socket.onerror = () => {};
  }

  /* Ticks as the server sends them: {ref: {last, change, change_pct, ...}} - kept, and written
   * at the next frame (a burst of messages: each instrument once, its newest). */
  function apply(ticks) {
    const refs = Object.keys(ticks);
    if (!refs.length) { badge(); return; }
    for (const ref of refs) {
      const view = ticks[ref];
      const before = pending.has(ref) ? pending.get(ref)[1] : latest.get(ref);
      latest.set(ref, view);
      pending.set(ref, [view, before]);
    }
    lastTick = Date.now();
    if (!frame) frame = requestAnimationFrame(flush);
  }

  function flush() {
    frame = 0;
    const work = [...pending.entries()];
    pending.clear();
    for (const [ref, [view, before]] of work) paint(ref, view, before, false);
    badge();
  }

  function later() {
    clearTimeout(timer);
    if (document.hidden) return;           // connects again when the tab is back
    timer = setTimeout(connect, retry);
    retry = Math.min(retry * 2, 30000);
  }

  function send() {
    const refs = index();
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
    if (pending_scan) return;
    pending_scan = true;
    requestAnimationFrame(() => { pending_scan = false; send(); });
  }

  /* In the background: the connection closes after a while; back on the tab it opens again. */
  document.addEventListener("visibilitychange", () => {
    clearTimeout(hiddenTimer);
    if (document.hidden) {
      hiddenTimer = setTimeout(() => {
        if (!document.hidden || !ws) return;
        const socket = ws;
        ws = null;
        sentKey = null;
        try { socket.close(1000, "tab hidden"); } catch { /* already closing */ }
        badge();
      }, HIDDEN_CLOSE_MS);
    } else {
      retry = 1000;
      if (!ws) connect();
      scan();
    }
  });

  setInterval(() => { if (!document.hidden) { scan(); badge(); } }, 5000);
  return { scan, apply, latest };
})();

/* The attributes that mark a cell for live ticks; none without a ref. */
function tickAttrs(ref, field = "last", format = null) {
  return ref ? { "data-tick": ref, "data-tick-field": field, "data-tick-format": format } : {};
}
