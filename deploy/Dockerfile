# syntax=docker/dockerfile:1
# 多阶段构建：前端静态资源在 node 阶段产出，运行镜像只保留 Python 运行时与产物

# 前端产物与目标架构无关，固定在构建机架构（$BUILDPLATFORM）上跑
# 否则 buildx 多架构构建时，arm64 那一路会把 npm install + vite 构建放进 QEMU 模拟，慢一个数量级
FROM --platform=$BUILDPLATFORM node:20-alpine AS frontend-build
WORKDIR /build
COPY frontend/package.json frontend/package-lock.json* ./
RUN npm install --registry=https://registry.npmmirror.com --no-audit --no-fund
COPY frontend/ ./
RUN npm run build

# 运行版本刻意与开发机保持一致（3.13）：版本不一致时，「本地跑得通、容器起不来」
# 的语法/标准库差异会反复出现，而且报错发生在 import 阶段，看起来像镜像坏了。
# 代码本身仍兼容 3.11（tests/test_py311_compat.py 会拦），所以自建环境跑 3.11 也没问题。
FROM python:3.13-slim AS runtime
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    TZ=Asia/Shanghai \
    DATA_DIR=/data \
    PORT=18080

# 配置发现顺序：CONFIG_FILE → CONFIG_DIR/aiops.yaml → /etc/aiops/aiops.yaml → /app/config/aiops.yaml
# 所以 -v $(pwd)/config:/etc/aiops:ro 挂上去就会自动生效，不用额外加环境变量

WORKDIR /app

# 依赖清单在 deploy/ 下，构建时拷进来用完即删，不留在运行镜像里
COPY deploy/requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt \
    && rm -f requirements.txt \
    && useradd --create-home --shell /usr/sbin/nologin --uid 1000 --user-group appuser \
    && mkdir -p /data && chown -R appuser:appuser /data /app

COPY app ./app
# 配置内置一份默认值（/app/config），运行时用 -v 挂载到 /etc/aiops 即可整体覆盖
COPY config ./config
COPY --from=frontend-build /build/dist ./frontend/dist

# 安全模型（重要）：
# 这里故意不写 USER appuser —— 否则 `-v ./data:/data` 用宿主机目录属主覆盖镜像权限后，
# 容器内 appuser 无法写 /data，启动即崩（unable to open database file）。
# 改由 entrypoint 在启动时修正 DATA_DIR 属主、随后降权到 appuser(1000) 执行；
# 降权失败会直接退出，不会以 root 身份运行应用。
# K8s 部署由 securityContext.runAsNonRoot + runAsUser:1000 强制非 root，入口脚本检测到非 root 时跳过特权操作。
COPY deploy/entrypoint.sh /usr/local/bin/entrypoint.sh
# sed 兜底：在 Windows 上构建时工作区可能是 CRLF，会让 shebang 变成 #!/bin/sh\r，
# 容器报 "no such file or directory"（看起来像文件不存在，其实是解释器路径带 \r）
RUN sed -i 's/\r$//' /usr/local/bin/entrypoint.sh && chmod 0755 /usr/local/bin/entrypoint.sh

EXPOSE 18080

# 探针端口取自 PORT：改了监听端口而这里写死 18080 会让容器被误判 unhealthy
HEALTHCHECK --interval=30s --timeout=3s --start-period=5s --retries=3 \
  CMD python -c "import os, urllib.request, sys; port=os.environ.get('PORT','18080'); sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:'+port+'/healthz', timeout=2).status==200 else 1)"

ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
CMD ["python", "-m", "app.main"]
