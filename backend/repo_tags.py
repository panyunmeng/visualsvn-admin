"""仓库搜索与自动标签（rc24）：确定性推断、可解释、不依赖大模型。

推断纯函数输入=仓名/文件索引/提交统计；存储与锁定逻辑在本模块，SQLite 读写走 store。
阶段推断复用交付物清单 DELIVERABLE_CATEGORIES（与 rc26/task-6 产品资料完整性看板口径一致）。
"""
from __future__ import annotations

import re
import time

import store

CATEGORIES = [
    ("project", "项目编号"),
    ("series", "产品系列/型号"),
    ("stage", "阶段"),
    ("activity", "活跃度"),
    ("quality", "质量档"),
    ("customer", "客户"),
]
CATEGORY_LABELS = dict(CATEGORIES)
MANUAL_ONLY = {"customer"}

# 与 task-6 交付物清单一致：key -> (标签, 语义路径前缀)
DELIVERABLE_CATEGORIES = [
    ("approval", "产品承认书", ("0.产品承认书/", "1.立项/1.1客户资料/")),
    ("bom", "BOM", ("2.BOM单/", "6.生产文件/2.BOM单/")),
    ("production_hex", "生产 HEX", ("3.生产HEX/", "6.生产文件/3.生产HEX/")),
    ("test_standard", "生产测试标准", ("4.生产测试标准和测试要求/",)),
    ("serial_photo", "位号图", ("5.位号图/",)),
    ("cert", "认证资料", ("7.认证资料/",)),
    ("exception", "异常处理记录", ("8.异常处理记录/",)),
]
DESIGN_PREFIXES = ("2.硬件设计/", "4.软件设计/")
TEMPLATE_MARKERS = ("模板", "template", "范例", "示例", "占位", "sample")

# 拼音首字母表：覆盖当前产品词汇表（约 150 字）；表外字符不参与拼音匹配（不猜）。
PINYIN_INITIALS = {
    "朗": "l", "世": "s", "轨": "g", "道": "d", "锯": "j", "大": "d", "吕": "l",
    "无": "w", "刷": "s", "圆": "y", "博": "b", "潮": "c", "油": "y", "启": "q",
    "动": "d", "器": "q", "带": "d", "反": "f", "充": "c", "格": "g", "力": "l",
    "角": "j", "扳": "b", "关": "g", "心": "x", "清": "q", "洗": "x", "枪": "q",
    "浩": "h", "克": "k", "小": "x", "抛": "p", "光": "g", "机": "j", "磨": "m",
    "电": "d", "冲": "c", "剪": "j", "恒": "h", "友": "y", "锤": "c", "吸": "x",
    "尘": "c", "山": "s", "本": "b", "锂": "l", "款": "k", "空": "k", "压": "y",
    "白": "b", "马": "m", "割": "g", "草": "c", "代": "d", "工": "g", "卡": "k",
    "伦": "l", "特": "t", "斜": "x", "切": "q", "后": "h", "手": "s", "开": "k",
    "创": "c", "金": "j", "属": "s", "部": "b", "门": "m", "产": "c", "品": "p",
    "测": "c", "试": "s", "标": "b", "准": "z", "要": "y", "求": "q", "文": "w",
    "件": "j", "图": "t", "纸": "z", "册": "c", "说": "s", "明": "m", "书": "s",
    "硬": "y", "软": "r", "设": "s", "计": "j", "方": "f", "案": "a", "需": "x",
    "规": "g", "承": "c", "认": "r", "客": "k", "户": "h", "资": "z", "料": "l",
    "立": "l", "项": "x", "目": "m", "生": "s", "认": "r", "证": "z", "异": "y",
    "常": "c", "处": "c", "理": "l", "记": "j", "录": "l", "样": "y", "板": "b",
    "模": "m", "范": "f", "例": "l", "示": "s", "占": "z", "位": "w", "检": "j",
    "验": "y", "装": "z", "配": "p", "包": "b", "库": "k", "版": "b", "本": "b",
    "新": "x", "旧": "j", "维": "w", "护": "h", "培": "p", "训": "x", "指": "z",
    "导": "d", "流": "l", "程": "c", "控": "k", "制": "z", "驱": "q", "传": "c",
    "感": "g", "霍": "h", "尔": "e", "编": "b", "码": "m", "减": "j", "速": "s",
    "齿": "c", "轮": "l", "轴": "z", "风": "f", "扇": "s", "散": "s", "热": "r",
    "外": "w", "壳": "k", "结": "j", "构": "g", "工": "g", "艺": "y", "使": "s",
    "用": "y", "保": "b", "养": "y", "采": "c", "购": "g", "物": "w", "料": "l",
    "清": "q", "单": "d", "报": "b", "价": "j", "合": "h", "同": "t", "密": "m",
}
_NAME_RE = re.compile(r"^(\d{5})_(.*)$")
_SERIES_RE = re.compile(r"^[A-Za-z]{2,6}(?:\.[A-Za-z]{2,6})+\.[A-Za-z0-9]+$")


