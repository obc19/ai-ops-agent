#!/bin/sh
# =============================================================================
# 容器入口
# -----------------------------------------------------------------------------
# 解决的问题：
#   Dockerfile 里虽然 chown 过 /data，但 `-v ./data:/data` 这类 bind mount 会用
#   宿主机目录的属主覆盖镜像内的权限。宿主机上 data 目录通常是 root:root，
#   容器内的 appuser(1000) 就写不进去，表现为启动即崩：
#       sqlite3.OperationalError: unable to open database file
#
# 处理策略：
#   - 以 root 启动（docker run / compose 默认）：先修正 DATA_DIR 属主，再降权执行
#   - 以非 root 启动（K8s runAsNonRoot、docker run --user）：不做特权操作，直接执行
#   - 无法降权时宁可失败退出，也不以 root 身份运行应用
# =============================================================================
set -eu

APP_USER="${APP_USER:-appuser}"
APP_UID="${APP_UID:-1000}"
APP_GID="${APP_GID:-1000}"
DATA_DIR="${DATA_DIR:-/data}"

# 非 root：没有权限改属主，也不该改。常见于 K8s securityContext.runAsUser。
if [ "$(id -u)" != "0" ]; then
    exec "$@"
fi

# ---- root 分支：仅做属主修正，随后立即降权 ----
mkdir -p "$DATA_DIR" 2>/dev/null || true

if [ -d "$DATA_DIR" ]; then
    current_uid="$(stat -c '%u' "$DATA_DIR" 2>/dev/null || echo unknown)"
    if [ "$current_uid" != "$APP_UID" ]; then
        # 仅在属主不对时递归修正，避免每次启动都遍历大目录
        if chown -R "$APP_UID:$APP_GID" "$DATA_DIR" 2>/dev/null; then
            echo "[entrypoint] 已修正 $DATA_DIR 属主为 $APP_UID:$APP_GID" >&2
        else
            echo "[entrypoint] 警告：无法修改 $DATA_DIR 属主（NFS / 只读挂载？）。" >&2
            echo "[entrypoint]       若启动报 unable to open database file，请在宿主机执行：" >&2
            echo "[entrypoint]       chown -R $APP_UID:$APP_GID <挂载到 $DATA_DIR 的宿主目录>" >&2
        fi
    fi
fi

# 降权执行。优先 setpriv（无 shell 参与，最干净）；
# slim 镜像不保证有 setpriv / su，但一定有 python，故保留 python 兜底。
if command -v setpriv >/dev/null 2>&1; then
    exec setpriv --reuid="$APP_UID" --regid="$APP_GID" --clear-groups "$@"
fi

if command -v python >/dev/null 2>&1; then
    exec python -c '
import os, sys
os.setgid(int(sys.argv[1]))
os.setgroups([])
os.setuid(int(sys.argv[2]))
os.execvp(sys.argv[3], sys.argv[3:])
' "$APP_GID" "$APP_UID" "$@"
fi

if command -v su >/dev/null 2>&1; then
    exec su -s /bin/sh -c 'exec "$0" "$@"' "$APP_USER" "$@"
fi

echo "[entrypoint] 错误：缺少 setpriv / python / su，无法降权到 $APP_USER。" >&2
echo "[entrypoint]       拒绝以 root 身份运行应用。" >&2
exit 1
