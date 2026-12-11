/**
 * Zero-dependency precision SVG chart renderer for sparklines and interactive trend charts.
 */

export function renderSparkline(points, strokeColor = "var(--accent)") {
  if (!points || points.length < 2) {
    return `<svg viewBox="0 0 96 36" width="96" height="36"></svg>`;
  }
  const w = 96;
  const h = 36;
  const pad = 3;
  const vals = points.map((p) => p.value);
  const min = Math.min(...vals);
  const max = Math.max(...vals);
  const span = max - min || 1;

  const coords = points.map((p, i) => {
    const x = pad + (i / (points.length - 1)) * (w - pad * 2);
    const y = h - pad - ((p.value - min) / span) * (h - pad * 2);
    return [x, y];
  });

  const linePath = coords
    .map(([x, y], i) => `${i === 0 ? "M" : "L"}${x.toFixed(1)},${y.toFixed(1)}`)
    .join(" ");
  const areaPath = `${linePath} L${coords[coords.length - 1][0].toFixed(1)},${h} L${coords[0][0].toFixed(1)},${h} Z`;
  const [lx, ly] = coords[coords.length - 1];

  return `
    <svg viewBox="0 0 ${w} ${h}" width="${w}" height="${h}" aria-hidden="true">
      <path d="${areaPath}" fill="${strokeColor}" fill-opacity="0.10"></path>
      <path d="${linePath}" fill="none" stroke="${strokeColor}" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round"></path>
      <circle cx="${lx.toFixed(1)}" cy="${ly.toFixed(1)}" r="2.4" fill="${strokeColor}"></circle>
    </svg>
  `;
}

