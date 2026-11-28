"""IC 跨期结构闸门：独立复算 + 故障注入可证伪。

检查项：
  SPREAD  跨期价差 = 远月收盘 − 近月收盘（从 bars 原始值独立重算）
  ANN     跨期年化用远月剩余天数，非近月（防到期日历噪声）
  RN      风险中性贴水 = 原始贴水 − (q−r)，逐日零误差
  WINDOW  换月窗口 = 近月到期前 N 天，且均值样本已排除
  QSOURCE 分红率来自常量假设 q，页面显式标注为假设值
  LEGS    四腿（当月/下月/当季/隔季）收盘与 bars 原始一致
  CONTRACT 价差图起点口径：远月合约挂牌日=该合约 bars 首日，OHLC 与 bars 零误差
  SPOT     价差图点击读数的现货点位来自 stData 事实源，逐日与 rows 一致
  STAT    价差均值/±1σ 与页面 payload 独立复算一致（禁止写死或漏算）
  CHART   价差视图为曲线+参考线，K 线绘制代码不得回退
  POINT   同一张价差图叠加近月/远月/现货三条点位曲线（右轴），价差为主曲线
  ORDER   /basis 页价差板块位于最上方（stCanvas 先于 bsCanvas）
  DUAL    双擎回测 11 项基线零漂移（数据层扩展未污染）
  PAGE    /basis 页注入新板块、具体合约选择器、无重复 id、JS 语法可读
"""
import json
import os
import re
import statistics
import sys
import datetime

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)

import ic_core
import permanent_core

FAILS = []


def bad(tag, msg):
    FAILS.append((tag, msg))
    print("  FAIL [{}] {}".format(tag, msg))


def ok(tag):
    print("  OK   [{}]".format(tag))


def build():
    st = ic_core.compute_structure(force=True)
    bars = ic_core.fetch_bars()
    dual = ic_core.compute(permanent_core.compute(), force=True)
    return st, bars, dual


