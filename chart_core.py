#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""全站共用轻量 Canvas 图表内核（单一前端交互与高阶视觉渲染实现）。

收敛全站 5 张金融图表的公共渲染与交互能力：
- DPR 高清适配与主题 CSS 变量解析（兼容 var(--xxx) 包装与局部面板变量）
- 色彩透明度合成（withAlpha）、丝滑圆角折线（strokePts）、垂直线性渐变面积染色（fillArea）
- 虚线水平网格 + 零轴基准强化（drawGridY）、去竖向网格笼的极简刻度 X 轴（drawXAxis）
- 末点呼吸光晕锚点（drawEndDot）、带底部悬浮日期胶囊与双环光晕的精密切片十字准星（drawCrosshair / drawFocusDot）
- 快捷区间切换（1Y / 3Y / 全部，bindRange）
- 鼠标悬停、点击锁定、滚轮缩放、单指平移、双指捏合缩放、双击复位、全屏弹窗与暗色模式自动重绘
"""

CHART_CORE_JS = r"""
window.PMChart = (function () {
  function cv(host, name) {
    var key = String(name || '').trim();
    var m = key.match(/^var\(\s*(--[A-Za-z0-9_-]+)\s*\)$/);
    if (m) key = m[1];
    if (!key) return '';
    if (key.slice(0, 2) !== '--') return key;
    return getComputedStyle(host || document.documentElement).getPropertyValue(key).trim();
  }
  function withAlpha(color, alpha) {
    var c = String(color || '').trim();
    if (!c) return 'rgba(37,99,235,' + alpha + ')';
    if (c.charAt(0) === '#') {
      var hex = c.slice(1);
      if (hex.length === 3) {
        hex = hex.charAt(0) + hex.charAt(0) + hex.charAt(1) + hex.charAt(1) + hex.charAt(2) + hex.charAt(2);
      }
      if (hex.length >= 6) {
        var r = parseInt(hex.slice(0, 2), 16);
        var g = parseInt(hex.slice(2, 4), 16);
        var b = parseInt(hex.slice(4, 6), 16);
        return 'rgba(' + r + ',' + g + ',' + b + ',' + alpha + ')';
      }
    }
    var m = c.match(/^rgba?\(\s*([\d.]+)\s*,\s*([\d.]+)\s*,\s*([\d.]+)/i);
    if (m) return 'rgba(' + m[1] + ',' + m[2] + ',' + m[3] + ',' + alpha + ')';
    return c;
  }
  function fmt(x, d) { return (x >= 0 ? '+' : '') + Number(x).toFixed(d); }
  function niceStep(range, target) {
    if (!(range > 0)) return 1;
    var raw = range / target;
    var mag = Math.pow(10, Math.floor(Math.log(raw) / Math.LN10));
    var u = raw / mag;
    var s = u <= 1 ? 1 : u <= 2 ? 2 : u <= 2.5 ? 2.5 : u <= 5 ? 5 : 10;
    return s * mag;
  }
  function bounds(arrs, i0, i1, extra, target) {
    var lo = Infinity, hi = -Infinity;
    arrs.forEach(function (arr) {
      if (!arr) return;
      for (var i = i0; i <= i1; i++) {
        var v = arr[i];
        if (v === null || v === undefined || !isFinite(v)) continue;
        if (v < lo) lo = v;
        if (v > hi) hi = v;
      }
    });
    if (extra) extra.forEach(function (v) {
      if (v === null || v === undefined || !isFinite(v)) return;
      if (v < lo) lo = v;
      if (v > hi) hi = v;
    });
    if (!isFinite(lo) || !isFinite(hi)) { lo = 0; hi = 1; }
    var step = niceStep(hi - lo, target || 5);
    var mn = Math.floor(lo / step) * step;
    var mx = Math.ceil(hi / step) * step;
    if (mx - mn < step) mx = mn + step;
    return { lo: lo, hi: hi, step: step, min: mn, max: mx };
  }
  function prepCanvas(canvas) {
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
    return { ctx: ctx, w: w, h: h };
  }
  function roundRectPath(ctx, x, y, w, h, r) {
    var rr = Math.min(r, w / 2, h / 2);
    ctx.beginPath();
    ctx.moveTo(x + rr, y);
    ctx.arcTo(x + w, y, x + w, y + h, rr);
    ctx.arcTo(x + w, y + h, x, y + h, rr);
    ctx.arcTo(x, y + h, x, y, rr);
    ctx.arcTo(x, y, x + w, y, rr);
    ctx.closePath();
  }
  function drawGridY(ctx, host, gy, padL, w, padR, isZero) {
    var y = Math.round(gy) + 0.5;
    ctx.save();
    if (isZero) {
      ctx.strokeStyle = cv(host, '--line-strong') || 'rgba(138,148,166,.28)';
      ctx.lineWidth = 1;
      ctx.setLineDash([4, 3]);
    } else {
      ctx.strokeStyle = cv(host, '--grid-line') || cv(host, '--line') || 'rgba(138,148,166,.12)';
      ctx.lineWidth = 1;
      ctx.setLineDash([]);
    }
    ctx.beginPath();
    ctx.moveTo(padL, y);
    ctx.lineTo(w - padR, y);
    ctx.stroke();
    ctx.restore();
  }
  function fillArea(ctx, pts, baseY, topY, color, topAlpha) {
    if (!pts || pts.length < 2) return;
    ctx.save();
    var grad = ctx.createLinearGradient(0, topY, 0, baseY);
    grad.addColorStop(0, withAlpha(color, topAlpha == null ? 0.16 : topAlpha));
    grad.addColorStop(0.75, withAlpha(color, (topAlpha == null ? 0.16 : topAlpha) * 0.22));
    grad.addColorStop(1, withAlpha(color, 0));
    ctx.beginPath();
    ctx.moveTo(pts[0].x, baseY);
    for (var i = 0; i < pts.length; i++) ctx.lineTo(pts[i].x, pts[i].y);
    ctx.lineTo(pts[pts.length - 1].x, baseY);
    ctx.closePath();
    ctx.fillStyle = grad;
    ctx.fill();
    ctx.restore();
  }
  function strokePts(ctx, pts, color, width, dash) {
    if (!pts || pts.length < 2) return;
    ctx.save();
    ctx.beginPath();
    for (var i = 0; i < pts.length; i++) {
      if (i === 0) ctx.moveTo(pts[i].x, pts[i].y);
      else ctx.lineTo(pts[i].x, pts[i].y);
    }
    ctx.strokeStyle = color;
    ctx.lineWidth = width || 1.8;
    ctx.lineJoin = 'round';
    ctx.lineCap = 'round';
    if (dash && dash.length) ctx.setLineDash(dash);
    ctx.stroke();
    ctx.restore();
  }
  function drawEndDot(ctx, host, x, y, color, r) {
    var rad = r || 2.8;
    ctx.save();
    ctx.beginPath();
    ctx.arc(x, y, rad + 3.6, 0, Math.PI * 2);
    ctx.fillStyle = withAlpha(color, 0.20);
    ctx.fill();
    ctx.beginPath();
    ctx.arc(x, y, rad, 0, Math.PI * 2);
    ctx.fillStyle = color;
    ctx.fill();
    ctx.strokeStyle = cv(host, '--card') || '#fff';
    ctx.lineWidth = 1.4;
    ctx.stroke();
    ctx.restore();
  }
  function drawFocusDot(ctx, host, x, y, color, r) {
    var rad = r || 3.4;
    ctx.save();
    ctx.beginPath();
    ctx.arc(x, y, rad + 4.2, 0, Math.PI * 2);
    ctx.fillStyle = withAlpha(color, 0.22);
    ctx.fill();
    ctx.beginPath();
    ctx.arc(x, y, rad, 0, Math.PI * 2);
    ctx.fillStyle = color;
    ctx.fill();
    ctx.strokeStyle = cv(host, '--card') || '#fff';
    ctx.lineWidth = 1.7;
    ctx.stroke();
    ctx.restore();
  }
  function drawCrosshair(ctx, host, hx, padT, ph, label, w, h, padB, padL, padR) {
    var x = Math.round(hx) + 0.5;
    var futu = cv(host, '--futu') || '#002fa7';
    ctx.save();
    ctx.strokeStyle = withAlpha(futu, 0.72);
    ctx.lineWidth = 1;
    ctx.setLineDash([3, 2]);
    ctx.beginPath();
    ctx.moveTo(x, padT);
    ctx.lineTo(x, padT + ph);
    ctx.stroke();
    ctx.setLineDash([]);
    if (label && h && padB) {
      ctx.font = '600 10.5px "DIN Alternate",ui-monospace,"SF Mono",Menlo,sans-serif';
      var tw = ctx.measureText(label).width + 12;
      var th = 16;
      var minX = (padL || 8);
      var maxX = w - (padR || 8) - tw;
      var bx = Math.max(minX, Math.min(maxX, hx - tw / 2));
      var by = h - padB + 4;
      roundRectPath(ctx, bx, by, tw, th, 3);
      ctx.fillStyle = futu;
      ctx.fill();
      ctx.fillStyle = '#ffffff';
      ctx.textAlign = 'center';
      ctx.textBaseline = 'middle';
      ctx.fillText(label, bx + tw / 2, by + th / 2 + 0.5);
    }
    ctx.restore();
  }
  function drawXAxis(ctx, host, xday, view, i0, i1, w, h, padL, padR, padT, padB, ph, X) {
    var byMonth = (view.b - view.a) < 90;
    var last = '', seen = 0, yrStep = w < 420 ? 2 : 1;
    var minGap = byMonth ? 48 : 44;
    var lastX = -1e9;
    ctx.save();
    ctx.font = '500 10.5px "DIN Alternate",ui-monospace,"SF Mono",Menlo,sans-serif';
    var baseY = Math.round(padT + ph) + 0.5;
    var topY = Math.round(padT) + 0.5;
    var leftX = Math.round(padL) + 0.5;
    var rightX = Math.round(w - padR) + 0.5;
    ctx.strokeStyle = cv(host, '--grid-line') || cv(host, '--line') || 'rgba(138,148,166,.14)';
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(leftX, topY);
    ctx.lineTo(rightX, topY);
    ctx.lineTo(rightX, baseY);
    ctx.lineTo(leftX, baseY);
    ctx.closePath();
    ctx.stroke();

    var ticks = [];
    for (var i = i0; i <= i1; i++) {
      var d = xday(i); if (!d) continue;
      var key = byMonth ? d.slice(0, 7) : d.slice(0, 4);
      var tick = byMonth ? true : (d.slice(5, 7) === '01' || i === i0);
      if (key !== last) {
        last = key;
        if (!byMonth || tick) {
          var show = byMonth || (seen++ % yrStep === 0);
          if (show) ticks.push({ i: i, gx: X(i), label: byMonth ? key.slice(2).replace('-', '/') : key });
        }
      }
    }
    if (ticks.length >= 2 && (ticks[1].gx - ticks[0].gx) < minGap && ticks[0].i === i0) {
      ticks.shift();
    }
    ctx.textBaseline = 'top';
    ticks.forEach(function (tk) {
      if (tk.gx - lastX < minGap) return;
      lastX = tk.gx;
      var tx = Math.round(tk.gx) + 0.5;
      if (tx > leftX + 6 && tx < rightX - 6) {
        ctx.strokeStyle = cv(host, '--grid-line') || cv(host, '--line') || 'rgba(138,148,166,.10)';
        ctx.beginPath();
        ctx.moveTo(tx, topY);
        ctx.lineTo(tx, baseY);
        ctx.stroke();
      }
      ctx.fillStyle = cv(host, '--faint2') || '#848E9C';
      ctx.textAlign = tk.gx - padL < 18 ? 'left' : (w - padR - tk.gx < 18 ? 'right' : 'center');
      ctx.fillText(tk.label, tk.gx, h - padB + 6);
    });
    ctx.restore();
  }
  function placeTip(tipEl, html, hx, w, padT) {
    if (!tipEl) return;
    tipEl.innerHTML = html;
    tipEl.style.display = 'block';
    var tw = tipEl.offsetWidth || 160;
    var left = hx + 14;
    if (left + tw > w - 6) left = hx - tw - 14;
    tipEl.style.left = Math.max(6, left) + 'px';
    tipEl.style.top = Math.max(6, padT + 4) + 'px';
  }
  function clampView(view, hi, minSpan) {
    if (hi <= 0) { view.a = 0; view.b = 0; return; }
    var span = view.b - view.a;
    var ms = Math.min(minSpan || 15, hi);
    if (span < ms) {
      var m = (view.a + view.b) / 2;
      span = ms; view.a = m - span / 2; view.b = m + span / 2;
    }
    if (view.a < 0) { view.a = 0; view.b = span; }
    if (view.b > hi) { view.b = hi; view.a = hi - span; }
    view.a = Math.max(0, view.a);
    view.b = Math.min(hi, view.b);
  }
  function bindRange(barEl, cfg) {
    // cfg: { getHi(), getDate(i), view, getMinSpan(), onChange() }
    if (!barEl) return { sync: function () {} };
    var btns = Array.prototype.slice.call(barEl.querySelectorAll('button[data-span]'));
    function setActive(code) {
      btns.forEach(function (b) { b.classList.toggle('on', b.getAttribute('data-span') === code); });
    }
    function sync() {
      var hi = cfg.getHi();
      if (hi <= 0) { setActive('all'); return; }
      if (cfg.view.a <= 0.5 && cfg.view.b >= hi - 0.5) { setActive('all'); return; }
      setActive('');
    }
    btns.forEach(function (btn) {
      btn.addEventListener('click', function () {
        var code = btn.getAttribute('data-span');
        var hi = cfg.getHi();
        if (hi <= 0) return;
        if (code === 'all') {
          cfg.view.a = 0; cfg.view.b = hi;
        } else {
          var yrs = code === '1y' ? 1 : (code === '3y' ? 3 : 0);
          var endD = cfg.getDate ? cfg.getDate(hi) : '';
          var aIdx = 0;
          if (yrs > 0 && endD && endD.length >= 10) {
            var targetY = (parseInt(endD.slice(0, 4), 10) - yrs) + endD.slice(4);
            for (var i = hi; i >= 0; i--) {
              var di = cfg.getDate(i);
              if (di && di <= targetY) { aIdx = i; break; }
            }
          } else if (yrs > 0) {
            aIdx = Math.max(0, hi - yrs * 244);
          }
          cfg.view.a = aIdx; cfg.view.b = hi;
          clampView(cfg.view, hi, cfg.getMinSpan ? cfg.getMinSpan() : 15);
        }
        setActive(code);
        if (cfg.onChange) cfg.onChange();
      });
    });
    return { sync: sync, setActive: setActive };
  }
  function bindInteractive(cfg) {
    function idxFromPx(px, g) {
      if (!g || !(g.pw > 0)) return 0;
      var hi = cfg.getHi();
      var idx = Math.round(cfg.view.a + (px - g.padL) / g.pw * (cfg.view.b - cfg.view.a));
      return Math.max(0, Math.min(hi, idx));
    }
    function zoomAt(frac, factor) {
      var hi = cfg.getHi(); if (hi <= 0) return;
      var a = cfg.view.a, b = cfg.view.b, span = b - a;
      var m = a + span * frac;
      var ms = Math.min(cfg.getMinSpan ? cfg.getMinSpan() : 15, hi);
      var ns = Math.max(ms, Math.min(hi, span * factor));
      cfg.view.a = m - ns * frac; cfg.view.b = cfg.view.a + ns;
      clampView(cfg.view, hi, ms);
      if (cfg.onViewport) cfg.onViewport();
      cfg.redraw();
    }
    function panBy(dIdx) {
      var hi = cfg.getHi(); if (hi <= 0) return;
      var span = cfg.view.b - cfg.view.a;
      cfg.view.a += dIdx; cfg.view.b = cfg.view.a + span;
      clampView(cfg.view, hi, cfg.getMinSpan ? cfg.getMinSpan() : 15);
      if (cfg.onViewport) cfg.onViewport();
      cfg.redraw();
    }
    function bindOne(canvas, isFs) {
      var touch = null;
      canvas.style.cursor = 'crosshair';
      canvas.addEventListener('mousemove', function (e) {
        if (touch) return;
        var g = cfg.getGeom(isFs); if (!g) return;
        var r = canvas.getBoundingClientRect();
        cfg.onHover(idxFromPx(e.clientX - r.left, g));
        cfg.redraw();
      });
      canvas.addEventListener('mouseleave', function () {
        cfg.onHover(-1); cfg.redraw();
      });
      canvas.addEventListener('click', function (e) {
        if (touch && touch.moved) return;
        var g = cfg.getGeom(isFs); if (!g) return;
        var r = canvas.getBoundingClientRect();
        var p = { x: e.clientX - r.left, y: e.clientY - r.top, idx: idxFromPx(e.clientX - r.left, g) };
        var handled = cfg.onClick ? cfg.onClick(p, g, isFs, canvas) : false;
        if (!handled && !isFs && cfg.fs && cfg.fs.hidden) {
          cfg.fs.hidden = false;
          document.body.style.overflow = 'hidden';
        }
        cfg.redraw();
      });
      canvas.addEventListener('dblclick', function (e) {
        e.preventDefault(); cfg.onReset();
        if (cfg.onViewport) cfg.onViewport();
        cfg.redraw();
      });
      canvas.addEventListener('wheel', function (e) {
        e.preventDefault();
        var g = cfg.getGeom(isFs);
        var r = canvas.getBoundingClientRect();
        var frac = g ? Math.max(0, Math.min(1, (e.clientX - r.left - g.padL) / g.pw)) : 0.5;
        zoomAt(frac, e.deltaY > 0 ? 1.18 : 1 / 1.18);
      }, { passive: false });
      canvas.addEventListener('touchstart', function (e) {
        if (e.touches.length === 1) {
          touch = { mode: 'pan', x: e.touches[0].clientX, moved: false };
        } else if (e.touches.length === 2) {
          var a = e.touches[0], b = e.touches[1];
          touch = { mode: 'pinch', dist: Math.hypot(a.clientX - b.clientX, a.clientY - b.clientY), moved: true };
        }
      }, { passive: true });
      canvas.addEventListener('touchmove', function (e) {
        if (!touch) return;
        e.preventDefault();
        var g = cfg.getGeom(isFs); if (!g) return;
        if (touch.mode === 'pinch' && e.touches.length === 2) {
          var a = e.touches[0], b = e.touches[1];
          var dist = Math.hypot(a.clientX - b.clientX, a.clientY - b.clientY);
          var mid = (a.clientX + b.clientX) / 2;
          var r = canvas.getBoundingClientRect();
          var frac = Math.max(0, Math.min(1, (mid - r.left - g.padL) / g.pw));
          if (touch.dist > 0 && dist > 0) zoomAt(frac, touch.dist / dist);
          touch.dist = dist;
        } else if (touch.mode === 'pan' && e.touches.length === 1) {
          var dx = e.touches[0].clientX - touch.x;
          if (Math.abs(dx) > 3) touch.moved = true;
          panBy(-dx / Math.max(1, g.pw) * (cfg.view.b - cfg.view.a));
          touch.x = e.touches[0].clientX;
        }
      }, { passive: false });
      canvas.addEventListener('touchend', function (e) {
        if (e.touches.length === 0) { setTimeout(function () { touch = null; }, 120); }
        else if (e.touches.length === 1 && touch && touch.mode === 'pinch') {
          touch = { mode: 'pan', x: e.touches[0].clientX, moved: true };
        }
      }, { passive: true });
    }
    bindOne(cfg.main, false);
    if (cfg.fs && cfg.fsCanvas) {
      var closeFs = function () {
        cfg.fs.hidden = true;
        document.body.style.overflow = '';
        if (cfg.onFsClose) cfg.onFsClose();
      };
      if (cfg.fsClose) cfg.fsClose.addEventListener('click', closeFs);
      if (cfg.fsReset) cfg.fsReset.addEventListener('click', function () {
        cfg.onReset();
        if (cfg.onViewport) cfg.onViewport();
        cfg.redraw();
      });
      cfg.fs.addEventListener('click', function (e) { if (e.target === cfg.fs) closeFs(); });
      document.addEventListener('keydown', function (e) {
        if (e.key === 'Escape' && !cfg.fs.hidden) closeFs();
      });
      bindOne(cfg.fsCanvas, true);
    }
    window.addEventListener('resize', cfg.redraw);
    if (window.MutationObserver) {
      new MutationObserver(cfg.redraw).observe(document.documentElement,
        { attributes: true, attributeFilter: ['data-theme'] });
    }
    window.addEventListener('load', cfg.redraw);
  }
  return {
    cv: cv, withAlpha: withAlpha, fmt: fmt, niceStep: niceStep, bounds: bounds,
    prepCanvas: prepCanvas, drawGridY: drawGridY, fillArea: fillArea,
    strokePts: strokePts, drawEndDot: drawEndDot, drawFocusDot: drawFocusDot,
    drawCrosshair: drawCrosshair, drawXAxis: drawXAxis, placeTip: placeTip,
    clampView: clampView, bindRange: bindRange, bindInteractive: bindInteractive
  };
})();
"""
