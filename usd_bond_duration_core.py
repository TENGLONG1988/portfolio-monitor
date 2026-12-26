# -*- coding: utf-8 -*-
"""国内美元债基金久期监测看板。

事实源：
- 监控清单：usd_bond_fund_universe.json（用户图片基金 + 原样本增量保留项）。
- 持仓：NeoData mcp__neodata__fund_portfolio 快照 usd_bond_holdings_raw.json（定期报告口径）。
- 基金经理观点：2026 年三季报公告原文/PDF，摘录存于 usd_bond_views.json。

口径纪律（rootcause-guard）：
1. 所有数值从上述快照派生，不在代码中写死久期/涨跌幅/结论。
2. 「久期代理」是基于重仓债券简称/代码解析到期日与票面利率、在统一基准收益率假设下计算的近似修正久期
   （浮息债按重置久期上限计，无到期日债券剔除），同时披露重仓覆盖率与占基金净值覆盖率。
3. 观点标签由原文关键词规则派生，区分方向变化陈述与久期水平陈述，不预先给个基贴标签。
4. 观点与持仓窗口均为 2026Q3（截至 2026-09-30），来源与发布日期逐条可追溯。
5. fail-closed：快照缺失或报告期不一致时不产出，不沿用旧数据冒充最新。
"""
import datetime
import html as _html
import json
import os
import re
import statistics
import threading

from cache_io import TTLCache

_BASE = os.path.dirname(os.path.abspath(__file__))
HOLDINGS_FILE = os.path.join(_BASE, "usd_bond_holdings_raw.json")
VIEWS_FILE = os.path.join(_BASE, "usd_bond_views.json")
UNIVERSE_FILE = os.path.join(_BASE, "usd_bond_fund_universe.json")

with open(UNIVERSE_FILE, encoding="utf-8") as _f:
    UNIVERSE = json.load(_f)
FUNDS = UNIVERSE.get("funds", [])
ORDER = [f["code"] for f in FUNDS]
META = {f["code"]: f for f in FUNDS}

# 尾部日期优先（适配 glued 格式如 FRESHK57/803/05/28）及四位年份优先（\d{4}|\d{2}）
_DATE_TAIL_RE = re.compile(r"(\d{2})\s*/\s*(\d{2})\s*/\s*(\d{4}|\d{2})(?:\s*$|\s)")
_DATE_ANY_RE = re.compile(r"(?<!\d)(\d{1,2})\s*/\s*(\d{1,2})\s*/\s*(\d{4}|\d{2})(?!\d)")
_FRN_RE = re.compile(r"\bfloat\b|\bflr\b", re.I)

DAYS_PER_YEAR = 365.25          # 剩余年数换算（闰年平均）
DIR_THRESHOLD = 0.25            # 主动调仓方向判定阈值（年）；说明文字与计算共用
ASSUMED_YTM = 0.045             # 近似修正久期基准收益率假设（4.5%）
COUPON_FREQ = 2                 # 美元债惯例半年付息
DEFAULT_COUPON = 0.045          # 固息债未解析出票息时的默认平价票息（4.5%）
FRN_DURATION = 0.25             # 浮息债重置久期上限（年）
LOW_NAV_COVERAGE = 15.0         # 占基金净值可解析覆盖率低于 15.0% 标为低置信
SHORT_LEVEL_MAX = 4.5           # 水平型观点「偏短」核对上限（年）
LONG_LEVEL_MIN = 5.0            # 水平型观点「偏长」核对下限（年）


def _clean_bond_str(s):
    return re.sub(r"\.UNKNOWN$", "", (s or "").strip())


def _match_date(s):
    clean = _clean_bond_str(s)
    if not clean:
        return None, None
    m = _DATE_TAIL_RE.search(clean) or _DATE_ANY_RE.search(clean)
    if not m:
        return None, None
    a, b, yr_s = int(m.group(1)), int(m.group(2)), m.group(3)
    yr = int(yr_s) + (2000 if len(yr_s) == 2 else 0)
    # 美债常规 MM/DD/YY(YY)；若首位 > 12（如 31/03/2028）则按 DD/MM 兜底
    pairs = ((b, a),) if a > 12 else ((a, b),)
    for mo, day in pairs:
        try:
            return datetime.date(yr, mo, day), m.start()
        except ValueError:
            pass
    return None, None


def _maturity(name):
    """从债券简称或代码解析到期日；无到期日（PERP 等）返回 None。"""
    d, _ = _match_date(name)
    return d


def _parse_coupon(text):
    """从含到期日的债券简称/代码提取年化票面利率（小数）；浮息债或纯 ISIN 返回 None。"""
    clean = _clean_bond_str(text)
    if not clean or _FRN_RE.search(clean):
        return None
    _, pos = _match_date(clean)
    if pos is None:
        return None
    prefix = clean[:pos].strip()
    # 带空格的分数票息（如 "T 4 5/8" / "T 0 1/2"）
    m = re.search(r"(?:^|\s)(\d{1,2})\s+(\d)\s*/\s*(\d+)\s*$", prefix)
    if m:
        return (int(m.group(1)) + int(m.group(2)) / int(m.group(3))) / 100.0
    # 带空格的小数/整数票息（如 "HKIQCL 5.4" / "T 5"）
    m = re.search(r"(?:^|\s)(\d{1,2}(?:\.\d+)?)\s*$", prefix)
    if m:
        val = float(m.group(1))
        if 0.0 <= val <= 20.0:
            return val / 100.0
    # 国库券简写（如 "B 10/20/26"）按零息处理
    if re.match(r"^B\s*$", prefix):
        return 0.0
    # 粘贴在 ticker 尾部的代码格式（如 "T45/8"、"FRESHK57/8"、"CPDEV6.8"、"MEITUA0"）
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
    """按现金流现值加权计算近似修正久期（年）。"""
    if years <= 0:
        return 0.0
    if coupon == 0.0 or years <= 0.5:
        return years / (1.0 + ytm / freq)
    n_full = int(years * freq)
    rem = years - n_full / freq
    if rem > 1e-6:
        times = [rem + k / freq for k in range(n_full + 1)]
    else:
        times = [k / freq for k in range(1, max(1, n_full) + 1)]
    y = ytm / freq
    c = coupon / freq
    pv, mac = 0.0, 0.0
    for i, t in enumerate(times):
        cf = c + (1.0 if i == len(times) - 1 else 0.0)
        df = (1.0 + y) ** (-t * freq)
        pv += cf * df
        mac += t * cf * df
    if pv <= 0:
        return 0.0
    return (mac / pv) / (1.0 + y)


