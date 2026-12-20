"""HTTPS transport for turso_serverless 0.1.0. Only sockets are shared.

The driver owns cursor decoding, per-connection batons, transactions and close.
Recheck its Session._post contract before upgrading the pinned package.
"""

import json
import logging
import threading
import time

import urllib3
from turso_serverless import Connection
from turso_serverless.protocol import ProtocolError
from turso_serverless.session import Session

_pool = urllib3.PoolManager(num_pools=4, maxsize=8, cert_reqs="CERT_REQUIRED")
_log = logging.getLogger(__name__)
_lock = threading.Lock()
_since = time.monotonic()
_requests = _body_bytes = _failures = 0


def _record(size: int, failed: bool) -> None:
    global _requests, _body_bytes, _failures, _since
    with _lock:
        _requests += 1
        _body_bytes += size
        _failures += int(failed)
        now = time.monotonic()
        if now - _since < 900:
            return
        _log.info("egress turso seconds=%d posts=%d request_body_bytes=%d errors=%d",
                  now - _since, _requests, _body_bytes, _failures)
        _since = now
        _requests = _body_bytes = _failures = 0


class _KeepAliveSession(Session):
    def _post(self, path: str, body: dict) -> bytes:
        if not self._base_url.startswith("https://"):
            self._reset_stream()
            raise ProtocolError("Turso keep-alive requires HTTPS")
        data = json.dumps(body, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
        failed = True
        try:
            # Even a failed read may follow a committed write. Never replay a POST,
            # follow redirects with credentials, or change transports mid-request.
            response = _pool.request(
                "POST", self._base_url + path, headers=self._headers(), body=data,
                retries=False, redirect=False, preload_content=True,
                timeout=urllib3.Timeout(connect=10, read=60),
            )
            if response.status != 200:
                self._reset_stream()
                raise ProtocolError(f"Turso HTTP status {response.status}")
            failed = False
            return response.data
        except (urllib3.exceptions.HTTPError, OSError) as exc:
            self._reset_stream()
            raise ProtocolError(f"Turso transport failed ({type(exc).__name__})") from None
        finally:
            _record(len(data), failed)


def connect(url: str, token: str) -> Connection:
    return Connection(_KeepAliveSession(url, auth_token=token))
