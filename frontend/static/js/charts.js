/* Small SVG charts for the dashboard: no library, no build step, works offline.
 *
 * Every chart reads its colours from the page's CSS variables when it draws,
 * so dark and light themes need no chart-specific code: switching theme just
 * redraws whatever is on screen. Charts redraw on resize too.
 *
 *   Charts.line(el, points, opts)      area/line with crosshair and markers
 *   Charts.candles(el, bars, opts)     OHLC candles + volume + event markers; opts.label(bar)
 *                                      for intraday axis labels, opts.marks [{ts, price, kind, tip}]
 *                                      for trade fills (kind buy / sell / exit) on their candle
 *   Charts.hbars(el, items, opts)      horizontal diverging bars (+/-)
 *   Charts.breadth(el, rows, opts)     advancing vs declining per session
 *   Charts.donut(el, parts, opts)      proportions with a centre figure
 *   Charts.spark(values, opts)         inline sparkline element for a table cell
 *   Charts.heatmap(el, tiles, opts)    coloured tiles (HTML), e.g. sectors
 *   Charts.payoff(el, opts)            option strategy P&L against the underlying
 *   Charts.redrawAll()                 after a theme change
 */
(function () {
  "use strict";

  const NS = "http://www.w3.org/2000/svg";
  const mounted = new Set();
  const reduceMotion = () =>
    window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;

  function cssVar(name, fallback) {
    const value = getComputedStyle(document.documentElement).getPropertyValue(name).trim();
    return value || fallback;
  }

  function palette() {
    return {
      up: cssVar("--up", "#16c784"),
      down: cssVar("--down", "#ea3943"),
      accent: cssVar("--accent", "#22d3ee"),
      accent2: cssVar("--accent-2", "#8b5cf6"),
      muted: cssVar("--muted", "#8a97ad"),
      grid: cssVar("--chart-grid", "rgba(128,140,160,0.15)"),
      text: cssVar("--text", "#e6edf7"),
      panel: cssVar("--panel-solid", "#0f1626"),
      warn: cssVar("--warn", "#f5b841"),
    };
  }

  function svg(tag, attrs = {}, children = []) {
    const node = document.createElementNS(NS, tag);
    for (const [key, value] of Object.entries(attrs)) {
      if (value !== null && value !== undefined) node.setAttribute(key, value);
    }
    for (const child of [].concat(children)) if (child) node.append(child);
    return node;
  }

  function text(x, y, content, attrs = {}) {
    const node = svg("text", { x, y, ...attrs });
    node.textContent = content;
    return node;
  }

  const number = new Intl.NumberFormat("en-IN", { maximumFractionDigits: 2 });
  function fmt(value, digits) {
    if (value === null || value === undefined || Number.isNaN(value)) return "—";
    if (digits !== undefined) {
      return new Intl.NumberFormat("en-IN", {
        minimumFractionDigits: digits,
        maximumFractionDigits: digits,
      }).format(value);
    }
    return number.format(value);
  }
  function compact(value) {
    if (value === null || value === undefined) return "—";
    const abs = Math.abs(value);
    if (abs >= 1e7) return `${fmt(value / 1e7, 2)} Cr`;
    if (abs >= 1e5) return `${fmt(value / 1e5, 2)} L`;
    if (abs >= 1e3) return `${fmt(value / 1e3, 1)}K`;
    return fmt(value);
  }
  function pct(value) {
    if (value === null || value === undefined) return "—";
    return `${value > 0 ? "+" : ""}${fmt(value, 2)}%`;
  }

  /* Round-number axis ticks between min and max. */
  function ticks(min, max, count = 4) {
    if (min === max) {
      const pad = Math.abs(min) * 0.05 || 1;
      min -= pad;
      max += pad;
    }
    const span = max - min;
    const step0 = span / count;
    const mag = Math.pow(10, Math.floor(Math.log10(step0)));
    const norm = step0 / mag;
    const step = (norm < 1.5 ? 1 : norm < 3 ? 2 : norm < 7 ? 5 : 10) * mag;
    const start = Math.floor(min / step) * step;
    const end = Math.ceil(max / step) * step;
    const out = [];
    for (let v = start; v <= end + step / 2; v += step) out.push(Number(v.toFixed(10)));
    return out;
  }

  /* ---- tooltip ----------------------------------------------------------- */

  let tip = null;
  function showTip(event, html) {
    if (!tip) {
      tip = document.createElement("div");
      tip.className = "chart-tip";
      document.body.append(tip);
    }
    tip.replaceChildren(...[].concat(html));
    tip.hidden = false;
    const pad = 14;
    const rect = tip.getBoundingClientRect();
    let x = event.clientX + pad;
    let y = event.clientY + pad;
    if (x + rect.width > window.innerWidth - 8) x = event.clientX - rect.width - pad;
    if (y + rect.height > window.innerHeight - 8) y = event.clientY - rect.height - pad;
    tip.style.transform = `translate(${Math.max(8, x)}px, ${Math.max(8, y)}px)`;
  }
  function hideTip() {
    if (tip) tip.hidden = true;
  }
  function tipLines(title, rows) {
    const nodes = [];
    const head = document.createElement("div");
    head.className = "chart-tip-title";
    head.textContent = title;
    nodes.push(head);
    for (const [label, value, cls] of rows) {
      const row = document.createElement("div");
      row.className = "chart-tip-row";
      const l = document.createElement("span");
      l.textContent = label;
      const v = document.createElement("b");
      v.textContent = value;
      if (cls) v.className = cls;
      row.append(l, v);
      nodes.push(row);
    }
    return nodes;
  }

  /* ---- mounting: redraw on resize and theme change ------------------------ */

  function mount(container, draw) {
    const chart = { container, draw, width: 0 };
    mounted.add(chart);
    render(chart);
    if (window.ResizeObserver) {
      chart.observer = new ResizeObserver(() => {
        const width = container.clientWidth;
        if (Math.abs(width - chart.width) > 4) render(chart);
      });
      chart.observer.observe(container);
    }
    return chart;
  }

  function render(chart) {
    if (!chart.container.isConnected && chart.width) {
      mounted.delete(chart);
      if (chart.observer) chart.observer.disconnect();
      return;
    }
    chart.width = chart.container.clientWidth || 600;
    chart.container.replaceChildren();
    chart.draw(chart.container, chart.width);
  }

  function redrawAll() {
    for (const chart of [...mounted]) render(chart);
  }

  function empty(container, message) {
    const node = document.createElement("p");
    node.className = "chart-empty";
    node.textContent = message;
    container.replaceChildren(node);
  }

  function gradient(defs, id, color, top = 0.35) {
    defs.append(
      svg("linearGradient", { id, x1: "0", y1: "0", x2: "0", y2: "1" }, [
        svg("stop", { offset: "0%", "stop-color": color, "stop-opacity": top }),
        svg("stop", { offset: "100%", "stop-color": color, "stop-opacity": 0 }),
      ])
    );
  }

  let uid = 0;

  /* ---- line / area ----------------------------------------------------- */

  function line(container, points, opts = {}) {
    const data = (points || []).filter((p) => p.y !== null && p.y !== undefined);
    if (data.length < 2) return empty(container, opts.emptyText || "Not enough data to draw yet.");
    return mount(container, (host, width) => {
      const c = palette();
      const height = opts.height || 220;
      const m = { t: 12, r: 12, b: 26, l: 52 };
      const w = width - m.l - m.r;
      const h = height - m.t - m.b;
      const ys = data.map((p) => p.y);
      // Thin extra lines over the same x (moving averages): each point's p[key].
      const overlays = opts.overlays || [];
      for (const o of overlays) for (const p of data) if (p[o.key] !== null && p[o.key] !== undefined) ys.push(p[o.key]);
      const yt = ticks(Math.min(...ys, opts.baseline ?? Infinity), Math.max(...ys, opts.baseline ?? -Infinity));
      const y0 = yt[0];
      const y1 = yt[yt.length - 1];
      const X = (i) => m.l + (data.length === 1 ? w / 2 : (i / (data.length - 1)) * w);
      const Y = (v) => m.t + h - ((v - y0) / (y1 - y0 || 1)) * h;
      const rising = data[data.length - 1].y >= data[0].y;
      const color = (opts.color && (c[opts.color] || opts.color)) || (opts.trendColor === false ? c.accent : rising ? c.up : c.down);
      const id = `g${++uid}`;

      const root = svg("svg", { viewBox: `0 0 ${width} ${height}`, width, height, class: "chart" });
      const defs = svg("defs");
      gradient(defs, id, color);
      root.append(defs);

      for (const t of yt) {
        root.append(svg("line", { x1: m.l, x2: width - m.r, y1: Y(t), y2: Y(t), stroke: c.grid }));
        root.append(text(m.l - 8, Y(t) + 4, (opts.format || fmt)(t), { class: "axis", "text-anchor": "end" }));
      }
      if (opts.baseline !== undefined) {
        root.append(svg("line", {
          x1: m.l, x2: width - m.r, y1: Y(opts.baseline), y2: Y(opts.baseline),
          stroke: c.muted, "stroke-dasharray": "4 4", "stroke-opacity": 0.6,
        }));
      }
      const every = Math.max(1, Math.ceil(data.length / Math.max(2, Math.floor(w / 90))));
      const last = data.length - 1;
      data.forEach((p, i) => {
        // The last label is always drawn; a regular one too close to it is not.
        if ((i % every === 0 && last - i >= every * 0.6) || i === last) {
          root.append(text(X(i), height - 8, opts.xFormat ? opts.xFormat(p.x) : p.x, {
            class: "axis", "text-anchor": i === 0 ? "start" : i === data.length - 1 ? "end" : "middle",
          }));
        }
      });

      const path = data.map((p, i) => `${i ? "L" : "M"}${X(i).toFixed(1)},${Y(p.y).toFixed(1)}`).join(" ");
      const area = `${path} L${X(data.length - 1).toFixed(1)},${m.t + h} L${X(0).toFixed(1)},${m.t + h} Z`;
      root.append(svg("path", { d: area, fill: `url(#${id})`, class: "chart-area" }));
      const stroke = svg("path", { d: path, fill: "none", stroke: color, "stroke-width": 2.2,
                                   "stroke-linejoin": "round", "stroke-linecap": "round", class: "chart-line" });
      root.append(stroke);
      for (const o of overlays) {
        let d = "";
        let pen = false;
        data.forEach((p, i) => {
          const v = p[o.key];
          if (v === null || v === undefined) { pen = false; return; }
          d += `${pen ? "L" : "M"}${X(i).toFixed(1)},${Y(v).toFixed(1)} `;
          pen = true;
        });
        if (d) {
          root.append(svg("path", { d, fill: "none", stroke: c[o.color] || o.color || c.muted, "stroke-width": 1.6,
                                    "stroke-dasharray": o.dash || null, "stroke-linejoin": "round", class: "chart-overlay" }));
        }
      }

      const cross = svg("line", { y1: m.t, y2: m.t + h, stroke: c.muted, "stroke-dasharray": "3 3", visibility: "hidden" });
      const dot = svg("circle", { r: 4.5, fill: color, stroke: c.panel, "stroke-width": 2, visibility: "hidden" });
      root.append(cross, dot);
      const hit = svg("rect", { x: m.l, y: m.t, width: w, height: h, fill: "transparent" });
      hit.addEventListener("mousemove", (event) => {
        const box = root.getBoundingClientRect();
        const scale = width / box.width;
        const i = Math.round((((event.clientX - box.left) * scale - m.l) / w) * (data.length - 1));
        const p = data[Math.max(0, Math.min(data.length - 1, i))];
        const k = data.indexOf(p);
        cross.setAttribute("x1", X(k));
        cross.setAttribute("x2", X(k));
        dot.setAttribute("cx", X(k));
        dot.setAttribute("cy", Y(p.y));
        cross.setAttribute("visibility", "visible");
        dot.setAttribute("visibility", "visible");
        showTip(event, tipLines(opts.xFormat ? opts.xFormat(p.x) : p.x,
          [[opts.label || "Value", (opts.format || fmt)(p.y)],
           ...overlays.map((o) => [o.label, p[o.key] === null || p[o.key] === undefined ? "—" : (opts.format || fmt)(p[o.key])]),
           ...(p.extra || [])]));
      });
      hit.addEventListener("mouseleave", () => {
        cross.setAttribute("visibility", "hidden");
        dot.setAttribute("visibility", "hidden");
        hideTip();
      });
      root.append(hit);
      host.append(root);
      if (!reduceMotion()) {
        const length = stroke.getTotalLength ? stroke.getTotalLength() : 0;
        if (length) {
          stroke.style.strokeDasharray = `${length}`;
          stroke.style.strokeDashoffset = `${length}`;
          stroke.getBoundingClientRect();
          stroke.style.transition = "stroke-dashoffset 900ms ease-out";
          stroke.style.strokeDashoffset = "0";
        }
      }
    });
  }

  /* ---- candles + volume ------------------------------------------------- */

  function candles(container, bars, opts = {}) {
    const data = (bars || []).filter((b) => b.close !== null && b.close !== undefined);
    if (data.length < 2) return empty(container, opts.emptyText || "Not enough sessions to chart yet.");
    const events = opts.events || [];
    return mount(container, (host, width) => {
      const c = palette();
      const height = opts.height || 340;
      const m = { t: 18, r: 58, b: 24, l: 8 };
      const volH = Math.round((height - m.t - m.b) * 0.22);
      const gap = 10;
      const priceH = height - m.t - m.b - volH - gap;
      const w = width - m.l - m.r;
      const slot = w / data.length;
      const body = Math.max(1.5, Math.min(14, slot * 0.64));
      const lows = data.map((b) => b.low ?? b.close);
      const highs = data.map((b) => b.high ?? b.close);
      const yt = ticks(Math.min(...lows), Math.max(...highs), 5);
      const y0 = yt[0];
      const y1 = yt[yt.length - 1];
      const X = (i) => m.l + slot * i + slot / 2;
      const Y = (v) => m.t + priceH - ((v - y0) / (y1 - y0 || 1)) * priceH;
      const vMax = Math.max(...data.map((b) => b.volume || 0)) || 1;
      const vTop = m.t + priceH + gap;
      const V = (v) => vTop + volH - ((v || 0) / vMax) * volH;

      const root = svg("svg", { viewBox: `0 0 ${width} ${height}`, width, height, class: "chart" });
      for (const t of yt) {
        root.append(svg("line", { x1: m.l, x2: width - m.r, y1: Y(t), y2: Y(t), stroke: c.grid }));
        root.append(text(width - m.r + 6, Y(t) + 4, fmt(t), { class: "axis" }));
      }
      root.append(text(width - m.r + 6, vTop + volH - 2, "Vol", { class: "axis" }));

      const every = Math.max(1, Math.ceil(data.length / Math.max(2, Math.floor(w / 80))));
      const label = opts.label || ((b) => shortDate(b.date));
      data.forEach((b, i) => {
        if (i % every === 0) {
          root.append(text(X(i), height - 6, label(b), { class: "axis", "text-anchor": "middle" }));
        }
      });

      const group = svg("g", { class: "candles" });
      data.forEach((b, i) => {
        const open = b.open ?? b.prev_close ?? b.close;
        const up = b.close >= open;
        const color = up ? c.up : c.down;
        const top = Y(Math.max(open, b.close));
        const bottom = Y(Math.min(open, b.close));
        const candle = svg("g", { class: "candle", style: reduceMotion() ? null : `animation-delay:${Math.min(600, i * 8)}ms` }, [
          svg("line", { x1: X(i), x2: X(i), y1: Y(b.high ?? b.close), y2: Y(b.low ?? b.close), stroke: color, "stroke-width": 1.2 }),
          svg("rect", { x: X(i) - body / 2, y: top, width: body, height: Math.max(1.2, bottom - top), fill: color, rx: 1 }),
          svg("rect", { x: X(i) - body / 2, y: V(b.volume), width: body, height: Math.max(0, vTop + volH - V(b.volume)),
                        fill: color, "fill-opacity": 0.35, rx: 1 }),
        ]);
        group.append(candle);
      });
      root.append(group);

      // Events on the day they happened, above that session's high.
      const byDate = {};
      for (const event of events) if (event.date) (byDate[event.date] = byDate[event.date] || []).push(event);
      data.forEach((b, i) => {
        const list = byDate[b.date];
        if (!list) return;
        const tone = list.some((e) => e.sentiment === "Negative") ? c.down
          : list.some((e) => e.sentiment === "Positive") ? c.up : c.accent;
        const marker = svg("g", { class: "event-marker" }, [
          svg("circle", { cx: X(i), cy: Y(b.high ?? b.close) - 10, r: 5.5, fill: tone, stroke: c.panel, "stroke-width": 2 }),
        ]);
        marker.addEventListener("mousemove", (event) => {
          showTip(event, tipLines(`${list.length} event${list.length === 1 ? "" : "s"} · ${b.date}`,
            list.slice(0, 5).map((e) => [e.event_type ? e.event_type.replace(/_/g, " ") : "news", e.headline.slice(0, 70)])));
        });
        marker.addEventListener("mouseleave", hideTip);
        root.append(marker);
      });

      // Trade fills: each on the candle it happened in (the last one starting at or before it), at its price.
      for (const mark of opts.marks || []) {
        let i = -1;
        data.forEach((b, k) => { if (b.ts !== undefined && b.ts <= mark.ts) i = k; });
        if (i < 0 || mark.price === null || mark.price === undefined) continue;
        const x = X(i);
        const y = Y(mark.price);
        const shape = mark.kind === "exit"
          ? svg("g", {}, [svg("circle", { cx: x, cy: y, r: 6, fill: c.panel, stroke: c.accent, "stroke-width": 2 }),
              svg("line", { x1: x - 3, x2: x + 3, y1: y - 3, y2: y + 3, stroke: c.accent, "stroke-width": 1.6 }),
              svg("line", { x1: x - 3, x2: x + 3, y1: y + 3, y2: y - 3, stroke: c.accent, "stroke-width": 1.6 })])
          : mark.kind === "buy"
            ? svg("path", { d: `M${x} ${y - 7} L${x + 7} ${y + 6} L${x - 7} ${y + 6} Z`, fill: c.up, stroke: c.panel, "stroke-width": 1.5 })
            : svg("path", { d: `M${x} ${y + 7} L${x + 7} ${y - 6} L${x - 7} ${y - 6} Z`, fill: c.down, stroke: c.panel, "stroke-width": 1.5 });
        const marker = svg("g", { class: "trade-mark" }, [shape]);
        marker.addEventListener("mousemove", (event) => showTip(event, tipLines(mark.tip || mark.kind, [["Price", fmt(mark.price)]])));
        marker.addEventListener("mouseleave", hideTip);
        root.append(marker);
      }

      const cross = svg("line", { y1: m.t, y2: height - m.b, stroke: c.muted, "stroke-dasharray": "3 3", visibility: "hidden" });
      root.append(cross);
      const hit = svg("rect", { x: m.l, y: m.t, width: w, height: priceH + gap + volH, fill: "transparent" });
      hit.addEventListener("mousemove", (event) => {
        const box = root.getBoundingClientRect();
        const scale = width / box.width;
        const i = Math.max(0, Math.min(data.length - 1, Math.floor(((event.clientX - box.left) * scale - m.l) / slot)));
        const b = data[i];
        cross.setAttribute("x1", X(i));
        cross.setAttribute("x2", X(i));
        cross.setAttribute("visibility", "visible");
        const change = b.change_pct;
        showTip(event, tipLines(b.time ? `${b.date} ${b.time}` : b.date, [
          ["Open", fmt(b.open)], ["High", fmt(b.high)], ["Low", fmt(b.low)], ["Close", fmt(b.close)],
          ["Change", pct(change), change > 0 ? "up" : change < 0 ? "down" : ""],
          ["Volume", compact(b.volume)],
          ...(b.volume_ratio ? [["vs 20d avg", `${fmt(b.volume_ratio, 1)}x`]] : []),
          ...(b.delivery_pct ? [["Delivery", `${fmt(b.delivery_pct, 1)}%`]] : []),
        ]));
      });
      hit.addEventListener("mouseleave", () => {
        cross.setAttribute("visibility", "hidden");
        hideTip();
      });
      root.insertBefore(hit, root.querySelector(".event-marker") || root.querySelector(".trade-mark"));
      host.append(root);
    });
  }

  function shortDate(value) {
    const d = new Date(`${value}T00:00:00`);
    if (Number.isNaN(d.getTime())) return value;
    return d.toLocaleDateString("en-IN", { day: "2-digit", month: "short" });
  }

  /* ---- horizontal diverging bars --------------------------------------- */

  function hbars(container, items, opts = {}) {
    const data = items || [];
    if (!data.length) return empty(container, opts.emptyText || "Nothing to show.");
    return mount(container, (host, width) => {
      const c = palette();
      const row = opts.rowHeight || 26;
      const labelW = Math.min(opts.labelWidth || 120, width * 0.36);
      const valueW = 64;
      const height = data.length * row + 6;
      const w = width - labelW - valueW - 8;
      const max = Math.max(...data.map((d) => Math.abs(d.value || 0))) || 1;
      const hasNeg = data.some((d) => d.value < 0);
      const hasPos = data.some((d) => d.value > 0);
      const zero = hasNeg && hasPos ? labelW + w / 2 : hasNeg ? labelW + w : labelW;
      const scale = hasNeg && hasPos ? w / 2 / max : w / max;

      const root = svg("svg", { viewBox: `0 0 ${width} ${height}`, width, height, class: "chart" });
      root.append(svg("line", { x1: zero, x2: zero, y1: 0, y2: height, stroke: c.grid }));
      data.forEach((d, i) => {
        const y = i * row + 3;
        const value = d.value || 0;
        const len = Math.max(2, Math.abs(value) * scale);
        const x = value >= 0 ? zero : zero - len;
        const color = c[d.color] || d.color || (value >= 0 ? c.up : c.down);
        const g = svg("g", { class: `hbar${opts.onClick ? " clickable" : ""}` });
        g.append(text(labelW - 8, y + row / 2 + 1, d.label, { class: "bar-label", "text-anchor": "end" }));
        const bar = svg("rect", { x, y: y + 4, width: len, height: row - 10, rx: 4, fill: color, "fill-opacity": 0.85,
                                  class: "bar-fill", style: `transform-origin:${zero}px 0` });
        g.append(bar);
        g.append(text(width - 4, y + row / 2 + 1, d.display ?? pct(value), {
          class: `bar-value ${value > 0 ? "up" : value < 0 ? "down" : ""}`, "text-anchor": "end",
        }));
        if (d.tip) {
          g.addEventListener("mousemove", (event) => showTip(event, tipLines(d.label, d.tip)));
          g.addEventListener("mouseleave", hideTip);
        }
        if (opts.onClick) g.addEventListener("click", () => opts.onClick(d));
        root.append(g);
      });
      host.append(root);
    });
  }

  /* ---- breadth: advancing up, declining down, per session ------------- */

  function breadth(container, rows, opts = {}) {
    const data = rows || [];
    if (data.length < 2) return empty(container, opts.emptyText || "Needs at least two sessions.");
    return mount(container, (host, width) => {
      const c = palette();
      const height = opts.height || 180;
      const m = { t: 10, r: 10, b: 24, l: 44 };
      const w = width - m.l - m.r;
      const h = height - m.t - m.b;
      const max = Math.max(...data.map((r) => Math.max(r.advancing, r.declining))) || 1;
      const mid = m.t + h / 2;
      const slot = w / data.length;
      const bw = Math.max(3, Math.min(22, slot * 0.6));
      const root = svg("svg", { viewBox: `0 0 ${width} ${height}`, width, height, class: "chart" });
      root.append(svg("line", { x1: m.l, x2: width - m.r, y1: mid, y2: mid, stroke: c.grid }));
      root.append(text(m.l - 6, m.t + 10, fmt(max), { class: "axis", "text-anchor": "end" }));
      root.append(text(m.l - 6, height - m.b, fmt(max), { class: "axis", "text-anchor": "end" }));
      const every = Math.max(1, Math.ceil(data.length / Math.max(2, Math.floor(w / 70))));
      const last = data.length - 1;
      data.forEach((r, i) => {
        const x = m.l + slot * i + (slot - bw) / 2;
        const up = (r.advancing / max) * (h / 2);
        const down = (r.declining / max) * (h / 2);
        const g = svg("g", { class: "breadth-col" }, [
          svg("rect", { x, y: mid - up, width: bw, height: up, fill: c.up, rx: 2, class: "grow-up" }),
          svg("rect", { x, y: mid, width: bw, height: down, fill: c.down, rx: 2, class: "grow-down" }),
        ]);
        g.addEventListener("mousemove", (event) => showTip(event, tipLines(r.date, [
          ["Advancing", fmt(r.advancing), "up"], ["Declining", fmt(r.declining), "down"],
          ["Unchanged", fmt(r.unchanged)],
          ["A/D ratio", r.declining ? fmt(r.advancing / r.declining, 2) : "—"],
        ])));
        g.addEventListener("mouseleave", hideTip);
        root.append(g);
        if ((i % every === 0 && last - i >= every * 0.6) || i === last) {
          root.append(text(m.l + slot * i + slot / 2, height - 6, shortDate(r.date), { class: "axis", "text-anchor": "middle" }));
        }
      });
      host.append(root);
    });
  }

  /* ---- donut ------------------------------------------------------------ */

  function donut(container, parts, opts = {}) {
    const data = (parts || []).filter((p) => p.value > 0);
    const total = data.reduce((sum, p) => sum + p.value, 0);
    if (!total) return empty(container, opts.emptyText || "No data.");
    return mount(container, (host, width) => {
      const c = palette();
      const size = Math.min(opts.size || 190, width);
      const r = size / 2 - 12;
      const circ = 2 * Math.PI * r;
      const root = svg("svg", { viewBox: `0 0 ${size} ${size}`, width: size, height: size, class: "chart donut" });
      root.append(svg("circle", { cx: size / 2, cy: size / 2, r, fill: "none", stroke: c.grid, "stroke-width": 16 }));
      let offset = 0;
      for (const part of data) {
        const len = (part.value / total) * circ;
        // A palette name ("up", "down", "muted") follows the theme on redraw.
        const color = c[part.color] || part.color || c.accent;
        const arc = svg("circle", {
          cx: size / 2, cy: size / 2, r, fill: "none", stroke: color, "stroke-width": 16,
          "stroke-dasharray": `${len} ${circ - len}`, "stroke-dashoffset": -offset,
          transform: `rotate(-90 ${size / 2} ${size / 2})`, class: "donut-arc",
        });
        arc.addEventListener("mousemove", (event) => showTip(event, tipLines(part.label, [
          ["Stocks", fmt(part.value)], ["Share", `${fmt((part.value / total) * 100, 1)}%`],
        ])));
        arc.addEventListener("mouseleave", hideTip);
        root.append(arc);
        offset += len;
      }
      root.append(text(size / 2, size / 2 - 2, opts.centerValue ?? fmt(total), { class: "donut-value", "text-anchor": "middle" }));
      root.append(text(size / 2, size / 2 + 18, opts.centerLabel || "", { class: "donut-label", "text-anchor": "middle" }));
      host.append(root);
    });
  }

  /* ---- sparkline (not mounted: a fixed-size element for a table cell) --- */

  function spark(values, opts = {}) {
    const data = (values || []).filter((v) => v !== null && v !== undefined);
    const width = opts.width || 96;
    const height = opts.height || 28;
    const root = svg("svg", { viewBox: `0 0 ${width} ${height}`, width, height, class: "spark" });
    if (data.length < 2) return root;
    const c = palette();
    const min = Math.min(...data);
    const max = Math.max(...data);
    const X = (i) => 2 + (i / (data.length - 1)) * (width - 4);
    const Y = (v) => height - 3 - ((v - min) / (max - min || 1)) * (height - 6);
    const color = data[data.length - 1] >= data[0] ? c.up : c.down;
    const id = `s${++uid}`;
    const defs = svg("defs");
    gradient(defs, id, color, 0.3);
    const path = data.map((v, i) => `${i ? "L" : "M"}${X(i).toFixed(1)},${Y(v).toFixed(1)}`).join(" ");
    root.append(
      defs,
      svg("path", { d: `${path} L${X(data.length - 1)},${height} L${X(0)},${height} Z`, fill: `url(#${id})` }),
      svg("path", { d: path, fill: "none", stroke: color, "stroke-width": 1.6, "stroke-linejoin": "round" }),
      svg("circle", { cx: X(data.length - 1), cy: Y(data[data.length - 1]), r: 2.2, fill: color })
    );
    return root;
  }

  /* ---- heatmap tiles (HTML, so text wraps and tiles reflow) ------------ */

  function heatmap(container, tiles, opts = {}) {
    const data = tiles || [];
    if (!data.length) return empty(container, opts.emptyText || "Nothing to show.");
    const c = palette();
    const cap = opts.cap || 3;
    const grid = document.createElement("div");
    grid.className = "heatmap";
    for (const tile of data) {
      const value = tile.value || 0;
      const strength = Math.min(1, Math.abs(value) / cap);
      const cell = document.createElement(opts.onClick ? "button" : "div");
      cell.className = "heat-tile";
      if (opts.onClick) {
        cell.type = "button";
        cell.addEventListener("click", () => opts.onClick(tile));
      }
      const base = value >= 0 ? c.up : c.down;
      cell.style.background = `color-mix(in srgb, ${base} ${Math.round(12 + strength * 58)}%, transparent)`;
      cell.style.borderColor = `color-mix(in srgb, ${base} ${Math.round(25 + strength * 50)}%, transparent)`;
      const name = document.createElement("span");
      name.className = "heat-name";
      name.textContent = tile.label;
      const val = document.createElement("span");
      val.className = "heat-value";
      val.textContent = tile.display ?? pct(value);
      cell.append(name, val);
      if (tile.sub) {
        const sub = document.createElement("span");
        sub.className = "heat-sub";
        sub.textContent = tile.sub;
        cell.append(sub);
      }
      grid.append(cell);
    }
    container.replaceChildren(grid);
    return null;
  }

  /* ---- option strategy payoff ------------------------------------------- */

  /* opts: { expiry: [{x,y}], today: [{x,y}] | null, spot, breakevens: [], height }
   * x is the underlying's price (a real axis, not an index), y the P&L in ₹.
   * Above zero is shaded green, below red; the "today" line is dashed. */
  function payoff(container, opts = {}) {
    const expiry = (opts.expiry || []).filter((p) => p.y !== null && p.y !== undefined);
    if (expiry.length < 2) return empty(container, opts.emptyText || "Add a leg to see the payoff.");
    const today = (opts.today || []).filter((p) => p.y !== null && p.y !== undefined);
    return mount(container, (host, width) => {
      const c = palette();
      const height = opts.height || 300;
      const m = { t: 14, r: 14, b: 30, l: 64 };
      const w = width - m.l - m.r;
      const h = height - m.t - m.b;
      const xs = expiry.map((p) => p.x);
      const x0 = Math.min(...xs);
      const x1 = Math.max(...xs);
      const ys = [...expiry, ...today].map((p) => p.y);
      const yt = ticks(Math.min(0, ...ys), Math.max(0, ...ys), 5);
      const y0 = yt[0];
      const y1 = yt[yt.length - 1];
      const X = (v) => m.l + ((v - x0) / (x1 - x0 || 1)) * w;
      const Y = (v) => m.t + h - ((v - y0) / (y1 - y0 || 1)) * h;
      const id = `p${++uid}`;

      const root = svg("svg", { viewBox: `0 0 ${width} ${height}`, width, height, class: "chart" });
      const defs = svg("defs", {}, [
        svg("clipPath", { id: `${id}-above` }, [svg("rect", { x: m.l, y: m.t, width: w, height: Math.max(0, Y(0) - m.t) })]),
        svg("clipPath", { id: `${id}-below` }, [svg("rect", { x: m.l, y: Y(0), width: w, height: Math.max(0, m.t + h - Y(0)) })]),
      ]);
      root.append(defs);

      for (const t of yt) {
        root.append(svg("line", { x1: m.l, x2: width - m.r, y1: Y(t), y2: Y(t), stroke: c.grid }));
        root.append(text(m.l - 8, Y(t) + 4, compact(t), { class: "axis", "text-anchor": "end" }));
      }
      for (const t of ticks(x0, x1, Math.max(3, Math.floor(w / 110)))) {
        if (t < x0 || t > x1) continue;
        root.append(text(X(t), height - 10, fmt(t, 0), { class: "axis", "text-anchor": "middle" }));
      }
      root.append(svg("line", { x1: m.l, x2: width - m.r, y1: Y(0), y2: Y(0), stroke: c.muted, "stroke-width": 1.2 }));

      const path = expiry.map((p, i) => `${i ? "L" : "M"}${X(p.x).toFixed(1)},${Y(p.y).toFixed(1)}`).join(" ");
      const area = `${path} L${X(x1).toFixed(1)},${Y(0).toFixed(1)} L${X(x0).toFixed(1)},${Y(0).toFixed(1)} Z`;
      root.append(svg("path", { d: area, fill: c.up, "fill-opacity": 0.16, "clip-path": `url(#${id}-above)` }));
      root.append(svg("path", { d: area, fill: c.down, "fill-opacity": 0.16, "clip-path": `url(#${id}-below)` }));
      root.append(svg("path", { d: path, fill: "none", stroke: c.up, "stroke-width": 2.4, "clip-path": `url(#${id}-above)` }));
      root.append(svg("path", { d: path, fill: "none", stroke: c.down, "stroke-width": 2.4, "clip-path": `url(#${id}-below)` }));
      if (today.length > 1) {
        const todayPath = today.map((p, i) => `${i ? "L" : "M"}${X(p.x).toFixed(1)},${Y(p.y).toFixed(1)}`).join(" ");
        root.append(svg("path", { d: todayPath, fill: "none", stroke: c.accent, "stroke-width": 1.8, "stroke-dasharray": "6 4" }));
      }
      for (const be of opts.breakevens || []) {
        if (be < x0 || be > x1) continue;
        root.append(svg("circle", { cx: X(be), cy: Y(0), r: 4.5, fill: c.warn, stroke: c.panel, "stroke-width": 2 }));
        root.append(text(X(be), Y(0) - 9, fmt(be, 0), { class: "axis", "text-anchor": "middle" }));
      }
      if (opts.spot >= x0 && opts.spot <= x1) {
        root.append(svg("line", { x1: X(opts.spot), x2: X(opts.spot), y1: m.t, y2: m.t + h, stroke: c.accent2, "stroke-dasharray": "3 3" }));
        root.append(text(X(opts.spot), m.t + 10, `Now ${fmt(opts.spot, 0)}`, { class: "axis", "text-anchor": "middle" }));
      }

      const cross = svg("line", { y1: m.t, y2: m.t + h, stroke: c.muted, "stroke-dasharray": "3 3", visibility: "hidden" });
      const dot = svg("circle", { r: 4.5, stroke: c.panel, "stroke-width": 2, visibility: "hidden" });
      root.append(cross, dot);
      const hit = svg("rect", { x: m.l, y: m.t, width: w, height: h, fill: "transparent" });
      hit.addEventListener("mousemove", (event) => {
        const box = root.getBoundingClientRect();
        const price = x0 + ((((event.clientX - box.left) * (width / box.width)) - m.l) / w) * (x1 - x0);
        let k = 0;
        for (let i = 1; i < expiry.length; i++) if (Math.abs(expiry[i].x - price) < Math.abs(expiry[k].x - price)) k = i;
        const p = expiry[k];
        cross.setAttribute("x1", X(p.x));
        cross.setAttribute("x2", X(p.x));
        dot.setAttribute("cx", X(p.x));
        dot.setAttribute("cy", Y(p.y));
        dot.setAttribute("fill", p.y >= 0 ? c.up : c.down);
        cross.setAttribute("visibility", "visible");
        dot.setAttribute("visibility", "visible");
        const rows = [["At expiry", `₹${fmt(p.y, 0)}`, p.y >= 0 ? "up" : "down"]];
        if (today[k]) rows.push(["Today (model)", `₹${fmt(today[k].y, 0)}`, today[k].y >= 0 ? "up" : "down"]);
        if (opts.spot) rows.push(["Move from now", pct(((p.x - opts.spot) / opts.spot) * 100)]);
        showTip(event, tipLines(`${opts.label || "Underlying"} at ${fmt(p.x, 0)}`, rows));
      });
      hit.addEventListener("mouseleave", () => {
        cross.setAttribute("visibility", "hidden");
        dot.setAttribute("visibility", "hidden");
        hideTip();
      });
      root.append(hit);
      host.append(root);
    });
  }

  window.Charts = { line, candles, hbars, breadth, donut, spark, heatmap, payoff, redrawAll, fmt, pct, compact, shortDate, hideTip };
})();
