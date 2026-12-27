const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

function element(tagName = 'div') {
  const node = {
    tagName, children: [], className: '', dataset: {}, checked: false, disabled: false,
    listeners: {}, attributes: {}, text: '',
    appendChild(child) { this.children.push(child); },
    addEventListener(type, listener) { this.listeners[type] = listener; },
    setAttribute(name, value) { this.attributes[name] = value; },
    closest(selector) { return this.tagName === selector ? this : null; },
    querySelector(selector) { return this.querySelectorAll(selector)[0] ?? null; },
    querySelectorAll(selector) {
      const classes = selector.split('.').filter(Boolean);
      return this.children.flatMap((child) => [
        ...(classes.every((name) => child.classList.contains(name)) ? [child] : []),
        ...child.querySelectorAll(selector),
      ]);
    },
    get textContent() { return this.text || this.children.map((child) => child.textContent).join(''); },
    set textContent(value) { this.text = value; this.children = []; },
    set innerHTML(value) { this.text = value; this.children = []; },
  };
  node.classList = {
    contains: (name) => node.className.split(' ').includes(name),
    add(name) { if (!this.contains(name)) node.className = `${node.className} ${name}`.trim(); },
    remove(name) { node.className = node.className.split(' ').filter((value) => value !== name).join(' '); },
    toggle(name, value) { if (value) this.add(name); else this.remove(name); },
  };
  return node;
}

const basicItems = Array.from({ length: 5 }, (_, index) => ({
  productId: String(index + 1), cartItemId: String(index + 10), name: `商品名称 ${index + 1}`,
  quantity: index + 2, price: 12.5 + index, detailUrl: `https://reagent.example/detail/${index + 1}`,
  is_dangerous: index === 0,
}));

async function popupHarness(items = basicItems, options = {}) {
  const cartTab = { id: 7, url: 'https://reagent.example/Front.aspx?page=gwc' };
  const elements = Object.fromEntries([
    'mainSection', 'previewSection', 'fetchBtn', 'targetStatus', 'result', 'itemList',
    'previewCount', 'selectAll', 'backBtn', 'importBtn', 'previewResult',
  ].map((id) => [id, element()]));
  elements.previewSection.className = 'hidden';
  const saved = {};
  const storageWrites = [];
  const opened = [];
  const context = vm.createContext({
    console: { error() {}, warn() {} }, URL, AbortController, crypto: globalThis.crypto,
    setTimeout: (callback, delay) => setTimeout(callback,
      delay === 3000 ? 30 : delay === 5000 ? (options.messageTimeoutMs ?? delay) : delay), clearTimeout,
    alert: (message) => { throw new Error(message); },
    ExtensionSiteConfig: {
      ...require('./shared/site-config.js'),
      DEFAULT_SYSTEM_CONFIG: { systemUrl: 'https://inventory.example', reagentSiteUrl: 'https://reagent.example' },
    },
    CartTabSelection: require('./background/cart-tab-selection.js'),
    OrderTypeDetection: require('./popup/order-type-detection.js'),
    document: {
      getElementById: (id) => elements[id], createElement: element, body: element('body'),
    },
    chrome: {
      runtime: { sendMessage: options.runtimeMessage ?? (async () => ({ success: true, tab: cartTab })) },
      tabs: {
        sendMessage: async (_tab, message) => ({ success: true, data: message.action === 'GET_CART' ? items : 'pong' }),
        query: async ({ url }) => url === 'https://reagent.example/*' ? (options.tabs ?? [cartTab]) : [],
        create: async (options) => { opened.push(options); },
      },
      scripting: { executeScript: async () => [] },
      storage: { local: {
        get: async () => saved,
        set: async (data) => {
          storageWrites.push(Object.keys(data));
          Object.assign(saved, JSON.parse(JSON.stringify(data)));
        },
        remove: async (keys) => { keys.forEach((key) => delete saved[key]); },
      } },
    },
    fetch: async () => { throw new Error('Unexpected detail request before selection'); },
  });
  await vm.runInContext(fs.readFileSync(path.join(__dirname, 'popup/popup.js'), 'utf8'), context);
  const click = async (node) => node.listeners.click?.({ target: node });
  return { context, elements, saved, storageWrites, opened, click };
}

