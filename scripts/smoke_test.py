"""桥的端到端自检：登录 → 发文本 → 上传图片 → 发图片。"""

import asyncio
import io
import struct
import sys
import zlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def make_png(w: int = 64, h: int = 64, rgb=(80, 160, 240)) -> bytes:
    def chunk(tag: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + tag
            + data
            + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
        )

    raw = b"".join(b"\x00" + bytes(rgb) * w for _ in range(h))
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(raw, 9))
        + chunk(b"IEND", b"")
    )


async def main() -> int:
    from bili_onebot_bridge.bili_client import BiliClient
    from bili_onebot_bridge.config import load_config

    cfg = load_config("config.toml")
    client = BiliClient(
        sessdata=cfg.bili.sessdata,
        bili_jct=cfg.bili.bili_jct,
        user_agent=cfg.bili.user_agent,
        timeout=cfg.bili.timeout,
        buvid3=cfg.bili.buvid3,
        buvid4=cfg.bili.buvid4,
    )
    try:
        info = await client.login()
        print(f"[1/3] 登录 OK: {info['uname']} mid={info['mid']}")

        peer = cfg.bridge.allow_mids[0]
        await client.send_text(peer, "【bili-onebot-bridge】下行链路自检：文本消息 OK")
        print(f"[2/3] 文本已发送 -> {peer}")

        png = make_png()
        up = await client.upload_image(png, filename="probe.png")
        print(f"[3/3] 图片上传 OK: {up['image_url'][:80]}... {up.get('image_width')}x{up.get('image_height')}")
        await client.send_image(peer, png)
        print("      图片消息已发送")
        return 0
    finally:
        await client.close()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
