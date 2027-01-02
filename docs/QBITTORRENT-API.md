# qBittorrent 只读 Web API 客户端（Task 003B-1）

`fnos-app/app/server/qbittorrent_client.py` 使用 Python 3.11 标准库。支持的版本组合为 **qBittorrent `v5.3.2` / Web API `2.16.2`**。客户端连接 `http://127.0.0.1:8080`。`port` 选项接受 1–65535 的整数，用于本机测试。每次请求通过 `http.client` 建立并关闭独立连接，Host、Origin、Referer 与实际连接地址同源。客户端不使用代理，也不跟随重定向。

## 调用契约

| 方法 | HTTP 请求 | 行为 |
| --- | --- | --- |
| `QBittorrentClient(*, port=8080, timeout=5.0)` | 无 | 构造未登录的客户端。每个实例独立持有会话，供顺序调用。 |
| `login(username, password)` | `POST /api/v2/auth/login`，再 `GET /api/v2/app/version` 与 `GET /api/v2/app/webapiVersion` | 凭据仅由调用者以字符串传入，以 UTF-8 表单编码发送。登录必须为 HTTP 204、无正文且收到有效会话 Cookie。两项版本必须完全匹配，才会启用本地会话。 |
| `app_version()` / `webapi_version()` | 无 | 返回本次登录核实的版本。 |
| `torrents_info(*, include_files=False)` | `GET /api/v2/torrents/info` | 返回任务对象列表。仅 `True` 追加 `includeFiles=true`。HTTP 200 的 `[]` 是正常空列表。 |
| `torrent_files(torrent_id)` | `GET /api/v2/torrents/files?hash=…` | 只接受 `torrents/info` 的 `hash` 字段所用的 40 位十六进制 Torrent ID，转为小写发送。完整 v2 infohash 不可代入。HTTP 200 的 `[]` 可能表示尚无种子元数据。 |
| `logout()` / `close()` | 有本地会话时 `POST /api/v2/auth/logout` | 本地会话先清除，远端需返回 HTTP 200。重复关闭无网络请求。`with` 退出时关闭，已有异常时保留原异常。 |

客户端按实际 `Set-Cookie` 取得 `QBT_SID_<端口>` 名称和值。后缀取决于服务端 WebUI 配置，可以与客户端连接端口不同。已有通过版本校验的会话时，`login()` 在本地抛出 `QBittorrentAlreadyLoggedInError`，保留原会话且不发送请求。要切换会话，请先显式调用 `logout()`，再调用 `login()`。版本校验失败时，可用的新会话会尝试登出一次，401/403 时直接丢弃。读取遇到 401/403 也会丢弃本地会话。连接故障和超时不触发重试或自动登录。

任务和文件响应要求 UTF-8 JSON 对象数组。若任务附带 `files`，该字段须为对象数组。拒绝重复键、非法 JSON 和非有限数值。其余字段原样保留，尚未建模或验证字段语义、路径、任务与文件之间的一致性。返回结果可包含私有文件名和路径，应由调用方按敏感数据处理。

## 错误契约

下表中的异常均继承 `QBittorrentError`。HTTP 子类有整数 `.status`。参数类型或范围错误使用 `ValueError`，不支持的调用签名由 Python 抛出 `TypeError`。

| 异常 | 含义 |
| --- | --- |
| `QBittorrentNotLoggedInError` | 当前没有通过版本校验的本地会话。 |
| `QBittorrentAlreadyLoggedInError` | 已有通过版本校验的本地会话，须先显式登出才能再次登录。 |
| `QBittorrentAuthenticationError` | HTTP 401。可能是认证失败，也可能是 Host 或 WebUI 安全策略拒绝。 |
| `QBittorrentPermissionError` | HTTP 403。可能是访问被拒、会话失效或登录封禁。 |
| `QBittorrentTorrentNotFoundError` | `torrents/files` 返回 HTTP 404。 |
| `QBittorrentHTTPError` | 其他非预期状态，包括重定向。 |
| `QBittorrentTransportError` | 连接或 I/O 失败，包括收到响应之前断开。 |
| `QBittorrentTimeoutError` | 套接字超时或耗尽请求预算，继承 `QBittorrentTransportError`。 |
| `QBittorrentUnsupportedVersionError` | 实际版本组合不受支持。 |
| `QBittorrentResponseTooLargeError` | HTTP 正文的声明长度或实际读取量超过 16 MiB。 |
| `QBittorrentProtocolError` | HTTP 消息、登录 Cookie、JSON 或响应结构异常。 |

