# -*- coding: utf-8 -*-
"""国内美元债基金久期监测看板。

事实源：
- 监控清单：usd_bond_fund_universe.json（用户图片基金 + 原样本增量保留项）。
- 持仓：NeoData mcp__neodata__fund_portfolio 快照 usd_bond_holdings_raw.json（定期报告口径）。
- 基金经理观点：2026 年三季报公告原文/PDF，摘录存于 usd_bond_views.json。

口径纪律（rootcause-guard）：
1. 所有数值从上述快照派生，不在代码中写死久期/涨跌幅/结论。
2. 「久期」是重仓债券按占净值比加权的剩余期限代理，不是基金披露的修正久期；无到期日债券剔除并披露覆盖率。
3. 观点标签由原文关键词规则派生，不预先给个基贴标签。
4. 观点与持仓窗口均为 2026Q3（截至 2026-09-30），来源与发布日期逐条可追溯。
5. fail-closed：快照缺失或报告期不一致时不产出，不沿用旧数据冒充最新。
"""
import datetime
import json
import os
import re
import statistics

_BASE = os.path.dirname(os.path.abspath(__file__))
HOLDINGS_FILE = os.path.join(_BASE, "usd_bond_holdings_raw.json")
VIEWS_FILE = os.path.join(_BASE, "usd_bond_views.json")
UNIVERSE_FILE = os.path.join(_BASE, "usd_bond_fund_universe.json")

with open(UNIVERSE_FILE, encoding="utf-8") as _f:
    UNIVERSE = json.load(_f)
FUNDS = UNIVERSE.get("funds", [])
ORDER = [f["code"] for f in FUNDS]
META = {f["code"]: f for f in FUNDS}

_DATE_RE = re.compile(r"(\d{1,2})\s*/\s*(\d{1,2})\s*/\s*(\d{2}|\d{4})")
DAYS_PER_YEAR = 365.25          # 剩余年数换算（闰年平均）
DIR_THRESHOLD = 0.25            # 持仓方向判定阈值（年）；说明文字与计算共用此常量


def _maturity(name):
    """从债券简称解析到期日；无到期日（PERP 等）返回 None。"""
    m = _DATE_RE.search(name or "")
    if not m:
        return None
    mo, day = int(m.group(1)), int(m.group(2))
    yr = int(m.group(3))
    if len(m.group(3)) == 2:
        yr += 2000
    try:
        return datetime.date(yr, mo, day)
    except ValueError:
        return None


def _wam(rows, report_date):
    """重仓券加权剩余期限（年）与覆盖率；只含有明确到期日的券。"""
    if not rows:
        return None, None, {}
    rd = datetime.date(int(report_date[:4]), int(report_date[4:6]), int(report_date[6:8]))
    total = sum(float(r.get("bond_ratio_in_net_value") or 0) for r in rows)
    buckets = {"short": 0.0, "mid": 0.0, "long": 0.0}
    acc, covered = 0.0, 0.0
    for r in rows:
        w = float(r.get("bond_ratio_in_net_value") or 0)
        mat = _maturity(r.get("bond_name", ""))
        if not mat or mat <= rd:
            continue
        years = (mat - rd).days / DAYS_PER_YEAR
        acc += w * years
        covered += w
        buckets["long" if years > 5 else "short" if years < 2 else "mid"] += w
    if covered <= 0:
        return None, 0.0, buckets
    return acc / covered, covered / total * 100.0 if total else 0.0, buckets


def _stance(text):
    """从原文关键词派生久期立场，规则可读、可注入验证。"""
    t = text or ""
    if any(k in t for k in ("降低久期", "降低组合久期", "缩短久期", "减小组合久期",
                            "下调美元债久期", "下调久期", "压降久期")):
        return "缩短"
    if any(k in t for k in ("拉长久期", "增加组合久期", "增加了组合久期",
                            "加长组合久期", "久期上升至")):
        return "拉长"
    if any(k in t for k in ("保持克制", "中短久期", "短久期", "相对较低",
                            "中性偏低", "久期略超")):
        return "偏短"
    if any(k in t for k in ("久期保持平稳", "中性偏高")):
        return "中性偏高"
    return "未明确"


