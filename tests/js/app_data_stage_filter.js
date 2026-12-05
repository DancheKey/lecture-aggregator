// dataStage「无筛选」判定一致性门禁（2026-12-05）
//
// 背景：partial→full 时，只有「无筛选」才保持当前页，否则回到第一页。
// 旧实现在 app.js 里手抄了一份 7 维白名单，漏了 searchField / speaker /
// onlineOnly / upcomingOnly / ongoingOnly —— 这些筛选下页码处理与其他维度分叉，
// 且无任何门禁覆盖（app_clamp_consistency.js 锁的是 clearFilters→clamp 签名）。
//
// 修法：dataStage 直接复用 computed.hasActiveFilter（12 维权威集合）。
// 本门禁用 vm 真实执行 hasActiveFilter 与 watch.dataStage，行为断言两处口径一致；
// 并加静态防回潮锁，禁止再在 dataStage 里手抄字段白名单。
//
// 运行：node tests/js/app_data_stage_filter.js

const fs = require('fs');
const vm = require('vm');
const path = require('path');

const SITE = path.join(__dirname, '..', '..', 'site');
const INDEX_HTML = path.join(SITE, 'index.html');
const APP_JS = path.join(SITE, 'app.js');

let pass = 0, fail = 0;
function check(name, ok, detail) {
  if (ok) { pass++; console.log('PASS | ' + name); }
  else { fail++; console.log('FAIL | ' + name + (detail ? '  -> ' + detail : '')); }
}

const html = fs.readFileSync(INDEX_HTML, 'utf-8');
const PARTS = (html.match(/<script[^>]*\ssrc=["'](app[^"']*?\.js)(?:\?[^"']*)?["']/g) || [])
  .map(tag => tag.match(/src=["'](app[^"']*?\.js)/)[1]);
check('能从 index.html 提取 app*.js 加载顺序', PARTS.length >= 8,
      '实得 ' + PARTS.length + ' 个');

const noop = () => {};
const store = {};
let capturedOpts = null;
const sandbox = {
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
sandbox.window.top = sandbox.window;
sandbox.window.self = sandbox.window;
sandbox.globalThis = sandbox;
sandbox.Vue = { createApp: (opts) => { capturedOpts = opts; return { config: {}, mount: noop }; } };

const ctx = vm.createContext(sandbox);
for (const f of PARTS) {
  vm.runInContext(fs.readFileSync(path.join(SITE, f), 'utf-8'), ctx, { filename: f });
}
const computed = vm.runInContext('APP_COMPUTED', ctx);
const makeState = vm.runInContext('APP_STATE', ctx);
check('捕获到 createApp 配置', !!capturedOpts && !!capturedOpts.watch);
const dataStage = capturedOpts && capturedOpts.watch && capturedOpts.watch.dataStage;
check('捕获到 watch.dataStage', typeof dataStage === 'function');

// hasActiveFilter 源码：仅用来取「候选字段」清单，是否真的算筛选由下面的行为断言决定。
const hafSrc = String(computed.hasActiveFilter);
const candidates = [...new Set((hafSrc.match(/this\.([A-Za-z_$][\w$]*)/g) || [])
  .map(s => s.slice(5)))];
check('从 hasActiveFilter 提取到候选维度', candidates.length >= 10,
      '实得 ' + candidates.length + ': ' + candidates.join(','));

// 构造实例：所有筛选字段先归零，再单独激活一个字段。
function makeCM(overrides) {
  const cm = Object.assign(makeState(), overrides || {});
  for (const f of candidates) {
    if (!(f in (overrides || {}))) {
      cm[f] = typeof cm[f] === 'boolean' ? false : '';
    }
  }
  cm.currentPage = 7;                       // 非第一页，便于观察是否被重置
  cm.migrateCountKeys = noop;
  cm.bumpCount = noop;
  Object.defineProperty(cm, 'hasActiveFilter', {
    get: () => computed.hasActiveFilter.call(cm), configurable: true,
  });
  return cm;
}

// 1) 行为确定权威集合：逐字段激活，hasActiveFilter 必须为 true
const authoritative = [];
for (const f of candidates) {
  const cm = makeCM({ [f]: typeof makeState()[f] === 'boolean' ? true : 'x' });
  let active = false;
  try { active = !!computed.hasActiveFilter.call(cm); } catch (e) { active = false; }
  if (active) authoritative.push(f);
  else check('候选字段经行为验证不是筛选维度: ' + f, true);
}
check('权威筛选维度集合完整（12 维）', authoritative.length === 12,
      '实得 ' + authoritative.length + ': ' + authoritative.join(','));

// 2) 核心行为锁：任一权威维度激活，partial→full 都必须回到第一页
if (typeof dataStage === 'function') {
  const missed = [];
  for (const f of authoritative) {
    const cm = makeCM({ [f]: typeof makeState()[f] === 'boolean' ? true : 'x' });
    try {
      dataStage.call(cm, 'full', 'partial');
      if (cm.currentPage !== 1) missed.push(f);
    } catch (e) {
      missed.push(f + '(抛错:' + e.message + ')');
    }
  }
  check('全部筛选维度下 partial→full 都回到第一页', missed.length === 0,
        '漏处理: ' + missed.join(','));

  // 3) 无筛选时保持当前页（否则用户翻页会被无故打断）
  const cmEmpty = makeCM();
  let stayed = false;
  try {
    dataStage.call(cmEmpty, 'full', 'partial');
    stayed = cmEmpty.currentPage === 7;
  } catch (e) { stayed = false; }
  check('无筛选时 partial→full 保持当前页', stayed,
        'currentPage=' + cmEmpty.currentPage);
}

// 4) 防回潮静态锁：dataStage 不得再手抄字段白名单，必须复用 computed.hasActiveFilter
const appSrc = fs.readFileSync(APP_JS, 'utf-8');
const segMatch = appSrc.match(/dataStage\(newVal,\s*oldVal\)\s*\{([\s\S]*?)\n\s{4}\},/);
check('能定位 app.js 的 dataStage 段', !!segMatch);
if (segMatch) {
  const seg = segMatch[1];
  check('dataStage 复用 this.hasActiveFilter（单一事实源）',
        /if\s*\(\s*!\s*this\.hasActiveFilter\s*\)/.test(seg),
        (seg.match(/if\s*\([^\n]*hasActiveFilter[^\n]*/) || [''])[0]);
  const chained = (seg.match(/!this\.[A-Za-z_$][\w$]*(?:\s*&&\s*!this\.[A-Za-z_$][\w$]*){2,}/g) || []);
  check('dataStage 不含手抄的多维白名单', chained.length === 0,
        chained.join(' | '));
}

console.log('\n' + pass + ' passed, ' + fail + ' failed');
process.exit(fail ? 1 : 0);
