"""华南师范大学讲座采集器：列表页 -> 详情页 -> 去重 -> data/lectures.json。"""
import os
import re
import sys
import json
import time
import yaml
import datetime
import random
import threading
import requests
import charset_normalizer
from concurrent.futures import ThreadPoolExecutor, as_completed
from functools import wraps
from urllib.parse import urljoin, urlparse
import urllib.robotparser  # _can_fetch() 依赖：缺失会被 except 静默吞掉，导致 robots 合规失效
from bs4 import BeautifulSoup, Comment

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'scripts'))
from parsers import (parse_detail, is_lecture, is_news_record,  # noqa: E402
                     get_attachment_events, clear_attachment_events,
                     safe_request)
from timeparse import current_year  # noqa: E402
from excluded_urls import load_excluded, canon_url_key as _canon_url_key  # noqa: E402
from env_flags import flag as env_flag  # noqa: E402  开关真值判定的单一事实源
import field_vocab  # noqa: E402  讲者归一/职称词表单一事实源（B6 口径收敛）

HEADERS = {'User-Agent': 'Mozilla/5.0 (compatible; SCNULectureAggregator/0.1)'}
TIMEOUT = 15
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _atomic_write_json(path, obj, indent=2):
    """原子写 JSON：先写 .tmp 再 os.replace，避免中途崩溃/被杀留下截断 JSON。

    newline='\\n'（AGENTS.md §1 铁律，2026-11-14 复核补同款）：本函数写
    last_scrape/scrape_ledger/source_health 等跟踪文件，Windows 文本模式
    无此参会落成 CRLF，与 .gitattributes 的 eol=lf 背离。
    """
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8', newline='\n') as f:
        json.dump(obj, f, ensure_ascii=False, indent=indent)
    os.replace(tmp, path)


def _decide_updated_at(prev_updated_at, before_snapshot, out, now_iso, is_incremental):
    """决定本次写盘使用哪个 updatedAt（拆分更新时间，2026-09-10）。

    updatedAt 的语义是「数据最后一次真正变化的时间」，而不是「程序最后一次运行的时间」。
    增量模式且本次前后内容完全一致时沿用旧值：否则「没抓到新讲座也改写数据文件」会让
    每日 CI 提交与本地人工推送争抢 `updatedAt` 所在的那一行，产生纯由时间戳造成的伪
    冲突。页面要展示的「今天跑过没」由独立的 site/lectures/last_run.json 承担。

    判定保守：非增量模式、缺少旧值或快照、比较异常，一律按「有变化」处理（退化为原有
    行为），绝不因误判成「没变化」而丢掉更新。
    """
    if not is_incremental or not prev_updated_at or before_snapshot is None:
        return now_iso
    try:
        if json.dumps(out, ensure_ascii=False, sort_keys=True) == before_snapshot:
            return prev_updated_at
    except Exception:
        pass
    return now_iso


def _decode_html(raw):
    """鲁棒解码 HTML：优先 <meta charset> 声明，其次 UTF-8 严格，再次 GB18030 兜底。

    华师站点编码混杂（现代站 UTF-8、老站 GBK/GB2312）。仅用 charset_normalizer 易把
    GBK 误判为 UTF-8（页面混有 ASCII 时），导致中文乱码、日期解析错位（如 ibc 站点把
    「2025年12月30日」丢失，侧边栏 ASCII 日期被误当讲座时间）。故增加 meta 声明优先 +
    GB18030 超集兜底，覆盖绝大多数中文站点。
    """
    # 1) <meta charset> / <meta http-equiv=Content-Type> 显式声明优先
    try:
        head = raw[:2048].decode('latin-1', errors='ignore')
        m = re.search(r'charset\s*=\s*[\'"]?\s*([a-z0-9\-_]+)', head, re.I)
        if m:
            enc = m.group(1).strip().lower()
            if enc in ('gb2312', 'gbk', 'gb18030', 'gbk2312'):
                enc = 'gb18030'
            elif enc in ('big5', 'big5hkscs'):
                enc = 'big5'
            if enc not in ('utf-8', 'utf8', 'us-ascii', 'ascii', 'iso-8859-1'):
                try:
                    return raw.decode(enc)
                except UnicodeDecodeError:
                    pass
    except Exception:
        pass
    # 2) UTF-8 严格优先（现代站点主流）
    try:
        raw.decode('utf-8')
        return raw.decode('utf-8')
    except UnicodeDecodeError:
        pass
    # 3) GB18030 兜底（GBK/GB2312 超集，覆盖老站点）
    try:
        return raw.decode('gb18030')
    except UnicodeDecodeError:
        pass
    # 4) charset_normalizer 最终兜底
    best = charset_normalizer.from_bytes(raw).best()
    if best:
        return str(best)
    return raw.decode('utf-8', errors='replace')



# ---- 抓取礼貌性（2026-09-06）----
# ① robots.txt：站点声明 Disallow 的路径不抓（按域名缓存一次解析结果）；
#    robots.txt 不可达/404 时按惯例默认允许。
# ② 抖动：每次成功抓取后随机延迟 0.2~0.6s，避免对源站的规律性高频请求。
_ROBOTS_CACHE = {}
_ROBOTS_LOCK = threading.Lock()
_ROBOTS_MAX_BYTES = 512 * 1024


def _allowed_host(url, allowed_domains):
    try:
        parts = urlparse(url)
        host = (parts.hostname or '').lower().rstrip('.')
    except ValueError:
        return False
    return any(host == d.lower().rstrip('.') or host.endswith('.' + d.lower().rstrip('.'))
               for d in allowed_domains)


def _can_fetch(url, allowed_domains=None):
    """robots.txt 合规检查。返回 False 表示站点明确 Disallow 该路径。

    allowed_domains 传入时做**前置短路**（2026-10-02）：域名不在白名单的 URL
    连robots.txt 都不必问。原实现把robots 检查放在白名单校验之前，于是列表页里
    出现的任意外站/内网链接（如 http://169.254.169.254/... 或第三方站点）都会先
    触发一次 `GET {scheme}://{host}/robots.txt` 才被白名单拒掉——构成盲 SSRF
    探测（响应不回传故无法读数据，但请求确实发出），且对被注入的第三方站点是
    一次无谓打扰。robots 查询按host 缓存，同 host 只花一次，故影响面有限，
    但白名单判据本就在函数开头、无任何成本，不该排在网络请求之后。
    """
    try:
        parts = urlparse(url)
        host = (parts.hostname or '').lower().rstrip('.')
        port = parts.port
    except ValueError:
        return True
    scheme = parts.scheme or 'https'
    netloc = '[' + host + ']' if ':' in host else host
    if port is not None and port != (443 if scheme == 'https' else 80):
        netloc += ':' + str(port)
    # 白名单前置：不在白名单直接返回「无需再查」——调用方随后会自行拒绝该 URL。
    # 这里返回 True（视为「未禁止」）而非 False，因为拒绝理由是白名单而非 robots，
    # 交给调用方统一判定可避免日志里出现误导性的「robots 禁止」。
    if allowed_domains and not _allowed_host(url, allowed_domains):
        return True
    with _ROBOTS_LOCK:
        rp = _ROBOTS_CACHE.get(netloc)
    if rp is None:
        rp = False  # False = 「robots 不可达，默认允许」的哨兵
        r = None
        try:
            r = safe_request('GET', f'{scheme}://{netloc}/robots.txt',
                             headers=HEADERS, timeout=10, stream=True,
                             max_redirects=0)
            if r.status_code == 200:
                body = bytearray()
                for chunk in r.iter_content(chunk_size=65536):
                    body.extend(chunk)
                    if len(body) > _ROBOTS_MAX_BYTES:
                        raise ValueError('robots.txt 超过 512KB 上限')
                text = bytes(body).decode('utf-8', 'replace')
                if text.strip():
                    rp = urllib.robotparser.RobotFileParser()
                    rp.parse(text.splitlines())
        except Exception as e:
            # 不静默：曾因漏写 import urllib.robotparser，AttributeError 被此 except 吞掉，
            # 导致 robots 合规长期静默失效而无人察觉。失败必须留下痕迹。
            print(f'[WARN] robots.txt 解析失败，按「默认允许」处理 {host}: '
                  f'{type(e).__name__}: {e}', file=sys.stderr)
            rp = False
        finally:
            if r is not None:
                r.close()
        with _ROBOTS_LOCK:
            _ROBOTS_CACHE[netloc] = rp
    if rp is False or rp is None:
        return True
    return rp.can_fetch('*', url)


# 抓取域名白名单默认值（2026-10-14 P1-3）：fetch() 的 allowed_domains 不再有
# 「不传就不设防」的选项。历史上默认 None = 跳过校验，安全性靠每个调用方记得
# 传——任何新调用方沿用默认值，即可让页面内注入的 URL（如
# http://169.254.169.254/...）打出真实请求。改为内置默认白名单；确需抓取
# 授权域外的调试场景显式传参。
DEFAULT_ALLOWED_DOMAINS = ['scnu.edu.cn']
# 手动跟随重定向的跳数上限（2026-10-14 P1-5）：requests 默认
# allow_redirects=True 只校验首跳 URL，302 跳内网/任意域会整体逃逸白名单。
# 改为 allow_redirects=False + 逐跳校验；高校站点统一跳转/SSO 一般 1-2 跳，
# 超过 5 跳视为异常拒绝。
MAX_REDIRECTS = 5


def fetch(url, _retries=3, allowed_domains=None, status_out=None):
    """下载页面并鲁棒解码。

    网络层异常（连接重置 ECONNRESET / 超时 / 断流 等 requests.RequestException）
    做指数退避重试，避免偶发抖动被误判为死链而漏抓；死链（HTTP 4xx/5xx）
    返回 None，不重试（错误页无正文可解析）。重试耗尽仍失败返回 None
    （调用方按死链处理）。

    status_out（可选 dict）：非 200 时把 HTTP 状态码写进 `status_out['code']`。
    调用方据此区分「页面已删除（404/410，终态）」与「可重试故障（超时/5xx/403）」
    ——404 当成失败会让 failed_sources 常年非空、冻结水位并让 gate 每班报红
    （2026-11-20 计算机学院列表页残留 5 条老链接实测）。

    安全加固（2026-08-15，2026-10-14 补强 P1-3/P1-5）：
      - 响应大小上限 20MB（stream=True 限量读取），避免超大响应撑爆内存；
      - 状态码校验：仅 200 视为成功，其余返回 None；
      - 域名白名单 allowed_domains（None 时取 DEFAULT_ALLOWED_DOMAINS）：
        只允许抓取本源或授权域名，防止页面内注入的恶意 URL 触发 SSRF；
      - 重定向逐跳校验（P1-5）：allow_redirects=False + 手动跟随，首跳与
        每一跳都重新过 scheme/域名白名单/robots——requests 默认只校验首跳，
        302 跳内网会逃逸白名单；
      - robots.txt 合规（2026-09-07 接线）：尊重站点 Disallow 声明，
        按域名缓存一次解析结果；不可达/404 按惯例默认允许。
    """
    import random
    from urllib.parse import urljoin, urlparse
    # None = 内置默认白名单（不再有「不设防」选项）
    allowed = allowed_domains or DEFAULT_ALLOWED_DOMAINS
    # scheme 硬校验：只允许 http/https（挡住 file:// 等非常规 scheme）
    if urlparse(url).scheme not in ('http', 'https'):
        print(f'[WARN] fetch: scheme 不允许 {url}', file=sys.stderr)
        return None
    last_err = None
    for _i in range(_retries):
        try:
            # 逐跳校验 + 手动跟随重定向。robots 前置短路与域名白名单对首跳和
            # 每一跳生效：白名单外 URL 在 _can_fetch 内短路（不查 robots），
            # 随后被域名校验拒绝，全程零对外请求。
            cur = url
            for _hop in range(MAX_REDIRECTS + 1):
                if not _can_fetch(cur, allowed):
                    print(f'[WARN] fetch: robots.txt 禁止 {cur}', file=sys.stderr)
                    return None
                if not _allowed_host(cur, allowed):
                    print(f'[WARN] fetch: 域名不在白名单 {cur}', file=sys.stderr)
                    return None

                r = safe_request('GET', cur, headers=HEADERS, timeout=TIMEOUT,
                                 stream=True, max_redirects=0)

                if r.status_code not in (301, 302, 303, 307, 308):
                    break
                # 重定向：手动取下一跳，循环继续前重新过全部校验
                loc = r.headers.get('Location') or ''
                r.close()
                if not loc:
                    print(f'[WARN] fetch: 重定向无 Location {cur}', file=sys.stderr)
                    return None
                if _hop >= MAX_REDIRECTS:
                    print(f'[WARN] fetch: 重定向超过 {MAX_REDIRECTS} 跳，拒绝 '
                          f'{cur}', file=sys.stderr)
                    return None
                nxt = urljoin(cur, loc)
                next_scheme = urlparse(nxt).scheme
                if next_scheme not in ('http', 'https'):
                    print(f'[WARN] fetch: 重定向目标 scheme 不允许 {nxt}',
                          file=sys.stderr)
                    return None
                if urlparse(cur).scheme == 'https' and next_scheme != 'https':
                    print(f'[WARN] fetch: 拒绝 HTTPS 降级重定向 {nxt}',
                          file=sys.stderr)
                    return None
                cur = nxt

            # 状态码校验：仅 200 视为成功，4xx/5xx 返回 None
            if r.status_code != 200:
                r.close()
                if status_out is not None:
                    status_out['code'] = r.status_code
                print(f'[WARN] fetch: HTTP {r.status_code} {url}', file=sys.stderr)
                return None

            # 响应大小限制：最多读取 20MB，避免超大响应撑爆内存
            content = bytearray()
            for chunk in r.iter_content(chunk_size=65536):
                content.extend(chunk)
                if len(content) > 20 * 1024 * 1024:
                    r.close()
                    print(f'[WARN] fetch: 响应超过 20MB 上限 {url}', file=sys.stderr)
                    return None
            r.close()
            # 抓取礼貌性：成功后随机抖动，避免对源站的规律性高频请求
            time.sleep(random.uniform(0.2, 0.6))
            return _decode_html(bytes(content))
        except requests.exceptions.RequestException as e:
            last_err = e
            # 重试前释放未读完的 stream 响应：iter_content 中途断流时 r 仍持有
            # 连接，不 close 只能等 GC——多轮重试会同时挂着多条僵尸连接。
            # （safe_request 本身失败时 r 尚未赋值，NameError 一并吞掉。）
            try:
                r.close()
            except Exception:
                pass
            if _i < _retries - 1:
                time.sleep(min(1.5 * (2 ** _i), 8) + random.uniform(0, 0.4))
                continue
            print(f'[WARN] fetch failed {url}: {last_err}', file=sys.stderr)
            return None
        except Exception as e:  # 非网络异常（如极端解码情况）：不重试，直接放弃
            try:
                r.close()
            except Exception:
                pass
            print(f'[WARN] fetch error {url}: {e}', file=sys.stderr)
            return None
    return None


NAV_KW = ['首页', '主页', '上一页', '下一页', '尾页', '返回', '更多', '>>',
          'home', 'about', 'contact', 'rss', 'sitemap']
# all_items 模式下，列表标题命中这些词直接视为非讲座（通知/招聘/比赛/培训等），
# 不再下载详情页解析。用于「学术讲座栏目但列表标题即讲座名」的院系（如砺儒论坛、勷勤数学）。
EXCLUDE_TITLE_KW = ['通知', '招聘', '答辩', '公示', '大赛', '初赛', '复赛', '决赛',
                    '培训', '宣讲', '招募', '报名', '征稿', '评奖', '获奖', '喜报',
                    '放假', '就业', '职路', '生涯', '课程', '安排', '年会', '夏令营',
                    '实习', '调剂', '复试', '录取', '考试', '成果获', '研究成果', '论文', '发表',
                    '论点摘编', '出版', '立项', '结项', '获批', '荣获']
# 常见 CMS 内容页 URL 特征：/a/20260616/348.html 或 /xueshujiangzuo/2026/0628/74.html
# article-\d+-\d+-\d+\.html：华师统一内容平台 module.scnu.edu.cn 的详情页格式
# （经管学院学术活动列表 10 条中 9 条指向该平台，缺此分支会被内容页正则整体滤掉）
_CONTENT_URL_RE = re.compile(r'/((a/\d{8}/\d+\.html)|(\d{4}/\d{4}/\d+\.html)|(\d{4}/\d{2}/\d{2}/.*\.html)|(article-\d+-\d+-\d+\.html))', re.I)


def _abs_url(href, page_url):
    """将 href 按当前页 URL RFC 3986 规范解析为绝对地址。

    page_url 为当前正在解析的页面 URL（非站点根 base），
    这样裸相对路径（如 "123.html"）才会相对于当前页解析，
    而非错误地拼到站点根目录。
    """
    if href.startswith('http'):
        return href
    return urljoin(page_url, href)


def collect_links(html, base, list_url=None, collect_mode='auto'):
    """从列表页提取详情页链接。

    collect_mode:
      - auto: 用 is_lecture 标题关键词过滤（默认）。
      - all_items: 不过滤标题关键词，直接抓取列表中看起来像内容项的链接，
                   用于「列表页本身就是讲座列表」的栏目（如行知书院讲座预约）。
    """
    if not html:
        return []
    soup = BeautifulSoup(html, 'html.parser')
    links = []
    list_url_norm = list_url.rstrip('/') if list_url else None
    for a in soup.find_all('a'):
        txt = a.get_text(strip=True)
        href = a.get('href')
        if not href or not txt:
            continue
        # 跳过 javascript、锚点、当前列表页自身
        if href.startswith('javascript') or href == '#' or href.startswith('#'):
            continue
        # 跳过占位/包装链接：外层 <a> 里还包着真实 <a>，它的 href 通常是 content.html / # 等
        if a.find('a'):
            continue
        url = _abs_url(href, list_url or base)
        if list_url_norm and url.rstrip('/') == list_url_norm:
            continue
        # 跳过明显无意义的占位文件名（如 content.html 本身是包装，index.html 是栏目首页）
        path = url.rstrip('/').split('?')[0].lower()
        if path.endswith('/content.html') or path.endswith('/index.html'):
            continue
        if collect_mode == 'all_items':
            # 排除明显导航词
            tlow = txt.lower()
            if any(k in tlow for k in NAV_KW):
                continue
            # 若标题本身明显是讲座（含讲座关键词，如「学者讲坛第2讲丨全英课程学习策略」），
            # 不受 EXCLUDE_TITLE_KW 误杀——避免"课程"等词把真讲座不当作讲座过滤掉。
            # 仅当标题不含任何讲座关键词时，才用 EXCLUDE_TITLE_KW 拦截通知/招聘/培训等。
            if not is_lecture(txt):
                if any(k in txt for k in EXCLUDE_TITLE_KW):
                    continue
            # 排除过短文本（导航常见）
            if len(txt) < 4:
                continue
            # all_items 用于「列表页即讲座列表」的栏目，只保留看起来像内容页的链接
            if not _CONTENT_URL_RE.search(url):
                continue
            links.append((url, txt))
        else:
            if not is_lecture(txt):
                continue
            links.append((url, txt))
    return links


_NEXT_PAGE_KW = ('下一页', '下页', '下一頁', '下一页»', '»', '>>', 'Next', 'next', 'NEXT')


def _next_page_url(html, page_url):
    """从列表页提取「下一页」链接的绝对地址；无则 None。

    用于自动跟随分页：从首列表页开始，沿「下一页」依次抓取，
    直到末页（「下一页」缺失 / 指向自身 / 已访问）为止。避免像
    tongzhigonggao/2.html 那样手工罗列每个分页地址。

    page_url 为当前列表页 URL，供 _abs_url 正确解析相对路径。
    """
    if not html:
        return None
    soup = BeautifulSoup(html, 'html.parser')
    for a in soup.find_all('a'):
        t = a.get_text(strip=True)
        if t not in _NEXT_PAGE_KW:
            continue
        h = a.get('href')
        if not h or h.startswith('javascript') or h == '#' or h.startswith('#'):
            continue
        return _abs_url(h, page_url)
    return None


