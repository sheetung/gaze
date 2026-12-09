# 观己 · gaze 前端 UI 设计规范（v1.0）

> 风格定位：**现代极简刊物风（Linear / Apple 质感）**  
> 适用范围：`gaze/web/ui.html`（主面板）、`gaze/web/login.html`（登录页）、`gaze/render/templates/report.html`（独立 HTML 日报）

---

## 1. 核心原则

1. **中性底色，克制点缀**：大面积使用低饱和中性灰白（浅色）或深曜石黑（深色），玫瑰粉（`--accent`）与靛蓝（`--accent-2`）仅用于主操作、关键数据强调与激活态。
2. **卡片严格等高**：所有并排网格（KPI 指标卡、双栏图表、今日主题、趋势卡片）必须使用 `align-items: stretch` + 卡片 `display: flex; flex-direction: column; height: 100%`，杜绝参差不齐。
3. **数据优先，等宽数字**：所有时间、时长、百分比、计数、日期统一启用 `font-variant-numeric: tabular-nums`。
4. **精细 1px 边界**：优先使用半透明细边框（`rgba`）配合轻量阴影区分层级，避免厚重实体边框或大面积高饱和渐变背景。
5. **三端同源**：主面板、登录页、导出 HTML 日报共享同一套 CSS Token，保证视觉体验一致。

---

## 2. Design Tokens（唯一真源）

### 2.1 色彩系统

| Token | 浅色模式（Light） | 深色模式（Dark） | 用途 |
| --- | --- | --- | --- |
| `--bg` | `#f4f5f7` | `#0b0d11` | 页面画布底色 |
| `--surface` | `#ffffff` | `#13171f` | 一级卡片 / 面板 / 侧栏 |
| `--surface-2` | `#f8f9fb` | `#1a1f2a` | 二级嵌套块 / 指标卡 / 折叠区 |
| `--surface-hover` | `#f1f3f7` | `#212735` | 列表项 / 导航项悬停态 |
| `--text` | `#0f172a` | `#f1f5f9` | 主标题、正核心数值 |
| `--text-2` | `#475569` | `#94a3b8` | 正文段落、次级标签 |
| `--muted` | `#64748b` | `#64748b` | 辅助说明、时间戳、占位符 |
| `--line` | `rgba(15,23,42,.08)` | `rgba(255,255,255,.08)` | 默认卡片与分割线 |
| `--line-strong` | `rgba(15,23,42,.14)` | `rgba(255,255,255,.15)` | 控件边框、悬停强调线 |
| `--line-soft` | `rgba(15,23,42,.05)` | `rgba(255,255,255,.04)` | 卡片内部分隔线、表行线 |
| `--accent` | `#e84a7f` | `#ff6b9d` | 品牌主色（主按钮、激活态） |
| `--accent-2` | `#6366f1` | `#818cf8` | 品牌辅色（图表渐变、标签） |
| `--accent-soft` | `rgba(232,74,127,.10)` | `rgba(255,107,157,.14)` | 激活态浅底、焦点光环 |
| `--ok` / `--ok-soft` | `#059669` / `rgba(5,150,105,.10)` | `#34d399` / `rgba(52,211,153,.12)` | 正向状态、强依据、上升趋势 |
| `--warn` / `--warn-soft` | `#d97706` / `rgba(217,119,6,.10)` | `#fbbf24` / `rgba(251,191,36,.12)` | 提醒、部分依据、推广提示 |

### 2.2 圆角与阴影

- `--radius`: `16px`（主卡片、面板、设置区块）
- `--radius-sm`: `12px`（主题卡、日志框、二级块）
- `--radius-xs`: `8px`（小按钮、徽章、序号块）
- 弹窗 / Hero 容器：`20px`
- 胶囊标签 / 开关：`999px`
- `--shadow`（常态）：`0 1px 2px rgba(15,23,42,.04), 0 4px 16px -4px rgba(15,23,42,.06)`
- `--shadow-lg`（浮层 / 悬停）：`0 4px 12px rgba(15,23,42,.06), 0 20px 48px -16px rgba(15,23,42,.16)`

### 2.3 字体与排版

- 正文字体：`"Inter", -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", sans-serif`
- 等宽字体：`ui-monospace, SFMono-Regular, Menlo, Consolas, monospace`
- 字号阶梯：
  - 页面主标题（Hero 日期）：`28px` / `750` / `letter-spacing: -0.03em`
  - KPI 核心数值：`24px` / `750` / `tabular-nums`
  - 区块标题（`h2`）：`16px` / `700`（左侧配 `3.5px × 15px` 渐变竖条）
  - 卡片标题（`h3`）：`15px` / `650`
  - 正文：`14px` / `line-height: 1.68`
  - 辅助说明 / 标签：`12px` ~ `12.5px`

---

## 3. 布局与组件标准

### 3.1 页面骨架
- **桌面端**：左侧固定 `244px` 毛玻璃侧栏 + 右侧主内容区（最大宽 `1160px`，水平内边距 `32px`）。
- **顶栏（`.topbar`）**：吸顶毛玻璃，高度紧凑，所有主控件统一高度 `36px`。
- **区块间距**：大区块（`.sec`）上下间距 `28px`，网格间距统一 `14px` ~ `16px`。

### 3.2 控件尺寸
- 顶栏按钮 / 主按钮 / 日期选择器：`height: 36px`，`border-radius: 10px`
- 表单输入框 / 下拉框：`height: 38px`，`border-radius: 10px`
- 卡片内辅助按钮（如「查看字幕原文」）：`height: 30px`，`font-size: 12px`，`border-radius: 8px`
- 焦点态统一：`border-color: var(--accent); box-shadow: 0 0 0 3px var(--accent-soft);`

### 3.3 卡片与设置页
- **双栏图表（`.grid-3`）**：`grid-template-columns: 1.4fr 1fr; align-items: stretch;`，内部柱状图使用 `flex: 1` 自适应撑满。
- **视频条目卡（`.item`）**：16:9 封面（`144×81px`），一句话总结使用左侧强调线浅底块，底部操作栏使用 `1px solid var(--line-soft)` 分隔。
- **设置页**：顶部采用标签分页 + 右侧常驻「保存设置」栏，表单行顶对齐（`align-items: start`），短字段成对双列排布（`.f-row2`）。

---

## 4. 响应式断点

| 断点 | 适配规则 |
| --- | --- |
| `<= 900px` | 侧栏收起为顶部横向导航条；主区左右留白收紧至 `16px` |
| `<= 860px` | 双栏图表切为单列 |
| `<= 700px` | 设置表单双列与左右标签均切为单列纵向排布 |
| `<= 600px` | Hero 指标卡切为 2 列；视频封面铺满 16:9；设置标签栏支持横向平滑滚动 |
