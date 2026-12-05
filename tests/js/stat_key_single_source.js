// STAT_KEY 单一事实源门禁（2026-12-05）
//
// 背景：app.core.js 与 stats.js 曾各手抄一份 `const STAT_KEY = 'lecture_stats_v1'`。
// stats.html 不加载 app.core.js，因此两处必须同步；改一处忘另一处会让统计页与首页
// 读写不同的 localStorage 键 —— 无报错、数据静默分叉（stats.js:317/330 是活依赖）。
//
// 修法：定义收敛到 app.cloud.js（首页/统计页/趋势页唯一共同加载的 JS）。
// 本门禁锁三件事：定义唯一、两页都加载宿主、两页实际读写同一键。
//
// 运行：node tests/js/stat_key_single_source.js

const fs = require('fs');
const vm = require('vm');
const path = require('path');

const SITE = path.join(__dirname, '..', '..', 'site');
const INDEX = fs.readFileSync(path.join(SITE, 'index.html'), 'utf-8');
const STATS_HTML = fs.readFileSync(path.join(SITE, 'stats.html'), 'utf-8');

let pass = 0, fail = 0;
function check(name, ok, detail) {
  if (ok) { pass++; console.log('PASS | ' + name); }
  else { fail++; console.log('FAIL | ' + name + (detail ? '  -> ' + detail : '')); }
}

// 1) 全站只准有一处 STAT_KEY 定义
const defs = [];
for (const f of fs.readdirSync(SITE).filter(x => x.endsWith('.js'))) {
  const src = fs.readFileSync(path.join(SITE, f), 'utf-8');
  const re = /^\s*(?:const|let|var)\s+STAT_KEY\s*=/gm;
  let m;
  while ((m = re.exec(src)) !== null) defs.push(f);
}
check('全站 STAT_KEY 定义恰好 1 处', defs.length === 1, defs.join(','));
check('唯一定义在 app.cloud.js', defs.length === 1 && defs[0] === 'app.cloud.js',
      defs.join(','));

// 2) 两个用到统计键的页面都必须加载宿主，且宿主先于消费方
function scripts(html) {
  return (html.match(/<script[^>]*\ssrc=["']([^"']+\.js)(?:\?[^"']*)?["']/g) || [])
    .map(t => t.match(/src=["']([^"']+\.js)/)[1]);
}
const idxScripts = scripts(INDEX);
const statsScripts = scripts(STATS_HTML);
check('首页加载 app.cloud.js', idxScripts.includes('app.cloud.js'));
check('统计页加载 app.cloud.js', statsScripts.includes('app.cloud.js'));
check('首页宿主先于实际消费方 app.social.js',
      idxScripts.indexOf('app.cloud.js') < idxScripts.indexOf('app.social.js'));
check('统计页宿主先于 stats.js',
      statsScripts.indexOf('app.cloud.js') < statsScripts.indexOf('stats.js'));

// 3) 行为：两页各自按真实顺序加载后，STAT_KEY 同值且写读落到同一个键
const noop = () => {};
function makeSandbox() {
  const store = {};
  const sb = {
    console,
    performance: { now: () => Date.now() },
    requestAnimationFrame: noop,
    setInterval: () => 0,
    setTimeout: () => 0,
    clearTimeout: noop,
    location: { hostname: 'example.com', href: 'https://example.com/' },
    navigator: { clipboard: null },
    fetch: () => Promise.resolve({ ok: false, json: () => ({}) }),
    localStorage: {
      getItem: k => (k in store ? store[k] : null),
      setItem: (k, v) => { store[k] = String(v); },
      removeItem: k => { delete store[k]; },
    },
    window: {
      top: null, self: null, innerWidth: 1280,
      addEventListener: noop, removeEventListener: noop,
      scrollTo: noop, scrollY: 0, pageYOffset: 0,
      isSecureContext: false,
    },
    document: {
      documentElement: { style: {} },
      querySelectorAll: () => [],
      addEventListener: noop, removeEventListener: noop,
      createElement: () => ({ style: {}, select: noop }),
      body: { appendChild: noop, removeChild: noop },
    },
  };
  sb.window.top = sb.window;
  sb.window.self = sb.window;
  sb.globalThis = sb;
  let opts = null;
  sb.Vue = { createApp: (o) => { opts = o; return { config: {}, mount: noop }; } };
  sb.createApp = sb.Vue.createApp;
  sb._getOpts = () => opts;
  sb._store = store;
  return sb;
}

function loadPage(fileList) {
  const sb = makeSandbox();
  const ctx = vm.createContext(sb);
  for (const f of fileList) {
    const p = path.join(SITE, f.replace(/^app\//, ''));
    if (!fs.existsSync(p)) continue;
    vm.runInContext(fs.readFileSync(p, 'utf-8'), ctx, { filename: f });
  }
  return { sb, ctx };
}

const home = loadPage(idxScripts.filter(f => f.startsWith('app.') || f === 'app.js'));
const stat = loadPage(statsScripts.filter(f => f.startsWith('app.') || f === 'stats.js'));

let homeKey = null, statKey = null;
try { homeKey = vm.runInContext('STAT_KEY', home.ctx); } catch (e) { homeKey = null; }
try { statKey = vm.runInContext('STAT_KEY', stat.ctx); } catch (e) { statKey = null; }
check('首页能解析到 STAT_KEY', typeof homeKey === 'string' && homeKey.length > 0,
      String(homeKey));
check('统计页能解析到 STAT_KEY', typeof statKey === 'string' && statKey.length > 0,
      String(statKey));
check('两页解析到同一个键', homeKey && homeKey === statKey,
      homeKey + ' vs ' + statKey);

// 首页写：saveLocalStats 必须写进这个键
if (homeKey) {
  const methods = vm.runInContext('APP_METHODS', home.ctx);
  const cm = { lectureStats: { 'http://x/a': { visits: 3 } } };
  try {
    methods.saveLocalStats.call(cm);
    check('首页写入的 localStorage 键与 STAT_KEY 一致',
          JSON.parse(home.sb._store[homeKey] || '{}')['http://x/a'].visits === 3,
          'keys=' + Object.keys(home.sb._store).join(','));
  } catch (e) {
    check('首页 saveLocalStats 可执行', false, e.message);
  }
}

// 统计页读：loadLectureStats 必须从这个键取本机数据（云端失败后落本地分支）
if (statKey) {
  const reads = [];
  const origGet = stat.sb.localStorage.getItem;
  stat.sb.localStorage.getItem = (k) => { reads.push(k); return origGet(k); };
  stat.sb._store[statKey] = JSON.stringify({ 'http://x/b': { visits: 7, likes: 2 } });
  const stOpts = stat.sb._getOpts();
  const stMethods = stOpts && stOpts.methods;
  if (stMethods && typeof stMethods.loadLectureStats === 'function') {
    try { stMethods.loadLectureStats.call({}); } catch (e) { /* 云端降级链异步，此处只验同步读键 */ }
    check('统计页从 STAT_KEY 读取本机统计', reads.includes(statKey),
          'reads=' + reads.join(','));
  } else {
    check('能取到 stats.js 的 loadLectureStats', false);
  }
}

console.log('\n' + pass + ' passed, ' + fail + ' failed');
process.exit(fail ? 1 : 0);
