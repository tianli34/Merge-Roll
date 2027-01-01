# -*- coding: utf-8 -*-
"""只验证界面能否正常构建（不启动浏览器）。"""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import json
import tempfile
import time
import tkinter as tk
import app

# 全程不碰用户真正的 config.json：把 CONFIG_PATH 指到临时文件里，起始值也由测试自己定，
# 这样既不会改掉用户的设置，也不依赖“用户当前的配置长什么样”（以前靠备份 + 还原，
# 中途 assert 失败就还原不了，会把 url / 速度留在测试值上）。
_orig_cfg_path = app.CONFIG_PATH
_cfg_path = os.path.join(tempfile.gettempdir(), "auto_next_page_test_config.json")
app.CONFIG_PATH = _cfg_path
# 开机探窗口会真的去连桌面上的浏览器（顺手装空格守卫）——测试里一律当成“没有窗口”，
# 不然跑一次测试就会去碰用户正开着的那个 Edge。
app.existing_page_count = lambda: 0
with open(_cfg_path, "w", encoding="utf-8") as fh:
    json.dump({
        "url": "https://www.nnao.cc/Articles/Content/3739.html", "selector": "text=下一页",
        "pages": 21, "distance": 3000, "speed": 598, "settle": 1.5, "mode": "js",
        "page_mode": "merge", "whole_first": True, "browser": "msedge",
        "keep_login": False, "reset_top": True,
    }, fh, ensure_ascii=False)

root = tk.Tk()
root.withdraw()
ui = app.App(root)
root.update_idletasks()
root.update()
cfg = ui._read_config()
print("config:", cfg)
assert cfg is not None and cfg.pages >= 1

# 只滚动模式：页数 / 距离 / 选择器都不用填，模式值映射成 scroll
ui.vars["page_mode"].set(app.PAGE_MODES[3])
ui._sync_page_mode()
root.update()
cfg_scroll = ui._read_config()
assert cfg_scroll is not None and cfg_scroll.page_mode == "scroll", cfg_scroll
assert str(ui.pages_box.cget("state")) == "disabled"
assert str(ui.distance_box.cget("state")) == "disabled"
assert str(ui.sel_box.cget("state")) == "disabled"
print("scroll mode UI OK:", cfg_scroll.page_mode)

# “重新滚动”按钮已撤掉：滚动入口统一到“暂停 / 滚动”那一个键上（后端方法仍保留）
assert not hasattr(ui, "rescroll_btn"), "界面上不该再有独立的“重新滚动”按钮"
ui.q.put(("done", ("完成 · 页面留在窗口里", True)))
ui._drain()
root.update()
assert str(ui.start_btn.cget("state")) == "normal", "任务已结束，开始应立即可点"
assert str(ui.stop_btn.cget("state")) == "disabled"
print("no rescroll button OK:", ui.status.get())

# 后端 rescroll() 还在（只是没按钮了）：点它照样能排一个“只滚当前页”的任务
submitted = []
_orig_submit = app.BrowserSession.submit


def _fake_submit(_self, cfg, ctl, headless=False, rescroll=False, arm_only=False):
    submitted.append((cfg, rescroll, arm_only))


app.BrowserSession.submit = _fake_submit
try:
    ui.rescroll()
finally:
    app.BrowserSession.submit = _orig_submit
root.update()
assert submitted and submitted[-1][1] is True, submitted
assert ui._busy, "重新滚动期间算任务在跑"
# 滚动期间“开始”不灰：点它 = 先让这一页停滚、收尾后开下一篇（见 App.start）
assert str(ui.start_btn.cget("state")) == "normal", "滚动期间“开始”也该可点"
assert "滚动中" in ui.status.get(), ui.status.get()
print("rescroll submits job OK:", ui.status.get())
# 滚完：任务收尾，开始恢复
ui.q.put(("done", ("已重新滚动", True)))
ui._drain()
root.update()
assert str(ui.start_btn.cget("state")) == "normal"

# 任务正跑着（比如合并还在下图）时点“重新滚动”：不排新任务，交给浏览器线程的旁路，
# 由主任务 tick 的空档推进——所以下载不停，暂停 / 调速也立刻生效
ui.ctl = app.Controller()
ui.ctl.set_speed(900)
ui._busy = True
submitted.clear()
app.BrowserSession.submit = _fake_submit
try:
    ui.rescroll()
finally:
    app.BrowserSession.submit = _orig_submit
root.update()
ui._drain()
assert not submitted, f"任务跑着时不该再排一个任务：{submitted}"
assert ui.ctl._side is not None, "应把请求交给浏览器线程的旁路"
assert ui.ctl.speed_or(1) == 900, "旁路用的就是当前速度，调速条照旧能改"
log_text = ui.log_text.get("1.0", "end")
assert "不用等下载" in log_text, log_text
# 再点一次：同一个请求还在排队/在跑，不能再叠一个
ui.rescroll()
ui._drain()
assert "已经在滚了" in ui.log_text.get("1.0", "end"), ui.log_text.get("1.0", "end")
ui._busy = False
print("rescroll beside job OK")

# 顺序是“先滚动、后暂停”：合并正在下图、还没在滚时按钮就是 [滚动]，
# 点一下先把你看的那页滚起来（走旁路，不占任务队列），滚起来才变 [暂停]
ui.ctl = app.Controller()
ui._busy = True
ui._job_scrolls = False               # 合并任务：主任务本身不滚
ui._scroll_btn_text = ""
ui._sync_scroll_btn(force=True)
assert str(ui.pause_btn.cget("text")) == "滚动", ui.pause_btn.cget("text")
ui.toggle_pause()
ui._drain()
root.update()
assert ui.ctl.has_side_scroll(), "点[滚动]应把旁路请求交给浏览器线程"
assert str(ui.pause_btn.cget("text")) == "暂停", ui.pause_btn.cget("text")
print("scroll first OK")

