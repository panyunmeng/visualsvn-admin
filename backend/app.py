"""Flask application: JSON API + static SPA, mounted by Apache at /admin/."""
from __future__ import annotations

import base64
import hmac
import faulthandler
import html
import mimetypes
import shutil
import tempfile
import zipfile

from werkzeug.exceptions import HTTPException
import csv
import io
import json
import logging
import os
import re
import stat
import subprocess
import sys
import threading
import time
import traceback
import uuid
import hashlib
from functools import wraps
from typing import Callable

from flask import Flask, Response, g, jsonify, redirect, request, send_file, send_from_directory, stream_with_context

import config
import version
import groups
import jobs
import indexer
import pinyin_match
import preview
import repo_ops
import store
import svn_local
import vs
import commit_quality
from pathlib import Path

import hook_health
import inspect_status
import repo_hooks
import login_guard
import quality_config
import quality_settings
import step_up
import settings_center
import quality_csv
import quality_report_csv
import code_audit_rules
import code_review

STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "webui", "admin")
STATIC_DIR = os.path.abspath(STATIC_DIR)

app = Flask(__name__, static_folder=None)
config.ensure_dirs()
STARTED_AT = time.time()
# 健康检查缓存：PRAGMA quick_check 在大库/写并发下会阻塞十几秒，
# 如果每次 /health 都跑，门狗（每 10s 一次）会把慢查询误判成“服务挂了”并重启控制台。
# 改成后台线程每 10 分钟校验一次，health 只读缓存。
_DB_HEALTH = {"at": 0.0, "value": "ok"}


def _db_health_loop() -> None:
    while True:
        try:
            with store.connect() as conn:
                value = conn.execute("PRAGMA quick_check").fetchone()[0]
        except Exception as exc:
            value = f"error: {exc}"
        _DB_HEALTH["value"] = value
        _DB_HEALTH["at"] = time.time()
        time.sleep(600)


class ApiError(Exception):
    def __init__(self, message: str, status: int = 400, code: str = ""):
        super().__init__(message)
        self.message = message
        self.status = status
        self.code = code


# ------------------------------------------------------------------ helpers --
_TOKEN_CACHE = {"value": "", "mtime": 0.0}


def _console_token() -> str:
    path = config.CONSOLE_TOKEN_PATH
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return ""
    if _TOKEN_CACHE["mtime"] != mtime:
        try:
            with open(path, "r", encoding="utf-8-sig") as fh:
                _TOKEN_CACHE["value"] = fh.read().strip()
            _TOKEN_CACHE["mtime"] = mtime
        except OSError:
            return ""
    return _TOKEN_CACHE["value"]


# The offline quality worker runs as SYSTEM and is not an Apache client, so it can
# never carry the console token; it authenticates with its own shared secret. Only
# the endpoints it actually uses are opened, so a leaked worker token cannot drive
# the rest of the admin API. The revprop endpoint is included even though it writes:
# it only appends one audit row from the SVN hook (never reads repo data or config),
# so its blast radius is limited to that audit trail; the hook cannot carry a
# console token because it runs inside svn's pre-revprop-change transaction.
QUALITY_WORKER_API_PATHS = (
    "/admin/api/commit-quality/pending",
    "/admin/api/commit-quality/verdict",
    "/admin/api/audit/revprop",
    # revprop 钩子用它按 SVN 用户名判定管理员（钩子进程身份是服务账户，不是真实提交人）
    "/admin/api/audit/revprop/whoami",
)


def _is_quality_worker_path() -> bool:
    return request.path.rstrip("/") in QUALITY_WORKER_API_PATHS


def _quality_worker_authorized() -> bool:
    token = quality_config.worker_token()
    supplied = request.headers.get("X-Quality-Worker-Token", "")
    return bool(token) and hmac.compare_digest(str(supplied), token)

@app.get("/admin/api/audit/revprop/whoami")
def api_revprop_whoami():
    """给 revprop 钩子用：按 SVN 用户名查控制台角色，回答"这个用户能否改写 svn:log"。

    钩子进程以 VisualSVN 服务账户运行，进程身份与真实 SVN 用户无关，所以授权必须
    用 SVN 传进来的用户名（%3）来查，不能查 Windows 组成员。只有 worker token 能调。
    """
    if not _quality_worker_authorized():
        return jsonify({"ok": False, "error": "需要 worker token"}), 403
    user = (request.args.get("user") or "").strip()
    if not user:
        return jsonify({"ok": False, "error": "缺少 user 参数"}), 400
    role = store.get_role(user) or ""
    return jsonify({
        "ok": True,
        "user": user,
        "role": role,
        "is_admin": role in ("superadmin", "admin"),
    })



@app.before_request
def _enforce_api_token_readonly():
    if request.environ.get("VSVSN_API_TOKEN"):
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            return jsonify({"ok": False, "error": "只读 API token 不能执行写操作"}), 403
    return None


@app.before_request
def _enforce_console_token():
    """Only Apache (which authenticates and injects the header) may talk to us."""
    if config.DIRECT_MODE:
        return None
    # The SYSTEM quality worker has no Apache identity/token; it authenticates with
    # its own secret on its endpoints (checked again by the handlers themselves).
    if _is_quality_worker_path() and _quality_worker_authorized():
        return None
    # local liveness probe for the watchdog: no data, no credentials
    if request.path.rstrip("/").endswith("/admin/api/health"):
        return None
    token = _console_token()
    if not token:
        # DR / permission mistakes must not open the API: without the shared
        # secret there is no way to prove the request came through Apache.
        if request.path.rstrip("/").endswith("/admin/api/health"):
            return None
        return jsonify({"ok": False, "error": "控制台未就绪：缺少 token 文件，请重新运行安装脚本"}), 503
    if config.DIRECT_MODE:
        return None
    supplied = request.headers.get(config.TOKEN_HEADER, "")
    if not hmac.compare_digest(supplied, token):
        # The token in httpd-custom.conf can drift from the token file after a
        # partial install / data-dir move. Loopback requests that carry a real
        # Basic credential are still safe: we verify the password below and
        # ignore X-Remote-User in that mode (no impersonation).
        if (request.remote_addr in ("127.0.0.1", "::1")
                and request.headers.get("Authorization", "").startswith("Basic ")):
            request.environ["VSVSN_BASIC_FALLBACK"] = "1"
            logging.warning("console token mismatch on %s; using loopback Basic identity", request.path)
            return None
        return jsonify({"ok": False, "error": "控制台仅接受经 Apache 校验的请求"}), 401
    return None


# ------------------------------------------------------------------ oss-build --
# 公司内部工作流专用的页面（提交规范/卫生、质量周报、资料完整性、交付就绪、生产导入）
# 未随开源版发布：前端入口已删，这里把它们对应的 API 一律 404，避免直接拼 URL 仍能取数。
_OSS_DISABLED_API_PREFIXES = (
    "/admin/api/commit-audit",
    "/admin/api/commit-quality",
    "/admin/api/quality",
    "/admin/api/quality-report",
    "/admin/api/quality-settings",
    "/admin/api/doc-completeness",
    "/admin/api/delivery-readiness",
    "/admin/api/commit-review",
    "/admin/api/code-review",
    "/admin/api/code-audit",
    "/admin/api/hygiene",
)


@app.before_request
def _block_oss_disabled_features():
    path = request.path
    for prefix in _OSS_DISABLED_API_PREFIXES:
        if path == prefix or path.startswith(prefix + "/"):
            return jsonify({"ok": False, "error": "该功能未随开源版发布"}), 404
    return None


_TOKEN_USED_CACHE: dict[str, float] = {}
_AUTH_CACHE: dict[str, tuple[float, str]] = {}
_AUTH_CACHE_LOCK = threading.Lock()
_LOGIN_ATTEMPTS: dict[str, list[float]] = {}


def _session_secret() -> str:
    # Fail closed: without the Apache-injected shared secret a session signature
    # cannot be trusted. Never fall back to a well-known constant.
    return _console_token()


def _password_fingerprint(username: str) -> str:
    import hashlib

    stored = vs.password_hash(username)
    if not stored:
        return ""
    epoch = store.get_auth_epoch(username)
    return hashlib.sha256(f"{stored}|{epoch}".encode("utf-8")).hexdigest()[:16]


SESSION_IDLE_SECONDS = int(os.environ.get("VSVSN_SESSION_IDLE", "7200"))
_SESSION_SEEN: dict[str, float] = {}


def _sign_session(username: str, expiry: int, fingerprint: str) -> str:
    secret = _session_secret()
    if not secret:
        raise ApiError("会话密钥不可用，请检查控制台 token 文件", 503)
    message = f"{username.lower()}|{expiry}|{fingerprint}".encode("utf-8")
    signature = hmac.new(secret.encode("utf-8"), message, __import__("hashlib").sha256).hexdigest()
    return f"{username}|{expiry}|{fingerprint}|{signature}"


def _session_user() -> str:
    if not _session_secret():
        return ""
    try:
        raw = request.cookies.get(config.SESSION_COOKIE_NAME, "")
    except Exception:
        return ""
    if not raw:
        return ""
    parts = raw.rsplit("|", 3)
    if len(parts) != 4:
        return ""
    username, expiry_text, fingerprint, signature = parts
    try:
        expiry = int(expiry_text)
    except ValueError:
        return ""
    if expiry < time.time():
        return ""
    current = _password_fingerprint(username)
    if not current or not hmac.compare_digest(fingerprint, current):
        return ""
    expected = _sign_session(username, expiry, fingerprint).rsplit("|", 1)[-1]
    if not hmac.compare_digest(signature, expected):
        return ""
    # idle timeout (kept in memory; a restart simply requires re-login sooner)
    now = time.time()
    last = _SESSION_SEEN.get(fingerprint)
    if last and now - last > SESSION_IDLE_SECONDS:
        _SESSION_SEEN.pop(fingerprint, None)
        return ""
    _SESSION_SEEN[fingerprint] = now
    return username


def _basic_user() -> str:
    auth = request.headers.get("Authorization", "")
    if auth[:6].lower() != "basic ":
        return ""
    cache_key = auth[-120:]
    now = time.time()
    with _AUTH_CACHE_LOCK:
        hit = _AUTH_CACHE.get(cache_key)
        if hit and hit[0] > now:
            return hit[1]
    try:
        decoded = base64.b64decode(auth[6:].strip()).decode("utf-8", "replace")
        username, password = decoded.split(":", 1)
    except Exception:
        return ""
    username = username.strip()
    if not username or not password:
        return ""
    canonical = next((item for item in vs.list_users() if item.lower() == username.lower()), "")
    if not canonical or not vs.verify_password(canonical, password):
        with _AUTH_CACHE_LOCK:
            _AUTH_CACHE[cache_key] = (now + 60, "")
        return ""
    if _login_blocked(canonical):
        with _AUTH_CACHE_LOCK:
            _AUTH_CACHE[cache_key] = (now + 60, "")
        return ""
    try:
        _security_update(canonical, last_login={"at": store.now(),
                                                "ip": request.remote_addr or ""})
    except Exception:
        pass
    with _AUTH_CACHE_LOCK:
        _AUTH_CACHE[cache_key] = (now + 120, canonical)
    return canonical


def _api_token_user() -> str:
    """只读 API token：X-Api-Token 或 Authorization: Bearer vsa_...。"""
    raw = request.headers.get("X-Api-Token", "").strip()
    if not raw:
        auth = request.headers.get("Authorization", "")
        if auth.startswith("Bearer "):
            raw = auth[len("Bearer "):].strip()
    if not raw.startswith("vsa_"):
        return ""
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    token = store.get_api_token_by_hash(digest)
    if not token:
        return ""
    now_ts = time.time()
    last = _TOKEN_USED_CACHE.get(token["id"], 0)
    if now_ts - last > 60:
        _TOKEN_USED_CACHE[token["id"]] = now_ts
        try:
            store.touch_api_token(token["id"])
        except Exception:
            logging.exception("touch api token failed")
    request.environ["VSVSN_API_TOKEN"] = token["id"]
    return token["owner"]


def current_user() -> str:
    """Resolve the caller: signed session cookie first, then verified Basic.

    Apache no longer challenges with Basic for /admin (the SPA shows a form
    login page); API clients and scripts may still use Basic, which we verify
    against the same htpasswd with a short cache.
    """
    token_user = _api_token_user()
    if token_user:
        return token_user
    # Token-mismatch fallback: identity comes only from the verified Basic
    # password, never from X-Remote-User (which could be forged on loopback).
    if request.environ.get("VSVSN_BASIC_FALLBACK") == "1":
        return _basic_user()
    try:
        user = request.headers.get(config.IDENTITY_HEADER, "").strip()
    except Exception:
        user = ""
    if user and user != "(null)":
        return user
    user = _session_user()
    if user:
        return user
    user = _basic_user()
    if user:
        return user
    try:
        if config.DEV_MODE and request.remote_addr in ("127.0.0.1", "::1"):
            return "dev"
    except Exception:
        pass
    return ""



def role_of(user: str) -> str:
    """Explicit console role, else read-only for any authenticated SVN account.

    The console shares Apache Basic auth with the repositories, so anyone who can
    log in is a real user. They still only see repositories their SVN rights
    allow, and every administrative surface stays restricted.
    """
    if not user:
        return ""
    return store.get_role(user) or "viewer"


def require(roles: tuple[str, ...]) -> Callable:
    def deco(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            user = current_user()
            if not user:
                raise ApiError("未认证：缺少身份信息", 401)
            if role_of(user) not in roles:
                raise ApiError("权限不足", 403)
            return fn(*args, **kwargs)

        return wrapper

    return deco


def require_csrf() -> None:
    """Block cross-site requests: a custom header forces a CORS preflight."""
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return
    if request.headers.get(config.ALLOWED_ORIGIN_HEADER) != "1":
        raise ApiError("非法请求来源", 403)


def _attachment_header(filename: str) -> str:
    """RFC 5987 header: HTTP headers are latin-1, so non-ASCII names need both forms."""
    from urllib.parse import quote

    fallback = re.sub(r"[^A-Za-z0-9._-]", "_", filename) or "download.bin"
    return f'attachment; filename="{fallback}"; filename*=UTF-8\'\'{quote(filename, safe="")}'


def _require_authz_path(path: str) -> str:
    clean = (path or "/").strip() or "/"
    if not vs.valid_authz_path(clean):
        raise ApiError("权限路径不合法：必须以 / 开头，且不能包含换行、方括号、=、;、#", 400)
    return clean


def _int_arg(name: str, default: int) -> int:
    raw = request.args.get(name)
    if raw in (None, ""):
        return default
    try:
        return int(raw)
    except (TypeError, ValueError):
        raise ApiError(f"参数 {name} 必须是整数") from None


def body() -> dict:
    return request.get_json(silent=True) or {}


def valid_name(name: str) -> bool:
    return bool(re.match(config.REPO_NAME_RE, name or ""))


# --------------------------------------------------------------------- auth --
@app.before_request
def _start_timer() -> None:
    g.request_started = time.time()


@app.before_request
def _gate() -> None:
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return
    # CSRF headers only make sense for browser-originated calls. A request proving
    # the worker secret is not a cross-site browser request, and the worker legitimately
    # posts verdicts without X-VSVN-Console.
    if _is_quality_worker_path() and _quality_worker_authorized():
        return
    require_csrf()
    # credential/role changes must take effect immediately: drop the
    # verified-Basic cache so revoked passwords stop working at once
    with _AUTH_CACHE_LOCK:
        _AUTH_CACHE.clear()


@app.after_request
def _headers(resp: Response) -> Response:
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Referrer-Policy"] = "same-origin"
    if request.path.rstrip("/") in ("/admin", ""):
        resp.headers["Content-Security-Policy"] = (
            "default-src 'self'; img-src 'self' data:; "
            "style-src 'self' 'unsafe-inline'; script-src 'self'; "
            "connect-src 'self'; frame-ancestors 'none'"
        )
    started = getattr(g, "request_started", None)
    if started:
        elapsed = time.time() - started
        if elapsed > 2.0:
            logging.warning("slow request %.2fs %s %s", elapsed, request.method, request.path)
    return resp


@app.errorhandler(ApiError)
def _api_error(err: ApiError):
    _audit_denied(err.status)
    payload = {"ok": False, "error": err.message}
    if getattr(err, "code", ""):
        payload["code"] = err.code
    return jsonify(payload), err.status


@app.errorhandler(Exception)
def _unexpected(err: Exception):
    # logging.exception keeps the traceback in console.log.errors; print_exc()
    # only writes to the task's stderr, which is not captured on production.
    logging.exception("unhandled error: %s", err)
    return jsonify({"ok": False, "error": "服务器内部错误，请查看控制台日志"}), 500


def _audit_denied(status: int) -> None:
    if status not in (401, 403):
        return
    try:
        actor = current_user() or "-"
        store.audit(actor, "denied", request.path[:200],
                    f"{request.method} {request.remote_addr or ''}".strip(), "deny")
    except Exception:
        pass


@app.errorhandler(HTTPException)
def _http_error(err: HTTPException):
    _audit_denied(err.code or 500)
    return jsonify({"ok": False, "error": err.description or err.name}), err.code or 500


@app.errorhandler(vs.VsError)
def _vs_error(err: vs.VsError):
    return jsonify({"ok": False, "error": str(err)}), 400


SECURITY_USERS_KEY = "security_users"
SECURITY_USERS_LOCK = __import__("threading").Lock()


def _security_map() -> dict:
    try:
        data = json.loads(store.get_meta(SECURITY_USERS_KEY, "{}") or "{}")
    except ValueError:
        data = {}
    return data if isinstance(data, dict) else {}


def _security_user(username: str) -> dict:
    return _security_map().get(username.lower()) or {}


def _security_update(username: str, **fields) -> dict:
    with SECURITY_USERS_LOCK:
        data = _security_map()
        row = dict(data.get(username.lower()) or {})
        row.update(fields)
        data[username.lower()] = row
        store.set_meta(SECURITY_USERS_KEY, json.dumps(data, ensure_ascii=False))
    return row


def _weak_password_reasons(password: str, username: str) -> list[str]:
    text = str(password or "")
    reasons = []
    if len(text) < 8:
        reasons.append("长度小于 8")
    if username and text.lower() == username.lower():
        reasons.append("与用户名相同")
    common = {"12345678", "password", "password123", "admin123", "qwerty123",
              "11111111", "abc12345", "svn12345", "123456789", "admin@123"}
    if text.lower() in common:
        reasons.append("常见弱口令")
    if len(set(text)) < 4:
        reasons.append("字符种类过少")
    return reasons


def _mark_password_strength(username: str, password: str) -> None:
    reasons = _weak_password_reasons(password, username)
    _security_update(username, weak={
        "weak": bool(reasons), "reason": "；".join(reasons), "at": store.now()})


def _login_blocked(username: str) -> dict:
    info = (_security_user(username).get("block") or {})
    return info if info.get("blocked") else {}


@app.post("/admin/api/login")
def api_login():
    from datetime import datetime, timezone

    data = request.get_json(silent=True) or {}
    username = str(data.get("username") or "").strip()
    password = str(data.get("password") or "")
    ip = request.remote_addr or ""
    now = time.time()
    window = [stamp for stamp in _LOGIN_ATTEMPTS.get(ip, []) if now - stamp < 60]
    if len(window) >= 10:
        return jsonify({"ok": False, "error": "登录尝试过于频繁，请 1 分钟后再试"}), 429
    window.append(now)
    _LOGIN_ATTEMPTS[ip] = window
    canonical = next((item for item in vs.list_users() if item.lower() == username.lower()), "")
    if canonical and _login_blocked(canonical):
        try:
            store.audit(canonical, "login-blocked", ip, "temporarily blocked")
        except Exception:
            pass
        return jsonify({"ok": False,
                        "error": "该账号已被临时封禁，请联系超级管理员解封"}), 403
    if not canonical or not password or not vs.verify_password(canonical, password):
        try:
            store.audit(username or "-", "login-failed", ip, "invalid credentials")
        except Exception:
            pass
        return jsonify({"ok": False, "error": "账号或密码错误"}), 401
    expiry = int(now + config.SESSION_TTL)
    _security_update(canonical, last_login={"at": store.now(), "ip": ip})
    role = role_of(canonical)
    response = jsonify({
        "ok": True,
        "user": canonical,
        "display_name": store.get_user_meta(canonical).get("display_name", ""),
        "unread_notices": store.unread_notice_count(canonical),
        "role": role or "viewer",
        "groups": store.get_admin_groups(canonical) if role in ("admin", "superadmin") else [],
        "can": {
            "view": bool(role),
            "create": role in ("admin", "superadmin"),
            "delete": role == "superadmin",
            "manage_admins": role == "superadmin",
            "manage_users": role in ("admin", "superadmin"),
        },
    })
    response.set_cookie(
        config.SESSION_COOKIE_NAME, _sign_session(canonical, expiry, _password_fingerprint(canonical)),
        max_age=config.SESSION_TTL, path="/admin", httponly=True, samesite="Lax",
        secure=(request.headers.get("X-Forwarded-Proto", "").lower() in ("on", "https", "1")
                or request.is_secure
                or os.environ.get("VSVSN_COOKIE_SECURE") == "1"),
    )
    try:
        store.audit(canonical, "login", ip, "form login")
    except Exception:
        pass
    return response


@app.post("/admin/api/logout")
def api_logout():
    response = jsonify({"ok": True})
    response.delete_cookie(config.SESSION_COOKIE_NAME, path="/admin")
    try:
        actor = current_user()
        if actor:
            store.audit(actor, "logout", request.remote_addr or "", "form logout")
    except Exception:
        pass
    return response


@app.get("/admin/api/me")
def api_me():
    user = current_user()
    if not user:
        raise ApiError("未认证", 401)
    role = role_of(user)
    return jsonify(
        {
            "ok": True,
            "user": user,
            "display_name": store.get_user_meta(user).get("display_name", ""),
            "unread_notices": store.unread_notice_count(user),
            "repo_url_prefix": config.REPO_URL_PREFIX,
            "role": role or "none",
            "groups": store.get_admin_groups(user) if role in ("admin", "superadmin") else [],
            "expiring": _expiring_requests(user, _reminder_settings().get("window", 30)),
            "can": {
                "view": bool(role),
                "create": role in ("admin", "superadmin"),
                "delete": role == "superadmin",
                "manage_admins": role == "superadmin",
                "manage_users": role in ("admin", "superadmin"),
            },
        }
    )


# -------------------------------------------------------------------- repos --
ACCESS_WORD = {"r": "read", "rw": "readwrite", "none": "none", "": "none"}


def _group_index() -> dict[str, list[str]]:
    index: dict[str, list[str]] = {}
    for group in groups.list_groups():
        for member in group["members"]:
            index.setdefault(member.lower(), []).append(group["name"])
    return index


def _effective_access(sections: dict, user: str, groups_of_user: list[str]) -> str:
    return vs.best_access(sections.get("/", {}), user, groups_of_user)


_SCOPE_LOCK = threading.Lock()
_SCOPE_CACHE: dict[tuple[str, str], tuple[float, dict]] = {}


ACCESS_WORD = {"": "inherit", "r": "read", "rw": "readwrite", "none": "none"}  # noqa: E305


def _simulate_access(account: str, repo: str, path: str = "/", op: str = "read") -> dict:
    """只读权限模拟：算某账户在某仓库/路径上的最终权限与命中来源（不写 audit）。"""
    account = str(account or "").strip()
    repo = str(repo or "").strip()
    path = str(path or "/").strip() or "/"
    if "/" not in path:
        path = "/" + path
    if not repo or not vs.repo_exists(repo):
        raise ApiError("仓库不存在", 404)
    if not account:
        raise ApiError("请填写账户", 400)
    sections = vs.authz_sections(repo)
    groups_map = {item["name"]: item["members"] for item in groups.list_groups()}
    index = _group_index()
    groups_of_user = index.get(account.lower(), [])
    effective = vs.effective_access(sections, account, groups_map, path)
    # vs.effective_access 返回 read/readwrite/none 或 r/rw，统一成 r/rw/none
    effective = {"read": "r", "readwrite": "rw", "r": "r", "rw": "rw",
                  "none": "none", "": "none"}.get(str(effective or "").strip().lower(),
                                                            str(effective or "none"))
    # 命中的规则：取覆盖该路径的最深 section
    best_path, best_kind, best_value = "", "none", "none"
    for section in sections:
        if section == "/" or path == section or path.startswith(section.rstrip("/") + "/"):
            rules = sections.get(section) or {}
            candidates = []
            if account in rules:
                candidates.append(("user", rules[account]))
            for group in groups_of_user:
                key = "@" + group
                if key in rules:
                    candidates.append(("group", rules[key]))
            if "*" in rules:
                candidates.append(("everyone", rules["*"]))
            if candidates and len(section) >= len(best_path):
                kind, value = max(candidates,
                                  key=lambda item: vs.ACCESS_RANK.get(
                                      str(item[1] or "").strip().lower(), 0))
                best_path, best_kind, best_value = section, kind, value
    broken = bool(_authz_missing_groups(repo))
    if broken:
        effective = "none"
    return {
        "account": account,
        "repo": repo,
        "path": path,
        "op": "write" if str(op).lower() == "write" else "read",
        "allowed": effective in ("r", "rw") and (str(op).lower() != "write" or effective == "rw"),
        "access": effective or "none",
        "access_text": ACCESS_WORD.get(str(effective or "").lower(), str(effective or "none")),
        "source": best_kind,
        "rule": best_value,
        "from": best_path,
        "broken": broken,
        "account_exists": _user_exists(account),
        "account_archived": bool(store.get_archived(account)),
        "groups": groups_of_user,
    }


def _explain_access(repo: str, user: str) -> dict:
    """Explain, path by path, which rule grants/loses access for a user."""
    try:
        sections = vs.authz_sections(repo)
    except Exception:
        sections = {}
    groups_map = {item["name"]: item["members"] for item in groups.list_groups()}
    index = _group_index()
    groups_of_user = index.get(user.lower(), [])
    missing = _authz_missing_groups(repo)
    broken = bool(missing)

    def rule_at(path: str):
        rules = sections.get(path) or {}
        ranked = []
        if user in rules:
            ranked.append((2, "user", rules[user]))
        for group in groups_of_user:
            key = "@" + group
            if key in rules:
                ranked.append((1, "group", rules[key]))
        if "*" in rules:
            ranked.append((0, "everyone", rules["*"]))
        if not ranked:
            return None
        def strength(item):
            return (vs.ACCESS_RANK.get(str(item[2] or "").strip().lower(), 0), item[0])
        _, kind, value = max(ranked, key=strength)
        return kind, value

    details = []
    for path in sorted(set(sections) | {"/"}, key=lambda item: (item.count("/"), item)):
        hit = rule_at(path)
        from_path = path
        if hit is None and path != "/":
            parent = path
            seen = {parent}
            while parent not in ("", "/"):
                if "/" not in parent:
                    break
                parent = (parent.rsplit("/", 1)[0] or "/")
                if parent in seen:
                    break
                seen.add(parent)
                candidate = rule_at(parent)
                if candidate:
                    hit = candidate
                    from_path = parent
                    break
                if parent == "/":
                    break
        effective = vs.effective_access(sections, user, groups_map, path)
        if broken:
            effective = "none"
        details.append({
            "path": path,
            "effective": effective,
            "source": (hit[0] if hit else "none"),
            "rule": (ACCESS_WORD.get(str(hit[1]).lower(), str(hit[1])) if hit else "none"),
            "from": (from_path if hit else ""),
        })
    root_access = next((item["effective"] for item in details if item["path"] == "/"), "none")
    visible_paths = [item["path"] for item in details if item["effective"] != "none"]
    verdict = "none"
    if not broken and visible_paths:
        verdict = "full" if root_access != "none" else "partial"
    return {
        "repo": repo,
        "user": user,
        "groups": groups_of_user,
        "missing_groups": missing,
        "verdict": verdict,
        "root_access": root_access,
        "paths": details,
        "visible_paths": visible_paths,
        "reason": (
            "仓库 authz 引用了不存在的组，SVN 拒绝整份配置"
            if broken else
            ("没有命中任何规则" if not visible_paths else
             ("仅授权了部分子目录" if verdict == "partial" else "根路径有授权"))
        ),
    }


def _authz_missing_groups(name: str, known: set[str] | None = None) -> list[str]:
    """Groups referenced by the repo authz that do not exist in VisualSVN.

    Uses the cached parsed sections instead of re-reading the file: the repository
    list calls this for every visible row and 1000+ repositories made that hot.
    """
    known = known if known is not None else groups.group_names()
    try:
        sections = vs.authz_sections(name)
    except Exception:
        return []
    referenced = set()
    for rules in sections.values():
        for account in rules:
            if account.startswith("@"):
                referenced.add(account[1:].strip().lower())
    return sorted(referenced - known)


def _repo_group_set(name: str, explicit: dict[str, str] | None = None) -> set[str]:
    """Groups a repository belongs to: explicit assignment wins, else @groups in authz."""
    explicit = explicit if explicit is not None else store.repo_group_map()
    assigned = explicit.get(name)
    if assigned:
        return {assigned.lower()}
    try:
        sections = vs.authz_sections(name)
    except Exception:
        return set()
    found: set[str] = set()
    for rules in sections.values():
        for account in rules:
            if account.startswith("@"):
                found.add(account[1:].strip().lower())
    return found


def _admin_groups(user: str) -> set[str]:
    return {g.strip().lower() for g in store.get_admin_groups(user) if g and g.strip()}


def _user_scope(user: str, role: str) -> dict:
    """readable/writable plus "partial": repositories visible only via sub-paths."""
    if role == "superadmin":
        return {"readable": None, "writable": None, "partial": set()}
    key = (user.lower(), role)
    now = time.time()
    hit = _SCOPE_CACHE.get(key)
    if hit and hit[0] > now:
        return hit[1]
    # The SPA fires several API calls in parallel on every page; without this
    # lock each of them rebuilt the same scope (walking 1000 repositories).
    with _SCOPE_LOCK:
        hit = _SCOPE_CACHE.get(key)
        if hit and hit[0] > time.time():
            return hit[1]
        # Make sure the authz snapshot is populated: the loop below must never
        # be the thing that opens 1000 authz files.
        vs.authz_snapshot()
        if role == "admin":
            admin_groups = _admin_groups(user)
            explicit = store.repo_group_map()
            manageable: set[str] = set()
            if admin_groups:
                for name in vs.list_repo_names():
                    if _repo_group_set(name, explicit) & admin_groups:
                        manageable.add(name)
            scope = {"readable": manageable, "writable": manageable, "partial": set()}
        else:
            index = _group_index()
            groups_of_user = index.get(user.lower(), [])
            readable: set[str] = set()
            writable: set[str] = set()
            partial: set[str] = set()
            # Resolve groups.conf once instead of once per repository.
            known_groups = groups.group_names()
            groups_map = {item["name"]: item["members"] for item in groups.list_groups()}
            for name in vs.list_repo_names():
                try:
                    sections = vs.authz_sections(name)
                except Exception:
                    continue
                access = _effective_access(sections, user, groups_of_user)
                if access == "none":
                    # sub-path grants make the repository findable, marked as partial
                    for path in sections:
                        if path == "/":
                            continue
                        if vs.effective_access(sections, user, groups_map, path) != "none":
                            readable.add(name)
                            partial.add(name)
                            break
                    continue
                # SVN rejects the whole authz file when a referenced group is missing,
                # so such a repository is accessible to nobody.
                if _authz_missing_groups(name, known_groups):
                    continue
                readable.add(name)
                if access == "readwrite":
                    writable.add(name)
            scope = {"readable": readable, "writable": writable, "partial": partial}
        _SCOPE_CACHE[key] = (time.time() + 30.0, scope)
        return scope


def _visible_names(user: str, role: str) -> set[str] | None:
    """None means "everything" (admins); a set means an allow-list."""
    return _user_scope(user, role)["readable"]


def _board_allowed(user: str, role: str) -> set[str] | None:
    """Repository scope for the aggregate boards (doc completeness / delivery readiness / tags).

    A viewer must see exactly the repositories the repository list shows them, otherwise the
    board leaks names and gap details of unreadable repositories. admin/superadmin keep the
    team-wide board they had before (narrowing it to the groups an admin manages would be a
    product decision, not a visibility fix).
    """
    if role in ("admin", "superadmin"):
        return None
    return set(_user_scope(user, role).get("readable") or set())


_SUMMARY_CACHE: dict[tuple[str, str], tuple[float, dict]] = {}


def _invalidate_visibility() -> None:
    with _SCOPE_LOCK:
        _SCOPE_CACHE.clear()
        _SUMMARY_CACHE.clear()


def _account_touches(username: str, allowed: set[str],
                     admin_groups: list[str] | None = None) -> bool:
    """Account belongs to an admin's scope.

    Scope = (account is a member of one of the admin's own groups) OR
            (account has an explicit rule in a repository the admin manages).
    Shared @group access (e.g. @engineer) must NOT pull unrelated accounts in.
    """
    if admin_groups:
        index = _group_index()
        memberships = {group.lower() for group in index.get(username.lower(), [])}
        if memberships & {group.lower() for group in admin_groups}:
            return True
    for name in allowed:
        try:
            sections = vs.authz_sections(name)
        except Exception:
            continue
        for rules in sections.values():
            if any(account.lower() == username.lower() for account in rules):
                return True
    return False


def _ensure_identity_manage(username: str) -> None:
    """Global identity operations (reset password / disable / enable) use group membership only.

    A direct authz rule must never widen this scope: an admin could otherwise grant
    himself a rule on a target account in his own repository and take it over.
    """
    role = role_of(current_user())
    if role == "superadmin":
        return
    index = _group_index()
    memberships = {group.lower() for group in index.get(username.lower(), [])}
    admin_groups = {group.lower() for group in _admin_groups(current_user())}
    if not (memberships & admin_groups):
        raise ApiError("该账号不在你负责的组内", 403)


def _ensure_account_manage(username: str) -> None:
    """Admins may only touch accounts that belong to their own groups."""
    role = role_of(current_user())
    if role == "superadmin":
        return
    scope = _user_scope(current_user(), role)
    allowed = scope.get("readable")
    if allowed is not None and not _account_touches(
            username, allowed, _admin_groups(current_user())):
        raise ApiError("该账号不在你负责的组内", 403)


def _write_authz_tracked(name: str, new_text: str, note: str = "") -> None:
    """Write authz and keep the previous content so it can be undone."""
    try:
        previous = vs.read_authz(name)
    except Exception:
        previous = ""
    if previous and previous.strip() != (new_text or "").strip():
        try:
            actor = current_user()
        except Exception:
            actor = "system"
        store.add_authz_version(name, previous, actor, note)
    vs.write_authz(name, new_text)


def _mutate_authz_tracked(name: str, mutator, note: str = ""):
    """Atomic authz update that records the previous version for undo."""
    previous, new_text, extra = vs.mutate_authz(name, mutator)
    if previous and previous.strip() != (new_text or "").strip():
        try:
            actor = current_user()
        except Exception:
            actor = "system"
        store.add_authz_version(name, previous, actor, note)
    _invalidate_visibility()
    return extra


def _ensure_manage(name: str) -> None:
    """Admins may only touch repositories that belong to one of their groups."""
    role = role_of(current_user())
    if role == "superadmin":
        return
    scope = _user_scope(current_user(), role)
    allowed = scope.get("writable")
    if allowed is not None and name not in allowed:
        raise ApiError("无权管理该仓库：它不属于你负责的组", 403)


def _ensure_visible(name: str) -> None:
    allowed = _visible_names(current_user(), role_of(current_user()))
    if allowed is not None and name not in allowed:
        raise ApiError("仓库不存在或无权访问", 404)


def _access_rows(user: str, allowed: set[str] | None = None) -> list[dict]:
    index = _group_index()
    groups_of_user = index.get(user.lower(), [])
    role = role_of(user)
    visible = _user_scope(user, role).get("readable")
    rows = []
    for name in vs.list_repo_names():
        if visible is not None and name not in visible:
            continue
        if allowed is not None and name not in allowed:
            continue
        try:
            sections = vs.authz_sections(name)
        except Exception:
            sections = {}
        access = _effective_access(sections, user, groups_of_user)
        if _authz_missing_groups(name):
            access = "none"
        rows.append({"repo": name, "access": access})
    return rows


@app.get("/admin/api/me/profile")
@require(("viewer", "admin", "superadmin"))
def api_me_profile():
    user = current_user()
    role = role_of(user)
    rows = _access_rows(user)
    readable = [r for r in rows if r["access"] in ("read", "readwrite")]
    writable = [r for r in rows if r["access"] == "readwrite"]
    # 路径级生效权限（按仓库/路径分组展示；超管仓库太多，走权限复核页）
    access_paths = []
    access_truncated = False
    if role != "superadmin":
        group_map = {item["name"]: item["members"] for item in _group_index().items()
                     if False}
        try:
            from groups import list_groups as _list_groups
            group_map = {item["name"]: item["members"] for item in _list_groups()}
        except Exception:
            group_map = {}
        readable_repos = _user_scope(user, role).get("readable") or set()
        for repo in sorted(readable_repos):
            if len(access_paths) >= 1000:
                access_truncated = True
                break
            try:
                sections = vs.authz_sections(repo)
            except Exception:
                continue
            for path in sorted(set(sections) | {"/"}):
                if len(access_paths) >= 1000:
                    access_truncated = True
                    break
                try:
                    effective = vs.effective_access(sections, user, group_map, path)
                except Exception:
                    continue
                word = {"read": "read", "readwrite": "readwrite"}.get(str(effective))
                if word:
                    access_paths.append({"repo": repo, "path": path, "access": word})
    try:
        profile_days = max(7, min(int(request.args.get("days") or 30), 180))
    except ValueError:
        profile_days = 30
    commits = store.query_user_activity(user, profile_days)
    management = None
    if role in ("admin", "superadmin"):
        scope = _user_scope(user, role)
        managed = scope.get("readable")
        names = sorted(managed) if managed is not None else sorted(vs.list_repo_names())
        management = {
            "groups": store.get_admin_groups(user),
            "repos": names,
            "count": len(names),
        }
    return jsonify(
        {
            "ok": True,
            "user": user,
            "display_name": store.get_user_meta(user).get("display_name", ""),
            "role": role,
            "auth": "VisualSVN 账户（htpasswd / Basic 认证）",
            "groups": store.get_admin_groups(user) if role in ("admin", "superadmin")
                      else _group_index().get(user.lower(), []),
            "management": management,
            "access": rows,
            "access_paths": access_paths,
            "access_truncated": access_truncated,
            "readable": len(readable),
            "writable": len(writable),
            "commits": commits,
            "expiring": _expiring_requests(user, _reminder_settings().get("window", 30)),
            "can_change_password": True,
        }
    )


@app.get("/admin/api/me/permissions/timeline")
@require(("viewer", "admin", "superadmin"))
def api_me_permission_timeline():
    limit = max(1, min(_int_arg("limit", 20), 50))
    offset = max(0, _int_arg("offset", 0))
    items, total = store.query_permission_timeline(current_user(), limit, offset)
    return jsonify({"ok": True, "items": items, "total": total,
                    "limit": limit, "offset": offset})


@app.get("/admin/api/me/subscriptions")
@require(("viewer", "admin", "superadmin"))
def api_me_subscriptions():
    return jsonify({"ok": True, "items": store.list_access_subscriptions(current_user())})


@app.put("/admin/api/me/subscriptions")
@require(("viewer", "admin", "superadmin"))
def api_me_subscriptions_put():
    data = body()
    repo = str(data.get("repo") or "").strip()
    if not repo:
        raise ApiError("请选择仓库", 400)
    if not vs.repo_exists(repo):
        raise ApiError("仓库不存在", 404)
    _ensure_visible(repo)
    path = store.normalize_subscription_path(str(data.get("path") or "/"))
    if data.get("enabled", True):
        store.upsert_access_subscription(current_user(), repo, path)
    else:
        store.delete_access_subscription(current_user(), repo, path)
    return jsonify({"ok": True, "items": store.list_access_subscriptions(current_user())})


@app.get("/admin/api/me/notifications/prefs")
@require(("viewer", "admin", "superadmin"))
def api_me_notify_prefs():
    return jsonify({"ok": True, "prefs": store.get_notify_prefs(current_user()),
                    "categories": list(store.NOTICE_CATEGORIES)})


@app.put("/admin/api/me/notifications/prefs")
@require(("viewer", "admin", "superadmin"))
def api_me_notify_prefs_put():
    data = body()
    prefs = data.get("prefs") if isinstance(data.get("prefs"), dict) else data
    if not isinstance(prefs, dict) or not prefs:
        raise ApiError("请提交通知偏好", 400)
    cleaned = {}
    for key in store.NOTICE_CATEGORIES:
        if key == "security":
            continue
        if key in prefs:
            value = prefs[key]
            if not isinstance(value, bool):
                raise ApiError("通知偏好只能是 true/false", 400)
            cleaned[key] = value
    if not cleaned:
        raise ApiError("没有可保存的通知偏好", 400)
    saved = store.set_notify_prefs(current_user(), cleaned)
    store.audit(current_user(), "notice-prefs", current_user(),
                json.dumps(saved, ensure_ascii=False))
    return jsonify({"ok": True, "prefs": saved})


@app.post("/admin/api/me/sessions/revoke")
@require(("viewer", "admin", "superadmin"))
def api_me_sessions_revoke():
    user = current_user()
    epoch = store.bump_auth_epoch(user)
    store.audit(user, "session-revoke", user, f"all sessions (epoch {epoch})")
    response = jsonify({"ok": True, "epoch": epoch})
    response.delete_cookie(config.SESSION_COOKIE_NAME, path="/admin")
    return response


@app.post("/admin/api/accounts/<username>/sessions/revoke")
@require(("superadmin",))
def api_account_sessions_revoke(username: str):
    if not _user_exists(username):
        raise ApiError("账号不存在", 404)
    epoch = store.bump_auth_epoch(username)
    store.audit(current_user(), "session-revoke", username, f"by admin (epoch {epoch})")
    return jsonify({"ok": True, "epoch": epoch})


@app.post("/admin/api/me/password")
def api_me_password():
    data = body()
    old = data.get("old_password") or ""
    new = data.get("new_password") or ""
    if len(new) < 6:
        raise ApiError("新密码至少 6 位")
    if new == old:
        raise ApiError("新密码不能与原密码相同")
    user = current_user()
    if not user:
        raise ApiError("未认证", 401)
    if not vs.verify_password(user, old):
        store.audit(user, "password", user, "old password mismatch", "error")
        raise ApiError("原密码不正确", 403)
    vs.set_user_password(user, new)
    _mark_password_strength(user, new)
    store.bump_auth_epoch(user)
    store.audit(user, "password", user, "self change + sessions revoked")
    return jsonify({"ok": True, "sessions_revoked": True})


@app.get("/admin/api/me/commits")
@require(("viewer", "admin", "superadmin"))
def api_me_commits():
    days = _int_arg("days", 30)
    return jsonify({"ok": True, **store.query_user_activity(current_user(), days)})


@app.get("/admin/api/repos")
@require(("viewer", "admin", "superadmin"))
def api_repos():
    meta = store.get_repo_meta()
    role = role_of(current_user())
    include_archived = request.args.get("include_archived") == "1" and role in ("admin", "superadmin")
    query = (request.args.get("q") or "").strip().lower()
    sort = request.args.get("sort") or "name"
    order = (request.args.get("order") or "asc").lower()
    page = max(1, _int_arg("page", 1))
    size = max(1, min(_int_arg("size", 50), 200))

    indexer.maybe_refresh()
    allowed = _visible_names(current_user(), role_of(current_user()))
    items = []
    for row in store.repo_stats():
        name = row["name"]
        if allowed is not None and name not in allowed:
            continue
        info = meta.get(name) or {}
        description = info.get("description", "")
        state = info.get("state") or "active"
        if state == "archived" and not include_archived:
            continue
        if query and not pinyin_match.matches(query, name) and not pinyin_match.matches(query, description):
            continue
        items.append(
            {
                "name": name,
                "size_bytes": row.get("size_bytes") or 0,
                "size_text": vs.human_size(row.get("size_bytes") or 0),
                "revision": row.get("revision") or 0,
                "last_changed": row.get("last_changed") or "",
                "last_author": row.get("last_author") or "",
                "last_message": row.get("last_message") or "",
                "uuid": row.get("uuid") or "",
                "description": description,
                "state": state,
                "state_reason": info.get("state_reason") or "",
                "owner": info.get("owner") or "",
                "project": info.get("project") or "",
                "readonly": state in ("frozen", "archived"),
                "url": config.repo_url(name),
                "error": row.get("error") or "",
                "indexed_at": row.get("indexed_at") or "",
            }
        )
    keys = {
        "name": lambda r: r.get("name", "").lower(),
        "size": lambda r: r.get("size_bytes") or 0,
        "revision": lambda r: r.get("revision") or 0,
        "changed": lambda r: r.get("last_changed") or "",
    }
    items.sort(key=keys.get(sort, keys["name"]), reverse=(order == "desc"))
    total = len(items)
    start_index = (page - 1) * size
    page_items = items[start_index: start_index + size]
    # The scan can be a minute old; the revision number is cheap to read live, so
    # the list never shows an outdated revision right after a commit.
    changed_rows = []
    for item in page_items:
        live = indexer._youngest_fast(item["name"])
        if live is not None and live != item.get("revision"):
            item["revision"] = live
            changed_rows.append(item)
    # metadata for a handful of just-changed repositories is cheap to fetch live
    for item in changed_rows[:10]:
        author, changed_at = indexer._last_change(item["name"], item["revision"])
        message = indexer._last_message(item["name"], item["revision"])
        item["last_author"] = author or item.get("last_author", "")
        item["last_changed"] = changed_at or item.get("last_changed", "")
        item["last_message"] = message or item.get("last_message", "")
        try:
            store.upsert_repo_stat(
                {
                    "name": item["name"],
                    "revision": item["revision"],
                    "last_changed": item["last_changed"],
                    "last_author": item["last_author"],
                    "size_bytes": item.get("size_bytes", 0),
                    "uuid": item.get("uuid", ""),
                    "indexed_at": indexer._iso_now(),
                    "size_at": "",
                    "last_message": item["last_message"],
                    "error": "",
                }
            )
        except Exception:
            pass
    try:
        partial_set = _user_scope(current_user(), role_of(current_user())).get("partial")
    except Exception:
        partial_set = None
    meta_names = store.user_meta_map()
    for item in page_items:
        item["partial"] = bool(partial_set and item["name"] in partial_set)
        item["last_author_name"] = _display_name(meta_names, item.get("last_author", ""))
        if role == "viewer" and item["partial"]:
            # sub-path-only users must not see the latest whole-repo commit
            item["last_author"] = ""
            item["last_author_name"] = ""
            item["last_changed"] = ""
            item["last_message"] = ""
    known_groups = groups.group_names()
    for item in page_items:
        item["missing_groups"] = _authz_missing_groups(item["name"], known_groups)
    index_payload = _index_status_for(role)
    index_payload["stale"] = bool(index_payload.get("age_seconds") is None
                                  or index_payload["age_seconds"] > config.INDEX_STALE_SECONDS)
    return jsonify(
        {
            "ok": True,
            "items": page_items,
            "total": total,
            "page": page,
            "size": size,
            "pages": max(1, (total + size - 1) // size),
            "index": index_payload,
        }
    )


@app.put("/admin/api/repos/<name>/meta")
@require(("admin", "superadmin"))
def api_repo_meta(name: str):
    _ensure_manage(name)
    if not vs.repo_exists(name):
        raise ApiError("仓库不存在", 404)
    description = (body().get("description") or "").strip()[:500]
    store.set_repo_meta(name, description, current_user())
    store.audit(current_user(), "meta", name, description[:120])
    return jsonify({"ok": True, "description": description})


@app.get("/admin/api/repos/<name>/commits/<int:revision>/diff")
@require(("viewer", "admin", "superadmin"))
def api_commit_diff(name: str, revision: int):
    user, role = current_user(), role_of(current_user())
    allowed = _visible_names(user, role)
    if allowed is not None and name not in allowed:
        raise ApiError("仓库不存在或无权访问", 404)
    if role not in ("admin", "superadmin") and _access_at(name, user, "/") not in ("read", "readwrite"):
        raise ApiError("需要仓库根路径读权限才能查看差异", 403)
    try:
        text, truncated = vs.repo_diff(name, revision)
    except vs.VsError as exc:
        raise ApiError(str(exc)) from exc
    commit = store.get_commit(name, revision) or {}
    verdict = store.quality_verdicts({(name, revision)}).get((name, revision)) or {}
    if (name, revision) in store.waived_commit_keys():
        verdict = dict(verdict, verdict="ok")
    return jsonify({"ok": True, "repo": name, "revision": revision,
                    "diff": text, "truncated": truncated,
                    "message": commit.get("message") or "",
                    "binary_files": commit_quality.binary_files(commit.get("paths") or ""),
                    "quality": {
                        "verdict": verdict.get("verdict") or "",
                        "reasons": list(verdict.get("reasons") or []),
                        "fields": dict(verdict.get("fields") or {}),
                        "suggestion": verdict.get("suggestion") or "",
                        "judged_by": verdict.get("judged_by") or "",
                        "model": verdict.get("model") or "",
                    }})


@app.get("/admin/api/repos/<name>/log")
@require(("viewer", "admin", "superadmin"))
def api_repo_log(name: str):
    _ensure_visible(name)
    role = role_of(current_user())
    if role == "viewer" and _access_at(name, current_user(), "/") not in ("read", "readwrite"):
        # Sub-path-only users must not read the whole repository's history:
        # SVN path authz cannot be applied to a service-account `svn log`.
        raise ApiError("你只有该仓库部分目录的权限，不能查看整库提交历史；请用子路径检出", 403)
    limit = max(1, min(_int_arg("limit", 30), 200))
    offset = max(0, _int_arg("offset", 0))
    entries, total = repo_ops.repo_log(name, limit, offset, (request.args.get("q") or "").strip())
    entries = _qualify_log_entries(name, entries)
    return jsonify({"ok": True, "items": entries, "total": total, "limit": limit, "offset": offset})


@app.get("/admin/api/repos/<name>/tree")
@require(("viewer", "admin", "superadmin"))
def api_repo_tree(name: str):
    _ensure_visible(name)
    try:
        path = vs._normalize_repo_path(request.args.get("path") or "/")
    except vs.VsError as exc:
        raise ApiError(str(exc), 400) from exc
    _ensure_repo_path_read(name, path)
    try:
        data = vs.list_repo_tree(name, path)
    except vs.VsError as exc:
        raise ApiError(str(exc)) from exc
    return jsonify({"ok": True, **data})


@app.get("/admin/api/repos/<name>/file")
@require(("viewer", "admin", "superadmin"))
def api_repo_file(name: str):
    _ensure_visible(name)
    try:
        path = vs._normalize_repo_path(request.args.get("path") or "")
    except vs.VsError as exc:
        raise ApiError(str(exc), 400) from exc
    if path == "/":
        raise ApiError("请选择一个文件", 400)
    _ensure_repo_path_read(name, path)
    revision = request.args.get("rev")
    try:
        data = vs.read_repo_file(name, path, int(revision) if revision else None)
    except (ValueError, vs.VsError) as exc:
        raise ApiError(str(exc) or "读取文件失败") from exc
    return jsonify({"ok": True, **data})


def _ensure_repo_path_read(name: str, path: str) -> None:
    user, role = current_user(), role_of(current_user())
    if role == "superadmin":
        return
    if _access_at(name, user, path or "/") not in ("read", "readwrite"):
        raise ApiError("无权访问该路径", 403)


def _download_headers(filename: str) -> dict:
    from urllib.parse import quote

    raw = (filename or "download").replace("\\", "_").replace("/", "_")
    safe = "".join(ch for ch in raw if ch not in '\r\n"')
    # ASCII fallback for old clients/scripts: strip non-ASCII, but never send a
    # bare ".zip"/".xlsx" when the whole basename is CJK (e.g. 东立博世审厂内容.zip).
    ascii_name = safe.encode("ascii", "ignore").decode("ascii")
    ascii_stem = re.sub(r"\.[^.]*$", "", ascii_name)
    if not re.search(r"[A-Za-z0-9]", ascii_stem):
        suffix = re.search(r"(\.[A-Za-z0-9]{1,8})$", safe)
        ascii_name = "download" + (suffix.group(1) if suffix else "")
    return {
        "Content-Disposition": 'attachment; filename="' + ascii_name +
        "\"; filename*=UTF-8''" + quote(safe),
    }


# ------------------------------------------------- file diff: text vs binary --
# UX-09: SVN prints "Cannot display: file marked as a binary type." for any file
# whose svn:mime-type is application/octet-stream, and for any file whose bytes
# look binary, even when the path is obviously source text (.md/.txt/.json/...).
# A text extension is strong evidence the user wants a line diff, so we retry
# that single file with `svn diff --force`; only when even that yields no
# readable text do we show the download-only "binary" card.
def _is_text_path_for_diff(path: str) -> bool:
    """True when ``path`` has an extension that is always human-readable text.

    Office/PDF/archive extensions are deliberately excluded: those really are
    binary formats and must keep the download-only card.
    """
    name = os.path.basename(str(path or "").replace("\\", "/")).lower()
    ext = name.rsplit(".", 1)[-1] if "." in name else ""
    return bool(ext) and ext in preview.TEXT_EXT


def _diff_is_binary(text: str) -> bool:
    """SVN's marker for a file it refuses to diff as text."""
    return "cannot display" in (text or "").lower()


def _forced_text_file_diff(name: str, revision: int, path: str) -> tuple[str, bool]:
    """Retry one-file diff with ``--force`` so SVN treats the file as text.

    Returns ``("", False)`` when svn is unavailable or still refuses; the
    caller then keeps the original binary output.
    """
    try:
        proc = vs._run([config.SVN, "diff", "--non-interactive", "--force",
                        "-c", str(int(revision)), vs._repo_uri(name, path)], timeout=180)
    except Exception:
        return "", False
    if proc.returncode != 0:
        return "", False
    text = proc.stdout or ""
    limit = config.DIFF_LIMIT
    raw = text.encode("utf-8", "replace")
    if len(raw) <= limit:
        return text, False
    raw = raw[:limit]
    cut = raw.rfind(b"\n")
    if cut > limit // 2:
        raw = raw[:cut]
    return raw.decode("utf-8", "replace"), True


def _forced_text_readable(text: str) -> bool:
    """True when a ``--force`` diff produced usable text, not raw binary bytes."""
    if not text or _diff_is_binary(text):
        return False
    sample = text[:20000]
    controls = sum(1 for ch in sample
                   if ch == "\x00" or ord(ch) < 9 or 13 < ord(ch) < 32)
    if controls / max(1, len(sample)) > 0.05:
        return False
    return sample.count("\ufffd") / max(1, len(sample)) <= 0.05


def _diff_page(name: str, path: str, revision: int, text: str, truncated: bool) -> str:
    from urllib.parse import quote

    back = "/!/#/repos/" + quote(name, safe="") + "?tab=history"
    def line_html(line: str) -> str:
        cls = ""
        if line.startswith("+++") or line.startswith("---"):
            cls = "meta"
        elif line.startswith("@@"):
            cls = "hunk"
        elif line.startswith("+"):
            cls = "add"
        elif line.startswith("-"):
            cls = "del"
        return '<span class="line ' + cls + '">' + html.escape(line) + "</span>"

    raw = text or ""
    binary = _diff_is_binary(raw)
    text_ext = _is_text_path_for_diff(path)
    lines = "".join(line_html(line) for line in raw.splitlines(keepends=True))
    body_inner = lines or '<span class="meta">该版本没有该路径的差异</span>'
    binary_block = ""
    if binary:
        download_v = "../../../download?path=" + quote(path, safe="") + "&rev=" + str(revision)
        raw_link = "../../../raw?path=" + quote(path, safe="")
        # Neutral copy only: a .md/.txt/.c mislabelled as binary used to show
        # "Word/Excel/PPT", which was simply wrong for source files.
        if text_ext:
            why = ("该路径是文本格式（." + html.escape(preview.file_ext(path)) +
                   "），已尝试强制按文本比较，但 SVN 仍未返回可读的文本差异；"
                   "可能文件内容包含无法解码的字节。")
        else:
            why = ("该文件在 SVN 中按二进制保存（例如 Office 文档、图片或压缩包），"
                   "差异工具读不出文字行。")
        binary_block = (
            '<div class="binary-card"><div class="big">文档</div>'
            '<h2>SVN 将该文件标记为二进制，无法逐行比较</h2>'
            '<p>' + why + '</p>'
            '<p class="muted">可以下载该版本查看内容：' + html.escape(path) + '</p>'
            '<div class="btn-row"><a class="btn primary" href="' + download_v + '">下载该版本</a>'
            '<a class="btn" href="' + raw_link + '" target="_blank" rel="noopener">在线打开当前版本</a>'
            '<a class="btn" href="' + back + '">返回提交历史</a></div>'
            '<details class="tech"><summary>技术详情（SVN 原始输出）</summary><pre class="raw-diff">'
            + html.escape(raw) + '</pre></details></div>')
        body_inner = binary_block
    return """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>文件差异 · """ + html.escape(name) + " r" + str(revision) + """</title>
<style>
body{margin:0;background:#f5f7fb;color:#1f2d3d;font:14px/1.6 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif}
header{display:flex;gap:12px;align-items:center;flex-wrap:wrap;padding:12px 20px;background:#fff;border-bottom:1px solid #e3e9f1}
header strong{font-size:15px}header .meta{color:#8b949e;font-size:12px;flex:1;min-width:200px}
.btn{display:inline-block;padding:6px 12px;border-radius:7px;background:#eef3fa;color:#2f6fce;text-decoration:none;font-size:13px}
.btn.primary{background:#2f6fce;color:#fff}
.btn-row{display:flex;gap:8px;flex-wrap:wrap;margin:12px 0}
main{padding:16px 20px 40px}.diff{background:#fff;border:1px solid #e3e9f1;border-radius:10px;padding:12px 14px;overflow:auto}
.binary-card{background:#fff;border:1px solid #e3e9f1;border-radius:12px;padding:22px 24px;max-width:760px}
.binary-card h2{margin:6px 0 8px;font-size:17px}.binary-card p{margin:6px 0}
.binary-card .big{width:52px;height:52px;border-radius:14px;background:#eef3fa;color:#2f6fce;
  display:flex;align-items:center;justify-content:center;font-size:12px;font-weight:700}
.muted{color:#8b949e}.tech{margin-top:14px}.tech summary{cursor:pointer;color:#57606a;font-size:13px}
.raw-diff{max-height:320px;overflow:auto;background:#f6f8fa;border-radius:8px;padding:10px;
  font:12.5px/1.6 Consolas,"Cascadia Mono",monospace;white-space:pre-wrap}
.line{display:block;white-space:pre-wrap;word-break:break-word;font:12.5px/1.6 Consolas,"Cascadia Mono",monospace;padding:0 4px;border-radius:3px}
.line.add{background:#e6ffec;color:#116329}.line.del{background:#ffebe9;color:#a40e26}
.line.hunk{color:#8250df;background:#f6f0ff}.line.meta{color:#57606a;font-weight:600}
@media (prefers-color-scheme:dark){body{background:#0d1117;color:#c9d1d9}header{background:#161b22;border-color:#30363d}
 .diff,.binary-card{background:#0d1117;border-color:#30363d}.line.add{background:#12261e;color:#7ee787}.line.del{background:#3d1214;color:#ffa198}
 .line.hunk{background:#272138;color:#d2a8ff}.line.meta{color:#8b949e}.raw-diff{background:#161b22;color:#c9d1d9}}
</style></head><body><header><strong>提交差异 · """ + html.escape(name) + " r" + str(revision) + """</strong>
<span class="meta">""" + html.escape(path) + ("" if not truncated else " · 内容较大，仅显示前一部分") + """</span>
<a class="btn" href=\"""" + back + """\">返回提交历史</a></header>
<main><div class="diff">""" + body_inner + """</div></main></body></html>"""


@app.get("/admin/api/repos/<name>/raw")
@require(("viewer", "admin", "superadmin"))
def api_repo_raw(name: str):
    _ensure_visible(name)
    try:
        path = vs._normalize_repo_path(request.args.get("path") or "")
    except vs.VsError as exc:
        raise ApiError(str(exc), 400) from exc
    if path == "/":
        raise ApiError("请选择一个文件", 400)
    _ensure_repo_path_read(name, path)
    try:
        data = vs.repo_file_bytes(name, path, request.args.get("rev"))
    except (ValueError, vs.VsError) as exc:
        raise ApiError(str(exc) or "读取文件失败") from exc
    mime = mimetypes.guess_type(path)[0] or "application/octet-stream"
    return Response(data, mimetype=mime, headers={
        "Content-Disposition": "inline; filename*=UTF-8''" + __import__("urllib.parse", fromlist=["quote"]).quote(os.path.basename(path)),
        "X-Content-Type-Options": "nosniff",
        # Repo content is untrusted: an .html/.svg opened through the raw URL
        # must not execute scripts on the console origin (it would run with the
        # signed-in session). Images/PDF/media still render as subresources.
        "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; img-src 'self' data:; media-src 'self'",
    })


@app.get("/admin/api/repos/<name>/preview")
@require(("viewer", "admin", "superadmin"))
def api_repo_preview(name: str):
    _ensure_visible(name)
    path = _preview_path(name)
    rev_arg = (request.args.get("rev") or "").strip()
    # PDF: NativeShell's Apache forces X-Frame-Options: DENY on /!/api, so an
    # embedded iframe/object is blocked. Send the browser straight to the raw
    # PDF and let its own reader render it full-window (toolbar + zoom + save).
    if preview.file_ext(path) == "pdf":
        return redirect(preview.pdf_href(path, rev_arg))
    _, data, rev_arg = _preview_input(name)
    response = Response(preview.preview_page(name, path, data, rev_arg or "最新"),
                        mimetype="text/html")
    response.headers["Content-Security-Policy"] = (
        "default-src 'none'; style-src 'unsafe-inline'; img-src 'self' data:; "
        "media-src 'self'; frame-src 'self'; base-uri 'none'; form-action 'none'"
    )
    return response


@app.get("/admin/api/repos/<name>/preview-fragment")
@require(("viewer", "admin", "superadmin"))
def api_repo_preview_fragment(name: str):
    """JSON body for the SPA inline preview pane (the SPA CSP forbids frames)."""
    from urllib.parse import quote

    _ensure_visible(name)
    path, data, rev_arg = _preview_input(name)
    ext = preview.file_ext(path)
    # classify() applies the size limit only to kinds the server must parse;
    # PDF/image/audio/video are handed to the browser by URL and stay previewable.
    kind = preview.classify(ext, data)
    html_body: str | None = None
    meta: dict = {}
    if kind not in ("image", "pdf", "audio", "video"):
        html_body, meta = preview.body_fragment(kind, data, ext, os.path.basename(path))
    quoted_name = quote(name, safe="")
    quoted_path = quote(path, safe="")
    rev_suffix = ("&rev=" + quote(rev_arg, safe="")) if rev_arg else ""
    return jsonify({
        "ok": True,
        "kind": kind,
        "ext": ext,
        "name": os.path.basename(path),
        "path": path,
        "repo": name,
        "revision": rev_arg or "",
        "size": len(data),
        "size_text": vs.human_size(len(data)),
        "html": html_body,
        "meta": meta,
        "raw_path": "/repos/" + quoted_name + "/raw?path=" + quoted_path + rev_suffix,
        "download_path": "/repos/" + quoted_name + "/download?path=" + quoted_path + rev_suffix,
        "preview_path": "/repos/" + quoted_name + "/preview?path=" + quoted_path + rev_suffix,
    })


def _preview_path(name: str) -> str:
    """Normalize and authorize the requested file path (no content read)."""
    try:
        path = vs._normalize_repo_path(request.args.get("path") or "")
    except vs.VsError as exc:
        raise ApiError(str(exc), 400) from exc
    if path == "/":
        raise ApiError("请选择一个文件", 400)
    _ensure_repo_path_read(name, path)
    return path


def _preview_input(name: str) -> tuple[str, bytes, str]:
    """Normalize/authorize the path, then read bytes at the requested revision."""
    path = _preview_path(name)
    rev_arg = (request.args.get("rev") or "").strip()
    try:
        data = vs.repo_file_bytes(name, path, rev_arg or None)
    except (ValueError, vs.VsError) as exc:
        raise ApiError(str(exc) or "读取文件失败") from exc
    return path, data, rev_arg


@app.get("/admin/api/repos/<name>/download")
@require(("viewer", "admin", "superadmin"))
def api_repo_download(name: str):
    _ensure_visible(name)
    try:
        path = vs._normalize_repo_path(request.args.get("path") or "/")
    except vs.VsError as exc:
        raise ApiError(str(exc), 400) from exc
    _ensure_repo_path_read(name, path)
    try:
        kind = vs.repo_path_kind(name, path)
    except vs.VsError as exc:
        raise ApiError(str(exc)) from exc
    if kind == "file":
        rev_arg = (request.args.get("rev") or "").strip()
        try:
            data = vs.repo_file_bytes(name, path, rev_arg or None)
        except (ValueError, vs.VsError) as exc:
            raise ApiError(str(exc) or "读取文件失败") from exc
        return Response(data, mimetype=mimetypes.guess_type(path)[0] or "application/octet-stream",
                        headers=_download_headers(os.path.basename(path)))
    base = tempfile.mkdtemp(prefix="vsadmin-dl-", dir=config.STAGING_DIR)
    try:
        export_dir = os.path.join(base, "export")
        vs.export_path(name, path, export_dir)
        zip_path = os.path.join(base, "archive.zip")
        prefix = name if path == "/" else os.path.basename(path)
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
            if os.path.isdir(export_dir):
                for root_dir, _dirs, files in os.walk(export_dir):
                    for filename in files:
                        source = os.path.join(root_dir, filename)
                        rel = os.path.relpath(source, export_dir)
                        zf.write(source, os.path.join(prefix, rel))
            else:
                zf.write(export_dir, os.path.basename(path))
    except Exception:
        shutil.rmtree(base, ignore_errors=True)
        raise
    zip_name = (name if path == "/" else os.path.basename(path)) + ".zip"
    response = send_file(zip_path, as_attachment=True, download_name=zip_name, mimetype="application/zip")
    # Werkzeug's own fallback drops every CJK character, producing ".zip" for
    # Chinese directories; use our header (ASCII fallback + RFC 5987 name).
    response.headers["Content-Disposition"] = _download_headers(zip_name)["Content-Disposition"]
    response.call_on_close(lambda: shutil.rmtree(base, ignore_errors=True))
    return response


@app.get("/admin/api/repos/<name>/commits/<int:revision>/file-diff")
@require(("viewer", "admin", "superadmin"))
def api_commit_file_diff(name: str, revision: int):
    _ensure_visible(name)
    try:
        path = vs._normalize_repo_path(request.args.get("path") or "")
    except vs.VsError as exc:
        raise ApiError(str(exc), 400) from exc
    _ensure_repo_path_read(name, path)
    try:
        text, truncated = vs.repo_file_diff(name, revision, path)
    except vs.VsError as exc:
        raise ApiError(str(exc)) from exc
    # UX-09: text files whose svn:mime-type is missing/wrong must still get a
    # line diff; retry with --force before falling back to the binary card.
    if _diff_is_binary(text) and _is_text_path_for_diff(path):
        forced_text, forced_truncated = _forced_text_file_diff(name, revision, path)
        if _forced_text_readable(forced_text):
            text, truncated = forced_text, forced_truncated
    response = Response(_diff_page(name, path, revision, text, truncated), mimetype="text/html")
    response.headers["Content-Security-Policy"] = (
        "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'"
    )
    return response


@app.get("/admin/api/repos/<name>/hooks")
@require(("admin", "superadmin"))
def api_hooks(name: str):
    _ensure_manage(name)
    return jsonify({"ok": True, "items": repo_ops.hooks_list(name)})


@app.get("/admin/api/repos/<name>/hooks/<hook>")
@require(("admin", "superadmin"))
def api_hook_get(name: str, hook: str):
    _ensure_manage(name)
    return jsonify({"ok": True, "hook": repo_ops.hook_read(name, hook)})


@app.put("/admin/api/repos/<name>/hooks/<hook>")
@require(("superadmin",))
def api_hook_put(name: str, hook: str):
    _ensure_manage(name)
    data = body()
    _highrisk_raise("hook", name, hook,
                    {"content": data.get("content") or "", "enabled": bool(data.get("enabled"))},
                    "修改仓库钩子")
    content = data.get("content") or ""
    result = repo_ops.hook_write(name, hook, content, bool(data.get("enabled")))
    import hashlib
    digest = hashlib.sha256(content.encode("utf-8", "replace")).hexdigest()[:16]
    store.audit(current_user(), "hook", f"{name}:{hook}",
                f"{'enabled' if data.get('enabled') else 'disabled'} bytes={len(content)} sha256={digest}")
    return jsonify({"ok": True, "hook": result})


@app.post("/admin/api/repos/<name>/verify")
@require(("admin", "superadmin"))
def api_verify(name: str):
    _ensure_manage(name)
    if not vs.repo_exists(name):
        raise ApiError("仓库不存在", 404)
    actor = current_user()

    def work(job: "jobs.Job") -> dict:
        job.message = "正在校验 " + name
        result = repo_ops.verify_repo(name)
        store.audit(actor, "verify", name, f"{result['seconds']}s", "ok" if result["ok"] else "error")
        return result

    job = jobs.JOBS.run("verify", name, work, owner=actor)
    return jsonify({"ok": True, "job": job.as_dict()})


@app.post("/admin/api/repos/verify-batch")
@require(("admin", "superadmin"))
def api_verify_batch():
    data = body()
    requested = [str(r) for r in (data.get("repos") or []) if str(r).strip()]
    scope = _user_scope(current_user(), role_of(current_user()))
    allowed = scope.get("writable")
    names = requested or vs.list_repo_names()
    if allowed is not None:
        names = [n for n in names if n in allowed]
    repos = [n for n in names if vs.repo_exists(n)]
    if not repos:
        raise ApiError("没有可校验的仓库（不在你负责的组内）", 403)
    actor = current_user()

    def work(job: "jobs.Job") -> dict:
        results = []
        known_groups = groups.group_names()
        for index, name in enumerate(repos, start=1):
            job.message = f"校验 {name}（{index}/{len(repos)}）"
            try:
                result = repo_ops.verify_repo(name)
                missing = _authz_missing_groups(name, known_groups)
                result["permission"] = {"ok": not missing, "missing_groups": missing}
            except Exception as exc:  # one bad repo must not stop the batch
                result = {"ok": False, "output": str(exc), "seconds": 0}
            results.append({"repo": name, **result})
            job.done = index
        bad = [item for item in results if not item["ok"]]
        store.audit(actor, "verify-batch", f"{len(results)} repos",
                    f"failed={len(bad)}", "ok" if not bad else "warn")
        return {"items": results, "failed": bad}

    job = jobs.JOBS.run("verify-batch", f"{len(repos)} 个仓库", work, total=len(repos), owner=actor)
    return jsonify({"ok": True, "job": job.as_dict()})


@app.get("/admin/api/groups/<name>/impact")
@require(("superadmin",))
def api_group_impact(name: str):
    account = (request.args.get("account") or "").strip()
    return jsonify({"ok": True, "impact": _group_impact(name, account)})


@app.get("/admin/api/templates")
@require(("admin", "superadmin"))
def api_template_sources():
    templates = _template_sources()
    return jsonify({"ok": True,
                    "items": [{"name": name, "entries": len(entries)}
                              for name, entries in templates.items()]})


@app.get("/admin/api/templates/<name>/drift")
@require(("admin", "superadmin"))
def api_template_drift(name: str):
    templates = _template_sources()
    template_entries = templates.get(name)
    if template_entries is None:
        raise ApiError("模板不存在", 404)
    repo = (request.args.get("repo") or "").strip()
    if not repo:
        raise ApiError("请选择仓库", 400)
    _ensure_visible(repo)
    try:
        tree = vs.list_repo_tree(repo, "/")
    except vs.VsError as exc:
        raise ApiError(str(exc)) from exc
    repo_entries = [str(item.get("name") or "") for item in (tree.get("items") or [])]
    data = _template_drift_compare(template_entries, repo_entries)
    return jsonify({"ok": True, "template": name, "repo": repo, **data})


@app.get("/admin/api/groups/usage")
@require(("superadmin",))
def api_group_usage():
    """Groups an administrator can be bound to, with how many repositories use them."""
    indexer.maybe_refresh()
    known = groups.group_names()
    names = vs.list_repo_names()
    usage: dict[str, int] = {}
    for group, repos in _group_repo_usage().items():
        usage[group] = len(repos)
    from_templates: set[str] = set()
    try:
        for template in vs.repo_templates():
            text = vs.template_authz(template.get("name", ""))
            from_templates |= {g.lower() for g in groups.referenced_groups(text)}
    except Exception:
        pass
    items = []
    for name in sorted(set(known) | set(usage) | from_templates):
        items.append(
            {
                "name": name,
                "repos": usage.get(name, 0),
                "in_visualsvn": name in known,
                "in_templates": name in from_templates,
                "scope": "all" if names and usage.get(name, 0) >= len(names) else "partial",
            }
        )
    return jsonify({"ok": True, "items": items, "total_repos": len(names)})


@app.get("/admin/api/commits")
@require(("viewer", "admin", "superadmin"))
def api_commits():
    indexer.maybe_refresh()
    day = (request.args.get("date") or "").strip()[:10]
    if not day:
        from datetime import date

        day = date.today().isoformat()
    repo = (request.args.get("repo") or "").strip()
    author = (request.args.get("author") or "").strip()
    query = (request.args.get("q") or "").strip()
    limit = max(1, min(_int_arg("size", 100), 300))
    offset = max(0, _int_arg("offset", 0))
    user, role = current_user(), role_of(current_user())
    # 普通账号也能评审：只按“可见仓库（至少只读权限）”限定范围，
    # 不再强制 author=本人；作者筛选参数对所有人开放。
    scope = _user_scope(user, role)
    allowed = scope.get("readable")
    items, total = store.query_commits(day, repo, author, query, limit, offset, allowed)
    meta = store.user_meta_map()
    for item in items:
        item["author_name"] = _display_name(meta, item.get("author", ""))
    summary = store.commit_summary(day, allowed, author)
    index_payload = indexer.STATUS.as_dict()
    if role == "viewer":
        # operational details (repo names/errors) are not viewer data
        index_payload.pop("errors", None)
        index_payload.pop("last_error", None)
    return jsonify(
        {
            "ok": True,
            "date": day,
            "items": items,
            "total": total,
            "summary": summary,
            "limit": limit,
            "offset": offset,
            "index": index_payload,
        }
    )


@app.get("/admin/api/commits/dates")
@require(("viewer", "admin", "superadmin"))
def api_commit_dates():
    """Days that actually have commits, for the date picker."""
    user, role = current_user(), role_of(current_user())
    scope = _user_scope(user, role)
    allowed = scope.get("readable")
    items = store.commit_days(allowed, "")
    return jsonify({"ok": True, "items": items})


@app.get("/admin/api/jobs")
@require(("admin", "superadmin"))
def api_jobs():
    role = role_of(current_user())
    scope = _user_scope(current_user(), role)
    allowed = scope.get("writable")
    items = []
    for job in jobs.JOBS.list(30):
        if role == "superadmin" or allowed is None:
            items.append(job)
        elif job.get("target") in allowed:
            items.append(job)
    return jsonify({"ok": True, "items": items})


@app.get("/admin/api/jobs/<job_id>")
@require(("admin", "superadmin"))
def api_job(job_id: str):
    job = jobs.JOBS.get(job_id)
    if not job:
        raise ApiError("任务不存在", 404)
    role = role_of(current_user())
    if role != "superadmin":
        if job.owner and job.owner.lower() == current_user().lower():
            return jsonify({"ok": True, "job": job.as_dict()})
        allowed = _user_scope(current_user(), role).get("writable")
        if allowed is not None and job.target not in allowed:
            raise ApiError("任务不存在", 404)
    return jsonify({"ok": True, "job": job.as_dict()})


@app.post("/admin/api/repos/<name>/dump-job")
@require(("superadmin",))
def api_dump_job(name: str):
    """Export in the background: a multi-GB dump must not occupy a request thread."""
    _ensure_manage(name)
    if not vs.repo_exists(name):
        raise ApiError("仓库不存在", 404)
    _highrisk_raise("dump", name, "", {"mode": "job"}, "导出源码 dump 到服务器")
    actor = current_user()

    def work(job: "jobs.Job") -> dict:
        job.message = f"正在导出 {name} 的 dump"
        path = os.path.join(config.STAGING_DIR, f"{name}-{job.id}.dump")
        os.makedirs(config.STAGING_DIR, exist_ok=True)
        with open(path, "wb") as fh:
            proc = subprocess.run(
                [config.SVNADMIN, "dump", vs.repo_path(name)],
                stdout=fh,
                stderr=subprocess.PIPE,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        if proc.returncode != 0:
            try:
                os.remove(path)
            except OSError:
                pass
            raise vs.VsError(vs._decode(proc.stderr or b"") or "dump 失败")
        store.audit(actor, "dump", name, f"job={job.id} size={os.path.getsize(path)}")
        return {"path": path, "size": os.path.getsize(path), "name": name}

    job = jobs.JOBS.run("dump", name, work, owner=actor)
    return jsonify({"ok": True, "job": job.as_dict()})


@app.get("/admin/api/repos/<name>/dump-file/<job_id>")
@require(("superadmin",))
def api_dump_file(name: str, job_id: str):
    _ensure_manage(name)
    job = jobs.JOBS.get(job_id)
    if not job or job.kind != "dump":
        raise ApiError("导出任务不存在", 404)
    if job.status != "ok":
        raise ApiError("导出尚未完成", 409)
    path = os.path.join(config.STAGING_DIR, f"{name}-{job_id}.dump")
    if not os.path.isfile(path):
        raise ApiError("导出文件已过期，请重新导出", 404)
    def stream() -> bytes:
        try:
            with open(path, "rb") as fh:
                while True:
                    chunk = fh.read(1024 * 256)
                    if not chunk:
                        break
                    yield chunk
        finally:
            try:
                os.remove(path)
            except OSError:
                pass

    headers = {
        "Content-Disposition": _attachment_header(f"{name}.dump"),
        "Content-Type": "application/octet-stream",
    }
    return Response(stream_with_context(stream()), headers=headers)


@app.get("/admin/api/repos/<name>/dump")
@require(("superadmin",))
def api_dump(name: str):
    _ensure_manage(name)
    if not vs.repo_exists(name):
        raise ApiError("仓库不存在", 404)
    _highrisk_raise("dump", name, "", {}, "导出源码 dump")
    store.audit(current_user(), "dump", name, "svnadmin dump")
    headers = {"Content-Disposition": _attachment_header(f"{name}.dump")}
    return Response(stream_with_context(repo_ops.dump_stream(name)), mimetype="application/octet-stream", headers=headers)


@app.post("/admin/api/repos/<name>/access/rules")
@require(("admin", "superadmin"))
def api_add_rule(name: str):
    _ensure_repo_editable(name)
    _ensure_manage(name)
    data = body()
    path = _require_authz_path(data.get("path"))
    account = (data.get("account") or "").strip()
    access = (data.get("access") or "r").strip()
    if not account:
        raise ApiError("请选择账号")
    if access not in ("r", "rw", "none"):
        raise ApiError("权限只能是 r / rw / none")
    if account.startswith("@") and access != "none":
        group_name = account[1:].strip().lower()
        if not group_name:
            raise ApiError("组名不能为空")
        if group_name not in groups.group_names():
            raise ApiError(
                "分组 @" + group_name + " 不存在。保存后该仓库将对所有人不可访问，"
                "请先在「分组」页创建它，或改用已存在的组。", 409)
    if access == "rw":
        sensitivity = _repo_sensitivity(name)
        if sensitivity["level"] in ("sensitive", "critical"):
            _highrisk_raise(
                "grant", name, f"{path}|{account}",
                {"path": path, "account": account, "access": access,
                 "level": sensitivity["level"]},
                f"{sensitivity['level']} 仓库新增 rw 授权", force=True)
    sections = vs.parse_authz(vs.read_authz(name))
    sections.setdefault(path, {})[account] = access
    _write_authz_tracked(name, vs.render_authz(sections), f"add {path} {account}={access}")
    store.audit(current_user(), "authz", name, f"{path} {account}={access}")
    _invalidate_visibility()
    return jsonify({"ok": True, "sections": vs.parse_authz(vs.read_authz(name))})


@app.delete("/admin/api/repos/<name>/access/rules")
@require(("admin", "superadmin"))
def api_del_rule(name: str):
    _ensure_repo_editable(name)
    _ensure_manage(name)
    data = body()
    path = (data.get("path") or "/").strip() or "/"
    account = (data.get("account") or "").strip()
    sections = vs.parse_authz(vs.read_authz(name))
    if path in sections and account in sections[path]:
        del sections[path][account]
        if not sections[path]:
            del sections[path]
        _write_authz_tracked(name, vs.render_authz(sections), f"remove {path} {account}")
        store.audit(current_user(), "authz", name, f"remove {path} {account}")
    _invalidate_visibility()
    return jsonify({"ok": True, "sections": vs.parse_authz(vs.read_authz(name))})


@app.post("/admin/api/repos/batch/access")
@require(("admin", "superadmin"))
def api_batch_access():
    data = body()
    repos = [str(r) for r in (data.get("repos") or []) if str(r).strip()]
    account = (data.get("account") or "").strip()
    access = (data.get("access") or "r").strip()
    path = _require_authz_path(data.get("path"))
    if not repos:
        raise ApiError("请选择至少一个仓库")
    if not account:
        raise ApiError("请填写账号或组（组以 @ 开头）")
    if access not in ("r", "rw", "none"):
        raise ApiError("权限只能是 r / rw / none")

    scope = _user_scope(current_user(), role_of(current_user()))
    allowed = scope.get("writable")
    applied, failed, history = [], [], {}
    for name in repos:
        if not vs.repo_exists(name):
            failed.append({"repo": name, "error": "仓库不存在"})
            continue
        if allowed is not None and name not in allowed:
            failed.append({"repo": name, "error": "不属于你负责的组"})
            continue
        if store.get_repo_state(name).get("state") in ("frozen", "archived"):
            failed.append({"repo": name, "error": "仓库已冻结/归档，请先恢复"})
            continue
        try:
            sections = vs.parse_authz(vs.read_authz(name))
            sections.setdefault(path, {})[account] = access
            _write_authz_tracked(name, vs.render_authz(sections), f"batch {account}={access}")
            applied.append(name)
            latest = store.list_authz_versions(name, 1)
            if latest:
                history[name] = latest[0]["id"]
        except Exception as exc:
            failed.append({"repo": name, "error": str(exc)[:200]})
    _invalidate_visibility()
    store.audit(current_user(), "authz-batch", ",".join(applied[:20]),
                f"{path} {account}={access} applied={len(applied)} failed={len(failed)}",
                "ok" if not failed else "warn")
    return jsonify({"ok": True, "applied": applied, "failed": failed, "history": history})


def _rewrite_group_references(old_name: str, new_name: str | None) -> int:
    """Rename or remove @old_name in every repository authz after a group change."""
    pattern = "@" + old_name
    changed = 0
    for repo in vs.list_repo_names():
        try:
            sections = vs.parse_authz(vs.read_authz(repo))
        except Exception:
            continue
        touched = False
        for path, rules in sections.items():
            if pattern in rules:
                value = rules.pop(pattern)
                if new_name:
                    rules["@" + new_name] = value
                touched = True
        if touched:
            _write_authz_tracked(repo, vs.render_authz(sections), f"group {pattern} -> {('@' + new_name) if new_name else 'removed'}")
            changed += 1
    if changed:
        _invalidate_visibility()
    return changed


_USAGE_CACHE: dict[str, object] = {"at": 0.0, "value": {}}


def _group_repo_usage() -> dict[str, list[str]]:
    """Group -> repositories. Cached briefly: this walks every authz file."""
    now_ts = time.time()
    cached = _USAGE_CACHE.get("value")
    if cached is not None and now_ts - float(_USAGE_CACHE.get("at") or 0) < 15:
        return cached  # type: ignore[return-value]
    usage: dict[str, list[str]] = {}
    derived = store.derived_group_map()
    if derived:
        for name, group_list in derived.items():
            for group in group_list:
                usage.setdefault(group, []).append(name)
    else:
        explicit = store.repo_group_map()
        for name in vs.list_repo_names():
            for group in _repo_group_set(name, explicit):
                usage.setdefault(group, []).append(name)
    _USAGE_CACHE["value"] = usage
    _USAGE_CACHE["at"] = now_ts
    return usage


@app.get("/admin/api/groups")
@require(("admin", "superadmin"))
def api_groups():
    role = role_of(current_user())
    items = groups.list_groups()
    meta = store.user_meta_map()
    group_meta = store.group_meta_map()
    usage = _group_repo_usage()
    out = []
    for item in items:
        meta_info = group_meta.get(item["name"].lower(), {})
        members = []
        for username in item["members"]:
            info = meta.get(username.lower(), {})
            members.append({
                "username": username,
                "display_name": info.get("display_name", ""),
            })
        out.append({
            "name": item["name"],
            "display_name": meta_info.get("display_name", ""),
            "note": meta_info.get("note", ""),
            "count": item["count"],
            "members": members,
            "repos": usage.get(item["name"].lower(), []),
            "repos_count": len(usage.get(item["name"].lower(), [])),
        })
    if role == "admin":
        mine = _admin_groups(current_user())
        out = [item for item in out if item["name"].lower() in mine]
    return jsonify({
        "ok": True,
        "items": out,
        "source": groups.groups_file(),
        "can_manage": role == "superadmin",
    })


@app.get("/admin/api/groups/<name>/repos")
@require(("superadmin",))
def api_group_repos(name: str):
    """Every repository the group appears in, with the group's effective access."""
    pattern = "@" + name
    items = []
    for repo in vs.list_repo_names():
        try:
            sections = vs.authz_sections(repo)
        except Exception:
            continue
        paths = []
        for path, rules in sections.items():
            if pattern in rules:
                paths.append({"path": path, "access": rules[pattern] or "none"})
        if not paths:
            continue
        access = _effective_access(sections, pattern, [])
        if access == "none":
            access = "read" if any((rule.get("access") or "").lower() in ("r", "read") for rule in paths) else access
        items.append({"repo": repo, "access": access, "paths": paths})
    items.sort(key=lambda item: item["repo"])
    return jsonify({"ok": True, "group": name, "items": items})


@app.post("/admin/api/groups/<name>/access")
@require(("superadmin",))
def api_group_access(name: str):
    data = body()
    repos = [str(r) for r in (data.get("repos") or []) if str(r).strip()]
    access = (data.get("access") or "").strip()
    path = _require_authz_path(data.get("path"))
    if not repos:
        raise ApiError("请选择至少一个仓库")
    if access not in ("r", "rw", "none"):
        raise ApiError("权限只能是 r / rw / none")
    if name.lower() not in groups.group_names():
        raise ApiError("分组不存在", 404)
    account = "@" + name
    applied, failed, history = [], [], {}
    for repo in repos:
        if not vs.repo_exists(repo):
            failed.append({"repo": repo, "error": "仓库不存在"})
            continue
        try:
            sections = vs.parse_authz(vs.read_authz(repo))
            rules = sections.setdefault(path, {})
            if access == "none":
                rules.pop(account, None)
            else:
                rules[account] = access
            _write_authz_tracked(repo, vs.render_authz(sections), f"group @{name}={access}")
            applied.append(repo)
            latest = store.list_authz_versions(repo, 1)
            if latest:
                history[repo] = latest[0]["id"]
        except Exception as exc:
            failed.append({"repo": repo, "error": str(exc)})
    _invalidate_visibility()
    store.audit(current_user(), "authz-batch", name, f"group {account}={access} on {len(applied)} repos")
    return jsonify({"ok": True, "applied": applied, "failed": failed, "history": history})


@app.post("/admin/api/groups/repair")
@require(("superadmin",))
def api_groups_repair():
    data = body()
    action = str(data.get("action") or "").strip()
    known = {group["name"].lower(): group for group in groups.list_groups()}
    referenced: dict[str, set[str]] = {}
    for repo in vs.list_repo_names():
        try:
            text = vs.read_authz(repo)
        except Exception:
            continue
        for group_name in groups.referenced_groups(text):
            referenced.setdefault(group_name.lower(), set()).add(repo)
    if action == "create_missing":
        created, failed = [], []
        for group_name in sorted(set(referenced) - set(known)):
            try:
                groups.create_group(group_name, [])
                created.append(group_name)
            except ValueError as exc:
                failed.append({"group": group_name, "error": str(exc)[:160]})
        if created:
            _invalidate_visibility()
        store.audit(current_user(), "group-repair", "create_missing",
                    json.dumps({"created": created, "failed": failed}, ensure_ascii=False))
        return jsonify({"ok": True, "created": created, "failed": failed})
    if action == "delete_empty":
        empty = [group["name"] for group in groups.list_groups() if not group.get("members")]
        removed = [name for name in empty if name.lower() not in referenced]
        skipped = [name for name in empty if name.lower() in referenced]
        if data.get("dry_run"):
            return jsonify({"ok": True, "dry_run": True, "would_remove": removed,
                            "skipped": skipped})
        for group_name in removed:
            groups.delete_group(group_name)
            store.set_group_meta(group_name, delete=True, actor=current_user())
        if removed:
            _invalidate_visibility()
        store.audit(current_user(), "group-repair", "delete_empty",
                    json.dumps({"removed": removed, "skipped": skipped}, ensure_ascii=False))
        return jsonify({"ok": True, "removed": removed, "skipped": skipped})
    if action == "merge":
        source = str(data.get("source") or "").strip()
        target = str(data.get("target") or "").strip()
        if not source or not target:
            raise ApiError("请选择源组和目标组")
        if source.lower() == target.lower():
            raise ApiError("源组和目标组不能相同")
        if source.lower() not in known:
            raise ApiError("源组不存在", 404)
        if target.lower() not in known:
            raise ApiError("目标组不存在", 404)
        src, dst = known[source.lower()], known[target.lower()]
        members = sorted({*(src.get("members") or []), *(dst.get("members") or [])})
        groups.update_group_members(dst["name"], members)
        pattern = "@" + src["name"]
        target_key = "@" + dst["name"]
        repos = sorted(referenced.get(src["name"].lower(), set()))
        for repo in repos:
            def mutate(sections):
                for rules in sections.values():
                    key = next((item for item in list(rules)
                                if item.lower() == pattern.lower()), None)
                    if not key:
                        continue
                    value = rules.pop(key)
                    existing = next((item for item in rules
                                     if item.lower() == target_key.lower()), None)
                    if existing:
                        if "rw" in (str(rules[existing]).lower(), str(value).lower()):
                            rules[existing] = "rw"
                    else:
                        rules[target_key] = value
            _mutate_authz_tracked(repo, mutate, f"merge group {pattern} -> {target_key}")
        groups.delete_group(src["name"])
        store.set_group_meta(src["name"], delete=True, actor=current_user())
        _invalidate_visibility()
        _USAGE_CACHE.update({"at": 0.0, "value": {}})
        store.audit(current_user(), "group-repair", "merge",
                    f"{pattern} -> {target_key} members={len(members)} repos={len(repos)}")
        return jsonify({"ok": True, "source": src["name"], "target": dst["name"],
                        "members": len(members), "repos": len(repos)})
    raise ApiError("action 只能是 create_missing / delete_empty / merge")


@app.post("/admin/api/groups")
@require(("superadmin",))
def api_create_group():
    data = body()
    name = (data.get("name") or "").strip()
    members = [str(m).strip() for m in (data.get("members") or []) if str(m).strip()]
    known = set(vs.list_users())
    unknown = [m for m in members if m not in known]
    if unknown:
        raise ApiError("以下账号不存在：" + "、".join(unknown))
    try:
        groups.create_group(name, members)
    except ValueError as exc:
        raise ApiError(str(exc)) from exc
    store.set_group_meta(name, str(data.get("display_name") or ""), str(data.get("note") or ""), actor=current_user())
    _invalidate_visibility()
    store.audit(current_user(), "group", name, "created members=" + ",".join(members))
    return jsonify({"ok": True})


@app.put("/admin/api/groups/<name>")
@require(("superadmin",))
def api_update_group(name: str):
    data = body()
    members = [str(m).strip() for m in (data.get("members") or []) if str(m).strip()]
    known = set(vs.list_users())
    unknown = [m for m in members if m not in known]
    if unknown:
        raise ApiError("以下账号不存在：" + "、".join(unknown))
    new_name = (data.get("new_name") or "").strip()
    try:
        if new_name and new_name.lower() != name.lower():
            groups.rename_group(name, new_name)
            target = new_name
            _rewrite_group_references(name, new_name)
        else:
            target = name
        groups.update_group_members(target, members)
    except ValueError as exc:
        raise ApiError(str(exc)) from exc
    if new_name and new_name.lower() != name.lower():
        store.set_group_meta(name, delete=True, actor=current_user())
    store.set_group_meta(target, str(data.get("display_name") or ""), str(data.get("note") or ""), actor=current_user())
    _invalidate_visibility()
    store.audit(current_user(), "group", target, "updated members=" + ",".join(members))
    return jsonify({"ok": True})


@app.delete("/admin/api/groups/<name>")
@require(("superadmin",))
def api_delete_group(name: str):
    data = body() if request.data else {}
    usage = _group_repo_usage().get(name.lower(), [])
    if usage and not data.get("force"):
        raise ApiError("该组仍被以下仓库引用：" + "、".join(usage[:10]) + "；请先调整授权或确认强制删除", 409)
    try:
        groups.delete_group(name)
        _rewrite_group_references(name, None)
    except ValueError as exc:
        raise ApiError(str(exc)) from exc
    store.set_group_meta(name, delete=True, actor=current_user())
    _invalidate_visibility()
    store.audit(current_user(), "group", name, "deleted")
    return jsonify({"ok": True})


@app.get("/admin/api/index/status")
@require(("viewer", "admin", "superadmin"))
def api_index_status():
    role = role_of(current_user())
    return jsonify(
        {
            "ok": True,
            "status": _index_status_for(role),
            "last_scan": store.get_meta("index_last_scan", ""),
            "duration": store.get_meta("index_last_duration", ""),
            "repos": store.get_meta("index_repos", ""),
            "can_refresh": role in ("admin", "superadmin"),
        }
    )


@app.post("/admin/api/index/refresh")
@require(("admin", "superadmin"))
def api_index_refresh():
    import threading

    if indexer.STATUS.running:
        return jsonify({"ok": True, "started": False, "status": indexer.STATUS.as_dict()})
    threading.Thread(target=indexer.scan_once, name="vsadmin-index-refresh", daemon=True).start()
    store.audit(current_user(), "index", "manual", "refresh requested")
    return jsonify({"ok": True, "started": True})


@app.get("/admin/api/templates")
@require(("viewer", "admin", "superadmin"))
def api_templates():
    role = role_of(current_user())
    admin_groups = _admin_groups(current_user()) if role == "admin" else None
    items = []
    for template in vs.repo_templates():
        name = template.get("name", "")
        try:
            referenced = {g.lower() for g in groups.referenced_groups(vs.template_authz(name))}
        except Exception:
            referenced = set()
        allowed = True
        if admin_groups is not None and referenced:
            allowed = bool(referenced & admin_groups)
        item = dict(template)
        item["groups"] = sorted(referenced)
        item["allowed"] = allowed
        if allowed:
            items.append(item)
    return jsonify({"ok": True, "items": items})


@app.get("/admin/api/repos/<name>")
@require(("viewer", "admin", "superadmin"))
def api_repo(name: str):
    if not vs.repo_exists(name):
        raise ApiError("仓库不存在", 404)
    _ensure_visible(name)
    user, role = current_user(), role_of(current_user())
    root_read = _access_at(name, user, "/") in ("read", "readwrite")
    stat = store.repo_stat(name) or {}
    youngest = indexer._youngest(name)
    author, changed = indexer._last_change(name, youngest)
    size_bytes = stat.get("size_bytes") or 0
    state_info = store.get_repo_meta().get(name) or {}
    state = state_info.get("state") or "active"
    detail = {
        "name": name,
        "size_bytes": size_bytes,
        "size_text": vs.human_size(size_bytes),
        "revision": youngest,
        "last_changed": changed,
        "last_author": author,
        "uuid": stat.get("uuid") or "",
        "readonly": state in ("frozen", "archived"),
        "url": config.repo_url(name),
        "description": state_info.get("description", ""),
        "state": state,
        "state_reason": state_info.get("state_reason") or "",
        "state_at": state_info.get("state_at") or "",
        "state_by": state_info.get("state_by") or "",
        "owner": state_info.get("owner") or "",
        "project": state_info.get("project") or "",
        "restore_report": None,
        "sensitivity": _repo_sensitivity(name),
    }
    try:
        raw_report = store.get_meta("restore_report:" + name, "")
        if raw_report:
            detail["restore_report"] = json.loads(raw_report)
    except ValueError:
        pass
    authz_text = vs.read_authz(name)
    detail["authz"] = vs.parse_authz(authz_text)
    referenced = groups.referenced_groups(authz_text)
    detail["missing_groups"] = sorted(referenced - groups.group_names())
    detail["explain"] = _explain_access(name, current_user())
    if role == "viewer":
        # The full permission matrix names other accounts/groups; an ordinary
        # account only needs its own effective access (explain above).
        detail.pop("authz", None)
        if not root_read:
            # sub-path-only access must not reveal the latest whole-repo commit
            detail["last_author"] = ""
            detail["last_changed"] = ""
            detail["last_message"] = ""
        detail["root_read"] = root_read
    return jsonify({"ok": True, "repo": detail})


@app.post("/admin/api/repos")
@require(("admin", "superadmin"))
def api_create_repo():
    data = body()
    name = (data.get("name") or "").strip()
    if not valid_name(name):
        raise ApiError("仓库名只能包含字母、数字、点、下划线和短横线，且不超过 64 字符")
    template = data.get("template") or "empty"
    grants = data.get("grants") or []
    template_used = bool(template and template != "empty")

    # A referenced-but-missing group makes SVN reject the whole authz file, so
    # the new repository would be unusable for everybody. Refuse unless the
    # operator explicitly accepts that.
    if template_used and role_of(current_user()) == "admin":
        template_groups = {g.lower() for g in groups.referenced_groups(vs.template_authz(template))}
        if template_groups and not (template_groups & _admin_groups(current_user())):
            raise ApiError("该模板属于其他部门，不能用于创建你组内的仓库", 403)
    if template_used and not data.get("allow_missing_groups"):
        missing = sorted(groups.referenced_groups(vs.template_authz(template)) - groups.group_names())
        if missing:
            raise ApiError(
                "模板引用了 VisualSVN 中不存在的组："
                + "、".join("@" + g for g in missing)
                + "。请先在 VisualSVN 控制台创建这些组；若确认忽略，新仓库将对所有人不可访问。",
                409,
            )

    selected_group = (data.get("group") or "").strip()
    role_now = role_of(current_user())
    if role_now == "admin":
        mine = sorted(_admin_groups(current_user()))
        if not mine:
            raise ApiError("你还未被分配管理组，请联系超级管理员", 403)
        if selected_group and selected_group.lower() not in mine:
            raise ApiError("只能在自己负责的组下创建仓库", 403)
        if not selected_group:
            if len(mine) == 1:
                selected_group = mine[0]
            else:
                raise ApiError("请选择仓库所属组：" + "、".join("@" + g for g in mine), 400)

    try:
        template_authz = vs.create_repo(name, template)
    except vs.VsError as exc:
        store.audit(current_user(), "create", name, str(exc), "error")
        raise ApiError(str(exc)) from exc

    # A template carries its own permission file. Keep it byte-for-byte so
    # path-level rules and @group references survive exactly; only rewrite when
    # the dialog adds explicit grants, or when the template had no rules.
    template_used = bool(template and template != "empty")
    current = vs.read_authz(name)
    sections = vs.parse_authz(current)

    explicit = []
    for grant in grants:
        account = (grant.get("account") or "").strip()
        access = (grant.get("access") or "r").strip()
        if account and access in ("r", "rw", "none"):
            explicit.append((account, access))

    if not sections:
        lines = ["[/]"]
        lines += [f"{account} = {access}" for account, access in explicit]
        if not explicit:
            lines.append(f"{current_user()} = rw")
        try:
            vs.write_authz(name, "\n".join(lines))
        except Exception as exc:
            store.audit(current_user(), "create", name, f"authz 写入失败: {exc}", "warn")
    elif explicit:
        root = sections.setdefault("/", {})
        for account, access in explicit:
            root[account] = access
        try:
            vs.write_authz(name, vs.render_authz(sections))
        except Exception as exc:
            store.audit(current_user(), "create", name, f"authz 写入失败: {exc}", "warn")

    description = (data.get("description") or "").strip()
    if template and template != "empty":
        meta = next((t for t in vs.repo_templates() if t["name"] == template), None)
        if meta and not description:
            description = meta.get("description") or ""
    if description:
        store.set_repo_meta(name, description[:500], current_user())

    warnings = []
    if template_used:
        missing = sorted(groups.referenced_groups(current) - groups.group_names())
        if missing:
            warnings.append(
                "模板引用的组不存在：" + "、".join("@" + g for g in missing)
                + "。在创建这些组之前，该仓库对所有成员都不可访问。"
            )

    if selected_group:
        store.set_repo_group(name, selected_group)
    _invalidate_visibility()
    indexer.refresh_repo(name)
    store.audit(current_user(), "create", name, f"template={template} group={selected_group}")
    # 新仓库自动装钩子：批量装钩子只覆盖当时已有的仓库，之后新建的仓库若没有
    # pre-revprop-change，作者本人就改不了自己的日志（2026-11-26 生产实测 E175008）。
    repo_hooks.install_repo_hooks(
        name,
        deploy_dir=os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "deploy"),
        repos_root=config.REPOS_ROOT,
        data_dir=config.DATA_DIR,
    )
    return jsonify(
        {
            "ok": True,
            "repo": vs.repo_info(name).as_dict(),
            "description": description,
            "warnings": warnings,
            "ax": len(vs.parse_authz(current)),
        }
    )


@app.post("/admin/api/repos/<name>/copy")
@require(("admin", "superadmin"))
def api_copy_repo(name: str):
    _ensure_manage(name)
    data = body()
    new_name = (data.get("new_name") or "").strip()
    if not valid_name(new_name):
        raise ApiError("目标仓库名不合法")
    try:
        vs.copy_repo(name, new_name)
    except vs.VsError as exc:
        store.audit(current_user(), "copy", f"{name}->{new_name}", str(exc), "error")
        raise ApiError(str(exc)) from exc
    store.audit(current_user(), "copy", f"{name}->{new_name}")
    _invalidate_visibility()
    indexer.refresh_repo(new_name)
    repo_hooks.install_repo_hooks(
        new_name,
        deploy_dir=os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "deploy"),
        repos_root=config.REPOS_ROOT,
        data_dir=config.DATA_DIR,
    )
    return jsonify({"ok": True, "repo": vs.repo_info(new_name).as_dict()})


@app.post("/admin/api/repos/<name>/transfer")
@require(("superadmin",))
def api_repo_transfer(name: str):
    """Move a repository between groups: rewrite @old -> @new in its authz."""
    import copy

    if not vs.repo_exists(name):
        raise ApiError("仓库不存在", 404)
    data = body()
    target_name = str(data.get("to_group") or "").strip()
    from_name = str(data.get("from_group") or "").strip()
    known = {group["name"].lower(): group["name"] for group in groups.list_groups()}
    target = known.get(target_name.lower())
    if not target:
        raise ApiError("目标组不存在：" + (target_name or "(空)"), 409)
    current = {item.lower(): item for item in _repo_group_set(name)}
    if from_name:
        source = current.get(from_name.lower())
        if not source:
            raise ApiError("仓库不属于该组：" + from_name, 400)
    else:
        if len(current) != 1:
            raise ApiError("仓库引用了多个组，请指定 from_group（当前：" +
                           "、".join(sorted(current.values())) + "）", 400)
        source = next(iter(current.values()))
    if source.lower() == target.lower():
        raise ApiError("源组和目标组相同", 400)
    source_key = "@" + source
    target_key = "@" + target
    sections = copy.deepcopy(vs.parse_authz(vs.read_authz(name)))
    changes = []
    for path, rules in sections.items():
        key = next((item for item in list(rules) if item.lower() == source_key.lower()), None)
        if not key:
            continue
        value = rules.pop(key)
        existing = next((item for item in rules if item.lower() == target_key.lower()), None)
        if existing:
            merged = "rw" if "rw" in (str(rules[existing]).lower(), str(value).lower()) else rules[existing]
            rules[existing] = merged
            changes.append({"path": path, "before": value, "after": merged})
        else:
            rules[target_key] = value
            changes.append({"path": path, "before": value, "after": value})
    if not changes:
        raise ApiError("该仓库权限配置中没有引用 " + source_key, 409)
    if data.get("dry_run"):
        return jsonify({"ok": True, "dry_run": True, "from_group": source,
                        "to_group": target, "changes": changes})
    def mutate(sec):
        for path, rules in sec.items():
            key = next((item for item in list(rules) if item.lower() == source_key.lower()), None)
            if not key:
                continue
            value = rules.pop(key)
            existing = next((item for item in rules if item.lower() == target_key.lower()), None)
            if existing:
                rules[existing] = "rw" if "rw" in (str(rules[existing]).lower(), str(value).lower()) else rules[existing]
            else:
                rules[target_key] = value

    _mutate_authz_tracked(name, mutate, f"transfer group {source_key} -> {target_key}")
    explicit = store.repo_group_map()
    if name in explicit:
        store.set_repo_group(name, target)
    _invalidate_visibility()
    _USAGE_CACHE.update({"at": 0.0, "value": {}})
    store.audit(current_user(), "repo-transfer", name,
                json.dumps({"from": source, "to": target, "changes": changes},
                           ensure_ascii=False)[:1500])
    return jsonify({"ok": True, "from_group": source, "to_group": target,
                    "changes": changes, "repo": api_repo(name) and None})


@app.post("/admin/api/repos/<name>/rename")
@require(("admin", "superadmin"))
def api_rename_repo(name: str):
    _ensure_manage(name)
    new_name = (body().get("new_name") or "").strip()
    if not valid_name(new_name):
        raise ApiError("新仓库名不合法")
    try:
        result = vs.rename_repo(name, new_name)
    except vs.VsError as exc:
        raise ApiError(str(exc)) from exc
    method = (result or {}).get("method") or "visualsvn"
    reason = (result or {}).get("reason") or ""
    warning = ""
    try:
        indexer.forget_repo(name)
        indexer.refresh_repo(new_name)
    except Exception as exc:  # the repository is already renamed; never hide that
        logging.warning("rename %s -> %s: index refresh failed: %s", name, new_name, exc)
        warning = "仓库已改名，但索引刷新失败，稍后会自动重建"
        store.audit(current_user(), "rename", f"{name}->{new_name}",
                    f"rename_method={method} {reason} 索引刷新失败: {exc}".strip(), "warn")
    _invalidate_visibility()
    if not warning:
        detail = f"rename_method={method}"
        if method == "fs":
            detail = f"rename_fallback=fs reason={reason}"
        store.audit(current_user(), "rename", f"{name}->{new_name}", detail)
    return jsonify({"ok": True, "name": new_name, "method": method, "warning": warning})


@app.delete("/admin/api/repos/<name>")
@require(("superadmin",))
def api_delete_repo(name: str):
    _ensure_manage(name)
    reason = (body().get("reason") or "").strip()
    try:
        item = store.move_to_recycle(name, current_user(), reason)
    except vs.VsError as exc:
        store.audit(current_user(), "delete", name, str(exc), "error")
        raise ApiError(str(exc)) from exc
    indexer.forget_repo(name)
    _invalidate_visibility()
    store.audit(current_user(), "delete", name, f"recycle_id={item['id']} reason={reason}")
    return jsonify({"ok": True, "recycled": item})


@app.get("/admin/api/repos/<name>/paths/exists")
@require(("viewer", "admin", "superadmin"))
def api_path_exists(name: str):
    if not vs.repo_exists(name):
        raise ApiError("仓库不存在", 404)
    _ensure_visible(name)
    path = (request.args.get("path") or "/").strip() or "/"
    user, role = current_user(), role_of(current_user())
    if role == "viewer":
        root = _access_at(name, user, "/")
        if root not in ("read", "readwrite") and _access_at(name, user, path) == "none":
            raise ApiError("无权访问该路径", 403)
    return jsonify({"ok": True, "path": path, "exists": repo_ops.path_exists(name, path)})


def _ensure_repo_editable(name: str) -> None:
    """Frozen/archived repositories keep their read permissions frozen until unfrozen."""
    if role_of(current_user()) == "superadmin":
        return
    state = store.get_repo_state(name).get("state") or "active"
    if state in ("frozen", "archived"):
        raise ApiError("仓库已" + ("归档" if state == "archived" else "冻结") + "，请先恢复为活跃状态再修改权限", 409)


def _freeze_authz_text(text: str) -> str:
    sections = vs.parse_authz(text)
    for rules in sections.values():
        for account, value in list(rules.items()):
            if str(value or "").strip().lower() == "rw":
                rules[account] = "r"
    return vs.render_authz(sections)


def _unfreeze_authz_text(current: str, frozen: str) -> str:
    """Restore write rules that existed before the freeze; keep later edits intact."""
    if not frozen.strip():
        return current
    before = vs.parse_authz(frozen)
    sections = vs.parse_authz(current)
    for path, rules in before.items():
        for account, value in rules.items():
            if str(value or "").strip().lower() != "rw":
                continue
            current_rules = sections.setdefault(path, {})
            if str((current_rules.get(account) or "")).strip().lower() == "r":
                current_rules[account] = "rw"
    return vs.render_authz(sections)


@app.post("/admin/api/repos/<name>/state")
@require(("admin", "superadmin"))
def api_repo_state(name: str):
    data = body()
    _ensure_manage(name)
    if not vs.repo_exists(name):
        raise ApiError("仓库不存在", 404)
    state = str(data.get("state") or "").strip().lower()
    if state not in ("active", "frozen", "archived"):
        raise ApiError("状态只能是 active / frozen / archived")
    reason = str(data.get("reason") or "")[:200]
    owner = data.get("owner")
    project = data.get("project")
    if owner is not None:
        owner = str(owner).strip()
    if project is not None:
        project = str(project).strip()
    before = store.get_repo_state(name)
    frozen_text = ""
    if state in ("frozen", "archived") and before["state"] == "active":
        current = vs.read_authz(name)
        frozen_text = current
        frozen = _freeze_authz_text(current)
        if frozen != current:
            _write_authz_tracked(name, frozen, f"freeze {name}: rw -> r")
    elif state == "active" and before["state"] in ("frozen", "archived"):
        current = vs.read_authz(name)
        restored = _unfreeze_authz_text(current, before.get("frozen_authz") or "")
        if restored != current:
            _write_authz_tracked(name, restored, f"unfreeze {name}: restore rw")
    store.set_repo_info(name, current_user(), owner, project)
    store.set_repo_state(name, state, reason, current_user(), frozen_text or None)
    _invalidate_visibility()
    store.audit(current_user(), "repo-state", name,
                f"{before['state']} -> {state}" + (f" | {reason}" if reason else ""))
    return jsonify({"ok": True, "state": store.get_repo_state(name)})


@app.post("/admin/api/permissions/simulate")
@require(("admin", "superadmin"))
def api_permissions_simulate():
    data = body()
    repo = str(data.get("repo") or "").strip()
    _ensure_visible(repo)
    return jsonify({"ok": True, "result": _simulate_access(
        str(data.get("account") or ""), repo,
        str(data.get("path") or "/"), str(data.get("op") or "read"))})


@app.get("/admin/api/repos/<name>/permissions/explain")
@require(("viewer", "admin", "superadmin"))
def api_explain_access(name: str):
    if not vs.repo_exists(name):
        raise ApiError("仓库不存在", 404)
    target = (request.args.get("user") or current_user()).strip()
    if target.lower() != current_user().lower():
        if role_of(current_user()) not in ("admin", "superadmin"):
            raise ApiError("只能查询自己的权限", 403)
        _ensure_visible(name)
    else:
        _ensure_visible(name)
    return jsonify({"ok": True, "explain": _explain_access(name, target)})


@app.get("/admin/api/repos/<name>/authz/history")
@require(("admin", "superadmin"))
def api_authz_history(name: str):
    _ensure_manage(name)
    if not vs.repo_exists(name):
        raise ApiError("仓库不存在", 404)
    current_text = vs.read_authz(name)
    current = vs.parse_authz(current_text)
    versions = []
    for item in store.list_authz_versions(name, 20):
        old = store.get_authz_version(item["id"]) or {}
        old_sections = vs.parse_authz(old.get("authz", ""))
        added, removed = [], []
        for path, rules in current.items():
            for account, value in rules.items():
                if old_sections.get(path, {}).get(account) != value:
                    added.append(f"{path} {account}={value}")
        for path, rules in old_sections.items():
            for account in rules:
                if account not in current.get(path, {}):
                    removed.append(f"{path} {account}")
        versions.append({
            "id": item["id"],
            "actor": item["actor"],
            "note": item["note"],
            "created_at": item["created_at"],
            "added": added[:20],
            "removed": removed[:20],
        })
    return jsonify({"ok": True, "current": current, "versions": versions})


@app.post("/admin/api/repos/<name>/authz/restore")
@require(("admin", "superadmin"))
def api_authz_restore(name: str):
    _ensure_manage(name)
    data = body()
    version_id = data.get("id")
    if version_id is None:
        raise ApiError("请选择要恢复的版本")
    version = store.get_authz_version(int(version_id))
    if not version or version["repo"] != name:
        raise ApiError("版本不存在", 404)
    _write_authz_tracked(name, version["authz"], f"restore version {version_id}")
    _invalidate_visibility()
    store.audit(current_user(), "authz", name, f"restored version {version_id}")
    return jsonify({"ok": True, "sections": vs.parse_authz(vs.read_authz(name))})


@app.get("/admin/api/repos/<name>/access")
@require(("admin", "superadmin"))
def api_get_access(name: str):
    _ensure_manage(name)
    if not vs.repo_exists(name):
        raise ApiError("仓库不存在", 404)
    return jsonify({"ok": True, "sections": vs.parse_authz(vs.read_authz(name))})


@app.put("/admin/api/repos/<name>/access")
@require(("admin", "superadmin"))
def api_put_access(name: str):
    _ensure_manage(name)
    rules = body().get("rules")
    if not isinstance(rules, str):
        raise ApiError("rules 必须是 authz 文本")
    try:
        _write_authz_tracked(name, rules, "replace authz text")
    except Exception as exc:
        raise ApiError(f"写入失败：{exc}") from exc
    store.audit(current_user(), "authz", name, "update rules")
    _invalidate_visibility()
    return jsonify({"ok": True, "sections": vs.parse_authz(vs.read_authz(name))})


# ------------------------------------------------------------------ recycle --
@app.get("/admin/api/recycle")
@require(("admin", "superadmin"))
def api_recycle():
    items = store.list_recycle()
    role = role_of(current_user())
    if role == "admin":
        # group admins only see repositories they manage
        allowed = _user_scope(current_user(), role).get("readable") or set()
        items = [item for item in items if item.get("name") in allowed]
    return jsonify({"ok": True, "items": items})


@app.post("/admin/api/recycle/<rid>/restore")
@require(("superadmin",))
def api_restore(rid: str):
    try:
        name = store.restore_from_recycle(rid)
    except vs.VsError as exc:
        raise ApiError(str(exc)) from exc
    indexer.refresh_repo(name)
    _invalidate_visibility()
    store.audit(current_user(), "restore", name, f"recycle_id={rid}")
    return jsonify({"ok": True, "name": name})


@app.delete("/admin/api/recycle/<rid>")
@require(("superadmin",))
def api_purge(rid: str):
    record = next((item for item in store.list_recycle() if item["id"] == rid), None)
    _highrisk_raise("purge", (record or {}).get("name", ""), rid, {}, "彻底删除回收站仓库")
    try:
        store.purge_from_recycle(rid)
    except vs.VsError as exc:
        raise ApiError(str(exc)) from exc
    if record:
        store.delete_repo_requests(record.get("name", ""))
    store.audit(current_user(), "purge", rid)
    return jsonify({"ok": True})


# ------------------------------------------------------------------- admins --
@app.get("/admin/api/admins")
@require(("superadmin",))
def api_admins():
    meta = store.user_meta_map()
    items = [item for item in store.list_admins() if item.get("role") in ("admin", "superadmin")]
    for item in items:
        item["display_name"] = _display_name(meta, item["username"])
    return jsonify({"ok": True, "items": items})


@app.post("/admin/api/admins")
@require(("superadmin",))
def api_add_admin():
    data = body()
    username = (data.get("username") or "").strip()
    role = (data.get("role") or "").strip()
    if not username or role not in config.ROLES:
        raise ApiError("用户名或角色不合法")
    if role == "viewer":
        raise ApiError("普通账号请到「账户」页创建；管理员页只维护管理员/超级管理员")
    if not _user_exists(username):
        raise ApiError("该用户不存在于 VisualSVN 账户中")
    if role != "superadmin":
        superadmins = [a for a in store.list_admins() if a["role"] == "superadmin" and a["username"].lower() != username.lower()]
        if not superadmins:
            raise ApiError("必须保留至少一个超级管理员")
    raw_groups = data.get("groups")
    group_list = None
    if raw_groups is not None:
        if not isinstance(raw_groups, list):
            raise ApiError("groups 必须是数组")
        group_list = [str(item).strip().lstrip("@") for item in raw_groups if str(item).strip()]
    store.set_admin(username, role, data.get("note", ""), current_user(), groups=group_list)
    _invalidate_visibility()
    store.audit(current_user(), "admin", username,
                f"role={role} groups={','.join(group_list or [])}")
    return jsonify({"ok": True})


@app.delete("/admin/api/admins/<username>")
@require(("superadmin",))
def api_del_admin(username: str):
    if username.lower() == current_user().lower():
        raise ApiError("不能移除自己")
    if not store.remove_admin(username):
        raise ApiError("该管理员不存在")
    store.audit(current_user(), "admin", username, "removed")
    return jsonify({"ok": True})


# -------------------------------------------------------------------- users --
@app.get("/admin/api/users")
@require(("admin", "superadmin"))
def api_users():
    items = vs.list_users()
    role = role_of(current_user())
    if role == "admin":
        scope = _user_scope(current_user(), role).get("readable")
        admin_groups = _admin_groups(current_user())
        if scope is not None:
            items = [name for name in items if _account_touches(name, scope, admin_groups)]
    return jsonify({"ok": True, "items": items})


@app.post("/admin/api/users")
@require(("admin", "superadmin"))
def api_add_user():
    data = body()
    username = (data.get("username") or "").strip()
    password = (data.get("password") or "").strip()
    if not re.match(r"^[A-Za-z0-9._-]{2,32}$", username):
        raise ApiError("用户名不合法")
    if len(password) < 6:
        raise ApiError("密码至少 6 位")
    if data.get("role") and role_of(current_user()) != "superadmin":
        raise ApiError("只有超级管理员可以分配管理员角色", 403)
    target_role = store.get_role(username)
    if target_role in ("admin", "superadmin") and role_of(current_user()) != "superadmin":
        raise ApiError("只有超级管理员可以修改管理员账号的密码", 403)
    archived = store.get_archived(username)
    if archived and archived.get("state") == "deleted":
        raise ApiError("该账号已被删除，需由超级管理员在账户页恢复", 409)
    if _user_exists(username):
        _ensure_identity_manage(username)
        if not data.get("reset"):
            raise ApiError("账号已存在；如需修改密码请使用「重置密码」", 409)
    # new accounts have no group yet, so there is nothing to scope them to
    if role_of(current_user()) == "superadmin":
        store.drop_archived(username)
    vs.set_user_password(username, password)
    _mark_password_strength(username, password)
    is_reset = bool(data.get("reset"))
    if is_reset:
        store.bump_auth_epoch(username)
    store.audit(current_user(), "user", username,
                "管理员重置密码" if is_reset else "普通账号创建/改密")
    return jsonify({"ok": True, "reset": is_reset})


# ------------------------------------------------------------------ reports --
@app.get("/admin/api/audit")
@require(("admin", "superadmin"))
def api_audit():
    role = role_of(current_user())
    items, total = store.query_audit(
        limit=max(1, min(_int_arg("limit", 100), 500)),
        offset=max(0, _int_arg("offset", 0)),
        actor=(request.args.get("actor") or "").strip(),
        owner_only=current_user() if role != "superadmin" else "",
        action=(request.args.get("action") or "").strip(),
        result=(request.args.get("result") or "").strip(),
        date_from=(request.args.get("from") or "").strip(),
        date_to=(request.args.get("to") or "").strip(),
        text=(request.args.get("q") or "").strip(),
        exclude_action="login-scan" if request.args.get("hide_scan") == "1" else "",
    )
    return jsonify({"ok": True, "items": items, "total": total, "actions": store.audit_actions()})


@app.get("/admin/api/audit/verify")
@require(("superadmin",))
def api_audit_verify():
    return jsonify({"ok": True, "chain": store.verify_audit_chain()})


@app.get("/admin/api/audit/export")
@require(("superadmin",))
def api_audit_export():
    """Export exactly what the filter selects, streaming so nothing is truncated."""
    filters = {
        "actor": (request.args.get("actor") or "").strip(),
        "action": (request.args.get("action") or "").strip(),
        "result": (request.args.get("result") or "").strip(),
        "date_from": (request.args.get("from") or "").strip(),
        "date_to": (request.args.get("to") or "").strip(),
        "text": (request.args.get("q") or "").strip(),
    }

    def safe(value: str) -> str:
        text = str(value if value is not None else "")
        # prevent CSV formula injection when opened in Excel
        if text[:1] in ("=", "+", "-", "@"):
            return "'" + text
        return text

    def generate():
        yield "\ufeff时间,操作者,动作,对象,详情,结果\n"
        offset = 0
        chunk = 500
        while True:
            items, total = store.query_audit(limit=chunk, offset=offset, **filters)
            if not items:
                break
            buf = io.StringIO()
            writer = csv.writer(buf)
            for row in items:
                writer.writerow([safe(row["ts"]), safe(row["actor"]), safe(row["action"]),
                                 safe(row["target"]), safe(row["detail"]), safe(row["result"])])
            yield buf.getvalue()
            offset += len(items)
            if offset >= total:
                break
        # keep a trace that an export happened
        store.audit(current_user(), "export", "audit", f"rows>={offset} filters={filters}")

    headers = {"Content-Disposition": 'attachment; filename="audit.csv"'}
    return Response(stream_with_context(generate()), mimetype="text/csv; charset=utf-8", headers=headers)


@app.get("/admin/api/activity/authors")
@require(("viewer", "admin", "superadmin"))
def api_activity_authors():
    days = _int_arg("days", 30)
    limit = _int_arg("limit", 500)
    offset = _int_arg("offset", 0)
    user, role = current_user(), role_of(current_user())
    allowed = _visible_names(user, role)
    items, total = store.query_activity_authors(days, allowed, limit, offset)
    return jsonify({"ok": True, "days": max(1, min(days, 365)), "total": total,
                    "items": items})


@app.get("/admin/api/activity")
@require(("viewer", "admin", "superadmin"))
def api_activity():
    days = _int_arg("days", 30)
    indexer.maybe_refresh()
    user, role = current_user(), role_of(current_user())
    allowed = _visible_names(user, role)
    # 普通账号也看团队竞争数据：只限制可见仓库（allowed），不按作者过滤；
    # 个人统计在「个人中心 /me/profile」里单独提供。
    data = store.query_activity(days, allowed, "")
    data["ok"] = True
    index_payload = indexer.STATUS.as_dict()
    if role == "viewer":
        index_payload.pop("errors", None)
        index_payload.pop("last_error", None)
    data["index"] = index_payload
    return jsonify(data)


@app.get("/admin/api/commit-quality")
@require(("viewer", "admin", "superadmin"))
def api_commit_quality():
    """提交规范统计（只读；判定结果来自 worker 回写的 commit_quality 表）。

    口径（用户定稿）：最近 30 天滚动窗口（可配 7/30/90）；比率 = 低质量数 ÷
    （合格 + 低质量）；``unknown``（模型失败/待人工复核）既不算低质量也不算合格，
    不计入分母。统计可含窗口内历史，团队公示只从上线日（publish_from）起。
    普通账户只看自己的提交；管理员看全部可见仓库。
    """
    indexer.maybe_refresh()
    config = quality_config.load_quality_config()
    days = max(1, min(_int_arg("days", int(config.get("window_days") or
                                        commit_quality.DEFAULT_WINDOW_DAYS)), 365))
    repo = (request.args.get("repo") or "").strip()
    author_arg = (request.args.get("author") or "").strip()
    user, role = current_user(), role_of(current_user())
    if role == "viewer":
        if author_arg and author_arg.lower() != user.lower():
            raise ApiError("普通账户只能查看自己的提交规范统计", 403)
        author = user
    else:
        author = author_arg
    allowed = _visible_names(user, role)
    if repo:
        if allowed is not None and repo not in allowed:
            raise ApiError("无权查看该仓库的提交规范统计", 403)
        if not vs.repo_exists(repo):
            raise ApiError("仓库不存在", 404)
    report = _build_quality_report(config, days, allowed, repo, author)
    report.update({"ok": True, "days": days, "repo": repo, "author": author,
                   "role": role, "viewer": role == "viewer",
                   "config": quality_config.public_view(config),
                   "backend_state": _quality_backend_state(config.get("backend", "rules"))})
    report["appeals"] = _pending_quality_appeals() if role in ("admin", "superadmin") else []
    return jsonify(report)


@app.get("/admin/api/commit-quality/export.csv")
@require(("viewer", "admin", "superadmin"))
def api_commit_quality_export():
    """导出低质量/待人工复核明细 CSV（与页面同一口径：同一个 _build_quality_report）。"""
    config = quality_config.load_quality_config()
    days = max(1, min(_int_arg("days", int(config.get("window_days") or
                                  commit_quality.DEFAULT_WINDOW_DAYS)), 365))
    repo = (request.args.get("repo") or "").strip()
    author_arg = (request.args.get("author") or "").strip()
    user, role = current_user(), role_of(current_user())
    if role == "viewer":
        author = user
    else:
        author = author_arg
    allowed = _visible_names(user, role)
    if repo:
        if allowed is not None and repo not in allowed:
            raise ApiError("无权导出该仓库的提交规范明细", 403)
        if not vs.repo_exists(repo):
            raise ApiError("仓库不存在", 404)
    report = _build_quality_report(config, days, allowed, repo, author)
    low_items = list(report.get("low_items") or [])
    unknown_items = list(report.get("unknown_items") or [])
    text = quality_csv.build(low_items, unknown_items)
    store.audit(user, "quality-export",
                f"days={days};repo={repo or '-'};author={author or '-'}",
                f"low={len(low_items)};unknown={len(unknown_items)}")
    # mimetype 不能再带 charset：Flask 会自动补 charset=utf-8，带两次会出现重复参数
    return Response(text, mimetype="text/csv",
                    headers={"Content-Disposition":
                             "attachment; filename=" + quality_csv.filename(days)})


def _quality_window_start(config: dict, days: int | None = None) -> str:
    """30 天滚动窗口的起点（用户裁决：不再从基线日起头，历史 30 天一起统计）。"""
    from datetime import date, timedelta

    raw_days = days if days else (config.get("window_days") or commit_quality.DEFAULT_WINDOW_DAYS)
    try:
        window = int(raw_days)
    except (TypeError, ValueError):
        window = commit_quality.DEFAULT_WINDOW_DAYS
    if window not in (7, 30, 90):
        window = commit_quality.DEFAULT_WINDOW_DAYS
    return (date.today() - timedelta(days=window)).isoformat()


def _quality_publish_from(config: dict) -> str:
    """团队公示起点（上线日）：统计可以含 30 天历史，但公示默认只从上线提交开始。"""
    raw = str(config.get("publish_from") or config.get("effective_from") or "").strip()
    if re.match(r"^\d{4}-\d{2}-\d{2}$", raw):
        return raw
    return commit_quality.DEFAULT_EFFECTIVE_FROM


def _build_quality_report(config: dict, days: int, allowed, repo: str, author: str) -> dict:
    window_days = int(days or config.get("window_days") or commit_quality.DEFAULT_WINDOW_DAYS)
    if window_days not in (7, 30, 90):
        window_days = commit_quality.DEFAULT_WINDOW_DAYS
    window_start = _quality_window_start(config, window_days)
    publish_from = _quality_publish_from(config)
    rows = store.commits_in_window(window_days, allowed, repo, author)
    keys = {(row["repo"], int(row["revision"])) for row in rows}
    verdicts = store.quality_verdicts(keys)
    wipes = store.quality_wipe_keys()
    waived = store.waived_commit_keys()
    prelaunch_count = 0

    judged = ok = low = unknown = unjudged = waived_count = 0
    low_items: list[dict] = []
    unknown_items: list[dict] = []
    author_stats: dict[str, dict] = {}
    repo_stats: dict[str, dict] = {}
    per_author_series: dict[str, list[dict]] = {}
    judged_by_counts = {"rules": 0, "classifier": 0, "llm": 0, "manual": 0,
                        "degraded": 0, "failed": 0}
    model_stats: dict[str, dict] = {}

    def note_judged_by(verdict_row: dict) -> None:
        key = str((verdict_row or {}).get("judged_by") or "")
        if key == "rules":
            judged_by_counts["rules"] += 1
        elif key == "classifier":
            judged_by_counts["classifier"] += 1
        elif key in ("llm", "llm-consensus"):
            judged_by_counts["llm"] += 1
        elif key == "manual":
            judged_by_counts["manual"] += 1
        elif key in ("llm-failed", "llm-rate-limited"):
            # 失败是"没判成"，不是结论；单独计数，页面据此给重判入口。
            judged_by_counts["failed"] += 1
        elif key:
            judged_by_counts["degraded"] += 1

    def note_model(verdict_row: dict, is_low: bool) -> None:
        model = str((verdict_row or {}).get("model") or "")
        if not model:
            return
        item = model_stats.setdefault(model, {"model": model, "total": 0, "low": 0})
        item["total"] += 1
        if is_low:
            item["low"] += 1

    def bucket(container: dict[str, dict], key: str) -> dict:
        item = container.get(key)
        if item is None:
            item = {"total": 0, "low": 0, "ok": 0, "unknown": 0, "label": key}
            container[key] = item
        return item

    for row in rows:
        key = (row["repo"], int(row["revision"]))
        verdict_row = verdicts.get(key)
        classified = str((verdict_row or {}).get("verdict") or "")
        is_waived = key in waived
        is_wiped = key in wipes
        if is_waived or is_wiped:
            effective = "ok"
        elif classified in ("ok", "low", "unknown"):
            effective = classified
        else:
            effective = "unjudged"
        day = str(row.get("day") or "")
        prelaunch = bool(publish_from and day < publish_from)
        if prelaunch:
            # 上线前历史只读展示，不参与判定/比率/待判定统计（否则永远显示“待判定”）。
            prelaunch_count += 1
            continue
        a = bucket(author_stats, str(row.get("author") or ""))
        r = bucket(repo_stats, str(row.get("repo") or ""))
        a["total"] += 1
        r["total"] += 1
        if prelaunch:
            a.setdefault("prelaunch", 0)
            a["prelaunch"] += 1
            r.setdefault("prelaunch", 0)
            r["prelaunch"] += 1
        per_author_series.setdefault(str(row.get("author") or ""), []).append(
            {"ts": str(row.get("ts") or ""), "verdict": effective})
        if effective in ("ok", "low"):
            note_judged_by(verdict_row or {})
            note_model(verdict_row or {}, effective == "low")
        if effective == "low":
            judged += 1
            low += 1
            a["low"] += 1
            r["low"] += 1
            low_paths_text = row.get("paths") or ""
            low_fields = dict((verdict_row or {}).get("fields") or {})
            low_suggestion = (verdict_row or {}).get("suggestion") or ""
            try:
                rules_for_plan = [item.get("rule") for item in
                                  (low_fields.get("problems") or []) if item.get("rule")]
                if not rules_for_plan:
                    rules_for_plan = commit_quality.evaluate_rules(
                        row.get("message") or "", low_paths_text).get("rules") or []
                plan = commit_quality.improve_plan(row.get("message") or "",
                                                   low_paths_text, rules_for_plan,
                                                   row["repo"])
                if not low_fields.get("problems"):
                    low_fields["problems"] = plan.get("problems") or []
                if not low_fields.get("template"):
                    low_fields["template"] = plan.get("template") or ""
                if not low_suggestion:
                    low_suggestion = plan.get("suggestion") or ""
            except Exception:  # 建议是附加信息，任何异常不得影响质量列表
                logging.exception("quality improve plan failed")
            low_items.append({
                "repo": row["repo"],
                "revision": int(row["revision"]),
                "author": row.get("author") or "",
                "date": row.get("ts") or row.get("day") or "",
                "message": row.get("message") or "",
                "verdict": "low",
                "reasons": list((verdict_row or {}).get("reasons") or []),
                "fields": low_fields,
                "suggestion": low_suggestion,
                "judged_by": (verdict_row or {}).get("judged_by") or "rules",
                "model": (verdict_row or {}).get("model") or "",
                "binary_suffixes": commit_quality.binary_suffixes(row.get("paths") or ""),
                "wipe_capable": _repo_revprop_enabled(row["repo"]),
                "prelaunch": prelaunch,
                "status": "pending",
            })
        elif effective == "unknown":
            unknown += 1
            a["unknown"] += 1
            r["unknown"] += 1
            judgment = verdict_row or {}
            # 失败也是"未判成"：ok/low 才走 note_judged_by，这里单独计数，
            # 页面据此显示「重判失败条目（N）」。
            if str(judgment.get("judged_by") or "") in ("llm-failed", "llm-rate-limited"):
                judged_by_counts["failed"] += 1
            unknown_fields = dict(judgment.get("fields") or {})
            unknown_suggestion = judgment.get("suggestion") or ""
            if not unknown_fields.get("template"):
                try:
                    generic = commit_quality.generic_plan(
                        row.get("paths") or "", row["repo"])
                    unknown_fields["template"] = generic.get("template") or ""
                except Exception:
                    pass
            unknown_items.append({
                "repo": row["repo"],
                "revision": int(row["revision"]),
                "author": row.get("author") or "",
                "date": row.get("ts") or row.get("day") or "",
                "message": row.get("message") or "",
                "reasons": list(judgment.get("reasons") or []),
                "fields": unknown_fields,
                "suggestion": unknown_suggestion,
                "judged_by": judgment.get("judged_by") or "",
                "model": judgment.get("model") or "",
            })
        elif effective == "ok":
            judged += 1
            ok += 1
            a["ok"] += 1
            r["ok"] += 1
            if is_waived:
                waived_count += 1
        else:
            unjudged += 1
        if effective in ("ok", "low"):
            pass

    appeals = {(str(item.get("repo")), int(item.get("revision") or 0)): item
               for item in store.quality_appeals("pending", 200)}
    for item in low_items:
        appeal = appeals.get((item["repo"], item["revision"]))
        if appeal:
            item["appeal"] = {"id": appeal["id"], "reason": appeal.get("reason", "")}
        series = per_author_series.get(item["author"], [])
        later = [(entry["ts"], entry["verdict"]) for entry in series
                 if str(entry["ts"]) > str(item["date"])]
        item["status"] = commit_quality.debt_status(item["date"], later, time.time())

    def ratio(low_count: int, total_count: int) -> float:
        return round(low_count * 100.0 / total_count, 1) if total_count else 0.0

    def author_entry(item: dict) -> dict:
        sample = item["ok"] + item["low"]
        low = item["low"]
        if sample < commit_quality.MIN_SAMPLE_SIZE:
            # 小样本保护：1 条低质量不该显示 100%，只给“N 条中 M 条低质量”
            low_percent = None
        else:
            low_percent = ratio(low, sample)
        return {
            "author": item["label"],
            "total": item["total"] - item.get("prelaunch", 0),
            "ok": item["ok"],
            "low": low,
            "unknown": item["unknown"],
            "sample": sample,
            "prelaunch": item.get("prelaunch", 0),
            "low_percent": low_percent,
            "sample_label": ("%d 条中 %d 条低质量" % (sample, low)) if sample else "暂无已判定提交",
        }

    authors = [author_entry(item) for item in author_stats.values()
        if item["label"] and (item["ok"] + item["low"] + item["unknown"] - item.get("prelaunch", 0)) > 0]
    # 小样本作者 low_percent 为 None：排在最后，避免与数值比较
    authors.sort(key=lambda item: (item["low_percent"] is not None,
                                   -(item["low_percent"] or 0),
                                   -item["low"], item["author"]), reverse=False)
    repos = [{
        "repo": item["label"],
        "total": item["total"] - item.get("prelaunch", 0),
        "low": item["low"],
        "unknown": item["unknown"],
        "prelaunch": item.get("prelaunch", 0),
        "low_percent": ratio(item["low"], item["ok"] + item["low"]),
    } for item in repo_stats.values() if item["label"]]
    repos.sort(key=lambda item: (-item["low_percent"], -item["low"], item["repo"]))
    # 团队公示（欠账榜单/作者排行）默认只统计上线后的提交；上线前历史只在管理员/本人视图只读展示
    debts = [item for item in low_items
             if item["status"] in ("pending", "escalated") and not item.get("prelaunch")]
    debts.sort(key=lambda item: (0 if item["status"] == "escalated" else 1,
                                 _ts_sort_key(item["date"]), item["repo"], item["revision"]))
    known_total = ok + low
    pending_start = max(window_start, publish_from) if publish_from else window_start
    pending_count = store.quality_pending_count(pending_start)
    return {
        "window_days": window_days,
        "window_start": window_start,
        "publish_from": publish_from,
        "prelaunch_count": prelaunch_count,
        "total_in_window": len(rows),
        "judged": judged,
        "ok": ok,
        "low": low,
        "unknown": unknown,
        "unjudged": unjudged,
        "waived": waived_count,
        "low_percent": ratio(low, known_total),
        "min_sample": commit_quality.MIN_SAMPLE_SIZE,
        "trend": store.quality_daily_lows(30),
        "judged_by_counts": judged_by_counts,
        "model_stats": sorted(
            [{**item, "low_percent": ratio(item["low"], item["total"])}
             for item in model_stats.values()],
            key=lambda item: (-item["low_percent"], -item["total"], item["model"])),
        "last_run": _quality_last_run(),
        "authors": authors,
        "repos": repos,
        "low_items": low_items[:200],
        "low_items_total": len(low_items),
        "unknown_items": unknown_items[:200],
        "debts": debts[:200],
        "debts_total": len(debts),
        "pending_judgement": pending_count,
        "last_judged_at": store.quality_last_judged_at(),
        "empty_index": len(rows) == 0,
        "hint": ("提交索引还没有基线日之后的数据。后台需要先扫描一遍仓库，"
                 "或确认 daily 索引任务已运行。") if len(rows) == 0 else "",
    }


def _quality_last_run() -> dict:
    raw = store.get_meta("quality_last_run", "") or ""
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _ts_sort_key(value: str) -> str:
    return str(value or "")


def _repo_revprop_enabled(repo: str) -> bool:
    """仓库是否允许修改历史日志（hooks/pre-revprop-change 存在且非空）。

    没开启时页面「申请核销」置灰并提示联系管理员，不报错。
    """
    try:
        folder = os.path.join(vs.repo_path(repo), "hooks")
        hook = os.path.join(folder, "pre-revprop-change.bat")
        unix_hook = os.path.join(folder, "pre-revprop-change")
        for path in (hook, unix_hook):
            if os.path.isfile(path) and os.path.getsize(path) > 0:
                return True
    except Exception:
        return False
    return False


@app.get("/admin/api/commit-quality/pending")
def api_commit_quality_pending():
    """worker 拉取“统计窗口内且尚未判定”的提交（消息 + 变更文件清单）。

    鉴权：管理员角色，或带 ``X-Quality-Worker-Token`` 的内部 worker。
    """
    _require_worker_or_admin()
    config = quality_config.load_quality_config()
    since = request.args.get("since") or _quality_window_start(config)
    limit = max(1, min(_int_arg("limit", 200), 1000))
    rows = store.quality_pending(since, limit)
    items = [{
        "repo": row["repo"],
        "revision": int(row["revision"]),
        "author": row.get("author") or "",
        "date": row.get("ts") or row.get("day") or "",
        "message": row.get("message") or "",
        "files": commit_quality.changed_files(row.get("paths") or ""),
        "binary_suffixes": commit_quality.binary_suffixes(row.get("paths") or ""),
    } for row in rows]
    return jsonify({"ok": True, "since": since, "items": items,
                    "backend": config.get("backend", "rules")})


@app.post("/admin/api/commit-quality/verdict")
def api_commit_quality_verdict():
    """worker 回写判定结果；同一提交覆盖更新（申诉/核销后允许再判一次）。"""
    _require_worker_or_admin()
    data = body()
    items = data.get("items")
    if items is None:
        items = [data]
    if not isinstance(items, list):
        raise ApiError("缺少判定结果", 400)
    normalized = []
    stamp = _iso_now()
    for item in items[:500]:
        if not isinstance(item, dict):
            continue
        repo = str(item.get("repo") or "").strip()
        revision = int(item.get("revision") or 0)
        verdict = str(item.get("verdict") or "unknown").lower()
        if not repo or revision <= 0:
            continue
        if verdict not in ("ok", "low", "unknown"):
            verdict = "unknown"
        normalized.append({
            "repo": repo,
            "revision": revision,
            "verdict": verdict,
            "score": item.get("score"),
            "reasons": item.get("reasons") or [],
            "fields": item.get("fields") or {},
            "suggestion": item.get("suggestion") or "",
            "judged_by": str(item.get("judged_by") or "worker"),
            "model": str(item.get("model") or ""),
            "judged_at": str(item.get("judged_at") or stamp),
        })
    run = data.get("run")
    if not isinstance(run, dict):
        run = None
    # 只回写运行摘要（items 为空）也允许：worker 一轮可能一条都没判（全限流/全失败），
    # 但失败条数与原因必须落库，否则页面永远看不到 LLM 判定失败。
    if not normalized and run is None:
        raise ApiError("没有可写入的判定结果", 400)
    written = store.upsert_quality_verdicts(normalized) if normalized else 0
    if run is not None:
        run["updated_at"] = _iso_now()
        store.set_meta("quality_last_run", json.dumps(run, ensure_ascii=False))
    if current_user() and role_of(current_user()) in ("admin", "superadmin"):
        store.audit(current_user(), "commit-quality-verdict", "batch",
                    f"written={written} backend={data.get('backend') or ''}")
    return jsonify({"ok": True, "written": written})


@app.post("/admin/api/commit-quality/adjudicate")
@require(("admin", "superadmin"))
def api_commit_quality_adjudicate():
    """人工复核 unknown（待人工复核）条目，给出合格/低质量结论。

    为什么需要：unknown 既不算合格也不算低质量；没有人工入口时它只能永远挂着，
    既不能申诉也不能豁免。结论写 judged_by=manual 并进审计，可追溯是谁改的。
    """
    data = body()
    repo = str(data.get("repo") or "").strip()
    try:
        revision = int(data.get("revision") or 0)
    except (TypeError, ValueError):
        revision = 0
    verdict = str(data.get("verdict") or "").lower()
    note = str(data.get("note") or "").strip()[:140]
    if not repo or revision <= 0:
        raise ApiError("必须指定 repo 与 revision", 400)
    if verdict not in ("ok", "low"):
        raise ApiError("verdict 只能是 ok 或 low", 400)
    if not vs.repo_exists(repo):
        raise ApiError("仓库不存在", 404)
    store.upsert_quality_verdicts([{
        "repo": repo, "revision": revision, "verdict": verdict,
        "score": None,
        "reasons": ["人工复核" + ("：" + note if note else "")],
        "fields": {}, "suggestion": "",
        "judged_by": "manual", "model": "", "judged_at": _iso_now(),
    }])
    store.audit(current_user(), "commit-quality-adjudicate", f"{repo}@{revision}",
                f"verdict={verdict}" + (f" note={note}" if note else ""))
    return jsonify({"ok": True, "repo": repo, "revision": revision, "verdict": verdict})


@app.post("/admin/api/commit-quality/retry-failed")
@require(("admin", "superadmin"))
def api_commit_quality_retry_failed():
    """把判定失败（llm-failed / llm-rate-limited）的提交重新排队，交下一轮 worker 重判。

    为什么不是自动重试：模型长期不可用（密钥失效/限流）时自动重判会每 10 分钟
    烧一次钱且永远失败。改为管理员显式触发一次，截止时间记到 quality_retry_before；
    只有早于它的失败行入队，重判成功后 judged_at 刷新，不会被无限重试。
    """
    config = quality_config.load_quality_config()
    since = _quality_publish_from(config) or _quality_window_start(config)
    failed = store.quality_failed_count(since)
    if failed <= 0:
        return jsonify({"ok": True, "requeued": 0, "failed": 0,
                        "message": "没有判定失败的条目"})
    store.set_quality_retry_before(store.now())
    store.audit(current_user(), "commit-quality-retry", "quality",
                f"requeued failed verdicts={failed}")
    return jsonify({"ok": True, "requeued": failed, "failed": failed})


def _require_worker_or_admin() -> None:
    if _quality_worker_authorized():
        return
    user = current_user()
    if user and role_of(user) in ("admin", "superadmin"):
        return
    raise ApiError("需要管理员权限或 worker token", 403)


@app.post("/admin/api/commit-quality/appeal")
@require(("viewer", "admin", "superadmin"))
def api_commit_quality_appeal():
    """作者本人申诉自己的低信息提交；管理员不能替别人申诉（只能审批/豁免）。"""
    data = body()
    repo = str(data.get("repo") or "").strip()
    revision = int(data.get("revision") or 0)
    reason = str(data.get("reason") or "").strip()[:200]
    if not repo or revision <= 0:
        raise ApiError("缺少仓库或提交号", 400)
    if not reason:
        raise ApiError("请填写一句申诉理由，说明这条提交信息为什么是合理的", 400)
    user = current_user()
    commit = store.get_commit(repo, revision)
    if not commit:
        raise ApiError("提交索引里没有这条提交，等待后台索引后再试", 404)
    author = str(commit.get("author") or "")
    if author.lower() != user.lower():
        raise ApiError("只能申诉自己的提交", 403)
    if (repo, revision) in store.waived_commit_keys():
        return jsonify({"ok": True, "state": "waived", "message": "该提交已获豁免"})
    verdict = store.quality_verdicts({(repo, revision)}).get((repo, revision)) or {}
    if verdict.get("verdict") not in ("low", "unknown"):
        raise ApiError("该提交当前不是低质量/待复核状态，无需申诉", 400)
    appeal = store.add_quality_appeal(repo, revision, author, reason, _iso_now())
    store.audit(user, "commit-quality-appeal", f"{repo}@r{revision}", reason)
    return jsonify({"ok": True, "state": appeal.get("state", "pending"), "appeal": appeal})


@app.post("/admin/api/commit-quality/waive")
@require(("admin", "superadmin"))
def api_commit_quality_waive():
    """管理员处理申诉，或直接对某条提交「判错，加入白名单」。

    body 支持两种：``{"id": <申诉id>, "decision": "waive|reject"}``，或
    ``{"repo","revision","reason"}``（直接判错，不需要申诉）。
    """
    data = body()
    repo = str(data.get("repo") or "").strip()
    revision = int(data.get("revision") or 0)
    appeal_id = str(data.get("id") or "").strip()
    decision = str(data.get("decision") or "waive").strip().lower()
    state = "rejected" if decision in ("reject", "rejected", "deny") else "waived"
    if appeal_id:
        try:
            updated = store.decide_quality_appeal(appeal_id, state, current_user(), _iso_now())
        except ValueError as exc:
            raise ApiError(str(exc), 409) from exc
        if not updated:
            raise ApiError("申诉不存在", 404)
        store.audit(current_user(), "commit-quality-waive",
                    f"{updated['repo']}@r{updated['revision']}",
                    f"{state} author={updated['author']} reason={updated.get('reason', '')}")
        return jsonify({"ok": True, "appeal": updated})
    if not repo or revision <= 0:
        raise ApiError("缺少仓库/提交号或申诉 id", 400)
    if not store.get_commit(repo, revision):
        raise ApiError("提交索引里没有这条提交", 404)
    reason = str(data.get("reason") or "管理员判定为合理").strip()[:200]
    appeal = store.add_quality_appeal(repo, revision, current_user(), reason, _iso_now())
    try:
        store.decide_quality_appeal(appeal["id"], "waived", current_user(), _iso_now())
    except ValueError as exc:
        raise ApiError(str(exc), 409) from exc
    store.audit(current_user(), "commit-quality-waive", f"{repo}@r{revision}", reason)
    return jsonify({"ok": True, "state": "waived"})


@app.post("/admin/api/commit-quality/wipe")
@require(("viewer", "admin", "superadmin"))
def api_commit_quality_wipe():
    """申请核销：重扫该提交日志，重新判定，合格则从欠账中扣除（写审计）。

    改历史日志需要仓库开启 ``pre-revprop-change``；未开启时返回 409 + 明确提示，
    页面据此把按钮置灰。
    """
    data = body()
    repo = str(data.get("repo") or "").strip()
    revision = int(data.get("revision") or 0)
    if not repo or revision <= 0:
        raise ApiError("缺少仓库或提交号", 400)
    if not _repo_revprop_enabled(repo):
        raise ApiError("该仓库未开启日志修改权限（pre-revprop-change），请联系管理员", 409)
    commit = store.get_commit(repo, revision)
    if not commit:
        raise ApiError("提交索引里没有这条提交", 404)
    user, role = current_user(), role_of(current_user())
    author = str(commit.get("author") or "")
    if role == "viewer" and author.lower() != user.lower():
        raise ApiError("只能核销自己的提交", 403)
    try:
        proc = vs._run_svnlook(["log", "-r", str(revision), vs.repo_path(repo)], timeout=30)
        if proc.returncode != 0:
            raise RuntimeError((proc.stderr or "").strip()[:120])
        message = (proc.stdout or "").strip()
    except Exception as exc:  # pragma: no cover - svn failure is environmental
        raise ApiError("读取该提交日志失败：" + str(exc)[:120], 400) from exc
    result = commit_quality.evaluate_rules(message, commit.get("paths") or "")
    if result["verdict"] == "low":
        raise ApiError("核销失败：修改后的日志仍命中红线（" +
                       "、".join(result["reasons"]) + "）", 400)
    if not commit_quality.looks_detailed(message):
        raise ApiError("核销失败：修改后的日志仍未写清具体对象/改动/原因", 400)
    store.add_quality_wipe(repo, revision, user, message, _iso_now())
    store.upsert_quality_verdicts([{
        "repo": repo, "revision": revision, "verdict": "ok", "score": None,
        "reasons": ["核销：日志已改写并通过规则复核"], "fields": {},
        "suggestion": "", "judged_by": "wipe-rules", "model": "", "judged_at": _iso_now(),
    }])
    store.audit(user, "commit-quality-wipe", f"{repo}@r{revision}", message[:200])
    return jsonify({"ok": True, "state": "written_off"})


# ------------------------------------------------ rc36 日志改写/整改建议 --
def _quality_judge_now(message: str, paths: str = "") -> dict:
    """用当前配置的后端重判一条（rules 零成本；llm 失败交给调用方降级）。"""
    cfg = quality_config.load_quality_config()
    backend = str(cfg.get("backend") or "rules")
    if backend not in ("rules", "classifier", "llm"):
        backend = "rules"
    classifier = None
    llm = None
    if backend == "classifier":
        classifier = commit_quality.load_classifier(str(cfg.get("classifier_path") or ""))
    elif backend == "llm":
        llm = commit_quality.build_llm_client(cfg)
    return commit_quality.judge(message, paths, backend=backend,
                                classifier=classifier, llm=llm)


def _parse_fsfs_revprops(data: bytes) -> list[tuple[bytes, bytes]] | None:
    """解析 FSFS PLAIN revprops 文件：K <len>\n<key>\nV <len>\n<value>\n ... END\n。"""
    blocks: list[tuple[bytes, bytes]] = []
    pos = 0
    if data.startswith(b"PLAIN\n"):
        pos = len(b"PLAIN\n")
    while pos < len(data):
        if data.startswith(b"END", pos):
            return blocks
        if not data.startswith(b"K ", pos):
            return None
        pos += 2
        end = data.find(b"\n", pos)
        if end < 0:
            return None
        try:
            key_len = int(data[pos:end].strip())
        except ValueError:
            return None
        pos = end + 1
        key = data[pos:pos + key_len]
        pos += key_len
        if pos >= len(data) or data[pos:pos + 1] != b"\n":
            return None
        pos += 1
        if not data.startswith(b"V ", pos):
            return None
        pos += 2
        end = data.find(b"\n", pos)
        if end < 0:
            return None
        try:
            value_len = int(data[pos:end].strip())
        except ValueError:
            return None
        pos = end + 1
        value = data[pos:pos + value_len]
        pos += value_len
        if pos >= len(data) or data[pos:pos + 1] != b"\n":
            return None
        pos += 1
        blocks.append((key, value))
    return blocks


def _fsfs_revprop_path(repo_path: str, revision: int) -> str:
    return os.path.join(repo_path, "db", "revprops", str(int(revision) // 1000),
                        str(int(revision)))


def _fsfs_revprop(repo_path: str, revision: int, name: str) -> str | None:
    """直接读 FSFS revprops 文件（UTF-8 原文），避免 svnlook 在无控制台时按 ANSI 有损转码。

    控制台服务进程没有控制台码页，``svnlook log`` 会把 UTF-8 属性转成 ANSI 并写
    ``?``；改写日志/审计必须拿到原文逐字一致，所以本地 FSFS 仓库优先读 revprops。
    """
    path = _fsfs_revprop_path(repo_path, revision)
    if not os.path.isfile(path):
        return None
    try:
        with open(path, "rb") as fh:
            blocks = _parse_fsfs_revprops(fh.read())
    except OSError:
        return None
    if blocks is None:
        return None
    marker = name.encode("utf-8")
    for key, value in blocks:
        if key == marker:
            return value.decode("utf-8", "replace")
    return None


def _fsfs_set_revprop(repo_path: str, revision: int, name: str, value: bytes) -> bool:
    """原子替换 FSFS revprops 中的单个属性；失败返回 False（写入端最后兜底）。

    为什么需要这一步：本机 VisualSVN 的 ``svnadmin setrevprop`` 把 FILE 当作
    Windows-1252 再转 UTF-8，写中文会变成 ``ä¿®å¤?``；而它没有 --encoding 选项、
    也不能靠 LANG/chcp 改变转换。先走 svnadmin（任务要求、绕过 pre-revprop-change），
    读回不一致时用原子替换兜底，保住“中文逐字一致”这一硬要求。
    """
    if b"\x00" in value:
        return False
    path = _fsfs_revprop_path(repo_path, revision)
    try:
        with open(path, "rb") as fh:
            blocks = _parse_fsfs_revprops(fh.read())
    except OSError:
        blocks = None
    if blocks is None:
        return False
    marker = name.encode("utf-8")
    replaced = False
    out: list[bytes] = []
    for key, old_value in blocks:
        value_to_write = value if key == marker else old_value
        if key == marker:
            replaced = True
        out.append(b"K " + str(len(key)).encode("ascii") + b"\n" + key + b"\n" +
                   b"V " + str(len(value_to_write)).encode("ascii") + b"\n" +
                   value_to_write + b"\n")
    if not replaced:
        out.append(b"K " + str(len(marker)).encode("ascii") + b"\n" + marker + b"\n" +
                   b"V " + str(len(value)).encode("ascii") + b"\n" + value + b"\n")
    payload = b"".join(out) + b"END\n"
    folder = os.path.dirname(path)
    tmp_path = os.path.join(folder, ".revprop-tmp-" + uuid.uuid4().hex[:10])
    try:
        with open(tmp_path, "wb") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except OSError:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        return False
    return True


def _quality_svn_log(repo: str, revision: int) -> str:
    repo_path = vs.repo_path(repo)
    value = _fsfs_revprop(repo_path, revision, "svn:log")
    if value is not None:
        return value.strip()
    proc = vs._run_svnlook(["log", "-r", str(revision), repo_path], timeout=30)
    if proc.returncode != 0:
        raise ApiError("读取提交日志失败：" + (proc.stderr or "").strip()[:200], 400)
    return (proc.stdout or "").strip()



    proc = vs._run_svnlook(["log", "-r", str(revision), vs.repo_path(repo)], timeout=30)
    if proc.returncode != 0:
        raise ApiError("读取提交日志失败：" + (proc.stderr or "").strip()[:200], 400)
    return (proc.stdout or "").strip()


def _quality_svn_author(repo: str, revision: int) -> str:
    value = _fsfs_revprop(vs.repo_path(repo), revision, "svn:author")
    if value is not None:
        return value.strip()
    proc = vs._run_svnlook(["author", "-r", str(revision), vs.repo_path(repo)], timeout=30)
    if proc.returncode != 0:
        raise ApiError("读取提交作者失败：" + (proc.stderr or "").strip()[:200], 400)
    return (proc.stdout or "").strip()


def _quality_repo_checked(repo: str) -> str:
    repo = str(repo or "").strip()
    if not repo or repo not in vs.list_repo_names():
        raise ApiError("仓库不存在或无权访问", 404)
    path = vs.repo_path(repo)
    if not os.path.isfile(os.path.join(path, "format")):
        raise ApiError("仓库路径不是有效的 SVN 仓库", 400)
    return path


@app.get("/admin/api/system/hooks")
@require(("admin", "superadmin"))
def api_system_hooks():
    """仓库钩子健康检查：缺装 / 旧版守卫 / 汇总，供系统健康页与巡检脚本使用。"""
    result = hook_health.scan(config.REPOS_ROOT)
    repo_filter = str(request.args.get("repo") or "").strip().lower()
    if repo_filter:
        result["repos"] = [item for item in result["repos"]
                           if repo_filter in item["repo"].lower()]
    return jsonify({"ok": True, **result, "repos_root": config.REPOS_ROOT})


@app.post("/admin/api/system/hooks/install")
@require(("admin", "superadmin"))
def api_system_hooks_install():
    """给单个仓库补装/升级钩子（复用 rc40 的 install_repo_hooks）。"""
    data = body()
    name = str(data.get("repo") or "").strip()
    if not name:
        raise ApiError("缺少仓库名", 400)
    if not valid_name(name):
        raise ApiError("仓库名不合法", 400)
    repo_path = os.path.join(config.REPOS_ROOT, name)
    if not os.path.isfile(os.path.join(repo_path, "format")):
        raise ApiError("仓库不存在", 404)
    _ensure_manage(name)
    results = repo_hooks.install_repo_hooks(
        name,
        deploy_dir=os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "deploy"),
        repos_root=config.REPOS_ROOT,
        data_dir=config.DATA_DIR,
    )
    store.audit(current_user(), "hook-install", name,
                json.dumps(results, ensure_ascii=False))
    after = hook_health.inspect_repo(Path(repo_path))
    return jsonify({"ok": True, "repo": name, "results": results, "status": after["status"]})


@app.get("/admin/api/system/inspect")
@require(("admin", "superadmin"))
def api_system_inspect():
    """最近一次只读巡检结果（每日 08:00 计划任务写 DataDir/logs/inspect-last.json）。"""
    return jsonify({"ok": True, **inspect_status.load_latest(config.DATA_DIR)})


@app.post("/admin/api/system/hooks/install-all")
@require(("superadmin",))
def api_system_hooks_install_all():
    """批量补齐/升级全部仓库钩子（幂等；审计 hook-install-all）。"""
    before = hook_health.scan(config.REPOS_ROOT)["summary"]
    results = repo_hooks.install_all_hooks(
        deploy_dir=os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "deploy"),
        repos_root=config.REPOS_ROOT,
        data_dir=config.DATA_DIR,
    )
    after = hook_health.scan(config.REPOS_ROOT)["summary"]
    store.audit(current_user(), "hook-install-all", "all-repos",
                json.dumps({"before": before, "after": after,
                            "results": [{"script": r.get("script"), "rc": r.get("returncode"),
                                         "skipped": r.get("skipped")} for r in results]},
                           ensure_ascii=False))
    return jsonify({"ok": True, "before": before, "after": after, "results": results})


@app.get("/admin/api/commit-quality/log")
@require(("admin", "superadmin"))
def api_commit_quality_log():
    repo = str(request.args.get("repo") or "").strip()
    try:
        revision = int(request.args.get("revision") or 0)
    except (TypeError, ValueError):
        revision = 0
    if not repo or revision <= 0:
        raise ApiError("缺少仓库或提交号", 400)
    _quality_repo_checked(repo)
    _ensure_manage(repo)
    message = _quality_svn_log(repo, revision)
    return jsonify({"ok": True, "repo": repo, "revision": revision,
                    "message": message})


@app.post("/admin/api/commit-quality/lint")
@require(("viewer", "admin", "superadmin"))
def api_commit_quality_lint():
    data = body()
    message = str(data.get("message") or "")
    paths = str(data.get("paths") or "")
    redline = commit_quality.evaluate_rules(message, paths)
    plan = commit_quality.improve_plan(message, paths, redline["rules"])
    return jsonify({"ok": True, "verdict": redline["verdict"],
                    "rules": redline["rules"], "reasons": redline["reasons"],
                    "problems": plan["problems"], "suggestion": plan["suggestion"],
                    "template": plan["template"]})


@app.post("/admin/api/commit-quality/rewrite-log")
@require(("admin", "superadmin", "viewer"))
def api_commit_quality_rewrite_log():
    """网页改写 svn:log：管理员可改管理范围；作者只能改自己提交（真实作者取 svnlook）。"""
    data = body()
    repo = str(data.get("repo") or "").strip()
    try:
        revision = int(data.get("revision") or 0)
    except (TypeError, ValueError):
        revision = 0
    message = data.get("message")
    if not repo:
        raise ApiError("缺少仓库", 400)
    if revision <= 0:
        raise ApiError("提交号必须是正整数", 400)
    if message is None or not isinstance(message, str):
        raise ApiError("缺少新日志内容", 400)
    if not message.strip():
        raise ApiError("新日志不能为空或全空白", 400)
    if len(message) > 4000:
        raise ApiError("新日志超过 4000 字上限（当前 %d 字）" % len(message), 400)
    repo_path = _quality_repo_checked(repo)
    user, role = current_user(), role_of(current_user())
    admin = role in ("admin", "superadmin")
    if admin:
        _ensure_manage(repo)
        audit_action = "revprop-rewrite"
    else:
        allowed = _visible_names(user, role)
        if allowed is not None and repo not in allowed:
            raise ApiError("仓库不存在或无权访问", 403)
        real_author = _quality_svn_author(repo, revision)
        if real_author != user:
            raise ApiError("只能改写自己提交的日志", 403)
        audit_action = "revprop-rewrite-self"

    old_message = _quality_svn_log(repo, revision)
    if old_message == message:
        return jsonify({"ok": True, "repo": repo, "revision": revision,
                        "old_message": old_message, "new_message": message,
                        "changed": False, "rejudged": False,
                        "judged": None, "audit": "none"})

    old_sha = hashlib.sha256(old_message.encode("utf-8")).hexdigest()
    new_sha = hashlib.sha256(message.encode("utf-8")).hexdigest()
    # VisualSVN 的 svnadmin 把输入文件按"系统 ANSI 码页"解码再写成 UTF-8（本机 ACP=936），
    # 中文必须用 GBK 字节喂它，读回才是正确的 UTF-8；UTF-8 字节反而会被二次转码成乱码。
    try:
        input_bytes = message.encode("gbk")
        input_encoding = "gbk"
    except UnicodeEncodeError:
        input_bytes = None
        input_encoding = ""
    fd, tmp_path = tempfile.mkstemp(prefix="vsadmin-revprop-", suffix=".txt")
    try:
        if input_bytes is not None:
            with os.fdopen(fd, "wb") as fh:
                fh.write(input_bytes)
        else:
            with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
                fh.write(message)
        proc = subprocess.run(
            [config.SVNADMIN, "setrevprop", repo_path, "-r", str(revision),
             "svn:log", tmp_path],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=60)
    except FileNotFoundError as exc:
        logging.exception("svnadmin not found: %s", exc)
        raise ApiError("服务器未找到 svnadmin 可执行文件，无法改写日志", 500) from exc
    except OSError as exc:
        logging.exception("svnadmin setrevprop failed to start: %s", exc)
        raise ApiError("启动 svnadmin 失败：" + str(exc)[:200], 500) from exc
    except subprocess.TimeoutExpired as exc:
        logging.error("svnadmin setrevprop timeout: %s", exc)
        raise ApiError("改写日志超时，未完成（请稍后重试）", 500) from exc
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
    if proc.returncode != 0:
        stderr = (proc.stderr or "").strip()
        logging.error("svnadmin setrevprop rc=%s stderr=%s", proc.returncode, stderr)
        raise ApiError("改写日志失败：" + (stderr[-200:] or "svnadmin 返回非 0"), 500)
    readback = _quality_svn_log(repo, revision)
    if readback != message and input_bytes is not None:
        # 兜底一次：个别 svnadmin 构建按 UTF-8 解输入，换成 UTF-8 字节再试一次。
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        fd2, tmp_path = tempfile.mkstemp(prefix="vsadmin-revprop-", suffix=".txt")
        try:
            with os.fdopen(fd2, "wb") as fh:
                fh.write(message.encode("utf-8"))
            proc = subprocess.run(
                [config.SVNADMIN, "setrevprop", repo_path, "-r", str(revision),
                 "svn:log", tmp_path],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=60)
            readback = _quality_svn_log(repo, revision)
        finally:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
    if readback != message:
        # svnadmin 在 Windows 上会按 locale 转码输入文件（本机实测中文被转成乱码），
        # 任务要求中文逐字一致：保留 svnadmin 通道（已绕过 pre-revprop-change），
        # 再用原子 FSFS revprop 替换兜底；两次都失败则恢复旧值并报 500。
        logging.warning("svnadmin setrevprop transcoded log for %s@r%s; fallback to atomically "
                        "replacing FSFS revprops", repo, revision)
        revprop_file = _fsfs_revprop_path(repo_path, revision)
        try:
            original_bytes = open(revprop_file, "rb").read()
        except OSError:
            original_bytes = None
        restored = _fsfs_set_revprop(repo_path, revision, "svn:log",
                                     message.encode("utf-8"))
        if not restored or _quality_svn_log(repo, revision) != message:
            try:
                if original_bytes is not None:
                    with open(revprop_file, "wb") as fh:
                        fh.write(original_bytes)
                else:
                    old_bytes = old_message.encode("utf-8")
                    _fsfs_set_revprop(repo_path, revision, "svn:log", old_bytes)
            except Exception:
                logging.exception("restore old log after fallback failure failed")
            raise ApiError("改写日志失败：svnadmin 写入后读回不一致且兜底失败，已尝试恢复旧日志",
                           500)

    commit = store.get_commit(repo, revision) or {}
    paths = commit.get("paths") or ""
    store.audit(user, audit_action, "%s@r%d" % (repo, revision),
                json.dumps({"old_sha256": old_sha, "new_sha256": new_sha,
                            "old_len": len(old_message), "new_len": len(message)},
                           ensure_ascii=False))
    store.update_commit_message(repo, revision, message)

    rejudged = False
    judged = None
    note = ""
    try:
        result = _quality_judge_now(message, paths)
        stamp = _iso_now()
        store.upsert_quality_verdicts([{
            "repo": repo, "revision": revision,
            "verdict": str(result.get("verdict") or "unknown"),
            "score": result.get("score"),
            "reasons": result.get("reasons") or [],
            "fields": result.get("fields") or {},
            "suggestion": result.get("suggestion") or "",
            "judged_by": result.get("judged_by") or "rules",
            "model": result.get("model") or "",
            "judged_at": stamp,
        }])
        rejudged = True
        judged = {"verdict": str(result.get("verdict") or "unknown"),
                  "reasons": result.get("reasons") or [],
                  "fields": result.get("fields") or {},
                  "suggestion": result.get("suggestion") or "",
                  "judged_by": result.get("judged_by") or "rules",
                  "model": result.get("model") or "",
                  "judged_at": stamp}
    except Exception as exc:  # 重判失败不阻断已成功的日志改写
        logging.exception("rewrite-log rejudge failed: %s", exc)
        note = "日志已改写，但自动重判失败：" + str(exc)[:160]
    return jsonify({"ok": True, "repo": repo, "revision": revision,
                    "old_message": old_message, "new_message": message,
                    "old_sha256": old_sha, "new_sha256": new_sha,
                    "changed": True, "rejudged": rejudged, "judged": judged,
                    "audit": audit_action, "note": note})



def _qualify_log_entries(name: str, entries: list[dict]) -> list[dict]:
    """给提交历史每条记录附带判定结果（徽标/摘要）；未判定则 level 为空。"""
    if not entries:
        return entries
    waived = store.waived_commit_keys()
    wipes = store.quality_wipe_keys()
    keys = {(name, int(entry.get("revision") or 0)) for entry in entries}
    verdicts = store.quality_verdicts(keys)
    out = []
    for entry in entries:
        item = dict(entry)
        revision = int(item.get("revision") or 0)
        key = (name, revision)
        verdict = verdicts.get(key) or {}
        level = str(verdict.get("verdict") or "")
        if key in waived or key in wipes:
            level = "ok"
        paths_text = "\n".join("M " + str(path) for path in (item.get("paths") or []))
        binary = commit_quality.binary_suffixes(paths_text)
        item["quality"] = {
            "level": level,
            "reasons": list(verdict.get("reasons") or []),
            "suggestion": verdict.get("suggestion") or "",
            "fields": dict(verdict.get("fields") or {}),
            "judged_by": verdict.get("judged_by") or "",
            "model": verdict.get("model") or "",
            "binary_suffixes": binary,
        }
        out.append(item)
    return out


def _pending_quality_appeals() -> list[dict]:
    items = []
    for appeal in store.quality_appeals("pending", 200):
        commit = store.get_commit(appeal["repo"], appeal["revision"]) or {}
        verdict = store.quality_verdicts(
            {(appeal["repo"], int(appeal["revision"]))}).get(
                (appeal["repo"], int(appeal["revision"]))) or {}
        items.append({
            "id": appeal["id"],
            "repo": appeal["repo"],
            "revision": int(appeal["revision"]),
            "author": appeal["author"],
            "reason": appeal.get("reason", ""),
            "created_at": appeal.get("created_at", ""),
            "message": commit.get("message") or "",
            "reasons": list(verdict.get("reasons") or []),
            "judged_by": verdict.get("judged_by") or "",
        })
    return items


def _iso_now() -> str:
    from datetime import datetime

    return datetime.now().isoformat(timespec="seconds")



# --------------------------------- rc19 提交卫生（代码审计）采集/接口/页面 --
AUDIT_BINARY_EXTS = {
    ".schdoc", ".schlib", ".pcbdoc", ".pcblib", ".hex", ".bin", ".xlsx", ".xls",
    ".docx", ".doc", ".pdf", ".zip", ".7z", ".lib", ".dll", ".exe", ".so", ".o",
    ".obj", ".png", ".jpg", ".jpeg", ".gif", ".bmp", ".ico", ".woff", ".woff2",
    ".ttf", ".mp4", ".mp3", ".7z", ".rar", ".gz",
}
AUDIT_MAX_CONTENT_BYTES = 512 * 1024
AUDIT_MAX_CONTENT_FILES = 60
AUDIT_MAX_FILES = 300


def _audit_binary_ext(path: str) -> bool:
    return os.path.splitext(str(path or ""))[1].lower() in AUDIT_BINARY_EXTS


def _audit_svnlook(args: list[str], timeout: int = 90):
    # 中文仓路径在 UTF-8 控制台（65001）下会被 svnlook 按错误码页解释而 E720003，
    # 走 svn_local 的脱离控制台方式（详见 backend/svn_local.py）。
    return svn_local.run_svnlook(config.SVNLOOK, args, timeout=timeout)


def _audit_changes(name: str, revision: int) -> list[dict]:
    """svnlook changed 的变更清单（路径 + A/M/D/R），用于构造审计快照。"""
    proc = _audit_svnlook(["changed", "-r", str(revision), vs.repo_path(name)])
    if proc.returncode != 0:
        raise ApiError("读取变更清单失败：" + vs._decode(proc.stderr or b"")[:200], 400)
    rows = []
    for line in vs._decode(proc.stdout or b"").splitlines():
        if not line.strip():
            continue
        status, _, path = line[:4], None, line[4:].strip()
        if not path:
            parts = line.split(maxsplit=1)
            status = parts[0] if parts else ""
            path = parts[1].strip() if len(parts) > 1 else ""
        if not path:
            continue
        change = "M"
        if "D" in status:
            change = "D"
        elif "A" in status:
            change = "A"
        elif "R" in status:
            change = "R"
        rows.append({"path": path.lstrip("/"), "change": change})
        if len(rows) >= AUDIT_MAX_FILES:
            break
    return rows


def _audit_file_size(name: str, revision: int, path: str) -> int:
    proc = _audit_svnlook(["filesize", "-r", str(revision), vs.repo_path(name), path])
    if proc.returncode != 0:
        return 0
    try:
        return int((proc.stdout or b"").strip() or 0)
    except ValueError:
        return 0


def _audit_read_file(name: str, revision: int, path: str) -> bytes:
    proc = _audit_svnlook(["cat", "-r", str(revision), vs.repo_path(name), path])
    if proc.returncode != 0:
        return b""
    return proc.stdout or b""


def _audit_decode(data: bytes) -> tuple[str | None, str]:
    """按 UTF-8/GBK 顺序解码；含 NUL 或控制字符过多按二进制处理（content=None）。"""
    if not data:
        return "", "utf-8"
    if preview.looks_binary(bytes(data[:8192])):
        return None, ""
    for encoding in ("utf-8-sig", "utf-8"):
        try:
            return data.decode(encoding), "utf-8"
        except UnicodeDecodeError:
            continue
    try:
        return data.decode("gb18030"), "gbk"
    except UnicodeDecodeError:
        text = data.decode("utf-8", "replace")
        # 混合编码（同一文件里 GBK 与 UTF-8 注释并存）会让两种编码都失败，但坏字节
        # 只是零星几个：这类文件仍是正常源码，标成 mixed；只有成片失败（坏字节
        # ≥20 且占比 ≥1%）才按 invalid 交给规则报 P1。
        bad = text.count("\ufffd")
        systematic = bad >= 20 and bad / max(len(text), 1) >= 0.01
        return text, ("invalid" if systematic else "mixed")


def _audit_snapshot(name: str, revision: int) -> tuple[list[dict], dict]:
    """构造 code_audit_rules.scan 的输入快照；限量读取内容，避免大提交把接口拖死。"""
    changes = _audit_changes(name, revision)
    notes = {"files": len(changes), "content_files": 0, "skipped_files": 0}
    snapshot = []
    budget = AUDIT_MAX_CONTENT_FILES
    for item in changes:
        path = item["path"]
        change = item["change"]
        if change == "D":
            snapshot.append({"path": path, "change": "D", "is_binary": True,
                             "size": 0, "content": None, "encoding": ""})
            continue
        size = _audit_file_size(name, revision, path)
        is_binary = _audit_binary_ext(path)
        content = None
        encoding = ""
        if (not is_binary and budget > 0 and size and size <= AUDIT_MAX_CONTENT_BYTES):
            data = _audit_read_file(name, revision, path)
            decoded, encoding = _audit_decode(data)
            if decoded is None:
                is_binary = True
                encoding = ""
            else:
                content = decoded
                budget -= 1
                notes["content_files"] += 1
        elif is_binary or budget <= 0:
            notes["skipped_files"] += 1
        snapshot.append({"path": path, "change": change, "is_binary": is_binary,
                         "size": size, "content": content, "encoding": encoding})
    return snapshot, notes


def _audit_record_run(**fields) -> None:
    payload = {"at": _iso_now(), **fields}
    store.set_meta("quality_last_audit_run", json.dumps(payload, ensure_ascii=False))


@app.get("/admin/api/repos/<name>/revision/<int:revision>/changes")
def api_revision_changes(name: str, revision: int):
    """内部 worker 用：某次提交的变更清单（A/M/D/R + 路径）。"""
    _require_worker_or_admin()
    _ensure_visible(name)
    changes = _audit_changes(name, revision)
    return jsonify({"ok": True, "repo": name, "revision": revision, "items": changes})


@app.get("/admin/api/repos/<name>/revision/<int:revision>/file")
def api_revision_file(name: str, revision: int):
    """内部 worker 用：按提交号取单文件内容（文本返回 content，二进制只回元数据）。"""
    _require_worker_or_admin()
    _ensure_visible(name)
    path = str(request.args.get("path") or "").strip().lstrip("/")
    if not path:
        raise ApiError("缺少 path", 400)
    data = _audit_read_file(name, revision, path)
    decoded, encoding = _audit_decode(data)
    return jsonify({"ok": True, "repo": name, "revision": revision, "path": path,
                    "size": len(data), "is_binary": decoded is None,
                    "encoding": encoding, "content": decoded})


@app.get("/admin/api/commit-audit/pending")
def api_commit_audit_pending():
    _require_worker_or_admin()
    baseline = store.get_audit_effective_from()
    limit = max(1, min(_int_arg("limit", 50), 500))
    rows = store.pending_audit_revisions(baseline, limit)
    items = [{"repo": row["repo"], "revision": int(row["revision"]),
              "author": row.get("author") or "", "date": row.get("ts") or row.get("day") or "",
              "message": row.get("message") or "",
              "paths": [line.partition(" ")[2].strip() for line in
                        str(row.get("paths") or "").splitlines() if line.strip()]}
             for row in rows]
    return jsonify({"ok": True, "baseline": baseline, "items": items,
                    "pending": store.pending_audit_count(baseline)})


@app.post("/admin/api/commit-audit/result")
def api_commit_audit_result():
    """worker 回写代码卫生扫描结果：{repo,revision,findings,status} 或 {items:[...]}。"""
    _require_worker_or_admin()
    data = body()
    items = data.get("items") if isinstance(data.get("items"), list) else [data]
    scanned = 0
    for item in items[:200]:
        repo = str(item.get("repo") or "").strip()
        revision = int(item.get("revision") or 0)
        if not repo or revision <= 0:
            continue
        if str(item.get("status") or "") == "skipped":
            store.mark_audit_status(repo, revision, "skipped")
            scanned += 1
            continue
        commit = store.get_commit(repo, revision) or {}
        author = str(item.get("author") or commit.get("author") or "")
        store.upsert_commit_issues(repo, revision, author,
                                   item.get("findings") or [], _iso_now())
        scanned += 1
    _audit_record_run(scanned=scanned, source="worker")
    return jsonify({"ok": True, "scanned": scanned})


@app.post("/admin/api/commit-audit/scan")
def api_commit_audit_scan():
    """服务端批量扫描（纯规则、零模型）：单条或从待办队列取一批。"""
    _require_worker_or_admin()
    data = body()
    repo = str(data.get("repo") or "").strip()
    revision = int(data.get("revision") or 0)
    limit = max(1, min(int(data.get("limit") or 10), 50))
    targets = []
    if repo and revision > 0:
        targets = [(repo, revision)]
    else:
        baseline = store.get_audit_effective_from()
        for row in store.pending_audit_revisions(baseline, limit):
            targets.append((row["repo"], int(row["revision"])))
    results = []
    for target_repo, target_rev in targets:
        commit = store.get_commit(target_repo, target_rev) or {}
        author = str(commit.get("author") or "")
        try:
            snapshot, notes = _audit_snapshot(target_repo, target_rev)
            findings = code_audit_rules.scan(snapshot)
            counts = store.upsert_commit_issues(target_repo, target_rev, author,
                                                findings, _iso_now())
        except ApiError as exc:
            results.append({"repo": target_repo, "revision": target_rev,
                            "error": str(exc), "findings": 0})
            continue
        results.append({"repo": target_repo, "revision": target_rev, "findings": counts["total"],
                        "p0": counts["p0"], "p1": counts["p1"], "p2": counts["p2"],
                        "files": notes["files"]})
    total = sum(int(item.get("findings") or 0) for item in results)
    _audit_record_run(scanned=len(results), findings=total, source="server")
    return jsonify({"ok": True, "scanned": len(results), "findings": total,
                    "results": results,
                    "pending": store.pending_audit_count(store.get_audit_effective_from())})


def _audit_issue_payload(issue: dict, waived_keys: set) -> dict:
    rule = code_audit_rules.RULE_BY_ID.get(str(issue.get("rule_id")), {})
    # 规则改名/收窄后旧行仍留在库里（如 binary-in-wrong-dir → binary-in-source）：
    # 退役规则不再扣分，也不显示成待处理问题，只注明「已退役规则」保留可追溯性。
    retired_id = code_audit_rules.RETIRED_RULE_IDS.get(str(issue.get("rule_id") or ""))
    retired = bool(retired_id)
    key = (str(issue["repo"]), int(issue["revision"]), str(issue["rule_id"]),
           str(issue.get("path") or ""))
    waived = key in waived_keys
    actionable = bool(issue.get("actionable")) and not retired
    severity = str(issue.get("severity") or "P2")
    weight = 0 if (waived or not actionable) else code_audit_rules.SEVERITY_WEIGHTS.get(severity, 0)
    return {
        "id": issue.get("id"),
        "repo": issue["repo"],
        "revision": int(issue["revision"]),
        "author": issue.get("author") or "",
        "date": issue.get("ts") or issue.get("day") or "",
        "path": issue.get("path") or "",
        "line": int(issue.get("line") or 0),
        "rule_id": issue.get("rule_id"),
        "rule_title": rule.get("title") or (
            "已退役规则（%s）" % issue.get("rule_id") if retired else issue.get("rule_id")),
        "severity": severity,
        "category": issue.get("category") or "other",
        "category_label": code_audit_rules.CATEGORY_LABELS.get(
            str(issue.get("category") or "other"), "其他"),
        "why": issue.get("why") or "",
        "snippet": issue.get("snippet") or "",
        "actionable": actionable,
        "waived": waived,
        "weight": weight,
        "retired": retired,
        "status": "已核销" if waived else ("已退役规则" if retired else
                                          ("待处理" if weight else "仅提示")),
    }


def _audit_author_aggregate(author: str, issues: list[dict]) -> dict:
    counts = {"p0": 0, "p1": 0, "p2": 0}
    score = 100
    for issue in issues:
        counts[issue["severity"].lower()] += 1
        score -= int(issue.get("weight") or 0)
    return {"author": author, "p0": counts["p0"], "p1": counts["p1"], "p2": counts["p2"],
            "total": len(issues), "score": max(0, score)}


@app.get("/admin/api/commit-audit")
@require(("viewer", "admin", "superadmin"))
def api_commit_audit():
    """提交卫生：规则脚本结果（可公示）+ 语义评审意见（只提示、不判定）。"""
    user, role = current_user(), role_of(current_user())
    is_admin = role in ("admin", "superadmin")
    allowed = _visible_names(user, role)
    mode = store.get_audit_publish_mode()
    baseline = store.get_audit_effective_from()
    repo = (request.args.get("repo") or "").strip()
    scope = (request.args.get("scope") or "").strip()
    author_arg = (request.args.get("author") or "").strip()
    if scope == "mine":
        author = user
    elif not is_admin and mode == "self":
        # self 阶段：普通账户只看自己的数据
        author = user
    elif is_admin:
        author = author_arg
    else:
        # aggregate/detail：普通账户可看团队聚合，但明细仍只给本人
        author = ""
    raw_issues = store.list_commit_issues(allowed, author, repo)
    raw_issues = [row for row in raw_issues
                  if str(row.get("day") or "") >= baseline]
    waived_keys = store.waived_issue_keys()
    issues = [_audit_issue_payload(row, waived_keys) for row in raw_issues]

    my_issues = [item for item in issues if str(item["author"]).lower() == user.lower()]
    my = _audit_author_aggregate(user, my_issues)
    by_author = []
    if author or is_admin or mode in ("aggregate", "detail"):
        grouped: dict[str, list] = {}
        for item in issues:
            grouped.setdefault(item["author"], []).append(item)
        by_author = [_audit_author_aggregate(name, rows)
                     for name, rows in grouped.items()]
        by_author.sort(key=lambda item: (-item["p0"], item["score"], item["author"]))
        if not is_admin and mode == "self":
            by_author = [item for item in by_author
                         if str(item["author"]).lower() == user.lower()]
    by_rule: dict[str, dict] = {}
    for item in issues:
        bucket = by_rule.setdefault(item["rule_id"], {
            "rule_id": item["rule_id"], "title": item["rule_title"],
            "severity": item["severity"], "count": 0, "actionable": item["actionable"]})
        bucket["count"] += 1
    # 明细可见性：self=只看自己；aggregate 仍不列他人明细；detail 仅管理员看全量
    if not is_admin:
        visible_details = [item for item in issues
                           if str(item["author"]).lower() == user.lower()]
    else:
        visible_details = issues
    pending_appeals = []
    if is_admin:
        for appeal in store.quality_appeals("pending", 200):
            if not appeal.get("rule_id"):
                continue
            pending_appeals.append({
                "id": appeal["id"], "repo": appeal["repo"],
                "revision": int(appeal["revision"]),
                "rule_id": appeal.get("rule_id"), "path": appeal.get("path"),
                "author": appeal["author"], "reason": appeal.get("reason") or "",
                "created_at": appeal.get("created_at") or "",
                "rule_title": (code_audit_rules.RULE_BY_ID.get(
                    str(appeal.get("rule_id")), {}) or {}).get("title")
                or appeal.get("rule_id"),
            })
    config = quality_config.load_quality_config()
    public = quality_config.public_view(config)
    reviews = []
    if public.get("review_enabled", True):
        review_author = "" if (is_admin and not author_arg) else (author or user)
        reviews = store.list_commit_reviews(allowed, review_author, repo, 50)
    return jsonify({
        "ok": True,
        "baseline": baseline,
        "publish_mode": mode,
        "publish_mode_label": store.AUDIT_MODE_LABELS.get(mode, mode),
        "publish_modes": [{"value": key, "label": value}
                          for key, value in store.AUDIT_MODE_LABELS.items()],
        "role": role,
        "viewer": not is_admin,
        "weights": code_audit_rules.SEVERITY_WEIGHTS,
        "rules": [{"id": rule["id"], "title": rule["title"], "severity": rule["severity"]}
                  for rule in code_audit_rules.RULES],
        "categories": dict(code_audit_rules.CATEGORY_LABELS),
        "summary": dict(my, **{
            "team_total": len(issues),
            "team_p0": sum(1 for item in issues if item["severity"] == "P0"),
            "team_p1": sum(1 for item in issues if item["severity"] == "P1"),
            "team_p2": sum(1 for item in issues if item["severity"] == "P2"),
            "actionable": sum(1 for item in issues if item["actionable"] and not item["waived"]),
            "waived": sum(1 for item in issues if item["waived"]),
            "non_actionable": sum(1 for item in issues if not item["actionable"]),
        }),
        "by_author": by_author,
        "by_rule": sorted(by_rule.values(), key=lambda item: (-item["count"], item["rule_id"])),
        "issues": visible_details[:500],
        "issues_total": len(visible_details),
        "pending_appeals": pending_appeals,
        "review_enabled": bool(public.get("review_enabled", True)),
        "review_configured": bool(public.get("review_configured")),
        "review_model": (public.get("review_models") or [""])[0],
        "reviews": reviews,
        "pending_audit": store.pending_audit_count(baseline),
        "last_audit_run": _quality_last_audit_run(),
        "last_judged_at": store.quality_last_judged_at(),
    })


def _quality_last_audit_run() -> dict:
    raw = store.get_meta("quality_last_audit_run", "") or ""
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


@app.put("/admin/api/commit-audit/publish-mode")
@require(("admin", "superadmin"))
def api_commit_audit_publish_mode():
    data = body()
    mode = str(data.get("mode") or "").strip().lower()
    try:
        store.set_audit_publish_mode(mode)
    except ValueError as exc:
        raise ApiError(str(exc), 400) from exc
    store.audit(current_user(), "audit-publish-mode", mode, "提交卫生公示模式切换")
    return jsonify({"ok": True, "publish_mode": mode,
                    "publish_mode_label": store.AUDIT_MODE_LABELS.get(mode, mode)})


@app.post("/admin/api/commit-audit/appeal")
@require(("viewer", "admin", "superadmin"))
def api_commit_audit_appeal():
    """作者本人对一条规则命中申诉；复用 rc18 的豁免表（rule_id/path 关联）。"""
    data = body()
    repo = str(data.get("repo") or "").strip()
    revision = int(data.get("revision") or 0)
    rule_id = str(data.get("rule_id") or "").strip()
    path = str(data.get("path") or "").strip().lstrip("/")
    reason = str(data.get("reason") or "").strip()[:200]
    if not repo or revision <= 0 or not rule_id:
        raise ApiError("缺少仓库/提交号/规则", 400)
    if not reason:
        raise ApiError("请填写一句申诉理由（误报/目录豁免/安全样例/历史遗留）", 400)
    user = current_user()
    commit = store.get_commit(repo, revision)
    if not commit:
        raise ApiError("提交索引里没有这条提交", 404)
    author = str(commit.get("author") or "")
    if author.lower() != user.lower() and role_of(user) not in ("admin", "superadmin"):
        raise ApiError("只能申诉自己的提交", 403)
    appeal = store.add_audit_appeal(repo, revision, author or user, rule_id, path,
                                    reason, _iso_now())
    store.audit(user, "audit-appeal", f"{repo}@r{revision} {rule_id} {path}", reason)
    return jsonify({"ok": True, "appeal": appeal})


@app.post("/admin/api/commit-audit/waive")
@require(("admin", "superadmin"))
def api_commit_audit_waive():
    """管理员处理规则命中：误报核销（waived）或驳回（rejected），全部写审计。"""
    data = body()
    appeal_id = str(data.get("id") or "").strip()
    decision = str(data.get("decision") or "waive").strip().lower()
    state = "rejected" if decision in ("reject", "rejected") else "waived"
    if appeal_id:
        try:
            updated = store.decide_quality_appeal(appeal_id, state, current_user(), _iso_now())
        except ValueError as exc:
            raise ApiError(str(exc), 409) from exc
        if not updated:
            raise ApiError("申诉不存在", 404)
        store.audit(current_user(), "audit-waive",
                    f"{updated['repo']}@r{updated['revision']} {updated.get('rule_id') or ''}",
                    f"{state} {updated.get('reason') or ''}")
        return jsonify({"ok": True, "appeal": updated})
    repo = str(data.get("repo") or "").strip()
    revision = int(data.get("revision") or 0)
    rule_id = str(data.get("rule_id") or "").strip()
    path = str(data.get("path") or "").strip().lstrip("/")
    if not repo or revision <= 0 or not rule_id:
        raise ApiError("缺少仓库/提交号/规则，或申诉 id", 400)
    commit = store.get_commit(repo, revision) or {}
    author = str(commit.get("author") or current_user())
    reason = str(data.get("reason") or "管理员判定为误报").strip()[:200]
    appeal = store.add_audit_appeal(repo, revision, author, rule_id, path, reason, _iso_now())
    try:
        store.decide_quality_appeal(appeal["id"], "waived", current_user(), _iso_now())
    except ValueError as exc:
        raise ApiError(str(exc), 409) from exc
    store.audit(current_user(), "audit-waive", f"{repo}@r{revision} {rule_id} {path}", reason)
    return jsonify({"ok": True, "state": "waived"})


def _review_snapshot_from_diff(name: str, revision: int, commit: dict) -> dict:
    """把 unified diff 解析成 code_review 需要的 hunk 快照（不读整文件）。"""
    text, truncated = vs.repo_diff(name, revision)
    files: dict[str, dict] = {}
    current = None
    hunk = None
    for line in text.splitlines():
        match = re.match(r"^Index:\s+(.+)$", line)
        if match:
            current = match.group(1).strip()
            files.setdefault(current, {"path": current, "change": "M", "hunks": [],
                                       "function_context": ""})
            hunk = None
            continue
        match = re.match(r"^\+\+\+\s+(?:b/)?(.+?)(?:\t.*)?$", line)
        if match and not line.startswith("+++ /dev/null"):
            current = match.group(1).strip()
            files.setdefault(current, {"path": current, "change": "M", "hunks": [],
                                       "function_context": ""})
            hunk = None
            continue
        if line.startswith("--- ") and not line.startswith("--- /dev/null"):
            continue
        match = re.match(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@", line)
        if match and current:
            hunk = {"old_start": 0, "new_start": int(match.group(1)), "text": ""}
            files[current]["hunks"].append(hunk)
            continue
        if current and hunk is not None:
            hunk["text"] += line + "\n"
    return {
        "revision": revision,
        "author": commit.get("author") or "",
        "log": commit.get("message") or "",
        "files": list(files.values()),
        "truncated_diff": truncated,
    }


@app.post("/admin/api/commit-audit/review")
def api_commit_audit_review():
    """对一次提交跑语义评审（只提示）：漏斗不命中零外发，结果单独存，不进统计。"""
    _require_worker_or_admin()
    data = body()
    repo = str(data.get("repo") or "").strip()
    revision = int(data.get("revision") or 0)
    if not repo or revision <= 0:
        raise ApiError("缺少仓库或提交号", 400)
    config = quality_config.load_quality_config()
    review_cfg = config.get("review") or {}
    if not review_cfg.get("enabled", True):
        raise ApiError("语义评审已在配置中关闭（review.enabled=false）", 400)
    if not review_cfg.get("configured"):
        raise ApiError("语义评审未配置（review 段缺 base_url/model/api_key）", 400)
    commit = store.get_commit(repo, revision) or {}
    snapshot = _review_snapshot_from_diff(repo, revision, commit)
    started = time.time()
    result = code_review.review_snapshot(snapshot, review_cfg)
    store.upsert_commit_review(repo, revision, str(commit.get("author") or ""),
                               result.get("issues") or [], result.get("model") or "",
                               bool(result.get("truncated")), result.get("error") or "",
                               bool(result.get("skipped")), _iso_now())
    store.audit(current_user() or "worker", "commit-review", f"{repo}@r{revision}",
                f"issues={len(result.get('issues') or [])} skipped={bool(result.get('skipped'))} "
                f"error={(result.get('error') or '')[:80]}")
    return jsonify({"ok": True, "repo": repo, "revision": revision,
                    "issues": result.get("issues") or [],
                    "skipped": bool(result.get("skipped")),
                    "truncated": bool(result.get("truncated")),
                    "model": result.get("model") or "",
                    "error": result.get("error") or "",
                    "duration_ms": int((time.time() - started) * 1000)})


@app.post("/admin/api/audit/revprop")
def api_audit_revprop():
    """svn:log 改写的审计落库入口（revprop-guard 钩子尽力 POST，失败不阻断）。"""
    token = quality_config.worker_token()
    supplied = request.headers.get("X-Quality-Worker-Token", "")
    if not (token and hmac.compare_digest(str(supplied), token)):
        user = current_user()
        if not user or role_of(user) not in ("admin", "superadmin"):
            raise ApiError("需要管理员权限或 worker token", 403)
    data = body()
    detail = json.dumps(data, ensure_ascii=False)[:1500]
    store.audit(str(data.get("actor") or "revprop-hook"), "revprop-change",
                f"{data.get('repo') or ''}@r{data.get('revision') or ''}", detail)
    # rc55：带内容时落改写历史（旧钩子只传 SHA 则不落，兼容）
    if data.get("old_log") is not None or data.get("new_log") is not None:
        try:
            store.log_rewrite_add(
                str(data.get("repo") or ""), int(data.get("revision") or 0),
                str(data.get("actor") or ""), str(data.get("authz") or ""),
                str(data.get("old_log") or ""), str(data.get("new_log") or ""),
                str(data.get("old_log_sha256") or ""), str(data.get("new_log_sha256") or ""),
                bool(data.get("truncated")), at=str(data.get("at") or "") or None)
        except Exception:  # 历史留痕失败不能影响审计写入/钩子放行
            logging.exception("persist log rewrite failed")
    return jsonify({"ok": True})


def _log_rewrite_allowed(row: dict) -> bool:
    user, role = current_user(), role_of(current_user())
    if role in ("admin", "superadmin"):
        allowed = _visible_names(user, role)
        return allowed is None or str(row.get("repo") or "") in allowed
    return str(row.get("actor") or "").lower() == user.lower()


@app.get("/admin/api/quality/rewrite-history")
@require(("viewer", "admin", "superadmin"))
def api_quality_rewrite_history():
    """某修订的 svn:log 改写记录（管理员看全部；普通账户只看本人 actor）。"""
    repo = (request.args.get("repo") or "").strip()
    revision = _int_arg("revision", 0)
    if not repo or revision <= 0:
        raise ApiError("缺少仓库或提交号", 400)
    _quality_repo_checked(repo)
    rows = [row for row in store.log_rewrites_for(repo, revision) if _log_rewrite_allowed(row)]
    for row in rows:
        row.pop("old_log", None)
        row.pop("new_log", None)
    return jsonify({"ok": True, "repo": repo, "revision": revision,
                    "items": rows, "count": len(rows)})


@app.get("/admin/api/quality/rewrite-diff")
@require(("viewer", "admin", "superadmin"))
def api_quality_rewrite_diff():
    """改写前后统一 diff（只读；内容按权限过滤）。"""
    import difflib

    row = store.log_rewrite_get(_int_arg("id", 0))
    if not row:
        raise ApiError("改写记录不存在", 404)
    if not _log_rewrite_allowed(row):
        raise ApiError("无权查看该改写记录", 403)
    old_text = str(row.get("old_log") or "")
    new_text = str(row.get("new_log") or "")
    diff = list(difflib.unified_diff(
        old_text.splitlines(), new_text.splitlines(),
        fromfile=f"r{row.get('revision')} 改写前", tofile=f"r{row.get('revision')} 改写后", lineterm=""))
    return jsonify({"ok": True, "id": row["id"], "repo": row["repo"],
                    "revision": row["revision"], "actor": row["actor"],
                    "at": row["at"], "truncated": bool(row.get("truncated")),
                    "diff": "\n".join(diff[:400]), "old_log": old_text, "new_log": new_text})


# ------------------------------------------------ rc21 权限变更预览（只读） --
PERMISSION_PREVIEW_REPO_LIMIT = 200
PERMISSION_PREVIEW_PATH_LIMIT = 200


def _perm_groups_map() -> dict[str, list[str]]:
    return {item["name"]: list(item.get("members") or []) for item in groups.list_groups()}


def _perm_groups_of(user: str, group_map: dict[str, list[str]]) -> list[str]:
    return [name for name, members in group_map.items()
            if any(str(member).lower() == str(user).lower() for member in members)]


def _perm_repos(actor: str, role: str, repo: str = "") -> tuple[list[str], int, bool]:
    names = sorted(_visible_names(actor, role) or vs.list_repo_names())
    if repo:
        if repo not in names:
            raise ApiError("仓库不存在或不在可管理范围", 404)
        return [repo], len(names), False
    total = len(names)
    return names[:PERMISSION_PREVIEW_REPO_LIMIT], total, total > PERMISSION_PREVIEW_REPO_LIMIT


def _perm_sections(repos: list[str]) -> dict[str, dict]:
    result = {}
    for name in repos:
        try:
            result[name] = vs.authz_sections(name)
        except Exception:
            result[name] = {}
    return result


def _perm_validate_target(target: str, allowed_group_map: dict[str, list[str]]) -> str:
    target = str(target or "").strip()
    if not target:
        raise ApiError("缺少变更目标（账户 / @组 / *）", 400)
    if target == "*" or target in ("$anonymous", "$authenticated"):
        return target
    if target.startswith("@"):
        if target[1:] not in allowed_group_map:
            raise ApiError("分组不存在：" + target, 404)
        return target
    if target not in vs.list_users():
        raise ApiError("账户不存在：" + target, 404)
    return target


def _perm_impact_for_members(members: list[str], sections_map: dict, grant_map: dict,
                             actor_groups: dict[str, list[str]]) -> dict:
    """拟变更对同组成员的连带影响（最多 50 人，只统计有变化的路径数）。"""
    engine = __import__("permission_engine")
    affected = []
    for member in members[:50]:
        member_groups = _perm_groups_of(member, actor_groups)
        before = engine.build_matrix_multi(sections_map, member, member_groups,
                                           list(sections_map),
                                           path_limit=PERMISSION_PREVIEW_PATH_LIMIT)
        after_map = engine.apply_changes(sections_map, grant_map.get("grants") or [],
                                         grant_map.get("revokes") or [],
                                         default_target="")
        after = engine.build_matrix_multi(after_map, member, member_groups,
                                          list(sections_map),
                                          path_limit=PERMISSION_PREVIEW_PATH_LIMIT)
        diff = engine.diff_matrices(before, after)
        changed = diff["stats"]["paths"]
        if changed:
            affected.append({"user": member, "changed_paths": changed,
                             "added": diff["stats"]["added"],
                             "removed": diff["stats"]["removed"],
                             "upgraded": diff["stats"]["upgraded"],
                             "downgraded": diff["stats"]["downgraded"]})
    affected.sort(key=lambda item: -item["changed_paths"])
    return {"count": len(affected), "members": affected}


def _perm_preview_payload(actor: str, role: str, principal: str, groups_of: list[str],
                          group_map: dict[str, list[str]], data: dict) -> dict:
    engine = __import__("permission_engine")
    repo_arg = str(data.get("repo") or "").strip()
    repos, total_repos, repo_truncated = _perm_repos(actor, role, repo_arg)
    requested = data.get("repos")
    if isinstance(requested, list) and requested:
        requested = [str(item) for item in requested if str(item)]
        if role not in ("admin", "superadmin"):
            raise ApiError("无权指定仓库范围", 403)
        for name in requested:
            _ensure_visible(name)
        repos = requested[:PERMISSION_PREVIEW_REPO_LIMIT]
    sections_map = _perm_sections(repos)
    default_target = "@" + principal if principal.startswith("__group__:") else principal
    if principal.startswith("__group__:"):
        group_name = principal.split(":", 1)[1]
        default_target = "@" + group_name
        groups_of = [group_name]
        principal_name = "@" + group_name
    else:
        principal_name = principal
    grants = []
    for item in data.get("grants") or []:
        raw_target = str(item.get("target") or default_target).strip()
        target = raw_target if raw_target == default_target else _perm_validate_target(raw_target, group_map)
        grants.append({"repo": str(item.get("repo") or "").strip(),
                       "path": str(item.get("path") or "/").strip() or "/",
                       "target": target,
                       "access": str(item.get("access") or "").strip().lower()})
    revokes = []
    for item in data.get("revokes") or []:
        raw_target = str(item.get("target") or default_target).strip()
        target = raw_target if raw_target == default_target else _perm_validate_target(raw_target, group_map)
        revokes.append({"repo": str(item.get("repo") or "").strip(),
                        "path": str(item.get("path") or "/").strip() or "/",
                        "target": target})
    for change in grants + revokes:
        if change["repo"] not in sections_map:
            raise ApiError("变更仓库不在本次预览范围（或不可管理）：" + change["repo"], 400)
    before = engine.build_matrix_multi(sections_map, "" if principal.startswith("__group__:") else principal,
                                       groups_of, list(sections_map),
                                       path_limit=PERMISSION_PREVIEW_PATH_LIMIT)
    after_map = engine.apply_changes(sections_map, grants, revokes, default_target=default_target)
    after = engine.build_matrix_multi(after_map, "" if principal.startswith("__group__:") else principal,
                                      groups_of, list(sections_map),
                                      path_limit=PERMISSION_PREVIEW_PATH_LIMIT)
    diff = engine.diff_matrices(before, after)
    impact = {"other_accounts": 0, "members": []}
    if not principal.startswith("__group__:"):
        member_groups = _perm_groups_of(principal, group_map)
        peers: list[str] = []
        for group in member_groups:
            for member in group_map.get(group) or []:
                if str(member).lower() != principal.lower() and member not in peers:
                    peers.append(member)
        impact = _perm_impact_for_members(peers, sections_map,
                                          {"grants": grants, "revokes": revokes}, group_map)
        impact["other_accounts"] = impact["count"]
    else:
        group_name = principal.split(":", 1)[1]
        members = list(group_map.get(group_name) or [])
        impact = {"other_accounts": len(members), "members": [
            {"user": member, "changed_paths": None} for member in members[:50]]}
        impact["count"] = len(members)
    return {
        "ok": True, "readonly": True,
        "principal": principal_name,
        "groups": groups_of,
        "repos": repos,
        "total_repos": total_repos,
        "computed_repos": len(repos),
        "truncated": repo_truncated or len(repos) > PERMISSION_PREVIEW_REPO_LIMIT,
        "path_limit": PERMISSION_PREVIEW_PATH_LIMIT,
        "before": before,
        "after": after,
        "diff": diff,
        "impact": impact,
    }


@app.get("/admin/api/accounts/<username>/effective-permissions")
@require(("admin", "superadmin"))
def api_account_effective_permissions(username: str):
    """账户生效权限矩阵（只读；最多 200 仓，返回 truncated）。"""
    actor, role = current_user(), role_of(current_user())
    repo = (request.args.get("repo") or "").strip()
    repos, total_repos, truncated = _perm_repos(actor, role, repo)
    group_map = _perm_groups_map()
    groups_of = _perm_groups_of(username, group_map)
    sections_map = _perm_sections(repos)
    engine = __import__("permission_engine")
    matrix = engine.build_matrix_multi(sections_map, username, groups_of, repos,
                                       path_limit=PERMISSION_PREVIEW_PATH_LIMIT)
    return jsonify({"ok": True, "readonly": True, "account": username,
                    "groups": groups_of, "repos": matrix,
                    "total_repos": total_repos, "computed_repos": len(repos),
                    "truncated": truncated, "limit": PERMISSION_PREVIEW_REPO_LIMIT,
                    "path_limit": PERMISSION_PREVIEW_PATH_LIMIT,
                    "semantics": "空值=继承；显式 none=拒绝；账户 > 组 > 通配；最近 section 优先"})


@app.post("/admin/api/accounts/<username>/permission-preview")
@require(("admin", "superadmin"))
def api_account_permission_preview(username: str):
    """拟变更预览（只读，不写 authz）：返回 before/after 矩阵、diff 与影响统计。"""
    actor, role = current_user(), role_of(current_user())
    group_map = _perm_groups_map()
    payload = body()
    return jsonify(_perm_preview_payload(actor, role, username,
                                         _perm_groups_of(username, group_map),
                                         group_map, payload))


@app.get("/admin/api/groups/<name>/effective-permissions")
@require(("admin", "superadmin"))
def api_group_effective_permissions(name: str):
    """组级规则矩阵（只读；反映 @组 规则 + 通配，不含成员个性化规则）。"""
    actor, role = current_user(), role_of(current_user())
    group_map = _perm_groups_map()
    if name not in group_map:
        raise ApiError("分组不存在", 404)
    repos, total_repos, truncated = _perm_repos(actor, role)
    sections_map = _perm_sections(repos)
    engine = __import__("permission_engine")
    matrix = engine.build_matrix_multi(sections_map, "", [name], repos,
                                       path_limit=PERMISSION_PREVIEW_PATH_LIMIT)
    return jsonify({"ok": True, "readonly": True, "group": name,
                    "members": list(group_map.get(name) or []),
                    "repos": matrix, "total_repos": total_repos,
                    "computed_repos": len(repos), "truncated": truncated,
                    "limit": PERMISSION_PREVIEW_REPO_LIMIT,
                    "note": "只计算 @组 规则与通配；成员个人规则不计入本矩阵"})


@app.post("/admin/api/groups/<name>/permission-preview")
@require(("admin", "superadmin"))
def api_group_permission_preview(name: str):
    actor, role = current_user(), role_of(current_user())
    group_map = _perm_groups_map()
    if name not in group_map:
        raise ApiError("分组不存在", 404)
    payload = body()
    return jsonify(_perm_preview_payload(actor, role, "__group__:" + name, [name],
                                         group_map, payload))



# ------------------------------------------------ rc22 全库文件名索引/搜索 --
def _file_search_scope(account: str, role: str):
    """返回 (allowed_repo_set|None, path_allowed)。无权限仓整仓不进 SQL 结果。"""
    if role == "superadmin":
        return None, None
    scope = _user_scope(account, role)
    readable = scope.get("readable") or set()
    partial = scope.get("partial") or set()
    group_map = _perm_groups_map()
    groups_of = _perm_groups_of(account, group_map)
    engine = __import__("permission_engine")

    def path_allowed(repo: str, path: str) -> bool:
        if repo not in readable:
            return False
        try:
            sections = vs.authz_sections(repo)
        except Exception:
            return repo not in partial
        if not sections:
            return True
        return engine.resolve_access(sections, account, groups_of, path or "/")["access"] != "none"

    return readable, path_allowed


def _file_index_module():
    import file_index

    return file_index


def _file_index_loop() -> None:
    import file_index

    time.sleep(25)
    while True:
        try:
            if not file_index.is_running():
                last = store.get_meta(file_index.LAST_RUN_KEY, "") or ""
                bootstrap = store.get_meta(file_index.BOOTSTRAP_KEY, "") == "1"
                today = time.strftime("%Y-%m-%d")
                if not bootstrap or not last.startswith(today):
                    file_index.rebuild(force=False)
        except Exception:
            logging.exception("file index loop failed")
        time.sleep(3600)


@app.get("/admin/api/file-search")
@require(("viewer", "admin", "superadmin"))
def api_file_search():
    index = _file_index_module()
    query = (request.args.get("q") or "").strip()
    ext = (request.args.get("ext") or "").strip()
    repo_pattern = (request.args.get("repo") or "").strip()
    page = max(1, min(_int_arg("page", 1), 9999))
    size = max(1, min(_int_arg("size", 50), 200))
    status = index.index_status()
    if not query:
        return jsonify({"ok": True, "items": [], "total": 0, "raw_matches": 0,
                        "page": page, "size": size, "pages": 0,
                        "filtered_by_permission": False, "capped": False,
                        "index": status})
    actor, role = current_user(), role_of(current_user())
    allowed, path_allowed = _file_search_scope(actor, role)
    try:
        data = index.search(query, ext=ext, repo_pattern=repo_pattern, page=page,
                            size=size, allowed=allowed, path_allowed=path_allowed)
    except ValueError as exc:
        raise ApiError(str(exc), 400)
    return jsonify({"ok": True, **data, "index": index.index_status()})


@app.post("/admin/api/file-index/rebuild")
@require(("admin", "superadmin"))
def api_file_index_rebuild():
    index = _file_index_module()
    payload = body()
    force = bool(payload.get("force"))
    if index.is_running():
        return jsonify({"ok": True, "started": False, "reason": "running",
                        "index": index.index_status()})
    names = payload.get("repos")
    if names is not None and not isinstance(names, list):
        raise ApiError("repos 必须是数组", 400)
    names = [str(item) for item in names] if names else None

    def work() -> None:
        try:
            index.rebuild(names=names, force=force)
        except Exception:
            logging.exception("file index rebuild failed")

    threading.Thread(target=work, name="vsadmin-file-index-rebuild", daemon=True).start()
    store.audit(current_user(), "file-index", "rebuild",
                ("force" if force else "incremental") + " repos=" +
                ("all" if names is None else str(len(names))))
    return jsonify({"ok": True, "started": True, "index": index.index_status()})


@app.get("/admin/api/file-index/status")
@require(("viewer", "admin", "superadmin"))
def api_file_index_status():
    status = _file_index_module().index_status()
    if role_of(current_user()) == "viewer":
        # progress.current is the repository being indexed right now; that name is not
        # viewer data (the aggregate counters stay so the search panel can show progress).
        progress = status.get("progress")
        if isinstance(progress, dict):
            progress.pop("current", None)
    return jsonify({"ok": True, "index": status})



# ------------------------------------------------ rc23 提交前置拦截审计 ----
PRECOMMIT_AUDIT_FILE = os.path.join(config.DATA_DIR, "logs", "precommit-audit.jsonl")
PRECOMMIT_AUDIT_MAX_BYTES = 16 * 1024 * 1024


@app.get("/admin/api/precommit-audit/summary")
@require(("admin", "superadmin"))
def api_precommit_audit_summary():
    """只读聚合 pre-commit 守卫的 JSONL 审计（近 N 天拦截/警告/Top 规则）。"""
    from datetime import datetime, timedelta, timezone

    days = max(1, min(_int_arg("days", 7), 90))
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).timestamp()
    path = PRECOMMIT_AUDIT_FILE
    status = {"path": path, "exists": os.path.exists(path), "days": days}
    if not status["exists"]:
        return jsonify({"ok": True, "status": status,
                        "summary": {"total": 0, "block": 0, "warn": 0, "pass": 0,
                                    "fail_open": 0, "rules": [], "recent": []},
                        "guide": "docs/commit-message-guide.md"})
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as handle:
            if size > PRECOMMIT_AUDIT_MAX_BYTES:
                handle.seek(size - PRECOMMIT_AUDIT_MAX_BYTES)
            raw_lines = handle.read().decode("utf-8", "replace").splitlines()
    except OSError as exc:
        raise ApiError("读取提交拦截审计失败：" + str(exc), 500)
    counts = {"block": 0, "warn": 0, "pass": 0, "fail-open": 0}
    rule_counts: dict[str, int] = {}
    repo_counts: dict[str, int] = {}
    modes: dict[str, int] = {}
    recent = []
    total = 0
    for line in raw_lines:
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if not isinstance(item, dict):
            continue
        stamp = str(item.get("ts") or "")
        epoch = 0.0
        try:
            epoch = datetime.fromisoformat(stamp).timestamp()
        except ValueError:
            epoch = 0.0
        if epoch and epoch < cutoff:
            continue
        total += 1
        action = str(item.get("action") or "pass")
        counts[action] = counts.get(action, 0) + 1
        modes[str(item.get("mode") or "")] = modes.get(str(item.get("mode") or ""), 0) + 1
        repo = str(item.get("repo") or "")
        if repo:
            repo_counts[repo] = repo_counts.get(repo, 0) + 1
        for violation in item.get("violations") or []:
            rule = str((violation or {}).get("rule") or "")
            if rule:
                rule_counts[rule] = rule_counts.get(rule, 0) + 1
        recent.append(item)
    recent = recent[-10:][::-1]
    rules = [{"rule": rule, "count": count}
             for rule, count in sorted(rule_counts.items(), key=lambda pair: -pair[1])[:8]]
    repos = [{"repo": repo, "count": count}
             for repo, count in sorted(repo_counts.items(), key=lambda pair: -pair[1])[:8]]
    return jsonify({"ok": True, "status": status,
                    "summary": {"total": total, **counts, "rules": rules,
                                "repos": repos, "modes": modes, "recent": recent},
                    "guide": "docs/commit-message-guide.md"})



# ------------------------------------------------ rc24 仓库标签/搜索 --
def _repo_tags_module():
    import repo_tags

    return repo_tags


def _repo_tag_entries(visible: set[str] | None = None) -> list[dict]:
    from datetime import datetime, timedelta

    """把仓库元数据 + 文件索引 + 提交质量汇总成推断输入。"""
    import vs

    names = sorted(vs.list_repo_names())
    if visible is not None:
        names = [name for name in names if name in visible]
    stats = store.repo_stats_all()
    metas = store.get_repo_meta()
    quality = store.quality_counts_since(
        (datetime.now() - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%S"))
    entries = []
    for name in names:
        sample, low = quality.get(name, (0, 0))
        meta = metas.get(name) or {}
        entries.append({
            "name": name,
            "description": meta.get("description") or "",
            "last_changed": (stats.get(name) or {}).get("last_changed") or "",
            "files": store.file_index_files(name),
            "quality_sample": sample,
            "quality_low": low,
        })
    return entries


def _repo_tag_view(entries: list[dict]) -> list[dict]:
    module = _repo_tags_module()
    rows = store.repo_tags_rows()
    by_repo: dict[str, list[dict]] = {}
    for row in rows:
        by_repo.setdefault(row["repo"], []).append({
            "category": row["category"], "tag": row["tag"],
            "source": row["source"], "status": row["status"],
            "locked": bool(row["locked"]), "confidence": row["confidence"],
            "explain": row.get("explain") or "",
        })
    for entry in entries:
        entry["tags"] = by_repo.get(entry["name"], [])
        categories = {item["category"]: item["tag"] for item in entry["tags"]
                      if item["status"] != "deleted"}
        entry["stage"] = categories.get("stage", "")
        entry["activity"] = categories.get("activity", "")
        entry["pending"] = any(item["status"] == "pending" for item in entry["tags"])
    return entries


_repo_tags_lock = threading.Lock()
_repo_tags_state = {"running": False}


def _repo_tags_run(force: bool = False) -> dict:
    module = _repo_tags_module()
    with _repo_tags_lock:
        if _repo_tags_state["running"]:
            return {"started": False, "reason": "running"}
        _repo_tags_state["running"] = True
    started = time.time()
    try:
        entries = _repo_tag_entries()
        summary = module.rebuild(entries)
        store.set_meta("repo_tags_bootstrap", "1")
        summary["started"] = True
        summary["elapsed_ms"] = round((time.time() - started) * 1000)
        store.set_meta("repo_tags_last_run", store.now())
        store.audit("system", "repo-tags", "rebuild",
                    "repos=%d written=%d skipped_locked=%d" % (
                        summary.get("total", 0), summary.get("written", 0),
                        summary.get("skipped_locked", 0)))
        return summary
    finally:
        with _repo_tags_lock:
            _repo_tags_state["running"] = False


def _repo_tags_loop() -> None:
    time.sleep(40)
    while True:
        try:
            last = store.get_meta("repo_tags_last_run", "") or ""
            bootstrap = store.get_meta("repo_tags_bootstrap", "") == "1"
            today = time.strftime("%Y-%m-%d")
            if not bootstrap or not last.startswith(today):
                _repo_tags_run(force=False)
        except Exception:
            logging.exception("repo tags loop failed")
        time.sleep(3600)


@app.get("/admin/api/repo-tags")
@require(("viewer", "admin", "superadmin"))
def api_repo_tags():
    module = _repo_tags_module()
    repo = (request.args.get("repo") or "").strip()
    allowed = _board_allowed(current_user(), role_of(current_user()))
    rows = [row for row in store.repo_tags_rows()
            if (not repo or row["repo"] == repo)
            and (allowed is None or row["repo"] in allowed)]
    if repo:
        entries = _repo_tag_view([{"name": repo}]) if allowed is None or repo in allowed else []
        tags = entries[0]["tags"] if entries else []
    else:
        tags = None
    grouped: dict[str, list[dict]] = {}
    for row in rows:
        grouped.setdefault(row["category"], []).append(row)
    return jsonify({"ok": True, "repo": repo, "tags": tags,
                    "rows": len(rows), "grouped": grouped,
                    "categories": module.CATEGORIES,
                    "category_labels": module.CATEGORY_LABELS,
                    "status": module.status()})


@app.post("/admin/api/repo-tags")
@require(("admin", "superadmin"))
def api_repo_tags_action():
    module = _repo_tags_module()
    data = body()
    repo = str(data.get("repo") or "").strip()
    tag = str(data.get("tag") or "").strip()
    category = str(data.get("category") or "").strip()
    action = str(data.get("action") or "").strip().lower()
    if not repo or not category:
        raise ApiError("缺少 repo 或 category", 400)
    if category not in module.CATEGORY_LABELS:
        raise ApiError("未知标签类别：" + category, 400)
    if action in ("add", "correct"):
        if not tag or len(tag) > 40:
            raise ApiError("标签值不能为空且不超过 40 字", 400)
        if category in module.MANUAL_ONLY and action == "correct":
            pass
        if action == "correct":
            store.upsert_repo_tag(repo, str(data.get("old_tag") or tag), category,
                                  source="auto", status="deleted", locked=0,
                                  confidence=0, explain="人工纠正，旧自动标签作废")
        store.upsert_repo_tag(repo, tag, category, source="manual",
                              status="confirmed", locked=0, confidence=1.0,
                              explain="人工添加/纠正")
        result = "add" if action == "add" else "correct"
    elif action in ("confirm", "lock", "unlock", "delete"):
        if not tag:
            raise ApiError("缺少 tag", 400)
        if action == "confirm":
            store.upsert_repo_tag(repo, tag, category, source="manual",
                                  status="confirmed", locked=0, confidence=1.0,
                                  explain="人工确认")
        elif action == "lock":
            store.upsert_repo_tag(repo, tag, category, source="manual",
                                  status="confirmed", locked=1, confidence=1.0,
                                  explain="人工锁定，重算不覆盖")
        elif action == "unlock":
            store.upsert_repo_tag(repo, tag, category, source="manual",
                                  status="confirmed", locked=0, confidence=1.0,
                                  explain="人工解锁")
        else:
            store.upsert_repo_tag(repo, tag, category, source="manual",
                                  status="deleted", locked=0, confidence=0,
                                  explain="人工删除，重算不再加回")
        result = action
    else:
        raise ApiError("未知操作：" + action, 400)
    store.audit(current_user(), "repo-tags", result,
                f"{repo} {category}:{tag}")
    return jsonify({"ok": True, "action": result,
                    "tags": _repo_tag_view([{"name": repo}])[0]["tags"],
                    "status": module.status()})


@app.post("/admin/api/repo-tags/rebuild")
@require(("admin", "superadmin"))
def api_repo_tags_rebuild():
    if _repo_tags_state["running"]:
        return jsonify({"ok": True, "started": False, "reason": "running",
                        "status": _repo_tags_module().status()})
    threading.Thread(target=_repo_tags_run, name="vsadmin-repo-tags", daemon=True).start()
    return jsonify({"ok": True, "started": True,
                    "status": _repo_tags_module().status()})


@app.get("/admin/api/repo-tags/status")
@require(("viewer", "admin", "superadmin"))
def api_repo_tags_status():
    return jsonify({"ok": True, "status": _repo_tags_module().status(),
                    "running": _repo_tags_state["running"]})


@app.get("/admin/api/repo-search")
@require(("viewer", "admin", "superadmin"))
def api_repo_search():
    module = _repo_tags_module()
    actor, role = current_user(), role_of(current_user())
    visible = None
    if role != "superadmin":
        scope = _user_scope(actor, role)
        visible = set(scope.get("readable") or set())
    entries = _repo_tag_view(_repo_tag_entries(visible))
    query = (request.args.get("q") or "").strip()
    tags = [item for item in (request.args.get("tags") or "").split(",") if item.strip()]
    page = max(1, min(_int_arg("page", 1), 9999))
    size = max(1, min(_int_arg("size", 50), 200))
    result = module.search(entries, query, tags, page=page, size=size)
    return jsonify({"ok": True, **result})



# ------------------------------------------------ rc25 质量周报 --
def _quality_report_module():
    import quality_report

    return quality_report


def _quality_report_loop() -> None:
    module = _quality_report_module()
    try:
        module.loop()
    except Exception:
        logging.exception("quality report loop failed")


@app.get("/admin/api/quality-report")
@require(("viewer", "admin", "superadmin"))
def api_quality_report():
    module = _quality_report_module()
    week = (request.args.get("week") or "this").strip()
    try:
        report = module.build(week)
    except ValueError as exc:
        raise ApiError("周参数无效：" + str(exc), 400)
    return jsonify({"ok": True, **report})


@app.post("/admin/api/quality-report/generate")
@require(("admin", "superadmin"))
def api_quality_report_generate():
    module = _quality_report_module()
    week = str((body() or {}).get("week") or "last").strip()
    try:
        result = module.generate(week)
    except ValueError as exc:
        raise ApiError("周参数无效：" + str(exc), 400)
    store.audit(current_user(), "quality-report", "generate", "week=" + result["week_start"])
    return jsonify({"ok": True, **result})


@app.get("/admin/api/quality-report/export.csv")
@require(("admin", "superadmin"))
def api_quality_report_export():
    """导出质量周报（作者维度 + 合计行）CSV；与页面同一份聚合结果。"""
    week = (request.args.get("week") or "this").strip()
    try:
        report = _quality_report_module().build(week)
    except (TypeError, ValueError):
        raise ApiError("周参数不合法（this/last/YYYY-MM-DD）", 400)
    text = quality_report_csv.build(report)
    store.audit(current_user(), "quality-report-export", week,
                f"week={report.get('week_start')};authors={len(report.get('per_author') or [])}")
    return Response(text, mimetype="text/csv",
                    headers={"Content-Disposition":
                             "attachment; filename=" + quality_report_csv.filename(report.get("week_label"))})


@app.get("/admin/api/quality-report/summary")
@require(("viewer", "admin", "superadmin"))
def api_quality_report_summary():
    return jsonify({"ok": True, **_quality_report_module().home_summary()})


@app.get("/admin/api/quality-report/mine")
@require(("viewer", "admin", "superadmin"))
def api_quality_report_mine():
    limit = max(1, min(_int_arg("limit", 3), 20))
    return jsonify({"ok": True, **_quality_report_module().my_pending(current_user(), limit)})



# ------------------------------------------------ rc26 资料完整性看板 --
def _doc_completeness_module():
    import doc_completeness

    return doc_completeness


_doc_completeness_lock = threading.Lock()
_doc_completeness_state = {"running": False}


def _doc_completeness_run() -> dict:
    module = _doc_completeness_module()
    with _doc_completeness_lock:
        if _doc_completeness_state["running"]:
            return {"started": False, "reason": "running"}
        _doc_completeness_state["running"] = True
    try:
        summary = module.recalc()
        summary["started"] = True
        store.audit("system", "doc-completeness", "recalc",
                    "repos=%d rows=%d" % (summary.get("repos", 0), summary.get("rows", 0)))
        return summary
    finally:
        with _doc_completeness_lock:
            _doc_completeness_state["running"] = False


def _doc_completeness_loop() -> None:
    try:
        _doc_completeness_module().loop()
    except Exception:
        logging.exception("doc completeness loop failed")


@app.get("/admin/api/doc-completeness")
@require(("viewer", "admin", "superadmin"))
def api_doc_completeness():
    allowed = _board_allowed(current_user(), role_of(current_user()))
    data = _doc_completeness_module().board(allowed)
    data["recalc_running"] = _doc_completeness_state["running"]
    return jsonify({"ok": True, **data})


@app.post("/admin/api/doc-completeness/recalc")
@require(("admin", "superadmin"))
def api_doc_completeness_recalc():
    if _doc_completeness_state["running"]:
        return jsonify({"ok": True, "started": False, "reason": "running"})
    threading.Thread(target=_doc_completeness_run, name="vsadmin-doc-completeness",
                     daemon=True).start()
    return jsonify({"ok": True, "started": True})


@app.post("/admin/api/doc-completeness/override")
@require(("admin", "superadmin"))
def api_doc_completeness_override():
    module = _doc_completeness_module()
    data = body() or {}
    repo = str(data.get("repo") or "").strip()
    category = str(data.get("category") or "").strip()
    if not module.is_product_repo(repo):
        raise ApiError("只支持产品仓（仓名 ^26\\d{3}_）", 400)
    if category not in module.CATEGORY_LABELS:
        raise ApiError("未知资料类别：" + category, 400)
    flag = bool(data.get("not_applicable"))
    store.set_doc_override(repo, category, flag)
    store.audit(current_user(), "doc-completeness", "override",
                "%s %s not_applicable=%s" % (repo, category, flag))
    module.recalc()
    return jsonify({"ok": True, "repo": repo, "category": category,
                    "not_applicable": flag,
                    "board": module.board()})


@app.get("/admin/api/doc-completeness/export")
@require(("viewer", "admin", "superadmin"))
def api_doc_completeness_export():
    module = _doc_completeness_module()
    allowed = _board_allowed(current_user(), role_of(current_user()))
    payload = module.csv_text(allowed)
    return Response(payload, mimetype="text/csv; charset=utf-8",
                    headers={"Content-Disposition":
                             "attachment; filename=doc-completeness.csv"})


@app.post("/admin/api/doc-completeness/attribute")
@require(("admin", "superadmin"))
def api_doc_completeness_attribute():
    """仓库属性「需要认证」：只有标了的仓才把认证资料计入完整度。"""
    module = _doc_completeness_module()
    data = body() or {}
    repo = str(data.get("repo") or "").strip()
    name = str(data.get("attribute") or module.CERT_REQUIRED_ATTR).strip()
    if not module.is_product_repo(repo):
        raise ApiError("只支持产品仓（仓名 ^26\\d{3}_）", 400)
    if name != module.CERT_REQUIRED_ATTR:
        raise ApiError("未知仓库属性：" + name, 400)
    enabled = bool(data.get("enabled"))
    store.set_repo_attribute(repo, name, enabled)
    store.audit(current_user(), "doc-completeness", "attribute",
                "%s %s=%s" % (repo, name, enabled))
    module.recalc()
    return jsonify({"ok": True, "repo": repo, "attribute": name, "enabled": enabled,
                    "board": module.board()})



# ------------------------------------------------ rc27 交付就绪度 --
def _delivery_module():
    import delivery_readiness

    return delivery_readiness


@app.get("/admin/api/delivery-readiness")
@require(("viewer", "admin", "superadmin"))
def api_delivery_readiness():
    allowed = _board_allowed(current_user(), role_of(current_user()))
    data = _delivery_module().board(allowed)
    data["recalc_running"] = _doc_completeness_state["running"]
    return jsonify({"ok": True, **data})


@app.post("/admin/api/delivery-readiness/recalc")
@require(("admin", "superadmin"))
def api_delivery_readiness_recalc():
    return api_doc_completeness_recalc()


@app.post("/admin/api/delivery-readiness/config")
@require(("admin", "superadmin"))
def api_delivery_readiness_config():
    module = _delivery_module()
    data = body() or {}
    required = data.get("required")
    if not isinstance(required, list):
        raise ApiError("required 必须是类别 key 列表", 400)
    try:
        module.set_required_categories(required)
    except ValueError as exc:
        raise ApiError(str(exc), 400)
    store.audit(current_user(), "delivery-readiness", "config",
                "required=" + ",".join(module.required_categories()))
    if not _doc_completeness_state["running"]:
        threading.Thread(target=_doc_completeness_run, name="vsadmin-doc-completeness",
                         daemon=True).start()
    return jsonify({"ok": True, "required": list(module.required_categories()),
                    "started": True})


@app.get("/admin/api/delivery-readiness/export")
@require(("viewer", "admin", "superadmin"))
def api_delivery_readiness_export():
    allowed = _board_allowed(current_user(), role_of(current_user()))
    payload = _delivery_module().csv_text(allowed)
    return Response(payload, mimetype="text/csv; charset=utf-8",
                    headers={"Content-Disposition":
                             "attachment; filename=delivery-readiness.csv"})



@app.post("/admin/api/maintenance/prune")
@require(("superadmin",))
def api_maintenance_prune():
    """Drop console rows that reference deleted repositories or groups."""
    existing = set(vs.list_repo_names())
    known = set(groups.group_names())
    removed = store.prune_dangling(existing, known)
    _invalidate_visibility()
    store.audit(current_user(), "maintenance-prune", "dangling rows",
                json.dumps(removed, ensure_ascii=False))
    return jsonify({"ok": True, "removed": removed})


@app.get("/admin/api/health")
def api_health():
    """Liveness probe for the watchdog: no auth, no data, just the essentials."""
    checks = {}
    # liveness 必须快：只读缓存（后台每 10 分钟跑一次 quick_check），
    # 不在这里做全库扫描，避免写并发/大库时门狗误重启（2026-11-24 生产 503）。
    checks["db"] = _DB_HEALTH.get("value") or "ok"
    checks["db_checked_age"] = (round(time.time() - _DB_HEALTH["at"])
                               if _DB_HEALTH.get("at") else None)
    try:
        checks["db_writable"] = os.access(config.DATA_DIR, os.W_OK)
    except Exception:
        checks["db_writable"] = False
    try:
        checks["repos_root"] = os.path.isdir(config.REPOS_ROOT)
    except Exception:
        checks["repos_root"] = False
    checks["index_age"] = indexer.STATUS.as_dict().get("age_seconds")
    checks["uptime"] = int(time.time() - STARTED_AT)
    try:
        with _INFLIGHT_LOCK:
            starts = list(_INFLIGHT.values())
        checks["inflight"] = len(starts)
        checks["oldest_request_age"] = round(time.time() - min(starts), 1) if starts else 0
    except Exception:
        checks["inflight"] = 0
    ok = checks.get("db") == "ok" and checks.get("repos_root")
    return jsonify({"ok": ok, "checks": checks}), (200 if ok else 503)


# ------------------------------------------------- capacity & cutover ------
_CAPACITY_CACHE: dict = {"at": 0.0, "value": None}
_TASK_CACHE: dict = {}


def _dir_size(path: str) -> int:
    total = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.path.getsize(os.path.join(root, name))
            except OSError:
                pass
    return total


def _path_size(path: str) -> int:
    if os.path.isfile(path):
        try:
            return os.path.getsize(path)
        except OSError:
            return 0
    return _dir_size(path) if os.path.isdir(path) else 0


def _cleanup_staging(hours: float = 6) -> int:
    """Remove stale staging entries (leftovers from dumps/hotcopy/drills)."""
    removed = 0
    try:
        entries = os.listdir(config.STAGING_DIR)
    except OSError:
        return 0
    for name in entries:
        path = os.path.join(config.STAGING_DIR, name)
        try:
            age = time.time() - os.path.getmtime(path)
        except OSError:
            continue
        if age <= hours * 3600:
            continue
        removed_bytes = _path_size(path)
        if os.path.isdir(path):
            _force_rmtree(path)
        else:
            try:
                os.chmod(path, stat.S_IWRITE)
            except OSError:
                pass
            try:
                os.remove(path)
            except OSError:
                try:
                    subprocess.run(["cmd", "/c", "del", "/f", "/q", path],
                                   capture_output=True,
                                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                except Exception:
                    pass
                if os.path.exists(path):
                    continue
        store.audit("system", "staging-cleanup", name,
                    f"age={round(age/3600,1)}h bytes={removed_bytes}")
        removed += 1
    return removed


def _capacity_metrics() -> dict:
    now = time.time()
    if _CAPACITY_CACHE["value"] and now - _CAPACITY_CACHE["at"] < 30:
        return _CAPACITY_CACHE["value"]
    metrics = {
        "admin_db": {"path": config.DB_PATH, "bytes": _path_size(config.DB_PATH)},
        "backups": {"path": config.BACKUP_DIR, "bytes": _path_size(config.BACKUP_DIR)},
        "recycle": {"path": config.RECYCLE_DIR, "bytes": _path_size(getattr(config, "RECYCLE_DIR", ""))},
        "staging": {"path": config.STAGING_DIR, "bytes": _path_size(config.STAGING_DIR)},
        "logs": {"path": os.path.dirname(config.LOG_PATH), "bytes": _path_size(config.LOG_PATH)},
        "reports": {"path": os.path.join(config.DATA_DIR, "reports"),
                    "bytes": _path_size(os.path.join(config.DATA_DIR, "reports"))},
    }
    for item in metrics.values():
        item["size_text"] = vs.human_size(item["bytes"])
    # free space on every drive that matters (repos + backup targets)
    drives: dict[str, str] = {}
    drives[os.path.splitdrive(config.REPOS_ROOT)[0] or "C:"] = "仓库盘"
    for policy in store.list_backup_policies():
        target = (policy.get("target_dir") or "").strip()
        if target:
            drive = os.path.splitdrive(target)[0] or "C:"
            drives.setdefault(drive, "备份目标盘")
    drives.setdefault(os.path.splitdrive(config.BACKUP_DIR)[0] or "C:", "默认备份盘")
    disks = []
    for drive, label in drives.items():
        info = shutil_disk(drive + "\\")
        if info:
            disks.append({"drive": drive, "label": label, **info})
    metrics["disks"] = disks
    stale = []
    try:
        for name in os.listdir(config.STAGING_DIR):
            path = os.path.join(config.STAGING_DIR, name)
            try:
                age = time.time() - os.path.getmtime(path)
            except OSError:
                continue
            if age > 6 * 3600:
                stale.append({"name": name, "age_hours": round(age / 3600, 1),
                              "bytes": _path_size(path)})
    except OSError:
        pass
    metrics["staging_stale"] = stale
    _CAPACITY_CACHE.update({"at": now, "value": metrics})
    return metrics


def _missing_task(name: str) -> dict:
    return {"name": name, "state": "missing", "last_result": None,
            "last_run": "", "next_run": "", "arguments": "", "ok": False}


def _task_ok(value: dict) -> bool:
    return value["state"] != "missing" and (
        value["state"] == "Running" or value["last_result"] in (0, 267009, 267011, None))


_TASK_STATE_NAMES = {"1": "Disabled", "2": "Queued", "3": "Ready", "4": "Running"}


def _run_powershell(script: str, timeout: int) -> str:
    proc = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True, timeout=timeout,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return (proc.stdout or b"").decode("utf-8", "replace").strip() or "[]"


def _task_rows_from_json(raw: str) -> dict:
    value: dict = {}
    data = json.loads(raw or "[]")
    if isinstance(data, dict):
        data = [data]
    for item in data or []:
        name = str(item.get("name") or "")
        if not name:
            continue
        state = item.get("state")
        if isinstance(state, int) or str(state).isdigit():
            state = _TASK_STATE_NAMES.get(str(state), str(state))
        value[name] = {
            "name": name,
            "state": str(state or ""),
            "last_result": item.get("last_result"),
            "last_run": item.get("last_run") or "",
            "next_run": item.get("next_run") or "",
            "arguments": item.get("arguments") or "",
        }
    return value


def _query_tasks_com(names: list[str]) -> dict:
    """任务计划 COM（Schedule.Service）一次取回全部任务：实测 8 个任务 0.27 秒。

    Get-ScheduledTask 每条都要新建一次 COM/管线，8 条合计 4.6 秒，/api/system
    冷缓存请求因此被记成 5 秒级 slow request（2026-11-28 门槛实测）。
    """
    if not names:
        return {}
    quoted = ",".join("'" + str(name).replace("'", "''") + "'" for name in names)
    script = (
        "$names=@(" + quoted + ");"
        "$svc=New-Object -ComObject Schedule.Service;"
        "$svc.Connect();$folder=$svc.GetFolder('\\');"
        "$out=foreach($n in $names){"
        "try{$t=$folder.GetTask($n)}catch{continue};"
        "[pscustomobject]@{name=$n;state=$t.State;last_result=$t.LastTaskResult;"
        "last_run=if($t.LastRunTime -and $t.LastRunTime.Year -gt 2000){$t.LastRunTime.ToString('s')}else{''};"
        "next_run=if($t.NextRunTime -and $t.NextRunTime.Year -gt 2000){$t.NextRunTime.ToString('s')}else{''};"
        "arguments=(($t.Definition.Actions|ForEach-Object{[string]$_.Arguments}) -join ' ; ')}};"
        "ConvertTo-Json -InputObject @($out) -Compress -Depth 4"
    )
    return _task_rows_from_json(_run_powershell(script, 30))


def _query_tasks_cmdlet(names: list[str]) -> dict:
    """回退实现：受限环境（COM 不可用）用 Get-ScheduledTask 逐条查，慢但兼容。"""
    if not names:
        return {}
    quoted = ",".join("'" + str(name).replace("'", "''") + "'" for name in names)
    script = (
        "$names=@(" + quoted + ");"
        "$out=foreach($n in $names){"
        "$t=Get-ScheduledTask -TaskName $n -ErrorAction SilentlyContinue;"
        "if($t){$i=Get-ScheduledTaskInfo -TaskName $n;"
        "[pscustomobject]@{name=$n;state=[string]$t.State;last_result=$i.LastTaskResult;"
        "last_run=if($i.LastRunTime){$i.LastRunTime.ToString('s')}else{''};"
        "next_run=if($i.NextRunTime){$i.NextRunTime.ToString('s')}else{''};"
        "arguments=(($t.Actions|ForEach-Object{[string]$_.Arguments}) -join ' ; ')}}}"
        "ConvertTo-Json -InputObject @($out) -Compress -Depth 3"
    )
    return _task_rows_from_json(_run_powershell(script, 40))


def _query_tasks_powershell(names: list[str]) -> dict:
    if not names:
        return {}
    try:
        value = _query_tasks_com(names)
    except Exception:
        logging.exception("scheduled task COM query failed")
        value = {}
    if not value:
        try:
            value = _query_tasks_cmdlet(names)
        except Exception:
            logging.exception("scheduled task cmdlet query failed")
            value = {}
    return value

def _tasks_info(names: list[str]) -> dict:
    """按需取任务信息；20 秒内命中缓存，缺任何一个就整批重查。"""
    names = list(dict.fromkeys(names))
    now = time.time()
    cached = _TASK_CACHE.get("value") or {}
    if cached and now - float(_TASK_CACHE.get("at") or 0) < 20 and all(n in cached for n in names):
        # 命中缓存也要补 ok：缓存里存的是原始字段，"ok" 是派生值。
        # 少了它 _cutover_gates 取 item["ok"] 会 KeyError（rc69/rc70 门槛实测）。
        return {name: {**cached[name], "ok": _task_ok(cached[name])} for name in names}
    fresh = _query_tasks_powershell(names)
    merged = dict(cached)
    merged.update(fresh)
    for name in names:
        merged.setdefault(name, _missing_task(name))
    _TASK_CACHE.update({"at": now, "value": merged})
    result = {}
    for name in names:
        value = dict(merged[name])
        value["ok"] = _task_ok(value)
        result[name] = value
    return result


def _scheduled_task_info(name: str) -> dict:
    return _tasks_info([name])[name]


def _scheduled_task_arguments(name: str) -> str:
    return str(_tasks_info([name])[name].get("arguments") or "")


# 安装器会注册的全部计划任务及其可选性。
# 为什么必须列全：生产 /api/system 曾只返回 4 个任务，每 10 分钟跑一次、决定
# judged_by 是 rules 还是 llm 的质量判定 worker 不在列表里——AI 判定实际没生效时
# 系统健康页仍是绿的（2026-11-27 生产实测：配置 llm、实际 358 条全 rules）。
# optional=True 的原因只有两种：NativeShell 模式不注册 SiteProbe；
# -SkipQualityJudge 的实验室安装不注册 Quality Judge。缺它们不算故障。
CONSOLE_TASKS = (
    ("VisualSVN Admin Console", False),
    ("VisualSVN Admin Console Watchdog", False),
    ("VisualSVN Admin Console Backup", False),
    ("VisualSVN Admin Console Inspect", False),
    ("VisualSVN Admin Console LogRewrite Prune", False),
    ("VisualSVN-Console-CapacityWatch", False),
    ("VisualSVN Admin Console Quality Judge", True),
    ("VisualSVN-Console-SiteProbe", True),
)


def _tasks_status() -> list[dict]:
    infos = _tasks_info([name for name, _optional in CONSOLE_TASKS])
    items = []
    for name, optional in CONSOLE_TASKS:
        item = dict(infos[name])
        item["optional"] = optional
        if optional and item["state"] == "missing":
            continue
        items.append(item)
    return items


_SYSTEM_AUX: dict = {"at": 0.0, "value": None}
_AUDIT_CHAIN_CACHE: dict = {"at": 0.0, "value": None}


def _compute_system_aux() -> dict:
    rows = store.repo_stats()
    metrics = _capacity_metrics()
    tasks = _tasks_status()
    gates = _cutover_gates(rows)
    return {"at": time.time(), "tasks": tasks, "capacity": gates["capacity"],
            "gates": {"ok": gates["ok"], "items": gates["items"]},
            "metrics_raw": metrics}


def _system_aux() -> dict:
    cached = _SYSTEM_AUX.get("value")
    if cached and time.time() - float(_SYSTEM_AUX.get("at") or 0) < 120:
        return cached
    return _refresh_system_aux()


def _refresh_system_aux() -> dict:
    value = _compute_system_aux()
    _SYSTEM_AUX["value"] = value
    _SYSTEM_AUX["at"] = value["at"]
    return value


def _system_aux_loop() -> None:
    # Pre-compute scheduled tasks / capacity / gates so /system answers instantly.
    while True:
        try:
            _refresh_system_aux()
        except Exception:
            logging.exception("system aux refresh failed")
        try:
            _login_security_tick()
        except Exception:
            logging.exception("login security scan failed")
        try:
            if _auto_integrity_due() and not any(
                    job.get("status") == "running" and job.get("kind") in ("backup", "backup-verify")
                    for job in jobs.JOBS.list(30)):
                jobs.JOBS.run("backup-verify", "auto",
                              lambda job: _run_backup_integrity("latest", "system", job),
                              owner="system")
        except Exception:
            logging.exception("auto backup integrity failed")
        time.sleep(20)


_LOGIN_SECURITY_LAST = {"at": 0.0}


def _login_security_tick() -> None:
    if time.time() - float(_LOGIN_SECURITY_LAST.get("at") or 0) < 60:
        return
    _LOGIN_SECURITY_LAST["at"] = time.time()
    _scan_login_failures("system", 15, 30)


def _backup_integrity() -> dict:
    try:
        data = json.loads(store.get_meta("backup_integrity", "{}") or "{}")
    except ValueError:
        data = {}
    if not isinstance(data, dict):
        data = {}
    data.setdefault("last_run", "")
    data.setdefault("scope", "")
    data.setdefault("checked", 0)
    data.setdefault("ok", 0)
    data.setdefault("failed", [])
    data.setdefault("latest_failed", 0)
    data.setdefault("coverage_pct", 0)
    data.setdefault("next_run", "")
    data.setdefault("by_backup", {})
    return data


def _run_backup_integrity(scope: str, actor: str, job: "jobs.Job | None" = None) -> dict:
    """L1: manifest sha256 for every selected backup; L2: svnadmin verify for latest hotcopy per repo."""
    import time as _time

    started = _time.time()
    records = store.list_backups()
    if scope.startswith("policy:"):
        policy_id = scope.split(":", 1)[1]
        records = [item for item in records if item.get("policy_id") == policy_id]
    latest_by_repo: dict[str, dict] = {}
    latest_hotcopy: dict[str, dict] = {}
    for record in records:
        latest_by_repo.setdefault(record.get("repo") or "", record)
        if record.get("kind") == "hotcopy":
            latest_hotcopy.setdefault(record.get("repo") or "", record)
    if scope == "all":
        selected = list(records)
    else:
        seen_ids = set()
        selected = []
        for record in list(latest_by_repo.values()) + list(latest_hotcopy.values()):
            if record["id"] in seen_ids:
                continue
            seen_ids.add(record["id"])
            selected.append(record)
    deep_ids = {record["id"] for record in latest_hotcopy.values()
                if scope == "all" or record["id"] in {item["id"] for item in selected}}
    total_bytes = sum(int(item.get("size_bytes") or 0) for item in selected)
    if total_bytes > 20 * 1024 ** 3:
        selected = selected[: max(1, int(len(selected) * (20 * 1024 ** 3) / max(total_bytes, 1)))]
    existing_repos = {row["name"] for row in store.repo_stats()}
    failed = []
    deep_done = 0
    if job is not None:
        job.total = max(1, len(selected))
        job.message = f"完整性校验：{len(selected)} 份备份"
    old_status = _backup_integrity().get("by_backup") or {}
    statuses = dict(old_status)
    for index, record in enumerate(selected):
        if job is not None:
            job.done = index
            job.message = f"校验 {index + 1}/{len(selected)} {record['id']}"
        path = record.get("path") or ""
        ok, reason = repo_ops.validate_backup(path, deep=False)
        if ok:
            if record["id"] in deep_ids and record.get("kind") == "hotcopy":
                ok, reason = repo_ops.validate_backup(path, deep=True)
                if ok:
                    deep_done += 1
        statuses[record["id"]] = {"status": "ok" if ok else "failed",
                                  "checked_at": store.now(),
                                  "reason": "" if ok else reason}
        if not ok:
            failed.append({"id": record["id"], "repo": record.get("repo"),
                           "kind": record.get("kind"), "reason": reason})
    latest_failed = sum(1 for item in failed
                        if existing_repos and item["id"] == (latest_by_repo.get(item["repo"]) or {}).get("id"))
    checked = len(selected)
    coverage = round(100.0 * checked / len(records), 1) if records else 0.0
    data = {
        "last_run": store.now(),
        "scope": scope,
        "checked": checked,
        "ok": checked - len(failed),
        "failed": failed[:50],
        "latest_failed": latest_failed,
        "coverage_pct": coverage,
        "deep_checked": deep_done,
        "seconds": round(_time.time() - started, 1),
        "next_run": _next_integrity_run(),
        "by_backup": statuses,
    }
    store.set_meta("backup_integrity", json.dumps(data, ensure_ascii=False))
    try:
        _refresh_system_aux()
    except Exception:
        logging.exception("refresh gates after integrity failed")
    store.audit(actor, "backup-integrity", scope,
                f"checked={checked} ok={checked - len(failed)} latest_failed={latest_failed}")
    if failed:
        _send_alert(f"备份完整性校验失败 {len(failed)} 份（最新副本失败 {latest_failed}）",
                    "danger", 4106, "backup-integrity")
    if job is not None:
        job.done = job.total
    return {key: value for key, value in data.items() if key != "by_backup"}


def _next_integrity_run() -> str:
    from datetime import datetime as _dt, timedelta as _td

    now = _dt.now()
    days = (6 - now.weekday()) % 7
    target = (now + _td(days=days)).replace(hour=5, minute=0, second=0, microsecond=0)
    if target <= now:
        target += _td(days=7)
    return target.isoformat(timespec="seconds")


def _auto_integrity_due() -> bool:
    data = _backup_integrity()
    if not data.get("last_run"):
        return True
    try:
        from datetime import datetime as _dt, timedelta as _td

        last = _dt.fromisoformat(data["last_run"])
    except ValueError:
        return True
    now = _dt.now(last.tzinfo) if last.tzinfo else _dt.now()
    if now - last < _td(days=6):
        return False
    return now.weekday() == 6 and now.hour == 5


def _backup_gate_state(configured: bool, ok: bool) -> str:
    """备份类门禁的三态：未配置 / 通过 / 不达标。

    为什么需要三态：生产从未配置仓库备份策略时，4 项备份门禁长期为红，
    文案却写"没有策略把备份写到仓库盘以外"与"最近 48 小时没有备份"混在一起，
    看的人会以为"备份坏了"。未配置要明确说未配置，红仍保留（仓库确实没被保护）。
    """
    if not configured:
        return "unconfigured"
    return "ok" if ok else "fail"


def _backup_coverage(rows: list[dict], backups: list[dict]) -> dict:
    """按启用策略统计"哪些仓库被策略覆盖、其中哪些 48 小时内备份过"。

    门禁与仓库健康必须共用这一份口径：全局任意一份新备份不代表 1047 个仓库都被保护。
    """
    days: dict[str, int] = {}
    for item in backups:
        repo_name = str(item.get("repo") or "")
        if not repo_name:
            continue
        age = _days_since(item.get("created_at") or "")
        if age >= 0:
            days[repo_name] = min(age, days.get(repo_name, age))
    policies = [policy for policy in store.list_backup_policies() if policy.get("enabled")]
    covered: set[str] = set()
    for policy in policies:
        try:
            covered.update(_scope_repos(policy))
        except Exception:
            logging.exception("backup policy scope failed: %s", policy.get("id"))
    visible = {row["name"] for row in rows}
    covered_visible = covered & visible
    fresh_days = settings_center.get_int("backup_fresh_days")
    fresh = {name for name in covered_visible if days.get(name) is not None
             and days.get(name) < fresh_days}
    return {"configured": bool(policies), "policies": len(policies),
            "covered": covered_visible, "fresh": fresh,
            "stale": sorted(covered_visible - fresh), "days": days}


def _cutover_gates(rows: list[dict]) -> dict:
    tasks = _tasks_status()
    metrics = _capacity_metrics()
    users_count = len(vs.list_users())
    known_groups = set(groups.group_names())
    existing_map = store.repo_group_map()
    missing = sum(1 for row in rows
                  if _repo_group_set(row["name"], existing_map) - known_groups)
    backups = store.list_backups()
    coverage = _backup_coverage(rows, backups)
    existing_names = {row["name"] for row in rows}
    drills = [drill for drill in store.list_drills(50)
              if drill.get("repo") in existing_names and drill.get("ok")]
    drill_days = min((_days_since(drill.get("created_at") or "") for drill in drills
                      if _days_since(drill.get("created_at") or "") >= 0), default=-1)
    policies = [policy for policy in store.list_backup_policies() if policy.get("enabled")]
    backup_configured = bool(policies)
    # 演练门禁旧口径是"任意一个仓库最近演练过"。演练是按策略（且需在策略里勾选
    # 自动演练）逐个范围跑的，只看全局任意一次会被"某个无关仓库演练过"骗过；
    # 这里要求每个开启了演练的启用策略，45 天内有作用域内通过的演练。
    drill_policies = [policy for policy in policies if policy.get("drill_enabled")]
    drill_missing: list[str] = []
    for policy in drill_policies:
        try:
            scope_repos = set(_scope_repos(policy)) & existing_names
        except Exception:
            logging.exception("drill scope failed: %s", policy.get("id"))
            scope_repos = set()
        recent = min((_days_since(drill.get("created_at") or "") for drill in drills
                      if drill.get("repo") in scope_repos
                      and _days_since(drill.get("created_at") or "") >= 0), default=-1)
        if not 0 <= recent <= settings_center.get_int("drill_fresh_days"):
            drill_missing.append(policy.get("name") or policy.get("id") or "")
    drill_ok = bool(drill_policies) and not drill_missing
    covered_visible = coverage["covered"]
    covered_stale = coverage["stale"]
    fresh_all = bool(covered_visible) and not covered_stale
    separate = []
    separate_problems = []
    repos_drive = os.path.splitdrive(config.REPOS_ROOT)[0].upper()
    for policy in policies:
        target = (policy.get("target_dir") or "").strip()
        if not target:
            continue
        drive = os.path.splitdrive(target)[0].upper()
        if drive in ("", repos_drive):
            continue
        name = policy.get("name") or policy["id"]
        path_ok = os.path.isdir(target) and os.access(target, os.W_OK)
        last_ok = (policy.get("last_status") == "ok")
        if path_ok and last_ok:
            separate.append(name)
        else:
            reason = []
            if not os.path.isdir(target):
                reason.append("目标路径不存在（盘未挂载？）")
            elif not os.access(target, os.W_OK):
                reason.append("目标路径不可写")
            if not last_ok:
                reason.append("最近一次执行 " + str(policy.get("last_status") or "unknown"))
            separate_problems.append(name + "：" + "；".join(reason))
    acl_clean = True
    acl_detail = "OK"
    try:
        proc = subprocess.run(
            ["icacls", config.REPOS_ROOT], capture_output=True, timeout=25,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        text = (proc.stdout or b"").decode("gbk", "replace")
        risky = [line for line in text.splitlines()
                 if any(mark in line for mark in ("Everyone", "BUILTIN\\Users", "Users:",
                                                  "Authenticated Users", "INTERACTIVE"))
                 and "(F)" in line]
        if risky:
            acl_clean = False
            acl_detail = risky[0].strip()[:160]
    except Exception:
        acl_clean = False
        acl_detail = "无法读取 ACL"
    integrity = _backup_integrity()
    # 校验结果没有时效：一年前"校验通过"也会让门禁一直绿。完整性任务每周日 05:00 跑，
    # 所以按 8 天（一个周期 + 1 天余量）判断结果是否还代表现状。
    integrity_days = _days_since(integrity.get("last_run") or "")
    integrity_fresh = 0 <= integrity_days <= settings_center.get_int("backup_integrity_days")
    integrity_ok = (int(integrity.get("checked") or 0) > 0
                    and int(integrity.get("latest_failed") or 0) == 0
                    and integrity_fresh)
    backup_task = next((item for item in tasks if item["name"] == "VisualSVN Admin Console Backup"), {})
    backup_task_ok = (backup_task.get("last_result") == 0 and bool(backup_task.get("last_run")))
    cert = ((_version_manifest().get("certificate")) or {})
    cert_issuer = str(cert.get("issuer") or "").strip().lower()
    cert_subject = str(cert.get("subject") or "").strip().lower()
    cert_self_signed = bool(cert_issuer and cert_subject and cert_issuer == cert_subject)
    cert_days = cert.get("days_left")
    cert_trusted = False
    cert_note = "未读取到证书"
    if cert:
        if cert_self_signed:
            cert_note = "证书为自签（issuer=subject），生产需替换为受信 CA 证书"
        elif cert_days is None:
            cert_note = "无法解析证书有效期"
        elif float(cert_days) < 30:
            cert_note = f"证书仅剩 {cert_days} 天"
        else:
            cert_trusted = True
            cert_note = f"有效期剩余 {cert_days} 天，issuer={cert_issuer}"
    rollback_raw = store.get_meta("rollback_tested", "")
    rollback_ok = False
    rollback_note = "尚未记录（需在验收机提权演练）"
    if rollback_raw:
        try:
            rollback_info = json.loads(rollback_raw) if str(rollback_raw).strip().startswith("{") else {}
        except ValueError:
            rollback_info = {}
        if rollback_info:
            rollback_ok = bool(rollback_info.get("ok"))
            rollback_note = ((rollback_info.get("at") or "") + " by " +
                             (rollback_info.get("by") or "") + " " +
                             (rollback_info.get("detail") or ""))[:200]
            if not rollback_ok:
                rollback_note = "回滚演练健康检查未通过：" + rollback_note
        else:
            rollback_ok = True
            rollback_note = str(rollback_raw)[:200]
    gates = [
        {"key": "groups_complete", "label": "权限配置无缺失组",
         "ok": missing == 0, "note": f"{missing} 个仓库引用不存在的组" if missing else "所有组均已创建"},
        {"key": "htpasswd_imported", "label": "账号已导入（真实用户 ≥ 10）",
         "ok": users_count >= 10, "note": f"当前 htpasswd 账号数 {users_count}"},
        {"key": "backup_separate", "label": "备份已迁独立盘/UNC",
         "ok": bool(separate),
         "state": _backup_gate_state(backup_configured, bool(separate)),
         "note": (("已配置：" + "、".join(separate)) if separate
                  else ("；".join(separate_problems) if separate_problems
                        else ("未配置仓库备份策略；控制台安装备份（admin.db）仍每天执行"
                              if not backup_configured
                              else "没有策略把备份写到仓库盘以外的位置")))},
        {"key": "backup_fresh", "label": "启用策略覆盖的仓库均有 48 小时内备份",
         "ok": fresh_all,
         "state": _backup_gate_state(backup_configured, fresh_all),
         "note": (f"覆盖的 {len(covered_visible)} 个仓库均有 48 小时内备份" if fresh_all else
                  (# 未配置时不要拿"没有副本"当失败原因，先说清是没配策略
                   "未配置仓库备份策略，暂无仓库副本" if not backup_configured
                   else f"{len(covered_stale)}/{len(covered_visible)} 个覆盖仓库缺 48 小时内备份："
                        + "、".join(covered_stale[:5]) + ("…" if len(covered_stale) > 5 else "")))},
        {"key": "backup_integrity_ok", "label": "备份完整性校验通过且在 8 天内（最新副本）",
         "ok": integrity_ok,
         "state": _backup_gate_state(backup_configured, integrity_ok),
         "note": (
             (f"最近校验 {integrity_days} 天前：{integrity.get('checked', 0)} 份，"
              f"失败 {len(integrity.get('failed') or [])}，"
              f"最新副本失败 {integrity.get('latest_failed', 0)}，覆盖率 {integrity.get('coverage_pct', 0)}%"
              + ("（超过 8 天，请重新校验）" if not integrity_fresh else ""))
             if integrity.get("last_run") else "尚未执行完整性校验")},
        {"key": "drill_recent", "label": "每个开启演练的策略 45 天内有通过演练",
         "ok": drill_ok,
         "state": _backup_gate_state(backup_configured, drill_ok),
         "note": ("未配置仓库备份策略" if not backup_configured else
                  ("启用策略均未开启自动演练（可在策略里勾选「自动演练」）" if not drill_policies else
                   (f"{len(drill_missing)} 个策略 45 天内没有作用域内通过的演练："
                    + "、".join(drill_missing[:5]) if drill_missing else
                    f"{len(drill_policies)} 个策略均有 45 天内通过的演练；最近一次在 {drill_days} 天前")))},
        {"key": "tasks_ok", "label": f"{len(tasks)} 个计划任务正常",
         "ok": (all(item["ok"] for item in tasks) and backup_task_ok),
         "note": ("；".join(f"{item['name'].replace('VisualSVN Admin Console', '控制台')}:"
                           f"{item['state']}/{item['last_result']}" for item in tasks)
                  + ("" if backup_task_ok else "；[备份任务尚未成功运行]"))},
        {"key": "acl_clean", "label": "仓库目录无临时用户 ACL",
         "ok": acl_clean, "note": acl_detail},
        {"key": "certificate_trusted", "label": "HTTPS 证书可信（非自签）且 ≥30 天",
         "ok": cert_trusted, "note": cert_note},
        {"key": "rollback_tested", "label": "install.ps1 -Rollback 已在验收机演练",
         "ok": rollback_ok, "note": rollback_note},
    ]
    return {"ok": all(gate["ok"] for gate in gates), "items": gates,
            "capacity": {"metrics": {key: {"path": value.get("path"), "size_text": value.get("size_text"),
                                           "bytes": value.get("bytes")}
                                     for key, value in metrics.items() if key not in ("disks", "staging_stale")},
                          "disks": metrics.get("disks") or [],
                          "staging_stale": metrics.get("staging_stale") or []},
            "tasks": tasks}



@app.post("/admin/api/system/staging/cleanup")
@require(("superadmin",))
def api_staging_cleanup():
    data = body()
    hours = float(data.get("hours") or 6)
    removed = _cleanup_staging(max(1.0, min(hours, 72)))
    store.audit(current_user(), "staging-cleanup", "manual", f"removed={removed}")
    return jsonify({"ok": True, "removed": removed})


# ------------------------------------------------------ alerts & metrics --
METRICS_PATH = os.path.join(config.DATA_DIR, "metrics.json")
ALERT_LOG_KEY = "alert_log"


def _alert_script() -> str:
    installed = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                             "deploy", "notify.ps1")
    source = os.path.join(r"C:\vsadmin", "deploy", "notify.ps1")
    return installed if os.path.isfile(installed) else source


def _append_alert(entry: dict) -> None:
    try:
        log = json.loads(store.get_meta(ALERT_LOG_KEY, "[]") or "[]")
    except ValueError:
        log = []
    entry = dict(entry)
    entry.setdefault("id", uuid.uuid4().hex[:12])
    entry.setdefault("read", False)
    log.append(entry)
    store.set_meta(ALERT_LOG_KEY, json.dumps(log[-50:], ensure_ascii=False))


_ALERT_DEDUPE_META = "alert_dedupe"


def _alert_dedupe_allows(key: str, minutes: int, now: float | None = None) -> bool:
    """同一 key 在窗口内只放行一次告警。

    证据：生产 2026-11-27 14:46～19:06 每 10 分钟产生一条「控制台容量告警」，
    event_id/target 完全相同、数字一次比一次大；容量巡检是无状态重算，
    没有去重就会把同一条风险刷成几十条未读通知。
    """
    if not key or minutes <= 0:
        return True
    stamp = time.time() if now is None else float(now)
    try:
        data = json.loads(store.get_meta(_ALERT_DEDUPE_META, "") or "{}")
    except ValueError:
        data = {}
    if not isinstance(data, dict):
        data = {}
    last = float(data.get(key) or 0)
    if last and stamp - last < minutes * 60:
        return False
    data[key] = stamp
    if len(data) > 100:
        for old_key in sorted(data, key=lambda item: data[item])[:len(data) - 100]:
            data.pop(old_key, None)
    store.set_meta(_ALERT_DEDUPE_META, json.dumps(data, ensure_ascii=False))
    return True


def _send_alert(message: str, level: str = "warn", event_id: int = 4100,
                target: str = "", dedupe_minutes: int = 0) -> bool:
    # 去重键优先用业务 target（如 capacity），否则退回事件号+文案前缀
    dedupe_key = (str(event_id) + ":" + target) if target else (
        str(event_id) + ":" + str(message or "")[:60])
    if not _alert_dedupe_allows(dedupe_key, int(dedupe_minutes or 0)):
        logging.info("alert suppressed by dedupe: %s", dedupe_key)
        return False
    delivered = False
    script = _alert_script()
    if os.path.isfile(script):
        try:
            args = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", script,
                    "-Message", message[:3500], "-Level", level, "-EventId", str(event_id)]
            if target:
                args += ["-Target", target]
            proc = subprocess.run(args,
                capture_output=True, timeout=90,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            delivered = proc.returncode == 0
        except Exception:
            logging.exception("alert notification failed")
    _append_alert({"at": store.now(), "level": level, "event_id": event_id,
                   "message": message[:2000], "delivered": delivered})
    return delivered


def _quota_warnings() -> list[dict]:
    """仓库配额使用率告警（>=80% warn / >=95% danger）。"""
    warnings: list[dict] = []
    try:
        quotas = store.get_repo_quotas()
        sizes = {row["name"]: int(row.get("size_bytes") or 0) for row in store.repo_stats()}
    except Exception:
        return warnings
    for repo, quota in quotas.items():
        limit = int(quota.get("bytes") or 0)
        used = sizes.get(repo, 0)
        if limit <= 0:
            continue
        percent = used * 100.0 / limit
        label = f"仓库 {repo} 已用 {percent:.0f}% 配额（{vs.human_size(used)} / {vs.human_size(limit)}）"
        if percent >= 95:
            warnings.append({"level": "danger", "message": label})
        elif percent >= 80:
            warnings.append({"level": "warn", "message": label})
    return warnings


def _login_failure_findings(minutes: int = 15, threshold: int = 30) -> tuple[list[dict], dict]:
    """失败认证的统一口径：告警与页面数字都从 login_guard 取。

    为什么不再用 store.failure_count_recent：它按 status>=400 计数，把 SVN 客户端
    未带凭据的 OPTIONS 挑战（生产 3306 条 401 中 3209 条）也算成"失败认证"，正常
    浏览就能触发「疑似暴力破解」。2026-11-27 只修了通知扫描那条路径，概览告警与
    异常报表仍走旧函数，生产当天仍产生 22 条误报——本函数把两条路径并到一处。
    """
    console_rows = store.recent_login_failed(minutes)
    svn_rows = store.recent_svn_failures(minutes)
    findings = login_guard.aggregate(console_rows, svn_rows,
                                     minutes=minutes, threshold=threshold)
    return findings, login_guard.counts(console_rows, svn_rows)


# 剩余空间下限只防临时文件/日志写满。极小的固定值（旧实现写死 20GB）在 20GB 的盘上
# 永远成立，告警变成常驻噪音；仓库副本能否放得下由占用率告警（≥85% 即余量不足 15%）负责。
DISK_FREE_FLOOR_BYTES = 1024 ** 3


def _disk_warnings(disks: list[dict]) -> list[dict]:
    """每块盘一条结论：先看占用率，再看绝对余量是否低于下限。"""
    out = []
    for item in disks or []:
        label = item.get("label") or item.get("drive") or ""
        percent = item.get("percent") or 0
        total = item.get("total") or 0
        free = item.get("free") or 0
        level, message = "", ""
        warn_line = settings_center.get_int("disk_warn_percent")
        danger_line = settings_center.get_int("disk_danger_percent")
        floor_bytes = settings_center.get_int("disk_floor_gb") * 1024 ** 3
        if percent >= danger_line:
            level, message = "danger", f"{label} 占用 {percent}%，请清理回收站/备份"
        elif percent >= warn_line:
            level, message = "warn", f"{label} 占用 {percent}%，建议关注"
        if total and free and free < floor_bytes:
            free_text = item.get("free_text") or f"{free / 1024 ** 3:.1f} GB"
            level, message = "danger", (f"{label} 剩余 {free_text}，不足 "
                                        f"{settings_center.get_int('disk_floor_gb')}GB"
                                        "（临时文件/日志可能写满）")
        if level:
            out.append({"level": level, "message": message})
    return out


def _alert_warnings(metrics: dict) -> list[dict]:
    warnings = []
    warnings.extend(_disk_warnings(metrics.get("disks") or []))
    if (metrics.get("admin_db") or {}).get("bytes", 0) > 500 * 1024 ** 2:
        warnings.append({"level": "warn", "message": "控制台数据库超过 500MB"})
    if (metrics.get("staging") or {}).get("bytes", 0) > 2 * 1024 ** 3:
        warnings.append({"level": "warn", "message": "staging 超过 2GB"})
    for item in metrics.get("staging_stale") or []:
        warnings.append({"level": "warn",
                         "message": f"staging 残留 {item.get('name')}（{item.get('age_hours')}h）"})
    warnings.extend(_quota_warnings())
    try:
        findings, _counts = _login_failure_findings(15, 30)
        for finding in findings:
            warnings.append({"level": "danger",
                             "message": login_guard.message_for(finding, 15)})
        after = store.after_hours_events(24)
        if after["count"] >= 3:
            warnings.append({"level": "warn",
                             "message": f"24 小时内有 {after['count']} 次非工作时间权限变更"})
    except Exception:
        logging.exception("anomaly detection failed")
    return warnings


_WEBHOOK_SIGNATURE = {"value": "", "at": 0.0}


def _fire_webhooks(warnings: list[dict], force: bool = False) -> int:
    """把告警推送到已启用的 webhook（事件类型匹配 level）。"""
    import urllib.request

    if not warnings:
        return 0
    payload = {"source": "vsadmin", "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
               "warnings": [{"level": item.get("level"), "message": item.get("message")}
                            for item in warnings[:20]]}
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    sent = 0
    for hook in store.list_alert_webhooks():
        if not int(hook.get("enabled") or 0):
            continue
        event_type = str(hook.get("event_type") or "warning")
        if event_type != "all":
            wanted = [item for item in warnings if item.get("level") == event_type]
            if not wanted:
                continue
        request_obj = urllib.request.Request(
            hook["url"], data=data, method="POST",
            headers={"Content-Type": "application/json; charset=utf-8",
                     "User-Agent": "vsadmin-webhook/1"})
        try:
            with urllib.request.urlopen(request_obj, timeout=3) as response:
                status = f"HTTP {response.status}"
            store.touch_alert_webhook(hook["id"], status)
            sent += 1
        except Exception as exc:
            store.touch_alert_webhook(hook["id"], "error: " + str(exc)[:160])
    return sent


def _alert_loop() -> None:
    time.sleep(45)
    last_signature = ""
    last_sent = 0.0
    while True:
        try:
            metrics = _capacity_metrics()
            tasks = _tasks_status()
            warnings = _alert_warnings(metrics)
            from datetime import datetime, timezone

            snapshot = {
                "at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
                "warnings": warnings,
                "capacity": {key: {"path": value.get("path"), "size_text": value.get("size_text"),
                                   "bytes": value.get("bytes")}
                             for key, value in metrics.items()
                             if key not in ("disks", "staging_stale")},
                "disks": metrics.get("disks") or [],
                "staging_stale": metrics.get("staging_stale") or [],
                "tasks": tasks,
            }
            try:
                with open(METRICS_PATH, "w", encoding="utf-8") as fh:
                    json.dump(snapshot, fh, ensure_ascii=False, indent=2)
            except OSError:
                logging.exception("write metrics.json failed")
            danger = [item for item in warnings if item["level"] == "danger"]
            signature = json.dumps(danger, sort_keys=True, ensure_ascii=False)
            if danger and (signature != last_signature or time.time() - last_sent > 6 * 3600):
                message = "；".join(item["message"] for item in danger)
                _send_alert("控制台容量告警：" + message[:2000], "danger", 4103, "capacity",
                    dedupe_minutes=360)
                last_signature = signature
                last_sent = time.time()
            try:
                signature = json.dumps(warnings, sort_keys=True, ensure_ascii=False)
                if warnings and (signature != _WEBHOOK_SIGNATURE["value"]
                                 or time.time() - _WEBHOOK_SIGNATURE["at"] > 6 * 3600):
                    if _fire_webhooks(warnings):
                        _WEBHOOK_SIGNATURE["value"] = signature
                        _WEBHOOK_SIGNATURE["at"] = time.time()
            except Exception:
                logging.exception("webhook dispatch failed")
        except Exception:
            logging.exception("alert loop failed")
        time.sleep(600)


def _drill_loop() -> None:
    """Run a restore drill weekly for any enabled policy with drill_enabled."""
    from datetime import datetime, timezone

    time.sleep(120)
    while True:
        try:
            now = time.time()
            for policy in store.list_backup_policies():
                if not policy.get("enabled") or not policy.get("drill_enabled"):
                    continue
                scope = set(_scope_repos(policy))
                recent = [drill for drill in store.list_drills(100)
                          if drill.get("repo") in scope and _days_since(drill.get("created_at") or "") in range(0, 7)]
                if recent:
                    continue
                try:
                    _run_drill("system", policy=policy)
                except Exception:
                    logging.exception("scheduled drill failed")
        except Exception:
            logging.exception("drill scheduler failed")
        time.sleep(6 * 3600)


@app.get("/admin/api/internal/warnings")
def api_internal_warnings():
    """Loopback-only snapshot for deploy/capacity-check.ps1 (token guarded globally)."""
    if request.remote_addr not in ("127.0.0.1", "::1"):
        raise ApiError("仅允许本机访问", 403)
    metrics = _capacity_metrics()
    warnings = _alert_warnings(metrics)
    backups = store.list_backups()
    if backups:
        age_hours = _days_since(backups[0].get("created_at") or "") * 24
        if age_hours > 26:
            warnings.append({"level": "danger",
                             "message": f"最近备份已 {round(age_hours,1)} 小时（要求 ≤26h）"})
        missing = []
        repo_names = vs.list_repo_names()
        latest = {}
        for item in backups:
            latest.setdefault(item.get("repo"), item)
        for repo in repo_names:
            record = latest.get(repo)
            if not record or (_days_since(record.get("created_at") or "") * 24) > 26:
                missing.append(repo)
        if missing:
            warnings.append({"level": "warn",
                             "message": f"{len(missing)} 个仓库超过 26 小时没有成功备份"})
    else:
        warnings.append({"level": "danger", "message": "没有任何备份"})
    return jsonify({"ok": True, "at": store.now(), "warnings": warnings,
                    "metrics": {key: {"path": value.get("path"), "size_text": value.get("size_text"),
                                      "bytes": value.get("bytes")}
                                for key, value in metrics.items()
                                if key not in ("disks", "staging_stale")},
                    "disks": metrics.get("disks") or [],
                    "tasks": _tasks_status()})


def _notify_webhook_path() -> str:
    return os.path.join(config.DATA_DIR, "notify-webhook.txt")


def _notify_webhook_url() -> str:
    try:
        with open(_notify_webhook_path(), "r", encoding="utf-8", errors="replace") as fh:
            return fh.read().strip()
    except OSError:
        return ""


_WEBHOOK_TYPE_HOSTS = (
    ("qyapi.weixin.qq.com", "wecom"),
    ("open.feishu.cn", "feishu"),
    ("hooks.slack.com", "slack"),
)


def _webhook_type(host: str) -> str:
    host = (host or "").lower()
    for suffix, kind in _WEBHOOK_TYPE_HOSTS:
        if host.endswith(suffix):
            return kind
    return "generic"


def _webhook_private_host(host: str) -> bool:
    import ipaddress

    host = (host or "").strip().lower()
    if host in ("localhost", "127.0.0.1", "::1"):
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return host.endswith(".local") or host.endswith(".internal")
    return (address.is_private or address.is_loopback or address.is_link_local
            or address.is_reserved or address.is_unspecified)


def _webhook_state() -> dict:
    url = _notify_webhook_url()
    result = {"configured": bool(url), "host": "", "type": "", "last_test_at": "",
              "last_delivery_ok": None, "last_error": ""}
    if url:
        import urllib.parse

        parsed = urllib.parse.urlparse(url)
        result["host"] = parsed.netloc or "(invalid)"
        result["type"] = _webhook_type(parsed.hostname or "")
    try:
        state = json.loads(store.get_meta("webhook_state", "{}") or "{}")
        result["last_test_at"] = state.get("at", "")
        result["last_delivery_ok"] = state.get("delivered")
        result["last_error"] = state.get("error", "")[:160]
    except ValueError:
        pass
    return result


def _harden_webhook_file(path: str) -> None:
    try:
        subprocess.run(["icacls", path, "/inheritance:r", "/grant:r",
                        "SYSTEM:F", "Administrators:F"], capture_output=True, timeout=20,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except Exception:
        logging.exception("webhook acl failed")


@app.get("/admin/api/system/notify-config")
@require(("superadmin",))
def api_notify_config_get():
    return jsonify({"ok": True, **_webhook_state()})


@app.get("/admin/api/settings")
@require(("admin", "superadmin"))
def api_settings_get():
    """设置中心：阈值/保留（可写）+ 安装路径（只读）。需先二次验证登录密码。"""
    _require_step_up()
    return jsonify({"ok": True, **settings_center.read_all()})


@app.put("/admin/api/settings")
@require(("admin", "superadmin"))
def api_settings_put():
    _require_step_up()
    try:
        data = settings_center.update(body() or {})
    except ValueError as exc:
        raise ApiError(str(exc), 400)
    return jsonify({"ok": True, **data})


def _require_step_up() -> None:
    """系统设置的二次认证：没有有效票据就要求前端先验登录密码。"""
    user = current_user()
    token = request.headers.get(step_up.header_name(), "")
    if step_up.verify(token, user, request.remote_addr or ""):
        return
    raise ApiError("设置需要先验证登录密码（验证后 10 分钟内有效）", 403,
                   code="step_up_required")


@app.get("/admin/api/system/settings-state")
@require(("admin", "superadmin"))
def api_settings_state():
    """设置页只读状态：是否已解锁（供页面决定显示锁定卡片，避免先撞 403 脏控制台）。"""
    user = current_user()
    token = request.headers.get(step_up.header_name(), "")
    return jsonify({"ok": True,
                    "unlocked": step_up.verify(token, user, request.remote_addr or "")})


@app.post("/admin/api/settings/unlock")
@require(("admin", "superadmin"))
def api_settings_unlock():
    """用当前账号的系统登录密码换一张短时票据（口令走 VisualSVN htpasswd）。"""
    data = body() or {}
    password = str(data.get("password") or "")
    user = current_user()
    if not password or not vs.verify_password(user, password):
        store.audit(user, "settings", "unlock-failed", request.remote_addr or "")
        raise ApiError("登录密码不正确", 403)
    ticket = step_up.issue(user, request.remote_addr or "")
    store.audit(user, "settings", "unlock", "ok")
    return jsonify({"ok": True, **ticket})


@app.get("/admin/api/system/quality-llm")
@require(("admin", "superadmin"))
def api_quality_llm_get():
    """质量判定设置：后端/模式/窗口 + 模型与密钥（密钥只回是否已配置）。"""
    _require_step_up()
    data = quality_settings.read_settings()
    return jsonify({"ok": True, **data,
                    "backend_state": _quality_backend_state(
                        (data.get("settings") or {}).get("backend", "rules"))})


@app.put("/admin/api/system/quality-llm")
@require(("admin", "superadmin"))
def api_quality_llm_put():
    """页面保存：写入 <DataDir>/quality-llm.json 并把后端/窗口写进 meta。

    密钥字段省略=保持原值，空串=清除；不接受明文回显。
    """
    _require_step_up()
    try:
        data = quality_settings.update_settings(body() or {})
    except ValueError as exc:
        raise ApiError(str(exc), 400)
    store.audit(current_user(), "quality-settings", "web-update", "saved")
    return jsonify({"ok": True, **data})


_QUALITY_TEST = {"at": 0.0}


@app.post("/admin/api/system/quality-llm/test")
@require(("admin", "superadmin"))
def api_quality_llm_test():
    now = time.time()
    if now - float(_QUALITY_TEST.get("at") or 0) < 30:
        raise ApiError("测试过于频繁，请 30 秒后再试", 429)
    _QUALITY_TEST["at"] = now
    _require_step_up()
    try:
        result = quality_settings.test_connection(body() or {})
    except ValueError as exc:
        raise ApiError(str(exc), 400)
    store.audit(current_user(), "quality-settings", "test",
                "%s status=%s" % (result.get("model", ""), result.get("status")))
    return jsonify({"ok": True, "result": result})


@app.put("/admin/api/system/notify-config")
@require(("superadmin",))
def api_notify_config_put():
    data = body()
    url = str(data.get("webhook") or "").strip()
    if url:
        if len(url) > 500:
            raise ApiError("Webhook 地址不能超过 500 字符")
        import urllib.parse

        parsed = urllib.parse.urlparse(url)
        if parsed.scheme != "https":
            raise ApiError("Webhook 只允许 https:// 地址", 400)
        if not parsed.hostname:
            raise ApiError("Webhook 地址缺少主机名", 400)
        if _webhook_private_host(parsed.hostname) and not bool(data.get("allow_private")):
            raise ApiError("Webhook 不允许指向 localhost/内网/链路本地地址", 400)
        _atomic_text_write(_notify_webhook_path(), url + "\n")
        _harden_webhook_file(_notify_webhook_path())
        store.audit(current_user(), "notify-config", "webhook",
                    "set " + (parsed.hostname or "") + " type=" + _webhook_type(parsed.hostname or ""))
    else:
        try:
            os.remove(_notify_webhook_path())
        except OSError:
            pass
        store.audit(current_user(), "notify-config", "webhook", "cleared")
    return jsonify({"ok": True, **_webhook_state()})


_WEBHOOK_TEST = {"at": 0.0}


@app.post("/admin/api/system/webhook/test")
@require(("superadmin",))
def api_webhook_test():
    now = time.time()
    if now - float(_WEBHOOK_TEST.get("at") or 0) < 60:
        raise ApiError("测试过于频繁，请 1 分钟后再试", 429)
    _WEBHOOK_TEST["at"] = now
    if not _webhook_state()["configured"]:
        raise ApiError("尚未配置 webhook", 409)
    delivered = _send_alert("Webhook 测试告警（可忽略）", "info", 4105, "webhook-test")
    state = {"at": store.now(), "delivered": bool(delivered),
             "error": "" if delivered else "delivery failed"}
    try:
        store.set_meta("webhook_state", json.dumps(state, ensure_ascii=False))
    except Exception:
        pass
    store.audit(current_user(), "webhook-test", "alert",
                "delivered" if delivered else "failed")
    return jsonify({"ok": True, "delivered": bool(delivered),
                    "event_id": 4105, "host": _webhook_state().get("host", "")})


@app.post("/admin/api/system/notify-test")
@require(("superadmin",))
def api_system_notify_test():
    delivered = _send_alert("VisualSVN Admin Console 告警通道测试（忽略即可）", "warn")
    return jsonify({"ok": True, "delivered": delivered,
                    "script": _alert_script()})


def _alert_log() -> list:
    try:
        data = json.loads(store.get_meta(ALERT_LOG_KEY, "[]") or "[]")
    except ValueError:
        return []
    return data if isinstance(data, list) else []


def _save_alert_log(log: list) -> None:
    store.set_meta(ALERT_LOG_KEY, json.dumps(log[-50:], ensure_ascii=False))


def _alerts_unread(log: list) -> int:
    return sum(1 for item in log if not item.get("read"))


@app.post("/admin/api/system/alerts/ack")
@require(("admin", "superadmin"))
def api_alerts_ack():
    """把告警标记为已读（all=true 全部，或指定 ids）。"""
    data = body()
    ids = {str(item) for item in (data.get("ids") or [])}
    ack_all = bool(data.get("all"))
    if not ids and not ack_all:
        raise ApiError("请指定要标记的告警，或传 all=true", 400)
    log = _alert_log()
    changed = 0
    stamp = store.now()
    for item in log:
        if (ack_all or str(item.get("id") or "") in ids) and not item.get("read"):
            item["read"] = True
            item["read_at"] = stamp
            item["read_by"] = current_user()
            changed += 1
    _save_alert_log(log)
    if changed:
        store.audit(current_user(), "alert-ack", f"{changed} alerts",
                    "全部标记已读" if ack_all else "指定标记已读")
    return jsonify({"ok": True, "changed": changed, "unread": _alerts_unread(log)})


@app.post("/admin/api/system/alerts/clear")
@require(("admin", "superadmin"))
def api_alerts_clear():
    """清除告警：mode=read 只清已读，mode=all 清全部（都写审计）。"""
    data = body()
    mode = str(data.get("mode") or "read")
    if mode not in ("read", "all"):
        raise ApiError("mode 只能是 read 或 all", 400)
    log = _alert_log()
    if mode == "all":
        keep = []
    else:
        keep = [item for item in log if not item.get("read")]
    removed = len(log) - len(keep)
    _save_alert_log(keep)
    if removed:
        store.audit(current_user(), "alert-clear", f"{removed} alerts",
                    "清除全部" if mode == "all" else "清除已读")
    return jsonify({"ok": True, "removed": removed, "remaining": len(keep),
                    "unread": _alerts_unread(keep)})


_VERSION_CACHE: dict = {"at": 0.0, "value": None}


def _version_manifest() -> dict:
    import json as _json

    now = time.time()
    cached = _VERSION_CACHE.get("value")
    if cached is not None and now - float(_VERSION_CACHE.get("at") or 0) < 300:
        return cached
    candidates = [
        os.path.join(config.DATA_DIR, "version-manifest.json"),
        os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                     "deploy", "version-manifest.json"),
        os.path.join(r"C:\vsadmin", "deploy", "version-manifest.json"),
    ]
    value = {}
    for path in candidates:
        try:
            with open(path, "r", encoding="utf-8-sig") as fh:
                value = _json.load(fh)
            break
        except (OSError, ValueError):
            continue
    # 清单缺失时不要按 5 分钟缓存：install.ps1 刚写完清单，verify-install 立刻查
    # /api/system 会读到"空清单"并缓存住，页面与门禁看起来仍是没清单。1 分钟后重读。
    _VERSION_CACHE.update({"at": now - (240 if not value else 0), "value": value})
    return value



def _parse_task_backend(arguments: str) -> str:
    """任务参数里的 -Backend 覆盖值；没有或为 config 时返回空串（跟随配置文件）。"""
    match = re.search(r"(?i)(?:^|\s)-{1,2}backend\s+(\w+)", str(arguments or ""))
    if not match:
        return ""
    value = match.group(1).lower()
    return "" if value == "config" else (value if value in ("rules", "classifier", "llm") else "")


def _quality_backend_state(config_backend: str) -> dict:
    """配置后端 vs 任务参数覆盖 → 实际生效值，供页面显示与不一致告警。"""
    arguments = _scheduled_task_arguments("VisualSVN Admin Console Quality Judge")
    task_backend = _parse_task_backend(arguments)
    configured = str(config_backend or "rules").lower()
    effective = task_backend or configured
    return {"configured": configured,
            "task": task_backend,
            "effective": effective,
            "source": "task" if task_backend else "config",
            "mismatch": bool(task_backend and task_backend != configured),
            "task_arguments": arguments[:300]}


@app.get("/admin/api/system")
@require(("admin", "superadmin"))
def api_system():
    disk = shutil_disk(os.path.splitdrive(config.REPOS_ROOT)[0] + "\\")
    role = role_of(current_user())
    scope = _user_scope(current_user(), role)
    allowed = scope.get("readable")
    rows = [r for r in store.repo_stats() if allowed is None or r["name"] in allowed]
    backups = [b for b in store.list_backups() if allowed is None or b.get("repo") in allowed]
    quality_cfg = quality_config.load_quality_config()
    quality_window = _quality_window_start(quality_cfg)
    quality_publish = _quality_publish_from(quality_cfg)
    payload = {
        "ok": True,
        "quality": {
            "backend": quality_cfg.get("backend", "rules"),
            "backend_state": _quality_backend_state(quality_cfg.get("backend", "rules")),
            "llm_model": quality_cfg.get("llm_model", ""),
            "llm_configured": bool(quality_cfg.get("llm_configured")),
            "window_days": int(quality_cfg.get("window_days") or 30),
            "window_start": quality_window,
            "publish_from": quality_publish,
            # 基线日 = 提交卫生功能第一次装到本机的日期（install 时一次落库，重装不刷新）；
            # 页面 metric 直接读它，缺了就会显示 "—"（2026-11-26 用户反馈）。
            "effective_from": store.get_audit_effective_from(
                quality_cfg.get("effective_from") or "2026-11-25"),
            "first_install_at": store.get_meta("quality_first_install_at", ""),
            "last_judged_at": store.quality_last_judged_at(),
            "pending": store.quality_pending_count(quality_window),
            "mode": quality_cfg.get("mode", "auto"),
            "judge_models": list((quality_cfg.get("judge") or {}).get("models") or []),
            "last_run": _quality_last_run(),
        },
        "console": {
            "version": version.VERSION,
            "uptime_seconds": int(time.time() - STARTED_AT),
            "python": sys.version.split()[0],
            "host": request.host,
            "build": _version_manifest(),
        },
        "apache": apache_status(),
        "disk": disk,
        "repos": {
            "count": len(rows),
            "size_text": vs.human_size(sum((r.get("size_bytes") or 0) for r in rows)),
        },
        "index": {
            **indexer.STATUS.as_dict(),
            "last_scan": store.get_meta("index_last_scan", ""),
            "duration": store.get_meta("index_last_duration", ""),
        },
    }
    warnings = []
    percent = (disk or {}).get("percent") or 0
    if percent >= 85:
        warnings.append({"level": "danger", "message": f"磁盘占用已达 {percent}%，请清理回收站/备份"})
    elif percent >= 75:
        warnings.append({"level": "warn", "message": f"磁盘占用 {percent}%，建议关注"})
    age = indexer.STATUS.as_dict().get("age_seconds")
    if age and age > 300:
        warnings.append({"level": "warn", "message": "仓库索引超过 5 分钟未更新，统计可能滞后"})
    try:
        db_dir = config.BACKUP_DB_DIR
        newest = max((os.path.getmtime(os.path.join(db_dir, f)) for f in os.listdir(db_dir)), default=0)
        if not newest or (time.time() - newest) > 90000:
            warnings.append({"level": "warn", "message": "控制台数据库超过 24 小时未备份"})
    except OSError:
        warnings.append({"level": "warn", "message": "尚未配置控制台数据库备份"})
    known_groups = set(groups.group_names())
    existing_map = store.repo_group_map()
    missing_repos = sum(1 for repo in rows
                        if _repo_group_set(repo["name"], existing_map) - known_groups)
    if missing_repos:
        warnings.append({"level": "danger",
                         "message": f"{missing_repos} 个仓库的权限配置引用了不存在的组，这些仓库当前不可访问"})
    backup_policies = store.list_backup_policies()
    failing = [policy for policy in backup_policies
               if policy.get("enabled") and policy.get("last_status") == "error"]
    if failing:
        warnings.append({"level": "danger",
                         "message": f"{len(failing)} 个备份策略最近一次执行失败："
                                    + "、".join(policy.get("name", "") for policy in failing[:3])})
    drills = store.list_drills(5)
    failed_drills = [drill for drill in drills if not drill.get("ok")]
    if failed_drills:
        warnings.append({"level": "warn",
                         "message": f"最近有 {len(failed_drills)} 次备份恢复演练失败"})
    aux_metrics = aux["metrics_raw"] if "aux" in dir() else _capacity_metrics()
    metrics = aux_metrics
    warnings.extend(_disk_warnings(metrics.get("disks") or []))
    db_bytes = (metrics.get("admin_db") or {}).get("bytes") or 0
    if db_bytes > 500 * 1024 ** 2:
        warnings.append({"level": "warn", "message": "控制台数据库超过 500MB，建议归档审计日志"})
    staging_bytes = (metrics.get("staging") or {}).get("bytes") or 0
    if staging_bytes > 2 * 1024 ** 3:
        warnings.append({"level": "warn", "message": "staging 占用超过 2GB，后台将自动清理 6 小时前的文件"})
    recycle_bytes = (metrics.get("recycle") or {}).get("bytes") or 0
    disk_percent = (disk or {}).get("percent") or 0
    if disk_percent and recycle_bytes > (disk.get("total") or 0) * 0.2:
        warnings.append({"level": "warn", "message": "回收站占用超过磁盘可用容量 20%，请清理"})
    stale_staging = metrics.get("staging_stale") or []
    if stale_staging:
        warnings.append({"level": "warn",
                         "message": f"{len(stale_staging)} 个 staging 临时文件超过 6 小时未清理"})
    aux = _system_aux()
    tasks_payload = aux["tasks"]
    # 仓库健康摘要：长期无提交/索引错误/无备份
    stale_repos, error_repos = [], []
    backed_repos = {b.get("repo") for b in backups if b.get("repo")}
    now_ts = time.time()
    for row in rows:
        error_text = str(row.get("error") or "").strip()
        if error_text:
            error_repos.append({"name": row["name"], "error": error_text[:200]})
        changed = str(row.get("last_changed") or "").strip()
        parsed = _parse_when(changed)
        if parsed and now_ts - parsed > 90 * 86400:
            stale_repos.append({"name": row["name"], "last_changed": changed,
                                "days": int((now_ts - parsed) / 86400)})
    stale_repos.sort(key=lambda item: item["days"], reverse=True)
    unbacked = [row["name"] for row in rows if row["name"] not in backed_repos]
    # 策略覆盖与"覆盖但备份过期"共用 _backup_coverage，和门禁同一口径。
    coverage = _backup_coverage(rows, backups)
    covered = coverage["covered"]
    visible_names = {row["name"] for row in rows}
    uncovered = [row["name"] for row in rows if row["name"] not in covered]
    stale_backup = coverage["stale"]
    payload["repo_health"] = {
        "total": len(rows),
        "backed": len(rows) - len(unbacked),
        "stale_count": len(stale_repos),
        "stale": stale_repos[:10],
        "error_count": len(error_repos),
        "errors": error_repos[:10],
        "unbacked_count": len(unbacked),
        "unbacked": unbacked[:10],
        "policies": coverage["policies"],
        "covered": len(visible_names & covered),
        "uncovered_count": len(uncovered),
        "uncovered": uncovered[:10],
        "stale_backup_count": len(stale_backup),
        "stale_backup": stale_backup[:10],
    }
    payload["warnings"] = warnings
    payload["tasks"] = tasks_payload
    payload["gates"] = aux["gates"]
    payload["capacity"] = aux["capacity"]
    alert_log = _alert_log()
    payload["alerts"] = alert_log[-20:]
    payload["alerts_unread"] = _alerts_unread(alert_log)
    payload["notify"] = _webhook_state()
    try:
        cached = _AUDIT_CHAIN_CACHE.get("value")
        if not cached or time.time() - float(_AUDIT_CHAIN_CACHE.get("at") or 0) > 60:
            cached = store.verify_audit_chain()
            _AUDIT_CHAIN_CACHE.update({"at": time.time(), "value": cached})
        payload["audit_chain"] = cached
    except Exception:
        payload["audit_chain"] = {"ok": False, "error": "verify failed"}
    try:
        payload["metrics_at"] = time.strftime(
            "%Y-%m-%dT%H:%M:%S", time.localtime(os.path.getmtime(METRICS_PATH)))
    except OSError:
        payload["metrics_at"] = ""

    try:
        report_dir = os.path.join(config.DATA_DIR, "reports")
        reports = sorted(name for name in os.listdir(report_dir) if name.endswith(".csv"))
        payload["reports"] = {"latest": reports[-1] if reports else "",
                              "path": os.path.join(report_dir, reports[-1]) if reports else ""}
    except OSError:
        payload["reports"] = {"latest": "", "path": ""}

    if role == "superadmin":
        payload["backups"] = {"count": len(backups), "latest": backups[0] if backups else None,
                              "integrity": {key: value for key, value in _backup_integrity().items()
                                            if key != "by_backup"},
                              "policies": [{"id": policy["id"], "name": policy.get("name"),
                                            "enabled": policy.get("enabled"),
                                            "schedule": policy.get("schedule"),
                                            "last_run": policy.get("last_run"),
                                            "last_status": policy.get("last_status"),
                                            "keep_count": policy.get("keep_count"),
                                            "keep_days": policy.get("keep_days"),
                                            "target_dir": policy.get("target_dir")}
                                           for policy in backup_policies],
                              "drills": drills[:5]}
        payload["paths"] = {
            "repos": config.REPOS_ROOT,
            "data": config.DATA_DIR,
            "backups": config.BACKUP_DIR,
            "recycle": config.RECYCLE_DIR,
            "templates": "; ".join(config.TEMPLATE_DIRS),
        }
    else:
        payload["backups"] = {"count": len(backups)}
    return jsonify(payload)


def shutil_disk(root: str) -> dict:
    try:
        import shutil

        usage = shutil.disk_usage(root)
        return {
            "total": usage.total,
            "free": usage.free,
            "used": usage.total - usage.free,
            "total_text": vs.human_size(usage.total),
            "free_text": vs.human_size(usage.free),
            "used_text": vs.human_size(usage.total - usage.free),
            "percent": round((usage.total - usage.free) / usage.total * 100, 1) if usage.total else 0,
        }
    except Exception:
        return {}


def apache_status() -> dict:
    try:
        proc = vs._run(["sc.exe", "query", "VisualSVNServer"])
        text = (proc.stdout or "").upper()
        running = "RUNNING" in text
        return {"name": "VisualSVNServer", "running": running, "state": "RUNNING" if running else "STOPPED"}
    except Exception as exc:
        return {"name": "VisualSVNServer", "running": False, "state": f"unknown ({exc})"}


# ------------------------------------------------------- backup policies ----
SCHEDULE_DAYS = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}


def _parse_schedule(text: str) -> tuple[str, int, int, int | None]:
    parts = str(text or "daily 02:00").strip().lower().split()
    weekday = None
    if parts and parts[0] == "weekly":
        if len(parts) >= 3:
            weekday = SCHEDULE_DAYS.get(parts[1][:3])
            clock = parts[2]
        else:
            clock = "03:00"
        if weekday is None:
            weekday = 0
    else:
        clock = parts[1] if len(parts) >= 2 else "02:00"
    try:
        hour, minute = (int(part) for part in clock.split(":")[:2])
    except Exception:
        hour, minute = 2, 0
    if not (0 <= hour < 24 and 0 <= minute < 60):
        hour, minute = 2, 0
    return ("weekly" if weekday is not None else "daily"), hour, minute, weekday


def _next_backup_ts(schedule: str, after_ts: float) -> float:
    from datetime import datetime, timedelta

    _kind, hour, minute, weekday = _parse_schedule(schedule)
    moment = datetime.fromtimestamp(after_ts).astimezone()
    target = moment.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if weekday is not None:
        target += timedelta(days=(weekday - moment.weekday()) % 7)
        if target <= moment:
            target += timedelta(days=7)
    elif target <= moment:
        target += timedelta(days=1)
    return target.timestamp()


def _policy_due(policy: dict) -> bool:
    last = (_parse_when(policy.get("last_run") or "")
            or _parse_when(policy.get("created_at") or "") or time.time())
    return _next_backup_ts(policy.get("schedule") or "daily 02:00", last) <= time.time()


def _scope_repos(policy: dict) -> list[str]:
    scope = policy.get("scope") or {}
    names = set(vs.list_repo_names())
    if scope.get("all"):
        return sorted(names)
    selected: set[str] = set()
    explicit = store.repo_group_map()
    wanted_groups = {str(group).lower() for group in (scope.get("groups") or [])}
    if wanted_groups:
        for name in names:
            if _repo_group_set(name, explicit) & wanted_groups:
                selected.add(name)
    for name in scope.get("repos") or []:
        if name in names:
            selected.add(name)
    return sorted(selected)


def _run_backup_policy(policy: dict, actor: str) -> dict:
    summary = {"policy": policy["id"], "name": policy.get("name", ""), "repos": 0,
               "created": 0, "failed": 0, "errors": [], "target_dir": policy.get("target_dir", "")}
    repos = _scope_repos(policy)
    summary["repos"] = len(repos)
    for repo in repos:
        for kind in (policy.get("kinds") or ["hotcopy"]):
            try:
                record = repo_ops.create_backup(repo, kind, target_dir=policy.get("target_dir") or "",
                                                policy_id=policy["id"])
                record["policy_id"] = policy["id"]
                store.add_backup(record, actor or policy.get("name", ""))
                store.prune_repo_backups(repo, keep=int(policy.get("keep_count") or settings_center.get_int("backup_keep_count")),
                                         keep_days=int(policy.get("keep_days") or 0),
                                         kind=kind)
                store.audit(actor, "backup", repo, f"policy={policy['id']} {kind} {record['id']}")
                summary["created"] += 1
            except Exception as exc:
                summary["failed"] += 1
                summary["errors"].append({"repo": repo, "kind": kind, "error": str(exc)[:160]})
                logging.exception("policy backup failed: %s %s", repo, kind)
    status = "ok" if not summary["failed"] else ("warn" if summary["created"] else "error")
    store.update_backup_policy(policy["id"], last_run=store.now(), last_status=status,
                               last_error=(summary["errors"][0]["error"] if summary["errors"] else ""),
                               fail_count=(int(policy.get("fail_count") or 0) + 1
                                           if summary["failed"] else 0))
    store.audit(actor, "backup-policy", policy["id"],
                json.dumps(summary, ensure_ascii=False)[:2000], status if status == "ok" else "warn")
    if summary["failed"]:
        _send_alert(f"备份策略 {policy.get('name')} 失败：{summary['errors'][0]['error'] if summary['errors'] else ''}",
                    "danger", 4100, f"policy:{policy['id']}")
        for admin in store.list_admins():
            if admin["role"] == "superadmin":
                store.add_notice(admin["username"], "backup-failed",
                                 f"备份策略 {policy.get('name')} 有 {summary['failed']} 项失败",
                                 summary["errors"][0]["error"] if summary["errors"] else "", "/admin/#/backups")
    return summary


def _scheduler_loop() -> None:
    time.sleep(20)
    last_trash = 0.0
    while True:
        try:
            for policy in store.list_backup_policies():
                if not policy.get("enabled") or not _policy_due(policy):
                    continue
                _run_backup_policy(policy, "system")
            if time.time() - last_trash > 3600:
                store.prune_backup_trash(7)
                _cleanup_staging(6)
                last_trash = time.time()
        except Exception:
            logging.exception("backup policy scheduler failed")
        time.sleep(60)


def _force_rmtree(path: str) -> None:
    """Delete a directory even when hotcopy produced read-only files (WinError 5)."""
    import shutil
    import stat

    def onerror(func, target, _exc_info):
        try:
            os.chmod(target, stat.S_IWRITE)
            func(target)
        except Exception:
            pass

    shutil.rmtree(path, onerror=onerror, ignore_errors=True)
    if os.path.isdir(path):
        subprocess.run(["cmd", "/c", "rmdir", "/s", "/q", path],
                       capture_output=True,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def _tree_count(path: str) -> int:
    proc = vs._run_svnlook(["tree", "--full-paths", path], timeout=120)
    return len([line for line in (proc.stdout or "").splitlines() if line.strip()])


def _restore_for_drill(record: dict, target_name: str) -> str:
    # keep drill repositories outside REPOS_ROOT so the indexer never registers
    # a temporary repository as a real one
    os.makedirs(config.STAGING_DIR, exist_ok=True)
    target = os.path.join(config.STAGING_DIR, target_name)
    import shutil as _shutil

    _shutil.rmtree(target, ignore_errors=True)
    if record.get("kind") == "hotcopy":
        proc = vs._run([config.SVNADMIN, "hotcopy", record["path"], target], timeout=1800)
        if proc.returncode != 0:
            raise vs.VsError(proc.stderr.strip() or "hotcopy 失败")
        vs._run([config.SVNADMIN, "setuuid", target])
        return target
    dump_file = next((os.path.join(record["path"], name) for name in os.listdir(record["path"])
                      if name.endswith(".dump")), "")
    if not dump_file:
        raise vs.VsError("备份中找不到 dump 文件")
    vs._run([config.SVNADMIN, "create", target])
    with open(dump_file, "rb") as fh:
        proc = subprocess.run([config.SVNADMIN, "load", target], stdin=fh, capture_output=True,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if proc.returncode != 0:
        raise vs.VsError(vs._decode(proc.stderr or b"") or "load 失败")
    vs._run([config.SVNADMIN, "setuuid", target])
    return target


def _run_drill(actor: str, policy: dict | None = None, repo: str = "") -> dict:
    import shutil
    import uuid as _uuid

    candidates = [item for item in store.list_backups() if item.get("available")]
    if policy is not None:
        scope = set(_scope_repos(policy))
        candidates = [item for item in candidates if item.get("repo") in scope]
    if repo:
        candidates = [item for item in candidates if item.get("repo") == repo]
    if not candidates:
        raise ApiError("没有可演练的备份（请先执行备份策略）", 409)
    import random

    record = random.choice(candidates)
    target_name = f"{record['repo']}-drill-{_uuid.uuid4().hex[:6]}"
    temp_repo = ""
    result = {"id": _uuid.uuid4().hex[:12], "repo": record["repo"], "backup_id": record["id"],
              "ok": False, "error": "", "files": 0, "source_revision": 0,
              "restored_revision": 0, "seconds": 0, "created_by": actor}
    started = time.time()
    try:
        source_revision = int((store.repo_stat(record["repo"]) or {}).get("revision") or 0)
        source_files = _tree_count(vs.repo_path(record["repo"]))
        temp_repo = _restore_for_drill(record, target_name)
        verify = vs._run([config.SVNADMIN, "verify", "--quiet", temp_repo], timeout=900)
        if verify.returncode != 0:
            raise vs.VsError("verify 失败：" + (vs._decode(verify.stderr or b"")[:120]))
        restored_revision = int(vs.youngest_revision(path=temp_repo) or 0)
        restored_files = _tree_count(temp_repo)
        result.update({"source_revision": source_revision, "restored_revision": restored_revision,
                       "files": restored_files,
                       "ok": source_revision == restored_revision and source_files == restored_files})
        if not result["ok"]:
            result["error"] = f"rev {source_revision}/{restored_revision} files {source_files}/{restored_files}"
    except Exception as exc:
        result["error"] = str(exc)[:200]
    finally:
        result["seconds"] = round(time.time() - started, 2)
        if temp_repo:
            _force_rmtree(temp_repo)
    store.add_drill(result)
    store.audit(actor, "backup-drill", record["repo"],
                f"backup={record['id']} ok={result['ok']} {result['seconds']}s "
                f"rev={result['restored_revision']} files={result['files']} {result['error']}",
                "ok" if result["ok"] else "error")
    if not result["ok"]:
        _send_alert(f"备份演练失败 {record['repo']}：{result['error']}",
                    "danger", 4102, f"drill:{record['repo']}")
        for admin in store.list_admins():
            if admin["role"] == "superadmin":
                store.add_notice(admin["username"], "backup-drill-failed",
                                 f"备份演练失败：{record['repo']}", result["error"][:300], "/admin/#/backups")
    return result


@app.get("/admin/api/backup-policies")
@require(("superadmin",))
def api_backup_policies():
    return jsonify({"ok": True, "items": store.list_backup_policies()})


def _policy_body(data: dict) -> dict:
    name = str(data.get("name") or "").strip()[:80]
    if not name:
        raise ApiError("请填写策略名称")
    schedule = str(data.get("schedule") or "daily 02:00").strip()
    _kind, hour, minute, _weekday = _parse_schedule(schedule)
    kinds = [kind for kind in (data.get("kinds") or ["hotcopy"])
             if kind in ("hotcopy", "dump")]
    if not kinds:
        raise ApiError("至少选择一种备份类型")
    keep_count = max(1, min(int(data.get("keep_count") or 10), 200))
    keep_days = max(0, min(int(data.get("keep_days") or 30), 3650))
    target_dir = str(data.get("target_dir") or "").strip()
    if target_dir:
        if not os.path.isabs(target_dir):
            raise ApiError("目标目录必须是绝对路径（如 D:\\svn-backup 或 UNC 路径）")
        if os.path.realpath(target_dir).startswith(os.path.realpath(vs.repo_path("__none__"))):
            raise ApiError("目标目录不能位于仓库根目录内")
    scope = data.get("scope") if isinstance(data.get("scope"), dict) else {}
    return {
        "name": name, "schedule": f"{'weekly ' if _weekday is not None else 'daily '}{hour:02d}:{minute:02d}",
        "kinds": kinds, "keep_count": keep_count, "keep_days": keep_days,
        "target_dir": target_dir,
        "scope": {"all": bool(scope.get("all")),
                  "groups": [str(item) for item in scope.get("groups") or []],
                  "repos": [str(item) for item in scope.get("repos") or []]},
        "drill_enabled": bool(data.get("drill_enabled")),
        "enabled": bool(data.get("enabled", True)),
    }


@app.post("/admin/api/backup-policies")
@require(("superadmin",))
def api_backup_policy_create():
    import uuid as _uuid

    body_fields = _policy_body(body())
    record = store.create_backup_policy({**body_fields, "id": _uuid.uuid4().hex[:12],
                                         "created_by": current_user()})
    store.audit(current_user(), "backup-policy", record["id"], "create " + record["name"])
    return jsonify({"ok": True, "item": record})


@app.put("/admin/api/backup-policies/<pid>")
@require(("superadmin",))
def api_backup_policy_update(pid: str):
    if not store.get_backup_policy(pid):
        raise ApiError("策略不存在", 404)
    fields = _policy_body(body())
    store.update_backup_policy(pid, **fields)
    store.audit(current_user(), "backup-policy", pid, "update")
    return jsonify({"ok": True, "item": store.get_backup_policy(pid)})


@app.delete("/admin/api/backup-policies/<pid>")
@require(("superadmin",))
def api_backup_policy_delete(pid: str):
    store.delete_backup_policy(pid)
    store.audit(current_user(), "backup-policy", pid, "delete")
    return jsonify({"ok": True})


@app.post("/admin/api/backup-policies/<pid>/run")
@require(("superadmin",))
def api_backup_policy_run(pid: str):
    policy = store.get_backup_policy(pid)
    if not policy:
        raise ApiError("策略不存在", 404)
    actor = current_user()

    def work(job: "jobs.Job") -> dict:
        job.message = "正在执行备份策略"
        return _run_backup_policy(policy, actor)

    job = jobs.JOBS.run("backup-policy", pid, work, owner=actor)
    return jsonify({"ok": True, "job": job.as_dict()})


@app.post("/admin/api/backup-policies/<pid>/drill")
@require(("superadmin",))
def api_backup_policy_drill(pid: str):
    policy = store.get_backup_policy(pid)
    if not policy:
        raise ApiError("策略不存在", 404)
    actor = current_user()

    def work(job: "jobs.Job") -> dict:
        job.message = "正在恢复演练"
        return _run_drill(actor, policy=policy)

    job = jobs.JOBS.run("backup-drill", pid, work, owner=actor)
    return jsonify({"ok": True, "job": job.as_dict()})


@app.post("/admin/api/backups/drill")
@require(("superadmin",))
def api_backup_drill():
    data = body()
    repo = str(data.get("repo") or "").strip()
    actor = current_user()

    def work(job: "jobs.Job") -> dict:
        job.message = "正在恢复演练"
        return _run_drill(actor, repo=repo)

    job = jobs.JOBS.run("backup-drill", repo or "sample", work, owner=actor)
    return jsonify({"ok": True, "job": job.as_dict()})


@app.get("/admin/api/backup-drills")
@require(("superadmin",))
def api_backup_drills():
    return jsonify({"ok": True, "items": store.list_drills(100)})


# -------------------------------------------------------- asset reports ----
ZOMBIE_DAYS = 180
LONG_RW_DAYS = 90
EXPIRING_DAYS = 30


def _days_since(iso_text: str) -> int:
    moment = _parse_when(iso_text or "")
    return int((time.time() - moment) / 86400) if moment else -1


def _compute_asset_report(visible: set[str] | None, group_filter: set[str] | None) -> dict:
    stats = {row["name"]: row for row in store.repo_stats()}
    names = sorted(name for name in stats if visible is None or name in visible)
    meta = store.get_repo_meta()
    explicit = store.repo_group_map()
    repo_groups = {name: _repo_group_set(name, explicit) for name in names}
    groups_all = groups.list_groups()
    known = {group["name"].lower() for group in groups_all}
    group_names = group_filter if group_filter is not None else known

    # permission risk sources
    pending = store.list_access_requests(state="pending", limit=None)
    approved = store.list_access_requests(state="approved", limit=None)
    long_rw = []
    for row in approved:
        if row.get("access") != "rw" or row["repo"] not in names:
            continue
        days = _days_since(row.get("applied_at") or row.get("created_at") or "")
        if days >= LONG_RW_DAYS:
            long_rw.append({"account": row["requester"], "repo": row["repo"],
                            "path": row.get("path") or "/", "days": days,
                            "expires_at": row.get("expires_at") or ""})
    expiring = []
    for row in approved:
        when = _parse_when(row.get("expires_at") or "")
        if not when or row["repo"] not in names:
            continue
        days = int((when - time.time()) / 86400)
        if 0 <= days <= EXPIRING_DAYS:
            expiring.append({"account": row["requester"], "repo": row["repo"],
                             "path": row.get("path") or "/", "days": days})

    zombies, missing, empty_groups = [], [], []
    for name in names:
        stat = stats.get(name) or {}
        changed_days = _days_since(stat.get("last_changed") or "")
        if (stat.get("revision") or 0) == 0:
            continue
        if changed_days >= ZOMBIE_DAYS or changed_days < 0:
            zombies.append({"repo": name, "days": changed_days if changed_days >= 0 else "未知",
                            "last_changed": stat.get("last_changed") or ""})
        refs = _authz_missing_groups(name)
        if refs:
            missing.append({"repo": name, "groups": refs})
    for group in groups_all:
        if group["name"].lower() not in group_names:
            continue
        if not group.get("members"):
            empty_groups.append(group["name"])

    rows = []
    for group in groups_all:
        name = group["name"]
        if name.lower() not in group_names:
            continue
        own = [repo for repo in names if name.lower() in {g.lower() for g in repo_groups[repo]}]
        size_bytes = sum((stats[repo].get("size_bytes") or 0) for repo in own)
        rows.append({
            "group": name,
            "display_name": group.get("display_name") or "",
            "members": len(group.get("members") or []),
            "repos": len(own),
            "size_bytes": size_bytes,
            "size_text": vs.human_size(size_bytes),
            "zombie": len([repo for repo in own if any(z["repo"] == repo for z in zombies)]),
            "long_rw": len([item for item in long_rw if item["repo"] in own]),
            "empty_group": not group.get("members"),
            "missing_groups": len({ref for item in missing if item["repo"] in own
                                   for ref in item["groups"]}),
            "pending": len([row for row in pending if row["repo"] in own]),
            "expiring": len([item for item in expiring if item["repo"] in own]),
        })
    ungrouped = [repo for repo in names if not repo_groups[repo]]
    if visible is None and ungrouped:
        size_bytes = sum((stats[repo].get("size_bytes") or 0) for repo in ungrouped)
        rows.append({"group": "(未分组)", "display_name": "", "members": 0,
                     "repos": len(ungrouped), "size_bytes": size_bytes,
                     "size_text": vs.human_size(size_bytes),
                     "zombie": len([repo for repo in ungrouped if any(z["repo"] == repo for z in zombies)]),
                     "long_rw": len([item for item in long_rw if item["repo"] in ungrouped]),
                     "empty_group": False, "missing_groups": 0,
                     "pending": len([row for row in pending if row["repo"] in ungrouped]),
                     "expiring": len([item for item in expiring if item["repo"] in ungrouped])})
    referenced = {group for values in repo_groups.values() for group in values}
    orphan_groups = sorted(group["name"] for group in groups_all
                           if group["name"].lower() not in referenced
                           and (group_filter is None or group["name"].lower() in group_names))
    summary = {
        "groups": len(rows),
        "repos": len(names),
        "size_bytes": sum((stats[name].get("size_bytes") or 0) for name in names),
        "zombie": len(zombies),
        "long_rw": len(long_rw),
        "missing_groups": len(missing),
        "empty_groups": len(empty_groups),
        "orphan_groups": len(orphan_groups),
        "pending": len([row for row in pending if row["repo"] in names]),
        "expiring": len(expiring),
    }
    summary["size_text"] = vs.human_size(summary["size_bytes"])
    return {"summary": summary, "groups": rows, "zombie_repos": zombies,
            "long_rw": long_rw[:200], "missing_group_repos": missing,
            "empty_groups": empty_groups, "orphan_groups": orphan_groups,
            "expiring": expiring[:200], "generated_at": store.now(),
            "thresholds": {"zombie_days": ZOMBIE_DAYS, "long_rw_days": LONG_RW_DAYS,
                           "expiring_days": EXPIRING_DAYS}}


def _report_scope() -> tuple[set[str] | None, set[str] | None]:
    role = role_of(current_user())
    scope = _user_scope(current_user(), role)
    visible = scope.get("readable")
    if role == "superadmin":
        return None, None
    return visible, {name.lower() for name in _admin_groups(current_user())}


@app.get("/admin/api/settings/reminders")
@require(("superadmin",))
def api_reminder_settings_get():
    return jsonify({"ok": True, "settings": _reminder_settings()})


@app.put("/admin/api/settings/reminders")
@require(("superadmin",))
def api_reminder_settings_put():
    data = body()
    settings = _reminder_settings()
    if "window" in data:
        try:
            window = int(data.get("window"))
        except (TypeError, ValueError):
            raise ApiError("提醒窗口必须是 1-180 的整数", 400)
        if window < 1 or window > 180:
            raise ApiError("提醒窗口必须是 1-180 的整数", 400)
        settings["window"] = window
    if "t7" in data:
        settings["t7"] = bool(data.get("t7"))
    if "t1" in data:
        settings["t1"] = bool(data.get("t1"))
    store.set_meta(REMINDER_KEY, json.dumps(settings, ensure_ascii=False))
    store.audit(current_user(), "reminder-settings", "expiring",
                json.dumps(settings, ensure_ascii=False))
    return jsonify({"ok": True, "settings": settings})


@app.get("/admin/api/webhooks")
@require(("superadmin",))
def api_webhooks_list():
    return jsonify({"ok": True, "items": store.list_alert_webhooks()})


@app.post("/admin/api/webhooks")
@require(("superadmin",))
def api_webhooks_create():
    data = body()
    name = str(data.get("name") or "").strip()[:60]
    url = str(data.get("url") or "").strip()
    event_type = str(data.get("event_type") or "warning").strip()
    if not name:
        raise ApiError("请填写 Webhook 名称", 400)
    if not (url.startswith("http://") or url.startswith("https://")):
        raise ApiError("URL 必须以 http:// 或 https:// 开头", 400)
    if event_type not in ("warning", "danger", "all"):
        raise ApiError("事件类型只能是 warning/danger/all", 400)
    webhook_id = uuid.uuid4().hex[:12]
    store.add_alert_webhook(webhook_id, name, url, event_type, current_user())
    store.audit(current_user(), "webhook", webhook_id, "created " + url[:160])
    return jsonify({"ok": True, "id": webhook_id})


@app.delete("/admin/api/webhooks/<webhook_id>")
@require(("superadmin",))
def api_webhooks_delete(webhook_id: str):
    if not store.delete_alert_webhook(webhook_id):
        raise ApiError("Webhook 不存在", 404)
    store.audit(current_user(), "webhook", webhook_id, "deleted")
    return jsonify({"ok": True})


@app.get("/admin/api/tokens")
@require(("superadmin",))
def api_tokens_list():
    return jsonify({"ok": True, "items": store.list_api_tokens()})


@app.post("/admin/api/tokens")
@require(("superadmin",))
def api_tokens_create():
    data = body()
    name = str(data.get("name") or "").strip()[:60]
    if not name:
        raise ApiError("请填写 token 名称", 400)
    raw = "vsa_" + uuid.uuid4().hex + uuid.uuid4().hex[:8]
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    token_id = uuid.uuid4().hex[:12]
    store.create_api_token(token_id, name, digest, raw[:12], current_user(), current_user())
    store.audit(current_user(), "api-token", token_id, "created name=" + name)
    return jsonify({"ok": True, "id": token_id, "name": name,
                    "token": raw, "prefix": raw[:12]})


@app.delete("/admin/api/tokens/<token_id>")
@require(("superadmin",))
def api_tokens_revoke(token_id: str):
    if not store.revoke_api_token(token_id):
        raise ApiError("token 不存在或已撤销", 404)
    store.audit(current_user(), "api-token", token_id, "revoked")
    return jsonify({"ok": True})


@app.get("/admin/api/reports/audit-schedule")
@require(("superadmin",))
def api_audit_schedule_get():
    settings = _audit_schedule()
    folder = os.path.join(config.DATA_DIR, "reports")
    latest = ""
    try:
        files = sorted(name for name in os.listdir(folder)
                       if name.startswith("audit-report-"))
        latest = files[-1] if files else ""
    except OSError:
        latest = ""
    return jsonify({"ok": True, "settings": settings, "latest_file": latest})


@app.put("/admin/api/reports/audit-schedule")
@require(("superadmin",))
def api_audit_schedule_put():
    data = body()
    settings = _audit_schedule()
    if "enabled" in data:
        settings["enabled"] = bool(data.get("enabled"))
    if "hour" in data:
        try:
            hour = int(data.get("hour"))
        except (TypeError, ValueError):
            raise ApiError("hour 必须是 0-23 的整数", 400)
        if hour < 0 or hour > 23:
            raise ApiError("hour 必须是 0-23 的整数", 400)
        settings["hour"] = hour
    if "days" in data:
        try:
            days = int(data.get("days"))
        except (TypeError, ValueError):
            raise ApiError("days 必须是 1-365 的整数", 400)
        if days < 1 or days > 365:
            raise ApiError("days 必须是 1-365 的整数", 400)
        settings["days"] = days
    store.set_meta(AUDIT_SCHEDULE_KEY, json.dumps(settings, ensure_ascii=False))
    store.audit(current_user(), "report-schedule", "audit", json.dumps(settings, ensure_ascii=False))
    return jsonify({"ok": True, "settings": settings})


@app.post("/admin/api/reports/audit-schedule/run-now")
@require(("superadmin",))
def api_audit_schedule_run():
    result = _run_audit_report_once("manual")
    return jsonify({"ok": True, **result})


@app.get("/admin/api/reports/permission-risks")
@require(("admin", "superadmin"))
def api_permission_risks():
    user = current_user()
    role = role_of(user)
    allowed = None if role == "superadmin" else (_user_scope(user, role).get("writable") or set())
    active = set(vs.list_users())
    disabled_with_perms = []
    total_rules = 0
    for record in store.list_archived()[:1000]:
        username = str(record.get("username") or "")
        if not username or username in active:
            continue
        rules = [rule for rule in _direct_authz_rules(username, None)
                 if allowed is None or rule.get("repo") in allowed]
        memberships = _group_memberships(username)
        if not rules and not memberships:
            continue
        total_rules += len(rules)
        disabled_with_perms.append({
            "user": username, "state": record.get("state") or "",
            "rules": len(rules), "groups": memberships,
            "repos": sorted({rule.get("repo") for rule in rules}),
        })
    # 失效组成员：组成员既不在 htpasswd，也没有停用存档
    known = active | {str(item.get("username")) for item in store.list_archived()[:2000]}
    orphan_members = []
    for group in _groups_module_list():
        for member in group.get("members") or []:
            if member not in known:
                orphan_members.append({"group": group.get("name"), "member": member})
    disabled_with_perms.sort(key=lambda item: (-item["rules"], item["user"]))
    return jsonify({"ok": True,
                    "disabled_with_perms": disabled_with_perms,
                    "disabled_rule_count": total_rules,
                    "orphan_members": orphan_members[:50],
                    "orphan_count": len(orphan_members),
                    "counts": {"disabled_accounts": len(disabled_with_perms),
                               "rules": total_rules,
                               "orphans": len(orphan_members)}})


def _groups_module_list() -> list[dict]:
    try:
        return list(groups.list_groups())
    except Exception:
        return []


@app.get("/admin/api/reports/anomalies")
@require(("admin", "superadmin"))
def api_anomalies():
    findings, counts = _login_failure_findings(15, 30)
    after = store.after_hours_events(24)
    warnings = [{"level": "danger", "message": login_guard.message_for(finding, 15)}
                for finding in findings]
    if after["count"] >= 3:
        warnings.append({"level": "warn",
                         "message": f"24 小时内有 {after['count']} 次非工作时间权限变更"})
    return jsonify({"ok": True,
                    "fail_15m": counts["total"],
                    "fail_raw_15m": store.failure_count_recent(15),
                    "fail_excluded_options_15m": counts["excluded_options"],
                    "fail_threshold": 30,
                    "findings": findings,
                    "after_hours": after,
                    "warnings": warnings})


@app.get("/admin/api/reports/usage/export")
@require(("superadmin",))
def api_usage_export():
    import csv
    import io as _io

    try:
        days = int(request.args.get("days") or 30)
    except ValueError:
        days = 30
    report = store.usage_report(days)
    buf = _io.StringIO()
    buf.write("\ufeff")  # Excel 中文兼容
    writer = csv.writer(buf)
    writer.writerow(["类型", "名称", "数值"])
    writer.writerow(["提交总数", "合计", report.get("commit_total", 0)])
    writer.writerow(["SVN 访问", "合计", report.get("access_total", 0)])
    writer.writerow(["活跃账户", "合计", report.get("access_users", 0)])
    writer.writerow(["失败认证", "合计", report.get("fail_total", 0)])
    for item in report.get("top_repos") or []:
        writer.writerow(["活跃仓库", item.get("repo"), item.get("commits")])
    for item in report.get("top_authors") or []:
        writer.writerow(["活跃作者", item.get("author"), item.get("commits")])
    for item in report.get("fail_series") or []:
        writer.writerow(["失败认证日期", item.get("day"), item.get("fails")])
    response = app.response_class(buf.getvalue(), mimetype="text/csv; charset=utf-8")
    response.headers["Content-Disposition"] = \
        f"attachment; filename=usage-report-{report.get('days', days)}d.csv"
    return response


@app.get("/admin/api/reports/usage")
@require(("superadmin",))
def api_usage_report():
    try:
        days = int(request.args.get("days") or 30)
    except ValueError:
        days = 30
    return jsonify({"ok": True, "report": store.usage_report(days)})


@app.get("/admin/api/reports/assets")
@require(("admin", "superadmin"))
def api_asset_report():
    visible, group_filter = _report_scope()
    return jsonify({"ok": True, "report": _compute_asset_report(visible, group_filter)})


@app.get("/admin/api/reports/assets/export")
@require(("admin", "superadmin"))
def api_asset_report_export():
    visible, group_filter = _report_scope()
    report = _compute_asset_report(visible, group_filter)

    def safe(value) -> str:
        text = str(value if value is not None else "")
        return "'" + text if text[:1] in ("=", "+", "-", "@") else text

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["资产与权限健康报表", report["generated_at"]])
    writer.writerow(["范围", "组数", "仓库数", "总体积", "僵尸库", "长期 rw", "缺组仓库",
                     "空组", "孤儿组", "待审批", "即将到期"])
    summary = report["summary"]
    writer.writerow(["全部" if visible is None else "我的范围", summary["groups"], summary["repos"],
                     summary["size_text"], summary["zombie"], summary["long_rw"],
                     summary["missing_groups"], summary["empty_groups"], summary["orphan_groups"],
                     summary["pending"], summary["expiring"]])
    writer.writerow([])
    writer.writerow(["组", "仓库数", "体积", "成员", "僵尸库", "长期 rw", "空组", "缺组",
                     "待审批", "即将到期"])
    for row in report["groups"]:
        writer.writerow([safe(row["group"]), row["repos"], row["size_text"], row["members"],
                         row["zombie"], row["long_rw"], "是" if row["empty_group"] else "",
                         row["missing_groups"], row["pending"], row["expiring"]])
    if report["zombie_repos"]:
        writer.writerow([])
        writer.writerow(["僵尸库", "最后提交", "距今天数"])
        for item in report["zombie_repos"]:
            writer.writerow([safe(item["repo"]), safe(item["last_changed"]), item["days"]])
    if report["long_rw"]:
        writer.writerow([])
        writer.writerow(["长期 rw 账号", "仓库", "路径", "持有天数", "到期"])
        for item in report["long_rw"]:
            writer.writerow([safe(item["account"]), safe(item["repo"]), safe(item["path"]),
                             item["days"], safe(item["expires_at"])])
    if report["missing_group_repos"]:
        writer.writerow([])
        writer.writerow(["缺组仓库", "缺失组"])
        for item in report["missing_group_repos"]:
            writer.writerow([safe(item["repo"]), safe(",".join(item["groups"]))])
    data = "\ufeff" + buf.getvalue()
    headers = {"Content-Disposition": _attachment_header("asset-report.csv")}
    return Response(data, mimetype="text/csv; charset=utf-8", headers=headers)


AUDIT_SCHEDULE_KEY = "report_schedule:audit"


def _audit_schedule() -> dict:
    defaults = {"enabled": False, "hour": 2, "days": 30, "last_run_day": ""}
    try:
        raw = store.get_meta(AUDIT_SCHEDULE_KEY, "") or ""
        if raw:
            saved = json.loads(raw)
            if isinstance(saved, dict):
                for key in defaults:
                    if key in saved:
                        defaults[key] = saved[key]
    except Exception:
        pass
    return defaults


def _write_audit_report(days: int = 30) -> str:
    import csv as _csv
    from datetime import date, timedelta

    days = max(1, min(int(days or 30), 365))
    date_from = (date.today() - timedelta(days=days - 1)).isoformat()
    items, _total = store.query_audit(limit=100000, date_from=date_from)
    folder = os.path.join(config.DATA_DIR, "reports")
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, f"audit-report-{date.today().isoformat()}.csv")
    with open(path, "w", encoding="utf-8-sig", newline="") as handle:
        writer = _csv.writer(handle)
        writer.writerow(["时间", "操作者", "动作", "对象", "结果", "详情"])
        for item in items:
            writer.writerow([item.get("ts", ""), item.get("actor", ""),
                             item.get("action", ""), item.get("target", ""),
                             item.get("result", ""), item.get("detail", "")])
    return path


def _run_audit_report_once(reason: str = "manual") -> dict:
    settings = _audit_schedule()
    path = _write_audit_report(int(settings.get("days") or 30))
    superadmins = [item["username"] for item in store.list_admins()
                   if item.get("role") == "superadmin"]
    for username in superadmins:
        store.add_notice(username, "report-schedule-run", "审计报表已生成",
                         os.path.basename(path) + "（" + reason + "）", "#/audit")
    store.audit("system", "report-schedule-run", os.path.basename(path),
                f"reason={reason} days={settings.get('days')}")
    settings["last_run_day"] = __import__("datetime").date.today().isoformat()
    store.set_meta(AUDIT_SCHEDULE_KEY, json.dumps(settings, ensure_ascii=False))
    return {"path": path, "file": os.path.basename(path),
            "settings": settings, "notified": len(superadmins)}


def _audit_report_loop() -> None:
    from datetime import date

    time.sleep(75)
    while True:
        try:
            settings = _audit_schedule()
            if settings.get("enabled"):
                today = date.today().isoformat()
                if settings.get("last_run_day") != today and 0 <= int(settings.get("hour") or 0) <= 23 \
                        and __import__("datetime").datetime.now().hour >= int(settings.get("hour") or 0):
                    _run_audit_report_once("scheduled")
        except Exception:
            logging.exception("audit report scheduler failed")
        time.sleep(120)


def _asset_report_loop() -> None:
    """Write a daily asset/permission report file for audit and offline review."""
    import time as _time

    last_day = ""
    while True:
        try:
            from datetime import date

            today = date.today().isoformat()
            if today != last_day:
                report = _compute_asset_report(None, None)
                folder = os.path.join(config.DATA_DIR, "reports")
                os.makedirs(folder, exist_ok=True)
                path = os.path.join(folder, f"asset-report-{today}.csv")
                if not os.path.isfile(path):
                    def safe(value) -> str:
                        text = str(value if value is not None else "")
                        return "'" + text if text[:1] in ("=", "+", "-", "@") else text

                    buf = io.StringIO()
                    writer = csv.writer(buf)
                    writer.writerow(["组", "仓库数", "体积", "成员", "僵尸库", "长期 rw",
                                     "空组", "缺组", "待审批", "即将到期"])
                    for row in report["groups"]:
                        writer.writerow([safe(row["group"]), row["repos"], row["size_text"],
                                         row["members"], row["zombie"], row["long_rw"],
                                         "是" if row["empty_group"] else "",
                                         row["missing_groups"], row["pending"], row["expiring"]])
                    with open(path, "w", encoding="utf-8-sig", newline="") as fh:
                        fh.write(buf.getvalue())
                    store.audit("system", "asset-report", "daily", path)
                last_day = today
        except Exception:
            logging.exception("daily asset report failed")
        _time.sleep(3600)


# --------------------------------------------------- production import -----
IMPORT_DIR = os.path.join(config.DATA_DIR, "import")
IMPORT_SNAPSHOTS = os.path.join(config.DATA_DIR, "import-snapshots")
_USER_RE = __import__("re").compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def _parse_htpasswd_text(text: str) -> tuple[dict[str, tuple[str, str]], list[str]]:
    users: dict[str, tuple[str, str]] = {}
    warnings = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or ":" not in line:
            continue
        name, digest = line.split(":", 1)
        name, digest = name.strip(), digest.strip()
        if not _USER_RE.match(name):
            warnings.append(f"忽略非法账号名：{name[:40]}")
            continue
        if not digest:
            warnings.append(f"忽略无密码哈希账号：{name}")
            continue
        users[name.lower()] = (name, digest)
    return users, warnings


def _parse_groups_text(text: str) -> tuple[dict[str, list[str]], list[str]]:
    groups_map: dict[str, list[str]] = {}
    warnings = []
    in_groups = False
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith(";"):
            continue
        if line.startswith("[") and line.endswith("]"):
            in_groups = line[1:-1].strip().lower() == "groups"
            continue
        if not in_groups or "=" not in line:
            continue
        name, members = line.split("=", 1)
        name = name.strip()
        try:
            name = groups.validate_group_name(name)
        except ValueError:
            warnings.append(f"忽略非法组名：{name[:40]}")
            continue
        groups_map[name] = sorted({item.strip() for item in members.split(",") if item.strip()})
    return groups_map, warnings


def _read_import_payload(data: dict) -> tuple[str, str, list[str]]:
    warnings = []
    ht = str(data.get("htpasswd") or "")
    gr = str(data.get("groups") or "")
    if not ht.strip():
        path = os.path.join(IMPORT_DIR, "htpasswd")
        try:
            with open(path, "r", encoding="utf-8-sig", errors="replace") as fh:
                ht = fh.read()
        except OSError:
            warnings.append(f"未提供 htpasswd 内容，且服务器 {path} 不存在")
    if not gr.strip():
        path = os.path.join(IMPORT_DIR, "groups.conf")
        try:
            with open(path, "r", encoding="utf-8-sig", errors="replace") as fh:
                gr = fh.read()
        except OSError:
            warnings.append(f"未提供 groups.conf 内容，且服务器 {path} 不存在")
    return ht, gr, warnings


def _current_htpasswd() -> dict[str, tuple[str, str]]:
    users = {}
    try:
        with open(config.HTPASSWD, "r", encoding="utf-8", errors="replace") as fh:
            for raw in fh:
                line = raw.strip()
                if not line or line.startswith("#") or ":" not in line:
                    continue
                name, digest = line.split(":", 1)
                users[name.strip().lower()] = (name.strip(), digest.strip())
    except OSError:
        pass
    return users


def _import_diff(htpasswd_text: str, groups_text: str, options: dict) -> dict:
    production_users, warn_users = _parse_htpasswd_text(htpasswd_text)
    production_groups, warn_groups = _parse_groups_text(groups_text)
    current_users = _current_htpasswd()
    current_groups = groups.current_groups_map()
    keep_existing = bool(options.get("keep_existing", True))
    keep_console = bool(options.get("keep_console_admins", True))
    console_admins = {row["username"].lower() for row in store.list_admins()
                      if row.get("role") in ("admin", "superadmin")}

    final_users = dict(current_users) if keep_existing else {}
    if not keep_existing and keep_console:
        for name_lower in console_admins:
            if name_lower in current_users:
                final_users[name_lower] = current_users[name_lower]
    added, updated, unchanged = [], [], 0
    for key, value in production_users.items():
        if key not in final_users:
            added.append(value[0])
            final_users[key] = value
        elif final_users[key][1] != value[1]:
            updated.append(value[0])
            final_users[key] = value
        else:
            unchanged += 1
    removed = []
    if not keep_existing:
        for key, value in current_users.items():
            if key not in final_users and key not in production_users:
                removed.append(value[0])
                final_users.pop(key, None)

    final_groups = dict(current_groups)
    replace_groups = bool(options.get("replace_groups", False))
    if replace_groups:
        final_groups = {}
    group_changes = []
    for name, members in production_groups.items():
        key = next((existing for existing in final_groups if existing.lower() == name.lower()), None)
        before = set(final_groups.get(key, [])) if key else set()
        after = set(members)
        if not key:
            final_groups[name] = sorted(after)
            group_changes.append({"group": name, "added": sorted(after), "removed": [], "new": True})
        elif before != after:
            final_groups[key] = sorted(after)
            group_changes.append({"group": key, "added": sorted(after - before),
                                  "removed": sorted(before - after), "new": False})
    removed_groups = []
    if replace_groups:
        for key in current_groups:
            if key.lower() not in {name.lower() for name in production_groups}:
                removed_groups.append(key)
                final_groups.pop(key, None)
    unknown_members = sorted({member for members in final_groups.values() for member in members
                              if member.lower() not in final_users})
    console_missing = sorted(name for name in console_admins if name not in final_users)
    warnings = warn_users + warn_groups
    if console_missing:
        warnings.append("以下控制台管理员不在最终 htpasswd 中，将失去控制台登录：" + "、".join(console_missing))
    if unknown_members:
        warnings.append(f"{len(unknown_members)} 个分组成员在 htpasswd 中不存在（不会造成访问错误）")
    return {
        "users": {"production": len(production_users), "added": sorted(added),
                  "updated": sorted(updated), "removed": sorted(removed),
                  "unchanged": unchanged, "final": len(final_users)},
        "groups": {"production": len(production_groups), "changes": group_changes,
                   "removed": removed_groups, "final": len(final_groups)},
        "unknown_members": unknown_members[:50],
        "console_admins_missing": console_missing,
        "warnings": warnings,
        "options": {"keep_existing": keep_existing, "keep_console_admins": keep_console,
                    "replace_groups": replace_groups},
        "_final_users": final_users,
        "_final_groups": final_groups,
    }


def _atomic_text_write(path: str, text: str) -> None:
    import tempfile

    folder = os.path.dirname(path) or "."
    os.makedirs(folder, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".import-", dir=folder)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def _render_htpasswd(users: dict[str, tuple[str, str]]) -> str:
    return "\n".join(f"{name}:{digest}" for _key, (name, digest) in
                     sorted(users.items(), key=lambda item: item[1][0].lower())) + "\n"


def _render_groups(groups_map: dict[str, list[str]]) -> str:
    lines = ["# Managed by VisualSVN Admin Console production import", "[groups]"]
    for name in sorted(groups_map, key=str.lower):
        lines.append(f"{name} = {', '.join(sorted(groups_map[name]))}")
    return "\n".join(lines) + "\n"


def _snapshot_import(actor: str, diff: dict) -> str:
    import uuid as _uuid

    snapshot_id = time.strftime("%Y%m%d-%H%M%S") + "-" + _uuid.uuid4().hex[:4]
    folder = os.path.join(IMPORT_SNAPSHOTS, snapshot_id)
    os.makedirs(folder, exist_ok=True)
    import shutil

    for source, name in ((config.HTPASSWD, "htpasswd"),
                         (os.path.join(config.REPOS_ROOT, "groups.conf"), "groups.conf")):
        if os.path.isfile(source):
            shutil.copy2(source, os.path.join(folder, name))
    manifest = {"id": snapshot_id, "created_at": store.now(), "actor": actor,
                "users": diff["users"], "groups": diff["groups"]}
    with open(os.path.join(folder, "manifest.json"), "w", encoding="utf-8") as fh:
        json.dump(manifest, fh, ensure_ascii=False, indent=2)
    return snapshot_id


@app.get("/admin/api/production-import/status")
@require(("superadmin",))
def api_production_import_status():
    snapshots = []
    try:
        for name in sorted(os.listdir(IMPORT_SNAPSHOTS), reverse=True)[:30]:
            folder = os.path.join(IMPORT_SNAPSHOTS, name)
            manifest_path = os.path.join(folder, "manifest.json")
            item = {"id": name}
            try:
                with open(manifest_path, "r", encoding="utf-8") as fh:
                    item.update({key: value for key, value in json.load(fh).items() if key != "id"})
            except (OSError, ValueError):
                pass
            snapshots.append(item)
    except OSError:
        pass
    import_files = {name: os.path.isfile(os.path.join(IMPORT_DIR, name))
                    for name in ("htpasswd", "groups.conf")}
    return jsonify({"ok": True, "snapshots": snapshots,
                    "current_users": len(vs.list_users()),
                    "current_groups": len(groups.list_groups()),
                    "import_dir": IMPORT_DIR, "import_files": import_files,
                    "htpasswd_path": config.HTPASSWD,
                    "groups_path": os.path.join(config.REPOS_ROOT, "groups.conf")})


@app.post("/admin/api/production-import/preview")
@require(("superadmin",))
def api_production_import_preview():
    data = body()
    ht, gr, warnings = _read_import_payload(data)
    diff = _import_diff(ht, gr, data)
    diff.pop("_final_users", None)
    diff.pop("_final_groups", None)
    diff["warnings"] = warnings + diff["warnings"]
    return jsonify({"ok": True, "diff": diff})


@app.post("/admin/api/production-import/apply")
@require(("superadmin",))
def api_production_import_apply():
    data = body()
    if not data.get("confirm"):
        raise ApiError("导入会改写生产 htpasswd/groups.conf，请传 confirm=true")
    ht, gr, warnings = _read_import_payload(data)
    diff = _import_diff(ht, gr, data)
    console_missing = diff["console_admins_missing"]
    if console_missing and not bool(data.get("keep_console_admins", True)):
        raise ApiError("导入会让控制台管理员失去登录：" + "、".join(console_missing[:5])
                       + "；请保留控制台管理员或先调整 htpasswd", 409)
    snapshot_id = _snapshot_import(current_user(), diff)
    with vs._WRITE_LOCK:
        _atomic_text_write(config.HTPASSWD, _render_htpasswd(diff["_final_users"]))
    with groups._WRITE_LOCK:
        _atomic_text_write(os.path.join(config.REPOS_ROOT, "groups.conf"),
                           _render_groups(diff["_final_groups"]))
    _invalidate_visibility()
    _USAGE_CACHE.update({"at": 0.0, "value": {}})
    store.audit(current_user(), "production-import", snapshot_id,
                json.dumps({"users": diff["users"], "groups": diff["groups"],
                            "warnings": warnings}, ensure_ascii=False)[:2000])
    return jsonify({"ok": True, "snapshot": snapshot_id,
                    "users": diff["users"], "groups": diff["groups"],
                    "warnings": warnings + diff["warnings"]})


@app.post("/admin/api/production-import/rollback")
@require(("superadmin",))
def api_production_import_rollback():
    import shutil

    data = body()
    snapshot_id = str(data.get("snapshot") or "").strip()
    if not snapshot_id:
        try:
            snapshot_id = sorted(os.listdir(IMPORT_SNAPSHOTS), reverse=True)[0]
        except (OSError, IndexError):
            raise ApiError("没有可回滚的导入快照", 404) from None
    folder = os.path.join(IMPORT_SNAPSHOTS, snapshot_id)
    if not os.path.isdir(folder):
        raise ApiError("快照不存在", 404)
    restored = []
    for name, target in (("htpasswd", config.HTPASSWD),
                         ("groups.conf", os.path.join(config.REPOS_ROOT, "groups.conf"))):
        source = os.path.join(folder, name)
        if not os.path.isfile(source):
            continue
        temp = target + ".rollback-tmp"
        shutil.copy2(source, temp)
        os.replace(temp, target)
        restored.append(name)
    _invalidate_visibility()
    _USAGE_CACHE.update({"at": 0.0, "value": {}})
    store.audit(current_user(), "production-import", snapshot_id,
                "rollback restored " + ",".join(restored))
    return jsonify({"ok": True, "snapshot": snapshot_id, "restored": restored})


# ------------------------------------------------- account lifecycle -------
LIFECYCLE_INACTIVE_DAYS = 180


def _lifecycle_scope_allows(username: str) -> bool:
    role = role_of(current_user())
    if role == "superadmin":
        return True
    scope = _user_scope(current_user(), role)
    allowed = scope.get("writable") or set()
    return _account_touches(username, allowed, _admin_groups(current_user()))


def _recent_authors(days: int = LIFECYCLE_INACTIVE_DAYS) -> dict[str, str]:
    from datetime import date, timedelta

    cutoff = (date.today() - timedelta(days=days)).isoformat()
    with store.connect() as conn:
        rows = conn.execute(
            "SELECT author, MAX(COALESCE(NULLIF(ts,''), day)) AS last_seen FROM commits "
            "WHERE day >= ? AND author <> '' GROUP BY lower(author)", (cutoff,)
        ).fetchall()
    return {str(row["author"]).lower(): str(row["last_seen"] or "") for row in rows}


def _lifecycle_rows() -> list[dict]:
    from datetime import date

    users = vs.list_users()
    meta = store.user_meta_map()
    admins = {row["username"].lower(): row for row in store.list_admins()}
    index = _group_index()
    explicit = store.repo_group_map()
    repo_groups: dict[str, set[str]] = {}
    for repo in vs.list_repo_names():
        repo_groups[repo] = {group.lower() for group in _repo_group_set(repo, explicit)}
    recent = _recent_authors()
    scope = _user_scope(current_user(), role_of(current_user()))
    allowed = scope.get("readable")
    today = date.today()
    rows = []
    for username in users:
        if not _lifecycle_scope_allows(username):
            continue
        info = meta.get(username.lower()) or {}
        admin_row = admins.get(username.lower()) or {}
        role = admin_row.get("role") or "viewer"
        memberships = index.get(username.lower(), [])
        direct = _direct_authz_rules(username, allowed)
        group_access = any(member.lower() in repo_groups[repo]
                           for member in memberships for repo in repo_groups)
        has_access = bool(direct) or group_access or role in ("admin", "superadmin")
        expiry = str(info.get("expiry") or "")
        days_left = None
        bucket = "none"
        if expiry:
            try:
                days_left = (date.fromisoformat(expiry) - today).days
                if days_left < 0:
                    bucket = "expired"
                elif days_left <= 30:
                    bucket = "0-30"
                elif days_left <= 60:
                    bucket = "31-60"
                elif days_left <= 90:
                    bucket = "61-90"
                else:
                    bucket = "later"
            except ValueError:
                bucket = "invalid"
        last_commit = recent.get(username.lower(), "")
        inactive_days = None
        if last_commit:
            try:
                inactive_days = (today - date.fromisoformat(last_commit[:10])).days
            except ValueError:
                inactive_days = None
        flags = []
        if not str(info.get("owner") or "").strip():
            flags.append("no_owner")
        if not memberships:
            flags.append("no_group")
        if not has_access:
            flags.append("no_access")
        if has_access and role not in ("admin", "superadmin") and (
                inactive_days is None or inactive_days >= LIFECYCLE_INACTIVE_DAYS):
            flags.append("long_inactive")
        if bucket == "expired":
            flags.append("expired")
        rows.append({
            "username": username,
            "display_name": str(info.get("display_name") or ""),
            "role": role,
            "kind": str(info.get("kind") or ""),
            "groups": memberships,
            "owner": str(info.get("owner") or ""),
            "expiry": expiry,
            "days_left": days_left,
            "bucket": bucket,
            "direct_rules": len(direct),
            "has_access": has_access,
            "last_commit": last_commit,
            "inactive_days": inactive_days,
            "flags": flags,
        })
    rows.sort(key=lambda row: (row["days_left"] if row["days_left"] is not None else 9999,
                               row["username"].lower()))
    return rows


@app.get("/admin/api/accounts/lifecycle")
@require(("admin", "superadmin"))
def api_accounts_lifecycle():
    all_rows = _lifecycle_rows()
    flag = str(request.args.get("flag") or "").strip()
    bucket = str(request.args.get("bucket") or "").strip()
    rows = all_rows
    if flag:
        rows = [row for row in rows if flag in row["flags"]]
    if bucket:
        rows = [row for row in rows if row["bucket"] == bucket]
    summary = {
        "total": len(all_rows),
        "expired": sum(1 for row in all_rows if row["bucket"] == "expired"),
        "expiring_30": sum(1 for row in all_rows if row["bucket"] == "0-30"),
        "expiring_60": sum(1 for row in all_rows if row["bucket"] in ("31-60",)),
        "expiring_90": sum(1 for row in all_rows if row["bucket"] in ("61-90",)),
        "no_owner": sum(1 for row in all_rows if "no_owner" in row["flags"]),
        "no_group": sum(1 for row in all_rows if "no_group" in row["flags"]),
        "no_access": sum(1 for row in all_rows if "no_access" in row["flags"]),
        "long_inactive": sum(1 for row in all_rows if "long_inactive" in row["flags"]),
    }
    imported_ok = len(vs.list_users()) >= 10
    return jsonify({"ok": True, "summary": summary, "items": rows,
                    "gate": {"accounts_imported": imported_ok,
                             "current_users": len(vs.list_users())},
                    "thresholds": {"inactive_days": LIFECYCLE_INACTIVE_DAYS}})


@app.post("/admin/api/accounts/lifecycle/renew")
@require(("admin", "superadmin"))
def api_accounts_lifecycle_renew():
    from datetime import date, timedelta

    data = body()
    usernames = [str(item).strip() for item in (data.get("usernames") or []) if str(item).strip()]
    if not usernames:
        raise ApiError("请至少选择一个账号")
    days = int(data.get("days") or 30)
    if days < 1 or days > 3650:
        raise ApiError("续期天数需在 1–3650 之间")
    expiry = (date.today() + timedelta(days=days)).isoformat()
    results = []
    for username in usernames:
        if not _user_exists(username):
            results.append({"username": username, "ok": False, "error": "账号不存在"})
            continue
        if not _lifecycle_scope_allows(username):
            results.append({"username": username, "ok": False, "error": "不属于你负责的范围"})
            continue
        info = store.get_user_meta(username)
        try:
            store.set_user_meta(username, None, None, current_user(), kind=info.get("kind") or "",
                                expiry=expiry, owner=info.get("owner") or "",
                                auto_internal=int(info.get("auto_internal") or 0))
        except Exception as exc:
            results.append({"username": username, "ok": False, "error": str(exc)[:120]})
            continue
        store.audit(current_user(), "account-renew", username, f"expiry -> {expiry}")
        results.append({"username": username, "ok": True, "expiry": expiry})
    return jsonify({"ok": True, "expiry": expiry, "results": results})


@app.post("/admin/api/accounts/lifecycle/owner")
@require(("admin", "superadmin"))
def api_accounts_lifecycle_owner():
    data = body()
    owner = str(data.get("owner") or "").strip()
    usernames = [str(item).strip() for item in (data.get("usernames") or []) if str(item).strip()]
    if not usernames:
        raise ApiError("请至少选择一个账号")
    if owner and not _user_exists(owner):
        raise ApiError("负责人账号不存在", 409)
    actor = current_user()
    results = []
    for username in usernames:
        if not _user_exists(username):
            results.append({"username": username, "ok": False, "error": "账号不存在"})
            continue
        if not _lifecycle_scope_allows(username):
            results.append({"username": username, "ok": False, "error": "不属于你负责的范围"})
            continue
        info = store.get_user_meta(username)
        before = str(info.get("owner") or "")
        if owner.lower() == before.lower():
            results.append({"username": username, "ok": True, "owner": owner, "changed": False})
            continue
        store.set_user_meta(username, None, None, actor, kind=info.get("kind") or "",
                            expiry=info.get("expiry") or "", owner=owner,
                            auto_internal=int(info.get("auto_internal") or 0))
        store.record_owner_change(username, actor)
        store.audit(actor, "account-owner", username, f"{username}: {before or '-'} -> {owner or '-'} (batch)")
        if owner:
            store.add_notice(owner, "account-owner-changed", f"你被设为 {username} 的负责人",
                             f"操作者 {actor}", "#/accounts/lifecycle")
        results.append({"username": username, "ok": True, "owner": owner, "changed": True})
    return jsonify({"ok": True, "results": results})


@app.get("/admin/api/accounts/lifecycle/export")
@require(("admin", "superadmin"))
def api_accounts_lifecycle_export():
    rows = _lifecycle_rows()

    def safe(value) -> str:
        text = str(value if value is not None else "")
        return "'" + text if text[:1] in ("=", "+", "-", "@") else text

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["账号", "显示名", "角色", "类型", "所属组", "负责人", "到期日",
                     "剩余天数", "分桶", "直接规则数", "有权限", "最近提交", "未提交天数", "标记"])
    for row in rows:
        writer.writerow([safe(row["username"]), safe(row["display_name"]), safe(row["role"]),
                         safe(row["kind"]), safe(",".join(row["groups"])), safe(row["owner"]),
                         safe(row["expiry"]), "" if row["days_left"] is None else row["days_left"],
                         safe(row["bucket"]), row["direct_rules"],
                         "是" if row["has_access"] else "否", safe(row["last_commit"] or ""),
                         "" if row["inactive_days"] is None else row["inactive_days"],
                         safe(",".join(row["flags"]))])
    data = "\ufeff" + buf.getvalue()
    headers = {"Content-Disposition": _attachment_header("account-lifecycle.csv")}
    return Response(data, mimetype="text/csv; charset=utf-8", headers=headers)


# ------------------------------------------------------------ approval SLA --
# 待审批限时没有常量：唯一来源是 store.get_sla_pending_hours()（管理员可在
# 「权限审批时效」页调整，1～720 小时）。审批页、统计、催办都必须走它，
# 否则页面显示的「超时」会和配置的限时不一致。
SLA_DECISION_HOURS = 48


def _hours_between(start: str, end: str) -> float | None:
    a, b = _parse_when(start or ""), _parse_when(end or "")
    if not a or not b:
        return None
    return max(0.0, (b - a) / 3600)


def _sla_report() -> dict:
    from datetime import datetime, timedelta, timezone

    role = role_of(current_user())
    scope = _user_scope(current_user(), role)
    allowed = None if role == "superadmin" else (scope.get("readable") or set())
    rows = [row for row in store.list_access_requests(limit=None)
            if allowed is None or row["repo"] in allowed]
    now = time.time()
    month_ago = now - 30 * 86400
    pending = [row for row in rows if row.get("state") == "pending"]
    approving = [row for row in rows if row.get("state") == "approving"]
    decided = [row for row in rows if _parse_when(row.get("decided_at") or "")]
    decided_30 = [row for row in decided
                  if (_parse_when(row["decided_at"]) or 0) >= month_ago]
    durations = [value for value in
                 (_hours_between(row.get("created_at"), row.get("decided_at"))
                  for row in decided_30) if value is not None]
    durations.sort()

    def buckets(items, field="created_at"):
        edges = [1, 3, 7, 30]
        counts = [0, 0, 0, 0, 0]
        for row in items:
            started = _parse_when(row.get(field) or "")
            if not started:
                counts[4] += 1
                continue
            hours = (now - started) / 3600
            if hours < 24:
                counts[0] += 1
            elif hours < 72:
                counts[1] += 1
            elif hours < 168:
                counts[2] += 1
            elif hours < 720:
                counts[3] += 1
            else:
                counts[4] += 1
        return [{"label": label, "count": count} for label, count in
                zip(("<1 天", "1–3 天", "3–7 天", "7–30 天", ">30 天"), counts)]

    sla_hours = store.get_sla_pending_hours()
    overdue = []
    for row in pending:
        started = _parse_when(row.get("created_at") or "")
        age = (now - started) / 3600 if started else 0
        if age > sla_hours:
            overdue.append({**{key: row.get(key) for key in
                               ("id", "requester", "repo", "path", "access", "reason")},
                            "age_hours": round(age, 1),
                            "assignee": row.get("assignee") or ""})
    overdue.sort(key=lambda item: item["age_hours"], reverse=True)

    # 决策时限一直是常量却没有任何地方度量它：报表只给平均值/P90，
    # 读者无法回答"多少申请在 48 小时内处理完"。这里按同口径统计按时率。
    decision_sla = SLA_DECISION_HOURS
    on_time = [value for value in durations if value <= decision_sla]

    workload: dict[str, dict] = {}
    for row in pending:
        assignee = (row.get("assignee") or "").strip()
        if assignee:
            entry = workload.setdefault(assignee, {"admin": assignee, "pending": 0,
                                                   "decided": 0, "avg_hours": 0.0,
                                                   "on_time": 0, "_durations": []})
            entry["pending"] += 1
    for row in decided_30:
        actor = (row.get("decided_by") or "").strip()
        if not actor:
            continue
        entry = workload.setdefault(actor, {"admin": actor, "pending": 0,
                                            "decided": 0, "avg_hours": 0.0,
                                            "on_time": 0, "_durations": []})
        entry["decided"] += 1
        value = _hours_between(row.get("created_at"), row.get("decided_at"))
        if value is not None:
            entry["_durations"].append(value)
            if value <= decision_sla:
                entry["on_time"] += 1
    workload_rows = []
    for entry in workload.values():
        values = entry.pop("_durations")
        entry["avg_hours"] = round(sum(values) / len(values), 1) if values else 0.0
        entry["on_time_pct"] = round(100.0 * entry["on_time"] / entry["decided"], 1) if entry["decided"] else 0.0
        workload_rows.append(entry)
    workload_rows.sort(key=lambda item: (item["pending"], item["decided"]), reverse=True)

    expiring = []
    for row in rows:
        when = _parse_when(row.get("expires_at") or "")
        if row.get("state") != "approved" or not when:
            continue
        days = int((when - now) / 86400)
        if 0 <= days <= 30:
            expiring.append({"id": row["id"], "requester": row["requester"],
                             "repo": row["repo"], "path": row.get("path") or "/",
                             "expires_at": row.get("expires_at"), "days": days})
    expiring.sort(key=lambda item: item["days"])

    trend = []
    week_start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    week_start -= timedelta(days=week_start.weekday())
    for offset in range(7, -1, -1):
        start = week_start - timedelta(days=7 * offset)
        end = start + timedelta(days=7)
        start_ts, end_ts = start.timestamp(), end.timestamp()
        created = sum(1 for row in rows
                      if start_ts <= (_parse_when(row.get("created_at") or "") or 0) < end_ts)
        closed = sum(1 for row in rows
                     if start_ts <= (_parse_when(row.get("decided_at") or "") or 0) < end_ts)
        trend.append({"week": start.strftime("%m-%d"), "created": created, "decided": closed})

    summary = {
        "pending": len(pending),
        "approving": len(approving),
        "overdue": len(overdue),
        "decided_30": len(decided_30),
        "avg_hours": round(sum(durations) / len(durations), 1) if durations else 0,
        "p90_hours": round(durations[int(len(durations) * 0.9)] if durations else 0, 1),
        "expiring_30": len(expiring),
        "created_7d": trend[-1]["created"] if trend else 0,
        "sla_pending_hours": sla_hours,
        "sla_decision_hours": decision_sla,
        "within_decision_30": len(on_time),
        "decision_sla_pct": round(100.0 * len(on_time) / len(durations), 1) if durations else 0,
    }
    return {"summary": summary, "pending": pending[:200], "overdue": overdue[:100],
            "aging": buckets(pending), "workload": workload_rows,
            "expiring": expiring[:100], "trend": trend,
            "generated_at": store.now()}


@app.put("/admin/api/requests/sla/settings")
@require(("admin", "superadmin"))
def api_requests_sla_settings():
    """调整审批时限（小时）。阈值只是排队久了的提醒线，不是硬性承诺。"""
    data = body()
    raw = data.get("pending_hours")
    try:
        hours = int(float(str(raw).strip()))
    except (TypeError, ValueError):
        raise ApiError("pending_hours 必须是 1～720 的整数", 400)
    if hours < store.SLA_PENDING_HOURS_MIN or hours > store.SLA_PENDING_HOURS_MAX:
        raise ApiError("pending_hours 必须在 1～720 之间", 400)
    value = store.set_sla_pending_hours(hours)
    store.audit(current_user(), "sla-settings", "requests", f"pending_hours={value}")
    return jsonify({"ok": True, "pending_hours": value})


@app.get("/admin/api/requests/sla")
@require(("admin", "superadmin"))
def api_requests_sla():
    return jsonify({"ok": True, "report": _sla_report()})


@app.get("/admin/api/requests/sla/export")
@require(("admin", "superadmin"))
def api_requests_sla_export():
    report = _sla_report()
    summary = report["summary"]

    def safe(value) -> str:
        text = str(value if value is not None else "")
        return "'" + text if text[:1] in ("=", "+", "-", "@") else text

    buf = io.StringIO()
    writer = csv.writer(buf)
    # 限时可配置后必须随表导出：否则读者无法判断"超时"按几小时算的。
    writer.writerow(["权限审批时效报表", report["generated_at"],
                     "限时（小时）", summary["sla_pending_hours"],
                     "决策目标（小时）", summary["sla_decision_hours"]])
    writer.writerow(["待审批", "超时", "30天已处理", "平均处理小时", "P90 小时",
                     "30天内到期", "本周新增", "按时决策率(%)"])
    writer.writerow([summary["pending"], summary["overdue"], summary["decided_30"],
                     summary["avg_hours"], summary["p90_hours"], summary["expiring_30"],
                     summary["created_7d"], summary["decision_sla_pct"]])
    writer.writerow([])
    writer.writerow(["超时申请", "申请人", "仓库", "路径", "权限", "等待小时", "受理人"])
    for row in report["overdue"]:
        writer.writerow([safe(row["id"]), safe(row["requester"]), safe(row["repo"]),
                         safe(row["path"]), safe(row["access"]), row["age_hours"],
                         safe(row["assignee"])])
    writer.writerow([])
    writer.writerow(["管理员", "待处理", "30天处理", "平均处理小时", "按时决策率(%)"])
    for row in report["workload"]:
        writer.writerow([safe(row["admin"]), row["pending"], row["decided"], row["avg_hours"],
                         row["on_time_pct"]])
    writer.writerow([])
    writer.writerow(["周", "新增", "已处理"])
    for row in report["trend"]:
        writer.writerow([safe(row["week"]), row["created"], row["decided"]])
    data = "\ufeff" + buf.getvalue()
    headers = {"Content-Disposition": _attachment_header("approval-sla.csv")}
    return Response(data, mimetype="text/csv; charset=utf-8", headers=headers)


# ------------------------------------------------------- svn access audit --
# rc20：旧实现按“D:\logs\svn-access.log + 自写 split 解析”读，实际日志在
# C:\ProgramData\VisualSVN Server\logs，且安装器的 SetEnvIf 漏掉非 trunk/branches/tags
# 的路径（本仓库产品目录是“1.立项/…”），导致审计数据全废。现在采集走
# backend/access_log.py（可单测的解析/增量/轮转层），失败行计数不静默丢弃。
SVN_ACCESS_OFFSET_KEY = "svn_access_offset"          # 旧键，仅保留兼容/回滚
SVN_ACCESS_LAST_KEY = "svn_access_last_ingest"
SVN_ACCESS_STATE_KEY = "svn_access_read_state"
SVN_ACCESS_FAILED_KEY = "svn_access_parse_failed"
SVN_ACCESS_FAILED_SAMPLES_KEY = "svn_access_parse_failed_samples"
SVN_ACCESS_LAST_FAILURES_KEY = "svn_access_last_failures"
SVN_ACCESS_LAST_ERROR_KEY = "svn_access_last_error"


def _svn_access_state() -> dict:
    raw = store.get_meta(SVN_ACCESS_STATE_KEY, "") or ""
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _svn_access_ingest_status() -> dict:
    state = _svn_access_state()
    try:
        total_failed = int(store.get_meta(SVN_ACCESS_FAILED_KEY, "0") or 0)
    except ValueError:
        total_failed = 0
    raw_samples = store.get_meta(SVN_ACCESS_FAILED_SAMPLES_KEY, "[]") or "[]"
    try:
        samples = json.loads(raw_samples)
    except ValueError:
        samples = []
    try:
        file_size = os.path.getsize(config.SVN_ACCESS_LOG)
    except OSError:
        file_size = -1
    return {
        "last": store.get_meta(SVN_ACCESS_LAST_KEY, "") or "",
        "path": config.SVN_ACCESS_LOG,
        "file_exists": file_size >= 0,
        "file_size": max(file_size, 0),
        "offset": int(state.get("offset") or 0),
        "inode": int(state.get("inode") or 0),
        "parse_failed": total_failed,
        "parse_failed_samples": samples if isinstance(samples, list) else [],
        "last_error": store.get_meta(SVN_ACCESS_LAST_ERROR_KEY, "") or "",
    }


def _ingest_svn_access() -> int:
    import access_log  # 纯解析层（backend/access_log.py）

    path = config.SVN_ACCESS_LOG
    state = _svn_access_state()
    if not state:
        # 兼容旧版本：已有 offset 视为同一文件的起点，避免升级后整本重读
        try:
            legacy_offset = int(store.get_meta(SVN_ACCESS_OFFSET_KEY, "0") or 0)
        except ValueError:
            legacy_offset = 0
        if legacy_offset > 0:
            state = {"path": path, "offset": legacy_offset}
    result = access_log.read_increment(path, state, prefix=config.REPO_URL_PREFIX)
    events = result.get("events") or []
    if events:
        store.add_access_events(events)
    store.set_meta(SVN_ACCESS_STATE_KEY,
                   json.dumps(result.get("state") or {}, ensure_ascii=False))
    store.set_meta(SVN_ACCESS_LAST_KEY, store.now())
    failures = int(result.get("failures") or 0)
    store.set_meta(SVN_ACCESS_LAST_FAILURES_KEY, str(failures))
    if failures:
        try:
            total_failed = int(store.get_meta(SVN_ACCESS_FAILED_KEY, "0") or 0)
        except ValueError:
            total_failed = 0
        store.set_meta(SVN_ACCESS_FAILED_KEY, str(total_failed + failures))
        raw = store.get_meta(SVN_ACCESS_FAILED_SAMPLES_KEY, "[]") or "[]"
        try:
            samples = json.loads(raw)
        except ValueError:
            samples = []
        if not isinstance(samples, list):
            samples = []
        stamp = store.now()
        for sample in result.get("samples") or []:
            samples.append(stamp + " | " + str(sample)[:200])
        store.set_meta(SVN_ACCESS_FAILED_SAMPLES_KEY,
                       json.dumps(samples[-5:], ensure_ascii=False))
    if not events and not failures:
        store.set_meta(SVN_ACCESS_LAST_ERROR_KEY, "")
    return len(events)


def _svn_access_loop() -> None:
    time.sleep(8)
    last_prune = 0.0
    while True:
        try:
            _ingest_svn_access()
            if time.time() - last_prune > 3600:
                store.prune_access_events(_access_keep_days())
                store.prune_notices(settings_center.get_int("notices_keep_days"))
                last_prune = time.time()
        except Exception:
            logging.exception("svn access ingest failed")
        time.sleep(15)


def _audit_allowed() -> set[str] | None:
    role = role_of(current_user())
    if role == "superadmin":
        return None
    return _user_scope(current_user(), role).get("readable") or set()


def _access_keep_days() -> int:
    try:
        value = int(store.get_meta("access_audit_keep_days", str(config.SVN_ACCESS_KEEP_DAYS)) or 0)
    except ValueError:
        value = config.SVN_ACCESS_KEEP_DAYS
    return max(90, min(value, 730))


def _review_decisions() -> dict:
    try:
        data = json.loads(store.get_meta("access_review_decisions", "{}") or "{}")
    except ValueError:
        data = {}
    return data if isinstance(data, dict) else {}


def _access_review_key(repo: str, path: str, account: str) -> str:
    return "|".join([repo, path, account])


def _access_review_rows(days: int, stale_only: bool, repo_filter: str,
                        query: str = "", kind: str = "", state_filter: str = "") -> tuple[list[dict], dict]:
    role = role_of(current_user())
    scope = _user_scope(current_user(), role)
    allowed = scope.get("readable")
    usage = store.svn_access_last_used()
    repo_usage = {}
    for (repo, _path, account), last_ts in usage.items():
        key = (repo, account)
        if not repo_usage.get(key) or str(last_ts) > str(repo_usage[key]):
            repo_usage[key] = last_ts
    approved = {}
    for req in store.list_access_requests(limit=2000):
        if req.get("state") in ("approved", "applied") and req.get("repo") and req.get("account"):
            approved[(req["repo"], req.get("path") or "/", req["account"])] = {
                "requester": req.get("requester") or "",
                "at": req.get("approved_at") or req.get("created_at") or ""}
    decisions = _review_decisions()
    needle = (query or "").strip().lower()
    rows = []
    for repo_row in store.repo_stats():
        name = repo_row["name"]
        if allowed is not None and name not in allowed:
            continue
        if repo_filter and name != repo_filter:
            continue
        sections = vs.parse_authz(vs.read_authz(name))
        for path, rules in sections.items():
            for account, access in rules.items():
                last_ts = usage.get((name, path, account)) or repo_usage.get((name, account)) or ""
                stale_days = _days_since(last_ts) if last_ts else 9999
                decision = decisions.get(_access_review_key(name, path, account)) or {}
                source = approved.get((name, path, account)) or {}
                row_kind = ("special" if account in ("*", "$authenticated")
                            else ("group" if account.startswith("@") else "account"))
                row = {
                    "repo": name, "path": path, "account": account, "kind": row_kind,
                    "access": access, "last_used": last_ts, "stale_days": stale_days,
                    "stale": stale_days > days, "source": "request" if source else "manual",
                    "owner": source.get("requester") or repo_row.get("owner") or "",
                    "decision": decision.get("decision") or "",
                    "decided_by": decision.get("by") or "",
                    "decided_at": decision.get("at") or "",
                    "note": decision.get("note") or "",
                }
                if stale_only and not row["stale"]:
                    continue
                if kind and row["kind"] != kind:
                    continue
                if state_filter == "pending" and row["decision"]:
                    continue
                if state_filter == "decided" and not row["decision"]:
                    continue
                if needle and needle not in (name + " " + path + " " + account).lower():
                    continue
                rows.append(row)
    rows.sort(key=lambda item: (not item["stale"], item["repo"], item["path"], item["account"]))
    summary = {
        "total": len(rows),
        "stale": sum(1 for row in rows if row["stale"]),
        "accounts": sum(1 for row in rows if row["kind"] == "account"),
        "groups": sum(1 for row in rows if row["kind"] == "group"),
        "specials": sum(1 for row in rows if row["kind"] == "special"),
        "decided": sum(1 for row in rows if row["decision"]),
    }
    return rows, summary


@app.get("/admin/api/access-review")
@require(("admin", "superadmin"))
def api_access_review():
    days = max(1, min(int(request.args.get("days") or 90), 3650))
    stale_only = request.args.get("stale_only") in ("1", "true", "yes")
    repo_filter = (request.args.get("repo") or "").strip()
    query = (request.args.get("q") or "").strip()
    kind = (request.args.get("kind") or "").strip()
    state_filter = (request.args.get("state") or "").strip()
    page = max(1, int(request.args.get("page") or 1))
    size = max(1, min(int(request.args.get("size") or 100), 500))
    rows, summary = _access_review_rows(days, stale_only, repo_filter, query, kind, state_filter)
    total = len(rows)
    pages = max(1, (total + size - 1) // size)
    page = min(page, pages)
    offset = (page - 1) * size
    return jsonify({"ok": True, "days": days, "items": rows[offset:offset + size],
                    "total": total, "page": page, "size": size, "pages": pages,
                    "summary": summary})


def _apply_review_decision(repo: str, path: str, account: str, decision: str,
                           note: str, actor: str, role: str) -> dict:
    if decision not in ("keep", "revoke", "readonly", "skip"):
        raise ApiError("decision 只能是 keep/revoke/readonly/skip")
    if decision == "skip" and not note.strip():
        raise ApiError("跳过需要填写理由")
    if account.lower() == actor.lower():
        raise ApiError("不能复核自己的授权，请交给其他组管理员或超级管理员", 403)
    if account in ("*", "$authenticated") and role != "superadmin":
        raise ApiError("匿名/已认证通配规则只能由超级管理员调整", 403)
    if account.startswith("@"):
        group_name = account[1:].strip().lower()
        if role != "superadmin" and group_name in _SHARED_AUTHZ_GROUPS:
            raise ApiError("共享组 @" + group_name + " 只能由超级管理员调整", 403)
    _ensure_manage(repo)
    if not vs.repo_exists(repo):
        raise ApiError("仓库不存在", 404)
    sections = vs.parse_authz(vs.read_authz(repo))
    existing = sections.get(path, {}).get(account)
    if decision in ("revoke", "readonly"):
        if not existing:
            raise ApiError("该规则已不存在", 409)
        if decision == "revoke":
            del sections[path][account]
            if not sections[path]:
                del sections[path]
            detail = f"access-review revoke {path} {account}"
        else:
            sections[path][account] = "r"
            detail = f"access-review readonly {path} {account}"
        _write_authz_tracked(repo, vs.render_authz(sections), detail)
        store.audit(actor, "authz", repo, detail)
        _invalidate_visibility()
    decisions = _review_decisions()
    decisions[_access_review_key(repo, path, account)] = {
        "decision": decision, "by": actor, "at": store.now(), "note": note}
    store.set_meta("access_review_decisions", json.dumps(decisions, ensure_ascii=False))
    store.audit(actor, "access-review", f"{repo}:{path}:{account}",
                decision + (" " + note if note else ""))
    return {"repo": repo, "path": path, "account": account, "decision": decision}


@app.post("/admin/api/access-review/decision")
@require(("admin", "superadmin"))
def api_access_review_decision():
    data = body()
    repo = (data.get("repo") or "").strip()
    path = (data.get("path") or "/").strip() or "/"
    account = (data.get("account") or "").strip()
    note = str(data.get("note") or "")[:300]
    decision = (data.get("decision") or "").strip()
    if not repo or not account:
        raise ApiError("缺少仓库或账号")
    role = role_of(current_user())
    result = _apply_review_decision(repo, path, account, decision, note, current_user(), role)
    return jsonify({"ok": True, **result})


@app.post("/admin/api/access-review/batch")
@require(("admin", "superadmin"))
def api_access_review_batch():
    data = body()
    items = data.get("items") or []
    decision = (data.get("decision") or "").strip()
    note = str(data.get("note") or "")[:300]
    if not isinstance(items, list) or not items:
        raise ApiError("请选择至少一条授权")
    if len(items) > 200:
        raise ApiError("单批最多 200 条")
    role = role_of(current_user())
    results = []
    for item in items:
        try:
            result = _apply_review_decision(
                str(item.get("repo") or "").strip(), (str(item.get("path") or "/").strip() or "/"),
                str(item.get("account") or "").strip(), decision, note, current_user(), role)
            result["ok"] = True
        except ApiError as exc:
            result = {"ok": False, "repo": item.get("repo"), "account": item.get("account"),
                      "error": str(exc)}
        results.append(result)
    return jsonify({"ok": True, "items": results,
                    "applied": sum(1 for row in results if row.get("ok"))})


@app.get("/admin/api/access-review/export")
@require(("admin", "superadmin"))
def api_access_review_export():
    import csv
    import io as _io

    days = max(1, min(int(request.args.get("days") or 90), 3650))
    stale_only = request.args.get("stale_only") in ("1", "true", "yes")
    rows, _summary = _access_review_rows(
        days, stale_only, (request.args.get("repo") or "").strip(),
        (request.args.get("q") or "").strip(),
        (request.args.get("kind") or "").strip(),
        (request.args.get("state") or "").strip())
    buffer = _io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(["repo", "path", "account", "kind", "access", "last_used",
                     "stale_days", "source", "owner", "decision", "decided_by", "decided_at", "note"])
    for row in rows:
        writer.writerow([row["repo"], row["path"], row["account"], row["kind"], row["access"],
                         row["last_used"], row["stale_days"], row["source"], row["owner"],
                         row["decision"], row["decided_by"], row["decided_at"], row["note"]])
    return buffer.getvalue(), 200, {
        "Content-Type": "text/csv; charset=utf-8",
        "Content-Disposition": "attachment; filename=access-review.csv",
    }


@app.get("/admin/api/access-audit/retention")
@require(("superadmin",))
def api_access_retention_get():
    return jsonify({"ok": True, "days": _access_keep_days(), "min": 90, "max": 730})


@app.put("/admin/api/access-audit/retention")
@require(("superadmin",))
def api_access_retention_put():
    data = body()
    try:
        days = int(data.get("days") or 0)
    except (TypeError, ValueError):
        raise ApiError("保留天数必须是整数") from None
    if days < 90 or days > 730:
        raise ApiError("访问审计保留天数需在 90–730 之间（合规下限 90）")
    store.set_meta("access_audit_keep_days", str(days))
    store.audit(current_user(), "access-retention", "days", str(days))
    return jsonify({"ok": True, "days": days})


@app.post("/admin/api/maintenance/prune-audit")
@require(("superadmin",))
def api_prune_audit():
    access = store.prune_access_events(_access_keep_days())
    highrisk = 0  # retained indefinitely by default (audit evidence)
    notices = store.prune_notices(settings_center.get_int("notices_keep_days"))
    store.audit(current_user(), "prune-audit", "retention",
                f"access={access} highrisk={highrisk} notices={notices}")
    return jsonify({"ok": True, "removed": {"access": access, "highrisk": highrisk,
                                           "notices": notices}})


@app.get("/admin/api/access-audit")
@require(("admin", "superadmin"))
def api_access_audit():
    from datetime import datetime, timedelta, timezone

    since = request.args.get("days")
    since_epoch = 0.0
    if since and str(since).isdigit():
        since_epoch = (datetime.now(timezone.utc) - timedelta(days=int(since))).timestamp()
    legacy = str(request.args.get("legacy") or "hide").strip().lower()
    if legacy not in ("hide", "only", "all"):
        legacy = "hide"
    result = store.list_access_events(
        user=(request.args.get("user") or "").strip(),
        repo=store.decode_url_text(request.args.get("repo") or "").strip(),
        path=store.decode_url_text(request.args.get("path") or "").strip(),
        action=(request.args.get("action") or "").strip(),
        ip=(request.args.get("ip") or "").strip(),
        since_epoch=since_epoch,
        allowed=_audit_allowed(),
        page=max(1, _int_arg("page", 1)),
        size=max(1, min(_int_arg("size", 50), 200)),
        legacy=legacy,
    )
    for row in result["items"]:
        _access_event_readable(row)
    return jsonify({"ok": True, **result, "legacy_mode": legacy,
                    "legacy_count": store.access_legacy_count(),
                    "ingest": _svn_access_ingest_status()})


def _access_event_readable(row: dict) -> dict:
    """Defense-in-depth: never show raw percent escapes even if an old row slipped by."""
    for key in ("repo", "path", "uri", "action"):
        if row.get(key):
            row[key] = store.decode_url_text(row[key])
    return row


@app.get("/admin/api/access-audit/summary")
@require(("admin", "superadmin"))
def api_access_audit_summary():
    from datetime import datetime, timedelta, timezone

    days = max(1, min(_int_arg("days", 7), 180))
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).timestamp()
    summary = store.access_summary(cutoff, _audit_allowed(),
                                   legacy=str(request.args.get("legacy") or "hide"))
    for row in summary.get("repos") or []:
        if row.get("repo"):
            row["repo"] = store.decode_url_text(row["repo"])
    return jsonify({"ok": True, "days": days, "summary": summary})


@app.get("/admin/api/access-audit/user/<username>")
@require(("admin", "superadmin"))
def api_access_audit_user(username: str):
    days = max(1, min(_int_arg("days", 180), 180))
    trace = store.access_user_trace(username, days)
    for item in trace.get("repos") or []:
        if item.get("repo"):
            item["repo"] = store.decode_url_text(item["repo"])
        item["paths"] = [store.decode_url_text(path) for path in (item.get("paths") or [])]
    allowed = _audit_allowed()
    if allowed is not None:
        trace["repos"] = [item for item in trace["repos"] if item["repo"] in allowed]
        trace["events"] = sum(item["count"] for item in trace["repos"])
    trace["ok"] = True
    return jsonify(trace)


@app.get("/admin/api/access-audit/export")
@require(("admin", "superadmin"))
def api_access_audit_export():
    from datetime import datetime, timedelta, timezone

    since = request.args.get("days")
    since_epoch = 0.0
    if since and str(since).isdigit():
        since_epoch = (datetime.now(timezone.utc) - timedelta(days=int(since))).timestamp()
    legacy = str(request.args.get("legacy") or "hide").strip().lower()
    if legacy not in ("hide", "only", "all"):
        legacy = "hide"
    result = store.list_access_events(
        user=(request.args.get("user") or "").strip(),
        repo=store.decode_url_text(request.args.get("repo") or "").strip(),
        path=store.decode_url_text(request.args.get("path") or "").strip(),
        action=(request.args.get("action") or "").strip(),
        ip=(request.args.get("ip") or "").strip(),
        since_epoch=since_epoch, allowed=_audit_allowed(), page=1, size=200000,
        legacy=legacy)
    rows = result["items"][::-1]
    for row in rows:
        _access_event_readable(row)

    def safe(value) -> str:
        text = str(value if value is not None else "")
        return "'" + text if text[:1] in ("=", "+", "-", "@") else text

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["时间", "账号", "IP", "动作", "方法", "仓库", "路径", "状态码", "字节", "URI"])
    for row in rows:
        writer.writerow([safe(row["ts"]), safe(row["username"]), safe(row["ip"]),
                         safe(row["action"]), safe(row["method"]), safe(row["repo"]),
                         safe(row["path"]), row["status"], row["bytes"], safe(row["uri"])])
    data = "\ufeff" + buf.getvalue()
    headers = {"Content-Disposition": _attachment_header("svn-access-audit.csv")}
    return Response(data, mimetype="text/csv; charset=utf-8", headers=headers)


@app.get("/admin/api/backups")
@require(("admin", "superadmin"))
def api_backups():
    scope = _user_scope(current_user(), role_of(current_user()))
    allowed = scope.get("readable")
    statuses = _backup_integrity().get("by_backup") or {}
    items = [dict(item, integrity=statuses.get(item["id"]) or {})
             for item in store.list_backups() if allowed is None or item.get("repo") in allowed]
    return jsonify({"ok": True, "items": items})


@app.get("/admin/api/backups/integrity")
@require(("admin", "superadmin"))
def api_backups_integrity():
    data = _backup_integrity()
    data.pop("by_backup", None)
    return jsonify({"ok": True, "integrity": data})


@app.post("/admin/api/backups/integrity-check")
@require(("superadmin",))
def api_backups_integrity_check():
    data = body()
    scope = str(data.get("scope") or "latest").strip()
    if scope not in ("all", "latest") and not scope.startswith("policy:"):
        raise ApiError("scope 只能是 latest/all/policy:<id>")
    running = [job for job in jobs.JOBS.list(30)
               if job.get("status") == "running" and job.get("kind") in ("backup", "backup-verify")]
    if running:
        raise ApiError("已有备份/校验任务在运行，请稍后再试", 409)
    actor = current_user()

    def work(job: "jobs.Job") -> dict:
        return _run_backup_integrity(scope, actor, job)

    job = jobs.JOBS.run("backup-verify", scope, work, owner=actor)
    return jsonify({"ok": True, "job": job.as_dict()})


@app.post("/admin/api/backups")
@require(("admin", "superadmin"))
def api_backup_create():
    data = body()
    repo = (data.get("repo") or "").strip()
    _ensure_manage(repo)
    kind = (data.get("kind") or "hotcopy").strip()
    if kind not in ("hotcopy", "dump"):
        raise ApiError("备份类型只能是 hotcopy 或 dump")
    if not vs.repo_exists(repo):
        raise ApiError("仓库不存在", 404)
    actor = current_user()

    target_dir = str(data.get("target_dir") or "").strip()
    if target_dir and not os.path.isabs(target_dir):
        raise ApiError("目标目录必须是绝对路径")
    policy_id = str(data.get("policy_id") or "").strip()

    def work(job: "jobs.Job") -> dict:
        job.message = f"正在创建 {kind} 备份"
        record = repo_ops.create_backup(repo, kind, target_dir=target_dir, policy_id=policy_id)
        store.add_backup(record, actor)
        store.prune_repo_backups(repo, keep=10)
        store.audit(actor, "backup", repo, f"{kind} {record['id']}")
        return record

    job = jobs.JOBS.run("backup", repo, work, owner=actor)
    return jsonify({"ok": True, "job": job.as_dict()})


def _sanitize_restored_authz(name: str, backup_id: str) -> dict:
    """Drop rules for accounts that no longer exist/are expired and missing groups."""
    from datetime import date

    users = {item.lower() for item in vs.list_users()}
    meta = store.user_meta_map()
    known_groups = {group.lower() for group in groups.group_names()}
    today = date.today().isoformat()
    sections = vs.parse_authz(vs.read_authz(name))
    removed = []
    for path in list(sections):
        rules = sections[path]
        for account in list(rules):
            reason = ""
            if account.startswith("@"):
                if account[1:].strip().lower() not in known_groups:
                    reason = "group-missing"
            else:
                key = account.lower()
                if key not in users:
                    reason = "account-missing"
                else:
                    info = meta.get(key) or {}
                    kind = str(info.get("kind") or "")
                    expiry = str(info.get("expiry") or "")
                    if kind == "external" and expiry and expiry < today:
                        reason = "account-expired"
            if reason:
                rules.pop(account)
                removed.append({"path": path, "account": account, "reason": reason})
        if not rules:
            sections.pop(path)
    report = {"backup": backup_id, "filtered": len(removed), "removed": removed[:200]}
    if removed:
        _write_authz_tracked(name, vs.render_authz(sections),
                             f"restore filter: dropped {len(removed)} stale rules")
    store.set_meta("restore_report:" + name, json.dumps(report, ensure_ascii=False))
    return report


def _restore_backup_record(record: dict, name: str, actor: str) -> dict:
    """Restore one backup into a new repository and sanitize its archived authz."""
    import shutil

    free = shutil_disk(os.path.splitdrive(config.REPOS_ROOT)[0] + "\\").get("free", 0)
    ok, reason = repo_ops.validate_backup(record["path"])
    if not ok:
        store.audit(actor, "restore-backup", name, reason, "error")
        raise ApiError("备份校验失败：" + reason)
    needed = int((record.get("size_bytes") or 0) * 1.2)
    if needed and free < needed:
        raise ApiError("磁盘剩余空间不足，无法恢复该备份", 507)
    target = vs.repo_path(name)
    if vs.repo_exists(name):
        raise ApiError(f"仓库已存在：{name}")
    try:
        if record["kind"] == "hotcopy":
            proc = vs._run([config.SVNADMIN, "hotcopy", record["path"], target], timeout=1800)
            if proc.returncode != 0:
                raise vs.VsError(proc.stderr.strip() or "hotcopy 失败")
            vs._run([config.SVNADMIN, "setuuid", target])
        else:
            dump_file = next((os.path.join(record["path"], item) for item in os.listdir(record["path"])
                              if item.endswith(".dump")), "")
            if not dump_file:
                raise vs.VsError("备份中找不到 dump 文件")
            vs._run([config.SVNADMIN, "create", target])
            with open(dump_file, "rb") as fh:
                proc = subprocess.run([config.SVNADMIN, "load", target], stdin=fh,
                                      capture_output=True, timeout=1800,
                                      creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            if proc.returncode != 0:
                raise vs.VsError(vs._decode(proc.stderr or b"") or "load 失败")
            vs._run([config.SVNADMIN, "setuuid", target])
    except vs.VsError as exc:
        shutil.rmtree(target, ignore_errors=True)
        store.audit(actor, "restore-backup", name, str(exc), "error")
        raise ApiError(str(exc)) from exc
    vs.invalidate()
    manifest = repo_ops.read_manifest(record["path"])
    restored = str(manifest.get("authz") or "")
    vs.write_authz(name, restored if restored.strip() else "[/]\n* = r\n" + f"{actor} = rw")
    report = _sanitize_restored_authz(name, record["id"])
    indexer.refresh_repo(name)
    _invalidate_visibility()
    store.audit(actor, "restore-backup", f"{record['id']}->{name}",
                f"filtered={report['filtered']}")
    return {"repo": vs.repo_info(name).as_dict(), "restore_report": report}


@app.post("/admin/api/backups/<bid>/restore")
@require(("superadmin",))
def api_backup_restore(bid: str):
    data = body()
    name = (data.get("name") or "").strip()
    if not valid_name(name):
        raise ApiError("目标仓库名不合法")
    if vs.repo_exists(name):
        raise ApiError(f"仓库已存在：{name}")
    record = next((item for item in store.list_backups() if item["id"] == bid), None)
    if not record:
        raise ApiError("备份不存在", 404)
    _highrisk_raise("restore", record.get("repo") or "", bid, {"name": name},
                    "恢复备份覆盖线上（含历史 authz）")
    result = _restore_backup_record(record, name, current_user())
    return jsonify({"ok": True, **result})


@app.delete("/admin/api/backups/<bid>")
@require(("superadmin",))
def api_backup_delete(bid: str):
    try:
        store.delete_backup(bid)
    except vs.VsError as exc:
        raise ApiError(str(exc)) from exc
    store.audit(current_user(), "backup", bid, "deleted")
    return jsonify({"ok": True})


@app.post("/admin/api/users/import")
@require(("admin", "superadmin"))
def api_users_import():
    data = body()
    csv_text = str(data.get("csv") or "")
    rows = data.get("rows")
    if not isinstance(rows, list) or not rows:
        rows = []
        for raw in csv_text.replace("\r", "").split("\n"):
            line = raw.strip().lstrip("\ufeff")
            if not line or line.startswith("#"):
                continue
            parts = [part.strip() for part in line.split(",")]
            if not parts or not parts[0]:
                continue
            rows.append({
                "username": parts[0],
                "password": parts[1] if len(parts) > 1 else "",
                "display_name": parts[2] if len(parts) > 2 else "",
                "kind": parts[3] if len(parts) > 3 else "",
                "expiry": parts[4] if len(parts) > 4 else "",
                "owner": parts[5] if len(parts) > 5 else "",
            })
    if not rows:
        raise ApiError("没有可导入的账号")
    if len(rows) > 500:
        raise ApiError("一次最多导入 500 个账号")
    from datetime import date

    actor = current_user()
    actor_is_super = role_of(actor) == "superadmin"
    existing_lower = {user.lower() for user in vs.list_users()}
    archived_lower = {str(row.get("username") or "").lower() for row in store.list_archived()}
    admin_lower = {str(row.get("username") or "").lower() for row in store.list_admins()}
    created, failed = [], []
    owner_targets: dict[str, int] = {}
    for entry in rows:
        username = str(entry.get("username") or "").strip()
        password = str(entry.get("password") or "").strip()
        owner_claim = None
        try:
            if not re.match(r"^[A-Za-z0-9._-]{2,32}$", username):
                raise ApiError("用户名不合法")
            if not actor_is_super and username.lower() in admin_lower:
                raise ApiError("只有超级管理员可以处理管理员账号")
            if username.lower() in existing_lower:
                raise ApiError("账号已存在（账号名不区分大小写）")
            if username.lower() in archived_lower:
                raise ApiError("存在同名存档账号，请先恢复或永久删除")
            if store.get_role(username):
                raise ApiError("该名称与管理员账号冲突（不区分大小写）")
            if len(password) < 6:
                raise ApiError("密码至少 6 位")
            kind = _normalize_kind(entry.get("kind"))
            if str(entry.get("kind") or "").strip() and not kind:
                raise ApiError("账号类型只能是 internal / external")
            if not actor_is_super and (kind or str(entry.get("expiry") or "").strip()
                                       or bool(entry.get("auto_internal"))):
                raise ApiError("只有超级管理员可以设置账号类型、到期日与自动处置策略")
            expiry = str(entry.get("expiry") or "").strip()
            if expiry:
                try:
                    date.fromisoformat(expiry)
                except ValueError:
                    raise ApiError("到期日格式应为 YYYY-MM-DD") from None
            owner = str(entry.get("owner") or "").strip()
            if owner:
                if not _user_exists(owner):
                    raise ApiError("负责人账号不存在")
                if actor_is_super:
                    pass  # superadmin may pick any existing owner
                else:
                    allowed_groups = {group.lower() for group in _admin_groups(actor)}
                    owner_groups = {group.lower() for group in _group_index().get(owner.lower(), [])}
                    if (store.get_role(owner) != "superadmin"
                            and not (owner_groups & allowed_groups)):
                        raise ApiError("负责人必须是操作者所属组成员或超级管理员")
                    owner_claim = store.claim_owner_change(username, actor)
                    if not owner_claim:
                        raise ApiError("负责人变更过于频繁（每账号/每操作者 5 次/小时）")
            display_name = str(entry.get("display_name") or "").strip()
            vs.set_user_password(username, password)
            try:
                if display_name or kind or expiry or owner:
                    store.set_user_meta(username, display_name or None, None, actor,
                                        kind=kind, expiry=expiry, owner=owner)
            except Exception:
                vs.remove_user(username)  # roll back the half-created account
                raise ApiError("账号属性写入失败，已回滚该账号")
            existing_lower.add(username.lower())
            created.append(username)
            if owner:
                if actor_is_super:
                    store.record_owner_change(username, actor)
                store.audit(actor, "account-owner", username, f"{username}: - -> {owner}")
            store.audit(actor, "user", username,
                        f"import type={kind or '-'} expiry={expiry or '-'} owner={owner or '-'}"
                        f" display_name={display_name or '-'}")
            if owner:
                owner_targets[owner] = owner_targets.get(owner, 0) + 1
        except (ApiError, ValueError) as exc:
            store.release_owner_change(owner_claim)
            failed.append({"username": username, "error": str(exc)[:150]})
        except Exception:
            store.release_owner_change(owner_claim)
            logging.exception("import account %s failed", username)
            failed.append({"username": username, "error": "内部错误，请查看控制台日志"})
    for owner_name, count in owner_targets.items():
        if _user_exists(owner_name) and owner_name.lower() != actor.lower():
            store.add_notice(owner_name, "account-owner-changed",
                             f"你被设为 {count} 个导入账号的负责人",
                             f"操作者 {actor} 批量导入；请到账户页查看", "#/users")
    for admin in store.list_admins():
        if admin["role"] == "superadmin" and admin["username"].lower() != actor.lower():
            store.add_notice(admin["username"], "account-owner-changed",
                             f"批量导入设置了 {sum(owner_targets.values())} 个账号负责人",
                             f"操作者 {actor}；负责人：{', '.join(owner_targets) or '无'}", "#/users")
    store.audit(actor, "account-batch", "import",
                f"created={len(created)} failed={len(failed)}"
                + (f" failed_users={','.join(item['username'] for item in failed[:50])}" if failed else ""))
    return jsonify({"ok": True, "created": created, "failed": failed})


@app.post("/admin/api/users/batch/disable")
@require(("admin", "superadmin"))
def api_users_batch_disable():
    data = body()
    usernames = [str(item).strip() for item in (data.get("users") or []) if str(item).strip()]
    if not usernames:
        raise ApiError("请选择要停用的账号")
    if len(usernames) > 200:
        raise ApiError("一次最多停用 200 个账号")
    reason = str(data.get("reason") or "批量停用")[:200]
    done, failed = [], []
    for username in usernames:
        try:
            _account_guard(username, "停用")
            _ensure_identity_manage(username)
            removed = vs.remove_user(username, before_remove=lambda locked: store.archive_account(
                username, locked, "disabled", reason, current_user()))
            if not removed:
                raise ApiError("账号不存在或已停用")
            store.audit(current_user(), "user", username, "批量停用：" + reason[:100])
            done.append(username)
        except ApiError as exc:
            failed.append({"username": username, "error": exc.message})
        except Exception as exc:
            failed.append({"username": username, "error": str(exc)[:150]})
    store.audit(current_user(), "account-batch", "disable",
                f"disabled={len(done)} failed={len(failed)}"
                + (f" failed_users={','.join(item['username'] for item in failed[:50])}" if failed else ""))
    return jsonify({"ok": True, "disabled": done, "failed": failed})


@app.delete("/admin/api/users/<username>")
@require(("superadmin",))
def api_del_user(username: str):
    data = body() if request.data else {}
    if store.get_role(username):
        raise ApiError("请先从管理员中移除该账号")
    _account_guard(username, "删除")
    if not _user_exists(username):
        # A disabled account no longer exists in htpasswd; its hash line lives in
        # the archive so it can be restored. Deleting such an account used to
        # fail with "账号不存在" and left the disabled row behind forever.
        archived = store.get_archived(username)
        if archived:
            store.delete_archived_exact(archived["username"])
            store.audit(current_user(), "user", archived["username"],
                        "删除已停用账号（清除存档）")
            return jsonify({"ok": True, "purged": True})
        raise ApiError("账号不存在")
    removed = vs.remove_user(username, before_remove=lambda locked: store.archive_account(
        username, locked, "deleted", str(data.get("reason") or ""), current_user()))
    if not removed:
        raise ApiError("账号不存在")
    store.audit(current_user(), "user", username, "删除账号（可在账户页恢复）")
    return jsonify({"ok": True})


def _account_guard(username: str, action: str) -> None:
    """Common checks for disabling/deleting accounts."""
    actor_role = role_of(current_user())
    if username.lower() == current_user().lower():
        raise ApiError("不能对自己执行" + action, 400)
    target_role = store.get_role(username)
    if target_role in ("admin", "superadmin") and actor_role != "superadmin":
        raise ApiError("只有超级管理员可以" + action + "管理员账号", 403)
    if target_role == "superadmin":
        rows = [a for a in store.list_admins() if a["role"] == "superadmin"]
        if len(rows) <= 1:
            raise ApiError("必须保留至少一个可用的超级管理员", 400)


@app.post("/admin/api/users/<username>/disable")
@require(("admin", "superadmin"))
def api_disable_user(username: str):
    data = body()
    _account_guard(username, "停用")
    _ensure_identity_manage(username)
    reason = str(data.get("reason") or "")
    removed = vs.remove_user(username, before_remove=lambda locked: store.archive_account(
        username, locked, "disabled", reason, current_user()))
    if not removed:
        raise ApiError("账号不存在或已停用")
    store.audit(current_user(), "user", username, "停用账号")
    return jsonify({"ok": True, "state": "disabled"})


@app.post("/admin/api/users/<username>/enable")
@require(("admin", "superadmin"))
def api_enable_user(username: str):
    _account_guard(username, "恢复")
    _ensure_identity_manage(username)
    archived = store.get_archived(username)
    if not archived or archived["state"] != "disabled":
        raise ApiError("该账号没有处于停用状态")
    vs.add_user_line(archived["hash_line"])
    store.drop_archived(username)
    store.audit(current_user(), "user", username, "启用账号")
    return jsonify({"ok": True, "state": "active"})


@app.post("/admin/api/users/<username>/restore")
@require(("superadmin",))
def api_restore_user(username: str):
    from datetime import date

    archived = store.get_archived(username)
    if not archived:
        raise ApiError("没有可恢复的账号记录")
    data = body() if request.data else {}
    new_expiry = str(data.get("expiry") or "").strip()
    meta = store.get_user_meta(archived["username"])
    if new_expiry:
        try:
            date.fromisoformat(new_expiry)
        except ValueError:
            raise ApiError("到期日格式应为 YYYY-MM-DD") from None
        store.set_user_meta(archived["username"], None, None, current_user(), expiry=new_expiry)
        store.audit(current_user(), "account-attr", archived["username"],
                    f"restore with new expiry={new_expiry}")
    elif meta.get("expiry") and meta["expiry"] <= date.today().isoformat():
        raise ApiError("该账号到期日已过，恢复前请提供新的到期日（expiry=YYYY-MM-DD），"
                       "否则会在 15 秒内被到期任务再次停用", 409)
    vs.add_user_line(archived["hash_line"])
    store.drop_archived(username)
    store.audit(current_user(), "user", username, "恢复账号（原密码保留）")
    return jsonify({"ok": True, "state": "active"})


def _user_exists(username: str) -> bool:
    target = str(username or "").strip().lower()
    return bool(target) and any(user.lower() == target for user in vs.list_users())


def _display_name(meta: dict, username: str) -> str:
    return (meta.get((username or "").lower(), {}) or {}).get("display_name", "")


# ------------------------------------------------------- access requests ----
REQUEST_STATES = ("pending", "approved", "rejected", "expired", "revoked")


def _groups_member_map() -> dict[str, list[str]]:
    return {item["name"]: item["members"] for item in groups.list_groups()}


def _access_at(repo: str, user: str, path: str) -> str:
    try:
        sections = vs.authz_sections(repo)
    except Exception:
        return "none"
    return vs.effective_access(sections, user, _groups_member_map(), path or "/")


def _iso_after(seconds: float) -> str:
    from datetime import datetime, timedelta, timezone

    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat(timespec="seconds")


def _parse_when(value: str) -> float | None:
    if not value:
        return None
    from datetime import datetime, timezone

    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.timestamp()


def _sla_pending_seconds() -> float:
    """待审批超时口径（秒），与管理员配置的「审批时效」同一来源。"""
    return store.get_sla_pending_hours() * 3600.0


def _request_payload(row: dict) -> dict:
    item = dict(row)
    meta = store.user_meta_map()
    item["requester_name"] = _display_name(meta, item.get("requester", ""))
    item["decider_name"] = _display_name(meta, item.get("decided_by", ""))
    remaining = None
    when = _parse_when(item.get("expires_at", ""))
    if when:
        remaining = max(0, int(when - time.time()))
    item["remaining_seconds"] = remaining
    created = _parse_when(item.get("created_at") or "")
    item["age_seconds"] = int(max(0.0, time.time() - created)) if created else 0
    item["overdue"] = item.get("state") == "pending" and item["age_seconds"] > _sla_pending_seconds()
    item["assignee_name"] = _display_name(meta, item.get("assignee", ""))
    try:
        item["current_access"] = _access_at(item["repo"], item["requester"], item.get("path") or "/")
    except Exception:
        item["current_access"] = ""
    return item


@app.get("/admin/api/requests")
@require(("viewer", "admin", "superadmin"))
def api_requests():
    scope = (request.args.get("scope") or "mine").strip()
    state = (request.args.get("state") or "").strip()
    if state == "all":
        state = ""
    repo = (request.args.get("repo") or "").strip()
    user = current_user()
    role = role_of(user)
    if scope == "review":
        if role not in ("admin", "superadmin"):
            raise ApiError("没有审批权限", 403)
        allowed = _user_scope(user, role).get("writable")
        rows = store.list_access_requests(state=state, repo=repo, repos=allowed)
    else:
        rows = store.list_access_requests(requester=user, state=state, repo=repo)
    if request.args.get("overdue") == "1":
        deadline = time.time() - _sla_pending_seconds()
        rows = [row for row in rows if row.get("state") == "pending"
                and (_parse_when(row.get("created_at") or "") or 0) < deadline]
    return jsonify({"ok": True, "items": [_request_payload(row) for row in rows]})


@app.post("/admin/api/requests")
@require(("viewer", "admin", "superadmin"))
def api_request_create():
    data = body()
    user = current_user()
    rows = data.get("rows")
    if not isinstance(rows, list) or not rows:
        rows = [{"repo": data.get("repo"), "path": data.get("path"), "access": data.get("access")}]
    if len(rows) > 20:
        raise ApiError("一次最多提交 20 条申请")
    default_days = int(data.get("days") or 0)
    exact_expiry = str(data.get("expires_at") or "").strip()
    reason = str(data.get("reason") or "").strip()[:500]
    batch_id = uuid.uuid4().hex[:12]
    created, errors = [], []
    for row in rows:
        repo = str(row.get("repo") or "").strip()
        path = str(row.get("path") or "/").strip() or "/"
        if not vs.valid_authz_path(path):
            errors.append({"repo": repo, "error": "权限路径不合法：必须以 / 开头，且不能包含换行、方括号、=、;、#"})
            continue
        access = str(row.get("access") or "r").strip()
        if not vs.repo_exists(repo):
            errors.append({"repo": repo, "error": "仓库不存在"})
            continue
        if access not in ("r", "rw"):
            errors.append({"repo": repo, "error": "权限只能是 r 或 rw"})
            continue
        current = _access_at(repo, user, path)
        if current == "readwrite" or (current == "read" and access == "r"):
            errors.append({"repo": repo, "error": "你已经拥有该权限"})
            continue
        if not data.get("allow_missing_path") and not repo_ops.path_exists(repo, path):
            errors.append({"repo": repo,
                           "error": f"路径 {path} 在仓库中不存在；如仍要申请请勾选「路径不存在也申请」"})
            continue
        if store.pending_duplicate(user, repo, path, access):
            errors.append({"repo": repo, "error": "已有相同申请待审批"})
            continue
        days = int(row.get("days") or default_days or 0)
        expires_at = str(row.get("expires_at") or exact_expiry or "").strip()
        if not expires_at:
            days = days or (90 if access == "r" else 30)
            expires_at = _iso_after(days * 86400)
        if (_parse_when(expires_at) or 0) <= time.time():
            errors.append({"repo": repo, "error": "到期时间必须晚于当前时间"})
            continue
        item = store.create_access_request({
            "id": uuid.uuid4().hex[:12],
            "batch_id": batch_id,
            "requester": user,
            "repo": repo,
            "path": path,
            "access": access,
            "reason": reason,
            "expires_at": expires_at,
        })
        store.audit(user, "request-apply", f"{repo}{path}",
                    f"{item['id']}|access={access}|expires={expires_at}|batch={batch_id}")
        created.append(_request_payload(item))
    if not created and errors:
        raise ApiError(errors[0]["error"], 409)
    return jsonify({"ok": True, "items": created, "errors": errors, "batch_id": batch_id})


def _decide_guard(row: dict) -> None:
    if row.get("state") != "pending":
        raise ApiError("该申请已处理", 409)
    if str(row.get("requester", "")).lower() == current_user().lower():
        raise ApiError("不能审批自己的申请", 403)
    assignee = str(row.get("assignee") or "")
    if (assignee and assignee.lower() != current_user().lower()
            and role_of(current_user()) != "superadmin"):
        raise ApiError(f"该申请已转交给 {assignee}，仅接收人可处理", 403)
    _ensure_manage(row["repo"])


def _approval_apply(row: dict, data: dict) -> dict:
    """Validate and apply one approval atomically; raises ApiError on failure."""
    _decide_guard(row)
    if not _user_exists(row["requester"]):
        raise ApiError("申请人账号已不存在", 409)
    missing = _authz_missing_groups(row["repo"])
    if missing:
        raise ApiError("仓库权限配置引用了不存在的组（" + "、".join("@" + m for m in missing) + "），请先修复再批准", 409)
    access = str(data.get("access") or row["access"]).strip()
    if access not in ("r", "rw"):
        raise ApiError("权限不合法")
    if row["access"] == "rw" and access == "rw":
        pass
    elif access == "r" or row["access"] == "r":
        access = "r" if access == "r" else row["access"]  # 只能降级，不能升级
    expires_at = str(data.get("expires_at") or "").strip() or row["expires_at"]
    if (_parse_when(expires_at) or 0) <= time.time():
        raise ApiError("到期时间必须晚于当前时间")
    if not repo_ops.path_exists(row["repo"], row["path"] or "/") and not data.get("allow_missing_path"):
        raise ApiError(f"路径 {row['path']} 在仓库中不存在；如仍要授权请勾选「路径不存在也批准」", 409)
    rid = row["id"]
    if not vs.valid_authz_path(row["path"] or "/"):
        raise ApiError("申请中的路径不合法，需重新提交", 409)
    if not store.claim_request(rid, row.get("assignee") or "", current_user(),
                               role_of(current_user()), "approving"):
        raise ApiError("该申请已被其他人处理或已转交", 409)
    before = {"value": ""}
    try:
        def mutate(sections: dict) -> None:
            rules = sections.setdefault(row["path"] or "/", {})
            before["value"] = rules.get(row["requester"], "")
            rules[row["requester"]] = access
        _mutate_authz_tracked(row["repo"], mutate,
                              f"request {rid} approve {row['requester']}={access}")
    except Exception as exc:
        store.transition_request(rid, "approving", "pending")
        raise ApiError(f"写入权限失败：{str(exc)[:120]}", 500) from exc
    if not store.transition_request(rid, "approving", "approved", decided_by=current_user(),
                                    decided_at=store.now(),
                                    decide_note=str(data.get("note") or "")[:500],
                                    applied_at=store.now(), expires_at=expires_at,
                                    access=access, last_error=""):
        raise ApiError("申请状态已被他人修改", 409)
    store.audit(current_user(), "request-approve", f"{row['repo']}{row['path']}",
                f"{rid}|{row['requester']}|{before['value'] or 'none'}->{access}")
    store.add_notice(row["requester"], "request-approved",
                     "权限申请已批准：@" + row["repo"],
                     f"路径 {row['path']}，权限 {access}，到期 {expires_at}", "#/requests")
    assignee = str(row.get("assignee") or "")
    if assignee and assignee.lower() not in (row["requester"].lower(), current_user().lower()):
        store.add_notice(assignee, "request-decided", "你转交的申请已处理：@" + row["repo"],
                         f"已批准 {row['requester']} 的 {row['path']}", "#/requests")
    return _request_payload(store.get_access_request(rid) or {})


def _reject_apply(row: dict, note: str) -> dict:
    _decide_guard(row)
    if not store.transition_request(row["id"], "pending", "rejected", decided_by=current_user(),
                                    decided_at=store.now(), decide_note=note[:500]):
        raise ApiError("该申请已被其他人处理", 409)
    store.audit(current_user(), "request-reject", f"{row['repo']}{row['path']}",
                f"{row['id']}|{row['requester']}|{note[:200]}")
    store.add_notice(row["requester"], "request-rejected",
                     "权限申请被拒绝：@" + row["repo"], note or "未填写原因", "#/requests")
    assignee = str(row.get("assignee") or "")
    if assignee and assignee.lower() not in (row["requester"].lower(), current_user().lower()):
        store.add_notice(assignee, "request-decided", "你转交的申请已处理：@" + row["repo"],
                         f"已拒绝 {row['requester']} 的 {row['path']}", "#/requests")
    return {"id": row["id"], "state": "rejected"}


@app.post("/admin/api/requests/<rid>/approve")
@require(("admin", "superadmin"))
def api_request_approve(rid: str):
    row = store.get_access_request(rid)
    if not row:
        raise ApiError("申请不存在", 404)
    item = _approval_apply(row, body())
    return jsonify({"ok": True, "item": item})


@app.post("/admin/api/requests/batch/approve")
@require(("admin", "superadmin"))
def api_request_batch_approve():
    data = body()
    ids = [str(item) for item in (data.get("ids") or [])][:100]
    if not ids:
        raise ApiError("请选择要批准的申请")
    shared = {"note": data.get("note"), "access": data.get("access"),
              "expires_at": data.get("expires_at"),
              "allow_missing_path": bool(data.get("allow_missing_path"))}
    results, approved, failed = [], 0, 0
    for rid in ids:
        try:
            row = store.get_access_request(rid)
            if not row:
                raise ApiError("申请不存在", 404)
            _approval_apply(row, shared)
            results.append({"id": rid, "ok": True})
            approved += 1
        except ApiError as exc:
            failed += 1
            results.append({"id": rid, "ok": False, "error": exc.message})
        except Exception as exc:  # one bad row must not abort the batch
            failed += 1
            results.append({"id": rid, "ok": False, "error": str(exc)[:150]})
    store.audit(current_user(), "request-batch-approve", f"{approved} 条",
                f"batch approved={approved} failed={failed}")
    return jsonify({"ok": True, "results": results, "approved": approved, "failed": failed})


@app.post("/admin/api/requests/<rid>/reject")
@require(("admin", "superadmin"))
def api_request_reject(rid: str):
    row = store.get_access_request(rid)
    if not row:
        raise ApiError("申请不存在", 404)
    item = _reject_apply(row, str(body().get("note") or ""))
    return jsonify({"ok": True, "item": item})


@app.post("/admin/api/requests/batch/reject")
@require(("admin", "superadmin"))
def api_request_batch_reject():
    data = body()
    ids = [str(item) for item in (data.get("ids") or [])][:100]
    if not ids:
        raise ApiError("请选择要拒绝的申请")
    note = str(data.get("note") or "").strip()
    results, rejected = [], 0
    for rid in ids:
        try:
            row = store.get_access_request(rid)
            if not row:
                raise ApiError("申请不存在", 404)
            _reject_apply(row, note)
            results.append({"id": rid, "ok": True})
            rejected += 1
        except ApiError as exc:
            results.append({"id": rid, "ok": False, "error": exc.message})
        except Exception as exc:
            results.append({"id": rid, "ok": False, "error": str(exc)[:150]})
    store.audit(current_user(), "request-batch-reject", f"{rejected} 条",
                f"batch rejected={rejected}")
    return jsonify({"ok": True, "results": results, "rejected": rejected})


def _transfer_target_list(row: dict) -> list[dict]:
    targets = []
    for admin in store.list_admins():
        role = admin["role"]
        if role == "superadmin":
            targets.append(admin)
        elif role == "admin" and row["repo"] in (
                _user_scope(admin["username"], "admin").get("writable") or set()):
            targets.append(admin)
    return targets


@app.get("/admin/api/requests/<rid>/transfer-targets")
@require(("admin", "superadmin"))
def api_request_transfer_targets(rid: str):
    row = store.get_access_request(rid)
    if not row:
        raise ApiError("申请不存在", 404)
    if role_of(current_user()) != "superadmin":
        _ensure_manage(row["repo"])
    meta = store.user_meta_map()
    items = []
    for admin in _transfer_target_list(row):
        if admin["username"].lower() == current_user().lower():
            continue
        items.append({"username": admin["username"], "role": admin["role"],
                      "display_name": _display_name(meta, admin["username"])})
    return jsonify({"ok": True, "items": items})


@app.post("/admin/api/requests/<rid>/transfer")
@require(("admin", "superadmin"))
def api_request_transfer(rid: str):
    data = body()
    row = store.get_access_request(rid)
    if not row:
        raise ApiError("申请不存在", 404)
    if row.get("state") != "pending":
        raise ApiError("只能转交待审批的申请", 409)
    if role_of(current_user()) != "superadmin":
        _ensure_manage(row["repo"])
    target = str(data.get("to") or "").strip()
    if not target:
        raise ApiError("请选择接收人")
    target_role = store.get_role(target)
    if target_role not in ("admin", "superadmin"):
        raise ApiError("只能转交给管理员", 409)
    if target.lower() == current_user().lower():
        raise ApiError("不能转交给自己", 409)
    if target_role != "superadmin":
        if row["repo"] not in (_user_scope(target, "admin").get("writable") or set()):
            raise ApiError(f"{target} 不负责该仓库所属组", 409)
    if str(row.get("assignee") or "").lower() == target.lower():
        raise ApiError(f"该申请已在等待 {target} 处理", 409)
    last = _parse_when(row.get("transferred_at") or "")
    if last and time.time() - last < 60:
        raise ApiError("转交过于频繁，请 1 分钟后再试", 429)
    if not store.assign_request(rid, row.get("assignee") or "", target,
                                current_user(), store.now()):
        raise ApiError("该申请已被其他人处理或转交给别人", 409)
    store.audit(current_user(), "request-transfer", f"{row['repo']}{row['path']}",
                f"{rid}|to={target}|{data.get('note') or ''}")
    store.add_notice(target, "request-transfer", "有权限申请转交给你：@" + row["repo"],
                     f"{row['requester']} 申请 {row['path']} {row['access']}", "#/requests")
    return jsonify({"ok": True, "item": _request_payload(store.get_access_request(rid) or {})})


def _request_manager_targets(row: dict) -> list[str]:
    """Prefer the current assignee; fall back to repo managers when it is stale."""
    targets: list[str] = []
    assignee = str(row.get("assignee") or "")
    if assignee:
        role = store.get_role(assignee)
        valid = role == "superadmin" or (
            role == "admin" and row["repo"] in (
                _user_scope(assignee, "admin").get("writable") or set()))
        if valid:
            targets.append(assignee)
    if targets:
        return targets
    for admin in _transfer_target_list(row):
        targets.append(admin["username"])
    return targets


@app.post("/admin/api/requests/<rid>/remind")
@require(("viewer", "admin", "superadmin"))
def api_request_remind(rid: str):
    row = store.get_access_request(rid)
    if not row:
        raise ApiError("申请不存在", 404)
    user = current_user()
    if row["requester"].lower() != user.lower():
        raise ApiError("只能催办自己的申请", 403)
    if row.get("state") != "pending":
        raise ApiError("该申请已处理", 409)
    if store.recent_audit_count(user, "request-remind", 3600) >= 20:
        raise ApiError("催办次数过多，请稍后再试", 429)
    targets = _request_manager_targets(row)
    if not targets:
        raise ApiError("暂时没有可催办的审批人，请联系超级管理员", 409)
    cutoff_epoch = time.time() - 3600
    if not store.mark_reminded(rid, cutoff_epoch):
        raise ApiError("催办过于频繁，请 1 小时后再试", 429)
    for target in targets:
        store.add_notice(target, "request-remind", "权限申请被催办：@" + row["repo"],
                         f"{user} 催办 {row['path']} {row['access']}（提交于 {row['created_at']}）",
                         "#/requests")
    store.audit(user, "request-remind", f"{row['repo']}{row['path']}",
                f"{rid}|notified={len(targets)}")
    return jsonify({"ok": True, "count": len(targets)})


@app.get("/admin/api/requests/stats")
@require(("admin", "superadmin"))
def api_request_stats():
    user = current_user()
    role = role_of(user)
    allowed = _user_scope(user, role).get("writable") if role != "superadmin" else None
    rows = store.list_access_requests(repos=allowed, limit=None)
    pending = [row for row in rows if row.get("state") == "pending"]
    now_ts = time.time()

    def age(row: dict) -> float:
        created = _parse_when(row.get("created_at") or "")
        return max(0.0, now_ts - created) if created else 0.0

    ages = sorted(age(row) for row in pending)
    sla_hours = store.get_sla_pending_hours()
    overdue = [row for row in pending if age(row) > sla_hours * 3600]
    buckets = {"0-8h": 0, "8-24h": 0, "1-3d": 0, ">3d": 0}
    for value in ages:
        if value <= 8 * 3600:
            buckets["0-8h"] += 1
        elif value <= 86400:
            buckets["8-24h"] += 1
        elif value <= 3 * 86400:
            buckets["1-3d"] += 1
        else:
            buckets[">3d"] += 1
    return jsonify({
        "ok": True,
        "pending": len(pending),
        "overdue": len(overdue),
        "sla_pending_hours": sla_hours,
        "avg_wait_seconds": int(sum(ages) / len(ages)) if ages else 0,
        "max_wait_seconds": int(ages[-1]) if ages else 0,
        "buckets": buckets,
    })


@app.post("/admin/api/requests/<rid>/revoke")
@require(("viewer", "admin", "superadmin"))
def api_request_revoke(rid: str):
    data = body()
    row = store.get_access_request(rid)
    if not row:
        raise ApiError("申请不存在", 404)
    user = current_user()
    role = role_of(user)
    reason = str(data.get("reason") or "")[:500]
    if row["state"] == "pending":
        if row["requester"].lower() != user.lower():
            raise ApiError("只能撤回自己的申请", 403)
        if not store.transition_request(rid, "pending", "revoked",
                                        revoked_at=store.now(), revoke_reason=reason):
            raise ApiError("该申请已被其他人处理", 409)
        store.audit(user, "request-revoke", f"{row['repo']}{row['path']}", f"{rid}|withdraw")
        return jsonify({"ok": True})
    if row["state"] != "approved":
        raise ApiError("该申请不在可撤销状态", 409)
    if role != "superadmin":
        _ensure_manage(row["repo"])
    path = row["path"] or "/"
    if not vs.valid_authz_path(path):
        raise ApiError("申请中的路径不合法，无法撤销，请人工处理", 409)
    if not store.transition_request(rid, "approved", "revoking"):
        raise ApiError("该申请已被其他人处理", 409)
    status = {"removed": False, "conflict": False}

    def mutate(sections: dict) -> None:
        rules = sections.get(path, {})
        if rules.get(row["requester"]) == row["access"]:
            rules.pop(row["requester"], None)
            status["removed"] = True
            if not rules:
                sections.pop(path, None)
        else:
            status["conflict"] = True

    try:
        _mutate_authz_tracked(row["repo"], mutate, f"request {rid} revoke {row['requester']}")
    except Exception as exc:
        store.transition_request(rid, "revoking", "approved")
        raise ApiError(f"撤销失败，已恢复为已批准状态：{str(exc)[:120]}", 500) from exc
    if status["conflict"]:
        store.transition_request(rid, "revoking", "approved",
                                 last_error="规则已被修改，需人工复核")
        store.audit(user, "request-revoke", f"{row['repo']}{path}",
                    f"{rid}|conflict current={_access_at(row['repo'], row['requester'], path)} expected={row['access']}",
                    "warn")
        for admin in store.list_admins():
            if admin["role"] in ("admin", "superadmin"):
                store.add_notice(admin["username"], "request-conflict",
                                 "撤销权限时规则已被修改：" + row["repo"],
                                 f"{row['requester']} 的 {path} 规则与申请值不一致，需人工复核", "#/requests")
        raise ApiError("规则已被他人修改，撤销未执行；已恢复为已批准状态并通知管理员复核", 409)
    if not store.transition_request(rid, "revoking", "revoked",
                                    revoked_at=store.now(), revoke_reason=reason):
        store.audit(user, "request-revoke", f"{row['repo']}{path}",
                    f"{rid}|状态终态写入失败", "warn")
    store.audit(user, "request-revoke", f"{row['repo']}{path}",
                f"{rid}|{row['requester']}|{reason}")
    store.add_notice(row["requester"], "request-revoked",
                     "权限已被撤销：@" + row["repo"], reason or "管理员撤销了该权限", "#/requests")
    return jsonify({"ok": True})


@app.get("/admin/api/me/notices")
@require(("viewer", "admin", "superadmin"))
def api_my_notices():
    user = current_user()
    state = (request.args.get("state") or "all").strip()
    if state not in ("all", "unread", "read"):
        state = "all"
    limit = max(1, min(_int_arg("size", 100), 300))
    offset = max(0, _int_arg("offset", 0))
    counts = store.notice_counts(user)
    return jsonify({"ok": True, "items": store.list_notices(user, state, limit, offset),
                    "unread": counts["unread"], "total": store.count_notices(user, state),
                    "all_total": counts["total"], "state": state,
                    "limit": limit, "offset": offset})


@app.delete("/admin/api/me/notices/read")
@require(("viewer", "admin", "superadmin"))
def api_clear_read_notices():
    user = current_user()
    removed = store.clear_read_notices(user)
    return jsonify({"ok": True, "removed": removed, **store.notice_counts(user)})


@app.delete("/admin/api/me/notices/<notice_id>")
@require(("viewer", "admin", "superadmin"))
def api_delete_notice(notice_id: str):
    if not store.delete_notice(current_user(), notice_id):
        raise ApiError("通知不存在", 404)
    return jsonify({"ok": True, **store.notice_counts(current_user())})


@app.post("/admin/api/me/notices/bulk")
@require(("viewer", "admin", "superadmin"))
def api_me_notices_bulk():
    data = body()
    action = str(data.get("action") or "read").strip()
    if action not in ("read", "unread"):
        raise ApiError("action 只能是 read 或 unread", 400)
    ids = data.get("ids")
    if not isinstance(ids, list) or not ids:
        raise ApiError("请选择通知", 400)
    changed = store.mark_notices(current_user(), ids, unread=(action == "unread"))
    return jsonify({"ok": True, "changed": changed, "action": action})


@app.post("/admin/api/me/notices/read")
@require(("viewer", "admin", "superadmin"))
def api_read_notices():
    data = body()
    user = current_user()
    changed = store.mark_notice_read(user, str(data.get("id") or ""))
    return jsonify({"ok": True, "changed": changed, "unread": store.unread_notice_count(user)})


def _repo_admins(repo: str) -> list[str]:
    repo_groups = {group.lower() for group in _repo_group_set(repo, store.repo_group_map())}
    targets = []
    for admin in store.list_admins():
        role = admin.get("role")
        if role == "superadmin":
            targets.append(admin["username"])
        elif role == "admin":
            groups = {str(item).lower() for item in (admin.get("groups") or [])}
            if groups & repo_groups:
                targets.append(admin["username"])
    return targets


def _expiry_targets(row: dict) -> list[str]:
    targets = {row.get("requester") or "", row.get("decided_by") or ""}
    owner = str(store.get_user_meta(row.get("requester") or "").get("owner") or "").strip()
    if owner:
        targets.add(owner)
    targets.update(_repo_admins(row.get("repo") or ""))
    return [item for item in targets if item]


REMINDER_KEY = "reminder:expiring"
DEFAULT_REMINDER = {"window": 30, "t7": True, "t1": True}


def _reminder_settings() -> dict:
    settings = dict(DEFAULT_REMINDER)
    try:
        raw = store.get_meta(REMINDER_KEY, "") or ""
        if raw:
            saved = json.loads(raw)
            if isinstance(saved, dict):
                if "window" in saved:
                    settings["window"] = max(1, min(int(saved["window"]), 180))
                settings["t7"] = bool(saved.get("t7", True))
                settings["t1"] = bool(saved.get("t1", True))
    except Exception:
        pass
    return settings


def _expiring_requests(user: str, days: int = 30) -> list[dict]:
    out = []
    now = time.time()
    for row in store.list_access_requests(requester=user, state="approved", limit=None):
        when = _parse_when(row.get("expires_at") or "")
        if not when:
            continue
        days_left = (when - now) / 86400
        if 0 <= days_left <= days:
            out.append({"id": row["id"], "repo": row["repo"], "path": row.get("path") or "/",
                        "access": row.get("access"), "expires_at": row.get("expires_at"),
                        "days_left": round(days_left, 1)})
    out.sort(key=lambda item: item["expires_at"])
    return out


def _remind_expiring_permissions() -> int:
    """T-7 / T-1 reminders for approved permissions, once per threshold."""
    now = time.time()
    reminded = 0
    for row in store.list_access_requests(state="approved", limit=None):
        when = _parse_when(row.get("expires_at") or "")
        if not when:
            continue
        days_left = (when - now) / 86400
        targets = _expiry_targets(row)
        reminder_flags = _reminder_settings()
        thresholds = []
        if reminder_flags.get("t1", True) and 0 < days_left <= 1 and not row.get("remind1_at"):
            thresholds.append(1)
        elif reminder_flags.get("t7", True) and 1 < days_left <= 7 and not row.get("remind7_at"):
            thresholds.append(7)
        if not thresholds:
            continue
        threshold = thresholds[0]
        if not store.mark_request_reminded(row["id"], threshold):
            continue
        hours_left = round(days_left * 24)
        title = ("权限即将到期：" + row["repo"] +
                 ("（明天）" if threshold == 1 else "（7 天内）"))
        body = (f"{row.get('requester')} 的 {row.get('path') or '/'} {row.get('access')} 权限"
                f"将于 {row.get('expires_at')} 到期（约 {hours_left} 小时）；"
                f"可在「个人中心 / 权限申请」一键续期")
        for target in targets:
            store.add_notice(target, "request-expiring", title, body, "#/me")
        store.audit("system", "request-expiring", f"{row['repo']}{row.get('path') or '/'}",
                    f"{row['id']}|T-{threshold}|notified={len(targets)}")
        reminded += 1
    return reminded


@app.post("/admin/api/maintenance/remind-expiring")
@require(("superadmin",))
def api_remind_expiring():
    count = _remind_expiring_permissions()
    return jsonify({"ok": True, "reminded": count})


@app.post("/admin/api/requests/<rid>/renew")
@require(("viewer", "admin", "superadmin"))
def api_request_renew(rid: str):
    from datetime import date, timedelta

    data = body()
    days = max(1, min(int(data.get("days") or 30), 3650))
    row = store.get_access_request(rid)
    if not row:
        raise ApiError("申请不存在", 404)
    if row.get("state") != "approved":
        raise ApiError("只有已生效的权限可以续期", 409)
    actor = current_user()
    role = role_of(actor)
    direct = bool(data.get("direct")) or role == "superadmin"
    can_direct = role == "superadmin"
    if role == "admin":
        try:
            _ensure_manage(row["repo"])
            can_direct = True
        except ApiError:
            can_direct = False
    if actor.lower() != str(row.get("requester") or "").lower() and not can_direct:
        raise ApiError("无权续期他人的申请", 403)
    if direct and can_direct:
        expiry = (date.today() + timedelta(days=days)).isoformat()
        if not store.update_request_if_state(rid, "approved", expires_at=expiry, last_error=""):
            raise ApiError("申请状态已变化，请刷新后重试", 409)
        store.audit(actor, "request-renew", f"{row['repo']}{row.get('path') or '/'}",
                    f"{rid}|direct|{days}d|expires={expiry}")
        for target in _expiry_targets(row):
            if target.lower() != actor.lower():
                store.add_notice(target, "request-renewed", "权限已续期：" + row["repo"],
                                 f"{row.get('requester')} 的 {row.get('path') or '/'} 权限延长到 {expiry}",
                                 "#/me")
        return jsonify({"ok": True, "mode": "direct", "expires_at": expiry,
                        "request": store.get_access_request(rid)})
    # requester path: create a prefilled pending request instead of extending silently
    new_id = uuid.uuid4().hex[:12]
    store.create_access_request({
        "id": new_id, "requester": actor, "repo": row["repo"],
        "path": row.get("path") or "/", "access": row.get("access") or "r",
        "reason": f"续期申请（原单 {rid}，{days} 天）：{row.get('reason') or ''}".strip(),
        "state": "pending", "expires_at": "",
    })
    store.audit(actor, "request-renew", f"{row['repo']}{row.get('path') or '/'}",
                f"{rid}|request|{days}d|new={new_id}")
    for target in _request_manager_targets(row):
        store.add_notice(target, "request-renew-request", "收到权限续期申请：" + row["repo"],
                         f"{actor} 申请续期 {row.get('path') or '/'} {row.get('access')} {days} 天",
                         "#/requests?tab=review")
    return jsonify({"ok": True, "mode": "request", "request_id": new_id,
                    "expiring": _expiring_requests(actor)})


# ------------------------------------------------------- high-risk review --
SENSITIVITY_LEVELS = ("normal", "sensitive", "critical")


def _sensitivity_map() -> dict:
    try:
        data = json.loads(store.get_meta("repo_sensitivity", "{}") or "{}")
    except ValueError:
        data = {}
    return data if isinstance(data, dict) else {}


def _repo_sensitivity(name: str) -> dict:
    info = _sensitivity_map().get(name) or {}
    level = info.get("level") if info.get("level") in SENSITIVITY_LEVELS else "normal"
    return {"level": level, "reason": info.get("reason") or "",
            "at": info.get("at") or "", "by": info.get("by") or ""}


@app.get("/admin/api/repos/<name>/sensitivity")
@require(("viewer", "admin", "superadmin"))
def api_repo_sensitivity_get(name: str):
    if not vs.repo_exists(name):
        raise ApiError("仓库不存在", 404)
    _ensure_visible(name)
    return jsonify({"ok": True, **_repo_sensitivity(name)})


@app.put("/admin/api/repos/<name>/sensitivity")
@require(("superadmin",))
def api_repo_sensitivity_put(name: str):
    if not vs.repo_exists(name):
        raise ApiError("仓库不存在", 404)
    data = body()
    level = str(data.get("level") or "normal").strip()
    if level not in SENSITIVITY_LEVELS:
        raise ApiError("级别只能是 normal/sensitive/critical")
    reason = str(data.get("reason") or "")[:200]
    mapping = _sensitivity_map()
    mapping[name] = {"level": level, "reason": reason, "at": store.now(),
                     "by": current_user()}
    store.set_meta("repo_sensitivity", json.dumps(mapping, ensure_ascii=False))
    store.audit(current_user(), "repo-sensitivity", name, level + (" " + reason if reason else ""))
    return jsonify({"ok": True, **_repo_sensitivity(name)})


HIGHRISK_KINDS = ("purge", "dump", "hook", "restore", "grant")
_SHARED_AUTHZ_GROUPS = {"administrator", "engineer", "hardware", "software"}

HIGHRISK_DEFAULT = ["purge", "dump", "hook", "restore"]
HIGHRISK_TTL_HOURS = 24
HIGHRISK_LINK_TTL = 3600


def _highrisk_config() -> list[str]:
    try:
        value = json.loads(store.get_meta("highrisk_enforced", "") or "null")
    except ValueError:
        value = None
    if not isinstance(value, list):
        value = list(HIGHRISK_DEFAULT)
    return [item for item in value if item in HIGHRISK_KINDS]


def _highrisk_approvers(requester: str) -> list[str]:
    supers = [row["username"] for row in store.list_admins() if row["role"] == "superadmin"]
    return [name for name in supers if name.lower() != requester.lower()]


def _highrisk_raise(kind: str, repo: str, target: str, payload: dict, reason: str,
                    force: bool = False) -> None:
    """Create (or reuse) a pending review and block the direct operation with 409."""
    if kind not in _highrisk_config() and not force:
        return
    actor = current_user()
    approvers = _highrisk_approvers(actor)
    if not approvers:
        raise ApiError("高危操作需要另一名超级管理员复核，但当前没有可用复核人", 409)
    existing = next((row for row in store.list_highrisk("pending", 200)
                     if row["kind"] == kind and row["repo"] == repo
                     and row["target"] == target
                     and str(row["requester"]).lower() == actor.lower()), None)
    if existing:
        rid = existing["id"]
    else:
        rid = uuid.uuid4().hex[:12]
        store.create_highrisk({"id": rid, "kind": kind, "repo": repo, "target": target,
                               "payload": payload, "reason": reason[:300], "requester": actor})
        title = {"purge": "彻底删除回收站仓库", "dump": "导出源码 dump",
                 "hook": "修改仓库钩子", "restore": "恢复备份覆盖线上",
                 "grant": "敏感仓库授权"}[kind]
        body = f"{actor} 请求对 {repo or target} 执行「{title}」；原因：{reason or '未填写'}"
        for approver in approvers:
            store.add_notice(approver, "highrisk-request", "高危操作待复核", body, "#/highrisk")
        store.audit(actor, "highrisk-request", f"{kind}:{repo or target}",
                    json.dumps({"id": rid, "payload": payload}, ensure_ascii=False)[:1000], "warn")
    raise ApiError("高危操作需双人复核：已提交复核单 " + rid + "，请到「高危复核」页等待另一名超级管理员确认", 409)


def _execute_highrisk(row: dict, actor: str) -> dict:
    kind, payload = row["kind"], json.loads(row.get("payload") or "{}")
    result = {"kind": kind}
    if kind == "purge":
        record = next((item for item in store.list_recycle() if item["id"] == row["target"]), None)
        store.purge_from_recycle(row["target"])
        if record:
            store.delete_repo_requests(record.get("name", ""))
        store.audit(actor, "purge", row["target"], "highrisk=" + row["id"])
        result["purged"] = row["target"]
    elif kind == "hook":
        repo_ops.hook_write(row["repo"], row["target"], payload.get("content") or "",
                            bool(payload.get("enabled")))
        import hashlib
        digest = hashlib.sha256((payload.get("content") or "").encode("utf-8", "replace")).hexdigest()[:16]
        store.audit(actor, "hook", f"{row['repo']}:{row['target']}",
                    f"highrisk={row['id']} bytes={len(payload.get('content') or '')} sha256={digest}")
        result["hook"] = row["target"]
    elif kind == "dump":
        token = uuid.uuid4().hex + uuid.uuid4().hex
        if not store.transition_highrisk(row["id"], "approved", "approved",
                                         token=token, token_expires=time.time() + HIGHRISK_LINK_TTL,
                                         executed_at=store.now()):
            raise ApiError("复核单状态已变化", 409)
        store.add_notice(row["requester"], "highrisk-approved", "导出复核已通过：" + row["repo"],
                         f"一次性下载链接 {HIGHRISK_LINK_TTL // 60} 分钟内有效："
                         f"/admin/api/highrisk/download/{token}", "#/highrisk")
        result["download_token"] = token
        result["expires_in"] = HIGHRISK_LINK_TTL
    elif kind == "grant":
        repo = row.get("repo") or ""
        if not vs.repo_exists(repo):
            raise ApiError("仓库不存在", 404)
        path = str(payload.get("path") or "/")
        account = str(payload.get("account") or "")
        access = str(payload.get("access") or "rw")
        if not account:
            raise ApiError("授权账号缺失")
        sections = vs.parse_authz(vs.read_authz(repo))
        sections.setdefault(path, {})[account] = access
        _write_authz_tracked(repo, vs.render_authz(sections),
                             f"sensitive grant {path} {account}={access} (review {row['id']})")
        store.audit(actor, "authz", repo,
                    f"sensitive-grant {path} {account}={access} highrisk={row['id']}")
        _invalidate_visibility()
        result["granted"] = {"repo": repo, "path": path, "account": account, "access": access}
    else:
        bid = row["target"]
        target_name = str(payload.get("name") or "")
        record = next((item for item in store.list_backups() if item["id"] == bid), None)
        if not record:
            raise ApiError("备份不存在", 404)
        if not valid_name(target_name):
            raise ApiError("目标仓库名不合法")
        restored = _restore_backup_record(record, target_name, actor)
        result["restored"] = restored["repo"]
        result["restore_report"] = restored["restore_report"]
    return result


@app.get("/admin/api/highrisk/config")
@require(("superadmin",))
def api_highrisk_config_get():
    return jsonify({"ok": True, "enforced": _highrisk_config(),
                    "kinds": list(HIGHRISK_KINDS), "default": list(HIGHRISK_DEFAULT),
                    "ttl_hours": HIGHRISK_TTL_HOURS})


@app.put("/admin/api/highrisk/config")
@require(("superadmin",))
def api_highrisk_config_put():
    data = body()
    enforced = [str(item) for item in (data.get("enforced") or [])
                if str(item) in HIGHRISK_KINDS]
    store.set_meta("highrisk_enforced", json.dumps(enforced, ensure_ascii=False))
    store.audit(current_user(), "highrisk-config", "enforced", ",".join(enforced) or "(none)")
    return jsonify({"ok": True, "enforced": enforced})


@app.get("/admin/api/highrisk")
@require(("superadmin",))
def api_highrisk_list():
    state = str(request.args.get("state") or "").strip()
    rows = store.list_highrisk(state, 100)
    now = time.time()
    for row in rows:
        created = _parse_when(row.get("created_at") or "")
        row["expires_in"] = max(0, int(created + HIGHRISK_TTL_HOURS * 3600 - now)) if created else 0
        row["can_approve"] = (row["state"] == "pending"
                              and str(row["requester"]).lower() != current_user().lower())
    return jsonify({"ok": True, "items": rows, "enforced": _highrisk_config()})


@app.post("/admin/api/highrisk/<rid>/approve")
@require(("superadmin",))
def api_highrisk_approve(rid: str):
    row = store.get_highrisk(rid)
    if not row:
        raise ApiError("复核单不存在", 404)
    if row["state"] != "pending":
        raise ApiError("该复核单已处理（" + row["state"] + "）", 409)
    actor = current_user()
    if str(row["requester"]).lower() == actor.lower():
        raise ApiError("不能复核自己发起的高危操作", 403)
    note = str(body().get("note") or "")[:300]
    if not store.transition_highrisk(rid, "pending", "approved", decided_by=actor,
                                     decided_at=store.now(), decide_note=note):
        raise ApiError("复核单状态已变化，请刷新", 409)
    # approval state is now 'approved'; execute except dump (token minted inside)
    refreshed = store.get_highrisk(rid) or row
    try:
        result = _execute_highrisk(refreshed, actor)
    except Exception as exc:
        store.transition_highrisk(rid, "approved", "failed", last_error=str(exc)[:300])
        store.add_notice(row["requester"], "highrisk-failed", "高危操作执行失败", str(exc)[:300], "#/highrisk")
        store.audit(actor, "highrisk-approve", f"{row['kind']}:{row['repo'] or row['target']}",
                    f"{rid}|failed:{str(exc)[:160]}", "error")
        raise ApiError("复核已通过但执行失败：" + str(exc)[:160], 500) from exc
    store.add_notice(row["requester"], "highrisk-approved",
                     "高危操作复核通过：" + (row["repo"] or row["target"]),
                     f"执行人 {actor}；备注 {note or '无'}", "#/highrisk")
    store.audit(actor, "highrisk-approve", f"{row['kind']}:{row['repo'] or row['target']}",
                json.dumps({"id": rid, "result": result}, ensure_ascii=False)[:1000])
    return jsonify({"ok": True, "result": result, "request": store.get_highrisk(rid)})


@app.post("/admin/api/highrisk/<rid>/cancel")
@require(("superadmin",))
def api_highrisk_cancel(rid: str):
    row = store.get_highrisk(rid)
    if not row:
        raise ApiError("复核单不存在", 404)
    if row["state"] != "pending":
        raise ApiError("只有待复核的单可以取消", 409)
    actor = current_user()
    if str(row["requester"]).lower() != actor.lower():
        raise ApiError("只能取消自己发起的复核单", 403)
    if not store.transition_highrisk(rid, "pending", "cancelled",
                                     decided_by=actor, decided_at=store.now()):
        raise ApiError("复核单状态已变化", 409)
    for approver in _highrisk_approvers(actor):
        store.add_notice(approver, "highrisk-cancelled",
                         "高危复核已被发起人取消", (row.get("repo") or row.get("target") or ""), "#/highrisk")
    store.audit(actor, "highrisk-cancel", f"{row['kind']}:{row.get('repo') or row.get('target')}", rid)
    return jsonify({"ok": True})


@app.post("/admin/api/highrisk/<rid>/reject")
@require(("superadmin",))
def api_highrisk_reject(rid: str):
    row = store.get_highrisk(rid)
    if not row:
        raise ApiError("复核单不存在", 404)
    if row["state"] != "pending":
        raise ApiError("该复核单已处理", 409)
    actor = current_user()
    if str(row["requester"]).lower() == actor.lower():
        raise ApiError("不能复核自己发起的高危操作", 403)
    note = str(body().get("note") or "")[:300]
    if not store.transition_highrisk(rid, "pending", "rejected", decided_by=actor,
                                     decided_at=store.now(), decide_note=note):
        raise ApiError("复核单状态已变化", 409)
    store.add_notice(row["requester"], "highrisk-rejected",
                     "高危操作被拒绝：" + (row["repo"] or row["target"]),
                     f"{actor}：{note or '无备注'}", "#/highrisk")
    store.audit(actor, "highrisk-reject", f"{row['kind']}:{row['repo'] or row['target']}",
                f"{rid}|{note}")
    return jsonify({"ok": True})


@app.get("/admin/api/highrisk/download/<token>")
@require(("admin", "superadmin"))
def api_highrisk_download(token: str):
    row = store.consume_highrisk_token(token, current_user()) if False else None
    pending = None
    with store.connect() as conn:
        pending = conn.execute("SELECT * FROM highrisk_request WHERE token = ?", (token,)).fetchone()
    if not pending:
        raise ApiError("下载链接不存在或已使用", 410)
    pending = dict(pending)
    actor = current_user()
    if (str(pending["requester"]).lower() != actor.lower()
            and str(pending.get("decided_by") or "").lower() != actor.lower()
            and role_of(actor) != "superadmin"):
        raise ApiError("无权使用该下载链接", 403)
    consumed = store.consume_highrisk_token(token, actor)
    if not consumed:
        raise ApiError("下载链接已使用或已过期", 410)
    repo = consumed["repo"]
    if not vs.repo_exists(repo):
        raise ApiError("仓库不存在", 404)
    proc = subprocess.Popen([config.SVNADMIN, "dump", vs.repo_path(repo)],
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))

    def generate():
        try:
            while True:
                chunk = proc.stdout.read(65536)
                if not chunk:
                    break
                yield chunk
        finally:
            try:
                proc.terminate()
            except Exception:
                pass

    store.audit(actor, "highrisk-download", repo, "token=" + token[:12])
    headers = {"Content-Disposition": _attachment_header(repo + ".dump")}
    return Response(stream_with_context(generate()), mimetype="application/octet-stream",
                    headers=headers)


def expire_access_requests() -> int:
    """Revoke approved permissions whose deadline passed; never touch edited rules."""
    expired = 0
    for row in store.due_access_requests():
        rid, repo, path, user = row["id"], row["repo"], row["path"] or "/", row["requester"]
        if not vs.valid_authz_path(path):
            continue
        if not store.transition_request(rid, "approved", "expiring"):
            continue  # revoked/rejected concurrently — that path already cleaned up
        if not vs.repo_exists(repo):
            store.transition_request(rid, "expiring", "expired",
                                     revoked_at=store.now(), last_error="仓库已不存在")
            expired += 1
            continue
        status = {"removed": False, "conflict": False}

        def mutate(sections: dict) -> None:
            rules = sections.get(path, {})
            if rules.get(user) == row["access"]:
                rules.pop(user, None)
                status["removed"] = True
                if not rules:
                    sections.pop(path, None)
            else:
                status["conflict"] = True

        try:
            _mutate_authz_tracked(repo, mutate, f"request {rid} expire")
        except Exception:
            store.transition_request(rid, "expiring", "approved")
            logging.exception("expire request %s failed; will retry", rid)
            continue
        if status["removed"]:
            store.transition_request(rid, "expiring", "expired", revoked_at=store.now())
            store.audit("system", "request-expire", f"{repo}{path}",
                        f"{rid}|{user}|{row['access']}")
            store.add_notice(user, "request-expired", "权限已到期：" + repo,
                             f"{path} 的 {row['access']} 权限已自动回收", "#/requests")
            if row.get("decided_by"):
                store.add_notice(row["decided_by"], "request-expired-info",
                                 "申请到期已回收：" + repo,
                                 f"{user} 的 {path} 权限已回收", "#/requests")
            expired += 1
        else:
            current = _access_at(repo, user, path)
            store.transition_request(rid, "expiring", "approved",
                                     last_error="规则已被修改，需人工复核")
            store.audit("system", "request-expire", f"{repo}{path}",
                        f"{rid}|conflict current={current} expected={row['access']}", "warn")
            if "需人工复核" not in str(row.get("last_error") or ""):
                for admin in store.list_admins():
                    if admin["role"] in ("admin", "superadmin"):
                        store.add_notice(admin["username"], "request-conflict",
                                         "到期权限规则被修改：" + repo,
                                         f"{user} 的 {path} 规则当前为 {current}，申请值为 {row['access']}，需人工复核",
                                         "#/requests")
    return expired


def remind_overdue_requests() -> int:
    """Notify approvers once when a pending request has waited past the configured limit."""
    hours = store.get_sla_pending_hours()
    deadline = hours * 3600
    reminded = 0
    for row in store.list_access_requests(state="pending", limit=None):
        if row.get("reminded_at"):
            continue
        created = _parse_when(row.get("created_at") or "")
        if not created or time.time() - created < deadline:
            continue
        if not store.update_request_if_state(row["id"], "pending", reminded_at=store.now()):
            continue
        targets = _request_manager_targets(row)
        for target in targets:
            store.add_notice(target, "request-overdue",
                             f"权限申请已超过 {hours} 小时待审批：@" + row["repo"],
                             f"{row['requester']} 申请 {row['path']} {row['access']}，提交于 {row['created_at']}",
                             "#/requests?tab=review")
        store.audit("system", "request-overdue", f"{row['repo']}{row['path']}",
                    f"{row['id']}|waited>{hours}h|notified={len(targets)}", "warn")
        reminded += 1
    return reminded


def _request_expiry_loop() -> None:
    time.sleep(5)
    while True:
        try:
            store.recover_stuck_requests()
            store.prune_owner_changes(30)
            expire_access_requests()
            remind_overdue_requests()
            _remind_expiring_permissions()
            for expired in store.expire_highrisk_pending(HIGHRISK_TTL_HOURS):
                store.add_notice(expired['requester'], 'highrisk-expired',
                                 '高危复核超时作废：' + (expired.get('repo') or expired.get('target') or ''),
                                 '24 小时内未获另一名超级管理员确认，已自动作废', '#/highrisk')
                store.audit('system', 'highrisk-expire', expired['id'], 'timeout')
            _remind_expiring_accounts()
            expire_due_accounts()
        except Exception:
            logging.exception("access request background task failed")
        time.sleep(15)


ACCOUNT_KINDS = ("internal", "external")
KIND_ALIASES = {"external": "external", "outsource": "external", "contractor": "external", "外部": "external",
                "internal": "internal", "内部": "internal"}


def _normalize_kind(value: str) -> str:
    return KIND_ALIASES.get(str(value or "").strip().lower(), "")


def _account_meta_payload(username: str) -> dict:
    info = store.get_user_meta(username)
    return {
        "kind": info.get("kind", ""),
        "expiry": info.get("expiry", ""),
        "owner": info.get("owner", ""),
        "auto_internal": bool(info.get("auto_internal") or 0),
        "display_name": info.get("display_name", ""),
    }


def _direct_authz_rules(username: str, allowed: set[str] | None = None) -> list[dict]:
    rows: list[dict] = []
    for name in vs.list_repo_names():
        if allowed is not None and name not in allowed:
            continue
        try:
            sections = vs.authz_sections(name)
        except Exception:
            continue
        for path, rules in sections.items():
            for account, access in rules.items():
                if account.lower() == username.lower():
                    rows.append({"repo": name, "path": path, "access": access})
    return rows


def _normalize_access_word(value: str) -> str:
    return {"read": "r", "readwrite": "rw", "r": "r", "rw": "rw",
            "none": "none", "": "none"}.get(str(value or "").strip().lower(),
                                            str(value or "none"))


def _template_sources() -> dict[str, list[str]]:
    """模板根下每个模板目录的顶层条目（目录名 -> 顶层名称列表）。"""
    templates: dict[str, list[str]] = {}
    for root in getattr(config, "TEMPLATE_DIRS", []) or []:
        try:
            if not os.path.isdir(root):
                continue
            for name in sorted(os.listdir(root)):
                path = os.path.join(root, name)
                if os.path.isdir(path):
                    templates.setdefault(name, sorted(os.listdir(path))[:200])
        except OSError:
            continue
    return templates


def _template_drift_compare(template_entries: list[str],
                            repo_entries: list[str]) -> dict:
    template_set = {str(item).strip() for item in template_entries if str(item).strip()}
    repo_set = {str(item).strip() for item in repo_entries if str(item).strip()}
    common = sorted(template_set & repo_set)
    missing = sorted(template_set - repo_set)
    extra = sorted(repo_set - template_set)
    score = round(len(common) * 100.0 / max(1, len(template_set)), 1)
    return {"template_entries": sorted(template_set), "repo_entries": sorted(repo_set),
            "common": common, "missing": missing, "extra": extra, "score": score}


def _group_impact(group_name: str, account: str,
                  allowed: set[str] | None = None) -> dict:
    """只读：把账号加入某组后，会新增/升级哪些仓库路径权限。"""
    group_name = str(group_name or "").strip()
    account = str(account or "").strip()
    group = next((item for item in groups.list_groups()
                  if str(item.get("name")) == group_name), None)
    if not group:
        raise ApiError("分组不存在", 404)
    if not account:
        raise ApiError("请填写要预览的账户", 400)
    before_map = {item["name"]: item["members"] for item in groups.list_groups()}
    after_map = dict(before_map)
    members = list(before_map.get(group_name) or [])
    if not any(m.lower() == account.lower() for m in members):
        members.append(account)
    after_map[group_name] = members
    items = []
    for repo in vs.list_repo_names():
        if allowed is not None and repo not in allowed:
            continue
        try:
            sections = vs.authz_sections(repo)
        except Exception:
            continue
        for path in sorted(set(sections) | {"/"}):
            before = _normalize_access_word(
                vs.effective_access(sections, account, before_map, path))
            after = _normalize_access_word(
                vs.effective_access(sections, account, after_map, path))
            if before == after:
                continue
            if after == "none":
                continue
            items.append({"repo": repo, "path": path, "before": before, "after": after})
    new_repos = sorted({item["repo"] for item in items if item["before"] == "none"})
    upgrades = sorted({item["repo"] for item in items if item["before"] != "none"})
    return {"group": group_name, "account": account, "items": items,
            "new_repos": new_repos, "upgrade_repos": upgrades,
            "already_member": any(m.lower() == account.lower()
                                  for m in (before_map.get(group_name) or []))}


def _group_memberships(username: str) -> list[str]:
    return [group["name"] for group in groups.list_groups()
            if username.lower() in {member.lower() for member in group["members"]}]


def _scope_group_names(allowed: set[str] | None) -> set[str]:
    """Groups referenced by the repositories inside an administrator's scope."""
    if allowed is None:
        return set(groups.group_names())
    names: set[str] = set()
    explicit = store.repo_group_map()
    for repo in allowed:
        try:
            names |= _repo_group_set(repo, explicit)
        except Exception:
            continue
    return names


def _notify_access_change(repo: str, path: str, account: str, action_text: str,
                          actor: str) -> int:
    """给订阅了该仓库/路径的账户发一条权限变更通知（失败不影响主流程）。"""
    sent = 0
    for subscriber in store.access_subscribers(repo, path):
        if subscriber.lower() == str(actor or "").lower():
            continue
        try:
            store.add_notice(
                subscriber, "access-change", f"{repo} 权限变更",
                f"{account} 在 {path} 被{action_text}（操作者 {actor}）",
                "#/repos/" + repo)
            sent += 1
        except Exception:
            logging.exception("access change notice failed for %s", subscriber)
    return sent


def _apply_rule_action(username: str, rule: dict, mode: str, target: str, reason: str,
                       allowed: set[str] | None = None) -> dict:
    """Revoke or transfer one direct rule; idempotent when the rule is already gone."""
    repo = str(rule.get("repo") or "").strip()
    path = str(rule.get("path") or "/").strip() or "/"
    item = {"repo": repo, "path": path, "access": "", "mode": mode,
            "target": target, "ok": False, "error": ""}
    if allowed is not None and repo not in allowed:
        item["error"] = "该仓库不在你负责的组内"
        return item
    if not vs.repo_exists(repo):
        item["error"] = "仓库不存在"
        return item
    if not vs.valid_authz_path(path):
        item["error"] = "路径不合法"
        return item
    rules_now = (vs.authz_sections(repo).get(path) or {})
    current = rules_now.get(username)
    if current is None:
        item["ok"] = True
        item["changed"] = False  # already absent — idempotent success
        item["note"] = "规则已不存在（视为已完成）"
        return item
    item["access"] = current
    result = {"changed": False}

    def mutate(sections: dict) -> None:
        rules = sections.get(path, {})
        if username in rules:
            if mode == "transfer" and target:
                existing = rules.get(target)
                if existing is not None:
                    merged = "rw" if (existing == "rw" or rules[username] == "rw") else "r"
                    item["target_access"] = merged
                    item["created_target_rule"] = False
                    item["target_previous"] = existing
                    if merged != rules[username]:
                        item["note"] = f"接手人已有 {existing}，保留较高权限 {merged}"
                    rules[target] = merged
                else:
                    rules[target] = rules[username]
                    item["target_access"] = rules[username]
                    item["created_target_rule"] = True
            rules.pop(username, None)
            result["changed"] = True
            if not rules:
                sections.pop(path, None)

    try:
        _mutate_authz_tracked(repo, mutate,
                              f"offboard {username} {mode} {path}" + (f" -> {target}" if target else ""))
    except Exception as exc:
        item["error"] = str(exc)[:150]
        return item
    item["ok"] = True
    item["changed"] = result["changed"]
    if result["changed"]:
        try:
            actor = current_user()
        except Exception:
            actor = "system"
        text = ("转给 " + target) if mode == "transfer" and target else (
            "撤销" if mode == "revoke" else "更新")
        _notify_access_change(repo, path, username, text, actor)
    return item


def _offboard_account(username: str, actor: str, options: dict, reason: str,
                      allowed: set[str] | None = None, scope_limited: bool = False) -> dict:
    """Apply per-rule revoke/transfer; group removal and disabling are superadmin-only."""
    summary = {"username": username, "rules": [], "groups_removed": [],
               "requests_revoked": 0, "requests_rejected": 0, "disabled": False,
               "handover_id": "", "mode": "revoke", "scope_limited": scope_limited}
    default_target = str(options.get("transfer_to") or "").strip()
    actual = {f"{row['repo']}\0{row['path']}\0{row['access']}": row
              for row in _direct_authz_rules(username, allowed)}
    requested = options.get("rules")
    actions = []
    if isinstance(requested, list) and requested:
        for rule in requested:
            repo = str(rule.get("repo") or "").strip()
            path = str(rule.get("path") or "/").strip() or "/"
            match = next((value for key, value in actual.items()
                          if value["repo"] == repo and value["path"] == path), None)
            mode = "transfer" if str(rule.get("mode") or "").lower() == "transfer" else "revoke"
            target = str(rule.get("to") or default_target).strip()
            if match is None:
                # retry / idempotent replay: nothing left to do for this rule
                summary["rules"].append(_apply_rule_action(
                    username, {"repo": repo, "path": path}, mode, target, reason, allowed))
                continue
            actions.append((match, mode, target))
        summary["mode"] = "mixed" if len({item[1] for item in actions}) > 1 else (
            actions[0][1] if actions else "revoke")
    else:
        mode = "transfer" if default_target else "revoke"
        actions = [(row, mode, default_target) for row in actual.values()]
        summary["mode"] = mode
    for rule, mode, target in actions:
        if mode == "transfer":
            if not target:
                summary["rules"].append({"repo": rule["repo"], "path": rule["path"],
                                         "ok": False, "error": "缺少接手人"})
                continue
            if target.lower() == username.lower():
                summary["rules"].append({"repo": rule["repo"], "path": rule["path"],
                                         "ok": False, "error": "不能转交给本人"})
                continue
            if target.lower() == actor.lower():
                summary["rules"].append({"repo": rule["repo"], "path": rule["path"],
                                         "ok": False, "error": "不能转交给操作者自己"})
                continue
            if not _user_exists(target):
                summary["rules"].append({"repo": rule["repo"], "path": rule["path"],
                                         "ok": False, "error": "接手人账号不存在或已停用"})
                continue
        summary["rules"].append(_apply_rule_action(username, rule, mode, target, reason, allowed))
    if not scope_limited:
        for group in groups.list_groups():
            members = [member for member in group["members"] if member.lower() != username.lower()]
            if len(members) == len(group["members"]):
                continue
            try:
                groups.update_group_members(group["name"], members)
                summary["groups_removed"].append(group["name"])
            except Exception:
                logging.exception("offboard group update failed for %s", group["name"])
    if options.get("cancel_requests", True):
        for row in store.list_access_requests(requester=username, state="approved", limit=None):
            if allowed is not None and row["repo"] not in allowed:
                continue
            if store.transition_request(row["id"], "approved", "revoked", revoked_at=store.now(),
                                        revoke_reason=f"账号离场/到期：{reason}"[:400]):
                summary["requests_revoked"] += 1
        for row in store.list_access_requests(requester=username, state="pending", limit=None):
            if allowed is not None and row["repo"] not in allowed:
                continue
            if store.transition_request(row["id"], "pending", "rejected", decided_by="system",
                                        decided_at=store.now(),
                                        decide_note=f"账号离场/到期：{reason}"[:400]):
                summary["requests_rejected"] += 1
    if not scope_limited and options.get("disable", True):
        summary["disabled"] = vs.remove_user(
            username, before_remove=lambda locked: store.archive_account(
                username, locked, "disabled", f"offboard: {reason}", actor))
    _invalidate_visibility()
    items = [{"repo": item.get("repo", ""), "path": item.get("path", ""),
              "access": item.get("access", ""), "mode": item.get("mode", "revoke"),
              "target": item.get("target", ""), "ok": item.get("ok", False),
              "target_access": item.get("target_access", ""),
              "target_previous": item.get("target_previous", ""),
              "created_target_rule": bool(item.get("created_target_rule", False)),
              "note": item.get("note", "")}
             for item in summary["rules"]]
    if any(item["ok"] for item in items) or summary["groups_removed"]:
        import uuid as _uuid

        handover_id = _uuid.uuid4().hex[:12]
        store.add_handover({
            "id": handover_id, "username": username, "actor": actor,
            "target": default_target, "mode": summary["mode"], "items": items,
            "groups": summary["groups_removed"], "note": reason,
            "result": "ok" if all(item["ok"] for item in items) else "partial",
        })
        summary["handover_id"] = handover_id
    store.audit(actor, "handover-apply", username, json.dumps(summary, ensure_ascii=False)[:4000])
    targets = {default_target}
    owner = (_account_meta_payload(username).get("owner") or "").strip()
    if owner:
        targets.add(owner)
    for target in targets:
        if target and target in vs.list_users():
            store.add_notice(target, "handover-assigned", f"{username} 的权限已处置",
                             f"{reason}；规则 {len([i for i in items if i['ok']])} 条、组 {len(summary['groups_removed'])} 个",
                             "#/users")
    return summary


@app.put("/admin/api/accounts/<username>/meta")
@require(("admin", "superadmin"))
def api_account_meta(username: str):
    actor = current_user()
    actor_role = role_of(actor)
    if username.lower() == actor.lower() and actor_role != "superadmin":
        raise ApiError("组管理员不能修改自己的账号属性", 403)
    identity_scope = actor_role == "superadmin"
    if not identity_scope and username.lower() != actor.lower():
        _ensure_account_manage(username)
        if store.get_role(username) in ("admin", "superadmin"):
            raise ApiError("只有超级管理员可以修改管理员账号的属性", 403)
        target_groups = {group.lower() for group in _group_index().get(username.lower(), [])}
        operator_groups = {group.lower() for group in _admin_groups(actor)}
        identity_scope = bool(target_groups & operator_groups)
    data = body()
    before = _account_meta_payload(username)
    wanted_owner = str(data.get("owner") or "").strip() if "owner" in data else before["owner"]
    touches_expiry = any(key in data for key in ("kind", "expiry", "auto_internal"))
    if touches_expiry and actor_role != "superadmin":
        raise ApiError("只有超级管理员可以设置账号类型、到期日与自动处置策略", 403)

    owner_changed = wanted_owner.lower() != str(before.get("owner") or "").lower()
    if owner_changed and data.get("owner") is not None:
        if wanted_owner and not _user_exists(wanted_owner):
            raise ApiError("负责人账号不存在", 409)
        allowed_groups = {group.lower() for group in _admin_groups(actor)}
        allowed_groups |= {group.lower() for group in _group_index().get(username.lower(), [])}
        owner_groups = {group.lower() for group in _group_index().get(wanted_owner.lower(), [])} if wanted_owner else set()
        if (actor_role != "superadmin" and wanted_owner
                and store.get_role(wanted_owner) != "superadmin"
                and not (owner_groups & allowed_groups)):
            raise ApiError("负责人必须是操作者/目标账号所属组成员或超级管理员", 403)
    kind = _normalize_kind(data.get("kind")) if "kind" in data else before["kind"]
    if str(data.get("kind") or "").strip() and not kind:
        raise ApiError("账号类型只能是 internal（内部）或外部/外包 external")
    expiry = str(data.get("expiry") or "").strip() if "expiry" in data else before["expiry"]
    if expiry:
        try:
            from datetime import date

            date.fromisoformat(expiry)
        except ValueError:
            raise ApiError("到期日格式应为 YYYY-MM-DD") from None
    auto_internal = ((1 if data.get("auto_internal") else 0) if "auto_internal" in data
                     else int(before["auto_internal"]))
    claim_id = None
    if owner_changed and data.get("owner") is not None:
        if actor_role == "superadmin":
            store.record_owner_change(username, actor)  # superadmin unlimited, still counted
        else:
            claim_id = store.claim_owner_change(username, actor)
            if not claim_id:
                raise ApiError("负责人变更过于频繁（每账号/每操作者 5 次/小时）", 429)
    try:
        store.set_user_meta(username, None, None, actor, kind=kind, expiry=expiry,
                            owner=wanted_owner, auto_internal=auto_internal)
    except Exception:
        store.release_owner_change(claim_id)
        raise
    after = _account_meta_payload(username)
    if owner_changed:
        store.audit(actor, "account-owner", username,
                    f"{username}: {before.get('owner') or '-'} -> {wanted_owner or '-'}")
        recipients = {wanted_owner, before.get("owner") or ""}
        recipients |= {row["username"] for row in store.list_admins() if row["role"] == "superadmin"}
        for target in {item for item in recipients if item}:
            if target.lower() == actor.lower() or not _user_exists(target):
                continue
            store.add_notice(target, "account-owner-changed", f"账号 {username} 的负责人已变更",
                             f"负责人：{before.get('owner') or '无'} → {wanted_owner or '无'}（操作者 {actor}）",
                             "#/users")
    if touches_expiry:
        store.audit(actor, "account-attr", username,
                    json.dumps({"before": {k: before.get(k) for k in ("kind", "expiry", "auto_internal")},
                                "after": {k: after.get(k) for k in ("kind", "expiry", "auto_internal")}},
                               ensure_ascii=False))
    if not identity_scope:
        # direct-rule scope may only see/maintain the notification owner
        after = {**after, "kind": "", "expiry": "", "auto_internal": False}
    return jsonify({"ok": True, "meta": after, "identity_scope": identity_scope})


@app.get("/admin/api/accounts/<username>/offboarding")
@require(("admin", "superadmin"))
def api_account_offboarding(username: str):
    _ensure_account_manage(username)
    actor_role = role_of(current_user())
    allowed = None if actor_role == "superadmin" else (
        _user_scope(current_user(), actor_role).get("writable") or set())
    if allowed is None:
        allowed_groups = set(groups.group_names())
    else:
        # only the operator's own departments are visible to a group administrator
        allowed_groups = {name.lower() for name in _admin_groups(current_user())}
    rules = _direct_authz_rules(username, allowed)
    pending = [row for row in store.list_access_requests(requester=username, state="pending", limit=None)
               if allowed is None or row["repo"] in allowed]
    approved = [row for row in store.list_access_requests(requester=username, state="approved", limit=None)
                if allowed is None or row["repo"] in allowed]
    awaiting = [row for row in store.list_access_requests(state="pending", limit=None)
                if str(row.get("assignee") or "").lower() == username.lower()
                and (allowed is None or row["repo"] in allowed)]
    handovers = []
    for record in store.list_handovers(username, 10):
        if allowed is None:
            handovers.append(record)
            continue
        items = [item for item in record.get("items") or [] if item.get("repo") in allowed]
        group_names = [name for name in record.get("groups") or [] if name.lower() in allowed_groups]
        if items or group_names:
            handovers.append({"id": record["id"], "created_at": record["created_at"],
                              "mode": record.get("mode", ""), "items": items,
                              "groups": group_names, "note": record.get("note", ""),
                              "rolled_back_at": record.get("rolled_back_at", "")})
    group_list = [name for name in _group_memberships(username) if name.lower() in allowed_groups]
    members_map = _groups_member_map()
    group_details = []
    for group_name in group_list:
        entries = []
        key = "@" + group_name
        for repo in (allowed if allowed is not None else vs.list_repo_names()):
            try:
                sections = vs.authz_sections(repo)
            except Exception:
                continue
            for path, rules in sections.items():
                if any(account.lower() == key.lower() for account in rules):
                    entries.append({
                        "repo": repo, "path": path,
                        "access": vs.effective_access(sections, username, members_map, path),
                    })
        group_details.append({"name": group_name, "entries": entries[:200]})
    meta_visible = (actor_role == "superadmin"
                    or username.lower() in {g.lower() for g in _admin_groups(current_user())}
                    or bool({group.lower() for group in _group_index().get(username.lower(), [])}
                            & {g.lower() for g in _admin_groups(current_user())}))
    return jsonify({
        "ok": True, "user": username,
        "meta": _account_meta_payload(username) if meta_visible else {},
        "rules": rules, "groups": group_list, "group_details": group_details,
        "pending": [{"id": row["id"], "repo": row["repo"], "path": row["path"],
                     "access": row["access"]} for row in pending],
        "approved": [{"id": row["id"], "repo": row["repo"], "path": row["path"],
                      "access": row["access"], "expires_at": row.get("expires_at", "")} for row in approved],
        "awaiting": [{"id": row["id"], "repo": row["repo"], "path": row["path"]} for row in awaiting],
        "handovers": handovers,
        "scope": "all" if allowed is None else "group",
    })


@app.post("/admin/api/accounts/<username>/offboard")
@require(("admin", "superadmin"))
def api_account_offboard(username: str):
    data = body()
    actor_role = role_of(current_user())
    _account_guard(username, "离场处置")
    _ensure_account_manage(username)
    if store.get_role(username) in ("admin", "superadmin") and actor_role != "superadmin":
        raise ApiError("只有超级管理员可以处置管理员账号", 403)
    if username.lower() == current_user().lower():
        raise ApiError("不能处置自己", 403)
    allowed = None if actor_role == "superadmin" else (
        _user_scope(current_user(), actor_role).get("writable") or set())
    scope_limited = allowed is not None
    options = {
        "cancel_requests": bool(data.get("cancel_requests", True)),
        "disable": bool(data.get("disable", True)),
        "transfer_to": str(data.get("transfer_to") or "").strip(),
        "rules": data.get("rules") if isinstance(data.get("rules"), list) else None,
    }
    if scope_limited and (options["disable"] or "rules" not in data):
        # a group administrator cannot disable accounts or run a global sweep
        raise ApiError("组管理员只能按条处置自己组的权限；停用账号与全局处置需超级管理员", 403)
    if options["transfer_to"]:
        if options["transfer_to"] == current_user():
            raise ApiError("不能把权限转交给自己", 403)
        if not _user_exists(options["transfer_to"]):
            raise ApiError("接手人账号不存在或已停用", 409)
    reason = str(data.get("reason") or "管理员离场处置")[:300]
    summary = _offboard_account(username, current_user(), options, reason,
                                allowed=allowed, scope_limited=scope_limited)
    return jsonify({"ok": True, "summary": summary})


def _inherit_account(username: str, actor: str, target: str, reason: str,
                     disable_source: bool = True,
                     inherit_console_role: bool = False) -> dict:
    """把 username 的全部直接授权 + 组关系转给 target；可选停用源账户。"""
    summary = {"username": username, "target": target, "rules": [], "groups_inherited": [],
               "groups_failed": [], "console_role": "", "disabled": False,
               "handover_id": "", "skipped": 0}
    for rule in _direct_authz_rules(username, None):
        summary["rules"].append(_apply_rule_action(username, rule, "transfer", target,
                                                   reason, None))
    moved = [item for item in summary["rules"] if item.get("ok")]
    if not moved:
        summary["skipped"] = len(summary["rules"])
    # 组关系：把目标加入源账户所在的每个组，并移出源账户
    for group_name in _group_memberships(username):
        try:
            group = next(item for item in groups.list_groups()
                         if item.get("name") == group_name)
            members = list(group.get("members") or [])
            changed = False
            if not any(m.lower() == target.lower() for m in members):
                members.append(target)
                changed = True
            kept = [m for m in members if m.lower() != username.lower()]
            if len(kept) != len(members):
                members = kept
                changed = True
            if changed:
                groups.update_group_members(group_name, members)
            summary["groups_inherited"].append(group_name)
        except Exception:
            logging.exception("inherit group update failed for %s", group_name)
            summary["groups_failed"].append(group_name)
    # 可选：控制台管理角色（源账户是管理员时）
    source_role = store.get_role(username) or ""
    if inherit_console_role and source_role in ("admin", "superadmin"):
        if not store.get_role(target):
            store.set_admin(target, source_role, note=f"inherit from {username}", actor=actor)
            summary["console_role"] = source_role
    # 停用源账户（仅当还在 htpasswd 中）
    if disable_source and _user_exists(username):
        try:
            summary["disabled"] = vs.remove_user(
                username,
                before_remove=lambda locked: store.archive_account(
                    username, locked, "disabled", f"inherit: {reason}", actor))
        except Exception as exc:
            summary["disable_error"] = str(exc)[:200]
    _invalidate_visibility()
    ok_items = [item for item in summary["rules"] if item.get("ok")]
    if ok_items or summary["groups_inherited"] or summary["console_role"]:
        import uuid as _uuid

        handover_id = _uuid.uuid4().hex[:12]
        store.add_handover({
            "id": handover_id, "username": username, "actor": actor,
            "target": target, "mode": "inherit",
            "items": [{"repo": item.get("repo", ""), "path": item.get("path", ""),
                       "access": item.get("access", ""), "mode": "transfer",
                       "target": target, "ok": bool(item.get("ok")),
                       "target_access": item.get("target_access", ""),
                       "target_previous": item.get("target_previous", ""),
                       "created_target_rule": bool(item.get("created_target_rule", False)),
                       "note": item.get("note", "")}
                      for item in summary["rules"]],
            "groups": summary["groups_inherited"],
            "note": reason, "result": "ok" if all(item.get("ok") for item in summary["rules"])
            else "partial",
        })
        summary["handover_id"] = handover_id
    store.audit(actor, "handover-inherit", username,
                json.dumps({"target": target, "rules": len(ok_items),
                            "groups": summary["groups_inherited"],
                            "console_role": summary["console_role"],
                            "disabled": summary["disabled"], "reason": reason},
                           ensure_ascii=False)[:4000])
    if _user_exists(target):
        store.add_notice(target, "handover-assigned", f"{username} 的权限已由你继承",
                         f"规则 {len(ok_items)} 条、组 {len(summary['groups_inherited'])} 个"
                         f"{'、管理台角色 ' + summary['console_role'] if summary['console_role'] else ''}；{reason}",
                         "#/users")
    return summary


@app.get("/admin/api/accounts/<username>/inherit/preview")
@require(("superadmin",))
def api_account_inherit_preview(username: str):
    target = str(request.args.get("target") or "").strip()
    if not target:
        raise ApiError("请选择接收账户", 400)
    if target.lower() == username.lower():
        raise ApiError("不能继承给源账户自己", 400)
    if not _user_exists(target):
        raise ApiError("接收账户不存在或已停用", 404)
    if not _user_exists(username) and not store.get_archived(username):
        raise ApiError("源账户不存在", 404)
    rules = _direct_authz_rules(username, None)
    memberships = _group_memberships(username)
    source_role = store.get_role(username)
    target_role = store.get_role(target)
    warnings = []
    if not rules and not memberships:
        warnings.append("源账户没有可继承的直接授权或组关系")
    target_groups = {name.lower() for name in _group_memberships(target)}
    overlap = [name for name in memberships if name.lower() in target_groups]
    if overlap:
        warnings.append("接收账户已在组：" + "、".join(overlap))
    if source_role in ("admin", "superadmin"):
        warnings.append("源账户有管理台角色 " + source_role + "（需勾选“继承控制台角色”才会转移）")
    if target_role in ("admin", "superadmin"):
        warnings.append("接收账户本身已有管理员角色 " + target_role)
    if store.get_archived(username):
        warnings.append("源账户当前已停用/存档，仅迁移存档权限")
    return jsonify({"ok": True, "source": username, "target": target,
                    "rules": rules, "groups": memberships,
                    "console_role": source_role, "target_role": target_role,
                    "warnings": warnings,
                    "counts": {"rules": len(rules), "groups": len(memberships),
                               "repos": len({rule.get("repo") for rule in rules})}})


@app.post("/admin/api/accounts/batch-offboard")
@require(("superadmin",))
def api_batch_offboard():
    data = body()
    rows = data.get("rows")
    if not isinstance(rows, list) or not rows:
        raise ApiError("请提供要离场的账户列表", 400)
    if len(rows) > 50:
        raise ApiError("一次最多处理 50 条", 400)
    dry_run = bool(data.get("dry_run"))
    reason = str(data.get("reason") or "批量离场交接")[:300]
    results = []
    executed = 0
    for raw in rows:
        source = str((raw or {}).get("source") or "").strip()
        target = str((raw or {}).get("target") or "").strip()
        row = {"source": source, "target": target, "ok": False, "error": "",
               "rules": 0, "groups": 0}
        results.append(row)
        if not source or not target:
            row["error"] = "源账户与接收账户都不能为空"
            continue
        if source.lower() == target.lower():
            row["error"] = "源账户与接收账户不能相同"
            continue
        if not _user_exists(target):
            row["error"] = "接收账户不存在或已停用"
            continue
        if not _user_exists(source) and not store.get_archived(source):
            row["error"] = "源账户不存在"
            continue
        rules = _direct_authz_rules(source, None)
        memberships = _group_memberships(source)
        row["rules"] = len(rules)
        row["groups"] = len(memberships)
        if dry_run:
            row["ok"] = True
            row["warning"] = "" if (rules or memberships) else "没有可继承的权限或组"
            continue
        if not rules and not memberships:
            row["error"] = "没有可继承的权限或组"
            continue
        try:
            summary = _inherit_account(source, current_user(), target, reason,
                                       disable_source=True, inherit_console_role=False)
            moved = [item for item in summary.get("rules") or [] if item.get("ok")]
            row["ok"] = True
            row["moved"] = len(moved)
            row["handover_id"] = summary.get("handover_id") or ""
            executed += 1
        except Exception as exc:
            row["error"] = str(exc)[:200]
    if not dry_run:
        store.audit(current_user(), "batch-offboard", f"{executed}/{len(rows)}",
                    json.dumps({"executed": executed, "total": len(rows)},
                               ensure_ascii=False))
    return jsonify({"ok": True, "dry_run": dry_run, "results": results,
                    "executed": executed,
                    "failed": sum(1 for item in results if not item.get("ok"))})


@app.post("/admin/api/accounts/<username>/inherit")
@require(("superadmin",))
def api_account_inherit(username: str):
    data = body()
    actor = current_user()
    if username.lower() == actor.lower():
        raise ApiError("不能继承自己的权限", 403)
    target = str(data.get("target") or "").strip()
    if not target:
        raise ApiError("请选择接收账户", 400)
    if target.lower() == username.lower():
        raise ApiError("不能继承给源账户自己", 400)
    if target.lower() == actor.lower():
        raise ApiError("不能继承给操作者自己", 400)
    if not _user_exists(target):
        raise ApiError("接收账户不存在或已停用，请先新建账户", 404)
    if not _user_exists(username) and not store.get_archived(username):
        raise ApiError("源账户不存在（既不在 htpasswd 也没有停用存档）", 404)
    reason = str(data.get("reason") or "账户交接：权限继承")[:300]
    if data.get("require_approval"):
        import uuid as _uuid

        pending_id = _uuid.uuid4().hex[:12]
        store.add_handover_pending({
            "id": pending_id, "username": username, "target": target, "actor": actor,
            "reason": reason,
            "options": {"disable_source": bool(data.get("disable_source", True)),
                        "inherit_console_role": bool(data.get("inherit_console_role", False))},
            "state": "pending"})
        store.audit(actor, "handover-inherit-request", username,
                    json.dumps({"pending": pending_id, "target": target, "reason": reason},
                               ensure_ascii=False)[:2000])
        return jsonify({"ok": True, "pending": pending_id, "state": "pending",
                        "summary": {"pending": True, "target": target}})
    summary = _inherit_account(
        username, actor, target, reason,
        disable_source=bool(data.get("disable_source", True)),
        inherit_console_role=bool(data.get("inherit_console_role", False)))
    return jsonify({"ok": True, "summary": summary})


@app.get("/admin/api/handovers/pending")
@require(("superadmin",))
def api_handovers_pending():
    return jsonify({"ok": True, "items": store.list_handover_pending("pending", 100)})


@app.post("/admin/api/handovers/pending/<pid>/approve")
@require(("superadmin",))
def api_handover_pending_approve(pid: str):
    item = store.get_handover_pending(pid)
    if not item:
        raise ApiError("交接复核不存在", 404)
    if item.get("state") != "pending":
        raise ApiError("该交接已处理", 409)
    actor = current_user()
    if str(item.get("actor") or "").lower() == actor.lower():
        raise ApiError("不能复核自己提交的交接（需要另一名超级管理员）", 403)
    target = str(item.get("target") or "").strip()
    username = str(item.get("username") or "").strip()
    if not _user_exists(target):
        raise ApiError("接收账户已不存在或已停用，请重新发起", 409)
    if not _user_exists(username) and not store.get_archived(username):
        raise ApiError("源账户已不存在（无 htpasswd 也无存档）", 409)
    options = item.get("options") or {}
    if not store.decide_handover_pending(pid, "pending", "approved", actor,
                                         str(body().get("note") or "")[:400]):
        raise ApiError("该交接已被其他管理员处理", 409)
    summary = _inherit_account(
        username, actor, target, str(item.get("reason") or "账户交接：权限继承"),
        disable_source=bool(options.get("disable_source", True)),
        inherit_console_role=bool(options.get("inherit_console_role", False)))
    store.audit(actor, "handover-inherit-approve", username,
                json.dumps({"pending": pid, "target": target, "approver": actor},
                           ensure_ascii=False)[:2000])
    return jsonify({"ok": True, "pending": pid, "summary": summary})


@app.post("/admin/api/handovers/pending/<pid>/reject")
@require(("superadmin",))
def api_handover_pending_reject(pid: str):
    item = store.get_handover_pending(pid)
    if not item:
        raise ApiError("交接复核不存在", 404)
    if item.get("state") != "pending":
        raise ApiError("该交接已处理", 409)
    actor = current_user()
    note = str(body().get("note") or "")[:400]
    if not store.decide_handover_pending(pid, "pending", "rejected", actor, note):
        raise ApiError("该交接已被其他管理员处理", 409)
    store.audit(actor, "handover-inherit-reject", str(item.get("username") or ""),
                json.dumps({"pending": pid, "target": item.get("target"), "note": note},
                           ensure_ascii=False)[:2000])
    return jsonify({"ok": True, "pending": pid, "state": "rejected"})


@app.get("/admin/api/handovers")
@require(("superadmin",))
def api_handovers():
    username = (request.args.get("user") or "").strip()
    return jsonify({"ok": True, "items": store.list_handovers(username, 200)})


@app.get("/admin/api/handovers/export")
@require(("superadmin",))
def api_handovers_export():
    rows = store.list_handovers("", 2000)

    def safe(value) -> str:
        text = str(value if value is not None else "")
        return "'" + text if text[:1] in ("=", "+", "-", "@") else text

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["时间", "离场人", "操作者", "接管人", "模式", "规则数", "组", "备注",
                     "结果", "回滚时间", "明细"])
    for row in rows:
        items = row.get("items") or []
        detail = "; ".join(
            f"{item.get('repo', '')}{item.get('path', '')} {item.get('mode', '')}"
            + (f"->{item.get('target')}" if item.get("target") else "")
            + ("" if item.get("ok") else "(失败)")
            + (f" {item.get('note')}" if item.get("note") else "")
            for item in items
        )
        writer.writerow([safe(row.get("created_at")), safe(row.get("username")),
                         safe(row.get("actor")), safe(row.get("target")),
                         safe(row.get("mode")), len(items),
                         safe(",".join(row.get("groups") or [])), safe(row.get("note")),
                         safe(row.get("result")), safe(row.get("rolled_back_at") or ""),
                         safe(detail)])
    data = "\ufeff" + buf.getvalue()
    headers = {"Content-Disposition": _attachment_header("handovers.csv")}
    return Response(data, mimetype="text/csv; charset=utf-8", headers=headers)


@app.post("/admin/api/handovers/<hid>/rollback")
@require(("superadmin",))
def api_handover_rollback(hid: str):
    handover = store.get_handover(hid)
    if not handover:
        raise ApiError("交接记录不存在", 404)
    if handover.get("rolled_back_at"):
        raise ApiError("该交接已回滚", 409)
    created = _parse_when(handover.get("created_at") or "")
    if not created or time.time() - created > 86400:
        raise ApiError("交接超过 24 小时，不能自动回滚，请人工重新授权", 409)
    username = handover["username"]
    user_active = _user_exists(username)
    restored, skipped, failed = 0, 0, 0
    for item in handover.get("items") or []:
        if not item.get("ok"):
            continue
        repo, path = item.get("repo"), item.get("path") or "/"
        target, access = item.get("target") or "", item.get("access") or "r"
        if not repo or not vs.repo_exists(repo) or not vs.valid_authz_path(path):
            failed += 1
            continue
        status = {"restored": False, "skipped": False}

        def mutate(sections: dict) -> None:
            rules = sections.setdefault(path, {})
            if username in rules:
                status["skipped"] = True  # user already has a rule here: do not overwrite
                return
            if item.get("mode") == "transfer" and target:
                expected = item.get("target_access") or access
                if rules.get(target) != expected:
                    status["skipped"] = True  # target rule changed since handover
                    return
                legacy = ("created_target_rule" not in item
                          and "target_previous" not in item)
                if legacy:
                    # old records cannot prove whether the target rule pre-existed
                    status["skipped"] = True
                    return
                if item.get("created_target_rule"):
                    rules.pop(target, None)
                elif "target_previous" in item:
                    rules[target] = item.get("target_previous") or ""  # restore previous value
            rules[username] = access
            status["restored"] = True

        try:
            _mutate_authz_tracked(repo, mutate, f"handover {hid} rollback {username}")
        except Exception:
            failed += 1
            continue
        if status["restored"]:
            restored += 1
        elif status["skipped"]:
            skipped += 1
    groups_restored = []
    if user_active:
        for group_name in handover.get("groups") or []:
            try:
                mapping = {group["name"]: group for group in groups.list_groups()}
                group = mapping.get(group_name)
                if not group:
                    continue
                members = group["members"]
                if username.lower() not in {member.lower() for member in members}:
                    members.append(username)
                    groups.update_group_members(group_name, members)
                    groups_restored.append(group_name)
            except Exception:
                failed += 1
    if failed or skipped:
        store.audit(current_user(), "handover-rollback", username,
                    json.dumps({"handover": hid, "restored": restored, "skipped": skipped,
                                "failed": failed, "partial": True}, ensure_ascii=False), "warn")
        return jsonify({"ok": True, "restored": restored, "skipped": skipped, "failed": failed,
                        "groups_restored": groups_restored, "user_active": user_active,
                        "partial": True,
                        "note": "有跳过/失败项，未标记已回滚，可修正后重试"})
    store.mark_handover_rolled_back(hid)
    store.audit(current_user(), "handover-rollback", username,
                json.dumps({"handover": hid, "restored": restored, "skipped": skipped,
                            "failed": failed, "groups_restored": groups_restored,
                            "user_active": user_active}, ensure_ascii=False))
    return jsonify({"ok": True, "restored": restored, "skipped": skipped, "failed": failed,
                    "groups_restored": groups_restored, "user_active": user_active})


def _remind_expiring_accounts() -> int:
    """Notify owner/admins at T-30, T-7 and T-0 (once per account per recipient per day)."""
    from datetime import date, timedelta

    today = date.today()
    targets = {today, today + timedelta(days=7), today + timedelta(days=30)}
    reminded = 0
    day_start = today.isoformat() + "T00:00:00"
    for row in store.user_meta_map().values():
        expiry_text = row.get("expiry") or ""
        if not expiry_text:
            continue
        try:
            expiry = date.fromisoformat(expiry_text)
        except ValueError:
            continue
        if expiry not in targets or expiry < today:
            continue
        username = row["username"]
        if not _user_exists(username):
            continue
        days_left = (expiry - today).days
        recipients = [row.get("owner") or ""]
        recipients += [admin["username"] for admin in store.list_admins() if admin["role"] == "superadmin"]
        for admin in store.list_admins():
            if admin["role"] != "admin":
                continue
            writable = _user_scope(admin["username"], "admin").get("writable") or set()
            if writable and _account_touches(username, writable,
                                             store.get_admin_groups(admin["username"])):
                recipients.append(admin["username"])
        for target in {item for item in recipients if item}:
            if target not in vs.list_users():
                continue
            if store.notice_contains_since(target, "account-expiry-soon", day_start, username):
                continue
            store.add_notice(target, "account-expiry-soon",
                             f"账号 {username} 将在 {days_left} 天后到期",
                             f"到期日 {expiry_text}；待交接规则 {len(_direct_authz_rules(username))} 条；请提前安排交接",
                             "#/users")
            reminded += 1
    return reminded


def expire_due_accounts() -> int:
    """Last usable day is expiry; dispose external accounts on the following day."""
    from datetime import date

    today = date.today().isoformat()
    expired = 0
    for row in store.expiring_accounts(today):
        if row.get("expiry") >= today:
            continue  # still the last usable day
        username = row["username"]
        if not _user_exists(username):
            continue
        meta = _account_meta_payload(username)
        kind = meta.get("kind") or ""
        if store.get_role(username) in ("admin", "superadmin"):
            day_start = today + "T00:00:00"
            for admin in store.list_admins():
                if admin["role"] != "superadmin":
                    continue
                if store.notice_contains_since(admin["username"], "account-expired", day_start, username):
                    continue
                store.add_notice(admin["username"], "account-expired",
                                 f"管理员账号 {username} 已到期", "自动处置已跳过，请人工复核", "#/users")
            continue
        if kind != "external":
            continue  # internal / unset: remind only, never auto-dispose
        summary = _offboard_account(username, "system", {
            "cancel_requests": True, "disable": True, "transfer_to": "",
        }, f"账号到期（{row.get('expiry')}）自动回收", allowed=None, scope_limited=False)
        store.audit("system", "account-expire", username,
                    json.dumps(summary, ensure_ascii=False)[:4000])
        recipients = {meta.get("owner") or ""}
        recipients |= {admin["username"] for admin in store.list_admins() if admin["role"] == "superadmin"}
        for target in recipients:
            if target and _user_exists(target):
                store.add_notice(target, "account-expired",
                                 f"账号 {username} 已到期并自动停用",
                                 f"回收直接规则 {len([i for i in summary['rules'] if i.get('ok')])} 条、"
                                 f"组 {len(summary['groups_removed'])} 个", "#/users")
        expired += 1
    return expired


def _scan_login_failures(actor: str = "system", minutes: int = 15,
                        threshold: int = 30) -> dict:
    """只报持续爆破/撞库，不把 SVN 客户端的 OPTIONS 401 挑战当密码错误。

    口径见 backend/login_guard.py 模块注释：生产 3306 条 401 中 3209 条是 OPTIONS 探测
    （用户名空），旧实现把每个 IP 的探测都算成失败 → 正常浏览 SVN 也会触发告警风暴。
    """
    findings = login_guard.aggregate(store.recent_login_failed(minutes),
                                     store.recent_svn_failures(minutes),
                                     minutes=minutes, threshold=threshold)
    superadmins = [row["username"] for row in store.list_admins()
                   if row["role"] == "superadmin"]
    for item in findings:
        msg = login_guard.message_for(item, minutes)
        key = str(item.get("key") or "")
        if any(store.has_recent_notice(admin, "security", "登录失败激增", 360, key)
               for admin in superadmins):
            continue
        _send_alert(msg, "danger", 4107, "login:" + key)
        try:
            for admin in superadmins:
                store.add_notice(admin, "security", "登录失败激增", msg, "#/system")
        except Exception:
            logging.exception("security notice failed")
    result = {"at": store.now(), "minutes": minutes, "threshold": threshold,
              "findings": findings, "count": len(findings)}
    store.set_meta("login_scan_last", json.dumps(result, ensure_ascii=False))
    store.audit(actor, "login-scan", "security",
                f"findings={len(findings)} threshold={threshold}")
    return result


def _security_overview() -> dict:
    sec = _security_map()
    existing = {name.lower() for name in vs.list_users()}
    weak = []
    blocked = []
    last_logins = []
    for username, info in sec.items():
        if username.lower() not in existing:
            continue
        if (info.get("weak") or {}).get("weak"):
            weak.append({"username": username, **(info.get("weak") or {})})
        if (info.get("block") or {}).get("blocked"):
            blocked.append({"username": username, **(info.get("block") or {})})
        login = info.get("last_login") or {}
        if login.get("at"):
            last_logins.append({"username": username, "at": login.get("at"), "ip": login.get("ip") or ""})
    last_logins.sort(key=lambda row: row["at"], reverse=True)
    svn_failures = store.recent_svn_failures(1440)
    console_failures = store.recent_login_failed(1440)
    by_key = {}
    svn_failure_count = 0
    for row in svn_failures:
        # OPTIONS 401 是客户端挑战，不是失败；旧的 len(rows)+按 IP 求和会把探测当成攻击来源
        if str(row.get("method") or "").upper() == "OPTIONS":
            continue
        svn_failure_count += int(row.get("failures") or 0)
        key = (row.get("username") or "").strip() or (row.get("ip") or "")
        item = by_key.setdefault(key, {"key": key, "failures": 0, "kind": "svn", "ips": set()})
        item["failures"] += int(row.get("failures") or 0)
        item["ips"].add(row.get("ip") or "")
    for row in console_failures:
        key = (row.get("actor") or "").strip() or (row.get("ip") or "")
        item = by_key.setdefault(key, {"key": key, "failures": 0, "kind": "console", "ips": set()})
        item["failures"] += 1
        item["ips"].add(row.get("ip") or "")
    top = sorted(by_key.values(), key=lambda item: item["failures"], reverse=True)[:10]
    for item in top:
        item["ips"] = sorted(ip for ip in item["ips"] if ip)[:5]
    scan_last = {}
    try:
        scan_last = json.loads(store.get_meta("login_scan_last", "{}") or "{}")
    except ValueError:
        pass
    return {"weak_users": weak, "blocked_users": blocked,
            "recent_logins": last_logins[:10], "top_failures": top,
            "failures_24h": svn_failure_count + len(console_failures),
            "weak_count": len(weak), "blocked_count": len(blocked),
            "last_scan": scan_last}


@app.get("/admin/api/security/overview")
@require(("admin", "superadmin"))
def api_security_overview():
    return jsonify({"ok": True, **_security_overview()})


@app.post("/admin/api/security/scan-login-failures")
@require(("superadmin",))
def api_security_scan():
    return jsonify({"ok": True, **_scan_login_failures(current_user(), 15, 30)})


@app.post("/admin/api/users/<username>/block")
@require(("superadmin",))
def api_user_block(username: str):
    if not _user_exists(username):
        raise ApiError("账号不存在", 404)
    reason = str(body().get("reason") or "").strip()[:200] or "管理员临时封禁"
    _security_update(username, block={"blocked": True, "reason": reason,
                                      "by": current_user(), "at": store.now()})
    store.audit(current_user(), "user-block", username, reason)
    return jsonify({"ok": True, "username": username, "blocked": True})


@app.post("/admin/api/users/<username>/unblock")
@require(("superadmin",))
def api_user_unblock(username: str):
    if not _user_exists(username):
        raise ApiError("账号不存在", 404)
    _security_update(username, block={"blocked": False, "by": current_user(), "at": store.now()})
    store.audit(current_user(), "user-unblock", username, "temporary block cleared")
    return jsonify({"ok": True, "username": username, "blocked": False})


@app.get("/admin/api/accounts/directory")
@require(("admin", "superadmin"))
def api_account_directory():
    """Accounts with display names, roles and group labels for every picker."""
    meta = store.user_meta_map()
    roles = {row["username"].lower(): row["role"] for row in store.list_admins()}
    admin_groups = {row["username"].lower(): row.get("groups") or [] for row in store.list_admins()}
    archived = {row["username"].lower(): row for row in store.list_archived()}
    actor = current_user()
    actor_role = role_of(actor)
    scope = _user_scope(actor, actor_role).get("readable")

    def allowed_account(username: str) -> bool:
        if actor_role == "superadmin" or username.lower() == actor.lower():
            return True
        if actor_role == "admin" and roles.get(username.lower()) in ("admin", "superadmin"):
            return False
        if scope is None:
            return True
        return _account_touches(username, scope, _admin_groups(actor))

    items = []
    for username in vs.list_users():
        info = meta.get(username.lower(), {})
        reveal = allowed_account(username)
        if actor_role == "admin" and not reveal:
            continue
        items.append({
            "username": username,
            "display_name": info.get("display_name", ""),
            "note": info.get("note", "") if reveal else "",
            "kind": info.get("kind", ""),
            "expiry": info.get("expiry", ""),
            "owner": info.get("owner", ""),
            "auto_internal": bool(info.get("auto_internal") or 0),
            "role": roles.get(username.lower(), "") if reveal else "",
            "groups": admin_groups.get(username.lower(), []) if reveal else [],
            "last_login": (_security_user(username).get("last_login") or {}) if reveal else {},
            "weak_password": bool((_security_user(username).get("weak") or {}).get("weak")) if reveal else False,
            "weak_reason": (_security_user(username).get("weak") or {}).get("reason", "") if reveal else "",
            "blocked": bool((_security_user(username).get("block") or {}).get("blocked")) if reveal else False,
            "state": "active",
        })
    for username, row in archived.items():
        if username in {item["username"].lower() for item in items}:
            continue
        if actor_role == "admin" and not allowed_account(row["username"]):
            continue
        info = meta.get(username.lower(), {})
        items.append({
            "username": row["username"],
            "display_name": info.get("display_name", ""),
            "note": info.get("note", ""),
            "kind": info.get("kind", ""),
            "expiry": info.get("expiry", ""),
            "owner": info.get("owner", ""),
            "auto_internal": bool(info.get("auto_internal") or 0),
            "role": roles.get(username, ""),
            "groups": admin_groups.get(username, []),
            "state": row.get("state", "disabled"),
        })
    items.sort(key=lambda item: (item["display_name"] or item["username"]).lower())
    return jsonify({"ok": True, "items": items})


@app.put("/admin/api/accounts/<username>/display-name")
@require(("viewer", "admin", "superadmin"))
def api_set_display_name(username: str):
    data = body()
    display_name = str(data.get("display_name") or "").strip()
    if len(display_name) > 32:
        raise ApiError("显示名最多 32 个字符")
    actor = current_user()
    role = role_of(actor)
    if actor.lower() != username.lower():
        if role not in ("admin", "superadmin"):
            raise ApiError("只能修改自己的显示名", 403)
        target_role = store.get_role(username)
        if target_role in ("admin", "superadmin") and role != "superadmin":
            raise ApiError("只有超级管理员可以修改管理员账号的显示名", 403)
        _ensure_identity_manage(username)
    store.set_user_meta(username, display_name, None, actor)
    store.audit(actor, "profile", username, "display_name=" + display_name)
    return jsonify({"ok": True, "display_name": display_name})


@app.get("/admin/api/accounts/roles")
@require(("admin", "superadmin"))
def api_account_roles():
    """Role labels only: enough for the accounts page, no admin notes/groups."""
    return jsonify({"ok": True, "items": [
        {"username": row["username"], "role": row["role"]} for row in store.list_admins()
    ]})


@app.delete("/admin/api/accounts/archived/<username>")
@require(("superadmin",))
def api_delete_archived(username: str):
    # exact-spelling check: "SvnAdmin" leftover can be purged even while "svnadmin" is active
    if any(user == username for user in vs.list_users()):
        raise ApiError("该账号仍是正常状态，请先停用/删除", 409)
    removed = store.delete_archived_exact(username)
    store.audit(current_user(), "profile", username, "purge archived account")
    return jsonify({"ok": True, "removed": removed})


@app.get("/admin/api/accounts/archived")
@require(("admin", "superadmin"))
def api_archived_accounts():
    role = role_of(current_user())
    scope = _user_scope(current_user(), role)
    allowed = scope.get("readable")
    items = []
    for row in store.list_archived():
        if role != "superadmin" and allowed is not None:
            if not _account_touches(str(row.get("username") or ""), allowed):
                continue
        items.append({key: value for key, value in row.items() if key != "hash_line"})
    return jsonify({"ok": True, "items": items})


@app.get("/admin/api/users/<username>/access")
@require(("admin", "superadmin"))
def api_user_access(username: str):
    _ensure_account_manage(username)
    role = role_of(current_user())
    allowed = None if role == "superadmin" else (
        _user_scope(current_user(), role).get("readable") or set())
    return jsonify({"ok": True, "user": username, "items": _access_rows(username, allowed)})


def _index_status_for(role: str) -> dict:
    """Indexer status without operational names/errors for ordinary accounts."""
    payload = indexer.STATUS.as_dict()
    if role == "viewer":
        payload.pop("errors", None)
        payload.pop("last_error", None)
    return payload


@app.get("/admin/api/summary")
@require(("viewer", "admin", "superadmin"))
def api_summary():
    indexer.maybe_refresh()
    user = current_user()
    role = role_of(user)
    cache_key = (user.lower(), role)
    cached_summary = _SUMMARY_CACHE.get(cache_key)
    if cached_summary and cached_summary[0] > time.time():
        return jsonify(cached_summary[1])
    scope = _user_scope(user, role)
    allowed = scope["readable"]
    rows = [r for r in store.repo_stats() if allowed is None or r["name"] in allowed]
    total_size = sum((r.get("size_bytes") or 0) for r in rows)
    revisions = sum((r.get("revision") or 0) for r in rows)

    recent = [r for r in rows if (r.get("revision") or 0) > 0]
    recent.sort(key=lambda r: r.get("last_changed") or "", reverse=True)
    meta = store.user_meta_map()
    feed = [
        {
            "name": r["name"],
            "revision": r.get("revision") or 0,
            "author": r.get("last_author") or "",
            "author_name": _display_name(meta, r.get("last_author") or ""),
            "date": r.get("last_changed") or "",
            "message": r.get("last_message") or "",
        }
        for r in recent[:5]
    ]
    # 普通账号同样看到“可见仓库”的最近提交（团队视图）；个人提交在个人中心统计。
    # 只限制仓库范围（allowed），不再按作者过滤。

    can_admin = role in ("admin", "superadmin")
    payload = {
        "ok": True,
        "user": user,
        "display_name": _display_name(store.user_meta_map(), user),
        "role": role,
        "can_admin": can_admin,
        "repos": len(rows),
        "readable": len(rows),
        "writable": len(rows) if scope["writable"] is None else len(scope["writable"]),
        "size_text": vs.human_size(total_size),
        "revisions": revisions,
        "recent": feed,
        "activity": store.query_activity(14, allowed, ""),
        "index": _index_status_for(role),
    }
    # account totals are administration data
    if can_admin:
        payload["users"] = len(vs.list_users())
        payload["admins"] = len([a for a in store.list_admins() if a["role"] in ("admin", "superadmin")])
        payload["members"] = len(store.list_admins())
        payload["recycled"] = len(store.list_recycle())
    payload["ok"] = True
    _SUMMARY_CACHE[cache_key] = (time.time() + 2.0, payload)
    return jsonify(payload)


@app.get("/admin/api/repos/quota-overview")
@require(("admin", "superadmin"))
def api_repo_quota_overview():
    role = role_of(current_user())
    allowed = _visible_names(current_user(), role)
    quotas = store.get_repo_quotas()
    sizes = {row["name"]: int(row.get("size_bytes") or 0) for row in store.repo_stats()}
    items = []
    for repo, quota in quotas.items():
        if allowed is not None and repo not in allowed:
            continue
        limit = int(quota.get("bytes") or 0)
        used = sizes.get(repo, 0)
        percent = round(used * 100.0 / limit, 1) if limit > 0 else None
        items.append({"repo": repo, "quota": limit, "used": used, "percent": percent,
                      "level": ("danger" if percent is not None and percent >= 95 else
                                "warn" if percent is not None and percent >= 80 else "ok"),
                      "updated_at": quota.get("updated_at", ""),
                      "updated_by": quota.get("updated_by", ""),
                      "size_text": vs.human_size(used),
                      "quota_text": vs.human_size(limit)})
    items.sort(key=lambda item: (item.get("percent") is None, -(item.get("percent") or 0)))
    return jsonify({"ok": True, "items": items,
                    "warn": sum(1 for i in items if i["level"] == "warn"),
                    "danger": sum(1 for i in items if i["level"] == "danger")})


@app.get("/admin/api/repos/<name>/quota")
@require(("admin", "superadmin"))
def api_repo_quota_get(name: str):
    _ensure_visible(name)
    quota = store.get_repo_quotas().get(name)
    size = next((int(row.get("size_bytes") or 0) for row in store.repo_stats()
                 if row["name"] == name), 0)
    return jsonify({"ok": True, "repo": name, "size": size,
                    "size_text": vs.human_size(size),
                    "quota": int((quota or {}).get("bytes") or 0),
                    "quota_text": vs.human_size(int((quota or {}).get("bytes") or 0)),
                    "updated_at": (quota or {}).get("updated_at", ""),
                    "updated_by": (quota or {}).get("updated_by", "")})


@app.put("/admin/api/repos/<name>/quota")
@require(("admin", "superadmin"))
def api_repo_quota_put(name: str):
    _ensure_manage(name)
    data = body()
    try:
        limit = int(data.get("bytes") or 0)
    except (TypeError, ValueError):
        raise ApiError("配额必须是数字（字节）", 400)
    if limit < 0 or limit > 10 * 1024 ** 4:
        raise ApiError("配额必须在 0 到 10TB 之间（0 表示取消）", 400)
    if limit == 0:
        store.delete_repo_quota(name)
    else:
        store.set_repo_quota(name, limit, current_user())
    store.audit(current_user(), "repo-quota", name,
                "cleared" if limit == 0 else f"limit={limit}")
    return jsonify({"ok": True, "repo": name, "quota": limit})


@app.get("/admin/api/stats")
@require(("viewer", "admin", "superadmin"))
def api_stats():
    indexer.maybe_refresh()
    user, role = current_user(), role_of(current_user())
    allowed = _visible_names(user, role)
    rows = [r for r in store.repo_stats() if allowed is None or r["name"] in allowed]
    total_size = sum((r.get("size_bytes") or 0) for r in rows)
    total_rev = sum((r.get("revision") or 0) for r in rows)
    recent = sorted(rows, key=lambda r: r.get("last_changed") or "", reverse=True)[:8]
    shaped = [
        {
            "name": r["name"],
            "revision": r.get("revision") or 0,
            "last_changed": r.get("last_changed") or "",
            "last_author": r.get("last_author") or "",
            "last_message": r.get("last_message") or "",
            "size_bytes": r.get("size_bytes") or 0,
            "size_text": vs.human_size(r.get("size_bytes") or 0),
            "url": config.repo_url(r["name"]),
        }
        for r in recent
    ]
    return jsonify(
        {
            "ok": True,
            "totals": {
                "repos": len(rows),
                "size_bytes": total_size,
                "size_text": vs.human_size(total_size),
                "revisions": total_rev,
                "users": len(vs.list_users()) if role_of(current_user()) == "superadmin" else None,
                "admins": (len([a for a in store.list_admins() if a["role"] in ("admin", "superadmin")])
                           if role_of(current_user()) == "superadmin" else None),
                "recycled": len(store.list_recycle()) if role_of(current_user()) == "superadmin" else None,
            },
            "recent": shaped,
            "index": _index_status_for(role),
        }
    )


@app.get("/admin/api/search")
@require(("viewer", "admin", "superadmin"))
def api_search():
    query = (request.args.get("q") or "").strip().lower()
    if not query:
        return jsonify({"ok": True, "items": [], "deep": False})
    indexer.maybe_refresh()
    meta = store.get_repo_meta()
    allowed = _visible_names(current_user(), role_of(current_user()))
    hits = []
    for row in store.repo_stats():
        name = row["name"]
        if allowed is not None and name not in allowed:
            continue
        score = 0
        if query in name.lower():
            score = 200 - name.lower().index(query)
        elif pinyin_match.matches(query, name):
            score = 150
        description = (meta.get(name) or {}).get("description", "")
        if description and query in description.lower():
            score += 60
        elif description and pinyin_match.matches(query, description):
            score = max(score, 90)
        if score:
            hits.append({"repo": name, "path": "/", "kind": "repo", "score": score})

    # Path search is opt-in: a 1000+ repository server cannot afford to walk
    # every tree on each keystroke. Scope it to one repo, or to a bounded set.
    deep = request.args.get("deep") == "1"
    scope = (request.args.get("repo") or "").strip()
    if scope and (allowed is not None and scope not in allowed):
        raise ApiError("仓库不存在", 404)
    if not scope:
        existing = {(hit["repo"], hit["path"]) for hit in hits}
        for hit in store.search_commit_paths(query, allowed):
            if (hit["repo"], hit["path"]) not in existing:
                hits.append(hit)

    # Deep-branch bookkeeping: `scanned` counts repositories whose tree walk
    # finished, `total` is the candidate list length of this request, and
    # `partial` tells the UI that the budget (or the 400-hit cap) stopped it.
    deep_scanned = 0
    deep_total = 0
    if scope and vs.repo_exists(scope):
        for line in vs.repo_tree(scope):
            if query in line.lower():
                hits.append({"repo": scope, "path": line, "kind": "path", "score": 120})
        deep_scanned = deep_total = 1
    elif deep:
        known = {h["repo"] for h in hits}
        pool = [r["name"] for r in store.repo_stats()
                if allowed is None or r["name"] in allowed]
        candidates = [n for n in pool if n in known][:config.SEARCH_PATH_LIMIT]
        if not candidates:
            candidates = pool[:config.SEARCH_PATH_LIMIT]
        deep_total = len(candidates)
        deadline = time.monotonic() + config.SEARCH_PATH_BUDGET_MS / 1000.0
        for name in candidates:
            if time.monotonic() >= deadline:
                break
            complete = True
            for line in vs.repo_tree(name):
                if query in line.lower():
                    hits.append({"repo": name, "path": line, "kind": "path", "score": 80})
                    if len(hits) > 400:
                        complete = False
                        break
            if complete:
                deep_scanned += 1
            if len(hits) > 400:
                break

    hits.sort(key=lambda h: -h["score"])
    payload = {"ok": True, "items": hits[:60], "deep": deep, "scope": scope}
    if deep:
        payload["partial"] = deep_scanned < deep_total
        payload["scanned"] = deep_scanned
        payload["total"] = deep_total
    return jsonify(payload)


# ------------------------------------------------------------------- static --
@app.get("/")
def root_index():
    # DirectMode: no Apache redirect in front of the console.
    from flask import redirect
    return redirect("/login")


@app.get("/admin/")
@app.get("/admin")
def index():
    return send_from_directory(STATIC_DIR, "index.html")


@app.get("/admin/static/<path:filename>")
def static_files(filename: str):
    return send_from_directory(os.path.join(STATIC_DIR, "static"), filename)


# Root-level clean URLs proxy to /admin/ via Apache; serve the same SPA shell for
# every console route (the client router maps pathname -> view).
SPA_ROUTE_ROOTS = {
    "login", "info", "repo", "recycle", "audit", "admins", "users", "system",
    "me", "starred", "grant", "commits", "groups", "requests", "handovers",
    "backups", "assets", "production-import", "lifecycle", "sla",
    "access-audit", "access-review", "highrisk", "search", "notfound", "notices",
    "quality", "hygiene", "repos", "quality-report",
    "doc-completeness", "delivery-readiness",
}


@app.get("/admin/<path:spa_path>")
def admin_spa_fallback(spa_path: str):
    first = (spa_path or "").lstrip("/").split("/")[0]
    if first in ("api", "static") or first not in SPA_ROUTE_ROOTS:
        raise ApiError("页面不存在", 404)
    return send_from_directory(STATIC_DIR, "index.html")


@app.get("/<path:spa_path>")
def spa_fallback(spa_path: str):
    if not spa_path or spa_path.split("/")[0] not in SPA_ROUTE_ROOTS:
        raise ApiError("页面不存在", 404)
    return send_from_directory(STATIC_DIR, "index.html")


_INFLIGHT_LOCK = threading.Lock()
_INFLIGHT: dict[int, float] = {}
_REQUEST_SEQ = [0]
HANG_SECONDS = int(os.environ.get("VSVSN_HANG_SECONDS", "45"))


def _start_hang_watchdog() -> None:
    """If a request never returns, dump all thread stacks and let the task restart.

    A hung Python process keeps the scheduled task "running" forever, so the
    built-in restart never fires. Exiting after logging the stacks turns a silent
    outage into a self-healing event.
    """

    def loop() -> None:
        while True:
            time.sleep(10)
            with _INFLIGHT_LOCK:
                items = list(_INFLIGHT.items())
            if not items:
                continue
            oldest = min(items, key=lambda item: item[1])
            age = time.time() - oldest[1]
            if age <= HANG_SECONDS:
                continue
            logging.error("console hang: %d request(s) in flight, oldest %.0fs — dumping stacks",
                          len(items), age)
            try:
                with open(config.LOG_PATH + ".stacks", "a", encoding="utf-8") as fh:
                    fh.write(f"\n==== hang at {time.strftime('%Y-%m-%d %H:%M:%S')} "
                             f"({len(items)} in flight, oldest {age:.0f}s) ====\n")
                    faulthandler.dump_traceback(file=fh, all_threads=True)
            except Exception:
                pass
            logging.error("exiting so the scheduled task can restart the console")
            os._exit(70)

    threading.Thread(target=loop, name="vsadmin-hang-watchdog", daemon=True).start()


@app.before_request
def _track_request_start():
    _REQUEST_SEQ[0] += 1
    g.request_id = _REQUEST_SEQ[0]
    with _INFLIGHT_LOCK:
        _INFLIGHT[g.request_id] = time.time()


@app.after_request
def _track_request_end(response):
    request_id = getattr(g, "request_id", 0)
    started = 0.0
    with _INFLIGHT_LOCK:
        started = _INFLIGHT.pop(request_id, 0.0) or 0.0
    if started:
        duration = time.time() - started
        if duration > 3:
            logging.warning("slow request %s %s %.1fs", request.method, request.path, duration)
    return response


def create_app() -> Flask:
    store.init()
    _start_hang_watchdog()
    threading.Thread(target=_system_aux_loop, name="vsadmin-system-aux", daemon=True).start()
    threading.Thread(target=_request_expiry_loop, name="vsadmin-request-expiry", daemon=True).start()
    threading.Thread(target=_scheduler_loop, name="vsadmin-backup-scheduler", daemon=True).start()
    threading.Thread(target=_asset_report_loop, name="vsadmin-asset-report", daemon=True).start()
    threading.Thread(target=_audit_report_loop, name="vsadmin-audit-report", daemon=True).start()
    threading.Thread(target=_alert_loop, name="vsadmin-alert-loop", daemon=True).start()
    threading.Thread(target=_db_health_loop, name="vsadmin-db-health", daemon=True).start()
    threading.Thread(target=_drill_loop, name="vsadmin-drill-loop", daemon=True).start()
    threading.Thread(target=_svn_access_loop, name="vsadmin-svn-access", daemon=True).start()
    threading.Thread(target=_file_index_loop, name="vsadmin-file-index", daemon=True).start()
    if os.environ.get("VSVSN_DISABLE_REPO_TAGS_THREAD") != "1":
        threading.Thread(target=_repo_tags_loop, name="vsadmin-repo-tags-loop", daemon=True).start()
    if os.environ.get("VSVSN_DISABLE_QUALITY_REPORT_THREAD") != "1":
        threading.Thread(target=_quality_report_loop, name="vsadmin-quality-report", daemon=True).start()
    if os.environ.get("VSVSN_DISABLE_DOC_COMPLETENESS_THREAD") != "1":
        threading.Thread(target=_doc_completeness_loop, name="vsadmin-doc-completeness-loop", daemon=True).start()
    return app
