"""交付就绪度（rc27）：复用 rc26 的 7 类资料规则，判定能否交付/转生产。

本模块不新增路径规则：必需类别来自 doc_completeness 的判定结果（同一份规则表、同一次重算）。
HEX 命名解析与 hex-release 技能 references/01 一致：HW(...)/SW(...)/SUM(...) + YYYYMMDD，
括号配对、不按 _ 硬切；只解析不生成 SUM。
"""
from __future__ import annotations

import json
import re

import doc_completeness as docs
import store

STATUS_READY = "就绪"
STATUS_GAP = "有缺口"
STATUS_NONE = "未启动"
# 用户口径：认证资料按仓库属性「需要认证」才要求（默认不适用），异常处理/变更记录
# 一律不参与交付就绪度；两者在 doc_completeness 里已被判为「不适用」。
DEFAULT_REQUIRED = ("project", "bom", "production_hex", "test_standard")
CONFIG_META = "delivery_required_json"

_HW_RE = re.compile(r"HW\s*\(([^)]*)\)", re.IGNORECASE)
_SW_RE = re.compile(r"SW\s*\(([^)]*)\)", re.IGNORECASE)
_SUM_RE = re.compile(r"SUM\s*\(([^)]*)\)", re.IGNORECASE)
_DATE_RE = re.compile(r"(?<!\d)(20\d{6})(?!\d)")


def parse_hex_name(filename: str) -> dict:
    """解析生产 HEX 命名；返回字段与问题列表（不伪造 SUM，只解析）。"""
    name = str(filename or "").strip()
    leaf = name.replace("\\", "/").rsplit("/", 1)[-1]
    result = {"file": name, "hw": "", "sw": "", "sum": "", "date": "",
              "ok": False, "missing": []}
    if not leaf.lower().endswith(".hex"):
        result["missing"].append("不是 .hex 文件")
        return result
    hw = _HW_RE.search(leaf)
    sw = _SW_RE.search(leaf)
    checksum = _SUM_RE.search(leaf)
    date = _DATE_RE.search(leaf)
    if hw and hw.group(1).strip():
        result["hw"] = hw.group(1).strip()
    else:
        result["missing"].append("缺 HW(...)")
    if sw and sw.group(1).strip():
        result["sw"] = sw.group(1).strip()
    else:
        result["missing"].append("缺 SW(...)")
    if checksum and checksum.group(1).strip():
        result["sum"] = checksum.group(1).strip()
    else:
        result["missing"].append("缺 SUM(...)")
    if date:
        result["date"] = date.group(1)
    result["ok"] = bool(result["hw"] and result["sw"] and result["sum"])
    return result


def required_categories() -> tuple[str, ...]:
    raw = store.get_meta(CONFIG_META, "") or ""
    if not raw:
        return DEFAULT_REQUIRED
    try:
        values = json.loads(raw)
    except (TypeError, ValueError):
        return DEFAULT_REQUIRED
    keys = [str(item) for item in values if str(item) in docs.CATEGORY_LABELS]
    return tuple(keys) if keys else DEFAULT_REQUIRED


def set_required_categories(keys: list[str]) -> tuple[str, ...]:
    cleaned = [str(item) for item in keys if str(item) in docs.CATEGORY_LABELS]
    if not cleaned:
        raise ValueError("必需类别不能为空")
    store.set_meta(CONFIG_META, json.dumps(cleaned, ensure_ascii=False))
    return tuple(cleaned)


def evaluate(repo: str, doc_result: dict, required: tuple[str, ...] | None = None) -> dict:
    """基于 rc26 的 evaluate_repo 结果（categories 含 status/matched）判交付三态。"""
    required = required if required is not None else required_categories()
    categories = {item["category"]: item for item in (doc_result.get("categories") or [])}
    counted = {key: bool(item.get("counted", True)) for key, item in categories.items()}
    risk_keys = [key for key in required if counted.get(key, True)]
    if counted.get("cert") and "cert" not in risk_keys:
        # 仓库被标记「需要认证」时才把认证资料纳入本次就绪判定。
        risk_keys.append("cert")
    required = tuple(risk_keys)
    present = []
    missing = []
    not_applicable = []
    for key in required:
        item = categories.get(key) or {}
        status = item.get("status")
        label = item.get("label") or docs.CATEGORY_LABELS.get(key, key)
        if status == "有":
            present.append(key)
        elif status == "不适用":
            not_applicable.append(key)
        else:
            missing.append(key)
    if "cert" not in required and (categories.get("cert") or {}).get("status") == "不适用":
        # 认证资料默认不适用：页面上要能解释「为什么不要求认证」，所以照样列出。
        not_applicable.append("cert")
    # 不适用不计入必需集合：把所有必需都排除后不留就行
    effective_required = [key for key in required if key not in not_applicable]
    missing = [key for key in missing]
    hex_files = categories.get("production_hex", {}).get("matched") or []
    parsed = [parse_hex_name(path) for path in hex_files[:20]]
    good_hex = [item for item in parsed if item["ok"]]
    hex_ok = bool(good_hex)
    hex_problems = []
    if "production_hex" in effective_required:
        if not hex_files:
            hex_problems.append("没有生产 HEX 文件")
        elif not hex_ok:
            first = parsed[0] if parsed else {}
            detail = "、".join(first.get("missing") or [])
            hex_problems.append("生产 HEX 命名不可发布：" + (detail or "缺 HW/SW/SUM"))

    missing_labels = [docs.CATEGORY_LABELS.get(key, key) for key in missing]
    if not effective_required or not present:
        status = STATUS_NONE
    elif not missing and hex_ok:
        status = STATUS_READY
    else:
        status = STATUS_GAP
    detail = {
        "missing": missing_labels,
        "missing_keys": missing,
        "not_applicable": not_applicable,
        "hex_problems": hex_problems,
        "hex_total": len(parsed),
        "hex_ready": len(good_hex),
        "kind": doc_result.get("kind") or "产品仓",
    }
    return {"repo": repo, "status": status,
            "kind": doc_result.get("kind") or "产品仓",
            "missing": detail["missing"], "missing_keys": missing,
            "not_applicable": not_applicable,
            "hex_problems": hex_problems,
            "hex_total": len(parsed), "hex_ready": len(good_hex),
            "hex": parsed, "detail": detail}


