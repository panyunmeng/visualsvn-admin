"""深色主题对比度回归（rc27 第 4 视角验收 P1-1 的修复守卫）。

背景：rc27 验收实测深色主题下三处不达标——
  主按钮白字 on #7cc4ee = 1.91:1；个人中心 ghost/文字链接 #0f5c94 on #111924 = 2.51:1；
  表格 sticky 操作列整块纯白底、表头文字 2.42:1。
根因是深色分支没生效（`.dark` 前缀规则永不匹配 + --surface-1 等语义变量从未定义），
修复集中在 styles.css 末尾的 `rc28-dt-fix` 块（全部限定 :root[data-theme="dark"]）。

本测试分两部分：

1. 静态（默认，`tests/run_release_checks.py` 收录，不需要浏览器）
   - 解析 styles.css：修复块必须存在、块内所有选择器都限定深色作用域（浅色零变化）；
   - 深色令牌必须存在、与浅色取值不同，且关键前景/背景对按 WCAG 2.x 相对亮度
     公式算出的对比度 >= 4.5:1；
   - sticky 操作列/表头不得是白底；
   - 反证：把某个深色令牌临时改回修复前的值，同一套断言必须失败。

2. 浏览器（可选，`--browser`）
   - 用 headless Edge（tests/cdp.py）打开「真实 index.html + 真实 styles.css +
     app.js 生成的代表性组件 DOM」，读主按钮/ghost/文字链接/sticky 操作列的
     computed 颜色，按 WCAG 公式验算并打印；浅色主题逐项比对修复前基线，
     证明浅色零变化；
   - `--css` 可指向旧版 styles.css + `--expect-buggy`，用来复现修复前的
     1.91 / 2.51 / 白带（作为反证）。

环境变量 VSVSN_THEME_CSS 可覆盖被测 CSS 路径（用于“临时改回旧值”的外部反证）。

Run:
  python tests\\test_theme_contrast.py
  python tests\\test_theme_contrast.py --browser
  python tests\\test_theme_contrast.py --browser --css _tmp_styles_old.css --expect-buggy
Exit: 0 = 全过，1 = 有失败，2 = --browser 但 Edge/websocket 不可用。
"""
from __future__ import annotations

import argparse
import functools
import json
import os
import re
import socket
import sys
import tempfile
import threading
import shutil
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
STYLES = Path(os.environ.get("VSVSN_THEME_CSS") or (ROOT / "webui" / "admin" / "static" / "styles.css"))
INDEX = ROOT / "webui" / "admin" / "index.html"
STATIC = ROOT / "webui" / "admin" / "static"
SHOTS = ROOT / "docs" / "walk" / "shots" / "dark-theme-fix"

DARK = ':root[data-theme="dark"]'
MARK_BEGIN = "rc28-dt-fix:begin"
MARK_END = "rc28-dt-fix:end"

# rc27 修复前基线（浅色主题同一批控件的实测值，来自 docs/walk/ux-a11y-rc27.md §6.2）
LIGHT_BASELINE = {
    "btn_primary_bg": (20, 118, 180),   # #1476b4，白字 4.91:1
    "btn_primary_fg": (255, 255, 255),
    "ghost_ink": (15, 92, 148),         # #0f5c94，面板上 7.05:1
    "sticky_bg": (255, 255, 255),       # 浅色 sticky 操作列是白底（本来就该白）
}

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


# --------------------------------------------------------------------------- 颜色 --
def _channel(v: float) -> float:
    c = v / 255.0
    return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4


def luminance(rgb) -> float:
    r, g, b = rgb[0], rgb[1], rgb[2]
    return 0.2126 * _channel(r) + 0.7152 * _channel(g) + 0.0722 * _channel(b)


def contrast(a, b) -> float:
    la, lb = luminance(a), luminance(b)
    hi, lo = max(la, lb), min(la, lb)
    return (hi + 0.05) / (lo + 0.05)


def _hex(rgb) -> str:
    return "#%02x%02x%02x" % (int(rgb[0]), int(rgb[1]), int(rgb[2]))


def parse_color(raw: str):
    """解析 #rgb/#rrggbb/rgb()/rgba()，返回 (r, g, b, a)；解析失败返回 None。"""
    if raw is None:
        return None
    value = raw.strip()
    match = re.fullmatch(r"#([0-9a-fA-F]{3}|[0-9a-fA-F]{6})", value)
    if match:
        digits = match.group(1)
        if len(digits) == 3:
            digits = "".join(ch * 2 for ch in digits)
        return (int(digits[0:2], 16), int(digits[2:4], 16), int(digits[4:6], 16), 1.0)
    match = re.fullmatch(r"rgba?\(([^)]*)\)", value)
    if match:
        parts = [p for p in re.split(r"[,\s/]+", match.group(1).strip()) if p]
        try:
            nums = [float(p) for p in parts]
        except ValueError:
            return None
        if len(nums) >= 3:
            alpha = nums[3] if len(nums) > 3 else 1.0
            return (nums[0], nums[1], nums[2], alpha)
    return None


def blend(fg_rgba, bg_rgb):
    """半透明前景叠在不透明背景上，返回实际渲染的 RGB。"""
    a = fg_rgba[3]
    return tuple(round(a * fg_rgba[i] + (1 - a) * bg_rgb[i]) for i in range(3))


# ------------------------------------------------------------------------ CSS 解析 --
def strip_comments(css: str) -> str:
    return re.sub(r"/\*.*?\*/", "", css, flags=re.S)


