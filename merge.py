# -*- coding: utf-8 -*-
"""合并成一页：整组图片解析、合并页渲染、逐页抓取（合并后不自动滚动）。

只依赖 browser_core 的通用能力，不反过来依赖 app.py；
app.py 通过 run_merge() 调用。
"""

from __future__ import annotations

import base64
import html as html_lib
import re
import time
from typing import TYPE_CHECKING
from urllib.parse import urljoin

from browser_core import (
    CONTENT_SELECTORS,
    _click_next,
    _goto,
    _image_stats,
    _set_bar,
    _wait_images,
    _window_metrics,
    paged_url,
    parse_paged_url,
)

if TYPE_CHECKING:
    from app import Config, Controller


# --------------------------------------------------------------------------- #
# 合并页：本地文档，不带站点 CSS / JS
# --------------------------------------------------------------------------- #
MERGED_CSS = (
    "html,body{margin:0;padding:0;width:100%;background:#111;overflow-x:hidden}"
    "body{color:#e6e6e6;font:15px/1.7 'Segoe UI','Microsoft YaHei',sans-serif}"
    # 容器跟着窗口宽度走，靠 margin:auto 居中；不再固定 1400px 后靠边留白
    "#merged-auto{width:100%;max-width:1600px;margin:0 auto;padding:0 12px 28px;box-sizing:border-box}"
    # 图片：块级 + 左右 auto 居中；宽高都 auto，只受 max-width 限制，绝不写死高度。
    # 全部 !important，是因为站点常在图片或包裹层上写内联的 width/height/max-height，
    # 那会把图片压扁、裁掉一截，或者挤到一边（内联样式优先级高于普通样式表规则）。
    "#merged-auto img{display:block!important;width:auto!important;height:auto!important;"
    "max-width:100%!important;max-height:none!important;min-height:0!important;"
    "margin:0 auto 10px!important;background:#1b1b1b;object-fit:contain!important;"
    "position:static!important;float:none!important;transform:none!important;border:0}"
    # 站点残留的固定高度 / overflow:hidden 包裹层会把图片裁掉一截，这里统一放开
    "#merged-auto div,#merged-auto p,#merged-auto span,#merged-auto a{"
    "height:auto!important;max-height:none!important;overflow:visible!important;"
    "position:static!important;float:none!important}"
    "#merged-auto *{max-width:100%}"
    "#merged-bar{position:fixed;left:8px;bottom:8px;z-index:2147483647;"
    "font:12px/1.6 Consolas,monospace;color:#ddd;background:rgba(0,0,0,.72);"
    "padding:2px 8px;border-radius:4px;pointer-events:none}"
)


def _page_label(url: str) -> str:
    """合并页标题里带的文章标识（网址最后一段、去掉 .html）。

    合并页标题必须一页一个样：Edge 里所有标签页的 visibilityState 都报 visible，
    “重新滚动”只能靠窗口标题（= 活动标签页标题）认出正在看的是哪一页，
    全叫“合并页”的话多个合并标签页就分不出来了。
    """
    seg = (url or "").rstrip("/").rsplit("/", 1)[-1]
    seg = re.sub(r"\.(?:html?|shtml)$", "", seg, flags=re.IGNORECASE)
    return seg[:40]


def _merged_document(body: str, note: str, script: str = "", label: str = "") -> str:
    """合并页是一份全新文档：不带站点的 CSS / JS，避免它们把内容重新清空或隐藏。

    script 只放我们自己写的下载队列（见 WHOLE_QUEUE_JS），不引站点脚本。
    label 写进 <title>，让每个合并页的标签页名字不同（见 _page_label）。
    """
    tail = f"<script>{script}</script>" if script else ""
    title = "合并页" + (f" · {label}" if label else "")
    return (
        "<!doctype html><html lang=\"zh\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
        f"<title>{html_lib.escape(title)}</title><style>" + MERGED_CSS + "</style></head><body>"
        f"<div id=\"merged-auto\">{body}</div>"
        f"<div id=\"merged-bar\">{html_lib.escape(note)}</div>{tail}</body></html>"
    )


# --------------------------------------------------------------------------- #
# 整组图片：一页就带全所有图片地址的站点（图集站常见），不用逐页翻
#
# 翻页、取地址、把图片排在同一页是三件事。很多站点第 1 页的 HTML / 接口里
# 已经带着整组图片地址（base64 隐藏域、JSON 数组、脚本变量），分页只是前端
# 拿这组地址切片显示。这种情况一次 GET 就够：解码出地址 → 按顺序拼成一串
# <img> → 同一个浏览器会话里渲染成一页，既不用翻页，也不用先下载图片文件。
# --------------------------------------------------------------------------- #
JUNK_IMAGE_STEMS = {
    "grey", "gray", "blank", "spacer", "pixel", "1x1", "loading", "placeholder", "transparent",
}
B64_TOKEN_RE = re.compile(r"^[A-Za-z0-9+/]+={0,2}$")
IMG_EXT_RE = re.compile(r"\.(?:jpe?g|png|webp|gif|bmp)$", re.IGNORECASE)
JSON_IMG_RE = re.compile(
    r"""["']((?:https?:)?/{1,2}[^"'\s\\]{1,300}?\.(?:jpe?g|png|webp|gif|bmp)"""
    r"""|[^"'\s\\/:]{1,200}\.(?:jpe?g|png|webp|gif|bmp))["']""",
    re.IGNORECASE,
)