export function renderInteractiveChart(container, points, { decimals = 2, unit = "", refLine = null, statusColor = "var(--accent)" } = {}) {
  container.innerHTML = "";
  if (!points || points.length < 2) {
    container.innerHTML = `<div class="empty-state" style="padding:70px 12px;">暂无足够历史点绘制趋势图</div>`;
    return;
  }

  const width = Math.max(320, container.clientWidth || 480);
  const height = 224;
  const padL = 52;
  const padR = 14;
  const padT = 16;
  const padB = 28;
  const plotW = width - padL - padR;
  const plotH = height - padT - padB;

  const vals = points.map((p) => p.value);
  let minVal = Math.min(...vals);
  let maxVal = Math.max(...vals);
  if (refLine !== null && refLine !== undefined && Number.isFinite(refLine)) {
    minVal = Math.min(minVal, refLine);
    maxVal = Math.max(maxVal, refLine);
  }
  const margin = (maxVal - minVal) * 0.12 || Math.abs(maxVal) * 0.05 || 1;
  minVal -= margin;
  maxVal += margin;
  const span = maxVal - minVal || 1;

  const xOf = (idx) => padL + (idx / (points.length - 1)) * plotW;
  const yOf = (v) => padT + plotH - ((v - minVal) / span) * plotH;

  const coords = points.map((p, i) => ({ x: xOf(i), y: yOf(p.value), ...p }));
  const linePath = coords
    .map((c, i) => `${i === 0 ? "M" : "L"}${c.x.toFixed(1)},${c.y.toFixed(1)}`)
    .join(" ");
  const areaPath = `${linePath} L${coords[coords.length - 1].x.toFixed(1)},${(padT + plotH).toFixed(1)} L${coords[0].x.toFixed(1)},${(padT + plotH).toFixed(1)} Z`;

  // Horizontal gridlines (4 ticks)
  let gridSvg = "";
  for (let i = 0; i <= 3; i++) {
    const frac = i / 3;
    const val = maxVal - frac * span;
    const y = padT + frac * plotH;
    gridSvg += `
      <line x1="${padL}" y1="${y.toFixed(1)}" x2="${width - padR}" y2="${y.toFixed(1)}" stroke="var(--border)" stroke-dasharray="2,3" stroke-width="1" />
      <text x="${padL - 8}" y="${(y + 4).toFixed(1)}" text-anchor="end" fill="var(--text-muted)" font-size="10.5" font-family="var(--font-mono)">${val.toFixed(decimals)}</text>
    `;
  }

  // X-axis labels (first, middle, last)
  const labelIndices = [0, Math.floor((points.length - 1) / 2), points.length - 1];
  let xLabelsSvg = "";
  for (const idx of labelIndices) {
    const pt = coords[idx];
    const anchor = idx === 0 ? "start" : idx === points.length - 1 ? "end" : "middle";
    xLabelsSvg += `
      <text x="${pt.x.toFixed(1)}" y="${height - 7}" text-anchor="${anchor}" fill="var(--text-muted)" font-size="10.5" font-family="var(--font-mono)">${pt.date.slice(2)}</text>
    `;
  }

  // Threshold reference line
  let refSvg = "";
  if (refLine !== null && refLine !== undefined && Number.isFinite(refLine)) {
    const ry = yOf(refLine);
    if (ry >= padT && ry <= padT + plotH) {
      refSvg = `
        <line x1="${padL}" y1="${ry.toFixed(1)}" x2="${width - padR}" y2="${ry.toFixed(1)}" stroke="var(--warn)" stroke-width="1.2" stroke-dasharray="5,4" />
        <text x="${padL + 6}" y="${Math.max(padT + 10, ry - 4).toFixed(1)}" text-anchor="start" fill="var(--warn)" stroke="var(--surface)" stroke-width="3" paint-order="stroke" font-size="10" font-weight="600">阈值 ${refLine}</text>
      `;
    }
  }

  const gradId = `grad_${Math.random().toString(36).slice(2, 8)}`;
  const svgHtml = `
    <svg viewBox="0 0 ${width} ${height}" width="100%" height="${height}" class="trend-svg">
      <defs>
        <linearGradient id="${gradId}" x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stop-color="${statusColor}" stop-opacity="0.22"></stop>
          <stop offset="100%" stop-color="${statusColor}" stop-opacity="0.01"></stop>
        </linearGradient>
      </defs>
      ${gridSvg}
      ${refSvg}
      <path d="${areaPath}" fill="url(#${gradId})"></path>
      <path d="${linePath}" fill="none" stroke="${statusColor}" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"></path>
      <line class="hover-line" x1="0" y1="${padT}" x2="0" y2="${padT + plotH}" stroke="var(--text-muted)" stroke-width="1" stroke-dasharray="3,3" style="display:none;"></line>
      <circle class="hover-dot" cx="0" cy="0" r="4" fill="${statusColor}" stroke="var(--surface)" stroke-width="2" style="display:none;"></circle>
      ${xLabelsSvg}
      <rect class="hover-overlay" x="${padL}" y="${padT}" width="${plotW}" height="${plotH}" fill="transparent" style="cursor:crosshair;"></rect>
    </svg>
    <div class="chart-tooltip hidden"></div>
  `;

  container.innerHTML = svgHtml;
  const svg = container.querySelector("svg");
  const overlay = container.querySelector(".hover-overlay");
  const hoverLine = container.querySelector(".hover-line");
  const hoverDot = container.querySelector(".hover-dot");
  const tooltip = container.querySelector(".chart-tooltip");

  overlay.addEventListener("mousemove", (evt) => {
    const rect = svg.getBoundingClientRect();
    const relX = ((evt.clientX - rect.left) / rect.width) * width;
    const clamped = Math.max(padL, Math.min(width - padR, relX));
    const ratio = (clamped - padL) / plotW;
    const idx = Math.max(0, Math.min(coords.length - 1, Math.round(ratio * (coords.length - 1))));
    const pt = coords[idx];

    hoverLine.style.display = "block";
    hoverLine.setAttribute("x1", pt.x.toFixed(1));
    hoverLine.setAttribute("x2", pt.x.toFixed(1));
    hoverDot.style.display = "block";
    hoverDot.setAttribute("cx", pt.x.toFixed(1));
    hoverDot.setAttribute("cy", pt.y.toFixed(1));

    tooltip.classList.remove("hidden");
    tooltip.innerHTML = `<strong>${pt.value.toFixed(decimals)} ${unit}</strong> · ${pt.date}`;

    const tipX = (pt.x / width) * rect.width;
    const tipY = (pt.y / height) * rect.height;
    const left = tipX > rect.width * 0.62 ? tipX - tooltip.offsetWidth - 10 : tipX + 10;
    const top = Math.max(6, tipY - 30);
    tooltip.style.left = `${Math.max(4, left)}px`;
    tooltip.style.top = `${top}px`;
  });

  overlay.addEventListener("mouseleave", () => {
    hoverLine.style.display = "none";
    hoverDot.style.display = "none";
    tooltip.classList.add("hidden");
  });
}
