from fastapi import Depends, FastAPI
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
from insights.web.security import check_security_settings, require_api_key


def create_app(settings: Settings) -> FastAPI:
    check_security_settings(settings)
    app = FastAPI(title="TraceLite Insights", version=__version__)
    app.state.settings = settings
    app.include_router(api.router, dependencies=[Depends(require_api_key)])
    app.include_router(api.health_router)
    app.add_exception_handler(ProblemError, handle_problem)
    app.add_exception_handler(RequestValidationError, handle_validation_error)
    app.add_exception_handler(HTTPException, handle_http_error)
    app.add_exception_handler(Exception, handle_unexpected_error)
    return app