def _b64_to_path(token: str) -> str:
    """站点把图片路径 base64 藏起来时，还原成路径；不像图片地址就返回空串。

    先把片段里的空白全部去掉：有的站点会在隐藏域里按行折行（base64 中间夹换行/空格），
    旧代码只 strip() 两端，整串就被判成非法 base64，整组地址全丢，退回逐页抓 21 页。
    """
    token = "".join((token or "").split())
    if len(token) < 8 or not B64_TOKEN_RE.match(token):
        return ""
    try:
        text = base64.b64decode(token).decode("utf-8").strip()
    except Exception:
        return ""
    if not text or len(text) > 600 or not IMG_EXT_RE.search(text):
        return ""
    if any(ch in text for ch in ' \t\r\n"\'<>'):
        return ""
    return text


def _parse_img_list(raw: str) -> list[str]:
    """从一段字符串里取出图片地址：支持 base64 竖线列表、JSON 数组、逐行列表。"""
    raw = (raw or "").strip()
    if len(raw) < 20:
        return []

    if "|" in raw:
        chunks = [c for c in raw.split("|") if c.strip()]
        paths = [_b64_to_path(c) for c in chunks]
        good = [p for p in paths if p]
        # 以前要求「每一段都能解码」，只要有一段被截断/夹了脏数据，整组地址全被丢掉，
        # 结果退回逐页抓（3871 那次就是这样翻了 21 页）。能解出 >=2 条像图片路径的就认。
        if len(good) >= 2:
            return good

    urls = [u.strip() for u in JSON_IMG_RE.findall(raw) if len(u.strip()) > 4]
    if len(urls) >= 2:
        return urls

    hits = []
    for piece in re.split(r"[\s,;\[\]\(\)]+", raw):
        piece = piece.strip().strip("\"'").strip()
        if len(piece) > 4 and IMG_EXT_RE.search(piece):
            hits.append(piece)
    return hits if len(hits) >= 2 else []


def _normalize_urls(urls, base: str) -> list[str]:
    """补成绝对地址、按出现顺序去重、丢掉 1×1 占位图。"""
    out: list[str] = []
    seen = set()
    for item in urls or []:
        text = (item or "").strip().replace("\\/", "/")
        if not text:
            continue
        name = text.split("?")[0].split("#")[0].rsplit("/", 1)[-1].lower()
        stem = name.rsplit(".", 1)[0] if "." in name else name
        if stem in JUNK_IMAGE_STEMS:
            continue
        full = urljoin(base, text) if base else text
        if not full.startswith(("http://", "https://", "file://", "data:")):
            continue
        if full in seen:
            continue
        seen.add(full)
        out.append(full)
    return out


def _collect_whole_image_urls(page, notes: list | None = None):
    """在第 1 页里找“整组图片地址”。返回 (urls, 来源说明)；没有就返回 ([], "")。

    只认明显比本页展示得更多的列表（图集站是「整组地址 + 前端切片」），
    这样万一某个站点只是在隐藏域里放了本页那几张图，会照旧走逐页合并。
    notes 不为 None 时把「为什么没找到」写进去，好让日志说清楚，不再静默退回逐页。
    """
    def _note(text: str) -> None:
        if notes is not None:
            notes.append(text)

    try:
        found = page.evaluate(
            """() => {
                 const nodes = document.querySelectorAll(
                   'input[type=hidden], textarea, [id*=imgData], [id*=imgList], [id*=imglist],'
                   + '[id*=picList], [id*=piclist], [class*=imgData], [class*=imgList],'
                   + '[data-imgs], [data-images], [data-srcs], [data-list]'
                 );
                 const out = [];
                 for (const el of nodes) {
                   const raw = el.value || el.getAttribute('data-imgs')
                             || el.getAttribute('data-images') || el.getAttribute('data-srcs')
                             || el.getAttribute('data-list') || el.textContent || '';
                   if (typeof raw === 'string' && raw.length > 40) {
                     out.push({name: el.id || el.getAttribute('name') || el.tagName.toLowerCase(), raw});
                   }
                 }
                 const imgs = Array.from(document.querySelectorAll(
                   '#pageContainer img, #content img, article img, .article-content img'
                 ));
                 const visible = imgs.length;
                 const longest = Array.from(document.scripts)
                   .map(s => s.textContent || '')
                   .sort((a, b) => b.length - a.length)[0] || '';
                 return {found: out, visible, longest: longest.slice(0, 300000)};
               }"""
        )
    except Exception as exc:
        detail = str(exc).splitlines()[0] if str(exc) else exc.__class__.__name__
        _note(f"读取页面数据失败：{detail[:60]}")
        return [], ""
    if not isinstance(found, dict):
        _note("页面返回的数据格式不对")
        return [], ""

    base = page.url or ""
    try:
        visible = int(found.get("visible") or 0)
    except Exception:
        visible = 0

    best: list[str] = []
    best_src = ""
    for item in found.get("found") or []:
        if not isinstance(item, dict):
            continue
        urls = _normalize_urls(_parse_img_list(item.get("raw") or ""), base)
        if len(urls) > len(best):
            best, best_src = urls, f"#{item.get('name') or '隐藏域'}"

    # 兜底：脚本里一整组图片地址（JSON 数组 / 变量），阈值放大，避免误判
    script_urls = _normalize_urls(_parse_img_list(found.get("longest") or ""), base)
    if len(script_urls) >= 8 and len(script_urls) > len(best) * 2:
        best, best_src = script_urls, "页面脚本里的图片数组"

    if len(best) < 4 or len(best) <= visible:
        if best:
            _note(f"只解析出 {len(best)} 张，不比本页 {visible} 张多")
        else:
            _note(f"隐藏域/脚本里没有可用的图片列表（本页 {visible} 张）")
        return [], ""
    _note(f"解析出 {len(best)} 张（本页 {visible} 张）")
    return best, best_src


