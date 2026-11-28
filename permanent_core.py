#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
永久组合（境内 ETF 复刻版）净值走势图 —— 独立派生模块，与偏离监控口径隔离。

设计（第一性原理）：
- 标的来自用户逐轮批准：标普500 12.5% + 纳指100 12.5% + 全球收益债券 30%
  + 黄金 25% + 5年国债 20%（股票腿 25% 对半拆；长债/短债比例由用户指定）。
- 短债 511010 是 5 年期国债 ETF，严格说是中短久期而非现金等价物；
  长债 501300 是 QDII-纯债 LOF，跟踪美国综合债（含信用债），非纯长期国债。
  两者均为用户在知悉属性后的明确选择，本模块如实标注、不擅自替换。
- 净值全部从东财 lsjz 接口抓取，起点取各腿都有净值的共同起始日（数据派生，
  不写死）。QDII 比境内晚一天，用日期交集自动对齐。
- 四种方案并列（用户要求）：买入持有、原生 ±40%、10% 偏离、8% 偏离。
  其中原生档是布朗原生策略的相对偏离形态，算法保持原样不动；8/10 档是用户自设
  阈值，按用户明确要求使用与「组合列表」监控板块相同的偏离率公式。两种口径各自
  对应不同策略定义，故并列展示、不合并，页面逐一标注口径，避免混淆。
- 原生档口径：布朗《Fail-Safe Investing》(1999) 原生为四类各 25%、任一跌破 15%
  或涨过 35% 时全组合重置回 25%。等权下 15/35 即「相对目标权重 ±40%」；
  本组合五腿非等权，绝对带会令 12.5% 的股票腿起步即越界，故按相对偏离
  max|实际/目标 − 1| > 40% 判定，全组合重置。按日检查，等价原文「年内异动可加查」。
- 8/10 档口径：dev = Σ|目标权重 − 实际权重| / 2，单位 pp（单边换手比例），
  与 monitor_core._compute / _recompute_dev 逐字一致；阈值 8pp / 10pp。
- 买入持有 = 偏离阈值无穷大（永不触发），同一回测函数；共用同一净值/日期源，
  只以 (mode, band) 区分，杜绝各档实现漂移。
- 四种方案均计算累计收益、最大回撤、年化收益与夏普率。夏普按日收益序列年化：
  (算术年化收益 − 无风险利率 2%) / (日收益标准差 × √252)，口径在页面标注。
