# Unraid Storage Worker 协议 v1

Worker 独立部署，负责提供 Unraid 的存储观测。接入真实观测后，Worker 是实际存储状态的权威，fnOS FPK 负责业务决策和任务编排。HTTPS Worker 默认返回模拟观测。Linux 真实观测可通过独立的一次性诊断或显式启用的 HTTPS observation 模式调用。FPK 默认仍使用自己的 MockStorageBackend。FPK 的入口和生命周期均未接入 Worker 客户端。

## HTTPS 和 mTLS

- 仅启用 TLS 1.3 及以上和 HTTP/1.1。Worker 使用服务端证书和私钥，对照通过 `-client-ca` 指定的独立信任库验证客户端证书链。部署时宜使用专门面向 FPK 客户端签发的 CA，在 observation 模式，客户端还须通过私有配置中的 leaf X.509 证书 SHA-256 指纹白名单。
- Python 显式指定 Worker 服务端 CA、客户端证书及私钥。连接主机必须与服务端证书 SAN 相符。客户端没有跳过校验的选项，也不会跟随重定向。
- Worker 默认监听 `localhost:9443`，启动必须提供全部证书材料。证书及配置使用仓库外的私有部署路径，测试证书运行时生成。
- Worker 在 TLS 握手前限制 16 个连接，超额连接关闭。TLS 握手至多 3 秒，请求头读取至多 3 秒，HTTP 请求读取和写入超时均为 5 秒，空闲超时为 10 秒。HTTP 头部由 Go 限制为配置值 8 KiB 加其内部缓冲余量。请求体上限为 0。收到 SIGINT 或 SIGTERM 后关闭监听，最多等待 5 秒让在途请求结束，然后关闭剩余连接。
- Python 默认套接字超时为 5 秒，请求各阶段和响应体读取按剩余预算收紧超时。系统 DNS 解析和标准库 HTTP 响应头解析不保证严格的端到端总时限。客户端只读取带有效 `Content-Length` 的 JSON，最大 64 KiB。

## 端点

HTTPS 成功响应都包含 `protocol_version: "v1"` 和 `mode`，其值为 `simulation` 或 `observation`。状态响应始终包含 `targets` 数组，空集合返回 `[]`。observation 的状态响应另含 `diagnostics` 数组，每项由 `storage_id` 和机器可读的 `code` 构成，无诊断时返回 `[]`。

| 方法与路径 | HTTP 200 响应 |
| --- | --- |
| `GET /v1/health` | 额外返回 `status: "ok"`，表示 API 可用。各存储目标的状态由状态端点提供。 |
| `GET /v1/storage/status` | 额外返回 `targets`，包含该模式的目标观测。模拟模式返回 `array`、`cache` 和 `active`。 |

仅接受上述字面的路径和 GET，请求查询及请求体必须为空。应用错误返回 JSON `{"protocol_version":"v1","error":{"code":"invalid_request","message":"..."}}`。400 表示无效请求，404 表示未知端点，405 表示已知端点的方法不受支持，500 表示响应生成失败。observation 模式返回 503 表示初次采集尚未完成（`observation_pending`）、最近采集失败（`observation_failed`）或快照已过期（`observation_stale`）。此时不附带旧数据。TLS 校验失败、连接过载及 HTTP 解析层错误可能在应用处理前发生，由传输层或 Go 标准库直接处理。应用响应使用 `application/json` 和 `Cache-Control: no-store`。

## 存储观测结构

| 字段 | 类型与约束 |
| --- | --- |
| `storage_id` | 唯一逻辑标识，匹配 `[a-z][a-z0-9_-]{0,63}` |
| `online`、`mounted`、`read_only`、`maintenance` | `boolean` 或 `null` |
| `mount_identity` | 不透明标识或 `null`。匹配 `[A-Za-z0-9._:-]{1,128}`，禁止公开真实挂载路径 |
| `total_bytes`、`free_bytes` | 整数或 `null`，范围 0 至 2⁵³−1 bytes。两者已知时要求 `free_bytes <= total_bytes` |
| `observed_at` | 必填 UTC 时间戳，格式 `YYYY-MM-DDTHH:MM:SSZ`，精度为秒 |

每条观测必须包含全部字段。`null` 表示未知，`false` 和 `0` 均为独立的已知值。Python 客户端最多接受 128 条观测，拒绝未知协议版本、重复字段、重复逻辑 ID 和与配置不同的模式。observation 模式要求配置完整的逻辑 ID 集合，缺失或额外目标、无效时间戳及无效诊断均导致快照拒绝。

`observed_at` 表示采集开始时间。observation 客户端默认允许最大年龄为 120 秒，拒绝未来观测。WorkerStorageBackend 对照私有配置验证每个预期挂载身份，规划器在一次规划中只读取一个快照。过期、未来、缺失、断线、TLS 或协议错误均以未知状态阻断规划。适配器当前不保留旧缓存。未来若新增历史显示，应明确标注过期并排除规划用途。

## 显式启用 HTTPS observation

以下参数仅用于授权部署。本轮测试使用本机回环和模拟观测。

