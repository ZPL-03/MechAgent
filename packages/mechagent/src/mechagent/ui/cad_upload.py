"""Studio CAD 请求的大小、编码和内容类型边界。"""

from __future__ import annotations

import base64
import binascii
from collections.abc import Callable, Coroutine
from typing import Annotated, Any

from fastapi import HTTPException, Request, Response
from fastapi.routing import APIRoute
from pydantic import Field
from starlette.types import Message

from mechagent.orchestrator.cad_case import MAX_CAD_BYTES
from mechagent.orchestrator.structured_case import MAX_CASE_INPUT_BYTES

_ENCODED_CAD_BYTES = ((MAX_CAD_BYTES + 2) // 3) * 4
_MAX_UPLOAD_BODY = _ENCODED_CAD_BYTES + MAX_CASE_INPUT_BYTES
CADBase64 = Annotated[
    str,
    Field(
        min_length=4, max_length=_ENCODED_CAD_BYTES, json_schema_extra={"contentEncoding": "base64"}
    ),
]


def decode_cad_upload(value: str) -> bytes:
    try:
        content = base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise HTTPException(422, "content_base64 必须是有效的 Base64。") from exc
    if not 0 < len(content) <= MAX_CAD_BYTES:
        raise HTTPException(413, "CAD 文件必须为 1 字节至 8 MiB。")
    return content


class BoundedCADRoute(APIRoute):
    """先限制请求字节数，再交给 FastAPI 解析 JSON 和参数。"""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handle = super().get_route_handler()

        async def receive_bounded(request: Request) -> Response:
            if (
                request.headers.get("Content-Type", "").split(";", maxsplit=1)[0].strip().lower()
                != "application/json"
            ):
                raise HTTPException(415, "CAD 接口使用 application/json。")
            length = request.headers.get("Content-Length")
            if length is not None:
                if not length.isascii() or not length.isdecimal() or len(length) > 20:
                    raise HTTPException(400, "Content-Length 无效。")
                if int(length) > _MAX_UPLOAD_BODY:
                    raise HTTPException(413, "CAD 请求体超过大小限制。")
            body = bytearray()
            async for chunk in request.stream():
                if len(body) + len(chunk) > _MAX_UPLOAD_BODY:
                    raise HTTPException(413, "CAD 请求体超过大小限制。")
                body.extend(chunk)

            async def receive() -> Message:
                return {"type": "http.request", "body": bytes(body), "more_body": False}

            return await handle(Request(request.scope, receive=receive))

        return receive_bounded
