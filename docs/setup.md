# 接入配置

[← 返回 README](../README.md)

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

Docker 里的 AstrBot 常监听 `172.18.0.1`，此时桥不能用 `127.0.0.1` 连。

AstrBot 日志出现 `aiocqhttp(OneBot v11) 适配器已连接。` 即握手成功。

## UID 映射（关键设计）

B 站 UID 和 QQ 号是两套 ID。桥接允许把 B 站 mid **映射**成任意 QQ 号：

```toml
[bridge.mapping]
123456789 = 10001   # B站 mid -> 报给 AstrBot 的 user_id
```

把自己的 B 站 mid 映射成自己的 QQ 号，AstrBot 侧就会认为「这是老朋友发的消息」，
于是 **现有的 `id_whitelist`、`admins_id`、会话历史、人格配置全部直接生效，零改动**。

```toml
[bridge]
allow_mids = [123456789]        # 只桥接这些人，留空则不限制
ignore_msg_types = [3, 5, 10, 11, 13, 306, 501]   # 撤回/系统通知（不要放 7，7 是分享卡片）
```

`allow_mids` 是**陌生人闸门**：不在这里面的 UID 发来的私信，桥会打一行
`跳过非白名单 UID ... 的消息` 后直接丢弃，既不会转发给 AstrBot，也不会让模型
看到内容。B 站私信不像 QQ 需要先加好友，任何人不填验证就可能给你发消息，
所以公开部署时这一项不要留空。
