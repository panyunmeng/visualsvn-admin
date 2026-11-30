"""Semantic review of one commit snapshot through an OpenAI-compatible model.

This is the second funnel stage of the rc20 code-review feature.  A
deterministic first stage (``is_critical_change``) decides whether a commit
touches interrupt handlers, drivers, state machines, protocols or parameter
calculation; only those commits are sent to the model, so the paid call rate
stays proportional to the risky part of the change stream.

Design constraints (user request, rc20):

* The module is a pure library.  It never reads files, environment variables or
  the database and never writes logs.  The caller injects the configuration
  (``provider``/``base_url``/``model``/``api_key``/``timeout``) and may inject
  ``transport`` plus ``sleep`` so the tests run offline and instant.
* The funnel stage one whitelist (:data:`DEFAULT_CRITICAL_PATTERNS`) is a
  parameter of ``is_critical_change``/``review_snapshot`` and may also come from
  the ``review`` config section, so it can be extended without editing here.
* No state is kept across calls (no failure counter, no cooldown): circuit
  breaking belongs to the caller's model pool, not to this module.
* The prompt carries only diff hunks, the touched-function context supplied by
  the caller (which may include the relevant header declarations) and the
  commit message; a single request is capped at ``MAX_INPUT_TOKENS``.
* The output is a JSON array whose every entry is anchored to ``path`` and
  ``line``.  Entries without an anchor are dropped, because a review comment
  nobody can locate in the file is not actionable.
* Runtime failures never raise and never block the caller: timeouts, HTTP
  errors and unparseable output degrade to ``issues=[]`` plus ``error``.
* The API key only ever lives in the ``Authorization`` header.  It must not
  appear in a result, an exception message, a log or ``repr()``.

Public contract::

    result = review_snapshot(snapshot, config)
    # {"issues": [{"path", "line", "severity", "issue", "suggestion", "snippet"}],
    #  "truncated": bool, "model": str, "duration_ms": int, "skipped": bool}
    # plus "error": str when the call degraded or the config is incomplete.

``skipped`` means the funnel dropped the commit (or there was nothing
reviewable), so no request was sent and the transport call count stays zero.
"""
from __future__ import annotations

import json
import math
import re
import time
import urllib.error
import urllib.request

# --------------------------------------------------------------- constants --
DEFAULT_PROVIDER = "deepseek"
DEFAULT_BASE_URL = "https://api.deepseek.com/v1"
DEFAULT_MODEL = "deepseek-flash"
DEFAULT_TIMEOUT = 25.0
DEFAULT_MAX_TOKENS = 1500
DEFAULT_RETRIES = 1
DEFAULT_BACKOFF = 2.0
DEFAULT_BACKOFF_429 = 4.0
MAX_INPUT_TOKENS = 20000
SEVERITIES = ("info", "warn", "error")
DEFAULT_SEVERITY = "info"
PROMPT_TRUNCATION_NOTE = "（超出单次输入上限，后续变更未纳入本次评审）"
NOTE_RESERVE_TOKENS = 80

# Chinese tokenizers spend roughly one token per Han character while C source
# is closer to one token per 3-4 characters; the prompt mixes both, so 2.5 is a
# conservative middle.  Under-estimating tokens would exceed the provider cap
# and fail the request, over-estimating merely sends fewer files; the failure
# modes are not symmetric, so bias towards truncating early.
CHARS_PER_TOKEN = 2.5

MAX_ISSUE_CHARS = 500
MAX_SUGGESTION_CHARS = 500
MAX_SNIPPET_CHARS = 300
MAX_LOG_CHARS = 1500

PROVIDER_DEFAULTS = {
    "deepseek": DEFAULT_BASE_URL,
    "siliconflow": "https://api.siliconflow.cn/v1",
}

BINARY_EXTENSIONS = (
    ".hex", ".bin", ".a", ".lib", ".o", ".obj", ".elf", ".map",
    ".pdf", ".zip", ".7z", ".rar", ".xlsx", ".xls", ".docx", ".doc",
    ".schdoc", ".schlib", ".pcbdoc", ".pcblib", ".prjpcb", ".svn",
    ".png", ".jpg", ".jpeg", ".gif", ".bmp", ".ico", ".svg", ".webp",
    ".woff", ".woff2", ".ttf", ".eot", ".mp3", ".mp4", ".iso", ".exe",
    ".dll", ".so", ".pyc", ".db",
)

DELETED_CHANGES = ("D", "DELETE", "DELETED", "删除")

