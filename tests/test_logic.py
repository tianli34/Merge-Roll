# -*- coding: utf-8 -*-
"""不依赖真实浏览器/网络，用模拟的 playwright 对象验证 run_job 的主流程。

运行：.venv\\Scripts\\python.exe tests\\test_logic.py
"""

import os
import re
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
        self.title_text = ""          # document.title（认“当前标签页”用，见 app._front_page）
        # 页面内滚动器（__autoScroll）：记下“暂停/速度/停止/空格守卫”最近一次被下发成什么
        self.smooth_paused = None
        self.smooth_speed = None
        self.smooth_stopped = False
        self.smooth_guard = None      # 空格守卫开着没有（滚动期间吞掉浏览器的“向下翻一屏”）
        self.ctx_menu_muted = False   # 页面里的右键菜单守卫生效了没有
        self.init_scripts = []        # page.add_init_script 装过什么

    @property
    def context(self):
        """真 Playwright 里 page.context 就是它所属的 BrowserContext。"""
        return self.ctx

    @property
    def url(self):
        return f"https://fake.local/p{self.idx}"

    @property
    def viewport_size(self):
        return {"width": 1280, "height": 860}

    def add_init_script(self, script):
        """Playwright 的“每个新文档都跑一遍”：假页面只记下装过什么。"""
        self.init_scripts.append(script)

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
        # 右键菜单守卫：按真实语义“装”一遍，别只记个 True。
        #   真实页面里这段脚本会看 Window 上的标记决定要不要提前返回；而合并页的
        #   set_content（document.open）会把监听器全摘掉、Window 对象和自定义属性
        #   却原样留着。所以“装过标记就跳过”的写法在合并页上会空转 —— 桩必须能
        #   表达这件事，否则测试永远是绿的（12-02 现场就是这个）。
        if "__wbNoCtxMenu" in script:
            if "__wbNoCtxMenuHandler" in script and "removeEventListener" in script:
                self.ctx_menu_muted = True          # 先撤再挂：不管标记，一定装回
                self.ctx_menu_flagged = True
            elif not getattr(self, "ctx_menu_flagged", False):
                self.ctx_menu_muted = True          # 旧写法：靠标记，只认第一次
                self.ctx_menu_flagged = True
            return True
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
            # 记下“暂停 / 调速 / 停止 / 空格守卫”的下发结果：旁路滚动要靠这些断言
            if "S.paused" in script:
                self.smooth_paused = "S.paused = true" in script
            hit = re.search(r"S\.speed = (\d+)", script)
            if hit:
                self.smooth_speed = int(hit.group(1))
            if "S.guard = " in script:
                self.smooth_guard = "S.guard = true" in script
            if "S.stop()" in script:
                self.smooth_stopped = True
                # 注意：停滚**不再**顺带把空格守卫撤掉（守卫是页面模式，归热键开关管）
            if "start(s, l)" in script and isinstance(arg, (list, tuple)):
                limit = int(arg[1] or 0)
                start = self._y
                goal = start + limit if limit > 0 else max(0, self.ctx.page_height - 860)
                moved = max(0, goal - start)
                self._y = start + moved
                self.ctx.scrolled[self.idx] = self.ctx.scrolled.get(self.idx, 0) + moved
                self.smooth_stopped = False
                self.smooth_guard = True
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

    def title(self):
        """真 Playwright 的 page.title()：认“当前标签页”全靠它跟窗口标题对（见 app._front_page）。"""
        return self.title_text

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
        self.init_scripts = []        # ctx.add_init_script 装过什么（挂在上下文上）

    def add_init_script(self, script):
        """Playwright 的上下文级“每个新文档都跑一遍”：假上下文只记下来。"""
        self.init_scripts.append(script)

    def new_page(self):
        page = FakePage(self)
        self.pages.append(page)
        return page

    def cookies(self):
        """BrowserSession._alive() 的往返探测：真窗口关了这里会抛 TargetClosedError。"""
        if self.closed:
            raise RuntimeError("Target page, context or browser has been closed")
        return []

    def clear_cookies(self):
        pass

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


def case_pause_scroll_only():
    """暂停只管滚动：它不拦 ctl.sleep（下载 / 补图照常走完），但滚动那侧照样看到“已暂停”。

    以前 ctl.sleep() 会在暂停期间一直阻塞，按一下暂停连图都停了；那条行为已经去掉，
    这里把它钉住：谁要是再往 sleep() 里加暂停判断，这个用例会立刻挂掉。
    """
    ctl = app.Controller()
    ctl.pause()
    assert ctl.running is False, "暂停后 running 应为 False（滚动循环靠它停）"

    ticks = []
    ctl.pump = lambda: ticks.append(1)   # 旁路泵：暂停期间也得继续被调，否则“继续”下发不出去
    start = time.time()
    ok = ctl.sleep(0.4)
    took = time.time() - start
    assert ok is True
    assert 0.35 <= took < 1.0, f"暂停期间 ctl.sleep 应照常等满，实际 {took:.2f}s"
    assert ctl.stopped is False
    assert ticks, "暂停期间也要跑泵，不然“继续”要等到下一次 tick 才生效"

    ctl.resume()
    assert ctl.running is True
    assert ctl.sleep(0.1) is True
    print(f"case_pause_scroll_only OK 暂停期间 sleep 照常 {took:.2f}s，泵调用 {len(ticks)} 次")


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
    # 合并页是 set_content 出来的新文档：守卫要跟着补上，不然用户“按空格开始滚”那一下
    # 浏览器先把页面翻一屏（这次修的就是这个）
    assert ctx.pages[0].smooth_guard is True, "合并完的空格守卫没补上"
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
    assert any("「fake.local/p1」" in line for line in logs), \
        f"滚动日志要写清目标标签页（没标题就用网址）：{logs}"
    assert ctl.job_scroll_label == "", f"滚完要把目标标签页清掉：{ctl.job_scroll_label!r}"
    assert any("任务结束" in line for line in logs), "滚完应自己结束：" + str(logs)
    assert not ctl.stopped, "滚到底不该等用户点“停止”"
    assert elapsed < 3, f"滚完应立刻返回，实际 {elapsed:.2f}s"
    print(f"case_scroll_only OK 滚动 {ctx.scrolled} 耗时 {elapsed:.2f}s")


