#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""国内美元债久期看板一致性闸门：python3 audit_usd_bond.py

纪律（rootcause-guard）：
1. 不调用被审计模块的 _wam/_stance/_direction/_changes 作为证据，全部从 JSON 快照独立复算。
2. 基金清单以 usd_bond_fund_universe.json 为事实源，核对全量覆盖、类别与缺口标注。
3. 页面数值、卡片标签、趋势 payload、来源等级、报告期均逐项核对。
4. 故障注入必须报红；正常审计 0 failures；验证器自身可被证伪。
"""
import copy
import datetime
import html as _html
import json
import os
import re
import sys

PROJ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJ)
import server
import usd_bond_duration_core as ub

HOLD = json.load(open(os.path.join(PROJ, "usd_bond_holdings_raw.json"), encoding="utf-8"))
VIEWS = json.load(open(os.path.join(PROJ, "usd_bond_views.json"), encoding="utf-8"))
UNIVERSE = json.load(open(os.path.join(PROJ, "usd_bond_fund_universe.json"), encoding="utf-8"))
ORDER = tuple(f["code"] for f in UNIVERSE.get("funds", []))
META = {f["code"]: f for f in UNIVERSE.get("funds", [])}
ROWS = {r["fund_code"]: r.get("key_bonds", []) for r in HOLD.get("result", [])}

DATE_TAIL_RE = re.compile(r"(\d{2})\s*/\s*(\d{2})\s*/\s*(\d{4}|\d{2})(?:\s*$|\s)")
DATE_ANY_RE = re.compile(r"(?<!\d)(\d{1,2})\s*/\s*(\d{1,2})\s*/\s*(\d{4}|\d{2})(?!\d)")
FRN_RE = re.compile(r"\bfloat\b|\bflr\b", re.I)

ASSUMED_YTM = 0.045
COUPON_FREQ = 2
DEFAULT_COUPON = 0.045
FRN_DURATION = 0.25
LOW_NAV_COVERAGE = 15.0
SHORT_LEVEL_MAX = 4.5
LONG_LEVEL_MIN = 5.0

SHORT_CHG = ("降低久期", "降低组合久期", "缩短久期", "减小组合久期",
             "下调美元债久期", "下调久期", "压降久期")
LONG_CHG = ("拉长久期", "增加组合久期", "增加了组合久期", "增加久期",
            "加长组合久期", "久期上升", "上调久期", "提高久期")
MID_CHG = ("久期保持平稳", "久期平稳", "久期保持中性")
SHORT_LVL = ("保持克制", "久期方面保持克制", "久期保持克制", "中短久期", "短久期",
             "相对较低", "较低的久期", "较低久期", "中性偏低", "久期偏低",
             "久期略超", "控久期")
LONG_LVL = ("中性偏高", "相对较高的利率敞口", "较高利率敞口")
STANCE_CHG_DIR = {"拉长": 1, "缩短": -1, "平稳": 0}
EX_YEARS = re.compile(r"(?:久期|利率敞口)[^。；;]{0,16}?(\d+(?:\.\d+)?)\s*年")


def _explicit(text):
    t = text or ""
    if "久期" not in t and "利率敞口" not in t:
        return None
    sents = [s.strip() for s in re.split(r"(?<=[。；;])", t)
             if ("久期" in s or "利率敞口" in s)]
    if not sents:
        return None
    blob = "".join(sents)
    hl = [k for k in (LONG_CHG + LONG_LVL) if k in blob]
    hs = [k for k in (SHORT_CHG + SHORT_LVL) if k in blob]
    hm = [k for k in MID_CHG if k in blob]
    my = EX_YEARS.search(blob)
    years = my.group(1) if my else None
    if not (hl or hs or years or hm):
        return None
    return {"level": "偏长" if hl else ("偏短" if hs else "中性"),
            "years": years, "quote": sents[0], "hits": hl + hs + hm}


def _num(s):
    if s is None:
        return None
    t = str(s).replace(",", "").replace("%", "").strip()
    if t in ("", "—", "-"):
        return None
    m = re.search(r"[+-]?\d+(?:\.\d+)?", t)
    return float(m.group()) if m else None


def _nums(s):
    return [float(x) for x in re.findall(r"[+-]?\d+(?:\.\d+)?", str(s or "").replace(",", ""))]


def _clean_bond(s):
    return re.sub(r"\.UNKNOWN$", "", (s or "").strip())


def _match_date(s):
    clean = _clean_bond(s)
    if not clean:
        return None, None
    m = DATE_TAIL_RE.search(clean) or DATE_ANY_RE.search(clean)
    if not m:
        return None, None
    a, b, ys = int(m.group(1)), int(m.group(2)), m.group(3)
    yr = int(ys) + (2000 if len(ys) == 2 else 0)
    for mo, day in (((b, a),) if a > 12 else ((a, b),)):
        try:
            return datetime.date(yr, mo, day), m.start()
        except ValueError:
            pass
    return None, None


def _maturity(name):
    d, _ = _match_date(name)
    return d


def _parse_coupon(text):
    clean = _clean_bond(text)
    if not clean or FRN_RE.search(clean):
        return None
    _, pos = _match_date(clean)
    if pos is None:
        return None
    prefix = clean[:pos].strip()
    m = re.search(r"(?:^|\s)(\d{1,2})\s+(\d)\s*/\s*(\d+)\s*$", prefix)
    if m:
        return (int(m.group(1)) + int(m.group(2)) / int(m.group(3))) / 100.0
    m = re.search(r"(?:^|\s)(\d{1,2}(?:\.\d+)?)\s*$", prefix)
    if m:
        val = float(m.group(1))
        if 0.0 <= val <= 20.0:
            return val / 100.0
    if re.match(r"^B\s*$", prefix):
        return 0.0
    m = re.search(r"[A-Za-z](\d)(\d)\s*/\s*(\d+)\s*$", prefix)
    if m:
        return (int(m.group(1)) + int(m.group(2)) / int(m.group(3))) / 100.0
    m = re.search(r"[A-Za-z](\d{1,2}(?:\.\d+)?)\s*$", prefix)
    if m:
        val = float(m.group(1))
        if 0.0 <= val <= 20.0:
            return val / 100.0
    return None


def _mod_duration(years, coupon=DEFAULT_COUPON, ytm=ASSUMED_YTM, freq=COUPON_FREQ):
    if years <= 0:
        return 0.0
    if coupon == 0.0 or years <= 0.5:
        return years / (1.0 + ytm / freq)
    n_full = int(years * freq)
    rem = years - n_full / freq
    times = [rem + k / freq for k in range(n_full + 1)] if rem > 1e-6 else [
        k / freq for k in range(1, max(1, n_full) + 1)
    ]
    y = ytm / freq
    c = coupon / freq
    pv = mac = 0.0
    for i, t in enumerate(times):
        cf = c + (1.0 if i == len(times) - 1 else 0.0)
        df = (1.0 + y) ** (-t * freq)
        pv += cf * df
        mac += t * cf * df
    return (mac / pv) / (1.0 + y) if pv > 0 else 0.0


def _build_isin_index():
    idx = {}
    for rows in ROWS.values():
        for r in rows or []:
            bc, bn = r.get("bond_code", ""), r.get("bond_name", "")
            mat = _maturity(bn) or _maturity(bc)
            cpn = _parse_coupon(bn)
            if cpn is None:
                cpn = _parse_coupon(bc)
            is_frn = bool(FRN_RE.search(bn or "") or FRN_RE.search(bc or ""))
            if bc and mat:
                if bc not in idx or (idx[bc][1] is None and cpn is not None):
                    idx[bc] = (mat, cpn, is_frn)
    return idx


ISIN_INDEX = _build_isin_index()


def _resolve_bond(r):
    bn, bc = r.get("bond_name", ""), r.get("bond_code", "")
    mat = _maturity(bn) or _maturity(bc)
    cpn = _parse_coupon(bn)
    if cpn is None:
        cpn = _parse_coupon(bc)
    is_frn = bool(FRN_RE.search(bn or "") or FRN_RE.search(bc or ""))
    if mat is None and bc in ISIN_INDEX:
        mat, cpn_fb, frn_fb = ISIN_INDEX[bc]
        if cpn is None:
            cpn = cpn_fb
        is_frn = is_frn or frn_fb
    return mat, cpn, is_frn


def _bond_dur(mat, rd, cpn, is_frn):
    years = (mat - rd).days / 365.25
    if years <= 0:
        return 0.0, 0.0
    dur = min(FRN_DURATION, years) if is_frn else _mod_duration(
        years, cpn if cpn is not None else DEFAULT_COUPON
    )
    return dur, years


def _wam(rows, report_date, allow_matured_zero=False):
    """独立复算重仓券近似修正久期代理、覆盖率与净值覆盖。"""
    if not rows:
        return None, None, {"short": 0.0, "mid": 0.0, "long": 0.0, "nav": 0.0}
    rd = datetime.date(int(report_date[:4]), int(report_date[4:6]), int(report_date[6:8]))
    total = sum(float(r.get("bond_ratio_in_net_value") or 0) for r in rows)
    acc = covered = 0.0
    buckets = {"short": 0.0, "mid": 0.0, "long": 0.0, "nav": 0.0}
    for r in rows:
        w = float(r.get("bond_ratio_in_net_value") or 0)
        mat, cpn, is_frn = _resolve_bond(r)
        if not mat:
            continue
        if mat <= rd:
            if allow_matured_zero:
                covered += w
                buckets["short"] += w
            continue
        dur, _ = _bond_dur(mat, rd, cpn, is_frn)
        acc += w * dur
        covered += w
        buckets["long" if dur > 5 else "short" if dur < 2 else "mid"] += w
    buckets["nav"] = covered
    if covered <= 0:
        return None, 0.0, buckets
    return acc / covered, (covered / total * 100.0 if total else 0.0), buckets


def _stance(text):
    t = text or ""
    if any(k in t for k in SHORT_CHG):
        return "缩短"
    if any(k in t for k in LONG_CHG):
        return "拉长"
    if any(k in t for k in MID_CHG):
        return "平稳"
    if any(k in t for k in SHORT_LVL):
        return "偏短"
    if any(k in t for k in LONG_LVL):
        return "偏长"
    return "未明确"


def _direction(delta):
    if delta is None:
        return "首期", None
    if delta > 0.25:
        return "拉长", 1
    if delta < -0.25:
        return "缩短", -1
    return "持平", 0


def _consistency(stance, wam, active_delta, low_conf=False):
    if stance == "未明确" or wam is None or low_conf:
        return "待确认"
    if stance in STANCE_CHG_DIR:
        _, dd = _direction(active_delta)
        if dd is None:
            return "待确认"
        return "一致" if dd == STANCE_CHG_DIR[stance] else "背离"
    if stance == "偏短":
        return "一致" if wam <= SHORT_LEVEL_MAX else "背离"
    if stance == "偏长":
        return "一致" if wam >= LONG_LEVEL_MIN else "背离"
    return "待确认"


def _is_consecutive_q(prev_p, cur_p):
    if not prev_p or not cur_p:
        return False
    return (int(cur_p[:4]) * 12 + int(cur_p[4:6])) - (int(prev_p[:4]) * 12 + int(prev_p[4:6])) == 3


def _changes(cur, prev):
    def idx(rows):
        out = {}
        for r in rows or []:
            key = r.get("bond_code") or r.get("bond_name")
            if key:
                out[key] = r
        return out

    c, p = idx(cur), idx(prev)
    out = []
    for key, r in c.items():
        w = float(r.get("bond_ratio_in_net_value") or 0)
        if key not in p:
            out.append({"bond": r.get("bond_name", key), "kind": "新增", "diff": w,
                        "cur": w, "prev": 0.0})
            continue
        pw = float(p[key].get("bond_ratio_in_net_value") or 0)
        d = w - pw
        if abs(d) >= 0.05:
            out.append({"bond": r.get("bond_name", key),
                        "kind": "增持" if d > 0 else "减持", "diff": d, "cur": w, "prev": pw})
    for key, r in p.items():
        if key not in c:
            out.append({"bond": r.get("bond_name", key), "kind": "退出",
                        "diff": -float(r.get("bond_ratio_in_net_value") or 0),
                        "cur": 0.0, "prev": float(r.get("bond_ratio_in_net_value") or 0)})
    return sorted(out, key=lambda x: abs(x["diff"]), reverse=True)


def _card_tag(html, code):
    for m in re.finditer(r'<div class="ub-card"([^>]*)>', html):
        attrs = m.group(1)
        mm = re.search(r'data-fund="([^"]+)"', attrs)
        if mm and mm.group(1) == code:
            return attrs
    return None


def _attr(attrs, name):
    if not attrs:
        return None
    m = re.search(r'\b' + re.escape(name) + r'="([^"]*)"', attrs)
    return m.group(1) if m else None


def _kpi(html, name):
    m = re.search(r'<b data-ub-k="' + re.escape(name) + r'"[^>]*>([^<]*)</b>', html)
    return m.group(1).strip() if m else None


def build():
    d = ub.compute()
    block = ub.render_block(d)
    html = server._shell("美元债久期数据截至 " + d["summary"]["latest"],
                         block, ub.UB_CSS, active="/usd-bond")
    return d, html


def audit(d, html):
    F = []

    def bad(tag, msg):
        F.append("[%s] %s" % (tag, msg))

    def close(a, b, tol=0.01):
        if a is None or b is None:
            return a is b
        return abs(float(a) - float(b)) <= tol

    # 事实源与口径
    if HOLD.get("source") != "NeoData mcp__neodata__fund_portfolio":
        bad("SOURCE", "持仓来源不是 NeoData 基金持仓快照")
    if not UNIVERSE.get("source") or not UNIVERSE.get("retrieved_at"):
        bad("STAMP", "基金清单缺少来源或抓取日期")
    if VIEWS.get("report_period") != "2026Q3" or VIEWS.get("report_date") != "20260930":
        bad("PERIOD", "观点报告期与快照不一致")
    if not HOLD.get("retrieved_at") or not VIEWS.get("retrieved_at"):
        bad("STAMP", "快照缺少抓取日期")
    if not ORDER or len(set(ORDER)) != len(ORDER):
        bad("ORDER", "基金清单为空或存在重复代码")
    if set(VIEWS.get("funds", {})) != set(ORDER):
        bad("ORDER", "观点事实源与基金清单覆盖不一致")
    if tuple(d.get("order", ())) != ORDER:
        bad("ORDER", "页面基金顺序与清单事实源不一致")
    # 展示顺序必须是清单的一个排列（不丢不重），且按 WAM 降序、无久期者置末尾。
    disp = tuple(d.get("display_order", ()))
    if sorted(disp) != sorted(ORDER):
        bad("DISP", "展示顺序不是基金清单的完整排列")
    if d["summary"]["latest"] != VIEWS["report_date"]:
        bad("PERIOD", "看板报告期 != 观点报告期")
    if not close(_num(_kpi(html, "latest")), float(VIEWS["report_date"]), 0):
        bad("PERIOD", "页面报告期 KPI 缺失或错误")
    for code in ORDER:
        view = VIEWS.get("funds", {}).get(code, {})
        if not view:
            bad("VIEW", "%s 缺观点事实源" % code)
            continue
        url = view.get("source_url", "")
        if not url.startswith("http") or not view.get("source_level"):
            bad("SOURCE", "%s 来源链接或等级缺失" % code)
        if url and ('href="%s"' % url) not in html and ('href="%s"' % _html.escape(url, quote=True)) not in html:
            bad("SOURCE", "%s 页面缺公告链接" % code)
        if not view.get("source_level", "").startswith("一手公告") \
                and "需核实原文" not in view.get("source_level", ""):
            bad("SOURCE_LEVEL", "%s 非一手来源未标需核实原文" % code)
        if not view.get("source_level", "").startswith("一手公告") \
                and "需核实原文" not in html:
            bad("SOURCE_LEVEL", "%s 页面未显式标注需核实原文" % code)

    all_periods = sorted({r["report_date"] for rows in ROWS.values() for r in rows})
    latest = VIEWS["report_date"]
    if latest not in all_periods:
        bad("PERIOD", "持仓事实源缺最新报告期")
        return F

    expected = {}
    rd_latest = datetime.date(int(latest[:4]), int(latest[4:6]), int(latest[6:8]))
    for code in ORDER:
        rows = ROWS.get(code, [])
        periods = sorted({r["report_date"] for r in rows})
        cur = [r for r in rows if r["report_date"] == latest]
        prev_cand = periods[-2] if len(periods) >= 2 and periods[-1] == latest else None
        prev_p = prev_cand if _is_consecutive_q(prev_cand, latest) else None
        prev = [r for r in rows if r["report_date"] == prev_p] if prev_p else []
        wam, cov, buckets = _wam(cur, latest)
        nav_cov = buckets.get("nav", 0.0)
        low_conf = (wam is not None) and (nav_cov < LOW_NAV_COVERAGE)
        wam_prev, _, _ = _wam(prev, prev_p) if prev_p else (None, None, {})
        wam_prev_rolled, _, _ = _wam(prev, latest, allow_matured_zero=True) if prev_p else (None, None, {})
        delta = wam - wam_prev if wam is not None and wam_prev is not None else None
        active_delta = wam - wam_prev_rolled if wam is not None and wam_prev_rolled is not None else None
        direction, _ = _direction(active_delta)
        stance = _stance(VIEWS["funds"][code].get("view", ""))
        cons = _consistency(stance, wam, active_delta, low_conf=low_conf)
        trend = []
        for p in periods:
            w, _, _ = _wam([r for r in rows if r["report_date"] == p], p)
            if w is not None:
                trend.append((p, w))
        top = sorted(cur, key=lambda r: float(r.get("bond_ratio_in_net_value") or 0),
                     reverse=True)[:5]
        top_exp = []
        for r in top:
            mat, cpn, is_frn = _resolve_bond(r)
            if mat and mat > rd_latest:
                dur, years = _bond_dur(mat, rd_latest, cpn, is_frn)
            else:
                dur, years = None, None
            top_exp.append({"name": r.get("bond_name", ""),
                            "weight": float(r.get("bond_ratio_in_net_value") or 0),
                            "years": years, "dur": dur, "is_frn": is_frn})
        expected[code] = {"wam": wam, "cov": cov, "nav_cov": nav_cov, "low_conf": low_conf,
                          "buckets": buckets, "delta": delta, "active_delta": active_delta,
                          "direction": direction, "stance": stance, "cons": cons,
                          "has_holdings": bool(cur),
                          "parse_gap": bool(cur) and (cov is None or cov <= 0),
                          "trend": trend, "top": top_exp,
                          "changes": _changes(cur, prev)}

        f = d["funds"].get(code)
        if not f:
            bad("FUND", "%s 缺基金结果" % code)
            continue
        if not close(f["wam"], wam):
            bad("WAM", "%s WAM 页面 %.3f != 独立复算 %s" % (
                code, f["wam"] or 0, "—" if wam is None else "%.3f" % wam))
        if not close(f["delta"], delta):
            bad("DELTA", "%s 表观环比 %s != 独立复算 %s" % (code, f["delta"], delta))
        if not close(f.get("active_delta"), active_delta):
            bad("ACTIVE_DELTA", "%s 主动环比 %s != 独立复算 %s" % (code, f.get("active_delta"), active_delta))
        if not close(f["coverage"], cov):
            bad("COV", "%s 重仓覆盖率 %s != 独立复算 %s" % (code, f["coverage"], cov))
        if not close(f.get("nav_coverage"), nav_cov):
            bad("NAV_COV", "%s 净值覆盖率 %s != 独立复算 %s" % (code, f.get("nav_coverage"), nav_cov))
        if bool(f.get("low_confidence")) != low_conf:
            bad("LOW_CONF", "%s 低置信标记与独立复算不一致" % code)
        if f["stance"] != stance:
            bad("STANCE", "%s 观点标签 %s != 原文派生 %s" % (code, f["stance"], stance))
        ex = _explicit(VIEWS["funds"][code].get("view", ""))
        ex_got = f.get("explicit")
        if (ex is None) != (ex_got is None):
            bad("EXPLICIT", "%s 季报久期明示判定与原文不一致" % code)
        elif ex:
            if ex_got.get("level") != ex["level"] or ex_got.get("years") != ex["years"] \
                    or ex_got.get("quote") != ex["quote"]:
                bad("EXPLICIT", "%s 季报久期明示内容 %s != 独立复算 %s" % (code, ex_got, ex))
        if f["direction"] != direction:
            bad("DIR", "%s 持仓方向 %s != 期限派生 %s" % (code, f["direction"], direction))
        if f["consistency"] != cons:
            bad("CONS", "%s 一致性 %s != 独立判定 %s" % (code, f["consistency"], cons))
        if f.get("has_holdings") != expected[code]["has_holdings"]:
            bad("GAP", "%s 持仓标记与事实源不一致" % code)
        if f.get("parse_gap") != expected[code]["parse_gap"]:
            bad("GAP", "%s 期限解析缺口标记与事实源不一致" % code)
        if f.get("name") != META.get(code, {}).get("name", f.get("short", "")):
            bad("NAME", "%s 基金全称与清单不一致" % code)
        if f.get("category") != META.get(code, {}).get("category", ""):
            bad("CATEGORY", "%s 类别与清单不一致" % code)
        if [(x["period"], x["wam"]) for x in f["trend"]] != [(p, round(w, 3)) for p, w in trend]:
            bad("TREND", "%s 趋势序列与独立复算不一致" % code)
        for i, (a, b) in enumerate(zip(f["top"], top_exp)):
            if a["name"] != b["name"] or not close(a["weight"], b["weight"]) \
                    or not close(a["years"], b["years"]) or not close(a.get("dur"), b["dur"]):
                bad("TOP", "%s 第 %d 大重仓不一致" % (code, i + 1))
        for i, (a, b) in enumerate(zip(f["changes"][:4], expected[code]["changes"][:4])):
            if a["kind"] != b["kind"] or not close(a["diff"], b["diff"]):
                bad("CHANGE", "%s 第 %d 项持仓变化不一致" % (code, i + 1))

        attrs = _card_tag(html, code)
        if not attrs:
            bad("CARD", "%s 缺基金卡片" % code)
            continue
        if not close(_num(_attr(attrs, "data-wam")), wam):
            bad("WAM", "%s 卡片 WAM 属性错误" % code)
        if not close(_num(_attr(attrs, "data-delta")), delta):
            bad("DELTA", "%s 卡片环比属性错误" % code)
        if not close(_num(_attr(attrs, "data-active-delta")), active_delta):
            bad("ACTIVE_DELTA", "%s 卡片主动环比属性错误" % code)
        if not close(_num(_attr(attrs, "data-coverage")), cov):
            bad("COV", "%s 卡片覆盖率属性错误" % code)
        if not close(_num(_attr(attrs, "data-nav-coverage")), nav_cov):
            bad("NAV_COV", "%s 卡片净值覆盖率属性错误" % code)
        if _attr(attrs, "data-low-conf") != ("1" if low_conf else "0"):
            bad("LOW_CONF", "%s 卡片低置信标记错误" % code)
        if _attr(attrs, "data-stance") != stance:
            bad("STANCE", "%s 卡片观点标签错误" % code)
        if _attr(attrs, "data-direction") != direction:
            bad("DIR", "%s 卡片持仓标签错误" % code)
        if _attr(attrs, "data-consistency") != cons:
            bad("CONS", "%s 卡片一致性标签错误" % code)
        ex = _explicit(VIEWS["funds"][code].get("view", ""))
        if _attr(attrs, "data-explicit") != (ex["level"] if ex else ""):
            bad("EXPLICIT", "%s 卡片季报明示标记错误" % code)
        if _attr(attrs, "data-name") != META.get(code, {}).get("name", ""):
            bad("NAME", "%s 卡片基金全称错误" % code)
        if _attr(attrs, "data-category") != META.get(code, {}).get("category", ""):
            bad("CATEGORY", "%s 卡片类别错误" % code)
        has_flag = "1" if expected[code]["has_holdings"] else "0"
        gap_flag = "1" if expected[code]["parse_gap"] else "0"
        if _attr(attrs, "data-has-holdings") != has_flag:
            bad("GAP", "%s 卡片持仓标记错误" % code)
        if _attr(attrs, "data-parse-gap") != gap_flag:
            bad("GAP", "%s 卡片期限缺口标记错误" % code)
        if not expected[code]["has_holdings"]:
            if _attr(attrs, "data-wam") not in ("", None) or "持仓数据缺口" not in html:
                bad("GAP", "%s 持仓缺失但页面未明示数据缺口" % code)
        if expected[code]["parse_gap"] and "久期代理不可计算" not in html:
            bad("GAP", "%s 期限缺口未在页面明示" % code)
        if "FOF" in META.get(code, {}).get("category", "").upper() and "非纯债" not in html:
            bad("CATEGORY", "%s FOF 未标注非纯债" % code)
        view_txt = VIEWS["funds"][code].get("view", "")
        if view_txt not in html and _html.escape(view_txt, quote=True) not in html:
            bad("VIEW", "%s 卡片缺报告原文" % code)
        if VIEWS["funds"][code].get("source_level", "") not in html:
            bad("SOURCE_LEVEL", "%s 卡片缺来源等级" % code)

    # 展示顺序独立复算：有久期按 WAM 降序、无久期置末尾，保持清单相对次序。
    disp_exp = sorted(
        ORDER,
        key=lambda c: (expected[c]["wam"] is None,
                       -(expected[c]["wam"] or 0.0), ORDER.index(c)),
    )
    if disp != tuple(disp_exp):
        bad("DISP", "展示顺序未按久期代理降序排列")
    card_seq = tuple(re.findall(r'<div class="ub-card"[^>]*data-fund="([^"]+)"', html))
    if card_seq != tuple(disp_exp):
        bad("DISP", "卡片 DOM 顺序与久期降序不一致")

    # 久期计算方法说明：必须含分步方法、代理声明、阈值与换算天数（均从常量派生）
    for kw in ("久期计算方法", "近似修正久期", "不是</b>基金的精确修正久期",
               "重仓覆盖率", "净值覆盖率", "自然衰减", "按久期代理由长到短"):
        if kw not in html:
            bad("METHOD", "页面缺久期计算方法说明: %s" % kw)
    method_blob = re.search(r'<div class="ub-method">(.*?)</div>', html, re.S)
    if method_blob:
        tb = method_blob.group(1)
        if "/ {:.2f} 天".format(ub.DAYS_PER_YEAR) not in tb:
            bad("METHOD", "方法说明的剩余期限换算天数与核心常量不一致")
        if "±{:.2f} 年".format(ub.DIR_THRESHOLD) not in tb:
            bad("METHOD", "方法说明的持仓方向阈值与核心常量不一致")
        if "基准收益率 {:.1f}%".format(ub.ASSUMED_YTM * 100) not in tb:
            bad("METHOD", "方法说明的基准收益率与核心常量不一致")
        if "上限 {:.2f} 年".format(ub.FRN_DURATION) not in tb:
            bad("METHOD", "方法说明的浮息债久期上限与核心常量不一致")
        if "&lt; {:.1f}%".format(ub.LOW_NAV_COVERAGE) not in tb:
            bad("METHOD", "方法说明的低置信净值覆盖阈值与核心常量不一致")

    # 图表 payload
    m = re.search(r'<script type="application/json" id="ubData">(.*?)</script>', html, re.S)
    if not m:
        bad("PAYLOAD", "缺 ubData JSON")
        return F
    try:
        payload = json.loads(m.group(1))
    except Exception as e:
        bad("PAYLOAD", "ubData 解析失败: %s" % e)
        return F
    labels = ["-".join([p[:4], p[4:6]]) for p in all_periods]
    if payload.get("p") != labels:
        bad("PAYLOAD", "图表横轴与报告期不一致")
    series = {x.get("key"): x.get("v", []) for x in payload.get("s", [])}
    for code in ORDER:
        exp_map = {p: w for p, w in expected[code]["trend"]}
        if not exp_map:
            continue
        vals = series.get(code)
        if vals is None or len(vals) != len(labels):
            bad("PAYLOAD", "%s 图表序列缺失或长度错误" % code)
            continue
        for i, p in enumerate(all_periods):
            want = exp_map.get(p)
            if want is None:
                if vals[i] is not None:
                    bad("PAYLOAD", "%s %s 不应有曲线值" % (code, p))
            elif not close(vals[i], round(want, 3)):
                bad("TREND", "%s %s 图表值 != 独立复算" % (code, p))

    # 汇总 KPI：全部由独立复算结果派生（仅高置信样本计入均值）
    has_rows = [e for e in expected.values() if e["has_holdings"]]
    valid = [e for e in expected.values() if e["wam"] is not None]
    high_conf = [e for e in valid if not e["low_conf"]]
    pool = high_conf or valid
    act_deltas = [e["active_delta"] for e in pool if e["active_delta"] is not None]
    sum_exp = {
        "total": len(ORDER),
        "with_holdings": len(has_rows),
        "with_wam": len(valid),
        "high_conf": len(high_conf),
        "avg_wam": sum(e["wam"] for e in pool) / len(pool) if pool else None,
        "avg_delta": sum(act_deltas) / len(act_deltas) if act_deltas else None,
        "lengthen": sum(1 for e in valid if e["direction"] == "拉长"),
        "shorten": sum(1 for e in valid if e["direction"] == "缩短"),
        "aligned": sum(1 for e in valid if e["cons"] == "一致"),
        "explicit": sum(1 for c in ORDER if _explicit(VIEWS["funds"][c].get("view", ""))),
    }
    for k, v in sum_exp.items():
        if k in d["summary"] and not close(d["summary"][k], v, 0.02):
            bad("SUMMARY", "结果汇总 %s 错误" % k)
    total_kpi = _kpi(html, "total")
    if not total_kpi or _nums(total_kpi)[:3] != [
            sum_exp["total"], sum_exp["with_holdings"], sum_exp["with_wam"]]:
        bad("KPI", "页面样本 KPI 错误")
    for k in ("avg_wam", "avg_delta", "aligned", "explicit"):
        if not close(_num(_kpi(html, k)), sum_exp[k], 0.02):
            bad("KPI", "页面 %s KPI 错误" % k)
    lr = _kpi(html, "lengthen")
    if not lr or _nums(lr) != [sum_exp["lengthen"], sum_exp["shorten"]]:
        bad("KPI", "页面拉长/缩短 KPI 错误")

    # 结构与风险披露
    for kw in ("美元债久期数据截至", "久期代理", "不是基金披露的精确修正久期",
               "重仓覆盖", "净值覆盖", "免责声明", "利率风险、信用风险与人民币汇率风险",
               "公告原文", "披露有滞后", "监控清单", "非纯债"):
        if kw not in html:
            bad("RISK", "页面缺必要披露: %s" % kw)
    if 'data-page="/usd-bond" class="on"' not in html:
        bad("NAV", "导航未高亮美元债久期页")
    for stamp in (HOLD.get("retrieved_at", ""), VIEWS.get("retrieved_at", ""),
                  UNIVERSE.get("retrieved_at", "")):
        if stamp and stamp not in html:
            bad("STAMP", "页面缺快照抓取日期 %s" % stamp)
    if UNIVERSE.get("note", "") and UNIVERSE["note"] not in html:
        bad("STAMP", "页面缺基金清单口径说明")
    if "--ub-24:" not in html:
        bad("COLOR", "页面色板未覆盖完整基金清单")
    # 季报明示久期：有明示的基金必须有醒目徽章，注明方向并可引用原文摘录
    n_badges = len(re.findall(r'<div class="ub-explicit ', html))
    if n_badges != sum_exp["explicit"]:
        bad("EXPLICIT", "季报明示徽章数 %d != 明示基金数 %d" % (n_badges, sum_exp["explicit"]))
    if "季报明示久期" not in html:
        bad("EXPLICIT", "页面缺季报明示久期说明")
    # 逐卡核对徽章文字，避免"同类方向仍存在"导致替换一只后仍绿灯
    card_blocks = re.findall(r'<div class="ub-card".*?(?=<div class="ub-card"|</section>)', html, re.S)
    by_fund_html = {}
    for blk in card_blocks:
        mm = re.search(r'data-fund="([^"]+)"', blk)
        if mm:
            by_fund_html[mm.group(1)] = blk
    for code in ORDER:
        ex = _explicit(VIEWS["funds"][code].get("view", ""))
        blk = by_fund_html.get(code, "")
        if ex and ("★ 季报明示久期：{}".format(ex["level"])) not in blk:
            bad("EXPLICIT", "%s 卡片缺明示方向徽章" % code)

    if "ubCanvas" not in html or "ubChartWrap" not in html or "ubTableWrap" not in html:
        bad("CHART", "图表/数据表切换控件缺失")
    if "closest('.ub-panel')" not in html:
        bad("RENDER", "趋势图取色未从 ub-panel 宿主读取")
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

    def expect(tag, out):
        hit = [x for x in out if x.startswith("[%s]" % tag)]
        print("  inject %-12s -> %s" % (tag, "RED (ok)" if hit else "STILL GREEN (BAD)"))
        return bool(hit)

    ok = True
    first = next(c for c in ORDER if d["funds"][c]["wam"] is not None)

    x1 = copy.deepcopy(d); x1["funds"][first]["wam"] += 1
    ok &= expect("WAM", audit(x1, html))

    h2, n2 = re.subn(r'(data-fund="%s"[^>]*data-wam=")([^"]*)' % first,
                     r'\g<1>99.99', html, count=1)
    ok &= expect("WAM", audit(d, h2)) if n2 else False

    m = re.search(r'(<script type="application/json" id="ubData">)(.*?)(</script>)', html, re.S)
    payload = json.loads(m.group(2))
    p3 = copy.deepcopy(payload)
    si = next(i for i, s in enumerate(p3["s"]) if any(v is not None for v in s["v"]))
    vi = next(i for i, v in enumerate(p3["s"][si]["v"]) if v is not None)
    p3["s"][si]["v"][vi] += 1
    h3 = html[:m.start(2)] + json.dumps(p3, ensure_ascii=False, separators=(",", ":")) + html[m.end(2):]
    ok &= expect("TREND", audit(d, h3))

    stance_code = next(c for c in ORDER if d["funds"][c]["stance"] != "缩短")
    h4, n4 = re.subn(r'(data-fund="%s"[^>]*?data-stance=")[^"]*"' % stance_code,
                     r'\g<1>缩短"', html, count=1)
    ok &= expect("STANCE", audit(d, h4)) if n4 else False

    h5, n5 = re.subn(r'(data-fund="%s"[^>]*?data-coverage=")[^"]*"' % first,
                     r'\g<1>1.23"', html, count=1)
    ok &= expect("COV", audit(d, h5)) if n5 else False

    h6, n6 = re.subn(r'(<b data-ub-k="aligned"[^>]*>)[^<]*',
                     r'\g<1>99 只', html, count=1)
    ok &= expect("KPI", audit(d, h6)) if n6 else False

    nonfirst = next(c for c in ORDER
                    if not VIEWS["funds"][c]["source_level"].startswith("一手公告"))
    url = VIEWS["funds"][nonfirst]["source_url"]
    h7 = html.replace('href="%s"' % _html.escape(url, quote=True), 'href="#"', 1)
    if h7 == html:
        h7 = html.replace('href="%s"' % url, 'href="#"', 1)
    ok &= expect("SOURCE", audit(d, h7))

    h8 = html.replace("免责声明", "说明", 1)
    ok &= expect("RISK", audit(d, h8))

    dir_code = next(c for c in ORDER if d["funds"][c]["wam"] is not None and d["funds"][c]["direction"] != "持平")
    x9 = copy.deepcopy(d); x9["funds"][dir_code]["direction"] = "持平"
    ok &= expect("DIR", audit(x9, html))

    cons_code = next(c for c in ORDER if d["funds"][c]["consistency"] != "一致")
    x10 = copy.deepcopy(d); x10["funds"][cons_code]["consistency"] = "一致"
    ok &= expect("CONS", audit(x10, html))

    h11 = html.replace('data-page="/usd-bond" class="on"', 'data-page="/usd-bond"', 1)
    ok &= expect("NAV", audit(d, h11))

    h12 = html.replace("需核实原文", "转载来源")
    ok &= expect("SOURCE_LEVEL", audit(d, h12)) if "需核实原文" in html else False

    x13 = copy.deepcopy(d); x13["funds"][first]["top"][0]["weight"] += 2
    ok &= expect("TOP", audit(x13, html))

    x14 = copy.deepcopy(d); x14["order"] = tuple(c for c in ORDER if c != first)
    ok &= expect("ORDER", audit(x14, html))

    fof_code = next(c for c in ORDER if "FOF" in META[c]["category"].upper())
    h15, n15 = re.subn(r'(data-fund="%s"[^>]*?data-category=")[^"]*"' % fof_code,
                       r'\g<1>QDII债券"', html, count=1)
    ok &= expect("CATEGORY", audit(d, h15)) if n15 else False

    gap_code = next(c for c in ORDER if d["funds"][c]["parse_gap"])
    h16, n16 = re.subn(r'(data-fund="%s"[^>]*?data-parse-gap=")1"' % gap_code,
                       r'\g<1>0"', html, count=1)
    ok &= expect("GAP", audit(d, h16)) if n16 else False

    h17 = html.replace(UNIVERSE["retrieved_at"], "2000-01-01")
    ok &= expect("STAMP", audit(d, h17)) if UNIVERSE["retrieved_at"] in html else False

    x18 = copy.deepcopy(d); x18["summary"]["with_wam"] += 1
    ok &= expect("SUMMARY", audit(x18, html))

    h19 = html.replace("--ub-24:", "--ub-99:")
    ok &= expect("COLOR", audit(d, h19)) if "--ub-24:" in html else False

    # 展示顺序被打乱（首两张对调）必须报红
    x20 = copy.deepcopy(d)
    x20["display_order"] = list(x20["display_order"])
    x20["display_order"][0], x20["display_order"][1] = x20["display_order"][1], x20["display_order"][0]
    ok &= expect("DISP", audit(x20, html))

    # 卡片 DOM 顺序被打乱（交换两张卡的 data-fund）必须报红
    c0, c1 = d["display_order"][0], d["display_order"][1]
    h21 = html.replace('data-fund="%s"' % c0, 'data-fund="__TMP__"', 1) \
              .replace('data-fund="%s"' % c1, 'data-fund="%s"' % c0, 1) \
              .replace('data-fund="__TMP__"', 'data-fund="%s"' % c1, 1)
    ok &= expect("DISP", audit(d, h21)) if c0 in html and c1 in html else False

    # 删除方法说明板块必须报红
    h22 = re.sub(r'<div class="ub-method">.*?</div>', '', html, count=1, flags=re.S)
    ok &= expect("METHOD", audit(d, h22)) if h22 != html else False

    # 篡改方法说明里的换算天数 / 方向阈值必须报红
    h23 = html.replace("/ {:.2f} 天".format(ub.DAYS_PER_YEAR), "/ 300.00 天", 1)
    ok &= expect("METHOD", audit(d, h23))
    # 阈值前带 ±，天数体 365.25 也含 0.25 子串，须带符号精确替换
    h24 = html.replace("±{:.2f} 年".format(ub.DIR_THRESHOLD), "±9.99 年", 1)
    ok &= expect("METHOD", audit(d, h24))

    # 季报明示：改结果字段 / 卡片标记 / 徽章方向 / KPI 计数均须报红
    ex_code = next(c for c in ORDER if d["funds"][c]["explicit"])
    x25 = copy.deepcopy(d); x25["funds"][ex_code]["explicit"] = None
    ok &= expect("EXPLICIT", audit(x25, html))
    h26, n26 = re.subn(r'(data-fund="%s"[^>]*?data-explicit=")[^"]*"' % ex_code,
                       r'\g<1>"', html, count=1)
    ok &= expect("EXPLICIT", audit(d, h26)) if n26 else False
    ex_level = d["funds"][ex_code]["explicit"]["level"]
    h27 = html.replace("★ 季报明示久期：{}".format(ex_level), "季报观点：{}".format(ex_level), 1)
    ok &= expect("EXPLICIT", audit(d, h27))
    h28, n28 = re.subn(r'(data-ub-k="explicit"[^>]*>)[^<]*',
                       r'\g<1>99 只', html, count=1)
    ok &= expect("KPI", audit(d, h28)) if n28 else False

    # 新增口径故障注入：主动环比 / 净值覆盖 / 低置信标记 / 方法说明关键常量
    x29 = copy.deepcopy(d); x29["funds"][first]["active_delta"] += 1
    ok &= expect("ACTIVE_DELTA", audit(x29, html))
    h30, n30 = re.subn(r'(data-fund="%s"[^>]*?data-nav-coverage=")[^"]*"' % first,
                       r'\g<1>1.23"', html, count=1)
    ok &= expect("NAV_COV", audit(d, h30)) if n30 else False
    h31, n31 = re.subn(r'(data-fund="%s"[^>]*?data-low-conf=")[01]"' % first,
                       lambda m: m.group(1) + ("0" if m.group(0).endswith('1"') else "1") + '"',
                       html, count=1)
    ok &= expect("LOW_CONF", audit(d, h31)) if n31 else False
    h32 = html.replace("基准收益率 {:.1f}%".format(ub.ASSUMED_YTM * 100), "基准收益率 99.9%", 1)
    ok &= expect("METHOD", audit(d, h32))
    h33 = html.replace("上限 {:.2f} 年".format(ub.FRN_DURATION), "上限 9.99 年", 1)
    ok &= expect("METHOD", audit(d, h33))
    h34 = html.replace("&lt; {:.1f}%".format(ub.LOW_NAV_COVERAGE), "&lt; 99.9%", 1)
    ok &= expect("METHOD", audit(d, h34))

    print("=== 验证器自证 ===", "PASS" if ok and not F else "FAIL")
    sys.exit(0 if ok and not F else 1)
