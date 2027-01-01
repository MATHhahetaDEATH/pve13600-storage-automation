# Storage Worker 部署准备

当前允许在 fnOS 上由专用包用户独立运行只读诊断。网页及生命周期继续使用模拟后端。Unraid 启动草案尚未安装或启用。

## fnOS 私有部署配置

fnOS 将 `TRIM_PKGETC` 定义为应用配置目录。把私有配置放在其下的 `storage-private/`，由应用包用户 `pvestorage_lab` 拥有，目录模式为 `0700`。目录和文件均应通过受控部署创建，勿存放于 FPK 的 `target`、静态网页目录或仓库。升级脚本不复制或重写该目录。实际跨版本保留行为需在隔离 fnOS 上验证。[环境变量](https://developer.fnnas.com/docs/core-concepts/environment-variables/) · [应用框架](https://developer.fnnas.com/docs/core-concepts/framework/)

| 私有文件 | 用途 |
| --- | --- |
| `backend.json` | 版本化配置 |
| `server-ca.pem` | Worker 服务端证书的信任根 |
| `client.pem` | FPK 客户端证书链 |
| `client.key` | 无交互口令的客户端私钥 |

文件由包用户拥有，权限 `0400` 或 `0600`，使用普通单链接文件。诊断拒绝符号链接、硬链接、未知或重复配置字段。凭据通过已核验的文件描述符加载。Worker 仍执行 CA、SAN 和客户端指纹校验。

全新安装在私有子目录缺失时可运行模拟诊断。显式配置模拟模式只允许 `{"schema_version":1,"mode":"simulation"}`。真实模式必须同时使用 `--mode observation` 和观察配置。任何缺失、权限不符、模式不符、连接或协议失败都会拒绝真实观测。

下例仅为 JSON 格式示意，域名与身份值均为占位数据。配置目标集合须与 Worker 返回的完整目标集合一致。独立目标用预期文件系统 UUID，Array 用独立核验成员后得到的汇总身份。不要从未验证的运行时响应自动填入信任配置。

```json
{
  "schema_version": 1,
  "mode": "observation",
  "worker": {
    "host": "worker.example.invalid",
    "port": 9443,
    "timeout_seconds": 5,
    "max_observation_age_seconds": 120
  },
  "targets": {
    "array": "verified-array-identity",
    "cache": "verified-cache-identity",
    "active": "verified-active-identity"
  }
}
```

`timeout_seconds` 为 1 至 30，最大年龄为 1 至 3600 秒。整数类型严格校验。部署人员在受控本地执行环境中以 `pvestorage_lab` 身份运行，并保留 fnOS 提供的两个目录变量。命令不会自行提升或切换用户。

```sh
python3.11 "$TRIM_APPDEST/server/storage_diagnose.py" --mode observation
```

输出仅含模式、结果和汇总计数。0 表示所有配置目标通过规划保护检查，1 表示保护阻断或观测不可用，2 表示配置或执行身份错误。只读或维护中的 Active 返回阻断是预期行为。诊断不会输出主机名、配置路径、UUID、原始 Worker 诊断或凭据。

## fnOS 网关身份与业务授权

截至 2027-01-01，官方文档说明统一网关先校验 fnOS 会话，再经 Unix Socket 转发 `X-Trim-Userid`、`X-Trim-Isadmin`、`X-Trim-Username`。业务授权仍由应用执行。应用入口的 `allUsers=false` 和 `control.accessPerm=readonly` 用于控制入口可见性和设置行为。公开文档未确认客户端同名头的清理细节，也未指定可依赖的本地网关进程 UID/GID。当前 `0666` Socket 不能证明连接来自网关。[统一网关](https://developer.fnnas.com/docs/core-concepts/gateway-registration/) · [应用入口](https://developer.fnnas.com/docs/core-concepts/app-entry/)

最小方案是先保留 CLI。若需开放真实只读页面，先确认网关具有可区分、稳定的本地身份，限制 Socket 和父目录访问，再在 Linux 用 `SO_PEERCRED` 校验被接受连接的本地对端。对端身份与登录用户是两层检查。只有验证网关会清除或覆盖客户端身份头后，应用才可使用经已验证网关提供的 UID 和管理员标记，首版只允许管理员读取。缺失、重复或非法身份头拒绝。若平台无法提供可信网关边界，则继续保留 CLI，直到可独立认证的方案获审查。

隔离 fnOS 验证步骤，使用临时测试路由和合成数据，不记录令牌或真实用户明细。

1. 分别用未登录、普通用户和管理员会话验证访问结果。普通用户直接访问 URL 时也应被业务层拒绝。
2. 用普通会话发送伪造管理员值、大小写变体和重复头，确认后端仅得到规范化的网关身份或直接拒绝。
3. 从其他本机账户直连测试 Socket，确认文件权限和对端校验均能拒绝。记录网关 UID/GID 是否独有，并在重启、升级、网关进程重启后复测。
4. 检查诊断与 FPK 升级。用占位配置替换包资源，核对 `TRIM_PKGETC` 的内容、属主和权限。缺失、无效、mTLS 拒绝、Worker 离线时，显式 observation CLI 应以非零退出，网页仍保持模拟。

## Unraid 两进程部署草案

Unraid 7.4.1 的实机权限测试显示，普通账户能执行 `mdcmd status`，但在现有权限下无法获取 Array XFS UUID，也无法打开独立 F2FS 根目录。由 root 管理的独立采集器保留既有只读 LinuxObserver。HTTPS 以专用非 root 账户运行，它只需要读取 TLS 配置、证书和快照。它不持有采集配置或底层磁盘权限。不修改 ACL、设备权限或磁盘组成员。

| 位置 | 使用者与权限 |
| --- | --- |
| `releases/<release>/storage-worker` | 管理员核验和管理的静态二进制，服务账户可执行，两个进程各自运行 |
| `collector-private/observer.json` | 目标、槽位、挂载点和 UUID，root 所有，文件 `0600` 或 `0400`，目录仅 root 可进入 |
| `tls-private/` | `authorization.json`、`server.pem`、`server.key`、`client-ca.pem`。管理员维护，服务账户仅可读。授权 JSON 只含客户端 leaf 指纹数组 |
| `/run/pvestorage-observer/` | 管理员创建，`root:专用服务组`、`0750`。采集器原子发布 `snapshot.json`，`root:专用服务组`、`0640`。采集锁仅 root 可用 |
| 日志和启动引导 | 两个进程各自输出到受限监督器日志。持久引导不含私钥、UUID 或私有配置，不把日志写到启动设备 |

持久材料放在有 Unix 权限的私有部署卷。引导先核对卷身份再打开配置和日志，避免未挂载时访问底层目录。F2FS 观测目标保持原只读权限。获批后可用 Unraid 的 `config/go` 接入本机监督器，开机时仅复制或引用已核验的引导。实际持久引导需另行审批。[Unraid 启动设备权限](https://docs.unraid.net/unraid-os/system-administration/secure-your-server/secure-your-boot-drive/) · [Unraid 启动流程](https://docs.unraid.net/unraid-os/troubleshooting/common-issues/boot-and-startup-failures/)

### 启动

1. 管理员创建专用非 root 用户及专用组，预置 `/run/pvestorage-observer` 的属主、组及模式。生产快照目录必须是 `/run` 的直接子目录；若使用别名，两进程都需显式给出相同的 `-snapshot-dir`。
2. 以 root 通过监督器前台启动本地采集进程。它只接受采集配置和运行目录参数。去掉旧合并配置中的 `allowed_client_fingerprints`。
3. 以专用账户通过另一监督项启动 HTTPS。默认仅监听 `localhost:9443`。合成测试覆盖的启动脚本会传入以下 TLS 专用参数，不传采集配置。远程绑定及防火墙规则另行批准。

```sh
# 管理员批准并预置目录后，由 root 监督项执行
storage-worker -mode collector -config "$collector_config" \
  -snapshot-gid "$service_gid" -refresh-interval 60s

# 由非 root 监督项执行
storage-worker -mode observation -tls-config "$tls_config" \
  -snapshot-gid "$service_gid" -max-observation-age 120s \
  -tls-cert "$server_cert" -tls-key "$server_key" -client-ca "$client_ca"
```

### 停止、恢复、升级与回滚

- 监督器向确定的进程发送 SIGTERM 并回收。HTTPS 可与采集器独立退出或重启。单独停止采集器后，现有快照仅在有效期内可读；启动新采集器会先覆盖为 pending。
- 单一采集器持有内核文件锁。进程仍挂在内核调用时不得启动替代实例。异常退出采用有限退避和告警。若磁盘效应使采集失败，发布不含健康数据的失败记录。发布失败时尝试撤下旧快照；目录不可用时 HTTPS 按无效或缺失处理，否则快照仍受有效期限制。
- 升级前分别停止两项服务，核验二进制版本和私有配置，按对应版本同时切换两项入口。回滚时恢复一组兼容的二进制和配置，不继承新格式的快照。不要通过放宽快照权限来恢复可用性。
- 客户端证书轮换只修改 TLS 私有授权文件，可在过渡期同时授权新旧 leaf 指纹。重新启动 HTTPS 后验证撤销旧指纹。采集器不需要接触证书。
- 首次实机验收需核对服务账户无法读取采集配置、无法写入或替换快照、无权访问受保护的挂载点；随后验证冷启动、采集器退出或阻塞、新鲜度、滚动恢复及证书轮换。这些步骤尚未在生产设备执行。
