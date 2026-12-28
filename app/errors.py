"""Turns errors into a page for browsers and JSON for everything else."""

import logging

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from starlette.exceptions import HTTPException

from app.planning_store import JobStateError
from app.web import render, wants_html

logger = logging.getLogger(__name__)

TITLES = {
    400: "That didn't work",
    401: "Sign in first",
    403: "Not allowed",
    404: "Page not found",
    405: "That didn't work",
    409: "Not available right now",
    422: "Something is missing",
    500: "Something went wrong",
}


def error_response(request: Request, status_code: int, message: str) -> Response:
    if not wants_html(request):
        return JSONResponse({"detail": message}, status_code=status_code)
    return render(
        request,
        "error.html",
        status_code=status_code,
        page_title=TITLES.get(status_code, TITLES[500]),
        error_status=status_code,
        message=message,
    )


def add_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(HTTPException)
    async def http_error(request: Request, error: HTTPException) -> Response:
        message = str(error.detail)
        if error.status_code == 404 and message == "Not Found":
            message = "There's nothing at this address."
        return error_response(request, error.status_code, message)

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request: Request, error: RequestValidationError) -> Response:
        if wants_html(request):
            message = "The form was missing something. Go back and try again."
            return error_response(request, 422, message)
        return JSONResponse({"detail": jsonable_encoder(error.errors())}, status_code=422)

    @app.exception_handler(JobStateError)
    async def job_moved_on(request: Request, error: JobStateError) -> Response:
        return error_response(request, 409, str(error))

    @app.exception_handler(Exception)
    async def unexpected_error(request: Request, error: Exception) -> Response:
        logger.error("Unhandled error on %s", request.url.path, exc_info=error)
        return error_response(request, 500, "DraftGate hit a problem. It has been logged.")
