"""B 站私信客户端：轮询收信 + Wbi 签名发信 + 图片上传/下载。

接口来源：pskdje/bilibili-API-collect docs/message/private_msg.md
关键约束（踩过的坑，不要改）：
- 发消息端点在 api.vc.bilibili.com/web_im/v1/web_im/send_msg，
  form 的 key 里带 []，urlencode 时不能转义 []，否则服务端解析不到
- Referer/Origin 必须是 https://message.bilibili.com/，否则 412
- 缺 buvid3/buvid4 指纹 Cookie 极易 412，启动时必须先 x/frontend/finger/spi
- 私信 CDN 图片必须带 Cookie + Referer 下载，匿名请求返回 412
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
import urllib.parse
import uuid
from typing import Any

import aiohttp

API_BASE = "https://api.bilibili.com"
VC_BASE = "https://api.vc.bilibili.com"
MSG_REFERER = "https://message.bilibili.com/"
NAV_URL = f"{API_BASE}/x/web-interface/nav"
FINGER_URL = f"{API_BASE}/x/frontend/finger/spi"
NEW_SESSIONS_URL = f"{VC_BASE}/session_svr/v1/session_svr/new_sessions"
FETCH_MSGS_URL = f"{VC_BASE}/svr_sync/v1/svr_sync/fetch_session_msgs"
SEND_MSG_URL = f"{VC_BASE}/web_im/v1/web_im/send_msg"
UPLOAD_URL = f"{API_BASE}/x/dynamic/feed/draw/upload_bfs"
UPDATE_ACK_URL = f"{VC_BASE}/session_svr/v1/session_svr/update_ack"

# Wbi 混淆表
_MIXIN_TAB = [
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35,
    27, 43, 5, 49, 33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13,
    37, 48, 7, 16, 24, 55, 40, 61, 26, 17, 0, 1, 60, 51, 30, 4,
    22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36, 20, 34, 44, 52,
]

# 官方推送 / 系统通知类 sender，默认忽略
SYSTEM_SENDERS = {844424930131964, 844424930131965, 844424930131966}

SEND_MSG_ERR = {
    21007: "消息过长（上限 2000 字节）",
    21015: "账号未绑定手机号，B 站禁止发私信",
    21020: "发送频率过快",
    21026: "不能给自己发消息",
    21037: "图片格式不合法",
    21046: "频率过高，需等 24 小时",
    21047: "对方未回复/未关注，最多只能发 1 条",
    25003: "对方隐私设置，禁止私信",
    25005: "你已拉黑对方",
}

log = logging.getLogger("bili-bridge")

_BILI_IMAGE_HOST_SUFFIXES = (".hdslb.com", ".biliimg.com")


class BiliError(RuntimeError):
    def __init__(self, msg: str, code: int | None = None) -> None:
        super().__init__(msg)
        self.code = code


class PartialSendError(BiliError):
    """文本分片发到一半失败。

    已经发出去的那几片不会回滚 —— 对方手机上已经看见了。所以这个异常
    必须带进度：调用方看到的（整条失败）和对方看到的（半条）不是同一件
    事，不把中间状态带出来，就只能像以前那样"失败伪装成成功"的反面，
    「部分成功伪装成完全失败」，一样难查。
    """

    def __init__(
        self,
        msg: str,
        code: int | None = None,
        sent_keys: list[int] | None = None,
        sent_parts: int = 0,
        total_parts: int = 0,
    ) -> None:
        super().__init__(msg, code)
        self.sent_keys = sent_keys or []
        self.sent_parts = sent_parts
        self.total_parts = total_parts


def _mixin_key(orig: str) -> str:
    return "".join(orig[i] for i in _MIXIN_TAB if i < len(orig))[:32]


def _strip_special(s: str) -> str:
    return re.sub(r"[!'()*]", "", s)


class BiliClient:
    """B 站私信收发客户端。"""

    def __init__(
        self,
        sessdata: str,
        bili_jct: str,
        user_agent: str,
        timeout: float = 20.0,
        buvid3: str = "",
        buvid4: str = "",
        max_image_bytes: int = 20 * 1024 * 1024,
    ) -> None:
        if not sessdata:
            raise ValueError("缺少 SESSDATA，无法登录 B 站")
        self._sessdata = sessdata.strip()
        self._bili_jct = (bili_jct or "").strip()
        self._ua = user_agent
        self._timeout = timeout
        self._manual_buvid = {"buvid3": buvid3, "buvid4": buvid4}
        self._manual_buvid = {k: v for k, v in self._manual_buvid.items() if v}
        self._max_image = max_image_bytes

        self.self_uid: int = 0
        self.nickname: str = ""
        self._dev_id = str(uuid.uuid4()).upper()
        self._session: aiohttp.ClientSession | None = None
        self._img_key = ""
        self._sub_key = ""
        self._wbi_at = 0.0
        self._wbi_ttl = 6 * 3600
        self._buvid_ready = False
        self._send_lock = asyncio.Lock()
        self._last_send = 0.0
        self.send_min_gap = 1.5

    # ---------------- 生命周期 ----------------
    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            cookies = {"SESSDATA": self._sessdata}
            if self._bili_jct:
                cookies["bili_jct"] = self._bili_jct
            cookies.update(self._manual_buvid)
            self._session = aiohttp.ClientSession(
                headers={
                    "User-Agent": self._ua,
                    "Referer": MSG_REFERER,
                    "Origin": MSG_REFERER.rstrip("/"),
                },
                cookies=cookies,
                timeout=aiohttp.ClientTimeout(total=self._timeout),
                connector=aiohttp.TCPConnector(limit=20, ttl_dns_cache=300),
            )
        return self._session

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()

    async def __aenter__(self) -> "BiliClient":
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.close()

    # ---------------- 初始化 ----------------
    async def _ensure_buvid(self) -> None:
        if self._buvid_ready:
            return
        s = await self._get_session()
        if self._manual_buvid:
            s.cookie_jar.update_cookies(self._manual_buvid)
            self._buvid_ready = True
            return
        try:
            async with s.get(FINGER_URL) as r:
                d = await r.json(content_type=None)
            data = (d or {}).get("data") or {}
            cookies = {}
            if data.get("b_3"):
                cookies["buvid3"] = data["b_3"]
            if data.get("b_4"):
                cookies["buvid4"] = data["b_4"]
            if cookies:
                s.cookie_jar.update_cookies(cookies)
            self._buvid_ready = True
        except Exception:
            self._buvid_ready = True  # 失败也放行，后续 412 会暴露

    async def _ensure_wbi(self, force: bool = False) -> None:
        if not force and self._img_key and (time.time() - self._wbi_at) < self._wbi_ttl:
            return
        s = await self._get_session()
        async with s.get(NAV_URL) as r:
            d = await r.json(content_type=None)
        wbi = ((d or {}).get("data") or {}).get("wbi_img") or {}
        img_url = wbi.get("img_url") or ""
        sub_url = wbi.get("sub_url") or ""
        if not img_url or not sub_url:
            raise BiliError("获取 Wbi 密钥失败（nav 未返回 wbi_img）")
        self._img_key = img_url.rsplit("/", 1)[-1].split(".")[0]
        self._sub_key = sub_url.rsplit("/", 1)[-1].split(".")[0]
        self._wbi_at = time.time()

    async def login(self) -> dict[str, Any]:
        """校验登录态并缓存 self_uid。"""
        await self._ensure_buvid()
        await self._ensure_wbi()
        s = await self._get_session()
        async with s.get(NAV_URL) as r:
            d = await r.json(content_type=None)
        data = (d or {}).get("data") or {}
        if not data.get("isLogin"):
            raise BiliError("SESSDATA 无效或已过期（nav 返回未登录）", -101)
        self.self_uid = int(data.get("mid") or 0)
        self.nickname = data.get("uname") or ""
        return {"mid": self.self_uid, "uname": self.nickname}

    # ---------------- 签名 ----------------
    async def _signed_params(self, form: dict[str, Any]) -> dict[str, str]:
        await self._ensure_wbi()
        p = {k: str(v) for k, v in form.items()}
        p["wts"] = str(int(time.time()))
        clean = {k: _strip_special(v) for k, v in p.items()}
        query = urllib.parse.urlencode(sorted(clean.items()))
        p["w_rid"] = hashlib.md5((query + _mixin_key(self._img_key + self._sub_key)).encode()).hexdigest()
        return p

    # ---------------- 收信 ----------------
    async def new_sessions(self, size: int = 20, session_type: int = 1) -> list[dict]:
        s = await self._get_session()
        params = {
            "session_type": session_type,
            "group_fold": 0,
            "unfollow_fold": 0,
            "sort_rule": 2,
            "size": max(1, min(size, 100)),
            "build": 0,
            "mobi_app": "web",
        }
        async with s.get(NEW_SESSIONS_URL, params=params) as r:
            d = await r.json(content_type=None)
        if int((d or {}).get("code") or 0) != 0:
            raise BiliError((d or {}).get("message") or "new_sessions 失败", (d or {}).get("code"))
        data = (d.get("data") or {})
        out = list(data.get("session_list") or [])
        # 部分版本把新会话塞在 recent_session 里
        for key in ("recent_session", "session_list"):
            pass
        return out

    async def fetch_messages(
        self, talker_id: int, size: int = 20, session_type: int = 1
    ) -> list[dict]:
        """拉某个会话的最近消息（返回原始 dict 列表）。"""
        s = await self._get_session()
        params = {
            "talker_id": int(talker_id),
            "session_type": session_type,
            "size": max(1, min(size, 50)),
            "sender_device_id": 1,
            "build": 0,
            "mobi_app": "web",
        }
        async with s.get(FETCH_MSGS_URL, params=params) as r:
            d = await r.json(content_type=None)
        if int((d or {}).get("code") or 0) != 0:
            raise BiliError((d or {}).get("message") or "fetch_session_msgs 失败", (d or {}).get("code"))
        return list(((d.get("data") or {}).get("messages") or []))

    async def update_ack(self, talker_id: int, ack_seqno: int, session_type: int = 1) -> None:
        """把会话已读游标推上去，避免 B 站端一直显示未读。"""
        s = await self._get_session()
        form = {
            "talker_id": int(talker_id),
            "session_type": session_type,
            "ack_seqno": int(ack_seqno),
            "csrf": self._bili_jct,
            "csrf_token": self._bili_jct,
            "build": 0,
            "mobi_app": "web",
        }
        try:
            await self._signed_post(UPDATE_ACK_URL, form)
        except Exception:
            pass  # 已读游标失败不影响主流程

    # ---------------- 发信 ----------------
    async def _signed_post(self, url: str, form: dict[str, Any]) -> dict:
        """Wbi 签名后 POST；只有签名参数进 query，业务字段进 body。"""
        s = await self._get_session()
        params = await self._signed_params(form)
        body = urllib.parse.urlencode(
            {k: str(v) for k, v in form.items()}, quote_via=urllib.parse.quote, safe="[]"
        )
        async with s.post(
            url,
            params=params,
            data=body,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        ) as r:
            if r.status != 200:
                text = ""
                try:
                    text = (await r.text())[:200]
                except Exception:
                    pass
                raise BiliError(f"HTTP {r.status} -> {url} {text}")
            return await r.json(content_type=None)

    async def _throttle(self) -> None:
        async with self._send_lock:
            gap = self.send_min_gap - (time.time() - self._last_send)
            if gap > 0:
                await asyncio.sleep(gap)
            self._last_send = time.time()

    def _payload(self, receiver_id: int, msg_type: int, content: str) -> dict[str, Any]:
        return {
            "msg[sender_uid]": self.self_uid,
            "msg[receiver_id]": int(receiver_id),
            "msg[receiver_type]": 1,
            "msg[msg_type]": msg_type,
            "msg[msg_status]": 0,
            "msg[dev_id]": self._dev_id,
            "msg[timestamp]": int(time.time()),
            "msg[new_face_version]": 1,
            "msg[content]": content,
            "csrf": self._bili_jct,
            "csrf_token": self._bili_jct,
            "build": 0,
            "mobi_app": "web",
        }

    async def _send_once(self, receiver_id: int, msg_type: int, content: str) -> dict:
        form = self._payload(receiver_id, msg_type, content)
        for attempt in range(2):
            try:
                d = await self._signed_post(SEND_MSG_URL, form)
            except BiliError as e:
                if attempt == 0 and "412" in str(e):
                    await self._ensure_wbi(force=True)
                    await self._ensure_buvid()
                    continue
                raise
            code = int((d or {}).get("code") or 0)
            if code == 0:
                return (d.get("data") or {})
            if attempt == 0 and code in (-509, 412):
                await asyncio.sleep(1.0)
                continue
            raise BiliError(SEND_MSG_ERR.get(code) or (d or {}).get("message") or f"code={code}", code)
        raise BiliError("发送失败（重试后仍失败）")

    async def send_text(self, receiver_id: int, text: str, chunk_bytes: int = 1800) -> list[int]:
        """发文本私信，超长自动切片。返回每片的 msg_key 列表。

        msg_key 是判断"这条是我自己发的"的唯一可靠依据 —— 上下文里靠它
        把桥自己发的话和别的客户端发的区分开。
        """
        text = (text or "").strip()
        if not text:
            return []
        parts = _split_bytes(text, chunk_bytes)
        if len(parts) > 1:
            # 切点落在哪是能被对方直接验收的指标，不打日志就只能靠对方复述
            log.info(
                "文本 %s 字节超过 %s，切成 %s 片: %s",
                len(text.encode("utf-8")),
                chunk_bytes,
                len(parts),
                " | ".join(
                    f"{p[:10]}…{p[-10:]}({len(p.encode('utf-8'))}B)" for p in parts
                ),
            )
        keys: list[int] = []
        for i, part in enumerate(parts, 1):
            await self._throttle()
            try:
                data = await self._send_once(
                    receiver_id, 1, json.dumps({"content": part}, ensure_ascii=False)
                )
            except BiliError as e:
                if not keys:
                    raise
                # 已经发出去的片收不回来，必须把进度和 msg_key 交出去：
                # 调用方要据此登记"这几句话确实是我说的"，否则上下文里
                # 它们会变成"别的终端发的"，模型会以为自己没说过。
                raise PartialSendError(
                    f"第 {i}/{len(parts)} 片发送失败（前 {len(keys)} 片已送达）：{e}",
                    e.code,
                    sent_keys=keys,
                    sent_parts=len(keys),
                    total_parts=len(parts),
                ) from e
            key = int((data or {}).get("msg_key") or 0)
            if key:
                keys.append(key)
        return keys

    async def upload_image(self, image: bytes, filename: str = "image.png") -> dict:
        """上传图片到 B 站，返回 {url,width,height}。"""
        s = await self._get_session()
        ext, ctype = _guess_image(image, filename)
        form = aiohttp.FormData()
        form.add_field("file_up", image, filename=filename or f"image.{ext}", content_type=ctype)
        form.add_field("category", "daily")
        form.add_field("csrf", self._bili_jct)
        async with s.post(UPLOAD_URL, data=form) as r:
            d = await r.json(content_type=None)
        if int((d or {}).get("code") or 0) != 0:
            raise BiliError((d or {}).get("message") or "图片上传失败", (d or {}).get("code"))
        data = d.get("data") or {}
        if not data.get("image_url"):
            raise BiliError("图片上传返回缺少 image_url")
        # B 站回包常给 http://，客户端渲染统一走 https 更稳
        data["image_url"] = data["image_url"].replace("http://", "https://", 1)
        return data

    async def send_image(self, receiver_id: int, image: bytes) -> int:
        """发图片私信，返回 msg_key（拿不到则为 0）。"""
        info = await self.upload_image(image)
        content = json.dumps(
            {
                "url": info["image_url"],
                "height": info.get("image_height"),
                "width": info.get("image_width"),
                "imageType": _guess_image(image)[0],
                "original": 1,
                "size": round(len(image) / 1024, 2),
            },
            ensure_ascii=False,
        )
        await self._throttle()
        data = await self._send_once(receiver_id, 2, content)
        return int((data or {}).get("msg_key") or 0)

    async def download_image(self, url: str) -> bytes | None:
        """带认证头下载私信图片（不这么干 CDN 会 412）。"""
        if not _is_trusted_image(url):
            return None
        s = await self._get_session()
        for attempt in range(2):
            async with s.get(url, allow_redirects=False) as r:
                if r.status == 200:
                    return await read_limited_image(r, self._max_image)
                if r.status == 412 and attempt == 0:
                    self._buvid_ready = False
                    await self._ensure_buvid()
                    continue
                return None
        return None


# ---------------- 工具函数 ----------------
async def read_limited_image(response: aiohttp.ClientResponse, limit: int) -> bytes | None:
    """限制实际读取的图片字节数，包括 HTTP 解压后的内容。"""
    data = bytearray()
    async for chunk in response.content.iter_chunked(64 * 1024):
        if len(data) + len(chunk) > limit:
            return None
        data.extend(chunk)
    return bytes(data)


# 切分优先级的层次，越靠前越像"话说完了"。同一层里取窗口内最靠后的位置。
_BREAK_TIERS: tuple[tuple[str, ...], ...] = (
    ("\n\n",),                                   # 段落
    ("\n",),                                     # 换行
    ("。", "！", "？", "!", "?", "；", ";", "…"),  # 句末
    ("，", ",", "、", "：", ":"),                   # 句中停顿
    (" ", "\u3000"),                              # 词间空格
)


def _window_end(text: str, limit: int) -> int:
    """返回不超过 limit 字节的最长前缀的字符下标。"""
    size = 0
    end = 0
    for i, ch in enumerate(text):
        size += len(ch.encode("utf-8"))
        if size > limit:
            return i
        end = i + 1
    return end


def _find_cut(text: str, limit: int) -> int:
    """在 limit 字节内找最靠后的自然断点，返回切分下标（断点在返回下标之前）。"""
    end = _window_end(text, limit)
    if end <= 0:
        return 0
    head = text[:end]
    # 一段话切得太碎会让对方收到一串碎片，宁可退回更靠后的硬切点。
    # 阈值取窗口的 40%：1900 字节的窗口至少装 760 字节才算一片。
    floor = int(end * 0.4)
    for tier in _BREAK_TIERS:
        best = -1
        for sep in tier:
            idx = head.rfind(sep)
            if idx >= 0:
                pos = idx + len(sep)
                if pos > best:
                    best = pos
        if best > 0 and best >= floor:
            return best
    return end


def _split_bytes(text: str, limit: int) -> list[str]:
    """按 UTF-8 字节数切片，优先在段落/句子边界断开。

    B 站单条私信上限 2000 字节（超了报 21007），所以必须切。但切点位置
    直接决定对方读到的是「话说完了」还是「话说一半被吞了」：

        段落 > 换行 > 句末标点 > 逗号顿号 > 空格 > 硬切

    同一层里取窗口内最靠后的位置，让每片尽量装得满；窗口里连一个边界
    都没有（比如一长串 URL）才退化成按字节累加硬切。

    这个函数原先号称"尽量在换行/句末断开"，实现却是纯字节硬切，切点
    落在「…的包，」和「和 QQ 从…」之间那种句子正中。文档和实现不符
    比不写文档更糟——它让人以为不用再查。
    """
    if limit <= 0 or len(text.encode("utf-8")) <= limit:
        return [text]
    parts: list[str] = []
    rest = text
    while rest:
        if len(rest.encode("utf-8")) <= limit:
            parts.append(rest)
            break
        cut = _find_cut(rest, limit)
        if cut <= 0:
            cut = 1
        parts.append(rest[:cut])
        rest = rest[cut:]
    return parts


def _guess_image(image: bytes, filename: str = "") -> tuple[str, str]:
    if image[:3] == b"\xff\xd8\xff":
        return "jpg", "image/jpeg"
    if image[:8] == b"\x89PNG\r\n\x1a\n":
        return "png", "image/png"
    if image[:6] in (b"GIF87a", b"GIF89a"):
        return "gif", "image/gif"
    if image[:4] == b"RIFF" and image[8:12] == b"WEBP":
        return "webp", "image/webp"
    if filename.lower().endswith((".jpg", ".jpeg")):
        return "jpg", "image/jpeg"
    if filename.lower().endswith(".png"):
        return "png", "image/png"
    return "png", "image/png"


def _is_trusted_image(url: str) -> bool:
    try:
        u = urllib.parse.urlsplit(url)
        host = (u.hostname or "").lower()
        return u.scheme == "https" and any(host.endswith(s) for s in _BILI_IMAGE_HOST_SUFFIXES)
    except Exception:
        return False


# B 站私信分享卡片（msg_type=7）的 source 枚举，见 bilibili-API-collect
# docs/message/private_msg_content.md。
_SHARE_SOURCE_LABELS = {
    1: "小视频",
    2: "相簿",
    3: "文字",
    4: "直播",
    5: "视频",
    6: "专栏",
    7: "番剧",
    8: "音乐",
    9: "动画",
    10: "图片",
    11: "动态",
    16: "番剧",
    17: "番剧",
}
# 没有 url 字段时按 source + id 拼出的兜底链接（5 有 bvid 时优先 bvid）
_SHARE_SOURCE_URLS = {
    2: "https://h.bilibili.com/{id}",
    4: "https://live.bilibili.com/{id}",
    5: "https://www.bilibili.com/video/av{id}",
    6: "https://www.bilibili.com/read/cv{id}",
    7: "https://www.bilibili.com/bangumi/play/ss{id}",
    8: "https://www.bilibili.com/audio/au{id}",
    9: "https://www.bilibili.com/video/av{id}",
    11: "https://t.bilibili.com/{id}",
    16: "https://www.bilibili.com/bangumi/play/ep{id}",
    17: "https://www.bilibili.com/bangumi/play/ep{id}",
}


def _clean_text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _share_card_text(body: dict, msg_type: int) -> str:
    """把分享卡片（msg_type=7 分享 / 14 分享其他内容）转成带链接的文本。

    msg_type=7 的 content 形如
      {"author": "UP主", "id": 123, "source": 5, "bvid": "BV...", "title": "...", ...}
    msg_type=14 的 content 形如
      {"author": "...", "source": "直播", "title": "...", "url": "..."}
    """
    title = _clean_text(body.get("title")) or _clean_text(body.get("headline"))
    author = _clean_text(body.get("author"))
    desc = _clean_text(body.get("desc"))
    url = _clean_text(body.get("url")) or _clean_text(body.get("jump_url"))
    if url.startswith("//"):
        url = "https:" + url

    if msg_type == 7:
        try:
            source = int(body.get("source") or 0)
        except (TypeError, ValueError):
            source = 0
        label = _SHARE_SOURCE_LABELS.get(source, "分享")
        if source == 16:
            label = _clean_text(body.get("source_desc")) or label
        if not url and source == 5:
            bvid = _clean_text(body.get("bvid"))
            if bvid:
                url = f"https://www.bilibili.com/video/{bvid}"
        if not url and source in _SHARE_SOURCE_URLS:
            raw_id = body.get("id")
            sid = str(raw_id).strip() if isinstance(raw_id, (int, str)) else ""
            if sid:
                url = _SHARE_SOURCE_URLS[source].format(id=sid)
    else:
        label = _clean_text(body.get("source")) or "分享"

    if not (title or author or desc or url):
        return ""
    head = f"[B站{label}]"
    if title and author:
        head += f" {title} — {author}"
    elif title:
        head += f" {title}"
    elif author:
        head += f" {author}"
    lines = [head]
    if desc and desc != title:
        lines.append(desc)
    if url:
        lines.append(url)
    return "\n".join(lines)


def parse_incoming(raw: dict) -> dict | None:
    """把 B 站原始消息归一化成 {type, text|url, sender, ts, seqno}。"""
    if not isinstance(raw, dict):
        return None
    try:
        body = json.loads(raw.get("content") or "{}")
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}
    mt = int(raw.get("msg_type") or 0)
    ts = int(raw.get("timestamp") or 0)
    sender = int(raw.get("sender_uid") or 0)
    seqno = int(raw.get("msg_seqno") or 0)
    msg_key = int(raw.get("msg_key") or 0)
    base = {"msg_type": mt, "sender": sender, "ts": ts, "seqno": seqno, "msg_key": msg_key}
    if mt == 1:
        text = body.get("content") or ""
        if not isinstance(text, str):
            text = str(text)
        return {**base, "kind": "text", "text": text}
    if mt == 2:
        url = body.get("url") or ""
        return {**base, "kind": "image", "url": url if isinstance(url, str) else ""}
    if mt in (7, 14):
        # 分享卡片：主动转发视频/专栏/直播等，content 是结构化卡片而非文本
        text = _share_card_text(body, mt)
        if text:
            return {**base, "kind": "text", "text": text}
    return {**base, "kind": "other", "text": str(body.get("content") or body.get("title") or "")}