def _brace_body(text: str, open_index: int) -> tuple[str, int]:
    depth = 1
    i = open_index + 1
    while i < len(text) and depth:
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
        i += 1
    return text[open_index + 1:i - 1], i


def extract_between(css: str, begin: str, end: str) -> str:
    """取 begin/end 两个注释标记之间的 CSS 正文（去掉标记所在的注释本身）。"""
    start = css.find(begin)
    if start < 0:
        return ""
    comment_end = css.find("*/", start)
    start = comment_end + 2 if comment_end >= 0 else start + len(begin)
    end_pos = css.find(end, start)
    if end_pos < 0:
        return css[start:]
    comment_start = css.rfind("/*", start, end_pos)
    stop = comment_start if comment_start >= 0 else end_pos
    return css[start:stop]


def list_rules(text: str) -> list[tuple[str, str]]:
    """把 CSS 展开成 [(选择器, 声明块)]；@media 内的规则被展开（断言不依赖媒体条件）。"""
    rules: list[tuple[str, str]] = []
    i = 0
    while i < len(text):
        open_index = text.find("{", i)
        if open_index < 0:
            break
        selector = text[i:open_index].strip()
        body, after = _brace_body(text, open_index)
        if selector.startswith("@"):
            rules.extend(list_rules(body))
        elif selector:
            rules.append((selector, body))
        i = after
    return rules


