# -*- coding: utf-8 -*-
"""不依赖真实浏览器/网络，用模拟的 playwright 对象验证 run_job 的主流程。

运行：.venv\\Scripts\\python.exe tests\\test_logic.py
"""

import os
import sys
import threading
import time
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app  # noqa: E402


# ----------------------------- 模拟 playwright ----------------------------- #
class FakeKeyboard:
    def press(self, key):
        pass


class FakeMouse:
    def __init__(self, page):
        self.page = page

    def move(self, x, y):
        pass

    def wheel(self, dx, dy):
        ctx = self.page.ctx
        ctx.scrolled[self.page.idx] = ctx.scrolled.get(self.page.idx, 0) + dy
        self.page._y = max(0, self.page._y + dy)


class FakeLocator:
    def __init__(self, page):
        self.page = page

    @property
    def first(self):
        return self

    def scroll_into_view_if_needed(self, timeout=None):
        pass

    def click(self, timeout=None):
        self.page.ctx.clicks += 1
        if self.page.ctx.new_tab_on_click:
            self.page.ctx.pages.append(FakePage(self.page.ctx, self.page.idx + 1))
        else:
            self.page.idx += 1
            self.page._y = 0


class FakePage:
    def __init__(self, ctx, idx=1):
        self.ctx = ctx
        self.idx = idx
        self._y = 0
        self.mouse = FakeMouse(self)
        self.keyboard = FakeKeyboard()
        self.closed = False
        self.visible = "visible"      # document.visibilityState
        self.focused = False          # document.hasFocus()

    @property
    def url(self):
        return f"https://fake.local/p{self.idx}"

    @property
    def viewport_size(self):
        return {"width": 1280, "height": 860}

    def goto(self, url, wait_until=None, timeout=None):
        self.ctx.gotos.append(url)
        self._y = 0
        import re
        m = re.search(r"_(\d+)\.html$", url)
        index = int(m.group(1)) if m else 1
        self.ctx.goto_index = index
        if self.ctx.not_found_from is not None and index >= self.ctx.not_found_from:
            return types.SimpleNamespace(status=404)
        return types.SimpleNamespace(status=200)

    def evaluate(self, script, arg=None):
        # “重新滚动”挑当前标签页：可见性 / 焦点
        if "visibilityState" in script:
            return [self.visible, self.focused]
        # 整组图片快路径：第 1 页的隐藏域里带着所有图片地址
        if "imgData" in script and self.ctx.whole_urls:
            return {
                "found": [{"name": "imgData", "raw": "\n".join(self.ctx.whole_urls)}],
                "visible": 4,
                "longest": "",
            }
        # 平滑滚动器（页面内 rAF）：假页面没法真跑 rAF，直接把“应走的位移”一次落地，
        # 这样断言距离、到底判定和真实环境一致。
        if "__autoScroll" in script:
            if "start(s, l)" in script and isinstance(arg, (list, tuple)):
                limit = int(arg[1] or 0)
                start = self._y
                goal = start + limit if limit > 0 else max(0, self.ctx.page_height - 860)
                moved = max(0, goal - start)
                self._y = start + moved
                self.ctx.scrolled[self.idx] = self.ctx.scrolled.get(self.idx, 0) + moved
            return True
        if "naturalWidth" in script:
            total = len(self.ctx.whole_urls) if self.ctx.whole_urls else 4
            return {"n": total, "loaded": total, "pending": 0, "failed": 0, "total": total}
        if "scrollHeight" in script and "innerHeight" in script:
            return self.ctx.page_height - 860
        if "innerHTML" in script and "sels" in script:
            if self.ctx.empty_from is not None and self.ctx.goto_index >= self.ctx.empty_from:
                return {"html": "", "sel": ""}
            return {"html": f"<img src='/img/{self.ctx.goto_index}.jpg'>", "sel": "#pageContainer"}
        if "document.body.innerHTML" in script:
            self.ctx.injected = arg
            return None
        if "document.images.length" in script:
            return len(self.ctx.whole_urls) if self.ctx.whole_urls else 4
        if "scrollHeight" in script:
            return self.ctx.page_height
        if "querySelector" in script:
            if self.ctx.empty_from is not None and self.ctx.goto_index >= self.ctx.empty_from:
                return True
            return False
        if "innerText" in script:
            return {"t": 200, "i": 5}
        if "scrollY" in script:              # 注意：scrollTop 里也含 "scrollTo"，必须先判 scrollY
            return self._y
        if "window.scrollTo" in script:
            self._y = 0
            return None
        if "scrollBy" in script:
            self.ctx.scrolled[self.idx] = self.ctx.scrolled.get(self.idx, 0) + (arg or 0)
            self._y += arg or 0
            return None
        return self._y

    def locator(self, selector):
        return FakeLocator(self)

    def set_content(self, html, wait_until=None):
        self.ctx.injected = html
        self._y = 0

    def bring_to_front(self):
        pass

    def wait_for_load_state(self, *args, **kwargs):
        pass

    def close(self):
        self.closed = True

    def is_closed(self):
        return self.closed


