"""路径规范化与边界判断的测试。

这些是「换个写法就能绕过」的重灾区:`..`、`~`、环境变量、大小写、尾随点、
PowerShell provider。规则层能不能站住,取决于这里。
"""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from agent.core import PROJECT_DIR, ROOT
from agent.hostguard import paths


def test_resolve_relative_is_under_cwd():
    got = paths.resolve("build/out.txt", ROOT)
    assert got == (ROOT / "build" / "out.txt").resolve()


def test_resolve_dotdot_can_leave_workspace():
    got = paths.resolve("../outside.txt", ROOT)
    assert got == (ROOT.parent / "outside.txt").resolve()
    assert paths.outside_allowed(got, (ROOT,))


def test_resolve_unknown_variable_returns_none():
    assert paths.resolve("$NOT_A_REAL_VARIABLE_123/x", ROOT) is None
    assert paths.resolve("%NOT_A_REAL_VARIABLE_123%/x", ROOT) is None


def test_resolve_known_variable():
    got = paths.resolve("%TEMP%", ROOT)
    temp = os.environ.get("TEMP") or os.environ.get("TMP")
    assert temp and got == Path(temp).resolve()


def test_provider_detection():
    assert paths.provider("HKLM:\\Software\\X") == "HKLM"
    assert paths.provider("Registry::HKEY_LOCAL_MACHINE\\X") == "HKLM"
    assert paths.provider("C:\\Windows") is None
    assert paths.provider("C:/Windows") is None


def test_provider_token_is_not_resolved():
    assert paths.resolve("HKLM:\\Software", ROOT) is None


def test_workspace_write_is_allowed():
    ok, why = paths.protected_write(ROOT / "report.txt")
    assert not ok, why


def test_agent_source_write_is_protected():
    ok, why = paths.protected_write(PROJECT_DIR / "agent" / "core.py")
    assert ok and "程序" in why


def test_agent_env_write_is_protected():
    ok, _ = paths.protected_write(PROJECT_DIR / ".env")
    assert ok


def test_git_internals_are_protected():
    ok, _ = paths.protected_write(ROOT / ".git" / "hooks" / "pre-commit")
    assert ok


def test_state_dir_is_protected():
    from agent.core import STATE_DIR
    ok, _ = paths.protected_write(STATE_DIR / "pylibs" / "x.py")
    assert ok


def test_credential_paths():
    home = Path.home()
    assert paths.credential_path(home / ".ssh" / "id_rsa")
    assert paths.credential_path(home / ".aws" / "credentials")
    assert paths.credential_path(home / "x" / "server.pem")
    assert not paths.credential_path(ROOT / "README.md")


def test_sensitive_env_file():
    assert paths.sensitive_read(ROOT / ".env")
    assert paths.sensitive_read(ROOT / ".env.local")
    assert not paths.sensitive_read(ROOT / "notes.txt")


@pytest.mark.skipif(os.name != "nt", reason="Windows 专属写法")
def test_system_dir_write_is_protected():
    root = os.environ.get("SystemRoot")
    assert root
    ok, _ = paths.protected_write(Path(root) / "System32" / "drivers" / "etc" / "hosts")
    assert ok


@pytest.mark.skipif(os.name != "nt", reason="Windows 专属写法")
def test_suspicious_spelling():
    assert paths.suspicious_spelling("foo.")
    assert paths.suspicious_spelling("foo ")
    assert paths.suspicious_spelling("file.txt:stream")
    assert not paths.suspicious_spelling("C:\\normal\\file.txt")


def test_under_does_not_match_sibling_prefix():
    assert paths.under(ROOT / "a" / "b", ROOT / "a")
    assert not paths.under(ROOT / "ab", ROOT / "a")
