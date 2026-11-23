# -*- coding: utf-8 -*-
"""自动翻页 + 定距滚动（Windows / Python + Playwright + Tkinter）

用法：
    python app.py
依赖：
    pip install playwright
    python -m playwright install chromium   # 用 Edge / Chrome 时可跳过
"""

from __future__ import annotations

import json
import os
import queue
import re
import subprocess
import threading
import time
import tkinter as tk
from dataclasses import asdict, dataclass, fields, replace
from tkinter import messagebox, ttk
from urllib.request import urlopen

import merge
from browser_core import (
    _click_next,
    _goto,
    _scroll_through,
    _scroll_y,
    _set_bar,
    _smooth_install,
    _smooth_set,
    _smooth_start,
    _smooth_stop,
    _to_top,
    _use_smooth,
    _viewport_center,
    _window_metrics,
    paged_url,
    parse_paged_url,
)

APP_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(APP_DIR, "config.json")
PROFILE_DIR = os.path.join(APP_DIR, "browser-data")

SELECTOR_PRESETS = [
    "text=下一页",
    "text=下页",
    "text=Next",
    "a[rel=next]",
    "a:has-text('下一页')",
    "li.next a",
    ".next",
    ".pagination-next",
    "button:has-text('下一页')",
    "#pageNav a:has-text('下一页')",
]

PAGE_MODES = ["点击下一页", "URL 递增（_2 _3 …）", "合并成一页", "只滚动（滚到底）"]

# 滚动方式：脚本滚动走页面内 rAF，逐帧推进（实测无静止帧、速度方差最小）；
# 滚轮给“只认滚轮事件”的站点留着，代价是逐次派发、落地按帧，多少有阶梯感。
SCROLL_LABELS = {"js": "脚本滚动（平滑·推荐）", "wheel": "鼠标滚轮（兼容）"}

# 文章编号：网址末尾 `.html` 前的最后一串数字，可带 `_2` 这类分页后缀
#   https://www.nnao.cc/Articles/Content/3739.html    -> 头 ".../3739"，编号 3739
#   https://www.nnao.cc/Articles/Content/3739_2.html  -> 同样取 3739（_2 是页码，会丢掉）
_NUM_URL_RE = re.compile(r"^(.*?)(\d+)((?:_\d+)?\.html)$", re.IGNORECASE)


def pick_url_number(url: str) -> tuple[str, int, int] | None:
    """拆出网址里的文章编号：返回 (前缀, 编号, 数字位数)；不像 .../3739.html 就返回 None。

    位数是为了保留补零写法的宽度：0200.html +1 → 0201.html，而不是 201.html。
    """
    if not url:
        return None
    hit = _NUM_URL_RE.match(url.strip())
    if not hit:
        return None
    digits = hit.group(2)
    return hit.group(1), int(digits), len(digits)


def bump_url_number(url: str, step: int = 1) -> str | None:
    """把网址里的文章编号 +step，得到“下一篇”的地址；分页后缀 `_2` 一并丢掉（回到第一篇）。

    3739.html +1 → 3740.html；3739_2.html +1 → 3740.html；地址里没有编号则返回 None。
    """
    hit = pick_url_number(url)
    if hit is None:
        return None
    head, number, width = hit
    return f"{head}{number + step:0{width}d}.html"


# --------------------------------------------------------------------------- #
# 配置
# --------------------------------------------------------------------------- #
@dataclass
class Config:
    url: str = "https://example.com/"
    selector: str = "text=下一页"
    pages: int = 10
    distance: int = 3000
    speed: int = 500
    settle: float = 1.5
    mode: str = "js"             # js=脚本滚动（页面内 rAF，平滑）/ wheel=鼠标滚轮（兼容）
    page_mode: str = "click"     # click=点击下一页 / url=URL 递增（_2 _3）/ merge=合并成一页 / scroll=只滚动
    whole_first: bool = True     # 合并模式下，第 1 页若有整组图片地址就直接排一页，不再逐页翻
    browser: str = "msedge"      # msedge / chrome / chromium
    keep_login: bool = True
    reset_top: bool = True
    auto_next: bool = False      # 勾上后点“开始”先把网址里的文章编号 +1 再打开，即每次开始就是下一篇


def load_config() -> Config:
    cfg = Config()
    if not os.path.exists(CONFIG_PATH):
        return cfg
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        return cfg
    valid = {f.name for f in fields(Config)}
    for key, value in data.items():
        if key in valid and value is not None:
            setattr(cfg, key, value)
    return cfg


def save_config(cfg: Config) -> None:
    try:
        with open(CONFIG_PATH, "w", encoding="utf-8") as fh:
            json.dump(asdict(cfg), fh, ensure_ascii=False, indent=2)
    except Exception:
        pass


# --------------------------------------------------------------------------- #
# 运行控制：暂停 / 继续 / 停止
# --------------------------------------------------------------------------- #
class Controller:
    def __init__(self) -> None:
        self._run = threading.Event()
        self._run.set()
        self._stop = threading.Event()
        self._close = threading.Event()  # 让常驻会话放行（关程序 / 再点“开始”时置位；不关浏览器）
        self._done = threading.Event()   # 任务流程已跑完（浏览器窗口还在），UI 用它判断能否开下一个任务
        self._speed = 0                  # 0 = 未设置，用 cfg.speed；运行中 UI 会实时写入
        self._speed_lock = threading.Lock()

    def pause(self) -> None:
        self._run.clear()

    def resume(self) -> None:
        self._run.set()

    def stop(self) -> None:
        """停止任务，但浏览器窗口保留。"""
        self._stop.set()
        self._run.set()          # 暂停状态下也要放行，滚动循环才能退出

    def request_close(self) -> None:
        """停止任务，让等着的收尾逻辑放行（关闭程序 / 再点“开始”时用）。"""
        self._stop.set()
        self._run.set()
        self._close.set()

    def wait_close(self) -> None:
        """一次性任务（run_job）点“停止”后：窗口先留着，等到关闭请求再收尾。"""
        while not self._close.is_set():
            time.sleep(0.15)

    def mark_done(self) -> None:
        """任务流程结束（浏览器窗口仍然保留），新任务可以复用这个窗口了。"""
        self._done.set()

    def wait_done(self, timeout: float) -> bool:
        """等任务流程跑完；返回 False 表示超时。"""
        return self._done.wait(max(0.0, timeout))

    @property
    def running(self) -> bool:
        return self._run.is_set()

    @property
    def stopped(self) -> bool:
        return self._stop.is_set()

    @property
    def closing(self) -> bool:
        return self._close.is_set()

    # ---- 实时速度：UI 线程写，worker 线程每个滚动周期读 ----
    def set_speed(self, value: int) -> None:
        try:
            value = int(value)
        except (TypeError, ValueError):
            return
        if value <= 0:
            return
        with self._speed_lock:
            self._speed = value

    def speed_or(self, default: int) -> int:
        """取当前速度；没被 UI 改过就用配置里的值。"""
        with self._speed_lock:
            value = self._speed
        return int(value) if value > 0 else max(1, int(default))

    def sleep(self, seconds: float) -> bool:
        """可被暂停 / 停止打断的等待。返回 False 表示应当停止。"""
        end = time.time() + max(0.0, seconds)
        while True:
            if self._stop.is_set():
                return False
            if self._run.is_set():
                remain = end - time.time()
                if remain <= 0:
                    return True
                time.sleep(min(0.03, remain))
            else:
                self._run.wait(0.1)


# --------------------------------------------------------------------------- #
# 浏览器动作
# --------------------------------------------------------------------------- #
# 自己起浏览器用的进程参数：DETACHED_PROCESS（不挂在本程序的进程组里）
# + CREATE_NEW_PROCESS_GROUP，本程序退出后它照样活着。
_DETACHED_FLAGS = 0x00000008 | 0x00000200
_EXE_REL = {
    "msedge": r"Microsoft\Edge\Application\msedge.exe",
    "chrome": r"Google\Chrome\Application\chrome.exe",
}


def _browser_exe(p, cfg: Config):
    """浏览器可执行文件的绝对路径；找不到返回 None。"""
    if cfg.browser == "chromium":
        try:
            return p.chromium.executable_path
        except Exception:          # 测试里的假 chromium 没有这个属性
            return None
    rel = _EXE_REL.get(cfg.browser)
    if not rel:
        return None
    roots = [os.environ.get("ProgramFiles(x86)"), os.environ.get("ProgramFiles"),
             os.environ.get("LOCALAPPDATA")]
    for root in roots:
        if not root:
            continue
        path = os.path.join(root, rel)
        if os.path.exists(path):
            return path
    return None


def _devtools_endpoint(profile: str):
    """profile 里记的调试端口 → http 端点；窗口早关掉了的话这文件是旧值。"""
    try:
        with open(os.path.join(profile, "DevToolsActivePort"), "r", encoding="utf-8") as fh:
            port = (fh.readline() or "").strip()
    except Exception:
        return None
    return f"http://127.0.0.1:{port}" if port.isdigit() else None


