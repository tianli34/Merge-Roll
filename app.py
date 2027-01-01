# -*- coding: utf-8 -*-
"""自动翻页 + 定距滚动（Windows / Python + Playwright + Tkinter）

用法：
    python app.py
依赖：
    pip install playwright
    python -m playwright install chromium   # 用 Edge / Chrome 时可跳过
"""

from __future__ import annotations

import inspect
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
    _arm_space,
    _bottom_gap,
    _click_next,
    _goto,
    _install_ctx_menu,
    _mute_context_menu,
    _scroll_through,
    _scroll_y,
    _set_bar,
    _space_state,
    _space_state_text,
    _smooth_install,
    _smooth_set,
    _smooth_start,
    _smooth_stop,
    _space_ctx_script,
    _space_guard,
    _tab_label,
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
    # 没有“开始前编号 +1”这个开关了：每次“开始”/右键**一律**把网址里的文章编号 +1
    # 再打开（见 App._next_url_config），网址栏里那篇就当作“已经下过的那篇”。
    auto_merge_next: bool = True     # 合并下载完、且窗口里标签页 < MAX_TABS 时，自动接着开下一篇
    right_click_start: bool = True   # 全局鼠标右键 = 点“开始”
    space_pause: bool = True         # 全局空格 = 暂停 / 继续滚动
    arrow_speed: bool = True         # 全局 ← / → = 减速 / 加速一档（在浏览器里按也算，见 RightClickWatcher）
    # 运行期标记（不存 config.json）：True = 自动续篇在后台标签页静默打开这篇，
    # 不把当前标签页切走（见 BrowserSession._new_task_page / _open_background_page）。
    silent_open: bool = False


# 这些字段只活在运行期，save_config 不写、load_config 不认（关程序再开不会带出来）
RUNTIME_ONLY_FIELDS = {"silent_open"}


def load_config() -> Config:
    cfg = Config()
    if not os.path.exists(CONFIG_PATH):
        return cfg
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        return cfg
    valid = {f.name for f in fields(Config)} - RUNTIME_ONLY_FIELDS
    for key, value in data.items():
        if key in valid and value is not None:
            setattr(cfg, key, value)
    return cfg


