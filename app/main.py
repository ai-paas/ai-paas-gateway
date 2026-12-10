import logging
from contextlib import asynccontextmanager

import uvicorn
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.config import settings
from app.logging_config import configure_logging
from app.middleware import RequestLoggingMiddleware
from app.routes import (
    any_cloud,
    auth,
    dashboard,
    dataset,
    hub_connect,
    knowledge_base,
    learning,
    me_dashboard,
    member,
    model,
    model_improvement,
    prompt,
    service,
    workflow,
)

configure_logging()
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("Starting AIPaaS Gateway API")
    from app.scheduler import start_scheduler, stop_scheduler
    start_scheduler()  # ENABLE_SCHEDULER=false면 no-op
    try:
        yield
    finally:
        stop_scheduler()
        logger.info("Shutting down AIPaaS Gateway API")


def api_docs_urls(enabled: bool) -> dict:
    """Swagger UI, ReDoc, OpenAPI 스키마 경로. 운영(기본)에서는 열지 않는다(무인증 API 목록 수집 방지)."""
    if not enabled:
        return {"docs_url": None, "redoc_url": None, "openapi_url": None}
    return {"docs_url": "/docs", "redoc_url": "/redoc", "openapi_url": f"{settings.API_V1_STR}/openapi.json"}


app = FastAPI(
    title=settings.PROJECT_NAME,
    description="AI PaaS Gateway API with Proxy Support",
    version="1.0.0",
    **api_docs_urls(settings.IS_DEV),
    lifespan=lifespan,
    swagger_ui_parameters={
        "docExpansion": "none",
    },
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ALLOW_ORIGINS,
    allow_origin_regex=settings.CORS_ALLOW_ORIGIN_REGEX or None,
    allow_credentials=settings.CORS_ALLOW_CREDENTIALS,
    allow_methods=settings.CORS_ALLOW_METHODS,
    allow_headers=settings.CORS_ALLOW_HEADERS,
)
app.add_middleware(RequestLoggingMiddleware)

app.include_router(auth.router, prefix=settings.API_V1_STR)
app.include_router(service.router, prefix=settings.API_V1_STR)
app.include_router(member.router, prefix=settings.API_V1_STR)
app.include_router(workflow.router, prefix=settings.API_V1_STR)
app.include_router(dataset.router, prefix=settings.API_V1_STR)
app.include_router(learning.router, prefix=settings.API_V1_STR)
app.include_router(model_improvement.router, prefix=settings.API_V1_STR)
app.include_router(model.router, prefix=settings.API_V1_STR)
app.include_router(prompt.router, prefix=settings.API_V1_STR)
app.include_router(knowledge_base.router, prefix=settings.API_V1_STR)
app.include_router(hub_connect.router, prefix=settings.API_V1_STR)
app.include_router(any_cloud.router_cluster, prefix=settings.API_V1_STR)
app.include_router(any_cloud.router_helm, prefix=settings.API_V1_STR)
app.include_router(any_cloud.router_monit, prefix=settings.API_V1_STR)
app.include_router(any_cloud.router_package, prefix=settings.API_V1_STR)
app.include_router(any_cloud.router_catalog, prefix=settings.API_V1_STR)
app.include_router(any_cloud.router_ops, prefix=settings.API_V1_STR)
app.include_router(any_cloud.router_provider, prefix=settings.API_V1_STR)
app.include_router(any_cloud.router_credential, prefix=settings.API_V1_STR)
app.include_router(any_cloud.router_addon, prefix=settings.API_V1_STR)
app.include_router(any_cloud.router_admin, prefix=settings.API_V1_STR)
app.include_router(any_cloud.router_obs, prefix=settings.API_V1_STR)
app.include_router(any_cloud.router_workflow, prefix=settings.API_V1_STR)
app.include_router(any_cloud.router_admin_cluster, prefix=settings.API_V1_STR)
app.include_router(any_cloud.router_admin_agent, prefix=settings.API_V1_STR)
app.include_router(any_cloud.router_fleet, prefix=settings.API_V1_STR)
app.include_router(any_cloud.router_vm, prefix=settings.API_V1_STR)
app.include_router(any_cloud.router_node, prefix=settings.API_V1_STR)
app.include_router(any_cloud.router_events, prefix=settings.API_V1_STR)
app.include_router(any_cloud.router_shell, prefix=settings.API_V1_STR)
app.include_router(dashboard.router, prefix=settings.API_V1_STR)
app.include_router(me_dashboard.router, prefix=settings.API_V1_STR)


@app.get("/")
def read_root():
    return {
        "message": "AIPaaS Gateway Management API",
        "version": "1.0.0",
        "docs_url": app.docs_url,
        "api_prefix": settings.API_V1_STR,
    }


@app.get("/health")
def health_check():
    return {
        "status": "healthy",
        "database_configured": bool(settings.DATABASE_URL),
    }


if __name__ == "__main__":
    uvicorn.run(
        "app.main:app",
        host=settings.HOST,
        port=settings.PORT,
        reload=settings.DEBUG,
        log_level=settings.LOG_LEVEL,
        access_log=settings.LOG_UVICORN_ACCESS_ENABLED,
    )
