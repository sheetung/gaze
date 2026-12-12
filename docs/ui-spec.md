# 观己 · gaze 前端 UI 设计规范（v2.0 · Raycast 毛玻璃体系）

> 风格定位：**Raycast 式毛玻璃（frosted glass）+ 桌面侧栏**，半透明玻璃面片叠在柔光渐变画布上，1px 半透明描边 + 内高光阴影分层。
> 适用范围：`gaze/web/ui.html`（主面板）、`gaze/web/login.html`（登录页）、`gaze/render/templates/report.html`（独立 HTML 日报）

---

## 1. 核心原则

1. **中性画布 + 玻璃面片**：底色为低饱和中性色 + 柔和径向渐变光晕；卡片/侧栏/浮层一律半透明白（深色为半透明曜石黑）配合 `backdrop-filter` 毛玻璃，而不是不透明实色块。
2. **克制点缀**：品牌红（`--accent`）/ 暖红（`--accent-2`）只用于主操作、关键数据强调与激活态。
3. **卡片严格等高**：并排网格（KPI、双栏图表、今日主题、趋势卡）统一 `align-items: stretch`，卡片 `display: flex; flex-direction: column; height: 100%`。
4. **数据等宽**：时间、时长、百分比、计数、日期统一 `font-variant-numeric: tabular-nums`。
5. **三端同源**：主面板 / 登录页 / 导出日报共享同一套 CSS Token；`--surface`、`--surface-2`、`--line`、`--accent` 等共享 token 必须逐字一致（测试 `test_ui_spec_conformance` 静态比对主面板与登录页）。

---

## 2. Design Tokens（唯一真源）

### 2.1 色彩系统（浅色 Light / 深色 Dark，取自 `ui.html` `:root` 与 `html[data-theme="dark"]`）

| Token | 浅色模式（Light） | 深色模式（Dark） | 用途 |
| --- | --- | --- | --- |
| `--bg` | `#eaedf4` | `#090a0f` | 页面画布底色 |
| `--bg-glow` | 三束柔和径向渐变光晕（红/蓝/天蓝） | 同结构、更高饱和 | 画布背景光晕（`--bg-glow`，登录页/日报为 `--bg-grad`） |
| `--surface` | `rgba(255,255,255,.68)` | `rgba(22,24,32,.56)` | 一级玻璃面片：卡片 / 面板 / 侧栏 |
| `--surface-solid` | `#ffffff` | `#161820` | 需要不透明的场合（图表点、ECharts 背景） |
| `--surface-2` | `rgba(255,255,255,.46)` | `rgba(32,35,46,.46)` | 二级嵌套块 / 指标卡 / 折叠区 |
| `--surface-hover` | `rgba(255,255,255,.72)` | `rgba(255,255,255,.07)` | 列表项 / 导航项悬停态 |
| `--text` | `#111113` | `#f4f4f6` | 主标题、核心数值 |
| `--text-2` | `#44464e` | `#adb0bc` | 正文段落、次级标签 |
| `--muted` | `#727580` | `#777a87` | 辅助说明、时间戳、占位符 |
| `--line` | `rgba(255,255,255,.72)` | `rgba(255,255,255,.11)` | 玻璃面片描边（浅色下即高光白边） |
| `--line-strong` | `rgba(17,17,19,.13)` | `rgba(255,255,255,.18)` | 控件边框、悬停强调线 |
| `--line-soft` | `rgba(17,17,19,.06)` | `rgba(255,255,255,.06)` | 卡片内部分隔线、表行线、模态操作栏上边框 |
| `--accent` | `#e5484d` | `#ff6363` | 品牌主色（主按钮、激活态、趋势线） |
| `--accent-2` | `#ff6363` | `#ff8585` | 品牌辅色（渐变、次强调） |
| `--accent-soft` | `rgba(229,72,77,.12)` | `rgba(255,99,99,.16)` | 激活态浅底、焦点光环 |
| `--ink-btn` / `--ink-btn-text` | `#18181b` / `#ffffff` | `#ff6363` / `#ffffff` | 深色实心按钮（分段选择、开关选中） |
| `--ok` / `--ok-soft` | `#16a34a` / `rgba(22,163,74,.12)` | `#34d399` / `rgba(52,211,153,.14)` | 正向状态、强依据、上升趋势 |
| `--warn` / `--warn-soft` | `#d97706` / `rgba(217,119,6,.12)` | `#fbbf24` / `rgba(251,191,36,.14)` | 提醒、部分依据、推广提示 |

