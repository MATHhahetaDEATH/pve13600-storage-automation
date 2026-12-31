# Unraid Storage Worker 协议 v1

Worker 独立部署，负责提供 Unraid 的存储观测。接入真实观测后，Worker 是实际存储状态的权威，fnOS FPK 负责业务决策和任务编排。当前 Worker 固定返回模拟观测，FPK 默认仍使用自己的 MockStorageBackend。FPK 的入口和生命周期均未接入 Worker 客户端。

## HTTPS 和 mTLS

- 仅启用 TLS 1.3 及以上和 HTTP/1.1。Worker 使用服务端证书和私钥，对照通过 `-client-ca` 指定的独立信任库验证客户端证书链。部署时宜使用专门面向 FPK 客户端签发的 CA，持有该 CA 可认证客户端证书的主体拥有读取权限。
- Python 显式指定 Worker 服务端 CA、客户端证书及私钥。连接主机必须与服务端证书 SAN 相符。客户端没有跳过校验的选项，也不会跟随重定向。
- Worker 默认监听 `localhost:9443`，启动必须提供全部证书材料。证书及配置使用仓库外的私有部署路径，测试证书运行时生成。
- Worker 在 TLS 握手前限制 16 个连接，超额连接关闭。TLS 握手至多 3 秒，请求头读取至多 3 秒，HTTP 请求读取和写入超时均为 5 秒，空闲超时为 10 秒。HTTP 头部由 Go 限制为配置值 8 KiB 加其内部缓冲余量。请求体上限为 0。收到 SIGINT 或 SIGTERM 后关闭监听，最多等待 5 秒让在途请求结束，然后关闭剩余连接。
- Python 默认套接字超时为 5 秒，请求各阶段和响应体读取按剩余预算收紧超时。系统 DNS 解析和标准库 HTTP 响应头解析不保证严格的端到端总时限。客户端只读取带有效 `Content-Length` 的 JSON，最大 64 KiB。

## 端点

所有成功响应都包含 `protocol_version: "v1"` 和 `mode: "simulation"`。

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

每条观测必须包含全部字段。`null` 表示未知，`false` 和 `0` 均为独立的已知值。Python 客户端最多接受 128 条观测，拒绝未知协议版本、模式、重复字段和重复逻辑 ID。它保留时间戳及 `StorageStatus` 对象，缺失目标不会添加默认状态。HTTP、TLS、超时及格式错误以异常报告。未来适配器接入规划器时应将失败、缺失、过期和不可验证的观测作为未知，并利用现有阻断规则。

## 本地测试与构建

在 `unraid-worker/` 下执行以下命令。构建目录使用本地临时目录。

```sh
go test ./...
go vet ./...
build_dir=$(mktemp -d)
CGO_ENABLED=0 GOOS=linux GOARCH=amd64 go build -o "$build_dir/storage-worker" ./cmd/storage-worker
```

Worker 启动参数为 `-listen`、`-tls-cert`、`-tls-key` 和 `-client-ca`。目标机只需要二进制与部署证书，无需安装 Go 或 Python。当前分支的验证范围为本地模拟，不包含生产部署。

## 下一阶段观测接入

先在隔离 Linux 测试环境接入只读观测提供者。用私有配置将逻辑 ID 映射到允许的挂载点，验证当前挂载身份和只读状态后再读取容量。身份、容量或维护信号无法确认时返回未知。为 FPK 适配器定义最大观测年龄及故障恢复策略，并核验 Array 各物理文件系统的容量含义。完成证书签发和轮换、客户端授权及重复观测测试后，再评估独立的执行协议。
