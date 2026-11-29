"""Logging handler that keeps warnings and errors in the ErrorLog table.

Configured in settings.LOGGING. It never raises: if writing fails, the record
still reaches the console handler (Vercel's runtime logs).
"""
import datetime
import logging
import threading
import time
import traceback

RETENTION_DAYS = 30
CLEANUP_EVERY = 3600  # seconds, per server instance
REPEAT_WINDOW = 60  # the same message from the same path is stored once per minute
MAX_MESSAGE = 2000


class RequestErrorsOnly(logging.Filter):
    """django.request also logs every 4xx (404 from bots, 400 from invalid forms):
    keep only server errors. CSRF failures come through django.security.csrf."""

    def filter(self, record):
        if record.name == "django.request":
            return (getattr(record, "status_code", None) or 500) >= 500
        return True


class DatabaseHandler(logging.Handler):
    _state = threading.local()
    _lock = threading.Lock()
    _recent = {}
    _last_cleanup = 0.0

    def emit(self, record):
        if getattr(self._state, "busy", False):
            return  # a log written while saving a log entry
        self._state.busy = True
        try:
            self._store(record)
        except Exception:
            self.handleError(record)
        finally:
            self._state.busy = False

    def _repeated(self, key, now):
        with self._lock:
            if now - self._recent.get(key, 0) < REPEAT_WINDOW:
                return True
            if len(self._recent) > 500:
                self._recent.clear()
            self._recent[key] = now
            return False

    def _store(self, record):
        from django.db import connection

        if connection.in_atomic_block and connection.needs_rollback:
            return  # the transaction is broken; the console handler has the record
        from .models import ErrorLog

        request = getattr(record, "request", None)
        meta = getattr(request, "META", {}) or {}
        path = (request.get_full_path() if request is not None else "")[:500]
        message = record.getMessage()[:MAX_MESSAGE]
        now = time.monotonic()
        if self._repeated((record.name, message[:200], path), now):
            return
        user = getattr(request, "user", None)
        ErrorLog.objects.create(
            level=record.levelname[:10],
            logger=record.name[:100],
            message=message,
            traceback="".join(traceback.format_exception(*record.exc_info)) if record.exc_info else "",
            path=path,
            method=(getattr(request, "method", "") or "")[:10],
            status_code=getattr(record, "status_code", None),
            user=user if getattr(user, "is_authenticated", False) else None,
            user_agent=meta.get("HTTP_USER_AGENT", "")[:300],
            request_id=meta.get("HTTP_X_VERCEL_ID", "")[:100],
        )
        self._cleanup(now)

    def _cleanup(self, now):
        if now - DatabaseHandler._last_cleanup < CLEANUP_EVERY:
            return
        DatabaseHandler._last_cleanup = now
        from django.utils import timezone

        from .models import ErrorLog

        ErrorLog.objects.filter(
            created_at__lt=timezone.now() - datetime.timedelta(days=RETENTION_DAYS)
        ).delete()
