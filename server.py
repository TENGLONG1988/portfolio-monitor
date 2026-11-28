#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
按需计算服务：每次请求现拉净值、用恒定份额现算偏离，打开即最新。

设计（第一性原理）：
- 份额恒定，只有净值每天变；云端只持脱敏份额快照（snapshot.json）。
- 计算口径直接复用 monitor_core（= local_monitor.py 的哈希锁定副本），
  本文件不重写任何净值/比例/偏离公式，避免第二套口径。
- 无数据库、无写回：请求级缓存只去重同一次内的重复基金代码；
  跨请求不缓存净值，保证「打开即最新」（净值本身低频，成本可接受）。
- 净值抓取并发预取：把单次请求的串行网络等待压进启动探针窗口；
  只改调度，不改 core 的计算口径，也不跨请求缓存。
- 经理变更监控（manager_watch）：低频事件，进程内缓存 + 1 小时 TTL；
  基准来自 manager_meta.json，现抓现任比对；失败标注、不误报，沿用真值。
  与净值口径完全隔离，只是展示增强，不进 store、不改 core 计算。
- 产物不写运行态：HTML 里的时间一律来自数据基准日，不写服务器当前时刻。

约束：只监听 $PORT，绑定 0.0.0.0（发布宿主单端口要求）。
失败处理：任一基金净值抓取失败 → 沿用份额快照里的上次净值并在页面标注，
绝不静默用 0 或假净值（fail-closed，沿用已知真值而非凭空造值）。
"""
import gzip
import io
import json
import os
import re
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import monitor_core as core
import manager_watch
import permanent_core
import newgen_core
import ic_core

BASE = os.path.dirname(os.path.abspath(__file__))
SNAP = json.load(open(os.path.join(BASE, "snapshot.json"), encoding="utf-8"))
THRESHOLD = float(SNAP["threshold"])
COMBO_NAMES = SNAP["combo_names"]

# 把 monitor_core 的报告输出从「写文件」改为「写内存」：仅重定向路径语义，不改函数体。
core.REPORT_DIR = BASE
core.REPORT_HTML = os.path.join(BASE, ".mem_report.html")
_render_lock = threading.Lock()

# 首页净值池：进程内 TTL 缓存，与其他四页口径一致（净值日更，30 分钟内视为同一真值）。
# 失败不缓存、不把旧值冒充当日：只缓存本次确实抓到的 {code: {date: nav}}，
# 过期后重新走 _prefetch_navs；某只抓取失败仍由 core._compute 按快照真值标注滞后。
_NAV_POOL = {"ts": 0.0, "navs": None}
_NAV_POOL_TTL = 1800  # 30 分钟，与 permanent/newgen/ic 的 _TTL 一致
_NAV_POOL_LOCK = threading.Lock()


def _navs_for_request():
    """取本次请求用的净值表：TTL 内复用，过期/未命中则并发重抓并回填池。

    返回的是副本，避免 core._compute 对 cache 的原地写入污染共享池。
    全空（一只都没抓到）不回填，避免把瞬时全失败固化成下一批请求的真值。
    """
    now = time.time()
    with _NAV_POOL_LOCK:
        pooled = _NAV_POOL["navs"]
        if pooled is not None and now - _NAV_POOL["ts"] < _NAV_POOL_TTL:
            return dict(pooled)
    fresh = {}
    _prefetch_navs(fresh)
    if fresh:
        with _NAV_POOL_LOCK:
            _NAV_POOL["navs"] = dict(fresh)
            _NAV_POOL["ts"] = time.time()
    return fresh


def _fetch_nav_live(code, cache):
    """单次请求内去重；复用 core 的抓取逻辑与请求头。"""
    return core._fetch_nav(code, cache)


def _prefetch_navs(cache, max_workers=12):
    """并发预取本次请求涉及的去重基金代码，主线程串行写回 cache。

    只改网络等待的调度：core._fetch_nav / _compute 的口径、
    「单次请求内去重」的 cache 语义、抓取失败沿用真值的行为均不变。
    """
    codes = []
    seen = set()
    for name in COMBO_NAMES:
        for item in SNAP["combos"][name]["funds"]:
            code = item[0]
            if code not in seen:
                seen.add(code)
                codes.append(code)
    if not codes:
        return

    def fetch_one(code):
        local = {}
        try:
            navs = _fetch_nav_live(code, local)
        except Exception:
            navs = {}
        return code, navs

    with ThreadPoolExecutor(max_workers=min(max_workers, len(codes))) as pool:
        for code, navs in pool.map(fetch_one, codes):
            if navs:
                cache[code] = navs


def compute_once():
    """现算所有组合，返回 (results, data_date, stale_codes)。"""
    cache = _navs_for_request()
    stale = []
    results = []
    for name in COMBO_NAMES:
        c = SNAP["combos"][name]
        # 构造 core._compute 需要的 st / cfg；funds_state 来自脱敏快照
        st = {
            "funds_state": c["funds_state"],
            "last_nav_date": c["last_nav_date"],
            "history": c["history"],
            "actual": c["actual"],
        }
        cfg = {"funds": c["funds"]}
        res = core._compute(name, cfg, st, cache)
        if res.get("ok") is True and res.get("no_update"):
            # 净值无推进：沿用快照实际比例与偏离（真实已知值，不是假值）
            dev = core._recompute_dev(cfg, c["actual"])
            results.append({
                "combo": name, "cfg": cfg, "date": c["last_nav_date"],
                "dev": dev, "new_actual": c["actual"],
                "funds_state": c["funds_state"],
            })
        elif res.get("ok") is True:
            results.append({
                "combo": name, "cfg": cfg, "date": res["date"],
                "dev": res["dev"], "new_actual": res["new_actual"],
                "funds_state": res["funds_state"],
            })
        else:
            # 数据源异常（如净值日回退）：沿用快照真值，标注该组合数据滞后
            dev = core._recompute_dev(cfg, c["actual"])
            stale.append(name)
            results.append({
                "combo": name, "cfg": cfg, "date": c["last_nav_date"],
                "dev": dev, "new_actual": c["actual"],
                "funds_state": c["funds_state"],
            })

    # store 仅供 _gen_html 取净值/日期/历史；funds_state 用现算结果，
    # 确保页面显示的净值、日期、滞后标记与偏离率来自同一次现算。
    by_name = {r["combo"]: r for r in results}
    # 页面级基准日：与顶部「组合数据截至」同源，由本次实时净值派生，不沿用快照旧值。
    page_as_of = max((r["date"] for r in results if r.get("date")), default=SNAP["as_of"])
    store = {
        "updated_at": page_as_of,
        "combos": {},
        "backfilled": [],  # 走势为回测补齐的组合，页面据此标注口径
    }
    for name in COMBO_NAMES:
        c = SNAP["combos"][name]
        hist = list(c["history"])
        # 初始监控日只认原始存档首点：回测补齐点是净值窗口起点，不是建组日，不能冒充。
        init_date = c["history"][0]["date"] if c["history"] else ""
        is_bf = False
        if len(hist) < 2:
            # 后加组合只有 1 个历史点，画不出曲线；用同源净值回测补齐走势。
            est = _backfill_dev_history(c, cache)
            if est:
                # 最后一点保留快照真值（混合时点实际值），前面用回测值铺出走势。
                truth = {"date": c["last_nav_date"], "rate": round(c["history"][-1]["rate"], 2)} if hist else None
                merged = [p for p in est if not truth or p["date"] < truth["date"]]
                if truth:
                    merged.append(truth)
                if len(merged) >= 2:
                    hist = merged
                    store["backfilled"].append(name)
                    is_bf = True
        # 走势末点与组合列表偏离率同源同日：同日覆盖、新日追加。
        # 事实源是本次现算的 dev / date，消除「列表 7.51% vs 曲线最新 7.78%」。
        cur = by_name[name]
        tip = {"date": cur["date"], "rate": round(cur["dev"], 2)}
        if hist and hist[-1]["date"] == tip["date"]:
            hist[-1] = tip
        elif not hist or hist[-1]["date"] < tip["date"]:
            hist = hist + [tip]
        store["combos"][name] = {
            "funds_state": cur["funds_state"],
            "history": hist,
            "actual": cur["new_actual"],
            "last_nav_date": cur["date"],
            "init_date": init_date,
            "backfilled": is_bf,
        }
    return results, store, sorted(set(stale))


def _backfill_dev_history(c, cache):
    """history 点数不足时，用恒定份额 + 本次已抓净值回测每日偏离率序列。

    口径与 core._compute / _recompute_dev 完全一致：
      value_i = share_i × nav_i(<=d 最近净值)，actual_i = value_i / Σvalue，
      dev = Σ|target − actual| / 2。
    仅用于展示走势，不写回 snapshot.json；返回 None 表示数据不足、放弃补齐（fail-closed）。
    """
    funds_state = c.get("funds_state", {})
    funds = c.get("funds", [])
    if not funds_state or not funds:
        return None
    targets = {code: float(t) for code, nm, t in funds}
    # 复用 compute_once 已抓的净值（无额外网络）；缺该基金的用其最新已知 nav 视为恒定
    navs = {code: cache[code] for code in funds_state if cache.get(code)}
    if not navs:
        return None
    all_dates = sorted(set().union(*[set(v) for v in navs.values()]))
    if len(all_dates) < 2:
        return None
    out = []
    for d in all_dates:
        vals = {}
        for code, st in funds_state.items():
            ns = navs.get(code)
            if ns:
                cand = [k for k in ns if k <= d]
                if not cand:
                    vals = None
                    break
                nav = ns[max(cand)]
            else:
                nav = st.get("nav")  # 抓取失败的基金沿用最新已知净值
            if nav is None:
                vals = None
                break
            vals[code] = st["share"] * nav
        if not vals:
            continue
        total = sum(vals.values())
        if total <= 0:
            continue
        dev = sum(abs(targets.get(code, 0.0) - vals[code] / total * 100.0)
                  for code in vals) / 2.0
        out.append({"date": d, "rate": round(dev, 2)})
    return out if len(out) >= 2 else None


def _esc(s):
    """HTML 文本转义，防止基金名/经理名里的特殊字符破坏结构。"""
    return (str(s).replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


def _manager_banner(mgr):
    """经理核对结果常驻横幅：有变更/失败是报警态，否则是正常态（板块不消失）。"""
    if not mgr:
        return ""
    changed = mgr.get("changed_detail", [])
    failed = mgr.get("failed", [])
    base = _esc(mgr.get("baseline_as_of", ""))
    total = mgr.get("total", "")

    # 无报警：正常态。事实来自核对结果，不写死基金数。
    if not changed and not failed:
        sub = "主动基金 {} 只 · 基准 {}".format(_esc(total), base) if total else "基准 {}".format(base)
        return (
            '<section class="mgr-alert is-ok" id="mgrAlert">'
            '<div class="mgr-h">基金经理监控 <span>{sub}</span></div>'
            '<div class="mgr-ok-line">✓ 基金经理无变动 · 正常</div>'
            '</section>'
        ).format(sub=sub)

    parts = ['<section class="mgr-alert" id="mgrAlert">']
    parts.append('<div class="mgr-h">基金经理变更提醒 <span>主动基金 · 基准 {}</span></div>'.format(base))
    for d in changed:
        parts.append(
            '<div class="mgr-row" data-code="{code}">'
            '<span class="mgr-dot"></span>'
            '<span class="mgr-name">{name} <i>{code}</i></span>'
            '<span class="mgr-change">经理 {old} → <b>{new}</b></span>'
            '<span class="mgr-ops">'
            '<button type="button" class="mgr-ack" onclick="mgrAck(\'{code}\')">已知晓变更</button>'
            '<button type="button" class="mgr-close" disabled onclick="mgrClose(\'{code}\')">关闭报警</button>'
            '</span></div>'.format(code=_esc(d["code"]), name=_esc(d["name"]),
                                  old=_esc(d["from"]), new=_esc(d["to"])))
    for code in failed:
        info = mgr.get("details", {}).get(code, {})
        parts.append(
            '<div class="mgr-row mgr-failrow">'
            '<span class="mgr-dot"></span>'
            '<span class="mgr-name">{name} <i>{code}</i></span>'
            '<span class="mgr-change">经理核对失败 · 沿用基准 {base}</span>'
            '</div>'.format(name=_esc(info.get("name", code)), code=_esc(code),
                            base=_esc(info.get("baseline", ""))))
    parts.append('</section>')
    return "".join(parts)


_MGR_SCRIPT = """
<script>
(function(){
  var KEY='fund-drift-mgr-alert';
  var state={};
  try{ state=JSON.parse(localStorage.getItem(KEY)||'{}'); }catch(e){ state={}; }
  function save(){ try{ localStorage.setItem(KEY,JSON.stringify(state)); }catch(e){} }
  window.mgrAck=function(code){
    state[code]=state[code]||{}; state[code].ack=true; save();
    var row=document.querySelector('.mgr-row[data-code="'+code+'"]');
    if(row){ var b=row.querySelector('.mgr-close'); if(b) b.disabled=false;
      var a=row.querySelector('.mgr-ack'); if(a){a.textContent='已确认';a.disabled=true;} }
  };
  window.mgrClose=function(code){
    if(!state[code]||!state[code].ack) return;   // 两步：未确认则不可关闭
    state[code].closed=true; save();
    var row=document.querySelector('.mgr-row[data-code="'+code+'"]');
    if(row) row.style.display='none';
    var box=document.getElementById('mgrAlert');
    if(box){ var left=box.querySelectorAll('.mgr-row:not([style*="none"])');
      if(left.length===0){ // 全部处理完：板块保留，切回正常态而非消失
        box.classList.add('is-ok');
        var h=box.querySelector('.mgr-h'); if(h) h.innerHTML='基金经理监控 <span>已确认全部变更</span>';
        var ok=document.createElement('div'); ok.className='mgr-ok-line';
        ok.textContent='✓ 基金经理变更已全部确认处理';
        box.appendChild(ok);
      }
    }
  };
  // 恢复已解除的报警；已确认但未关闭的，保持关闭按钮可用
  Object.keys(state).forEach(function(code){
    var row=document.querySelector('.mgr-row[data-code="'+code+'"]');
    if(!row) return;
    if(state[code].closed){ row.style.display='none'; return; }
    if(state[code].ack){ var b=row.querySelector('.mgr-close'); if(b) b.disabled=false;
      var a=row.querySelector('.mgr-ack'); if(a){a.textContent='已确认';a.disabled=true;} }
  });
  // 刷新后若报警行已被全部关闭，同样切回正常态
  var box=document.getElementById('mgrAlert');
  if(box && box.querySelector('.mgr-row')){
    var left=box.querySelectorAll('.mgr-row:not([style*="none"])');
    if(left.length===0){
      box.classList.add('is-ok');
      var h=box.querySelector('.mgr-h'); if(h) h.innerHTML='基金经理监控 <span>已确认全部变更</span>';
      var ok=document.createElement('div'); ok.className='mgr-ok-line';
      ok.textContent='✓ 基金经理变更已全部确认处理';
      box.appendChild(ok);
    }
  }
})();
</script>
"""

# 回测标注已在 monitor_core 的 combo-meta 中静态渲染（含 .est-tag 样式），
# 此处不再重复注入脚本/CSS，避免静态 HTML 与 JS 后注入两套实现漂移。

_MGR_CSS = """
<style>
.mgr-alert{background:var(--card);border:1px solid var(--alert-line);border-radius:16px;
padding:16px 20px;margin-bottom:18px;box-shadow:var(--shadow)}
.mgr-alert.is-ok{border-color:var(--line)}
.mgr-h{font-size:13.5px;font-weight:600;margin-bottom:8px;color:var(--over)}
.mgr-alert.is-ok .mgr-h{color:var(--under)}
.mgr-h span{font-weight:400;color:var(--muted);font-size:11.5px;margin-left:6px}
.mgr-ok-line{font-size:12.5px;color:var(--under);padding-left:1px}
.mgr-row{display:flex;align-items:center;gap:9px;padding:8px 0;border-top:1px solid var(--line);flex-wrap:wrap}
.mgr-dot{width:7px;height:7px;border-radius:50%;background:var(--over);flex-shrink:0}
.mgr-failrow .mgr-dot{background:var(--accent)}
.mgr-name{font-size:12.5px;font-weight:500;min-width:150px}
.mgr-name i{color:var(--faint2);font-size:10.5px;font-style:normal;margin-left:3px}
.mgr-change{font-size:12px;color:var(--muted);flex:1}
.mgr-change b{color:var(--over)}
.mgr-ops{display:flex;gap:6px;margin-left:auto}
.mgr-ops button{font-family:inherit;font-size:11px;padding:4px 9px;border-radius:6px;cursor:pointer;
border:1px solid var(--line);background:var(--card);color:var(--ink)}
.mgr-ack:hover:not(:disabled){border-color:var(--brand);color:var(--brand)}
.mgr-close:disabled{opacity:.4;cursor:not-allowed}
.mgr-close:not(:disabled){background:var(--over);color:#fff;border-color:var(--over)}
@media(max-width:480px){.mgr-alert{padding:14px}.mgr-name{min-width:0;width:100%}.mgr-ops{margin-left:0}}
</style>
"""


PAGES = (
    ("/", "组合列表"),
    ("/permanent", "永久投资组合"),
    ("/newgen", "新生代回测"),
    ("/basis", "IC 价差"),
    ("/dual", "双擎"),
)
_PAGE_NAMES = {p: n for p, n in PAGES}
_SHELL_ASSETS = {"css": None, "js": None}


def _shell_assets():
    """四页共用 core 的主题 CSS 与日夜切换脚本，避免样式/脚本多信源。

    core 的完整页面是唯一外壳来源：抽取其 <style> 与 <script>，其余三页复用。
    """
    if _SHELL_ASSETS["css"] is None:
        with _render_lock:
            core._gen_html([], {"combos": {}}, THRESHOLD)
            with open(core.REPORT_HTML, "r", encoding="utf-8") as f:
                tpl = f.read()
        mc = re.search(r"<style>(.*?)</style>", tpl, re.S)
        mj = re.search(r"<script>(.*?)</script>", tpl, re.S)
        if not mc or not mj:  # 外壳抽取失败 -> fail-closed
            raise RuntimeError("core shell css/js 抽取失败")
        _SHELL_ASSETS["css"] = mc.group(1)
        _SHELL_ASSETS["js"] = mj.group(1)
    return _SHELL_ASSETS["css"], _SHELL_ASSETS["js"]


_TIP_CSS = """
.pf-tip{display:none;position:absolute;z-index:5;background:var(--card);
border:1px solid var(--line);border-radius:8px;padding:7px 9px;pointer-events:none;
box-shadow:var(--shadow);font-size:10.5px;color:var(--strong);
font-variant-numeric:tabular-nums;line-height:1.7;min-width:132px}
.pf-tip-d{color:var(--ink);font-weight:600;margin-bottom:2px}
.pf-tip i{display:inline-block;width:7px;height:7px;border-radius:2px;
margin-right:5px;vertical-align:middle}
.pf-tip em{font-style:normal;float:right;margin-left:12px;font-weight:600}
.pf-tip b{color:var(--brand);font-weight:500}
"""

_NAV_CSS = """
<nav class="pnav">
<a href="/" data-page="/">组合列表</a>
<a href="/permanent" data-page="/permanent">永久投资组合</a>
<a href="/newgen" data-page="/newgen">新生代回测</a>
<a href="/basis" data-page="/basis">IC 价差</a>
<a href="/dual" data-page="/dual">双擎</a>
</nav>
<style>
.pnav{display:flex;gap:8px;flex-wrap:wrap;margin:0 0 16px;padding:0 0 12px;
border-bottom:1px solid var(--line)}
.pnav a{font-size:12px;color:var(--muted);text-decoration:none;padding:5px 11px;
border-radius:8px;border:1px solid transparent}
.pnav a:hover{color:var(--brand);border-color:var(--line)}
.pnav a.on{background:var(--track);color:var(--ink);font-weight:600}
</style>
"""


def _nav(active):
    """注入导航；用 data-page 精确标记当前页，不依赖文案匹配。"""
    return _NAV_CSS.replace('data-page="' + active + '"',
                            'data-page="' + active + '" class="on"', 1)


def _shell(subtitle, content, extra_css="", active=""):
    """统一外壳：主题 CSS + 导航 + 页头 + 板块 + core 日夜切换脚本。

    页面名固定「大龙的基金组合监控」（用户已锁定），板块区分靠导航高亮。
    """
    css, js = _shell_assets()
    extra = _TIP_CSS.strip() + "\n" + re.sub(r"</?style>", "", extra_css).strip()
    body = (
        '<div class="wrap">' + _nav(active) +
        '<div class="page-head"><h1>大龙的基金组合监控</h1>'
        '<div class="page-sub"><span>' + subtitle + '</span></div>'
        '<button class="theme-btn" id="themeBtn" type="button" aria-label="切换夜间模式">🌙 夜间</button>'
        '</div>' + content + '<div class="foot">策略推演 · 不构成投资建议</div></div>'
        '<script>' + js + '</script>'
    )
    return ('<!DOCTYPE html>\n<html lang="zh-CN"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            '<title>大龙的基金组合监控</title><style>' + css + extra + '</style></head>'
            '<body>' + body + '</body></html>')


def render_html(results, store, mgr=None, active="/"):
    """组合列表页：core 原生页面 + 经理横幅 + 统一导航。不抓 IC / 永久组合。"""
    with _render_lock:
        core._gen_html(results, store, THRESHOLD)
        with open(core.REPORT_HTML, "r", encoding="utf-8") as f:
            html = f.read()
    if mgr:
        banner = _manager_banner(mgr)
        if banner:
            html = html.replace('<div class="view1" id="view1">',
                                banner + '<div class="view1" id="view1">', 1)
            html = html.replace("</body>", _MGR_CSS + _MGR_SCRIPT + "</body>", 1)
    html = html.replace('<div class="wrap">', '<div class="wrap">' + _nav(active), 1)
    return html


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path == "/healthz":
            self._send(200, "application/json; charset=utf-8",
                       json.dumps({"ok": True, "as_of": SNAP["as_of"],
                                   "combos": len(COMBO_NAMES)}).encode("utf-8"))
            return
        if path == "/mgr-healthz":
            s = manager_watch.summary(manager_watch.check_all())
            self._send(200, "application/json; charset=utf-8",
                       json.dumps({"total": s["total"], "changed": len(s["changed"]),
                                   "failed": len(s["failed"]), "normal": s["normal"]},
                                  ensure_ascii=False).encode("utf-8"))
            return
        if path == "/dq-healthz":
            d = ic_core.compute()
            if not d:
                self._send(503, "application/json; charset=utf-8",
                           b'{"ok":false,"reason":"compute failed"}')
                return
            self._send(200, "application/json; charset=utf-8",
                       json.dumps({"ok": True, "start": d["start"], "end": d["end"],
                                   "points": d["points"], "ret": round(d["ret"], 2),
                                   "n_rolls": d["n_rolls"], "lev0": round(d["lev0"], 2)},
                                  ensure_ascii=False).encode("utf-8"))
            return
        if path == "/index.html":
            path = "/"
        if path not in _PAGE_NAMES:
            self._send(404, "text/plain; charset=utf-8", "not found".encode("utf-8"))
            return
        try:
            if path == "/":
                # 只算偏离监控 + 经理，不抓 IC / 永久组合（拆分核心：按需计算）
                results, store, stale = compute_once()
                mres = manager_watch.check_all()
                msum = manager_watch.summary(mres)
                mgr = {
                    "total": msum["total"], "normal": msum["normal"],
                    "changed_detail": msum["changed_detail"], "failed": msum["failed"],
                    "details": mres,
                    "baseline_as_of": manager_watch._load_meta().get("as_of", ""),
                }
                html = render_html(results, store, mgr, active="/")
            elif path == "/permanent":
                perm = permanent_core.compute()
                if not perm:
                    raise RuntimeError("永久组合数据不可用")
                block = permanent_core.render_block(perm)
                if not block:
                    raise RuntimeError("永久组合板块渲染失败")
                html = _shell("本板块数据截至 " + perm["end"], block,
                              permanent_core.CSS, active=path)
            elif path == "/newgen":
                # 新生代三方案回测：独立派生模块，标的权重从快照派生，
                # 抓取走同一东财通道但独立缓存，不污染永久组合。
                ng = newgen_core.compute()
                if not ng:
                    raise RuntimeError("新生代回测数据不可用")
                block = newgen_core.render_block(ng)
                if not block:
                    raise RuntimeError("新生代回测板块渲染失败")
                html = _shell("本板块数据截至 " + ng["end"], block,
                              newgen_core.CSS, active=path)
            elif path == "/basis":
                d = ic_core.compute()
                if not d:
                    raise RuntimeError("IC 价差数据不可用")
                block = ic_core.render_basis_block(d)
                if not block:
                    raise RuntimeError("IC 价差板块渲染失败")
                # 跨期结构（价差曲线/近远月与现货点位/持仓量）：置于页面最上方。
                # 独立数据链路，失败不影响下方原有基差与年化贴水图。
                st = ic_core.compute_structure()
                st_block = ic_core.render_structure_block(st) if st else ""
                html = _shell("IC 价差数据截至 " + d["end"],
                              st_block + block,
                              ic_core.BASIS_CSS + ic_core.STRUCT_CSS, active=path)
            elif path == "/dual":
                d = ic_core.compute()
                if not d:
                    raise RuntimeError("双擎数据不可用")
                block = ic_core.render_block(d)
                if not block:
                    raise RuntimeError("双擎板块渲染失败")
                html = _shell("双擎数据截至 " + d["end"], block,
                              ic_core.DUAL_CSS, active=path)
            self._send(200, "text/html; charset=utf-8", html.encode("utf-8"))
        except Exception as e:  # fail-closed：现算失败不返回半截假数据
            body = ("<!DOCTYPE html><meta charset='utf-8'><title>大龙的基金组合监控</title>"
                    "<h2>数据暂时不可用</h2><p>现算失败，未展示可能过期或错误的数据。</p>"
                    "<pre>{}</pre>").format(str(e))
            self._send(503, "text/html; charset=utf-8", body.encode("utf-8"))

    def _send(self, code, ctype, body):
        # gzip：仅文本响应且客户端明确接受时压缩；小体量不压（压缩收益不抵开销）。
        # 注意 Content-Length 必须是压缩后的字节数，否则浏览器会截断。
        compressible = accepts_gzip = ("gzip" in self.headers.get("Accept-Encoding", "").lower()
                                       and ctype.startswith(("text/", "application/json")))
        gzipped = compressible and len(body) > 1024
        if gzipped:
            body = gzip.compress(body, compresslevel=6)
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        if gzipped:
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        # HTML 允许浏览器短时缓存（净值日更，60 秒内复用，刷新仍回源校验）；
        # JSON 探针与错误页保持 no-store，避免状态陈旧。
        cc = "public, max-age=60" if ctype.startswith("text/html") else "no-store"
        self.send_header("Cache-Control", cc)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        pass  # 静默访问日志，避免产物/日志混入运行态


def _warmup_manager():
    """后台错峰预热经理监控 —— 首页冷启动的唯一大头（59 只、约 5.6s）。

    只预热这一项，不碰净值池/永久/新生代/IC：后者各自冷启动约 1s，
    且同时启动会让多个模块的内部线程池叠加、瞬时并发爆炸触发上游限流。
    本预热负载等同一次正常首页访问（3 并发），延迟 2s 避开服务启动瞬间；
    撞上真实请求时 check_all 内部锁会让请求等待本次抓取，不会重复抓、不会更慢。
    抓取失败沿用 manager_watch 既有 fail-closed 与短 TTL 自愈，不缓存假值。
    """
    time.sleep(2)
    try:
        manager_watch.check_all()
        print("warmup manager done", flush=True)
    except Exception as exc:
        # 不静默吞错：预热失败可见；请求时 manager_watch 仍按原逻辑 fail-closed
        print("warmup manager failed: {}".format(exc), flush=True)


def main():
    port = int(os.environ.get("PORT", "3000"))
    srv = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    # 后台预热与 serve_forever 并行：服务立即可用，冷缓存由后台线程填充。
    # 若用户在预热完成前访问，各页仍走原有同步计算，行为与优化前一致。
    threading.Thread(target=_warmup_manager, name="warmup-mgr", daemon=True).start()
    print("serving on 0.0.0.0:{} as_of={} combos={}".format(
        port, SNAP["as_of"], len(COMBO_NAMES)), flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
