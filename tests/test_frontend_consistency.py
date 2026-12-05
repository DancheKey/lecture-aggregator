#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
前端切片一致性守卫（2026-08-05 体检修复 中等-19/M5）。

背景：server.py 的 `_attach_unit_types` / `_load_excluded`（本地 /api/lectures 下发）
与 scripts/generate_frontend_data.py 的 `with_unit()` / `load_excluded()`（公网静态切片）
是两份「手工复制的实现」，代码注释声称二者必须严格一致，但此前没有任何测试守卫——
今天一致，下次单边修改就会静默漂移（本地下发与公网展示行为分叉）。

本测试用同一份数据分别跑两条路径，断言输出逐条相等：
  1) 合成小数据集（覆盖边界：同 URL 同天多场=session / 跨天=期 / 无日期 / 无 lectureIndex）；
  2) 真实 data/lectures.json（仓库内必有；全量回归）。

运行：python tests/test_frontend_consistency.py
"""
import hashlib
import importlib.util
import json
import os
import re
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_PATH = os.path.join(ROOT, 'data', 'lectures.json')


def _load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


gen = _load_module('gen_frontend', os.path.join(ROOT, 'scripts', 'generate_frontend_data.py'))
srv = _load_module('server_mod', os.path.join(ROOT, 'server.py'))
scr = _load_module('scraper_mod', os.path.join(ROOT, 'scraper', 'scraper.py'))


def _pipeline_gen(data, excluded):
    """generate_frontend_data 路径：过滤 excluded → 构 url_dates → with_unit。

    2026-11-11：地点分流闸门由 main() 对过滤后的 data 预计算一次再传给
    with_unit()。这里必须对同一份 rows 做同样的预计算，才能与
    server._attach_unit_types（内部自算 venue_blocked）逐条对齐；
    漏传会让公网切片少掉 `vf: 0`，正是本文件要拦的两端分叉。
    """
    rows = [r for r in data if (r.get('sourceUrl') or '') not in excluded]
    url_dates = {}
    for item in rows:
        u = item.get('sourceUrl') or ''
        d = (item.get('lectureStart') or '')[:10]
        url_dates.setdefault(u, set())
        if d:
            url_dates[u].add(d)
    venue_blocked = gen.venue_blocked_groups(rows)
    return [gen.with_unit(item, url_dates, venue_blocked) for item in rows]


def _pipeline_srv(data, excluded):
    """server.py 路径：过滤 excluded → _attach_unit_types。"""
    rows = [r for r in data if (r.get('sourceUrl') or '') not in excluded]
    return srv._attach_unit_types(rows)


SYNTHETIC = [
    # 同 URL 同一天两场 → session（场）
    {'sourceUrl': 'http://a.scnu.edu.cn/x/1.html', 'lectureStart': '2026-09-01 15:00:00',
     'lectureIndex': 1, 'isMultiLecture': True, 'title': '同日第一场'},
    {'sourceUrl': 'http://a.scnu.edu.cn/x/1.html', 'lectureStart': '2026-09-01 19:00:00',
     'lectureIndex': 2, 'isMultiLecture': True, 'title': '同日第二场'},
    # 同 URL 跨天分期 → issue（期）
    {'sourceUrl': 'http://b.scnu.edu.cn/y/2.html', 'lectureStart': '2026-09-02 15:00:00',
     'lectureIndex': 1, 'isMultiLecture': True, 'title': '系列第一期'},
    {'sourceUrl': 'http://b.scnu.edu.cn/y/2.html', 'lectureStart': '2026-09-09 15:00:00',
     'lectureIndex': 2, 'isMultiLecture': True, 'title': '系列第二期'},
    # 无 lectureIndex：两条路径都必须原样透传（不附加 unitType）
    {'sourceUrl': 'http://c.scnu.edu.cn/z/3.html', 'lectureStart': '2026-09-03 10:00:00',
     'title': '普通单场讲座'},
    # 有 lectureIndex 但全组无日期：dates 为空集 → 两条路径都应判 issue
    {'sourceUrl': 'http://d.scnu.edu.cn/w/4.html', 'lectureIndex': 1,
     'isMultiLecture': True, 'title': '无日期分期'},
    # 实际举办校区推导（2026-10-13 用户拍板）：校级+location 命中 → actualCampus
    {'sourceUrl': 'http://e.scnu.edu.cn/v/5.html', 'lectureStart': '2026-09-05 15:00:00',
     'campus': '校级', 'location': '大学城校园文1栋模拟法庭', 'title': '校级大学城场'},
    # 南海校区归入佛山（2026-10-13 用户裁定）
    {'sourceUrl': 'http://f.scnu.edu.cn/v/6.html', 'lectureStart': '2026-09-06 15:00:00',
     'campus': '校级', 'location': '南海校区多功能会议厅', 'title': '校级南海场'},
    # 校级但 location 无校区关键词 → 不推导（举办地未知，仍归校级）
    {'sourceUrl': 'http://g.scnu.edu.cn/v/7.html', 'lectureStart': '2026-09-07 15:00:00',
     'campus': '校级', 'location': '待公布', 'title': '校级无地点场'},
    # 非校级（归口即校区级单位）→ 不推导，哪怕 location 含校区词
    {'sourceUrl': 'http://h.scnu.edu.cn/v/8.html', 'lectureStart': '2026-09-08 15:00:00',
     'campus': '石牌', 'location': '石牌校园教育科学学院125室', 'title': '石牌学院场'},
    # 建筑/单位名推导（2026-10-13 用户裁定三条：桃李园→石牌、心理学院→石牌、文二栋→大学城）
    {'sourceUrl': 'http://i.scnu.edu.cn/v/9.html', 'lectureStart': '2026-09-09 15:00:00',
     'campus': '校级', 'location': '桃李园三楼高明厅', 'title': '校级桃李园场'},
    {'sourceUrl': 'http://j.scnu.edu.cn/v/10.html', 'lectureStart': '2026-09-10 15:00:00',
     'campus': '校级', 'location': '心理学院520报告厅', 'title': '校级心理学院场'},
    {'sourceUrl': 'http://k.scnu.edu.cn/v/11.html', 'lectureStart': '2026-09-11 15:00:00',
     'campus': '校级', 'location': '文二栋536', 'title': '校级文二栋场'},
    # 优先级：显式校区词先于建筑名（「大学城校园心理学院…」归大学城，不归石牌）
    {'sourceUrl': 'http://l.scnu.edu.cn/v/12.html', 'lectureStart': '2026-09-12 15:00:00',
     'campus': '校级', 'location': '大学城校园心理学院301', 'title': '校级显式优先场'},
    # 建筑/单位名扩展（2026-10-13 用户追加裁定：田家炳/会议厅/课室大楼/教学楼/
    # 文科楼/国际文化学院/天河校区→石牌，先进光电子/政管/体科院→大学城）
    {'sourceUrl': 'http://m.scnu.edu.cn/v/13.html', 'lectureStart': '2026-09-13 15:00:00',
     'campus': '校级', 'location': '田家炳教育书院301', 'title': '校级田家炳场'},
    {'sourceUrl': 'http://n.scnu.edu.cn/v/14.html', 'lectureStart': '2026-09-14 15:00:00',
     'campus': '校级', 'location': '体育科学学院报告厅', 'title': '校级体科战场'},
    {'sourceUrl': 'http://o.scnu.edu.cn/v/15.html', 'lectureStart': '2026-09-15 15:00:00',
     'campus': '校级', 'location': '天河校区科学楼', 'title': '校级天河场'},
    # 共现强证据词（2026-10-13 用户原则「学院按所在校区」+ 共现统计：地理科学学院
    # →石牌 75 次 100%）
    {'sourceUrl': 'http://p.scnu.edu.cn/v/16.html', 'lectureStart': '2026-09-16 15:00:00',
     'campus': '校级', 'location': '地理科学学院101阶梯教室', 'title': '校级地科场'},
    # 教师发展中心→石牌（用户 2026-10-13 二次裁定）先于括号内「网络教育学院」：
    # 建筑名表按序扫描；网络教育学院亦归石牌（用户三次裁定，推翻早前共现→佛山推定）
    {'sourceUrl': 'http://q.scnu.edu.cn/v/17.html', 'lectureStart': '2026-09-17 15:00:00',
     'campus': '校级', 'location': '教师发展中心206课室(网络教育学院二楼)', 'title': '校级网教场'},
    # 2026-10-13 用户裁定补充：文学院→大学城、国际商学院→佛山（学院按所在校区）
    {'sourceUrl': 'http://r.scnu.edu.cn/v/18.html', 'lectureStart': '2026-09-18 15:00:00',
     'campus': '校级', 'location': '文学院报告厅', 'title': '校级文学院场'},
    {'sourceUrl': 'http://s.scnu.edu.cn/v/19.html', 'lectureStart': '2026-09-19 15:00:00',
     'campus': '校级', 'location': '国际商学院学术报告厅', 'title': '校级国商场'},
    {'sourceUrl': 'http://t.scnu.edu.cn/v/20.html', 'lectureStart': '2026-09-20 15:00:00',
     'campus': '校级', 'location': '校史文博馆一楼展厅', 'title': '校级文博馆场'},
    # 线上举办（2026-10-13 用户要求加「线上」标签）：location 写参会方式即 isOnline
    {'sourceUrl': 'http://u.scnu.edu.cn/v/21.html', 'lectureStart': '2026-09-21 15:00:00',
     'campus': '大学城', 'location': '腾讯会议 295-390-567', 'title': '线上腾讯会议场'},
    {'sourceUrl': 'http://v.scnu.edu.cn/v/22.html', 'lectureStart': '2026-09-22 15:00:00',
     'campus': '石牌', 'location': '线上', 'title': '线上裸词场'},
]


class ConsistencyTest(unittest.TestCase):

    def test_synthetic_pipelines_equal(self):
        """合成数据集：两条实现输出必须逐条相等（含 unitType 与透传行为）。"""
        excluded = set()
        got_gen = _pipeline_gen([dict(r) for r in SYNTHETIC], excluded)
        got_srv = _pipeline_srv([dict(r) for r in SYNTHETIC], excluded)
        self.assertEqual(len(got_gen), len(got_srv))
        for i, (e, a) in enumerate(zip(got_gen, got_srv)):
            self.assertEqual(e, a, f'合成用例第 {i} 条两条路径输出不一致：\ngen={e}\nsrv={a}')
        # 边界语义抽查（防两条实现「一起错」：显式锁定期望行为）
        self.assertEqual(got_gen[0].get('unitType'), 'session')   # 同天多场 → 场
        self.assertEqual(got_gen[2].get('unitType'), 'issue')     # 跨天分期 → 期
        self.assertNotIn('unitType', got_gen[4])                  # 无 lectureIndex → 不标注
        self.assertEqual(got_gen[5].get('unitType'), 'issue')     # 无日期 → 期（与现状一致）
        # 实际举办校区推导（2026-10-13 用户拍板）：显式锁语义，防「两边一起错」
        self.assertEqual(got_gen[6].get('actualCampus'), '大学城')
        self.assertEqual(got_gen[7].get('actualCampus'), '佛山')  # 南海归佛山
        self.assertNotIn('actualCampus', got_gen[8])              # 无关键词不推导
        self.assertNotIn('actualCampus', got_gen[9])              # 非校级不推导
        # 两条路径必须同产该字段（单边接入即漂移，全量回归兜底之外再显式锁一对）
        self.assertEqual(got_gen[6].get('actualCampus'), got_srv[6].get('actualCampus'))
        self.assertEqual(got_gen[7].get('actualCampus'), got_srv[7].get('actualCampus'))
        # 建筑/单位名推导（2026-10-13 用户裁定三条）
        self.assertEqual(got_gen[10].get('actualCampus'), '石牌')   # 桃李园
        self.assertEqual(got_gen[11].get('actualCampus'), '石牌')   # 心理学院
        self.assertEqual(got_gen[12].get('actualCampus'), '大学城')  # 文二栋
        # 显式校区词优先于建筑名（防优先级反转）
        self.assertEqual(got_gen[13].get('actualCampus'), '大学城')
        # 建筑/单位名扩展（2026-10-13 用户追加裁定）
        self.assertEqual(got_gen[14].get('actualCampus'), '石牌')    # 田家炳教育书院
        self.assertEqual(got_gen[15].get('actualCampus'), '大学城')  # 体育科学学院
        self.assertEqual(got_gen[16].get('actualCampus'), '石牌')    # 天河校区归石牌
        self.assertEqual(got_gen[17].get('actualCampus'), '石牌')    # 地理科学学院（共现强证据）
        # 教师发展中心（石牌）优先于括号内「网络教育学院」；后者亦归石牌（用户三次裁定）
        self.assertEqual(got_gen[18].get('actualCampus'), '石牌')
        self.assertEqual(got_gen[19].get('actualCampus'), '大学城')  # 文学院（用户裁定）
        self.assertEqual(got_gen[20].get('actualCampus'), '佛山')    # 国际商学院（用户裁定）
        self.assertEqual(got_gen[21].get('actualCampus'), '石牌')    # 校史文博馆（用户裁定）
        # 线上举办：location 为参会方式即 True；实体地点不写字段（缺省即否）
        self.assertTrue(got_gen[22].get('isOnline'))                 # 腾讯会议
        self.assertTrue(got_gen[23].get('isOnline'))                 # 裸「线上」
        self.assertNotIn('isOnline', got_gen[21])                    # 实体地点不写
        self.assertEqual(got_gen[22].get('isOnline'), got_srv[22].get('isOnline'))
        self.assertEqual(got_gen[11].get('actualCampus'), got_srv[11].get('actualCampus'))
        self.assertEqual(got_gen[12].get('actualCampus'), got_srv[12].get('actualCampus'))
        self.assertEqual(got_gen[15].get('actualCampus'), got_srv[15].get('actualCampus'))

    def test_excluded_filter_equal(self):
        """排除名单读取：三条路径必须返回相同集合（generate ↔ server ↔ scraper）。"""
        gen_ex = gen.load_excluded()
        srv_ex = srv.load_excluded()
        scr_ex = scr.load_excluded()
        self.assertEqual(gen_ex, srv_ex, 'generate ↔ server 排除名单不一致')
        self.assertEqual(gen_ex, scr_ex, 'generate ↔ scraper 排除名单不一致')

    def test_speaker_keys_semantics(self):
        """speakerKeys 语义显式断言（2026-09-10）。

        与上面几条的关系须知：test_synthetic_pipelines_equal 与
        test_real_data_pipelines_equal 的「逐条全字段相等」其实已经**隐式**覆盖了
        speakerKeys —— 只要两条实现都产出该字段，取值不同就会失败。那部分是有效的。
        但它只能证明「两边算得一样」，证明不了「算得对」：若某次把两侧同时改错
        （例如分隔符词表一起删掉、后缀表一起改坏），全字段比较会双双通过。
        本用例因此单独锁定取值语义，专门防这种「一起错」。

        期望语义（两条实现须完全一致）：
          单人      -> 1 键
          多人      -> 逐人各一键，且键中不含分隔符
          职称后缀  -> 剥除（'李明教授' -> '李明'）
          空 / None -> 空数组
        """
        cases = [
            ('张三', ['张三']),
            ('黄加耀, 刘轩奕', ['黄加耀', '刘轩奕']),
            ('魏文娅、傅承哲', ['魏文娅', '傅承哲']),
            ('张三、李四、王五', ['张三', '李四', '王五']),
            ('李明教授', ['李明']),
            ('', []),
            (None, []),
        ]
        for name, want in cases:
            got_gen = gen.speaker_keys(name)
            got_srv = srv._speaker_keys(name)
            self.assertEqual(got_gen, want,
                             f'generate.speaker_keys({name!r}) 期望 {want}，实际 {got_gen}')
            self.assertEqual(got_srv, want,
                             f'server._speaker_keys({name!r}) 期望 {want}，实际 {got_srv}')

    def test_speaker_keys_no_separator_leak(self):
        """真实数据回归：speakerKeys 的每一项都不得残留多人分隔符。

        防的是「拆了但没拆干净」——如 'A、B' 只剥掉首段分隔符却把 '、' 留在键里，
        会让前端讲者聚合视图多出脏键（同一讲者聚不到一起）。数据侧全量扫描。
        """
        if not os.path.exists(DATA_PATH):
            self.fail('缺少 data/lectures.json——本测试要求仓库内存在主数据')
        with open(DATA_PATH, encoding='utf-8') as f:
            raw = json.load(f)
        data = raw.get('data', []) if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
        self.assertTrue(data, 'data/lectures.json 为空，无法做 speakerKeys 回归')
        bad = []
        for r in data:
            for k in gen.speaker_keys(r.get('speaker')):
                if any(sep in k for sep in ('、', ',', '，', '/')):
                    bad.append((k, r.get('sourceUrl')))
        self.assertEqual(bad, [], f'speakerKeys 残留分隔符 {len(bad)} 例：{bad[:5]}')

    def test_real_data_pipelines_equal(self):
        """真实 data/lectures.json：两条实现输出必须逐条相等（全量回归）。"""
        if not os.path.exists(DATA_PATH):
            self.fail('缺少 data/lectures.json——本测试要求仓库内存在主数据')
        with open(DATA_PATH, encoding='utf-8') as f:
            raw = json.load(f)
        data = raw.get('data', []) if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
        self.assertTrue(data, 'data/lectures.json 为空，无法做一致性回归')
        excluded = gen.load_excluded()
        got_gen = _pipeline_gen([dict(r) for r in data], excluded)
        got_srv = _pipeline_srv([dict(r) for r in data], excluded)
        self.assertEqual(len(got_gen), len(got_srv),
                         '过滤 excluded 后条数不一致（两边排除名单语义分叉）')
        for i, (e, a) in enumerate(zip(got_gen, got_srv)):
            self.assertEqual(e, a, f'data/lectures.json 第 {i} 条两条路径输出不一致')

    def test_public_split_vs_local_inline(self):
        """刻意差异的锁定：公网切片剥离长文本并带桶号，本地 /api/lectures 保持内联。

        2026-09-28 长文本按需加载：公网首屏主分片剥离 speakerBio/abstract
        （这两项占前端 JSON 的 68%），改由 lectures/detail/detail_XX.json 按需取。
        server.py 是本地开发服务器、直连本机无带宽成本，**有意**保持内联
        （少一次请求、调试时能直接看到全文）。

        上面 test_real_data_pipelines_equal 比的是 with_unit / _attach_unit_types
        这一层，够不到 main() 里的长文本分离——若不另立本用例，两端在
        「长文本怎么下发」上分叉将完全无人察觉。故显式锁定：
        差异存在可以，差异漂移不行。
        """
        if not os.path.exists(DATA_PATH):
            self.fail('缺少 data/lectures.json——本测试要求仓库内存在主数据')
        with open(DATA_PATH, encoding='utf-8') as f:
            raw = json.load(f)
        data = raw.get('data', []) if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
        excluded = gen.load_excluded()
        rows = [r for r in data if (r.get('sourceUrl') or '') not in excluded]

        # 本地（server.py）路径：长文本内联，且不带桶号 b
        local = _pipeline_srv([dict(r) for r in rows], set())
        self.assertTrue(any(r.get('speakerBio') or r.get('abstract') for r in local),
                        '本地路径已无内联长文本——若是有意改为分离，请同步前端按需加载与本用例')
        self.assertFalse(any('b' in r for r in local), '本地路径不应带桶号 b（本地无 detail 分片可取）')

        # 公网（generate main）路径：长文本被剥离，桶号 b 可回指到 detail 桶
        public, buckets = gen.split_long_text(_pipeline_gen([dict(r) for r in rows], set()))
        with_text = [r for r in public if 'b' in r]
        self.assertTrue(with_text, '公网路径无任何条目带桶号 b——长文本分离疑似失效')
        for r in public:
            self.assertNotIn('speakerBio', r, '公网主分片仍内联 speakerBio，未剥离')
            self.assertNotIn('abstract', r, '公网主分片仍内联 abstract，未剥离')
        # 每条带 b 的记录，在其指向的桶里必须能按同一 key 取回原文（防键口径分叉）
        by_key = {}
        for b, bucket_rows in enumerate(buckets):
            for row in bucket_rows:
                by_key[row['key']] = (b, row)
        checked = 0
        for r in with_text:
            key = gen.lt_key(r)
            self.assertIn(key, by_key, f'桶号 b={r["b"]} 的条目在 detail 分片里查不到：{key}')
            b, row = by_key[key]
            self.assertEqual(b, r['b'], f'桶号不一致：条目标 {r["b"]}，实存 {b}（{key}）')
            checked += 1
        self.assertEqual(checked, len(by_key),
                         'detail 桶里有主分片不存在的孤儿条目（键口径与前端 _ltKey 分叉）')
        # 桶号须与前端 _ltKey 口径一致。
        # ⚠ 这里只断言 Python 侧；真正的跨语言比对在 tests/js/app_ltkey_consistency.js
        #   （执行真实的 site/app.data.js._ltKey 并与 lt_key 逐条比对）。前端实现在
        #   app.data.js 而非 app.js——随前端分片拆分迁移，旧注释写 app.js 会误导定位。
        self.assertEqual(gen.lt_key({'sourceUrl': 'u', 'lectureIndex': 3}), 'u#3')
        self.assertEqual(gen.lt_key({'sourceUrl': 'u'}), 'u#')
        # 跨语言门禁必须在两侧流水线里都跑（否则改 JS 不会被发现）
        ltkey_js = os.path.join(ROOT, 'tests', 'js', 'app_ltkey_consistency.js')
        self.assertTrue(os.path.exists(ltkey_js),
                        '缺少 tests/js/app_ltkey_consistency.js —— '
                        '_ltKey 与 lt_key 的跨语言一致性将无人守护')


class ChunkVersioningTest(unittest.TestCase):
    """内容寻址分片、generation 混龄防护与 48 小时保留期回归。"""

    UPDATED = '2026-11-28T10:00:00+08:00'

    @staticmethod
    def canonical(value):
        return json.dumps(value, ensure_ascii=False, sort_keys=True,
                          separators=(',', ':')).encode('utf-8')

    @classmethod
    def digest(cls, value):
        return hashlib.sha256(cls.canonical(value)).hexdigest()

    @staticmethod
    def read_json(path):
        with open(path, encoding='utf-8') as f:
            return json.load(f)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.site_root = tmp.name
        self.chunk_dir = os.path.join(tmp.name, 'lectures')
        patcher = mock.patch.object(gen, 'SITE_DIR', self.chunk_dir)
        patcher.start()
        self.addCleanup(patcher.stop)

    def write_pair(self, data=None, buckets=None, updated_at=None):
        data = data if data is not None else [
            {'sourceUrl': 'https://x/1', 'title': '一'},
            {'sourceUrl': 'https://x/2', 'title': '二'},
        ]
        buckets = buckets if buckets is not None else [
            [], [{'key': 'https://x/1#', 'speakerBio': '简介', 'abstract': '摘要'}], [],
        ]
        updated_at = updated_at or self.UPDATED
        generation = gen.compute_generation(data, buckets)
        detail = gen.write_detail_chunks(buckets, updated_at, generation)
        chunks = gen.write_chunks(data, updated_at, generation, detail)
        return data, buckets, generation, detail, chunks

    def test_generation_deterministic_and_covers_full_data_and_detail(self):
        data = [{'sourceUrl': 'u', 'title': '标题'}]
        buckets = [[], [{'key': 'u#', 'abstract': '摘要'}]]
        first = gen.compute_generation(data, buckets)
        self.assertRegex(first, r'^[0-9a-f]{64}$')
        self.assertEqual(first, gen.compute_generation(
            [{'title': '标题', 'sourceUrl': 'u'}], buckets))
        self.assertNotEqual(first, gen.compute_generation(
            [{'sourceUrl': 'u', 'title': '变更'}], buckets))
        self.assertNotEqual(first, gen.compute_generation(
            data, [[], [{'key': 'u#', 'abstract': '变更'}]]))

    def test_content_addressed_payloads_versions_and_manifest_link(self):
        data = [{'sourceUrl': f'https://x/{i}', 'title': f'讲座{i}'}
                for i in range(gen.CHUNK_SIZE + 1)]
        buckets = [[], [{'key': 'https://x/0#', 'speakerBio': '简介', 'abstract': ''}]]
        _, _, generation, detail, chunks = self.write_pair(data, buckets)

        self.assertEqual(detail['generation'], generation)
        self.assertEqual(detail['updatedAt'], self.UPDATED)
        self.assertEqual(detail['buckets'], gen.DETAIL_BUCKETS)
        self.assertEqual(len(detail['files']), 1)
        detail_file = detail['files'][0]
        self.assertRegex(detail_file, r'^lectures/detail/detail_01\.[0-9a-f]{24}\.json$')
        detail_payload = self.read_json(os.path.join(self.site_root, detail_file))
        self.assertEqual(set(detail_payload), {'data'})
        self.assertEqual(detail_payload['data'], buckets[1])
        self.assertEqual(os.path.basename(detail_file).split('.')[1],
                         self.digest(detail_payload)[:24])
        self.assertEqual(detail['detailVersion'], self.digest(detail['files']))

        detail_hash = self.digest(detail)[:24]
        detail_manifest_rel = f'lectures/detail/manifest.{detail_hash}.json'
        detail_manifest_path = os.path.join(self.site_root, detail_manifest_rel)
        self.assertTrue(os.path.isfile(detail_manifest_path))
        self.assertEqual(self.read_json(detail_manifest_path), detail)
        self.assertEqual(self.read_json(os.path.join(self.chunk_dir, 'detail', 'manifest.json')),
                         detail)

        self.assertEqual(chunks['generation'], generation)
        self.assertEqual(chunks['total'], len(data))
        self.assertEqual(chunks['chunkSize'], gen.CHUNK_SIZE)
        self.assertEqual(len(chunks['chunks']), 2)
        self.assertEqual(chunks['chunksVersion'], self.digest(chunks['chunks']))
        self.assertEqual(chunks['detailVersion'], detail['detailVersion'])
        self.assertEqual(chunks['detailManifest'], detail_manifest_rel)
        self.assertTrue(os.path.isfile(os.path.join(self.site_root, chunks['detailManifest'])))
        self.assertEqual(self.read_json(os.path.join(self.chunk_dir, 'chunks.json')), chunks)
        for i, rel in enumerate(chunks['chunks'], 1):
            self.assertRegex(rel, rf'^lectures/chunk_{i:04d}\.[0-9a-f]{{24}}\.json$')
            payload = self.read_json(os.path.join(self.site_root, rel))
            self.assertEqual(set(payload), {'data'})
            self.assertEqual(payload['data'], data[(i - 1) * gen.CHUNK_SIZE:i * gen.CHUNK_SIZE])
            self.assertEqual(os.path.basename(rel).split('.')[1], self.digest(payload)[:24])

    def test_unchanged_payloads_keep_names_when_updated_at_changes(self):
        _, _, generation1, _, chunks1 = self.write_pair()
        _, _, generation2, _, chunks2 = self.write_pair(
            updated_at='2026-11-28T11:00:00+08:00')
        self.assertEqual(generation1, generation2)
        self.assertEqual(chunks1['chunks'], chunks2['chunks'])
        for rel in chunks1['chunks']:
            self.assertTrue(os.path.isfile(os.path.join(self.site_root, rel)))

    def test_current_referenced_files_survive_pruning_after_retention_window(self):
        old = time.time() - 49 * 3600
        with mock.patch.object(gen.os.path, 'getmtime', return_value=old):
            _, _, _, detail, chunks = self.write_pair()
        for rel in detail['files'] + [chunks['detailManifest']] + chunks['chunks']:
            self.assertTrue(os.path.isfile(os.path.join(self.site_root, rel)), rel)

    def test_chunks_manifest_published_after_every_referenced_file_exists(self):
        _, _, generation = self.compute_pair_inputs()
        detail = gen.write_detail_chunks([[], [{'key': 'u#', 'abstract': '摘要'}]],
                                         self.UPDATED, generation)
        real_write = gen.atomic_write_json
        writes = []

        def checked_write(path, value):
            if os.path.basename(path) == 'chunks.json':
                for rel in value['chunks'] + [value['detailManifest']]:
                    self.assertTrue(os.path.isfile(os.path.join(self.site_root, rel)),
                                    f'chunks.json 发布时引用文件尚不存在：{rel}')
            writes.append(os.path.basename(path))
            return real_write(path, value)

        with mock.patch.object(gen, 'atomic_write_json', side_effect=checked_write):
            gen.write_chunks([{'sourceUrl': 'u'}], self.UPDATED, generation, detail)
        self.assertEqual(writes[-1], 'chunks.json')

    @staticmethod
    def compute_pair_inputs():
        data = [{'sourceUrl': 'u', 'title': '标题'}]
        buckets = [[], [{'key': 'u#', 'abstract': '摘要'}]]
        return data, buckets, hashlib.sha256(json.dumps(
            {'full_data': data, 'detail_buckets': buckets}, ensure_ascii=False,
            sort_keys=True, separators=(',', ':')).encode('utf-8')).hexdigest()

    def test_prunes_only_old_matching_files_and_keeps_fresh_and_fixed(self):
        now = time.time()
        old = now - 49 * 3600
        recent = now - 47 * 3600
        old_files = [
            'lectures/chunk_9999.' + 'a' * 24 + '.json',
            'lectures/chunk_9998.json',
            'lectures/detail/detail_99.' + 'b' * 24 + '.json',
            'lectures/detail/detail_98.json',
            'lectures/detail/manifest.' + 'c' * 24 + '.json',
        ]
        fresh_files = [
            'lectures/chunk_9997.' + 'd' * 24 + '.json',
            'lectures/detail/detail_97.' + 'e' * 24 + '.json',
            'lectures/detail/manifest.' + 'f' * 24 + '.json',
        ]
        fixed_and_other = [
            'lectures/latest.json', 'lectures/stats.json', 'lectures/chunks.json',
            'lectures/detail/manifest.json', 'lectures/notes.json',
            'lectures/chunk_not-a-version.json',
        ]
        for rel in old_files + fixed_and_other:
            path = os.path.join(self.site_root, rel)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, 'w', encoding='utf-8', newline='\n') as f:
                f.write('{}')
            os.utime(path, (old, old))
        for rel in fresh_files:
            path = os.path.join(self.site_root, rel)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, 'w', encoding='utf-8', newline='\n') as f:
                f.write('{}')
            os.utime(path, (recent, recent))

        self.write_pair()
        for rel in old_files:
            self.assertFalse(os.path.exists(os.path.join(self.site_root, rel)), rel)
        for rel in fresh_files + fixed_and_other:
            self.assertTrue(os.path.isfile(os.path.join(self.site_root, rel)), rel)

    def test_prune_uses_git_birth_time_when_checkout_mtime_is_fresh(self):
        fname = 'chunk_9996.' + 'a' * 24 + '.json'
        path = os.path.join(self.chunk_dir, fname)
        os.makedirs(self.chunk_dir, exist_ok=True)
        with open(path, 'w', encoding='utf-8', newline='\n') as f:
            f.write('{}')
        rel = os.path.relpath(path, self.site_root).replace(os.sep, '/')
        old = int(time.time() - 49 * 3600)
        output = f'{old}\n{rel}\n'
        with mock.patch.object(gen, 'ROOT', self.site_root), \
                mock.patch.object(gen.subprocess, 'check_output', return_value=output):
            removed = gen.prune_old_versioned_files(
                self.chunk_dir, gen.re.compile(r'chunk_\d+\.[0-9a-f]{24}\.json'))
        self.assertEqual(removed, 1)
        self.assertFalse(os.path.exists(path), 'CI 新检出的旧 tracked 文件也必须清理')

    def test_atomic_temp_uses_pid_and_is_cleaned_on_failure(self):
        target = os.path.join(self.chunk_dir, 'atomic.json')
        os.makedirs(self.chunk_dir, exist_ok=True)
        with mock.patch.object(gen.os, 'replace', side_effect=OSError('replace failed')):
            with self.assertRaises(OSError):
                gen.atomic_write_text(target, '{}')
        self.assertFalse(os.path.exists(target + '.' + str(os.getpid()) + '.tmp'))
        self.assertFalse(os.path.exists(target + '.tmp'))

    def test_main_tags_every_primary_artifact_and_writes_detail_before_chunks(self):
        data = [{'sourceUrl': 'https://x/1', 'title': '标题',
                 'lectureStart': '2026-11-28 10:00:00', 'abstract': '摘要'}]
        full_path = os.path.join(self.site_root, 'lectures.json')
        calls = []
        real_detail = gen.write_detail_chunks
        real_chunks = gen.write_chunks

        def detail_writer(*args, **kwargs):
            calls.append('detail')
            return real_detail(*args, **kwargs)

        def chunk_writer(*args, **kwargs):
            calls.append('chunks')
            return real_chunks(*args, **kwargs)

        with mock.patch.multiple(
                gen,
                SITE_LECTURES_PATH=full_path,
                load_lectures=mock.Mock(return_value=(data, self.UPDATED)),
                load_excluded=mock.Mock(return_value=set()),
                write_visits_snapshot=mock.Mock(),
                write_sitemap=mock.Mock(),
                write_feeds=mock.Mock(),
                write_event_pages=mock.Mock(),
                stamp_script_version=mock.Mock(),
                write_detail_chunks=detail_writer,
                write_chunks=chunk_writer):
            gen.main()

        self.assertEqual(calls, ['detail', 'chunks'])
        artifacts = [
            self.read_json(full_path),
            self.read_json(os.path.join(self.chunk_dir, 'latest.json')),
            self.read_json(os.path.join(self.chunk_dir, 'stats.json')),
            self.read_json(os.path.join(self.chunk_dir, 'chunks.json')),
            self.read_json(os.path.join(self.chunk_dir, 'detail', 'manifest.json')),
        ]
        generations = {item['generation'] for item in artifacts}
        self.assertEqual(len(generations), 1)
        self.assertRegex(generations.pop(), r'^[0-9a-f]{64}$')


class TestGeneratedArtifactsCovered(unittest.TestCase):
    """产物清单守卫：generate_frontend_data.py 产出的每类文件都必须被提交。

    背景（B10，2026-10-02 评审）：scripts/merge_remote.py 的 SITE_PATHS 是
    「本地手动合并」时要 git add 的产物清单，与 daily.yml 的目录级
    `git add -A data site` 语义等价但**手工维护**，天然会漂移。
    实测已漂移过：长文本分片（lectures/detail/*，2026-09-28 引入）与
    访问量快照（lectures/visits.json）都不在清单里 →
    提交后「新 chunks + 旧 detail」→ 公网展开简介/摘要读到上一轮内容，
    次日 daily.yml 才自愈，呈「偶发不一致」。

    本用例把「产物 ↔ 清单」的关系固化成断言：新增一类产物却忘了加清单即红。
    """
    MERGE_SCRIPT = os.path.join(ROOT, 'scripts', 'merge_remote.py')
    SITE = os.path.join(ROOT, 'site')

    @classmethod
    def setUpClass(cls):
        if not os.path.exists(cls.MERGE_SCRIPT):
            raise unittest.SkipTest('merge_remote.py 是本地专用脚本（.gitignore），不存在')
        with open(cls.MERGE_SCRIPT, encoding='utf-8') as f:
            src = f.read()
        ns = {}
        # 只取 SITE_PATHS 常量，不执行整个模块（它 import git 相关依赖）
        start = src.index('SITE_PATHS = [')
        end = src.index(']', start) + 1
        exec(src[start:end], ns)
        cls.paths = ns['SITE_PATHS']

    def _covered(self, suffix):
        return any(p.endswith(suffix) or f'{suffix}*' in p or suffix in p
                   for p in self.paths)

    def test_40_五类主产物均在清单内(self):
        for name in ('lectures.json', 'latest.json', 'stats.json',
                     'chunks.json', 'chunk_*.json'):
            self.assertIn(name, ' '.join(self.paths),
                          f'{name} 未列入 SITE_PATHS')

    def test_41_长文本分片在清单内(self):
        """B10 核心：detail 桶与 manifest 必须能被 add（否则展开简介/摘要读到旧数据）。"""
        joined = ' '.join(self.paths)
        self.assertIn('lectures/detail/manifest.json', joined,
                      '长文本清单 manifest.json 未列入 SITE_PATHS')
        self.assertIn('lectures/detail/detail_', joined,
                      '长文本桶 detail_*.json 未列入 SITE_PATHS')

    def test_42_访问量快照在清单内(self):
        """B10 第二处漏项：页脚 busuanzi 降级数据源。"""
        self.assertIn('lectures/visits.json', ' '.join(self.paths),
                      'lectures/visits.json 未列入 SITE_PATHS')

    def test_43_清单里每类路径在磁盘上真实存在(self):
        """反向校验：清单不得残留已不存在的产物（如脚本被删/改名后留空壳）。"""
        import glob
        for p in self.paths:
            if '*' in p:
                base = os.path.join(ROOT, p)
                self.assertTrue(glob.glob(base), f'清单项 {p} 在磁盘上匹配不到任何文件')
            else:
                full = os.path.join(ROOT, p)
                # HTML 允许缺失（visits-trend 首次出片前）；JSON 产物必须存在
                if p.endswith('.html'):
                    continue
                self.assertTrue(os.path.exists(full), f'清单项 {p} 不存在（应删或改路径）')

    def test_44_实际产物目录被覆盖(self):
        """扫描 site/lectures/ 下的实际产物，确保每类都能被清单的通配符命中。

        本用例的价值已被证明：2026-10-02 首次运行时它当场扫出第三处漏项
        `last_run.json`（首页「更新于」的数据源），前两处（detail/、visits.json）
        则是肉眼复核时发现的。三次都是「清单漏项 → 静默不一致」，
        靠肉眼维护清单必然还会漏第四次，故固化为断言。
        """
        import glob
        import fnmatch
        d = os.path.join(self.SITE, 'lectures')
        if not os.path.isdir(d):
            self.skipTest('site/lectures/ 尚未生成')
        actual = []
        for f in os.listdir(d):
            full_rel = 'site/lectures/' + f
            if os.path.isdir(os.path.join(d, f)):
                # 目录本身不进清单（清单按文件粒度），只收其下的文件
                for g in os.listdir(os.path.join(d, f)):
                    actual.append(full_rel + '/' + g)
            else:
                actual.append(full_rel)
        uncovered = []
        for rel in actual:
            if not any(fnmatch.fnmatch(rel, p) for p in self.paths):
                uncovered.append(rel)
        self.assertEqual(uncovered, [],
                         f'以下实际产物未被 SITE_PATHS 覆盖：{uncovered}')

    def test_45_site根目录产物也被清单覆盖(self):
        """扫描 site/ 根目录的产物（lectures/ 之外的），确保都在 SITE_PATHS 内。

        test_44 只扫 lectures/ 子目录——2026-10-02 把访问量趋势拆成
        html/js/css/json 四个文件时就漏在了覆盖范围之外，git add 只会带上
        html，页面经 fetch 拿不到脚本而整页空白。故根目录也必须纳入。
        """
        import fnmatch
        actual = []
        for f in os.listdir(self.SITE):
            full = os.path.join(self.SITE, f)
            if os.path.isfile(full) and not f.startswith('.'):
                actual.append('site/' + f)
        # .nojekyll 等配置文件不需要被合并清单列出（不入库也不影响部署）
        skip = {'site/.nojekyll'}
        uncovered = [r for r in actual
                     if r not in skip
                     and not any(fnmatch.fnmatch(r, p) for p in self.paths)]
        # 只对「本项目生成的产物」断言：品牌图/样式等长期存在且已在清单或属静态资产
        # ⚠ 2026-10-10：site/style.css 已删除——它是被 Tailwind 预编译方案
        #   （vendor/tailwind.css）取代的遗留文件，全站无任何页面引用它，
        #   属「既不被加载、也不被 stamp」的孤儿资产。若日后重新引入，
        #   必须同时在 html 里引用它，否则本清单会重新把它列为待覆盖项。
        known_static = {
            'site/motto.png', 'site/motto.webp', 'site/scnu-emblem.png',
            'site/scnu-emblem.svg', 'site/site-title.png',
            'site/vendor/tailwind.css', 'site/vendor/vue.global.prod.js',
            'site/footer-counter.js', 'site/stats.js',
            'site/app.js', 'site/app.core.js', 'site/app.state.js',
            'site/app.computed.js', 'site/app.display.js', 'site/app.social.js',
            'site/app.data.js', 'site/app.admin.js',
            'site/app.cloud.js',                       # 云端共享计数层（2026-10-17）
            'site/app.calendar.js',                    # 日历导出 .ics（2026-10-20 批次 B）
            'site/supabase-config.json',               # 云端配置（2026-10-18 起入库随部署）
            'site/supabase-config.example.json',       # 配置模板
            # 分享与可发现性资产（2026-10-20 批次 A）。全部是**手写静态文件**，
            # 不由生成器产出，故不进 SITE_PATHS（那里只放产物）；改动走正常 git 提交。
            # sitemap.xml 例外——它是每日重生成的产物，已进 SITE_PATHS。
            'site/404.html',                           # GitHub Pages 项目页 404
            'site/robots.txt',                         # 项目页下不被读取，为迁移预留
            'site/og-cover-2.jpg',                     # 分享卡片 600×600 / 24.5KB（微信 32KB 上限）
            'site/favicon-32.png', 'site/favicon-16.png',
            'site/apple-touch-icon.png',
            # 华南师范大学 VI 主题 + 黑白哀悼模式（2026-10-28）。后台由 site/_theme.json 切换。
            'site/theme-scnu.css', 'site/theme-bw.css',
            'site/theme-loader.js', 'site/_theme.json',
            # 总访问量数据（2026-10-28）。由 generate_frontend_data.py 生成，供 visits-trend.html 页脚使用。
            'site/visits.json',
        }
        missing = [u for u in uncovered if u not in known_static]
        self.assertEqual(missing, [],
                         f'site/ 根目录以下产物未被 SITE_PATHS 覆盖：{missing}')

    def test_46_访问量趋势四件套齐全(self):
        """拆分产物必须成套：只提交 html 会让页面 fetch 不到脚本而空白。"""
        for name in ('visits-trend.html', 'visits-trend.js',
                     'visits-trend.css', 'visits-trend-data.json'):
            p = os.path.join(self.SITE, name)
            self.assertTrue(os.path.exists(p), f'缺少产物 site/{name}')
            self.assertIn(name, ' '.join(self.paths),
                          f'site/{name} 未列入 SITE_PATHS（本地合并会漏提交）')


class TestExcludedUrlRecordScope(unittest.TestCase):
    """排除名单必须覆盖**合并来源**URL（2026-10-02）。

    背景：generate_frontend_data 与 server 此前都只比对 `r.get('sourceUrl')`，
    而跨源合并记录另有 `sources[].sourceUrl` 指向各来源页——主URL 未被排除、
    某个来源页在名单里时，整条记录照样上站，且前端「多来源」折叠里仍能跳到
    那个已被人工否决的页面，排除形同虚设。

    本类锁「任一关联 URL 命中即整条排除」这一语义，并锁定两个产出端
    （generate 与 server）都必须走记录级判定而非各自手写主URL比较。
    """

    EXCLUDED = {'http://a.com/x', 'http://b.com/y'}

    def setUp(self):
        spec = importlib.util.spec_from_file_location(
            '_excl', os.path.join(ROOT, 'scripts', 'excluded_urls.py'))
        self.ex = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.ex)

    def test_50_纯主URL(self):
        self.assertTrue(self.ex.is_record_excluded(
            {'sourceUrl': 'http://a.com/x'}, self.EXCLUDED))
        self.assertFalse(self.ex.is_record_excluded(
            {'sourceUrl': 'http://c.com/z'}, self.EXCLUDED))

    def test_51_合并来源命中即排除(self):
        """主URL 未命中、来源命中 —— 修复前会漏放。"""
        rec = {'sourceUrl': 'http://c.com/z',
               'sources': [{'sourceUrl': 'http://a.com/x'}]}
        self.assertTrue(self.ex.is_record_excluded(rec, self.EXCLUDED),
                        '合并来源命中名单时整条应被排除')

    def test_52_合并来源都未命中则保留(self):
        rec = {'sourceUrl': 'http://c.com/z',
               'sources': [{'sourceUrl': 'http://d.com/w'}]}
        self.assertFalse(self.ex.is_record_excluded(rec, self.EXCLUDED))

    def test_53_边界_空值与尾斜杠(self):
        self.assertFalse(self.ex.is_record_excluded({}, self.EXCLUDED))
        self.assertFalse(self.ex.is_record_excluded({'sourceUrl': ''}, self.EXCLUDED))
        self.assertFalse(self.ex.is_record_excluded(
            {'sourceUrl': 'http://c.com/z', 'sources': None}, self.EXCLUDED))
        self.assertFalse(self.ex.is_record_excluded(
            {'sourceUrl': 'http://c.com/z', 'sources': [None, {}]}, self.EXCLUDED))
        self.assertTrue(self.ex.is_record_excluded(
            {'sourceUrl': 'http://a.com/x/'}, self.EXCLUDED), '尾斜杠应归一')

    def test_54_record_urls顺序稳定且去重(self):
        urls = self.ex.record_urls({
            'sourceUrl': 'http://c.com/z',
            'sources': [{'sourceUrl': 'http://a.com/x'}, {'sourceUrl': 'http://c.com/z'},
                        {'sourceUrl': 'http://a.com/x'}]})
        self.assertEqual(urls, ['http://c.com/z', 'http://a.com/x'],
                         '主 URL 在前、来源去重且保持原序')

    def test_55_两个产出端都用记录级判定(self):
        """generate_frontend_data 与 server 都不得再手写「只看主 URL」的比较。"""
        for rel in ('scripts/generate_frontend_data.py', 'server.py'):
            with open(os.path.join(ROOT, rel), encoding='utf-8') as f:
                src = f.read()
            self.assertIn('is_record_excluded', src,
                          f'{rel} 未使用记录级排除判定（合并来源会漏放）')
            # 旧的写法必须消失
            code = '\n'.join(l for l in src.splitlines()
                             if not l.lstrip().startswith('#'))
            self.assertNotIn(
                "data = [r for r in data if (r.get('sourceUrl') or '').rstrip('/') not in excluded]",
                code,
                f'{rel} 仍在手写只比主 sourceUrl 的过滤')


class TestFrameGuardCoverage(unittest.TestCase):
    """三页防点击劫持三件套必须在位（2026-10-14 P1-1 一修 + 二补 trend 页）。

    背景：GitHub Pages 不能下发 X-Frame-Options / frame-ancestors 响应头
    （meta 里的 frame-ancestors 会被浏览器忽略），三个 HTML 页用同一套
    「预隐藏 class + 顶层放行」兜底。三处 IIFE 是同源拷贝（app.core.js /
    stats.js / gen_visits_trend.py 的 JS 常量），单边漏改 = 该页对点击
    劫持裸奔，且**没有任何报错**——故固化为断言。

    注意 trend 页落点与两页不同：该页 CSP 禁 'unsafe-inline'，CSS 规则与
    IIFE 分别落**外链** visits-trend.css / visits-trend.js（由生成器产物），
    与 index/stats 的 head 内联 <style> 等效（link 渲染阻塞，先于首帧）。
    本类同时锁模板与产物，防「只改模板忘跑生成器」与「只改产物被 CI 覆盖」。
    """
    SITE = os.path.join(ROOT, 'site')

    def _read(self, *parts):
        with open(os.path.join(self.SITE, *parts), encoding='utf-8') as f:
            return f.read()

    def test_60_三页html均带预隐藏class(self):
        for page in ('index.html', 'stats.html', 'visits-trend.html'):
            html = self._read(page)
            m = re.search(r'<html[^>]*>', html)
            self.assertTrue(m, f'{page} 无 <html> 标签')
            self.assertIn('pre-hidden', m.group(0),
                          f'{page} 的 <html> 缺 pre-hidden class——'
                          f'被第三方 iframe 嵌入时页面第一帧就可见、可点')

    def test_61_三页均有display_none规则(self):
        # index/stats 的规则在 head 内联 <style>（其 CSP 放行 unsafe-inline）；
        # trend 的规则在外链 visits-trend.css（其 CSP 只有 'self'）。
        for page in ('index.html', 'stats.html'):
            html = self._read(page)
            self.assertRegex(html, r'\.pre-hidden\s*\{\s*display:\s*none',
                             f'{page} 无 .pre-hidden{{display:none}} 规则——'
                             f'预隐藏 class 是空操作，iframe 里页面照常显示')
        css = self._read('visits-trend.css')
        self.assertRegex(css, r'\.pre-hidden\s*\{\s*display:\s*none',
                         'visits-trend.css 无 .pre-hidden{display:none} 规则')

    def test_62_三处js均有顶层放行逻辑(self):
        for js in ('app.core.js', 'stats.js', 'visits-trend.js'):
            text = self._read(js)
            self.assertIn('window.top === window.self', text,
                          f'{js} 缺顶层判定——预隐藏后无人还原，顶层访客看到白屏')
            self.assertIn("classList.remove('pre-hidden')", text,
                          f'{js} 顶层分支未移除 pre-hidden class')
            self.assertIn('window.top.location.replace', text,
                          f'{js} 被嵌入分支未尝试顶层跳转')

    def test_63_trend页三件套来自生成器模板(self):
        """产物必须与模板同步：直接改产物会被次日 CI 的生成器覆盖（10-08 踩坑）。"""
        with open(os.path.join(ROOT, 'scripts', 'gen_visits_trend.py'),
                  encoding='utf-8') as f:
            tpl = f.read()
        self.assertIn('class="pre-hidden"', tpl,
                      'gen_visits_trend.py 的 html 模板缺 pre-hidden class')
        self.assertIn('.pre-hidden{display:none}', tpl,
                      'gen_visits_trend.py 的 CSS 常量缺 .pre-hidden 规则')
        self.assertIn("classList.remove('pre-hidden')", tpl,
                      'gen_visits_trend.py 的 JS 常量缺顶层放行 IIFE')


class StatsCampusDualSetTest(unittest.TestCase):
    """统计页校区筛选必须是「归口 ∪ 实际举办」双集合口径（2026-10-14 P2-2）。

    首页 filtered() 按 `campus ∪ sources ∪ actualCampus` 记录级筛选；统计页此前
    只看 campusMap（学院→归口校区），校级讲座实际在石牌/大学城办的 232 条在具体
    校区筛选中完全看不到——两页口径分叉，且统计页无任何门禁守护。
    本类锁三处：生成器产出 campusActualMap、stats.js 消费它、产物里带该键。
    """

    def test_60_生成器产出实际举办校区映射(self):
        with open(os.path.join(ROOT, 'scripts', 'generate_frontend_data.py'),
                  encoding='utf-8') as f:
            src = f.read()
        self.assertIn('campusActualMap', src,
                      '生成器未产出 campusActualMap（统计页双集合口径失据）')
        self.assertIn("_fv.actual_campus(item)", src,
                      '生成器未用 _fv.actual_campus 推导实际举办校区')

    def test_61_统计页消费双集合(self):
        with open(os.path.join(ROOT, 'site', 'stats.js'), encoding='utf-8') as f:
            src = f.read()
        self.assertIn('campusActualMap', src,
                      'stats.js 未消费 campusActualMap（统计页仍是单归口口径）')
        # 双集合都必须从 summary 里取（缺键时不得抛）
        self.assertIn("this.summary.campusActualMap", src,
                      'campusActualMap 未按 this.summary 防御性读取')
        # 必须真的用它过滤（只引用不过滤=假消费：删掉 forEach 块断言仍绿的教训）。
        # 2026-10-14 方案 A：matrix()/yearTotals() 的讲座级命中过滤统一用 cf 变量。
        self.assertIn('al.includes(cf)', src,
                      'campusActualMap 未参与 campusFilter 过滤（假消费）')
        # 行集合不得再按首见语义（campusMap 单归口）过滤矩阵行：
        # campusMatrix 选中校区时已是该校区全量口径，任何额外行过滤都会
        # 丢联合发布的讲座-单位对（曾致石牌合计 1758≠1760）。
        self.assertNotIn('campusColleges', src,
                         'stats.js 不得再消费 campusColleges（首见语义过滤，会丢讲座-单位对）')

    def test_62_产物含该键(self):
        p = os.path.join(ROOT, 'site', 'lectures', 'stats.json')
        if not os.path.exists(p):
            self.skipTest('stats.json 未生成（本地未跑生成器）')
        with open(p, encoding='utf-8') as f:
            s = json.load(f)
        self.assertIn('campusActualMap', s, '产物 stats.json 缺 campusActualMap')


class SupabasePvCspTest(unittest.TestCase):
    """PV 计数源迁移（2026-10-18 busuanzi → 自建 Supabase）后的 CSP 门禁。

    迁移后 busuanzi 必须**彻底消失**（script-src 与 connect-src 均不得残留——
    残留即说明某处还在加载第三方脚本或调其 API）；云端计数域
    https://*.supabase.co 必须在 connect-src（页脚与讲座计数都靠它）。
    """

    def _csp(self, html_name):
        with open(os.path.join(ROOT, 'site', html_name), encoding='utf-8') as f:
            html = f.read()
        m = re.search(r'content="([^"]*Content-Security-Policy[^"]*)"', html)
        if not m:
            m = re.search(r'<meta http-equiv="Content-Security-Policy"\s+content="([^"]*)"', html)
        self.assertIsNotNone(m, '未找到 CSP meta')
        return m.group(1)

    def test_63_busuanzi彻底退场(self):
        for name in ('index.html', 'stats.html'):
            csp = self._csp(name)
            self.assertNotIn('busuanzi', csp,
                             f'{name} CSP 仍残留 busuanzi（迁移后应彻底移除）')
            cs = re.search(r'connect-src ([^;]+)', csp)
            self.assertIsNotNone(cs, f'{name} CSP 缺 connect-src')
            self.assertIn('https://*.supabase.co', cs.group(1),
                          f'{name} connect-src 缺 https://*.supabase.co（云端计数会失效）')


class DocNumbersSmokeTest(unittest.TestCase):
    """文档/注释陈旧数字防回退冒烟（2026-10-14 P2-10 配套）。

    策略：条数/片数等**日变数字**不硬锁（每天增量更新，写死即天天过期）；
    锁的是「旧值表述不得回退」+「与实测一致的稳定锚」（chunkSize）。

    ⚠ `docs/` 整目录在 .gitignore（本地文档、不入库）→ CI 检出里不存在，
    故读 docs 的用例必须 skipTest（同 test_ci_gate_coverage.py 的既有范式）。
    2026-10-14 教训：本类首版直接 open → 本地全绿、CI 3 错误把门禁打红，
    连带 deploy 被跳过。**新增「读本地未入库文件」的测试必须模拟 CI 条件
    （临时移走该目录）验证一次。**
    """

    def _read(self, rel):
        p = os.path.join(ROOT, rel)
        if not os.path.exists(p):
            self.skipTest(f'{rel} 不存在（docs/ 与 .gitignore 同步，CI 上必然缺失）'
                          '—— 该守卫仅本地生效')
        with open(p, encoding='utf-8') as f:
            return f.read()

    def test_64_deploy分片条数与实测一致(self):
        deploy = self._read(os.path.join('docs', 'deploy.md'))
        m = re.search(r'chunk_0001\.\.N\.json\s+每片\s+(\d+)\s+条', deploy)
        self.assertIsNotNone(m, 'deploy.md 分片条数描述行缺失或格式变更')
        # 实测锚：chunks.json 的 chunkSize（生成器唯一事实源）
        p = os.path.join(ROOT, 'site', 'lectures', 'chunks.json')
        if not os.path.exists(p):
            self.skipTest('chunks.json 未生成（本地未跑生成器）')
        with open(p, encoding='utf-8') as f:
            real = json.load(f).get('chunkSize')
        self.assertEqual(int(m.group(1)), real,
                         f'deploy.md 每片 {m.group(1)} 条 ≠ 实测 chunkSize={real}')

    def test_65_架构文档无单文件旧表述(self):
        arch = self._read(os.path.join('docs', 'ARCHITECTURE.md'))
        self.assertNotIn('单文件组件', arch,
                         'ARCHITECTURE.md 仍称前端为单文件组件（实际 8 个 JS）')

    def test_66_appdata无旧体积与截断表述(self):
        src = self._read(os.path.join('site', 'app.data.js'))
        for stale in ('8×334KB', '70KB 首屏', '7.4MB', '拉 8 分片', '截断预览'):
            self.assertNotIn(stale, src,
                             f'app.data.js 仍含陈旧表述「{stale}」（P2-10 已更新）')

    def test_67_deploy起始年份非2020(self):
        deploy = self._read(os.path.join('docs', 'deploy.md'))
        self.assertNotIn('2020 年至今', deploy,
                         'deploy.md 起始年份仍写 2020（实测最早 2009）')


class CampusMatrixStatsTest(unittest.TestCase):
    """统计页校区矩阵（方案 A，2026-10-14）：选中校区后数字必须与首页同口径。

    背景：此前统计页选中校区只过滤「显示哪些行」，行内数字仍是单位全部校区
    总数（社科处 116 vs 汕尾实际 1）——用户报告后确认方案 A：生成器预计算
    「校区 × 学院 × 年份」矩阵（campusMatrix），stats.js 选中校区时改读它。
    """

    def test_68_生成器产出校区矩阵(self):
        with open(os.path.join(ROOT, 'scripts', 'generate_frontend_data.py'),
                  encoding='utf-8') as f:
            src = f.read()
        self.assertIn("'campusMatrix': campus_matrix", src,
                      '生成器未产出 campusMatrix')
        self.assertIn('matched_campuses', src,
                      '生成器未按「归口 ∪ 实际举办」命中集合构建矩阵')

    def test_69_统计页消费校区矩阵(self):
        with open(os.path.join(ROOT, 'site', 'stats.js'), encoding='utf-8') as f:
            src = f.read()
        self.assertIn('this.summary.campusMatrix', src,
                      'stats.js 未消费 campusMatrix')
        # 真分支断言：选中校区时必须真的改读校区矩阵（只引用不分支 = 假消费）
        self.assertRegex(
            src, r'this\.campusFilter\s*\?\s*\(cm\[this\.campusFilter\]',
            'stats.js 未按 campusFilter 分支切换矩阵来源（假消费）')
        # 访问/点赞叠加段必须也有讲座级校区命中过滤（否则 count 与 visits 口径分叉）
        self.assertIn('let hit = false', src,
                      'stats.js 访问/点赞叠加段缺讲座级校区命中过滤')

    def test_70_校区矩阵与首页口径一致(self):
        """对账：campusMatrix 每格 == 按「活动口径」算出的讲座-单位对数。

        2026-11-06 起统计矩阵按论坛/会议活动归并（同源页+同一天 ≥4 场计 1 场），
        首页列表仍逐场，故这里的期望值也要按同一口径独立重算——不复用
        gen.forum_stat_skip_indexes，避免「用被测实现验证自己」的假绿。
        2026-11-11 补充：多地点组整体不折叠也不归并（vf 闸门），黑名单取
        gen.venue_blocked_groups ——判据本身由 tests/test_venue_fold.py 独立守卫，
        此处只做矩阵对账，不复制第二份地点归一实现。
        """
        sp = os.path.join(ROOT, 'site', 'lectures', 'stats.json')
        lp = os.path.join(ROOT, 'site', 'lectures.json')
        if not (os.path.exists(sp) and os.path.exists(lp)):
            self.skipTest('stats.json / lectures.json 未生成（本地未跑生成器）')
        with open(sp, encoding='utf-8') as f:
            cm = (json.load(f) or {}).get('campusMatrix') or {}
        with open(lp, encoding='utf-8') as f:
            data = (json.load(f) or {}).get('data') or []
        groups = {}
        for i, l in enumerate(data):
            k = gen.forum_group_key(l)
            groups.setdefault(k, []).append(i)
        blocked = gen.venue_blocked_groups(data)
        skip = set()
        for key, idxs in groups.items():
            # 与 app.computed.js 的 FORUM_MIN + vf 闸门同源
            if len(idxs) >= 4 and key not in blocked:
                skip.update(idxs[1:])
        agg = {}
        for idx, l in enumerate(data):
            if idx in skip:
                continue
            units, seen = [], set()
            for c in [l.get('college')] + [s.get('college') for s in l.get('sources') or []]:
                if c and c not in seen:
                    seen.add(c)
                    units.append(c)
            matched = {l.get('campus')} | {s.get('campus') for s in l.get('sources') or []}
            matched.discard(None)
            matched.discard('')
            if l.get('actualCampus'):
                matched.add(l['actualCampus'])
            for campus in matched:
                for u in units:
                    agg[(campus, u)] = agg.get((campus, u), 0) + 1
        got = {}
        for campus, colleges in cm.items():
            for college, years in colleges.items():
                got[(campus, college)] = sum(years.values())
        diff = [k for k in set(got) | set(agg) if got.get(k) != agg.get(k)]
        self.assertEqual(
            got, agg,
            f'校区矩阵与首页口径不一致（{len(diff)} 处，样例：{diff[:5]}）')


class ForumStatDedupTest(unittest.TestCase):
    """统计层论坛 / 会议归并（2026-11-06 用户拍板）。

    规则：同源页 + 同一天 >= FORUM_MIN(4) 场 = 一场论坛 / 会议活动，统计矩阵
    只计 1 场；同日 1~3 场、跨天系列仍逐场计 N 场。顶部 lectureCount、
    sourceNoticeCount、最小索引 lectures 一律保持全量（列表、访问、点赞逐场）。
    判据不使用标题关键词：跨天系列（如「扬帆教学论坛第1-4周」）标题同样带
    「论坛」，按关键词会误归并。
    """

    @staticmethod
    def _rec(url, start, ck=None, college='测试学院'):
        r = {'sourceUrl': url, 'lectureStart': start, 'college': college,
             'campus': '石牌校园', 'title': 't', 'topic': 't'}
        if ck:
            r['ck'] = ck
        return r

    @classmethod
    def _sample(cls):
        data = []
        # 同页同日 5 场 -> 论坛 / 会议，统计计 1 场
        for i in range(5):
            data.append(cls._rec('http://x/a.html', '2025-05-01 09:00:00',
                                 ck=f'http://x/a.html~{i + 1}'))
        # 同页跨 4 天各 1 场 -> 普通系列，仍计 4 场
        for d in range(1, 5):
            data.append(cls._rec('http://x/b.html', f'2025-05-0{d} 09:00:00',
                                 ck=f'http://x/b.html~{d}'))
        # 同页同日 3 场（未达阈值）-> 仍计 3 场
        for i in range(3):
            data.append(cls._rec('http://x/c.html', '2025-05-06 09:00:00',
                                 ck=f'http://x/c.html~{i + 1}'))
        return data

    def test_71_论坛组计1场_跨天系列与3场页仍逐场(self):
        data = self._sample()
        st = gen.build_stats(data, '2026-11-06T00:00:00+08:00')
        self.assertEqual(st['matrix']['测试学院']['2025'], 8,
                         '论坛 1 + 跨天系列 4 + 同日 3 场 3 = 8')
        self.assertEqual(sum(st['yearTotals'].values()), 8,
                         'yearTotals 必须与 matrix 同口径')
        self.assertEqual(
            sum(sum(y.values()) for colleges in st['campusMatrix'].values()
                for y in colleges.values()),
            8, 'campusMatrix 必须同步归并，否则选校区后数字分叉')
        self.assertEqual(st['lectureCount'], 12,
                         '顶部 lectureCount 必须仍是数据条数（用户拍板不随归并变动）')
        self.assertEqual(st['sourceNoticeCount'], 3,
                         '来源通知数按唯一 URL，不受统计归并影响')

    def test_72_最小索引保持逐场全量(self):
        data = self._sample()
        st = gen.build_stats(data, '2026-11-06T00:00:00+08:00')
        real = [l for l in st['lectures'] if not l.get('p')]
        self.assertEqual(len(real), len(data),
                         '访问/点赞/想听仍逐场记账，最小索引不得跟着归并删条')

    def test_73_真实产物矩阵合计与活动口径对账(self):
        """独立重算（不调用被测函数），防止归并只改了部分矩阵。"""
        sp = os.path.join(ROOT, 'site', 'lectures', 'stats.json')
        lp = os.path.join(ROOT, 'site', 'lectures.json')
        if not (os.path.exists(sp) and os.path.exists(lp)):
            self.skipTest('stats.json / lectures.json 未生成（本地未跑生成器）')
        with open(sp, encoding='utf-8') as f:
            st = json.load(f)
        with open(lp, encoding='utf-8') as f:
            data = (json.load(f) or {}).get('data') or []
        groups = {}
        for i, r in enumerate(data):
            groups.setdefault(gen.forum_group_key(r), []).append(i)
        skip = set()
        forum_first = set()
        expect = 0
        # 独立重算（不调用被测的 forum_stat_groups）：可折叠组按「组内单位并集」
        # 计 1 场，其余记录逐条按自身单位累加。2026-11-06 2B 后对账口径同步更新；
        # 2026-11-11 地点分流后，多地点组也归入「逐条累加」（判据由
        # tests/test_venue_fold.py 独立守卫，这里只做矩阵对账）。
        blocked = gen.venue_blocked_groups(data)
        for key, idxs in groups.items():
            if len(idxs) >= 4 and key not in blocked:
                skip.update(idxs[1:])
                forum_first.add(idxs[0])
                merged = []
                for i in idxs:
                    r = data[i]
                    for c in [r.get('college')] + [s.get('college') for s in r.get('sources') or []]:
                        if c and c not in merged:
                            merged.append(c)
                expect += len(merged) if merged else 1
        for i, r in enumerate(data):
            if i in skip or i in forum_first:
                continue
            units = []
            for c in [r.get('college')] + [s.get('college') for s in r.get('sources') or []]:
                if c and c not in units:
                    units.append(c)
            expect += len(units) if units else 1
        got = sum(sum(y.values()) for y in st['matrix'].values())
        self.assertEqual(got, expect,
                         'matrix 合计与独立重算的活动口径不一致（某处漏了归并或漏了展开）')
        self.assertEqual(st['lectureCount'], len(data),
                         '顶部数字必须等于前端切片条数')

    def test_74_FORUM_MIN全站同源且虚拟索引不再硬编码3(self):
        with open(os.path.join(ROOT, 'scripts', 'generate_frontend_data.py'),
                  encoding='utf-8') as f:
            gsrc = f.read()
        with open(os.path.join(ROOT, 'site', 'app.computed.js'), encoding='utf-8') as f:
            csrc = f.read()
        with open(os.path.join(ROOT, 'tests', 'js', 'liked_filter_keys.js'),
                  encoding='utf-8') as f:
            tsrc = f.read()
        self.assertIsNotNone(re.search(r'^FORUM_MIN = 4$', gsrc, re.M),
                             '生成器缺 FORUM_MIN=4 常量')
        self.assertIsNotNone(re.search(r'const FORUM_MIN = 4;', csrc),
                             '前端 FORUM_MIN 不再是 4（统计判据会分叉）')
        self.assertIn('idx not in skip_stat_indexes', gsrc,
                      '统计矩阵未按活动口径跳过组内非首条')
        self.assertIn('< FORUM_MIN', gsrc,
                      '页面级虚拟索引仍可能硬编码 3，会与合并卡口径分叉')
        # 2026-11-11 按地点分流（f269c20）后判据变成
        # `if (n >= 4 && !blockedDays.has(gk))`：同源同日 ≥4 场但多地点、前端
        # 逐场展开（vf=0）的组不再有整页赞入口，build_stats 也不补虚拟索引。
        # 守卫只锁阈值，不再逐字匹配条件，免得 JS 每次加条件都要同步改这里。
        self.assertIsNotNone(re.search(r'if \(n >= 4\b', tsrc),
                             'test_05 的合并页判据不再是 4，会与合并卡口径分叉')

    def test_75_论坛组跨单位按并集各计1场(self):
        """2B：组内某条带 sources 联办单位时，归并后的 1 场活动在这些单位各计 1 次。"""
        data = []
        for i in range(4):
            r = self._rec('http://x/forum.html', '2025-05-01 09:00:00',
                          ck=f'http://x/forum.html~{i + 1}', college='学院A')
            if i == 2:
                r['sources'] = [{'college': '学院B', 'campus': '大学城',
                                 'sourceUrl': 'http://y/b.html'}]
            data.append(r)
        st = gen.build_stats(data, '2026-11-06T00:00:00+08:00')
        self.assertEqual(st['matrix']['学院A']['2025'], 1)
        self.assertEqual(st['matrix']['学院B']['2025'], 1,
                         '组内联办单位不得被静默漏计')
        self.assertEqual(sum(st['yearTotals'].values()), 2,
                         '1 场活动 × 2 个归属单位 = 2 个讲座-单位计数')
        real = [l for l in st['lectures'] if not l.get('p')]
        self.assertEqual(len(real), 4, '最小索引必须仍逐场全量')
        self.assertEqual(real[2]['cs'], ['学院A', '学院B'],
                         '访问 / 点赞 / 想听索引的 cs 不得被并集改写')
        self.assertIn('学院B', st['campusMatrix'].get('大学城', {}),
                      '校区矩阵也要按并集展开')

    def test_76_并集守卫与判据同源(self):
        """2A：并集完整覆盖组内单位；判据不得掺入 college（2C 回潮会与前端分叉）。

        2026-11-11 地点分流补充：多地点组整体不折叠也不归并，故「首条必有
        override」只对**可折叠组**成立；对被拦组反向锁定 skip / overrides
        都不含该组任何下标，避免展示层逐场展开、统计表仍按 1 场活动计。
        """
        with open(os.path.join(ROOT, 'data', 'lectures.json'), encoding='utf-8') as f:
            data = (json.load(f) or {}).get('data') or []
        skip, overrides = gen.forum_stat_groups(data)
        self.assertEqual(skip, gen.forum_stat_skip_indexes(data),
                         '兼容入口与实际分组必须逐字同口径')
        self.assertGreater(len(overrides), 0, '当前数据应有论坛组')
        blocked = gen.venue_blocked_groups(data)
        self.assertGreater(len(blocked), 0, '当前数据应有多地点、逐场展开的组')
        groups = {}
        for i, r in enumerate(data):
            groups.setdefault(gen.forum_group_key(r), []).append(i)
        for key, idxs in groups.items():
            if len(idxs) < 4:
                continue
            if key in blocked:
                for i in idxs:
                    self.assertNotIn(i, skip,
                                     '多地点组已逐场展开，统计侧不得再跳过组内非首条')
                    self.assertNotIn(i, overrides,
                                     '多地点组不得生成并集 override（否则统计仍算 1 场）')
                continue
            first = idxs[0]
            self.assertIn(first, overrides)
            expect = []
            for i in idxs:
                for c in gen.stat_units(data[i]):
                    if c not in expect:
                        expect.append(c)
            self.assertEqual(overrides[first]['units'], expect,
                             '并集必须等于组内全部单位（独立重算）')
            self.assertTrue(set(gen.stat_units(data[first])).issubset(set(expect)),
                            '并集不得丢掉首条自己的单位')
        with open(os.path.join(ROOT, 'scripts', 'generate_frontend_data.py'),
                  encoding='utf-8') as f:
            gsrc = f.read()
        # 分组键单点在 forum_group_key；不得改回按 college 分组（2C 回潮会与前端分叉）
        self.assertIn('def forum_group_key(item):', gsrc,
                      '判据必须收敛为单一函数，不得在各处重写元组')
        self.assertIn(
            "return ((item.get('sourceUrl') or ''), (item.get('lectureStart') or '')[:10])",
            gsrc, '分组键必须与前端 mergedDayKey 同源（源页 + 日期），不得按学院分组')
        self.assertIn('groups.setdefault(forum_group_key(item), []).append(idx)', gsrc,
                      'forum_stat_groups 必须复用统一分组键')
        self.assertIn('count_units = override', gsrc,
                      '统计矩阵必须消费并集，否则 2B 未落地')
        with open(os.path.join(ROOT, 'site', 'app.computed.js'),
                  encoding='utf-8') as f:
            csrc = f.read()
        self.assertIn(
            "const mergedDayKey = l => (l.sourceUrl || '') + '|' "
            "+ (l.lectureStart || '').slice(0, 10);",
            csrc, '前端 mergedDayKey 与 Python forum_group_key 必须逐字同口径')


class StatsModeNoteTest(unittest.TestCase):
    """统计页 A+（2026-11-06 用户拍板）：口径提示条 + 说明文字按 displayMode 切换。

    讲座数列是「活动」口径、访问 / 点赞 / 想听是「逐场」口径，两种口径在同一张
    表里共存。切换模式时文案必须同步切换，桌面与移动端两套表格的核心文案逐字一致。
    顶部 lectureCount 与列名「讲座数」按用户要求不动。
    """

    @classmethod
    def setUpClass(cls):
        with open(os.path.join(ROOT, 'site', 'stats.html'), encoding='utf-8') as f:
            cls.html = f.read()

    def test_77_四种模式都有口径提示且提示条在两套表格之外(self):
        h = self.html
        self.assertEqual(h.count('· 活动口径'), 1, 'count 提示应只有一条')
        self.assertEqual(h.count('· 逐场口径'), 3, '访问 / 点赞 / 想听各一条')
        self.assertIn("v-else>想听数列", h, '缺兜底分支，未知模式会显示空白提示')
        self.assertLess(h.index('口径提示条'), h.index('桌面端（≥640px）'),
                        '提示条必须放在两套表格之外共用一份')

    def test_78_两处说明文字按模式分段且核心文案一致(self):
        h = self.html
        count_note = (
            '说明：同一讲座由多个单位联合发布（跨源合并）时，在每个相关单位各计 1 次；'
            '同一论坛 / 会议议程拆出的多场报告，在统计表中按 1 场计（首页列表仍逐场展示）。'
            '因此「各单位计数之和」与顶部「去重后讲座总数」不必相等。'
            '表内为归并后的场次，列名沿用「讲座数」。')
        other_note = (
            '说明：访问量、点赞数、想听数按每一场讲座逐条统计（论坛 / 会议议程拆出的'
            '各场报告分别计入），与「讲座数」列的活动口径不同，因此切换后排序与合计'
            '可能不一致。同一讲座由多个单位联合发布时，在每个相关单位各计 1 次。')
        self.assertEqual(h.count(count_note), 2,
                         '桌面 / 移动的 count 文案必须逐字一致（第 3 处收口）')
        self.assertEqual(h.count(other_note), 2,
                         '桌面 / 移动的逐场文案必须逐字一致')
        self.assertNotIn('说明：同一讲座若由多个单位联合发布', h,
                         '旧版单段说明仍在，切换模式后文案不会变')
        self.assertIn("v-if=\"summary && summary.lectureCount && displayMode === 'count'\"", h)
        self.assertIn("v-else-if=\"summary && summary.lectureCount\"", h)
        self.assertIn("<p v-if=\"displayMode === 'count'\"", h)
        self.assertIn('<p v-else class="mt-3 px-4 pb-4', h)
        self.assertEqual(h.count('左右滑动查看各年份数据。'), 2,
                         '只有移动端两处补滑动提示，桌面不应出现')


class StatsYearTotalsDerivedTest(unittest.TestCase):
    """yearTotals 单一事实源（2026-11-06）。

    评审 #26 要求保留该字段供外部消费者与回归用例，但统计页并不读它；
    此前在遍历里单独累加，与 matrix 构成两套口径——将来改归并规则漏改一边，
    页面与测试都会全绿，产物却悄悄分叉。现改为返回前从 matrix 派生，
    以下守卫锁死「字段保留、口径同源」这一约定。
    """

    @staticmethod
    def _from_matrix(st):
        """按矩阵独立重算年份合计（不依赖被测字段）。"""
        out = {}
        for year_map in st['matrix'].values():
            for y, n in year_map.items():
                out[y] = out.get(y, 0) + n
        return out

    def test_构造数据_含论坛归并跨年跨单位时同源(self):
        data = ForumStatDedupTest._sample()
        data.append(ForumStatDedupTest._rec('http://x/d.html',
                                           '2024-03-01 09:00:00', college='学院B'))
        st = gen.build_stats(data, '2026-11-06T00:00:00+08:00')
        self.assertEqual(dict(st['yearTotals']), self._from_matrix(st))
        self.assertIn('2024', st['yearTotals'])
        self.assertIn('2025', st['yearTotals'])

    def test_全量真实数据同源(self):
        with open(DATA_PATH, encoding='utf-8') as f:
            data = json.load(f)['data']
        st = gen.build_stats(data, '2026-11-06T00:00:00+08:00')
        self.assertEqual(dict(st['yearTotals']), self._from_matrix(st))
        self.assertEqual(sum(st['yearTotals'].values()),
                         sum(sum(m.values()) for m in st['matrix'].values()))

    def test_产物stats_json同源(self):
        path = os.path.join(ROOT, 'site', 'lectures', 'stats.json')
        with open(path, encoding='utf-8') as f:
            st = json.load(f)
        self.assertEqual(dict(st['yearTotals']), self._from_matrix(st),
                         '产物里的 yearTotals 必须与同文件 matrix 一致')

    def test_源码不得恢复独立累加器(self):
        path = os.path.join(ROOT, 'scripts', 'generate_frontend_data.py')
        with open(path, encoding='utf-8') as f:
            src = f.read()
        self.assertNotIn('year_totals[cell_year] = year_totals.get', src,
                         'yearTotals 必须由 matrix 派生，独立累加会重新引入双轨分叉')


if __name__ == '__main__':
    unittest.main(verbosity=2)
