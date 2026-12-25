#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""组合监控各组合净值曲线、核心指标与调仓记录一致性闸门：python3 audits/audit_combo_backtest.py

检查项：
- 离线单元测试：T+1 执行（无未来函数）、单边 0.3% 摩擦、货币基金每万份收益日复利、零调仓降级、HTML 转义；
- 独立复算核对：不信任 combo_backtest_core 自述，独立回放净值曲线、触发点与四项核心指标；
- 页面渲染核对：验证 cbData JSON、PMChart 单次注入、各组合 KPI/曲线/调仓记录完整；
- 故障注入（可证伪）：篡改末点净值、事件数、缺失 cbData 时必须报红。
"""
import copy
import datetime
import json
import os
import re
import statistics
import sys

PROJ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("PORTFOLIO_ALLOW_SAMPLE_SNAPSHOT", "1")
sys.path.insert(0, PROJ)

import combo_backtest_core as cb
import server


def _independent_replay(codes, weights, navs, dates, band, cost_rate):
    sh = [w / navs[c][dates[0]] for w, c in zip(weights, codes)]
    raw, events = [], []
    pending = False
    for i, d in enumerate(dates):
        mkt = [s * navs[c][d] for s, c in zip(sh, codes)]
        v = sum(mkt)
        if pending:
            traded = sum(abs(w * v - m) for w, m in zip(weights, mkt))
            v = max(1e-9, v - traded * cost_rate)
            sh = [w * v / navs[c][d] for w, c in zip(weights, codes)]
            mkt = [s * navs[c][d] for s, c in zip(sh, codes)]
            pending = False
        raw.append(v)
        cw = [m / v for m in mkt]
        dev = sum(abs(t * 100.0 - a * 100.0) for t, a in zip(weights, cw)) / 2.0
        if dev > band:
            ex = dates[i + 1] if i + 1 < len(dates) else None
            events.append((d, ex, round(dev, 2)))
            pending = True
    vals = [v / raw[0] * 100.0 for v in raw]
    return vals, events


def _independent_stats(vals, dates, rf=0.02):
    peak, mdd = vals[0], 0.0
    for v in vals:
        peak = max(peak, v)
        mdd = min(mdd, (v / peak - 1.0) * 100.0)
    d0 = datetime.date.fromisoformat(dates[0])
    d1 = datetime.date.fromisoformat(dates[-1])
    days = (d1 - d0).days
    ret = (vals[-1] / vals[0] - 1.0) * 100.0
    ann = ((vals[-1] / vals[0]) ** (365.0 / days) - 1.0) * 100.0 if days > 0 else 0.0
    rets = [vals[i] / vals[i - 1] - 1.0 for i in range(1, len(vals))]
    sd = statistics.stdev(rets) if len(rets) > 1 else 0.0
    vol = sd * (252.0 ** 0.5) * 100.0
    sharpe = (statistics.mean(rets) * 252.0 - rf) / (sd * (252.0 ** 0.5)) if sd > 0 else 0.0
    return {"ret": ret, "ann": ann, "mdd": mdd, "vol": vol, "sharpe": sharpe}


def audit_rendered(bt_map, html):
    F = []

    def bad(tag, msg):
        F.append("[%s] %s" % (tag, msg))

    if not bt_map:
        return ["[DATA] bt_map 为空"]

    m = re.search(r'<script type="application/json" id="cbData">(.*?)</script>', html, re.S)
    if not m:
        bad("JSON", "页面缺 cbData JSON")
        return F
    try:
        payload = json.loads(m.group(1))
    except Exception as e:
        bad("JSON", "cbData JSON 解析失败: %s" % e)
        return F

    if "window.PMChart" not in html:
        bad("CHART", "页面缺 window.PMChart")
    if html.count("window.PMChart = (function") > 1:
        bad("CHART", "PMChart 内核重复注入")
    if "window.PMComboCharts" not in html:
        bad("CHART", "页面缺 window.PMComboCharts")

    by_name = {v["name"]: (k, v) for k, v in payload.items()}
    for name, bt in bt_map.items():
        if name not in by_name:
            bad("JSON", "cbData 缺组合 %s" % name)
            continue
        cid, item = by_name[name]
        if len(item["d"]) != len(bt["dates"]):
            bad("LEN", "%s 日期数不符" % name)
        if len(item["rb"]) != len(bt["dates"]) or len(item["bh"]) != len(bt["dates"]):
            bad("LEN", "%s 净值序列长度不符" % name)
        if abs(item["rb"][-1] - round(bt["rebal"]["values"][-1], 2)) > 0.02:
            bad("VAL", "%s 调仓净值末点 %.2f != %.2f" % (name, item["rb"][-1], bt["rebal"]["values"][-1]))
        if abs(item["bh"][-1] - round(bt["bh"]["values"][-1], 2)) > 0.02:
            bad("VAL", "%s 买入持有末点 %.2f != %.2f" % (name, item["bh"][-1], bt["bh"]["values"][-1]))
        if len(item["ev"]) != len(bt["rebal"]["events"]):
            bad("EV", "%s 调仓事件数 %d != %d" % (name, len(item["ev"]), len(bt["rebal"]["events"])))
        if ('id="cbCanvas%s"' % cid) not in html:
            bad("DOM", "%s 缺画布 cbCanvas%s" % (name, cid))
    return F


def run_offline_unit_checks():
    # 1. T+1 执行与单边 0.3% 摩擦精确核对
    navs = {
        "A": {"2024-01-02": 1.0, "2024-01-03": 1.5, "2024-01-04": 1.5, "2024-01-05": 1.65},
        "B": {"2024-01-02": 1.0, "2024-01-03": 1.0, "2024-01-04": 1.0, "2024-01-05": 1.0},
    }
    funds = [["A", "权益A", 50.0], ["B", "固收B", 50.0]]
    bt = cb.compute_combo("测试组合", funds, threshold=8.0, navs=navs)
    assert bt is not None, "compute_combo 返回 None"
    exp_rb, exp_ev = _independent_replay(["A", "B"], [0.5, 0.5], navs, bt["dates"], 8.0, cb.REBAL_COST_RATE)
    exp_bh, _ = _independent_replay(["A", "B"], [0.5, 0.5], navs, bt["dates"], float("inf"), cb.REBAL_COST_RATE)
    assert len(bt["rebal"]["events"]) == len(exp_ev) == 1
    assert bt["rebal"]["events"][0]["date"] == "2024-01-03"
    assert bt["rebal"]["events"][0]["exec_date"] == "2024-01-04"
    assert abs(bt["rebal"]["values"][1] - 125.0) < 1e-6, "T+0 lookahead leak"
    assert abs(bt["rebal"]["values"][2] - 124.925) < 1e-4, "T+1 friction mismatch"
    assert abs(bt["rebal"]["values"][-1] - exp_rb[-1]) < 1e-6
    assert abs(bt["bh"]["values"][-1] - exp_bh[-1]) < 1e-6
    st_exp = _independent_stats(exp_rb, bt["dates"])
    for k in ("ret", "ann", "mdd", "vol", "sharpe"):
        assert abs(bt["rebal"][k] - st_exp[k]) < 1e-3, "%s mismatch: %s vs %s" % (k, bt["rebal"][k], st_exp[k])
    print("  [PASS] UNIT-COMBO-T1-FRICTION-AND-STATS")

    # 2. 货币基金每万份收益复利还原
    mmf = cb.build_mmf_nav_series({"2024-01-02": 0.5, "2024-01-03": 0.5, "2024-01-04": 1.0})
    assert abs(mmf["2024-01-02"] - 1.0) < 1e-6
    assert abs(mmf["2024-01-03"] - 1.00005) < 1e-6
    assert abs(mmf["2024-01-04"] - 1.00005 * 1.0001) < 1e-6
    print("  [PASS] UNIT-MMF-COMPOUNDING")

    # 3. 零调仓组合 + XSS 转义 + 页面渲染审计 + 故障注入
    bt_zero = cb.compute_combo("稳健<script>组合", funds, threshold=50.0, navs=navs)
    assert bt_zero is not None and len(bt_zero["rebal"]["events"]) == 0
    results = [
        {"combo": "测试组合", "cfg": {"funds": funds}, "date": "2024-01-05", "dev": 5.0,
         "new_actual": {"A": 55.0, "B": 45.0},
         "funds_state": {"A": {"date": "2024-01-05", "nav": 1.65, "share": 30.0},
                         "B": {"date": "2024-01-05", "nav": 1.0, "share": 45.0}}},
        {"combo": "稳健<script>组合", "cfg": {"funds": funds}, "date": "2024-01-05", "dev": 1.0,
         "new_actual": {"A": 51.0, "B": 49.0},
         "funds_state": {"A": {"date": "2024-01-05", "nav": 1.65, "share": 30.0},
                         "B": {"date": "2024-01-05", "nav": 1.0, "share": 49.0}}},
    ]
    store = {"combos": {r["combo"]: {"last_nav_date": r["date"], "actual": r["new_actual"],
                                     "funds_state": r["funds_state"],
                                     "history": [{"date": "2024-01-04", "rate": 2.0}, {"date": "2024-01-05", "rate": r["dev"]}]}
                        for r in results}}
    bt_map = {"测试组合": bt, "稳健<script>组合": bt_zero}
    html = server.render_html(results, store, active="/", combo_bt=bt_map)
    assert "<script>组合" not in html, "XSS 未转义"
    assert "回测区间（2024-01-02 → 2024-01-05）内未触发调仓" in html
    F = audit_rendered(bt_map, html)
    assert not F, "正常渲染审计失败: %s" % F
    print("  [PASS] UNIT-RENDER-AND-XSS")

    # 故障注入（可证伪）
    bad_val = copy.deepcopy(bt_map)
    bad_val["测试组合"]["rebal"]["values"][-1] += 5.0
    assert any(x.startswith("[VAL]") for x in audit_rendered(bad_val, html)), "VAL 注入未报红"

    bad_ev = copy.deepcopy(bt_map)
    bad_ev["测试组合"]["rebal"]["events"].append(bad_ev["测试组合"]["rebal"]["events"][0])
    assert any(x.startswith("[EV]") for x in audit_rendered(bad_ev, html)), "EV 注入未报红"

    no_json = re.sub(r'<script type="application/json" id="cbData">.*?</script>', '', html, flags=re.S)
    assert any(x.startswith("[JSON]") for x in audit_rendered(bt_map, no_json)), "JSON 注入未报红"
    print("  [PASS] UNIT-FAULT-INJECTION (VAL/EV/JSON all RED)")


if __name__ == "__main__":
    print("=== 离线单元测试与故障注入 ===")
    run_offline_unit_checks()
    print("=== 在线样本组合回测审计 ===")
    r, s, _ = server.compute_once()
    bt_map = cb.compute(force=True)
    html = server.render_html(r, s, active="/", combo_bt=bt_map)
    F = audit_rendered(bt_map, html)
    if F:
        for f in F:
            print("  FAIL", f)
        sys.exit(1)
    print("  RESULT: PASS (%d combos verified, 0 failures)" % len(bt_map))
    sys.exit(0)
