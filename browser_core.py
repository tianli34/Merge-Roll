# -*- coding: utf-8 -*-
"""各模式共用的浏览器能力：翻页、等图、平滑滚动、页面信息。

合并功能在 merge.py；这里只放“点击/URL 翻页、滚动、只滚动”也会用到的代码，
不反向依赖 app.py，避免 app ↔ merge 循环导入。
"""

from __future__ import annotations

import re
import time
import weakref
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app import Config, Controller


# --------------------------------------------------------------------------- #
# URL 递增翻页：.../3738.html → .../3738_2.html → .../3738_3.html
# --------------------------------------------------------------------------- #
URL_RE = re.compile(r"^(?P<base>.*?)(?:_(?P<num>\d+))?\.(?P<ext>html?|shtml|xhtml)$", re.IGNORECASE)


def parse_paged_url(url: str):
    """解析出 (base, 起始页码, 扩展名, 页码位数)；不支持的形式返回 None。"""
    clean = (url or "").split("#")[0].strip()
    if "?" in clean:
        return None
    match = URL_RE.match(clean)
    if not match:
        return None
    num = match.group("num")
    return match.group("base"), int(num) if num else 1, match.group("ext"), len(num) if num else 0


def paged_url(url: str, index: int) -> str:
    parsed = parse_paged_url(url)
    if parsed is None:
        return ""
    base, _, ext, width = parsed
    if index <= 1:
        return f"{base}.{ext}"
    return f"{base}_{index:0{width}d}.{ext}" if width else f"{base}_{index}.{ext}"


def _tab_label(page, fallback: str = "") -> str:
    """日志里给“目标标签页”起个名字：优先页面标题，其次网址，都没有才用 fallback。

    滚动日志要写清“现在滚的是哪个标签页”，不然同一串日志里开着好几页时分不清
    是哪一页在动。返回带书名号的一句（如「合并页 · 3744」）；实在认不出返回
    空串，由调用方决定怎么措辞。
    """
    title = ""
    try:
        title = str(page.title() or "").strip()
    except Exception:                      # noqa: BLE001
        title = ""
    if title:
        return f"「{title}」"
    try:
        url = str(page.url or "").strip()
    except Exception:                      # noqa: BLE001
        url = ""
    if url and not url.startswith(("about:", "data:")):
        short = url.split("://", 1)[-1]
        if len(short) > 70:
            short = short[:67] + "..."
        return f"「{short}」"
    return f"「{fallback}」" if fallback else ""


# --------------------------------------------------------------------------- #
# 浏览器动作
# --------------------------------------------------------------------------- #
def _viewport_center(page):
    """鼠标落点：有模拟视口就用它，没有（跟随窗口）就问页面要 innerWidth/Height。"""
    try:
        size = page.viewport_size
    except Exception:
        size = None
    if size:
        return size["width"] // 2, size["height"] // 2
    try:
        width, height = page.evaluate("() => [innerWidth, innerHeight]")
        return int(width) // 2, int(height) // 2
    except Exception:
        return 400, 400


def _activate(page, log=None):
    """把页面拉到前台，并把鼠标放进视口——滚轮事件才会落到页面里。"""
    try:
        page.bring_to_front()
    except Exception:
        pass
    try:
        cx, cy = _viewport_center(page)
        page.mouse.move(cx, cy)
    except Exception:
        pass


def _silent(cfg) -> bool:
    """这一趟是不是“后台静默打开”（自动续篇用）：不切标签页、不动窗口尺寸/鼠标。"""
    return bool(getattr(cfg, "silent_open", False))


def _wait_ready(page, ctl: Controller, activate: bool = True) -> None:
    try:
        page.wait_for_load_state("domcontentloaded", timeout=15000)
    except Exception:
        pass
    if ctl.stopped:
        return
    if not activate:
        # 后台标签页：不能 bring_to_front，否则刚静默打开又被这一下抢回前台
        return
    _activate(page)


def _to_top(page) -> None:
    try:
        page.mouse.move(*_viewport_center(page))
        page.keyboard.press("Home")
        # behavior:'instant' 才会无视站点 CSS 里的 scroll-behavior:smooth，
        # 否则“回到顶部”会自己演一段动画，跟后面的逐帧滚动打架。
        page.evaluate("() => window.scrollTo({top: 0, left: 0, behavior: 'instant'})")
    except Exception:
        pass


def _scroll_y(page) -> float:
    try:
        return float(page.evaluate("() => window.scrollY || document.documentElement.scrollTop || 0"))
    except Exception:
        return 0.0


