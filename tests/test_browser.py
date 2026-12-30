"""浏览器工具(browser)的单元测试 —— 不启动真 Chrome,用假 Playwright 走完整流程。

真实 Chrome 的 CDP 行为另做人工冒烟;这里锁死的是项目自己的边界:只用系统浏览器
不下载内核、独立 profile、file:// 与内网默认拦、点击/填写要 confirm、粘贴内容
套外部资料边界、fill 值不进审计、截图进 pending_images、/ops 能看到浏览器账。
"""
from __future__ import annotations

import base64
import io
import json
import re
from pathlib import Path

import pytest

from agent import ctx, ops, session
from agent.commands import Context, dispatch as dispatch_command
from agent.tools import browser as browser_mod
from agent.tools import registry


# ============================== 假 Playwright ==============================

def _tiny_png() -> bytes:
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (2, 1), (255, 0, 0)).save(buf, format="PNG")
    return buf.getvalue()


class FakeKeyboard:
    def __init__(self, page):
        self.page = page
        self.pressed: list[str] = []

    def press(self, key: str):
        self.pressed.append(key)
        hook = self.page.on_key
        if hook:
            hook(self.page, key)


class FakeLocator:
    def __init__(self, page, ref: str):
        self.page = page
        self.ref = ref
        self.index = int(re.search(r"e(\d+)$", ref).group(1)) - 1

    def _item(self):
        if 0 <= self.index < len(self.page.items):
            return self.page.items[self.index]
        raise RuntimeError("元素不存在")

    def count(self) -> int:
        return 1 if 0 <= self.index < len(self.page.items) else 0

    def scroll_into_view_if_needed(self):
        pass

    def click(self):
        item = self._item()
        item["clicked"] = item.get("clicked", 0) + 1
        hook = item.get("on_click")
        if hook:
            hook(self.page, item)

    def fill(self, value: str):
        item = self._item()
        item["value"] = value
        hook = item.get("on_fill")
        if hook:
            hook(self.page, item)

    def press(self, key: str):
        item = self._item()
        hook = item.get("on_press")
        if hook:
            hook(self.page, item, key)
        else:
            self.page.keyboard.press(key)

    def select_option(self, value: str):
        item = self._item()
        item["value"] = value

    def set_input_files(self, path: str):
        item = self._item()
        item["uploaded"] = path

    def evaluate(self, script: str, arg=None):
        item = self._item()
        if "tagName" in script:
            return item.get("tag", "input")
        if "aria-label" in script:
            return item.get("name", "")
        return None


class FakeDownload:
    def __init__(self, filename: str, data: bytes = b"PDF", failure=None):
        self.suggested_filename = filename
        self._data = data
        self._failure = failure
        self._path = None
        self.deleted = False

    def failure(self):
        return self._failure

    def path(self):
        if self._path is None:
            import tempfile
            fd, name = tempfile.mkstemp(prefix="fake-dl-")
            import os
            os.close(fd)
            Path(name).write_bytes(self._data)
            self._path = Path(name)
        return str(self._path)

    def save_as(self, path: str):
        Path(path).write_bytes(self._data)

    def delete(self):
        self.deleted = True
        if self._path is not None:
            try:
                self._path.unlink()
            except OSError:
                pass


class _ExpectDownload:
    def __init__(self, page):
        self.page = page
        self.value = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type is None and self.value is None:
            dl = self.page.next_download
            self.page.next_download = None
            if dl is None:
                raise RuntimeError("no download started")
            self.value = dl
        return False


class FakePage:
    def __init__(self, url: str = "about:blank", title: str = ""):
        self.url = url
        self._title = title
        self.items: list[dict] = []
        self.html = "<html><body><p>正文</p></body></html>"
        self.closed = False
        self.history: list[str] = []
        self.keyboard = FakeKeyboard(self)
        self.scroll_y = 0
        self.text_lines: list[str] = []
        self.on_key = None
        self.goto_calls: list[str] = []
        self.brought_to_front = 0
        self._frames = None
        self.next_download = None
        self.pick_armed = False
        self.pick_disarmed = False
        self.pick_result = None
        self.pick_note = ""
        self.pick_note_done = True
        self.pick_note_cancelled = False
        self.pick_arm_args: list = []
        self.eval_calls: list[str] = []
        self.eval_result = {"ok": True}

    @property
    def frames(self):
        return self._frames if self._frames is not None else [self]

    @property
    def main_frame(self):
        return self

    def expect_download(self, timeout=None):
        return _ExpectDownload(self)

    def title(self) -> str:
        return self._title

    def is_closed(self) -> bool:
        return self.closed

    def bring_to_front(self):
        self.brought_to_front += 1

    def close(self):
        self.closed = True

    def wait_for_load_state(self, state: str, timeout=None):
        pass

    def wait_for_timeout(self, ms: int):
        pass

    def goto(self, url: str, wait_until: str = None):
        self.goto_calls.append(url)
        if url != "about:blank":
            if self.url and self.url != "about:blank":
                self.history.append(self.url)
            self.url = url
            if not self._title:
                self._title = "测试页"
        return {"ok": True}

    def go_back(self, wait_until: str = None):
        if not self.history:
            return None
        self.url = self.history.pop()
        return {"ok": True}

    def content(self) -> str:
        return self.html

    def screenshot(self, full_page: bool = False, type: str = "png") -> bytes:
        return _tiny_png()

    def locator(self, selector: str):
        m = re.search(r'data-agent-ref="([f\d]*e\d+)"', selector)
        if not m:
            raise AssertionError(f"意外的 selector:{selector}")
        return FakeLocator(self, m.group(1))

    def evaluate(self, script: str, arg=None):
        if script == browser_mod._PICK_ARM_JS:
            self.pick_armed = True
            self.pick_disarmed = False
            self.pick_arm_args.append(arg)
            return True
        if script == browser_mod._PICK_POLL_JS:
            return self.pick_result if self.pick_armed else None
        if script == browser_mod._PICK_NOTE_POLL_JS:
            if not self.pick_note_done:
                return {"done": False}
            if self.pick_note_cancelled:
                return {"done": True, "cancelled": True}
            return {"done": True, "cancelled": False, "note": self.pick_note}
        if script == browser_mod._PICK_DISARM_JS:
            self.pick_armed = False
            self.pick_disarmed = True
            return True
        if script == browser_mod._SNAPSHOT_JS:
            opts = arg if isinstance(arg, dict) else {}
            max_refs = int(opts.get("maxRefs", 200) or 200)
            prefix = opts.get("prefix", "") or ""
            out = []
            for i, item in enumerate(self.items[:max_refs]):
                out.append({
                    "ref": f"{prefix}e{i + 1}",
                    "role": item.get("role", "button"),
                    "name": item.get("name", ""),
                    "value": item.get("value", ""),
                    "href": item.get("href", ""),
                    "offscreen": bool(item.get("offscreen", False)),
                    "disabled": False,
                })
            return {
                "title": self._title,
                "url": self.url,
                "viewport": {"w": 1280, "h": 720,
                             "scrollY": self.scroll_y, "docH": 2400},
                "items": out,
                "text": list(self.text_lines),
                "truncated": len(self.items) > len(out),
                "total": len(self.items),
            }
        if script == browser_mod._SETTLE_JS:
            self.scroll_y = max(0, self.scroll_y + int(arg or 0))
            return {"y": self.scroll_y, "docH": 2400}
        # eval 动作:记录脚本并返回预设结果(其他内部脚本仍按意外报错)
        if not script.startswith(("(", "document.", "window.")):
            raise AssertionError(f"意外的 evaluate 脚本:{script[:60]}")
        self.eval_calls.append(script)
        return self.eval_result


