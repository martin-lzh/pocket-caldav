#!/usr/bin/env python3
"""Single-file personal CalDAV server backed by Radicale.

The FastAPI management API writes standard iCalendar resources into
Radicale's documented filesystem storage. Radicale serves those same files
over CalDAV for Apple Calendar, macOS Calendar, and native Android CalDAV
providers where the device/OEM includes one.
"""

from __future__ import annotations

import argparse
import base64
import calendar as calendar_module
import getpass
import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import sqlite3
import tempfile
import threading
import time as time_module
import uuid
import zipfile
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from datetime import date, datetime, time as datetime_time, timedelta, timezone
from email.utils import formatdate
from pathlib import Path
from typing import Any, Iterable, Literal
from urllib.parse import quote, urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import bcrypt
import recurring_ical_events
from dateutil import rrule as dateutil_rrule
from fastapi import Depends, FastAPI, File, Header, HTTPException, Query, Request, Response, UploadFile
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.wsgi import WSGIMiddleware
from fastapi.routing import APIRoute
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.trustedhost import TrustedHostMiddleware
from icalendar import Calendar
from pydantic import AliasChoices, BaseModel, ConfigDict, Field


APP_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("DATA_DIR", APP_DIR / "data")).resolve()
COLLECTIONS_DIR = DATA_DIR / "collections"
COLLECTION_ROOT_DIR = COLLECTIONS_DIR / "collection-root"
ATTACHMENTS_DIR = DATA_DIR / "attachments"
CONFIG_DIR = DATA_DIR / "config"
RADICALE_CONFIG_FILE = CONFIG_DIR / "radicale.conf"
HTPASSWD_FILE = CONFIG_DIR / "users"
USERS_JSON_FILE = DATA_DIR / "users.json"
API_KEY_FILE = DATA_DIR / "api_key.txt"
ATTACHMENT_INDEX_FILE = DATA_DIR / "attachments.json"
SETTINGS_FILE = DATA_DIR / "settings.json"
JOURNAL_FILE = DATA_DIR / "journal.sqlite3"
EXPORTS_DIR = DATA_DIR / "exports"
WEB_DIR = APP_DIR / "web"
WEB_SESSIONS_FILE = DATA_DIR / "web_sessions.sqlite3"
# The leading underscore keeps the web UI clear of CalDAV paths: user names
# must start with a letter or digit (SEGMENT_RE).
WEB_PREFIX = "/_web"
WEB_SESSION_COOKIE = "pocket_caldav_session"
WEB_SESSION_MAX_AGE = timedelta(days=400)
WEB_CSRF_HEADER = "x-pocket-web"
CALENDAR_COLOR_RE = re.compile(r"^#[0-9A-Fa-f]{6}([0-9A-Fa-f]{2})?$")
SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@+-]{0,199}$")
CONTENT_TYPE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.+-]{0,99}/[A-Za-z0-9][A-Za-z0-9.+-]{0,99}$")
BCRYPT_HASH_RE = re.compile(r"^\$2[aby]\$\d{2}\$[./A-Za-z0-9]{53}$")
MIN_API_KEY_LENGTH = 32
DEFAULT_MAX_ICS_BYTES = 1024 * 1024
DEFAULT_MAX_ATTACHMENT_BYTES = 25 * 1024 * 1024
DEFAULT_MAX_REQUEST_BYTES = 30 * 1024 * 1024
DEFAULT_SETTINGS = {
    "attachment_ttl_days": 365,
    "cleanup_interval_seconds": 3600,
}
DEFAULT_LIST_LIMIT = 200
MAX_LIST_LIMIT = 1000
MAX_BATCH_OPERATIONS = 500
MAX_EXPANDED_INSTANCES = 50000
# Radicale silently hides items whose finite RRULE exceeds this many instances;
# the default (10000) rejects e.g. a daily series running 30 years.
RADICALE_MAX_RRULE_OCCURRENCES = 100000
# Floating and all-day values are compared in a caller-chosen zone, which can
# differ from the library's notion by up to a day; widen scans by this margin.
RECURRENCE_SCAN_MARGIN = timedelta(days=2)
EARLIEST_SCAN_START = datetime(1900, 1, 1, tzinfo=timezone.utc)
OCCURRENCE_CHUNK = timedelta(days=31)
CALENDAR_COMPONENTS = ("VEVENT", "VTODO", "VJOURNAL")

storage_mutex = threading.RLock()
storage_lock_state = threading.local()


class CalendarCreate(BaseModel):
    owner: str = Field(..., examples=["work", "main"])
    calendar: str = Field("default", examples=["default", "personal"])
    display_name: str | None = Field(None, examples=["Work"])


class CalendarUpdate(BaseModel):
    display_name: str = Field(..., min_length=1, max_length=200, examples=["Household"])


class CalendarInfo(BaseModel):
    owner: str
    calendar: str
    display_name: str
    path: str


class CalendarListEntry(CalendarInfo):
    event_count: int


class CalendarListResponse(BaseModel):
    calendars: list[CalendarListEntry]


class EventJSON(BaseModel):
    owner: str
    calendar: str
    uid: str
    href: str
    etag: str
    summary: str | None = None
    start: str | None = None
    end: str | None = Field(None, description="Exclusive end.")
    all_day: bool = False
    floating: bool = Field(False, description="True when start is a date-time without zone; start_utc then assumes DEFAULT_TIMEZONE.")
    timezone: str | None = None
    duration: str | None = None
    start_utc: str | None = None
    end_utc: str | None = None
    location: str | None = None
    description: str | None = None
    url: str | None = None
    status: str | None = None
    busy: bool | None = None
    categories: list[str] = Field(default_factory=list)
    rrule: str | None = None
    exdates: list[str | None] = Field(default_factory=list)
    rdates: list[str | None] = Field(default_factory=list)
    overrides: list[dict[str, Any]] = Field(default_factory=list, description="RECURRENCE-ID instances that differ from the series.")
    alarms: list[dict[str, Any]] = Field(default_factory=list)
    attachments: list[dict[str, Any]] = Field(default_factory=list)
    sequence: int = 0
    other_properties: list[str] = Field(default_factory=list, description="Stored properties not shown here; PATCH preserves them.")
    last_modified: str | None = None


class EventWriteResponse(BaseModel):
    created: bool
    dry_run: bool
    etag: str
    event: EventJSON
    duplicate_of: str | None = None
    warnings: list[dict[str, Any]] = Field(default_factory=list)


class EventPatchResponse(BaseModel):
    dry_run: bool
    etag: str
    changed_fields: list[str]
    event: EventJSON
    warnings: list[dict[str, Any]] = Field(default_factory=list)


class CalendarDeleteResult(BaseModel):
    deleted: bool
    owner: str
    calendar: str
    events_deleted: int
    attachments_deleted: int


class EventSummary(BaseModel):
    owner: str
    calendar: str
    uid: str
    href: str = Field(..., description="File name of the event inside the calendar collection.")
    summary: str | None = None
    location: str | None = None
    status: str | None = None
    dtstart: str | None = Field(None, description="DTSTART as stored: ISO date for all-day, ISO date-time with offset, or naive ISO for floating times.")
    dtend: str | None = Field(None, description="Effective end (DTEND, or DTSTART + DURATION, or DTSTART + 1 day for all-day).")
    start_utc: str | None = Field(None, description="Start in UTC. Floating (see `floating`) and all-day values are interpreted in the response `timezone`.")
    end_utc: str | None = None
    all_day: bool = False
    floating: bool = Field(False, description="True when DTSTART is a date-time without zone; start_utc/end_utc then assume the response `timezone`.")
    tzid: str | None = None
    rrule: str | None = Field(None, description="RRULE with parts in canonical order: FREQ first, then alphabetical.")
    is_recurring: bool = False
    recurrence_id: str | None = Field(None, description="Original start of this instance; only set for expanded instances and override components.")
    is_override: bool = Field(False, description="True when the instance comes from a RECURRENCE-ID override component.")
    etag: str = Field(..., description="ETag of the whole event resource (shared by every instance of a series).")
    last_modified: str
    attachment_count: int = 0


class InvalidItem(BaseModel):
    owner: str
    calendar: str
    href: str
    error: str


class EventListResponse(BaseModel):
    items: list[EventSummary]
    next_cursor: str | None = Field(None, description="Opaque cursor for the next page; null on the last page.")
    truncated: bool = Field(..., description="True exactly when more matching items exist after this page.")
    total: int = Field(..., description="Number of matching items across all pages at the time of this request.")
    timezone: str = Field(..., description="Zone used to interpret floating and all-day values.")
    invalid_items: list[InvalidItem] = Field(default_factory=list, description="Files in the collection that could not be parsed.")


class ChangeEntry(BaseModel):
    seq: int
    owner: str
    calendar: str
    uid: str | None
    href: str
    type: Literal["created", "updated", "deleted"]
    etag: str | None
    modified_at: str
    source: str = Field(..., description="api, batch, import, attachment, cleanup, calendar-delete, external (DAV clients, CLI, manual edits) or baseline (first scan).")


class ChangesResponse(BaseModel):
    warnings: list[str] = Field(default_factory=list, description="Set when the journal failed to record writes; affected changes appear later as `external`.")
    changes: list[ChangeEntry]
    next_token: str = Field(..., description="Pass as `since` to receive only later changes.")
    truncated: bool = Field(..., description="True when more changes are available right away with next_token.")


class HistoryResponse(BaseModel):
    owner: str
    calendar: str
    uid: str
    items: list[ChangeEntry]
    next_cursor: str | None
    truncated: bool


class AttachmentInfo(BaseModel):
    id: str | None = Field(None, description="Managed attachment id; null for references this server did not upload.")
    filename: str | None = None
    content_type: str | None = None
    size: int | None = None
    created_at: str | None = None
    uri: str | None = None
    managed: bool
    inline: bool = False
    in_event: bool = Field(..., description="Whether the event's ATTACH properties reference this attachment.")
    file_present: bool | None = None


class AttachmentListResponse(BaseModel):
    owner: str
    calendar: str
    uid: str
    etag: str
    attachments: list[AttachmentInfo]


class AttachmentDeleteResult(BaseModel):
    deleted: bool
    id: str
    etag: str


class BatchOperation(BaseModel):
    op: Literal["put", "delete"]
    owner: str
    calendar: str
    uid: str
    ics: str | None = Field(None, description="Full text/calendar body for put operations.")
    if_match: str | None = Field(None, description="Entity tag(s) the current event must match, or *.")
    if_none_match: str | None = Field(None, description="Use * to require that the event does not exist yet.")


class BatchRequest(BaseModel):
    operations: list[BatchOperation] = Field(..., min_length=1)
    atomic: bool = Field(True, description="Only atomic batches are supported: every operation is applied or none is.")
    dry_run: bool = Field(False, description="Validate and evaluate preconditions without writing anything.")


class BatchOperationResult(BaseModel):
    index: int
    op: str
    owner: str
    calendar: str
    uid: str
    status: int | None = Field(None, description="HTTP-style status of this operation; null when it was never evaluated.")
    outcome: Literal["applied", "would_apply", "skipped", "failed", "not_applied"]
    etag: str | None = None
    created: bool | None = None
    deleted: bool | None = None
    error: str | None = None
    error_code: str | None = None


class BatchResponse(BaseModel):
    atomic: bool = True
    applied: bool
    dry_run: bool
    failed_index: int | None = None
    results: list[BatchOperationResult]
    skipped_components: list[dict[str, Any]] = Field(default_factory=list)
    error: str | None = Field(None, description="Only on 500: the storage write failed and was rolled back.")


class ValidateRequest(BaseModel):
    ics: str
    uid: str | None = Field(None, description="Optional UID the event must carry, as when it is PUT to a URL.")


class ValidationIssue(BaseModel):
    code: str
    message: str
    line: int | None = None


class ValidateResponse(BaseModel):
    valid: bool
    uid: str | None = None
    errors: list[ValidationIssue]
    warnings: list[ValidationIssue]


class PutDryRunResponse(BaseModel):
    dry_run: Literal[True] = True
    would_create: bool
    would_change: bool
    etag: str = Field(..., description="ETag the event would have after the write.")
    path: str
    ics: str = Field(..., description="The normalised event exactly as it would be stored.")
    validation: ValidateResponse = Field(..., description="Full validation report; PUT itself only enforces what it cannot store faithfully.")


class CleanupResult(BaseModel):
    dry_run: bool = False
    deleted: int
    remaining: int
    attachments: list[dict[str, Any]] | None = Field(None, description="Attachments that would be deleted (dry run only).")


class ErrorInfo(BaseModel):
    code: str = Field(..., description="Stable machine-readable code, e.g. event_not_found, duplicate_event, precondition_failed.")
    message: str
    status: int
    retryable: bool = Field(..., description="True when the same request can succeed later (412 after re-reading, 5xx).")
    hint: str | None = Field(None, description="What to do next.")
    details: dict[str, Any] | None = None


class ErrorResponse(BaseModel):
    detail: Any = Field(..., description="Human-readable message (a list of field errors for 422), kept for compatibility.")
    error: ErrorInfo


ERROR_RESPONSES: dict[int | str, dict[str, Any]] = {
    400: {"description": "Invalid input."},
    401: {"description": "Missing or invalid X-API-Key."},
    404: {"description": "Not found."},
    409: {"description": "Conflict."},
    412: {"description": "Precondition failed (If-Match / If-None-Match); nothing was written."},
    410: {"description": "Token belongs to a different change journal; resync from scratch."},
    413: {"description": "Request body too large."},
    422: {"description": "Request is valid but too expensive (e.g. too many recurrence instances)."},
}


def error_responses(*codes: int) -> dict[int | str, dict[str, Any]]:
    return {code: {**ERROR_RESPONSES[code], "model": ErrorResponse} for code in (401, *codes)}


def batch_error_responses(*codes: int) -> dict[int | str, dict[str, Any]]:
    """Batch-style endpoints answer a failed operation with the full per-operation report."""
    responses = error_responses(*codes)
    for code in codes:
        if code in (400, 404, 409, 412, 413):
            responses[code] = {
                "description": f"{ERROR_RESPONSES[code]['description']} When an operation fails, the body is a BatchResponse "
                               "with applied=false and failed_index; request-level errors use ErrorResponse.",
                "content": {"application/json": {"schema": {"anyOf": [
                    {"$ref": "#/components/schemas/BatchResponse"},
                    {"$ref": "#/components/schemas/ErrorResponse"},
                ]}}},
            }
    responses[500] = {"description": "A write failed and every change was rolled back (BatchResponse with `error`).",
                      "model": BatchResponse}
    return responses


ICS_REQUEST_BODY = {
    "requestBody": {
        "required": True,
        "content": {"text/calendar": {"schema": {"type": "string"}}},
    }
}


class RequestBodyTooLarge(Exception):
    def __init__(self, limit: int) -> None:
        self.limit = limit


class RequestBodyLimitMiddleware:
    def __init__(self, app: Any, limits: dict[str, int]) -> None:
        self.app = app
        self.limits = limits

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        limit = request_body_limit(scope, self.limits)
        content_length = header_value(scope, "content-length")
        if content_length:
            try:
                if int(content_length) > limit:
                    await send_payload_too_large(send, limit)
                    return
            except ValueError:
                await send_bad_request(send, "Invalid Content-Length")
                return

        received = 0
        response_started = False

        async def limited_receive() -> dict[str, Any]:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    raise RequestBodyTooLarge(limit)
            return message

        async def tracking_send(message: dict[str, Any]) -> None:
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, tracking_send)
        except RequestBodyTooLarge as exc:
            if response_started:
                raise
            await send_payload_too_large(send, exc.limit)


class AttachmentStaticFiles(StaticFiles):
    async def get_response(self, path: str, scope: dict[str, Any]) -> Any:
        response = await super().get_response(path, scope)
        response.headers["Content-Disposition"] = "attachment"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Content-Security-Policy"] = "default-src 'none'; sandbox"
        response.headers["Cache-Control"] = "private, no-store"
        return response


class Cleaner:
    def __init__(self, interval_seconds: int, ttl_days: int) -> None:
        self.interval_seconds = max(60, interval_seconds)
        self.ttl_days = max(1, ttl_days)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._loop,
            name="attachment-cleaner",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                cleanup_attachments(self.ttl_days)
            except Exception as exc:  # pragma: no cover - logged in runtime
                print(f"[attachment-cleaner] cleanup failed: {exc}", flush=True)
            self._stop.wait(self.interval_seconds)


def ensure_directories() -> None:
    for path in (DATA_DIR, COLLECTIONS_DIR, COLLECTION_ROOT_DIR, ATTACHMENTS_DIR, CONFIG_DIR):
        path.mkdir(parents=True, exist_ok=True)


def validate_segment(value: str, name: str) -> str:
    if not SEGMENT_RE.fullmatch(value):
        raise HTTPException(
            status_code=400,
            detail=f"{name} must match {SEGMENT_RE.pattern}",
        )
    return value


def safe_filename(filename: str) -> str:
    name = Path(filename or "attachment.bin").name
    name = re.sub(r"[^A-Za-z0-9._@+-]+", "_", name).strip("._")
    return name[:120] or "attachment.bin"


def safe_content_type(content_type: str | None) -> str:
    value = (content_type or "application/octet-stream").split(";", 1)[0].strip().lower()
    if not CONTENT_TYPE_RE.fullmatch(value):
        return "application/octet-stream"
    return value


def parse_positive_int_env(name: str, default: int, minimum: int = 1) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer") from exc
    if value < minimum:
        raise ValueError(f"{name} must be >= {minimum}")
    return value


def runtime_request_limits() -> dict[str, int]:
    attachment_limit = parse_positive_int_env(
        "MAX_ATTACHMENT_BYTES",
        DEFAULT_MAX_ATTACHMENT_BYTES,
    )
    ics_limit = parse_positive_int_env("MAX_ICS_BYTES", DEFAULT_MAX_ICS_BYTES)
    request_limit = parse_positive_int_env(
        "MAX_REQUEST_BYTES",
        max(DEFAULT_MAX_REQUEST_BYTES, attachment_limit + 1024 * 1024),
    )
    return {
        "attachment": attachment_limit,
        "attachment_request": max(request_limit, attachment_limit + 1024 * 1024),
        "ics": ics_limit,
        "request": request_limit,
    }


def request_body_limit(scope: dict[str, Any], limits: dict[str, int]) -> int:
    path = str(scope.get("path", ""))
    method = str(scope.get("method", "")).upper()
    if method == "POST" and re.fullmatch(r"/api/calendars/[^/]+/[^/]+/[^/]+/attachments", path):
        return limits["attachment_request"]
    if method == "PUT" and re.fullmatch(r"/api/calendars/[^/]+/[^/]+/[^/]+", path):
        return limits["ics"]
    if method == "POST" and (path in {"/api/batch", "/api/restore"} or re.fullmatch(r"/api/calendars/[^/]+/[^/]+/import", path)):
        return limits["request"]
    if method == "POST" and path == "/api/validate":
        # JSON string escaping can double the size of an ICS body.
        return limits["ics"] * 2 + 4096
    if path.startswith("/api/"):
        return limits["ics"]
    return limits["request"]


def header_value(scope: dict[str, Any], name: str) -> str | None:
    wanted = name.lower().encode("latin-1")
    for key, value in scope.get("headers", []):
        if key.lower() == wanted:
            return value.decode("latin-1")
    return None


async def send_plain_response(send: Any, status: int, body: str) -> None:
    payload = body.encode("utf-8")
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"text/plain; charset=utf-8"),
                (b"content-length", str(len(payload)).encode("ascii")),
                (b"x-content-type-options", b"nosniff"),
            ],
        }
    )
    await send({"type": "http.response.body", "body": payload})


async def send_payload_too_large(send: Any, limit: int) -> None:
    await send_plain_response(send, 413, f"Request body too large. Limit is {limit} bytes.")


async def send_bad_request(send: Any, detail: str) -> None:
    await send_plain_response(send, 400, detail)


def is_bcrypt_hash(value: str) -> bool:
    return bool(BCRYPT_HASH_RE.fullmatch(value))


def hash_password(password: str) -> str:
    if len(password.encode("utf-8")) > 72:
        raise ValueError("CalDAV bcrypt passwords must be at most 72 UTF-8 bytes")
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt(rounds=12)).decode("ascii")


def normalize_password_secret(secret: str) -> str:
    if is_bcrypt_hash(secret):
        return secret
    return hash_password(secret)


def validate_api_key_strength(api_key: str, source: str) -> None:
    if len(api_key) < MIN_API_KEY_LENGTH:
        raise ValueError(f"{source} must be at least {MIN_API_KEY_LENGTH} characters")


def public_base_url_from_env() -> str:
    return os.environ.get("PUBLIC_BASE_URL", "").strip().rstrip("/")


def public_base_hostname() -> str | None:
    configured = public_base_url_from_env()
    if not configured:
        return None
    parsed = urlparse(configured)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("PUBLIC_BASE_URL must be an absolute http(s) origin")
    if parsed.path not in {"", "/"} or parsed.params or parsed.query or parsed.fragment:
        raise ValueError("PUBLIC_BASE_URL must not include a path, query, or fragment")
    if parsed.scheme != "https" and os.environ.get("ALLOW_INSECURE_PUBLIC_BASE_URL", "").lower() not in {"1", "true", "yes"}:
        raise ValueError("PUBLIC_BASE_URL must use https unless ALLOW_INSECURE_PUBLIC_BASE_URL=true")
    return parsed.hostname


def allowed_hosts() -> list[str]:
    configured = os.environ.get("ALLOWED_HOSTS", "").strip()
    if configured:
        hosts = [item.strip() for item in configured.split(",") if item.strip()]
    else:
        hosts = []
        hostname = public_base_hostname()
        if hostname:
            hosts.append(hostname)
    hosts.extend(["127.0.0.1", "localhost", "::1"])
    return sorted(set(hosts))


def validate_public_origin_policy() -> None:
    if public_base_url_from_env():
        public_base_hostname()
        return
    host = os.environ.get("HOST", "127.0.0.1").strip()
    if host in {"0.0.0.0", "::"} and os.environ.get("ALLOW_REQUEST_BASE_URL", "").lower() not in {"1", "true", "yes"}:
        raise ValueError("Set PUBLIC_BASE_URL when binding to a non-loopback host")


def parse_users_from_env(value: str | None) -> dict[str, str]:
    if not value:
        return {}
    value = value.strip()
    if not value:
        return {}
    if value.startswith("{"):
        parsed = json.loads(value)
        if not isinstance(parsed, dict):
            raise ValueError("CALDAV_USERS JSON must be an object")
        return {str(k): str(v) for k, v in parsed.items()}
    users: dict[str, str] = {}
    for entry in value.split(","):
        entry = entry.strip()
        if not entry:
            continue
        if ":" not in entry:
            raise ValueError("CALDAV_USERS entries must use user:password")
        username, password = entry.split(":", 1)
        username = username.strip()
        if not username or not password:
            raise ValueError("CALDAV_USERS entries require both user and password")
        users[username] = password
    return users


def load_or_create_users() -> dict[str, str]:
    users: dict[str, str] = {}
    if USERS_JSON_FILE.exists():
        users = json.loads(USERS_JSON_FILE.read_text(encoding="utf-8"))

    env_users = parse_users_from_env(os.environ.get("CALDAV_USERS"))
    for username, secret in env_users.items():
        # Keep the stored hash when the plaintext password still matches it, so a
        # restart does not change the hash (which would end web sessions).
        stored = users.get(username)
        if stored and not is_bcrypt_hash(secret) and password_matches(secret, stored):
            continue
        users[username] = secret

    write_users(users)
    return users


def password_matches(password: str, stored_hash: str) -> bool:
    try:
        return bcrypt.checkpw(password.encode("utf-8"), stored_hash.encode("ascii"))
    except (ValueError, TypeError):
        return False


def write_users(users: dict[str, str]) -> None:
    normalized: dict[str, str] = {}
    for user, password in users.items():
        validate_segment_for_startup(user, "username")
        if not isinstance(password, str) or not password:
            raise ValueError(f"password for {user!r} must be a non-empty string")
        normalized[user] = normalize_password_secret(password)

    atomic_write_text(USERS_JSON_FILE, json.dumps(normalized, indent=2, sort_keys=True) + "\n")
    atomic_write_text(
        HTPASSWD_FILE,
        "".join(f"{username}:{password}\n" for username, password in sorted(normalized.items())),
    )


def load_settings() -> dict[str, int]:
    settings = dict(DEFAULT_SETTINGS)
    if SETTINGS_FILE.exists():
        stored = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        if not isinstance(stored, dict):
            raise ValueError("settings.json must contain a JSON object")
        settings.update(stored)
    normalized = {
        "attachment_ttl_days": max(1, int(settings["attachment_ttl_days"])),
        "cleanup_interval_seconds": max(60, int(settings["cleanup_interval_seconds"])),
    }
    atomic_write_text(SETTINGS_FILE, json.dumps(normalized, indent=2, sort_keys=True) + "\n")
    return normalized


def runtime_cleanup_settings() -> dict[str, int]:
    settings = load_settings()
    return {
        "attachment_ttl_days": int(os.environ.get("ATTACHMENT_TTL_DAYS", settings["attachment_ttl_days"])),
        "cleanup_interval_seconds": int(
            os.environ.get("CLEANUP_INTERVAL_SECONDS", settings["cleanup_interval_seconds"])
        ),
    }


def validate_segment_for_startup(value: str, name: str) -> None:
    if not SEGMENT_RE.fullmatch(value):
        raise ValueError(f"{name} {value!r} must match {SEGMENT_RE.pattern}")


def load_or_create_api_key() -> str:
    env_key = os.environ.get("CALDAV_API_KEY", "").strip()
    if env_key:
        validate_api_key_strength(env_key, "CALDAV_API_KEY")
        atomic_write_text(API_KEY_FILE, env_key + "\n")
        return env_key
    if API_KEY_FILE.exists():
        stored_key = API_KEY_FILE.read_text(encoding="utf-8").strip()
        validate_api_key_strength(stored_key, str(API_KEY_FILE))
        return stored_key
    key = secrets.token_urlsafe(32)
    atomic_write_text(API_KEY_FILE, key + "\n")
    return key


def write_radicale_config() -> None:
    config = f"""
[server]
max_vevent_rrule_occurrence = {RADICALE_MAX_RRULE_OCCURRENCES}

[auth]
type = htpasswd
htpasswd_filename = {HTPASSWD_FILE}
htpasswd_encryption = bcrypt
delay = 1

[rights]
type = owner_only

[storage]
type = multifilesystem
filesystem_folder = {COLLECTIONS_DIR}

[web]
type = none

[logging]
level = info
mask_passwords = True
""".strip()
    atomic_write_text(RADICALE_CONFIG_FILE, config + "\n")
    os.environ["RADICALE_CONFIG"] = str(RADICALE_CONFIG_FILE)


def atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() and path.read_text(encoding="utf-8") == content:
        return
    if os.name == "nt":
        path.write_text(content, encoding="utf-8", newline="\n")
        return
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent, text=True)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as tmp:
            tmp.write(content)
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except PermissionError:
                pass


