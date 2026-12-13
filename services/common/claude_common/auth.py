"""Authentication: who is calling? (Week 10 Cognito + the stdlib RS256 verifier).

Three credentials, three routes:
  chat UI  /api/*     Bearer JWT: Cognito access token on AWS, or a token from the
                      local dev issuer (AUTH_MODE=local). The same strict verifier
                      checks both. user id = the token's `sub`, never a body field,
                      which closes the spoofable-user_id hole from the course notebook.
  /v1/chat            V1_AUTH picks the accepted credentials (course load tests):
                      key   x-api-key header; keys from Secrets Manager on AWS, each
                            mapped to a principal that owns the rate-limit buckets
                      oauth Bearer access token from the OAuth2 client-credentials grant
                            (machine-to-machine): locally the gateway's POST /oauth2/token,
                            on AWS the Cognito domain's /oauth2/token. Same verifier,
                            plus an allowed client_id and the required scope
                      open  no credential (the course's keyless files), optionally limited
                            to V1_OPEN_CIDRS; one shared "open" principal
                      The body user_id is only ever a label.
  /internal/*         x-internal-token shared with the worker.

verify_strict is ported from W10 scripts/standin/tokens.py: the algorithm is fixed by
US (RS256 only, so no `alg: none`, no HS256 confusion), the signature is checked
first, then exp/nbf/iss/client_id/token_use.
"""
import base64
import hashlib
import hmac
import ipaddress
import json
import secrets
import time
from typing import Dict, Optional

import httpx

E = 65537
SHA256_PREFIX = bytes.fromhex("3031300d060960864801650304020105000420")
LOCAL_ISSUER = "mini-claude-local-dev"
LOCAL_CLIENT_ID = "mini-claude-local-spa"
JWKS_REFRESH_MIN_S = 60


class AuthError(Exception):
    pass


