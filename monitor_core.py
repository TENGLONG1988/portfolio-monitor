#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
大龙的基金组合监控 —— 本地自维护版（不依赖飞书）

设计（第一性原理）：
- 真值源拆成两份：
    * config.local.json  → 组合定义（基金清单 / 目标比例 / 阈值），私有、人工维护
    * local_store.json   → 运行态（每个组合的最近净值日、最新实际比例、历史偏离率），纯派生
- 冷启动：三份 xlsx 快照（人工导出）里的「最新比例(%)」是上一期实际比例，按基金代码
  匹配即可拿到锚点实际比例；锚定日取 state_*.json 的 last_nav_date（2026-10-29）。
  自此之后本地自循环，不再碰飞书。
- 每日一步法：share_i = 实际比例_i / NAV(锚定日)_i；新比例_i = share_i × NAV(最新日)_i，
  归一化。偏离率 = Σ|目标 − 实际| / 2（单边换手比例）。恒定份额假设，无申赎时成立。
- 只计算、只写本地与在线报告，不连接券商、不申赎、不下单、不发飞书。

用法：
    python3 fund_monitor/local_monitor.py
无参数，完全由 config.local.json 驱动。建议挂到每日定时任务。
"""
import json
import os
import re
import time
import urllib.request
import zipfile
import xml.etree.ElementTree as ET

# ============ 路径 ============
BASE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(BASE)
CONFIG_PATH = os.path.join(BASE, "config.local.json")
STORE_PATH = os.path.join(BASE, "local_store.json")
NAV_CACHE = os.path.join(BASE, "nav_cache.json")
REPORT_DIR = os.path.join(BASE, "report")
REPORT_HTML = os.path.join(REPORT_DIR, "index.html")

XLSX = {
    "三生石": os.path.join(ROOT, "三生石.xlsx"),
    "永久组合(美)": os.path.join(ROOT, "永久组合(美).xlsx"),
    "永久组合50": os.path.join(ROOT, "永久组合50.xlsx"),
}

NAV_API = "http://api.fund.eastmoney.com/f10/lsjz?fundCode={code}&pageIndex=1&pageSize=20"
NAV_HEADERS = {"Referer": "http://fundf10.eastmoney.com/"}

NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"


# ============ 工具 ============
def _log(msg):
    print("[{}] {}".format(time.strftime("%Y-%m-%d %H:%M:%S"), msg))


def _col(ref):
    m = re.match(r"([A-Z]+)(\d+)", ref or "")
    return m.group(1) if m else ""


def _read_xlsx(path):
    """极简 xlsx 解析（无第三方依赖），返回 {子表名: [行字典]}。"""
    out = {}
    try:
        with zipfile.ZipFile(path) as z:
            shared = []
            if "xl/sharedStrings.xml" in z.namelist():
                r = ET.fromstring(z.read("xl/sharedStrings.xml"))
                for si in r.findall(NS + "si"):
                    shared.append("".join(t.text or "" for t in si.iter(NS + "t")))
            wb = ET.fromstring(z.read("xl/workbook.xml"))
            sheets_meta = [
                (s.get("name"), s.get("{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"))
                for s in wb.iter(NS + "sheet")
            ]
            rels = ET.fromstring(z.read("xl/_rels/workbook.xml.rels"))
            relmap = {r.get("Id"): r.get("Target") for r in rels}
            for name, rid in sheets_meta:
                tgt = relmap.get(rid, "")
                p = tgt if tgt.startswith("xl/") else "xl/" + tgt
                if not p.endswith(".xml"):
                    continue
                try:
                    root = ET.fromstring(z.read(p))
                except Exception:
                    continue
                rows = []
                for row in root.iter(NS + "row"):
                    cells = {}
                    for c in row.findall(NS + "c"):
                        ref = c.get("r")
                        t = c.get("t")
                        v = c.find(NS + "v")
                        val = v.text if v is not None else ""
                        if t == "s" and val:
                            val = shared[int(val)]
                        cells[_col(ref)] = val
                    rows.append(cells)
                out[name] = rows
    except Exception as e:
        _log("  xlsx 读取失败 {}: {}".format(path, e))
    return out


def _load_cache():
    if os.path.exists(NAV_CACHE):
        try:
            return json.load(open(NAV_CACHE, "r", encoding="utf-8"))
        except Exception:
            return {}
    return {}


def _save_cache(cache):
    try:
        json.dump(cache, open(NAV_CACHE, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    except Exception:
        pass


_NAV_RETRY = 1           # 瞬时失败重试次数（共 2 次尝试）
_NAV_RETRY_PAUSE = 0.2   # 有界退避，不改变失败后由上层标「滞后」的 fail-closed 行为


def _fetch_nav(code, cache):
    """返回 {date: nav}，优先缓存；瞬时失败有界重试，仍失败返回空由上层标滞后。

    失败判据统一：网络异常与「HTTP 200 但无净值行」都算失败尝试。
    cache 是单次请求内的局部去重表，因此不跨请求固化失败。
    """
    if code in cache and cache[code]:
        return cache[code]
    for attempt in range(_NAV_RETRY + 1):
        try:
            req = urllib.request.Request(NAV_API.format(code=code), headers=NAV_HEADERS)
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            navs = {it["FSRQ"]: float(it["DWJZ"])
                    for it in data.get("Data", {}).get("LSJZList", [])}
            if navs:
                cache[code] = navs
                return navs
        except Exception as e:
            if attempt == _NAV_RETRY:
                _log("  净值抓取失败 {}: {}".format(code, e))
        if attempt < _NAV_RETRY:
            time.sleep(_NAV_RETRY_PAUSE)
    return {}


# ============ 冷启动 ============
def _bootstrap():
    """从 xlsx 快照按代码匹配实际比例，锚定日取 state_*.json。"""
    _log("本地 store 缺失，从 xlsx 快照冷启动")
    cfg = json.load(open(CONFIG_PATH, "r", encoding="utf-8"))
    store = {"anchored": True, "updated_at": "", "combos": {}}
    for combo, c in cfg["combos"].items():
        codes = [f[0] for f in c["funds"]]
        actual = {}
        hist = []
        xpath = XLSX.get(combo, "")
        if os.path.exists(xpath):
            sh = _read_xlsx(xpath)
            main = sh.get("基金组合监控", [])
            rowmap = {}
            for r in main[1:]:
                for k, v in r.items():
                    if v in codes:
                        rowmap[v] = r
            for code in codes:
                fv = rowmap.get(code, {}).get("F", "")
                try:
                    actual[code] = float(fv)
                except Exception:
                    actual[code] = 0.0
            for r in sh.get("历史偏离率", [])[1:]:
                d = (r.get("A") or "").strip()
                bv = (r.get("B") or "").strip()
                if re.match(r"^\d{4}-\d{2}-\d{2}$", d):
                    try:
                        hist.append({"date": d, "rate": float(bv)})
                    except Exception:
                        pass
        # 无 xlsx（如纯截图导入的组合）时，回退到 config 的 seed 锚点
        if not actual and c.get("seed"):
            sd = c["seed"]
            anchor = sd.get("anchor_date", "2026-10-29")
            actual = {k: float(v) for k, v in sd.get("actual", {}).items() if k in codes}
        # 锚定日：state 文件的 last_nav_date，缺省 2026-10-29
        anchor = "2026-10-29"
        state_path = os.path.join(BASE, "state_%s.json" % combo)
        if os.path.exists(state_path):
            try:
                anchor = json.load(open(state_path, "r", encoding="utf-8")).get("last_nav_date", anchor)
            except Exception:
                pass
        store["combos"][combo] = {"last_nav_date": anchor, "actual": actual, "history": hist}
        _log("  冷启动 {}: 锚定日={}, 实际比例 {} 只, 历史 {} 条".format(combo, anchor, len(actual), len(hist)))
    return store


# ============ 份额迁移（旧交集口径 → 逐基金最新净值口径）============
def _migrate_to_shares(store, cache):
    """旧 store / 冷启动 seed → 逐基金恒定份额。

    关键（混合时点口径）：seed.actual 记录的是建组截图比例，而截图本身是混合时点——
    QDII 用 T-1 净值、A股用 T 净值。因此反推份额必须用每只基金在截图日各自对应的
    净值日（seed_nav_dates），而不是统一的组合级 anchor_date。否则 A股基金会用错
    T-1 净值反推，份额偏离，滚动后与截图对不上。

    share_i = actual_i / NAV_i(该基金建组日)。缺省无 seed_nav_dates 时回退到
    anchor_date（兼容旧 xlsx / 环球精选等单日 seed）。缺净值则 fail-closed。
    """
    for combo, st in store["combos"].items():
        if st.get("funds_state"):
            continue  # 已是新结构
        anchor = st.get("last_nav_date", "")
        actual = st.get("actual", {})
        seed_nav_dates = st.get("seed_nav_dates", {})  # 每只基金各自的建组净值日
        fs = {}
        for code in actual:
            navs = _fetch_nav(code, cache)
            d = seed_nav_dates.get(code, anchor)  # 混合时点优先，缺省回退 anchor
            if d not in navs:
                return False, "迁移失败 {}: {} 在 {} 无净值".format(combo, code, d)
            nav = navs[d]
            fs[code] = {"date": d, "nav": nav, "share": actual[code] / nav}
        st["funds_state"] = fs
    return True, ""


# ============ 计算 ============
def _compute(combo, c, st, cache):
    """逐基金最新净值口径：
    - 份额恒定：share_i 固定（无申赎），存于 funds_state。
    - 每只基金用它自己的最新净值估值：value_i = share_i × NAV_i(最新日_i)。
    - 实际比例_i = value_i / Σvalue；偏离率 = Σ|目标 − 实际| / 2。
    - QDII 晚一天属正常：最新日停在 T-1，A 股为 T，各自贡献最新估值，
      不再被"共同净值日交集"拖住。
    - 触发：任一基金出现晚于其上次所用净值日的新净值即更新。
    """
    funds = c["funds"]
    fs_prev = st.get("funds_state", {})
    if not fs_prev:
        return {"ok": False, "reason": "缺 funds_state（应先迁移）"}

    all_navs = {}
    for code, name, target in funds:
        navs = _fetch_nav(code, cache)
        if navs:
            all_navs[code] = navs
    if not all_navs:
        return {"ok": False, "reason": "无净值"}

    latest_i = {code: max(navs) for code, navs in all_navs.items()}

    # 守卫：任一基金净值日回退（数据源异常）则 fail-closed 跳过该组合
    regs = [code for code, d in latest_i.items() if d < fs_prev.get(code, {}).get("date", d)]
    if regs:
        return {"ok": False, "reason": "净值日回退: " + ",".join(regs)}

    # 触发：任一基金最新日 > 其上次所用日
    has_update = any(
        latest_i.get(code, fs_prev[code]["date"]) > fs_prev[code]["date"]
        for code in fs_prev
    )
    if not has_update:
        return {"ok": True, "no_update": True, "date": st.get("last_nav_date", "")}

    # 各基金用各自最新净值估值；抓不到的沿用上次 state（不静默用 0）
    values = {}
    fs_new = {}
    for code, name, target in funds:
        prev = fs_prev[code]
        if code in all_navs:
            d = latest_i[code]
            nav = all_navs[code][d]
        else:
            d, nav = prev["date"], prev["nav"]
        values[code] = prev["share"] * nav
        fs_new[code] = {"date": d, "nav": nav, "share": prev["share"]}

    total = sum(values.values())
    if total <= 0:
        return {"ok": False, "reason": "总估值<=0"}
    new_actual = {code: values[code] / total * 100.0 for code in values}
    dev = sum(abs(target - new_actual.get(code, 0.0)) for code, name, target in funds) / 2.0
    latest_overall = max(s["date"] for s in fs_new.values())
    return {"ok": True, "date": latest_overall, "new_actual": new_actual,
            "dev": dev, "funds_state": fs_new,
            "fund_dates": {code: fs_new[code]["date"] for code in fs_new}}


# ============ HTML 报告 ============
def _sparkline(hist, w=300, h=44):
    pts = [h["rate"] for h in hist[-30:]]
    if len(pts) < 2:
        return ""
    lo, hi = min(pts), max(pts)
    rng = (hi - lo) or 1.0
    step = w / (len(pts) - 1)
    coords = []
    for i, v in enumerate(pts):
        x = i * step
        # 顶部 0~14 专供「最新 X pp」读数，曲线只画在 16~h-3：
        # 物理隔离，避免右上读数被折线穿过（不依赖 SVG 描边兼容性）。
        y = 16 + (1.0 - (v - lo) / rng) * (h - 19)
        coords.append("{:.1f},{:.1f}".format(x, y))
    poly = " ".join(coords)
    last = pts[-1]
    return (
        '<svg viewBox="0 0 {w} {h}" width="100%" height="{h}" preserveAspectRatio="none">'
        '<polyline fill="none" stroke="#d97706" stroke-width="2" points="{poly}"/>'
        '<text x="{w}" y="11" fill="#9ca3af" font-size="10" text-anchor="end">最新 {last:.2f}pp</text>'
        "</svg>"
    ).format(w=w, h=h, poly=poly, last=last)


def _gen_html(results, store, threshold):
    os.makedirs(REPORT_DIR, exist_ok=True)
    report_date = max((r.get("date", "") or "" for r in results), default="")

    # ---- 汇总每个组合的展示数据（数据派生逻辑保持不变）----
    items = []
    for r in results:
        combo = r["combo"]
        c = r["cfg"]
        st = store["combos"].get(combo, {})
        latest = r.get("date", st.get("last_nav_date", ""))
        dev = r.get("dev")
        new_actual = r.get("new_actual", st.get("actual", {}))
        if dev is None:
            dev = _recompute_dev(c, st.get("actual", {}))
        status = "预警" if dev > threshold else "正常"

        # 净值日/净值始终从 funds_state 派生（单一事实源），"无更新"重跑不会变空白
        fund_dates = {code: fs.get("date", "") for code, fs in st.get("funds_state", {}).items()}
        fund_navs = {code: fs.get("nav") for code, fs in st.get("funds_state", {}).items()}
        combo_latest = st.get("last_nav_date", r.get("date", ""))

        funds = []
        for code, name, target in c["funds"]:
            act = new_actual.get(code, 0.0)
            diff = act - target
            direction = "超配" if diff > 0 else ("低配" if diff < 0 else "持平")
            tone = "over" if diff > 0 else ("under" if diff < 0 else "flat")
            fdate = fund_dates.get(code, "")
            nav = fund_navs.get(code)
            nav_txt = "净值 <b>{:.4f}</b>".format(nav) if isinstance(nav, (int, float)) else "净值 —"
            lag = ""
            if fdate and combo_latest and fdate < combo_latest:
                lag = '<span class="lag" title="QDII 净值晚一个交易日">滞后</span>'
            funds.append({
                "code": code, "name": name, "target": target, "act": act, "diff": diff,
                "direction": direction, "tone": tone, "fdate": fdate,
                "nav_txt": nav_txt, "lag": lag,
            })
        # 基金按方向分组：超配(正)在前、低配(负)在后、持平垫底；组内按|偏离|降序。
        # 只改展示顺序，偏离/比例的计算口径不变。
        funds.sort(key=lambda f: (0 if f["diff"] > 0 else (1 if f["diff"] < 0 else 2),
                                  -abs(f["diff"])))
        max_fund_dev = max((abs(f["diff"]) for f in funds), default=0.0)
        hist = st.get("history", [])
        # 初始监控日由事实源单独提供（原始存档首点）；走势可含回测补齐点，
        # 补齐窗口起点不是建组日，绝不能用 hist[0] 反推初始监控日。
        init_date = st.get("init_date") or (hist[0].get("date", "") if hist else "")
        items.append({
            "combo": combo, "latest": latest, "dev": dev, "status": status,
            "funds": funds, "max_fund_dev": max_fund_dev, "hist": hist,
            "init_date": init_date, "backfilled": bool(st.get("backfilled")),
        })

    # 组合按偏离率降序：最需关注的排最前
    items.sort(key=lambda x: x["dev"], reverse=True)
    # ---- 组合列表：每行可展开该组合的基金明细（其他行保持可见）----
    rank_rows = []
    for i, x in enumerate(items, 1):
        pct = min(x["dev"] / threshold * 100, 100) if threshold else 0
        if x["status"] == "预警":
            bar = "bar-red"
            tag, tag_cls = "超标", "tag-red"
        elif x["dev"] >= threshold * 0.85:
            bar = "bar-warn"
            tag, tag_cls = "留意", "tag-warn"
        else:
            bar = "bar-ok"
            tag, tag_cls = "正常", "tag-ok"

        # 该组合的基金明细（仅展开时可见）
        fund_rows = []
        for f in x["funds"]:
            fund_rows.append(
                '<li class="fund">'
                '<div class="fhead"><span class="fname">{name}</span>'
                '<span class="fcode">{code}</span>{lag}</div>'
                '<div class="fbar"><span class="fbar-target" style="width:{t:.2f}%"></span>'
                '<span class="fbar-actual" style="width:{a:.2f}%"></span></div>'
                '<div class="fstats"><span>目标 <b>{t:.2f}%</b> · 实际 <b>{a:.2f}%</b></span>'
                '<span class="{tone}">{sign}{d:.2f}pp {dir}</span></div>'
                '<div class="fdate">{nav_txt} · {fdate}</div>'
                '</li>'.format(
                    name=f["name"], code=f["code"], lag=f["lag"], t=f["target"], a=f["act"],
                    tone=f["tone"], sign="+" if f["diff"] >= 0 else "", d=f["diff"],
                    dir=f["direction"], fdate=f["fdate"], nav_txt=f["nav_txt"],
                )
            )
        spark = _sparkline(x["hist"])
        init_txt = ("初始监控 {init} · ".format(init=x["init_date"])) if x["init_date"] else ""
        # 回测补齐标注直接随 HTML 输出（不依赖 JS 后注入）：走势含估算点，非逐日实盘记录。
        est_tag = ('<span class="est-tag" title="该组合缺逐日历史；走势由恒定份额+历史净值回测，'
                   '末点为实时偏离率">走势含回测估算点</span>') if x["backfilled"] else ""
        rank_rows.append(
            '<div class="combo-item{alert_cls}" id="c{i}">'
            '<a class="rank-row" href="#c{i}" aria-controls="body{i}" aria-expanded="false"'
            ' aria-label="展开或收起 {combo} 基金明细">'
            '<span class="rank-no">{i}</span>'
            '<span class="rank-name">{combo}</span>'
            '<span class="rank-track"><i class="{bar}" style="width:{pct:.1f}%"></i></span>'
            '<span class="rank-val">{dev:.2f}<i>pp</i></span>'
            '<span class="tag {tag_cls}">{tag}</span>'
            '<span class="rank-go">›</span>'
            '</a>'
            '<div class="combo-body" id="body{i}">'
            '<div class="combo-meta">{init}数据截至 {date} · 最大单基金偏离 {md:.2f}pp{est}</div>'
            '{spark}'
            '<div class="thresh-line">调仓阈值 {thr:.1f}pp · 基金按超配→低配→持平分组，组内按偏离量降序</div>'
            '<ul class="funds">{rows}</ul>'
            '</div>'
            '</div>'.format(
                alert_cls=" is-alert" if x["status"] == "预警" else "",
                i=i, combo=x["combo"], bar=bar, pct=pct, dev=x["dev"],
                tag=tag, tag_cls=tag_cls, est=est_tag,
                init=init_txt, date=x["latest"], md=x["max_fund_dev"],
                spark=spark, thr=threshold, rows="".join(fund_rows),
            )
        )
    rank_html = (
        '<section class="rank">'
        '<div class="rank-h">组合列表 <span>按偏离率由高到低 · 满格即阈值 {thr:.0f}pp · 点组合展开基金明细</span></div>'
        '{rows}'
        '</section>'
    ).format(thr=threshold, rows="".join(rank_rows))

    css = """
