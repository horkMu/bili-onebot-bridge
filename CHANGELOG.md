# 更新日志

本项目遵循 [语义化版本](https://semver.org/lang/zh-CN/)。

## [1.1.1] - 2026-12-16

### 修复

- **主动转发的分享卡片识别不出来**：`msg_type=7`（分享消息，视频/专栏/番剧/直播/动态等）
  此前被默认 `ignore_msg_types` 里的 7 直接丢掉，且没有解析逻辑。
  - `parse_incoming` 现在把 `msg_type=7` 解析成「`[B站视频] 标题 — 作者` + 链接」的文本；
    链接优先取卡片 `url`，其次 `source=5` 用 `bvid` 拼 `video/BV...`，其余 `source` 按
    `id` 拼对应站内链接（相簿/直播/专栏/番剧/音乐/动态等）。
  - 同时支持 `msg_type=14`（分享其他内容，如直播），输出 `[B站直播] 标题 — 作者` + `url`。
  - 默认 `ignore_msg_types` 从 `[3, 7, 10, 11, 13, 306, 501]` 改为
    `[3, 5, 10, 11, 13, 306, 501]`（7 是分享不是撤回，撤回是 5）。
  - 旧配置若仍忽略 7/14，日志会打一条警告提示从 `ignore_msg_types` 移除。
- 文档与示例配置同步更新；新增 `tests/test_parse_incoming.py` 离线单测。

## [0.1.0] - 2026-12-05

首个公开版本。

### 上行（B 站 → OneBot）

- 轮询 `new_sessions` / `fetch_session_msgs`，把 B 站私信包装成 OneBot v11
  `post_type=message, message_type=private` 事件，长轮询携带 `sync_ts` 增量拉取。
- **Wbi 签名**：按 `mixin_key` 重排 `w_rid`，`wts` 取当前秒。缺签名会被 `-352` 拒绝。
- **文字与图片双向**：上行解析 `msg_type=1` 文本与 `msg_type=2` 图片（取 `url` 或 `urls[0]`），
  下行为 `message` 段数组，支持 `text` 与 `image`（`file://` 先读字节再上传）。
- **长文本按字节切片**：B 站单条上限 2000 字节，中文按 UTF-8 计 3 字节，
  按字节切而不是按字符切，避免超长被 `21007` 拒绝。
- **去重游标**：`state_file` 记录已处理的最大 `msg_key` 与 `sync_ts`，重启不重发；
  `catchup_on_start=false` 时只转发启动后的新消息。
- 异常值兜底：`ts=0` 不写假时间，`sender` 缺失时按白名单推断方向。

### 下行（OneBot → B 站）

- 反向 WebSocket 客户端连 AstrBot `ws_reverse_port`，注册 `universal` 角色，带 `Authorization: Bearer <token>`。
- 处理 `send_private_msg` / `send_msg`，返回 OneBot 规范里的 `message_id`。
- **发送节流**：`send_min_gap` 控制最小间隔，撞上 `21020` 时退避重试。

### 会话上下文

- 每条新消息前附最近对话记录，`context_size` / `context_window_minutes` /
  `context_self_size` / `context_max_chars` 四道闸门，顺序为时间 → 自身条数 → 总条数。
- **三种身份标签**：`你`（对方）、`我`（本进程经 `msg_key` 登记表确认）、
  `我[其他终端]`（同账号的其他来源）。只靠发送接口返回的 `msg_key` 判断，
  不做「sender 是我 = 我发的」的错误推断。
- 超长按整行丢弃并留 `…[更早的记录因长度限制已省略]`，不切半句。

### 身份映射

- `[bridge.mapping]` 把 B 站 mid 映射成任意 QQ 号，让 AstrBot 既有的
  `id_whitelist` / `admins_id` / 会话历史 / 人格配置直接生效，无需改 AstrBot 配置。
- `allow_mids` 白名单闸门：非白名单 UID 的私信打一行日志后丢弃，不转发、不进模型。

### 配置与控制台

- 内置单页控制台（`[webui]`）：运行状态、配置热应用、日志回显（优先读 `bridge.log`，
  否则退回 `journalctl`）。
- 读配置时密钥掩码为 `abcd********wxyz`，掩码原样提交不覆盖真实值（`keep()` 比对）；
  写盘用 `.tmp` + `os.replace` 并对文件 `chmod 600`。
- 全部配置支持环境变量覆盖：`BILI_BRIDGE_<SECTION>_<KEY>`。
- 只有 `onebot.url` / `onebot.token` / `onebot.self_id` / `bridge.state_file` 需要重启。

### 运维

- systemd 单元 + `bridge.env`（`chmod 600`）的部署方式。
- `scripts/smoke_test.py`：B 站侧自检（登录 + 发文本 + 发图片）。
- `scripts/test_downstream.py`：模拟 AstrBot action 验证下行链路。
- 图片下载自动带 Cookie 与 `Referer: https://message.bilibili.com/`，规避 CDN 的 412。
