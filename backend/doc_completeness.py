"""产品资料完整性看板（rc26）：8 类规则 + 三态判定 + 存储/重算。

只读复用 rc22 file_index，不遍历仓库；规则表与 docs/doc-completeness-design.md 一致，
rc27 交付就绪度与 rc24 阶段推断以本清单为准。判定可解释：每个「有」都返回匹配到的路径。
"""
from __future__ import annotations

import json
import re
import time

import store

STATUS_HAVE = "有"
STATUS_MISS = "缺"
STATUS_NA = "不适用"


def _rx(pattern: str) -> re.Pattern:
    return re.compile(pattern, re.IGNORECASE)


# key, 标签, 路径正则, 扩展名, 是否支持人工「不适用」, 缺失提示
DOC_CATEGORIES = [
    ("project", "立项/需求",
     _rx(r"立项|需求|规格书|客户资料"),
     (".docx", ".doc", ".xlsx", ".pdf", ".pptx"), True,
     "缺立项/需求文档（立项、需求规格书、客户资料）"),
    ("hardware", "硬件设计",
     _rx(r"硬件设计"),
     (".schdoc", ".pcbdoc", ".prjpcb", ".sch", ".pcb"), True,
     "缺硬件设计（原理图 / PCB / 工程源文件）"),
    ("production_hex", "生产 HEX",
     _rx(r"生产hex"),
     (".hex",), True,
     "缺生产 HEX（建议 HW_SW_SUM 命名，如 V1.2_V1.0_ABC12345.hex）"),
    ("bom", "BOM",
     _rx(r"bom单|(^|/)bom"),
     (".xlsx", ".xls", ".csv"), True,
     "缺 BOM 清单"),
    ("serial_photo", "位号图",
     _rx(r"位号图"),
     (".pdf", ".png", ".jpg", ".jpeg", ".xlsx"), True,
     "缺位号图"),
    ("test_standard", "生产测试标准/记录",
     _rx(r"生产测试标准|测试标准|测试记录"),
     (".pdf", ".docx", ".doc", ".xlsx"), True,
     "缺生产测试标准 / 测试记录"),
    ("cert", "认证资料",
     _rx(r"认证"),
     (".pdf", ".jpg", ".png", ".docx"), True,
     "缺认证资料（无认证需求可标「不适用」）"),
]
CATEGORY_LABELS = {key: label for key, label, *_rest in DOC_CATEGORIES}
CATEGORY_OPTIONAL = {key: True for key, *_rest in DOC_CATEGORIES}
# 用户口径（2026-11-28）：认证资料不是每个产品都要，默认不计入完整度；只有仓库被
# 标记「需要认证」才统计（缺了才算缺）。异常处理/变更记录已从类别表整栏移除。
CERT_REQUIRED_ATTR = "cert_required"
DEFAULT_EXCLUDED = {"cert"}
PRODUCT_RE = re.compile(r"^26\d{3}_")
TEMPLATE_REAL_FILE_THRESHOLD = 1
TEMPLATE_MARKERS = ("模板", "template", "范例", "示例", "占位", "sample")


def is_product_repo(name: str) -> bool:
    return bool(PRODUCT_RE.match(str(name or "")))


def is_real_file(path: str) -> bool:
    low = str(path or "").lower().strip()
    if not low:
        return False
    segments = [segment for segment in low.replace("\\", "/").split("/") if segment]
    return not any(marker in segment for segment in segments for marker in TEMPLATE_MARKERS)


def hex_naming(path: str) -> bool:
    """HW_SW_SUM 命名：以 _ 分三段以上、第三段是十六进制/字母数字（如 V1.2_V1.0_ABC12345.hex）。"""
    leaf = str(path or "").lower().rsplit("/", 1)[-1]
    if not leaf.endswith(".hex"):
        return False
    stem = leaf[:-4]
    parts = stem.split("_")
    return len(parts) >= 3 and all(part for part in parts[:3]) and bool(
        re.match(r"^[a-z0-9.]+$", parts[2]))


EXT_ANYWHERE = {"hardware"}


def category_hits(category: str, files: list[str]) -> list[str]:
    """返回该类别匹配到的真实文件（原始大小写，便于页面展示）。"""
    rule = next((row for row in DOC_CATEGORIES if row[0] == category), None)
    if not rule:
        return []
    _key, _label, path_re, exts, _optional, _hint = rule
    hits = []
    for path in files:
        if not is_real_file(path):
            continue
        low = str(path).lower()
        if path_re.search(low) and (not exts or low.endswith(exts)):
            hits.append(path)
            continue
        if _key in EXT_ANYWHERE and exts and low.endswith(exts):
            hits.append(path)
    return hits


