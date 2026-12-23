import asyncio
import base64
import hashlib
import json
import hmac
import logging
import time
from typing import Any

import httpx

from ._json import error_envelope

# httpx logs every request URL at INFO; a URL can carry a token in its query string.
logging.getLogger("httpx").setLevel(logging.WARNING)

_TIMEOUT = httpx.Timeout(connect=5.0, read=30.0, write=10.0, pool=5.0)
_RETRYABLE_STATUS = {429, 500, 502, 503, 504}
_MAX_RETRIES = 3
_MAX_BACKOFF_SECONDS = 20.0

# One shared connection pool for the process lifetime. It carries no auth
# state of its own — company/access_id/access_key are only ever read, per
# request, inside LogicMonitorClient._request() to compute a fresh LMv1
# signature — so sharing it across concurrent tenants is safe (see
# server.py's contextvar-based credential isolation, which is what actually
# keeps tenants apart).
_http_client: httpx.AsyncClient | None = None


def _get_http_client() -> httpx.AsyncClient:
    global _http_client
    if _http_client is None:
        _http_client = httpx.AsyncClient(timeout=_TIMEOUT, follow_redirects=True)
    return _http_client


# status_code -> (error code, retryable). status_code 0 means a network/
# connection-level failure (no response at all).
_STATUS_TO_CODE: dict[int, tuple[str, bool]] = {
    0: ("upstream_error", True),
    400: ("invalid_argument", False),
    401: ("unauthorized", False),
    403: ("unauthorized", False),
    404: ("not_found", False),
    422: ("invalid_argument", False),
    429: ("rate_limited", True),
}


def _classify(status_code: int) -> tuple[str, bool]:
    if status_code in _STATUS_TO_CODE:
        return _STATUS_TO_CODE[status_code]
    if status_code >= 500 or 300 <= status_code < 400:
        return "upstream_error", True
    return "invalid_argument", False


class LogicMonitorError(Exception):
    """``write`` marks a failed change: it is never reported as retryable, except a 429 (not carried out)."""

    def __init__(self, status_code: int, message: str, *, write: bool = False, refused: bool | None = None):
        self.status_code = status_code
        self.message = message
        self.write = write
        # True when LogicMonitor is known not to have changed anything (a refusal, or a request that was never sent)
        self.refused = refused
        super().__init__(f"LogicMonitor API error {status_code}: {message}")

    @property
    def retryable(self) -> bool:
        return _classify(self.status_code)[1] and (not self.write or self.status_code == 429)

    def to_envelope(self) -> str:
        return error_envelope(_classify(self.status_code)[0], self.message, self.retryable)


def _write_error(status_code: int, *, sent: bool = True, detail: str = "") -> LogicMonitorError:
    """The error for a change that got no clear answer. It is sent once and never again."""
    if not sent:
        return LogicMonitorError(0, "Could not connect to LogicMonitor. The request was not sent.", write=True, refused=True)
    what = f"LogicMonitor answered HTTP {status_code}" if status_code else "LogicMonitor did not answer"
    if detail:
        what += f" ({detail[:300]})"
    return LogicMonitorError(
        status_code,
        f"Result unknown: {what}. The change may already have been carried out. "
        "Check in LogicMonitor first; do not run it again before that.",
        write=True,
        refused=False,
    )


_RATE_LIMITED = "Not carried out: LogicMonitor is rate limiting. Wait a moment, then send it again."
_NOT_SENT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)


