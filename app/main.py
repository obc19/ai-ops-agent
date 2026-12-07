"""FastAPI 入口：API + 内置控制台静态资源 + mock 控制面。"""

from __future__ import annotations

import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from app.api import api_router
from app.api.deps import ROLE_RANK, Role, resolve_role
from app.api.routes import mock as mock_routes
from app.config.constants import API_PREFIX, PROJECT_ROOT
from app.config.settings import get_settings
from app.scheduler import get_scheduler
from app.storage import get_store
from app.utils.clock import fmt_local, utc_now
from app.utils.logging import get_logger, setup_logging

settings = get_settings()
setup_logging()
logger = get_logger(__name__)

STARTED_AT = utc_now()

# 控制台静态产物：镜像里是 /app/frontend/dist，源码运行时是 ./frontend/dist
CONSOLE_DIST = PROJECT_ROOT / "frontend" / "dist"

# 这些前缀不是前端路由，不能被 SPA 兜底吞掉
_RESERVED_PREFIXES = ("api/", "_mock", "assets/", "docs", "redoc", "openapi.json", "healthz")


def console_status() -> dict:
    """控制台产物的现状。

    前端没进镜像时，/ 以前只会安安静静返回一页提示，日志里一个字都没有——
    部署完「打不开界面」就是这么被误当成 bug 的。所以状态必须能被查到。
    """
    index_file = CONSOLE_DIST / "index.html"
    assets_dir = CONSOLE_DIST / "assets"
    asset_count = len(list(assets_dir.glob("*"))) if assets_dir.is_dir() else 0
    return {
        "built": index_file.exists(),
        "path": str(CONSOLE_DIST),
        "assets": asset_count,
    }


def _fallback_html(status: dict) -> str:
    """前端缺失时的说明页：直接告诉人「重建镜像」，而不是让人去猜。"""
    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><title>ai-ops-agent</title>