:root{--bg:#f4f6f9;--card:#fff;--ink:#1a1d24;--muted:#8b93a1;--line:#eceef2;
--brand:#3b6fd4;--over:#d64545;--under:#2e9e6b;--flat:#9aa1ae;--accent:#c8892b;
--track:#eef0f4;--faint:#b6bdc9;--faint2:#aab0bb;--faint3:#b3b9c4;--faint4:#7d8696;
--strong:#5a6170;--target:#c9d3e8;--soft-blue:#6fa0e6;--soft-ok:#eaf6f0;
--soft-warn:#faf1e2;--soft-bad:#fbeaea;--alert-line:#f0c9c6;--lag-bg:#faf3e8;
--shadow:0 1px 3px rgba(20,30,50,.03)}
html[data-theme="dark"]{--bg:#14161a;--card:#1e2128;--ink:#e8eaf0;--muted:#9aa2b2;--line:#303440;
--brand:#6d9bf0;--over:#f0736f;--under:#4fc08d;--flat:#8b93a1;--accent:#e0ab5a;
--track:#2b2f39;--faint:#6f7889;--faint2:#7e8796;--faint3:#737b8b;--faint4:#aeb6c4;
--strong:#c9cfdb;--target:#3a465e;--soft-blue:#5a86c9;--soft-ok:#1d3a30;
--soft-warn:#3d3220;--soft-bad:#40272a;--alert-line:#663733;--lag-bg:#3d3220;
--shadow:0 1px 4px rgba(0,0,0,.25)}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);
font:14px/1.6 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;
-webkit-font-smoothing:antialiased}
.wrap{max-width:720px;margin:0 auto;padding:24px 16px 48px}
.page-head{margin-bottom:18px}
h1{font-size:21px;font-weight:600;letter-spacing:.3px;margin:0 0 5px}
.page-sub{color:var(--muted);font-size:12.5px;display:flex;flex-wrap:wrap;gap:6px 14px}
.page-sub .dot::before{content:"·";margin-right:14px;color:var(--faint)}
.page-sub span:first-child .dot::before{content:""}
.theme-btn{position:absolute;top:0;right:0;background:var(--card);color:var(--muted);
border:1px solid var(--line);border-radius:8px;padding:5px 11px;font-size:12px;cursor:pointer;
font-family:inherit;line-height:1.4}
.theme-btn:hover{color:var(--ink);border-color:var(--faint)}
.page-head{position:relative}
.rank{background:var(--card);border:1px solid var(--line);border-radius:16px;
padding:16px 20px;margin-bottom:18px;box-shadow:var(--shadow)}
.rank-h{font-size:13.5px;font-weight:600;margin-bottom:8px}
.rank-h span{font-weight:400;color:var(--muted);font-size:11.5px;margin-left:6px}
.rank-row{display:flex;align-items:center;gap:10px;padding:7px 0;border-bottom:1px solid var(--line);
color:inherit;text-decoration:none;cursor:pointer;border-radius:4px}
.rank-row:hover .rank-name{color:var(--brand)}
.rank-no{width:18px;color:var(--faint);font-size:12px;font-weight:600;font-variant-numeric:tabular-nums}
.rank-name{min-width:74px;flex-shrink:0;font-size:13px;font-weight:500;white-space:nowrap}
.rank-track{position:relative;flex:1;height:7px;border-radius:4px;background:var(--track);overflow:hidden}
.rank-track i{display:block;height:100%;border-radius:4px}
.rank-go{color:var(--faint);font-size:18px;line-height:1;width:10px;text-align:right;
transition:transform .18s ease}
.combo-item.open .rank-go{transform:rotate(90deg);color:var(--brand)}
.bar-ok{background:var(--soft-blue)}.bar-warn{background:var(--accent)}.bar-red{background:var(--over)}
.rank-val{width:62px;text-align:right;font-size:14px;font-weight:650;font-variant-numeric:tabular-nums}
.rank-val i{font-size:11px;font-style:normal;color:var(--muted);margin-left:1px}
.est-tag{color:var(--accent);background:var(--soft-warn);border-radius:4px;
padding:1px 6px;font-size:10px;margin-left:6px;white-space:nowrap;cursor:help}
.tag{width:40px;text-align:center;font-size:11px;padding:2px 0;border-radius:6px;flex-shrink:0}
.tag-ok{background:var(--soft-ok);color:var(--under)}
.tag-warn{background:var(--soft-warn);color:var(--accent)}
.tag-red{background:var(--soft-bad);color:var(--over)}
/* 组合行内折叠：基金明细嵌在行下方，默认收起 */
.combo-item{border-bottom:1px solid var(--line)}
.combo-item:last-child{border-bottom:none}
.combo-item.is-alert{background:var(--soft-bad);margin:0 -10px;padding:0 10px;border-radius:8px}
.combo-body{display:none;padding:2px 2px 16px}
.combo-item.open .combo-body{display:block}
.combo-meta{color:var(--muted);font-size:11.5px;margin:0 0 4px 28px}
.spark{margin:8px 0 2px 28px;height:40px}
.spark svg{display:block}
.thresh-line{color:var(--muted);font-size:11.5px;border-top:1px solid var(--line);
padding-top:10px;margin:6px 0 2px 28px}
.funds{list-style:none;margin:0;padding:0}
.fund{padding:13px 0;border-bottom:1px solid var(--line)}
.fund:last-child{border-bottom:none;padding-bottom:0}
.fhead{display:flex;align-items:baseline;gap:8px;flex-wrap:wrap}
.fname{font-size:13.5px;font-weight:500}
.fcode{color:var(--faint2);font-size:11px;font-variant-numeric:tabular-nums}
.lag{color:var(--accent);background:var(--lag-bg);border-radius:4px;padding:0 6px;font-size:10px}
.fbar{position:relative;height:5px;border-radius:3px;background:var(--track);margin:9px 0 7px;overflow:hidden}
.fbar-target{position:absolute;left:0;top:0;height:100%;background:var(--target);border-radius:3px}
.fbar-actual{position:absolute;left:0;top:0;height:100%;background:var(--brand);
border-radius:3px;opacity:.85}
.fstats{display:flex;justify-content:space-between;gap:10px;font-size:12px;color:var(--muted);
font-variant-numeric:tabular-nums}
.fstats b{color:var(--strong);font-weight:600}
.fstats .over{color:var(--over);font-weight:600}
.fstats .under{color:var(--under);font-weight:600}
.fstats .flat{color:var(--flat)}
.fdate{color:var(--faint3);font-size:10.5px;margin-top:3px;font-variant-numeric:tabular-nums}
.fdate b{color:var(--faint4);font-weight:600}
.foot{text-align:center;color:var(--faint2);font-size:11.5px;margin-top:26px}
.rank-tip{color:var(--muted);font-size:11.5px;margin:10px 2px 0}
@media(max-width:480px){
.wrap{padding:16px 12px 36px}
h1{font-size:19px}
.rank{padding:14px 14px}
.rank-name{min-width:64px;font-size:12px}
.rank-h span{display:block;margin:3px 0 0}
.combo-meta,.spark,.thresh-line{margin-left:0}
}
"""

    body = """