# 旁路正在滚的时候按 [暂停]：定住那页，说明里要写清下载照常、停的是哪个标签页
ui.ctl.side_active = True
ui.ctl.side_scroll_label = "「图集 3744」"
ui.toggle_pause()
ui._drain()
root.update()
assert not ui.ctl.running, "旁路在滚时暂停要生效"
assert str(ui.pause_btn.cget("text")) == "滚动", ui.pause_btn.cget("text")
assert "已暂停滚动" in ui.status.get(), ui.status.get()
log_text = ui.log_text.get("1.0", "end")
assert "下载" in log_text
assert "「图集 3744」" in log_text, f"暂停日志要写清目标标签页：{log_text}"
# 再按一次：继续滚动，下载本来就没停过，目标标签页照旧写上
ui.toggle_pause()
ui._drain()
root.update()
assert ui.ctl.running
assert str(ui.pause_btn.cget("text")) == "暂停"
log_text = ui.log_text.get("1.0", "end")
assert "下载本来就没停过" in log_text, log_text
assert "「图集 3744」 从原处接着走" in log_text, log_text
print("pause during side scroll OK:", ui.status.get())
ui.ctl.side_active = False
ui.ctl.side_scroll_label = ""
ui._busy = False
ui.ctl = None                         # 清掉旁路残留，别影响后面的用例

# 调速条：滑块 ↔ 输入框双向同步，并立刻写进 Controller（运行中也能改）
ui.speed_scale_var.set(1200)
ui._on_speed_scale("1200")
root.update()
assert ui.vars["speed"].get() == "1200", ui.vars["speed"].get()
ui.vars["speed"].set("800")
root.update()
assert abs(ui.speed_scale_var.get() - 800) < 0.5, ui.speed_scale_var.get()
assert ui.speed_hint.get() == "800 px/秒", ui.speed_hint.get()


class _FakeThread:
    alive = True

    def is_alive(self):
        return self.alive

    def join(self, timeout=None):
        self.alive = False


ui.ctl = app.Controller()
ui._busy = True                       # 假装有任务在跑（浏览器线程是常驻的，不看它）
ui._on_speed_scale("1500")
assert ui.ctl.speed_or(1) == 1500, ui.ctl.speed_or(1)
if ui._speed_after is not None:
    root.after_cancel(ui._speed_after)
    ui._speed_after = None
print("speed slider OK:", ui.speed_hint.get())

ui.log("界面测试")
root.update()

# “停止”只结束任务：状态栏提示窗口保留，“开始”立即可点，重新滚动仍可点（页面还在窗口里）
ui.ctl = app.Controller()
ui._busy = True
ui.stop()
root.update()
assert "保留" in ui.status.get(), ui.status.get()
assert str(ui.start_btn.cget("state")) == "normal"
assert str(ui.stop_btn.cget("state")) == "disabled"
# 停止后迟到的“完成”通知不能把状态栏盖掉，也不该改变按钮状态
ui.q.put(("done", ("完成", True)))
ui._drain()
root.update()
assert "保留" in ui.status.get(), ui.status.get()
print("stop keeps window OK:", ui.status.get())

# 再点“开始”：先把上一个任务收尾，浏览器窗口复用——不关旧窗口，也不新开窗口。
# 收尾是异步的：start() 只发 request_close 并记下待启动，接口不卡（以前是在 UI
# 线程里 wait_done 干等）。旧任务 done 之后由 _drain 接手开新的。
started = []
_orig_worker = app.App._worker
app.App._worker = lambda self, cfg, ctl: started.append(ctl)
try:
    old_ctl = ui.ctl
    ui._busy = True                   # 上一个任务还在跑（没 done）
    ui.vars["keep_login"].set(False)
    ui.start()
    assert old_ctl.closing, "新任务开始前应先结束上一个任务"
    assert not started, "旧任务还没收尾，不能立刻开新的（会抢同一个 Controller）"
    assert ui._pending_start is not None, "应排一个“收尾后就开”的请求"
    assert ui._pending_ctl is old_ctl, ui._pending_ctl
    # 等太久要提醒一句（否则看着像点了没反应）
    ui._pending_since -= 11.0
    ui._drain()
    ui._drain()
    assert "还没停下来" in ui.log_text.get("1.0", "end"), ui.log_text.get("1.0", "end")
    old_ctl.mark_done()               # 旧任务真的收尾了
    ui._drain()                       # drain 每 120ms 就会跑一次，这里手动叫一次
    assert started and started[0] is not old_ctl, "旧任务收尾后应开始一个新任务"
    assert ui._pending_start is None, "接上之后请求要清掉，不能重复开"
    assert ui.session.thread is None, "界面测试不该真的启动浏览器线程"
    print("start reuses window OK")

    # 连点两下：第二次不该再排一个，也不能把第一次的请求挤掉
    ui._busy = True
    ui.ctl = app.Controller()
    ui.start()
    queued = ui._pending_start
    ui.start()
    assert ui._pending_start is queued, "重复点击不该覆盖已排好的请求"
    ui.ctl.mark_done()
    ui._drain()
    assert ui._pending_start is None
    print("double start dedup OK")

    ui._busy = True
    ui.ctl.mark_done()
    ui.vars["keep_login"].set(True)   # 勾不勾“记住登录状态”都不再关窗口了
    ui.start()
    assert started[-1] is not old_ctl
    assert ui.session.thread is None
    print("keep_login no longer reopens window OK")
finally:
    app.App._worker = _orig_worker

# 编号一律 +1（2026-12-14：“开始前编号 +1”的勾选框撤掉了，不需要再决定要不要跳）：
# 网址栏里那篇当作“已经下过的那篇”，点“开始”/右键永远打开它的下一篇
assert "auto_next" not in ui.vars, "勾选框撤了，不该还留着一个没人看的变量"
assert not hasattr(ui, "auto_box"), "界面上不该再有“开始前编号 +1”"
started.clear()
ui._busy = True
ui.ctl.mark_done()                   # 上一个任务已收尾，别让 start 白等
ui.vars["keep_login"].set(False)
ui.vars["url"].set("https://www.nnao.cc/Articles/Content/3739.html")
root.update()
assert "3740" in ui.next_hint.get(), ui.next_hint.get()
seen = []
app.App._worker = lambda self, cfg, ctl: seen.append(cfg.url)
try:
    assert ui.start() is True
finally:
    app.App._worker = _orig_worker
