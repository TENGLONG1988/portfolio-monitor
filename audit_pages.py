#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""四页拆分闸门：python3 audit_pages.py

检查四页路由的板块隔离、导航高亮、统一外壳、按需计算与数据自洽。
正常审计须 0 failures；随后故障注入，每组必须报红（验证器自身可证伪）。
退出码 0 表示两项都通过。
"""
import copy
import json
import os
import re
import sys

PROJ = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, PROJ)
import server
import permanent_core as p
import ic_core

# 页面 -> (独占板块标记, 数据节点 id, 导航路径)
SPEC = {
    "/":          ("view1",      None,     "/"),
    "/permanent": ("perm-panel", "pfData", "/permanent"),
    "/basis":     ("bs-panel",   "bsData", "/basis"),
    "/dual":      ("dq-panel",   "dqData", "/dual"),
}
PANELS = [x[0] for x in SPEC.values()]
DATA_IDS = [x[1] for x in SPEC.values() if x[1]]


def build():
    r, s, _ = server.compute_once()
    perm = p.compute()
    dual = ic_core.compute(perm)
    pages = {
        "/": server.render_html(r, s, {}, active="/"),
        "/permanent": server._shell("本板块数据截至 " + perm["end"],
                                    p.render_block(perm), p.CSS, active="/permanent"),
        "/basis": server._shell("IC 价差数据截至 " + dual["end"],
                                ic_core.render_basis_block(dual), ic_core.BASIS_CSS,
                                active="/basis"),
        "/dual": server._shell("双擎数据截至 " + dual["end"],
                               ic_core.render_block(dual), ic_core.DUAL_CSS, active="/dual"),
    }
    return pages, dual


def audit(pages, dual):
    F = []

    def bad(tag, msg):
        F.append("[%s] %s" % (tag, msg))

    for path, (own, data_id, nav_path) in SPEC.items():
        h = pages.get(path, "")
        if not h:
            bad("ROUTE", "%s 页面为空" % path)
            continue
        # ROUTE: 只含本页板块，别的板块不得串入
        if own not in h:
            bad("ROUTE", "%s 缺本页板块 %s" % (path, own))
        leaks = [x for x in PANELS if x != own and x in h]
        if leaks:
            bad("ROUTE", "%s 串入其他板块 %s" % (path, leaks))
        # NAV: 有且只有一个高亮，且指向自己
        ons = re.findall(r'<a href="([^"]+)"[^>]*class="on"', h)
        if ons != [nav_path]:
            bad("NAV", "%s 导航高亮 %s != %s" % (path, ons, nav_path))
        # SHELL: 统一外壳（标题锁定 / 主题变量 / 日夜切换按钮）
        if "<title>大龙的基金组合监控</title>" not in h:
            bad("SHELL", "%s 标题不统一" % path)
        if "--bg:" not in h or 'id="themeBtn"' not in h:
            bad("SHELL", "%s 缺主题变量或日夜切换" % path)
        # LAZY: 按需计算——主页不得带任何图表数据包
        if path == "/":
            found = [d for d in DATA_IDS if ('id="' + d + '"') in h]
            if found:
                bad("LAZY", "组合列表页混入图表数据 %s（未做到按需计算）" % found)
        elif data_id and ('id="' + data_id + '"') not in h:
            bad("LAZY", "%s 缺本页数据 %s" % (path, data_id))

    # BASIS: 价差页 JSON 与结果同源，双线长度一致，展期点数一致
    h = pages.get("/basis", "")
    m = re.search(r'<script type="application/json" id="bsData">(.*?)</script>', h, re.S)
    if not m:
        bad("BASIS", "价差页缺 bsData JSON")
    else:
        try:
            payload = json.loads(m.group(1))
        except Exception as e:
            bad("BASIS", "bsData JSON 解析失败 %s" % e)
        else:
            rows = dual["basis"]
            if len(payload["d"]) != len(rows):
                bad("BASIS", "日期数 %d != 事实源 %d" % (len(payload["d"]), len(rows)))
            if len(payload["basis"]) != len(rows) or len(payload["disc"]) != len(rows):
                bad("BASIS", "双线长度与日期数不一致")
            if abs(payload["basis"][-1] - rows[-1]["basis"]) > 0.01:
                bad("BASIS", "基差末点 != 事实源")
            if abs(payload["disc"][-1] - rows[-1]["ann_disc"]) > 0.01:
                bad("BASIS", "年化贴水末点 != 事实源")
            if len(payload["ev"]) != dual["n_rolls"]:
                bad("BASIS", "展期点 %d != 结果 %d" % (len(payload["ev"]), dual["n_rolls"]))
    return F


if __name__ == "__main__":
    pages, dual = build()
    F = audit(pages, dual)
    print("=== 正常审计 ===")
    if F:
        for f in F:
            print("  FAIL", f)
        print("RESULT: FAIL (%d)" % len(F))
    else:
        print("  RESULT: PASS (0 failures)")

    print("=== 故障注入（可证伪） ===")

    def expect(tag, mutated):
        hit = [x for x in audit(mutated, dual) if x.startswith("[%s]" % tag)]
        print("  inject %-6s -> %s" % (tag, "RED (ok)" if hit else "STILL GREEN (BAD)"))
        return bool(hit)

    ok = True
    # 1) 主页串入双擎板块
    x = copy.deepcopy(pages)
    x["/"] = x["/"].replace("</body>", '<section class="dq-panel"></section></body>', 1)
    ok &= expect("ROUTE", x)
    # 2) 导航高亮错位
    x = copy.deepcopy(pages)
    x["/dual"] = x["/dual"].replace('data-page="/dual" class="on"',
                                    'data-page="/dual"', 1)
    ok &= expect("NAV", x)
    # 3) 主页注入 IC 数据包（模拟退回单页）
    x = copy.deepcopy(pages)
    x["/"] = x["/"].replace("</body>", '<script type="application/json" id="dqData">{}</script></body>', 1)
    ok &= expect("LAZY", x)
    # 4) 外壳缺主题按钮
    x = copy.deepcopy(pages)
    x["/basis"] = x["/basis"].replace('id="themeBtn"', 'id="xThemeBtn"', 1)
    ok &= expect("SHELL", x)
    # 5) 价差页末点篡改
    x = copy.deepcopy(pages)
    mm = re.search(r'(<script type="application/json" id="bsData">)(.*?)(</script>)', x["/basis"], re.S)
    pl = json.loads(mm.group(2))
    pl["basis"][-1] += 5
    x["/basis"] = x["/basis"][:mm.start(2)] + json.dumps(pl, ensure_ascii=False,
                  separators=(",", ":")) + x["/basis"][mm.end(2):]
    ok &= expect("BASIS", x)

    print("=== 验证器自证 ===", "PASS" if ok and not F else "FAIL")
    sys.exit(0 if ok and not F else 1)