def _build_isin_index(rows_by_fund):
    """全快照 ISIN/代码交叉索引，补全仅写发行人名的重仓券（如 Us Treasury N/B）。"""
    idx = {}
    for rows in rows_by_fund.values():
        for r in rows or []:
            bc = r.get("bond_code", "")
            bn = r.get("bond_name", "")
            mat = _maturity(bn) or _maturity(bc)
            cpn = _parse_coupon(bn)
            if cpn is None:
                cpn = _parse_coupon(bc)
            is_frn = bool(_FRN_RE.search(bn or "") or _FRN_RE.search(bc or ""))
            if bc and mat:
                if bc not in idx or (idx[bc][1] is None and cpn is not None):
                    idx[bc] = (mat, cpn, is_frn)
    return idx


def _resolve_bond(row, isin_index=None):
    """单券解析：bond_name -> bond_code -> 快照同代码交叉回填。"""
    bn = row.get("bond_name", "")
    bc = row.get("bond_code", "")
    mat = _maturity(bn) or _maturity(bc)
    cpn = _parse_coupon(bn)
    if cpn is None:
        cpn = _parse_coupon(bc)
    is_frn = bool(_FRN_RE.search(bn or "") or _FRN_RE.search(bc or ""))
    if mat is None and isin_index and bc in isin_index:
        mat, cpn_fb, frn_fb = isin_index[bc]
        if cpn is None:
            cpn = cpn_fb
        is_frn = is_frn or frn_fb
    return mat, cpn, is_frn


def _bond_duration(mat, rd, cpn, is_frn):
    years = (mat - rd).days / DAYS_PER_YEAR
    if years <= 0:
        return 0.0, 0.0
    dur = min(FRN_DURATION, years) if is_frn else _mod_duration(
        years, cpn if cpn is not None else DEFAULT_COUPON
    )
    return dur, years


def _wam(rows, report_date, isin_index=None, allow_matured_zero=False):
    """重仓券近似修正久期代理（年）、重仓内覆盖率与期限桶分布。

    allow_matured_zero=True 用于计算上期持仓自然衰减到本期的反事实久期：
    上期持有但已在本期前到期的债券按 0 久期（到期现金）计入，防止分母缩水产生伪信号。
    """
    if not rows:
        return None, None, {"short": 0.0, "mid": 0.0, "long": 0.0, "nav": 0.0}
    rd = datetime.date(int(report_date[:4]), int(report_date[4:6]), int(report_date[6:8]))
    total = sum(float(r.get("bond_ratio_in_net_value") or 0) for r in rows)
    buckets = {"short": 0.0, "mid": 0.0, "long": 0.0, "nav": 0.0}
    acc, covered = 0.0, 0.0
    for r in rows:
        w = float(r.get("bond_ratio_in_net_value") or 0)
        mat, cpn, is_frn = _resolve_bond(r, isin_index)
        if not mat:
            continue
        if mat <= rd:
            if allow_matured_zero:
                covered += w
                buckets["short"] += w
            continue
        dur, _ = _bond_duration(mat, rd, cpn, is_frn)
        acc += w * dur
        covered += w
        buckets["long" if dur > 5 else "short" if dur < 2 else "mid"] += w
    buckets["nav"] = covered
    if covered <= 0:
        return None, 0.0, buckets
    return acc / covered, covered / total * 100.0 if total else 0.0, buckets


# 方向变化陈述关键词 vs 久期水平陈述关键词（_stance 与 _explicit_duration 共用）
_SHORT_CHG = ("降低久期", "降低组合久期", "缩短久期", "减小组合久期",
              "下调美元债久期", "下调久期", "压降久期")
_LONG_CHG = ("拉长久期", "增加组合久期", "增加了组合久期", "增加久期",
             "加长组合久期", "久期上升", "上调久期", "提高久期")
_MID_CHG = ("久期保持平稳", "久期平稳", "久期保持中性")

_SHORT_LVL = ("保持克制", "久期方面保持克制", "久期保持克制", "中短久期", "短久期",
              "相对较低", "较低的久期", "较低久期", "中性偏低", "久期偏低",
              "久期略超", "控久期")
_LONG_LVL = ("中性偏高", "相对较高的利率敞口", "较高利率敞口")


def _stance(text):
    """从原文关键词派生久期立场，区分「变化陈述」与「水平陈述」。"""
    t = text or ""
    if any(k in t for k in _SHORT_CHG):
        return "缩短"
    if any(k in t for k in _LONG_CHG):
        return "拉长"
    if any(k in t for k in _MID_CHG):
        return "平稳"
    if any(k in t for k in _SHORT_LVL):
        return "偏短"
    if any(k in t for k in _LONG_LVL):
        return "偏长"
    return "未明确"


_STANCE_CHG_DIR = {"拉长": 1, "缩短": -1, "平稳": 0}
_YEARS_RE = re.compile(r"(?:久期|利率敞口)[^。；;]{0,16}?(\d+(?:\.\d+)?)\s*年")


def _explicit_duration(text):
    """从季报原文抽取基金经理明确说出的久期或利率敞口表述；未明示返回 None。"""
    t = text or ""
    if "久期" not in t and "利率敞口" not in t:
        return None
    sents = [s.strip() for s in re.split(r"(?<=[。；;])", t)
             if ("久期" in s or "利率敞口" in s)]
    if not sents:
        return None
    blob = "".join(sents)
    hit_long = [k for k in (_LONG_CHG + _LONG_LVL) if k in blob]
    hit_short = [k for k in (_SHORT_CHG + _SHORT_LVL) if k in blob]
    hit_mid = [k for k in _MID_CHG if k in blob]
    my = _YEARS_RE.search(blob)
    years = my.group(1) if my else None
    if not (hit_long or hit_short or years or hit_mid):
        return None
    level = "偏长" if hit_long else ("偏短" if hit_short else "中性")
    return {"level": level, "years": years,
            "quote": sents[0], "hits": hit_long + hit_short + hit_mid}


def _direction(delta):
    if delta is None:
        return "首期", None
    if delta > DIR_THRESHOLD:
        return "拉长", 1
    if delta < -DIR_THRESHOLD:
        return "缩短", -1
    return "持平", 0


def _consistency(stance, wam, active_delta, low_confidence=False):
    """一致性判定：变化陈述核对扣衰减主动变化，水平陈述核对当期久期代理。"""
    if stance == "未明确" or wam is None or low_confidence:
        return "待确认"
    if stance in _STANCE_CHG_DIR:
        _, ddir = _direction(active_delta)
        if ddir is None:
            return "待确认"
        return "一致" if ddir == _STANCE_CHG_DIR[stance] else "背离"
    if stance == "偏短":
        return "一致" if wam <= SHORT_LEVEL_MAX else "背离"
    if stance == "偏长":
        return "一致" if wam >= LONG_LEVEL_MIN else "背离"
    return "待确认"


def _changes(cur, prev):
    def index(rows):
        out = {}
        for r in rows or []:
            key = r.get("bond_code") or r.get("bond_name")
            if key:
                out[key] = r
        return out

    c, p = index(cur), index(prev or [])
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


