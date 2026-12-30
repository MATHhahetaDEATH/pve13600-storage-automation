# PVE13600 Storage Automation

本项目计划以 fnOS 作为应用和决策层，由 Unraid 管理物理存储并执行迁移。两者独立部署，控制面与数据面保持分离。

Hello World 概念验证已在 fnOS 实机通过。本轮在现有统一网关入口增加三种逻辑目标的模拟状态和迁移预览。正式的存储自动化和迁移功能尚未实现。

[媒体资源架构设计](docs/ARCHITECTURE.md)

## 开发与构建

开发主机为 macOS arm64，部署目标为 Linux x86_64 上的 fnOS 和 Python 3.11。后端使用 Python 标准库，前端使用原生 HTML、CSS 和 JavaScript。克隆后初始化固定版本的开发 Skill。

```sh
git submodule update --init
```

在已有 `fnpack` 的环境中构建本地调试包。正式发布的 FPK 需使用有效开发者证书签名，签名材料应保存在仓库外。

```sh
fnpack build --directory fnos-app --nosign
```

## 测试与安全边界

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s fnos-app/tests -v
python3 .agents/skills/fnos-developer-skill/scripts/validate_fnos_project.py fnos-app
```

测试使用临时目录、本机 Socket 和测试进程。macOS 测试模拟 Linux 专有的进程接口。单元测试和 Skill 校验都不能代替实际 `fnpack` 构建。

开发时使用模拟服务，禁止访问生产设备、读取真实 NAS 数据或执行实际迁移。公开仓库仅存放源码及可公开的测试资料，严禁提交生产配置、凭据、签名材料和本地运行状态。