SYSTEM_PROMPT = (
    "你是嵌入式电机控制固件（C 语言）的代码评审助手。"
    "只评审本次 diff 中的新增/修改行，指出可能导致错误行为的缺陷、风险或明显的约定问题。"
    "不评价提交日志质量，不给分数，不做合格/不合格判定。"
    "每条意见必须锚定到一个具体文件 path 和一个新文件行号 line（整数）；"
    "找不到锚点的意见不要输出。"
    "severity 只能取 info / warn / error：error=会导致错误行为或崩溃；"
    "warn=有风险或违反约定；info=改进建议。"
    "suggestion 必须可执行；snippet 抄写对应的改动行，可省略。"
    "没有问题时输出 []。"
    "只输出 JSON 数组，不要输出说明文字或 Markdown 代码块。"
    "数组元素格式示例："
    '{"path": "src/motor_it.c", "line": 42, "severity": "warn", '
    '"issue": "缺少中断挂起位清除", "suggestion": "退出前写 NVIC_ICPR", '
    '"snippet": "if (flag) {"}'
)

# Funnel stage one.  Filename/path heuristics are intentionally explicit rather
# than clever: the list is reviewed with the user and is expected to be tuned.
# They match the basename of a C source/header only, so a directory called
# ``protocol`` does not pull every file under it into the paid path.
#
# 状态机与参数计算用显式白名单，不用 state*/param* 前缀通配：后者按字面会命中
# status.c / parameter_ui.c 这类普通文件，把付费通道开得比需求宽。清单本身是
# ``is_critical_change(files, patterns=...)`` 的参数，默认值如下，用户以后可以
# 传入自己的 [(名字, 正则)] 覆盖，不需要改本模块。
DEFAULT_CRITICAL_PATTERNS: tuple[tuple[str, str], ...] = (
    ("interrupt", r"(?:^|/)[^/]+_(?:it|irq)\.(?:c|h)$"),
    ("driver", r"(?:^|/)drv_[^/]*\.(?:c|h)$"),
    ("motor", r"(?:^|/)motor_[^/]*\.(?:c|h)$"),
    ("foc", r"(?:^|/)foc[^/]*\.(?:c|h)$"),
    ("state-machine", r"(?:^|/)state_machine[^/]*\.(?:c|h)$"),
    ("fsm", r"(?:^|/)[^/]*_fsm[^/]*\.(?:c|h)$"),
    ("protocol", r"(?:^|/)protocol[^/]*\.(?:c|h)$"),
    ("param-calc", r"(?:^|/)param_calc[^/]*\.(?:c|h)$"),
    ("param-motor", r"(?:^|/)param_motor[^/]*\.(?:c|h)$"),
    ("param-protect", r"(?:^|/)param_protect[^/]*\.(?:c|h)$"),
)

# Content markers catch interrupt code that lives in a generically named file
# (``main.c``, ``app.c``).  Only unambiguous interrupt vocabulary is listed so
# an ordinary ``while (1)`` loop does not trigger a paid review.
_CONTENT_MARKERS = ("nvic", "irqhandler", "__isr", "#pragma vector")

_AUTH_RE = re.compile(r"(?i)(authorization|api[_-]?key|bearer)\s*[:=]\s*\S+")
_HEADERS_DICT_RE = re.compile(r"(?i)\s*headers?\s*[:=]\s*\{[^}]*\}")


# ------------------------------------------------------------------ errors --
class ReviewError(Exception):
    """Request or parse failure; callers see it only inside ``error``."""


# ------------------------------------------------------------------ utils --
def estimate_tokens(text: str) -> int:
    """Rough token estimate used for the 20k input cap (chars / 2.5)."""
    return int(math.ceil(len(str(text or "")) / CHARS_PER_TOKEN))


def sanitize_error(message, api_key: str = "") -> str:
    """Return a short error string that is safe to store or display."""
    text = str(message or "")
    if api_key:
        text = text.replace(api_key, "[redacted]")
    text = _HEADERS_DICT_RE.sub("", text)
    text = _AUTH_RE.sub(lambda m: m.group(1) + ": [redacted]", text)
    lowered = text.lower()
    if "header" in lowered:
        text = text[:lowered.index("header")]
    text = " ".join(text.split())
    return (text or "review-request-failed")[:300]


