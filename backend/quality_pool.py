"""多模型兜底调度：按健康顺序取模型、熔断、低质量二次确认。

设计要点（用户定稿）：
* judge.models 是有序列表；每条提交按顺序取第一个**健康**模型，失败立刻换下一个，
  同一条最多尝试 2 个模型——单模型会限流/卡死，多路兜底才跑得稳。
* 每个模型维护熔断状态：连续失败 ≥ circuit_breaker_failures 次进入冷却，冷却期内跳过，
  冷却后首次成功即重置。429/限流单独计数，标 unknown 时 reason 写 llm-rate-limited。
* 模型判 low 且 ``confirm_low_with_second_model`` 时，必须由**另一个**健康模型复核：
  两个都 low → LOW（judged_by=llm-consensus，model 记 “A+B”）；复核 ok → unknown
  （llm-disputed）；复核失败 → unknown（llm-unconfirmed）。宁可漏判，不可误杀。
* 统计按模型累计 calls/ok/low/fail/avg_ms，worker 结束打印并回写控制台。

模型与 provider 的对应：列表项可以是字符串或 ``{model, provider, base_url}``；字符串按
模型名前缀推断（Qwen/THUDM/deepseek-ai → 硅基流动，deepseek-* → DeepSeek），配置里显式
provider/base_url 优先。这样一份配置就能同时用 DeepSeek 主模型 + 硅基流动免费兜底。
"""
from __future__ import annotations

import threading
import time

import commit_quality

PROVIDER_DEFAULTS = {
    "deepseek": "https://api.deepseek.com/v1",
    "siliconflow": "https://api.siliconflow.cn/v1",
}
PROVIDER_ENV = {"deepseek": "DEEPSEEK_API_KEY", "siliconflow": "SILICONFLOW_API_KEY"}
SILICONFLOW_MODEL_PREFIXES = ("qwen/", "thudm/", "deepseek-ai/")


def infer_provider(model: str, fallback: str = "deepseek") -> str:
    low = str(model or "").lower()
    if any(low.startswith(prefix) for prefix in SILICONFLOW_MODEL_PREFIXES):
        return "siliconflow"
    if low.startswith("deepseek"):
        return "deepseek"
    return fallback


def resolve_targets(config: dict) -> list[dict]:
    """把 judge 段的 models 展开为 [{model, provider, base_url, api_key}]。"""
    import os

    judge = config.get("judge") if isinstance(config.get("judge"), dict) else {}
    default_provider = str(judge.get("provider") or "deepseek")
    default_base = str(judge.get("base_url") or "")
    default_key = str(judge.get("api_key") or "")
    raw_models = judge.get("models") or []
    targets = []
    for item in raw_models:
        if isinstance(item, dict):
            model = str(item.get("model") or "")
            provider = str(item.get("provider") or infer_provider(model, default_provider))
            base_url = str(item.get("base_url") or
                           PROVIDER_DEFAULTS.get(provider, "") or default_base)
            api_key = str(item.get("api_key") or "")
        else:
            model = str(item)
            provider = infer_provider(model, default_provider)
            base_url = PROVIDER_DEFAULTS.get(provider, "") or default_base
            api_key = ""
        if not model:
            continue
        if not api_key:
            if provider == default_provider and default_key:
                api_key = default_key
            else:
                api_key = os.environ.get(PROVIDER_ENV.get(provider, ""), "") or default_key
        targets.append({"model": model, "provider": provider,
                        "base_url": base_url, "api_key": api_key})
    return targets


class ModelSlot:
    def __init__(self, target: dict, client: "commit_quality.LLMClient"):
        self.target = target
        self.model = target["model"]
        self.client = client
        self.failures = 0
        self.open_until = 0.0
        self.stats = {"calls": 0, "ok": 0, "low": 0, "fail": 0, "avg_ms": 0.0}
        self._lock = threading.Lock()

    def healthy(self, now: float) -> bool:
        return now >= self.open_until

    def record_success(self, verdict: str, elapsed_ms: float) -> None:
        with self._lock:
            self.failures = 0
            self.open_until = 0.0
            self.stats["calls"] += 1
            if verdict == "low":
                self.stats["low"] += 1
            else:
                self.stats["ok"] += 1
            previous = self.stats["avg_ms"]
            self.stats["avg_ms"] = round((previous + elapsed_ms) / 2.0, 1)

    def record_failure(self, breaker_failures: int, cooldown: float, now: float) -> None:
        with self._lock:
            self.stats["calls"] += 1
            self.stats["fail"] += 1
            self.failures += 1
            if breaker_failures > 0 and self.failures >= breaker_failures:
                self.open_until = now + max(0.0, cooldown)

    def snapshot(self) -> dict:
        now = time.time()
        return {
            "model": self.model,
            "provider": self.target.get("provider", ""),
            "calls": self.stats["calls"],
            "ok": self.stats["ok"],
            "low": self.stats["low"],
            "fail": self.stats["fail"],
            "avg_ms": self.stats["avg_ms"],
            "failures": self.failures,
            "open": not self.healthy(now),
            "cooldown_left": max(0, int(self.open_until - now)),
        }


