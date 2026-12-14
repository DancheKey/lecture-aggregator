#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""部署后线上关键资源冒烟检查（2026-12-14，Pages 0 字节故障）。

背景：GitHub Pages 曾出现部署 job 绿色、但 `vendor/vue.global.prod.js` 等
静态文件以 HTTP 200 + 0 字节下发的情况，首页因此白屏。部署步骤本身不会
逐文件校验内容，故这里在部署后主动抓取关键资源。

检查范围：
  · 本地 site/index.html 引用的全部 JS / CSS（自动发现，新增脚本无需改清单）
  · index.html 本身
  · 核心数据切片（lectures.json / latest / chunks / stats / detail manifest）

判定：HTTP 200、响应体非空、且不小于本地文件的 90%（防截断）。
重试：默认 6 次、每次间隔 10 秒，用于等待 CDN 传播；仍失败则退出 1。
"""
import argparse
import os
import sys
import time
import uuid
from html.parser import HTMLParser
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit
from urllib.request import Request, urlopen

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_SITE = os.path.join(ROOT, 'site')

# 首页启动不直接引用、但缺了会白屏/空列表的核心数据
DATA_ASSETS = (
    'lectures.json',
    'lectures/latest.json',
    'lectures/chunks.json',
    'lectures/stats.json',
    'lectures/detail/manifest.json',
)

_EXTERNAL_PREFIXES = ('http://', 'https://', '//', 'data:', '#', 'mailto:', 'javascript:')


class _AssetParser(HTMLParser):
    """从本地 index.html 提取 script[src] 与 link[rel=stylesheet][href]。"""

    def __init__(self):
        super().__init__()
        self.assets = []

    def handle_starttag(self, tag, attrs):
        d = {k.lower(): (v or '') for k, v in attrs}
        tag = tag.lower()
        if tag == 'script' and d.get('src'):
            self.assets.append(d['src'])
        elif tag == 'link' and d.get('href'):
            rel = d.get('rel', '').lower().split()
            if 'stylesheet' in rel:
                self.assets.append(d['href'])


def _local_rel_path(url):
    """把首页里的本地 URL 转成 site 下的相对路径；外链返回 None。"""
    u = (url or '').strip()
    if not u or u.lower().startswith(_EXTERNAL_PREFIXES):
        return None
    parts = urlsplit(u)
    if parts.scheme or parts.netloc:
        return None
    path = parts.path.lstrip('/')
    if not path:
        return None
    # 拒绝跳出 site 目录的引用
    norm = os.path.normpath(path).replace('\\', '/')
    if norm.startswith('../') or norm == '..':
        return None
    return norm


def collect_assets(site_dir):
    """返回 [(live_relative_url, local_abs_path), ...]，含首页与核心数据。"""
    index_path = os.path.join(site_dir, 'index.html')
    with open(index_path, encoding='utf-8') as f:
        html = f.read()
    parser = _AssetParser()
    parser.feed(html)

    out, seen = [], set()

    def add(live_rel, local_rel=None):
        local_rel = local_rel or _local_rel_path(live_rel)
        if not local_rel or local_rel in seen:
            return
        seen.add(local_rel)
        out.append((live_rel, os.path.join(site_dir, local_rel)))

    add('index.html', 'index.html')
    for raw in parser.assets:
        add(raw)
    for rel in DATA_ASSETS:
        add(rel)
    return out


def _cache_busted(url, token):
    """保留原查询参数，追加唯一 __smoke 参数，避免命中旧的 CDN 缓存。"""
    parts = urlsplit(url)
    q = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
         if k != '__smoke']
    q.append(('__smoke', token))
    return urlunsplit((parts.scheme, parts.netloc, parts.path,
                       urlencode(q), parts.fragment))


def _fetch(url, timeout):
    """返回 (status, body, headers, error_text)。网络异常不抛，交给调用方记账。"""
    req = Request(url, headers={
        'User-Agent': 'Mozilla/5.0 (compatible; SCNULectureAggregator-Smoke/1.0)',
        'Cache-Control': 'no-cache',
        'Pragma': 'no-cache',
        'Accept-Encoding': 'identity',
    })
    try:
        with urlopen(req, timeout=timeout) as resp:
            return getattr(resp, 'status', 200), resp.read(), resp.headers, ''
    except HTTPError as e:
        try:
            body = e.read()
        except Exception:
            body = b''
        return e.code, body, e.headers, str(e)
    except (URLError, TimeoutError, OSError) as e:
        return 0, b'', {}, str(e)


def _check_once(base_url, assets, timeout, min_ratio, token):
    """检查一轮，返回失败项列表。"""
    failures = []
    for live_rel, local_path in assets:
        try:
            local_size = os.path.getsize(local_path)
        except OSError as e:
            failures.append({
                'asset': live_rel, 'status': '-', 'local': 0, 'live': 0,
                'etag': '-', 'cache': '-', 'error': f'本地文件不可读: {e}',
            })
            continue
        if local_size <= 0:
            failures.append({
                'asset': live_rel, 'status': '-', 'local': 0, 'live': 0,
                'etag': '-', 'cache': '-', 'error': '本地文件为 0 字节',
            })
            continue

        live_url = _cache_busted(urljoin(base_url, live_rel), token)
        status, body, headers, err = _fetch(live_url, timeout)
        live_size = len(body)
        min_size = max(1, int(local_size * min_ratio))
        problem = ''
        if err:
            problem = err
        elif status != 200:
            problem = f'HTTP {status}'
        elif live_size == 0:
            problem = '响应体为 0 字节'
        elif live_size < min_size:
            problem = f'响应体偏小（{live_size} < 本地 {local_size} 的 {min_ratio:.0%}）'
        if problem:
            failures.append({
                'asset': live_rel,
                'status': status,
                'local': local_size,
                'live': live_size,
                'etag': headers.get('ETag', '-') if headers else '-',
                'cache': headers.get('X-Cache', '-') if headers else '-',
                'error': problem,
            })
    return failures


def _print_failure(f):
    print(f'[PAGES-SMOKE] {f["asset"]}: {f["error"]} '
          f'| local={f["local"]}B live={f["live"]}B '
          f'| status={f["status"]} etag={f["etag"]} cache={f["cache"]}')


def main(argv=None):
    ap = argparse.ArgumentParser(description='部署后检查 GitHub Pages 关键资源')
    ap.add_argument('--base-url', required=True, help='Pages 首页 URL，如 https://x/y/')
    ap.add_argument('--site-dir', default=DEFAULT_SITE, help='本地 site 目录')
    ap.add_argument('--attempts', type=int, default=6, help='总尝试次数（含首次）')
    ap.add_argument('--interval', type=float, default=10, help='两次尝试间隔秒数')
    ap.add_argument('--timeout', type=float, default=20, help='单次请求超时秒数')
    ap.add_argument('--min-ratio', type=float, default=0.9,
                    help='线上大小相对本地的最小比例')
    args = ap.parse_args(argv)

    if args.attempts < 1:
        ap.error('--attempts 必须 >= 1')
    base_url = args.base_url if args.base_url.endswith('/') else args.base_url + '/'
    try:
        assets = collect_assets(args.site_dir)
    except Exception as e:
        print(f'::error::[PAGES-SMOKE] 无法读取本地站点资源: {e}', file=sys.stderr)
        return 1

    token = uuid.uuid4().hex
    failures = []
    for attempt in range(1, args.attempts + 1):
        failures = _check_once(base_url, assets, args.timeout, args.min_ratio, token)
        if not failures:
            print(f'[PAGES-SMOKE] {len(assets)} 个关键资源全部正常'
                  f'（第 {attempt}/{args.attempts} 次检查）')
            return 0
        print(f'[PAGES-SMOKE] 第 {attempt}/{args.attempts} 次检查失败：'
              f'{len(failures)} 个资源异常')
        for f in failures:
            _print_failure(f)
        if attempt < args.attempts:
            time.sleep(args.interval)

    for f in failures:
        print(f'::error::[PAGES-SMOKE] {f["asset"]} 检查失败：{f["error"]} '
              f'| local={f["local"]}B live={f["live"]}B '
              f'| status={f["status"]} etag={f["etag"]} cache={f["cache"]}')
    print(f'[PAGES-SMOKE] 连续 {args.attempts} 次检查失败，终止', file=sys.stderr)
    return 1


if __name__ == '__main__':
    sys.exit(main())
