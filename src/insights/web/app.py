from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException

from insights import __version__
from insights.config import Settings
from insights.web import api
from insights.web.problems import (
    ProblemError,
    handle_http_error,
    handle_problem,
    handle_unexpected_error,
    handle_validation_error,
)


def create_app(settings: Settings) -> FastAPI:
    app = FastAPI(title="TraceLite Insights", version=__version__)
    app.state.settings = settings
    app.include_router(api.router)
    app.include_router(api.health_router)
    app.add_exception_handler(ProblemError, handle_problem)
    app.add_exception_handler(RequestValidationError, handle_validation_error)
    app.add_exception_handler(HTTPException, handle_http_error)
    app.add_exception_handler(Exception, handle_unexpected_error)
    return app