错误文本仅包含固定描述和适用的状态码。客户端不会输出凭据、认证头、原始响应或任务数据。

## 传输边界和验证

- 每个 HTTP 请求在连接、发送、读取响应头及正文读取之间重算单调时钟预算。在 `http.client` 的单次缓冲操作内部仍依赖 socket 超时，因此该预算不是绝对的墙钟时限。一次登录包含多个独立的 HTTP 请求。
- HTTP 200（含登出）遵循固定版本的缓冲响应契约，必须有唯一且合法的十进制 `Content-Length`。拒绝任何 `Transfer-Encoding`，包括合法的 chunked。正文仅接受缺失、空值或 `identity` 的 `Content-Encoding`。声明长度超过 16 MiB 时在读取正文前拒绝，读取中仍检查实际字节数。正文提前结束会报协议错误。
- HTTP 204 使用独立的无正文校验。接受缺失的 `Content-Length` 或 `Content-Length: 0`，拒绝 `Transfer-Encoding` 和已经可读的额外字节。204 按协议在响应头处结束，迟到的违规字节不作为下一条响应处理，连接立即关闭。
- 本轮通过本机 loopback HTTP 服务与 Mock 验证客户端。正式镜像、fnOS 目标设备、现有网关和真实任务的端到端行为尚未通过本客户端验证。WebUI 管理凭据的权限范围大于此客户端提供的调用范围。

## 官方源码依据

`release-5.3.2` 对应 `63f379494f2a95a49a977b235e5f48f06e883877`。

- `serializeResponse()` 为缓冲响应写入 `Content-Length`，其值为实际输出正文的字节数。客户端连接固定版本的 loopback API，使用 `http.client` 默认发送的 `Accept-Encoding: identity`，并按固定长度、未压缩的契约验收 HTTP 200。[HTTP 响应序列化器](https://github.com/qbittorrent/qBittorrent/blob/release-5.3.2/src/base/http/responseserialization.cpp)
- 登录启动 Cookie 会话。无数据的成功结果映射为 204，登出设置空字符串结果并清理会话，映射为 200。Web 应用从 WebUI 配置端口生成 Cookie 名称，使用根路径和 HttpOnly。Host/CSRF 校验可返回 401，未认证的受保护请求及封禁可返回 403。[认证控制器](https://github.com/qbittorrent/qBittorrent/blob/release-5.3.2/src/webui/api/authcontroller.cpp) · [Web 应用](https://github.com/qbittorrent/qBittorrent/blob/release-5.3.2/src/webui/webapplication.cpp)
- 版本端点返回 `QBT_VERSION` 和 `API_VERSION` 的纯文本，分别为 `v5.3.2` 和 `2.16.2`。[应用控制器](https://github.com/qbittorrent/qBittorrent/blob/release-5.3.2/src/webui/api/appcontroller.cpp) · [应用版本](https://github.com/qbittorrent/qBittorrent/blob/release-5.3.2/src/base/version.h.in) · [Web API 版本](https://github.com/qbittorrent/qBittorrent/blob/release-5.3.2/src/webui/webapplication.h)
- `info` 将 API Torrent ID 序列化为 `hash`，同时单独返回 `infohash_v1`、`infohash_v2` 和 `has_metadata`。`includeFiles=true` 仅在元数据就绪时添加 `files`。`files` 以 Torrent ID 查找，任务不存在为 404，元数据尚未就绪为 `[]`。[种子控制器](https://github.com/qbittorrent/qBittorrent/blob/release-5.3.2/src/webui/api/torrentscontroller.cpp) · [种子序列化](https://github.com/qbittorrent/qBittorrent/blob/release-5.3.2/src/webui/api/serialize/serialize_torrent.cpp)