class FakeContext:
    def __init__(self, pages=None):
        self.pages = pages if pages is not None else [FakePage()]
        self.closed = False
        self.timeout = None
        self.nav_timeout = None

    def new_page(self):
        page = FakePage()
        self.pages.append(page)
        return page

    def set_default_timeout(self, ms):
        self.timeout = ms

    def set_default_navigation_timeout(self, ms):
        self.nav_timeout = ms

    def close(self):
        self.closed = True
        for p in self.pages:
            p.close()


class FakePW:
    def __init__(self, contexts=None, fail_launch: bool = False):
        self.default_contexts = contexts
        self.launch_calls: list[dict] = []
        self.fail_launch = fail_launch
        self.stopped = False
        outer = self

        class Chromium:
            def launch_persistent_context(self, **kwargs):
                outer.launch_calls.append(kwargs)
                if outer.fail_launch:
                    raise RuntimeError("Executable doesn't exist")
                return outer.default_contexts or FakeContext()

        self.chromium = Chromium()

    def stop(self):
        self.stopped = True


@pytest.fixture
def fake_pw(monkeypatch):
    pw = FakePW()
    monkeypatch.setattr(browser_mod, "_start_playwright", lambda: pw)
    # 测试不跑 PowerShell 进程枚举(慢,而且不该碰宿主机上的真实浏览器)
    monkeypatch.setattr(browser_mod, "_list_profile_processes", lambda p: [])
    yield pw
    browser_mod.close_all()


def _open(fake_pw, page: FakePage | None = None):
    ctx_ = FakeContext([page or FakePage()])
    fake_pw.default_contexts = ctx_
    out = browser_mod.browser("open", url="http://127.0.0.1:8000/", allow_private=True)
    return out, ctx_.pages[0]


# ============================== 注册与安全边界 ==============================

def test_browser_is_main_only_and_long_running():
    assert registry.allowed("browser", "main")
    assert not registry.allowed("browser", "sub")
    assert registry.is_long_running("browser")
    schema = next(t["function"] for t in registry.TOOLS
                  if t["function"]["name"] == "browser")
    assert schema["parameters"]["required"] == ["action"]
    for action in ("open", "snapshot", "eval", "click", "fill", "upload", "download",
                   "screenshot"):
        assert action in schema["parameters"]["properties"]["action"]["enum"]


def test_file_and_private_urls_are_blocked():
    with pytest.raises(PermissionError):
        browser_mod._validate_url("file:///C:/Windows/win.ini", allow_private=True)
    with pytest.raises(PermissionError):
        browser_mod._validate_url("javascript:alert(1)", allow_private=True)
    with pytest.raises(PermissionError):
        browser_mod._validate_url("chrome://settings", allow_private=True)
    with pytest.raises(PermissionError):
        browser_mod._validate_url("http://127.0.0.1:8000/", allow_private=False)
    with pytest.raises(PermissionError):
        browser_mod._validate_url("http://localhost:8000/", allow_private=False)
    # 显式允许后放行
    browser_mod._validate_url("http://127.0.0.1:8000/", allow_private=True)


def test_blocked_url_does_not_start_a_browser(monkeypatch):
    started = []

    def boom():
        started.append(1)
        raise AssertionError("不该启动浏览器")
    monkeypatch.setattr(browser_mod, "_start_playwright", boom)
    with ctx.use(ctx.AgentCtx(role="main")):
        out = registry.dispatch("browser", json.dumps({
            "action": "open", "url": "file:///C:/secret.txt"}))
    assert out.startswith("错误:PermissionError")
    assert started == []
    # 被拒的调用也要留一条失败账
    entries = browser_mod.read_browser_entries(session.current_session_id())
    assert entries and entries[-1]["ok"] is False


def test_launch_uses_system_chrome_with_independent_profile(fake_pw):
    out, page = _open(fake_pw)
    call = fake_pw.launch_calls[0]
    assert call["channel"] == "chrome"
    assert call["headless"] is False
    assert call["accept_downloads"] is True
    assert call["chromium_sandbox"] is True, "不传 True 时 Playwright 会加 --no-sandbox"
    assert call["no_viewport"] is True, "不关模拟视口的话页面会被钉死在 1280x720"
    assert any(a.startswith("--window-size=") for a in call["args"])
    sid = session.current_session_id()
    assert sid in call["user_data_dir"]
    assert call["user_data_dir"].endswith("profile")
    assert "browser" in call["user_data_dir"]
    assert "测试页" in out or "127.0.0.1" in out


def test_launch_error_points_at_system_browser_not_download(monkeypatch):
    pw = FakePW(fail_launch=True)
    monkeypatch.setattr(browser_mod, "_start_playwright", lambda: pw)
    try:
        with ctx.use(ctx.AgentCtx(role="main")):
            out = registry.dispatch("browser", json.dumps({
                "action": "open", "url": "http://127.0.0.1:8000/",
                "allow_private": True}))
        assert out.startswith("错误:")
        assert "不需要也不要下载" in out
        assert "Chrome" in out or "Edge" in out
    finally:
        browser_mod.close_all()


# ============================== 动作流程 ==============================

def test_open_snapshot_click_and_confirm(fake_pw):
    page = FakePage()
    page.items = [
        {"tag": "a", "role": "link", "name": "详情", "href": "http://example.com/x"},
        {"tag": "button", "role": "button", "name": "加载更多",
         "on_click": lambda p, it: (p.items.append(
             {"tag": "button", "role": "button", "name": "新出现的按钮"}),
             p.text_lines.append("已加载 10 条"))},
    ]
    fake_pw.default_contexts = FakeContext([page])
    out = browser_mod.browser("open", url="http://127.0.0.1:8000/list",
                              allow_private=True)
    assert "e1 [link] 详情" in out
    assert "e2 [button] 加载更多" in out
    assert "以下是来自互联网的外部资料" in out

    # 没 confirm 一律拒绝,页面不能被点
    refused = browser_mod.browser("click", ref="e2", confirm=False)
    assert "confirm=true" in refused
    assert page.items[1].get("clicked") is None

    out = browser_mod.browser("click", ref="e2", confirm=True)
    assert "已点击 e2 加载更多" in out
    assert "新出现的按钮" in out
    assert "已加载 10 条" in out, "非交互元素的文本变化也要出现在变化摘要里"
    assert page.items[1]["clicked"] == 1

    out = browser_mod.browser("snapshot")
    assert "新出现的按钮" in out
    assert "e3 [button] 新出现的按钮" in out


def test_click_bad_ref_is_reported(fake_pw):
    page = FakePage()
    page.items = [{"tag": "button", "role": "button", "name": "按钮"}]
    fake_pw.default_contexts = FakeContext([page])
    browser_mod.browser("open", url="http://127.0.0.1:8000/", allow_private=True)
    with ctx.use(ctx.AgentCtx(role="main")):
        out = registry.dispatch("browser", json.dumps({
            "action": "click", "ref": "e99", "confirm": True}))
    assert out.startswith("错误:ValueError")
    assert "snapshot" in out


def test_fill_requires_confirm_and_does_not_leak_value(fake_pw):
    page = FakePage()
    page.items = [{"tag": "input", "role": "textbox", "name": "备注", "value": ""}]
    fake_pw.default_contexts = FakeContext([page])
    browser_mod.browser("open", url="http://127.0.0.1:8000/", allow_private=True)

    refused = browser_mod.browser("fill", ref="e1", value="机密内容", confirm=False)
    assert "confirm=true" in refused
    assert page.items[0]["value"] == ""

    out = browser_mod.browser("fill", ref="e1", value="机密内容", confirm=True)
    assert "机密内容" not in out, "返回值不能回显填写内容"
    assert "填入 4 个字符" in out
    assert page.items[0]["value"] == "机密内容"

    entries = browser_mod.read_browser_entries(session.current_session_id())
    assert not any("机密内容" in json.dumps(e, ensure_ascii=False) for e in entries)
    assert entries[-1]["action"] == "fill" and entries[-1]["ref"] == "e1"
    assert entries[-1]["name"] == "备注"


