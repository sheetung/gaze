"""哔哩哔哩接口访问层。

关于接口来源的说明
------------------
B站官方开放平台（open.bilibili.com）面向第三方应用，不提供“个人观看历史、
字幕轨”这类只对本账号可见的数据。本项目所需的接口都是从**已登录 Web 会话**
出发、使用**你自己的 Cookie** 读取**你自己账号**的数据，与浏览器里打开
“历史记录”页面等价的个人数据访问，因此：

* 只做只读访问，不做任何写操作（不点赞、不投币、不发评论、不上传）；
* 全部请求串行或低并发 + 随机抖动，避免对服务造成压力；
* 接口签名（WBI）算法公开且会变化，这里集中在 ``_wbi_sign`` 一处，失效时
  只需要改这一个函数；
* 一旦遇到风控（HTTP 412 / 业务码 -352、-412），按配置退避或直接停止，
  不做绕过。

对上游文档/库的关联
------------------
* 历史记录接口与字段命名参考 ``bilibili_learning_bot`` 对播放进度的记账方式；
* 字幕轨优先级（ai-zh > zh > 其它中文 > ai-其它）与其 ``subtitle_priority`` 一致；
* 不依赖 ``bilibili-api-python``：该库与其文档仓库已于 2026 年 7 月停止维护
  （收到律师函关停），依赖它会让项目随上游一起失效。
"""

from __future__ import annotations

import asyncio
import hashlib
import random
import re
import time
import urllib.parse
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Iterable
from zoneinfo import ZoneInfo

import httpx

from ..config import BilibiliSettings, Config

API_VIEW = "https://api.bilibili.com/x/web-interface/view"
API_NAV = "https://api.bilibili.com/x/web-interface/nav"
API_HISTORY_CURSOR = "https://api.bilibili.com/x/web-interface/history/cursor"
API_PLAYER_WBI_V2 = "https://api.bilibili.com/x/player/wbi/v2"
API_PLAYER_V2 = "https://api.bilibili.com/x/player/v2"
API_TAGS = "https://api.bilibili.com/x/tag/archive/tags"
API_ONLINE = "https://api.bilibili.com/x/player/online/total"

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

# WBI 的 key 混淆表（公开算法）
_MIXIN_KEY_ENC_TAB = [
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35, 27, 43, 5, 49,
    33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13, 37, 48, 7, 16, 24, 55, 40,
    61, 26, 17, 0, 1, 60, 51, 30, 4, 22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11,
    36, 20, 34, 44, 52,
]

# 这些业务码代表“被风控/需要登录”，不是普通错误。
# 注意：这里只留“退避可能自愈”的码。-101（未登录）/ -400（请求错误）属于
# 配置或参数问题，重试多少次都一样：既浪费时间，又会把一次错误放大成 N 次
# 请求、加速触发真风控。它们不在 RISK_CODES 里，走下面的 BilibiliError
# 分支 → 立即抛出，不重试。
RISK_CODES = {-352, -412, -403, 412}
RISK_HTTP_STATUS = {412, 403}


class BilibiliError(RuntimeError):
    def __init__(self, message: str, *, code: int | None = None, risk: bool = False):
        super().__init__(message)
        self.code = code
        self.risk = risk


class RiskControlError(BilibiliError):
    """触发风控，调用方应退避或停止。"""


class RateLimiter:
    """串行令牌 + 随机抖动，保证请求间隔不小于配置值。"""

    def __init__(self, interval: float, jitter: float):
        self.interval = max(0.0, interval)
        self.jitter = max(0.0, jitter)
        self._last = 0.0
        self._lock = asyncio.Lock()

    async def wait(self) -> None:
        async with self._lock:
            need = self.interval + random.uniform(0, self.jitter)
            now = time.monotonic()
            delta = need - (now - self._last)
            if delta > 0:
                await asyncio.sleep(delta)
            self._last = time.monotonic()


def mixin_key(orig: str, img_key: str, sub_key: str) -> str:
    raw = img_key + sub_key
    return "".join(raw[i] for i in _MIXIN_KEY_ENC_TAB if i < len(raw))[:32]