def save_config(cfg: Config) -> None:
    try:
        data = asdict(cfg)
        for key in RUNTIME_ONLY_FIELDS:
            data.pop(key, None)
        with open(CONFIG_PATH, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
    except Exception:
        pass


# --------------------------------------------------------------------------- #
# 运行控制：暂停 / 继续 / 停止
# --------------------------------------------------------------------------- #
class Controller:
    """跑一个任务时的遥控器：暂停 / 继续 / 停止 / 实时速度。

    注意“暂停”的语义：**只管滚动，不管下载**。按下它只把正在滚的那一页定住，
    抓页面、补图、重挂失败的图照常继续；要停下载请点“停止”。所以这里的暂停标志
    只被滚动循环读（`running`），`sleep()` 一概不看它。
    """

    def __init__(self) -> None:
        self._scroll = threading.Event()   # 滚动放行；clear = 暂停滚动
        self._scroll.set()
        self._stop = threading.Event()
        self._close = threading.Event()  # 让常驻会话放行（关程序 / 再点“开始”时置位；不关浏览器）
        self._done = threading.Event()   # 任务流程已跑完（浏览器窗口还在），UI 用它判断能否开下一个任务
        self._speed = 0                  # 0 = 未设置，用 cfg.speed；运行中 UI 会实时写入
        self._speed_lock = threading.Lock()
        # 旁路滚动：任务跑着的时候，顺手把“你看的那页”也滚一遍（见 SideScroller）。
        # pump 由浏览器线程挂上去，sleep() 的每个空档都会调它一次；side 是界面线程
        # 放进来的一次请求（纯数据，绝不带 Page 对象）。
        self.pump = None
        self._side = None
        self._side_lock = threading.Lock()
        self.side_active = False       # 旁路滚动正在跑（只用来把日志说清楚）
        # 滚动作用在哪个标签页（带书名号的名字，如「合并页 · 3744」）：纯字符串，
        # 浏览器线程写、UI 线程读——UI 线程绝不碰 Page 对象。暂停 / 继续 / 调速
        # 的日志靠它写清“动的是哪一页”。
        self.job_scroll_label = ""     # 任务自己那页（只滚动 / 重新滚动 / 翻页滚动）
        self.side_scroll_label = ""    # 旁路滚动那页（你看的那页）

    def pause(self) -> None:
        """只暂停滚动：页面里那条滚动定住，下载队列一点没动。"""
        self._scroll.clear()

    def resume(self) -> None:
        self._scroll.set()

    def stop(self) -> None:
        """停止任务，但浏览器窗口保留。"""
        self._stop.set()
        self._scroll.set()       # 暂停状态下也要放行，滚动循环才能退出

    def request_close(self) -> None:
        """停止任务，让等着的收尾逻辑放行（关闭程序 / 再点“开始”时用）。"""
        self._stop.set()
        self._scroll.set()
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
    def done(self) -> bool:
        """任务流程是否已经跑完（不等，直接问一句）。

        UI 线程点“开始”时会让当前任务先收尾，然后靠这个标志判断“能不能开新的”
        （见 `App._pump_pending_start`）——用的是事件，不是轮询队列，所以即使
        被 `request_close()` 掐掉、浏览器线程压根不发“完成”消息，也照样能接上。
        """
        return self._done.is_set()

    @property
    def running(self) -> bool:
        """滚动是否放行（False = 已暂停滚动）。下载侧不读这个。"""
        return self._scroll.is_set()

    def scroll_target(self) -> str:
        """现在滚动作用在哪个标签页（给日志用；认不出返回空串）。

        job / side 两个名字都来自浏览器线程（纯字符串），UI 线程读它不会碰
        Playwright 对象；两边都在滚就都列出来。
        """
        labels = []
        for label in (self.job_scroll_label, self.side_scroll_label):
            if label and label not in labels:
                labels.append(label)
        return "、".join(labels)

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
        """只被“停止”打断的等待。返回 False 表示应当停止。

        **暂停不在这里拦**：暂停只管滚动，补图 / 抓页面 / 等图这些等待必须照常走完。
        如果这里看暂停标志，按一下“暂停”连图都不下了——那等于把暂停偷偷变成了全停。

        每个空档都会调一次 `pump`：任务跑着的时候，“你看的那页”的旁路滚动就是
        借这些空档往前走的（合并下载每 0.4 秒才 tick 一次，中间本来就是空转）。
        """
        end = time.time() + max(0.0, seconds)
        while True:
            if self._stop.is_set():
                return False
            self._pump()
            remain = end - time.time()
            if remain <= 0:
                return True
            time.sleep(min(0.03, remain))

    def _pump(self) -> None:
        """跑一次旁路滚动的泵。旁路出问题绝不能拖垮主任务，所以异常全吞掉。"""
        fn = self.pump
        if fn is None:
            return
        try:
            fn()
        except Exception:                          # noqa: BLE001
            pass

    # ---- 旁路滚动：任务跑着也能滚“你看的那页”（界面线程请求，浏览器线程执行）---- #
    def request_side_scroll(self, cfg) -> bool:
        """界面线程：请在任务空隙里把“你看的那页”也滚一遍。已有请求在排队则返回 False。"""
        with self._side_lock:
            if self._side is not None:
                return False
            self._side = cfg
            return True

    def take_side_scroll(self):
        """浏览器线程：取走这次请求（取一次就清掉，不会重复滚）。"""
        with self._side_lock:
            cfg, self._side = self._side, None
        return cfg

    def has_side_scroll(self) -> bool:
        """有没有还没开滚的旁路请求（收尾时要连它一起等）。"""
        with self._side_lock:
            return self._side is not None


# --------------------------------------------------------------------------- #
# 全局按键（右键 = 开始 / 空格 = 暂停继续）
# --------------------------------------------------------------------------- #
class KeyWatcher:
    """盯着“某一个键刚按下的那一瞬间”，在程序窗口外面也管用。

    用 `GetAsyncKeyState` 轮询，不装 pynput、也不挂系统钩子：

    - 零依赖，只碰 user32 里一个只读函数，不会被杀软当键盘/鼠标钩子；
    - **不拦事件**：浏览器自己的右键菜单照弹、输入框照样收到空格，只是同时
      也算按了一下我们的键（这是“全局”躲不掉的代价，所以界面上给了开关）；
    - 全在 Tk 主线程的 after 里轮询，不跨线程碰控件，也就不需要队列和锁。

    轮询 25 次/秒就够：人手按键的间隔远大于 40ms；按住不放靠边沿检测挡，
    连点靠 `gap` 挡（系统自带的按住重复也不会重复触发，因为读的是物理状态）。
    """

    def __init__(self, vk: int, gap: float = 0.45) -> None:
        self.vk = vk
        self.gap = gap
        self._user32 = None
        if os.name == "nt":
            try:
                import ctypes

                u32 = ctypes.WinDLL("user32", use_last_error=True)
                u32.GetAsyncKeyState.argtypes = [ctypes.c_int]
                u32.GetAsyncKeyState.restype = ctypes.c_short
                self._user32 = u32
            except Exception:                  # noqa: BLE001 —— 非 Windows / 被限制：功能自动关闭
                self._user32 = None
        self._down = False     # 上一次轮询时是不是按着（用来做“刚按下”的边沿检测）
        self._last = 0.0

    @property
    def available(self) -> bool:
        return self._user32 is not None

    def _is_down(self) -> bool:
        # 0x8000 = 此刻按着。只用这一位：0x0001（上次查过之后按过）会被别的程序吃掉，不可靠。
        return bool(self._user32.GetAsyncKeyState(self.vk) & 0x8000)

    def poll(self) -> bool:
        """轮询一次：返回 True 表示“刚刚按下这个键”。"""
        if self._user32 is None:
            return False
        try:
            down = self._is_down()
        except Exception:                      # noqa: BLE001
            return False
        rising = down and not self._down
        self._down = down                      # 一直按着不放不会重复触发
        if not rising:
            return False
        now = time.monotonic()
        if now - self._last < self.gap:
            return False
        self._last = now
        return True


class RightClickWatcher(KeyWatcher):
    """鼠标右键 = 点一下“开始”。"""

    VK_RBUTTON = 0x02
    GAP = 0.45            # 秒：挡连点 / 右键拖拽

    def __init__(self) -> None:
        super().__init__(self.VK_RBUTTON, self.GAP)


class SpaceWatcher(KeyWatcher):
    """空格 = 暂停 / 继续滚动。

    `gap` 只当“瞬时抖动”用，给得很短：暂停 / 继续本来就是连着按两下的动作，
    0.25 秒实测会把第二下吃掉（按完暂停紧接着按继续，间隔常只有 0.2 秒）。
    按住不放由边沿检测挡（读的是物理键状态，系统按键重复也骗不过去），不靠 gap。
    """

    VK_SPACE = 0x20
    GAP = 0.12

    def __init__(self) -> None:
        super().__init__(self.VK_SPACE, self.GAP)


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


def _cdp_page_items(data) -> list:
    """从 `/json/list` 的返回值里挑出“能滚的”标签页（过滤浏览器内部页）。"""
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
    return _cdp_page_items(data)


def probe_page_count() -> int | None:
    """数标签页，**探测失败返回 None**（别把超时当成 0 个）。

    `existing_page_count()` 是对外的老接口，失败给 0；自动续篇要区分“窗口真的没了”
    和“这一拍没问到”——前者才停，后者只是重试，所以单独留这个三态版本。
    """
    endpoint = _devtools_endpoint(PROFILE_DIR)
    if not endpoint or not _browser_name(endpoint):
        return None
    try:
        with urlopen(endpoint + "/json/list", timeout=1.0) as resp:
            data = json.loads(resp.read().decode("utf-8", "ignore"))
    except Exception:
        return None
    if not isinstance(data, list):
        return None
    return len(_cdp_page_items(data))


def existing_page_count() -> int:
    """桌面上那个常驻浏览器窗口里还有几个可滚的网页；没有窗口或探不到就是 0。"""
    n = probe_page_count()
    return 0 if n is None else n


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


_BG_OPEN_ID = "__wb_bg_open_link"


def _open_background_page(ctx, opener, log=None):
    """在 opener 所在窗口里后台新开一个标签页（不切换、不抢当前标签页），返回 Page 或 None。

    实测三条路（`_diag/probe_bg_tab.py`）：
    - `ctx.new_page()`：发的 `Target.createTarget` 不带 `background`，新页必然被切到前台；
    - 浏览器级 CDP `Target.createTarget(background=True)`：确实不抢前台，但 Playwright
      不挂接这个目标，`ctx.pages` 里永远看不到它，拿不到 Page 对象；
    - 在 opener 页里临时放一个透明 `<a href="about:blank">`，用 CDP 派发一次**中键点击**：
      Chromium 对链接中键的默认动作就是“在新标签页中后台打开”，新页带 opener，
      Playwright 能自动发现（约 0.2 秒后出现在 `ctx.pages`），窗口的活动标签页不变。

    失败（当前页不让注入 / 点击被拦 / 等不到新页）返回 None，调用方退回 `ctx.new_page()`。
    """
    if opener is None:
        return None
    before = list(ctx.pages)
    clicked = False
    try:
        opener.evaluate(
            """(id) => {
                 const a = document.createElement('a');
                 a.id = id;
                 a.href = 'about:blank';
                 a.textContent = '';
                 a.style.cssText = 'position:fixed !important;left:0 !important;top:0 !important;'
                   + 'width:8px !important;height:8px !important;opacity:0.01 !important;'
                   + 'z-index:2147483647 !important;pointer-events:auto !important;';
                 (document.documentElement || document.body).appendChild(a);
                 return true;
               }""",
            _BG_OPEN_ID,
        )
        opener.locator("#" + _BG_OPEN_ID).click(button="middle", force=True, timeout=2500)
        clicked = True
    except Exception as exc:                       # noqa: BLE001
        if log:
            detail = str(exc).splitlines()[0] if str(exc) else exc.__class__.__name__
            log(f"后台静默开标签页没点成：{detail[:80]}")
    finally:
        try:
            opener.evaluate(
                "(id) => { const a = document.getElementById(id); if (a) a.remove(); }",
                _BG_OPEN_ID,
            )
        except Exception:                          # noqa: BLE001
            pass
    if not clicked:
        return None

    deadline = time.time() + 2.5
    while time.time() < deadline:
        try:
            added = [pg for pg in ctx.pages if pg not in before]
        except Exception:                          # noqa: BLE001
            return None
        if added:
            try:
                opener.bring_to_front()   # 中键本该就在后台；万一被浏览器开到前台，补一下
            except Exception:                     # noqa: BLE001
                pass
            return added[-1]
        time.sleep(0.05)
    if log:
        log("后台静默开标签页：点了中键但等不到新标签页出现")
    return None


VISIBILITY_JS = "() => [document.visibilityState, document.hasFocus()]"

# 认“前台是不是浏览器”用的进程名（和 _window_titles 共用一份）
BROWSER_EXES = {"msedge.exe", "chrome.exe", "chromium.exe", "firefox.exe", "brave.exe",
                "360se.exe", "360chrome.exe", "qqbrowser.exe", "sogouexplorer.exe"}


def _foreground_owner() -> tuple:
    """看一眼前台窗口是谁：返回 (是不是本进程的窗口, 前台进程的 exe 名小写)。

    拿不到（非 Windows、权限不足、没有前台窗口）就返回 (False, "")——调用方一律
    当成“不是我、也不是浏览器”，宁可不触发也不要凭空空滚一下。
    """
    if os.name != "nt":
        return False, ""
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        user32.GetForegroundWindow.restype = wintypes.HWND
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return False, ""
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if int(pid.value) == os.getpid():
            return True, ""
        handle = kernel32.OpenProcess(0x1000, False, pid.value)   # QUERY_LIMITED_INFORMATION
        if not handle:
            return False, ""
        try:
            size = wintypes.DWORD(1024)
            buf = ctypes.create_unicode_buffer(1024)
            if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                return False, os.path.basename(buf.value).lower()
        finally:
            kernel32.CloseHandle(handle)
        return False, ""
    except Exception:                      # noqa: BLE001
        return False, ""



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

    browser_exes = BROWSER_EXES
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


# 浏览器窗口标题里，“活动标签页标题”后面跟的就是浏览器自己加的那一截：
#     "<标签页标题> 和另外 3 个页面 - 用户配置 1 - Microsoft​ Edge"   ← 实测 Edge
#     "<标签页标题> - 个人 - Microsoft Edge"
# 标签页标题自己也可能带 " - "（“解读 - 第三部分”），所以不切开再拼回去，只检查
# “标题去掉前头那截之后，剩下的长不长成浏览器尾巴的样子”。
# 注意：`和另外` 前面有空格，浏览器名里的 `Microsoft​ Edge` 带一个零宽空格，
# 所以只按“非连字符”取段，不按固定字面量对。
_WINDOW_TITLE_TAIL = re.compile(
    r"^\s*(?:和另外\s*\d+\s*个页面)?\s*-\s*[^-]+(?:\s*-\s*[^-]+)?\s*$"
)


def _tab_title_matches(title: str, window_title: str) -> bool:
    """窗口标题里的活动标签页，是不是 `title` 这一页。

    只认“前缀 + 浏览器尾巴”这一种形状，不再用 `startswith` 模糊匹配：标题可能
    互为前缀（“图集” / “图集 3744”），模糊匹配会把没在前台的那页认成当前页，
    滚起来就是“滚错的标签页”（而且 `bring_to_front()` 还会把标签页切走）。
    """
    if not title or not window_title:
        return False
    if not window_title.startswith(title):
        return False
    rest = window_title[len(title):]
    return rest == "" or bool(_WINDOW_TITLE_TAIL.match(rest))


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


def _front_page(ctx, deep: bool = True):
    """挑窗口里“人正在看”的那个标签页；**认不出来就返回 None，绝不猜**。

    滚动只作用于当前标签页，所以这里宁可交白卷也不能退回“上次任务那页”：以前
    认不出就滚 fallback，人明明在看 A 页、程序把 B 页滚下去，还会顺手把标签页
    `bring_to_front()` 切过去——现场看就是“滚动跑到别的标签页上去了”。

    判断顺序（越靠前越可靠）：
    1. 窗口标题：标题栏就是活动标签页的标题，跟窗口有没有焦点无关；
    2. 焦点兜底：关掉 Playwright 的焦点模拟后，只有真在前台的那页报 `hasFocus`；
    3. 可见性兜底：真浏览器里后台页是 hidden（Edge 接管后常把全部报成
       visible，所以只有“唯一一页可见”才敢认）；
    4. 都不是 → None。

    `deep=False` 只走第 1 步（外加“只有一页”的直接答案）：旁路滚动每半秒要问一次，
    不能每半秒为每个标签页开一条 CDP 会话来读焦点/可见性。
    """
    if ctx is None:
        return None
    try:
        pages = [pg for pg in ctx.pages if _page_alive(pg)]
    except Exception:
        return None
    if not pages:
        return None
    if len(pages) == 1:
        return pages[0]                    # 窗口里就一页，它就是当前标签页

    titles = _window_titles()
    if titles:
        hit, hit_len = None, 0
        for page in reversed(pages):       # 标题撞车时优先新开的那个
            title = _page_title(page)
            if len(title) <= hit_len:      # 标题可能互为前缀，取匹配得最长的那个
                continue
            if any(_tab_title_matches(title, w) for w in titles):
                hit, hit_len = page, len(title)
        if hit is not None:
            return hit

    if not deep:
        return None

    states = []
    for page in reversed(pages):
        states.append((page, _page_state(page)))
    focused = [pg for pg, st in states if st and st[1]]
    if len(focused) == 1:
        return focused[0]
    visible = [pg for pg, st in states if st and st[0] == "visible"]
    if len(visible) == 1:
        return visible[0]
    return None


def _page_ctx(page):
    """页面所属的上下文（拿不到就 None，调用方按“认不出当前标签页”处理）。"""
    try:
        return page.context
    except Exception:
        return None


class _TabWatch:
    """盯着“当前标签页还是不是我这一页”。

    滚动只作用于当前标签页，所以滚的过程中要隔一会儿问一句：人是不是已经切到别的
    标签页去了。切走了就停——否则就是在后台偷偷滚一个你看不见的页（后台页的
    rAF 还会被浏览器节流，看着像卡死）。

    只在**认出别页**时才报变：读不出来（None）当作没变。不能因为一次标题读失败
    就把滚动掐掉。
    """

    def __init__(self, ctx, page, every: float = 0.5, label: str = "") -> None:
        self.ctx = ctx
        self.page = page
        self.every = every
        self.label = label          # 被盯的那页叫什么（写进日志）
        self.moved = False          # 粘性：一旦切走就一直 True
        self.announced = False      # “切到别的标签页”这句说过没有（循环和收尾都会问）
        self._at = 0.0

    def poll(self) -> bool:
        """人切走了没有。自带节流（每 every 秒才真查一次）。"""
        if self.moved:
            return True
        now = time.time()
        if now - self._at < self.every:
            return False
        self._at = now
        try:
            current = _front_page(self.ctx, deep=False)
        except Exception:                      # noqa: BLE001
            return False
        if current is not None and current is not self.page:
            self.moved = True
        return self.moved

    def why(self) -> str:
        """给日志用的一句话：为什么停了（带上是哪一页停的）。"""
        who = self.label or "这一页"
        return (f"你已经切到别的标签页了，{who}先停在原处"
                "（再按“滚动”滚现在看的那页，或切回来接着滚）")

    def stop_note(self, log) -> None:
        """切走了就说明一次——滚动循环和收尾都会问它，别记两遍。"""
        if self.moved and not self.announced:
            self.announced = True
            log(self.why())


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

    label = _tab_label(page, fallback="当前标签页")
    ctl.job_scroll_label = label
    log(f"不翻页、不改动页面，{label}直接滚到底（一直滚到没有新内容为止）")
    view = _window_metrics(page)
    height = _page_height(page)
    size_note = f"，可视区域 {view[0]}×{view[1]}" if view else ""
    log(f"{label}页面高度 {height}px{size_note}")
    if height:
        secs = round(height / max(1, int(cfg.speed)), 1) or 0.1
        log(f"按 {cfg.speed}px/s 滚到底约需 {secs} 秒；运行中拖“拖动调速”可随时加减")
    log(f"开始滚动：{label}，可用“暂停/停止”随时中断")

    # 只滚当前标签页：滚的过程中人切走了就停（见 _TabWatch），不在后台空转
    watch = _TabWatch(_page_ctx(page), page, label=label)
    # 上限放宽到 60 分钟：无限下拉的页面高度会长，20 分钟容易半路停
    try:
        _scroll_through(page, cfg, ctl, log, max_minutes=60.0, follow_pending=True,
                        tab_watch=watch)
    finally:
        ctl.job_scroll_label = ""
    if ctl.stopped:
        return
    if watch.moved:
        watch.stop_note(log)      # 那句“切到别的标签页”循环里报过就不再重复
        return
    final = _page_height(page)
    if final and final != height:
        log(f"已滚到底：{label}页面高度从 {height}px 增长到 {final}px（懒加载内容已展开）")
    else:
        log(f"已滚到底：{label}页面高度 {final or height}px")


def _rescroll_page(page, cfg: Config, ctl: Controller, log, watch=None) -> None:
    """“再滚一遍”：不重新抓取、不重新合并，从当前位置往下滚到底。

    **不回到顶部**：停在哪儿就从哪儿接着走——看到一半想继续看、或中途调过速度
    再走一段，都按你现在的位置来。想从头看先自己滚上去（或按 Home）。
    page 由调用方决定：给的是窗口里正在看的那个标签页（见 _front_page），
    所以网址栏填什么都不影响它滚哪一页；**人切到别的标签页就停**（见 _TabWatch）。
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

    label = _tab_label(page, fallback="当前标签页")
    start_y = _scroll_y(page)
    bottom = _bottom_gap(page)
    if bottom is not None and start_y >= bottom - 4:
        log(f"这一页已经在最底部，没东西可滚：{label}（想从头看：先手动滚上去，或按 Home）")
        if bar:
            _set_bar(page, bar)
        return

    ctl.job_scroll_label = label
    log(f"重新滚动：{label} 从当前位置 {int(start_y)}px 往下滚，按当前“滚动速度”滚到底（不回顶部）")
    watch = watch or _TabWatch(_page_ctx(page), page, label=label)
    try:
        _scroll_through(page, cfg, ctl, log, max_minutes=60.0, follow_pending=True,
                        tab_watch=watch)
    finally:
        ctl.job_scroll_label = ""
    if bar:
        _set_bar(page, bar)          # 恢复合并页左下角的“已合并 N 页 · M 张图”
    if watch.moved:
        watch.stop_note(log)      # 那句“切到别的标签页”循环里报过就不再重复
        return
    if not ctl.stopped:
        log(f"已重新滚到底：{label}")


def _page_height(page) -> int:
    try:
        return int(page.evaluate("() => document.documentElement.scrollHeight") or 0)
    except Exception:
        return 0


def _process_page(page, cfg: Config, ctl: Controller, log, n: int, total: int) -> None:
    label = _tab_label(page, fallback="当前标签页")
    log(f"—— 第 {n}/{total} 页 {label}，滚动 {cfg.distance}px（{cfg.speed}px/s）——")
    _prep_page(page, cfg)        # 翻页 / 新标签页打开的这份文档也要装上（右键 + 空格）
    if cfg.reset_top:
        _to_top(page)
        ctl.sleep(0.15)

    start_y = _scroll_y(page)
    ctl.job_scroll_label = label
    try:
        scroll_page(page, cfg, ctl)
    finally:
        ctl.job_scroll_label = ""
    if ctl.stopped:
        return

    moved = _scroll_y(page) - start_y
    if cfg.distance >= 200 and moved <= 1:
        log(f"提示：{label} 页面几乎没有滚动。若站点内层容器在滚动，可把“滚动方式”改成 js")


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
        _arm_space(page, cfg)     # 停下不再顺手撤守卫：空格是热键，下一按不能翻页


def _scroll_distance_wheel(page, cfg: Config, ctl: Controller, distance: int) -> None:
    """滚轮版：按经过时间累计应走的距离，定时派发一批滚轮。"""
    page.mouse.move(*_viewport_center(page))
    tick = 0.05
    done = 0
    acc = 0.0
    last = time.monotonic()

    # 滚轮模式下页面里没有 rAF 滚动器，但“空格守卫”还是要装：否则按空格暂停时
    # 浏览器自己也会把页面往下翻一屏（见 browser_core._arm_space）
    _arm_space(page, cfg)
    try:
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
                return                   # 页面正在跳转时可能失败，交给外层判断
            done += delta
            if not ctl.sleep(tick):
                return
    finally:
        _arm_space(page, cfg)            # 滚完按热键开关恢复，不当成“还给浏览器”


# --------------------------------------------------------------------------- #
# 旁路滚动：任务跑着的时候，顺手把“你看的那页”也滚一遍
#
# 为什么不是再开一条线程：Playwright 的同步接口只认创建它的那条线程，第二条线程
# 拿不到 Page（见 BrowserSession 的说明）。但主任务并不是一直忙——合并下载每 0.4
# 秒才 tick 一次，中间大段空转。这里就借那些空档干活：一次只发一两条很小的
# evaluate，位移仍然交给页面里的 rAF 逐帧推进。
#
# 于是“暂停 / 调速实时”就成立了：页面自己帧帧在走，Python 只在空档里把“新速度 /
# 停一下”推下去，延迟不超过 min_gap（0.15 秒）——不需要 async 重写，也不开第二
# 条 CDP 连接。
#
# 唯一的规矩：只滚“你看的那页”，而且那页不能正是任务自己在滚的那页（否则两条
# 指令抢同一个 scrollY，页面会乱跳）。
# --------------------------------------------------------------------------- #
class SideScroller:
    def __init__(self, ctx, cfg: Config, ctl: Controller, log, job_page=None) -> None:
        self.ctx = ctx
        self.cfg = cfg
        self.ctl = ctl
        self.log = log or (lambda *_: None)
        self.job_page = job_page          # 任务自己那页：不能同时被旁路滚
        self.page = None
        self.label = ""                   # 旁路滚的是哪页（日志里写清目标标签页）
        self.watch = None                 # 盯“人有没有切到别的标签页”（见 _TabWatch）
        self.state = "idle"               # idle / arming / running / done
        self.speed = 0
        self.paused = False
        self.arm_at = 0.0
        self.last_y = None
        self.bottom_seen = None
        self.at_from = None               # 到页底的时刻（页面还可能继续长高）
        self.still_from = None            # 纹丝不动的起始时刻
        self.min_gap = 0.05               # 暂停 / 调速的检查间隔（没变就不发 evaluate）
        self.probe_every = 0.5            # 读 y / 页面高度（到底没有）的间隔
        self.at_bottom_secs = 2.0         # 到底后再等这么久没长高就算滚完
        self.still_secs = 20.0            # 这么久纹丝不动就不再干等
        self._last_pump = 0.0
        self._last_probe = 0.0
        self._menu_muted = False          # 这一页的右键菜单守卫装上了没有

    # ---------------------------- 对外 ---------------------------- #
    def running(self) -> bool:
        return self.state in ("arming", "running")

    def pending(self) -> bool:
        """还在滚，或者请求刚排上还没开滚。"""
        return self.running() or self.ctl.has_side_scroll()

    def close(self) -> None:
        """任务收尾时调用：还在滚就停下并说明，不会悄悄留个一直在动的页面。"""
        if self.state in ("arming", "running"):
            if self.page is not None:
                _smooth_stop(self.page)
            self.log(f"旁路滚动：任务收尾了，{self._who()} 先停下")
        self.state = "done"
        self.ctl.side_active = False
        self.ctl.side_scroll_label = ""

    def _who(self) -> str:
        """日志里“目标标签页”的称呼：认出来了就用标题，没有就说目标标签页。"""
        return self.label or "目标标签页"

    def pump(self) -> None:
        """由 Controller.sleep() 在每个空档里调；不看调用频率，自己节流。"""
        now = time.time()
        if now - self._last_pump < self.min_gap:
            return
        self._last_pump = now

        # idle 还没接过活；done 是上一轮滚完了（或没滚成）——**done 也要接活**：
        # 同一个任务里滚完第一遍后，用户再按空格 / 点滚动会排第二个请求，之前这里
        # 只认 idle，请求被永远留在了 Controller._side 里，导致收尾的
        # `while side.pending()` 死等、任务永远不收尾（合并看起来下完了，其实卡住）。
        if self.state in ("idle", "done"):
            req = self.ctl.take_side_scroll()
            if req is not None:
                self._begin(req)
            return

        if self.state == "arming":
            if now < self.arm_at:
                return
            if not _smooth_start(self.page, self.speed, 0):
                self._finish(f"旁路滚动：{self._who()} 启动不了脚本滚动，先用滚轮自己看")
                return
            self.state = "running"
            self.last_y = _scroll_y(self.page)
            self.ctl.side_active = True
            if not self._menu_muted:
                # 滚起来之后再装：`_mute_menu` 要 evaluate，冷页面上可能要等几百毫秒，
                # 放在起步前会把“按下重新滚动”到“真的开始滚”这段拖长
                self._menu_muted = True
                _mute_menu(self.page, self.cfg)
            self.log(f"旁路滚动：{self._who()} 已起步（{self.speed}px/s）——下载照常，暂停 / 调速立刻生效")
            return

        if self.state != "running":
            return
        if self.ctl.stopped:
            self._finish(f"旁路滚动：{self._who()} 已停止")
            return
        page = self.page
        if not _page_alive(page):
            self._finish(f"旁路滚动：{self._who()} 被关掉了，停止")
            return
        if self.watch is not None and self.watch.poll():
            self._finish("旁路滚动：" + self.watch.why())
            return

        # 暂停 / 继续：页面里的 rAF 停住但位置留着，继续时从原处接着走
        if not self.ctl.running:
            if not self.paused:
                _smooth_set(page, paused=True)
                self.paused = True
            return
        if self.paused:
            _smooth_set(page, paused=False)
            self.paused = False

        live = self.ctl.speed_or(self.cfg.speed)
        if live != self.speed:                     # 调速：下一帧就是新速度
            self.speed = live
            _smooth_set(page, speed=live)

        # 到底没有：这个读起来贵一点（两条 evaluate），所以低频探；暂停 / 调速那种
        # “变了才发一条”的检查每 0.05 秒就能跑一次，所以手感是即时的。
        if now - self._last_probe < self.probe_every:
            return
        self._last_probe = now

        y = _scroll_y(page)
        bottom = _bottom_gap(page)
        if bottom is None:
            self._finish(f"旁路滚动：{self._who()} 读不到页面高度（页面在跳转？），先停")
            return

        if y >= bottom - 4:
            # 到底了。合并页那种会随图片继续长高，所以先别收工：高度没再变才算滚完。
            if bottom != self.bottom_seen:
                self.bottom_seen = bottom
                self.at_from = now
            elif self.at_from is not None and now - self.at_from >= self.at_bottom_secs:
                self._finish(f"旁路滚动：{self._who()} 已滚到底")
            self.last_y = y
            self.still_from = None
            return

        self.at_from = None
        if self.last_y is not None and abs(y - self.last_y) < 1:
            if self.still_from is None:
                self.still_from = now
            elif now - self.still_from >= self.still_secs:
                self._finish(f"旁路滚动：{self._who()} 滚了 20 秒页面纹丝不动，先停"
                             "（内容可能在内部容器里滚，或标签页切到后台被浏览器挂了动画）")
                return
        else:
            self.still_from = None
        self.last_y = y

    # ---------------------------- 内部 ---------------------------- #
    def _begin(self, cfg: Config) -> None:
        # 每一轮都从干净的状态开始（上一轮的 done / label / 探测节流都得清掉，
        # 不然第二轮会带着旧页的标签和旧时间戳）
        self.page = None
        self.label = ""
        self.watch = None
        self.speed = 0
        self.paused = False
        self.last_y = None
        self.bottom_seen = None
        self.at_from = None
        self.still_from = None
        self._last_probe = 0.0
        self._menu_muted = False
        self.state = "idle"
        self.ctl.side_active = False
        self.ctl.side_scroll_label = ""
        # 只认“当前标签页”：认不出就不滚，绝不退回任务那页或随便一页
        page = _front_page(self.ctx)
        if page is None:
            self._finish("旁路滚动：认不出浏览器当前是哪个标签页（窗口里没页面，"
                         "或标题跟窗口标题对不上）——把要滚的那页点到前台再点“滚动”")
            return
        label = _tab_label(page, fallback="你看的那页")
        if page is self.job_page:
            self._finish(f"旁路滚动：{label} 正被任务自己滚着，等它跑完")
            return
        if not _smooth_install(page):
            self._finish(f"旁路滚动：{label} 装不上脚本滚动（站点限制），先用滚轮自己看")
            return

        self.page = page
        self.label = label
        self.ctl.side_scroll_label = label
        self.watch = _TabWatch(self.ctx, page, every=0.6, label=label)   # 切页就停（下次泵里就查）
        self.cfg = cfg
        self.speed = self.ctl.speed_or(cfg.speed)
        start_y = _scroll_y(page)
        bottom = _bottom_gap(page)
        if bottom is not None and start_y >= bottom - 4:
            self.log(f"旁路滚动：{label} 已经在最底部，可能没东西可滚（想从头看先手动滚上去）")
        self.state = "arming"
        # 不回顶部了，就不用再等排版：下一个空档（≤50ms）直接起步
        self.arm_at = time.time()
        self.log(f"旁路滚动：{label} —— 从当前位置 {int(start_y)}px 按 "
                 f"{self.speed}px/s 往下滚（不回顶部；下载不停，暂停 / 调速立刻生效）")

    def _finish(self, msg: str) -> None:
        if self.page is not None:
            _smooth_stop(self.page)
            _arm_space(self.page, self.cfg)   # 守卫按热键开关留着，不还给浏览器
        self.state = "done"
        self.ctl.side_active = False
        self.ctl.side_scroll_label = ""
        self.log(msg)


# --------------------------------------------------------------------------- #
# 任务主流程
# --------------------------------------------------------------------------- #
SIDE_DRAIN_MAX_S = 600.0   # 任务收尾等旁路滚动的上限（秒）：兜底，防止收尾永远等下去


def _run_job_on_page(ctx, page, cfg: Config, log, ctl: Controller,
                     headless: bool = False):
    """在已经打开的页面上跑一遍完整流程，返回最终停留的页面。

    “怎么来的浏览器、跑完关不关”不在这里决定：一次性 run_job 和常驻的
    BrowserSession 共用这一份流程，所以这里只碰 ctx / page。

    合并 / 只滚动跑完就直接返回（任务自己结束）：浏览器是常驻的，页面留在窗口里
    不关，再看一遍由界面上“重新滚动”另排一个任务来做。

    另外挂了一个“旁路滚动”（SideScroller）：任务跑着的时候点“重新滚动”，滚的是
    另一个标签页，靠的就是这里的 pump 在任务等待的空档里推进。
    """
    side = SideScroller(ctx, cfg, ctl, log, job_page=page)
    ctl.pump = side.pump
    try:
        page = _run_job_body(ctx, page, cfg, log, ctl, headless)
        # 主任务干完了，但你看的那页还在滚：等它滚完再收尾，这样暂停 / 调速 / 停止
        # 对它照样有效（收尾太早，按钮就都灰了，那页会变成没人管的自动滚动）。
        if side.pending() and not ctl.stopped:
            who = side.label if side.running() else "（目标标签页）"
            log(f"下载 / 翻页这边收尾了，先把“重新滚动”那页 {who} 滚到底"
                "（暂停 / 调速 / 停止照旧可用）")
            # 兜底：不管旁路这边出什么幺蛾子，最多等这么久就收尾——收尾卡住会让整个
            # 任务永远停在“运行中”，自动续篇也就不会触发（2027-01-02 踩过）
            deadline = time.time() + SIDE_DRAIN_MAX_S
            while side.pending() and not ctl.stopped:
                if time.time() > deadline:
                    log("旁路滚动等了太久还没结束：先收尾（下次按空格会重新开始）")
                    side.close()
                    break
                if not ctl.sleep(0.1):
                    break
        return page
    finally:
        ctl.pump = None
        side.close()


def _run_job_body(ctx, page, cfg: Config, log, ctl: Controller, headless: bool):
    if not headless and cfg.page_mode == "merge" and not getattr(cfg, "silent_open", False):
        _maximize(ctx, page, log)     # 合并页要整屏看，可视高度 = 屏幕可用高度（静默时不折腾用户窗口）
    total = max(1, int(cfg.pages))
    state: dict = {}

    if cfg.page_mode == "scroll":
        _run_scroll(page, cfg, ctl, log)
        if not ctl.stopped:
            log(f"只滚动任务结束：{_tab_label(page, fallback='当前标签页')} 页面滚到底就停在原处，窗口不关；"
                "要下一篇就点“开始”（新标签页打开，这页留着）")
        return page

    if cfg.page_mode == "merge":
        merge.run_merge(page, ctx, cfg, ctl, log)
        # set_content 换掉了整份文档，监听器跟着旧文档一起没了，这里补一份
        # （空格守卫尤其要紧：合并完的第一次“按空格开始滚”就靠它别翻那一屏）
        _prep_page(page, cfg)
        if not ctl.stopped:
            if getattr(cfg, "silent_open", False):
                log("合并任务结束：这篇在后台标签页里（没切换过去），停在页面顶部；"
                    "切到那个新标签页就能看")
            else:
                log("合并任务结束：停在页面顶部，不再自动滚动，窗口不关；"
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
def _mute_menu(page, cfg: Config) -> None:
    """右键已经被拿去当“开始”了，就别让浏览器再弹它自己的菜单挡路。

    只在勾着“右键即开始”时生效——不勾时右键不是快捷键，菜单该照常弹。
    拦在页面里（见 `browser_core._install_ctx_menu`），浏览器自己的标签栏 /
    地址栏 / 工具栏拦不到（那是浏览器 UI，不是页面）。
    """
    if getattr(cfg, "right_click_start", False) and page is not None:
        _install_ctx_menu(page)


def _prep_page(page, cfg: Config) -> None:
    """接管一个页面后要装的东西：右键不弹菜单 + 空格归工具。

    **空格必须在用户按下之前就装好**：空格同时是“滚动 / 暂停”的热键，浏览器又把它
    当“向下翻一屏”。等任务真的开滚才装（以前的 `_scroll_through` 里装）已经晚了——
    “合并完第一次按空格开始滚”那一下，浏览器先把页面翻了一屏，才开始滚（见
    `browser_core._arm_space`）。所以每个拿到手的页面（新标签页、翻到下一层的文档、
    `set_content` 之后的合并页）都在这里补一份。
    """
    _mute_menu(page, cfg)
    _arm_space(page, cfg)


def _prep_pages(ctx, cfg: Config) -> None:
    """窗口里已有的标签页全装一遍（用户随时可能切到别的页去按空格）。

    除了逐页装，还要把守卫挂到**上下文**上（`_space_ctx_script`）：用户自己新开的
    标签页不在 `ctx.pages` 里的时候也有守卫，不然那一页按空格就是原生翻屏。
    """
    try:
        _space_ctx_script(ctx, bool(getattr(cfg, "space_pause", True)))
    except Exception:                              # noqa: BLE001
        pass
    try:
        pages = list(ctx.pages)
    except Exception:                              # noqa: BLE001
        return
    for page in pages:
        try:
            _prep_page(page, cfg)
        except Exception:                          # noqa: BLE001 —— 关掉的标签页不算事
            pass


def _callback_takes_tabs(fn) -> bool:
    """这个收尾回调能不能收第三个参数（标签页数）。

    任务收尾时会多报一个“窗口里还有几个标签页”，给合并下完自动续篇用。诊断脚本里
    的回调还是老的两参写法（`lambda m, c: ...`），所以先问一下签名再决定怎么调——
    不然一个诊断脚本就能把浏览器线程打成异常。
    """
    try:
        params = list(inspect.signature(fn).parameters.values())
    except Exception:                          # noqa: BLE001 —— 内建 / 拿不到签名：按新写法试
        return True
    count = 0
    for p in params:
        if p.kind is p.VAR_POSITIONAL:          # `lambda *a: ...` 吃几个都行
            return True
        if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD):
            count += 1
    return count >= 3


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
    MAX_KEPT_PAGES = 3   # 和界面的标签页上限（App.MAX_TABS）对齐：到 3 个就不再开，这里是兜底

    def __init__(self, log, on_finish) -> None:
        self._log = log
        self._on_finish = on_finish     # 任务结束回调：on_finish(msg, can_rescroll[, tabs])
        self._on_finish_tabs = _callback_takes_tabs(on_finish)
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
        self._working = False          # 浏览器线程正在处理一个任务（自动续篇判断“下载空闲”用）

    # ---------------------------- UI 线程 ---------------------------- #
    @property
    def thread(self) -> threading.Thread | None:
        return self._thread

    def is_idle(self) -> bool:
        """浏览器线程手里没活、队列也空了。纯读标志/队列，UI 线程可以调。"""
        return (not self._working) and self._jobs.empty()

    def submit(self, cfg: Config, ctl: Controller, headless: bool = False,
               rescroll: bool = False, arm_only: bool = False) -> None:
        """排一个任务进去；浏览器线程还没起来就先起来。

        rescroll=True：不在新页面里重跑流程，只把窗口里当前那页再滚一遍。
        arm_only=True：不跑任务，只把“空格归工具”按 cfg 推到窗口里所有页面
        （界面上那个热键开关一改就调；这时 ctl 可以是 None）。
        """
        self._ensure_thread()
        self._jobs.put((cfg, ctl, headless, rescroll, arm_only))

    def arm_space(self, cfg: Config) -> None:
        """界面线程用：把空格热键状态推到窗口里已有的页面（没有窗口就什么都不做）。"""
        self.submit(cfg, None, arm_only=True)

    def _sync_space_guard(self, cfg: Config) -> None:
        """浏览器线程用：按 cfg.space_pause 把每一页的空格守卫拨到位。

        界面上“空格即暂停”一改就调；窗口里没有浏览器时什么都不做（下次开页由
        `_prep_page` 按当时的配置装）。
        """
        if not self._alive():
            return
        for page in list(self._ctx.pages):
            try:
                _arm_space(page, cfg)
            except Exception:                          # noqa: BLE001
                pass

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
                if job[1] is not None:
                    job[1].mark_done()
                self._notify("无法启动浏览器", False, None)
            return

        with sync_playwright() as p:
            self._p = p
            while True:
                job = self._jobs.get()
                if job is None:
                    break
                self._working = True
                cfg, ctl, headless, rescroll, arm_only = job
                if arm_only:
                    # 只推“空格归工具”，不跑任务、不动界面状态（改热键开关 / 开机时用）
                    try:
                        if self._alive():
                            self._sync_space_guard(cfg)
                        else:
                            # 桌面上还开着上次的窗口就接管过来装守卫（不新起进程、不新开
                            # 标签页、不动 Cookie）；没有窗口就什么都不做。
                            self._attach_existing(cfg)
                    except Exception as exc:                  # noqa: BLE001
                        detail = str(exc).splitlines()[0] if str(exc) else exc.__class__.__name__
                        self._log(f"空格热键同步失败：{exc.__class__.__name__}: {detail}")
                    if ctl is not None:
                        ctl.mark_done()
                    self._working = False
                    continue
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
                    self._working = False
                    continue        # 停止时界面已更新，不要再发“完成”把状态栏盖掉
                # 顺手报一下窗口里还有几个标签页：合并下完自动续篇按它判断（见
                # App._maybe_auto_next）。只有浏览器线程能碰 ctx.pages，所以在这里数。
                self._notify(msg, can_rescroll, self._tab_count())
                self._working = False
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
        self._log("接上桌面上还开着的浏览器窗口（没新开窗口、没动 Cookie）")
        # 刚接下来就先把“空格归工具”装到每一页上：不然接管后的第一下空格还是会被
        # 浏览器当成“向下翻一屏”（见 _prep_page）
        _prep_pages(ctx, cfg)
        return self._alive()

    def _rescroll_job(self, cfg: Config, ctl: Controller) -> str:
        """把窗口里当前正在看的那页再滚一遍：不重新抓取、不重新合并，也不看网址栏。"""
        if not self._alive() and not self._attach_existing(cfg):
            self._log("没找到能滚的窗口：先在浏览器里打开要滚的网页（或点“开始”打开网址），"
                      "再回来点“重新滚动”")
            return "窗口里还没有页面，没法滚动"
        page = _front_page(self._ctx)
        if page is None:
            self._log("认不出浏览器当前是哪个标签页（好几个标签页开着，窗口标题又对不上"
                      "任何一页的标题）：把要滚的那页点到前台，再点“滚动”")
            return "认不出当前标签页"
        self._page = page          # 记住这次滚的是哪页（下次开任务时好接上）
        # 装守卫**之前**先念一遍现场：这一行是排查“按空格翻了一屏”的唯一凭据——
        # 滚动器无 / 守卫关 / 监听无，跟“三样都正常却还是跳”是完全不同的两个毛病
        self._log("空格守卫现场（按下空格、还没装）：" + _space_state_text(_space_state(page)))
        _prep_page(page, cfg)      # 用户正看的这页（可能是自己手开的标签页）也装上
        label = _tab_label(page, fallback="当前标签页")
        try:
            where = (page.url or "").strip()
        except Exception:
            where = ""
        if where:
            self._log(f"重新滚动：滚当前正在看的这个标签页 {label}（{where}）")
        else:
            self._log(f"重新滚动：滚当前正在看的这个标签页 {label}")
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
            _ = self._ctx.pages
            # is_connected() 和 ctx.pages 都是 Playwright 在 Python 侧的缓存值：
            # 窗口在空闲时被关掉以后它们还是旧样子（不会抛 TargetClosedError），
            # 要到下一次真发命令（比如 new_page）才发现。这里读一次 cookies 做
            # 真正的往返探测——浏览器没了会抛 TargetClosedError。
            probe = getattr(self._ctx, "cookies", None)
            if callable(probe):
                probe()
            return True
        except Exception:
            return False

    def _notify(self, msg: str, can_rescroll: bool, tabs) -> None:
        """把收尾消息交给界面；老的两参回调（诊断脚本）也照样能用。

        第三个参数是“收尾那一刻窗口里还有几个标签页”（读不到给 None），自动续篇
        按它判断该不该开下一篇（见 `App._maybe_auto_next`）。
        """
        if self._on_finish_tabs:
            self._on_finish(msg, can_rescroll, tabs)
        else:
            self._on_finish(msg, can_rescroll)

    def _tab_count(self):
        """窗口里现在还剩几个标签页（读不到给 None）。**只能在浏览器线程调用**。

        合并下完要不要自动续篇就看它（`App.MAX_TABS`，见 `_maybe_auto_next`）：
        每篇 100+ 张图，标签页攒到 3 个就停，别把内存吃满。
        读不到时给 None——调用方按“不续”处理，绝不猜一个 0 出来把窗口堆满。
        """
        if self._ctx is None:
            return None
        try:
            return len([pg for pg in self._ctx.pages if _page_alive(pg)])
        except Exception:                          # noqa: BLE001 —— 窗口刚好被关掉
            return None

    def is_connected(self) -> bool:
        """连着一个窗口没有（纯 Python 判断，任何线程都能调）。

        看护线程（`App._guard_keeper`）每 3 秒问一次，不能让它去碰 `_alive()`——
        那个要读 `ctx.pages`，是浏览器线程的 Playwright 对象，跨线程调不安全。
        """
        return self._ctx is not None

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
        # 程序要放手了：把“空格归工具”还给浏览器。窗口留在桌面上给人继续用，
        # 那页的空格得能正常翻页（没人再管之后按空格 = 我们的热键了）
        if self._ctx is not None:
            try:
                for page in list(self._ctx.pages):
                    try:
                        _space_guard(page, False)
                    except Exception:              # noqa: BLE001
                        pass
            except Exception:                      # noqa: BLE001
                pass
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
            else:
                page = self._open_in_existing(cfg)
                if page is not None:
                    return page
                # 窗口刚好在 _alive() 和 new_page() 之间没了：_open_in_existing 已经把
                # 旧连接断开，下面按“重新打开一个窗口”接着跑
        return self._launch_new(cfg, key, headless)

    def _new_task_page(self, cfg: Config, old):
        """给这次任务开标签页。silent_open 时在后台静默打开（不抢当前标签页）。

        普通情况沿用老行为：`ctx.new_page()` + `bring_to_front()`。
        静默情况用 `_open_background_page`（中键后台开）；实在开不成才退回普通
        `new_page()`，并立刻把原来的页切回前台，把被抢走的前台还回去。
        """
        silent = bool(getattr(cfg, "silent_open", False))
        if not silent:
            page = self._ctx.new_page()
            try:
                page.bring_to_front()      # 新页切到前台，不然可能被旧标签挡住
            except Exception:
                pass
            return page
        opener = self._silent_opener(old)
        page = None
        if opener is not None:
            page = _open_background_page(self._ctx, opener, self._log)
        if page is not None:
            return page
        self._log("退回普通新标签页打开（会闪一下前台）")
        page = self._ctx.new_page()
        if opener is not None:
            try:
                opener.bring_to_front()
            except Exception:
                pass
        return page

    def _silent_opener(self, old):
        """给“中键后台开标签页”挑一个落脚的页面：优先人正在看的那页，其次上一篇。"""
        page = None
        try:
            page = _front_page(self._ctx, deep=False)
        except Exception:                          # noqa: BLE001
            page = None
        if page is not None and _page_alive(page):
            return page
        if old is not None and _page_alive(old):
            return old
        try:
            for pg in self._ctx.pages:
                if _page_alive(pg):
                    return pg
        except Exception:                          # noqa: BLE001
            pass
        return None

    def _open_in_existing(self, cfg: Config):
        """在复用的窗口里新开一个标签页跑这篇；窗口已经没了就返回 None（并断开旧连接）。"""
        old = self._page
        silent = bool(getattr(cfg, "silent_open", False))
        try:
            page = self._new_task_page(cfg, old)
        except Exception as exc:                      # noqa: BLE001
            # 窗口在空闲时被关掉后，Playwright 的 is_connected()/pages 还报旧值（缓存），
            # new_page() 这一下才是真发现：别把这一下当“运行出错”扔掉，断开重开一个。
            detail = str(exc).splitlines()[0] if str(exc) else exc.__class__.__name__
            self._log(f"新标签页没开成（{exc.__class__.__name__}: {detail}）："
                      "上一个浏览器窗口已经关掉了，重新打开一个")
            self._page = None
            self._close_browser()
            return None
        self._page = page
        if silent:
            self._log("复用已打开的浏览器窗口（后台标签页静默打开这篇，不抢当前标签页）")
        else:
            self._log("复用已打开的浏览器窗口（新标签页打开这篇，上一篇留在后面）")
        self._keep_old(old)
        if not cfg.keep_login:
            # 不勾“记住登录状态”时，窗口是复用的，只能把上一个任务的 Cookie 清掉，
            # 效果接近“换个干净的会话”，否则登录态会跨任务带过来。
            try:
                self._ctx.clear_cookies()
            except Exception:
                pass
        _prep_page(page, cfg)
        _prep_pages(self._ctx, cfg)     # 后台留着的旧标签页也一样（切过去按空格同样不翻页）
        return page

    def _launch_new(self, cfg: Config, key: tuple, headless: bool):
        """起一个新窗口（或接上桌面上还活着的那个），并开好这次任务用的页面。"""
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
            silent = bool(getattr(cfg, "silent_open", False))
            self._log("在新标签页里" + ("后台静默打开" if silent else "打开")
                      + "这篇（原来的标签页留着不动）")
            page = self._new_task_page(cfg, None)
        else:
            page = _pick_page(self._ctx)
        self._page = page
        _prep_pages(self._ctx, cfg)    # 窗口里已有的页：右键不弹菜单 + 空格归工具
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
        self._job_scrolls = False        # 这个任务本身是不是在滚页面（“只滚动”/“重新滚动”）
        # 合并下完自动续篇（见 _maybe_auto_next）：_run_cfg 记这次真正开的是哪一篇
        # （和界面上显示的是同一个），_auto_pending 记这次任务收尾后该不该接着开
        # 下一篇（只有合并模式才续）。
        self._run_cfg: Config | None = None
        self._auto_pending = False
        # 自动续篇（见 _maybe_auto_next / _resume_when_tabs_free）：上一次合并正常
        # 收尾后把“下一篇”挂在这里，由 _drain 持续监督两个条件——窗口里标签页
        # 少于 MAX_TABS、且下载空闲——连续确认满足才开。这里存的就是那篇的配置。
        self._auto_deferred: Config | None = None
        self._deferred_n = None          # 上次报过的标签页数，只在数字变了时写日志
        self._auto_ok = 0                # 连续几次探测都满足“少于 3 个且空闲”（防抖）
        self._auto_fail = 0              # 连续几次探测失败（区分“真的没窗口”和“这一拍没问到”）
        self._auto_gen = 0               # 等待批次代号：在途探测结果过期就丢掉
        self._auto_probe_at = 0.0        # 上次发起探测的时间（time.monotonic）
        self._auto_probe_busy = False    # 后台探测线程正在跑
        self._auto_probe_result = None   # (代号, 标签页数或 None)，由探测线程写
        self._auto_probe_lock = threading.Lock()
        self._scroll_btn_text = "滚动"    # 滚动键当前文案：“滚动”/“暂停”（变的时候才 configure）
        self._speed_guard = False        # 调速条 / 输入框互相回写时防循环
        self._speed_after = None         # 调速日志防抖
        self._pending_speed = None
        self._drain_after = None         # 日志队列轮询的 after id（关窗口前要取消）
        self._right = RightClickWatcher()  # 全局右键 = 开始（见 RightClickWatcher）
        self._space = SpaceWatcher()     # 全局空格 = 暂停 / 继续滚动
        # 全局 ← / →：按一下减速 / 加速一档
        self._slow_key = KeyWatcher(self.VK_LEFT, self.ARROW_GAP)
        self._fast_key = KeyWatcher(self.VK_RIGHT, self.ARROW_GAP)
        self._keys_after = None          # 全局按键轮询的 after id（关窗口前要取消）
        self._space_warn_at = 0.0        # 空格被前台判定挡掉时提示的限频时间戳
        self._rc_busy = False            # 右键那一下还没走完（挡住 messagebox 里的重入）
        # 任务跑着时点“开始”/ 按右键：不阻塞界面，排一个“等旧任务收尾就开”的请求，
        # 由 `_pump_pending_start` 在 drain 里接续（see start()）。存 (run_cfg, cfg)。
        self._pending_start: tuple | None = None
        self._pending_ctl: Controller | None = None   # 正在收尾的那个任务的控制器
        self._pending_since = 0.0        # 待启动请求排上的时间（等太久要提醒一句）
        self._pending_warned = False
        # 空格守卫看护（见 _guard_keeper）：纯数据，跨线程读安全
        self._want_guard = bool(self.cfg.space_pause)
        self._closing = False            # 关窗口了没：看护线程看到它就收工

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
            "auto_merge_next": tk.BooleanVar(value=bool(self.cfg.auto_merge_next)),
            "right_click_start": tk.BooleanVar(value=bool(self.cfg.right_click_start)),
            "space_pause": tk.BooleanVar(value=bool(self.cfg.space_pause)),
            "arrow_speed": tk.BooleanVar(value=bool(self.cfg.arrow_speed)),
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
        # 没有“开始前编号 +1”这个勾选框了（2026-12-14）：“开始”/右键一律按下一篇走，
        # 这里只留一行小字说明“这一下会打开哪篇”。
        ttk.Label(opts, textvariable=self.next_hint, foreground="#888780").pack(
            side="left", padx=(10, 0))
        # 合并下完自动续篇单独占一行：塞进选项行会把窗口撑宽（见下面 keys_bar 的说明）。
        # 开关只管“要不要自动接着开”，判定条件（标签页数）写在旁边的小字上。
        next_bar = ttk.Frame(root, padding=(10, 0, 10, 4))
        next_bar.pack(fill="x")
        self.auto_merge_box = ttk.Checkbutton(
            next_bar, text="下完自动下一篇", variable=self.vars["auto_merge_next"]
        )
        self.auto_merge_box.pack(side="left", padx=(0, 8))
        ttk.Label(next_bar, text="（合并下载完、窗口里标签页少于 %d 个时自动开编号 +1 那篇）"
                  % self.MAX_TABS, foreground="#888780").pack(side="left")
        # 三个全局热键开关单独一行：塞在选项行里会把窗口撑得太宽
        keys_bar = ttk.Frame(root, padding=(10, 0, 10, 4))
        keys_bar.pack(fill="x")
        # 全局右键：在浏览器 / 桌面上按右键也等于点“开始”（开关关掉就立刻失效）
        self.right_box = ttk.Checkbutton(
            keys_bar, text="右键即开始", variable=self.vars["right_click_start"]
        )
        self.right_box.pack(side="left", padx=(0, 8))
        if not self._right.available:
            self.right_box.configure(state="disabled")
            self.vars["right_click_start"].set(False)
        # 全局空格：在任何地方按空格 = 暂停 / 继续滚动
        self.space_box = ttk.Checkbutton(
            keys_bar, text="空格即暂停", variable=self.vars["space_pause"],
            command=self._on_space_toggle
        )
        self.space_box.pack(side="left", padx=(0, 8))
        if not self._space.available:
            self.space_box.configure(state="disabled")
            self.vars["space_pause"].set(False)
        # 全局 ← / →：按一下减速 / 加速一档
        self.arrow_box = ttk.Checkbutton(
            keys_bar, text="方向键调速", variable=self.vars["arrow_speed"]
        )
        self.arrow_box.pack(side="left", padx=(0, 8))
        if not self._slow_key.available:
            self.arrow_box.configure(state="disabled")
            self.vars["arrow_speed"].set(False)
        ttk.Label(keys_bar, text="（全局：在浏览器里按也算；← → 每下 %d px/秒）" % self.SPEED_STEP,
                  foreground="#888780").pack(side="left")
        # 网址一变就刷新“点开始会打开哪篇”（始终 +1，没有开关可勾了）
        self.vars["url"].trace_add("write", lambda *_a: self._sync_next_hint())
        self._sync_next_hint()
        self._sync_page_mode()

        bar = ttk.Frame(root, padding=(10, 2, 10, 2))
        bar.pack(fill="x")
        self.start_btn = ttk.Button(bar, text="开始", command=self.start)
        self.start_btn.pack(side="left", padx=4)
        # 一个键管滚动：[滚动] → 滚起来 → 变[暂停] → 点一下定住 → 又变[滚动]。
        # 默认就是“滚动”且一直可点（没任务时点它 = 滚当前窗口里那一页）。
        self.pause_btn = ttk.Button(bar, text="滚动", command=self.toggle_pause)
        self.pause_btn.pack(side="left", padx=4)
        self.stop_btn = ttk.Button(bar, text="停止", command=self.stop, state="disabled")
        self.stop_btn.pack(side="left", padx=4)
        ttk.Label(bar, text="（滚你正在看的那页；下载中也能点）",
                  foreground="#888780").pack(side="left")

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
        # 空格已经被全局快捷键占用了：把按钮类自己的 <space> 绑定摘掉。否则焦点停在
        # 某个按钮 / 复选框上时（点过它就有了），一次空格会“按一下按钮 + 切一次暂停”
        # 各来一遍，正好抵销。Entry / Text 的 <space> 必须留着——网址、选择器还得能打空格。
        for cls in ("TButton", "TCheckbutton", "TRadiobutton", "TCombobox", "TMenubutton"):
            try:
                self.root.unbind_class(cls, "<space>")
            except tk.TclError:
                pass
        self._drain_after = self.root.after(120, self._drain)
        # 全局按键轮询：一直跑（关开关时只是不触发，这样无论什么时候勾上都立刻生效）
        if self._right.available or self._space.available or self._slow_key.available:
            self._keys_after = self.root.after(self.KEY_POLL_MS, self._tick_global_keys)
            if (self.vars["right_click_start"].get() or self.vars["space_pause"].get()
                    or self.vars["arrow_speed"].get()):
                self.log("全局快捷键：右键 = 开始，空格 = 暂停 / 滚动，← → = 减速 / 加速"
                         "（选项里可关；任务跑着时右键不打断）")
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
            target = self.ctl.scroll_target()
            if target:
                self.log(f"滚动速度改为 {value}px/s（{target} 已生效）")
            else:
                self.log(f"滚动速度改为 {value}px/s（已生效）")

    # ---------------------------- 编号递增 ---------------------------- #
    def _sync_next_hint(self) -> None:
        """网址栏旁的小字：说清“点这一下开始会打开哪篇”（编号一律 +1，没有开关了）。"""
        if not getattr(self, "next_hint", None):
            return
        url = self.vars["url"].get().strip()
        if not url:
            self.next_hint.set("")
            return
        hit = pick_url_number(url)
        if hit is None:
            # 不拦人：那种站点（.../list?p=2）本来就没编号可加，原样打开
            self.next_hint.set("网址里没有编号：原样打开")
            return
        _, number, width = hit
        self.next_hint.set(f"点开始 = {number + 1:0{width}d}")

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
        self.auto_merge_box.configure(state="normal" if is_merge else "disabled")
        if is_merge:
            self.status.set("合并模式：第 1 页若带整组图片地址就直接排一页，否则逐页抓取拼成一页；合并后不自动滚动")
        elif by_url:
            self.status.set("URL 递增模式：网址填第一页，如 .../3738.html")
        elif pure_scroll:
            self.status.set("只滚动模式：打开网址后一路滚到底，不翻页、不改动页面")
        else:
            self.status.set("就绪")

    # ---------------------------- 开机探窗口 ---------------------------- #
    GUARD_POLL_S = 3.0          # 看护间隔：只读问一句“窗口在不在”，1ms 的本地 HTTP

    def _probe_existing(self) -> None:
        """开机问一句“上次那个浏览器窗口还在吗”，然后留个看护盯着它出现。

        只查 CDP 的 HTTP 接口，不新起窗口；探到就顺手把空格守卫装上（只接管、不新开
        标签页、不动 Cookie）。不装的话，“程序刚打开、还没点过任何按钮”的第一下空格
        照样会被浏览器当成翻页——装守卫和按键同时到，装不赢。

        看护是给“程序先开、浏览器后开”准备的：窗口一出现（或者被手动关掉又重开），
        3 秒内就会被接管装好守卫，用户按下空格之前它已经在页面里了。
        """
        threading.Thread(target=self._guard_keeper, name="guard-keeper", daemon=True).start()

    def _arm_guard_once(self) -> bool:
        """探一次窗口：在、而且还没接管、热键还开着 → 接管装守卫。装上了返回 True。

        单独拎出来是为了能直接测（`_guard_keeper` 只是把它按 3 秒一次循环）。
        """
        if not self._want_guard or self.session.is_connected():
            return False
        try:
            count = existing_page_count()
        except Exception:                          # noqa: BLE001
            return False
        if count <= 0:
            return False
        self.log(f"桌面上开着浏览器窗口（{count} 个网页）：接管过来装空格守卫（不新开标签页）")
        try:
            self.session.arm_space(replace(self.cfg, space_pause=True))
        except Exception:                          # noqa: BLE001 —— 装不上不影响开机
            return False
        return True

    def _guard_keeper(self) -> None:
        """每 3 秒探一次，直到关窗口为止（daemon 线程，随程序退出）。"""
        while not self._closing:
            try:
                self._arm_guard_once()
            except Exception:                      # noqa: BLE001 —— 看护绝不能把程序带崩
                pass
            time.sleep(self.GUARD_POLL_S)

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
                    if self._pending_start is not None:
                        # 有排着等开始的新任务：这条“完成”不刷状态，紧接着就开新的
                        continue
                    if self.ctl is not None and self.ctl.stopped:
                        continue          # 已点“停止”：状态栏保持“已停止”，别被迟到的消息盖掉
                    if isinstance(payload, tuple):
                        # (msg, can_rescroll) 是老格式；(msg, can_rescroll, tabs) 多了
                        # “收尾时窗口里还有几个标签页”，自动续篇要用（见 _maybe_auto_next）
                        msg, can_rescroll = payload[0], (payload[1] if len(payload) > 1 else False)
                        tabs = payload[2] if len(payload) > 2 else None
                    else:
                        msg, can_rescroll, tabs = payload, False, None
                    self._finish(msg, can_rescroll, tabs)
        except queue.Empty:
            pass
        # 任务跑着时点过“开始”：旧任务一收尾就接上（不阻塞界面，见 start()）
        self._pump_pending_start()
        # 挂起中的自动续篇：标签页关到少于 3 个就自己接着开（见 _resume_when_tabs_free）
        self._resume_when_tabs_free()
        # 旁路滚动滚到底是浏览器线程自己收的尾（不发“完成”给 UI），按钮得在这里跟上：
        # 滚完了就回到 [滚动]，还在滚就一直是 [暂停]。文本没变时 _sync 什么都不做。
        self._sync_scroll_btn()
        try:
            self._drain_after = self.root.after(120, self._drain)
        except tk.TclError:
            self._drain_after = None       # 窗口已经关了，别再排下一次

    # ---------------------------- 全局按键：右键 = 开始 / 空格 = 暂停 / ←→ = 调速 ---------------------------- #
    KEY_POLL_MS = 40        # 轮询间隔：25 次/秒，人手按键远慢于这个
    VK_LEFT, VK_RIGHT = 0x25, 0x27   # 键盘上的 ← / →
    ARROW_GAP = 0.08        # 秒：← → 是“按一下跳一档”，连按要能连续生效，所以只挡抖动
    SPEED_STEP = 100        # 每按一下 ← / → 改多少 px/秒
    SPEED_MIN = 20          # 和调速滑块的下限对齐
    MAX_TABS = 3  # 窗口里最多留这么多个标签页：自动续篇少于这个数才续，到数了“开始/右键”直接无效
    AUTO_NEXT_PROBE_S = 2.0  # 秒：监督轮询间隔（_drain 每 120ms 叫，靠这个节流；探测放后台线程）
    AUTO_NEXT_CONFIRM = 2    # 连续几次探测都满足“标签页 < 3 且空闲”才续篇（防刚关页/刚收尾的抖动）
    AUTO_NEXT_FAIL_MAX = 3   # 连续几次探测失败才认定窗口没了（单次超时不当成 0 个标签页）

    def _tick_global_keys(self) -> None:
        """每 40ms 问一次“右键 / 空格 / ← / → 刚按下了吗”。全在 Tk 线程里。"""
        self._keys_after = None
        try:
            if self._right.poll() and self.vars["right_click_start"].get():
                self._on_right_click()
            if self._space.poll() and self.vars["space_pause"].get():
                self._on_space()
            # 方向键始终 poll（更新“按着没”的状态），开不开只决定要不要真改速度——
            # 否则关着的时候按下的那一下会被记成“已经按着”，重新勾上后第一下就漏了
            slow, fast = self._slow_key.poll(), self._fast_key.poll()
            if self.vars["arrow_speed"].get():
                if slow:
                    self._on_arrow(-self.SPEED_STEP)
                if fast:
                    self._on_arrow(+self.SPEED_STEP)
        except Exception:                     # noqa: BLE001 —— 快捷键绝不能把界面带崩
            pass
        try:
            self._keys_after = self.root.after(self.KEY_POLL_MS, self._tick_global_keys)
        except tk.TclError:
            self._keys_after = None           # 窗口已经关了

    def _on_arrow(self, delta: int) -> None:
        """← / → = 减速 / 加速一档。

        改的是界面上那个速度值，所以走的是输入框同一条路：滑块跟着动、小字跟着变，
        任务跑着的时候还会立刻下发给正在滚的页面（`_apply_speed`）。
        只卡下限：用户手输过 6000 就继续在 6000 附近调，别被滑块的 5000 拉回去。
        """
        try:
            current = int(float(self.vars["speed"].get()))
        except (TypeError, ValueError):
            current = int(self.cfg.speed)     # 输入框正处于 “8” 这种中间态，退回到上次的值
        value = max(self.SPEED_MIN, current + delta)
        if value == current:
            return                            # 已经到底了，别白写一遍变量
        self.vars["speed"].set(str(value))    # 触发 _on_speed_text：滑块 + 立刻下发

    def _on_space(self) -> None:
        """空格 = 滚动 / 暂停（和按钮完全同一条路：没在滚就先滚起来，在滚就定住）。

        **没在跑的时候**只放行两种“你确实在看图”的场景，其余保持安静——全局空格
        是系统级轮询，在任何程序里打字都会命中，随便放行就等于“在记事本里打个空格，
        浏览器自己滚起来”：

        - 工具窗口在前台、焦点不在输入框 → 放行（和点 `[滚动]` 一样）；
        - 浏览器在前台 → 放行（看图时人就在浏览器里按空格，工具窗口在后台）。

        有任务在跑时不受限制：那时空格只是暂停 / 继续，误触最多停一下。

        被挡住的那两种情况的**都要在日志里说一句**：不写日志的话，“按了空格什么都
        没发生、页面却翻了一屏”就分不清是守卫没装好，还是这一下根本没进热键。
        """
        if not self._running():
            if self._app_in_front():
                if self._typing_focus():
                    self._space_miss("焦点在本工具的输入框里（那里空格是打字）")
                    return             # 在网址栏里打空格，那是打字，不是热键
            elif not self._browser_in_front():
                _, exe = _foreground_owner()
                self._space_miss("当前前台是「%s」，既不是浏览器也不是本工具"
                                 % (exe or "认不出的程序"))
                return                 # 记事本 / 微信 / 别的地方，别凭空把浏览器滚起来
        self.toggle_pause()

    def _space_miss(self, why: str) -> None:
        """空格这一下没进热键，记一行（限频 2 秒，连按两下不刷屏）。"""
        now = time.monotonic()
        if now - self._space_warn_at < 2.0:
            return
        self._space_warn_at = now
        self.log("空格没生效：%s——这次不算（把浏览器窗口点到前台再按一次）" % why)

    def _on_space_toggle(self) -> None:
        """“空格即暂停”勾上 / 取消：立刻推到窗口里已有的页面。

        空格守卫是装在页面里的（`browser_core._arm_space`）。不推的话：取消勾选后
        那几页的空格还被我们拦着——浏览器里按空格不翻页；勾上又得等下一次开滚才生效。
        所以开关一动就同步一次（没有浏览器窗口时是空操作）。

        这里不走 `_read_config`：网址 / 速度正打到一半时报错弹窗太吵，热键只关心那一个
        布尔值，其余字段沿用上次的配置。
        """
        try:
            cfg = replace(self.cfg, space_pause=bool(self.vars["space_pause"].get()))
        except Exception:                      # noqa: BLE001
            return
        self._want_guard = cfg.space_pause     # 看护线程据此决定要不要去接管窗口
        self.session.arm_space(cfg)
        self.log("空格热键：%s（已在窗口里的页面上生效）"
                 % ("开——页面里的空格归工具，浏览器不再自己翻页"
                    if cfg.space_pause else "关——空格还给浏览器当翻页"))

    def _app_in_front(self) -> bool:
        """本程序的窗口是不是当前前台窗口（只看进程，不认具体哪个子窗口）。"""
        return _foreground_owner()[0]

    def _browser_in_front(self) -> bool:
        """当前前台窗口是不是浏览器。

        看图的时候人是在浏览器里按空格的，工具窗口在后台——这时也放行，不然
        “先滚动后暂停”这条只在点过工具窗口之后才成立。
        """
        mine, exe = _foreground_owner()
        return (not mine) and exe in BROWSER_EXES

    def _typing_focus(self) -> bool:
        """焦点是不是在输入框里（网址 / 选择器 / 下拉框）——那儿打空格是打字，不是热键。

        日志框（Text，disabled）不算：它收不到字符，空格在里面本来就该照常管滚动。
        """
        try:
            widget = self.root.focus_get()
        except (KeyError, tk.TclError):
            return False
        if widget is None:
            return False
        try:
            return widget.winfo_class() in ("Entry", "TEntry", "TCombobox")
        except tk.TclError:
            return False

    def _on_right_click(self) -> None:
        """右键命中 = 点一下“开始”。

        任务跑着的时候也照点：语义和按钮完全一致——先让当前任务收尾，收尾完再开
        新的（见 `start()` 的 `_pending_start`）。这样右键不会“打断”得莫名其妙，
        也不会两个任务抢同一个 Controller。
        """
        if self._rc_busy:
            return                            # 上一按还在走（比如正弹参数错误的对话框）
        self._rc_busy = True
        try:
            # 只说“按下了”：到标签页上限 / 参数不对时 start() 紧接着会写清为什么不算数，
            # 这里再喊一句“已开始”就成了假话
            self.log("右键按下了：等同点了一下“开始”")
            self.start()
        finally:
            self._rc_busy = False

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
            auto_merge_next=bool(self.vars["auto_merge_next"].get()),
            right_click_start=bool(self.vars["right_click_start"].get()),
            space_pause=bool(self.vars["space_pause"].get()),
            arrow_speed=bool(self.vars["arrow_speed"].get()),
        )

    def start(self) -> bool:
        """点“开始”= 打开网址里那篇的**下一篇**（编号一律 +1）。

        任务跑着的时候按钮**不灰**（也不再靠“先点停止”）：点下去先让当前任务收尾，
        收尾完成后再开新的——两种情况界面都不卡：
        - 当前任务还活着：只发 `request_close()`（滚动循环 / 下载等待最多 0.4 秒就
          看到它），请求记进 `_pending_start`，`Controller.done` 一置位就由
          `_pump_pending_start` 接着开。不在 UI 线程里 `wait_done()` 干等。
        - 没有任务：直接 `_launch()`。
        浏览器窗口始终复用，新任务在新标签页里跑，上一篇留着。

        **标签页到上限就什么都不做**（`MAX_TABS`，2026-12-14）：窗口里已经 3 个了，
        再开就是第 4 个——每篇 100+ 张图，攒多了吃内存。这种“没开成”返回 False，
        让调用方（右键、测试）知道这一下没生效。
        """
        # 先看标签页，后读参数：到上限时连“网址没填”之类的弹窗都不该弹（右键是热键，
        # 一弹窗就没法继续按了）。
        tabs = self._tab_count_now()
        if tabs is not None and tabs >= self.MAX_TABS:
            self.status.set(f"标签页已满 {self.MAX_TABS} 个 · 先关掉一个再点开始")
            self.log(f"标签页到上限了（窗口里 {tabs} 个，最多留 {self.MAX_TABS} 个）："
                     f"这次“开始 / 右键”不算数，先关掉一个标签页再点")
            return False

        cfg = self._read_config()
        if cfg is None:
            return False

        # 网址栏里那篇当作“已经下过的那篇”：本次一律打开它的编号 +1。
        # 只算一个本地变量，下面真要开跑时才写回界面 / 配置——中途放弃不会白跳一篇。
        run_cfg = self._next_url_config(cfg)
        if run_cfg.url != cfg.url:
            self.log(f"编号 +1：{cfg.url.rsplit('/', 1)[-1]} → "
                     f"{run_cfg.url.rsplit('/', 1)[-1]}")

        if self._pending_start is not None:
            self.log("已经在等上一个任务收尾了，这次不算数（收尾后会自动开始）")
            return False

        if self._running():
            ctl = self.ctl
            if ctl is not None and not ctl.done:
                self._pending_start = (run_cfg, cfg)
                self._pending_ctl = ctl
                self._pending_since = time.monotonic()
                self._pending_warned = False
                self.status.set("正在结束当前任务，随后开始新的…")
                self.log("开始：先让当前任务收尾（浏览器窗口复用、不新开），完了直接开这一篇")
                ctl.request_close()       # 不阻塞：收尾在浏览器线程里走
                return True
            # 上一个任务其实已经跑完了，只是“完成”消息还没轮到界面：直接开新的
            self._busy = False
            self._job_scrolls = False

        self._launch(run_cfg, cfg)
        return True

    def _tab_count_now(self) -> int | None:
        """窗口里现在有几个网页；数不出来返回 None（别拿探失败去拦人）。"""
        try:
            return existing_page_count()
        except Exception:                      # noqa: BLE001
            return None

    def _pump_pending_start(self) -> None:
        """有排着等开始的新任务时，等旧任务真的收尾（`Controller.done`）就接手。

        由 `_drain` 每 120ms 叫一次。旧任务被 `request_close()` 掐掉时浏览器线程
        不会发“完成”消息（见 `BrowserSession._main` 里 `if ctl.stopped: continue`），
        所以这里认的是控制器上的事件，不是队列消息。
        """
        if self._pending_start is None:
            return
        ctl = self._pending_ctl
        if ctl is not None and not ctl.done:
            # 正常情况 1 秒内就收尾了（滚动循环 / 下载队列每 0.4 秒看一次停止标志）；
            # 十秒还在等，说明卡在某个页面请求上——提醒一句，避免看着像没反应。
            if not self._pending_warned and time.monotonic() - self._pending_since > 10.0:
                self._pending_warned = True
                self.log("上一个任务还没停下来（可能卡在打开页面 / 等响应）：它一收尾就开新的，"
                         "不想等可以点“停止”取消这次排队")
            return
        run_cfg, cfg = self._pending_start
        self._pending_start = None
        self._pending_ctl = None
        self._pending_warned = False
        self._busy = False               # 旧任务已收尾：别让它挡住 _running()
        self._job_scrolls = False
        self.log("上一个任务已收尾，接着打开这一篇")
        self._launch(run_cfg, cfg)

    def _auto_reset_wait(self) -> None:
        """清掉“等续篇”状态，并让在途的旧探测结果作废。"""
        self._auto_deferred = None
        self._deferred_n = None
        self._auto_ok = 0
        self._auto_fail = 0
        self._auto_gen += 1
        with self._auto_probe_lock:
            self._auto_probe_result = None

    def _download_idle(self) -> bool:
        """现在算不算“下载空闲”：没有任务在跑 / 排队 / 旁路滚动，浏览器线程也没活。"""
        if self._busy or self._pending_start is not None:
            return False
        if self._running():
            return False
        ctl = self.ctl
        if ctl is not None:
            if not ctl.done:
                return False
            if ctl.side_active or ctl.has_side_scroll():
                return False
        return self.session.is_idle()

    def _start_probe_thread(self, fn) -> None:
        """起后台线程跑一次标签页探测（单独拎出来，测试里可改成同步执行）。"""
        threading.Thread(target=fn, name="auto-next-probe", daemon=True).start()

    def _auto_probe_worker(self, gen: int) -> None:
        """后台数标签页：探不到给 None，绝不把超时当成 0。"""
        try:
            n = probe_page_count()
        except Exception:                      # noqa: BLE001
            n = None
        with self._auto_probe_lock:
            self._auto_probe_result = (gen, n)
            self._auto_probe_busy = False

    def _launch(self, run_cfg: Config, cfg: Config | None = None) -> None:
        """真的把任务交给浏览器线程（新开一个 Controller，界面切到“运行中”）。"""
        # 已经开始新的了（手动点“开始”或续篇自己接手）：之前等着的“下一篇”作废，
        # 在途的旧探测结果也作废，不然它会在这篇下完之后再插一篇，变成连开两篇。
        self._auto_reset_wait()
        save_config(run_cfg)
        self.ctl = Controller()
        self.ctl.set_speed(run_cfg.speed)   # 以界面当前值为准，运行中随时可改
        self.status.set("运行中…")
        # 记下这次真正开的是哪一篇、以及收尾后要不要自动续篇（见 _maybe_auto_next）
        self._run_cfg = run_cfg
        self._auto_pending = (run_cfg.page_mode == "merge")
        # 开始按钮**一直可点**：跑着时点它 = 先结束当前任务再开新的（见 start()）。
        self.start_btn.configure(state="normal")
        self.stop_btn.configure(state="normal")
        self._busy = True
        self._job_scrolls = (run_cfg.page_mode == "scroll")   # 只为“暂停”判断有没有滚动可停
        # 只滚动任务马上开始滚 → 按钮显示 [暂停]；合并 / 翻页任务主流程不滚 →
        # 还是 [滚动]，点一下就能旁路滚你看的那一页。
        self._sync_scroll_btn(force=True)
        self._worker(run_cfg, self.ctl)
        if cfg is not None:
            self._show_run_url(cfg, run_cfg)

    def _next_url_config(self, cfg: Config) -> Config:
        """本次要打开的配置：网址里的编号一律 +1（“开始前编号 +1”那个开关已经去掉）。

        网址栏里那篇就当“已经下过的那篇”，所以点一次就是下一篇——下完随手点开始 /
        右键也不会把同一页重开一遍。

        网址里没有可递增的编号（比如 .../list?p=2）就原样打开：那种站点本来就没编号
        可加，不能因为没开关了就把它挡在门外（`_sync_next_hint` 会写小字说明）。
        """
        next_url = bump_url_number(cfg.url)
        return cfg if next_url is None else replace(cfg, url=next_url)

    def _show_run_url(self, cfg: Config, run_cfg: Config) -> None:
        """任务已经交给浏览器线程：把界面上的网址换成“正在打开的这篇”。"""
        if run_cfg.url == cfg.url:
            return
        self.vars["url"].set(run_cfg.url)     # 触发 trace，小字跟着变成“点开始 = 3745”

    def _worker(self, cfg: Config, ctl: Controller) -> None:
        """把任务交给常驻浏览器线程（UI 线程只排队，不碰 Playwright 对象）。"""
        self.session.submit(cfg, ctl)
        self.thread = self.session.thread      # 只用来显示 / 调试，线程本身由 session 管

    def _job_finished(self, msg: str, can_rescroll: bool = False, tabs=None) -> None:
        """浏览器线程跑完一个任务 → 通知 UI（只在队列里排，不直接碰控件）。

        tabs 是收尾那一刻窗口里的标签页数（浏览器线程数的，UI 线程不碰 Playwright
        对象）——合并下完要不要自动续篇就看它，见 `_maybe_auto_next`。
        """
        self.q.put(("done", (msg, can_rescroll, tabs)))

    def rescroll(self) -> None:
        """把窗口里当前正在看的那一页再滚一遍：不重新抓取、不重新合并、也不看网址栏。

        任务没在跑：另排一个小任务给常驻线程，这样“开始”不会被卡住，滚的时候也
        照样能暂停 / 停止。
        任务正在跑（比如合并还在下图）：走旁路——不排队，直接借任务 tick 的空档
        滚另一个标签页，所以下载照常、暂停 / 调速立刻生效。
        """
        if self._running():
            self._rescroll_beside()
            return
        cfg = self._read_config(strict=False, require_url=False)
        if cfg is None:
            self.log("参数不合法（页数 / 距离 / 速度 / 等待），改好再点“滚动”")
            return
        self.ctl = Controller()
        self.ctl.set_speed(cfg.speed)
        self._busy = True
        self._job_scrolls = True                  # 这个任务本身就是滚动
        self._auto_pending = False                # 滚一遍不算下载，别顺手开下一篇
        # 注意：**不清 `_auto_deferred`**——等续篇时按空格/点滚动只是先滚一下当前页，
        # 等待关系不能就这么被顺手取消（滚的时候 _busy=True，监督会等它滚完再续）。
        self.status.set("滚动中…")
        self.start_btn.configure(state="normal")   # 滚着也能点“开始”：先停再开下一篇
        self.stop_btn.configure(state="normal")
        self._sync_scroll_btn(force=True)
        self.log("滚动：已排上，从当前位置往下滚当前标签页（不回顶部；不重新抓取、不重新合并）")
        self.session.submit(cfg, self.ctl, rescroll=True)

    def _rescroll_beside(self) -> None:
        """任务跑着的时候点“重新滚动”：不排队，让主任务在空档里滚你看的那页。

        只有一次“请求”跨线程：把 Config（纯数据）放进 Controller，浏览器线程在
        每 0.4 秒的 tick 间隙里取走并开滚。Page 对象全程不离开浏览器线程。
        """
        cfg = self._read_config(strict=False, require_url=False)
        if cfg is None:
            self.log("参数不合法（页数 / 距离 / 速度 / 等待），改好再点“滚动”")
            return
        if self.ctl is None or not self.ctl.request_side_scroll(cfg):
            target = self.ctl.scroll_target() if self.ctl is not None else ""
            self.log(f"{target or '这一页'}已经在滚了（或者刚点过还没起步）；"
                     "等它滚到底、或点“停止”再点一次")
            return
        self.log(f"不用等下载：{int(cfg.speed)}px/s 先滚你现在看的那个标签页，下一个空档就起步"
                 "——下载照常，暂停 / 调速立刻生效")
        self._sync_scroll_btn()

    def _scrolling(self) -> bool:
        """现在有没有“在滚的东西”：任务本身在滚，或者旁路正在滚 / 刚排上还没起步。"""
        if self._job_scrolls:
            return True
        ctl = self.ctl
        return bool(ctl is not None and (ctl.side_active or ctl.has_side_scroll()))

    def toggle_pause(self) -> None:
        """一个键管滚动：没在滚就滚起来，正在滚就暂停，暂停中接着滚。

        顺序是“先滚动、后暂停”：按钮默认是 [滚动]，点下去开始滚当前那一页（走
        rescroll()，不重新抓取 / 不重新合并），滚起来之后才变成 [暂停]。

        “暂停”只管滚动：只把正在滚的那页定住，下载和补图照常继续。`Controller.sleep()`
        根本不看暂停标志，只剩滚动循环自己读，所以按下去不会让下载停一拍。
        """
        if self._running() and self._scrolling():
            target = self.ctl.scroll_target() or "目标标签页（还没认出来）"
            if self.ctl.running:                  # 正在滚 → 暂停
                self.ctl.pause()
                self.status.set("已暂停滚动")
                self.log(f"已暂停滚动：{target} 定住不动，下载 / 补图照常继续（点“滚动”接着滚）")
            else:                                 # 暂停中 → 滚动（从原处接着走）
                self.ctl.resume()
                self.status.set("运行中…")
                self.log(f"滚动：{target} 从原处接着走（下载本来就没停过）")
            self._sync_scroll_btn(force=True)
            return
        # 没在滚：把你看的那一页滚起来（任务跑着时走旁路，不占任务队列）
        self.rescroll()
        self._sync_scroll_btn()

    def _sync_scroll_btn(self, force: bool = False) -> None:
        """让按钮文案跟真实状态一致：滚动中 = [暂停]，其余时候 = [滚动]。

        旁路滚动滚到底是浏览器线程自己收的尾，UI 收不到通知，所以 `_drain` 每
        120ms 顺手同步一次；文本没变就什么都不做（不然会一直 configure，闪）。
        """
        want = "暂停" if (self._running() and self.ctl.running and self._scrolling()) else "滚动"
        if force or want != self._scroll_btn_text:
            self._scroll_btn_text = want
            self.pause_btn.configure(text=want, state="normal")

    def stop(self) -> None:
        if self._pending_start is not None:
            # “停止”连排着等开始的那一次也一起取消，不然刚按停止又自己开了一篇
            self._pending_start = None
            self._pending_ctl = None
            self._pending_warned = False
            self.log("已取消等着的下一次开始（“停止”也管排队）")
        if self._auto_deferred is not None:
            # 等续篇也算一种待办，点“停止”一并取消
            self._auto_reset_wait()
            self.status.set("已取消等待 · 不再自动续篇")
            self.log("已取消“等待续篇”：不会自己开下一篇了，想续点“开始”")
            self.stop_btn.configure(state="disabled")
        if self.ctl is not None and self._running():
            self.ctl.stop()
            self._busy = False
            self._job_scrolls = False
            self._auto_pending = False        # 停了就别再自动开下一篇
            self.status.set("已停止 · 浏览器窗口保留，可继续手动查看")
            self.log("已停止：任务结束，浏览器窗口保留；下次“开始”直接复用这个窗口")
            self.start_btn.configure(state="normal")
            self._scroll_btn_text = ""        # 强制刷新：停下后应显示 [滚动]
            self._sync_scroll_btn(force=True)
            self.stop_btn.configure(state="disabled")
            # 停止只结束任务，页面还留在窗口里

    def _finish(self, msg: str, can_rescroll: bool = False, tabs=None) -> None:
        """任务收尾：按钮全部恢复。

        can_rescroll 只为兼容旧调用保留：界面上已经没有“重新滚动”按钮了，
        这个参数现在不控制任何控件状态。
        """
        self._busy = False
        self._job_scrolls = False
        self.status.set(msg)
        self.start_btn.configure(state="normal")
        self._sync_scroll_btn(force=True)     # 收尾后按钮回到 [滚动]（还能再滚一遍）
        self.stop_btn.configure(state="disabled")
        self._maybe_auto_next(msg, tabs)

    def _maybe_auto_next(self, msg: str, tabs) -> bool:
        """合并下载正常收尾后，把“下一篇”交给监督循环，由轮询条件决定何时开。

        规则：
        - 只认“这一次是合并任务、而且正常跑完”；点过停止、有排队的开始、出错收尾、
          开关关掉、网址没有可递增编号，都不续。
        - 这里**不再靠收尾那一刻数到几个标签页就立刻开**（那个数还可能和轮询口径
          不一致），而是永远先挂起，由 `_resume_when_tabs_free` 持续监督：
          窗口里标签页 `< MAX_TABS` **且** 下载空闲，连续确认
          `AUTO_NEXT_CONFIRM` 次才开下一篇。
        - 下一次开哪篇：这次真正打开的那篇（`_run_cfg.url`）编号 +1（后台静默打开）。

        `tabs` 只用于日志里报一句收尾时看到几个，不参与决定（读不到给 None 也行）。
        返回值只为兼容旧调用：现在不会在收尾这一拍同步开，恒为 False。
        """
        if not self._auto_pending or self._closing:
            return False
        self._auto_pending = False            # 只续一次；新任务由 _launch 重新置位
        if not self.vars["auto_merge_next"].get() or self._pending_start is not None:
            return False
        if not str(msg).startswith("完成"):
            return False
        last = self._run_cfg
        if last is None or last.page_mode != "merge":
            return False
        nxt = bump_url_number(last.url)
        if nxt is None:
            self.log("自动下一篇：网址里没有可递增的编号，这次不续（点“开始”还是这一篇）")
            return False
        # 自动续篇开的新标签页一律走后台静默打开（不把正在看的页切走）
        nxt_cfg = replace(last, url=nxt, silent_open=True)
        self._auto_reset_wait()
        self._auto_deferred = nxt_cfg
        self._deferred_n = tabs if isinstance(tabs, int) else None
        # 挂上就立刻允许第一次探测（不用等满一个轮询周期）
        self._auto_probe_at = time.monotonic() - self.AUTO_NEXT_PROBE_S - 1.0
        # 网址栏**留在刚下完那篇**（别先跳到下一篇，2026-12-14）：现在点一次“开始”
        # 一律 +1，框里要是提前写了 3742，手动开始就飞到 3743 去了。配置也别动，
        # 挂起时关掉程序，下次打开从 3741 续上还是 3742。
        shown = "读不到" if tabs is None else f"{tabs} 个"
        self.log(f"下载完成，窗口里 {shown}标签页：开始监督续篇条件（标签页少于 "
                 f"{self.MAX_TABS} 个且下载空闲 → 自动打开下一篇 "
                 f"{nxt.rsplit('/', 1)[-1]}；点“停止”或取消勾选可结束等待）")
        self.status.set(f"已下完 · 等待续篇（少于 {self.MAX_TABS} 个标签页且空闲）")
        self.stop_btn.configure(state="normal")    # 空闲时也让它能用来取消等待
        return False

    def _resume_when_tabs_free(self) -> None:
        """监督循环（由 `_drain` 每 120ms 叫一次，真正探测按 `AUTO_NEXT_PROBE_S` 节流）。

        每次探测放到后台线程里跑，UI 线程只取结果——不在 Tk 线程里发 HTTP，不会
        因为浏览器一时忙把界面卡住，也方便区分“探测失败”和“真的 0 个标签页”：
        - 探测失败（None）：不立刻放弃，连续 `AUTO_NEXT_FAIL_MAX` 次都失败才认定
          浏览器窗口没了；
        - 确实 0 个可用标签页：窗口还在但没页面，同样停止等待；
        - `>= MAX_TABS`：继续等（日志只在数字变化时写一行）；
        - `< MAX_TABS` 且 `_download_idle()`：连续 `AUTO_NEXT_CONFIRM` 次确认满足
          才 `_launch` 下一篇（防抖，避免刚关一页又被别的状态打断）。

        结束等待的情况：取消勾选、点“停止”、开新任务（`_launch` 清）、窗口没了。
        按空格 / 点滚动（`rescroll`）**不会**清掉等待。
        """
        if self._auto_deferred is None or self._closing:
            return
        if not self.vars["auto_merge_next"].get():
            self._auto_reset_wait()
            self.status.set("已下完 · 不再自动续篇")
            self.log("“下完自动下一篇”被取消勾选：不再等续篇条件，想续点“开始”")
            return
        if not self._download_idle():
            self._auto_ok = 0
            self._auto_fail = 0            # 忙的时候不算连续探测失败
            return
        now = time.monotonic()
        if (not self._auto_probe_busy
                and now - self._auto_probe_at >= self.AUTO_NEXT_PROBE_S):
            gen = self._auto_gen
            self._auto_probe_at = now
            self._auto_probe_busy = True
            with self._auto_probe_lock:
                self._auto_probe_result = None
            try:
                self._start_probe_thread(lambda: self._auto_probe_worker(gen))
            except Exception:                      # noqa: BLE001
                self._auto_probe_busy = False
                return
        with self._auto_probe_lock:
            res = self._auto_probe_result
            self._auto_probe_result = None
        if res is None:
            return
        gen, n = res
        if gen != self._auto_gen:
            return                                 # 上一批等待的过期结果
        self._apply_auto_probe(n)

    def _apply_auto_probe(self, n) -> None:
        """处理一次标签页探测结果（n 为 None = 探测失败）。只在 UI 线程调用。"""
        if self._auto_deferred is None or self._closing:
            return
        if n is None:
            self._auto_fail += 1
            self._auto_ok = 0
            if self._auto_fail < self.AUTO_NEXT_FAIL_MAX:
                return                             # 单次超时不算窗口没了，继续重试
            fails = self._auto_fail
            self._auto_reset_wait()
            self.status.set("已下完 · 探测不到浏览器，停止续篇")
            self.log(f"连续 {fails} 次探测不到浏览器窗口（可能已经关了）：停止等待续篇，"
                     "想续点“开始”")
            return
        self._auto_fail = 0
        if n <= 0:
            self._auto_reset_wait()
            self.status.set("已下完 · 窗口里没有可用标签页，不再续篇")
            self.log("等续篇时发现浏览器窗口里已经没有可用的标签页（0 个）：不再自动续，"
                     "点“开始”会重新打开窗口")
            return
        if n >= self.MAX_TABS:
            self._auto_ok = 0
            if n != self._deferred_n:   # 只在数字变了时写一行，别每 2 秒刷屏
                self._deferred_n = n
                self.log(f"还在等：窗口里 {n} 个标签页，关到少于 "
                         f"{self.MAX_TABS} 个（并等下载空闲）就自动接着开")
            self.status.set(f"已下完 · 等待续篇（现在 {n} 个标签页，少于 "
                            f"{self.MAX_TABS} 个且空闲就续）")
            return
        if not self._download_idle():
            self._auto_ok = 0
            return
        self._auto_ok += 1
        self._deferred_n = n
        if self._auto_ok < self.AUTO_NEXT_CONFIRM:
            self.status.set(f"已下完 · 条件快满足（标签页 {n} 个，确认中）")
            return
        run_cfg = self._auto_deferred
        self._auto_reset_wait()
        self.vars["url"].set(run_cfg.url)
        self.log(f"续篇条件满足（标签页 {n} 个、下载空闲）：自动在后台标签页静默打开下一篇 "
                 f"{run_cfg.url.rsplit('/', 1)[-1]}（不抢当前标签页）")
        self._launch(run_cfg)

    def on_close(self) -> None:
        self._closing = True                    # 先停看护：别再往浏览器里塞活
        if self._drain_after is not None:
            try:
                self.root.after_cancel(self._drain_after)
            except Exception:
                pass
            self._drain_after = None
        if self._keys_after is not None:
            try:
                self.root.after_cancel(self._keys_after)   # 先停轮询，关窗口途中别再触发快捷键
            except Exception:
                pass
            self._keys_after = None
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


_MUTEX_NAME = "AutoNextPage_SingleInstance"
_mutex_handle = None


def _claim_single_instance() -> bool:
    """同一台电脑只留一个窗口。

    两个实例同时开着是很坑的：两边各自轮询同一套全局热键（按一下空格两个都动）、
    各自连同一个浏览器会话，界面上看不出是谁在动——“明明改了却没变化”有一半
    是这么来的。用命名互斥量判一下，进程一退就自动释放，崩了也不会卡住下次启动。
    """
    global _mutex_handle
    try:
        import ctypes
        from ctypes import wintypes
    except Exception:                              # noqa: BLE001 —— 非 Windows 直接放行
        return True
    try:
        k32 = ctypes.windll.kernel32
        k32.CreateMutexW.restype = wintypes.HANDLE
        handle = k32.CreateMutexW(None, False, _MUTEX_NAME)
        if not handle:
            return True                            # 拿不到互斥量：宁可放行，别把人挡在外面
        if k32.GetLastError() == 183:              # ERROR_ALREADY_EXISTS
            k32.CloseHandle(handle)
            return False
        _mutex_handle = handle                     # 进程活着就一直握着，退出自动释放
        return True
    except Exception:                              # noqa: BLE001
        return True


def _already_running() -> None:
    text = ("“自动翻页滚动”已经开着了。\n\n"
            "同时开两个会抢同一套快捷键（按一下空格两边都动），也会抢同一个浏览器窗口，\n"
            "看着就像“改了没生效”。请用已经开着的那个窗口。")
    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(0, text, "自动翻页滚动", 0x40)
    except Exception:
        print(text)


def main() -> None:
    if not _claim_single_instance():
        _already_running()
        return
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
