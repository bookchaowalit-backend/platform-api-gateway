"""Optional error reporting to Sentry, standard library only (ADR-0007).

ADR-0001 keeps the runtime free of third-party packages, so this module does not use
sentry-sdk. It parses ``SENTRY_DSN`` and posts one event envelope per report to
``https://<host>/api/<project_id>/envelope/`` with ``urllib``. Without ``SENTRY_DSN`` it is off.

An event carries only: the exception type, a sanitized message (URLs, paths, query strings,
quoted values, e-mail addresses, host names, words that mix letters and digits such as ids and
keys, and numbers of 4+ digits are replaced), stack frames as file name, function and line number (no local variables, no source lines),
level, platform, environment, release and fixed tags the caller passes (route class, system,
status). Nothing from the request: no token, header, query, path tail, body or subject id.

A report never raises and never blocks a request for long: the send has a short timeout, a
failed send is logged once to stderr and dropped, and at most ``max_per_minute`` events are
sent per minute.
"""

from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
import traceback
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

CLIENT_NAME = "platform-api-gateway"
CLIENT_VERSION = "1.0"
IN_APP_PACKAGE = "book_api_gateway"
MAX_MESSAGE_CHARS = 200
MAX_FRAMES = 50
PROJECT_ID_RE = re.compile(r"[0-9]+")
PUBLIC_KEY_RE = re.compile(r"[0-9a-fA-F]{16,64}")
HOST_RE = re.compile(r"[A-Za-z0-9.-]+(:[0-9]{1,5})?")
TAG_UNSAFE_RE = re.compile(r"[^A-Za-z0-9_.: -]")

# Applied in order. Each pattern removes a kind of value that can come from a request or a
# credential; what is left is the fixed text the code wrote.
_REDACTIONS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://\S*"), "<url>"),
    (re.compile(r"\beyJ[\w-]*\.[\w-]*\.?[\w-]*"), "<jwt>"),
    (re.compile(r"(?i)\b(bearer|basic)\s+\S+"), r"\1 <redacted>"),
    (re.compile(r"(?i)\b(token|key|secret|password|passwd|authorization|cookie|dsn)\s*[:=]\s*\S+"), r"\1=<redacted>"),
    (re.compile(r"'[^']*'|\"[^\"]*\""), "'<value>'"),
    (re.compile(r"[\w.+-]+@[\w-]+(\.[\w-]+)+"), "<email>"),
    (re.compile(r"\?\S*"), "?<query>"),
    (re.compile(r"(?:/[^\s/]+)+/?|/"), "<path>"),
    (re.compile(r"\b(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,}\b"), "<host>"),
    # Identifiers and opaque values: any word that mixes letters and digits (user-1, ids, keys).
    (re.compile(r"(?<![\w<])(?=[\w.:+=-]*[0-9])(?=[\w.:+=-]*[A-Za-z])[\w.:+=-]+"), "<id>"),
    (re.compile(r"[0-9]{4,}"), "<n>"),
)

Log = Callable[[str], None]


class DsnError(ValueError):
    """SENTRY_DSN is not a usable https DSN."""


@dataclass(frozen=True)
class Dsn:
    host: str  # host[:port]
    path_prefix: str  # "" or "/prefix"
    project_id: str
    public_key: str

    @property
    def envelope_url(self) -> str:
        return f"https://{self.host}{self.path_prefix}/api/{self.project_id}/envelope/"


def parse_dsn(value: str) -> Dsn:
    """Parse ``https://<public key>@<host>[/<prefix>]/<project id>``; the message never echoes it."""

    try:
        parts = urlsplit(value.strip())
        port = parts.port
    except ValueError as exc:
        raise DsnError("not a URL") from exc
    if parts.scheme != "https":
        raise DsnError("scheme must be https")
    if not parts.username or not PUBLIC_KEY_RE.fullmatch(parts.username):
        raise DsnError("missing or malformed public key")
    host = parts.hostname or ""
    if not host or not HOST_RE.fullmatch(host) or parts.query or parts.fragment:
        raise DsnError("malformed host")
    prefix, _, project_id = parts.path.rstrip("/").rpartition("/")
    if not PROJECT_ID_RE.fullmatch(project_id):
        raise DsnError("missing project id")
    if prefix and not re.fullmatch(r"(/[A-Za-z0-9._-]+)+", prefix):
        raise DsnError("malformed path")
    netloc = host if port is None else f"{host}:{port}"
    return Dsn(netloc, prefix, project_id, parts.username)