def decls(body: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for part in body.split(";"):
        if ":" not in part:
            continue
        name, value = part.split(":", 1)
        name = name.strip()
        if name.startswith("--"):
            out[name] = value.strip()
    return out


def all_decls(body: str) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for part in body.split(";"):
        if ":" not in part:
            continue
        name, value = part.split(":", 1)
        out.append((name.strip(), value.strip()))
    return out


def selector_items(selector: str) -> list[str]:
    items: list[str] = []
    depth = 0
    current = ""
    for ch in selector:
        if ch in "([":
            depth += 1
        elif ch in ")]":
            depth -= 1
        if ch == "," and depth == 0:
            items.append(current.strip())
            current = ""
        else:
            current += ch
    if current.strip():
        items.append(current.strip())
    return items


def split_args(inner: str) -> list[str]:
    args: list[str] = []
    depth = 0
    current = ""
    for ch in inner:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        if ch == "," and depth == 0:
            args.append(current.strip())
            current = ""
        else:
            current += ch
    if current.strip():
        args.append(current.strip())
    return args


def root_token_bodies(css: str) -> list[str]:
    """所有 `:root { ... }` 块（不含 :root[data-theme=...]）。"""
    bodies: list[str] = []
    i = 0
    while True:
        start = css.find(":root {", i)
        if start < 0:
            break
        body, after = _brace_body(css, start + len(":root "))
        bodies.append(body)
        i = after
    return bodies


def token_maps(css: str, block_clean: str):
    """返回 (浅色令牌表, 深色令牌表)；深色表叠加修复块里的 :root[data-theme="dark"] 令牌。"""
    light: dict[str, str] = {}
    dark: dict[str, str] = {}
    for body in root_token_bodies(css):
        for name, value in decls(body).items():
            light[name] = value
            dark[name] = value
    start = block_clean.find(DARK)
    if start >= 0:
        brace = block_clean.find("{", start)
        if brace >= 0:
            body, _ = _brace_body(block_clean, brace)
            for name, value in decls(body).items():
                dark[name] = value
    return light, dark


def resolve(raw: str, tokens: dict[str, str], is_dark: bool):
    """把声明值解析成 (r, g, b, a)；支持 var(--x[, fallback]) 与 light-dark(a, b)。"""
    if raw is None:
        return None
    value = raw.strip()
    for flag in ("!important",):
        if value.endswith(flag):
            value = value[: -len(flag)].strip()
    if value.startswith("light-dark("):
        inner = value[len("light-dark("):-1]
        args = split_args(inner)
        if len(args) < 2:
            return None
        return resolve(args[1] if is_dark else args[0], tokens, is_dark)
    if value.startswith("var("):
        inner = value[len("var("):-1]
        args = split_args(inner)
        name = args[0].strip()
        if name in tokens:
            return resolve(tokens[name], tokens, is_dark)
        if len(args) > 1:
            return resolve(args[1], tokens, is_dark)
        return None
    return parse_color(value)


# ------------------------------------------------------------------------ 静态断言 --
PRIMARY_CHECK = "深色主按钮底色与白字"
GHOST_CHECK = "深色 ghost/文字链接前景与面板"
STICKY_CHECK = "深色 sticky 操作列背景不是白色"
TH_CHECK = "深色表头文字与 sticky 列背景"


def _find_rule_item(rules, item: str, prop: str) -> str | None:
    """最后一个「选择器列表里含 item 且声明块含 prop:」的声明块。"""
    found = None
    for selector, body in rules:
        if item in selector_items(selector) and re.search(r"(^|;|\s)" + re.escape(prop) + r"\s*:", body):
            found = body
    return found


def _decl_of(body: str, prop: str) -> str | None:
    found = None
    for name, value in all_decls(body):
        if name == prop:
            found = value
    return found


def run_static_checks(css_raw: str) -> list[dict[str, Any]]:
    css = strip_comments(css_raw)
    block_raw = extract_between(css_raw, MARK_BEGIN, MARK_END)
    block = strip_comments(block_raw)
    light, dark = token_maps(css, block)
    block_rules = list_rules(block)
    file_rules = list_rules(css)
    checks: list[dict[str, Any]] = []

    def add(name: str, ok: bool, detail: str = "") -> None:
        checks.append({"name": name, "ok": bool(ok), "detail": str(detail)[:400]})

    # ---- 1. 修复块结构：任何非深色作用域的规则都会改变浅色主题，必须为 0 ----
    add("深色修复块存在（rc28-dt-fix 标记）", bool(block_raw) and bool(block_rules),
        f"rules={len(block_rules)}")
    bad_selectors = []
    for selector, _body in block_rules:
        for item in selector_items(selector):
            if not item.startswith(DARK):
                bad_selectors.append(item[:80])
    add("修复块内所有选择器都限定 data-theme=dark（浅色零变化结构保证）",
        not bad_selectors, "; ".join(bad_selectors[:5]))

    # ---- 2. 深色令牌存在且与浅色取值不同 ----
    required = ["--brand-solid", "--brand-solid-hover", "--brand-on-panel",
                "--surface-1", "--surface-2", "--panel-soft", "--panel-hover",
                "--line", "--text-2", "--accent", "--ok-strong"]
    missing = [name for name in required if name not in dark]
    add("深色令牌齐全", not missing, "missing=" + ",".join(missing))
    changed = [name for name in required if light.get(name) != dark.get(name)]
    add("深色令牌与浅色取值不同（不是把浅色值抄一遍）", len(changed) >= 8,
        f"{len(changed)}/{len(required)} 不同")

    panel = resolve(dark.get("--surface-1"), dark, True)
    surface2 = resolve(dark.get("--surface-2"), dark, True)
    muted_dark = resolve(dark.get("--muted"), dark, True)
    add("深色面板令牌可解析", panel is not None and surface2 is not None,
        f"surface-1={panel} surface-2={surface2}")

    # ---- 3. 关键对比度（WCAG 2.x 相对亮度） ----
    white = (255, 255, 255, 1.0)
    solid = resolve(dark.get("--brand-solid"), dark, True)
    if solid:
        ratio = contrast(solid, white)
        add(PRIMARY_CHECK + " ≥4.5:1", ratio >= 4.5,
            f"{_hex(solid)} vs #ffffff = {ratio:.2f}")
    else:
        add(PRIMARY_CHECK + " ≥4.5:1", False, "--brand-solid 无法解析")
    solid_hover = resolve(dark.get("--brand-solid-hover"), dark, True)
    if solid_hover:
        ratio = contrast(solid_hover, white)
        add("深色主按钮 hover 底色与白字 ≥4.5:1", ratio >= 4.5,
            f"{_hex(solid_hover)} vs #ffffff = {ratio:.2f}")

    on_panel = resolve(dark.get("--brand-on-panel"), dark, True)
    if on_panel and panel:
        ratio = contrast(on_panel, panel)
        add(GHOST_CHECK + " ≥4.5:1", ratio >= 4.5,
            f"{_hex(on_panel)} vs {_hex(panel)} = {ratio:.2f}")

    if panel:
        add(STICKY_CHECK + "（亮度 < 0.12）", luminance(panel) < 0.12,
            f"{_hex(panel)} 亮度={luminance(panel):.3f}")
        if muted_dark:
            ratio = contrast(muted_dark, panel)
            add(TH_CHECK + " ≥4.5:1", ratio >= 4.5,
                f"{_hex(muted_dark)} vs {_hex(panel)} = {ratio:.2f}")

    # ---- 4. 深色作用域规则：主按钮 / ghost / sticky 列真的换成深色值 ----
    primary_body = _find_rule_item(block_rules, DARK + " .btn-primary", "background")
    if primary_body:
        bg_raw = _decl_of(primary_body, "background")
        bg = resolve(bg_raw, dark, True)
        ok = bg is not None and contrast(bg, white) >= 4.5
        add("深色 .btn-primary 背景规则 ≥4.5:1", ok,
            f"background={bg_raw} -> {_hex(bg) if bg else '?'} vs 白 {contrast(bg, white):.2f}" if bg else "无法解析")
        add("深色 .btn-primary 不再引用 --brand-dark（浅蓝 #7cc4ee）",
            "--brand-dark" not in (bg_raw or ""), f"background={bg_raw}")
    else:
        add("深色 .btn-primary 背景规则 ≥4.5:1", False, "修复块内没有 .btn-primary 深色规则")

    ghost_body = _find_rule_item(block_rules, DARK + " .btn-ghost", "color")
    if ghost_body:
        ink_raw = _decl_of(ghost_body, "color")
        ink = resolve(ink_raw, dark, True)
        ok = ink is not None and panel is not None and contrast(ink, panel) >= 4.5 and "!important" in ghost_body
        add("深色 .btn-ghost/.link-btn 前景规则 ≥4.5:1（!important）", ok,
            f"color={ink_raw} -> {_hex(ink) if ink else '?'} vs {_hex(panel) if panel else '?'} = "
            f"{contrast(ink, panel):.2f}" if ink and panel else "无法解析")
    else:
        add("深色 .btn-ghost/.link-btn 前景规则 ≥4.5:1（!important）", False, "修复块内没有 ghost 深色规则")

    sticky_body = _find_rule_item(block_rules, DARK + " .table-wrap table.data td.cell-actions", "background")
    if sticky_body:
        bg_raw = _decl_of(sticky_body, "background")
        bg = resolve(bg_raw, dark, True)
        ok = bg is not None and luminance(bg) < 0.12
        add("深色 sticky td.cell-actions 背景是主题色而非白色", ok,
            f"background={bg_raw} -> {_hex(bg) if bg else '?'}")
        th_body = _find_rule_item(block_rules, DARK + " .table-wrap table.data th.cell-actions", "background")
        add("深色 sticky th.cell-actions 背景规则存在", th_body is not None)
    else:
        add("深色 sticky td.cell-actions 背景是主题色而非白色", False, "修复块内没有 sticky 深色规则")
        add("深色 sticky th.cell-actions 背景规则存在", False)

    # ---- 5. 修复块内不得出现白色背景（含 rgba 混合后仍然发白的） ----
    white_bg = []
    for selector, body in block_rules:
        for name, value in all_decls(body):
            if name not in ("background", "background-color"):
                continue
            color = resolve(value, dark, True)
            if not color:
                continue
            rendered = blend(color, panel) if color[3] < 1 and panel else color
            if luminance(rendered) > 0.6:
                white_bg.append(f"{selector_items(selector)[0][:60]}={value}")
    add("修复块内没有白色/浅色背景", not white_bg, "; ".join(white_bg[:5]))

    # ---- 6. 修复块内自带背景+前景的徽标对，全部 >=4.5:1 ----
    bad_badges = []
    badge_pairs = 0
    for selector, body in block_rules:
        bg_raw = _decl_of(body, "background")
        fg_raw = _decl_of(body, "color")
        if not bg_raw or not fg_raw:
            continue
        bg = resolve(bg_raw, dark, True)
        fg = resolve(fg_raw, dark, True)
        if not bg or not fg:
            continue
        badge_pairs += 1
        rendered = blend(bg, panel) if bg[3] < 1 and panel else bg
        ratio = contrast(fg, rendered)
        if ratio < 4.5:
            bad_badges.append(f"{selector_items(selector)[0][:60]} {ratio:.2f}")
    add("深色徽标前景/背景对全部 ≥4.5:1", not bad_badges,
        f"{badge_pairs} 对；不达标: " + "; ".join(bad_badges[:5]))

    # ---- 7. 浅色基线：这些规则/令牌还在，浅色就还是修复前的颜色 ----
    brand_dark_light = resolve("var(--brand-dark)", light, False)
    if brand_dark_light:
        ratio = contrast(brand_dark_light, (255, 255, 255, 1.0))
        add("浅色 --brand-dark 仍是 #1476b4（白字 4.91:1）",
            _hex(brand_dark_light) == "#1476b4" and ratio >= 4.85, f"{_hex(brand_dark_light)} = {ratio:.2f}")
    else:
        add("浅色 --brand-dark 仍是 #1476b4（白字 4.91:1）", False, "无法解析")

    light_primary = _find_rule_item(file_rules, ".btn-primary", "background")
    add("浅色主按钮规则仍走 --brand-dark（未改动）",
        bool(light_primary) and "--brand-dark" in (_decl_of(light_primary or "", "background") or ""),
        f"background={_decl_of(light_primary or '', 'background')}")

    light_ghost = None
    for selector, body in file_rules:
        if ".btn-ghost" in selector_items(selector) and "#0f5c94" in body and "!important" in body:
            light_ghost = body
    add("浅色 ghost 仍由 #0f5c94 !important 规则兜底（7.05:1，未改动）", light_ghost is not None)

    muted_light = resolve("var(--muted)", light, False)
    panel_light = resolve("var(--panel)", light, False)
    if muted_light and panel_light:
        ratio = contrast(muted_light, panel_light)
        add("浅色次要灰字/表头基线 ≥4.5:1", ratio >= 4.5,
            f"{_hex(muted_light)} vs {_hex(panel_light)} = {ratio:.2f}")
    return checks


# ------------------------------------------------------------------- 静态反证 --
def run_reverse_proofs(css_raw: str) -> list[dict[str, Any]]:
    """把深色令牌临时改回修复前的值，断言同一套检查必须失败。"""
    results: list[dict[str, Any]] = []
    cases = [
        ("--brand-solid: #1f6feb;", "--brand-solid: #7cc4ee;", PRIMARY_CHECK, "主按钮改回浅蓝 #7cc4ee"),
        ("--brand-on-panel: #bfe4fa;", "--brand-on-panel: #0f5c94;", GHOST_CHECK, "ghost 改回浅色主题深蓝 #0f5c94"),
        ("--surface-1: #111924;", "--surface-1: #ffffff;", STICKY_CHECK, "表面色改回白色 #ffffff"),
    ]
    for old, new, expect, label in cases:
        mutated = css_raw.replace(old, new, 1)
        if mutated == css_raw:
            results.append({"name": f"反证：{label}", "ok": False, "detail": "替换锚点不存在"})
            continue
        checks = run_static_checks(mutated)
        failed = [c["name"] for c in checks if not c["ok"]]
        hit = [name for name in failed if expect in name]
        results.append({
            "name": f"反证：{label} → 测试必须失败",
            "ok": bool(hit),
            "detail": f"失败断言: {hit[:2]}" if hit else f"期望 {expect} 失败，实际失败项={failed[:4]}",
        })
    return results


def print_checks(checks: list[dict[str, Any]], label: str) -> tuple[int, int]:
    passed = sum(1 for c in checks if c["ok"])
    print(f"\n=== {label}（{passed}/{len(checks)}）===")
    for item in checks:
        mark = "PASS" if item["ok"] else "FAIL"
        print(f"[{mark}] {item['name']}" + (f"  ({item['detail']})" if item["detail"] else ""))
    return passed, len(checks)


# ------------------------------------------------------------------ 浏览器实测 --
VIEW_HTML = (
    '<div class="page-head"><div class="page-head-main">'
    '<h1 class="page-title">仓库</h1>'
    '<p class="page-desc">服务端分页、排序与搜索：点击表头排序，点击行进入仓库详情。</p></div>'
    '<div class="page-actions">'
    '<button type="button" class="btn btn-subtle">刷新</button>'
    '<button type="button" class="btn btn-primary">新建仓库</button></div></div>'
    '<div class="panel"><div class="panel-head"><div class="panel-head-main">'
    '<h2 class="panel-title">仓库</h2><span class="panel-sub">共 37 个仓库 · 按名称升序</span>'
    '</div><div class="panel-tools"><span class="muted small">每页 20</span></div></div>'
    '<div class="table-wrap"><table class="data repo-table"><thead><tr>'
    '<th scope="col">仓库名称</th><th scope="col">描述</th><th scope="col">版本</th>'
    '<th scope="col">最后修改</th><th scope="col">最后作者</th><th scope="col" class="num">大小</th>'
    '<th scope="col" class="cell-actions">操作</th></tr></thead><tbody>'
    '<tr><td class="cell-name"><span class="repo-name">26080_DEM.GJ.JS202_麦士福健身器材客户款</span></td>'
    '<td class="cell-desc"><span class="desc-text">—</span></td><td>r82</td>'
    '<td>2026-11-18 09:24:07</td><td>admin</td><td class="num">181.6 MB</td>'
    '<td class="cell-actions">'
    '<button type="button" class="btn btn-sm btn-ghost">详情</button>'
    '<button type="button" class="btn btn-sm btn-ghost">复制</button>'
    '<button type="button" class="btn btn-sm btn-ghost is-danger">删除</button></td></tr>'
    '<tr><td class="cell-name"><span class="repo-name">26115_DEM.GJ.SZ013_金都4500W无电解水钻</span></td>'
    '<td class="cell-desc"><span class="desc-text">—</span></td><td>r84</td>'
    '<td>2026-11-26 10:09:25</td><td>zhangfeipeng</td><td class="num">204.4 MB</td>'
    '<td class="cell-actions">'
    '<button type="button" class="btn btn-sm btn-ghost">详情</button>'
    '<button type="button" class="btn btn-sm btn-ghost">复制</button>'
    '<button type="button" class="btn btn-sm btn-ghost is-danger">删除</button></td></tr>'
    '</tbody></table></div></div>'
    '<div class="panel"><div class="panel-head"><div class="panel-head-main">'
    '<h2 class="panel-title">我的仓库</h2></div></div>'
    '<div class="table-wrap"><table class="data"><thead><tr><th scope="col">仓库</th>'
    '<th scope="col">权限</th><th scope="col">最近访问</th><th scope="col" class="cell-right">操作</th>'
    '</tr></thead><tbody><tr><td>demo-app</td><td>读写</td><td>刚刚</td>'
    '<td class="cell-right"><a id="me-open" class="btn btn-sm btn-ghost" href="#/repos/demo-app">打开</a>'
    '</td></tr></tbody></table></div>'
    '<div class="table-wrap"><table class="data"><thead><tr><th scope="col">显示名</th>'
    '<th scope="col" class="cell-right">操作</th></tr></thead><tbody><tr><td>admin</td>'
    '<td class="cell-right"><button id="me-settings" class="link-btn" type="button">设置</button>'
    '</td></tr></tbody></table></div></div>'
    '<div class="panel"><div class="panel-head"><div class="panel-head-main">'
    '<h2 class="panel-title">文件</h2><span class="panel-sub">main</span></div></div>'
    '<div class="file-list">'
    '<button type="button" class="file-row"><span class="file-type type-dir">目录</span>'
    '<span class="file-name">src</span><span class="file-meta muted">—</span></button>'
    '<button type="button" class="file-row"><span class="file-type type-code">C</span>'
    '<span class="file-name">main.c</span><span class="file-meta muted">12.3 KB</span></button>'
    '<button type="button" class="file-row"><span class="file-type type-pdf">PDF</span>'
    '<span class="file-name">手册.pdf</span><span class="file-meta muted">2.1 MB</span></button>'
    '</div></div>'
)

MEASURE_JS = r"""
(function () {
  function rgb(v) {
    var m = /rgba?\(([^)]+)\)/.exec(v || "");
    if (!m) return null;
    var p = m[1].split(",").map(function (x) { return parseFloat(x); });
    return { r: p[0], g: p[1], b: p[2], a: p.length > 3 ? p[3] : 1 };
  }
  function ownBg(el) {
    var c = rgb(getComputedStyle(el).backgroundColor);
    return c && c.a > 0.999 ? c : null;
  }
  function effBg(el) {
    var n = el;
    while (n && n.nodeType === 1) {
      var c = ownBg(n);
      if (c) return { r: c.r, g: c.g, b: c.b };
      n = n.parentElement;
    }
    return { r: 255, g: 255, b: 255 };
  }
  function row(name, sel) {
    var el = document.querySelector(sel);
    if (!el) return { name: name, selector: sel, missing: true };
    var cs = getComputedStyle(el);
    var fg = rgb(cs.color);
    var ob = ownBg(el);
    var eff = effBg(el);
    return {
      name: name, selector: sel,
      text: (el.textContent || "").trim().slice(0, 24),
      color: [Math.round(fg.r), Math.round(fg.g), Math.round(fg.b)],
      ownBg: ob ? [Math.round(ob.r), Math.round(ob.g), Math.round(ob.b)] : null,
      effBg: [Math.round(eff.r), Math.round(eff.g), Math.round(eff.b)]
    };
  }
  return {
    theme: document.documentElement.getAttribute("data-theme"),
    colorScheme: getComputedStyle(document.documentElement).colorScheme,
    rows: [
      row("主按钮（新建仓库）", ".page-actions .btn-primary"),
      row("ghost 按钮（打开）", "#me-open"),
      row("文字链接（设置）", "#me-settings"),
      row("表头 sticky 操作列", ".table-wrap table.data thead th.cell-actions"),
      row("单元格 sticky 操作列", ".table-wrap table.data tbody td.cell-actions"),
      row("操作列内 ghost（详情）", ".table-wrap table.data tbody td.cell-actions .btn-ghost"),
      row("普通表头（仓库名称）", ".table-wrap table.data thead th"),
      row("文件类型徽标（PDF）", ".file-type.type-pdf")
    ]
  };
})()
"""


def _free_port(start: int = 0) -> int:
    for port in range(start, start + 200) if start else [0]:
        with socket.socket() as sock:
            try:
                sock.bind(("127.0.0.1", port))
            except OSError:
                continue
            return sock.getsockname()[1]
    raise RuntimeError("no free port")


class _QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, *_args):  # noqa: D102 - 静默访问日志
        pass