def wbi_sign(params: dict[str, Any], mixin: str, *, ts: int | None = None) -> dict[str, Any]:
    """按官方前端一致的方式生成 ``w_rid``。集中在一处，算法变更只改这里。"""
    signed = {k: v for k, v in params.items() if v is not None}
    signed["wts"] = int(ts if ts is not None else time.time())
    items = sorted(signed.items())
    # 参数值里的 '()!' 等字符在前端会被过滤掉
    cleaned = [
        (k, "".join(ch for ch in str(v) if ch not in "!'()*")) for k, v in items
    ]
    query = urllib.parse.urlencode(cleaned)
    signed["w_rid"] = hashlib.md5((query + mixin).encode()).hexdigest()
    return signed


def subtitle_priority(track: dict[str, Any]) -> int:
    """数字越小越优先：AI中文 > 人工中文 > 其它中文 > AI其它 > 其它。"""
    lan = str(track.get("lan") or "")
    if lan == "ai-zh":
        return 0
    if lan == "zh":
        return 10
    if "zh" in lan:
        return 20
    if lan.startswith("ai-"):
        return 30
    return 50


@dataclass
class SubtitleTrack:
    lan: str
    url: str
    label: str = ""

    @property
    def absolute_url(self) -> str:
        url = self.url
        if url.startswith("//"):
            return "https:" + url
        if url.startswith("/"):
            return "https://api.bilibili.com" + url
        return url


@dataclass
class SubtitleResult:
    text: str
    segments: list[dict[str, Any]] = field(default_factory=list)
    language: str = ""
    source: str = "cc"
    coverage: float = 0.0
    notes: str = ""

    @property
    def chars(self) -> int:
        return len(self.text)