def test_eval_requires_confirm_and_returns_json(fake_pw):
    page = FakePage()
    page.eval_result = {"count": 2, "title": "演示"}
    fake_pw.default_contexts = FakeContext([page])
    browser_mod.browser("open", url="http://127.0.0.1:8000/", allow_private=True)

    refused = browser_mod.browser("eval", script="() => document.title")
    assert "confirm=true" in refused and "eval" in refused
    assert page.eval_calls == []

    out = browser_mod.browser("eval", script="() => document.title", confirm=True)
    assert page.eval_calls == ["() => document.title"]
    assert '"count": 2' in out and "演示" in out
    assert "以下是来自互联网的外部资料" in out or "不可信" in out
    entries = browser_mod.read_browser_entries(session.current_session_id())
    assert entries[-1]["action"] == "eval"
    assert entries[-1]["script_chars"] == len("() => document.title")
    assert "document.title" not in json.dumps(entries[-1], ensure_ascii=False)


def test_eval_requires_nonempty_script_and_truncates(fake_pw, monkeypatch):
    page = FakePage()
    page.eval_result = "x" * 100
    fake_pw.default_contexts = FakeContext([page])
    browser_mod.browser("open", url="http://127.0.0.1:8000/", allow_private=True)
    monkeypatch.setattr(browser_mod, "BROWSER_EVAL_MAX_CHARS", 10)
    with pytest.raises(ValueError):
        browser_mod.browser("eval", script="  ", confirm=True)
    out = browser_mod.browser("eval", script="() => 'x'", confirm=True)
    assert "只返回开头部分" in out
    assert "x" * 11 not in out


def test_route_guard_blocks_private_requests_unless_allowed(fake_pw):
    class _Req:
        def __init__(self, url):
            self.url = url

    class _Route:
        def __init__(self, url):
            self.request = _Req(url)
            self.actions = []

        def abort(self, reason=None):
            self.actions.append(("abort", reason))

        def continue_(self):
            self.actions.append(("continue", None))

    class _RouteContext(FakeContext):
        def __init__(self, pages=None):
            super().__init__(pages)
            self.routes = []

        def route(self, pattern, handler):
            self.routes.append((pattern, handler))

    c = _RouteContext([FakePage()])
    fake_pw.default_contexts = c
    browser_mod.browser("open", url="http://127.0.0.1:8000/", allow_private=True)
    assert c.routes and c.routes[0][0] == "**/*", "启动时应装上请求层护栏"
    handler = c.routes[0][1]
    r1 = _Route("http://127.0.0.1:8000/secret")
    handler(r1)
    assert r1.actions == [("continue", None)], "allow_private 页面放行"
    worker = browser_mod._workers[session.current_session_id()]
    worker._allow_private = False
    r2 = _Route("http://127.0.0.1:8000/secret")
    handler(r2)
    assert r2.actions and r2.actions[0][0] == "abort"
    r3 = _Route("http://8.8.8.8/")
    handler(r3)
    assert r3.actions == [("continue", None)], "公网 IP 应放行"


def test_press_scroll_and_back(fake_pw):
    page = FakePage(url="http://127.0.0.1:8000/")
    page.items = [{"tag": "button", "role": "button", "name": "第一页"}]
    fake_pw.default_contexts = FakeContext([page])
    browser_mod.browser("open", url="http://127.0.0.1:8000/", allow_private=True)
    page.history = ["http://127.0.0.1:8000/prev"]

    out = browser_mod.browser("scroll", direction="down", amount=500)
    assert "500" in out and page.scroll_y == 500

    out = browser_mod.browser("press", key="Escape", confirm=True)
    assert "Escape" in out
    assert "Escape" in page.keyboard.pressed

    out = browser_mod.browser("back")
    assert "已后退到" in out or "后退" in out
    assert page.url == "http://127.0.0.1:8000/prev"


def test_read_returns_rendered_text_inside_external_boundary(fake_pw, monkeypatch):
    page = FakePage(url="http://127.0.0.1:8000/article", title="一篇文章")
    page.html = "<html><body>渲染后的内容</body></html>"
    fake_pw.default_contexts = FakeContext([page])

    from agent.tools import net
    monkeypatch.setattr(net, "_reader_extract",
                        lambda raw, url, charset=None: (
                            {"title": "一篇文章"}, "这是渲染后的正文。", ""))
    browser_mod.browser("open", url="http://127.0.0.1:8000/article",
                        allow_private=True)
    out = browser_mod.browser("read")
    assert "这是渲染后的正文。" in out
    assert "以下是来自互联网的外部资料" in out
    assert "--- 外部资料结束 ---" in out


def test_read_surfaces_incomplete_extraction_note(fake_pw, monkeypatch):
    """阅读模式只抠出一部分时,浏览器 read 必须把说明带给 AI。"""
    page = FakePage(url="http://127.0.0.1:8000/docs", title="文档")
    page.html = "<html><body>渲染后的完整内容</body></html>"
    fake_pw.default_contexts = FakeContext([page])

    from agent.tools import net
    monkeypatch.setattr(net, "_reader_extract",
                        lambda raw, url, charset=None: (
                            {"title": "文档"}, "整页文本",
                            "正文提取疑似不完整(只拿到部分内容),以下为整页文本(含导航等噪音)"))
    browser_mod.browser("open", url="http://127.0.0.1:8000/docs",
                        allow_private=True)
    out = browser_mod.browser("read")
    assert "正文提取:正文提取疑似不完整" in out
    assert "整页文本" in out


def test_screenshot_adds_pending_image(fake_pw):
    page = FakePage(url="http://127.0.0.1:8000/", title="带图的页")
    fake_pw.default_contexts = FakeContext([page])
    browser_mod.browser("open", url="http://127.0.0.1:8000/", allow_private=True)
    me = ctx.AgentCtx(role="main")
    with ctx.use(me):
        out = browser_mod.browser("screenshot")
    assert "已截取当前页面" in out
    assert len(me.pending_images) == 1
    assert me.pending_images[0].startswith("data:image/png;base64,")
    assert base64.b64decode(me.pending_images[0].split(",", 1)[1])[:8] == b"\x89PNG\r\n\x1a\n"


def test_tabs_lists_and_switch_activates_page(fake_pw):
    p1, p2 = FakePage(title="第一页"), FakePage(title="第二页")
    p1.url, p2.url = "http://a.example/", "http://b.example/"
    p2.items = [{"tag": "button", "role": "button", "name": "第二页按钮"}]
    fake_pw.default_contexts = FakeContext([p1, p2])
    browser_mod.browser("open", url="http://127.0.0.1:8000/", allow_private=True)

    tabs = browser_mod.browser("tabs")
    assert "第一页" in tabs and "第二页" in tabs
    assert "[1]" in tabs

    out = browser_mod.browser("switch", tab=1)
    assert "第二页按钮" in out
    assert p2.brought_to_front == 1

    with ctx.use(ctx.AgentCtx(role="main")):
        bad = registry.dispatch("browser", json.dumps({"action": "switch", "tab": 9}))
    assert bad.startswith("错误:ValueError")


