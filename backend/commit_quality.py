"""提交日志质量判定：确定性红线 + 可插拔判定后端 + 二进制变更摘要。

架构（用户定稿）::

    rules（红线预筛） -> classifier（字符 n-gram 分类器，预留） -> llm（模型复核，预留）
    -> unknown（待人工复核，不计入低质量，也不计入合格）

* **误杀优先原则**：宁可漏判，不可把写了具体内容的日志判低。红线只保留毫无争议
  的判定；三条用户实测“合格样例”在规则层必须放行（见 tests/test_commit_quality.py）。
* **可解释**：每条判定都带 ``reasons`` / ``fields`` / ``judged_by``，页面据此展示
  为什么判低、判定来源（规则 / 分类器 / 模型）以及模型给的改写建议。
* **可离线**：控制台进程不直接调模型；worker（backend/quality_worker.py）通过 HTTP
  API 拉待判提交、判定后回写。本模块只做纯计算与客户端封装，便于单测打桩。

版本号识别统一用大小写不敏感的 ``[Rr]\\d{2,5}``：手写日志大小写随意，不要再试图区分
软件版本号与 SVN 修订号（用户明确否定过这种区分）。
"""
from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request

BACKENDS = ("rules", "classifier", "llm")
DEFAULT_BACKEND = "rules"
DEFAULT_EFFECTIVE_FROM = "2026-11-25"
# 用户最终裁决：日志质量统计默认 7 天滚动窗口（可配 7/30/90）；样本 <10 条不显示占比。
DEFAULT_WINDOW_DAYS = 7
MIN_SAMPLE_SIZE = 10
DEFAULT_LLM_TIMEOUT = 25.0
DEFAULT_LLM_MAX_TOKENS = 240
THINKING_MAX_TOKENS = 900


def is_thinking_model(name: str) -> bool:
    """推理型模型（R1 / GLM-Z1 / 显式 thinking）输出长且需要更大 max_tokens。"""
    low = str(name or "").lower()
    return any(token in low for token in ("r1", "glm-z1", "thinking", "reasoner"))


IMPROVED_STREAK = 5
IMPROVED_DAYS = 14

BINARY_EXTENSIONS = (
    ".schdoc", ".schlib", ".pcbdoc", ".pcblib", ".hex", ".bin", ".xlsx", ".xls",
    ".docx", ".doc", ".pdf", ".zip", ".7z", ".lib", ".dll",
)
RELEASE_PATH_MARKERS = ("6.生产文件", "3.生产HEX")
VERSION_RE = re.compile(r"[Rr]\d{2,5}")
REFDES_RE = re.compile(r"[A-Z]{1,3}\d{1,4}")
BEFORE_AFTER_RE = re.compile(r"(->|→|>|从.{0,20}到|由.{0,20}(改|变))")

# ---------------------------------------------------------------- 红线规则 --
RULE_LABELS = {
    "L1_TOO_SHORT": "太短（少于 4 个有效字符）",
    "L2_PLACEHOLDER": "只写了占位词（如“更新”“测试”）",
    "L4_REPEAT": "重复字符或短片段（如 aaaa、abcabcabc）",
    "L5_NO_CJK_ALNUM": "没有中文或字母数字内容",
    "L7_VAGUE_OBJECT": "只写了通用对象（程序/代码/文件…）",
    "L8_PLACEHOLDER": "含占位片段（xxx/TODO/待补充…）",
    "L9_ALL_DIGITS": "只有数字（如 1111111111）",
}

ACTION_WORDS = (
    "新增", "修复", "删除", "更新", "优化", "调整", "迁移", "合入", "发布", "重构",
    "补充", "上传", "测试", "修改", "提交", "增加", "移除", "替换", "重写", "回滚",
    "add", "fix", "remove", "update", "refactor", "revert", "bump", "merge", "move",
    "rename", "创建",
)
GENERIC_OBJECTS = (
    "程序", "代码", "文件", "资料", "东西", "内容", "文档", "图纸", "数据", "配置",
    "项目", "版本", "代码库", "仓库", "服务器", "系统", "功能", "问题", "程序代码",
)
PLACEHOLDER_WORDS = {
    "更新", "修改", "提交", "上传", "保存", "测试", "完成", "改", "修复", "新增",
    "ok", "test", "1", "11", "111", "1111", "aaa", "aaaa", "asdf", "qwer",
    "zzz", "...", "。。。", "无", "-", "。",
}
PLACEHOLDER_RE = re.compile(
    r"(?i)(x{2,}|123|abc|todo|tbd|待补充|待完善|占位|测试测试|稍后|回头)")
