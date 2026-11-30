"""提交规范/评审的 LLM 配置装载（优先级：命令行 > 环境变量 > 配置文件 > 关闭）。

配置文件（含密钥，**绝不进 git**）：``<DataDir>/quality-llm.json``；开发机可放
``%LOCALAPPDATA%/vsadmin-dev/llm-config.json``。结构支持多用途多模型::

    {"enabled": true,
     "judge":  {"provider": "siliconflow", "base_url": "...", "models": ["Qwen/Qwen3-8B", ...], "api_key": "..."},
     "review": {"provider": "deepseek", "base_url": "...", "models": ["deepseek-v4-pro"], "api_key": "..."},
     "updated_at": "..."}

老格式 ``{enabled, base_url, model, api_key}`` 自动视作 judge 单模型（兼容已部署配置）。
密钥只从配置文件或环境变量读取，不写 admin.db、不写日志、页面只显示“已配置/未配置”。
"""
from __future__ import annotations

import json
import os
import re

import config
import store

# 用户实测：deepseek-flash（DeepSeek 4.1 Flash）判日志约 1 秒且结论正确，作为主模型；
# 硅基流动 4 个免费模型做兜底（有 TPM 限流，单模型会卡死）。review 同样用 deepseek-flash。
# 用户定稿：初判用硅基流动 4 个免费模型（有序兜底 + 熔断 + 429 退避），只有初判 low
# 才用 deepseek-flash 复核一次（付费仅承担 20~30% 的提交量）；review 也用 deepseek-flash。
DEFAULT_JUDGE_MODELS = ["Qwen/Qwen3-8B", "Qwen/Qwen3.5-4B",
                        "THUDM/GLM-Z1-9B-0414", "deepseek-ai/DeepSeek-R1-0528-Qwen3-8B"]
DEFAULT_JUDGE_BASE = "https://api.siliconflow.cn/v1"
DEFAULT_JUDGE_PROVIDER = "siliconflow"
DEFAULT_CONFIRM_MODEL = "deepseek-flash"
DEFAULT_CONFIRM_PROVIDER = "deepseek"
DEFAULT_CONFIRM_BASE = "https://api.deepseek.com/v1"
DEFAULT_REVIEW_MODELS = ["deepseek-flash"]
DEFAULT_REVIEW_BASE = "https://api.deepseek.com/v1"
PROVIDER_ENV_KEYS = {"siliconflow": "SILICONFLOW_API_KEY", "deepseek": "DEEPSEEK_API_KEY"}

META_KEYS = {
    "backend": "quality_backend",
    "mode": "quality_mode",
    "effective_from": "quality_effective_from",
    "confirm_before_publish": "quality_confirm_before_publish",
    "classifier_path": "quality_classifier_path",
    "confirm_low": "quality_confirm_low",
    "window_days": "quality_window_days",
    "publish_from": "quality_publish_from",
    "per_model_timeout": "quality_per_model_timeout",
    "breaker_failures": "quality_circuit_breaker_failures",
    "cooldown": "quality_cooldown_sec",
    "enable_thinking": "quality_enable_thinking",
    "concurrency": "quality_concurrency",
}
ENV_KEYS = {
    "backend": "VSVSN_QUALITY_BACKEND",
    "mode": "VSVSN_QUALITY_MODE",
    "effective_from": "VSVSN_QUALITY_EFFECTIVE_FROM",
    "classifier_path": "VSVSN_QUALITY_CLASSIFIER_PATH",
    "config": "VSVSN_QUALITY_CONFIG",
    "judge_base_url": "QUALITY_LLM_BASE_URL",
    "judge_models": "QUALITY_LLM_MODEL",
    "judge_api_key": "QUALITY_LLM_API_KEY",
    "judge_provider": "QUALITY_LLM_PROVIDER",
    "window_days": "QUALITY_WINDOW_DAYS",
    "publish_from": "QUALITY_PUBLISH_FROM",
}
WORKER_TOKEN_ENVS = ("VSVSN_QUALITY_WORKER_TOKEN", "QUALITY_WORKER_TOKEN")
# Control console and the SYSTEM worker share this secret only through a file in the
# ACL-restricted data directory: a machine-level environment variable would be
# readable by every local user from HKLM, which is exactly who must not write verdicts.
WORKER_TOKEN_FILENAME = "quality-worker-token.txt"
WORKER_TOKEN_FILE_ENVS = ("VSVSN_QUALITY_WORKER_TOKEN_FILE",)
API_KEY_ENVS = ("QUALITY_LLM_API_KEY", "VSVSN_QUALITY_LLM_API_KEY",
                "DEEPSEEK_API_KEY", "SILICONFLOW_API_KEY")