def _build_site(directory: Path, css_path: Path) -> None:
    """真实 index.html + 真实 styles.css + 代表性 #view DOM，去掉会调 API 的脚本。"""
    site = directory / "site"
    (site / "static").mkdir(parents=True, exist_ok=True)
    shutil.copyfile(css_path, site / "static" / "styles.css")
    for name in ("brand-logo.png", "favicon.png"):
        src = STATIC / name
        if src.is_file():
            shutil.copyfile(src, site / "static" / name)
    html = INDEX.read_text(encoding="utf-8")
    html = html.replace("/admin/static/", "/static/")
    html = re.sub(r'<script[^>]*src="/static/(?:app|index-chip|account-menu)\.js"[^>]*></script>', "", html)
    html = re.sub(r"<script>window\.__VSVSN_API_ROOT__.*?</script>", "", html, flags=re.S)
    boot = """
<script>
(function () {
  var theme = new URLSearchParams(location.search).get("theme") || "dark";
  document.documentElement.setAttribute("data-theme", theme);
  var boot = document.getElementById("boot-screen"); if (boot) boot.hidden = true;
  var login = document.getElementById("login-screen"); if (login) login.hidden = true;
  var app = document.getElementById("app"); if (app) app.hidden = false;
  function txt(id, value) { var el = document.getElementById(id); if (el) el.textContent = value; }
  txt("page-title", "仓库");
  txt("top-user", "admin"); txt("top-role", "超级管理员");
  txt("side-user", "admin"); txt("side-role", "超级管理员");
  txt("top-avatar", "P"); txt("side-avatar", "P");
  document.querySelectorAll("[data-admin-only],[data-superadmin-only]").forEach(function (el) { el.hidden = false; });
  document.querySelectorAll('.nav-link[data-nav="repos"]').forEach(function (el) { el.classList.add("is-active"); });
  var view = document.getElementById("view");
  if (view) view.innerHTML = %s;
})();
</script>
""" % (json.dumps(VIEW_HTML, ensure_ascii=False),)
    html = html.replace("</body>", boot + "</body>")
    (site / "index.html").write_text(html, encoding="utf-8")