test('missing cart immediately warns without depending on background response', async () => {
  let runtimeCalls = 0;
  const harness = await popupHarness(basicItems, {
    tabs: [],
    runtimeMessage: () => { runtimeCalls += 1; return new Promise(() => {}); },
  });
  let contentCalls = 0;
  harness.context.chrome.tabs.sendMessage = async () => { contentCalls += 1; };
  await harness.click(harness.elements.fetchBtn);
  assert.equal(runtimeCalls, 0);
  assert.equal(contentCalls, 0);
  assert.equal(harness.elements.targetStatus.textContent, '请先打开购物车页面');
  assert.match(harness.elements.result.textContent, /请先打开试剂平台的购物车页面/);
  assert.equal(harness.elements.fetchBtn.disabled, false);
  assert.equal(harness.elements.fetchBtn.textContent, '获取购物车');
  assert.equal(harness.elements.previewSection.classList.contains('hidden'), true);
});

test('closing the cart after opening popup updates status and restores controls', async () => {
  const harness = await popupHarness();
  assert.equal(harness.elements.targetStatus.textContent, '已连接');
  harness.context.chrome.tabs.query = async () => [];
  await harness.click(harness.elements.fetchBtn);
  assert.equal(harness.elements.targetStatus.textContent, '请先打开购物车页面');
  assert.match(harness.elements.result.textContent, /请先打开/);
  assert.equal(harness.elements.fetchBtn.disabled, false);
});

test('unrelated pages containing cart-like URLs are not treated as carts', async () => {
  const harness = await popupHarness(basicItems, {
    tabs: [
      { id: 1, url: 'https://reagent.example/Front.aspx?page=gwc_history' },
      { id: 2, url: 'https://reagent.example/login?return=Front.aspx?page=gwc' },
    ],
  });
  await harness.click(harness.elements.fetchBtn);
  assert.match(harness.elements.result.textContent, /请先打开/);
  assert.equal(harness.elements.previewSection.classList.contains('hidden'), true);
});

test('background response timeout stops fetching and restores the button', { timeout: 2000 }, async () => {
  const harness = await popupHarness(basicItems, { messageTimeoutMs: 20 });
  harness.context.chrome.runtime.sendMessage = () => new Promise(() => {});
  await harness.click(harness.elements.fetchBtn);
  assert.match(harness.elements.result.textContent, /扩展后台响应超时/);
  assert.equal(harness.elements.fetchBtn.disabled, false);
  assert.equal(harness.elements.fetchBtn.textContent, '获取购物车');
});

test('tab query timeout stops fetching and restores the button', { timeout: 2000 }, async () => {
  const harness = await popupHarness(basicItems, { messageTimeoutMs: 20 });
  harness.context.chrome.tabs.query = () => new Promise(() => {});
  await harness.click(harness.elements.fetchBtn);
  assert.match(harness.elements.result.textContent, /检查购物车页面超时/);
  assert.equal(harness.elements.fetchBtn.disabled, false);
});

test('automatic script injection timeout does not leave fetching stuck', { timeout: 2000 }, async () => {
  const harness = await popupHarness(basicItems, { messageTimeoutMs: 20 });
  harness.context.chrome.tabs.sendMessage = async () => {
    throw new Error('Could not establish connection. Receiving end does not exist.');
  };
  harness.context.chrome.scripting.executeScript = () => new Promise(() => {});
  await harness.click(harness.elements.fetchBtn);
  assert.match(harness.elements.result.textContent, /购物车页面脚本加载超时/);
  assert.equal(harness.elements.fetchBtn.disabled, false);
  assert.equal(harness.elements.fetchBtn.textContent, '获取购物车');
});

