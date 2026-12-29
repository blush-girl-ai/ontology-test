# WebProtégé（Protégé 网页版）本地 Docker 部署

基于 **官方镜像** `protegeproject/webprotege` 在本地跑起 WebProtégé，与 https://webprotege.stanford.edu 同源（同一套 Stanford 维护的代码），数据全部落在本地。

> 独立于上级目录的 `mes-ontology` Python 项目：端口不冲突（这里用 5000，ontology 用 5434 / 5050），
> Compose 项目名为 `webprotege`，不会与 `mes-ontology` 互相影响。

## 镜像信息

| 用途 | 镜像 | 本地占用 | 来源 |
| --- | --- | --- | --- |
| WebProtégé 应用 | `protegeproject/webprotege:latest` | 1.05 GB | 官方 `protegeproject` Docker Hub 账号 |
| 数据库 | `mongo:4.1-bionic` | 519 MB | 官方 MongoDB |

两个镜像已下载完成，在 Docker Desktop 的 Images 列表中可见。

## 启动

上级目录已有另一个 `compose.yaml`（`mes-ontology` 项目），Compose 默认优先使用它。
所以本目录必须显式指定自己的文件与项目名：

```powershell
cd D:\desk\study\work\test\webprotege
docker compose -f docker-compose.yml -p webprotege up -d
```

访问 **http://localhost:5000** ，用下方步骤创建的管理员账号登录。

停止：

```powershell
docker compose -f docker-compose.yml -p webprotege stop
```

## 创建管理员账号（首次必做）

容器启动后执行，交互式输入用户名 / 邮箱 / 密码：

```powershell
docker exec -it webprotege java -jar /webprotege-cli.jar create-admin-account
```

创建完登录 http://localhost:5000 ，进入 `#application/settings` 补齐必填项与 Permission 权限项。
在此之前页面顶部会显示 "WebProtégé is not configured properly" 横幅，属正常现象。

## 常用运维命令

```powershell
docker compose -f docker-compose.yml -p webprotege ps                   # 查看状态
docker compose -f docker-compose.yml -p webprotege logs -f webprotege   # 跟踪应用日志
docker compose -f docker-compose.yml -p webprotege stop                  # 停止（保留数据）
docker compose -f docker-compose.yml -p webprotege down                  # 停止并删除容器（保留数据）
docker compose -f docker-compose.yml -p webprotege up -d --force-recreate   # 重建容器
```

## 数据持久化

| 宿主路径 | 容器内路径 | 内容 |
| --- | --- | --- |
| `.\.protegedata\mongodb` | `/data/db` | MongoDB 数据（用户、本体、变更历史） |
| `.\.protegedata\protege` | `/srv/webprotege` | 应用运行数据 |

删除 `.\.protegedata` 目录即等于清空全部数据。

## 踩坑记录：启动顺序

直接 `docker compose up -d` 时曾出现 **HTTP 500**：`webprotege` 的 Servlet 初始化阶段就要连 MongoDB，
而 Mongo 冷启动需要约 30 秒，应用 30 秒超时后初始化失败且**不会自愈**，重启容器才恢复。

已在 `docker-compose.yml` 中修正：

- 给 `wpmongo` 加了 healthcheck（`mongo --eval "db.adminCommand('ping')"`）
- `webprotege` 改为 `depends_on: wpmongo: condition: service_healthy`

现在 `up -d` 会等 Mongo 真正接受连接后才启动应用，可正常返回 200。

## 说明

- WebProtégé 是 **网页版**，浏览器访问，Windows 上无需 X11 / VcXsrv 等额外软件。
- Protégé **桌面版**（5.6.9，官方 GitHub 发布）不在 Docker 方案内，如需完整桌面功能请下载 Windows 版：https://protege.stanford.edu/software/
- 本目录的 `docker-compose.yml` 基于官方 https://github.com/protegeproject/webprotege/blob/master/docker-compose.yml ，去掉了 Compose V2 已废弃的 `version` 字段，并增加了上述健康检查依赖。
