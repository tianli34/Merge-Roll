# -*- coding: utf-8 -*-
"""只验证界面能否正常构建（不启动浏览器）。"""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import json
import tkinter as tk
import app

# on_close() 会把界面上的值写回 config.json，测试结束要还原，别改掉用户的设置
_cfg_path = os.path.join(app.APP_DIR, "config.json")
_backup = open(_cfg_path, encoding="utf-8").read() if os.path.exists(_cfg_path) else None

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

# “重新滚动”跟任务解耦：一打开就能点（窗口里有没有页面等点下去再说）
assert str(ui.rescroll_btn.cget("state")) == "normal", "程序刚打开就该能点重新滚动"
ui.q.put(("done", ("完成 · 页面留在窗口里", True)))
ui._drain()
root.update()
assert str(ui.rescroll_btn.cget("state")) == "normal", "合并 / 只滚动结束后应能重新滚动"
assert str(ui.start_btn.cget("state")) == "normal", "任务已结束，开始应立即可点"
assert str(ui.stop_btn.cget("state")) == "disabled"
print("rescroll button OK:", ui.status.get())

# 点“重新滚动”：排一个“只滚当前页”的任务给常驻浏览器，按钮三态跟着走
submitted = []
_orig_submit = app.BrowserSession.submit


def _fake_submit(_self, cfg, ctl, headless=False, rescroll=False):
    submitted.append((cfg, rescroll))


app.BrowserSession.submit = _fake_submit
try:
    ui.rescroll()
finally:
    app.BrowserSession.submit = _orig_submit
root.update()
assert submitted and submitted[-1][1] is True, submitted
assert ui._busy, "重新滚动期间算任务在跑"
assert str(ui.rescroll_btn.cget("state")) == "disabled"
assert str(ui.start_btn.cget("state")) == "disabled"
assert "重新滚动" in ui.status.get(), ui.status.get()
print("rescroll submits job OK:", ui.status.get())
# 滚完：任务收尾，开始与重新滚动都恢复
ui.q.put(("done", ("已重新滚动", True)))
ui._drain()
root.update()
assert str(ui.start_btn.cget("state")) == "normal"
assert str(ui.rescroll_btn.cget("state")) == "normal"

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
assert str(ui.rescroll_btn.cget("state")) == "normal", "停止后页面还在窗口里，重新滚动不该变灰"
# 停止后迟到的“完成”通知不能把状态栏盖掉，也不该改变按钮状态
ui.q.put(("done", ("完成", True)))
ui._drain()
root.update()
assert str(ui.rescroll_btn.cget("state")) == "normal", "停止后仍可重新滚动"
assert "保留" in ui.status.get(), ui.status.get()
print("stop keeps window OK:", ui.status.get())

# 再点“开始”：先把上一个任务收尾，浏览器窗口复用——不关旧窗口，也不新开窗口
started = []
_orig_worker = app.App._worker
app.App._worker = lambda self, cfg, ctl: started.append(ctl)
try:
    old_ctl = ui.ctl
    old_ctl.mark_done()               # 上一个任务已经跑完，只等 UI 收消息
    ui._busy = True                   # 停在“窗口保留中”也算任务还没结束
    ui.vars["keep_login"].set(False)
    ui.start()
    assert old_ctl.closing, "新任务开始前应先结束上一个任务"
    assert started and started[0] is not old_ctl, "应开始一个新任务"
    assert ui.session.thread is None, "界面测试不该真的启动浏览器线程"
    print("start reuses window OK")

    ui._busy = True
    ui.ctl.mark_done()
    ui.vars["keep_login"].set(True)   # 勾不勾“记住登录状态”都不再关窗口了
    ui.start()
    assert started[-1] is not old_ctl
    assert ui.session.thread is None
    print("keep_login no longer reopens window OK")
finally:
    app.App._worker = _orig_worker

# “开始前编号 +1”：勾上后点“开始”直接打开下一篇（编号先 +1 再打开），勾选即时生效
started.clear()
ui._busy = True
ui.ctl.mark_done()                   # 上一个任务已收尾，别让 start 白等
ui.vars["keep_login"].set(False)
ui.vars["auto_next"].set(True)
ui.vars["url"].set("https://www.nnao.cc/Articles/Content/3739.html")
root.update()
assert "3740" in ui.next_hint.get(), ui.next_hint.get()
seen = []
app.App._worker = lambda self, cfg, ctl: seen.append(cfg.url)
try:
    ui.start()
finally:
    app.App._worker = _orig_worker
assert seen and seen[-1].endswith("/3740.html"), f"勾选后本次就该打开 3740，实际 {seen}"
assert ui.vars["url"].get().endswith("/3740.html"), ui.vars["url"].get()
assert json.load(open(_cfg_path, encoding="utf-8"))["url"].endswith("/3740.html"), "打开的这篇要写进配置"
assert "3741" in ui.next_hint.get(), ui.next_hint.get()
print("auto next OK:", ui.next_hint.get())

# 不勾选：仍旧打开框里那篇，界面不动
ui._busy = False                     # 没有真任务在跑，别让 start 去等上一个收尾
ui.vars["auto_next"].set(False)
ui.vars["url"].set("https://www.nnao.cc/Articles/Content/3739.html")
root.update()
seen.clear()
app.App._worker = lambda self, cfg, ctl: seen.append(cfg.url)
try:
    ui.start()
finally:
    app.App._worker = _orig_worker
assert seen and seen[-1].endswith("/3739.html"), f"不勾选就该原样打开 3739，实际 {seen}"
assert ui.vars["url"].get().endswith("/3739.html"), ui.vars["url"].get()
print("auto next off OK:", ui.vars["url"].get())

# 网址里没有编号：勾着只给提示，取消勾选提示就消失
ui.vars["auto_next"].set(True)
ui.vars["url"].set("https://a.com/x/list?id=2")
root.update()
assert "没有编号" in ui.next_hint.get(), ui.next_hint.get()
ui.vars["auto_next"].set(False)
root.update()
assert ui.next_hint.get() == "", ui.next_hint.get()
print("auto next hint OK")

ui._busy = False                     # 没有真任务在跑，别让 on_close 去等
ui.on_close()
if _backup is not None:
    with open(_cfg_path, "w", encoding="utf-8") as fh:
        fh.write(_backup)
print("UI OK")