class FakeContext:
    def __init__(self, new_tab_on_click=False, not_found_from=None, empty_from=None,
                 page_height=600, whole_urls=None):
        self.scrolled = {}
        self.clicks = 0
        self.gotos = []
        self.goto_index = 1
        self.injected = None
        self.page_height = page_height
        self.whole_urls = whole_urls
        self.new_tab_on_click = new_tab_on_click
        self.not_found_from = not_found_from
        self.empty_from = empty_from
        self.pages = [FakePage(self)]
        self.closed = False

    def new_page(self):
        page = FakePage(self)
        self.pages.append(page)
        return page

    def close(self):
        self.closed = True


class FakeChromium:
    def __init__(self, ctx):
        self.ctx = ctx

    def launch_persistent_context(self, user_data_dir, **kwargs):
        return self.ctx

    def launch(self, **kwargs):
        # is_connected：BrowserSession._alive() 会问一句，缺了会当成窗口已关掉
        return types.SimpleNamespace(
            new_context=lambda **kw: self.ctx,
            close=lambda: None,
            is_connected=lambda: True,
        )


class FakePlaywright:
    def __init__(self, ctx):
        self.chromium = FakeChromium(ctx)


class FakeSyncPlaywright:
    def __init__(self, ctx):
        self.ctx = ctx

    def __enter__(self):
        return FakePlaywright(self.ctx)

    def __exit__(self, *exc):
        return False


def install_fake(ctx):
    pkg = types.ModuleType("playwright")
    sub = types.ModuleType("playwright.sync_api")
    sub.sync_playwright = lambda: FakeSyncPlaywright(ctx)
    sub.Error = RuntimeError
    pkg.sync_api = sub
    sys.modules["playwright"] = pkg
    sys.modules["playwright.sync_api"] = sub


# -------------------------------- 用例 -------------------------------- #
def case_basic():
    ctx = FakeContext()
    install_fake(ctx)
    logs = []
    ctl = app.Controller()
    cfg = app.Config(url="https://fake.local", pages=3, distance=300, speed=6000,
                     settle=0, keep_login=True, selector="text=下一页")
    app.run_job(cfg, logs.append, ctl, headless=True)

    assert ctx.clicks == 2, f"应点击 2 次下一页，实际 {ctx.clicks}"
    for idx in (1, 2, 3):
        assert ctx.scrolled.get(idx) == 300, f"第 {idx} 页滚动了 {ctx.scrolled.get(idx)}px，应为 300"
    assert any("第 3/3 页" in line for line in logs), logs
    print("case_basic OK", ctx.scrolled, "clicks=", ctx.clicks)


def case_new_tab():
    ctx = FakeContext(new_tab_on_click=True)
    install_fake(ctx)
    logs = []
    ctl = app.Controller()
    cfg = app.Config(url="https://fake.local", pages=2, distance=200, speed=8000,
                     settle=0, keep_login=True)
    app.run_job(cfg, logs.append, ctl, headless=True)
    for idx in (1, 2):
        assert ctx.scrolled.get(idx) == 200, f"第 {idx} 页滚动了 {ctx.scrolled.get(idx)}px"
    assert any("新标签页" in line for line in logs), logs
    print("case_new_tab OK", ctx.scrolled)