# --------------------------------------------------------------------------- #
# 平滑滚动：页面内 requestAnimationFrame 驱动
#
# 为什么不用“每 50ms 发一次滚轮/scrollBy”：那样每步会走 speed×0.05 像素
# （500px/s 时是 25px 一步），浏览器按帧落地，中间 2~3 帧完全不动、
# 然后猛跳 25px——看起来就是图片在抖。实测 500px/s：逐帧位移只有 {0, 25}
# 两种值、67% 的帧位移为 0，速度方差 ~640；改成页面内 rAF 逐帧推进后
# 每帧走 8~9px、没有静止帧，方差降到 ~46。速度越快跳得越大，所以“抖动”
# 确实和速度相关，但根子在步进方式。
#
# 另外这里用 scrollTo({behavior:'instant'})：站点若给 html 写了
# scroll-behavior:smooth，普通 scrollTo 会被浏览器再插一段动画，和我们的
# 逐帧推进互相拉扯，同样会抖。
# --------------------------------------------------------------------------- #
AUTOSCROLL_JS = r"""
() => {
  const KEY = '__autoScroll';
  let S = window[KEY];
  if (!S || S.version !== 5) {
    S = window[KEY] = {
      version: 5, running: false, paused: false, speed: 500,
      acc: 0, last: 0, raf: 0, limit: 0, startY: 0, frames: 0, guard: false
    };
    const frame = (now) => {
      if (!S.running) { S.raf = 0; return; }
      S.frames += 1;
      const dt = Math.min(0.25, Math.max(0, (now - S.last) / 1000));
      S.last = now;
      if (S.paused) { S.raf = requestAnimationFrame(frame); return; }
      S.acc += S.speed * dt;
      const whole = Math.floor(S.acc);
      if (whole <= 0) { S.raf = requestAnimationFrame(frame); return; }
      S.acc -= whole;
      const here = Math.round(window.scrollY || document.documentElement.scrollTop || 0);
      let step = whole;
      if (S.limit > 0) step = Math.max(0, Math.min(step, S.limit - (here - S.startY)));
      if (step > 0) {
        window.scrollTo({top: here + step, left: window.scrollX || 0, behavior: 'instant'});
      }
      if (S.limit > 0 && here + step - S.startY >= S.limit) { S.running = false; S.raf = 0; return; }
      S.raf = requestAnimationFrame(frame);
    };
    S.start = (speed, limit) => {
      S.speed = Math.max(1, Number(speed) || 1);
      S.limit = Math.max(0, Number(limit) || 0);
      S.startY = Math.round(window.scrollY || document.documentElement.scrollTop || 0);
      S.acc = 0;
      S.paused = false;
      S.frames = 0;
      S.last = performance.now();
      if (!S.running) { S.running = true; S.raf = requestAnimationFrame(frame); }
    };
    S.stop = () => { S.running = false; };
  }
  // 空格是“暂停 / 继续”的全局快捷键，浏览器又把它当“向下翻一屏”：不拦的话，按一下
  // 暂停页面同时跳一屏。拦在 keydown 捕获阶段，输入框 / 文本域 / 可编辑区里放行
  // （那里空格是打字）。
  //
  // **每次都先摘再挂，不靠“装过没有”的标记**：合并页是 set_content 出来的，它走
  // document.open() —— 浏览器会把挂在 window / document 上的监听器全摘掉，可是
  // Document 和 Window 对象都还是原来那个，标记变量一个都没少。以前按标记判断，
  // 于是合并页再也补不回监听器（现场读出来“滚动器=有 守卫=开 监听=有”，按空格
  // 照样翻一屏）。先 remove 再 add，不管监听器还在不在，挂完之后都恰好只有一个。
  const onKey = (e) => {
    const G = window[KEY];
    if (!G || !(G.guard || G.running)) return;
    if (!(e.code === 'Space' || e.key === ' ' || e.key === 'Spacebar' || e.keyCode === 32)) return;
    const t = e.target;
    const tag = (t && t.tagName) ? String(t.tagName).toUpperCase() : '';
    if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || (t && t.isContentEditable)) return;
    e.preventDefault();
  };
  if (window.__autoScrollKeyHandler) {
    try { window.removeEventListener('keydown', window.__autoScrollKeyHandler, true); } catch (e) {}
  }
  window.__autoScrollKeyHandler = onKey;
  window.addEventListener('keydown', onKey, true);
  window.__autoScrollSpaceGuard = true;
  // 诊断用标记挂在 <html> 上：换文档时这个元素是新的，标记跟着没了——`_space_state`
  // 才能说实话（挂在 document / window 上会跟着旧对象一起活下来，骗人）。init script
  // 跑在解析开始之前，那时 <html> 可能还没建出来，就等文档解析出根节点再补。
  const mark = () => {
    if (document.documentElement) document.documentElement.__autoScrollGuard = true;
  };
  if (!document.documentElement) {
    document.addEventListener('DOMContentLoaded', mark, {once: true});
  }
  mark();
  return true;
}
"""


def _smooth_install(page) -> bool:
    """装上（或复用）页面内的 rAF 滚动器；装不上返回 False，调用方回退到滚轮。"""
    try:
        return bool(page.evaluate(AUTOSCROLL_JS))
    except Exception:
        return False


