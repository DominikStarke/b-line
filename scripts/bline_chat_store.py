# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 nxtlvltech. B-Line, built on Niluthon's Xenithium; Apache-2.0 (see LICENSE, NOTICE).
#
# bline_chat_store.py - Atomic disk store for B-Line built-in chat history and presets.
# Python 3 standard library only; works under `python3 -I` via importlib.util.
#
# Storage layout under $BLINE_HOME (default ~/.local/share/bline):
#   $BLINE_HOME/chats/             (0700) - one atomic JSON file per conversation (<id>.json, 0600)
#   $BLINE_HOME/chats/conflicts/   (0700) - revision-conflict backups (<id>.conflict-<ts>-rev<n>.json, 0600)
#   $BLINE_HOME/chats/media/       (0700) - reserved for Task 2 SHA-256 media cache (<sha256>.<ext>, 0600)
#   $BLINE_HOME/presets.json       (0600) - custom user presets (system prompts + sampling controls)
#
# Ideas adapted from Niko1221's Strata (MIT): atomic file-per-chat persistence with revision
# conflict backups (chat-store.mjs) and the SHA-256 media subdirectory contract (chat-uploads.mjs).
#
# Security guarantees:
#   - Zero threads, zero disk I/O until a store method is called; dirs are created lazily on write only.
#   - Strict chat/preset ID validation (ASCII alnum/dash/underscore, max 64 chars, no dots/slashes/reserved names).
#   - Fail-closed dir_fd + O_NOFOLLOW + O_NONBLOCK + fstat(S_ISREG) on every open/write/delete so symlinks,
#     path traversal, FIFOs, and devices can never escape $BLINE_HOME/chats/ or hang the server.
#   - Atomic temp-file (O_CREAT|O_EXCL|O_NOFOLLOW, 0600) + fsync(file) + os.replace + fsync(dir),
#     with guaranteed temp-file cleanup on failure.
#   - Strict payload and field size caps; optional active API key redaction and export path/secret scrubbing.

import copy
import errno
import json
import math
import os
import re
import secrets
import stat
import sys
import threading
import time

sys.dont_write_bytecode = True

SCHEMA_VERSION = 1

MAX_CHAT_BODY_BYTES = 2 * 1024 * 1024       # 2 MiB per conversation file / PUT body
MAX_PRESETS_BODY_BYTES = 256 * 1024         # 256 KiB for presets.json
MAX_CHATS = 500
MAX_MESSAGES_PER_CHAT = 400
MAX_TITLE_LEN = 120
MAX_SYSTEM_PROMPT_LEN = 32768
MAX_MESSAGE_CONTENT_LEN = 262144
MAX_REASONING_LEN = 262144
MAX_STATS_LEN = 512
MAX_PRESETS = 100
MAX_PRESET_NAME_LEN = 80
MAX_SEARCH_QUERY_LEN = 200
MAX_CONFLICT_BACKUPS_PER_CHAT = 5
MAX_ATTACHMENTS_PER_MSG = 8

_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_MEDIA_NAME_RE = re.compile(r"^[0-9a-f]{64}\.(png|jpg|jpeg|webp)$")
_RESERVED_IDS = frozenset({"conflicts", "media", "presets", "index", "tmp", "new", "export", "import"})
_ALLOWED_ROLES = frozenset({"user", "assistant", "tool"})
_ALLOWED_EFFORTS = frozenset({"off", "on", "low", "medium", "high", "xhigh"})

_BEARER_RE = re.compile(r"(Authorization\s*:\s*Bearer\s+)[^\s\"'`]+", re.IGNORECASE)
_BEARER_SHORT_RE = re.compile(r"\b(Bearer\s+)[A-Za-z0-9._~+/=-]{8,}\b")
_SK_TOKEN_RE = re.compile(r"\b(?:sk|bline|ghp|gho|hf)_[A-Za-z0-9_-]{12,}\b")
_UNIX_HOME_RE = re.compile(r"/(?:home|Users)/[^/\s\"'`]+(?:/[^\s\"'`]*)?")
_WIN_HOME_RE = re.compile(r"[A-Za-z]:\\Users\\[^\\\s\"'`]+(?:\\[^\s\"'`]*)?")

BUILTIN_PRESETS = (
    {
        "id": "default",
        "name": "Default",
        "builtin": True,
        "system_prompt": "",
        "temperature": None,
        "top_p": None,
        "max_tokens": None,
        "reasoning_effort": None,
    },
    {
        "id": "concise",
        "name": "Concise",
        "builtin": True,
        "system_prompt": (
            "Be concise and direct. Give the answer first, then brief supporting detail only if needed."
        ),
        "temperature": 0.4,
        "top_p": 0.9,
        "max_tokens": None,
        "reasoning_effort": None,
    },
    {
        "id": "coding",
        "name": "Coding",
        "builtin": True,
        "system_prompt": (
            "You are a careful software engineer. Write clear, minimal, correct code with explicit "
            "edge-case handling and concrete verification steps."
        ),
        "temperature": 0.2,
        "top_p": 0.9,
        "max_tokens": None,
        "reasoning_effort": None,
    },
    {
        "id": "reviewer",
        "name": "Reviewer",
        "builtin": True,
        "system_prompt": (
            "You are an independent code and design reviewer. Focus on bugs, security flaws, "
            "edge cases, and regressions first; cite exact locations and propose minimal fixes."
        ),
        "temperature": 0.2,
        "top_p": 0.9,
        "max_tokens": None,
        "reasoning_effort": None,
    },
)
BUILTIN_PRESET_IDS = frozenset(p["id"] for p in BUILTIN_PRESETS)


