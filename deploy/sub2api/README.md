# Sub2API 独立部署

这个目录可以单独复制到目标主机。它使用 [Sub2API 官方发行版 0.2.32](https://github.com/Wei-Shaw/sub2api/releases/tag/v0.2.32)，不需要运行仓库根目录的诊断工具，也不会在 New API 里创建渠道或修改路由。

| 组件 | 访问范围 | 持久化内容 |
| --- | --- | --- |
| Sub2API | 目标主机上的 `127.0.0.1:18081` | `app_data` 保存应用配置 |
| PostgreSQL 18 | 仅内部存储网络 | `postgres_data` 保存数据库 |
| Redis 8 | 仅内部存储网络 | `redis_data` 保存缓存和持久化文件 |

Compose 项目名为 `routelens-sub2api`。三项服务均固定镜像摘要，应用等待数据库和缓存健康后再启动。没有默认上游凭据，也没有到现有 New API 的自动连接。

## 只检查文件

在仓库根目录执行以下命令。需要 Docker Compose v2.20+ 和 Python 3.10+，Python 只用标准库。

```bash
cd deploy/sub2api
python -B check.py
```

检查器用临时值解析 Compose，检查端口、网络、卷、依赖和必填项。它不读取实际的 `.env`，不拉取镜像或启动服务。配置检查通过只表示部署文件满足这些条件。

## 首次在目标主机部署

以下步骤会在**执行命令的目标主机**上创建配置文件并启动服务。请在本目录操作。使用独立的 Linux 容器环境，端口被占用时可在初始化命令中加 `--port 18082`。

1. 将示例邮箱换成准备用于首次登录的管理员邮箱。Linux 上若 Python 命令名是 `python3`，相应替换即可。

   ```bash
   python init_env.py --email admin@example.org
   ```

   脚本在当前部署目录创建 `.env`，生成管理员初始密码、数据库和缓存密码、会话签名密钥及二次验证加密密钥。已有文件会阻止覆盖。请将文件纳入受控备份，只允许部署人员访问。若自行配置，可参考 [变量模板](.env.example)，所有密码和密钥均须独立生成。

2. 启动并检查运行状态。

   ```bash
   docker compose config --quiet
   docker compose up -d --wait --wait-timeout 240
   docker compose ps
   curl -fsS http://127.0.0.1:18081/health
   ```

   预期三个服务均为 `healthy`，健康检查请求成功。更改过端口时，后面的地址一并替换。

3. 在目标主机打开 [管理页面](http://127.0.0.1:18081/)，首次登录使用 `.env` 中的 `S2_ADMIN_EMAIL` 和 `S2_ADMIN_PASSWORD`。登录后更换初始密码。首次初始化完成后，修改文件中的初始管理员密码不会自动重置数据库中的账号。

   若目标主机是远程服务器，在自己的电脑上建立 SSH 隧道后访问同一地址。将 `user@server` 换成已获授权的远程登录目标。

   ```bash
   ssh -N -L 18081:127.0.0.1:18081 user@server
   ```

## 接入边界与验收

- 在 Sub2API 管理页面单独配置已获授权的供应商接口、账号分组和测试令牌。不要复用 New API 的管理员凭据或用户令牌。
- 仅启动服务可以检查面板和存储状态。验证模型还需要单独配置上游，发送生成请求可能产生费用。
- 如果在同一台目标主机上保留了完整仓库，可以选用 `python ../../probe.py --port 18081` 读取测试令牌可见的模型列表。该操作要求分组支持 `GET /v1/models`，命令行会提示输入令牌。请勿在命令参数里放入令牌。
- 对比原系统时分别记录模型、分组、费用及请求状态。此部署不负责同步两个系统的用户、余额、密钥或日志。

## 维护

```bash
docker compose stop
docker compose start
docker compose ps
```

升级前备份数据库、应用数据、Redis 数据和原始 `.env`，记录当前仓库提交及镜像摘要。确认恢复演练可用后再升级。保留同一个 Compose 项目名，避免误接一套空卷。排查故障时先看 `docker compose ps`，需要时在受控终端检查对应服务日志，分享前移除敏感内容。

参考 [上游部署说明](https://github.com/Wei-Shaw/sub2api/blob/v0.2.32/deploy/README.md) 与 [上游 Compose 配置](https://github.com/Wei-Shaw/sub2api/blob/v0.2.32/deploy/docker-compose.yml)。本目录只维护独立运行所需的配置与辅助脚本，应用来自上游镜像。
