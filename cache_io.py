#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""共用底层基础设施：原子磁盘缓存、Singleflight TTL 内存缓存、有界重试 HTTP 抓取。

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
    """线程安全的 Singleflight TTL 内存缓存。

    并发冷启动时仅允许一个线程执行 compute_fn，其余线程等待并复用其结果，
    彻底消除惊群效应；compute_fn 返回 None 时不写入缓存（fail-closed）。
    """

    def __init__(self, ttl=1800):
        self.ttl = float(ttl)
        self._lock = threading.Lock()
        self._ts = 0.0
        self._value = None

    def get(self):
        with self._lock:
            if self._value is not None and (time.time() - self._ts) < self.ttl:
                return self._value
            return None

    def get_or_compute(self, compute_fn, force=False):
        with self._lock:
            now = time.time()
            if not force and self._value is not None and (now - self._ts) < self.ttl:
                return self._value
            val = compute_fn()
            if val is not None:
                self._value = val
                self._ts = time.time()
            return val

    def clear(self):
        with self._lock:
            self._value = None
            self._ts = 0.0
