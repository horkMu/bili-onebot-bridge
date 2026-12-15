# 配置参考

[← 返回 README](../README.md)

## 内置配置页 / 日志页

桥自带一个单页控制台，不用改配置文件、不用登服务器：

```toml
[webui]
enable = true
host = "127.0.0.1"   # 默认只听回环，公网访问请套反代 + HTTPS
port = 6200
token = ""           # 只有监听回环地址时才可留空
log_lines = 300
```

打开 `http://127.0.0.1:6200/?token=<token>` 可以：

- 看运行状态：OneBot 是否连上、B 站账号、映射数、白名单数、运行时长（每 5 秒刷新）；
- 改配置并**热应用**：SESSDATA、轮询间隔、`context_size`、`allow_mids`、UID 映射、日志级别等；
  `onebot.url`、`onebot.token`、`onebot.self_id`、`bridge.state_file` 和 WebUI 的监听地址或端口改完需要重启；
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
| | `max_image_bytes` | 单张图片字节上限 |
| | `local_image_root` | OneBot 本地图片目录，默认关闭。相对目录以配置文件所在目录为基准。图片相对路径以该图片目录为基准 |
| | `msg_batch` | 单次拉取消息条数 |
| `[bridge]` | `state_file` | 去重游标，重启不重发 |
| | `context_size` | 每条新消息附带的历史条数，0 = 关闭 |
| | `context_window_minutes` | 上下文只取最近多少分钟内的消息，0 = 不限 |
| | `context_self_size` | 上下文里「我」说的话最多几条，-1 = 不限，0 = 不注入 |
| | `context_max_chars` | 上下文文本上限（字符） |
| | `mapping` / `allow_mids` | 见 [接入配置](setup.md) |
| `[webui]` | `enable` | 是否启动内置配置页 |
| | `host` / `port` | 监听地址，默认 `127.0.0.1:6200` |
| | `token` | 访问令牌，监听非回环地址时必填 |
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