def evaluate_repo(name: str, files: list[str], overrides: dict[str, str] | None = None,
                  attributes: dict | None = None) -> dict:
    """一个产品仓的 7 类三态；overrides={category: STATUS_NA} 为人工标注。

    attributes 是仓库属性（store.repo_attributes）：``cert_required`` 为真才把认证资料
    计入分母；否则认证资料返回「不适用」并标 counted=False。
    """
    overrides = overrides or {}
    attributes = attributes or {}
    cert_required = bool(attributes.get(CERT_REQUIRED_ATTR))
    entries = []
    have = 0
    applicable = 0
    for key, label, _path_re, _exts, optional, hint in DOC_CATEGORIES:
        counted = key not in DEFAULT_EXCLUDED or (key == "cert" and cert_required)
        matched = category_hits(key, files)
        manual = overrides.get(key) == STATUS_NA
        if key == "cert" and cert_required:
            # 仓库被标记「需要认证」时以属性为准：人工「不适用」不再压住认证统计，
            # 否则标记了却永远看不到认证缺口。
            manual = False
        if not counted:
            status = STATUS_NA
            detail = "默认不计入：认证资料按仓库属性「需要认证」才统计"
        elif manual:
            status = STATUS_NA
            detail = "人工标注：不适用"
        elif matched:
            status = STATUS_HAVE
            detail = ""
            have += 1
            applicable += 1
        else:
            status = STATUS_MISS
            detail = hint
            applicable += 1
        entries.append({"category": key, "label": label, "status": status,
                        "matched": matched, "detail": detail,
                        "manual": manual, "optional": optional, "counted": counted})
    real_files = [path for path in files if is_real_file(path)]
    kind = "模板仓" if len(real_files) < TEMPLATE_REAL_FILE_THRESHOLD else "产品仓"
    completeness = None if kind == "模板仓" or not applicable else round(
        have / applicable * 100.0, 1)
    return {"repo": name, "kind": kind, "real_files": len(real_files),
            "categories": entries, "have": have, "applicable": applicable,
            "missing": sum(1 for item in entries if item["status"] == STATUS_MISS),
            "completeness": completeness}


def recalc(entries: list[dict] | None = None) -> dict:
    """重算看板；entries=[{name, files}]。保留人工「不适用」。幂等 UPSERT。"""
    if entries is None:
        import vs

        names = [name for name in vs.list_repo_names() if is_product_repo(name)]
        entries = [{"name": name, "files": store.file_index_files(name, files_only=True)}
                   for name in names]
    manual = {(row["repo"], row["category"]): row["status"]
              for row in store.doc_completeness_rows() if row.get("manual")}
    attributes = store.repo_attributes()
    rows = []
    results = []
    started = time.time()
    for entry in entries:
        name = entry["name"]
        overrides = {category: status for (repo, category), status in manual.items()
                     if repo == name}
        result = evaluate_repo(name, entry.get("files") or [], overrides,
                               attributes.get(name) or {})
        results.append({"repo": name, "doc_result": result})
        for item in result["categories"]:
            rows.append({
                "repo": name, "category": item["category"], "status": item["status"],
                "matched_paths_json": json.dumps(item["matched"], ensure_ascii=False),
                "manual": 1 if item["manual"] else 0,
            })
    store.replace_doc_completeness(rows)
    readiness = {"repos": 0}
    try:
        import delivery_readiness

        readiness = delivery_readiness.recalc_from_results(results)
    except Exception:
        import logging

        logging.exception("delivery readiness recalc failed")
    summary = {"repos": len(entries), "rows": len(rows),
               "readiness_repos": readiness.get("repos", 0),
               "elapsed_ms": round((time.time() - started) * 1000)}
    store.set_meta("doc_completeness_last_run", store.now())
    store.set_meta("doc_completeness_progress", json.dumps(summary, ensure_ascii=False))
    return summary