assert seen and seen[-1].endswith("/3740.html"), f"点开始就该开下一篇 3740，实际 {seen}"
assert ui.vars["url"].get().endswith("/3740.html"), ui.vars["url"].get()
assert json.load(open(_cfg_path, encoding="utf-8"))["url"].endswith("/3740.html"), "打开的这篇要写进配置"
assert "3741" in ui.next_hint.get(), ui.next_hint.get()
assert "编号 +1" in ui.log_text.get("1.0", "end"), ui.log_text.get("1.0", "end")
print("always +1 OK:", ui.next_hint.get())

# 再点一次：接着 +1（没有“重开这一篇”这种分支了）
ui._busy = False
ui.ctl = None
seen.clear()
app.App._worker = lambda self, cfg, ctl: seen.append(cfg.url)
try:
    ui.start()
finally:
    app.App._worker = _orig_worker
assert [u.rsplit("/", 1)[-1] for u in seen] == ["3741.html"], seen
assert ui.vars["url"].get().endswith("/3741.html"), ui.vars["url"].get()
print("always +1 twice OK:", ui.vars["url"].get())

# 网址里没有编号（.../list?p=2）：原样打开，不再弹窗拦人（那种站点本来就没编号）
ui._busy = False
ui.ctl = None
ui.vars["url"].set("https://a.com/x/list?id=2")
root.update()
assert "没有编号" in ui.next_hint.get(), ui.next_hint.get()
seen.clear()
app.App._worker = lambda self, cfg, ctl: seen.append(cfg.url)
try:
    ui.start()
finally:
    app.App._worker = _orig_worker
assert seen and seen[-1].endswith("list?id=2"), f"没编号就原样打开：{seen}"
print("no number opens as typed OK")

# 全局快捷键：右键 = 开始、空格 = 暂停 / 继续（都走同一条轮询链）
class _FakeKey:
    """替掉真的 GetAsyncKeyState 轮询：hit>0 就假装“刚按下这个键”。"""
    available = True

    def __init__(self):
        self.hit = 0
        self.polls = 0

    def poll(self):
        self.polls += 1
        if self.hit > 0:
            self.hit -= 1
            return True
        return False


def _tick_once():
    """手动 tick 一次（先掐掉真实那条 after 链，免得越排越多）。"""
    if ui._keys_after is not None:
        try:
            root.after_cancel(ui._keys_after)
        except Exception:
            pass
        ui._keys_after = None
    ui._tick_global_keys()
    if ui._keys_after is not None:
        try:
            root.after_cancel(ui._keys_after)
        except Exception:
            pass
        ui._keys_after = None


ui._right = _FakeKey()
ui._busy = False
ui.vars["right_click_start"].set(True)
seen.clear()
app.App._worker = lambda self, cfg, ctl: seen.append(cfg.url)
try:
    ui._right.hit = 1
    _tick_once()
finally:
    app.App._worker = _orig_worker
assert seen, "空闲时右键应等同点“开始”"
print("right click starts OK:", seen[-1])

# 任务跑着的时候：右键和按钮同一套语义——先让当前任务收尾，收尾后开新的。
# 不卡界面（不等 wait_done），也不许两个任务抢同一个 Controller。
ui._pending_start = None
ui._pending_ctl = None
ui._busy = True
ui.ctl = app.Controller()
busy_ctl = ui.ctl
_orig_log, _logged = ui.log, []
ui.log = lambda text: _logged.append(text)
seen.clear()
try:
    ui._right.hit = 1
    _tick_once()
finally:
    ui.log = _orig_log
assert not seen, "旧任务还没收尾，右键不能立刻开新的"
assert busy_ctl.closing, "右键应先请求结束当前任务"
assert ui._pending_start is not None and ui._pending_ctl is busy_ctl, ui._pending_start
busy_ctl.mark_done()
app.App._worker = lambda self, cfg, ctl: seen.append(cfg.url)
try:
    ui._drain()
finally:
    app.App._worker = _orig_worker
assert seen, "旧任务收尾后右键那次“开始”要接上"
print("right click queues next run OK")

# 任务跑着时点“开始”：排队的那次按 +1 算（网站在跑 3739，排 3740）。
# 网址栏要等真的开跑才跳（`_show_run_url`），排队时先不动。
ui.vars["auto_merge_next"].set(True)
ui.vars["page_mode"].set(app.PAGE_MODES[2])
ui._sync_page_mode()
ui.vars["url"].set("https://www.nnao.cc/Articles/Content/3739.html")
root.update()
ui._pending_start = None
ui._pending_ctl = None
ui._busy = True
ui.ctl = app.Controller()
_queued_ctl = ui.ctl
ui._run_cfg = ui._read_config()          # 正在跑的就是 3739
_logged = []
_orig_log = ui.log
ui.log = lambda text: _logged.append(str(text))
try:
    ui.start()
finally:
    ui.log = _orig_log
assert ui._pending_start is not None
_queued = ui._pending_start[0]
assert _queued.url.endswith("/3740.html"), f"排队该开下一篇：{_queued.url}"
assert ui.vars["url"].get().endswith("/3739.html"), "还没开跑，网址栏先别跳"
assert any("编号 +1" in t for t in _logged), _logged
_queued_ctl.mark_done()
seen.clear()
app.App._worker = lambda self, cfg, ctl: seen.append(cfg.url)
try:
    ui._drain()
finally:
    app.App._worker = _orig_worker
assert [u.rsplit("/", 1)[-1] for u in seen] == ["3740.html"], seen
assert ui.vars["url"].get().endswith("/3740.html"), ui.vars["url"].get()
print("queued start opens next, not same page OK")

# 界面换成了别的篇也一样 +1（用户选的语义：网址栏永远当“已经下过的那篇”）
ui.vars["url"].set("https://www.nnao.cc/Articles/Content/3900.html")
root.update()
ui._pending_start = None
ui._pending_ctl = None
ui._busy = True
ui.ctl = app.Controller()
_other_ctl = ui.ctl
assert ui.start() is True
assert ui._pending_start is not None
assert ui._pending_start[0].url.endswith("/3901.html"), ui._pending_start[0]
_other_ctl.mark_done()
ui._pending_start = None
ui._pending_ctl = None
ui._busy = False
print("queued start bumps a freshly typed url too OK")

