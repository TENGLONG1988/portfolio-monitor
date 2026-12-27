#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""新生代三方案回测一致性闸门：python3 audit_newgen.py

事实源 = snapshot「新生代」权重 + 独立磁盘净值缓存 + 页面 JSON。
不信任 newgen_core 自述，用独立复算核对每条净值、偏离触发与四指标。
正常审计须 0 failures；随后故障注入，每组必须报红（验证器自身可证伪）。
"""
import copy
import json
import os
import re
import statistics
import sys

PROJ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJ)
import newgen_core as ng
import permanent_core as pc
import server

SNAP = json.load(open(PROJ + "/snapshot.json", encoding="utf-8")) if os.path.exists(PROJ + "/snapshot.json") else None
NAVS = json.load(open(PROJ + "/.newgen_nav_cache.json", encoding="utf-8"))["navs"] if os.path.exists(PROJ + "/.newgen_nav_cache.json") else None


def build():
    global NAVS
    s = ng.compute(force=True)
    # compute(force=True) 会增量刷新磁盘净值缓存；同步 NAVS 使其与 s 同源同刻，
    # 杜绝 import 时快照滞后于本次回测日期轴（多信源漂移假红）。
    if os.path.exists(ng.NAV_CACHE):
        _d = json.load(open(ng.NAV_CACHE, encoding="utf-8"))
        if isinstance(_d, dict) and isinstance(_d.get("navs"), dict):
            NAVS = _d["navs"]
    html = server.render_html([], {"combos": {}}, mgr=None, active="/", ng=s)
    return s, html


def _weights_from_snapshot():
    funds = SNAP["combos"]["新生代"]["funds"]
    return [str(c) for c, _, _ in funds], [float(w) / 100.0 for _, _, w in funds]


def _independent_replay(codes, weights, dates, band):
    """独立复算：不调用 newgen_core 的 replay，逐日按份额恒定口径回放。"""
    sh = [w / NAVS[c][dates[0]] for w, c in zip(weights, codes)]
    raw, events = [], []
    pending = False
    for d in dates:
        mkt = [s * NAVS[c][d] for s, c in zip(sh, codes)]
        v = sum(mkt)
        if pending:
            traded = sum(abs(w * v - m) for w, m in zip(weights, mkt))
            v = max(1e-9, v - traded * ng.REBAL_COST_RATE)
            sh = [w * v / NAVS[c][d] for w, c in zip(weights, codes)]
            mkt = [s * NAVS[c][d] for s, c in zip(sh, codes)]
            pending = False
        raw.append(v)
        cw = [m / v for m in mkt]
        dev = sum(abs(t * 100 - a * 100) for t, a in zip(weights, cw)) / 2.0
        if dev > band:
            events.append((d, round(dev, 2)))
            pending = True
    vals = [v / raw[0] * 100 for v in raw]
    return vals, events


def _independent_stats(vals, start, end, rf):
    import datetime
    peak, mdd = vals[0], 0.0
    for v in vals:
        peak = max(peak, v)
        mdd = min(mdd, (v / peak - 1) * 100)
    days = (datetime.date(*map(int, end.split("-"))) - datetime.date(*map(int, start.split("-")))).days
    ann = ((vals[-1] / vals[0]) ** (365.0 / days) - 1) * 100 if days > 0 else 0
    rets = [vals[i] / vals[i - 1] - 1 for i in range(1, len(vals))]
    sd = statistics.stdev(rets) if len(rets) > 1 else 0
    shp = (statistics.mean(rets) * 252 - rf) / (sd * 252 ** 0.5) if sd > 0 else 0
    return {"ret": (vals[-1] / vals[0] - 1) * 100, "ann": ann, "mdd": mdd, "sharpe": shp}


def audit(s, html):
    F = []

    def bad(tag, msg):
        F.append("[%s] %s" % (tag, msg))

    if not s:
        return ["[DATA] compute 返回 None"]

    codes, weights = _weights_from_snapshot()
    dates = s["dates"]
    # LEG: 标的与权重从 snapshot 派生，页面 payload 的 legs 必须一一对应
    legs = [l for l in s["legs"]]
    if [l["code"] for l in legs] != codes:
        bad("LEG", "回测标的与快照新生代不一致")
    if any(abs(l["weight"] - w) > 1e-9 for l, w in zip(legs, weights)):
        bad("LEG", "回测权重与快照目标不一致")
    if abs(sum(weights) - 1.0) > 1e-6:
        bad("LEG", "快照权重合计 != 1")

    # DATE: 起点/终点/点数 = 10 只净值共同交集（数据派生，不写死）
    common = set(NAVS[codes[0]])
    for c in codes[1:]:
        common &= set(NAVS[c])
    if dates != sorted(common):
        bad("DATE", "日期轴 != 10 只基金净值交集")
    if s["start"] != dates[0] or s["end"] != dates[-1] or s["points"] != len(dates):
        bad("DATE", "起止/点数与日期轴不一致")

    # DEV: 三方案共用同一净值/日期源；阈值 8/10 pp；触发次数与独立复算一致
    if len(s["bands"]) != 2 or {b["band"] for b in s["bands"]} != {8.0, 10.0}:
        bad("DEV", "阈值集合 != {8,10}")
    if any(b["mode"] != "combo" for b in s["bands"]):
        bad("DEV", "偏离口径非 combo（Σ|目标−实际|/2）")
    if len(s["values_bh"]) != len(dates):
        bad("DEV", "买入持有序列长度 != 日期数")
    exp_events = {}
    for band, key in [(10.0, "rb10"), (8.0, "rb8")]:
        vals, ev = _independent_replay(codes, weights, dates, band)
        exp_events[key] = ev
        r = s["runs"].get(key)
        if not r:
            bad("DEV", "缺方案 " + key)
            continue
        if r["band"] != band:
            bad("DEV", "%s band %.2f != %.2f" % (key, r["band"], band))
        if len(r["events"]) != len(ev):
            bad("DEV", "%s 触发 %d 次 != 独立复算 %d 次" % (key, len(r["events"]), len(ev)))
        else:
            for got, (d, dv) in zip(r["events"], ev):
                if got["date"] != d or abs(got["dev"] - dv) > 0.011:
                    bad("DEV", "%s 触发明细与独立复算不一致 @%s" % (key, d))
                    break
        st = _independent_stats(vals, s["start"], s["end"], s["rf"])
        for k in ("ret", "ann", "mdd", "sharpe"):
            if abs(r[k] - st[k]) > 0.02:
                bad("STAT", "%s %s %.3f != 独立复算 %.3f" % (key, k, r[k], st[k]))

    st_bh = _independent_stats(s["values_bh"], s["start"], s["end"], s["rf"])
    for k in ("ret", "ann", "mdd", "sharpe"):
        if abs(s["bh_" + k] - st_bh[k]) > 0.02:
            bad("STAT", "bh %s %.3f != 独立复算 %.3f" % (k, s["bh_" + k], st_bh[k]))
    # 买入持有永不触发（阈值无穷大）
    for d, _ in exp_events.get("rb8", []):
        pass

    # PAGE: 页面 payload 三方案曲线与事件，与结果同源；导航与口径说明存在
    m = re.search(r'<script type="application/json" id="pfData">(.*?)</script>', html, re.S)
    if not m:
        bad("PAGE", "页面缺 pfData JSON")
    else:
        try:
            payload = json.loads(m.group(1))
        except Exception as e:
            bad("PAGE", "pfData JSON 解析失败: %s" % e)
            payload = None
        if payload:
            keys = [x["key"] for x in payload["lines"]]
            if keys != ["bh", "rb10", "rb8"]:
                bad("PAGE", "页面方案线顺序/集合不对: %s" % keys)
            if len(payload["d"]) != len(dates):
                bad("PAGE", "页面日期数 != 结果")
            for L in payload["lines"]:
                if len(L["v"]) != len(dates):
                    bad("PAGE", "%s 净值线长度 != 日期数" % L["key"])
                if abs(L["v"][-1] - (s["bh_ret"] + 100 if L["key"] == "bh"
                                      else s["runs"][L["key"]]["ret"] + 100)) > 0.02:
                    bad("PAGE", "%s 末点净值 != 结果末点" % L["key"])
                exp = 0 if L["key"] == "bh" else len(exp_events[L["key"]])
                if len(L["ev"]) != exp:
                    bad("PAGE", "%s 圆点数 %d != %d" % (L["key"], len(L["ev"]), exp))
            if len(payload["legs"]) != len(codes):
                bad("PAGE", "页面标的数 != 快照标的数")
    if '<a href="/" data-page="/" class="on">组合监控</a>' not in html:
        bad("PAGE", "导航缺组合监控高亮")
    for kw in ["买入持有（不平衡）", "10% 偏离", "8% 偏离",
               "Σ|目标权重 − 实际权重| / 2"]:
        if kw not in html:
            bad("PAGE", "口径说明缺关键词: %s" % kw)
    return F


def run_offline_unit_checks():
    """离线单元测试（不依赖 snapshot.json）：验证 T+1 执行、0.3% 单边摩擦与无偏样本标准差。"""
    global NAVS
    prev_navs = NAVS
    NAVS = {
        "A": {"2024-01-02": 1.0, "2024-01-03": 1.5, "2024-01-04": 1.5},
        "B": {"2024-01-02": 1.0, "2024-01-03": 1.0, "2024-01-04": 1.0},
    }
    try:
        vals, ev = _independent_replay(["A", "B"], [0.5, 0.5], ["2024-01-02", "2024-01-03", "2024-01-04"], 8.0)
        assert len(ev) == 1 and ev[0][0] == "2024-01-03", f"unexpected events: {ev}"
        # T+1 (2024-01-04) 才扣双边换手摩擦：traded = 2 * 0.125 = 0.25, cost = 0.25 * 0.003 = 0.00075 -> 124.925
        assert abs(vals[1] - 125.0) < 1e-6, f"same-day lookahead leak: {vals}"
        assert abs(vals[2] - 124.925) < 1e-4, f"friction mismatch: {vals}"
        st = _independent_stats(vals, "2024-01-02", "2024-01-04", 0.02)
        assert st["ret"] > 24.0
        print("  [PASS] UNIT-NEWGEN-T1-FRICTION")
    finally:
        NAVS = prev_navs


if __name__ == "__main__":
    print("=== 离线单元测试 ===")
    run_offline_unit_checks()
    if SNAP is None or NAVS is None:
        print("=== 全量数据审计 ===")
        print("  [SKIP_NO_DATA] 跳过全量回测审计：本地 snapshot.json 或 .newgen_nav_cache.json 不存在")
        print("=== 闸门结论 === SKIP_NO_DATA")
        sys.exit(2)
    s, html = build()
    F = audit(s, html)
    print("=== 正常审计 ===")
    if F:
        for f in F:
            print("  FAIL", f)
        print("RESULT: FAIL (%d)" % len(F))
    else:
        print("  RESULT: PASS (0 failures)")

    print("=== 故障注入（可证伪） ===")

    def expect(tag, f):
        hit = [x for x in f if x.startswith("[%s]" % tag)]
        print("  inject %-6s -> %s" % (tag, "RED (ok)" if hit else "STILL GREEN (BAD)"))
        return bool(hit)

    ok = True
    # 1) 阈值篡改：8% 改成 7.5%，DEV 应报红（独立复算仍按 8）
    s1 = copy.deepcopy(s)
    s1["runs"]["rb8"]["band"] = 7.5
    ok &= expect("DEV", audit(s1, html))
    # 2) 触发次数篡改
    s2 = copy.deepcopy(s)
    s2["runs"]["rb8"]["events"] = s2["runs"]["rb8"]["events"][:-1]
    ok &= expect("DEV", audit(s2, html))
    # 3) 指标篡改
    s3 = copy.deepcopy(s)
    s3["runs"]["rb10"]["ret"] += 5
    ok &= expect("STAT", audit(s3, html))
    # 4) 标的篡改（快照派生对照）
    s4 = copy.deepcopy(s)
    s4["legs"] = s4["legs"][:-1]
    ok &= expect("LEG", audit(s4, html))
    # 5) 页面末点篡改
    mm = re.search(r'(<script type="application/json" id="pfData">)(.*?)(</script>)', html, re.S)
    payload = json.loads(mm.group(2))
    payload["lines"][0]["v"][-1] += 10
    h5 = html[:mm.start(2)] + json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + html[mm.end(2):]
    ok &= expect("PAGE", audit(s, h5))
    # 6) 页面圆点删除
    payload = json.loads(mm.group(2))
    payload["lines"][2]["ev"] = []
    h6 = html[:mm.start(2)] + json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + html[mm.end(2):]
    ok &= expect("PAGE", audit(s, h6))
    # 7) 口径说明删除
    h7 = html.replace("Σ|目标权重 − 实际权重| / 2", "自定口径")
    ok &= expect("PAGE", audit(s, h7))

    print("=== 验证器自证 ===", "PASS" if ok and not F else "FAIL")
    sys.exit(0 if ok and not F else 1)
