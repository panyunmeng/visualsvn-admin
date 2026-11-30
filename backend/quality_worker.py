"""提交日志质量判定 worker：可离线、多模型兜底、通过 HTTP API 与控制台交互。

为什么不放在控制台进程里：模型调用会带公网延迟与数分钟卡顿，放到独立 worker 后
控制台只读写结果；worker 也不直接读写 admin.db，避免与主进程争锁。

配置优先级（用户定稿）：命令行参数 > 环境变量 > ``<DataDir>/quality-llm.json``
（开发机可放 ``%LOCALAPPDATA%/vsadmin-dev/llm-config.json``）> 关闭 LLM 后端。
``--backend llm`` 且没有任何可用模型配置时**非零退出**并说明缺什么，不静默降级。

用法::

    python backend/quality_worker.py --limit 50                       # 默认 rules
    python backend/quality_worker.py --backend llm --config D:\\VSAdminData\\quality-llm.json
    python backend/quality_worker.py --backend llm --model Qwen/Qwen3-8B --redact --dry-run
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import commit_quality  # noqa: E402
import quality_config  # noqa: E402
import quality_pool  # noqa: E402


def _http_json(url: str, headers: dict, payload: dict | None = None,
               timeout: float = 30.0) -> tuple[int, dict]:
    data = None
    method = "GET"
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        method = "POST"
        headers = dict(headers, **{"Content-Type": "application/json"})
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read().decode("utf-8", "replace")
            return response.status, (json.loads(raw) if raw.strip() else {})
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace") if exc.fp else ""
        try:
            body = json.loads(raw) if raw.strip() else {}
        except ValueError:
            body = {"error": raw[:200]}
        return exc.code, body


def resolve_since(value: str, days: int = commit_quality.DEFAULT_WINDOW_DAYS) -> str:
    """worker 的起始日：显式 --since 优先，否则默认“今天减 N 天”（默认 7 天）。"""
    from datetime import date, timedelta

    raw = str(value or "").strip()
    if raw:
        return raw
    return (date.today() - timedelta(days=int(days))).isoformat()


def _console_headers(user: str, token: str) -> dict:
    headers = {"Accept": "application/json", "X-Remote-User": user}
    if token:
        headers["X-Quality-Worker-Token"] = token
    return headers


def _redact_item(item: dict, known_names: list[str]) -> dict:
    message, mapping = commit_quality.redact(item.get("message") or "", known_names)
    files, files_map = commit_quality.redact(" ".join(item.get("files") or []), known_names)
    mapping.update(files_map)
    out = dict(item)
    out["message"] = message
    out["files"] = files.split() if files else []
    out["_redaction"] = mapping
    return out


def _apply_cli_overrides(config: dict, args) -> dict:
    judge = dict(config.get("judge") or {})
    if args.base_url:
        judge["base_url"] = args.base_url
    if args.model:
        models = [item.strip() for item in args.model.split(",") if item.strip()]
        if models:
            judge["models"] = models
    if args.api_key:
        judge["api_key"] = args.api_key
    config["judge"] = judge
    config["llm_base_url"] = judge.get("base_url") or ""
    config["llm_models"] = list(judge.get("models") or [])
    config["llm_configured"] = bool(quality_pool.resolve_targets(config))
    return config


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="提交日志质量判定 worker")
    parser.add_argument("--backend", default="", choices=["", "rules", "classifier", "llm"])
    parser.add_argument("--console-url", default=os.environ.get("VSVSN_QUALITY_CONSOLE_URL")
                        or "http://127.0.0.1:8099")
    parser.add_argument("--user", default=os.environ.get("VSVSN_QUALITY_WORKER_USER") or "admin")
    parser.add_argument("--worker-token", default="")
    parser.add_argument("--config", default="", help="quality-llm.json 路径")
    parser.add_argument("--base-url", default="")
    parser.add_argument("--model", default="", help="逗号分隔的多模型列表")
    parser.add_argument("--api-key", default="")
    parser.add_argument("--classifier-path", default="")
    parser.add_argument("--limit", type=int, default=50)
    parser.add_argument("--since", default="",
                        help="起始日 YYYY-MM-DD；不传默认最近 7 天（quality_window_days 默认 7）")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--redact", action="store_true")
    parser.add_argument("--timeout", type=float, default=0)
    parser.add_argument("--budget-seconds", type=float, default=1800.0)
    parser.add_argument("--concurrency", type=int, default=0)
    args = parser.parse_args(argv)

    config = quality_config.load_quality_config(args.config)
    config = _apply_cli_overrides(config, args)
    backend = args.backend or config.get("backend") or "rules"
    if backend not in ("rules", "classifier", "llm"):
        backend = "rules"
    timeout = args.timeout or float(config.get("per_model_timeout_sec") or 25)
    concurrency = args.concurrency or int(config.get("concurrency") or 1)
    concurrency = max(1, min(int(concurrency), 3))
    worker_token = args.worker_token or quality_config.worker_token()
    headers = _console_headers(args.user, worker_token)

    pool = None
    classifier = None
    if backend == "llm":
        pool = quality_pool.ModelPool(config, timeout=timeout)
        targets = quality_pool.resolve_targets(config)
        usable = [item for item in targets if item.get("base_url") and item.get("api_key")]
        if not usable:
            missing = []
            if not targets:
                missing.append("models 为空")
            if not any(item.get("base_url") for item in targets):
                missing.append("base_url 为空")
            if not any(item.get("api_key") for item in targets):
                missing.append("api_key 未配置（配置文件 / QUALITY_LLM_API_KEY / DEEPSEEK_API_KEY）")
            print("LLM 后端未配置完整，无法运行：" + "；".join(missing), flush=True)
            print("请先运行 tools\\configure-quality-llm.ps1，或检查 --config / 环境变量。", flush=True)
            return 3
        print("LLM 后端模型顺序：" + " -> ".join(item["model"] for item in usable), flush=True)
    elif backend == "classifier":
        classifier = commit_quality.load_classifier(args.classifier_path)
        if not classifier.available():
            print("分类器模型缺失，本次按 rules 回退（仅提示，不算失败）", flush=True)

    console = args.console_url.rstrip("/")
    limit = max(1, min(int(args.limit or 50), 1000))
    since = resolve_since(args.since)
    query = "/admin/api/commit-quality/pending?limit=%d" % limit
    query += "&since=" + urllib.parse.quote(since)
    status, data = _http_json(console + query, headers)
    if status != 200:
        print("拉取待判提交失败：HTTP %s %s" % (status, data.get("error") or ""), flush=True)
        return 2
    print("统计窗口起点：%s（默认最近 7 天）" % since, flush=True)
    items = data.get("items") or []
    if not items:
        print("没有待判提交（基线日之后全部已判定）", flush=True)
        # 没有待判也要回写运行摘要：否则控制台 last_run 永远为空，
        # 「worker 到底跑没跑、上轮失败几条」都无从判断（生产 2026-11-27 实测）。
        _flush(console, headers, [], backend, run={
            "started_at": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(time.time())),
            "finished_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "elapsed_seconds": 0,
            "backend": backend,
            "stats": {"judged_ok": 0, "judged_low": 0, "unknown": 0,
                      "rate_limited": 0, "failed": 0, "written": 0},
            "models": pool.snapshot() if pool is not None else [],
            "empty": True,
        })
        return 0

    known_names = sorted({item.get("repo") for item in items if item.get("repo")})
    stats = {"judged_ok": 0, "judged_low": 0, "unknown": 0, "rate_limited": 0,
             "failed": 0, "written": 0}
    started = time.time()

    def run_one(raw_item: dict) -> dict:
        item = _redact_item(raw_item, known_names) if args.redact else raw_item
        paths = "\n".join("M " + str(path) for path in (item.get("files") or []))
        message = item.get("message") or ""
        try:
            if backend == "llm" and pool is not None:
                result = pool.judge_commit(message, paths)
            else:
                result = commit_quality.judge(message, paths, backend=backend,
                                              classifier=classifier)
        except Exception as exc:  # 单条异常不阻塞后续
            result = {"verdict": "unknown", "reasons": ["worker 异常：" + str(exc)[:120]],
                      "fields": {}, "suggestion": "", "judged_by": "llm-failed", "model": ""}
        result["repo"] = raw_item.get("repo") or ""
        result["revision"] = int(raw_item.get("revision") or 0)
        result["judged_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        return result

    results: list[dict] = []
    processed = 0
    with ThreadPoolExecutor(max_workers=concurrency) as executor:
        futures = []
        for raw_item in items:
            if time.time() - started > args.budget_seconds:
                print("达到总时长保护，提前停止（已提交 %d 条）" % processed, flush=True)
                break
            futures.append(executor.submit(run_one, raw_item))
        for future in futures:
            result = future.result()
            processed += 1
            verdict = result.get("verdict")
            judged_by = result.get("judged_by") or ""
            if verdict == "ok":
                stats["judged_ok"] += 1
            elif verdict == "low":
                stats["judged_low"] += 1
            else:
                stats["unknown"] += 1
                if judged_by == "llm-rate-limited":
                    stats["rate_limited"] += 1
            if judged_by in ("llm-failed",):
                stats["failed"] += 1
            results.append(result)
            if args.dry_run:
                print(json.dumps({key: result.get(key) for key in (
                    "repo", "revision", "verdict", "judged_by", "model", "reasons")},
                    ensure_ascii=False), flush=True)
            if len(results) >= 10:
                stats["written"] += _flush(console, headers, results, backend)
                results = []
    if results:
        stats["written"] += _flush(console, headers, results, backend)
        results = []

    elapsed = round(time.time() - started, 1)
    run = {
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(started)),
        "finished_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "elapsed_seconds": elapsed,
        "backend": backend,
        "stats": stats,
        "models": pool.snapshot() if pool is not None else [],
    }
    # 运行摘要单独回写（endpoint 允许 items 为空）：summary 里的 failed/rate_limited/models
    # 不落库的话控制台 last_run 永远是空对象（生产 2026-11-27 实测：worker 跑过但 last_run={}）。
    _flush(console, headers, [], backend, run=run)
    if backend == "llm" and pool is not None:
        print("模型统计：", json.dumps(pool.snapshot(), ensure_ascii=False), flush=True)
    print("完成：judged_ok=%d judged_low=%d unknown=%d rate_limited=%d failed=%d written=%d "
          "elapsed_seconds=%s" % (stats["judged_ok"], stats["judged_low"], stats["unknown"],
                                  stats["rate_limited"], stats["failed"], stats["written"], elapsed),
          flush=True)
    return 0


def _flush(console: str, headers: dict, results: list[dict], backend: str,
           run: dict | None = None) -> int:
    payload_items = [{key: result.get(key) for key in (
        "repo", "revision", "verdict", "score", "reasons", "fields", "suggestion",
        "judged_by", "model", "judged_at")} for result in results]
    payload: dict = {"items": payload_items, "backend": backend}
    if run is not None:
        payload["run"] = run
    status, body = _http_json(console + "/admin/api/commit-quality/verdict", headers, payload)
    if status != 200:
        print("回写失败：HTTP %s %s" % (status, body.get("error") or ""), flush=True)
        return 0
    return int(body.get("written") or 0)


if __name__ == "__main__":
    sys.exit(main())