def _browser_name(endpoint: str) -> str:
    """问一下这个端点上是哪个浏览器；连不上就返回空串。"""
    try:
        with urlopen(endpoint + "/json/version", timeout=1.5) as resp:
            return json.loads(resp.read().decode("utf-8", "ignore")).get("Browser", "") or ""
    except Exception:
        return ""


_INTERNAL_URL_PREFIXES = ("devtools://", "chrome://", "edge://", "chrome-extension://",
                          "chrome-untrusted://", "about:devtools")


def _cdp_pages(endpoint: str) -> list:
    """这个端点上有哪几个“能滚的”标签页。

    只查 CDP 的 HTTP 接口，不接管浏览器——程序刚启动时用它轻量问一句
    “上次那个窗口还在吗、里面还有页面吗”，不用为了看一眼把 Playwright 拉起来。
    合并页是我们 set_content 出来的，地址是 about:blank，也要算进来；
    浏览器自己的内部页（edge://newtab、同步确认对话框之类）不算。
    """
    if not endpoint:
        return []
    try:
        with urlopen(endpoint + "/json/list", timeout=1.0) as resp:
            data = json.loads(resp.read().decode("utf-8", "ignore"))
    except Exception:
        return []
    if not isinstance(data, list):
        return []
    pages = []
    for item in data:
        if not isinstance(item, dict) or item.get("type") != "page":
            continue
        url = str(item.get("url") or "")
        if url.startswith(_INTERNAL_URL_PREFIXES):
            continue
        pages.append(item)
    return pages


def existing_page_count() -> int:
    """桌面上那个常驻浏览器窗口里还有几个可滚的网页；没有窗口就是 0。"""
    endpoint = _devtools_endpoint(PROFILE_DIR)
    if not endpoint or not _browser_name(endpoint):
        return 0
    return len(_cdp_pages(endpoint))


def _endpoint_usable(endpoint, cfg: Config) -> bool:
    """这个端点上还活着一个“同款”浏览器吗？"""
    if not endpoint:
        return False
    name = _browser_name(endpoint)
    if not name:
        return False
    if cfg.browser == "msedge":
        return "Edg/" in name
    if cfg.browser == "chrome":
        return "Chrome/" in name and "Edg/" not in name
    return True                      # 自带内核：认不出就认了


def _spawn_browser(exe: str, profile: str, log):
    """起一个独立进程的浏览器，返回它的 CDP 端点；起不来返回 None。"""
    os.makedirs(profile, exist_ok=True)
    stale = _devtools_endpoint(profile)
    # --start-maximized：合并页要整屏看，可视高度 = 屏幕可用高度。
    # --remote-debugging-port=0：让系统分配端口，启动后写进 profile 里的 DevToolsActivePort。
    # --disable-sync：新配置第一次启动会弹“同步确认”标签页，挡在真正的页面前面很碍事。
    args = [exe, "--remote-debugging-port=0", f"--user-data-dir={profile}",
            "--no-first-run", "--no-default-browser-check", "--start-maximized",
            "--disable-sync"]
    log(f"启动浏览器：{os.path.basename(exe)}（独立进程，关程序不会带走它）")
    try:
        subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, close_fds=True,
                         creationflags=_DETACHED_FLAGS)
    except Exception as exc:
        log(f"启动浏览器失败：{exc.__class__.__name__}")
        return None

    deadline = time.time() + 25
    while time.time() < deadline:
        endpoint = _devtools_endpoint(profile)
        if endpoint and endpoint != stale and _browser_name(endpoint):
            return endpoint
        time.sleep(0.2)
    return None


def _close_endpoint(p, endpoint: str, log) -> None:
    """关掉残留的、但和当前设置不一致的浏览器（不然它占着 profile 目录，新进程起不来）。"""
    try:
        browser = p.chromium.connect_over_cdp(endpoint)
        browser.new_browser_cdp_session().send("Browser.close")
        log("关掉了一个设置已经对不上的旧浏览器窗口")
    except Exception:
        pass
    deadline = time.time() + 6
    while time.time() < deadline and _browser_name(endpoint):
        time.sleep(0.2)


def _launch_detached(p, cfg: Config, log):
    """自己起浏览器、再用 CDP 接管。做不到就返回 None，调用方走 Playwright 老路。"""
    if not hasattr(p.chromium, "connect_over_cdp"):
        return None                   # 测试里的假 chromium：走老路
    exe = _browser_exe(p, cfg)
    if not exe:
        return None

    endpoint = _devtools_endpoint(PROFILE_DIR)
    reused = _endpoint_usable(endpoint, cfg)
    if reused:
        log("接着用上次留下的浏览器窗口（关闭程序时它没被关掉，标签页都还在）")
    else:
        if endpoint and _browser_name(endpoint):
            # 有窗口活着但不是当前选的那个浏览器（期间改过设置）：先关掉它
            _close_endpoint(p, endpoint, log)
        endpoint = _spawn_browser(exe, PROFILE_DIR, log)
        if not endpoint:
            log("等不到浏览器的调试端口，改用 Playwright 自带内核（关程序时窗口会一起关掉）")
            return None

    try:
        browser = p.chromium.connect_over_cdp(endpoint)
    except Exception as exc:
        detail = str(exc).splitlines()[0] if str(exc) else exc.__class__.__name__
        log(f"接管浏览器失败：{detail}，改用 Playwright 自带内核")
        return None

    ctx = browser.contexts[0] if browser.contexts else browser.new_context()
    if not cfg.keep_login:
        # 不勾“记住登录状态”：窗口是长期复用的，每个任务开始前把 Cookie 清掉，
        # 否则登录态会从上一个任务带到这一个（和以前“每次开干净会话”效果一致）。
        try:
            ctx.clear_cookies()
        except Exception:
            pass
    return browser, ctx, False, reused


def _launch(p, cfg: Config, log, headless: bool):
    """返回 (browser, context, owned, reused)。

    owned=True：浏览器由 Playwright 直接起的，窗口跟本程序同生共死
    （headless、找不到浏览器、接管失败时走这条）；
    owned=False：浏览器是我们另起的独立进程，关程序只是断开连接、窗口留在桌面上——
    “关程序不关浏览器”就靠这条。
    reused=True：这次接的是上次没关掉的那个窗口，里面的标签页要留着别动。
    """
    if not headless:
        attached = _launch_detached(p, cfg, log)
        if attached is not None:
            return attached

    # 兜底：Playwright 自己起浏览器。
    # chromium_sandbox=True 让 Playwright 不再带 --no-sandbox，
    # 否则 Edge/Chrome 顶部会弹出“你使用的是不受支持的命令行标志”的提示条。
    #
    # no_viewport=True：不再把视口写死成 1280×860。
    # 写死视口时，页面永远按 1280×860 排版：窗口比它宽，右侧空一大块（看着像没居中）；
    # 窗口比它矮（笔记本 125%/150% 缩放后很常见），底部直接被切掉——合并页的图就被“截断”了。
    # 改成跟随真实窗口后，可视区域 = 浏览器窗口大小，图片按窗口宽度重新居中。
    common = dict(headless=headless, chromium_sandbox=True)
    if cfg.browser in ("msedge", "chrome"):
        common["channel"] = cfg.browser

    if cfg.keep_login:
        os.makedirs(PROFILE_DIR, exist_ok=True)
        log(f"使用本地浏览器配置（保留登录状态）：{PROFILE_DIR}")
        ctx = p.chromium.launch_persistent_context(PROFILE_DIR, no_viewport=True, **common)
        return None, ctx, True, False

    # no_viewport 只能给 context（持久化时是 launch_persistent_context 的参数）
    browser = p.chromium.launch(**common)
    ctx = browser.new_context(no_viewport=True)
    return browser, ctx, True, False


def _pick_page(ctx):
    """挑一个普通网页当工作页。

    Edge 自带的 edge://sync-confirmation-dialog 之类内部页也算一个 tab，
    拿 pages[0] 有可能正好是它，所以先找 http(s) 的。
    """
    for page in ctx.pages:
        try:
            url = page.url or ""
        except Exception:
            continue
        if url.startswith(("http://", "https://")):
            return page
    return ctx.pages[0] if ctx.pages else ctx.new_page()


VISIBILITY_JS = "() => [document.visibilityState, document.hasFocus()]"