# 空闲时点“开始 / 右键”也一样：一律下一篇
ui._pending_start = None
ui._pending_ctl = None
ui._busy = False
ui.ctl = None
ui.vars["url"].set("https://www.nnao.cc/Articles/Content/3739.html")
root.update()
ui._run_cfg = ui._read_config()          # 上次下完的就是 3739
seen.clear()
app.App._worker = lambda self, cfg, ctl: seen.append(cfg.url)
try:
    ui.start()
finally:
    app.App._worker = _orig_worker
assert [u.rsplit("/", 1)[-1] for u in seen] == ["3740.html"], seen
assert ui.vars["url"].get().endswith("/3740.html"), ui.vars["url"].get()
print("idle start opens next OK")

# 关掉“下完自动下一篇”只影响自动续篇：手动点“开始”照样 +1（那个开关不是“重开这篇”）
ui.vars["auto_merge_next"].set(False)
ui._busy = False
ui.ctl = None
ui.vars["url"].set("https://www.nnao.cc/Articles/Content/3739.html")
root.update()
ui._run_cfg = ui._read_config()
seen.clear()
app.App._worker = lambda self, cfg, ctl: seen.append(cfg.url)
try:
    ui.start()
finally:
    app.App._worker = _orig_worker
assert [u.rsplit("/", 1)[-1] for u in seen] == ["3740.html"], seen
ui.vars["auto_merge_next"].set(True)
print("manual start still +1 while auto-next off OK")

# 开关关掉：右键不触发，但仍在轮询（否则重新勾上时要等下一次按下才认）
ui._busy = False
ui.vars["right_click_start"].set(False)
ui._right.polls = 0
ui._right.hit = 1
seen.clear()
app.App._worker = lambda self, cfg, ctl: seen.append(cfg.url)
try:
    _tick_once()
finally:
    app.App._worker = _orig_worker
assert not seen, "开关关掉后右键不该开始"
assert ui._right.polls >= 1, "开关关着也要继续轮询，保证重新勾上立刻生效"
print("right click switch off OK (polls=%d)" % ui._right.polls)

# 上一次右键还没走完（比如正弹参数错误的对话框）：重入要挡住
ui._busy = False
ui.vars["right_click_start"].set(True)
ui._rc_busy = True
seen.clear()
app.App._worker = lambda self, cfg, ctl: seen.append(cfg.url)
try:
    ui._right.hit = 1
    _tick_once()
finally:
    app.App._worker = _orig_worker
    ui._rc_busy = False
assert not seen, "右键处理没走完时不该重入"
print("right click reentry guard OK")

# 标签页上限（2026-12-14）：窗口里已经有 3 个了，“开始”和右键都无效，只写一行日志。
# 每篇 100+ 张图，攒多了吃内存——到上限就该让人先去关标签页，而不是接着开第 4 个。
assert app.App.MAX_TABS == 3, app.App.MAX_TABS
_orig_count = app.existing_page_count
ui._pending_start = None
ui._pending_ctl = None
ui._busy = False
ui.ctl = None
ui.vars["url"].set("https://www.nnao.cc/Articles/Content/3739.html")
root.update()
seen.clear()
app.App._worker = lambda self, cfg, ctl: seen.append(cfg.url)
try:
    app.existing_page_count = lambda: app.App.MAX_TABS
    assert ui.start() is False, "到上限了“开始”不该开新的"
    assert not seen, f"到上限了还开：{seen}"
    ui._drain()
    assert "标签页到上限了" in ui.log_text.get("1.0", "end"), ui.log_text.get("1.0", "end")
    assert "已满" in ui.status.get(), ui.status.get()
    # 右键走同一条路，一样无效
    ui.vars["right_click_start"].set(True)
    ui._right.hit = 1
    _tick_once()
    assert not seen, f"到上限了右键也不该开：{seen}"
    # 关掉一个（剩 2 个）→ 立刻能开，而且照旧 +1
    app.existing_page_count = lambda: app.App.MAX_TABS - 1
    ui._busy = False
    ui.ctl = None
    assert ui.start() is True
    assert [u.rsplit("/", 1)[-1] for u in seen] == ["3740.html"], seen
finally:
    app.App._worker = _orig_worker
    app.existing_page_count = _orig_count
ui._busy = False
ui.ctl = None
print("tab cap blocks start OK")

# 全局空格 = 暂停 / 继续：必须和“暂停”按钮走同一条路（只停滚动，不管下载）
ui._space = _FakeKey()
ui._busy = True
ui.ctl = app.Controller()
ui._job_scrolls = True                 # 这个任务自己就在滚，所以“暂停”有东西可停
assert ui.ctl.running
ui.vars["space_pause"].set(True)
ui._space.hit = 1
_tick_once()
assert not ui.ctl.running, "空格应该把滚动定住"
assert str(ui.pause_btn.cget("text")) == "滚动", ui.pause_btn.cget("text")
print("space pauses OK")

ui._space.hit = 1                      # 再按一下：继续
_tick_once()
assert ui.ctl.running, "再按空格应该继续滚"
assert str(ui.pause_btn.cget("text")) == "暂停", ui.pause_btn.cget("text")
print("space resumes OK")

# 没有任务在跑：要“你确实在看图”才放行，否则安静
# （全局空格是系统级轮询，在任何程序里打字都会命中）
ui._busy = False
ui._job_scrolls = False
ui.ctl = None
_orig_front, _orig_typing = ui._app_in_front, ui._typing_focus
_orig_browser = ui._browser_in_front
_orig_log, _logged = ui.log, []
ui.log = lambda text: _logged.append(text)
try:
    ui._app_in_front = lambda: False          # 在别的程序里按的
    ui._browser_in_front = lambda: False
    ui._typing_focus = lambda: False
    ui._space.hit = 1
    _tick_once()
    # 不该真去滚，但要留一条“这一下为什么不算”的日志——不然按了没反应没处查
    assert not any("滚动" in line or "暂停" in line for line in _logged), \
        "既不在本程序也不在浏览器，空格不该动: %s" % _logged
    assert any("空格没生效" in line for line in _logged), \
        "被挡掉也要说一句，否则分不清是没生效还是没装上: %s" % _logged

    _logged.clear()
    ui._app_in_front = lambda: True           # 窗口在前台，但焦点在网址栏
    ui._typing_focus = lambda: True
    ui._space.hit = 1
    _tick_once()
    assert not any("滚动" in line or "暂停" in line for line in _logged), \
        "焦点在输入框里，空格只是打字: %s" % _logged
