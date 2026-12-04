"""OneBot v11 反向 WebSocket 客户端（角色 universal）。

AstrBot 的 aiocqhttp 适配器是 server 侧（默认 0.0.0.0:6199），本模块作为
客户端连过去，等价于 NapCat / Lagrange 的位置。

握手要求（少一个就 401/403，实测）：
- 路径 /ws（universal 端点，同时收发）
- Header `X-Self-ID: <bot qq>`
- Header `X-Client-Role: universal`
- Header `Authorization: Token <ws_reverse_token>`
"""

from __future__ import annotations

import asyncio
import inspect
import json
import time
from collections.abc import Awaitable, Callable
from typing import Any

import websockets

EventSender = Callable[[dict], Awaitable[None]]
ActionHandler = Callable[[str, dict], Awaitable[Any]]


def _connect_kwargs(headers: dict[str, str]) -> dict[str, Any]:
    """兼容 websockets 新旧版本的 header 关键字。"""
    sig = inspect.signature(websockets.connect)
    if "additional_headers" in sig.parameters:
        return {"additional_headers": headers}
    return {"extra_headers": headers}


class OneBotReverseClient:
    def __init__(
        self,
        url: str,
        token: str,
        self_id: int,
        on_action: ActionHandler,
        reconnect_min: float = 1.0,
        reconnect_max: float = 30.0,
        heartbeat: float = 25.0,
    ) -> None:
        self.url = url
        self.token = token
        self.self_id = self_id
        self._on_action = on_action
        self._reconnect_min = reconnect_min
        self._reconnect_max = reconnect_max
        self._heartbeat = heartbeat
        self._ws: Any = None
        self._closed = False
        self._connected = asyncio.Event()

    # ---------------- 连接管理 ----------------
    async def run(self) -> None:
        """保持长连接直到 stop()。"""
        backoff = self._reconnect_min
        while not self._closed:
            try:
                await self._connect_once()
                backoff = self._reconnect_min
            except asyncio.CancelledError:
                raise
            except Exception:
                pass
            finally:
                self._connected.clear()
                self._ws = None
            if self._closed:
                break
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, self._reconnect_max)

    async def _connect_once(self) -> None:
        headers = {
            "X-Self-ID": str(self.self_id),
            "X-Client-Role": "universal",
            "User-Agent": "bili-onebot-bridge/1.0",
        }
        if self.token:
            headers["Authorization"] = f"Token {self.token}"
        async with websockets.connect(
            self.url,
            max_size=64 * 1024 * 1024,
            ping_interval=20,
            ping_timeout=20,
            **_connect_kwargs(headers),
        ) as ws:
            self._ws = ws
            self._connected.set()
            hb = asyncio.create_task(self._heartbeat_loop())
            try:
                await self._send_meta("lifecycle", {"sub_type": "connect"})
                async for message in ws:
                    await self._handle_raw(message)
            finally:
                hb.cancel()

    async def stop(self) -> None:
        self._closed = True
        ws = self._ws
        if ws is not None:
            try:
                await ws.close()
            except Exception:
                pass

    @property
    def connected(self) -> bool:
        return self._connected.is_set()

    async def wait_connected(self, timeout: float = 10.0) -> bool:
        try:
            await asyncio.wait_for(self._connected.wait(), timeout)
            return True
        except asyncio.TimeoutError:
            return False

    # ---------------- 收：action 请求 ----------------
    async def _handle_raw(self, message: Any) -> None:
        if isinstance(message, bytes):
            try:
                message = message.decode("utf-8", "replace")
            except Exception:
                return
        try:
            payload = json.loads(message)
        except Exception:
            return
        if not isinstance(payload, dict):
            return
        action = payload.get("action")
        if not action:
            return  # 不是 API 调用，忽略
        params = payload.get("params") or {}
        echo = payload.get("echo")
        try:
            data = await self._on_action(action, params)
            await self._send_raw(
                {"status": "ok", "retcode": 0, "data": data, "echo": echo}
            )
        except Exception as e:
            await self._send_raw(
                {
                    "status": "failed",
                    "retcode": 200,
                    "data": None,
                    "echo": echo,
                    "wording": str(e)[:500],
                }
            )

    # ---------------- 发：事件 ----------------
    async def _send_raw(self, payload: dict) -> None:
        ws = self._ws
        if ws is None:
            raise RuntimeError("OneBot 未连接")
        await ws.send(json.dumps(payload, ensure_ascii=False))

    async def _send_meta(self, meta_type: str, extra: dict | None = None) -> None:
        payload = {
            "post_type": "meta_event",
            "meta_event_type": meta_type,
            "self_id": self.self_id,
            "time": int(time.time()),
            "interval": int(self._heartbeat * 1000),
            "status": {"online": True, "good": True},
        }
        if extra:
            payload.update(extra)
        try:
            await self._send_raw(payload)
        except Exception:
            pass

    async def _heartbeat_loop(self) -> None:
        while True:
            await asyncio.sleep(self._heartbeat)
            await self._send_meta("heartbeat")

    async def send_private_message(
        self,
        user_id: int,
        message: list[dict],
        message_id: int | None = None,
    ) -> None:
        """把一条私信事件推给 AstrBot。"""
        payload = {
            "post_type": "message",
            "message_type": "private",
            "sub_type": "friend",
            "time": int(time.time()),
            "self_id": self.self_id,
            "user_id": int(user_id),
            "message_id": message_id if message_id is not None else _next_msg_id(),
            "message": message,
            "raw_message": _raw_text(message),
            "font": 0,
            "sender": {
                "user_id": int(user_id),
                "nickname": str(user_id),
                "card": "",
                "role": "member",
            },
        }
        await self._send_raw(payload)


_seq = int(time.time() * 1000) % 100000000


def _next_msg_id() -> int:
    global _seq
    _seq = (_seq + 1) % (2**31 - 1)
    return _seq


def _raw_text(message: list[dict]) -> str:
    out = []
    for seg in message:
        t = seg.get("type")
        if t == "text":
            out.append(str((seg.get("data") or {}).get("text") or ""))
        elif t == "image":
            out.append("[图片]")
        else:
            out.append(f"[{t}]")
    return "".join(out)


# ---------------- 消息段构造 ----------------
def seg_text(text: str) -> dict:
    return {"type": "text", "data": {"text": text}}


def seg_image_base64(b64: str) -> dict:
    return {"type": "image", "data": {"file": f"base64://{b64}"}}


def parse_chain(message: Any) -> list[dict]:
    """把 AstrBot 传来的 message 归一化成消息段列表。

    AstrBot 可能传：
    - list[{type,data}]（标准 OneBot 数组格式）
    - 纯字符串（少数插件直接 set message）
    - {"type","data"} 单段
    """
    if isinstance(message, str):
        return [seg_text(message)]
    if isinstance(message, dict):
        if "type" in message:
            return [message]
        return []
    out: list[dict] = []
    if isinstance(message, list):
        for item in message:
            if isinstance(item, str):
                out.append(seg_text(item))
            elif isinstance(item, dict) and item.get("type"):
                out.append(item)
    return out