# 整组图的下载队列：页面只做执行，节奏由 Python 侧驱动。
#
# 两个坑都踩过了：
# 1. 81 张 <img> 同时带 src 挂上去，站点几秒内掐掉六成 HTTP/2 连接。
#    → 始终只有 BATCH 张在传，完成一张补一张。
# 2. **页面自己用 setTimeout 做超时**，在后台标签页会死：Chrome 对后台页
#    5 分钟后进入 intensive throttling，定时器被拉到一分钟才跑一次，
#    于是「挂上去的 11 张既不 load 也不 error」，队列整分钟不动。
#    → 超时不交给页面定时器，改由 Python 每 0.4 秒调 tick() 检查
#      `data-t` 时间戳，超时就标 bad 重挂。CDP 的 evaluate 不受节流影响。
#
# 所以页面里只有三个纯操作：pump（挂 n 张）、expire（标超时）、stats（统计）。
# 没有 Promise、没有定时器，标签页在前台后台都一样跑。
WHOLE_QUEUE_BATCH = 12          # 与 REPAIR_BATCH 同源：超过这个数站点就掐连接
WHOLE_IMAGE_TIMEOUT = 45.0      # 单张在传上限；站点吊着连接时靠它兜底重挂
WHOLE_QUEUE_ROUNDS = 3          # 每张最多挂几次（第 1 次原地址，之后 ?r= 破缓存）

WHOLE_QUEUE_JS = """(function () {
  var MAXTRY = __ROUNDS__;
  var root = document.getElementById('merged-auto');
  var bar = document.getElementById('merged-bar');
  if (!root) return;
  var imgs = Array.prototype.slice.call(root.querySelectorAll('img'));

  function st(img) { return img.getAttribute('data-state') || 'idle'; }
  function tries(img) { return Number(img.getAttribute('data-try') || 0); }

  // load / error 只改状态，不做调度：图片自己下载时事件照常触发，
  // 不受后台标签页节流影响（被节流的是定时器，不是网络和事件）。
  for (var q = 0; q < imgs.length; q++) {
    (function (img) {
      img.addEventListener('load', function () {
        img.setAttribute('data-state', img.naturalWidth > 1 ? 'ok' : 'bad');
      });
      img.addEventListener('error', function () { img.setAttribute('data-state', 'bad'); });
    })(imgs[q]);
  }

  function stats() {
    var ok = 0, wait = 0, retry = 0, dead = 0, idle = 0;
    for (var k = 0; k < imgs.length; k++) {
      var s = st(imgs[k]);
      if (s === 'ok') ok++;
      else if (s === 'loading') wait++;
      else if (s === 'bad') { if (tries(imgs[k]) >= MAXTRY) dead++; else retry++; }
      else idle++;
    }
    return {total: imgs.length, loaded: ok, pending: wait,
            failed: retry, dead: dead, idle: idle};
  }

  function paint(s) {
    if (!bar) return;
    bar.textContent = '整组 ' + s.total + ' 张 · 已下 ' + s.loaded + '/' + s.total +
      (s.pending ? ' · 在传 ' + s.pending : '') +
      (s.idle ? ' · 排队 ' + s.idle : '') +
      (s.failed ? ' · 待重试 ' + s.failed : '') +
      (s.dead ? ' · 放弃 ' + s.dead : '');
  }

  function start(img, bust) {
    var src = img.getAttribute('data-src');
    if (!src) {
      img.setAttribute('data-try', String(MAXTRY));
      img.setAttribute('data-state', 'bad');
      return false;
    }
    img.setAttribute('data-try', String(tries(img) + 1));
    img.setAttribute('data-t', String(Date.now()));
    img.setAttribute('data-state', 'loading');
    // 重试一律从 data-src 原文拼，避免 ?r= 一层层嵌套
    img.src = bust
      ? src.split('#')[0] + (src.indexOf('?') >= 0 ? '&' : '?') + 'r=' +
        Date.now() + Math.random().toString(36).slice(2, 7)
      : src;
    return true;
  }

  function pump(n) {
    var started = 0;
    // 先挂排队的（原地址，能命中缓存），再挂待重试的（破缓存）
    for (var pass = 0; pass < 2 && started < n; pass++) {
      for (var k = 0; k < imgs.length && started < n; k++) {
        var s = st(imgs[k]);
        if (pass === 0 ? s !== 'idle' : s !== 'bad') continue;
        if (pass === 1 && tries(imgs[k]) >= MAXTRY) continue;
        if (start(imgs[k], pass === 1)) started++;
      }
    }
    return started;
  }

  function expire(ms) {
    var now = Date.now(), n = 0;
    for (var k = 0; k < imgs.length; k++) {
      if (st(imgs[k]) !== 'loading') continue;
      var t = Number(imgs[k].getAttribute('data-t') || 0);
      if (t && now - t > ms) { imgs[k].setAttribute('data-state', 'bad'); n++; }
    }
    return n;
  }

  window.__whole = {
    hold: false,
    // 只读统计（收尾用），不挂新图
    stats: function () {
      var s = stats();
      paint(s);
      s.expired = 0;
      s.started = 0;
      return s;
    },
    // 一次调用做完「标超时 → 补满 → 统计」，避免 0.4 秒一轮三次往返
    tick: function (ms, batch) {
      if (this.hold) { var h = stats(); paint(h); h.expired = 0; h.started = 0; return h; }
      var expired = expire(ms);
      var before = stats();
      var started = 0;
      if (before.pending < batch && (before.idle || before.failed)) {
        started = pump(batch - before.pending);
      }
      var s = stats();
      paint(s);
      s.expired = expired;
      s.started = started;
      return s;
    }
  };
  paint(stats());
  // 兜底自走：程序退出后 Python 不再 tick，页面自己慢慢补完剩下的。
  // 后台标签页会被 Chrome 节流（一分钟才跑一次），所以只当兜底；
  // 任务运行期间由 Python 每 0.4 秒 tick 一次，快得多。
  setInterval(function () {
    if (!window.__whole.hold) window.__whole.tick(__MS__, __BATCH__);
  }, 5000);
})();"""