def case_rescroll():
    """“滚动”：从当前位置往下滚，不重新打开网址、不重新合并、也不回顶部。"""
    ctx = FakeContext(page_height=3000)
    install_fake(ctx)
    page = ctx.pages[0]
    page._y = 1000                     # 停在半中间：点滚动应该从这儿接着走
    page.title_text = "图集 3744"
    logs = []
    ctl = app.Controller()
    cfg = app.Config(url="https://a.com/long.html", speed=30000, settle=0,
                     page_mode="scroll", keep_login=True)

    app._rescroll_page(page, cfg, ctl, logs.append)

    assert ctx.gotos == [], f"重新滚动不应重新打开网址：{ctx.gotos}"
    # 只走了“当前位置 → 底部”这一段；若回到顶部再滚，这里会是 2140
    assert ctx.scrolled.get(1, 0) == 3000 - 860 - 1000, ctx.scrolled
    assert page._y == 3000 - 860, f"应停在底部，实际 {page._y}"
    assert any("重新滚动" in line for line in logs), logs
    assert any("已重新滚到底" in line for line in logs), logs
    assert any("「图集 3744」" in line for line in logs), f"日志要写明滚的是哪个标签页：{logs}"
    assert ctl.job_scroll_label == "", f"滚完要把目标标签页清掉：{ctl.job_scroll_label!r}"
    print(f"case_rescroll OK 滚动 {ctx.scrolled}")

    # 已经在底部：不硬滚，也不回顶部，只提示一句
    ctx2 = FakeContext(page_height=3000)
    install_fake(ctx2)
    pg2 = ctx2.pages[0]
    pg2._y = 3000 - 860
    pg2.title_text = "图集 3745"
    logs2 = []
    app._rescroll_page(pg2, cfg, app.Controller(), logs2.append)
    assert ctx2.scrolled.get(1, 0) == 0, ctx2.scrolled
    assert pg2._y == 3000 - 860, f"已经在底部就不该动它（更不该回顶部），实际 {pg2._y}"
    assert any("已经在最底部" in line for line in logs2), logs2
    assert any("「图集 3745」" in line for line in logs2), f"底部提示也要写明标签页：{logs2}"
    print("case_rescroll 已在底部 OK")


def case_rescroll_front_tab():
    """“重新滚动”滚窗口里正在看的那个标签页：手动开的新标签页也算，不看网址栏。"""
    ctx = FakeContext(page_height=3000)
    install_fake(ctx)
    old = ctx.pages[0]
    manual = ctx.new_page()
    manual.idx = 2

    # 有焦点的那页优先
    manual.focused = True
    assert app._front_page(ctx) is manual, "应滚有焦点的标签页"
    # 窗口不在前台时拿不到焦点，只看可见性（后台标签页是 hidden）
    manual.focused = False
    old.visible = "hidden"
    assert app._front_page(ctx) is manual, "应滚可见的那个标签页"
    # 全都没线索：认不出来就**不猜**（滚动只作用于当前标签页，宁可不动也别滚错页）
    manual.visible = "hidden"
    assert app._front_page(ctx) is None, "认不出当前标签页时要交白卷，不能退回上次任务那页"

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


