#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""IC 价差与跨期结构独立核心（彻底与永久组合 ETF 链路解耦）。

第一性原理修正：
1. 数据解耦与保鲜：
   - 仅依赖中证 500 现货（sh000905）与 IC 真实月合约 OHLC/持仓量，不再调用 permanent_core；
   - 经由 futures_engine.fetch_product("IC", full=True) 抓取，覆盖 [2019-07, today + 7 个月]，
     所有未到期及近期合约每次增量自动刷新，彻底消除「活跃合约冻结」与「12 月跨年断链」。
2. 公式量纲严格自洽：
   - 贴水时序（ann_raw / rn_disc）：分子分母强制取自**同一合约**——优先取当季/下季合约
     (S - F_season)/S × 365/T_season（避免近月临期日历衰减噪音），无季月时同时退回近月
     (S - F_near)/S × 365/T_near，杜绝「近月基差 ÷ 季月天数」跨合约错配；
   - 理论贴水率 q - r（由 F = S·e^{(r-q)T}，分红率 q > 无风险利率 r 时理论期货为贴水）：
     风险中性贴水 = 原始年化贴水 - (q - r)，剔除分红与利率差后的真实对冲成本；
   - 跨期年化（ann_1m / ann_q）：分母使用两合约期限差 T_far - T_near（而非远月距今总天数 T_far），
     与无套利定价 (F_near - F_far)/F_near ≈ (q - r)(T_far - T_near) 量纲一致。
3. 展期圆点口径一致：
   - 下方「IC 价差曲线」展示当月合约基差，其展期圆点对应真实的当月合约到期换月（与文案完全吻合）。