# 供 Python 驱动的入口：一次 evaluate 完成一轮调度 + 统计
WHOLE_TICK_JS = """([ms, batch]) => {
  const q = window.__whole;
  return q ? q.tick(ms, batch) : null;
}"""


def _images_document(urls, note: str, label: str = "") -> str:
    """按顺序把地址排成同一页：只有 <img>，没有站点 CSS/JS，也不用落地文件。

    刻意**不写 src**：地址留在 data-src 里，由 WHOLE_QUEUE_JS 按批灌进去。
    一次挂 81 张会被站点掐连接，这是这一版最主要的变化。
    """
    imgs = "".join(
        f'<img data-src="{html_lib.escape(u, quote=True)}" data-state="idle" alt="">'
        for u in urls
    )
    queue_js = (
        WHOLE_QUEUE_JS
        .replace("__ROUNDS__", str(WHOLE_QUEUE_ROUNDS))
        .replace("__MS__", str(int(WHOLE_IMAGE_TIMEOUT * 1000)))
        .replace("__BATCH__", str(WHOLE_QUEUE_BATCH))
    )
    return _merged_document(imgs, note, queue_js, label)


# --------------------------------------------------------------------------- #
# 旧路径：逐页抓正文
# --------------------------------------------------------------------------- #
IMG_TAG_RE = re.compile(r"<img\b[^>]*>", re.IGNORECASE)
SCRIPT_RE = re.compile(r"<script\b[^>]*>.*?</script>", re.IGNORECASE | re.DOTALL)
PLACEHOLDER_IMG_RE = re.compile(
    r"""src\s*=\s*["']?[^"'\s>]*?(?:grey|gray|placeholder|loading|blank|spacer|pixel)[^"'\s>]*\.(?:gif|png)""",
    re.IGNORECASE,
)
# 图片上写死的尺寸/样式必须去掉：站点给了固定 height（或 overflow:hidden 的包裹层）时，
# 合并页里图片只会露出一截，还会因为 width 被锁死而偏到一边。
IMG_SIZE_ATTR_RE = re.compile(
    r"""\s(?:width|height|style)\s*=\s*(?:"[^"]*"|'[^']*'|[^\s>]+)""",
    re.IGNORECASE,
)


def _strip_junk(html: str) -> tuple[str, int]:
    """去掉脚本、占位图，以及图片上写死的宽高/内联样式。返回 (干净 HTML, 丢掉的占位图数量)。"""
    html = SCRIPT_RE.sub("", html)
    dropped = 0

    def _sub(match: re.Match) -> str:
        nonlocal dropped
        tag = match.group(0)
        if PLACEHOLDER_IMG_RE.search(tag):
            dropped += 1
            return ""
        return IMG_SIZE_ATTR_RE.sub("", tag)

    return IMG_TAG_RE.sub(_sub, html), dropped


def _grab_content(page):
    """取出正文容器的 innerHTML，返回 (html, 选择器, 丢掉的占位图数量)。"""
    try:
        result = page.evaluate(
            """(sels) => {
                 for (const s of sels) {
                   const el = document.querySelector(s);
                   if (!el) continue;
                   const text = (el.innerText || '').trim().length;
                   const imgs = el.querySelectorAll('img').length;
                   if (text > 10 || imgs > 0) return {html: el.innerHTML, sel: s};
                 }
                 return {html: '', sel: ''};
               }""",
            CONTENT_SELECTORS,
        )
    except Exception:
        return "", "", 0
    if not isinstance(result, dict):
        return "", "", 0
    raw = result.get("html") or ""
    clean, dropped = _strip_junk(raw)
    return clean, result.get("sel") or "", dropped


def _wait_real_images(page, ctl: Controller, budget: float, log=None, page_no: int = 0) -> None:
    """等正文里的图片换成真实地址（针对先用 1×1 占位图的站点）。

    只盯正文容器，避免被页头 1px 统计图拖住。
    """
    start = time.time()
    deadline = start + max(0.0, budget)
    last = None
    while True:
        if ctl.stopped:
            return
        try:
            last = page.evaluate(
                """(sels) => {
                     let root = null;
                     for (const s of sels) { const el = document.querySelector(s); if (el) { root = el; break; } }
                     if (!root) root = document.body;
                     if (!root) return {n: 0, bad: 0};
                     const im = Array.from(root.querySelectorAll('img'));
                     return {n: im.length,
                             bad: im.filter(i => !i.complete || i.naturalWidth <= 1).length};
                   }""",
                CONTENT_SELECTORS,
            )
        except Exception:
            return
        if not isinstance(last, dict):
            return
        if not last.get("n") or not last.get("bad"):
            break
        if time.time() >= deadline:
            break
        if not ctl.sleep(0.25):
            return

    if not log or not isinstance(last, dict) or not last.get("n"):
        return
    elapsed = time.time() - start
    if last.get("bad"):
        log(f"第 {page_no} 页还有 {last['bad']}/{last['n']} 张图没换成真实地址（等了 {elapsed:.0f}s）")
    elif elapsed >= 2:
        log(f"第 {page_no} 页 {last['n']} 张图已就位（等 {elapsed:.0f}s）")