def _dev_config_path() -> str:
    local = os.environ.get("LOCALAPPDATA", "")
    if not local:
        return ""
    return os.path.join(local, "vsadmin-dev", "llm-config.json")


def _candidate_paths(explicit: str = "") -> list[str]:
    paths = []
    if explicit:
        paths.append(explicit)
    if ENV_KEYS["config"] and os.environ.get(ENV_KEYS["config"]):
        paths.append(os.environ[ENV_KEYS["config"]])
    try:
        paths.append(os.path.join(config.DATA_DIR, "quality-llm.json"))
    except Exception:
        pass
    dev = _dev_config_path()
    if dev:
        paths.append(dev)
    return paths


def load_config_file(explicit: str = "") -> dict:
    """读取配置文件并归一化为 {enabled, judge:{...}, review:{...}, source}。"""
    for path in _candidate_paths(explicit):
        if not path or not os.path.isfile(path):
            continue
        try:
            with open(path, "r", encoding="utf-8-sig") as handle:
                data = json.load(handle)
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        return _normalize(data, path)
    return {"enabled": False, "judge": _empty_purpose(), "review": _empty_purpose(),


            "source": ""}


def _empty_purpose() -> dict:
    return {"provider": "", "base_url": "", "models": [], "api_key": "", "enabled": True}


def _normalize(data: dict, path: str) -> dict:
    enabled = bool(data.get("enabled", True))
    judge = _empty_purpose()
    review = _empty_purpose()
    if isinstance(data.get("judge"), dict) or isinstance(data.get("review"), dict):
        for key, target in (("judge", judge), ("review", review)):
            section = data.get(key) if isinstance(data.get(key), dict) else {}
            target["enabled"] = bool(section.get("enabled", True))
            target["provider"] = str(section.get("provider") or "")
            target["base_url"] = str(section.get("base_url") or "")
            models = section.get("models")
            if isinstance(models, list):
                target["models"] = [str(item) for item in models if str(item).strip()]
            elif section.get("model"):
                target["models"] = [str(section["model"])]
            target["api_key"] = str(section.get("api_key") or "")
    else:
        # 老格式：{enabled, base_url, model, api_key}
        judge["provider"] = str(data.get("provider") or "siliconflow")
        judge["base_url"] = str(data.get("base_url") or "")
        model = data.get("model")
        judge["models"] = [str(model)] if model else []
        judge["api_key"] = str(data.get("api_key") or "")
    low_confirm = data.get("low_confirm")
    if isinstance(low_confirm, dict):
        judge["low_confirm"] = {
            "provider": str(low_confirm.get("provider") or DEFAULT_CONFIRM_PROVIDER),
            "base_url": str(low_confirm.get("base_url") or DEFAULT_CONFIRM_BASE),
            "model": str(low_confirm.get("model") or DEFAULT_CONFIRM_MODEL),
            "api_key": str(low_confirm.get("api_key") or ""),
        }
    for section in (judge, review):
        for key in list(section.keys()):
            if not section[key]:
                section[key] = ""
        if isinstance(section["models"], str):
            section["models"] = [section["models"]]
    return {"enabled": enabled, "judge": judge, "review": review, "source": path,
            "updated_at": str(data.get("updated_at") or ""),
            "quality_mode": str(data.get("quality_mode") or ""),
            "per_model_timeout_sec": data.get("per_model_timeout_sec"),
            "circuit_breaker_failures": data.get("circuit_breaker_failures"),
            "cooldown_sec": data.get("cooldown_sec"),
            "confirm_low_with_second_model": data.get("confirm_low_with_second_model")}


def _meta_int(key: str, default: int) -> int:
    try:
        raw = store.get_meta(META_KEYS[key], "") or os.environ.get(f"VSVSN_{key.upper()}", "")
        return int(raw) if str(raw).strip() else default
    except Exception:
        return default


def _meta_bool(key: str, default: bool) -> bool:
    try:
        raw = store.get_meta(META_KEYS[key], "")
    except Exception:
        raw = ""
    if raw in (None, ""):
        return default
    return str(raw).strip().lower() not in ("0", "false", "no", "off")


def _first_install_day() -> str:
    """提交卫生功能第一次装到本机的日期（缺基线键时用它，而不是常量/当天）。"""
    try:
        raw = str(store.get_meta("quality_first_install_at", "") or "").strip()[:10]
    except Exception:
        raw = ""
    return raw if re.match(r"^\d{4}-\d{2}-\d{2}$", raw) else ""