test('preview reads only basic cart data and shows quantities and prices', async () => {
  const harness = await popupHarness();
  let requests = 0;
  harness.context.fetch = async () => { requests += 1; };
  await harness.click(harness.elements.fetchBtn);
  assert.equal(requests, 0);
  assert.equal(harness.elements.previewSection.classList.contains('hidden'), false);
  assert.equal(harness.elements.itemList.children.length, 5);
  assert.match(harness.elements.itemList.children[0].textContent, /商品名称 1/);
  assert.match(harness.elements.itemList.children[0].textContent, /数量: 2 · 单价: ¥12.5/);
  assert.deepEqual(harness.saved, {});
});

test('import fetches selected details only, caps concurrency and locks selection', async () => {
  const harness = await popupHarness();
  const { elements, click, context } = harness;
  await click(elements.fetchBtn);
  await click(elements.itemList.children[1]);
  const requests = [];
  const pending = [];
  let active = 0;
  let peak = 0;
  context.fetch = (url) => new Promise((resolve) => {
    requests.push(url);
    active += 1;
    peak = Math.max(peak, active);
    pending.push(() => {
      active -= 1;
      resolve({ ok: true, text: async () => '<td>中文名称：</td><td>详细名称</td>' });
    });
  });
  const importing = click(elements.importBtn);
  await new Promise(setImmediate);
  assert.equal(requests.length, 3);
  assert.equal(elements.selectAll.disabled, true);
  assert.equal(elements.backBtn.disabled, true);
  assert.equal(elements.importBtn.disabled, true);
  assert.equal(elements.itemList.inert, true);
  assert.ok(elements.itemList.querySelectorAll('.checkbox').every((checkbox) => checkbox.disabled));
  await click(elements.itemList.children[0]);
  await click(elements.backBtn);
  await click(elements.importBtn);
  assert.equal(elements.itemList.children[0].classList.contains('selected'), true);
  assert.equal(elements.previewSection.classList.contains('hidden'), false);
  pending.splice(0).forEach((finish) => finish());
  await new Promise(setImmediate);
  pending.splice(0).forEach((finish) => finish());
  await importing;
  assert.equal(peak, 3);
  assert.deepEqual(requests, basicItems.filter((_, index) => index !== 1).map((item) => item.detailUrl));
  const imported = harness.saved.import_batch_latest.items;
  assert.deepEqual(imported.map((item) => item.product_id), ['1', '3', '4', '5']);
  assert.equal(imported[0].quantity, 2);
  assert.equal(imported[0].price, 12.5);
  assert.equal(imported[0].is_hazardous, true);
  assert.equal(imported[0].name, '详细名称');
  assert.ok(imported.every((item) => item.detail_fetch_status === 'success'
    && item.order_type === 'consumable' && item.suggested_order_type === 'consumable'));
  assert.equal(harness.opened.length, 1);
  assert.deepEqual(harness.storageWrites, [['import_batch_latest']]);
  assert.match(harness.opened[0].url, /\/cart-import\?import=true&batch_id=/);
  assert.equal(elements.backBtn.disabled, false);
  assert.equal(elements.itemList.inert, false);
});

test('failed details preserve basic names and cart values, including body timeouts', async () => {
  const harness = await popupHarness(basicItems.slice(0, 3));
  harness.context.fetch = async (url, { signal }) => {
    if (url.endsWith('/1')) throw new Error('Network Error');
    if (url.endsWith('/2')) return { ok: false };
    return {
      ok: true,
      text: () => new Promise((_, reject) => signal.addEventListener('abort', () => {
        reject(new DOMException('Timed out', 'AbortError'));
      }, { once: true })),
    };
  };
  await harness.click(harness.elements.fetchBtn);
  await harness.click(harness.elements.importBtn);
  const imported = harness.saved.import_batch_latest.items;
  assert.deepEqual(imported.map((item) => item.name), basicItems.slice(0, 3).map((item) => item.name));
  assert.deepEqual(imported.map((item) => item.detail_fetch_status), ['error', 'http_error', 'timeout']);
  assert.ok(imported.every((item) => item.order_type === 'pending' && item.suggested_order_type === 'pending'));
  assert.equal(imported[0].price, 12.5);
  assert.equal(imported[0].quantity, 2);
  assert.equal(imported[0].is_hazardous, true);
});

