# Storage Worker 部署说明

fnOS 上由专用包用户独立运行只读诊断。网页及其生命周期使用模拟后端。Unraid 持久部署由操作员显式启用，002D-6 的冷启动和阵列生命周期仍待实机验收。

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

## Unraid 双进程部署

root 监督器在 `/run` 运行，启动 root 只读采集器与专用账户 HTTPS Worker。监督器只接受 root 本地生命周期请求。HTTPS 仍使用协议 v1、TLS 1.3、mTLS 和客户端 leaf 指纹授权。Cache 部署卷固定使用 Btrfs。运行中的 Worker 从 tmpfs 启动，工作目录、配置、证书和快照均位于 `/run`。

| 目录 | 内容和权限 |
| --- | --- |
| `/boot/config/pvestorage-worker/` | `boot-worker.sh`、`storage-supervisor`、`worker-event.sh`、`settings.json`、可选空文件 `enabled`。引导与挂载身份、账号和地址参数，无 TLS 材料。限制启动盘本地及网络访问。 |
| `<Cache挂载点>/.pvestorage-worker/` | 本地部署根及所有子目录 `root:root 0700`。 |
| `binaries/<修订>/storage-worker` | `root:root 0700`。 |
| `collectors/<修订>/observer.json` | `root:root 0600`，采用协议文档中的采集配置，至少一个目标。 |
| `tls/<修订>/` | `authorization.json`、`server.pem`、`server.key`、`client-ca.pem`，均为 `root:root 0600`。 |
| `releases/<版本>.json`、`selection.json` | `root:root 0600`。版本清单组合三个独立修订，选择文件记录当前及可选上一版本。 |
| `/run/pvestorage-worker/` | 独立 64 MiB tmpfs，`exec,nosuid,nodev`，挂载根为 `root:root 0711`。引导暂存、引导二进制、控制文件和日志均位于此处。 |
| `/run/.pvestorage-worker-bootstrap/` | 父 tmpfs 上的 `root:root 0700` 目录，保存引导锁和当前挂载 ID。 |
| `/run/pvestorage-worker/version-*/` | `root:服务组 0710`。二进制 `0550`、TLS 文件 `0640`，采集配置 `root:root 0600`。候选材料校验完成后通过目录 rename 发布。 |
| `/run/pvestorage-managed-snapshot/` | 直接位于原有 `/run`，`root:服务组 0750`。快照 `0640`，另有 root 专用采集锁。 |

### 安装和启用

1. 在开发机从已审查的提交构建，再经受控渠道交给 Unraid 操作员。先确认旧临时 Worker 已停止。

   ```sh
   cd unraid-worker
   CGO_ENABLED=0 GOOS=linux GOARCH=amd64 go build -trimpath -o ../build/storage-worker ./cmd/storage-worker
   CGO_ENABLED=0 GOOS=linux GOARCH=amd64 go build -trimpath -o ../build/storage-supervisor ./cmd/storage-supervisor
   ```

2. 操作员在阵列运行时核对下列清单中的 `TARGET`、`FSTYPE=btrfs`、`UUID` 与 `SOURCE`，并独立确认 Cache 设备。`device` 填清单中精确的 `SOURCE`（包括存在时的 Btrfs 子卷后缀）。只有确认卷身份后才用 `install -d -o root -g root -m 0700` 创建上表所列部署根与子目录，使用 `install -o root -g root -m 0700` 或 `0600` 安装对应文件。操作员创建材料时同样需要确认 Cache 已挂载。监督器会再次核对精确挂载记录、打开目录的 Linux mount ID 和 Btrfs 类型，并通过目录描述符读取同一挂载上的材料。

   ```sh
   findmnt --kernel --list --json --output ID,TARGET,FSTYPE,UUID,SOURCE
   ```

