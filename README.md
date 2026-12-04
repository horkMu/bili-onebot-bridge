# bili-onebot-bridge

把 **B 站私信** 变成 **OneBot v11 协议端**，让 AstrBot（或任何 OneBot 客户端）通过 B 站账号收发消息 —— 包括**文字和图片**。

定位和 NapCat / Lagrange 一样：AstrBot 侧完全不用改，它看到的只是一个普通 OneBot 私信好友。

## 为什么需要它

QQ 风控把协议端踢下线时，AstrBot 的 `aiocqhttp` 适配器会永久失联。本桥接把同一条 `aiocqhttp` 通道换个承载层（B 站私信），AstrBot 的插件、会话历史、人格配置、白名单全部照常工作。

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

## 获取 SESSDATA / bili_jct

浏览器登录 B 站（**建议用小号或专用号**），F12 → Application → Cookies → `https://www.bilibili.com`：

| Cookie | 用途 |
| --- | --- |
| `SESSDATA` | 登录态，桥的全部读写权限 |
| `bili_jct` | CSRF token，发消息/上传图片必需 |

`buvid3` / `buvid4` 留空会自动获取；如果频繁 412，从浏览器复制固定值填进去。

## AstrBot 侧配置

不需要新建平台，**复用已有的 `aiocqhttp` 平台**：

```json
{
  "type": "aiocqhttp",
  "ws_reverse_host": "0.0.0.0",
  "ws_reverse_port": 6199,
  "ws_reverse_token": "<与 config.toml 的 onebot.token 一致>"
}
```

然后让 `onebot.url` 指向这个端口。注意区分监听地址：

```bash
ss -tlnp | grep 6199
# LISTEN  0  100  172.18.0.1:6199  →  onebot.url = "ws://172.18.0.1:6199/ws"
# LISTEN  0  100  0.0.0.0:6199     →  onebot.url = "ws://127.0.0.1:6199/ws"
```

AstrBot 日志出现 `aiocqhttp(OneBot v11) 适配器已连接。` 即握手成功。

## UID 映射（关键设计）

B 站 UID 和 QQ 号是两套 ID。桥接允许把 B 站 mid **映射**成任意 QQ 号：

```toml
[bridge.mapping]
435216816 = 3668220272   # B站 mid -> 报给 AstrBot 的 user_id
```

把自己的 B 站 mid 映射成自己的 QQ 号，AstrBot 侧就会认为「这是老朋友发的消息」，
于是 **现有的 `id_whitelist`、`admins_id`、会话历史、人格配置全部直接生效，零改动**。

```toml
[bridge]
allow_mids = [435216816]        # 只桥接这些人，留空则不限制
ignore_msg_types = [3, 7, 10, 11, 13, 306, 501]   # 撤回/系统通知
```

`allow_mids` 是**陌生人闸门**：不在这里面的 UID 发来的私信，桥会打一行
`跳过非白名单 UID ... 的消息` 后直接丢弃，既不会转发给 AstrBot，也不会让模型
看到内容。B 站私信不像 QQ 需要先加好友，任何人不填验证就可能给你发消息，
所以公开部署时这一项不要留空。

## 会话上下文（让模型知道前因后果）

QQ 那条链路上，AstrBot 自己维护会话历史，模型天然知道上一条聊了什么。
B 站私信走的是 OneBot 私信，AstrBot 也按 `user_id` 分会话，但因为桥是轮询
拉取的，如果只转发「当前这一条」，模型看到的上下文是空的，很容易答非所问。

桥的做法是**在每条新消息前面附一段最近对话记录**：

```
[以下是本会话最近的私信记录，当前时间 12-05 00:45，行首方括号是各条消息的发送时间，仅作上下文参考，不要重复回应]
[12-03 22:40] 你: 在吗
[12-03 22:41] 我: 在的，刚把桥接跑通
[12-04 00:39] 你: 那表情包能发吗？
[12-04 00:39] 我: [图片]
[/上下文]

<本次要回应的新消息>
```

「你 / 我」是站在**模型自己**的视角：机器人发的是「我」，对面发的是「你」。

每行前面挂 `MM-DD HH:MM` 的发送时间，块首给出「当前时间」，模型据此能判断
「这个梗是三小时前说的还是昨天的」，也能回答「我们昨天聊到哪了」这类问题。
时间取服务所在时区（`time.localtime`），部署在 UTC 机器上请设 `TZ=Asia/Shanghai`
或直接 `timedatectl set-timezone Asia/Shanghai`，否则时间会偏。

```toml
[bridge]
context_size = 6              # 附几条，0 = 关闭
context_window_minutes = 30   # 只取最近 30 分钟内的，0 = 不限
context_max_chars = 1200      # 整体字符上限，超出从最旧的开始丢
```

两道闸门，**先时间后条数**：

1. `context_window_minutes` 先把太旧的丢掉 —— 隔三天再聊，如果还带着三天前的对话，
   模型会接着旧话题走，答非所问；
