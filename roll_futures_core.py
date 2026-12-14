#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""四大股指期货滚期指对比引擎（IC / IF / IH / IM，单一回测内核 + 单一图表内核）。

口径（第一性原理 1.0× 全额保证金物理 1 手基准）：
- 品种：IC(中证500, 200元/点)、IF(沪深300, 300元/点)、IH(上证50, 300元/点)、IM(中证1000, 200元/点)，各滚物理 1 手真实月合约。
- 资金：各品种按共同窗口首日 1 手合约名义价值（px0 × 乘数）配足 1.0× 全额现金，不叠加闲置保证金利息；
  净值 = (初始名义现金 + 累计盯市 − 累计手续费) / 初始名义现金 × 100，四品种起点严格拉齐至 1.0× 等杠杆同图对比且零强平。
- 策略与物理时序：期限结构斜率择时 + 提前 3 自然日换月（零历史窗口、零未来函数）。
  当持仓距交割日 ≤ 3 自然日（通常为交割周二~周四收盘，避开交割周五结算/流动性风险），
  直接对比候选下月与季月合约当日年化贴水率：季月年化贴水 ≥ 下月年化贴水选季月，否则选下月，
  同日收盘平旧开新（2 腿手续费万 0.24 单边 + 每腿 1.0 点滑点），次日无缝衔接新合约盯市；
  逐日仍保留 12% 维持保证金强平检查，杜绝穿仓「死而复生」。
- 统计口径（统一调用 metrics.futures_stats）：
  - 累计/年化均以初始基准 100.0 为分母（真实计入首日建仓费），年化按真实日历天 CAGR；
  - 波动率与夏普按固定初始本金日盈亏率 (Δ权益 / 初始本金) × √252 计算，杜绝穿仓负分母反转与除零崩溃；
  - 账户权益曾跌破 0（理论穿仓）或强平时卡玛比率标「—」，且页面动态派生所有穿仓品种与日期，不写死。
- 缓存保鲜：复用 futures_engine.fetch_product（覆盖 today + 7 个月，所有未到期活跃合约持续增量更新），
  线程安全 Singleflight TTL 缓存 + 原子写盘。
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
from metrics import RF, futures_stats

SPECS = fe.SPECS
ORDER = fe.ORDER
CASH_MODE = "notional_1x"
FEE_RATE = fe.FEE_RATE
WINDOW = fe.WINDOW
HI = fe.HI
EARLY_DAYS = fe.EARLY_DAYS
SLOPE_THRESH = fe.SLOPE_THRESH
MARGIN_RATE = 0.12

CACHE_FILE = os.path.join(_BASE, ".roll_futures_cache.json")
_CACHE = TTLCache(ttl=1800)

COLORS = {
    "IC": "var(--rf-ic)", "IF": "var(--rf-if)",
    "IH": "var(--rf-ih)", "IM": "var(--rf-im)",
}

