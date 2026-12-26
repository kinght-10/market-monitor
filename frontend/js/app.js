import { api, isStaticMode } from "./api.js";
import { renderInteractiveChart, renderSparkline } from "./charts.js";

const CATEGORY_ORDER = ["macro", "markets", "ashare", "ai_compute"];
const SOURCE_TEXT = {
  live: "实时",
  structured: "追踪",
  cached: "缓存",
  seed: "基线",
};
const STATUS_TEXT = {
  normal: "正常",
  warning: "警惕",
  critical: "危险",
  info: "提示",
};

const state = {
  tab: "all",
  q: "",
  alertsOnly: false,
  overview: null,
  indicators: [],
  categories: {},
  alerts: [],
  runs: [],
  activeCode: null,
  activeRange: "6m",
  markdownCache: "",
};

const el = {
  barometers: document.getElementById("barometers-grid"),
  sourceSummary: document.getElementById("source-summary"),
  tabs: document.getElementById("main-tabs"),
  filterControls: document.getElementById("filter-controls"),
  searchInput: document.getElementById("search-input"),
  btnAlertsOnly: document.getElementById("btn-alerts-only"),
  viewIndicators: document.getElementById("view-indicators"),
  viewCrisis: document.getElementById("view-crisis"),
  viewLogs: document.getElementById("view-logs"),
  btnRefresh: document.getElementById("btn-refresh"),
  exportDropdown: document.getElementById("export-dropdown"),
  btnExportMenu: document.getElementById("btn-export-menu"),
  exportMenu: document.getElementById("export-menu"),
  btnTheme: document.getElementById("btn-theme"),
  drawerBackdrop: document.getElementById("drawer-backdrop"),
  drawer: document.getElementById("detail-drawer"),
  btnCloseDrawer: document.getElementById("btn-close-drawer"),
  drawerRanges: document.getElementById("drawer-ranges"),
  modalBackdrop: document.getElementById("modal-backdrop"),
  reportModal: document.getElementById("report-modal"),
  btnCloseModal: document.getElementById("btn-close-modal"),
  btnCopyMd: document.getElementById("btn-copy-md"),
  copyFeedback: document.getElementById("copy-feedback"),
  reportMdContent: document.getElementById("report-markdown-content"),
  toast: document.getElementById("toast"),
};

function showToast(msg, duration = 2800) {
  el.toast.textContent = msg;
  el.toast.classList.remove("hidden");
  clearTimeout(showToast._timer);
  showToast._timer = setTimeout(() => el.toast.classList.add("hidden"), duration);
}

function formatNumber(val, decimals = 2) {
  if (val === null || val === undefined || Number.isNaN(val)) return "-";
  return Number(val).toLocaleString("zh-CN", {
    minimumFractionDigits: decimals,
    maximumFractionDigits: decimals,
  });
}

function deltaClass(delta, polarity) {
  if (!delta) return "delta-flat";
  // Domestic market habit: red up, green down for market & neutral
  if (polarity === "risk_high") {
    return delta > 0 ? "delta-up" : "delta-down";
  }
  return delta > 0 ? "delta-up" : "delta-down";
}

function sparkColorFor(item) {
  if (item.status === "critical") return "var(--crit)";
  if (item.status === "warning") return "var(--warn)";
  if (item.delta > 0) return "var(--up)";
  if (item.delta < 0) return "var(--down)";
  return "var(--accent)";
}

function badgeLabelFor(item) {
  if (item.code === "ashare_national_team_signal") {
    return item.extra?.regime || "常态潜伏";
  }
  return STATUS_TEXT[item.status] || "正常";
}

function renderBarometers() {
  if (!state.overview) return;
  const { barometers, source_breakdown, indicator_count } = state.overview;
  el.sourceSummary.textContent =
    `${indicator_count} 指标 · 实时 ${source_breakdown.live} · 追踪 ${source_breakdown.structured} · 基线 ${source_breakdown.seed}`;

  el.barometers.innerHTML = barometers
    .map(
      (b) => `
      <button type="button" class="baro-card" data-target-tab="${b.target_tab}">
        <div class="baro-top">
          <span class="baro-title">${b.title}</span>
          <span class="status-pill status-${b.status}">
            <span class="lamp-dot"></span>${b.badge}
          </span>
        </div>
        <div class="baro-value">${b.value}</div>
        <div class="baro-sub" title="${b.subtext}">${b.subtext}</div>
      </button>
    `
    )
    .join("");

  el.barometers.querySelectorAll(".baro-card").forEach((card) => {
    card.addEventListener("click", () => {
      switchTab(card.dataset.targetTab);
    });
  });
}