**滚动条 token（深底浅条）**

| Token | 浅色 | 深色 | 用途 |
| --- | --- | --- | --- |
| `--sb-thumb` | `rgba(17,17,19,.20)` | `rgba(255,255,255,.22)` | 滚动条滑块 |
| `--sb-thumb-hover` | `rgba(17,17,19,.36)` | `rgba(255,255,255,.38)` | 悬停加深 |

滚动条统一 `width:9px`、透明轨道、`border:2.5px solid transparent;background-clip:content-box` 形成细圆条；按下态用 `color-mix(in srgb,var(--accent) 55%,transparent)`。

### 2.2 圆角与阴影

- `--radius`: `14px`（主卡片、面板、设置区块）
- `--radius-sm`: `10px`（主题卡、日志框、二级块）
- `--radius-xs`: `7px`（小按钮、徽章、序号块）
- 弹窗 / Hero 容器：`18px ~ 20px`；胶囊标签 / 开关：`999px`
- `--blur`: 浅色 `blur(22px) saturate(180%)`，深色 `blur(24px) saturate(160%)`（毛玻璃 `backdrop-filter`）
- `--shadow`（常态玻璃高光）：`inset 0 1px 0 rgba(255,255,255,.9), 0 4px 20px -6px rgba(15,23,42,.08), 0 1px 3px rgba(15,23,42,.04)`；深色为 `inset 0 1px 0 rgba(255,255,255,.10), 0 8px 32px -12px rgba(0,0,0,.65)`
- `--shadow-lg`（浮层 / 模态）：`inset 0 1px 0 rgba(255,255,255,.95), 0 18px 44px -14px rgba(15,23,42,.18)`；深色为 `inset 0 1px 0 rgba(255,255,255,.14), 0 20px 56px -12px rgba(0,0,0,.85)`

### 2.3 字体与排版

- 正文字体：`"Inter", -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", sans-serif`
- 等宽字体：`ui-monospace, SFMono-Regular, Menlo, Consolas, monospace`
- 字号阶梯：
  - 页面主标题（Hero 日期）：`28px` / `750` / `letter-spacing: -0.025em`
  - KPI 核心数值：`20px` / `700` / `tabular-nums`
  - 区块标题（`h2`）：`16.5px` / `700`（左侧配 `3.5px × 15px` 渐变竖条）
  - 卡片标题（`h3`）：`13px` / `650`
  - 正文：`14px` / `line-height: 1.68`

---

## 3. 布局与组件标准

### 3.1 页面骨架
- **桌面端**：左侧固定 `212px` 毛玻璃侧栏（`color-mix(in srgb,var(--surface) 84%,transparent)` + `backdrop-filter:blur(20px)`）+ 右侧主内容区（自适应宽，主区 `min-width:0`）。
- **顶栏（`.topbar`）**：吸顶毛玻璃，控件统一高度，`flex-wrap` 允许换行。
- **区块间距**：大区块（`.sec`）上下间距 `28px`，网格间距统一 `14px` ~ `16px`。

### 3.2 控件尺寸
- 顶栏按钮 / 主按钮 / 日期选择器：`height: 36px`，`border-radius: 10px`
- 表单输入框 / 下拉框：`height: 38px`，`border-radius: 10px`
- 卡片内辅助按钮：`height: 30px`，`font-size: 12px`，`border-radius: 8px`
- 焦点态统一：`border-color: var(--accent); box-shadow: 0 0 0 3px var(--accent-soft);`