def _sequential_candidate(cur_url):
    """JS 渲染分页的兜底：列表页静态 HTML 无「下一页」链接（分页器由 JS 注入，
    形如 <div class="pages"></div>），但分页地址遵循 `根目录/N.html` 规律
    （如 /xueshujiangzuo/2.html、/ae/Colloquium/3.html）。根据当前页 URL 推导下一页。

    仅作为 _next_page_url 返回 None 时的兜底；是否采用由调用方结合本页是否
    确有内容（new_count>0）来判断，避免对单页源误翻页。
    """
    if not cur_url:
        return None
    # .../xueshujiangzuo/2.html -> .../xueshujiangzuo/3.html
    m = re.search(r'/(\d+)\.html$', cur_url)
    if m:
        return cur_url[:m.start()] + '/' + str(int(m.group(1)) + 1) + '.html'
    # 根目录形式：.../xueshujiangzuo/ -> .../xueshujiangzuo/2.html
    if cur_url.endswith('/'):
        return cur_url.rstrip('/') + '/2.html'
    return None


def _normalize_title(title):
    """标题归一化：去空白、去常见前后缀与末尾日期，用于同源去重比对。"""
    s = re.sub(r'\s+', '', title.strip())
    # 去掉末尾常见的来源标注
    s = re.sub(r'[（(][^）)]*[）)]$', '', s)
    # 去掉末尾常见的日期（CMS 列表页常把日期拼在标题后）：2026-06-25、2026/06/25、20260625
    s = re.sub(r'(20\d{2}[-/]?\d{2}[-/]?\d{2}|20\d{6})$', '', s)
    return s


# 多轮通知识别（2026-09-03 新增）：同学院发布的同一会议，先发第一轮通知、后发
# 第二轮补充通知（不同 URL）。用户约定「只保留最新一轮」。仅当新记录标题含明确轮次
# 标记才触发替换，配合 同学院+同讲座日+去轮次后标题高度相似+不同URL+新更晚 多重闸门，
# 避免误伤同日同单位的两场不同讲座（如 bd/66 vs bd/67）。
_ROUND_MARKER_RE = re.compile(r'第[一二三四五六七八九十\d]+\s*轮|(?:补充|更新|修订)\s*通知')


def _has_round_marker(title):
    """标题是否含明确轮次标记（第X轮 / 补充·更新·修订通知）。"""
    return bool(_ROUND_MARKER_RE.search(title or ''))


def _strip_round_marker(title):
    """去掉标题中的轮次标记，用于同一会议多轮通知比对。

    例：'…学术研讨会 第二轮会议通知（2019•广州）' -> '…学术研讨会'
        '第二届认知控制学术研讨会：第一轮会议通知' -> '第二届认知控制学术研讨会：'
    """
    t = title or ''
    t = re.sub(r'第[一二三四五六七八九十\d]+\s*轮', '', t)
    t = re.sub(r'(?:补充|更新|修订)\s*通知', '', t)
    t = re.sub(r'会议通知', '', t)
    t = re.sub(r'[（(]\s*第[一二三四五六七八九十\d]+\s*[轮次]?\s*[）)]', '', t)
    t = re.sub(r'\(\s*第[一二三四五六七八九十\d]+\s*[轮次]?\s*[\))]', '', t)
    return _normalize_title(t)


def _multi_round_replace(records):
    """全量模式多轮通知去旧轮：同学院发布的同一会议，先发第一轮、后发第二轮补充通知
    （不同 URL）。仅当同组内存在带轮次标记（第X轮/补充·更新·修订通知）的记录时触发，
    保留 publishTime 最晚的一条（最新一轮），删除较早轮次。

    高置信防误伤：
      - 必须存在轮次标记才触发，否则整组不处理（同日同单位两场不同讲座无标记不误删）；
      - 仅当 (college, 讲座日, 去轮次标题) 三键相同时才视为同会议多轮。
    """
    from collections import defaultdict
    groups = defaultdict(list)
    for idx, r in enumerate(records):
        c = r.get('college', '')
        ls = (r.get('lectureStart') or '')[:10]
        nl = _strip_round_marker(r.get('title'))
        if not nl:
            continue
        groups[(c, ls, nl)].append(idx)
    if not groups:
        return list(records)
    drop = set()
    for key, idxs in groups.items():
        if len(idxs) < 2:
            continue
        # 触发条件：组内至少一条带轮次标记（否则可能是正常同日两场不同讲座）
        if not any(_has_round_marker(records[i].get('title')) for i in idxs):
            continue
        # 保留 publishTime 最晚一条，删除其余
        idxs_sorted = sorted(idxs, key=lambda i: records[i].get('publishTime') or '')
        keep = idxs_sorted[-1]
        for i in idxs_sorted[:-1]:
            if i != keep:
                drop.add(i)
    if drop:
        print(f'[MULTI-ROUND] 全量模式去旧轮 {len(drop)} 条（保留最新一轮）')
        return [r for i, r in enumerate(records) if i not in drop]
    return list(records)


def _completeness(r):
    """记录字段完整度：非空关键字段越多越「完整」，去重/合并时优先保留。"""
    return sum(1 for v in [
        r.get('lectureStart'), r.get('location'), r.get('speaker'),
        r.get('speakerAffiliation'), r.get('topic'), r.get('speakerBio'),
        r.get('abstract')
    ] if v)


def _normalize_speaker(speaker):
    """主讲人归一化：去掉英文头衔前缀与职称后缀，用于跨源匹配。

    口径收敛到 field_vocab.normalize_speaker_key（2026-09-30 B6）。此前本函数
    自带一套内联实现，与 field_vocab.speaker_keys（前端归一键）分叉，且内联版
    存在两处实际缺陷：
      1) 职称表未按长度降序，「副教授」先被「教授」命中 → '张三副教授' 剥成 '张三副'
         （库内实测已污染 2 条：module/3685「刘维泉副」、iqm/189「陈洁 助理」）；
      2) 职称表缺 '特聘/特任/长聘教授'、'助理研究员'、'老师'、'导师'、'博导' 等。
    英文头衔前缀此前只在此处剥、speaker_keys 不剥 → 同一人在落库判重与前端归一
    两侧算出不同键，跨源合并静默失效。

    返回首个归一键（多人姓名取第一人的键，与历史行为一致；完整键组见
    field_vocab.normalize_speaker_key）。
    """
    if not speaker:
        return ''
    keys = field_vocab.normalize_speaker_key(speaker)
    return keys[0] if keys else ''


def _is_valid_speaker_name(name):
    """判断主讲人是否为真实姓名（排除「联系方式」「我校生命」等解析噪声）。

    合法姓名特征：2~30 字符，不含明显非人名词汇。
    上限放宽到 30 是为了容纳 "Dr. Daniel Winney" 这类带头衔的英文全名——
    它们此前被 15 字符上限判为噪声，从而完全不参与跨源合并分组，
    导致同一场讲座在两个学院网站各存一条。误合并风险由下面的
    invalid_keywords 黑名单与调用方的相似度阈值（≥0.25）双重兜底。
    """
    if not name or len(name) < 2 or len(name) > 30:
        return False
    # 明确非法词（解析器常见噪声）
    invalid_keywords = [
        '联系方式', '报名', '投稿', '截止', '审核', '发布', '更新', '修改',
        '创建', '我校', '学院', '中心', '研究院', '实验室', '办公室', '秘书处',
        '组委会', '筹备组', '主办方', '承办方', '协办方', '通知', '公告',
        '欢迎', '敬请', '详情', '咨询', '联系',
    ]
    name_lower = name.lower()
    for kw in invalid_keywords:
        if kw in name:
            return False
    # 纯数字或纯标点
    if re.match(r'^[\d\s\W]+$', name):
        return False
    return True


def _tokenize(text):
    """中文文本分词（字符级 bigram + 长词兜底），用于相似度计算。

    对中文文本比按标点切分更鲁棒：能容忍标点差异（如「以格局铸根基,以传统文化」
    vs 「以格局铸根基以传统文化」），因为共享的字符序列仍会产生重叠 bigram。
    """
    if not text:
        return set()
    # 先去标点，保留纯文字
    clean = re.sub(r'[\s,，。、；；：:！!？?·…—\-()（）\[\]【】""\'\'《》<>""／/]+', '', text)
    if len(clean) < 2:
        return set()
    # 字符级 bigram（相邻两字一组）
    bigrams = {clean[i:i+2] for i in range(len(clean) - 1)}
    # 额外保留 4+ 字符的长片段作为补充信号
    long_tokens = {m.group() for m in re.finditer(r'.{4,}', clean)}
    return bigrams | long_tokens


def _topic_similarity(a, b):
    """两段文本的关键词重叠度（Jaccard 系数）。返回 0~1。"""
    ta, tb = _tokenize(a), _tokenize(b)
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / len(ta | tb)


def _norm_org(rec):
    """取记录的「主讲人单位」并归一化。无单位时返回 ''。"""
    v = (rec.get('speakerAffiliation') or rec.get('affiliation') or '').strip()
    if not v:
        return ''
    v = re.sub(r'[（(].*?[)）]', '', v)                      # 去括号补充说明
    v = re.sub(r'(教授|研究员|副教授|助理教授|讲师|博士|院士|博士生导师|硕士生导师)', '', v)
    return re.sub(r'[\s,，、;；·]+', '', v)


def _same_org(a, b):
    """两条记录的主讲人单位是否一致（用于「同名不同人」防误合并）。

    任一方缺单位时返回 False：宁可留下一条重复，也不能把同名不同单位的
    两个人误并成一场讲座（误合并=丢数据，代价远大于留重复）。
    """
    oa, ob = _norm_org(a), _norm_org(b)
    return bool(oa) and bool(ob) and oa == ob


def _has_exact_time_conflict(a, b):
    """同日两场讲座的硬否决：双方时刻精确到分且不同。"""
    ta = (a.get('lectureStart') or '')[:16]
    tb = (b.get('lectureStart') or '')[:16]
    return (len(ta) == 16 and len(tb) == 16
            and ta[:10] == tb[:10]
            and ta[11:16] != tb[11:16]
            and not field_vocab.is_placeholder_time(a)
            and not field_vocab.is_placeholder_time(b))


def _upgrade_time_fields(primary, others):
    """占位主记录采纳精确时间；四个时间字段整体更新且重复调用幂等。"""
    if not field_vocab.is_placeholder_time(primary):
        return False
    for other in others:
        if field_vocab.is_placeholder_time(other):
            continue
        start = other.get('lectureStart')
        if not start:
            continue
        end = other.get('lectureEnd')
        old_start = primary.get('lectureStart')
        old_end = primary.get('lectureEnd')
        old_unknown = primary.get('timeUnknown')
        old_source = primary.get('timeUnknownSource')
        primary['lectureStart'] = start
        primary['lectureEnd'] = end if end and end > start else None
        primary['timeUnknown'] = False
        primary['timeUnknownSource'] = other.get('timeUnknownSource')
        print('[TIME-UPGRADE] url=%s start=%s->%s end=%s->%s '
              'timeUnknown=%s->False source=%s->%s evidence=%s'
              % (primary.get('sourceUrl') or '', old_start, start, old_end,
                 primary['lectureEnd'], old_unknown, old_source,
                 primary['timeUnknownSource'], other.get('sourceUrl') or ''))
        return True
    return False