- 只算、只画，不写运行态、不碰 store、不改 core。断网/抓取失败 fail-closed。
"""
import json
import os
import statistics
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor

BASE = os.path.dirname(os.path.abspath(__file__))
NAV_API = "https://api.fund.eastmoney.com/f10/lsjz?fundCode={code}&pageIndex={p}&pageSize=20&startDate={s}&endDate={e}"
NAV_HEADERS = {"User-Agent": "Mozilla/5.0", "Referer": "https://fundf10.eastmoney.com/"}

# 用户批准的标的（顺序固定）；权重之和 = 1.0
LEGS = [
    {"code": "513500", "name": "标普500ETF",       "weight": 0.125, "role": "股票·标普500"},
    {"code": "513100", "name": "纳指ETF",          "weight": 0.125, "role": "股票·纳指100"},
    {"code": "501300", "name": "海富通全球收益债", "weight": 0.30,  "role": "长期债·全球债"},
    {"code": "518880", "name": "黄金ETF",          "weight": 0.25,  "role": "黄金"},
    {"code": "511010", "name": "国债ETF国泰",      "weight": 0.20,  "role": "短债·国债5年"},
]
assert abs(sum(l["weight"] for l in LEGS) - 1.0) < 1e-9, "权重必须合计 100%"

# 原生 15/35 在等权 25% 下的相对偏离：35/25-1 = 0.40，1-15/25 = 0.40。
NATIVE_BAND = 0.35 / 0.25 - 1
assert abs((1 - 0.15 / 0.25) - NATIVE_BAND) < 1e-9, "原生上下界应给出同一相对带"

# 四种方案的三档再平衡（买入持有另计）：mode 决定偏离率口径，二者对应不同策略定义。
# rel  = 原生相对偏离 max|实际/目标−1|，原生策略原样不动，band 为比例。
# combo= 组合列表口径 Σ|目标−实际|/2，band 单位为 pp。
REBAL_BANDS = [
    {"key": "native", "label": "原生 ±40%", "mode": "rel",   "band": NATIVE_BAND,
     "color": "var(--brand)", "unit": "相对"},
    {"key": "rb10",   "label": "10% 偏离",  "mode": "combo", "band": 10.0,
     "color": "var(--accent)", "unit": "pp"},
    {"key": "rb8",    "label": "8% 偏离",   "mode": "combo", "band": 8.0,
     "color": "var(--over)", "unit": "pp"},
]
RF = 0.02  # 夏普率无风险利率假设（2%），页面如实标注

_CACHE = {"ts": 0.0, "navs": None, "series": None}
_TTL = 1800  # 30 分钟；净值日更，无需更频繁
_NAV_CACHE = os.path.join(BASE, ".perm_nav_cache.json")  # 磁盘缓存，避免重启/TTL 过期重抓全历史


def _fetch_page(code, p, s, e, retries=3):
    """抓一页，失败重试。返回 data dict 或 None（重试耗尽）。"""
    url = NAV_API.format(code=code, p=p, s=s, e=e)
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers=NAV_HEADERS)
            with urllib.request.urlopen(req, timeout=15) as resp:
                return json.loads(resp.read().decode("utf-8", "ignore"))
        except Exception:
            time.sleep(0.1 * (attempt + 1))
    return None


def _fetch_seg(code, year):
    """抓某一自然年。返回 {date:nav}；None 表示该段抓取失败（不完整）。"""
    s, e = "{}-01-01".format(year), "{}-12-31".format(year)
    first = _fetch_page(code, 1, s, e)
    if first is None:
        return None
    total = int(first.get("TotalCount") or 0)
    seg = {}
    p = 1
    while True:
        data = first if p == 1 else _fetch_page(code, p, s, e)
        if data is None:
            return None  # 中途丢页 -> 整段失败，交由上层重试
        rows = (data.get("Data") or {}).get("LSJZList") or []
        if not rows:
            break
        for x in rows:
            if x.get("FSRQ") and (x.get("LJJZ") or x.get("DWJZ")):
                seg[x["FSRQ"]] = float(x.get("LJJZ") or x["DWJZ"])
        if total and len(seg) >= total:
            break
        p += 1
        time.sleep(0.02)
    # 完整性校验：抓到的唯一日期数必须接近接口报的总数，否则视为丢页
    if total and len(seg) < total * 0.99:
        return None
    return seg


def _fetch_one(code):
    """抓单只全部历史累计净值 -> {date: nav}。

    按自然年分段抓（东财单段有条数上限，每页固定 20 条），逐段翻到
    TotalCount 为止。段内/段级均重试并校验完整性，任一段彻底失败则抛错，
    让上层 fail-closed，绝不用残缺数据推出漂移的起点。
    """
    out = {}
    this_year = time.localtime().tm_year
    for year in range(2010, this_year + 1):
        seg = None
        for _ in range(3):  # 整段重试
            seg = _fetch_seg(code, year)
            if seg is not None:
                break
        if seg is None:
            raise RuntimeError("{} {} 年数据抓取失败".format(code, year))
        out.update(seg)
    return out


def _load_nav_cache():
    """读磁盘缓存：{code: {date: nav}}。损坏/缺失返回 None。"""
    try:
        with open(_NAV_CACHE, "r", encoding="utf-8") as f:
            d = json.load(f)
        if not isinstance(d, dict) or not d.get("navs"):
            return None
        navs = d["navs"]
        if all(isinstance(navs.get(c), dict) and navs[c] for c in [l["code"] for l in LEGS]):
            return navs
    except Exception:
        pass
    return None


def _save_nav_cache(navs):
    try:
        tmp = _NAV_CACHE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"navs": navs}, f, ensure_ascii=False)
        os.replace(tmp, _NAV_CACHE)
    except Exception:
        pass  # 缓存写失败不影响本次计算


def _fetch_incremental(cached):
    """在已有全历史基础上只抓最近一段，避免每次重抓 17 年。"""
    codes = [l["code"] for l in LEGS]
    # 从各腿最新日期的最早者开始，回看 30 天（修正可能的净值追溯调整）
    last = min(max(cached[c]) for c in codes)
    y, m, d = map(int, last.split("-"))
    import datetime
    start = (datetime.date(y, m, d) - datetime.timedelta(days=30)).isoformat()
    this_year = time.localtime().tm_year
    with ThreadPoolExecutor(max_workers=len(codes)) as ex:
        segs = list(ex.map(lambda c: _fetch_seg(c, this_year), codes))
    if any(s is None for s in segs):
        raise RuntimeError("增量抓取失败")
    navs = {c: dict(cached[c]) for c in codes}
    for c, seg in zip(codes, segs):
        navs[c].update({k: v for k, v in seg.items() if k >= start})
    return navs


def _fetch_all():
    codes = [l["code"] for l in LEGS]
    cached = _load_nav_cache()
    if cached:
        try:
            navs = _fetch_incremental(cached)
            # 回写增量结果：否则缓存永远落后一天，网络失败退回缓存时
            # 页面基准日会凭空倒退（同一份数据出现两个「截至」日期）。
            _save_nav_cache(navs)
        except Exception:
            navs = cached  # 增量失败退回缓存，但绝不冒充当日：由 end 日期如实呈现
    else:
        try:
            with ThreadPoolExecutor(max_workers=5) as ex:
                vals = list(ex.map(_fetch_one, codes))
        except Exception:
            return None  # 抓取/完整性校验失败 -> fail-closed
        navs = dict(zip(codes, vals))
        if any(not navs.get(c) for c in codes):
            return None
        _save_nav_cache(navs)
    # fail-closed：任一腿无数据则不产出，绝不拿残缺数据冒充完整走势
    if any(not navs.get(c) for c in codes):
        return None
    return navs


def compute(force=False):
    """返回合成结果 dict，失败返回 None。带进程内 TTL 缓存。"""
    now = time.time()
    if (not force and _CACHE["series"] and _CACHE["navs"]
            and now - _CACHE["ts"] < _TTL):
        return _CACHE["series"]
    navs = _fetch_all()
    if not navs:
        return None
    codes = [l["code"] for l in LEGS]
    # 共同交易日 = 5 只都有净值的日期交集；起点取最早
    common = set(navs[codes[0]])
    for c in codes[1:]:
        common &= set(navs[c])
    if len(common) < 2:
        return None
    dates = sorted(common)
    start = dates[0]
    end = dates[-1]
    weights = [l["weight"] for l in LEGS]
    for c in codes:
        if navs[c][start] <= 0:
            return None

    def _shares_at(d, total):
        """以 d 日净值、保持组合总市值不变的前提下按目标权重重置份额。

        份额 = (目标权重 × 组合总市值) / 该腿当日净值；总市值必须传入，
        否则会把组合资产缩回 1，凭空抹掉已积累的收益。
        """
        return [w * total / navs[c][d] for w, c in zip(weights, codes)]

    def _replay(mode, band):
        """按给定口径回放全程，返回 (归一化净值序列, 触发事件)。

        mode="rel"   原生相对偏离 max|实际/目标−1|，band 为比例（如 0.40）。
        mode="combo" 组合列表口径 Σ|目标−实际|/2，band 单位为 pp（如 8.0）。
        band=inf 即偏离永不越界 → 份额恒定 → 买入持有。四种方案共用本函数，
        只以 (mode, band) 区分，共用同一净值/日期源，杜绝各档实现漂移。
        """
        sh = _shares_at(start, 1.0)
        raw, events = [], []
        for d in dates:
            v = sum(s * navs[c][d] for s, c in zip(sh, codes))
            raw.append(v)
            mkt = [s * navs[c][d] for s, c in zip(sh, codes)]
            cur_w = [m / v for m in mkt]
            if mode == "rel":
                dev = max(abs(w / t - 1.0) for w, t in zip(cur_w, weights))
                dev_disp = dev * 100.0  # 展示为相对百分比
                worst = max(range(len(LEGS)), key=lambda i: abs(cur_w[i] / weights[i] - 1.0))
            else:
                # 权重以百分数代入，与 monitor_core 的 Σ|目标 − 实际| / 2 同式同量纲
                dev = sum(abs(t * 100.0 - a * 100.0) for t, a in zip(weights, cur_w)) / 2.0
                dev_disp = dev  # 展示为 pp
                worst = max(range(len(LEGS)), key=lambda i: abs(cur_w[i] - weights[i]))
            if dev > band:
                # 触发快照：每只基金在该时点的实际权重 + 标的自起点累计收益。
                # 收益口径与曲线纵轴一致（自 start 归一化），在重置份额之前取值。
                snap = [{"w": cur_w[k] * 100.0,
                         "r": (navs[c][d] / navs[c][start] - 1.0) * 100.0}
                        for k, c in enumerate(codes)]
                events.append({"date": d, "dev": dev_disp, "mode": mode,
                               "leg": LEGS[worst]["name"], "weight": cur_w[worst] * 100.0,
                               "target": weights[worst] * 100.0, "snap": snap})
                sh = _shares_at(d, v)  # 全组合重置回目标权重，非只修越界腿
        base = raw[0]
        return [v / base * 100.0 for v in raw], events

    def _stats(values):
        peak = values[0]
        mdd = 0.0
        for v in values:
            if v > peak:
                peak = v
            dd = (v / peak - 1) * 100.0
            if dd < mdd:
                mdd = dd
        y0, m0, d0 = map(int, start.split("-"))
        y1, m1, d1 = map(int, end.split("-"))
        days = (_dt(y1, m1, d1) - _dt(y0, m0, d0)).days
        ann = ((values[-1] / values[0]) ** (365.0 / days) - 1) * 100.0 if days > 0 else 0.0
        # 夏普：日收益序列年化，(算术年化收益 - RF) / (标准差×√252)
        rets = [values[i] / values[i - 1] - 1.0 for i in range(1, len(values))]
        sd = statistics.pstdev(rets) if len(rets) > 1 else 0.0
        sharpe = (statistics.mean(rets) * 252.0 - RF) / (sd * (252.0 ** 0.5)) if sd > 0 else 0.0
        vol = sd * (252.0 ** 0.5) * 100.0
        return {"ret": (values[-1] / values[0] - 1) * 100.0, "ann": ann,
                "mdd": mdd, "sharpe": sharpe, "vol": vol}

    # 买入持有 = 偏离阈值无穷大；三档再平衡 = 各自 (mode, band)。共用同一 _replay。
    values_bh, _ = _replay("combo", float("inf"))
    runs = {}
    for cfg in REBAL_BANDS:
        vals, ev = _replay(cfg["mode"], cfg["band"])
        runs[cfg["key"]] = dict(_stats(vals), values=vals, events=ev,
                                band=cfg["band"], label=cfg["label"])
    st_bh = _stats(values_bh)
    st_main = runs["native"]  # 主档为原生策略，其余并列展示
    # 事件列表唯一事实源：四档全部触发记录，每条自带方案标签；
    # 避免「统计卡 3 次 / 对比卡合计 10 次」各取一处而互相打架。
    all_events = []
    for cfg in REBAL_BANDS:
        for e in runs[cfg["key"]]["events"]:
            all_events.append(dict(e, band_label=cfg["label"]))
    all_events.sort(key=lambda e: (e["date"], e["band_label"]))

    series = {"dates": dates, "values": st_main["values"], "values_bh": values_bh,
              "start": start, "end": end, "points": len(dates),
              "total_ret": st_main["ret"], "ann": st_main["ann"], "mdd": st_main["mdd"],
              "sharpe": st_main["sharpe"], "vol": st_main["vol"],
              "bh_ret": st_bh["ret"], "bh_ann": st_bh["ann"], "bh_mdd": st_bh["mdd"],
              "bh_sharpe": st_bh["sharpe"], "bh_vol": st_bh["vol"],
              "band": NATIVE_BAND * 100.0, "events": st_main["events"],
              "all_events": all_events,
              "runs": runs, "bands": REBAL_BANDS, "rf": RF,
              "n_legs": len(LEGS)}
    _CACHE["ts"] = now
    _CACHE["navs"] = navs
    _CACHE["series"] = series
    return series


def _dt(y, m, d):
    import datetime
    return datetime.date(y, m, d)


def _chart_payload(series):
    """绘图唯一数据源：日期 + 四条净值 + 各档触发点（含当时持仓快照）+ 标的元信息。

    线的样式在服务端集中定义，前端只负责绘制，避免样式在两处各写一遍而漂移。
    触发点 ev 从纯下标升级为 {i:下标, d:日期, dev:偏离, s:[{w,r}...]}，
    供点击后展示该时点各基金比例与收益率，数据全部来自回测派生，无写死值。
    """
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
        lines.append({"key": key, "label": label, "color": color, "dash": dash,
                      "width": width, "v": vals, "ev": ev})
    return json.dumps({"d": series["dates"], "legs": legs, "lines": lines},
                      separators=(",", ":"), ensure_ascii=False)


CHART_JS = r"""
(function () {
  var dataEl = document.getElementById('pfData');
  if (!dataEl || !window.CanvasRenderingContext2D) return;
  var D;
  try { D = JSON.parse(dataEl.textContent); } catch (e) { return; }
  var dates = D.d, lines = D.lines, legs = D.legs || [], n = dates.length;
  if (!n) return;

  var main = document.getElementById('pfCanvas');
  var tip = document.getElementById('pfTip');
  var snap = document.getElementById('pfSnap');
  var fs = document.getElementById('pfFs');
  var fsCanvas = document.getElementById('pfFsCanvas');
  var fsTip = document.getElementById('pfFsTip');
  var fsSnap = document.getElementById('pfFsSnap');
  if (!main) return;

  function cv(name) {
    return getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  }
  function niceStep(range, target) {
    if (!(range > 0)) return 1;
    var raw = range / target;
    var mag = Math.pow(10, Math.floor(Math.log(raw) / Math.LN10));
    var norm = raw / mag;
    var s = norm <= 1 ? 1 : norm <= 2 ? 2 : norm <= 2.5 ? 2.5 : norm <= 5 ? 5 : 10;
    return s * mag;
  }
  function fmt(x, d) { return (x >= 0 ? '+' : '') + x.toFixed(d); }

  // 视窗 = 索引区间 [a,b]，唯一缩放状态源；滚轮/双击/双指/拖动都改它，再重绘。
  var view = { a: 0, b: n - 1 };
  var MINSPAN = Math.min(15, n - 1);
  var hover = -1;
  var pinnedIdx = -1;    // 点击锁定的读数下标：触屏无悬停也能看日期+收益率，移开鼠标不丢
  var selected = null;   // {line, ev} 当前读数的再平衡点
  function activeIdx() { return hover >= 0 ? hover : pinnedIdx; }

  function clampView() {
    var span = view.b - view.a;
    if (span < MINSPAN) { var m = (view.a + view.b) / 2; span = MINSPAN;
      view.a = m - span / 2; view.b = m + span / 2; }
    if (view.a < 0) { view.a = 0; view.b = span; }
    if (view.b > n - 1) { view.b = n - 1; view.a = n - 1 - span; }
    view.a = Math.max(0, view.a); view.b = Math.min(n - 1, view.b);
  }
  function zoomAt(frac, factor) {
    var a = view.a, b = view.b, span = b - a;
    var m = a + span * frac;
    var ns = Math.max(MINSPAN, Math.min(n - 1, span * factor));
    view.a = m - ns * frac; view.b = view.a + ns;
    clampView(); redraw();
  }
  function panBy(dIndex) {
    var span = view.b - view.a;
    view.a += dIndex; view.b = view.a + span;
    clampView(); redraw();
  }
  function resetView() { view.a = 0; view.b = n - 1; hover = -1; pinnedIdx = -1;
    selected = null; hideSnaps(); redraw(); }

  function draw(canvas, tipEl, hoverIdx) {
    var w = canvas.clientWidth, h = canvas.clientHeight;
    if (!w || !h) return null;
    var dpr = window.devicePixelRatio || 1;
    var bw = Math.round(w * dpr), bh = Math.round(h * dpr);
    if (canvas.width !== bw || canvas.height !== bh) {
      canvas.width = bw; canvas.height = bh;
    }
    var ctx = canvas.getContext('2d');
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, w, h);

    var padL = w < 420 ? 40 : 54, padR = 12, padT = 12, padB = 26;
    var pw = w - padL - padR, ph = h - padT - padB;
    var i0 = Math.max(0, Math.floor(view.a)), i1 = Math.min(n - 1, Math.ceil(view.b));
    var lo = Infinity, hi = -Infinity;
    lines.forEach(function (L) {
      for (var i = i0; i <= i1; i++) { var v = L.v[i]; if (v < lo) lo = v; if (v > hi) hi = v; }
    });
    if (!isFinite(lo) || !isFinite(hi)) { lo = 80; hi = 220; }
    var step = niceStep(hi - lo, 5);
    var yMin = Math.floor(lo / step) * step, yMax = Math.ceil(hi / step) * step;
    if (yMax - yMin < step) yMax = yMin + step;
    var X = function (i) { return padL + pw * (i - view.a) / (view.b - view.a); };
    var Y = function (v) { return padT + ph * (1 - (v - yMin) / (yMax - yMin)); };

    ctx.font = '10px -apple-system,system-ui,sans-serif';
    ctx.lineWidth = 1;
    for (var v = yMin; v <= yMax + step * 0.001; v += step) {
      var gy = Y(v);
      ctx.strokeStyle = cv('--line') || '#eee';
      ctx.beginPath(); ctx.moveTo(padL, gy + 0.5); ctx.lineTo(w - padR, gy + 0.5); ctx.stroke();
      ctx.fillStyle = cv('--faint2') || '#aaa';
      ctx.textAlign = 'left'; ctx.textBaseline = 'bottom';
      ctx.fillText((v - 100 >= 0 ? '+' : '') + (v - 100).toFixed(0) + '%', padL + 3, gy - 2);
    }
    // 年刻度：按视窗跨度自适应，跨度越小显示到月-日
    var spanDays = view.b - view.a;
    var byMonth = spanDays < 90;
    ctx.textAlign = 'center'; ctx.textBaseline = 'top';
    var lastTick = '', yrStep = (w < 420 ? 2 : 1), seen = 0;
    for (var i = i0; i <= i1; i++) {
      var d = dates[i];
      var key = byMonth ? d.slice(0, 7) : d.slice(0, 4);
      var boundary = byMonth ? (d.slice(8, 10) === '01' || i === i0) : (d.slice(5, 7) === '01' || i === i0);
      if (key !== lastTick) {
        lastTick = key;
        if (!byMonth || boundary) {
          var show = byMonth || (seen++ % yrStep === 0);
          if (show) {
            var gx = X(i);
            ctx.fillStyle = cv('--faint2') || '#aaa';
            ctx.textAlign = i === i0 ? 'left' : (i === i1 ? 'right' : 'center');
            ctx.fillText(byMonth ? key.slice(2).replace('-', '/') : key, gx, h - padB + 6);
            ctx.textAlign = 'center';
            ctx.strokeStyle = cv('--line') || '#eee';
            ctx.beginPath(); ctx.moveTo(gx + 0.5, padT); ctx.lineTo(gx + 0.5, padT + ph); ctx.stroke();
          }
        }
      }
    }
    lines.forEach(function (L) {
      ctx.beginPath();
      for (var i = i0; i <= i1; i++) {
        var px = X(i), py = Y(L.v[i]);
        if (i === i0) ctx.moveTo(px, py); else ctx.lineTo(px, py);
      }
      ctx.strokeStyle = cv(L.color); ctx.lineWidth = L.width;
      ctx.setLineDash(L.dash || []); ctx.stroke(); ctx.setLineDash([]);
      // 放大越深，圆点越大，越容易点中
      var dotR = Math.max(L.key === 'native' ? 5 : 3.5, (L.key === 'native' ? 5 : 3.5) + (MINSPAN / (view.b - view.a) - 1) * 3);
      dotR = Math.min(dotR, L.key === 'native' ? 9 : 7);
      L.ev.forEach(function (e) {
        if (e.i < i0 || e.i > i1) return;
        if (L.key === 'native') {
          ctx.strokeStyle = cv('--faint') || '#ccc';
          ctx.lineWidth = 1; ctx.setLineDash([2, 3]);
          ctx.beginPath(); ctx.moveTo(X(e.i), padT); ctx.lineTo(X(e.i), padT + ph); ctx.stroke();
          ctx.setLineDash([]);
        }
        var isSel = selected && selected.line.key === L.key && selected.ev === e;
        ctx.beginPath(); ctx.arc(X(e.i), Y(L.v[e.i]), isSel ? dotR + 2 : dotR, 0, Math.PI * 2);
        ctx.fillStyle = cv(L.color); ctx.fill();
        ctx.strokeStyle = cv('--card') || '#fff'; ctx.lineWidth = isSel ? 2.4 : 1.8; ctx.stroke();
      });
    });

    var geom = { padL: padL, pw: pw, padT: padT, ph: ph };
    if (hoverIdx >= i0 && hoverIdx <= i1) {
      var hx = X(hoverIdx);
      ctx.strokeStyle = cv('--faint4') || '#888'; ctx.lineWidth = 1;
      ctx.setLineDash([3, 3]);
      ctx.beginPath(); ctx.moveTo(hx, padT); ctx.lineTo(hx, padT + ph); ctx.stroke();
      ctx.setLineDash([]);
      lines.forEach(function (L) {
        ctx.beginPath(); ctx.arc(hx, Y(L.v[hoverIdx]), 3, 0, Math.PI * 2);
        ctx.fillStyle = cv(L.color); ctx.fill();
        ctx.strokeStyle = cv('--card') || '#fff'; ctx.lineWidth = 1.5; ctx.stroke();
      });
      if (tipEl) {
        var rows = ['<div class="pf-tip-d">' + dates[hoverIdx] + '</div>'];
        lines.forEach(function (L) {
          var r = L.v[hoverIdx] - 100;
          var evTag = L.ev.some(function (e) { return e.i === hoverIdx; }) ? ' <b>再平衡</b>' : '';
          rows.push('<div><i style="background:' + cv(L.color) + '"></i>' +
                    L.label + '<em>' + fmt(r, 1) + '%</em>' + evTag + '</div>');
        });
        tipEl.innerHTML = rows.join('');
        tipEl.style.display = 'block';
        var tw = tipEl.offsetWidth || 150;
        var left = hx + 12;
        if (left + tw > w - 4) left = hx - tw - 12;
        tipEl.style.left = Math.max(4, left) + 'px';
        tipEl.style.top = Math.max(4, padT + 4) + 'px';
      }
    } else if (tipEl) {
      tipEl.style.display = 'none';
    }
    return geom;
  }

  var gMain = null, gFs = null;
  function redraw() {
    var ai = activeIdx();
    gMain = draw(main, tip, ai);
    if (fs && !fs.hidden) gFs = draw(fsCanvas, fsTip, ai);
  }
  function localXY(e, canvas) {
    var r = canvas.getBoundingClientRect();
    return { x: e.clientX - r.left, y: e.clientY - r.top, r: r };
  }
  function idxFromPx(px, geom) {
    return Math.round(view.a + (px - geom.padL) / geom.pw * (view.b - view.a));
  }
  // 命中检测：在放大视窗内找屏幕距离最近的再平衡圆点
  function hitEvent(px, py, canvas, geom) {
    if (!geom) return null;
    var best = null, bestD = 18 * 18;
    lines.forEach(function (L) {
      L.ev.forEach(function (e) {
        if (e.i < view.a || e.i > view.b) return;
        var hx = geom.padL + geom.pw * (e.i - view.a) / (view.b - view.a);
        var i0 = Math.max(0, Math.floor(view.a)), i1 = Math.min(n - 1, Math.ceil(view.b));
        var lo = Infinity, hi = -Infinity;
        for (var i = i0; i <= i1; i++) { var v = L.v[i]; if (v < lo) lo = v; if (v > hi) hi = v; }
        var step = niceStep(hi - lo, 5);
        var yMin = Math.floor(lo / step) * step, yMax = Math.ceil(hi / step) * step;
        if (yMax - yMin < step) yMax = yMin + step;
        var hy = geom.padT + geom.ph * (1 - (L.v[e.i] - yMin) / (yMax - yMin));
        var dd = (px - hx) * (px - hx) + (py - hy) * (py - hy);
        if (dd < bestD) { bestD = dd; best = { line: L, ev: e, x: hx, y: hy }; }
      });
    });
    return best;
  }
  function showSnap(hit, snapEl, canvas) {
    if (!snapEl || !hit) return;
    var e = hit.ev, L = hit.line;
    var html = ['<div class="pf-snap-h">' + e.d + ' · ' + L.label + ' 触发</div>',
                '<div class="pf-snap-sub">触发偏离 ' + fmt(e.dev, 2) + e.unit +
                ' · 组合收益 ' + fmt(L.v[e.i] - 100, 1) + '%</div>',
                '<div class="pf-snap-hd"><span>基金</span><span>当时占比</span><span>累计收益</span></div>'];
    legs.forEach(function (lg, k) {
      var s = e.s[k] || [0, 0];
      html.push('<div class="pf-snap-row"><span>' + lg.name + '</span>' +
                '<span>' + s[0].toFixed(1) + '%</span>' +
                '<span style="color:' + (s[1] >= 0 ? 'var(--over)' : 'var(--under)') + '">' +
                fmt(s[1], 1) + '%</span></div>');
    });
    html.push('<div class="pf-snap-x">点击空白处收起</div>');
    snapEl.innerHTML = html.join('');
    snapEl.hidden = false;
    var r = canvas.getBoundingClientRect();
    var left = r.left + hit.x + 14, top = r.top + hit.y - 20;
    if (left + 230 > window.innerWidth) left = r.left + hit.x - 238;
    if (top + 200 > window.innerHeight) top = window.innerHeight - 210;
    snapEl.style.left = Math.max(6, left) + 'px';
    snapEl.style.top = Math.max(6, top) + 'px';
  }
  function hideSnaps() {
    if (snap) snap.hidden = true;
    if (fsSnap) fsSnap.hidden = true;
    selected = null;
  }

  function bind(canvas, getGeom, isFs) {
    var snapEl = isFs ? fsSnap : snap;
    var touch = null;
    canvas.addEventListener('mousemove', function (e) {
      if (touch) return;
      hover = idxFromPx(localXY(e, canvas).x, getGeom());
      redraw();
    });
    canvas.addEventListener('mouseleave', function () { hover = -1; redraw(); });
    canvas.addEventListener('click', function (e) {
      if (touch && touch.moved) return;
      var p = localXY(e, canvas);
      var g = getGeom();
      var idx = idxFromPx(p.x, g);
      pinnedIdx = Math.max(0, Math.min(n - 1, idx));  // 点击即锁定该日期读数（主图/全屏一致）
      // 点击位置必须决定读数：清掉残留悬停，否则 activeIdx 会用旧 hover 盖过本次点击。
      // 触屏 tap 无 mousemove 时尤其关键；鼠标继续移动会由 mousemove 正常接管。
      hover = -1;
      var hit = hitEvent(p.x, p.y, canvas, g);
      if (hit) { selected = { line: hit.line, ev: hit.ev }; showSnap(hit, snapEl, canvas); }
      else { hideSnaps(); }  // 点空白：保留日期+四档收益读数，仅收起基金占比面板
      if (!isFs && fs && !hit) {  // 主图点空白开全屏；点圆点只做读数，避免面板错位
        fs.hidden = false; document.body.style.overflow = 'hidden';
      }
      redraw();
    });
    canvas.addEventListener('dblclick', function (e) {
      e.preventDefault(); resetView(); redraw();
    });
    canvas.addEventListener('wheel', function (e) {
      e.preventDefault();
      var p = localXY(e, canvas), g = getGeom();
      var frac = g ? Math.max(0, Math.min(1, (p.x - g.padL) / g.pw)) : 0.5;
      zoomAt(frac, e.deltaY > 0 ? 1.18 : 1 / 1.18);
    }, { passive: false });
    canvas.addEventListener('touchstart', function (e) {
      if (e.touches.length === 1) {
        touch = { mode: 'pan', x: e.touches[0].clientX, moved: false };
      } else if (e.touches.length === 2) {
        var a = e.touches[0], b = e.touches[1];
        touch = { mode: 'pinch', dist: Math.hypot(a.clientX - b.clientX, a.clientY - b.clientY),
                  mid: (a.clientX + b.clientX) / 2, moved: true };
      }
    }, { passive: true });
    canvas.addEventListener('touchmove', function (e) {
      if (!touch) return;
      e.preventDefault();
      var g = getGeom(); if (!g) return;
      if (touch.mode === 'pinch' && e.touches.length === 2) {
        var a = e.touches[0], b = e.touches[1];
        var dist = Math.hypot(a.clientX - b.clientX, a.clientY - b.clientY);
        var mid = (a.clientX + b.clientX) / 2;
        var r = canvas.getBoundingClientRect();
        var frac = Math.max(0, Math.min(1, (mid - r.left - g.padL) / g.pw));
        if (touch.dist > 0) zoomAt(frac, touch.dist / dist);
        touch.dist = dist; touch.mid = mid;
      } else if (touch.mode === 'pan' && e.touches.length === 1) {
        var dx = e.touches[0].clientX - touch.x;
        if (Math.abs(dx) > 3) touch.moved = true;
        panBy(-dx / g.pw * (view.b - view.a));
        touch.x = e.touches[0].clientX;
      }
    }, { passive: false });
    canvas.addEventListener('touchend', function (e) {
      if (e.touches.length === 0) { setTimeout(function () { touch = null; }, 60); }
      else if (e.touches.length === 1 && touch && touch.mode === 'pinch') {
        touch = { mode: 'pan', x: e.touches[0].clientX, moved: true };
      }
    }, { passive: true });
  }
  bind(main, function () { return gMain; }, false);

  if (fs && fsCanvas) {
    main.style.cursor = 'crosshair';
    fsCanvas.style.cursor = 'crosshair';
    var close = function () { fs.hidden = true; document.body.style.overflow = ''; hideSnaps(); };
    document.getElementById('pfFsClose').addEventListener('click', close);
    document.getElementById('pfFsReset').addEventListener('click', function () { resetView(); });
    fs.addEventListener('click', function (e) { if (e.target === fs) close(); });
    document.addEventListener('keydown', function (e) {
      if (e.key === 'Escape' && !fs.hidden) close();
    });
    bind(fsCanvas, function () { return gFs; }, true);
  }

  window.addEventListener('resize', redraw);
  if (window.MutationObserver) {
    new MutationObserver(redraw).observe(document.documentElement,
      { attributes: true, attributeFilter: ['data-theme'] });
  }
  redraw();
  window.addEventListener('load', redraw);
})();
"""


def _pct(x):
    """百分比显示：整数省略小数，12.5 如实显示 12.5（不四舍五入成 12）。"""
    return "{:g}".format(round(x, 2))


def _cmp_row(label, color, ret, ann, mdd, sharpe, nev):
    """策略对比单行：色标 + 名称 + 累计收益 + 年化收益 + 最大回撤 + 夏普 + 触发次数。"""
    tone = "var(--over)" if ret >= 0 else "var(--under)"
    return ('<div class="pf-cmp-row">'
            '<span class="pf-swatch" style="background:{}"></span>'
            '<span class="pf-cmp-name">{}</span>'
            '<span class="pf-cmp-ret" style="color:{}">{}{:.1f}%</span>'
            '<span class="pf-cmp-ann">年化 {}{:.1f}%</span>'
            '<span class="pf-cmp-mdd">回撤 {:.1f}%</span>'
            '<span class="pf-cmp-sh">夏普 {:.3f}</span>'
            '<span class="pf-cmp-ev">{} 次</span>'
            '</div>').format(color, label, tone, "+" if ret >= 0 else "", ret,
                             "+" if ann >= 0 else "", ann, mdd, sharpe, nev)


def render_block(series):
    """生成完整 HTML 板块（自包含 CSS，变量驱动主题）。"""
    if not series:
        return ""
    chart_html = (
        '<div class="pf-chart" id="pfChart">'
        '<canvas id="pfCanvas" role="img" '
        'aria-label="永久组合净值走势：滚轮或双指缩放，点击圆点查看当时持仓"></canvas>'
        '<div class="pf-tip" id="pfTip"></div>'
        '</div>'
        '<div class="pf-hint">滚轮/双指缩放 · 拖动平移 · 双击复位 · 点击曲线锁定当日四档收益 · 点圆点看当时持仓 · 点空白放大</div>'
        '<div class="pf-fs" id="pfFs" hidden>'
        '<div class="pf-fs-bar"><span>永久组合走势 · 全屏</span>'
        '<button type="button" id="pfFsReset">复位</button>'
        '<button type="button" id="pfFsClose">关闭 ✕</button></div>'
        '<div class="pf-fs-body">'
        '<canvas id="pfFsCanvas"></canvas><div class="pf-tip" id="pfFsTip"></div>'
        '</div></div>'
        '<div class="pf-snap" id="pfSnap" hidden></div>'
        '<div class="pf-snap" id="pfFsSnap" hidden></div>'
        '<script type="application/json" id="pfData">' + _chart_payload(series) + '</script>'
        '<script>' + CHART_JS + '</script>'
    )
    tone_ret = "var(--over)" if series["total_ret"] >= 0 else "var(--under)"
    sign = "+" if series["total_ret"] >= 0 else ""
    legs_html = "".join(
        '<span class="pf-leg"><b>{}</b> {}% <i>{}</i></span>'.format(
            l["role"], _pct(l["weight"] * 100), l["code"]) for l in LEGS)
    # 覆盖全部四档：与对比卡「0/3/3/4 次」、曲线圆点总数严格同源。
    ev = series.get("all_events", [])
    ev_html = "".join(
        '<div class="pf-ev"><span>{}</span> [{}] {} 权重 {:.1f}% / 目标 {}%，'
        '触发偏离 {:.2f}{}</div>'.format(
            e["date"], e["band_label"], e["leg"], e["weight"], _pct(e["target"]), e["dev"],
            "%" if e.get("mode") == "rel" else "pp") for e in ev)
    ev_html = ('<div class="pf-ev-title">全部再平衡触发记录 · 共 {} 次'
               '（含原生 / 10% / 8% 三档，买入持有 0 次）</div>').format(len(ev)) + (
        ev_html or '<div class="pf-ev">回测区间内未触发再平衡</div>')

    # 四方案对比：买入持有 + 三档再平衡，色标与曲线颜色一一对应
    cmp_html = _cmp_row("买入持有", "var(--faint2)", series["bh_ret"],
                        series["bh_ann"], series["bh_mdd"], series["bh_sharpe"], 0)
    for cfg in series["bands"]:
        r = series["runs"][cfg["key"]]
        cmp_html += _cmp_row(cfg["label"], cfg["color"], r["ret"], r["ann"],
                             r["mdd"], r["sharpe"], len(r["events"]))

    return (
        '<section class="perm-panel">'
        '<div class="pf-head">永久组合走势 <span>境内基金复刻 · 四种方案对照</span></div>'
        '<div class="pf-stats">'
        '<div><span>累计收益·原生±40%</span><b style="color:{tone}">{sign}{ret:.1f}%</b></div>'
        '<div><span>年化收益</span><b>{asign}{ann:.1f}%</b></div>'
        '<div><span>最大回撤</span><b style="color:var(--under)">{mdd:.1f}%</b></div>'
        '<div><span>夏普率</span><b>{sharpe:.3f}</b></div>'
        '<div><span>四档触发合计</span><b>{nev} 次</b></div>'
        '</div>'
        '{chart}'
        '<div class="pf-cmp-list">{cmp}</div>'
        '<div class="pf-legs">{legs}</div>'
        '<div class="pf-rule">'
        '<b>再平衡规则与两种偏离口径</b>'
        '<div><b>原生 ±40%</b>（蓝）：布朗《Fail-Safe Investing》(1999) 原生规则——'
        '四类各 25%，任一跌破 15% 或涨过 35% 时全组合重置。等权下 15/35 即相对目标 ±40%；'
        '本组合五腿非等权，故按各腿相对偏离 max|实际/目标−1| > 40% 判定，算法保持原生原样。</div>'
        '<div><b>10% / 8% 偏离</b>（橙/红）：用户自设阈值，偏离率口径与「组合列表」完全一致：'
        'Σ|目标权重 − 实际权重| / 2，单位 pp（单边换手比例）。'
        '方案名沿用习惯写法 10% / 8%，其偏离率数值单位为 pp，与组合列表一致。'
        '原生档用的是相对偏离 max|实际/目标−1|，单位为 %，两种口径对应不同策略定义，'
        '各自独立判定、并列展示，不互相替代。</div>'
        '<div>四方案均为按日检查、触发即全组合重置回目标权重；带内不动。'
        '曲线上圆点标记各档再平衡触发日（原生档另加竖虚线）；滚轮/双指可缩放、拖动平移、双击复位，'
        '点击曲线任意位置锁定该日日期与四档收益率（含全屏放大后），'
        '点击圆点再查看该时点各基金占比与自起点累计收益，点击空白全屏放大。</div>'
        '<div class="pf-evlist">{ev}</div>'
        '</div>'
        '<div class="pf-note">起点 {start}（{nlegs} 只标的共同净值首日）· 本板块数据截至 {end} · '
        '归一化为100 · 权重为目标比例，非原生等权 25×4 · 未计交易成本与税费<br>'
        '本板块须 {nlegs} 只标的同时有净值才计入，故基准日可能晚于上方「组合数据截至」；'
        '两者取不同净值源，日期不同属正常，不是数据缺失或错误。<br>'
        '夏普率按日收益年化：算术年化收益减无风险利率 {rf:.0f}%，除以日收益标准差×√252；'
        '年化收益列为几何年化，两者口径不同</div>'
        '</section>'
    ).format(tone=tone_ret, sign=sign, ret=series["total_ret"],
             asign="+" if series["ann"] >= 0 else "", ann=series["ann"],
             mdd=series["mdd"], sharpe=series["sharpe"], chart=chart_html, cmp=cmp_html,
             legs=legs_html, start=series["start"], end=series["end"],
             nev=len(ev), ev=ev_html,
             nlegs=series["n_legs"], rf=series["rf"] * 100.0)


CSS = """
<style>
.perm-panel{background:var(--card);border:1px solid var(--line);border-radius:16px;
padding:16px 20px;margin-bottom:18px;box-shadow:var(--shadow)}
.pf-head{font-size:13.5px;font-weight:600;margin-bottom:12px;color:var(--ink)}
.pf-head span{font-weight:400;color:var(--muted);font-size:11.5px;margin-left:6px}
.pf-stats{display:flex;gap:24px;flex-wrap:wrap;margin-bottom:8px}
.pf-stats>div{display:flex;flex-direction:column;gap:2px}
.pf-stats span{font-size:11px;color:var(--muted)}
.pf-stats b{font-size:16px;font-weight:600;font-variant-numeric:tabular-nums}
.pf-chart{margin:6px 0 2px;position:relative}
.pf-chart canvas{display:block;width:100%;height:230px;touch-action:none}
.pf-hint{color:var(--faint2);font-size:10px;margin:2px 0 4px}
.pf-fs{position:fixed;inset:0;z-index:9999;background:var(--bg);
display:flex;flex-direction:column;padding:14px 18px 18px}
.pf-fs[hidden]{display:none}
.pf-fs-bar{display:flex;align-items:center;justify-content:space-between;
font-size:13px;font-weight:600;color:var(--ink);padding-bottom:10px}
.pf-fs-bar>span{margin-right:auto}
.pf-fs-bar button{background:var(--track);color:var(--strong);
border:1px solid var(--line);border-radius:8px;padding:5px 12px;
font-size:12px;cursor:pointer;margin-left:8px}
.pf-fs-body{flex:1;position:relative;min-height:0}
.pf-fs-body canvas{display:block;width:100%;height:100%}
.pf-snap{position:fixed;z-index:10000;width:230px;background:var(--card);
border:1px solid var(--line);border-radius:10px;padding:10px 12px;
box-shadow:var(--shadow);font-size:11px;color:var(--strong);
font-variant-numeric:tabular-nums;line-height:1.5}
.pf-snap[hidden]{display:none}
.pf-snap-h{font-size:12px;font-weight:600;color:var(--ink);margin-bottom:2px}
.pf-snap-sub{color:var(--muted);font-size:10.5px;margin-bottom:7px}
.pf-snap-hd,.pf-snap-row{display:flex;justify-content:space-between;gap:6px}
.pf-snap-hd{color:var(--faint2);font-size:10px;border-bottom:1px solid var(--line);padding-bottom:4px;margin-bottom:3px}
.pf-snap-hd span:nth-child(2),.pf-snap-row span:nth-child(2){width:58px;text-align:right}
.pf-snap-hd span:nth-child(3),.pf-snap-row span:nth-child(3){width:58px;text-align:right;font-weight:600}
.pf-snap-row>span:first-child{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.pf-snap-x{color:var(--faint2);font-size:9.5px;margin-top:6px;text-align:center}
.pf-legs{display:flex;gap:6px;flex-wrap:wrap;margin-top:10px}
.pf-leg{background:var(--track);border-radius:6px;padding:3px 9px;font-size:11px;color:var(--strong)}
.pf-leg b{color:var(--ink);font-weight:500;margin-right:3px}
.pf-leg i{color:var(--faint2);font-style:normal;font-size:10px;margin-left:3px}
.pf-note{color:var(--faint2);font-size:10.5px;margin-top:10px;font-variant-numeric:tabular-nums;line-height:1.6}
.pf-cmp-list{margin-top:10px;border:1px solid var(--line);border-radius:10px;overflow:hidden}
.pf-cmp-row{display:flex;align-items:center;gap:8px;padding:7px 11px;font-size:11px;
color:var(--strong);font-variant-numeric:tabular-nums;border-bottom:1px solid var(--line)}
.pf-cmp-row:last-child{border-bottom:0}
.pf-swatch{width:14px;height:3px;border-radius:2px;flex:none}
.pf-cmp-name{flex:1;min-width:0;color:var(--ink)}
.pf-cmp-ret{width:62px;text-align:right;font-weight:600}
.pf-cmp-ann{width:64px;text-align:right;color:var(--muted)}
.pf-cmp-mdd{width:72px;text-align:right;color:var(--muted)}
.pf-cmp-sh{width:62px;text-align:right}
.pf-cmp-ev{width:44px;text-align:right;color:var(--muted)}
.pf-rule{background:var(--track);border-radius:10px;padding:11px 13px;margin-top:12px;
font-size:11px;color:var(--strong);line-height:1.65}
.pf-rule>b{display:block;color:var(--ink);font-size:11.5px;font-weight:600;margin-bottom:5px}
.pf-rule>div+div{margin-top:5px}
.pf-evlist{margin-top:8px;padding-top:7px;border-top:1px solid var(--line)}
.pf-ev-title{font-size:11px;font-weight:600;color:var(--strong);margin-bottom:4px}
.pf-ev{color:var(--muted);font-size:10.5px;font-variant-numeric:tabular-nums;line-height:1.7}
.pf-ev span{color:var(--ink);font-weight:500;margin-right:5px}
@media(max-width:480px){.perm-panel{padding:14px}.pf-stats{gap:12px}.pf-stats b{font-size:14px}
.pf-chart canvas{height:200px}.pf-fs{padding:10px 10px 14px}
.pf-rule{padding:10px}.pf-cmp-row{gap:4px;font-size:9.5px;padding:6px 7px}
.pf-cmp-ret{width:52px}.pf-cmp-ann{width:56px}.pf-cmp-mdd{width:62px}.pf-cmp-sh{width:54px}.pf-cmp-ev{width:32px}}
</style>
"""

if __name__ == "__main__":
    s = compute()
    if not s:
        print("抓取失败")
    else:
        print("起点 {} 末点 {} 交易日 {} 累计 {:.2f}% 年化 {:.2f}% 回撤 {:.2f}%".format(
            s["start"], s["end"], s["points"], s["total_ret"], s["ann"], s["mdd"]))