def _smooth_start(page, speed: int, limit: int = 0) -> bool:
    """开始滚。先把上一次可能残留的帧停干净。

    `document.open()`（合并页 `set_content`）会把旧文档排的 requestAnimationFrame 掐掉，
    但 `S.running` 还是 true——不先复位，`start()` 见 running 为真就不再排帧，
    表现是“按空格该滚了，页面一动不动”。
    """
    try:
        page.evaluate(
            "([s, l]) => { const S = window.__autoScroll; if (!S) return false;"
            " S.running = false; if (S.raf) { try { cancelAnimationFrame(S.raf); } catch (e) {} }"
            " S.raf = 0; S.guard = true; S.start(s, l); return true; }",
            [max(1, int(speed)), max(0, int(limit))]
        )
        return True
    except Exception:
        return False


def _smooth_set(page, speed: int | None = None, paused: bool | None = None) -> None:
    """改速度 / 暂停，页面里的滚动器下一帧就生效。"""
    parts = ["() => { const S = window.__autoScroll; if (!S) return;"]
    if speed is not None:
        parts.append(f" S.speed = {max(1, int(speed))};")
    if paused is not None:
        parts.append(" S.paused = %s;" % ("true" if paused else "false"))
    parts.append(" }")
    try:
        page.evaluate("".join(parts))
    except Exception:
        pass


def _smooth_stop(page) -> None:
    """只停页面里的 rAF，**不碰空格守卫**。

    以前这里顺手把 guard 一起关掉（“滚完把空格还给浏览器”），于是滚完到下一次开滚
    之间按空格，浏览器又自己把页面翻一屏。守卫现在是“页面模式”，归 `_arm_space`
    和界面上那个热键开关管，滚动停下来不再动它。
    """
    try:
        page.evaluate("() => { const S = window.__autoScroll; if (S) S.stop(); }")
    except Exception:
        pass


def _space_guard(page, on: bool) -> bool:
    """开关页面里的“空格守卫”：热键管着这一页的时候，把空格从浏览器手里抢过来。

    浏览器自己把空格当“向下翻一屏”，而空格又是我们的暂停 / 继续——不拦的话，
    按一下暂停，页面同时往下跳一屏，暂停的位置就丢了。守卫本身装在
    `AUTOSCROLL_JS` 里（keydown 捕获阶段 `preventDefault`），这里只切开关：

    - 接管一页就开着（`_arm_space`，见下面为什么不能只在滚动时开）；
    - 输入框 / 文本域 / contenteditable 里守卫不拦——那里空格是打字。

    页面里没装过滚动器（或拿不到）时返回 False，调用方可以当没这回事。
    """
    flag = "true" if on else "false"
    try:
        return bool(page.evaluate(
            "() => { const S = window.__autoScroll; if (!S) return false;"
            " S.guard = " + flag + "; return true; }"
        ))
    except Exception:
        return False


# 每个浏览器上下文挂过的 init script 是“开”还是“关”（同状态不重复挂；来回切开关时
# 补挂一份新的，按注册顺序后挂的生效——Playwright 也没有拆 init script 的接口）
_SPACE_CTX_STATE: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()

# 装滚动器 + 按开关拨 guard。init script 里写死的是**挂的时候**那个开关值。
_SPACE_GUARD_JS = ("(" + AUTOSCROLL_JS + ")();"
                   " if (window.__autoScroll) window.__autoScroll.guard = %s;")


def _space_ctx_script(ctx, on: bool = True) -> None:
    """把空格守卫挂到**整个浏览器上下文**上：以后任何新文档一起来就带着守卫。

    为什么不能只挂“工具碰过的页”：图集是一篇一篇看的，用户经常自己在浏览器里新开
    一个标签页 / 点开一个链接——那一页工具从没碰过，守卫自然没有，按空格就是浏览器
    原生“向下翻一屏”。用户看到的“第一下、第二下、任何一下都拦不到”就是这么来的。
    `ctx.add_init_script` 覆盖“在这个上下文里创建 / 导航的每个文档”，自己开的标签页
    也算，于是守卫和页面之间不再有时间差。

    script 里写死的是挂的时候那个开关值：热键关掉时补挂一份 `guard = false` 的，
    否则换文档后新文档又把空格扣住，浏览器里翻不了页。
    """
    if ctx is None:
        return
    try:
        if _SPACE_CTX_STATE.get(ctx) is on:
            return
    except TypeError:                  # 上下文对象不能被弱引用：退回“每次都挂一份”
        pass
    try:
        ctx.add_init_script(_SPACE_GUARD_JS % ("true" if on else "false"))
    except Exception:
        return
    try:
        _SPACE_CTX_STATE[ctx] = on
    except TypeError:
        pass


