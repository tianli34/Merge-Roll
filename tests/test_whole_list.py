# -*- coding: utf-8 -*-
"""整组图片（一页取全）相关纯逻辑测试，不需要网络/浏览器。

运行：.venv\\Scripts\\python.exe tests\\test_whole_list.py
"""

import base64
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import browser_core
import merge

BASE = "https://www.nnao.cc/Articles/Content/3738.html"
PATHS = [
    "/LoadImage.ashx/aaa111.jpg",
    "/LoadImage.ashx/bbb222.jpg",
    "/LoadImage.ashx/ccc333.jpg",
    "/LoadImage.ashx/ddd444.jpg",
    "/LoadImage.ashx/eee555.jpg",
]


def b64(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


def test_b64_pipe_list():
    raw = "|".join(b64(p) for p in PATHS)
    assert merge._parse_img_list(raw) == PATHS, merge._parse_img_list(raw)
    print("ok  base64 竖线列表")


def test_json_array():
    raw = 'var imgs = ["/a/1.jpg", "/a/2.png", "https://cdn.x.com/3.webp"];'
    got = merge._parse_img_list(raw)
    assert got == ["/a/1.jpg", "/a/2.png", "https://cdn.x.com/3.webp"], got
    print("ok  脚本里的图片数组")


def test_line_list():
    raw = "\n".join(PATHS)
    assert merge._parse_img_list(raw) == PATHS
    print("ok  逐行列表")


def test_b64_pipe_list_tolerates_damage():
    """隐藏域里的 base64 可能被折行，也可能有一段坏的——不能因此把整组地址全丢掉。"""
    raw = "|".join(b64(p) for p in PATHS)
    wrapped = "\n".join(raw[i:i + 40] for i in range(0, len(raw), 40))
    assert merge._parse_img_list(wrapped) == PATHS, "折行/夹空白也要能解码"
    chunks = [b64(p) for p in PATHS]
    chunks.insert(2, "!!!not-base64!!!")
    assert merge._parse_img_list("|".join(chunks)) == PATHS, "单段坏数据不该拖垮整组"
    print("ok  base64 竖线列表容忍折行与个别坏段")


def test_not_a_list():
    assert merge._parse_img_list("short") == []
    assert merge._parse_img_list("<html>这是一篇普通文章</html>") == []
    # base64 解出来不是图片（例如 ViewState）不能当成图片地址
    assert merge._parse_img_list("|".join([b64("not an image"), b64("still not")])) == []
    print("ok  非图片数据不会被误判")


def test_normalize():
    urls = ["/x/1.jpg", "/x/1.jpg", "2.jpg", "https://other/3.jpg", "/grey.gif", "/img/blank.png"]
    got = merge._normalize_urls(urls, BASE)
    assert got == [
        "https://www.nnao.cc/x/1.jpg",
        "https://www.nnao.cc/Articles/Content/2.jpg",
        "https://other/3.jpg",
    ], got
    print("ok  补绝对地址 / 去重 / 丢占位图")


def test_document_order():
    doc = merge._images_document(["https://a/1.jpg", "https://a/2.jpg?a=1&b=2"], "note")
    assert doc.index("1.jpg") < doc.index("2.jpg"), "顺序必须保持"
    assert "a=1&amp;b=2" in doc, "地址里的 & 要转义"
    assert doc.count("<img ") == 2
    assert 'data-src="https://a/1.jpg"' in doc, "要留原始地址给队列（走缓存）"
    assert 'data-state="idle"' in doc, "初始必须是排队态，不能一上来就挂 81 个请求"
    assert "<img src=" not in doc, "初始不能带真 src，否则又变成全量并发"
    assert "#merged-auto" in doc and "merged-bar" in doc
    print("ok  同一页按顺序排 <img>，参数被正确转义，初始不挂 src 等队列灌")


def test_document_has_queue():
    doc = merge._images_document(["https://a/1.jpg"], "note")
    assert "window.__whole" in doc, "要带页面内下载队列"
    assert "setInterval" in doc, "要有任务结束后的兜底自走"
    for ph in ("__ROUNDS__", "__MS__", "__BATCH__"):
        assert ph not in doc, f"占位符 {ph} 必须全部替换掉"
    print("ok  合并页带下载队列（Python 驱动 + 页面兜底自走），占位符已替换")


def test_wait_budget():
    assert merge._wait_budget(81) == 486, merge._wait_budget(81)
    assert merge._wait_budget(155) == 900, "155 张实测要 441 秒，600 秒太紧"
    assert merge._wait_budget(4) == 60, "张数少时走 60 秒下限"
    assert merge._wait_budget(1000) == 900, "再长也要封顶"
    print("ok  等图预算按张数放大（81 张 → 486s，155 张封顶 900s），有上下限")


class WaitPage:
    """永远差 1 张下不来：验证 _wait_images 不会超出预算死等。"""

    def __init__(self):
        self.calls = 0

    def evaluate(self, script, arg=None):
        self.calls += 1
        return {"n": 3, "pending": 1, "failed": 0}


class WaitCtl:
    stopped = False

    def sleep(self, seconds):
        time.sleep(min(0.05, seconds))
        return True


def test_wait_images_budget():
    page = WaitPage()
    t0 = time.time()
    browser_core._wait_images(page, WaitCtl(), 1.2, min_width=1, label="测试 ", steady=30.0,
                     log=lambda s: None)
    spent = time.time() - t0
    assert spent < 4, f"超出预算：{spent:.1f}s"
    assert page.calls >= 2, "要按 0.4 秒轮询，而不是一次就放弃"
    print(f"ok  _wait_images 按预算轮询（{page.calls} 次 / {spent:.1f}s），不会死等")


class FakePage:
    def __init__(self, payload):
        self.payload = payload
        self.url = BASE

    def evaluate(self, script, arg=None):
        return self.payload


def test_collect_whole():
    raw = "|".join(b64(p) for p in PATHS)
    page = FakePage({"found": [{"name": "imgData", "raw": raw}], "visible": 4, "longest": ""})
    urls, src = merge._collect_whole_image_urls(page)
    assert len(urls) == 5 and src == "#imgData", (urls, src)
    assert urls[0] == "https://www.nnao.cc/LoadImage.ashx/aaa111.jpg"
    print("ok  第 1 页取出整组地址（5 张 > 本页 4 张）")


def test_collect_rejects_same_page():
    """整组数量不比本页多，说明只是本页那几张，应该照旧逐页合并。"""
    raw = "|".join(b64(p) for p in PATHS[:4])
    page = FakePage({"found": [{"name": "imgData", "raw": raw}], "visible": 4, "longest": ""})
    urls, src = merge._collect_whole_image_urls(page)
    assert urls == [] and src == "", (urls, src)
    print("ok  不把“本页 4 张”误判成整组")


def test_collect_script_fallback():
    longest = 'var list = ["/i/1.jpg","/i/2.jpg","/i/3.jpg","/i/4.jpg",' \
              '"/i/5.jpg","/i/6.jpg","/i/7.jpg","/i/8.jpg"];'
    page = FakePage({"found": [], "visible": 2, "longest": longest})
    urls, src = merge._collect_whole_image_urls(page)
    assert len(urls) == 8 and "脚本" in src, (urls, src)
    print("ok  脚本数组兜底（>=8 张且远多于本页）")


def test_collect_handles_garbage():
    class Broken:
        url = BASE

        def evaluate(self, script, arg=None):
            raise RuntimeError("boom")

    assert merge._collect_whole_image_urls(Broken()) == ([], "")
    assert merge._collect_whole_image_urls(FakePage(None)) == ([], "")
    print("ok  拿不到数据时安全返回空")


class WholePage:
    """按顺序吐页面队列进度，用来验证 _wait_whole 的退出条件。"""

    def __init__(self, seq):
        self.seq = list(seq)
        self.calls = 0

    def evaluate(self, script, arg=None):
        self.calls += 1
        return self.seq[min(self.calls - 1, len(self.seq) - 1)]


def test_whole_stats_parse():
    payload = {"total": 6, "loaded": 3, "pending": 1, "failed": 2, "dead": 0, "idle": 0}
    page = WholePage([payload])
    got = merge._whole_stats(page)
    assert got == payload, got
    print("ok  读取页面队列统计（已下/在传/待重试/放弃/排队/总数）")


def test_wait_whole_stops_when_done():
    page = WholePage([
        {"total": 3, "loaded": 1, "pending": 2, "failed": 0, "dead": 0, "idle": 0},
        {"total": 3, "loaded": 2, "pending": 1, "failed": 0, "dead": 0, "idle": 0},
        {"total": 3, "loaded": 3, "pending": 0, "failed": 0, "dead": 0, "idle": 0},
    ])
    logs = []
    t0 = time.time()
    merge._wait_whole(page, WaitCtl(), logs.append, 5.0)
    spent = time.time() - t0
    assert page.calls == 3, f"下完就该退出，不要等满预算（calls={page.calls}）"
    assert spent < 3, spent
    assert any("已下 1/3" in s for s in logs), logs
    print(f"ok  全部下完立刻收工（{page.calls} 次轮询 / {spent:.1f}s）")


def test_wait_whole_stops_when_all_dead():
    """试满 3 次仍是 bad 的算终态：不该再等满预算。"""
    page = WholePage([
        {"total": 5, "loaded": 2, "pending": 0, "failed": 0, "dead": 3, "idle": 0},
    ])
    t0 = time.time()
    merge._wait_whole(page, WaitCtl(), lambda s: None, 30.0)
    assert time.time() - t0 < 2, "全部到终态就收工"
    assert page.calls == 1, page.calls
    print("ok  试满轮数的失败图算终态，不再空等")


def test_wait_whole_without_queue():
    class NoQueue:
        def evaluate(self, script, arg=None):
            return None

    assert merge._wait_whole(NoQueue(), WaitCtl(), lambda s: None, 1.0) is None, \
        "队列没起来要返回 None，让调用方回退"
    print("ok  队列没起来时返回 None（回退逐张等待）")


def test_wait_whole_respects_stop():
    class StoppedCtl:
        stopped = True

        def sleep(self, seconds):
            raise AssertionError("已停止就不该再等")

    page = WholePage([{"total": 81, "loaded": 0, "pending": 12, "failed": 0,
                       "dead": 0, "idle": 69}])
    t0 = time.time()
    merge._wait_whole(page, StoppedCtl(), lambda s: None, 30.0)
    assert time.time() - t0 < 1, "停止后要立刻返回"
    print("ok  点停止后立刻退出等待，不再等满预算")


if __name__ == "__main__":
    for fn in [
        test_b64_pipe_list, test_b64_pipe_list_tolerates_damage, test_json_array,
        test_line_list, test_not_a_list,
        test_normalize, test_document_order, test_document_has_queue,
        test_wait_budget, test_wait_images_budget, test_whole_stats_parse,
        test_wait_whole_stops_when_done, test_wait_whole_stops_when_all_dead,
        test_wait_whole_without_queue, test_wait_whole_respects_stop,
        test_collect_whole, test_collect_rejects_same_page, test_collect_script_fallback,
        test_collect_handles_garbage,
    ]:
        fn()
    print("\n全部通过")
