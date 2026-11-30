"""SVN 访问日志解析/增量读取（rc20 修复访问审计数据全废的根因层）。

格式以安装器写入的 Apache CustomLog 为准（实测验收机
``C:\\ProgramData\\VisualSVN Server\\logs\\svn-access.log``）::

    "%{%Y-%m-%dT%H:%M:%S}t|%u|%a|%{SVN-ACTION}e|%m|%U|%s"

即 7 段：时间戳|用户|IP|SVN-ACTION|HTTP 方法|转义后的请求 URL|状态码；
历史文件里还混有 8 段旧格式（末尾多一个响应字节数）和携带损坏时间戳的旧行。
旧行**不丢弃**：解析失败计入 ``failures`` 并保留样例行，由控制台展示“解析失败 N 行”。

设计边界：
* 纯标准库、无 IO 副作用（读取函数只读文件并返回增量），便于单测；
* 解析失败绝不静默丢弃：调用方把 failures/样例写进 meta 并在运维页展示；
* 轮转：记录 ``(path, inode, offset)``；文件被替换（inode 变化或 size < offset）时，
  若存在 ``access.log.1`` 一类轮转文件，先从旧偏移读完轮转文件尾部，再从头读新文件。
"""
from __future__ import annotations

import os
import re
from datetime import datetime

LOG_SUFFIX = ".log"
_TIMESTAMP_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?$")
_SVN_ACTION_PATH_RE = re.compile(r"(?<![\w.])(/[^\s]*)(?:\s+r\d+)?$")
_SVN_TS_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})")

READ_ACTIONS = {"checkout", "update", "switch", "diff", "status", "log", "info",
                "blame", "export", "checkout-or-export", "propget", "list", "ls"}
WRITE_ACTIONS = {"commit", "lock", "unlock", "propedit", "propchange", "copy",
                 "move", "merge", "mkdir"}
DELETE_ACTIONS = {"delete", "rm"}
READ_METHODS = {"GET", "PROPFIND", "REPORT", "OPTIONS", "HEAD"}
WRITE_METHODS = {"PUT", "MKACTIVITY", "CHECKOUT", "MERGE", "PROPPATCH", "POST", "MKCOL"}


class ParseError(ValueError):
    """一条日志行不可解析（调用方计数，不静默丢弃）。"""


def _decode_percent(text: str) -> str:
    """解码 ``%E4%B8%AD``（最多两次，兼容客户端双重编码）与 Apache 的 ``\\xHH``。"""
    from urllib.parse import unquote

    raw = str(text or "")
    for _ in range(2):
        decoded = unquote(raw)
        if decoded == raw:
            break
        raw = decoded
    if "\\x" in raw:
        pieces = []
        index = 0
        while index < len(raw):
            match = re.match(r"\\x([0-9A-Fa-f]{2})", raw[index:])
            if not match:
                pieces.append(raw[index])
                index += 1
                continue
            byte_start = index
            data = bytearray()
            while True:
                match = re.match(r"\\x([0-9A-Fa-f]{2})", raw[byte_start:])
                if not match:
                    break
                data.append(int(match.group(1), 16))
                byte_start += 4
            try:
                pieces.append(data.decode("utf-8"))
            except UnicodeDecodeError:
                pieces.append(data.decode("gb18030", "replace"))
            index = byte_start
        raw = "".join(pieces)
    return raw


def classify_action(action_token: str, method: str) -> str:
    """返回 read/write/delete；SVN-ACTION 优先，缺失时按 HTTP 方法兜底。"""
    token = str(action_token or "").strip().split(" ")[0].lower()
    if token in DELETE_ACTIONS:
        return "delete"
    if token in WRITE_ACTIONS:
        return "write"
    if token in READ_ACTIONS:
        return "read"
    method_upper = str(method or "").strip().upper()
    if method_upper == "DELETE":
        return "delete"
    if method_upper in WRITE_METHODS:
        return "write"
    return "read"