def _lmv1_auth_header(
    access_id: str, access_key: str, method: str, resource_path: str, body: str = ""
) -> str:
    """Build the LMv1 Authorization header value.

    Scheme (per LogicMonitor REST API v1/v3 docs): the signature covers the
    HTTP verb, epoch (ms), request body (empty for GET), and the resource
    path (no query string) — HMAC-SHA256 keyed with the Access Key, hex
    digest, then base64-encoded.

    The epoch is embedded in the signed string, so a signature computed for
    one attempt is only valid for a narrow time window. Callers must call
    this again (with a fresh epoch) on every retry attempt rather than
    reusing a previously-computed header — see LogicMonitorClient._request.
    """
    epoch = str(int(time.time() * 1000))
    request_vars = f"{method}{epoch}{body}{resource_path}"
    hex_digest = hmac.new(
        access_key.encode("utf-8"), request_vars.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    signature = base64.b64encode(hex_digest.encode("utf-8")).decode("utf-8")
    return f"LMv1 {access_id}:{signature}:{epoch}"


class LogicMonitorClient:
    """Async httpx client wrapping the LogicMonitor REST API (v3, /santaba/rest).

    Auth is LMv1: a per-request HMAC-SHA256 signature computed from the
    Access Id/Access Key pair, matching how LogicMonitor is configured in
    MSPbots (Company + Access Id + Access Key, no OAuth). This server never
    persists these values — they are supplied per request via headers
    (X-LogicMonitor-Company/-Access-Id/-Access-Key) and used only to sign
    that request. Uses the shared module-level connection pool (see
    _get_http_client) rather than opening a new connection per request.
    """

    def __init__(self, company: str, access_id: str, access_key: str):
        self._base_url = f"https://{company}.logicmonitor.com/santaba/rest"
        self._access_id = access_id
        self._access_key = access_key

    def _clean_params(self, params: dict | None) -> dict:
        if not params:
            return {}
        return {k: v for k, v in params.items() if v is not None}

    async def get(self, path: str, params: dict | None = None) -> Any:
        return await self._request("GET", path, params=params)

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: dict | None = None,
        json_body: Any = None,
        multipart_body: dict | None = None,
        headers: dict[str, str] | None = None,
        strict_write: bool = False,
        read_only: bool = False,
        **_unused: Any,
    ) -> Any:
        """Generic call for spec-generated tools (LogicMonitor API v3). The signed body is exactly the bytes sent.

        Only a GET (or a read that needs POST) is retried; a change is sent once and its redirect is not followed."""
        if not path.startswith("/"):
            raise LogicMonitorError(400, "Invalid path")
        body = None if json_body is None else json.dumps(json_body, separators=(",", ":"), ensure_ascii=False)
        files = None
        if multipart_body is not None:
            if not isinstance(multipart_body, dict) or not multipart_body:
                raise LogicMonitorError(400, 'The body must be an object such as {"file": "<file text>"}.')
            ext = ".xml" if path.endswith("xml") else ".json"
            files = {
                k: ((f"import{ext}", str(v).encode("utf-8"), "application/xml" if ext == ".xml" else "application/json")
                    if k == "file" else (None, str(v)))
                for k, v in multipart_body.items()
            }
        return await self._request(
            method, path, params=params, body=body, files=files, extra_headers={"X-Version": "3", **(headers or {})},
            write=method != "GET" and not read_only, strict_write=strict_write, generic=True,
        )

    async def _request(
        self, method: str, path: str, params: dict | None = None, body: str | None = None,
        extra_headers: dict[str, str] | None = None, files: dict | None = None,
        write: bool = False, strict_write: bool = False, generic: bool = False,
    ) -> Any:
        client = _get_http_client()
        target = f"{self._base_url}{path}"
        clean = self._clean_params(params)

        last_exc: Exception | None = None
        for attempt in range(_MAX_RETRIES + 1):
            # LMv1's signature embeds the current epoch, so it must be
            # recomputed on every attempt — reusing an earlier attempt's
            # header would carry a stale timestamp and LogicMonitor would
            # reject it with a 401.
            auth_header = _lmv1_auth_header(self._access_id, self._access_key, method, path, body or "")
            headers = {
                **(extra_headers or {}),
                "Authorization": auth_header,
                "Accept": "application/json",
            }
            if files is None:
                headers["Content-Type"] = "application/json"
            try:
                resp = await client.request(
                    method, target, params=clean, headers=headers, follow_redirects=not write,
                    **({} if body is None else {"content": body.encode("utf-8")}),
                    **({} if files is None else {"files": files}),
                )
            except httpx.RequestError as e:
                last_exc = e
                if write:
                    if isinstance(e, _NOT_SENT):
                        raise _write_error(0, sent=False) from e
                    raise _write_error(0, detail=type(e).__name__) from e
                if attempt < _MAX_RETRIES and method == "GET":
                    await asyncio.sleep(min(2**attempt, _MAX_BACKOFF_SECONDS))
                    continue
                raise LogicMonitorError(0, f"{e or type(e).__name__} (url={target})") from e

            if not write and resp.status_code in _RETRYABLE_STATUS and attempt < _MAX_RETRIES and method == "GET":
                await asyncio.sleep(self._retry_delay(resp, attempt))
                continue

            if write and (resp.status_code >= 500 or resp.status_code == 408 or 300 <= resp.status_code < 400):
                raise _write_error(resp.status_code, detail=self._error_text(resp))
            if write and resp.status_code == 429:
                raise LogicMonitorError(429, _RATE_LIMITED, write=True, refused=True)
            self._raise_for_status(resp, write)
            if write and strict_write:  # a generated change tool: only a clear answer confirms the change
                if resp.status_code == 204:
                    return {"no_content": True}
                if resp.content:
                    try:
                        resp.json()
                    except ValueError:
                        raise _write_error(resp.status_code, detail="the answer was not JSON")
            return self._parse_body(resp, generic)

        # Unreachable in practice (loop always returns or raises above), but
        # keeps type checkers happy and guards against future edits.
        if last_exc:
            raise LogicMonitorError(0, f"{last_exc}") from last_exc
        raise LogicMonitorError(0, "request failed with no response")

    def _retry_delay(self, resp: httpx.Response, attempt: int) -> float:
        retry_after = resp.headers.get("Retry-After")
        if retry_after:
            try:
                return min(float(retry_after), _MAX_BACKOFF_SECONDS)
            except ValueError:
                pass
        return min(2**attempt, _MAX_BACKOFF_SECONDS)

    def _parse_body(self, resp: httpx.Response, generic: bool = False) -> Any:
        if not resp.content:
            return None
        try:
            return resp.json()
        except ValueError:
            if not generic:
                return {"raw_response": resp.text}
            ctype = resp.headers.get("content-type", "").split(";")[0].strip().lower()
            if ctype.startswith("text/") or ctype in ("application/xml", "application/x-yaml"):
                try:
                    return {"raw_response": resp.content.decode("utf-8")}
                except UnicodeDecodeError:
                    pass
            # a download (installer, archive): its bytes are never passed on
            return {"downloaded_bytes": len(resp.content), "content_type": ctype or "unknown",
                    "note": "Binary content is not returned by this server."}

    @staticmethod
    def _error_text(resp: httpx.Response) -> str:
        try:
            detail = resp.json()
            if isinstance(detail, dict):
                return str(detail.get("errorMessage") or detail.get("message") or detail)[:500]
            return str(detail)[:500]
        except ValueError:
            return resp.text[:500]

    def _raise_for_status(self, resp: httpx.Response, write: bool = False) -> None:
        if resp.status_code >= 400:
            raise LogicMonitorError(resp.status_code, self._error_text(resp), write=write, refused=True if write else None)
