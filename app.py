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
import threading
import time
import tkinter as tk
from dataclasses import asdict, dataclass, fields, replace
from tkinter import messagebox, ttk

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
    auto_next: bool = False      # 勾上后每次“开始”把网址里的文章编号 +1（本次用当前编号，跑完界面就换成下一篇）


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
        self._close = threading.Event()  # 真正关闭浏览器（关程序 / 再点“开始”时才置位）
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
        """停止任务并关闭浏览器（关闭程序 / 再点“开始”时用）。"""
        self._stop.set()
        self._run.set()
        self._close.set()

    def wait_close(self) -> None:
        """一次性任务（run_job）点“停止”后：窗口先留着，等到关闭请求再真正关掉。"""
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
def _launch(p, cfg: Config, log, headless: bool):
    """返回 (browser, context)；持久化配置时 browser 为 None。"""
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
        return None, ctx

    # no_viewport 只能给 context（持久化时是 launch_persistent_context 的参数）
    browser = p.chromium.launch(**common)
    ctx = browser.new_context(no_viewport=True)
    return browser, ctx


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
    """“再滚一遍”：不重新抓取、不重新合并，只把窗口里当前这页从头滚到底。"""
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

    log("重新滚动：回到顶部，按当前“滚动速度”再滚一遍")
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
                "要下一篇就点“开始”（同一窗口新开标签页）")
        return page

    if cfg.page_mode == "merge":
        merge.run_merge(page, ctx, cfg, ctl, log)
        if not ctl.stopped:
            log("合并任务结束：停在页面顶部，不再自动滚动，窗口不关；要按当前速度看一遍点“重新滚动”，"
                "要下一篇就点“开始”（同一窗口新开标签页）")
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
    这里跑完就关浏览器（一次性），所以合并 / 只滚动也直接结束、不留窗口。
    """
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        log("未安装 Playwright。请运行“安装依赖.bat”，或执行：pip install playwright")
        return

    ctx = browser = None
    with sync_playwright() as p:
        try:
            browser, ctx = _launch(p, cfg, log, headless)
        except Exception as exc:
            _explain_launch_error(exc, log)
            return

        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            _run_job_on_page(ctx, page, cfg, log, ctl, headless)
        finally:
            # 点“停止”后窗口留给用户看一眼；正常跑完（含合并 / 只滚动）直接收尾。
            if not headless and ctl.stopped:
                ctl.wait_close()
            ctl.mark_done()
            try:
                if browser is not None:
                    browser.close()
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
    - 否则在同一窗口里开一个新标签页跑任务，跑完把上一次任务留下的标签页关掉。
    """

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
        """关掉程序时用：让线程收尾并关闭浏览器窗口。"""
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
                        # 合并 / 只滚动的页面留在窗口里，可以再点“重新滚动”看一遍
                        can_rescroll = cfg.page_mode in ("merge", "scroll")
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
            self._close_browser()

    def _rescroll_job(self, cfg: Config, ctl: Controller) -> str:
        """把窗口里当前这页再滚一遍：不重新抓取、不重新合并。"""
        page = self._page
        if page is None or not self._alive():
            self._log("窗口已经关掉了，没法重新滚动；点“开始”会重新打开一个窗口")
            return "窗口已关闭，没法重新滚动"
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

    def _close_browser(self) -> None:
        try:
            if self._browser is not None:
                self._browser.close()
            elif self._ctx is not None:
                self._ctx.close()
        except Exception:
            pass
        self._browser = self._ctx = self._page = None
        self._key = None

    def _acquire(self, cfg: Config, ctl: Controller, headless: bool):
        """拿到这次任务要用的页面：必要时启动浏览器，能复用就复用同一个窗口。"""
        key = self._key_for(cfg, headless)
        if self._ctx is not None:
            if self._key != key:
                self._log("浏览器设置变了（浏览器 / 记住登录状态），重新打开一个窗口")
                self._close_browser()
            elif not self._alive():
                self._log("上一个浏览器窗口已经关掉了，重新打开一个")
                self._close_browser()

        if self._ctx is None:
            try:
                self._browser, self._ctx = _launch(self._p, cfg, self._log, headless)
            except Exception as exc:
                _explain_launch_error(exc, self._log)
                raise
            self._key = key
            page = self._ctx.pages[0] if self._ctx.pages else self._ctx.new_page()
            self._page = page
            return page

        # 复用同一个窗口：先开新标签页，再把上一次任务留下的那个关掉，
        # 顺序不能反——先关后开的话，最后一个标签页被关掉时窗口会跟着消失。
        self._log("复用已打开的浏览器窗口（新任务在同一窗口里开一个标签页）")
        old, self._page = self._page, None
        page = self._ctx.new_page()
        self._page = page
        try:
            if old is not None and old is not page and not old.is_closed():
                old.close()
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
            opts, text="每次开始编号 +1", variable=self.vars["auto_next"]
        )
        self.auto_box.pack(side="left", padx=(10, 2))
        ttk.Label(opts, textvariable=self.next_hint, foreground="#888780").pack(side="left")
        # 网址 / 复选框一变就刷新“现在哪篇、下次哪篇”；放在控件都建好之后再挂 trace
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
        self.rescroll_btn = ttk.Button(bar, text="重新滚动", command=self.rescroll, state="disabled")
        self.rescroll_btn.pack(side="left", padx=(12, 4))
        ttk.Label(bar, text="（合并后停在顶部不自动滚；也可点此按当前速度滚一遍）", foreground="#888780").pack(side="left")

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
        """复选框旁的小字：勾上后提示“现在打开哪篇、下一次换成哪篇”。"""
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
        self.next_hint.set(f"当前 {number:0{width}d} → 下次 {number + 1:0{width}d}")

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
    def _read_config(self, strict: bool = True) -> Config | None:
        """把界面读成 Config。strict=False 用于关窗口时的保存：只取值、不弹窗。"""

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
        if not url:
            _bad("参数错误", "请填写网址")
            return None
        if not url.startswith(("http://", "https://", "file://")):
            url = "https://" + url
            self.vars["url"].set(url)
        label = self.vars["page_mode"].get()
        page_mode = "click"
        if label == PAGE_MODES[3]:
            page_mode = "scroll"
        elif label == PAGE_MODES[2]:
            page_mode = "merge"
        elif label == PAGE_MODES[1]:
            page_mode = "url"
        if page_mode == "url" and parse_paged_url(url) is None:
            _bad(
                "网址不支持 URL 递增",
                "URL 递增模式需要形如 .../3738.html 或 .../3738_2.html 的地址，且不能带 ? 参数。\n"
                "如果站点是点击翻页，请把“翻页方式”改回“点击下一页”。",
            )
            return None
        auto_next = bool(self.vars["auto_next"].get())
        if auto_next and bump_url_number(url) is None:
            _bad(
                "网址里没有可递增的编号",
                "“每次开始编号 +1”需要网址末尾形如 .../3739.html（或 .../3739_2.html）的数字编号。\n"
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

        save_config(cfg)
        self.ctl = Controller()
        self.ctl.set_speed(cfg.speed)      # 以界面当前值为准，运行中随时可改
        self.status.set("运行中…")
        self.start_btn.configure(state="disabled")
        self.pause_btn.configure(state="normal", text="暂停")
        self.stop_btn.configure(state="normal")
        self.rescroll_btn.configure(state="disabled")
        self._busy = True
        self._worker(cfg, self.ctl)
        self._advance_number(cfg)

    def _advance_number(self, ran: Config) -> None:
        """跑起来之后把界面上的编号 +1：本次任务用 ran.url，下次点“开始”就是下一篇。

        先起线程再改界面/配置，worker 拿到的 cfg 已经是当前这篇；万一中途停掉或出错，
        编号照样前进（避免反复打开同一篇），日志里写明两边分别是哪篇。
        """
        if not ran.auto_next:
            return
        next_url = bump_url_number(ran.url)
        if next_url is None:
            return
        self.vars["url"].set(next_url)     # 触发 trace，旁边的小字自动变成“当前 3740 → 下次 3741”
        cfg = replace(ran, url=next_url)
        save_config(cfg)
        self.log(f"本次打开 {ran.url.rsplit('/', 1)[-1]}；编号 +1，下次“开始”打开 {next_url}")

    def _worker(self, cfg: Config, ctl: Controller) -> None:
        """把任务交给常驻浏览器线程（UI 线程只排队，不碰 Playwright 对象）。"""
        self.session.submit(cfg, ctl)
        self.thread = self.session.thread      # 只用来显示 / 调试，线程本身由 session 管

    def _job_finished(self, msg: str, can_rescroll: bool = False) -> None:
        """浏览器线程跑完一个任务 → 通知 UI（只在队列里排，不直接碰控件）。"""
        self.q.put(("done", (msg, can_rescroll)))

    def rescroll(self) -> None:
        """把当前页面再滚一遍：不重新抓取、不重新合并。

        任务已经结束、浏览器窗口还留着，所以在常驻线程里另排一个小任务来做，
        这样“开始”不会被卡住，滚的时候也照样能暂停 / 停止。
        """
        if self._running():
            return
        cfg = self._read_config(strict=False)
        if cfg is None:
            return
        self.ctl = Controller()
        self.ctl.set_speed(cfg.speed)
        self._busy = True
        self.status.set("重新滚动中…")
        self.start_btn.configure(state="disabled")
        self.pause_btn.configure(state="normal", text="暂停")
        self.stop_btn.configure(state="normal")
        self.rescroll_btn.configure(state="disabled")
        self.log("重新滚动：回到顶部，按当前速度再滚一遍（不重新抓取、不重新合并）")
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
            self.rescroll_btn.configure(state="disabled")

    def _finish(self, msg: str, can_rescroll: bool = False) -> None:
        """任务收尾：按钮全部恢复，合并 / 只滚动的页面还能点“重新滚动”再看一遍。"""
        self._busy = False
        self.status.set(msg)
        self.start_btn.configure(state="normal")
        self.pause_btn.configure(state="disabled", text="暂停")
        self.stop_btn.configure(state="disabled")
        self.rescroll_btn.configure(state="normal" if can_rescroll else "disabled")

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
            self.ctl.request_close()
            self.ctl.wait_done(3.0)
        self.session.shutdown(timeout=4.0)      # 常驻浏览器线程收尾并关掉窗口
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