4. 前端复用 PMChart 共用内核，自动支持双指缩放与暗色模式实时联动。
"""
import datetime
import json
import os
import sys

_BASE = os.path.dirname(os.path.abspath(__file__))
if _BASE not in sys.path:
    sys.path.insert(0, _BASE)

import futures_engine as fe
from cache_io import TTLCache, atomic_write_json, read_json

BARS_CACHE_FILE = os.path.join(_BASE, ".ic_bars_cache.json")
LEGACY_IC_CACHE = os.path.join(_BASE, ".ic_nav_cache.json")

DIVIDEND_YIELD = 0.018  # 中证500 年化股息率假设（显式标注为假设值）
RISK_FREE = 0.02        # 无风险利率假设
ROLL_WINDOW = 5         # 换月窗口期：近月到期前 N 个自然日

_CACHE = TTLCache(ttl=1800)


def _load_bars_and_spot():
    d = read_json(BARS_CACHE_FILE)
    bars = d.get("bars") if isinstance(d, dict) and isinstance(d.get("bars"), dict) else {}
    spot = d.get("spot") if isinstance(d, dict) and isinstance(d.get("spot"), dict) else {}
    if not spot:
        # 平滑迁移：首次升级时复用既有 .ic_nav_cache.json 的历史现货
        legacy = read_json(LEGACY_IC_CACHE)
        if isinstance(legacy, dict) and isinstance(legacy.get("spot"), dict):
            spot = dict(legacy["spot"])
    return bars, spot


def _fetch_all():
    cached_bars, cached_spot = _load_bars_and_spot()
    prod = fe.fetch_product("IC", cached_fut=cached_bars,
                            cached_spot=cached_spot, full=True, max_workers=6)
    if not prod:
        return None
    bars, spot = prod["fut"], prod["spot"]
    if len(bars) < 20 or len(spot) < 20:
        return None
    atomic_write_json(BARS_CACHE_FILE, {"bars": bars, "spot": spot})
    return bars, spot


def _basis_and_rolls(bars, spot, dates):
    """构造每日当月合约基差、年化贴水，以及真实当月到期换月事件。"""
    code_pool = {c: v for c, v in bars.items() if v}
    exp_map = {c: fe.contract_expiry(c) for c in code_pool}

    rows = []
    for d in dates:
        if d not in spot:
            continue
        dd = datetime.date.fromisoformat(d)
        # 当日仍可交易的未交割合约（含节假日顺延：只要该合约当日有报价且要么未过第三个周五、
        # 要么它是刚过第三个周五的顺延交割合约，统一按「当日有价且未早于 dd 超过 10 天」挑最近到期）
        cands = []
        for c, v in code_pool.items():
            if d not in v:
                continue
            exp = exp_map[c]
            if exp >= dd or (dd - exp).days <= 10:
                cands.append((exp, c))
        if not cands:
            continue
        exp, code = min(cands)
        fp = code_pool[code][d]["c"]
        sp = spot[d]
        raw_days = (exp - dd).days
        basis = sp - fp
        # 交割日（剩余 0 天）结算价为现货最后 2 小时均价，与收盘现货存在微小偏差；
        # 若强行按 1 天折算 ×365 会制造 ±400% 伪年化尖峰，故交割日 ann_disc 置 None。
        if raw_days > 0:
            days_left = raw_days
            ann_disc = (basis / sp) * (365.0 / days_left) * 100.0
        else:
            days_left = 0
            ann_disc = None
        rows.append({
            "d": d, "code": code, "exp": exp.isoformat(),
            "fut": fp, "spot": sp, "basis": basis,
            "basis_pct": basis / sp * 100.0, "ann_disc": ann_disc,
            "days_left": days_left,
        })

    # 当月合约到期换月事件（取旧合约最后交易日当日新旧收盘价）
    events = []
    for i in range(1, len(rows)):
        prev_r, cur_r = rows[i - 1], rows[i]
        if cur_r["code"] == prev_r["code"]:
            continue
        d_roll = prev_r["d"]
        old_code, new_code = prev_r["code"], cur_r["code"]
        old_px = prev_r["fut"]
        new_bar = code_pool.get(new_code, {}).get(d_roll)
        new_px = new_bar["c"] if new_bar else cur_r["fut"]
        spread = new_px - old_px
        spread_pct = (spread / old_px * 100.0) if old_px else 0.0
        diff_days = max((exp_map[new_code] - exp_map[old_code]).days, 1)
        spread_ann = -spread_pct * (365.0 / diff_days)
        events.append({
            "d": d_roll, "from": old_code, "to": new_code,
            "old": old_px, "new": new_px,
            "spread": spread, "spread_pct": spread_pct,
            "spread_ann": spread_ann,
        })
    return rows, events


def _term_structure(bars, spot, dates):
    """逐日构造跨期结构：当月/下月/当季/隔季、跨期价差、期限差年化、同合约风险中性贴水。"""
    code_pool = {c: v for c, v in bars.items() if v}
    exp_map = {c: fe.contract_expiry(c) for c in code_pool}
    q_minus_r = (DIVIDEND_YIELD - RISK_FREE) * 100.0
    out = []

    for d in dates:
        if d not in spot:
            continue
        dd = datetime.date.fromisoformat(d)
        live = sorted(
            [c for c, v in code_pool.items()
             if d in v and (exp_map[c] >= dd or (dd - exp_map[c]).days <= 10)],
            key=lambda c: exp_map[c],
        )
        if not live:
            continue
        near = live[0]
        near_exp = exp_map[near]
        days_left = max((near_exp - dd).days, 1)
        sp = spot[d]
        near_c = code_pool[near][d]["c"]

        nxt = live[1] if len(live) > 1 else None
        season = None
        for c in live[2:]:
            if int(c[-2:]) in (3, 6, 9, 12):
                season = c
                break

        # 风险中性贴水标尺：分子分母严格绑定同一合约！
        # 优先使用最近的季月合约（稳定、无近月到期衰减噪音）；无季月时同时退回近月。
        ref_code = None
        for c in live[1:]:
            if int(c[-2:]) in (3, 6, 9, 12):
                ref_code = c
                break
        if ref_code is None:
            ref_code = near
        ref_c = code_pool[ref_code][d]["c"]
        ref_days = max((exp_map[ref_code] - dd).days, 1)
        ann_raw = (sp - ref_c) / sp * (365.0 / ref_days) * 100.0
        # 理论贴水率 q - r：由 F = S·e^{(r-q)T}，q > r 时理论期货贴水；
        # 风险中性贴水 = 原始年化贴水 - (q - r)，剔除分红与利率差后的真实对冲成本。
        rn_disc = ann_raw - q_minus_r

        rec = {
            "d": d, "near": near, "near_c": near_c, "spot": sp,
            "days_left": days_left, "exp": near_exp.isoformat(),
            "roll_window": 1 if days_left <= ROLL_WINDOW else 0,
            "ref_code": ref_code, "basis_days": ref_days,
            "ann_raw": ann_raw, "rn_disc": rn_disc,
        }

        if nxt:
            nc = code_pool[nxt][d]["c"]
            nxt_days = max((exp_map[nxt] - dd).days, 1)
            span_1m = max((exp_map[nxt] - near_exp).days, 1)
            rec.update({
                "next": nxt, "next_c": nc, "next_days": nxt_days,
                "spread_1m": nc - near_c,
                "ann_1m": (near_c - nc) / near_c * (365.0 / span_1m) * 100.0,
            })
        else:
            rec.update({"next": None, "next_c": None, "next_days": None,
                        "spread_1m": None, "ann_1m": None})

        if season:
            sc = code_pool[season][d]["c"]
            season_days = max((exp_map[season] - dd).days, 1)
            span_q = max((exp_map[season] - near_exp).days, 1)
            rec.update({
                "season": season, "season_c": sc, "season_days": season_days,
                "spread_q": sc - near_c,
                "ann_q": (near_c - sc) / near_c * (365.0 / span_q) * 100.0,
            })
        else:
            rec.update({"season": None, "season_c": None, "season_days": None,
                        "spread_q": None, "ann_q": None})

        far = None
        if season:
            sidx = live.index(season)
            for c in live[sidx + 1:]:
                if int(c[-2:]) in (3, 6, 9, 12):
                    far = c
                    break
        if far:
            rec.update({
                "far": far, "far_c": code_pool[far][d]["c"],
                "far_days": max((exp_map[far] - dd).days, 1),
            })
        else:
            rec.update({"far": None, "far_c": None, "far_days": None})

        def _leg(code, px, days):
            if not code or px is None or days is None:
                return None
            bb = code_pool[code][d]
            return {"code": code, "c": px, "d": days,
                    "o": bb["o"], "h": bb["h"], "l": bb["l"]}

        rec["legs"] = [
            _leg(near, near_c, days_left),
            _leg(nxt, rec.get("next_c"), rec.get("next_days")),
            _leg(season, rec.get("season_c"), rec.get("season_days")),
            _leg(far, rec.get("far_c"), rec.get("far_days")),
        ]
        b = code_pool[near][d]
        rec["ohlc"] = {k: b[k] for k in ("o", "h", "l", "c")}
        rec["vol"] = b["v"]
        rec["oi"] = b["p"]
        out.append(rec)
    return out


def _compute_uncached():
    res = _fetch_all()
    if not res:
        return None
    bars, spot = res
    dates = sorted(spot)
    basis_rows, roll_events = _basis_and_rolls(bars, spot, dates)
    struct_rows = _term_structure(bars, spot, dates)
    if len(basis_rows) < 20 or len(struct_rows) < 20:
        return None

    normal = [r for r in struct_rows if not r["roll_window"]]
    valid_1m = [r["ann_1m"] for r in normal if r["ann_1m"] is not None]
    valid_q = [r["ann_q"] for r in normal if r["ann_q"] is not None]

    # 实时策略信号（与 /dual 滚期指共用同一 fe.gap_signals 500日点差分位内核）
    meta_ic = fe.build_meta("IC", bars)
    sig_dates = [r["d"] for r in struct_rows]
    near_m, far_m, gap_m, q_m = fe.gap_signals(bars, spot, meta_ic, sig_dates, fe.WINDOW)
    last_row = struct_rows[-1]
    last_d = last_row["d"]
    sig_q = q_m.get(last_d)
    sig_near = near_m.get(last_d, last_row["near"])
    sig_far = far_m.get(last_d, last_row.get("season") or last_row["near"])
    sig_gap_pct = gap_m.get(last_d, 0.0)
    near_px = bars.get(sig_near, {}).get(last_d, {}).get("c")
    far_px = bars.get(sig_far, {}).get(last_d, {}).get("c")
    sig_gap_pts = (near_px - far_px) if (near_px is not None and far_px is not None) else 0.0

    return {
        "bars": bars,
        "basis": basis_rows,
        "events": roll_events,
        "n_rolls": len(roll_events),
        "rows": struct_rows,
        "start": basis_rows[0]["d"],
        "end": basis_rows[-1]["d"],
        "points": len(basis_rows),
        "struct_start": struct_rows[0]["d"],
        "struct_end": struct_rows[-1]["d"],
        "struct_points": len(struct_rows),
        "q": DIVIDEND_YIELD * 100.0,
        "r": RISK_FREE * 100.0,
        "roll_window": ROLL_WINDOW,
        "n_1m": len(valid_1m),
        "n_q": len(valid_q),
        "ann_1m_mean": sum(valid_1m) / len(valid_1m) if valid_1m else 0.0,
        "ann_q_mean": sum(valid_q) / len(valid_q) if valid_q else 0.0,
        "rn_mean": sum(r["rn_disc"] for r in normal) / len(normal) if normal else 0.0,
        "latest_rn": last_row["rn_disc"],
        "latest_ref": last_row["ref_code"],
        "latest_rw": bool(last_row["roll_window"]),
        "latest_days_left": last_row["days_left"],
        "signal_q": sig_q,
        "signal_hi": fe.HI,
        "signal_near": sig_near,
        "signal_far": sig_far,
        "signal_gap_pts": sig_gap_pts,
        "signal_gap_pct": sig_gap_pct,
        "roll_days": sum(r["roll_window"] for r in struct_rows),
        "normal_days": len(normal),
    }


def compute(force=False):
    """计算 IC 价差与跨期结构（单一缓存，完全独立于永久组合）。"""
    return _CACHE.get_or_compute(_compute_uncached, force=force)


def _contract_map(bars):
    contracts = {}
    for code, v in bars.items():
        if not v:
            continue
        days = sorted(v)
        exp = fe.contract_expiry(code)
        contracts[code] = {
            "first": days[0], "last": days[-1], "exp": exp.isoformat(),
            "bars": [[d, v[d]["o"], v[d]["h"], v[d]["l"], v[d]["c"]] for d in days],
        }
    return contracts


def _spread_stats_payload(contracts):
    out = {}
    codes = sorted(contracts)
    for near in codes:
        A = contracts[near]
        map_near = {r[0]: r[4] for r in A["bars"]}
        for far in codes:
            if far == near or A["exp"] >= contracts[far]["exp"]:
                continue
            B = contracts[far]
            exp_far = datetime.date.fromisoformat(B["exp"])
            vals = []
            for r in B["bars"]:
                d, close = r[0], r[4]
                near_close = map_near.get(d)
                if near_close is None or not (near_close > 0) or not (close > 0):
                    continue
                if (exp_far - datetime.date.fromisoformat(d)).days <= 0:
                    continue
                vals.append(close - near_close)
            if len(vals) < 2:
                continue
            mean = sum(vals) / len(vals)
            std = (sum((v - mean) ** 2 for v in vals) / len(vals)) ** 0.5
            out[near + "|" + far] = {
                "mean": round(mean, 3), "std": round(std, 3), "n": len(vals),
            }
    return json.dumps(out, ensure_ascii=False, separators=(",", ":"))


def _structure_payload(st):
    rows = st["rows"]
    dates = [r["d"] for r in rows]

    def seq(key):
        return [round(r[key], 3) if r.get(key) is not None else None for r in rows]

    return json.dumps({
        "d": dates,
        "spot": seq("spot"),
        "raw": seq("ann_raw"), "rn": seq("rn_disc"),
        "a1": seq("ann_1m"), "aq": seq("ann_q"),
        "s1": seq("spread_1m"), "sq": seq("spread_q"),
        "oi": seq("oi"), "vol": seq("vol"),
        "rw": [r["roll_window"] for r in rows],
        "near": [r["near"] for r in rows],
        "ref": [r["ref_code"] for r in rows],
    }, ensure_ascii=False, separators=(",", ":"))


def _basis_chart_payload(st):
    rows = st["basis"]
    dates = [r["d"] for r in rows]
    idx = {d: i for i, d in enumerate(dates)}
    ev = []
    for e in st["events"]:
        if e["d"] not in idx:
            continue
        ev.append({
            "i": idx[e["d"]], "d": e["d"], "from": e["from"], "to": e["to"],
            "spread": round(e["spread"], 2), "spread_pct": round(e["spread_pct"], 3),
            "spread_ann": round(e["spread_ann"], 2),
        })
    return json.dumps({
        "d": dates,
        "basis": [round(r["basis"], 2) for r in rows],
        "disc": [round(r["ann_disc"], 2) if r["ann_disc"] is not None else None for r in rows],
        "spot": [round(r["spot"], 2) for r in rows],
        "fut": [round(r["fut"], 2) for r in rows],
        "ev": ev,
    }, ensure_ascii=False, separators=(",", ":"))


STRUCT_JS = r"""
(function () {
  var C = window.PMChart;
  var el = document.getElementById('stData');
  if (!C || !el || !window.CanvasRenderingContext2D) return;
  var D; try { D = JSON.parse(el.textContent); } catch (e) { return; }
  var n = D.d.length; if (!n) return;
  var SPOT = {}; D.d.forEach(function (d, i) { SPOT[d] = D.spot ? D.spot[i] : null; });
  var canvas = document.getElementById('stCanvas');
  var tip = document.getElementById('stTip');
  var fs = document.getElementById('stFs');
  var fsCanvas = document.getElementById('stFsCanvas');
  var fsTip = document.getElementById('stFsTip');
  if (!canvas) return;
  var host = canvas.closest('.st-panel') || document.documentElement;

  var CT = {}, SE = {};
  try { CT = JSON.parse(document.getElementById('stContracts').textContent); } catch (e) {}
  try { SE = JSON.parse(document.getElementById('stSpreadStats').textContent); } catch (e) {}
  var mode = 'spread', legA = '', legB = '', SD = [];
  var view = { a: 0, b: 0 }, MINSPAN = 1, hover = -1, pinned = -1, g1 = null, g2 = null;

  function xday(i) { return mode === 'spread' ? (SD[i] || '') : (D.d[i] || ''); }
  function axisLen() { return mode === 'spread' ? SD.length : n; }
  function active() { var a = hover >= 0 ? hover : pinned; return a >= 0 && a < axisLen() ? a : -1; }

  function calcSpread() {
    var A = CT[legA], B = CT[legB];
    D._an = []; D._sp = []; D._spotS = []; D._nearS = []; D._farS = []; SD = [];
    if (!A || !B || A.bars.length < 2 || B.bars.length < 2) { resetView(); return; }
    var mapA = {}; A.bars.forEach(function (r) { mapA[r[0]] = r[4]; });
    var byDate = {}; B.bars.forEach(function (r) { byDate[r[0]] = { c: r[4] }; });
    var expA = new Date(A.exp + 'T00:00:00Z'), expB = new Date(B.exp + 'T00:00:00Z');
    var spanDays = Math.max(1, Math.round((expB - expA) / 86400000));
    B.bars.forEach(function (r) {
      var d = r[0], na = mapA[d];
      if (na == null || !(na > 0) || !(r[4] > 0)) return;
      var dd = new Date(d + 'T00:00:00Z');
      var daysFar = Math.round((expB - dd) / 86400000);
      if (!(daysFar > 0)) return;
      SD.push(d);
      D._sp.push(+(r[4] - na).toFixed(2));
      D._an.push(+((na - r[4]) / na * (365 / spanDays) * 100).toFixed(3));
      D._spotS.push(SPOT[d] === undefined ? null : SPOT[d]);
      D._nearS.push(na); D._farS.push(r[4]);
      byDate[d].days = daysFar; byDate[d].span = spanDays;
    });
    D._farMeta = byDate;
    D._ref = SE[legA + '|' + legB] || null;
    MINSPAN = Math.min(20, Math.max(1, SD.length - 1));
    resetView();
  }
  function resetView() {
    view.a = 0; view.b = Math.max(0, axisLen() - 1);
    hover = -1; pinned = -1;
  }
  function series() {
    if (mode === 'disc') return [
      { k: 'raw', label: '季月原始贴水', color: C.cv(host, '--faint2') || '#aaa', w: 1.4 },
      { k: 'rn',  label: '风险中性贴水', color: C.cv(host, '--brand') || '#3b6fd4', w: 2.1 }
    ];
    if (mode === 'spread') return [
      { k: '_sp', label: legB + '−' + legA + '(价差)', color: C.cv(host, '--brand') || '#3b6fd4', w: 2.1 }
    ];
    return [{ k: 'oi', label: '主力持仓量', color: C.cv(host, '--brand') || '#3b6fd4', w: 1.8 }];
  }
  function draw(target, tipEl, idx) {
    var env = C.prepCanvas(target); if (!env) return null;
    var ctx = env.ctx, w = env.w, h = env.h;
    var padL = w < 420 ? 46 : 58, padR = mode === 'spread' ? 56 : 16, padT = mode === 'spread' ? 20 : 14, padB = 28;
    var pw = w - padL - padR, ph = h - padT - padB;
    var hi = Math.max(0, axisLen() - 1);
    var i0 = Math.max(0, Math.floor(view.a)), i1 = Math.min(hi, Math.ceil(view.b));
    var refVals = (mode === 'spread' && D._ref) ? [D._ref.mean, D._ref.mean + D._ref.std, D._ref.mean - D._ref.std] : null;
    var SS = series();
    var bd = C.bounds(SS.map(function (S) { return D[S.k]; }), i0, i1, refVals, 5);
    var X = function (i) { return padL + pw * (i - view.a) / Math.max(0.0001, view.b - view.a); };
    var Y = function (v) { return padT + ph * (1 - (v - bd.min) / Math.max(0.0001, bd.max - bd.min)); };
    var PY = null, pbd = null, PL = null;
    if (mode === 'spread') {
      pbd = C.bounds([D._spotS, D._nearS, D._farS], i0, i1, null, 4);
      PY = function (v) { return padT + ph * (1 - (v - pbd.min) / Math.max(0.0001, pbd.max - pbd.min)); };
      PL = [
        { k: '_spotS', color: C.cv(host, '--accent') || '#c8892b' },
        { k: '_nearS', color: C.cv(host, '--under') || '#2e9e6b' },
        { k: '_farS',  color: C.cv(host, '--over') || '#d64545' }
      ];
    }
    function segmentsOf(arr, Yfn) {
      var segs = [], cur = [];
      for (var i = i0; i <= i1; i++) {
        var v = arr[i];
        if (v === null || v === undefined || !isFinite(v)) {
          if (cur.length) { segs.push(cur); cur = []; }
          continue;
        }
        cur.push({ x: X(i), y: Yfn(v), i: i });
      }
      if (cur.length) segs.push(cur);
      return segs;
    }
    ctx.font = '500 10.5px "DIN Alternate",ui-monospace,"SF Mono",Menlo,sans-serif'; ctx.lineWidth = 1;
    // 分红集中期底纹（5–7 月）
    ctx.fillStyle = 'rgba(217,119,6,0.055)';
    var runStart = -1;
    var isDiv = function (i) { var d = xday(i); return !!d && (d.slice(5, 7) === '05' || d.slice(5, 7) === '06' || d.slice(5, 7) === '07'); };
    for (var i = i0; i <= i1; i++) {
      if (isDiv(i) && runStart < 0) runStart = i;
      if ((!isDiv(i) || i === i1) && runStart >= 0) {
        var xe = i === i1 ? X(i) : X(i - 1);
        ctx.fillRect(X(runStart), padT, Math.max(1, xe - X(runStart)), ph); runStart = -1;
      }
    }
    var stepN = Math.min(6, Math.round((bd.max - bd.min) / bd.step) + 1);
    for (var g = 0; g <= stepN; g++) {
      var v = bd.min + (bd.max - bd.min) * g / stepN, gy = Y(v);
      C.drawGridY(ctx, host, gy, padL, w, padR, Math.abs(v) < 0.01);
      ctx.fillStyle = C.cv(host, '--faint2') || '#64748b'; ctx.textAlign = 'right'; ctx.textBaseline = 'middle';
      ctx.fillText(v.toFixed(0) + (mode === 'spread' ? '点' : mode === 'disc' ? '%' : ''), padL - 7, gy);
    }
    if (mode === 'spread' && pbd) {
      var pn = Math.min(5, Math.round((pbd.max - pbd.min) / pbd.step) + 1);
      for (var r = 0; r <= pn; r++) {
        var rv = pbd.min + (pbd.max - pbd.min) * r / pn, ry = PY(rv);
        ctx.strokeStyle = C.cv(host, '--line-strong') || '#cbd5e1';
        ctx.beginPath(); ctx.moveTo(w - padR, Math.round(ry) + 0.5); ctx.lineTo(w - padR + 4, Math.round(ry) + 0.5); ctx.stroke();
        ctx.fillStyle = C.cv(host, '--faint2') || '#64748b'; ctx.textAlign = 'left'; ctx.textBaseline = 'middle';
        ctx.fillText(rv.toFixed(0), w - padR + 7, ry);
      }
    }
    C.drawXAxis(ctx, host, xday, view, i0, i1, w, h, padL, padR, padT, padB, ph, X);
    var refs = null;
    if (mode === 'spread' && D._ref) {
      refs = [
        { v: D._ref.mean + D._ref.std, label: '+1σ', color: C.cv(host, '--accent') || '#d97706' },
        { v: D._ref.mean, label: '均值 ' + D._ref.mean.toFixed(1), color: C.cv(host, '--faint4') || '#64748b' },
        { v: D._ref.mean - D._ref.std, label: '-1σ', color: C.cv(host, '--accent') || '#d97706' }
      ];
      ctx.setLineDash([4, 4]); ctx.lineWidth = 1;
      refs.forEach(function (R) {
        var ry = Y(R.v); ctx.strokeStyle = C.withAlpha(R.color, 0.72);
        ctx.beginPath(); ctx.moveTo(padL, ry); ctx.lineTo(w - padR, ry); ctx.stroke();
      });
      ctx.setLineDash([]);
    }
    if (PL) {
      ctx.globalAlpha = 0.58;
      PL.forEach(function (S) {
        segmentsOf(D[S.k], PY).forEach(function (seg) { C.strokePts(ctx, seg, S.color, 1.3); });
      });
      ctx.globalAlpha = 1;
    }
    SS.forEach(function (S) {
      var segs = segmentsOf(D[S.k], Y);
      var isPrimary = (S.k === '_sp' || S.k === 'rn' || S.k === 'oi');
      if (isPrimary) {
        segs.forEach(function (seg) { C.fillArea(ctx, seg, padT + ph, padT, S.color, mode === 'spread' ? 0.15 : 0.12); });
      }
      segs.forEach(function (seg) { C.strokePts(ctx, seg, S.color, mode === 'spread' ? 2.5 : S.w); });
      if (i1 === hi && segs.length) {
        var lastSeg = segs[segs.length - 1];
        var lp = lastSeg[lastSeg.length - 1];
        if (lp && lp.i === hi) C.drawEndDot(ctx, host, lp.x, lp.y, S.color, isPrimary ? 2.9 : 2.3);
      }
    });
    if (refs && D._sp && D._sp.length) {
      var yLeft = D._sp[i0] != null ? Y(D._sp[i0]) : -1e9;
      var yRight = D._sp[i1] != null ? Y(D._sp[i1]) : -1e9;
      refs.forEach(function (R) {
        var ry = Y(R.v);
        var tw = ctx.measureText(R.label).width + 10;
        var putLeft = Math.abs(yLeft - ry) >= Math.abs(yRight - ry);
        var bx = putLeft ? (padL + 6) : (w - padR - tw - 6);
        var by = Math.max(padT + 1, ry - 14);
        ctx.fillStyle = C.cv(host, '--card') || '#fff';
        ctx.globalAlpha = 0.92;
        ctx.fillRect(bx, by, tw, 13);
        ctx.globalAlpha = 1;
        ctx.fillStyle = R.color; ctx.textAlign = 'left'; ctx.textBaseline = 'bottom';
        ctx.fillText(R.label, bx + 5, by + 12);
      });
    }
    if (mode !== 'spread') {
      ctx.fillStyle = C.cv(host, '--faint') || '#94a3b8';
      for (var i = i0; i <= i1; i++) {
        if (D.rw[i]) { ctx.beginPath(); ctx.arc(X(i), padT + 2, 1.5, 0, Math.PI * 2); ctx.fill(); }
      }
    }
    if (idx >= i0 && idx <= i1) {
      var hx = X(idx);
      var dIdx = xday(idx);
      C.drawCrosshair(ctx, host, hx, padT, ph, dIdx, w, h, padB, padL, padR);
      SS.forEach(function (S) {
        var v = D[S.k][idx];
        if (v !== null && v !== undefined) {
          C.drawFocusDot(ctx, host, hx, Y(v), S.color, mode === 'spread' ? 3.5 : 3.0);
        }
      });
      if (PL) PL.forEach(function (S) {
        var v = D[S.k][idx];
        if (v !== null && v !== undefined) {
          ctx.beginPath(); ctx.arc(hx, PY(v), 2.3, 0, Math.PI * 2); ctx.fillStyle = S.color; ctx.fill();
        }
      });
      var m4d = !!dIdx && (dIdx.slice(5, 7) === '05' || dIdx.slice(5, 7) === '06' || dIdx.slice(5, 7) === '07');
      var rows = ['<div class="pf-tip-d">' + dIdx + (mode !== 'spread' && D.rw[idx] ? ' · 换月窗口' : '') + (m4d ? ' · 分红集中期' : '') + '</div>'];
      var unit = mode === 'spread' ? ' 点' : mode === 'disc' ? '%' : '';
      if (mode === 'spread') {
        var meta = D._farMeta && D._farMeta[dIdx];
        var f1 = function (v) { return (v === null || v === undefined) ? '—' : v.toFixed(1); };
        rows.push('<div><i style="background:' + PL[0].color + '"></i>现货点位 <em>' + f1(D._spotS[idx]) + '</em></div>');
        rows.push('<div><i style="background:' + PL[1].color + '"></i>近月点位 ' + legA + ' <em>' + f1(D._nearS[idx]) + '</em></div>');
        rows.push('<div><i style="background:' + PL[2].color + '"></i>远月点位 ' + legB + ' <em>' + f1(D._farS[idx]) + '</em></div>');
        SS.forEach(function (S) {
          var v = D[S.k][idx];
          rows.push('<div><i style="background:' + S.color + '"></i><b>' + S.label + '</b><em>' + (v === null ? '—' : C.fmt(v, 2) + unit) + '</em></div>');
        });
        rows.push('<div>跨期年化(期限差) <em>' + C.fmt(D._an[idx], 2) + '%</em></div>');
        if (D._ref) rows.push('<div>均值 / ±1σ通道<em>' + D._ref.mean.toFixed(1) + ' (' + (D._ref.mean - D._ref.std).toFixed(0) + '~' + (D._ref.mean + D._ref.std).toFixed(0) + ')</em></div>');
        if (meta && meta.days) rows.push('<div>远腿剩余 / 期限差<em>' + meta.days + '天 / ' + meta.span + '天</em></div>');
      } else {
        SS.forEach(function (S) {
          var v = D[S.k][idx];
          rows.push('<div><i style="background:' + S.color + '"></i>' + S.label + '<em>' + (v === null ? '—' : (mode === 'oi' ? v.toFixed(0) : C.fmt(v, 2) + unit)) + '</em></div>');
        });
        rows.push('<div>标尺合约 <em>' + (mode === 'disc' ? D.ref[idx] : D.near[idx]) + '</em></div>');
      }
      C.placeTip(tipEl, rows.join(''), hx, w, padT);
    } else if (tipEl) { tipEl.style.display = 'none'; }
    return { padL: padL, pw: pw, padT: padT, ph: ph };
  }
  function drawAll() {
    var a = active();
    g1 = draw(canvas, tip, a);
    if (fs && !fs.hidden) g2 = draw(fsCanvas, fsTip, a);
  }
  var stRangeCtrl = C.bindRange(document.getElementById('stRangeBtns'), {
    getHi: function () { return Math.max(0, axisLen() - 1); },
    getDate: xday,
    view: view,
    getMinSpan: function () { return mode === 'spread' ? 1 : Math.min(15, n - 1); },
    onChange: function () { hover = -1; pinned = -1; drawAll(); }
  });
  C.bindInteractive({
    main: canvas, fs: fs, fsCanvas: fsCanvas,
    fsClose: document.getElementById('stFsClose'),
    fsReset: document.getElementById('stFsReset'),
    view: view,
    getHi: function () { return Math.max(0, axisLen() - 1); },
    getMinSpan: function () { return mode === 'spread' ? 1 : Math.min(15, n - 1); },
    getGeom: function (isFs) { return isFs ? g2 : g1; },
    onHover: function (idx) { hover = idx; },
    onClick: function (p) { pinned = p.idx; hover = -1; return false; },
    onReset: resetView,
    onViewport: function () { stRangeCtrl.sync(); },
    redraw: drawAll
  });
  function syncStructLegend() {
    var lg = document.getElementById('stLegend');
    if (!lg) return;
    if (mode === 'spread') {
      lg.innerHTML = '<span><i style="background:var(--brand);height:3px"></i><b>远−近价差（左轴，负=远月贴水）</b></span>' +
        '<span><i style="background:var(--accent)"></i>现货 000905</span>' +
        '<span><i style="background:var(--under)"></i>近月 <b id="stLegendNear">' + legA + '</b></span>' +
        '<span><i style="background:var(--over)"></i>远月 <b id="stLegendFar">' + legB + '</b></span>';
    } else if (mode === 'disc') {
      lg.innerHTML = '<span><i style="background:var(--brand)"></i><b>风险中性贴水率（剔除分红 q 与利率 r）</b></span>' +
        '<span><i style="background:var(--faint2)"></i>季月同合约原始年化贴水</span>';
    } else {
      lg.innerHTML = '<span><i style="background:var(--brand)"></i><b>主力（近月）合约持仓量（手）</b></span>';
    }
  }
  Array.prototype.forEach.call(document.querySelectorAll('[data-st-mode]'), function (btn) {
    btn.addEventListener('click', function () {
      mode = btn.getAttribute('data-st-mode');
      Array.prototype.forEach.call(document.querySelectorAll('[data-st-mode]'), function (b) { b.classList.toggle('on', b === btn); });
      var sub = document.getElementById('stSpreadSel'); if (sub) sub.hidden = (mode !== 'spread');
      var rb = document.getElementById('stRangeBtns'); if (rb) rb.hidden = (mode === 'spread');
      syncStructLegend();
      var hint = document.getElementById('stHint');
      if (hint) hint.textContent = (mode === 'disc' ?
        '季月同合约原始贴水 vs 风险中性贴水（剔除分红 q 与无风险利率 r） · 灰点为换月窗口 · 暖底为分红集中期(5–7月)' :
        mode === 'spread' ?
        '价差曲线（远−近，点，左轴·粗线） · 现货/近月/远月为右轴细线 · 灰虚线=均值，橙虚线=±1σ · 起点为远腿挂牌首日' :
        '主力（近月）合约持仓量随到期迁移，观察主力换月时点');
      if (mode === 'spread') { calcSpread(); syncRange(); }
      resetView(); stRangeCtrl.sync(); drawAll();
    });
  });
  var legAEl = document.getElementById('stLegA'), legBEl = document.getElementById('stLegB');
  function syncRange() {
    var rng = document.getElementById('stRange');
    if (!rng) return;
    if (!SD.length) { rng.innerHTML = '该组合无共同报价'; return; }
    var lastSp = D._sp[D._sp.length - 1];
    var zTxt = '';
    if (D._ref && D._ref.std > 0) {
      var z = (lastSp - D._ref.mean) / D._ref.std;
      var zCls = Math.abs(z) >= 1 ? 'st-z-hi' : 'st-z';
      zTxt = ' · <span class="' + zCls + '">最新 ' + C.fmt(lastSp, 1) + ' 点（' + C.fmt(z, 2) + 'σ）</span>';
    }
    rng.innerHTML = '区间 ' + CT[legB].first + ' → ' + SD[SD.length - 1] + zTxt;
  }
  function syncLegs() {
    legA = legAEl.value; legB = legBEl.value;
    var expA = CT[legA] ? CT[legA].exp : '', expB = CT[legB] ? CT[legB].exp : '';
    if (legA === legB || expB <= expA) {
      Array.prototype.forEach.call(legBEl.options, function (o) { o.disabled = CT[o.value] ? CT[o.value].exp <= expA : false; });
      var pick = null;
      Array.prototype.some.call(legBEl.options, function (o) { if (!o.disabled) { pick = o.value; return true; } return false; });
      if (pick) { legB = pick; legBEl.value = pick; }
    }
    Array.prototype.forEach.call(legBEl.options, function (o) { o.disabled = CT[o.value] ? CT[o.value].exp <= expA : false; });
    var ln = document.getElementById('stLegendNear'), lf = document.getElementById('stLegendFar');
    if (ln) ln.textContent = legA; if (lf) lf.textContent = legB;
    calcSpread(); syncRange(); drawAll();
  }
  if (legAEl && legBEl) {
    legAEl.addEventListener('change', syncLegs);
    legBEl.addEventListener('change', syncLegs);
    legA = legAEl.value; legB = legBEl.value; calcSpread(); syncRange();
  }
  drawAll();
})();
"""

BASIS_CHART_JS = r"""
(function () {
  var C = window.PMChart;
  var dataEl = document.getElementById('bsData');
  if (!C || !dataEl || !window.CanvasRenderingContext2D) return;
  var D; try { D = JSON.parse(dataEl.textContent); } catch (e) { return; }
  var dates = D.d, basis = D.basis, disc = D.disc, spot = D.spot, fut = D.fut, events = D.ev, n = dates.length;
  if (!n) return;
  var main = document.getElementById('bsCanvas'), tip = document.getElementById('bsTip'), snap = document.getElementById('bsSnap');
  var fs = document.getElementById('bsFs'), fsCanvas = document.getElementById('bsFsCanvas');
  var fsTip = document.getElementById('bsFsTip'), fsSnap = document.getElementById('bsFsSnap');
  if (!main) return;
  var host = main.closest('.bs-panel') || document.documentElement;
  var view = { a: 0, b: n - 1 }, MINSPAN = Math.min(15, n - 1);
  var hover = -1, pinned = -1, selected = null, gMain = null, gFs = null;

  function hideSnaps() {
    if (snap) snap.hidden = true;
    if (fsSnap) fsSnap.hidden = true;
    selected = null;
  }
  function draw(canvas, tipEl, hoverIdx) {
    var env = C.prepCanvas(canvas); if (!env) return null;
    var ctx = env.ctx, w = env.w, h = env.h;
    var padL = w < 420 ? 46 : 54, padR = w < 420 ? 50 : 58, padT = 14, padB = 28;
    var pw = w - padL - padR, ph = h - padT - padB;
    var i0 = Math.max(0, Math.floor(view.a)), i1 = Math.min(n - 1, Math.ceil(view.b));
    var bb = C.bounds([basis], i0, i1, [0], 5), bd = C.bounds([disc], i0, i1, [0], 5);
    var X = function (i) { return padL + pw * (i - view.a) / Math.max(0.0001, view.b - view.a); };
    var YB = function (v) { return padT + ph * (1 - (v - bb.min) / Math.max(0.0001, bb.max - bb.min)); };
    var YD = function (v) { return padT + ph * (1 - (v - bd.min) / Math.max(0.0001, bd.max - bd.min)); };
    ctx.font = '500 10.5px "DIN Alternate",ui-monospace,"SF Mono",Menlo,sans-serif'; ctx.lineWidth = 1;
    var gridN = Math.min(6, Math.round((bb.max - bb.min) / bb.step) + 1);
    for (var g = 0; g <= gridN; g++) {
      var val = bb.min + (bb.max - bb.min) * g / gridN, gy = YB(val);
      C.drawGridY(ctx, host, gy, padL, w, padR, Math.abs(val) < 0.01);
      var dv = bd.min + (bd.max - bd.min) * g / gridN;
      ctx.fillStyle = C.cv(host, '--brand') || '#2563eb'; ctx.textAlign = 'right'; ctx.textBaseline = 'middle';
      ctx.fillText(C.fmt(val, 0), padL - 7, gy);
      ctx.fillStyle = C.cv(host, '--accent') || '#d97706'; ctx.textAlign = 'left';
      ctx.fillText(C.fmt(dv, 1) + '%', w - padR + 7, gy);
    }
    C.drawXAxis(ctx, host, function (i) { return dates[i]; }, view, i0, i1, w, h, padL, padR, padT, padB, ph, X);
    var colDisc = C.cv(host, '--accent') || '#d97706';
    var colBasis = C.cv(host, '--brand') || '#2563eb';
    var dSegs = [], curSeg = [];
    for (var i = i0; i <= i1; i++) {
      var dv0 = disc[i];
      if (dv0 === null || dv0 === undefined) { if (curSeg.length) { dSegs.push(curSeg); curSeg = []; } continue; }
      curSeg.push({ x: X(i), y: YD(dv0) });
    }
    if (curSeg.length) dSegs.push(curSeg);
    dSegs.forEach(function (seg) { C.strokePts(ctx, seg, colDisc, 1.45); });

    var bPts = [];
    for (var j = i0; j <= i1; j++) bPts.push({ x: X(j), y: YB(basis[j]) });
    C.fillArea(ctx, bPts, padT + ph, padT, colBasis, 0.12);
    C.strokePts(ctx, bPts, colBasis, 1.95);
    if (i1 === n - 1 && bPts.length) {
      var lp = bPts[bPts.length - 1];
      C.drawEndDot(ctx, host, lp.x, lp.y, colBasis, 2.8);
    }
    var dotR = Math.min(4.8 + (MINSPAN / Math.max(1, view.b - view.a) - 1) * 3, 9);
    events.forEach(function (e) {
      if (e.i < i0 || e.i > i1) return;
      var isSel = selected && selected.ev === e;
      var ex = X(e.i), ey = YB(basis[e.i]), r = isSel ? dotR + 2 : dotR;
      ctx.beginPath(); ctx.arc(ex, ey, r + 3.0, 0, Math.PI * 2);
      ctx.fillStyle = C.withAlpha(colBasis, isSel ? 0.28 : 0.15); ctx.fill();
      ctx.beginPath(); ctx.arc(ex, ey, r, 0, Math.PI * 2);
      ctx.fillStyle = colBasis; ctx.fill();
      ctx.strokeStyle = C.cv(host, '--card') || '#fff'; ctx.lineWidth = isSel ? 2.4 : 1.7; ctx.stroke();
    });
    if (hoverIdx >= i0 && hoverIdx <= i1) {
      var hx = X(hoverIdx);
      C.drawCrosshair(ctx, host, hx, padT, ph, dates[hoverIdx], w, h, padB, padL, padR);
      [[basis, YB, '--brand'], [disc, YD, '--accent']].forEach(function (spec) {
        var sv = spec[0][hoverIdx];
        if (sv === null || sv === undefined) return;
        C.drawFocusDot(ctx, host, hx, spec[1](sv), C.cv(host, spec[2]), 3.1);
      });
      var evTag = events.some(function (e) { return e.i === hoverIdx; }) ? ' <b>展期</b>' : '';
      var discTxt = (disc[hoverIdx] === null || disc[hoverIdx] === undefined) ? '交割日 —' : (C.fmt(disc[hoverIdx], 2) + '%');
      var html = '<div class="pf-tip-d">' + dates[hoverIdx] + evTag + '</div>' +
        '<div><i style="background:' + colBasis + '"></i>基差<em>' + C.fmt(basis[hoverIdx], 1) + ' 点</em></div>' +
        '<div><i style="background:' + colDisc + '"></i>年化贴水<em>' + discTxt + '</em></div>' +
        '<div>现货 <em>' + spot[hoverIdx].toFixed(1) + '</em></div>' +
        '<div>期货 <em>' + fut[hoverIdx].toFixed(1) + '</em></div>';
      C.placeTip(tipEl, html, hx, w, padT);
    } else if (tipEl) { tipEl.style.display = 'none'; }
    return { padL: padL, pw: pw, padT: padT, ph: ph, bb: bb };
  }
  function redraw() {
    var ai = hover >= 0 ? hover : pinned;
    gMain = draw(main, tip, ai);
    if (fs && !fs.hidden) gFs = draw(fsCanvas, fsTip, ai);
  }
  function hitEvent(px, py, g) {
    if (!g || !g.bb) return null;
    var best = null, bestD = 18 * 18, bb = g.bb;
    events.forEach(function (e) {
      if (e.i < view.a || e.i > view.b) return;
      var hx = g.padL + g.pw * (e.i - view.a) / Math.max(0.0001, view.b - view.a);
      var hy = g.padT + g.ph * (1 - (basis[e.i] - bb.min) / Math.max(0.0001, bb.max - bb.min));
      var dd = (px - hx) * (px - hx) + (py - hy) * (py - hy);
      if (dd < bestD) { bestD = dd; best = { ev: e, x: hx, y: hy }; }
    });
    return best;
  }
  function showSnap(hit, snapEl, canvas) {
    if (!snapEl || !hit) return;
    var e = hit.ev;
    snapEl.innerHTML = '<div class="bs-snap-h">' + e.d + ' · 展期 ' + e.from + ' → ' + e.to + '</div>' +
      '<div class="bs-snap-hd"><span>项目</span><span>数值</span><span>说明</span></div>' +
      '<div class="bs-snap-row"><span>跨期价差</span><span style="color:' + (e.spread >= 0 ? 'var(--over)' : 'var(--under)') + '">' + C.fmt(e.spread, 1) + ' 点</span><span>' + C.fmt(e.spread_pct, 2) + '%</span></div>' +
      '<div class="bs-snap-row"><span>年化展期</span><span style="color:' + (e.spread_ann >= 0 ? 'var(--over)' : 'var(--under)') + '">' + C.fmt(e.spread_ann, 1) + '%</span><span>按两合约期限差</span></div>' +
      '<div class="bs-snap-row"><span>当日基差</span><span>' + C.fmt(basis[e.i], 1) + '</span><span>现货−期货</span></div>' +
      '<div class="bs-snap-row"><span>年化贴水</span><span>' + ((disc[e.i] === null || disc[e.i] === undefined) ? '交割日 —' : (C.fmt(disc[e.i], 2) + '%')) + '</span><span>当月剩余到期</span></div>';
    snapEl.hidden = false;
    var r = canvas.getBoundingClientRect();
    var left = r.left + hit.x + 14, top = r.top + hit.y - 20;
    if (left + 244 > window.innerWidth) left = r.left + hit.x - 252;
    if (top + 200 > window.innerHeight) top = window.innerHeight - 210;
    snapEl.style.left = Math.max(6, left) + 'px';
    snapEl.style.top = Math.max(6, top) + 'px';
  }
  var bsRangeCtrl = C.bindRange(document.getElementById('bsRange'), {
    getHi: function () { return n - 1; },
    getDate: function (i) { return dates[i]; },
    view: view,
    getMinSpan: function () { return MINSPAN; },
    onChange: function () { hover = -1; pinned = -1; hideSnaps(); redraw(); }
  });
  C.bindInteractive({
    main: main, fs: fs, fsCanvas: fsCanvas,
    fsClose: document.getElementById('bsFsClose'),
    fsReset: document.getElementById('bsFsReset'),
    view: view, getHi: function () { return n - 1; }, getMinSpan: function () { return MINSPAN; },
    getGeom: function (isFs) { return isFs ? gFs : gMain; },
    onHover: function (idx) { hover = idx; },
    onClick: function (p, g, isFs, canvas) {
      pinned = p.idx; hover = -1;
      var hit = hitEvent(p.x, p.y, g);
      if (hit) { selected = hit; showSnap(hit, isFs ? fsSnap : snap, canvas); return true; }
      hideSnaps(); return false;
    },
    onReset: function () { view.a = 0; view.b = n - 1; hover = -1; pinned = -1; hideSnaps(); },
    onViewport: function () { bsRangeCtrl.sync(); },
    onFsClose: hideSnaps,
    redraw: redraw
  });
  redraw();
})();
"""

CSS = """
<style>
.st-panel,.bs-panel{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:18px 20px;margin-bottom:16px;box-shadow:var(--shadow)}
.st-head,.bs-head{margin-bottom:14px;padding-bottom:12px;border-bottom:1px solid var(--line);display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:8px}
.st-head b,.bs-head b{font-size:var(--text-heading);font-weight:680;letter-spacing:-.015em;color:var(--ink);display:inline-flex;align-items:center;gap:9px}
.st-head b::before,.bs-head b::before{content:"";width:3.5px;height:16px;border-radius:2px;background:var(--futu);display:inline-block}
.st-head span,.bs-head span{font-weight:400;color:var(--muted);font:400 var(--text-sm)/1.3 var(--num);font-variant-numeric:tabular-nums}
.st-rw-badge,.bs-pill{font-size:12px;font-weight:620;padding:2px 7px;border-radius:4px;vertical-align:middle}
.st-rw-badge{background:var(--futu-soft);color:var(--futu);border:1px solid var(--futu-line)}
.bs-pill.is-disc{background:var(--soft-bad);color:var(--over);margin-left:6px}
.bs-pill.is-prem{background:var(--soft-ok);color:var(--under);margin-left:6px}
.st-stats,.bs-stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));gap:0;margin-bottom:16px;
background:var(--surface);border:1px solid var(--line);border-top:2.5px solid var(--futu);border-radius:7px;overflow:hidden}
.st-kpi,.bs-kpi{background:transparent;border:0;border-right:1px solid var(--line);padding:13px 16px;display:flex;flex-direction:column;gap:4px}
.st-kpi:last-child,.bs-kpi:last-child{border-right:0}
.st-kpi span,.bs-kpi span{font-size:var(--text-sm);font-weight:500;color:var(--muted)}
.st-kpi b,.bs-kpi b{font:700 22px/1.18 var(--num);font-variant-numeric:tabular-nums;color:var(--ink);letter-spacing:-.02em;display:flex;align-items:center;flex-wrap:wrap}
.st-kpi small,.bs-kpi small{font-size:var(--text-sm);color:var(--faint2);font-variant-numeric:tabular-nums;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.st-kpi.is-far{background:var(--futu-soft)}
.st-kpi.is-far b{color:var(--futu)}
.st-ctrl,.bs-ctrl{display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;margin-bottom:10px}
.st-tabs{display:inline-flex;gap:2px;flex-wrap:wrap;padding:3px;background:var(--surface);border:1px solid var(--line);border-radius:7px}
.st-tabs button{background:transparent;color:var(--muted);border:0;border-radius:5px;padding:5px 12px;font-size:var(--text-sm);font-weight:550;cursor:pointer;
transition:color .16s var(--ease),background-color .16s var(--ease);font-family:inherit}
.st-tabs button:hover{color:var(--ink)}
.st-tabs button.on{background:var(--card);color:var(--futu);font-weight:650;box-shadow:0 1px 2px rgba(15,23,42,.06)}
html[data-theme="dark"] .st-tabs button.on{background:var(--futu-soft);box-shadow:none}
.st-sub{display:flex;gap:10px;flex-wrap:wrap;align-items:center;max-width:100%}
.st-sub[hidden],.pm-range[hidden],.st-legend[hidden]{display:none}
.st-sub label{display:inline-flex;align-items:center;gap:6px;color:var(--muted);font-size:var(--text-sm);white-space:nowrap}
.st-sub select{background:var(--surface);color:var(--ink);border:1px solid var(--line-strong);border-radius:5px;padding:5px 9px;font:620 var(--text-sm)/1.3 var(--num);cursor:pointer}
.st-sub select:focus{outline:none;border-color:var(--futu)}
.st-range{color:var(--muted);font-size:var(--text-sm);font-variant-numeric:tabular-nums}
.st-z{color:var(--strong);font:650 var(--text-sm)/1.2 var(--num)}
.st-z-hi{color:var(--over);font:700 var(--text-sm)/1.2 var(--num)}
.st-chart,.bs-chart{margin:4px 0 2px;position:relative}
.st-chart canvas{display:block;width:100%;height:300px;touch-action:none}
.bs-chart canvas{display:block;width:100%;height:300px;touch-action:none}
.st-legend{display:flex;gap:8px;flex-wrap:wrap;font-size:var(--text-sm);color:var(--muted);margin:6px 0 10px}
.st-legend span{display:inline-flex;align-items:center;gap:7px;background:var(--surface);border:1px solid var(--line);padding:4px 10px;border-radius:5px}
.st-legend i{display:inline-block;width:12px;height:3px;border-radius:1px}
.st-legend b{font-weight:620;color:var(--strong)}
.bs-legend{font-size:var(--text-sm);color:var(--muted);display:flex;gap:8px;flex-wrap:wrap}
.bs-legend span{display:inline-flex;align-items:center;gap:7px;background:var(--surface);border:1px solid var(--line);padding:4px 10px;border-radius:5px;color:var(--strong);font-weight:550}
.bs-legend i{display:inline-block;width:12px;height:3px;border-radius:1px}
.st-hint,.bs-hint{color:var(--faint2);font-size:var(--text-sm);margin:6px 0 8px;line-height:1.5}
.st-note,.bs-note{color:var(--muted);font-size:var(--text-sm);margin-top:14px;padding-top:12px;border-top:1px solid var(--line);font-variant-numeric:tabular-nums;line-height:1.68}
.st-note b,.bs-note b{color:var(--strong);font-weight:620}
.st-fs,.bs-fs{position:fixed;inset:0;z-index:9999;background:var(--bg);display:flex;flex-direction:column;padding:16px 20px 20px}
.st-fs[hidden],.bs-fs[hidden]{display:none}
.st-fs-bar,.bs-fs-bar{display:flex;align-items:center;justify-content:space-between;font-size:var(--text-body);font-weight:660;color:var(--ink);padding-bottom:12px}
.st-fs-bar>span,.bs-fs-bar>span{margin-right:auto}
.st-fs-bar button,.bs-fs-bar button{background:var(--surface);color:var(--strong);border:1px solid var(--line-strong);border-radius:6px;padding:5px 12px;font-size:var(--text-sm);font-weight:580;cursor:pointer;margin-left:8px;
transition:color .16s var(--ease),border-color .16s var(--ease),background-color .16s var(--ease)}
.st-fs-bar button:hover,.bs-fs-bar button:hover{color:var(--futu);border-color:var(--futu);background:var(--futu-soft)}
.st-fs-body,.bs-fs-body{flex:1;position:relative;min-height:0}
.st-fs-body canvas,.bs-fs-body canvas{display:block;width:100%;height:100%}
.bs-snap{position:fixed;z-index:10000;width:256px;background:var(--glass);border:1px solid var(--line-strong);border-top:2px solid var(--futu);border-radius:8px;padding:11px 13px;box-shadow:var(--shadow-lg);font-size:var(--text-sm);color:var(--strong);font-variant-numeric:tabular-nums;line-height:1.58}
.bs-snap[hidden]{display:none}
.bs-snap-h{font-size:var(--text-body);font-weight:700;color:var(--ink);margin-bottom:4px}
.bs-snap-hd,.bs-snap-row{display:flex;justify-content:space-between;gap:6px}
.bs-snap-hd{color:var(--faint2);font-size:12px;border-bottom:1px solid var(--line);padding-bottom:4px;margin-bottom:4px}
.bs-snap-hd span:nth-child(2),.bs-snap-row span:nth-child(2){width:64px;text-align:right;font-family:var(--num)}
.bs-snap-hd span:nth-child(3),.bs-snap-row span:nth-child(3){width:72px;text-align:right;font-weight:650;font-family:var(--num)}
@media(max-width:760px){.st-panel,.bs-panel{padding:14px 12px}.st-stats,.bs-stats{grid-template-columns:repeat(2,minmax(0,1fr))}.st-kpi,.bs-kpi{border-bottom:1px solid var(--line)}.st-kpi b,.bs-kpi b{font-size:18px}.st-chart canvas,.bs-chart canvas{height:240px}.st-fs,.bs-fs{padding:12px}.pm-range{margin-left:0}}
</style>
"""


def render_structure_block(st):
    """生成 IC 跨期结构板块（位于 /basis 最上方）。"""
    if not st:
        return ""
    bars = st.get("bars") or {}
    contracts = _contract_map(bars)
    contracts_json = json.dumps(contracts, ensure_ascii=False, separators=(",", ":"))
    stats_json = _spread_stats_payload(contracts)
    codes = sorted((c for c, v in bars.items() if v), key=fe.contract_expiry)
    recent = codes[-4:] if len(codes) >= 4 else codes

    def opts(sel):
        return "".join('<option value="%s"%s>%s</option>' % (
            c, " selected" if c == sel else "", c) for c in codes)

    # 默认合约对严格对齐当前策略标尺（近月 vs 季月，如 IC2612 / IC2703），避免默认选到刚挂牌的隔季小样本合约
    near0 = st.get("signal_near") if st.get("signal_near") in contracts else (recent[0] if recent else "")
    far0 = st.get("signal_far") if (st.get("signal_far") in contracts and st.get("signal_far") != near0) else (recent[-1] if len(recent) >= 2 else "")

    sig_q = st.get("signal_q")
    sig_hi = st.get("signal_hi", fe.HI)
    is_far = (sig_q is not None and sig_q >= sig_hi)
    sig_label = ("偏向季月 · {:.0%}".format(sig_q) if is_far else
                 ("偏向近月 · {:.0%}".format(sig_q) if sig_q is not None else "—"))
    rw_badge = '<span class="st-rw-badge">换月窗口（剩 {} 天）</span>'.format(
        st["latest_days_left"]) if st.get("latest_rw") else ""

    chart = (
        '<div class="st-ctrl">'
        '<div class="st-tabs">'
        '<button type="button" data-st-mode="spread" class="on">跨期价差曲线</button>'
        '<button type="button" data-st-mode="disc">贴水时序对比</button>'
        '<button type="button" data-st-mode="oi">持仓量迁移</button></div>'
        '<div class="st-sub" id="stSpreadSel">'
        '<label>近腿 <select id="stLegA">' + opts(near0) + '</select></label>'
        '<label>远腿 <select id="stLegB">' + opts(far0) + '</select></label>'
        '<span class="st-range" id="stRange"></span></div>'
        '<div class="pm-range" id="stRangeBtns" role="group" aria-label="时间区间" hidden>'
        '<button type="button" data-span="1y">近1年</button>'
        '<button type="button" data-span="3y">近3年</button>'
        '<button type="button" data-span="all" class="on">全部</button></div>'
        '</div>'
        '<div class="st-legend" id="stLegend">'
        '<span><i style="background:var(--brand);height:3px"></i><b>远−近价差（左轴，负=远月贴水）</b></span>'
        '<span><i style="background:var(--accent)"></i>现货 000905</span>'
        '<span><i style="background:var(--under)"></i>近月 <b id="stLegendNear">' + near0 + '</b></span>'
        '<span><i style="background:var(--over)"></i>远月 <b id="stLegendFar">' + far0 + '</b></span></div>'
        '<div class="st-chart"><canvas id="stCanvas" role="img" aria-label="跨期价差与现货、近远月点位曲线"></canvas>'
        '<div class="pf-tip" id="stTip"></div></div>'
        '<div class="st-hint" id="stHint">价差曲线（远−近，点，左轴·粗线） · 现货/近月/远月为右轴细线 · 灰虚线=均值，橙虚线=±1σ · 滚轮/双指缩放，点空白全屏</div>'
        '<div class="st-fs" id="stFs" hidden>'
        '<div class="st-fs-bar"><span>IC 跨期结构 · 全屏</span>'
        '<button type="button" id="stFsReset">复位</button>'
        '<button type="button" id="stFsClose">关闭 ✕</button></div>'
        '<div class="st-fs-body"><canvas id="stFsCanvas"></canvas><div class="pf-tip" id="stFsTip"></div></div></div>'
        '<script type="application/json" id="stData">' + _structure_payload(st) + '</script>'
        '<script type="application/json" id="stContracts">' + contracts_json + '</script>'
        '<script type="application/json" id="stSpreadStats">' + stats_json + '</script>'
        '<script>' + STRUCT_JS + '</script>'
    )
    return (
        '<section class="st-panel">'
        '<div class="st-head"><div><b>IC 跨期结构</b> <span>真实月合约 · 逐日自算 · {start} → {end}</span></div>{rw_badge}</div>'
        '<div class="st-stats">'
        '<div class="st-kpi{far_cls}"><span>500日点差分位信号</span><b>{sig}</b><small>阈值 {hi:.0%} · 仅到期日触发</small></div>'
        '<div class="st-kpi"><span>最新风险中性贴水</span><b style="color:var(--brand)">{lrn:+.2f}%</b><small>{lref} · 均值 {rn:+.2f}%</small></div>'
        '<div class="st-kpi"><span>近−季贴水差</span><b>{gpts:+.1f} 点</b><small>{snear}−{sfar} · 正=远月便宜</small></div>'
        '<div class="st-kpi"><span>当月−下月年化均值</span><b>{a1:+.2f}%</b><small>期限差折算 · 常态 {nd} 天</small></div>'
        '<div class="st-kpi"><span>当月−下季年化均值</span><b>{aq:+.2f}%</b><small>剔除换月窗口 {rd} 天</small></div>'
        '</div>'
        '{chart}'
        '<div class="st-note"><b>口径说明：</b>原始贴水取同一季月合约基差除以该季月剩余天数（无季月时同合约退回近月，杜绝跨合约错配）；'
        '风险中性贴水 = 原始年化贴水 − (q−r)，q={q:.1f}%（中证500 股息率<b>假设值</b>）、r={r:.1f}%（无风险利率假设）。'
        '跨期年化按<b>两合约期限差（远月到期 − 近月到期）</b>折算；换月窗口 = 当月到期前 {rw} 天（共 {rd} 天），已从均值样本剔除；黄底为 5–7 月分红集中期。</div>'
        '</section>'
    ).format(
        rw_badge=rw_badge, far_cls=" is-far" if is_far else "",
        sig=sig_label, hi=sig_hi,
        lrn=st["latest_rn"], lref=st["latest_ref"], rn=st["rn_mean"],
        gpts=st["signal_gap_pts"], snear=st["signal_near"], sfar=st["signal_far"],
        a1=st["ann_1m_mean"], aq=st["ann_q_mean"],
        nd=st["normal_days"], rd=st["roll_days"], q=st["q"], r=st["r"],
        rw=st["roll_window"], start=st["struct_start"], end=st["struct_end"],
        chart=chart)


def render_basis_block(st):
    """生成 IC 价差曲线板块（双 Y 轴：当月基差 / 年化贴水 + 当月换月展期圆点）。"""
    if not st:
        return ""
    rows = st["basis"]
    basis_vals = [r["basis"] for r in rows]
    neg = sum(1 for x in basis_vals if x > 0)
    chart_html = (
        '<div class="bs-ctrl">'
        '<div class="bs-legend">'
        '<span><i style="background:var(--brand)"></i>基差（现货−期货，左轴·点）</span>'
        '<span><i style="background:var(--accent)"></i>年化贴水率（右轴·%，交割日不强算）</span></div>'
        '<div class="pm-range" id="bsRange" role="group" aria-label="时间区间">'
        '<button type="button" data-span="1y">近1年</button>'
        '<button type="button" data-span="3y">近3年</button>'
        '<button type="button" data-span="all" class="on">全部</button></div></div>'
        '<div class="bs-chart" id="bsChart">'
        '<canvas id="bsCanvas" role="img" aria-label="IC 基差与年化贴水率曲线，点击读数，点圆点看展期详情"></canvas>'
        '<div class="pf-tip" id="bsTip"></div></div>'
        '<div class="bs-hint">滚轮/双指缩放 · 拖动平移 · 双击复位 · 点击锁定读数 · 点圆点看当月展期详情 · 点空白全屏</div>'
        '<div class="bs-fs" id="bsFs" hidden>'
        '<div class="bs-fs-bar"><span>IC 价差曲线 · 全屏</span>'
        '<button type="button" id="bsFsReset">复位</button>'
        '<button type="button" id="bsFsClose">关闭 ✕</button></div>'
        '<div class="bs-fs-body"><canvas id="bsFsCanvas"></canvas><div class="pf-tip" id="bsFsTip"></div></div></div>'
        '<div class="bs-snap" id="bsSnap" hidden></div>'
        '<div class="bs-snap" id="bsFsSnap" hidden></div>'
        '<script type="application/json" id="bsData">' + _basis_chart_payload(st) + '</script>'
        '<script>' + BASIS_CHART_JS + '</script>'
    )
    last_r = rows[-1]
    last_b, last_d = last_r["basis"], last_r["ann_disc"]
    btone = "var(--over)" if last_b > 0 else "var(--under)"
    b_pill = ('<em class="bs-pill is-disc">贴水</em>' if last_b > 0 else
              ('<em class="bs-pill is-prem">升水</em>' if last_b < 0 else ''))
    if last_d is not None:
        dtone = "var(--accent)" if last_d > 0 else "var(--under)"
        d_txt = "{:+.2f}%".format(last_d)
        d_sub = "剩 {} 天到期".format(last_r["days_left"])
    else:
        dtone = "var(--muted)"
        d_txt = "交割日 —"
        d_sub = "当日交割不折算年化"
    return (
        '<section class="bs-panel">'
        '<div class="bs-head"><div><b>IC 当月基差与贴水曲线</b> <span>当月合约 {code} · 现货 000905 · {start} → {end}</span></div></div>'
        '<div class="bs-stats">'
        '<div class="bs-kpi"><span>最新基差</span><b style="color:{btone}">{lb:+.1f} 点{bpill}</b><small>现货 {sp:.1f} − 期货 {fp:.1f}</small></div>'
        '<div class="bs-kpi"><span>最新年化贴水</span><b style="color:{dtone}">{dtxt}</b><small>{dsub}</small></div>'
        '<div class="bs-kpi"><span>贴水天数占比</span><b>{negp:.0%}</b><small>共 {pts} 个交易日</small></div>'
        '<div class="bs-kpi"><span>历史基差均值</span><b>{bm:+.1f} 点</b><small>全样本算术均值</small></div>'
        '<div class="bs-kpi"><span>当月展期次数</span><b>{nr} 次</b><small>点击圆点看跨期价差</small></div>'
        '</div>'
        '{chart}'
        '<div class="bs-note"><b>口径说明：</b>基差 = 现货 − 当月期货（正值为贴水、负值为升水）；年化贴水 = 基差 / 现货 × 365 / 剩余到期天数，'
        '交割日当天（剩余 0 天）不强行折算伪年化。圆点标记当月合约到期换月，期货全部使用真实月合约，不用连续主力壳。</div>'
        '</section>'
    ).format(
        code=last_r["code"], sp=last_r["spot"], fp=last_r["fut"],
        btone=btone, lb=last_b, bpill=b_pill, dtone=dtone, dtxt=d_txt, dsub=d_sub,
        negp=neg / len(basis_vals), bm=sum(basis_vals) / len(basis_vals),
        nr=st["n_rolls"], chart=chart_html,
        start=st["start"], end=st["end"], pts=st["points"])


def render_page_blocks(st):
    """输出 /basis 页面完整板块：上方跨期结构 + 下方当月基差曲线。"""
    if not st:
        return ""
    return render_structure_block(st) + render_basis_block(st)


if __name__ == "__main__":
    d = compute(force=True)
    if not d:
        print("basis_core compute FAILED")
        raise SystemExit(1)
    print("IC 价差与跨期 {} -> {} ({} 点, 当月展期 {} 次)".format(
        d["start"], d["end"], d["points"], d["n_rolls"]))
    print("风险中性贴水均值 {:+.2f}% | 当月-下月年化 {:+.2f}% | 当月-下季年化 {:+.2f}%".format(
        d["rn_mean"], d["ann_1m_mean"], d["ann_q_mean"]))