def atomic_write_bytes(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() and path.read_bytes() == content:
        return
    if os.name == "nt":
        path.write_bytes(content)
        return
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as tmp:
            tmp.write(content)
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except PermissionError:
                pass


@contextmanager
def storage_lock() -> Iterable[None]:
    COLLECTIONS_DIR.mkdir(parents=True, exist_ok=True)
    lock_file = COLLECTIONS_DIR / ".Radicale.lock"
    with storage_mutex:
        # flock is per open file description, so a nested acquire through a
        # second handle would deadlock; only the outermost level takes it.
        depth = getattr(storage_lock_state, "depth", 0)
        storage_lock_state.depth = depth + 1
        try:
            if depth:
                yield
                return
            with lock_file.open("a+b") as handle:
                if os.name == "nt":
                    import msvcrt

                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
                    try:
                        yield
                    finally:
                        handle.seek(0)
                        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
                    try:
                        yield
                    finally:
                        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            storage_lock_state.depth = depth


def collection_path(owner: str, calendar: str) -> Path:
    return COLLECTION_ROOT_DIR / owner / calendar


def event_path(owner: str, calendar: str, uid: str) -> Path:
    return collection_path(owner, calendar) / f"{uid}.ics"


def read_calendar_props(path: Path) -> dict[str, Any]:
    try:
        props = json.loads((path / ".Radicale.props").read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return {}
    return props if isinstance(props, dict) else {}


def calendar_exists(owner: str, calendar: str) -> bool:
    return (collection_path(owner, calendar) / ".Radicale.props").is_file()


def create_calendar(owner: str, calendar: str, display_name: str | None = None) -> Path:
    validate_segment_for_startup(owner, "owner")
    validate_segment_for_startup(calendar, "calendar")
    path = collection_path(owner, calendar)
    with storage_lock():
        path.mkdir(parents=True, exist_ok=True)
        # Merge so properties set by CalDAV clients (colour, description) survive.
        props = read_calendar_props(path)
        props["tag"] = "VCALENDAR"
        if display_name:
            props["D:displayname"] = display_name
        atomic_write_text(path / ".Radicale.props", json.dumps(props, sort_keys=True))
    return path


def ensure_calendar(owner: str, calendar: str) -> bool:
    """Create the calendar if it is missing. Returns True when it was created."""
    with storage_lock():
        if calendar_exists(owner, calendar):
            return False
        create_calendar(owner, calendar, calendar)
        return True


def list_calendars() -> list[dict[str, str]]:
    calendars: list[dict[str, str]] = []
    if not COLLECTION_ROOT_DIR.exists():
        return calendars
    for props_file in COLLECTION_ROOT_DIR.glob("*/*/.Radicale.props"):
        try:
            props = json.loads(props_file.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            props = {}
        owner = props_file.parent.parent.name
        calendar_name = props_file.parent.name
        calendars.append(
            {
                "owner": owner,
                "calendar": calendar_name,
                "display_name": str(props.get("D:displayname") or calendar_name),
                "path": f"/{owner}/{calendar_name}/",
            }
        )
    return sorted(calendars, key=lambda item: (item["owner"], item["calendar"]))


def path_is_within(path: Path, base: Path) -> bool:
    resolved_path = path.resolve()
    resolved_base = base.resolve()
    return resolved_path == resolved_base or resolved_base in resolved_path.parents


def remove_tree_under(base: Path, path: Path) -> None:
    if not path.exists():
        return
    if not path_is_within(path, base):
        raise ValueError(f"Refusing to delete path outside {base}: {path}")
    shutil.rmtree(path)


def delete_managed_attachments_for_owner(owner: str) -> int:
    records = load_attachment_index()
    kept: list[dict[str, Any]] = []
    deleted = 0
    for record in records:
        if record.get("owner") == owner:
            path = (ATTACHMENTS_DIR / str(record.get("relative_path", ""))).resolve()
            if path_is_within(path, ATTACHMENTS_DIR):
                delete_file_quietly(path)
                delete_empty_parents(path)
            deleted += 1
        else:
            kept.append(record)
    save_attachment_index(kept)
    return deleted


def rewrite_attachment_uri_owner(uri: str, source_owner: str, target_owner: str) -> str:
    marker = "/attachments/"
    if marker not in uri:
        return uri
    prefix, rest = uri.split(marker, 1)
    parts = rest.split("/", 1)
    if not parts or parts[0] != quote(source_owner, safe=""):
        return uri
    suffix = parts[1] if len(parts) > 1 else ""
    return f"{prefix}{marker}{quote(target_owner, safe='')}/{suffix}"


def validate_attachment_migration_targets(source_owner: str, target_owner: str) -> None:
    for record in load_attachment_index():
        if record.get("owner") != source_owner:
            continue
        old_relative = Path(str(record.get("relative_path", "")))
        if not old_relative.parts:
            continue
        old_path = (ATTACHMENTS_DIR / old_relative).resolve()
        new_relative = Path(target_owner).joinpath(*old_relative.parts[1:])
        new_path = (ATTACHMENTS_DIR / new_relative).resolve()
        if not path_is_within(old_path, ATTACHMENTS_DIR):
            raise ValueError(f"Refusing to move attachment outside {ATTACHMENTS_DIR}: {old_path}")
        if not path_is_within(new_path, ATTACHMENTS_DIR):
            raise ValueError(f"Refusing to move attachment outside {ATTACHMENTS_DIR}: {new_path}")
        if old_path.exists() and new_path.exists():
            raise ValueError(f"Target attachment path already exists: {new_path}")


def migrate_managed_attachments_owner(source_owner: str, target_owner: str) -> dict[str, int]:
    records = load_attachment_index()
    migrated = 0
    rewritten_uris = 0
    for record in records:
        if record.get("owner") != source_owner:
            continue
        old_relative = Path(str(record.get("relative_path", "")))
        if not old_relative.parts:
            continue
        old_path = (ATTACHMENTS_DIR / old_relative).resolve()
        new_relative = Path(target_owner).joinpath(*old_relative.parts[1:])
        new_path = (ATTACHMENTS_DIR / new_relative).resolve()
        if path_is_within(old_path, ATTACHMENTS_DIR) and old_path.exists():
            if not path_is_within(new_path, ATTACHMENTS_DIR):
                raise ValueError(f"Refusing to move attachment outside {ATTACHMENTS_DIR}: {new_path}")
            if new_path.exists():
                raise ValueError(f"Target attachment path already exists: {new_path}")
            new_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(old_path), str(new_path))
            delete_empty_parents(old_path)
        record["owner"] = target_owner
        record["relative_path"] = new_relative.as_posix()
        old_uri = str(record.get("uri", ""))
        new_uri = rewrite_attachment_uri_owner(old_uri, source_owner, target_owner)
        if new_uri != old_uri:
            record["uri"] = new_uri
            rewritten_uris += 1
        migrated += 1
    save_attachment_index(records)
    return {"attachments_migrated": migrated, "attachment_uris_rewritten": rewritten_uris}


def rewrite_calendar_attachment_uris(source_owner: str, target_owner: str) -> int:
    rewritten = 0
    owner_root = COLLECTION_ROOT_DIR / target_owner
    if not owner_root.exists():
        return 0
    for event_file in owner_root.glob("*/*.ics"):
        try:
            calendar = Calendar.from_ical(event_file.read_bytes())
        except Exception:
            continue
        file_changed = False
        for event in calendar.walk("VEVENT"):
            attachments = attach_values(event)
            if not attachments:
                continue
            changed = False
            for item in attachments:
                uri = str(item)
                new_uri = rewrite_attachment_uri_owner(uri, source_owner, target_owner)
                if new_uri != uri:
                    changed = True
                    rewritten += 1
            if changed:
                file_changed = True
                event.pop("ATTACH", None)
                for item in attachments:
                    uri = str(item)
                    new_uri = rewrite_attachment_uri_owner(uri, source_owner, target_owner)
                    if new_uri != uri:
                        params = dict(getattr(item, "params", {}))
                        event.add("ATTACH", new_uri, parameters=params)
                    else:
                        event.add("ATTACH", item, encode=0)
        if file_changed:
            atomic_write_bytes(event_file, calendar.to_ical())
    return rewritten


def migrate_user_data(source_owner: str, target_owner: str) -> dict[str, int]:
    validate_segment_for_startup(source_owner, "source owner")
    validate_segment_for_startup(target_owner, "target owner")
    if source_owner == target_owner:
        raise ValueError("source and target users must be different")

    migrated_calendars = 0
    with storage_lock():
        source_root = COLLECTION_ROOT_DIR / source_owner
        target_root = COLLECTION_ROOT_DIR / target_owner
        legacy_source_root = COLLECTIONS_DIR / source_owner
        legacy_target_root = COLLECTIONS_DIR / target_owner
        if source_root.exists():
            for calendar_dir in source_root.iterdir():
                if not calendar_dir.is_dir():
                    continue
                target_dir = target_root / calendar_dir.name
                if target_dir.exists():
                    raise ValueError(
                        f"Target user already has calendar {calendar_dir.name!r}; rename or remove it first"
                    )
        if legacy_source_root.exists() and legacy_target_root.exists():
            raise ValueError(f"Target legacy collection path already exists: {legacy_target_root}")
        validate_attachment_migration_targets(source_owner, target_owner)

        if source_root.exists():
            target_root.mkdir(parents=True, exist_ok=True)
            for calendar_dir in source_root.iterdir():
                if calendar_dir.is_dir():
                    shutil.move(str(calendar_dir), str(target_root / calendar_dir.name))
                    migrated_calendars += 1
            remove_tree_under(COLLECTION_ROOT_DIR, source_root)

        if legacy_source_root.exists():
            legacy_target_root.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(legacy_source_root), str(legacy_target_root))

        attachment_migration = migrate_managed_attachments_owner(source_owner, target_owner)
        event_uris_rewritten = rewrite_calendar_attachment_uris(source_owner, target_owner)

    return {
        "calendars_migrated": migrated_calendars,
        **attachment_migration,
        "event_attachment_uris_rewritten": event_uris_rewritten,
    }


def delete_user(username: str, mode: str, target_user: str | None = None) -> dict[str, Any]:
    validate_segment_for_startup(username, "username")
    if mode not in {"delete", "migrate"}:
        raise ValueError("mode must be 'delete' or 'migrate'")
    users = load_or_create_users()
    if mode == "migrate":
        if not target_user:
            raise ValueError("target_user is required for migration")
        validate_segment_for_startup(target_user, "target username")
        if target_user not in users:
            raise ValueError(f"target user does not exist: {target_user}")
        migration = migrate_user_data(username, target_user)
    else:
        migration = {
            "calendars_migrated": 0,
            "attachments_migrated": 0,
            "attachment_uris_rewritten": 0,
            "event_attachment_uris_rewritten": 0,
        }

    existed = username in users
    if existed:
        del users[username]
        write_users(users)

    result: dict[str, Any] = {
        "user_deleted": existed,
        "mode": mode,
        "data_deleted": False,
        "attachments_deleted": 0,
        **migration,
    }
    if mode == "delete":
        with storage_lock():
            result["attachments_deleted"] = delete_managed_attachments_for_owner(username)
            remove_tree_under(COLLECTION_ROOT_DIR, COLLECTION_ROOT_DIR / username)
            remove_tree_under(COLLECTIONS_DIR, COLLECTIONS_DIR / username)
        result["data_deleted"] = True
    return result


def parse_calendar(data: bytes) -> Calendar:
    try:
        calendar = Calendar.from_ical(data)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Invalid iCalendar data: {exc}") from exc
    events = list(calendar.walk("VEVENT"))
    if not events:
        raise HTTPException(status_code=400, detail="ICS must contain exactly one VEVENT")
    uids = {str(event.get("UID", "")).strip() for event in events}
    if "" in uids:
        raise HTTPException(status_code=400, detail="VEVENT must contain UID")
    if len(events) > 1:
        # A recurring series may carry RECURRENCE-ID overrides in the same resource.
        masters = [event for event in events if event.get("RECURRENCE-ID") is None]
        if len(uids) != 1 or len(masters) > 1:
            raise HTTPException(
                status_code=400,
                detail="ICS must contain exactly one VEVENT, or one series plus RECURRENCE-ID overrides sharing its UID",
            )
        recurrence_ids = [event["RECURRENCE-ID"].to_ical() for event in events if event.get("RECURRENCE-ID") is not None]
        if len(set(recurrence_ids)) != len(recurrence_ids):
            raise HTTPException(status_code=400, detail="ICS contains duplicate RECURRENCE-ID overrides")
    return calendar


def property_parse_errors(calendar: Calendar) -> list[str]:
    problems: list[str] = []
    for component in calendar.walk():
        for name, message in getattr(component, "errors", None) or []:
            label = f"{component.name}.{name}" if name else str(component.name)
            problems.append(f"{label}: {message}")
    return problems


def event_uid(calendar: Calendar) -> str:
    return str(list(calendar.walk("VEVENT"))[0].get("UID"))


def master_event(calendar: Calendar) -> Any:
    events = list(calendar.walk("VEVENT"))
    for event in events:
        if event.get("RECURRENCE-ID") is None:
            return event
    return events[0]


def attach_values(component: Any) -> list[Any]:
    attachments = component.get("ATTACH")
    if attachments is None:
        return []
    return attachments if isinstance(attachments, list) else [attachments]


def degenerate_rrule_errors(calendar: Calendar) -> list[str]:
    """RRULEs that make recurrence libraries loop forever (e.g. INTERVAL=0)."""
    problems: list[str] = []
    for event in calendar.walk("VEVENT"):
        for rule in listify(event.get("RRULE")):
            for key in ("INTERVAL", "COUNT"):
                for value in rule.get(key, []):
                    try:
                        number = int(value)
                    except (TypeError, ValueError):
                        number = 0
                    if number < 1:
                        problems.append(f"RRULE {key} must be a positive integer, got {value!r}")
    return problems


def listify(value: Any) -> list[Any]:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def unresolvable_tzids(calendar: Calendar) -> list[str]:
    """TZIDs that no embedded VTIMEZONE defines and that are not IANA names, in first-use order."""
    defined = {str(tz.get("TZID")) for tz in calendar.walk("VTIMEZONE")}
    found: list[str] = []
    for component in calendar.subcomponents:
        if component.name not in CALENDAR_COMPONENTS:
            continue
        for _prop, tzid in tzid_references(component):
            if tzid not in defined and tzid not in found and not is_iana_timezone(tzid):
                found.append(tzid)
    return found


def normalize_calendar(data: bytes, expected_uid: str) -> bytes:
    calendar = parse_calendar(data)
    problems = property_parse_errors(calendar) + degenerate_rrule_errors(calendar)
    if problems:
        # The parser would silently drop these properties; refuse instead of losing data.
        raise HTTPException(status_code=400, detail="Invalid iCalendar data: " + "; ".join(problems[:5]))
    unresolvable = unresolvable_tzids(calendar)
    if unresolvable:
        # Unknown zones are parsed as floating times and would silently shift by the UTC offset.
        raise ApiError(
            400,
            "unresolvable_tzid",
            f"TZID {unresolvable[0]!r} is neither defined by a VTIMEZONE in the ICS nor an IANA time zone",
            hint="Use an IANA name such as Europe/Berlin, or include a VTIMEZONE that defines the TZID.",
            details={"tzids": unresolvable},
        )
    uid = event_uid(calendar)
    if uid != expected_uid:
        raise ApiError(
            409,
            "uid_mismatch",
            f"VEVENT UID {uid!r} does not match URL uid {expected_uid!r}",
            hint="The UID inside the ICS must equal the {uid} path segment.",
        )
    return calendar.to_ical()


class _ValidationLogFilter(logging.Filter):
    """Drop Radicale log records emitted while we validate, so UIDs and rules stay out of logs."""

    active = threading.local()

    def filter(self, record: logging.LogRecord) -> bool:
        return not getattr(self.active, "on", False)


_validation_log_filter = _ValidationLogFilter()
logging.getLogger("radicale").addFilter(_validation_log_filter)


@contextmanager
def quiet_radicale_logger() -> Iterable[None]:
    _ValidationLogFilter.active.on = True
    try:
        yield
    finally:
        _ValidationLogFilter.active.on = False


def caldav_load_error(data: bytes) -> str | None:
    """Run Radicale's own loader; items it rejects are invisible to CalDAV clients."""
    from radicale import item as radicale_item

    try:
        vobject_items = radicale_item.read_components(data.decode("utf-8"))
        with quiet_radicale_logger():
            radicale_item.check_and_sanitize_items(
                vobject_items,
                max_vevent_rrule_occurrence=RADICALE_MAX_RRULE_OCCURRENCES,
                tag="VCALENDAR",
            )
        (vobject_item,) = vobject_items
        item = radicale_item.Item(collection_path="validate", vobject_item=vobject_item)
        item.etag, item.uid, item.time_range  # noqa: B018 - force Radicale to compute these
    except Exception as exc:
        return str(exc) or exc.__class__.__name__
    return None


def prepare_event_body(data: bytes, uid: str) -> bytes:
    normalized = normalize_calendar(data, uid)
    error = caldav_load_error(normalized)
    if error:
        raise HTTPException(status_code=400, detail=f"CalDAV clients could not load this event: {error}")
    return normalized


# ---------------------------------------------------------------------------
# Stored items: tolerant parsing with an in-memory cache keyed by file stat.
# ---------------------------------------------------------------------------


@dataclass
class StoredItem:
    href: str
    path: Path
    etag: str
    size: int
    mtime_ns: int
    inode: int
    ctime_ns: int
    calendar: Calendar | None
    uid: str | None
    component: str | None
    error: str | None

    @property
    def last_modified(self) -> datetime:
        return datetime.fromtimestamp(self.mtime_ns / 1_000_000_000, tz=timezone.utc)

    @property
    def stamp(self) -> tuple[int, int, int, int]:
        return (self.mtime_ns, self.size, self.inode, self.ctime_ns)


def file_stamp(stat: os.stat_result) -> tuple[int, int, int, int]:
    # ctime catches in-place edits that keep size and mtime; it cannot be set from user space.
    return (stat.st_mtime_ns, stat.st_size, stat.st_ino, stat.st_ctime_ns)


_stored_item_cache: dict[str, StoredItem] = {}
MAX_CACHED_ITEMS = 50_000
_stored_item_cache_lock = threading.Lock()


def compute_etag(data: bytes) -> str:
    return '"' + hashlib.sha256(data).hexdigest()[:32] + '"'


def http_date(timestamp: float) -> str:
    return formatdate(timestamp, usegmt=True)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def is_item_filename(name: str) -> bool:
    # Mirrors Radicale's is_safe_filesystem_path_component() for item files.
    return bool(name) and not name.startswith(".") and not name.endswith("~") and "/" not in name and "\\" not in name


def iter_collection_files(owner: str, calendar: str) -> list[Path]:
    try:
        with os.scandir(collection_path(owner, calendar)) as entries:
            names = sorted(entry.name for entry in entries if entry.is_file() and is_item_filename(entry.name))
    except (FileNotFoundError, NotADirectoryError):
        return []
    directory = collection_path(owner, calendar)
    return [directory / name for name in names]


def read_stored_item(path: Path) -> StoredItem | None:
    key = str(path)
    try:
        with path.open("rb") as handle:
            stat = os.fstat(handle.fileno())
            with _stored_item_cache_lock:
                cached = _stored_item_cache.get(key)
            if cached and cached.stamp == file_stamp(stat):
                return cached
            data = handle.read()
    except (FileNotFoundError, IsADirectoryError):
        with _stored_item_cache_lock:
            _stored_item_cache.pop(key, None)
        return None
    calendar: Calendar | None = None
    error: str | None = None
    uid: str | None = None
    component: str | None = None
    try:
        calendar = Calendar.from_ical(data)
    except Exception as exc:
        error = f"Invalid iCalendar data: {exc}"[:300]
    if calendar is not None:
        for sub in calendar.subcomponents:
            if sub.name in CALENDAR_COMPONENTS:
                uid = str(sub.get("UID", "")).strip() or None
                component = sub.name
                break
    item = StoredItem(
        href=path.name,
        path=path,
        etag=compute_etag(data),
        size=stat.st_size,
        mtime_ns=stat.st_mtime_ns,
        inode=stat.st_ino,
        ctime_ns=stat.st_ctime_ns,
        calendar=calendar,
        uid=uid,
        component=component,
        error=error,
    )
    with _stored_item_cache_lock:
        if len(_stored_item_cache) >= MAX_CACHED_ITEMS:
            _stored_item_cache.clear()
        _stored_item_cache[key] = item
    return item


def find_event_path(owner: str, calendar: str, uid: str) -> Path | None:
    """Locate an event by UID, including files whose name differs from the UID.

    CalDAV clients choose their own resource names, so `<uid>.ics` is only the
    convention for events created through this API.
    """
    direct = event_path(owner, calendar, uid)
    if direct.is_file():
        return direct
    for path in iter_collection_files(owner, calendar):
        item = read_stored_item(path)
        if item and item.uid == uid:
            return path
    return None


def read_event(owner: str, calendar: str, uid: str) -> tuple[Path, bytes, os.stat_result] | None:
    path = find_event_path(owner, calendar, uid)
    if path is None:
        return None
    try:
        with path.open("rb") as handle:
            return path, handle.read(), os.fstat(handle.fileno())
    except FileNotFoundError:
        return None


def load_event(owner: str, calendar: str, uid: str) -> bytes:
    found = read_event(owner, calendar, uid)
    if found is None:
        raise ApiError(404, "event_not_found", "Event not found")
    return found[1]


# ---------------------------------------------------------------------------
# Conditional requests
# ---------------------------------------------------------------------------


def parse_entity_tags(value: str) -> list[str] | None:
    """Parse an If-Match / If-None-Match header. None means `*`."""
    value = value.strip()
    if value == "*":
        return None
    tags = re.findall(r'(?:W/)?"[^"]*"', value)
    if not tags:
        raise HTTPException(status_code=400, detail="Malformed entity-tag list; ETags must be quoted")
    return tags


def precondition_failed(detail: str, current_etag: str | None) -> HTTPException:
    headers = {"ETag": current_etag} if current_etag else None
    return HTTPException(status_code=412, detail=detail, headers=headers)


def check_write_preconditions(current_etag: str | None, if_match: str | None, if_none_match: str | None) -> None:
    if if_match is not None:
        tags = parse_entity_tags(if_match)
        if current_etag is None:
            raise precondition_failed("If-Match failed: the event does not exist", None)
        # Strong comparison: weak tags never match for writes.
        if tags is not None and current_etag not in tags:
            if all(tag.startswith("W/") for tag in tags):
                raise precondition_failed("If-Match failed: weak ETags (W/...) never match for writes; send the strong ETag", current_etag)
            raise precondition_failed(f"If-Match failed: the event has changed (current ETag {current_etag})", current_etag)
    if if_none_match is not None:
        tags = parse_entity_tags(if_none_match)
        if current_etag is not None:
            if tags is None:
                raise precondition_failed("If-None-Match: * failed: the event already exists", current_etag)
            if current_etag in {tag.removeprefix("W/") for tag in tags}:
                raise precondition_failed("If-None-Match failed: the event matches the given ETag", current_etag)


def if_none_match_hits(header: str | None, current_etag: str) -> bool:
    if header is None:
        return False
    try:
        tags = parse_entity_tags(header)
    except HTTPException:
        return False  # unquoted or garbage header: serve the full response
    return tags is None or current_etag in {tag.removeprefix("W/") for tag in tags}


# ---------------------------------------------------------------------------
# Writes: every mutation of event files goes through commit_writes().
# ---------------------------------------------------------------------------


@dataclass
class PlannedWrite:
    owner: str
    calendar: str
    uid: str
    path: Path
    data: bytes | None  # None deletes the file


def commit_writes(writes: list[PlannedWrite], source: str) -> None:
    """Apply event writes all-or-nothing. The caller must hold storage_lock()."""
    if not writes:
        return
    scopes = sorted({(write.owner, write.calendar) for write in writes})
    journal_sync(scopes, "external")
    created_calendars: list[Path] = []
    snapshots: list[tuple[Path, bytes | None]] = []
    try:
        for owner, calendar in scopes:
            needs_calendar = any(w.data is not None for w in writes if (w.owner, w.calendar) == (owner, calendar))
            if needs_calendar and ensure_calendar(owner, calendar):
                created_calendars.append(collection_path(owner, calendar))
                journal_mark_known(owner, calendar)
        for write in writes:
            previous = write.path.read_bytes() if write.path.exists() else None
            snapshots.append((write.path, previous))
            if write.data is None:
                if previous is not None:
                    write.path.unlink()
            else:
                atomic_write_bytes(write.path, write.data)
    except Exception:
        for path, previous in reversed(snapshots):
            try:
                if previous is None:
                    delete_file_quietly(path)
                else:
                    atomic_write_bytes(path, previous)
            except Exception as exc:  # pragma: no cover - best effort
                print(f"[storage] rollback failed for one file: {exc.__class__.__name__}", flush=True)
        for directory in created_calendars:
            try:
                remove_tree_under(COLLECTION_ROOT_DIR, directory)
            except Exception:  # pragma: no cover - best effort
                pass
        raise
    for owner, calendar, uid in sorted({(write.owner, write.calendar, write.uid) for write in writes}):
        try:
            # Several files can carry the same UID (e.g. copies made by clients); an
            # attachment stays as long as any of them still references it.
            allowed: set[str] | None = set()
            for path in iter_collection_files(owner, calendar):
                item = read_stored_item(path)
                if item is None or item.uid != uid:
                    continue
                uris = attachment_uris_from_ics(path.read_bytes())
                if uris is None:
                    allowed = None  # unparseable copy: keep everything rather than guess
                    break
                allowed |= uris
            if allowed is not None:
                reconcile_managed_attachments(owner, calendar, uid, allowed)
        except Exception as exc:  # pragma: no cover - attachments must not undo an applied write
            print(f"[attachments] reconcile failed: {exc.__class__.__name__}", flush=True)
    journal_sync(scopes, source)


def put_event(
    owner: str,
    calendar: str,
    uid: str,
    data: bytes,
    if_match: str | None = None,
    if_none_match: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    validate_segment_for_startup(owner, "owner")
    validate_segment_for_startup(calendar, "calendar")
    validate_segment_for_startup(uid, "uid")
    normalized = prepare_event_body(data, uid)
    with storage_lock():
        found = read_event(owner, calendar, uid)
        current = found[1] if found else None
        check_write_preconditions(compute_etag(current) if current is not None else None, if_match, if_none_match)
        path = found[0] if found else event_path(owner, calendar, uid)
        result: dict[str, Any] = {
            "created": current is None,
            "changed": current != normalized,
            "path": path,
            "data": normalized,
            "etag": compute_etag(normalized),
            "last_modified": None,
        }
        if not dry_run:
            commit_writes([PlannedWrite(owner, calendar, uid, path, normalized)], "api")
            result["last_modified"] = path.stat().st_mtime
    return result


def upsert_event(owner: str, calendar: str, uid: str, data: bytes) -> Path:
    return put_event(owner, calendar, uid, data)["path"]


def delete_event(owner: str, calendar: str, uid: str, if_match: str | None = None) -> bool:
    validate_segment_for_startup(owner, "owner")
    validate_segment_for_startup(calendar, "calendar")
    validate_segment_for_startup(uid, "uid")
    with storage_lock():
        found = read_event(owner, calendar, uid)
        check_write_preconditions(compute_etag(found[1]) if found else None, if_match, None)
        if found is None:
            delete_managed_attachments(owner, calendar, uid)
            return False
        commit_writes([PlannedWrite(owner, calendar, uid, found[0], None)], "api")
    return True


def delete_event_and_attachments(owner: str, calendar: str, uid: str) -> bool:
    return delete_event(owner, calendar, uid)


def attachment_uris_from_ics(data: bytes) -> set[str] | None:
    """URIs referenced by ATTACH properties, or None when the data cannot be parsed."""
    try:
        calendar = Calendar.from_ical(data)
    except Exception:
        return None
    uris: set[str] = set()
    for event in calendar.walk("VEVENT"):
        for item in attach_values(event):
            if str(item).startswith(("http://", "https://", "/")):
                uris.add(str(item))
    return uris


def add_attachment_to_ics(data: bytes, public_uri: str, content_type: str, filename: str) -> bytes:
    calendar = parse_calendar(data)
    master_event(calendar).add(
        "ATTACH",
        public_uri,
        parameters={
            "VALUE": "URI",
            "FMTTYPE": content_type or "application/octet-stream",
            "FILENAME": filename,
        },
    )
    return calendar.to_ical()


def remove_attachment_uris_from_ics(data: bytes, stale_uris: set[str]) -> bytes | None:
    """Return the event without the given ATTACH URIs, or None if nothing changed."""
    try:
        calendar = Calendar.from_ical(data)
    except Exception:
        return None
    changed = False
    for event in calendar.walk("VEVENT"):
        attachments = attach_values(event)
        kept = [item for item in attachments if str(item) not in stale_uris]
        if len(kept) == len(attachments):
            continue
        changed = True
        event.pop("ATTACH", None)
        for item in kept:
            event.add("ATTACH", item, encode=0)
    return calendar.to_ical() if changed else None


# ---------------------------------------------------------------------------
# Time handling
# ---------------------------------------------------------------------------


@dataclass
class Bounds:
    start: date | None
    end: date | None
    start_utc: datetime | None
    end_utc: datetime | None
    all_day: bool


def default_timezone_name() -> str:
    return os.environ.get("DEFAULT_TIMEZONE", "").strip() or "UTC"


def resolve_timezone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=f"Unknown timezone {name!r}") from exc


def default_timezone() -> Any:
    try:
        return ZoneInfo(default_timezone_name())
    except (ZoneInfoNotFoundError, ValueError):
        return timezone.utc


def to_utc(value: Any, tz: Any) -> datetime | None:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=tz)
        return value.astimezone(timezone.utc)
    if isinstance(value, date):
        return datetime.combine(value, datetime_time.min, tzinfo=tz).astimezone(timezone.utc)
    return None