class StoreError(Exception):
    """Base error carrying an HTTP status and OpenAI-style error type."""

    def __init__(self, message, status=400, error_type="invalid_request_error", extra=None):
        super().__init__(message)
        self.message = str(message)
        self.status = int(status)
        self.error_type = str(error_type)
        self.extra = dict(extra or {})


class StoreSecurityError(StoreError):
    """Raised when a symlink, path escape, or unsafe file type is encountered."""

    def __init__(self, message):
        super().__init__(message, status=403, error_type="security_error")


class StoreNotFoundError(StoreError):
    def __init__(self, message="not found"):
        super().__init__(message, status=404, error_type="NotFoundError")


class StoreConflictError(StoreError):
    def __init__(self, message, current=None, conflict_backup=None):
        extra = {}
        if current is not None:
            extra["current"] = current
        if conflict_backup is not None:
            extra["conflict_backup"] = conflict_backup
        super().__init__(message, status=409, error_type="conflict", extra=extra)


class StoreLimitError(StoreError):
    def __init__(self, message):
        super().__init__(message, status=413, error_type="invalid_request_error")


def default_bline_home():
    """Default $BLINE_HOME directory (~/.local/share/bline)."""
    return os.environ.get("BLINE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "share", "bline")


def is_valid_id(value):
    """True when value is a safe, single-segment ASCII identifier for a chat or preset."""
    if not isinstance(value, str):
        return False
    if value.lower() in _RESERVED_IDS:
        return False
    return _ID_RE.fullmatch(value) is not None


def is_valid_media_filename(name):
    """True when name is a valid SHA-256 media cache filename (<64-hex>.<ext>), for Task 2 hookup."""
    return isinstance(name, str) and _MEDIA_NAME_RE.fullmatch(name) is not None


def new_chat_id():
    return "c-%d-%s" % (int(time.time() * 1000), secrets.token_hex(4))


def redact_text(text, api_key=None, strip_paths=False):
    """Strip control bytes (except tab/newline), redact active API key, and optionally scrub tokens/paths."""
    if not isinstance(text, str):
        return ""
    out = text
    if api_key and isinstance(api_key, str) and len(api_key) >= 4:
        out = out.replace(api_key, "(redacted)")
    if strip_paths:
        out = _BEARER_RE.sub(r"\1(redacted)", out)
        out = _BEARER_SHORT_RE.sub(r"\1(redacted)", out)
        out = _SK_TOKEN_RE.sub("(redacted)", out)
        out = _UNIX_HOME_RE.sub("<path>", out)
        out = _WIN_HOME_RE.sub("<path>", out)
    return out


def _clean_str(val, max_len, field_name, api_key=None, allow_newlines=True):
    if val is None:
        return ""
    if not isinstance(val, str):
        raise StoreError("%s must be a string" % field_name, status=400)
    if "\x00" in val:
        raise StoreError("%s must not contain null bytes" % field_name, status=400)
    if len(val) > max_len:
        raise StoreLimitError("%s exceeds maximum length (%d)" % (field_name, max_len))
    s = redact_text(val, api_key=api_key, strip_paths=False)
    if not allow_newlines:
        s = re.sub(r"[\r\n\t]+", " ", s).strip()
    return s


def _clean_float(val, lo, hi, field_name, strict_lo=False):
    if val is None or val == "":
        return None
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise StoreError("%s must be a number or null" % field_name, status=400)
    f = float(val)
    if not math.isfinite(f):
        raise StoreError("%s must be finite" % field_name, status=400)
    if (strict_lo and f <= lo) or (not strict_lo and f < lo) or f > hi:
        raise StoreError("%s out of range (%s..%s)" % (field_name, lo, hi), status=400)
    return round(f, 4)


def _clean_int(val, lo, hi, field_name):
    if val is None or val == "":
        return None
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise StoreError("%s must be an integer or null" % field_name, status=400)
    f = float(val)
    if not math.isfinite(f) or int(f) != f:
        raise StoreError("%s must be an integer" % field_name, status=400)
    i = int(f)
    if i < lo or i > hi:
        raise StoreError("%s out of range (%d..%d)" % (field_name, lo, hi), status=400)
    return i


def _clean_effort(val):
    if val is None or val == "":
        return None
    if not isinstance(val, str) or val not in _ALLOWED_EFFORTS:
        raise StoreError("invalid reasoning_effort", status=400)
    return val


def _clean_params(raw):
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise StoreError("params must be a JSON object", status=400)
    return {
        "reasoning_effort": _clean_effort(raw.get("reasoning_effort")),
        "temperature": _clean_float(raw.get("temperature"), 0.0, 2.0, "temperature"),
        "top_p": _clean_float(raw.get("top_p"), 0.0, 1.0, "top_p", strict_lo=True),
        "max_tokens": _clean_int(raw.get("max_tokens"), 1, 1048576, "max_tokens"),
    }


def _clean_attachments(raw, api_key=None):
    """Sanitize attachment metadata (Task 2 hook: never stores raw base64 data URLs on disk)."""
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise StoreError("attachments must be a list", status=400)
    if len(raw) > MAX_ATTACHMENTS_PER_MSG:
        raise StoreLimitError("too many attachments on one message (max %d)" % MAX_ATTACHMENTS_PER_MSG)
    out = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        kind = item.get("kind")
        if kind not in ("image", "text"):
            continue
        rec = {"kind": kind}
        if isinstance(item.get("name"), str):
            rec["name"] = _clean_str(item.get("name"), 160, "attachment.name", api_key=api_key, allow_newlines=False)
        if isinstance(item.get("mime"), str):
            rec["mime"] = _clean_str(item.get("mime"), 64, "attachment.mime", allow_newlines=False)
        if isinstance(item.get("size"), int) and not isinstance(item.get("size"), bool) and item["size"] >= 0:
            rec["size"] = min(item["size"], 64 * 1024 * 1024)
        if kind == "image" and is_valid_media_filename(item.get("media_file")):
            rec["media_file"] = item["media_file"]
        if isinstance(item.get("sha256"), str) and re.fullmatch(r"[0-9a-f]{64}", item["sha256"]):
            rec["sha256"] = item["sha256"]
        out.append(rec)
    return out


def _clean_usage(raw):
    if not isinstance(raw, dict):
        return None
    out = {}
    for k in ("prompt_tokens", "completion_tokens", "total_tokens"):
        v = raw.get(k)
        if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and v >= 0:
            out[k] = int(v)
    return out or None


def _clean_message(raw, idx, api_key=None):
    if not isinstance(raw, dict):
        raise StoreError("message %d must be an object" % idx, status=400)
    role = raw.get("role")
    if role not in _ALLOWED_ROLES:
        raise StoreError("message %d has unsupported role" % idx, status=400)
    mid = raw.get("id")
    if not isinstance(mid, str) or not _ID_RE.fullmatch(mid):
        mid = "m-%d" % (idx + 1)
    content = _clean_str(raw.get("content", ""), MAX_MESSAGE_CONTENT_LEN, "message.content", api_key=api_key)
    created_at = raw.get("created_at")
    if isinstance(created_at, (int, float)) and not isinstance(created_at, bool) and math.isfinite(created_at):
        ts = float(created_at)
    else:
        ts = time.time()
    msg = {
        "id": mid,
        "role": role,
        "content": content,
        "created_at": round(ts, 3),
    }
    if raw.get("had_image") is True or raw.get("hadImage") is True:
        msg["had_image"] = True
    attachments = _clean_attachments(raw.get("attachments"), api_key=api_key)
    if attachments:
        msg["attachments"] = attachments
    if role == "assistant":
        reasoning = _clean_str(raw.get("reasoning", ""), MAX_REASONING_LEN, "message.reasoning", api_key=api_key)
        if reasoning:
            msg["reasoning"] = reasoning
        think_secs = raw.get("think_secs", raw.get("thinkSecs"))
        if isinstance(think_secs, (int, float)) and not isinstance(think_secs, bool) and math.isfinite(think_secs) and think_secs >= 0:
            msg["think_secs"] = round(float(think_secs), 3)
        stats = _clean_str(raw.get("stats", ""), MAX_STATS_LEN, "message.stats", api_key=api_key, allow_newlines=False)
        if stats:
            msg["stats"] = stats
        usage = _clean_usage(raw.get("usage"))
        if usage:
            msg["usage"] = usage
        if isinstance(raw.get("skills_used"), list):
            skills = [
                _clean_str(s, 64, "skills_used", allow_newlines=False)
                for s in raw["skills_used"][:16]
                if isinstance(s, str) and s.strip()
            ]
            if skills:
                msg["skills_used"] = skills
    if role == "tool" and isinstance(raw.get("tool_call_id"), str):
        msg["tool_call_id"] = _clean_str(raw["tool_call_id"], 128, "tool_call_id", allow_newlines=False)
    return msg


def _clean_chat_payload(chat_id, raw, existing=None, api_key=None, now=None):
    if not isinstance(raw, dict):
        raise StoreError("chat payload must be a JSON object", status=400)
    now_ts = round(time.time() if now is None else float(now), 3)
    msgs_raw = raw.get("messages")
    if msgs_raw is None:
        msgs_raw = existing["messages"] if existing is not None else []
    if not isinstance(msgs_raw, list):
        raise StoreError("messages must be a list", status=400)
    if len(msgs_raw) > MAX_MESSAGES_PER_CHAT:
        raise StoreLimitError("too many messages in one chat (max %d)" % MAX_MESSAGES_PER_CHAT)
    messages = [_clean_message(m, i, api_key=api_key) for i, m in enumerate(msgs_raw)]

    title_raw = raw.get("title")
    if title_raw is None:
        if existing is not None and existing.get("title"):
            title = existing["title"]
        else:
            first_u = next((m["content"] for m in messages if m["role"] == "user" and m["content"].strip()), "")
            title = (re.sub(r"\s+", " ", first_u).strip()[:64] or "New chat")
    else:
        title = _clean_str(title_raw, MAX_TITLE_LEN, "title", api_key=api_key, allow_newlines=False) or "New chat"

    model_raw = raw.get("model", existing.get("model", "") if existing else "")
    model = _clean_str(model_raw, 160, "model", api_key=api_key, allow_newlines=False)

    preset_raw = raw.get("preset_id", existing.get("preset_id", "default") if existing else "default")
    preset_id = "default"
    if isinstance(preset_raw, str) and preset_raw:
        if preset_raw in BUILTIN_PRESET_IDS or is_valid_id(preset_raw):
            preset_id = preset_raw
        else:
            raise StoreError("invalid preset_id", status=400)

    sys_raw = raw.get("system_prompt", existing.get("system_prompt", "") if existing else "")
    system_prompt = _clean_str(sys_raw, MAX_SYSTEM_PROMPT_LEN, "system_prompt", api_key=api_key)

    params_raw = raw.get("params", existing.get("params", {}) if existing else {})
    params = _clean_params(params_raw)

    created_at = existing["created_at"] if existing is not None else now_ts
    rev = (existing["rev"] + 1) if existing is not None else 1

    doc = {
        "schema_version": SCHEMA_VERSION,
        "id": chat_id,
        "rev": rev,
        "title": title,
        "model": model,
        "preset_id": preset_id,
        "system_prompt": system_prompt,
        "params": params,
        "created_at": created_at,
        "updated_at": now_ts,
        "messages": messages,
    }
    encoded = json.dumps(doc, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(encoded) > MAX_CHAT_BODY_BYTES:
        raise StoreLimitError("chat exceeds maximum size (%d bytes)" % MAX_CHAT_BODY_BYTES)
    return doc, encoded


def _clean_preset_item(raw, idx, api_key=None, now_ts=None):
    if not isinstance(raw, dict):
        raise StoreError("preset %d must be a JSON object" % idx, status=400)
    pid = raw.get("id")
    if not is_valid_id(pid):
        raise StoreError("preset %d has invalid id" % idx, status=400)
    if pid in BUILTIN_PRESET_IDS:
        raise StoreError("preset id %r is reserved for a built-in preset" % pid, status=400)
    name = _clean_str(raw.get("name", ""), MAX_PRESET_NAME_LEN, "preset.name", api_key=api_key, allow_newlines=False)
    if not name:
        raise StoreError("preset %d requires a non-empty name" % idx, status=400)
    sys_prompt = _clean_str(raw.get("system_prompt", ""), MAX_SYSTEM_PROMPT_LEN, "preset.system_prompt", api_key=api_key)
    return {
        "id": pid,
        "name": name,
        "builtin": False,
        "system_prompt": sys_prompt,
        "temperature": _clean_float(raw.get("temperature"), 0.0, 2.0, "temperature"),
        "top_p": _clean_float(raw.get("top_p"), 0.0, 1.0, "top_p", strict_lo=True),
        "max_tokens": _clean_int(raw.get("max_tokens"), 1, 1048576, "max_tokens"),
        "reasoning_effort": _clean_effort(raw.get("reasoning_effort")),
        "updated_at": round(time.time() if now_ts is None else float(now_ts), 3),
    }


def _summary_of(doc, match_snippet=None):
    msgs = doc.get("messages") or []
    preview = ""
    for m in reversed(msgs):
        if isinstance(m, dict) and isinstance(m.get("content"), str) and m["content"].strip():
            preview = re.sub(r"\s+", " ", m["content"]).strip()[:100]
            break
    out = {
        "id": doc["id"],
        "rev": doc.get("rev", 1),
        "title": doc.get("title", "New chat"),
        "model": doc.get("model", ""),
        "preset_id": doc.get("preset_id", "default"),
        "created_at": doc.get("created_at", 0),
        "updated_at": doc.get("updated_at", 0),
        "message_count": len(msgs),
        "preview": preview,
    }
    if match_snippet is not None:
        out["match_snippet"] = match_snippet
    return out


def _search_snippet(doc, needle_lower):
    title = doc.get("title", "")
    if needle_lower in title.lower():
        return title[:120]
    sys_p = doc.get("system_prompt", "")
    pos = sys_p.lower().find(needle_lower)
    if pos >= 0:
        lo = max(0, pos - 30)
        return re.sub(r"\s+", " ", sys_p[lo:lo + 110]).strip()
    for m in doc.get("messages") or []:
        c = m.get("content", "") if isinstance(m, dict) else ""
        pos = c.lower().find(needle_lower)
        if pos >= 0:
            lo = max(0, pos - 30)
            return re.sub(r"\s+", " ", c[lo:lo + 110]).strip()
    return None


def sanitize_chat_for_export(doc, api_key=None):
    """Return a clean export copy of a chat with active keys, bearer tokens, and host paths scrubbed."""
    msgs_out = []
    for m in doc.get("messages") or []:
        if not isinstance(m, dict):
            continue
        role = m.get("role")
        if role not in ("user", "assistant"):
            continue
        item = {
            "role": role,
            "content": redact_text(str(m.get("content", "")), api_key=api_key, strip_paths=True),
            "created_at": m.get("created_at", 0),
        }
        if role == "assistant" and isinstance(m.get("reasoning"), str) and m["reasoning"]:
            item["reasoning"] = redact_text(m["reasoning"], api_key=api_key, strip_paths=True)
        if m.get("had_image") is True:
            item["had_image"] = True
        msgs_out.append(item)
    return {
        "title": redact_text(str(doc.get("title", "Chat")), api_key=api_key, strip_paths=True),
        "model": redact_text(str(doc.get("model", "")), api_key=api_key, strip_paths=True),
        "preset_id": doc.get("preset_id", "default"),
        "system_prompt": redact_text(str(doc.get("system_prompt", "")), api_key=api_key, strip_paths=True),
        "params": dict(doc.get("params") or {}),
        "created_at": doc.get("created_at", 0),
        "updated_at": doc.get("updated_at", 0),
        "messages": msgs_out,
    }


def export_chat_markdown(doc, api_key=None):
    """Format one chat as clean Markdown with local paths and secrets scrubbed."""
    clean = sanitize_chat_for_export(doc, api_key=api_key)
    lines = ["# " + (clean["title"] or "Chat"), ""]
    meta = []
    if clean.get("model"):
        meta.append("Model: " + clean["model"])
    if clean.get("preset_id") and clean["preset_id"] != "default":
        meta.append("Preset: " + clean["preset_id"])
    if meta:
        lines.append("_" + " | ".join(meta) + "_")
        lines.append("")
    if clean.get("system_prompt"):
        lines.append("## System Prompt")
        lines.append("")
        lines.append(clean["system_prompt"])
        lines.append("")
    for m in clean["messages"]:
        lines.append("## " + ("You" if m["role"] == "user" else "Assistant"))
        lines.append("")
        if m.get("reasoning"):
            lines.append("<details><summary>Thinking</summary>")
            lines.append("")
            lines.append(m["reasoning"])
            lines.append("")
            lines.append("</details>")
            lines.append("")
        lines.append(m["content"])
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _open_dir_nofollow(path, create=False, mode=0o700):
    """Open an existing or newly created directory without following a final-component symlink."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        fd = os.open(path, flags)
        return fd
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise StoreSecurityError("refusing symlinked storage directory") from exc
        if exc.errno == errno.ENOTDIR:
            raise StoreSecurityError("storage path is not a directory") from exc
        if exc.errno == errno.ENOENT and create:
            try:
                os.makedirs(path, mode=mode, exist_ok=True)
            except FileExistsError as exc2:
                raise StoreSecurityError("refusing unsafe storage directory") from exc2
            try:
                os.chmod(path, mode)
            except OSError:
                pass
            try:
                return os.open(path, flags)
            except OSError as exc2:
                if exc2.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise StoreSecurityError("refusing unsafe storage directory") from exc2
                raise
        raise


def _open_subdir_nofollow(parent_fd, name, create=False, mode=0o700):
    """Open a direct child directory under parent_fd without following symlinks."""
    if "/" in name or "\\" in name or name in ("", ".", ".."):
        raise StoreSecurityError("invalid subdirectory name")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        return os.open(name, flags, dir_fd=parent_fd)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise StoreSecurityError("refusing symlinked subdirectory %r" % name) from exc
        if exc.errno == errno.ENOTDIR:
            raise StoreSecurityError("expected directory for %r" % name) from exc
        if exc.errno == errno.ENOENT and create:
            try:
                os.mkdir(name, mode, dir_fd=parent_fd)
            except FileExistsError:
                pass
            try:
                fd = os.open(name, flags, dir_fd=parent_fd)
            except OSError as exc2:
                if exc2.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise StoreSecurityError("refusing unsafe subdirectory %r" % name) from exc2
                raise
            try:
                os.fchmod(fd, mode)
            except OSError:
                pass
            return fd
        raise


def _read_regular_file(dir_fd, filename, max_bytes):
    """Read a single-component regular file inside dir_fd with O_NOFOLLOW + O_NONBLOCK + S_ISREG."""
    if "/" in filename or "\\" in filename or filename in ("", ".", ".."):
        raise StoreSecurityError("invalid filename")
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    try:
        fd = os.open(filename, flags, dir_fd=dir_fd)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise StoreSecurityError("refusing symlinked file") from exc
        if exc.errno == errno.ENOENT:
            raise StoreNotFoundError("not found") from exc
        raise
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise StoreSecurityError("refusing non-regular file")
        if st.st_size > max_bytes:
            raise StoreLimitError("stored file exceeds size cap")
        chunks = []
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise StoreLimitError("stored file exceeds size cap")
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def _atomic_write_file(dir_fd, filename, data, mode=0o600):
    """Atomically write filename inside dir_fd: O_EXCL temp file (0600), fsync, verify target not symlink,
    os.replace, fsync dir. Unlinks the temp file on any error."""
    if "/" in filename or "\\" in filename or filename in ("", ".", ".."):
        raise StoreSecurityError("invalid target filename")
    # Refuse replacing an existing symlink or non-regular file (directory/FIFO/device)
    try:
        st = os.lstat(filename, dir_fd=dir_fd)
    except FileNotFoundError:
        st = None
    if st is not None:
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            raise StoreSecurityError("refusing to overwrite symlink or non-regular file")

    tmp_name = ".%s.%d.%s.tmp" % (filename, os.getpid(), secrets.token_hex(6))
    fd = None
    replaced = False
    try:
        fd = os.open(tmp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode, dir_fd=dir_fd)
        try:
            os.fchmod(fd, mode)
        except OSError:
            pass
        view = memoryview(data)
        written = 0
        while written < len(view):
            n = os.write(fd, view[written:])
            if n <= 0:
                raise OSError(errno.EIO, "short write")
            written += n
        os.fsync(fd)
        os.close(fd)
        fd = None
        # Re-check target right before replace to shrink symlink TOCTOU window
        try:
            st2 = os.lstat(filename, dir_fd=dir_fd)
            if stat.S_ISLNK(st2.st_mode) or not stat.S_ISREG(st2.st_mode):
                raise StoreSecurityError("refusing to overwrite symlink or non-regular file")
        except FileNotFoundError:
            pass
        os.replace(tmp_name, filename, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        replaced = True
        try:
            os.fsync(dir_fd)
        except OSError:
            pass
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if not replaced:
            try:
                os.unlink(tmp_name, dir_fd=dir_fd)
            except OSError:
                pass


class ChatStore:
    """Thread-safe, symlink-safe, atomic JSON persistence for chats and presets under $BLINE_HOME."""

    def __init__(self, bline_home=None, api_key=None, clock=time.time):
        raw_home = bline_home or default_bline_home()
        self._raw_home = os.path.abspath(os.path.expanduser(str(raw_home)))
        self._api_key = api_key
        self._clock = clock
        self._lock = threading.RLock()

    @property
    def bline_home(self):
        return self._raw_home

    @property
    def chats_dir(self):
        return os.path.join(self._raw_home, "chats")

    @property
    def media_dir(self):
        return os.path.join(self._raw_home, "chats", "media")

    @property
    def presets_path(self):
        return os.path.join(self._raw_home, "presets.json")

    def _open_home(self, create=False):
        return _open_dir_nofollow(self._raw_home, create=create, mode=0o700)

    def _open_chats(self, create=False):
        home_fd = self._open_home(create=create)
        try:
            chats_fd = _open_subdir_nofollow(home_fd, "chats", create=create, mode=0o700)
        finally:
            os.close(home_fd)
        return chats_fd

    def _read_chat_fd(self, chats_fd, chat_id):
        raw = _read_regular_file(chats_fd, chat_id + ".json", MAX_CHAT_BODY_BYTES)
        try:
            doc = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise StoreError("corrupt chat file", status=500, error_type="server_error") from exc
        if not isinstance(doc, dict) or doc.get("id") != chat_id:
            raise StoreError("corrupt chat metadata", status=500, error_type="server_error")
        return doc

    def _save_conflict_backup(self, chats_fd, chat_id, current_rev, incoming_raw):
        conf_fd = _open_subdir_nofollow(chats_fd, "conflicts", create=True, mode=0o700)
        try:
            stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime(self._clock()))
            bname = "%s.conflict-%s-rev%d-%s.json" % (chat_id, stamp, int(current_rev), secrets.token_hex(3))
            payload = {
                "schema_version": SCHEMA_VERSION,
                "conflict_for": chat_id,
                "server_rev": int(current_rev),
                "saved_at": round(float(self._clock()), 3),
                "incoming": incoming_raw,
            }
            data_str = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
            if self._api_key and isinstance(self._api_key, str) and len(self._api_key) >= 4:
                data_str = data_str.replace(self._api_key, "(redacted)")
            data = data_str.encode("utf-8")
            if len(data) > MAX_CHAT_BODY_BYTES:
                data = data[:MAX_CHAT_BODY_BYTES]
            _atomic_write_file(conf_fd, bname, data, mode=0o600)
            # Prune old conflict backups for this chat ID
            prefix = chat_id + ".conflict-"
            existing = []
            for name in os.listdir(conf_fd):
                if name.startswith(prefix) and name.endswith(".json"):
                    try:
                        st = os.lstat(name, dir_fd=conf_fd)
                        if stat.S_ISREG(st.st_mode):
                            existing.append((st.st_mtime, name))
                    except OSError:
                        pass
            existing.sort(reverse=True)
            for _, old_name in existing[MAX_CONFLICT_BACKUPS_PER_CHAT:]:
                try:
                    os.unlink(old_name, dir_fd=conf_fd)
                except OSError:
                    pass
            return bname
        finally:
            os.close(conf_fd)

    def list_chats(self, query=None):
        """Return chat summaries sorted by updated_at desc. Optional case-insensitive substring query."""
        needle = ""
        if query is not None:
            if not isinstance(query, str):
                raise StoreError("invalid search query", status=400)
            needle = query.strip()[:MAX_SEARCH_QUERY_LEN].lower()
        with self._lock:
            try:
                chats_fd = self._open_chats(create=False)
            except FileNotFoundError:
                return []
            try:
                out = []
                for name in os.listdir(chats_fd):
                    if not name.endswith(".json") or name.startswith("."):
                        continue
                    cid = name[:-5]
                    if not is_valid_id(cid):
                        continue
                    try:
                        st = os.lstat(name, dir_fd=chats_fd)
                    except OSError:
                        continue
                    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                        continue
                    try:
                        doc = self._read_chat_fd(chats_fd, cid)
                    except StoreError:
                        continue
                    if needle:
                        snippet = _search_snippet(doc, needle)
                        if snippet is None:
                            continue
                        out.append(_summary_of(doc, match_snippet=snippet))
                    else:
                        out.append(_summary_of(doc))
                out.sort(key=lambda c: (float(c.get("updated_at") or 0), c["id"]), reverse=True)
                return out
            finally:
                os.close(chats_fd)

    def get_chat(self, chat_id):
        if not is_valid_id(chat_id):
            raise StoreError("invalid chat id", status=400)
        with self._lock:
            try:
                chats_fd = self._open_chats(create=False)
            except FileNotFoundError:
                raise StoreNotFoundError("chat not found")
            try:
                return self._read_chat_fd(chats_fd, chat_id)
            finally:
                os.close(chats_fd)

    def create_chat(self, raw):
        if not isinstance(raw, dict):
            raise StoreError("chat payload must be a JSON object", status=400)
        req_id = raw.get("id")
        if req_id is not None and req_id != "":
            if not is_valid_id(req_id):
                raise StoreError("invalid chat id", status=400)
            chat_id = req_id
        else:
            chat_id = new_chat_id()
        with self._lock:
            chats_fd = self._open_chats(create=True)
            try:
                # Enforce max chats cap
                existing_count = 0
                for name in os.listdir(chats_fd):
                    if name.endswith(".json") and not name.startswith("."):
                        existing_count += 1
                if existing_count >= MAX_CHATS:
                    raise StoreLimitError("chat limit reached (max %d)" % MAX_CHATS)
                fname = chat_id + ".json"
                try:
                    st = os.lstat(fname, dir_fd=chats_fd)
                    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                        raise StoreSecurityError("refusing symlink or non-regular chat file")
                    raise StoreConflictError("chat id already exists")
                except FileNotFoundError:
                    pass
                doc, encoded = _clean_chat_payload(chat_id, raw, existing=None, api_key=self._api_key, now=self._clock())
                _atomic_write_file(chats_fd, fname, encoded, mode=0o600)
                return doc
            finally:
                os.close(chats_fd)

    def put_chat(self, chat_id, raw):
        if not is_valid_id(chat_id):
            raise StoreError("invalid chat id", status=400)
        if not isinstance(raw, dict):
            raise StoreError("chat payload must be a JSON object", status=400)
        with self._lock:
            chats_fd = self._open_chats(create=True)
            try:
                fname = chat_id + ".json"
                existing = None
                try:
                    existing = self._read_chat_fd(chats_fd, chat_id)
                except StoreNotFoundError:
                    existing = None
                if existing is None:
                    existing_count = sum(
                        1 for name in os.listdir(chats_fd)
                        if name.endswith(".json") and not name.startswith(".")
                    )
                    if existing_count >= MAX_CHATS:
                        raise StoreLimitError("chat limit reached (max %d)" % MAX_CHATS)
                else:
                    exp_rev = raw.get("expected_rev")
                    if exp_rev is not None:
                        if isinstance(exp_rev, bool) or not isinstance(exp_rev, int):
                            raise StoreError("expected_rev must be an integer", status=400)
                        if exp_rev != existing.get("rev", 1):
                            backup = self._save_conflict_backup(chats_fd, chat_id, existing.get("rev", 1), raw)
                            raise StoreConflictError(
                                "chat revision conflict; backup saved",
                                current=existing,
                                conflict_backup=backup,
                            )
                doc, encoded = _clean_chat_payload(chat_id, raw, existing=existing, api_key=self._api_key, now=self._clock())
                _atomic_write_file(chats_fd, fname, encoded, mode=0o600)
                return doc
            finally:
                os.close(chats_fd)

    def delete_chat(self, chat_id):
        if not is_valid_id(chat_id):
            raise StoreError("invalid chat id", status=400)
        with self._lock:
            try:
                chats_fd = self._open_chats(create=False)
            except FileNotFoundError:
                raise StoreNotFoundError("chat not found")
            try:
                fname = chat_id + ".json"
                try:
                    st = os.lstat(fname, dir_fd=chats_fd)
                except FileNotFoundError as exc:
                    raise StoreNotFoundError("chat not found") from exc
                if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                    raise StoreSecurityError("refusing to delete symlink or non-regular file")
                os.unlink(fname, dir_fd=chats_fd)
                try:
                    os.fsync(chats_fd)
                except OSError:
                    pass
                return {"deleted": True, "id": chat_id}
            finally:
                os.close(chats_fd)

    def clear_chats(self):
        """Delete all regular chat JSON files inside $BLINE_HOME/chats/ (never follows symlinks)."""
        with self._lock:
            try:
                chats_fd = self._open_chats(create=False)
            except FileNotFoundError:
                return {"deleted": 0}
            try:
                deleted = 0
                for name in os.listdir(chats_fd):
                    if not name.endswith(".json") or name.startswith("."):
                        continue
                    cid = name[:-5]
                    if not is_valid_id(cid):
                        continue
                    try:
                        st = os.lstat(name, dir_fd=chats_fd)
                    except OSError:
                        continue
                    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                        continue
                    try:
                        os.unlink(name, dir_fd=chats_fd)
                        deleted += 1
                    except OSError:
                        pass
                try:
                    os.fsync(chats_fd)
                except OSError:
                    pass
                return {"deleted": deleted}
            finally:
                os.close(chats_fd)

    def get_presets(self):
        builtins = [copy.deepcopy(p) for p in BUILTIN_PRESETS]
        with self._lock:
            try:
                home_fd = self._open_home(create=False)
            except FileNotFoundError:
                return {"schema_version": SCHEMA_VERSION, "storage": "disk", "rev": 0,
                        "builtins": builtins, "presets": []}
            try:
                try:
                    raw = _read_regular_file(home_fd, "presets.json", MAX_PRESETS_BODY_BYTES)
                except StoreNotFoundError:
                    return {"schema_version": SCHEMA_VERSION, "storage": "disk", "rev": 0,
                            "builtins": builtins, "presets": []}
                try:
                    doc = json.loads(raw.decode("utf-8"))
                except (ValueError, UnicodeDecodeError) as exc:
                    raise StoreError("corrupt presets file", status=500, error_type="server_error") from exc
                if not isinstance(doc, dict) or not isinstance(doc.get("presets"), list):
                    raise StoreError("corrupt presets structure", status=500, error_type="server_error")
                return {
                    "schema_version": SCHEMA_VERSION,
                    "storage": "disk",
                    "rev": int(doc.get("rev", 1)) if isinstance(doc.get("rev"), int) else 1,
                    "builtins": builtins,
                    "presets": doc["presets"],
                }
            finally:
                os.close(home_fd)

    def put_presets(self, raw):
        if not isinstance(raw, dict):
            raise StoreError("presets payload must be a JSON object", status=400)
        items = raw.get("presets")
        if not isinstance(items, list):
            raise StoreError("presets must be a list", status=400)
        if len(items) > MAX_PRESETS:
            raise StoreLimitError("too many custom presets (max %d)" % MAX_PRESETS)
        now_ts = self._clock()
        seen = set()
        cleaned = []
        for idx, item in enumerate(items):
            p = _clean_preset_item(item, idx, api_key=self._api_key, now_ts=now_ts)
            if p["id"] in seen:
                raise StoreError("duplicate preset id %r" % p["id"], status=400)
            seen.add(p["id"])
            cleaned.append(p)
        with self._lock:
            home_fd = self._open_home(create=True)
            try:
                cur_rev = 0
                try:
                    old_raw = _read_regular_file(home_fd, "presets.json", MAX_PRESETS_BODY_BYTES)
                    old_doc = json.loads(old_raw.decode("utf-8"))
                    if isinstance(old_doc, dict) and isinstance(old_doc.get("rev"), int):
                        cur_rev = old_doc["rev"]
                except StoreNotFoundError:
                    cur_rev = 0
                except (ValueError, UnicodeDecodeError):
                    cur_rev = 0
                exp_rev = raw.get("expected_rev")
                if exp_rev is not None:
                    if isinstance(exp_rev, bool) or not isinstance(exp_rev, int):
                        raise StoreError("expected_rev must be an integer", status=400)
                    if exp_rev != cur_rev:
                        raise StoreConflictError("presets revision conflict")
                next_rev = cur_rev + 1
                stored = {
                    "schema_version": SCHEMA_VERSION,
                    "rev": next_rev,
                    "updated_at": round(float(now_ts), 3),
                    "presets": cleaned,
                }
                encoded = json.dumps(stored, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                if len(encoded) > MAX_PRESETS_BODY_BYTES:
                    raise StoreLimitError("presets exceed maximum size (%d bytes)" % MAX_PRESETS_BODY_BYTES)
                _atomic_write_file(home_fd, "presets.json", encoded, mode=0o600)
                return {
                    "schema_version": SCHEMA_VERSION,
                    "storage": "disk",
                    "rev": next_rev,
                    "builtins": [copy.deepcopy(p) for p in BUILTIN_PRESETS],
                    "presets": cleaned,
                }
            finally:
                os.close(home_fd)
