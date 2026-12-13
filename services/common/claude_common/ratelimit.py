"""Token-bucket arithmetic, ported from W10 scripts/standin/limiters.py (TokenBucket).

The bucket holds `burst` tokens and refills at `rate` per second. The W10 version
lived in memory; here the state lives in DynamoDB (store.take_tokens) so it survives
restarts and is shared by every gateway task.

Three buckets per principal, like the Claude API:
  rpm   requests per minute                 cost 1 per request
  itpm  input tokens per minute             cost = exact prompt tokens (/tokenize)
  otpm  output tokens per minute            PRE-CHARGED max_tokens, unused part refunded
                                            (charging only after the fact lets a burst
                                            of parallel requests overdraw the bucket)
"""


def refill(tokens: float, last: float, now: float, rate_per_s: float, burst: float) -> float:
    # a clock that steps BACKWARDS must never take tokens away (W10)
    return min(burst, tokens + max(0.0, now - last) * rate_per_s)


def per_minute(limit: float):
    """(rate_per_second, burst) for a per-minute limit: refill evenly, burst = one minute."""
    return limit / 60.0, float(limit)