class BilibiliClient:
    """只读客户端：历史记录、视频详情、字幕轨。"""

    def __init__(self, settings: BilibiliSettings, *, client: httpx.AsyncClient | None = None):
        self.settings = settings
        self._client = client
        self._own_client = client is None
        self._limiter = RateLimiter(settings.request_interval, settings.request_jitter)
        self._wbi_mixin: str | None = None
        self._wbi_fetched_at = 0.0
        # WBI 密钥首次获取要发请求；并发 worker 同时冷启动会各自请求 nav，
        # 既浪费请求又可能把同一个密钥互相覆盖。用锁把“取密钥”收敛成一次。
        self._wbi_lock = asyncio.Lock()
        self.stop_requested = False
        # 向后兼容的只读备注：并发场景请使用 fetch_subtitles_with_note 的返回值，
        # 不要再依赖这个共享属性（worker 之间会互相覆盖）。
        self._last_subtitle_note = ""

    @property
    def last_subtitle_note(self) -> str:
        """最近一次字幕处理的备注（只读，向后兼容）。

        注意：这是共享状态，并发处理多个视频时会被后一次覆盖。新代码应当直接
        使用 :meth:`fetch_subtitles_with_note` 的返回值，避免串味。
        """
        return self._last_subtitle_note

    @last_subtitle_note.setter
    def last_subtitle_note(self, value: str) -> None:
        self._last_subtitle_note = value or ""

    # ------------------------------------------------------------------ 生命周期
    async def __aenter__(self) -> "BilibiliClient":
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=self.settings.timeout,
                follow_redirects=True,
                headers=self._headers(),
            )
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        if self._own_client and self._client is not None:
            await self._client.aclose()
            self._client = None

    def _headers(self) -> dict[str, str]:
        headers = {
            "User-Agent": USER_AGENT,
            "Referer": "https://www.bilibili.com/",
            "Origin": "https://www.bilibili.com",
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-CN,zh;q=0.9",
        }
        cookie = self.settings.cookie_header()
        if cookie:
            headers["Cookie"] = cookie
        return headers

    @property
    def client(self) -> httpx.AsyncClient:
        if self._client is None:
            raise RuntimeError("BilibiliClient 未初始化，请使用 async with")
        return self._client

    # ------------------------------------------------------------------ 请求
    async def _get_json(
        self, url: str, params: dict[str, Any] | None = None, *, wbi: bool = False
    ) -> dict[str, Any]:
        if self.stop_requested:
            raise RiskControlError("已因风控停止，不再发起请求", risk=True)

        attempts = self.settings.max_retries
        last_error: Exception | None = None
        for attempt in range(attempts):
            await self._limiter.wait()
            query = params or {}
            if wbi:
                query = wbi_sign(query, await self._get_mixin_key())
            try:
                response = await self.client.get(url, params=query)
            except httpx.HTTPError as exc:  # 网络错误 → 指数退避
                last_error = exc
                await asyncio.sleep(min(30.0, 2.0 ** attempt) + random.uniform(0, 0.5))
                continue

            if response.status_code in RISK_HTTP_STATUS:
                await self._handle_risk(f"HTTP {response.status_code}", attempt)
                last_error = RiskControlError(f"HTTP {response.status_code}", risk=True)
                continue

            try:
                payload = response.json()
            except ValueError:
                last_error = BilibiliError(f"响应不是 JSON（HTTP {response.status_code}）")
                await asyncio.sleep(min(10.0, 1.5 ** attempt))
                continue

            code = payload.get("code")
            if code == 0:
                return payload.get("data") or {}
            if code in RISK_CODES:
                await self._handle_risk(f"业务码 {code}: {payload.get('message')}", attempt)
                last_error = RiskControlError(
                    f"业务码 {code}: {payload.get('message')}", code=code, risk=True
                )
                continue
            raise BilibiliError(
                f"接口返回错误 code={code} message={payload.get('message')}", code=code
            )

        if isinstance(last_error, BilibiliError):
            raise last_error
        raise BilibiliError(f"请求失败：{last_error}")

    async def _handle_risk(self, reason: str, attempt: int) -> None:
        if self.settings.risk_policy == "stop":
            self.stop_requested = True
            raise RiskControlError(
                f"触发 B 站风控（{reason}），已按 risk_policy=stop 停止当日任务", risk=True
            )
        # 退避重试。注意：不换 UA、不换 IP、不伪造设备指纹——那是绕过风控。
        delay = min(60.0, 5.0 * (2 ** attempt)) + random.uniform(0, 2.0)
        await asyncio.sleep(delay)

    # ------------------------------------------------------------------ WBI
    async def _get_mixin_key(self) -> str:
        now = time.monotonic()
        if self._wbi_mixin and now - self._wbi_fetched_at < 3600:
            return self._wbi_mixin
        # 双检锁：并发 worker 同时冷启动时，只让第一个去请求 nav 并写入缓存，
        # 其余等它完成后直接读缓存，避免重复请求和互相覆盖。
        async with self._wbi_lock:
            now = time.monotonic()
            if self._wbi_mixin and now - self._wbi_fetched_at < 3600:
                return self._wbi_mixin
            data = await self._get_json(API_NAV)
            wbi = (data or {}).get("wbi_img") or {}
            img = _basename_without_ext(wbi.get("img_url", ""))
            sub = _basename_without_ext(wbi.get("sub_url", ""))
            if not img or not sub:
                raise BilibiliError("无法获取 WBI 签名密钥（nav 接口未返回 wbi_img）")
            self._wbi_mixin = mixin_key("", img, sub)
            self._wbi_fetched_at = now
            return self._wbi_mixin

    # ------------------------------------------------------------------ 登录态
    async def check_login(self) -> dict[str, Any]:
        data = await self._get_json(API_NAV)
        return {
            "logged_in": bool(data.get("isLogin")),
            "uname": data.get("uname"),
            "mid": data.get("mid"),
            "vip": (data.get("vipStatus") == 1),
        }

    # ------------------------------------------------------------------ 历史记录
    async def fetch_history(
        self,
        *,
        max_pages: int = 60,
        start_ts: int | None = None,
        end_ts: int | None = None,
    ) -> list[dict[str, Any]]:
        """分页拉取观看历史；按时间窗口裁剪。

        ``end``/``max`` 是游标（B站用上一页最后一条的 view_at/aid 作为下一页的
        max/end），并不是时间过滤参数，所以过滤在本地做。
        """
        items: list[dict[str, Any]] = []
        cursor_max = 0
        cursor_end = 0
        seen: set[str] = set()
        for _ in range(max_pages):
            params = {"max": cursor_max, "view_at": cursor_end, "business": ""}
            data = await self._get_json(API_HISTORY_CURSOR, params, wbi=True) or {}
            page_items = data.get("list") or []
            if not page_items:
                break
            stop = False
            for raw in page_items:
                view_at = int(raw.get("view_at") or 0)
                if end_ts is not None and view_at >= end_ts:
                    continue
                if start_ts is not None and view_at < start_ts:
                    stop = True
                    continue
                key = f"{raw.get('history', {}).get('bvid')}|{view_at}"
                if key in seen:
                    continue
                seen.add(key)
                items.append(raw)
            cursor = data.get("cursor") or {}
            cursor_max = cursor.get("max")
            cursor_end = cursor.get("view_at")
            if stop or cursor_max in (None, 0) or not cursor:
                break
            if self.stop_requested:
                break
        return items

    # ------------------------------------------------------------------ 视频详情
    async def fetch_video_meta(self, bvid: str) -> dict[str, Any]:
        data = await self._get_json(API_VIEW, {"bvid": bvid}) or {}
        pages = [
            {
                "cid": p.get("cid"),
                "page": p.get("page"),
                "part": p.get("part"),
                "duration": p.get("duration"),
            }
            for p in (data.get("pages") or [])
        ]
        owner = data.get("owner") or {}
        stat = data.get("stat") or {}
        return {
            "aid": data.get("aid"),
            "bvid": data.get("bvid") or bvid,
            "title": data.get("title") or "",
            "desc": data.get("desc") or "",
            "cover_url": data.get("pic") or "",
            "duration": int(data.get("duration") or 0),
            "pubdate": int(data.get("pubdate") or 0),
            "up_mid": owner.get("mid"),
            "up_name": owner.get("name") or "",
            "tags": [t.get("tag_name") for t in (data.get("tags") or []) if t.get("tag_name")],
            "category": (data.get("tname") or ""),
            "stat": {
                "view": stat.get("view"),
                "danmaku": stat.get("danmaku"),
                "reply": stat.get("reply"),
                "favorite": stat.get("favorite"),
                "coin": stat.get("coin"),
                "share": stat.get("share"),
                "like": stat.get("like"),
            },
            "pages": pages,
            "cid": pages[0]["cid"] if pages else data.get("cid"),
        }

    # ------------------------------------------------------------------ 字幕
    async def fetch_subtitles(
        self, bvid: str, *, aid: int | None = None, cid: int | None = None,
        title: str = "", tags: list[str] | None = None,
    ) -> SubtitleResult | None:
        """按优先级取第一条可用字幕轨（兼容旧接口，只返回结果）。

        内部改用 :meth:`fetch_subtitles_with_note`，把“丢弃原因”通过返回值拿到，
        不再依赖实例上的共享属性；同时把最近一次备注写入只读属性
        ``last_subtitle_note`` 以保持向后兼容（并发时请改用 with_note 版本）。
        """
        result, note = await self.fetch_subtitles_with_note(
            bvid, aid=aid, cid=cid, title=title, tags=tags,
        )
        self._last_subtitle_note = note
        return result

    async def fetch_subtitles_with_note(
        self, bvid: str, *, aid: int | None = None, cid: int | None = None,
        title: str = "", tags: list[str] | None = None,
    ) -> tuple[SubtitleResult | None, str]:
        """按优先级取第一条可用字幕轨，并做“内容与标题是否对得上”的校验。

        返回 ``(结果或 None, 备注)``。备注通过返回值传递，不再写共享实例属性，
        因此并发 worker 处理不同视频时不会互相覆盖。

        背景：B站的 AI 字幕 URL 存在指向错误缓存（拿到别的视频的字幕）的情况，
        我们实测遇到过（标题是“日本井盖”，字幕却是某手机评测）。若不再校验，
        总结会变成另一条视频的内容——比“没有字幕”更糟。

        因此对每条轨：
        1. 重复下载两次，若两次内容差异过大 → 判为不稳定，丢弃；
        2. 计算标题/标签关键词在字幕中的命中率；
        3. 命中率过低且字幕本身有实质长度 → 判为错轨，丢弃，继续试下一轨。
        """
        note = ""
        if not self.settings.has_login:
            return None, note
        tracks = await self.fetch_subtitle_tracks(bvid, aid=aid, cid=cid)
        rejected: list[str] = []
        for track in tracks:
            if not track.url:
                continue
            body = await self._download_subtitle(track.absolute_url, verify_stable=True)
            if not body:
                rejected.append(f"{track.lan}:下载为空或不稳定")
                continue
            text = " ".join(seg["text"] for seg in body)
            if len(text) < 20:
                rejected.append(f"{track.lan}:过短({len(text)}字)")
                continue
            score = relevance_score(title, tags or [], text)
            if score is not None and score < RELEVANCE_MIN:
                rejected.append(f"{track.lan}:与标题不符(命中{score:.2f})")
                continue
            source = "ai" if track.lan.startswith("ai-") else "cc"
            return SubtitleResult(
                text=text, segments=body, language=track.lan, source=source,
                coverage=_coverage_ratio(body),
                notes=f"track={track.lan}" + (f"，相关性{score:.2f}" if score is not None else ""),
            ), note
        if rejected:
            note = "字幕被丢弃：" + "；".join(rejected)
        return None, note

    async def fetch_subtitle_tracks(
        self, bvid: str, *, aid: int | None = None, cid: int | None = None
    ) -> list[SubtitleTrack]:
        aid_v, cid_v = aid, cid
        if not aid_v or not cid_v:
            view = await self._get_json(API_VIEW, {"bvid": bvid}) or {}
            aid_v = aid_v or view.get("aid")
            cid_v = cid_v or view.get("cid")
            if not cid_v:
                pages = view.get("pages") or []
                if pages:
                    cid_v = pages[0].get("cid")
        if not aid_v or not cid_v:
            return []

        subtitles: list[dict[str, Any]] = []
        # 首选 player/wbi/v2：返回的 subtitle_url 带 auth_key，稳定。
        # 注意：部分视频该接口会瞬时返回空轨列表，实测重试一两次即可拿到，
        # 所以这里做有限重试，避免把“抖动”误判成“没有字幕”。
        for attempt in range(3):
            try:
                data = await self._get_json(
                    API_PLAYER_WBI_V2,
                    {"cid": cid_v, "aid": aid_v, "fnver": 0, "fnval": 4048,
                     "isGaiaAvoided": False, "web_location": 1315873},
                    wbi=True,
                ) or {}
                subtitles = _extract_subtitles(data)
            except RiskControlError:
                # 风控必须向上冒泡，不能当成“这条视频没有字幕”吞掉——
                # 否则上层会继续对其它视频发请求，放大风控影响。
                raise
            except BilibiliError:
                subtitles = []
            if subtitles:
                break
            if attempt < 2:
                await asyncio.sleep(0.8 * (attempt + 1))

        # 仍然为空时退回 player/v2（不带 fnval）：作为最后的接口级兜底
        if not subtitles:
            try:
                data = await self._get_json(
                    API_PLAYER_V2, {"cid": cid_v, "aid": aid_v}
                ) or {}
                subtitles = _extract_subtitles(data)
            except RiskControlError:
                raise
            except BilibiliError:
                subtitles = []

        tracks = []
        for item in subtitles:
            url = item.get("subtitle_url") or item.get("subtitle_url_v2") or ""
            if not url or url == "/":
                continue
            tracks.append(SubtitleTrack(
                lan=str(item.get("lan") or ""), url=str(url),
                label=str(item.get("lan_doc") or ""),
            ))
        tracks.sort(key=lambda t: subtitle_priority({"lan": t.lan}))
        return tracks

    async def _download_subtitle(
        self, url: str, *, verify_stable: bool = False
    ) -> list[dict[str, Any]]:
        """下载字幕体。

        ``verify_stable=True`` 时会下载两次并比较内容相似度——B站的 AI 字幕 URL
        偶尔会指向错误资源（甚至每次请求给不同内容），不稳定的结果不能用来总结。
        """
        attempts = 3
        best: list[dict[str, Any]] = []
        samples: list[str] = []
        for attempt in range(attempts):
            if attempt:
                await asyncio.sleep(0.4 * attempt)
            await self._limiter.wait()
            try:
                resp = await self.client.get(url)
                resp.raise_for_status()
                body = resp.json().get("body") or []
            except (httpx.HTTPError, ValueError):
                continue
            segments = _normalize_segments(body)
            if segments:
                samples.append(" ".join(s["text"] for s in segments))
            if segments and _coverage_ratio(segments) > _coverage_ratio(best):
                best = segments
            if len(samples) >= 2 and verify_stable:
                break
        if verify_stable and len(samples) >= 2:
            if text_similarity(samples[0], samples[1]) < 0.55:
                return []
        return best


