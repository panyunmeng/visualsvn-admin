"""Minimal Chrome DevTools Protocol driver for hands-on UI verification.

Uses Runtime.evaluate for interactions so no Input-domain plumbing is needed.
"""
from __future__ import annotations

import json
import os
import subprocess
import time
import urllib.request
from typing import Any

import websocket

EDGE = r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"


def _free_port(start: int) -> int:
    import socket

    for candidate in range(start, start + 40):
        with socket.socket() as sock:
            try:
                sock.bind(("127.0.0.1", candidate))
            except OSError:
                continue
            return candidate
    raise RuntimeError("找不到可用的调试端口")


def _kill_stale_browsers(profile: str) -> None:
    """Kill leftover headless Edge instances that use *this exact* profile.

    Only processes whose command line references our own profile path are
    touched, so concurrent verification runs (each with its own temp profile)
    and a normal user's Edge session are never affected.  The previous
    heuristic also matched any command line containing ``cdp-``, which meant
    every newly started browser killed all the other agents' browsers.
    """
    marker = profile.replace("'", "''")
    script = (
        "Get-CimInstance Win32_Process -Filter \"Name='msedge.exe'\" | "
        "Where-Object { $_.CommandLine -like '*" + marker + "*' } | "
        "ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
    )
    try:
        subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20)
    except Exception:
        pass



CDP_PROFILE_TEMPLATE = os.environ.get(
    "VSVSN_CDP_PROFILE_TEMPLATE",
    r"C:\Users\admin\AppData\Local\Temp\vsadmin-cdp-profile-template",
)


def _seed_profile(profile: str) -> None:
    """新 profile 在本机 Edge/策略下无法首次初始化：优先从已初始化的模板复制。

    Edge 158 在此验收机上对不存在的 user-data-dir 会静默退出（headless 起不来）；
    用一个已初始化的干净 profile 作为模板即可稳定启动。模板缺失时保持原行为。
    """
    import os as _os
    import shutil as _shutil

    marker = _os.path.join(profile, "Local State")
    if _os.path.isfile(marker):
        return
    template = CDP_PROFILE_TEMPLATE
    if not template or not _os.path.isfile(_os.path.join(template, "Local State")):
        return
    try:
        _shutil.rmtree(profile, ignore_errors=True)
        _shutil.copytree(template, profile)
    except Exception:
        pass

