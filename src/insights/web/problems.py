from http import HTTPStatus

from fastapi import Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException

PROBLEM_MEDIA_TYPE = "application/problem+json"
INVALID_REQUEST_TITLE = "Invalid request"
INVALID_REQUEST_DETAIL = "The request contains invalid fields."
UNEXPECTED_ERROR_DETAIL = "An unexpected error occurred."
INVALID_VALUE_MESSAGE = "has an invalid value"
HTTP_ERROR_DETAILS = {
    HTTPStatus.NOT_FOUND: "No resource exists at this path.",
    HTTPStatus.METHOD_NOT_ALLOWED: "This method is not allowed for this resource.",
}


class ProblemError(Exception):
    def __init__(
        self, status: int, title: str, detail: str, headers: dict[str, str] | None = None
    ) -> None:
        super().__init__(detail)
        self.status = status
        self.title = title
        self.detail = detail
        self.headers = headers


def invalid_field(field: str, message: str) -> RequestValidationError:
    return RequestValidationError(
        [{"loc": ("query", field), "msg": message, "type": "value_error"}]
    )


def problem_response(
    request: Request,
    status: int,
    title: str,
    detail: str,
    errors: list[dict[str, str]] | None = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    body: dict[str, object] = {
        "type": "about:blank",
        "title": title,
        "status": status,
        "detail": detail,
        "instance": request.url.path,
    }
    if errors is not None:
        body["errors"] = errors
    return JSONResponse(body, status_code=status, media_type=PROBLEM_MEDIA_TYPE, headers=headers)


def handle_problem(request: Request, error: ProblemError) -> JSONResponse:
    return problem_response(request, error.status, error.title, error.detail, headers=error.headers)


def handle_validation_error(request: Request, error: RequestValidationError) -> JSONResponse:
    errors = sorted(
        (
            {"field": field_name(item["loc"]), "message": error_message(item)}
            for item in error.errors()
        ),
        key=lambda item: (item["field"], item["message"]),
    )
    return problem_response(
        request,
        HTTPStatus.BAD_REQUEST,
        INVALID_REQUEST_TITLE,
        INVALID_REQUEST_DETAIL,
        errors=errors,
    )


def handle_http_error(request: Request, error: HTTPException) -> JSONResponse:
    status = HTTPStatus(error.status_code)
    detail = HTTP_ERROR_DETAILS.get(status, "The request could not be completed.")
    return problem_response(request, status.value, status.phrase, detail, headers=error.headers)


def handle_unexpected_error(request: Request, error: Exception) -> JSONResponse:
    status = HTTPStatus.INTERNAL_SERVER_ERROR
    return problem_response(request, status.value, status.phrase, UNEXPECTED_ERROR_DETAIL)


def field_name(location: tuple[str | int, ...]) -> str:
    parts = location[1:] if len(location) > 1 else location
    return ".".join(str(part) for part in parts)


def error_message(item: dict[str, object]) -> str:
    if str(item["type"]).endswith("_parsing"):
        return INVALID_VALUE_MESSAGE
    return str(item["msg"])
