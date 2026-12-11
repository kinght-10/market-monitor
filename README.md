# MarketPulse — 宏观・金融・A股・AI算力・危机传导 自动化指标监控系统

支持 **GitHub Actions + GitHub Pages（零服务器成本）** 与 **FastAPI + SQLite + Docker（全栈自托管）** 双模式运行的跨市场投研监控工作流，覆盖 **44 项核心指标 + 5 大顶层综合晴雨表 + 经济危机 4/4 升级组合信号矩阵**，全免费公开数据源，零 API Key 开箱即用。

## 核心能力

1. **四大维度 44 项指标全覆盖**
   - **宏观经济 (11)**：中国 PMI/CPI/PPI/M2-M1剪刀差/社融、美国 CPI/失业率/初请失业金4周均值/萨姆规则、美债10Y-2Y利差、韩台半导体出口同比
   - **金融市场 (13)**：美债10Y、中债10Y、中美利差、DXY、离岸人民币、**布伦特原油**、黄金、铜金比、VIX、高收益债利差 HY OAS、NFCI、KBW银行 vs 标普500 1M相对强弱、私募信贷 BDC 景气指数
   - **A股股市 (10)**：上证/沪深300/科创50、大小盘风格比、沪深300 PE-TTM、股债性价比 ERP、两市成交额、上涨家数占比、融资余额、**A股国家队宽基ETF组合信号（7只核心宽基ETF放量倍数与量价托底状态）**
   - **AI算力与信用链 (10)**：北美四大云厂季度 Capex、台积电月度营收同比、费城半导体 SOX、NVDA、海外算力基建篮子、A股光模块/CPO篮子、A股国产算力篮子、H100 云端租价、OpenRouter 旗舰 LLM Token 成本指数、**CoreWeave / 新兴云 5Y CDS 信用利差**
2. **危机传导专题监测**：自动追踪实体/财富/信用三条通道、6 大三色灯号及 4 条升级组合条件（0/4 ~ 4/4）。
3. **双部署形态无缝切换**：同一套前端自动识别静态托管（GitHub Pages / Cloudflare Pages）与动态后端（FastAPI）。
4. **一键报告导出**：支持导出 **CSV（Excel 兼容 UTF-8 BOM）**、**JSON 完整快照** 与 **Markdown 投研日报**（含在线预览与一键复制）。

---

## 部署方式一：零服务器成本 · GitHub Actions + GitHub Pages（推荐）

内置工作流 `.github/workflows/update-and-deploy.yml` 会在每个交易日自动抓取 3 次（北京时间 08:00 美股收盘后 / 16:00 A股收盘后 / 22:00 欧美盘）以及每周日早间自动更新，并自动缓存 SQLite 历史库、导出静态站点发布到 GitHub Pages。

### 3 步上线：
1. 将本仓库推送到您的 GitHub 仓库（分支 `main`）。
2. 打开 GitHub 仓库 → **Settings → Pages → Build and deployment → Source**，选择 **GitHub Actions**。
3. 打开 **Actions** 标签页，手动点击 **Update MarketPulse Data & Deploy Pages → Run workflow** 完成首次实时抓取与发布；此后即可按计划自动更新，并获得永久免费 HTTPS 访问地址：`https://<你的用户名>.github.io/<仓库名>/`。

> **Cloudflare Pages 部署**：直接关联仓库，Build command 填 `pip install -r requirements.txt && python3 backend/scripts/build_static_site.py --output dist`，Output directory 填 `dist` 即可。

### 本地预览静态构建产物：
```bash
python3 backend/scripts/build_static_site.py --output dist
# 离线测试可加 --offline
python3 -m http.server 8080 -d dist
```

---

## 部署方式二：Docker Compose 全栈自托管

适合拥有自有服务器/NAS、希望网页端随时点击「立即刷新」实时抓取的用户：

```bash
cp .env.example .env
docker compose up -d --build
```

启动后访问 `http://<服务器IP>:8000`。历史数据持久化在 `./data/market_monitor.db`。

## 部署方式三：本地 Python 直接运行

```bash
pip install -r requirements.txt
uvicorn backend.app.main:app --host 0.0.0.0 --port 8000
```

## 季度/月度基本面与信用读数维护

CoreWeave 5Y CDS、北美四大云厂季度 Capex、台积电月度营收与韩台芯片出口保存在 `config/ai_fundamentals.json`。在 GitHub 网页端直接编辑并提交该文件即可自动触发 Actions 重新构建发布（或在 Docker 版点击「立即刷新」热加载）。

## 运行自动化测试

```bash
python3 -m unittest discover -s tests -v
```