# ---------------------------------------------------------------- 纯函数工具
def _basename_without_ext(url: str) -> str:
    if not url:
        return ""
    path = urllib.parse.urlparse(url).path
    name = path.rsplit("/", 1)[-1]
    return name.split(".", 1)[0]


def _extract_subtitles(player_data: dict[str, Any]) -> list[dict[str, Any]]:
    for key in ("subtitle", "subtitles"):
        node = player_data.get(key)
        if isinstance(node, dict):
            tracks = node.get("subtitles") or []
            if tracks:
                return [t for t in tracks if isinstance(t, dict)]
        elif isinstance(node, list) and node:
            return [t for t in node if isinstance(t, dict)]
    return []


def _normalize_segments(body: Iterable[Any]) -> list[dict[str, Any]]:
    segments: list[dict[str, Any]] = []
    for raw in list(body)[:50000]:
        if not isinstance(raw, dict):
            continue
        content = str(raw.get("content") or "").strip()
        if not content:
            continue
        try:
            start = max(0.0, float(raw.get("from", 0)))
            end = max(start, float(raw.get("to", start)))
        except (TypeError, ValueError):
            continue
        if end > 86400 * 3:
            continue
        segments.append({"start": round(start, 3), "end": round(end, 3), "text": content})
    segments.sort(key=lambda s: (s["start"], s["end"]))
    return segments


