"""FastAPI application: router and error handlers."""

from fastapi import FastAPI
from sqlalchemy import Engine

from app import health
from app.api import router
from app.config import Settings, load_settings
from app.db import make_engine
from app.errors import install_error_handlers
from app.request_log import RequestLogMiddleware, configure_logging


def create_app(settings: Settings | None = None, engine: Engine | None = None) -> FastAPI:
    settings = settings or load_settings()
    app = FastAPI()
    app.state.settings = settings
    # create_engine does not connect; the first request opens the first connection.
    app.state.engine = engine if engine is not None else make_engine(settings)
    install_error_handlers(app)
    app.add_middleware(RequestLogMiddleware)
    configure_logging()
    app.include_router(router)
    app.include_router(health.router)
    return app


app = create_app()