def decoded_or_none(component: Any, name: str) -> Any:
    try:
        return component.decoded(name, None)
    except Exception:
        return None


def component_bounds(component: Any, tz: Any) -> Bounds:
    start = decoded_or_none(component, "DTSTART")
    if not isinstance(start, date):
        return Bounds(None, None, None, None, False)
    all_day = not isinstance(start, datetime)
    end = decoded_or_none(component, "DTEND")
    if not isinstance(end, date):
        duration = decoded_or_none(component, "DURATION")
        if isinstance(duration, timedelta):
            end = start + duration
        elif all_day:
            end = start + timedelta(days=1)
        else:
            end = start
    start_utc = to_utc(start, tz)
    end_utc = to_utc(end, tz)
    if end_utc is None or (start_utc is not None and end_utc < start_utc):
        end_utc = start_utc
    return Bounds(start, end, start_utc, end_utc, all_day)


def overlaps(bounds: Bounds, range_from: datetime | None, range_to: datetime | None) -> bool:
    """RFC 4791 time-range semantics: start < to AND end > from; instants need from <= start."""
    if range_from is None and range_to is None:
        return True
    if bounds.start_utc is None or bounds.end_utc is None:
        return False
    if range_to is not None and bounds.start_utc >= range_to:
        return False
    if range_from is None:
        return True
    if bounds.end_utc > bounds.start_utc:
        return bounds.end_utc > range_from
    return bounds.start_utc >= range_from


def is_recurring_calendar(calendar: Calendar) -> bool:
    return any(event.get("RRULE") is not None or event.get("RDATE") is not None for event in calendar.walk("VEVENT"))


def has_unbounded_rrule(calendar: Calendar) -> bool:
    if degenerate_rrule_errors(calendar):
        return True
    for event in calendar.walk("VEVENT"):
        rules = event.get("RRULE")
        if rules is None:
            continue
        for rule in rules if isinstance(rules, list) else [rules]:
            if "COUNT" not in rule and "UNTIL" not in rule:
                return True
    return False


def earliest_start(calendar: Calendar, tz: Any) -> datetime | None:
    starts = [component_bounds(event, tz).start_utc for event in calendar.walk("VEVENT")]
    starts = [start for start in starts if start is not None]
    return min(starts) if starts else None


def iter_occurrences(
    calendar: Calendar,
    range_from: datetime | None,
    range_to: datetime | None,
    tz: Any,
    budget: list[int],
) -> Iterable[tuple[Any, Bounds]]:
    """Yield (instance component, bounds) for occurrences overlapping the range.

    Bounded ranges are expanded in fixed-size chunks with between(), which is far
    cheaper per instance than after(); after() is only used to find the first
    instance of an open-ended range.
    """
    problems = degenerate_rrule_errors(calendar)
    if problems:
        raise ValueError(problems[0])  # would never terminate; callers report the item as invalid
    query = recurring_ical_events.of(calendar)
    scan_from = (range_from or EARLIEST_SCAN_START) - RECURRENCE_SCAN_MARGIN
    first = earliest_start(calendar, tz)
    if first is not None:
        scan_from = max(scan_from, first - RECURRENCE_SCAN_MARGIN)
    if range_to is None:
        for occurrence in query.after(scan_from):
            bounds = component_bounds(occurrence, tz)
            budget[0] -= 1
            if budget[0] < 0:
                raise too_many_instances()
            if overlaps(bounds, range_from, range_to):
                yield occurrence, bounds
        return
    scan_to = range_to + RECURRENCE_SCAN_MARGIN
    seen: set[tuple[int, int]] = set()
    chunk_start = scan_from
    while chunk_start < scan_to:
        chunk_end = min(chunk_start + OCCURRENCE_CHUNK, scan_to)
        found: list[tuple[Any, Bounds]] = []
        for occurrence in query.between(chunk_start, chunk_end):
            bounds = component_bounds(occurrence, tz)
            # Instances spanning a chunk boundary are returned by both chunks.
            key = (
                epoch_microseconds(to_utc(decoded_or_none(occurrence, "RECURRENCE-ID"), tz)),
                epoch_microseconds(bounds.start_utc),
            )
            if key in seen:
                continue
            seen.add(key)
            found.append((occurrence, bounds))
        budget[0] -= len(found)
        if budget[0] < 0:
            raise too_many_instances()
        found.sort(key=lambda pair: epoch_microseconds(pair[1].start_utc))
        for occurrence, bounds in found:
            if overlaps(bounds, range_from, range_to):
                yield occurrence, bounds
        chunk_start = chunk_end


def series_overlaps(
    calendar: Calendar,
    range_from: datetime | None,
    range_to: datetime | None,
    tz: Any,
    budget: list[int],
) -> bool:
    # Instances come in start order, so the first one ending after `from` has the
    # earliest start of all candidates; the series matches iff it starts before `to`.
    for _occurrence, bounds in iter_occurrences(calendar, range_from, None, tz, budget):
        return range_to is None or (bounds.start_utc is not None and bounds.start_utc < range_to)
    return False


def too_many_instances() -> HTTPException:
    return HTTPException(
        status_code=422,
        detail=f"More than {MAX_EXPANDED_INSTANCES} recurrence instances in this window; narrow from/to",
    )


def series_last_end(calendar: Calendar, tz: Any) -> datetime | None:
    """End of the last instance of a finite series (dateutil is much faster than full expansion)."""
    events = list(calendar.walk("VEVENT"))
    ends = [component_bounds(event, tz).end_utc for event in events if event.get("RECURRENCE-ID") is not None]
    master = next((event for event in events if event.get("RECURRENCE-ID") is None), None)
    if master is not None:
        start = decoded_or_none(master, "DTSTART")
        bounds = component_bounds(master, tz)
        if isinstance(start, date) and bounds.start_utc and bounds.end_utc:
            reference = as_naive_or_aware(start, start)
            ruleset = dateutil_rrule.rruleset()
            rules = master.get("RRULE")
            for rule in [] if rules is None else rules if isinstance(rules, list) else [rules]:
                ruleset.rrule(dateutil_rrule.rrulestr(rule.to_ical().decode("utf-8"), dtstart=reference))
            for name, add in (("RDATE", ruleset.rdate), ("EXDATE", ruleset.exdate)):
                props = master.get(name)
                for prop in [] if props is None else props if isinstance(props, list) else [props]:
                    for item in prop.dts:
                        if isinstance(item.dt, date):
                            add(as_naive_or_aware(item.dt, start))
            last = None
            for count, occurrence in enumerate(ruleset):
                if count >= 100_000:
                    return None
                last = occurrence
            if last is not None:
                last_start = to_utc(last, tz)
                if last_start is not None:
                    ends.append(last_start + (bounds.end_utc - bounds.start_utc))
    ends = [end for end in ends if end is not None]
    return max(ends) if ends else None


def event_end_from_ics(data: bytes) -> datetime | None:
    """Time after which the event (or the last instance of a series) is over.

    Returns None when it cannot be determined or the series never ends.
    """
    try:
        calendar = Calendar.from_ical(data)
    except Exception:
        return None
    if not list(calendar.walk("VEVENT")):
        return None
    tz = default_timezone()
    if not is_recurring_calendar(calendar):
        return component_bounds(master_event(calendar), tz).end_utc
    if has_unbounded_rrule(calendar):
        return None
    try:
        return series_last_end(calendar, tz)
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Change journal
# ---------------------------------------------------------------------------


class ChangeJournal:
    """Append-only change log reconciled against the files on disk.

    Writes made through the management API are recorded with their source.
    Anything else (CalDAV clients, the CLI, manual edits) is detected by
    comparing each file with the last known state and recorded as `external`.
    Callers must hold storage_lock().
    """

    SCHEMA = """
    CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS changes (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        owner TEXT NOT NULL,
        calendar TEXT NOT NULL,
        href TEXT NOT NULL,
        uid TEXT,
        type TEXT NOT NULL,
        etag TEXT,
        modified_at TEXT NOT NULL,
        source TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS changes_by_calendar ON changes(owner, calendar, seq);
    CREATE INDEX IF NOT EXISTS changes_by_uid ON changes(owner, calendar, uid, seq);
    CREATE TABLE IF NOT EXISTS state (
        owner TEXT NOT NULL,
        calendar TEXT NOT NULL,
        href TEXT NOT NULL,
        uid TEXT,
        etag TEXT NOT NULL,
        mtime_ns INTEGER NOT NULL,
        size INTEGER NOT NULL,
        inode INTEGER NOT NULL,
        ctime_ns INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (owner, calendar, href)
    );
    CREATE TABLE IF NOT EXISTS known_calendars (
        owner TEXT NOT NULL,
        calendar TEXT NOT NULL,
        PRIMARY KEY (owner, calendar)
    );
    """

    def __init__(self, path: Path) -> None:
        self.path = path

    @contextmanager
    def connect(self) -> Iterable[sqlite3.Connection]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.path, timeout=30)
        conn.row_factory = sqlite3.Row
        try:
            conn.executescript(self.SCHEMA)
            columns = {row[1] for row in conn.execute("PRAGMA table_info(state)")}
            if "ctime_ns" not in columns:
                conn.execute("ALTER TABLE state ADD COLUMN ctime_ns INTEGER NOT NULL DEFAULT 0")
            conn.execute("INSERT OR IGNORE INTO meta(key, value) VALUES ('journal_id', ?)", (secrets.token_hex(8),))
            conn.commit()
            yield conn
        finally:
            conn.close()

    @staticmethod
    def journal_id(conn: sqlite3.Connection) -> str:
        return str(conn.execute("SELECT value FROM meta WHERE key = 'journal_id'").fetchone()[0])

    @staticmethod
    def current_seq(conn: sqlite3.Connection) -> int:
        return int(conn.execute("SELECT COALESCE(MAX(seq), 0) FROM changes").fetchone()[0])

    def all_scopes(self, conn: sqlite3.Connection, owner: str | None = None) -> list[tuple[str, str]]:
        scopes: set[tuple[str, str]] = set()
        if COLLECTION_ROOT_DIR.exists():
            for owner_dir in COLLECTION_ROOT_DIR.iterdir():
                if not owner_dir.is_dir() or (owner and owner_dir.name != owner):
                    continue
                for calendar_dir in owner_dir.iterdir():
                    if calendar_dir.is_dir() and is_item_filename(calendar_dir.name):
                        scopes.add((owner_dir.name, calendar_dir.name))
        for row in conn.execute("SELECT DISTINCT owner, calendar FROM state"):
            if not owner or row["owner"] == owner:
                scopes.add((row["owner"], row["calendar"]))
        return sorted(scopes)

    def sync(self, scopes: Iterable[tuple[str, str]] | None, source: str) -> None:
        with self.connect() as conn:
            with conn:
                for owner, calendar in self.all_scopes(conn) if scopes is None else scopes:
                    self._sync_calendar(conn, owner, calendar, source)

    def _record(
        self,
        conn: sqlite3.Connection,
        owner: str,
        calendar: str,
        href: str,
        uid: str | None,
        change_type: str,
        etag: str | None,
        modified_at: str,
        source: str,
    ) -> None:
        conn.execute(
            "INSERT INTO changes(owner, calendar, href, uid, type, etag, modified_at, source) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (owner, calendar, href, uid, change_type, etag, modified_at, source),
        )

    def _sync_calendar(self, conn: sqlite3.Connection, owner: str, calendar: str, source: str) -> None:
        known = {
            row["href"]: row
            for row in conn.execute("SELECT * FROM state WHERE owner = ? AND calendar = ?", (owner, calendar))
        }
        if not known and not collection_path(owner, calendar).is_dir():
            return
        first_seen = (
            conn.execute("INSERT OR IGNORE INTO known_calendars(owner, calendar) VALUES (?, ?)", (owner, calendar)).rowcount
            == 1
        )
        label = "baseline" if first_seen else source
        now = utc_now_iso()
        seen: set[str] = set()
        for path in iter_collection_files(owner, calendar):
            href = path.name
            try:
                stat = path.stat()
            except FileNotFoundError:
                continue
            row = known.get(href)
            if row is not None and (row["mtime_ns"], row["size"], row["inode"], row["ctime_ns"]) == file_stamp(stat):
                seen.add(href)
                continue
            item = read_stored_item(path)
            if item is None:
                continue
            seen.add(href)
            if row is None:
                change_type: str | None = "created"
            elif row["etag"] != item.etag:
                change_type = "updated"
            else:
                change_type = None
            conn.execute(
                "INSERT OR REPLACE INTO state(owner, calendar, href, uid, etag, mtime_ns, size, inode, ctime_ns)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (owner, calendar, href, item.uid, item.etag, item.mtime_ns, item.size, item.inode, item.ctime_ns),
            )
            if change_type:
                modified_at = item.last_modified.isoformat() if label in {"external", "baseline"} else now
                self._record(conn, owner, calendar, href, item.uid, change_type, item.etag, modified_at, label)
        for href, row in known.items():
            if href in seen:
                continue
            conn.execute("DELETE FROM state WHERE owner = ? AND calendar = ? AND href = ?", (owner, calendar, href))
            self._record(conn, owner, calendar, href, row["uid"], "deleted", None, now, source)

    def changes(
        self,
        after_seq: int,
        owner: str | None,
        calendar: str | None,
        uid: str | None,
        limit: int,
    ) -> tuple[list[dict[str, Any]], bool, int, str]:
        clauses = ["seq > ?"]
        params: list[Any] = [after_seq]
        for column, value in (("owner", owner), ("calendar", calendar), ("uid", uid)):
            if value is not None:
                clauses.append(f"{column} = ?")
                params.append(value)
        with self.connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM changes WHERE {' AND '.join(clauses)} ORDER BY seq LIMIT ?",
                (*params, limit + 1),
            ).fetchall()
            current = self.current_seq(conn)
            journal_id = self.journal_id(conn)
        has_more = len(rows) > limit
        return [dict(row) for row in rows[:limit]], has_more, current, journal_id

    def journal_id_value(self) -> str:
        with self.connect() as conn:
            return self.journal_id(conn)


journal = ChangeJournal(JOURNAL_FILE)


def journal_mark_known(owner: str, calendar: str) -> None:
    """Register a calendar created by an API write, so its first events are not labelled baseline."""
    try:
        with journal.connect() as conn:
            with conn:
                conn.execute("INSERT OR IGNORE INTO known_calendars(owner, calendar) VALUES (?, ?)", (owner, calendar))
    except Exception as exc:  # pragma: no cover
        record_journal_failure(exc)


def journal_sync(scopes: Iterable[tuple[str, str]] | None, source: str) -> None:
    try:
        journal.sync(scopes, source)
    except Exception as exc:  # pragma: no cover - the journal must never block a write
        record_journal_failure(exc)


journal_failures: dict[str, Any] = {"count": 0, "last_at": None, "last_error": None}


def record_journal_failure(exc: Exception) -> None:
    journal_failures.update(count=journal_failures["count"] + 1, last_at=utc_now_iso(), last_error=exc.__class__.__name__)
    print(f"[journal] sync failed: {exc.__class__.__name__}", flush=True)


def encode_token(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def decode_token(token: str, name: str) -> dict[str, Any]:
    try:
        raw = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
        payload = json.loads(raw)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Malformed {name}") from exc
    if not isinstance(payload, dict) or payload.get("v") != 1:
        raise HTTPException(status_code=400, detail=f"Malformed {name}")
    return payload


def encode_change_token(journal_id: str, seq: int) -> str:
    return encode_token({"v": 1, "j": journal_id, "s": seq})


def decode_change_token(token: str | None, journal_id: str, name: str = "token") -> int:
    if not token:
        return 0
    payload = decode_token(token, name)
    seq = payload.get("s")
    if not isinstance(seq, int) or seq < 0:
        raise HTTPException(status_code=400, detail=f"Malformed {name}")
    if payload.get("j") != journal_id:
        raise HTTPException(status_code=410, detail=f"{name} belongs to a different change journal; start a full resync")
    return seq


def change_entry(row: dict[str, Any]) -> dict[str, Any]:
    return {key: row[key] for key in ("seq", "owner", "calendar", "uid", "href", "type", "etag", "modified_at", "source")}


# ---------------------------------------------------------------------------
# Event listing
# ---------------------------------------------------------------------------


def parse_query_datetime(value: str | None, name: str) -> datetime | None:
    if value is None or not value.strip():
        return None
    text = value.strip()
    # An unencoded "+" in a query string arrives as a space.
    text = re.sub(r"^(\S+T[\d:.]+) (\d{2}:?\d{2})$", r"\1+\2", text)
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"{name} must be an ISO 8601 date-time") from exc
    if parsed.tzinfo is None:
        raise HTTPException(status_code=400, detail=f"{name} must include a timezone offset, e.g. Z or +01:00")
    return parsed.astimezone(timezone.utc)


def is_floating(value: Any) -> bool:
    return isinstance(value, datetime) and value.tzinfo is None


def ical_value_iso(value: Any) -> str | None:
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    return None


def canonical_rrule(component: Any) -> str | None:
    rules = component.get("RRULE")
    if rules is None:
        return None
    rule = rules[0] if isinstance(rules, list) else rules
    parts = [part for part in rule.to_ical().decode("utf-8").split(";") if part]
    freq = [part for part in parts if part.upper().startswith("FREQ=")]
    rest = sorted((part for part in parts if not part.upper().startswith("FREQ=")), key=lambda part: part.split("=", 1)[0])
    return ";".join(freq + rest)


def component_tzid(component: Any) -> str | None:
    prop = component.get("DTSTART")
    if prop is None:
        return None
    tzid = getattr(prop, "params", {}).get("TZID")
    if tzid:
        return str(tzid)
    value = getattr(prop, "dt", None)
    if isinstance(value, datetime) and value.tzinfo is not None:
        return getattr(value.tzinfo, "key", None) or value.tzname()
    return None


def component_text(component: Any, name: str) -> str | None:
    value = component.get(name)
    if value is None:
        return None
    if isinstance(value, list):
        value = value[0]
    return str(value)


def component_matches(component: Any, needle: str) -> bool:
    for name in ("SUMMARY", "LOCATION", "DESCRIPTION"):
        text = component_text(component, name)
        if text and needle in text.casefold():
            return True
    return False


def epoch_microseconds(value: datetime | None) -> int:
    if value is None:
        return -(2**62)
    return (value - datetime(1970, 1, 1, tzinfo=timezone.utc)) // timedelta(microseconds=1)


def event_summary(
    item: StoredItem,
    component: Any,
    bounds: Bounds,
    *,
    owner: str,
    calendar: str,
    uid: str,
    rrule: str | None,
    is_recurring: bool,
    recurrence_id: str | None,
    is_override: bool,
) -> dict[str, Any]:
    status = component_text(component, "STATUS")
    return {
        "owner": owner,
        "calendar": calendar,
        "uid": uid,
        "href": item.href,
        "summary": component_text(component, "SUMMARY"),
        "location": component_text(component, "LOCATION"),
        "status": status.upper() if status else None,
        "dtstart": ical_value_iso(bounds.start),
        "dtend": ical_value_iso(bounds.end),
        "start_utc": bounds.start_utc.isoformat() if bounds.start_utc else None,
        "end_utc": bounds.end_utc.isoformat() if bounds.end_utc else None,
        "all_day": bounds.all_day,
        "floating": is_floating(bounds.start),
        "tzid": component_tzid(component),
        "rrule": rrule,
        "is_recurring": is_recurring,
        "recurrence_id": recurrence_id,
        "is_override": is_override,
        "etag": item.etag,
        "last_modified": item.last_modified.isoformat(),
        "attachment_count": len(attach_values(component)),
    }


def collect_event_entries(
    scopes: list[tuple[str, str]],
    *,
    range_from: datetime | None,
    range_to: datetime | None,
    expand: bool,
    query: str | None,
    tz: Any,
    uid_filter: str | None = None,
) -> tuple[list[tuple[tuple[Any, ...], dict[str, Any]]], list[dict[str, str]]]:
    entries: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    invalid: list[dict[str, str]] = []
    budget = [MAX_EXPANDED_INSTANCES]
    needle = query.casefold() if query else None
    windowed = range_from is not None or range_to is not None
    paths = [(owner, calendar, path) for owner, calendar in scopes for path in iter_collection_files(owner, calendar)]
    for owner, calendar, path in paths:
        item = read_stored_item(path)
        if item is None:
            continue
        if item.calendar is None:
            invalid.append({"owner": owner, "calendar": calendar, "href": item.href, "error": item.error or "Invalid iCalendar data"})
            continue
        if uid_filter is not None and item.uid != uid_filter:
            continue
        events = list(item.calendar.walk("VEVENT"))
        if not events:
            continue
        master = master_event(item.calendar)
        uid = str(master.get("UID", "")).strip() or Path(item.href).stem
        recurring = is_recurring_calendar(item.calendar)
        rrule = canonical_rrule(master)
        try:
            if expand and (recurring or len(events) > 1):
                overrides = {
                    epoch_microseconds(to_utc(decoded_or_none(event, "RECURRENCE-ID"), tz))
                    for event in events
                    if event.get("RECURRENCE-ID") is not None
                }
                for occurrence, bounds in iter_occurrences(item.calendar, range_from, range_to, tz, budget):
                    if needle and not component_matches(occurrence, needle):
                        continue
                    recurrence_value = decoded_or_none(occurrence, "RECURRENCE-ID")
                    recurrence_utc = to_utc(recurrence_value, tz)
                    summary = event_summary(
                        item,
                        occurrence,
                        bounds,
                        owner=owner,
                        calendar=calendar,
                        uid=uid,
                        rrule=rrule,
                        is_recurring=recurring,
                        recurrence_id=ical_value_iso(recurrence_value),
                        is_override=epoch_microseconds(recurrence_utc) in overrides,
                    )
                    key = (epoch_microseconds(bounds.start_utc), uid, epoch_microseconds(recurrence_utc), owner, calendar, item.href)
                    entries.append((key, summary))
                continue
            if needle and not any(component_matches(event, needle) for event in events):
                continue
            bounds = component_bounds(master, tz)
            if windowed:
                if recurring or len(events) > 1:
                    if not series_overlaps(item.calendar, range_from, range_to, tz, budget):
                        continue
                elif not overlaps(bounds, range_from, range_to):
                    continue
            recurrence_value = decoded_or_none(master, "RECURRENCE-ID")
            summary = event_summary(
                item,
                master,
                bounds,
                owner=owner,
                calendar=calendar,
                uid=uid,
                rrule=rrule,
                is_recurring=recurring,
                recurrence_id=ical_value_iso(recurrence_value),
                is_override=recurrence_value is not None,
            )
            key = (epoch_microseconds(bounds.start_utc), uid, epoch_microseconds(None), owner, calendar, item.href)
            entries.append((key, summary))
        except HTTPException:
            raise
        except Exception as exc:
            invalid.append({"owner": owner, "calendar": calendar, "href": item.href, "error": f"Recurrence expansion failed: {exc}"[:300]})
    entries.sort(key=lambda entry: entry[0])
    return entries, invalid


# ---------------------------------------------------------------------------
# Attachments
# ---------------------------------------------------------------------------


def load_attachment_index() -> list[dict[str, Any]]:
    if not ATTACHMENT_INDEX_FILE.exists():
        return []
    return json.loads(ATTACHMENT_INDEX_FILE.read_text(encoding="utf-8"))


def save_attachment_index(records: list[dict[str, Any]]) -> None:
    atomic_write_text(
        ATTACHMENT_INDEX_FILE,
        json.dumps(records, indent=2, sort_keys=True) + "\n",
    )


def public_base_url(request: Request) -> str:
    configured = public_base_url_from_env()
    if configured:
        return configured
    return str(request.base_url).rstrip("/")


def attachment_static_path(owner: str, calendar: str, uid: str, stored_name: str) -> str:
    parts = [quote(part, safe="") for part in (owner, calendar, uid, stored_name)]
    return "/attachments/" + "/".join(parts)


def attachment_file(record: dict[str, Any]) -> Path | None:
    path = (ATTACHMENTS_DIR / str(record.get("relative_path", ""))).resolve()
    if not path.is_relative_to(ATTACHMENTS_DIR.resolve()) or path == ATTACHMENTS_DIR.resolve():
        return None
    return path


def event_attachment_records(owner: str, calendar: str, uid: str) -> list[dict[str, Any]]:
    return [
        record
        for record in load_attachment_index()
        if record.get("owner") == owner and record.get("calendar") == calendar and record.get("uid") == uid
    ]


