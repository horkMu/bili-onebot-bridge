# bili-onebot-bridge

把 **B 站私信** 变成 **OneBot v11 协议端**，让 AstrBot（或任何 OneBot 客户端）通过 B 站账号收发消息 —— 包括**文字和图片**。

定位和 NapCat / Lagrange 一样：AstrBot 侧完全不用改，它看到的只是一个普通 OneBot 私信好友。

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
[以下是本会话最近的私信记录，当前时间 2026-12-05 00:57 +08:00，`你`=对方，`我`=你自己，`我[其他终端]`=同一账号的其他来源（不是你说的），仅作参考，不要重复回应]
[2026-12-05 00:13 +08:00] 你: 你给我发条带表情包的消息，我测试下
[2026-12-05 00:18 +08:00] 我: 测试件 No.002，接好了——这次专门按表情包走
[2026-12-05 00:20 +08:00] 我[其他终端]: [图片 https://i0.hdslb.com/bfs/new_dyn/abc123def456.jpg]
[2026-12-05 00:28 +08:00] 你: 收到，图能看
[/上下文]

<本次要回应的新消息>
```

### 三种身份标签

| 标签 | 含义 |
| --- | --- |
| `你` | 对面（B 站主人）说的话 |
| `我` | 桥**本进程**刚发出去的（`msg_key` 能在内存登记表里对上） |
| `我[其他终端]` | 同一个 B 站账号发的，但本进程没发过 |

第三种必须单独标出来。同一个账号可能同时被桥、冒烟脚本、网页端、别的客户端
用着，`sender` 全是自己。把它们混进「我」，模型会以为自己说过脚本的输出
（典型：`【bili-onebot-bridge】下行链路自检`），然后在那个错误前提上继续推理。
判断依据只有发送接口返回的 `msg_key`，它是唯一可靠的指纹。

### 时间戳

每行 `YYYY-MM-DD HH:MM ±HH:MM`，块首给「现在」。`MM-DD` 跨年会歧义，
不带时区跨时区就没法看 —— 多七个字符省掉一整类麻烦。时区偏移由
`datetime.now().astimezone().utcoffset()` 现算，不依赖 `TZ` 环境变量。
`ts=0` 这类异常值直接省略时间前缀，不写假时间。

### 图片

图片不写成 `[图片]` 占位符 —— 那等于告诉模型「这儿有信息但我不给你看」。
实际保留去掉签名参数后的 URL：

```
[图片 https://i0.hdslb.com/bfs/new_dyn/abc123def456.jpg]
```

模型据此知道这儿确实有张图、是什么地址，需要时还能回去取。

```toml
[bridge]
context_size = 6              # 附几条，0 = 关闭
context_window_minutes = 30   # 只取最近 30 分钟内的，0 = 不限
context_self_size = 2         # "我"说的话最多几条，-1 = 不限，0 = 不注入
context_max_chars = 1200      # 整体字符上限，超出整行丢弃
```

三道闸门，顺序是**时间 → 自身条数 → 总条数**：

1. `context_window_minutes` 先丢掉太旧的 —— 隔三天再聊，带着三天前的对话
   会让模型接着旧话题走；
2. `context_self_size` 限制「我」占几条。桥把模型回复发到 B 站后，下一轮轮询
   又会把它拉回来；不限的话模型看到自己刚说过的话，会顺着重复一遍。AstrBot
   自己有完整会话历史，留 1~2 条做锚点就够；
3. 最后按 `context_size` 取最近 N 条。

顺序不能反。先截条数，「最近 6 条全是我自己发的」会把对方的发言挤掉。

> **提示词管不住模型，结构管得住。** header 里那句「不要重复回应」只是兜底，
> 真正起作用的是 `context_self_size` 不把刚发出去的话塞回来。

超长时按**整行**丢弃，并在最前面留一行 `…[更早的记录因长度限制已省略]`。
不按字符切 —— 切半句会让模型分不清「话说完了」和「被截断了」。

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
| | `context_self_size` | 上下文里「我」说的话最多几条，-1 = 不限，0 = 不注入 |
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

## License

MIT，见 [LICENSE](LICENSE)。

本项目与哔哩哔哩无隶属关系，使用前请阅读文中的风险声明。