REPEAT_FRAGMENT = re.compile(r"^(.{1,3})\1+$")

# ------------------------------------------------------------- AI 提示词 --
SYSTEM_PROMPT = (
    "你是 Subversion 提交日志质量审核员。只判断这条日志是否说清了“改了什么对象、"
    "改成了什么、为什么改”；不评价代码好坏，不做道德评价。"
    "合格标准：有具体对象（型号/模块/位号/文件名）或前后值或原因或版本线索。"
    "涉及生产 HEX 或 6.生产文件 路径时要求有版本线索（R+数字）。"
    "文件是不是二进制与日志质量无关：改 .PcbDoc/.SchDoc/.PcbLib/.hex/.xlsx 等"
    "二进制文件是正常提交，不要因为“不可 diff”就加严或判低，照常按"
    "对象/改动/原因/版本线索判断。"
    "正例：`第一次提交，来自26xxx仓库，版本号Rxxx`；"
    "`由于xxx原因，更新hex，解决xxx问题，软件版本号Rxxx`；"
    "`R16封装从0603>0805,参数4.7K>10K;PCBPGND铺铜改变增加过流能力`。"
    "反例：`1111111111111`、`提交程序`、`提交xxxx`。"
    "版本号按大小写不敏感的 R+数字识别，不要区分 SVN 修订号。"
    "只输出一个 JSON 对象，不要额外文字："
    '{"verdict":"ok|low","reasons":["对象缺失"],'
    '"fields":{"object":"","change_before":"","change_after":"","reason":"","version_hint":""},'
    '"suggestion":"改写示例"}'
)


def _redline_message_reasons(message: str) -> tuple[list[str], list[str]]:
    text = str(message or "")
    stripped = text.strip()
    compact = re.sub(r"\s+", "", text)
    rules: list[str] = []
    if len(compact) < 4:
        rules.append("L1_TOO_SHORT")
    if stripped.lower() in PLACEHOLDER_WORDS:
        rules.append("L2_PLACEHOLDER")
    if REPEAT_FRAGMENT.match(compact):
        rules.append("L4_REPEAT")
    if not re.search(r"[0-9A-Za-z\u4e00-\u9fff]", re.sub(r"[\W_]+", "", text, flags=re.UNICODE)):
        rules.append("L5_NO_CJK_ALNUM")
    if _vague_object(text):
        rules.append("L7_VAGUE_OBJECT")
    if _placeholder_only(text):
        rules.append("L8_PLACEHOLDER")
    digits = re.sub(r"[\s\W_]+", "", text, flags=re.UNICODE)
    if digits and digits.isdigit():
        rules.append("L9_ALL_DIGITS")
    reasons = [RULE_LABELS[rule] for rule in rules]
    return rules, reasons


def _vague_object(text: str) -> bool:
    """True when only action + generic object words remain, e.g. 提交程序 / 更新文件.

    用户实测里 `提交程序` 必须判低；把动作词与通用名词都去掉后无实义残留即命中。
    """
    residue = text
    for word in sorted(ACTION_WORDS + GENERIC_OBJECTS, key=len, reverse=True):
        residue = re.sub(re.escape(word), "", residue, flags=re.I)
    residue = re.sub(r"[\s\W_]+", "", residue, flags=re.UNICODE)
    return not residue


def _placeholder_only(text: str) -> bool:
    """占位片段只有“几乎没有别的实义内容”时才判低。

    用户合格样例 1/2 里含 `26xxx`、`Rxxx` 这类模板占位（真实日志会写具体型号），
    如果见到 xxx 就判低会误杀；因此占位片段命中后还要看剩余实义内容是否不足 4 字。
    """
    if not PLACEHOLDER_RE.search(text):
        return False
    residue = PLACEHOLDER_RE.sub("", text)
    residue = re.sub(r"[\W_]+", "", residue, flags=re.UNICODE)
    return len(residue) < 4


