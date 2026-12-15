"""命令行入口：python -m bili_onebot_bridge [-c config.toml] [--check] [--no-webui]"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import signal
import sys
import time

from . import __version__
from .bridge import Bridge, setup_logging
from .config import Config, load_config
from .webui import WebUI


def _status_provider(bridge: Bridge):
    t0 = time.monotonic()

    def _uptime() -> str:
        sec = int(time.monotonic() - t0)
        h, sec = divmod(sec, 3600)
        m, sec = divmod(sec, 60)
        return f"{h}h{m}m" if h else f"{m}m{sec}s"

    def _snapshot() -> dict:
        return {
            "version": __version__,
            "onebot_connected": bridge.onebot.connected,
            "onebot_url": bridge.cfg.onebot.url,
            "bili_user": bridge.bili.nickname or "",
            "bili_uid": bridge.bili.self_uid or 0,
            "mapping": len(bridge.cfg.bridge.mapping),
            "allow_mids": len(bridge.cfg.bridge.allow_mids),
            "context_size": bridge.cfg.bridge.context_size,
            "uptime": _uptime(),
        }

    return _snapshot


async def _async_main(cfg: Config, check_only: bool, enable_webui: bool) -> int:
    bridge = Bridge(cfg)
    info = await bridge.bili.login()
    print(f"B 站登录成功: {info['uname']} (mid={info['mid']})")
    if check_only:
        await bridge.bili.close()
        print("配置自检通过（未连接 OneBot）")
        return 0

    webui: WebUI | None = None
    if enable_webui and cfg.webui.enable:
        webui = WebUI(cfg, reload_cb=bridge.reload_config, status_cb=_status_provider(bridge))
        try:
            await webui.start()
        except (OSError, ValueError) as e:
            await webui.close()
            print(f"警告：配置页启动失败（{e}），桥继续运行", file=sys.stderr)
            webui = None

    async def _shutdown() -> None:
        await bridge.stop()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, lambda: asyncio.create_task(_shutdown()))

    try:
        await bridge.run()
    finally:
        if webui is not None:
            await webui.close()
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="bili-onebot-bridge",
        description="B 站私信 <-> OneBot v11 桥（给 AstrBot 当协议端用）",
    )
    ap.add_argument("-c", "--config", default=None, help="配置文件路径（默认 ./config.toml）")
    ap.add_argument("--check", action="store_true", help="只校验 B 站登录态与配置，不启动桥")
    ap.add_argument("--no-webui", action="store_true", help="本次启动不开配置页")
    ap.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    args = ap.parse_args(argv)

    cfg = load_config(args.config)
    setup_logging(cfg.bridge.log_level, cfg.bridge.log_file)

    if not cfg.bili.sessdata:
        print(
            "错误：缺少 SESSDATA（配置文件 [bili] sessdata 或环境变量 BILI_BRIDGE_BILI_SESSDATA）",
            file=sys.stderr,
        )
        return 2

    try:
        return asyncio.run(_async_main(cfg, args.check, not args.no_webui))
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
