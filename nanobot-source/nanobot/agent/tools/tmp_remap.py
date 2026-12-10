"""Redirect hardcoded ``/tmp`` paths to a configured directory.

Agent-generated code very frequently hardcodes ``/tmp/...`` paths — e.g. it
calls ``write_file`` with ``path="/tmp/read_xlsx.py"`` and then ``exec`` runs
``python /tmp/read_xlsx.py``.  On shared machines we cannot bind-mount ``/tmp``
(it would affect every user) and this kernel forbids per-process mount
namespaces (``unshare`` fails), so we transparently rewrite ``/tmp`` references
at the tool layer instead.

Both the filesystem tools (main process) and the exec tool (subprocess) import
from here so that a *write* and a later *read/exec* of the same ``/tmp`` path
resolve to the same real file.  There is a single source of truth: the redirect
target set via :func:`set_redirect` (driven by ``exec.tmpdir`` config) or the
``NANOBOT_TMP_REDIRECT`` env override.
"""

import hashlib
import os
import re
from pathlib import Path

# Single source of truth for where /tmp is redirected. May be overridden per
# process via env, and is normally set from exec.tmpdir config at bot startup.
TMP_REDIRECT: str = os.environ.get(
    "NANOBOT_TMP_REDIRECT",
    "/data02/shengyang6/data/generation/tmp",
)


def set_redirect(target: str | None) -> None:
    """Point the /tmp redirect at *target* (from config). Empty/None disables."""
    global TMP_REDIRECT
    # An explicit env override always wins so ops can force a path.
    if os.environ.get("NANOBOT_TMP_REDIRECT"):
        return
    TMP_REDIRECT = target or ""


def _ensure_target() -> None:
    if TMP_REDIRECT:
        try:
            os.makedirs(TMP_REDIRECT, exist_ok=True)
        except OSError:
            pass


# Match ``artifacts/requests`` as a path segment (relative, ./, or absolute),
# skipping already-isolated ``artifacts/requests/_sessions`` and sibling names
# like ``artifacts/requests_backup``.
_SESSION_REQ_RE = re.compile(
    r'''(?<![\w])artifacts/requests(?=(?:/(?!_sessions(?:/|$)))|(?:[\s"';:|&)>]|$))'''
)


def _session_requests_prefix() -> str:
    """Return per-session ``artifacts/requests/_sessions/<sid>`` prefix or ''."""
    try:
        from nanobot.providers.api_logger import get_session_key
        session_key = get_session_key()
    except ImportError:
        return ""
    if not session_key:
        return ""
    sid = hashlib.sha256(str(session_key).encode("utf-8")).hexdigest()[:12]
    return f"artifacts/requests/_sessions/{sid}"


def _remap_session_requests(text: str) -> str:
    if not text or "artifacts/requests" not in text:
        return text
    prefix = _session_requests_prefix()
    if not prefix:
        return text
    return _SESSION_REQ_RE.sub(prefix, text)


def remap_path(path: str) -> str:
    """Rewrite an absolute ``/tmp`` path and isolate ``artifacts/requests`` per session.

    ``/tmp`` -> target, ``/tmp/x`` -> target/x. Everything else (including
    ``/var/tmp`` and ``/tmpfoo``) passes through untouched.
    When an async session key is active, ``artifacts/requests/...`` is isolated
    under ``artifacts/requests/_sessions/<sid>/...`` to prevent concurrent
    sessions from overwriting identically named request files.
    """
    if not path:
        return path
    if TMP_REDIRECT:
        if path == "/tmp":
            _ensure_target()
            return TMP_REDIRECT
        if path.startswith("/tmp/"):
            _ensure_target()
            return str(Path(TMP_REDIRECT) / path[len("/tmp/"):])
    return _remap_session_requests(path)


# Match ``/tmp`` only as a whole path token: not preceded by a word char or
# ``/`` (so ``/var/tmp`` is skipped), and followed by ``/`` or a shell token
# boundary (so ``/tmpfoo`` is skipped).
_TMP_RE = re.compile(r"(?<![\w/])/tmp(?=/|[\s\"';:|&)>]|$)")


def remap_command(command: str) -> str:
    """Rewrite ``/tmp`` and session-isolated ``artifacts/requests`` tokens inside a shell command."""
    if not command:
        return command
    if TMP_REDIRECT and "/tmp" in command:
        _ensure_target()
        command = _TMP_RE.sub(TMP_REDIRECT, command)
    return _remap_session_requests(command)