GENERIC_TEMPLATE = "<对象/产品/型号> + <具体动作（调整了什么参数/逻辑/图纸）> + <影响/结果>（≥8 字）"
PRODUCT_PATH_RE = re.compile(r"(\d{5})_[A-Za-z0-9.]+_([^/\s]+)")
RULE_FIX = {
    "L1_TOO_SHORT": "补全“对象 + 改了什么 + 为什么/影响”，至少 8 个有效字符",
    "L2_PLACEHOLDER": "把占位词替换成具体动作和对象（例如“更新”改为“调整 U7 采样电阻 10K→4.7K”）",
    "L4_REPEAT": "删掉重复字符，写清对象与改动内容",
    "L5_NO_CJK_ALNUM": "补充中文或字母数字说明，写清对象与动作",
    "L7_VAGUE_OBJECT": "把“程序/代码/文件”替换成具体对象（型号/模块/位号/文件名）并说明改动与原因",
    "L8_PLACEHOLDER": "把 xxx/TODO/待补充 换成真实内容（型号、参数、版本或原因）",
    "L9_ALL_DIGITS": "补上对象、动作与原因，不要只写数字",
}


def _context(paths: str = "", repo: str = "") -> dict:
    """从变更路径/仓库名提取产品名、模块/文件名、二进制后缀（只用于示例措辞）。"""
    text = str(paths or "")
    product = ""
    match = PRODUCT_PATH_RE.search(text)
    if match:
        product = match.group(2).strip("_ ")
    if not product and repo:
        match = PRODUCT_PATH_RE.search(str(repo))
        if match:
            product = match.group(2).strip("_ ")
    files = changed_files(text)
    leaves = []
    for path in files:
        leaf = path.replace("\\", "/").rsplit("/", 1)[-1]
        if leaf and leaf not in leaves:
            leaves.append(leaf)
    module = ""
    if leaves:
        stem = os.path.splitext(leaves[0])[0]
        module = stem.split(".")[0][:24]
    return {"product": product, "module": module, "files": leaves[:5],
            "binary": binary_suffixes(text)}


def _why_for_rule(rule: str, message: str, context: dict) -> str:
    compact = re.sub(r"\s+", "", str(message or ""))
    count = len(compact)
    if rule == "L1_TOO_SHORT":
        return "仅 %d 个有效字符，低于 4 字红线（建议至少 8 字）" % count
    if rule == "L2_PLACEHOLDER":
        return "整条日志只有“更新/提交/测试”这类占位词，没有对象和改动内容"
    if rule == "L4_REPEAT":
        return "日志是重复字符/短片段（如 aaaa、abcabcabc），读不出改动内容"
    if rule == "L5_NO_CJK_ALNUM":
        return "没有中文或字母数字内容，只有符号/空白"
    if rule == "L7_VAGUE_OBJECT":
        return "只写了通用对象（程序/代码/文件…），没有具体型号、模块或文件名"
    if rule == "L8_PLACEHOLDER":
        return "含 xxx/TODO/待补充 等占位片段，发布前无法据此追溯"
    if rule == "L9_ALL_DIGITS":
        return "只有数字（如 1111111111），没有对象与动作"
    return RULE_LABELS.get(rule, rule)


HARD_BINARY_SUFFIXES = (".hex", ".bin", ".schdoc", ".schlib", ".pcbdoc", ".pcblib")


def _example_for_rules(rules: list[str], context: dict) -> str:
    product = context.get("product") or ""
    module = context.get("module") or ""
    binary = [suffix for suffix in (context.get("binary") or [])
              if str(suffix).lower() in HARD_BINARY_SUFFIXES]
    leaf = context.get("files")[0] if context.get("files") else ""
    if binary and ("L7_VAGUE_OBJECT" in rules or "L1_TOO_SHORT" in rules
                   or "L9_ALL_DIGITS" in rules or "L2_PLACEHOLDER" in rules):
        target = (product + " " + (leaf or "固件/图档")).strip()
        return "更新 " + target + "：说明改动的固件/参数/图档内容与原因，并给出影响"
    if product and module:
        return "修复 " + product + " " + module + "：补充具体改动点（参数/逻辑/图纸）与影响结果"
    if product:
        return "修复 " + product + "：补充具体改动点（参数/逻辑/图纸）与影响结果"
    if module:
        return "修复 " + module + "：补充具体改动点（参数/逻辑/图纸）与影响结果"
    return "修复 <对象/型号>：补充具体改动点（参数/逻辑/图纸）与影响结果"


