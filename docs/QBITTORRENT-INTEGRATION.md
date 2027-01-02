# qBittorrent 私有配置与只读诊断（Task 003B-3a）

由操作员在受控 fnOS 环境准备 `TRIM_PKGETC/qbittorrent-private/connection.json`。可信配置根允许为 fnOS 的 etc 符号链接。私有子目录必须为实际包用户所有的普通目录，模式为 `0700`。配置文件必须为同一用户所有的单硬链接普通文件，模式为 `0400` 或 `0600`。配置大小上限为 16 KiB，按 UTF-8 JSON 解析。

以下为格式占位示意。

```json
{
  "schema_version": 1,
  "username": "<username>",
  "password": "<password>",
  "timeout_seconds": 5
}
```

四个字段均必需。版本为整数 1，超时为 1 至 30 的整数秒，账号和密码为非空 UTF-8 字符串且不得包含 NUL。凭据保持原文。配置通过目录描述符相对打开，验证同一文件描述符的类型、权限、属主、链接数和大小后读取。正式连接固定在 `127.0.0.1:8080`。配置由可信操作员管理，更新时宜原子替换文件。文件描述符校验无法防止同一可信用户并发改写文件内容。

在实际有效 UID 非零、账户查询结果为 `pvestorage_lab` 的受控本地执行环境中，保留 fnOS 提供的目录变量并运行：

```sh
python3.11 "$TRIM_APPDEST/server/qbittorrent_diagnose.py" --mode observation
```

诊断显式检查参数、包用户身份和私有配置，再登录、读取一次全量快照并登出。全部成功后输出一条 JSON，其中 `result` 为 `ok`，包含 `mode`、`app_version`、`webapi_version`、`task_count`、`metadata_ready_count`、`file_list_available_count`、`file_list_empty_count`、`file_count`、`unsafe_file_path_count`。空任务列表有效。文件计数仅统计 API 可见清单，元数据及词法路径观测无法证明物理资源完整性。

| 退出码 | 契约 |
| --- | --- |
| 0 | 登录、版本、快照及登出全部成功 |
| 1 | 远端或内部运行错误 |
| 2 | 参数、执行身份或私有配置错误 |

失败结果为 `result: error`，含 `stage`、`code`，通过参数检查后包含 `mode: observation`。阶段为 `arguments`、`identity`、`config`、`login`、`snapshot`、`logout`。稳定错误代码如下。

- 参数和身份：`invalid_arguments`、`package_user_required`。
- 配置：`invalid_config_root`、`missing_config`、`unsafe_permissions`、`invalid_config`、`configuration_unavailable`。
- 客户端与模型：`authentication_failed`、`permission_denied`、`timeout`、`connection_failed`、`http_error`、`protocol_error`、`unsupported_version`、`response_too_large`、`session_unavailable`、`model_error`。
- 其他普通异常：`internal_error`。快照失败时即使登出也失败，仍报告快照阶段的主要错误。登出失败可能遗留远端会话直至服务端过期，客户端本地会话已清理。

标准输出只提供汇总或固定错误代码。私有配置留在应用配置目录，避免进入源码、FPK、共享路径或终端日志。WebUI 凭据权限范围大于客户端只读接口，仍需依赖本地账户和配置保护。正式镜像及包账户的端到端行为待独立实机验收。本轮仅使用合成数据、Mock 和本地临时文件测试。FPK 升级后必须重新核验配置持久化、属主、权限和诊断行为。