function renderIndicatorCard(item) {
  const valText = formatNumber(item.latest_value, item.decimals);
  const deltaSign = item.delta > 0 ? "+" : "";
  const pctSign = item.delta_pct > 0 ? "+" : "";
  const dClass = deltaClass(item.delta, item.polarity);
  const pctWidth = Math.max(4, Math.min(100, Number(item.percentile || 0)));
  const srcCls = item.source_status === "live" ? "live" : item.source_status === "structured" ? "structured" : "";

  return `
    <article class="metric-card" data-code="${item.code}" tabindex="0" role="button">
      <div class="metric-card-top">
        <div>
          <div class="metric-name">${item.name}</div>
          <div class="metric-meta-row">
            <span class="src-tag ${srcCls}">${SOURCE_TEXT[item.source_status] || "基线"}</span>
            <span>${item.frequency}</span>
            <span>${item.latest_date || "-"}</span>
          </div>
        </div>
        <span class="status-pill status-${item.status}">
          <span class="lamp-dot"></span>${badgeLabelFor(item)}
        </span>
      </div>

      <div class="metric-mid">
        <div>
          <div class="kpi-value">${valText}<span class="kpi-unit">${item.unit}</span></div>
          <div class="kpi-delta ${dClass}">
            ${deltaSign}${formatNumber(item.delta, Math.min(item.decimals, 3))}
            <span>(${pctSign}${Number(item.delta_pct || 0).toFixed(2)}%)</span>
          </div>
        </div>
        <div class="spark-wrap">
          ${renderSparkline(item.sparkline, sparkColorFor(item))}
        </div>
      </div>

      <div class="metric-footer">
        <span>历史分位 ${item.percentile != null ? `${Math.round(item.percentile)}%` : "-"}</span>
        <div class="pct-track"><div class="pct-fill" style="width:${pctWidth}%"></div></div>
      </div>
    </article>
  `;
}

function renderExecutiveConclusion() {
  const exec = state.overview?.executive_conclusion;
  const secMap = state.overview?.section_conclusions;
  if (!exec || !secMap) return "";
  const cards = CATEGORY_ORDER.map((catId) => {
    const sec = secMap[catId];
    if (!sec) return "";
    const meta = state.categories[catId] || { name: catId };
    return `
      <button type="button" class="exec-item" data-jump-tab="${catId}">
        <div class="exec-item-head">
          <span class="exec-item-title">${meta.name}</span>
          <span class="status-pill status-${sec.status}"><span class="lamp-dot"></span>${sec.badge}</span>
        </div>
        <div>${sec.headline}</div>
      </button>
    `;
  }).join("");

  const meta = exec.analysis_meta || {};
  const isAi = meta.mode === "antigravity_ai";
  const aiDate = meta.as_of_date ? ` · ${meta.as_of_date}` : "";
  const eyebrowHtml = isAi
    ? `<span class="conclusion-eyebrow-group"><span class="conclusion-eyebrow">跨市场综合研判结论</span><span class="ai-analysis-badge">${meta.source_label || "Antigravity AI 深度研判"}${aiDate}</span></span>`
    : `<span class="conclusion-eyebrow">跨市场综合研判结论（基于 44 项指标自动合成）</span>`;

  return `
    <section class="exec-conclusion" aria-label="跨市场综合研判结论">
      <div class="exec-conclusion-top">
        ${eyebrowHtml}
        <span class="status-pill status-${exec.status}"><span class="lamp-dot"></span>${exec.stance}</span>
      </div>
      <p class="exec-headline">${exec.headline}</p>
      ${exec.crisis_note ? `<p class="exec-crisis-note">${exec.crisis_note}</p>` : ""}
      <div class="exec-grid">${cards}</div>
    </section>
  `;
}