def _coverage_ratio(segments: list[dict[str, Any]]) -> float:
    """时间轴覆盖率：已覆盖时长 / (最后一句结束时间)。

    不拿视频总时长做分母——字幕常常只覆盖正文部分，拿总时长算会系统性偏低。
    """
    if not segments:
        return 0.0
    covered = 0.0
    end_cursor = 0.0
    for seg in segments:
        start = max(seg["start"], end_cursor)
        if seg["end"] > start:
            covered += seg["end"] - start
        end_cursor = max(end_cursor, seg["end"])
    if end_cursor <= 0:
        return 0.0
    return round(min(1.0, covered / end_cursor), 4)


# 字幕与标题相关性的最低命中率。低于此值视为“错轨”。
RELEVANCE_MIN = 0.12
# 标题有效词少于这个数量时不做相关性判断（纯 emoji / 系列名标题无法判断）
_MIN_NEEDLES = 2


def title_needles(title: str, tags: Iterable[str] = ()) -> list[str]:
    """从标题与标签里抽出可用来比对的关键词。

    中文标题没有空格，除了整词还会切出 2 字片段，提高与口语字幕的命中概率；
    中文与拉丁字母相邻处会被切开（``华为WATCH`` → ``华为`` / ``watch``）。
    """
    raw = f"{title} " + " ".join(str(t) for t in tags or [])
    # 先在中英边界插入空格，再按非字母数字切分
    raw = re.sub(
        r"(?<=[\u4e00-\u9fff])(?=[A-Za-z0-9])|(?<=[A-Za-z0-9])(?=[\u4e00-\u9fff])",
        " ",
        raw,
    )
    cleaned = re.sub(r"[^\u4e00-\u9fffA-Za-z0-9]+", " ", raw)
    words: list[str] = []
    for word in cleaned.split():
        if len(word) < 2 or word.isdigit():
            continue
        # “噔噔噔噔”这类单字重复不是有效关键词
        if len(set(word)) == 1:
            continue
        words.append(word.lower())
        if re.fullmatch(r"[\u4e00-\u9fff]{4,}", word):
            words.extend(word[i:i + 2] for i in range(0, len(word) - 1, 2))
    # 去重保序
    seen: set[str] = set()
    out: list[str] = []
    for word in words:
        if word not in seen:
            seen.add(word)
            out.append(word)
    return out


