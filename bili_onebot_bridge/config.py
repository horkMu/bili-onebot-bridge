"""配置加载：TOML 文件 + 环境变量覆盖。

设计要点：
- 只用标准库 tomllib（Python 3.11+），不引入 pyyaml
- 所有可覆盖项都能用 BILI_BRIDGE_<SECTION>_<KEY> 环境变量覆盖，
  便于 systemd 里放密钥而不写进配置文件
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_CONFIG_NAME = "config.toml"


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
    # 允许桥接的 B 站 mid 白名单；为空表示不限制
    allow_mids: list[int] = field(default_factory=list)
    # 忽略的 msg_type（1=文字 2=图片 5=表情 6=分享 ...）
    ignore_msg_types: list[int] = field(default_factory=lambda: [3, 7, 10, 11, 13, 306, 501])
    # 状态文件（去重游标）
    state_file: str = "state.json"
    log_level: str = "INFO"
    log_file: str = ""


@dataclass
class Config:
    onebot: OneBotConfig = field(default_factory=OneBotConfig)
    bili: BiliConfig = field(default_factory=BiliConfig)
    bridge: BridgeConfig = field(default_factory=BridgeConfig)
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

    mapping = raw.get("bridge", {}).get("mapping") or {}
    # 只接受能转成 int 的键值对，避免 TOML 段内混入其他裸键时报错
    clean: dict[int, int] = {}
    for k, v in mapping.items():
        try:
            clean[int(k)] = int(v)
        except (TypeError, ValueError):
            continue
    cfg.bridge.mapping = clean
    allow = raw.get("bridge", {}).get("allow_mids") or []
    cfg.bridge.allow_mids = [int(x) for x in allow if str(x).strip()]
    return cfg
