# -*- coding: utf-8 -*-
"""列表页 HTML 注释内日期的抽取 + PAGESTOP 无候选页停止（2026-12-23）。

背景（12-22 20:40 班次告警，run 51059938381）：国际交流合作处列表页把每条目的
发布日期 meta 整段注释掉（`<!-- <li><a href="..."><i class="fas fa-clock"></i>
2026-03-24</a></li> -->`），`_build_item_date_map` 只读可见文本 → 抽不到日期 →
增量翻页的 PAGESTOP 停止判据永不触发，每轮把整站 38 页翻到底；12-22 翻页途中
撞上 runner 出口 `OSError(101) Network is unreachable`，整个源判失败、全局水位
冻结、gate 报红。

两处修复（缺一不可）：
  ① `_build_item_date_map` 回退解析条目容器内的 HTML 注释日期，只采信 href 指向
     本条目的注释，优先带 fa-clock 的发布日期注释（避免摘要里的日期误当发布日期）。
  ② PAGESTOP 的「整页已处理」判据：本页无候选链接（collect_links 过滤后为空）
     也算已处理——该源整源都是非讲座通知，候选恒 0，旧判据要求非空导致即使日期
     可读也停不下来。

零网络、零磁盘写入。
"""
import importlib.util
import os
import unittest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load_scraper():
    path = os.path.join(_ROOT, 'scraper', 'scraper.py')
    spec = importlib.util.spec_from_file_location('scraper.scraper', path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


P = _load_scraper()

LIST = 'http://t.scnu.edu.cn/notice/'


def _io_item(url, date, title='关于申请国家留学基金委项目的通知'):
    """国际交流合作处风格条目：日期只在注释里（可见文本只有标题）。"""
    return (
        '<div class="single-item"><div class="item"><div class="info">'
        f'<h3><a href="{url}" target="_blank">{title}</a></h3>'
        f'<!-- <div class="fix"><p>摘要</p></div>'
        f'<a href="{url}" target="_blank">查看详情</a> -->'
        '<div class="meta">'
        f'<!-- <ul><li><a href="{url}" target="_blank">'
        f'<i class="fas fa-clock"></i> {date}</a></li></ul> -->'
        '</div></div></div></div>'
    )


def _page(items_html, next_href=None):
    nxt = f'<a href="{next_href}">下一页</a>' if next_href else ''
    return f'<html><body>{items_html}<div class="pagi">{nxt}</div></body></html>'


class CommentItemDateTest(unittest.TestCase):
    def test_01_注释日期可抽取(self):
        html = _page(_io_item('http://t.scnu.edu.cn/a/20261015/2166.html', '2026-10-15'))
        m = P._build_item_date_map(html, LIST, LIST, 'auto')
        self.assertEqual(m, {'http://t.scnu.edu.cn/a/20261015/2166.html': '2026-10-15'})

    def test_02_优先fa_clock注释而非摘要日期(self):
        url = 'http://t.scnu.edu.cn/a/20261015/2166.html'
        html = ('<html><body><div class="info">'
                f'<h3><a href="{url}">通知</a></h3>'
                # 摘要注释里提到另一个日期、无 fa-clock
                f'<!-- <div class="fix"><p>报名截止 2026-09-01</p></div>'
                f'<a href="{url}">查看详情</a> -->'
                # 发布日期注释带 fa-clock
                f'<!-- <ul><li><a href="{url}"><i class="fas fa-clock"></i> '
                f'2026-10-15</a></li></ul> -->'
                '</div></body></html>')
        m = P._build_item_date_map(html, LIST, LIST, 'auto')
        self.assertEqual(m[url], '2026-10-15', '应取 fa-clock 的发布日期，不取摘要里的日期')

    def test_03_注释href指向别的条目时不串用(self):
        url = 'http://t.scnu.edu.cn/a/20261015/2166.html'
        other = 'http://t.scnu.edu.cn/a/20261001/2100.html'
        html = ('<html><body><div class="info">'
                f'<h3><a href="{url}">通知</a></h3>'
                f'<!-- <ul><li><a href="{other}"><i class="fas fa-clock"></i> '
                f'2026-10-01</a></li></ul> -->'
                '</div></body></html>')
        m = P._build_item_date_map(html, LIST, LIST, 'auto')
        self.assertNotIn(url, m, '注释里的日期属于别的条目，不得挪用')

    def test_04_可见日期优先于注释(self):
        url = 'http://t.scnu.edu.cn/a/20261015/2166.html'
        html = ('<html><body><div class="info">'
                f'<h3><a href="{url}">通知</a></h3>'
                '<span>2026-01-01</span>'
                f'<!-- <ul><li><a href="{url}"><i class="fas fa-clock"></i> '
                f'2020-05-05</a></li></ul> -->'
                '</div></body></html>')
        m = P._build_item_date_map(html, LIST, LIST, 'auto')
        self.assertEqual(m[url], '2026-01-01', '可见文本已有日期时保持原行为')


class PagesTopNoCandidateTest(unittest.TestCase):
    """模拟 io 源：整页无候选（标题非讲座），第 1 页日期新、第 2 页整页早于基线。"""

    def _run(self, with_comment_dates):
        m = P
        base = 'http://t.scnu.edu.cn'
        u1 = base + '/notice/'
        u2 = base + '/notice/2.html'
        u3 = base + '/notice/3.html'
        url1 = base + '/a/20261015/2166.html'
        url2 = base + '/a/20200805/1550.html'
        url3 = base + '/a/20190101/1000.html'
        if with_comment_dates:
            items1 = _io_item(url1, '2026-10-15')
            items2 = _io_item(url2, '2020-08-05')
        else:
            # 对照：日期不可见也不可抽取 → 不应停止翻页
            items1 = f'<h3><a href="{url1}">关于申请项目的通知</a></h3>'
            items2 = f'<h3><a href="{url2}">关于申请项目的通知</a></h3>'
        pages = {
            u1: _page(items1, '/notice/2.html'),
            u2: _page(items2, '/notice/3.html'),
            u3: _page(_io_item(url3, '2019-01-01')),
        }
        fetched = []
        orig = (m.fetch, m.parse_detail, m.time.sleep, m._can_fetch)
        m._can_fetch = lambda url, allowed_domains=None: True
        m.time.sleep = lambda *_a, **_k: None

        def fake_fetch(url, _retries=3, allowed_domains=None, status_out=None):
            fetched.append(url)
            return pages.get(url)

        def fake_parse_detail(d, href, name, campus, year, list_title='', **kwargs):
            return {'sourceUrl': href, 'listTitle': list_title, 'title': list_title}

        m.fetch = fake_fetch
        m.parse_detail = fake_parse_detail
        try:
            src = {'name': '测试源', 'campus': '校级', 'base': base,
                   'list_urls': ['http://t.scnu.edu.cn/notice/']}
            local, err = m._process_source(src, 2026, set(), True,
                                           src_latest_date='2020-11-05')
            return fetched, err, local, (u1, u2, u3)
        finally:
            m.fetch, m.parse_detail, m.time.sleep, m._can_fetch = orig

    def test_05_整页早于基线且无候选_停止翻页(self):
        fetched, err, local, (u1, u2, u3) = self._run(with_comment_dates=True)
        self.assertIsNone(err)
        self.assertIn(u1, fetched)
        self.assertIn(u2, fetched)
        self.assertNotIn(u3, fetched,
                         '第 2 页整页日期早于基线且无候选链接，应触发 PAGESTOP 停止翻页')

    def test_06_抽不到日期时不停_对照(self):
        fetched, err, local, (u1, u2, u3) = self._run(with_comment_dates=False)
        self.assertIsNone(err)
        self.assertIn(u3, fetched, '日期抽不到时保持原行为：宁可多翻不漏抓')


if __name__ == '__main__':
    unittest.main()