def case_js_mode():
    ctx = FakeContext()
    install_fake(ctx)
    logs = []
    ctl = app.Controller()
    cfg = app.Config(url="https://fake.local", pages=1, distance=500, speed=20000,
                     settle=0, mode="js", keep_login=False)
    app.run_job(cfg, logs.append, ctl, headless=True)
    assert ctx.scrolled.get(1) == 500, ctx.scrolled
    print("case_js_mode OK", ctx.scrolled)


def case_stop():
    ctx = FakeContext()
    install_fake(ctx)
    logs = []
    ctl = app.Controller()
    cfg = app.Config(url="https://fake.local", pages=5, distance=2000, speed=800,
                     settle=2, keep_login=True)
    threading.Timer(0.3, ctl.stop).start()
    start = time.time()
    app.run_job(cfg, logs.append, ctl, headless=True)
    elapsed = time.time() - start
    assert elapsed < 3, f"停止耗时 {elapsed:.2f}s，响应过慢"
    assert ctx.clicks < 4, f"停止后仍继续翻页：{ctx.clicks}"
    print(f"case_stop OK 耗时 {elapsed:.2f}s clicks={ctx.clicks}")


def case_stop_keeps_window():
    """非 headless：点“停止”只结束任务，浏览器窗口保留；收到关闭请求才真正关掉。"""
    ctx = FakeContext()
    install_fake(ctx)
    logs = []
    ctl = app.Controller()
    cfg = app.Config(url="https://fake.local", pages=5, distance=2000, speed=800,
                     settle=2, keep_login=True)
    seen = {"closed_early": None}

    def check():
        seen["closed_early"] = ctx.closed

    threading.Timer(0.3, ctl.stop).start()
    threading.Timer(0.75, check).start()
    threading.Timer(1.1, ctl.request_close).start()
    start = time.time()
    app.run_job(cfg, logs.append, ctl, headless=False)
    elapsed = time.time() - start

    assert seen["closed_early"] is False, "停止后浏览器不应被关闭"
    assert elapsed >= 1.0, f"停止后应保留窗口等待关闭请求，实际 {elapsed:.2f}s 就退出了"
    assert ctx.closed, "收到关闭请求后应真正关掉浏览器"
    print(f"case_stop_keeps_window OK 等待 {elapsed:.2f}s")


def case_pause():
    ctx = FakeContext()
    install_fake(ctx)
    logs = []
    ctl = app.Controller()
    cfg = app.Config(url="https://fake.local", pages=1, distance=1000, speed=1000,
                     settle=0, keep_login=True)
    ctl.pause()                       # 一开始就暂停
    threading.Timer(1.2, ctl.resume).start()
    start = time.time()
    app.run_job(cfg, logs.append, ctl, headless=True)
    elapsed = time.time() - start
    assert ctx.scrolled.get(1) == 1000, ctx.scrolled
    assert elapsed > 1.0, f"暂停期间未真正等待，耗时 {elapsed:.2f}s"
    print(f"case_pause OK 耗时 {elapsed:.2f}s scrolled={ctx.scrolled}")


def case_url_helpers():
    assert app.paged_url("https://a.com/x/3738.html", 1) == "https://a.com/x/3738.html"
    assert app.paged_url("https://a.com/x/3738.html", 12) == "https://a.com/x/3738_12.html"
    assert app.paged_url("https://a.com/x/3738_02.html", 3) == "https://a.com/x/3738_03.html"
    assert app.parse_paged_url("https://a.com/x/3738_2.html")[1] == 2
    assert app.parse_paged_url("https://a.com/x/list?p=2") is None
    assert app.parse_paged_url("https://a.com/x/") is None
    print("case_url_helpers OK")


def case_url_mode():
    ctx = FakeContext()
    install_fake(ctx)
    logs = []
    ctl = app.Controller()
    cfg = app.Config(url="https://www.nnao.cc/Articles/Content/3738.html", pages=3,
                     distance=300, speed=6000, settle=0, page_mode="url", keep_login=True)
    app.run_job(cfg, logs.append, ctl, headless=True)

    assert ctx.gotos == [
        "https://www.nnao.cc/Articles/Content/3738.html",
        "https://www.nnao.cc/Articles/Content/3738_2.html",
        "https://www.nnao.cc/Articles/Content/3738_3.html",
    ], ctx.gotos
    assert ctx.clicks == 0, "URL 模式下不应点击任何按钮"
    assert ctx.scrolled.get(1) == 900, f"三页共应滚动 900px，实际 {ctx.scrolled}"
    print("case_url_mode OK", ctx.scrolled)


