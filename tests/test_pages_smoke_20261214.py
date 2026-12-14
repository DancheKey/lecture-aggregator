#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""部署后 Pages 资源检查的离线回归（2026-12-14）。

覆盖：
  · 全部关键资源正常 → 退出 0；
  · 某个 JS 返回 200 但 0 字节 → 退出 1；
  · 某个 JS 被截断 → 退出 1；
  · 首次 0 字节、重试后恢复 → 退出 0；
  · deploy.yml / daily.yml 都接入检查，且重试条件只允许一次。

本地 HTTP 服务 + 临时 site 目录，零外网、零密钥。
运行：python tests/test_pages_smoke_20261214.py
"""
import io
import os
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlsplit

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'scripts'))
import check_pages_assets as C  # noqa: E402


def _handler_factory(root, overrides):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.0'

        def log_message(self, *args):
            pass

        def do_GET(self):
            rel = unquote(urlsplit(self.path).path).lstrip('/') or 'index.html'
            self.hits[rel] = self.hits.get(rel, 0) + 1
            ov = overrides.get(rel)
            if callable(ov):
                status, body = ov(self.hits[rel])
            elif ov is not None:
                status, body = ov
            else:
                try:
                    with open(os.path.join(root, rel), 'rb') as f:
                        body = f.read()
                    status = 200
                except OSError:
                    status, body = 404, b'not found'
            self.send_response(status)
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    Handler.hits = {}
    return Handler


class PagesSmokeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.site = os.path.join(self.tmp.name, 'site')
        os.makedirs(os.path.join(self.site, 'lectures', 'detail'))
        self._write('index.html',
                    '<link rel="stylesheet" href="style.css">'
                    '<script defer src="app.js?v=1"></script>')
        self._write('style.css', 'body{color:red}')
        self._write('app.js', 'console.log("ok");')
        for rel in C.DATA_ASSETS:
            self._write(rel, '{"data":[]}')

        self.overrides = {}
        handler = _handler_factory(self.site, self.overrides)
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = 'http://127.0.0.1:%d/' % self.server.server_address[1]
        self.handler = handler

    def _write(self, rel, text):
        path = os.path.join(self.site, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'w', encoding='utf-8', newline='\n') as f:
            f.write(text)

    def _run(self, attempts=1):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = C.main([
                '--base-url', self.base,
                '--site-dir', self.site,
                '--attempts', str(attempts),
                '--interval', '0',
            ])
        return rc, out.getvalue() + err.getvalue()

    def test_01_全部资源正常(self):
        rc, out = self._run()
        self.assertEqual(rc, 0, out)
        self.assertIn('全部正常', out)
        # 首页引用的 JS/CSS 与核心数据都被检查
        for rel in ('index.html', 'app.js', 'style.css', 'lectures.json',
                    'lectures/latest.json', 'lectures/chunks.json',
                    'lectures/stats.json', 'lectures/detail/manifest.json'):
            self.assertIn(rel, self.handler.hits)

    def test_02_零字节资源失败(self):
        self.overrides['app.js'] = (200, b'')
        rc, out = self._run()
        self.assertEqual(rc, 1)
        self.assertIn('::error::[PAGES-SMOKE] app.js', out)
        self.assertIn('响应体为 0 字节', out)

    def test_03_截断资源失败(self):
        self.overrides['app.js'] = (200, b'x')
        rc, out = self._run()
        self.assertEqual(rc, 1)
        self.assertIn('响应体偏小', out)

    def test_04_首次失败重试后恢复(self):
        full = b'console.log("ok");'

        def flaky(hit):
            return (200, b'') if hit == 1 else (200, full)

        self.overrides['app.js'] = flaky
        rc, out = self._run(attempts=2)
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.handler.hits['app.js'], 2)
        self.assertIn('第 1/2 次检查失败', out)
        self.assertIn('第 2/2 次检查', out)

    def test_05_两个workflow都接入且只触发一次(self):
        for rel in ('.github/workflows/deploy.yml', '.github/workflows/daily.yml'):
            with open(os.path.join(ROOT, rel), encoding='utf-8') as f:
                text = f.read()
            with self.subTest(workflow=rel):
                self.assertIn('check_pages_assets.py', text)
                self.assertIn('smoke_retry', text)
                self.assertIn("smoke_retry != 'true'", text)
                self.assertEqual(text.count('gh workflow run deploy.yml'), 1,
                                 '每个 workflow 只能有一个自动重部署入口，防止循环')
                if rel.endswith('deploy.yml'):
                    # 重试入口必须是 workflow_dispatch 的显式布尔输入
                    self.assertIn('type: boolean', text)
                    self.assertIn('actions: write', text)

    def test_06_daily部署job有触发权限(self):
        with open(os.path.join(ROOT, '.github/workflows/daily.yml'),
                  encoding='utf-8') as f:
            text = f.read()
        self.assertIn('actions: write', text)
        self.assertNotIn('actions: read      # 确认 github-pages', text)


if __name__ == '__main__':
    unittest.main(verbosity=2)