def sanitize(text: str) -> str:
    """Return ``text`` with request-derived and secret-looking values replaced."""

    text = " ".join(str(text).split())
    for pattern, replacement in _REDACTIONS:
        text = pattern.sub(replacement, text)
    if len(text) > MAX_MESSAGE_CHARS:
        text = text[: MAX_MESSAGE_CHARS - 3] + "..."
    return text


def _short_filename(path: str) -> str:
    parts = path.replace("\\", "/").split("/")
    if IN_APP_PACKAGE in parts:
        return "/".join(parts[parts.index(IN_APP_PACKAGE) :])
    return "/".join(parts[-2:])


def stack_frames(exc: BaseException) -> list[dict[str, Any]]:
    """Frames oldest first: file name, function and line number only (no locals, no source)."""

    frames = []
    for frame, lineno in traceback.walk_tb(exc.__traceback__):
        filename = frame.f_code.co_filename
        frames.append(
            {
                "filename": _short_filename(filename),
                "function": frame.f_code.co_name,
                "lineno": lineno,
                "in_app": IN_APP_PACKAGE in filename.replace("\\", "/").split("/"),
            }
        )
    return frames[-MAX_FRAMES:]


def _label(value: Any) -> str:
    """Tags and fingerprint parts are fixed labels from the caller (route class, system id, status)."""

    return TAG_UNSAFE_RE.sub("_", str(value))[:64]


def _clean_tags(tags: Mapping[str, Any] | None) -> dict[str, str]:
    return {_label(k): _label(v) for k, v in (tags or {}).items() if v is not None}


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *_args: Any, **_kwargs: Any):
        return None


def _stderr(line: str) -> None:
    print(line, file=sys.stderr, flush=True)


