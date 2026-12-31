# Unraid Storage Worker 协议 v1

Worker 独立部署，负责提供 Unraid 的存储观测。接入真实观测后，Worker 是实际存储状态的权威，fnOS FPK 负责业务决策和任务编排。HTTPS Worker 固定返回模拟观测。真实观测仅用于独立的一次性 Linux 诊断。FPK 默认仍使用自己的 MockStorageBackend。FPK 的入口和生命周期均未接入 Worker 客户端。

## HTTPS 和 mTLS

- 仅启用 TLS 1.3 及以上和 HTTP/1.1。Worker 使用服务端证书和私钥，对照通过 `-client-ca` 指定的独立信任库验证客户端证书链。部署时宜使用专门面向 FPK 客户端签发的 CA，持有该 CA 可认证客户端证书的主体拥有读取权限。
- Python 显式指定 Worker 服务端 CA、客户端证书及私钥。连接主机必须与服务端证书 SAN 相符。客户端没有跳过校验的选项，也不会跟随重定向。
- Worker 默认监听 `localhost:9443`，启动必须提供全部证书材料。证书及配置使用仓库外的私有部署路径，测试证书运行时生成。
- Worker 在 TLS 握手前限制 16 个连接，超额连接关闭。TLS 握手至多 3 秒，请求头读取至多 3 秒，HTTP 请求读取和写入超时均为 5 秒，空闲超时为 10 秒。HTTP 头部由 Go 限制为配置值 8 KiB 加其内部缓冲余量。请求体上限为 0。收到 SIGINT 或 SIGTERM 后关闭监听，最多等待 5 秒让在途请求结束，然后关闭剩余连接。
- Python 默认套接字超时为 5 秒，请求各阶段和响应体读取按剩余预算收紧超时。系统 DNS 解析和标准库 HTTP 响应头解析不保证严格的端到端总时限。客户端只读取带有效 `Content-Length` 的 JSON，最大 64 KiB。

## 端点

HTTPS 成功响应都包含 `protocol_version: "v1"` 和 `mode: "simulation"`。状态响应始终包含 `targets` 数组，空集合返回 `[]`。

| 方法与路径 | HTTP 200 响应 |
| --- | --- |
| `GET /v1/health` | 额外返回 `status: "ok"`，表示 API 可用。各存储目标的状态由状态端点提供。 |
| `GET /v1/storage/status` | 额外返回 `targets`，包含模拟 `array`、`cache` 和 `active` 的观测。 |

仅接受上述字面的路径和 GET，请求查询及请求体必须为空。应用错误返回 JSON `{"protocol_version":"v1","error":{"code":"invalid_request","message":"..."}}`。400 表示无效请求，404 表示未知端点，405 表示已知端点的方法不受支持，500 表示响应生成失败。TLS 校验失败、连接过载及 HTTP 解析层错误可能在应用处理前发生，由传输层或 Go 标准库直接处理。应用响应使用 `application/json` 和 `Cache-Control: no-store`。

## 存储观测结构

| 字段 | 类型与约束 |
| --- | --- |
| `storage_id` | 唯一逻辑标识，匹配 `[a-z][a-z0-9_-]{0,63}` |
| `online`、`mounted`、`read_only`、`maintenance` | `boolean` 或 `null` |
| `mount_identity` | 不透明标识或 `null`。匹配 `[A-Za-z0-9._:-]{1,128}`，禁止公开真实挂载路径 |
| `total_bytes`、`free_bytes` | 整数或 `null`，范围 0 至 2⁵³−1 bytes。两者已知时要求 `free_bytes <= total_bytes` |
| `observed_at` | 必填 UTC 时间戳，格式 `YYYY-MM-DDTHH:MM:SSZ`，精度为秒 |

每条观测必须包含全部字段。`null` 表示未知，`false` 和 `0` 均为独立的已知值。Python 客户端最多接受 128 条观测，拒绝未知协议版本、模式、重复字段和重复逻辑 ID。它保留时间戳及 `StorageStatus` 对象，缺失目标不会添加默认状态。HTTP、TLS、超时及格式错误以异常报告。未来适配器接入规划器时应将失败、缺失、过期和不可验证的观测作为未知，并利用现有阻断规则。当前客户端拒绝来自 HTTPS 的 `observation` 模式。

调用方以带时区的当前时间和私有策略判断新鲜度。`observed_at` 早于当前时间减去最大观测年龄时视为过期，晚于当前时间加允许的时钟偏差时视为未来值。两侧边界均包含，默认允许的未来偏差为零。Python 的 `WorkerObservation.is_fresh` 提供此纯判断。`observed_at` 表示采集开始时间。未来适配器收到断线、协议错误、过期或未来观测时必须转为未知并阻止写入。最近一次成功快照仅可带过期标记显示，不能授予写入资格。

## 本地测试与构建

在 `unraid-worker/` 下执行以下命令。构建目录使用本地临时目录。

```sh
go test ./...
go vet ./...
build_dir=$(mktemp -d)
CGO_ENABLED=0 GOOS=linux GOARCH=amd64 go build -o "$build_dir/storage-worker" ./cmd/storage-worker
```

Worker 启动参数为 `-listen`、`-tls-cert`、`-tls-key` 和 `-client-ca`。目标机只需要二进制与部署证书，无需安装 Go 或 Python。当前分支的验证范围为本地模拟和交叉编译。

## Linux 本地只读诊断

```sh
storage-worker -observe-once -config <私有配置文件>
```

此模式只向标准输出写出一个版本化 JSON 对象，包含 `protocol_version: "v1"`、`mode: "observation"` 和始终存在的 `targets` 数组。有异常或保护状态时，`diagnostics` 列出逻辑 ID 与机器可读代码。退出码 0 表示已输出快照，调用方仍须检查每个目标的状态与诊断。配置非法或程序无法完成时退出非零。此路径不会进入 HTTPS 启动流程。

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

在隔离 Unraid 7.4.1 环境确认命令安装路径、`findmnt` 的 UUID/ID 列、`mdcmd` 键名和槽位配置。逐盘核对槽位与挂载 UUID 的对应关系，验证阵列启停、同步和独立目标只读恢复。容量读取没有事务级快照，内核统计也可能随设备故障阻塞。接入 FPK 前需确定新鲜度配置及故障保护，并验证证书轮换和隔离权限。