def _serve(directory: Path):
    server = ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(_QuietHandler, directory=str(directory)))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


def _row(rows: list[dict], name: str) -> dict:
    for row in rows:
        if row.get("name") == name:
            return row
    return {"name": name, "missing": True}


def _row_contrast(row: dict) -> float:
    bg = row.get("ownBg") or row.get("effBg")
    return contrast(tuple(row["color"]), tuple(bg))


def _browser_checks(data: dict) -> list[dict[str, Any]]:
    rows = data.get("rows") or []
    checks: list[dict[str, Any]] = []

    def add(name: str, ok: bool, detail: str = "") -> None:
        checks.append({"name": name, "ok": bool(ok), "detail": str(detail)[:400]})

    def simple(name: str, row_name: str) -> tuple[dict, float]:
        row = _row(rows, row_name)
        if row.get("missing"):
            add(name, False, f"元素缺失: {row.get('selector')}")
            return row, 0.0
        ratio = _row_contrast(row)
        return row, ratio

    add("浏览器主题 = dark", data.get("theme") == "dark",
        f"data-theme={data.get('theme')} color-scheme={data.get('colorScheme')}")

    primary, primary_ratio = simple("深色主按钮 白字对比度 ≥4.5", "主按钮（新建仓库）")
    add("深色主按钮底色不是浅蓝 #7cc4ee", (primary.get("ownBg") or []) != [124, 196, 238],
        f"ownBg={primary.get('ownBg')}")
    add("深色主按钮 白字对比度 ≥4.5:1", not primary.get("missing") and primary_ratio >= 4.5,
        f"{primary.get('color')} on {primary.get('ownBg')} = {primary_ratio:.2f}")

    ghost, ghost_ratio = simple("深色 ghost 按钮（打开）≥4.5", "ghost 按钮（打开）")
    add("深色 ghost 按钮（打开）≥4.5:1", not ghost.get("missing") and ghost_ratio >= 4.5,
        f"{ghost.get('color')} on {ghost.get('effBg')} = {ghost_ratio:.2f}")
    link, link_ratio = simple("深色 文字链接（设置）≥4.5", "文字链接（设置）")
    add("深色 文字链接（设置）≥4.5:1", not link.get("missing") and link_ratio >= 4.5,
        f"{link.get('color')} on {link.get('effBg')} = {link_ratio:.2f}")

    sticky_td = _row(rows, "单元格 sticky 操作列")
    own = sticky_td.get("ownBg")
    add("深色 sticky 操作列背景不是白色", bool(own) and luminance(own) < 0.12,
        f"ownBg={own} 亮度={luminance(own):.3f}" if own else "背景透明/元素缺失")
    sticky_th = _row(rows, "表头 sticky 操作列")
    th_bg = sticky_th.get("ownBg") or sticky_th.get("effBg")
    th_ratio = contrast(tuple(sticky_th["color"]), tuple(th_bg)) if not sticky_th.get("missing") else 0.0
    add("深色 sticky 表头文字 ≥4.5:1", not sticky_th.get("missing") and th_ratio >= 4.5,
        f"{sticky_th.get('color')} on {th_bg} = {th_ratio:.2f}")
    action_ghost = _row(rows, "操作列内 ghost（详情）")
    ratio = _row_contrast(action_ghost) if not action_ghost.get("missing") else 0.0
    add("深色 sticky 操作列内 ghost 文字 ≥4.5:1", not action_ghost.get("missing") and ratio >= 4.5,
        f"color={action_ghost.get('color')} on {action_ghost.get('ownBg') or action_ghost.get('effBg')} = {ratio:.2f}")
    return checks