class ModelPool:
    def __init__(self, config: dict, clients: dict | None = None,
                 transport_factory=None, timeout: float | None = None,
                 backoff: float = 2.0):
        """clients/transport_factory 用于单测注入假模型；生产用真实 LLMClient。"""
        self.config = config
        self.confirm_low = bool(config.get("confirm_low_with_second_model", True))
        self.breaker_failures = max(0, int(config.get("circuit_breaker_failures", 3)))
        self.cooldown = float(config.get("cooldown_sec", 300))
        self.timeout = float(timeout or config.get("per_model_timeout_sec", 25))
        self.backoff = backoff
        self.slots: list[ModelSlot] = []
        self.confirm_slot: ModelSlot | None = None
        confirm = config.get("low_confirm") if isinstance(config.get("low_confirm"), dict) else {}
        confirm_models = list(confirm.get("models") or [])
        if confirm_models and confirm.get("base_url"):
            confirm_target = {
                "model": confirm_models[0],
                "provider": str(confirm.get("provider") or "deepseek"),
                "base_url": str(confirm.get("base_url") or ""),
                "api_key": str(confirm.get("api_key") or ""),
            }
            confirm_client = None
            if clients and confirm_target["model"] in clients:
                confirm_client = clients[confirm_target["model"]]
            elif transport_factory is not None:
                confirm_client = commit_quality.LLMClient(
                    base_url=confirm_target["base_url"], model=confirm_target["model"],
                    api_key=confirm_target["api_key"], timeout=self.timeout,
                    transport=transport_factory(confirm_target["model"]), backoff=backoff)
            self.confirm_slot = ModelSlot(confirm_target, confirm_client)
        for target in resolve_targets(config):
            client = None
            if clients and target["model"] in clients:
                client = clients[target["model"]]
            elif transport_factory is not None:
                client = commit_quality.LLMClient(
                    base_url=target["base_url"], model=target["model"],
                    api_key=target["api_key"], timeout=self.timeout,
                    transport=transport_factory(target["model"]), backoff=backoff)
            self.slots.append(ModelSlot(target, client))

    def available(self) -> bool:
        return bool(self.slots)

    def _client(self, slot: ModelSlot):
        if slot.client is None:
            slot.client = commit_quality.LLMClient(
                base_url=slot.target["base_url"], model=slot.model,
                api_key=slot.target["api_key"], timeout=self.timeout,
                backoff=self.backoff)
        return slot.client

    def _call(self, slot: ModelSlot, message: str, paths: str) -> dict:
        started = time.time()
        result = self._client(slot).judge(message, paths)
        slot.record_success(result.get("verdict", "ok"),
                            (time.time() - started) * 1000.0)
        result["model"] = slot.model
        return result

    def judge_commit(self, message: str, paths: str = "") -> dict:
        now = time.time()
        tried: list[str] = []
        last_error = ""
        all_rate_limited = True
        for slot in self.slots:
            if len(tried) >= 2:
                break
            if not slot.healthy(now):
                continue
            tried.append(slot.model)
            try:
                result = self._call(slot, message, paths)
            except commit_quality.LLMError as exc:
                last_error = str(exc)
                slot.record_failure(self.breaker_failures, self.cooldown, time.time())
                if "rate" not in last_error.lower() and "429" not in last_error:
                    all_rate_limited = False
                continue
            # 模型判低时二次确认：优先用配置里指定的付费复核模型（deepseek-flash），
            # 未配置时用列表里下一个健康模型，保证“两个模型都 low 才落 LOW”。
            if result.get("verdict") == "low" and self.confirm_low:
                second = None
                if self.confirm_slot is not None and self.confirm_slot.healthy(time.time()):
                    second = self.confirm_slot
                if second is None:
                    second = self._next_healthy(exclude=tried, now=time.time())
                if second is None:
                    return self._unknown("llm-unconfirmed",
                                         "低质量判定缺少第二个模型复核", tried)
                tried.append(second.model)
                try:
                    confirm = self._call(second, message, paths)
                except commit_quality.LLMError as exc:
                    second.record_failure(self.breaker_failures, self.cooldown, time.time())
                    return self._unknown("llm-unconfirmed",
                                         "复核模型失败：" + str(exc)[:100], tried)
                if confirm.get("verdict") == "low":
                    return {
                        "verdict": "low",
                        "reasons": list(result.get("reasons") or []) +
                                   [r for r in (confirm.get("reasons") or [])
                                    if r not in (result.get("reasons") or [])][:3],
                        "fields": result.get("fields") or {},
                        "suggestion": result.get("suggestion") or confirm.get("suggestion") or "",
                        "judged_by": "llm-consensus",
                        "model": slot.model + "+" + second.model,
                    }
                return self._unknown("llm-disputed",
                                     "两个模型结论不一致，待人工复核", tried)
            return {
                "verdict": result.get("verdict", "ok"),
                "reasons": result.get("reasons") or [],
                "fields": result.get("fields") or {},
                "suggestion": result.get("suggestion") or "",
                "judged_by": "llm",
                "model": slot.model,
            }
        code = "llm-rate-limited" if all_rate_limited and tried else "llm-failed"
        return self._unknown(code, last_error or "所有模型均不可用", tried)

    def _next_healthy(self, exclude: list[str], now: float) -> ModelSlot | None:
        for slot in self.slots:
            if slot.model in exclude:
                continue
            if slot.healthy(now):
                return slot
        return None

    @staticmethod
    def _unknown(judged_by: str, reason: str, tried: list[str]) -> dict:
        return {
            "verdict": "unknown",
            "reasons": [reason],
            "fields": {},
            "suggestion": "",
            "judged_by": judged_by,
            "model": "+".join(tried),
        }

    def snapshot(self) -> list[dict]:
        slots = list(self.slots)
        if self.confirm_slot is not None:
            slots = slots + [self.confirm_slot]
        return [slot.snapshot() for slot in slots]

    def totals(self) -> dict:
        totals = {"calls": 0, "ok": 0, "low": 0, "fail": 0}
        slots = list(self.slots)
        if self.confirm_slot is not None:
            slots = slots + [self.confirm_slot]
        for slot in slots:
            for key in totals:
                totals[key] += int(slot.stats[key])
        return totals