def _space_state(page) -> dict:
    """读一页的“空格守卫现场”：滚动器在不在、守卫开没开、监听器挂没挂、滚到哪了。

    只给日志用。排查“按空格没拦住”时，这一行能分清到底是哪一种：

    - `scroller=False`：这一页根本没装过守卫（工具没碰过它，或者刚换过文档）；
    - `guard=False`：装了但开关是关的（热键被关掉 / init script 挂的是 false 那份）；
    - `listener=False`：这份文档里监听器没挂上（`document.open` 换过文档就会这样，
      补一次 `_arm_space` 才回来——**标记挂在 <html> 上，别信 window / document
      上那种标记**：换文档时 Document 和 Window 对象都是原来那个，标记会活下来骗人）；
    - 三样都正常却还是跳了：那说明浏览器处理这次按键的时机早于页面脚本。

    读不到（页面正在跳转 / 已经关了）就返回空字典，调用方当没这回事。
    """
    try:
        out = page.evaluate(
            "() => { const S = window.__autoScroll;"
            " let y = 0, h = 0;"
            " try { y = Math.round(window.scrollY);"
            "       h = Math.round(document.documentElement.scrollHeight || 0); } catch (e) {}"
            " return { scroller: !!S, guard: !!(S && S.guard),"
            "          listener: !!(document.documentElement &&"
            "                        document.documentElement.__autoScrollGuard),"
            "          y: y, h: h }; }"
        )
        return out if isinstance(out, dict) else {}
    except Exception:
        return {}


def _space_state_text(st: dict) -> str:
    """把 `_space_state` 的结果压成一行中文（日志里一行看得完）。"""
    if not st:
        return "读不到（页面可能正在跳转，或者已经关了）"
    return "滚动器=%s 守卫=%s 监听=%s scrollY=%s/%s" % (
        "有" if st.get("scroller") else "无",
        "开" if st.get("guard") else "关",
        "有" if st.get("listener") else "无",
        st.get("y", "?"),
        st.get("h", "?"),
    )


def _arm_space(page, cfg) -> bool:
    """按配置把“空格归工具”这个**页面状态**对齐到某一页。

    以前守卫只在“正在滚”的时候开，滚完就关——于是“下一页要按空格启动滚动”这类
    动作，空格同时被浏览器当成“向下翻一屏”，页面先跳一屏才开始滚（第一次滚、
    合并完第一次按空格都是这个毛病）。守卫装的时机比按空格完不可能早，所以改成
    接管一页就装、一直装着，只有热键关掉时才还给浏览器。

    - `cfg.space_pause=True`：装上滚动器（守卫长在 `AUTOSCROLL_JS` 里）并把开关打
      开。合并页 `set_content` 换了整份文档以后要重新调一次，监听器才会跟着回来。
    - `cfg.space_pause=False`：空格不归工具管，还给浏览器当翻页（只关开关，不拆监听器）。

    页面拿不到 / 装不上时返回 False，调用方不用当回事。
    """
    if page is None:
        return False
    on = bool(getattr(cfg, "space_pause", True))
    if on:
        _smooth_install(page)          # 守卫本身长在 AUTOSCROLL_JS 里（当前文档）
    try:
        ctx = page.context            # 挂到上下文上：用户自己新开的标签页也算
    except Exception:
        ctx = None
    _space_ctx_script(ctx, on)
    return _space_guard(page, on)


# --------------------------------------------------------------------------- #
# 右键菜单：右键已经被工具拿去当“开始”了，浏览器再弹菜单只会挡路
#
# 和空格守卫同一套路子——拦在页面里（`contextmenu` 捕获阶段 preventDefault），
# 不挂系统钩子。这样：
#   - 只影响工具控制的这个浏览器，别的程序右键菜单照旧；
#   - 输入框 / 文本域 / 可编辑区里**不拦**，那里右键是“粘贴”；
#   - 浏览器自己的 chrome（标签栏、地址栏、工具栏）拦不到，那是浏览器 UI，
#     不是页面，得挂系统钩子才能拦，不做。
# --------------------------------------------------------------------------- #
CTX_MENU_BODY = r"""
  // 每次都必须真的挂一遍，不能靠 window 上的标记提前返回：
  // 合并页是 set_content（document.open）出来的，浏览器会把 Window / Document 上
  // 的所有监听器摘掉，但 Window 对象复用得一模一样、挂在上面的自定义属性一个不少。
  // 以前这里写的是 `if (window.__wbNoCtxMenu) return true`，结果合并页被 set_content
  // 之后补装这一次直接空转——现场表现就是“右键菜单又弹出来了”。
  // 所以固定一个具名 handler：先撤再挂，重复调用只会留一份。
  const KEY = '__wbNoCtxMenuHandler';
  if (typeof window[KEY] !== 'function') {
    window[KEY] = (e) => {
      const t = e.target;
      const tag = (t && t.tagName) ? String(t.tagName).toUpperCase() : '';
      if (tag === 'INPUT' || tag === 'TEXTAREA' || (t && t.isContentEditable)) return;
      e.preventDefault();
    };
  }
  try { window.removeEventListener('contextmenu', window[KEY], true); } catch (err) {}
  window.addEventListener('contextmenu', window[KEY], true);
  return true;
"""