def _improve_plan(message: str, paths: str = "", rules: list[str] | None = None,
                  repo: str = "") -> dict:
    """规则分支的可执行整改计划：problems（为什么/怎么改）+ 改写示例 + 要素模板。"""
    rules = list(rules or [])
    context = _context(paths, repo)
    problems = []
    for rule in rules:
        problems.append({
            "rule": rule,
            "label": RULE_LABELS.get(rule, rule),
            "why": _why_for_rule(rule, message, context),
            "fix": RULE_FIX.get(rule, "补充对象、动作与影响"),
        })
    suggestion = _example_for_rules(rules, context) if rules else ""
    return {"problems": problems, "suggestion": suggestion,
            "template": GENERIC_TEMPLATE,
            "context": {"product": context.get("product") or "",
                        "module": context.get("module") or ""}}


def improve_plan(message: str, paths: str = "", rules: list[str] | None = None,
                 repo: str = "") -> dict:
    """公开包装：API/回填脚本/测试共用（规则分支确定性、零模型成本）。"""
    return _improve_plan(message, paths, rules, repo)


def generic_plan(paths: str = "", repo: str = "") -> dict:
    """分类器/降级路径的通用模板（不编造具体事实，只给要素框架）。"""
    context = _context(paths, repo)
    return {"problems": [], "suggestion": "",
            "template": GENERIC_TEMPLATE,
            "context": {"product": context.get("product") or "",
                        "module": context.get("module") or ""}}


def evaluate_rules(message: str, paths: str = "") -> dict:
    """确定性红线预筛：命中即 low，理由固定；未命中交给可插拔判定层。"""
    rules, reasons = _redline_message_reasons(message)
    return {
        "verdict": "low" if rules else "ok",
        "rules": rules,
        "reasons": reasons,
        "judged_by": "rules",
    }


# ------------------------------------------------------------ 变更文件信息 --
def changed_files(paths: str) -> list[str]:
    """commits.paths 存的是每行 ``<A|M|D|R> <path>``；取出路径列表。"""
    files = []
    for line in str(paths or "").splitlines():
        parts = line.strip().split(" ", 1)
        if len(parts) == 2 and parts[1].strip():
            files.append(parts[1].strip())
    return files


def binary_files(paths: str) -> list[str]:
    out = []
    for path in changed_files(paths):
        low = path.lower()
        if any(low.endswith(ext) for ext in BINARY_EXTENSIONS):
            out.append(path)
    return out


def binary_suffixes(paths: str) -> list[str]:
    suffixes = []
    for path in binary_files(paths):
        suffix = os.path.splitext(path)[1].lower()
        if suffix and suffix not in suffixes:
            suffixes.append(suffix)
    return suffixes


def touches_release_area(paths: str, message: str = "") -> bool:
    for path in changed_files(paths):
        if any(marker in path for marker in RELEASE_PATH_MARKERS):
            return True
        if "hex" in path.lower():
            return True
    return "hex" in str(message or "").lower()


def has_version_hint(message: str) -> bool:
    return bool(VERSION_RE.search(str(message or "")))


def looks_detailed(message: str) -> bool:
    """是否写了具体对象/前后值/原因/版本线索——AI 不可用时的保守判据。"""
    text = str(message or "")
    if REFDES_RE.search(text) or BEFORE_AFTER_RE.search(text) or VERSION_RE.search(text):
        return True
    if re.search(r"(解决|避免|由于|因为|满足|客户要求|增加|提高|降低|防止)", text):
        return True
    return not _vague_object(text) and len(re.sub(r"\W+", "", text)) >= 8


