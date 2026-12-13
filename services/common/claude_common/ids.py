"""Time-sortable IDs (ULID format: 48-bit ms timestamp + 80 random bits, Crockford base32).

Sorting a DynamoDB sort key like MSG#<ulid> sorts messages by creation time,
with no separate timestamp attribute and no clock-collision problem.
"""
import os
import threading
import time
from datetime import datetime, timezone

_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_lock = threading.Lock()
_last = [0, 0]      # last (ms, random) issued by this process


def ulid(now_ms: int = None) -> str:
    """Monotonic within a process: two IDs in the same millisecond still sort in
    creation order (the random part is incremented instead of redrawn)."""
    ms = int(time.time() * 1000) if now_ms is None else now_ms
    with _lock:
        if ms <= _last[0]:
            ms, rand = _last[0], _last[1] + 1
        else:
            rand = int.from_bytes(os.urandom(10), "big") >> 1    # headroom for increments
        _last[0], _last[1] = ms, rand
    value = (ms << 80) | (rand & ((1 << 80) - 1))
    out = []
    for _ in range(26):
        out.append(_ALPHABET[value & 31])
        value >>= 5
    return "".join(reversed(out))


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
