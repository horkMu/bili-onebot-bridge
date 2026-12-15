"""内置配置页 + 日志页。

只用 aiohttp（已经是依赖），不引入前端构建链。页面是单个 HTML，
所有请求都带 token 校验 —— 桥通常跑在公网 VPS 上，配置页等于半个
shell，默认只监听 127.0.0.1，需要外网访问请自己套反向代理 + HTTPS。
"""

from __future__ import annotations

import asyncio
import hmac
import ipaddress
import json
import logging
import subprocess
from copy import deepcopy
from pathlib import Path
from typing import Any, Callable, Awaitable
from urllib.parse import urlsplit

from aiohttp import web

from .config import Config, mask_secret, save_config

log = logging.getLogger("bili-bridge.webui")

SYSTEMD_UNIT = "bili-onebot-bridge"

PAGE = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>B站私信桥 · 控制台</title>
<style>
:root{--bg:#0f1115;--card:#171a21;--line:#2a2f3a;--fg:#e6e8ee;--dim:#8b93a7;--acc:#4c8dff;--ok:#3ecf8e;--warn:#f5a623;--err:#ff6b6b}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.6 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif}
header{padding:16px 20px;border-bottom:1px solid var(--line);display:flex;align-items:center;gap:12px;flex-wrap:wrap}
h1{font-size:16px;margin:0;font-weight:600}
.badge{font-size:12px;padding:2px 8px;border-radius:99px;background:#222833;color:var(--dim)}
.badge.on{background:rgba(62,207,142,.15);color:var(--ok)}
.badge.off{background:rgba(255,107,107,.15);color:var(--err)}
main{max-width:1080px;margin:0 auto;padding:20px;display:grid;gap:16px}
section{background:var(--card);border:1px solid var(--line);border-radius:10px;overflow:hidden}
section>h2{margin:0;padding:12px 16px;font-size:13px;font-weight:600;color:var(--dim);border-bottom:1px solid var(--line);letter-spacing:.04em}
.body{padding:16px;display:grid;gap:12px}
label{display:grid;gap:4px;font-size:13px}
label>span{color:var(--dim);font-size:12px}
input,textarea,select{width:100%;padding:8px 10px;background:#0d1015;border:1px solid var(--line);border-radius:6px;color:var(--fg);font:inherit}
input:focus,textarea:focus{outline:none;border-color:var(--acc)}
textarea{min-height:64px;resize:vertical;font-family:ui-monospace,Consolas,monospace;font-size:12px}
.grid2{display:grid;grid-template-columns:1fr 1fr;gap:12px}
@media(max-width:720px){.grid2{grid-template-columns:1fr}}
.row{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
button{padding:8px 16px;border-radius:6px;border:1px solid var(--line);background:#1e232d;color:var(--fg);cursor:pointer;font:inherit}
button:hover{border-color:var(--acc)}
button.primary{background:var(--acc);border-color:var(--acc);color:#fff;font-weight:600}
button:disabled{opacity:.5;cursor:default}
pre#logs{margin:0;padding:12px;max-height:420px;overflow:auto;background:#0a0c10;font:12px/1.5 ui-monospace,Consolas,monospace;white-space:pre-wrap;word-break:break-all}
#msg{font-size:13px;min-height:20px}
.ok{color:var(--ok)}.err{color:var(--err)}.warn{color:var(--warn)}
.switch{display:flex;align-items:center;gap:8px}
.switch input{width:auto}
</style>
</head>
<body>
<header>
  <h1>B站私信 ↔ AstrBot 桥</h1>
  <span id="st-conn" class="badge">连接状态</span>
  <span id="st-bili" class="badge">B站</span>
  <span id="st-ver" class="badge"></span>
  <span style="flex:1"></span>
  <button id="btn-reload-logs">刷新日志</button>
</header>
<main>
  <section>
    <h2>运行状态</h2>
    <div class="body row" id="status-body"><span class="badge">加载中…</span></div>
  </section>

  <section>
    <h2>配置</h2>
    <div class="body">
      <div class="grid2">
        <label><span>OneBot 地址</span><input id="onebot.url" placeholder="ws://127.0.0.1:6199/ws"></label>
        <label><span>OneBot Token</span><input id="onebot.token" placeholder="留空表示不校验"></label>
      </div>
      <div class="grid2">
        <label><span>B站 SESSDATA</span><input id="bili.sessdata" placeholder="SESSDATA"></label>
        <label><span>B站 bili_jct</span><input id="bili.bili_jct" placeholder="csrf"></label>
      </div>
      <div class="grid2">
        <label><span>轮询间隔（秒）</span><input id="bili.poll_interval" type="number" step="0.5"></label>
        <label><span>发送最小间隔（秒）</span><input id="bili.send_min_gap" type="number" step="0.1"></label>
      </div>
      <div class="grid2">
        <label><span>上下文条数（0 = 关闭）</span><input id="bridge.context_size" type="number" step="1"></label>
        <label><span>只看最近 N 分钟（0 = 不限）</span><input id="bridge.context_window_minutes" type="number" step="5"></label>
      </div>
      <div class="grid2">
        <label><span>我自己的话最多几条（-1 = 不限）</span><input id="bridge.context_self_size" type="number" step="1"></label>
        <label><span>上下文最大字符数</span><input id="bridge.context_max_chars" type="number" step="100"></label>
      </div>
      <label><span>允许的 B站 UID（逗号分隔，留空 = 不限制）</span><input id="bridge.allow_mids" placeholder="435216816"></label>
      <label><span>UID 映射（每行 B站mid:QQ号）</span><textarea id="bridge.mapping" placeholder="435216816:3668220272"></textarea></label>
      <div class="grid2">
        <label><span>忽略的消息类型（逗号分隔）</span><input id="bridge.ignore_msg_types"></label>
        <label><span>日志级别</span><select id="bridge.log_level"><option>INFO</option><option>DEBUG</option><option>WARNING</option><option>ERROR</option></select></label>
      </div>
      <div class="grid2">
        <label><span>配置页端口</span><input id="webui.port" type="number"></label>
        <label><span>配置页 Token</span><input id="webui.token" placeholder="留空则不校验"></label>
      </div>
      <div class="row">
        <button class="primary" id="btn-save">保存并应用</button>
        <button id="btn-reload">从磁盘重新加载</button>
        <span id="msg"></span>
      </div>
    </div>
  </section>

  <section>
    <h2>日志</h2>
    <div class="body" style="padding:0">
      <pre id="logs">加载中…</pre>
    </div>
  </section>
</main>
<script>
const SECTIONS = ["onebot","bili","bridge","webui"];
let token = localStorage.getItem("biliBridgeToken") || "";
if (!token) {
  const u = new URL(location.href);
  if (u.searchParams.get("token")) { token = u.searchParams.get("token"); localStorage.setItem("biliBridgeToken", token); }
}
async function api(path, opts={}) {
  opts.headers = Object.assign({"X-Token": token}, opts.headers||{});
  const r = await fetch(path, opts);
  const ct = r.headers.get("content-type")||"";
  const data = ct.includes("json") ? await r.json() : await r.text();
  if (!r.ok) throw new Error((data && data.error) || r.status + " " + r.statusText);
  return data;
}
function set(id, v){ const el=document.getElementById(id); if(el) el.value = v ?? ""; }
function get(id){ const el=document.getElementById(id); return el ? el.value : ""; }
function msg(text, cls){ const m=document.getElementById("msg"); m.textContent=text; m.className=cls||""; }

async function loadConfig(){
  const c = await api("/api/config");
  for (const s of SECTIONS) {
    for (const [k,v] of Object.entries(c[s]||{})) {
      if (k === "mapping") {
        set("bridge.mapping", Object.entries(v).map(([a,b])=>`${a}:${b}`).join("\\n"));
      } else if (Array.isArray(v)) {
        set(`${s}.${k}`, v.join(","));
      } else {
        set(`${s}.${k}`, v);
      }
    }
  }
}
async function loadStatus(){
  try {
    const s = await api("/api/status");
    const cb = document.getElementById("st-conn");
    cb.textContent = s.onebot_connected ? "OneBot 已连接" : "OneBot 未连接";
    cb.className = "badge " + (s.onebot_connected ? "on" : "off");
    const bb = document.getElementById("st-bili");
    bb.textContent = s.bili_user ? ("B站 " + s.bili_user) : "B站 未登录";
    bb.className = "badge " + (s.bili_user ? "on" : "off");
    document.getElementById("st-ver").textContent = "v" + s.version;
    const parts = [];
    parts.push(["映射", s.mapping]);
    parts.push(["白名单", s.allow_mids]);
    parts.push(["上下文", s.context_size + " 条"]);
    parts.push(["uptime", s.uptime]);
    document.getElementById("status-body").innerHTML = parts
      .map(([k,v])=>`<span class="badge">${k}: ${v}</span>`).join(" ");
  } catch(e) { /* 静默，状态不影响使用 */ }
}
async function loadLogs(){
  try {
    const r = await api("/api/logs?lines=300");
    const el = document.getElementById("logs");
    el.textContent = r.text || "(空)";
    el.scrollTop = el.scrollHeight;
  } catch(e) { document.getElementById("logs").textContent = "读取失败: " + e.message; }
}
document.getElementById("btn-save").onclick = async () => {
  const btn = document.getElementById("btn-save");
  btn.disabled = true;
  try {
    const payload = {};
    for (const s of SECTIONS) payload[s] = {};
    const nums = new Set(["onebot.self_id","bili.poll_interval","bili.send_min_gap","bili.text_chunk_bytes",
      "bili.max_image_bytes","bili.msg_batch","bili.timeout","bridge.context_size","bridge.context_window_minutes","bridge.context_self_size","bridge.context_max_chars",
      "webui.port","webui.log_lines","onebot.reconnect_min","onebot.reconnect_max","onebot.heartbeat"]);
    const bools = new Set(["bili.catchup_on_start","webui.enable"]);
    for (const s of SECTIONS) {
      for (const k of Object.keys(s === "onebot" ? {url:1,token:1,self_id:1,reconnect_min:1,reconnect_max:1,heartbeat:1}
        : s === "bili" ? {sessdata:1,bili_jct:1,buvid3:1,buvid4:1,user_agent:1,timeout:1,poll_interval:1,catchup_on_start:1,
            send_min_gap:1,text_chunk_bytes:1,max_image_bytes:1,msg_batch:1}
        : s === "bridge" ? {mapping:1,allow_mids:1,ignore_msg_types:1,context_size:1,context_max_chars:1,state_file:1,log_level:1,log_file:1}
        : {enable:1,host:1,port:1,token:1,log_lines:1})) {
        const id = `${s}.${k}`;
        const el = document.getElementById(id);
        if (!el) continue;
        let v = el.value;
        if (k === "mapping") {
          const m = {};
          for (const line of v.split("\\n")) {
            const t = line.trim(); if (!t || !t.includes(":")) continue;
            const [a,b] = t.split(":").map(x=>x.trim());
            if (a && b) m[a] = parseInt(b,10);
          }
          payload[s][k] = m; continue;
        }
        if (k === "allow_mids" || k === "ignore_msg_types") {
          payload[s][k] = v.split(",").map(x=>parseInt(x.trim(),10)).filter(x=>!isNaN(x)); continue;
        }
        if (bools.has(id)) { payload[s][k] = v === "true" || v === "on"; continue; }
        if (nums.has(id)) { payload[s][k] = v === "" ? 0 : parseFloat(v); continue; }
        payload[s][k] = v;
      }
    }
    const r = await api("/api/config", {method:"POST", headers:{"Content-Type":"application/json"}, body: JSON.stringify(payload)});
    msg("已保存" + (r.needs_restart && r.needs_restart.length ? "；需重启生效: " + r.needs_restart.join(", ") : "，已热应用"), "ok");
    setTimeout(loadStatus, 500);
  } catch(e) { msg("保存失败: " + e.message, "err"); }
  finally { btn.disabled = false; }
};
document.getElementById("btn-reload").onclick = async () => {
  try { await loadConfig(); msg("已从磁盘重新加载", "ok"); }
  catch(e) { msg("加载失败: " + e.message, "err"); }
};
document.getElementById("btn-reload-logs").onclick = loadLogs;
loadConfig().catch(e => msg("读取配置失败: " + e.message, "err"));
loadStatus(); loadLogs();
setInterval(loadStatus, 5000);
setInterval(loadLogs, 8000);
</script>
</body>
</html>
"""


def _tail_file(path: Path, lines: int) -> str:
    try:
        with path.open("rb") as f:
            f.seek(0, 2)
            size = f.tell()
            # 只回读尾部一段，日志文件可能很大
            block = min(size, max(lines * 200, 64 * 1024))
            f.seek(max(0, size - block))
            data = f.read().decode("utf-8", "replace")
    except OSError as e:
        return f"(读取 {path} 失败: {e})"
    rows = data.splitlines()
    return "\n".join(rows[-lines:])


def _journal(unit: str, lines: int) -> str:
    try:
        proc = subprocess.run(
            ["journalctl", "-u", unit, "-n", str(lines), "--no-pager", "-o", "cat"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        out = (proc.stdout or "") + (proc.stderr or "")
        return out.strip() or "(journal 为空)"
    except FileNotFoundError:
        return "(本机没有 journalctl，且配置里未指定 log_file)"
    except subprocess.SubprocessError as e:
        return f"(journalctl 调用失败: {e})"


def _parse_mapping(text: Any) -> dict[int, int]:
    out: dict[int, int] = {}
    if isinstance(text, dict):
        items = text.items()
    else:
        items = []
        for line in str(text or "").splitlines():
            line = line.strip()
            if ":" in line:
                a, b = line.split(":", 1)
                items.append((a, b))
    for k, v in items:
        try:
            out[int(str(k).strip())] = int(str(v).strip())
        except (TypeError, ValueError):
            continue
    return out


def _parse_int_list(text: Any) -> list[int]:
    out: list[int] = []
    for x in str(text or "").replace("，", ",").split(","):
        x = x.strip()
        if not x:
            continue
        try:
            out.append(int(x))
        except ValueError:
            continue
    return out


def _is_loopback(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class WebUI:
    """配置页服务器。持有 Bridge 引用以便保存后热应用。"""

    def __init__(
        self,
        cfg: Config,
        reload_cb: Callable[[Config], Awaitable[list[str]]] | None = None,
        status_cb: Callable[[], dict[str, Any]] | None = None,
    ) -> None:
        self.cfg = cfg
        self._reload_cb = reload_cb
        self._status_cb = status_cb
        self._runner: web.AppRunner | None = None
        self._port: int = cfg.webui.port
        self._host: str = cfg.webui.host
        self._config_lock = asyncio.Lock()

    # ---------------- 鉴权 ----------------
    def _check(self, request: web.Request) -> bool:
        expect = (self.cfg.webui.token or "").strip()
        if not expect:
            if not _is_loopback(self._host):
                return False
            try:
                host = urlsplit(f"//{request.host}")
                if host.username is not None or not _is_loopback(host.hostname or ""):
                    return False
            except ValueError:
                return False
            origin = request.headers.get("Origin")
            return (
                request.headers.get("Sec-Fetch-Site") != "cross-site"
                and (origin is None or origin.lower() == f"http://{request.host.lower()}")
            )
        got = (
            request.headers.get("X-Token")
            or request.query.get("token")
            or ""
        ).strip()
        return hmac.compare_digest(expect.encode("utf-8"), got.encode("utf-8"))

    @web.middleware
    async def _auth_mw(self, request: web.Request, handler):
        if request.path.startswith("/api/") or request.path == "/":
            if not self._check(request):
                return web.json_response({"error": "token 无效"}, status=401)
        response = await handler(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    # ---------------- 路由 ----------------
    async def _index(self, request: web.Request) -> web.Response:
        return web.Response(text=PAGE, content_type="text/html", charset="utf-8")

    async def _get_config(self, request: web.Request) -> web.Response:
        c = self.cfg
        return web.json_response(
            {
                "onebot": {
                    "url": c.onebot.url,
                    "token": mask_secret(c.onebot.token),
                    "self_id": c.onebot.self_id,
                    "reconnect_min": c.onebot.reconnect_min,
                    "reconnect_max": c.onebot.reconnect_max,
                    "heartbeat": c.onebot.heartbeat,
                },
                "bili": {
                    "sessdata": mask_secret(c.bili.sessdata),
                    "bili_jct": mask_secret(c.bili.bili_jct),
                    "buvid3": mask_secret(c.bili.buvid3),
                    "buvid4": mask_secret(c.bili.buvid4),
                    "user_agent": c.bili.user_agent,
                    "poll_interval": c.bili.poll_interval,
                    "catchup_on_start": c.bili.catchup_on_start,
                    "send_min_gap": c.bili.send_min_gap,
                    "text_chunk_bytes": c.bili.text_chunk_bytes,
                    "max_image_bytes": c.bili.max_image_bytes,
                    "msg_batch": c.bili.msg_batch,
                    "timeout": c.bili.timeout,
                },
                "bridge": {
                    "mapping": {str(k): v for k, v in c.bridge.mapping.items()},
                    "allow_mids": c.bridge.allow_mids,
                    "ignore_msg_types": c.bridge.ignore_msg_types,
                    "context_size": c.bridge.context_size,
                    "context_window_minutes": c.bridge.context_window_minutes,
                    "context_self_size": c.bridge.context_self_size,
                    "context_max_chars": c.bridge.context_max_chars,
                    "state_file": c.bridge.state_file,
                    "log_level": c.bridge.log_level,
                    "log_file": c.bridge.log_file,
                },
                "webui": {
                    "enable": c.webui.enable,
                    "host": c.webui.host,
                    "port": c.webui.port,
                    "token": mask_secret(c.webui.token),
                    "log_lines": c.webui.log_lines,
                },
            }
        )

    async def _post_config(self, request: web.Request) -> web.Response:
        try:
            payload = await request.json()
        except Exception:
            return web.json_response({"error": "请求体不是合法 JSON"}, status=400)
        if not isinstance(payload, dict) or any(
            key in payload and not isinstance(payload[key], dict)
            for key in ("onebot", "bili", "bridge", "webui")
        ):
            return web.json_response({"error": "配置必须为 JSON 对象"}, status=400)

        async with self._config_lock:
            if not self._check(request):
                return web.json_response({"error": "token 无效"}, status=401)
            return await self._apply_config(payload)

    async def _apply_config(self, payload: dict[str, Any]) -> web.Response:
        c = deepcopy(self.cfg)
        one = payload.get("onebot") or {}
        bili = payload.get("bili") or {}
        br = payload.get("bridge") or {}
        wu = payload.get("webui") or {}

        def keep(cur: str, new: Any) -> str:
            """掩码值原样回传时不能覆盖真实密钥。"""
            s = str(new if new is not None else "").strip()
            if not s or ("*" in s and s.startswith(str(cur)[:4] if cur else "")):
                return cur
            return s

        c.onebot.url = str(one.get("url") or c.onebot.url)
        c.onebot.token = keep(c.onebot.token, one.get("token"))
        try:
            c.onebot.self_id = int(one.get("self_id") or c.onebot.self_id)
            c.onebot.reconnect_min = float(one.get("reconnect_min") or c.onebot.reconnect_min)
            c.onebot.reconnect_max = float(one.get("reconnect_max") or c.onebot.reconnect_max)
            c.onebot.heartbeat = float(one.get("heartbeat") or c.onebot.heartbeat)
        except (TypeError, ValueError):
            pass

        c.bili.sessdata = keep(c.bili.sessdata, bili.get("sessdata"))
        c.bili.bili_jct = keep(c.bili.bili_jct, bili.get("bili_jct"))
        c.bili.buvid3 = keep(c.bili.buvid3, bili.get("buvid3"))
        c.bili.buvid4 = keep(c.bili.buvid4, bili.get("buvid4"))
        if bili.get("user_agent"):
            c.bili.user_agent = str(bili["user_agent"])
        for key in (
            "poll_interval",
            "send_min_gap",
            "timeout",
        ):
            try:
                if bili.get(key) is not None:
                    setattr(c.bili, key, float(bili[key]))
            except (TypeError, ValueError):
                pass
        for key in ("text_chunk_bytes", "max_image_bytes", "msg_batch"):
            try:
                if bili.get(key) is not None:
                    setattr(c.bili, key, int(bili[key]))
            except (TypeError, ValueError):
                pass
        if bili.get("catchup_on_start") is not None:
            c.bili.catchup_on_start = bool(bili["catchup_on_start"])

        if br.get("mapping") is not None:
            c.bridge.mapping = _parse_mapping(br["mapping"])
        if br.get("allow_mids") is not None:
            c.bridge.allow_mids = _parse_int_list(br["allow_mids"])
        if br.get("ignore_msg_types") is not None:
            c.bridge.ignore_msg_types = _parse_int_list(br["ignore_msg_types"])
        try:
            if br.get("context_size") is not None:
                c.bridge.context_size = int(br["context_size"])
            if br.get("context_window_minutes") is not None:
                c.bridge.context_window_minutes = int(br["context_window_minutes"])
            if br.get("context_self_size") is not None:
                c.bridge.context_self_size = int(br["context_self_size"])
            if br.get("context_max_chars") is not None:
                c.bridge.context_max_chars = int(br["context_max_chars"])
        except (TypeError, ValueError):
            pass
        if br.get("log_level"):
            c.bridge.log_level = str(br["log_level"]).upper()
        if br.get("state_file"):
            c.bridge.state_file = str(br["state_file"])

        try:
            if wu.get("port") is not None:
                c.webui.port = int(wu["port"])
            if wu.get("log_lines") is not None:
                c.webui.log_lines = int(wu["log_lines"])
        except (TypeError, ValueError):
            pass
        if wu.get("host"):
            c.webui.host = str(wu["host"])
        c.webui.token = keep(c.webui.token, wu.get("token"))
        if not _is_loopback(c.webui.host) and not c.webui.token:
            return web.json_response({"error": "非回环地址必须设置访问 token"}, status=400)

        path = save_config(c)
        self.cfg = c
        log.info("配置页保存到 %s", path)

        needs_restart: list[str] = []
        if self._reload_cb is not None:
            try:
                needs_restart = await self._reload_cb(c)
            except Exception as e:
                log.exception("热应用配置失败: %s", e)
                needs_restart = ["热应用失败，建议重启服务"]

        if self.cfg.webui.port != self._port:
            needs_restart.append("webui.port")
        if self.cfg.webui.host != self._host:
            needs_restart.append("webui.host")
        return web.json_response(
            {"ok": True, "path": str(path), "needs_restart": needs_restart}
        )

    async def _get_logs(self, request: web.Request) -> web.Response:
        try:
            lines = int(request.query.get("lines") or self.cfg.webui.log_lines)
        except ValueError:
            lines = self.cfg.webui.log_lines
        lines = max(20, min(lines, 3000))

        text = ""
        if self.cfg.bridge.log_file:
            p = Path(self.cfg.bridge.log_file)
            if p.is_file():
                text = _tail_file(p, lines)
        if not text:
            text = await asyncio.get_running_loop().run_in_executor(
                None, _journal, SYSTEMD_UNIT, lines
            )
        return web.json_response({"text": text, "lines": lines})

    async def _get_status(self, request: web.Request) -> web.Response:
        data: dict[str, Any] = {"version": "1.1.0"}
        if self._status_cb is not None:
            try:
                data.update(self._status_cb())
            except Exception as e:
                data["error"] = str(e)
        return web.json_response(data)

    # ---------------- 生命周期 ----------------
    async def start(self) -> None:
        if not _is_loopback(self._host) and not self.cfg.webui.token.strip():
            raise ValueError("WebUI 监听非回环地址时必须设置访问 token")
        app = web.Application(middlewares=[self._auth_mw])
        app.router.add_get("/", self._index)
        app.router.add_get("/api/config", self._get_config)
        app.router.add_post("/api/config", self._post_config)
        app.router.add_get("/api/logs", self._get_logs)
        app.router.add_get("/api/status", self._get_status)

        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        site = web.TCPSite(self._runner, self.cfg.webui.host, self.cfg.webui.port)
        await site.start()
        log.info(
            "配置页已启动: http://%s:%s/",
            self.cfg.webui.host,
            self.cfg.webui.port,
        )

    async def close(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