RF_CSS = """
<style>
.rf-panel{--rf-ic:#0038d1;--rf-if:#b45309;--rf-ih:#047857;--rf-im:#6d4aff;
background:var(--card);border:1px solid var(--line);border-radius:8px;
padding:18px 20px;margin-bottom:16px;box-shadow:var(--shadow)}
html[data-theme="dark"] .rf-panel{--rf-ic:#6b9eff;--rf-if:#fbbf24;--rf-ih:#34d399;--rf-im:#a78bfa}
.rf-head{margin-bottom:14px;padding-bottom:12px;border-bottom:1px solid var(--line);display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:8px}
.rf-head b{font-size:var(--text-heading);font-weight:680;letter-spacing:-.015em;color:var(--ink);display:inline-flex;align-items:center;gap:9px}
.rf-head b::before{content:"";width:3.5px;height:16px;border-radius:2px;background:var(--futu);display:inline-block}
.rf-head span{font-weight:400;color:var(--muted);font:400 var(--text-sm)/1.3 var(--num);font-variant-numeric:tabular-nums}
.rf-ctrl{display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;margin:4px 0 12px}
.rf-legend{display:flex;gap:8px;flex-wrap:wrap}
.rf-legend button{display:inline-flex;align-items:center;gap:7px;background:var(--surface);
border:1px solid var(--line-strong);border-radius:6px;padding:5px 11px;font-size:var(--text-sm);font-weight:600;
color:var(--ink);cursor:pointer;transition:border-color .16s var(--ease),opacity .16s var(--ease);font-variant-numeric:tabular-nums}
.rf-legend button:hover{border-color:var(--sw)}
.rf-legend button i{width:8px;height:8px;border-radius:2px;background:var(--sw);flex-shrink:0}
.rf-legend button em{font:700 var(--text-sm)/1.2 var(--num);font-style:normal;color:var(--sw);margin-left:2px}
.rf-legend button.off{opacity:.36;filter:grayscale(.4)}
.rf-chart{margin:4px 0 2px;position:relative}
.rf-chart canvas{display:block;width:100%;height:310px;touch-action:none}
.rf-hint{color:var(--faint2);font-size:var(--text-sm);margin:6px 0 14px}
.rf-metrics{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px;margin:0 0 14px}
.rf-mcard{position:relative;overflow:hidden;border:1px solid var(--line);border-top:2.5px solid var(--sw);border-radius:7px;padding:14px 16px;
background:var(--surface);transition:border-color .16s var(--ease)}
.rf-mcard:hover{border-color:var(--line-strong);border-top-color:var(--sw)}
.rf-mhead{display:flex;align-items:center;gap:8px;font-size:var(--text-body);font-weight:680;
color:var(--ink);margin-bottom:4px;flex-wrap:wrap}
.rf-mhead i{width:8px;height:8px;border-radius:2px;background:var(--sw);flex-shrink:0}
.rf-badge{font-size:12px;font-weight:620;padding:2px 7px;border-radius:4px;margin-left:auto}
.rf-badge.is-blow{background:var(--soft-bad);color:var(--over)}
.rf-badge.is-safe{background:var(--soft-ok);color:var(--under)}
.rf-msub{font:500 var(--text-sm)/1.4 var(--num);color:var(--muted);margin-bottom:10px;padding-bottom:8px;border-bottom:1px solid var(--line);font-variant-numeric:tabular-nums}
.rf-mgrid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:4px 18px}
.rf-mrow{display:flex;justify-content:space-between;align-items:baseline;gap:6px;
padding:4px 0;font-size:var(--text-sm);border-bottom:1px solid var(--line)}
.rf-mrow:nth-last-child(-n+2){border-bottom:0}
.rf-mrow span{color:var(--muted)}
.rf-mrow em{font:700 var(--text-sm)/1.2 var(--num);font-style:normal;font-variant-numeric:tabular-nums;color:var(--ink)}
.rf-mrow em.up{color:var(--over)}
.rf-mrow em.down{color:var(--under)}
.rf-fs{position:fixed;inset:0;z-index:9999;background:var(--bg);padding:16px 20px;
display:flex;flex-direction:column;overflow:auto}
.rf-fs[hidden]{display:none}
.rf-fs-bar{display:flex;align-items:center;gap:10px;padding-bottom:12px;
font-size:var(--text-body);font-weight:660;color:var(--ink)}
.rf-fs-bar>span{margin-right:auto}
.rf-fs-bar button{background:var(--surface);color:var(--strong);border:1px solid var(--line-strong);
border-radius:6px;padding:5px 12px;font-size:var(--text-sm);font-weight:580;cursor:pointer;margin-left:8px;
transition:color .16s var(--ease),border-color .16s var(--ease),background-color .16s var(--ease)}
.rf-fs-bar button:hover{color:var(--futu);border-color:var(--futu);background:var(--futu-soft)}
.rf-fs-body{flex:1;position:relative;min-height:320px}
.rf-fs-body canvas{width:100%;height:100%;display:block;touch-action:none}
.rf-note{color:var(--muted);font-size:var(--text-sm);margin-top:14px;padding-top:12px;border-top:1px solid var(--line);font-variant-numeric:tabular-nums;line-height:1.72}
.rf-note b{color:var(--strong);font-weight:620}
.rf-risk{background:var(--soft-bad);border:1px solid var(--alert-line);border-left:3.5px solid var(--over);border-radius:7px;padding:12px 16px;
font-size:var(--text-sm);color:var(--strong);line-height:1.68}
.rf-risk.is-safe{background:var(--surface);border-color:var(--line);border-left-color:var(--under)}
.rf-risk>b{display:block;color:var(--over);font-size:var(--text-body);font-weight:700;margin-bottom:4px}
.rf-risk.is-safe>b{color:var(--ink)}
.rf-risk .warn{color:var(--over);font-weight:600;margin-top:4px}
.rf-risk.is-safe .warn{color:var(--muted);font-weight:500}
@media(max-width:720px){.rf-panel{padding:14px 12px}.rf-metrics{grid-template-columns:1fr;gap:10px}
.rf-chart canvas{height:240px}.pm-range{margin-left:0}}
</style>
"""