def _mute_context_menu(page) -> bool:
    """当前这份文档里屏蔽右键菜单。

    **重复调用就是重装**：合并页被 `set_content` 摘掉监听器之后，靠的就是再调一次
    （见 `CTX_MENU_BODY` 里的说明，别改回“装过就跳过”）。
    """
    try:
        return bool(page.evaluate("() => {" + CTX_MENU_BODY + "}"))
    except Exception:
        return False


# 每页只挂一份 init script：页面对象一多、任务跑得久，`_prep_page` 会被叫很多次，
# 不判重的话每次导航都要把几十份一模一样的脚本各跑一遍。
_CTX_INIT_SEEN: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()


def _install_ctx_menu(page) -> bool:
    """给这一页装上右键菜单守卫：现在的文档一份，以后每次跳转 / 新文档再来一份。

    只装当前文档是不够的：图集站点点“下一页”、URL 递增模式都会换文档，
    监听器会随旧文档一起消失；`page.add_init_script` 让每个新文档都自动装上。

    但 init script **救不了合并页**：`set_content` / `document.open()` 不创建新 Window，
    init script 不会重跑，只有这里显式 `_mute_context_menu` 那一下能装回去——
    所以下面这个返回值很要紧，`_prep_page` 靠它把合并页补上。
    """
    try:
        first = page not in _CTX_INIT_SEEN
    except TypeError:                       # 页面对象不可哈希：退回每次挂
        first = True
    if first:
        try:
            page.add_init_script("(() => {" + CTX_MENU_BODY + "})()")
            _CTX_INIT_SEEN[page] = True
        except Exception:
            pass
    return _mute_context_menu(page)


def _smooth_frames(page) -> int:
    """rAF 已经跑了多少帧：用来区分“页面被挂起”和“页面在动但滚不动”。"""
    try:
        return int(page.evaluate(
            "() => { const S = window.__autoScroll; return S ? S.frames : -1; }"
        ) or -1)
    except Exception:
        return -1


def _use_smooth(cfg: Config) -> bool:
    """脚本滚动走页面内 rAF（最平滑）；滚轮模式给“只认滚轮事件”的站点留着。"""
    return cfg.mode == "js"


def _is_merged_page(page) -> bool:
    """合并页是我们自己 set_content 的文档，不依赖站点脚本，脚本滚动一定可用。"""
    try:
        return bool(page.evaluate("() => !!document.getElementById('merged-auto')"))
    except Exception:
        return False


def _wait_images(page, ctl: Controller, budget: float, min_width: int = 0,
                 label: str = "", steady: float = 2.0, log=None) -> None:
    """等图片下载告一段落（不是等到“全都成功”），最多 budget 秒。

    判断标准：没有还在下载的图就结束；下载数长时间不动（站点卡住）也结束。
    steady 是“多久没进展算卡住”，默认 2 秒——只适合本地或快站。
    出图慢的站点（排队时进度是成批到达的）必须放大，否则会在下载途中被误判。

    min_width=1 时 1×1 的图算作失败——很多站点先用 grey.gif 占位，
    这种图交给调用方重试或丢弃，不应该把整个等待拖满预算。
    label 不为空时把「已加载 n/N 张」写到合并页左下角，免得看着像卡住。
    """
    deadline = time.time() + max(0.0, budget)
    started = time.time()
    last = None
    stable = 0.0
    last_log = 0.0
    while time.time() < deadline:
        if ctl.stopped:
            return
        try:
            info = page.evaluate(
                "(mw) => { const im = Array.from(document.images);"
                " return {n: im.length,"
                " pending: im.filter(i => !i.complete).length,"
                " failed: im.filter(i => i.complete && i.naturalWidth <= mw).length}; }",
                min_width,
            )
        except Exception:
            return
        if not isinstance(info, dict) or not info.get("n"):
            return
        total = int(info.get("n") or 0)
        pending = int(info.get("pending") or 0)
        failed = int(info.get("failed") or 0)
        if label:
            _set_bar(page, f"{label}已加载 {max(0, total - pending - failed)}/{total} 张…")
        if not pending:
            return
        if log and time.time() - last_log >= 20:
            last_log = time.time()
            log(f"{label}还有 {pending} 张在下载（已等 {int(time.time() - started)} 秒，"
                f"最多 {int(budget)} 秒）")
        if info == last:
            stable += 0.4
            if stable >= max(0.4, steady):    # 连续 steady 秒没有任何进展，当作卡住
                return
        else:
            stable = 0.0
            last = info
        if not ctl.sleep(0.4):
            return