function renderSectorConclusion(catId) {
  const sec = state.overview?.section_conclusions?.[catId];
  if (!sec) return "";
  const bulletsHtml = (sec.bullets || [])
    .map((b) => `<li>${b}</li>`)
    .join("");
  const aiPill =
    sec.analysis_mode === "antigravity_ai"
      ? `<span class="ai-analysis-badge ai-analysis-badge-sm">Antigravity AI${sec.as_of_date ? ` · ${sec.as_of_date}` : ""}</span>`
      : "";
  return `
    <div class="sector-conclusion" data-conclusion-cat="${catId}">
      <div class="sector-conclusion-head">
        <span class="conclusion-eyebrow-group"><span class="conclusion-eyebrow">${sec.title}</span>${aiPill}</span>
        <span class="status-pill status-${sec.status}"><span class="lamp-dot"></span>${sec.badge}</span>
      </div>
      <p class="sector-headline">${sec.headline}</p>
      <ul class="conclusion-bullets">${bulletsHtml}</ul>
      ${sec.watchpoint ? `<div class="conclusion-watch"><strong>重点观察：</strong>${sec.watchpoint}</div>` : ""}
    </div>
  `;
}

function packSubGroupsIntoRows(subGroups) {
  const rows = [];
  let currentRow = [];
  let currentCols = 0;

  for (const [subName, subItems] of subGroups.entries()) {
    const count = subItems.length;
    if (count >= 4) {
      if (currentRow.length) {
        rows.push({ groups: currentRow, totalCols: currentCols });
        currentRow = [];
        currentCols = 0;
      }
      rows.push({
        groups: [{ name: subName, items: subItems, span: 4 }],
        totalCols: 4,
      });
    } else if (currentCols + count <= 4) {
      currentRow.push({ name: subName, items: subItems, span: count });
      currentCols += count;
      if (currentCols === 4) {
        rows.push({ groups: currentRow, totalCols: 4 });
        currentRow = [];
        currentCols = 0;
      }
    } else {
      if (currentRow.length) {
        rows.push({ groups: currentRow, totalCols: currentCols });
      }
      currentRow = [{ name: subName, items: subItems, span: count }];
      currentCols = count;
    }
  }
  if (currentRow.length) {
    rows.push({ groups: currentRow, totalCols: currentCols });
  }
  return rows;
}

function renderIndicatorsView() {
  const kw = state.q.trim().toLowerCase();
  let items = state.indicators;
  if (state.tab !== "all") {
    items = items.filter((i) => i.category === state.tab);
  }
  if (state.alertsOnly) {
    items = items.filter((i) => i.status === "warning" || i.status === "critical");
  }
  if (kw) {
    items = items.filter(
      (i) =>
        i.name.toLowerCase().includes(kw) ||
        i.code.toLowerCase().includes(kw) ||
        i.sub_category.toLowerCase().includes(kw) ||
        i.description.toLowerCase().includes(kw)
    );
  }

  if (!items.length) {
    el.viewIndicators.innerHTML = `<div class="empty-state">当前筛选条件下没有匹配的指标，请尝试清空搜索词或关闭「仅看预警」。</div>`;
    return;
  }

  const catsToShow = state.tab === "all" ? CATEGORY_ORDER : [state.tab];
  const htmlParts = [];

  // Show top-level executive conclusion banner on full overview when unfiltered
  if (state.tab === "all" && !kw && !state.alertsOnly) {
    htmlParts.push(renderExecutiveConclusion());
  }

  for (const catId of catsToShow) {
    const catItems = items.filter((i) => i.category === catId);
    if (!catItems.length) continue;
    const meta = state.categories[catId] || { name: catId, subtitle: "" };

    // Group by sub_category preserving registration order
    const subGroups = new Map();
    for (const item of catItems) {
      if (!subGroups.has(item.sub_category)) subGroups.set(item.sub_category, []);
      subGroups.get(item.sub_category).push(item);
    }

    const packedRows = packSubGroupsIntoRows(subGroups);
    const subHtml = packedRows
      .map((row) => {
        const singleCls = row.totalCols === 1 ? " is-single-row" : "";
        const groupsHtml = row.groups
          .map(
            (g) => `
              <section class="subgroup-section" data-span="${g.span}" style="--span:${g.span}">
                <div class="subcat-label">
                  <span>${g.name}</span>
                  <span class="subcat-count">${g.items.length}</span>
                </div>
                <div class="cards-grid" data-cols="${g.span}" style="--cols:${g.span}">
                  ${g.items.map(renderIndicatorCard).join("")}
                </div>
              </section>
            `
          )
          .join("");
        return `
          <div class="subgroups-row${singleCls}" data-row-cols="${row.totalCols}" style="--row-cols:${row.totalCols}">
            ${groupsHtml}
          </div>
        `;
      })
      .join("");

    htmlParts.push(`
      <div class="category-block">
        <div class="category-header">
          <div>
            <h2 class="category-title">${meta.name}（${catItems.length}）</h2>
            <p class="category-sub">${meta.subtitle}</p>
          </div>
        </div>
        ${!kw && !state.alertsOnly ? renderSectorConclusion(catId) : ""}
        <div class="subgroups-stack">${subHtml}</div>
      </div>
    `);
  }

  el.viewIndicators.innerHTML = htmlParts.join("");
  el.viewIndicators.querySelectorAll("[data-jump-tab]").forEach((btn) => {
    btn.addEventListener("click", () => switchTab(btn.dataset.jumpTab));
  });
  el.viewIndicators.querySelectorAll(".metric-card").forEach((card) => {
    const open = () => openDrawer(card.dataset.code);
    card.addEventListener("click", open);
    card.addEventListener("keydown", (e) => {
      if (e.key === "Enter" || e.key === " ") {
        e.preventDefault();
        open();
      }
    });
  });
}

