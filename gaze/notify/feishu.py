"""飞书专用 Webhook：只需 token、自动拼地址、支持加签、使用消息卡片。

设计要点
--------
* **用户只填 token**：飞书机器人地址是 ``https://open.feishu.cn/open-apis/bot/v2/hook/<token>``，
  让用户从群里复制整条 URL 容易出错（多空格、被截断），所以两种都接受：
  填完整 URL 也行，只填 UUID 也行，自动拼。
* **加签**：飞书「签名校验」开启后，必须带 ``timestamp`` 与 ``sign``，
  算法是 ``HMAC-SHA256(key=f"{ts}\\n{secret}", msg="")`` 再 base64。
* **卡片优先**：飞书对消息卡片支持最好，用 ``interactive`` 呈现结构化信息，
  比纯文本可读得多；卡片里带「查看完整日报」按钮直达本地报表。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import time
from typing import Any, Sequence
from urllib.parse import urlsplit

FEISHU_HOSTS = ("open.feishu.cn", "open.larksuite.com")
FEISHU_PATH = "/open-apis/bot/v2/hook/"

# 卡片标题配色（飞书内置色板）
_TEMPLATES = {
    "blue": "blue", "wathet": "wathet", "turquoise": "turquoise",
    "green": "green", "yellow": "yellow", "orange": "orange",
    "red": "red", "carmine": "carmine", "violet": "violet",
    "purple": "purple", "indigo": "indigo", "grey": "grey",
}


def is_feishu_url(url: str) -> bool:
    text = (url or "").strip().lower()
    return any(host in text for host in FEISHU_HOSTS)


def normalize_url(token_or_url: str) -> str:
    """接受完整 URL 或裸 token，统一成可用的 webhook 地址。"""
    raw = (token_or_url or "").strip()
    if not raw:
        return ""
    if raw.startswith("http://") or raw.startswith("https://"):
        return raw
    # 用户可能只粘贴了 UUID 或整段路径
    if raw.startswith("/"):
        raw = raw.lstrip("/")
    if raw.startswith("open-apis/"):
        return "https://open.feishu.cn/" + raw
    return f"https://open.feishu.cn{FEISHU_PATH}{raw}"


def sign(secret: str, *, timestamp: int | None = None) -> dict[str, str]:
    """飞书签名：HMAC-SHA256(key=f"{timestamp}\\n{secret}", msg=b"") → base64。"""
    if not secret:
        return {}
    ts = str(timestamp if timestamp is not None else int(time.time()))
    string_to_sign = f"{ts}\n{secret}".encode("utf-8")
    digest = hmac.new(string_to_sign, b"", hashlib.sha256).digest()
    return {"timestamp": ts, "sign": base64.b64encode(digest).decode("utf-8")}


def _fmt_minutes(minutes: float) -> str:
    total = int(round(minutes or 0))
    if total < 60:
        return f"{total} 分钟"
    return f"{total // 60} 小时 {total % 60} 分"


def build_card(
    *,
    date: str,
    stats: dict[str, Any],
    analysis: dict[str, Any],
    items: Sequence[dict[str, Any]] | None = None,
    mode: str = "summary",
    report_url: str = "",
    color: str = "pink",
) -> dict[str, Any]:
    """构造飞书消息卡片（interactive）。"""
    videos = stats.get("video_count") or 0
    minutes = stats.get("total_minutes") or 0
    completion = round((stats.get("completion_rate") or 0) * 100)

    # 主要领域：优先画像口径 by_domain，其次按 categories 计数换算
    domains = stats.get("by_domain")
    domain_text = ""
    if isinstance(domains, list) and domains:
        domain_text = " / ".join(
            f"{d.get('label', '')} {round((d.get('share') or 0) * 100)}%"
            for d in domains[:3] if d.get("label")
        )
    else:
        cats = stats.get("categories") or {}
        total = sum(cats.values()) or 1
        domain_text = " / ".join(
            f"{k} {round(v / total * 100)}%" for k, v in list(cats.items())[:3]
        )

    fields = [
        {"is_short": True, "text": {"tag": "lark_md", "content": f"**观看条数**\n{videos} 条"}},
        {"is_short": True, "text": {"tag": "lark_md", "content": f"**总时长**\n{_fmt_minutes(minutes)}"}},
        {"is_short": True, "text": {"tag": "lark_md", "content": f"**完播率**\n{completion}%"}},
    ]
    if domain_text:
        fields.append({"is_short": True,
                       "text": {"tag": "lark_md", "content": f"**主要领域**\n{domain_text}"}})

    elements: list[dict[str, Any]] = [
        {"tag": "div", "fields": fields},
    ]

    insights = analysis.get("insights") or []
    if insights:
        lines = []
        for ins in insights[:4]:
            tag = ins.get("type") or "记录"
            lines.append(f"- **[{tag}]** {ins.get('text') or ''}")
        elements.append({"tag": "hr"})
        elements.append({"tag": "div",
                         "text": {"tag": "lark_md", "content": "**收获与提醒**\n" + "\n".join(lines)}})

    themes = analysis.get("themes") or []
    if themes:
        lines = []
        for theme in themes[:3]:
            name = theme.get("name") or ""
            insight = theme.get("insight") or ""
            lines.append(f"**{name}**：{insight}" if insight else f"**{name}**")
        elements.append({"tag": "hr"})
        elements.append({"tag": "div",
                         "text": {"tag": "lark_md", "content": "**今日主题**\n" + "\n".join(lines)}})

    if mode == "full" and items:
        lines = [f"{i}. {it.get('one_liner') or it.get('title') or ''}"
                 for i, it in enumerate(list(items)[:10], 1)]
        elements.append({"tag": "hr"})
        elements.append({"tag": "div",
                         "text": {"tag": "lark_md", "content": "**单条总结**\n" + "\n".join(lines)}})

    if report_url:
        elements.append({
            "tag": "action",
            "actions": [{
                "tag": "button",
                "text": {"tag": "plain_text", "content": "查看完整日报"},
                "url": report_url,
                "type": "primary",
            }],
        })

    elements.append({
        "tag": "note",
        "elements": [{"tag": "plain_text",
                      "content": f"观己 gaze · {date} · 本地生成，数据只在你自己的机器上"}],
    })

    return {
        "msg_type": "interactive",
        "card": {
            "config": {"wide_screen_mode": True},
            "header": {
                "title": {"tag": "plain_text", "content": f"B站观看日报 · {date}"},
                "template": color if color in _TEMPLATES else "pink",
            },
            "elements": elements,
        },
    }


def extract_token(url_or_token: str) -> str:
    """从完整地址里取出 token，便于界面回显。"""
    raw = (url_or_token or "").strip()
    if raw.startswith("http"):
        path = urlsplit(raw).path
        if FEISHU_PATH in path:
            return path.split(FEISHU_PATH, 1)[1].strip("/")
        return path.rsplit("/", 1)[-1]
    return raw