def _looks_empty(page) -> bool:
    """正文既没有文字也没有图片，基本可以判定是空页 / 已到末尾。"""
    try:
        info = page.evaluate(
            "() => ({t: document.body ? document.body.innerText.trim().length : 0,"
            " i: document.images.length})"
        )
    except Exception:
        return False
    if not isinstance(info, dict):
        return False
    return info.get("t", 0) < 30 and info.get("i", 0) == 0


CONTENT_SELECTORS = [
    "#pageContainer", "#content", ".article-content", ".post-content",
    "article", "#article", ".entry-content", "#cont",
]


def _content_empty(page) -> bool:
    """常见正文容器存在但里面没字也没图 —— 说明这一页是空壳。"""
    try:
        return bool(
            page.evaluate(
                """(sels) => {
                     for (const s of sels) {
                       const el = document.querySelector(s);
                       if (!el) continue;
                       const text = (el.innerText || '').trim().length;
                       const imgs = el.querySelectorAll('img').length;
                       return text < 20 && imgs === 0;
                     }
                     return false;
                   }""",
                CONTENT_SELECTORS,
            )
        )
    except Exception:
        return False


def _goto(page, url: str, cfg: Config, ctl: Controller, log, state: dict,
          wait_imgs: bool = True) -> bool:
    """打开一页。站点慢的时候单次 45 秒会超时，这里给两次机会。

    实测同一篇 `goto` 会偶发 45 秒超时（站点 TTFB 抖动 + 后台还有图片在传），
    紧接着重试一次基本都能打开，所以不值得让整篇任务失败。
    """
    resp = None
    for attempt in (1, 2):
        try:
            resp = page.goto(url, wait_until="domcontentloaded", timeout=60000)
            break
        except Exception as exc:
            detail = str(exc).splitlines()[0] if str(exc) else exc.__class__.__name__
            if attempt == 1 and not ctl.stopped:
                log(f"打开超时，等 2 秒重试一次：{detail[:60]}")
                if not ctl.sleep(2.0):
                    return False
                continue
            log(f"打开失败：{detail}")
            return False
    if resp is not None and resp.status >= 400:
        log(f"HTTP {resp.status}，没有更多页了，停止")
        return False
    _wait_ready(page, ctl, activate=not _silent(cfg))
    if wait_imgs:
        _wait_images(page, ctl, max(6.0, float(cfg.settle) * 3))

    if _looks_empty(page):
        log("这一页没有任何内容，停止")
        return False
    if state.get("loaded", 0) >= 1 and _content_empty(page):
        log("这一页正文容器是空的（通常表示已超出末页），停止")
        return False
    state["loaded"] = state.get("loaded", 0) + 1
    return True


def _set_bar(page, text: str) -> None:
    try:
        page.evaluate(
            "(t) => { const el = document.getElementById('merged-bar'); if (el) el.textContent = t; }",
            text,
        )
    except Exception:
        pass


def _window_metrics(page):
    """返回 (可视宽度, 可视高度, 文档宽度)；拿不到返回 None。"""
    try:
        data = page.evaluate(
            "() => [innerWidth, innerHeight, document.documentElement.scrollWidth]"
        )
    except Exception:
        return None
    if not isinstance(data, (list, tuple)) or len(data) != 3:
        return None
    try:
        return tuple(int(v) for v in data)
    except Exception:
        return None


def _image_stats(page):
    """返回 (已加载, 下载中, 失败, 总数)；拿不到返回 None。"""
    try:
        data = page.evaluate(
            """() => { const im = Array.from(document.images);
                 return {loaded: im.filter(i => i.complete && i.naturalWidth > 1).length,
                         pending: im.filter(i => !i.complete).length,
                         failed: im.filter(i => i.complete && i.naturalWidth <= 1).length,
                         total: im.length}; }"""
        )
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    try:
        return (int(data.get("loaded") or 0), int(data.get("pending") or 0),
                int(data.get("failed") or 0), int(data.get("total") or 0))
    except Exception:
        return None


def _wait_pending_at_bottom(page, ctl: Controller, log,
                            budget: float, no_progress: float = 60.0) -> None:
    """滚到底但还有图在下载：在这里等它们下完，而不是到点静默走人。

    两个刹车：总预算 budget 秒；以及连续 no_progress 秒一张都没下来
    （站点真断了，再等也没意义）。等待中如实写日志，免得用户以为卡死。
    """
    if budget <= 0:
        return
    t0 = time.time()
    last = None
    flat = 0.0
    tick = 0.6
    while time.time() - t0 < budget:
        if ctl.stopped:
            return
        stats = _image_stats(page)
        if not stats or not stats[1]:
            return
        pending = stats[1]
        if last is not None and pending < last:
            flat = 0.0
        else:
            flat += tick
        last = pending
        waited = int(time.time() - t0)
        if flat >= no_progress:
            log(f"连续 {int(flat)} 秒没有新图下来（还差 {pending} 张），先按已加载的继续")
            return
        _set_bar(page, f"滚到底 · 还差 {pending}/{stats[3]} 张图片，已等 {waited}s…")
        if not ctl.sleep(tick):
            return
    stats = _image_stats(page)
    if stats and stats[1]:
        log(f"已等满 {int(budget)} 秒，还有 {stats[1]} 张没下完"
            f"（站点出图慢或被限流），先按已加载的继续")