def case_url_mode_from_second():
    ctx = FakeContext()
    install_fake(ctx)
    logs = []
    ctl = app.Controller()
    cfg = app.Config(url="https://a.com/x/3738_2.html", pages=2, distance=100, speed=9000,
                     settle=0, page_mode="url", keep_login=True)
    app.run_job(cfg, logs.append, ctl, headless=True)
    assert [u.rsplit("/", 1)[-1] for u in ctx.gotos] == ["3738_2.html", "3738_3.html"], ctx.gotos
    print("case_url_mode_from_second OK", ctx.gotos)


def case_url_mode_404():
    ctx = FakeContext(not_found_from=3)
    install_fake(ctx)
    logs = []
    ctl = app.Controller()
    cfg = app.Config(url="https://a.com/x/3738.html", pages=5, distance=200, speed=9000,
                     settle=0, page_mode="url", keep_login=True)
    app.run_job(cfg, logs.append, ctl, headless=True)
    assert len(ctx.gotos) == 3, ctx.gotos
    assert any("404" in line for line in logs), logs
    print("case_url_mode_404 OK", ctx.gotos[-1])


def case_url_mode_empty():
    ctx = FakeContext(empty_from=3)
    install_fake(ctx)
    logs = []
    ctl = app.Controller()
    cfg = app.Config(url="https://a.com/x/3738.html", pages=6, distance=200, speed=9000,
                     settle=0, page_mode="url", keep_login=True)
    app.run_job(cfg, logs.append, ctl, headless=True)
    assert len(ctx.gotos) == 3, ctx.gotos
    assert any("正文容器是空的" in line for line in logs), logs
    print("case_url_mode_empty OK", ctx.gotos[-1])


def case_merge():
    ctx = FakeContext()
    install_fake(ctx)
    logs = []
    ctl = app.Controller()
    cfg = app.Config(url="https://www.nnao.cc/Articles/Content/3738.html", pages=3,
                     distance=3000, speed=5000, settle=0, page_mode="merge",
                     whole_first=False, keep_login=True)
    threading.Timer(0.6, ctl.stop).start()
    app.run_job(cfg, logs.append, ctl, headless=True)

    assert [u.rsplit("/", 1)[-1] for u in ctx.gotos] == [
        "3738.html", "3738_2.html", "3738_3.html"
    ], ctx.gotos
    assert ctx.injected and "merged-auto" in ctx.injected, "合并后的 HTML 没有注入页面"
    assert ctx.injected.count("<img") == 3, ctx.injected
    assert any("已合并 3 页" in line for line in logs), logs
    assert not ctx.scrolled, f"合并后不应自动滚动：{ctx.scrolled}"
    assert any("未自动滚动" in line for line in logs), logs
    print("case_merge OK", [u.rsplit("/", 1)[-1] for u in ctx.gotos])


def case_merge_whole_list():
    """快路径：第 1 页就带整组地址 → 只打开一次、不翻页、不自动滚动。"""
    urls = [f"https://fake.local/img/{i}.jpg" for i in range(1, 6)]
    ctx = FakeContext(whole_urls=urls)
    install_fake(ctx)
    logs = []
    ctl = app.Controller()
    cfg = app.Config(url="https://www.nnao.cc/Articles/Content/3738.html", pages=21,
                     distance=3000, speed=5000, settle=0, page_mode="merge", keep_login=True)
    threading.Timer(0.4, ctl.stop).start()
    app.run_job(cfg, logs.append, ctl, headless=True)

    assert ctx.gotos == ["https://www.nnao.cc/Articles/Content/3738.html"], ctx.gotos
    assert ctx.clicks == 0, "整组快路径不应点击下一页"
    assert ctx.injected and ctx.injected.count("<img") == 5, "应按原顺序排成 5 张图"
    assert [u for u in urls if u in ctx.injected] == urls, "图片顺序应保持原顺序"
    assert not ctx.scrolled, f"合并后不应自动滚动：{ctx.scrolled}"
    assert any("整组图片地址" in line for line in logs), logs
    assert any("未自动滚动" in line for line in logs), logs
    print("case_merge_whole_list OK", ctx.gotos)


