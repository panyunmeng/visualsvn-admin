"""系统设置的二次认证（step-up）：进设置页/保存前必须再输一次系统登录密码。

为什么需要：设置页能改模型、阈值、保留策略，超管账号被借用（或浏览器没锁屏）时，
一次误点就能改掉生产行为；仅靠角色不够，要求用**当前登录账号的密码**再确认一次。
口令校验走 VisualSVN htpasswd（与 Basic 登录同一套），不另存第二份密码。

令牌是 HMAC 签名的短时票据（默认 10 分钟），绑定用户名与来源 IP；服务重启即失效
（密钥在 meta 里，但票据不落库），不需要会话存储。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time

import store

SECRET_KEY = "settings_step_up_secret"
DEFAULT_TTL = 600
_HEADER = "X-VSVN-Step-Up"


def _secret() -> bytes:
    raw = str(store.get_meta(SECRET_KEY, "") or "")
    if not raw:
        raw = secrets.token_hex(32)
        store.set_meta(SECRET_KEY, raw)
    return raw.encode("ascii")


def _encode(payload: dict) -> str:
    body = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(body).decode("ascii").rstrip("=")


def _sign(body: str) -> str:
    return hmac.new(_secret(), body.encode("ascii"), hashlib.sha256).hexdigest()


def issue(username: str, ip: str = "", ttl: int = DEFAULT_TTL) -> dict:
    """给通过密码校验的账号签一张短时票据。"""
    now = int(time.time())
    payload = {"u": str(username or "").lower(), "ip": str(ip or ""),
               "exp": now + max(60, int(ttl)), "n": secrets.token_hex(6)}
    body = _encode(payload)
    return {"token": body + "." + _sign(body), "expires_at": payload["exp"],
            "ttl_seconds": payload["exp"] - now}


def verify(token: str, username: str, ip: str = "") -> bool:
    text = str(token or "").strip()
    if "." not in text:
        return False
    body, _, signature = text.rpartition(".")
    if not body or not hmac.compare_digest(_sign(body), signature):
        return False
    try:
        padded = body + "=" * (-len(body) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
    except (ValueError, OSError):
        return False
    if int(payload.get("exp") or 0) < int(time.time()):
        return False
    if str(payload.get("u") or "") != str(username or "").lower():
        return False
    recorded_ip = str(payload.get("ip") or "")
    if recorded_ip and ip and recorded_ip != str(ip):
        return False
    return True


def header_name() -> str:
    return _HEADER
