#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""共用底层基础设施：原子磁盘缓存、无锁阻塞 SWR/Singleflight TTL 内存缓存、有界重试 HTTP 抓取。

零第三方依赖，供全站所有核心模块共用，避免重复造轮子与并发竞态。
"""
import json
import os
import threading
import time
import urllib.request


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


def http_get_text(url, headers=None, timeout=20, retries=3, pause=0.15):
    """带有限退避重试的 HTTP/HTTPS 文本抓取；重试耗尽返回 None。"""
    hdr = headers or {"User-Agent": "Mozilla/5.0"}
    for i in range(retries):
        try:
            req = urllib.request.Request(url, headers=hdr)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read().decode("utf-8", "replace")
        except Exception:
            if i < retries - 1:
                time.sleep(pause * (i + 1))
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
            except Exception:
                pass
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
                    except Exception:
                        pass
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