def _scroll_through(page, cfg: Config, ctl: Controller, log, max_minutes: float = 20.0,
                    follow_pending: bool = False,
                    pending_budget: float = 60.0, no_progress: float = 60.0,
                    tab_watch=None) -> None:
    """一直滚到页面底部（合并模式下用），高度随图片加载增长会实时重算。

    follow_pending=True 时，滚到底但还有图片在下载就不算结束：等一会儿再继续，
    免得页面底部后半截图片还没下完就停了。pending_budget 是这份等待的总预算，
    出图慢的站点要按张数放大（见 _wait_budget）；no_progress 是“多久没新图就算它断了”。

    tab_watch（可选，见 app._TabWatch）：滚动只作用于当前标签页，人切走了就停下。
    它是从 app 传进来的一个带 `poll()` 的对象——这里不反向 import app，避免循环依赖。
    """
    # 合并页强制用脚本滚动：滚轮按次落地、一阶一阶跳（实测 75% 的帧是静止的），
    # 在长图上看起来就像图片在抖；而合并页是本地文档，rAF 逐帧推进一定可用。
    merged = _is_merged_page(page)
    installed = _smooth_install(page)          # 顺带装上“空格守卫”（滚轮模式只用到它）
    _arm_space(page, cfg)                      # 热键开着就先拦住空格，滚完也不还回去
    try:
        if (merged or _use_smooth(cfg)) and installed:
            if merged and not _use_smooth(cfg):
                log(f"{_tab_label(page)}改用“脚本滚动”逐帧推进（滚轮模式会一阶一阶跳，看着像图片在抖）")
            _scroll_through_js(page, cfg, ctl, log, max_minutes, follow_pending,
                               pending_budget, no_progress, tab_watch)
        else:
            _scroll_through_wheel(page, cfg, ctl, log, max_minutes, follow_pending,
                                  pending_budget, no_progress, tab_watch)
    finally:
        # 滚完只把守卫恢复成“热键开关该有的样子”，不是一律撤掉：下一按空格要是
        # “接着滚 / 重新滚”，这一下不能再被浏览器当成翻页（见 _arm_space）。
        _arm_space(page, cfg)


def _bottom_gap(page):
    """离页面底部还有多少像素；取不到返回 None。"""
    try:
        bottom = page.evaluate(
            "() => document.documentElement.scrollHeight - window.innerHeight"
        )
    except Exception:
        return None
    return bottom if isinstance(bottom, (int, float)) else None


def _scroll_through_js(page, cfg: Config, ctl: Controller, log, max_minutes: float,
                       follow_pending: bool, pending_budget: float = 60.0,
                       no_progress: float = 60.0, tab_watch=None) -> None:
    """平滑模式：页面内 rAF 逐帧推进，Python 只做监控（100ms 一次）。

    速度 / 暂停都是即时下发的，所以运行中拖动调速条下一帧就变。
    """
    speed = ctl.speed_or(cfg.speed)
    if not _smooth_start(page, speed, 0):
        _scroll_through_wheel(page, cfg, ctl, log, max_minutes, follow_pending,
                              pending_budget, no_progress, tab_watch)
        return

    deadline = time.time() + max_minutes * 60
    last_y = None
    last_frames = -1
    idle = 0.0
    paused = False
    tick = 0.1

    try:
        while time.time() < deadline:
            if ctl.stopped:
                return
            if tab_watch is not None and tab_watch.poll():
                # 只滚当前标签页：人切走了就别在后台偷偷往下推（后台页还会被节流）
                tab_watch.stop_note(log)
                return
            # 注意：这里不能用 ctl.sleep()——它会在暂停期间一直阻塞，
            # 而位移是页面里的 rAF 在跑，阻塞期间就没法把“暂停”下发给页面。
            running = ctl.running
            if not running:
                if not paused:
                    _smooth_set(page, paused=True)
                    paused = True
                time.sleep(0.05)
                continue
            if paused:
                _smooth_set(page, paused=False)
                paused = False

            live = ctl.speed_or(cfg.speed)
            if live != speed:                     # 运行中调速：下一帧生效
                speed = live
                _smooth_set(page, speed=speed)

            bottom = _bottom_gap(page)
            if bottom is None:
                return
            y = _scroll_y(page)
            if y >= bottom - 4:
                if not follow_pending:
                    return
                # 滚到底后还有图在下载：在这里老实等（预算按张数算），不再等 60 秒就走人
                _wait_pending_at_bottom(page, ctl, log, pending_budget, no_progress)
                return

            frames = _smooth_frames(page)
            if last_y is not None and abs(y - last_y) < 1:
                idle += tick
                if idle >= 2.0 and frames >= 0 and frames == last_frames:
                    # rAF 只在页面可见时跑：窗口被最小化/完全遮住时浏览器会停掉它，
                    # 这时页面根本不会动，换滚轮（CDP 输入不受可见性限制）继续。
                    log(f"{_tab_label(page)}页面 2 秒没动且动画被浏览器挂起（窗口在后台或被遮住），改用鼠标滚轮继续")
                    _smooth_stop(page)
                    remain = max(0.5, (deadline - time.time()) / 60.0)
                    _scroll_through_wheel(page, cfg, ctl, log, remain, follow_pending,
                                          pending_budget, no_progress, tab_watch)
                    return
                if idle >= 20.0:
                    log(f"{_tab_label(page)}滚了 20 秒页面纹丝不动：多半是内容放在内部容器里滚（window 不滚），"
                        "或页面拦了滚动事件；换成“鼠标滚轮”再试，仍不行就只能手动拖滚动条")
                    return
            else:
                idle = 0.0
            last_y = y
            last_frames = frames

            time.sleep(tick)
    finally:
        _smooth_stop(page)
    log(f"{_tab_label(page)}到达滚动时限，停止")