test('successful responses without product details remain pending and preserve cart names', async () => {
  const harness = await popupHarness(basicItems.slice(0, 1));
  harness.context.fetch = async () => ({ ok: true, text: async () => '<html>No detail fields</html>' });
  await harness.click(harness.elements.fetchBtn);
  await harness.click(harness.elements.importBtn);
  const [item] = harness.saved.import_batch_latest.items;
  assert.equal(item.detail_fetch_status, 'no_details');
  assert.equal(item.order_type, 'pending');
  assert.equal(item.suggested_order_type, 'pending');
  assert.equal(item.name, basicItems[0].name);
});

test('details with CAS remain reagent orders through import', async () => {
  const harness = await popupHarness(basicItems.slice(0, 1));
  harness.context.fetch = async () => ({ ok: true, text: async () => '<p>CAS: 64-17-5</p>' });
  await harness.click(harness.elements.fetchBtn);
  await harness.click(harness.elements.importBtn);
  const [item] = harness.saved.import_batch_latest.items;
  assert.equal(item.detail_fetch_status, 'success');
  assert.equal(item.order_type, 'reagent');
  assert.equal(item.suggested_order_type, 'reagent');
  assert.equal(item.cas_number, '64-17-5');
});

test('storage failure restores controls and displays the error in the preview', async () => {
  const harness = await popupHarness(basicItems.slice(0, 1));
  harness.context.fetch = async () => ({ ok: true, text: async () => '<html>No detail fields</html>' });
  harness.context.chrome.storage.local.set = async () => { throw new Error('storage full'); };
  await harness.click(harness.elements.fetchBtn);
  await harness.click(harness.elements.importBtn);
  assert.equal(harness.elements.selectAll.disabled, false);
  assert.equal(harness.elements.backBtn.disabled, false);
  assert.equal(harness.elements.importBtn.disabled, false);
  assert.match(harness.elements.previewResult.textContent, /storage full/);
  assert.equal(harness.elements.previewResult.classList.contains('show'), true);
  assert.equal(harness.opened.length, 0);
});

test('cart fetch locks controls, ignores duplicate actions and restores state on failure', async () => {
  const harness = await popupHarness();
  let finish;
  let calls = 0;
  harness.context.chrome.tabs.sendMessage = () => {
    calls += 1;
    return new Promise((resolve) => { finish = resolve; });
  };
  const fetching = harness.click(harness.elements.fetchBtn);
  await new Promise(setImmediate);
  assert.equal(harness.elements.fetchBtn.disabled, true);
  assert.equal(harness.elements.importBtn.disabled, true);
  await harness.click(harness.elements.fetchBtn);
  await harness.click(harness.elements.importBtn);
  assert.equal(calls, 1);
  finish({ success: false, error: 'cart unavailable' });
  await fetching;
  assert.equal(harness.elements.fetchBtn.disabled, false);
  assert.equal(harness.elements.fetchBtn.textContent, '获取购物车');
  assert.equal(harness.elements.importBtn.disabled, true);
  assert.match(harness.elements.result.textContent, /cart unavailable/);
});

test('selection controls stay consistent after deselecting and selecting all', async () => {
  const harness = await popupHarness();
  const { elements } = harness;
  await harness.click(elements.fetchBtn);
  await harness.click(elements.itemList.children[0]);
  assert.equal(elements.selectAll.indeterminate, true);
  elements.selectAll.checked = false;
  elements.selectAll.listeners.change();
  assert.equal(elements.selectAll.indeterminate, false);
  assert.equal(elements.importBtn.disabled, true);
  elements.selectAll.checked = true;
  elements.selectAll.listeners.change();
  assert.equal(elements.itemList.querySelectorAll('.item-card.selected').length, basicItems.length);
  assert.equal(elements.importBtn.disabled, false);
});