<style>body{{font-family:system-ui,-apple-system,"Segoe UI",sans-serif;margin:0;padding:48px;
background:#0b1020;color:#e8ecf6}}h1{{font-size:22px;margin:0 0 12px}}p{{color:#a9b4cc;line-height:1.9}}
code,pre{{background:#161d33;padding:2px 6px;border-radius:4px;color:#cfe0ff}}
pre{{padding:12px 14px;line-height:1.6;overflow-x:auto}}a{{color:#6ea8fe}}</style></head>
<body><h1>后端已启动，但控制台前端不在这份产物里</h1>
<p>进程没有找到 <code>{status["path"]}/index.html</code>，所以这里只能给出提示页。</p>
<p><b>用 Docker 部署：</b>说明容器跑的是旧镜像（<code>docker compose up -d</code> 不会自动重建镜像）。
重新构建一次即可：</p>
<pre>cd deploy
docker compose build --no-cache
docker compose up -d</pre>
<p>确认镜像里到底有没有前端：<code>docker compose exec ai-ops-agent ls /app/frontend/dist</code></p>
<p><b>源码运行：</b><code>cd frontend &amp;&amp; npm install &amp;&amp; npm run build</code> 后刷新本页。</p>
<p>API 文档：<a href="/docs">/docs</a>　｜　健康检查：<a href="/healthz">/healthz</a>（其中的 console.built 字段即为本状态）</p>
</body></html>"""


@asynccontextmanager
async def lifespan(app: FastAPI):
    get_store()
    logger.info(
        "%s v%s 启动｜mock=%s｜检测周期=%ss｜数据目录=%s",
        settings.app_name,
        settings.version,
        settings.mock_mode,
        settings.detect_interval,
        settings.data_dir,
    )
    console = console_status()
    if console["built"]:
        logger.info("控制台前端已就绪：%s（%d 个静态资源）", console["path"], console["assets"])
    else:
        logger.warning(
            "控制台前端未打包：%s 不存在，访问 / 只会看到提示页。\n"
            "  Docker：cd deploy && docker compose build --no-cache && docker compose up -d\n"
            "  源码：  cd frontend && npm install && npm run build",
            console["path"],
        )
    await get_scheduler().start()
    try:
        if settings.llm_enabled:
            logger.info(
                "模型已接入：%s @ %s（密钥 %s）",
                settings.llm_model,
                settings.llm_provider,
                settings.llm_key_masked,
            )
        else:
            key_state = (
                "容器进程里根本没有 LLM_API_KEY 这个变量"
                if "LLM_API_KEY" not in os.environ
                else "LLM_API_KEY 存在但为空"
            )
            logger.warning(
                "=" * 72
                + f"\n未检测到 LLM_API_KEY（{key_state}）：诊断链路将退化为规则模式。\n"
                "AIOps 的价值来自模型对指标的推理，请先配置密钥后重启：\n"
                "  .env：LLM_API_KEY=sk-xxx（可选覆盖 LLM_BASE_URL / LLM_MODEL）\n"
                "  Docker：compose 只读 deploy/.env，密钥在仓库根目录 .env 时\n"
                "          需由 compose 的 env_file 指过去，然后 docker compose up -d --force-recreate\n"
                "  自查变量到底进没进容器：docker compose exec ai-ops-agent env | grep -i llm\n"
                "配置后打开控制台，顶部横幅点「测试连接」即可验证是否真的连通。\n"
                + "=" * 72
            )
        yield
    finally:
        await get_scheduler().stop()


app = FastAPI(
    title="ai-ops-agent",
    version=settings.version,
    description="基于 Python 的轻量级 AI 智能体故障排查工具（骨架版）",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

@app.middleware("http")
async def auth_guard(request: Request, call_next):
    """三角色守卫：读操作需 viewer，写操作需 operator，mock 控制面同样受限。"""
    if not settings.auth_enabled:
        return await call_next(request)

    path = request.url.path
    if not (path.startswith(API_PREFIX) or path.startswith("/_mock")):
        return await call_next(request)

    role = resolve_role(
        request.headers.get("authorization"), request.headers.get("x-auth-token")
    )
    if role is None:
        return JSONResponse(
            {"detail": "鉴权失败：请提供有效的 Token（Authorization: Bearer <TOKEN> 或 X-Auth-Token）"},
            status_code=401,
            headers={"WWW-Authenticate": "Bearer"},
        )

    need = Role.VIEWER if request.method in ("GET", "HEAD", "OPTIONS") else Role.OPERATOR
    if ROLE_RANK[role] < ROLE_RANK[need]:
        return JSONResponse(
            {"detail": f"权限不足：该操作需要 {need.value} 及以上角色（当前 {role.value}）"},
            status_code=403,
        )
    return await call_next(request)


app.include_router(api_router, prefix=API_PREFIX)
app.include_router(mock_routes.router)


@app.get("/healthz", tags=["meta"], summary="健康检查（容器探针）")
async def healthz() -> JSONResponse:
    scheduler = get_scheduler()
    return JSONResponse(
        {
            "status": "ok",
            "app": settings.app_name,
            "version": settings.version,
            "mock_mode": settings.mock_mode,
            "scheduler_running": scheduler.running,
            "scheduler_rounds": scheduler.rounds,
            "uptime_seconds": round((utc_now() - STARTED_AT).total_seconds(), 1),
            "started_at": fmt_local(STARTED_AT),
            # built=false 就是「镜像里没带控制台」，排障第一眼看这里
            "console": console_status(),
            "llm": {
                "configured": settings.llm_enabled,
                "model": settings.llm_model,
                "provider": settings.llm_provider,
                "mode": "llm" if settings.llm_enabled else "rules",
            },
        }
    )


@app.get("/", include_in_schema=False)
async def index():
    index_file = CONSOLE_DIST / "index.html"
    if index_file.exists():
        return FileResponse(index_file)
    return HTMLResponse(_fallback_html(console_status()))


# 挂载必须写在下面的兜底路由之前：Starlette 按注册顺序匹配，
# 顺序反了 /assets/*.js 会先被 catch-all 命中，页面变成白屏。
if CONSOLE_DIST.is_dir():
    app.mount(
        "/assets",
        StaticFiles(directory=CONSOLE_DIST / "assets", check_dir=False),
        name="assets",
    )


@app.get("/{full_path:path}", include_in_schema=False)
async def spa_fallback(full_path: str):
    """控制台用 hash 路由，这里只是兜底：

    直接把 /remediation 这类链接发给同事时也要能落到控制台，而不是 404。
    带后缀的（.js/.png/.ico）和 API 前缀一律不拦，避免把真实 404 变成 200 的 HTML。
    """
    last_segment = full_path.rsplit("/", 1)[-1]
    if full_path.startswith(_RESERVED_PREFIXES) or "." in last_segment:
        return JSONResponse({"detail": "Not Found"}, status_code=404)
    index_file = CONSOLE_DIST / "index.html"
    if index_file.exists():
        return FileResponse(index_file)
    return HTMLResponse(_fallback_html(console_status()), status_code=503)


def run() -> None:
    import uvicorn

    uvicorn.run(
        "app.main:app",
        host=settings.host,
        port=settings.port,
        log_level=settings.log_level.lower(),
        access_log=False,
    )


if __name__ == "__main__":
    run()