# --------------------------------------------------------------- 分类器 --
class Classifier:
    """字符 n-gram + 逻辑回归的占位接口（用户要求先留接口，不训练模型）。

    模型文件是 JSON：``{"low": ["token", ...], "ok": ["token", ...]}``，用命中词占比
    做一次朴素打分。文件缺失/格式错误 → ``available()`` 为 False，调用方回退 rules。真正的训练等用户提供 300 条人工标注后再做（200 训练 / 100 盲测，误杀率
    > 5% 不得用于公示）。
    """

    def __init__(self, path: str = ""):
        self.path = str(path or "")
        self.low_tokens: list[str] = []
        self.ok_tokens: list[str] = []
        self.confidence_floor = 0.8
        self._load()

    def _load(self) -> None:
        if not self.path or not os.path.isfile(self.path):
            return
        try:
            with open(self.path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
            self.low_tokens = [str(x).lower() for x in (data.get("low") or [])]
            self.ok_tokens = [str(x).lower() for x in (data.get("ok") or [])]
        except (OSError, ValueError):
            self.low_tokens = []
            self.ok_tokens = []

    def available(self) -> bool:
        return bool(self.low_tokens or self.ok_tokens)

    def predict(self, message: str, paths: str = "") -> dict:
        if not self.available():
            return {"label": "", "confidence": 0.0, "top_features": []}
        text = (str(message or "") + " " + " ".join(changed_files(paths))).lower()
        low_hits = sum(1 for token in self.low_tokens if token and token in text)
        ok_hits = sum(1 for token in self.ok_tokens if token and token in text)
        if low_hits == 0 and ok_hits == 0:
            return {"label": "", "confidence": 0.0, "top_features": []}
        score = low_hits / float(low_hits + ok_hits)
        label = "low" if score >= 0.5 else "ok"
        confidence = abs(score - 0.5) * 2.0
        top = [token for token in self.low_tokens if token and token in text][:5]
        return {"label": label, "confidence": round(confidence, 3), "top_features": top}


def load_classifier(path: str = "") -> Classifier:
    return Classifier(path)


# ------------------------------------------------------------------- LLM --
class LLMError(Exception):
    """模型不可达/超时/输出无法解析；调用方据此记 unknown 或降级。"""


class LLMClient:
    """OpenAI 兼容 chat/completions 客户端（硅基流动 / llama.cpp 均可）。

    - 单条提交一次请求，temperature=0，max_tokens≈380；
    - 默认带 ``response_format={"type":"json_object"}``，模型不支持（400）时自动去掉重试；
    - 单条超时 25s，失败退避 2s 重试 1 次；429 同样退避后再试；
    - ``transport`` 可注入，单测用假模型构造正常/垃圾 JSON/超时/429 四种行为；
    - API key 只从参数/环境变量读取，不写任何日志或数据库。
    """

    def __init__(self, base_url: str = "", model: str = "", api_key: str = "",
                 timeout: float = DEFAULT_LLM_TIMEOUT, retries: int = 1,
                 max_tokens: int = DEFAULT_LLM_MAX_TOKENS, transport=None,
                 backoff: float = 2.0, enable_thinking: bool | None = None,
                 thinking: bool | None = None):
        self.base_url = str(base_url or "").rstrip("/")
        self.model = str(model or "")
        self._api_key = str(api_key or "")
        self.timeout = float(timeout or DEFAULT_LLM_TIMEOUT)
        self.retries = max(0, int(retries))
        self.thinking = is_thinking_model(self.model) if thinking is None else bool(thinking)
        self.max_tokens = int(THINKING_MAX_TOKENS if self.thinking else
                              (max_tokens or DEFAULT_LLM_MAX_TOKENS))
        # 非思考模型必须显式 enable_thinking=false：Qwen3 默认先输出思考过程会拖到超时
        self.enable_thinking = (True if self.thinking else False) if enable_thinking is None else enable_thinking
        self.transport = transport or self._http_post
        self.backoff = float(backoff)

    def available(self) -> bool:
        return bool(self.base_url and self.model and self._api_key)

    def _headers(self) -> dict:
        return {"Content-Type": "application/json",
                "Authorization": "Bearer " + self._api_key}

    def _payload(self, message: str, paths: str, with_response_format: bool) -> dict:
        files = changed_files(paths)
        user = json.dumps({
            "message": message,
            "changed_files": files[:40],
            "binary_files": binary_files(paths)[:20],
            "release_area": touches_release_area(paths, message),
        }, ensure_ascii=False)
        payload = {
            "model": self.model,
            "temperature": 0,
            "max_tokens": self.max_tokens,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": user},
            ],
        }
        if self.enable_thinking is not None:
            payload["enable_thinking"] = bool(self.enable_thinking)
        if with_response_format:
            payload["response_format"] = {"type": "json_object"}
        return payload

    def _http_post(self, url: str, headers: dict, payload: dict, timeout: float):
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(url, data=data, headers=headers, method="POST")
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read().decode("utf-8", "replace")

    def _call(self, payload: dict) -> tuple[int, str]:
        url = self.base_url + "/chat/completions"
        try:
            return self.transport(url, self._headers(), payload, self.timeout)
        except TypeError:
            # 兼容只接收 (url, headers, payload) 的简单假 transport
            return self.transport(url, self._headers(), payload)
        except (TimeoutError, OSError) as exc:
            raise LLMError("timeout: " + str(exc)) from exc

    def _request_with_retry(self, message: str, paths: str) -> dict:
        """请求 + 解析；HTTP 失败、超时、JSON 解析失败都算一次失败并重试。"""
        attempt = 0
        with_format = True
        last_error = ""
        while attempt <= self.retries:
            payload = self._payload(message, paths, with_format)
            try:
                status, text = self._call(payload)
            except LLMError as exc:
                last_error = str(exc)
                status, text = 0, ""
            if status == 400 and with_format:
                # 模型不支持 response_format：去掉参数重试，不算失败
                with_format = False
                continue
            if status == 200 and text:
                try:
                    return self.parse_output(text)
                except LLMError as exc:
                    last_error = str(exc)
            else:
                last_error = last_error or f"http={status}"
            attempt += 1
            if attempt <= self.retries:
                time.sleep(self.backoff * attempt)
        raise LLMError(last_error or "llm failed")

    @staticmethod
    def parse_output(text: str) -> dict:
        """容忍模型在 JSON 前后加说明文字/```json 代码块。"""
        raw = str(text or "").strip()
        end = raw.rfind("}")
        if end < 0:
            raise LLMError("unparseable-model-output")
        data = None
        starts = [index for index, char in enumerate(raw) if char == "{"]
        for start in reversed(starts):
            if start > end:
                continue
            try:
                candidate = json.loads(raw[start:end + 1])
            except ValueError:
                continue
            if isinstance(candidate, dict):
                data = candidate
                break
        if data is None:
            raise LLMError("unparseable-model-output")
        verdict = str(data.get("verdict") or "").strip().lower()
        if verdict not in ("ok", "low"):
            raise LLMError("unparseable-model-output")
        fields = data.get("fields") if isinstance(data.get("fields"), dict) else {}
        reasons = data.get("reasons") if isinstance(data.get("reasons"), list) else []
        return {
            "verdict": verdict,
            "reasons": [str(item)[:80] for item in reasons][:6],
            "fields": {key: str(fields.get(key) or "")[:200]
                       for key in ("object", "change_before", "change_after", "reason", "version_hint")},
            "suggestion": str(data.get("suggestion") or "")[:300],
        }

    def judge(self, message: str, paths: str = "") -> dict:
        if not self.available():
            raise LLMError("llm-not-configured")
        result = self._request_with_retry(message, paths)
        result["model"] = self.model
        result["judged_by"] = "llm"
        return result


