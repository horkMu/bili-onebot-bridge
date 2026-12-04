"""桥接主逻辑：B 站私信 <-> OneBot v11 <-> AstrBot。

数据流：
  B 站私信 --轮询--> fetch_messages --> 去重 --> OneBot message.private 事件 --> AstrBot
  AstrBot --send_private_msg--> OneBot action --> 文本/图片 --> B 站 send_msg

UID 映射是关键：把 B 站 mid 映射成某个 QQ 号后，AstrBot 侧看到的就是一个
"正常的 QQ 好友"，会话历史、白名单、管理员权限全部原样复用。
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Any

from .bili_client import BiliClient, BiliError, parse_incoming
from .config import Config
from .onebot import (
    OneBotReverseClient,
    parse_chain,
    seg_image_base64,
    seg_text,
)

log = logging.getLogger("bili-bridge")

STATE_VERSION = 1


class StateStore:
    """去重游标持久化，避免重启后把历史消息重灌一遍。"""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._data: dict[str, Any] = {"version": STATE_VERSION, "talkers": {}}
        self._dirty = False
        self.load()

    def load(self) -> None:
        try:
            if self.path.is_file():
                raw = json.loads(self.path.read_text("utf-8"))
                if isinstance(raw, dict):
                    raw.setdefault("version", STATE_VERSION)
                    raw.setdefault("talkers", {})
                    self._data = raw
        except Exception as e:
            log.warning("读取状态文件失败，按空状态启动: %s", e)

    def save(self) -> None:
        if not self._dirty:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._data, ensure_ascii=False), "utf-8")
            tmp.replace(self.path)
            self._dirty = False
        except Exception as e:
            log.warning("写入状态文件失败: %s", e)

    @property
    def talkers(self) -> dict[str, Any]:
        return self._data["talkers"]

    def get(self, talker: int) -> dict[str, Any] | None:
        return self.talkers.get(str(talker))

    def ensure(self, talker: int) -> dict[str, Any]:
        key = str(talker)
        t = self.talkers.get(key)
        if t is None:
            t = {"seen": [], "last_ts": 0, "initialized": False}
            self.talkers[key] = t
            self._dirty = True
        t.setdefault("seen", [])
        t.setdefault("last_ts", 0)
        t.setdefault("initialized", False)
        return t

    def mark_seen(self, talker: int, keys: list[str]) -> None:
        t = self.ensure(talker)
        seen: list[str] = t["seen"]
        seen.extend(keys)
        if len(seen) > 800:
            del seen[: len(seen) - 800]
        self._dirty = True

    def is_seen(self, talker: int, key: str) -> bool:
        t = self.ensure(talker)
        return key in t["seen"]


def _msg_key(item: dict) -> str:
    return f"{item.get('msg_key') or 0}:{item.get('ts') or 0}:{item.get('seqno') or 0}"


class Bridge:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.bili = BiliClient(
            sessdata=cfg.bili.sessdata,
            bili_jct=cfg.bili.bili_jct,
            user_agent=cfg.bili.user_agent,
            timeout=cfg.bili.timeout,
            buvid3=cfg.bili.buvid3,
            buvid4=cfg.bili.buvid4,
            max_image_bytes=cfg.bili.max_image_bytes,
        )
        self.bili.send_min_gap = cfg.bili.send_min_gap
        state_path = Path(cfg.bridge.state_file)
        if not state_path.is_absolute():
            state_path = Path.cwd() / state_path
        self.state = StateStore(state_path)

        # B 站 mid -> OneBot user_id；以及反向表
        self._up = dict(cfg.bridge.mapping)
        self._down = {v: k for k, v in cfg.bridge.mapping.items()}

        self.onebot = OneBotReverseClient(
            url=cfg.onebot.url,
            token=cfg.onebot.token,
            self_id=cfg.onebot.self_id,
            on_action=self._handle_action,
            reconnect_min=cfg.onebot.reconnect_min,
            reconnect_max=cfg.onebot.reconnect_max,
            heartbeat=cfg.onebot.heartbeat,
        )
        self._stop = asyncio.Event()

    # ---------------- 启动 ----------------
    async def run(self) -> None:
        info = await self.bili.login()
        log.info("B 站登录成功: %s (mid=%s)", info["uname"], info["mid"])
        if self.cfg.bridge.mapping:
            log.info("UID 映射: %s", self.cfg.bridge.mapping)

        tasks = [
            asyncio.create_task(self.onebot.run(), name="onebot"),
            asyncio.create_task(self._poll_loop(), name="poll"),
            asyncio.create_task(self._save_loop(), name="state"),
        ]
        try:
            await self._stop.wait()
        finally:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            self.state.save()
            await self.bili.close()

    async def stop(self) -> None:
        self._stop.set()

    async def _save_loop(self) -> None:
        while True:
            await asyncio.sleep(10)
            self.state.save()

    # ---------------- B 站 -> AstrBot ----------------
    async def _poll_loop(self) -> None:
        await self.onebot.wait_connected(timeout=15)
        while True:
            try:
                await self._poll_once()
            except asyncio.CancelledError:
                raise
            except BiliError as e:
                log.warning("轮询失败: %s", e)
                if e.code in (-101, 25005):
                    log.error("登录态可能失效，请更新 SESSDATA")
            except Exception as e:
                log.warning("轮询异常: %s", e)
            await asyncio.sleep(self.cfg.bili.poll_interval)

    async def _poll_once(self) -> None:
        sessions = await self.bili.new_sessions(size=20)
        talkers: list[int] = []
        for s in sessions:
            tid = int(s.get("talker_id") or 0)
            st = int(s.get("session_type") or 1)
            if tid and st == 1 and tid != self.bili.self_uid:
                talkers.append(tid)
        if not talkers:
            return

        for talker in talkers:
            await self._pull_talker(talker)

    async def _pull_talker(self, talker: int) -> None:
        if self.cfg.bridge.allow_mids and talker not in self.cfg.bridge.allow_mids:
            return
        try:
            raw = await self.bili.fetch_messages(talker, size=self.cfg.bili.msg_batch)
        except BiliError as e:
            log.debug("拉取会话 %s 失败: %s", talker, e)
            return

        items = [x for x in (parse_incoming(r) for r in raw) if x]
        items.sort(key=lambda x: (int(x.get("ts") or 0), int(x.get("seqno") or 0)))

        st = self.state.ensure(talker)
        first_time = not st.get("initialized")

        new_items = [x for x in items if not self.state.is_seen(talker, _msg_key(x))]
        if first_time:
            st["initialized"] = True
            self.state.mark_seen(talker, [_msg_key(x) for x in items])
            if not self.cfg.bili.catchup_on_start:
                log.info("首次见到会话 %s，跳过 %d 条历史消息", talker, len(items))
                return
        elif not new_items:
            return
        else:
            self.state.mark_seen(talker, [_msg_key(x) for x in new_items])

        for item in new_items:
            if int(item.get("sender") or 0) == self.bili.self_uid:
                continue  # 自己发的（其他端），不回灌
            if int(item.get("sender") or 0) in (0,):
                continue
            if item["msg_type"] in self.cfg.bridge.ignore_msg_types:
                continue
            await self._relay_to_onebot(talker, item)

    async def _relay_to_onebot(self, talker: int, item: dict) -> None:
        user_id = self._up.get(talker, talker)
        kind = item.get("kind")
        segments: list[dict] = []

        if kind == "text":
            text = (item.get("text") or "").strip()
            if not text:
                return
            segments.append(seg_text(text))
        elif kind == "image":
            url = item.get("url") or ""
            if not url:
                return
            data = await self.bili.download_image(url)
            if data:
                segments.append(seg_image_base64(base64.b64encode(data).decode()))
                log.info("收到 %s 的图片 %d 字节，已转为 base64", talker, len(data))
            else:
                segments.append(seg_text("[对方发送了一张图片，但下载失败]"))
        else:
            text = (item.get("text") or "").strip()
            if not text:
                return
            segments.append(seg_text(f"[不支持的B站消息类型 {item['msg_type']}] {text}"))

        try:
            await self.onebot.send_private_message(user_id, segments)
            log.info("B站 %s -> OneBot %s 已投递", talker, user_id)
        except Exception as e:
            log.warning("投递到 AstrBot 失败: %s", e)
            return

        # 标记已读，避免 B 站端一直红点
        seqno = int(item.get("seqno") or 0)
        if seqno:
            asyncio.create_task(self.bili.update_ack(talker, seqno))

    # ---------------- AstrBot -> B 站 ----------------
    async def _handle_action(self, action: str, params: dict) -> Any:
        if action in ("send_private_msg", "send_msg"):
            return await self._action_send(params)
        if action == "send_group_msg":
            raise RuntimeError("本桥不支持群消息，只桥接私信")
        if action == "get_login_info":
            return {"user_id": self.cfg.onebot.self_id, "nickname": "BiliBridge"}
        if action == "get_status":
            return {"online": True, "good": True}
        if action == "get_version_info":
            return {
                "app_name": "bili-onebot-bridge",
                "app_version": "1.0.0",
                "protocol_version": "v11",
            }
        if action == "can_send_image":
            return {"yes": True}
        if action == "can_send_record":
            return {"yes": False}
        if action == "get_friend_list":
            return [
                {"user_id": uid, "nickname": str(uid), "remark": ""}
                for uid in self._down.keys()
            ]
        if action == "get_stranger_info":
            uid = int(params.get("user_id") or 0)
            return {"user_id": uid, "nickname": str(uid), "sex": "unknown", "age": 0}
        raise RuntimeError(f"不支持的 OneBot action: {action}")

    async def _action_send(self, params: dict) -> dict:
        mt = params.get("message_type") or "private"
        if mt != "private":
            raise RuntimeError("只支持 private 消息")
        user_id = int(params.get("user_id") or params.get("group_id") or 0)
        if not user_id:
            raise RuntimeError("缺少 user_id")
        talker = self._down.get(user_id, user_id)
        if self.cfg.bridge.allow_mids and talker not in self.cfg.bridge.allow_mids:
            raise RuntimeError(f"B 站 mid {talker} 不在允许列表中")

        segments = parse_chain(params.get("message"))
        if not segments:
            raise RuntimeError("空消息")

        # 合并连续文本，图片单独发
        buffer: list[str] = []
        sent_text = False
        sent_image = False

        async def flush() -> None:
            nonlocal sent_text
            if not buffer:
                return
            text = "".join(buffer).strip()
            buffer.clear()
            if text:
                await self.bili.send_text(
                    talker, text, chunk_bytes=self.cfg.bili.text_chunk_bytes
                )
                sent_text = True

        for seg in segments:
            t = seg.get("type")
            data = seg.get("data") or {}
            if t == "text":
                buffer.append(str(data.get("text") or ""))
            elif t == "image":
                await flush()
                raw = await self._load_image(data)
                if not raw:
                    buffer.append("[图片发送失败]")
                    continue
                await self.bili.send_image(talker, raw)
                sent_image = True
            elif t in ("at", "reply", "face", "record", "video", "file"):
                continue  # B 站私信不支持，静默跳过
            else:
                buffer.append(str(data.get("text") or ""))
        await flush()

        log.info(
            "OneBot %s -> B站 %s 已发送 (text=%s image=%s)",
            user_id,
            talker,
            sent_text,
            sent_image,
        )
        return {"message_id": int(time.time() * 1000) % (2**31 - 1)}

    async def _load_image(self, data: dict) -> bytes | None:
        """把 OneBot image 段的 data.file 变成原始字节。"""
        raw = data.get("file") or data.get("url") or ""
        if not isinstance(raw, str):
            return None
        if raw.startswith("base64://"):
            try:
                return base64.b64decode(raw[len("base64://"):])
            except Exception as e:
                log.warning("base64 图片解码失败: %s", e)
                return None
        if raw.startswith("data:") and "," in raw:
            try:
                return base64.b64decode(raw.split(",", 1)[1])
            except Exception:
                return None
        if raw.startswith(("http://", "https://")):
            return await self._fetch_remote(raw)
        # 本地路径
        p = Path(raw[7:] if raw.startswith("file://") else raw)
        if p.is_file():
            try:
                return p.read_bytes()
            except Exception as e:
                log.warning("读取本地图片失败 %s: %s", p, e)
        log.warning("无法解析的图片引用: %.120s", raw)
        return None

    async def _fetch_remote(self, url: str) -> bytes | None:
        import aiohttp

        try:
            async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=self.cfg.bili.timeout)
            ) as s:
                async with s.get(url) as r:
                    if r.status != 200:
                        log.warning("下载图片 HTTP %s: %s", r.status, url[:100])
                        return None
                    b = await r.read()
                    if len(b) > self.cfg.bili.max_image_bytes:
                        return None
                    return b
        except Exception as e:
            log.warning("下载图片异常 %s: %s", url[:100], e)
            return None


def setup_logging(level: str, log_file: str = "") -> None:
    handlers: list[logging.Handler] = [logging.StreamHandler()]
    if log_file:
        p = Path(log_file)
        p.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(logging.FileHandler(p, encoding="utf-8"))
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        handlers=handlers,
    )
    logging.getLogger("websockets").setLevel(logging.WARNING)
    logging.getLogger("aiohttp").setLevel(logging.WARNING)


def _noop() -> None:
    _ = os.name
    _ = re