def case_current_tab_only():
    """滚动只作用于**当前标签页**：认不准就不滚，滚的过程里人切走了就停。

    以前：标题对不上就退回“上次任务那页”，还会 `bring_to_front()` 把标签页切过去，
    现场看就是“滚动跑到别的标签页上去了”。
    """
    ctx = FakeContext(page_height=6000)
    install_fake(ctx)
    short = ctx.pages[0]
    short.title_text = "图集"
    full = ctx.new_page()
    full.idx = 2
    full.title_text = "图集 3744"

    titles = []
    orig = app._window_titles
    app._window_titles = lambda: list(titles)
    try:
        # 标题可能互为前缀：窗口标题是“图集 3744…”，不能被“图集”这页抢走
        titles[:] = ["图集 3744和另外 1 个页面 - 个人 - Microsoft Edge"]
        assert app._front_page(ctx) is full, "应认“图集 3744”，不是前缀相同的那页"
        titles[:] = ["图集 - 个人 - Microsoft Edge"]
        assert app._front_page(ctx) is short, "应认“图集”这页"
        # 都对不上（比如人开着一堆同名页）：交白卷，别猜
        titles[:] = ["别的页面 - 个人 - Microsoft Edge"]
        assert app._front_page(ctx) is None, "标题对不上就该返回 None"
        assert app._front_page(ctx, deep=False) is None, "浅查（旁路每半秒用）同样不猜"
        # 浏览器尾巴要认得出：Edge / Chrome 的“和另外 N 个页面 - 配置 - 浏览器名”
        assert app._tab_title_matches("图集 3744", "图集 3744 - 个人 - Microsoft Edge")
        assert app._tab_title_matches("图集 3744",
                                      "图集 3744和另外 3 个页面 - 个人 - Microsoft Edge")
        assert not app._tab_title_matches("图集", "图集 3744 - 个人 - Microsoft Edge"), \
            "前缀相同但不是同一页，不能算匹配"

        # 认不出当前标签页：不滚，只说明原因
        sess = app.BrowserSession(lambda *_: None, lambda *_: None)
        sess._ctx, sess._page = ctx, short
        logs = []
        sess._log = logs.append
        cfg = app.Config(url="https://a.com/long.html", speed=30000, settle=0,
                         page_mode="scroll", keep_login=True)
        msg = sess._rescroll_job(cfg, app.Controller())
        assert msg == "认不出当前标签页", msg
        assert ctx.scrolled == {}, f"认不出就不该动任何一页：{ctx.scrolled}"
        assert any("认不出浏览器当前是哪个标签页" in line for line in logs), logs

        # _TabWatch：人切走了才报变；认不出来（None）当作没变
        titles[:] = ["图集 3744 - 个人 - Microsoft Edge"]
        watch = app._TabWatch(ctx, full, every=0.0)
        assert watch.poll() is False, "还在同一页，别乱报"
        titles[:] = ["图集 - 个人 - Microsoft Edge"]
        assert watch.poll() is True, "切到别的标签页要报变"
        assert watch.poll() is True, "报过变就一直是 True（粘性）"
        titles[:] = ["别的页面 - 个人 - Microsoft Edge"]
        watch2 = app._TabWatch(ctx, full, every=0.0)
        assert watch2.poll() is False, "认不出来不算切走（不能因为一次读标题失败就停）"

        # 滚动循环里真的会停：滚轮模式在派发滚轮之前就查，所以一个像素都没动
        class Switched:
            """桩：一上来就“人已经切走了”。"""

            def __init__(self):
                self.said = False

            def poll(self):
                return True

            def why(self):
                return "你已经切到别的标签页了，这一页先停在原处"

            def stop_note(self, log):
                if not self.said:
                    self.said = True
                    log(self.why())

        ctx.scrolled.clear()
        logs2 = []
        cfg_wheel = app.Config(url="https://a.com/long.html", speed=1000, settle=0,
                               mode="wheel", page_mode="scroll")
        app._scroll_through(full, cfg_wheel, app.Controller(), logs2.append,
                            max_minutes=0.2, tab_watch=Switched())
        assert ctx.scrolled == {}, f"切页后不该再往下推：{ctx.scrolled}"
        assert any("切到别的标签页" in line for line in logs2), logs2
        print("case_current_tab_only OK 认得出 / 认不出 / 切页都按当前标签页来")
    finally:
        app._window_titles = orig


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