```sh
storage-worker -mode observation -config "$private_config" \
  -tls-cert "$server_cert" -tls-key "$server_key" -client-ca "$client_ca" \
  -refresh-interval 60s -max-observation-age 120s
```

默认监听 `localhost:9443`。若需远程访问，由操作员显式配置 `-listen` 和网络隔离。模拟模式无需观测配置。生产配置复用一次性诊断的 `targets`，并增加 `allowed_client_fingerprints`，为 1 至 32 个不重复的 64 位十六进制 SHA-256 字符串数组，不含分隔符。指纹基于客户端 leaf 证书的 DER 编码。轮换可预先同时配置旧证书和新证书指纹，变更配置后重启。证书链、主机身份和 TLS 最低版本校验仍然启用。

单一后台采集器在启动后立即采集，完成后等待 `refresh-interval` 再开始下一次。HTTP 请求只读取已完成的快照。刷新期间可读取尚未过期的上一份快照。命令超时、执行失败或清单解析失败使服务拒绝上一份快照。目标级保护状态与诊断随完成的快照返回，可持续监视只读、维护或挂载错误。

某些文件系统 syscall 无法由 Go 的 context 强制中断。若采集阻塞，不会发起替代任务。快照在达到 `max-observation-age` 后被拒绝。退出时取消采集并关闭 HTTPS，HTTP 不等待阻塞的内核调用。需要运维监控长期无新鲜观测的情况。

## 本地测试与构建

在 `unraid-worker/` 下执行以下命令。构建目录使用本地临时目录。

```sh
go test ./...
go vet ./...
build_dir=$(mktemp -d)
CGO_ENABLED=0 GOOS=linux GOARCH=amd64 go build -o "$build_dir/storage-worker" ./cmd/storage-worker
```

模拟 HTTPS 启动参数为 `-listen`、`-tls-cert`、`-tls-key` 和 `-client-ca`。目标机只需要二进制与部署证书，无需安装 Go 或 Python。当前分支的验证范围为本地模拟和交叉编译。

## Linux 本地只读诊断

```sh
storage-worker -observe-once -config <私有配置文件>
```

此模式只向标准输出写出一个版本化 JSON 对象，包含 `protocol_version: "v1"`、`mode: "observation"` 和始终存在的 `targets` 数组。`diagnostics` 列出逻辑 ID 与机器可读代码，无诊断时为空数组。退出码 0 表示已输出快照，调用方仍须检查每个目标的状态与诊断。配置非法或程序无法完成时退出非零。此路径不会进入 HTTPS 启动流程。

私有配置为包含 `targets` 数组的 JSON 对象。每项需要 `storage_id`，可选 `maintenance` 布尔值用于操作员保护，省略时为 false。每项选择一种结构。

| 目标 | 私有字段 |
| --- | --- |
| Array | `array.data_disks` 非空数组，每项指定 `slot`、`mount_point`、`filesystem`、`uuid`。另传 `array.parity_slots` 整数数组，只列已分配校验槽。 |
| Cache、Active | 各自的 `mount` 对象包含 `mount_point`、`filesystem`、`uuid`。 |

挂载点须为规范化绝对路径且不能是根目录。支持 XFS、Btrfs、F2FS，UUID 使用标准带连字符格式，配置中不得重复。UUID 和 Array 成员 UUID 派生的汇总身份会出现在本地诊断结果中，应当作为私有输出保管。

### 判定和容量

- Array 首先要求 `mdState=STARTED`。按配置验证每个已分配槽位的 `rdevName.N`、`rdevStatus.N` 和 `rdevNumErrors.N`，并校验缺失和错误设备计数。未配置且未分配的槽位不因 `mdNumDisabled`、`mdNumInvalid` 变成阵列故障。额外的有效槽或非空设备分配令结果不可确认。
- `mdResync` 非零令 `maintenance=true`。独立目标的维护状态由操作员配置。真实 `read_only` 来自 Linux 文件系统统计，Array 在任一数据盘只读时报告只读。维护状态和只读状态独立，观测不到写入保护状态时禁止将结果视为健康。
- 固定命令只读调用 `mdcmd status` 与 `findmnt` 的内核 JSON 列表。每个命令有 3 秒时限和 1 MiB 输出上限。命令失败、超时及解析错误保留为未知并附诊断。不会用目录存在性作为挂载证据。
- 必须匹配精确挂载点、文件系统类型和 UUID 才打开目录获取容量。目录描述符的 Linux 挂载 ID 须与清单一致，然后才调用 `fstatfs`，避免卸载时误读根文件系统。可用容量使用 `f_bavail`。统计失败或越界时不发布部分容量。Array 汇总只包含配置中的数据盘，不能用来保证单文件可落盘。参见 [findmnt](https://man7.org/linux/man-pages/man8/findmnt.8.html) 和 [statfs](https://man7.org/linux/man-pages/man2/statfs.2.html)。

### 待实机核实

上阶段已在 Unraid 7.4.1 验证一次性命令、挂载身份、Array 容量及 F2FS 只读观测。本轮未在真实设备验证持续采集、长时间阻塞或证书轮换。容量读取没有事务级快照。FPK 默认页面继续使用模拟后端，接入真实页面前需完成现有 Unix Socket 的业务鉴权。