def _load_cache():
    d = read_json(CACHE_FILE)
    if isinstance(d, dict) and all(k in d for k in ORDER):
        return d
    return None


def _fetch_all():
    """抓四品种真实月合约（覆盖至 today+7月且刷新所有活跃合约）+ 现货指数。"""
    cached = _load_cache() or {k: {"fut": {}, "spot": {}} for k in ORDER}
    out = {}
    for code in ORDER:
        prev = cached.get(code, {})
        prod = fe.fetch_product(code, cached_fut=prev.get("fut"),
                                cached_spot=prev.get("spot"), full=False)
        if not prod:
            return None
        out[code] = prod
    atomic_write_json(CACHE_FILE, out)
    return out


def _compute_uncached():
    data = _fetch_all()
    if not data:
        return None

    spot_sets = [set(data[k]["spot"]) for k in ORDER]
    common = set.intersection(*spot_sets)
    if not common:
        return None
    max_common = max(common)

    full = {}
    metas = {}
    for k in ORDER:
        fut, spot = data[k]["fut"], data[k]["spot"]
        meta = fe.build_meta(k, fut)
        if not meta:
            return None
        metas[k] = meta
        full[k] = sorted(d for d in spot if d <= max_common
                         and fe.candidates(fut, spot, meta, d, datetime.date.fromisoformat(d)))

    full_sets = {k: set(full[k]) for k in ORDER}
    dates = sorted(d for d in common if all(d in full_sets[k] for k in ORDER))
    if len(dates) < 250:
        return None

    d0 = dates[0]
    dd0 = datetime.date.fromisoformat(d0)
    lines = {}
    blowups = []
    for code in ORDER:
        spec = SPECS[code]
        fut, spot, meta = data[code]["fut"], data[code]["spot"], metas[code]
        # 按各自起点 1 手合约名义价值配足 1.0× 全额现金（等杠杆同图对比、零强平）
        sig0 = fe.pick_term_slope(fut, spot, meta, d0, dd0, cur_code=None, slope_thresh=SLOPE_THRESH)
        c0_init = sig0["pick"] if sig0 else None
        px0_init = fe._close_of(fut.get(c0_init, {}).get(d0)) if c0_init else None
        if not px0_init or px0_init <= 0:
            return None
        cash0 = px0_init * spec["mult"]

        sim = fe.simulate_roll(fut, meta, dates,
                               mult=spec["mult"], fee_rate=FEE_RATE,
                               mode="term_slope", spot=spot,
                               early_days=EARLY_DAYS, slope_thresh=SLOPE_THRESH,
                               slippage_pts=fe.SLIPPAGE_PTS,
                               initial_cash=cash0,
                               maint_margin_rate=MARGIN_RATE)
        daily = sim["daily_pnl"]
        fees = sim["cum_fee"]
        acct = [cash0 + daily[i] - fees[i] for i in range(len(dates))]
        vals = [a / cash0 * 100.0 for a in acct]
        st = futures_stats(vals, dates, rf=RF, base=100.0)
        liq = bool(sim.get("liquidated"))
        liq_d = sim.get("liquidated_date")
        if liq:
            st["calmar"] = None
        if st.get("ever_negative") or liq:
            blowups.append({"code": code, "date": liq_d or st["min_date"],
                            "min_val": st["min_val"], "liquidated": liq})
        notional0 = cash0
        lev0 = notional0 / cash0 if cash0 else 0.0
        last_d = dates[-1]
        last_dd = datetime.date.fromisoformat(last_d)
        cur_hold = sim["holdings"].get(last_d)
        cur_exp = meta.get(cur_hold) if cur_hold else None
        days_left = (cur_exp - last_dd).days if cur_exp else None
        sig_last = fe.pick_term_slope(fut, spot, meta, last_d, last_dd,
                                      cur_code=cur_hold, slope_thresh=SLOPE_THRESH) or {}
        near_last = sig_last.get("near")
        far_last = sig_last.get("far")
        tgt_side = sig_last.get("side", "near")
        tgt_code = sig_last.get("pick")
        near_ann = round(sig_last["near_ann"], 2) if "near_ann" in sig_last else None
        far_ann = round(sig_last["far_ann"], 2) if "far_ann" in sig_last else None
        slope_last = round(sig_last["slope"], 2) if "slope" in sig_last else None
        rolled_today = next((r for r in reversed(sim["rolls"]) if r["d"] == last_d), None)
        lines[code] = {
            "key": code, "label": "{} {}".format(code, spec["name"]),
            "color": COLORS[code], "width": 1.9,
            "v": vals, "ev": sim["rolls"],
            "latest": {
                "date": last_d, "holding": cur_hold,
                "expiry": cur_exp.isoformat() if cur_exp else "",
                "days_left": days_left,
                "near": near_last, "far": far_last,
                "near_ann": near_ann, "far_ann": far_ann, "slope": slope_last,
                "target_side": tgt_side, "target": tgt_code,
                "rolled_today": rolled_today,
            },
            "ret": st["ret"], "ann": st["ann"], "mdd": st["mdd"],
            "vol": st["vol"], "sharpe": st["sharpe"], "calmar": st["calmar"],
            "ever_negative": st["ever_negative"], "liquidated": liq, "liquidated_date": liq_d,
            "min_val": st["min_val"], "min_date": st["min_date"],
            "cash": cash0, "notional0": notional0, "lev0": lev0,
            "n_rolls": len(sim["rolls"]),
            "fee_total": fees[-1] if fees else 0.0,
            "pnl": daily[-1],
        }

    return {
        "name": "滚期指", "dates": dates, "lines": lines,
        "start": dates[0], "end": dates[-1], "points": len(dates),
        "cash_mode": CASH_MODE,
        "cash_by_code": {k: lines[k]["cash"] for k in ORDER},
        "fee_rate": FEE_RATE, "strategy": "term_slope",
        "early_days": EARLY_DAYS, "slope_thresh": SLOPE_THRESH,
        "window": WINDOW, "hi": HI,
        "mult": {k: SPECS[k]["mult"] for k in ORDER},
        "margin_rate": MARGIN_RATE * 100.0, "rf": RF * 100.0,
        "order": list(ORDER), "blowups": blowups,
    }