function renderCrisisView() {
  const crisis = state.overview?.crisis_monitor;
  if (!crisis) return;

  const { A, B, C } = crisis.scenario_probs;
  el.viewCrisis.innerHTML = `
    <div class="crisis-hero">
      <div>
        <span class="status-pill status-${crisis.level}">
          <span class="lamp-dot"></span>升级组合信号 ${crisis.triggered_count} / ${crisis.total_conditions} 条触发
        </span>
        <h2 class="crisis-hero-title">${crisis.scenario_title}</h2>
        <p class="crisis-hero-desc">${crisis.scenario_summary}</p>
      </div>
      <div class="prob-box">
        <div class="section-label">情景概率结构参考（股市调整 ≠ 经济危机）</div>
        <div class="prob-bar">
          <div class="prob-seg-a" style="width:${A}%"></div>
          <div class="prob-seg-b" style="width:${B}%"></div>
          <div class="prob-seg-c" style="width:${C}%"></div>
        </div>
        <div class="prob-row"><span>情景 A · 行业调整</span><strong class="num">${A}%</strong></div>
        <div class="prob-row"><span>情景 B · 2000式泡沫破裂 + 浅衰退</span><strong class="num">${B}%</strong></div>
        <div class="prob-row" style="margin-bottom:0;"><span>情景 C · 信用传染 → 系统性危机</span><strong class="num">${C}%</strong></div>
      </div>
    </div>

    <div class="channels-grid">
      ${crisis.channels
        .map(
          (ch) => `
          <div class="channel-card">
            <div class="channel-head">
              <span class="channel-name">${ch.name}</span>
              <span class="status-pill status-${ch.status}"><span class="lamp-dot"></span>${ch.risk_level}</span>
            </div>
            <p class="channel-detail">${ch.detail}</p>
          </div>
        `
        )
        .join("")}
    </div>

    <div class="panel-card">
      <div class="panel-header">
        <h3 class="panel-title">局部风险升级为系统危机的 4 条组合信号（点击查看历史曲线）</h3>
        <span class="meta-pill">满足 ≥2 条进入警示，≥3 条高危</span>
      </div>
      <div class="cond-grid">
        ${crisis.conditions
          .map(
            (c) => `
            <div class="cond-item ${c.triggered ? "triggered" : ""}" data-code="${c.indicator_code}">
              <div class="cond-top">
                <span>${c.title}</span>
                <span class="status-pill status-${c.triggered ? "critical" : "normal"}">
                  <span class="lamp-dot"></span>${c.triggered ? "已触发" : "未触发"}
                </span>
              </div>
              <div class="cond-meta">当前读数：<strong class="num">${c.current_text}</strong> ｜ 触发条件：${c.threshold_text}</div>
            </div>
          `
          )
          .join("")}
      </div>
    </div>

    <div class="panel-card">
      <div class="panel-header">
        <h3 class="panel-title">六大核心危机追踪指标 · 三色预警矩阵</h3>
        <span class="meta-pill">点击任意行打开趋势抽屉</span>
      </div>
      <div class="table-wrap">
        <table class="data-table">
          <thead>
            <tr>
              <th>#</th>
              <th>核心指标</th>
              <th>当前读数</th>
              <th>🟢 正常区间</th>
              <th>🟡 警惕区间</th>
              <th>🔴 危险区间</th>
              <th>当前灯号</th>
            </tr>
          </thead>
          <tbody>
            ${crisis.core_rows
              .map(
                (r) => `
                <tr class="clickable" data-code="${r.indicator_code}">
                  <td class="num"><strong>${r.num}</strong></td>
                  <td><strong>${r.name}</strong></td>
                  <td class="num"><strong>${r.value_text}</strong></td>
                  <td>${r.green}</td>
                  <td>${r.yellow}</td>
                  <td>${r.red}</td>
                  <td>
                    <span class="status-pill status-${r.lamp}">
                      <span class="lamp-dot"></span>${STATUS_TEXT[r.lamp] || "正常"}
                    </span>
                  </td>
                </tr>
              `
              )
              .join("")}
          </tbody>
        </table>
      </div>
    </div>
  `;

  el.viewCrisis.querySelectorAll("[data-code]").forEach((node) => {
    node.addEventListener("click", () => openDrawer(node.dataset.code));
  });
}