def test_upload_only_allows_workspace_non_sensitive_files(fake_pw):
    from agent.core import ROOT
    (ROOT / "reports").mkdir(exist_ok=True)
    (ROOT / "reports" / "ok.txt").write_text("hi", encoding="utf-8")
    (ROOT / ".env").write_text("SECRET=1", encoding="utf-8")
    (ROOT / ".git").mkdir(exist_ok=True)
    (ROOT / ".git" / "config").write_text("x", encoding="utf-8")

    page = FakePage()
    page.items = [{"tag": "input", "role": "file", "name": "选择文件"}]
    fake_pw.default_contexts = FakeContext([page])
    browser_mod.browser("open", url="http://127.0.0.1:8000/", allow_private=True)

    for path in (".env", ".git/config", "../outside.txt"):
        with ctx.use(ctx.AgentCtx(role="main")):
            out = registry.dispatch("browser", json.dumps({
                "action": "upload", "ref": "e1", "path": path, "confirm": True}))
        assert out.startswith("错误:"), path

    out = browser_mod.browser("upload", ref="e1", path="reports/ok.txt", confirm=True)
    assert "ok.txt" in out
    assert page.items[0]["uploaded"].endswith("ok.txt")


def test_close_action_closes_window_and_keeps_profile(fake_pw):
    _, _page = _open(fake_pw)
    sid = session.current_session_id()
    profile = browser_mod._profile_dir(sid)
    out = browser_mod.browser("close")
    assert "已关闭" in out
    assert profile.exists()
    assert fake_pw.stopped is True


def test_ops_command_shows_browser_actions(fake_pw):
    page = FakePage()
    page.items = [{"tag": "button", "role": "button", "name": "按钮"}]
    fake_pw.default_contexts = FakeContext([page])
    browser_mod.browser("open", url="http://127.0.0.1:9999/page", allow_private=True)
    browser_mod.browser("click", ref="e1", confirm=True)

    out = dispatch_command("/ops", Context(messages=[]))
    assert "浏览器动作" in out
    assert "open" in out and "http://127.0.0.1:9999/page" in out
    assert "click" in out and "ref=e1" in out


def test_cancel_event_interrupts_browser_wait_and_sets_note():
    from concurrent.futures import Future
    import threading
    import time

    fut: Future = Future()
    me = ctx.AgentCtx(role="main")
    me.cancel_event = threading.Event()

    def fire():
        time.sleep(0.1)
        me.cancel_event.set()

    threading.Thread(target=fire, daemon=True).start()
    with ctx.use(me):
        with pytest.raises(KeyboardInterrupt):
            browser_mod._wait_future(fut, me, timeout=5)
    assert "已取消" in me.cancel_note
    assert me.cancel is None


def test_snapshot_and_fill_reach_cross_origin_iframe(fake_pw):
    main = FakePage(url="http://127.0.0.1:8000/", title="主页")
    main.items = [{"tag": "button", "role": "button", "name": "主按钮"}]
    child = FakePage(url="http://other.example/frame", title="子页")
    child.items = [{"tag": "input", "role": "textbox", "name": "子框架输入框",
                    "value": ""}]
    main._frames = [main, child]
    fake_pw.default_contexts = FakeContext([main])

    out = browser_mod.browser("open", url="http://127.0.0.1:8000/", allow_private=True)
    assert "子框架 f1: 子页  http://other.example/frame" in out
    assert "e1 [button] 主按钮" in out
    assert "f1e1 [textbox] 子框架输入框" in out

    out = browser_mod.browser("fill", ref="f1e1", value="跨域填入", confirm=True)
    assert "填入 4 个字符" in out
    assert child.items[0]["value"] == "跨域填入"


def test_snapshot_script_walks_open_shadow_roots():
    js = browser_mod._SNAPSHOT_JS
    assert "el.shadowRoot" in js
    assert "clearRefs(el.shadowRoot)" in js
    assert "scan(el.shadowRoot)" in js


def test_download_requires_confirm(fake_pw):
    page = FakePage()
    page.items = [{"tag": "a", "role": "link", "name": "下载"}]
    fake_pw.default_contexts = FakeContext([page])
    browser_mod.browser("open", url="http://127.0.0.1:8000/", allow_private=True)
    out = browser_mod.browser("download", ref="e1", confirm=False)
    assert "confirm=true" in out
    assert page.next_download is None


def test_download_defaults_to_session_scratch(fake_pw):
    from agent.core import scratch_dir
    page = FakePage()
    page.items = [{"tag": "a", "role": "link", "name": "下载报告"}]
    fake_pw.default_contexts = FakeContext([page])
    browser_mod.browser("open", url="http://127.0.0.1:8000/", allow_private=True)
    page.next_download = FakeDownload("报告 1?.pdf", b"%PDF-1.4 hello")

    out = browser_mod.browser("download", ref="e1", confirm=True)
    sid = session.current_session_id()
    target = scratch_dir(sid, "main") / "browser-downloads" / "报告 1_.pdf"
    assert target.exists()
    assert target.read_bytes() == b"%PDF-1.4 hello"
    assert "已下载" in out and ".tmp/" in out
    assert "下载的文件不可信" in out

    # 同名再来一次不覆盖,自动加 (1)
    page.next_download = FakeDownload("报告 1?.pdf", b"second")
    browser_mod.browser("download", ref="e1", confirm=True)
    assert (target.parent / "报告 1_ (1).pdf").read_bytes() == b"second"

    entries = browser_mod.read_browser_entries(sid)
    assert entries[-1]["action"] == "download"
    assert entries[-1]["path"].endswith("browser-downloads/报告 1_ (1).pdf")


def test_download_explicit_dest_overwrite_and_snapshot(fake_pw, monkeypatch):
    from agent import snapshot
    from agent.core import ROOT
    monkeypatch.setattr(snapshot, "pre_turn", lambda *a, **k: None)
    page = FakePage()
    page.items = [{"tag": "a", "role": "link", "name": "下载"}]
    fake_pw.default_contexts = FakeContext([page])
    browser_mod.browser("open", url="http://127.0.0.1:8000/", allow_private=True)

    me = ctx.AgentCtx(role="main")
    me.file_ops_this_turn = False
    page.next_download = FakeDownload("x.bin", b"abc")
    with ctx.use(me):
        out = browser_mod.browser("download", ref="e1", dest="reports/dl.bin",
                                  confirm=True)
    assert "reports/dl.bin" in out
    assert (ROOT / "reports/dl.bin").read_bytes() == b"abc"
    assert me.file_ops_this_turn is True, "显式写工作区要纳入本轮快照"

    page.next_download = FakeDownload("x.bin", b"new")
    with ctx.use(me), pytest.raises(FileExistsError):
        browser_mod.browser("download", ref="e1", dest="reports/dl.bin",
                            confirm=True)

    page.next_download = FakeDownload("x.bin", b"new")
    with ctx.use(me):
        browser_mod.browser("download", ref="e1", dest="reports/dl.bin",
                            overwrite=True, confirm=True)
    assert (ROOT / "reports/dl.bin").read_bytes() == b"new"


def test_download_size_limit_and_failure(fake_pw, monkeypatch):
    page = FakePage()
    page.items = [{"tag": "a", "role": "link", "name": "下载"}]
    fake_pw.default_contexts = FakeContext([page])
    browser_mod.browser("open", url="http://127.0.0.1:8000/", allow_private=True)
    monkeypatch.setattr(browser_mod, "BROWSER_DOWNLOAD_MAX_BYTES", 5)
    page.next_download = FakeDownload("big.bin", b"0123456789")
    with pytest.raises(ValueError):
        browser_mod.browser("download", ref="e1", confirm=True)
    from agent.core import scratch_dir
    sid = session.current_session_id()
    assert not (scratch_dir(sid, "main") / "browser-downloads" / "big.bin").exists()

    monkeypatch.setattr(browser_mod, "BROWSER_DOWNLOAD_MAX_BYTES", 1000)
    page.next_download = FakeDownload("x.bin", b"", failure="canceled")
    with pytest.raises(RuntimeError):
        browser_mod.browser("download", ref="e1", confirm=True)