def _meta_str(key: str, default: str = "") -> str:
    try:
        raw = store.get_meta(META_KEYS[key], "")
    except Exception:
        raw = ""
    if raw not in (None, ""):
        return str(raw).strip()
    fallback = os.environ.get(ENV_KEYS.get(key, ""), default)
    if key in ("effective_from", "publish_from") and fallback == default:
        # 用户 2026-11-28：基线以第一次安装为准，后续升级不得刷新。
        return _first_install_day() or fallback
    return fallback


def _window_days(file_cfg: dict, fallback: int = 7) -> int:
    """提交质量统计窗口：默认 7 天滚动窗口，页面允许 7/30/90。

    用户裁决：不再从基线日起头（等于放过旧账），改为最近 N 天滚动窗口一起判、一起统计；
    配置非法时回落到 30。
    """
    value = None
    raw = file_cfg.get("quality_window_days")
    if raw is not None:
        value = raw
    if value is None:
        value = fallback
    try:
        days = int(value)
    except (TypeError, ValueError):
        return 7
    return days if days in (7, 30, 90) else 7


def _provider_api_key(provider: str, section: dict) -> str:
    key = str(section.get("api_key") or "")
    if key:
        return key
    env_name = PROVIDER_ENV_KEYS.get(str(provider or "").lower())
    if env_name and os.environ.get(env_name):
        return os.environ[env_name]
    for name in API_KEY_ENVS:
        if os.environ.get(name):
            return os.environ[name]
    return ""


def load_quality_config(config_path: str = "") -> dict:
    """命令行/环境变量覆盖配置文件后的有效配置（含密钥，只在进程内使用）。"""
    file_cfg = load_config_file(config_path)
    file_judge = file_cfg.get("judge") or _empty_purpose()
    file_review = file_cfg.get("review") or _empty_purpose()

    judge_provider = (os.environ.get(ENV_KEYS["judge_provider"])
                      or file_judge.get("provider") or DEFAULT_JUDGE_PROVIDER)
    judge_base = (os.environ.get(ENV_KEYS["judge_base_url"])
                  or file_judge.get("base_url") or DEFAULT_JUDGE_BASE)
    judge_models = list(file_judge.get("models") or DEFAULT_JUDGE_MODELS)
    if os.environ.get(ENV_KEYS["judge_models"]):
        judge_models = [item.strip() for item in
                        os.environ[ENV_KEYS["judge_models"]].split(",") if item.strip()]
    if not judge_models:
        judge_models = list(DEFAULT_JUDGE_MODELS)
    judge_key = _provider_api_key(judge_provider, file_judge)
    confirm_cfg = file_judge.get("low_confirm") if isinstance(file_judge.get("low_confirm"), dict) else {}
    confirm_provider = str(confirm_cfg.get("provider") or DEFAULT_CONFIRM_PROVIDER)
    confirm_base = str(confirm_cfg.get("base_url") or DEFAULT_CONFIRM_BASE)
    confirm_model = str(confirm_cfg.get("model", DEFAULT_CONFIRM_MODEL))
    confirm_key = str(confirm_cfg.get("api_key") or "") or _provider_api_key(
        confirm_provider, {"api_key": ""})

    review_provider = str(file_review.get("provider") or "deepseek")
    review_base = str(file_review.get("base_url") or DEFAULT_REVIEW_BASE)
    review_models = list(file_review.get("models") or DEFAULT_REVIEW_MODELS)
    review_key = _provider_api_key(review_provider, file_review)

    backend = (_meta_str("backend", "rules") or "rules").lower()
    if backend not in ("rules", "classifier", "llm"):
        backend = "rules"
    mode = (_meta_str("mode", file_cfg.get("quality_mode") or "auto") or "auto").lower()
    if mode not in ("auto", "direct", "worker"):
        mode = "auto"
    config = {
        "backend": backend,
        "mode": mode,
        "source": file_cfg.get("source") or "",
        "file_enabled": bool(file_cfg.get("enabled")),
        "effective_from": _meta_str("effective_from", "2026-11-25"),
        "window_days": _window_days(file_cfg, _meta_int("window_days", 7)),
        "publish_from": _meta_str("publish_from",
                                  _meta_str("effective_from", "2026-11-25")),
        "classifier_path": _meta_str("classifier_path", ""),
        "confirm_before_publish": _meta_bool("confirm_before_publish", True),
        "confirm_low_with_second_model": (
            file_cfg.get("confirm_low_with_second_model")
            if file_cfg.get("confirm_low_with_second_model") is not None
            else _meta_bool("confirm_low", True)),
        "per_model_timeout_sec": int(file_cfg.get("per_model_timeout_sec")
                                     or _meta_int("per_model_timeout", 25)),
        "circuit_breaker_failures": int(file_cfg.get("circuit_breaker_failures")
                                        or _meta_int("breaker_failures", 3)),
        "cooldown_sec": int(file_cfg.get("cooldown_sec") or _meta_int("cooldown", 300)),
        "enable_thinking": _meta_bool("enable_thinking", False),
        "concurrency": max(1, min(_meta_int("concurrency", 1), 3)),
        "judge": {
            "provider": judge_provider,
            "base_url": judge_base,
            "models": judge_models,
            "api_key": judge_key,
            "configured": bool(judge_base and judge_models and judge_key),
        },
        "low_confirm": {
            "provider": confirm_provider,
            "base_url": confirm_base,
            "models": [confirm_model] if confirm_model else [],
            "api_key": confirm_key,
            "configured": bool(confirm_base and confirm_model and confirm_key),
        },
        "review": {
            "provider": review_provider,
            "base_url": review_base,
            "models": review_models,
            "api_key": review_key,
            "enabled": bool(file_review.get("enabled", True)),
            "configured": bool(review_base and review_models and review_key),
        },
    }
    # 兼容旧字段（页面/测试仍可能读这些名字）
    config["llm_base_url"] = judge_base
    config["llm_model"] = judge_models[0] if judge_models else ""
    config["llm_models"] = judge_models
    config["llm_api_key"] = judge_key
    config["llm_configured"] = config["judge"]["configured"]
    config["llm_timeout"] = str(config["per_model_timeout_sec"])
    config["worker_token_configured"] = bool(worker_token())
    return config