test('content script returns submitted names and a product ID fallback without fetching', () => {
  let listener;
  const cartRows = [
    { id: 'cpdiv10', textContent: '已提交 危险品', name: '  乙醇\n  500 mL  ', product: '1' },
    { id: 'cpdiv11', textContent: '未提交', name: 'ignore', product: '2' },
    { id: 'cpdiv12', textContent: '已提交', name: ' ', product: '3' },
  ].map((row) => ({
    ...row,
    querySelector: (selector) => selector.includes('page=cpxq') ? {
      textContent: row.name, getAttribute: () => `Front.aspx?page=cpxq&param=${row.product}`,
    } : null,
    querySelectorAll: () => [],
  }));
  const context = vm.createContext({
    URL, console, location: { origin: 'https://reagent.example', hostname: 'reagent.example' },
    document: {
      querySelectorAll: () => cartRows,
      getElementById: (id) => ({ value: id.endsWith('数量') ? '4' : '20.5' }),
    },
    chrome: { runtime: { onMessage: { addListener: (callback) => { listener = callback; } } } },
  });
  vm.runInContext(fs.readFileSync(path.join(__dirname, 'content/script.js'), 'utf8'), context);
  let response;
  listener({ action: 'GET_CART' }, {}, (value) => { response = value; });
  assert.equal(response.success, true);
  assert.equal(response.data.length, 2);
  assert.equal(response.data[0].name, '乙醇 500 mL');
  assert.equal(response.data[0].quantity, 4);
  assert.equal(response.data[0].price, 20.5);
  assert.equal(response.data[0].is_dangerous, true);
  assert.equal(response.data[1].name, '商品 3');
});

test('background no longer exposes the full-detail cart entry point', async () => {
  let listener;
  const event = { addListener() {}, hasListener: () => false, removeListener() {} };
  const context = vm.createContext({
    console, URL, importScripts() {},
    fetch: () => { throw new Error('Background must not fetch product details'); },
    CartTabSelection: { isCartPageUrl: () => false, selectPreferredCartTab: () => null },
    ExtensionSiteConfig: {
      DEFAULT_SYSTEM_CONFIG: { systemUrl: 'https://inventory.example', reagentSiteUrl: 'https://reagent.example' },
      buildSiteUrlPattern: (origin) => `${origin}/*`,
    },
    chrome: {
      runtime: { onMessage: { addListener: (callback) => { listener = callback; } } },
      tabs: { onRemoved: event, onUpdated: event }, webRequest: { onBeforeRequest: event },
    },
  });
  vm.runInContext(fs.readFileSync(path.join(__dirname, 'background/service-worker.js'), 'utf8'), context);
  let response;
  assert.equal(listener({ type: 'GET_CART_DATA' }, {}, (value) => { response = value; }), false);
  assert.equal(response.success, false);
  await new Promise(setImmediate);
});

test('popup detail fetches include credentials', async () => {
  const harness = await popupHarness(basicItems.slice(0, 1));
  const seenOptions = [];
  harness.context.fetch = async (_url, options) => {
    seenOptions.push(options);
    return { ok: true, text: async () => '<html>No detail fields</html>' };
  };
  await harness.click(harness.elements.fetchBtn);
  await harness.click(harness.elements.importBtn);
  assert.equal(seenOptions.length, 1);
  assert.equal(seenOptions[0].credentials, 'include');
});