def load():
    with open(HOLDINGS_FILE, encoding="utf-8") as f:
        raw = json.load(f)
    with open(VIEWS_FILE, encoding="utf-8") as f:
        views = json.load(f)
    if raw.get("source") != "NeoData mcp__neodata__fund_portfolio":
        return None
    rows_by_fund = {r["fund_code"]: r.get("key_bonds", []) for r in raw["result"]}
    meta = {"source_holdings": raw.get("source", ""),
            "holdings_retrieved_at": raw.get("retrieved_at", ""),
            "source_views": views.get("note", ""),
            "views_retrieved_at": views.get("retrieved_at", ""),
            "source_universe": UNIVERSE.get("source", ""),
            "universe_retrieved_at": UNIVERSE.get("retrieved_at", ""),
            "universe_note": UNIVERSE.get("note", "")}
    return rows_by_fund, views, meta


def _is_consecutive_quarter(prev_p, cur_p):
    if not prev_p or not cur_p:
        return False
    py, pm = int(prev_p[:4]), int(prev_p[4:6])
    cy, cm = int(cur_p[:4]), int(cur_p[4:6])
    return (cy * 12 + cm) - (py * 12 + pm) == 3


_CACHE = TTLCache(ttl=1800)
_SNAP_LOCK = threading.Lock()
_SNAP_SIG = None


def _snap_sig():
    return tuple(os.path.getmtime(p) for p in (HOLDINGS_FILE, VIEWS_FILE, UNIVERSE_FILE))


def compute(force=False):
    global _SNAP_SIG
    sig = _snap_sig()
    with _SNAP_LOCK:
        if sig != _SNAP_SIG:
            _CACHE.clear()
            _SNAP_SIG = sig
    return _CACHE.get_or_compute(_compute_uncached, force=force)


def _compute_uncached():
    got = load()
    if not got:
        return None
    rows_by_fund, views, meta = got
    if views.get("report_period") != "2026Q3" or views.get("report_date") != "20260930":
        return None
    if not meta["holdings_retrieved_at"] or not meta["views_retrieved_at"]:
        return None
    if not meta["source_universe"] or not meta["universe_retrieved_at"]:
        return None
    if not ORDER or len(set(ORDER)) != len(ORDER):
        return None
    if set(views.get("funds", {})) != set(ORDER):
        return None
    if not any(rows_by_fund.get(code) for code in ORDER):
        return None

    isin_index = _build_isin_index(rows_by_fund)
    funds = {}
    periods_all = sorted({r["report_date"] for rows in rows_by_fund.values() for r in rows})
    latest = periods_all[-1]
    if latest != views["report_date"]:
        return None
    rd_latest = datetime.date(int(latest[:4]), int(latest[4:6]), int(latest[6:8]))

    for f in FUNDS:
        code = f["code"]
        rows = rows_by_fund.get(code, [])
        periods = sorted({r["report_date"] for r in rows})
        cur_rows = [r for r in rows if r["report_date"] == latest]
        prev_cand = periods[-2] if len(periods) >= 2 and periods[-1] == latest else None
        prev_period = prev_cand if _is_consecutive_quarter(prev_cand, latest) else None
        prev_rows = [r for r in rows if r["report_date"] == prev_period] if prev_period else []

        wam, coverage, buckets = _wam(cur_rows, latest, isin_index=isin_index)
        nav_coverage = buckets.get("nav", 0.0)
        low_confidence = (wam is not None) and (nav_coverage < LOW_NAV_COVERAGE)

        wam_prev, _, _ = _wam(prev_rows, prev_period, isin_index=isin_index) if prev_period else (None, None, {})
        wam_prev_rolled, _, _ = (
            _wam(prev_rows, latest, isin_index=isin_index, allow_matured_zero=True)
            if prev_period else (None, None, {})
        )
        delta = wam - wam_prev if wam is not None and wam_prev is not None else None
        active_delta = (
            wam - wam_prev_rolled if wam is not None and wam_prev_rolled is not None else None
        )
        direction, _ = _direction(active_delta)
        view = views["funds"].get(code, {})
        stance = _stance(view.get("view", ""))
        explicit = _explicit_duration(view.get("view", ""))
        consistency = _consistency(stance, wam, active_delta, low_confidence=low_confidence)

        trend = []
        for p in periods:
            pr = [r for r in rows if r["report_date"] == p]
            w, _, _ = _wam(pr, p, isin_index=isin_index)
            if w is not None:
                trend.append({"period": p, "wam": round(w, 3)})

        top_rows = sorted(
            cur_rows,
            key=lambda r: float(r.get("bond_ratio_in_net_value") or 0),
            reverse=True,
        )[:5]
        top = []
        for r in top_rows:
            mat, cpn, is_frn = _resolve_bond(r, isin_index)
            if mat and mat > rd_latest:
                dur, years = _bond_duration(mat, rd_latest, cpn, is_frn)
                dur_r, years_r = round(dur, 2), round(years, 2)
            else:
                dur_r, years_r = None, None
            top.append({
                "name": r.get("bond_name", ""),
                "code": r.get("bond_code", ""),
                "weight": float(r.get("bond_ratio_in_net_value") or 0),
                "years": years_r,
                "dur": dur_r,
                "is_frn": is_frn,
            })

        funds[code] = {
            "code": code, "short": f["short"], "name": f.get("name", f["short"]),
            "manager": f["manager"], "company": f["company"],
            "currency": f["currency"], "category": f.get("category", ""),
            "aum": f.get("aum"), "color": f["color"],
            "wam": wam, "wam_prev": wam_prev, "wam_prev_rolled": wam_prev_rolled,
            "delta": delta, "active_delta": active_delta,
            "direction": direction, "stance": stance,
            "explicit": explicit,
            "consistency": consistency, "coverage": coverage,
            "nav_coverage": nav_coverage, "low_confidence": low_confidence,
            "buckets": buckets,
            "trend": trend, "top": top,
            "changes": _changes(cur_rows, prev_rows),
            "view": view.get("view", ""), "source": view.get("source", ""),
            "source_url": view.get("source_url", ""), "source_level": view.get("source_level", ""),
            "has_holdings": bool(cur_rows),
            "parse_gap": bool(cur_rows) and (coverage is None or coverage <= 0),
        }

    has_rows = [v for v in funds.values() if v["has_holdings"]]
    valid = [v for v in funds.values() if v["wam"] is not None]
    high_conf = [v for v in valid if not v["low_confidence"]]
    pool = high_conf or valid
    act_deltas = [v["active_delta"] for v in pool if v["active_delta"] is not None]
    summary = {
        "latest": latest, "total": len(funds), "with_holdings": len(has_rows),
        "with_wam": len(valid), "high_conf": len(high_conf),
        "avg_wam": statistics.mean(v["wam"] for v in pool) if pool else None,
        "avg_delta": statistics.mean(act_deltas) if act_deltas else None,
        "lengthen": sum(1 for v in valid if v["direction"] == "拉长"),
        "shorten": sum(1 for v in valid if v["direction"] == "缩短"),
        "aligned": sum(1 for v in valid if v["consistency"] == "一致"),
        "explicit": sum(1 for v in funds.values() if v["explicit"]),
        "periods": periods_all,
    }
    # 展示顺序：有久期的按久期代理降序；无久期（缺口）排末尾，保持清单内相对次序。
    # order 仍为清单事实源顺序，供审计核对全量覆盖；display_order 只用于渲染，不改口径。
    display_order = sorted(
        ORDER,
        key=lambda c: (funds[c]["wam"] is None, -(funds[c]["wam"] or 0.0), ORDER.index(c)),
    )
    return {"summary": summary, "funds": funds, "order": ORDER,
            "display_order": display_order, **meta}


