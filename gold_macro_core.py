#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""黄金宏观择时监控模块（美债 10Y 实际利率 × 全球央行购金双变量，零第三方依赖）。

核心框架（第一性原理）：
1. 黄金无现金流（零票息/零股息），其“抗通胀”本质是对抗「名义利率 < 通胀（实际利率趋零/转负）」的购买力侵蚀；
   当美债 10Y 实际利率（FRED DFII10）高企时，国债/定存本身就能提供丰厚实际利息，黄金无息机会成本极高。
2. 2022 年俄乌冲突与外汇储备冻结后，全球央行购金（“硬通货 / 去美元化储备”）成为独立于实际利率的第二驱动变量，
   在美债实际利率高企阶段仍提供了强劲的底部结构性买盘。
3. 监控策略：
   - 核心触发锚：FRED DFII10（美债 10Y TIPS 实际利率），并拆解 DGS10（10Y 名义利率）与 T10YIE（10Y 盈亏平衡通胀预期）；
   - 五档状态机：
     * HIGH_REAL  (>=2.0% 或未触发拐点的 1.5%–2.0%)：高息压制，观望/持有底仓（不推送 Bark）
     * TREND_TURN (1.5%–2.0% 且 60 日下行 >=50bp 且跌破 MA60)：高位拐点早期雷达（看板黄灯 watch，不刷屏 Bark）
     * ACCUMULATE (0.5% < DFII10 <= 1.5%)：下行压缩·分批建仓区（ops=warn，触发 Bark 提醒）
     * LOW_REAL   (0.0% < DFII10 <= 0.5%)：准负利率·一级击球区（ops=action，触发 Bark 高优推送）
     * NEG_REAL   (DFII10 <= 0.0%)：负实际利率·核心主升击球区（ops=action，触发 Bark 高优推送）
   - 第二变量：世界黄金协会（WGC）全球央行净购金基准（支持 data/gold_cb_demand.json 覆写更新）。
