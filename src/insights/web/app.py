from fastapi import Depends, FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException
from starlette.middleware.sessions import SessionMiddleware

from insights import __version__
from insights.config import Settings
from insights.web import api, pages
from insights.web.problems import (
    ProblemError,
    handle_http_error,
    handle_problem,
    handle_unexpected_error,
    handle_validation_error,
)
from insights.web.security import check_security_settings, require_api_key, session_secret

SESSION_COOKIE = "insights_session"
SESSION_MAX_AGE_SECONDS = 8 * 60 * 60


def create_app(settings: Settings) -> FastAPI:
    check_security_settings(settings)
    app = FastAPI(title="TraceLite Insights", version=__version__)
    app.state.settings = settings
    app.add_middleware(
        SessionMiddleware,
        secret_key=session_secret(settings),
        session_cookie=SESSION_COOKIE,
        max_age=SESSION_MAX_AGE_SECONDS,
        same_site="lax",
    )
    app.mount("/static", StaticFiles(directory=pages.WEB_FOLDER / "static"), name="static")
    app.include_router(api.router, dependencies=[Depends(require_api_key)])
    app.include_router(api.health_router)
    app.include_router(pages.login_router)
    app.include_router(pages.router)
    app.add_exception_handler(ProblemError, handle_problem)
    app.add_exception_handler(RequestValidationError, handle_validation_error)
    app.add_exception_handler(HTTPException, handle_http_error)
    app.add_exception_handler(pages.LoginRequiredError, pages.handle_login_required)
    app.add_exception_handler(pages.PageError, pages.handle_page_error)
    app.add_exception_handler(Exception, handle_unexpected_error)
    return app