def case_side_scroll():
    """任务跑着的时候点“重新滚动”：借任务 tick 的空档滚另一个标签页。

    重点：不新开线程、不碰下载那页；暂停 / 调速在 0.15 秒内下发到页面里的滚动器。
    """
    ctx = FakeContext(page_height=6000)
    install_fake(ctx)
    job_page = ctx.pages[0]                 # 正被“合并”占用的那页
    job_page.visible = "hidden"
    front = ctx.new_page()                  # 用户正在看的那页
    front.idx = 2
    front.title_text = "图集 3744"
    front.focused = True
    front.visible = "visible"

    logs = []
    ctl = app.Controller()
    cfg = app.Config(url="https://fake.local/1.html", speed=500, settle=0,
                     page_mode="merge", keep_login=True)
    side = app.SideScroller(ctx, cfg, ctl, logs.append, job_page=job_page)
    side.min_gap = 0.01
    side.at_bottom_secs = 0.2
    ctl.pump = side.pump

    # 没点之前，泵什么都不做（绝不能自己去滚）
    side.pump()
    assert side.state == "idle" and not logs, logs

    assert ctl.request_side_scroll(cfg) is True
    assert ctl.request_side_scroll(cfg) is False, "一次只接一个请求，别叠着滚"
    for _ in range(400):
        ctl.pump()
        if side.state == "done":
            break
        time.sleep(0.01)

    assert side.state == "done", side.state
    assert front.smooth_stopped, "滚完要停掉页面里的 rAF，不能一直转"
    assert front.smooth_guard is True, \
        "滚完守卫要留着：空格是热键，下一按“接着滚”不能被浏览器当成翻页"
    assert ctx.scrolled.get(2, 0) >= 6000 - 860, f"前台那页该被滚到底：{ctx.scrolled}"
    assert ctx.scrolled.get(1, 0) == 0, f"下载那页一点都不能动：{ctx.scrolled}"
    assert any("旁路滚动" in line for line in logs), logs
    assert any("「图集 3744」" in line for line in logs), f"旁路日志要写明滚的是哪页：{logs}"
    assert ctl.side_scroll_label == "", f"滚完要把目标标签页清掉：{ctl.side_scroll_label!r}"
    print(f"case_side_scroll OK 滚动 {ctx.scrolled}")

    # ---- 暂停 / 调速要“立刻”生效（不用等任务跑完）----
    ctx2 = FakeContext(page_height=600000)   # 够长：一直停在“还没到底”的状态
    install_fake(ctx2)
    busy = ctx2.pages[0]
    busy.visible = "hidden"
    watch = ctx2.new_page()
    watch.idx = 2
    watch.title_text = "图集 3744"
    watch.focused = True
    watch.visible = "visible"

    ctl2 = app.Controller()
    ctl2.set_speed(800)
    side2 = app.SideScroller(ctx2, cfg, ctl2, lambda *_: None, job_page=busy)
    side2.min_gap = 0.01
    side2.at_bottom_secs = 999
    ctl2.pump = side2.pump
    ctl2.request_side_scroll(cfg)

    for _ in range(200):
        ctl2.pump()
        if side2.state == "running":
            break
        time.sleep(0.01)
    assert side2.state == "running", side2.state
    assert ctl2.scroll_target() == "「图集 3744」", \
        f"Controller 要能报出当前滚的标签页：{ctl2.scroll_target()!r}"

    ctl2.pause()
    time.sleep(0.02)
    ctl2.pump()
    assert watch.smooth_paused is True, "暂停要立刻下发到页面"
    assert watch.smooth_guard is True, "暂停了但还在滚这套流程里，空格守卫不能掉"
    ctl2.resume()
    time.sleep(0.02)
    ctl2.pump()
    assert watch.smooth_paused is False, "继续要立刻下发到页面"

    ctl2.set_speed(1234)
    time.sleep(0.02)
    ctl2.pump()
    assert watch.smooth_speed == 1234, f"调速要立刻下发：{watch.smooth_speed}"

    ctl2.stop()
    time.sleep(0.02)
    ctl2.pump()
    assert side2.state == "done" and watch.smooth_stopped, "停止要把它一起停住"
    print("case_side_scroll 实时暂停/调速 OK")


def case_side_scroll_second_round():
    """同一个任务里旁路滚完一遍后，再按一次空格 / 滚动还得能接上（2027-01-02 的卡死）。

    之前 pump 只认 state == "idle"，第一轮滚完 state 停在 "done"，第二个请求就一直
    留在 Controller._side 里没人取 → `side.pending()` 永远为 True → 合并任务收尾的
    `while side.pending()` 死等，整个任务停在“运行中”，自动续篇永远不触发。
    """
    ctx = FakeContext(page_height=6000)
    install_fake(ctx)
    job_page = ctx.pages[0]
    job_page.visible = "hidden"
    front = ctx.new_page()
    front.idx = 2
    front.title_text = "图集 3744"
    front.focused = True
    front.visible = "visible"

    logs = []
    ctl = app.Controller()
    cfg = app.Config(url="https://fake.local/1.html", speed=500, settle=0,
                     page_mode="merge", keep_login=True)
    side = app.SideScroller(ctx, cfg, ctl, logs.append, job_page=job_page)
    side.min_gap = 0.01
    side.at_bottom_secs = 0.2
    ctl.pump = side.pump

    def run_round():
        for _ in range(600):
            ctl.pump()
            if side.state == "done" and not ctl.has_side_scroll():
                return True
            time.sleep(0.01)
        return False

    assert ctl.request_side_scroll(cfg) is True
    assert run_round(), f"第一轮没滚完：{side.state}"
    first = ctx.scrolled.get(2, 0)
    assert first >= 6000 - 860, f"第一轮该滚到底：{first}"

    # 第一轮已经 done 了，再排第二个请求：必须被接走，不能永远留在 _side 里
    front._y = 0                       # 模拟人滚回上面再看一遍
    assert ctl.request_side_scroll(cfg) is True
    assert side.pending() is True, "排上的请求算 pending（收尾要等它）"
    time.sleep(0.02)                        # 泵自己有 min_gap 节流，等一拍再泵
    ctl.pump()
    assert ctl.has_side_scroll() is False, "done 之后 pump 也要把新请求取走（卡死就卡在这）"
    assert side.state in ("arming", "running"), f"第二轮要真的开滚：{side.state}"
    assert run_round(), f"第二轮没滚完：{side.state}"
    assert side.pending() is False, "两轮都滚完就该没有 pending，收尾不会死等"
    assert ctx.scrolled.get(2, 0) > first, f"第二轮要真的往下滚：{ctx.scrolled}"
    assert sum(1 for line in logs if "已滚到底" in line) >= 2, logs
    print(f"case_side_scroll_second_round OK 滚动 {ctx.scrolled}")