2. 再从剩下的里取最近 `context_size` 条。

顺序不能反。先截条数的话，「最近的 6 条都在时间窗外」会白占配额、结果还是空。
时间基准取当前这条消息的 `timestamp`，异常（`ts=0`）时退回本机时间；
时间窗内一条历史都没有时，干脆不注入上下文，而不是塞一段过期内容。

闲聊场景 6 条 / 30 分钟够用。想要更长的记忆就同时调大这两项，代价是每次请求
多花 token —— 而且 `context_max_chars` 会先兜住，不会无限膨胀。

## 内置配置页 / 日志页

桥自带一个单页控制台，不用改配置文件、不用登服务器：

```toml
[webui]
enable = true
host = "127.0.0.1"   # 默认只听回环，公网访问请套反代 + HTTPS
port = 6200
token = ""           # 访问令牌，留空则不校验（仅限本机可信时）
log_lines = 300
```

打开 `http://127.0.0.1:6200/?token=<token>` 可以：

- 看运行状态：OneBot 是否连上、B 站账号、映射数、白名单数、运行时长（每 5 秒刷新）；
- 改配置并**热应用**：SESSDATA、轮询间隔、`context_size`、`allow_mids`、UID 映射、日志级别等；
  只有 `onebot.url` / `onebot.token` / `onebot.self_id` / `bridge.state_file` 改完需要重启；
- 看日志：优先读 `bridge.log` 尾部，没有该文件时自动退回 `journalctl -u bili-onebot-bridge`。

两处安全设计：

1. 读配置时密钥一律掩码成 `abcd********wxyz`，把掩码原样提交回来**不会**覆盖真实密钥
   （服务端用 `keep()` 比对，只有内容真的变了才写盘）；
2. 保存写盘用「先写 `.tmp` 再 `os.replace`」，并对文件 `chmod 600`，避免半截文件把服务顶挂。

远程服务器上想用配置页，开个 SSH 隧道即可，不用把端口暴露到公网：

```bash
ssh -N -p 2026 -L 6200:127.0.0.1:6200 root@YOUR_SERVER
# 然后本地打开 http://127.0.0.1:6200/?token=<token>
```

## 配置项速查

| 段 | 键 | 说明 |
| --- | --- | --- |
| `[onebot]` | `url` | AstrBot 反向 WS 地址 |
| | `token` | 与 `ws_reverse_token` 一致 |
| | `self_id` | 报给 AstrBot 的假 QQ 号，不要与真实号冲突 |
| | `heartbeat` | 心跳秒数，0 关闭 |
| `[bili]` | `poll_interval` | 轮询间隔，默认 3 秒，太小易触发风控 |
| | `catchup_on_start` | `false` = 只转发启动后的新消息（推荐） |
| | `send_min_gap` | 发送最小间隔，默认 1.5 秒 |
| | `text_chunk_bytes` | 长文本切片阈值，B 站上限 2000 字节 |
| | `msg_batch` | 单次拉取消息条数 |
| `[bridge]` | `state_file` | 去重游标，重启不重发 |
| | `context_size` | 每条新消息附带的历史条数，0 = 关闭 |
| | `context_window_minutes` | 上下文只取最近多少分钟内的消息，0 = 不限 |
| | `context_max_chars` | 上下文文本上限（字符） |
| | `mapping` / `allow_mids` | 见上 |
| `[webui]` | `enable` | 是否启动内置配置页 |
| | `host` / `port` | 监听地址，默认 `127.0.0.1:6200` |
| | `token` | 访问令牌，留空不校验 |
| | `log_lines` | 日志页默认回显行数 |

所有配置都可用环境变量覆盖：`BILI_BRIDGE_<SECTION>_<KEY>`，例如
`BILI_BRIDGE_BILI_SESSDATA`、`BILI_BRIDGE_ONEBOT_TOKEN`。

## 常见错误码

| code | 含义 | 处理 |
| --- | --- | --- |
| `21007` | 消息过长 | 调小 `text_chunk_bytes` |
| `21015` | 账号未绑定手机号，禁止发私信 | 换有手机号的号 |
| `21020` | 发送过于频繁 | 调大 `send_min_gap` |
| `21026` | 不能给自己发消息 | 检查 `allow_mids` 是否把机器人自己写进去 |
| `21047` | 对方未回复前最多发 1 条 | 等对方先回复 |
| `25003` | 对方隐私设置禁止私信 | 对方改设置 |
| HTTP `412` | CDN 拒绝匿名下载私信图片 | 桥已自动带 Cookie + `Referer: https://message.bilibili.com/`；仍失败则固定 `buvid3` |

## 已知限制

- **只有私信**，没有群、没有 @、没有撤回事件透传；
- B 站对未回复会话有「最多发 1 条」限制，AI 主动搭话会被 `21047` 拦；
- 图片上限约 20 MB，视频/语音不转发（`msg_type` 5/8 会被忽略）；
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
```