def worker_token_file() -> str:
    """worker token 文件路径：显式环境变量优先，否则数据目录（安装器生成）。"""
    for name in WORKER_TOKEN_FILE_ENVS:
        explicit = os.environ.get(name)
        if explicit:
            return explicit
    try:
        return os.path.join(config.DATA_DIR, WORKER_TOKEN_FILENAME)
    except Exception:
        return ""


def worker_token() -> str:
    """控制台与 worker 共享的 token：环境变量（手工指定）> 数据目录 token 文件。"""
    for name in WORKER_TOKEN_ENVS:
        value = os.environ.get(name)
        if value and value.strip():
            return value.strip()
    path = worker_token_file()
    if not path:
        return ""
    try:
        # 只接受短小纯文本：安装器写入的是 48 位十六进制；异常大文件说明放错了东西。
        if os.path.getsize(path) > 4096:
            return ""
        with open(path, "r", encoding="utf-8-sig") as handle:
            return handle.read().strip()
    except OSError:
        return ""


def public_view(config: dict) -> dict:
    """给页面看的配置（不含密钥值，只说明是否已配置）。"""
    judge = config.get("judge") or {}
    review = config.get("review") or {}
    return {
        "backend": config.get("backend", "rules"),
        "mode": config.get("mode", "auto"),
        "source": os.path.basename(config.get("source") or ""),
        "effective_from": config.get("effective_from", ""),
        "window_days": config.get("window_days", 7),
        "publish_from": config.get("publish_from", ""),
        "confirm_before_publish": bool(config.get("confirm_before_publish", True)),
        "confirm_low_with_second_model": bool(config.get("confirm_low_with_second_model", True)),
        "per_model_timeout_sec": config.get("per_model_timeout_sec", 25),
        "circuit_breaker_failures": config.get("circuit_breaker_failures", 3),
        "cooldown_sec": config.get("cooldown_sec", 300),
        "judge_provider": judge.get("provider", ""),
        "judge_base_url": judge.get("base_url", ""),
        "judge_models": list(judge.get("models") or []),
        "judge_configured": bool(judge.get("configured")),
        "low_confirm": {
            "configured": bool((config.get("low_confirm") or {}).get("configured")),
            "provider": (config.get("low_confirm") or {}).get("provider", ""),
            "models": list((config.get("low_confirm") or {}).get("models") or []),
        },
        "review_provider": review.get("provider", ""),
        "review_models": list(review.get("models") or []),
        "review_configured": bool(review.get("configured")),
        "review_enabled": bool(review.get("enabled", True)),
        "classifier_path": config.get("classifier_path", ""),
        "classifier_available": bool(
            config.get("classifier_path")
            and os.path.isfile(str(config.get("classifier_path")))),
        "worker_token_configured": bool(config.get("worker_token_configured")),
    }
