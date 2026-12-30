"""全局统一业务异常与 FastAPI 异常处理器（严格输出 ApiErrorResponse 中文结构）。"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.config import ConfigError
from app.gemini_extractor import GeminiExtractionError
from app.models import ApiErrorResponse

logger = logging.getLogger(__name__)

_HTTP_STATUS_CODE_MAP: dict[int, str] = {
    400: "BAD_REQUEST",
    401: "UNAUTHORIZED",
    403: "FORBIDDEN",
    404: "NOT_FOUND",
    405: "METHOD_NOT_ALLOWED",
    409: "CONFLICT",
    413: "PAYLOAD_TOO_LARGE",
    415: "UNSUPPORTED_MEDIA_TYPE",
    422: "VALIDATION_ERROR",
    429: "TOO_MANY_REQUESTS",
    500: "INTERNAL_SERVER_ERROR",
    502: "UPSTREAM_AI_ERROR",
    503: "SERVICE_UNAVAILABLE",
}

_DEFAULT_HTTP_CN_MESSAGES: dict[int, str] = {
    400: "请求参数不合法，请检查后重试。",
    404: "请求的接口路径或资源不存在。",
    405: "当前接口不支持该 HTTP 请求方法。",
    415: "不支持的请求内容类型。",
    422: "请求参数格式校验未通过。",
    500: "服务器内部处理异常，请稍后重试。",
}


class AppAPIError(Exception):
    """可预期的业务与接口校验异常。"""

    def __init__(
        self,
        status_code: int,
        error_code: str,
        message: str,
        detail: Any = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error_code = error_code
        self.message = message
        self.detail = detail


def _json_error(
    status_code: int,
    error_code: str,
    message: str,
    detail: Any = None,
) -> JSONResponse:
    payload = ApiErrorResponse(
        error_code=error_code,
        message=message,
        detail=detail,
    )
    return JSONResponse(status_code=status_code, content=payload.model_dump())


def _translate_validation_error(exc: RequestValidationError) -> str:
    """将 FastAPI/Pydantic 默认英文校验错误列表翻译为干练可读的中文提示。"""
    errors = exc.errors()
    if not errors:
        return "请求参数校验未通过，请检查输入格式。"

    messages: list[str] = []
    for err in errors[:3]:
        loc_parts = [
            str(p)
            for p in err.get("loc", ())
            if str(p) not in {"query", "body", "path", "header"}
        ]
        param_label = ".".join(loc_parts) if loc_parts else "请求体"
        err_type = str(err.get("type", ""))
        ctx = err.get("ctx") or {}

        if err_type == "missing":
            messages.append(f"缺少必填参数「{param_label}」")
        elif err_type == "json_invalid":
            messages.append("请求体不是合法的 JSON 格式")
        elif err_type == "enum":
            expected = ctx.get("expected", "")
            messages.append(f"参数「{param_label}」取值不在允许范围内（可选值：{expected}）")
        elif "int" in err_type:
            messages.append(f"参数「{param_label}」必须为有效整数")
        elif "bool" in err_type:
            messages.append(f"参数「{param_label}」必须为布尔值（true/false）")
        elif err_type == "value_error" and ctx.get("error"):
            messages.append(f"参数「{param_label}」校验失败：{ctx['error']}")
        else:
            messages.append(f"参数「{param_label}」格式不合法")

    suffix = f"（另有 {len(errors) - 3} 项错误）" if len(errors) > 3 else ""
    return "请求参数校验不通过：" + "；".join(messages) + suffix + "。"


def register_exception_handlers(app: FastAPI) -> None:
    """在 FastAPI 实例上注册全局统一异常拦截器。"""

    @app.exception_handler(AppAPIError)
    async def _handle_app_api_error(_request: Request, exc: AppAPIError) -> JSONResponse:
        return _json_error(
            status_code=exc.status_code,
            error_code=exc.error_code,
            message=exc.message,
            detail=exc.detail,
        )

    @app.exception_handler(ConfigError)
    async def _handle_config_error(_request: Request, exc: ConfigError) -> JSONResponse:
        return _json_error(
            status_code=500,
            error_code="CONFIG_ERROR",
            message=str(exc),
            detail=None,
        )

    @app.exception_handler(GeminiExtractionError)
    async def _handle_gemini_error(
        _request: Request, exc: GeminiExtractionError
    ) -> JSONResponse:
        return _json_error(
            status_code=502,
            error_code="AI_EXTRACTION_FAILED",
            message=str(exc),
            detail=None,
        )

    @app.exception_handler(RequestValidationError)
    async def _handle_validation_error(
        _request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        return _json_error(
            status_code=422,
            error_code="VALIDATION_ERROR",
            message=_translate_validation_error(exc),
            detail=None,
        )

    @app.exception_handler(StarletteHTTPException)
    async def _handle_http_exception(
        _request: Request, exc: StarletteHTTPException
    ) -> JSONResponse:
        code = _HTTP_STATUS_CODE_MAP.get(exc.status_code, f"HTTP_{exc.status_code}")
        raw_detail = exc.detail if isinstance(exc.detail, str) else ""
        # 若为框架自带的纯英文默认短语，替换为中文友好提示
        if not raw_detail or raw_detail in {
            "Not Found",
            "Method Not Allowed",
            "Bad Request",
            "Internal Server Error",
            "Unprocessable Entity",
        }:
            msg = _DEFAULT_HTTP_CN_MESSAGES.get(
                exc.status_code, f"请求处理失败（HTTP {exc.status_code}）。"
            )
        else:
            msg = raw_detail
        return _json_error(
            status_code=exc.status_code,
            error_code=code,
            message=msg,
            detail=None,
        )

    @app.exception_handler(Exception)
    async def _handle_unexpected_error(
        request: Request, exc: Exception
    ) -> JSONResponse:
        logger.exception("Unhandled server error on %s %s", request.method, request.url.path)
        return _json_error(
            status_code=500,
            error_code="INTERNAL_SERVER_ERROR",
            message="服务器内部发生未预期异常，请稍后重试或查看服务端日志。",
            detail=None,
        )
