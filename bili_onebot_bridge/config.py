"""配置加载：TOML 文件 + 环境变量覆盖 + 写回。

设计要点：
- 只用标准库 tomllib（Python 3.11+），不引入 pyyaml
- 所有可覆盖项都能用 BILI_BRIDGE_<SECTION>_<KEY> 环境变量覆盖，
  便于 systemd 里放密钥而不写进配置文件
- save_config() 用固定模板写回，注释会丢但字段顺序稳定，
  配置页改完能立刻落盘
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any

DEFAULT_CONFIG_NAME = "config.toml"

# 写回 TOML 时保持固定顺序，避免每次保存都产生无意义 diff
_SECTION_ORDER = ("onebot", "bili", "bridge", "webui")


def _env_override(section: str, key: str, default: Any) -> Any:
    """读取 BILI_BRIDGE_<SECTION>_<KEY>，缺省返回 default。"""
    env_key = f"BILI_BRIDGE_{section.upper()}_{key.upper()}"
    raw = os.environ.get(env_key)
    if raw is None:
        return default
    if isinstance(default, bool):
        return raw.strip().lower() in ("1", "true", "yes", "on")
    if isinstance(default, int) and not isinstance(default, bool):
        try:
            return int(raw)
        except ValueError:
            return default
    if isinstance(default, float):
        try:
            return float(raw)
        except ValueError:
            return default
    return raw


@dataclass
class OneBotConfig:
    """OneBot v11 反向 WebSocket 客户端配置（连到 AstrBot aiocqhttp）。"""

    url: str = "ws://127.0.0.1:6199/ws"
    token: str = ""
    self_id: int = 10000
    reconnect_min: float = 1.0
    reconnect_max: float = 30.0
    heartbeat: float = 25.0


@dataclass
class BiliConfig:
    """B 站私信侧配置。"""

    sessdata: str = ""
    bili_jct: str = ""
    buvid3: str = ""
    buvid4: str = ""
    user_agent: str = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    )
    poll_interval: float = 3.0
    # 首次启动不回灌历史消息，只从"此刻之后"开始转发
    catchup_on_start: bool = False
    # 单条发送最小间隔（秒），B 站私信风控需要
    send_min_gap: float = 1.5
    # 文本消息切分阈值（B 站上限 2000 字节，留余量）
    text_chunk_bytes: int = 1800
    # 图片下载上限
    max_image_bytes: int = 20 * 1024 * 1024
    # OneBot 可读取的本地图片目录，留空则禁用本地路径。
    local_image_root: str = ""
    # 轮询批次
    msg_batch: int = 20
    timeout: float = 20.0


@dataclass
class BridgeConfig:
    """桥接行为配置。"""

    # B 站 mid -> 转发给 AstrBot 的 user_id（不给映射则原样透传）
    # 典型用法：把自己的 B 站 UID 映射成自己的 QQ 号，从而复用 AstrBot
    # 已有的白名单、管理员权限、会话历史。
    mapping: dict[int, int] = field(default_factory=dict)
    # 允许桥接的 B 站 mid 白名单；为空表示不限制。
    # 会话层（talker）和发送者层（sender）各校验一次。
    allow_mids: list[int] = field(default_factory=list)
    # 忽略的 msg_type（1=文字 2=图片 7=分享卡片 14=分享其他内容 5=撤回）
    # 旧默认把 7 当成撤回忽略了，实际 7 是分享消息（视频/专栏/直播等），
    # 要桥接主动转发的内容就不要把它放进这里。
    ignore_msg_types: list[int] = field(default_factory=lambda: [3, 5, 10, 11, 13, 306, 501])
    # 每条新私信前置的上下文条数（0 = 关闭）
    context_size: int = 6
    # 上下文只取最近 N 分钟内的消息（0 = 不限时间，只按条数）
    # 有这个闸门后，隔了几天再聊不会把陈年旧账灌进模型
    context_window_minutes: int = 30
    # 上下文里"我"说的话最多占几条（-1 = 不限制，0 = 完全不注入自己的话）
    # 桥把模型回复发到 B 站后，下一轮又会拉回来；不限的话模型看到自己
    # 刚说的话就会顺着重复。AstrBot 自己有完整会话历史，这里留 1~2 条做锚即可。
    context_self_size: int = 2
    # 上下文里最多保留多少个字符，防止把整段长对话灌进去
    context_max_chars: int = 1200
    # 状态文件（去重游标）
    state_file: str = "state.json"
    log_level: str = "INFO"
    log_file: str = ""


@dataclass
class WebuiConfig:
    """内置配置页 / 日志页。"""

    enable: bool = True
    host: str = "127.0.0.1"
    port: int = 6200
    # 访问口令；留空表示不校验（仅建议在 host=127.0.0.1 时这么做）
    token: str = ""
    # 配置页一次拉多少行日志
    log_lines: int = 300


@dataclass
class Config:
    onebot: OneBotConfig = field(default_factory=OneBotConfig)
    bili: BiliConfig = field(default_factory=BiliConfig)
    bridge: BridgeConfig = field(default_factory=BridgeConfig)
    webui: WebuiConfig = field(default_factory=WebuiConfig)
    path: Path | None = None


def _apply(section_obj: Any, data: dict[str, Any], section: str) -> None:
    for key, cur in vars(section_obj).items():
        if key in data:
            val = data[key]
            if isinstance(cur, int) and not isinstance(cur, bool):
                val = int(val)
            elif isinstance(cur, float):
                val = float(val)
            setattr(section_obj, key, val)
        # 环境变量优先级最高
        setattr(section_obj, key, _env_override(section, key, getattr(section_obj, key)))


def _as_int_list(raw: Any) -> list[int]:
    out: list[int] = []
    for x in raw or []:
        try:
            out.append(int(x))
        except (TypeError, ValueError):
            continue
    return out


def load_config(path: str | Path | None = None) -> Config:
    """加载配置。找不到文件时返回全默认值（并允许纯环境变量运行）。"""
    cfg = Config()
    if path is None:
        path = os.environ.get("BILI_BRIDGE_CONFIG") or DEFAULT_CONFIG_NAME
    p = Path(path)
    if not p.is_absolute():
        p = Path.cwd() / p
    if p.is_file():
        with p.open("rb") as f:
            raw = tomllib.load(f)
        cfg.path = p
    else:
        raw = {}

    _apply(cfg.onebot, raw.get("onebot", {}), "onebot")
    _apply(cfg.bili, raw.get("bili", {}), "bili")
    _apply(cfg.bridge, raw.get("bridge", {}), "bridge")
    _apply(cfg.webui, raw.get("webui", {}), "webui")

    bridge_raw = raw.get("bridge", {})
    mapping = bridge_raw.get("mapping") or {}
    # 只接受能转成 int 的键值对，避免 TOML 段内混入其他裸键时报错
    clean: dict[int, int] = {}
    for k, v in mapping.items():
        try:
            clean[int(k)] = int(v)
        except (TypeError, ValueError):
            continue
    cfg.bridge.mapping = clean
    cfg.bridge.allow_mids = _as_int_list(bridge_raw.get("allow_mids"))
    cfg.bridge.ignore_msg_types = _as_int_list(bridge_raw.get("ignore_msg_types"))
    return cfg


# ---------------- 写回 ----------------

_SECRET_KEYS = {"sessdata", "bili_jct", "buvid3", "buvid4", "token"}


def _toml_value(v: Any) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    if isinstance(v, str):
        # 双引号转义，换行等控制字符用转义序列
        out = v.replace("\\", "\\\\").replace('"', '\\"')
        out = out.replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t")
        return f'"{out}"'
    if isinstance(v, (list, tuple)):
        return "[" + ", ".join(_toml_value(x) for x in v) + "]"
    return _toml_value(str(v))


def config_to_toml(cfg: Config) -> str:
    """把配置渲染成 TOML 文本。

    mapping 必须放在 bridge 段末尾的独立表里 —— TOML 的表头会接管其后
    所有裸键，把 allow_mids 写在 [bridge.mapping] 后面会被并进 mapping 表。
    """
    lines: list[str] = [
        "# bili-onebot-bridge 配置",
        "# 由配置页自动生成；手工编辑时注意：TOML 里某个 [a.b] 表头之后，",
        "# 所有裸键都属于该表，直到出现下一个表头。",
        "",
    ]
    for section in _SECTION_ORDER:
        obj = getattr(cfg, section)
        lines.append(f"[{section}]")
        for f in fields(obj):
            if f.name == "mapping":
                continue
            lines.append(f"{f.name} = {_toml_value(getattr(obj, f.name))}")
        lines.append("")

    lines.append("[bridge.mapping]")
    for src, dst in sorted(cfg.bridge.mapping.items()):
        lines.append(f'"{src}" = {int(dst)}')
    lines.append("")
    return "\n".join(lines)


def save_config(cfg: Config, path: str | Path | None = None) -> Path:
    """把配置写回磁盘，返回实际写入的路径。"""
    target = Path(path) if path else cfg.path
    if target is None:
        target = Path.cwd() / DEFAULT_CONFIG_NAME
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    text = config_to_toml(cfg)

    # 先写临时文件再替换，避免配置页保存到一半被桥读到残缺文件
    tmp = target.with_suffix(target.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    try:
        tmp.chmod(0o600)
    except OSError:
        pass
    os.replace(tmp, target)
    return target


def mask_secret(value: str, keep: int = 4) -> str:
    """给配置页展示用：只留头尾若干字符。"""
    if not value:
        return ""
    if len(value) <= keep * 2:
        return "*" * len(value)
    return f"{value[:keep]}{'*' * 8}{value[-keep:]}"
