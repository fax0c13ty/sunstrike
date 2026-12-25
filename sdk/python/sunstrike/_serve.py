"""Uvicorn factory: each worker imports the user's application exactly once."""

import os

from fastapi import FastAPI
from uvicorn.importer import import_from_string

from .spa import attach_frontend


def create_app() -> FastAPI:
    app = import_from_string(os.environ["SUNSTRIKE_ASGI_APP"])
    if not isinstance(app, FastAPI):
        app = app()
    if not isinstance(app, FastAPI):
        raise TypeError("sunstrike serve expects a FastAPI application or a FastAPI factory")
    attach_frontend(app, os.environ["SUNSTRIKE_DIST"], os.environ["SUNSTRIKE_API_PREFIX"])
    return app