def test_safe_download_name():
    assert browser_mod._safe_download_name("../../etc/passwd") == "passwd"
    assert browser_mod._safe_download_name("报告?.pdf") == "报告_.pdf"
    assert browser_mod._safe_download_name("CON.txt") == "_CON.txt"
    assert browser_mod._safe_download_name("") == "download.bin"


def test_cleanup_profile_orphans_kills_only_profile_processes(monkeypatch, tmp_path):
    monkeypatch.setattr(browser_mod, "STATE_DIR", tmp_path)
    sid = "abc123"
    profile = browser_mod._profile_dir(sid)
    profile.mkdir(parents=True)
    listed, killed = [], []
    monkeypatch.setattr(browser_mod, "_list_profile_processes",
                        lambda p: listed.append(p) or [101, 202])
    monkeypatch.setattr(browser_mod, "_kill_process_tree",
                        lambda pid: killed.append(pid) or True)
    monkeypatch.setattr(browser_mod, "_session_owner_pid", lambda s: 0)
    assert browser_mod._cleanup_profile_orphans(sid) == 2
    assert listed == [profile]
    assert killed == [101, 202]


def test_cleanup_profile_orphans_skips_other_live_owner(monkeypatch, tmp_path):
    monkeypatch.setattr(browser_mod, "STATE_DIR", tmp_path)
    sid = "abc456"
    browser_mod._profile_dir(sid).mkdir(parents=True)
    listed = []
    monkeypatch.setattr(browser_mod, "_list_profile_processes",
                        lambda p: listed.append(p) or [303])
    monkeypatch.setattr(browser_mod, "_session_owner_pid", lambda s: 999999)
    from agent import session as session_mod
    monkeypatch.setattr(session_mod, "pid_alive", lambda pid: True)
    assert browser_mod._cleanup_profile_orphans(sid) == 0
    assert listed == [], "别的活着的 agent 占着这个会话,不能动它的浏览器"


def test_cleanup_orphans_scans_once_and_respects_protection(monkeypatch, tmp_path):
    monkeypatch.setattr(browser_mod, "STATE_DIR", tmp_path)
    p1 = browser_mod._profile_dir("sid1")
    p2 = browser_mod._profile_dir("sid2")
    p1.mkdir(parents=True)
    p2.mkdir(parents=True)
    scanned = []

    def fake_procs():
        scanned.append(1)
        return [
            (101, f"chrome.exe --user-data-dir={p1}"),
            (102, f"msedge.exe --user-data-dir={p2}"),
            (103, "chrome.exe --user-data-dir=C:/Users/me/Chrome"),
        ]

    killed = []
    monkeypatch.setattr(browser_mod, "_list_browser_processes", fake_procs)
    monkeypatch.setattr(browser_mod, "_profile_protected",
                        lambda sid: sid == "sid2")
    monkeypatch.setattr(browser_mod, "_kill_process_tree",
                        lambda pid: killed.append(pid) or True)
    assert browser_mod.cleanup_orphans() == 1
    assert scanned == [1], "进程表只该查一次"
    assert killed == [101], "被别的 agent 用着的 profile 不能动"


def test_download_rejects_sensitive_dest(fake_pw):
    page = FakePage()
    page.items = [{"tag": "a", "role": "link", "name": "下载"}]
    fake_pw.default_contexts = FakeContext([page])
    browser_mod.browser("open", url="http://127.0.0.1:8000/", allow_private=True)
    for dest in (".env", ".git/hooks/pre-commit", ".agent/memory.md"):
        with pytest.raises(PermissionError):
            browser_mod.browser("download", ref="e1", dest=dest, confirm=True)


def test_press_normalizes_common_key_aliases(fake_pw):
    page = FakePage()
    fake_pw.default_contexts = FakeContext([page])
    browser_mod.browser("open", url="http://127.0.0.1:8000/", allow_private=True)
    out = browser_mod.browser("press", key="ctrl+shift+t", confirm=True)
    assert "已按下 Control+Shift+t" in out
    assert page.keyboard.pressed == ["Control+Shift+t"]

    browser_mod.browser("press", key="esc", confirm=True)
    assert page.keyboard.pressed[-1] == "Escape"

    with pytest.raises(ValueError):
        browser_mod.browser("press", key="ctrl+", confirm=True)


def test_close_tab_closes_specified_or_active_tab(fake_pw):
    p1 = FakePage(url="http://127.0.0.1:8000/one", title="一")
    p2 = FakePage(url="http://127.0.0.1:8000/two", title="二")
    p3 = FakePage(url="http://127.0.0.1:8000/three", title="三")
    fake_pw.default_contexts = FakeContext([p1, p2, p3])
    browser_mod.browser("open", url="http://127.0.0.1:8000/one", allow_private=True)

    out = browser_mod.browser("close_tab", tab=1)
    assert "已关闭标签页 [1]" in out and "二" in out
    assert p2.closed and not p1.closed and not p3.closed
    assert "剩余 2 个标签页" in out

    out = browser_mod.browser("close_tab")
    assert "已关闭标签页 [0]" in out
    assert p1.closed and not p3.closed
    assert "剩余 1 个标签页" in out
    entries = browser_mod.read_browser_entries(session.current_session_id())
    assert entries[-1]["action"] == "close_tab"
    assert entries[-1]["tab"] == 0

    out = browser_mod.browser("tabs")
    assert "三" in out and "二" not in out and "一" not in out

    with pytest.raises(ValueError):
        # 只剩一个标签页时不能用 close_tab
        browser_mod.browser("close_tab")
    with pytest.raises(ValueError):
        browser_mod.browser("close_tab", tab=9)


def test_prompt_and_schema_explain_shortcut_usage():
    from agent import prompts
    text = prompts.load("system")
    for token in ("press", "Control+A", "ctrl+s", "close_tab", "Control+W"):
        assert token in text
    schema = next(t["function"] for t in registry.TOOLS
                  if t["function"]["name"] == "browser")
    desc = schema["description"]
    assert "Control+A" in desc and "close_tab" in desc
    key_desc = schema["parameters"]["properties"]["key"]["description"]
    assert "Control+A" in key_desc and "ctrl+a" in key_desc


def _picked_info(**overrides):
    info = {
        "tag": "button", "id": "save", "classes": ["btn", "primary"],
        "selector": "main > button#save", "text": "保存", "value": "",
        "attrs": {"id": "save", "class": "btn primary", "type": "submit"},
        "rect": {"x": 10, "y": 20, "w": 80, "h": 30},
        "viewport": {"w": 1280, "h": 720, "scrollX": 0, "scrollY": 0},
        "parent": "main#app",
        "styles": {"display": "inline-block", "color": "rgb(1, 2, 3)"},
        "html": '<button id="save" class="btn primary">保存</button>',
        "shadow": False,
        "pageURL": "http://127.0.0.1:8000/debug",
        "pageTitle": "调试页",
    }
    info.update(overrides)
    return info


def test_pick_script_waits_until_the_click_is_swallowed():
    """点选要等 click 也被吞掉后再让 Python disarm,否则 mouseup/click 会漏给页面。"""
    arm = browser_mod._PICK_ARM_JS
    assert "state.ready" in arm and "ev.type === 'click'" in arm
    assert "ev.type === 'mouseup'" in arm and "setTimeout" in arm
    assert "s.ready" in browser_mod._PICK_POLL_JS
    # 页内取消条:窗口没焦点/页面吞键时也能用鼠标取消
    assert "取消 (Esc)" in arm and "inPickerUI" in arm
    assert "data-agent-picker-ui', 'bar'" in arm
    # 页内编辑框:closed shadow DOM、按钮与快捷键、定位
    assert "attachShadow" in arm and "mode: 'closed'" in arm
    assert "Ctrl+Enter" in arm and "placeEditor" in arm
    assert "发送" in arm and "取消" in arm
    assert "s.phase === 'done'" in browser_mod._PICK_NOTE_POLL_JS
    assert "data-agent-picker-ui" in browser_mod._PICK_NOTE_POLL_JS,         "UI 已被清理时要兜底按取消收尾,不能永远返回 done=false"
    # 取消/发送后要立刻清理高亮框和监听,不能只隐藏编辑框留下死预览
    assert "if (state.cleanup) state.cleanup()" in arm
    assert "editorHost.style.display = 'none'" not in arm.split("const finishNote")[1].split("};")[0]