def recalc_from_results(results: list[dict]) -> dict:
    """results=[{repo, doc_result}]，写 delivery_readiness（同一次 rc26 重算内调用）。"""
    required = required_categories()
    rows = []
    for item in results:
        evaluated = evaluate(item["repo"], item["doc_result"], required)
        rows.append({
            "repo": evaluated["repo"],
            "status": evaluated["status"],
            "missing_json": json.dumps(evaluated["detail"], ensure_ascii=False),
            "hex_parsed_json": json.dumps(evaluated["hex"], ensure_ascii=False),
        })
    store.replace_delivery_readiness(rows)
    store.set_meta("delivery_readiness_last_run", store.now())
    return {"repos": len(rows)}


def board(allowed: set[str] | None = None) -> dict:
    """看板视图。``allowed`` 是可读仓库集合（None=全量）；汇总在过滤后的集合上计算。"""
    rows = {row["repo"]: row for row in store.delivery_readiness_rows()}
    required = required_categories()
    repos = []
    for repo, row in rows.items():
        if not docs.is_product_repo(repo):
            continue
        if allowed is not None and repo not in allowed:
            continue
        try:
            detail = json.loads(row.get("missing_json") or "{}")
        except (TypeError, ValueError):
            detail = {}
        try:
            hex_parsed = json.loads(row.get("hex_parsed_json") or "[]")
        except (TypeError, ValueError):
            hex_parsed = []
        repos.append({"repo": repo, "status": row.get("status") or STATUS_NONE,
                      "kind": detail.get("kind") or "产品仓",
                      "missing": detail.get("missing") or [],
                      "not_applicable": detail.get("not_applicable") or [],
                      "hex_problems": detail.get("hex_problems") or [],
                      "hex_total": detail.get("hex_total") or 0,
                      "hex_ready": detail.get("hex_ready") or 0,
                      "hex": hex_parsed[:10]})
    repos.sort(key=lambda item: ({"未启动": 0, "有缺口": 1, "就绪": 2}.get(item["status"], 0),
                                 item["repo"]))
    counts = {STATUS_READY: 0, STATUS_GAP: 0, STATUS_NONE: 0}
    for item in repos:
        counts[item["status"]] = counts.get(item["status"], 0) + 1
    return {
        "statuses": [STATUS_READY, STATUS_GAP, STATUS_NONE],
        "categories": [{"key": key, "label": label,
                        "required": key in required,
                        "optional_reason": "开发侧，不计入交付" if key == "hardware" else ""}
                       for key, label, *_rest in docs.DOC_CATEGORIES],
        "required": list(required),
        "repos": repos,
        "summary": {"ready": counts.get(STATUS_READY, 0),
                    "gap": counts.get(STATUS_GAP, 0),
                    "not_started": counts.get(STATUS_NONE, 0),
                    "total": len(repos),
                    "template_repos": sum(1 for item in repos if item["kind"] == "模板仓"),
                    "index_ready": bool(store.file_index_meta_all()),
                    "last_run": store.get_meta("delivery_readiness_last_run", "") or ""},
        "generated_at": store.now(),
    }


def csv_text(allowed: set[str] | None = None) -> str:
    data = board(allowed)
    lines = ["仓库,状态,模板仓,缺失/问题,HEX 文件数,HEX 合格数,HEX 解析问题"]
    for item in data["repos"]:
        problems = "；".join(item["missing"] + item["hex_problems"])
        lines.append(",".join([item["repo"], item["status"],
                               "是" if item["kind"] == "模板仓" else "否",
                               '"' + problems.replace('"', '""') + '"',
                               str(item["hex_total"]), str(item["hex_ready"]),
                               '"' + "；".join(item["hex_problems"]).replace('"', '""') + '"']))
    return "\ufeff" + "\n".join(lines) + "\n"