def _pct(x):
    return "—" if x is None else "{:.1f}%".format(x)


def _years(x):
    return "—" if x is None else "{:.2f}".format(x)


def _esc(s):
    """HTML 转义，防止文本与属性里的特殊字符破坏卡片结构。"""
    return _html.escape(str(s or ""), quote=True)


def _sign(x, digits=2, suffix=""):
    if x is None:
        return "—"
    return ("+" if x > 0 else "") + ("{:.%df}" % digits).format(x) + suffix


UB_CSS = """
<style>
.ub-panel{--ub-1:#0038d1;--ub-2:#b45309;--ub-3:#047857;--ub-4:#6d4aff;
--ub-5:#c81e1e;--ub-6:#0e7490;--ub-7:#be185d;--ub-8:#475569;
--ub-9:#9a3412;--ub-10:#0369a1;--ub-11:#5b21b6;--ub-12:#0f766e;
--ub-13:#9f1239;--ub-14:#854d0e;--ub-15:#3730a3;--ub-16:#155e75;
--ub-17:#92400e;--ub-18:#6b21a8;--ub-19:#166534;--ub-20:#b91c1c;
--ub-21:#1e40af;--ub-22:#7e22ce;--ub-23:#4d7c0f;--ub-24:#9a3412;
background:var(--card);border:1px solid var(--line);border-radius:8px;
padding:18px 20px;margin-bottom:16px;box-shadow:var(--shadow)}
html[data-theme="dark"] .ub-panel{--ub-1:#6b9eff;--ub-2:#fbbf24;--ub-3:#34d399;--ub-4:#a78bfa;
--ub-5:#ff7b72;--ub-6:#22d3ee;--ub-7:#f472b6;--ub-8:#94a3b8;
--ub-9:#fb923c;--ub-10:#38bdf8;--ub-11:#c4b5fd;--ub-12:#2dd4bf;
--ub-13:#fb7185;--ub-14:#facc15;--ub-15:#818cf8;--ub-16:#67e8f9;
--ub-17:#fcd34d;--ub-18:#d8b4fe;--ub-19:#4ade80;--ub-20:#fca5a5;
--ub-21:#93c5fd;--ub-22:#e9d5ff;--ub-23:#a3e635;--ub-24:#fdba74}
.ub-h{font-size:var(--text-heading);font-weight:680;letter-spacing:-.015em;margin-bottom:14px;padding-bottom:12px;border-bottom:1px solid var(--line);color:var(--ink);display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:8px}
.ub-h span{font-weight:400;color:var(--muted);font-size:var(--text-sm);margin-left:auto}
.ub-kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(140px,1fr));gap:0;margin-bottom:16px;
background:var(--surface);border:1px solid var(--line);border-top:2.5px solid var(--futu);border-radius:7px;overflow:hidden}
.ub-kpis>div{display:flex;flex-direction:column;gap:4px;padding:13px 16px;border-right:1px solid var(--line)}
.ub-kpis>div:last-child{border-right:0}
.ub-kpis span{font-size:var(--text-sm);color:var(--muted);font-weight:500}
.ub-kpis b{font:700 21px/1.18 var(--num);font-variant-numeric:tabular-nums;color:var(--ink);letter-spacing:-.02em}
.ub-toggle{display:inline-flex;gap:2px;padding:3px;background:var(--surface);border:1px solid var(--line);border-radius:7px;margin:6px 0 10px}
.ub-toggle button{background:transparent;color:var(--muted);border:0;border-radius:5px;padding:5px 12px;font-size:var(--text-sm);font-weight:550;cursor:pointer;font-family:inherit;
transition:color .16s var(--ease),background-color .16s var(--ease)}
.ub-toggle button:hover{color:var(--ink)}
.ub-toggle button.on{background:var(--card);color:var(--futu);font-weight:650;box-shadow:0 1px 2px rgba(15,23,42,.06)}
html[data-theme="dark"] .ub-toggle button.on{background:var(--futu-soft);box-shadow:none}
.ub-chart{position:relative}
.ub-chart canvas{display:block;width:100%;height:280px;touch-action:none}
.ub-tip{position:absolute;z-index:5;background:var(--glass);border:1px solid var(--line-strong);border-top:2px solid var(--futu);
border-radius:8px;padding:9px 12px;box-shadow:var(--shadow-lg);max-width:290px;
font-size:var(--text-sm);color:var(--strong);line-height:1.6;pointer-events:none}
.ub-tip[hidden]{display:none}
.ub-table{overflow-x:auto;margin-top:8px;border:1px solid var(--line);border-radius:7px}
.ub-table table{border-collapse:collapse;width:100%;font-size:var(--text-sm);color:var(--strong);font-variant-numeric:tabular-nums}
.ub-table th,.ub-table td{border-bottom:1px solid var(--line);padding:8px 11px;text-align:right;white-space:nowrap}
.ub-table th:first-child,.ub-table td:first-child{text-align:left}
.ub-table th{color:var(--muted);font-weight:600;background:var(--surface)}
.ub-table tr:last-child td{border-bottom:0}
.ub-table tbody tr:hover{background:var(--row-hover)}
.ub-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px;margin-top:14px}
.ub-card{border:1px solid var(--line);border-radius:7px;padding:14px 16px;background:var(--surface);transition:border-color .16s var(--ease)}
.ub-card:hover{border-color:var(--line-strong)}
.ub-chead{display:flex;align-items:flex-start;gap:9px;margin-bottom:8px}
.ub-chead i{width:9px;height:9px;border-radius:2px;background:var(--sw);flex-shrink:0;margin-top:5px}
.ub-chead b{font-size:var(--text-body);color:var(--ink);font-weight:650}
.ub-chead small{display:block;font-size:var(--text-sm);color:var(--muted);font-weight:400;margin-top:2px}
.ub-wam{display:flex;align-items:baseline;gap:10px;margin:4px 0 10px}
.ub-wam b{font-size:24px;font-weight:700;color:var(--ink);font-variant-numeric:tabular-nums;letter-spacing:-.02em}
.ub-wam em{font-style:normal;font-size:var(--text-sm);font-variant-numeric:tabular-nums;font-weight:600}
.ub-wam em.up{color:var(--over)}.ub-wam em.down{color:var(--under)}
.ub-tags{display:flex;gap:6px;flex-wrap:wrap;margin-bottom:10px}
.ub-tags span{font-size:12px;padding:2px 8px;border-radius:4px;background:var(--surface-2);color:var(--muted);font-weight:550}
.ub-tags span.hi{background:var(--futu-soft);color:var(--futu)}
.ub-gap{font-size:var(--text-sm);color:var(--muted);background:var(--card);border:1px solid var(--line);
border-radius:6px;padding:6px 10px;margin-bottom:10px}
.ub-explicit{border-radius:6px;padding:8px 11px;margin-bottom:10px;
border:1px solid var(--line);background:var(--futu-soft)}
.ub-explicit b{font-size:var(--text-sm)}
.ub-explicit.long{color:var(--over);border-color:var(--alert-line);background:var(--soft-bad)}
.ub-explicit.short{color:var(--under);border-color:rgba(4,120,87,.28);background:var(--soft-ok)}
.ub-explicit.mid{color:var(--futu)}
html[data-theme="dark"] .ub-explicit.short{border-color:rgba(52,211,153,.3)}
.ub-explicit .ex-quote{display:block;font-size:12px;color:var(--muted);margin-top:4px;line-height:1.55}
.ub-view{font-size:var(--text-sm);color:var(--strong);line-height:1.65;margin:8px 0;
padding:9px 11px;background:var(--card);border:1px solid var(--line);border-radius:6px}
.ub-view a{color:var(--futu);font-size:12px;text-decoration:none;margin-left:6px;font-weight:600}
.ub-view a:hover{text-decoration:underline}
.ub-src{font-size:var(--text-sm);color:var(--muted);margin-top:0;margin-bottom:6px}
.ub-src b{font-weight:600;color:var(--strong)}
.ub-mini{font-size:var(--text-sm);color:var(--muted);line-height:1.6}
.ub-mini b{font-weight:600;color:var(--strong)}
.ub-chg{margin-top:8px}
.ub-chg div{display:flex;justify-content:space-between;gap:8px;font-size:var(--text-sm);padding:2px 0}
.ub-chg i{font-style:normal;color:var(--muted)}
.ub-note{font-size:var(--text-sm);color:var(--muted);line-height:1.7;margin-top:14px;
border-top:1px solid var(--line);padding-top:12px}
.ub-method{font-size:var(--text-sm);color:var(--strong);line-height:1.75;margin-top:12px;
background:var(--surface);border:1px solid var(--line);border-radius:7px;padding:12px 14px}
.ub-method b{color:var(--ink)}
.ub-method ol{margin:6px 0 0;padding-left:20px}
.ub-method li{margin:3px 0}
.ub-sort{font-size:var(--text-sm);color:var(--muted);margin:-4px 0 12px}
.ub-risk{font-size:var(--text-sm);color:var(--strong);line-height:1.68;margin-top:10px;
background:var(--surface);border:1px solid var(--line);border-left:3.5px solid var(--accent);border-radius:7px;padding:11px 14px}
.ub-ctrl{display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;margin:10px 0 8px}.ub-ctrl .ub-toggle{margin:0}.ub-range{display:flex;gap:4px;flex-wrap:wrap}.ub-range button{border:1px solid var(--line);background:var(--card);color:var(--muted);font-size:11px;padding:4px 9px;border-radius:6px;cursor:pointer}.ub-range button.on{border-color:var(--accent);color:var(--accent);background:var(--accent-bg);font-weight:600}.ub-spec{display:grid;grid-template-columns:repeat(4,1fr);gap:10px;margin:12px 0}.ub-spec-card{border:1px solid var(--line);border-radius:10px;padding:10px 12px;background:var(--card)}.ub-spec-card b{display:block;font-size:12px;color:var(--ink);margin-bottom:4px}.ub-spec-card p{margin:0;font-size:11.5px;color:var(--muted);line-height:1.55}@media(max-width:900px){.ub-spec{grid-template-columns:repeat(2,1fr)}}@media(max-width:560px){.ub-spec{grid-template-columns:1fr}}
@media(max-width:720px){.ub-panel{padding:14px 12px}.ub-grid{grid-template-columns:1fr}
.ub-kpis{grid-template-columns:repeat(2,minmax(0,1fr))}.ub-kpis>div{border-bottom:1px solid var(--line)}
.ub-chart canvas{height:240px}.ub-kpis b{font-size:18px}}
</style>
"""


