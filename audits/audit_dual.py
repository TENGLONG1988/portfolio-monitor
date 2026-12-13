#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""滚期指四品种对比一致性闸门：python3 audits/audit_dual.py

验证项（独立复算，不复用被审计回测函数）：
1. 页面 rfData、四品种互异色、统一图表内核 PMChart、无已移除旧双擎文案；
2. 独立复算「到期日收盘同步平旧开新」的逐日盯市、手续费、累计收益、CAGR、最大回撤、
   固定初始现金波动率与夏普、卡玛比率，与页面逐点逐指标核对；
3. 无未来函数验证：截断历史至前 600 个交易日，前 600 日的净值/信号必须逐点完全一致；
4. 活跃/远月季月合约保鲜检查：确认远月（> 30 天）合约已进入缓存；
5. 动态穿仓风控校验：页面必须如实标注全部权益曾转负的品种与日期；
6. 14 组故障注入全报红（验证器可证伪）。
"""
import copy
import datetime
import json
import os
import re
import statistics
import sys

PROJ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJ)
import futures_engine as fe
import roll_futures_core as rfc
import server

CACHE_PATH = os.path.join(PROJ, ".roll_futures_cache.json")
FEE = rfc.FEE_RATE
CASH = rfc.CASH
ORDER = list(rfc.ORDER)
METRICS = ("ret", "ann", "mdd", "sharpe", "vol", "calmar", "n_rolls", "fee_total")


def _metric_text(html, k, m):
    mm = re.search(r'data-k="%s" data-m="%s"[^>]*>([^<]*)<' % (re.escape(k), re.escape(m)), html)
    return mm.group(1).strip() if mm else None


def _num(s):
    if s is None:
        return None
    t = s.replace('%', '').replace('+', '').replace(',', '').replace('¥', '').replace('次', '').strip()
    if t in ('—', '-', ''):
        return None
    try:
        return float(t)
    except ValueError:
        return None


def _indep_stats(vals, dates):
    """独立复算统计指标（固定基准 100.0 + 固定初始现金日盈亏率口径）。"""
    base = 100.0
    days = (datetime.date.fromisoformat(dates[-1]) - datetime.date.fromisoformat(dates[0])).days
    ret = (vals[-1] / base - 1.0) * 100.0
    ann = ((vals[-1] / base) ** (365.0 / days) - 1.0) * 100.0 if (days > 0 and vals[-1] > 0) else None
    peak, mdd = base, 0.0
    for v in vals:
        peak = max(peak, v)
        mdd = min(mdd, (v / peak - 1.0) * 100.0)
    ever_neg = min(vals) <= 0.0
    pnl_rets = [(vals[i] - vals[i - 1]) / base for i in range(1, len(vals))]
    sd = statistics.stdev(pnl_rets) if len(pnl_rets) > 1 else 0.0
    vol = sd * (252.0 ** 0.5) * 100.0
    sharpe = (statistics.mean(pnl_rets) * 252.0 - 0.02) / (sd * (252.0 ** 0.5)) if sd > 0 else 0.0
    calmar = (ann / abs(mdd)) if (ann is not None and not ever_neg and -100.0 < mdd < -0.01) else None
    return {"ret": ret, "ann": ann, "mdd": mdd, "vol": vol,
            "sharpe": sharpe, "calmar": calmar, "ever_neg": ever_neg}


def _indep_simulate(cache_k, prefix, dates):
    """完全独立的同步换月复算（不调用 fe.gap_signals / fe.simulate_roll）。"""
    fut, spot = cache_k["fut"], cache_k["spot"]
    mult = rfc.SPECS[prefix]["mult"]
    pat = re.compile(r"^{}(\d{{2}})(\d{{2}})$".format(prefix))
    meta = {}
    for code in fut:
        mm = pat.fullmatch(code)
        if mm and 1 <= int(mm.group(2)) <= 12:
            y, m = 2000 + int(mm.group(1)), int(mm.group(2))
            d0 = datetime.date(y, m, 1)
            d0 += datetime.timedelta(days=(4 - d0.weekday()) % 7 + 14)
            meta[code] = d0

    def cands(day):
        dd = datetime.date.fromisoformat(day)
        sp = spot.get(day)
        if sp is None:
            return []
        out = []
        for code, exp in meta.items():
            if day not in fut.get(code, {}):
                continue
            dl = (exp - dd).days
            if 0 < dl <= 200:
                fp = fut[code][day]
                out.append((code, exp, fp, (sp - fp) / sp * 365.0 / dl * 100.0, dl))
        return out

    full = sorted(x for x in spot if x <= max(dates) and cands(x))
    gaps, near_map, far_map = [], {}, {}
    for day in full:
        c = cands(day)
        if not c:
            gaps.append(None)
            continue
        near = min(c, key=lambda z: (z[1], z[0]))
        near_map[day] = near[0]
        others = [z for z in c if z[0] != near[0]]
        if not others:
            far_map[day] = near[0]
            gaps.append(0.0)
            continue
        qs = [z for z in others if 60 <= z[4] <= 130]
        far = max(qs, key=lambda z: (z[3], -z[4], z[0])) if qs else min(others, key=lambda z: (z[1], z[0]))
        far_map[day] = far[0]
        gaps.append((near[2] - far[2]) / spot[day] * 100.0)
    qmap = {}
    for i, day in enumerate(full):
        g = gaps[i]
        if g is None:
            continue
        hist = [x for x in gaps[max(0, i - 499): i + 1] if x is not None]
        qmap[day] = sum(1 for x in hist if x <= g) / len(hist)

    slip = fe.SLIPPAGE_PTS
    lead_td = datetime.timedelta(days=fe.ROLL_LEAD_DAYS)
    mrate = rfc.MARGIN_RATE
    cum, fee_total, n_rolls = 0.0, 0.0, 0
    pos, cur_exp, prev_close = None, None, None
    liquidated = False
    vals = []
    for i, day in enumerate(dates):
        if liquidated:
            vals.append((CASH + cum - fee_total) / CASH * 100.0)
            continue
        dd = datetime.date.fromisoformat(day)
        prev_d = dates[i - 1] if i > 0 else day
        if pos is None:
            q = qmap.get(prev_d)
            if q is None:
                q = qmap.get(day)
            pick = (far_map if q is not None and q >= 0.60 else near_map).get(day)
            px = fut.get(pick, {}).get(day) if pick else None
            if pick and px is not None:
                pos, cur_exp, prev_close = pick, meta[pick], px
                fee_total += px * mult * FEE + slip * mult
        else:
            px = fut.get(pos, {}).get(day)
            if px is not None:
                cum += (px - prev_close) * mult
                prev_close = px
                eq = CASH + cum - fee_total
                if eq <= px * mult * mrate or eq <= 0.0:
                    fee_total += px * mult * FEE + slip * mult
                    liquidated = True
                    pos, cur_exp = None, None
                    vals.append((CASH + cum - fee_total) / CASH * 100.0)
                    continue
                if dd >= cur_exp - lead_td:
                    q = qmap.get(prev_d)
                    if q is None:
                        q = qmap.get(day)
                    nxt = (far_map if q is not None and q >= 0.60 else near_map).get(day)
                    npx = fut.get(nxt, {}).get(day) if nxt else None
                    if nxt and nxt != pos and npx is not None:
                        fee_total += (px + npx) * mult * FEE + 2.0 * slip * mult
                        n_rolls += 1
                        pos, cur_exp, prev_close = nxt, meta[nxt], npx
            elif dd >= cur_exp - lead_td:
                q = qmap.get(prev_d)
                if q is None:
                    q = qmap.get(day)
                nxt = (far_map if q is not None and q >= 0.60 else near_map).get(day)
                npx = fut.get(nxt, {}).get(day) if nxt else None
                if nxt and nxt != pos and npx is not None:
                    fee_total += (prev_close + npx) * mult * FEE + 2.0 * slip * mult
                    n_rolls += 1
                    pos, cur_exp, prev_close = nxt, meta[nxt], npx
        vals.append((CASH + cum - fee_total) / CASH * 100.0)
    return vals, fee_total, n_rolls


def build():
    d = rfc.compute(force=True)
    block = rfc.render_block(d)
    html = server._shell("滚期指数据截至 " + d["end"], block, rfc.RF_CSS, active="/dual")
    return d, html


def _audit_page(d, html):
    F = []

    def bad(tag, msg):
        F.append("[%s] %s" % (tag, msg))

    m = re.search(r'<script type="application/json" id="rfData">(.*?)</script>', html, re.S)
    if not m:
        bad("PAGE", "缺 rfData JSON")
        return F
    p = json.loads(m.group(1))
    dates, lines = p.get("d", []), {x.get("key"): x for x in p.get("lines", [])}
    if len(dates) != d["points"] or dates != d["dates"]:
        bad("DATE", "页面日期与结果不一致")
    missing = [k for k in ORDER if k not in lines]
    extra = [k for k in lines if k not in ORDER]
    if missing or extra:
        bad("LINES", "品种线不符 missing=%s extra=%s" % (missing, extra))
        return F

    colors = [lines[k].get("color") for k in ORDER]
    if not all(colors) or len(set(colors)) != 4:
        bad("COLOR", "四色未互异: %s" % colors)
    for k in ORDER:
        if len(lines[k].get("v", [])) != len(dates):
            bad("LEN", "%s 线长与日期不符" % k)
        if abs(lines[k]["v"][-1] - d["lines"][k]["v"][-1]) > 0.01:
            bad("VAL", "%s 末点 != 结果末点" % k)
        start = lines[k]["v"][0]
        if not (99.0 < start < 100.0):
            bad("BASE", "%s 起点 %.3f 不在含首日费的区间 (99,100)" % (k, start))

    for k in ORDER:
        st = _indep_stats(d["lines"][k]["v"], dates)
        if d["lines"][k].get("liquidated"):
            st["calmar"] = None
        expected = dict(st, n_rolls=d["lines"][k]["n_rolls"], fee_total=d["lines"][k]["fee_total"])
        for metric in METRICS:
            shown = _metric_text(html, k, metric)
            if shown is None:
                bad("STATSMISS", "%s 缺指标 %s" % (k, metric))
                continue
            got, want = _num(shown), expected[metric]
            if want is None:
                if shown != "—":
                    bad("STATS", "%s %s 应为 —，页面为 %s" % (k, metric, shown))
                continue
            tol = 0.006 if metric in ("sharpe", "calmar") else 0.6 if metric == "fee_total" else 0.06
            if got is None or abs(got - want) > tol:
                bad("STATS", "%s %s 页面 %s != 独立复算 %.3f" % (k, metric, shown, want))

    for kw in ["永久组合（证券账户）", "滚 IC 腿（期货账户）", "账户分离", "双擎组合", "双擎累计收益"]:
        if kw in html:
            bad("REMOVE", "页面仍有已移除内容: %s" % kw)
    if "滚期指数据截至" not in html:
        bad("TITLE", "页面标题未改为滚期指")
    if "滚期指</a>" not in html:
        bad("NAV", "导航未改为滚期指")
    for b in d.get("blowups", []):
        if b["code"] not in html or b["date"] not in html:
            bad("RISK", "未标注穿仓品种/日期: %s %s" % (b["code"], b["date"]))
    if "main.closest('.rf-panel')" not in html or "window.PMChart" not in html:
        bad("RENDER", "未复用 PMChart 或未从 rf-panel 取色")
    for var in ["--rf-ic:", "--rf-if:", "--rf-ih:", "--rf-im:"]:
        if var not in html:
            bad("RENDER", "缺 CSS 变量定义: %s" % var)
    return F


def _audit_independent(d):
    F = []

    def bad(tag, msg):
        F.append("[%s] %s" % (tag, msg))

    cache = json.load(open(CACHE_PATH, encoding="utf-8"))
    dates = d["dates"]
    end_dt = datetime.date.fromisoformat(dates[-1])

    for k in ORDER:
        # 检查远月季月合约是否已刷新进缓存（防漏抓 2703/2706）
        fut = cache[k]["fut"]
        meta = fe.build_meta(k, fut)
        far_live = [c for c, exp in meta.items()
                    if dates[-1] in fut[c] and (exp - end_dt).days >= 60]
        if not far_live:
            bad("FRESH", "%s 在 %s 缺 60 天以上季月合约报价" % (k, dates[-1]))

        vals, fee_total, n_rolls = _indep_simulate(cache[k], k, dates)
        page_vals = d["lines"][k]["v"]
        worst = max(range(len(dates)), key=lambda i: abs(vals[i] - page_vals[i]))
        if abs(vals[worst] - page_vals[worst]) > 0.02:
            bad("RECALC", "%s 独立复算与页面最大差 %.3f%% @ %s" %
                (k, abs(vals[worst] - page_vals[worst]), dates[worst]))
        if abs(fee_total - d["lines"][k]["fee_total"]) > 0.02:
            bad("FEE", "%s 手续费 %.2f != 页面 %.2f" % (k, fee_total, d["lines"][k]["fee_total"]))
        if n_rolls != d["lines"][k]["n_rolls"]:
            bad("ROLL", "%s 换手 %d != 页面 %d" % (k, n_rolls, d["lines"][k]["n_rolls"]))

        # 无未来函数检验：截断到前 600 点，净值必须与全样本前 600 点完全一致
        cut = min(600, len(dates) - 50)
        vals_cut, _, _ = _indep_simulate(cache[k], k, dates[:cut])
        diff_cut = max(abs(vals_cut[i] - page_vals[i]) for i in range(cut))
        if diff_cut > 1e-6:
            bad("CAUSAL", "%s 截断 %d 点出现未来函数漂移 %.6f" % (k, cut, diff_cut))
    return F


def audit(d, html, deep=True):
    return _audit_page(d, html) + (_audit_independent(d) if deep else [])


if __name__ == "__main__":
    d, html = build()
    F = audit(d, html)
    print("=== 正常审计（滚期指四品种 + 无未来函数 + 活跃季月保鲜） ===")
    if F:
        for f in F:
            print("  FAIL", f)
        print("RESULT: FAIL (%d)" % len(F))
    else:
        print("  RESULT: PASS (0 failures)")

    print("=== 故障注入（可证伪） ===")

    def expect(tag, f):
        hit = [x for x in f if x.startswith("[%s]" % tag)]
        print("  inject %-9s -> %s" % (tag, "RED (ok)" if hit else "STILL GREEN (BAD)"))
        return bool(hit)

    ok = True
    m = re.search(r'(<script type="application/json" id="rfData">)(.*?)(</script>)', html, re.S)
    payload = json.loads(m.group(2))

    def with_payload(p):
        return html[:m.start(2)] + json.dumps(p, ensure_ascii=False, separators=(",", ":")) + html[m.end(2):]

    p1 = copy.deepcopy(payload); p1["lines"][0]["v"][-1] += 15
    ok &= expect("VAL", audit(d, with_payload(p1), deep=False))
    p2 = copy.deepcopy(payload); p2["lines"][1]["color"] = p2["lines"][0]["color"]
    ok &= expect("COLOR", audit(d, with_payload(p2), deep=False))
    p3 = copy.deepcopy(payload); p3["lines"] = [x for x in p3["lines"] if x["key"] != "IM"]
    ok &= expect("LINES", audit(d, with_payload(p3), deep=False))
    p4 = copy.deepcopy(payload)
    for x in p4["lines"]:
        delta = 100.0 - x["v"][0]
        x["v"] = [v + delta for v in x["v"]]
    ok &= expect("BASE", audit(d, with_payload(p4), deep=False))
    h5 = html.replace("<b>滚期指四品种对比</b>", "<b>滚期指四品种对比</b> 双擎组合 ")
    ok &= expect("REMOVE", audit(d, h5, deep=False))
    if d.get("blowups"):
        b0 = d["blowups"][0]
        h6 = html.replace(b0["date"], "2099-01-01")
        ok &= expect("RISK", audit(d, h6, deep=False))
    d7 = copy.deepcopy(d); d7["lines"]["IF"]["v"][-1] += 20
    ok &= expect("RECALC", audit(d7, html))
    d8 = copy.deepcopy(d); d8["lines"]["IC"]["fee_total"] += 500
    ok &= expect("FEE", audit(d8, html))
    d9 = copy.deepcopy(d); d9["lines"]["IH"]["n_rolls"] += 3
    ok &= expect("ROLL", audit(d9, html))
    h10 = html.replace("滚期指数据截至", "双擎数据截至")
    ok &= expect("TITLE", audit(d, h10, deep=False))
    h11 = html.replace("main.closest('.rf-panel')", "document.documentElement")
    ok &= expect("RENDER", audit(d, h11, deep=False))
    h12, n12 = re.subn(r'(data-k="IC" data-m="sharpe"[^>]*>)([^<]+)', r'\g<1>9.99', html, count=1)
    ok &= expect("STATS", audit(d, h12, deep=False)) if n12 else False
    h13, n13 = re.subn(r'<em data-k="IM" data-m="mdd"[^>]*>[^<]*</em>', '', html, count=1)
    ok &= expect("STATSMISS", audit(d, h13, deep=False)) if n13 else False

    print("=== 验证器自证 ===", "PASS" if ok and not F else "FAIL")
    sys.exit(0 if ok and not F else 1)
