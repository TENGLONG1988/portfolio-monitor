#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""永久组合（境内 ETF 复刻版）净值走势图 —— 独立派生模块。

优化要点：
- 线程安全 Singleflight TTL 缓存 + 原子磁盘缓存（cache_io）。
- 修复 1 月跨年增量缺口：回看 30 天跨越自然年时，自动抓取 [start_year..this_year] 全部涉及年份。
- 统计口径统一调用 metrics.nav_stats；前端图表复用 PMChart 共用内核。
- 净值口径升级为复权净值 FQJZ（按东财官方 JZZZL 分红再投资日收益率连乘还原；缺失时回退 LJJZ）。
"""
import datetime
import json
import math
import os
import time
from concurrent.futures import ThreadPoolExecutor

from cache_io import TTLCache, atomic_write_json, data_path, http_get_text, read_json
from metrics import RF, nav_stats

_CN_TZ = datetime.timezone(datetime.timedelta(hours=8))


def today_cn():
    return datetime.datetime.now(_CN_TZ).date()


BASE = os.path.dirname(os.path.abspath(__file__))
NAV_API = "https://api.fund.eastmoney.com/f10/lsjz?fundCode={code}&pageIndex={p}&pageSize=20&startDate={s}&endDate={e}"
NAV_HEADERS = {"User-Agent": "Mozilla/5.0", "Referer": "https://fundf10.eastmoney.com/"}

LEGS = [
    {"code": "513500", "name": "标普500ETF",       "weight": 0.125, "role": "股票·标普500"},
    {"code": "513100", "name": "纳指ETF",          "weight": 0.125, "role": "股票·纳指100"},
    {"code": "511260", "name": "十年国债ETF",      "weight": 0.25,  "role": "长期债·10年国债"},
    {"code": "518880", "name": "黄金ETF",          "weight": 0.25,  "role": "黄金"},
    {"code": "511010", "name": "国债ETF国泰",      "weight": 0.25,  "role": "短债·国债5年"},
]
assert abs(sum(l["weight"] for l in LEGS) - 1.0) < 1e-9, "权重必须合计 100%"

NATIVE_BAND = 0.35 / 0.25 - 1
REBAL_COST_RATE = 0.0005  # 单边万 5（含 ETF 佣金与盘口价差/滑点）
assert abs((1 - 0.15 / 0.25) - NATIVE_BAND) < 1e-9, "原生上下界应给出同一相对带"

REBAL_BANDS = [
    {"key": "native", "label": "原生 ±40%", "mode": "rel",   "band": NATIVE_BAND,
     "color": "var(--brand)", "unit": "相对"},
    {"key": "rb10",   "label": "10% 偏离",  "mode": "combo", "band": 10.0,
     "color": "var(--accent)", "unit": "pp"},
    {"key": "rb8",    "label": "8% 偏离",   "mode": "combo", "band": 8.0,
     "color": "var(--over)", "unit": "pp"},
]

_CACHE = TTLCache(ttl=1800)
_TTL = 1800
_NAV_CACHE = data_path(".perm_nav_cache.json", base_dir=BASE)


def _fetch_page(code, p, s, e, retries=3):
    raw = http_get_text(NAV_API.format(code=code, p=p, s=s, e=e),
                        headers=NAV_HEADERS, timeout=15, retries=retries, pause=0.1)
    if not raw:
        return None
    try:
        return json.loads(raw)
    except Exception:
        return None


def build_fqjz_series(raw_rows, anchor_nav=None):
    """将东财逐日 {date: {'ljjz': float, 'jzzzl': float|None}} 还原为分红再投资复权净值 FQJZ。

    - 优先按东财官方分红再投资日收益率 JZZZL（%）连乘：fq[t] = fq[t-1] * (1 + jzzzl / 100)。
    - 若某日缺 JZZZL 或输入为旧版纯浮点字典，自动回退 LJJZ 比值。
    """
    if not raw_rows:
        return {}
    dates = sorted(raw_rows)
    out = {}
    prev_fq = None
    prev_ljjz = None
    for d in dates:
        rec = raw_rows[d]
        if isinstance(rec, dict):
            ljjz = rec.get("ljjz")
            jzzzl = rec.get("jzzzl")
        else:
            ljjz = float(rec)
            jzzzl = None
        if prev_fq is None:
            if anchor_nav is not None and float(anchor_nav) > 0:
                fq = float(anchor_nav)
            elif ljjz is not None and float(ljjz) > 0:
                fq = float(ljjz)
            else:
                fq = 1.0
        elif jzzzl is not None and jzzzl > -99.0:
            fq = prev_fq * (1.0 + float(jzzzl) / 100.0)
        elif ljjz is not None and float(ljjz) > 0 and prev_ljjz and prev_ljjz > 0:
            fq = prev_fq * (float(ljjz) / float(prev_ljjz))
        else:
            fq = prev_fq
        out[d] = round(fq, 6)
        prev_fq = fq
        if ljjz is not None and float(ljjz) > 0:
            prev_ljjz = float(ljjz)
    return out


def _extract_rows(data, seg):
    rows = (data.get("Data") or {}).get("LSJZList") or []
    for x in rows:
        fsrq = x.get("FSRQ")
        if not fsrq:
            continue
        ljjz = None
        for key in ("LJJZ", "DWJZ"):
            raw_v = x.get(key)
            if raw_v in (None, "", "--"):
                continue
            try:
                val = float(raw_v)
            except (TypeError, ValueError):
                continue
            if math.isfinite(val) and val > 0:
                ljjz = val
                break
        if ljjz is None:
            continue
        jzzzl = None
        raw_r = x.get("JZZZL")
        if raw_r not in (None, "", "--"):
            try:
                rval = float(raw_r)
                if math.isfinite(rval):
                    jzzzl = rval
            except (TypeError, ValueError):
                jzzzl = None
        seg[fsrq] = {"ljjz": ljjz, "jzzzl": jzzzl}
    return len(rows)


def _fetch_range_raw(code, s, e):
    """抓指定日期区间原始净值记录 [s, e]（含 LJJZ 与 JZZZL）。None 表示该段不完整。"""
    first = _fetch_page(code, 1, s, e)
    if first is None:
        return None
    total = int(first.get("TotalCount") or 0)
    seg = {}
    n1 = _extract_rows(first, seg)
    raw_seen = n1
    if not n1 or (total and raw_seen >= total):
        if total and raw_seen < total * 0.99:
            return None
        return seg
    if total > n1:
        pages = list(range(2, (total + n1 - 1) // n1 + 1))
        with ThreadPoolExecutor(max_workers=min(4, len(pages))) as ex:
            results = list(ex.map(lambda pg: _fetch_page(code, pg, s, e), pages))
        for data in results:
            if data is None:
                return None
            raw_seen += _extract_rows(data, seg)
    else:
        p = 2
        while True:
            data = _fetch_page(code, p, s, e)
            if data is None:
                return None
            got = _extract_rows(data, seg)
            if not got:
                break
            raw_seen += got
            p += 1
    if total and raw_seen < total * 0.99:
        return None
    return seg


def _fetch_range(code, s, e):
    """抓指定日期区间复权净值 FQJZ [s, e]。返回 {date: fqjz}；None 表示该段不完整。"""
    raw = _fetch_range_raw(code, s, e)
    if raw is None:
        return None
    return build_fqjz_series(raw)


def _fetch_seg(code, year):
    """抓某一自然年原始净值记录。返回 {date: {'ljjz', 'jzzzl'}}；None 表示该段不完整。"""
    return _fetch_range_raw(code, "{}-01-01".format(year), "{}-12-31".format(year))


def _fetch_one(code):
    """抓单只全部历史并还原为分红再投资复权净值 FQJZ -> {date: fqjz}。"""
    this_year = today_cn().year
    years = list(range(2010, this_year + 1))

    def _one_year(year):
        for _ in range(3):
            seg = _fetch_seg(code, year)
            if seg is not None:
                return seg
        raise RuntimeError("{} {} 年数据抓取失败".format(code, year))

    raw_all = {}
    with ThreadPoolExecutor(max_workers=min(6, len(years))) as ex:
        for seg in ex.map(_one_year, years):
            raw_all.update(seg)
    return build_fqjz_series(raw_all)


def fetch_incremental_codes(codes, cached):
    """增量抓取指定基金列表（回看 30 天，按重叠锚点无缝续接 FQJZ 复权净值）。"""
    last = min(max(cached[c]) for c in codes)
    start = (datetime.date.fromisoformat(last) - datetime.timedelta(days=30)).isoformat()
    end = today_cn().isoformat()

    with ThreadPoolExecutor(max_workers=min(len(codes), 8)) as ex:
        segs = list(ex.map(lambda code: _fetch_range_raw(code, start, end), codes))
    if any(s is None for s in segs):
        raise RuntimeError("增量抓取失败")
    navs = {c: dict(cached[c]) for c in codes}
    for c, raw_seg in zip(codes, segs):
        overlap = sorted(d for d in raw_seg if d in navs[c])
        if overlap:
            anchor_d = overlap[0]
            sub_raw = {d: raw_seg[d] for d in raw_seg if d >= anchor_d}
            stitched = build_fqjz_series(sub_raw, anchor_nav=navs[c][anchor_d])
            navs[c].update({k: v for k, v in stitched.items() if k >= anchor_d})
        else:
            stitched = build_fqjz_series(raw_seg)
            navs[c].update({k: v for k, v in stitched.items() if k >= start})
    return navs


def _load_nav_cache():
    d = read_json(_NAV_CACHE)
    if not isinstance(d, dict) or not isinstance(d.get("navs"), dict):
        return None
    navs = d["navs"]
    if all(isinstance(navs.get(l["code"]), dict) and navs[l["code"]] for l in LEGS):
        return navs
    return None


def _fetch_all():
    codes = [l["code"] for l in LEGS]
    cached = _load_nav_cache()
    if cached:
        try:
            navs = fetch_incremental_codes(codes, cached)
            atomic_write_json(_NAV_CACHE, {"navs": navs})
        except Exception:
            navs = cached
    else:
        try:
            with ThreadPoolExecutor(max_workers=5) as ex:
                vals = list(ex.map(_fetch_one, codes))
        except Exception:
            return None
        navs = dict(zip(codes, vals))
        if any(not navs.get(c) for c in codes):
            return None
        atomic_write_json(_NAV_CACHE, {"navs": navs})
    if any(not navs.get(c) for c in codes):
        return None
    return navs


def _compute_uncached():
    navs = _fetch_all()
    if not navs:
        return None
    codes = [l["code"] for l in LEGS]
    common = set(navs[codes[0]])
    for c in codes[1:]:
        common &= set(navs[c])
    if len(common) < 2:
        return None
    dates = sorted(common)
    start, end = dates[0], dates[-1]
    weights = [l["weight"] for l in LEGS]
    if any(navs[c][start] <= 0 for c in codes):
        return None

    def _shares_at(d, total):
        return [w * total / navs[c][d] for w, c in zip(weights, codes)]

    def _replay(mode, band, cost_rate=REBAL_COST_RATE):
        sh = _shares_at(start, 1.0)
        raw, events = [], []
        pending_rebal = False
        for i, d in enumerate(dates):
            mkt = [s * navs[c][d] for s, c in zip(sh, codes)]
            v = sum(mkt)
            if pending_rebal:
                # 严格次日收盘执行，并按实际换手双边扣除交易摩擦（单边 cost_rate）
                tgt_mkt = [w * v for w in weights]
                traded = sum(abs(t - m) for t, m in zip(tgt_mkt, mkt))
                v = max(1e-9, v - traded * cost_rate)
                sh = _shares_at(d, v)
                mkt = [s * navs[c][d] for s, c in zip(sh, codes)]
                pending_rebal = False
            raw.append(v)
            cur_w = [m / v for m in mkt]
            if mode == "rel":
                dev = max(abs(w / t - 1.0) for w, t in zip(cur_w, weights))
                dev_disp = dev * 100.0
                worst = max(range(len(LEGS)), key=lambda k: abs(cur_w[k] / weights[k] - 1.0))
            else:
                dev = sum(abs(t * 100.0 - a * 100.0) for t, a in zip(weights, cur_w)) / 2.0
                dev_disp = dev
                worst = max(range(len(LEGS)), key=lambda k: abs(cur_w[k] - weights[k]))
            if dev > band:
                exec_d = dates[i + 1] if i + 1 < len(dates) else None
                snap = [{"w": cur_w[k] * 100.0,
                         "r": (navs[c][d] / navs[c][start] - 1.0) * 100.0}
                        for k, c in enumerate(codes)]
                events.append({"date": d, "exec_date": exec_d, "dev": dev_disp, "mode": mode,
                               "leg": LEGS[worst]["name"], "weight": cur_w[worst] * 100.0,
                               "target": weights[worst] * 100.0, "snap": snap})
                pending_rebal = True
        base = raw[0]
        last_state = {
            "date": dates[-1], "dev": round(dev_disp, 2),
            "unit": "%" if mode == "rel" else "pp",
            "worst_leg": LEGS[worst]["name"],
            "worst_weight": round(cur_w[worst] * 100.0, 2),
            "worst_target": round(weights[worst] * 100.0, 2),
            "weights": [{"code": codes[k], "name": LEGS[k]["name"],
                         "w": round(cur_w[k] * 100.0, 2),
                         "t": round(weights[k] * 100.0, 2)} for k in range(len(codes))],
        }
        return [v / base * 100.0 for v in raw], events, last_state

    values_bh, _, _ = _replay("combo", float("inf"))
    runs = {}
    for cfg in REBAL_BANDS:
        vals, ev, lst = _replay(cfg["mode"], cfg["band"])
        runs[cfg["key"]] = dict(nav_stats(vals, dates, rf=RF), values=vals, events=ev,
                                band=cfg["band"], label=cfg["label"], latest=lst)
    st_bh = nav_stats(values_bh, dates, rf=RF)
    st_main = runs["native"]
    all_events = []
    for cfg in REBAL_BANDS:
        for e in runs[cfg["key"]]["events"]:
            all_events.append(dict(e, band_label=cfg["label"]))
    all_events.sort(key=lambda e: (e["date"], e["band_label"]))

    return {
        "dates": dates, "values": st_main["values"], "values_bh": values_bh,
        "start": start, "end": end, "points": len(dates),
        "total_ret": st_main["ret"], "ann": st_main["ann"], "mdd": st_main["mdd"],
        "sharpe": st_main["sharpe"], "vol": st_main["vol"],
        "bh_ret": st_bh["ret"], "bh_ann": st_bh["ann"], "bh_mdd": st_bh["mdd"],
        "bh_sharpe": st_bh["sharpe"], "bh_vol": st_bh["vol"],
        "band": NATIVE_BAND * 100.0, "events": st_main["events"],
        "all_events": all_events,
        "runs": runs, "bands": REBAL_BANDS, "rf": RF,
        "n_legs": len(LEGS),
    }


def compute(force=False):
    """返回合成结果 dict，失败返回 None（线程安全 Singleflight TTL 缓存）。"""
    return _CACHE.get_or_compute(_compute_uncached, force=force)


def _chart_payload(series, iv_series=None):
    idx = {d: i for i, d in enumerate(series["dates"])}
    style = {
        "bh": ("买入持有", "--faint2", [4, 3], 1.2),
        "native": ("原生 ±40%", "--brand", [], 2),
        "rb10": ("10% 偏离", "--accent", [], 1.5),
        "rb8": ("8% 偏离", "--over", [], 1.5),
    }
    legs = [{"code": l["code"], "name": l["name"], "role": l["role"],
             "t": round(l["weight"] * 100.0, 2)} for l in LEGS]
    lines = []
    for key in ["bh"] + [c["key"] for c in series["bands"]]:
        label, color, dash, width = style[key]
        if key == "bh":
            vals, ev_raw = series["values_bh"], []
        else:
            vals = series["runs"][key]["values"]
            ev_raw = series["runs"][key]["events"]
        ev = []
        for e in ev_raw:
            if e["date"] not in idx:
                continue
            ev.append({"i": idx[e["date"]], "d": e["date"],
                       "dev": round(e["dev"], 2),
                       "unit": "%" if e.get("mode") == "rel" else "pp",
                       "s": [[round(x["w"], 2), round(x["r"], 2)] for x in e["snap"]]})
        # 固定精度序列化：消除浮点累加末位抖动导致的页面 ETag 不稳定（不影响展示精度）
        lines.append({"key": key, "label": label, "color": color, "dash": dash,
                      "width": width,
                      "v": [round(x, 9) if isinstance(x, (int, float)) else x for x in vals],
                      "ev": ev})
    if iv_series:
        # IV+动量双因子曲线对齐到主序列日期；缺失点用 None（图表跳过）
        imap = dict(zip(iv_series["dates"], iv_series["values"]))
        ivals = [round(imap[d], 4) if d in imap else None for d in series["dates"]]
        ievents = []
        for e in iv_series.get("events", []):
            if e["date"] in idx:
                ievents.append({"i": idx[e["date"]], "d": e["date"],
                                "exec_d": e.get("exec_date") or "",
                                "cat": e.get("cat") or "",
                                "dev": 0, "unit": "", "s": [], "act": e["action"],
                                "leg": e["leg"], "iv": e["iv"], "mom": e["mom"]})
        lines.append({"key": "ivmom", "label": "IV+动量双因子", "color": "--violet",
                      "dash": [], "width": 2.2, "v": ivals, "ev": ievents})
    return json.dumps({"d": series["dates"], "legs": legs, "lines": lines},
                      separators=(",", ":"), ensure_ascii=False)


CHART_JS = r"""
(function () {
  var C = window.PMChart;
  var dataEl = document.getElementById('pfData');
  if (!C || !dataEl || !window.CanvasRenderingContext2D) return;
  var D; try { D = JSON.parse(dataEl.textContent); } catch (e) { return; }
  var dates = D.d, lines = D.lines, legs = D.legs || [], n = dates.length;
  if (!n) return;
  var main = document.getElementById('pfCanvas'), tip = document.getElementById('pfTip'), snap = document.getElementById('pfSnap');
  var fs = document.getElementById('pfFs'), fsCanvas = document.getElementById('pfFsCanvas');
  var fsTip = document.getElementById('pfFsTip'), fsSnap = document.getElementById('pfFsSnap');
  if (!main) return;
  var host = main.closest('.perm-panel') || document.documentElement;
  var view = { a: 0, b: n - 1 }, MINSPAN = Math.min(15, n - 1);
  var hover = -1, pinned = -1, selected = null, gMain = null, gFs = null;
  var primaryKey = lines.some(function (L) { return L.key === 'native'; }) ? 'native' : 'rb10';

  function hideSnaps() {
    if (snap) snap.hidden = true;
    if (fsSnap) fsSnap.hidden = true;
    selected = null;
  }
  function draw(canvas, tipEl, hoverIdx) {
    var env = C.prepCanvas(canvas); if (!env) return null;
    var ctx = env.ctx, w = env.w, h = env.h;
    var padL = w < 420 ? 48 : 56, padR = 16, padT = 14, padB = 28;
    var pw = w - padL - padR, ph = h - padT - padB;
    var i0 = Math.max(0, Math.floor(view.a)), i1 = Math.min(n - 1, Math.ceil(view.b));
    var bd = C.bounds(lines.map(function (L) { return L.v; }), i0, i1, [100], 5);
    var X = function (i) { return padL + pw * (i - view.a) / Math.max(0.0001, view.b - view.a); };
    var Y = function (v) { return padT + ph * (1 - (v - bd.min) / Math.max(0.0001, bd.max - bd.min)); };
    ctx.font = '500 10.5px "DIN Alternate",ui-monospace,"SF Mono",Menlo,sans-serif'; ctx.lineWidth = 1;
    var hit100 = false;
    for (var v = bd.min; v <= bd.max + bd.step * 0.001; v += bd.step) {
      var gy = Y(v);
      var isZ = Math.abs(v - 100) < 0.01;
      if (isZ) hit100 = true;
      C.drawGridY(ctx, host, gy, padL, w, padR, isZ);
      ctx.fillStyle = isZ ? (C.cv(host, '--strong') || '#475569') : (C.cv(host, '--faint2') || '#64748b');
      ctx.textAlign = 'right'; ctx.textBaseline = 'middle';
      ctx.fillText(C.fmt(v - 100, 0) + '%', padL - 8, gy);
    }
    if (!hit100 && bd.min < 100 && bd.max > 100) {
      C.drawGridY(ctx, host, Y(100), padL, w, padR, true);
    }
    C.drawXAxis(ctx, host, function (i) { return dates[i]; }, view, i0, i1, w, h, padL, padR, padT, padB, ph, X);
    lines.forEach(function (L) {
      var col = C.cv(host, L.color);
      var pts = [];
      for (var i = i0; i <= i1; i++) pts.push({ x: X(i), y: Y(L.v[i]) });
      if (L.key === primaryKey) {
        C.fillArea(ctx, pts, padT + ph, padT, col, 0.13);
      }
      C.strokePts(ctx, pts, col, L.key === primaryKey ? 2.2 : L.width, L.dash);
      if (i1 === n - 1 && pts.length && (!L.dash || !L.dash.length)) {
        var lp = pts[pts.length - 1];
        C.drawEndDot(ctx, host, lp.x, lp.y, col, L.key === primaryKey ? 3.0 : 2.3);
      }
      var baseR = L.key === 'native' ? 4.8 : 3.5;
      var dotR = Math.min(Math.max(baseR, baseR + (MINSPAN / Math.max(1, view.b - view.a) - 1) * 3), L.key === 'native' ? 9 : 7);
      L.ev.forEach(function (e) {
        if (e.i < i0 || e.i > i1) return;
        if (L.key === 'native') {
          ctx.strokeStyle = C.withAlpha(col, 0.30); ctx.lineWidth = 1; ctx.setLineDash([2, 3]);
          ctx.beginPath(); ctx.moveTo(X(e.i), padT); ctx.lineTo(X(e.i), padT + ph); ctx.stroke(); ctx.setLineDash([]);
        }
        var isSel = selected && selected.line.key === L.key && selected.ev === e;
        var ex = X(e.i), ey = Y(L.v[e.i]), r = isSel ? dotR + 2 : dotR;
        ctx.beginPath(); ctx.arc(ex, ey, r + 3.2, 0, Math.PI * 2);
        ctx.fillStyle = C.withAlpha(col, isSel ? 0.28 : 0.16); ctx.fill();
        ctx.beginPath(); ctx.arc(ex, ey, r, 0, Math.PI * 2);
        ctx.fillStyle = col; ctx.fill();
        ctx.strokeStyle = C.cv(host, '--card') || '#fff'; ctx.lineWidth = isSel ? 2.4 : 1.7; ctx.stroke();
      });
    });
    if (hoverIdx >= i0 && hoverIdx <= i1) {
      var hx = X(hoverIdx);
      C.drawCrosshair(ctx, host, hx, padT, ph, dates[hoverIdx], w, h, padB, padL, padR);
      lines.forEach(function (L) {
        C.drawFocusDot(ctx, host, hx, Y(L.v[hoverIdx]), C.cv(host, L.color), 3.1);
      });
      var rows = ['<div class="pf-tip-d">' + dates[hoverIdx] + '</div>'];
      lines.forEach(function (L) {
        var hitEvs = L.ev.filter(function (e) { return e.i === hoverIdx; });
        var evTag = '';
        if (hitEvs.length) {
          evTag = ' <b>' + hitEvs.map(function (e) {
            return e.act ? ((e.cat ? e.cat + '·' : '') + e.act) : '再平衡';
          }).join(' / ') + '</b>';
        }
        rows.push('<div><i style="background:' + C.cv(host, L.color) + '"></i><span>' + L.label + evTag + '</span>' +
                  '<em>' + (L.v[hoverIdx] == null ? '—' : C.fmt(L.v[hoverIdx] - 100, 1) + '%') + '</em></div>');
      });
      C.placeTip(tipEl, rows.join(''), hx, w, padT);
    } else if (tipEl) { tipEl.style.display = 'none'; }
    return { padL: padL, pw: pw, padT: padT, ph: ph, bd: bd };
  }
  function redraw() {
    var ai = hover >= 0 ? hover : pinned;
    gMain = draw(main, tip, ai);
    if (fs && !fs.hidden) gFs = draw(fsCanvas, fsTip, ai);
  }
  function hitEvent(px, py, g) {
    if (!g || !g.bd) return null;
    var best = null, bestD = 18 * 18, bd = g.bd;
    lines.forEach(function (L) {
      L.ev.forEach(function (e) {
        if (e.i < view.a || e.i > view.b) return;
        var hx = g.padL + g.pw * (e.i - view.a) / Math.max(0.0001, view.b - view.a);
        var hy = g.padT + g.ph * (1 - (L.v[e.i] - bd.min) / Math.max(0.0001, bd.max - bd.min));
        var dd = (px - hx) * (px - hx) + (py - hy) * (py - hy);
        if (dd < bestD) { bestD = dd; best = { line: L, ev: e, x: hx, y: hy }; }
      });
    });
    return best;
  }
  function showSnap(hit, snapEl, canvas) {
    if (!snapEl || !hit) return;
    var e = hit.ev, L = hit.line;
    var html = ['<div class="pf-snap-h">' + e.d + ' · ' + L.label + ' 触发</div>'];
    if (e.act) {
      var sameDay = L.ev.filter(function (x) { return x.i === e.i && x.act; });
      sameDay.forEach(function (ev) {
        var nm = ev.cat || '';
        if (!nm) legs.forEach(function (lg) { if (lg.code === ev.leg) nm = lg.name; });
        var exTxt = ev.exec_d ? (' · 次日 ' + ev.exec_d + ' 执行') : '';
        html.push('<div class="pf-snap-sub">' + nm + ' ' + ev.act +
                  ' · 前日美盘IV ' + C.fmt(ev.iv, 1) + ' · 月动量 ' + C.fmt(ev.mom, 2) + '%' + exTxt + '</div>');
      });
    } else {
      html.push('<div class="pf-snap-sub">触发偏离 ' + C.fmt(e.dev, 2) + e.unit +
              ' · 组合收益 ' + C.fmt(L.v[e.i] - 100, 1) + '%</div>',
              '<div class="pf-snap-hd"><span>基金</span><span>当时占比</span><span>累计收益</span></div>');
    legs.forEach(function (lg, k) {
      var s = e.s[k] || [0, 0];
      html.push('<div class="pf-snap-row"><span>' + lg.name + '</span>' +
                '<span>' + s[0].toFixed(1) + '%</span>' +
                '<span style="color:' + (s[1] >= 0 ? 'var(--over)' : 'var(--under)') + '">' +
                C.fmt(s[1], 1) + '%</span></div>');
    });
    }
    html.push('<div class="pf-snap-x">点击空白处收起</div>');
    snapEl.innerHTML = html.join('');
    snapEl.hidden = false;
    var r = canvas.getBoundingClientRect();
    var left = r.left + hit.x + 14, top = r.top + hit.y - 20;
    if (left + 236 > window.innerWidth) left = r.left + hit.x - 244;
    if (top + 200 > window.innerHeight) top = window.innerHeight - 210;
    snapEl.style.left = Math.max(6, left) + 'px';
    snapEl.style.top = Math.max(6, top) + 'px';
  }
  var rangeCtrl = C.bindRange(document.getElementById('pfRange'), {
    getHi: function () { return n - 1; },
    getDate: function (i) { return dates[i]; },
    view: view,
    getMinSpan: function () { return MINSPAN; },
    onChange: function () { hover = -1; pinned = -1; hideSnaps(); redraw(); }
  });
  C.bindInteractive({
    main: main, fs: fs, fsCanvas: fsCanvas,
    fsClose: document.getElementById('pfFsClose'),
    fsReset: document.getElementById('pfFsReset'),
    view: view, getHi: function () { return n - 1; }, getMinSpan: function () { return MINSPAN; },
    getGeom: function (isFs) { return isFs ? gFs : gMain; },
    onHover: function (idx) { hover = idx; },
    onClick: function (p, g, isFs, canvas) {
      pinned = p.idx; hover = -1;
      var hit = hitEvent(p.x, p.y, g);
      if (hit) { selected = { line: hit.line, ev: hit.ev }; showSnap(hit, isFs ? fsSnap : snap, canvas); return true; }
      hideSnaps(); return false;
    },
    onReset: function () { view.a = 0; view.b = n - 1; hover = -1; pinned = -1; hideSnaps(); },
    onViewport: function () { rangeCtrl.sync(); },
    onFsClose: hideSnaps,
    redraw: redraw
  });
  redraw();
})();
"""


def _pct(x):
    return "{:g}".format(round(x, 2))


def _cmp_row(label, color, ret, ann, mdd, sharpe, vol, nev):
    tone = "var(--over)" if ret >= 0 else "var(--under)"
    return ('<div class="pf-cmp-row">'
            '<span class="pf-swatch" style="background:{}"></span>'
            '<span class="pf-cmp-name">{}</span>'
            '<span class="pf-cmp-ret" style="color:{}">{}{:.1f}%</span>'
            '<span class="pf-cmp-ann">{}{:.1f}%</span>'
            '<span class="pf-cmp-mdd">{:.1f}%</span>'
            '<span class="pf-cmp-vol">{:.1f}%</span>'
            '<span class="pf-cmp-sh">{:.3f}</span>'
            '<span class="pf-cmp-ev">{} 次</span>'
            '</div>').format(color, label, tone, "+" if ret >= 0 else "", ret,
                             "+" if ann >= 0 else "", ann, mdd, vol, sharpe, nev)


def render_block(series, iv_series=None):
    if not series:
        return ""
    iv_legend = ('<span><i style="background:var(--violet)"></i>IV+动量双因子</span>'
                 if iv_series else '')
    legend_html = (
        '<div class="pf-ctrl">'
        '<div class="pf-legend">'
        '<span><i class="dash" style="border-color:var(--faint2)"></i>买入持有</span>'
        '<span><i style="background:var(--brand)"></i>原生 ±40%</span>'
        '<span><i style="background:var(--accent)"></i>10% 偏离</span>'
        '<span><i style="background:var(--over)"></i>8% 偏离</span>'
        + iv_legend +
        '</div>'
        '<div class="pm-range" id="pfRange" role="group" aria-label="时间区间">'
        '<button type="button" data-span="1y">近1年</button>'
        '<button type="button" data-span="3y">近3年</button>'
        '<button type="button" data-span="all" class="on">全部</button>'
        '</div></div>'
    )
    chart_html = (
        legend_html +
        '<div class="pf-chart" id="pfChart">'
        '<canvas id="pfCanvas" role="img" '
        'aria-label="永久组合净值走势：滚轮或双指缩放，点击圆点查看当时持仓"></canvas>'
        '<div class="pf-tip" id="pfTip"></div>'
        '</div>'
        '<div class="pf-hint">滚轮缩放 · 拖动平移 · 双击复位 · 点圆点看当时持仓 · 点空白全屏</div>'
        '<div class="pf-fs" id="pfFs" hidden>'
        '<div class="pf-fs-bar"><span>永久组合走势 · 全屏</span>'
        '<button type="button" id="pfFsReset">复位</button>'
        '<button type="button" id="pfFsClose">关闭 ✕</button></div>'
        '<div class="pf-fs-body">'
        '<canvas id="pfFsCanvas"></canvas><div class="pf-tip" id="pfFsTip"></div>'
        '</div></div>'
        '<div class="pf-snap" id="pfSnap" hidden></div>'
        '<div class="pf-snap" id="pfFsSnap" hidden></div>'
        '<script type="application/json" id="pfData">' + _chart_payload(series, iv_series) + '</script>'
        '<script>' + CHART_JS + '</script>'
    )
    tone_ret = "var(--over)" if series["total_ret"] >= 0 else "var(--under)"
    sign = "+" if series["total_ret"] >= 0 else ""
    excess = series["total_ret"] - series["bh_ret"]
    ex_tone = "var(--over)" if excess >= 0 else "var(--under)"
    mdd_impr = abs(series["bh_mdd"]) - abs(series["mdd"])
    sh_diff = series["sharpe"] - series["bh_sharpe"]
    legs_html = "".join(
        '<span class="pf-leg"><b>{}</b> {}% <i>{}</i></span>'.format(
            l["role"], _pct(l["weight"] * 100), l["code"]) for l in LEGS)
    ev = series.get("all_events", [])
    ev_html = "".join(
        '<div class="pf-ev"><span>{}</span> [{}] {} 权重 {:.1f}% / 目标 {}%，'
        '触发偏离 {:.2f}{}</div>'.format(
            e["date"], e["band_label"], e["leg"], e["weight"], _pct(e["target"]), e["dev"],
            "%" if e.get("mode") == "rel" else "pp") for e in ev)
    ev_html = ('<div class="pf-ev-title">全部再平衡触发记录 · 共 {} 次'
               '（含原生 / 10% / 8% 三档，买入持有 0 次）</div>').format(len(ev)) + (
        ev_html or '<div class="pf-ev">回测区间内未触发再平衡</div>')

    cmp_head = (
        '<div class="pf-cmp-head">'
        '<span class="pf-cmp-name">方案</span>'
        '<span class="pf-cmp-ret">累计收益</span>'
        '<span class="pf-cmp-ann">年化</span>'
        '<span class="pf-cmp-mdd">最大回撤</span>'
        '<span class="pf-cmp-vol">年化波动</span>'
        '<span class="pf-cmp-sh">夏普率</span>'
        '<span class="pf-cmp-ev">触发</span>'
        '</div>'
    )
    cmp_html = cmp_head + _cmp_row("买入持有", "var(--faint2)", series["bh_ret"],
                                   series["bh_ann"], series["bh_mdd"], series["bh_sharpe"],
                                   series["bh_vol"], 0)
    for cfg in series["bands"]:
        r = series["runs"][cfg["key"]]
        cmp_html += _cmp_row(cfg["label"], cfg["color"], r["ret"], r["ann"],
                             r["mdd"], r["sharpe"], r["vol"], len(r["events"]))
    if iv_series:
        s = iv_series["stats"]
        cmp_html += _cmp_row("IV+动量双因子", "var(--violet)", s["ret"], s["ann"],
                             s["mdd"], s["sharpe"], s["vol"], len(iv_series.get("events", [])))

    scheme_label = "五方案对照" if iv_series else "四方案对照"
    iv_rule_html = ''
    if iv_series:
        hi = iv_series["high"]
        rc = iv_series["recover"]
        cls_txt = '、'.join('{nm} {lo:.0f}%–{hi:.0f}%'.format(
            nm=c["name"], lo=c["lo"] * 100, hi=c["hi"] * 100)
            for c in iv_series["classes"])
        iv_rule_html = (
            '<div class="pf-rule">'
            '<b>IV + 月动量风控（极值减仓 · 泊车短债）</b>'
            '<div><b>基础配比</b>：美股 25% / 黄金 25% / 10 年国债 25%（511260）/ 5 年国债 25%（511010）；'
            '实盘长债可拆为 12.5% 30 年国债（511090）+ 12.5% 10 年国债（511260）。</div>'
            '<div><b>减仓与恢复</b>：仅监控美股（VIX）与黄金（GVZ），境内国债不触发。'
            '近 {ma} 日美盘 IV 均值高于历史 95 分位（VIX&gt;{vh:.1f} / GVZ&gt;{gh:.1f}）且 {md} 日动量为负时，'
            '将触发资产一次性降至极值目标（美股 20% / 黄金 12.5%），减出资金泊车短债（511010）；'
            '回落至 70 分位以下（VIX&lt;{vl:.1f} / GVZ&lt;{gl:.1f}）且动量转正时，从短债买回至 25%。</div>'
            '<div><b>执行纪律</b>：次日收盘换仓，单类切换后冷却 {cd} 个交易日，近十年仅触发约 7 次。'
            '分位阈值按截至当日的历史实时计算（无未来函数），IV 数据截至 {iv_end}{stale_note}。</div>'
            '</div>'
        ).format(vh=hi["vix"], gh=hi["gvz"], mh=hi["move"],
                 vl=rc["vix"], gl=rc["gvz"], ml=rc["move"],
                 ma=iv_series.get("iv_ma_days", 5),
                 md=iv_series["mom_days"], cd=iv_series.get("cooldown_days", 20),
                 cls_txt=cls_txt, bd=iv_series.get("bond_eff_duration", 8.0),
                 iv_end=iv_series.get("iv_end", ""),
                 stale_note=" · 快照已滞后，请更新" if iv_series.get("iv_stale") else "")

    return (
        '<section class="perm-panel">'
        '<div class="pf-head"><b>永久投资组合走势</b><span>境内 ETF 复刻 · {scheme} · {start} → {end}</span></div>'
        '<div class="pf-stats">'
        '<div class="pf-kpi"><span>累计收益·原生±40%</span><b style="color:{tone}">{sign}{ret:.1f}%</b><small>买入持有 {bhret:+.1f}%</small></div>'
        '<div class="pf-kpi"><span>较买入持有超额</span><b style="color:{extone}">{ex:+.1f}pp</b><small>回撤降 {mddi:.1f}pp · 夏普 {shd:+.3f}</small></div>'
        '<div class="pf-kpi"><span>年化收益 / 夏普</span><b>{asign}{ann:.1f}%</b><small>夏普 {sharpe:.3f} · 波动 {vol:.1f}%</small></div>'
        '<div class="pf-kpi"><span>最大回撤</span><b style="color:var(--under)">{mdd:.1f}%</b><small>买入持有 {bhmdd:.1f}%</small></div>'
        '<div class="pf-kpi"><span>四档触发合计</span><b>{nev} 次</b><small>点击图上圆点看当时持仓</small></div>'
        '</div>'
        '{chart}'
        '<div class="pf-cmp-list">{cmp}</div>'
        '<div class="pf-legs">{legs}</div>'
        '<div class="pf-info-grid">'
        '<div class="pf-rule">'
        '<b>再平衡规则</b>'
        '<div><b>原生 ±40%</b>（蓝）：任一资产相对目标权重偏离超 40%（如 25% 涨至 35% 或跌至 15%）时，全组合重置回目标权重。</div>'
        '<div><b>10% / 8% 偏离</b>（橙/红）：按整体偏离率 Σ|目标权重 − 实际权重| / 2（单边换手比例，偏离率数值单位为 pp）判定，超 10pp 或 8pp 即全组合重置。</div>'
        '</div>'
        '<div class="pf-rule pf-ev-box">{ev}</div>'
        + iv_rule_html +
        '</div>'
        '<div class="pf-note">起点 {start}（{nlegs} 只标的共同首日）· 本板块数据截至 {end} · '
        '东财复权净值（FQJZ，按官方 JZZZL 分红再投资日收益率连乘还原，含拆分与分红再投资；触发次日执行，计单边万 5 摩擦；未涵盖 QDII 场内溢价与限购）。'
        '夏普率按日收益算术年化（无风险利率 {rf:.0f}%），年化列为几何年化（CAGR）。'
        '两者取不同净值源，日期不同属正常。</div>'
        '</section>'
    ).format(tone=tone_ret, sign=sign, ret=series["total_ret"], bhret=series["bh_ret"],
             extone=ex_tone, ex=excess, mddi=mdd_impr, shd=sh_diff,
             asign="+" if series["ann"] >= 0 else "", ann=series["ann"],
             mdd=series["mdd"], bhmdd=series["bh_mdd"], sharpe=series["sharpe"], vol=series["vol"],
             chart=chart_html, cmp=cmp_html, legs=legs_html, start=series["start"], end=series["end"],
             scheme=scheme_label, nev=len(ev), ev=ev_html, nlegs=series["n_legs"], rf=series["rf"] * 100.0)


CSS = """
<style>
.perm-panel{background:var(--card);border:1px solid var(--line);border-radius:8px;
padding:18px 20px;margin-bottom:16px;box-shadow:var(--shadow)}
.pf-head{margin-bottom:14px;display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:8px;
padding-bottom:12px;border-bottom:1px solid var(--line)}
.pf-head b{font-size:var(--text-heading);font-weight:680;letter-spacing:-.015em;color:var(--ink);display:inline-flex;align-items:center;gap:9px}
.pf-head b::before{content:"";width:3.5px;height:16px;border-radius:2px;background:var(--futu);display:inline-block}
.pf-head span{font-weight:400;color:var(--muted);font:400 var(--text-sm)/1.3 var(--num);font-variant-numeric:tabular-nums}
.pf-stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));gap:0;margin-bottom:16px;
background:var(--surface);border:1px solid var(--line);border-top:2.5px solid var(--futu);border-radius:7px;overflow:hidden}
.pf-kpi{background:transparent;border:0;border-right:1px solid var(--line);padding:13px 16px;display:flex;flex-direction:column;gap:4px;min-width:0}
.pf-kpi:last-child{border-right:0}
.pf-kpi span{font-size:var(--text-sm);font-weight:500;color:var(--muted)}
.pf-kpi b{font:700 22px/1.18 var(--num);font-variant-numeric:tabular-nums;color:var(--ink);letter-spacing:-.02em}
.pf-kpi small{font-size:var(--text-sm);color:var(--faint2);font-variant-numeric:tabular-nums;white-space:normal;overflow-wrap:break-word;line-height:1.35}
.pf-ctrl{display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;margin:4px 0 10px}
.pf-legend{display:flex;gap:8px;flex-wrap:wrap;font-size:var(--text-sm);color:var(--strong);font-weight:550}
.pf-legend span{display:inline-flex;align-items:center;gap:7px;background:var(--surface);border:1px solid var(--line);padding:4px 10px;border-radius:5px}
.pf-legend i{display:inline-block;width:12px;height:3px;border-radius:1px}
.pf-legend i.dash{height:0;border-top:2px dashed;background:none}
.pf-chart{margin:4px 0 2px;position:relative}
.pf-chart canvas{display:block;width:100%;height:300px;touch-action:none}
.pf-hint{color:var(--faint2);font-size:var(--text-sm);margin:6px 0 12px}
.pf-fs{position:fixed;inset:0;z-index:9999;background:var(--bg);
display:flex;flex-direction:column;padding:16px 20px 20px}
.pf-fs[hidden]{display:none}
.pf-fs-bar{display:flex;align-items:center;justify-content:space-between;
font-size:var(--text-body);font-weight:660;color:var(--ink);padding-bottom:12px}
.pf-fs-bar>span{margin-right:auto}
.pf-fs-bar button{background:var(--surface);color:var(--strong);
border:1px solid var(--line-strong);border-radius:6px;padding:5px 12px;
font-size:var(--text-sm);font-weight:580;cursor:pointer;margin-left:8px;
transition:color .16s var(--ease),border-color .16s var(--ease),background-color .16s var(--ease)}
.pf-fs-bar button:hover{color:var(--futu);border-color:var(--futu);background:var(--futu-soft)}
.pf-fs-body{flex:1;position:relative;min-height:0}
.pf-fs-body canvas{display:block;width:100%;height:100%}
.pf-snap{position:fixed;z-index:10000;width:256px;background:var(--glass);
border:1px solid var(--line-strong);border-top:2px solid var(--futu);border-radius:8px;padding:11px 13px;
box-shadow:var(--shadow-lg);font-size:var(--text-sm);color:var(--strong);
font-variant-numeric:tabular-nums;line-height:1.58}
.pf-snap[hidden]{display:none}
.pf-snap-h{font-size:var(--text-body);font-weight:700;color:var(--ink);margin-bottom:2px}
.pf-snap-sub{color:var(--muted);font-size:var(--text-sm);margin-bottom:6px}
.pf-snap-hd,.pf-snap-row{display:flex;justify-content:space-between;gap:6px}
.pf-snap-hd{color:var(--faint2);font-size:12px;border-bottom:1px solid var(--line);padding-bottom:4px;margin-bottom:4px}
.pf-snap-hd span:nth-child(2),.pf-snap-row span:nth-child(2){width:58px;text-align:right;font-family:var(--num)}
.pf-snap-hd span:nth-child(3),.pf-snap-row span:nth-child(3){width:58px;text-align:right;font-weight:700;font-family:var(--num)}
.pf-snap-row>span:first-child{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.pf-snap-x{color:var(--faint2);font-size:12px;margin-top:6px;text-align:center}
.pf-legs{display:flex;gap:8px;flex-wrap:wrap;margin-top:14px}
.pf-leg{background:var(--surface);border:1px solid var(--line);border-radius:5px;padding:5px 10px;font-size:var(--text-sm);color:var(--strong)}
.pf-leg b{color:var(--ink);font-weight:620;margin-right:4px}
.pf-leg i{color:var(--muted);font:600 12px/1 var(--num);font-style:normal;background:var(--surface-2);padding:2px 5px;border-radius:3px;margin-left:5px}
.pf-cmp-list{margin-top:12px;border:1px solid var(--line);border-radius:7px;overflow-x:auto;overflow-y:hidden;-webkit-overflow-scrolling:touch}
.pf-cmp-head{display:flex;align-items:center;gap:10px;padding:9px 14px;
font-family:var(--num);font-size:var(--text-sm);font-weight:600;
color:var(--muted);background:var(--surface);border-bottom:1px solid var(--line)}
.pf-cmp-head .pf-cmp-name{padding-left:22px;flex:1;min-width:0}
.pf-cmp-row{display:flex;align-items:center;gap:10px;padding:10px 14px;
font-family:var(--num);font-size:var(--text-sm);font-weight:600;font-variant-numeric:tabular-nums;
color:var(--strong);border-bottom:1px solid var(--line);transition:background-color .16s var(--ease)}
.pf-cmp-row:hover{background:var(--row-hover)}
.pf-cmp-row:last-child{border-bottom:0}
.pf-swatch{width:12px;height:3px;border-radius:1px;flex:none}
.pf-cmp-name{flex:1;min-width:0;color:var(--ink)}
.pf-cmp-ret{width:82px;text-align:right}
.pf-cmp-ann{width:74px;text-align:right;color:var(--strong)}
.pf-cmp-mdd{width:78px;text-align:right;color:var(--under)}
.pf-cmp-vol{width:74px;text-align:right;color:var(--muted)}
.pf-cmp-sh{width:68px;text-align:right;color:var(--ink)}
.pf-cmp-ev{width:60px;text-align:right;color:var(--muted)}
.pf-info-grid{display:grid;grid-template-columns:1fr 1fr;gap:12px;margin-top:14px}
.pf-rule{background:var(--surface);border:1px solid var(--line);border-radius:7px;padding:14px 16px;
font-size:var(--text-sm);color:var(--strong);line-height:1.68}
.pf-rule>b{display:block;color:var(--ink);font-size:var(--text-body);font-weight:680;margin-bottom:8px}
.pf-rule>div+div{margin-top:6px}
.pf-ev-title{font-size:var(--text-body);font-weight:680;color:var(--ink);margin-bottom:8px}
.pf-ev{color:var(--muted);font-size:var(--text-sm);font-variant-numeric:tabular-nums;line-height:1.68;padding:4px 0;border-bottom:1px solid var(--line)}
.pf-ev:last-child{border-bottom:0}
.pf-ev span{color:var(--futu);font:650 var(--text-sm)/1.2 var(--num);background:var(--futu-soft);padding:1px 6px;border-radius:4px;margin-right:7px}
.pf-note{color:var(--muted);font-size:var(--text-sm);margin-top:14px;padding-top:12px;border-top:1px solid var(--line);
font-variant-numeric:tabular-nums;line-height:1.68}
@media(max-width:760px){
.perm-panel{padding:14px 12px}
.pf-stats{grid-template-columns:repeat(2,minmax(0,1fr))}
.pf-kpi{border-bottom:1px solid var(--line)}
.pf-kpi b{font-size:18px}
.pf-chart canvas{height:240px}
.pm-range{margin-left:0}
.pf-info-grid{grid-template-columns:1fr}
.pf-cmp-head{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:4px 8px;padding:8px 12px;font-size:12px}
.pf-cmp-head .pf-cmp-name{grid-column:1 / -1;padding-left:0}
.pf-cmp-head .pf-cmp-ret,.pf-cmp-head .pf-cmp-ann,.pf-cmp-head .pf-cmp-mdd,.pf-cmp-head .pf-cmp-vol,.pf-cmp-head .pf-cmp-sh,.pf-cmp-head .pf-cmp-ev{width:auto;min-width:0;text-align:left;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.pf-cmp-row{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:4px 8px;padding:10px 12px;font-size:12.5px}
.pf-swatch{display:none}
.pf-cmp-name{grid-column:1 / -1;min-width:0;overflow-wrap:break-word}
.pf-cmp-ret,.pf-cmp-ann,.pf-cmp-mdd,.pf-cmp-vol,.pf-cmp-sh,.pf-cmp-ev{width:auto;min-width:0;text-align:left;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
}
</style>
"""

if __name__ == "__main__":
    s = compute()
    if not s:
        print("抓取失败")
    else:
        print("起点 {} 末点 {} 交易日 {} 累计 {:.2f}% 年化 {:.2f}% 回撤 {:.2f}%".format(
            s["start"], s["end"], s["points"], s["total_ret"], s["ann"], s["mdd"]))
