"""FastAPI application: router and error handlers."""

from fastapi import FastAPI

from app.api import router
from app.errors import install_error_handlers


def create_app() -> FastAPI:
    app = FastAPI()
    install_error_handlers(app)
    app.include_router(router)
    return app


app = create_app()
