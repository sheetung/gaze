"""命令行入口。

    gaze login-check                检查 Cookie 是否有效
    gaze ingest --date 2026-12-06   只抓取观看历史入库
    gaze summarize --date ...       只做单条总结（跳过已完成的）
    gaze report  --date ...         只重算当日汇总并渲染
    gaze run                        抓取 + 总结 + 汇总 + 输出（默认昨天）
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from contextlib import nullcontext
from pathlib import Path

from . import backup
from .config import Config, ConfigError, load_config


def _progress(msg: str) -> None:
    if msg.startswith("→") or msg.startswith("×"):
        sys.stderr.write(msg + "\n")
    else:
        sys.stdout.write(msg + "\n")
    sys.stdout.flush()


def _load(args: argparse.Namespace) -> Config:
    overrides = {}
    if args.data_dir:
        overrides.setdefault("general", {})["data_dir"] = args.data_dir
    if getattr(args, "config", None):
        return load_config(args.config, overrides=overrides)
    return load_config(overrides=overrides)


async def _cmd_login_check(config: Config, confirm_uid=None) -> int:
    from . import account_owner as owners
    from .fetch.account import LoginError, verify
    from .store import Store

    if not config.bilibili.has_login:
        print("未配置 SESSDATA：请设置环境变量 BILI_SESSDATA，或在 config.toml 的 [bilibili] 段填写。")
        return 2
    try:
        declared = config.bilibili.account_uid
        expected = owners.parse_uid(declared) if declared else None
        if confirm_uid is not None:
            parsed = owners.parse_uid(confirm_uid)
            if expected and expected != parsed:
                raise owners.AccountError('mismatch')
            expected = parsed
        if config.db_path.is_file():
            with Store(config.db_path) as store:
                bound = owners.owner(store)
                if expected and bound and expected != bound:
                    raise owners.AccountError('mismatch')
                expected = bound or expected
        candidate = await verify(config.bilibili, expected)
        if confirm_uid is not None:
            with Store(config.db_path) as store:
                owners.bind(store, candidate.uid, allow_legacy=True)
            print('已核对并绑定当前历史库。')
        print(f'✓ 已登录，观看历史可读取：{candidate.name}（UID={candidate.uid}）')
        return 0
    except (owners.AccountError, LoginError) as exc:
        print(f'核对失败：{exc}')
        return 1
    except Exception:
        print('登录检查失败，请检查网络和配置。')
        return 1


async def _cmd_ingest(config: Config, date: str | None) -> int:
    from .service import DigestService

    config.ensure_dirs()
    with _service(config) as service:
        target = date or service.default_date()
        await service.ingest(target)
    return 0


async def _cmd_summarize(config: Config, date: str | None, force: bool) -> int:
    config.require_llm()
    config.ensure_dirs()
    with _service(config) as service:
        target = date or service.default_date()
        summary = await service.process_day(target, force=force)
    print(
        f"完成 {summary.processed} 条，跳过 {summary.skipped} 条，失败 {len(summary.failed)} 条；"
        f"依据较弱 {summary.weak_evidence} 条；token {summary.token_usage.get('total_tokens', 0)}"
    )
    for item in summary.failed:
        print(f"  × {item['bvid']} {item['title'][:30]}：{item['reason']}")
    return 0


async def _cmd_report(config: Config, date: str | None, force: bool) -> int:
    config.ensure_dirs()
    with _service(config) as service:
        target = date or service.default_date()
        result = await service.build_report(target, force=force)
        if config.webhook.configured:
            from .notify.webhook import push_daily

            push = await push_daily(
                config.webhook,
                date=target,
                stats=result.get("stats") or {},
                analysis=result.get("analysis") or {},
                items=result.get("push_items") or [],
            )
            print("Webhook 推送" + ("成功" if push.ok else f"失败：{push.detail}"))
    print(f"报表已生成（{result['items']} 条视频）：")
    for kind, path in result["files"].items():
        print(f"  {kind}: {path}")
    return 0


async def _cmd_run(config: Config, date: str | None, force: bool, no_ingest: bool) -> int:
    config.require_llm()
    if not config.bilibili.has_login and not no_ingest:
        print("提示：未配置 SESSDATA，将无法获取观看历史与字幕。")
    config.ensure_dirs()
    with _service(config) as service:
        result = await service.run(date=date, ingest=not no_ingest, force=force)
    print(
        f"\n[{result['date']}] 总结 {result.get('processed', 0)} 条，"
        f"跳过 {result.get('skipped', 0)} 条，失败 {len(result.get('failed') or [])} 条"
    )
    for item in result.get("failed") or []:
        print(f"  × {item['title'][:30]}：{item['reason']}")
    if result.get("files"):
        print("报表：")
        for kind, path in result["files"].items():
            print(f"  {kind}: {path}")
    return 0


async def _cmd_webhook_test(config: Config, args) -> int:
    """在终端/容器内直接发一条测试消息，绕开面板，便于判断是配置问题还是网络问题。"""
    from .config import WebhookSettings
    from .notify.webhook import build_message, send

    hook = WebhookSettings(
        enabled=True,
        url=args.url or config.webhook.url,
        format=(args.format or config.webhook.format or "generic").lower(),
        secret=args.secret if args.secret is not None else config.webhook.secret,
        mode="summary",
        timeout=config.webhook.timeout,
    )
    if not hook.url:
        print("没有 Webhook 地址：请在参数里给 --url，或先在面板里配置并保存")
        return 2

    title, text = build_message(
        date="示例日期",
        stats={"video_count": 0, "total_minutes": 0},
        analysis={"insights": [{"type": "测试", "text": "来自 gaze 的测试消息"}]},
    )
    parsed = urllib.parse.urlsplit(hook.url)
    print(f"发送到：{parsed.scheme}://{parsed.netloc}/…（format={hook.format}）")
    result = await send(hook, title=title, text=text)
    print("结果：", "成功" if result.ok else "失败")
    print("  status:", result.status)
    print("  detail:", result.detail)
    if result.raw:
        print("  raw  :", result.raw)
    return 0 if result.ok else 1


class _ServiceCtx:
    def __init__(self, config: Config):
        from .service import DigestService

        self.config = config
        self.service = DigestService(config, progress=_progress)

    def __enter__(self):
        return self.service

    def __exit__(self, *exc) -> None:
        self.service.store.close()


def _service(config: Config) -> _ServiceCtx:
    return _ServiceCtx(config)


def build_parser() -> argparse.ArgumentParser:
    from . import __version__ as _ver

    parser = argparse.ArgumentParser(
        prog="gaze", description="观己 gaze：B站观看日报与个人画像"
    )
    parser.add_argument("-V", "--version", action="version",
                        version=f"观己 gaze {_ver}")
    parser.add_argument("-c", "--config", help="配置文件路径（默认 ./config.toml）")
    parser.add_argument("--data-dir", help="覆盖数据目录")
    sub = parser.add_subparsers(dest="command", required=True)

    login = sub.add_parser('login-check', help='检查 B 站身份和观看历史权限')
    login.add_argument('--confirm-uid', help='输入在 B 站个人主页核实的原账号 UID，明确确认当前库的归属')

    for name, help_text in (
        ("ingest", "只抓取观看历史"),
        ("summarize", "只做单条视频总结"),
        ("report", "只生成当日汇总与报表"),
    ):
        p = sub.add_parser(name, help=help_text)
        p.add_argument("--date", help="本地日期 YYYY-MM-DD（默认昨天）")
        if name != "ingest":
            p.add_argument("--force", action="store_true", help="忽略缓存重新生成")

    p_run = sub.add_parser("run", help="完整流程（抓取→总结→汇总→输出）")
    p_run.add_argument("--date", help="本地日期 YYYY-MM-DD（默认昨天）")
    p_run.add_argument("--force", action="store_true", help="忽略缓存重新生成")
    p_run.add_argument("--no-ingest", action="store_true", help="不抓取，只用库里已有数据")

    p_hook = sub.add_parser("webhook-test", help="发一条测试消息到 Webhook（用于排查）")
    p_hook.add_argument("--url", help="临时指定地址；不填则用配置里的")
    p_hook.add_argument("--format", help="generic/wecom/dingtalk/feishu/slack")
    p_hook.add_argument("--secret", help="加签密钥（可选）")

    p_serve = sub.add_parser("serve", help="启动本地 Web 面板（设置 + 查看总结）")
    p_serve.add_argument("--host", default=None,
                         help="监听地址；不填则按设置里的「允许局域网访问」决定")
    p_serve.add_argument("--port", type=int, default=None, help="端口（默认取设置，否则 8787）")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        config = _load(args)
        from .storage.restore_guard import storage_session
        writer = args.command in ('ingest', 'summarize', 'report', 'run', 'login-check')
        with storage_session(config.data_dir) if writer else nullcontext():
            if writer:
                path = Path(args.config or os.getenv('GAZE_CONFIG_PATH') or 'config.toml').expanduser().resolve()
                if backup.recover_interrupted(config, path):
                    config = _load(args)
            return _dispatch(args, config, parser)
    except ConfigError as exc:
        print(f"配置错误：{exc}", file=sys.stderr)
        return 2
    except backup.BackupError as exc:
        print(f'存储维护失败：{exc}', file=sys.stderr)
        return 1
    except OSError:
        print('无法访问数据目录，请检查存储空间和目录权限。', file=sys.stderr)
        return 1


def _dispatch(args, config, parser):
    try:
        if args.command == "login-check":
            return asyncio.run(_cmd_login_check(config, args.confirm_uid))
        if args.command == "ingest":
            return asyncio.run(_cmd_ingest(config, args.date))
        if args.command == "summarize":
            return asyncio.run(_cmd_summarize(config, args.date, args.force))
        if args.command == "report":
            return asyncio.run(_cmd_report(config, args.date, args.force))
        if args.command == "run":
            return asyncio.run(_cmd_run(config, args.date, args.force, args.no_ingest))
        if args.command == "webhook-test":
            return asyncio.run(_cmd_webhook_test(config, args))
        if args.command == "serve":
            from .web import serve

            host = args.host or ("0.0.0.0" if config.allow_lan else "127.0.0.1")
            port = args.port or config.web_port
            serve(host, port, args.data_dir)
            return 0
    except ConfigError as exc:
        print(f"配置错误：{exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\n已中断。已完成的进度已保存，重跑会从断点继续。", file=sys.stderr)
        return 130
    except Exception as exc:
        print(f"运行失败：{exc}", file=sys.stderr)
        return 1
    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
