import logging
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from app.api.routes import router
from app.core.bootstrap import create_schema, seed_data
from app.core.config import get_settings
from app.core.database import SessionLocal
from app.services.tool_queue import get_tool_queue_worker


logger = logging.getLogger(__name__)


def create_app() -> FastAPI:
    app = FastAPI(title="EvoHarnessAlert 告警处理平台", version="0.1.0")

    @app.middleware("http")
    async def no_cache_frontend_assets(request, call_next):
        response = await call_next(request)
        if request.url.path == "/" or request.url.path.endswith((".html", ".js", ".css")):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.on_event("startup")
    def startup() -> None:
        create_schema()
        db = SessionLocal()
        try:
            seed_data(db)
        finally:
            db.close()
        settings = get_settings()
        if not (settings.metrics_token or "").strip():
            logger.warning("METRICS_TOKEN 未配置：/metrics 对任意来源开放，生产环境请设置抓取令牌。")
        if settings.ai_provider.lower() == "mock":
            logger.warning(
                "AI_PROVIDER=mock：研判结果来自模板文案，不会调用大模型。"
                "如需真实模型请设置 AI_PROVIDER=openai 与 OPENAI_BASE_URL/OPENAI_API_KEY/OPENAI_MODEL 后重启。"
            )
        worker = get_tool_queue_worker(settings)
        worker.start()
        app.state.tool_queue_worker = worker

    @app.on_event("shutdown")
    def shutdown() -> None:
        worker = getattr(app.state, "tool_queue_worker", None)
        if worker is not None:
            worker.stop()

    app.include_router(router)
    static_dir = Path(__file__).resolve().parent / "static"
    app.mount("/", StaticFiles(directory=static_dir, html=True), name="static")
    return app


app = create_app()