def board(allowed: set[str] | None = None) -> dict:
    """页面/API 视图：产品仓矩阵 + 汇总。

    ``allowed`` 是调用方账户可读仓库集合（None=全量）；汇总只在过滤后的集合上计算，
    普通账号不会看到无读权限仓的仓名与缺口明细。
    """
    rows = store.doc_completeness_rows()
    # 以已计算的表为仓库来源：表只含产品仓，避免 vs 列表短暂不可用时看板整体空白
    names = sorted({row["repo"] for row in rows if is_product_repo(row["repo"])})
    if allowed is not None:
        names = [name for name in names if name in allowed]
    by_repo: dict[str, list[dict]] = {}
    for row in rows:
        by_repo.setdefault(row["repo"], []).append(row)
    indexed = store.file_index_meta_all()
    attributes = store.repo_attributes()
    repos = []
    completeness_values = []
    gap_counter: dict[str, int] = {}
    template = 0
    for name in names:
        items = by_repo.get(name)
        if not items:
            continue
        statuses = {item["category"]: item for item in items}
        attrs = attributes.get(name) or {}
        cert_required = bool(attrs.get(CERT_REQUIRED_ATTR))
        real_files = sum(1 for path in store.file_index_files(name, files_only=True)
                         if is_real_file(path))
        kind = "模板仓" if real_files < TEMPLATE_REAL_FILE_THRESHOLD else "产品仓"
        if kind == "模板仓":
            template += 1
        entry = {"repo": name, "kind": kind, "real_files": real_files,
                 "categories": {}, "missing": 0,
                 "attributes": {CERT_REQUIRED_ATTR: cert_required}}
        have = 0
        applicable = 0
        for key, _label, *_rest in DOC_CATEGORIES:
            row = statuses.get(key) or {"status": STATUS_MISS,
                                        "matched_paths_json": "[]", "manual": 0}
            status = row["status"]
            try:
                matched = json.loads(row.get("matched_paths_json") or "[]")
            except (TypeError, ValueError):
                matched = []
            counted = key not in DEFAULT_EXCLUDED or (key == "cert" and cert_required)
            if not counted:
                # 历史表里这一格可能还是「缺」（旧口径算过），看板按新口径直接显示不适用，
                # 不依赖下一次重算即可上线（重算后会落成 STATUS_NA）。
                status = STATUS_NA
            entry["categories"][key] = {"status": status, "matched": matched,
                                        "counted": counted}
            if status == STATUS_HAVE and counted:
                have += 1
                applicable += 1
            elif status == STATUS_MISS and counted:
                applicable += 1
                entry["missing"] += 1
                gap_counter[key] = gap_counter.get(key, 0) + 1
        entry["complete"] = have
        entry["applicable"] = applicable
        entry["completeness"] = None if kind == "模板仓" or not applicable else round(
            have / applicable * 100.0, 1)
        if entry["completeness"] is not None:
            completeness_values.append(entry["completeness"])
        repos.append(entry)
    gaps = [{"category": key, "label": CATEGORY_LABELS.get(key, key), "count": count}
            for key, count in sorted(gap_counter.items(), key=lambda pair: -pair[1])]
    index_ready = bool(indexed) and any(int((row or {}).get("row_count") or 0) for row in indexed.values())
    return {
        "categories": [{"key": key, "label": label, "optional": optional}
                       for key, label, _path_re, _exts, optional, _hint in DOC_CATEGORIES],
        "statuses": [STATUS_HAVE, STATUS_MISS, STATUS_NA],
        "repos": repos,
        "summary": {
            "product_repos": len(repos) - template,
            "template_repos": template,
            "average_completeness": round(sum(completeness_values) / len(completeness_values), 1)
            if completeness_values else None,
            "top_gaps": gaps[:8],
            "index_ready": index_ready,
            "last_run": store.get_meta("doc_completeness_last_run", "") or "",
        },
        "generated_at": store.now(),
    }


def csv_text(allowed: set[str] | None = None) -> str:
    data = board(allowed)
    label_by_key = {item["key"]: item["label"] for item in data["categories"]}
    columns = [item["key"] for item in data["categories"]]
    lines = ["仓库,类型,完整度(%),有,适用," + ",".join(label_by_key[key] for key in columns)]
    for repo in data["repos"]:
        cells = [repo["categories"][key]["status"] for key in columns]
        completeness = "" if repo["completeness"] is None else repo["completeness"]
        lines.append(",".join([repo["repo"], repo["kind"], str(completeness),
                               str(repo["complete"]), str(repo["applicable"])] + cells))
    return "\ufeff" + "\n".join(lines) + "\n"


def loop() -> None:
    time.sleep(80)
    while True:
        try:
            if store.get_meta("doc_completeness_bootstrap", "") != "1":
                recalc()
                store.set_meta("doc_completeness_bootstrap", "1")
            else:
                last = store.get_meta("doc_completeness_last_run", "") or ""
                if not last.startswith(time.strftime("%Y-%m-%d")):
                    recalc()
        except Exception:
            import logging

            logging.exception("doc completeness loop failed")
        time.sleep(3600)