def _window_titles() -> list:
    """所有浏览器窗口的标题。

    Edge / Chrome 的标题栏就是“活动标签页的标题 - 配置 - 浏览器名”，
    跟窗口有没有焦点无关，所以拿它认“人正在看哪个标签页”最稳。
    Electron 程序（VS Code、本程序自己）也用 Chrome_WidgetWin_1 这个窗口类，
    所以还要按进程名筛一遍，免得把别的程序的标题当成标签页标题。
    """
    if os.name != "nt":
        return []
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
        user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        user32.IsWindowVisible.argtypes = [wintypes.HWND]
        user32.EnumWindows.argtypes = [ctypes.c_void_p, wintypes.LPARAM]
        user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND,
                                                    ctypes.POINTER(wintypes.DWORD)]
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)
        ]
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    except Exception:
        return []

    browser_exes = {"msedge.exe", "chrome.exe", "chromium.exe"}
    titles: list = []

    def _exe_of(pid: int) -> str:
        handle = kernel32.OpenProcess(0x1000, False, pid)   # QUERY_LIMITED_INFORMATION
        if not handle:
            return ""
        try:
            size = wintypes.DWORD(1024)
            buf = ctypes.create_unicode_buffer(1024)
            if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                return os.path.basename(buf.value).lower()
        finally:
            kernel32.CloseHandle(handle)
        return ""

    def _visit(hwnd, _lparam):
        try:
            if not user32.IsWindowVisible(hwnd):
                return True
            cls = ctypes.create_unicode_buffer(64)
            user32.GetClassNameW(hwnd, cls, 64)
            if cls.value != "Chrome_WidgetWin_1":      # 只要浏览器窗口，别的控件跳过
                return True
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if _exe_of(pid.value) not in browser_exes:
                return True                            # Electron / 别的程序，跳过
            size = user32.GetWindowTextLengthW(hwnd)
            if size <= 0:
                return True
            buf = ctypes.create_unicode_buffer(size + 1)
            user32.GetWindowTextW(hwnd, buf, size + 1)
            titles.append(buf.value)
        except Exception:
            pass
        return True

    try:
        user32.EnumWindows(ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND,
                                              wintypes.LPARAM)(_visit), 0)
    except Exception:
        return []
    return titles


def _page_title(page) -> str:
    try:
        return (page.title() or "").strip()
    except Exception:
        return ""


def _page_state(page):
    """读一页的 [visibilityState, hasFocus]。

    Playwright 接管浏览器时会打开“焦点模拟”（hasFocus() 恒为真），
    先临时关掉再读、读完恢复，才拿得到真值。
    """
    cdp = None
    try:
        cdp = page.context.new_cdp_session(page)
        cdp.send("Emulation.setFocusEmulationEnabled", {"enabled": False})
    except Exception:
        cdp = None
    try:
        state = page.evaluate(VISIBILITY_JS)
    except Exception:
        state = None
    finally:
        if cdp is not None:
            try:
                cdp.send("Emulation.setFocusEmulationEnabled", {"enabled": True})
                cdp.detach()
            except Exception:
                pass
    if isinstance(state, (list, tuple)) and len(state) >= 2:
        return state
    return None


def _front_page(ctx, fallback=None):
    """挑窗口里“人正在看”的那个标签页。

    “重新滚动”滚的是当前这一页，而不是上次任务留下的 page：用户手动开的新标签页
    （或在别的标签页里翻到别处）也该能被滚到。判断顺序：

    1. 窗口标题：标题栏里就是活动标签页的标题，跟窗口有没有焦点无关（最可靠）；
    2. 焦点兜底：Playwright 默认伪装 hasFocus()，临时关掉后只有活动标签页是真的；
    3. 还是认不出来就退回 fallback（上次任务那页），至少滚的是个活页面。
    """
    if ctx is None:
        return fallback
    try:
        pages = [pg for pg in ctx.pages if _page_alive(pg)]
    except Exception:
        pages = []
    if not pages:
        return fallback if _page_alive(fallback) else None

    titles = _window_titles()
    if titles:
        hit, hit_len = None, 0
        for page in reversed(pages):      # 标题撞车时优先新开的那个
            title = _page_title(page)
            # 标题可能互相是前缀（“图集” / “图集 2”），取匹配得最长的那个
            if title and len(title) > hit_len and any(w.startswith(title) for w in titles):
                hit, hit_len = page, len(title)
        if hit is not None:
            return hit

    visible = []
    for page in reversed(pages):          # 后开的标签页优先
        state = _page_state(page)
        if not state:
            continue
        if state[1]:                      # hasFocus()：真有焦点的那个
            return page
        if state[0] == "visible":
            visible.append(page)
    if len(visible) == 1:                 # 只有一页是可见的才敢认（Edge 常把全部报成 visible）
        return visible[0]
    if fallback is not None and _page_alive(fallback):
        return fallback
    return pages[-1]


def _maximize(ctx, page, log=None) -> None:
    """把浏览器窗口最大化，让可视区域拿到屏幕可用高度（合并页整屏看图用）。"""
    try:
        cdp = ctx.new_cdp_session(page)
        win = cdp.send("Browser.getWindowForTarget")["windowId"]
        cdp.send(
            "Browser.setWindowBounds",
            {"windowId": win, "bounds": {"windowState": "maximized"}},
        )
        try:
            cdp.detach()
        except Exception:
            pass
    except Exception:
        return
    if log:
        log("浏览器窗口已最大化（页面按真实窗口大小排版，不再固定 1280×860）")


def _run_scroll(page, cfg: Config, ctl: Controller, log) -> None:
    """只滚动当前页：打开网址 → 一路滚到底，不翻页、不合并、不改写页面。

    就是“帮我把这页滚一遍”：懒加载的图会随滚动加载出来，滚到底就停。
    适合长文章 / 长图 / 无限下拉，又不想让程序动页面结构的站点。
    """
    log(f"只滚动模式：打开 {cfg.url}")
    state: dict = {}
    if not _goto(page, cfg.url, cfg, ctl, log, state):
        return
    if ctl.stopped:
        return

    log("不翻页、不改动页面，直接滚到底（一直滚到没有新内容为止）")
    view = _window_metrics(page)
    height = _page_height(page)
    size_note = f"，可视区域 {view[0]}×{view[1]}" if view else ""
    log(f"页面高度 {height}px{size_note}")
    if height:
        secs = round(height / max(1, int(cfg.speed)), 1) or 0.1
        log(f"按 {cfg.speed}px/s 滚到底约需 {secs} 秒；运行中拖“拖动调速”可随时加减")
    log("开始滚动，可用“暂停/停止”随时中断")

    # 上限放宽到 60 分钟：无限下拉的页面高度会长，20 分钟容易半路停
    _scroll_through(page, cfg, ctl, log, max_minutes=60.0, follow_pending=True)
    if ctl.stopped:
        return
    final = _page_height(page)
    if final and final != height:
        log(f"已滚到底：页面高度从 {height}px 增长到 {final}px（懒加载内容已展开）")
    else:
        log(f"已滚到底：页面高度 {final or height}px")


def _rescroll_page(page, cfg: Config, ctl: Controller, log) -> None:
    """“再滚一遍”：不重新抓取、不重新合并，只把这一页从头滚到底。

    page 由调用方决定：现在的“重新滚动”给的是窗口里正在看的那个标签页
    （见 _front_page），所以网址栏填什么都不影响它滚哪一页。
    """
    try:
        page.bring_to_front()
    except Exception:
        pass
    try:
        bar = str(page.evaluate(
            "() => { const el = document.getElementById('merged-bar');"
            " return el ? el.textContent : ''; }"
        ) or "")
    except Exception:
        bar = ""

    log("重新滚动：回到顶部，按当前“滚动速度”把这一页再滚一遍")
    _to_top(page)
    if not ctl.sleep(0.3):
        return
    _scroll_through(page, cfg, ctl, log, max_minutes=60.0, follow_pending=True)
    if bar:
        _set_bar(page, bar)          # 恢复合并页左下角的“已合并 N 页 · M 张图”
    if not ctl.stopped:
        log("已重新滚到底：想再看一遍就再点“重新滚动”")


def _page_height(page) -> int:
    try:
        return int(page.evaluate("() => document.documentElement.scrollHeight") or 0)
    except Exception:
        return 0


def _process_page(page, cfg: Config, ctl: Controller, log, n: int, total: int) -> None:
    log(f"—— 第 {n}/{total} 页，滚动 {cfg.distance}px（{cfg.speed}px/s）——")
    if cfg.reset_top:
        _to_top(page)
        ctl.sleep(0.15)

    start_y = _scroll_y(page)
    scroll_page(page, cfg, ctl)
    if ctl.stopped:
        return

    moved = _scroll_y(page) - start_y
    if cfg.distance >= 200 and moved <= 1:
        log("提示：页面几乎没有滚动。若站点内层容器在滚动，可把“滚动方式”改成 js")


def scroll_page(page, cfg: Config, ctl: Controller) -> None:
    """把当前页向下滚动 cfg.distance 像素，速度 cfg.speed 像素/秒（可运行中改）。"""
    distance = max(0, int(cfg.distance))
    if distance <= 0:
        return
    if _use_smooth(cfg) and _smooth_install(page):
        _scroll_distance_js(page, cfg, ctl, distance)
    else:
        _scroll_distance_wheel(page, cfg, ctl, distance)


