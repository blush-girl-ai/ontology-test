# Ontop 镜像 + PostgreSQL JDBC 驱动
#
# 官方镜像 ontop/ontop **不带任何 JDBC 驱动**，而它的启动脚本
# (/opt/ontop/ontop) 的 classpath 是：
#     -cp "$ONTOP_HOME/lib/*:$ONTOP_HOME/jdbc/*"
# 所以只要把驱动放到 /opt/ontop/jdbc/ 就能被扫到，不需要改 Ontop 本身。
#
# 驱动改为**构建时从 Maven Central 下载**（原先是把 jar 二进制提交进仓库）：
#   - 仓库里不再存二进制文件
#   - 版本号与 sha256 都写死在下面的 ARG 里，构建可复现且逐字节校验
#   - 用多阶段构建：alpine 阶段的 CA 根证书比 ontop 基础镜像新，
#     能验证 Maven Central 的证书链（ontop 镜像自带的 CA 过旧，wget 会报
#     "cannot verify repo1.maven.org's certificate"）
#
# 构建：docker compose build ontop

FROM alpine:3.21 AS fetch

ARG POSTGRES_JDBC_VERSION=42.7.15
# sha256 取自 Maven Central 上的 postgresql-${VERSION}.jar 实制品；
# 官方 .sha1 交叉核对值：b914f940d45e3a661e9faab38b0091f432b65c27
ARG POSTGRES_JDBC_SHA256=9776fca62dfc84f312d5c1aff9791f6f3cf56d518a8eca4a3a8dca7a95ef8881

RUN set -eux; \
    apk add --no-cache ca-certificates; \
    wget -q -O /postgresql.jar \
      "https://repo1.maven.org/maven2/org/postgresql/postgresql/${POSTGRES_JDBC_VERSION}/postgresql-${POSTGRES_JDBC_VERSION}.jar"; \
    echo "${POSTGRES_JDBC_SHA256}  /postgresql.jar" | sha256sum -c -; \
    rm -f /postgresql.jar.sha1

# 基础镜像按 digest 锁定，与 compose 里其它服务保持同一套供应链口径
# （digest 对应 ontop/ontop:5.5.0）
FROM ontop/ontop@sha256:d19a2055b02812c8ecc0a00cca1733c1669c4143dfeb728acbfdff92b45e94d7

COPY --from=fetch /postgresql.jar /opt/ontop/jdbc/postgresql.jar
