"""质量判定设置的 Web 化管理：后端/窗口/Llm 模型与密钥（运行期可改，不用重装）。

为什么需要这一层：安装器只能在装的时候读一次参数，换模型或换密钥要登服务器跑
``tools/configure-quality-llm.ps1``；用户要求「绝大部分设定在 web 完成」。这里把
运行期可调的项收敛到 ``/admin/api/system/quality-llm``，写入仍是 worker 直接读的
同一份 ``<DataDir>/quality-llm.json``（不引入第二份真相），密钥只回「是否已配置」。

不可 Web 化的项（数据目录、仓库根、模板目录、超级管理员）是安装期事实，改它们要迁移
数据与重装服务，保持安装器负责。
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request

import config
import quality_config
import store

CONFIG_NAME = "quality-llm.json"
BACKENDS = ("rules", "classifier", "llm")
MODES = ("auto", "direct", "worker")


def config_path() -> str:
    return os.path.join(config.DATA_DIR, CONFIG_NAME)


def _read_raw() -> dict:
    path = config_path()
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8-sig") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _atomic_write(data: dict) -> str:
    path = config_path()
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as handle:
        json.dump(data, handle, ensure_ascii=False, indent=2, sort_keys=True)
        handle.write("\n")
    os.replace(tmp, path)
    try:
        # 密钥文件只给服务账户读：与 configure-quality-llm.ps1 的 ACL 口径一致。
        os.chmod(path, 0o600)
    except OSError:
        pass
    return path


def _key_state(value: str) -> dict:
    text = str(value or "")
    return {"configured": bool(text), "hint": ("…" + text[-4:]) if len(text) >= 4 else ""}


def read_settings() -> dict:
    """页面视图：生效配置（不含密钥）+ 原始文件里有但未生效的可编辑项。"""
    raw = _read_raw()
    cfg = quality_config.load_quality_config()
    public = quality_config.public_view(cfg)
    raw_judge = raw.get("judge") if isinstance(raw.get("judge"), dict) else {}
    raw_review = raw.get("review") if isinstance(raw.get("review"), dict) else {}
    return {
        "path": config_path(),
        "file_exists": os.path.isfile(config_path()),
        "settings": public,
        "editable": {
            "backend": public.get("backend", "rules"),
            "mode": public.get("mode", "auto"),
            "window_days": public.get("window_days", 7),
            "per_model_timeout_sec": public.get("per_model_timeout_sec", 25),
            "circuit_breaker_failures": public.get("circuit_breaker_failures", 3),
            "cooldown_sec": public.get("cooldown_sec", 300),
            "confirm_low_with_second_model": public.get("confirm_low_with_second_model", True),
            "judge_provider": public.get("judge_provider") or raw_judge.get("provider") or "",
            "judge_base_url": public.get("judge_base_url") or raw_judge.get("base_url") or "",
            "judge_models": public.get("judge_models") or list(raw_judge.get("models") or []),
            "judge_key": _key_state(cfg.get("judge", {}).get("api_key")),
            "review_provider": public.get("review_provider")
            or raw_review.get("provider") or "deepseek",
            "review_models": public.get("review_models") or list(raw_review.get("models") or []),
            "review_key": _key_state(cfg.get("review", {}).get("api_key")),
        },
    }


def _clean_models(value) -> list[str]:
    if isinstance(value, str):
        items = value.replace("，", ",").replace("\n", ",").split(",")
    elif isinstance(value, list):
        items = value
    else:
        return []
    out = []
    for item in items:
        text = str(item or "").strip()
        if text and text not in out:
            out.append(text)
    return out


def _url_ok(url: str) -> bool:
    text = str(url or "").strip().lower()
    return text.startswith("http://") or text.startswith("https://")


def _bounded_int(payload: dict, key: str, low: int, high: int, current: int) -> int:
    raw = payload.get(key, current)
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise ValueError("%s 必须是整数" % key)
    if value < low or value > high:
        raise ValueError("%s 必须在 %d~%d 之间" % (key, low, high))
    return value


def update_settings(payload: dict) -> dict:
    """校验并写入；密钥省略=保留，空串=清除。返回最新视图。"""
    payload = payload or {}
    raw = _read_raw()
    judge = raw.get("judge") if isinstance(raw.get("judge"), dict) else {}
    review = raw.get("review") if isinstance(raw.get("review"), dict) else {}
    cfg = quality_config.load_quality_config()

    backend = str(payload.get("backend") or cfg.get("backend") or "rules").lower()
    if backend not in BACKENDS:
        raise ValueError("判定后端只能是 rules / classifier / llm")
    mode = str(payload.get("mode") or cfg.get("mode") or "auto").lower()
    if mode not in MODES:
        raise ValueError("运行模式只能是 auto / direct / worker")
    window_days = _bounded_int(payload, "window_days", 1, 365, cfg.get("window_days", 7))
    timeout = _bounded_int(payload, "per_model_timeout_sec", 5, 600,
                           cfg.get("per_model_timeout_sec", 25))
    breaker = _bounded_int(payload, "circuit_breaker_failures", 1, 50,
                           cfg.get("circuit_breaker_failures", 3))
    cooldown = _bounded_int(payload, "cooldown_sec", 0, 86400, cfg.get("cooldown_sec", 300))

    new_judge = dict(judge)
    if "judge_provider" in payload:
        new_judge["provider"] = str(payload.get("judge_provider") or "").strip()
    if "judge_base_url" in payload:
        base = str(payload.get("judge_base_url") or "").strip()
        if base and not _url_ok(base):
            raise ValueError("模型服务地址必须以 http:// 或 https:// 开头")
        new_judge["base_url"] = base
    if "judge_models" in payload:
        models = _clean_models(payload.get("judge_models"))
        if not models:
            raise ValueError("至少保留一个判定模型")
        new_judge["models"] = models
    if "judge_api_key" in payload:
        key = str(payload.get("judge_api_key") or "").strip()
        new_judge["api_key"] = key
    if backend == "llm" and not (new_judge.get("base_url") and new_judge.get("models")):
        raise ValueError("判定后端为 llm 时必须先填模型地址与至少一个模型")
    raw["judge"] = new_judge

    new_review = dict(review)
    if "review_provider" in payload:
        new_review["provider"] = str(payload.get("review_provider") or "").strip()
    if "review_models" in payload:
        models = _clean_models(payload.get("review_models"))
        new_review["models"] = models
    if "review_api_key" in payload:
        new_review["api_key"] = str(payload.get("review_api_key") or "").strip()
    raw["review"] = new_review

    if "confirm_low_with_second_model" in payload:
        raw["confirm_low_with_second_model"] = bool(payload.get("confirm_low_with_second_model"))
    raw["per_model_timeout_sec"] = timeout
    raw["circuit_breaker_failures"] = breaker
    raw["cooldown_sec"] = cooldown
    raw["enabled"] = bool(payload.get("enabled", raw.get("enabled", True)))
    raw["quality_mode"] = mode
    raw["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")

    _atomic_write(raw)

    store.set_meta(quality_config.META_KEYS["backend"], backend)
    store.set_meta(quality_config.META_KEYS["mode"], mode)
    store.set_meta(quality_config.META_KEYS["window_days"], str(window_days))
    store.set_meta(quality_config.META_KEYS["per_model_timeout"], str(timeout))
    store.set_meta(quality_config.META_KEYS["breaker_failures"], str(breaker))
    store.set_meta(quality_config.META_KEYS["cooldown"], str(cooldown))
    store.audit("system", "quality-settings", "update",
                "backend=%s mode=%s models=%s timeout=%ss" % (
                    backend, mode, ",".join(new_judge.get("models") or []) or "-", timeout))
    return read_settings()


def test_connection(payload: dict | None = None) -> dict:
    """用当前生效配置发一次最小请求，返回状态与耗时（不返回密钥）。"""
    cfg = quality_config.load_quality_config()
    judge = cfg.get("judge") or {}
    base = str((payload or {}).get("judge_base_url") or judge.get("base_url") or "").rstrip("/")
    models = (payload or {}).get("judge_models") or judge.get("models") or []
    models = _clean_models(models)
    key = str(judge.get("api_key") or "")
    if not base or not models:
        raise ValueError("还没有配置模型地址与模型，无法测试")
    model = models[0]
    body = json.dumps({"model": model,
                       "messages": [{"role": "user", "content": "只回复 ok"}],
                       "max_tokens": 8}).encode("utf-8")
    request = urllib.request.Request(base + "/chat/completions", data=body, method="POST",
                                     headers={"Content-Type": "application/json",
                                              "Authorization": "Bearer " + key})
    started = time.time()
    try:
        with urllib.request.urlopen(request, timeout=min(60, int(cfg.get("per_model_timeout_sec") or 25))) as resp:
            resp.read()
            status = resp.status
    except urllib.error.HTTPError as exc:
        return {"ok": False, "model": model, "status": exc.code,
                "error": str(exc.reason)[:120],
                "elapsed_ms": int((time.time() - started) * 1000)}
    except Exception as exc:  # 网络/超时
        return {"ok": False, "model": model, "status": 0,
                "error": (type(exc).__name__ + ": " + str(exc))[:160],
                "elapsed_ms": int((time.time() - started) * 1000)}
    return {"ok": 200 <= status < 300, "model": model, "status": status, "error": "",
            "elapsed_ms": int((time.time() - started) * 1000)}
