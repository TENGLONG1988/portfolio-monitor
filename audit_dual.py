#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""双擎组合一致性闸门：python3 audit_dual.py

账户分离口径（用户 2026-11-28 拍板）：
- 事实源 = 磁盘 IC 缓存 + 永久组合现算 + 页面 JSON。
- 不信任 ic_core 自述：独立复算持仓、盯市、费用、两账户净值与现金约束。
- 正常审计须 0 failures；随后故障注入，每组必须报红（验证器自身可证伪）。
"""
import copy
import json
import os
import re
import sys

PROJ = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, PROJ)
import ic_core
import permanent_core as p

CACHE = json.load(open(PROJ + "/.ic_nav_cache.json", encoding="utf-8"))
FUT = CACHE["fut"]
SPOT = CACHE["spot"]
MULT = ic_core.MULT
FEE_RATE = 0.000024
MARGIN_RATE = 0.12


def build():
    perm = p.compute()
    d = ic_core.compute(perm)
    html = ic_core.render_block(d)
    return d, html


def audit(d, html):
    """返回 failures 列表，每项 '[TAG] 说明'。"""
    F = []

    def bad(tag, msg):
        F.append("[%s] %s" % (tag, msg))

    if not d:
        return ["[DATA] compute 返回 None"]

    dates = d["dates"]
    perm = p.compute()
    pmap = dict(zip(perm["dates"], perm["values"]))
    perm0 = pmap[dates[0]]  # 对齐到 IC 回测首日，不是永久组合 2016 原始首日

    # ACCOUNT: 两个账户必须分列，总初始 = 证券 + 期货现金，不能回到单一担保。
    sec0, fut0, total0 = d["securities0"], d["futures_cash0"], d["total0"]
    if abs(total0 - (sec0 + fut0)) > 0.01:
        bad("ACCT", "总初始 %.2f != 证券 %.2f + 期货现金 %.2f" % (total0, sec0, fut0))
    if sec0 <= 0 or fut0 <= 0:
        bad("ACCT", "账户初始资金非正: 证券 %.2f / 期货 %.2f" % (sec0, fut0))
    if abs(d["sec_w"] - sec0 / total0) > 1e-9 or abs(d["fut_w"] - fut0 / total0) > 1e-9:
        bad("ACCT", "权重 != 各自账户 / 总初始: %.6f / %.6f" % (d["sec_w"], d["fut_w"]))
    if abs(total0 - fut0) < 1.0:
        bad("ACCT", "疑似回退到单一担保口径：总初始 == 期货现金 %.2f" % total0)

    # LEV: 组合口径与期货账户口径必须分别派生，不能混用。
    notional0 = d["basis"][0]["fut"] * MULT
    if abs(d["notional0"] - notional0) > 0.01:
        bad("LEV", "起点名义 %.2f != 缓存派生 %.2f" % (d["notional0"], notional0))
    if abs(d["margin0"] - notional0 * MARGIN_RATE) > 0.01:
        bad("LEV", "保证金 %.2f != 名义 * 12%% %.2f" % (d["margin0"], notional0 * MARGIN_RATE))
    if abs(d["lev0"] - notional0 / total0) > 1e-6:
        bad("LEV", "组合杠杆 %.4f != 名义/总初始 %.4f" % (d["lev0"], notional0 / total0))
    if abs(d["fut_lev0"] - notional0 / fut0) > 1e-6:
        bad("LEV", "期货杠杆 %.4f != 名义/期货现金 %.4f" % (d["fut_lev0"], notional0 / fut0))

    # PNL / ROLL / FEE: 独立复算「点差择时 + 手续费」，不调用引擎策略函数（G2）。
    import datetime as _dt
    import re as _re

    def expiry_of(code):
        return ic_core.third_friday(2000 + int(code[2:4]), int(code[-2:]))

    exp_map = {c: expiry_of(c) for c in FUT if _re.fullmatch(r"IC\d{4}", c)}
    cand = {}
    for day in dates:
        dd = _dt.date.fromisoformat(day)
        cs = []
        for code, exp in exp_map.items():
            if day not in FUT.get(code, {}):
                continue
            left = (exp - dd).days
            if 0 < left <= 200:
                cs.append((code, exp, left, FUT[code][day]))
        cand[day] = cs
    near, far, gap = {}, {}, {}
    for day in dates:
        cs = cand[day]
        if not cs or day not in SPOT:
            continue
        nm = min(cs, key=lambda x: (x[1], x[0]))
        near[day] = nm[0]
        qs = [x for x in cs if 60 <= x[2] <= 130]
        if qs:
            fm = max(qs, key=lambda x: ((SPOT[day] - x[3]) / SPOT[day] * 365.0 / x[2], -x[2], x[0]))
        else:
            others = [x for x in cs if x[0] != nm[0]]
            fm = min(others, key=lambda x: (x[1], x[0])) if others else nm
        far[day] = fm[0]
        gap[day] = (nm[3] - fm[3]) / SPOT[day] * 100.0
    seq = [gap.get(x) for x in dates]
    qmap = {}
    for i, day in enumerate(dates):
        v = seq[i]
        if v is None:
            continue
        hist = [x for x in seq[max(0, i - 499): i + 1] if x is not None]
        qmap[day] = sum(1 for x in hist if x <= v) / len(hist)
    hold = {}
    cur, cur_exp, n_roll = None, None, 0
    for day in dates:
        dd = _dt.date.fromisoformat(day)
        if cur is None or dd > cur_exp:
            pick = far.get(day) if (qmap.get(day, 0) >= 0.60) else near.get(day)
            if pick in exp_map:
                if cur and cur != pick:
                    n_roll += 1
                cur, cur_exp = pick, exp_map[pick]
        hold[day] = cur
    cum, fee_total = 0.0, 0.0
    pos, prev, prev_d = None, None, None
    daily, fee_by_day = [], []
    for day in dates:
        code = hold[day]
        px = FUT.get(code, {}).get(day) if code else None
        if px is None:
            daily.append(cum)
            fee_by_day.append(fee_total)
            continue
        if pos is None:
            fee_total += px * MULT * FEE_RATE
            pos, prev, prev_d = code, px, day
        elif code == pos:
            cum += (px - prev) * MULT
            prev, prev_d = px, day
        else:
            old_px = prev if prev is not None else FUT.get(pos, {}).get(prev_d)
            if old_px is not None:
                fee_total += old_px * MULT * FEE_RATE
            new_px = FUT.get(code, {}).get(prev_d) if prev_d else None
            if new_px is None:
                new_px = px
            fee_total += new_px * MULT * FEE_RATE
            pos, prev, prev_d = code, px, day
        daily.append(cum)
        fee_by_day.append(fee_total)

    if abs(cum - d["ic_pnl"]) > 0.01:
        bad("PNL", "IC 盈亏 %.2f != 独立复算 %.2f" % (d["ic_pnl"], cum))
    if abs(fee_total - d["fee_total"]) > 0.01:
        bad("FEE", "手续费 %.2f != 独立复算 %.2f" % (d["fee_total"], fee_total))
    net_expected = cum - fee_total
    if abs(d["ic_net_pnl"] - net_expected) > 0.01:
        bad("PNL", "IC 净盈亏 %.2f != 盯市 − 费用 %.2f" % (
            d["ic_net_pnl"], net_expected))
    if abs(d["ic_net_pct"] - net_expected / fut0 * 100.0) > 0.01:
        bad("PNL", "IC 净收益率 %.4f%% != 净盈亏/期货现金 %.4f%%" % (
            d["ic_net_pct"], net_expected / fut0 * 100.0))
    if n_roll != d["n_rolls"]:
        bad("ROLL", "展期 %d 次 != 独立复算 %d 次" % (d["n_rolls"], n_roll))
    if len(d["events"]) != d["n_rolls"]:
        bad("ROLL", "事件列表 %d 条 != 展期 %d 次" % (len(d["events"]), d["n_rolls"]))

    # CASH: 期货现金必须覆盖路径最差「保证金 − 累计净盈亏」；提保压力也独立复算。
    net_ind = [daily[i] - fee_by_day[i] for i in range(len(dates))]
    notionals = [FUT[hold[day]][day] * MULT if hold[day] else 0.0 for day in dates]
    req12 = [notionals[i] * 0.12 - net_ind[i] for i in range(len(dates))]
    req15 = [notionals[i] * 0.15 - net_ind[i] for i in range(len(dates))]
    req18 = [notionals[i] * 0.18 - net_ind[i] for i in range(len(dates))]
    cash_min12, cash_min15, cash_min18 = max(req12), max(req15), max(req18)
    coverage = [(fut0 + net_ind[i]) / (notionals[i] * 0.12)
                for i in range(len(dates)) if notionals[i] > 0]
    cover_min = min(coverage) if coverage else 0.0
    for key, val in [("cash_min12", cash_min12), ("cash_min15", cash_min15),
                     ("cash_min18", cash_min18), ("cover_min", cover_min)]:
        if abs(d[key] - val) > 0.01:
            bad("CASH", "%s %.2f != 独立复算 %.2f" % (key, d[key], val))
    if fut0 + 0.01 < cash_min12:
        bad("CASH", "期货现金 %.2f < 12%% 路径最低 %.2f" % (fut0, cash_min12))
    if fut0 + 0.01 < cash_min18:
        bad("CASH", "期货现金 %.2f < 18%% 提保压力 %.2f" % (fut0, cash_min18))
    if abs(d["margin_max"] - max(notionals) * 0.12) > 0.01:
        bad("CASH", "最高保证金 %.2f != 独立复算 %.2f" % (
            d["margin_max"], max(notionals) * 0.12))

    # NAV: 双账户逐点复算。证券账户和期货现金分别归一，再按总初始加权。
    probes = [0, len(dates) // 4, len(dates) // 2, len(dates) - 1]
    for i in probes:
        day = dates[i]
        pv = pmap[day]
        exp_sec = sec0 * pv / perm0
        exp_fut = fut0 + daily[i] - fee_by_day[i]
        exp = (exp_sec + exp_fut) / total0 * 100.0
        if abs(exp - d["values"][i]) > 0.01:
            bad("NAV", "%s 净值 %.4f != 独立复算 %.4f" % (day, d["values"][i], exp))
        exp_perm = pv / perm0 * 100.0
        exp_ic = exp_fut / fut0 * 100.0
        if abs(exp_perm - d["perm"][i]) > 0.01:
            bad("NAV", "%s 永久线 %.4f != 独立复算 %.4f" % (day, d["perm"][i], exp_perm))
        if abs(exp_ic - d["ic"][i]) > 0.01:
            bad("NAV", "%s IC 线 %.4f != 独立复算 %.4f" % (day, d["ic"][i], exp_ic))

    # PAGE: 页面 JSON 线长、事件、颜色与加权分解。
    m = re.search(r'<script type="application/json" id="dqData">(.*?)</script>', html, re.S)
    if not m:
        bad("PAGE", "页面缺 dqData JSON")
    else:
        try:
            payload = json.loads(m.group(1))
        except Exception as e:
            bad("PAGE", "dqData JSON 解析失败: %s" % e)
            payload = None
        if payload:
            if len(payload["d"]) != len(dates):
                bad("PAGE", "页面日期数 %d != 结果 %d" % (len(payload["d"]), len(dates)))
            keys = ["dual", "perm", "ic"]
            by_key = {x.get("key"): x for x in payload["lines"]}
            missing_lines = [k for k in keys if k not in by_key]
            if missing_lines:
                bad("LINES", "曲线缺失: %s" % missing_lines)
            else:
                colors = [by_key[k].get("color") for k in keys]
                if not all(colors) or len(set(colors)) != len(keys):
                    bad("COLOR", "三条曲线颜色未区分: %s" % colors)
                lengths_ok = all(len(by_key[k].get("v", [])) == len(dates) for k in keys)
                if not lengths_ok:
                    bad("LINES", "至少一条曲线长度 != 日期数 %d" % len(dates))
                dual = by_key["dual"]
                if len(dual.get("ev", [])) != d["n_rolls"]:
                    bad("PAGE", "页面展期圆点 != %d" % d["n_rolls"])
                if lengths_ok:
                    dv, pv, iv = (by_key[k]["v"] for k in keys)
                    if abs(dv[-1] - d["values"][-1]) > 0.01:
                        bad("PAGE", "页面末点净值 != 结果末点")
                    w_s, w_f = sec0 / total0, fut0 / total0
                    wrong = [i for i in probes
                             if abs(dv[i] - (w_s * pv[i] + w_f * iv[i])) > 0.01]
                    if wrong:
                        bad("IC", "双擎线 != 两账户加权，索引 %s" % wrong)
                    wrong_ic = [i for i in probes
                                if abs(iv[i] - (fut0 + net_ind[i]) / fut0 * 100.0) > 0.01]
                    if wrong_ic:
                        bad("IC", "IC 线 != 期货账户净值，索引 %s" % wrong_ic)

    # RISK: 风险与现金约束关键词必须存在。
    for kw in ["杠杆警示", "现金约束", "不可直接用于实盘", "不做强平"]:
        if kw not in html:
            bad("RISK", "风险警示缺关键词: %s" % kw)
    return F


if __name__ == "__main__":
    d, html = build()
    F = audit(d, html)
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
    # 1) IC 盈亏篡改
    d2 = copy.deepcopy(d)
    d2["ic_pnl"] += 1000
    ok &= expect("PNL", audit(d2, html))
    # 2) 展期次数篡改
    d3 = copy.deepcopy(d)
    d3["n_rolls"] -= 1
    ok &= expect("ROLL", audit(d3, html))
    # 3) 手续费篡改
    d3b = copy.deepcopy(d)
    d3b["fee_total"] += 1000
    ok &= expect("FEE", audit(d3b, html))
    # 4) 回退到旧单一担保口径（总初始 == 期货现金）必须报红
    d4 = copy.deepcopy(d)
    d4["total0"] = d4["futures_cash0"]
    d4["sec_w"], d4["fut_w"] = 0.0, 1.0
    ok &= expect("ACCT", audit(d4, html))
    # 5) 期货现金低于路径最低必须报红
    d5 = copy.deepcopy(d)
    d5["futures_cash0"] = 100000.0
    ok &= expect("CASH", audit(d5, html))
    # 6) 期货杠杆篡改必须报红
    d6 = copy.deepcopy(d)
    d6["fut_lev0"] *= 2
    ok &= expect("LEV", audit(d6, html))
    # 7) 页面末点篡改
    m = re.search(r'(<script type="application/json" id="dqData">)(.*?)(</script>)', html, re.S)
    payload = json.loads(m.group(2))
    payload["lines"][0]["v"][-1] += 10
    h7 = html[:m.start(2)] + json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + html[m.end(2):]
    ok &= expect("PAGE", audit(d, h7))
    # 8) 风险警示删除
    h8 = html.replace("不可直接用于实盘", "可用于实盘")
    ok &= expect("RISK", audit(d, h8))
    # 9) IC 单独线末点篡改必须报红
    m9 = re.search(r'(<script type="application/json" id="dqData">)(.*?)(</script>)', html, re.S)
    p9 = json.loads(m9.group(2))
    ic_line = [x for x in p9["lines"] if x["key"] == "ic"][0]
    ic_line["v"][-1] += 10
    h9 = html[:m9.start(2)] + json.dumps(p9, ensure_ascii=False, separators=(",", ":")) + html[m9.end(2):]
    ok &= expect("IC", audit(d, h9))
    # 10) 两条曲线撞色必须报红
    m10 = re.search(r'(<script type="application/json" id="dqData">)(.*?)(</script>)', html, re.S)
    p10 = json.loads(m10.group(2))
    by10 = {x["key"]: x for x in p10["lines"]}
    by10["perm"]["color"] = by10["dual"]["color"]
    h10 = html[:m10.start(2)] + json.dumps(p10, ensure_ascii=False, separators=(",", ":")) + html[m10.end(2):]
    ok &= expect("COLOR", audit(d, h10))

    print("=== 验证器自证 ===", "PASS" if ok and not F else "FAIL")
    sys.exit(0 if ok and not F else 1)
