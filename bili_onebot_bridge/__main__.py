"""命令行入口：python -m bili_onebot_bridge [-c config.toml] [--check]"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import signal
import sys

from . import __version__
from .bridge import Bridge, setup_logging
from .config import load_config


async def _async_main(cfg, check_only: bool) -> int:
    bridge = Bridge(cfg)
    info = await bridge.bili.login()
    print(f"B 站登录成功: {info['uname']} (mid={info['mid']})")
    if check_only:
        await bridge.bili.close()
        print("配置自检通过（未连接 OneBot）")
        return 0

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, lambda: asyncio.create_task(bridge.stop()))

    await bridge.run()
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="bili-onebot-bridge",
        description="B 站私信 <-> OneBot v11 桥（给 AstrBot 当协议端用）",
    )
    ap.add_argument("-c", "--config", default=None, help="配置文件路径（默认 ./config.toml）")
    ap.add_argument("--check", action="store_true", help="只校验 B 站登录态与配置，不启动桥")
    ap.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    args = ap.parse_args(argv)

    cfg = load_config(args.config)
    setup_logging(cfg.bridge.log_level, cfg.bridge.log_file)

    if not cfg.bili.sessdata:
        print("错误：缺少 SESSDATA（配置文件 [bili] sessdata 或环境变量 BILI_BRIDGE_BILI_SESSDATA）", file=sys.stderr)
        return 2

    try:
        return asyncio.run(_async_main(cfg, args.check))
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