def case_side_scroll_guard():
    """旁路不去抢任务自己那页：两条指令对同一个 scrollY，页面会乱跳。"""
    ctx = FakeContext(page_height=3000)
    install_fake(ctx)
    only = ctx.pages[0]
    only.title_text = "任务页"
    logs = []
    ctl = app.Controller()
    cfg = app.Config(url="https://fake.local/1.html", speed=500, settle=0)
    side = app.SideScroller(ctx, cfg, ctl, logs.append, job_page=only)
    side.min_gap = 0.0

    ctl.request_side_scroll(cfg)
    side.pump()
    assert side.state == "done", side.state
    assert ctx.scrolled.get(1, 0) == 0, f"任务自己那页不能被旁路动：{ctx.scrolled}"
    assert any("正被任务" in line for line in logs), logs
    assert any("「任务页」" in line for line in logs), f"日志要写明是哪一页：{logs}"
    print("case_side_scroll_guard OK:", logs[-1])


def case_side_scroll_stop_on_switch():
    """旁路滚动也只听当前标签页：人切到别的页去了就停，别在后台偷偷往下推。"""
    ctx = FakeContext(page_height=600000)
    install_fake(ctx)
    job_page = ctx.pages[0]
    job_page.title_text = "任务页"
    front = ctx.new_page()
    front.idx = 2
    front.title_text = "图集 3744"

    titles = ["图集 3744 - 个人 - Microsoft Edge"]
    orig = app._window_titles
    app._window_titles = lambda: list(titles)
    try:
        cfg = app.Config(url="https://fake.local/1.html", speed=500, settle=0,
                         page_mode="merge", keep_login=True)
        ctl = app.Controller()
        logs = []
        side = app.SideScroller(ctx, cfg, ctl, logs.append, job_page=job_page)
        side.min_gap = 0.0
        side.at_bottom_secs = 999
        ctl.pump = side.pump

        ctl.request_side_scroll(cfg)
        for _ in range(200):
            ctl.pump()
            if side.state == "running":
                break
            time.sleep(0.01)
        assert side.state == "running", side.state
        assert side.page is front, "旁路该滚当前标签页"

        # 人切到任务那页去了：下一个空档就该收手
        titles[:] = ["任务页 - 个人 - Microsoft Edge"]
        side.watch.every = 0.0
        ctl.pump()
        assert side.state == "done", side.state
        assert front.smooth_stopped, "切走之后那页的 rAF 必须停掉"
        assert any("切到别的标签页" in line for line in logs), logs
        print("case_side_scroll_stop_on_switch OK:", logs[-1])

        # 认不出当前标签页：宁可不滚，也不能退回任务那页去
        ctx2 = FakeContext(page_height=3000)
        install_fake(ctx2)
        busy = ctx2.pages[0]
        busy.title_text = "任务页"
        other = ctx2.new_page()
        other.idx = 2
        other.title_text = "图集 3744"
        titles[:] = ["对不上的标题 - 个人 - Microsoft Edge"]
        ctl2 = app.Controller()
        logs2 = []
        side2 = app.SideScroller(ctx2, cfg, ctl2, logs2.append, job_page=busy)
        side2.min_gap = 0.0
        ctl2.request_side_scroll(cfg)
        side2.pump()
        assert side2.state == "done", side2.state
        assert ctx2.scrolled == {}, f"认不出当前页就一页都不该动：{ctx2.scrolled}"
        assert any("认不出浏览器当前是哪个标签页" in line for line in logs2), logs2
        print("case_side_scroll_stop_on_switch 认不出就不滚 OK")
    finally:
        app._window_titles = orig


def case_side_scroll_drain():
    """主任务收尾时旁路还没滚完：任务等它滚完才结束（这样暂停 / 调速还管用）。"""
    ctx = FakeContext(page_height=6000)
    install_fake(ctx)
    job_page = ctx.pages[0]
    job_page.visible = "hidden"
    front = ctx.new_page()
    front.idx = 2
    front.focused = True
    front.visible = "visible"

    cfg = app.Config(url="https://fake.local/1.html", speed=500, settle=0,
                     page_mode="scroll", keep_login=True)
    ctl = app.Controller()
    logs = []
    orig = app._run_job_body

    def fake_body(ctx_, page, cfg_, log_, ctl_, headless_):
        # 任务自己干完了，但“重新滚动”刚排上：收尾时不能把这页丢下不管
        ctl_.request_side_scroll(cfg_)
        return page

    app._run_job_body = fake_body
    try:
        app._run_job_on_page(ctx, job_page, cfg, logs.append, ctl)
    finally:
        app._run_job_body = orig

    assert ctx.scrolled.get(2, 0) >= 6000 - 860, f"收尾前该把旁路那页滚完：{ctx.scrolled}"
    assert ctl.pump is None, "任务结束后要把泵摘掉"
    assert any("收尾" in line for line in logs), logs
    print(f"case_side_scroll_drain OK 滚动 {ctx.scrolled}")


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


def case_right_click():
    """全局右键：只认“刚按下”那一下，按住不放 / 连点都不重复触发。"""
    class FakeUser32:
        val = 0

        def GetAsyncKeyState(self, vk):
            assert vk == app.RightClickWatcher.VK_RBUTTON
            return self.val

    w = app.RightClickWatcher()
    w._user32 = FakeUser32()
    user32 = w._user32

    assert not w.poll(), "没按右键不该触发"
    user32.val = 0x8000
    assert w.poll(), "刚按下要触发"
    assert not w.poll(), "一直按着不放不能重复触发"
    user32.val = 0
    assert not w.poll(), "松手本身不算"
    user32.val = 0x8000
    assert not w.poll(), "防抖期内再按不触发（%s 秒）" % app.RightClickWatcher.GAP
    w._last -= app.RightClickWatcher.GAP + 0.01      # 假装过了防抖期
    user32.val = 0
    w.poll()
    user32.val = 0x8000
    assert w.poll(), "过了防抖期再按要能触发"

    # 非 Windows / 拿不到 user32：功能自己关掉，poll 永远 False，不能抛
    w2 = app.RightClickWatcher()
    w2._user32 = None
    assert w2.available is False
    assert w2.poll() is False
    print("case_right_click OK")