def case_merge_stops_at_empty():
    ctx = FakeContext(empty_from=4)
    install_fake(ctx)
    logs = []
    ctl = app.Controller()
    cfg = app.Config(url="https://a.com/x/3738.html", pages=6, distance=3000, speed=5000,
                     settle=0, page_mode="merge", whole_first=False, keep_login=True)
    threading.Timer(0.6, ctl.stop).start()
    app.run_job(cfg, logs.append, ctl, headless=True)
    assert len(ctx.gotos) == 4, ctx.gotos
    assert any("正文容器是空的" in line for line in logs), logs
    assert ctx.injected.count("<img") == 3, "只应合并前 3 页"
    assert not ctx.scrolled, f"合并后不应自动滚动：{ctx.scrolled}"
    print("case_merge_stops_at_empty OK")


def case_scroll_only():
    """只滚动模式：只打开一页、不点击，滚到底任务自己结束（不再等“停止”）。"""
    ctx = FakeContext(page_height=3000)
    install_fake(ctx)
    logs = []
    ctl = app.Controller()
    cfg = app.Config(url="https://a.com/long.html", pages=9, distance=300,
                     speed=30000, settle=0, page_mode="scroll", keep_login=True)
    start = time.time()
    app.run_job(cfg, logs.append, ctl, headless=True)
    elapsed = time.time() - start

    assert ctx.gotos == ["https://a.com/long.html"], ctx.gotos
    assert ctx.clicks == 0, "只滚动模式不应点击下一页"
    assert ctx.scrolled.get(1, 0) >= 3000 - 860, ctx.scrolled
    assert any("只滚动模式" in line for line in logs), logs
    assert any("已滚到底" in line for line in logs), logs
    assert any("任务结束" in line for line in logs), "滚完应自己结束：" + str(logs)
    assert not ctl.stopped, "滚到底不该等用户点“停止”"
    assert elapsed < 3, f"滚完应立刻返回，实际 {elapsed:.2f}s"
    print(f"case_scroll_only OK 滚动 {ctx.scrolled} 耗时 {elapsed:.2f}s")


def case_rescroll():
    """“重新滚动”：同一页回顶部再滚一遍，不重新打开网址、不重新合并。"""
    ctx = FakeContext(page_height=3000)
    install_fake(ctx)
    page = ctx.pages[0]
    logs = []
    ctl = app.Controller()
    cfg = app.Config(url="https://a.com/long.html", speed=30000, settle=0,
                     page_mode="scroll", keep_login=True)

    app._rescroll_page(page, cfg, ctl, logs.append)

    assert ctx.gotos == [], f"重新滚动不应重新打开网址：{ctx.gotos}"
    assert ctx.scrolled.get(1, 0) >= 3000 - 860, ctx.scrolled
    assert any("重新滚动" in line for line in logs), logs
    assert any("已重新滚到底" in line for line in logs), logs
    print(f"case_rescroll OK 滚动 {ctx.scrolled}")


def case_rescroll_front_tab():
    """“重新滚动”滚窗口里正在看的那个标签页：手动开的新标签页也算，不看网址栏。"""
    ctx = FakeContext(page_height=3000)
    install_fake(ctx)
    old = ctx.pages[0]
    manual = ctx.new_page()
    manual.idx = 2

    # 有焦点的那页优先
    manual.focused = True
    assert app._front_page(ctx, old) is manual, "应滚有焦点的标签页"
    # 窗口不在前台时拿不到焦点，只看可见性（后台标签页是 hidden）
    manual.focused = False
    old.visible = "hidden"
    assert app._front_page(ctx, old) is manual, "应滚可见的那个标签页"
    # 全都没线索（比如窗口被最小化）：退回上次任务那页
    manual.visible = "hidden"
    assert app._front_page(ctx, old) is old, "没线索时应退回上次任务那页"

    # 真的跑一遍：滚的是手动开的那页，上次任务那页一点都不动
    manual.visible = "visible"
    sess = app.BrowserSession(lambda *_: None, lambda *_: None)
    sess._ctx, sess._page = ctx, old
    logs = []
    sess._log = logs.append
    cfg = app.Config(url="https://a.com/long.html", speed=30000, settle=0,
                     page_mode="scroll", keep_login=True)
    ctl = app.Controller()
    msg = sess._rescroll_job(cfg, ctl)

    assert ctx.gotos == [], f"重新滚动不该打开网址：{ctx.gotos}"
    assert ctx.scrolled.get(2, 0) >= 3000 - 860, ctx.scrolled
    assert ctx.scrolled.get(1, 0) == 0, f"别去滚上次任务那页：{ctx.scrolled}"
    assert msg == "已重新滚动", msg
    assert any("当前正在看的这个标签页" in line for line in logs), logs
    print(f"case_rescroll_front_tab OK 滚动 {ctx.scrolled}")


