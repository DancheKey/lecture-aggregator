#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""单场讲座静态落地页 + JSON-LD Event 门禁（2026-12-05）。

站点是纯 SPA，讲座内容全在 JSON 里，搜索引擎抓不到；本门禁锁住
「有可索引的静态页」「结构化数据字段取自数据层原文」「sitemap 覆盖」三件事。
"""
import glob
import hashlib
import json
from datetime import datetime, timedelta
import os
import re
import sys
import unittest
import xml.etree.ElementTree as ET

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'scripts'))
import generate_frontend_data as G  # noqa: E402

SITE_BASE = 'https://danchekey.github.io/lecture-aggregator/'
EVENT_DIR = os.path.join(ROOT, 'site', 'e')
SITEMAP = os.path.join(ROOT, 'site', 'sitemap.xml')


def read_text(path):
    with open(path, encoding='utf-8') as f:
        return f.read()


class EventPagesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.files = sorted(glob.glob(os.path.join(EVENT_DIR, '*.html')))
        cls.data = json.loads(read_text(os.path.join(ROOT, 'data', 'lectures.json')))['data']
        cls.by_file = {}
        for r in cls.data:
            ck = G.count_key(r)
            if not G._event_start_iso(r):
                continue
            h = hashlib.sha256(ck.encode('utf-8')).hexdigest()[:12] + '.html'
            cls.by_file[h] = r

    def test_01_生成了事件页且命名与计数键一致(self):
        if not self.files:
            self.skipTest('尚未生成 site/e/*.html')
        self.assertGreaterEqual(len(self.files), 50)
        unknown = [os.path.basename(p) for p in self.files
                   if os.path.basename(p) not in self.by_file]
        self.assertEqual(unknown, [], f'文件名与计数键对不上: {unknown[:5]}')

    def test_02_每页都有可解析的JSONLD_Event(self):
        if not self.files:
            self.skipTest('尚未生成 site/e/*.html')
        bad = []
        for p in self.files:
            html = read_text(p)
            m = re.search(r'<script type="application/ld\+json">\s*(.*?)\s*</script>',
                          html, re.S)
            if not m:
                bad.append((os.path.basename(p), '无 JSON-LD'))
                continue
            try:
                ld = json.loads(m.group(1))
            except Exception as e:
                bad.append((os.path.basename(p), 'JSON 非法:' + str(e)))
                continue
            if ld.get('@type') != 'Event' or not ld.get('name') or not ld.get('startDate'):
                bad.append((os.path.basename(p), '缺 @type/name/startDate'))
                continue
            # 字段须取自数据层原文，不得被改写
            rec = self.by_file[os.path.basename(p)]
            expect = (rec.get('topic') or rec.get('title') or '').strip() or '学术讲座'
            if ld['name'] != expect:
                bad.append((os.path.basename(p), 'name 与源数据不一致'))
        self.assertEqual(bad, [], f'JSON-LD 异常: {bad[:5]}')

    def test_03_静态正文可被无JS抓取器读到(self):
        if not self.files:
            self.skipTest('尚未生成 site/e/*.html')
        for p in self.files[:20]:
            html = read_text(p)
            self.assertIn('<h1>', html, p)
            self.assertNotIn('{{', html, f'{p} 残留 Vue 插值，不是静态页')

    def test_04_sitemap覆盖全部事件页且用绝对URL(self):
        if not self.files:
            self.skipTest('尚未生成 site/e/*.html')
        xml = ET.parse(SITEMAP).getroot()
        ns = {'s': 'http://www.sitemaps.org/schemas/sitemap/0.9'}
        locs = [e.text for e in xml.findall('s:url/s:loc', ns)]
        expected = {SITE_BASE + 'e/' + os.path.basename(p) for p in self.files}
        missing = expected - set(locs)
        self.assertEqual(missing, set(), f'sitemap 漏了 {len(missing)} 个事件页')
        self.assertTrue(all(u.startswith(SITE_BASE) for u in locs),
                        'sitemap 必须是带子路径的绝对 URL')

    def test_05_窗口外讲座不生成页(self):
        if not self.files:
            self.skipTest('尚未生成 site/e/*.html')
        cutoff = (datetime.now(G.CST).date() -
                  timedelta(days=G.EVENT_WINDOW_DAYS)).isoformat()
        old = [r for r in self.data
               if str(r.get('lectureStart') or '')[:10] < cutoff]
        made = {hashlib.sha256(G.count_key(r).encode()).hexdigest()[:12] + '.html'
                for r in old}
        overlap = made & {os.path.basename(p) for p in self.files}
        self.assertEqual(overlap, set(), f'窗口外讲座不该有落地页: {list(overlap)[:3]}')

    def test_06_JSONLD不因摘要里的脚本闭合标签而破损(self):
        # 生成器把 '<' 转成 \u003c，保证摘要里的 </script> 不会截断 JSON-LD 块
        src = read_text(os.path.join(ROOT, 'scripts', 'generate_frontend_data.py'))
        self.assertIn("replace('<', '\\\\u003c')", src,
                      'JSON-LD 缺少 < 转义，外部数据里的 </script> 会打断结构化数据')

    def test_07_调用生成器的测试必须隔离事件页写入(self):
        """2026-12-05 事故：一致性测试调 gen.main() 未 mock write_event_pages，
        用一条假数据清空了真实 site/e/ 的 169 个事件页，deploy 上传后公网全 404。
        门禁：凡调用生成器 main() 的测试函数，必须同时隔离 write_event_pages。"""
        import ast
        bad = []
        for path in sorted(glob.glob(os.path.join(ROOT, 'tests', '*.py'))):
            src = read_text(path)
            tree = ast.parse(src)
            for fn in (n for n in ast.walk(tree)
                       if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))):
                body = ast.get_source_segment(src, fn) or ''
                calls_main = any(
                    isinstance(n, ast.Call)
                    and isinstance(n.func, ast.Attribute)
                    and n.func.attr == 'main'
                    and isinstance(n.func.value, ast.Name)
                    and n.func.value.id in ('gen', 'mod')
                    for n in ast.walk(fn))
                if calls_main and 'write_event_pages' not in body:
                    bad.append(f'{os.path.basename(path)}:{fn.lineno} {fn.name}')
        self.assertEqual(bad, [], '以下测试调用生成器 main() 却未隔离事件页写入: ' + str(bad))


if __name__ == '__main__':
    unittest.main()