def case_space_key():
    """空格监视器：盯的是 VK_SPACE，防抖比右键短，且和右键各管各的。"""
    class FakeUser32:
        val = 0
        asked = []

        def GetAsyncKeyState(self, vk):
            FakeUser32.asked.append(vk)
            return FakeUser32.val

    assert app.SpaceWatcher.VK_SPACE == 0x20
    assert app.SpaceWatcher.GAP < app.RightClickWatcher.GAP, \
        "暂停 / 继续是连按两下，防抖要比右键短"

    w = app.SpaceWatcher()
    w._user32 = FakeUser32()
    FakeUser32.val = 0x8000
    assert w.poll(), "空格刚按下要触发"
    assert 0x20 in FakeUser32.asked, "问的必须是 VK_SPACE"
    assert not w.poll(), "按住不放不能重复触发"

    # 两个键各管各的：右键那一路的边沿状态不该影响空格
    space2, right = app.SpaceWatcher(), app.RightClickWatcher()
    space2._user32 = right._user32 = FakeUser32()
    FakeUser32.val = 0x8000
    assert right.poll(), "右键先触发一次"
    assert space2.poll(), "右键按着，空格自己的第一次按下照样算"
    print("case_space_key OK")


def case_arrow_key():
    """方向键：← / → 各一个 KeyWatcher，按住不放只算一下（不会靠键盘重复变成连发）。"""
    assert (app.App.VK_LEFT, app.App.VK_RIGHT) == (0x25, 0x27), "← / → 的虚拟键码"
    assert app.App.ARROW_GAP < app.SpaceWatcher.GAP, \
        "← → 是连按跳档，防抖必须比空格还短"

    class FakeUser32:
        val = 0

        def GetAsyncKeyState(self, vk):
            return FakeUser32.val

    slow = app.KeyWatcher(app.App.VK_LEFT, app.App.ARROW_GAP)
    fast = app.KeyWatcher(app.App.VK_RIGHT, app.App.ARROW_GAP)
    slow._user32 = fast._user32 = FakeUser32()

    FakeUser32.val = 0x8000
    assert slow.poll(), "← 按下要算一下"
    assert fast.poll(), "同一个物理状态不影响 → 自己的第一次按下"
    assert not slow.poll(), "按住不放只算一次"
    assert not fast.poll(), "按住不放只算一次"
    print("case_arrow_key OK")


def case_space_guard():
    """空格守卫：热键管着这一页的时候，把空格从浏览器手里抢过来（不然一暂停就往下跳一屏）。

    四条硬要求：
    - **接管一页就装**（`_prep_page` / `_arm_space`），不能等到“开滚”才装：合并完
      第一次按空格开始滚，那一下要是在页面里没装守卫，浏览器先翻一屏（以前就是这毛病）；
    - 滚完 / 停止**不撤**守卫（空格是热键，下一按“接着滚”不能翻页）；
    - 暂停 / 调速那两次下发不能顺手把守卫撤掉；
    - 热键关掉才还给浏览器，而且滚轮模式（没有 rAF 滚动器）也得自己装。
    """
    ctx = FakeContext(page_height=6000)
    install_fake(ctx)
    page = ctx.pages[0]
    cfg = app.Config(url="https://fake.local/1.html", speed=500, settle=0)

    # 接管页面就装好：这之后按空格才开始滚，浏览器不该先翻一屏
    assert page.smooth_guard is None, "还没接过手的页面不该有守卫"
    app._prep_page(page, cfg)
    assert page.smooth_guard is True, "接管页面时就要装守卫（不等开滚）"

    app._smooth_set(page, paused=True)
    assert page.smooth_guard is True, "暂停时守卫不能掉（掉了一按空格又翻一屏）"
    app._smooth_set(page, paused=False, speed=900)
    assert page.smooth_guard is True, "调速也不能把守卫带掉"
    app._smooth_stop(page)
    assert page.smooth_guard is True, "停滚不撤守卫：下一按空格是热键，不是翻页"
    print("case_space_guard 接管 / 开关 OK")

    # 热键关掉：空格还给浏览器（不然关了开关那页永远翻不了页）
    off = app.Config(url="https://fake.local/1.html", space_pause=False)
    assert app._arm_space(page, off) is True and page.smooth_guard is False
    app._arm_space(page, cfg)
    assert page.smooth_guard is True
    print("case_space_guard 热键关掉就还回去 OK")

    # 滚轮版：页面里原本没有 __autoScroll，靠 _scroll_distance_wheel 现装（滚完不撤）
    ctx2 = FakeContext(page_height=60000)
    install_fake(ctx2)
    p2 = ctx2.pages[0]
    seen = []
    orig = p2.evaluate

    def spy(script, arg=None):
        out = orig(script, arg)
        if "S.guard = " in script:
            seen.append(p2.smooth_guard)
        return out

    p2.evaluate = spy
    cfg2 = app.Config(url="https://fake.local/1.html", speed=20000, distance=120, settle=0)
    app._scroll_distance_wheel(p2, cfg2, app.Controller(), 120)
    assert seen and seen[0] is True, f"开滚前要装守卫：{seen}"
    assert seen[-1] is True, f"滚完要留着守卫（热键还开着）：{seen}"
    print("case_space_guard 滚轮路径 OK", seen)

    # 页面里装不上（站点限制 / 页面在跳转）时不能抛异常，只当作没这回事
    class Dead:
        def evaluate(self, *a, **k):
            raise RuntimeError("boom")

    assert app._space_guard(Dead(), True) is False
    assert app._arm_space(Dead(), cfg) is False
    print("case_space_guard 装不上也不炸 OK")


