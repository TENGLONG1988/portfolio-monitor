#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""页面数据一致性审计闸门：python3 audit_consistency.py

正常审计须 0 failures；随后做 5 组故障注入，每组必须报红（验证器自身可证伪）。
退出码 0 表示两项都通过，非 0 表示页面存在矛盾或验证器失效。
"""
"""独立一致性审计：事实源 = snapshot.json + 本次现算结果 + 磁盘净值缓存。
不信任页面自述，逐项复算；每项检查必须能被故障注入证伪。
"""
import json, re, sys
import os
PROJ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("PORTFOLIO_ALLOW_SAMPLE_SNAPSHOT", "1")
sys.path.insert(0, PROJ)
from cache_io import read_json, resolve_snapshot_path
import server, permanent_core as p

_SNAP_PATH, _USING_SAMPLE = resolve_snapshot_path(PROJ, allow_sample=True)
SNAP = json.load(open(_SNAP_PATH, encoding="utf-8"))
CACHE = read_json(p._NAV_CACHE) or {}


def live_common_end():
    """独立事实源：实时行情 5 腿最近净值日的交集，完全不经 permanent_core。"""
    import urllib.request
    HDR = {"Referer": "https://fundf10.eastmoney.com/", "User-Agent": "Mozilla/5.0"}
    sets = []
    try:
        for code in ["513500", "513100", "511260", "518880", "511010"]:
            u = "https://api.fund.eastmoney.com/f10/lsjz?fundCode=%s&pageIndex=1&pageSize=5" % code
            req = urllib.request.Request(u, headers=HDR)
            d = json.loads(urllib.request.urlopen(req, timeout=12).read().decode("utf-8", "ignore"))
            rows = (d.get("Data") or {}).get("LSJZList") or []
            one = set(x["FSRQ"] for x in rows if x.get("FSRQ") and x.get("LJJZ"))
            if not one:
                return ""
            sets.append(one)
        common = set.intersection(*sets)
        return max(common) if common else ""
    except Exception:
        return ""  # 拿不到数据 -> 审计 fail-closed，绝不静默通过


def build(mgr=None):
    global CACHE
    r, s, stale = server.compute_once()
    perm = p.compute()
    # compute() 会回写增量缓存；重读磁盘，验证缓存与实际使用数据一致
    CACHE = read_json(p._NAV_CACHE) or {}
    # 拆页后：组合列表与永久组合在两页，审计分别渲染再逐页核对（不拼接造假）。
    html = server.render_html(r, s, mgr or {}, active="/")
    html_perm = server._shell("本板块数据截至 " + perm["end"],
                              p.render_block(perm), p.CSS, active="/permanent")
    return r, s, perm, html, html_perm


def audit(r, s, perm, html, html_perm, snap=SNAP, cache=None):
    """返回 failures 列表，每项为 '[TAG] 说明'。"""
    if cache is None:
        cache = CACHE
    F = []
    def bad(tag, msg):
        F.append("[%s] %s" % (tag, msg))
    by_name = {x["combo"]: x for x in r}
    # 按组合名切段（aria-label 是稳定结构锚点）
    parts = re.split(r'aria-label="展开或收起 ([^"]+) 基金明细"', html)
    seg = {}
    for i in range(1, len(parts) - 1, 2):
        seg[parts[i]] = parts[i + 1]

    # ---- [TIP] 曲线末端 == 组合列表偏离率，且同日 ----
    for name, x in by_name.items():
        tg = {c: t for c, n, t in x["cfg"]["funds"]}
        # 独立复算：不调用 core 的 dev 函数，用现算 actual 直接套公式
        dev2 = sum(abs(tg[c] - x["new_actual"].get(c, 0.0)) for c in tg) / 2.0
        st = s["combos"][name]
        tip = st["history"][-1]
        if abs(tip["rate"] - round(dev2, 2)) > 0.011:
            bad("TIP", "%s history末点 %.2f != 独立复算 %.2f" % (name, tip["rate"], dev2))
        if tip["date"] != x["date"]:
            bad("TIP", "%s history末点日期 %s != 净值日 %s" % (name, tip["date"], x["date"]))
        body = seg.get(name, "")
        m = re.search(r'rank-val">([\d.]+)<i>(pp|%)</i>', body)
        if not m:
            bad("TIP", "%s 缺 rank-val" % name); continue
        if abs(float(m.group(1)) - dev2) > 0.011:
            bad("TIP", "%s rank-val %s != 独立复算 %.2f" % (name, m.group(1), dev2))
        m2 = re.search(r'最新 ([\d.]+)(pp|%)', body)
        if not m2:
            bad("TIP", "%s 缺 spark 最新标注" % name)
        elif abs(float(m2.group(1)) - dev2) > 0.011:
            bad("TIP", "%s spark最新 %s != 独立复算 %.2f" % (name, m2.group(1), dev2))

    # ---- [ASOF] 基准日：顶部/永久组合各绑事实源，且永久组合不得伪造未来 ----
    page_as_of = max((x["date"] for x in r if x.get("date")), default="")
    m = re.search(r'组合数据截至 <b>([\d-]+)</b>', html)
    if not m or m.group(1) != page_as_of:
        bad("ASOF", "顶部组合数据截至 %s != 实时净值日 %s" % (m.group(1) if m else None, page_as_of))
    if s["updated_at"] != page_as_of:
        bad("ASOF", "store.updated_at %s != 实时净值日 %s" % (s["updated_at"], page_as_of))
    # 独立事实源：实时行情 5 腿共同净值日（不读本模块的缓存/结果）
    real_end = live_common_end()
    if not real_end:
        bad("ASOF", "实时行情不可用，无法独立复算共同净值日（fail-closed）")
    # 缓存回写检查：增量落盘后共同日应与实时一致，避免基准日无端倒退
    navs = cache.get("navs", {})
    cend = max(set.intersection(*[set(v) for v in navs.values()])) if navs else ""
    if real_end and cend != real_end:
        bad("ASOF", "磁盘缓存共同日 %s != 实时共同日 %s（增量未回写）" % (cend, real_end))
    if perm["end"] != real_end:
        bad("ASOF", "永久组合 end %s != 缓存共同净值日 %s" % (perm["end"], real_end))
    if real_end > page_as_of:
        bad("ASOF", "永久组合基准日晚于组合列表，疑似伪造")
    m = re.search(r'本板块数据截至 ([\d-]+)', html_perm)
    if not m or m.group(1) != perm["end"]:
        bad("ASOF", "永久组合页日期标注缺失或不等于 end")
    if "两者取不同净值源，日期不同属正常" not in html_perm:
        bad("ASOF", "缺两板块基准日差异说明")

    # ---- [UNIT] 偏离率单位统一 pp；收益率/权重仍为 % ----
    if re.search(r'rank-val">[\d.]+<i>%</i>', html):
        bad("UNIT", "rank-val 仍用 %")
    if re.search(r'最新 [\d.]+%', html):
        bad("UNIT", "spark 最新仍用 %")
    if re.search(r'阈值 [\d.]+%', html):
        bad("UNIT", "阈值仍用 %")
    if "偏离率数值单位为 pp" not in html_perm:
        bad("UNIT", "永久组合页缺 % / pp 消歧说明")
    if not re.search(r'累计收益[^<]*</span><b[^>]*>[+\-]?[\d.]+%', html_perm):
        bad("UNIT", "收益率误改单位（应仍为 %）")
    if not re.search(r'pf-leg"><b>[^<]*</b> [\d.]+%', html_perm):
        bad("UNIT", "权重误改单位（应仍为 %）")

    # ---- [EV] 事件列表 == 四档触发合计 == 对比卡次数之和 ----
    total = sum(len(perm["runs"][c["key"]]["events"]) for c in perm["bands"])
    if len(perm["all_events"]) != total:
        bad("EV", "all_events %d != 各档合计 %d" % (len(perm["all_events"]), total))
    n_ev = len(re.findall(r'<div class="pf-ev"><span>', html_perm))
    if n_ev != total:
        bad("EV", "永久组合页事件 %d 条 != 四档合计 %d 次" % (n_ev, total))
    m = re.search(r'四档触发合计</span><b>(\d+) 次', html_perm)
    if not m or int(m.group(1)) != total:
        bad("EV", "统计卡次数 != 四档合计")
    m = re.search(r'全部再平衡触发记录 · 共 (\d+) 次', html_perm)
    if not m or int(m.group(1)) != total:
        bad("EV", "事件列表标题次数 != 四档合计")
    cards = [int(v) for v in re.findall(r'pf-cmp-ev">(\d+) 次', html_perm)]
    if sum(cards) != total:
        bad("EV", "对比卡次数之和 %d != %d" % (sum(cards), total))

    # ---- [INIT] 初始监控 = 原始存档首点，回测标注静态存在 ----
    bf = s["backfilled"]
    for name in bf:
        orig = snap["combos"][name]["history"][0]["date"]
        body = seg.get(name, "")
        m = re.search(r'初始监控 ([\d-]+)', body)
        if not m or m.group(1) != orig:
            bad("INIT", "%s 初始监控 %s != 原始存档首点 %s" % (name, m.group(1) if m else None, orig))
        if "est-tag" not in body:
            bad("INIT", "%s 缺静态回测标注" % name)
    n_tag = html.count('class="est-tag"')
    if n_tag != len(bf):
        bad("INIT", "静态 est-tag 数 %d != 回测组合数 %d" % (n_tag, len(bf)))
    for name, x in by_name.items():
        if name in bf:
            continue
        orig = snap["combos"][name]["history"][0]["date"]
        m = re.search(r'初始监控 ([\d-]+)', seg.get(name, ""))
        if not m or m.group(1) != orig:
            bad("INIT", "%s 初始监控 != 原始存档首点" % name)
    return F


if __name__ == "__main__":
    r, s, perm, html, html_perm = build()
    F = audit(r, s, perm, html, html_perm)
    print("=== 正常审计 ===")
    if F:
        for f in F: print("  FAIL", f)
        print("RESULT: FAIL (%d)" % len(F))
    else:
        print("  RESULT: PASS (0 failures)")

    # ---- 故障注入：验证器必须能报红 ----
    print("=== 故障注入（可证伪） ===")
    def expect(tag, mutated, h_perm=None):
        f = audit(r, s, perm, mutated, h_perm or html_perm) if isinstance(mutated, str) else mutated
        hit = [x for x in f if x.startswith("[%s]" % tag)]
        print("  inject %-6s -> %s" % (tag, "RED (ok)" if hit else "STILL GREEN (BAD)"))
        return bool(hit)

    ok = True
    # 1) 把某组合走势末点改回旧值（模拟旧 bug）
    import copy
    s2 = copy.deepcopy(s)
    target_combo = "七曜" if "七曜" in s2["combos"] else next(iter(s2["combos"]))
    s2["combos"][target_combo]["history"][-1]["rate"] = s2["combos"][target_combo]["history"][-1]["rate"] + 0.5
    h2 = server.render_html(r, s2, {}, active="/")
    ok &= expect("TIP", h2)
    # 2) 事件列表砍掉 3 条（模拟旧 bug）——注入到永久组合页
    perm2 = copy.deepcopy(perm)
    perm2["all_events"] = perm2["all_events"][:-3]
    h3 = server._shell("本板块数据截至 " + perm2["end"],
                       p.render_block(perm2), p.CSS, active="/permanent")
    ok &= expect("EV", html, h3)
    # 3) 单位改回 %（模拟旧 bug）
    h4 = html.replace('<i>pp</i>', '<i>%</i>', 1)
    ok &= expect("UNIT", h4)
    # 4) 初始监控改回补齐窗口起点（模拟旧 bug）
    first_init = SNAP["combos"][target_combo]["history"][0]["date"]
    h5 = html.replace('初始监控 %s' % first_init, '初始监控 2020-01-01', 1)
    ok &= expect("INIT", h5)
    # 5) 顶部基准日改成其他日期（模拟抹平数字）
    bad_asof = perm["end"] if perm["end"] != s["updated_at"] else "2020-01-01"
    h6 = html.replace('组合数据截至 <b>%s</b>' % s["updated_at"],
                      '组合数据截至 <b>%s</b>' % bad_asof, 1)
    ok &= expect("ASOF", h6)
    print("=== 验证器自证 ===", "PASS" if ok and not F else "FAIL")
    sys.exit(0 if ok and not F else 1)