function renderLogsView() {
  const alertsHtml = state.alerts.length
    ? `
      <div class="table-wrap">
        <table class="data-table">
          <thead>
            <tr>
              <th>级别</th>
              <th>指标</th>
              <th>告警标题</th>
              <th>触发说明</th>
              <th>日期</th>
            </tr>
          </thead>
          <tbody>
            ${state.alerts
              .map(
                (a) => `
                <tr class="clickable" data-code="${a.indicator_code}">
                  <td><span class="status-pill status-${a.severity}"><span class="lamp-dot"></span>${STATUS_TEXT[a.severity] || a.severity}</span></td>
                  <td><strong>${a.indicator_name}</strong></td>
                  <td>${a.title}</td>
                  <td>${a.message}</td>
                  <td class="num">${a.obs_date}</td>
                </tr>
              `
              )
              .join("")}
          </tbody>
        </table>
      </div>
    `
    : `<div class="empty-state">当前无活跃阈值告警。</div>`;

  const runsHtml = state.runs.length
    ? `
      <div class="table-wrap">
        <table class="data-table">
          <thead>
            <tr>
              <th>Run #</th>
              <th>触发方式</th>
              <th>采集范围</th>
              <th>状态</th>
              <th>实时 / 追踪 / 基线</th>
              <th>告警数</th>
              <th>开始时间 (UTC)</th>
            </tr>
          </thead>
          <tbody>
            ${state.runs
              .map(
                (r) => `
                <tr>
                  <td class="num">#${r.id}</td>
                  <td>${r.trigger_type}</td>
                  <td>${r.scope}</td>
                  <td><span class="status-pill status-${r.status === "completed" || r.status === "partial_live" ? "normal" : "warning"}">${r.status}</span></td>
                  <td class="num">${r.live_count} / ${r.structured_count} / ${r.fallback_count}</td>
                  <td class="num">${r.alerts_count}</td>
                  <td class="num">${(r.started_at || "").replace("T", " ").slice(0, 19)}</td>
                </tr>
              `
              )
              .join("")}
          </tbody>
        </table>
      </div>
    `
    : `<div class="empty-state">暂无运行记录。</div>`;

  el.viewLogs.innerHTML = `
    <div class="panel-card">
      <div class="panel-header">
        <h3 class="panel-title">活跃阈值告警列表（${state.alerts.length}）</h3>
        <span class="meta-pill">点击告警行查看历史趋势</span>
      </div>
      ${alertsHtml}
    </div>

    <div class="panel-card">
      <div class="panel-header">
        <h3 class="panel-title">${
          isStaticMode()
            ? "自动化调度与采集运行日志（GitHub Actions 定时抓取发布）"
            : `自动化调度与采集运行日志（每 ${state.overview?.refresh_interval_minutes || 60} 分钟自动执行）`
        }</h3>
        ${
          isStaticMode()
            ? `<span class="meta-pill">快照构建时间 ${(state.overview?.generated_at || "").replace("T", " ").slice(0, 19)} UTC</span>`
            : `<div style="display:flex;gap:8px;flex-wrap:wrap;">
                <button type="button" class="btn btn-secondary" data-scope-refresh="macro">刷新宏观</button>
                <button type="button" class="btn btn-secondary" data-scope-refresh="markets">刷新金融</button>
                <button type="button" class="btn btn-secondary" data-scope-refresh="ashare">刷新A股</button>
                <button type="button" class="btn btn-secondary" data-scope-refresh="ai_compute">刷新AI算力</button>
              </div>`
        }
      </div>
      ${runsHtml}
    </div>
  `;

  el.viewLogs.querySelectorAll("[data-code]").forEach((row) => {
    row.addEventListener("click", () => openDrawer(row.dataset.code));
  });
  el.viewLogs.querySelectorAll("[data-scope-refresh]").forEach((btn) => {
    btn.addEventListener("click", () => handleRefresh(btn.dataset.scopeRefresh));
  });
}