def case_space_cold_start():
    """冷启动：守卫必须赶在用户第一下空格**之前**就在页面里。

    用户报的“第一下拦不到”就是这个：以前守卫只在开滚时开（`_scroll_through`），
    而“按空格开滚”那一下，按键和装守卫同时到，浏览器先翻了一屏。两条补救：
    - 开机探到桌面窗口还在，就推一次 arm（`arm_only` 里 `_attach_existing`）；
    - init script：换文档（下一页 / URL 递增 / goto）时新文档一出生就带着守卫，
      中间没有“等下一次 _prep_page”的空档。
    """
    ctx = FakeContext()
    install_fake(ctx)
    page = ctx.pages[0]
    cfg_on = app.Config(url="https://fake.local/1.html", space_pause=True)
    cfg_off = app.Config(url="https://fake.local/1.html", space_pause=False)

    assert app._arm_space(page, cfg_on) is True
    assert page.smooth_guard is True, "接管就开守卫"
    guard_scripts = [s for s in ctx.init_scripts if "guard = true" in s]
    assert guard_scripts, f"要挂到上下文上（用户自己新开的标签页才有守卫）：{ctx.init_scripts}"
    assert "__autoScroll" in guard_scripts[0]

    before = len(ctx.init_scripts)
    app._arm_space(page, cfg_on)
    app._arm_space(page, cfg_on)
    assert len(ctx.init_scripts) == before, "同一个开关状态只挂一份，别每页叠几十份"
    print("case_space_cold_start init script OK")

    # 热键关掉：当前文档还回去，新文档也得是“不拦”的样子，否则换一页又翻不了
    assert app._arm_space(page, cfg_off) is True
    assert page.smooth_guard is False
    assert "guard = false" in ctx.init_scripts[-1], ctx.init_scripts[-1]
    app._arm_space(page, cfg_off)
    assert "guard = false" in ctx.init_scripts[-1], "关着的时候还是只挂一份"
    print("case_space_cold_start 关掉后新文档也不拦 OK")

    # 再打开：补一份 guard=true，后挂的生效（不去拆旧的，Playwright 也拆不了）
    assert app._arm_space(page, cfg_on) is True
    assert page.smooth_guard is True
    assert "guard = true" in ctx.init_scripts[-1]
    print("case_space_cold_start 来回切开关 OK")


def case_single_instance():
    """同一台电脑只留一个窗口：两个实例会各拿一套空格热键、各连一个浏览器会话，
    按一下空格两边都动——看起来就像“改了没生效”，很难查。"""
    if not hasattr(app, "_claim_single_instance"):
        print("case_single_instance 跳过（非 Windows 实现）")
        return
    first = app._claim_single_instance()
    second = app._claim_single_instance()
    if first is False:
        print("case_single_instance 跳过（测试机已经有实例在跑）")
        return
    assert first is True
    assert second is False, "第二个实例必须被挡下来"
    # 放掉互斥量，别影响后面的用例 / 别把互斥量一直握着
    try:
        import ctypes
        if app._mutex_handle:
            ctypes.windll.kernel32.CloseHandle(app._mutex_handle)
            app._mutex_handle = None
    except Exception:
        pass
    print("case_single_instance OK")