# --------------------------------------------------------------------------- #
# 图片等待 / 重试 / 清理
# --------------------------------------------------------------------------- #
# 一次同时挂几十张图，站点会直接掐掉一批 HTTP/2 连接（实测 104 张同挂：
# 28 张 200、76 张 net::ERR_HTTP2_PROTOCOL_ERROR）。同一批地址改成每批 12 张、
# 批内并发、批间串行之后，76/76 全部补回（约 1.4 秒/张）；批小到 6 张也能补回，
# 但要多花 30% 时间。所以补图必须分批，而不是简单重挂。
REPAIR_BATCH = 12
REPAIR_IMAGE_TIMEOUT = 15.0     # 单张兜底：超过就认为这张本轮补不回来

REPAIR_BATCH_JS = """(args) => {
  const [idxs, bust, timeout] = args;
  const imgs = document.querySelectorAll('#merged-auto img');
  const waitOne = (img, k) => new Promise(res => {
    let settled = false;
    const finish = () => { if (!settled) { settled = true; res(); } };
    const timer = setTimeout(finish, timeout);
    img.addEventListener('load', () => { clearTimeout(timer); finish(); }, {once: true});
    img.addEventListener('error', () => { clearTimeout(timer); finish(); }, {once: true});
    const orig = img.dataset.src || img.src;
    if (!orig) { clearTimeout(timer); finish(); return; }
    img.removeAttribute('src');     // 先清空，确保同一个地址也会重新发起请求
    img.src = bust
      ? orig.split('#')[0] + (orig.includes('?') ? '&' : '?') + 'r=' + Date.now() + '-' + k
      : orig;
    if (img.complete && img.naturalWidth > 1) { clearTimeout(timer); finish(); }  // 命中缓存
  });
  return Promise.all(idxs.map(i => (imgs[i] ? waitOne(imgs[i], i) : null)))
           .then(() => idxs.length);
}"""


def _failed_indexes(page, limit: int) -> list[int]:
    """按 DOM 顺序取前 limit 张仍失败的图（complete 但宽高≤1），用于分批补图。"""
    try:
        got = page.evaluate(
            """(n) => { const out = [];
                 document.querySelectorAll('#merged-auto img').forEach((img, k) => {
                   if (out.length < n && img.complete && img.naturalWidth <= 1) out.push(k);
                 });
                 return out; }""",
            max(1, int(limit)),
        )
    except Exception:
        return []
    if not isinstance(got, (list, tuple)):
        return []
    return [int(v) for v in got]


def _failed_pending(page) -> tuple[int, int]:
    """(已明确失败, 还在下载)。

    必须分开看：补图脚本超时放行后，图既没 load 也没 error，仍是 pending。
    只数 failed 会把「还在传」当成「已补齐」——上一版就是这么误报的。
    """
    stats = _image_stats(page)
    if not stats:
        return 0, 0
    return stats[2], stats[1]


def _failed_count(page) -> int:
    return _failed_pending(page)[0]


def _retry_failed_images(page, ctl: Controller, log, rounds: int = 2,
                         budget: float = 240.0) -> int:
    """分批把没取到的图重挂一遍，返回补完后仍然失败的张数。

    为什么必须分批：一次挂几十张时站点会掐连接（实测 104 张同挂 →
    76 张 net::ERR_HTTP2_PROTOCOL_ERROR，看起来像“图片坏了”，其实是并发被限）。
    每批 REPAIR_BATCH 张、批内并发、批间串行之后，同一批地址 76/76 全补回。

    第 1 轮用**原地址**重挂：站点图带 `cache-control: max-age=31536000`，
    原地址能命中 HTTP 缓存，不必再让慢站重新出图。
    第 2 轮才加 `?r=` 破缓存——它会让每张都重新下载，非必要不用。

    注意：这个函数只负责「明确失败」的图。整组图片路径已经改用页面内滑动
    窗口队列（WHOLE_QUEUE_JS），不再需要它；逐页合并的旧路径还会用到。
    """
    deadline = time.time() + max(0.0, budget)
    for attempt in range(1, max(1, rounds) + 1):
        if ctl.stopped:
            break
        left, pending = _failed_pending(page)
        if not left:
            return 0
        bust = attempt > 1
        how = "原地址（走缓存）" if attempt == 1 else "加时间戳（破缓存）"
        tail = f"，另有 {pending} 张仍在下载" if pending else ""
        log(f"有 {left} 张图没取到（站点掐了 HTTP/2 连接）{tail}，"
            f"用{how}分批补第 {attempt} 轮，每批 {REPAIR_BATCH} 张…")
        stuck = 0
        while not ctl.stopped and time.time() < deadline:
            before = _failed_count(page)
            idxs = _failed_indexes(page, REPAIR_BATCH)
            if not idxs:
                break
            try:
                page.evaluate(REPAIR_BATCH_JS, [idxs, bust, int(REPAIR_IMAGE_TIMEOUT * 1000)])
            except Exception:
                break
            remain = _failed_count(page)
            if remain >= before:
                stuck += 1          # 整批一张都没回来：再挂同一批也没意义，换下一轮
                if stuck >= 2:
                    break
            else:
                stuck = 0
            if remain:
                log(f"补图 {left - remain}/{left}（还剩 {remain} 张）")
        remain, pending = _failed_pending(page)
        if not remain and not pending:
            log(f"补图完成：{left} 张全部补齐")
            return 0
        if not remain:
            # 失败清零但还有在传的：不算补完，交给调用方继续等
            log(f"补图发起完成：{left} 张已重挂，其中 {pending} 张还在下载")
            return 0
        if ctl.stopped or time.time() >= deadline:
            break
    return _failed_count(page)