UB_JS = r"""
(function () {
  var el = document.getElementById('ubData');
  var cvEl = document.getElementById('ubCanvas');
  if (!el || !cvEl || !window.CanvasRenderingContext2D) return;
  var D;
  try { D = JSON.parse(el.textContent); } catch (e) { return; }
  var allPeriods = D.p || [], allSeries = D.s || [];
  if (!allPeriods.length || !allSeries.length) return;
  var spanCount = 0;
  function activeSlice() {
    var total = allPeriods.length;
    var start = (spanCount > 0 && spanCount < total) ? (total - spanCount) : 0;
    return {
      start: start,
      periods: allPeriods.slice(start),
      series: allSeries.map(function (s) {
        return { key: s.key, label: s.label, color: s.color, v: s.v.slice(start) };
      })
    };
  }
  var tip = document.getElementById('ubTip');
  var panel = cvEl.closest('.ub-panel') || document.documentElement;
  function cv(name) {
    var key = String(name || '').trim();
    var w = key.match(/^var\(\s*(--[A-Za-z0-9_-]+)\s*\)$/);
    if (w) key = w[1];
    return key ? getComputedStyle(panel).getPropertyValue(key).trim() : '';
  }
  var hover = -1;
  function draw() {
    var sl = activeSlice(), periods = sl.periods, series = sl.series, n = periods.length;
    if (!n) return;
    var w = cvEl.clientWidth, h = cvEl.clientHeight;
    if (!w || !h) return;
    var dpr = window.devicePixelRatio || 1;
    if (cvEl.width !== Math.round(w * dpr) || cvEl.height !== Math.round(h * dpr)) {
      cvEl.width = Math.round(w * dpr); cvEl.height = Math.round(h * dpr);
    }
    var g = cvEl.getContext('2d');
    g.setTransform(dpr, 0, 0, dpr, 0, 0);
    g.clearRect(0, 0, w, h);
    var L = 44, R = 12, T = 10, B = 26, pw = w - L - R, ph = h - T - B;
    var lo = Infinity, hi = -Infinity;
    series.forEach(function (s) { s.v.forEach(function (v) {
      if (v !== null && v < lo) lo = v;
      if (v !== null && v > hi) hi = v;
    }); });
    if (!isFinite(lo) || !isFinite(hi)) { lo = 0; hi = 10; }
    var pad = (hi - lo) * 0.08 || 1; lo -= pad; hi += pad;
    var X = function (i) { return L + i / Math.max(1, n - 1) * pw; };
    var Y = function (v) { return T + (hi - v) / Math.max(0.0001, hi - lo) * ph; };
    g.font = '10px sans-serif'; g.textBaseline = 'middle';
    for (var k = 0; k <= 4; k++) {
      var gv = lo + (hi - lo) * k / 4, gy = Y(gv);
      g.strokeStyle = cv('--line') || '#eee'; g.lineWidth = 1;
      g.beginPath(); g.moveTo(L, gy); g.lineTo(w - R, gy); g.stroke();
      g.fillStyle = cv('--faint2') || '#aaa'; g.textAlign = 'right';
      g.fillText(gv.toFixed(1), L - 6, gy);
    }
    g.textAlign = 'center';
    var ticks = Math.max(2, Math.min(6, Math.floor(pw / 90)));
    for (var t = 0; t <= ticks; t++) {
      var idx = Math.round((n - 1) * t / ticks);
      g.fillStyle = cv('--faint2') || '#aaa';
      g.fillText(periods[idx].slice(0, 4) + '-' + periods[idx].slice(4, 6), X(idx), h - B / 2);
    }
    series.forEach(function (s) {
      g.beginPath(); var started = false;
      s.v.forEach(function (v, i) {
        if (v === null) { started = false; return; }
        if (!started) { g.moveTo(X(i), Y(v)); started = true; }
        else g.lineTo(X(i), Y(v));
      });
      g.strokeStyle = cv(s.color) || '#888'; g.lineWidth = 1.8; g.stroke();
    });
    if (hover >= 0 && hover < n) {
      g.strokeStyle = cv('--faint4') || '#888'; g.setLineDash([3, 3]);
      g.beginPath(); g.moveTo(X(hover), T); g.lineTo(X(hover), T + ph); g.stroke(); g.setLineDash([]);
      if (tip) {
        var rows = ['<div><b>' + periods[hover] + '</b></div>'];
        series.forEach(function (s) {
          var v = s.v[hover];
          if (v === null) return;
          rows.push('<div><i style="display:inline-block;width:9px;height:9px;border-radius:50%;background:' +
            cv(s.color) + ';margin-right:5px"></i>' + s.label + ' ' + v.toFixed(2) + ' 年</div>');
        });
        tip.innerHTML = rows.join('');
        tip.hidden = false;
        var left = X(hover) + 12;
        if (left + (tip.offsetWidth || 160) > w - 4) left = X(hover) - (tip.offsetWidth || 160) - 12;
        tip.style.left = Math.max(4, left) + 'px'; tip.style.top = (T + 4) + 'px';
      }
    } else if (tip) { tip.hidden = true; }
  }
  cvEl.addEventListener('mousemove', function (e) {
    var n = activeSlice().periods.length;
    var r = cvEl.getBoundingClientRect();
    hover = Math.max(0, Math.min(n - 1, Math.round((e.clientX - r.left - 44) / Math.max(1, r.width - 56) * (n - 1))));
    draw();
  });
  cvEl.addEventListener('mouseleave', function () { hover = -1; draw(); });
  window.addEventListener('resize', draw);
  var wrap = document.getElementById('ubChartWrap');
  var table = document.getElementById('ubTableWrap');
  Array.prototype.forEach.call(document.querySelectorAll('.ub-toggle button'), function (b) {
    b.addEventListener('click', function () {
      Array.prototype.forEach.call(document.querySelectorAll('.ub-toggle button'), function (x) { x.classList.remove('on'); });
      b.classList.add('on');
      var isTable = b.getAttribute('data-mode') === 'table';
      wrap.style.display = isTable ? 'none' : 'block';
      table.style.display = isTable ? 'block' : 'none';
      if (!isTable) draw();
    });
  });
  Array.prototype.forEach.call(document.querySelectorAll('#ubRange button'), function (b) {
    b.addEventListener('click', function () {
      Array.prototype.forEach.call(document.querySelectorAll('#ubRange button'), function (x) { x.classList.remove('on'); });
      b.classList.add('on');
      var sp = b.getAttribute('data-span');
      spanCount = sp === '4q' ? 4 : (sp === '8q' ? 8 : 0);
      hover = -1;
      draw();
    });
  });
  draw();
})();
"""


