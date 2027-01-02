# qBittorrent Docker 安全部署与验收（Task 003A）

本模板只将 Array 的 CIFS `torrents` 子目录绑定到 `/downloads/array`。独立的本地 ext4 配置目录绑定到 `/config`，用来持久化 qBittorrent 配置及恢复数据。WebUI 只发布到宿主机 `127.0.0.1`，默认桥接网络不发布 BT 端口。请由操作员在目标 Linux 主机执行部署和验收。

## 准备

1. 使用 Python 3.11、提供本地 `/var/run/docker.sock` 的 Docker Engine 和支持 `bind.create_host_path`、`pull_policy: never` 的 Compose v2。生产环境从操作员控制的可信代码目录运行，尤其是以 root 执行时。代码目录及其祖先、Compose 模板、容器绑定的 `guard.py` 和 Docker 客户端环境只允许可信操作员修改。宿主机脚本与 Docker daemon 需能看到同一组挂载源。此模板使用固定的项目和容器名 `task003-qbittorrent`。
2. 从可信渠道核实官方镜像 `qbittorrentofficial/qbittorrent-nox:5.3.2-1` 对应目标平台的 digest，由操作员提前载入。Docker 引用语法支持 `名称:标签@digest`，本地镜像需要能按该 digest 解析。目标机启动前用 `docker --host unix:///var/run/docker.sock image inspect '<私有 JSON 中完整的 image 值>'` 确认本地可解析，单有同名标签不足以证明 digest 可用。Compose 使用 `pull_policy: never`，启动器也传入 `--pull never`。模板通过指定 UID/GID 运行，保留 `/sbin/tini -g --`，设置只读根文件系统、64 MiB `/tmp` tmpfs、`HOME=/config` 与 `XDG_CACHE_HOME=/tmp/qbt-cache`。[官方镜像源码（固定修订）](https://github.com/qbittorrent/docker-qbittorrent-nox/tree/778e476086cc8d4f8a76be611dac799f5d4f9190) · [Docker 引用解析源码](https://github.com/distribution/reference/blob/v0.6.0/normalize.go#L107-L120)
3. 确认 CIFS 挂载点及 `torrents` 已存在。预期 CIFS 以共享根 `/` 挂到宿主机，容器中绑定的 mount root 为 `/torrents`。保留宿主机底层空目录保护。为专用 UID/GID 提供必要的 CIFS 目录权限。配置卷使用完整的本地 ext4 挂载，需有可信的 `/dev/disk/by-uuid/` 映射。宿主机路径及其祖先要由可信操作员管理，路径的目录组件不能是符号链接。
4. 在启动前离线准备 `<配置目录>/qBittorrent/config/qBittorrent.conf`。配置目录及 `qBittorrent`、`qBittorrent/config` 归专用 UID/GID 所有且模式为 `0700`。配置文件同属主和组，须为单硬链接普通文件，接受 `0600` 或 `0700`。新配置可用以下最小内容。已有配置请先备份，再离线确认下载路径、TempPath 和 WebUI 设置。guard 要求 qBittorrent 5.3.2 的 `MigrationVersion=12`，并在 WebUI 安全键省略时采用该版本已核实的安全默认值。配置内容和权限由操作员管理。发现 `qBittorrent_new.conf` 时拒绝启动，由操作员离线检查和处理。实机正常停止后，配置文件与种子及 fastresume 文件均观测为 `0700`；配置文件的 `0600`/`0700` 两种模式仍受支持。[5.3.2 迁移源码](https://github.com/qbittorrent/qBittorrent/blob/release-5.3.2/src/app/upgrade.cpp) · [5.3.2 WebUI 默认值源码](https://github.com/qbittorrent/qBittorrent/blob/release-5.3.2/src/base/preferences.cpp)

```ini
[BitTorrent]
Session\DefaultSavePath=/downloads/array
Session\TempPathEnabled=false
Session\DisableAutoTMMByDefault=true
Session\Port=6881
[Meta]
MigrationVersion=12
[WebUI]
Port=8080
LocalHostAuth=true
AuthSubnetWhitelistEnabled=false
CSRFProtection=true
HostHeaderValidation=true
ClickjackingProtection=true
UseUPnP=false
```

## 私有配置

在仓库外创建 JSON 文件，由运行 preflight 的操作员持有，模式为 `0600` 或 `0400`。以下值为占位内容。`source` 必须与宿主机 mountinfo 解码后的源完全一致。配置卷的 `source` 填内核显示的本地块设备路径，`uuid` 填其独立核实过的文件系统 UUID。`config_volume.mountpoint` 必须是根目录 `/` 之外的专用 ext4 挂载点，`directory` 必须是卷下的独立配置子目录。`legal_notice` 只有操作员同意官方声明后才填 `confirm`。

```json
{
  "version": 1,
  "image": "qbittorrentofficial/qbittorrent-nox:5.3.2-1@sha256:REPLACE_WITH_VERIFIED_64_HEX_DIGEST",
  "uid": 1234,
  "gid": 1235,
  "webui_port": 8080,
  "legal_notice": "REPLACE_AFTER_REVIEW",
  "array": {
    "mountpoint": "/mnt/example-array",
    "source": "//storage.example.invalid/example-share"
  },
  "config_volume": {
    "mountpoint": "/mnt/example-local",
    "source": "/dev/example-device",
    "uuid": "00000000-0000-0000-0000-000000000001",
    "directory": "/mnt/example-local/private-qbt"
  }
}
```

## 检查、启动和停止

从可信代码目录的仓库根目录运行，使用私有 JSON 的绝对路径。`check` 只读且不调用 Docker。`start` 使用固定的 `/run/task003-qbittorrent/start.lock` 排他锁，覆盖宿主机核验、现有容器查询和 Compose 提交。锁被占用时返回 `start_lock_busy`。由宿主机管理员预先在本地 `/run` 下准备 `task003-qbittorrent` 目录，模式为 `0700`，属主为运行启动器的操作员，且须与容器 UID 不同。若 `/run` 在重启后清空，手动启动前重新准备目录。启动器创建模式为 `0600` 的普通锁文件，使用期间应保留该文件。锁只协调本启动器，外部 Docker 管理员直接执行的操作仍须由操作员协调。已有同名或同项目服务容器时，无论状态如何均拒绝启动。

```sh
python3.11 -B deploy/qbittorrent/preflight.py check /absolute/private/qbt.json
python3.11 -B deploy/qbittorrent/preflight.py start /absolute/private/qbt.json
```

宿主机通过 `/proc/self/mountinfo` 核验精确挂载点、读写状态和身份，用目录描述符、`fdinfo` mount ID 和设备号核对到手的文件系统。仅向 guard 传递本次观测的设备号、来源、挂载根和目录 inode 等身份数据，宿主机和容器分别使用各自命名空间的 mount ID。容器在调用官方入口前独立验证绑定和应用配置。脚本日志使用简短 JSON 状态和失败代码。Docker 管理员仍可通过容器元数据查看启动参数，应按私有信息保管。

`submitted` 表示 Compose 已接受启动。操作员需确认容器仍在运行、guard 报告 `verified`，再从宿主机本地验收 WebUI 登录和访问控制。guard 检查启动时的默认保存路径、TempPath 开关及上述六项 WebUI 安全配置。容器日志还包含官方应用输出，请在受控终端查看。上线前在隔离环境用小型合法测试任务确认完成、续种和手动重启，并检查 payload 只进入授权目录。已有种子的独立保存路径、分类、RSS 自动下载及运行期间的 WebUI 修改均需另行审查。

```sh
docker --host unix:///var/run/docker.sock container inspect --format '{{.State.Status}}' task003-qbittorrent
docker --host unix:///var/run/docker.sock container stop --timeout 1800 task003-qbittorrent
```

手动停止后，检查容器已退出。再次启动前，按需先保留诊断信息并手动删除已停止的容器，再运行 `preflight.py start` 取得新的挂载观测。此操作保留两个绑定目录。`start` 超时或返回 Docker 错误后，先检查是否已经创建容器。

```sh
docker --host unix:///var/run/docker.sock container rm task003-qbittorrent
```

## 挂载身份与运行限制

- mountinfo 解析兼容 Linux nsfs 的网络命名空间 root。仅对文件系统类型严格为 `nsfs` 的记录额外接受完整匹配 `net:\[[1-9][0-9]{0,19}\]` 的非路径 root，挂载目标仍须为规范化绝对路径。全部 nsfs 记录保留并参与挂载身份、堆叠及子挂载检查。[Linux v6.18 nsfs 源码](https://github.com/torvalds/linux/blob/v6.18/fs/nsfs.c)
- 挂载身份、`rw` 标志和目录权限检查描述内核当前看到的对象。目标 SMB 服务可能已失联，权限查询也可能使用缓存。实际远端写入、网络服务可达性及响应时间须在隔离验收中单独确认。
- `rprivate` 绑定不会自动切换到宿主机后续重新挂载的新对象。计划卸载或更换挂载前先停止服务，然后按完整手动流程重新启动。运行中 CIFS 中断及重新挂载的隔离实验结果见下文；持续监控、自动恢复尚未实现。
- 目录描述符和容器复核能缩小路径替换窗口。Docker 按路径获取 bind 源，核验与绑定之间仍无原子交接。启动期间避免并发改动挂载、路径和应用配置。CIFS 目录 inode 需能在同一启动的宿主机与容器观测中稳定对应。
- 实机验收需核对 Compose 插值、镜像入口、CIFS bind 的 `root` 及 inode、ext4 配置 bind 和只读容器启动。应包含隔离环境下的负向检查，例如取消 CIFS 挂载后保留同名目录、错误 source、只读挂载和无效 qBittorrent 配置。

## WebUI 管理与 API 基线

- 首次启动从受控本地容器日志获取临时管理员密码，登录后设置永久密码。不要把密码、Cookie 或完整配置记录到公开日志。保留本地及子网免认证禁用、CSRF/Host Header/Clickjacking 保护启用。
- WebUI 绑定宿主机 loopback。远程管理可由操作员使用受限的 SSH 本地端口转发（仅授权用户和明确目标），无需发布 LAN 或公网 WebUI。客户端浏览器端口与容器 WebUI 端口保持一致（本模板为 8080）；SSH 不改写 HTTP Host，端口不一致已实测返回 401。不为绕过问题关闭 Host Header 或 CSRF 安全校验。SSH 配置是否由系统更新重写应独立核实。
- 实机 qBittorrent v5.3.2，Web API 2.16.2，libtorrent 2.1.3.0。未登录的受保护 API 返回 403。登录成功为 HTTP 204、空正文并建立前缀为 `QBT_SID_` 的会话 Cookie；认证应以实际受保护 API 访问成功确认，不依赖旧版 `Ok.` 正文。登出实测 HTTP 200。[固定版本认证源码](https://github.com/qbittorrent/qBittorrent/blob/release-5.3.2/src/webui/api/authcontroller.cpp) · [Web 应用源码](https://github.com/qbittorrent/qBittorrent/blob/release-5.3.2/src/webui/webapplication.cpp)
- 实机确认默认保存路径为 `/downloads/array`、独立临时下载路径及自动 TMM/手动模式分类路径均禁用。WebUI 管理密码不可视为只读 API 权限；未来适配器需主动限制调用范围。FPK 统一网关鉴权仍需单独验证。

## Task 003A 实机验收（2027-01-02）

程序部署基线：[`07ee3e78db202c2f8e722aa5fd4536085a15ae2f`](https://github.com/MATHhahetaDEATH/pve13600-storage-automation/commit/07ee3e78db202c2f8e722aa5fd4536085a15ae2f)。目标 Linux Python 3.11、Docker 28.5.2、Compose v2.40.3。官方镜像固定 tag + digest，禁止自动拉取和重启；WebUI 仅 loopback 发布，BT 入站端口尚未发布。40 项单元测试通过，含 8 项合法 nsfs root 回归测试；实机运行多个 Docker 容器时新版 Preflight 通过。以下为操作员真实实验结论，不包含生产配置或真实资源。

| 验收 | 结果 |
| --- | --- |
| 宿主机和容器独立挂载、UID/GID、配置权限、禁止本地回退、错误 CIFS 身份/只读/缺失 bind 源、启动锁 | 通过正常及隔离负向测试 |
| 正式客户端首启、非 root、WebUI/API 登录与安全字段回读 | 通过 |
| 自有 4 MiB 双文件 v1 私有测试种子、独立测试 Peer（无公网 Tracker） | 双向传输均通过；Array XFS 物理落盘及各端 SHA-256 一致 |
| 正常停止、删除旧容器、经新版 Preflight/Guard 重建 | 通过；本地 `.torrent` 与 `.fastresume`、永久认证及任务状态恢复 |
| 累计上传/下载、会话上传与最近活动 | 累计上传/下载均保留 4 MiB、ratio=1；会话上传由 4 MiB 归零，last_activity 保留；v1 哈希有效，v2 为空 |

`torrents/add` 实测返回新增任务 ID 和成功/失败/待定计数 JSON；`torrents/addPeers` 可明确连接受控 Peer。Task 003B 应根据固定版本源码与实际接口响应设计只读适配器，并使用累计上传变化（处理计数回退、重新导入及采样间隔），而非会话计数或瞬时速度作为长期活性依据。需支持 v1/v2/hybrid 标识，当前实测仅 v1。

## 运行中存储中断：证据与操作边界

在目标 Linux 主机中使用独立 network/mount/PID namespace、tmpfs 和仅 loopback 监听的临时 Samba 服务构造真实 CIFS 连接。实验 Samba 采用独立 `acl_tdb`，非生产 ACL；`nosharesock` 与短 `echo_interval` 用于实验。没有卸载生产 SMB 或操作生产存储。实验环境及临时 Peer 在测试后清理。

- 宿主侧卸载 CIFS 时底层本地目录重新可见，但 rprivate consumer 保持原 CIFS mount ID 和设备/inode；在 Samba 在线时，后续 consumer 写入仍通过 SMB 到达后端，未写入底层本地目录。
- 重新挂载同一共享后，宿主侧与旧 consumer 的设备身份不同；二者访问同一远端数据，但 consumer 不自动跟随新对象。
- 停止实验 Samba 后，挂载信息仍为 `rw`，实际文件创建却返回 EHOSTDOWN；短 echo interval 下约 10 秒，此数值不是生产故障时限。恢复 Samba 后两个旧对象仍不可写，延时复测仍失败，新建独立 CIFS 连接可正常写入与 fsync。此结果不证明所有 CIFS 断线均无法自动恢复，也未涵盖网络黑洞、生产 Samba 权限及 qBittorrent 任务错误后的自动恢复。

操作员恢复原则：阻止新增下载/存储变更；确认实际远端可达及受控 I/O，不凭 mountinfo 或 `rw` 判定健康；协调正常停止客户端（内核 I/O 等待可能阻塞）；按需修复宿主 CIFS，核对新旧对象身份；确认旧容器已退出后删除容器（不删绑定目录），重新执行完整 Preflight + Guard，核查恢复任务与内容完整性后才恢复业务。不要盲目使用 `docker restart`、强制卸载或无限重试。启动锁只协调启动器，不能阻止外部 Docker/挂载操作。正式环境仍采用人工启停，未实现开机编排、持续 I/O 健康监控、自动暂停/恢复、公开 BT 入站端口或 FPK 真实网页业务接入。