def _browser_light_checks(data: dict) -> list[dict[str, Any]]:
    rows = data.get("rows") or []
    checks: list[dict[str, Any]] = []

    def add(name: str, ok: bool, detail: str = "") -> None:
        checks.append({"name": name, "ok": bool(ok), "detail": str(detail)[:400]})

    add("浏览器主题 = light", data.get("theme") == "light", f"data-theme={data.get('theme')}")

    primary = _row(rows, "主按钮（新建仓库）")
    ratio = _row_contrast(primary) if not primary.get("missing") else 0.0
    ok = (not primary.get("missing")
          and tuple(primary.get("ownBg") or ()) == LIGHT_BASELINE["btn_primary_bg"]
          and tuple(primary.get("color") or ()) == LIGHT_BASELINE["btn_primary_fg"]
          and ratio >= 4.85)
    add("浅色主按钮 = 白字 on #1476b4（4.91:1，与修复前一致）", ok,
        f"{primary.get('color')} on {primary.get('ownBg')} = {ratio:.2f}")

    for row_name, check_name in (("ghost 按钮（打开）", "浅色 ghost（打开）"), ("文字链接（设置）", "浅色 文字链接（设置）")):
        row = _row(rows, row_name)
        ratio = _row_contrast(row) if not row.get("missing") else 0.0
        ok = (not row.get("missing") and tuple(row.get("color") or ()) == LIGHT_BASELINE["ghost_ink"]
              and ratio >= 7.0)
        add(f"{check_name} = #0f5c94（7.05:1，与修复前一致）", ok,
            f"color={row.get('color')} on {row.get('effBg')} = {ratio:.2f}")

    sticky = _row(rows, "单元格 sticky 操作列")
    ok = tuple(sticky.get("ownBg") or ()) == LIGHT_BASELINE["sticky_bg"]
    add("浅色 sticky 操作列仍是白底（与修复前一致）", ok, f"ownBg={sticky.get('ownBg')}")
    th = _row(rows, "表头 sticky 操作列")
    th_bg = th.get("ownBg") or th.get("effBg")
    ratio = contrast(tuple(th["color"]), tuple(th_bg)) if not th.get("missing") else 0.0
    add("浅色 sticky 表头文字 ≥4.5:1（与修复前一致）", not th.get("missing") and ratio >= 4.5,
        f"{th.get('color')} on {th_bg} = {ratio:.2f}")
    return checks