_STANCE_DIR = {"拉长": 1, "缩短": -1, "偏短": -1, "中性偏高": 0, "未明确": None}

# 季报「明确说出久期」判据：方向词或具体年数；仅提"久期性价比"等不算明示。
_EXPLICIT_LONG = ("拉长久期", "增加组合久期", "增加了组合久期", "增加久期",
                  "久期上升", "上调久期", "提高久期", "加长组合久期")
_EXPLICIT_SHORT = ("下调美元债久期", "下调久期", "降低组合久期", "降低久期", "压降久期",
                   "缩短久期", "减小组合久期", "短久期", "中短久期", "较低的久期",
                   "较低久期", "中性偏低久期", "久期偏低", "控久期", "久期保持克制",
                   "久期方面保持克制")
_EXPLICIT_MID = ("久期保持平稳", "久期平稳", "中性偏高", "久期保持中性")
_YEARS_RE = re.compile(r"久期[^。；;]{0,16}?(\d+(?:\.\d+)?)\s*年")


def _explicit_duration(text):
    """从季报原文抽取基金经理明确说出的久期表述；未明示返回 None。

    与 _stance 区分：_stance 给方向标签（用于一致性比较），本函数只回答
    「原文是否明确说出久期水平」，并原样摘录含久期的分句与具体年数，供看板显著标明。
    """
    t = text or ""
    if "久期" not in t:
        return None
    sents = [s.strip() for s in re.split(r"(?<=[。；;])", t) if "久期" in s]
    if not sents:
        return None
    blob = "".join(sents)
    hit_long = [k for k in _EXPLICIT_LONG if k in blob]
    hit_short = [k for k in _EXPLICIT_SHORT if k in blob]
    hit_mid = [k for k in _EXPLICIT_MID if k in blob]
    my = _YEARS_RE.search(blob)
    years = my.group(1) if my else None
    if not (hit_long or hit_short or years or hit_mid):
        return None  # 仅提"久期性价比"等，未明示水平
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