function renderActiveView() {
  const isIndicatorTab = ["all", "macro", "markets", "ashare", "ai_compute"].includes(state.tab);
  el.filterControls.classList.toggle("hidden", !isIndicatorTab);
  el.viewIndicators.classList.toggle("hidden", !isIndicatorTab);
  el.viewCrisis.classList.toggle("hidden", state.tab !== "crisis");
  el.viewLogs.classList.toggle("hidden", state.tab !== "logs");

  if (isIndicatorTab) renderIndicatorsView();
  if (state.tab === "crisis") renderCrisisView();
  if (state.tab === "logs") renderLogsView();
}

function switchTab(tabId) {
  state.tab = tabId;
  el.tabs.querySelectorAll(".tab-btn").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.tab === tabId);
  });
  renderActiveView();
}

async function openDrawer(code, range = state.activeRange) {
  state.activeCode = code;
  state.activeRange = range;
  el.drawerBackdrop.classList.remove("hidden");
  el.drawer.classList.remove("hidden");

  el.drawerRanges.querySelectorAll(".range-btn").forEach((b) => {
    b.classList.toggle("active", b.dataset.range === range);
  });

  try {
    const data = await api.getIndicatorHistory(code, range);
    const ind = data.indicator;
    const catName = state.categories[ind.category]?.name || ind.category;

    document.getElementById("drawer-eyebrow").textContent = `${catName} · ${ind.sub_category} · ${ind.code}`;
    document.getElementById("drawer-title").textContent = ind.name;
    document.getElementById("drawer-value").innerHTML = `${formatNumber(ind.latest_value, ind.decimals)} <span class="kpi-unit">${ind.unit}</span>`;
    document.getElementById("drawer-submeta").textContent = `最新日期 ${ind.latest_date} · ${ind.frequency} · 来源状态：${SOURCE_TEXT[ind.source_status] || ind.source_status}`;

    const badge = document.getElementById("drawer-status-badge");
    badge.className = `status-pill status-${ind.status}`;
    badge.innerHTML = `<span class="lamp-dot"></span>${badgeLabelFor(ind)}`;

    document.getElementById("drawer-deltas").innerHTML = `
      <div class="delta-box">
        <div class="delta-box-label">较上期变化</div>
        <div class="delta-box-val num ${deltaClass(ind.delta, ind.polarity)}">${ind.delta > 0 ? "+" : ""}${formatNumber(ind.delta, ind.decimals)} (${ind.delta_pct > 0 ? "+" : ""}${Number(ind.delta_pct || 0).toFixed(2)}%)</div>
      </div>
      <div class="delta-box">
        <div class="delta-box-label">近 1 个月变化</div>
        <div class="delta-box-val num">${ind.delta_1m != null ? `${ind.delta_1m > 0 ? "+" : ""}${formatNumber(ind.delta_1m, ind.decimals)}` : "-"}</div>
      </div>
      <div class="delta-box">
        <div class="delta-box-label">近 3 个月涨跌</div>
        <div class="delta-box-val num">${ind.delta_3m_pct != null ? `${ind.delta_3m_pct > 0 ? "+" : ""}${Number(ind.delta_3m_pct).toFixed(2)}%` : "-"}</div>
      </div>
    `;

    const chartBox = document.getElementById("drawer-chart-container");
    renderInteractiveChart(chartBox, data.points, {
      decimals: ind.decimals,
      unit: ind.unit,
      refLine: ind.thresholds?.ref_line ?? null,
      statusColor: sparkColorFor(ind),
    });

    document.getElementById("drawer-stats-row").innerHTML = `
      <span>区间最低：<strong class="num">${formatNumber(data.stats.min, ind.decimals)} ${ind.unit}</strong></span>
      <span>区间均值：<strong class="num">${formatNumber(data.stats.avg, ind.decimals)} ${ind.unit}</strong></span>
      <span>区间最高：<strong class="num">${formatNumber(data.stats.max, ind.decimals)} ${ind.unit}</strong></span>
    `;

    const pct = Math.max(0, Math.min(100, Number(ind.percentile || 0)));
    document.getElementById("drawer-percentile-block").innerHTML = `
      <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;">
        <span class="section-label">当前状态与历史分位</span>
        <strong class="num">${pct.toFixed(1)}% 分位</strong>
      </div>
      <div class="pct-track" style="max-width:none;height:8px;margin-bottom:8px;">
        <div class="pct-fill" style="width:${pct}%"></div>
      </div>
      <div style="font-size:12.5px;color:var(--text-secondary);">${ind.status_reason}</div>
    `;

    // Render extra structured metadata (e.g. National Team 7-ETF turnover, CoreWeave yield, Capex guidance)
    const extraBlock = document.getElementById("drawer-extra-block");
    const extra = ind.extra || {};
    const extraKeys = Object.keys(extra);
    if (extraKeys.length > 0) {
      extraBlock.classList.remove("hidden");
      const kvItems = [];
      for (const [k, v] of Object.entries(extra)) {
        if (k === "top_etfs_yi" && v && typeof v === "object") {
          for (const [etfName, amt] of Object.entries(v)) {
            kvItems.push(`<div class="extra-kv"><div class="delta-box-label">${etfName}</div><strong class="num">${amt} 亿元</strong></div>`);
          }
        } else if (typeof v === "object") {
          kvItems.push(`<div class="extra-kv"><div class="delta-box-label">${k}</div><strong>${JSON.stringify(v)}</strong></div>`);
        } else {
          const labelMap = {
            total_turnover_yi: "7只宽基ETF合计成交",
            ma20_turnover_yi: "近20日均量",
            raw_vol_ratio: "原始成交放量倍数",
            csi300_pct_chg: "当日沪深300涨跌(%)",
            regime: "国家队状态判定",
            unsecured_yield_pct: "无担保债收益率(%)",
            bond_spread_bp: "无担保债利差(bp)",
            guidance_note: "基本面与指引备注",
            status_note: "信用状态备注",
            bkx_1m_pct: "KBW银行近1月(%)",
            spx_1m_pct: "标普500近1月(%)",
            kre_1m_pct: "地区银行KRE近1月(%)",
          };
          kvItems.push(`<div class="extra-kv"><div class="delta-box-label">${labelMap[k] || k}</div><strong class="num">${v}</strong></div>`);
        }
      }
      extraBlock.innerHTML = `<div class="section-label">结构化明细与成分拆解</div><div class="extra-kv-list">${kvItems.join("")}</div>`;
    } else {
      extraBlock.classList.add("hidden");
    }

    document.getElementById("drawer-desc").textContent = ind.description;
    document.getElementById("drawer-formula").textContent = `口径 / 阈值：${ind.formula_or_note}`;
    document.getElementById("drawer-source").textContent = `数据源：${ind.source_name}`;
  } catch (err) {
    showToast(`加载指标详情失败：${err.message}`);
  }
}