def _wait_budget(total: int, per_image: float = 6.0,
                 floor: float = 60.0, cap: float = 900.0) -> float:
    """按张数估算等图预算：站点出图慢时（实测 3~10 秒/张）固定预算必然不够。

    per_image 取 6 秒是实测偏上界。实测吞吐约 0.3~0.35 张/秒（12 张并发、
    站点侧限速，跟并发数无关）：81 张约 267 秒、155 张约 441 秒。
    所以要按张数放大，不能写死；155 张给到 600 秒才刚够，cap 放到 900 秒
    是给 200~300 张的图集留余量。张数少时不低于 floor（60 秒）。
    """
    return max(float(floor), min(float(cap), max(0, int(total)) * per_image))


def _prune_broken_images(page) -> int:
    """删掉合并页里确实加载失败的图，否则黑底上只剩几个 1px 小点，看着像“一条虚线”。

    整组页的图带 data-state / data-try：只删「bad 且已经试满轮数」的，
    idle（排队）/ loading（在传）/ 还能重试的一张都不能动。
    旧路径的图没有这些属性，退回「已结束加载但宽高≤1」的判定。
    """
    script = """() => { let n = 0;
         document.querySelectorAll('#merged-auto img').forEach(i => {
           const st = i.getAttribute('data-state');
           const tr = Number(i.getAttribute('data-try') || 0);
           const dead = st ? (st === 'bad' && tr >= MAXTRY)
                           : (i.complete && i.naturalWidth <= 1);
           if (dead) { i.remove(); n++; }
         });
         return n; }"""
    try:
        return int(
            page.evaluate(script.replace("MAXTRY", str(WHOLE_QUEUE_ROUNDS))) or 0
        )
    except Exception:
        return 0


# --------------------------------------------------------------------------- #
# 快路径：整组地址直接排一页
# --------------------------------------------------------------------------- #
def _whole_stats(page):
    """读页面里队列的统计（不改状态、不挂新图），拿不到返回 None。

    返回 dict：total / loaded / pending / failed（还可重试）/ dead（试满放弃）/ idle。
    """
    try:
        data = page.evaluate(
            "() => { const q = window.__whole; return q ? q.stats() : null; }"
        )
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _hold_whole(page) -> None:
    """暂停队列：不再挂新图（在途的让它传完）。用户点“停止”时用。"""
    try:
        page.evaluate("() => { if (window.__whole) window.__whole.hold = true; }")
    except Exception:
        pass


def _wait_whole(page, ctl: Controller, log, budget: float):
    """驱动页面队列把整组图下完，最多 budget 秒。返回最后一次进度 dict 或 None。

    **节奏由 Python 控制**：每 0.4 秒调一次 `tick(超时毫秒, 批量)`，一次调用里
    做完「把在传太久的标 bad → 补满在途 → 统计」。页面里没有 setTimeout，
    所以后台标签页被 Chrome 节流也不会卡住（evaluate 走 CDP，不排队）。
    """
    started = time.time()
    deadline = started + max(0.0, budget)
    timeout_ms = int(WHOLE_IMAGE_TIMEOUT * 1000)
    last_log = 0.0
    last_sig = None
    stall = 0.0
    info = None
    while time.time() < deadline:
        if ctl.stopped:
            _hold_whole(page)
            break
        try:
            info = page.evaluate(WHOLE_TICK_JS, [timeout_ms, WHOLE_QUEUE_BATCH])
        except Exception:
            return None
        if not isinstance(info, dict):
            return None

        loaded = int(info.get("loaded") or 0)
        pending = int(info.get("pending") or 0)
        failed = int(info.get("failed") or 0)
        dead = int(info.get("dead") or 0)
        idle = int(info.get("idle") or 0)
        total = int(info.get("total") or 0)
        # 全部到终态（下好了，或三次都失败）就收工，不必等满预算
        if total and loaded + dead >= total:
            break

        now = time.time()
        if log and now - last_log >= 15:
            last_log = now
            bits = [f"已下 {loaded}/{total}"]
            if pending:
                bits.append(f"在传 {pending}")
            if idle:
                bits.append(f"排队 {idle}")
            if failed:
                bits.append(f"待重试 {failed}")
            if dead:
                bits.append(f"放弃 {dead}")
            expired = int(info.get("expired") or 0)
            log(f"整组 {total} 张 · {' · '.join(bits)}"
                f"（已等 {int(now - started)} 秒，最多 {int(budget)} 秒）")
            if expired:
                log(f"有 {expired} 张卡了超过 {int(WHOLE_IMAGE_TIMEOUT)} 秒，已重新挂")

        sig = (loaded, pending, failed, dead, idle)
        if sig == last_sig:
            stall += 0.4
            # 每 45 秒一定会有一批 expire，所以长时间没变化只能是站点彻底不响应
            if stall >= 180.0:
                log("连续 3 分钟没有任何进展，站点已不响应，先收工（窗口里仍会继续尝试）")
                break
        else:
            stall = 0.0
            last_sig = sig
        if not ctl.sleep(0.4):
            break
    return info


