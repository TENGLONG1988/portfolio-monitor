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
import html as _html
import json
import os
import re
import sys
import time
import urllib.request
import zipfile
import xml.etree.ElementTree as ET

from cache_io import atomic_write_json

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

NAV_API = "https://api.fund.eastmoney.com/f10/lsjz?fundCode={code}&pageIndex=1&pageSize=20"
NAV_HEADERS = {"User-Agent": "Mozilla/5.0", "Referer": "https://fundf10.eastmoney.com/"}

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
            with open(NAV_CACHE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as exc:
            sys.stderr.write("[monitor_core] cache read failed {}: {}\n".format(NAV_CACHE, exc))
            return {}
    return {}


def _save_cache(cache):
    try:
        atomic_write_json(NAV_CACHE, cache)
    except Exception as exc:
        sys.stderr.write("[monitor_core] cache write failed {}: {}\n".format(NAV_CACHE, exc))


_NAV_RETRY = 1           # 瞬时失败重试次数（共 2 次尝试）
_NAV_RETRY_PAUSE = 0.2   # 有界退避，不改变失败后由上层标「滞后」的 fail-closed 行为

# 货币基金净值口径：东财 lsjz 的 DWJZ 对货币基金返回「每万份收益」
# （如 0.3472），非单位净值 1.0000，直接乘份额会把权重放大约 3 倍。
# 白名单内基金估值固定 1.0；净值日仍用接口真实日期推进，保留「有新净值触发
# 重算」行为。此常量是唯一口径实现，server 历史回填也引用它，禁止另写一份。
NAV_FIXED_ONE = frozenset({"001821"})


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
            navs = {}
            for it in (data.get("Data") or {}).get("LSJZList") or []:
                d_str, v_str = it.get("FSRQ"), it.get("DWJZ")
                if d_str and v_str:
                    try:
                        navs[d_str] = float(v_str)
                    except (TypeError, ValueError):
                        continue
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
                    except (TypeError, ValueError) as exc:
                        sys.stderr.write("[monitor_core] invalid history rate {} {}: {}\n".format(combo, d, exc))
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
                with open(state_path, "r", encoding="utf-8") as f:
                    anchor = json.load(f).get("last_nav_date", anchor)
            except Exception as exc:
                sys.stderr.write("[monitor_core] state read failed {}: {}\n".format(state_path, exc))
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
            nav = 1.0 if code in NAV_FIXED_ONE else navs[d]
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
            nav = 1.0 if code in NAV_FIXED_ONE else all_navs[code][d]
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
def _sparkline(hist, w=300, h=44, gid=0):
    pts = [h_item["rate"] for h_item in hist[-30:]]
    if len(pts) < 2:
        return ""
    lo, hi = min(pts), max(pts)
    rng = (hi - lo) or 1.0
    step = w / (len(pts) - 1)
    coords = []
    for i, v in enumerate(pts):
        x = i * step
        y = 5 + (1.0 - (v - lo) / rng) * (h - 10)
        coords.append("{:.1f},{:.1f}".format(x, y))
    poly = " ".join(coords)
    area = "0,{h} {poly} {w},{h}".format(w=w, h=h, poly=poly)
    last = pts[-1]
    # 文字读数独立放在 HTML 头部，彻底避免 SVG preserveAspectRatio="none" 导致字体横向拉伸
    return (
        '<div class="spark-wrap">'
        '<div class="spark-head">'
        '<span>近 {n} 期偏离走势 · 区间 {lo:.2f}–{hi:.2f}pp</span>'
        '<b>最新 {last:.2f}pp</b>'
        '</div>'
        '<div class="spark">'
        '<svg viewBox="0 0 {w} {h}" width="100%" height="{h}" preserveAspectRatio="none">'
        '<defs><linearGradient id="spg{gid}" x1="0" y1="0" x2="0" y2="1">'
        '<stop offset="0%" stop-color="var(--futu)" stop-opacity="0.22"/>'
        '<stop offset="100%" stop-color="var(--futu)" stop-opacity="0.0"/>'
        '</linearGradient></defs>'
        '<polygon fill="url(#spg{gid})" points="{area}"/>'
        '<polyline fill="none" stroke="var(--futu)" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" vector-effect="non-scaling-stroke" points="{poly}"/>'
        '</svg></div></div>'
    ).format(n=len(pts), lo=lo, hi=hi, last=last, w=w, h=h, poly=poly, area=area, gid=gid)


def _gen_html(results, store, threshold, write_file=True, combo_bt=None):
    if write_file:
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
    bt_mod = None
    if combo_bt:
        import combo_backtest_core as bt_mod
    indexed_bts = []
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
                '<div class="fhead"><span class="fname" title="{name}">{name}</span>'
                '<span class="fcode">{code}</span>{lag}</div>'
                '<div class="fbar"><span class="fbar-target" style="width:{t:.2f}%"></span>'
                '<span class="fbar-actual" style="width:{a:.2f}%"></span></div>'
                '<div class="fstats"><span>目标 <b>{t:.2f}%</b> · 实际 <b>{a:.2f}%</b></span>'
                '<span class="{tone}">{sign}{d:.2f}pp {dir}</span></div>'
                '<div class="fdate">{nav_txt} · {fdate}</div>'
                '</li>'.format(
                    name=_html.escape(str(f["name"])), code=_html.escape(str(f["code"])),
                    lag=f["lag"], t=f["target"], a=f["act"],
                    tone=f["tone"], sign="+" if f["diff"] >= 0 else "", d=f["diff"],
                    dir=f["direction"], fdate=_html.escape(str(f["fdate"])), nav_txt=f["nav_txt"],
                )
            )
        spark = _sparkline(x["hist"], gid=i)
        init_txt = ("初始监控 {init} · ".format(init=x["init_date"])) if x["init_date"] else ""
        # 回测补齐标注直接随 HTML 输出（不依赖 JS 后注入）：走势含估算点，非逐日实盘记录。
        est_tag = ('<span class="est-tag" title="该组合缺逐日历史；走势由恒定份额+历史净值回测，'
                   '末点为实时偏离率">走势含回测估算点</span>') if x["backfilled"] else ""
        bt = combo_bt.get(x["combo"]) if (combo_bt and bt_mod) else None
        if bt:
            indexed_bts.append((i, bt))
        perf_badge = bt_mod.render_row_badge(bt) if (bt and bt_mod) else ""
        bt_section = bt_mod.render_combo_section(i, bt) if (bt and bt_mod) else ""
        rank_rows.append(
            '<div class="combo-item{alert_cls}" id="c{i}">'
            '<a class="rank-row" href="#c{i}" aria-controls="body{i}" aria-expanded="false"'
            ' aria-label="展开或收起 {combo} 基金明细">'
            '<span class="rank-no">{i}</span>'
            '<span class="rank-name">{combo}</span>'
            '{perf_badge}'
            '<span class="rank-track"><i class="{bar}" style="width:{pct:.1f}%"></i></span>'
            '<span class="rank-val">{dev:.2f}<i>pp</i></span>'
            '<span class="tag {tag_cls}">{tag}</span>'
            '<span class="rank-go">›</span>'
            '</a>'
            '<div class="combo-body" id="body{i}">'
            '<div class="combo-meta">{init}数据截至 {date} · 最大单基金偏离 {md:.2f}pp{est}</div>'
            '{bt_section}'
            '{spark}'
            '<div class="thresh-line">调仓阈值 {thr:.1f}pp · 基金按超配→低配→持平分组，组内按偏离量降序</div>'
            '<ul class="funds">{rows}</ul>'
            '</div>'
            '</div>'.format(
                alert_cls=" is-alert" if x["status"] == "预警" else "",
                i=i, combo=_html.escape(str(x["combo"])), perf_badge=perf_badge,
                bar=bar, pct=pct, dev=x["dev"],
                tag=tag, tag_cls=tag_cls, est=est_tag,
                init=init_txt, date=_html.escape(str(x["latest"])), md=x["max_fund_dev"],
                bt_section=bt_section, spark=spark, thr=threshold, rows="".join(fund_rows),
            )
        )
    n_total = len(items)
    n_alert = sum(1 for x in items if x["status"] == "预警")
    n_warn = sum(1 for x in items if x["status"] != "预警" and x["dev"] >= threshold * 0.85)
    top = items[0] if items else None
    if top:
        gap = threshold - top["dev"]
        top_sub = ("超出阈值 +{:.2f}pp".format(-gap)) if gap < 0 else ("距阈值余 {:.2f}pp".format(gap))
        top_val = "{:.2f}pp".format(top["dev"])
        top_name = _html.escape(str(top["combo"]))
    else:
        top_sub, top_val, top_name = "—", "—", "—"
    alert_cls_kpi = "is-bad" if n_alert > 0 else ("is-warn" if n_warn > 0 else "is-ok")
    alert_txt = "超标 {} 个".format(n_alert) if n_alert > 0 else ("留意 {} 个".format(n_warn) if n_warn > 0 else "全部正常")
    kpi_html = (
        '<section class="kpi-strip">'
        '<div class="kpi-card"><span>监控组合</span><b>{n} 个</b><small>恒定份额 · 实时估值</small></div>'
        '<div class="kpi-card {acls}"><span>调仓预警</span><b>{atxt}</b><small>超标 {na} · 留意 {nw} · 阈值 {thr:.1f}pp</small></div>'
        '<div class="kpi-card"><span>最高偏离 · {tn}</span><b>{tv}</b><small>{ts}</small></div>'
        '</section>'
    ).format(n=n_total, acls=alert_cls_kpi, atxt=alert_txt, na=n_alert, nw=n_warn,
             thr=threshold, tn=top_name, tv=top_val, ts=top_sub) if items else ""

    rank_html = (
        kpi_html +
        '<section class="rank">'
        '<div class="rank-h"><b>组合偏离排行</b><span>按偏离率降序 · 满格即阈值 {thr:.0f}pp · 点击展开基金明细</span></div>'
        '{rows}'
        '</section>'
    ).format(thr=threshold, rows="".join(rank_rows))

    css = """
:root{
--futu:#0038d1;--futu-soft:rgba(0,56,209,.08);--futu-line:rgba(0,56,209,.24);
--bg:#f3f5f8;--topbar-bg:rgba(255,255,255,.88);
--card:#ffffff;--surface:#f8f9fb;--surface-2:#eef1f5;--row-hover:#f4f6fa;
--ink:#0f172a;--muted:#526071;--line:#e2e6ed;--line-strong:#cbd2dc;--grid-line:#edf0f5;
--brand:#0038d1;--brand-soft:rgba(0,56,209,.08);
--over:#c81e1e;--under:#047857;--flat:#526071;--accent:#b45309;--violet:#6d4aff;
--track:#e5e8ef;--faint:#8592a3;--faint2:#64748b;--faint3:#64748b;--faint4:#334155;
--strong:#334155;--target:#cbd2dc;--soft-blue:#0038d1;
--soft-ok:rgba(4,120,87,.09);--soft-warn:rgba(180,83,9,.09);--soft-bad:rgba(200,30,30,.08);
--alert-line:rgba(200,30,30,.28);--lag-bg:rgba(180,83,9,.10);
--glass:rgba(255,255,255,.97);
--shadow:0 1px 2px rgba(15,23,42,.04),0 1px 3px rgba(15,23,42,.03);
--shadow-lg:0 12px 32px rgba(15,23,42,.12),0 2px 6px rgba(15,23,42,.06);
--text-heading:16px;--text-body:14px;--text-sm:13px;
--ease:cubic-bezier(0.22,1,0.36,1);
--num:"Inter",-apple-system,BlinkMacSystemFont,"PingFang SC","Hiragino Sans GB","Microsoft YaHei",sans-serif;
--mono:"Inter",-apple-system,BlinkMacSystemFont,"PingFang SC",sans-serif
}
html[data-theme="dark"]{
--futu:#6b9eff;--futu-soft:rgba(107,158,255,.14);--futu-line:rgba(107,158,255,.34);
--bg:#090b0f;--topbar-bg:rgba(15,18,24,.88);
--card:#11141b;--surface:#171b24;--surface-2:#1f2531;--row-hover:#1a1f2a;
--ink:#f1f5f9;--muted:#94a3b8;--line:#212734;--line-strong:#313a4c;--grid-line:#1b202b;
--brand:#6b9eff;--brand-soft:rgba(107,158,255,.14);
--over:#ff7b72;--under:#34d399;--flat:#94a3b8;--accent:#fbbf24;--violet:#a78bfa;
--track:#232936;--faint:#64748b;--faint2:#7c8aa0;--faint3:#7c8aa0;--faint4:#cbd5e1;
--strong:#cbd5e1;--target:#334155;--soft-blue:#6b9eff;
--soft-ok:rgba(52,211,153,.13);--soft-warn:rgba(251,191,36,.13);--soft-bad:rgba(255,123,114,.13);
--alert-line:rgba(255,123,114,.34);--lag-bg:rgba(251,191,36,.14);
--glass:rgba(17,20,27,.97);
--shadow:0 1px 3px rgba(0,0,0,.35);
--shadow-lg:0 14px 36px rgba(0,0,0,.65);
--num:"Inter",-apple-system,BlinkMacSystemFont,"PingFang SC","Hiragino Sans GB","Microsoft YaHei",sans-serif;
--mono:"Inter",-apple-system,BlinkMacSystemFont,"PingFang SC",sans-serif
}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);
font:400 var(--text-body)/1.55 var(--num);font-variant-numeric:tabular-nums;
-webkit-font-smoothing:antialiased;-moz-osx-font-smoothing:grayscale}
.wrap{max-width:1160px;margin:0 auto;padding:0 20px 56px}
.topbar{position:sticky;top:0;z-index:40;margin:0 -20px 14px;padding:0 20px;
background:var(--topbar-bg);backdrop-filter:saturate(180%) blur(14px);-webkit-backdrop-filter:saturate(180%) blur(14px);
border-bottom:1px solid var(--line)}
.topbar-in{max-width:1120px;margin:0 auto;min-height:58px;display:flex;align-items:center;gap:18px;justify-content:space-between;flex-wrap:wrap}
.brand-box{display:flex;align-items:center;gap:11px;min-width:0;padding:8px 0}
.brand-mark{width:32px;height:32px;border:1px solid var(--futu-line);border-radius:7px;background:var(--futu);
display:flex;align-items:center;justify-content:center;flex-shrink:0;
font:700 13px/1 var(--num);color:#ffffff;letter-spacing:.02em;box-shadow:0 1px 2px rgba(0,56,209,.22)}
html[data-theme="dark"] .brand-mark{background:var(--futu-soft);color:var(--futu);box-shadow:none}
.page-head{margin-bottom:14px;position:relative;display:flex;align-items:flex-end;justify-content:space-between;gap:12px;flex-wrap:wrap}
h1{font-size:17px;font-weight:700;letter-spacing:-.02em;margin:0;line-height:1.25;display:flex;align-items:center;gap:8px;color:var(--ink)}
.brand-slogan{color:var(--muted);font-size:13px;font-weight:400;line-height:1.35;margin-top:2px}
.status-bar{display:flex;align-items:center;flex-wrap:wrap;gap:6px 14px;
background:var(--card);border:1px solid var(--line);border-radius:8px;
padding:9px 14px;margin:0 0 14px;font-size:var(--text-sm);color:var(--muted);font-variant-numeric:tabular-nums;box-shadow:var(--shadow)}
.status-bar b{color:var(--ink);font-weight:600}
.status-bar .sep{color:var(--line-strong)}
.page-sub{color:var(--muted);font-size:var(--text-sm);display:flex;flex-wrap:wrap;gap:4px 10px;align-items:center;font-variant-numeric:tabular-nums}
.page-sub b{color:var(--ink);font-weight:600}
.page-sub .dot::before{content:"|";margin-right:10px;color:var(--line-strong)}
.page-sub span:first-child .dot::before{content:""}
.live-dot{display:inline-block;width:7px;height:7px;border-radius:50%;background:var(--under);margin-right:7px;vertical-align:middle}
.theme-btn{background:var(--surface);color:var(--strong);border:1px solid var(--line-strong);
border-radius:6px;padding:6px 12px;font-size:var(--text-sm);font-weight:550;cursor:pointer;font-family:inherit;
line-height:1.35;transition:color .18s var(--ease),border-color .18s var(--ease),background-color .18s var(--ease);white-space:nowrap}
.theme-btn:hover{color:var(--futu);border-color:var(--futu);background:var(--futu-soft)}
.pm-range{display:inline-flex;gap:2px;padding:3px;background:var(--surface);border:1px solid var(--line);border-radius:7px;margin-left:auto}
.pm-range button{background:transparent;border:0;color:var(--muted);font:550 var(--text-sm)/1.3 inherit;padding:4px 10px;border-radius:5px;cursor:pointer;
transition:color .16s var(--ease),background-color .16s var(--ease);font-variant-numeric:tabular-nums}
.pm-range button:hover{color:var(--ink)}
.pm-range button.on{background:var(--card);color:var(--futu);font-weight:650;box-shadow:0 1px 2px rgba(15,23,42,.06)}
html[data-theme="dark"] .pm-range button.on{background:var(--futu-soft);box-shadow:none}
.kpi-strip{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:0;margin-bottom:14px;
background:var(--card);border:1px solid var(--line);border-top:2.5px solid var(--futu);border-radius:8px;overflow:hidden;box-shadow:var(--shadow)}
.kpi-card{background:transparent;border:0;border-right:1px solid var(--line);border-radius:0;padding:16px 20px;
display:flex;flex-direction:column;gap:5px;position:relative;min-width:0;overflow:hidden}
.kpi-card:last-child{border-right:0}
.kpi-card span{font-size:var(--text-sm);font-weight:500;color:var(--muted)}
.kpi-card b{font:700 26px/1.15 var(--num);font-variant-numeric:tabular-nums;color:var(--ink);letter-spacing:-.025em}
.kpi-card small{font-size:var(--text-sm);color:var(--faint2);font-variant-numeric:tabular-nums;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.kpi-card.is-ok b{color:var(--under)}
.kpi-card.is-warn b{color:var(--futu)}
.kpi-card.is-bad{background:var(--soft-bad)}
.kpi-card.is-bad b{color:var(--over)}
.rank{background:var(--card);border:1px solid var(--line);border-radius:8px;
padding:18px 20px;margin-bottom:16px;box-shadow:var(--shadow)}
.rank-h{margin-bottom:10px;display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:8px;
padding-bottom:12px;border-bottom:1px solid var(--line)}
.rank-h b{font-size:var(--text-heading);font-weight:680;letter-spacing:-.015em;display:inline-flex;align-items:center;gap:9px;color:var(--ink)}
.rank-h b::before{content:"";width:3.5px;height:16px;border-radius:2px;background:var(--futu);display:inline-block}
.rank-h span{font-weight:400;color:var(--muted);font-size:var(--text-sm)}
.rank-row{display:flex;align-items:center;gap:14px;padding:12px 12px;margin:0 -12px;
color:inherit;text-decoration:none;cursor:pointer;border-radius:6px;transition:background-color .16s var(--ease)}
.rank-row:hover{background:var(--row-hover)}
.rank-row:hover .rank-name{color:var(--futu)}
.rank-no{width:22px;height:22px;border-radius:5px;background:var(--surface-2);color:var(--muted);
font:700 var(--text-sm)/1 var(--num);display:inline-flex;align-items:center;justify-content:center;flex-shrink:0}
#c1 .rank-no{background:var(--over);color:#fff}
#c2 .rank-no{background:var(--futu);color:#fff}
#c3 .rank-no{background:var(--accent);color:#fff}
.rank-name{min-width:110px;flex-shrink:0;font-size:var(--text-body);font-weight:620;white-space:nowrap;transition:color .16s var(--ease)}
.rank-track{position:relative;flex:1;height:7px;border-radius:4px;background:var(--track);overflow:hidden}
.rank-track i{display:block;height:100%;border-radius:4px;transition:width .24s var(--ease)}
.rank-go{color:var(--faint);font-size:18px;line-height:1;width:16px;text-align:center;transition:transform .18s var(--ease),color .16s var(--ease)}
.combo-item.open .rank-go{transform:rotate(90deg);color:var(--futu)}
.bar-ok{background:var(--brand)}.bar-warn{background:var(--futu)}.bar-red{background:var(--over)}
.rank-val{width:84px;text-align:right;font:700 16px/1.2 var(--num);font-variant-numeric:tabular-nums}
.rank-val i{font:500 var(--text-sm)/1 var(--num);font-style:normal;color:var(--muted);margin-left:3px}
.est-tag{display:inline-block;color:var(--futu);background:var(--futu-soft);border:1px solid var(--futu-line);border-radius:4px;
padding:1px 7px;font-size:var(--text-sm);font-weight:550;margin-left:8px;white-space:nowrap;cursor:help}
.tag{width:52px;text-align:center;font-size:var(--text-sm);font-weight:620;padding:3px 0;border-radius:5px;flex-shrink:0}
.tag-ok{background:var(--soft-ok);color:var(--under)}
.tag-warn{background:var(--futu-soft);color:var(--futu)}
.tag-red{background:var(--soft-bad);color:var(--over)}
.combo-item{border-bottom:1px solid var(--line)}
.combo-item:last-child{border-bottom:none}
.combo-item.is-alert{background:var(--soft-bad);margin:4px -12px;padding:0 12px;border-radius:7px;border:1px solid var(--alert-line)}
.combo-body{display:none;padding:6px 2px 18px}
.combo-item.open .combo-body{display:block}
.combo-meta{color:var(--muted);font-size:var(--text-sm);margin:2px 0 10px 36px;font-variant-numeric:tabular-nums;overflow-wrap:break-word}
.spark-wrap{margin:6px 0 12px 36px;background:var(--surface);border:1px solid var(--line);border-radius:6px;padding:12px 14px 10px;min-width:0}
.spark-head{display:flex;justify-content:space-between;align-items:baseline;flex-wrap:wrap;gap:2px 8px;font-size:var(--text-sm);color:var(--muted);margin-bottom:6px;font-variant-numeric:tabular-nums}
.spark-head b{color:var(--futu);font:700 var(--text-sm)/1.2 var(--num);white-space:nowrap}
.spark{height:46px}
.spark svg{display:block}
.thresh-line{color:var(--muted);font-size:var(--text-sm);margin:8px 0 10px 36px;overflow-wrap:break-word}
.funds{list-style:none;margin:0;padding:0 0 0 36px;display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px}
.fund{padding:12px 14px;background:var(--surface);border:1px solid var(--line);border-radius:6px;min-width:0;transition:border-color .16s var(--ease)}
.fund:hover{border-color:var(--futu-line)}
.fhead{display:flex;align-items:center;gap:8px;flex-wrap:nowrap;min-width:0}
.fname{font-size:var(--text-body);font-weight:600;color:var(--ink);flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.fcode{color:var(--muted);font:600 var(--text-sm)/1.2 var(--num);background:var(--surface-2);padding:2px 6px;border-radius:4px;flex-shrink:0}
.lag{color:var(--accent);background:var(--lag-bg);border-radius:4px;padding:1px 6px;font-size:var(--text-sm);font-weight:600;flex-shrink:0}
.fbar{position:relative;height:6px;border-radius:3px;background:var(--track);margin:9px 0 7px;overflow:hidden}
.fbar-target{position:absolute;left:0;top:0;height:100%;background:var(--target);border-radius:3px}
.fbar-actual{position:absolute;left:0;top:0;height:100%;background:var(--brand);border-radius:3px}
.fstats{display:flex;justify-content:space-between;flex-wrap:wrap;gap:2px 8px;font-size:var(--text-sm);color:var(--muted);font-variant-numeric:tabular-nums}
.fstats b{color:var(--strong);font:650 var(--text-sm)/1.2 var(--num)}
.fstats .over{color:var(--over);font:700 var(--text-sm)/1.2 var(--num)}
.fstats .under{color:var(--under);font:700 var(--text-sm)/1.2 var(--num)}
.fstats .flat{color:var(--flat);font:600 var(--text-sm)/1.2 var(--num)}
.fdate{color:var(--faint3);font-size:var(--text-sm);margin-top:4px;font-variant-numeric:tabular-nums}
.fdate b{color:var(--faint4);font:600 var(--text-sm)/1 var(--num)}
.sec-meta{margin-top:16px;padding-top:14px;border-top:1px solid var(--line);display:grid;grid-template-columns:1fr;gap:8px}
.sec-note{font-size:var(--text-sm);color:var(--muted);line-height:1.68;font-variant-numeric:tabular-nums}
.sec-note b{color:var(--strong);font-weight:600}
.foot{text-align:center;color:var(--faint2);font-size:var(--text-sm);margin-top:28px;letter-spacing:.01em}
@media(max-width:720px){
.wrap{padding:0 12px 40px}
.topbar{margin:0 -12px 12px;padding:0 12px}
h1{font-size:16px}
.kpi-strip{grid-template-columns:1fr}
.kpi-card{padding:12px 14px;border-right:0;border-bottom:1px solid var(--line);flex-direction:row;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:4px 10px}
.kpi-card:last-child{border-bottom:0}
.kpi-card span{min-width:0;overflow-wrap:break-word}
.kpi-card b{font-size:21px;white-space:nowrap}
.kpi-card small{flex-basis:100%}
.rank{padding:14px 12px}
.rank-row{gap:8px;padding:10px 8px;margin:0 -8px}
.rank-name{min-width:0;max-width:44%;overflow:hidden;text-overflow:ellipsis;flex-shrink:1;font-size:var(--text-body)}
.rank-track{min-width:20px}
.rank-val{width:auto;min-width:62px;flex-shrink:0;font-size:15px}
.tag{width:46px;font-size:12px}
.rank-go{width:12px;flex-shrink:0}
.combo-meta,.spark-wrap,.thresh-line,.funds{margin-left:0;padding-left:0}
.est-tag{margin-left:0;margin-top:4px}
.funds{grid-template-columns:1fr}
}
@media(prefers-reduced-motion:reduce){*,*::before,*::after{transition-duration:0.01ms!important;animation-duration:0.01ms!important}}
"""

    body = """
<div class="wrap">
<div class="topbar"><div class="topbar-in">
<div class="brand-box">
<span class="brand-mark" aria-label="大龙监控标识">DL</span>
<div><h1>大龙的基金组合监控</h1>
<div class="brand-slogan">做一个没有感情的执行机器。</div>
</div></div>
<button class="theme-btn" id="themeBtn" type="button" aria-label="切换夜间模式">🌙 夜间</button>
</div></div>
<div class="status-bar">
<span><i class="live-dot"></i>组合数据截至 <b>{date}</b></span>
<span class="sep">·</span>
<span>阈值 <b>{thr:.1f}pp</b></span>
</div>
<div class="view1" id="view1">
{rank}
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
  try{{ applyTheme(localStorage.getItem(KEY)||'dark'); }}catch(e){{ applyTheme('dark'); }}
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
    if(open && window.PMComboCharts && item.id && item.id.charAt(0)==='c'){{
      window.PMComboCharts.ensure(item.id.slice(1));
    }}
  }}
  // 组合列表行：点击就地展开/收起基金明细，其他行不受影响
  document.querySelectorAll('.rank-row').forEach(function(row){{
    row.addEventListener('click',function(e){{
      e.preventDefault();
      var item=row.closest('.combo-item');
      if(item) setOpen(item,!item.classList.contains('open'));
    }});
  }});
  // 直达 #cN 时展开对应组合（等 tail_js 加载完 PMComboCharts 后再触发绘图，避免首屏空白画布）
  function openHash(){{
    var m=/^#c\\d+$/.exec(location.hash);
    if(m){{
      var item=document.getElementById(m[0].slice(1));
      if(item) setOpen(item,true);
    }}
  }}
  if(document.readyState==='loading'){{
    document.addEventListener('DOMContentLoaded',openHash);
  }}else{{
    openHash();
  }}
}})();
</script>
""".format(date=report_date, thr=threshold, rank=rank_html)

    extra_css = ""
    head_js = ""
    tail_js = ""
    if indexed_bts and bt_mod:
        import chart_core
        extra_css = bt_mod.CSS + (
            ".pf-tip{display:none;position:absolute;z-index:20;background:var(--glass);"
            "border:1px solid var(--line-strong);border-top:2px solid var(--futu);border-radius:8px;"
            "padding:9px 12px;pointer-events:none;box-shadow:var(--shadow-lg);font-size:var(--text-sm);"
            "color:var(--strong);font-variant-numeric:tabular-nums;line-height:1.65;min-width:186px;max-width:calc(100% - 16px)}"
            ".pf-tip>div{display:flex;align-items:center;gap:6px;white-space:nowrap}"
            ".pf-tip>div.pf-tip-d{display:block;color:var(--ink);font:700 var(--text-sm)/1.35 var(--num);"
            "margin-bottom:5px;padding-bottom:5px;border-bottom:1px solid var(--line)}"
            ".pf-tip i{display:inline-block;width:8px;height:8px;border-radius:2px;flex-shrink:0}"
            ".pf-tip em{font:700 var(--text-sm)/1.65 var(--num);font-style:normal;margin-left:auto;padding-left:14px;color:var(--ink)}"
            ".pf-tip b{color:var(--futu);font-weight:650}"
        )
        head_js = '<script>' + chart_core.CHART_CORE_JS + '</script>'
        tail_js = (
            '<script type="application/json" id="cbData">'
            + bt_mod.chart_payload_all(indexed_bts)
            + '</script><script>' + bt_mod.CHART_JS + '</script>'
        )

    html = ('<!DOCTYPE html>\n<html lang="zh-CN"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            '<title>大龙的基金组合监控</title><style>{}</style></head><body>{}{}{}</body></html>').format(
                css + extra_css, head_js, body, tail_js)

    if write_file:
        with open(REPORT_HTML, "w", encoding="utf-8") as f:
            f.write(html)
        _log("报告已生成: {}".format(REPORT_HTML))
    return html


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