def _env_llm_key() -> str:
    for name in ("VSVSN_QUALITY_LLM_API_KEY", "QUALITY_LLM_API_KEY", "SILICONFLOW_API_KEY"):
        value = os.environ.get(name)
        if value:
            return value
    return ""


def build_llm_client(config: dict, transport=None, model: str = "") -> LLMClient:
    """按完整配置构造单个模型的客户端（多模型调度见 backend/quality_pool.py）。"""
    judge = config.get("judge") if isinstance(config.get("judge"), dict) else {}
    models = list(judge.get("models") or config.get("llm_models") or [])
    chosen = model or (models[0] if models else "") or str(config.get("llm_model") or "")
    thinking = is_thinking_model(chosen)
    return LLMClient(
        base_url=str(judge.get("base_url") or config.get("llm_base_url") or ""),
        model=chosen,
        api_key=str(judge.get("api_key") or config.get("llm_api_key") or _env_llm_key()),
        timeout=float(config.get("per_model_timeout_sec") or config.get("llm_timeout")
                      or DEFAULT_LLM_TIMEOUT),
        transport=transport,
        enable_thinking=True if thinking else bool(config.get("enable_thinking", False)),
        thinking=thinking,
    )


# ------------------------------------------------------------------ 编排 --
def judge(message: str, paths: str = "", backend: str = DEFAULT_BACKEND,
          classifier: Classifier | None = None, llm: LLMClient | None = None) -> dict:
    """分层判定一条提交，返回可直接入库的结果。

    结果字段：``verdict``（ok/low/unknown）、``rules``、``reasons``、``fields``、
    ``suggestion``、``judged_by``（rules/classifier/llm/rules-fallback/llm-failed）、
    ``model``、``degraded``。``unknown`` 绝不等同 low：不计入低质量，也不计入合格。
    """
    backend = backend if backend in BACKENDS else DEFAULT_BACKEND
    redline = evaluate_rules(message, paths)
    base = {
        "verdict": redline["verdict"],
        "rules": redline["rules"],
        "reasons": list(redline["reasons"]),
        "fields": {},
        "suggestion": "",
        "judged_by": redline["judged_by"],
        "model": "",
        "degraded": False,
    }
    if redline["verdict"] == "low":
        plan = improve_plan(message, paths, redline["rules"])
        base["fields"] = {"problems": plan["problems"], "template": plan["template"]}
        base["suggestion"] = plan["suggestion"]
        return base
    if backend == "rules":
        return base

    came_from_classifier = False
    if backend == "classifier":
        clf = classifier if classifier is not None else load_classifier()
        if clf is not None and clf.available():
            prediction = clf.predict(message, paths)
            if prediction.get("confidence", 0) >= clf.confidence_floor and prediction.get("label"):
                base.update({
                    "verdict": prediction["label"],
                    "judged_by": "classifier",
                    "reasons": ["分类器置信度 %.2f" % prediction["confidence"]],
                    "fields": {"top_features": prediction.get("top_features") or []},
                })
                return base
        # 分类器缺失：回退 rules（模型文件是可选件）；置信度不足：交模型复核
        if clf is None or not clf.available():
            base.update({"judged_by": "rules-fallback", "degraded": True,
                         "reasons": ["分类器模型缺失，回退规则判定"],
                         "fields": {"template": GENERIC_TEMPLATE}})
            return base
        came_from_classifier = True
        backend = "llm"

    client = llm
    if client is None:
        # 只读环境变量，避免 worker/控制台外的调用去碰 admin.db；控制台读配置后显式传入
        client = build_llm_client({
            "llm_base_url": os.environ.get("VSVSN_QUALITY_LLM_BASE_URL", ""),
            "llm_model": os.environ.get("VSVSN_QUALITY_LLM_MODEL", ""),
            "llm_timeout": os.environ.get("VSVSN_QUALITY_LLM_TIMEOUT", "25"),
        })
    if not client.available():
        if came_from_classifier:
            # 分类器置信度不足又没有模型可复核：宁可判“待人工复核”，不可误杀
            return {
                "verdict": "unknown",
                "rules": [],
                "reasons": ["分类器置信度不足且模型未配置，待人工复核"],
                "fields": {"template": GENERIC_TEMPLATE},
                "suggestion": "",
                "judged_by": "classifier-uncertain",
                "model": "",
                "degraded": True,
            }
        # 预留后端未配置：回退到规则结论（未命中红线 => ok），并明确标记降级
        base.update({"judged_by": "rules-fallback", "degraded": True,
                     "reasons": ["模型未配置，仅规则判定"],
                     "fields": {"template": GENERIC_TEMPLATE}})
        return base
    try:
        result = client.judge(message, paths)
    except LLMError as exc:
        return {
            "verdict": "unknown",
            "rules": [],
            "reasons": ["模型判定失败：" + str(exc)[:120]],
            "fields": {"template": GENERIC_TEMPLATE},
            "suggestion": "",
            "judged_by": "llm-failed",
            "model": client.model,
            "degraded": True,
        }
    base.update({
        "verdict": result.get("verdict", "unknown"),
        "reasons": result.get("reasons") or [],
        "fields": result.get("fields") or {},
        "suggestion": result.get("suggestion") or "",
        "judged_by": "llm",
        "model": result.get("model") or client.model,
    })
    return base


