#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""共用底层基础设施：原子磁盘缓存、DATA_DIR 路径解析、主机级熔断器、无锁阻塞 SWR/Singleflight TTL 内存缓存、有界重试 HTTP 抓取。

零第三方依赖，供全站所有核心模块共用，避免重复造轮子与并发竞态。
"""
import json
import logging
import os
import threading
import time
import urllib.parse
import urllib.request

_LOG = logging.getLogger("portfolio.cache_io")

DEFAULT_UA = "Mozilla/5.0 (compatible; Google-Agent; +https://developers.google.com/crawling/docs/crawlers-fetchers/google-agent)"


def parse_int_env(name, default, minimum=0):
    """安全解析整型环境变量：未设置、空串或非法值均回退 default，并可选裁剪下界。"""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        val = int(raw)
    except ValueError:
        return default
    return max(minimum, val) if minimum is not None else val


def get_data_dir(base_dir=None):
    """返回运行期缓存与快照目录：优先读取环境变量 DATA_DIR，未设置时回退到仓库根目录。"""
    env_dir = (os.environ.get("DATA_DIR") or "").strip()
    if env_dir:
        return os.path.abspath(env_dir)
    if base_dir:
        return os.path.abspath(base_dir)
    return os.path.dirname(os.path.abspath(__file__))


def data_path(filename, base_dir=None, fallback_to_base=True):
    """解析运行期数据文件路径（优先 DATA_DIR；读不存在且启用 fallback 时回退仓库根目录）。"""
    d = get_data_dir(base_dir)
    p = os.path.join(d, filename)
    if fallback_to_base and base_dir:
        base_p = os.path.join(os.path.abspath(base_dir), filename)
        if not os.path.exists(p) and os.path.exists(base_p):
            return base_p
    return p


def resolve_snapshot_path(base_dir=None, allow_sample=None):
    """定位 snapshot.json：依次检查 DATA_DIR、仓库根目录，缺失且允许样本回退时使用 tests/fixtures/snapshot.sample.json。"""
    root = os.path.abspath(base_dir) if base_dir else os.path.dirname(os.path.abspath(__file__))
    candidates = []
    env_dir = (os.environ.get("DATA_DIR") or "").strip()
    if env_dir:
        candidates.append(os.path.join(os.path.abspath(env_dir), "snapshot.json"))
    candidates.append(os.path.join(root, "snapshot.json"))
    for p in candidates:
        if os.path.exists(p):
            return p, False
    if allow_sample is None:
        allow_sample = (os.environ.get("PORTFOLIO_ALLOW_SAMPLE_SNAPSHOT", "").strip().lower() in ("1", "true", "yes"))
    if allow_sample:
        sample = os.path.join(root, "tests", "fixtures", "snapshot.sample.json")
        if os.path.exists(sample):
            return sample, True
    return candidates[0], False


def read_json(path):
    """安全读取 JSON 文件，不存在或损坏返回 None。"""
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def atomic_write_json(path, data):
    """线程/进程安全的原子写盘：使用 pid+tid 唯一临时文件，防止多线程覆盖。"""
    tmp = "{}.{}.{}.tmp".format(path, os.getpid(), threading.get_ident())
    try:
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, path)
        return True
    except Exception:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except Exception:
            pass
        return False


def atomic_write_bytes(path, data):
    """线程/进程安全的二进制原子写盘（供页面快照预压缩缓存使用）。"""
    tmp = "{}.{}.{}.tmp".format(path, os.getpid(), threading.get_ident())
    try:
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
        return True
    except Exception:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except Exception:
            pass
        return False


class _HostCircuitBreaker:
    """按主机名隔离的轻量熔断器：连续失败达到阈值后进入冷却期快速降级，冷却结束自动半开试探。"""

    def __init__(self, fail_threshold=5, cooldown_sec=60.0):
        self.fail_threshold = int(fail_threshold)
        self.cooldown_sec = float(cooldown_sec)
        self._lock = threading.Lock()
        self._state = {}  # host -> {"fails": int, "open_until": float}

    def allow(self, host):
        if not host:
            return True
        now = time.time()
        with self._lock:
            st = self._state.get(host)
            if not st:
                return True
            if st["open_until"] > now:
                return False
            return True

    def record_success(self, host):
        if not host:
            return
        with self._lock:
            self._state.pop(host, None)

    def record_failure(self, host):
        if not host:
            return
        now = time.time()
        with self._lock:
            st = self._state.setdefault(host, {"fails": 0, "open_until": 0.0})
            st["fails"] += 1
            if st["fails"] >= self.fail_threshold:
                st["open_until"] = now + self.cooldown_sec
                _LOG.warning("circuit_open host=%s fails=%d cooldown=%.0fs",
                             host, st["fails"], self.cooldown_sec)

    def reset(self):
        with self._lock:
            self._state.clear()

    def snapshot(self):
        now = time.time()
        with self._lock:
            return {
                h: {"fails": st["fails"], "open": st["open_until"] > now,
                    "remaining_sec": round(max(0.0, st["open_until"] - now), 1)}
                for h, st in self._state.items()
            }


_BREAKER = _HostCircuitBreaker(fail_threshold=5, cooldown_sec=60.0)


def reset_circuit_breakers():
    """重置所有主机熔断状态（供单测与手动恢复使用）。"""
    _BREAKER.reset()


def circuit_breaker_status():
    """返回当前所有主机的熔断器状态快照。"""
    return _BREAKER.snapshot()


def http_get_text(url, headers=None, timeout=15, retries=3, pause=0.15, use_breaker=True):
    """带主机级熔断与有限退避重试的 HTTP/HTTPS 文本抓取；熔断或重试耗尽返回 None。"""
    host = urllib.parse.urlsplit(url).netloc if use_breaker else ""
    if use_breaker and not _BREAKER.allow(host):
        return None
    hdr = dict(headers) if headers else {"User-Agent": DEFAULT_UA}
    hdr.setdefault("User-Agent", DEFAULT_UA)
    eff_timeout = max(1.0, min(float(timeout), 30.0))
    for i in range(max(1, int(retries))):
        try:
            req = urllib.request.Request(url, headers=hdr)
            with urllib.request.urlopen(req, timeout=eff_timeout) as resp:
                text = resp.read().decode("utf-8", "replace")
            if use_breaker:
                _BREAKER.record_success(host)
            return text
        except Exception as exc:
            if i < retries - 1:
                time.sleep(pause * (i + 1))
            else:
                _LOG.warning("http_get_failed host=%s err=%s", host or url[:48], type(exc).__name__)
    if use_breaker:
        _BREAKER.record_failure(host)
    return None


class TTLCache:
    """线程安全的 Singleflight + SWR（Stale-While-Revalidate）TTL 内存缓存。

    设计要点：
    - 读写分离锁：_lock 仅保护微秒级指针/时间戳读写，_compute_lock 控制单飞计算；
      后台刷新（refresh / get_swr）期间绝不阻塞前台读请求，避免刷新窗口页面卡死。
    - 兼容旧接口：get / get_or_compute / clear 保持完全向后兼容；compute_fn 返回 None 不写入缓存（fail-closed）。
    """

    def __init__(self, ttl=1800):
        self.ttl = float(ttl)
        self._lock = threading.Lock()
        self._compute_lock = threading.Lock()
        self._ts = 0.0
        self._value = None
        self._refreshing = False
        self._last_error = None
        self._last_error_ts = 0.0

    def _record_error(self, exc):
        with self._lock:
            self._last_error = "{}: {}".format(type(exc).__name__, exc)
            self._last_error_ts = time.time()

    def _clear_error(self):
        with self._lock:
            self._last_error = None
            self._last_error_ts = 0.0

    def last_error(self):
        """最近一次后台刷新异常（保留旧值不中断服务，但失败必须可观测）。"""
        with self._lock:
            return {"error": self._last_error, "ts": self._last_error_ts} if self._last_error else None

    def get(self):
        with self._lock:
            if self._value is not None and (time.time() - self._ts) < self.ttl:
                return self._value
            return None

    def peek(self):
        """无视 TTL 非阻塞读取当前已缓存值（无则返回 None）。"""
        with self._lock:
            return self._value

    def seed(self, value, ts=0.0):
        """冷启动注入磁盘快照：仅当内存尚空时写入，默认 ts=0 以便首次访问立即返回并触发后台保鲜。"""
        if value is None:
            return
        with self._lock:
            if self._value is None:
                self._value = value
                self._ts = float(ts)

    def get_or_compute(self, compute_fn, force=False):
        if not force:
            val = self.get()
            if val is not None:
                return val
        with self._compute_lock:
            if not force:
                val = self.get()
                if val is not None:
                    return val
            val = compute_fn()
            if val is not None:
                with self._lock:
                    self._value = val
                    self._ts = time.time()
            return val

    def refresh(self, compute_fn):
        """无锁阻塞刷新：在读锁外计算，成功后原子替换；失败保留旧值不中断服务。"""
        with self._compute_lock:
            val = compute_fn()
            if val is not None:
                with self._lock:
                    self._value = val
                    self._ts = time.time()
                    self._last_error = None
                    self._last_error_ts = 0.0
            return val

    def trigger_refresh(self, compute_fn):
        """异步触发单飞后台刷新（已有刷新进行中则直接跳过）。"""
        with self._lock:
            if self._refreshing:
                return False
            self._refreshing = True

        def _bg():
            try:
                self.refresh(compute_fn)
            except Exception as exc:
                self._record_error(exc)
            finally:
                with self._lock:
                    self._refreshing = False

        threading.Thread(target=_bg, name="ttl-swr-refresh", daemon=True).start()
        return True

    def get_swr(self, compute_fn, bg_fn=None):
        """Stale-While-Revalidate 读取：
        - 命中新鲜缓存：微秒级直接返回；
        - 命中陈旧缓存：微秒级立即返回旧值，并单飞异步刷新（零阻塞）；
        - 缓存为空（纯冷启动）：单飞同步计算一次后缓存。
        """
        with self._lock:
            val = self._value
            age = time.time() - self._ts
            if val is not None:
                if age < self.ttl:
                    return val
                need_bg = not self._refreshing
                if need_bg:
                    self._refreshing = True
            else:
                need_bg = False

        if val is not None:
            if need_bg:
                fn = bg_fn or compute_fn

                def _bg():
                    try:
                        self.refresh(fn)
                    except Exception as exc:
                        self._record_error(exc)
                    finally:
                        with self._lock:
                            self._refreshing = False

                threading.Thread(target=_bg, name="ttl-swr-bg", daemon=True).start()
            return val

        return self.get_or_compute(compute_fn, force=False)

    def clear(self):
        with self._lock:
            self._value = None
            self._ts = 0.0
            self._refreshing = False