def list_event_attachments(owner: str, calendar: str, uid: str) -> dict[str, Any]:
    found = read_event(owner, calendar, uid)
    if found is None:
        raise ApiError(404, "event_not_found", "Event not found")
    _path, data, _stat = found
    try:
        parsed = Calendar.from_ical(data)
        attach_items = [item for event in parsed.walk("VEVENT") for item in attach_values(event)]
    except Exception:
        attach_items = []
    referenced = {str(item) for item in attach_items}
    attachments: list[dict[str, Any]] = []
    managed_uris: set[str] = set()
    for record in event_attachment_records(owner, calendar, uid):
        path = attachment_file(record)
        present = bool(path and path.is_file())
        managed_uris.add(str(record.get("uri", "")))
        attachments.append(
            {
                "id": record.get("id"),
                "filename": record.get("filename"),
                "content_type": record.get("content_type"),
                "size": path.stat().st_size if present and path else None,
                "created_at": record.get("created_at"),
                "uri": record.get("uri"),
                "managed": True,
                "inline": False,
                "in_event": str(record.get("uri", "")) in referenced,
                "file_present": present,
            }
        )
    for item in attach_items:
        params = getattr(item, "params", {}) or {}
        inline = str(params.get("VALUE", "")).upper() == "BINARY" or str(params.get("ENCODING", "")).upper() == "BASE64"
        if not inline and str(item) in managed_uris:
            continue
        size: int | None = None
        if inline:
            try:
                size = len(base64.b64decode(str(item), validate=False))
            except Exception:
                size = None
        attachments.append(
            {
                "id": None,
                "filename": params.get("FILENAME") or params.get("X-FILENAME"),
                "content_type": params.get("FMTTYPE"),
                "size": size,
                "created_at": None,
                "uri": None if inline else str(item),
                "managed": False,
                "inline": inline,
                "in_event": True,
                "file_present": None,
            }
        )
    return {"owner": owner, "calendar": calendar, "uid": uid, "etag": compute_etag(data), "attachments": attachments}


def find_attachment_record(owner: str, calendar: str, uid: str, attachment_id: str) -> dict[str, Any]:
    for record in event_attachment_records(owner, calendar, uid):
        if record.get("id") == attachment_id:
            return record
    raise ApiError(404, "attachment_not_found", "Attachment not found", hint="GET .../{uid}/attachments lists attachment ids.")


def delete_event_attachment(owner: str, calendar: str, uid: str, attachment_id: str, if_match: str | None) -> str:
    """Remove a managed attachment and its ATTACH reference. Returns the new event ETag."""
    with storage_lock():
        found = read_event(owner, calendar, uid)
        if found is None:
            raise ApiError(404, "event_not_found", "Event not found")
        path, data, _stat = found
        check_write_preconditions(compute_etag(data), if_match, None)
        record = find_attachment_record(owner, calendar, uid, attachment_id)
        updated = remove_attachment_uris_from_ics(data, {str(record.get("uri", ""))})
        if updated is not None:
            # commit_writes() reconciles the index and removes the now unreferenced file.
            commit_writes([PlannedWrite(owner, calendar, uid, path, updated)], "attachment")
            data = updated
        records = load_attachment_index()
        remaining = [item for item in records if item.get("id") != attachment_id]
        if len(remaining) != len(records):
            target = attachment_file(record)
            if target:
                delete_file_quietly(target)
                delete_empty_parents(target)
            save_attachment_index(remaining)
    return compute_etag(data)


async def store_uploaded_attachment(
    request: Request,
    owner: str,
    calendar_name: str,
    uid: str,
    upload: UploadFile,
) -> tuple[dict[str, Any], str]:
    """Store an upload and reference it from the event. Returns (record, new event ETag)."""
    validate_segment_for_startup(owner, "owner")
    validate_segment_for_startup(calendar_name, "calendar")
    validate_segment_for_startup(uid, "uid")
    load_event(owner, calendar_name, uid)

    original_name = safe_filename(upload.filename or "attachment.bin")
    attachment_id = secrets.token_urlsafe(18)
    stored_name = f"{attachment_id}-{original_name}"
    relative_path = Path(owner) / calendar_name / uid / stored_name
    target = ATTACHMENTS_DIR / relative_path
    target.parent.mkdir(parents=True, exist_ok=True)

    max_attachment_bytes = parse_positive_int_env("MAX_ATTACHMENT_BYTES", DEFAULT_MAX_ATTACHMENT_BYTES)
    written = 0
    with target.open("wb") as handle:
        while True:
            chunk = await upload.read(1024 * 1024)
            if not chunk:
                break
            written += len(chunk)
            if written > max_attachment_bytes:
                handle.close()
                delete_file_quietly(target)
                raise HTTPException(
                    status_code=413,
                    detail=f"Attachment too large. Limit is {max_attachment_bytes} bytes.",
                )
            handle.write(chunk)

    static_path = attachment_static_path(owner, calendar_name, uid, stored_name)
    public_uri = f"{public_base_url(request)}{static_path}"
    now = datetime.now(timezone.utc).isoformat()
    content_type = safe_content_type(upload.content_type)
    try:
        record, etag = await run_in_threadpool(
            reference_uploaded_attachment,
            owner, calendar_name, uid, attachment_id, original_name, content_type, relative_path, public_uri, now,
        )
    except BaseException:
        delete_file_quietly(target)
        delete_empty_parents(target)
        raise
    return record, etag


def reference_uploaded_attachment(
    owner: str,
    calendar_name: str,
    uid: str,
    attachment_id: str,
    original_name: str,
    content_type: str,
    relative_path: Path,
    public_uri: str,
    now: str,
) -> tuple[dict[str, Any], str]:
    """Add the ATTACH property and index record for a stored upload (blocking; holds the storage lock)."""
    with storage_lock():
        found = read_event(owner, calendar_name, uid)
        if found is None:
            raise ApiError(404, "event_not_found", "Event not found")
        updated = add_attachment_to_ics(found[1], public_uri, content_type, original_name)
        commit_writes([PlannedWrite(owner, calendar_name, uid, found[0], updated)], "attachment")
        event_end = event_end_from_ics(updated)
        records = load_attachment_index()
        record = {
            "id": attachment_id,
            "owner": owner,
            "calendar": calendar_name,
            "uid": uid,
            "filename": original_name,
            "content_type": content_type,
            "relative_path": relative_path.as_posix(),
            "uri": public_uri,
            "created_at": now,
            "event_end": event_end.isoformat() if event_end else None,
        }
        records.append(record)
        save_attachment_index(records)
    return record, compute_etag(updated)


def delete_file_quietly(path: Path) -> None:
    try:
        path.unlink()
    except FileNotFoundError:
        pass


def delete_empty_parents(path: Path) -> None:
    current = path.parent
    while current != ATTACHMENTS_DIR and ATTACHMENTS_DIR in current.parents:
        try:
            current.rmdir()
        except OSError:
            return
        current = current.parent


def delete_managed_attachments(owner: str, calendar: str, uid: str) -> None:
    records = load_attachment_index()
    kept: list[dict[str, Any]] = []
    for record in records:
        if record.get("owner") == owner and record.get("calendar") == calendar and record.get("uid") == uid:
            path = (ATTACHMENTS_DIR / str(record.get("relative_path", ""))).resolve()
            if path.is_relative_to(ATTACHMENTS_DIR):
                delete_file_quietly(path)
                delete_empty_parents(path)
        else:
            kept.append(record)
    save_attachment_index(kept)


def delete_managed_attachments_for_calendar(owner: str, calendar: str) -> int:
    records = load_attachment_index()
    kept: list[dict[str, Any]] = []
    deleted = 0
    for record in records:
        if record.get("owner") == owner and record.get("calendar") == calendar:
            path = attachment_file(record)
            if path:
                delete_file_quietly(path)
                delete_empty_parents(path)
            deleted += 1
        else:
            kept.append(record)
    save_attachment_index(kept)
    return deleted


def reconcile_managed_attachments(owner: str, calendar: str, uid: str, allowed_uris: set[str]) -> None:
    records = load_attachment_index()
    kept: list[dict[str, Any]] = []
    for record in records:
        is_target = (
            record.get("owner") == owner
            and record.get("calendar") == calendar
            and record.get("uid") == uid
        )
        if is_target and record.get("uri") not in allowed_uris:
            path = (ATTACHMENTS_DIR / str(record.get("relative_path", ""))).resolve()
            if path.is_relative_to(ATTACHMENTS_DIR):
                delete_file_quietly(path)
                delete_empty_parents(path)
            continue
        kept.append(record)
    save_attachment_index(kept)


def cleanup_attachments(ttl_days: int, dry_run: bool = False) -> dict[str, Any]:
    """Delete managed attachments whose event is over or that are older than the TTL.

    An attachment expires when the event (for a series: its last instance) has
    ended, when its event no longer exists, or when it is older than ttl_days.
    The file, its index record, and the ATTACH reference in the event are
    removed together. Running it again is a no-op until more attachments expire.
    """
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(days=ttl_days)
    with storage_lock():
        records = load_attachment_index()
        kept: list[dict[str, Any]] = []
        expired: list[tuple[dict[str, Any], str]] = []
        event_state: dict[tuple[str, str, str], tuple[Path | None, datetime | None]] = {}
        for record in records:
            owner = str(record.get("owner", ""))
            calendar_name = str(record.get("calendar", ""))
            uid = str(record.get("uid", ""))
            created_at = datetime.fromisoformat(str(record["created_at"]))
            if created_at.tzinfo is None:
                created_at = created_at.replace(tzinfo=timezone.utc)
            key = (owner, calendar_name, uid)
            if key not in event_state:
                segments_ok = all(SEGMENT_RE.fullmatch(part) for part in key)
                event_file = find_event_path(owner, calendar_name, uid) if segments_ok else None
                event_state[key] = (
                    event_file,
                    event_end_from_ics(event_file.read_bytes()) if event_file else None,
                )
            event_file, event_end = event_state[key]
            if event_file is None:
                reason = "event_missing"
            elif event_end is not None and event_end <= now:
                reason = "event_ended"
            elif created_at <= cutoff:
                reason = "ttl_expired"
            else:
                reason = ""
            if reason:
                expired.append((record, reason))
            else:
                if event_end:
                    record["event_end"] = event_end.isoformat()
                kept.append(record)
        if dry_run:
            return {
                "dry_run": True,
                "deleted": len(expired),
                "remaining": len(kept),
                "attachments": [
                    {
                        "id": record.get("id"),
                        "owner": record.get("owner"),
                        "calendar": record.get("calendar"),
                        "uid": record.get("uid"),
                        "filename": record.get("filename"),
                        "reason": reason,
                    }
                    for record, reason in expired
                ],
            }
        stale_by_event: dict[tuple[str, str, str], set[str]] = {}
        for record, _reason in expired:
            path = attachment_file(record)
            if path:
                delete_file_quietly(path)
                delete_empty_parents(path)
            key = (str(record.get("owner", "")), str(record.get("calendar", "")), str(record.get("uid", "")))
            stale_by_event.setdefault(key, set()).add(str(record.get("uri", "")))
        save_attachment_index(kept)
        writes: list[PlannedWrite] = []
        for (owner, calendar_name, uid), stale_uris in stale_by_event.items():
            event_file = event_state[(owner, calendar_name, uid)][0]
            if event_file is None or not event_file.exists():
                continue
            updated = remove_attachment_uris_from_ics(event_file.read_bytes(), stale_uris)
            if updated is not None:
                writes.append(PlannedWrite(owner, calendar_name, uid, event_file, updated))
        commit_writes(writes, "cleanup")
    return {"deleted": len(expired), "remaining": len(kept)}


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------

CONTENT_LINE_RE = re.compile(
    r'^[A-Za-z0-9-]+'
    r'(?:;[A-Za-z0-9-]+=(?:"[^"]*"|[^";:,]*)(?:,(?:"[^"]*"|[^";:,]*))*)*'
    r':'
)


VALIDATION_MAX_INSTANCES = 200_000


def series_instances_among(rule_set: Any, candidates: list[Any]) -> tuple[set[Any], bool]:
    """Which candidates are instances of the series, in one bounded pass.

    Returns (matched, complete); complete is False when the pass stopped at
    VALIDATION_MAX_INSTANCES before reaching the latest candidate.
    """
    remaining = set(candidates)
    matched: set[Any] = set()
    if not remaining:
        return matched, True
    latest = max(remaining)
    for count, occurrence in enumerate(rule_set):
        if count >= VALIDATION_MAX_INSTANCES:
            return matched, False
        if occurrence in remaining:
            matched.add(occurrence)
            remaining.discard(occurrence)
        if not remaining or occurrence > latest:
            break
    return matched, True


def unfold_content_lines(raw_lines: list[str]) -> list[tuple[int, str]]:
    logical: list[tuple[int, str]] = []
    for number, line in enumerate(raw_lines, start=1):
        if line[:1] in (" ", "\t") and logical:
            logical[-1] = (logical[-1][0], logical[-1][1] + line[1:])
        else:
            logical.append((number, line))
    return logical


def as_naive_or_aware(value: Any, reference: Any) -> Any:
    """Bring a DATE/DATE-TIME into the shape dateutil expects for `reference`."""
    if not isinstance(value, datetime):
        value = datetime.combine(value, datetime_time.min)
    if isinstance(reference, datetime) and reference.tzinfo is not None and value.tzinfo is None:
        value = value.replace(tzinfo=reference.tzinfo)
    return value


def is_iana_timezone(tzid: str) -> bool:
    try:
        ZoneInfo(tzid)
    except (ZoneInfoNotFoundError, ValueError):
        return False
    return True


def tzid_references(component: Any) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    for sub in component.walk():
        for name, value in sub.items():
            for item in value if isinstance(value, list) else [value]:
                tzid = (getattr(item, "params", None) or {}).get("TZID")
                if tzid:
                    found.append((name, str(tzid)))
    return found


def validate_ics(data: bytes, expected_uid: str | None = None) -> dict[str, Any]:
    errors: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []

    def error(code: str, message: str, line: int | None = None) -> None:
        errors.append({"code": code, "message": message, "line": line})

    def warning(code: str, message: str, line: int | None = None) -> None:
        warnings.append({"code": code, "message": message, "line": line})

    def result(uid: str | None = None) -> dict[str, Any]:
        return {"valid": not errors, "uid": uid, "errors": errors, "warnings": warnings}

    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        error("encoding", f"ICS must be UTF-8 ({exc.reason} at byte {exc.start})")
        return result()
    if text.startswith("﻿"):
        warning("byte_order_mark", "ICS starts with a byte order mark")
        text = text[1:]
    raw_lines = re.split(r"\r\n|\n|\r", text)
    if re.search(r"(?<!\r)\n|\r(?!\n)", text):
        warning("line_endings", "Lines should end with CRLF")
    long_lines = sum(1 for line in raw_lines if len(line.encode("utf-8")) > 75)
    if long_lines:
        warning("line_length", f"{long_lines} line(s) exceed 75 octets and should be folded")

    stack: list[tuple[str, int]] = []
    seen_root = False
    for number, line in unfold_content_lines(raw_lines):
        if not line.strip():
            continue
        if not CONTENT_LINE_RE.match(line):
            error("malformed_line", f"Not a valid content line: {line[:60]!r}", number)
            continue
        name, value = line.split(":", 1)
        name = name.split(";", 1)[0].upper()
        if name == "BEGIN":
            component = value.strip().upper()
            if not stack and (seen_root or component != "VCALENDAR"):
                error("structure", "The ICS must contain exactly one top-level VCALENDAR", number)
            seen_root = True
            stack.append((component, number))
        elif name == "END":
            component = value.strip().upper()
            if not stack or stack[-1][0] != component:
                opened = stack[-1][0] if stack else "nothing"
                error("unbalanced_component", f"END:{component} does not close {opened}", number)
            else:
                stack.pop()
        elif not stack:
            error("structure", f"{name} appears outside of any component", number)
    for component, number in stack:
        error("unbalanced_component", f"BEGIN:{component} is never closed", number)
    if not seen_root:
        error("structure", "The ICS must start with BEGIN:VCALENDAR")

    try:
        calendar = Calendar.from_ical(text)
    except Exception as exc:
        error("parse_error", f"Invalid iCalendar data: {exc}")
        return result()
    for problem in property_parse_errors(calendar):
        error("invalid_property", problem)
    degenerate = degenerate_rrule_errors(calendar)
    for problem in degenerate:
        error("invalid_rrule", problem)
    if "VERSION" not in calendar:
        warning("missing_version", "VCALENDAR has no VERSION")
    if "PRODID" not in calendar:
        warning("missing_prodid", "VCALENDAR has no PRODID")
    if "METHOD" in calendar:
        warning("method_present", "CalDAV resources must not contain METHOD (RFC 4791 section 4.1)")

    events = list(calendar.walk("VEVENT"))
    if not events:
        error("missing_vevent", "ICS must contain a VEVENT")
        return result()
    for other in calendar.subcomponents:
        if other.name in ("VTODO", "VJOURNAL"):
            error("mixed_components", f"{other.name} cannot be stored together with a VEVENT")
    uids = {str(event.get("UID", "")).strip() for event in events} - {""}
    uid = next(iter(uids)) if len(uids) == 1 else None
    if len(uids) > 1:
        error("multiple_uids", "All VEVENTs in one resource must share a UID")
    masters = [event for event in events if event.get("RECURRENCE-ID") is None]
    if len(masters) > 1:
        error("multiple_masters", "Only one VEVENT may omit RECURRENCE-ID")
    recurrence_ids = [event["RECURRENCE-ID"].to_ical() for event in events if event.get("RECURRENCE-ID") is not None]
    if len(set(recurrence_ids)) != len(recurrence_ids):
        error("duplicate_recurrence_id", "RECURRENCE-ID values must be unique")
    if uid and not SEGMENT_RE.fullmatch(uid):
        error("uid_not_addressable", f"UID must match {SEGMENT_RE.pattern} to be stored through the management API")
    if expected_uid is not None and uid != expected_uid:
        error("uid_mismatch", f"VEVENT UID {uid!r} does not match expected uid {expected_uid!r}")

    defined_tzids = {str(tz.get("TZID")) for tz in calendar.walk("VTIMEZONE")}
    warned_tzids: set[str] = set()
    tz = default_timezone()
    master_rule = None
    for event in events:
        rid = decoded_or_none(event, "RECURRENCE-ID")
        label = "VEVENT" + (f" (RECURRENCE-ID {ical_value_iso(rid)})" if rid is not None else "")
        if not str(event.get("UID", "")).strip():
            error("missing_uid", f"{label} has no UID")
        if event.get("DTSTAMP") is None:
            error("missing_dtstamp", f"{label} has no DTSTAMP")
        for prop, tzid in tzid_references(event):
            if tzid in defined_tzids:
                continue
            if is_iana_timezone(tzid):
                # RFC 5545 asks for a VTIMEZONE, but IANA names resolve everywhere
                # (this server, Radicale, Apple Calendar, DAVx5); PUT accepts them.
                if tzid not in warned_tzids:
                    warned_tzids.add(tzid)
                    warning(
                        "vtimezone_not_embedded",
                        f"TZID {tzid!r} has no VTIMEZONE; it is resolved as the IANA zone of that name",
                    )
            else:
                error(
                    "unresolvable_tzid",
                    f"{label} {prop} references TZID {tzid!r}, which no VTIMEZONE defines and is not an IANA time zone",
                )
        dtstart = decoded_or_none(event, "DTSTART")
        if not isinstance(dtstart, date):
            error("missing_dtstart", f"{label} has no valid DTSTART")
            continue
        dtend = decoded_or_none(event, "DTEND")
        if event.get("DTEND") is not None and event.get("DURATION") is not None:
            error("dtend_and_duration", f"{label} must not contain both DTEND and DURATION")
        if isinstance(dtend, date):
            if isinstance(dtend, datetime) != isinstance(dtstart, datetime):
                error("dtend_type_mismatch", f"{label} DTEND and DTSTART must both be DATE or both be DATE-TIME")
            else:
                start_utc, end_utc = to_utc(dtstart, tz), to_utc(dtend, tz)
                if start_utc and end_utc and end_utc < start_utc:
                    error("dtend_before_dtstart", f"{label} DTEND is before DTSTART")
                elif start_utc == end_utc:
                    warning("zero_duration", f"{label} DTEND equals DTSTART")

        rules = event.get("RRULE")
        rules = [] if rules is None else rules if isinstance(rules, list) else [rules]
        if len(rules) > 1:
            warning("multiple_rrule", f"{label} has more than one RRULE")
        rule_set = None
        for rule in rules:
            raw_rule = rule.to_ical().decode("utf-8")
            if "COUNT" in rule and "UNTIL" in rule:
                error("invalid_rrule", f"{label} RRULE must not contain both COUNT and UNTIL")
            for until in rule.get("UNTIL", []):
                if isinstance(until, datetime) != isinstance(dtstart, datetime):
                    error("invalid_rrule", f"{label} RRULE UNTIL must have the same value type (DATE or DATE-TIME) as DTSTART")
            if degenerate:
                continue  # already reported; expanding it would never terminate
            try:
                rule_set = dateutil_rrule.rrulestr(raw_rule, dtstart=as_naive_or_aware(dtstart, dtstart), forceset=True)
                if next(iter(rule_set), None) is None:
                    warning("rrule_no_occurrences", f"{label} RRULE produces no occurrences")
            except Exception as exc:
                error("invalid_rrule", f"{label} RRULE cannot be parsed: {exc}")
                rule_set = None
        if event.get("RECURRENCE-ID") is None:
            master_rule = rule_set

        rdates: set[Any] = set()
        for rdate in event.get("RDATE") if isinstance(event.get("RDATE"), list) else [event.get("RDATE")]:
            if rdate is not None:
                rdates.update(as_naive_or_aware(item.dt, dtstart) for item in rdate.dts if isinstance(item.dt, date))
        exdates_props = event.get("EXDATE")
        exdates = [
            item.dt
            for prop in (exdates_props if isinstance(exdates_props, list) else [exdates_props])
            if prop is not None
            for item in prop.dts
        ]
        if exdates and not rules and not rdates:
            warning("exdate_without_recurrence", f"{label} has EXDATE but no RRULE or RDATE")
        candidates: dict[Any, Any] = {}
        for value in exdates:
            if not isinstance(value, date):
                continue
            if isinstance(value, datetime) != isinstance(dtstart, datetime):
                error(
                    "exdate_type_mismatch",
                    f"{label} EXDATE {ical_value_iso(value)} is a {'DATE-TIME' if isinstance(value, datetime) else 'DATE'} "
                    f"but DTSTART is a {'DATE-TIME' if isinstance(dtstart, datetime) else 'DATE'}",
                )
                continue
            candidate = as_naive_or_aware(value, dtstart)
            if isinstance(candidate, datetime) and isinstance(dtstart, datetime) and (candidate.tzinfo is None) != (dtstart.tzinfo is None):
                error("exdate_not_in_recurrence", f"{label} EXDATE {ical_value_iso(value)} mixes floating and zoned time with DTSTART")
                continue
            if candidate not in rdates:
                candidates[candidate] = value
        if rule_set is not None and candidates:
            matched, complete = series_instances_among(rule_set, list(candidates))
            for candidate, value in candidates.items():
                if candidate in matched:
                    continue
                if complete:
                    error(
                        "exdate_not_in_recurrence",
                        f"{label} EXDATE {ical_value_iso(value)} does not match any occurrence; check its time and TZID against DTSTART",
                    )
                else:
                    warning("exdate_not_checked", f"{label} EXDATE {ical_value_iso(value)} is too far into the series to check")

    if master_rule is not None and masters:
        master_start = decoded_or_none(masters[0], "DTSTART")
        overrides = {}
        for event in events:
            rid = decoded_or_none(event, "RECURRENCE-ID")
            if isinstance(rid, date) and isinstance(master_start, date):
                candidate = as_naive_or_aware(rid, master_start)
                if not (isinstance(candidate, datetime) and isinstance(master_start, datetime)
                        and (candidate.tzinfo is None) != (master_start.tzinfo is None)):
                    overrides[candidate] = rid
        matched, complete = series_instances_among(master_rule, list(overrides))
        for candidate, rid in overrides.items():
            if complete and candidate not in matched:
                warning("recurrence_id_not_in_series", f"RECURRENCE-ID {ical_value_iso(rid)} does not match an occurrence of the series")

    if not errors:
        load_error = caldav_load_error(text.encode("utf-8"))
        if load_error:
            error("caldav_incompatible", f"CalDAV clients could not load this event: {load_error}")
    return result(uid)


# ---------------------------------------------------------------------------
# Batch and import
# ---------------------------------------------------------------------------


@dataclass
class BatchOp:
    op: str
    owner: str
    calendar: str
    uid: str
    ics: bytes | None = None
    if_match: str | None = None
    if_none_match: str | None = None
    skip_existing: bool = False


def execute_batch(ops: list[BatchOp], *, dry_run: bool, source: str, max_ics_bytes: int) -> tuple[int, dict[str, Any]]:
    """Validate, check preconditions, then apply every operation or none of them."""
    results: list[dict[str, Any]] = []
    prepared: list[bytes | None] = []
    failed_index: int | None = None

    def fail(index: int, exc: HTTPException) -> None:
        nonlocal failed_index
        results[index].update(status=exc.status_code, outcome="failed", error=str(exc.detail), error_code=error_payload(exc)["code"])
        if failed_index is None:
            failed_index = index

    for index, op in enumerate(ops):
        results.append(
            {"index": index, "op": op.op, "owner": op.owner, "calendar": op.calendar, "uid": op.uid,
             "status": None, "outcome": "not_applied"}
        )
        prepared.append(None)
        try:
            validate_segment(op.owner, "owner")
            validate_segment(op.calendar, "calendar")
            validate_segment(op.uid, "uid")
            if op.op == "put":
                if not op.ics:
                    raise HTTPException(status_code=400, detail="put operations require ics")
                if len(op.ics) > max_ics_bytes:
                    raise HTTPException(status_code=413, detail=f"ICS too large. Limit is {max_ics_bytes} bytes.")
                prepared[index] = prepare_event_body(op.ics, op.uid)
            elif op.ics is not None:
                raise HTTPException(status_code=400, detail="delete operations must not include ics")
        except HTTPException as exc:
            fail(index, exc)

    if failed_index is None:
        with storage_lock():
            state: dict[tuple[str, str, str], dict[str, Any]] = {}
            for index, op in enumerate(ops):
                key = (op.owner, op.calendar, op.uid)
                if key not in state:
                    found = read_event(*key)
                    current = found[1] if found else None
                    state[key] = {
                        "path": found[0] if found else event_path(*key),
                        "original": current,
                        "data": current,
                    }
                entry = state[key]
                current_etag = compute_etag(entry["data"]) if entry["data"] is not None else None
                if op.skip_existing and entry["data"] is not None:
                    results[index].update(status=200, outcome="skipped", etag=current_etag, created=False)
                    continue
                try:
                    check_write_preconditions(current_etag, op.if_match, op.if_none_match)
                except HTTPException as exc:
                    fail(index, exc)
                    break
                outcome = "would_apply" if dry_run else "applied"
                if op.op == "put":
                    new_data = prepared[index]
                    results[index].update(
                        status=200 if entry["data"] is not None else 201,
                        outcome=outcome,
                        etag=compute_etag(new_data),
                        created=entry["data"] is None,
                    )
                    entry["data"] = new_data
                else:
                    results[index].update(status=200, outcome=outcome, deleted=entry["data"] is not None)
                    entry["data"] = None
            if failed_index is None and not dry_run:
                writes = [
                    PlannedWrite(*key, path=entry["path"], data=entry["data"])
                    for key, entry in state.items()
                    if entry["data"] != entry["original"]
                ]
                try:
                    commit_writes(writes, source)
                except HTTPException:
                    raise
                except Exception as exc:
                    print(f"[batch] write failed and was rolled back: {exc.__class__.__name__}", flush=True)
                    for result in results:
                        if result["outcome"] == "applied":
                            result.update(outcome="not_applied")
                    body = {
                        "atomic": True,
                        "applied": False,
                        "dry_run": dry_run,
                        "failed_index": None,
                        "results": results,
                        "error": "Storage write failed; all changes were rolled back",
                    }
                    return 500, body

    if failed_index is not None:
        for result in results:
            if result["outcome"] in {"applied", "would_apply", "skipped"}:
                result["outcome"] = "not_applied"
        status = int(results[failed_index]["status"] or 400)
        return status, {"atomic": True, "applied": False, "dry_run": dry_run, "failed_index": failed_index, "results": results}
    return 200, {"atomic": True, "applied": not dry_run, "dry_run": dry_run, "failed_index": None, "results": results}


