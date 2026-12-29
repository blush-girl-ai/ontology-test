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

### 路径 A：先修配置，再在浏览器里自助注册（推荐）

1. 执行下面的[横幅修复](#修复webprotege-is-not-configured-properly横幅)；
2. `docker restart webprotege`；
3. 打开 http://localhost:5000 ，**硬刷新**（`Ctrl+Shift+R`，普通刷新拿不到新下的 JS）；
4. 登录页会出现 **Sign Up** 入口（`accountCreationSetting=ACCOUNT_CREATION_ALLOWED` 才会渲染出来），填用户名 / 邮箱 / 密码即可建号。

### 路径 B：官方 CLI 建号（本镜像下不可用，已验证）

```powershell
docker exec -it webprotege java -jar /webprotege-cli.jar create-admin-account
```

实测该 CLI 走的是应用自身的 `/setup.sh` 端点，本镜像里**一律返回 403 Forbidden**
（GET + 各种 query 参数都试过），所以这条路在本机走不通，改用路径 A。

### 路径 C：直接往 Mongo 写用户记录（无 GUI 时用）

WebProtégé 的口令摘要算法（已对照官方源码核实，见
`edu.stanford.bmir.protege.web.shared.auth.PasswordDigestAlgorithm` +
`Md5MessageDigestAlgorithm`）：

```
digest = md5( hex_lower(salt_bytes) + password.encode("utf-8") )     # 十六进制小写
```

- `salt_bytes`：8 个随机字节（`SaltProvider` 用 `java.util.Random` 生成）
- 库里的存储形式：`salt` 与 `saltedPasswordDigest` 都是**十六进制小写**字符串
- 用户文档结构（`UserRecordConverter.toDocument`）：

```javascript
db.getSiblingDB("webprotege").Users.insertOne({
    _id: "your_user",                 // 用户名（UserId.getUserName()）
    realName: "your_user",
    emailAddress: "you@example.com",
    salt: "<16 位十六进制>",
    saltedPasswordDigest: "<32 位十六进制>"
});
```

更稳的做法是直接调用**服务器自己的类**算摘要（避免手算哈希对不上）：
把 `PasswordDigestAlgorithm` + `SaltProvider` + `UserRecordRepository` 跑在
`webprotege` 容器里（`/usr/local/tomcat/webapps/ROOT/WEB-INF/lib/*` 就是它的依赖），
用 `mongo-java-driver` 连 `wpmongo:27017` 写库。这样存进去的格式与服务器 100% 一致。

> 登录链路是 CHAP：服务端拿库里存的 digest 与客户端用同一份 salt 算出的 digest 比对，
> 中间不传明文。所以**只要存进去的 digest 与「同一 salt + 同一口令」算出来的一致，就一定登得进去**。

创建完登录 http://localhost:5000 。

---

## 修复「WebProtégé is not configured properly」横幅

症状：页面顶部一条红色横幅 + 应用启动时有配置告警。
**这与账号无关** —— 是 Mongo 里 `webprotege` 库的 `ApplicationPreferences` 没配好。
服务器启动时读它来决定对外地址、通知邮箱与注册策略，任何一项不合规就挂横幅。

| 字段 | 出问题的值 | 应改成 | 症状 |
| --- | --- | --- | --- |
| `applicationLocation` | `{scheme:"https", host:"", port:443}` | `{scheme:"http", host:"localhost", port:5000, path:""}` | 服务器拼出 `https://:443`，`ApplicationSettingsChecker` 报 “Application host is not specified” |
| `systemNotificationEmailAddress` | `""`（**空字符串也算未配置**） | `admin@example.com` | 横幅不消失 |
| `accountCreationSetting` | 字段缺失（默认 `NOT_ALLOWED`） | `ACCOUNT_CREATION_ALLOWED` | 登录页没有注册入口，无法自助建号 |
| `projectCreationSetting` | 字段缺失（默认 `NOT_ALLOWED`） | `EMPTY_PROJECT_CREATION_ALLOWED` | 建不了项目 |

修复脚本（本目录 `fix-application-preferences.js`，幂等）：

```powershell
docker cp .\fix-application-preferences.js webprotege-mongodb:/tmp/
docker exec webprotege-mongodb mongo --quiet /tmp/fix-application-preferences.js
docker restart webprotege
```

验证：横幅消失，且启动日志里不再有配置告警。

```powershell
# 横幅是否还在（应无 wp-configuration-error-banner）
(Invoke-WebRequest http://localhost:5000 -UseBasicParsing).Content -match 'wp-configuration-error-banner'
```

> 容器内是 MongoDB **4.1** 的 shell（`mongo`，不是 `mongosh`），
> 脚本必须用 ES5 语法，且要用 `docker cp` + `mongo --quiet /tmp/x.js` 执行
> —— 在 PowerShell 里内联引号极易被吃掉。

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
- Protégé **桌面版**（5.6.9，官方 GitHub 发布）也可以单独装，功能更全（本地编辑、插件）：
  官方下载 https://protege.stanford.edu/software/ 。
  本机已装在 `D:\豆包\Protege-5.6.9-win\Protege-5.6.9\Protege.exe`
  （自带 `jre/`，不需要单独装 JDK），桌面上已建快捷方式「Protégé 5.6.9」。
  桌面版第一次运行会在 `%USERPROFILE%\.Protege\logs\protege.log` 留日志。
- 本目录的 `docker-compose.yml` 基于官方 https://github.com/protegeproject/webprotege/blob/master/docker-compose.yml ，去掉了 Compose V2 已废弃的 `version` 字段，并增加了上述健康检查依赖。
