# qBittorrent 任务与文件快照（Task 003B-2）

`fetch_torrent_snapshot(client)` 从已认证并核对版本的客户端获取一次完整的 `torrents_info(include_files=True)`。版本来自客户端的会话记录，`started_at` 和 `observed_at` 分别记录请求前和响应返回后的 UTC 时间。`parse_torrent_snapshot()` 接收同样的列表及显式版本和 UTC 时间，可以独立解析合成数据。两者支持 `v5.3.2 / 2.16.2`。

`TorrentSnapshot.tasks` 和 `TorrentTask.files` 是元组，四个模型均为冻结的 dataclass。有效的空列表产生空快照。任一任务不符合契约，或出现重复 API ID、重复完整 infohash 别名，都会抛出 `TorrentModelError` 并拒绝整批结果。传输、认证和 HTTP 错误沿用客户端异常。抓取过程中没有登录、登出或重试。

## 模型字段

| 模型 | 字段与语义 |
| --- | --- |
| `TorrentIdentity` | `api_id` 为 40 位。`infohash_v1` 为 40 位，`infohash_v2` 为 64 位，缺失的版本以 API 空字符串表示，模型映射为 `None`。十六进制统一小写，全零值拒绝。`kind` 和 `infohash_aliases` 分别提供标识类型和完整别名。 |
| `TorrentFile` | `index`、`name`、`size`、`progress`、`priority`。完整清单按 API 顺序使用从 0 开始的连续索引。大小是非负整数，进度是 `[0, 1]` 内的有限数值，优先级是 0–7 的整数，0 表示未选中。零字节文件有效，保留 API 原始进度。 |
| `TorrentTask` | `identity`、`name`、`state`、`has_metadata`，独立保留 `save_path`、`download_path`、`content_path`、`root_path`。路径保留 API 返回值，包括空字符串。`state_is_known` 用于识别已知状态，任意未知状态文本仍可观测。 |
| `TorrentTask` | `size`、`total_size`、`amount_left`、`completed`、`progress`。`size` 和 `completed` 对应 API 所选内容口径，`total_size` 对应种子总大小。无元数据时 `total_size=-1` 映射为 `None`。 |
| `TorrentTask` | `downloaded`、`uploaded`、`downloaded_session`、`uploaded_session`、`dlspeed`、`upspeed`、`ratio`、`time_active`、`seeding_time`。累计字节与会话字节独立，速率单位为字节每秒，时长单位为秒。`ratio=-1` 保留并由 `ratio_at_limit` 标明，表示无限大或达到客户端序列化上限。 |
| `TorrentTask` | `added_on`、`completion_on`、`last_activity` 使用 Unix 秒，`-1` 映射为 `None`。`last_activity` 可以来自最近的上传或下载，也可能回退为 `added_on`。 |
| `TorrentTask` | `files` 和 `file_state`。`no_metadata` 表示尚无元数据，预期省略 `files`。`available` 表示有元数据且返回了非空、连续索引的清单。`empty` 表示有元数据，但 `files` 为空，清单完整性无法确认。有元数据却缺少 `files` 时拒绝快照。 |
| `TorrentSnapshot` | `app_version`、`webapi_version`、`started_at`、`observed_at`、`tasks`。时间为 UTC 墙钟观测，请求结果可能随客户端状态变化。 |

所有核心字段需要显式提供。整数字段拒绝布尔值和小数。缺失字段不会填充为零。`selected_content_reported_complete` 基于适用状态下的任务进度和剩余字节，检查中、未知状态或缺少元数据时返回 `None`。`all_visible_files_reported_complete` 基于非空清单中每个文件报告的进度，包含未选中的文件。两者和 `file_state` 分别描述 API 观测。物理资源完整性需要独立的验证。

文件名保留原始 Unicode 字符串。`path_is_lexically_safe` 检查原始字符串能否作为以 `/` 分隔的相对路径。绝对路径、空分量、`.`、`..`、反斜杠、冒号及控制字符判为不可用，原字符串仍保留。NUL 和无法编码为 UTF-8 的文本拒绝解析。词法检查不访问文件系统，也不确定实际存储根、符号链接、权限或路径授权。任务名、文件名、路径、状态原文和 infohash 不进入默认 `repr`。模型异常只包含字段名及序号等固定诊断信息。

## 上游依据与边界

- libtorrent 2 下 API ID 有 v2 时为 v2 的前 40 位，否则为 v1。只带 v1 的 Magnet 获得 Hybrid 元数据后，qBittorrent 可以重建当前 API ID 索引。完整别名仅用于本快照内的歧义检测及后续匹配，当前 API ID 的有效范围是一次观测所见的任务身份。[infohash.cpp](https://github.com/qbittorrent/qBittorrent/blob/release-5.3.2/src/base/bittorrent/infohash.cpp) · [sessionimpl.cpp](https://github.com/qbittorrent/qBittorrent/blob/release-5.3.2/src/base/bittorrent/sessionimpl.cpp)
- `includeFiles` 仅在有元数据时附加文件信息。API 使用排除 padding 后的文件索引，和原始种子索引可能不同。可见文件大小总和可以与 `total_size` 不同。`piece_range` 描述分片区间，`availability` 观测可用性，`is_seed` 即使出现在接口说明中也不作为业务依据。它们不参与清单或物理完整性判断。[torrentscontroller.cpp](https://github.com/qbittorrent/qBittorrent/blob/release-5.3.2/src/webui/api/torrentscontroller.cpp) · [torrentinfo.cpp](https://github.com/qbittorrent/qBittorrent/blob/release-5.3.2/src/base/bittorrent/torrentinfo.cpp)
- 客户端根据实际存储位置计算 `content_path` 和 `root_path`，多文件没有公共根时 `root_path` 可以为空。检查中 `progress` 取检查进度。分享率和时间的特殊值按序列化语义处理。[torrentimpl.cpp](https://github.com/qbittorrent/qBittorrent/blob/release-5.3.2/src/base/bittorrent/torrentimpl.cpp) · [serialize_torrent.cpp](https://github.com/qbittorrent/qBittorrent/blob/release-5.3.2/src/webui/api/serialize/serialize_torrent.cpp) · [datetime.cpp](https://github.com/qbittorrent/qBittorrent/blob/release-5.3.2/src/base/utils/datetime.cpp)

快照范围为单次 HTTP 列表观测，沿用客户端 16 MiB 响应预算。原始种子元数据、持久身份、跨快照匹配、实际路径核验及数据完整性均留待后续任务。测试使用合成数据和 Mock。