def split_calendar_bundle(data: bytes) -> tuple[list[tuple[str, bytes]], list[dict[str, Any]]]:
    """Split a multi-event VCALENDAR into one resource per UID, with the VTIMEZONEs each needs."""
    try:
        bundle = Calendar.from_ical(data)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Invalid iCalendar data: {exc}") from exc
    timezones = {str(sub.get("TZID")): sub for sub in bundle.subcomponents if sub.name == "VTIMEZONE"}
    groups: dict[str, list[Any]] = {}
    skipped: list[dict[str, Any]] = []
    for sub in bundle.subcomponents:
        if sub.name == "VTIMEZONE":
            continue
        uid = str(sub.get("UID", "")).strip()
        if sub.name != "VEVENT":
            skipped.append({"component": sub.name, "uid": uid or None, "reason": "only VEVENT components are imported"})
            continue
        if not uid:
            raise HTTPException(status_code=400, detail="Every VEVENT in the bundle must have a UID")
        groups.setdefault(uid, []).append(sub)
    duplicated = sorted(
        uid for uid, components in groups.items()
        if sum(1 for component in components if component.get("RECURRENCE-ID") is None) > 1
    )
    if duplicated:
        raise ApiError(
            400,
            "duplicate_uids",
            f"{len(duplicated)} UID(s) appear as more than one event in the bundle",
            hint="A calendar can hold each UID once. Remove the extra copies, or restore a zip backup "
                 "(POST /api/restore), which keeps every file byte-for-byte.",
            details={"uids": duplicated[:50]},
        )
    resources: list[tuple[str, bytes]] = []
    for uid, components in groups.items():
        resource = Calendar()
        resource.add("VERSION", "2.0")
        resource.add("PRODID", str(bundle.get("PRODID") or "-//Pocket CalDAV//Import//EN"))
        if bundle.get("CALSCALE") is not None:
            resource.add("CALSCALE", bundle.get("CALSCALE"))
        tzids = {tzid for component in components for _prop, tzid in tzid_references(component)}
        for tzid in sorted(tzids):
            if tzid in timezones:
                resource.add_component(timezones[tzid])
        for component in components:
            resource.add_component(component)
        resources.append((uid, resource.to_ical()))
    return resources, skipped


# ---------------------------------------------------------------------------
# Export
# ---------------------------------------------------------------------------


def build_export_calendar(owner: str, calendar_name: str) -> tuple[bytes, int, list[str]]:
    """Bundle every resource of a calendar into one VCALENDAR. Returns (ics, event count, skipped hrefs)."""
    props = read_calendar_props(collection_path(owner, calendar_name))
    bundle = Calendar()
    bundle.add("VERSION", "2.0")
    bundle.add("PRODID", "-//Pocket CalDAV//Export//EN")
    bundle.add("X-WR-CALNAME", str(props.get("D:displayname") or calendar_name))
    timezones: dict[str, Any] = {}
    components: list[Any] = []
    uids: set[str] = set()
    skipped: list[str] = []
    for path in iter_collection_files(owner, calendar_name):
        item = read_stored_item(path)
        if item is None:
            continue
        if item.calendar is None:
            skipped.append(item.href)
            continue
        for sub in item.calendar.subcomponents:
            if sub.name == "VTIMEZONE":
                timezones.setdefault(str(sub.get("TZID")), sub)
            else:
                components.append(sub)
                if sub.name == "VEVENT":
                    uids.add(str(sub.get("UID", "")))
    for tzid in sorted(timezones):
        bundle.add_component(timezones[tzid])
    for component in components:
        bundle.add_component(component)
    return bundle.to_ical(), len(uids), skipped


EXPORT_FORMAT = "pocket-caldav-export"
EXPORT_TEMP_MAX_AGE_SECONDS = 3600


def export_temp_file(prefix: str) -> Path:
    """Temporary archive under DATA_DIR/exports; leftovers from interrupted downloads are swept."""
    EXPORTS_DIR.mkdir(parents=True, exist_ok=True)
    cutoff = datetime.now(timezone.utc).timestamp() - EXPORT_TEMP_MAX_AGE_SECONDS
    for stale in EXPORTS_DIR.glob("*.zip"):
        try:
            if stale.stat().st_mtime < cutoff:
                stale.unlink()
        except FileNotFoundError:
            pass
    fd, name = tempfile.mkstemp(prefix=prefix, suffix=".zip", dir=EXPORTS_DIR)
    os.close(fd)
    return Path(name)


