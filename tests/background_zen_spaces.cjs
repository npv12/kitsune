// Run with: node tests/background_zen_spaces.cjs (no browser or npm dependencies).
// Zen lists only the active space in tabs.query, and tab ids restart every browser session. These
// checks pin the two rules that keep a tab handle honest: a tab the query omits is still alive and
// drivable, and only "Invalid tab ID" (or onRemoved) may report a tab as closed.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const flush = () => new Promise(resolve => setImmediate(resolve));
const settle = async () => { for (let i = 0; i < 10; i++) await flush(); };

function event() {
  const listeners = new Set();
  return {
    addListener: fn => listeners.add(fn),
    removeListener: fn => listeners.delete(fn),
    emit: (...args) => [...listeners].map(fn => fn(...args)),
  };
}

function browserState() {
  return {
    tabs: new Map(),          // every tab in the profile, including the other spaces'
    getErrors: new Map(),     // tabId -> message tabs.get rejects with instead of answering
    removed: [],
    created: [],              // the options each tabs.create received
    updates: [],              // { id, props } for each tabs.update
    nextId: 100,
    now: 100000,
  };
}

function load(state) {
  const tabs = state.tabs;
  // Zen: query returns the active space's strip only. A tab outside it is in the browser and
  // reachable by id, but never appears here.
  const inActiveSpace = tab => tab.space !== 'other';
  const onCreated = event(), onUpdated = event(), onRemoved = event(), onActivated = event();
  const browser = {
    tabs: {
      onCreated, onUpdated, onRemoved, onActivated,
      get: async id => {
        if (state.getErrors.has(id)) throw new Error(state.getErrors.get(id));
        if (!tabs.has(id)) throw new Error(`Invalid tab ID: ${id}`);
        return { ...tabs.get(id) };
      },
      query: async (filter = {}) => [...tabs.values()]
        .filter(inActiveSpace)
        .filter(tab => filter.active === undefined || tab.active === filter.active)
        .filter(tab => filter.windowId === undefined || tab.windowId === filter.windowId)
        .map(tab => ({ ...tab })),
      create: async options => {
        state.created.push(options);
        const tab = {
          id: state.nextId++, windowId: 1, index: 50, active: options.active === true,
          url: options.url || 'about:blank', title: '', cookieStoreId: options.cookieStoreId || 'firefox-default',
        };
        tabs.set(tab.id, tab);
        onCreated.emit({ ...tab });
        return { ...tab };
      },
      update: async (id, props) => {
        state.updates.push({ id, props });
        if (!tabs.has(id)) throw new Error(`Invalid tab ID: ${id}`);
        Object.assign(tabs.get(id), props);
        return { ...tabs.get(id) };
      },
      remove: async id => {
        tabs.delete(id);
        state.removed.push(id);
        onRemoved.emit(id);
      },
      sendMessage: async () => null,
    },
    windows: {
      getLastFocused: async () => ({ id: 1, focused: true }),
      getAll: async () => [{ id: 1 }],
      update: async () => ({}),
    },
    permissions: { contains: async () => true, getAll: async () => ({ origins: ['<all_urls>'] }) },
    contextualIdentities: {
      query: async () => [
        { cookieStoreId: 'firefox-container-8', name: 'Agents', userContextId: 8 },
      ],
    },
    storage: { local: { get: async () => ({}), set: async () => {} }, onChanged: event() },
    runtime: {
      onMessage: event(), onStartup: event(), onInstalled: event(),
      getManifest: () => ({ version: '0.0.0', background: { scripts: [] }, content_scripts: [] }),
      getURL: path => `moz-extension://test/${path}`,
      id: 'test@example',
    },
    sessions: {
      setTabValue: async () => {}, removeTabValue: async () => {}, getTabValue: async () => undefined,
    },
  };
  let socket = null;
  const replies = new Map();
  const sent = [];
  class WebSocket {
    static CONNECTING = 0;
    static OPEN = 1;
    constructor() { socket = this; this.readyState = WebSocket.OPEN; }
    send(data) {
      sent.push(JSON.parse(data));
      const { id, result } = JSON.parse(data);
      replies.get(id)?.(result);
    }
    close() {}
  }
  const context = vm.createContext({
    Date: class extends Date { static now() { return state.now; } },
    browser, URL, crypto: require('node:crypto').webcrypto, console: { log() {}, error() {} },
    WebSocket,
    setTimeout: () => 0, clearTimeout() {}, setInterval: () => 0, clearInterval() {},
  });
  vm.runInContext(fs.readFileSync('extension/background/background.js', 'utf8'), context);
  let nextCommand = 0;
  const run = command => {
    const id = `c${++nextCommand}`;
    const result = new Promise(resolve => replies.set(id, resolve));
    socket.onmessage({ data: JSON.stringify({ includeSnapshot: false, ...command, id }) });
    return result.then(value => JSON.parse(JSON.stringify(value)));
  };
  // The toolbar popup: an extension page, so the listener answers on its behalf.
  const popup = message => Promise.all(browser.runtime.onMessage.emit(
    message, { id: browser.runtime.id, url: browser.runtime.getURL('popup/popup.html') })).then(results => results[0]);
  return { run, sent, popup, open: () => socket.onopen?.() };
}

function addTab(state, tab) {
  state.tabs.set(tab.id, { windowId: 1, index: tab.id, active: false, title: `Tab ${tab.id}`,
    url: `https://example.com/${tab.id}`, ...tab });
  return state.tabs.get(tab.id);
}