class Browser:
    def __init__(self, port: int = 9222, profile: str = r"C:\ProgramData\VisualSVN Server\dsh\cdp-profile",
                 extra_args: list[str] | None = None):
        self.port = port
        self.profile = profile
        self.extra_args = list(extra_args or [])
        self.proc = None
        self.ws = None
        self.next_id = 0
        self.console: list[dict[str, Any]] = []

    # ------------------------------------------------------------- lifecycle --
    def start(self) -> None:
        _kill_stale_browsers(self.profile)
        _seed_profile(self.profile)
        self.port = _free_port(self.port)
        self.proc = subprocess.Popen(
            [
                EDGE,
                f"--remote-debugging-port={self.port}",
                f"--user-data-dir={self.profile}",
                "--headless=new",
                "--disable-gpu",
                "--disable-extensions",
                "--disable-dev-shm-usage",
                "--renderer-process-limit=2",
                "--js-flags=--max-old-space-size=256",
                "--no-first-run",
                "--no-default-browser-check",
                "--window-size=1440,1000",
                *self.extra_args,
                "about:blank",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        for _ in range(60):
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/json/version", timeout=1) as resp:
                    info = json.loads(resp.read())
                break
            except Exception:
                time.sleep(0.3)
        else:
            raise RuntimeError("浏览器未启动")
        targets = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{self.port}/json", timeout=2).read())
        page = next(t for t in targets if t.get("type") == "page")
        self.ws = websocket.create_connection(page["webSocketDebuggerUrl"], timeout=30)
        self._send("Page.enable")
        self._send("Runtime.enable")
        self._send("Log.enable")
        self._send("Network.enable")

    def close(self) -> None:
        try:
            if self.ws:
                self.ws.close()
        except Exception:
            pass
        if self.proc:
            pid = self.proc.pid
            try:
                subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               timeout=20)
            except Exception:
                try:
                    self.proc.kill()
                except Exception:
                    pass
            try:
                self.proc.wait(timeout=5)
            except Exception:
                pass

    # ---------------------------------------------------------------- protocol --
    def _send(self, method: str, params: dict | None = None) -> dict:
        self.next_id += 1
        msg_id = self.next_id
        self.ws.send(json.dumps({"id": msg_id, "method": method, "params": params or {}}))
        while True:
            raw = self.ws.recv()
            data = json.loads(raw)
            if data.get("id") == msg_id:
                if "error" in data:
                    raise RuntimeError(f"{method}: {data['error']}")
                return data.get("result", {})
            self._collect_event(data)

    def _collect_event(self, data: dict) -> None:
        method = data.get("method")
        params = data.get("params", {})
        if method == "Runtime.consoleAPICalled" and params.get("type") in ("error", "warning"):
            text = " ".join(str(a.get("value", a.get("description", ""))) for a in params.get("args", []))
            self.console.append({"kind": "console." + params["type"], "text": text})
        elif method == "Log.entryAdded":
            entry = params.get("entry", {})
            if entry.get("level") in ("error", "warning"):
                self.console.append({"kind": "log." + entry.get("level", ""), "text": entry.get("text", "")})
        elif method == "Runtime.exceptionThrown":
            detail = params.get("exceptionDetails", {})
            self.console.append({"kind": "exception", "text": detail.get("text", "") + " " +
                                 str(detail.get("exception", {}).get("description", ""))})

    def pump(self, seconds: float = 0.5) -> None:
        end = time.time() + seconds
        self.ws.settimeout(0.2)
        while time.time() < end:
            try:
                self._collect_event(json.loads(self.ws.recv()))
            except Exception:
                continue
        self.ws.settimeout(30)

    # ------------------------------------------------------------------- page --
    def goto(self, url: str, settle: float = 2.0) -> None:
        self._send("Page.navigate", {"url": url})
        self.pump(settle)

    def eval(self, expression: str, await_promise: bool = False) -> Any:
        result = self._send(
            "Runtime.evaluate",
            {
                "expression": expression,
                "returnByValue": True,
                "awaitPromise": await_promise,
                "userGesture": True,
            },
        )
        if result.get("exceptionDetails"):
            raise RuntimeError(result["exceptionDetails"].get("text", "eval failed"))
        return result.get("result", {}).get("value")

    def wait_for(self, selector: str, timeout: float = 12.0) -> bool:
        end = time.time() + timeout
        while time.time() < end:
            if self.eval(f"!!document.querySelector({json.dumps(selector)})"):
                return True
            self.pump(0.25)
        return False

    def text(self, selector: str) -> str:
        return self.eval(f"(document.querySelector({json.dumps(selector)})||{{}}).textContent||''") or ""

    def click(self, selector: str) -> bool:
        ok = self.eval(
            "(function(){var el=document.querySelector(%s);if(!el)return false;el.click();return true;})()"
            % json.dumps(selector)
        )
        self.pump(0.4)
        return bool(ok)

    def fill(self, selector: str, value: str) -> bool:
        return bool(
            self.eval(
                """(function(){
                    var el=document.querySelector(%s);
                    if(!el)return false;
                    var proto=el.tagName==='TEXTAREA'?window.HTMLTextAreaElement.prototype:window.HTMLInputElement.prototype;
                    var setter=Object.getOwnPropertyDescriptor(proto,'value').set;
                    setter.call(el,%s);
                    el.dispatchEvent(new Event('input',{bubbles:true}));
                    el.dispatchEvent(new Event('change',{bubbles:true}));
                    return true;
                })()""" % (json.dumps(selector), json.dumps(value))
            )
        )

    def screenshot(self, path: str) -> None:
        result = self._send("Page.captureScreenshot", {"format": "png"})
        import base64

        with open(path, "wb") as fh:
            fh.write(base64.b64decode(result["data"]))

    def hash(self) -> str:
        return self.eval("location.hash") or ""

    def errors(self) -> list[dict]:
        return list(self.console)

    def clear_errors(self) -> None:
        self.console.clear()