def relevance_score(title: str, tags: Iterable[str], text: str) -> float | None:
    """标题/标签关键词在字幕正文中的命中率。

    返回 ``None`` 表示“无法判断”（标题没有可用实词），此时不应据此丢弃字幕。
    """
    needles = title_needles(title, tags)
    if len(needles) < _MIN_NEEDLES:
        return None
    body = (text or "")[:2000].lower()
    if not body:
        return 0.0
    hits = sum(1 for needle in needles[:40] if needle in body)
    return round(hits / min(len(needles), 40), 3)


def text_similarity(left: str, right: str) -> float:
    """字符级 Jaccard 相似度，用于判断两次下载的内容是否一致。"""
    if not left or not right:
        return 0.0
    a = set(left[:4000])
    b = set(right[:4000])
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def to_local_date(view_at: int, tz: ZoneInfo) -> str:    return datetime.fromtimestamp(view_at, tz).strftime("%Y-%m-%d")


def date_window(local_date: str, tz: ZoneInfo) -> tuple[int, int]:
    """返回某本地日期对应的 [起, 止) unix 时间戳。"""
    start = datetime.strptime(local_date, "%Y-%m-%d").replace(tzinfo=tz)
    end_ts = int(start.timestamp()) + 86400
    return int(start.timestamp()), end_ts