// A tab the agent opened, moved to another space afterwards.
async function ownedHiddenTab(h) {
  const created = await h.run({ action: 'newTab', url: 'https://example.com/agent' });
  return created.tabId;
}

async function aTabOutsideTheActiveSpaceStaysListableAndDrivable() {
  const state = browserState();
  addTab(state, { id: 1, active: true });
  const h = load(state);
  await settle();
  const hidden = await ownedHiddenTab(h);
  await settle();
  // The user drags the agent's tab to another space.
  state.tabs.get(hidden).space = 'other';

  const visible = await h.run({ action: 'getTabs' });
  assert.deepEqual(visible.tabs.map(tab => tab.id), [1], 'query omits the other-space tab');
  assert.equal(typeof visible.launch, 'string');

  const all = await h.run({ action: 'getTabs', includeHidden: true });
  const row = all.tabs.find(tab => tab.id === hidden);
  assert.ok(row, 'includeHidden lists the tab query omits');
  assert.equal(row.hidden, true);
  assert.equal(row.index, null, 'a tab outside the strip has no position');
  assert.equal(row.owned, true, 'ownership survives the move');

  // A write must reach it: this is the call that used to answer "tab_closed".
  const pinned = await h.run({ action: 'pinTab', tabId: hidden, pinned: true });
  assert.equal(pinned.ok, true, `pinTab on a hidden tab: ${JSON.stringify(pinned)}`);
  assert.equal(state.updates.at(-1).id, hidden);
}

async function onlyAnInvalidIdMeansClosed() {
  const state = browserState();
  addTab(state, { id: 1, active: true });
  const h = load(state);
  await settle();
  const hidden = await ownedHiddenTab(h);
  await settle();
  state.tabs.get(hidden).space = 'other';

  // The browser refuses to answer without saying the tab is gone (a private window, a reload in
  // flight, a timeout). That is not closure, and acting on it as closure loses a live tab.
  state.getErrors.set(hidden, 'Tab is not available in a private window');
  const unknown = await h.run({ action: 'pinTab', tabId: hidden, pinned: true });
  assert.equal(unknown.code, 'tab_unavailable', JSON.stringify(unknown));
  assert.ok(unknown.hint, 'the refusal says what to do');

  // The tab really goes away.
  state.getErrors.delete(hidden);
  state.tabs.delete(hidden);
  await h.run({ action: 'getTabs' });
  state.tabs.delete(hidden);
  const closed = await h.run({ action: 'pinTab', tabId: hidden, pinned: true });
  assert.equal(closed.code, 'tab_closed', JSON.stringify(closed));
}

async function aSpaceOpenUsesTheMarkerAndItsContainer() {
  const state = browserState();
  addTab(state, { id: 1, active: true });
  const h = load(state);
  await settle();
  const marker = 'about:blank#kitsune-space=firefox-container-8;';
  const opened = await h.run({
    action: 'newTab', url: 'https://example.com/in-agents', wait: false,
    cookieStoreId: 'firefox-container-8', spaceMarker: marker, space: 'Agents',
  });
  assert.equal(opened.ok, true, JSON.stringify(opened));
  const create = state.created.at(-1);
  assert.equal(create.cookieStoreId, 'firefox-container-8', 'the tab opens in the space container');
  assert.equal(create.url, marker, 'the first URL is the marker the routing rule matches');
  assert.equal(state.updates.at(-1).id, opened.tabId, 'the real URL loads after Zen filed the marker');
  assert.equal(state.updates.at(-1).props.url, 'https://example.com/in-agents');

  const listed = await h.run({ action: 'getTabs' });
  const row = listed.tabs.find(tab => tab.id === opened.tabId);
  assert.equal(row.space, 'Agents', 'the space it was opened in is recorded');
  assert.equal(row.containerName, 'Agents');
}

async function theHelloCarriesTheLaunchAndConnects() {
  const state = browserState();
  addTab(state, { id: 1, active: true });
  const h = load(state);
  await settle();
  await h.open();
  const hello = h.sent.find(message => message.type === 'hello');
  assert.ok(hello, 'the extension announces itself');
  assert.match(hello.launch, /^[0-9a-f]{8}$/, 'the launch id is stable for this background page');
  const listed = await h.run({ action: 'getTabs' });
  assert.equal(listed.launch, hello.launch, 'a listing names the launch its ids belong to');
}

async function aPausedAgentOpensNothing() {
  const state = browserState();
  addTab(state, { id: 1, active: true });
  const h = load(state);
  await settle();
  // The popup's stop control, as the background receives it.
  const stopped = await h.popup({ action: 'setAgentPaused', paused: true });
  assert.equal(stopped.paused, true);
  const refused = await h.run({ action: 'newTab', url: 'https://example.com/x' });
  assert.equal(refused.code, 'agent_paused', JSON.stringify(refused));
  assert.equal(state.created.length, 0, 'no tab was created while stopped');
}

(async () => {
  const tests = [
    aTabOutsideTheActiveSpaceStaysListableAndDrivable,
    onlyAnInvalidIdMeansClosed,
    aSpaceOpenUsesTheMarkerAndItsContainer,
    theHelloCarriesTheLaunchAndConnects,
    aPausedAgentOpensNothing,
  ];
  for (const test of tests) {
    await test();
    console.log(`ok ${test.name}`);
  }
  console.log(`${tests.length} passed`);
})().catch(error => {
  console.error(error);
  process.exit(1);
});