def _set_other_queues(page, hold: bool, log=None) -> int:
    """暂停 / 恢复其它标签页里还在跑的整组下载队列。

    两个队列同时跑就是 24 个并发，站点会限速到两边都下不完（实测 155 张那次
    20 秒只下 3 张）。所以新任务开始时先让旧的歇着，跑完再放它自己继续。
    """
    try:
        pages = [p for p in page.context.pages if p is not page]
    except Exception:
        return 0
    n = 0
    for p in pages:
        try:
            hit = p.evaluate(
                "(h) => { const q = window.__whole; if (!q) return false; q.hold = h; return true; }",
                hold,
            )
        except Exception:
            continue
        if hit:
            n += 1
    if log and hold and n:
        log(f"另外 {n} 个标签页里还有没下完的图，先暂停（避免两边抢站点并发），等这页跑完再放它继续")
    return n


def _render_image_list(page, urls, source: str, ctl: Controller, log, label: str = "") -> bool:
    """把整组地址渲染成一页（合并完成即止，不自动滚动）。渲染成功返回 True。"""
    total = len(urls)
    log(f"第 1 页就带着整组图片地址：{total} 张（来源 {source}），不必逐页翻，直接排成一页")
    try:
        page.set_content(
            _images_document(urls, f"整组 {total} 张 · 正在加载…", label),
            wait_until="domcontentloaded",
        )
    except Exception as exc:
        detail = str(exc).splitlines()[0] if str(exc) else exc.__class__.__name__
        log(f"渲染整组图片页失败：{detail}（回退到逐页合并）")
        return False

    _set_other_queues(page, True, log)

    budget = _wait_budget(total)
    log(f"正在等图片加载（同一浏览器会话内直接引用地址，不下载到本地）："
        f"始终只挂 {WHOLE_QUEUE_BATCH} 张、下完一张补一张，避免一次挂 {total} 张被站点掐连接；"
        f"单张超过 {int(WHOLE_IMAGE_TIMEOUT)} 秒没回来就重新挂，最多挂 {WHOLE_QUEUE_ROUNDS} 次；"
        f"最多等 {int(budget)} 秒")

    info = _wait_whole(page, ctl, log, budget)
    if info is None and not ctl.stopped:
        # 队列没跑起来（脚本被拦或执行异常）：退回逐张等待 + 分批补图
        log("页面内下载队列没起来，退回逐张等待")
        _wait_images(page, ctl, budget, min_width=1, label=f"整组 {total} 张 · ",
                     steady=20.0, log=log)
        if (_image_stats(page) or (0, 0, 0, 0))[2] and not ctl.stopped:
            _retry_failed_images(page, ctl, log, rounds=2,
                                 budget=max(120.0, min(300.0, budget)))
        info = _whole_stats(page)
        if info is None:
            stats = _image_stats(page) or (0, 0, 0, total)
            info = {"loaded": stats[0], "pending": stats[1], "failed": stats[2],
                    "dead": 0, "idle": 0, "total": stats[3]}
    elif info is None:
        # 一开跑就被停止：别再去等满预算
        stats = _image_stats(page) or (0, 0, 0, total)
        info = {"loaded": stats[0], "pending": stats[1], "failed": stats[2], "dead": 0,
                "idle": max(0, stats[3] - stats[0] - stats[1] - stats[2]),
                "total": stats[3]}

    loaded = int(info.get("loaded") or 0)
    pending = int(info.get("pending") or 0)
    failed = int(info.get("failed") or 0)
    dead = int(info.get("dead") or 0)
    idle = int(info.get("idle") or 0)
    total = int(info.get("total") or total)
    settled = bool(total) and loaded + dead >= total

    try:
        height = int(page.evaluate("() => document.documentElement.scrollHeight") or 0)
    except Exception:
        height = 0
    view = _window_metrics(page)

    size_note = f"，可视区域 {view[0]}×{view[1]}" if view else ""
    log(f"已排成同一页：{loaded}/{total} 张图片下完，页面高度 {height}px{size_note}")
    if not loaded:
        log("一张图都没加载出来：先别关窗口，按 F12 看 Network 里图片的状态码（常见是 403 / 需要登录）")

    todo = pending + idle + failed
    if todo and not ctl.stopped:
        bits = []
        if pending:
            bits.append(f"{pending} 张在传")
        if idle:
            bits.append(f"{idle} 张排队")
        if failed:
            bits.append(f"{failed} 张待重试")
        log(f"合并页已就绪：{loaded}/{total} 张下完（{'，'.join(bits)}）；"
            f"窗口别关，页面会自己隔几秒继续补；未自动滚动")
    elif todo:
        log(f"已按停止中断：{loaded}/{total} 张下完（剩余 {todo} 张没再挂）；未自动滚动")
    elif dead:
        log(f"合并页已就绪：{loaded}/{total} 张下完（{dead} 张试满 "
            f"{WHOLE_QUEUE_ROUNDS} 次仍失败）；未自动滚动")
    else:
        log(f"合并页已就绪：{loaded}/{total} 张全部下完；未自动滚动")

    if settled:
        _set_bar(page, f"整组 {total} 张 · 已下 {loaded}/{total} · 高度 {height}px")

    # 只删「试满轮数仍失败」的图；排队 / 在传 / 还能重试的一张都不能动
    if dead and settled and not ctl.stopped:
        removed = _prune_broken_images(page)
        if removed:
            log(f"{removed} 张试满 {WHOLE_QUEUE_ROUNDS} 次仍没取到，已从页面移除（站点持续拒连时才会这样）")

    _set_other_queues(page, False)      # 放其它标签页的队列自己去补
    return True


