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
4. 检查诊断与 FPK 升级。用占位配置替换包资源，核对 `TRIM_PKGETC` 的内容、属主和权限。缺失、无效、mTLS 拒绝、Worker 离线时，explicit observation CLI 应以非零退出，网页仍保持模拟。

## Unraid 持久化布局与最小权限

使用由管理员选择、独立于被观测目标启停的私有持久 Unix 文件系统。先核对其挂载身份再读启动配置或打开日志，避免未挂载时写入底层目录。只读 F2FS 目标不承担部署或日志存储。

| 逻辑位置 | 约束 |
| --- | --- |
| `releases/<release>/storage-worker` | 经核验的 Linux amd64 静态二进制，版本目录由管理员拥有并可供服务账户执行，服务不可改写 |
| `private/current/` | `observer.json`、`server.pem`、`server.key`、`client-ca.pem`。由管理员维护，专用账户和组只读，建议目录 `0750`、文件 `0640`，有独立备份与轮换流程 |
| 运行期凭据与日志 | 监督器持有单实例及进程句柄，日志通过 stdout/stderr 收集，限制访问和保留周期，禁止将诊断或日志发布到仓库 |
| 启动引导 | 经批准后才在 Unraid 的 `config/go` 加入无凭据的引导。若引导文件在启动设备上，按官方说明暂存到可执行位置后再运行。不把密钥、日志或活跃配置存到启动设备 |

[Unraid 启动设备权限](https://docs.unraid.net/unraid-os/system-administration/secure-your-server/secure-your-boot-drive/) · [Unraid 启动流程](https://docs.unraid.net/unraid-os/troubleshooting/common-issues/boot-and-startup-failures/)

专用非 root 服务账户起步需要读取其私有配置及证书，执行固定的 `mdcmd status`、`findmnt`，读取挂载和进程 fdinfo，并对指定挂载目录执行只读打开和 `fstatfs`。TLS 使用非特权端口。Unraid 7.4.1 实机结果未涵盖非 root 权限矩阵。尤其要测 `mdcmd status` 是否受限，以及 `findmnt` 在缺少原始设备读取权限时能否交付 UUID。以合成数据逐项验证，权限不够时停留在未就绪或未知状态。若必须增加权限，先设计只返回定型只读观测的受限机制及单独审查，避免整个 Worker 提权或授予广泛的磁盘访问。

### 启停、故障和轮换草案

1. **启动**。管理员核对部署卷、版本摘要、私有目录权限和证书链，再由经过批准的单实例监督器以专用账户前台运行 `unraid-worker/deploy/run-observation.sh "$release_dir" "$private_dir"`。默认只监听 `localhost:9443`。此草案仅检查入口和材料可用性并 `exec` Worker。远程监听及防火墙范围需独立批准。
2. **停止与异常恢复**。监督器向其持有的进程发送 SIGTERM，等待 HTTP 退出并回收进程。异常退出采用有上限的退避和告警。遇内核阻塞，禁止在原进程尚存时反复启动替代实例。将 mTLS 状态端点的新鲜快照作为可用条件。进程仍在运行但快照过期应告警。
3. **升级与回滚**。管理员离线暂存新版本，核对摘要并保留旧版本。先停止旧进程，再切换监督器的 release 路径，启动并核对 mTLS 和完整观测。若失败，停止新进程并恢复上一组 release 和相容的私有配置。配置与证书均不随二进制覆盖。
4. **轮换**。新证书先在隔离环境校验 SAN、链和用途。客户端轮换可暂时同时授权新旧 leaf 指纹，换完后撤销旧指纹并重启。服务端换 CA 时先让客户端信任经过审核的过渡信任根，再切换服务端证书。切换后重新验证旧证书及未授权客户端被拒。
5. **持久化**。架构师批准后再选择本机监督器及启动钩子。验证冷启动、部署卷缺失、阵列启停、绑定冲突、失败退避与回滚。引导只有在明确启用且部署目录身份正确时才启动，不能因为本次推送而自动生效。
