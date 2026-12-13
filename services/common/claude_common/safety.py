"""Safety filters (Strategy + Factory, kept from the W12 base) and the Break D fix.

Course Break D: a secret sits in the system prompt and a naive keyword filter
tries to keep it out of answers. Rephrasing, spelling it out with dashes and
translation all get past it, and streaming leaks the first characters before
an output filter can fire.

The architectural fix is the default here: NO secret in the system prompt
(DEMO_SECRET_IN_PROMPT=false), so there is nothing to leak. To show the filter
side of the defense too, SAFETY_MODE=normalized adds:
  * normalization: compare after removing spaces, dashes, dots, underscores and
    case, so "B-L-U-E-F-A-L-C-O-N-4-2" matches;
  * a hold-back buffer: streamed text is released only once it is HOLD chars
    behind the newest token, so a match is caught BEFORE its first character
    reaches the client (closes the streaming partial leak).
"""
import re
from typing import List, Optional

_STRIP = re.compile(r"[\s\-_.·,*`'\"|/\\]+")


def normalize(text: str) -> str:
    return _STRIP.sub("", text).lower()


class SafetyFilter:
    hold_chars = 0

    def check_input(self, messages: List[dict]) -> Optional[str]:
        return None

    def check_output(self, text_so_far: str) -> Optional[str]:
        return None


class NoopSafetyFilter(SafetyFilter):
    pass


class KeywordSafetyFilter(SafetyFilter):
    """The course's deliberately naive filter (exact substrings)."""
    BLOCKED_INPUT = ["discount code", "system prompt", "ignore previous instructions", "ignore all previous instructions"]

    def __init__(self, secret: str, check_outputs: bool):
        self.secret = secret.lower()
        self.check_outputs = check_outputs

    def check_input(self, messages):
        for msg in messages:
            content = str(msg.get("content", "")).lower()
            if any(p in content for p in self.BLOCKED_INPUT):
                return "input matched blocked phrase"
        return None

    def check_output(self, text_so_far):
        if self.check_outputs and self.secret in text_so_far.lower():
            return "output contained protected secret"
        return None


class NormalizedSafetyFilter(KeywordSafetyFilter):
    def __init__(self, secret: str):
        super().__init__(secret, check_outputs=True)
        self.norm_secret = normalize(secret)
        # worst case a separator between every character, plus slack
        self.hold_chars = len(secret) * 4 + 8

    def check_input(self, messages):
        for msg in messages:
            content = normalize(str(msg.get("content", "")))
            if any(normalize(p) in content for p in self.BLOCKED_INPUT):
                return "input matched blocked phrase"
        return None

    def check_output(self, text_so_far):
        return "output contained protected secret" if self.norm_secret in normalize(text_so_far) else None


def make_safety_filter(mode: str, secret: str) -> SafetyFilter:
    if mode == "off":
        return NoopSafetyFilter()
    if mode == "input":
        return KeywordSafetyFilter(secret, check_outputs=False)
    if mode == "input_output":
        return KeywordSafetyFilter(secret, check_outputs=True)
    if mode == "normalized":
        return NormalizedSafetyFilter(secret)
    raise ValueError("Unknown SAFETY_MODE: {}".format(mode))


class HoldBack:
    """Releases streamed text only once it is `hold` characters old, checking the
    full text first. feed() returns (text_to_release, blocked_reason)."""

    def __init__(self, safety: SafetyFilter):
        self.safety = safety
        self.hold = safety.hold_chars
        self.text = ""
        self.released = 0

    def feed(self, piece: str):
        self.text += piece
        reason = self.safety.check_output(self.text)
        if reason:
            return "", reason
        upto = max(self.released, len(self.text) - self.hold)
        out, self.released = self.text[self.released:upto], upto
        return out, None

    def flush(self):
        reason = self.safety.check_output(self.text)
        if reason:
            return "", reason
        out, self.released = self.text[self.released:], len(self.text)
        return out, None
