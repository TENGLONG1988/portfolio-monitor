#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""按需计算 Web 服务（零第三方依赖、单端口、Singleflight 防惊群）。

核心设计（第一性原理）：
- 组合列表 `/`：按恒定份额现拉东财净值反推偏离率；Singleflight TTL 净值池防并发惊群；
  单只/单组合异常沿用快照已知真值并在页面顶部显式标注滞后。
- 经理监控：进程内 TTL + 60 秒失败项定向自愈；基准来自 manager_meta.json。
- 永久投资组合 `/permanent`、新生代回测 `/newgen`：独立增量缓存，共用 PMChart 图表内核。
- IC 价差 `/basis`：完全解耦自 basis_core，不依赖永久组合 ETF 链路。
- 滚期指 `/dual`：IC/IF/IH/IM 四品种同步换月对比，保留 /dual 路由以维持既有链接稳定。
- 美元债久期 `/usd-bond`：基金经理观点 × 重仓券剩余期限代理，事实源为本地报告快照，按需计算不外链。
- 零运行态写盘：首页渲染纯内存完成（不再写 .mem_report.html）；HTML 时间一律来自数据基准日。
- 严格 HTTP 语义：仅 200 HTML 带 60s 缓存，503 错误页与 JSON 探针一律 Cache-Control: no-store。
"""
import base64
import datetime
import gzip
import hashlib
import hmac
import html as _html
import json
import logging
import math
import os
import re
import signal
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, HTTPServer

import basis_core
import chart_core
import combo_backtest_core
import iv_momentum_core
import manager_watch
import monitor_core as core
import newgen_core
import ops_center
import permanent_core
import roll_futures_core
from cache_io import TTLCache, atomic_write_bytes, atomic_write_json, circuit_breaker_status, data_path, parse_int_env, read_json, resolve_snapshot_path

BASE = os.path.dirname(os.path.abspath(__file__))
_CN_TZ = datetime.timezone(datetime.timedelta(hours=8))

_LOG_LEVEL = getattr(logging, os.environ.get("LOG_LEVEL", "INFO").upper(), logging.INFO)
_logger = logging.getLogger("portfolio_monitor")
if not _logger.handlers:
    _handler = logging.StreamHandler(sys.stdout)
    _handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    _logger.addHandler(_handler)
_logger.setLevel(_LOG_LEVEL)
_logger.propagate = False

_SNAP_PATH, _USING_SAMPLE_SNAPSHOT = resolve_snapshot_path(BASE)
if os.path.exists(_SNAP_PATH):
    with open(_SNAP_PATH, encoding="utf-8") as _f:
        SNAP = json.load(_f)
    THRESHOLD = float(SNAP["threshold"])
    COMBO_NAMES = SNAP["combo_names"]
else:
    SNAP = None
    THRESHOLD = 10.0
    COMBO_NAMES = []

_NAV_POOL_TTL = 1800
_NAV_POOL = TTLCache(ttl=_NAV_POOL_TTL)
_SHELL_LOCK = threading.Lock()
_SHELL_ASSETS = {"css": None, "js": None}


def _fetch_nav_live(code, cache):
    """单次请求内去重；复用 core 的 HTTPS 抓取逻辑与重试机制。"""
    return core._fetch_nav(code, cache)


def _prefetch_navs(cache, max_workers=12):
    """并发预取全部去重基金代码，主线程串行写回 cache。"""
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


def _navs_for_request():
    """Singleflight 净值池：并发冷启动仅放行一个线程抓取，全空不写入缓存。"""
    def _load():
        fresh = {}
        _prefetch_navs(fresh)
        return fresh or None

    pooled = _NAV_POOL.get_or_compute(_load)
    return dict(pooled) if pooled else {}


def compute_once():
    """现算所有组合，返回 (results, store, stale_combos)。"""
    if SNAP is None:
        raise RuntimeError("snapshot.json 缺失，无法计算组合偏离率")
    cache = _navs_for_request()
    stale = []
    results = []
    for name in COMBO_NAMES:
        c = SNAP["combos"][name]
        st = {
            "funds_state": c["funds_state"],
            "last_nav_date": c["last_nav_date"],
            "history": c["history"],
            "actual": c["actual"],
        }
        cfg = {"funds": c["funds"]}
        res = core._compute(name, cfg, st, cache)
        if res.get("ok") is True and res.get("no_update"):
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
            dev = core._recompute_dev(cfg, c["actual"])
            stale.append(name)
            results.append({
                "combo": name, "cfg": cfg, "date": c["last_nav_date"],
                "dev": dev, "new_actual": c["actual"],
                "funds_state": c["funds_state"],
            })

    by_name = {r["combo"]: r for r in results}
    page_as_of = max((r["date"] for r in results if r.get("date")), default=SNAP["as_of"])
    store = {
        "updated_at": page_as_of,
        "combos": {},
        "backfilled": [],
    }
    for name in COMBO_NAMES:
        c = SNAP["combos"][name]
        hist = list(c["history"])
        init_date = c["history"][0]["date"] if c["history"] else ""
        is_bf = False
        if len(hist) < 2:
            est = _backfill_dev_history(c, cache)
            if est:
                truth = {"date": c["last_nav_date"], "rate": round(c["history"][-1]["rate"], 2)} if hist else None
                merged = [p for p in est if not truth or p["date"] < truth["date"]]
                if truth:
                    merged.append(truth)
                if len(merged) >= 2:
                    hist = merged
                    store["backfilled"].append(name)
                    is_bf = True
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


def _compute_from_snap():
    """纯内存从 snapshot.json 构造首屏真值（0 网络请求），供冷启动瞬时出屏。"""
    if SNAP is None:
        return [], {"combos": {}, "updated_at": ""}, []
    results = []
    store = {"updated_at": SNAP.get("as_of", ""), "combos": {}, "backfilled": []}
    for name in COMBO_NAMES:
        c = SNAP["combos"][name]
        cfg = {"funds": c["funds"]}
        dev = core._recompute_dev(cfg, c["actual"])
        last_d = c.get("last_nav_date", SNAP.get("as_of", ""))
        results.append({
            "combo": name, "cfg": cfg, "date": last_d,
            "dev": dev, "new_actual": c["actual"],
            "funds_state": c["funds_state"],
        })
        hist = list(c.get("history") or [])
        init_date = hist[0]["date"] if hist else ""
        store["combos"][name] = {
            "funds_state": c["funds_state"],
            "history": hist,
            "actual": c["actual"],
            "last_nav_date": last_d,
            "init_date": init_date,
            "backfilled": False,
        }
    return results, store, []


def _backfill_dev_history(c, cache):
    """history 点数不足时，用恒定份额 + 本次已抓净值回测每日偏离率序列。"""
    funds_state = c.get("funds_state", {})
    funds = c.get("funds", [])
    if not funds_state or not funds:
        return None
    targets = {code: float(t) for code, nm, t in funds}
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
                nav = 1.0 if code in core.NAV_FIXED_ONE else ns[max(cand)]
            else:
                nav = st.get("nav")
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
    return _html.escape(str(s), quote=True)


def _stale_banner(stale):
    """净值抓取部分失败/回退时显式告警，绝不静默隐瞒数据滞后。"""
    if not stale:
        return ""
    names = "、".join(_esc(x) for x in stale)
    return (
        '<section class="mgr-alert" id="staleAlert">'
        '<div class="mgr-h">净值数据滞后提示 <span>已沿用快照已知真值</span></div>'
        '<div class="mgr-change">以下组合本次未能拉取最新净值（已保留快照真值，未伪造数据）：<b>{}</b></div>'
        '</section>'
    ).format(names)


def _manager_banner(mgr):
    if not mgr:
        return ""
    changed = mgr.get("changed_detail", [])
    failed = mgr.get("failed", [])
    base = _esc(mgr.get("baseline_as_of", ""))
    total = mgr.get("total", "")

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
  function save(){ try{ localStorage.setItem(KEY,JSON.stringify(state)); }catch(e){ void e; } }
  window.mgrAck=function(code){
    state[code]=state[code]||{}; state[code].ack=true; save();
    var row=document.querySelector('.mgr-row[data-code="'+code+'"]');
    if(row){ var b=row.querySelector('.mgr-close'); if(b) b.disabled=false;
      var a=row.querySelector('.mgr-ack'); if(a){a.textContent='已确认';a.disabled=true;} }
  };
  window.mgrClose=function(code){
    if(!state[code]||!state[code].ack) return;
    state[code].closed=true; save();
    var row=document.querySelector('.mgr-row[data-code="'+code+'"]');
    if(row) row.style.display='none';
    var box=document.getElementById('mgrAlert');
    if(box){ var left=box.querySelectorAll('.mgr-row:not([style*="none"])');
      if(left.length===0){
        box.classList.add('is-ok');
        var h=box.querySelector('.mgr-h'); if(h) h.innerHTML='基金经理监控 <span>已确认全部变更</span>';
        var ok=document.createElement('div'); ok.className='mgr-ok-line';
        ok.textContent='✓ 基金经理变更已全部确认处理';
        box.appendChild(ok);
      }
    }
  };
  Object.keys(state).forEach(function(code){
    var row=document.querySelector('.mgr-row[data-code="'+code+'"]');
    if(!row) return;
    if(state[code].closed){ row.style.display='none'; return; }
    if(state[code].ack){ var b=row.querySelector('.mgr-close'); if(b) b.disabled=false;
      var a=row.querySelector('.mgr-ack'); if(a){a.textContent='已确认';a.disabled=true;} }
  });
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

_MGR_CSS = """
<style>
.mgr-alert{background:var(--card);border:1px solid var(--alert-line);border-left:3.5px solid var(--over);border-radius:8px;
padding:14px 18px;margin-bottom:14px;box-shadow:var(--shadow)}
.mgr-alert.is-ok{border-color:var(--line);border-left:3.5px solid var(--under);
display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:8px;padding:12px 18px}
.mgr-h{font-size:var(--text-body);font-weight:650;margin-bottom:8px;color:var(--over)}
.mgr-alert.is-ok .mgr-h{color:var(--ink);margin-bottom:0}
.mgr-h span{font-weight:400;color:var(--muted);font-size:var(--text-sm);margin-left:8px;font-variant-numeric:tabular-nums}
.mgr-ok-line{font-size:var(--text-sm);font-weight:600;color:var(--under);background:var(--soft-ok);padding:3px 10px;border-radius:5px}
.mgr-row{display:flex;align-items:center;gap:10px;padding:9px 0;border-top:1px solid var(--line);flex-wrap:wrap}
.mgr-dot{width:7px;height:7px;border-radius:2px;background:var(--over);flex-shrink:0}
.mgr-failrow .mgr-dot{background:var(--accent)}
.mgr-name{font-size:var(--text-body);font-weight:600;min-width:165px;color:var(--ink)}
.mgr-name i{color:var(--muted);font:600 var(--text-sm)/1 var(--num);font-style:normal;background:var(--surface-2);padding:2px 6px;border-radius:4px;margin-left:5px}
.mgr-change{font-size:var(--text-sm);color:var(--muted);flex:1}
.mgr-change b{color:var(--over);font-weight:700}
.mgr-ops{display:flex;gap:8px;margin-left:auto}
.mgr-ops button{font-family:inherit;font-size:var(--text-sm);font-weight:580;padding:5px 12px;border-radius:5px;cursor:pointer;
border:1px solid var(--line-strong);background:var(--surface);color:var(--ink);
transition:color .16s var(--ease),border-color .16s var(--ease),background-color .16s var(--ease)}
.mgr-ack:hover:not(:disabled){border-color:var(--futu);color:var(--futu);background:var(--futu-soft)}
.mgr-close:disabled{opacity:.38;cursor:not-allowed}
.mgr-close:not(:disabled){background:var(--over);color:#fff;border-color:var(--over)}
@media(max-width:520px){.mgr-alert{padding:12px 14px}.mgr-name{min-width:0;width:100%}.mgr-ops{margin-left:0}}
</style>
"""

PAGES = (
    ("/", "组合监控"),
    ("/permanent", "永久投资组合"),
    ("/usd-bond", "美元债久期"),
    ("/basis", "IC 价差"),
    ("/dual", "滚期指"),
    ("/dividend", "红利"),
    ("/regime", "红利增强"),
    ("/perm-regime", "永久增强"),
    ("/gold-macro", "黄金宏观"),
)
_PAGE_NAMES = {p: n for p, n in PAGES}


def _shell_assets():
    """八页共用 core 的主题 CSS 与日夜切换脚本（纯内存抽取，零磁盘 I/O）。"""
    with _SHELL_LOCK:
        if _SHELL_ASSETS["css"] is None:
            tpl = core._gen_html([], {"combos": {}}, THRESHOLD, write_file=False)
            mc = re.search(r"<style>(.*?)</style>", tpl, re.S)
            mj = re.search(r"<script>(.*?)</script>", tpl, re.S)
            if not mc or not mj:
                raise RuntimeError("core shell css/js 抽取失败")
            _SHELL_ASSETS["css"] = mc.group(1)
            _SHELL_ASSETS["js"] = mj.group(1)
        return _SHELL_ASSETS["css"], _SHELL_ASSETS["js"]


_TIP_CSS = """
.pf-tip{display:none;position:absolute;z-index:20;background:var(--glass);
border:1px solid var(--line-strong);border-top:2px solid var(--futu);border-radius:8px;padding:9px 12px;pointer-events:none;
box-shadow:var(--shadow-lg);font-size:var(--text-sm);color:var(--strong);
font-variant-numeric:tabular-nums;line-height:1.65;min-width:186px;max-width:calc(100% - 16px)}
.pf-tip>div{display:flex;align-items:center;gap:6px;white-space:nowrap}
.pf-tip>div.pf-tip-d{display:block;color:var(--ink);font:700 var(--text-sm)/1.35 var(--num);margin-bottom:5px;padding-bottom:5px;border-bottom:1px solid var(--line)}
.pf-tip i{display:inline-block;width:8px;height:8px;border-radius:2px;flex-shrink:0}
.pf-tip em{font:700 var(--text-sm)/1.65 var(--num);font-style:normal;margin-left:auto;padding-left:14px;color:var(--ink)}
.pf-tip b{color:var(--futu);font-weight:650}
"""

_NAV_CSS = """
<nav class="pnav" aria-label="页面导航">
<a href="/" data-page="/">组合监控</a>
<a href="/permanent" data-page="/permanent">永久投资组合</a>
<a href="/usd-bond" data-page="/usd-bond">美元债久期</a>
<a href="/basis" data-page="/basis">IC 价差</a>
<a href="/dual" data-page="/dual">滚期指</a>
<a href="/dividend" data-page="/dividend">红利</a>
<a href="/regime" data-page="/regime">红利增强</a>
<a href="/perm-regime" data-page="/perm-regime">永久增强</a>
<a href="/gold-macro" data-page="/gold-macro">黄金宏观</a>
</nav>
<style>
.pnav{display:inline-flex;align-items:stretch;gap:2px;flex-wrap:nowrap;align-self:stretch}
.pnav a{display:inline-flex;align-items:center;justify-content:center;font-size:var(--text-body);color:var(--muted);
text-decoration:none;padding:15px 13px;transition:color .18s var(--ease);font-weight:550;white-space:nowrap;position:relative}
.pnav a:hover{color:var(--ink)}
.pnav a.on{color:var(--futu);font-weight:680}
.pnav a.on::after{content:"";position:absolute;left:12px;right:12px;bottom:0;height:2.5px;border-radius:3px 3px 0 0;background:var(--futu)}
@media(max-width:960px){.pnav{display:flex;width:100%;order:3;border-top:1px solid var(--line);overflow-x:auto;scrollbar-width:none;-webkit-overflow-scrolling:touch}
.pnav::-webkit-scrollbar{display:none}.pnav a{flex:0 0 auto;padding:11px 12px;font-size:var(--text-sm)}.pnav a.on::after{left:10px;right:10px}}
</style>
<script>(function(){if(!window.fetch)return;var seen={},cur=location.pathname||'/';function pre(u){if(!u||u===cur||seen[u])return;seen[u]=1;try{fetch(u,{credentials:'same-origin',priority:'low'}).catch(function(e){void e;});}catch(e){void e;}}var links=document.querySelectorAll('.pnav a[href]');Array.prototype.forEach.call(links,function(a){var u=a.getAttribute('href');a.addEventListener('pointerenter',function(){pre(u);},{once:true,passive:true});a.addEventListener('touchstart',function(){pre(u);},{once:true,passive:true});});var idle=window.requestIdleCallback||function(cb){return setTimeout(cb,900);};idle(function(){var i=0;(function step(){if(i>=links.length)return;pre(links[i++].getAttribute('href'));setTimeout(step,260);})();});})();</script>
"""


def _nav(active):
    return _NAV_CSS.replace('data-page="' + active + '"',
                            'data-page="' + active + '" class="on"', 1)


_BRAND_MARK = '<span class="brand-mark" aria-label="大龙监控标识">DL</span>'


def _shell(subtitle, content, extra_css="", active=""):
    """统一外壳：毛玻璃顶栏 + 悬浮分段胶囊导航 + 共享图表内核 + 板块 + 日夜切换。"""
    css, js = _shell_assets()
    extra = _TIP_CSS.strip() + "\n" + re.sub(r"</?style>", "", extra_css).strip()
    body = (
        '<script>' + chart_core.CHART_CORE_JS + '</script>'
        '<div class="wrap">'
        '<div class="topbar"><div class="topbar-in">'
        '<div class="brand-box">' + _BRAND_MARK +
        '<div><h1>大龙的基金组合监控</h1>'
        '<div class="brand-slogan">做一个没有感情的执行机器。</div>'
        '</div></div>'
        + _nav(active) +
        '<button class="theme-btn" id="themeBtn" type="button" aria-label="切换夜间模式">🌙 夜间</button>'
        '</div></div>'
        '<div class="status-bar"><span><i class="live-dot"></i>' + _esc(subtitle) + '</span></div>'
        + content +
        '<div class="foot">策略推演 · 公开数据派生 · 不构成投资建议</div></div>'
        '<script>' + js + '</script>'
    )
    return ('<!DOCTYPE html>\n<html lang="zh-CN"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            '<title>大龙的基金组合监控</title><style>' + css + extra + '</style></head>'
            '<body>' + body + '</body></html>')


_OPS_ERRORS = {}
_OPS_ERR_LOCK = threading.Lock()


def ops_errors_status():
    with _OPS_ERR_LOCK:
        return dict(_OPS_ERRORS)


def _safe_call(fn, name=None):
    key = name or getattr(fn, "__name__", "unknown")
    try:
        res = fn()
        with _OPS_ERR_LOCK:
            _OPS_ERRORS.pop(key, None)
        return res
    except Exception as exc:
        _logger.warning("ops module failed name=%s err=%s", key, exc)
        with _OPS_ERR_LOCK:
            _OPS_ERRORS[key] = {"error": str(exc), "ts": round(time.time(), 1)}
        return None


def _collect_ops(results, mgr, cached_only=False, include_slow=True):
    """并发汇总全站各监控模块的操作指令（单模块异常降级；cached_only 供冷启动极速首屏）。"""
    def _load_div():
        import dividend_core as dv
        if cached_only or not include_slow:
            return dv._CACHE.peek()
        return dv.compute()

    def _load_ubd():
        import usd_bond_duration_core as ubd
        return ubd.compute()

    def _load_pr():
        import perm_regime_core as pr
        if cached_only or not include_slow:
            return pr._CACHE.peek()
        return pr.compute()

    def _load_dr():
        import regime_switch_core as rs
        if cached_only or not include_slow:
            return rs._CACHE.peek()
        return rs.compute()

    def _load_gm():
        import gold_macro_core as gm
        if cached_only:
            return gm._CACHE.peek()
        return gm.compute()

    if cached_only:
        res = {
            "rf": roll_futures_core._CACHE.peek(),
            "perm": permanent_core._CACHE.peek(),
            "iv": iv_momentum_core._CACHE.peek() if hasattr(iv_momentum_core, "_CACHE") else None,
            "div": _safe_call(_load_div, "div"),
            "ubd": _safe_call(_load_ubd, "ubd"),
            "pr": _safe_call(_load_pr, "pr"),
            "dr": _safe_call(_load_dr, "dr"),
            "gm": _safe_call(_load_gm, "gm"),
        }
    else:
        tasks = {
            "rf": (roll_futures_core._CACHE.peek if not include_slow else roll_futures_core.compute),
            "perm": (permanent_core._CACHE.peek if not include_slow else permanent_core.compute),
            "iv": (iv_momentum_core._CACHE.peek if (not include_slow and hasattr(iv_momentum_core, "_CACHE"))
                   else iv_momentum_core.compute),
            "div": _load_div,
            "ubd": _load_ubd,
            "pr": _load_pr,
            "dr": _load_dr,
            "gm": _load_gm,
        }
        res = {}
        with ThreadPoolExecutor(max_workers=len(tasks)) as ex:
            futs = {k: ex.submit(_safe_call, fn, k) for k, fn in tasks.items()}
            for k, fut in futs.items():
                res[k] = fut.result()
    return ops_center.build_ops(
        results=results, threshold=THRESHOLD, mgr=mgr,
        rf=res["rf"], perm=res["perm"], iv_series=res["iv"],
        div=res["div"], ubd=res["ubd"], perm_regime=res["pr"], dividend_enhance=res["dr"],
        gold_macro=res["gm"],
    )


def render_html(results, store, mgr=None, active="/", stale=None, ng=None, ops=None, combo_bt=None):
    """组合监控页（纯内存渲染）：全站操作指令汇总 + 组合偏离排行（含各组合净值曲线与调仓记录）+ 底部新生代三方案回测。"""
    html = core._gen_html(results, store, THRESHOLD, write_file=False, combo_bt=combo_bt)
    banners = []
    extra_tail = []
    if stale:
        banners.append(_stale_banner(stale))
        extra_tail.append(_MGR_CSS)
    if ops is not None:
        b = ops_center.render_banner(ops)
        if b:
            banners.append(b)
            extra_tail.append(ops_center.OPS_CSS + ops_center.OPS_JS)
    elif mgr:
        b = _manager_banner(mgr)
        if b:
            banners.append(b)
            if _MGR_CSS not in extra_tail:
                extra_tail.append(_MGR_CSS)
            extra_tail.append(_MGR_SCRIPT)
    if banners:
        html = html.replace('<div class="view1" id="view1">',
                            "".join(banners) + '<div class="view1" id="view1">', 1)
        html = html.replace("</body>", "".join(extra_tail) + "</body>", 1)
    if ng:
        ng_block = newgen_core.render_block(ng)
        if ng_block:
            html = html.replace("</head>", "<style>" + newgen_core.CSS + "</style></head>", 1)
            chart_tag = "" if "window.PMChart" in html else ('<script>' + chart_core.CHART_CORE_JS + '</script>')
            html = html.replace(
                '<div class="foot">',
                chart_tag +
                '<div id="newgen" style="margin-top:20px">' + ng_block + '</div>'
                '<div class="foot">',
                1,
            )
    # 将胶囊导航嵌入顶栏（品牌与日夜按钮之间），与其他页面完全一致
    html = html.replace('<button class="theme-btn"', _nav(active) + '<button class="theme-btn"', 1)
    return html


_PAGE_TTL = 300
_PAGE_CACHES = {p: TTLCache(ttl=_PAGE_TTL) for p in _PAGE_NAMES}
_PAGE_CACHE_DIR = data_path(".page_cache", base_dir=BASE)


_RENDER_DATA_FILES = (
    "usd_bond_views.json",
    "usd_bond_holdings_raw.json",
    "usd_bond_fund_universe.json",
    "manager_meta.json",
    ".iv_signals_raw.json",
    "dividend_st_events.json",
    "dividend_stock_universe.json",
)


def _render_rev():
    """由全部根目录源码与静态入库数据文件派生快照指纹：代码或数据一变，旧磁盘快照自动失效。"""
    h = hashlib.sha256()
    targets = [n for n in sorted(os.listdir(BASE)) if n.endswith(".py")]
    for dn in _RENDER_DATA_FILES:
        if os.path.exists(os.path.join(BASE, dn)):
            targets.append(dn)
    for name in targets:
        h.update(name.encode("utf-8") + b"\0")
        try:
            with open(os.path.join(BASE, name), "rb") as f:
                h.update(f.read())
        except OSError:
            h.update(b"<unreadable>")
    return h.hexdigest()[:16]


_PAGE_REV = _render_rev()
_PAGE_SLUGS = {
    "/": "index",
    "/permanent": "permanent",
    "/usd-bond": "usd-bond",
    "/basis": "basis",
    "/dual": "dual",
    "/dividend": "dividend",
    "/regime": "regime",
    "/perm-regime": "perm-regime",
    "/gold-macro": "gold-macro",
}


def _make_etag(raw):
    return 'W/"' + hashlib.sha256(raw).hexdigest()[:16] + '"'


def _persist_page(path, raw, gz, etag):
    """原子持久化预压缩页面快照到磁盘，让容器重启冷启动首字节 < 5ms。"""
    slug = _PAGE_SLUGS.get(path)
    if not slug:
        return
    base = os.path.join(_PAGE_CACHE_DIR, slug)
    atomic_write_bytes(base + ".html", raw)
    if gz is not None:
        atomic_write_bytes(base + ".html.gz", gz)
    atomic_write_json(base + ".meta.json", {"etag": etag, "ts": time.time(), "size": len(raw),
                                            "rev": _PAGE_REV})


def _preload_disk_pages():
    """启动时预加载同版本磁盘页面快照（ts=0 触发后台保鲜）；跨版本旧快照一律弃用并清除。"""
    loaded = 0
    for path, slug in _PAGE_SLUGS.items():
        base = os.path.join(_PAGE_CACHE_DIR, slug)
        meta = read_json(base + ".meta.json")
        if not isinstance(meta, dict):
            continue
        if meta.get("rev") != _PAGE_REV:
            _logger.info("discard stale page snapshot path=%s meta_rev=%s rev=%s",
                         slug, meta.get("rev"), _PAGE_REV)
            for suffix in (".html", ".html.gz", ".meta.json"):
                try:
                    os.remove(base + suffix)
                except OSError:
                    pass
            continue
        try:
            with open(base + ".html", "rb") as f:
                raw = f.read()
            if not raw:
                continue
            gz = None
            gz_path = base + ".html.gz"
            if os.path.exists(gz_path):
                with open(gz_path, "rb") as f:
                    gz = f.read()
            etag = meta.get("etag") or _make_etag(raw)
            _PAGE_CACHES[path].seed((raw, gz, etag), ts=0.0)
            loaded += 1
        except Exception as exc:
            _logger.warning("preload page snapshot failed path=%s err=%s", slug, exc)
            continue
    return loaded


def page_cache_status():
    """页面缓存新鲜度与最近一次刷新异常（失败保留旧值但不再静默）。"""
    pages = {}
    for p in _PAGE_NAMES:
        c = _PAGE_CACHES[p]
        v = c.peek()
        pages[p] = {
            "fresh": c.get() is not None,
            "etag": v[2] if (v and len(v) > 2) else None,
            "last_error": c.last_error(),
        }
    return {"rev": _PAGE_REV, "pages": pages}


def _mgr_snapshot(cached_only=False):
    if cached_only:
        mres = manager_watch._CACHE.get("result")
        if mres is None:
            return None
    else:
        mres = manager_watch.check_all()
    msum = manager_watch.summary(mres)
    return {
        "total": msum["total"], "normal": msum["normal"],
        "changed_detail": msum["changed_detail"], "failed": msum["failed"],
        "details": mres,
        "baseline_as_of": manager_watch._load_meta().get("as_of", ""),
    }


def _render_page_bytes(path, fast_boot=False, include_slow=True):
    """现算指定页面并返回 (raw_utf8_bytes, pre_gz_bytes, etag)；失败直接抛异常，不缓存。"""
    if path == "/":
        if fast_boot:
            # 零网络冷启动首屏：直接用 snapshot.json 已知真值纯内存出屏（< 50ms），绝不阻塞等东财接口
            results, store, stale = _compute_from_snap()
            mgr = _mgr_snapshot(cached_only=True)
            ops = _collect_ops(results, mgr, cached_only=True, include_slow=False)
            ng = newgen_core._CACHE.peek() if hasattr(newgen_core, "_CACHE") else None
            combo_bt = combo_backtest_core._CACHE.peek() if hasattr(combo_backtest_core, "_CACHE") else None
        elif SNAP is not None:
            with ThreadPoolExecutor(max_workers=4) as ex:
                f_combo = ex.submit(compute_once)
                f_mgr = ex.submit(_safe_call, _mgr_snapshot)
                f_ng = ex.submit(_safe_call, newgen_core.compute)
                f_bt = ex.submit(_safe_call, combo_backtest_core.compute)
                results, store, stale = f_combo.result()
                mgr = f_mgr.result()
                ng = f_ng.result()
                combo_bt = f_bt.result()
            ops = _collect_ops(results, mgr, cached_only=False, include_slow=include_slow)
        else:
            results, store, stale = [], {"combos": {}, "updated_at": ""}, []
            mgr = _mgr_snapshot(cached_only=False)
            ops = _collect_ops(results, mgr, cached_only=False, include_slow=include_slow)
            ng = _safe_call(newgen_core.compute)
            combo_bt = None
        html = render_html(results, store, mgr=mgr, active="/", stale=stale, ng=ng, ops=ops, combo_bt=combo_bt)
    elif path == "/permanent":
        perm = permanent_core.compute()
        if not perm:
            raise RuntimeError("永久组合数据不可用")
        try:
            iv_series = iv_momentum_core.compute()
        except Exception:
            iv_series = None
        block = permanent_core.render_block(perm, iv_series=iv_series)
        if not block:
            raise RuntimeError("永久组合板块渲染失败")
        html = _shell("本板块数据截至 " + perm["end"], block,
                      permanent_core.CSS, active=path)
    elif path == "/basis":
        st = basis_core.compute()
        if not st:
            raise RuntimeError("IC 价差数据不可用")
        block = basis_core.render_page_blocks(st)
        if not block:
            raise RuntimeError("IC 价差板块渲染失败")
        html = _shell("IC 价差数据截至 " + st["end"], block,
                      basis_core.CSS, active=path)
    elif path == "/dual":
        d = roll_futures_core.compute()
        if not d:
            raise RuntimeError("滚期指数据不可用")
        block = roll_futures_core.render_block(d)
        if not block:
            raise RuntimeError("滚期指板块渲染失败")
        html = _shell("滚期指数据截至 " + d["end"], block,
                      roll_futures_core.RF_CSS, active=path)
    elif path == "/usd-bond":
        import usd_bond_duration_core as ubd
        d = ubd.compute()
        if not d:
            raise RuntimeError("美元债久期数据不可用")
        block = ubd.render_block(d)
        if not block:
            raise RuntimeError("美元债久期板块渲染失败")
        html = _shell("美元债久期数据截至 " + d["summary"]["latest"],
                      block, ubd.UB_CSS, active=path)
    elif path == "/dividend":
        import dividend_core as dv
        d = dv.compute()
        if not d:
            raise RuntimeError("红利策略回测数据不可用")
        block = dv.render_block(d)
        if not block:
            raise RuntimeError("红利策略板块渲染失败")
        html = _shell("红利策略（2.0 / 3.0）回测数据截至 " + d["end"], block,
                      dv.DV_CSS, active=path)
    elif path == "/regime":
        import regime_switch_core as rs
        d = rs.compute()
        if not d:
            raise RuntimeError("红利增强策略数据不可用")
        block = rs.render_block(d)
        if not block:
            raise RuntimeError("红利增强策略板块渲染失败")
        html = _shell("红利增强策略数据截至 " + d["end"], block,
                      rs.RS_CSS, active=path)
    elif path == "/perm-regime":
        import perm_regime_core as pr
        d = pr.compute()
        if not d:
            raise RuntimeError("永久增强策略数据不可用")
        block = pr.render_block(d)
        if not block:
            raise RuntimeError("永久增强策略板块渲染失败")
        html = _shell("永久增强策略数据截至 " + d["end"], block,
                      pr.PR_CSS, active=path)
    elif path == "/gold-macro":
        import gold_macro_core as gm
        d = gm.compute()
        if not d:
            raise RuntimeError("黄金宏观监控数据不可用")
        block = gm.render_block(d)
        if not block:
            raise RuntimeError("黄金宏观板块渲染失败")
        html = _shell("黄金宏观监控数据截至 " + d["end"], block,
                      gm.GM_CSS, active=path)
    else:
        raise RuntimeError("未知页面: " + path)
    raw = html.encode("utf-8")
    gz = gzip.compress(raw, compresslevel=6) if len(raw) > 1024 else None
    etag = _make_etag(raw)
    if not fast_boot:
        _persist_page(path, raw, gz, etag)
    return raw, gz, etag


def get_page_cached(path, force=False, include_slow=True):
    """无锁阻塞 SWR 页面缓存（含预压缩 gzip 字节与 ETag），异常保留旧值不中断服务。"""
    cache = _PAGE_CACHES[path]
    if force:
        return cache.refresh(lambda: _render_page_bytes(path, fast_boot=False, include_slow=include_slow))
    if path == "/" and cache.peek() is None:
        # 纯空冷启动首屏：0 网络请求纯内存瞬时出屏，同时异步单飞拉取实盘净值
        res = cache.get_or_compute(lambda: _render_page_bytes("/", fast_boot=True), force=False)
        cache.trigger_refresh(lambda: _render_page_bytes("/", fast_boot=False, include_slow=False))
        return res
    bg_slow = False if path == "/" else True
    return cache.get_swr(lambda: _render_page_bytes(path, fast_boot=False, include_slow=bg_slow))


_STOP_EVENT = threading.Event()


def _auth_enabled():
    return bool(os.environ.get("PM_AUTH_TOKEN", "").strip() or os.environ.get("PM_BASIC_AUTH", "").strip())


def _check_auth(headers, path):
    """可选生产鉴权：支持 PM_AUTH_TOKEN (Bearer) 与 PM_BASIC_AUTH (user:pass)；/healthz 豁免供存活探针使用。"""
    if path == "/healthz":
        return True, None
    token = os.environ.get("PM_AUTH_TOKEN", "").strip()
    basic = os.environ.get("PM_BASIC_AUTH", "").strip()
    if not token and not basic:
        return True, None
    auth = (headers.get("Authorization") or "").strip() if headers else ""
    if token and auth.startswith("Bearer "):
        if hmac.compare_digest(auth[7:].strip(), token):
            return True, None
    if basic and auth.startswith("Basic "):
        try:
            decoded = base64.b64decode(auth[6:].strip()).decode("utf-8")
            if hmac.compare_digest(decoded, basic):
                return True, None
        except Exception:
            pass
    return False, ('Basic realm="portfolio-monitor"' if basic else 'Bearer realm="portfolio-monitor"')


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):
        path = self.path.split("?", 1)[0] or "/"
        authed, challenge = _check_auth(self.headers, path)
        if not authed:
            self._send(401, "text/plain; charset=utf-8", b"unauthorized",
                       extra_headers={"WWW-Authenticate": challenge} if challenge else None)
            return
        if path == "/healthz":
            payload = {
                "ok": True,
                "as_of": SNAP["as_of"] if SNAP else None,
                "combos": len(COMBO_NAMES),
                "sample_snapshot": _USING_SAMPLE_SNAPSHOT,
            }
            # 启用鉴权时，未鉴权存活探针仅返回最小状态，避免泄露内部异常详情与缓存诊断
            diag_ok, _ = _check_auth(self.headers, "/")
            if diag_ok:
                payload["circuit_breakers"] = circuit_breaker_status()
                payload["page_cache"] = page_cache_status()
                payload["ops_errors"] = ops_errors_status()
            self._send(200, "application/json; charset=utf-8",
                       json.dumps(payload).encode("utf-8"))
            return
        if path == "/ops-healthz":
            results, _, _ = compute_once() if SNAP is not None else ([], {}, [])
            mres = manager_watch.check_all()
            msum = manager_watch.summary(mres)
            mgr = {
                "total": msum["total"], "normal": msum["normal"],
                "changed_detail": msum["changed_detail"], "failed": msum["failed"],
                "details": mres,
                "baseline_as_of": manager_watch._load_meta().get("as_of", ""),
            }
            ops = _collect_ops(results, mgr)
            self._send(200, "application/json; charset=utf-8",
                       json.dumps({
                           "ok": True, "as_of": ops["as_of"],
                           "action_count": ops["action_count"],
                           "warn_count": ops["warn_count"],
                           "watch_count": ops["watch_count"],
                           "history_count": len(ops["history"]),
                           "items": [{"module": x["module"], "level": x["level"],
                                      "date": x["date"], "title": x["title"]}
                                     for x in ops["items"]],
                       }, ensure_ascii=False).encode("utf-8"))
            return
        if path == "/mgr-healthz":
            s = manager_watch.summary(manager_watch.check_all())
            self._send(200, "application/json; charset=utf-8",
                       json.dumps({"total": s["total"], "changed": len(s["changed"]),
                                   "failed": len(s["failed"]), "normal": s["normal"]},
                                  ensure_ascii=False).encode("utf-8"))
            return
        if path == "/ic-live-basis":
            live = roll_futures_core.fetch_live_basis()
            if not live:
                self._send(200, "application/json; charset=utf-8",
                           b'{"ok":false,"reason":"live basis unavailable"}')
                return
            self._send(200, "application/json; charset=utf-8",
                       json.dumps(live, ensure_ascii=False).encode("utf-8"))
            return
        if path == "/dq-healthz":
            d = roll_futures_core.compute()
            if not d:
                self._send(503, "application/json; charset=utf-8",
                           b'{"ok":false,"reason":"roll_futures compute failed"}')
                return
            stale_alerts = d.get("stale_alerts") or []
            self._send(200, "application/json; charset=utf-8",
                       json.dumps({
                           "ok": True, "page": "roll-futures",
                           "start": d["start"], "end": d["end"], "points": d["points"],
                           "stale_alert": bool(stale_alerts),
                           "stale_alerts": stale_alerts,
                           "products": {
                               k: {
                                   "ret": round(d["lines"][k]["ret"], 2),
                                   "n_rolls": d["lines"][k]["n_rolls"],
                                   "stale_pos_days": int(d["lines"][k].get("stale_pos_days", 0)),
                                   "max_consec_stale_days": int(d["lines"][k].get("max_consec_stale_days", 0)),
                                   "tail_consec_stale_days": int(d["lines"][k].get("tail_consec_stale_days", 0)),
                               }
                               for k in d["order"]
                           },
                       }, ensure_ascii=False).encode("utf-8"))
            return
        if path == "/basis-healthz":
            st = basis_core.compute()
            if not st:
                self._send(503, "application/json; charset=utf-8",
                           b'{"ok":false,"reason":"basis compute failed"}')
                return
            self._send(200, "application/json; charset=utf-8",
                       json.dumps({
                           "ok": True, "start": st["start"], "end": st["end"],
                           "points": st["points"], "n_rolls": st["n_rolls"],
                           "rn_mean": round(st["rn_mean"], 2),
                       }, ensure_ascii=False).encode("utf-8"))
            return
        if path == "/dividend-healthz":
            import dividend_core as dv
            d = dv.compute()
            if not d:
                self._send(503, "application/json; charset=utf-8",
                           json.dumps({
                               "ok": False,
                               "reason": "dividend compute failed",
                               "bg_refresh": dv.dd.get_refresh_status(),
                           }, ensure_ascii=False).encode("utf-8"))
                return
            uni = dv.dd.load_universe()
            sa = dv.survivorship_audit(uni, dv.dd.load_st_events())
            _cache_p = dv.dd._existing_cache_path()
            try:
                _cache_mtime = datetime.datetime.fromtimestamp(
                    os.path.getmtime(_cache_p), tz=_CN_TZ).strftime("%Y-%m-%d %H:%M")
            except OSError:
                _cache_mtime = None
            self._send(200, "application/json; charset=utf-8",
                       json.dumps({
                           "ok": True, "page": "dividend",
                           "stale": bool(d.get("data_stale")),
                           "age_days": int(d.get("data_age_days") or 0),
                           "stale_reason": d.get("data_stale_reason", ""),
                           "start": d["start"], "end": d["end"],
                           "points": len(d["dates"]),
                           "ret": round(d["stats"].get("ret", 0), 2),
                           "ann": round(d["stats"].get("ann", 0), 2),
                           "mdd": round(d["stats"].get("mdd", 0), 2),
                           "trades": d["trade_count"],
                           "holdings": len(d["holdings"]),
                           "universe_stocks": len(uni["stocks"]),
                           "universe_note": d.get("universe_note"),
                           "bse_included": sa.get("bse_included"),
                           "delisted_included": sa.get("delisted_included"),
                           "excluded_no_price": sa.get("excluded_no_price"),
                           "data_dir_set": bool(os.environ.get("DATA_DIR", "").strip()),
                           "cache_updated": _cache_mtime,
                           "bg_refresh": dv.dd.get_refresh_status(),
                       }, ensure_ascii=False).encode("utf-8"))
            return
        if path in ("/index.html", "/home"):
            path = "/"
        if path == "/newgen":
            self.send_response(302)
            self.send_header("Location", "/#newgen")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if path not in _PAGE_NAMES:
            self._send(404, "text/plain; charset=utf-8", b"not found")
            return
        try:
            item = get_page_cached(path)
            raw, gz = item[0], item[1]
            etag = item[2] if len(item) > 2 else None
            self._send(200, "text/html; charset=utf-8", raw, pre_gz=gz, etag=etag)
        except Exception as e:
            _logger.exception("page render failed path=%s error=%s", path, e)
            body = ("<!DOCTYPE html><meta charset='utf-8'><title>大龙的基金组合监控</title>"
                    "<h2>数据暂时不可用</h2><p>现算失败，未展示可能过期或错误的数据。</p>"
                    "<pre>{}</pre>").format(_esc(e))
            self._send(503, "text/html; charset=utf-8", body.encode("utf-8"))

    def _send(self, code, ctype, body, pre_gz=None, etag=None, extra_headers=None):
        is_html_ok = (code == 200 and ctype.startswith("text/html"))
        cc = ("private, max-age=60" if _auth_enabled() else "public, max-age=60") if is_html_ok else "no-store"
        if is_html_ok and etag:
            inm = self.headers.get("If-None-Match", "").strip()
            if inm == etag:
                self.send_response(304)
                self.send_header("ETag", etag)
                self.send_header("Cache-Control", cc)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
        accepts_gzip = ("gzip" in self.headers.get("Accept-Encoding", "").lower()
                        and ctype.startswith(("text/", "application/json")))
        gzipped = accepts_gzip and (pre_gz is not None or len(body) > 1024)
        if gzipped:
            body = pre_gz if pre_gz is not None else gzip.compress(body, compresslevel=6)
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        if is_html_ok and etag:
            self.send_header("ETag", etag)
        if gzipped:
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        # 仅 200 HTML 允许浏览器短缓存；503 错误页、404 与 JSON 探针一律 no-store
        self.send_header("Cache-Control", cc)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        self.send_header("Referrer-Policy", "no-referrer")
        for hk, hv in (extra_headers or {}).items():
            self.send_header(hk, hv)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        try:
            msg = fmt % args
        except Exception:
            msg = str(fmt)
        _logger.info("http client=%s %s", self.address_string(), msg)


def _warmup_all():
    """后台错峰无阻塞预热与定时保鲜：低并发防 GIL 与接口限流争抢，首页实盘优先。"""
    if _STOP_EVENT.wait(1.5):
        return
    sub_pages = ("/usd-bond", "/gold-macro", "/basis", "/dual", "/permanent")

    def warm_one(p, include_slow=True):
        if _STOP_EVENT.is_set():
            return False
        try:
            get_page_cached(p, force=True, include_slow=include_slow)
            return True
        except Exception as exc:
            _PAGE_CACHES[p]._record_error(exc)
            print("warmup {} failed: {}".format(p, exc), flush=True)
            return False

    first_round = True
    while not _STOP_EVENT.is_set():
        # 1. 独占通道先刷新首页 `/` 实盘净值（不与 /permanent、/dividend 抢 GIL 和东财限流）
        warm_one("/", include_slow=False)
        if _STOP_EVENT.is_set():
            break
        # 2. 低并发（max_workers=2）错峰预热 4 个快页，避免 5 线程并发抢 GIL
        ex = ThreadPoolExecutor(max_workers=2)
        try:
            list(ex.map(lambda p: warm_one(p, include_slow=True), sub_pages))
        finally:
            ex.shutdown(wait=False, cancel_futures=True)
        if _STOP_EVENT.is_set():
            break
        # 3. 4 个快页入缓存后预热不依赖股息率的 /perm-regime，并快速回刷一次首页操作指令
        warm_one("/perm-regime", include_slow=True)
        warm_one("/", include_slow=False)
        if _STOP_EVENT.is_set():
            break
        # 4. 最后单线程隔离预热最耗 CPU 的 /dividend，完成后再合入首页
        if warm_one("/dividend", include_slow=True) and not _STOP_EVENT.is_set():
            warm_one("/regime", include_slow=True)
            warm_one("/", include_slow=True)
        print("warmup pages done (round={})".format("init" if first_round else "refresh"),
              flush=True)
        first_round = False
        _STOP_EVENT.wait(240)




def _dividend_daily_refresh_loop():
    """进程内股息数据收盘后自动日更守卫（Asia/Shanghai 15:45 后检查，独立后台线程，绝不阻塞 HTTP）。"""
    if _STOP_EVENT.wait(20.0):
        return
    while not _STOP_EVENT.is_set():
        try:
            import dividend_data as dd
            now = dd.now_cn()
            today = now.date()
            disk = dd._read_cache_disk()
            pe_str = (disk.get("price_end") or "")[:10] if isinstance(disk, dict) else ""
            stale_now = not dd._is_fresh(disk, today=today)
            post_close_due = (
                dd.is_cn_trading_day(today)
                and (now.hour > 15 or (now.hour == 15 and now.minute >= 45))
                and pe_str < today.isoformat()
            )
            if stale_now:
                dd.trigger_async_refresh(reason="bg_loop_stale")
            elif post_close_due:
                dd.trigger_async_refresh(reason="post_close_daily")
        except Exception as exc:
            _logger.warning("dividend daily refresh check failed: %s", exc)
        _STOP_EVENT.wait(900.0)


def _parse_float_env(name, default, minimum=None):
    """安全解析有限浮点环境变量：空串、非数字、NaN/Inf 均回退 default，并可选裁剪下界。"""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        val = float(raw)
    except ValueError:
        return default
    if not math.isfinite(val):
        return default
    return max(minimum, val) if minimum is not None else val


class _BoundedHTTPServer(HTTPServer):
    """有界线程池 HTTP 服务：限制最大并发线程数并强制单连接读写超时。"""
    request_queue_size = 64
    allow_reuse_address = True

    def __init__(self, server_address, RequestHandlerClass, max_workers=None, socket_timeout=None):
        if max_workers is not None:
            self.max_workers = max(2, int(max_workers))
        else:
            self.max_workers = parse_int_env("MAX_WORKERS", 32, minimum=2)
        if socket_timeout is not None:
            st = float(socket_timeout)
            self.socket_timeout = max(1.0, st) if math.isfinite(st) else 15.0
        else:
            self.socket_timeout = _parse_float_env("REQUEST_TIMEOUT", 15.0, minimum=1.0)
        self._pool = ThreadPoolExecutor(max_workers=self.max_workers, thread_name_prefix="http-worker")
        super().__init__(server_address, RequestHandlerClass)

    def process_request(self, request, client_address):
        try:
            request.settimeout(self.socket_timeout)
        except Exception:
            pass
        self._pool.submit(self._process_request_worker, request, client_address)

    def _process_request_worker(self, request, client_address):
        try:
            self.finish_request(request, client_address)
        except Exception:
            self.handle_error(request, client_address)
        finally:
            self.shutdown_request(request)

    def server_close(self):
        try:
            super().server_close()
        finally:
            self._pool.shutdown(wait=False)


_FastHTTPServer = _BoundedHTTPServer


def main():
    host = os.environ.get("BIND_HOST", "0.0.0.0").strip() or "0.0.0.0"
    port = parse_int_env("PORT", 3000, minimum=1)
    loaded = _preload_disk_pages()
    # 监听前即用 snapshot.json 纯内存预填首页 `/`，确保无磁盘缓存的首次冷访问也 < 5ms
    if _PAGE_CACHES["/"].peek() is None:
        try:
            _PAGE_CACHES["/"].seed(_render_page_bytes("/", fast_boot=True), ts=0.0)
        except Exception as exc:
            _logger.warning("seed / fast_boot failed: %s", exc)
    srv = _BoundedHTTPServer((host, port), Handler)

    def _handle_shutdown(signum, _frame):
        _logger.info("received signal=%s initiating graceful shutdown", signum)
        _STOP_EVENT.set()
        threading.Thread(target=srv.shutdown, name="graceful-shutdown", daemon=True).start()

    for _sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(_sig, _handle_shutdown)
        except Exception:
            pass

    os.environ.setdefault("PORTFOLIO_BG_DIVIDEND_REFRESH", "1")
    threading.Thread(target=_warmup_all, name="warmup-pages", daemon=True).start()
    threading.Thread(target=_dividend_daily_refresh_loop, name="dividend-daily-refresh", daemon=True).start()
    _logger.info(
        "serving host=%s port=%s as_of=%s combos=%s disk_pages=%s max_workers=%s timeout=%ss sample_snapshot=%s",
        host, port, SNAP["as_of"] if SNAP else "none", len(COMBO_NAMES), loaded,
        srv.max_workers, srv.socket_timeout, _USING_SAMPLE_SNAPSHOT,
    )
    try:
        srv.serve_forever()
    finally:
        srv.server_close()
        _logger.info("server stopped cleanly")
        if _STOP_EVENT.is_set():
            sys.stdout.flush()
            sys.stderr.flush()
            os._exit(0)


if __name__ == "__main__":
    main()