def normalize_config(config=None) -> dict:
    """Read provider settings from a caller-supplied object.

    Accepts either the flat shape ``{"base_url", "model", "api_key", ...}`` or
    the ``llm-config.json`` shape ``{"review": {"provider", "base_url",
    "models": [...], "api_key"}}`` so the API layer can pass the review section
    straight through.  Nothing is loaded from disk or the environment here.
    """
    raw = config if isinstance(config, dict) else {}
    section = raw.get("review") if isinstance(raw.get("review"), dict) else raw
    provider = str(section.get("provider") or raw.get("provider") or DEFAULT_PROVIDER)
    base_url = str(section.get("base_url") or raw.get("base_url") or "").rstrip("/")
    if not base_url:
        base_url = PROVIDER_DEFAULTS.get(provider, DEFAULT_BASE_URL).rstrip("/")
    model = str(section.get("model") or raw.get("model") or "")
    if not model:
        models = section.get("models") or raw.get("models") or []
        if isinstance(models, (list, tuple)) and models:
            model = str(models[0])
    if not model:
        model = DEFAULT_MODEL
    return {
        "provider": provider,
        "base_url": base_url,
        "model": model,
        "api_key": str(section.get("api_key") or raw.get("api_key") or ""),
        "timeout": _as_float(section.get("timeout", raw.get("timeout")), DEFAULT_TIMEOUT),
        "max_tokens": _as_int(section.get("max_tokens", raw.get("max_tokens")),
                              DEFAULT_MAX_TOKENS),
        "retries": _as_int(section.get("retries", raw.get("retries")), DEFAULT_RETRIES),
        # Optional funnel whitelist override; see compile_critical_patterns().
        "critical_patterns": section.get("critical_patterns",
                                         raw.get("critical_patterns")),
    }