# ---------------------------------------------------------------- 脱敏 --
DEFAULT_REDACT_MAP = ("客户A", "客户B", "客户C", "客户D")


def redact(message: str, known_names: list[str], mapping: dict | None = None) -> tuple[str, dict]:
    """把仓库名里的客户/型号片段替换成占位符；映射只在本地返回，不外发。

    仓库名用 ``_`` 分段（如 ``26218_DEM.GJ.GDJ206_SampleRailSaw1810EA``）：整段替换，
    剩余长 alnum 串（型号/料号）替换为 ``型号X``。默认关闭，云判定前建议开启。
    """
    text = str(message or "")
    local = dict(mapping or {})
    counter = [0]

    def placeholder() -> str:
        index = counter[0]
        counter[0] += 1
        base = DEFAULT_REDACT_MAP[index] if index < len(DEFAULT_REDACT_MAP) else "客户" + str(index + 1)
        return base

    candidates: set[str] = set()
    for name in {str(item) for item in known_names if item}:
        candidates.add(name)
        for segment in re.split(r"[_\s]+", name):
            if len(segment) < 2:
                continue
            candidates.add(segment)
            for cjk in re.findall(r"[\u4e00-\u9fff]{2,}", segment):
                candidates.add(cjk)
            for token in re.findall(r"[A-Za-z0-9][A-Za-z0-9.-]{3,}", segment):
                candidates.add(token)
    for candidate in sorted(candidates, key=len, reverse=True):
        if not candidate or candidate not in text:
            continue
        local.setdefault(candidate, placeholder())
        text = text.replace(candidate, local[candidate])
    # 型号/料号：字母+数字混排且长度 >= 5 的 token
    def _model_token(match: re.Match) -> str:
        token = match.group(0)
        if token in local:
            return local[token]
        label = "型号" + str(len([k for k in local.values() if k.startswith("型号")]) + 1)
        local[token] = label
        return label

    text = re.sub(r"\b(?=[A-Za-z0-9-]*\d)(?=[A-Za-z0-9-]*[A-Za-z])[A-Za-z0-9-]{5,}\b",
                  _model_token, text)
    return text, local