"""
import datetime
import html as _html
import json
import logging
import math
import os
from concurrent.futures import ThreadPoolExecutor

from cache_io import TTLCache, atomic_write_json, data_path, http_get_text, read_json

_logger = logging.getLogger("portfolio.gold_macro")
_CN_TZ = datetime.timezone(datetime.timedelta(hours=8))

BASE = os.path.dirname(os.path.abspath(__file__))
CACHE_FILE = data_path(".gold_macro_cache.json", base_dir=BASE)
CB_OVERRIDE_FILE = data_path("gold_cb_demand.json", base_dir=BASE)
PERM_NAV_CACHE = data_path(".perm_nav_cache.json", base_dir=BASE)
_CACHE = TTLCache(ttl=3600 * 4)

FRED_CSV_URL = "https://fred.stlouisfed.org/graph/fredgraph.csv?id={sid}&cosd={cosd}"
FRED_HEADERS = {"User-Agent": os.environ.get("FRED_USER_AGENT", "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"), "Accept": "text/csv,text/plain,*/*"}
FRED_START = "2003-01-01"

# 阈值常量（单位：%，60 日变动单位：bp）
THR_HIGH = 2.00
THR_ACCUM = 1.50
THR_STRIKE = 0.50
THR_NEG = 0.00
TREND_DROP_BP = -50.0
STALE_CALENDAR_DAYS = 7

# 世界黄金协会（WGC）全球央行年度/最新季度净购金基准（吨，来源：World Gold Council Gold Demand Trends）
DEFAULT_CB_DEMAND = {
    "as_of": "2026-Q3",
    "source": "World Gold Council (Gold Demand Trends Q3 2026)",
    "latest_quarter": "2026 Q3",
    "latest_quarter_tonnes": 321.0,
    "five_year_q_avg_tonnes": 227.0,
    "ytd_label": "2026 Q1–Q3",
    "ytd_tonnes": 675.0,
    "ytd_yoy_pct": 6.0,
    "annual": [
        {"year": "2019", "tonnes": 605.0, "tag": "战前常态"},
        {"year": "2020", "tonnes": 255.0, "tag": "疫情放缓"},
        {"year": "2021", "tonnes": 450.0, "tag": "战前常态"},
        {"year": "2022", "tonnes": 1082.0, "tag": "硬通货拐点"},
        {"year": "2023", "tonnes": 1037.0, "tag": "千吨高位"},
        {"year": "2024", "tonnes": 1045.0, "tag": "千吨高位"},
        {"year": "2025", "tonnes": 863.0, "tag": "持续高位"},
        {"year": "2026*", "tonnes": 675.0, "tag": "Q1-Q3 同比+6%"},
    ],
}


def today_cn():
    return datetime.datetime.now(_CN_TZ).date()


def parse_fred_csv(text):
    """解析 FRED fredgraph.csv 文本为 {YYYY-MM-DD: float}，自动跳过空值与 '.'。"""
    out = {}
    if not text:
        return out
    for idx, line in enumerate(text.splitlines()):
        line = line.strip()
        if not line:
            continue
        if idx == 0 and ("DATE" in line.upper() or "OBSERVATION_DATE" in line.upper()):
            continue
        parts = line.split(",")
        if len(parts) < 2:
            continue
        d = parts[0].strip()
        raw = parts[1].strip()
        if len(d) != 10 or not raw or raw == ".":
            continue
        try:
            v = float(raw)
        except (TypeError, ValueError):
            continue
        if math.isfinite(v):
            out[d] = round(v, 4)
    return out


def _fetch_fred_series(sid, cosd=FRED_START):
    url = FRED_CSV_URL.format(sid=sid, cosd=cosd)
    raw = http_get_text(url, headers=FRED_HEADERS, timeout=20, retries=3, pause=0.4)
    if not raw:
        return None
    parsed = parse_fred_csv(raw)
    return parsed if len(parsed) >= 20 else None


def _load_cb_demand():
    override = read_json(CB_OVERRIDE_FILE)
    if isinstance(override, dict) and isinstance(override.get("annual"), list) and override["annual"]:
        merged = dict(DEFAULT_CB_DEMAND)
        merged.update(override)
        return merged
    return dict(DEFAULT_CB_DEMAND)


def classify_cb_regime(cb_data):
    """评估央行购金（硬通货变量）强弱状态。"""
    q_t = float(cb_data.get("latest_quarter_tonnes") or 0.0)
    avg_t = float(cb_data.get("five_year_q_avg_tonnes") or 200.0)
    if q_t >= 200.0 and q_t >= avg_t * 0.9:
        return {
            "code": "STRONG",
            "label": "央行强托底",
            "detail": "{} 单季净购金 {:.0f} 吨（高于 5 年季均 {:.0f} 吨），{} 累计 {:.0f} 吨（同比 {:+.0f}%），硬通货结构买盘强劲。".format(
                cb_data.get("latest_quarter", ""), q_t, avg_t,
                cb_data.get("ytd_label", "YTD"),
                float(cb_data.get("ytd_tonnes") or 0.0),
                float(cb_data.get("ytd_yoy_pct") or 0.0),
            ),
        }
    if q_t >= 120.0:
        return {
            "code": "NEUTRAL",
            "label": "央行中性买盘",
            "detail": "{} 单季净购金 {:.0f} 吨（5 年季均 {:.0f} 吨），硬通货买盘边际温和。".format(
                cb_data.get("latest_quarter", ""), q_t, avg_t,
            ),
        }
    return {
        "code": "WEAK",
        "label": "央行买盘转弱",
        "detail": "{} 单季净购金降至 {:.0f} 吨，黄金重新回归纯美债实际利率定价主导。".format(
            cb_data.get("latest_quarter", ""), q_t,
        ),
    }


def evaluate_regime(dfii10, ma60=None, chg_60d_bp=None, cb_code="STRONG"):
    """纯函数五档状态机：根据 DFII10 水平 + MA60/60日动量 + 央行状态给出清晰操作信号。"""
    v = float(dfii10)
    below_ma = (ma60 is not None) and (v < float(ma60))
    down_trend = (chg_60d_bp is not None) and (float(chg_60d_bp) <= TREND_DROP_BP) and below_ma
    cb_note = "叠加央行强托底，双引擎共振。" if cb_code == "STRONG" else "当前以实际利率定价为主。"

    if v <= THR_NEG:
        return {
            "code": "NEG_REAL",
            "label": "负实际利率 · 核心击球区",
            "short": "核心击球区",
            "ops_level": "action",
            "tone": "over",
            "bark": True,
            "action_hint": "美债/定存已跑不赢通胀，黄金无息劣势彻底消失；" + cb_note,
        }
    if v <= THR_STRIKE:
        return {
            "code": "LOW_REAL",
            "label": "准负利率 · 一级击球区",
            "short": "一级击球区",
            "ops_level": "action",
            "tone": "over",
            "bark": True,
            "action_hint": "实际利率逼近零轴，历史大周期中黄金常提前启动主升；" + cb_note,
        }
    if v <= THR_ACCUM:
        trend_txt = "且 60 日下行趋势确认，可按计划分批配置。" if down_trend else "机会成本显著下降，可进入分批建仓观察与执行。"
        return {
            "code": "ACCUMULATE",
            "label": "下行压缩 · 分批建仓区",
            "short": "分批建仓区",
            "ops_level": "warn",
            "tone": "accent",
            "bark": True,
            "action_hint": "实际利率脱离高位压制（≤1.5%），" + trend_txt,
        }
    if v < THR_HIGH and down_trend:
        return {
            "code": "TREND_TURN",
            "label": "高位拐点 · 早期雷达预警",
            "short": "拐点预警",
            "ops_level": "watch",
            "tone": "accent",
            "bark": False,
            "action_hint": "实际利率跌破 2.0% 且 60 日回落超 50bp、跌破 MA60，开始脱离高息压制区，纳入重点跟踪。",
        }
    return {
        "code": "HIGH_REAL",
        "label": "高息压制 · 观望/持底仓",
        "short": "高息压制",
        "ops_level": "ok",
        "tone": "under",
        "bark": False,
        "action_hint": "美债实际收益丰厚，黄金无息机会成本高；此阶段金价韧性主要靠央行硬通货购金支撑，保留底仓、不按利率逻辑追高。",
    }


def extract_regime_crossings(dates, values, max_items=16):
    """提取历史 DFII10 关键阈值穿越记录（下穿 1.5% / 0.5% / 0.0% 及重返 >=2.0%）。"""
    if not dates or len(dates) != len(values):
        return []
    events = []
    prev_band = None

    def _band(v):
        if v <= THR_NEG:
            return "NEG_REAL"
        if v <= THR_STRIKE:
            return "LOW_REAL"
        if v <= THR_ACCUM:
            return "ACCUMULATE"
        if v < THR_HIGH:
            return "MID"
        return "HIGH_REAL"

    labels = {
        "NEG_REAL": ("跌破 0.0%", "进入负实际利率核心击球区", "over"),
        "LOW_REAL": ("跌破 0.5%", "进入准负利率一级击球区", "over"),
        "ACCUMULATE": ("跌破 1.5%", "进入分批建仓区", "accent"),
        "HIGH_REAL": ("重返 ≥2.0%", "进入高息压制区", "under"),
    }
    rank = {"NEG_REAL": 0, "LOW_REAL": 1, "ACCUMULATE": 2, "MID": 3, "HIGH_REAL": 4}
    last_ev_idx = -999
    for i, (d, v) in enumerate(zip(dates, values)):
        b = _band(v)
        if prev_band is not None and b != prev_band:
            # 防噪音抖动：至少间隔 15 个交易日再记一次同向/切档穿越
            if (i - last_ev_idx) >= 15:
                if b in ("NEG_REAL", "LOW_REAL", "ACCUMULATE") and rank[b] < rank[prev_band]:
                    tag, desc, tone = labels[b]
                    events.append({"date": d, "val": round(v, 2), "band": b, "tag": tag, "desc": desc, "tone": tone})
                    last_ev_idx = i
                elif b == "HIGH_REAL" and rank[prev_band] <= 3:
                    tag, desc, tone = labels[b]
                    events.append({"date": d, "val": round(v, 2), "band": b, "tag": tag, "desc": desc, "tone": tone})
                    last_ev_idx = i
        prev_band = b
    return list(reversed(events[-max_items:]))


def _load_gold_etf_overlay():
    """可选：直接复用本地 .perm_nav_cache.json 中的 518880 黄金 ETF 复权净值（零额外网络请求）。"""
    d = read_json(PERM_NAV_CACHE)
    if isinstance(d, dict) and isinstance(d.get("navs"), dict):
        g = d["navs"].get("518880")
        if isinstance(g, dict) and len(g) >= 20:
            return g
    return {}


def _fetch_all_fred():
    """并发抓取 FRED DFII10 / DGS10 / T10YIE，失败回退磁盘缓存。"""
    cached = read_json(CACHE_FILE)
    cached_ok = (
        isinstance(cached, dict)
        and isinstance(cached.get("dfii10"), dict)
        and len(cached["dfii10"]) >= 20
    )
    fetched = {}
    with ThreadPoolExecutor(max_workers=3) as ex:
        futs = {sid: ex.submit(_fetch_fred_series, sid) for sid in ("DFII10", "DGS10", "T10YIE")}
        for sid, fut in futs.items():
            try:
                fetched[sid] = fut.result()
            except Exception as exc:
                _logger.warning("fred fetch failed sid=%s err=%s", sid, exc)
                fetched[sid] = None

    if fetched.get("DFII10"):
        dfii10 = fetched["DFII10"]
        dgs10 = fetched.get("DGS10") or (cached.get("dgs10") if cached_ok else {}) or {}
        t10yie = fetched.get("T10YIE") or (cached.get("t10yie") if cached_ok else {}) or {}
        payload = {
            "dfii10": dfii10,
            "dgs10": dgs10,
            "t10yie": t10yie,
            "updated_at": today_cn().isoformat(),
        }
        atomic_write_json(CACHE_FILE, payload)
        return payload, False

    if cached_ok:
        _logger.warning("fred DFII10 unavailable; serving disk cache")
        return cached, True
    return None, True


def compute_from_series(dfii10, dgs10=None, t10yie=None, gold_etf=None, cb_data=None, today=None, from_cache=False):
    """纯函数构建黄金宏观监控数据结构（易于单元测试与离线审计）。"""
    if not isinstance(dfii10, dict) or len(dfii10) < 2:
        return None
    dgs10 = dgs10 or {}
    t10yie = t10yie or {}
    gold_etf = gold_etf or {}
    cb_data = cb_data or _load_cb_demand()
    ref_today = today or today_cn()

    dates = sorted(dfii10.keys())
    vals = [float(dfii10[d]) for d in dates]
    n = len(dates)

    # 滚动 60 日均线
    ma60_list = []
    running = 0.0
    for i, v in enumerate(vals):
        running += v
        if i >= 60:
            running -= vals[i - 60]
        win = min(i + 1, 60)
        ma60_list.append(round(running / win, 4) if i >= 19 else None)

    # 拆解 DGS10 与 T10YIE（若缺 T10YIE 且有 DGS10，自动按 DGS10 - DFII10 还原）
    dgs_list = []
    be_list = []
    for d, rv in zip(dates, vals):
        nv = dgs10.get(d)
        bv = t10yie.get(d)
        if nv is not None:
            nv = float(nv)
        if bv is not None:
            bv = float(bv)
        elif nv is not None:
            bv = round(nv - rv, 4)
        dgs_list.append(round(nv, 4) if nv is not None else None)
        be_list.append(round(bv, 4) if bv is not None else None)

    # 黄金 ETF 518880 归一化对照（仅在共同区间对齐）
    gold_list = []
    gold_dates = [d for d in dates if d in gold_etf and isinstance(gold_etf[d], (int, float)) and gold_etf[d] > 0]
    g_base = float(gold_etf[gold_dates[0]]) if gold_dates else None
    for d in dates:
        if g_base and d in gold_etf and isinstance(gold_etf[d], (int, float)) and gold_etf[d] > 0:
            gold_list.append(round(float(gold_etf[d]) / g_base * 100.0, 2))
        else:
            gold_list.append(None)

    latest_date = dates[-1]
    latest_val = vals[-1]
    latest_ma60 = ma60_list[-1]
    prev_val = vals[-2]
    chg_1d_bp = round((latest_val - prev_val) * 100.0, 1)
    idx_60 = max(0, n - 61)
    chg_60d_bp = round((latest_val - vals[idx_60]) * 100.0, 1) if n > 60 else None
    idx_252 = max(0, n - 253)
    chg_1y_bp = round((latest_val - vals[idx_252]) * 100.0, 1) if n > 252 else None

    # 历史分位（2003 至今）
    below_cnt = sum(1 for x in vals if x <= latest_val)
    pct_all = round(below_cnt / float(n) * 100.0, 1)
    hist_min = min(vals)
    hist_max = max(vals)
    neg_days = sum(1 for x in vals if x <= 0.0)
    neg_ratio = round(neg_days / float(n) * 100.0, 1)

    # 找最近有效 DGS10 / T10YIE
    latest_dgs = next((x for x in reversed(dgs_list) if x is not None), None)
    latest_be = next((x for x in reversed(be_list) if x is not None), None)

    cb_regime = classify_cb_regime(cb_data)
    regime = evaluate_regime(latest_val, ma60=latest_ma60, chg_60d_bp=chg_60d_bp, cb_code=cb_regime["code"])

    # 数据新鲜度检查
    try:
        stale_days = (ref_today - datetime.date.fromisoformat(latest_date)).days
    except Exception:
        stale_days = 0
    is_stale = stale_days > STALE_CALENDAR_DAYS

    crossings = extract_regime_crossings(dates, vals, max_items=14)

    return {
        "start": dates[0],
        "end": latest_date,
        "points": n,
        "dates": dates,
        "dfii10": vals,
        "ma60": ma60_list,
        "dgs10": dgs_list,
        "t10yie": be_list,
        "gold_etf_norm": gold_list,
        "has_gold_etf": bool(gold_dates),
        "latest": {
            "date": latest_date,
            "dfii10": round(latest_val, 2),
            "ma60": round(latest_ma60, 2) if latest_ma60 is not None else None,
            "dgs10": round(latest_dgs, 2) if latest_dgs is not None else None,
            "t10yie": round(latest_be, 2) if latest_be is not None else None,
            "chg_1d_bp": chg_1d_bp,
            "chg_60d_bp": chg_60d_bp,
            "chg_1y_bp": chg_1y_bp,
            "pct_all": pct_all,
            "hist_min": round(hist_min, 2),
            "hist_max": round(hist_max, 2),
            "neg_ratio": neg_ratio,
            "stale_days": stale_days,
            "is_stale": is_stale,
            "from_cache": from_cache,
            "dist_to_accum_bp": round((latest_val - THR_ACCUM) * 100.0, 0),
            "dist_to_neg_bp": round((latest_val - THR_NEG) * 100.0, 0),
        },
        "regime": regime,
        "cb": cb_data,
        "cb_regime": cb_regime,
        "crossings": crossings,
    }


def _compute_uncached():
    raw, from_cache = _fetch_all_fred()
    if not raw:
        return None
    return compute_from_series(
        dfii10=raw.get("dfii10"),
        dgs10=raw.get("dgs10"),
        t10yie=raw.get("t10yie"),
        gold_etf=_load_gold_etf_overlay(),
        cb_data=_load_cb_demand(),
        from_cache=from_cache,
    )


def compute(force=False):
    """返回黄金宏观监控数据 dict（线程安全 Singleflight TTL 缓存）。"""
    return _CACHE.get_or_compute(_compute_uncached, force=force)


def _chart_payload(data):
    payload = {
        "d": data["dates"],
        "r": [round(x, 2) for x in data["dfii10"]],
        "m": [round(x, 2) if x is not None else None for x in data["ma60"]],
        "n": [round(x, 2) if x is not None else None for x in data["dgs10"]],
        "b": [round(x, 2) if x is not None else None for x in data["t10yie"]],
    }
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=False).replace("<", "\\u003c")


CHART_JS = r"""
(function () {
  var C = window.PMChart;
  var dataEl = document.getElementById('gmData');
  var main = document.getElementById('gmCanvas');
  var tip = document.getElementById('gmTip');
  if (!C || !dataEl || !main || !window.CanvasRenderingContext2D) return;
  var D; try { D = JSON.parse(dataEl.textContent); } catch (e) { return; }
  var dates = D.d || [], n = dates.length;
  if (n < 2) return;
  var host = main.closest('.gm-panel') || document.documentElement;
  // 默认展示近 5 年（约 1260 个交易日），可一键切换近1年/近3年/近5年/全部
  var defSpan = Math.min(1260, n - 1);
  var view = { a: Math.max(0, n - 1 - defSpan), b: n - 1 };
  var MINSPAN = Math.min(20, n - 1);
  var hover = -1, pinned = -1, geom = null;

  var LINES = [
    { key: 'r', label: '10Y实际利率 DFII10', color: '--futu', width: 2.2, dash: [], arr: D.r },
    { key: 'm', label: 'DFII10 MA60', color: '--accent', width: 1.4, dash: [4, 3], arr: D.m },
    { key: 'n', label: '10Y名义美债 DGS10', color: '--faint2', width: 1.2, dash: [], arr: D.n },
    { key: 'b', label: '10Y通胀预期 T10YIE', color: '--violet', width: 1.2, dash: [2, 2], arr: D.b }
  ];

  function draw() {
    var env = C.prepCanvas(main); if (!env) return;
    var ctx = env.ctx, w = env.w, h = env.h;
    var padL = w < 420 ? 44 : 52, padR = 16, padT = 14, padB = 28;
    var pw = w - padL - padR, ph = h - padT - padB;
    if (pw <= 10 || ph <= 10) return;
    var i0 = Math.max(0, Math.floor(view.a)), i1 = Math.min(n - 1, Math.ceil(view.b));
    var bd = C.bounds([D.r, D.m, D.n, D.b], i0, i1, [0, 1.5, 2.0], 5);
    var X = function (i) { return padL + pw * (i - view.a) / Math.max(0.0001, view.b - view.a); };
    var Y = function (v) { return padT + ph * (1 - (v - bd.min) / Math.max(0.0001, bd.max - bd.min)); };

    // 负实际利率区间淡色高亮底带（<= 0%）
    if (bd.min < 0) {
      var y0 = Math.max(padT, Y(0));
      var yBot = padT + ph;
      if (yBot > y0) {
        ctx.fillStyle = C.withAlpha(C.cv(host, '--over') || '#d93025', 0.08);
        ctx.fillRect(padL, y0, pw, yBot - y0);
      }
    }
    // 建仓区间淡色底带（0% ~ 1.5%）
    if (bd.max > 0 && bd.min < 1.5) {
      var yTop = Math.max(padT, Y(1.5));
      var yZero = Math.min(padT + ph, Y(0));
      if (yZero > yTop) {
        ctx.fillStyle = C.withAlpha(C.cv(host, '--accent') || '#d97706', 0.05);
        ctx.fillRect(padL, yTop, pw, yZero - yTop);
      }
    }

    // 网格与 Y 轴
    ctx.font = '500 10.5px "DIN Alternate",ui-monospace,"SF Mono",Menlo,sans-serif';
    ctx.textAlign = 'right'; ctx.textBaseline = 'middle';
    for (var v = bd.min; v <= bd.max + bd.step * 0.01; v += bd.step) {
      var gy = Y(v);
      if (gy < padT - 2 || gy > padT + ph + 2) continue;
      var isZero = Math.abs(v) < 0.01;
      C.drawGridY(ctx, host, gy, padL, w, padR, isZero);
      ctx.fillStyle = isZero ? (C.cv(host, '--over') || '#d93025') : (C.cv(host, '--faint2') || '#64748b');
      ctx.fillText(v.toFixed(1) + '%', padL - 7, gy);
    }

    // 关键监控阈值虚线（2.0% / 1.5% / 0.5% / 0.0%）
    [
      { v: 2.0, lbl: '2.0% 压制线', col: '--under' },
      { v: 1.5, lbl: '1.5% 建仓线', col: '--accent' },
      { v: 0.5, lbl: '0.5% 击球线', col: '--over' },
      { v: 0.0, lbl: '0.0% 负利率', col: '--over' }
    ].forEach(function (t) {
      if (t.v < bd.min || t.v > bd.max) return;
      var ty = Y(t.v);
      ctx.save();
      ctx.strokeStyle = C.withAlpha(C.cv(host, t.col) || '#64748b', 0.55);
      ctx.lineWidth = t.v === 0 ? 1.3 : 1;
      ctx.setLineDash(t.v === 0 ? [] : [4, 4]);
      ctx.beginPath(); ctx.moveTo(padL, ty); ctx.lineTo(w - padR, ty); ctx.stroke();
      ctx.fillStyle = C.cv(host, t.col) || '#64748b';
      ctx.textAlign = 'left'; ctx.textBaseline = 'bottom';
      ctx.font = '600 10px system-ui,-apple-system,sans-serif';
      ctx.fillText(t.lbl, padL + 6, ty - 2);
      ctx.restore();
    });

    C.drawXAxis(ctx, host, function (i) { return dates[i]; }, view, i0, i1, w, h, padL, padR, padT, padB, ph, X);

    LINES.forEach(function (L) {
      var col = C.cv(host, L.color) || '#0038d1';
      var pts = [];
      for (var i = i0; i <= i1; i++) {
        var val = L.arr[i];
        pts.push(val == null ? null : { x: X(i), y: Y(val) });
      }
      C.strokePts(ctx, pts, col, L.width, L.dash);
      if (i1 === n - 1 && L.key === 'r') {
        for (var k = pts.length - 1; k >= 0; k--) {
          if (pts[k]) { C.drawEndDot(ctx, host, pts[k].x, pts[k].y, col, 3.0); break; }
        }
      }
    });

    geom = { padL: padL, padR: padR, padT: padT, padB: padB, pw: pw, ph: ph };
    var ai = hover >= 0 ? hover : pinned;
    if (ai >= i0 && ai <= i1) {
      var hx = X(ai);
      C.drawCrosshair(ctx, host, hx, padT, ph, dates[ai], w, h, padB, padL, padR);
      var rows = ['<div class="pf-tip-d">' + dates[ai] + '</div>'];
      LINES.forEach(function (L) {
        var val = L.arr[ai];
        var col = C.cv(host, L.color) || '#0038d1';
        if (val != null) C.drawFocusDot(ctx, host, hx, Y(val), col, L.key === 'r' ? 3.4 : 2.5);
        rows.push('<div><i style="background:' + col + '"></i><span>' + L.label + '</span><em>' +
                  (val == null ? '—' : val.toFixed(2) + '%') + '</em></div>');
      });
      C.placeTip(tip, rows.join(''), hx, w, padT);
    } else if (tip) { tip.style.display = 'none'; }
  }

  var rangeEl = document.getElementById('gmRange');
  var rangeCtrl = C.bindRange(rangeEl, {
    getHi: function () { return n - 1; },
    getDate: function (i) { return dates[i]; },
    view: view,
    getMinSpan: function () { return MINSPAN; },
    onChange: function () { hover = -1; pinned = -1; draw(); }
  });
  C.bindInteractive({
    main: main, view: view,
    getHi: function () { return n - 1; },
    getMinSpan: function () { return MINSPAN; },
    getGeom: function () { return geom; },
    onHover: function (idx) { hover = idx; },
    onClick: function (p) { pinned = p.idx; hover = -1; return true; },
    onReset: function () { view.a = Math.max(0, n - 1 - defSpan); view.b = n - 1; hover = -1; pinned = -1; },
    onViewport: function () { rangeCtrl.sync(); },
    redraw: draw
  });
  draw();
})();
"""


def render_block(data):
    """渲染黄金宏观监控主面板。"""
    if not data or not isinstance(data.get("latest"), dict):
        return ""
    lt = data["latest"]
    reg = data["regime"]
    cb = data["cb"]
    cb_reg = data["cb_regime"]

    def _fmt_bp(v):
        if v is None:
            return "—"
        return "{:+.0f}bp".format(float(v))

    def _fmt_pct(v):
        if v is None:
            return "—"
        return "{:.2f}%".format(float(v))

    tone_var = {
        "over": "var(--over)",
        "accent": "var(--accent)",
        "under": "var(--under)",
    }.get(reg.get("tone"), "var(--ink)")

    stale_badge = (
        '<span class="gm-badge is-warn">数据已滞后 {} 天</span>'.format(lt["stale_days"])
        if lt.get("is_stale") else ""
    )
    cache_badge = '<span class="gm-badge is-muted">离线缓存</span>' if lt.get("from_cache") else ""

    kpis_html = (
        '<div class="gm-kpis">'
        '<div class="gm-kpi"><span>美债 10Y 实际利率 (DFII10)</span>'
        '<b style="color:{tone}">{dfii}</b>'
        '<small>60日 {c60} · 历史分位 {pct:.1f}%</small></div>'
        '<div class="gm-kpi"><span>当前择时状态</span>'
        '<b style="color:{tone}">{short}</b>'
        '<small>距 1.5% 建仓线 {d15:+.0f}bp · 距 0% {d0:+.0f}bp</small></div>'
        '<div class="gm-kpi"><span>利率拆解 (名义 − 通胀预期)</span>'
        '<b>{dgs} − {be}</b>'
        '<small>MA60 {ma60} · 日变动 {c1d}</small></div>'
        '<div class="gm-kpi"><span>央行购金（硬通货变量）</span>'
        '<b style="color:var(--over)">{cb_lbl}</b>'
        '<small>{cb_q} {cb_qt:.0f}吨 · {cb_ytd} {cb_yt:.0f}吨</small></div>'
        '</div>'
    ).format(
        tone=tone_var,
        dfii=_fmt_pct(lt["dfii10"]),
        c60=_fmt_bp(lt["chg_60d_bp"]),
        pct=lt["pct_all"],
        short=_html.escape(reg["short"]),
        d15=lt["dist_to_accum_bp"],
        d0=lt["dist_to_neg_bp"],
        dgs=_fmt_pct(lt["dgs10"]),
        be=_fmt_pct(lt["t10yie"]),
        ma60=_fmt_pct(lt["ma60"]),
        c1d=_fmt_bp(lt["chg_1d_bp"]),
        cb_lbl=_html.escape(cb_reg["label"]),
        cb_q=_html.escape(str(cb.get("latest_quarter", ""))),
        cb_qt=float(cb.get("latest_quarter_tonnes") or 0.0),
        cb_ytd=_html.escape(str(cb.get("ytd_label", "YTD"))),
        cb_yt=float(cb.get("ytd_tonnes") or 0.0),
    )

    banner_html = (
        '<div class="gm-verdict is-{tone}">'
        '<b>{lbl}</b><span>{hint}</span>'
        '</div>'
    ).format(
        tone=_html.escape(reg.get("tone") or "under"),
        lbl=_html.escape(reg["label"]),
        hint=_html.escape(reg["action_hint"]),
    )

    chart_html = (
        '<div class="gm-ctrl">'
        '<div class="gm-legend">'
        '<span><i style="background:var(--futu)"></i>10Y实际利率 DFII10</span>'
        '<span><i class="dash" style="border-color:var(--accent)"></i>MA60</span>'
        '<span><i style="background:var(--faint2)"></i>10Y名义美债 DGS10</span>'
        '<span><i class="dash" style="border-color:var(--violet)"></i>10Y通胀预期 T10YIE</span>'
        '</div>'
        '<div class="pm-range" id="gmRange" role="group" aria-label="时间区间">'
        '<button type="button" data-span="1y">近1年</button>'
        '<button type="button" data-span="3y">近3年</button>'
        '<button type="button" data-span="5y" class="on">近5年</button>'
        '<button type="button" data-span="all">全部(2003+)</button>'
        '</div></div>'
        '<div class="gm-chart"><canvas id="gmCanvas" role="img" aria-label="美债10Y实际利率与通胀预期走势"></canvas>'
        '<div class="pf-tip" id="gmTip"></div></div>'
        '<div class="gm-hint">滚轮缩放 · 拖动平移 · 双击复位 · 浅橙区为 ≤1.5% 分批建仓带，浅红区为 ≤0% 负实际利率核心击球带</div>'
        '<script type="application/json" id="gmData">' + _chart_payload(data) + '</script>'
        '<script>' + CHART_JS + '</script>'
    )

    # 央行购金年度条形对照
    annual = cb.get("annual") or []
    max_t = max([float(x.get("tonnes") or 0.0) for x in annual] + [1000.0])
    cb_bars = []
    for row in annual:
        t = float(row.get("tonnes") or 0.0)
        w_pct = max(4.0, min(100.0, t / max_t * 100.0))
        yr = str(row.get("year") or "")
        is_post22 = yr[:4].isdigit() and int(yr[:4]) >= 2022
        bar_cls = "is-hi" if is_post22 else "is-base"
        cb_bars.append(
            '<div class="gm-cb-row">'
            '<span class="gm-cb-yr">{yr}</span>'
            '<div class="gm-cb-track"><i class="{cls}" style="width:{w:.1f}%"></i></div>'
            '<span class="gm-cb-val">{t:.0f}t</span>'
            '<span class="gm-cb-tag">{tag}</span>'
            '</div>'.format(
                yr=_html.escape(yr), cls=bar_cls, w=w_pct, t=t,
                tag=_html.escape(str(row.get("tag") or "")),
            )
        )

    # 历史阈值穿越表
    cross_rows = []
    for ev in data.get("crossings") or []:
        cross_rows.append(
            '<div class="gm-ev-row">'
            '<span class="gm-ev-dt">{d}</span>'
            '<span class="gm-ev-tag is-{tone}">{tag}</span>'
            '<span class="gm-ev-val">{v:.2f}%</span>'
            '<span class="gm-ev-desc">{desc}</span>'
            '</div>'.format(
                d=_html.escape(ev["date"]),
                tone=_html.escape(ev["tone"]),
                tag=_html.escape(ev["tag"]),
                v=float(ev["val"]),
                desc=_html.escape(ev["desc"]),
            )
        )

    info_grid = (
        '<div class="gm-grid">'
        '<div class="gm-box">'
        '<b>全球央行净购金（2022 后硬通货变量）</b>'
        '<div class="gm-box-sub">{cb_det}</div>'
        '<div class="gm-cb-list">{cb_bars}</div>'
        '<div class="gm-box-foot">口径：{src}（可在 data/gold_cb_demand.json 覆写季度更新）</div>'
        '</div>'
        '<div class="gm-box">'
        '<b>监控逻辑与 Bark 告警阶梯</b>'
        '<div class="gm-rule-list">'
        '<div><i class="dot is-under"></i><b>高息压制（DFII10 ≥ 2.0%）</b>：美债实际利息丰厚，黄金无息机会成本高，保留底仓不追高，不触发 Bark。</div>'
        '<div><i class="dot is-accent"></i><b>拐点预警（1.5%–2.0% 且 60日跌≥50bp 破 MA60）</b>：看板黄灯提醒，暂不刷屏 Bark。</div>'
        '<div><i class="dot is-accent"></i><b>分批建仓（0.5% &lt; DFII10 ≤ 1.5%）</b>：实际利率压缩，进入分批配置区，触发 <b>Bark 推送</b>。</div>'
        '<div><i class="dot is-over"></i><b>强击球区（≤ 0.5% / ≤ 0.0% 负利率）</b>：名义国债跑不赢通胀，叠加央行硬通货变量，触发 <b>Bark 高优推送</b>。</div>'
        '</div>'
        '<b style="margin-top:14px">历史关键阈值穿越（2003 至今 · 负利率占比 {neg:.1f}%）</b>'
        '<div class="gm-ev-list">{cross}</div>'
        '</div>'
        '</div>'
    ).format(
        cb_det=_html.escape(cb_reg["detail"]),
        cb_bars="".join(cb_bars),
        src=_html.escape(str(cb.get("source") or "World Gold Council")),
        neg=lt["neg_ratio"],
        cross="".join(cross_rows) or '<div class="gm-box-sub">暂无穿越记录</div>',
    )

    return (
        '<section class="gm-panel">'
        '<div class="gm-head">'
        '<b>黄金宏观择时监控</b>'
        '<span>FRED DFII10 / DGS10 / T10YIE · {start} → {end}（{pts} 交易日）{stale}{cache}</span>'
        '</div>'
        '{kpis}{banner}{chart}{grid}'
        '<div class="gm-note">'
        '数据来源：美联储圣路易斯分行 FRED 官方日频序列（DFII10 10年期TIPS实际利率、DGS10 10年期名义国债收益率、T10YIE 10年期盈亏平衡通胀预期）与世界黄金协会（WGC）央行购金季报。'
        '历史区间（{start}–{end}）：DFII10 最低 {hmin:.2f}%、最高 {hmax:.2f}%，负利率交易日占比 {neg:.1f}%。本监控为宏观周期辅助工具，不构成投资建议。'
        '</div>'
        '</section>'
    ).format(
        start=_html.escape(data["start"]),
        end=_html.escape(data["end"]),
        pts=data["points"],
        stale=stale_badge,
        cache=cache_badge,
        kpis=kpis_html,
        banner=banner_html,
        chart=chart_html,
        grid=info_grid,
        hmin=lt["hist_min"],
        hmax=lt["hist_max"],
        neg=lt["neg_ratio"],
    )


GM_CSS = """
<style>
.gm-panel{background:var(--card);border:1px solid var(--line);border-radius:8px;
padding:18px 20px;margin-bottom:16px;box-shadow:var(--shadow)}
.gm-head{margin-bottom:14px;display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:8px;
padding-bottom:12px;border-bottom:1px solid var(--line)}
.gm-head b{font-size:var(--text-heading);font-weight:680;letter-spacing:-.015em;color:var(--ink);display:inline-flex;align-items:center;gap:9px}
.gm-head b::before{content:"";width:3.5px;height:16px;border-radius:2px;background:var(--accent);display:inline-block}
.gm-head span{color:var(--muted);font:400 var(--text-sm)/1.3 var(--num);font-variant-numeric:tabular-nums;display:inline-flex;align-items:center;gap:6px;flex-wrap:wrap}
.gm-badge{font-size:11.5px;font-weight:600;padding:2px 7px;border-radius:4px}
.gm-badge.is-warn{background:var(--soft-over);color:var(--over)}
.gm-badge.is-muted{background:var(--surface-2);color:var(--muted)}
.gm-kpis{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:0;margin-bottom:12px;
background:var(--surface);border:1px solid var(--line);border-top:2.5px solid var(--accent);border-radius:7px;overflow:hidden}
.gm-kpi{padding:13px 16px;border-right:1px solid var(--line);display:flex;flex-direction:column;gap:4px;min-width:0}
.gm-kpi:last-child{border-right:0}
.gm-kpi span{font-size:var(--text-sm);color:var(--muted);font-weight:500}
.gm-kpi b{font:700 20px/1.2 var(--num);font-variant-numeric:tabular-nums;color:var(--ink);letter-spacing:-.02em}
.gm-kpi small{font-size:12px;color:var(--faint2);font-variant-numeric:tabular-nums;overflow-wrap:anywhere}
.gm-verdict{display:flex;align-items:baseline;flex-wrap:wrap;gap:8px;padding:11px 14px;border-radius:6px;
margin-bottom:14px;background:var(--surface);border:1px solid var(--line);border-left:3.5px solid var(--under);font-size:var(--text-sm);color:var(--strong)}
.gm-verdict.is-over{border-left-color:var(--over);background:var(--soft-over)}
.gm-verdict.is-accent{border-left-color:var(--accent)}
.gm-verdict b{color:var(--ink);font-weight:700;white-space:nowrap}
.gm-ctrl{display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;margin:4px 0 10px}
.gm-legend{display:flex;gap:8px;flex-wrap:wrap;font-size:var(--text-sm);color:var(--strong);font-weight:550}
.gm-legend span{display:inline-flex;align-items:center;gap:6px;background:var(--surface);border:1px solid var(--line);padding:4px 9px;border-radius:5px}
.gm-legend i{display:inline-block;width:12px;height:3px;border-radius:1px}
.gm-legend i.dash{height:0;border-top:2px dashed;background:none}
.gm-chart{margin:4px 0 2px;position:relative}
.gm-chart canvas{display:block;width:100%;height:300px;touch-action:none}
.gm-hint{color:var(--faint2);font-size:var(--text-sm);margin:6px 0 14px}
.gm-grid{display:grid;grid-template-columns:1fr 1fr;gap:12px;margin-top:6px}
.gm-box{background:var(--surface);border:1px solid var(--line);border-radius:7px;padding:14px 16px;min-width:0}
.gm-box>b{display:block;color:var(--ink);font-size:var(--text-body);font-weight:680;margin-bottom:8px}
.gm-box-sub{font-size:var(--text-sm);color:var(--muted);line-height:1.6;margin-bottom:10px}
.gm-box-foot{font-size:12px;color:var(--faint2);margin-top:10px;line-height:1.5}
.gm-cb-list{display:flex;flex-direction:column;gap:7px}
.gm-cb-row{display:grid;grid-template-columns:46px 1fr 48px 92px;align-items:center;gap:8px;font-size:12.5px;font-variant-numeric:tabular-nums}
.gm-cb-yr{font-weight:650;color:var(--ink);font-family:var(--num)}
.gm-cb-track{height:10px;background:var(--surface-2);border-radius:3px;overflow:hidden}
.gm-cb-track i{display:block;height:100%;border-radius:3px}
.gm-cb-track i.is-hi{background:var(--accent)}
.gm-cb-track i.is-base{background:var(--faint2);opacity:.6}
.gm-cb-val{text-align:right;font-weight:700;color:var(--ink);font-family:var(--num)}
.gm-cb-tag{font-size:11.5px;color:var(--muted);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.gm-rule-list{display:flex;flex-direction:column;gap:7px;font-size:var(--text-sm);color:var(--strong);line-height:1.55}
.gm-rule-list .dot{display:inline-block;width:8px;height:8px;border-radius:2px;margin-right:7px;vertical-align:middle}
.gm-rule-list .dot.is-over{background:var(--over)}
.gm-rule-list .dot.is-accent{background:var(--accent)}
.gm-rule-list .dot.is-under{background:var(--under)}
.gm-ev-list{max-height:200px;overflow-y:auto;border:1px solid var(--line);border-radius:5px;background:var(--card);padding:4px 10px}
.gm-ev-row{display:flex;align-items:center;gap:8px;padding:5px 0;border-bottom:1px solid var(--grid-line);font-size:12.5px;font-variant-numeric:tabular-nums;flex-wrap:wrap}
.gm-ev-row:last-child{border-bottom:0}
.gm-ev-dt{font-family:var(--num);color:var(--muted);font-weight:600}
.gm-ev-tag{font-size:11.5px;font-weight:700;padding:1px 6px;border-radius:4px}
.gm-ev-tag.is-over{background:var(--soft-over);color:var(--over)}
.gm-ev-tag.is-accent{background:var(--surface-2);color:var(--accent)}
.gm-ev-tag.is-under{background:var(--soft-ok);color:var(--under)}
.gm-ev-val{font-family:var(--num);font-weight:700;color:var(--ink)}
.gm-ev-desc{color:var(--muted);flex:1;min-width:120px}
.gm-note{color:var(--muted);font-size:var(--text-sm);margin-top:14px;padding-top:12px;border-top:1px solid var(--line);line-height:1.65}
@media(max-width:900px){
.gm-kpis{grid-template-columns:repeat(2,minmax(0,1fr))}
.gm-kpi{border-bottom:1px solid var(--line)}
.gm-grid{grid-template-columns:1fr}
}
@media(max-width:600px){
.gm-panel{padding:14px 12px}
.gm-kpi b{font-size:17px}
.gm-chart canvas{height:240px}
.gm-cb-row{grid-template-columns:42px 1fr 44px 76px;gap:6px;font-size:12px}
}
</style>
"""


if __name__ == "__main__":
    res = compute(force=True)
    if not res:
        print("黄金宏观监控抓取失败")
    else:
        lt = res["latest"]
        print("日期 {} DFII10={:.2f}% (MA60={}) DGS10={} T10YIE={} 状态={}".format(
            lt["date"], lt["dfii10"], lt["ma60"], lt["dgs10"], lt["t10yie"], res["regime"]["label"]))
