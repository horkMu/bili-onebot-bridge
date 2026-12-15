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
import collections
import datetime
import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Any

import aiohttp

from .bili_client import BiliClient, BiliError, PartialSendError, parse_incoming, read_limited_image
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

        # 本进程发出去的 msg_key，用来在上下文里区分"我说的"和"同账号别的
        # 来源说的"。只放内存：重启后旧消息本来也多半落在时间窗之外了。
        self._sent_keys: dict[int, collections.deque[int]] = {}
        # 升级后旧配置若仍把 7/14 放在 ignore_msg_types 里，提醒一次
        self._share_ignore_warned = False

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
        self._image_session: aiohttp.ClientSession | None = None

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
            if self._image_session is not None:
                await self._image_session.close()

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

        seen = set(st["seen"])
        if first_time:
            st["initialized"] = True
            if not self.cfg.bili.catchup_on_start:
                self.state.mark_seen(talker, [_msg_key(x) for x in items])
                log.info("首次见到会话 %s，跳过 %d 条历史消息", talker, len(items))
                return
            self.state.mark_seen(talker, [])

        for item in items:
            key = _msg_key(item)
            if key in seen:
                continue
            sender = int(item.get("sender") or 0)
            # 会话层已经按 allow_mids 过滤过 talker，这里再按发送者过滤一次：
            # session_type=1 的会话里 sender 一般等于 talker，但 B 站偶尔会把
            # 系统号/客服号塞进同一个会话，光过滤 talker 不够。
            if sender not in (0, self.bili.self_uid):
                if self.cfg.bridge.allow_mids and sender not in self.cfg.bridge.allow_mids:
                    log.info("跳过非白名单 UID %s 的消息（会话 %s）", sender, talker)
                elif item["msg_type"] in self.cfg.bridge.ignore_msg_types:
                    if item["msg_type"] in (7, 14) and not self._share_ignore_warned:
                        self._share_ignore_warned = True
                        log.warning(
                            "msg_type=%s 是 B 站分享消息（视频/专栏/直播等），当前被 "
                            "ignore_msg_types 忽略；如需桥接请把它从配置里移除",
                            item["msg_type"],
                        )
                else:
                    if not await self._relay_to_onebot(talker, item, items):
                        return
            seen.add(key)
            self.state.mark_seen(talker, [key])

    def _note_sent(self, talker: int, keys: Any) -> None:
        """记下本进程刚发出去的 msg_key。

        判断"这条是不是我说的"不能靠 sender 或时间：同一个 B 站账号可能
        同时被脚本、网页端、别的客户端用着，sender 全是自己。只有发送返回值
        里的 msg_key 是唯一可靠的指纹。
        """
        if not talker or not keys:
            return
        dq = self._sent_keys.get(talker)
        if dq is None:
            dq = collections.deque(maxlen=128)
            self._sent_keys[talker] = dq
        for k in keys:
            try:
                v = int(k or 0)
            except (TypeError, ValueError):
                continue
            if v:
                dq.append(v)

    def _slice_context(
        self,
        talker: int,
        history: list[dict],
        pos: int,
        size: int,
        item: dict,
    ) -> list[dict]:
        """从历史里切出要当前文的那几条。

        三道闸门，顺序是时间 -> 自身条数 -> 总条数：

        1. `context_window_minutes` 丢掉太旧的 —— 隔三天再聊，把三天前的
           对话灌进去只会让模型接着旧话题走；
        2. `context_self_size` 限制"我"说的话占几条。桥把模型回复发到 B 站后，
           下一轮轮询又会把它拉回来，如果不限制，模型会看到自己刚说过的话，
           然后顺着重复一遍。给 1~2 条做锚点就够，AstrBot 自己有完整历史；
        3. 最后按 `context_size` 取最近 N 条。

        顺序不能反：先截条数会让"最近 6 条全是我自己发的"把对方的发言挤掉。
        """
        pool = history[:pos]
        window = int(self.cfg.bridge.context_window_minutes or 0)
        if window > 0:
            # 以当前这条消息的时间为基准；它异常（ts=0）时退回本机时间
            base = int(item.get("ts") or 0) or int(time.time())
            floor = base - window * 60
            pool = [x for x in pool if int(x.get("ts") or 0) >= floor]

        self_size = int(self.cfg.bridge.context_self_size)
        if self_size >= 0:
            me = self.bili.self_uid
            kept: list[dict] = []
            mine = 0
            for x in reversed(pool):
                if me and int(x.get("sender") or 0) == me:
                    if mine >= self_size:
                        continue
                    mine += 1
                kept.append(x)
            kept.reverse()
            pool = kept

        return pool[-size:]

    # 本机时区后缀，形如 " +08:00"；算一次就够
    _tz_suffix: str = ""

    @classmethod
    def _init_tz(cls) -> None:
        if cls._tz_suffix:
            return
        try:
            off = datetime.datetime.now().astimezone().utcoffset()
        except Exception:
            off = None
        if off is None:
            cls._tz_suffix = ""
            return
        total = int(off.total_seconds())
        sign = "+" if total >= 0 else "-"
        hours, rem = divmod(abs(total), 3600)
        cls._tz_suffix = f" {sign}{hours:02d}:{rem // 60:02d}"

    @classmethod
    def _fmt_ts(cls, ts: int) -> str:
        """格式化成 `2026-12-05 00:29 +08:00`；跨年、跨时区都不歧义。

        ts 为 0 或异常值返回空串，让调用方省略时间前缀而不是写一个假时间。
        """
        if not ts:
            return ""
        cls._init_tz()
        try:
            return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts)) + cls._tz_suffix
        except (OSError, ValueError, OverflowError):
            return ""

    @staticmethod
    def _image_ref(x: dict, limit: int = 90) -> str:
        """图片在上下文里不能只是个 `[图片]`。

        模型需要知道"这儿曾经有一张图"，而且要能在需要时回去看。
        带上去掉 query 的 URL，B 站图片地址里的 query 是签名参数，
        保留会对模型造成噪音，丢掉不影响人和模型定位。
        """
        url = str(x.get("url") or "")
        if not url:
            return "[图片]"
        clean = url.split("?", 1)[0]
        if len(clean) > limit:
            clean = clean[:limit] + "…"
        return f"[图片 {clean}]"

    def _build_context(self, talker: int, item: dict, history: list[dict]) -> str:
        """把当前消息之前的若干条私信整理成一段上下文。

        AstrBot 自己会维护会话历史，但桥重启、换平台、或者用户在两端交替
        发言时，它看到的上下文会断。这里在每条新私信前补一小段近文，
        让模型不至于"失忆"。条数由 bridge.context_size 控制，0 为关闭。

        每条带发送时间和身份标签，块首带"现在"。身份标签区分三种：
        - `你`    ：对方（B 站主人）说的话
        - `我`    ：桥（模型）自己刚通过本进程发出去的
        - `我[其他终端]`：同一个 B 站账号发的，但本进程没发过 —— 脚本、
                    网页端、别的客户端，或桥重启前的历史

        第三种必须单独标出来。把它混进「我」，模型会以为自己说过脚本
        的输出，然后在那个错误前提上继续推理。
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
        ctx = self._slice_context(talker, history, pos, size, item)
        me = self.bili.self_uid
        sent_keys = self._sent_keys.get(talker) or ()
        lines: list[str] = []
        for x in ctx:
            sender = int(x.get("sender") or 0)
            if int(x.get("msg_type") or 0) == 2 or x.get("kind") == "image":
                body = self._image_ref(x)
            else:
                body = (x.get("text") or "").strip().replace("\n", " ")
            if not body:
                continue
            if me and sender == me:
                mk = int(x.get("msg_key") or 0)
                who = "我" if mk and mk in sent_keys else "我[其他终端]"
            else:
                who = "你"
            stamp = self._fmt_ts(int(x.get("ts") or 0))
            head = f"[{stamp}] " if stamp else ""
            lines.append(f"{head}{who}: {body[:200]}")
        if not lines:
            return ""

        limit = int(self.cfg.bridge.context_max_chars or 0)
        truncated = False
        if limit and sum(len(s) + 1 for s in lines) > limit:
            # 按整行丢，不切句子。切半句会让模型分不清"话说完了"和"被截断了"
            kept: list[str] = []
            total = 0
            for line in reversed(lines):
                if total + len(line) + 1 > limit and kept:
                    truncated = True
                    break
                kept.append(line)
                total += len(line) + 1
            kept.reverse()
            lines = kept

        text = "\n".join(lines)
        if truncated:
            text = "…[更早的记录因长度限制已省略]\n" + text

        now = self._fmt_ts(int(time.time()))
        return (
            f"[以下是本会话最近的私信记录，当前时间 {now}，"
            "`你`=对方，`我`=你自己，`我[其他终端]`=同一账号的其他来源"
            "（不是你说的），仅作参考，不要重复回应]\n"
            f"{text}\n[/上下文]"
        )

    async def _relay_to_onebot(
        self, talker: int, item: dict, history: list[dict] | None = None
    ) -> bool:
        if not self.onebot.connected:
            return False
        user_id = self._up.get(talker, talker)
        kind = item.get("kind")
        segments: list[dict] = []

        ctx = self._build_context(talker, item, history or [])
        if ctx:
            segments.append(seg_text(ctx + "\n\n"))

        if kind == "text":
            text = (item.get("text") or "").strip()
            if not text:
                return True
            segments.append(seg_text(text))
        elif kind == "image":
            url = item.get("url") or ""
            if not url:
                return True
            data = await self.bili.download_image(url)
            if data:
                segments.append(seg_image_base64(base64.b64encode(data).decode()))
                log.info("收到 %s 的图片 %d 字节，已转为 base64", talker, len(data))
            else:
                segments.append(seg_text("[对方发送了一张图片，但下载失败]"))
        else:
            text = (item.get("text") or "").strip()
            if not text:
                return True
            segments.append(seg_text(f"[不支持的B站消息类型 {item['msg_type']}] {text}"))

        try:
            await self.onebot.send_private_message(user_id, segments)
            log.info("B站 %s -> OneBot %s 已投递", talker, user_id)
        except Exception as e:
            log.warning("投递到 AstrBot 失败: %s", e)
            return False

        # 标记已读，避免 B 站端一直红点
        seqno = int(item.get("seqno") or 0)
        if seqno:
            asyncio.create_task(self.bili.update_ack(talker, seqno))
        return True

    # ---------------- AstrBot -> B 站 ----------------
    async def _handle_action(self, action: str, params: dict) -> Any:
        if action in ("send_private_msg", "send_msg"):
            return await self._action_send(params)
        if action in (
            "send_private_forward_msg",
            "send_group_forward_msg",
            "send_forward_msg",
        ):
            # AstrBot 遇到 Node / Nodes 会走合并转发。B 站没有这个概念，
            # 只能摊平后逐条发；不实现这个 action 的话整条回复会发送失败，
            # 而且失败发生在 AstrBot 侧，桥这边看不到任何记录。
            return await self._action_forward(params)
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
        if action == "can_send_forward":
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

    def _flatten_nodes(self, messages: Any) -> list[dict]:
        """把合并转发的 node 数组摊平成普通消息段。

        B 站私信没有「合并转发」，只能铺开成一条条消息。node 的
        `data.content` 是一段消息段数组，按顺序拼接即可。

        node 自带的发送者名字（name/nickname/uin）要插成一行 —— 合并转发
        本来就是为了区分「谁说了什么」，摊平后不标名字，这些信息就丢了。
        但所有 node 都来自同一个人时只标一次，否则同一份转发里会反复出现
        同一个名字，而且第二处会挂在上一段话的末尾，看起来像新的一条。
        """
        out: list[dict] = []
        if isinstance(messages, dict):
            messages = [messages]
        if not isinstance(messages, list):
            return out
        items = [m for m in messages if isinstance(m, dict)]
        if not items:
            return out

        def label_of(node: dict) -> str:
            d = node.get("data") or {}
            name = str(d.get("name") or d.get("nickname") or "").strip()
            uin = str(d.get("uin") or d.get("user_id") or "").strip()
            return f"{name}({uin})" if name and uin else (name or uin)

        labels = [
            label_of(n) if n.get("type") in (None, "node") else "" for n in items
        ]
        same_sender = len({x for x in labels if x}) <= 1
        marked = False

        for idx, node in enumerate(items):
            if node.get("type") not in (None, "node"):
                # 已经是普通段，直接放行
                out.append(node)
                continue
            data = node.get("data") or {}
            who = labels[idx]
            if who and (not same_sender or not marked):
                out.append({"type": "text", "data": {"text": f"【{who}】\n"}})
                marked = True
            content = data.get("content")
            if isinstance(content, str):
                out.append({"type": "text", "data": {"text": content}})
            elif isinstance(content, list):
                for seg in content:
                    if isinstance(seg, dict):
                        out.append(seg)
            out.append({"type": "text", "data": {"text": "\n"}})
        return out

    async def _action_forward(self, params: dict) -> dict:
        """send_private_forward_msg：摊平后按普通私信逐条发出。"""
        user_id = int(params.get("user_id") or params.get("group_id") or 0)
        if not user_id:
            raise RuntimeError("缺少 user_id")
        talker = self._down.get(user_id, user_id)
        if self.cfg.bridge.allow_mids and talker not in self.cfg.bridge.allow_mids:
            raise RuntimeError(f"B 站 mid {talker} 不在允许列表中")

        raw = params.get("messages") or params.get("message")
        segments = self._flatten_nodes(raw)
        if not segments:
            raise RuntimeError("空的合并转发")
        nodes = len(raw) if isinstance(raw, list) else 1
        log.info("合并转发 %s 个 node -> 摊平成 %s 个段", nodes, len(segments))
        return await self._do_send(talker, user_id, segments)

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
        return await self._do_send(talker, user_id, segments)

    async def _do_send(
        self, talker: int, user_id: int, segments: list[dict]
    ) -> dict:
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
                try:
                    keys = await self.bili.send_text(
                        talker, text, chunk_bytes=self.cfg.bili.text_chunk_bytes
                    )
                except PartialSendError as e:
                    # 前几片已经在对方手机上了。登记它们，并让上层知道
                    # 这次是"半条"，不是"没发"——两种状态的处置完全不同。
                    self._note_sent(talker, e.sent_keys)
                    sent_text = sent_text or e.sent_parts > 0
                    log.error(
                        "文本只发出去 %s/%s 片（%s 字节），后续片段已放弃：%s",
                        e.sent_parts,
                        e.total_parts,
                        len(text.encode("utf-8")),
                        e,
                    )
                    raise
                self._note_sent(talker, keys)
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
                key = await self.bili.send_image(talker, raw)
                self._note_sent(talker, [key])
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
        limit = self.cfg.bili.max_image_bytes
        if limit <= 0:
            return None
        if raw.startswith("base64://") or (raw.startswith("data:") and "," in raw):
            encoded = raw[9:] if raw.startswith("base64://") else raw.split(",", 1)[1]
            # 保留带换行的 base64 输入，并在解码前限制实际分配。
            encoded = "".join(encoded.split())
            if len(encoded) > ((limit + 2) // 3) * 4:
                return None
            try:
                image = base64.b64decode(encoded, validate=True)
            except (ValueError, TypeError):
                return None
            return image if len(image) <= limit else None
        if raw.startswith(("http://", "https://")):
            return await self._fetch_remote(raw)
        if not self.cfg.bili.local_image_root:
            return None
        base = self.cfg.path.parent if self.cfg.path else Path.cwd()
        root = base / self.cfg.bili.local_image_root
        path = Path(raw[7:] if raw.startswith("file://") else raw)
        try:
            return await asyncio.to_thread(_read_local_image, root, path, limit)
        except (OSError, RuntimeError, ValueError) as e:
            log.warning("读取本地图片失败: %s", type(e).__name__)
            return None

    async def _fetch_remote(self, url: str) -> bytes | None:
        try:
            if self._image_session is None or self._image_session.closed:
                self._image_session = aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar())
            async with self._image_session.get(
                url,
                timeout=aiohttp.ClientTimeout(total=self.cfg.bili.timeout)
            ) as r:
                if r.status != 200:
                    log.warning("下载图片 HTTP %s", r.status)
                    return None
                return await read_limited_image(r, self.cfg.bili.max_image_bytes)
        except Exception as e:
            log.warning("下载图片异常: %s", type(e).__name__)
            return None


def _read_local_image(root: Path, path: Path, limit: int) -> bytes | None:
    root = root.resolve(strict=True)
    path = (root / path).resolve(strict=True)
    if not path.is_relative_to(root) or not path.is_file():
        return None
    with path.open("rb") as stream:
        image = stream.read(limit + 1)
    return image if len(image) <= limit else None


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
