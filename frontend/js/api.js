const JSON_HEADERS = { "Content-Type": "application/json" };

const RANGE_DAYS = {
  "1m": 32,
  "3m": 95,
  "6m": 185,
  "1y": 370,
  all: null,
};

export function isStaticMode() {
  return Boolean(window.__MP_STATIC__);
}

async function requestJson(url, options = {}) {
  const resp = await fetch(url, options);
  if (!resp.ok) {
    const text = await resp.text();
    throw new Error(`HTTP ${resp.status}: ${text.slice(0, 160)}`);
  }
  return resp.json();
}

function sliceStaticSeries(points, rangeKey) {
  if (!points || !points.length) return [];
  const days = RANGE_DAYS[rangeKey];
  if (!days) return points;
  const latestDate = new Date(`${points[points.length - 1].date}T00:00:00Z`);
  const cutoffMs = latestDate.getTime() - days * 86400 * 1000;
  const filtered = points.filter((p) => new Date(`${p.date}T00:00:00Z`).getTime() >= cutoffMs);
  if (filtered.length < 3 && points.length >= 3) {
    return points.slice(-Math.min(6, points.length));
  }
  return filtered;
}

function computeStats(points, decimals = 2) {
  if (!points.length) return { min: null, max: null, avg: null, count: 0 };
  const vals = points.map((p) => Number(p.value));
  const min = Math.min(...vals);
  const max = Math.max(...vals);
  const avg = vals.reduce((a, b) => a + b, 0) / vals.length;
  const round = (v) => Number(v.toFixed(decimals));
  return { min: round(min), max: round(max), avg: round(avg), count: vals.length };
}

export const api = {
  getOverview(cacheBust = false) {
    if (isStaticMode()) {
      const qs = cacheBust ? `?t=${Date.now()}` : "";
      return requestJson(`./data/overview.json${qs}`);
    }
    return requestJson("/api/overview");
  },

  getIndicators({ category = "all", q = "", alertsOnly = false } = {}, cacheBust = false) {
    if (isStaticMode()) {
      const qs = cacheBust ? `?t=${Date.now()}` : "";
      return requestJson(`./data/indicators.json${qs}`);
    }
    const params = new URLSearchParams();
    if (category && category !== "all") params.set("category", category);
    if (q.trim()) params.set("q", q.trim());
    if (alertsOnly) params.set("alerts_only", "true");
    return requestJson(`/api/indicators?${params.toString()}`);
  },

  async getIndicatorHistory(code, range = "6m") {
    if (isStaticMode()) {
      const full = await requestJson(`./data/history/${encodeURIComponent(code)}.json`);
      const sliced = sliceStaticSeries(full.points || [], range);
      const decimals = full.indicator?.decimals ?? 2;
      return {
        indicator: full.indicator,
        range,
        stats: computeStats(sliced, decimals),
        points: sliced,
      };
    }
    return requestJson(`/api/indicators/${encodeURIComponent(code)}/history?range=${encodeURIComponent(range)}`);
  },

  getCrisisMonitor() {
    if (isStaticMode()) return requestJson("./data/crisis-monitor.json");
    return requestJson("/api/crisis-monitor");
  },

  getAlerts(cacheBust = false) {
    if (isStaticMode()) {
      const qs = cacheBust ? `?t=${Date.now()}` : "";
      return requestJson(`./data/alerts.json${qs}`);
    }
    return requestJson("/api/alerts");
  },

  getRuns(limit = 20, cacheBust = false) {
    if (isStaticMode()) {
      const qs = cacheBust ? `?t=${Date.now()}` : "";
      return requestJson(`./data/runs.json${qs}`);
    }
    return requestJson(`/api/jobs/runs?limit=${limit}`);
  },

  triggerRefresh(scope = "all") {
    if (isStaticMode()) {
      return Promise.resolve({
        static_mode: true,
        skipped: false,
        message: "已重新加载最新静态快照（数据由 GitHub Actions 按计划自动抓取更新）",
      });
    }
    return requestJson("/api/jobs/refresh", {
      method: "POST",
      headers: JSON_HEADERS,
      body: JSON.stringify({ scope }),
    });
  },

  getExportUrl(fmt) {
    if (isStaticMode()) {
      if (fmt === "csv") return "./data/exports/market_monitor.csv";
      if (fmt === "json") return "./data/exports/market_monitor.json";
      return "./data/exports/market_daily_report.md";
    }
    return `/api/export/${fmt}?download=true`;
  },

  async getMarkdownReport() {
    const url = isStaticMode()
      ? `./data/exports/market_daily_report.md?t=${Date.now()}`
      : "/api/export/markdown?download=false";
    const resp = await fetch(url);
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    return resp.text();
  },
};