def case_ctx_menu():
    """右键已经是“开始”了，浏览器自己的右键菜单不能再弹出来挡路。

    只在勾着“右键即开始”时装；装的时候要**同时**给当前文档和以后的新文档装
    （点“下一页”、URL 递增都会换文档，监听器会随旧文档消失）。
    """
    ctx = FakeContext()
    install_fake(ctx)
    log = []
    cfg = app.Config(url="https://fake.local/1.html", pages=2, distance=120, speed=8000,
                     settle=0, keep_login=True)
    assert cfg.right_click_start is True, "默认就勾着“右键即开始”"
    app.run_job(cfg, log.append, app.Controller(), headless=True)

    pages = [p for p in ctx.pages if p.idx in (1, 2)]
    assert pages, "至少打开过一页"
    for page in pages:
        assert page.ctx_menu_muted, f"第 {page.idx} 页没装上右键菜单守卫"
        assert any("__wbNoCtxMenu" in s for s in page.init_scripts), \
            f"第 {page.idx} 页没装 init script（换文档后守卫会丢）"
    print(f"case_ctx_menu 装上了 {len(pages)} 页")

    # 合并页回归：set_content（document.open）把监听器全摘掉，Window 对象和标记还在。
    # 这时必须能补回——不能因为“装过标记”就空转。
    merged = pages[0]
    assert getattr(merged, "ctx_menu_flagged", False), "合并页之前应该装过一次（标记还在）"
    merged.ctx_menu_muted = False            # 模拟 document.open 摘掉监听器
    app._prep_page(merged, cfg)              # set_content 之后走的就是这一步
    assert merged.ctx_menu_muted, "合并页被 set_content 之后补装没生效（右键菜单会重新弹）"
    print("case_ctx_menu 合并页被 set_content 之后能补回 OK")

    # 关掉“右键即开始”：右键不再是快捷键，菜单该照常弹
    ctx2 = FakeContext()
    install_fake(ctx2)
    cfg2 = app.Config(url="https://fake.local/1.html", pages=1, distance=120, speed=8000,
                      settle=0, keep_login=True, right_click_start=False)
    app.run_job(cfg2, lambda *_: None, app.Controller(), headless=True)
    for page in ctx2.pages:
        assert not page.ctx_menu_muted, "没勾“右键即开始”就不该屏蔽菜单"
        assert not any("__wbNoCtxMenu" in s for s in page.init_scripts), \
            "也不该装右键菜单的 init script（空格守卫的那份另算）"
    print("case_ctx_menu 开关关掉就不拦 OK")

    # 页面拿不到（已关掉 / 在跳转）时不能抛异常
    class Dead:
        def evaluate(self, *a, **k):
            raise RuntimeError("boom")

        def add_init_script(self, *a, **k):
            raise RuntimeError("boom")

    assert app._mute_context_menu(Dead()) is False
    print("case_ctx_menu 拿不到页面也不炸 OK")


def case_window_closed_while_idle():
    """空闲时窗口被关掉：is_connected()/pages 还报旧值，别当成还活着去 new_page。

    现场（2026-12-15 17:03）：上一批下完、窗口被关掉后再点“开始”，日志写“复用已打开的
    浏览器窗口”，紧接着 TargetClosedError: BrowserContext.new_page ... has been closed，
    任务报错、浏览器被丢弃，而不是自己重开一个。
    """
    cfg = app.Config(url="https://fake.local/1.html", pages=1, distance=300,
                     speed=3000, settle=0, keep_login=False)
    ctl = app.Controller()

    # 1) 缓存状态看着活着（is_connected=True、pages 非空），往返探测 cookies() 抛错 → 必须判死
    ctx = FakeContext()
    ctx.closed = True                      # 窗口已经没了，但 pages 列表还在（Playwright 缓存）
    stale_browser = types.SimpleNamespace(is_connected=lambda: True, close=lambda: None)
    logs = []
    sess = app.BrowserSession(logs.append, lambda *_: None)
    sess._ctx, sess._browser, sess._page = ctx, stale_browser, ctx.pages[0]
    sess._key = sess._key_for(cfg, False)
    assert sess._alive() is False, "往返探测失败（窗口没了）必须判死"

    # 2) 就算探测漏过去了、new_page 那一下才炸：要断开重开，不能把异常扔给任务
    class BoomCtx(FakeContext):
        def new_page(self):
            raise RuntimeError("BrowserContext.new_page: Target page, context or browser has been closed")

    boom = BoomCtx()
    fresh = FakeContext()
    fresh_browser = types.SimpleNamespace(is_connected=lambda: True, close=lambda: None)
    logs2 = []
    sess2 = app.BrowserSession(logs2.append, lambda *_: None)
    sess2._p = FakePlaywright(boom)
    sess2._ctx, sess2._browser, sess2._page = boom, stale_browser, boom.pages[0]
    sess2._key = sess2._key_for(cfg, False)

    real_launch = app._launch
    app._launch = lambda p, cfg_, log, headless: (fresh_browser, fresh, False, False)
    try:
        page = sess2._acquire(cfg, ctl, False)
    finally:
        app._launch = real_launch
    assert page is fresh.pages[0], "应该在新窗口里拿到页面"
    assert sess2._ctx is fresh and sess2._browser is fresh_browser, "旧连接要断开、换成新窗口"
    joined = "\n".join(logs2)
    assert "新标签页没开成" in joined and "重新打开一个" in joined, logs2
    assert "复用已打开的浏览器窗口" not in joined, "没复用成功就不该先写“复用”"
    print("case_window_closed_while_idle OK")


if __name__ == "__main__":
    case_basic()
    case_new_tab()
    case_js_mode()
    case_stop()
    case_stop_keeps_window()
    case_pause()
    case_pause_scroll_only()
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
    case_current_tab_only()
    case_rescroll_without_job()
    case_rescroll_no_window()
    case_side_scroll()
    case_side_scroll_second_round()
    case_side_scroll_guard()
    case_side_scroll_stop_on_switch()
    case_side_scroll_drain()
    case_mode_labels()
    case_keep_tabs()
    case_window_closed_while_idle()
    case_live_speed()
    case_right_click()
    case_space_key()
    case_space_guard()
    case_space_cold_start()
    case_single_instance()
    case_ctx_menu()
    case_arrow_key()
    print("\n全部逻辑用例通过")