def compute(force=False):
    """产出四品种对比结果（线程安全 Singleflight TTL 缓存）。失败返回 None。"""
    return _CACHE.get_or_compute(_compute_uncached, force=force)


def _chart_payload(series):
    payload = {
        "d": series["dates"],
        "lines": [
            {"key": k, "label": series["lines"][k]["label"],
             "color": COLORS[k], "width": 1.9,
             "v": [round(x, 3) for x in series["lines"][k]["v"]]}
            for k in series["order"]
        ],
    }
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _fmt_pct(v):
    return "—" if v is None else "{:+.1f}%".format(v)


def _fmt_ratio(v):
    return "—" if v is None else "{:.2f}".format(v)


def _metric_cards(series):
    cards = []
    for k in series["order"]:
        L = series["lines"][k]
        rows = [
            ("ret", "累计收益", _fmt_pct(L["ret"]), "up" if L["ret"] >= 0 else "down"),
            ("ann", "年化收益", _fmt_pct(L["ann"]),
             ("up" if L["ann"] >= 0 else "down") if L["ann"] is not None else ""),
            ("mdd", "最大回撤", _fmt_pct(L["mdd"]), "down"),
            ("sharpe", "夏普率", _fmt_ratio(L["sharpe"]), ""),
            ("vol", "年化波动", "{:.1f}%".format(L["vol"]), ""),
            ("calmar", "卡玛比率", _fmt_ratio(L["calmar"]), ""),
            ("n_rolls", "展期次数", "{} 次".format(L["n_rolls"]), ""),
            ("fee_total", "手续费", "¥{:,.0f}".format(L["fee_total"]), ""),
        ]
        body = "".join(
            '<div class="rf-mrow"><span>{label}</span>'
            '<em data-k="{k}" data-m="{m}"{cls}>{v}</em></div>'.format(
                label=label, k=k, m=m, cls=(' class="' + cls + '"') if cls else '', v=v)
            for m, label, v, cls in rows)
        if L.get("liquidated"):
            badge = '<span class="rf-badge is-blow" title="{} 触发 12% 保证金强平，净值最低 {:.1f}">已强平</span>'.format(
                L.get("liquidated_date") or L["min_date"], L["min_val"])
        elif L.get("ever_negative"):
            badge = '<span class="rf-badge is-blow" title="{} 净值最低 {:.1f}">曾穿仓</span>'.format(
                L["min_date"], L["min_val"])
        else:
            badge = '<span class="rf-badge is-safe">1.0× 全额 · 零强平</span>'
        cards.append(
            '<div class="rf-mcard" data-key="{k}" style="--sw:{c}">'
            '<div class="rf-mhead"><i></i><b>{k} {name}</b>{badge}</div>'
            '<div class="rf-msub">物理 1 手 · {mult:g} 元/点 · 1.0× 全额本金 ¥{notional:,.0f}</div>'
            '<div class="rf-mgrid">{body}</div></div>'.format(
                k=k, c=COLORS[k], name=SPECS[k]["name"], badge=badge,
                mult=SPECS[k]["mult"], notional=L.get("notional0", 0.0), body=body))
    return '<div class="rf-metrics" id="rfMetrics">' + "".join(cards) + '</div>'