def _scroll_through_wheel(page, cfg: Config, ctl: Controller, log, max_minutes: float = 20.0,
                          follow_pending: bool = False, pending_budget: float = 60.0,
                          no_progress: float = 60.0, tab_watch=None) -> None:
    """滚轮模式：给“只认滚轮事件”的站点留着。

    位移按经过的时间累计（不再用固定的 step），所以实际速度更接近设定值；
    但滚轮是逐次派发的，浏览器按帧落地，仍然会有阶梯感——要平滑用脚本滚动。
    """
    tick = 0.05
    page.mouse.move(*_viewport_center(page))
    deadline = time.time() + max_minutes * 60
    last_y = None
    idle = 0.0                     # 滚了却不动的时间：站点可能把内容放在内部容器里
    acc = 0.0
    last = time.monotonic()

    while time.time() < deadline:
        if ctl.stopped:
            return
        if tab_watch is not None and tab_watch.poll():
            # 滚轮是 CDP 派发的，后台标签页照样会动——所以这里更得看住当前标签页
            tab_watch.stop_note(log)
            return
        if not ctl.running:
            ctl.sleep(tick)
            last = time.monotonic()
            acc = 0.0
            continue
        bottom = _bottom_gap(page)
        if bottom is None:
            return
        y = _scroll_y(page)
        if y >= bottom - 4:
            if not follow_pending:
                return
            _wait_pending_at_bottom(page, ctl, log, pending_budget, no_progress)
            return

        if last_y is not None and abs(y - last_y) < 1:
            idle += tick
            if idle >= 20.0:
                log(f"{_tab_label(page)}滚了 20 秒页面纹丝不动：多半是内容放在内部容器里滚（window 不滚），"
                    "或页面拦了滚轮事件；仍不行就只能手动拖滚动条")
                return
        else:
            idle = 0.0
        last_y = y

        speed = ctl.speed_or(cfg.speed)
        now = time.monotonic()
        acc += speed * max(0.0, min(0.25, now - last))
        last = now
        dy = int(acc)
        acc -= dy
        if dy > 0:
            try:
                page.mouse.wheel(0, dy)
            except Exception:
                return
        if not ctl.sleep(tick):
            return
    log(f"{_tab_label(page)}到达滚动时限，停止")


def _click_next(ctx, page, cfg: Config, ctl: Controller, log):
    """点击下一页，返回新的 page；失败返回 None。"""
    selector = (cfg.selector or "").strip()
    if not selector:
        log("未填写“下一页”选择器，无法翻页")
        return None

    before_pages = list(ctx.pages)
    url_before = page.url
    try:
        loc = page.locator(selector).first
        try:
            loc.scroll_into_view_if_needed(timeout=3000)
        except Exception:
            pass
        loc.click(timeout=8000)
    except Exception as exc:
        first_line = str(exc).splitlines()[0] if str(exc) else exc.__class__.__name__
        log(f"点击“下一页”失败：{first_line}")
        return None

    # 等待地址变化 / 新标签页，最多 1.2 秒
    deadline = time.time() + 1.2
    while time.time() < deadline and not ctl.stopped:
        added = [pg for pg in ctx.pages if pg not in before_pages]
        if added:
            new_page = added[-1]
            log("检测到新标签页，已切换到新页面")
            try:
                page.close()
            except Exception:
                pass
            _wait_ready(new_page, ctl, activate=not _silent(cfg))
            _wait_images(new_page, ctl, max(6.0, float(cfg.settle) * 3))
            return new_page
        if page.url != url_before:
            break
        time.sleep(0.05)

    _wait_ready(page, ctl, activate=not _silent(cfg))
    _wait_images(page, ctl, max(6.0, float(cfg.settle) * 3))
    return page