function closeDrawer() {
  el.drawerBackdrop.classList.add("hidden");
  el.drawer.classList.add("hidden");
}

async function openMarkdownModal() {
  el.modalBackdrop.classList.remove("hidden");
  el.reportModal.classList.remove("hidden");
  el.copyFeedback.textContent = "";
  const dlLink = document.getElementById("btn-download-md");
  if (dlLink) dlLink.href = api.getExportUrl("markdown");
  el.reportMdContent.textContent = "正在生成投研日报…";
  try {
    const md = await api.getMarkdownReport();
    state.markdownCache = md;
    el.reportMdContent.textContent = md;
  } catch (err) {
    el.reportMdContent.textContent = `生成失败：${err.message}`;
  }
}

function closeModal() {
  el.modalBackdrop.classList.add("hidden");
  el.reportModal.classList.add("hidden");
}

async function loadAllData(cacheBust = false) {
  const [overview, indRes, alertsRes, runsRes] = await Promise.all([
    api.getOverview(cacheBust),
    api.getIndicators({}, cacheBust),
    api.getAlerts(cacheBust),
    api.getRuns(20, cacheBust),
  ]);
  state.overview = overview;
  state.indicators = indRes.items;
  state.categories = Object.fromEntries(indRes.categories.map((c) => [c.id, c]));
  state.alerts = alertsRes.items;
  state.runs = runsRes.items;

  // Update tab counts
  document.getElementById("tab-all").textContent = `全量总览 (${indRes.total})`;
  document.getElementById("tab-logs").textContent = `告警与任务日志 (${alertsRes.total})`;
  for (const cat of overview.categories) {
    const tabEl = document.getElementById(`tab-${cat.id}`);
    if (tabEl) tabEl.textContent = `${cat.name} (${cat.total})`;
  }

  renderBarometers();
  renderActiveView();
}