class SentryReporter:
    """Builds and posts events. Every public method returns a bool and never raises."""

    def __init__(
        self,
        dsn: Dsn,
        service: str,
        *,
        environment: str | None = None,
        release: str | None = None,
        opener: Any = None,
        timeout_seconds: float = 2.0,
        log: Log = _stderr,
        max_per_minute: int = 30,
        background: bool = False,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.dsn = dsn
        self.service = service
        self.environment = environment
        self.release = release
        self.opener = opener if opener is not None else build_opener(_NoRedirect())
        self.timeout_seconds = timeout_seconds
        self.log = log
        self.max_per_minute = max_per_minute
        self.background = background
        self._clock = clock
        self._lock = threading.Lock()
        self._window_start = clock()
        self._window_count = 0
        self._failure_logged = False

    @property
    def auth_header(self) -> str:
        return (
            f"Sentry sentry_version=7, sentry_key={self.dsn.public_key}, "
            f"sentry_client={CLIENT_NAME}/{CLIENT_VERSION}"
        )

    def _base_event(self, level: str, tags: Mapping[str, Any] | None) -> dict[str, Any]:
        event: dict[str, Any] = {
            "event_id": uuid.uuid4().hex,
            "timestamp": round(time.time(), 3),
            "platform": "python",
            "level": level,
            "logger": self.service,
            "sdk": {"name": CLIENT_NAME, "version": CLIENT_VERSION},
            "tags": {"service": self.service, **_clean_tags(tags)},
        }
        if self.environment:
            event["environment"] = self.environment
        if self.release:
            event["release"] = self.release
        return event

    def exception_event(
        self, exc: BaseException, *, tags: Mapping[str, Any] | None = None, handled: bool = False
    ) -> dict[str, Any]:
        event = self._base_event("error", tags)
        event["exception"] = {
            "values": [
                {
                    "type": type(exc).__name__,
                    "module": type(exc).__module__,
                    "value": sanitize(str(exc)),
                    "stacktrace": {"frames": stack_frames(exc)},
                    "mechanism": {"type": "generic", "handled": handled},
                }
            ]
        }
        return event

    def message_event(
        self,
        message: str,
        *,
        level: str = "error",
        tags: Mapping[str, Any] | None = None,
        fingerprint: list[str] | None = None,
    ) -> dict[str, Any]:
        event = self._base_event(level, tags)
        event["message"] = {"formatted": sanitize(message)}
        if fingerprint:
            event["fingerprint"] = [_label(part) for part in fingerprint]
        return event

    def capture_exception(
        self, exc: BaseException, *, tags: Mapping[str, Any] | None = None, handled: bool = False
    ) -> bool:
        try:
            return self.send(self.exception_event(exc, tags=tags, handled=handled))
        except Exception:  # noqa: BLE001 - reporting must never raise
            return False

    def capture_message(
        self,
        message: str,
        *,
        level: str = "error",
        tags: Mapping[str, Any] | None = None,
        fingerprint: list[str] | None = None,
    ) -> bool:
        try:
            return self.send(self.message_event(message, level=level, tags=tags, fingerprint=fingerprint))
        except Exception:  # noqa: BLE001 - reporting must never raise
            return False

    def envelope(self, event: dict[str, Any]) -> bytes:
        payload = json.dumps(event, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        header = {"event_id": event["event_id"], "sent_at": datetime.now(UTC).isoformat().replace("+00:00", "Z")}
        item = {"type": "event", "content_type": "application/json", "length": len(payload)}
        return b"\n".join(
            [json.dumps(header).encode("utf-8"), json.dumps(item).encode("utf-8"), payload, b""]
        )

    def _allow(self) -> bool:
        with self._lock:
            now = self._clock()
            if now - self._window_start >= 60:
                self._window_start, self._window_count = now, 0
            if self._window_count >= self.max_per_minute:
                return False
            self._window_count += 1
            return True

    def send(self, event: dict[str, Any]) -> bool:
        """Queue (background) or post one event. Returns False when it was dropped or failed."""

        if not self._allow():
            return False
        body = self.envelope(event)
        if self.background:
            threading.Thread(target=self._post, args=(body,), daemon=True).start()
            return True
        return self._post(body)

    def _post(self, body: bytes) -> bool:
        request = Request(
            self.dsn.envelope_url,
            data=body,
            method="POST",
            headers={
                "Content-Type": "application/x-sentry-envelope",
                "X-Sentry-Auth": self.auth_header,
                "User-Agent": f"{CLIENT_NAME}/{CLIENT_VERSION}",
            },
        )
        try:
            with self.opener.open(request, timeout=self.timeout_seconds) as response:
                response.read(1024)
                status = int(response.getcode())
            if not 200 <= status < 300:
                raise OSError(f"status {status}")
            return True
        except Exception as exc:  # noqa: BLE001 - a failed send is logged once and dropped
            with self._lock:
                first = not self._failure_logged
                self._failure_logged = True
            if first:
                try:
                    self.log(
                        f"sentry: send failed ({type(exc).__name__}); event dropped, "
                        "later failures are not logged"
                    )
                except Exception:  # noqa: BLE001, S110
                    pass
            return False


def from_env(
    service: str,
    env: Mapping[str, str] | None = None,
    *,
    opener: Any = None,
    log: Log = _stderr,
    background: bool = False,
) -> SentryReporter | None:
    """Return a reporter when ``SENTRY_DSN`` is set and valid, else None (reporting off)."""

    env = os.environ if env is None else env
    raw = (env.get("SENTRY_DSN") or "").strip()
    if not raw:
        return None
    try:
        dsn = parse_dsn(raw)
    except DsnError as exc:
        log(f"sentry: SENTRY_DSN ignored ({exc}); error reporting is off")
        return None
    environment = (env.get("SENTRY_ENVIRONMENT") or env.get("RAILWAY_ENVIRONMENT_NAME") or "").strip() or None
    release = (env.get("SENTRY_RELEASE") or env.get("RAILWAY_GIT_COMMIT_SHA") or "").strip()[:40] or None
    reporter = SentryReporter(
        dsn, service, environment=environment, release=release, opener=opener, log=log, background=background
    )
    log(f"sentry: enabled for {service}")
    return reporter
