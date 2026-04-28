from __future__ import annotations

from typing import Generic, Optional, TypeVar
from uuid import uuid4

from pydantic import BaseModel, Field

T = TypeVar("T")


class ResponseMeta(BaseModel):
    version: str = "v2"
    request_id: str = Field(default_factory=lambda: uuid4().hex)


class ErrorBody(BaseModel):
    code: str
    message: str


class ApiResponse(BaseModel, Generic[T]):
    data: T
    meta: ResponseMeta = Field(default_factory=ResponseMeta)
    error: None = None


class ApiErrorResponse(BaseModel):
    data: None = None
    meta: ResponseMeta = Field(default_factory=ResponseMeta)
    error: ErrorBody


def ok(data: T) -> ApiResponse[T]:
    return ApiResponse[T](data=data)