async function handleRefresh(scope = "all") {
  el.btnRefresh.classList.add("loading");
  el.btnRefresh.disabled = true;
  try {
    const result = await api.triggerRefresh(scope);
    await loadAllData(true);
    if (result.static_mode || result.skipped) {
      showToast(result.message);
    } else {
      showToast(
        `刷新完成 (#${result.run_id})：实时 ${result.live_count} · 结构化 ${result.structured_count} · 缓存/基线 ${result.fallback_count}`
      );
    }
  } catch (err) {
    showToast(`刷新失败：${err.message}`);
  } finally {
    el.btnRefresh.classList.remove("loading");
    el.btnRefresh.disabled = false;
  }
}

function initTheme() {
  const saved = localStorage.getItem("mp_theme") || "light";
  document.documentElement.setAttribute("data-theme", saved);
  el.btnTheme.textContent = saved === "dark" ? "亮色" : "暗色";
}

function bindEvents() {
  el.tabs.querySelectorAll(".tab-btn").forEach((btn) => {
    btn.addEventListener("click", () => switchTab(btn.dataset.tab));
  });

  el.searchInput.addEventListener("input", (e) => {
    state.q = e.target.value;
    renderIndicatorsView();
  });

  el.btnAlertsOnly.addEventListener("click", () => {
    state.alertsOnly = !state.alertsOnly;
    el.btnAlertsOnly.setAttribute("aria-pressed", String(state.alertsOnly));
    renderIndicatorsView();
  });

  el.btnRefresh.addEventListener("click", () => handleRefresh("all"));

  // Export dropdown
  el.btnExportMenu.addEventListener("click", (e) => {
    e.stopPropagation();
    const open = el.exportDropdown.classList.toggle("open");
    el.btnExportMenu.setAttribute("aria-expanded", String(open));
  });
  document.addEventListener("click", () => {
    el.exportDropdown.classList.remove("open");
    el.btnExportMenu.setAttribute("aria-expanded", "false");
  });
  el.exportMenu.querySelectorAll(".dropdown-item").forEach((item) => {
    item.addEventListener("click", () => {
      const fmt = item.dataset.export;
      el.exportDropdown.classList.remove("open");
      if (fmt === "markdown") {
        openMarkdownModal();
      } else {
        const link = document.createElement("a");
        link.href = api.getExportUrl(fmt);
        link.download = `market_monitor.${fmt}`;
        document.body.appendChild(link);
        link.click();
        link.remove();
        showToast(`正在下载 ${fmt.toUpperCase()} 报告…`);
      }
    });
  });

  // Theme toggle
  el.btnTheme.addEventListener("click", () => {
    const cur = document.documentElement.getAttribute("data-theme");
    const next = cur === "dark" ? "light" : "dark";
    document.documentElement.setAttribute("data-theme", next);
    localStorage.setItem("mp_theme", next);
    el.btnTheme.textContent = next === "dark" ? "亮色" : "暗色";
  });

  // Drawer close & range buttons
  el.btnCloseDrawer.addEventListener("click", closeDrawer);
  el.drawerBackdrop.addEventListener("click", closeDrawer);
  el.drawerRanges.querySelectorAll(".range-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      if (state.activeCode) openDrawer(state.activeCode, btn.dataset.range);
    });
  });

  // Modal close & copy
  el.btnCloseModal.addEventListener("click", closeModal);
  el.modalBackdrop.addEventListener("click", closeModal);
  el.btnCopyMd.addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText(state.markdownCache);
      el.copyFeedback.textContent = "已复制到剪贴板";
    } catch {
      el.copyFeedback.textContent = "复制受限，请直接点击右侧下载 .md 文件";
    }
  });

  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      closeDrawer();
      closeModal();
    }
  });
}

async function boot() {
  initTheme();
  bindEvents();
  try {
    await loadAllData();
  } catch (err) {
    el.viewIndicators.innerHTML = `<div class="empty-state">加载监控数据失败：${err.message}</div>`;
  }
}

boot();