# --------------------------------------------------------------------------- #
# 入口：合并 / 旧路径
# --------------------------------------------------------------------------- #
def run_merge(page, ctx, cfg: Config, ctl: Controller, log) -> None:
    """把多页正文抓下来拼成同一个页面，停在顶部给用户看（不自动滚动）。"""
    total = max(1, int(cfg.pages))
    parsed = parse_paged_url(cfg.url)
    start = parsed[1] if parsed else 1
    state = {}                     # 第 1 页不判空，之后靠“正文容器是否为空”判断结束
    parts = []
    used_sel = ""
    dropped_total = 0
    # 站点把 grey.gif 占位换成真实地址要好几秒，等待时间随“翻页后等待”放大
    wait_budget = min(30.0, max(8.0, float(cfg.settle) * 6))
    label = _page_label(cfg.url)      # 合并页标题带上这篇的编号，方便按窗口标题认标签页

    for n in range(1, total + 1):
        if ctl.stopped:
            break
        if parsed:
            target = paged_url(cfg.url, start + n - 1)
            log(f"抓取第 {n}/{total} 页：{target}")
            if not _goto(page, target, cfg, ctl, log, state, wait_imgs=False):
                break
        elif n == 1:
            log(f"抓取第 1/{total} 页：{cfg.url}")
            if not _goto(page, cfg.url, cfg, ctl, log, state, wait_imgs=False):
                break
        else:
            log(f"抓取第 {n}/{total} 页：点击下一页")
            page = _click_next(ctx, page, cfg, ctl, log)
            if page is None:
                break
            if not ctl.sleep(max(0.0, float(cfg.settle))):
                break

        # 第 1 页若已带整组图片地址，一次 GET 就够：不用等占位图，也不用翻页
        if n == 1 and cfg.whole_first:
            ctl.sleep(max(0.0, min(3.0, float(cfg.settle))))   # 给站点脚本一点时间铺数据
            notes: list[str] = []
            urls, source = _collect_whole_image_urls(page, notes)
            # 偶发取不到（页面刚好在自刷新 / CDP 上下文被销毁 / 隐藏域还没铺好）时再试两次，
            # 别一试失败就退回逐页抓 21 页（3871 那次就是这么翻了好几分钟）
            for _ in range(2):
                if urls or ctl.stopped:
                    break
                if not ctl.sleep(0.8):
                    break
                notes = []
                urls, source = _collect_whole_image_urls(page, notes)
            if urls and _render_image_list(page, urls, source, ctl, log, label):
                return
            if urls:
                log("整组图片页没渲染成功，回退到逐页合并")
            elif not ctl.stopped:
                detail = "；".join(t for t in notes if t)
                log("第 1 页没找到整组图片地址"
                    + (f"（{detail}）" if detail else "")
                    + "，改为逐页合并")

        # 关键：先等占位图换成真实图片地址，否则抓到的全是 1×1 的 grey.gif
        _wait_real_images(page, ctl, wait_budget, log, n)

        html, sel, dropped = _grab_content(page)
        if len(html.strip()) < 20:
            log(f"第 {n} 页没有抓到正文，结束抓取")
            break
        dropped_total += dropped
        parts.append(html)
        used_sel = sel or used_sel

    if not parts:
        log("没有抓到任何内容，未生成合并页")
        return
    if dropped_total:
        log(f"注意：{dropped_total} 张图仍是 1×1 占位图（站点没来得及换成真实地址），已丢弃")

    body = "".join(parts)
    try:
        page.set_content(
            _merged_document(body, f"已合并 {len(parts)} 页 · 正在加载图片…", label=label),
            wait_until="domcontentloaded",
        )
    except Exception as exc:
        detail = str(exc).splitlines()[0] if str(exc) else exc.__class__.__name__
        log(f"渲染合并页失败：{detail}")
        return

    try:
        pre = int(page.evaluate("() => document.images.length") or 0)
    except Exception:
        pre = 0
    budget = _wait_budget(pre)
    _wait_images(page, ctl, budget, min_width=1, steady=15.0, log=log)
    _retry_failed_images(page, ctl, log, rounds=2, budget=max(120.0, min(300.0, budget)))
    broken = _prune_broken_images(page)
    try:
        count = int(page.evaluate("() => document.images.length") or 0)
        height = int(page.evaluate("() => document.documentElement.scrollHeight") or 0)
    except Exception:
        count, height = 0, 0
    view = _window_metrics(page)

    size_note = f"，可视区域 {view[0]}×{view[1]}" if view else ""
    log(f"已合并 {len(parts)} 页 → 同一页，共 {count} 张图片，页面高度 {height}px{size_note}"
        f"（正文容器 {used_sel or '自动'}）")
    if view and view[2] > view[0] + 1:
        log(f"合并页比窗口宽 {view[2] - view[0]}px，说明原始内容里有超宽元素；图片本身已限制在窗口内")
    if broken:
        log(f"有 {broken} 张图没加载出来，已从合并页移除（可先点停止，把“翻页后等待”调大再跑）")
    if not count:
        log("合并页里一张图都没有：多半是被站点拦了或还没加载出来，先别关窗口，按 F12 看 Network 里的状态码")
    _set_bar(page, f"已合并 {len(parts)} 页 · {count} 张图 · 高度 {height}px")

    if height:
        log(f"合并页已就绪：{len(parts)} 页、{count} 张图、高度 {height}px；未自动滚动，"
            f"可用滚轮手动看，或点“重新滚动”按当前速度看一遍")