def parse_repo_name(name: str) -> dict:
    """仓名 → 项目编号 / 系列段 / 描述 / 是否产品仓。不猜：无法确定返回待确认。"""
    text = str(name or "").strip()
    match = _NAME_RE.match(text)
    if not match:
        return {"project": "非产品仓", "series": "待确认", "series_pending": True,
                "description": text, "product": False}
    project = match.group(1)
    rest = match.group(2)
    parts = rest.split("_")
    series = "待确认"
    pending = True
    if len(parts) >= 2 and _SERIES_RE.match(parts[0].strip()):
        series = parts[0].strip()
        pending = False
    description = "_".join(parts[1:]).strip() if len(parts) >= 2 else rest.strip()
    return {"project": project, "series": series, "series_pending": pending,
            "description": description, "product": True}


def is_real_file(path: str) -> bool:
    low = str(path or "").lower()
    if not low:
        return False
    leaf = low.rsplit("/", 1)[-1]
    return not any(marker in leaf for marker in TEMPLATE_MARKERS)


def deliverables(files: list[str]) -> dict:
    """按语义路径归类真实文件数量（交付物清单）。"""
    real = [path for path in files if is_real_file(path)]
    found = {}
    for key, _label, prefixes in DELIVERABLE_CATEGORIES:
        found[key] = sum(1 for path in real if any(path.lstrip("/").startswith(p) for p in prefixes))
    design = sum(1 for path in real
                 if any(path.lstrip("/").startswith(p) for p in DESIGN_PREFIXES))
    return {**found, "design": design, "real_files": len(real)}


def infer_stage(files: list[str]) -> tuple[str, float, str]:
    found = deliverables(files)
    if found["production_hex"] or (found["bom"] and found["approval"]):
        return "量产", 0.9, "有生产 HEX" if found["production_hex"] else "有 BOM 且有产品承认书"
    if found["design"]:
        return "开发中", 0.7, "有硬件/软件设计真实文件，未见生产交付物"
    if found["real_files"] < 3:
        return "空壳", 0.8, "真实文件少于 3 个（模板占位不计）"
    return "待确认", 0.4, "资料不齐，无法确定阶段"