def compute():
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

    funds = {}
    periods_all = sorted({r["report_date"] for rows in rows_by_fund.values() for r in rows})
    latest = periods_all[-1]
    if latest != views["report_date"]:
        return None

    for f in FUNDS:
        code = f["code"]
        rows = rows_by_fund.get(code, [])
        periods = sorted({r["report_date"] for r in rows})
        cur_rows = [r for r in rows if r["report_date"] == latest]
        prev_period = periods[-2] if len(periods) >= 2 else None
        prev_rows = [r for r in rows if r["report_date"] == prev_period]
        wam, coverage, buckets = _wam(cur_rows, latest)
        wam_prev, _, _ = _wam(prev_rows, prev_period) if prev_period else (None, None, {})
        delta = wam - wam_prev if wam is not None and wam_prev is not None else None
        direction, ddir = _direction(delta)
        view = views["funds"].get(code, {})
        stance = _stance(view.get("view", ""))
        explicit = _explicit_duration(view.get("view", ""))
        sdir = _STANCE_DIR.get(stance)
        if ddir is None or sdir is None:
            consistency = "待确认"
        elif ddir == sdir:
            consistency = "一致"
        else:
            consistency = "背离"
        trend = []
        for p in periods:
            pr = [r for r in rows if r["report_date"] == p]
            w, _, _ = _wam(pr, p)
            if w is not None:
                trend.append({"period": p, "wam": round(w, 3)})
        top = sorted(cur_rows, key=lambda r: float(r.get("bond_ratio_in_net_value") or 0), reverse=True)[:5]
        top = [{"name": r.get("bond_name", ""), "weight": float(r.get("bond_ratio_in_net_value") or 0),
                "years": round((_maturity(r.get("bond_name", "")) - datetime.date(
                    int(latest[:4]), int(latest[4:6]), int(latest[6:8]))).days / 365.25, 2)
                if _maturity(r.get("bond_name", "")) else None} for r in top]
        funds[code] = {
            "code": code, "short": f["short"], "name": f.get("name", f["short"]),
            "manager": f["manager"], "company": f["company"],
            "currency": f["currency"], "category": f.get("category", ""),
            "aum": f.get("aum"), "color": f["color"],
            "wam": wam, "wam_prev": wam_prev,
            "delta": delta, "direction": direction, "stance": stance,
            "explicit": explicit,
            "consistency": consistency, "coverage": coverage, "buckets": buckets,
            "trend": trend, "top": top,
            "changes": _changes(cur_rows, prev_rows),
            "view": view.get("view", ""), "source": view.get("source", ""),
            "source_url": view.get("source_url", ""), "source_level": view.get("source_level", ""),
            "has_holdings": bool(cur_rows),
            "parse_gap": bool(cur_rows) and (coverage is None or coverage <= 0),
        }

    has_rows = [v for v in funds.values() if v["has_holdings"]]
    valid = [v for v in funds.values() if v["wam"] is not None]
    deltas = [v["delta"] for v in valid if v["delta"] is not None]
    summary = {
        "latest": latest, "total": len(funds), "with_holdings": len(has_rows),
        "with_wam": len(valid),
        "avg_wam": statistics.mean(v["wam"] for v in valid) if valid else None,
        "avg_delta": statistics.mean(deltas) if deltas else None,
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
    """原文摘录的 HTML 转义，防止季报摘录里的特殊字符破坏卡片结构。"""
    return (str(s).replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


def _sign(x, digits=2, suffix=""):
    if x is None:
        return "—"
    return ("+" if x > 0 else "") + ("{:.%df}" % digits).format(x) + suffix


UB_CSS = """
<style>
.ub-panel{--ub-1:#3b6fd4;--ub-2:#c8892b;--ub-3:#2e9e6b;--ub-4:#8a63d2;
--ub-5:#d64545;--ub-6:#20a4a8;--ub-7:#d07aa5;--ub-8:#6b7a8f;
--ub-9:#b06f3c;--ub-10:#4a8fb8;--ub-11:#7a5cc7;--ub-12:#3f9b78;
--ub-13:#c05a7a;--ub-14:#9a8b3f;--ub-15:#5c6bc0;--ub-16:#2f8f9d;
--ub-17:#b8792e;--ub-18:#7b52a8;--ub-19:#4f8f57;--ub-20:#c44f5f;
--ub-21:#4d6fa3;--ub-22:#a06fb0;--ub-23:#7c8f3a;--ub-24:#b56a4a;
background:var(--card);border:1px solid var(--line);border-radius:16px;
padding:16px 20px;margin-bottom:18px;box-shadow:var(--shadow)}
html[data-theme="dark"] .ub-panel{--ub-1:#6d9bf0;--ub-2:#e0ab5a;--ub-3:#4fc08d;--ub-4:#b795ff;
--ub-5:#f0736f;--ub-6:#4fc3c7;--ub-7:#e69ec0;--ub-8:#9aa8bb;
--ub-9:#d79a67;--ub-10:#7fc0e5;--ub-11:#a992ff;--ub-12:#68c9a6;
--ub-13:#ea90ab;--ub-14:#cbbd69;--ub-15:#8f9df0;--ub-16:#60bfcd;
--ub-17:#dca15a;--ub-18:#a985e0;--ub-19:#7fbf88;--ub-20:#f07c8c;
--ub-21:#7e9cd6;--ub-22:#c99ada;--ub-23:#aec26b;--ub-24:#df9c7c}
.ub-h{font-size:13.5px;font-weight:600;margin-bottom:12px;color:var(--ink)}
.ub-h span{font-weight:400;color:var(--muted);font-size:11.5px;margin-left:6px}
.ub-kpis{display:flex;gap:16px;flex-wrap:wrap;margin-bottom:12px}
.ub-kpis>div{display:flex;flex-direction:column;gap:2px;min-width:104px}
.ub-kpis span{font-size:11px;color:var(--muted)}
.ub-kpis b{font-size:16px;font-weight:600;font-variant-numeric:tabular-nums;color:var(--ink)}
.ub-toggle{display:flex;gap:8px;margin:8px 0}
.ub-toggle button{background:var(--track);color:var(--muted);border:1px solid var(--line);
border-radius:7px;padding:4px 10px;font-size:11px;cursor:pointer}
.ub-toggle button.on{background:var(--soft-blue);color:var(--brand);border-color:var(--brand)}
.ub-chart{position:relative}
.ub-chart canvas{display:block;width:100%;height:270px;touch-action:none}
.ub-tip{position:absolute;z-index:5;background:var(--card);border:1px solid var(--line);
border-radius:9px;padding:8px 10px;box-shadow:var(--shadow);max-width:280px;
font-size:11px;color:var(--strong);line-height:1.6;pointer-events:none}
.ub-tip[hidden]{display:none}
.ub-table{overflow-x:auto;margin-top:6px}
.ub-table table{border-collapse:collapse;width:100%;font-size:11px;color:var(--strong)}
.ub-table th,.ub-table td{border-bottom:1px solid var(--line);padding:5px 7px;text-align:right;white-space:nowrap}
.ub-table th:first-child,.ub-table td:first-child{text-align:left}
.ub-table th{color:var(--muted);font-weight:500}
.ub-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px;margin-top:14px}
.ub-card{border:1px solid var(--line);border-radius:12px;padding:12px 14px;background:var(--card)}
.ub-chead{display:flex;align-items:flex-start;gap:8px;margin-bottom:8px}
.ub-chead i{width:10px;height:10px;border-radius:50%;background:var(--sw);flex-shrink:0;margin-top:4px}
.ub-chead b{font-size:12.5px;color:var(--ink)}
.ub-chead small{display:block;font-size:10px;color:var(--muted);font-weight:400;margin-top:2px}
.ub-wam{display:flex;align-items:baseline;gap:10px;margin:4px 0 8px}
.ub-wam b{font-size:23px;font-weight:650;color:var(--ink);font-variant-numeric:tabular-nums}
.ub-wam em{font-style:normal;font-size:11px;font-variant-numeric:tabular-nums}
.ub-wam em.up{color:var(--over)}.ub-wam em.down{color:var(--under)}
.ub-tags{display:flex;gap:6px;flex-wrap:wrap;margin-bottom:8px}
.ub-tags span{font-size:10px;padding:2px 7px;border-radius:20px;background:var(--track);color:var(--muted)}
.ub-tags span.hi{background:var(--soft-blue);color:var(--brand)}
.ub-gap{font-size:10px;color:var(--muted);background:var(--track);
border-radius:7px;padding:5px 8px;margin-bottom:8px}
.ub-explicit{border-radius:8px;padding:7px 9px;margin-bottom:8px;
border:1px solid var(--line);background:var(--soft-blue)}
.ub-explicit b{font-size:11px}
.ub-explicit.long{color:#b0412e;border-color:#e2b4a8;background:rgba(176,65,46,.08)}
.ub-explicit.short{color:#1f7a52;border-color:#a8d6bf;background:rgba(31,122,82,.08)}
.ub-explicit.mid{color:var(--brand)}
html[data-theme="dark"] .ub-explicit.long{color:#f08b78;background:rgba(240,139,120,.12)}
html[data-theme="dark"] .ub-explicit.short{color:#5fd39c;background:rgba(95,211,156,.12)}
.ub-explicit .ex-quote{display:block;font-size:9.5px;color:var(--muted);
margin-top:3px;line-height:1.5}
.ub-view{font-size:10.5px;color:var(--strong);line-height:1.65;margin:6px 0;
padding:8px 10px;background:var(--track);border-radius:8px}
.ub-view a{color:var(--brand);font-size:10px;text-decoration:none;margin-left:5px}
.ub-src{font-size:10px;color:var(--muted);margin-top:-2px;margin-bottom:6px}
.ub-src b{font-weight:600;color:var(--strong)}
.ub-mini{font-size:10px;color:var(--muted);line-height:1.6}
.ub-mini b{font-weight:600;color:var(--strong)}
.ub-chg{margin-top:6px}
.ub-chg div{display:flex;justify-content:space-between;gap:8px;font-size:10px;padding:1px 0}
.ub-chg i{font-style:normal;color:var(--muted)}
.ub-note{font-size:10.5px;color:var(--muted);line-height:1.7;margin-top:14px;
border-top:1px solid var(--line);padding-top:10px}
.ub-method{font-size:10.5px;color:var(--strong);line-height:1.75;margin-top:10px;
background:var(--track);border-radius:9px;padding:10px 12px}
.ub-method b{color:var(--ink)}
.ub-method ol{margin:5px 0 0;padding-left:20px}
.ub-method li{margin:2px 0}
.ub-sort{font-size:10px;color:var(--muted);margin:-2px 0 10px}
.ub-risk{font-size:10.5px;color:var(--strong);line-height:1.65;margin-top:8px;
background:var(--track);border-radius:9px;padding:10px 12px}
@media(max-width:480px){.ub-panel{padding:14px}.ub-grid{grid-template-columns:1fr}
.ub-chart canvas{height:230px}.ub-kpis{gap:10px}.ub-kpis b{font-size:14px}}
</style>
"""


UB_JS = r"""
(function () {
  var el = document.getElementById('ubData');
  var cvEl = document.getElementById('ubCanvas');
  if (!el || !cvEl || !window.CanvasRenderingContext2D) return;
  var D;
  try { D = JSON.parse(el.textContent); } catch (e) { return; }
  var periods = D.p || [], series = D.s || [], n = periods.length;
  if (!n || !series.length) return;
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
        '<div><span>平均久期代理</span><b data-ub-k="avg_wam">{} 年</b></div>'
        '<div><span>平均环比</span><b data-ub-k="avg_delta">{} 年</b></div>'
        '<div><span>拉长 / 缩短</span><b data-ub-k="lengthen" data-ub-k2="shorten">{} / {}</b></div>'
        '<div><span>季报明示久期</span><b data-ub-k="explicit">{} 只</b></div>'
        '<div><span>观点与持仓一致</span><b data-ub-k="aligned">{} 只</b></div>'
    ).format(s["total"], s["with_holdings"], s["with_wam"], s["latest"],
             _years(s["avg_wam"]), _sign(s["avg_delta"], 2),
             s["lengthen"], s["shorten"], s["explicit"], s["aligned"])

    chart_table = (
        '<div class="ub-toggle" role="group" aria-label="趋势图或数据表切换">'
        '<button type="button" class="on" data-mode="chart">久期趋势图</button>'
        '<button type="button" data-mode="table">精确数据表</button></div>'
        '<div class="ub-chart" id="ubChartWrap">'
        '<canvas id="ubCanvas" role="img" aria-label="各基金重仓券加权剩余期限趋势"></canvas>'
        '<div class="ub-tip" id="ubTip" hidden></div></div>'
        '<div class="ub-table" id="ubTableWrap" style="display:none">'
        '<table><thead><tr><th>报告期</th>' +
        "".join('<th>{}</th>'.format(data["funds"][c]["short"][:6])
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
        delta_html = ('<em class="{}">{} 年 {}</em>'.format(
            "up" if (f["delta"] or 0) >= 0 else "down",
            _sign(f["delta"], 2), f["direction"]))
        cat = f["category"] or "QDII"
        if "FOF" in cat.upper():
            cat += "（非纯债）"
        tags = ('<span class="hi">观点：{}</span><span>持仓：{}</span>'
                '<span>{}</span><span>覆盖率 {}</span><span>{}</span>').format(
                    f["stance"], f["direction"],
                    "一致" if f["consistency"] == "一致" else f["consistency"],
                    _pct(f["coverage"]), cat)
        if not f["has_holdings"]:
            gap_html = '<div class="ub-gap">持仓数据缺口</div>'
        elif f["parse_gap"]:
            gap_html = '<div class="ub-gap">含到期日券覆盖不足，久期代理不可计算</div>'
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
        top = "".join(
            '<div data-bond="{name}" data-weight="{weight:.2f}" data-years="{years}">'
            '<span>{name}</span><b>{weight:.2f}% / {years}年</b></div>'.format(
                name=x["name"], weight=x["weight"], years=_years(x["years"])) for x in f["top"])
        chg = "".join(
            '<div data-kind="{kind}" data-diff="{diff:+.2f}">'
            '<i>{kind} {bond}</i><span>{prev:+.2f}pp → {cur:+.2f}pp</span></div>'.format(
                kind=x["kind"], diff=x["diff"], bond=x["bond"][:22],
                prev=x["prev"], cur=x["cur"]) for x in f["changes"][:4])
        cards.append(
            '<div class="ub-card" data-fund="{code}" data-name="{name}" '
            'data-category="{category}" data-wam="{wam_raw}" '
            'data-delta="{delta_raw}" data-stance="{stance}" data-direction="{direction}" '
            'data-consistency="{consistency}" data-coverage="{coverage_raw}" '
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
            '<div class="ub-mini"><b>前五大重仓</b>（占净值比 / 剩余期限）<br>{top}</div>'
            '<div class="ub-chg"><b>持仓变化</b><br>{chg}</div>'
            '</div>'.format(
                code=code, color=f["color"], short=f["short"], code6=code[:6],
                name=f["name"], category=f["category"],
                company=f["company"], manager=f["manager"], currency=f["currency"],
                wam=_years(f["wam"]), wam_raw="" if f["wam"] is None else "{:.4f}".format(f["wam"]),
                delta_raw="" if f["delta"] is None else "{:.4f}".format(f["delta"]),
                stance=f["stance"], direction=f["direction"],
                consistency=f["consistency"],
                coverage_raw="" if f["coverage"] is None else "{:.2f}".format(f["coverage"]),
                has_holdings="1" if f["has_holdings"] else "0",
                parse_gap="1" if f["parse_gap"] else "0",
                ex_level=ex["level"] if ex else "",
                delta=delta_html, tags=tags, gap_html=gap_html, explicit_html=explicit_html,
                view=f["view"], url=f["source_url"], source_level=f["source_level"],
                source=f["source"],
                top=top or ("持仓数据缺口" if not f["has_holdings"] else "无可解析到期日债券"),
                chg=chg or "无可比上期"))

    all_changes = sorted(
        [(f["short"], c) for f in data["funds"].values() for c in f["changes"]],
        key=lambda z: abs(z[1]["diff"]), reverse=True)[:12]
    change_list = "".join(
        '<div><i>{} · {} {}</i><span>{:+.2f}pp</span></div>'.format(
            name, c["kind"], c["bond"][:26], c["diff"]) for name, c in all_changes)

    method = (
        '<div class="ub-method"><b>久期计算方法（久期代理，非基金披露久期）</b>'
        '<ol>'
        '<li>取定期报告披露的重仓债券及各自占净值比，作为权重；报告期 {}。</li>'
        '<li>从债券简称解析到期日；剩余期限 =（到期日 − 报告期日）/ {:.2f} 天。</li>'
        '<li>已到期或无明确到期日的债券（如 PERP 永续债）剔除，不参与加权。</li>'
        '<li>久期代理 = Σ(权重 × 剩余期限) / Σ(可解析券权重)，即按权重加权的平均剩余期限。</li>'
        '<li>覆盖率 = 可解析券权重 / 全部重仓券权重；见各卡「覆盖率」，为 0 时久期不可计算。</li>'
        '<li>环比 = 本期久期代理 − 上期久期代理；变动超过 ±{:.2f} 年判为拉长/缩短，否则持平。</li>'
        '<li>观点方向由季报原文关键词派生；「一致/背离」= 观点方向 vs 持仓期限变动方向。</li>'
        '<li>卡片带 ★ 标记者，为季报原文<b>明确说出久期水平</b>的基金（如「拉长久期」「缩短久期」'
        '「中性偏高久期」「久期上升至 6.8 年」）；徽章显示原文方向与具体年数，并摘录原话。'
        '仅提「久期性价比」等未给水平的，不打此标记。</li>'
        '</ol>'
        '<b>为什么是代理</b>：基金季报不披露逐券现金流与修正久期，公开可得的只有重仓券名称、'
        '占净值比与到期日。因此这里算的是「重仓券加权剩余期限」，用于横向比较各基金久期的高低与变化方向，'
        '<b>不是</b>基金的修正久期或 Macaulay 久期，也不等于组合真实利率敏感度。'
        '</div>'
    ).format(s["latest"], DAYS_PER_YEAR, DIR_THRESHOLD)

    note = (
        "口径：久期代理 = 定期报告披露重仓债券按占净值比加权的剩余期限，"
        "不是基金披露的修正久期或 Macaulay 久期；PERP 等无明确到期日的债券剔除，"
        "覆盖率见各基金卡片。观点标签由 2026Q3 报告原文关键词派生；"
        "「一致/背离」比较观点方向与重仓券加权剩余期限的环比方向。"
        "持仓原始数据：{}（抓取 {}，报告期 {}）；观点来源：{}（抓取 {}）。"
        "监控清单：{}（抓取 {}；{}）。"
        "披露有滞后，季报仅披露前五大/前十大重仓，不能代表全部组合。"
    ).format(data["source_holdings"], data["holdings_retrieved_at"], s["latest"],
             data["source_views"], data["views_retrieved_at"],
             data["source_universe"], data["universe_retrieved_at"], data["universe_note"])

    sort_note = (
        '<div class="ub-sort">排序：基金卡片按久期代理由长到短排列；'
        '无可用久期的基金（持仓缺口或期限不可解析）列于末尾。'
        '趋势图与数据表同序。</div>'
    )

    return (
        '<section class="ub-panel">'
        '<div class="ub-h">国内美元债久期监测 <span>基金经理观点 × 重仓券期限变化 · 2026Q3 · 非投资建议</span></div>'
        '<div class="ub-kpis">' + kpis + '</div>' + sort_note
        + chart_table +
        '<div class="ub-grid">' + "".join(cards) + '</div>'
        '<div class="ub-risk"><b>本季调仓摘要（按权重变化绝对值）</b>' + change_list + '</div>'
        + method +
        '<div class="ub-note">' + note + '</div>'
        '<div class="ub-risk">风险提示：美元债基金同时承担利率风险、信用风险与人民币汇率风险；'
        '久期代理仅基于季度重仓披露，可能与真实组合久期显著不同；'
        '基金经理观点属于历史陈述，不代表未来操作。'
        '<br><b>免责声明</b>：以上内容基于公开数据和量化分析，仅供参考，不构成投资建议。'
        '市场有风险，投资需谨慎。任何投资决策应结合个人风险承受能力、资金状况和投资目标独立判断，'
        '必要时咨询持牌专业机构。过往表现不预示未来收益。</div>'
        '</section>'
    )


if __name__ == "__main__":
    d = compute()
    if not d:
        print("compute FAILED")
        raise SystemExit(1)
    print("报告期 {} | 样本 {} | 有持仓 {}".format(
        d["summary"]["latest"], d["summary"]["total"], d["summary"]["with_holdings"]))
    for code in d["order"]:
        f = d["funds"][code]
        print("{:<10} WAM {:>6} Δ {:>7} 观点 {:>6} 持仓 {:>4} {}".format(
            code, _years(f["wam"]), _sign(f["delta"], 2),
            f["stance"], f["direction"], f["consistency"]))