finally:
    ui.log = _orig_log
    ui._app_in_front = _orig_front
    ui._typing_focus = _orig_typing
    ui._browser_in_front = _orig_browser
print("space quiet when idle OK")

# 没任务 + 前台是浏览器（看图时就这个场景）：空格 = 点[滚动]，先把当前页滚起来
submitted.clear()
app.BrowserSession.submit = _fake_submit
ui._app_in_front = lambda: False
ui._browser_in_front = lambda: True
ui._typing_focus = lambda: False
try:
    ui._space.hit = 1
    _tick_once()
finally:
    app.BrowserSession.submit = _orig_submit
    ui._app_in_front = _orig_front
    ui._browser_in_front = _orig_browser
    ui._typing_focus = _orig_typing
assert submitted and submitted[-1][1] is True, submitted
assert str(ui.pause_btn.cget("text")) == "暂停", ui.pause_btn.cget("text")
ui._busy = False
ui.ctl = None
print("space starts scroll when browser in front OK")

# _browser_in_front 的判定：前台进程名在 BROWSER_EXES 里才算浏览器
_orig_owner = app._foreground_owner
try:
    app._foreground_owner = lambda: (False, "msedge.exe")
    assert ui._browser_in_front() is True
    app._foreground_owner = lambda: (False, "notepad.exe")
    assert ui._browser_in_front() is False, "记事本不算浏览器"
    app._foreground_owner = lambda: (True, "")
    assert ui._browser_in_front() is False, "本程序的窗口不算浏览器"
finally:
    app._foreground_owner = _orig_owner
print("browser-in-front detection OK")

# 空格开关关掉：不暂停，但仍在轮询
ui._busy = True
ui._job_scrolls = True
ui.ctl = app.Controller()
ui.ctl.resume()
ui.vars["space_pause"].set(False)
ui._space.polls = 0
ui._space.hit = 1
_tick_once()
assert ui.ctl.running, "空格开关关掉后不该暂停"
assert ui._space.polls >= 1, "空格开关关着也要继续轮询"
print("space switch off OK (polls=%d)" % ui._space.polls)

# 开关一变就得推到窗口里已有的页面：守卫装在页面里，不推的话关了开关那页的空格
# 还被我们拦着（浏览器里按空格不翻页），勾上又要等下一次开滚才生效
submitted.clear()
app.BrowserSession.submit = _fake_submit
ui.vars["space_pause"].set(False)
try:
    ui._on_space_toggle()
finally:
    app.BrowserSession.submit = _orig_submit
assert submitted and submitted[-1][2] is True, f"开关一改要排一个只同步守卫的活：{submitted}"
assert submitted[-1][0].space_pause is False, f"推下去的配置没带上开关状态：{submitted}"
ui.vars["space_pause"].set(True)
ui._want_guard = True            # 直接改 Tk 变量不触发 command，看护那边手动跟上
print("space toggle pushes to pages OK")

# 看护（`_guard_keeper` 每 3 秒调一次 `_arm_guard_once`）：桌面上有窗口、还没接管、
# 热键开着 → 接管过来把“空格归工具”推下去（只接管、不新开标签页）。不推的话，
# “程序刚打开、还没点过任何按钮”的第一下空格照样会被浏览器当成翻页：装守卫和按键同时到。
_cold = []
_orig_arm = app.BrowserSession.arm_space
app.BrowserSession.arm_space = lambda _self, cfg: _cold.append(cfg.space_pause)
_orig_count = app.existing_page_count
try:
    app.existing_page_count = lambda: 3
    assert ui._arm_guard_once() is True, "探到窗口就该接管装守卫"
finally:
    app.BrowserSession.arm_space = _orig_arm
    app.existing_page_count = _orig_count
assert _cold == [True], f"探到窗口就该把守卫推下去：{_cold}"
ui.vars["space_pause"].set(False)
_cold.clear()
app.BrowserSession.arm_space = lambda _self, cfg: _cold.append(cfg.space_pause)
_orig_count = app.existing_page_count
try:
    app.existing_page_count = lambda: 3
    ui._on_space_toggle()          # 取消勾选：看护也要知道别再去碰窗口
    _cold.clear()                  # 上面这次推的是 off 状态，属于开关本身的同步，不算看护
    assert ui._want_guard is False, "取消勾选后看护不该再去接管窗口"
    assert ui._arm_guard_once() is False, "热键关着就什么都不做"
finally:
    app.BrowserSession.arm_space = _orig_arm
    app.existing_page_count = _orig_count
    ui.vars["space_pause"].set(True)
    ui._want_guard = True
assert _cold == [], f"热键关着就别去碰窗口里的页面：{_cold}"
print("cold start arms guard OK")

# 全局 ← / → = 减速 / 加速一档：改的就是界面上那个速度值（滑块、小字、跑着的页面一起动）
ui._slow_key = _FakeKey()
ui._fast_key = _FakeKey()
ui._busy = True
ui._job_scrolls = True
ui.vars["arrow_speed"].set(True)
ui.vars["speed"].set("600")
root.update()
assert (app.App.VK_LEFT, app.App.VK_RIGHT) == (0x25, 0x27), "← / → 的虚拟键码"
assert app.App.SPEED_STEP == 100, app.App.SPEED_STEP
ui._fast_key.hit = 1
_tick_once()
assert ui.vars["speed"].get() == "700", ui.vars["speed"].get()
assert "700" in ui.speed_hint.get(), ui.speed_hint.get()
assert ui.ctl.speed_or(0) == 700, "跑着的时候要立刻下发给页面"
print("arrow faster OK:", ui.speed_hint.get())

for _ in range(3):                     # 连按三下 ←：700 -> 400
    ui._slow_key.hit = 1
    _tick_once()
assert ui.vars["speed"].get() == "400", ui.vars["speed"].get()
print("arrow slower x3 OK:", ui.vars["speed"].get())

