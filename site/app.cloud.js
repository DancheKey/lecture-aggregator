// 云端共享计数层（2026-10-17 上线）：讲座 URL 维度的 访问/点赞/想听 全局累计。
// 目标：Supabase REST API，裸 fetch 零 SDK 依赖（保持本站零 CDN 架构）。
//
// 配置来源：site/supabase-config.json（随站发布，2026-10-18 起入库），形如
//   { "url": "https://<项目ref>.supabase.co", "anonKey": "eyJ..." }
// anon key 为公开设计（见下安全模型）。缺失 / 空值 / 读取失败 / 本机开发环境
// （见 isLocalDev）= 云端禁用，调用方照旧走 /api 与本机降级链，行为与本层上线前完全一致。
//
// 安全模型：anon key 公开是 Supabase 的设计定位（同 reCAPTCHA site key），
// 真正的闸门在数据库侧——RLS + RPC 增量函数内钳值域（见迁移 SQL 注释），
// 前端只能 +/-1、写不了任意值；显示封顶在 app.social.js 的 capDisplay。
//
// 本机统计缓存键的单一事实源（2026-12-05）：首页、统计页、趋势页都加载本文件。
// 此前 app.core.js 与 stats.js 各手抄一份，改一处忘另一处会让本机统计缓存静默分叉。
const STAT_KEY = 'lecture_stats_v1';
const LectureCloud = (function () {
    const REQUEST_TIMEOUT_MS = 8000;
    let configPromise = null;

    function fetchJson(url, options, failurePrefix) {
        const controller = typeof AbortController === 'function' ? new AbortController() : null;
        const request = () => {
            const opts = controller
                ? Object.assign({}, options, { signal: controller.signal })
                : options;
            return fetch(url, opts)
                .then(r => {
                    if (!r.ok) throw new Error(failurePrefix + '-' + r.status);
                    return r.json();
                });
        };
        if (typeof setTimeout !== 'function' || typeof clearTimeout !== 'function') {
            return Promise.resolve().then(request);
        }
        let timer;
        const timeout = new Promise((_, reject) => {
            timer = setTimeout(() => {
                if (controller) controller.abort();
                reject(new Error('cloud-timeout'));
            }, REQUEST_TIMEOUT_MS);
        });
        return Promise.race([Promise.resolve().then(request), timeout])
            .finally(() => clearTimeout(timer));
    }

    // 本地开发环境短路（2026-10-18）：本机（localhost / 127.0.0.1 / [::1] / ::1 / file:）
    // 默认不打云端，防止本地反复刷新把公网真实计数刷虚高。短路时 loadConfig 直接
    // resolve(null)，与「配置缺失 / 读取失败」完全同路——调用方照旧走 /api 与本机
    // 降级链，行为与云端层上线前一致（见文件头注释）。
    // 2026-11-05（评审 #9）：IPv6 回环补齐。列表页 app.js / server.py 早已认得
    // [::1]，这里漏判 → 用 http://[::1]:8000 预览时列表走本地、计数却打真实
    // Supabase，每刷新一次公网 PV 多 1。浏览器返回的 hostname 带方括号，两种写法都收。
    // 逃生门：localStorage.forceCloud === '1' 时强制走云端（验证真实写入效果用）。
    // 判据只认 hostname / 协议；公网域名（*.github.io 等）永不经此分支。
    function isLocalDev() {
        var local = typeof location !== 'undefined' &&
            (location.protocol === 'file:' ||
             /^(localhost|127\.0\.0\.1|::1|\[::1\])$/.test(location.hostname || ''));
        if (!local) return false;
        try { return localStorage.getItem('forceCloud') !== '1'; }
        catch (e) { return true; }   // 隐私模式等 localStorage 异常：保守短路，宁可少写也不污染云端
    }

    function loadConfig() {
        if (!configPromise) {
            configPromise = isLocalDev()
                ? Promise.resolve(null)   // 本地开发：一个云端请求都不发
                : fetchJson('supabase-config.json', { cache: 'no-store' }, 'config')
                    .then(j => (j && j.url && j.anonKey)
                        ? { url: String(j.url).replace(/\/+$/, ''), anonKey: String(j.anonKey) }
                        : null)
                    .catch(() => null);   // 404 / 解析失败 / 空值 = 静默禁用
        }
        return configPromise;
    }

    function headers(cfg) {
        return {
            'Content-Type': 'application/json',
            'apikey': cfg.anonKey,
            'Authorization': 'Bearer ' + cfg.anonKey,
        };
    }

    return {
        // 拿配置（Promise<config|null>；null=云端禁用）。内部缓存，重复调用不发请求。
        config: loadConfig,
        // 批量读全表 → { url: { visits, likes, wants, cal_downloads } }；任一环节失败返回 null。
        // 分页循环（2026-10-18）：Supabase 服务端有 Max Rows 全局上限（默认 1000），
        // 单次 limit 写多大都被静默截到该值——云端守卫上线前曾被灌出垃圾行，
        // 且讲座计数行随访问持续增长，迟早触顶（触顶后部分讲座计数静默归零）。
        // 改为每批 PAGE=1000（≤默认 Max Rows，任何配置下都不截断）+ offset 递增
        // 翻到尾批不满即收工，从此不依赖 Dashboard 的 Max Rows 设置。
        // order=url：url 是主键唯一，offset 翻页稳定（无重复无遗漏）。
        // MAX_PAGES：服务端异常时永远返满页的死循环硬顶（5 万行，远超真实量级）。
        // 任一批失败 → 整次返回 null，调用方照旧走 /api → 本机降级链；
        // 不做部分采用——半套计数比没有计数更坏（数字会对不上）。
        fetchAll() {
            return loadConfig().then(cfg => {
                if (!cfg) return null;
                const PAGE = 1000;
                const MAX_PAGES = 50;
                const out = {};
                const base = cfg.url + '/rest/v1/lecture_stats'
                    + '?select=url,visits,likes,wants,cal_downloads&order=url&limit=' + PAGE + '&offset=';
                const onePage = (offset) =>
                    fetchJson(base + offset, { cache: 'no-store', headers: headers(cfg) }, 'stats')
                        .then(rows => {
                            const list = rows || [];
                            for (const row of list) {
                                // `__` 前缀是保留键（__site__=全站 PV、历史探测行），
                                // 不是讲座 URL，过滤掉防止混入统计与讲座 map。
                                if (row && row.url && !/^__/.test(row.url)) {
                                    out[row.url] = {
                                        visits: +row.visits || 0,
                                        likes: +row.likes || 0,
                                        wants: +row.wants || 0,
                                        cal_downloads: +row.cal_downloads || 0,
                                    };
                                }
                            }
                            return list.length;
                        });
                // 满页（=PAGE）才可能有下一页；尾批不满即收工。
                const loop = (offset, pages) =>
                    onePage(offset).then(n => (n >= PAGE && pages < MAX_PAGES)
                        ? loop(offset + PAGE, pages + 1)
                        : out);
                return loop(0, 1).catch(() => null);
            });
        },
        // 增量调用：kind ∈ like|want|visit|cal，delta=+1/-1（cal 为单向，负值被数据库钳成 0）。
        // 成功返回数据库权威行 { visits, likes, wants, cal_downloads }；失败/禁用返回 null。
        bump(kind, url, delta) {
            return loadConfig().then(cfg => {
                if (!cfg) return null;
                return fetchJson(cfg.url + '/rest/v1/rpc/increment_' + kind, {
                    method: 'POST', cache: 'no-store', headers: headers(cfg),
                    body: JSON.stringify({ p_url: url, p_delta: delta }),
                }, 'rpc')
                    .then(j => (j && typeof j === 'object') ? j : null)
                    .catch(() => null);
            });
        },
        // 2026-11-05：原 fetchSitePv()（趋势页 KPI 单独只读云端）已删除。
        // 页脚与 KPI 现共用 footer-counter.js 的 window.LectureSitePv.get()，
        // 旧的两条独立链路会因请求时点不同而在同屏显示两个数字（评审 #1）。
    };
})();