def _display_order(data):
    """优先用 compute 派生的展示顺序；缺失时退回清单顺序（兼容旧调用）。"""
    return data.get("display_order") or data["order"]


def _payload(data):
    series = []
    for code in _display_order(data):
        f = data["funds"][code]
        if not f["trend"]:
            continue
        series.append({"key": code, "label": f["short"], "color": f["color"],
                       "v": [None] * len(data["summary"]["periods"])})
    idx = {p: i for i, p in enumerate(data["summary"]["periods"])}
    for s in series:
        for pt in data["funds"][s["key"]]["trend"]:
            s["v"][idx[pt["period"]]] = pt["wam"]
    return json.dumps({"p": ["-".join([x[:4], x[4:6]]) for x in data["summary"]["periods"]],
                       "s": series}, ensure_ascii=False, separators=(",", ":"))


def render_block(data):
    if not data:
        return ""
    s = data["summary"]
    kpis = (
        '<div><span>样本</span><b data-ub-k="total" data-ub-k2="with_holdings" '
        'data-ub-k3="with_wam">{} 只（{} 有持仓 / {} 有久期）</b></div>'
        '<div><span>报告期</span><b data-ub-k="latest">{}</b></div>'
        '<div><span>平均修正久期代理</span><b data-ub-k="avg_wam">{} 年</b></div>'
        '<div><span>主动调仓均值</span><b data-ub-k="avg_delta">{} 年</b></div>'
        '<div><span>拉长 / 缩短</span><b data-ub-k="lengthen" data-ub-k2="shorten">{} / {}</b></div>'
        '<div><span>季报明示久期</span><b data-ub-k="explicit">{} 只</b></div>'
        '<div><span>观点与持仓一致</span><b data-ub-k="aligned">{} 只</b></div>'
    ).format(s["total"], s["with_holdings"], s["with_wam"], s["latest"],
             _years(s["avg_wam"]), _sign(s["avg_delta"], 2),
             s["lengthen"], s["shorten"], s["explicit"], s["aligned"])

    chart_table = (
        '<div class="ub-ctrl">'
        '<div class="ub-toggle" role="group" aria-label="趋势图或数据表切换">'
        '<button type="button" class="on" data-mode="chart">久期趋势图</button>'
        '<button type="button" data-mode="table">精确数据表</button></div>'
        '<div class="ub-range" id="ubRange" role="group" aria-label="报告期窗口">'
        '<button type="button" data-span="4q">近4季</button>'
        '<button type="button" data-span="8q">近8季</button>'
        '<button type="button" data-span="all" class="on">全部</button></div></div>'
        '<div class="ub-chart" id="ubChartWrap">'
        '<canvas id="ubCanvas" role="img" aria-label="各基金重仓券近似修正久期趋势"></canvas>'
        '<div class="ub-tip" id="ubTip" hidden></div></div>'
        '<div class="ub-table" id="ubTableWrap" style="display:none">'
        '<table><thead><tr><th>报告期</th>' +
        "".join('<th>{}</th>'.format(_esc(data["funds"][c]["short"][:6]))
                for c in _display_order(data)) +
        '</tr></thead><tbody>' +
        "".join('<tr><td>{}</td>'.format(p) +
                "".join('<td>{}</td>'.format(
                    next((_years(x["wam"]) for x in data["funds"][c]["trend"] if x["period"] == p), "—"))
                    for c in _display_order(data)) + '</tr>' for p in s["periods"]) +
        '</tbody></table></div>'
        '<script type="application/json" id="ubData">' + _payload(data) + '</script>'
        '<script>' + UB_JS + '</script>'
    )

    cards = []
    for code in _display_order(data):
        f = data["funds"][code]
        act_d = f["active_delta"]
        delta_html = ('<em class="{}">表观 {} 年 · 主动 {} 年 {}</em>'.format(
            "up" if (act_d if act_d is not None else (f["delta"] or 0)) >= 0 else "down",
            _sign(f["delta"], 2), _sign(act_d, 2), f["direction"]))
        cat = f["category"] or "QDII"
        if "FOF" in cat.upper():
            cat += "（非纯债）"
        tags = ('<span class="hi">观点：{}</span><span>持仓：{}</span>'
                '<span>{}</span><span>重仓覆盖 {} · 净值覆盖 {}</span><span>{}</span>').format(
                    _esc(f["stance"]), _esc(f["direction"]),
                    _esc(f["consistency"]),
                    _pct(f["coverage"]), _pct(f["nav_coverage"]), _esc(cat))
        if not f["has_holdings"]:
            gap_html = '<div class="ub-gap">持仓数据缺口</div>'
        elif f["parse_gap"]:
            gap_html = '<div class="ub-gap">含到期日券覆盖不足，久期代理不可计算</div>'
        elif f["low_confidence"]:
            gap_html = '<div class="ub-gap">净值覆盖仅 {:.1f}%（&lt; {:.0f}%），样本代表性弱，不计入行业均值</div>'.format(
                f["nav_coverage"], LOW_NAV_COVERAGE)
        else:
            gap_html = ""

        ex = f["explicit"]
        if ex:
            cls = {"偏长": "long", "偏短": "short", "中性": "mid"}[ex["level"]]
            yrs = " · 至 {} 年".format(ex["years"]) if ex["years"] else ""
            quote = _esc(ex["quote"])
            explicit_html = (
                '<div class="ub-explicit {cls}" data-explicit="{level}" '
                'data-explicit-years="{years}">'
                '<b>★ 季报明示久期：{level}{yrs}</b>'
                '<span class="ex-quote">“{quote}”</span></div>'
            ).format(cls=cls, level=ex["level"], yrs=yrs, quote=quote,
                     years=ex["years"] or "")
        else:
            explicit_html = ""
        top_parts = []
        for x in f["top"]:
            dur_lbl = "{}{}年".format(
                _years(x["dur"]),
                "（浮息）" if x["is_frn"] else (
                    "（剩{}年）".format(_years(x["years"])) if x["years"] is not None else ""
                ),
            ) if x["dur"] is not None else "—年"
            top_parts.append(
                '<div data-bond="{name}" data-weight="{weight:.2f}" '
                'data-years="{years}" data-dur="{dur}">'
                '<span>{name}</span><b>{weight:.2f}% / {dur_lbl}</b></div>'.format(
                    name=_esc(x["name"]), weight=x["weight"],
                    years=_years(x["years"]), dur=_years(x["dur"]), dur_lbl=dur_lbl)
            )
        top = "".join(top_parts)
        chg = "".join(
            '<div data-kind="{kind}" data-diff="{diff:+.2f}">'
            '<i>{kind} {bond}</i><span>{prev:+.2f}pp → {cur:+.2f}pp</span></div>'.format(
                kind=_esc(x["kind"]), diff=x["diff"], bond=_esc(x["bond"][:22]),
                prev=x["prev"], cur=x["cur"]) for x in f["changes"][:4])
        cards.append(
            '<div class="ub-card" data-fund="{code}" data-name="{name}" '
            'data-category="{category}" data-wam="{wam_raw}" '
            'data-delta="{delta_raw}" data-active-delta="{active_delta_raw}" '
            'data-stance="{stance}" data-direction="{direction}" '
            'data-consistency="{consistency}" data-coverage="{coverage_raw}" '
            'data-nav-coverage="{nav_coverage_raw}" data-low-conf="{low_conf}" '
            'data-has-holdings="{has_holdings}" data-parse-gap="{parse_gap}" '
            'data-explicit="{ex_level}" style="--sw:{color}">'
            '<div class="ub-chead"><i></i><div><b>{short}（{code6}）</b>'
            '<small>{name}<br>{company} · {manager} · {currency}</small></div></div>'
            '{explicit_html}'
            '<div class="ub-wam"><b>{wam} 年</b>{delta}</div>'
            '<div class="ub-tags">{tags}</div>'
            '{gap_html}'
            '<div class="ub-view">“{view}”'
            '<a href="{url}" target="_blank" rel="noopener">公告原文 ↗</a></div>'
            '<div class="ub-src">来源：<b>{source_level}</b> · {source}</div>'
            '<div class="ub-mini"><b>前五大重仓</b>（占净值比 / 近似修正久期）<br>{top}</div>'
            '<div class="ub-chg"><b>持仓变化</b><br>{chg}</div>'
            '</div>'.format(
                code=_esc(code), color=_esc(f["color"]), short=_esc(f["short"]), code6=_esc(code[:6]),
                name=_esc(f["name"]), category=_esc(f["category"]),
                company=_esc(f["company"]), manager=_esc(f["manager"]), currency=_esc(f["currency"]),
                wam=_years(f["wam"]), wam_raw="" if f["wam"] is None else "{:.4f}".format(f["wam"]),
                delta_raw="" if f["delta"] is None else "{:.4f}".format(f["delta"]),
                active_delta_raw="" if act_d is None else "{:.4f}".format(act_d),
                stance=_esc(f["stance"]), direction=_esc(f["direction"]),
                consistency=_esc(f["consistency"]),
                coverage_raw="" if f["coverage"] is None else "{:.2f}".format(f["coverage"]),
                nav_coverage_raw="" if f["nav_coverage"] is None else "{:.2f}".format(f["nav_coverage"]),
                low_conf="1" if f["low_confidence"] else "0",
                has_holdings="1" if f["has_holdings"] else "0",
                parse_gap="1" if f["parse_gap"] else "0",
                ex_level=_esc(ex["level"]) if ex else "",
                delta=delta_html, tags=tags, gap_html=gap_html, explicit_html=explicit_html,
                view=_esc(f["view"]), url=_esc(f["source_url"]), source_level=_esc(f["source_level"]),
                source=_esc(f["source"]),
                top=top or ("持仓数据缺口" if not f["has_holdings"] else "无可解析到期日债券"),
                chg=chg or "无可比上期"))

    all_changes = sorted(
        [(f["short"], c) for f in data["funds"].values() for c in f["changes"]],
        key=lambda z: abs(z[1]["diff"]), reverse=True)[:12]
    change_list = "".join(
        '<div><i>{} · {} {}</i><span>{:+.2f}pp</span></div>'.format(
            _esc(name), _esc(c["kind"]), _esc(c["bond"][:26]), c["diff"]) for name, c in all_changes)

    method = (
        '<div class="ub-method"><b>久期计算方法（近似修正久期代理）</b>'
        '<ol>'
        '<li>取 {} 定期报告披露的重仓债券及占净值比，解析到期日与票面利率，剩余期限 =（到期日 − 报告期日）/ {:.2f} 天。</li>'
        '<li>固息债按半年付息、基准收益率 {:.1f}%（缺票息默认 {:.1f}%）折算近似修正久期；浮息债上限 {:.2f} 年；永续债与无到期日券剔除。</li>'
        '<li>久期代理 = 可解析券加权均值；同时披露重仓覆盖率与净值覆盖率（净值覆盖率 &lt; {:.1f}% 标为低置信，不计入行业均值）。</li>'
        '<li>主动调仓 = 本期久期代理 − 上期持仓自然衰减久期，变动超 ±{:.2f} 年判为拉长/缩短，否则持平。</li>'
        '<li>观点核对：方向陈述核对主动调仓，水平陈述（偏短 ≤ {:.1f} 年 / 偏长 ≥ {:.1f} 年）核对当期久期；带 ★ 为季报明示久期基金。</li>'
        '</ol>'
        '<b>口径边界</b>：季报仅披露重仓券且按统一 {:.1f}% 收益率估算，不含现金、杠杆与期货对冲，适合横向比较，<b>不是</b>基金的精确修正久期。'
        '</div>'
    ).format(s["latest"], DAYS_PER_YEAR, ASSUMED_YTM * 100, DEFAULT_COUPON * 100,
             FRN_DURATION, LOW_NAV_COVERAGE, DIR_THRESHOLD,
             SHORT_LEVEL_MAX, LONG_LEVEL_MIN, ASSUMED_YTM * 100)

    note = (
        "数据来源：久期代理按 {:.1f}% 基准收益率估算（浮息债上限 {:.2f} 年，净值覆盖低于 {:.1f}% 不计入均值），不是基金披露的精确修正久期。"
        "持仓：{}（{}，{}）；观点：{}（{}）；监控清单：{}（{}；{}）。"
        "季报披露有滞后且仅含重仓券，不代表全部持仓。"
    ).format(ASSUMED_YTM * 100, FRN_DURATION, LOW_NAV_COVERAGE,
             _esc(data["source_holdings"]), _esc(data["holdings_retrieved_at"]), s["latest"],
             _esc(data["source_views"]), _esc(data["views_retrieved_at"]),
             _esc(data["source_universe"]), _esc(data["universe_retrieved_at"]), _esc(data["universe_note"]))

    sort_note = (
        '<div class="ub-sort">按久期代理由长到短排列，无可用久期列于末尾（图表与数据表同序）。</div>'
    )

    return (
        '<section class="ub-panel">'
        '<div class="ub-h">国内美元债久期监测 <span>基金经理观点 × 重仓券近似修正久期变化 · 2026Q3 · 非投资建议</span></div>'
        '<div class="ub-kpis">' + kpis + '</div>' + sort_note
        + chart_table +
        '<div class="ub-grid">' + "".join(cards) + '</div>'
        '<div class="ub-risk"><b>本季调仓摘要（按权重变化绝对值）</b>' + change_list + '</div>'
        + method +
        '<div class="ub-spec">''<div class="ub-spec-card"><b>① 第一性原理</b><p>美元债基金的收益弹性与利率风险主要由组合久期驱动；将基金经理口头观点与重仓券隐含久期交叉核对，识别“言行一致”与“风格漂移”。</p></div>''<div class="ub-spec-card"><b>② 久期代理算法</b><p>解析季报前五大重仓债券到期日、票息与浮息条款，在统一基准收益率下计算麦考利/修正久期代理，并剔除净值覆盖率不足的低置信样本。</p></div>''<div class="ub-spec-card"><b>③ 主动调仓识别</b><p>对比本期久期与上期持仓自然时间衰减后的久期；剔除到期缩短效应后，变动超阈值才判定为主动拉长或缩短。</p></div>''<div class="ub-spec-card"><b>④ 风险与边界</b><p>季报滞后且仅含重仓券，不含现金、杠杆与利率期货对冲；适合跨基金横向追踪与趋势对比，不等同于基金精确修正久期。</p></div>''</div>'
        '<div class="ub-note">' + note + '</div>'
        '<div class="ub-risk"><b>风险与免责声明</b>：美元债基金同时承担利率风险、信用风险与人民币汇率风险；'
        '久期代理仅基于季报重仓，基金经理观点为历史陈述，以上数据仅供参考，不构成投资建议。</div>'
        '</section>'
    )


if __name__ == "__main__":
    d = compute()
    if not d:
        print("compute FAILED")
        raise SystemExit(1)
    print("报告期 {} | 样本 {} | 有持仓 {} | 高置信 {}".format(
        d["summary"]["latest"], d["summary"]["total"],
        d["summary"]["with_holdings"], d["summary"]["high_conf"]))
    for code in d["display_order"]:
        f = d["funds"][code]
        print("{:<10} ModDur {:>6} 表观Δ {:>7} 主动Δ {:>7} 净值覆盖 {:>5} 观点 {:>4} 持仓 {:>4} {}".format(
            code, _years(f["wam"]), _sign(f["delta"], 2), _sign(f["active_delta"], 2),
            _pct(f["nav_coverage"]), f["stance"], f["direction"], f["consistency"]))
