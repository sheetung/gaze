"""把日报推送到 Webhook。

支持五种格式，覆盖常见机器人：

* ``generic``  自己写的接收端，收到结构化 JSON
* ``wecom``    企业微信群机器人（markdown）
* ``dingtalk`` 钉钉群机器人（markdown，可选加签）
* ``feishu``   飞书自定义机器人（text，可选加签）
* ``slack``    Slack Incoming Webhook（text）

设计取舍：只发**摘要**（默认），不发全文——群消息里塞几千字没人看。
需要全文就把 ``mode`` 设成 ``full``，或在推送里附带本地报表路径。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import time
import urllib.parse
from dataclasses import dataclass
from typing import Any, Sequence

import httpx

from ..config import WebhookSettings
from . import feishu


@dataclass
class PushResult:
    ok: bool
    status: int = 0
    detail: str = ""
    format: str = ""
    raw: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {"ok": self.ok, "status": self.status,
                "detail": self.detail, "format": self.format,
                "raw": self.raw}


# ------------------------------------------------------------------ 平台识别
_PLATFORM_HOSTS = (
    ("open.feishu.cn", "feishu"),
    ("open.larksuite.com", "feishu"),
    ("qyapi.weixin.qq.com", "wecom"),
    ("oapi.dingtalk.com", "dingtalk"),
    ("hooks.slack.com", "slack"),
)


def detect_format(url: str) -> str | None:
    """按域名猜平台；认不出返回 None（说明可能是自定义接收端）。"""
    text = (url or "").lower()
    for host, fmt in _PLATFORM_HOSTS:
        if host in text:
            return fmt
    return None


# ------------------------------------------------------------------ 内容
def build_message(
    *,
    date: str,
    stats: dict[str, Any],
    analysis: dict[str, Any],
    items: Sequence[dict[str, Any]] | None = None,
    mode: str = "summary",
) -> tuple[str, str]:
    """返回 (标题, Markdown 正文)。"""
    title = f"B站观看日报 · {date}"
    lines: list[str] = [f"## {title}"]

    minutes = stats.get("total_minutes") or 0
    videos = stats.get("video_count") or 0
    completion = round((stats.get("completion_rate") or 0) * 100)
    lines.append(f"**{videos} 条 · {round(minutes)} 分钟 · 完播 {completion}%**")

    domains = (stats.get("by_domain") or []) if isinstance(stats.get("by_domain"), list) else []
    if not domains:
        # 画像口径用 by_domain（含 share），普通的日报统计只有 categories（计数），
        # 这里按计数换算成占比，避免推送里出现一排 0%
        cats = stats.get("categories") or {}
        total = sum(cats.values()) or 1
        domains = [{"label": k, "share": v / total} for k, v in list(cats.items())[:3]]
    if domains:
        top = " / ".join(
            f"{d.get('label', '')} {round((d.get('share') or 0) * 100)}%"
            for d in domains[:3] if d.get("label")
        )
        if top:
            lines.append(f"今天主要在看：{top}")

    insights = analysis.get("insights") or []
    if insights:
        lines.append("")
        lines.append("**收获与提醒**")
        for ins in insights[:4]:
            tag = ins.get("type") or "记录"
            lines.append(f"- [{tag}] {ins.get('text') or ''}")

    themes = analysis.get("themes") or []
    if themes:
        lines.append("")
        lines.append("**今日主题**")
        for theme in themes[:4]:
            name = theme.get("name") or ""
            insight = theme.get("insight") or ""
            lines.append(f"- **{name}**：{insight}")

    if mode == "full" and items:
        lines.append("")
        lines.append("**单条总结**")
        for idx, item in enumerate(items[:20], 1):
            one = item.get("one_liner") or item.get("title") or ""
            lines.append(f"{idx}. {one}")

    return title, "\n".join(lines).strip()


# ------------------------------------------------------------------ 签名
def sign_dingtalk(url: str, secret: str, *, timestamp_ms: int | None = None) -> str:
    if not secret:
        return url
    ts = timestamp_ms if timestamp_ms is not None else int(time.time() * 1000)
    to_sign = f"{ts}\n{secret}".encode()
    digest = hmac.new(secret.encode(), to_sign, hashlib.sha256).digest()
    sign = urllib.parse.quote_plus(base64.b64encode(digest))
    joiner = "&" if "?" in url else "?"
    return f"{url}{joiner}timestamp={ts}&sign={sign}"


def sign_feishu(secret: str, *, timestamp_s: int | None = None) -> dict[str, Any]:
    if not secret:
        return {}
    ts = timestamp_s if timestamp_s is not None else int(time.time())
    to_sign = f"{ts}\n{secret}".encode()
    digest = hmac.new(to_sign, b"", hashlib.sha256).digest()
    return {"timestamp": str(ts), "sign": base64.b64encode(digest).decode()}


# ------------------------------------------------------------------ 载荷
def build_payload(fmt: str, *, title: str, text: str,
                  stats: dict[str, Any] | None = None,
                  items: Sequence[dict[str, Any]] | None = None,
                  secret: str = "") -> tuple[str, dict[str, Any]]:
    """返回 (可能被加签的 url 由调用方处理, payload)。这里只产出 payload。"""
    fmt = (fmt or "generic").lower()
    if fmt == "wecom":
        return {"msgtype": "markdown", "markdown": {"content": text}}
    if fmt == "dingtalk":
        return {"msgtype": "markdown", "markdown": {"title": title, "text": text}}
    if fmt == "feishu":
        payload: dict[str, Any] = {"msg_type": "text", "content": {"text": f"{title}\n{text}"}}
        payload.update(sign_feishu(secret))
        return payload
    if fmt == "slack":
        return {"text": f"*{title}*\n{text}"}
    return {
        "title": title,
        "text": text,
        "stats": stats or {},
        "items": list(items or [])[:20],
    }


# ------------------------------------------------------------------ 发送
async def send(
    settings: WebhookSettings,
    *,
    title: str,
    text: str,
    stats: dict[str, Any] | None = None,
    items: Sequence[dict[str, Any]] | None = None,
) -> PushResult:
    if not settings.url:
        return PushResult(False, 0, "未配置 webhook url", settings.format)

    url = settings.url
    if settings.format == "dingtalk":
        url = sign_dingtalk(url, settings.secret)

    if settings.format == "feishu":
        return await _send_feishu(settings, url=url, title=title, text=text,
                                  stats=stats, items=items)

    payload = build_payload(
        settings.format, title=title, text=text, stats=stats, items=items,
        secret=settings.secret,
    )
    return await _post_text(settings, url, payload, settings.format)


async def _post_text(settings: WebhookSettings, url: str, payload: dict[str, Any],
                     fmt: str) -> PushResult:
    """发送纯文本载荷（与平台无关），返回推送结果。"""
    try:
        async with httpx.AsyncClient(timeout=settings.timeout) as client:
            resp = await client.post(url, json=payload)
    except httpx.HTTPError as exc:
        return PushResult(False, 0, f"网络错误：{exc}", fmt)

    raw = resp.text[:400]
    if resp.status_code >= 400:
        return PushResult(False, resp.status_code, raw, fmt, raw)

    body: dict[str, Any] = {}
    try:
        parsed = resp.json()
        body = parsed if isinstance(parsed, dict) else {}
    except ValueError:
        body = {}

    # 各平台的业务错误码：企业微信/钉钉 errcode、飞书 code/StatusCode
    for key in ("errcode", "code", "StatusCode"):
        value = body.get(key)
        if isinstance(value, int) and value != 0:
            msg = body.get("errmsg") or body.get("msg") or body.get("StatusMessage") or ""
            return PushResult(False, resp.status_code,
                              f"{key}={value} {msg}".strip(), fmt, raw)

    # 200 但没有 JSON（比如被网关拦截返回 HTML），多半也不是成功
    if not body:
        return PushResult(False, resp.status_code,
                          "响应不是 JSON，可能被代理/网关拦截", fmt, raw)

    return PushResult(True, resp.status_code, "ok", fmt, raw)


async def push_alert(settings: WebhookSettings, *, title: str, text: str) -> PushResult:
    """推送一条纯文本提醒（失败通知等），所有平台都按文本发送。"""
    if not settings.configured:
        return PushResult(False, 0, "未启用或未配置 url", settings.format)
    url = settings.url
    if settings.format == "dingtalk":
        url = sign_dingtalk(url, settings.secret)
    payload = build_payload(settings.format, title=title, text=text, secret=settings.secret)
    return await _post_text(settings, url, payload, settings.format)


async def _send_feishu(settings: WebhookSettings, *, url: str, title: str,
                       text: str, stats: dict[str, Any] | None = None,
                       items: Sequence[dict[str, Any]] | None = None) -> PushResult:
    """飞书专用：自动拼地址、加签、用消息卡片。"""
    target = feishu.normalize_url(url)
    payload = feishu.build_card(
        date=str((stats or {}).get("date") or "今日"),
        stats=stats or {},
        analysis=(stats or {}).get("_analysis") or {},
        items=items or [],
        mode=settings.mode,
        report_url=settings.report_url,
    )
    if settings.secret:
        payload.update(feishu.sign(settings.secret))

    try:
        async with httpx.AsyncClient(timeout=settings.timeout) as client:
            resp = await client.post(target, json=payload)
    except httpx.HTTPError as exc:
        return PushResult(False, 0, f"网络错误：{exc}", "feishu")

    raw = resp.text[:400]
    if resp.status_code >= 400:
        return PushResult(False, resp.status_code, raw, "feishu", raw)

    body: dict[str, Any] = {}
    try:
        parsed = resp.json()
        body = parsed if isinstance(parsed, dict) else {}
    except ValueError:
        body = {}

    for key in ("code", "StatusCode"):
        value = body.get(key)
        if isinstance(value, int) and value != 0:
            msg = body.get("msg") or body.get("StatusMessage") or ""
            return PushResult(False, resp.status_code, f"{key}={value} {msg}".strip(),
                              "feishu", raw)
    if not body:
        return PushResult(False, resp.status_code,
                          "响应不是 JSON，可能被代理/网关拦截", "feishu", raw)
    return PushResult(True, resp.status_code, "ok", "feishu", raw)


async def push_daily(settings: WebhookSettings, *, date: str,
                     stats: dict[str, Any], analysis: dict[str, Any],
                     items: Sequence[dict[str, Any]] | None = None) -> PushResult:
    """把某天的日报推出去（内容按 mode 决定摘要还是全文）。"""
    if not settings.configured:
        return PushResult(False, 0, "未启用或未配置 url", settings.format)
    title, text = build_message(
        date=date, stats=stats, analysis=analysis, items=items, mode=settings.mode
    )
    enriched = {**stats, "date": date, "_analysis": analysis}
    return await send(settings, title=title, text=text, stats=enriched, items=items)