<div class="wrap">
<div class="page-head">
<h1>大龙的基金组合监控</h1>
<div class="page-sub">
<span>组合数据截至 <b>{date}</b></span>
<span class="dot">阈值 {thr:.1f}pp</span>
</div>
<button class="theme-btn" id="themeBtn" type="button" aria-label="切换夜间模式">🌙 夜间</button>
</div>
<div class="view1" id="view1">
{rank}
<p class="rank-tip">点击组合展开其基金明细，其他组合保持可见 · 按偏离率由高到低</p>
</div>
<div class="foot">恒定份额假设 · 仅跟踪偏离，不构成投资建议</div>
</div>
<script>
(function(){{
  var KEY='fund-drift-theme';
  var btn=document.getElementById('themeBtn');
  function applyTheme(t){{
    document.documentElement.setAttribute('data-theme',t);
    btn.textContent=(t==='dark')?'☀ 日间':'🌙 夜间';
  }}
  try{{ applyTheme(localStorage.getItem(KEY)||'light'); }}catch(e){{ applyTheme('light'); }}
  btn.addEventListener('click',function(){{
    var cur=document.documentElement.getAttribute('data-theme')==='dark'?'dark':'light';
    var next=cur==='dark'?'light':'dark';
    applyTheme(next);
    try{{ localStorage.setItem(KEY,next); }}catch(e){{}}
  }});
  function setOpen(item,open){{
    item.classList.toggle('open',open);
    var t=item.querySelector('.rank-row');
    if(t) t.setAttribute('aria-expanded',open?'true':'false');
  }}
  // 组合列表行：点击就地展开/收起基金明细，其他行不受影响
  document.querySelectorAll('.rank-row').forEach(function(row){{
    row.addEventListener('click',function(e){{
      e.preventDefault();
      var item=row.closest('.combo-item');
      if(item) setOpen(item,!item.classList.contains('open'));
    }});
  }});
  // 直达 #cN 时展开对应组合
  var m=/^#c\\d+$/.exec(location.hash);
  if(m){{
    var item=document.getElementById(m[0].slice(1));
    if(item) setOpen(item,true);
  }}
}})();
</script>
""".format(date=report_date, thr=threshold, rank=rank_html)

    html = ('<!DOCTYPE html>\n<html lang="zh-CN"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            '<title>大龙的基金组合监控</title><style>{}</style></head><body>{}</body></html>').format(
                css, body)

    with open(REPORT_HTML, "w", encoding="utf-8") as f:
        f.write(html)
    _log("报告已生成: {}".format(REPORT_HTML))


def _recompute_dev(c, actual):
    funds = c["funds"]
    return sum(abs(t - actual.get(code, 0.0)) for code, name, t in funds) / 2.0


# ============ 主流程 ============
def main():
    _log("===== 本地多组合监控开始 =====")
    cfg = json.load(open(CONFIG_PATH, "r", encoding="utf-8"))
    threshold = float(cfg.get("threshold", 8.0))
    combos_cfg = cfg["combos"]

    if os.path.exists(STORE_PATH):
        store = json.load(open(STORE_PATH, "r", encoding="utf-8"))
    else:
        store = _bootstrap()

    # 每次运行都拉新鲜净值：缓存只在单次运行内防止重复请求，不跨运行续命（避免陈旧缓存）
    cache = {}

    # 结构迁移：旧交集口径(last_nav_date+actual) → 逐基金恒定份额(funds_state)
    # 放在 seed 初始化之后，确保四季/环球精选的首次锚点也已写入 actual
    for combo, c in combos_cfg.items():
        st = store["combos"].get(combo, {})
        if not st.get("actual") and c.get("seed"):
            sd = c["seed"]
            st["last_nav_date"] = sd.get("anchor_date", st.get("last_nav_date", ""))
            st["actual"] = {k: float(v) for k, v in sd.get("actual", {}).items()}
            # 混合时点：把每只基金各自的建组净值日带入 store，供份额反推使用
            if sd.get("nav_dates"):
                st["seed_nav_dates"] = dict(sd["nav_dates"])
            st.setdefault("history", [])
            store["combos"][combo] = st
            _log("  [{}] 从 config seed 初始化锚点: {} / 实际 {} 只{}".format(
                combo, st["last_nav_date"], len(st["actual"]),
                " / 混合时点建组日" if sd.get("nav_dates") else ""))
    ok, err = _migrate_to_shares(store, cache)
    if not ok:
        _log("===== 中止：{} =====".format(err))
        return

    results = []
    for combo, c in combos_cfg.items():
        _log("[{}] 处理中".format(combo))
        st = store["combos"].setdefault(combo, {"last_nav_date": "2026-10-29", "actual": {}, "history": []})
        res = _compute(combo, c, st, cache)
        if not res.get("ok"):
            _log("  [跳过] {}".format(res.get("reason", "未知")))
            results.append({"combo": combo, "cfg": c, "date": st.get("last_nav_date")})
            continue
        if res.get("no_update"):
            _log("  净值日 {} 无更新".format(res["date"]))
            results.append({"combo": combo, "cfg": c, "date": res["date"]})
            continue
        # 写回 store
        st["last_nav_date"] = res["date"]
        st["actual"] = res["new_actual"]
        st["funds_state"] = res["funds_state"]
        hist = [h for h in st.get("history", []) if h["date"] != res["date"]]
        hist.append({"date": res["date"], "rate": round(res["dev"], 2)})
        st["history"] = hist
        store["combos"][combo] = st
        _log("  最新净值日 {} · 偏离率 {:.2f}%{}".format(
            res["date"], res["dev"], " · 预警" if res["dev"] > threshold else ""))
        results.append({"combo": combo, "cfg": c, "date": res["date"],
                        "dev": res["dev"], "new_actual": res["new_actual"],
                        "fund_dates": res["fund_dates"]})

    store["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    json.dump(store, open(STORE_PATH, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    _gen_html(results, store, threshold)

    _log("===== 汇总 =====")
    for r in results:
        dev = r.get("dev")
        if dev is not None:
            _log("  {}: 净值日={}, 偏离率={:.2f}%".format(r["combo"], r["date"], dev))
        else:
            _log("  {}: 净值日={} (无更新/无数据)".format(r["combo"], r["date"]))
    _log("===== 结束 =====")


if __name__ == "__main__":
    main()