def infer_activity(last_changed: str, now: float | None = None) -> tuple[str, float, str]:
    if not last_changed:
        return "沉寂", 0.3, "没有提交时间记录"
    try:
        from datetime import datetime

        stamp = datetime.fromisoformat(str(last_changed).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return "沉寂", 0.3, "提交时间格式无法解析"
    days = max(0, int(((now or time.time()) - stamp) / 86400))
    if days <= 90:
        return "活跃", 0.9, "最近提交 %d 天前（≤90）" % days
    if days <= 365:
        return "低频", 0.7, "最近提交 %d 天前（≤365）" % days
    return "沉寂", 0.8, "最近提交 %d 天前（>365）" % days


def infer_quality(sample: int, low: int) -> tuple[str, float, str]:
    sample = int(sample or 0)
    low = int(low or 0)
    if sample < 10:
        return "样本不足", 0.2, "近 7 天已判定样本 %d 条（<10）" % sample
    ratio = low / sample if sample else 0.0
    if ratio < 0.10:
        return "良好", 0.7, "近 7 天低质量 %d/%d" % (low, sample)
    if ratio <= 0.30:
        return "一般", 0.6, "近 7 天低质量 %d/%d" % (low, sample)
    return "偏低", 0.8, "近 7 天低质量 %d/%d" % (low, sample)


def infer_tags(name: str, files: list[str], last_changed: str = "",
               quality_sample: int = 0, quality_low: int = 0,
               now: float | None = None) -> list[dict]:
    """纯函数：一个仓库的全部自动标签（客户不自动推断）。"""
    parsed = parse_repo_name(name)
    tags = [
        {"category": "project", "tag": parsed["project"],
         "confidence": 1.0 if parsed["product"] else 0.3,
         "explain": "仓名 ^(\\d{5})_ 命中" if parsed["product"] else "仓名不是 5 位编号开头"},
        {"category": "series", "tag": parsed["series"],
         "confidence": 0.4 if parsed["series_pending"] else 0.9,
         "explain": "系列段无法确定，标待确认" if parsed["series_pending"] else "仓名第 2 段匹配系列格式"},
    ]
    stage, stage_conf, stage_why = infer_stage(files)
    tags.append({"category": "stage", "tag": stage, "confidence": stage_conf,
                 "explain": stage_why})
    activity, activity_conf, activity_why = infer_activity(last_changed, now)
    tags.append({"category": "activity", "tag": activity, "confidence": activity_conf,
                 "explain": activity_why})
    quality, quality_conf, quality_why = infer_quality(quality_sample, quality_low)
    tags.append({"category": "quality", "tag": quality, "confidence": quality_conf,
                 "explain": quality_why})
    return tags


# ---------------------------------------------------------------- 存储/重算 --
def _tags_index(rows: list[dict]) -> dict:
    index: dict[str, dict[str, list[dict]]] = {}
    for row in rows:
        index.setdefault(row["repo"], {}).setdefault(row["category"], []).append(row)
    return index


def rebuild(entries: list[dict], progress=None) -> dict:
    """entries: [{name, files, last_changed, quality_sample, quality_low, description}]。

    规则：locked=1 或已有 manual confirmed 的类别跳过；deleted 墓碑同 (tag,category) 不复活；
    其余自动标签以 pending 覆盖；人工/锁定行原样保留。
    """
    existing = store.repo_tags_rows()
    by_repo = _tags_index(existing)
    started = time.time()
    written = 0
    skipped_locked = 0
    for index, entry in enumerate(entries, 1):
        name = entry["name"]
        rows = by_repo.get(name, {})
        protected = {category for category, items in rows.items()
                     if any(item["locked"] or (item["source"] == "manual"
                                               and item["status"] == "confirmed")
                            for item in items)}
        tombstones = {(item["tag"], item["category"]) for items in rows.values()
                      for item in items if item["status"] == "deleted"}
        candidates = infer_tags(name, entry.get("files") or [],
                                entry.get("last_changed") or "",
                                entry.get("quality_sample") or 0,
                                entry.get("quality_low") or 0)
        for candidate in candidates:
            category = candidate["category"]
            if category in protected:
                skipped_locked += 1
                continue
            if (candidate["tag"], category) in tombstones:
                continue
            store.delete_pending_auto(name, category)
            store.upsert_repo_tag(name, candidate["tag"], category, source="auto",
                                  status="pending", locked=0,
                                  confidence=candidate["confidence"],
                                  explain=candidate["explain"])
            written += 1
        if progress:
            try:
                progress(index, len(entries), name)
            except Exception:
                pass
    summary = {"total": len(entries), "written": written,
               "skipped_locked": skipped_locked,
               "elapsed_ms": round((time.time() - started) * 1000)}
    store.set_meta("repo_tags_last_run", store.now())
    store.set_meta("repo_tags_progress", storage_json(summary))
    return summary


def storage_json(data: dict) -> str:
    import json

    return json.dumps(data, ensure_ascii=False)


def status() -> dict:
    rows = store.repo_tags_rows()
    return {"rows": len(rows), "repos": len({row["repo"] for row in rows}),
            "pending": sum(1 for row in rows if row["status"] == "pending"),
            "confirmed": sum(1 for row in rows if row["status"] == "confirmed"),
            "locked": sum(1 for row in rows if row["locked"]),
            "last_run": store.get_meta("repo_tags_last_run", "") or "",
            "progress": store.get_meta("repo_tags_progress", "") or ""}


# ------------------------------------------------------------------- 搜索 --
def pinyin_initials(text: str) -> str:
    return "".join(PINYIN_INITIALS.get(ch, "") for ch in str(text or ""))


def _match_score(name: str, description: str, tags: list[dict], needle: str) -> int | None:
    low = name.lower()
    q = needle.lower()
    if not q:
        return 0
    if low == q:
        return 0
    if low.startswith(q):
        return 1
    if q in low:
        return 2
    tag_values = [str(item["tag"]).lower() for item in tags]
    if any(q in value for value in tag_values):
        return 3
    desc = str(description or "")
    if q in desc.lower() or q in pinyin_initials(desc).lower():
        return 4
    return None


def search(entries: list[dict], needle: str = "", tag_filters: list[str] | None = None,
           page: int = 1, size: int = 50) -> dict:
    """entries: [{name, description, last_changed, tags:[{category,tag,status,locked}]}]。"""
    filters = []
    for raw in tag_filters or []:
        raw = str(raw or "").strip()
        if not raw:
            continue
        if ":" in raw:
            category, tag = raw.split(":", 1)
            filters.append((category.strip(), tag.strip()))
        else:
            filters.append(("", raw))
    matched = []
    for entry in entries:
        tags = entry.get("tags") or []
        if filters:
            if not all(any(item["category"] == category and item["tag"] == tag
                           for item in tags)
                       for category, tag in filters):
                continue
        needle_text = str(needle or "").strip()
        score = _match_score(entry["name"], entry.get("description") or "", tags,
                             needle_text)
        if score is None and not needle_text:
            score = 0
        if score is None and not filters:
            continue
        matched.append((score if score is not None else 5, entry))
    matched.sort(key=lambda pair: (pair[0], pair[1]["name"]))
    all_names = matched
    page = max(1, int(page or 1))
    size = max(1, min(int(size or 50), 200))
    start = (page - 1) * size
    facets: dict[str, dict[str, int]] = {category: {} for category, _label in CATEGORIES}
    pending = 0
    for _score, entry in all_names:
        for item in entry.get("tags") or []:
            if item["category"] not in facets:
                continue
            if item["tag"] not in facets[item["category"]]:
                facets[item["category"]][item["tag"]] = 0
            facets[item["category"]][item["tag"]] += 1
            if item["status"] == "pending":
                pending += 1
    return {"total": len(all_names), "page": page, "size": size,
            "pages": max(1, (len(all_names) + size - 1) // size),
            "items": [entry for _score, entry in matched[start:start + size]],
            "facets": facets, "pending_count": pending,
            "category_labels": CATEGORY_LABELS}