def cross_source_dedup(records, preferred_primary_keys=None):
    """跨源去重：不同学院发布的同一讲座合并为一条。

    判定规则（三层）：
      必须条件：同一主讲人（归一化后） + 同一讲座日期（精确到天）
      充分条件（任一满足即合并）：
        1. 标题或 topic 的关键词 Jaccard 重叠度 ≥ 0.25
        2. 同地点（location 完全相同）——覆盖量子物质研究院/物理学院等
           对同一场讲座使用中英文不同风格标题导致文本相似度极低的情况

    合并策略：
      - 保留字段更完整的记录作为主记录（primary）
      - preferred_primary_keys 命中时保留存量 merged 身份，避免计数键随重选漂移
      - 其他记录变为 sources 数组中的条目：{sourceUrl, college, campus, title}
      - 主记录设置 merged=True, sourceCount=len(sources)+1（含自身）

    为什么用「主讲人+日期」而不是纯标题相似：
      同一讲座在不同学院的标题差异极大（如 psy 用短标题"5月31日 林崇德教授砺儒讲坛"，
      skc 用正式长标题"华南师范大学砺儒讲坛第146讲：…"），但主讲人和日期一定一致。

    同单位（同学院）系列分期特例：
      同一张系列海报分期发布（如钱捷《人文精神概论》5 讲，首期页预告全部、后续各期
      发同一张海报的当期预告）。这些记录同主讲、同日、同单位，本就是「同一报告的
      系列预告/更新」，应强制合并为一条（不依赖文本相似度，避免通用系列名 vs 具体
      题目相似度不足而漏合并留下重复），且主记录优先选「listTitle 期号与自身场次
      匹配」的那条（即该页正是讲这期），使每讲归属其当期页、标题正确；不标记 merged。
    """
    preferred_primary_keys = set(preferred_primary_keys or ())
    _CN_NUM = {'一': 1, '二': 2, '三': 3, '四': 4, '五': 5, '六': 6, '七': 7,
               '八': 8, '九': 9, '十': 10, '零': 0, '两': 2}

    def _session_num(text):
        if not text:
            return None
        # 第X讲 / 第X期 / 第X场
        m = re.search(r'第\s*([0-9]+|[一二三四五六七八九十零两]+)\s*[讲期场]', text or '')
        if m:
            tok = m.group(1)
            return int(tok) if tok.isdigit() else _CN_NUM.get(tok)
        # 讲座X（不带「第」，如「系列讲座一」） / （第X期）
        m = re.search(r'讲座\s*([0-9]+|[一二三四五六七八九十零两]+)', text or '')
        if m:
            tok = m.group(1)
            return int(tok) if tok.isdigit() else _CN_NUM.get(tok)
        m = re.search(r'（第\s*([0-9]+|[一二三四五六七八九十零两]+)\s*期）', text or '')
        if m:
            tok = m.group(1)
            return int(tok) if tok.isdigit() else _CN_NUM.get(tok)
        return None

    # 第一轮：按 (speaker_normalized, date) 分组（仅合法姓名参与）
    groups = {}
    for rec in records:
        spk = _normalize_speaker(rec.get('speaker') or '')
        if not _is_valid_speaker_name(spk):
            continue
        date = (rec.get('lectureStart') or '')[:10]
        if not date or date.startswith('0000'):
            continue
        key = (spk, date)
        groups.setdefault(key, []).append(rec)

    # 已被合并进其他记录的 (sourceUrl, lectureIndex) 对（需从最终列表中移除）。
    # 使用 (url, li) 元组而非裸 url：多讲座页面的不同期号共享同一 sourceUrl，
    # 裸 url 会导致同页其他未被合并的期号被连带删除（致命丢数据）。
    merged_urls = set()
    merge_count = 0

    for key, group in groups.items():
        if len(group) < 2:
            continue

        # 组内两两比较：找可合并的对
        n = len(group)
        # union-find 简化版：parent[i]=i 表示独立，否则指向主记录索引
        parent = list(range(n))
        cluster_members = {i: [i] for i in range(n)}

        def find(x):
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        def union(a, b):
            ra, rb = find(a), find(b)
            if ra == rb:
                return
            # 簇级否决防止占位时刻把两场精确时间不同的讲座桥接起来。
            if any(_has_exact_time_conflict(group[x], group[y])
                   for x in cluster_members[ra] for y in cluster_members[rb]):
                return
            parent[rb] = ra
            cluster_members[ra].extend(cluster_members.pop(rb))

        for i in range(n):
            for j in range(i + 1, n):
                if find(i) == find(j):
                    continue
                ri, rj = group[i], group[j]
                # 不同源才考虑合并（同源重复已由 dedup 处理）
                if ri.get('sourceUrl', '').rstrip('/') == rj.get('sourceUrl', '').rstrip('/'):
                    continue
                # 精确时间冲突先于所有合并信号，避免同日两场讲座被误并。
                if _has_exact_time_conflict(ri, rj):
                    continue
                # 同单位（同学院）系列分期：同一张系列海报分期发布，同主讲同日、
                # 且题目足够相似（≥0.25）才视为同一报告的系列预告/更新而合并。
                # ⚠️ 不再「无脑强制合并」：同单位同主讲同日可能是两场不同讲座
                # （如 bd/66 地理信息科学展望 vs bd/67 青年教师如何做好科研），
                # 强制合并会误删不同讲座。故同单位也必须过相似度阈值。
                if ri.get('college', '') and ri.get('college') == rj.get('college'):
                    # 同单位系列分期强信号：同主讲、同日、同 lectureIndex（如钱捷
                    # 《人文精神概论》各期被多个 URL 重复发布，标题分别为完整系列名
                    # 与「第N讲丨具体题目」，文本相似度可能低于 0.25，但显然同一期）。
                    # 用 lectureIndex 相同作为强制合并条件，避免误删同单位同主讲同日
                    # 的*不同*讲座（bd/66 与 bd/67 lectureIndex 均 None，不会触发）。
                    li_a = ri.get('lectureIndex')
                    li_b = rj.get('lectureIndex')
                    if li_a is not None and li_a == li_b:
                        union(i, j)
                        continue
                    ti_a = ri.get('topic', '') or ri.get('title', '')
                    ti_b = rj.get('topic', '') or rj.get('title', '')
                    sim_u = max(
                        _topic_similarity(ri.get('title', ''), rj.get('title', '')),
                        _topic_similarity(ti_a, ti_b),
                    )
                    if sim_u >= 0.25:
                        union(i, j)
                        continue
                # topic 或 title 相似度（含跨字段交叉比较：
                # 有的源把实质内容放 topic、有的放 title，需四向全比）
                ti_a = ri.get('topic', '') or ri.get('title', '')
                ti_b = rj.get('topic', '') or rj.get('title', '')
                sim = max(
                    _topic_similarity(ri.get('topic', ''), rj.get('topic', '')),
                    _topic_similarity(ri.get('title', ''), rj.get('title', '')),
                    _topic_similarity(ti_a, ti_b),          # A有效文本 vs B有效文本
                    _topic_similarity(ri.get('topic', ''), rj.get('title', '')),  # A topic vs B title
                    _topic_similarity(ri.get('title', ''), rj.get('topic', '')),  # A title vs B topic
                )
                if sim >= 0.25:
                    union(i, j)
                    continue
                # 兜底层：同讲者(已在组内) + 同日期(已在组内) + 同地点 → 强信号合并。
                # 覆盖量子物质研究院/物理学院对同一场讲座分别用英文具体题名和中文
                # "学术报告"导致文本相似度 < 0.25 的漏合并场景（2026-09-03 实战：
                # 林树/秦广友/庄鹏飞/Winney 四对均因此漏合并）。
                loc_a = (ri.get('location') or '').strip()
                loc_b = (rj.get('location') or '').strip()
                if loc_a and loc_a == loc_b:
                    # 2026-09-27 二轮审计排期项修复：同地点兜底的误并排除——
                    # 双方 topic 均为实质性题目（≥6 字）且相似度 <0.25 时，更像
                    # 「同讲者同日同址的两场不同讲座」，不按同地点强并（误并=丢
                    # 一场的题目/时间）。量子物质研究院/物理学院的中英文异题场景
                    # 不受影响：其一方为「学术报告」类泛称短题（<6 字），不满足
                    # 双侧实质性条件，照常合并。
                    ta = (ri.get('topic') or ri.get('title') or '').strip()
                    tb = (rj.get('topic') or rj.get('title') or '').strip()
                    if len(ta) >= 6 and len(tb) >= 6 and _topic_similarity(ta, tb) < 0.25:
                        continue
                    union(i, j)
                    continue
                # 兜底层2（2026-09-08）：同讲者(组内) + 同日期(组内) + 同「开始时刻精确到分」
                # + 同单位 → 强信号合并。
                # 覆盖 physics/iqm 等对同一场讲座分别用中英文标题（文本相似度≈0），
                # 且地点写法不同（"理八栋210会议室报告" vs "理8-210报告"）导致前两层
                # 全部漏判的场景（姚德良 2019-11-29 即此类）。
                # 双保险防误并：
                #   ① 单位必须相同（防同名不同人）；任一方缺单位则不启用 ——
                #      宁可留一条重复，也不能把两个人误并成一场（误合并=丢数据）。
                #   ② 排除占位时刻 08:00 —— 那只代表「同一天」，可能是两场。
                t16_a = (ri.get('lectureStart') or '')[:16]
                t16_b = (rj.get('lectureStart') or '')[:16]
                if (t16_a and t16_a == t16_b
                        and not field_vocab.is_placeholder_time(ri)
                        and not field_vocab.is_placeholder_time(rj)
                        and _same_org(ri, rj)):
                    union(i, j)

        # 按 find 结果聚簇执行合并
        clusters = {}
        for i in range(n):
            root = find(i)
            clusters.setdefault(root, []).append(i)

        for root_idx, members in clusters.items():
            if len(members) < 2:
                continue

            # 选主记录：字段完整度优先；若 title 已包含 topic，再加分，
            # 避免 Qian Jie 系列等多源合并后主记录 title 与实际讲座不符。
            def _primary_score(r):
                score = _completeness(r)
                topic = r.get('topic', '')
                title = r.get('title', '')
                if topic and topic in title:
                    score += 3
                # abstract 越长越优：合并（含已合并记录的二次合并）时优先保留
                # 摘要更完整的记录，避免长摘要被短摘要覆盖（如 physics/803 长摘要被 iqm/92 短摘要替代）
                score += min(len(r.get('abstract') or '') // 120, 6)
                # 同单位系列分期：优先选 listTitle 期号与自身场次匹配的记录
                # （该页正是讲这期），使每讲归属其当期页、标题不被张冠李戴。
                sn = _session_num(r.get('listTitle', '')) or _session_num(r.get('sessionNumber', ''))
                own = _session_num(r.get('sessionNumber', ''))
                if own is None and r.get('isMultiLecture') and r.get('lectureIndex') is not None:
                    own = r.get('lectureIndex')
                if sn and own and sn == own:
                    score += 5
                return score

            def _identity(r):
                return (_norm_url(r.get('sourceUrl')), r.get('lectureIndex'))

            preferred_members = [
                idx for idx in members
                if _identity(group[idx]) in preferred_primary_keys
            ]
            primary_idx = max(preferred_members or members, key=lambda idx: (
                _primary_score(group[idx]),
                len(group[idx].get('abstract') or ''),
                len(group[idx].get('speakerBio') or ''),
            ))
            primary = group[primary_idx]
            _upgrade_time_fields(
                primary, [group[idx] for idx in members if idx != primary_idx])

            primary_college = primary.get('college', '')
            seen_colleges = set()
            sources_list = []
            for idx in members:
                if idx == primary_idx:
                    continue
                other = group[idx]
                oc = other.get('college', '')
                # 同 URL 已在前面排除；这里允许同学院不同 URL 的重复合并。
                # 跨院/同学院从记录：合并进主记录，从最终列表移除
                _li = other.get('lectureIndex')
                merged_urls.add((other.get('sourceUrl', '').rstrip('/'), _li))
                # 折叠重复学院（如社科处把同一场讲座发了两次 → 只计一次来源）
                if oc in seen_colleges:
                    continue
                seen_colleges.add(oc)
                sources_list.append({
                    'sourceUrl': other.get('sourceUrl', ''),
                    'college': oc,
                    'campus': other.get('campus', ''),
                    'title': other.get('title', ''),
                })

            # 补全策略：用从记录的非空字段填补主记录的空字段（同/跨院都做）
            for field in ['speakerTitle', 'speakerAffiliation', 'location',
                          'speakerBio', 'organizer', 'abstract']:
                if not primary.get(field):
                    for src_rec in [group[idx] for idx in members if idx != primary_idx]:
                        val = src_rec.get(field)
                        if val:
                            primary[field] = val
                            break

            # 去掉自我合并/重复后已无可合并的跨院来源 → 本簇不作为跨源合并
            if not sources_list:
                merge_count += len(members) - 1
                continue

            # 跨院合并才标记 merged / 记录 sources（真正的多信息源）；
            # 同单位（同学院）的系列分期（同一张系列海报分期发布）属于正常系列更新，
            # 只保留主记录、剔除冗余的同期预告，不标记「多来源提醒」（用户 2026-07-27 明确）。
            cross_college = any(s['college'] != primary_college for s in sources_list)
            if not cross_college:
                merge_count += len(members) - 1
                print(f'[MERGE-SAME-UNIT] {key[0]} @ {key[1]} → {len(members)} 条合并为 1 '
                      f'(同单位 {primary_college}，不标记多来源)')
                continue

            # 如果主记录已有 sources（来自同源去重阶段），合并进去并去重
            # ⚠ 2026-10-08：去重键由 college 改为 **URL**。原按 college 去重会把
            # 「同一学院两个不同 URL 的转发页」吞掉第二条 → sourceCount 少算
            # （实测 iqm/195 林树：sources 实际 1 个却记 sc=1，应为 2）。
            # college 只作**排除主记录本学院**的判据，不再充当去重键——
            # 否则跨学院合并（同学院多来源）永远只能记 1 条来源。
            existing_sources = primary.get('sources') or []
            all_sources = []
            _seen_urls = set()
            for s in existing_sources + sources_list:
                _su = str(s.get('sourceUrl') or '').rstrip('/')
                # 同本学院（非跨单位）不计入；同 URL 幂等去重（每日增量重复抓会命中）
                if not _su or _su in _seen_urls or s.get('college', '') == primary_college:
                    continue
                _seen_urls.add(_su)
                all_sources.append(s)
            primary['sources'] = all_sources
            primary['merged'] = True
            primary['sourceCount'] = len(all_sources) + 1  # 含自身
            merge_count += len(members) - 1
            print(f'[MERGE] {key[0]} @ {key[1]} → {len(members)} 条合并为 1 '
                  f'(主记录: {primary["college"]} | 来源: {", ".join(s["college"] for s in sources_list)})')

    if merge_count:
        print(f'[MERGE] 跨源去重完成，共 {merge_count} 条被合并')

    # 过滤掉已被合并的从记录
    result = [r for r in records
              if (r.get('sourceUrl', '').rstrip('/'), r.get('lectureIndex')) not in merged_urls]
    return result


def dedup(records):
    """同源去重：同一讲座只保留一条（保留字段更完整的）。

    ⚠️ 判定「同一讲座」必须 4 要素同时相同：
        (college, 归一化标题, 讲座日期, 来源 URL)
    只要 sourceUrl 不同，就视为不同讲座——即便标题撞车
    （例如多期「学术报告通知」仅日期不同、列表标题被 _clean_title 去掉
    日期前缀后都变成「学术报告通知」），也绝不合并且丢弃，否则会把
    大量真实的不同讲座静默删掉。

    这样设计：同一 URL 被不同列表页/不同次抓取重复收录时仍能正确合并
    （同 URL 必然同 key），而不同 URL 的真实讲座永不被误删。
    """
    groups = {}
    for rec in records:
        url = str(rec.get('sourceUrl', '')).rstrip('/')
        ntitle = _normalize_title(rec.get('title', ''))
        ls = (rec.get('lectureStart') or '')[:10]   # 仅取日期部分，忽略具体时分
        # 多讲座拆分：同 sourceUrl 多条（lectureIndex 不同）必须视为不同讲座，
        # 否则会被当成「同 URL 真重复」压成 1 条（如 cs 5708 一页两场）。
        li = rec.get('lectureIndex')
        multi_key = ('#' + str(li)) if (rec.get('isMultiLecture') and li is not None) else ''
        key = (rec.get('college', ''), ntitle, ls, url + multi_key)
        if key not in groups:
            groups[key] = []
        groups[key].append(rec)

    kept = []
    dup_count = 0
    for key, group in groups.items():
        if len(group) == 1:
            kept.append(group[0])
            continue
        # 同 URL 真重复：按字段完整度排序，保留最完整的一条
        group.sort(key=_completeness, reverse=True)
        kept.append(group[0])
        dup_count += len(group) - 1
        print(f'[DEDUP] {key[0]} | {group[0]["title"][:40]} → 保留1条, 去重{len(group)-1}条')
    if dup_count:
        print(f'[DEDUP] 总共去除 {dup_count} 条重复记录')
    return kept


def _norm_url(u):
    """归一化来源 URL：去尾斜杠，用于增量合并时基线/新增的键比对。"""
    return str(u or '').rstrip('/')


# VSB 系站点同一篇文章存在两个 URL 形态（经管学院实证）的归一化 _canon_url_key
# 已下沉至 scripts/excluded_urls.py::canon_url_key（2026-10-14）：is_excluded
# 需要同一套归一，否则名单写 em 形态、记录是 module 形态时排除静默失效。
# 本文件顶部 `from excluded_urls import canon_url_key as _canon_url_key` 导入。


# ── 列表页条目日期候选标记（2026-09-28，2026-11-20 改为仅标记）──────────────
# 日期只用于观测与 PAGESTOP；源站会补录旧讲座，不能据此硬跳过详情页。
_ITEM_DATE_RE = re.compile(r'(20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})')
_ITEM_HOST_TAGS = ('li', 'tr', 'p', 'dd', 'td', 'div')

# 全局累计：列表页条目日期早于水位线的候选链接数（仅标记，不决定是否抓取）。
_LISTDATE_STATS = {'flagged': 0}
_SOURCE_STATS = {}
_METRICS_LOCK = threading.Lock()


def _track_source_metrics(func):
    @wraps(func)
    def wrapped(src, *args, **kwargs):
        name = src['name']
        with _METRICS_LOCK:
            stats = _SOURCE_STATS.setdefault(name, {
                'list_fetches': 0, 'detail_fetches': 0,
                'parsed_records': 0, 'elapsed_seconds': 0.0,
            })
        started = time.perf_counter()
        try:
            return func(src, *args, **kwargs)
        finally:
            with _METRICS_LOCK:
                stats['elapsed_seconds'] += time.perf_counter() - started
    return wrapped


def _bump_source_stat(name, field):
    with _METRICS_LOCK:
        _SOURCE_STATS[name][field] += 1


def _print_source_stats(sources, wall_seconds):
    with _METRICS_LOCK:
        rows = [(src.get('name', ''), dict(_SOURCE_STATS.get(src.get('name', ''), {})))
                for src in sources]
    print('[SOURCE-STATS] 口径：请求按 fetch 调用计（内部重试不重复计）；'
          '解析产出不等于最终新增；耗时含源尾礼貌等待（正常完成为1秒）')
    print('[SOURCE-STATS] 来源 | 列表请求 | 详情请求 | 解析产出 | 耗时(s)')
    total_list = total_detail = total_records = 0
    for name, stats in rows:
        list_fetches = stats.get('list_fetches', 0)
        detail_fetches = stats.get('detail_fetches', 0)
        parsed_records = stats.get('parsed_records', 0)
        elapsed = stats.get('elapsed_seconds', 0.0)
        total_list += list_fetches
        total_detail += detail_fetches
        total_records += parsed_records
        print(f'[SOURCE-STATS] {name} | {list_fetches} | {detail_fetches} | '
              f'{parsed_records} | {elapsed:.3f}')
    # 并发下各源耗时之和会大于墙钟时间，合计行只表达本轮抓取阶段总耗时。
    print(f'[SOURCE-STATS] TOTAL(wall) | {total_list} | {total_detail} | '
          f'{total_records} | {wall_seconds:.3f}')


def _listdate_skip_enabled():
    """SCNU_LISTDATE_SKIP=0 可关闭（回退对照用），默认开启。"""
    return env_flag('SCNU_LISTDATE_SKIP', default='1')


# ── 被拒 URL 台账（2026-09-29）──────────────────────────────────────────────
# 背景：ggy / zhx / ibrr 等「名录式栏目」源的列表页条目绝大多数是回顾报道（判
# SKIP-NEWS）或回溯旧讲座（SKIP-RETRO），既不进库、也不推进本源基线；而增量条目
# 判据 _effective_listdate_cutoff 取 min(全局水位, 本源基线)，这些源的基线停在自己
# 极旧的那条记录上（实测 ggy 2021-12、zhx 2013-05、ibrr 2018-12），判据形同虚设。
# 后果：这些 URL 每轮被重新 fetch+parse，永不收敛——2026-09-29 CI 实测单轮白抓
# 586 页、抓取阶段耗 18m45s、净新增 0 条。
#
# 修法：把「已抓过且判定不入库」的 URL 记进台账，下一轮在 fetch **之前**跳过。
# 这是与「水位线（按日期）」互补的第二本账（按 URL）：水位线管「新的才抓」，
# 台账管「判过的不再判」。两者都只决定「抓不抓」，不改任何字段值。
#
# ⚠ 与 existing_urls 互补而非重叠：已在库的 URL 由 existing_urls 判据先拦，
#   台账只装「抓过但没入库」的 URL，两个集合不相交。
# ⚠ 条目 180 天后自动作废并重判一次，避免一次误判被永久固化（源站也可能换掉旧 URL 的内容）。
# ⚠ 全量模式（--full）只写不读，保证「宁多抓不漏抓」；台账只服务增量轮。
# ⚠ verdict 语义（2026-10-14 P1-4 扩展）：
#   'rejected' = 抓过、判不入库（SKIP-NEWS / SKIP-RETRO），TTL 180 天
#   'old'      = 抓过、条目日期早于基线，TTL 180 天
#   'failed'   = 详情页取回/解析失败（网络/HTTP/parse 异常），TTL 7 天
#     —— P1-4 修正：此前 detail_fails 只上报 err 不进台账，一个永久损坏的
#        详情页（404/改版）每轮都失败 → failed_sources 永远非空 → 全局水位
#        永久冻结、整条增量管线停摆。记入台账后下轮 fetch 前跳过，水位正常
#        推进；7 天 TTL 到期自动重试一次（瞬时故障可恢复，永久故障重新登记）。
_LEDGER_TTL_DAYS = 180
_LEDGER_TTL_BY_VERDICT = {'failed': 7}   # P1-4：失败条目短 TTL，到期重试
_LEDGER_STATS = {'skipped': 0, 'added': 0, 'expired': 0, 'dirty': 0}
_LEDGER = {}  # {canon_url_key: {'v': 'rejected'|'old'|'failed', 'd': 条目日期, 't': 首次记录日}}
_LEDGER_RETRY_KEYS = set()      # 本轮已到期、允许重试的 failed URL
_RETRY_RECOVERED_KEYS = set()   # 本轮重试且已成功解析的 URL，供增量时间门豁免

# 键形态白名单：必须是 _canon_url_key 的两种产出之一——普通 URL，或 vsb 站点组的
# `vsb::代表域名::文章ID`。加这道闸是因为台账键一旦带杂质（空白、方括号、=），
# 运行时算出的干净键永远命中不了它，条目静默失效且从日志看不出来
# （2026-09-29 实测：日志解析误把「URL[SKIP-RETRO]」整段当键写入 3 条）。
_LEDGER_KEY_RE = re.compile(r'^(?:https?://[^\s\[\]=<>]+|vsb::[A-Za-z0-9.\-]+::\d+)$')


def _ledger_enabled():
    """SCNU_LEDGER_SKIP=0 可关闭（回退对照 / 紧急排查），默认开启。"""
    return env_flag('SCNU_LEDGER_SKIP', default='1')


def _ledger_file():
    return os.path.join(ROOT, 'data', 'scrape_ledger.json')


def _ledger_is_fresh(entry):
    """台账条目是否仍在 TTL 期内。

    2026-10-02 提取为独立函数：load（读侧剔除）与 save（写侧过滤）必须用**同一条**
    判据，否则又是一处「同一语义两份实现」（这正是 2026-09-30 评审点名的缺陷模式）。
    读侧与写侧的语义一致性由 tests/test_ledger.py 的静态锁守卫。

    2026-10-14 P1-4：支持按 verdict 分层 TTL——'failed' 条目 7 天到期重试
    （瞬时故障可恢复），'rejected'/'old' 维持 180 天。

    缺 t 的条目保守返回 True（保留）：与读侧既定行为一致，不静默丢弃异常数据。
    """
    t = (entry or {}).get('t') or ''
    if not t:
        return True
    verdict = (entry or {}).get('v') or ''
    ttl = _LEDGER_TTL_BY_VERDICT.get(verdict, _LEDGER_TTL_DAYS)
    limit = (datetime.date.today() - datetime.timedelta(days=ttl)).isoformat()
    return t >= limit


def load_ledger(path=None):
    """读台账并就地做过期清理。缺失/损坏一律退化为空台账——只影响耗时，不影响正确性。"""
    global _LEDGER, _LEDGER_RETRY_KEYS
    path = path or _ledger_file()
    entries = {}
    retry_keys = set()
    try:
        with open(path, encoding='utf-8') as f:
            raw = json.load(f)
        if isinstance(raw, dict) and isinstance(raw.get('entries'), dict):
            entries = raw['entries']
    except FileNotFoundError:
        pass
    except Exception as e:
        print(f'[LEDGER] 台账读取失败，按空台账继续：{e}', file=sys.stderr)
    kept, expired, dirty = {}, 0, 0
    for k, v in entries.items():
        # 键形态净化：盘上若混入脏键（外部脚本/手工编辑写坏），读入即剔除，
        # 下次落盘自然清掉——否则它会一直占位却永不命中。
        if not _LEDGER_KEY_RE.match(str(k)):
            dirty += 1
            continue
        # TTL 判定统一走 _ledger_is_fresh（与 save_ledger 写侧同一判据，见其注释）
        if not _ledger_is_fresh(v):
            if isinstance(v, dict) and v.get('v') == 'failed':
                retry_keys.add(k)
            expired += 1
            continue
        kept[k] = v
    _LEDGER_STATS['expired'] = expired
    _LEDGER_STATS['dirty'] = dirty
    _LEDGER = kept
    _LEDGER_RETRY_KEYS = retry_keys
    if dirty:
        print(f'[LEDGER] 台账中剔除 {dirty} 条形态异常的键'
              f'（含空白/方括号/等号，运行时永不命中）', file=sys.stderr)
    return _LEDGER


def save_ledger(path=None, merge=True):
    """原子写回台账。条目按 key 排序，保证相同内容产出相同字节（避免 CI 无谓提交）。

    merge=True：写前先把盘上已有条目并入内存（内存优先）。这样后写的进程不会
    把别的进程刚写入的条目整体覆盖掉——但这是「读时快照 + last-writer-wins
    合并」，**不是并发安全**：两个进程真正并发时，后写者仍会丢掉先写者在
    「读取之后」新增的条目（原子写只保证读者不见半份文件，不解决写写竞争）。
    当前 --out 仅测试/手动单进程使用（串行执行），无此问题；若将来并发分批
    重抓，需调用侧保证串行或加文件锁——别把这个合并当多进程防护用（原注释
    曾声称「多进程分批不互相覆盖」，与实现不符，2026-10-14 P1-4 修正）。

    2026-10-02 修复 B9（写侧）：merge 会把盘上**已过期**的条目重新并回 _LEDGER，
    随后原样写盘 → 台账永不瘦身，load 时报的「过期作废 N 条」在盘上一个都没少。
    重判语义本身是好的（过期条目已在内存里被剔除，URL 再次出现会照常抓取），
    但磁盘文件只增不减 + 每轮重复报过期，属可修的卫生问题。
    修法：写盘前按与 load 侧同一判据（_ledger_is_fresh）过滤，
    既让文件真正瘦身，也不改变「过期条目不参与命中」的行为。
    """
    path = path or _ledger_file()
    if merge:
        try:
            with open(path, encoding='utf-8') as f:
                raw = json.load(f)
            disk = raw.get('entries') if isinstance(raw, dict) else None
            if isinstance(disk, dict):
                for k, v in disk.items():
                    _LEDGER.setdefault(k, v)
        except FileNotFoundError:
            pass
        except Exception as e:
            # 2026-10-02：原先是裸 `except Exception: pass`，与紧邻的 load 侧
            # （:1005 打印「台账读取失败」）口径不一致——同一个文件损坏，
            # 读的时候有提示、写的时候悄悄吞掉，排查时两边对不上。
            # 这里确实不该中断流程（台账只是加速器，坏了不影响抓取正确性），
            # 但必须留痕：并进来的盘上条目会丢，后续每轮都要重抓这些页。
            print(f'[LEDGER] 盘上台账合并失败，以内存为准继续写'
                  f'（盘上条目本轮未被继承，相关页面下轮会重抓）：'
                  f'{type(e).__name__}: {e}', file=sys.stderr)
    # 写盘前剔除过期条目（同时清掉形态异常键，与 load 侧口径一致）
    entries = {k: v for k, v in _LEDGER.items()
               if _LEDGER_KEY_RE.match(str(k)) and _ledger_is_fresh(v)}
    dropped = len(_LEDGER) - len(entries)
    if dropped:
        print(f'[LEDGER] 写盘前剔除 {dropped} 条过期/形态异常条目（TTL {_LEDGER_TTL_DAYS} 天）',
              file=sys.stderr)
        _LEDGER.clear()
        _LEDGER.update(entries)
    payload = {
        'version': 1,
        'updatedAt': datetime.datetime.now().astimezone().isoformat(timespec='seconds'),
        'ttlDays': _LEDGER_TTL_DAYS,
        'note': '被拒 URL 台账：抓过且判定不入库（新闻报道/回溯稿/历史旧讲座）的详情页，'
                '增量轮 fetch 前直接跳过，避免每轮重复抓取。SCNU_LEDGER_SKIP=0 可临时关闭。',
        'entries': dict(sorted(entries.items())),
    }
    try:
        _atomic_write_json(path, payload)
    except Exception as e:
        print(f'[LEDGER] 台账写入失败：{e}', file=sys.stderr)


def ledger_hit(canon_key):
    return bool(canon_key) and _ledger_enabled() and canon_key in _LEDGER


def ledger_add(canon_key, verdict, item_date='', replace=False):
    """登记一条被拒 URL。已存在的不刷新时间戳：TTL 从首次记录起算，保证会周期性重判。

    replace=True：已存在时改写判定并重置时间戳。仅用于**终态升级**——先按 failed
    记过（7 天后重试）的页面，之后确认是 HTTP 404/410 已删除时，必须升级为 rejected，
    否则每 7 天都会重抓一次死链；普通调用保持原语义（不刷新）。

    键形态不符（含空白/方括号/等号的脏 URL）一律不写：这类键运行时永远命中不了，
    写进去只会让「已判定」的条目静默失效（见 _LEDGER_KEY_RE 注释）。
    """
    if not canon_key or not _ledger_enabled():
        return
    if canon_key in _LEDGER and not replace:
        return
    if not _LEDGER_KEY_RE.match(canon_key):
        return
    _LEDGER[canon_key] = {'v': verdict, 'd': item_date or '',
                          't': datetime.date.today().isoformat()}
    _LEDGER_STATS['added'] += 1


def report_ledger():
    """台账落盘 + 单轮汇总。增量主流程与 --out 局部重抓共用（否则局部重抓的判定白丢）。"""
    if _LEDGER_STATS['added'] or _LEDGER_STATS['expired']:
        save_ledger()
    if _LEDGER_STATS['skipped']:
        print(f'[LEDGER] 本轮按被拒台账跳过 {_LEDGER_STATS["skipped"]} 个详情页（未 fetch、未 parse）')
    if _LEDGER_STATS['added']:
        print(f'[LEDGER] 新增 {_LEDGER_STATS["added"]} 条被拒记录，台账累计 {len(_LEDGER)} 条'
              f'（过期作废 {_LEDGER_STATS["expired"]} 条）')


# ── 残记录重解析台账（2026-11-20）─────────────────────────────────────────
# 病根：源站可能先发「只有标题+日期」的页面，爬虫据此入一条残缺记录（无主讲人、
# 时间只有日期、无地点）；数日后源站才在**同一 URL** 补上海报。增量抓取对已入库
# URL 由 existing_urls 直接跳过（1960 行），残缺值永久固化（xz 367~370 实测）。
# 修法：增量收尾独立扫一遍残缺记录，重抓+重解析，只补全缺失字段。每 URL 有 7 天
# 节流（记在本台账），避免「本来就无主讲人」的活动每轮重抓；每轮限总量防止爆炸。
_REPARSE_INTERVAL_DAYS = 7
_REPARSE_MAX_PER_RUN = 10
_REPARSE_FILE = os.path.join(ROOT, 'data', 'reparse_ledger.json')


def _reparse_enabled():
    """SCNU_REPARSE=0 可关闭（回退对照 / 紧急排查），默认开启。"""
    return env_flag('SCNU_REPARSE', default='1')


def _is_incomplete_record(r):
    """有海报却无主讲人或时间待定 —— 最可能「源站后补信息」的残缺记录。

    判据刻意收窄：必须 hasPosterImage 或 images 非空（纯文本通知页本来就没海报，
    重解析也补不出东西，不参与）。「无主讲人」与「timeUnknown」取或，覆盖本次
    xz 367~370 的两种残缺形态（两者都缺 / 只时间待定）。
    """
    if not isinstance(r, dict):
        return False
    if not (r.get('hasPosterImage') or r.get('images')):
        return False
    return not (r.get('speaker') or '').strip() or r.get('timeUnknown') is True


def _load_reparse_ledger():
    """读 {canon_url: 'YYYY-MM-DD 上次重解析日'}；缺失/损坏退化为空。"""
    try:
        with open(_REPARSE_FILE, encoding='utf-8') as f:
            doc = json.load(f)
        if isinstance(doc, dict) and isinstance(doc.get('entries'), dict):
            return doc['entries']
    except FileNotFoundError:
        pass
    except Exception as e:
        print(f'[REPARSE] 台账读取失败，按空台账继续：{e}', file=sys.stderr)
    return {}


def _save_reparse_ledger(entries):
    _atomic_write_json(_REPARSE_FILE, {'entries': entries})


def reparse_incomplete_records(out):
    """增量收尾：重解析残缺记录，只补缺失字段，就地更新 out。

    sourceUrl 即来源页 URL；节流：距上次重解析 < 7 天跳过（成功补全的记录
    自然不再命中残缺判据，无需特殊处理）。返回 (尝试数, 补全数)。
    """
    if not _reparse_enabled():
        return 0, 0
    today = datetime.date.today()
    ledger = _load_reparse_ledger()
    # 按发布时间倒序，优先新近的（源站补海报更可能发生在近期讲座）
    cands = [r for r in out if _is_incomplete_record(r)]
    cands.sort(key=lambda r: r.get('publishTime') or '', reverse=True)
    tried = filled = 0
    for r in cands:
        if tried >= _REPARSE_MAX_PER_RUN:
            break
        url = r.get('sourceUrl') or ''
        ckey = _canon_url_key(url)
        if not ckey:
            continue  # 无来源 URL：无法重抓，也不能往台账写空键
        last = ledger.get(ckey)
        if last:
            try:
                if (today - datetime.date.fromisoformat(last)).days < _REPARSE_INTERVAL_DAYS:
                    continue
            except (ValueError, TypeError):
                pass  # 脏日期当作从未重解析
        tried += 1
        ledger[ckey] = today.isoformat()  # 先记，避免成功/失败都要重复写
        try:
            html = fetch(url, allowed_domains=['scnu.edu.cn'])
            if not html:
                continue
            got = parse_detail(html, url, college=r.get('college') or '',
                               campus=r.get('campus') or '',
                               list_title=r.get('listTitle') or r.get('title') or '')
            recs = got if isinstance(got, list) else ([got] if got else [])
            if len(recs) != 1:
                continue
            new = recs[0]

            def _missing(v):
                """空值判据：兼容 str / list / None，bool False 视为已有值。"""
                if v is None:
                    return True
                if isinstance(v, str):
                    return not v.strip()
                if isinstance(v, (list, tuple, dict)):
                    return len(v) == 0
                return False

            # 只补缺失字段，不覆盖已有精修值（人工修正、跨源融合都要保住）。
            # 后三项是海报重处理索引，必须与文本字段同步补齐，否则未来按
            # imageParseMethod=vlm 筛重处理集合时仍会漏掉刚修好的记录。
            changed = False
            for k in ('speaker', 'speakerTitle', 'speakerAffiliation', 'speakerBio',
                      'location', 'abstract', 'images',
                      'imageParseMethod', 'vlmExtracted'):
                if _missing(r.get(k)) and not _missing(new.get(k)):
                    r[k] = new[k]
                    changed = True
                elif k == 'vlmExtracted' and r.get(k) is False and new.get(k) is True:
                    # False 是「当时没抽到」的旧状态，不是精修值；新管线抽到了就翻正，
                    # 避免 speakerBio 已补、标记仍说没用 VLM 的自相矛盾。
                    r[k] = new[k]
                    changed = True
            # 时间四字段必须一起更新，避免新 start 配旧 end 造成倒挂。
            new_start = new.get('lectureStart')
            if r.get('timeUnknown') and new_start and not new.get('timeUnknown'):
                new_end = new.get('lectureEnd')
                r['lectureStart'] = new_start
                r['lectureEnd'] = new_end if new_end and new_end > new_start else None
                r['timeUnknown'] = False
                r['timeUnknownSource'] = 'auto'
                changed = True
            elif not r.get('timeUnknown') and _missing(r.get('lectureEnd')):
                new_end = new.get('lectureEnd')
                if new_end and (not r.get('lectureStart') or new_end > r['lectureStart']):
                    r['lectureEnd'] = new_end
                    changed = True
            if changed:
                filled += 1
                print(f'[REPARSE] 补全 {url} | speaker={r.get("speaker")} '
                      f'| start={r.get("lectureStart")}')
        except Exception as e:
            print(f'[REPARSE] 重解析失败 {url}: {e}', file=sys.stderr)
    if tried:
        _save_reparse_ledger(ledger)
        print(f'[REPARSE] 本轮重解析 {tried} 条残缺记录，补全 {filled} 条')
    return tried, filled


def _comment_item_date(cont, url, base_url):
    """从条目容器内的 HTML 注释里找本条目的发布日期；找不到返回 None。

    部分源站把发布日期 meta 整段注释掉（如国际交流合作处列表页：
    `<!-- <li><a href="..."><i class="fas fa-clock"></i> 2026-03-24</a></li> -->`），
    BeautifulSoup 的 get_text() 不含注释 → 抽不到日期 → 增量翻页的 PAGESTOP
    停止判据永不触发，每轮把整站 38 页翻到底（12-22 翻页途中撞上网络不可达而告警）。
    只采信 href 指向本条目 URL 的注释；多个命中时优先带 fa-clock 的发布日期注释，
    避免摘要注释里提到的其他日期被误当发布日期。
    """
    target = _canon_url_key(url)
    fallback = None
    for c in cont.find_all(string=lambda s: isinstance(s, Comment)):
        if not any(_canon_url_key(_abs_url(h, base_url)) == target
                   for h in re.findall(r'href=["\']([^"\']+)["\']', c)):
            continue
        m = _ITEM_DATE_RE.search(c)
        if not m:
            continue
        if 'fa-clock' in c:
            return m
        if fallback is None:
            fallback = m
    return fallback


def _build_item_date_map(html, list_url, base, collect_mode):
    """一次遍历建立 {详情页URL: 'YYYY-MM-DD'} 映射：取每个条目所在容器文本里的日期。

    只在增量模式需要时调用；抽不到日期的条目不进入映射，调用方据此照常抓取。
    """
    out = {}
    if not html:
        return out
    try:
        soup = BeautifulSoup(html, 'html.parser')
    except Exception:
        return out
    list_url_norm = list_url.rstrip('/') if list_url else None
    for a in soup.find_all('a'):
        href = a.get('href')
        if not href or href.startswith('javascript') or href.startswith('#'):
            continue
        url = _abs_url(href, list_url or base)
        if list_url_norm and url.rstrip('/') == list_url_norm:
            continue
        # 找最近的条目容器（含本条目的日期/摘要文本）
        cont = a.find_parent(_ITEM_HOST_TAGS)
        txt = cont.get_text(' ', strip=True) if cont else ''
        if not txt:
            continue
        m = _ITEM_DATE_RE.search(txt)
        if not m and cont is not None:
            m = _comment_item_date(cont, url, list_url or base)
        if not m:
            continue
        try:
            y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
            out[_canon_url_key(url)] = '%04d-%02d-%02d' % (y, mo, d)
        except (ValueError, TypeError):
            continue
    return out


def _should_skip_by_item_date(canon_key, item_date_map, cutoff_date_str):
    """列表页条目日期早于水位线 → 可跳过详情页抓取。抽不到日期则不跳。"""
    if not item_date_map or not cutoff_date_str:
        return False
    d = item_date_map.get(canon_key)
    if not d:
        return False
    return d < cutoff_date_str


def _effective_listdate_cutoff(cutoff_date_str, src_latest_date):
    """列表页条目级跳过判据：取「全局水位」与「本源基线」的更早者。

    背景（2026-09-28 gap 审计）：原实现只用全局水位（since=last_scrape），
    会被其它源的更新拉高；本源严重滞后（哲社落后 4876 天、国际文化 4543 天）
    时若只用全局水位，会把本源 2024~2026 的新公告也一并挡在 fetch 之前
    → 漏抓。改 min 后判据更宽松，只跳过比本源已入库数据还旧的存量，
    本源期间新公告不再被误挡。全量 / 本源无数据 → 退化为 cutoff_date_str（现状）。
    """
    if cutoff_date_str and src_latest_date:
        return min(cutoff_date_str, src_latest_date)
    return cutoff_date_str or ''


# 入库时间门的绝对下限（天）。见 _effective_gate_cutoff 的说明。
GATE_FLOOR_DAYS = 730


def _effective_gate_cutoff(cutoff_dt, src_base_date):
    """入库时间门的水位：min(全局水位, 本源基线)，且不早于全局水位前 GATE_FLOOR_DAYS 天。

    为什么要有（2026-10-22 修复）：
        列表页侧的 `_effective_listdate_cutoff` 早已改成 min 口径（2026-09-28 gap
        审计），但入库前最后一道门（main() 的 is_recent）**仍只用全局水位 since**。
        两者不同源 → 源中断一段时间后恢复时，中断期讲座的 publishTime 与
        lectureStart 都早于全局水位 → 全部 [SKIP-OLD] 丢弃，并被 ledger_add(_, 'old')
        锁 180 天；而水位每轮前移，这个空洞只增不减。

        实测（2026-10-22）：台账 13 条 old 里 7 条「条目日期 ≥ 该源库内最新」，
        逐个 fetch + parse_detail 均能解析出完整记录（讲者/时间/地点齐全），
        纯粹被这道门砍掉 —— 如教科院 a/20250411/6169（2025-04-09 辛涛，
        本源基线仅 2024-11-01）、阿伯丁 a/20240716/418|419（2024-07 曾碧卿）。

    为什么必须加绝对下限（**不能只改成 min**）：
        列表页侧用 min 只决定「要不要 fetch」，多抓一页的代价是网络开销；
        入库侧用 min 是「真的写进库」。若本源基线停在 2013-05-23（哲社实测），
        单纯 min 会让 2013 年之后的所有条目一次性入库 —— 直接部分回退
        2026-08-01 那次修复（那次的目的正是杜绝「2014/2021 远古旧讲座当新事件
        灌入主数据」）。故再取 max(_, cutoff - GATE_FLOOR_DAYS)：只回收最近
        GATE_FLOOR_DAYS 天内的中断期，更久远的存量仍不碰。

    口径与列表页侧保持「同一语义一处实现」：都取本源基线与全局水位的更早者，
    差别只在这里多一道地板。改任一侧请同步另一侧与 tests/ 的回归用例。
    """
    eff = cutoff_dt
    b = _parse_iso(src_base_date) if src_base_date else None
    if b is not None:
        if b.tzinfo is not None:
            b = b.replace(tzinfo=None)
        if b < eff:
            eff = b
    return max(eff, cutoff_dt - datetime.timedelta(days=GATE_FLOOR_DAYS))


def _build_source_latest_date(existing):
    """建 {源名: 该源已入库的最晚条目日期 'YYYY-MM-DD'}。

    翻页停止判据用：列表页严格时间倒序时，若某页**整页**条目日期都早于该源
    已入库的最新条目日期，说明这一页往后全是早已入库的历史内容，继续翻是纯
    重复枚举（每轮 70+ 列表页，白跑网络与枚举开销）。

    刻意**不用**全局水位线（last_scrape）：全局水位一旦被其它源的更新拉高，
    就会把本源还没抓到的旧页整片跳过，代价是漏抓；用「本源自己的最新数据」作
    基准则天然自限——本源没新数据时只翻到遇见存量为止，有新数据时自动多翻。

    源名归一与 _process_source 的 name 保持一致（含跨子域归并：经管学院的详情页
    大量托管在 module.scnu.edu.cn，按域名分别统计会低估水位，故按 sources.yaml
    的 name 归并而非按 URL 域名）。

    2026-10-14 P1-1 修正：基线**钳制在今天**。此前取 max(lectureStart, publishTime)
    无上界，而 lectureStart 是讲座发生时间、可以是未来（实测数学科学学院基线被
    拉到 2026-10-31）。PAGESTOP 判据「整页条目日期 < 基线即停」在基线为未来时
    过于容易触发——第 1 页整页（最晚 10-14）< 10-31 即停，第 2 页的新内容漏抓
    （实测 6 个源基线被未来讲座拉高）。基线的语义是「扫到哪了」，不可能超过
    当前时间：一条未来讲座入库不等于「今天之后的内容都扫过了」。
    """
    _today = datetime.date.today().isoformat()[:10]
    out = {}
    for r in (existing or []):
        name = r.get('college') or ''
        if not name:
            continue
        for fld in ('lectureStart', 'publishTime'):
            v = (r.get(fld) or '')[:10]
            if len(v) == 10 and v > out.get(name, ''):
                out[name] = v
    # 钳制：未来日期不得抬高基线（lectureStart 可预支未来，publishTime 罕见未来）
    return {k: min(v, _today) for k, v in out.items()}


def _cross_source_dup_with_existing(rec, existing_index, no_speaker_index=None):
    """判断 rec 是否与基底 existing 中某条跨源重复，返回命中的基底记录（或 None）。

    用于增量模式：命中后由调用方统一做 merge-into-A 融合（同单位/跨单位均融合，
    因为融合不丢信息、且保留各来源溯源链接，用户约定「多轮大会通知应融合而非留新留旧」）。

    判定分两路（与 cross_source_dedup 一致语义）：
      A. rec 有有效主讲人：查 existing_index[(spk, date)]，沿用既有三层判据
         （同单位同 lectureIndex 强信号 / 相似度≥0.25 / 同精确时刻+同单位兜底）。
      B. rec 无有效主讲人（大会/多轮通知，speaker 留空）：查 no_speaker_index[(college, date)]，
         覆盖「同单位、无轮次标记、可能无精确时刻」的纯粹大会多轮通知 —— 这类记录不进
         existing_index，原逻辑完全检测不到。判据更严（无主讲人弱信号）：
           同单位 + 标题/题目相似度 ≥ 0.6 + 排除「双方都含精确时刻且时刻不同」（不同场次）。
    返回命中的基底记录引用；无命中返回 None。
    """
    spk = _normalize_speaker(rec.get('speaker') or '')
    date = (rec.get('lectureStart') or '')[:10]
    if not date or date.startswith('0000'):
        return None
    # —— 路 A：有有效主讲人 ——
    if _is_valid_speaker_name(spk):
        rivals = existing_index.get((spk, date), [])
        u1 = _norm_url(rec.get('sourceUrl'))
        ti_a = rec.get('topic', '') or rec.get('title', '')
        for r2 in rivals:
            if _norm_url(r2.get('sourceUrl')) == u1:
                continue  # 同 URL 由 seen 处理，不在此判
            if _has_exact_time_conflict(rec, r2):
                continue
            if rec.get('college', '') and rec.get('college') == r2.get('college'):
                # 同单位系列分期强信号：同主讲、同日、同 lectureIndex 才强制视为重复
                #（与 cross_source_dedup 一致；同单位同日也可能是两场不同讲座，
                #  如 bd/66 vs bd/67，lectureIndex 均 None 不会触发，落入下方相似度判定）。
                li_a = rec.get('lectureIndex')
                li_b = r2.get('lectureIndex')
                if li_a is not None and li_a == li_b:
                    return r2
            ti_b = r2.get('topic', '') or r2.get('title', '')
            sim = max(
                _topic_similarity(rec.get('topic', ''), r2.get('topic', '')),
                _topic_similarity(rec.get('title', ''), r2.get('title', '')),
                _topic_similarity(ti_a, ti_b),
                _topic_similarity(rec.get('topic', ''), r2.get('title', '')),
                _topic_similarity(rec.get('title', ''), r2.get('topic', '')),
            )
            if sim >= 0.25:
                return r2
            # 兜底层（与 cross_source_dedup 的「兜底层2」保持一致）：
            # 同讲者(已在组内) + 同日期(已在组内) + 同开始时刻(精确到分) + 同单位 → 重复。
            # 覆盖两院对同一场讲座用中英文不同标题（相似度≈0）且地点写法不同的场景。
            # 同样排除占位时刻、要求双方都有单位（防同名不同人）。
            t16_a = (rec.get('lectureStart') or '')[:16]
            t16_b = (r2.get('lectureStart') or '')[:16]
            if (t16_a and t16_a == t16_b
                    and not field_vocab.is_placeholder_time(rec)
                    and not field_vocab.is_placeholder_time(r2)
                    and _same_org(rec, r2)):
                return r2
        return None
    # —— 路 B：无有效主讲人（大会/多轮通知，speaker 留空）—— 查 no_speaker_index ——
    if no_speaker_index is not None and rec.get('college'):
        rivals = no_speaker_index.get((rec.get('college'), date), [])
        u1 = _norm_url(rec.get('sourceUrl'))
        for r2 in rivals:
            if _norm_url(r2.get('sourceUrl')) == u1:
                continue
            # 无主讲人弱信号：要求至少一方有实质文本，避免空标题误合
            if not (rec.get('topic') or rec.get('title')) or not (r2.get('topic') or r2.get('title')):
                continue
            sim = max(
                _topic_similarity(rec.get('topic', ''), r2.get('topic', '')),
                _topic_similarity(rec.get('title', ''), r2.get('title', '')),
                _topic_similarity(rec.get('topic', '') or rec.get('title', ''),
                                  r2.get('topic', '') or r2.get('title', '')),
            )
            if sim >= 0.6:
                # 排除：双方都含精确时刻且时刻不同 -> 同日不同场次，非重复通知
                t16_a = (rec.get('lectureStart') or '')[:16]
                t16_b = (r2.get('lectureStart') or '')[:16]
                if t16_a and t16_b and t16_a != t16_b:
                    continue
                return r2
    return None


def _merge_record_into(r_new, r_primary):
    """增量模式：把跨源重复的新记录 r_new 融合进已在库的 r_primary。

    语义对齐 cross_source_dedup 的跨院合并分支，但直接修改 r_primary（已入库优先，
    不翻转 primary）：
      - 用 r_new 的非空字段补全 r_primary 的空字段（含 location：主记录已有则不覆盖，
        杜绝 B 的错误地点污染 A 的正确地点——用户/Mimo 铁律）；
      - r_primary 为占位时间时，在幂等守卫前原子采纳 r_new 的精确时间；
      - r_new 的 {sourceUrl,college,campus,title} 追加进 r_primary['sources']；
      - 标记 merged=True, sourceCount=len(sources)+1。
    幂等守卫：若 r_primary['sources'] 已含 r_new 的 sourceUrl，则跳过（每日增量会
    重复抓到 B，避免重复追加 / sourceCount 虚高）。
    同单位/跨单位命中均调用（调用方统一命中即融合）；多轮标记分支在调用前
    已优先处理（保留最新一轮，不进本函数）。
    """
    new_url = (r_new.get('sourceUrl') or '').rstrip('/')
    sources = r_primary.get('sources') or []
    _upgrade_time_fields(r_primary, [r_new])
    # 幂等守卫：sources 已含该 URL → 已融合过，跳过（不重复补全/追加）
    if any((s.get('sourceUrl') or '').rstrip('/') == new_url for s in sources):
        return
    # 补全空字段（location 在主记录有值时不被覆盖）
    for field in ['speakerTitle', 'speakerAffiliation', 'location',
                  'speakerBio', 'organizer', 'abstract']:
        if not r_primary.get(field):
            val = r_new.get(field)
            if val:
                r_primary[field] = val
    # 追加 sources：不仅追加 r_new 自身 URL，还要把 r_new 自带的 sources
    # 一并展开并入 r_primary，避免「三院同讲座」边缘 case 下中间源 B2 丢失。
    # 按 URL 幂等去重；跨单位场景不会与主记录同单位，但需防 r_new.sources 与
    # r_primary 已存在的 sourceUrl 重复。
    urls_present = {(s.get('sourceUrl') or '').rstrip('/') for s in sources}
    for s in (r_new.get('sources') or []):
        u = (s.get('sourceUrl') or '').rstrip('/')
        if u and u not in urls_present:
            sources.append({
                'sourceUrl': s.get('sourceUrl', ''),
                'college': s.get('college', ''),
                'campus': s.get('campus', ''),
                'title': s.get('title', ''),
            })
            urls_present.add(u)
    if new_url and new_url not in urls_present:
        sources.append({
            'sourceUrl': r_new.get('sourceUrl', ''),
            'college': r_new.get('college', ''),
            'campus': r_new.get('campus', ''),
            'title': r_new.get('title', ''),
        })
        urls_present.add(new_url)
    r_primary['sources'] = sources
    r_primary['merged'] = True
    r_primary['sourceCount'] = len(sources) + 1


# 增量时间门：水位线 = since（最近一次增量抓取时间）。
# 一条新抓到的讲座算「近期/未来」⇔ 发布时间 ≥ 水位线 或 事件时间(lectureStart) ≥ 水位线；
# 两者都早于水位线才丢弃，杜绝历史旧讲座冒充当新事件。无宽限（避免拍脑袋魔法数字）。


def _parse_iso(s):
    """解析 ISO 时间字符串为 datetime；失败返回 None。"""
    if not s:
        return None
    s = str(s).strip()
    try:
        return datetime.datetime.fromisoformat(s.replace('Z', '+00:00'))
    except ValueError:
        pass
    try:
        return datetime.datetime.strptime(s[:19], '%Y-%m-%d %H:%M:%S')
    except ValueError:
        return None


def _protect_sources_from_shrink(raw, existing, abort_single=None, shrink_ratio=0.5):
    """按源保护（2026-10-10 改造 4）：全量重建时，某个源产出骤减/归零则回填旧数据。

    背景（P0-1）：`--full` 从空 dict 重建 lectures.json。某个源站改版时，
    列表页可能仍返回 HTTP 200 但 0 条讲座条目（判为「栏目真空，按成功处理」），
    于是该源在新产出里彻底消失——**旧记录被静默抹除，且水位照常推进，
    后续增量再也补不回来**。这类故障在总数层面几乎无感（掉 5% 而已）。

    判据与既有 --source 保护一致，避免两套口径：
      · 新产出 0 条而旧有数据 → 该源整源回填（并打醒目告警）
      · 新产出 < 旧产出 × 50% → 回填**未被新产出覆盖的部分**

    ⚠ 回填必须按 URL 去重：旧记录可能与新产出指向同一场讲座（官网改版
      常伴随 URL 变化）。直接 `raw + old_src` 会让同一场讲座留下两条记录，
      且因 sourceUrl 不同而绕开 test_invariants 的复合键唯一性检查。故这里
      按 _canon_url_key 判重，只回填真正缺失的部分；剩余的同 URL 重复由调用
      链上紧随其后的 dedup()/cross_source_dedup() 统一处理（故本函数必须
      在 dedup **之前**调用）。

    abort_single：指定该参数时（--source 模式），目标源产出 0 条直接中止
    整轮而非回填——保持 2026-09-27 二轮审计 P0-3 的既有语义不变。

    返回：合并后的记录列表（不修改入参）。
    """
    if not existing:
        return raw
    old_by_college = {}
    for r in existing:
        old_by_college.setdefault(r.get('college') or '', []).append(r)
    new_counts = {}
    for r in raw:
        c = r.get('college') or ''
        new_counts[c] = new_counts.get(c, 0) + 1

    out = list(raw)
    for college, olds in old_by_college.items():
        n_old, n_new = len(olds), new_counts.get(college, 0)
        if not n_old:
            continue
        target_is_single = (abort_single is not None
                            and college == abort_single)
        if n_new == 0:
            if target_is_single:
                print(f'[ABORT] --source {college} 新产出 0 条（旧 {n_old} 条），'
                      f'疑似列表页失效或抓取失败，拒绝覆盖以保全该源历史数据。',
                      file=sys.stderr)
                return None                      # None = 调用方中止整轮
            print(f'[WARN-SRC] {college} 新产出 0 条（旧 {n_old} 条）——'
                  f'疑似源站改版/栏目迁移，已回填旧数据以保全历史。', file=sys.stderr)
            out.extend(olds)
            continue
        if n_new < n_old * shrink_ratio:
            # 只回填新产出未覆盖的 URL，避免同一讲座因改版换 URL 而重复入库
            seen = {_canon_url_key(r.get('sourceUrl')) for r in raw}
            missing = [r for r in olds
                       if _canon_url_key(r.get('sourceUrl')) not in seen]
            out.extend(missing)
            print(f'[WARN-SRC] {college} 新产出 {n_new} 条 < 旧 {n_old} 条的 '
                  f'{int(shrink_ratio * 100)}%——疑似抓取失败，已回填 '
                  f'{len(missing)} 条旧记录。', file=sys.stderr)
    return out


def _strict_dup_pair(a, b):
    """两条记录是否为「同一讲座的不同页面」（严格判据，供基底自愈用）。

    比 cross_source_dedup 的入库判据更严（那里是相似度 0.25 / 同地点 / 同精确
    时刻三条充分条件任一），因为这里要动的是**已在库、可能经过人工精修**的记录，
    误合并代价更高：
      - 不同 sourceUrl（同页多场靠 lectureIndex 区分，不算重复）
      - 题目归一后相似度 ≥ 0.9（中文题目跨页通常只差空格/全半角，实测 1.0）
      - 排除「双方都是非占位精确时刻且不同」——那是同日两场不同讲座
    """
    if _norm_url(a.get('sourceUrl')) == _norm_url(b.get('sourceUrl')):
        return False
    ta = a.get('topic') or a.get('title') or ''
    tb = b.get('topic') or b.get('title') or ''
    if not ta or not tb:
        return False
    if _topic_similarity(ta, tb) < 0.9:
        return False
    if _has_exact_time_conflict(a, b):
        return False
    return True


def _heal_base_dups(base_map, existing_index):
    """基底内部跨 URL 重复自愈：把「两条都已在库」的同一讲座融合为一条。

    背景（2026-10-24 用户实测 em/6973 idx3 与 em/6966）：入库侧去重
    `_cross_source_dup_with_existing` 只判「新记录 vs 基底」，**两条都在基底的历史
    重复永远不被复查**——去重机制建立前入库的重复对会长期残留，前端显示成两张卡。
    用户明确要求「每天爬取不应让同一讲座重复出现」，故在增量收尾做一次严格自愈：
    以后任何一天抓到该讲座的新页面时，顺带把基底里的旧重复一并合掉；即使没有新
    页面，每日增量也会扫一遍（严格判据下成本可忽略，3844 条分组遍历 < 1s）。

    融合语义复用 `_merge_record_into`：字段更全者为主，另一方进 sources 保留溯源
    链接，信息零丢失。返回融合条数。
    """
    def _key(r):
        li = r.get('lectureIndex')
        return _norm_url(r.get('sourceUrl')) + ('#' + str(li) if li is not None else '')

    healed = 0
    for _grp in list(existing_index.values()):
        if len(_grp) < 2:
            continue
        # 过滤已被本轮删掉的记录（同一函数内可能连续合并）
        alive = [r for r in _grp if _key(r) in base_map]
        if len(alive) < 2:
            continue
        changed = True
        while changed:
            changed = False
            for i in range(len(alive)):
                for j in range(i + 1, len(alive)):
                    a, b = alive[i], alive[j]
                    if not _strict_dup_pair(a, b):
                        continue
                    # 主记录选择：**有精确时刻的优先**（时间是讲座卡的第一信息，
                    # 「时间待定」那条即使 bio/单位更全也不该当主——它只能提供
                    # 字段补全），其次比字段完整度。实测：6966 有 bio+单位+职称，
                    # 若只比完整度会把 14:15 精确时间换成 00:00 待定，属于倒退。
                    a_placeholder = field_vocab.is_placeholder_time(a)
                    b_placeholder = field_vocab.is_placeholder_time(b)
                    if a_placeholder != b_placeholder:
                        primary, other = (b, a) if a_placeholder else (a, b)
                    elif _completeness(a) >= _completeness(b):
                        primary, other = a, b
                    else:
                        primary, other = b, a
                    _merge_record_into(other, primary)
                    base_map.pop(_key(other), None)
                    alive.remove(other)
                    healed += 1
                    changed = True
                    print(f'[HEAL-DUP] 基底重复已融合: {other.get("sourceUrl")} → '
                          f'{primary.get("sourceUrl")}（{primary.get("lectureStart")}）')
                    break
                if changed:
                    break
    return healed


def incremental_merge(existing, new_records):
    """增量模式合并：existing 基底锁定（不删除/不重组已精修记录），
    仅对新增记录做去重后追加；收尾对基底做一次**严格**跨 URL 重复自愈。

    修复（2026-07-31）：此前为保护精修而完全跳过跨源去重，导致每日增量
    会反复追加「与基底已有讲座跨源重复」的新 URL 记录（即不同学院发布同一
    讲座），日积月累产生重复（钱捷系列、刘学兰等即因此冗余）。现改为：
      1) new_records 内部先做同源去重 + 跨源去重，避免本次批量抓取多 URL
         同讲座互相重复；
      2) new_records 与 existing 基底做跨源比对，命中则融合进基底（不重复追加）；
      3) 收尾 `_heal_base_dups`：基底内部「两条都已在库」的严格重复也一并融合
         （2026-10-24 用户要求：先发后发的同一讲座不能长期并存两张卡）。
    「基底锁定」的边界因此收窄为：**不重组、不改动非重复记录**；仅当两条在库
    记录被严格判为同一讲座（同人同日同题、不同 URL）时才融合。
    """
    base_map = {}
    # 空 sourceUrl 的记录此前被静默丢弃（二轮审计 P0-1 实证）：单独保存，随输出
    # 返回，让 invariant 可见，而不是无声消失。
    no_url_recs = []
    for r in existing:
        u = _norm_url(r.get('sourceUrl'))
        if not u:
            no_url_recs.append(r)
            continue
        li = r.get('lectureIndex')
        key = u + ('#' + str(li) if li is not None else '')
        if key in base_map:
            # 2026-09-27 二轮审计 P0-1：dict 覆盖语义会静默吞掉前一条记录、
            # 日志无痕且护栏不可见——改为显式失败（每日任务红、数据不丢）。
            raise ValueError(
                f'incremental_merge 基底键冲突: {key}——'
                'existing 中存在复合键重复的记录，拒绝静默合并；'
                '请先运行 scripts/fix_ghost_counts.py 或人工核查 data/lectures.json')
        base_map[key] = r
    seen = set(base_map.keys())

    # 新增记录：先同源去重，再跨源去重（new 内部合并，避免互相重复）
    new_deduped = cross_source_dedup(dedup(new_records))

    # === 多轮通知高置信替换（2026-09-03 新增）===
    # 场景：同学院发布的同一会议，先发第一轮通知、后发第二轮补充通知（不同 URL）。
    # 用户约定「只保留最新一轮」。增量模式下 basal 原样锁定、且 _cross_source_dedup
    # 会把更晚的第二轮判为「与旧轮跨源重复」而跳过 → 旧轮残留、新轮被丢，违背约定。
    # 高置信闸门：仅当「新记录标题含明确轮次标记（第X轮/补充·更新通知）」才触发替换，
    # 且要求 同学院 + 同讲座日 + 去轮次后标题高度相似 + 不同 URL + 新记录发布时间更新，
    # 避免误伤同日同单位的两场不同讲座（如 bd/66 vs bd/67）。
    replaced_new_keys = set()
    suppressed_new_keys = set()
    for r in new_deduped:
        if not _has_round_marker(r.get('title')):
            continue
        c = r.get('college', '')
        nl_new = _strip_round_marker(r.get('title'))
        ls = (r.get('lectureStart') or '')[:10]
        new_pub = r.get('publishTime') or ''
        new_url = _norm_url(r.get('sourceUrl'))
        for old in existing:
            if old.get('college', '') != c:
                continue
            if (old.get('lectureStart') or '')[:10] != ls:
                continue
            if _norm_url(old.get('sourceUrl')) == new_url:
                continue  # 同 URL 由 seen 处理
            nl_old = _strip_round_marker(old.get('title'))
            if not (nl_new == nl_old or (nl_old and nl_old in nl_new) or (nl_new and nl_new in nl_old)):
                continue
            old_pub = old.get('publishTime') or ''
            new_key = new_url + ('#' + str(r.get('lectureIndex')) if r.get('lectureIndex') is not None else '')
            if new_pub >= old_pub:
                old_key = _norm_url(old.get('sourceUrl')) + ('#' + str(old.get('lectureIndex')) if old.get('lectureIndex') is not None else '')
                if old_key in base_map:
                    del base_map[old_key]
                    seen.discard(old_key)
                    replaced_new_keys.add(new_key)
                    print(f'[MULTI-ROUND] 多轮通知替换旧轮次: {old_key} -> {new_url}（保留最新一轮）')
            else:
                # 新记录更旧（属于同会议更早期的轮次通知）：抑制追加，避免与较新的旧轮并存，
                # 符合「只保留最新一轮」约定。
                old_key = _norm_url(old.get('sourceUrl')) + ('#' + str(old.get('lectureIndex')) if old.get('lectureIndex') is not None else '')
                suppressed_new_keys.add(new_key)
                print(f'[MULTI-ROUND] 多轮通知新记录更旧，抑制追加: {new_url}（保留 {old_key}）')

    # === 多场拆分页母记录回退保护（方案 A，2026-10-27）===
    # 场景：库里某 URL 已拆分为 (url,1)/(url,2) 子记录；增量轮重抓该页时解析器
    # 若未识别出多场拆分，会产出 (url, None) 母记录——复合键不冲突、直接追加，
    # 造成同一页「2 张子卡 + 1 张母卡」并存（jky/5920 CI 实测：CI 增量把本地
    # 已精确删除的母记录复活）。守卫：基底或本批新记录中同 sourceUrl 已存在
    # 带 int lectureIndex 的子记录时，丢弃该母记录（解析回退产物，保留即脏）。
    # 反方向（库里单条 None + 新批解析出子记录）不触发，保留「补拆漏期」能力。
    base_split_urls = set()
    for _k in base_map:
        _i = _k.rfind('#')
        if _i != -1 and _k[_i + 1:].isdigit():
            base_split_urls.add(_k[:_i])
    new_split_urls = {_norm_url(_r.get('sourceUrl')) for _r in new_deduped
                      if _r.get('lectureIndex') is not None}

    # 基底跨源索引：用于判断 new 是否与已有讲座跨源重复
    existing_index = {}          # 有有效主讲人：(spk, date) -> [rec]
    no_speaker_index = {}        # 无有效主讲人但有单位：(college, date) -> [rec]
                                 #   覆盖大会/多轮通知（speaker 留空）的增量融合
    # 必须从 base_map.values() 而非 existing 构建（2026-10-14 评审 P1-3）：
    # 上文多轮替换已 del base_map[old_key]，但 existing 仍持有旧轮次死记录；
    # 死记录若入索引，新记录会与它 (spk,date)/(college,date) 命中 → merge 进
    # 已不在输出中的幽灵记录 → 新记录无声丢失。索引口径 = 实际在库记录。
    for r in base_map.values():
        spk = _normalize_speaker(r.get('speaker') or '')
        date = (r.get('lectureStart') or '')[:10]
        if not date or date.startswith('0000'):
            continue
        if _is_valid_speaker_name(spk):
            existing_index.setdefault((spk, date), []).append(r)
        elif r.get('college'):
            no_speaker_index.setdefault((r.get('college'), date), []).append(r)

    final_new = []
    skip = 0
    mother_dropped = 0
    for r in new_deduped:
        key = _norm_url(r.get('sourceUrl')) + ('#' + str(r.get('lectureIndex')) if r.get('lectureIndex') is not None else '')
        if key in seen:
            continue
        # 母记录回退守卫：基底/本批已有同 URL 拆分子记录时丢弃母记录（置于
        # replaced/suppressed 判断之前——拆分保护优先于轮次替换语义）
        if r.get('lectureIndex') is None:
            _mu = _norm_url(r.get('sourceUrl'))
            if _mu in base_split_urls or _mu in new_split_urls:
                mother_dropped += 1
                print(f'[MOTHER-GUARD] 丢弃多场拆分页回退母记录: {_mu}（同 URL 已有拆分子记录）')
                continue
        # 多轮通知替换者：跳过跨源去重，直接追加最新一轮（否则会被旧轮判定为跨源重复而跳过）
        if key in replaced_new_keys:
            seen.add(key)
            final_new.append(r)
            continue
        # 多轮通知更旧轮次：抑制追加（保留较新的旧轮，符合「只保留最新一轮」）
        if key in suppressed_new_keys:
            continue
        matched = _cross_source_dup_with_existing(r, existing_index, no_speaker_index)
        if matched is not None:
            # 命中即融合（同单位/跨单位均融合）：merge-into-A 把后发 B 补全进已在库
            # 的 A，B 进 A.sources 保留溯源链接。信息零丢失，无需纠结留新留旧
            # （符合用户约定：多轮大会通知应融合而非丢弃任一方）。
            _merge_record_into(r, matched)
            skip += 1
            continue
        seen.add(key)
        final_new.append(r)
    if replaced_new_keys:
        print(f'[MULTI-ROUND] 共替换 {len(replaced_new_keys)} 条旧轮次（保留最新一轮）')
    if skip:
        print(f'[INCREMENTAL] 跨源重复 {skip} 条（命中即 merge-into-A 融合；基底更新 merged/sources）')
    if mother_dropped:
        print(f'[MOTHER-GUARD] 共丢弃拆分页回退母记录 {mother_dropped} 条')
    # 基底内部存量重复自愈（2026-10-24）：先发后发的同一讲座若两条都已在库，
    # 前两路都检测不到，靠这一步融合（严格判据，只动同人同日同题的不同页面）。
    healed = _heal_base_dups(base_map, existing_index)
    if healed:
        print(f'[HEAL-DUP] 基底内部跨 URL 重复 {healed} 条已融合')
    return no_url_recs + list(base_map.values()) + final_new


# 人工/存量标注的溯源值：这些标注必须在全量重抓后保留。
#   human   = 人工脚本逐页核实后写入的（scripts/fix_real_8am_lectures.py 等）
#   legacy  = 2026-10-03 之前爬虫不产出 timeUnknown，盘上那批几乎都是人工写的，
#             无从逐条考证，保守按人工对待
# 解析器自产的标注（auto）不在此列：全量重抓本就该以最新解析为准，
# 否则旧版解析器打错的标注会被永久锁死（这正是全量模式存在的意义）。
_HUMAN_TIME_SOURCES = ('human', 'legacy')


def restore_human_time_annotations(new_records, existing):
    """全量重抓后，把盘上的人工 timeUnknown 标注合并回新记录（方案 A 第 2 步）。

    背景（2026-10-04）：全量模式从空 dict 重建记录（见 main 里
    `lectures = {}` 仅在增量分支用 existing 打底），`_mark_time_unknown`
    的「不覆盖已有标注」保护的是**本条新记录里已有的键**——重抓时键根本不存在，
    于是人工标注整体丢失。而全量并非罕见路径：`--full` 手动执行，或
    `data/last_scrape.json` 读取失败时 main() 会静默退化为全量。

    优先按 (sourceUrl, lectureIndex) 精确匹配；URL 仅 scheme/默认端口/尾斜杠
    变化时，按同页同 lectureIndex 且旧新均唯一回退。多讲座页仍按 lectureIndex
    区分，单场旧记录不会套到重新拆分后的多场页面。

    :param new_records: 本轮全量产出的记录列表（原地修改并返回）
    :param existing: 写盘前的旧数据（data/lectures.json）
    :return: 合并后的 new_records
    """
    if not existing:
        return new_records

    def page_identity(u):
        if not isinstance(u, str) or not u:
            return None
        try:
            parts = urlparse(u)
            host = (parts.hostname or '').lower()
            if parts.scheme not in ('http', 'https') or not host:
                return None
            port = parts.port
            default_port = 80 if parts.scheme == 'http' else 443
            if port == default_port:
                port = None
        except ValueError:
            return None
        return (host, port, parts.path.rstrip('/'), parts.query)

    index = {}
    page_index = {}
    for r in existing:
        if not isinstance(r, dict):
            continue
        if r.get('timeUnknown') is None:
            continue
        if r.get('timeUnknownSource') not in _HUMAN_TIME_SOURCES:
            continue                      # auto 标注以最新解析为准，不进索引
        u = r.get('sourceUrl')
        if not u:
            continue
        idx = r.get('lectureIndex')
        index[(u, idx)] = r
        page = page_identity(u)
        if page is not None:
            page_index.setdefault((page, idx), []).append(r)

    new_page_counts = {}
    for rec in new_records:
        if not isinstance(rec, dict):
            continue
        page = page_identity(rec.get('sourceUrl'))
        if page is not None:
            key = (page, rec.get('lectureIndex'))
            new_page_counts[key] = new_page_counts.get(key, 0) + 1

    restored = 0
    for rec in new_records:
        if not isinstance(rec, dict):
            continue
        idx = rec.get('lectureIndex')
        old = index.get((rec.get('sourceUrl'), idx))
        if old is None:
            page = page_identity(rec.get('sourceUrl'))
            key = (page, idx) if page is not None else None
            candidates = page_index.get(key, []) if key is not None else []
            if len(candidates) == 1 and new_page_counts.get(key) == 1:
                old = candidates[0]
        if old is None:
            continue
        if rec.get('timeUnknown') == old.get('timeUnknown') \
                and rec.get('timeUnknownSource') == old.get('timeUnknownSource'):
            continue                      # 无分歧，不必动
        rec['timeUnknown'] = old['timeUnknown']
        rec['timeUnknownSource'] = old['timeUnknownSource']
        restored += 1
    if restored:
        print(f'[FULL] 人工 timeUnknown 标注合并回新记录 {restored} 条'
              f'（source ∈ {"/".join(_HUMAN_TIME_SOURCES)}；auto 标注以最新解析为准）')
    return new_records


@_track_source_metrics
def _process_source(src, year, existing_urls, is_incremental, global_exclude=None,
                    cutoff_date_str=None, src_latest_date=None,
                    listdate_skip_enabled=True, force_full=False):
    """处理单个信息源，返回 {url: rec} 字典。

    cutoff_date_str: 增量水位日期（'YYYY-MM-DD'）。列表页条目日期早于它时仅标记为
        历史存量候选，不据此跳过详情页。None/空 → 不启用该标记。
    src_latest_date: 该源已入库的最晚条目日期（'YYYY-MM-DD'），来自
        _build_source_latest_date。用于翻页停止判据：整页条目日期都早于它
        → 该页往后全是存量，停止翻页（仅增量生效，见循环内守卫）。
    listdate_skip_enabled: SCNU_LISTDATE_SKIP 的值（默认 True = 开启日期候选标记）。
        甲方案后日期不决定抓不抓；False 仅关闭标记，便于回退对照。
        ⚠ 由 main() 传入 env 判定结果，不在函数内读 env——便于测试注入。
    force_full: 新源强制全量（2026-10-10 改造 1）。True 表示「本源的库中历史
        不可信或不存在」——新加的源，或改版后换了新地址的源。此时必须**无视
        水位线与台账**，把官网上所有页面重新扫一遍：
          · 水位线判据会挡住改版期间漏抓的历史（日期早于水位线）
          · 台账会把改版期被判 old 的页面锁 180 天
          · PAGESTOP 会因「本源已入库最新日期」而提前停止翻页
        三道闸门若不放开，新源会「加进去了但一条历史都补不回来」——
        这正是使用者实际踩到的场景。此时入库判据仍由 existing_urls /
        跨源去重负责，已在库的 URL 不会重复进库。
    """
    name = src['name']
    campus = src.get('campus', '')
    base = src['base']
    # 域名白名单：限制只允许抓取华师域名（scnu.edu.cn 及其子域），
    # 容错各学院列表页跨子域链接的详情页，避免静默丢数据
    src_list_norm = set()
    for lu in src.get('list_urls', []):
        u = lu['url'] if isinstance(lu, dict) else lu
        src_list_norm.add(str(u).rstrip('/'))
    exclude_urls = {str(u).rstrip('/') for u in src.get('exclude_urls', [])}
    seen = set()
    visited_pages = set()
    local = {}
    # B8（2026-09-30）：列表页取不到内容时的失败记账。见 _process_source 结尾的归类说明。
    # 四态：list_fetch_fail=策略放行后仍取回失败（网络/HTTP，真故障）；
    #   list_policy_skipped=robots 明确禁止（合规跳过，2026-11-06 #12）；
    #   list_empty_ok=取回成功但 0 条链接（栏目真空或改版，属正常）；
    #   list_seen_ok=取回成功且有链接。
    list_fetch_fail = []
    list_policy_skipped = []
    list_empty_ok = []
    list_seen_ok = 0
    paging_fetch_fail = []
    # P0-2（2026-10-10）：详情页取回/解析失败的记账。此前循环内两处 continue
    # 静默跳过、不进 failed_sources → 单场讲座漏抓无任何告警（外部审查发现）。
    # 现与列表页失败同口径上报，由 main() 统一纳入水位闸门（不推进 + gate 告警）；
    # 瞬时故障下轮自动重抓同区间恢复，与 B8 的 fail-closed 哲学一致。
    detail_fails = []
    # 已删除页（HTTP 404/410）：列表页残留死链，源站早已删文。这类是**确定性终态**，
    # 不是取回故障——按失败记会让 failed_sources 常年非空、冻结本源水位，并让 gate
    # 每班报红（2026-11-20 计算机学院 5 条 2023~2024 年老链接实测）。单独计数、
    # 按 rejected 写台账后跳过，不参与失败判定。
    gone_pages = []
    try:
        for lu in src.get('list_urls', []):
            if isinstance(lu, dict):
                list_url = lu['url']
                collect_mode = lu.get('collect_mode', 'auto')
            else:
                list_url = lu
                collect_mode = 'auto'
            cur = list_url
            # 该栏目是否还在翻页。翻页 URL 有两种来源，**可靠性差别极大**：
            #   ① 配置里写死的 list_url（人工维护，404 确实是故障）
            #   ② _next_page_url / _sequential_candidate **推导**出来的下一页
            #       （形如 list/2.html，是「猜」的；源站没有第 2 页时 404 属正常）
            #   ⚠ ① 取不回判本源失败。② 仅 404/410 是确定的「无下一页」；
            #     5xx/429/超时/断连是不确定故障，必须冻结水位下次重试。
            on_entry_page = True
            while cur and cur.rstrip('/') not in visited_pages:
                visited_pages.add(cur.rstrip('/'))
                # 2026-11-06 评审 #12：与详情页 P0-2 同口径，fetch 返回 None 有
                # 三种语义（白名单拒绝 / robots 禁止 / 真失败）。列表页此前不预检，
                # 把 robots 禁止整页记成 list_fetch_fail；而 failed_sources 是
                # **全局**水位闸门，一个 robots 页就能让整轮增量白跑、退回全量重抓。
                # ⚠ 只做合规预检，别顺手改「取回成功但 0 条」的口径（那本来就不算失败）。
                if not _can_fetch(cur, allowed_domains=['scnu.edu.cn']):
                    list_policy_skipped.append(cur)
                    print(f'[LIST-POLICY] {name} | {cur} | robots 明确禁止，'
                          f'按预期过滤（不判本源失败）', file=sys.stderr)
                    break
                _ls = {}
                _bump_source_stat(name, 'list_fetches')
                html = fetch(cur, allowed_domains=['scnu.edu.cn'], status_out=_ls)
                new_count = 0
                # 列表页取不到正文：此前**无守卫静默空转**——collect_links(None) 返回 []、
                # 循环体一次都不进、函数末尾 return local, None（= 成功），
                # 于是本源水位照常推进，而该时段讲座永久漏抓，且 failed_sources
                # 里没有任何痕迹（这正是 B8 的实质：不是 continue，是静默空转）。
                # 现在先记账，失败/真空的归类在函数返回前统一做。
                if not html:
                    if on_entry_page:
                        list_fetch_fail.append(cur)
                        print(f'[LIST-FAIL] {name} | {cur} | 列表页取回失败'
                              f'（本次本源不推进水位）', file=sys.stderr)
                    else:
                        if _ls.get('code') in (404, 410):
                            print(f'[PAGE-END] {name} | {cur} | 推导出的翻页页不存在'
                                  f'(HTTP {_ls.get("code")})，视为「无下一页」', file=sys.stderr)
                        else:
                            paging_fetch_fail.append(cur)
                            print(f'[PAGE-FAIL] {name} | {cur} | 推导翻页页取回失败'
                                  f'（状态={_ls.get("code", "无")}），下次重试，本次不推进水位',
                                  file=sys.stderr)
                    # 与既有逻辑一致：取不到页面就到此为止（_next_page_url(None) 本就返回 None）
                    break
                # 列表页条目日期映射：① 日期候选标记；② PAGESTOP 翻页停止判据。
                use_item_date = bool(cutoff_date_str) or bool(
                    is_incremental and src_latest_date)
                # 开关只控制候选标记；PAGESTOP 仍使用日期映射，不能随之关闭。
                skip_itemdate = (bool(cutoff_date_str) and listdate_skip_enabled
                                  and not force_full)
                item_date_map = (_build_item_date_map(html, cur, base, collect_mode)
                                 if use_item_date else {})
                # 标记判据取「全局水位」与「本源基线」的更早者，避免误标新公告。
                eff_cutoff = ('' if force_full else
                              _effective_listdate_cutoff(cutoff_date_str, src_latest_date))
                listdate_flagged = 0
                page_links = collect_links(html, base, list_url=cur, collect_mode=collect_mode)
                # 本页全部链接的归一 key（供 PAGESTOP 判定「本页是否都已处理」）
                _page_norm_keys = []
                if page_links:
                    list_seen_ok += 1
                else:
                    # 取回成功但 0 条：**不**算失败（见函数返回前的三态归类）。
                    # 实测 2026-09-30：60 个列表页中17 个如此，其中法学院的 77 个 <a>
                    # 全是导航、讲座正文为空——属栏目真空/改版，判失败会永久冻结
                    # 全局水位（failed_sources 是全局闸门），代价远大于收益。
                    list_empty_ok.append(cur)
                for href, txt in page_links:
                    href_norm = href.rstrip('/')
                    if href_norm in seen:
                        continue
                    seen.add(href_norm)
                    _page_norm_keys.append(_canon_url_key(href_norm))
                    new_count += 1
                    if is_incremental and (_canon_url_key(href_norm), None) in existing_urls:
                        continue
                    # 被拒台账：抓过且已判定不入库的 URL 不再重复 fetch/parse（见 _LEDGER 区块）
                    if is_incremental and not force_full and ledger_hit(_canon_url_key(href_norm)):
                        _LEDGER_STATS['skipped'] += 1
                        continue
                    # 甲方案（2026-11-20 修复）：这里**不再跳过**，只记账。
                    # 原判据「条目日期早于水位线 → 连详情页都不抓」建立在
                    # 「列表页日期可信」这一假设上，实测该假设不成立：
                    # 行知书院 372/375 是源站后期补录的旧讲座（ID 372/375 大于
                    # 10 月的 366，创建顺序在之后），日期字段却填成 6 月，一出现
                    # 在列表页就被判为存量，每轮静默跳过且不记台账 → 永久漏抓
                    # （11-17 日志「按条目日期跳过 2 条」正是这两条）。
                    # 省流量的职责由已入库、台账等闸门承担；日期候选不直接跳过，
                    # 后续仍按排除名单、站内校验、robots 等规则处理。
                    # skip_itemdate 保留仅为兼容 SCNU_LISTDATE_SKIP 的回退对照语义。
                    if (skip_itemdate
                            and item_date_map
                            and _should_skip_by_item_date(_canon_url_key(href_norm),
                                                          item_date_map, eff_cutoff)):
                        listdate_flagged += 1
                        with _METRICS_LOCK:
                            _LISTDATE_STATS['flagged'] += 1
                    if href_norm in exclude_urls or (global_exclude and href_norm in global_exclude):
                        print(f'[SKIP] {name} exclude {href}')
                        continue
                    if href_norm in src_list_norm:
                        continue
                    # P0-2 误报修复（2026-10-10，当日 gate 红暴露）：fetch 返回 None
                    # 有三种语义——白名单拒绝 / robots 禁止 / 真失败。前两者是
                    # 预期过滤而非故障，必须预检排除，否则列表页里长期存在的
                    # 站外广告外链（如 999brain.com，每轮都出现）会被记成
                    # 「详情页失败」→ failed_sources 永远非空 → 水位永不推进、
                    # gate 每班必红。fetch 返回 None 从此只代表「策略放行后的失败」。
                    _host = urlparse(href).netloc
                    if not (_host == 'scnu.edu.cn' or _host.endswith('.scnu.edu.cn')):
                        continue
                    if not _can_fetch(href, allowed_domains=['scnu.edu.cn']):
                        continue
                    _fs = {}
                    _bump_source_stat(name, 'detail_fetches')
                    d = fetch(href, allowed_domains=['scnu.edu.cn'], status_out=_fs)
                    if not d:
                        if _fs.get('code') in (404, 410):
                            # 源站已删该页（列表页残留死链）。404/410 是终态，重试
                            # 无意义，也不该算本源失败——详见 gone_pages 注释。
                            gone_pages.append(href)
                            print(f'[GONE] {name} | 页面已删除(HTTP {_fs.get("code")}) {href}')
                            ledger_add(_canon_url_key(href_norm), 'rejected',
                                       (item_date_map or {}).get(_canon_url_key(href_norm), ''),
                                       replace=True)
                            continue
                        detail_fails.append(href)   # P0-2：策略放行后的取回失败才记账
                        # P1-4（2026-10-14）：记入台账（verdict='failed'，TTL 7 天），
                        # 下轮 fetch 前跳过——否则永久损坏页每轮都失败 →
                        # failed_sources 永远非空 → 全局水位永久冻结。
                        ledger_add(_canon_url_key(href_norm), 'failed',
                                   (item_date_map or {}).get(_canon_url_key(href_norm), ''))
                        continue
                    try:
                        recs = parse_detail(d, href, name, campus, year, list_title=txt,
                                            skip_news_filter=src.get('skip_news_filter', False))
                    except Exception as e:
                        print(f'[WARN] parse failed {href}: {e}', file=sys.stderr)
                        detail_fails.append(href)   # P0-2：仅告警不改为记账上报
                        # P1-4（2026-10-14）：同上，parse 异常也记入台账防冻结。
                        ledger_add(_canon_url_key(href_norm), 'failed',
                                   (item_date_map or {}).get(_canon_url_key(href_norm), ''))
                        continue
                    if recs is None:
                        print(f'[SKIP-NEWS] {name} | {txt} | {href}')
                        # 记入台账：下轮不再抓/解析这一页（回顾稿、行政通知、回溯旧讲座等）
                        ledger_add(_canon_url_key(href_norm), 'rejected',
                                   (item_date_map or {}).get(_canon_url_key(href_norm), ''))
                        continue
                    if not isinstance(recs, list):
                        recs = [recs]
                    if recs:
                        _retry_key = _canon_url_key(href_norm)
                        if _retry_key in _LEDGER_RETRY_KEYS:
                            _RETRY_RECOVERED_KEYS.add(_retry_key)
                            _LEDGER_RETRY_KEYS.discard(_retry_key)
                    for r in recs:
                        r['listTitle'] = txt
                        # 多讲座拆分后多条共享同一 sourceUrl，需用 期号 区分 key 防覆盖
                        # 2026-10-02 口径统一：复合键一律用 `is not None` 判lectureIndex。
                        # 此前此处用真值判断，`lectureIndex == 0` 会被当成「无期号」而与
                        # 另一条 lectureIndex 为 None 的记录撞成同一个 key（后者覆盖前者）。
                        # 当前数据是 1-based（无 0），故未造成实际损失，但本文件另外 5 处
                        # 键构造（incremental_merge / dedup / cross_source_dedup / existing_urls）
                        # 都已是 `is not None`，此处不改就是「同一语义两种写法」——
                        # 正是 2026-09-30 评审点名的缺陷模式。
                        _li = r.get('lectureIndex')
                        key = r['sourceUrl'] + (('#' + str(_li)) if _li is not None else '')
                        local[key] = r
                        _bump_source_stat(name, 'parsed_records')
                        tag = f' (第{_li}期)' if _li is not None else ''
                        print(f'[OK] {name} | {r.get("lectureStart")} | {txt}{tag}')
                if listdate_flagged:
                    print(f'[LISTDATE] {name} | {cur} | 按条目日期标记历史存量候选 '
                          f'{listdate_flagged} 条（仅标记，不因日期跳过；仍按其他规则处理）')
                # 翻页停止判据（2026-09-28）：仅增量生效。列表页严格时间倒序时，
                # 若本页**整页**条目日期都早于该源已入库的最晚条目日期，说明本页
                # 及其之后所有页全是早已入库的存量，继续翻纯属每轮重复枚举
                # （经管学院实测 72 页，其中 ~69 页是 2013~2025 的存量）。
                # ⛔ 刻意不用全局水位线（last_scrape）：全局水位会被其它源的更新
                # 拉高，把本源尚未抓到的旧页整片跳过 → 漏抓。用本源自己的最新数据
                # 作基准则天然自限——没新数据时只翻到遇见存量为止。
                # ⛔ 必须「整页」都早于基准才停：只跳过部分老条目会漏掉夹在中间的
                # 新条目。抽不到任何条目日期时不停（宁可多翻不漏抓）。
                # ⛔ 全量模式（--full）不启用：首次建库/重修必须翻到底补全历史。
                # ⚠ 2026-10-14 P1-1：src_latest_date 已在 _build_source_latest_date
                #   钳制在今天——未来讲座不再把基线拉到未来，避免「第 1 页整页
                #   （过去日期）< 未来基线」就停、漏掉第 2 页新内容。
                _stop_paging = False
                if (is_incremental and src_latest_date and item_date_map
                        and not force_full):
                    _page_dates = list(item_date_map.values())
                    if _page_dates and max(_page_dates) < src_latest_date:
                        # 甲方案（2026-11-20）：日期判据只能算「疑似存量」，还要
                        # 确认本页条目确实都处理过（已入库，或台账已判拒/判失败）。
                        # 否则「日期被手填成旧日期」的补录条目会把本页后面尚未
                        # 入库的内容一并截断——这正是 372/375 长期偏居列表页而
                        # 无人察觉的机制。整页都处理过才停，多翻一页的成本很小。
                        # existing_urls 的元素是 (归一URL, lectureIndex)，
                        # 多场讲座拆分后 lectureIndex 为 1/2/3... 而非 None，
                        # 故不能只查 (k, None)——否则这类页面永远判为「有未入库
                        # 条目」，每轮都白翻一页。
                        _known_url_keys = {k for (k, _idx) in existing_urls}
                        # 2026-12-23：本页无候选链接（collect_links 过滤后为空）也算
                        # 「已处理」——这些条目按既有规则本就不会抓详情，不存在
                        # 「未入库条目被截断」的问题。此前要求 _page_norm_keys 非空，
                        # 国际交流合作处整源都是非讲座通知（候选恒 0），即使日期能读也
                        # 永不触发 PAGESTOP、每轮把 38 页翻到底（12-22 告警根源）。
                        _page_all_known = (not _page_norm_keys) or all(
                            (k in _known_url_keys) or ledger_hit(k)
                            for k in _page_norm_keys)
                        if _page_all_known:
                            _stop_paging = True
                            print(f'[PAGESTOP] {name} | {cur} | 整页条目日期'
                                  f'(最晚 {max(_page_dates)}) 均早于本源已入库最新'
                                  f'({src_latest_date})，且整页均已处理，停止翻页')
                nxt = _next_page_url(html, cur) if html else None
                sequential = False
                if not nxt and new_count > 0:
                    cand = _sequential_candidate(cur)
                    if cand:
                        nxt = cand
                        sequential = True
                if (not nxt or nxt.rstrip('/') in visited_pages
                        or nxt.rstrip('/') == cur.rstrip('/')):
                    break
                if _stop_paging:
                    break
                cur = nxt
                on_entry_page = False   # 后续页均为推导出的翻页页（见上方注释）
                if len(visited_pages) > 300:
                    print(f'[WARN] {name} 分页超过 300 页，停止跟随')
                    break
        time.sleep(1)
        # ---- B8 归类：只有「策略放行后列表页仍取不回正文」才判本源失败 ----
        # ⚠ failed_sources 在 main() 里是**全局**水位闸门（任一源失败即整轮不推进
        # last_scrape）。故口径必须分层，否则一个永久死链/改版栏目会把整个增量
        # 管线永久冻结，退回每轮全量重抓（实测 3.9h）。
        #   list_fetch_fail 非空 → 判失败（网络/HTTP 等策略放行后的真故障）
        #   list_policy_skipped 非空 → 只记日志（robots 合规跳过，不是故障）
        #   list_empty_ok 非空  → 只记日志，不判失败（页面取回了，只是没有讲座条目）
        if list_policy_skipped:
            print(f'[LIST-POLICY] {name} | {len(list_policy_skipped)} 个列表页因 robots '
                  f'合规跳过，不进 failed_sources（全局水位照常推进）', file=sys.stderr)
        if list_fetch_fail:
            # 分母只数**配置里的 list_url**（list_fetch_fail 与 list_seen_ok、
            # list_empty_ok 都是入口页；推导页失败不进这些列表——见上方 on_entry_page 注释）。
            # 若把推导页也算进分母，报错会显示「1/2」这类让人误以为「有一页坏了」的假象。
            total_cfg = len(src.get('list_urls', [])) or 1
            if list_empty_ok or list_seen_ok:
                print(f'[LIST-PARTIAL] {name} | {len(list_fetch_fail)} 页取回失败、'
                      f'{list_seen_ok} 页有内容、{len(list_empty_ok)} 页无条目', file=sys.stderr)
            return local, (f'{name}: 列表页取回失败 {len(list_fetch_fail)}/{total_cfg}'
                           f'（首个：{list_fetch_fail[0]}）')
        if paging_fetch_fail:
            print(f'[PAGE-FAIL] {name} | {len(paging_fetch_fail)} 个推导翻页页取回失败'
                  f'（首个：{paging_fetch_fail[0]}）| 本次本源不推进水位', file=sys.stderr)
            return local, (f'{name}: 推导翻页页取回失败 {len(paging_fetch_fail)} 页'
                           f'（首个：{paging_fetch_fail[0]}）')
        if list_empty_ok and not list_seen_ok:
            print(f'[LIST-EMPTY] {name} | {len(list_empty_ok)} 个列表页取回成功但 0 条讲座条目'
                  f'（栏目真空或改版，按成功处理；如长期为 0 请人工确认源是否已迁移）', file=sys.stderr)
    except Exception as e:
        print(f'[ERROR] 信息源「{name}」抓取失败：{e}', file=sys.stderr)
        # 2026-08-05 体检修复（严重-3）：把失败上报给调用方。此前异常仅打印后吞掉，
        # main() 无从知晓哪些源失败，水位照常推进 → 失败时段内发布的讲座永久漏抓。
        # 已抓到的部分结果仍返回（不浪费），但本源水位不得推进。
        return local, f'{name}: {e}'
    # P0-2：详情页失败与列表页失败同口径——返回非空 err → main() 记入
    # failed_sources → 水位不推进，下轮重抓同区间自动补回；gate job 会发告警。
    # P1-4（2026-10-14）：失败 URL 已在循环内记入台账（verdict='failed'，TTL 7 天），
    # 下轮 fetch 前被 ledger_hit 跳过 → detail_fails 为空 → 本源正常推进水位。
    # 因此水位只在**首次失败**时冻结一轮，之后自动放行；7 天后台账过期自动重试
    # （瞬时故障可恢复，永久故障重新登记）。此前不进台账 → 永久损坏页每轮都失败
    # → failed_sources 永远非空 → 全局水位永久冻结、整条增量管线停摆。
    if gone_pages:
        print(f'[GONE] {name} | 本轮 {len(gone_pages)} 页详情页已被源站删除'
              f'（HTTP 404/410），按已判定跳过，不计入本源失败')
    if detail_fails:
        print(f'[DETAIL-FAIL] {name} | {len(detail_fails)} 页详情页取回/解析失败'
              f'（首个：{detail_fails[0]}）| 本次本源不推进水位', file=sys.stderr)
        return local, (f'{name}: 详情页取回/解析失败 {len(detail_fails)} 页'
                       f'（首个：{detail_fails[0]}）')
    return local, None


def main():
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument('--since', help='仅抓取该 ISO 时间之后的新信息（增量模式）')
    parser.add_argument('--full', action='store_true', help='全量抓取，忽略增量')
    parser.add_argument('--source', help='仅抓取指定名称的信息源（用于局部修复/测试）')
    parser.add_argument('--out', help='将本源结果写入指定路径（而非合并进 data/lectures.json），'
                                      '用于「并行多进程分批重抓 + 最后统一合并」的场景，避免空库并发写竞争')
    args = parser.parse_args()

    with _METRICS_LOCK:
        _SOURCE_STATS.clear()
        _LISTDATE_STATS['flagged'] = 0

    # P0-3（2026-10-10，外部审查发现）：增量水位线改取「本轮开始时间 − 5 分钟重叠」。
    # 此前写 last_scrape 用的是抓取**结束**时刻的 now_iso：本轮运行期间、某源列表页
    # 已被抓过之后才发布的讲座，其发布时间 < 旧水位（结束时刻），下轮会被
    # [SKIP-OLD] 丢弃并拉黑 180 天 → 永久丢失窗口 ≈ 本轮运行时长。
    # 改用开始时间后，发布时间晚于本轮开始的条目下轮必然重新过闸，窗口归零；
    # −5min 重叠抵消源站时间戳偏差，多抓部分由 existing_urls + 台账幂等吸收。
    try:
        from zoneinfo import ZoneInfo
        _wm = datetime.datetime.now(ZoneInfo('Asia/Shanghai'))
    except Exception:
        _wm = datetime.datetime.utcnow() + datetime.timedelta(hours=8)
    watermark_iso = (_wm - datetime.timedelta(minutes=5)).isoformat(timespec='seconds')

    cfg_path = os.path.join(ROOT, 'scraper', 'sources.yaml')
    with open(cfg_path, encoding='utf-8') as f:
        cfg = yaml.safe_load(f)
    year = current_year()

    # 决定抓取模式：有 --since 且非 --full → 增量；否则全量
    last_scrape_path = os.path.join(ROOT, 'data', 'last_scrape.json')
    since = args.since
    if not since and not args.full and os.path.exists(last_scrape_path):
        try:
            since = json.load(open(last_scrape_path, encoding='utf-8')).get('last_scrape')
        except Exception as e:
            since = None
            # 2026-10-02（Q1 拍板）：水位读取失败会**静默退化为全量抓取**（实测 3.9h）。
            # server.py:887 有同样的读取，但那里属「构造命令参数」按 _warn 约定保持静默
            # （且 scraper 会再兜底读一次同一文件），**这里才是真正的静默点**——
            # 一旦降级，CI 日志里没有任何痕迹，只表现为「今天跑得特别久」。
            # 故此处必须留痕：属于「静默降级且代价极高」的路径，不是探测类。
            print(f'[WARN] 水位文件 {last_scrape_path} 读取失败，本轮退化为**全量抓取**'
                  f'（耗时可能从数分钟增至数小时）：{type(e).__name__}: {e}',
                  file=sys.stderr)
            print('[WARN] 全量重抓会重新解析所有历史页面：人工标注的 timeUnknown'
                  '（timeUnknownSource ∈ {human, legacy}）将在写盘前按 '
                  '(sourceUrl, lectureIndex) 合并回新记录，'
                  '解析器自产的标注（auto）以最新解析为准。',
                  file=sys.stderr)
    is_incremental = bool(since) and not args.full

    # 列表页条目日期标记用的水位日期（'YYYY-MM-DD'）。仅增量模式有意义：
    # 条目日期早于它 → 标记为历史存量候选，但仍按正常规则决定是否抓取。
    # 源站可能补录旧讲座，不能把日期早于水位直接等同于“无需抓取”。
    cutoff_date_str = None
    if is_incremental and since:
        _c = _parse_iso(since)
        if _c is not None:
            cutoff_date_str = '%04d-%02d-%02d' % (_c.year, _c.month, _c.day)
        if cutoff_date_str and _listdate_skip_enabled():
            print(f'[LISTDATE] 列表页条目日期标记已开启：条目日期 < {cutoff_date_str} 时'
                  '仅标记历史存量候选，不因日期跳过；仍按其他规则处理')
        elif cutoff_date_str:
            print('[LISTDATE] 列表页条目日期标记已关闭（SCNU_LISTDATE_SKIP=0）：'
                  '本轮回退对照，不标记日期候选（抓取与翻页规则不变）')
        elif is_incremental:
            print('[LISTDATE] 列表页条目日期标记未启用（since 无法解析或非增量轮）')

    # 被拒 URL 台账：仅增量轮读取（全量只写不读，保证宁多抓不漏抓）。
    # 作用与水位线互补——水位线管「新的才抓」，台账管「已判过的不再抓」。
    if is_incremental and _ledger_enabled():
        load_ledger()
        print(f'[LEDGER] 被拒 URL 台账已加载 {len(_LEDGER)} 条'
              + (f'（过期作废 {_LEDGER_STATS["expired"]} 条）' if _LEDGER_STATS['expired'] else '')
              + f'，本轮将跳过这些页面的 fetch（TTL {_LEDGER_TTL_DAYS} 天）')

    # 读取现有记录：增量模式作为基底（合并写回）+ 已抓 URL 集合（跳过解析/OCR）
    data_path = os.path.join(ROOT, 'data', 'lectures.json')
    existing = []
    prev_updated_at = ''
    before_snapshot = None
    if os.path.exists(data_path):
        try:
            raw = json.load(open(data_path, encoding='utf-8'))
            # 兼容新版包裹格式 {updatedAt, data} 与旧版纯数组
            if isinstance(raw, dict):
                existing = raw.get('data', []) or []
                prev_updated_at = raw.get('updatedAt') or ''
            else:
                existing = raw
            # 处理前快照：用于判定本次是否真的改变了数据内容（见 _decide_updated_at）
            before_snapshot = json.dumps(existing, ensure_ascii=False, sort_keys=True)
        except Exception as e:
            print(f'[ABORT] 读取 data/lectures.json 失败：{e}。为避免覆盖丢失数据，已中止。', file=sys.stderr)
            raise SystemExit(1)
    # 已抓 URL 集合：(sourceUrl, lectureIndex) 元组。
    # ⚠ 第一项存的是 **归一化键**（_canon_url_key），不是原 URL：同一篇文章的
    #   两种 URL 形态（em 旧 / module 新）须命中同一键，否则增量轮会把已入库的
    #   老文章当新页面重抓重解析（2026-09-28 实测单轮多抓 621 页，白花 LLM 费用）。
    #   原 URL 仍完整保存在 sourceUrl 字段，溯源不受影响。
    # 多讲座记录（isMultiLecture=True 且有 lectureIndex）只加入 (url, li) 而不加 (url, None)；
    # 非多讲座记录加入 (url, None)。增量模式下只检查 (url, None) 是否在集合中，
    # 这样多讲座页面不会被跳过，允许解析器改进后重新检测补拆漏期。
    existing_urls = set()
    for r in existing:
        u = _canon_url_key(r.get('sourceUrl', ''))
        if not u:
            continue
        if r.get('isMultiLecture') and r.get('lectureIndex') is not None:
            existing_urls.add((u, r.get('lectureIndex')))
        else:
            existing_urls.add((u, None))
        # 跨源合并后被并入 sources 的 URL 同样算「已抓」：否则增量抓取会把已合并的
        # 来源页面重新抓成一条新记录，使合并白做（旧讲座目前只靠时间门侥幸挡住，
        # 未来讲座就会重复复活）。
        for s in (r.get('sources') or []):
            su = _canon_url_key(s.get('sourceUrl', ''))
            if su:
                existing_urls.add((su, None))

    # 翻页停止判据的数据源：{源名: 该源已入库的最晚条目日期}。见 _build_source_latest_date。
    src_latest_date = _build_source_latest_date(existing)
    if src_latest_date:
        print('[PAGESTOP] 各源已入库最晚条目日期（翻页停止基线）: %s'
              % ', '.join('%s=%s' % (k, v) for k, v in sorted(src_latest_date.items())))

    lectures = {}
    if is_incremental:
        # 增量：以已有记录为基底，只补充新 URL（不重新解析旧条目）
        for r in existing:
            u = r.get('sourceUrl')
            if u:
                # 多讲座拆分：同 sourceUrl 多条用 (url, lectureIndex) 区分，
                # 避免两条互相覆盖只剩 1 条（与 _process_source 的 key 保持一致）
                li = r.get('lectureIndex')
                key = u + (('#' + str(li)) if li is not None else '')
                lectures[key] = r

    sources = cfg['sources']
    if args.source:
        sources = [s for s in sources if s.get('name') == args.source]
        if not sources:
            print(f'[ERROR] 未找到信息源「{args.source}」', file=sys.stderr)
            raise SystemExit(1)

    # ---- 2026-10-10 改造 1：新源强制全量 -------------------------------------
    # 场景：某学院官网改版/迁移 → 加了新地址进来。此时该源在库里**一条历史都
    # 没有**（或极少量），而官网上挂着的是过去一两年的讲座——它们的日期早于
    # 全局水位线。若沿用普通增量逻辑：
    #   · 水位线判据在 fetch 之前就把它们跳过（连请求都不发）
    #   · 台账把改版期被判 old 的页面锁 180 天
    #   · PAGESTOP 翻两页就停
    # 三者叠加的结果就是「源加进去了，但一条历史数据都补不回来」。
    #
    # ⚠ 2026-10-10 生产修复（CI 实测 426 项/10+ 分钟，20 源反复全量扫描）：
    #   首版判据只看「库里是否零记录」，无法区分：
    #     ① 刚加入 sources.yaml、需要一次性补历史的新源（设计意图）
    #     ② 一直存在但从未产出有效记录的源（页面全是新闻/回顾稿）
    #   对②每轮都触发 force_full = 反复全量扫描 + 大量 SKIP-NEWS/SKIP-RETRO
    #   = 爬取项暴增 + 耗时暴增。修复：用 source_bootstrap.json 追踪「已做
    #   过全量扫描的源」，只在首次检测到时触发，之后即使仍零记录也不再重复。
    bootstrap_path = os.path.join(ROOT, 'data', 'source_bootstrap.json')
    bootstrapped = {}
    if os.path.exists(bootstrap_path):
        try:
            bootstrapped = json.load(open(bootstrap_path, encoding='utf-8'))
            if not isinstance(bootstrapped, dict):
                bootstrapped = {}
        except Exception:
            bootstrapped = {}
    # 判据：该源的 college 名在 existing 中一条记录都没有（src_latest_date 为空）
    #       **且尚未做过 bootstrap 全量扫描**。
    new_source_names = set()
    if is_incremental and existing:
        for s in sources:
            nm = s.get('name', '')
            if nm and not src_latest_date.get(nm) and nm not in bootstrapped:
                # 双重确认：按 college 名精确查一次，避免 src_latest_date 因
                # 「有记录但缺日期字段」而误判（那种情况应交给常规增量处理）。
                if not any((r.get('college') or '') == nm for r in existing):
                    new_source_names.add(nm)
    if new_source_names:
        print('[NEW-SOURCE] 以下信息源库中无任何历史记录且未初始化过，本轮强制全量扫描'
              '（已放开水位线 / 被拒台账 / 翻页停止）：%s'
              % '、'.join(sorted(new_source_names)))

    # 全局排除名单：被人工确认删除的非讲座/新闻类 URL，cron 增量与全量均跳过，避免污染。
    # 由数据清洗时把「本地已删、cron 曾误加回」的 URL 写入 data/excluded_urls.json 生成。
    # 读取逻辑已统一至 scripts/excluded_urls.py（scraper / generate / server 三点共用）。
    global_excluded = load_excluded()
    if global_excluded:
        print(f'[INFO] 已加载全局排除名单 {len(global_excluded)} 条')

    # 并发抓取各信息源：源与源之间独立，大幅缩短 GitHub Actions 全量/增量耗时
    # 全量模式降并发到 3：配合 parsers 内 LLM 全局限速锁（文本 3s/次、视觉 6s/次），
    # 避免高并发瞬间冲爆 Agnes 免费层 RPM；增量量小保持 5。
    if args.source:
        max_workers = 1
    elif is_incremental:
        max_workers = 5
    else:
        max_workers = 3
    all_fetched = []  # 收集所有源抓回的记录（增量模式用于追加，不覆盖基底）
    failed_sources = []  # 体检修复（严重-3）：本次抓取失败的源，水位不得推进
    _RETRY_RECOVERED_KEYS.clear()
    _source_phase_started = time.perf_counter()
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        # ⚠ 第 8 个实参必须是**本源自己**的最晚条目日期（字符串），不是整张
        # {源名: 日期} 字典。传错类型会让 _process_source 里的
        # `max(_page_dates) < src_latest_date` 抛「str < dict」TypeError，
        # 被外层 except 吞成「本源抓取失败」→ 48 个源全废且水位不推进（2026-09-28 实测）。
        # listdate_skip：开关只在 main() 读一次 env 后下传（不在 _process_source 内读），
        # 免得每个源各判一次、且测试无法注入。取值语义见 env_flags。
        listdate_skip_on = _listdate_skip_enabled()
        future_to_src = {executor.submit(_process_source, src, year, existing_urls, is_incremental, global_excluded, cutoff_date_str, src_latest_date.get(src.get('name', ''), ''), listdate_skip_on, src.get('name', '') in new_source_names): src for src in sources}
        for future in as_completed(future_to_src):
            src_name = future_to_src[future].get('name')
            try:
                local, err = future.result()
                if err:
                    failed_sources.append(err)
                # (2026-10-10 生产修复：移除 SRC-SILENT 检测——首版判据
                # 「本轮零产出 + 库中≥20 条」在正常增量下误报率极高：源站
                # 一周没发新讲座完全正常，却被标为「疑似改版」刷屏（实测
                # 16/33 个正常源被误报）。真正的改版信号应是「列表页取回
                # 成功但零条目」，需要 _process_source 返回额外元数据才能
                # 精确检测，留作后续改造；当前宁可不报也不误报。)
                for url, rec in local.items():
                    lectures[url] = rec
                    all_fetched.append(rec)
            except Exception as e:
                failed_sources.append(f'{src_name}: {e}')
                print(f'[ERROR] 合并信息源「{src_name}」结果失败：{e}', file=sys.stderr)

    _print_source_stats(sources, time.perf_counter() - _source_phase_started)

    # 同源去重：同一学院标题相似的只保留一条
    raw = list(lectures.values())
    # 局部修复模式（--full --source，且无 --out）：保留其他学院已有记录，仅替换指定学院的记录。
    # 2026-09-27 二轮审计 P0-2：增量模式 1268 行 prefill 已把全部 existing 预填进
    # lectures，此处再叠加 other_existing 会双份（后续靠 dedup 自愈，但整库
    # cross_source_dedup/_multi_round_replace 会违反「增量不对全量重跑」承诺）——
    # 故本块仅在 --full --source（非增量）时生效；增量 + --source 走下方
    # incremental_merge 分支（语义=只对该源检查新页）。
    if (args.source and not args.out and not is_incremental):
        other_existing = [r for r in existing if r.get('college') != args.source]
        raw = other_existing + raw
    # 2026-10-10 改造 4：按源安全保护（全库 --full 同样适用）。
    #
    # 背景（P0-1）：`--source` 模式早有「新产出 0 条 / 缩水 >50% → 保留旧数据」
    # 的保护，但**全库 --full 模式完全没有**。而 --full 是从空 dict 重建
    # （lectures 仅在增量时预填 existing），于是「某学院官网改版 → 抓回 0 条」
    # 会被当成成功，把该学院全部历史从 lectures.json 里抹掉，且水位照常推进，
    # 增量再也补不回来。实测后果：经管学院 837 条可被清成 0 条而总数仍 >3000。
    #
    # 为什么放在这里（dedup 之前）：out = dedup(raw) 才是唯一做同源 URL 去重的
    # 环节。若把旧数据在 dedup **之后**拼回（raw += old），旧记录会绕过去重
    # 直通落库——新旧 URL 指向同一场讲座时产出重复记录。这正是评审指出、
    # 并经确认的伪代码陷阱：合并必须发生在去重链之前，让统一的 dedup 兜住。
    if not args.out and not is_incremental:
        raw = _protect_sources_from_shrink(raw, existing, abort_single=args.source)
        if raw is None:          # --source 目标源产出 0 条 → 中止整轮（保持既有语义）
            raise SystemExit(1)
        # 总量兜底：existing 加载失败时 json.load 异常会被吞掉 → existing=[]，
        # 用（近乎）空的产出覆盖全库。--source 模式早有此闸门，全库模式同样需要。
        if existing and len(raw) < len(existing) * 0.5:
            print(f'[ABORT] 全库产出 {len(raw)} 条 < 现有 {len(existing)} 条的 50%，'
                  f'疑似现有数据未正确加载或大面积抓取失败，拒绝覆盖 data/lectures.json。',
                  file=sys.stderr)
            raise SystemExit(1)
    # 2026-09-27 二轮审计 P0-2：增量（含 --source 局部增量）一律走
    # incremental_merge——prefill 已含全部 existing，--source 只是缩小抓取范围；
    # 走全量分支会对整库跑 cross_source_dedup/_multi_round_replace，违反承诺。
    if is_incremental:
        # 增量时间门（2026-08-01 全局修复）：
        # 此前 `since` 只用于设置 is_incremental 布尔，从未过滤讲座，导致增量退化成
        # 「URL 不在 existing 就抓」的全量追加——列表页新翻到的任何历史 URL（含 2014/
        # 2021 等远古旧讲座）都被当新事件灌入主数据，CI 每跑一次数据就变。
        # 修复：增量新增的讲座，其有效时间必须 ≥ since，否则丢弃（不计入增量），
        # 既保留「近期/未来讲座补入」能力，又杜绝历史旧讲座冒充当新事件。
        # 全量模式（--full）不走此分支，仍抓全历史建库。
        cutoff = _parse_iso(since) if since else None
        if cutoff is not None:
            # 统一时区：last_scrape 可能带时区(如 +08:00)，讲座时间均为 naive 本地时间，
            # 比较前均去时区，避免 offset-naive/offset-aware 比较抛 TypeError 致 CI 崩溃。
            cutoff = cutoff.replace(tzinfo=None)
            # 水位线 = since（最近一次增量抓取时间）。OR 规则：一条新抓到的讲座
            # 算「近期/未来」⇔ 发布时间 ≥ 水位线 或 事件时间(lectureStart) ≥ 水位线；
            # 两者都早于水位线才丢弃，杜绝历史旧讲座冒充当新事件。无宽限：
            #   - 发布早于水位线的远古/过期旧讲座 → 在 publishTime 这一维被排除；
            #   - 事件在未来(≥水位线)的真实 upcoming 讲座 → 永不被漏掉；
            #   - 已进主数据的 URL 由 incremental_merge 的 key 锁定，不会重复加入。
            #
            # 2026-10-22 修复：水位线改为**按源**算（_effective_gate_cutoff），
            # 与列表页侧同源，不再是单一的全局 since。原因见该函数 docstring：
            # 源中断恢复后，中断期讲座两维都早于全局水位 → 全丢 + 台账锁 180 天。
            # 按源水位 = min(全局水位, 本源基线)，并带 GATE_FLOOR_DAYS 绝对下限
            # （防止基线停在远古的源一次性灌入十年存量）。逐条只查一次预建字典。
            _gate_srcbase = env_flag('SCNU_GATE_SRCBASE', default='1')
            _gate_eff_by_col = {}
            if _gate_srcbase:
                for _n, _d in (src_latest_date or {}).items():
                    _gate_eff_by_col[_n] = _effective_gate_cutoff(cutoff, _d)
                if _gate_eff_by_col:
                    _moved = sum(1 for v in _gate_eff_by_col.values() if v < cutoff)
                    if _moved:
                        print(f'[GATE] 入库时间门按源放宽 {_moved} 个源'
                              f'（水位早于全局 since={cutoff.date()}，下限 {GATE_FLOOR_DAYS} 天）')
            kept, dropped = [], 0
            dropped_keys, kept_keys = set(), set()
            _retry_recovered = ({_canon_url_key(r.get('sourceUrl')) for r in all_fetched}
                                & _RETRY_RECOVERED_KEYS)
            if _retry_recovered:
                print(f'[RETRY-RECOVERED] {len(_retry_recovered)} 个失败条目重试成功，'
                      f'本轮豁免增量时间门（不再改写为 180 天 old 台账）')
            for r in all_fetched:
                # 2026-10-10 补漏：新源豁免时间门。
                # 改造 1 只放开了**列表页侧**三道闸门（水位线条目跳过 / 被拒台账 /
                # PAGESTOP），但入库前还有最后一道「增量时间门」按 since 逐条过滤。
                # 若不一并豁免，新源抓回的历史讲座在这里会被 [SKIP-OLD] 丢弃并
                # 记入台账锁 180 天 —— 实测确认：3 条新源记录只保留 1 条，
                # 「加了新源却补不回历史」的原症状依旧存在，force_full 等于白做。
                # 判据用 college 名：_process_source 里 src['name'] 原样写进
                # rec['college']，与 main() 识别新源时用的键完全一致。
                if r.get('college') in new_source_names:
                    kept.append(r)
                    kept_keys.add(_canon_url_key(r.get('sourceUrl')))
                    continue
                if _canon_url_key(r.get('sourceUrl')) in _retry_recovered:
                    kept.append(r)
                    kept_keys.add(_canon_url_key(r.get('sourceUrl')))
                    continue
                pub = _parse_iso(r.get('publishTime'))
                lec = _parse_iso(r.get('lectureStart'))
                if pub is not None and pub.tzinfo is not None:
                    pub = pub.replace(tzinfo=None)
                if lec is not None and lec.tzinfo is not None:
                    lec = lec.replace(tzinfo=None)
                # 本源水位（无该源基线 / 开关关闭 → 退化为全局 cutoff，与改前一致）
                _eff = _gate_eff_by_col.get(r.get('college') or '', cutoff)
                is_recent = (pub is not None and pub >= _eff) or (lec is not None and lec >= _eff)
                if not is_recent:
                    dropped += 1
                    dropped_keys.add(_canon_url_key(r.get('sourceUrl')))
                    print(f'[SKIP-OLD] 增量跳过历史旧讲座(早于时间门) {r.get("sourceUrl")} | '
                          f'lectureStart={r.get("lectureStart")} | publishTime={r.get("publishTime")}'
                          f' | gate={_eff.date()}')
                    continue
                kept.append(r)
                kept_keys.add(_canon_url_key(r.get('sourceUrl')))
            all_fetched = kept
            # 整页被判历史旧讲座的 URL 记入台账（下轮不再抓）；
            # 同一 URL 仍保留有场次的多讲座页不记（下轮该页可能带出新预告）
            for _k in dropped_keys - kept_keys:
                ledger_add(_k, 'old')
            if dropped:
                print(f'[INCREMENTAL] 时间门过滤 {dropped} 条历史旧讲座（不计入增量，避免旧数据当新事件）')
            if new_source_names:
                # 让维护者确认「新源确实补回了历史」——改造 1 的效果需要看得见，
                # 否则又会回到「加了源但不知道有没有补回来，只能靠猜」的状态。
                _ns_n = sum(1 for r in all_fetched
                            if r.get('college') in new_source_names)
                print(f'[NEW-SOURCE] 已补回 {_ns_n} 条历史记录（豁免增量时间门）：'
                      + '、'.join(sorted(new_source_names)))
        # 增量模式：基底(existing)原样锁定，仅对新增记录做同源去重后追加，
        # 不再对全量重跑 cross_source_dedup（避免每日增量退化/重组已有精修数据）。
        out = incremental_merge(existing, all_fetched)
        # 残记录重解析（2026-11-20）：源站后补海报的 URL 已被 existing_urls 跳过，
        # 增量管线自身补不回来。收尾独立重解析残缺记录，只补缺失字段。
        # 必须在 incremental_merge 之后（基底已定型）、sort/写盘之前（改动能被快照捕获）。
        reparse_incomplete_records(out)
    else:
        # 人工标注必须先恢复，后续同源/跨源去重才看得到并参与时间取舍。
        out = restore_human_time_annotations(raw, existing)
        out = dedup(out)
        # 多轮通知识别：同学院+同讲座日+去轮次标题 的多条记录只保留 publishTime 最晚的
        # 一条（最新一轮），避免「第一轮/第二轮」并存。须在 cross_source_dedup 之前，
        # 否则两轮同主讲会被合并/保留旧轮。
        out = _multi_round_replace(out)
        # 跨源去重：不同学院发布的同一讲座合并为一条（同主讲+同日期+topic相似）。
        # --out 模式由各源独立写出、最后由驱动脚本统一合并，故此处跳过跨源去重避免重复。
        if not args.out:
            preferred_primary_keys = {
                (_norm_url(r.get('sourceUrl')), r.get('lectureIndex'))
                for r in existing
                if r.get('merged') and r.get('sourceUrl')
            }
            out = cross_source_dedup(
                out, preferred_primary_keys=preferred_primary_keys)
    out.sort(key=lambda x: x.get('lectureStart') or '', reverse=True)
    # 用北京时间（Asia/Shanghai）记录更新时间，避免 GitHub Runner 默认 UTC 导致日期差一天
    try:
        from zoneinfo import ZoneInfo
        now_iso = datetime.datetime.now(ZoneInfo('Asia/Shanghai')).isoformat(timespec='seconds')
    except Exception:
        # 回退：UTC+8 小时
        now_iso = (datetime.datetime.utcnow() + datetime.timedelta(hours=8)).isoformat(timespec='seconds')
    # 写入带更新时间戳的包裹格式：{updatedAt, data}；前端与后端均兼容旧版纯数组。
    if args.out:
        # 并行分批重抓：本源结果独立落盘，最后由驱动脚本汇总合并。
        # 走原子写（与下方 lectures.json 主路径同一机制，2026-10-14 P1-2）：
        # 进程被 kill/崩溃时不留下截断的半份 JSON——驱动脚本合并时不会把
        # 半份文件当有效输入。
        _atomic_write_json(args.out, {'updatedAt': now_iso, 'data': out})
        print(f'[DONE] source={args.source} -> {args.out} ({len(out)} records)')
        # 局部重抓也贡献台账。注意（2026-10-14 P1-4）：save_ledger 的 merge 是
        # 「读时快照 + last-writer-wins 合并」，不是并发安全——两个进程真正并发
        # 写时后写者仍会丢条目。当前 --out 仅测试/手动单进程使用（串行），无此
        # 问题；若将来并发分批重抓，需调用侧保证串行或加文件锁。
        report_ledger()
        return
    data_dir = os.path.join(ROOT, 'data')
    os.makedirs(data_dir, exist_ok=True)
    # 拆分更新时间：内容没变则沿用旧 updatedAt，使数据文件逐字节不变（见 _decide_updated_at）
    data_updated_at = _decide_updated_at(prev_updated_at, before_snapshot, out, now_iso, is_incremental)
    if data_updated_at == prev_updated_at:
        print(f'[INCREMENTAL] 本次未改变任何记录，updatedAt 沿用 {prev_updated_at}（数据文件内容不变）')
    _atomic_write_json(os.path.join(data_dir, 'lectures.json'),
                       {'updatedAt': data_updated_at, 'data': out})
    # 新源 bootstrap 标记（2026-10-10 修复）：全量扫描完成且已落库，标记为已初始化，
    # 后续增量不再重复触发 force_full（防止「一直零记录的源每轮被反复全量扫描」）。
    # 必须在 lectures.json 落库之后写——若中途 abort（如 --source 归零中止、
    # 总量缩水保护），不应标记，下轮还会正常触发一次全量扫描。
    if new_source_names:
        try:
            bs = {}
            if os.path.exists(bootstrap_path):
                bs = json.load(open(bootstrap_path, encoding='utf-8'))
                if not isinstance(bs, dict):
                    bs = {}
            for nm in new_source_names:
                bs[nm] = now_iso
            _atomic_write_json(bootstrap_path, bs)
            print(f'[NEW-SOURCE] 已标记 {len(new_source_names)} 个源为已初始化'
                  f'（source_bootstrap.json），后续增量不再重复全量扫描')
        except Exception as e:
            print(f'[WARN] 写入 source_bootstrap.json 失败（不影响本轮数据）：{e!r}',
                  file=sys.stderr)
    # 局部修复模式不更新 last_scrape.json，避免影响下一次全量/定时增量调度
    if not args.source:
        if failed_sources:
            # 体检修复（严重-3）：存在失败源时绝不推进水位。否则水位越过失败时段，
            # 这些源在该时段内发布的讲座在后续增量中永远补不回（「增量陷阱」）。
            # 保留旧水位并记录失败源：下一次运行以同一区间重抓自动补回。
            # 首次运行即失败（无旧水位）时不写 last_scrape 字段 → 下次自动全量重建。
            payload = {'mode': 'incremental' if is_incremental else 'full',
                       'attempted_at': now_iso,
                       'failed_sources': failed_sources}
            if since:
                payload['last_scrape'] = since
            _atomic_write_json(last_scrape_path, payload)
            print(f'[WARN] 本次 {len(failed_sources)} 个信息源失败，水位未推进（下次自动重试）：'
                  + '；'.join(failed_sources), file=sys.stderr)
        else:
            # 水位写本轮开始时间（watermark_iso，P0-3），不用结束时刻的 now_iso——
            # now_iso 仍用于 updatedAt（数据内容在结束时定型，语义正确）与 attempted_at。
            payload = {'last_scrape': watermark_iso,
                       'mode': 'incremental' if is_incremental else 'full'}
            _atomic_write_json(last_scrape_path, payload)
    print(f'[DONE] total {len(out)} lectures -> data/lectures.json  '
          f'(mode={"incremental" if is_incremental else "full"}, source={args.source or "all"}, since={since})')
    if _LISTDATE_STATS['flagged']:
        print(f'[LISTDATE] 本轮 {_LISTDATE_STATS["flagged"]} 个列表页链接的条目日期'
              '早于水位线，仅作标记，不因日期跳过；仍按排除名单、站内校验、robots 等规则处理')
    # 附件通道告警台账（2026-11-07）：本轮 [PDF-INLINE]/[ATTACH] 失败写进
    # data/attachment_health.json，供 scripts/audit_fields.py 的每日体检报告展示。
    # 新站点「附件拿不到」因此当天可见，而不是只留在 CI 日志里等人翻。
    # 只记失败、不记成功；写失败不影响本轮数据（与 source_bootstrap 同纪律）。
    try:
        _attach_events = get_attachment_events()
        _atomic_write_json(
            os.path.join(ROOT, 'data', 'attachment_health.json'),
            {'updatedAt': now_iso, 'events': _attach_events})
        clear_attachment_events()
        if _attach_events:
            print(f'[ATTACH] 本轮 {len(_attach_events)} 条附件告警已写入台账'
                  f'（每日体检报告可见）', file=sys.stderr)
    except Exception as e:
        print(f'[WARN] 写入 attachment_health.json 失败（不影响本轮数据）：{e!r}',
              file=sys.stderr)
    report_ledger()


if __name__ == '__main__':
    main()