def action_path(action_token: str) -> str:
    """从 SVN-ACTION 里取请求路径（``update /trunk/src r12`` -> ``/trunk/src``）。"""
    match = _SVN_ACTION_PATH_RE.search(str(action_token or ""))
    if not match:
        return ""
    return _decode_percent(match.group(1).rstrip("/")) or "/"


def split_uri(uri: str, prefix: str = "") -> tuple[str, str]:
    """把请求 URL 拆成 (repo, path)。

    * 仓库根 ``/<prefix>/<repo>/`` -> (repo, "/")；
    * ``/<prefix>/<repo>/!svn/rvr/12/dir/a.c`` -> (repo, "/dir/a.c")；
    * ``/<prefix>/<repo>/!svn/me``、``!svn/act/...`` 这类无路径 URL 由 SVN-ACTION 提供；
    * 服务器根 ``/<prefix>/``（未带仓库）-> ("", "/")。
    """
    raw = _decode_percent(str(uri or "").split("?")[0])
    prefix = ("/" + str(prefix or "").strip("/")) if str(prefix or "").strip("/") else ""
    if prefix:
        if raw == prefix or raw == prefix + "/":
            return "", "/"
        if raw.startswith(prefix + "/"):
            rest = raw[len(prefix) + 1:]
        else:
            return "", _decode_percent(raw) or "/"
    else:
        rest = raw.lstrip("/")
    repo, _, tail = rest.partition("/")
    if not repo or repo.startswith("!"):
        return "", raw or "/"
    tail = "/" + tail if tail else "/"
    match = re.match(r"^/!svn/(rvr|bc|rbc)/\d+(?:/(.*))?$", tail)
    if match:
        return repo, "/" + (match.group(2) or "")
    match = re.match(r"^/!svn/txr/\d+-\d+(?:/(.*))?$", tail)
    if match:
        return repo, "/" + (match.group(1) or "")
    if tail.startswith("/!svn/"):
        return repo, "/"
    return repo, _decode_percent(tail)


def parse_line(line: str, prefix: str = "") -> dict:
    """解析一行日志；不可解析抛 ParseError（带原因，供计数与样例展示）。"""
    raw_line = str(line or "").rstrip("\r\n")
    if not raw_line.strip():
        raise ParseError("empty")
    parts = raw_line.split("|")
    if len(parts) not in (7, 8):
        raise ParseError("字段数=%d（期望 7 或 8）" % len(parts))
    stamp = parts[0].strip()
    if not _TIMESTAMP_RE.match(stamp):
        raise ParseError("时间戳不是 ISO 格式（疑似旧格式/编码损坏行）")
    try:
        moment = datetime.fromisoformat(stamp)
    except ValueError as exc:
        raise ParseError("时间戳解析失败") from exc
    method = parts[4].strip().upper()
    status_text = parts[6].strip()
    status = int(status_text) if status_text.isdigit() else 0
    bytes_value = 0
    if len(parts) == 8 and parts[7].strip().isdigit():
        bytes_value = int(parts[7].strip())
    uri = parts[5].strip()
    action_token = _decode_percent(parts[3].strip())
    action = classify_action(action_token, method)
    repo, rel_path = split_uri(uri, prefix)
    # !svn/me、!svn/act/... 这类 URL 本身不含被访问路径，SVN-ACTION 里才有；
    # 只有从 ACTION 取路径时才覆盖，避免把 rvr/txr 已还原出来的路径冲掉。
    from_action = action_path(action_token)
    if from_action and (rel_path == "/" or "!svn/me" in uri or "/!svn/act/" in uri):
        rel_path = from_action
    username = parts[1].strip()
    if username == "-":
        username = ""
    ip = parts[2].strip()
    if ip == "-":
        ip = ""
    return {
        "ts": moment.astimezone().isoformat(timespec="seconds"),
        "ts_epoch": moment.timestamp(),
        "username": username,
        "ip": ip,
        "action": action,
        "action_token": action_token[:120],
        "method": method,
        "repo": repo,
        "path": rel_path,
        "uri": uri[:500],
        "status": status,
        "bytes": bytes_value,
        "source": "new",
        "parsed": 1,
    }