3. 在 Unraid 的 **Shares → User Shares / Disk Shares** 检查部署目录及承载该目录的 Cache 池。即使名称以点开头，也需要证明目录没有作为用户共享导出、Cache 磁盘共享没有导出、没有父目录或自定义 Samba 共享覆盖部署路径。以 `testparm -s` 核对实际加载的共享路径，并从 SMB 客户端用 `smbclient -L "$server" -U "$account"` 检查列表。对相关可达共享实际直查私有目录，测试匿名、普通和具有日常写权限的 SMB 用户。部署目录应不可见且无法列出、读取或写入。检查 NFS 或其他共享配置是否也覆盖该目录。用 `stat` 和本机专用账号核对 POSIX 权限。任何检查失败时先修复共享配置并复测。

4. 建立首个清单和 `selection.json`。以下清单以 `releases/r1.json` 为例。将每个占位值换为对应已核验文件的完整小写 `sha256sum`，使用原子重命名发布文件。二进制上限 16 MiB，各配置与证书上限 64 KiB。每次暂存预留最大材料空间加 4 MiB，且要求至少 16 个空闲 inode。清单与材料的信任来源为本机操作员和私有目录权限。

   ```json
   {
     "schema": 1,
     "binary": "b1",
     "collector": "c1",
     "tls": "t1",
     "sha256": {
       "storage-worker": "<sha256>",
       "observer.json": "<sha256>",
       "authorization.json": "<sha256>",
       "server.pem": "<sha256>",
       "server.key": "<sha256>",
       "client-ca.pem": "<sha256>"
     }
   }
   ```

   初始 `selection.json` 使用 `{"current":"r1"}`。现有修订和清单应作为不可变材料管理。服务运行期间由 `upgrade` 和 `rollback` 写入 `selection.json`。

5. 在启动盘引导目录准备 `settings.json`，填写独立核验的挂载信息和为 `pvestorage-worker` 预留的数值 UID/GID（均须为 100–65533）。`deployment_inode` 是部署根的必填数值 inode。先确认部署根为管理员创建的普通目录，属主为 `root:root`，模式为 `0700`，与 Cache 根位于同一 Btrfs 子卷。然后用 `stat -c '%i' -- "$cache_mount/.pvestorage-worker"` 记录 inode。Cache 根允许沿用 Unraid 的 `nobody:users 0777`。父目录可写意味着目录项仍可能被重命名或替换。监督器通过描述符读取固定路径，只接受已核验子卷中的配置 inode，并在发布暂存版本和提交持久选择前复核路径。更新已有部署时，将核验后的 inode 写入设置，并重新计算引导中的设置和监督器摘要。恢复到新目录时，需先独立核验恢复内容再更新 inode。以下是占位示例。监督器检查 `/etc/passwd`、`/etc/group`、`/etc/shadow`，发现同名、同号、组成员冲突或未由本次开机创建的账号就拒绝启动。它使用 `/usr/sbin/groupadd` 和 `/usr/sbin/useradd` 创建无 home、锁定密码、`/bin/false` 的账号，HTTPS 进程清空附加组。依赖 Unraid 的本地账户表在冷启动时还原为未创建状态。

   ```json
   {"mount":"/mnt/example-cache","device":"/dev/example","uuid":"00000000-0000-0000-0000-000000000001","deployment_inode":123456,"uid":12345,"gid":12345,"listen":"127.0.0.1:9443"}
   ```

