# -*- coding: utf-8 -*-
"""冒烟测试：完整走一遍 main()，800ms 后自动关窗，验证启动不再抛异常。"""
import os, sys, json, tempfile
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import tkinter as tk
import app

_orig = tk.Tk.mainloop
_orig_init = app.App.__init__
_current = {}


def _init(self, root):
    _orig_init(self, root)
    _current["app"] = self          # 拿到实例，稍后走真正的“关窗口”流程


app.App.__init__ = _init

# 同一个进程里要连着跑好几次 main()：单实例互斥量只认“另一个进程”，这里直接放行。
# 不放行的话第二次就会弹“已经开着了”的模态框，测试一直卡在那里。
app._claim_single_instance = lambda: True
# 开机探窗口会真去连桌面上的浏览器（顺手装空格守卫）：测试里一律当成“没有窗口”，
# 不然跑一次测试就会去碰用户正开着的那个 Edge。
app.existing_page_count = lambda: 0


def _auto_close(self, *a, **kw):
    # 用 on_close() 关，而不是直接 destroy()：这样 also 走一遍真实的收尾
    # （保存配置、取消日志轮询、关浏览器），关窗时不会冒出“invalid command name ..._drain”
    self.after(800, lambda: _current["app"].on_close())
    _orig(self, *a, **kw)


tk.Tk.mainloop = _auto_close

# 全程不碰用户真正的 config.json：把 CONFIG_PATH 指到临时文件（以前是“改真配置再还原”，
# 测试被中途掐断就还原不了，会把人家的翻页方式留在测试值上——踩过一次）。
_orig_cfg_path = app.CONFIG_PATH
_cfg_path = os.path.join(tempfile.gettempdir(), "auto_next_page_startup_config.json")
app.CONFIG_PATH = _cfg_path

_real = os.path.join(app.APP_DIR, "config.json")
base = {}
if os.path.exists(_real):
    try:
        with open(_real, encoding="utf-8") as fh:
            base = json.load(fh)
    except Exception:
        base = {}

results = []
try:
    for mode in ("merge", "url", "click", "scroll"):
        raw = dict(base)
        raw["page_mode"] = mode
        with open(_cfg_path, "w", encoding="utf-8") as fh:
            json.dump(raw, fh, ensure_ascii=False, indent=2)
        app.main()
        results.append(mode)
        print(f"startup OK: {mode}")
finally:
    app.CONFIG_PATH = _orig_cfg_path
    try:
        os.remove(_cfg_path)
    except OSError:
        pass

assert not os.path.exists(os.path.join(app.APP_DIR, "error.log")), "启动写了 error.log"
print("全部启动冒烟通过:", results)