def _rotated_candidates(path: str) -> list[str]:
    base = os.path.dirname(path) or "."
    candidates = [path + ".1"]
    if path.lower().endswith(LOG_SUFFIX):
        candidates.append(path + ".1")
        candidates.append(path[:-1] + ".1")
    try:
        names = sorted(os.listdir(base))
    except OSError:
        names = []
    stem = os.path.basename(path).split(".")[0]
    for name in names:
        if name != os.path.basename(path) and name.startswith(stem + ".") \
                and name.lower().endswith((".log", ".1", ".old", ".bak")):
            candidates.append(os.path.join(base, name))
    seen, ordered = set(), []
    for item in candidates:
        if item not in seen and os.path.isfile(item):
            seen.add(item)
            ordered.append(item)
    return ordered


def _stat_id(path: str) -> tuple[int, float]:
    try:
        info = os.stat(path)
    except OSError:
        return 0, 0.0
    return int(getattr(info, "st_ino", 0) or 0), float(info.st_size)


def _read_from(path: str, offset: int) -> bytes:
    with open(path, "rb") as handle:
        handle.seek(max(0, int(offset)))
        return handle.read()


def read_increment(path: str, state: dict | None = None, prefix: str = "",
                   rotated_tail_limit: int = 2 * 1024 * 1024) -> dict:
    """增量读取：返回 {events, failures, samples, state, read_from_rotated}。

    ``state`` 形如 ``{"path","inode","offset","tail_fingerprint"}``，由调用方持久化；
    解析失败的行不进入 events，但计入 failures 并保留最多 5 条样例行首 160 字符。
    """
    state = dict(state or {})
    inode, size = _stat_id(path)
    if not inode:
        return {"events": [], "failures": 0, "samples": [], "state": state,
                "read_from_rotated": 0}
    previous = state if state.get("path") == path else {}
    prev_offset = int(previous.get("offset") or 0)
    prev_inode = int(previous.get("inode") or 0)
    events: list[dict] = []
    failures = 0
    samples: list[str] = []
    read_from_rotated = 0

    def consume(raw: bytes) -> None:
        nonlocal failures
        for raw_line in raw.split(b"\n"):
            if not raw_line.strip():
                continue
            text = raw_line.decode("utf-8", "replace")
            try:
                events.append(parse_line(text, prefix))
            except ParseError as exc:
                failures += 1
                if len(samples) < 5:
                    samples.append("%s | %s" % (str(exc)[:60], text[:160]))


    if not previous:
        consume(_read_from(path, 0))
    elif inode != prev_inode or size < prev_offset:
        # 轮转/重建：先补读旧文件尾部（从上次偏移开始），再读新文件全文
        for rotated in _rotated_candidates(path):
            rot_inode, rot_size = _stat_id(rotated)
            if rot_size and rot_size >= prev_offset and prev_offset < rot_size:
                tail = _read_from(rotated, prev_offset)
                if len(tail) > rotated_tail_limit:
                    tail = tail[-rotated_tail_limit:]
                consume(tail)
                read_from_rotated = len(tail)
            break
        consume(_read_from(path, 0))
    else:
        consume(_read_from(path, prev_offset))

    # 去重：轮转/重建后可能在边界的半行重复
    fingerprint = ""
    if events:
        last = events[-1]
        fingerprint = "%s|%s|%s|%s|%s" % (last["ts_epoch"], last["username"],
                                          last["method"], last["uri"], last["status"])
        previous_fp = previous.get("tail_fingerprint") or ""
        if previous_fp and fingerprint == previous_fp and previous.get("offset") == 0:
            events.pop()
    new_state = {
        "path": path,
        "inode": inode,
        "offset": size,
        "tail_fingerprint": fingerprint,
    }
    return {"events": events, "failures": failures, "samples": samples,
            "state": new_state, "read_from_rotated": read_from_rotated}
