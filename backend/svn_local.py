"""Locale-safe spawning of the bundled Subversion command-line tools.

Why this module exists
----------------------
The VisualSVN 4.1.3 Subversion/APR build derives its "native" character set
from the *inherited console output code page* (``GetConsoleOutputCP``), not from
``GetACP()``:

* Console output code page == system ANSI code page (936 on zh-CN Windows):
  the CRT hands the child CP936 argv bytes and svnlook converts them back with
  that same code page, so a Unicode repository path such as
  ``D:\\SVNRepo\\26218_..._SampleRailSaw1810EA`` works.
* Console output code page == 65001 (``chcp 65001``, Windows Terminal with
  UTF-8, or a launcher that sets ``[Console]::OutputEncoding`` to UTF-8 - which
  is what ``tools/run-on-vm.ps1`` does): the CRT still hands the child CP936
  bytes, but svnlook trusts 65001, reinterprets them as UTF-8, and every
  non-ASCII path fails with ``E720003: Can't open file ...``. Output is folded
  to ``?`` for the same reason.

Spawning the tool with ``CREATE_NO_WINDOW`` detaches it from the console, so it
falls back to the system ANSI code page for argv and output and behaves the
same no matter what console the parent process happens to own. Measured on
DESKTOP-TEST01 (VisualSVN 4.1.3, zh-CN): toggling only
``GetConsoleOutputCP`` between 936 and 65001 flips the same
``svnlook youngest <chinese repo>`` call between exit 0 (``17``) and E720003.

Environment was ruled out: ``env={}`` reproduces the full-environment result
bit for bit (fail on 65001, success on 936), so no environment scrubbing is
needed; cwd is not a factor either (only the console code page is).
"""
from __future__ import annotations

import logging
import os
import subprocess

LOGGER = logging.getLogger("vsadmin.svn_local")

# Windows-only process creation flag. ``subprocess.CREATE_NO_WINDOW`` exists on
# Python >= 3.7, but keeping the literal makes this module importable anywhere.
CREATE_NO_WINDOW = 0x08000000


def creationflags() -> int:
    """Detach a child process from the parent console (Windows only)."""
    if os.name != "nt":
        return 0
    return getattr(subprocess, "CREATE_NO_WINDOW", CREATE_NO_WINDOW)


def decode_output(data: bytes) -> str:
    """svnlook writes the console/native code page; accept UTF-8 and GBK family."""
    for encoding in ("utf-8", "gb18030"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", "replace")


def find_repo_arg(args: list[str]) -> tuple[int, str] | None:
    """Return ``(index, path)`` of the local repository argument, if any.

    Recognised by shape (a directory containing the FSFS ``format`` file)
    instead of by position, because the repository argument sits at a
    different index for ``youngest``, ``info``, ``changed``, ``cat`` and
    ``filesize``.
    """
    for index, arg in enumerate(args):
        if not isinstance(arg, str) or not arg:
            continue
        try:
            if os.path.isfile(os.path.join(arg, "format")):
                return index, arg
        except (OSError, ValueError):
            continue
    return None


def _retry_from_repo_cwd(exe: str, args: list[str],
                         failed: subprocess.CompletedProcess, timeout: int,
                         flags: int) -> subprocess.CompletedProcess | None:
    """Fallback: pass an ASCII ``.`` and put the repository in cwd.

    CreateProcessW carries lpCurrentDirectory as UTF-16, so the console code
    page no longer sits between the Unicode repository name and the child.
    Only attempted for a non-ASCII repository path after a failed call; the
    reason is logged so an operator can see the fallback happened.
    """
    found = find_repo_arg(args)
    if not found:
        return None
    index, repo = found
    if repo in (".", "..") or repo.isascii():
        return None
    retry = list(args)
    retry[index] = "."
    try:
        result = subprocess.run([exe] + retry, capture_output=True, timeout=timeout,
                                cwd=repo, creationflags=flags)
    except OSError:
        return None
    if result.returncode != 0:
        return None
    LOGGER.warning("svnlook fallback to cwd mode succeeded: repo=%r reason=%s",
                   repo, decode_output(failed.stderr or b"")[:200])
    return result


def run_svnlook(exe: str, args: list[str],
                timeout: int = 120) -> subprocess.CompletedProcess:
    """Run svnlook with console-independent Unicode argv (raw bytes out)."""
    command = [exe] + [str(arg) for arg in args]
    flags = creationflags()
    result = subprocess.run(command, capture_output=True, timeout=timeout,
                            creationflags=flags)
    if result.returncode == 0:
        return result
    fallback = _retry_from_repo_cwd(exe, command[1:], result, timeout, flags)
    return fallback or result