def _as_float(value, fallback: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return float(fallback)
    return number if number > 0 else float(fallback)


def _as_int(value, fallback: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return int(fallback)
    return number if number >= 0 else int(fallback)


def _iter_files(files) -> list:
    """Accept either a file list or a whole snapshot dict with ``files``."""
    if isinstance(files, dict):
        files = files.get("files")
    if not isinstance(files, (list, tuple)):
        return []
    return [item for item in files if isinstance(item, dict)]


def _normalized_path(item: dict) -> str:
    path = item.get("path")
    return str(path).strip().replace("\\", "/") if isinstance(path, str) else ""


def _change(item: dict) -> str:
    return str(item.get("change") or "M").strip().upper()


def _is_binary(path: str) -> bool:
    lowered = path.lower()
    return any(lowered.endswith(ext) for ext in BINARY_EXTENSIONS)


def _hunk_texts(item: dict) -> list[str]:
    hunks = item.get("hunks")
    if not isinstance(hunks, (list, tuple)):
        return []
    texts = []
    for hunk in hunks:
        if isinstance(hunk, dict) and hunk.get("text"):
            texts.append(str(hunk["text"]))
        elif isinstance(hunk, str) and hunk:
            texts.append(hunk)
    return texts


def _context_text(item: dict) -> str:
    value = item.get("function_context")
    return str(value) if isinstance(value, str) else ""


def _reviewable(item: dict) -> bool:
    """Reviewable = not deleted, not binary, and has some text to show."""
    path = _normalized_path(item)
    if not path or _is_binary(path):
        return False
    if _change(item) in DELETED_CHANGES:
        return False
    return bool(_hunk_texts(item) or _context_text(item))


# --------------------------------------------------------- funnel stage 1 --
def compile_critical_patterns(patterns=None) -> tuple[tuple[str, re.Pattern], ...]:
    """Turn a caller-supplied pattern set into ``[(name, compiled), ...]``.

    ``patterns`` may be ``None`` (use :data:`DEFAULT_CRITICAL_PATTERNS`), a
    sequence of ``(name, regex)`` pairs, a ``{name: regex}`` mapping, or a list
    of bare regex strings (the pattern itself becomes the reason name).  A regex
    may be a string or an already compiled ``re.Pattern``.  This is the only
    place that compiles, so callers can extend the whitelist without touching
    the module and the ``review`` config section may carry its own list.
    """
    source = patterns if patterns is not None else DEFAULT_CRITICAL_PATTERNS
    if not source:
        source = DEFAULT_CRITICAL_PATTERNS
    if isinstance(source, dict):
        source = list(source.items())
    compiled: list[tuple[str, re.Pattern]] = []
    for item in source:
        if isinstance(item, str):
            name = item
            raw = item
        elif isinstance(item, (list, tuple)) and len(item) >= 2:
            name = str(item[0])
            raw = item[1]
        else:
            continue
        if hasattr(raw, "search"):
            compiled.append((name, raw))
            continue
        try:
            compiled.append((name, re.compile(str(raw), re.IGNORECASE)))
        except re.error:
            continue
    return tuple(compiled)


def critical_reason(files, patterns=None) -> str:
    """Return the first funnel hit (empty string when not critical).

    The reason text is machine-friendly: the rule name from the pattern list
    (``interrupt``/``driver``/``motor``/``foc``/``state-machine``/``fsm``/
    ``protocol``/``param-calc``/``param-motor``/``param-protect`` by default) or
    ``interrupt-content:<marker>`` for content markers.  The API layer can log
    it to explain why a commit consumed a paid call.
    """
    compiled = compile_critical_patterns(patterns)
    for item in _iter_files(files):
        if not _reviewable(item):
            continue
        path = _normalized_path(item)
        for name, pattern in compiled:
            if pattern.search(path):
                return name
        content = " ".join(_hunk_texts(item) + [_context_text(item)]).lower()
        for marker in _CONTENT_MARKERS:
            if marker in content:
                return "interrupt-content:" + marker
    return ""


def is_critical_change(files, patterns=None) -> bool:
    """Pure funnel helper: does the change touch a risky embedded module?"""
    return bool(critical_reason(files, patterns))


# --------------------------------------------------------- prompt builder --
def _meta_block(snapshot: dict) -> str:
    revision = snapshot.get("revision", "")
    author = str(snapshot.get("author") or "")
    log = str(snapshot.get("log") or "")[:MAX_LOG_CHARS]
    lines = [f"提交 r{revision}｜作者 {author}".strip()]
    if log:
        lines.append("提交说明：" + log)
    lines.append("请只评审以下变更片段（hunk 中 + 行为新文件内容，line 按新文件行号计）：")
    return "\n".join(lines)


def _hunk_header(hunk: dict) -> str:
    old_start = hunk.get("old_start", "")
    new_start = hunk.get("new_start", "")
    return f"@@ -{old_start} +{new_start} @@"


def _file_block(item: dict) -> str:
    path = _normalized_path(item)
    lines = [f"### 文件：{path}（{_change(item)}）"]
    hunks = item.get("hunks")
    if isinstance(hunks, (list, tuple)):
        for hunk in hunks:
            if isinstance(hunk, dict):
                text = str(hunk.get("text") or "")
                if text:
                    lines.append(_hunk_header(hunk))
                    lines.append(text)
            elif isinstance(hunk, str) and hunk:
                lines.append(hunk)
    context = _context_text(item)
    if context:
        lines.append("【被改函数上下文】")
        lines.append(context)
    return "\n".join(lines)


def build_prompt(snapshot, max_input_tokens: int = MAX_INPUT_TOKENS) -> dict:
    """Build the chat messages for one snapshot under the token cap.

    Returns ``{"messages", "system", "user", "truncated", "files",
    "estimated_tokens"}``.  ``files`` lists the paths actually included; an
    empty list means there was nothing reviewable (caller should skip).
    Truncation happens in file order so the prompt always starts with the first
    file the reviewer would want to see.
    """
    snap = snapshot if isinstance(snapshot, dict) else {}
    system = SYSTEM_PROMPT
    header = _meta_block(snap)
    blocks = []
    for item in _iter_files(snap):
        if not _reviewable(item):
            continue
        blocks.append((_normalized_path(item), _file_block(item)))

    used = estimate_tokens(system) + estimate_tokens(header)
    remaining = max_input_tokens - used - NOTE_RESERVE_TOKENS
    body: list[str] = []
    included: list[str] = []
    truncated = False
    for path, block in blocks:
        cost = estimate_tokens(block)
        if cost <= remaining:
            body.append(block)
            included.append(path)
            remaining -= cost
            continue
        if not body:
            # The very first reviewable file alone exceeds the cap.  Cutting its
            # text keeps the prompt usable; dropping it would silently review
            # nothing while still paying for a request.
            keep_chars = max(0, int(remaining * CHARS_PER_TOKEN))
            if keep_chars > 0:
                body.append(block[:keep_chars] + "\n...（本文件超出单次输入上限，已截断）")
                included.append(path)
        truncated = True
        break

    user = header
    if body:
        user += "\n\n" + "\n\n".join(body)
    if truncated:
        user += "\n" + PROMPT_TRUNCATION_NOTE
    return {
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        "system": system,
        "user": user,
        "truncated": truncated,
        "files": included,
        "estimated_tokens": estimate_tokens(system) + estimate_tokens(user),
    }


# ------------------------------------------------------------- output parse --
def _coerce_text(item: dict, key: str, limit: int) -> str:
    value = item.get(key)
    if value is None:
        return ""
    return " ".join(str(value).split())[:limit]


def _normalize_issues(items) -> list[dict]:
    issues: list[dict] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        path = item.get("path")
        line = item.get("line")
        # Anchoring rule: an entry without a locatable path+line is not
        # actionable, so it is dropped.  bool is an int subclass in Python but
        # JSON ``true`` is never a line number, hence the explicit exclusion.
        if not isinstance(path, str) or not path.strip():
            continue
        if isinstance(line, bool) or not isinstance(line, int):
            continue
        severity = str(item.get("severity") or "").strip().lower()
        if severity not in SEVERITIES:
            severity = DEFAULT_SEVERITY
        issues.append({
            "path": path.strip()[:300],
            "line": line,
            "severity": severity,
            "issue": _coerce_text(item, "issue", MAX_ISSUE_CHARS),
            "suggestion": _coerce_text(item, "suggestion", MAX_SUGGESTION_CHARS),
            "snippet": _coerce_text(item, "snippet", MAX_SNIPPET_CHARS),
        })
    return issues


def _extract_payload(text: str):
    """Return the first plausible issues array/object, or None."""
    raw = str(text or "").strip()
    if not raw:
        return None
    decoder = json.JSONDecoder()
    pos = raw.find("[")
    while pos >= 0:
        try:
            data, _end = decoder.raw_decode(raw[pos:])
        except ValueError:
            data = None
        if isinstance(data, list) and (not data or any(isinstance(x, dict) for x in data)):
            return data
        pos = raw.find("[", pos + 1)
    pos = raw.find("{")
    while pos >= 0:
        try:
            data, _end = decoder.raw_decode(raw[pos:])
        except ValueError:
            data = None
        if isinstance(data, dict) and isinstance(data.get("issues"), list):
            return data["issues"]
        pos = raw.find("{", pos + 1)
    return None


def parse_issues(text: str) -> list[dict]:
    """Extract and normalize the issue array from a model reply.

    Tolerates explanation text and ``` fences around the JSON.  Raises
    :class:`ReviewError` when no array can be found; the caller retries once and
    then degrades instead of raising to its own caller.
    """
    payload = _extract_payload(text)
    if payload is None:
        raise ReviewError("unparseable-model-output")
    return _normalize_issues(payload)


# ------------------------------------------------------------------ client --
class ReviewClient:
    """OpenAI-compatible chat client with the rc20 retry policy.

    ``transport(url, headers, payload, timeout) -> (status, text)`` is
    injectable; a three-argument fake is also accepted.  ``sleep`` is injectable
    so tests do not wait the real 2s/4s backoff.
    """

    def __init__(self, config=None, *, transport=None, sleep=None,
                 critical_patterns=None):
        cfg = normalize_config(config)
        self.provider = cfg["provider"]
        self.base_url = cfg["base_url"]
        self.model = cfg["model"]
        self.timeout = cfg["timeout"]
        self.max_tokens = cfg["max_tokens"]
        self.retries = cfg["retries"]
        self.backoff = DEFAULT_BACKOFF
        self.backoff_429 = DEFAULT_BACKOFF_429
        self._api_key = cfg["api_key"]
        patterns = critical_patterns if critical_patterns is not None else \
            cfg.get("critical_patterns")
        self.critical_patterns = compile_critical_patterns(patterns)
        self.transport = transport or self._http_post
        self.sleep = sleep or time.sleep

    def __repr__(self) -> str:
        # Explicit repr: never interpolate self.__dict__ or the key would leak.
        return (f"ReviewClient(provider={self.provider!r}, model={self.model!r}, "
                f"base_url={self.base_url!r}, configured={self.available()})")

    __str__ = __repr__

    def available(self) -> bool:
        return bool(self.base_url and self.model and self._api_key)

    def _headers(self) -> dict:
        return {"Content-Type": "application/json",
                "Authorization": "Bearer " + self._api_key}

    def _payload(self, messages: list[dict]) -> dict:
        return {
            "model": self.model,
            "temperature": 0,
            "max_tokens": self.max_tokens,
            "messages": messages,
        }

    def _http_post(self, url: str, headers: dict, payload: dict, timeout: float):
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(url, data=data, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                status = int(getattr(response, "status", 200) or 200)
                return status, response.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            try:
                body = exc.read().decode("utf-8", "replace")
            except Exception:  # noqa: BLE001 - body is best effort only
                body = ""
            return int(exc.code or 0), body

    def _call(self, payload: dict) -> tuple[int, str]:
        url = self.base_url.rstrip("/") + "/chat/completions"
        headers = self._headers()
        try:
            return self.transport(url, headers, payload, self.timeout)
        except TypeError:
            # Compatibility with simple fakes defined as (url, headers, payload).
            return self.transport(url, headers, payload)
        except (TimeoutError, OSError) as exc:
            raise ReviewError("timeout: " + sanitize_error(exc, self._api_key)) from exc

    def _request_with_retry(self, messages: list[dict]) -> tuple[list[dict], str]:
        """Return ``(issues, error)``; retries once per the rc20 policy."""
        last_error = "review-request-failed"
        attempts = self.retries + 1
        for attempt in range(attempts):
            last_status = 0
            try:
                status, text = self._call(self._payload(messages))
                last_status = int(status or 0)
            except ReviewError as exc:
                last_error = sanitize_error(exc, self._api_key)
            except Exception as exc:  # noqa: BLE001 - degrade, never raise
                last_error = sanitize_error(exc, self._api_key)
            else:
                if last_status == 200 and text:
                    try:
                        return parse_issues(text), ""
                    except ReviewError as exc:
                        last_error = str(exc)
                else:
                    last_error = last_error if last_status == 0 else f"http-{last_status}"
                    if last_status == 429:
                        last_error = "http-429"
            if attempt + 1 < attempts:
                wait = self.backoff * (attempt + 1)
                if last_status == 429:
                    wait += self.backoff_429
                self.sleep(wait)
        return [], last_error or "review-request-failed"

    def _result(self, started: float, *, issues=None, truncated: bool = False,
                skipped: bool = False, error: str = "") -> dict:
        duration_ms = max(0, int(round((time.monotonic() - started) * 1000)))
        result = {
            "issues": list(issues or []),
            "truncated": bool(truncated),
            "model": self.model,
            "duration_ms": duration_ms,
            "skipped": bool(skipped),
        }
        if error:
            result["error"] = sanitize_error(error, self._api_key)
        return result

    def review(self, snapshot) -> dict:
        started = time.monotonic()
        snap = snapshot if isinstance(snapshot, dict) else {}
        if not is_critical_change(snap, self.critical_patterns):
            return self._result(started, skipped=True)
        prompt = build_prompt(snap)
        if not prompt["files"]:
            return self._result(started, truncated=prompt["truncated"], skipped=True)
        if not self.available():
            return self._result(started, truncated=prompt["truncated"],
                               error="llm-not-configured")
        issues, error = self._request_with_retry(prompt["messages"])
        if error:
            return self._result(started, truncated=prompt["truncated"], error=error)
        return self._result(started, issues=issues, truncated=prompt["truncated"])


def review_snapshot(snapshot, config=None, *, transport=None, sleep=None,
                    critical_patterns=None) -> dict:
    """Review one commit snapshot; never raises for runtime failures.

    ``critical_patterns`` overrides the funnel whitelist (default
    :data:`DEFAULT_CRITICAL_PATTERNS`); the ``review`` config section may also
    carry a ``critical_patterns`` key.  Circuit breaking is deliberately *not*
    implemented here: the module holds no state across calls, the caller's model
    pool owns failure counters and cooldowns.
    """
    started = time.monotonic()
    try:
        client = ReviewClient(config, transport=transport, sleep=sleep,
                              critical_patterns=critical_patterns)
        return client.review(snapshot)
    except Exception as exc:  # noqa: BLE001 - a review must not break the caller
        # Re-read the key so even an unexpected exception path is redacted.
        api_key = ""
        try:
            api_key = str(normalize_config(config).get("api_key") or "")
        except Exception:  # noqa: BLE001 - redaction must not fail the degradation
            api_key = ""
        return {
            "issues": [],
            "truncated": False,
            "model": DEFAULT_MODEL,
            "duration_ms": max(0, int(round((time.monotonic() - started) * 1000))),
            "skipped": False,
            "error": sanitize_error(exc, api_key),
        }


# Convenience alias for the API layer: ``code_review.review(snapshot, config)``.
review = review_snapshot