### 3.3 卡片与设置页
- **双栏图表（`.grid-3`）**：`grid-template-columns: 1.4fr 1fr; align-items: stretch;`，内部图表 `flex:1` 撑满。
- **视频条目卡（`.item`）**：16:9 封面（`144×81px`），一句话总结使用左侧强调线浅底块，底部操作栏使用 `1px solid var(--line-soft)` 分隔。
- **设置页**：顶部标签分页 + 右侧常驻「保存设置」栏，表单行顶对齐，短字段成对双列排布（`.f-row2`）；标签栏 `max-width:100%; overflow-x:auto`，`flex:none; white-space:nowrap`，窄屏不撑破页面。

---

## 4. ECharts 图表规范

全站图表统一由 `assets/echarts.min.js`（本地 `defer` 加载，无构建步骤）渲染，主面板不再自绘 SVG。

- **挂载/生命周期**：所有图表经 `ecMount(el, opt)` 创建；`ecSweep()` 在切日期 / 切页 / 重绘前 dispose 掉 `!el.isConnected` 的实例并 `disconnect()` 其 `ResizeObserver`；`applyTheme()` 深浅色切换后重绘当前页图表。
- **配色来源**：每次挂载用 `ecColors()` 从 `getComputedStyle(document.documentElement)` 读取 `--text/--muted/--line-soft/--accent/--accent-2/--surface-solid/--ok/--warn`，因此切主题后必须重绘才能换色。
- **Tooltip 安全**：tooltip 内动态文本（UP 名、标签、日期等）必须 `esc()` 转义；模板字符串无法转义时改用 `renderMode:"richText"`。禁止把原始数据直接拼进 HTML tooltip。
- **基础样式**：`ecTooltipBase()` 统一 `confine:true`、玻璃背景（`--surface-solid`）、1px `--line-soft` 边、圆角 10px、`backdrop-filter:blur(12px)`。
- **常见图表**：趋势面积线图（当日 + 7 日均线，axisPointer 竖线）、时段柱状（hourly）、用途/UP 环形（donut，`radius:["60%","84%"]`，padAngle 3）、领域雷达（radar，≥3 项）、周几柱状（weekday，周末高亮 `--accent`）。
- **适配**：图表容器宽度 100%，高度固定（趋势 `260px`、雷达 `200px`、环/柱 `132~165px`），`ResizeObserver` 宽度变化时 `resize()`。

**XSS / 协议注入防御**：所有来自数据的 `href` / `src` 插入必须经 `esc()` + `safeUrl()`（`safeUrl` 仅放行 `http/https`，其余返回空串）；内联缩略图 `it.thumb` 为 data URI，必须 `esc()`。

---

## 5. 响应式断点

| 断点 | 适配规则 |
| --- | --- |
| `<= 1359px` | 报告页双栏（正文 + 侧栏）收窄内边距 |
| `<= 1180px` | 画像网格由 3 列降为 2 列 |
| `<= 900px` | 侧栏收起为顶部横向可滚动导航条；主区留白收紧 |
| `<= 860px` | 双栏图表（`.grid-3`）切为单列 |
| `<= 720px` | 设置表单双列与左右标签切为单列；趋势头部换行、隐藏图例；表格横向滚动 |
| `<= 600px` | Hero 指标卡切 2 列；设置标签栏横向滚动 |
| `<= 560px` | 更紧凑的按钮/间距；二维码缩放 |

---

## 6. 安全与可访问性

- 登录口令最短 10 位（前端 `auth_password.length < 10` 拦截并提示「口令至少 10 位」，后端同口径）。
- 外链统一 `target="_blank" rel="noopener"`。
- 深/浅色切换持久化到 `localStorage["gaze-theme"]`，登录页与主面板同键。