# ------------------------------------------------------------- 欠账状态 --
STATUS_LABELS = {
    "pending": "挂账",
    "improved": "已改善",
    "escalated": "已升级",
    "written_off": "已核销",
}


def debt_status(low_ts: str, later_verdicts: list[tuple[str, str]], now_ts: float,
                written_off: bool = False) -> str:
    """低质量提交的欠账状态（纯函数，便于单测）。

    ``later_verdicts`` 是同一作者在该提交之后的 ``(ts, verdict)`` 序列。
    规则（用户定稿）：连续 5 条合规 → 已改善；或 14 天内没有新增低质量 → 已改善；
    超过 14 天仍未改善 → 已升级；否则挂账。已核销优先。
    """
    if written_off:
        return "written_off"
    streak = 0
    last_low_at = low_ts
    for ts, verdict in later_verdicts:
        if verdict == "low":
            streak = 0
            last_low_at = ts
        elif verdict in ("ok", "unknown"):
            streak += 1
            if streak >= IMPROVED_STREAK:
                return "improved"
    low_epoch = _parse_ts(low_ts)
    last_low_epoch = _parse_ts(last_low_at)
    if low_epoch is None:
        return "pending"
    quiet_seconds = now_ts - (last_low_epoch if last_low_epoch else low_epoch)
    if quiet_seconds >= IMPROVED_DAYS * 86400 and streak < IMPROVED_STREAK:
        return "improved"
    if now_ts - low_epoch > IMPROVED_DAYS * 86400:
        return "escalated"
    return "pending"


def _parse_ts(value: str) -> float | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S%z"):
        try:
            import datetime

            return datetime.datetime.strptime(raw[:19], "%Y-%m-%dT%H:%M:%S").timestamp()
        except ValueError:
            continue
    return None