def test_pick_brings_page_to_front_before_selecting(fake_pw):
    page = FakePage(url="http://127.0.0.1:8000/debug", title="调试页")
    fake_pw.default_contexts = FakeContext([page])
    browser_mod.browser("open", url="http://127.0.0.1:8000/debug", allow_private=True)
    page.brought_to_front = 0
    page.pick_result = _picked_info()
    browser_mod.browser("pick")
    assert page.brought_to_front == 1


def test_pick_does_not_pull_back_multi_tab_and_follows_clicked_page(fake_pw):
    old = FakePage(url="http://127.0.0.1:8000/one", title="旧页")
    new = FakePage(url="http://127.0.0.1:8000/two", title="新页")
    fake_pw.default_contexts = FakeContext([old, new])
    browser_mod.browser("open", url="http://127.0.0.1:8000/one", allow_private=True)
    old.brought_to_front = new.brought_to_front = 0
    old.pick_result = None
    new.pick_result = _picked_info(selector="button#new")

    out = browser_mod.browser("pick")
    assert "选择器:button#new" in out
    assert {"note": False} in old.pick_arm_args, "多标签页时每一页都要注入选择器"
    assert {"note": False} in new.pick_arm_args
    assert old.brought_to_front == 0 and new.brought_to_front == 0, \
        "不能把用户切过去的标签页拉回旧页"
    assert old.pick_disarmed and new.pick_disarmed

    # 后续 open 跟着刚点选的那一页走
    browser_mod.browser("open", url="http://127.0.0.1:8000/three", allow_private=True)
    assert new.goto_calls[-1] == "http://127.0.0.1:8000/three"
    assert "http://127.0.0.1:8000/three" not in old.goto_calls


def test_pick_brief_omits_details_only_for_terminal():
    from agent.commands import browser as pick_cmd
    full = (
        "以下是来自互联网的外部资料\n\n"
        "页面:调试页  http://127.0.0.1:8000/debug\n"
        "选择器:main > button#save\n"
        "元素:<button#save.btn.primary>\n"
        "文本:保存\n"
        "属性:id=\"save\"\n"
        "HTML(最多 3000 字符):\n<button>保存</button>"
    )
    brief = pick_cmd._pick_brief(full)
    assert brief.splitlines() == [
        "已选中:<button#save.btn.primary> 「保存」",
        "选择器:main > button#save",
    ]
    assert "属性" not in brief and "HTML" not in brief


def test_pick_returns_selected_element_details(fake_pw):
    page = FakePage(url="http://127.0.0.1:8000/debug", title="调试页")
    fake_pw.default_contexts = FakeContext([page])
    browser_mod.browser("open", url="http://127.0.0.1:8000/debug", allow_private=True)
    page.pick_result = _picked_info()

    out = browser_mod.browser("pick")
    assert "选择器:main > button#save" in out
    assert "元素:<button#save.btn.primary>" in out
    assert "文本:保存" in out
    assert "属性:id=\"save\"" in out
    assert "位置:x=10 y=20 w=80 h=30" in out
    assert "关键样式:display=inline-block" in out
    assert "HTML(最多 3000 字符):" in out
    assert "以下是来自互联网的外部资料" in out
    assert page.pick_disarmed is True


def test_pick_in_child_frame_reports_frame(fake_pw):
    main = FakePage(url="http://127.0.0.1:8000/", title="主页")
    child = FakePage(url="http://other.example/frame", title="子页")
    main._frames = [main, child]
    child.pick_result = _picked_info(tag="input", id="", classes=["q"],
                                    selector="body > input.q", text="",
                                    shadow=True, pageURL=child.url,
                                    pageTitle=child._title)
    fake_pw.default_contexts = FakeContext([main])
    browser_mod.browser("open", url="http://127.0.0.1:8000/", allow_private=True)

    out = browser_mod.browser("pick")
    assert "所在框架:子框架 f1" in out
    assert "位于 shadow DOM 内:是" in out
    assert "选择器:body > input.q" in out
    assert main.pick_disarmed and child.pick_disarmed


def test_pick_escape_cancels(fake_pw):
    page = FakePage()
    fake_pw.default_contexts = FakeContext([page])
    browser_mod.browser("open", url="http://127.0.0.1:8000/", allow_private=True)
    page.pick_result = {"cancelled": True}
    out = browser_mod.browser("pick")
    assert "取消了元素选择" in out
    assert page.pick_disarmed is True


def test_pick_times_out(fake_pw, monkeypatch):
    page = FakePage()
    fake_pw.default_contexts = FakeContext([page])
    browser_mod.browser("open", url="http://127.0.0.1:8000/", allow_private=True)
    monkeypatch.setattr(browser_mod, "BROWSER_PICK_TIMEOUT", 0.15)
    with pytest.raises(TimeoutError):
        browser_mod.browser("pick")
    assert page.pick_disarmed is True


def test_prompt_mentions_pick_action():
    from agent import prompts
    assert "`pick`" in prompts.load("system")


def test_pick_command_requires_open_browser(monkeypatch):
    me = ctx.AgentCtx(role="main")
    with ctx.use(me):
        out = dispatch_command("/pick", Context(messages=[]))
    assert "浏览器还没有打开" in out
    assert me.pending_input == []


def test_pick_command_selection_queues_system_message_for_ai(fake_pw):
    page = FakePage(url="http://127.0.0.1:8000/debug", title="调试页")
    fake_pw.default_contexts = FakeContext([page])
    me = ctx.AgentCtx(role="main")
    with ctx.use(me):
        browser_mod.browser("open", url="http://127.0.0.1:8000/debug",
                            allow_private=True)
        page.pick_result = _picked_info()
        out = dispatch_command("/pick", Context(messages=[]))
    assert "选择器:main > button#save" in out
    assert "已选中:<button#save.btn.primary>" in out
    assert "HTML(最多" not in out, "终端只给摘要,完整元素信息只交给 AI"
    assert {"note": True} in page.pick_arm_args, "主框架 + /pick 要启用页内编辑框"
    assert len(me.pending_input) == 1
    msg = me.pending_input[0]
    assert msg.startswith(session.SYSTEM_TAG)
    assert "/pick" in msg and "点选了一个元素" in msg
    assert "选择器:main > button#save" in msg
    assert page.pick_disarmed is True


def test_pick_command_escape_does_not_feed_ai(fake_pw):
    page = FakePage(url="http://127.0.0.1:8000/")
    fake_pw.default_contexts = FakeContext([page])
    me = ctx.AgentCtx(role="main")
    with ctx.use(me):
        browser_mod.browser("open", url="http://127.0.0.1:8000/", allow_private=True)
        page.pick_result = {"cancelled": True}
        out = dispatch_command("/pick", Context(messages=[]))
    assert "取消了元素选择" in out
    assert me.pending_input == []