# 到底就不再降（下限和调速滑块一致）
ui.vars["speed"].set("50")
ui._slow_key.hit = 1
_tick_once()
assert ui.vars["speed"].get() == "20", ui.vars["speed"].get()
ui._slow_key.hit = 1
_tick_once()
assert ui.vars["speed"].get() == "20", "已经到底了，不能继续降"
print("arrow floor OK: 20")

# 方向键开关关掉：不改速度，但仍在轮询（重新勾上后第一下不能漏）
ui.vars["speed"].set("600")
ui.vars["arrow_speed"].set(False)
ui._fast_key.polls = 0
ui._fast_key.hit = 1
_tick_once()
assert ui.vars["speed"].get() == "600", "开关关掉后方向键不该改速度"
assert ui._fast_key.polls >= 1, "开关关着也要继续轮询方向键"
print("arrow switch off OK (polls=%d)" % ui._fast_key.polls)
ui.vars["arrow_speed"].set(True)
ui.vars["speed"].set("598")

# 空格是全局快捷键，控件自己的 <space> 绑定必须摘掉，否则一次空格会“按按钮 + 切暂停”抵销
assert root.bind_class("TButton", "<space>") == "", "TButton 的空格绑定该摘掉"
assert root.bind_class("TCheckbutton", "<space>") == "", "复选框的空格绑定该摘掉"
_hits = []
from tkinter import ttk as _ttk
_btn = _ttk.Button(root, text="探针", command=lambda: _hits.append(1))
_btn.pack()
_btn.focus_set()
root.update()
_btn.event_generate("<space>")
root.update()
assert not _hits, "按钮不该再响应空格（真发一次 <space> 验证）"
_btn.destroy()
# 输入框照旧：空格还是要能打进去（网址 / 选择器里可能有空格）。
# Entry 的空格走的是 <Key> 通配绑定（不是专门的 <space>），我们一个字都没动它。
assert root.bind_class("Entry", "<Key>") != "", "输入框的按键绑定必须留着"
assert root.bind_class("Text", "<Key>") != "", "日志框的按键绑定必须留着"
print("space taken from buttons, Entry/Text keep theirs")

ui.vars["space_pause"].set(True)
ui._busy = False
ui._job_scrolls = False

# ---- 合并下完自动续篇（2026-12-05）----------------------------------------
# 规则：合并任务正常跑完、且窗口里标签页不到 3 个 → 静默接着开下一篇（等同点“开始”，
# 开的是“这次真正打开那篇”的编号 +1）；标签页够 3 个、出错收尾、点过停止、开关关掉都不续。

# 浏览器线程数的标签页数：拆开机制单独验一遍（关掉的标签页不算）
class _FakePage:
    def __init__(self, closed=False):
        self.closed = closed

    def is_closed(self):
        return self.closed


class _FakeCtx:
    def __init__(self, pages):
        self.pages = pages


_sess = app.BrowserSession(lambda *_: None, lambda *_: None)
assert _sess._tab_count() is None, "没有窗口时读不到标签页数，应该给 None（按“不续”处理）"
_sess._ctx = _FakeCtx([_FakePage(), _FakePage(closed=True), _FakePage()])
assert _sess._tab_count() == 2, _sess._tab_count()
print("tab count OK")
_sess._ctx = None

# “完成”消息里的标签页数要能完整传到 _finish（老的两元组格式也得兼容）
_seen_finish = []
_orig_finish = ui._finish
ui._finish = lambda msg, can_rescroll=False, tabs=None: _seen_finish.append((msg, can_rescroll, tabs))
ui.ctl = app.Controller()
ui._busy = False
try:
    ui.q.put(("done", ("完成", True, 2)))
    ui._drain()
    ui.q.put(("done", ("完成", True)))
    ui._drain()
finally:
    ui._finish = _orig_finish
assert _seen_finish[0] == ("完成", True, 2), _seen_finish[0]
assert _seen_finish[1] == ("完成", True, None), _seen_finish[1]
print("done payload carries tabs OK")

assert ui.vars["auto_merge_next"].get() is True, "默认就该开着（配置里没这个键时按 True）"


started_cfgs = []
started = []
_orig_worker = app.App._worker
_fake_worker = lambda _self, cfg, ctl: (started.append(cfg.url), started_cfgs.append(cfg))
app.App._worker = _fake_worker         # 整个自动续篇段落都不真启浏览器线程

# 标签页探测放到后台线程：测试里改成同步执行，并用 probe_page_count 打桩控制返回值
ui._start_probe_thread = lambda fn: fn()
_orig_probe = app.probe_page_count
ui.AUTO_NEXT_PROBE_S = 3600      # 测试自己控制探测时机：把 _auto_probe_at 回拨一个周期


def _set_probe(value):
    app.probe_page_count = lambda: value


def _probe_now():
    """让下一次 _drain 真的发起探测（绕过轮询节流）。"""
    ui._auto_probe_at = time.monotonic() - ui.AUTO_NEXT_PROBE_S - 1


def _poll(value, times=1):
    """按指定标签页数推进 times 次探测（同步执行）。"""
    _set_probe(value)
    for _ in range(times):
        _probe_now()
        ui._drain()


def _flush_log():
    """`_resume_when_tabs_free` / `stop()` 里的 log 是入队的，再抽一拍才进文本框。"""
    ui._drain()


def _log_text():
    _flush_log()
    return ui.log_text.get("1.0", "end")


def _run_one(done_msg, tabs, *, url="https://www.nnao.cc/Articles/Content/3739.html",
             enabled=True, page_mode="merge", probe=3):
    """起一个“合并任务”，再造一条收尾消息；收尾这一拍最多做一次探测。"""
    ui._pending_start = None
    ui._pending_ctl = None
    ui._auto_reset_wait()
    ui.vars["auto_merge_next"].set(enabled)
    ui.vars["page_mode"].set(app.PAGE_MODES[[m for m in ("click", "url", "merge", "scroll")].index(page_mode)])
    ui._sync_page_mode()
    ui.vars["url"].set(url)
    root.update()
    cfg = ui._read_config()
    assert cfg is not None
    started.clear()
    started_cfgs.clear()
    ui._busy = False
    _set_probe(probe)
    ui._launch(cfg)
    started.clear()                          # 只关心“收尾之后又开了哪几篇”
    started_cfgs.clear()
    if ui.ctl is not None:
        ui.ctl.mark_done()                   # 浏览器线程收尾时本来就会置位
    ui.q.put(("done", (done_msg, True, tabs)))
    ui._drain()
    return started


