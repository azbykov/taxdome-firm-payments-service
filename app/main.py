"""FastAPI application: router and error handlers."""

from fastapi import FastAPI

from app.errors import install_error_handlers


def create_app() -> FastAPI:
    app = FastAPI()
    install_error_handlers(app)
    return app


app = create_app()