def _scroll_distance_js(page, cfg: Config, ctl: Controller, distance: int) -> None:
    """滚动固定距离（翻页模式用）：rAF 推进，到距离自动停，不会多滚。"""
    start_y = _scroll_y(page)
    speed = ctl.speed_or(cfg.speed)
    if not _smooth_start(page, speed, distance):
        _scroll_distance_wheel(page, cfg, ctl, distance)
        return

    deadline = time.time() + max(15.0, distance / max(1, speed) * 4 + 5)
    paused = False
    moved = 0.0
    try:
        while not ctl.stopped:
            # 同 _scroll_through_js：不能用 ctl.sleep()，否则暂停期间没法下发暂停
            if not ctl.running:                  # 暂停：不消耗距离，等继续
                if not paused:
                    _smooth_set(page, paused=True)
                    paused = True
                time.sleep(0.05)
                continue
            if paused:
                _smooth_set(page, paused=False)
                paused = False

            live = ctl.speed_or(cfg.speed)
            if live != speed:                    # 运行中调速：剩余距离按新速度重算时限
                speed = live
                _smooth_set(page, speed=speed)
                deadline = time.time() + max(15.0, (distance - moved) / max(1, speed) * 4 + 5)

            moved = _scroll_y(page) - start_y
            if moved >= distance - 1:
                return
            if time.time() > deadline:
                return
            time.sleep(0.05)
    finally:
        _smooth_stop(page)


def _scroll_distance_wheel(page, cfg: Config, ctl: Controller, distance: int) -> None:
    """滚轮版：按经过时间累计应走的距离，定时派发一批滚轮。"""
    page.mouse.move(*_viewport_center(page))
    tick = 0.05
    done = 0
    acc = 0.0
    last = time.monotonic()

    while done < distance:
        if ctl.stopped:
            return
        if not ctl.running:
            ctl.sleep(tick)
            last = time.monotonic()
            acc = 0.0
            continue

        speed = ctl.speed_or(cfg.speed)
        now = time.monotonic()
        acc += speed * max(0.0, min(0.25, now - last))
        last = now
        delta = min(int(acc), distance - done)
        if delta <= 0:
            ctl.sleep(0.01)
            continue
        acc -= delta
        try:
            page.mouse.wheel(0, delta)
        except Exception:
            return                       # 页面正在跳转时可能失败，交给外层判断
        done += delta
        if not ctl.sleep(tick):
            return


# --------------------------------------------------------------------------- #
# 任务主流程
# --------------------------------------------------------------------------- #
def _run_job_on_page(ctx, page, cfg: Config, log, ctl: Controller,
                     headless: bool = False):
    """在已经打开的页面上跑一遍完整流程，返回最终停留的页面。

    “怎么来的浏览器、跑完关不关”不在这里决定：一次性 run_job 和常驻的
    BrowserSession 共用这一份流程，所以这里只碰 ctx / page。

    合并 / 只滚动跑完就直接返回（任务自己结束）：浏览器是常驻的，页面留在窗口里
    不关，再看一遍由界面上“重新滚动”另排一个任务来做。
    """
    if not headless and cfg.page_mode == "merge":
        _maximize(ctx, page, log)     # 合并页要整屏看，可视高度 = 屏幕可用高度
    total = max(1, int(cfg.pages))
    state: dict = {}

    if cfg.page_mode == "scroll":
        _run_scroll(page, cfg, ctl, log)
        if not ctl.stopped:
            log("只滚动任务结束：页面滚到底就停在原处，窗口不关；要再看一遍点“重新滚动”，"
                "要下一篇就点“开始”（新标签页打开，这页留着）")
        return page

    if cfg.page_mode == "merge":
        merge.run_merge(page, ctx, cfg, ctl, log)
        if not ctl.stopped:
            log("合并任务结束：停在页面顶部，不再自动滚动，窗口不关；要按当前速度看一遍点“重新滚动”，"
                "要下一篇就点“开始”（新标签页打开，这页留着）")
        return page

    if cfg.page_mode == "url":
        parsed = parse_paged_url(cfg.url)
        if parsed is None:
            log("URL 递增模式只支持 .../xxx.html 或 .../xxx_2.html 这类地址（不支持带 ? 参数的链接）")
            return page
        start = parsed[1]
        last = start + total - 1
        log(f"URL 递增模式：第 {start} → {last} 页")
        for n, index in enumerate(range(start, last + 1), start=1):
            if ctl.stopped:
                break
            target = paged_url(cfg.url, index)
            log(f"打开：{target}")
            if not _goto(page, target, cfg, ctl, log, state):
                break
            _process_page(page, cfg, ctl, log, n, total)
        return page

    log(f"打开：{cfg.url}")
    if not _goto(page, cfg.url, cfg, ctl, log, state):
        return page
    for n in range(1, total + 1):
        if ctl.stopped:
            break
        _process_page(page, cfg, ctl, log, n, total)
        if ctl.stopped:
            break
        if n < total:
            page = _click_next(ctx, page, cfg, ctl, log)
            if page is None:
                log("未能继续翻页，任务提前结束")
                break
            if not ctl.sleep(max(0.0, float(cfg.settle))):
                break
    return page


def run_job(cfg: Config, log, ctl: Controller, headless: bool = False) -> None:
    """跑一次任务，浏览器随任务启停（命令行 / 测试用）。

    界面走的是下面常驻的 BrowserSession：窗口只开一次，反复点“开始”不再新开。
    这里跑完只断开连接；浏览器是独立进程的话窗口会留在桌面上，headless /
    兜底走 Playwright 直起的那条则随进程一起结束。
    """
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        log("未安装 Playwright。请运行“安装依赖.bat”，或执行：pip install playwright")
        return

    ctx = browser = None
    with sync_playwright() as p:
        try:
            browser, ctx, _owned, _reused = _launch(p, cfg, log, headless)
        except Exception as exc:
            _explain_launch_error(exc, log)
            return

        try:
            page = _pick_page(ctx)
            _run_job_on_page(ctx, page, cfg, log, ctl, headless)
        finally:
            # 点“停止”后窗口留给用户看一眼；正常跑完（含合并 / 只滚动）直接收尾。
            if not headless and ctl.stopped:
                ctl.wait_close()
            ctl.mark_done()
            try:
                if browser is not None:
                    browser.close()      # CDP 接管的浏览器：这里只是断开，窗口不会关
                elif ctx is not None:
                    ctx.close()
            except Exception:
                pass


def _explain_launch_error(exc: Exception, log) -> None:
    """启动浏览器的失败原因翻译成人话（两个入口共用）。"""
    detail = str(exc).splitlines()[0] if str(exc) else exc.__class__.__name__
    log(f"启动浏览器失败：{detail}")
    if "already in use" in detail or "ProcessSingleton" in detail or "user data directory" in detail:
        log("提示：browser-data 配置目录被占用。请关掉已打开的调试浏览器窗口，或取消勾选“记住登录状态”")
    else:
        log("提示：确认已安装 Microsoft Edge（或把“浏览器”改成 chromium 并执行 playwright install chromium）")


def _page_alive(page) -> bool:
    """标签页还在不在（被手动关掉 / 窗口没了都算不在）。"""
    try:
        return not page.is_closed()
    except Exception:
        return False