def build_export_zip(owner: str | None, calendar_name: str | None, include_attachments: bool) -> tuple[Path, int]:
    """Write a byte-exact backup archive to a temporary file. Returns (path, calendar count).

    Event files, props and the attachment index are snapshotted under the storage
    lock; attachment files are immutable once stored, so they are read afterwards
    without blocking CalDAV clients.
    """
    with storage_lock():
        calendars = [
            item
            for item in list_calendars()
            if (owner is None or item["owner"] == owner) and (calendar_name is None or item["calendar"] == calendar_name)
        ]
        snapshot = []
        for info in calendars:
            directory = collection_path(info["owner"], info["calendar"])
            props_file = directory / ".Radicale.props"
            props = props_file.read_bytes() if props_file.is_file() else None
            events = []
            for path in iter_collection_files(info["owner"], info["calendar"]):
                item = read_stored_item(path)
                events.append((path.name, item.uid if item else None, path.read_bytes()))
            bundle, _count, _skipped = build_export_calendar(info["owner"], info["calendar"])
            snapshot.append((info, props, events, bundle))
        selected = {(info["owner"], info["calendar"]) for info in calendars}
        records = [record for record in load_attachment_index() if (record.get("owner"), record.get("calendar")) in selected]
    archive_path = export_temp_file("export-")
    manifest: dict[str, Any] = {
        "format": EXPORT_FORMAT,
        "version": 1,
        "created_at": utc_now_iso(),
        "calendars": [],
        "attachments": [],
    }
    try:
        with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for info, props, events, bundle in snapshot:
                base = f"calendars/{info['owner']}/{info['calendar']}"
                if props is not None:
                    archive.writestr(f"{base}/props.json", props)
                entries = []
                for href, uid, data in events:
                    archive.writestr(f"{base}/events/{href}", data)
                    entries.append(
                        {"href": href, "uid": uid, "etag": compute_etag(data), "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}
                    )
                archive.writestr(f"{base}/calendar.ics", bundle)
                manifest["calendars"].append({**info, "events": entries})
            for record in records:
                path = attachment_file(record)
                entry = {
                    key: record.get(key)
                    for key in ("id", "owner", "calendar", "uid", "filename", "content_type", "uri", "created_at", "relative_path")
                }
                entry["included"] = False
                if include_attachments and path is not None:
                    try:
                        data = path.read_bytes()
                    except FileNotFoundError:
                        data = None  # deleted since the snapshot
                    if data is not None:
                        archive_name = f"attachments/{record.get('relative_path')}"
                        archive.writestr(archive_name, data)
                        entry.update(included=True, path=archive_name, sha256=hashlib.sha256(data).hexdigest(), size=len(data))
                manifest["attachments"].append(entry)
            archive.writestr("manifest.json", json.dumps(manifest, indent=2, sort_keys=True))
    except BaseException:
        delete_file_quietly(archive_path)
        raise
    return archive_path, len(calendars)


def restore_error(message: str, **details: Any) -> ApiError:
    return ApiError(400, "invalid_backup", message, hint="Use an archive produced by GET /api/export?format=zip.", details=details or None)


def safe_archive_member(archive: zipfile.ZipFile, name: str, expected_sha256: str | None, expected_size: int | None, limit: int) -> bytes:
    try:
        info = archive.getinfo(name)
    except KeyError as exc:
        raise restore_error(f"Archive is missing {name}", member=name) from exc
    if info.file_size > limit or (expected_size is not None and info.file_size != expected_size):
        raise restore_error(f"{name} has an unexpected size", member=name)
    data = archive.read(info)
    if expected_sha256 is not None and hashlib.sha256(data).hexdigest() != expected_sha256:
        raise restore_error(f"{name} does not match its SHA-256 in manifest.json; the archive is corrupt", member=name)
    return data


def restore_backup(
    archive_path: Path,
    *,
    owner: str | None,
    calendar_name: str | None,
    replace: bool,
    dry_run: bool,
    max_member_bytes: int,
) -> dict[str, Any]:
    """Restore calendars (byte-exact) and attachments from a zip made by build_export_zip.

    Every file is verified against the manifest before anything is written. A
    calendar that already has events is only touched with replace=True, which
    makes it identical to the backup.
    """
    try:
        archive = zipfile.ZipFile(archive_path)
    except zipfile.BadZipFile as exc:
        raise restore_error("Body is not a zip archive") from exc
    with archive:
        try:
            manifest = json.loads(safe_archive_member(archive, "manifest.json", None, None, max_member_bytes))
        except (ValueError, UnicodeDecodeError) as exc:
            raise restore_error("manifest.json is not valid JSON") from exc
        if not isinstance(manifest, dict) or manifest.get("format") != EXPORT_FORMAT or manifest.get("version") != 1:
            raise restore_error("manifest.json is not a Pocket CalDAV export (format/version)")
        plans = []
        for entry in manifest.get("calendars", []):
            cal_owner, cal_name = str(entry.get("owner", "")), str(entry.get("calendar", ""))
            if (owner and cal_owner != owner) or (calendar_name and cal_name != calendar_name):
                continue
            if not SEGMENT_RE.fullmatch(cal_owner) or not SEGMENT_RE.fullmatch(cal_name):
                raise restore_error(f"Invalid calendar name {cal_owner!r}/{cal_name!r}")
            base = f"calendars/{cal_owner}/{cal_name}"
            props = None
            if f"{base}/props.json" in archive.namelist():
                props = safe_archive_member(archive, f"{base}/props.json", None, None, max_member_bytes)
                try:
                    if not isinstance(json.loads(props), dict):
                        raise ValueError
                except ValueError as exc:
                    raise restore_error(f"{base}/props.json is not a JSON object") from exc
            events = []
            for event in entry.get("events", []):
                href = str(event.get("href", ""))
                if not is_item_filename(href):
                    raise restore_error(f"Invalid event file name {href!r}")
                data = safe_archive_member(archive, f"{base}/events/{href}", event.get("sha256"), event.get("size"), max_member_bytes)
                events.append((href, str(event.get("uid") or Path(href).stem), data))
            plans.append((cal_owner, cal_name, props, events))
        if (owner or calendar_name) and not plans:
            raise ApiError(404, "calendar_not_in_backup", "The archive does not contain the requested calendar")
        attachment_plans = []
        selected = {(plan[0], plan[1]) for plan in plans}
        skipped_attachments = 0
        for entry in manifest.get("attachments", []):
            if (entry.get("owner"), entry.get("calendar")) not in selected:
                continue
            if not entry.get("included"):
                skipped_attachments += 1
                continue
            relative = Path(str(entry.get("relative_path") or ""))
            if len(relative.parts) != 4 or not all(SEGMENT_RE.fullmatch(part) or is_item_filename(part) for part in relative.parts) \
                    or ".." in relative.parts or relative.is_absolute() or not entry.get("id"):
                raise restore_error(f"Invalid attachment path {relative.as_posix()!r}")
            data = safe_archive_member(archive, f"attachments/{relative.as_posix()}", entry.get("sha256"), entry.get("size"), max_member_bytes)
            attachment_plans.append((entry, relative, data))

    result: dict[str, Any] = {"dry_run": dry_run, "replace": replace, "calendars": [], "attachments_restored": 0,
                              "attachments_not_in_archive": skipped_attachments}
    with storage_lock():
        for cal_owner, cal_name, _props, events in plans:
            existing = {path.name: path for path in iter_collection_files(cal_owner, cal_name)}
            if existing and not replace:
                raise ApiError(409, "calendar_not_empty", f"{cal_owner}/{cal_name} already has {len(existing)} event(s)",
                               hint="Restore into an empty or deleted calendar, or pass replace=true to make it identical to the backup.",
                               details={"owner": cal_owner, "calendar": cal_name, "event_count": len(existing)})
            backup_hrefs = {href for href, _uid, _data in events}
            result["calendars"].append({
                "owner": cal_owner,
                "calendar": cal_name,
                "events_written": sum(1 for href, _uid, data in events if href not in existing or existing[href].read_bytes() != data),
                "events_deleted": len(set(existing) - backup_hrefs),
                "events_in_backup": len(events),
            })
        if dry_run:
            result["attachments_restored"] = len(attachment_plans)
            return result
        index = load_attachment_index()
        known_ids = {record.get("id") for record in index}
        for entry, relative, data in attachment_plans:
            target = (ATTACHMENTS_DIR / relative).resolve()
            if not target.is_relative_to(ATTACHMENTS_DIR.resolve()):
                raise restore_error(f"Invalid attachment path {relative.as_posix()!r}")
            if not target.exists():
                atomic_write_bytes(target, data)
            if entry["id"] not in known_ids:
                index.append({
                    "id": entry["id"], "owner": entry.get("owner"), "calendar": entry.get("calendar"), "uid": entry.get("uid"),
                    "filename": entry.get("filename"), "content_type": entry.get("content_type"),
                    "relative_path": relative.as_posix(), "uri": entry.get("uri"), "created_at": entry.get("created_at") or utc_now_iso(),
                    "event_end": None,
                })
                known_ids.add(entry["id"])
            result["attachments_restored"] += 1
        save_attachment_index(index)
        for cal_owner, cal_name, props, events in plans:
            existing = {path.name: path for path in iter_collection_files(cal_owner, cal_name)}
            writes = [
                PlannedWrite(cal_owner, cal_name, uid, collection_path(cal_owner, cal_name) / href, data)
                for href, uid, data in events
            ]
            uids_by_href = {path.name: (read_stored_item(path).uid if read_stored_item(path) else None) for path in existing.values()}
            writes += [
                PlannedWrite(cal_owner, cal_name, uids_by_href.get(href) or Path(href).stem, path, None)
                for href, path in existing.items()
                if href not in {href for href, _uid, _data in events}
            ]
            ensure_calendar(cal_owner, cal_name)
            journal_mark_known(cal_owner, cal_name)
            commit_writes(writes, "restore")
            if props is not None:
                atomic_write_bytes(collection_path(cal_owner, cal_name) / ".Radicale.props", props)
    return result


def delete_calendar(owner: str, calendar: str, force: bool) -> dict[str, Any]:
    with storage_lock():
        directory = collection_path(owner, calendar)
        if not directory.is_dir():
            raise ApiError(404, "calendar_not_found", "Calendar not found", hint="GET /api/calendars lists existing calendars.")
        files = iter_collection_files(owner, calendar)
        if files and not force:
            raise ApiError(
                409,
                "calendar_not_empty",
                f"Calendar contains {len(files)} event(s); export it first, then retry with ?force=true",
                hint="GET /api/export?format=zip&owner=...&calendar=... first, then DELETE with force=true.",
                details={"event_count": len(files)},
            )
        journal_sync([(owner, calendar)], "external")
        attachments_deleted = delete_managed_attachments_for_calendar(owner, calendar)
        remove_tree_under(COLLECTION_ROOT_DIR, directory)
        with _stored_item_cache_lock:
            for path in files:
                _stored_item_cache.pop(str(path), None)
        journal_sync([(owner, calendar)], "calendar-delete")
    return {
        "deleted": True,
        "owner": owner,
        "calendar": calendar,
        "events_deleted": len(files),
        "attachments_deleted": attachments_deleted,
    }


# ---------------------------------------------------------------------------
# Structured errors
# ---------------------------------------------------------------------------


class ApiError(HTTPException):
    """HTTPException with a stable machine-readable code and a hint for the caller.

    The response keeps FastAPI's `detail` string and adds an `error` object.
    """

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        hint: str | None = None,
        details: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(status_code=status_code, detail=message, headers=headers)
        self.code = code
        self.hint = hint
        self.details = details


DEFAULT_ERROR_CODES = {
    400: "bad_request",
    401: "unauthorized",
    403: "forbidden",
    404: "not_found",
    405: "method_not_allowed",
    409: "conflict",
    410: "token_expired",
    412: "precondition_failed",
    413: "payload_too_large",
    422: "invalid_request",
    500: "internal_error",
}
DEFAULT_ERROR_HINTS = {
    401: "Send the management key in the X-API-Key header.",
    410: "Discard the token and start again without `since`/`cursor`, then rebuild local state from a full listing.",
    412: "Re-read the event (GET) to get its current ETag, re-apply your change to that version, and retry with If-Match set to the new ETag.",
    413: "Split the request: fewer operations per batch, or a smaller event/attachment.",
}


def error_payload(exc: HTTPException) -> dict[str, Any]:
    status = exc.status_code
    payload: dict[str, Any] = {
        "code": getattr(exc, "code", None) or DEFAULT_ERROR_CODES.get(status, f"http_{status}"),
        "message": exc.detail if isinstance(exc.detail, str) else json.dumps(exc.detail, default=str),
        "status": status,
        # 412 is safe to retry once the caller has refreshed its copy; 5xx may be transient.
        "retryable": status in {412, 429, 500, 502, 503, 504},
    }
    hint = getattr(exc, "hint", None) or DEFAULT_ERROR_HINTS.get(status)
    if hint:
        payload["hint"] = hint
    details = getattr(exc, "details", None)
    if details:
        payload["details"] = details
    if status == 412 and exc.headers and exc.headers.get("ETag"):
        payload.setdefault("details", {})["current_etag"] = exc.headers["ETag"]
    return payload


# ---------------------------------------------------------------------------
# JSON events: the agent-facing representation
# ---------------------------------------------------------------------------

ICAL_WEEKDAYS = ["MO", "TU", "WE", "TH", "FR", "SA", "SU"]
AGENT_PRODID = "-//Pocket CalDAV//Agent API//EN"


def zone_transitions(zone: ZoneInfo, year: int) -> list[tuple[datetime, timedelta, timedelta]]:
    transitions: list[tuple[datetime, timedelta, timedelta]] = []
    cursor = datetime(year, 1, 1, tzinfo=timezone.utc)
    end = datetime(year + 1, 1, 1, tzinfo=timezone.utc)
    previous = cursor.astimezone(zone).utcoffset()
    while cursor < end:
        following = cursor + timedelta(days=1)
        offset = following.astimezone(zone).utcoffset()
        if offset != previous:
            low, high = cursor, following
            while high - low > timedelta(minutes=1):
                middle = low + (high - low) / 2
                if middle.astimezone(zone).utcoffset() == previous:
                    low = middle
                else:
                    high = middle
            transitions.append((high, previous, offset))
            previous = offset
        cursor = following
    return transitions


def build_vtimezone(tzid: str, year: int) -> Any:
    """Compact VTIMEZONE (yearly RRULEs, like Apple Calendar writes) for the rules in force in `year`."""
    from icalendar import Timezone, TimezoneDaylight, TimezoneStandard

    zone = ZoneInfo(tzid)
    transitions = zone_transitions(zone, year)
    if len(transitions) not in (0, 2):
        return Timezone.from_tzid(tzid)  # irregular rules: let icalendar enumerate them
    vtimezone = Timezone()
    vtimezone.add("TZID", tzid)
    if not transitions:
        reference = datetime(year, 1, 1, tzinfo=timezone.utc).astimezone(zone)
        standard = TimezoneStandard()
        standard.add("DTSTART", datetime(1970, 1, 1))
        standard.add("TZOFFSETFROM", reference.utcoffset())
        standard.add("TZOFFSETTO", reference.utcoffset())
        standard.add("TZNAME", reference.tzname())
        vtimezone.add_component(standard)
        return vtimezone
    for instant, before, after in transitions:
        local = (instant + before).replace(tzinfo=None, second=0, microsecond=0)
        days_in_month = calendar_module.monthrange(local.year, local.month)[1]
        nth = -1 if local.day + 7 > days_in_month else (local.day - 1) // 7 + 1
        weekday = local.weekday()
        if nth > 0:
            first = date(1970, local.month, 1)
            first_day = first + timedelta(days=(weekday - first.weekday()) % 7 + 7 * (nth - 1))
        else:
            last = date(1970, local.month, calendar_module.monthrange(1970, local.month)[1])
            first_day = last - timedelta(days=(last.weekday() - weekday) % 7)
        after_local = instant.astimezone(zone)
        part = TimezoneDaylight() if after_local.dst() else TimezoneStandard()
        part.add("DTSTART", datetime.combine(first_day, local.time()))
        part.add("TZOFFSETFROM", before)
        part.add("TZOFFSETTO", after)
        part.add("TZNAME", after_local.tzname())
        part.add("RRULE", {"FREQ": "YEARLY", "BYMONTH": local.month, "BYDAY": f"{nth}{ICAL_WEEKDAYS[weekday]}"})
        vtimezone.add_component(part)
    return vtimezone


def add_missing_vtimezones(calendar: Calendar) -> None:
    """Add a VTIMEZONE for every IANA TZID the events reference but do not define."""
    defined = {str(sub.get("TZID")) for sub in calendar.subcomponents if sub.name == "VTIMEZONE"}
    events = [sub for sub in calendar.subcomponents if sub.name in CALENDAR_COMPONENTS]
    needed = sorted({tzid for event in events for _prop, tzid in tzid_references(event)} - defined)
    if not needed:
        return
    starts = [decoded_or_none(event, "DTSTART") for event in events]
    years = [value.year for value in starts if isinstance(value, date)]
    year = min(years) if years else datetime.now(timezone.utc).year
    position = next((index for index, sub in enumerate(calendar.subcomponents) if sub.name in CALENDAR_COMPONENTS), 0)
    for tzid in needed:
        try:
            vtimezone = build_vtimezone(tzid, max(year, 1971))
        except (ZoneInfoNotFoundError, ValueError):
            continue  # not an IANA name; validation reports it
        calendar.subcomponents.insert(position, vtimezone)
        position += 1


class AlarmSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")
    minutes_before: int = Field(..., ge=0, le=60 * 24 * 28, description="Minutes before the start.")
    description: str | None = Field(None, max_length=500)


class EventFields(BaseModel):
    """Writable event fields. In PATCH, omitted fields stay as they are and null removes a field."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    summary: str | None = Field(
        None,
        max_length=1000,
        validation_alias=AliasChoices("summary", "title"),
        examples=["Dentist"],
        description="Title. `title` is accepted as an alias.",
    )
    start: str | None = Field(
        None,
        examples=["2026-11-27T15:00:00", "2026-11-27"],
        description="ISO date (all-day event) or date-time. A date-time without offset is wall-clock time in `timezone`.",
    )
    end: str | None = Field(
        None,
        examples=["2026-11-27T16:00:00", "2026-11-28"],
        description="Exclusive end, same kind as `start`. A one-day all-day event on 2026-11-27 ends 2026-11-28.",
    )
    duration: str | None = Field(None, examples=["PT1H30M", "P2D"], description="ISO 8601 duration; alternative to `end`.")
    timezone: str | None = Field(
        None,
        examples=["Europe/Berlin"],
        description="IANA zone for `start`, `end`, `exdates` and RRULE UNTIL without offset. Defaults to the event's current zone, then DEFAULT_TIMEZONE.",
    )
    location: str | None = Field(None, max_length=2000)
    description: str | None = Field(None, max_length=50_000)
    url: str | None = Field(None, max_length=2000)
    status: Literal["CONFIRMED", "TENTATIVE", "CANCELLED"] | None = None
    busy: bool | None = Field(None, description="false marks the time as free (TRANSP:TRANSPARENT).")
    categories: list[str] | None = None
    rrule: str | None = Field(
        None,
        examples=["FREQ=WEEKLY;BYDAY=MO;UNTIL=2027-06-30"],
        description="RFC 5545 recurrence rule. UNTIL may be a date or local date-time; it is converted to the form RFC 5545 requires.",
    )
    exdates: list[str] | None = Field(None, description="Excluded instance starts (replaces the list). Same kind and zone as `start`.")
    add_exdates: list[str] | None = Field(None, description="PATCH only: instance starts to exclude in addition to the existing ones.")
    alarms: list[AlarmSpec] | None = Field(None, description="Replaces all reminders.")


class EventCreate(EventFields):
    uid: str | None = Field(None, description=f"Optional UID matching {SEGMENT_RE.pattern}; a UUID is generated when omitted.")
    on_duplicate: Literal["error", "return_existing", "allow"] = Field(
        "error",
        description="What to do when the calendar already has an event with the same title and start: "
        "`error` (409 with the duplicates), `return_existing` (200 with the first duplicate), or `allow`.",
    )


class EventPatch(EventFields):
    pass


def invalid_field(field: str, message: str, hint: str | None = None) -> ApiError:
    return ApiError(400, "invalid_field", f"{field}: {message}", hint=hint, details={"field": field})


def resolve_zone_field(name: str, field: str = "timezone") -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise invalid_field(field, f"unknown IANA timezone {name!r}", "Use a name such as Europe/Berlin or UTC.") from exc


def parse_event_time(value: str, zone: ZoneInfo, field: str) -> date:
    text = value.strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        return date.fromisoformat(text)
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise invalid_field(field, f"{value!r} is not an ISO 8601 date or date-time", "Examples: 2026-11-27, 2026-11-27T15:00:00, 2026-11-27T15:00:00+01:00.") from exc
    parsed = parsed.replace(microsecond=0)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=zone)
    # An explicit offset is converted to wall-clock time in the event's zone.
    return parsed.astimezone(zone)


def parse_duration_field(value: str) -> timedelta:
    from icalendar import vDuration

    try:
        parsed = vDuration.from_ical(value.strip().upper())
    except Exception as exc:
        raise invalid_field("duration", f"{value!r} is not an ISO 8601 duration", "Examples: PT30M, PT1H30M, P1D.") from exc
    if parsed <= timedelta(0):
        raise invalid_field("duration", "must be positive")
    return parsed


def parse_rrule_field(value: str, start: date) -> Any:
    from icalendar import vRecur

    text = re.sub(r"^\s*RRULE:", "", value.strip(), flags=re.IGNORECASE)
    # Accept ISO dates/times in UNTIL (2027-06-30, 2027-06-30T10:00:00).
    text = re.sub(
        r"UNTIL=(\d{4})-(\d{2})-(\d{2})(?:T(\d{2}):?(\d{2}):?(\d{2})?)?(Z?)",
        lambda m: "UNTIL=" + m.group(1) + m.group(2) + m.group(3)
        + (f"T{m.group(4)}{m.group(5)}{m.group(6) or '00'}" if m.group(4) else "") + m.group(7),
        text,
        flags=re.IGNORECASE,
    )
    try:
        rule = vRecur.from_ical(text)
    except Exception as exc:
        raise invalid_field("rrule", f"cannot parse {value!r}: {exc}", "Example: FREQ=WEEKLY;BYDAY=MO,WE;UNTIL=2027-06-30") from exc
    if "FREQ" not in rule:
        raise invalid_field("rrule", "FREQ is required", "Example: FREQ=DAILY;COUNT=5")
    untils = rule.get("UNTIL")
    if untils:
        normalized = []
        for until in untils:
            if isinstance(start, datetime):
                if not isinstance(until, datetime):
                    until = datetime.combine(until, datetime_time(23, 59, 59))
                if until.tzinfo is None:
                    until = until.replace(tzinfo=start.tzinfo)
                until = until.astimezone(timezone.utc)
            elif isinstance(until, datetime):
                until = until.date()
            normalized.append(until)
        rule["UNTIL"] = normalized
    try:
        dateutil_rrule.rrulestr(rule.to_ical().decode("utf-8"), dtstart=as_naive_or_aware(start, start))
    except Exception as exc:
        raise invalid_field("rrule", f"invalid recurrence rule: {exc}") from exc
    return rule


def event_zone_name(event: Any) -> str | None:
    value = decoded_or_none(event, "DTSTART")
    if isinstance(value, datetime) and value.tzinfo is not None:
        return getattr(value.tzinfo, "key", None)
    return None


def set_property(event: Any, name: str, value: Any) -> None:
    event.pop(name, None)
    if value is not None and value != "" and value != []:
        event.add(name, value)


def date_kind(value: date) -> str:
    return "date-time" if isinstance(value, datetime) else "date"


def wall_clock(value: date) -> date:
    """Local wall-clock value (naive datetime or date) of a DTSTART-like value."""
    return value.replace(tzinfo=None) if isinstance(value, datetime) else value


def shift_wall_clock(value: date, delta: timedelta, old_zone: Any, new_zone: Any) -> date:
    if isinstance(value, datetime):
        naive = value.astimezone(old_zone).replace(tzinfo=None) if value.tzinfo else value
        return (naive + delta).replace(tzinfo=new_zone)
    return value + delta


def apply_event_fields(calendar: Calendar, event: Any, fields: dict[str, Any], *, creating: bool) -> None:
    """Apply JSON fields to the series master; omitted fields are untouched, None removes."""
    zone_name = fields.get("timezone") or event_zone_name(event) or default_timezone_name()
    zone = resolve_zone_field(zone_name)

    old_start = decoded_or_none(event, "DTSTART")
    old_bounds = component_bounds(event, zone)
    time_fields = {"start", "end", "duration", "timezone"} & fields.keys()
    if creating or time_fields:
        if fields.get("start") is not None:
            new_start = parse_event_time(fields["start"], zone, "start")
        elif isinstance(old_start, datetime):
            # Keep the wall-clock time; a new `timezone` re-anchors it in that zone.
            new_start = wall_clock(old_start).replace(tzinfo=zone) if ("timezone" in fields or old_start.tzinfo is None) else old_start
        elif isinstance(old_start, date):
            new_start = old_start
        else:
            raise invalid_field("start", "is required", "Give a date (all-day) or a date-time.")
        if fields.get("end") is not None and fields.get("duration") is not None:
            raise invalid_field("end", "give either end or duration, not both")
        if fields.get("end") is not None:
            new_end = parse_event_time(fields["end"], zone, "end")
        elif fields.get("duration") is not None:
            new_end = new_start + parse_duration_field(fields["duration"])
        elif not creating and old_bounds.end is not None and type(old_bounds.start) is type(new_start) and "end" not in fields:
            new_end = new_start + (old_bounds.end - old_bounds.start)  # keep the duration
        elif not isinstance(new_start, datetime):
            new_end = new_start + timedelta(days=1)
        else:
            raise invalid_field("end", "is required for timed events", "Give `end` or `duration`, e.g. \"duration\": \"PT1H\".")
        if date_kind(new_end) != date_kind(new_start):
            raise invalid_field("end", f"must be a {date_kind(new_start)} like start")
        if new_end <= new_start:
            hint = "All-day end dates are exclusive: a one-day event on 2026-11-27 ends 2026-11-28." if not isinstance(new_start, datetime) else None
            raise invalid_field("end", "must be after start", hint)
        if not creating and isinstance(old_start, date) and type(old_start) is type(new_start):
            # Keep exclusions and overrides attached to the instances they referred to
            # by moving them with the series start (in wall-clock terms).
            old_zone = old_start.tzinfo if isinstance(old_start, datetime) and old_start.tzinfo else zone
            delta = wall_clock(new_start) - wall_clock(old_start)
            if "exdates" not in fields:
                shifted = [shift_wall_clock(item.dt, delta, old_zone, zone) for prop in listify(event.get("EXDATE")) for item in prop.dts]
                event.pop("EXDATE", None)
                for value in shifted:
                    event.add("EXDATE", value)
            for override in calendar.walk("VEVENT"):
                rid = decoded_or_none(override, "RECURRENCE-ID")
                if isinstance(rid, date) and (delta or old_zone != zone):
                    override.pop("RECURRENCE-ID", None)
                    override.add("RECURRENCE-ID", shift_wall_clock(rid, delta, old_zone, zone))
        for name in ("DTSTART", "DTEND", "DURATION"):
            event.pop(name, None)
        event.add("DTSTART", new_start)
        event.add("DTEND", new_end)
        start_for_rules = new_start
    else:
        start_for_rules = old_start if isinstance(old_start, date) else None

    if "summary" in fields:
        set_property(event, "SUMMARY", fields["summary"])
    for key, name in (("location", "LOCATION"), ("description", "DESCRIPTION"), ("url", "URL"), ("status", "STATUS")):
        if key in fields:
            set_property(event, name, fields[key])
    if "busy" in fields:
        set_property(event, "TRANSP", None if fields["busy"] is None else ("OPAQUE" if fields["busy"] else "TRANSPARENT"))
    if "categories" in fields:
        set_property(event, "CATEGORIES", fields["categories"] or None)
    if "rrule" in fields:
        event.pop("RRULE", None)
        if fields["rrule"]:
            if start_for_rules is None:
                raise invalid_field("rrule", "needs a start")
            event.add("RRULE", parse_rrule_field(fields["rrule"], start_for_rules))
    elif time_fields and event.get("RRULE") is not None and start_for_rules is not None:
        # Re-normalise UNTIL against the new start (DATE vs UTC DATE-TIME).
        rule = listify(event.get("RRULE"))[0]
        event.pop("RRULE", None)
        event.add("RRULE", parse_rrule_field(rule.to_ical().decode("utf-8"), start_for_rules))
    if "exdates" in fields or fields.get("add_exdates"):
        if "exdates" in fields:
            event.pop("EXDATE", None)
        values = [parse_event_time(value, zone, "exdates") for value in fields.get("exdates") or []]
        values += [parse_event_time(value, zone, "add_exdates") for value in fields.get("add_exdates") or []]
        for value in values:
            if start_for_rules is not None and date_kind(value) != date_kind(start_for_rules):
                raise invalid_field("exdates", f"{value.isoformat()} must be a {date_kind(start_for_rules)} like start")
            event.add("EXDATE", value)
    if "alarms" in fields:
        from icalendar import Alarm

        event.subcomponents = [sub for sub in event.subcomponents if sub.name != "VALARM"]
        for spec in fields["alarms"] or []:
            alarm = Alarm()
            alarm.add("ACTION", "DISPLAY")
            alarm.add("DESCRIPTION", spec.get("description") or str(event.get("SUMMARY") or "Reminder"))
            alarm.add("TRIGGER", timedelta(minutes=-int(spec["minutes_before"])))
            event.add_component(alarm)

    now = datetime.now(timezone.utc).replace(microsecond=0)
    set_property(event, "DTSTAMP", now)
    set_property(event, "LAST-MODIFIED", now)
    if creating:
        set_property(event, "CREATED", now)
        set_property(event, "SEQUENCE", 0)
    else:
        set_property(event, "SEQUENCE", int(event.get("SEQUENCE", 0) or 0) + 1)


MAPPED_EVENT_PROPERTIES = {
    "UID", "DTSTAMP", "DTSTART", "DTEND", "DURATION", "SUMMARY", "LOCATION", "DESCRIPTION", "URL", "STATUS",
    "TRANSP", "CATEGORIES", "RRULE", "EXDATE", "RDATE", "ATTACH", "SEQUENCE", "CREATED", "LAST-MODIFIED",
}


def duration_text(delta: timedelta | None) -> str | None:
    if delta is None:
        return None
    from icalendar import vDuration

    return vDuration(delta).to_ical().decode("ascii")


def event_to_json(owner: str, calendar_name: str, path: Path, data: bytes, tz: Any) -> dict[str, Any]:
    calendar = Calendar.from_ical(data)
    master = master_event(calendar)
    bounds = component_bounds(master, tz)
    managed = {str(record.get("uri")): record for record in event_attachment_records(owner, calendar_name, str(master.get("UID")))}
    alarms = []
    for sub in master.subcomponents:
        if sub.name != "VALARM":
            continue
        trigger = decoded_or_none(sub, "TRIGGER")
        related_end = str(getattr(sub.get("TRIGGER"), "params", {}).get("RELATED", "")).upper() == "END"
        if isinstance(trigger, timedelta) and trigger <= timedelta(0) and not related_end:
            alarms.append({"minutes_before": int(-trigger.total_seconds() // 60), "description": component_text(sub, "DESCRIPTION")})
        else:
            alarms.append({"trigger": sub["TRIGGER"].to_ical().decode("utf-8") if sub.get("TRIGGER") is not None else None})
    transp = component_text(master, "TRANSP")
    categories = [str(item) for prop in listify(master.get("CATEGORIES")) for item in getattr(prop, "cats", [prop])]
    status = component_text(master, "STATUS")
    return {
        "owner": owner,
        "calendar": calendar_name,
        "uid": str(master.get("UID", "")),
        "href": path.name,
        "etag": compute_etag(data),
        "summary": component_text(master, "SUMMARY"),
        "start": ical_value_iso(bounds.start),
        "end": ical_value_iso(bounds.end),
        "all_day": bounds.all_day,
        "floating": is_floating(bounds.start),
        "timezone": event_zone_name(master) or component_tzid(master),
        "duration": duration_text(bounds.end_utc - bounds.start_utc) if bounds.start_utc and bounds.end_utc else None,
        "start_utc": bounds.start_utc.isoformat() if bounds.start_utc else None,
        "end_utc": bounds.end_utc.isoformat() if bounds.end_utc else None,
        "location": component_text(master, "LOCATION"),
        "description": component_text(master, "DESCRIPTION"),
        "url": component_text(master, "URL"),
        "status": status.upper() if status else None,
        "busy": None if transp is None else transp.upper() != "TRANSPARENT",
        "categories": categories,
        "rrule": canonical_rrule(master),
        "exdates": [ical_value_iso(item.dt) for prop in listify(master.get("EXDATE")) for item in prop.dts],
        "rdates": [ical_value_iso(item.dt) if isinstance(item.dt, date) else str(item.dt) for prop in listify(master.get("RDATE")) for item in prop.dts],
        "overrides": [
            {
                "recurrence_id": ical_value_iso(decoded_or_none(event, "RECURRENCE-ID")),
                "start": ical_value_iso(component_bounds(event, tz).start),
                "end": ical_value_iso(component_bounds(event, tz).end),
                "summary": component_text(event, "SUMMARY"),
                "status": component_text(event, "STATUS"),
            }
            for event in calendar.walk("VEVENT")
            if event.get("RECURRENCE-ID") is not None
        ],
        "alarms": alarms,
        "attachments": [
            {
                "id": managed.get(str(item), {}).get("id"),
                "uri": None if str(getattr(item, "params", {}).get("VALUE", "")).upper() == "BINARY" else str(item),
                "filename": getattr(item, "params", {}).get("FILENAME") or managed.get(str(item), {}).get("filename"),
                "content_type": getattr(item, "params", {}).get("FMTTYPE"),
            }
            for item in attach_values(master)
        ],
        "sequence": int(master.get("SEQUENCE", 0) or 0),
        "other_properties": sorted({str(name) for name in master.keys()} - MAPPED_EVENT_PROPERTIES),
        "last_modified": datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc).isoformat() if path.exists() else None,
    }


def normalize_title(text: str | None) -> str:
    return " ".join((text or "").casefold().split())


def find_duplicate_events(owner: str, calendar_name: str, summary: str | None, start: date, tz: Any, exclude_uid: str | None = None) -> list[dict[str, Any]]:
    target_title = normalize_title(summary)
    target_start = to_utc(start, tz)
    duplicates = []
    for path in iter_collection_files(owner, calendar_name):
        item = read_stored_item(path)
        if item is None or item.calendar is None or not list(item.calendar.walk("VEVENT")):
            continue
        master = master_event(item.calendar)
        if item.uid == exclude_uid or normalize_title(component_text(master, "SUMMARY")) != target_title:
            continue
        bounds = component_bounds(master, tz)
        if bounds.start_utc == target_start:
            duplicates.append({"uid": item.uid, "href": item.href, "summary": component_text(master, "SUMMARY"), "start": ical_value_iso(bounds.start), "etag": item.etag})
    return duplicates


def check_generated_event(data: bytes, uid: str, baseline: dict[str, Any] | None = None) -> dict[str, Any]:
    """Validate generated ICS; refuse errors that the request introduced."""
    report = validate_ics(data, uid)
    known = {(issue["code"], issue["message"]) for issue in (baseline or {}).get("errors", [])}
    new_errors = [issue for issue in report["errors"] if (issue["code"], issue["message"]) not in known]
    if new_errors:
        raise ApiError(
            400,
            "invalid_event",
            new_errors[0]["message"],
            hint="Fix the fields named in details.errors and retry.",
            details={"errors": new_errors},
        )
    return report


def create_json_event(owner: str, calendar_name: str, payload: EventCreate, dry_run: bool) -> tuple[int, dict[str, Any]]:
    from icalendar import Event

    fields = payload.model_dump(exclude_unset=True, exclude={"uid", "on_duplicate"})
    if not payload.summary:
        raise invalid_field("summary", "is required")
    if not payload.start:
        raise invalid_field("start", "is required", "Give a date (all-day) or a date-time.")
    if payload.add_exdates:
        raise invalid_field("add_exdates", "is only valid in PATCH; use exdates when creating")
    uid = payload.uid or str(uuid.uuid4()).upper()
    if not SEGMENT_RE.fullmatch(uid):
        raise invalid_field("uid", f"must match {SEGMENT_RE.pattern}")
    calendar = Calendar()
    calendar.add("VERSION", "2.0")
    calendar.add("PRODID", AGENT_PRODID)
    event = Event()
    event.add("UID", uid)
    calendar.add_component(event)
    apply_event_fields(calendar, event, fields, creating=True)
    add_missing_vtimezones(calendar)
    data = calendar.to_ical()
    report = check_generated_event(data, uid)
    normalized = prepare_event_body(data, uid)
    zone = resolve_zone_field(event_zone_name(event) or default_timezone_name())
    with storage_lock():
        if read_event(owner, calendar_name, uid) is not None:
            raise ApiError(409, "uid_exists", f"An event with UID {uid!r} already exists in this calendar",
                           hint="Use PATCH (or PUT with If-Match) to change it, or omit uid to get a new one.", details={"uid": uid})
        if payload.on_duplicate != "allow":
            duplicates = find_duplicate_events(owner, calendar_name, payload.summary, decoded_or_none(event, "DTSTART"), zone)
            if duplicates and payload.on_duplicate == "error":
                raise ApiError(409, "duplicate_event", "An event with the same title and start already exists",
                               hint="Use the existing event (details.duplicates), or retry with on_duplicate=allow if a second copy is intended.",
                               details={"duplicates": duplicates})
            if duplicates:
                found = read_event(owner, calendar_name, duplicates[0]["uid"])
                assert found is not None
                return 200, {"created": False, "dry_run": dry_run, "duplicate_of": duplicates[0]["uid"],
                             "etag": compute_etag(found[1]), "event": event_to_json(owner, calendar_name, found[0], found[1], zone), "warnings": []}
        path = event_path(owner, calendar_name, uid)
        if not dry_run:
            commit_writes([PlannedWrite(owner, calendar_name, uid, path, normalized)], "api")
    body = {
        "created": not dry_run,
        "dry_run": dry_run,
        "etag": compute_etag(normalized),
        "event": event_to_json(owner, calendar_name, path, normalized, zone),
        "warnings": report["warnings"],
    }
    return 201 if not dry_run else 200, body


def patch_json_event(owner: str, calendar_name: str, uid: str, payload: EventPatch, if_match: str | None, dry_run: bool) -> dict[str, Any]:
    fields = payload.model_dump(exclude_unset=True)
    if not fields:
        raise ApiError(400, "empty_patch", "No fields to change", hint="Send at least one field, e.g. {\"location\": \"Room 2\"}.")
    with storage_lock():
        found = read_event(owner, calendar_name, uid)
        if found is None:
            raise ApiError(404, "event_not_found", "Event not found", hint="List the calendar (GET .../events?q=...) or search all calendars (GET /api/events?uid=...).")
        path, data, _stat = found
        check_write_preconditions(compute_etag(data), if_match, None)
        calendar = parse_calendar(data)
        events = list(calendar.walk("VEVENT"))
        master = next((event for event in events if event.get("RECURRENCE-ID") is None), None)
        if master is None:
            raise ApiError(409, "no_series_master", "This resource only holds overrides of a series; edit it with PUT",
                           hint="GET the ICS, change it, and PUT it back with If-Match.")
        baseline = validate_ics(data, uid)
        apply_event_fields(calendar, master, fields, creating=False)
        add_missing_vtimezones(calendar)
        updated = calendar.to_ical()
        report = check_generated_event(updated, uid, baseline)
        normalized = prepare_event_body(updated, uid)
        if not dry_run:
            commit_writes([PlannedWrite(owner, calendar_name, uid, path, normalized)], "api")
        zone = resolve_zone_field(event_zone_name(master) or default_timezone_name())
        event = event_to_json(owner, calendar_name, path, normalized, zone)
    return {"dry_run": dry_run, "etag": compute_etag(normalized), "changed_fields": sorted(fields), "event": event, "warnings": report["warnings"]}


AGENT_GUIDE = """# Pocket CalDAV management API: guide for agents

Auth: send `X-API-Key: <key>` on every /api request (except this guide and /healthz).
CalDAV clients (Apple Calendar, DAVx5) use separate per-user Basic credentials; the key does not work there.
Full schema: GET /openapi.json. Calendars are addressed as {owner}/{calendar}, e.g. main/personal.

## Conventions
- Errors: JSON `{"detail": "...", "error": {"code", "message", "hint", "retryable", "details"}}`. Branch on `error.code`, follow `error.hint`.
- Every event has an `etag`. Send it back as `If-Match` (header) or `if_match` (batch) when changing or deleting, so you never overwrite someone else's edit. A 412 means: re-read, re-apply, retry.
- Times: date `2026-11-27` = all-day; date-time without offset = wall-clock time in `timezone` (IANA). End is exclusive.
- Lists page with `limit` + `cursor`; keep following `next_cursor` until `truncated` is false.
- Writes accept `dry_run=true` to preview without writing.

## Recipes
Find calendars:            GET /api/calendars
Search everywhere:         GET /api/events?q=dentist&from=2026-11-01T00:00:00Z&to=2026-12-01T00:00:00Z
Find every copy of a UID:  GET /api/events?uid=<uid>
List one calendar:         GET /api/calendars/{owner}/{calendar}/events?from=...&to=...[&expand_recurrence=true]
Read an event as JSON:     GET /api/calendars/{owner}/{calendar}/{uid}?format=json
Create (duplicate-safe):   POST /api/calendars/{owner}/{calendar}/events
                           {"summary": "Dentist", "start": "2026-11-27T15:00", "end": "2026-11-27T16:00", "timezone": "Europe/Berlin"}
                           -> 201 {event, etag}; 409 error.code=duplicate_event lists the existing copy.
Weekly series:             {"summary": "Standup", "start": "2026-11-02T09:00", "duration": "PT15M", "timezone": "Europe/Berlin", "rrule": "FREQ=WEEKLY;BYDAY=MO;UNTIL=2027-06-30"}
Change some fields:        PATCH /api/calendars/{owner}/{calendar}/{uid}  (If-Match: <etag>)  {"start": "2026-11-27T16:00"}  (duration is kept)
Skip one instance:         PATCH ... {"add_exdates": ["2026-12-21T09:00"]}
Delete (verifiable):       DELETE /api/calendars/{owner}/{calendar}/{uid} (If-Match: <etag>), then GET .../{uid}/history shows `deleted`
Several changes at once:   POST /api/batch {"operations": [...]}  (all or nothing)
What changed since last run: GET /api/changes?since=<next_token>
Back up before destructive work: GET /api/export?format=zip (manifest.json has SHA-256 per file)
Restore that backup:       POST /api/restore (body: the zip; dry_run=true first; replace=true to overwrite)
Attach a file:             POST .../{uid}/attachments (multipart field `file`), verify with GET .../{uid}/attachments
Raw iCalendar:             GET/PUT .../{uid} with text/calendar; POST /api/validate checks ICS before writing.
"""



def query_events(
    request: Request,
    response: Response,
    scopes: list[tuple[str, str]],
    *,
    range_from: str | None,
    range_to: str | None,
    limit: int,
    cursor: str | None,
    expand_recurrence: bool,
    q: str | None,
    tz: str | None,
    uid: str | None = None,
) -> dict[str, Any]:
    """Shared implementation of the per-calendar listing and the global search."""
    start = parse_query_datetime(range_from, "from")
    stop = parse_query_datetime(range_to, "to")
    if start and stop and start >= stop:
        raise ApiError(400, "invalid_range", "from must be before to")
    if expand_recurrence and stop is None:
        raise ApiError(400, "missing_to", "expand_recurrence=true requires `to`", hint="Add an exclusive upper bound, e.g. to=2027-01-01T00:00:00Z.")
    zone_name = tz or default_timezone_name()
    zone = resolve_timezone(zone_name)
    fingerprint = hashlib.sha256(
        json.dumps([scopes, start and start.isoformat(), stop and stop.isoformat(), expand_recurrence, q, zone_name, uid]).encode("utf-8")
    ).hexdigest()[:16]
    after_key: tuple[Any, ...] | None = None
    if cursor:
        payload = decode_token(cursor, "cursor")
        key = payload.get("k")
        key_types = (int, str, int, str, str, str)
        if (payload.get("f") != fingerprint or not isinstance(key, list) or len(key) != len(key_types)
                or not all(type(part) is kind for part, kind in zip(key, key_types))):
            raise ApiError(400, "cursor_mismatch", "cursor does not belong to this query",
                           hint="Repeat the exact query parameters of the request that returned the cursor.")
        after_key = tuple(key)
    entries, invalid = collect_event_entries(
        scopes, range_from=start, range_to=stop, expand=expand_recurrence, query=q, tz=zone, uid_filter=uid,
    )
    remaining = [entry for entry in entries if after_key is None or entry[0] > after_key]
    page = remaining[:limit]
    truncated = len(remaining) > limit
    next_cursor = encode_token({"v": 1, "f": fingerprint, "k": list(page[-1][0])}) if truncated else None
    if next_cursor:
        url = request.url.include_query_params(cursor=next_cursor)
        response.headers["Link"] = f'<{url.path}?{url.query}>; rel="next"'
    return {
        "items": [summary for _key, summary in page],
        "next_cursor": next_cursor,
        "truncated": truncated,
        "total": len(entries),
        "timezone": zone_name,
        "invalid_items": invalid,
    }


def route_tag(path: str) -> str:
    if "/attachments" in path:
        return "attachments"
    if path.startswith(("/api/changes",)) or path.endswith("/history"):
        return "sync"
    if path.startswith(("/api/export", "/api/restore")) or path.endswith("/import"):
        return "backup"
    if path in {"/api/calendars", "/api/calendars/{owner}/{calendar_name}"}:
        return "calendars"
    if path.startswith(("/api/calendars", "/api/events", "/api/batch", "/api/validate")):
        return "events"
    return "system"


# --- Web calendar (browser UI) ------------------------------------------------
#
# A CalDAV user signs in once with their CalDAV password and gets a session
# cookie. The session stays valid until the user signs out, or until Pocket
# CalDAV no longer accepts that login: the user is deleted or their password
# changes (the session remembers a fingerprint of the password hash). Browsers
# cap cookie lifetime at 400 days; every visit renews it.


def web_ui_enabled() -> bool:
    return os.environ.get("WEB_UI", "true").strip().lower() not in {"0", "false", "no", "off"}


def read_password_hashes() -> dict[str, str]:
    """Current users from disk (no rewrite), so CLI changes apply immediately."""
    try:
        users = json.loads(USERS_JSON_FILE.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return {}
    return {str(k): str(v) for k, v in users.items()} if isinstance(users, dict) else {}


def password_fingerprint(stored_hash: str) -> str:
    return hashlib.sha256(stored_hash.encode("utf-8")).hexdigest()


class WebSessions:
    SCHEMA = """
    CREATE TABLE IF NOT EXISTS sessions (
        token_hash TEXT PRIMARY KEY,
        username TEXT NOT NULL,
        password_fingerprint TEXT NOT NULL,
        created_at TEXT NOT NULL,
        last_seen_at TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS sessions_by_user ON sessions(username);
    """

    def __init__(self, path: Path) -> None:
        self.path = path

    @contextmanager
    def connect(self) -> Iterable[sqlite3.Connection]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.path, timeout=30)
        try:
            conn.executescript(self.SCHEMA)
            with conn:
                yield conn
        finally:
            conn.close()

    @staticmethod
    def token_hash(token: str) -> str:
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    def create(self, username: str, stored_hash: str) -> str:
        token = secrets.token_urlsafe(32)
        now = utc_now_iso()
        stale = (datetime.now(timezone.utc) - WEB_SESSION_MAX_AGE).isoformat()
        with self.connect() as conn:
            conn.execute("DELETE FROM sessions WHERE last_seen_at < ?", (stale,))
            conn.execute(
                "INSERT INTO sessions VALUES (?, ?, ?, ?, ?)",
                (self.token_hash(token), username, password_fingerprint(stored_hash), now, now),
            )
        return token

    def resolve(self, token: str | None, *, touch: bool = False) -> str | None:
        """Username for a live session, or None. Sessions Pocket CalDAV no longer honours are removed."""
        if not token or len(token) > 200:
            return None
        key = self.token_hash(token)
        with self.connect() as conn:
            row = conn.execute(
                "SELECT username, password_fingerprint, last_seen_at FROM sessions WHERE token_hash = ?", (key,)
            ).fetchone()
            if row is None:
                return None
            username, fingerprint, last_seen = row
            stored = read_password_hashes().get(username)
            expired = datetime.fromisoformat(last_seen) < datetime.now(timezone.utc) - WEB_SESSION_MAX_AGE
            if stored is None or expired or not secrets.compare_digest(fingerprint, password_fingerprint(stored)):
                conn.execute("DELETE FROM sessions WHERE token_hash = ?", (key,))
                return None
            if touch:
                conn.execute("UPDATE sessions SET last_seen_at = ? WHERE token_hash = ?", (utc_now_iso(), key))
            return username

    def delete(self, token: str | None) -> None:
        if token:
            with self.connect() as conn:
                conn.execute("DELETE FROM sessions WHERE token_hash = ?", (self.token_hash(token),))


class LoginThrottle:
    """Slows down password guessing per user name: after a few failures each
    further attempt has to wait, doubling up to 15 minutes."""

    FREE_ATTEMPTS = 5
    MAX_DELAY = 900.0

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.failures: dict[str, tuple[int, float]] = {}

    def retry_after(self, username: str) -> int:
        with self.lock:
            count, last = self.failures.get(username, (0, 0.0))
        if count < self.FREE_ATTEMPTS:
            return 0
        delay = min(self.MAX_DELAY, 2.0 ** (count - self.FREE_ATTEMPTS + 1))
        remaining = last + delay - time_module.monotonic()
        return max(0, int(remaining + 0.999))

    def failed(self, username: str) -> None:
        with self.lock:
            count, _ = self.failures.get(username, (0, 0.0))
            self.failures[username] = (count + 1, time_module.monotonic())
            if len(self.failures) > 10000:
                self.failures.clear()

    def succeeded(self, username: str) -> None:
        with self.lock:
            self.failures.pop(username, None)


web_sessions = WebSessions(WEB_SESSIONS_FILE)
login_throttle = LoginThrottle()
# Used to spend the same time on unknown user names as on wrong passwords.
DUMMY_PASSWORD_HASH = bcrypt.hashpw(b"pocket-caldav-dummy", bcrypt.gensalt(rounds=12)).decode("ascii")


def web_session_user(request: Request) -> str | None:
    if not web_ui_enabled():
        return None
    return web_sessions.resolve(request.cookies.get(WEB_SESSION_COOKIE))


def web_session_allowed(request: Request) -> bool:
    """A signed-in browser may use the owner-scoped /api routes for its own calendars."""
    owner = request.path_params.get("owner")
    if owner is None:
        return False
    if request.method not in {"GET", "HEAD"} and request.headers.get(WEB_CSRF_HEADER) != "1":
        return False
    return web_session_user(request) == owner


class WebLogin(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str = Field(..., min_length=1, max_length=200)
    password: str = Field(..., min_length=1, max_length=1000)


class WebCalendarCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    display_name: str = Field(..., min_length=1, max_length=200)
    calendar: str | None = Field(None, description="Path segment; derived from display_name when omitted.")
    color: str | None = None


class WebCalendarUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    display_name: str | None = Field(None, min_length=1, max_length=200)
    color: str | None = None


WEB_SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; font-src 'self' data:; "
        "connect-src 'self'; object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
}


class WebStaticFiles(StaticFiles):
    async def get_response(self, path: str, scope: dict[str, Any]) -> Any:
        response = await super().get_response(path, scope)
        response.headers.update(WEB_SECURITY_HEADERS)
        # Revalidate every time so an upgrade is picked up on the next visit.
        response.headers["Cache-Control"] = "no-cache"
        return response


class WebRootRedirectMiddleware:
    """Send a browser that opens the bare server address to the web calendar.
    CalDAV clients do not ask for HTML, so they still reach Radicale."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if (
            scope["type"] == "http"
            and scope["method"] == "GET"
            and scope["path"] == "/"
            and "text/html" in (header_value(scope, "accept") or "")
        ):
            await send({
                "type": "http.response.start",
                "status": 302,
                "headers": [(b"location", f"{WEB_PREFIX}/".encode()), (b"content-length", b"0")],
            })
            await send({"type": "http.response.body", "body": b""})
            return
        await self.app(scope, receive, send)


def calendar_color(props: dict[str, Any]) -> str | None:
    color = props.get("ICAL:calendar-color")
    return str(color) if isinstance(color, str) and CALENDAR_COLOR_RE.fullmatch(color) else None


def validate_calendar_color(color: str | None) -> str | None:
    if color is None:
        return None
    if not CALENDAR_COLOR_RE.fullmatch(color):
        raise invalid_field("color", "must look like #RRGGBB")
    return color


def update_calendar_props(owner: str, calendar_name: str, display_name: str | None, color: str | None) -> None:
    path = collection_path(owner, calendar_name)
    with storage_lock():
        props = read_calendar_props(path)
        props["tag"] = "VCALENDAR"
        if display_name:
            props["D:displayname"] = display_name
        if color:
            props["ICAL:calendar-color"] = color
        atomic_write_text(path / ".Radicale.props", json.dumps(props, sort_keys=True))


def calendar_slug(owner: str, display_name: str) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", display_name.lower()).strip("-")[:40].strip("-")
    if not base:
        base = "calendar"
    candidate, counter = base, 2
    while collection_path(owner, candidate).exists():
        candidate, counter = f"{base}-{counter}", counter + 1
    return candidate


def web_calendars(owner: str, base_url: str) -> list[dict[str, Any]]:
    result = []
    for item in list_calendars():
        if item["owner"] != owner:
            continue
        props = read_calendar_props(collection_path(owner, item["calendar"]))
        result.append({
            "calendar": item["calendar"],
            "display_name": item["display_name"],
            "color": calendar_color(props),
            "event_count": len(iter_collection_files(owner, item["calendar"])),
            "caldav_url": f"{base_url}{item['path']}",
        })
    return result


def register_web_routes(app: FastAPI) -> None:
    """Endpoints the browser UI needs beyond the owner-scoped /api routes."""

    def secure_cookie(request: Request) -> bool:
        return public_base_url_from_env().startswith("https://") or request.url.scheme == "https"

    def set_session_cookie(request: Request, response: Response, token: str) -> None:
        response.set_cookie(
            WEB_SESSION_COOKIE,
            token,
            max_age=int(WEB_SESSION_MAX_AGE.total_seconds()),
            httponly=True,
            samesite="lax",
            secure=secure_cookie(request),
            path="/",
        )

    def require_csrf_header(request: Request) -> None:
        if request.headers.get(WEB_CSRF_HEADER) != "1":
            raise ApiError(403, "missing_web_header", f"Browser requests must send {WEB_CSRF_HEADER}: 1")

    def require_web_user(request: Request) -> str:
        if request.method not in {"GET", "HEAD"}:
            require_csrf_header(request)
        username = web_session_user(request)
        if username is None:
            raise ApiError(401, "not_signed_in", "Sign in again", hint="POST /_web/api/login")
        return username

    @app.get(WEB_PREFIX, include_in_schema=False)
    def web_root() -> RedirectResponse:
        return RedirectResponse(f"{WEB_PREFIX}/", status_code=308)

    @app.post(f"{WEB_PREFIX}/api/login", include_in_schema=False)
    def web_login(request: Request, payload: WebLogin) -> JSONResponse:
        require_csrf_header(request)
        username = payload.username.strip()
        wait = login_throttle.retry_after(username)
        if wait:
            raise ApiError(429, "too_many_attempts", f"Too many failed sign-ins. Try again in {wait} s.",
                           details={"retry_after": wait}, headers={"Retry-After": str(wait)})
        stored = read_password_hashes().get(username)
        valid = password_matches(payload.password, stored or DUMMY_PASSWORD_HASH) and stored is not None
        if not valid:
            login_throttle.failed(username)
            raise ApiError(401, "invalid_login", "Wrong user name or password")
        login_throttle.succeeded(username)
        token = web_sessions.create(username, stored)
        response = JSONResponse({"username": username})
        set_session_cookie(request, response, token)
        return response

    @app.post(f"{WEB_PREFIX}/api/logout", include_in_schema=False)
    def web_logout(request: Request) -> JSONResponse:
        require_csrf_header(request)
        web_sessions.delete(request.cookies.get(WEB_SESSION_COOKIE))
        response = JSONResponse({"signed_out": True})
        response.delete_cookie(WEB_SESSION_COOKIE, path="/", secure=secure_cookie(request), httponly=True, samesite="lax")
        return response

    @app.get(f"{WEB_PREFIX}/api/me", include_in_schema=False)
    def web_me(request: Request) -> JSONResponse:
        token = request.cookies.get(WEB_SESSION_COOKIE)
        username = web_sessions.resolve(token, touch=True)
        if username is None:
            raise ApiError(401, "not_signed_in", "Sign in again", hint="POST /_web/api/login")
        base_url = public_base_url(request)
        response = JSONResponse({
            "username": username,
            "calendars": web_calendars(username, base_url),
            "default_timezone": default_timezone_name(),
            "caldav_url": f"{base_url}/",
        }, headers={"Cache-Control": "no-store"})
        set_session_cookie(request, response, token)  # sliding renewal of the 400-day cookie
        return response

    @app.post(f"{WEB_PREFIX}/api/calendars", status_code=201, include_in_schema=False)
    def web_create_calendar(request: Request, payload: WebCalendarCreate) -> dict[str, Any]:
        owner = require_web_user(request)
        color = validate_calendar_color(payload.color)
        display_name = payload.display_name.strip()
        if not display_name:
            raise invalid_field("display_name", "must not be blank")
        with storage_lock():
            if payload.calendar:
                calendar_name = validate_segment(payload.calendar, "calendar")
                if collection_path(owner, calendar_name).exists():
                    raise ApiError(409, "calendar_exists", "A calendar with this name already exists")
            else:
                calendar_name = calendar_slug(owner, display_name)
            create_calendar(owner, calendar_name, display_name)
            update_calendar_props(owner, calendar_name, None, color)
        return {"calendar": calendar_name, "display_name": display_name, "color": color}

    @app.patch(f"{WEB_PREFIX}/api/calendars/{{calendar_name}}", include_in_schema=False)
    def web_update_calendar(request: Request, calendar_name: str, payload: WebCalendarUpdate) -> dict[str, Any]:
        owner = require_web_user(request)
        calendar_name = validate_segment(calendar_name, "calendar")
        if not calendar_exists(owner, calendar_name):
            raise ApiError(404, "calendar_not_found", "Calendar not found")
        color = validate_calendar_color(payload.color)
        display_name = payload.display_name.strip() if payload.display_name else None
        update_calendar_props(owner, calendar_name, display_name, color)
        props = read_calendar_props(collection_path(owner, calendar_name))
        return {
            "calendar": calendar_name,
            "display_name": str(props.get("D:displayname") or calendar_name),
            "color": calendar_color(props),
        }


def require_api_key(request: Request, x_api_key: str | None = Header(default=None)) -> None:
    if x_api_key is None and web_session_allowed(request):
        return
    expected = load_or_create_api_key()
    if not x_api_key or not secrets.compare_digest(x_api_key, expected):
        raise HTTPException(status_code=401, detail="Missing or invalid X-API-Key")


def prompt_text(label: str, default: str | None = None) -> str:
    suffix = f" [{default}]" if default is not None else ""
    value = input(f"{label}{suffix}: ").strip()
    return value or (default or "")


def prompt_yes_no(label: str, default: bool = False) -> bool:
    default_text = "Y/n" if default else "y/N"
    while True:
        answer = input(f"{label} [{default_text}]: ").strip().lower()
        if not answer:
            return default
        if answer in {"y", "yes"}:
            return True
        if answer in {"n", "no"}:
            return False
        print("Please answer y or n.")


def prompt_positive_int(label: str, default: int, minimum: int = 1) -> int:
    while True:
        raw = prompt_text(label, str(default))
        try:
            value = int(raw)
        except ValueError:
            print("Please enter a whole number.")
            continue
        if value < minimum:
            print(f"Please enter a value >= {minimum}.")
            continue
        return value


def prompt_segment(label: str, default: str | None = None) -> str:
    while True:
        value = prompt_text(label, default)
        try:
            validate_segment_for_startup(value, label)
        except ValueError as exc:
            print(exc)
            continue
        return value


def prompt_password() -> str:
    generated = secrets.token_urlsafe(18)
    if prompt_yes_no("Generate a random password", True):
        return generated
    while True:
        first = getpass.getpass("Password: ")
        second = getpass.getpass("Confirm password: ")
        if first and first == second:
            return first
        print("Passwords must be non-empty and match.")


def print_cli_status() -> None:
    users = load_or_create_users()
    settings = load_settings()
    calendars = list_calendars()
    print("")
    print(f"Data directory: {DATA_DIR}")
    print(f"Users: {', '.join(sorted(users)) if users else '(none)'}")
    print("Calendars:")
    if calendars:
        for item in calendars:
            print(f"  {item['path']} ({item['display_name']})")
    else:
        print("  (none)")
    print(
        "Attachment cleanup: "
        f"every {settings['cleanup_interval_seconds']}s, TTL {settings['attachment_ttl_days']}d"
    )
    print(f"Management API key file: {API_KEY_FILE}")
    print("")


def cli_add_or_update_user() -> None:
    users = load_or_create_users()
    username = prompt_segment("Username")
    replacing = username in users
    password = prompt_password()
    users[username] = password
    write_users(users)
    print(f"{'Updated' if replacing else 'Created'} user: {username}")
    print(f"Password: {password}")


def cli_delete_user() -> None:
    users = load_or_create_users()
    if not users:
        print("No users exist.")
        return
    print(f"Existing users: {', '.join(sorted(users))}")
    username = prompt_segment("Username to delete")
    if username not in users:
        print(f"User does not exist: {username}")
        return
    env_users = parse_users_from_env(os.environ.get("CALDAV_USERS"))
    if username in env_users:
        print("This user is also present in CALDAV_USERS and will come back while that environment variable is set.")

    print("")
    print("User data must be handled before the account is removed:")
    print("1. Migrate calendars and managed attachments to another user")
    print("2. Permanently delete calendars and managed attachments")
    print("0. Cancel")
    action = input("Choose: ").strip()
    if action == "0":
        print("Canceled.")
        return
    if action == "1":
        targets = sorted(user for user in users if user != username)
        if not targets:
            print("No other users exist. Create the destination user first.")
            return
        print(f"Available target users: {', '.join(targets)}")
        target_user = prompt_segment("Target username")
        if target_user == username:
            print("Target user must be different from the deleted user.")
            return
        if target_user not in users:
            print(f"Target user does not exist: {target_user}")
            return
        if not prompt_yes_no(f"Migrate {username}'s data to {target_user} and delete {username}", False):
            print("Canceled.")
            return
        result = delete_user(username, "migrate", target_user)
    elif action == "2":
        if not prompt_yes_no(f"Permanently delete {username}'s account, calendars, and managed attachments", False):
            print("Canceled.")
            return
        result = delete_user(username, "delete")
    else:
        print("Unknown option.")
        return

    print(
        f"Deleted user={result['user_deleted']}, "
        f"mode={result['mode']}, "
        f"calendars_migrated={result['calendars_migrated']}, "
        f"attachments_migrated={result['attachments_migrated']}, "
        f"attachment_uris_rewritten={result['attachment_uris_rewritten']}, "
        f"event_attachment_uris_rewritten={result['event_attachment_uris_rewritten']}, "
        f"deleted_data={result['data_deleted']}, "
        f"deleted_attachments={result['attachments_deleted']}"
    )


def cli_create_calendar() -> None:
    users = load_or_create_users()
    if users:
        print(f"Existing users: {', '.join(sorted(users))}")
    else:
        print("No users exist yet. Create a user first, then create calendars for it.")
        return
    owner = prompt_segment("Owner username")
    if owner not in users and not prompt_yes_no("Owner is not a configured user. Create calendar anyway", False):
        print("Canceled.")
        return
    calendar_name = prompt_segment("Calendar name", "default")
    display_name = prompt_text("Display name", calendar_name)
    create_calendar(owner, calendar_name, display_name)
    print(f"Calendar URL path: /{owner}/{calendar_name}/")


def cli_configure_cleanup() -> None:
    settings = load_settings()
    ttl_days = prompt_positive_int("Attachment TTL days", settings["attachment_ttl_days"], minimum=1)
    interval_seconds = prompt_positive_int(
        "Cleanup interval seconds",
        settings["cleanup_interval_seconds"],
        minimum=60,
    )
    settings = {
        "attachment_ttl_days": ttl_days,
        "cleanup_interval_seconds": interval_seconds,
    }
    atomic_write_text(SETTINGS_FILE, json.dumps(settings, indent=2, sort_keys=True) + "\n")
    print(f"Saved cleanup settings to {SETTINGS_FILE}")
    if "ATTACHMENT_TTL_DAYS" in os.environ or "CLEANUP_INTERVAL_SECONDS" in os.environ:
        print("Environment variables still override these settings when the server starts.")


def cli_run_cleanup() -> None:
    settings = runtime_cleanup_settings()
    result = cleanup_attachments(settings["attachment_ttl_days"])
    print(f"Deleted {result['deleted']} attachment(s); {result['remaining']} remaining.")


def run_cli() -> None:
    ensure_directories()
    load_or_create_users()
    load_or_create_api_key()
    load_settings()
    write_radicale_config()
    actions = {
        "1": ("Show current status", print_cli_status),
        "2": ("Create or update user", cli_add_or_update_user),
        "3": ("Delete user", cli_delete_user),
        "4": ("Create calendar for user", cli_create_calendar),
        "5": ("Configure attachment cleanup", cli_configure_cleanup),
        "6": ("Run attachment cleanup now", cli_run_cleanup),
    }
    while True:
        print("")
        print("CalDAV server setup")
        for key, (label, _handler) in actions.items():
            print(f"{key}. {label}")
        print("0. Exit")
        choice = input("Choose: ").strip()
        if choice == "0":
            return
        action = actions.get(choice)
        if not action:
            print("Unknown option.")
            continue
        print("")
        action[1]()


def startup_banner(users: dict[str, str], settings: dict[str, int], limits: dict[str, int]) -> None:
    print("", flush=True)
    print("Pocket CalDAV is configured.", flush=True)
    print(f"Data directory: {DATA_DIR}", flush=True)
    print(f"Radicale config: {RADICALE_CONFIG_FILE}", flush=True)
    print(
        "Attachment cleanup: "
        f"every {settings['cleanup_interval_seconds']}s, TTL {settings['attachment_ttl_days']}d",
        flush=True,
    )
    print(
        "Request limits: "
        f"ICS {limits['ics']} bytes, attachment {limits['attachment']} bytes, "
        f"default {limits['request']} bytes",
        flush=True,
    )
    api_key_source = "environment" if "CALDAV_API_KEY" in os.environ else str(API_KEY_FILE)
    print(f"Management API key source: {api_key_source}", flush=True)
    if users:
        print("CalDAV users:", flush=True)
        for username in sorted(users):
            print(f"  {username}", flush=True)
    else:
        print("No CalDAV users are configured. Run `python server.py cli` to add one.", flush=True)
    print("", flush=True)


def prepare_runtime() -> tuple[dict[str, str], str, dict[str, int], dict[str, int]]:
    ensure_directories()
    validate_public_origin_policy()
    users = load_or_create_users()
    api_key = load_or_create_api_key()
    settings = runtime_cleanup_settings()
    limits = runtime_request_limits()
    write_radicale_config()
    startup_banner(users, settings, limits)
    return users, api_key, settings, limits


def create_app() -> FastAPI:
    users, api_key, settings, limits = prepare_runtime()
    cleaner = Cleaner(
        interval_seconds=settings["cleanup_interval_seconds"],
        ttl_days=settings["attachment_ttl_days"],
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> Any:
        journal_sync(None, "external")
        cleanup_attachments(cleaner.ttl_days)
        cleaner.start()
        yield
        cleaner.stop()

    app = FastAPI(
        title="Pocket CalDAV",
        version="1.2.0",
        description="Personal CalDAV server with a management API designed for AI agents. Start with GET /api/guide.",
        lifespan=lifespan,
        generate_unique_id_function=lambda route: route.name.removeprefix("api_"),
    )

    @app.exception_handler(StarletteHTTPException)
    async def http_error_handler(request: Request, exc: StarletteHTTPException) -> Response:
        body = {"detail": exc.detail, "error": error_payload(exc)}
        return JSONResponse(body, status_code=exc.status_code, headers=getattr(exc, "headers", None))

    @app.exception_handler(RequestValidationError)
    async def validation_error_handler(request: Request, exc: RequestValidationError) -> Response:
        problems = []
        for issue in exc.errors():
            location = ".".join(str(part) for part in issue.get("loc", ()) if part != "body")
            problems.append(f"{location or 'body'}: {issue.get('msg')}")
        error = {
            "code": "invalid_request",
            "message": "; ".join(problems) or "Request validation failed",
            "status": 422,
            "retryable": False,
            "hint": "Fix the listed fields; GET /openapi.json describes every request body.",
            "details": {"fields": jsonable_encoder(exc.errors(), exclude={"input", "ctx", "url"})},
        }
        return JSONResponse({"detail": jsonable_encoder(exc.errors()), "error": error}, status_code=422)
    if web_ui_enabled():
        app.add_middleware(WebRootRedirectMiddleware)
    app.add_middleware(RequestBodyLimitMiddleware, limits=limits)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=allowed_hosts())

    @app.get("/healthz")
    def healthz() -> dict[str, Any]:
        return {"ok": True}

    @app.get("/api/bootstrap", dependencies=[Depends(require_api_key)])
    def bootstrap() -> dict[str, Any]:
        return {
            "users": sorted(load_or_create_users().keys()),
            "calendars": list_calendars(),
            "api_key_source": "environment" if "CALDAV_API_KEY" in os.environ else str(API_KEY_FILE),
        }

    @app.post("/api/calendars", dependencies=[Depends(require_api_key)])
    def api_create_calendar(payload: CalendarCreate) -> dict[str, str]:
        owner = validate_segment(payload.owner, "owner")
        calendar_name = validate_segment(payload.calendar, "calendar")
        display_name = payload.display_name or calendar_name
        create_calendar(owner, calendar_name, display_name)
        return {
            "owner": owner,
            "calendar": calendar_name,
            "path": f"/{owner}/{calendar_name}/",
        }

    def require_calendar(owner: str, calendar_name: str) -> tuple[str, str]:
        owner = validate_segment(owner, "owner")
        calendar_name = validate_segment(calendar_name, "calendar")
        if not collection_path(owner, calendar_name).is_dir():
            raise ApiError(404, "calendar_not_found", "Calendar not found",
                           hint="GET /api/calendars lists existing calendars; POST /api/calendars creates one.")
        return owner, calendar_name

    def next_link(request: Request, param: str, value: str | None) -> dict[str, str]:
        if not value:
            return {}
        url = request.url.include_query_params(**{param: value})
        return {"Link": f'<{url.path}?{url.query}>; rel="next"'}

    @app.get("/api/guide", response_class=PlainTextResponse, summary="Usage guide for agents (no auth)")
    def api_guide() -> PlainTextResponse:
        """Short task-oriented guide: conventions, error handling, and one call per common task."""
        return PlainTextResponse(AGENT_GUIDE, media_type="text/markdown")

    @app.get(
        "/api/calendars",
        dependencies=[Depends(require_api_key)],
        response_model=CalendarListResponse,
        summary="List calendars",
    )
    def api_list_calendars() -> dict[str, Any]:
        return {
            "calendars": [
                {**item, "event_count": len(iter_collection_files(item["owner"], item["calendar"]))}
                for item in list_calendars()
            ]
        }

    @app.get(
        "/api/events",
        dependencies=[Depends(require_api_key)],
        response_model=EventListResponse,
        responses=error_responses(400, 422),
        summary="Search events across calendars",
    )
    def api_search_events(
        request: Request,
        response: Response,
        owner: str | None = Query(None, description="Limit to one owner."),
        calendar: str | None = Query(None, description="Limit to one calendar (requires owner)."),
        uid: str | None = Query(None, description="Exact UID: find every copy of an event."),
        q: str | None = Query(None, max_length=200, description="Case-insensitive substring of SUMMARY, LOCATION or DESCRIPTION."),
        range_from: str | None = Query(None, alias="from"),
        range_to: str | None = Query(None, alias="to"),
        expand_recurrence: bool = Query(False),
        limit: int = Query(DEFAULT_LIST_LIMIT, ge=1, le=MAX_LIST_LIMIT),
        cursor: str | None = Query(None),
        tz: str | None = Query(None),
    ) -> dict[str, Any]:
        """Same filters and paging as the per-calendar listing; each item names its owner and calendar.
        Use `uid=` to prove whether copies of an event exist anywhere.
        """
        if owner is not None:
            owner = validate_segment(owner, "owner")
        if calendar is not None:
            calendar = validate_segment(calendar, "calendar")
            if owner is None:
                raise ApiError(400, "missing_owner", "calendar requires owner")
        scopes = [
            (item["owner"], item["calendar"])
            for item in list_calendars()
            if (owner is None or item["owner"] == owner) and (calendar is None or item["calendar"] == calendar)
        ]
        return query_events(
            request, response, scopes,
            range_from=range_from, range_to=range_to, limit=limit, cursor=cursor,
            expand_recurrence=expand_recurrence, q=q, tz=tz, uid=uid,
        )

    @app.post(
        "/api/calendars/{owner}/{calendar_name}/events",
        dependencies=[Depends(require_api_key)],
        status_code=201,
        response_model=EventWriteResponse,
        responses={200: {"description": "dry_run, or on_duplicate=return_existing found a match.", "model": EventWriteResponse},
                   **error_responses(400, 404, 409)},
        summary="Create an event from JSON",
    )
    def api_create_event(
        owner: str,
        calendar_name: str,
        payload: EventCreate,
        dry_run: bool = Query(False, description="Validate and return the event without storing it."),
    ) -> JSONResponse:
        """The server writes valid iCalendar (DTSTAMP, VTIMEZONE, folding) for you.

        Refuses (409 `duplicate_event`) when the calendar already holds an event with the
        same title (case and spacing ignored) and the same start, unless on_duplicate says otherwise.
        """
        owner, calendar_name = require_calendar(owner, calendar_name)
        status, body = create_json_event(owner, calendar_name, payload, dry_run)
        return JSONResponse(body, status_code=status, headers={"ETag": body["etag"]})

    # Registered before /{uid} so that GET .../events lists the calendar. An event
    # whose UID is literally "events" is still reachable by PUT/DELETE and export.
    @app.get(
        "/api/calendars/{owner}/{calendar_name}/events",
        dependencies=[Depends(require_api_key)],
        response_model=EventListResponse,
        responses=error_responses(400, 404, 422),
        summary="List or search events",
    )
    def api_list_events(
        request: Request,
        response: Response,
        owner: str,
        calendar_name: str,
        range_from: str | None = Query(None, alias="from", description="Inclusive lower bound (ISO 8601 with offset)."),
        range_to: str | None = Query(None, alias="to", description="Exclusive upper bound (ISO 8601 with offset)."),
        limit: int = Query(DEFAULT_LIST_LIMIT, ge=1, le=MAX_LIST_LIMIT),
        cursor: str | None = Query(None, description="next_cursor from the previous page."),
        expand_recurrence: bool = Query(False, description="Return one item per instance instead of one per series. Requires `to`."),
        q: str | None = Query(None, max_length=200, description="Case-insensitive substring match on SUMMARY, LOCATION or DESCRIPTION."),
        tz: str | None = Query(None, description="IANA zone for floating and all-day values. Defaults to DEFAULT_TIMEZONE or UTC."),
    ) -> dict[str, Any]:
        """Events whose time span overlaps [from, to): `start < to AND end > from`.

        Without from/to every event is returned. Recurring series match when any
        instance overlaps. Results are ordered by (start, uid, recurrence-id) and
        paged with an opaque keyset cursor: on an unchanged calendar a full sweep
        returns every matching item exactly once. An event edited mid-sweep can
        move across the cursor (seen twice or not at all); use /api/changes to
        catch up on edits.
        """
        owner, calendar_name = require_calendar(owner, calendar_name)
        return query_events(
            request, response, [(owner, calendar_name)],
            range_from=range_from, range_to=range_to, limit=limit, cursor=cursor,
            expand_recurrence=expand_recurrence, q=q, tz=tz,
        )

    @app.patch(
        "/api/calendars/{owner}/{calendar_name}",
        dependencies=[Depends(require_api_key)],
        response_model=CalendarInfo,
        responses=error_responses(400, 404),
        summary="Rename a calendar",
    )
    def api_update_calendar(owner: str, calendar_name: str, payload: CalendarUpdate) -> dict[str, str]:
        owner, calendar_name = require_calendar(owner, calendar_name)
        create_calendar(owner, calendar_name, payload.display_name)
        return {
            "owner": owner,
            "calendar": calendar_name,
            "display_name": payload.display_name,
            "path": f"/{owner}/{calendar_name}/",
        }

    @app.delete(
        "/api/calendars/{owner}/{calendar_name}",
        dependencies=[Depends(require_api_key)],
        response_model=CalendarDeleteResult,
        responses=error_responses(400, 404, 409),
        summary="Delete a calendar",
    )
    def api_delete_calendar(
        owner: str,
        calendar_name: str,
        force: bool = Query(False, description="Required to delete a calendar that still contains events. Their managed attachments are deleted too."),
    ) -> dict[str, Any]:
        """Refuses non-empty calendars with 409 unless force=true. Take an export first."""
        owner, calendar_name = require_calendar(owner, calendar_name)
        return delete_calendar(owner, calendar_name, force)

    @app.post(
        "/api/calendars/{owner}/{calendar_name}/import",
        dependencies=[Depends(require_api_key)],
        response_model=BatchResponse,
        responses=batch_error_responses(400, 412, 413),
        openapi_extra=ICS_REQUEST_BODY,
        summary="Import a multi-event VCALENDAR",
    )
    async def api_import_events(
        request: Request,
        owner: str,
        calendar_name: str,
        mode: Literal["upsert", "create", "skip_existing"] = Query(
            "upsert",
            description="upsert replaces existing UIDs; create fails the whole import (412) if any UID exists; skip_existing leaves existing UIDs untouched.",
        ),
        dry_run: bool = Query(False),
    ) -> JSONResponse:
        """Split the bundle by UID (a series keeps its RECURRENCE-ID overrides) and apply it atomically."""
        owner = validate_segment(owner, "owner")
        calendar_name = validate_segment(calendar_name, "calendar")
        data = await request.body()
        if not data:
            raise HTTPException(status_code=400, detail="Request body must contain text/calendar data")
        resources, skipped = split_calendar_bundle(data)
        if not resources:
            raise HTTPException(status_code=400, detail="The bundle contains no VEVENT")
        if len(resources) > MAX_BATCH_OPERATIONS:
            raise HTTPException(status_code=400, detail=f"At most {MAX_BATCH_OPERATIONS} events per import")
        ops = [
            BatchOp(
                op="put",
                owner=owner,
                calendar=calendar_name,
                uid=uid,
                ics=ics,
                if_none_match="*" if mode == "create" else None,
                skip_existing=mode == "skip_existing",
            )
            for uid, ics in resources
        ]
        status, body = await run_in_threadpool(
            execute_batch, ops, dry_run=dry_run, source="import", max_ics_bytes=limits["ics"]
        )
        body["skipped_components"] = skipped
        return JSONResponse(body, status_code=status)

    @app.put(
        "/api/calendars/{owner}/{calendar_name}/{uid}",
        dependencies=[Depends(require_api_key)],
        responses={
            200: {
                "description": "Stored (or, with dry_run, the normalised event that would be stored).",
                "content": {"application/json": {"schema": PutDryRunResponse.model_json_schema()}},
            },
            **error_responses(400, 409, 412, 413),
        },
        openapi_extra=ICS_REQUEST_BODY,
        summary="Create or replace an event",
    )
    async def api_put_event(
        owner: str,
        calendar_name: str,
        uid: str,
        request: Request,
        dry_run: bool = Query(False, description="Validate and return the normalised event without writing."),
        if_match: str | None = Header(None, description="Only write if the current ETag matches (412 otherwise)."),
        if_none_match: str | None = Header(None, description="Use * to only create (412 if the UID exists)."),
    ) -> JSONResponse:
        """Responds with ETag and Last-Modified headers. The body is unchanged from earlier versions."""
        owner = validate_segment(owner, "owner")
        calendar_name = validate_segment(calendar_name, "calendar")
        uid = validate_segment(uid, "uid")
        data = await request.body()
        if not data:
            raise HTTPException(status_code=400, detail="Request body must contain text/calendar data")
        if len(data) > limits["ics"]:
            raise HTTPException(status_code=413, detail=f"ICS too large. Limit is {limits['ics']} bytes.")
        result = await run_in_threadpool(
            put_event, owner, calendar_name, uid, data, if_match, if_none_match, dry_run
        )
        href = result["path"].name
        headers = {"ETag": result["etag"]}
        if dry_run:
            return JSONResponse(
                {
                    "dry_run": True,
                    "would_create": result["created"],
                    "would_change": result["changed"],
                    "etag": result["etag"],
                    "path": f"/{owner}/{calendar_name}/{href}",
                    "ics": result["data"].decode("utf-8"),
                    "validation": validate_ics(data, uid),
                },
                headers=headers,
            )
        headers["Last-Modified"] = http_date(result["last_modified"])
        return JSONResponse(
            {"owner": owner, "calendar": calendar_name, "uid": uid, "path": f"/{owner}/{calendar_name}/{href}"},
            headers=headers,
        )

    @app.get(
        "/api/calendars/{owner}/{calendar_name}/{uid}",
        dependencies=[Depends(require_api_key)],
        responses={
            200: {"description": "The stored event.", "content": {"text/calendar": {"schema": {"type": "string"}}}},
            304: {"description": "Not modified (If-None-Match matched)."},
            **error_responses(400, 404),
        },
        response_class=PlainTextResponse,
        summary="Read an event",
    )
    def api_get_event(
        owner: str,
        calendar_name: str,
        uid: str,
        format: Literal["ics", "json"] = Query("ics", description="`json` returns the structured view used by POST/PATCH."),
        if_none_match: str | None = Header(None),
    ) -> Response:
        owner = validate_segment(owner, "owner")
        calendar_name = validate_segment(calendar_name, "calendar")
        uid = validate_segment(uid, "uid")
        found = read_event(owner, calendar_name, uid)
        if found is None:
            raise ApiError(404, "event_not_found", "Event not found",
                           hint="Check GET .../{uid}/history to tell a deleted event from one that never existed.")
        path, data, stat = found
        headers = {"ETag": compute_etag(data), "Last-Modified": http_date(stat.st_mtime)}
        if if_none_match_hits(if_none_match, headers["ETag"]):
            return Response(status_code=304, headers=headers)
        if format == "json":
            calendar = Calendar.from_ical(data)
            zone = resolve_timezone(event_zone_name(master_event(calendar)) or default_timezone_name())
            return JSONResponse(event_to_json(owner, calendar_name, path, data, zone), headers=headers)
        return PlainTextResponse(data.decode("utf-8"), media_type="text/calendar", headers=headers)

    @app.patch(
        "/api/calendars/{owner}/{calendar_name}/{uid}",
        dependencies=[Depends(require_api_key)],
        response_model=EventPatchResponse,
        responses=error_responses(400, 404, 409, 412),
        summary="Change some fields of an event",
    )
    def api_patch_event(
        response: Response,
        owner: str,
        calendar_name: str,
        uid: str,
        payload: EventPatch,
        dry_run: bool = Query(False),
        if_match: str | None = Header(None, description="Recommended: the ETag you last read (412 if it changed)."),
    ) -> dict[str, Any]:
        """Omitted fields stay as they are; null removes a field. Changing `start` keeps the
        duration unless `end`/`duration` is given, and moves EXDATEs and overrides with the
        series. Properties the JSON view does not model (X- properties, attendees, attachments)
        are preserved. Applies to the whole series; edit single instances with `add_exdates` or PUT.
        """
        owner = validate_segment(owner, "owner")
        calendar_name = validate_segment(calendar_name, "calendar")
        uid = validate_segment(uid, "uid")
        result = patch_json_event(owner, calendar_name, uid, payload, if_match, dry_run)
        response.headers["ETag"] = result["etag"]
        return result

    @app.delete(
        "/api/calendars/{owner}/{calendar_name}/{uid}",
        dependencies=[Depends(require_api_key)],
        responses=error_responses(400, 412),
        summary="Delete an event and its managed attachments",
    )
    def api_delete_event(
        owner: str,
        calendar_name: str,
        uid: str,
        if_match: str | None = Header(None, description="Only delete if the current ETag matches (412 otherwise)."),
    ) -> JSONResponse:
        """Returns {"deleted": false} for an unknown UID; use .../history to tell "deleted" from "never existed"."""
        owner = validate_segment(owner, "owner")
        calendar_name = validate_segment(calendar_name, "calendar")
        uid = validate_segment(uid, "uid")
        existed = delete_event(owner, calendar_name, uid, if_match)
        return JSONResponse({"deleted": existed})

    @app.get(
        "/api/calendars/{owner}/{calendar_name}/{uid}/history",
        dependencies=[Depends(require_api_key)],
        response_model=HistoryResponse,
        responses=error_responses(400, 410),
        summary="Change history of one event",
    )
    def api_event_history(
        request: Request,
        response: Response,
        owner: str,
        calendar_name: str,
        uid: str,
        limit: int = Query(DEFAULT_LIST_LIMIT, ge=1, le=MAX_LIST_LIMIT),
        cursor: str | None = Query(None),
    ) -> dict[str, Any]:
        """Append-only record of creations, updates and deletions since the journal was introduced.

        An empty list for an unknown UID means the server never saw it.
        """
        owner = validate_segment(owner, "owner")
        calendar_name = validate_segment(calendar_name, "calendar")
        uid = validate_segment(uid, "uid")
        with storage_lock():
            journal_sync([(owner, calendar_name)], "external")
            journal_id = journal.journal_id_value()
            after = decode_change_token(cursor, journal_id, "cursor")
            rows, has_more, _current, _ = journal.changes(after, owner, calendar_name, uid, limit)
        next_cursor = encode_change_token(journal_id, rows[-1]["seq"]) if has_more else None
        response.headers.update(next_link(request, "cursor", next_cursor))
        return {
            "owner": owner,
            "calendar": calendar_name,
            "uid": uid,
            "items": [change_entry(row) for row in rows],
            "next_cursor": next_cursor,
            "truncated": has_more,
        }

    @app.post(
        "/api/calendars/{owner}/{calendar_name}/{uid}/attachments",
        dependencies=[Depends(require_api_key)],
        responses=error_responses(400, 404, 413),
        summary="Upload an attachment",
    )
    async def api_upload_attachment(
        request: Request,
        owner: str,
        calendar_name: str,
        uid: str,
        file: UploadFile = File(...),
    ) -> JSONResponse:
        """Adds an ATTACH;VALUE=URI property to the event. Responds with the event's new ETag."""
        owner = validate_segment(owner, "owner")
        calendar_name = validate_segment(calendar_name, "calendar")
        uid = validate_segment(uid, "uid")
        record, etag = await store_uploaded_attachment(request, owner, calendar_name, uid, file)
        return JSONResponse({"attachment": record}, headers={"ETag": etag})

    @app.get(
        "/api/calendars/{owner}/{calendar_name}/{uid}/attachments",
        dependencies=[Depends(require_api_key)],
        response_model=AttachmentListResponse,
        responses=error_responses(400, 404),
        summary="List an event's attachments",
    )
    def api_list_attachments(owner: str, calendar_name: str, uid: str) -> dict[str, Any]:
        """Managed uploads plus any other ATTACH references found in the event.

        `in_event` and `file_present` expose drift between the ICS and stored files.
        """
        owner = validate_segment(owner, "owner")
        calendar_name = validate_segment(calendar_name, "calendar")
        uid = validate_segment(uid, "uid")
        return list_event_attachments(owner, calendar_name, uid)

    @app.get(
        "/api/calendars/{owner}/{calendar_name}/{uid}/attachments/{attachment_id}",
        dependencies=[Depends(require_api_key)],
        responses={
            200: {"description": "The attachment bytes.", "content": {"application/octet-stream": {}}},
            **error_responses(400, 404),
        },
        response_class=FileResponse,
        summary="Download an attachment",
    )
    def api_download_attachment(owner: str, calendar_name: str, uid: str, attachment_id: str) -> FileResponse:
        owner = validate_segment(owner, "owner")
        calendar_name = validate_segment(calendar_name, "calendar")
        uid = validate_segment(uid, "uid")
        record = find_attachment_record(owner, calendar_name, uid, attachment_id)
        path = attachment_file(record)
        if path is None or not path.is_file():
            raise HTTPException(status_code=404, detail="Attachment file is missing")
        return FileResponse(
            path,
            media_type=safe_content_type(record.get("content_type")),
            filename=str(record.get("filename") or "attachment.bin"),
            headers={
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": "default-src 'none'; sandbox",
                "Cache-Control": "private, no-store",
            },
        )

    @app.delete(
        "/api/calendars/{owner}/{calendar_name}/{uid}/attachments/{attachment_id}",
        dependencies=[Depends(require_api_key)],
        response_model=AttachmentDeleteResult,
        responses=error_responses(400, 404, 412),
        summary="Delete an attachment",
    )
    def api_delete_attachment(
        response: Response,
        owner: str,
        calendar_name: str,
        uid: str,
        attachment_id: str,
        if_match: str | None = Header(None, description="ETag the event must currently have."),
    ) -> dict[str, Any]:
        """Removes the file, its index record, and the matching ATTACH property in the event."""
        owner = validate_segment(owner, "owner")
        calendar_name = validate_segment(calendar_name, "calendar")
        uid = validate_segment(uid, "uid")
        etag = delete_event_attachment(owner, calendar_name, uid, attachment_id, if_match)
        response.headers["ETag"] = etag
        return {"deleted": True, "id": attachment_id, "etag": etag}

    @app.post(
        "/api/batch",
        dependencies=[Depends(require_api_key)],
        response_model=BatchResponse,
        responses=batch_error_responses(400, 404, 409, 412, 413),
        summary="Apply several puts and deletes atomically",
    )
    async def api_batch(payload: BatchRequest) -> JSONResponse:
        """All operations are validated and their preconditions checked first; then
        either every operation is applied or none is. On failure the HTTP status is
        that of the first failing operation, `failed_index` points at it, and
        `applied` is false. Operations run in order, so a later operation sees the
        effect of an earlier one on the same UID.
        """
        if not payload.atomic:
            raise HTTPException(status_code=400, detail="Only atomic batches are supported; omit atomic or set it to true")
        if len(payload.operations) > MAX_BATCH_OPERATIONS:
            raise HTTPException(status_code=400, detail=f"At most {MAX_BATCH_OPERATIONS} operations per batch")
        ops = [
            BatchOp(
                op=item.op,
                owner=item.owner,
                calendar=item.calendar,
                uid=item.uid,
                ics=item.ics.encode("utf-8") if item.ics is not None else None,
                if_match=item.if_match,
                if_none_match=item.if_none_match,
            )
            for item in payload.operations
        ]
        status, body = await run_in_threadpool(
            execute_batch, ops, dry_run=payload.dry_run, source="batch", max_ics_bytes=limits["ics"]
        )
        return JSONResponse(body, status_code=status)

    @app.get(
        "/api/changes",
        dependencies=[Depends(require_api_key)],
        response_model=ChangesResponse,
        responses=error_responses(400, 410),
        summary="Change feed",
    )
    def api_list_changes(
        request: Request,
        response: Response,
        since: str | None = Query(None, description="next_token from an earlier call. Omit to read from the beginning."),
        owner: str | None = Query(None),
        calendar: str | None = Query(None),
        limit: int = Query(DEFAULT_LIST_LIMIT, ge=1, le=MAX_LIST_LIMIT),
    ) -> dict[str, Any]:
        """Creations, updates and deletions in commit order, including changes made
        by CalDAV clients (source `external`, detected when the feed is read).
        A token from a different journal returns 410: resync from scratch.
        """
        if owner is not None:
            owner = validate_segment(owner, "owner")
        if calendar is not None:
            calendar = validate_segment(calendar, "calendar")
            if owner is None:
                raise HTTPException(status_code=400, detail="calendar requires owner")
        with storage_lock():
            scopes = [(owner, calendar)] if owner and calendar else None
            if scopes is None:
                with journal.connect() as conn:
                    scopes = journal.all_scopes(conn, owner)
            journal_sync(scopes, "external")
            journal_id = journal.journal_id_value()
            after = decode_change_token(since, journal_id, "since")
            rows, has_more, current, _ = journal.changes(after, owner, calendar, None, limit)
        if after > current:
            raise HTTPException(status_code=410, detail="since is ahead of this journal; start a full resync")
        next_seq = rows[-1]["seq"] if has_more else max(current, after)
        next_token = encode_change_token(journal_id, next_seq)
        if has_more:
            response.headers.update(next_link(request, "since", next_token))
        warnings = []
        if journal_failures["count"]:
            warnings.append(
                f"The change journal failed {journal_failures['count']} time(s), last at {journal_failures['last_at']} "
                f"({journal_failures['last_error']}); those writes are recorded later with source `external`."
            )
        return {"changes": [change_entry(row) for row in rows], "next_token": next_token, "truncated": has_more, "warnings": warnings}

    @app.get(
        "/api/export",
        dependencies=[Depends(require_api_key)],
        responses={
            200: {
                "description": "text/calendar bundle (format=ics) or a zip backup (format=zip).",
                "content": {"text/calendar": {"schema": {"type": "string"}}, "application/zip": {}},
            },
            **error_responses(400, 404),
        },
        summary="Export or back up calendars",
        response_class=Response,
    )
    def api_export_calendars(
        owner: str | None = Query(None),
        calendar: str | None = Query(None),
        format: Literal["ics", "zip"] = Query("ics"),
        include_attachments: bool = Query(True, description="zip only: include attachment files."),
    ) -> Response:
        """format=ics: one VCALENDAR with every component of one calendar (owner and
        calendar required); ATTACH properties keep their URIs.
        format=zip: byte-exact event files, props, a calendar.ics bundle per calendar,
        attachment files, and a manifest with SHA-256 digests. owner/calendar narrow it.
        """
        if owner is not None:
            owner = validate_segment(owner, "owner")
        if calendar is not None:
            calendar = validate_segment(calendar, "calendar")
        if format == "ics":
            if owner is None or calendar is None:
                raise HTTPException(status_code=400, detail="format=ics requires owner and calendar")
            require_calendar(owner, calendar)
            with storage_lock():
                bundle, count, skipped = build_export_calendar(owner, calendar)
            headers = {
                "Content-Disposition": f'attachment; filename="{owner}-{calendar}.ics"',
                "Content-Digest": "sha-256=:" + base64.b64encode(hashlib.sha256(bundle).digest()).decode("ascii") + ":",
                "X-Event-Count": str(count),
                "X-Skipped-Items": str(len(skipped)),
                "Cache-Control": "private, no-store",
            }
            return Response(bundle, media_type="text/calendar; charset=utf-8", headers=headers)
        if calendar is not None and owner is None:
            raise HTTPException(status_code=400, detail="calendar requires owner")
        if owner is not None and calendar is not None:
            require_calendar(owner, calendar)
        archive, count = build_export_zip(owner, calendar, include_attachments)
        name = "-".join(part for part in ("pocket-caldav", owner, calendar) if part)
        return FileResponse(
            archive,
            media_type="application/zip",
            filename=f"{name}.zip",
            headers={"X-Calendar-Count": str(count), "Cache-Control": "private, no-store"},
            background=BackgroundTask(delete_file_quietly, archive),
        )

    @app.post(
        "/api/restore",
        dependencies=[Depends(require_api_key)],
        responses=error_responses(400, 404, 409, 413),
        openapi_extra={"requestBody": {"required": True, "content": {"application/zip": {"schema": {"type": "string", "format": "binary"}}}}},
        summary="Restore a zip backup",
    )
    async def api_restore_backup(
        request: Request,
        owner: str | None = Query(None, description="Only restore this owner's calendars."),
        calendar: str | None = Query(None, description="Only restore this calendar (requires owner)."),
        replace: bool = Query(False, description="Overwrite calendars that already have events, making them identical to the backup."),
        dry_run: bool = Query(False, description="Verify the archive and report what would change."),
    ) -> dict[str, Any]:
        """Body: the archive from GET /api/export?format=zip. Every file is checked against the
        SHA-256 in manifest.json before anything is written. Event files are restored
        byte-for-byte (duplicate UIDs included), together with calendar properties and the
        attachments the archive contains. Calendars that already have events are refused
        (409) unless replace=true.
        """
        if owner is not None:
            owner = validate_segment(owner, "owner")
        if calendar is not None:
            calendar = validate_segment(calendar, "calendar")
            if owner is None:
                raise ApiError(400, "missing_owner", "calendar requires owner")
        upload = export_temp_file("restore-")
        try:
            with upload.open("wb") as handle:
                async for chunk in request.stream():
                    handle.write(chunk)
            if upload.stat().st_size == 0:
                raise ApiError(400, "invalid_backup", "Request body must be the zip archive")
            return await run_in_threadpool(
                restore_backup,
                upload,
                owner=owner,
                calendar_name=calendar,
                replace=replace,
                dry_run=dry_run,
                max_member_bytes=max(limits["request"], limits["attachment"]) * 4,
            )
        finally:
            delete_file_quietly(upload)

    @app.post(
        "/api/validate",
        dependencies=[Depends(require_api_key)],
        response_model=ValidateResponse,
        responses=error_responses(413),
        summary="Validate an event without storing it",
    )
    def api_validate_event(payload: ValidateRequest) -> dict[str, Any]:
        """Checks line syntax and folding, component nesting, UID/DTSTAMP/DTSTART,
        DTEND/DURATION consistency, RRULE parsing, TZIDs that are neither embedded
        nor IANA names (an IANA TZID without a VTIMEZONE only warns),
        EXDATEs that miss every occurrence, and whether CalDAV clients can load it.
        PUT only rejects input it cannot store faithfully; see `errors` for the rest.
        """
        data = payload.ics.encode("utf-8")
        if len(data) > limits["ics"]:
            raise HTTPException(status_code=413, detail=f"ICS too large. Limit is {limits['ics']} bytes.")
        return validate_ics(data, payload.uid)

    @app.get(
        "/api/dav-info",
        dependencies=[Depends(require_api_key)],
        summary="How CalDAV clients connect",
    )
    def api_dav_info(request: Request) -> dict[str, Any]:
        """Discovery document for automation. The management X-API-Key is not accepted
        by CalDAV endpoints; they use HTTP Basic with a per-user password.
        """
        base = public_base_url(request)
        return {
            "dav_base_url": f"{base}/",
            "well_known": f"{base}/.well-known/caldav",
            "authentication": {
                "scheme": "Basic",
                "credentials": "Per-user CalDAV password (bcrypt htpasswd), managed with `python server.py cli` or CALDAV_USERS.",
                "api_key_accepted": False,
                "rights": "owner_only: a user can only read and write calendars under /<user>/.",
            },
            "supported_reports": ["calendar-query", "calendar-multiget", "sync-collection", "principal-property-search"],
            "calendars": [
                {"owner": item["owner"], "calendar": item["calendar"], "url": f"{base}{item['path']}"}
                for item in list_calendars()
            ],
            "management_api": {
                "etag": "Management ETags hash the stored file bytes and differ from the CalDAV getetag of the same event.",
                "change_feed": "/api/changes",
            },
        }

    @app.post(
        "/api/cleanup",
        dependencies=[Depends(require_api_key)],
        response_model=CleanupResult,
        response_model_exclude_none=True,
        responses=error_responses(400),
        summary="Run attachment cleanup now (destructive)",
    )
    def api_cleanup_attachments(
        confirm: bool = Query(False, description="Required to actually delete."),
        dry_run: bool = Query(False, description="List what would be deleted without deleting."),
    ) -> dict[str, Any]:
        """Deletes managed attachment files (and the ATTACH reference in their event) when
        the event has ended (for a series: its last instance), the event no longer exists,
        or the attachment is older than ATTACHMENT_TTL_DAYS. Events themselves are never
        deleted. The same job runs automatically every CLEANUP_INTERVAL_SECONDS, so this
        only runs it early. It is idempotent. Pass dry_run=true to preview or confirm=true
        to delete; a bare call is refused with 400.
        """
        if dry_run:
            return cleanup_attachments(cleaner.ttl_days, dry_run=True)
        if not confirm:
            raise HTTPException(
                status_code=400,
                detail="Cleanup deletes attachment files. Pass dry_run=true to preview or confirm=true to run it.",
            )
        return cleanup_attachments(cleaner.ttl_days)

    if web_ui_enabled():
        register_web_routes(app)

    @app.api_route("/api/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"], include_in_schema=False)
    def api_unknown(path: str) -> None:
        # Without this, unknown /api paths would fall through to the CalDAV server.
        raise ApiError(404, "unknown_endpoint", f"No endpoint {path!r} for this method",
                       hint="GET /api/guide lists the common calls; GET /openapi.json has all of them.")

    for route in app.routes:
        if isinstance(route, APIRoute) and not route.tags:
            route.tags = [route_tag(route.path)]

    ATTACHMENTS_DIR.mkdir(parents=True, exist_ok=True)
    app.mount("/attachments", AttachmentStaticFiles(directory=ATTACHMENTS_DIR), name="attachments")

    if web_ui_enabled():
        app.mount(WEB_PREFIX, WebStaticFiles(directory=WEB_DIR, html=True), name="web")

    from radicale import application as radicale_application

    app.mount("/", WSGIMiddleware(radicale_application))
    app.state.generated_api_key = api_key
    return app


app = None if __name__ == "__main__" else create_app()


def main() -> None:
    import uvicorn

    parser = argparse.ArgumentParser(description="Pocket CalDAV")
    subparsers = parser.add_subparsers(dest="command")
    subparsers.add_parser("serve", help="Run the CalDAV and management API server")
    subparsers.add_parser("cli", help="Open the guided server setup CLI")
    args = parser.parse_args()

    if args.command == "cli":
        run_cli()
        return

    global app
    if app is None:
        app = create_app()
    host = os.environ.get("HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", "5232"))
    uvicorn.run(app, host=host, port=port, reload=False)


if __name__ == "__main__":
    main()