# 1) 正常收尾 + 标签页 1 个：先挂监督，连续确认两次才静默开 3740
_next = _run_one("完成 · 页面留在窗口里", 1, probe=1)
assert not _next, f"收尾这一拍只挂监督，不该立刻开：{_next}"
assert ui._auto_deferred is not None and ui._auto_deferred.url.endswith("/3740.html")
assert ui._auto_ok == 1, f"第一拍只算一次确认，还不能开：{ui._auto_ok}"
assert "开始监督续篇条件" in _log_text(), _log_text()
_poll(1)
assert [u.rsplit("/", 1)[-1] for u in started] == ["3740.html"], f"该自动开下一篇：{started}"
assert ui.vars["url"].get().endswith("/3740.html"), ui.vars["url"].get()
assert "续篇条件满足（标签页 1 个、下载空闲）" in _log_text(), _log_text()
assert "自动在后台标签页静默打开下一篇 3740.html" in _log_text()
assert getattr(started_cfgs[0], "silent_open", False) is True, "自动续篇要在后台静默打开"
assert "silent_open" not in json.load(open(app.CONFIG_PATH, encoding="utf-8")), \
    "silent_open 是运行期标记，不该写进 config.json"
print("auto next after merge OK:", started)

# 2) 标签页已经 3 个 → 挂监督继续轮询，说清在等什么
_next = _run_one("完成 · 页面留在窗口里", 3, probe=3)
assert not _next, f"标签页够了别硬开：{_next}"
assert ui._auto_deferred is not None, "得挂着，等标签页腾出来"
assert ui._auto_deferred.url.endswith("/3740.html"), ui._auto_deferred
assert "开始监督续篇条件" in _log_text(), _log_text()
# 挂起时网址栏 / 配置都**留在刚下完那篇**：现在点一次“开始”一律 +1，框里要是提前写了
# 3740，手动开始就飞到 3741、把挂着的这篇跳过去了
assert ui.vars["url"].get().endswith("/3739.html"), ui.vars["url"].get()
assert "等待续篇" in ui.status.get(), ui.status.get()
assert json.load(open(app.CONFIG_PATH, encoding="utf-8"))["url"].endswith("/3739.html"), \
    "挂起时配置别提前跳到下一篇"
print("auto next defers at 3 tabs OK")

# 2b) 还是 >= 3 个 → 继续等；数字没变不刷屏，变了才写一行
_probe_now()
ui._drain()
assert not started, f"还是 3 个，不该开：{started}"
assert ui._auto_deferred is not None, "还得继续挂着"
_poll(4)
assert "还在等：窗口里 4 个标签页" in _log_text(), _log_text()
_after4 = _log_text()
_poll(4)
assert "还在等：窗口里 4 个标签页" not in _log_text()[len(_after4):], "数字没变不该刷屏"
print("auto next keeps waiting at >=3 tabs OK")

# 2c) 关到 2 个 → 连续两次确认满足才续上下一篇（不用回来点“开始”）
_set_probe(2)
_probe_now()
started.clear()
ui._drain()
assert not started, f"第一次满足只算确认，不该立刻开：{started}"
assert ui._auto_deferred is not None and ui._auto_ok == 1
_probe_now()
ui._drain()
assert [u.rsplit("/", 1)[-1] for u in started] == ["3740.html"], f"该续上了：{started}"
assert getattr(started_cfgs[-1], "silent_open", False) is True, "挂起后续篇也要静默后台打开"
assert ui._auto_deferred is None, "续上之后挂起要清掉，别再续第二次"
assert "续篇条件满足（标签页 2 个、下载空闲）" in _log_text(), _log_text()
print("auto next resumes when tabs free OK")

# 2c1) 标签页够少但下载不空闲（任务在跑）→ 继续轮询，不开
started.clear()
_run_one("完成 · 页面留在窗口里", 3, probe=3)
assert ui._auto_deferred is not None
ui._busy = True
_poll(2, times=3)
assert not started, f"下载没空闲不该续：{started}"
assert ui._auto_deferred is not None and ui._auto_ok == 0
ui._busy = False
_poll(2, times=2)
assert [u.rsplit("/", 1)[-1] for u in started] == ["3740.html"], started
print("auto next waits for download idle OK")

# 2c2) 挂起期间手动点“开始”：开的就是挂着的下一篇（网址栏还停在 3739，+1 = 3740），
# 不会因为框里没动就开成别的，也不会把挂起的那篇丢掉
_run_one("完成 · 页面留在窗口里", 3, probe=2)
assert ui._auto_deferred is not None
assert ui._auto_ok == 1
started.clear()
assert ui.start() is True
assert [u.rsplit("/", 1)[-1] for u in started] == ["3740.html"], started
assert getattr(started_cfgs[-1], "silent_open", False) is False, "手动开始照旧开到前台"
assert ui._auto_deferred is None, "手动开了，挂起的那次要作废"
print("manual start during deferral opens the deferred one OK")

# 2c3) 等的时候按空格 / 点滚动（rescroll）：只是先滚一下当前页，**不能**把等待续篇清掉
_run_one("完成 · 页面留在窗口里", 3, probe=3)
assert ui._auto_deferred is not None
submitted.clear()
app.BrowserSession.submit = _fake_submit
try:
    ui.rescroll()
finally:
    app.BrowserSession.submit = _orig_submit
assert ui._auto_deferred is not None, "按空格/滚动不该取消等待续篇"
assert ui._busy, "滚动任务算忙，监督应等它结束"
_poll(2, times=2)
assert not started, f"还在滚（忙）时不该续：{started}"
ui.ctl.mark_done()
ui.q.put(("done", ("已重新滚动", True, None)))
ui._drain()
assert not ui._busy and ui._auto_deferred is not None
_poll(2, times=2)
assert [u.rsplit("/", 1)[-1] for u in started] == ["3740.html"], started
print("auto next survives rescroll while waiting OK")

