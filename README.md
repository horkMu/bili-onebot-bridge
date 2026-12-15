# bili-onebot-bridge

把 **B 站私信** 变成 **OneBot v11 协议端**，让 AstrBot（或任何 OneBot 客户端）通过 B 站账号收发消息 —— 包括**文字和图片**。

AstrBot 侧完全不用改，它看到的只是一个普通 OneBot 私信好友。

## 为什么需要它

QQ 风控把协议端踢下线时，AstrBot 的 `aiocqhttp` 适配器会永久失联。本桥接把同一条 `aiocqhttp` 通道换个承载层（B 站私信），AstrBot 的插件、会话历史、人格配置、白名单全部照常工作。

## 和同类项目的关系

QQ 侧的协议端已经很成熟，本项目不重复造它们：

| 项目 | 承载层 | 协议 | 与本项目 |
|---|---|---|---|
| [NapCat](https://github.com/NapNeko/NapCatQQ) | QQ | OneBot v11 | 不竞争，互补 |
| [Lagrange](https://github.com/LagrangeDev/Lagrange.Core) | QQ | OneBot v11 | 不竞争，互补 |
| [go-cqhttp](https://github.com/Mrs4s/go-cqhttp) | QQ | OneBot v11 | 已归档 |
| AstrBot 的 B 站适配插件 | B 站私信 | **AstrBot 内部事件** | 形态不同 |

关键差别在最后一行：B 站侧现有方案都是**直接内嵌进 AstrBot 的适配插件**，消息在 AstrBot 进程内转一圈，换不了客户端。本项目把承载层做成**独立 OneBot v11 协议端**，因此：

- AstrBot 不用装任何 B 站插件，用自带的 `aiocqhttp` 就行；
- 同一套机器人逻辑可以在 QQ 协议端和 B 站之间切换，只改 `onebot.url`；
- 协议端崩溃不影响 AstrBot 主进程。

**它不是 NapCat 的替代品**：QQ 掉线时用 B 站私信兜底，这是两条腿，不是二选一。

> **风险声明**：B 站没有公开的机器人 API，本项目通过模拟网页端会话收发私信。接口可能随时变更，账号也可能因异常调用受限。**请使用小号**，不要拿主号或已实名的账号承担这个风险。

## 架构

```
  你的 B 站 App
       │  私信
       ▼
  B 站服务端  ──HTTP(S)──►  bili-onebot-bridge  ──WebSocket(OneBot v11)──►  AstrBot
       ▲                    (本工具)                                      (aiocqhttp)
       └────────────────────────────────────────────────────────────────────┘
                              回复原路返回
```

桥接扮演 **反向 WebSocket 客户端**：主动连到 AstrBot 的 `ws_reverse_port`，注册为 `universal` 角色，然后

- **上行**：轮询 `new_sessions` / `fetch_session_msgs`，把新消息包装成 OneBot `post_type=message, message_type=private` 事件推给 AstrBot；
- **下行**：接收 AstrBot 的 `send_private_msg` action，调 B 站 `send_msg` 接口发出去。

## 环境要求

- **Python 3.11+**（用到标准库 `tomllib`，不依赖 pyyaml）
- 运行时依赖只有 `aiohttp` 和 `websockets`，见 `requirements.txt`
- 一个能登录 B 站网页版的账号 —— **强烈建议用小号**
- 一个 OneBot v11 客户端（AstrBot / NoneBot2 / Koishi 都可以）

## 快速开始

```bash
git clone <repo> && cd bili-onebot-bridge
python3 -m venv .venv && ./.venv/bin/pip install -r requirements.txt
cp config.example.toml config.toml
# 编辑 config.toml：填 SESSDATA / bili_jct / onebot.url / onebot.token
./.venv/bin/python -m bili_onebot_bridge -c config.toml --check   # 只验登录态
./.venv/bin/python -m bili_onebot_bridge -c config.toml           # 启动
```

生产环境用 systemd：

```bash
install -d /opt/bili-onebot-bridge
cp -r . /opt/bili-onebot-bridge/ && cd /opt/bili-onebot-bridge
python3 -m venv .venv && ./.venv/bin/pip install -r requirements.txt

cp systemd/bili-onebot-bridge.service /etc/systemd/system/
cat > /opt/bili-onebot-bridge/bridge.env <<'EOF'
BILI_BRIDGE_BILI_SESSDATA=...
BILI_BRIDGE_BILI_BILI_JCT=...
BILI_BRIDGE_ONEBOT_TOKEN=...
EOF
chmod 600 /opt/bili-onebot-bridge/bridge.env
systemctl daemon-reload && systemctl enable --now bili-onebot-bridge
journalctl -u bili-onebot-bridge -f
```

拿到 Cookie 的位置和 AstrBot 侧的对接方式见 [docs/setup.md](docs/setup.md)。

## 已知限制

- **只有私信**，没有群、没有 @、没有撤回事件透传；
- B 站对未回复会话有「最多发 1 条」限制，AI 主动搭话会被 `21047` 拦；
- 图片上限约 20 MB，视频/语音文件不转发（`msg_type` 5/8 会被忽略）；
- 分享卡片（`msg_type=7/14`，主动转发的视频/专栏/直播等）只转成「标题 + 链接」文本，
  不下载封面和视频；旧配置若把 7 留在 `ignore_msg_types` 里会被跳过（日志会打一次警告），
  请从 `ignore_msg_types` 删掉 7；
- 轮询模型有 1~3 秒延迟，不是实时推送；
- 长轮询会持续占用 B 站登录态，**建议用小号**，别用主号。

## 安全提醒

- `config.toml` 含完整登录 Cookie，等价于账号密码，务必 `chmod 600`，不要提交进 git；
- 本工具不做任何加密，B 站私信即传输层，敏感内容别走这条路；
- 桥接默认只桥接 `allow_mids` 里的人，**不要留空**在公开服务器上运行。

## 目录结构

```
bili_onebot_bridge/
├── __main__.py     # CLI 入口
├── config.py       # 配置加载/保存（tomllib + 环境变量覆盖 + 掩码）
├── bili_client.py  # B 站私信 API：Wbi 签名、收发文本/图片、下载图片
├── onebot.py       # OneBot v11 反向 WS 客户端 + 消息段编解码
├── bridge.py       # 轮询循环、去重、上下文拼装、双向转换、热重载
└── webui.py        # 内置配置页 / 日志页（aiohttp 单页，无前端依赖）
scripts/
├── run.sh            # 本地启停
├── smoke_test.py     # B 站侧自检（登录 + 发文本 + 发图片）
└── test_downstream.py # 模拟 AstrBot action，验证下行链路
tests/
└── test_parse_incoming.py # 分享卡片（msg_type 7/14）等上行消息解析的离线单测
docs/                 # 接入、上下文、配置参考
```

## 文档

| 文档 | 内容 |
|---|---|
| [docs/setup.md](docs/setup.md) | 取 Cookie、AstrBot 侧配置、UID 映射与白名单 |
| [docs/context.md](docs/context.md) | 会话上下文：三种身份标签、时间戳、四道闸门 |
| [docs/config.md](docs/config.md) | 内置配置页、配置项速查、常见错误码 |

## License

MIT，见 [LICENSE](LICENSE)。

本项目与哔哩哔哩无隶属关系，使用前请阅读文中的风险声明。