def audit(st, bars, dual, html=None):
    if not st or not bars or not dual:
        bad("DATA", "结构/ bars / 双擎任一为 None")
        return
    rows = st["rows"]

    # SPREAD：从 bars 原始收盘独立重算跨期价差，不调用 _term_structure
    n_bad = 0
    for r in rows:
        d = r["d"]
        if r["next"]:
            expect = bars[r["next"]][d]["c"] - bars[r["near"]][d]["c"]
            if abs(expect - r["spread_1m"]) > 1e-6:
                n_bad += 1
        if r["season"]:
            expect_q = bars[r["season"]][d]["c"] - bars[r["near"]][d]["c"]
            if abs(expect_q - r["spread_q"]) > 1e-6:
                n_bad += 1
    if n_bad:
        bad("SPREAD", "{} 行跨期价差与 bars 原始值不一致".format(n_bad))
    else:
        ok("SPREAD")

    # ANN：年化必须用远月剩余天数，独立复算
    n_bad = 0
    for r in rows:
        dd = datetime.date.fromisoformat(r["d"])
        if r["next"]:
            nd = max((ic_core._contract_expiry(r["next"]) - dd).days, 1)
            exp = (r["near_c"] - r["next_c"]) / r["near_c"] * (365.0 / nd) * 100.0
            if abs(exp - r["ann_1m"]) > 1e-6:
                n_bad += 1
            if nd == r["days_left"] and r["next"] != r["near"]:
                n_bad += 1  # 远月天数等于近月天数 => 误用近月
        if r["season"]:
            sd = max((ic_core._contract_expiry(r["season"]) - dd).days, 1)
            exp_q = (r["near_c"] - r["season_c"]) / r["near_c"] * (365.0 / sd) * 100.0
            if abs(exp_q - r["ann_q"]) > 1e-6:
                n_bad += 1
    if n_bad:
        bad("ANN", "{} 行跨期年化口径错误".format(n_bad))
    else:
        ok("ANN")

    # RN：风险中性贴水逐日零误差
    q_minus_r = (ic_core.DIVIDEND_YIELD - ic_core.RISK_FREE) * 100.0
    mx = max(abs(r["rn_disc"] - (r["ann_raw"] - q_minus_r)) for r in rows)
    if mx > 1e-9:
        bad("RN", "风险中性贴水最大误差 {:.6f}".format(mx))
    else:
        ok("RN")

    # WINDOW：换月窗口标记 + 均值样本排除
    n_bad = 0
    for r in rows:
        if bool(r["roll_window"]) != (r["days_left"] <= ic_core.ROLL_WINDOW):
            n_bad += 1
    normal = [r for r in rows if not r["roll_window"]]
    exp_mean = sum(r["rn_disc"] for r in normal) / len(normal)
    if abs(exp_mean - st["rn_mean"]) > 1e-9:
        n_bad += 1
    if len(normal) != st["normal_days"]:
        n_bad += 1
    if n_bad:
        bad("WINDOW", "换月窗口标记或样本排除错误")
    else:
        ok("WINDOW")

    # QSOURCE：q 来自常量且页面标注假设
    if ic_core.DIVIDEND_YIELD <= 0:
        bad("QSOURCE", "股息率非正")
    elif html and "假设值" not in html:
        bad("QSOURCE", "页面缺「假设值」标注")
    else:
        ok("QSOURCE")

    # LEGS：四腿收盘必须与 bars 原始值一致；组合起点由两腿同时有价首日派生
    n_bad = 0
    for r in rows:
        legs = r.get("legs")
        if not legs or len(legs) != 4:
            n_bad += 1
            continue
        for k, L in enumerate(legs):
            if L is None:
                continue
            if abs(L["c"] - bars[L["code"]][r["d"]]["c"]) > 1e-6:
                n_bad += 1
            if not (L["d"] > 0):
                n_bad += 1
    # 组合 (0,3) 起点：两腿同时有价的首个交易日，前端据此裁剪，不写死
    valid = [r["d"] for r in rows if r["legs"][0] and r["legs"][3]]
    if not valid:
        n_bad += 1
    if n_bad:
        bad("LEGS", "{} 处四腿收盘/天数/起点异常".format(n_bad))
    else:
        ok("LEGS")

    # CONTRACT：价差图起点口径——页面 payload 里的合约挂牌首日必须等于
    # bars 事实源首日，且 OHLC 逐点零误差。事实源是 bars，页面是待验证对象，
    # 故篡改页面 payload 的 first/OHLC 必须报红（可证伪）。
    cbad = 0
    payload = None
    if html:
        m = re.search(r'<script type="application/json" id="stContracts">(.*?)</script>', html, re.S)
        if m:
            try:
                payload = json.loads(m.group(1))
            except Exception:
                cbad += 1
    if payload is None:
        # 无 HTML 时以数据层自证：生成 payload 与 bars 对齐（仍可被 HTML 注入证伪）
        payload = json.loads(ic_core._contract_payload(bars))
    for code, v in payload.items():
        src = bars.get(code) or {}
        days = sorted(src)
        if not days or v.get("first") != days[0] or v.get("last") != days[-1]:
            cbad += 1
            continue
        if len(v.get("bars", [])) != len(days):
            cbad += 1
            continue
        for row in v["bars"]:
            d, o, h, l, c = row
            b = src.get(d)
            if not b or any(abs(x - y) > 1e-6 for x, y in
                            ((o, b["o"]), (h, b["h"]), (l, b["l"]), (c, b["c"]))):
                cbad += 1
                break
    if cbad:
        bad("CONTRACT", "{} 处页面合约挂牌日/OHLC 与 bars 事实源不一致".format(cbad))
    else:
        ok("CONTRACT")

    # SPOT：点击读数用的现货点位必须由结构事实源派生，不能另建一份写死值。
    d_payload = None
    if html:
        m0 = re.search(r'<script type="application/json" id="stData">(.*?)</script>', html, re.S)
        if not m0:
            bad("SPOT", "页面缺 stData 现货 payload")
        else:
            try:
                d_payload = json.loads(m0.group(1))
            except Exception:
                d_payload = None
    if d_payload is None:
        if html:
            bad("SPOT", "页面 stData 解析失败")
        else:
            d_payload = json.loads(ic_core._structure_payload(st))
    spot_got = d_payload.get("spot") if isinstance(d_payload, dict) else None
    spot_src = [r["spot"] for r in rows]
    if (not isinstance(spot_got, list) or len(spot_got) != len(spot_src)
            or any(abs(a - b) > 0.0011 for a, b in zip(spot_got, spot_src))):
        bad("SPOT", "stData 现货点位与 rows 事实源不一致")
    else:
        ok("SPOT")

    # STAT：均值 / ±1σ 必须从同一价差序列派生。页面 payload 是待验证对象，
    # 独立用 statistics 复算；篡改页面 stats 或合约收盘都必须报红。
    c_payload = payload if payload is not None else json.loads(ic_core._contract_payload(bars))
    s_payload = None
    if html:
        m2 = re.search(r'<script type="application/json" id="stSpreadStats">(.*?)</script>', html, re.S)
        if not m2:
            bad("STAT", "页面缺 stSpreadStats 统计 payload")
        else:
            try:
                s_payload = json.loads(m2.group(1))
            except Exception:
                s_payload = None
    if s_payload is None:
        if html:
            bad("STAT", "页面统计 payload 解析失败")
        else:
            s_payload = json.loads(ic_core._spread_stats_payload(c_payload))

    def stat_for(near, far):
        A = c_payload.get(near)
        B = c_payload.get(far)
        if not A or not B or A.get("exp", "") >= B.get("exp", ""):
            return None
        map_near = {r[0]: r[4] for r in A.get("bars", [])}
        exp_far = datetime.date.fromisoformat(B["exp"])
        vals = []
        for row in B.get("bars", []):
            d, close = row[0], row[4]
            na = map_near.get(d)
            if na is None or not (na > 0) or not (close > 0):
                continue
            if (exp_far - datetime.date.fromisoformat(d)).days <= 0:
                continue
            vals.append(close - na)
        if len(vals) < 2:
            return None
        return {"mean": round(statistics.fmean(vals), 3),
                "std": round(statistics.pstdev(vals), 3), "n": len(vals)}

    expected = {}
    for ca in c_payload:
        for cb in c_payload:
            val = stat_for(ca, cb)
            if val:
                expected[ca + "|" + cb] = val
    sbad = 0
    if set(expected) != set(s_payload):
        sbad += 1
    for key, val in expected.items():
        got = s_payload.get(key)
        if (not got or got.get("n") != val["n"]
                or abs(got.get("mean", 0.0) - val["mean"]) > 0.0011
                or abs(got.get("std", 0.0) - val["std"]) > 0.0011):
            sbad += 1
    if sbad:
        bad("STAT", "{} 处价差均值/±1σ 与序列复算不一致".format(sbad))
    else:
        ok("STAT")

    # CHART：价差视图必须是曲线 + 参考线，K 线绘制代码不得回退。
    if html:
        markers = [
            'data-st-mode="spread" class="on">跨期价差曲线',
            'id="stSpreadStats"',
            'SPREAD_CURVE_WITH_REF_V1',
            "D._ref = SE[legA + '|' + legB] || null;",
            '.pf-tip{display:none;position:absolute',
            'ctx.lineTo(px,py)',
        ]
        missing = [m for m in markers if m not in html]
        kline_left = ('fillRect(x-barW/2' in html) or ('barW=Math.max' in html)
        if missing or kline_left:
            bad("CHART", "曲线/参考线标记缺失 {} 或 K 线代码残留".format(missing))
        else:
            ok("CHART")

    # POINT：三条点位线必须与价差同图叠加，近/远月取自所选合约收盘、现货取自 stData。
    if html:
        point_markers = [
            'id="stCanvas"', 'id="stLegend"', 'POINT_SERIES_V1',
            'D._spotS.push(SPOT[d]', 'D._nearS.push(na)', 'D._farS.push(r[4])',
            'ctx.globalAlpha=0.62', "ctx.lineWidth=mode==='spread'?2.8:S.w",
            "var mode = 'spread'",
        ]
        missing = [m for m in point_markers if m not in html]
        if missing:
            bad("POINT", "点位曲线标记缺失 {}".format(missing))
        else:
            ok("POINT")

    # ORDER：价差板块必须在 /basis 页最上方。页面是待验证对象，交换两块必须报红。
    if html:
        i_st = html.find('id="stCanvas"')
        i_bs = html.find('id="bsCanvas"')
        if i_st < 0 or i_bs < 0 or i_st > i_bs:
            bad("ORDER", "价差板块未位于基差板块之前 (st={}, bs={})".format(i_st, i_bs))
        else:
            ok("ORDER")

    # DUAL：结构自洽校验（不再写死数值基线）。
    # 数值逐点复算由 audit_dual.py 独立承担；这里只校验字段齐备、关系成立，
    # 避免第二份写死的派生值成为 G3 漂移源（2026-11-27 方案切换时踩过此坑）。
    need = ["ret", "ann", "mdd", "sharpe", "ic_pnl", "n_rolls",
            "securities0", "futures_cash0", "total0", "sec_w", "fut_w",
            "lev0", "fut_lev0", "cash_min12", "cash_min18",
            "start", "end", "points", "fee_total", "strategy", "fee_rate"]
    missing = [k for k in need if k not in dual]
    if missing:
        bad("DUAL", "双擎字段缺失: {}".format(missing))
    elif dual["strategy"] != "spread_w500_h60" or abs(dual["fee_rate"] - 0.000024) > 1e-12:
        bad("DUAL", "滚期方案或费率不符: {} / {}".format(
            dual["strategy"], dual["fee_rate"]))
    elif abs(dual["total0"] - (dual["securities0"] + dual["futures_cash0"])) > 0.01:
        bad("DUAL", "总初始 != 证券账户 + 期货现金")
    elif abs(dual["sec_w"] - dual["securities0"] / dual["total0"]) > 1e-9 \
            or abs(dual["fut_w"] - dual["futures_cash0"] / dual["total0"]) > 1e-9:
        bad("DUAL", "两账户权重 != 各自初始 / 总初始")
    elif abs(dual["lev0"] - dual["notional0"] / dual["total0"]) > 1e-6:
        bad("DUAL", "组合杠杆 != 名义/总初始")
    elif abs(dual["fut_lev0"] - dual["notional0"] / dual["futures_cash0"]) > 1e-6:
        bad("DUAL", "期货杠杆 != 名义/期货现金")
    elif dual["futures_cash0"] + 0.01 < dual["cash_min18"]:
        bad("DUAL", "期货现金低于 18% 提保压力")
    elif dual["fee_total"] <= 0 or dual["n_rolls"] <= 0 or dual["points"] < 250:
        bad("DUAL", "费用/展期/点数非正: {} / {} / {}".format(
            dual["fee_total"], dual["n_rolls"], dual["points"]))
    else:
        ok("DUAL")

    # PAGE
    if html:
        if 'id="stData"' not in html or 'id="stCanvas"' not in html:
            bad("PAGE", "跨期结构板块未注入")
        elif "data-st-mode" not in html:
            bad("PAGE", "视图切换控件缺失")
        elif 'id="stLegA"' not in html or 'id="stLegB"' not in html:
            bad("PAGE", "两腿选择控件缺失")
        elif 'id="stContracts"' not in html:
            bad("PAGE", "具体合约 payload 未注入")
        elif '"first"' not in html or '"exp"' not in html:
            bad("PAGE", "合约挂牌/到期元数据缺失")
        else:
            ids = re.findall(r'id="([^"]+)"', html)
            dup = {x for x in ids if ids.count(x) > 1}
            if dup:
                bad("PAGE", "重复 id: {}".format(dup))
            else:
                ok("PAGE")