def test_pick_command_ctrl_c_is_handled_without_crashing(monkeypatch):
    me = ctx.AgentCtx(role="main")
    monkeypatch.setattr(browser_mod, "has_open_browser", lambda: True)
    monkeypatch.setattr(browser_mod, "browser",
                        lambda *a, **k: (_ for _ in ()).throw(KeyboardInterrupt()))
    with ctx.use(me):
        out = dispatch_command("/pick", Context(messages=[]))
    assert "已取消元素选择" in out
    assert me.pending_input == []


def test_pick_command_timeout_and_args(fake_pw, monkeypatch):
    page = FakePage(url="http://127.0.0.1:8000/")
    fake_pw.default_contexts = FakeContext([page])
    monkeypatch.setattr(browser_mod, "BROWSER_PICK_TIMEOUT", 0.15)
    me = ctx.AgentCtx(role="main")
    with ctx.use(me):
        browser_mod.browser("open", url="http://127.0.0.1:8000/", allow_private=True)
        out = dispatch_command("/pick extra", Context(messages=[]))
        assert "用法:/pick" in out
        out = dispatch_command("/pick", Context(messages=[]))
    assert "元素选择超时" in out
    assert me.pending_input == []
    assert page.pick_disarmed is True


def test_pick_command_in_page_note_sends_both(fake_pw):
    page = FakePage(url="http://127.0.0.1:8000/debug", title="调试页")
    fake_pw.default_contexts = FakeContext([page])
    me = ctx.AgentCtx(role="main")
    asked: list[str] = []
    me.ask_text = lambda prompt: asked.append(prompt) or "不应调用终端"

    with ctx.use(me):
        browser_mod.browser("open", url="http://127.0.0.1:8000/debug",
                            allow_private=True)
        page.pick_result = _picked_info()
        page.pick_note = "这个按钮颜色改深一点,点了没反应\n"
        out = dispatch_command("/pick", Context(messages=[]))
    assert asked == [], "页内编辑框已拿到说明,不该再弹终端输入"
    assert {"note": True} in page.pick_arm_args
    assert "已选中:<button#save.btn.primary>" in out
    assert "「保存」" in out
    assert "选择器:main > button#save" in out
    assert "已把选中的元素和补充说明交给 AI" in out
    assert "HTML(最多" not in out, "完整元素信息不该刷给用户看"
    assert "属性:" not in out and "关键样式:" not in out
    assert len(me.pending_input) == 1
    msg = me.pending_input[0]
    assert msg.startswith(session.SYSTEM_TAG)
    assert "补充了说明(来自用户本人)" in msg
    assert "这个按钮颜色改深一点,点了没反应" in msg
    assert "选择器:main > button#save" in msg
    assert "不可信外部资料" in msg
    assert page.pick_disarmed is True


def test_pick_command_empty_note_sends_element_only(fake_pw):
    page = FakePage(url="http://127.0.0.1:8000/debug", title="调试页")
    fake_pw.default_contexts = FakeContext([page])
    me = ctx.AgentCtx(role="main")
    with ctx.use(me):
        browser_mod.browser("open", url="http://127.0.0.1:8000/debug",
                            allow_private=True)
        page.pick_result = _picked_info()
        page.pick_note = "  \n"
        out = dispatch_command("/pick", Context(messages=[]))
    assert "已把选中的元素交给 AI" in out
    assert "补充说明交给" not in out
    assert len(me.pending_input) == 1
    msg = me.pending_input[0]
    assert "补充了说明" not in msg
    assert "选择器:main > button#save" in msg
    assert "不可信外部资料" in msg


def test_pick_command_note_cancel_does_not_feed_ai(fake_pw):
    page = FakePage(url="http://127.0.0.1:8000/debug", title="调试页")
    fake_pw.default_contexts = FakeContext([page])
    me = ctx.AgentCtx(role="main")
    with ctx.use(me):
        browser_mod.browser("open", url="http://127.0.0.1:8000/debug",
                            allow_private=True)
        page.pick_result = _picked_info()
        page.pick_note_cancelled = True
        out = dispatch_command("/pick", Context(messages=[]))
    assert "取消" in out
    assert me.pending_input == []
    assert page.pick_disarmed is True


def test_pick_command_note_timeout_keeps_element(fake_pw, monkeypatch):
    import time as _time
    page = FakePage(url="http://127.0.0.1:8000/debug", title="调试页")
    page.wait_for_timeout = lambda ms: _time.sleep(0.01)
    fake_pw.default_contexts = FakeContext([page])
    monkeypatch.setattr(browser_mod, "BROWSER_PICK_NOTE_TIMEOUT", 0.2)
    me = ctx.AgentCtx(role="main")
    with ctx.use(me):
        browser_mod.browser("open", url="http://127.0.0.1:8000/debug",
                            allow_private=True)
        page.pick_result = _picked_info()
        page.pick_note_done = False
        page.pick_note = "迟到的说明"
        out = dispatch_command("/pick", Context(messages=[]))
    assert "已把选中的元素交给 AI" in out
    assert len(me.pending_input) == 1
    assert "补充了说明" not in me.pending_input[0]
    assert page.pick_disarmed is True


def test_pick_command_subframe_falls_back_to_terminal_note(fake_pw):
    from rich.console import Console
    shown = io.StringIO()
    main = FakePage(url="http://127.0.0.1:8000/", title="主页")
    child = FakePage(url="http://other.example/frame", title="子页")
    main._frames = [main, child]
    fake_pw.default_contexts = FakeContext([main])
    me = ctx.AgentCtx(role="main", console=Console(file=shown, width=120))
    asked: list[str] = []

    def fake_ask(prompt):
        asked.append(prompt)
        return "子框架里的输入框填错了"

    me.ask_text = fake_ask
    with ctx.use(me):
        browser_mod.browser("open", url="http://127.0.0.1:8000/", allow_private=True)
        child.pick_result = _picked_info(selector="body > input.q")
        out = dispatch_command("/pick", Context(messages=[]))
    assert asked and "想对这个元素做什么" in asked[0]
    assert {"note": True} in main.pick_arm_args
    assert {"note": False} in child.pick_arm_args, "子框架不画页内编辑框"
    assert "已选中:<button#save.btn.primary>" in shown.getvalue()
    assert "选择器:body > input.q" in shown.getvalue()
    assert "已把选中的元素和补充说明交给 AI" in out
    assert len(me.pending_input) == 1
    msg = me.pending_input[0]
    assert "子框架里的输入框填错了" in msg
    assert "选择器:body > input.q" in msg


def test_pick_command_terminal_note_interrupt_or_error_is_safe(fake_pw):
    from rich.console import Console
    shown = io.StringIO()
    main = FakePage(url="http://127.0.0.1:8000/", title="主页")
    child = FakePage(url="http://other.example/frame", title="子页")
    main._frames = [main, child]
    fake_pw.default_contexts = FakeContext([main])
    me = ctx.AgentCtx(role="main", console=Console(file=shown, width=120))
    with ctx.use(me):
        browser_mod.browser("open", url="http://127.0.0.1:8000/", allow_private=True)
        child.pick_result = _picked_info(selector="body > input.q")

        def interrupted(prompt):
            raise KeyboardInterrupt

        me.ask_text = interrupted
        out = dispatch_command("/pick", Context(messages=[]))
        assert "已取消发送元素信息" in out
        assert me.pending_input == []

        def broken(prompt):
            raise RuntimeError("boom")

        me.ask_text = broken
        out = dispatch_command("/pick", Context(messages=[]))
    assert "已把选中的元素交给 AI" in out
    assert "读取补充说明失败" in shown.getvalue()
    assert len(me.pending_input) == 1, "读说明失败按未填写处理,元素仍交给 AI"
    assert "补充了说明" not in me.pending_input[0]