# ---------------------------------------------------------------------- JWT primitives (W10)
def b64u(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def b64u_decode(text: str) -> bytes:
    return base64.b64decode(text + "=" * (-len(text) % 4), altchars=b"-_", validate=True)


def _padded_digest(message: bytes, k: int) -> bytes:
    tail = SHA256_PREFIX + hashlib.sha256(message).digest()
    return b"\x00\x01" + b"\xff" * (k - len(tail) - 3) + b"\x00" + tail


def rsa_sign(message: bytes, n: int, d: int) -> bytes:
    k = (n.bit_length() + 7) // 8
    return pow(int.from_bytes(_padded_digest(message, k), "big"), d, n).to_bytes(k, "big")


def rsa_verify(message: bytes, signature: bytes, n: int, e: int = E) -> bool:
    k = (n.bit_length() + 7) // 8
    if len(signature) != k:
        return False
    recovered = pow(int.from_bytes(signature, "big"), e, n).to_bytes(k, "big")
    return hmac.compare_digest(recovered, _padded_digest(message, k))


def decode_unverified(token: str):
    try:
        head, body, _ = token.split(".")
        header, payload = json.loads(b64u_decode(head)), json.loads(b64u_decode(body))
    except ValueError as exc:
        raise AuthError("malformed token") from exc
    if not isinstance(header, dict) or not isinstance(payload, dict):
        raise AuthError("malformed token")
    return header, payload


def _key_from_jwks(keys: dict, kid: str):
    for k in keys.get("keys", []):
        if k.get("kid") == kid:
            return int.from_bytes(b64u_decode(k["n"]), "big"), int.from_bytes(b64u_decode(k["e"]), "big")
    raise AuthError("unknown key id")


def verify_strict(token: str, keys: dict, issuer: str, client_id: str, now: float, leeway: int = 30) -> dict:
    try:
        parts = token.split(".")
        if len(parts) != 3:
            raise AuthError("not a JWT")
        header, payload = decode_unverified(token)
        if header.get("alg") != "RS256":
            raise AuthError("algorithm not accepted")
        n, e = _key_from_jwks(keys, header.get("kid"))
        if not rsa_verify((parts[0] + "." + parts[1]).encode(), b64u_decode(parts[2]), n, e):
            raise AuthError("bad signature")
        if "exp" not in payload or now > payload["exp"] + leeway:
            raise AuthError("token expired")
        if "nbf" in payload and now < payload["nbf"] - leeway:
            raise AuthError("token not valid yet")
        if payload.get("iss") != issuer:
            raise AuthError("wrong issuer")
        if payload.get("token_use") != "access":
            raise AuthError("access token required")
        if payload.get("client_id") != client_id:
            raise AuthError("wrong client")
        if not payload.get("sub"):
            raise AuthError("no subject")
        return payload
    except AuthError:
        raise
    except (ValueError, TypeError, AttributeError, KeyError) as exc:
        raise AuthError("malformed token: {}".format(type(exc).__name__)) from exc


# ---------------------------------------------------------------------- local dev issuer
def _is_probable_prime(n: int, rounds: int = 40) -> bool:
    if n < 4:
        return n in (2, 3)
    for p in (2, 3, 5, 7, 11, 13, 17, 19, 23, 29, 31, 37):
        if n % p == 0:
            return n == p
    d, r = n - 1, 0
    while d % 2 == 0:
        d //= 2
        r += 1
    for _ in range(rounds):
        x = pow(secrets.randbelow(n - 3) + 2, d, n)
        if x in (1, n - 1):
            continue
        for _ in range(r - 1):
            x = pow(x, 2, n)
            if x == n - 1:
                break
        else:
            return False
    return True


def _random_prime(bits: int) -> int:
    while True:
        candidate = secrets.randbits(bits) | (1 << (bits - 1)) | 1
        if _is_probable_prime(candidate) and (candidate - 1) % E != 0:
            return candidate


def generate_rsa_key(bits: int = 2048):
    """A fresh key per gateway process (dev only; tokens die with the process)."""
    while True:
        p, q = _random_prime(bits // 2), _random_prime(bits // 2)
        if p != q:
            n, phi = p * q, (p - 1) * (q - 1)
            return n, pow(E, -1, phi)


class LocalIssuer:
    def __init__(self, bits: int = 2048):
        self.kid = "local-" + secrets.token_hex(4)
        self.n, self.d = generate_rsa_key(bits)

    def jwks(self) -> dict:
        return {"keys": [{"kty": "RSA", "kid": self.kid, "alg": "RS256", "use": "sig",
                          "n": b64u(self.n.to_bytes((self.n.bit_length() + 7) // 8, "big")),
                          "e": b64u(E.to_bytes(3, "big"))}]}

    def issue(self, username: str, ttl_s: int = 12 * 3600) -> str:
        now = int(time.time())
        sub = "local-" + hashlib.sha256(username.strip().lower().encode()).hexdigest()[:20]
        payload = {"sub": sub, "username": username.strip(), "iss": LOCAL_ISSUER, "client_id": LOCAL_CLIENT_ID,
                   "token_use": "access", "iat": now, "exp": now + ttl_s}
        return self._sign(payload)

    def issue_client(self, client_id: str, scope: str, ttl_s: int = 3600) -> str:
        """OAuth2 client-credentials token: sub = client_id, like Cognito's M2M tokens."""
        now = int(time.time())
        return self._sign({"sub": client_id, "client_id": client_id, "iss": LOCAL_ISSUER, "token_use": "access",
                           "scope": scope, "iat": now, "exp": now + ttl_s})

    def _sign(self, payload: dict) -> str:
        compact = lambda o: json.dumps(o, separators=(",", ":")).encode()
        signing_input = b64u(compact({"alg": "RS256", "typ": "JWT", "kid": self.kid})) + "." + b64u(compact(payload))
        return signing_input + "." + b64u(rsa_sign(signing_input.encode(), self.n, self.d))


# ---------------------------------------------------------------------- authenticator
class Authenticator:
    def __init__(self, mode: str, http: Optional[httpx.AsyncClient] = None, region: str = "us-east-1",
                 pool_id: str = "", client_id: str = "", local_key_bits: int = 2048):
        self.mode = mode
        self.http = http
        if mode == "local":
            self.local = LocalIssuer(local_key_bits)
            self.issuer, self.client_id = LOCAL_ISSUER, LOCAL_CLIENT_ID
            self._jwks = self.local.jwks()
        elif mode == "cognito":
            if not (pool_id and client_id):
                raise ValueError("AUTH_MODE=cognito needs COGNITO_USER_POOL_ID and COGNITO_CLIENT_ID")
            self.local = None
            self.issuer = "https://cognito-idp.{}.amazonaws.com/{}".format(region, pool_id)
            self.client_id = client_id
            self._jwks = {"keys": []}
        else:
            raise ValueError("AUTH_MODE must be local or cognito")
        self._jwks_fetched = 0.0

    async def _refresh_jwks(self) -> None:
        if self.mode != "cognito" or time.time() - self._jwks_fetched < JWKS_REFRESH_MIN_S:
            return
        self._jwks_fetched = time.time()
        resp = await self.http.get(self.issuer + "/.well-known/jwks.json", timeout=5.0)
        resp.raise_for_status()
        self._jwks = resp.json()

    async def verify(self, token: str) -> dict:
        if not token:
            raise AuthError("missing token")
        try:
            header, _ = decode_unverified(token)
        except AuthError:
            raise
        if self.mode == "cognito" and not any(k.get("kid") == header.get("kid") for k in self._jwks.get("keys", [])):
            await self._refresh_jwks()      # key rotation: unknown kid -> refetch (rate-limited)
        return verify_strict(token, self._jwks, self.issuer, self.client_id, time.time())

    async def verify_machine(self, token: str, allowed_client_ids, scope: str) -> dict:
        """A client-credentials access token: same strict checks, but the client must be one
        of the machine clients (never the UI's client) and carry the required scope."""
        if not token:
            raise AuthError("missing token")
        header, payload = decode_unverified(token)
        client_id = payload.get("client_id")
        if not client_id or client_id not in allowed_client_ids or client_id == self.client_id:
            raise AuthError("client not allowed")
        if self.mode == "cognito" and not any(k.get("kid") == header.get("kid") for k in self._jwks.get("keys", [])):
            await self._refresh_jwks()
        claims = verify_strict(token, self._jwks, self.issuer, client_id, time.time())
        if scope and scope not in str(claims.get("scope", "")).split():
            raise AuthError("missing scope " + scope)
        return claims


def parse_api_keys(raw: str) -> Dict[str, str]:
    """API_KEYS as JSON {"key": "principal"} (Secrets Manager) or "key:principal,key2:p2"."""
    raw = (raw or "").strip()
    if not raw:
        return {}
    if raw.startswith("{"):
        return {str(k): str(v) for k, v in json.loads(raw).items()}
    out = {}
    for pair in raw.split(","):
        if ":" in pair:
            k, p = pair.split(":", 1)
            out[k.strip()] = p.strip()
    return out


def principal_for_key(keys: Dict[str, str], presented: Optional[str]) -> Optional[str]:
    if not presented:
        return None
    found = None
    for key, principal in keys.items():          # constant-time compare against every key
        if hmac.compare_digest(key.encode(), presented.encode()):
            found = principal
    return found


def check_client_secret(clients: Dict[str, str], client_id: str, secret: str) -> bool:
    """Constant-time check of an OAuth client's secret (local token endpoint)."""
    expected = clients.get(client_id or "")
    ok = hmac.compare_digest((expected or "x").encode(), (secret or "").encode())
    return bool(expected) and ok


def ip_allowed(ip: str, cidrs: str) -> bool:
    """V1_OPEN_CIDRS: "" allows everyone; otherwise the caller's IP must be in one of them."""
    nets = [c.strip() for c in (cidrs or "").split(",") if c.strip()]
    if not nets:
        return True
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return any(addr in ipaddress.ip_network(n, strict=False) for n in nets)
