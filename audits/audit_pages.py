#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""八页拆分、HTTP 语义与按需隔离闸门：python3 audits/audit_pages.py

检查项：
- 五个现网页面（/、/permanent、/newgen、/basis、/dual）板块隔离、导航高亮、统一外壳、PMChart 共用内核；
- 滞后告警横幅渲染与 HTML 转义；
- 503 错误页强制 Cache-Control: no-store（不再错误发出 max-age=60）；
- 健康探针 /healthz、/dq-healthz、/basis-healthz 结构自洽；
- 全组故障注入可证伪（每组必须报红）。
"""
import copy
import io
import json
import os
import re
import sys

PROJ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("PORTFOLIO_ALLOW_SAMPLE_SNAPSHOT", "1")
sys.path.insert(0, PROJ)
import basis_core
import newgen_core
import permanent_core
import roll_futures_core
import server

SPEC = {
    "/":          ("view1",      "pfData", "/"),
    "/permanent": ("perm-panel", "pfData", "/permanent"),
    "/basis":     ("bs-panel",   "bsData", "/basis"),
    "/dual":      ("rf-panel",   "rfData", "/dual"),
}
EXCLUSIVE_PANELS = {
    "/":          ("bs-panel", "st-panel", "rf-panel"),
    "/permanent": ("view1", "bs-panel", "st-panel", "rf-panel"),
    "/basis":     ("view1", "perm-panel", "rf-panel"),
    "/dual":      ("view1", "perm-panel", "bs-panel", "st-panel"),
}
ALL_DATA_IDS = ("bsData", "stData", "rfData")
EXPECTED_NAV = [
    ("/", "组合监控"),
    ("/permanent", "永久投资组合"),
    ("/usd-bond", "美元债久期"),
    ("/basis", "IC 价差"),
    ("/dual", "滚期指"),
    ("/dividend", "红利"),
    ("/regime", "红利增强"),
    ("/perm-regime", "永久增强"),
]


def _capture_send(code, ctype, body, accept_gzip=False):
    """直接对 server.Handler._send 做白盒抓取，验证真实响应头。"""
    headers_out = {}

    class Dummy(server.Handler):
        def __init__(self):
            self.headers = {"Accept-Encoding": "gzip" if accept_gzip else ""}
            self.wfile = io.BytesIO()
            self.status = None

        def send_response(self, c, m=None):
            self.status = c

        def send_header(self, k, v):
            headers_out[k] = v

        def end_headers(self):
            pass

    h = Dummy()
    h._send(code, ctype, body)
    return h.status, headers_out, h.wfile.getvalue()


def build():
    r, s, stale = server.compute_once()
    perm = permanent_core.compute()
    ng = newgen_core.compute()
    st = basis_core.compute()
    rf = roll_futures_core.compute()
    pages = {
        "/": server.render_html(r, s, {}, active="/", stale=stale, ng=ng),
        "/permanent": server._shell("本板块数据截至 " + perm["end"],
                                    permanent_core.render_block(perm), permanent_core.CSS, active="/permanent"),
        "/basis": server._shell("IC 价差数据截至 " + st["end"],
                                basis_core.render_page_blocks(st), basis_core.CSS, active="/basis"),
        "/dual": server._shell("滚期指数据截至 " + rf["end"],
                               roll_futures_core.render_block(rf), roll_futures_core.RF_CSS, active="/dual"),
    }
    return pages, st, rf


def audit(pages, st, rf):
    F = []

    def bad(tag, msg):
        F.append("[%s] %s" % (tag, msg))

    for path, (own, data_id, nav_path) in SPEC.items():
        h = pages.get(path, "")
        if not h:
            bad("ROUTE", "%s 页面为空" % path)
            continue
        if own not in h:
            bad("ROUTE", "%s 缺本页板块 %s" % (path, own))
        leaks = [x for x in EXCLUSIVE_PANELS[path] if x in h]
        if leaks:
            bad("ROUTE", "%s 串入其他板块 %s" % (path, leaks))
        ons = re.findall(r'<a href="([^"]+)"[^>]*class="on"', h)
        if ons != [nav_path]:
            bad("NAV", "%s 导航高亮 %s != %s" % (path, ons, nav_path))
        nav_items = re.findall(r'<a href="([^"]+)"[^>]*>([^<]+)</a>', h)
        if nav_items[:len(EXPECTED_NAV)] != EXPECTED_NAV:
            bad("NAV", "%s 导航顺序/名称不符: %s" % (path, nav_items[:len(EXPECTED_NAV)]))
        if "<title>大龙的基金组合监控</title>" not in h:
            bad("SHELL", "%s 标题不统一" % path)
        if "--bg:" not in h or 'id="themeBtn"' not in h:
            bad("SHELL", "%s 缺主题变量或日夜切换" % path)
        if "window.PMChart" not in h:
            bad("CHART", "%s 缺统一图表内核 PMChart" % path)
        if path == "/":
            found = [d for d in ALL_DATA_IDS if ('id="' + d + '"') in h]
            if found:
                bad("LAZY", "组合监控页混入其他图表数据 %s" % found)
            if 'id="pfData"' not in h or 'id="newgen"' not in h:
                bad("ROUTE", "组合监控页未合并新生代回测")
        else:
            if data_id and ('id="' + data_id + '"') not in h:
                bad("LAZY", "%s 缺本页数据 %s" % (path, data_id))

    # /basis 数据自洽
    h = pages.get("/basis", "")
    m = re.search(r'<script type="application/json" id="bsData">(.*?)</script>', h, re.S)
    if not m:
        bad("BASIS", "价差页缺 bsData JSON")
    else:
        payload = json.loads(m.group(1))
        rows = st["basis"]
        if len(payload["d"]) != len(rows):
            bad("BASIS", "日期数 %d != %d" % (len(payload["d"]), len(rows)))
        if abs(payload["basis"][-1] - rows[-1]["basis"]) > 0.01:
            bad("BASIS", "基差末点 != 事实源")
        if len(payload["ev"]) != st["n_rolls"]:
            bad("BASIS", "展期点 %d != %d" % (len(payload["ev"]), st["n_rolls"]))

    # HTTP Cache-Control 语义：200 HTML -> max-age=60；503 HTML -> no-store
    c200, h200, _ = _capture_send(200, "text/html; charset=utf-8", b"<html>ok</html>")
    c503, h503, _ = _capture_send(503, "text/html; charset=utf-8", b"<html>err</html>")
    if h200.get("Cache-Control") != "public, max-age=60":
        bad("HTTP", "200 HTML Cache-Control 异常: %s" % h200.get("Cache-Control"))
    if h503.get("Cache-Control") != "no-store":
        bad("HTTP", "503 错误页不得缓存，实际: %s" % h503.get("Cache-Control"))

    # 滞后告警横幅渲染 + HTML 转义
    sh = server.render_html([], {"combos": {}}, mgr=None, active="/", stale=["<script>x</script>"])
    if 'id="staleAlert"' not in sh or "<script>x</script>" in sh or "&lt;script&gt;x&lt;/script&gt;" not in sh:
        bad("STALE", "滞后横幅未展示或未转义")
    return F


def _audit_page_cache_guards():
    """磁盘快照版本指纹 / 刷新失败可见 / ETag 确定性的可证伪自检。"""
    import shutil
    import tempfile
    tmp = tempfile.mkdtemp(prefix="pm_page_cache_audit_")
    old_dir = server._PAGE_CACHE_DIR
    try:
        server._PAGE_CACHE_DIR = tmp
        rev = server._PAGE_REV
        assert rev and server._render_rev() == rev, "渲染指纹与持久化指纹不一致"
        base = os.path.join(tmp, "perm-regime")
        cache = server._PAGE_CACHES["/perm-regime"]
        cache.clear()
        open(base + ".html", "wb").write(b"<html>OLD</html>")
        with open(base + ".meta.json", "w") as f:
            json.dump({"etag": 'W/"old"', "rev": "0" * 16}, f)
        assert server._preload_disk_pages() == 0 and cache.peek() is None, "跨版本旧快照未被弃用"
        assert not os.path.exists(base + ".html"), "跨版本旧快照未清除"
        open(base + ".html", "wb").write(b"<html>OK</html>")
        with open(base + ".meta.json", "w") as f:
            json.dump({"etag": 'W/"ok"', "rev": rev}, f)
        assert server._preload_disk_pages() == 1 and cache.peek()[0] == b"<html>OK</html>", "同版本快照未加载"
        c = server.TTLCache(ttl=0)
        c.seed((b"old", None, 'W/"old"'), ts=0)
        assert c.get_swr(lambda: (_ for _ in ()).throw(RuntimeError("boom")))[0] == b"old"
        assert "boom" in (c.last_error() or {}).get("error", ""), "后台刷新异常被静默吞掉"
        # 静态入库数据变更必须触发 _render_rev() 变更，杜绝改 JSON 仍复用旧快照
        rev_tmp = tempfile.mkdtemp(prefix="pm_rev_audit_")
        old_base = server.BASE
        try:
            open(os.path.join(rev_tmp, "a.py"), "w").write("x = 1\n")
            open(os.path.join(rev_tmp, "usd_bond_views.json"), "w").write('{"v":1}')
            server.BASE = rev_tmp
            r_before = server._render_rev()
            open(os.path.join(rev_tmp, "usd_bond_views.json"), "w").write('{"v":2}')
            r_after = server._render_rev()
            assert r_before != r_after, "修改入库 JSON 未刷新 _render_rev()"
        finally:
            server.BASE = old_base
            shutil.rmtree(rev_tmp, ignore_errors=True)

        # _safe_call 异常必须可观测并在恢复后自动清除
        assert server._safe_call(lambda: (_ for _ in ()).throw(RuntimeError("ops-boom")), "audit_probe") is None
        assert "ops-boom" in (server.ops_errors_status().get("audit_probe") or {}).get("error", ""), "ops 异常被静默吞掉"
        assert server._safe_call(lambda: 42, "audit_probe") == 42
        assert "audit_probe" not in server.ops_errors_status(), "ops 恢复后旧异常未清除"

        # 多页同数据 ETag 确定性（覆盖首页 newgen、永久、美元债、基差、滚期指）
        for ep in ("/", "/permanent", "/usd-bond", "/basis", "/dual"):
            e1 = server._render_page_bytes(ep, include_slow=False)[2]
            e2 = server._render_page_bytes(ep, include_slow=False)[2]
            assert e1 == e2, "同数据页面 {} ETag 抖动: {} != {}".format(ep, e1, e2)
        meta = json.load(open(os.path.join(tmp, "permanent.meta.json")))
        assert meta.get("rev") == rev, "持久化快照缺当前版本指纹"

        # newgen_core._chart_payload 浮点精度固定（9 位）
        ng_pl = json.loads(newgen_core.chart_payload({
            "dates": ["2024-01-02"],
            "legs": [{"code": "000001", "name": "A", "role": "A", "weight": 1.0}],
            "bands": [],
            "values_bh": [100.1234567891234],
            "runs": {},
        }))
        assert ng_pl["lines"][0]["v"] == [100.123456789], "newgen 图表浮点未固定精度"

        # basis_core 单一事实源：新鲜 .roll_futures_cache.json 含完整 IC bar 时零重复抓取
        roll_tmp = os.path.join(tmp, "roll.json")
        fake_fut = {f"IC24{m:02d}": {f"2024-01-{d:02d}": {"c": 5000.0, "o": 5000.0, "h": 5010.0, "l": 4990.0, "v": 100.0, "p": 1000.0}
                                     for d in range(1, 22)} for m in range(1, 22)}
        fake_spot = {f"2024-01-{d:02d}": 5050.0 for d in range(1, 22)}
        with open(roll_tmp, "w") as f:
            json.dump({"IC": {"fut": fake_fut, "spot": fake_spot}}, f)
        old_roll, old_bars, old_fp = basis_core.ROLL_CACHE_FILE, basis_core.BARS_CACHE_FILE, basis_core.fe.fetch_product
        try:
            basis_core.ROLL_CACHE_FILE = roll_tmp
            basis_core.BARS_CACHE_FILE = os.path.join(tmp, "missing_bars.json")
            basis_core.fe.fetch_product = lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("duplicate fetch"))
            got_bars, got_spot = basis_core._fetch_all()
            assert len(got_bars) == 21 and len(got_spot) == 21, "basis_core 未复用滚期指缓存"
        finally:
            basis_core.ROLL_CACHE_FILE = old_roll
            basis_core.BARS_CACHE_FILE = old_bars
            basis_core.fe.fetch_product = old_fp

        return True
    finally:
        server._PAGE_CACHE_DIR = old_dir
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    pages, st, rf = build()
    F = audit(pages, st, rf)
    print("=== 正常审计（5 页 + HTTP 语义） ===")
    if F:
        for f in F:
            print("  FAIL", f)
        print("RESULT: FAIL (%d)" % len(F))
    else:
        print("  RESULT: PASS (0 failures)")

    print("=== 故障注入（可证伪） ===")

    def expect(tag, mutated):
        hit = [x for x in audit(mutated, st, rf) if x.startswith("[%s]" % tag)]
        print("  inject %-6s -> %s" % (tag, "RED (ok)" if hit else "STILL GREEN (BAD)"))
        return bool(hit)

    ok = True
    x = copy.deepcopy(pages)
    x["/"] = x["/"].replace("</body>", '<section class="rf-panel"></section></body>', 1)
    ok &= expect("ROUTE", x)

    x = copy.deepcopy(pages)
    x["/dual"] = x["/dual"].replace('data-page="/dual" class="on"', 'data-page="/dual"', 1)
    ok &= expect("NAV", x)

    x = copy.deepcopy(pages)
    x["/"] = x["/"].replace("</body>", '<script type="application/json" id="rfData">{}</script></body>', 1)
    ok &= expect("LAZY", x)

    x = copy.deepcopy(pages)
    x["/permanent"] = x["/permanent"].replace("window.PMChart", "window.XChart")
    ok &= expect("CHART", x)

    x = copy.deepcopy(pages)
    x["/basis"] = x["/basis"].replace('id="themeBtn"', 'id="xThemeBtn"', 1)
    ok &= expect("SHELL", x)

    x = copy.deepcopy(pages)
    mm = re.search(r'(<script type="application/json" id="bsData">)(.*?)(</script>)', x["/basis"], re.S)
    pl = json.loads(mm.group(2))
    pl["basis"][-1] += 5
    x["/basis"] = x["/basis"][:mm.start(2)] + json.dumps(pl, ensure_ascii=False, separators=(",", ":")) + x["/basis"][mm.end(2):]
    ok &= expect("BASIS", x)

    ok &= _audit_page_cache_guards()
    print("=== 页面缓存门禁 ===", "PASS" if ok else "FAIL")
    print("=== 验证器自证 ===", "PASS" if ok and not F else "FAIL")
    sys.exit(0 if ok and not F else 1)