def _buggy_checks(data: dict) -> list[dict[str, Any]]:
    """修复前基线复现：三个缺陷都必须被本测试抓到。"""
    rows = data.get("rows") or []
    checks: list[dict[str, Any]] = []

    def add(name: str, ok: bool, detail: str = "") -> None:
        checks.append({"name": name, "ok": bool(ok), "detail": str(detail)[:400]})

    primary = _row(rows, "主按钮（新建仓库）")
    ratio = _row_contrast(primary) if not primary.get("missing") else 99.0
    add("复现：深色主按钮白字 <4.5（rc27 = 1.91）", ratio < 4.5,
        f"{primary.get('color')} on {primary.get('ownBg')} = {ratio:.2f}")
    ghost = _row(rows, "ghost 按钮（打开）")
    ratio = _row_contrast(ghost) if not ghost.get("missing") else 99.0
    add("复现：深色 ghost 链接 <4.5（rc27 = 2.51）", ratio < 4.5,
        f"{ghost.get('color')} on {ghost.get('effBg')} = {ratio:.2f}")
    sticky = _row(rows, "单元格 sticky 操作列")
    own = sticky.get("ownBg") or [255, 255, 255]
    add("复现：深色 sticky 操作列整块白底", luminance(own) > 0.9, f"ownBg={own}")
    th = _row(rows, "表头 sticky 操作列")
    th_bg = th.get("ownBg") or th.get("effBg")
    ratio = contrast(tuple(th["color"]), tuple(th_bg)) if not th.get("missing") else 99.0
    add("复现：深色 sticky 表头文字 <4.5（rc27 = 2.42）", ratio < 4.5,
        f"{th.get('color')} on {th_bg} = {ratio:.2f}")
    return checks