test('import bridge rejects mismatched batch, runs once per batch, and consumes extension storage', () => {
  const script = fs.readFileSync(path.join(__dirname, 'content/import-bridge.js'), 'utf8');
  const nowIso = new Date().toISOString();
  const makeContext = (search, extStore) => {
    const pageStore = new Map();
    const messages = [];
    const removed = [];
    const ctx = vm.createContext({
      console: { warn() {}, error() {} },
      URLSearchParams,
      location: { search, origin: 'https://inventory.example' },
      postMessage: (msg, origin) => messages.push({ msg, origin }),
      localStorage: {
        getItem: (k) => pageStore.get(k) ?? null,
        setItem: (k, v) => pageStore.set(k, v),
        removeItem: (k) => pageStore.delete(k),
      },
      chrome: {
        storage: {
          local: {
            get: (_keys, cb) => cb({ import_batch_latest: extStore.value }),
            remove: (keys) => {
              removed.push(...keys);
              if (keys.includes('import_batch_latest')) extStore.value = undefined;
            },
          },
        },
      },
    });
    return { ctx, pageStore, messages, removed };
  };

  // Mismatched batch_id must be ignored without writing localStorage or deleting extension storage.
  const extMismatch = { value: { batch_id: 'batch-new', created_at: nowIso, items: [] } };
  const mismatch = makeContext('?import=true&batch_id=batch-old', extMismatch);
  vm.runInContext(script, mismatch.ctx);
  assert.equal(mismatch.pageStore.has('cart_import_batch_latest'), false);
  assert.equal(mismatch.messages.length, 0);
  assert.equal(mismatch.removed.length, 0);

  // Double execution on same window writes & posts once, and clears extension storage.
  const extMatch = { value: { batch_id: 'batch-1', created_at: nowIso, items: [{ id: 1 }] } };
  const match = makeContext('?import=true&batch_id=batch-1', extMatch);
  vm.runInContext(script, match.ctx);
  vm.runInContext(script, match.ctx);
  assert.equal(match.pageStore.has('cart_import_batch_latest'), true);
  assert.equal(match.messages.length, 1);
  assert.equal(match.messages[0].msg.batch_id, 'batch-1');
  assert.deepEqual(match.removed, ['import_batch_latest']);
});

test('service worker persists and hydrates cart tab activity via chrome.storage.session', async () => {
  const sessionStore = new Map();
  const swScript = fs.readFileSync(path.join(__dirname, 'background/service-worker.js'), 'utf8');
  const event = { addListener() {}, hasListener: () => false, removeListener() {} };

  function bootWorker() {
    let messageListener;
    let webRequestListener;
    const context = vm.createContext({
      console, URL, Date, Number, Object, Promise, importScripts() {},
      CartTabSelection: require('./background/cart-tab-selection.js'),
      ExtensionSiteConfig: {
        DEFAULT_SYSTEM_CONFIG: { systemUrl: 'https://inventory.example', reagentSiteUrl: 'https://reagent.example' },
        buildSiteUrlPattern: (origin) => `${origin}/*`,
      },
      chrome: {
        runtime: {
          lastError: null,
          onMessage: { addListener: (cb) => { messageListener = cb; } },
        },
        tabs: {
          onRemoved: event,
          onUpdated: event,
          get: (tabId, cb) => cb({ id: tabId, url: 'https://reagent.example/Front.aspx?page=gwc' }),
          query: async () => [
            { id: 1, url: 'https://reagent.example/Front.aspx?page=gwc', active: false, lastAccessed: 10 },
            { id: 2, url: 'https://reagent.example/Front.aspx?page=gwc', active: false, lastAccessed: 20 },
          ],
        },
        webRequest: {
          onBeforeRequest: {
            addListener: (cb) => { webRequestListener = cb; },
            hasListener: () => false,
            removeListener() {},
          },
        },
        storage: {
          session: {
            get: async (keys) => Object.fromEntries(keys.map((k) => [k, sessionStore.get(k)])),
            set: async (data) => {
              for (const [k, v] of Object.entries(data)) sessionStore.set(k, v);
            },
          },
        },
      },
    });
    vm.runInContext(swScript, context);
    return { messageListener, webRequestListener };
  }

  const first = bootWorker();
  first.webRequestListener({ tabId: 1 });
  await new Promise(setImmediate);
  assert.ok(sessionStore.get('cart_tab_activity_by_id')?.['1'] > 0);

  // Simulate MV3 worker restart with a fresh context and preserved session storage.
  const second = bootWorker();
  const resolved = await new Promise((resolve) => {
    second.messageListener({ type: 'RESOLVE_CART_TAB' }, {}, resolve);
  });
  assert.equal(resolved.success, true);
  assert.equal(resolved.tab.id, 1);
});