# --------------------------------------------------------------------------- #
# 常驻浏览器：整个程序只开一个窗口
# --------------------------------------------------------------------------- #
class BrowserSession:
    """一个进程里只保留一个浏览器窗口，后续任务都复用它。

    为什么非得单开一个线程：Playwright 的 sync API 把事件循环绑在创建它的线程上，
    Browser / Context / Page 都只能在那个线程里用。所以浏览器在这儿创建、在这儿用、
    在这儿关，UI 线程只通过 submit() 把任务丢进队列——这样窗口能跨任务活着，
    也不会出现“对象被别的线程用坏”的问题。

    复用规则：
    - 浏览器还没开 / 用户手动把窗口关了 / 换了浏览器或“记住登录状态” → 重新启动一个；
    - 否则在同一窗口里开一个新标签页跑任务，上一篇留在标签栏里不关（可以对照片）；
      攒到上限就关掉最老的几个，免得几十个页面一起吃内存。
    - 关程序不关浏览器：浏览器是独立进程（CDP 接管），程序退出只是断开连接，
      窗口留在桌面上；下次启动程序会接着用这个窗口，原标签页都还在。
    """

    # 最多保留几个历史标签页：每页 100+ 张图，留太多会把内存吃满
    MAX_KEPT_PAGES = 6

    def __init__(self, log, on_finish) -> None:
        self._log = log
        self._on_finish = on_finish     # 任务结束回调：on_finish(msg, can_rescroll)
        self._jobs: queue.Queue = queue.Queue()
        self._thread: threading.Thread | None = None
        self._start_lock = threading.Lock()
        self._p = None
        self._browser = None
        self._ctx = None
        self._key: tuple | None = None
        self._page = None
        self._owned = False            # True = 浏览器由 Playwright 直起（窗口随程序退出）
        self._kept: list = []          # 留在标签栏里的历史页面（只用于控制数量）
        self._launch_failed = False

    # ---------------------------- UI 线程 ---------------------------- #
    @property
    def thread(self) -> threading.Thread | None:
        return self._thread

    def submit(self, cfg: Config, ctl: Controller, headless: bool = False,
               rescroll: bool = False) -> None:
        """排一个任务进去；浏览器线程还没起来就先起来。

        rescroll=True：不在新页面里重跑流程，只把窗口里当前那页再滚一遍。
        """
        self._ensure_thread()
        self._jobs.put((cfg, ctl, headless, rescroll))

    def shutdown(self, timeout: float = 4.0) -> None:
        """关掉程序时用：让线程收尾。

        浏览器是自己起的独立进程，这里只是断开连接，窗口留在桌面上不关——
        下次启动程序还能接着用这个窗口（标签页都在）。
        """
        if self._thread is None or not self._thread.is_alive():
            return
        self._jobs.put(None)
        self._thread.join(timeout=max(0.0, timeout))

    def _ensure_thread(self) -> None:
        with self._start_lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._thread = threading.Thread(target=self._main, name="browser-session", daemon=True)
            self._thread.start()

    # ---------------------------- 浏览器线程 ---------------------------- #
    def _main(self) -> None:
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            self._log("未安装 Playwright。请运行“安装依赖.bat”，或执行：pip install playwright")
            self._launch_failed = True
            while True:
                job = self._jobs.get()
                if job is None:
                    return
                job[1].mark_done()
                self._on_finish("无法启动浏览器")
            return

        with sync_playwright() as p:
            self._p = p
            while True:
                job = self._jobs.get()
                if job is None:
                    break
                cfg, ctl, headless, rescroll = job
                msg = "完成"
                can_rescroll = False
                try:
                    if rescroll:
                        msg = self._rescroll_job(cfg, ctl)
                        can_rescroll = not ctl.stopped
                    else:
                        page = self._acquire(cfg, ctl, headless)
                        self._page = _run_job_on_page(
                            self._ctx, page, cfg, self._log, ctl, headless
                        )
                        # 窗口里只要还留着页面就能再滚一遍：合并 / 只滚动 / 翻页都一样。
                        # “重新滚动”滚的是当前正在看的标签页（手动开的也算），所以不再
                        # 只在 merge / scroll 跑完后才亮起
                        can_rescroll = (not headless) and self._alive()
                        if can_rescroll and not ctl.stopped:
                            msg = "完成 · 页面留在窗口里"
                except Exception as exc:                      # noqa: BLE001
                    detail = str(exc).splitlines()[0] if str(exc) else exc.__class__.__name__
                    self._log(f"运行出错：{exc.__class__.__name__}: {detail}")
                    msg = "出错（详见日志）"
                    if not self._alive():
                        self._drop_browser("浏览器已断开")
                finally:
                    ctl.mark_done()
                if ctl.stopped:
                    continue        # 停止时界面已更新，不要再发“完成”把状态栏盖掉
                self._on_finish(msg, can_rescroll)
            self._close_browser()    # 只是断开连接：浏览器窗口留着（关程序不关浏览器）

    def _attach_existing(self, cfg: Config) -> bool:
        """接上桌面上还开着的那个浏览器窗口（只接管，不新起进程、不新开标签页）。

        “重新滚动”跟任务解耦以后，程序刚打开、还没跑过任何任务时也得能用：
        这时 _ctx 还是空的，但桌面上那个窗口可能留着上次的页面，接上就能滚。
        这里刻意不启动浏览器——空窗口没东西可滚，起了反而突兀。
        """
        if self._ctx is not None:
            if self._alive():
                return True
            self._close_browser()      # 旧连接已经废了，丢掉重接
        endpoint = _devtools_endpoint(PROFILE_DIR)
        if not endpoint or not _browser_name(endpoint):
            return False               # 桌面上没有活着的窗口
        if self._p is None or not hasattr(self._p.chromium, "connect_over_cdp"):
            return False
        try:
            browser = self._p.chromium.connect_over_cdp(endpoint)
        except Exception as exc:                       # noqa: BLE001
            detail = str(exc).splitlines()[0] if str(exc) else exc.__class__.__name__
            self._log(f"接管浏览器失败：{detail}")
            return False
        ctx = browser.contexts[0] if browser.contexts else None
        if ctx is None:
            try:
                browser.close()
            except Exception:
                pass
            return False
        self._browser, self._ctx, self._owned = browser, ctx, False
        self._key = self._key_for(cfg, False)
        # 只接管，不动 Cookie：滚一遍不该把登录态清掉
        self._log("接上桌面上还开着的浏览器窗口（没新开窗口），滚的是里面正在看的那页")
        return self._alive()

    def _rescroll_job(self, cfg: Config, ctl: Controller) -> str:
        """把窗口里当前正在看的那页再滚一遍：不重新抓取、不重新合并，也不看网址栏。"""
        if not self._alive() and not self._attach_existing(cfg):
            self._log("没找到能滚的窗口：先在浏览器里打开要滚的网页（或点“开始”打开网址），"
                      "再回来点“重新滚动”")
            return "窗口里还没有页面，没法滚动"
        page = _front_page(self._ctx, self._page)
        if page is None:
            self._log("窗口里没有可滚的页面（标签页都关了），先在浏览器里打开一个网页")
            return "没有可滚的页面"
        self._page = page          # 记住这次滚的是哪页，下次认不出前台时还有得退
        try:
            where = (page.url or "").strip()
        except Exception:
            where = ""
        if where:
            self._log(f"重新滚动：滚当前正在看的这个标签页（{where}）")
        try:
            _rescroll_page(page, cfg, ctl, self._log)
        except Exception as exc:                          # noqa: BLE001
            detail = str(exc).splitlines()[0] if str(exc) else exc.__class__.__name__
            self._log(f"重新滚动失败：{exc.__class__.__name__}: {detail}")
            if not self._alive():
                self._drop_browser("浏览器已断开")
            return "重新滚动失败（详见日志）"
        return "已重新滚动"

    # ---------------------------- 窗口复用 ---------------------------- #
    @staticmethod
    def _key_for(cfg: Config, headless: bool) -> tuple:
        return (cfg.browser, bool(cfg.keep_login), bool(headless))

    def _alive(self) -> bool:
        if self._ctx is None:
            return False
        try:
            if self._browser is not None and not self._browser.is_connected():
                return False
            _ = self._ctx.pages     # 窗口被手动关掉后，这里会抛 TargetClosedError
            return True
        except Exception:
            return False

    def _drop_browser(self, reason: str) -> None:
        if self._ctx is None and self._browser is None:
            return
        self._log(f"{reason}：丢弃当前浏览器，下次任务会重新打开一个")
        self._close_browser()

    def _close_browser(self, hard: bool = False) -> None:
        """扔掉当前浏览器。

        hard=False（默认）：只断开连接。浏览器是自己起的独立进程，窗口留着给用户看，
        关程序、任务出错都走这条；
        hard=True：真把浏览器关掉——换浏览器 / 改“记住登录状态”时用，免得桌上留两个窗口。
        """
        if hard:
            self._quit_browser()
        try:
            if self._browser is not None:
                self._browser.close()      # CDP 接管的浏览器：这一步只是断开，不关窗口
            elif self._ctx is not None:
                self._ctx.close()
        except Exception:
            pass
        self._browser = self._ctx = self._page = None
        self._kept = []
        self._key = None
        self._owned = False

    def _quit_browser(self) -> None:
        """把浏览器进程本身关掉（只有 hard=True 才会走到这里）。"""
        try:
            if self._browser is None:
                return
            if self._owned:
                self._browser.close()      # Playwright 自己起的：close() 就是关窗口
            else:
                self._browser.new_browser_cdp_session().send("Browser.close")
        except Exception:
            pass

    def _acquire(self, cfg: Config, ctl: Controller, headless: bool):
        """拿到这次任务要用的页面：必要时启动浏览器，能复用就复用同一个窗口。"""
        key = self._key_for(cfg, headless)
        if self._ctx is not None:
            if self._key != key:
                self._log("浏览器设置变了（浏览器 / 记住登录状态），重新打开一个窗口")
                self._close_browser(hard=True)
                time.sleep(0.4)            # 等旧进程放开 profile 目录，不然新进程会顶不开
            elif not self._alive():
                self._log("上一个浏览器窗口已经关掉了，重新打开一个")
                self._close_browser()

        if self._ctx is None:
            try:
                self._browser, self._ctx, self._owned, reused = _launch(
                    self._p, cfg, self._log, headless
                )
            except Exception as exc:
                _explain_launch_error(exc, self._log)
                raise
            self._key = key
            if reused:
                # 接的是上次没关掉的窗口：它现在的标签页可能是用户正在看的合并页，
                # 不能占用，新开一个标签页干活。
                self._log("在新标签页里打开这篇（原来的标签页留着不动）")
                page = self._ctx.new_page()
                try:
                    page.bring_to_front()
                except Exception:
                    pass
            else:
                page = _pick_page(self._ctx)
            self._page = page
            return page

        # 复用同一个窗口：新开一个标签页，上一篇留着不动（可以回头对照）。
        # 旧标签页攒太多会把内存吃满，超过上限时由 _keep_old() 关掉最老的。
        self._log("复用已打开的浏览器窗口（新标签页打开这篇，上一篇留在后面）")
        old, self._page = self._page, None
        page = self._ctx.new_page()
        self._page = page
        self._keep_old(old)
        try:
            page.bring_to_front()      # 新页切到前台，不然可能被旧标签挡住
        except Exception:
            pass
        if not cfg.keep_login:
            # 不勾“记住登录状态”时，窗口是复用的，只能把上一个任务的 Cookie 清掉，
            # 效果接近“换个干净的会话”，否则登录态会跨任务带过来。
            try:
                self._ctx.clear_cookies()
            except Exception:
                pass
        return page

    def _keep_old(self, old) -> None:
        """把上一次任务的标签页留在窗口里；攒够 MAX_KEPT_PAGES 个就关最老的。

        留着是为了能回头跟上一篇对照看，但每页上百张图，留太多会吃内存，
        所以只保最近几个；用户手动关掉的那些这里也顺手清掉记录。
        """
        if old is None or old is self._page:
            return
        if not _page_alive(old):
            return           # 窗口可能刚被手动关掉，拿不到状态就当它没了
        self._kept = [pg for pg in self._kept if _page_alive(pg)]
        self._kept.append(old)
        while len(self._kept) > self.MAX_KEPT_PAGES:
            victim = self._kept.pop(0)
            try:
                if _page_alive(victim):
                    victim.close()
            except Exception:
                pass