def browser_mode(css_path: Path, expect_buggy: bool) -> int:
    try:
        sys.path.insert(0, str(ROOT / "tests"))
        from cdp import Browser  # noqa: WPS433 - 延迟导入：静态模式不需要 websocket
    except Exception as exc:  # pragma: no cover - 环境不满足
        print(f"SKIP --browser：无法载入 tests/cdp.py（{exc}）")
        return 2
    if not Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe").is_file():
        print("SKIP --browser：本机没有 Edge")
        return 2

    SHOTS.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="vsadmin-theme-"))
    server = thread = None
    browser = None
    try:
        _build_site(work, css_path)
        server, thread = _serve(work / "site")
        base = f"http://127.0.0.1:{server.server_address[1]}"
        browser = Browser(port=_free_port(9400) or 9400, profile=tempfile.mkdtemp(prefix="vsadmin-theme-cdp-"))
        browser.start()
        browser._send("Emulation.setDeviceMetricsOverride",
                      {"width": 1440, "height": 900, "deviceScaleFactor": 1, "mobile": False})
        results = []

        browser.goto(base + "/index.html?theme=dark", settle=1.2)
        dark = browser.eval(MEASURE_JS)
        print("\n=== 浏览器实测 · 深色主题（headless Edge 1440×900，computeStyle）===")
        for row in dark.get("rows", []):
            bg = row.get("ownBg") or row.get("effBg")
            ratio = contrast(tuple(row["color"]), tuple(bg)) if not row.get("missing") else 0.0
            print(f"  {row['name']:<22s} color={row.get('color')} bg={bg} contrast={ratio:5.2f}")
        if expect_buggy:
            shot = SHOTS / "dark-before-1440.png"
            checks = _buggy_checks(dark)
        else:
            shot = SHOTS / "dark-after-1440.png"
            checks = _browser_checks(dark)
        browser.screenshot(str(shot))
        print(f"  截图: {shot}")
        results += checks

        if not expect_buggy:
            browser.goto(base + "/index.html?theme=light", settle=1.2)
            light = browser.eval(MEASURE_JS)
            print("\n=== 浏览器实测 · 浅色主题对照（应与修复前完全一致）===")
            for row in light.get("rows", []):
                bg = row.get("ownBg") or row.get("effBg")
                ratio = contrast(tuple(row["color"]), tuple(bg)) if not row.get("missing") else 0.0
                print(f"  {row['name']:<22s} color={row.get('color')} bg={bg} contrast={ratio:5.2f}")
            shot = SHOTS / "light-after-1440.png"
            browser.screenshot(str(shot))
            print(f"  截图: {shot}")
            results += _browser_light_checks(light)

        passed, total = print_checks(results, "浏览器实测（深色修复" + ("·修复前基线" if expect_buggy else " + 浅色对照") + "）")
        return 0 if passed == total else 1
    except Exception as exc:  # pragma: no cover - 环境不满足/浏览器异常
        print(f"FAIL --browser：{type(exc).__name__}: {exc}")
        return 1
    finally:
        try:
            if browser is not None:
                browser.close()
        except Exception:
            pass
        try:
            if server is not None:
                server.shutdown()
                server.server_close()
        except Exception:
            pass
        shutil.rmtree(work, ignore_errors=True)


# ------------------------------------------------------------------- 入口 --
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="深色主题对比度回归")
    parser.add_argument("--browser", action="store_true", help="追加 headless Edge 实测")
    parser.add_argument("--css", default=None, help="被测 CSS 路径（默认工作区 styles.css）")
    parser.add_argument("--expect-buggy", action="store_true",
                        help="配合 --css 指向修复前样式：断言三个缺陷能被复现（反证）")
    args = parser.parse_args(argv)

    css_path = Path(args.css).resolve() if args.css else STYLES
    if not css_path.is_file():
        print(f"FAIL 找不到 CSS: {css_path}")
        return 1
    css_raw = css_path.read_text(encoding="utf-8")
    print(f"被测样式: {css_path}（{len(css_raw)} 字符）")

    if args.expect_buggy and not args.browser:
        print("FAIL --expect-buggy 必须和 --browser 一起用（它复现的是浏览器里的渲染结果）")
        return 1

    if args.expect_buggy:
        # 反证模式：样式是修复前的，静态断言本来就该失败；这里只跑浏览器复现。
        print("反证模式（--expect-buggy）：跳过静态断言，只验证修复前的三个缺陷都被浏览器实测复现")
        return browser_mode(css_path, True)

    checks = run_static_checks(css_raw)
    proofs = run_reverse_proofs(css_raw)
    static_checks = checks + proofs
    passed, total = print_checks(static_checks, "静态解析 + 对比度 + 反证")
    failed = [c for c in static_checks if not c["ok"]]
    for item in failed:
        print(f"  FAIL 详情: {item['name']} :: {item['detail']}")
    if failed:
        return 1

    if args.browser:
        return browser_mode(css_path, args.expect_buggy)

    print(f"\n全部通过：{passed}/{total}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