def case_rescroll_without_job():
    """程序刚打开、还没跑过任何任务（_ctx 为空）也能“重新滚动”：自己接上桌面上的窗口。

    这就是“跟任务解耦”：按钮不靠“跑完一次任务”才亮，点下去接管已有窗口就滚。
    """
    ctx = FakeContext(page_height=3000)
    install_fake(ctx)

    class FakeBrowser:
        def __init__(self, ctx):
            self.contexts = [ctx]
            self.closed = False

        def is_connected(self):
            return not self.closed

        def close(self):
            self.closed = True

    browser = FakeBrowser(ctx)
    p = types.SimpleNamespace(
        chromium=types.SimpleNamespace(connect_over_cdp=lambda endpoint: browser)
    )
    sess = app.BrowserSession(lambda *_: None, lambda *_: None)
    sess._p = p
    assert sess._ctx is None, "一开始不该有连接（还没跑过任务）"

    logs = []
    sess._log = logs.append
    cfg = app.Config(url="https://a.com/long.html", speed=30000, settle=0,
                     page_mode="scroll", keep_login=True)
    orig_endpoint, orig_name = app._devtools_endpoint, app._browser_name
    app._devtools_endpoint = lambda profile: "http://127.0.0.1:9999"
    app._browser_name = lambda endpoint: "Edg/120.0"
    try:
        msg = sess._rescroll_job(cfg, app.Controller())
    finally:
        app._devtools_endpoint, app._browser_name = orig_endpoint, orig_name

    assert sess._ctx is ctx, "应接上桌面上还开着的那个窗口"
    assert ctx.gotos == [], f"重新滚动不该打开网址：{ctx.gotos}"
    assert ctx.scrolled.get(1, 0) >= 3000 - 860, ctx.scrolled
    assert msg == "已重新滚动", msg
    assert any("接上桌面上" in line for line in logs), logs
    print(f"case_rescroll_without_job OK 滚动 {ctx.scrolled}")


def case_rescroll_no_window():
    """桌面上没有窗口时不去新起一个空窗口，只说明原因，按钮照样不崩。"""
    sess = app.BrowserSession(lambda *_: None, lambda *_: None)
    sess._p = types.SimpleNamespace(chromium=types.SimpleNamespace())
    logs = []
    sess._log = logs.append
    cfg = app.Config(url="https://a.com/long.html", speed=3000, settle=0,
                     page_mode="scroll", keep_login=True)
    orig_endpoint, orig_name = app._devtools_endpoint, app._browser_name
    app._devtools_endpoint = lambda profile: None
    app._browser_name = lambda endpoint: ""
    try:
        msg = sess._rescroll_job(cfg, app.Controller())
    finally:
        app._devtools_endpoint, app._browser_name = orig_endpoint, orig_name
    assert sess._ctx is None, "没有窗口就别接"
    assert "没法滚动" in msg, msg
    assert any("没找到能滚的窗口" in line for line in logs), logs
    print("case_rescroll_no_window OK:", msg)