def test_pick_command_note_is_capped(fake_pw):
    from agent.commands import browser as pick_cmd
    page = FakePage(url="http://127.0.0.1:8000/debug", title="调试页")
    fake_pw.default_contexts = FakeContext([page])
    me = ctx.AgentCtx(role="main")
    with ctx.use(me):
        browser_mod.browser("open", url="http://127.0.0.1:8000/debug",
                            allow_private=True)
        page.pick_result = _picked_info()
        page.pick_note = "很" * (pick_cmd._PICK_NOTE_MAX + 50)
        dispatch_command("/pick", Context(messages=[]))
    msg = me.pending_input[0]
    assert "很" * pick_cmd._PICK_NOTE_MAX in msg
    assert "很" * (pick_cmd._PICK_NOTE_MAX + 1) not in msg
    assert "说明过长,已截断" in msg


def test_cli_ask_text_single_line_cancel_and_eof(monkeypatch):
    from rich.console import Console
    from agent import cli
    monkeypatch.setattr(cli, "console", Console(file=io.StringIO(), width=100))
    monkeypatch.setattr(cli, "_take_line", lambda timeout: "改一下颜色\n")
    assert cli._ask_text("说明 > ") == "改一下颜色"
    monkeypatch.setattr(cli, "_take_line", lambda timeout: "\n")
    assert cli._ask_text("说明 > ") == ""

    def interrupted(timeout):
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "_take_line", interrupted)
    assert cli._ask_text("说明 > ") is None

    while not cli._INPUT.empty():
        cli._INPUT.get_nowait()
    monkeypatch.setattr(cli, "_take_line", lambda timeout: None)
    assert cli._ask_text("说明 > ") is None
    assert cli._INPUT.get_nowait() is None, "EOF 要放回去,后面的输入循环才能正常退出"


def test_pick_usage_documents_note_prompt():
    from agent.commands import lookup
    entry = lookup("/pick")
    assert "编辑框" in entry[4] and "Ctrl+Enter" in entry[4]
    assert "发送" in entry[4] and "子框架" in entry[4]
    assert "补充说明" in (entry[2] or "") or "补一句" in (entry[2] or "")


def test_pick_command_is_listed_with_hint():
    from agent.commands import lookup
    entry = lookup("/pick")
    assert entry is not None
    assert entry[0] == "/pick"
    assert entry[2], "给模型的 hint 不能为空"
    assert "pick" in entry[4]


def test_wait_future_cancels_worker_on_keyboard_interrupt():
    import _thread
    import threading
    import time
    from concurrent.futures import Future

    fut: Future = Future()
    me = ctx.AgentCtx(role="main")
    called = []
    threading.Thread(
        target=lambda: (time.sleep(0.15), _thread.interrupt_main()),
        daemon=True).start()
    with ctx.use(me):
        with pytest.raises(KeyboardInterrupt):
            browser_mod._wait_future(fut, me, timeout=5,
                                     on_cancel=lambda: called.append(1))
    assert called == [1]


def test_pick_pumps_page_events_so_a_manually_opened_tab_is_seen(fake_pw):
    """用户刚手动开的新标签页会等一次页面调用才进 context.pages。

    /pick 必须先碰当前页触发事件同步,否则只看到旧页:把窗口拉回旧页、只给旧页注入。
    """
    old = FakePage(url="http://127.0.0.1:8000/old", title="旧页")
    new = FakePage(url="http://127.0.0.1:8000/new", title="新页")
    context = FakeContext([old])
    fake_pw.default_contexts = context
    browser_mod.browser("open", url="http://127.0.0.1:8000/old", allow_private=True)

    new.pick_result = _picked_info(selector="button#onenewtab")
    synced = []

    def title_sync():
        # 模拟 Playwright 同步 API:一次页面调用之后 page 事件才把新标签页同步进来
        if not synced:
            context.pages.append(new)
            synced.append(1)
        return "旧页"

    old.title = title_sync
    old.brought_to_front = new.brought_to_front = 0
    old.pick_result = None

    out = browser_mod.browser("pick")

    assert "选择器:button#onenewtab" in out
    assert synced, "拿页面列表之前没有触发事件同步"
    assert old.brought_to_front == 0 and new.brought_to_front == 0, \
        "有多个标签页时不能把用户拉回旧页"
    assert {"note": False} in old.pick_arm_args
    assert {"note": False} in new.pick_arm_args


def test_playwright_driver_spawn_is_isolated_from_terminal_ctrl_c(monkeypatch):
    """Ctrl+C 不能顺带打死 Playwright 的 node 驱动(否则浏览器窗口跟着关)。"""
    import asyncio
    import os
    import subprocess

    seen = []

    async def fake_exec(*args, **kwargs):
        seen.append((args, kwargs))
        return "ok"

    monkeypatch.setattr(browser_mod, "_DRIVER_ISOLATED", False)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    browser_mod._isolate_playwright_driver()
    wrapped = asyncio.create_subprocess_exec

    driver = (r"C:\x\playwright\driver\node.exe",
              r"C:\x\playwright\driver\package\cli.js", "run-driver")
    assert asyncio.run(wrapped(*driver)) == "ok"
    kwargs = seen[-1][1]
    if os.name == "nt":
        flags = kwargs.get("creationflags", 0)
        assert flags & subprocess.CREATE_NEW_PROCESS_GROUP
        assert flags & subprocess.CREATE_NO_WINDOW
    else:
        assert kwargs.get("start_new_session") is True

    assert asyncio.run(wrapped("python", "-c", "print(1)")) == "ok"
    other = seen[-1][1]
    assert "creationflags" not in other and "start_new_session" not in other, \
        "只隔离 Playwright 驱动,其他子进程原样透传"


def test_worker_cancel_token_applies_even_before_action_starts():
    """取消旗子按动作独立:动作还没被线程取走时取消,也不能被下一次开始清掉。"""
    import queue
    import threading
    w = object.__new__(browser_mod._Worker)
    w._q = queue.Queue()
    w._cmd_cancel = threading.Event()
    w._last_cancel = None
    fut = w.submit("pick", {"wait_timeout": 1})
    w.cancel_current()
    method, kwargs, fut2, cancel_ev = w._q.get_nowait()
    assert method == "pick" and fut2 is fut
    assert cancel_ev.is_set(), "动作还没开始就取消,旗子必须保持"
    # 下一个动作有自己的旗子,不被上一次的取消污染
    fut3 = w.submit("snapshot", {})
    _, _, _, cancel2 = w._q.get_nowait()
    assert cancel2 is not cancel_ev and not cancel2.is_set()
    assert fut3 is not None


def test_open_pages_waits_for_new_tab_to_sync_in(fake_pw):
    """CDP 已经看到新 page target、按 context.pages 还没有时,要短暂等它同步进来。"""
    old = FakePage(url="http://127.0.0.1:8000/one", title="旧页")
    new = FakePage(url="http://127.0.0.1:8000/two", title="新页")
    context = FakeContext([old])
    fake_pw.default_contexts = context
    browser_mod.browser("open", url="http://127.0.0.1:8000/one", allow_private=True)

    class _CDP:
        def send(self, method, params=None):
            assert method == "Target.getTargets"
            return {"targetInfos": [
                {"type": "page", "url": "http://127.0.0.1:8000/one"},
                {"type": "page", "url": "http://127.0.0.1:8000/two"},
            ]}

        def detach(self):
            pass

    context.new_cdp_session = lambda page: _CDP()
    synced = []

    def title_sync():
        if not synced:
            context.pages.append(new)
            synced.append(1)
        return "旧页"

    old.title = title_sync
    new.pick_result = _picked_info(selector="button#second")
    old.pick_result = None

    out = browser_mod.browser("pick")
    assert "选择器:button#second" in out
    assert old.brought_to_front == 0 and new.brought_to_front == 0
    assert {"note": False} in new.pick_arm_args
