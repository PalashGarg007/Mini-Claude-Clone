"""Request ids: one id per incoming request, carried into logs, SQS events and the worker.

The gateway takes a client's `x-request-id` (if it is sane) or makes a new one, keeps it in a
context variable (asyncio tasks started inside the request inherit it, so the resumable answer
task logs with the same id), returns it as a response header, and puts it on every event it
publishes; the worker logs it next to its own work. One grep follows a message end to end.
"""
import contextvars
import re
from typing import Optional

from .ids import ulid

_current: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar("request_id", default=None)
_SANE = re.compile(r"^[A-Za-z0-9._:-]{8,64}$")


def new(incoming: Optional[str] = None) -> str:
    return incoming if incoming and _SANE.match(incoming) else ulid()


def current() -> Optional[str]:
    return _current.get()


def set_current(request_id: Optional[str]):
    return _current.set(request_id)


def reset(token) -> None:
    _current.reset(token)