def case_live_speed():
    """运行中改速度：Controller 里的值立刻生效，非法值被忽略。"""
    ctl = app.Controller()
    assert ctl.speed_or(500) == 500, "没设置速度时应回落到配置值"
    ctl.set_speed(1200)
    assert ctl.speed_or(500) == 1200, ctl.speed_or(500)
    ctl.set_speed(0)                       # 非法值不改
    assert ctl.speed_or(500) == 1200, ctl.speed_or(500)
    ctl.set_speed("abc")
    assert ctl.speed_or(500) == 1200, ctl.speed_or(500)

    # 滚到一半提速：总距离不变，但明显更快收工
    ctx = FakeContext()
    install_fake(ctx)
    ctl = app.Controller()
    cfg = app.Config(url="https://fake.local", pages=1, distance=3000, speed=300,
                     settle=0, mode="wheel", keep_login=True)
    threading.Timer(0.3, lambda: ctl.set_speed(30000)).start()
    start = time.time()
    app.run_job(cfg, lambda *_: None, ctl, headless=True)
    elapsed = time.time() - start
    assert ctx.scrolled.get(1) == 3000, ctx.scrolled
    assert elapsed < 2.5, f"提速没生效？耗时 {elapsed:.2f}s"
    print(f"case_live_speed OK 耗时 {elapsed:.2f}s scrolled={ctx.scrolled}")


def case_keep_tabs():
    """点“开始”是新开标签页：上一篇必须留着（能回头对照），攒超上限才关最老的。"""
    ctx = FakeContext()
    sess = app.BrowserSession(lambda *_: None, lambda *_: None)
    sess._p = FakePlaywright(ctx)
    cfg = app.Config(url="https://fake.local/1.html", pages=1, distance=300,
                     speed=3000, settle=0)
    ctl = app.Controller()

    first = sess._acquire(cfg, ctl, False)
    second = sess._acquire(cfg, ctl, False)
    assert second is not first, "第二次应该是新开的标签页"
    assert not first.closed, "上一篇要留着，不能像以前那样关掉"
    assert sess._kept == [first], sess._kept

    for _ in range(app.BrowserSession.MAX_KEPT_PAGES + 3):
        sess._acquire(cfg, ctl, False)
    assert len(sess._kept) == app.BrowserSession.MAX_KEPT_PAGES, len(sess._kept)
    assert first.closed, "超出上限后最老的标签页要关掉"
    assert not sess._page.closed, "当前任务那页不能关"
    print(f"case_keep_tabs OK 保留 {len(sess._kept)} 个历史标签页")


def case_mode_labels():
    assert app.PAGE_MODES[3] == "只滚动（滚到底）", app.PAGE_MODES
    assert app.App._page_mode_label("scroll") == app.PAGE_MODES[3]
    assert app.App._page_mode_label("merge") == app.PAGE_MODES[2]
    assert app.App._page_mode_label("click") == app.PAGE_MODES[0]
    print("case_mode_labels OK")


def case_bump_number():
    """网址里的文章编号 +1：找得准、分页后缀丢掉、补零保持宽度、不像就别乱改。"""
    base = "https://www.nnao.cc/Articles/Content/"
    assert app.bump_url_number(base + "3739.html") == base + "3740.html"
    assert app.bump_url_number(base + "3739_2.html") == base + "3740.html", "分页后缀要丢掉"
    assert app.bump_url_number(base + "0200.html") == base + "0201.html", "补零宽度要保持"
    assert app.bump_url_number(base + "999.html", 3) == base + "1002.html"
    assert app.bump_url_number(base + "v2/3739.html") == base + "v2/3740.html", "别把路径里的数字当编号"
    assert app.pick_url_number(base + "3739.html") == (base, 3739, 4)
    assert app.bump_url_number(base + "list?p=2") is None
    assert app.bump_url_number("https://a.com/x/") is None
    assert app.bump_url_number("") is None
    print("case_bump_number OK")


if __name__ == "__main__":
    case_basic()
    case_new_tab()
    case_js_mode()
    case_stop()
    case_stop_keeps_window()
    case_pause()
    case_url_helpers()
    case_bump_number()
    case_url_mode()
    case_url_mode_from_second()
    case_url_mode_404()
    case_url_mode_empty()
    case_merge()
    case_merge_whole_list()
    case_merge_stops_at_empty()
    case_scroll_only()
    case_rescroll()
    case_rescroll_front_tab()
    case_rescroll_without_job()
    case_rescroll_no_window()
    case_mode_labels()
    case_keep_tabs()
    case_live_speed()
    print("\n全部逻辑用例通过")