RF_CHART_JS = r"""
(function () {
  var C = window.PMChart;
  var dataEl = document.getElementById('rfData');
  if (!C || !dataEl || !window.CanvasRenderingContext2D) return;
  var D;
  try { D = JSON.parse(dataEl.textContent); } catch (e) { return; }
  var dates = D.d, lines = D.lines, n = dates.length;
  if (!n) return;
  lines.forEach(function (L) { L.on = true; });
  var main = document.getElementById('rfCanvas');
  var tip = document.getElementById('rfTip');
  var fs = document.getElementById('rfFs');
  var fsCanvas = document.getElementById('rfFsCanvas');
  var fsTip = document.getElementById('rfFsTip');
  if (!main) return;
  var host = main.closest('.rf-panel') || document.documentElement;
  var view = { a: 0, b: n - 1 }, MINSPAN = Math.min(20, n - 1);
  var hover = -1, pinned = -1, gMain = null, gFs = null;
  function shown() { return lines.filter(function (L) { return L.on !== false; }); }
  function draw(canvas, tipEl) {
    var env = C.prepCanvas(canvas); if (!env) return null;
    var ctx = env.ctx, w = env.w, h = env.h;
    var padL = w < 420 ? 48 : 56, padR = 16, padT = 14, padB = 28;
    var pw = w - padL - padR, ph = h - padT - padB;
    var i0 = Math.max(0, Math.floor(view.a)), i1 = Math.min(n - 1, Math.ceil(view.b));
    var vis = shown();
    var bd = C.bounds(vis.map(function (L) { return L.v; }), i0, i1, [100], 5);
    var X = function (i) { return padL + (i - view.a) / Math.max(0.0001, view.b - view.a) * pw; };
    var Y = function (v) { return padT + (bd.max - v) / Math.max(0.0001, bd.max - bd.min) * ph; };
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
    vis.forEach(function (L, idx) {
      var col = C.cv(host, L.color);
      var pts = [];
      for (var i = i0; i <= i1; i++) pts.push({ x: X(i), y: Y(L.v[i]) });
      if (idx === 0 || vis.length === 1) {
        C.fillArea(ctx, pts, padT + ph, padT, col, vis.length === 1 ? 0.17 : 0.085);
      }
      C.strokePts(ctx, pts, col, vis.length === 1 ? 2.2 : L.width);
      if (i1 === n - 1 && pts.length) {
        var lp = pts[pts.length - 1];
        C.drawEndDot(ctx, host, lp.x, lp.y, col, 2.7);
      }
    });
    var ai = hover >= 0 ? hover : pinned;
    if (ai >= i0 && ai <= i1) {
      var hx = X(ai);
      C.drawCrosshair(ctx, host, hx, padT, ph, dates[ai], w, h, padB, padL, padR);
      vis.forEach(function (L) {
        C.drawFocusDot(ctx, host, hx, Y(L.v[ai]), C.cv(host, L.color), 3.3);
      });
      var rows = ['<div class="pf-tip-d">' + dates[ai] + '</div>'];
      vis.forEach(function (L) {
        rows.push('<div><i style="background:' + C.cv(host, L.color) + '"></i>' + L.label +
                  '<em>' + C.fmt(L.v[ai] - 100, 1) + '%</em></div>');
      });
      C.placeTip(tipEl, rows.join(''), hx, w, padT);
    } else if (tipEl) { tipEl.style.display = 'none'; }
    return { padL: padL, pw: pw, padT: padT, ph: ph };
  }
  function redraw() {
    gMain = draw(main, tip);
    if (fs && !fs.hidden) gFs = draw(fsCanvas, fsTip);
  }
  var rangeCtrl = C.bindRange(document.getElementById('rfRange'), {
    getHi: function () { return n - 1; },
    getDate: function (i) { return dates[i]; },
    view: view,
    getMinSpan: function () { return MINSPAN; },
    onChange: function () { hover = -1; pinned = -1; redraw(); }
  });
  C.bindInteractive({
    main: main, fs: fs, fsCanvas: fsCanvas,
    fsClose: document.getElementById('rfFsClose'),
    fsReset: document.getElementById('rfFsReset'),
    view: view, getHi: function () { return n - 1; }, getMinSpan: function () { return MINSPAN; },
    getGeom: function (isFs) { return isFs ? gFs : gMain; },
    onHover: function (idx) { hover = idx; },
    onClick: function (p) { pinned = p.idx; hover = -1; return false; },
    onReset: function () { view.a = 0; view.b = n - 1; hover = -1; pinned = -1; },
    onViewport: function () { rangeCtrl.sync(); },
    redraw: redraw
  });
  var legend = document.getElementById('rfLegend');
  if (legend) {
    Array.prototype.forEach.call(legend.querySelectorAll('button[data-key]'), function (btn) {
      var L = lines.filter(function (x) { return x.key === btn.getAttribute('data-key'); })[0];
      if (!L) return;
      // 图例 --sw 保持 inline 的 var(--rf-*) 引用，不固化为解析值：
      // 暗色主题切换时曲线/卡片随 CSS 变量变色，固化会让图例色与二者脱钩。
      btn.addEventListener('click', function () {
        L.on = !L.on;
        btn.classList.toggle('off', !L.on);
        btn.setAttribute('aria-pressed', L.on ? 'true' : 'false');
        redraw();
      });
    });
  }
  redraw();
})();
"""