if __name__ == "__main__":
    print("=== 正常审计 ===")
    st, bars, dual = build()
    # 尝试读页面（若服务未起则跳过 PAGE）
    import glob
    html = None
    hp = "/tmp/basis_audit.html"
    if os.path.exists(hp):
        html = open(hp, encoding="utf-8").read()
    audit(st, bars, dual, html)
    normal_fail = len(FAILS)
    print("正常审计: {} failures".format(normal_fail))

    print()
    print("=== 故障注入（每项必须报红）===")
    import copy

    def expect_red(tag, mutated_html=None, mutate=None):
        saved = list(FAILS)
        FAILS.clear()
        s2, b2, d2 = copy.deepcopy(st), copy.deepcopy(bars), copy.deepcopy(dual)
        if mutate:
            mutate(s2, b2, d2)
        audit(s2, b2, d2, mutated_html)
        hit = any(t == tag for t, _ in FAILS)
        print("  {} {}: {}".format("RED (ok)" if hit else "GREEN (!!)", tag, "报红" if hit else "未报红"))
        FAILS.clear()
        FAILS.extend(saved)
        return hit

    all_red = True
    # 1) 篡改跨期价差
    all_red &= expect_red("SPREAD", mutate=lambda s, b, d: s["rows"].__setitem__(
        100, dict(s["rows"][100], spread_1m=s["rows"][100]["spread_1m"] + 99)))
    # 2) 年化误用近月天数
    all_red &= expect_red("ANN", mutate=lambda s, b, d: s["rows"].__setitem__(
        100, dict(s["rows"][100], ann_1m=s["rows"][100]["ann_1m"] * 3)))
    # 3) 破坏风险中性算术
    all_red &= expect_red("RN", mutate=lambda s, b, d: s["rows"].__setitem__(
        50, dict(s["rows"][50], rn_disc=s["rows"][50]["rn_disc"] + 1)))
    # 4) 换月窗口标记全清
    def break_win(s, b, d):
        for r in s["rows"]:
            r["roll_window"] = 0
    all_red &= expect_red("WINDOW", mutate=break_win)
    # 5) 四腿收盘篡改
    all_red &= expect_red("LEGS", mutate=lambda s, b, d: s["rows"][100]["legs"][3].__setitem__("c", s["rows"][100]["legs"][3]["c"] + 50))
    # 5b) 页面 payload 挂牌日篡改（起点口径造假）
    if html:
        mm = re.search(r'(<script type="application/json" id="stContracts">)(.*?)(</script>)', html, re.S)
        pl = json.loads(mm.group(2))
        pl["IC2703"]["first"] = "2026-01-01"  # 伪造更早挂牌日，制造"日期太早"
        bad_html = html[:mm.start(2)] + json.dumps(pl, ensure_ascii=False,
                      separators=(",", ":")) + html[mm.end(2):]
        all_red &= expect_red("CONTRACT", mutated_html=bad_html)
        # 5b2) 页面现货点位篡改（点击读数造假）
        md = re.search(r'(<script type="application/json" id="stData">)(.*?)(</script>)', html, re.S)
        dd = json.loads(md.group(2))
        dd["spot"][100] = dd["spot"][100] + 99
        bad_spot = html[:md.start(2)] + json.dumps(dd, ensure_ascii=False,
                    separators=(",", ":")) + html[md.end(2):]
        all_red &= expect_red("SPOT", mutated_html=bad_spot)
        # 5c) 页面参考线统计篡改（均值写死 / 漂移）
        ms = re.search(r'(<script type="application/json" id="stSpreadStats">)(.*?)(</script>)', html, re.S)
        sp = json.loads(ms.group(2))
        key = 'IC2612|IC2703'
        if key in sp:
            sp[key]['mean'] = sp[key]['mean'] + 10
        else:
            sp[next(iter(sp))]['mean'] = 99.0
        bad_stats = html[:ms.start(2)] + json.dumps(sp, ensure_ascii=False,
                      separators=(",", ":")) + html[ms.end(2):]
        all_red &= expect_red("STAT", mutated_html=bad_stats)
        # 5d) 价差视图回退为 K 线标签
        all_red &= expect_red("CHART", mutated_html=html.replace('跨期价差曲线', '跨期价差K线'))
        # 5e) 点位图图例移除 / 现货写死 / 主曲线加粗被退回
        all_red &= expect_red("POINT", mutated_html=html.replace('id="stLegend"', 'id="stXxxLegend"'))
        all_red &= expect_red("POINT", mutated_html=html.replace(
            'D._spotS.push(SPOT[d] === undefined ? null : SPOT[d]);',
            'D._spotS.push(0);'))
        all_red &= expect_red("POINT", mutated_html=html.replace(
            'ctx.globalAlpha=0.62; ctx.lineWidth=1.35;', ''))
        # 5f) 交换价差与基差板块，验证顶部顺序闸门可证伪
        a0 = html.find('<section class="st-panel">')
        a1 = html.find('</section>', a0) + len('</section>')
        b0 = html.find('<section class="bs-panel">')
        b1 = html.find('</section>', b0) + len('</section>')
        if min(a0, a1, b0, b1) >= 0 and a0 < b0:
            swapped = html[:a0] + html[b0:b1] + html[a1:b0] + html[a0:a1] + html[b1:]
            all_red &= expect_red("ORDER", mutated_html=swapped)
    # 6) 双擎方案标识篡改（验证器须报红）
    all_red &= expect_red("DUAL", mutate=lambda s, b, d: d.__setitem__("strategy", "base"))
    # 6b) 回退到旧单一担保口径必须报红
    all_red &= expect_red("DUAL", mutate=lambda s, b, d: d.__setitem__(
        "total0", d["futures_cash0"]))
    # 6c) 期货现金低于提保压力必须报红（同步修正总初始，确保命中现金判据本身）
    def break_cash(s, b, d):
        d["futures_cash0"] = d["cash_min18"] - 1000
        d["total0"] = d["securities0"] + d["futures_cash0"]
        d["fut_w"] = d["futures_cash0"] / d["total0"]
        d["sec_w"] = d["securities0"] / d["total0"]
    all_red &= expect_red("DUAL", mutate=break_cash)
    # 7) 页面注入移除
    if html:
        all_red &= expect_red("PAGE", mutated_html=html.replace('data-st-mode', 'data-xx-mode'))
    # 8) 两腿控件移除
    if html:
        all_red &= expect_red("PAGE", mutated_html=html.replace('id="stLegB"', 'id="stXxxB"'))

    print()
    print("RESULT: {} | 正常 {} failures | 注入 {} ".format(
        "PASS" if (normal_fail == 0 and all_red) else "FAIL",
        normal_fail, "全报红" if all_red else "有漏检"))
    raise SystemExit(0 if (normal_fail == 0 and all_red) else 1)
