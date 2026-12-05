// Tiny dependency-free SVG charts (donut + multi-series line).
const NS = "http://www.w3.org/2000/svg";
const s = (tag, attrs = {}) => {
  const el = document.createElementNS(NS, tag);
  for (const [k, v] of Object.entries(attrs)) el.setAttribute(k, String(v));
  return el;
};

export function donut(percent, { size = 150, stroke = 20, color = "#2f7bff", track = "rgba(130,150,200,.35)", label = "Used" } = {}) {
  const r = (size - stroke) / 2, c = 2 * Math.PI * r;
  const p = Math.max(0, Math.min(100, Number(percent) || 0));
  const svg = s("svg", { viewBox: `0 0 ${size} ${size}`, width: size, height: size, role: "img", "aria-label": `${p.toFixed(0)}% ${label}` });
  svg.append(s("circle", { cx: size / 2, cy: size / 2, r, fill: "none", stroke: track, "stroke-width": stroke }));
  svg.append(s("circle", { cx: size / 2, cy: size / 2, r, fill: "none", stroke: color, "stroke-width": stroke, "stroke-linecap": "butt",
    "stroke-dasharray": `${(c * p) / 100} ${c}`, transform: `rotate(-90 ${size / 2} ${size / 2})` }));
  const t1 = s("text", { x: size / 2, y: size / 2 + 2, "text-anchor": "middle", fill: "#e8eeff", "font-size": size * 0.19, "font-weight": 700 });
  t1.textContent = `${p.toFixed(0)}%`;
  const t2 = s("text", { x: size / 2, y: size / 2 + size * 0.14, "text-anchor": "middle", fill: "#8d9dc6", "font-size": size * 0.085 });
  t2.textContent = label;
  svg.append(t1, t2);
  return svg;
}

// series: [{name, color, values:[number|null]}]; values share the same length.
export function lineChart(series, { width = 520, height = 190, unit = (v) => String(v), maxHint = 0 } = {}) {
  const padL = 58, padR = 10, padT = 10, padB = 22;
  const svg = s("svg", { viewBox: `0 0 ${width} ${height}`, class: "chart", role: "img", "aria-label": series.map((x) => x.name).join(" and ") + " over time" });
  const all = series.flatMap((x) => x.values).filter((v) => v !== null && v !== undefined);
  const max = Math.max(maxHint, ...all, 1) * 1.15;
  const n = Math.max(...series.map((x) => x.values.length), 2);
  const X = (i) => padL + ((width - padL - padR) * i) / (n - 1);
  const Y = (v) => padT + (height - padT - padB) * (1 - v / max);
  for (let i = 0; i <= 3; i++) {
    const v = (max * i) / 3, y = Y(v);
    svg.append(s("line", { x1: padL, x2: width - padR, y1: y, y2: y, class: "grid-line" }));
    const t = s("text", { x: padL - 8, y: y + 4, "text-anchor": "end" });
    t.textContent = unit(v);
    svg.append(t);
  }
  for (const ser of series) {
    let d = "", pen = false;
    ser.values.forEach((v, i) => {
      if (v === null || v === undefined) { pen = false; return; }
      const nb = ser.values[i - 1] != null || ser.values[i + 1] != null; // has a neighbour to connect to
      if (!nb) svg.append(s("circle", { cx: X(i), cy: Y(v), r: 2.6, fill: ser.color })); // isolated sample -> dot
      d += `${pen ? "L" : "M"}${X(i).toFixed(1)} ${Y(v).toFixed(1)} `; pen = true;
    });
    if (d) svg.append(s("path", { d, fill: "none", stroke: ser.color, "stroke-width": 2.2, "stroke-linejoin": "round", "stroke-linecap": "round" }));
  }
  return svg;
}
