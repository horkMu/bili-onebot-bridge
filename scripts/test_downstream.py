"""下行链路模拟：伪造 AstrBot 发来的 OneBot action，验证桥能把文本 + 图片发到 B 站。

不依赖 WebSocket，直接调用 Bridge._handle_action，用来隔离排查
「AstrBot -> 桥 -> B 站」这一段。
"""

import asyncio
import base64
import struct
import sys
import zlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

QQ_UID = 3668220272  # 桥的 mapping 里 435216816 -> 3668220272


def make_png(w: int = 96, h: int = 96, rgb=(220, 90, 90)) -> bytes:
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
    from bili_onebot_bridge.bridge import Bridge
    from bili_onebot_bridge.config import load_config

    cfg = load_config("config.toml")
    bridge = Bridge(cfg)
    await bridge.bili.login()

    try:
        r = await bridge._handle_action(
            "send_private_msg",
            {
                "message_type": "private",
                "user_id": QQ_UID,
                "message": [
                    {"type": "text", "data": {"text": "【OneBot 下行模拟】AstrBot → B站 文本 OK"}}
                ],
            },
        )
        print(f"[1/2] 文本 action OK ret={r}")

        png = make_png()
        b64 = base64.b64encode(png).decode()
        r = await bridge._handle_action(
            "send_private_msg",
            {
                "message_type": "private",
                "user_id": QQ_UID,
                "message": [
                    {"type": "text", "data": {"text": "【OneBot 下行模拟】下面是图片："}},
                    {"type": "image", "data": {"file": "base64://" + b64}},
                    {"type": "text", "data": {"text": "图片发送完成"}},
                ],
            },
        )
        print(f"[2/2] 图文混合 action OK ret={r}")
        return 0
    finally:
        await bridge.bili.close()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
