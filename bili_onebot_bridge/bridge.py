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

    async def reload_config(self, new_cfg: Config) -> list[str]:
        """配置页保存后热应用，返回需要重启服务才生效的项。"""
        old = self.cfg
        needs_restart: list[str] = []

        if (
            new_cfg.bili.sessdata != old.bili.sessdata
            or new_cfg.bili.bili_jct != old.bili.bili_jct
        ):
            self.bili._sessdata = new_cfg.bili.sessdata.strip()
            self.bili._bili_jct = (new_cfg.bili.bili_jct or "").strip()
            await self.bili.close()
            try:
                info = await self.bili.login()
                log.info("凭据已更新并重新登录: %s", info.get("uname"))
            except Exception as e:
                log.error("新凭据登录失败: %s", e)

        self.bili.send_min_gap = new_cfg.bili.send_min_gap
        self.bili._max_image = new_cfg.bili.max_image_bytes
        self._up = dict(new_cfg.bridge.mapping)
        self._down = {v: k for k, v in new_cfg.bridge.mapping.items()}

        # 这几项牵涉到已建立的 WebSocket 与 session 存储，热改容易半死不活
        if new_cfg.onebot.url != old.onebot.url or new_cfg.onebot.token != old.onebot.token:
            needs_restart.append("onebot.url / onebot.token")
        if new_cfg.onebot.self_id != old.onebot.self_id:
            needs_restart.append("onebot.self_id")
        if Path(new_cfg.bridge.state_file) != Path(old.bridge.state_file):
            needs_restart.append("bridge.state_file")

        self.cfg = new_cfg
        return needs_restart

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
            sender = int(item.get("sender") or 0)
            if sender == self.bili.self_uid:
                continue  # 自己发的（其他端），不回灌
            if sender in (0,):
                continue
            # 会话层已经按 allow_mids 过滤过 talker，这里再按发送者过滤一次：
            # session_type=1 的会话里 sender 一般等于 talker，但 B 站偶尔会把
            # 系统号/客服号塞进同一个会话，光过滤 talker 不够。
            if self.cfg.bridge.allow_mids and sender not in self.cfg.bridge.allow_mids:
                log.info("跳过非白名单 UID %s 的消息（会话 %s）", sender, talker)
                continue
            if item["msg_type"] in self.cfg.bridge.ignore_msg_types:
                continue
            await self._relay_to_onebot(talker, item, items)

    def _slice_context(
        self, history: list[dict], pos: int, size: int, item: dict
    ) -> list[dict]:
        """从历史里切出要当前文的那几条。

        两道闸门，先时间后条数：
        1. `context_window_minutes` 丢掉太旧的 —— 隔三天再聊，把三天前的
           对话灌进去只会让模型接着旧话题走；
        2. 再按 `context_size` 取最近 N 条。
        顺序不能反：先截条数会让"最近 6 条都在时间窗外"时留下空上下文，
        虽然结果一样，但先按时间过滤语义更直白、也不会白占配额。
        """
        pool = history[:pos]
        window = int(self.cfg.bridge.context_window_minutes or 0)
        if window > 0:
            # 以当前这条消息的时间为基准；它异常（ts=0）时退回本机时间
            base = int(item.get("ts") or 0) or int(time.time())
            floor = base - window * 60
            pool = [x for x in pool if int(x.get("ts") or 0) >= floor]
        return pool[-size:]

    @staticmethod
    def _fmt_ts(ts: int) -> str:
        """把秒级时间戳格式化成本地时间；0 或异常值返回空串。"""
        if not ts:
            return ""
        try:
            return time.strftime("%m-%d %H:%M", time.localtime(ts))
        except (OSError, ValueError, OverflowError):
            return ""

    def _build_context(self, item: dict, history: list[dict]) -> str:
        """把当前消息之前的若干条私信整理成一段上下文。

        AstrBot 自己会维护会话历史，但桥重启、换平台、或者用户在两端交替
        发言时，它看到的上下文会断。这里在每条新私信前补一小段近文，
        让模型不至于"失忆"。条数由 bridge.context_size 控制，0 为关闭。

        每条带上发送时间，块首带上"现在"——模型据此能判断"这个梗是三小时前
        说的还是昨天的"，也能答"我们昨天聊到哪了"这类问题。
        """
        size = int(self.cfg.bridge.context_size or 0)
        if size <= 0 or not history:
            return ""
        key = _msg_key(item)
        pos = len(history)
        for i, x in enumerate(history):
            if _msg_key(x) == key:
                pos = i
                break
        ctx = self._slice_context(history, pos, size, item)
        lines: list[str] = []
        for x in ctx:
            sender = int(x.get("sender") or 0)
            if int(x.get("msg_type") or 0) == 2 or x.get("kind") == "image":
                body = "[图片]"
            else:
                body = (x.get("text") or "").strip().replace("\n", " ")
            if not body:
                continue
            # 站在模型（机器人账号）的视角：自己发的是"我"，对面发的是"你"
            me = self.bili.self_uid
            who = "我" if (me and sender == me) else "你"
            stamp = self._fmt_ts(int(x.get("ts") or 0))
            head = f"[{stamp}] " if stamp else ""
            lines.append(f"{head}{who}: {body[:200]}")
        if not lines:
            return ""
        text = "\n".join(lines)
        limit = int(self.cfg.bridge.context_max_chars or 0)
        if limit and len(text) > limit:
            text = text[-limit:]
            nl = text.find("\n")
            if nl > 0:
                text = text[nl + 1 :]
        now = time.strftime("%m-%d %H:%M", time.localtime())
        return (
            f"[以下是本会话最近的私信记录，当前时间 {now}，"
            "行首方括号是各条消息的发送时间，仅作上下文参考，不要重复回应]\n"
            f"{text}\n[/上下文]"
        )

    async def _relay_to_onebot(
        self, talker: int, item: dict, history: list[dict] | None = None
    ) -> None:
        user_id = self._up.get(talker, talker)
        kind = item.get("kind")
        segments: list[dict] = []

        ctx = self._build_context(item, history or [])
        if ctx:
            segments.append(seg_text(ctx + "\n\n"))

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

        # 排障用：AstrBot 的 respond 阶段会把 Image 单独拆成一条 action，
        # 不打印原始段类型就分不清「没发图」和「发了但桥没认出来」。
        log.info(
            "收到消息段: %s",
            [
                {
                    "type": s.get("type"),
                    "file": str((s.get("data") or {}).get("file") or "")[:60],
                    "text": str((s.get("data") or {}).get("text") or "")[:40],
                }
                for s in segments
            ],
        )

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