def render_block(series):
    """生成滚期指四品种对比完整 HTML 板块（首屏优先呈现曲线与可交互图例）。"""
    if not series:
        return ""
    dates = series["dates"]
    legend = "".join(
        '<button type="button" data-key="{k}" aria-pressed="true" style="--sw:{c}">'
        '<i></i>{label}<em>{s:+.1f}%</em></button>'.format(
            k=k, c=COLORS[k], label=series["lines"][k]["label"], s=series["lines"][k]["ret"])
        for k in series["order"])

    cash_desc = " / ".join(
        "{} ¥{:,.0f}".format(k, series["lines"][k].get("notional0", 0.0))
        for k in series["order"]
    )
    blowups = series.get("blowups") or []
    if blowups:
        b_txt = "、".join("{} 于 {} 最低跌至 {:.1f}".format(
            b["code"], b["date"], b["min_val"]) for b in blowups)
        risk_cls = "rf-risk"
        risk = (
            "<b>保证金与穿仓警示</b>"
            "<div>历史窗口内 {} 曾触发 12% 维持保证金强平或权益转负，账户强平后冻结权益不再复活。</div>"
            "<div class=\"warn\">已计每腿 1.0 点滑点与 12% 维持保证金强平，未模拟盘中瞬时穿仓与大资金冲击。</div>"
        ).format(b_txt)
    else:
        risk_cls = "rf-risk is-safe"
        risk = (
            "<b>等杠杆全额基准说明（起点 1.0× · 物理 1 手 · 零强平）</b>"
            "<div>四品种均按各自共同起点 1 手合约名义价值配足 1.0× 全额本金（{}），净值统一以 100 起点同图对比；"
            "全周期零强平、不叠加闲置保证金利息，纯粹反映「指数涨跌 + 贴水展期 Alpha − 换月摩擦」。</div>"
            "<div class=\"warn\">注：若实盘额外加杠杆或叠配 ETF（Return Stacking），请参考「永久增强」页的双池与 18% 提保风控测算。</div>"
        ).format(cash_desc)

    note = ("共同窗口 {start} → {end}（{pts} 个交易日，受 IM 2022-07-22 上市限制）· "
            "每品种物理 1 手真实月合约，各自按起点名义价值配足 1.0× 全额现金（{cash_desc}），单边手续费万 {fee:.2f}（IC/IM 乘数 200、IF/IH 300）· "
            "期限结构斜率择时 + 提前 {ed} 自然日换月（距到期 ≤ {ed} 天收盘平旧开新；候选季月年化贴水 − 下月年化贴水 ≥ {st:+.1f}% 选季月，否则选下月，零历史窗口、无未来函数；每腿 1.0 点滑点 + 12% 维持保证金强平校验）· "
            "不叠加闲置资金利息；年化按日历天 CAGR；波动率与夏普按固定初始本金日盈亏率（无风险利率 {rf:.0f}%）计。").format(
                start=dates[0], end=dates[-1], pts=len(dates), cash_desc=cash_desc,
                ed=series.get("early_days", EARLY_DAYS), st=series.get("slope_thresh", SLOPE_THRESH),
                fee=series["fee_rate"] * 10000, rf=series["rf"])
    chart = (
        '<div class="rf-chart" id="rfChart">'
        '<canvas id="rfCanvas" role="img" aria-label="四品种滚期指净值对比：滚轮或双指缩放，点击曲线锁定当日读数"></canvas>'
        '<div class="pf-tip" id="rfTip"></div></div>'
        '<div class="rf-hint">点击上方品种胶囊隐藏/显示曲线 · 滚轮/双指缩放 · 拖动平移 · 双击复位 · 点击空白全屏</div>'
        '<div class="rf-fs" id="rfFs" hidden>'
        '<div class="rf-fs-bar"><span>滚期指走势 · 全屏</span>'
        '<button type="button" id="rfFsReset">复位</button>'
        '<button type="button" id="rfFsClose">关闭 ✕</button></div>'
        '<div class="rf-fs-body"><canvas id="rfFsCanvas"></canvas><div class="pf-tip" id="rfFsTip"></div></div>'
        '</div>'
        '<script type="application/json" id="rfData">' + _chart_payload(series) + '</script>'
        '<script>' + RF_CHART_JS + '</script>'
    )
    head = '<div class="rf-head"><b>滚期指四品种对比</b><span>IC / IF / IH / IM 起点 1.0× 全额本金（物理 1 手）· {} → {}</span></div>'.format(
        dates[0], dates[-1])
    range_bar = (
        '<div class="pm-range" id="rfRange" role="group" aria-label="时间区间">'
        '<button type="button" data-span="1y">近1年</button>'
        '<button type="button" data-span="3y">近3年</button>'
        '<button type="button" data-span="all" class="on">全部</button></div>'
    )
    return (
        '<section class="rf-panel">'
        + head +
        '<div class="rf-ctrl">'
        '<div class="rf-legend" id="rfLegend" role="group" aria-label="曲线显示控制">' + legend + '</div>'
        + range_bar + '</div>'
        + chart
        + _metric_cards(series) +
        '<div class="' + risk_cls + '">' + risk + '</div>'
        '<div class="rf-note"><b>回测口径：</b>' + note + '</div>'
        '</section>'
    )


if __name__ == "__main__":
    s = compute(force=True)
    if not s:
        print("compute FAILED")
        raise SystemExit(1)
    print("共同窗口 {} → {} ({} 点)".format(s["start"], s["end"], s["points"]))
    for k in ORDER:
        L = s["lines"][k]
        print("{:<3} 本金 ¥{:>9,.0f}  累计 {:>8.2f}%  年化 {:>8s}  回撤 {:>7.2f}%  波动 {:>6.2f}%  夏普 {:>5.2f}  换手 {:>3d}  费 {:>8.0f}  强平={}".format(
            k, L["notional0"], L["ret"], _fmt_pct(L["ann"]), L["mdd"], L["vol"], L["sharpe"], L["n_rolls"], L["fee_total"], L["liquidated"]))