def history_item_to_event(raw: dict[str, Any], tz: ZoneInfo) -> dict[str, Any] | None:
    """把 B站历史记录条目规整成统一结构。

    历史记录里 ``business`` 区分类型：``archive``（普通视频）、``pgc``（番剧）、
    ``live``（直播间）、``article``（专栏）等。只有 archive/pgc 有字幕意义，
    其它类型会被标记出来由上游跳过。
    """
    history = raw.get("history") or {}
    business = str(raw.get("business") or history.get("business") or "archive")
    bvid = str(history.get("bvid") or "")
    if not bvid and business != "archive":
        # 番剧的 oid 是 ep_id，没有 bvid；此处只保留基础信息
        bvid = ""
    if not bvid:
        return None
    view_at = int(raw.get("view_at") or 0)
    if view_at <= 0:
        return None
    # 注意字段层级：duration 与 progress 在顶层，不在 history 里。
    # progress 语义：>=0 为已播放秒数，-1 表示“已看完”。
    duration = int(raw.get("duration") or history.get("duration") or 0)
    raw_progress = raw.get("progress")
    try:
        progress_val = int(raw_progress) if raw_progress is not None else -1
    except (TypeError, ValueError):
        progress_val = -1
    finished = bool(raw.get("is_finish")) or progress_val == -1
    video_time = duration if finished else max(0, progress_val)
    return {
        "bvid": bvid,
        "aid": history.get("oid"),
        "title": str(raw.get("title") or ""),
        "up_name": str(raw.get("author_name") or ""),
        "up_mid": raw.get("author_mid"),
        "cover_url": str(raw.get("cover") or ""),
        "duration": duration,
        "video_time": video_time,
        "view_at": view_at,
        "local_date": to_local_date(view_at, tz),
        "progress": progress_val,
        "event_type": business,
        "raw": raw,
    }


class ScriptedBilibiliClient(BilibiliClient):
    """离线演示/测试用：不联网，返回预置数据。

    通过 ``GAZE_OFFLINE=1`` 或 CLI ``--offline`` 启用，用于离线读取本地缓存的场景。
    """

    def __init__(self, settings: BilibiliSettings, fixtures: dict[str, Any]):
        super().__init__(settings)
        self.fixtures = fixtures

    async def check_login(self) -> dict[str, Any]:
        return {"logged_in": True, "uname": "离线演示", "mid": 0, "vip": False}

    async def fetch_history(self, **_kw: Any) -> list[dict[str, Any]]:
        return list(self.fixtures.get("history") or [])

    async def fetch_video_meta(self, bvid: str) -> dict[str, Any]:
        meta = (self.fixtures.get("videos") or {}).get(bvid)
        if meta is None:
            raise BilibiliError(f"离线数据里没有 {bvid}")
        return meta

    async def fetch_subtitles(self, bvid: str, **_kw: Any) -> SubtitleResult | None:
        sub = (self.fixtures.get("subtitles") or {}).get(bvid)
        if not sub:
            return None
        segments = sub.get("segments") or []
        return SubtitleResult(
            text=sub.get("text", ""), segments=segments,
            language=sub.get("language", "ai-zh"), source=sub.get("source", "ai"),
            coverage=sub.get("coverage", 0.9),
        )

    async def fetch_subtitles_with_note(
        self, bvid: str, **_kw: Any
    ) -> tuple[SubtitleResult | None, str]:
        return await self.fetch_subtitles(bvid), ""


def build_client(config: Config, *, offline_fixtures: dict[str, Any] | None = None) -> BilibiliClient:
    if offline_fixtures is not None:
        return ScriptedBilibiliClient(config.bilibili, offline_fixtures)
    return BilibiliClient(config.bilibili)