# --------------------------------------------------------------------------- #
# 界面
# --------------------------------------------------------------------------- #
class App:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.cfg = load_config()
        self.q: queue.Queue = queue.Queue()
        self.ctl: Controller | None = None
        self.thread: threading.Thread | None = None
        # 常驻浏览器：整个程序只开一个窗口，点多少次“开始”都复用它（见 BrowserSession）
        self.session = BrowserSession(self.log, self._job_finished)
        self._busy = False               # 当前有没有任务在跑（跑任务 / 重新滚动都算）
        self._speed_guard = False        # 调速条 / 输入框互相回写时防循环
        self._speed_after = None         # 调速日志防抖
        self._pending_speed = None
        self._drain_after = None         # 日志队列轮询的 after id（关窗口前要取消）

        root.title("自动翻页滚动")
        root.minsize(560, 460)

        self.vars = {
            "url": tk.StringVar(value=self.cfg.url),
            "selector": tk.StringVar(value=self.cfg.selector),
            "pages": tk.StringVar(value=str(self.cfg.pages)),
            "distance": tk.StringVar(value=str(self.cfg.distance)),
            "speed": tk.StringVar(value=str(self.cfg.speed)),
            "settle": tk.StringVar(value=str(self.cfg.settle)),
            "mode": tk.StringVar(value=SCROLL_LABELS.get(self.cfg.mode, SCROLL_LABELS["js"])),
            "page_mode": tk.StringVar(value=self._page_mode_label(self.cfg.page_mode)),
            "browser": tk.StringVar(value=self.cfg.browser),
            "keep_login": tk.BooleanVar(value=bool(self.cfg.keep_login)),
            "reset_top": tk.BooleanVar(value=bool(self.cfg.reset_top)),
            "whole_first": tk.BooleanVar(value=bool(self.cfg.whole_first)),
            "auto_next": tk.BooleanVar(value=bool(self.cfg.auto_next)),
        }
        # 调速条的变量与输入框分开：Scale 只认数字，直接绑字符串变量会写出 "500.0"
        self.speed_scale_var = tk.DoubleVar(value=float(self.cfg.speed))
        self.speed_hint = tk.StringVar(value=f"{int(self.cfg.speed)} px/秒")
        self.next_hint = tk.StringVar(value="")

        self._build()

    # ---------------------------- 布局 ---------------------------- #
    def _build(self) -> None:
        pad = dict(padx=6, pady=4)
        root = self.root
        # 先建状态变量：_sync_page_mode() 会用到它，且早于底部状态栏创建
        self.status = tk.StringVar(value="就绪")

        top = ttk.Frame(root, padding=(10, 10, 10, 4))
        top.pack(fill="x")
        top.columnconfigure(1, weight=1)

        ttk.Label(top, text="网址").grid(row=0, column=0, sticky="e", **pad)
        ttk.Entry(top, textvariable=self.vars["url"]).grid(row=0, column=1, sticky="ew", **pad)

        ttk.Label(top, text="下一页选择器").grid(row=1, column=0, sticky="e", **pad)
        self.sel_box = ttk.Combobox(
            top, textvariable=self.vars["selector"], values=SELECTOR_PRESETS
        )
        self.sel_box.grid(row=1, column=1, sticky="ew", **pad)

        grid = ttk.Frame(root, padding=(10, 0, 10, 4))
        grid.pack(fill="x")
        for col in (1, 3):
            grid.columnconfigure(col, weight=1)

        ttk.Label(grid, text="浏览页数").grid(row=0, column=0, sticky="e", **pad)
        self.pages_box = ttk.Spinbox(grid, from_=1, to=9999, textvariable=self.vars["pages"], width=10)
        self.pages_box.grid(row=0, column=1, sticky="w", **pad)
        ttk.Label(grid, text="每页滚动(px)").grid(row=0, column=2, sticky="e", **pad)
        self.distance_box = ttk.Spinbox(
            grid, from_=0, to=1000000, increment=100, textvariable=self.vars["distance"], width=10
        )
        self.distance_box.grid(row=0, column=3, sticky="w", **pad)

        ttk.Label(grid, text="滚动速度(px/秒)").grid(row=1, column=0, sticky="e", **pad)
        self.speed_box = ttk.Spinbox(
            grid, from_=20, to=50000, increment=100, textvariable=self.vars["speed"], width=10
        )
        self.speed_box.grid(row=1, column=1, sticky="w", **pad)
        ttk.Label(grid, text="翻页后等待(秒)").grid(row=1, column=2, sticky="e", **pad)
        ttk.Spinbox(grid, from_=0, to=120, increment=0.5, textvariable=self.vars["settle"], width=10).grid(
            row=1, column=3, sticky="w", **pad
        )

        # 调速条：运行中拖动即时生效（滚轮 / 脚本滚动都改在下一个滚动周期）
        ttk.Label(grid, text="拖动调速").grid(row=4, column=0, sticky="e", **pad)
        self.speed_scale = ttk.Scale(
            grid, from_=20, to=max(5000, int(self.cfg.speed)), orient="horizontal",
            variable=self.speed_scale_var, command=self._on_speed_scale,
        )
        self.speed_scale.grid(row=4, column=1, columnspan=2, sticky="ew", **pad)
        ttk.Label(grid, textvariable=self.speed_hint, foreground="#4B5563").grid(
            row=4, column=3, sticky="w", **pad
        )
        self.vars["speed"].trace_add("write", self._on_speed_text)

        ttk.Label(grid, text="滚动方式").grid(row=2, column=0, sticky="e", **pad)
        ttk.Combobox(
            grid, textvariable=self.vars["mode"],
            values=[SCROLL_LABELS["js"], SCROLL_LABELS["wheel"]],
            state="readonly", width=20,
        ).grid(row=2, column=1, sticky="w", **pad)

        ttk.Label(grid, text="浏览器").grid(row=2, column=2, sticky="e", **pad)
        ttk.Combobox(
            grid, textvariable=self.vars["browser"], values=["msedge", "chrome", "chromium"],
            state="readonly", width=12,
        ).grid(row=2, column=3, sticky="w", **pad)

        ttk.Label(grid, text="翻页方式").grid(row=3, column=0, sticky="e", **pad)
        self.page_mode_box = ttk.Combobox(
            grid, textvariable=self.vars["page_mode"], values=PAGE_MODES, state="readonly", width=22
        )
        self.page_mode_box.grid(row=3, column=1, columnspan=2, sticky="w", **pad)
        self.page_mode_box.bind("<<ComboboxSelected>>", lambda _e: self._sync_page_mode())
        ttk.Label(grid, text="URL 型站点无需选择器", foreground="#888780").grid(
            row=3, column=3, sticky="w", **pad
        )

        opts = ttk.Frame(root, padding=(10, 0, 10, 4))
        opts.pack(fill="x")
        ttk.Checkbutton(opts, text="每页开始前回到顶部", variable=self.vars["reset_top"]).pack(side="left", padx=4)
        ttk.Checkbutton(opts, text="记住登录状态", variable=self.vars["keep_login"]).pack(side="left", padx=4)
        self.whole_box = ttk.Checkbutton(
            opts, text="整组地址直接排一页", variable=self.vars["whole_first"]
        )
        self.whole_box.pack(side="left", padx=4)
        self.auto_box = ttk.Checkbutton(
            opts, text="开始前编号 +1", variable=self.vars["auto_next"]
        )
        self.auto_box.pack(side="left", padx=(10, 2))
        ttk.Label(opts, textvariable=self.next_hint, foreground="#888780").pack(side="left")
        # 网址 / 复选框一变就刷新“点开始会打开哪篇”；放在控件都建好之后再挂 trace
        self.vars["url"].trace_add("write", lambda *_a: self._sync_auto_next())
        self.vars["auto_next"].trace_add("write", lambda *_a: self._sync_auto_next())
        self._sync_auto_next()
        self._sync_page_mode()

        bar = ttk.Frame(root, padding=(10, 2, 10, 2))
        bar.pack(fill="x")
        self.start_btn = ttk.Button(bar, text="开始", command=self.start)
        self.start_btn.pack(side="left", padx=4)
        self.pause_btn = ttk.Button(bar, text="暂停", command=self.toggle_pause, state="disabled")
        self.pause_btn.pack(side="left", padx=4)
        self.stop_btn = ttk.Button(bar, text="停止", command=self.stop, state="disabled")
        self.stop_btn.pack(side="left", padx=4)
        # “重新滚动”跟任务状态彻底解耦：只要窗口里还有页面就能滚，所以默认就是可点的
        # （以前跑完任务才亮，程序一打开是灰的——那会儿还把“有没有跑过任务”当条件）
        self.rescroll_btn = ttk.Button(bar, text="重新滚动", command=self.rescroll)
        self.rescroll_btn.pack(side="left", padx=(12, 4))
        ttk.Label(bar, text="（滚窗口里正在看的标签页，不用先“开始”）", foreground="#888780").pack(side="left")

        ttk.Label(root, textvariable=self.status, padding=(12, 0)).pack(fill="x")

        log_box = ttk.Frame(root, padding=(10, 4, 10, 10))
        log_box.pack(fill="both", expand=True)
        self.log_text = tk.Text(log_box, height=10, wrap="word", state="disabled",
                                font=("Consolas", 9), relief="solid", borderwidth=1)
        scr = ttk.Scrollbar(log_box, command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=scr.set)
        self.log_text.pack(side="left", fill="both", expand=True)
        scr.pack(side="right", fill="y")

        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        self._drain_after = self.root.after(120, self._drain)
        # 开机顺手看一眼桌面上那个浏览器窗口还在不在（后台线程，不碰界面、不接管浏览器）
        self.root.after(200, self._probe_existing)

    # ---------------------------- 调速 ---------------------------- #
    def _on_speed_text(self, *_args) -> None:
        """输入框改了（含 Spinbox 上下箭头）→ 同步调速条 + 立刻下发。"""
        try:
            value = max(1, int(float(self.vars["speed"].get())))
        except (TypeError, ValueError):
            return                        # 正在输入 "8"、"12" 这类中间态，先不管
        if self._speed_guard:
            return
        self._speed_guard = True
        try:
            if value > float(self.speed_scale.cget("to")):
                self.speed_scale.configure(to=value)   # 输入了超过 5000 的值，滑块量程跟着放宽
            self.speed_scale_var.set(min(value, float(self.speed_scale.cget("to"))))
        except Exception:
            pass
        finally:
            self._speed_guard = False
        self._apply_speed(value)

    def _on_speed_scale(self, raw) -> None:
        try:
            value = max(1, int(float(raw)))
        except (TypeError, ValueError):
            return
        if self._speed_guard:
            return
        self._speed_guard = True
        try:
            self.vars["speed"].set(str(value))
        finally:
            self._speed_guard = False
        self._apply_speed(value)

    def _running(self) -> bool:
        """当前有没有任务在跑（跑任务 / 重新滚动都算）。

        不能拿 self.thread.is_alive() 判断：浏览器线程是常驻的，永远活着。
        """
        return bool(self._busy and self.ctl is not None)

    def _apply_speed(self, value: int) -> None:
        """把速度写进 Controller：worker 每个滚动周期读一次，所以下一帧就变。"""
        self.speed_hint.set(f"{value} px/秒")
        if self.ctl is None or not self._running():
            return
        self.ctl.set_speed(value)
        self._pending_speed = value
        if self._speed_after is not None:
            try:
                self.root.after_cancel(self._speed_after)
            except Exception:
                pass
        self._speed_after = self.root.after(500, self._flush_speed_log)

    def _flush_speed_log(self) -> None:
        self._speed_after = None
        value = self._pending_speed
        if value and self.ctl is not None and self._running() and not self.ctl.stopped:
            self.log(f"滚动速度改为 {value}px/s（已生效）")

    # ---------------------------- 编号递增 ---------------------------- #
    def _sync_auto_next(self) -> None:
        """复选框旁的小字：勾上后直接说清“这一下会打开哪篇”（编号先 +1 再打开）。"""
        if not getattr(self, "next_hint", None):
            return
        if not self.vars["auto_next"].get():
            self.next_hint.set("")
            return
        hit = pick_url_number(self.vars["url"].get().strip())
        if hit is None:
            self.next_hint.set("网址里没有编号")
            return
        _, number, width = hit
        self.next_hint.set(f"开始即打开 {number + 1:0{width}d}")

    # ---------------------------- 模式联动 ---------------------------- #
    @staticmethod
    def _page_mode_label(mode: str) -> str:
        return {"url": PAGE_MODES[1], "merge": PAGE_MODES[2],
                "scroll": PAGE_MODES[3]}.get(mode, PAGE_MODES[0])

    def _sync_page_mode(self) -> None:
        label = self.vars["page_mode"].get()
        by_url = label == PAGE_MODES[1]
        is_merge = label == PAGE_MODES[2]
        pure_scroll = label == PAGE_MODES[3]
        self.sel_box.configure(state="disabled" if (by_url or pure_scroll) else "normal")
        self.pages_box.configure(state="disabled" if pure_scroll else "normal")
        self.distance_box.configure(state="disabled" if (is_merge or pure_scroll) else "normal")
        self.whole_box.configure(state="normal" if is_merge else "disabled")
        if is_merge:
            self.status.set("合并模式：第 1 页若带整组图片地址就直接排一页，否则逐页抓取拼成一页；合并后不自动滚动")
        elif by_url:
            self.status.set("URL 递增模式：网址填第一页，如 .../3738.html")
        elif pure_scroll:
            self.status.set("只滚动模式：打开网址后一路滚到底，不翻页、不改动页面")
        else:
            self.status.set("就绪")

    # ---------------------------- 开机探窗口 ---------------------------- #
    def _probe_existing(self) -> None:
        """开机轻量问一句“上次那个浏览器窗口还在吗、里面还有页面吗”。

        只查 CDP 的 HTTP 接口，不接管浏览器、不新起窗口；“重新滚动”本身不依赖它
        （按钮一直是可点的），这里只是把结果写进日志，让人一眼看到“现在就能滚”。
        """

        def work() -> None:
            try:
                count = existing_page_count()
            except Exception:
                count = 0
            if count > 0:
                self.log(f"桌面上还开着上次的浏览器窗口（{count} 个网页）："
                         "直接点“重新滚动”就能滚，不用先“开始”")

        threading.Thread(target=work, name="probe-window", daemon=True).start()

    # ---------------------------- 日志 ---------------------------- #
    def log(self, text: str) -> None:
        self.q.put(("log", text))
    def _drain(self) -> None:
        try:
            while True:
                kind, payload = self.q.get_nowait()
                if kind == "log":
                    self.log_text.configure(state="normal")
                    self.log_text.insert("end", time.strftime("[%H:%M:%S] ") + str(payload) + "\n")
                    self.log_text.see("end")
                    self.log_text.configure(state="disabled")
                elif kind == "status":
                    self.status.set(payload)
                elif kind == "done":
                    if self.ctl is not None and self.ctl.stopped:
                        continue          # 已点“停止”：状态栏保持“已停止”，别被迟到的消息盖掉
                    if isinstance(payload, tuple):
                        msg, can_rescroll = payload
                    else:
                        msg, can_rescroll = payload, False
                    self._finish(msg, can_rescroll)
        except queue.Empty:
            pass
        try:
            self._drain_after = self.root.after(120, self._drain)
        except tk.TclError:
            self._drain_after = None       # 窗口已经关了，别再排下一次

    # ---------------------------- 控制 ---------------------------- #
    def _read_config(self, strict: bool = True, require_url: bool = True) -> Config | None:
        """把界面读成 Config。strict=False 用于关窗口时的保存：只取值、不弹窗。

        require_url=False 给“重新滚动”用：它滚的是窗口里当前那个标签页，
        网址栏空着也照样能滚。
        """

        def _bad(title: str, text: str) -> None:
            if strict:
                messagebox.showerror(title, text)

        try:
            pages = int(float(self.vars["pages"].get()))
            distance = int(float(self.vars["distance"].get()))
            speed = int(float(self.vars["speed"].get()))
            settle = float(self.vars["settle"].get())
        except ValueError:
            _bad("参数错误", "页数 / 距离 / 速度 / 等待 必须是数字")
            return None
        if pages < 1 or distance < 0 or speed < 1 or settle < 0:
            _bad("参数错误", "页数≥1，距离≥0，速度≥1，等待≥0")
            return None
        url = self.vars["url"].get().strip()
        if url and not url.startswith(("http://", "https://", "file://")):
            url = "https://" + url
            self.vars["url"].set(url)
        if not url and require_url:
            _bad("参数错误", "请填写网址")
            return None
        label = self.vars["page_mode"].get()
        page_mode = "click"
        if label == PAGE_MODES[3]:
            page_mode = "scroll"
        elif label == PAGE_MODES[2]:
            page_mode = "merge"
        elif label == PAGE_MODES[1]:
            page_mode = "url"
        if require_url and page_mode == "url" and parse_paged_url(url) is None:
            _bad(
                "网址不支持 URL 递增",
                "URL 递增模式需要形如 .../3738.html 或 .../3738_2.html 的地址，且不能带 ? 参数。\n"
                "如果站点是点击翻页，请把“翻页方式”改回“点击下一页”。",
            )
            return None
        auto_next = bool(self.vars["auto_next"].get())
        if require_url and auto_next and bump_url_number(url) is None:
            _bad(
                "网址里没有可递增的编号",
                "“开始前编号 +1”需要网址末尾形如 .../3739.html（或 .../3739_2.html）的数字编号。\n"
                f"当前网址：{url}\n\n"
                "不想递增就取消勾选这个复选框。",
            )
            return None
        return Config(
            url=url,
            selector=self.vars["selector"].get().strip(),
            pages=pages,
            distance=distance,
            speed=speed,
            settle=settle,
            mode="wheel" if self.vars["mode"].get() == SCROLL_LABELS["wheel"] else "js",
            page_mode=page_mode,
            whole_first=bool(self.vars["whole_first"].get()),
            browser=self.vars["browser"].get(),
            keep_login=bool(self.vars["keep_login"].get()),
            reset_top=bool(self.vars["reset_top"].get()),
            auto_next=auto_next,
        )

    def start(self) -> None:
        cfg = self._read_config()
        if cfg is None:
            return

        # 勾了“开始前编号 +1”：先把编号推进一格，本次就打开下一篇。
        # 只算一个本地变量，下面真要开跑时才写回界面 / 配置——中途放弃不会白跳一篇。
        run_cfg = self._next_run_config(cfg)

        # 上一个任务还在跑（正在滚 / 正在重新滚动）：先让它收尾。
        # 浏览器窗口不再关闭——新任务直接复用同一个窗口开个新标签页。
        if self._busy and self.ctl is not None:
            self.log("上一个任务还没结束，先结束它（浏览器窗口复用，不新开）")
            self.status.set("正在结束上一个任务…")
            try:
                self.root.update_idletasks()
            except Exception:
                pass
            self.ctl.request_close()
            if not self.ctl.wait_done(10.0):
                self.status.set("上一个任务还在结束中，请稍后再点“开始”")
                self.log("上一个任务还没停下来，请稍后再试")
                return

        save_config(run_cfg)
        self.ctl = Controller()
        self.ctl.set_speed(run_cfg.speed)   # 以界面当前值为准，运行中随时可改
        self.status.set("运行中…")
        self.start_btn.configure(state="disabled")
        self.pause_btn.configure(state="normal", text="暂停")
        self.stop_btn.configure(state="normal")
        self.rescroll_btn.configure(state="disabled")
        self._busy = True
        self._worker(run_cfg, self.ctl)
        self._show_run_url(cfg, run_cfg)

    def _next_run_config(self, cfg: Config) -> Config:
        """勾了“开始前编号 +1”：返回把编号 +1 之后的配置；没勾 / 没编号就原样返回。"""
        if not cfg.auto_next:
            return cfg
        next_url = bump_url_number(cfg.url)
        return cfg if next_url is None else replace(cfg, url=next_url)

    def _show_run_url(self, cfg: Config, run_cfg: Config) -> None:
        """任务已经交给浏览器线程：把界面上的网址换成“正在打开的这篇”。"""
        if run_cfg.url == cfg.url:
            return
        self.vars["url"].set(run_cfg.url)     # 触发 trace，小字变成“开始即打开 3744”
        self.log(
            f"“开始前编号 +1”：本次直接打开 {run_cfg.url.rsplit('/', 1)[-1]}"
            f"（跳过 {cfg.url.rsplit('/', 1)[-1]}）"
        )

    def _worker(self, cfg: Config, ctl: Controller) -> None:
        """把任务交给常驻浏览器线程（UI 线程只排队，不碰 Playwright 对象）。"""
        self.session.submit(cfg, ctl)
        self.thread = self.session.thread      # 只用来显示 / 调试，线程本身由 session 管

    def _job_finished(self, msg: str, can_rescroll: bool = False) -> None:
        """浏览器线程跑完一个任务 → 通知 UI（只在队列里排，不直接碰控件）。"""
        self.q.put(("done", (msg, can_rescroll)))

    def rescroll(self) -> None:
        """把窗口里当前正在看的那一页再滚一遍：不重新抓取、不重新合并、也不看网址栏。

        任务已经结束、浏览器窗口还留着，所以在常驻线程里另排一个小任务来做，
        这样“开始”不会被卡住，滚的时候也照样能暂停 / 停止。
        """
        if self._running():
            return
        cfg = self._read_config(strict=False, require_url=False)
        if cfg is None:
            self.log("参数不合法（页数 / 距离 / 速度 / 等待），改好再点“重新滚动”")
            return
        self.ctl = Controller()
        self.ctl.set_speed(cfg.speed)
        self._busy = True
        self.status.set("重新滚动中…")
        self.start_btn.configure(state="disabled")
        self.pause_btn.configure(state="normal", text="暂停")
        self.stop_btn.configure(state="normal")
        self.rescroll_btn.configure(state="disabled")
        self.log("重新滚动：滚当前正在看的标签页，回到顶部按当前速度再滚一遍（不重新抓取、不重新合并）")
        self.session.submit(cfg, self.ctl, rescroll=True)

    def toggle_pause(self) -> None:
        if self.ctl is None:
            return
        if self.ctl.running:
            self.ctl.pause()
            self.pause_btn.configure(text="继续")
            self.status.set("已暂停")
            self.log("已暂停")
        else:
            self.ctl.resume()
            self.pause_btn.configure(text="暂停")
            self.status.set("运行中…")
            self.log("继续")

    def stop(self) -> None:
        if self.ctl is not None and self._running():
            self.ctl.stop()
            self._busy = False
            self.status.set("已停止 · 浏览器窗口保留，可继续手动查看")
            self.log("已停止：任务结束，浏览器窗口保留；下次“开始”直接复用这个窗口")
            self.start_btn.configure(state="normal")
            self.pause_btn.configure(state="disabled", text="暂停")
            self.stop_btn.configure(state="disabled")
            # 停止只结束任务，页面还留在窗口里 → 重新滚动照样能用（不再跟着任务状态走）
            self.rescroll_btn.configure(state="normal")

    def _finish(self, msg: str, can_rescroll: bool = False) -> None:
        """任务收尾：按钮全部恢复。

        can_rescroll 只用来记日志/兼容旧消息：重新滚动现在跟任务结果无关，
        只要窗口里还有页面就能点（点下去发现没页面会自己说明原因）。
        """
        self._busy = False
        self.status.set(msg)
        self.start_btn.configure(state="normal")
        self.pause_btn.configure(state="disabled", text="暂停")
        self.stop_btn.configure(state="disabled")
        self.rescroll_btn.configure(state="normal")

    def on_close(self) -> None:
        if self._drain_after is not None:
            try:
                self.root.after_cancel(self._drain_after)
            except Exception:
                pass
            self._drain_after = None
        cfg = self._read_config(strict=False)   # 关窗口别弹窗：参数不合法就跳过保存
        if cfg is not None:
            save_config(cfg)
        if self.ctl is not None and self._busy:
            self.ctl.request_close()            # 让正在跑的任务收尾（不关浏览器）
            self.ctl.wait_done(3.0)
        # 只断开和浏览器的连接：窗口是独立进程，留在桌面上，图片还能接着看
        self.session.shutdown(timeout=4.0)
        self.root.destroy()


def _fatal(detail: str) -> None:
    """启动失败时把原因写进 error.log，并弹窗告知，避免 pythonw 下无声退出。"""
    try:
        with open(os.path.join(APP_DIR, "error.log"), "w", encoding="utf-8") as fh:
            fh.write(time.strftime("%Y-%m-%d %H:%M:%S\n") + detail)
    except Exception:
        pass
    text = "程序启动失败：\n\n" + detail.strip().splitlines()[-1] + "\n\n详细信息已写入 error.log"
    try:
        import ctypes

        ctypes.windll.user32.MessageBoxW(0, text, "自动翻页滚动", 0x10)
    except Exception:
        print(detail)


def main() -> None:
    try:
        root = tk.Tk()
        try:
            ttk.Style().theme_use("vista")
        except Exception:
            pass
        App(root)
        root.mainloop()
    except Exception:
        import traceback

        _fatal(traceback.format_exc())


if __name__ == "__main__":
    main()
