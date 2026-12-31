# 媒体资源生命周期管理

## 职责与数据流

| 组件 | 职责 |
| --- | --- |
| fnOS FPK | 管理资源目录与未来的资源数据库、观测状态、选片结果和任务编排。通过现有统一网关提供界面。 |
| Unraid | 掌握物理存储、物理位置解析及数据面执行权限。 |
| qBittorrent | 下载、保留原始目录结构及做种。 |
| 影视应用 | 读取独立展示库，负责刮削、播放和观看记录。Jellyfin 与飞牛影视均为候选。 |

qBittorrent 生成原始种子与资源，FPK 管理资源与存储位置。用户独立选择正片和字幕，两者可在展示库内分别命名，保留做种目录的原始名称与层级。展示库优先使用同一物理文件系统上的硬链接。硬链接共享文件内容，影视应用的写入范围需独立设计。

## 逻辑目标和观测

| ID | 预期用途 | 活跃做种自动迁移 |
| --- | --- | --- |
| `array` | 默认下载、普通媒体及用户数据 | 唯一来源 |
| `cache` | 普通数据高速暂存 | 禁止作为来源或目的地 |
| `active` | 活跃做种、备份和录制素材 | 唯一目的地 |

`StorageTarget` 保存预期挂载身份、用途和授权相对根。生产配置由未来的私有配置提供。`StorageStatus` 保存实际观测的在线、挂载、挂载身份、只读、维护和整数容量。缺失值表示未知。状态可同时带有多个阻断原因。挂载身份不匹配、保护状态、观测未知和容量异常均阻断预览。源与目标均须通过检查，未来迁移可能涉及源侧清理。空间不足按请求字节数与目标可用容量比较。Array 的多个物理文件系统需要分别判断，逻辑 ID 或合计容量无法证明硬链接可用。

## Task 002A 接口

| 方法和相对路径 | 契约 |
| --- | --- |
| `GET /api/storage/status` | 返回 `mode: SIMULATION` 和三个目标的状态、用途、容量及阻断原因数组。 |
| `POST /api/storage/preview` | JSON 提交两个逻辑位置、整数 `required_bytes` 和 `purpose`。200 返回 `dry_run: true`、`allowed`、完整的源和目标逻辑位置（各含 `storage_id` 和 `relative_path`）及按源／目标标注的阻断原因。输入无效返回 400。 |

网关路径在上述路由前加 `/app/pvestorage-lab`。预览目的可选 `relocation` 或 `active_seeding`。自动活性迁移 `active_seeding` 仅允许 `array → active`。来源和目标策略独立于观测状态。手动 `relocation` 仍按两个不同逻辑目标的观测状态及容量判断。容量使用精确整数 bytes，HTTP 整数范围为 1 至 2⁵³−1，兼容浏览器 JSON。请求体上限 4096 bytes，总读取时限为 2 秒。HTTP 同时处理至多 16 个连接，饱和时关闭新连接。连接空闲超时为 3 秒，请求行和头部的总读取时限为 5 秒。饱和时健康探测也可能失败，恢复容量后可重试。

示例请求为以下纯模拟 JSON。

```json
{
  "source": {"storage_id": "array", "relative_path": "resources/sample.mkv"},
  "destination": {"storage_id": "active", "relative_path": "resources/sample.mkv"},
  "required_bytes": 1073741824,
  "purpose": "active_seeding"
}
```

位置由已配置的 storage ID 和受限相对路径组成。本轮预览只允许 `resources/` 下的样例位置。绝对路径、空段、点段、控制字符和编码分隔符一律拒绝。Mock 只验证逻辑路径，不解析主机路径、文件存在性和实际 ACL。等待真实 Worker 的安全审查后，才能将逻辑位置解析为物理对象。

默认状态为 array 和 active 在线可写，cache 在线只读，用于展示保护状态。通过注入 `MockStorageBackend` 的观测可覆盖离线、未挂载、身份错配、只读、维护、未知和空间不足。预览仅按当前快照计算。它不会创建任务、保留容量或更改状态，相同快照和请求给出相同结果。页面和 API 仅接入固定样例后端。

## 未来接口边界与未决事项

- **文件定位与硬链接**。未来由 Worker 接收逻辑位置和授权上下文，返回不透明的物理定位及文件系统身份。需要确定 Array 的实际落盘识别方式、跨卷或子卷行为、符号链接和 TOCTOU 防护。展示库位置与来源跨文件系统时的复制策略尚未决定。
- **容量与计划**。保留 `StorageBackend.status(storage_id)` 作为观测边界。未来要求新鲜度和实际候选物理目标的可用空间，在 Worker 执行时重新核验身份、容量和保护状态。预览通过仅表示样例规则可行。
- **Worker 与任务恢复**。未来接口只接受类型化操作、经授权的逻辑位置和幂等键。计划进入持久化任务后才有排队、执行、校验、切换和清理等状态。需要决定数据库、协议、权限、事务日志、校验强度、取消及重启恢复策略。源侧清理应等待目标校验和做种重新确认。
- **应用集成**。原始种子资源目录稳定标识、qBittorrent 暂停与恢复的边界、字幕关联、展示库目标布局及影视应用接入仍需设计。

## 安全与验证

mock 不读写生产存储，不访问网络，无实际执行或 shell 接口。现有模式为 0666 的 Unix Socket 无法提供业务鉴权。真实控制上线前需要独立安全审查，明确网关身份信任、直连隔离、调用权限和 Worker 验证，并确认阵列退出维护与数据保护阶段。

本地运行 `python3 -m unittest discover -s fnos-app/tests -v` 和 Skill validator。安装或升级验证需在隔离 fnOS 测试设备上构建 `fnpack build --directory fnos-app --nosign` 调试包，并通过应用中心验证现有入口和模拟页面。

## Unraid 只读诊断阶段

Worker 的 LinuxObserver 仅由显式 `-observe-once -config <私有配置>` 启用。它核对指定阵列槽位和真实挂载，在已确认的挂载上读取文件系统统计。独立 Cache 和 Active 各自观测。Array 合计仅包含配置中的数据盘。诊断结果使用 `mode: "observation"`，HTTPS Worker 和 FPK 仍各自使用模拟观测。私有配置和连接生产环境前的核实项见 [Storage Worker 协议](STORAGE-PROTOCOL.md)。