# 2c4) 单次探测失败不算窗口没了；连续 3 次失败才停
started.clear()
_run_one("完成 · 页面留在窗口里", 3, probe=3)
_poll(None)
assert ui._auto_deferred is not None and ui._auto_fail == 1, ui._auto_fail
_poll(None)
assert ui._auto_deferred is not None and ui._auto_fail == 2, ui._auto_fail
_poll(None)
assert ui._auto_deferred is None, "连续 3 次失败才该放弃"
assert not started
assert "连续 3 次探测不到" in _log_text(), _log_text()
print("auto next tolerates transient probe failures OK")

# 瞬断后恢复：探测失败把确认计数清零，但还要两拍好结果才开
started.clear()
_run_one("完成 · 页面留在窗口里", 3, probe=1)
assert ui._auto_ok == 1
_poll(None)
assert ui._auto_deferred is not None and ui._auto_ok == 0
_poll(1)
assert ui._auto_deferred is not None and ui._auto_ok == 1
assert not started, "恢复后也要重新确认两拍"
_poll(1)
assert [u.rsplit("/", 1)[-1] for u in started] == ["3740.html"], started
print("auto next recovers after transient failure OK")

# 2d) 等的时候窗口里确实 0 个可用标签页 → 取消挂起，别自己重开窗口
started.clear()
_run_one("完成 · 页面留在窗口里", 3, probe=0)
assert ui._auto_deferred is None, "窗口没了就别等着了"
assert not started, f"窗口没了不该自动开：{started}"
assert "已经没有可用的标签页" in _log_text(), _log_text()
print("auto next cancels when window gone OK")

# 2e) 等待中取消勾选 → 立刻取消挂起
_run_one("完成 · 页面留在窗口里", 3, probe=3)
assert ui._auto_deferred is not None
ui.vars["auto_merge_next"].set(False)
started.clear()
ui._drain()
assert ui._auto_deferred is None
assert not started
assert "取消勾选" in _log_text(), _log_text()
print("auto next cancels when switch off OK")

# 2f) 等待中也可以点“停止”结束等待（空闲时按钮本来是灰的）
_run_one("完成 · 页面留在窗口里", 3, probe=3)
assert str(ui.stop_btn.cget("state")) == "normal", "挂着时可点停止取消"
ui.stop()
assert ui._auto_deferred is None
assert "已取消等待" in ui.status.get(), ui.status.get()
assert "已取消“等待续篇”" in _log_text(), _log_text()
print("auto next cancel by stop OK")

# 2g) 挂起期间开了新任务 → 旧的等待作废，不会在这篇之后又插一篇
_run_one("完成 · 页面留在窗口里", 3, probe=3)
assert ui._auto_deferred is not None
_cfg_now = ui._read_config()
assert _cfg_now is not None
ui._launch(_cfg_now)
assert ui._auto_deferred is None, "开了新的就不该还挂着旧的"
ui._auto_reset_wait()
ui.ctl.mark_done()
ui._busy = False
print("auto next deferred dropped by launch OK")

# 3) 开关关掉 → 不挂监督
_next = _run_one("完成 · 页面留在窗口里", 1, enabled=False, probe=1)
assert not _next and ui._auto_deferred is None, f"开关关掉后不该自动开：{_next}"
print("auto next switch off OK")

# 4) 出错收尾 → 不挂监督（别拿着坏页面一路开下去）
_next = _run_one("出错（详见日志）", 1, probe=1)
assert not _next and ui._auto_deferred is None, f"出错收尾不该续：{_next}"
print("auto next skips on error OK")

# 5) 已经排着下一次开始 → 不叠加监督
_cfg_pending = ui._read_config()
assert _cfg_pending is not None
ui._pending_start = (_cfg_pending, _cfg_pending)
ui._pending_ctl = None
ui._run_cfg = _cfg_pending
ui._auto_pending = True
ui._auto_reset_wait()
try:
    assert ui._maybe_auto_next("完成 · 页面留在窗口里", 1) is False, "有排队的开始就不能再续一篇"
    assert ui._auto_deferred is None
finally:
    ui._pending_start = None
    ui._pending_ctl = None
print("auto next respects pending start OK")

# 6) 网址里没有编号 → 不挂监督，只写一行提示
_next = _run_one("完成 · 页面留在窗口里", 1, url="https://a.com/x/list?p=2", probe=1)
assert not _next and ui._auto_deferred is None, f"没编号没法推下一篇：{_next}"
assert "没有可递增的编号" in _log_text(), _log_text()
print("auto next needs a number OK")

# 7) 只滚动 / 点“停止”不算下载 → 不续
_next = _run_one("完成 · 页面留在窗口里", 1, page_mode="scroll", probe=1)
assert not _next and ui._auto_deferred is None, f"只滚动不是下载，不该续：{_next}"
ui.vars["page_mode"].set(app.PAGE_MODES[2])
ui._sync_page_mode()
ui._auto_pending = True                   # stop() 里要把它清掉
ui.ctl = app.Controller()
ui._busy = True
ui.stop()
assert ui._auto_pending is False
print("auto next only for merge OK")
app.probe_page_count = _orig_probe
app.App._worker = _orig_worker

# 复选框只在合并模式可点（别的模式下它没意义）
ui.vars["page_mode"].set(app.PAGE_MODES[3])
ui._sync_page_mode()
assert str(ui.auto_merge_box.cget("state")) == "disabled", ui.auto_merge_box.cget("state")
ui.vars["page_mode"].set(app.PAGE_MODES[2])
ui._sync_page_mode()
assert str(ui.auto_merge_box.cget("state")) == "normal"
print("auto next checkbox follows mode OK")
ui.vars["auto_merge_next"].set(True)
ui._auto_pending = False

ui.vars["space_pause"].set(True)
ui._busy = False
ui._job_scrolls = False

ui._busy = False                     # 没有真任务在跑，别让 on_close 去等
ui.on_close()
app.CONFIG_PATH = _orig_cfg_path      # 临时配置只是测试用的，不留给下一次
try:
    os.remove(_cfg_path)
except OSError:
    pass
print("UI OK")
