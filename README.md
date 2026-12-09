<div align="center">

# 观己 · gaze

**看的虽是视频，照的是自己。**

单条总结 → 每日回顾 → 长期画像 · 词表自己长 · 本地运行 · 只读访问

![Version](https://img.shields.io/badge/version-0.3.13-fb5c8d?style=flat-square)
![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB?style=flat-square&logo=python&logoColor=white)
![Deps](https://img.shields.io/badge/运行时依赖-httpx%20%2B%20tzdata-fb5c8d?style=flat-square)
![License](https://img.shields.io/badge/License-MIT-0f9d76?style=flat-square)
![Tests](https://img.shields.io/badge/tests-79%20passed-0f9d76?style=flat-square)

[简介](#简介) · [部署](#部署) · [核心设计](#核心设计) · [使用](#使用) · [项目与成本](#项目与成本) · [常见问题](#常见问题)

</div>

---

## 简介

你每天在 B 站看了不少东西，第二天基本记不住看了什么、学到了什么。这个工具在第二天早上：

1. 拉取**昨天**的观看记录（你自己的账号，只读）；
2. 为**每条视频**生成总结：一句话概括、详细摘要、要点、可执行清单；
3. 给每条视频打上**主题标签**（领域 / 形态 / 用途 / 深度 + 细分主题）；
4. 做一次**跨视频的整体归纳**：今天在学什么、时间怎么花的、明天怎么改进；
5. 把标签长期聚合成**个人画像**：兴趣结构、学与玩的比例、注意力深度、最近的变化；
6. 输出 **Markdown** 与**单文件 HTML** 日报，并提供一个本地网页控制台。

观看历史只记录你看了什么，这份日报试图回答：**你收获了什么，以及你是个什么样的观众。**

<div align="center">

**日报页（浅色）**

<img src="docs/images/report-light.png" width="820" alt="日报页浅色主题">

**日报页（深色）**

<img src="docs/images/report-dark.png" width="820" alt="日报页深色主题">

</div>

---

## 部署

### Docker（推荐）

```bash
# 1) 克隆仓库
git clone https://github.com/sheetung/gaze.git
cd gaze

# 2) 复制一份本地配置（.env 已被 .gitignore 忽略，不会进仓库）
cp .env.example .env

# 3) 启动（首次会自动创建 ./config 与 ./data）
docker compose up -d --build

# 4) 打开 http://127.0.0.1:8787，在「设置」里填写 B 站 Cookie。模型可稍后配置。
```

> 第 2 步可以先不动 `.env`：默认只发布到 `127.0.0.1`，不需要密码。
> 要换端口或开放局域网时，改 `.env` 里的 `GAZE_HOST_PORT` / `GAZE_PUBLISH_HOST` 再 `docker compose up -d`。

> 不需要手动准备 `config.toml`：配置目录会自动创建，面板保存后写到宿主机的 `./config/config.toml`。
> 想**在启动前**就预置配置，再执行：`mkdir -p config && cp config.example.toml config/config.toml`

`docker-compose.yml` 已经把该配的都配好了：

| 项 | 说明 |
| --- | --- |
| **端口映射** | 默认 `127.0.0.1:8787`；修改 `.env` 中的 `GAZE_HOST_PORT` 可更换宿主机端口 |
| **局域网访问** | 容器内监听 `0.0.0.0`，但宿主机默认不开放局域网访问 |
| **数据持久化** | `./data` → `/app/data`（数据库/字幕/日报）；`./config` → `/app/config`（配置，面板保存直接写回宿主机） |

- 配置路径由 `GAZE_CONFIG_PATH=/app/config/config.toml` 指定；不设时用项目根的 `config.toml`；
- 密钥也可以只走环境变量（`BILI_SESSDATA`、`GAZE_LLM_API_KEY`），不落进 `config.toml`；
- 镜像自带 `ffmpeg`；不需要画面采样/转写的话删掉 Dockerfile 里那行 `apt-get`，镜像会小很多。

如果 Docker 装在 NAS 上，可先通过 SSH 隧道访问（把 `NAS地址` 换成实际地址）：

```bash
ssh -L 8787:127.0.0.1:8787 用户名@NAS地址
```

需要局域网共享时，先把 `.env.example` 复制为 `.env`（`cp .env.example .env`），在其中设置 `GAZE_PUBLISH_HOST` 为宿主机局域网 IP，并设置 `GAZE_PANEL_TOKEN` 为强密码，然后重新执行 `docker compose up -d`。非回环发布未设置密码时应用拒绝启动。浏览器登录用户名为 `gaze`。HTTP Basic 不加密，跨不可信网络请使用 HTTPS 反代或 SSH 隧道，不要把服务端口直接暴露到公网。网页内监听与端口设置由 Compose 管理，不可编辑。

### 更新与重建

代码更新后，**数据不会丢**——数据库和配置都在宿主机的 `./data` 与 `./config` 目录里，容器只是被替换。

```bash
# 1) 拉取新代码
git pull

# 2) 重新构建镜像并重启容器（最常用）
docker compose up -d --build

# 3) 看有没有起来 / 看日志
docker compose ps
docker compose logs -f --tail=100 gaze
```

按改动类型选命令：

| 改了什么 | 该执行 | 说明 |
| --- | --- | --- |
| 只是业务代码 | `docker compose up -d --build` | 增量构建，最快 |
| `pyproject.toml` 依赖变了 / 基础镜像要更新 | `docker compose build --pull --no-cache && docker compose up -d` | 忽略层缓存并拉新基础镜像 |
| `docker-compose.yml` 改了（端口、挂载、环境变量） | `docker compose up -d` | Compose 会按新配置重建容器，端口映射随之变化 |
| 只想重启，不重建 | `docker compose restart gaze` | 秒级，不改镜像 |
| 完全重来（镜像残留奇怪问题） | `docker compose down && docker compose up -d --build` | `down` **不会**删除 `./data` |

几个要注意的点：

- **别加 `-v`**：`docker compose down -v` 会删掉声明过的数据卷，如果你的数据放在具名 volume 里就等于清库。本项目数据直接挂在宿主机目录，`down` 本身是安全的。
- **升级前备份一下更稳**：`cp -r data data.bak-$(date +%Y%m%d)`。
- **镜像旧了占空间**：`docker image prune -f` 清掉悬空镜像（不会动正在用的）。
- 如果你的镜像是从 registry 拉的（把 `build: .` 换成 `image: 某仓库/gaze:x.y`），那更新用 `docker compose pull && docker compose up -d`，不要用 `--build`。

> 飞牛 fnOS 原生应用（`.fpk`）：见 [fnos/README.md](fnos/README.md)。

### 本地运行

需要 **Python 3.11+**，以及 **ffmpeg**（仅转写/抽帧需要）。

```bash
cd gaze

# 只装两个运行时依赖（Windows 上 tzdata 用于 IANA 时区）
python -m pip install httpx "tzdata; sys.platform == 'win32'"

# 可选：本地语音转写
python -m pip install faster-whisper

# 启动面板
python -m gaze.cli serve
```

浏览器打开 **http://127.0.0.1:8787**，剩下的都在面板里做。

---

## 核心设计

### 正文拿不到就采样

单个视频能不能总结好，几乎完全取决于能不能拿到正文，所以正文获取是一条**四级降级链**：

| 优先级 | 来源 | 说明 |
| :---: | --- | --- |
| 1 | **CC / AI 字幕** | 登录态下取，按 `ai-zh > zh > 其他中文 > ai-其它` 选轨 |
| 2 | **语音转写** | 无字幕时转音频：本地 `faster-whisper` 或云端 ASR |
| 3 | **关键帧采样 + 多模态** | 正文稀疏或缺失时，抽样取画面，**与同一时间点的字幕配对**交给多模态模型 |
| 4 | **浅层总结** | 全都拿不到时，用标题 + 简介 + 标签 + 数据 + 画面，并**显式标注「依据较弱」** |

第 3 层就是「大模型读不了完整视频，就采样分析、再和字幕结合」的落地：

```
plan_timestamps()   选点：ffmpeg 场景检测优先（画面真正变化的那一刻）+ 均匀点补齐
      ↓
frame_fetcher       取帧：ffmpeg 从本地视频截取对应时间点
      ↓
align_transcript()  配对：把每个时间点附近的字幕与帧绑定
      ↓
analyze_frames()    看图：回答「画面在展示什么 / 与字幕是否一致 / 补了什么信息」
```

**不编造**是硬约束。每条总结都带一个可见的依据标签：

| 标签 | 含义 |
| --- | --- |
| `字幕完整` | 拿到主体字幕，总结可信 |
| `部分字幕/画面` | 字幕不全，靠画面补齐 |
| `仅标题简介` | 正文缺失，只能给方向性描述 |

依据弱的条目会在整体分析里被降权，日报顶部也有覆盖提示——**你永远知道哪些结论扎实、哪些是推测**。

### 主题标签与个人画像

打标需要稳定的坐标，否则跨天无法聚合。所以固定的是**四个维度**，而不是维度里的值：

| 维度 | 回答什么 |
| --- | --- |
| `domain` **领域** | 在讲什么 |
| `format` **形态** | 是什么类型（教程/测评/叙事/纪录…） |
| `intent` **用途** | 你为什么看（学技能/做决策/获取信息/放松…） |
| `depth` **深度** | 需要多少注意力 |

**词表本身由 AI 在总结时自己长出来**，不是写死的枚举：冷启动用一份很小的种子词表起头；每条视频打标前把**库里已累积的词表**作为候选喂给模型，要求「**能复用就复用**」；只有确实没有合适的词才新建，新建的词立刻登记，成为后续视频的候选——越用越稳，也越用越像你自己的说法。

词表存在本地库里，画像页底部会列出当前全部词表，一眼能看到它长成了什么样。

标签聚合成分画像时**按观看时长加权**（不是按条数——刷 10 条 30 秒的短视频，不该比认真看 1 小时教程更能代表你的兴趣）：领域/形态/用途/深度分布、**学 vs 玩**、常看主题、投入最多的 UP、与上一个等长窗口的**占比变化**。

<div align="center">

<img src="docs/images/profile.png" width="820" alt="个人画像页">

</div>

两处刻意做诚实的地方：画像文字**不依赖 LLM**（本地统计确定性生成，没配 Key 也能看）；会**区分「统计窗口」与「实际有记录的天数」**——窗口设 30 天但只有 1 天数据时，直接写「仅 1 天有记录，还谈不上长期画像」。

---

## 使用

### 网页控制台

所有配置都在面板里：左侧「设置」，保存即写入本地 `config.toml`。

| 分区 | 要填什么 |
| --- | --- |
| **B站登录** | `SESSDATA`（必填，浏览器 F12 → Application → Cookies 复制，含 `%2C` 原样粘贴）、`bili_jct`（可选）、请求间隔与风控策略 |
| **大模型** | Base URL + API Key（任意 OpenAI 兼容端点）；填好后点**「扫描模型」**，模型框右侧 ▾ 会弹出「上检索、下列表」的下拉，可直接挑选或手填；再选单条总结 / 整日汇总 / 多模态模型与 temperature |
| **采样与日报** | 画面采样与场景检测开关（帧数、去重间隔和分辨率由应用预设）、日报范围、单日上限、跨日趋势 |
| **Webhook** | 启用、地址、格式、加签密钥、内容量（可先发测试消息） |
| **网页面板** | 允许局域网访问、端口 |
| **关于** | 版本号、GitHub 仓库、许可证与数据说明（页面底部） |

密钥类字段**留空表示不修改**，页面只显示「已配置（末 4 位 xxxx）」，不会把真实值回显。

改动**监听地址或端口**时，面板会自动重启并重新绑定：先关旧 socket，再按新配置 bind，页面轮询等待服务回来；端口变了自动跳转。万一新端口绑不上（被占用/无权限），会回退到上一个可用地址而不是直接挂掉。

<div align="center">

<img src="docs/images/settings.png" width="820" alt="设置页">

</div>

**生成方式（都从「生成 / 批量…」里选）**：



**增量 vs 重做**：不勾「忽略缓存，重新总结」= 只补还没总结过的（快、省 token）；勾上 = 重新抓字幕、重新总结每一条（原「全部重做」）。

**选日期**：顶栏的日期按钮可选**任意一天**——没抓过的日期也能直接选，点「生成 / 批量…」会先补抓那天的记录再总结。日历里已生成的日期有浅色底。

**批量**：点「批量…」在自绘日历上选起止日期。区间按**左闭右开**理解——选 6 号 → 7 号表示「6 号 00:00 到 7 号 00:00」，即只生成 6 号一天；日历下方会实时显示「将生成 N 天：…」的预览。多日批量默认不逐日推送，避免刷屏。

### Webhook 推送

日报生成后自动把摘要推到群机器人（面板的「生成 / 批量…」和 CLI 的 `gaze run` 都覆盖）。

| 格式 | 发给谁 | 载荷 |
| --- | --- | --- |
| `wecom` | 企业微信群机器人 | `msgtype=markdown` |
| `dingtalk` | 钉钉群机器人 | markdown + **自动加签** |
| `feishu` | 飞书自定义机器人 | **消息卡片**（含报表按钮）+ 自动加签，**只需填 token** |
| `slack` | Slack Incoming Webhook | `{"text": "*标题*\n正文"}` |
| `generic` | 你自己的接收端 | `{"title","text","stats","items"}` |

#### 推送失败怎么查

1. 面板「发送测试消息」——现在会显示 HTTP 状态与平台错误码，不再一律说“失败”。
2. **绕开面板，在容器里直接发**（用来区分「配置没存进去」还是「容器发不出去 / 鉴权不对」）：

   ```bash
   docker compose exec gaze python -m gaze.cli webhook-test \
     --url "https://open.feishu.cn/open-apis/bot/v2/hook/xxxx" --format feishu
   ```

   成功会打印 `结果：成功` 和原始响应；失败会带 `detail`（如 `code=19001 ...`）。
3. 常见错误码对照：

   | 现象 | 含义 |
   | --- | --- |
   | `code=19001` / `errcode=93000` | token 无效或地址抄错 |
   | `code=19021` | 机器人开了「签名校验」，需要把密钥填进「加签密钥」 |
   | `Timeout` / `ConnectError` / 域名解析失败 | 容器出网问题（DNS / 代理 / 网络策略），与配置无关 |
   | `未启用或未配置 url` | 还没保存，或地址为空 |

#### 飞书怎么配

飞书群 → 设置 → 群机器人 → 添加「自定义机器人」→ 复制 Webhook 地址。

地址形如 `https://open.feishu.cn/open-apis/bot/v2/hook/<token>`，**只把最后那段 token 粘进来也可以**，
程序会自动补全成完整地址。机器人开了「签名校验」时，把密钥填到「加签密钥」，加签由程序算。

选「飞书」后推送会走**消息卡片**：标题 + 四个指标（条数/时长/完播/主要领域）+ 收获与提醒 +
今日主题，底部带一个「查看完整日报」按钮（地址取自设置里的「报表链接」，留空则不显示）。

推送内容默认只发**摘要**（条数、时长、完播、主要领域、收获与提醒、今日主题）；选「摘要 + 单条标题」才带每条的一句话概括。钉钉/飞书的 `timestamp` 与 `sign` 由程序算，不用手拼。也可以用环境变量注入：`GAZE_WEBHOOK_URL` / `_FORMAT` / `_SECRET`。

### 日报长什么样

```
# B站观看日报 · 2026-12-06
> 14 条视频 · 去重 14 个 · 约 60 分钟 · 时段 13:29–23:44

## 整体分析                    ← 跨视频归纳
   今日概览 / 内容主线 / 值得记住的结论 / 时间与精力 / 明天可以更聪明地看
### 今日主题                    ← 主题聚类，每个带一句「这个主题下收获了什么」
### 收获与提醒                  ← 收获 / 疑问 / 提醒
## 近期趋势                    ← 与近 N 天对比
## 单条视频总结
### 1. 标题
UP主 · 观看时间 · 时长 · 完播率 · 信息密度 · 依据（字幕完整/部分/较弱）
主题：科技数码 · 测评对比 · 做决策        ← 受控标签，可点击筛选
一句话概括
详细摘要（保留具体数字、方法、结论）
章节： [12:30](…?t=750) 重排模型怎么选   ← 点击跳回原片对应位置
要点 / 可以去做 / 含推广段落 / 标签 / 原视频链接
## 数据附录
```

三处为「可回看」做的设计：**章节带时间戳可跳转**（点一下就回到原片那一秒）；**同 UP 主的连载自动合并成一条系列**（5 集同一门课不再刷屏 5 条）；**数字全部本地算完再交给模型**（模型只负责解释，改不了数字）；**依据分级可见**（哪条是看完字幕总结的、哪条只是靠标题猜的，一眼能分辨）。

---

## 项目与成本

```
gaze/
├── config.py        配置加载（TOML + 环境变量覆盖）
├── store.py         SQLite 持久层（观看记录 / 总结 / 标签 / 词表）
├── taxonomy.py      四个维度的定义、种子词表与规则分类器
├── vocab.py         词表生长与复用（AI 新建的词在这里登记）
├── tagging.py       打标：规则初判 → 模型复用优先 → 解析成稳定 key
├── fetch/           历史记录 / 视频详情 / 字幕轨 / WBI 签名 / 限速与风控
├── transcript/      正文获取与转写（faster-whisper 本地 / 云端 ASR）
├── vision/          关键帧选点 + 与字幕对齐 + 多模态理解 + 广告段识别
├── llm/             OpenAI 兼容客户端（退避重试 / 并发闸门 / 用量统计）
├── summarize/       单视频总结（分块 map → reduce，含降级路径）
├── digest/          整日统计与归纳 + 个人画像聚合
├── render/          Markdown / HTML 渲染（自包含模板，无 CDN）
├── web/             本地控制台（标准库 http.server + 原生 JS）
├── notify/          Webhook 推送（企业微信/钉钉/飞书/Slack/自定义，含加签）
├── service.py       编排：抓取 → 正文 → 采样 → 总结 → 打标 → 汇总 → 渲染 → 推送
└── cli.py           命令行入口
Dockerfile / docker-compose.yml
scripts/             推送前自检等小工具
tests/               79 个离线测试
```

**成本**：单视频短字幕 1 次调用，长视频按块提炼（最多 12 块）+ 1 次汇总；整日 1 次汇总 + 1 次趋势。一天 20 条视频按 DeepSeek 价格通常**几分到一两毛**。开启画面采样会明显增加 token（每帧都是一次图像输入），所以默认只在「正文不足」时才跑。每轮结束会打印 token 用量。

---

## 常见问题

**Q：所有视频都是「仅标题简介」？**
多半是 Cookie 失效（字幕需要登录态），或该视频本身没有字幕。先确认设置页里 SESSDATA 显示「已配置」，必要时配置本地视频源走抽帧通道。

**Q：画面采样没有任何输出？**
需要三件事同时成立：配了多模态模型、本机有 `ffmpeg`、有可用视频文件。缺任何一项都会记录跳过原因。

**Q：某天数据缺了一部分？**
风控或网络中断会导致部分条目失败，原因写在库里。再点一次「生成 / 批量…」就会补齐（已完成的会跳过）。

**Q：趋势页只有一个点？**
只有一天数据时画曲线会失真，页面会提示先积累 3 天。每天跑一次即可。

**Q：Docker 启动后打不开页面？**
先看 `docker compose logs gaze`；再确认宿主机端口没被占用。配置文件挂在 `./config/config.toml`（目录挂载，避免单文件挂载的坑），首次启动会自动创建。

---

## 开发与测试

```bash
python -m pip install pytest pytest-asyncio
python -m pytest tests -q        # 79 个用例，全部离线
```

测试不联网、不调用真实模型（用假客户端与假 LLM 覆盖端到端链路），涵盖 WBI 签名、字幕选轨与错轨拦截、历史字段语义、时长统计、词表生长与复用、画像加权、Webhook 载荷与加签、SQLite 幂等、Markdown/HTML 渲染、配置读写。

---

## 致谢与声明

### 致谢

- 感谢 [**xiaoyaya191/bilibili_learning_bot**](https://github.com/xiaoyaya191/bilibili_learning_bot)：它在字幕轨优先级、`player/wbi/v2` 与 `player/v2` 的取舍、观看时长字段口径上的实战经验，直接影响了本项目字幕层的可靠性设计。
- 感谢 [**minsixhao/bilibil_summarize**](https://github.com/minsixhao/bilibil_summarize)：它把「视频 → 文字 → 摘要 → 深研」这条链路讲得很清楚，本项目的分块 map→reduce 与结构化 Markdown 输出受它启发。
- 感谢 [httpx](https://www.python-httpx.org/)、[faster-whisper](https://github.com/SYSTRAN/faster-whisper)、[FFmpeg](https://ffmpeg.org/)、[tzdata](https://github.com/python/tzdata)、[pytest](https://pytest.org/) 这些开源项目。
- 感谢 Python 标准库的 `sqlite3`、`http.server`、`tomllib`——它们让整个项目只需要一个第三方运行时依赖。

### 免责声明

本项目与哔哩哔哩官方无任何关联，未获其授权或背书，仅供个人学习与回顾使用。所有数据访问均使用你自己的登录凭据、读取你自己账号可见的内容，且为只读、低频访问；不提供任何内容下载或绕过付费/风控的能力。请遵守 B 站用户协议与相关法律法规，因使用本项目产生的一切后果由使用者自行承担。字幕、弹幕、封面等内容的版权归原作者与平台所有，请勿转载或商用。

---

## License

[MIT](LICENSE) © gaze (观己) contributors