6. 安装引导文件后，对照可信构建记录核对它们的 SHA-256。操作员在自己的 `/boot/config/go` 中把以下调用置于启动 `emhttpd` 之前。三个参数是**核验后固定下来的**小写摘要，按二进制、设置、事件脚本的顺序。启动盘及 `config/go` 是本机 root 信任边界。引导复制并校验这三项，仅在存在普通文件 `enabled` 时安装独立事件脚本、启动监督器。确认以上步骤后，操作员创建空的 `enabled` 文件来显式启用。引导入口建立在 Unraid 的事件分发和启动顺序上，实际系统仍需验收。[Unraid 启动文档](https://docs.unraid.net/unraid-os/troubleshooting/common-issues/boot-and-startup-failures/) · [Unraid 事件分发源码](https://github.com/unraid/webgui/blob/master/sbin/emhttp_event)

   ```sh
   /bin/bash /boot/config/pvestorage-worker/boot-worker.sh \
     '<supervisor-sha256>' '<settings-sha256>' '<event-script-sha256>' \
     || logger -t pvestorage-worker 'Worker bootstrap failed'
   ```

   Unraid 的 `/run` 可以保持 `noexec`。引导在父 `/run` 上取得锁，核对目标路径未挂载且为空后挂载专用 tmpfs，再在其中暂存并执行监督器。重复引导仅复用当前开机中已登记的挂载，并核对挂载点、选项、属主、权限和可用空间。遇到符号链接、未知挂载、叠加挂载或非空旧目录会退出。引导出错时会清理本次临时文件，并尝试普通卸载本次新建的挂载。若卸载因占用失败，保留挂载供排查。现有部署升级引导脚本及监督器后，更新引导中的二进制摘要，并在下次开机应用。

### 运行、停止和故障恢复

阵列的 `disks_mounted` 发布启动请求。`stopping` 和 `unmounting_disks` 发布停止请求。独立插件目录为 `/usr/local/emhttp/plugins/pvestorage-worker/event/`。事件脚本向 `/run` 提交原子请求，锁竞争的等待预算为 200 毫秒。监督器每 100 毫秒检查请求。手动停止后，同一挂载周期的重复 mounted 事件不会启动服务。若停止与重新挂载紧邻，停止序号要求先回收旧进程，再启动。

```sh
ctl=/run/pvestorage-worker/storage-supervisor
"$ctl" status
"$ctl" stop
"$ctl" start
```

`start`、`stop` 可重复执行。`start` 只有在本开机周期收到了挂载事件才被接受。切换请求等待最多约 18 秒，停止等待最多约 8 秒。CLI 报告等待超时时，请求仍可能在处理，查看 `status`。`status` 的 `collector_process` 与 `https_process` 表示监督器持有的进程仍存在，`https_listening` 表示 HTTPS 成功初始化并绑定了自己的监听器。使用授权 mTLS 客户端访问 `/v1/health` 或运行 fnOS 诊断，验证对端实际能连接。`snapshot` 单列新鲜度和失败原因，`all_targets_ready` 单列是否全部在线、已挂载、可写且无维护或诊断阻断。HTTPS 监听、快照新鲜和策略允许是三项独立验收。`status` 的退出码为 0（运行）、3（停止或监督器缺失）、1（启动中、故障或停止尚未完成）。

监督器用自己创建的子进程句柄发信号和回收进程，无需从 PID 文件恢复身份。两子进程继承监督器的 flock，原进程退出前无法启动第二个监督器。采集器另持有既有采集锁。监督器先向采集器发 SIGTERM，随后向 HTTPS 发 SIGTERM。HTTPS 六秒后仍未退出才发 SIGKILL。采集器只发 SIGTERM，以便它保留锁并等待现有只读系统命令或内核调用返回。遇到 `worker_not_reaped` 或 `deployment_io_pending`，保留锁，核查本机内核日志、挂载及进程状态，待阻塞解除后再次检查 `status`。内核无法解除阻塞时按设备维护流程处理，必要时安排重启。不要删除锁、强杀采集器绕过等待，或使用另一个版本启动替代采集。

每个子进程的连续监督期共允许三次异常启动或退出，前两次分别等待约 1 秒和 2 秒。超过预算停止这一对 Worker。查看 `/run/pvestorage-worker/supervisor.log`，该文件约 24 KiB 截断重用，只写入简短生命周期错误。修复后发 `stop` 再发 `start`。如监督器异常退出，Worker 的父进程管道会触发同样的退出流程。等待旧租约释放后，以 root 从 `/run` 重新运行引导或前台执行 `"$ctl" serve`。连续重启监督器会重置重试预算，避免循环调用。手动前台诊断存储时可在受控本机运行 `storage-worker -observe-once -config "$private_observer_config"`，妥善保管含挂载身份的输出。

停用时先删除启动盘空的 `enabled` 标记，并移除本插件的三个事件文件，再执行 `"$ctl" stop` 并确认两子进程均已退出。安排正常重启以释放驻留监督器和专用 tmpfs。若停止超时，按上述阻塞恢复流程处理。重启后确认 `/run/pvestorage-worker` 没有挂载。Cache 材料保留供重用，重新启用可按引导步骤重启。

### 升级、回滚和证书轮换

```sh
ctl=/run/pvestorage-worker/storage-supervisor
"$ctl" upgrade r2        # 运用已安装的 releases/r2.json
"$ctl" rollback          # 切换到 selection.json 的 previous
"$ctl" rollback r1       # 指定保留的版本
```

先发布独立的候选修订与新版本清单。监督器对文件类型、模式、属主、链接、大小、内容摘要及配置兼容性做校验，以服务 UID 检查 TLS 配置与服务端证书和私钥。校验在回收旧进程之前完成。候选版本启动后有 75 秒通过健康检查。两个进程须已启动，HTTPS 须已监听，当前候选采集器须发布有效且新鲜的真实观测快照。`pending`、`failed`、`invalid` 和 `stale` 均阻止提交。只读或维护目标允许通过此检查。监督器在本地读取受保护的快照，端到端 mTLS 仍由授权客户端验证。

健康条件持续满足就绪窗口后，监督器重新核验 Cache 并原子提交 `selection.json`，保留上一版本名。健康检查超时、候选进程达到失败上限或选择文件提交失败时，从保留在 `/run` 的旧版本尝试恢复。若没有旧运行版本，监督器回收候选进程后进入 `failed`，保留原持久选择，等待操作员再次发出请求。CLI 的等待上限仍为约 18 秒，可用 `status` 查看后续进度。每次切换使用全新快照，线上会有短暂中断或返回 503。若切换过程中 Cache I/O 不返回，超时状态会保留事务与单实例保护。遇到断电或持久化同步失败，重启后核对 `selection.json` 与实际运行版本。

证书轮换创建新的 `tls/<修订>/` 和版本清单，复用现有的二进制、采集配置修订。客户端轮换先短期同时允许新旧 leaf 指纹并保留所需客户端 CA，升级并验证新客户端后，再以另一清单撤销旧指纹和旧 CA。服务端 CA 变更先更新 fnOS 客户端信任配置，验证新 SAN、证书和链，再退役旧信任。回滚前确认旧版本不会恢复已经撤销的授权。服务端启动检查验证密钥配对和 leaf 有效期，CA 路径、SAN 与端到端授权仍由实际 mTLS 连接验收。

### 冷启动实机验收

1. 确认未启用时不会安装事件入口或启动服务。启用后重启，核对事件脚本安装顺序、账号安全创建、两个进程 UID/GID、所持 Cache 文件描述符和工作目录。检查专用服务账户无法读取采集配置、无法改写快照、无权读取受保护的挂载点。
2. 分别用正确客户端、无证书、同 CA 但未授权的客户端以及错误服务端身份验证 mTLS。对照本机 `status` 与 fnOS 诊断，接受受维护保护目标引起的 `blocked`。
3. 验证阵列停机、Cache 卸载、再次挂载、重复事件与停机时的启动请求。记录事件返回时间，确认先停止采集，HTTPS 随后退出，且旧进程阻塞时不产生替代进程。
4. 在隔离环境核对错误 UUID 或设备、UID/GID 冲突、权限错误、端口占用、过期证书和空间不足。客户端应能区分不可达、503 与目标保护状态。
5. 用合成证书验证可控升级、故障自动回退、手动回滚、轮换和撤销旧凭据。重新检查 SMB 共享可见性与专用账户权限。
