// Kitsune - Background Script
// Connects to local bridge server via WebSocket, relays commands to content scripts

'use strict';

const EXPECTED_CONTENT_VERSION = 53;
const WS_URL = 'ws://127.0.0.1:47652';
// scripts/build_extension.py sets 'signed' for the AMO build (see content.js).
const KITSUNE_BUILD = 'dev';
let ws = null;
let popupUsage = { calls: null, lastActivity: null };
let reconnectTimer = null;
let heartbeatTimer = null;
let reconnectDelay = 1000; // Start at 1s, exponential backoff
const MAX_RECONNECT_DELAY = 15000;
// The bridge closes a connection with 1012 when a newer Kitsune connection replaces it: Kitsune in
// another browser or profile, such as the Chrome build (#589). Reconnecting would take the bridge
// back a second later, and the two would replace each other for as long as both run. A replaced
// extension connects again when it is reloaded or the browser restarts. A bridge that exits never
// sends 1012.
const CLOSE_REPLACED = 1012;
let replacedByNewerConnection = false;
// Chrome reruns this script whenever it restarts the service worker, which it does on its own
// after the worker idles, so the Chrome build also keeps the flag in storage.session (cleared when
// Chrome quits or the extension reloads). Firefox's background page lives as long as the extension.
const REPLACED_STORAGE_KEY = 'replacedByNewerConnection';

// Policies survive document navigation, but are cleared when a tab closes.
const dialogPolicies = new Map();
// The last main-frame request per tab, { requestId, url, at, statusCode }, so an unscriptable
// error page can name its status. A new main-frame request replaces it and a discard or reload
// clears it, so it never describes a later document. at: when the request started; statusCode:
// once its headers arrive; answered: whether they have, false again while a redirect is pending. These events can reach the background page tens of ms before or after
// the tabs events of the same load, so they cannot tell which document a tab shows.
const mainFrameStatus = new Map();
// Callbacks waiting for a tab's next status record (see waitForHttpStatus); called with true on close.
const mainFrameStatusWaiters = new Map();
// When a tab was last woken or reloaded (see markReload), for injectionFailure.
const tabReloads = new Map();
// The tab's last load as tabs events report it, { at, complete }: replaced when the tab reports
// loading, complete once it reports complete after that (see wokenPageState).
const tabLoads = new Map();
// How many top documents started their content script in the tab, counted by its first message
// (getDialogPolicy). A new document does so as it starts, so a change says that the tab shows
// another document than before (#561).
const tabDocuments = new Map();
const notifyStatusWaiters = (tabId, closed = false) =>
  [...(mainFrameStatusWaiters.get(tabId) || [])].forEach(notify => notify(closed));
browser.tabs.onRemoved.addListener(tabId => {
  takeBackHandoff(tabId);
  dialogPolicies.delete(tabId);
  pruneShortRefs(tabId);
  mainFrameStatus.delete(tabId);
  tabReloads.delete(tabId);
  tabLoads.delete(tabId);
  tabDocuments.delete(tabId);
  frameUserInputs.delete(tabId);
  actionPages.delete(tabId);
  notifyStatusWaiters(tabId, true);
});
browser.tabs.onUpdated.addListener((tabId, changeInfo) => {
  if (changeInfo.status === 'loading' || changeInfo.url || changeInfo.discarded) invalidateHandoff(tabId);
  if (changeInfo.discarded === true) mainFrameStatus.delete(tabId);
  // The browser also wakes discarded tabs, e.g. when one is selected.
  if (changeInfo.discarded === false) tabReloads.set(tabId, Date.now());
  // agent: the agent was acting on the tab when it started loading (see userActivity).
  if (changeInfo.status === 'loading') {
    pruneShortRefs(tabId);
    tabLoads.set(tabId, { at: Date.now(), complete: false, agent: agentTouched(tabId) });
    dropCopiedOwnership(tabId);
  }
  const load = tabLoads.get(tabId);
  if (load && changeInfo.status === 'complete') load.complete = true;
  // A synced copy that loads was not the agent's (see Agent windows).
  if (changeInfo.status === 'loading' || changeInfo.url) returnSyncedCopy(tabId);
});
const MAIN_FRAME = { urls: ['<all_urls>'], types: ['main_frame'] };
// A redirect keeps its requestId, and so its record.
const mainFrameRequest = (tabId, requestId) => {
  const seen = mainFrameStatus.get(tabId);
  if (seen?.requestId === requestId) return seen;
  const started = { requestId, at: Date.now() };
  mainFrameStatus.set(tabId, started);
  return started;
};
browser.webRequest?.onBeforeRequest.addListener(({ tabId, requestId, url }) => {
  if (tabId >= 0) Object.assign(mainFrameRequest(tabId, requestId), { url, answered: false });
}, MAIN_FRAME);
// Requests that keep an action's delta waiting (settleAfterAction, #348).
const SETTLE_REQUEST_FILTER = { urls: ['<all_urls>'], types: ['xmlhttprequest', 'script', 'sub_frame'] };
browser.webRequest?.onBeforeRequest.addListener(({ tabId, requestId }) => {
  settleRequests.get(tabId)?.add(requestId);
}, SETTLE_REQUEST_FILTER);
for (const event of ['onCompleted', 'onErrorOccurred']) {
  browser.webRequest?.[event]?.addListener(({ tabId, requestId }) => {
    settleRequests.get(tabId)?.delete(requestId);
  }, SETTLE_REQUEST_FILTER);
}
browser.webRequest?.onHeadersReceived.addListener(
  ({ tabId, requestId, url, statusCode }) => {
    if (tabId < 0) return;
    Object.assign(mainFrameRequest(tabId, requestId), { url, statusCode, answered: true });
    notifyStatusWaiters(tabId);
  },
  MAIN_FRAME);

// Tabs a page opens (target=_blank links, window.open) name it as their opener.
// Page actions report the tabs their tab opened since the action started.
let tabsCreated = 0;
const openedTabs = [];          // { tabId, openerTabId, seq, createdAt, inherited } for tabs with an opener
const actionStarts = new Map(); // tabId -> tabsCreated when its last page action started
const linkFallbackTabs = new Set(); // tabs opened by openBlockedLink
browser.tabs.onCreated.addListener(tab => {
  tabsCreated++;
  if (tab.openerTabId != null) {
    const entry = { tabId: tab.id, openerTabId: tab.openerTabId, seq: tabsCreated,
      createdAt: Date.now(), inherited: false };
    openedTabs.push(entry);
    inheritAgentTab(entry);
    // The opener's session value may still be loading during browser startup.
    agentTabsRestored.then(() => inheritAgentTab(entry));
    if (!userOpenedTab(entry) && agentTouched(tab.openerTabId)) keepOpenedTabInBackground(tab);
  }
});
browser.tabs.onRemoved.addListener(tabId => {
  actionStarts.delete(tabId);
  linkFallbackTabs.delete(tabId);
  seenTabs.delete(tabId);
  tabSpaces.delete(tabId);
  agentTabs.delete(tabId);
  agentTabOwners.delete(tabId);
  trustedTabInput.delete(tabId);
  ownershipAgentInput.delete(tabId);
  agentTouches.delete(tabId);
  agentTabUsedAt.delete(tabId);
  revertActivation.delete(tabId);
  trustedShownTabs.delete(tabId);
  for (const record of agentWindows) {
    record.windowCopies?.delete(tabId);
    record.syncedCopies.delete(tabId);
  }
  for (let i = openedTabs.length - 1; i >= 0; i--) {
    if (openedTabs[i].tabId === tabId || openedTabs[i].openerTabId === tabId) openedTabs.splice(i, 1);
  }
});

// == Shared browser (docs/api-reference.md#shared-browser) ==
// The user and the agent use this browser at the same time: agent work never takes the user's
// focus, and it backs off from a tab the user is using.

// Tabs created by a client or inherited from its opener; getTabs reports ownership per client.
// Existing compatibility guards allow these to close without the user's approval. They live in this background page, so a bridge restart keeps them, and
// each is also stored as a session tab value (#376), which Firefox keeps across an extension
// reload and a browser restart that restores the tab: restoreAgentTabs reads them back when this
// script loads. Only this extension reads or writes its tab values, not pages or other
// extensions, so a page cannot make its tab the agent's. Without browser.sessions (older Gecko,
// the tests' mocks) ownership is in memory only, and a reload or restart forgets it.
const agentTabs = new Set();
const AGENT_TAB_KEY = 'kitsune.owned';
// Global membership is for cleanup; write permissions always compare the requesting owner.
// A missing owner is legacy ownership, never ownership of a named MCP client.
const agentTabOwners = new Map();
const validOwnerId = owner => typeof owner === 'string' && /^[A-Za-z0-9_.:-]{1,64}$/.test(owner);
const isOwnershipValue = value => value?.v === 1 || (value?.v === 2 && validOwnerId(value.owner));
function ownAgentTab(tabId, ownerId = null) {
  // Repeated bookkeeping cannot make a session grant persistent or native-input eligible.
  if (handoffs.has(tabId)) return;
  if (!dialogAgentTab(tabId)) tellDialogAgentTab(tabId, true);
  agentTabs.add(tabId);
  agentTabOwners.set(tabId, validOwnerId(ownerId) ? ownerId : null);
  const value = agentTabOwners.get(tabId) == null ? { v: 1 } : { v: 2, owner: ownerId };
  browser.sessions?.setTabValue?.(tabId, AGENT_TAB_KEY, value).catch(() => {});
}
// The page's default for dialogs no policy answers (#555); a page that loads later asks (getDialogPolicy).
// A tab the user handed over is still the user's: its dialogs stay native.
const dialogAgentTab = tabId => agentTabs.has(tabId) && !handoffs.has(tabId);
function tellDialogAgentTab(tabId, agentTab) {
  Promise.resolve().then(() => browser.tabs.sendMessage(tabId, { action: 'setDialogAgentTab', agentTab }, TOP_FRAME))
    .catch(() => {});
}
const trustedTabInput = new Map(); // tabId -> trusted content event's timestamp, not message arrival
const USER_OPENED_TAB_WINDOW_MS = 1000;
const userOpenedTab = (entry, at = trustedTabInput.get(entry.openerTabId)) => {
  if (at != null && entry.createdAt >= at && entry.createdAt - at <= USER_OPENED_TAB_WINDOW_MS) {
    entry.userOpened = true;
  }
  return !!entry.userOpened;
};
function inheritAgentTab(entry) {
  if (!openedTabs.includes(entry) || userOpenedTab(entry) || !agentTabs.has(entry.openerTabId)) return;
  const ownerId = agentTabOwners.get(entry.openerTabId);
  if (agentTabs.has(entry.tabId) && (!entry.inherited || agentTabOwners.get(entry.tabId) === ownerId)) return;
  if (!entry.inherited) noteTabUse(entry.tabId);
  entry.inherited = true;
  ownAgentTab(entry.tabId, ownerId);
  for (const child of openedTabs.filter(t => t.openerTabId === entry.tabId)) inheritAgentTab(child);
}
function disownInheritedTabs(tabId) {
  for (const entry of openedTabs.filter(t => t.openerTabId === tabId && t.inherited)) {
    entry.inherited = false;
    disownAgentTab(entry.tabId);
    disownInheritedTabs(entry.tabId);
  }
}
function noteTrustedTabInput(tabId, at) {
  if (!Number.isFinite(at) || at > Date.now()) return;
  trustedTabInput.set(tabId, Math.max(trustedTabInput.get(tabId) ?? -Infinity, at));
  // Content messages and tabs.onCreated can arrive in either order. Only inherited ownership
  // is revoked: an explicit newTab/duplicate/window command still belongs to its caller.
  // Latch even while restoration is pending, before a newer timestamp replaces this event.
  for (const entry of openedTabs.filter(t => t.openerTabId === tabId && userOpenedTab(t, at))) {
    if (!entry.inherited) continue;
    entry.inherited = false;
    disownAgentTab(entry.tabId);
    disownInheritedTabs(entry.tabId);
  }
}
// Tab-wide exclusions for OS input announced by the bridge. Coordinate-based input can
// land in a child frame that has never received a command, so these windows cover the whole tab.
// Child-frame activity uses the same exclusions; top-frame activity keeps its local guards.
const ownershipAgentInput = new Map(); // tabId -> { click?: { at, until, modifiers }, keys?: { at, until } }
function rememberOwnershipInput(tabId, kind, at, ms, modifiers = []) {
  const windows = ownershipAgentInput.get(tabId) || {};
  windows[kind] = { at, until: at + ms, modifiers: new Set(Array.isArray(modifiers) ? modifiers : []) };
  ownershipAgentInput.set(tabId, windows);
}
function isOwnershipAgentInput(tabId, msg) {
  const windows = ownershipAgentInput.get(tabId);
  const during = span => span && msg.at >= span.at && msg.at < span.until;
  return (during(windows?.click) && (/^(mouse|pointer|touch)/.test(msg.type) ||
      (msg.type === 'keydown' && windows.click.modifiers.has(msg.modifier)))) ||
    (during(windows?.keys) && /^(key|paste|input|beforeinput|composition)/.test(msg.type));
}
async function prepareOwnershipKeys(params) {
  const tabId = params.tabId || await getActiveTabId();
  const at = Date.now();
  const result = await forwardToContent('agentInput', { ...params, tabId });
  const revoked = tabAdmissionError(params);
  if (revoked) return revoked;
  if (result?.ok === true) {
    rememberOwnershipInput(tabId, 'keys', at, Math.min(Math.max(Number(params.ms) || 0, 0), 60000));
  }
  return result;
}
// For a tab that stays open and goes back to the user.
function disownAgentTab(tabId) {
  if (dialogAgentTab(tabId)) tellDialogAgentTab(tabId, false);
  agentTabs.delete(tabId);
  agentTabOwners.delete(tabId);
  browser.sessions?.removeTabValue?.(tabId, AGENT_TAB_KEY).catch(() => {});
}
// == Launch identity, the seen-tab registry and cross-space enumeration ==
// Firefox tab ids restart at low numbers every browser session, so an id kept across a restart can
// name a different tab. LAUNCH identifies this background page's browser session; a listing
// carries it, and an id the background has not seen since it loaded is unknown rather than closed.
// Zen makes the second half worse: tabs.query lists the active space only, so absence from it is
// evidence of nothing, and a tab moved to another space must stay reachable by id.
const LAUNCH = (() => {
  try {
    return crypto.randomUUID().slice(0, 8);
  } catch {
    return Date.now().toString(16).slice(-8);
  }
})();
const seenTabs = new Set();
const TAB_HORIZON_KEY = 'tabIdHorizon';
const TAB_ID_PROBE_MARGIN = 25;
const TAB_PROBE_CHUNK = 50;
let tabHorizon = 0;
// The horizon only grows, so one write per new maximum is a handful per session and needs no timer.
function persistHorizon() {
  try {
    browser.storage?.local?.set?.({ [TAB_HORIZON_KEY]: tabHorizon })?.catch?.(() => {});
  } catch {}
}
function noteTab(tab) {
  const id = tab?.id;
  if (!Number.isSafeInteger(id)) return tab;
  seenTabs.add(id);
  if (id > tabHorizon) {
    tabHorizon = id;
    persistHorizon();
  }
  return tab;
}
function noteTabs(tabs) {
  for (const tab of tabs || []) noteTab(tab);
  return tabs;
}
const horizonReady = (async () => {
  try {
    const stored = await browser.storage?.local?.get?.(TAB_HORIZON_KEY);
    const storedHorizon = Number(stored?.[TAB_HORIZON_KEY]);
    if (Number.isSafeInteger(storedHorizon) && storedHorizon > tabHorizon) tabHorizon = storedHorizon;
  } catch {}
})();
// { tab } | { closed: true } | { error }. Only Gecko's "Invalid tab ID" proves closure: a
// private-window tab, an extension reload in flight and a slow browser all reject too.
async function tabExists(tabId) {
  if (!Number.isSafeInteger(tabId) || tabId <= 0) return { closed: true };
  try {
    return { tab: noteTab(await browser.tabs.get(tabId)) };
  } catch (e) {
    const message = String(e?.message ?? e);
    if (/invalid tab id/i.test(message)) {
      seenTabs.delete(tabId);
      return { closed: true };
    }
    return { error: message };
  }
}
// Tabs in other Zen spaces are real, id-addressable tabs that query never lists, so the only way
// to enumerate them is to ask for ids. Bounded by the highest id this profile has ever shown.
async function probeTabs(already = new Set()) {
  await horizonReady;
  const limit = tabHorizon + TAB_ID_PROBE_MARGIN;
  const ids = [];
  for (let id = 1; id <= limit; id++) if (!already.has(id)) ids.push(id);
  const found = [];
  for (let start = 0; start < ids.length; start += TAB_PROBE_CHUNK) {
    const chunk = ids.slice(start, start + TAB_PROBE_CHUNK);
    const settled = await Promise.allSettled(chunk.map(id => browser.tabs.get(id)));
    for (const entry of settled) {
      if (entry.status === 'fulfilled' && entry.value) found.push(noteTab(entry.value));
    }
  }
  return found;
}
// Every tab the background can name, hidden ones included. probe is opt-in: it costs one tabs.get
// per id the profile has ever used, so listings and cleanup ask for it, ordinary writes do not.
async function allTabs({ probe = false } = {}) {
  let visible = [];
  try {
    visible = noteTabs(await browser.tabs.query({}));
  } catch {
    visible = [];
  }
  if (!probe) return visible;
  const hidden = await probeTabs(new Set(visible.map(tab => tab.id))).catch(() => []);
  return [...visible, ...hidden.filter(tab => !visible.some(v => v.id === tab.id))];
}
// Window-wide decisions (close/focus/resize) must count tabs the user has in other spaces: query
// lists the active one only, and closing a window closes the rest too.
async function windowTabs(windowId) {
  if (!Number.isSafeInteger(windowId) || windowId <= 0) return [];
  const all = await allTabs({ probe: true });
  return all.filter(tab => tab.windowId === windowId);
}
async function restoreAgentTabs() {
  if (!browser.sessions?.getTabValue) return;
  const tabs = await allTabs({ probe: true });
  await Promise.all(tabs.map(async tab => {
    const value = await browser.sessions.getTabValue(tab.id, AGENT_TAB_KEY).catch(() => undefined);
    if (isOwnershipValue(value) && !agentTabs.has(tab.id)) {
      agentTabs.add(tab.id);
      agentTabOwners.set(tab.id, value.v === 2 ? value.owner : null);
    }
  }));
}
// Bridge commands wait for it, so none counts a restored agent tab as the user's. Tabs the
// agent opens meanwhile are added at once; a tab closed meanwhile has no value to read.
const agentTabsRestored = restoreAgentTabs().catch(() => {});
// The popup's stop control: while paused, no agent tab opens. Stored, so it survives a reload.
const AGENT_PAUSED_KEY = 'agentPaused';
let agentPaused = false;
(async () => {
  try {
    agentPaused = (await browser.storage?.local?.get?.(AGENT_PAUSED_KEY))?.[AGENT_PAUSED_KEY] === true;
  } catch {}
})();
browser.storage?.onChanged?.addListener((changes, area) => {
  if (area === 'local' && changes[AGENT_PAUSED_KEY]) agentPaused = changes[AGENT_PAUSED_KEY].newValue === true;
});
// Firefox gives a tab the user duplicates the values of its original, and a closed tab the user
// reopens its own values back. Such a tab is the user's, so its value goes before a reload could
// count it as the agent's. A reopened tab has its values when tabs.onCreated reports it, a
// duplicate once it starts loading (tabs.onUpdated). Waiting for the restore keeps the tabs a
// browser restart restored, which restoreAgentTabs has read by then; one restored after it was
// read loses its value and counts as the user's. The agent's own duplicate may get the copy
// before markAgentTab runs, so ownership is checked again after each step, and written again if
// it came meanwhile.
async function dropCopiedOwnership(tabId) {
  if (!browser.sessions?.getTabValue || agentTabs.has(tabId)) return;
  await agentTabsRestored;
  const value = await browser.sessions.getTabValue(tabId, AGENT_TAB_KEY).catch(() => undefined);
  if (!isOwnershipValue(value) || agentTabs.has(tabId)) return;
  await browser.sessions.removeTabValue?.(tabId, AGENT_TAB_KEY).catch(() => {});
  if (agentTabs.has(tabId)) ownAgentTab(tabId, agentTabOwners.get(tabId));
}
browser.tabs.onCreated.addListener(tab => dropCopiedOwnership(tab.id));
// tabId -> { running, until }: agent commands on the tab now, and the grace for keeping its
// popups in the background and recognizing agent navigation (not an ownership deadline).
const agentTouches = new Map();
const AGENT_EFFECT_GRACE_MS = 2000;
const agentTouched = tabId => {
  const touch = agentTouches.get(tabId);
  return !!touch && (touch.running > 0 || Date.now() < touch.until);
};
function touchStart(tabId) {
  const touch = agentTouches.get(tabId) || { running: 0, until: 0 };
  touch.running++;
  agentTouches.set(tabId, touch);
  noteTabUse(tabId);
}
function touchEnd(tabId) {
  const touch = agentTouches.get(tabId);
  if (!touch) return;
  touch.running = Math.max(0, touch.running - 1);
  touch.until = Date.now() + AGENT_EFFECT_GRACE_MS;
  noteTabUse(tabId);
}
function markAgentTab(tabId, ownerId = null) {
  const entry = openedTabs.find(t => t.tabId === tabId);
  if (entry) entry.inherited = false;
  ownAgentTab(tabId, ownerId);
  for (const child of openedTabs.filter(t => t.openerTabId === tabId)) inheritAgentTab(child);
  noteTabUse(tabId);
  const load = tabLoads.get(tabId);
  if (load) load.agent = true;
  if (!agentTouches.has(tabId)) agentTouches.set(tabId, { running: 0, until: Date.now() + AGENT_EFFECT_GRACE_MS });
}

// Explicit handoffs are session-scoped and deliberately never written to browser.sessions.
// Children opened by an agent remain ordinary owned tabs; only the handed-off original returns.
let handoffTransportEpoch = 0;
const handoffSessions = new Map();
const handoffs = new Map();
// A request's phase: 'browser' (the popup asks; after HANDOFF_BROWSER_MS, the client), 'client' (its
// confirm token approves it), 'both' (the popup and the client's prompt ask at once, #494), 'approving'.
const handoffRequests = new Map();
const popupAsks = request => request.phase === 'browser' || request.phase === 'both';
const HANDOFF_BROWSER_MS = 30000;
const HANDOFF_TOKEN_MS = 120000;
const handoffHint = 'Work in a tab of your own (browser_tabs action=new), or ask again with browser_tabs action=request.';
const ownsTab = (tabId, ownerId, sessionId) => agentTabs.has(tabId) &&
  agentTabOwners.get(tabId) === (ownerId ?? null) &&
  (!handoffs.has(tabId) || handoffs.get(tabId).sessionId === sessionId);
function handoffError(decision = 'cancelled') {
  return { error: 'The tab was not handed off', code: 'needs_user', retryable: false,
    state: { reason: 'approval', detail: 'tab_handoff', decision }, hint: handoffHint };
}
// ── Terminal sign-ins (#717) ──
// The sign-ins a user can type into `kitsune login <code>`, as the bridge lists them for the toolbar
// popup: [{ code, origin, client, tabId, expires }], expires in ms since the epoch. The popup shows
// each with its command and can decline it. Nothing the user types in the terminal comes here.
let signInRequests = [];
let signInExpiry = null;
const pendingSignIns = () => signInRequests.filter(request => request.expires > Date.now());
function setSignInRequests(requests) {
  signInRequests = Array.isArray(requests) ? requests : [];
  clearTimeout(signInExpiry);
  // The bridge sends no message when a request expires: count again then.
  const next = Math.min(...pendingSignIns().map(request => request.expires));
  signInExpiry = Number.isFinite(next)
    ? setTimeout(() => setSignInRequests(pendingSignIns()), next - Date.now() + 50) : null;
  handoffBadge();
}
function declineSignIn(code) {
  if (!pendingSignIns().some(request => request.code === code)) return { ok: false };
  setSignInRequests(signInRequests.filter(request => request.code !== code));
  if (ws && ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify({ type: 'signInDecline', code }));
  return { ok: true };
}

function handoffBadge() {
  const count = [...handoffRequests.values()].filter(popupAsks).length +
    [...toolApprovalRequests.values()].filter(toolPopupAsks).length + pendingSignIns().length;
  browser.browserAction?.setBadgeText({ text: count ? String(count) : '' });
}
function finishHandoff(request, result, keep = false) {
  clearTimeout(request.timer);
  if (!keep) handoffRequests.delete(request.id);
  request.resolve?.(result);
  request.resolve = null;
  handoffBadge();
  return result;
}
function invalidateHandoff(tabId) {
  for (const request of handoffRequests.values()) {
    if (request.tabId === tabId) finishHandoff(request, handoffError());
  }
}
function takeBackHandoff(tabId) {
  invalidateHandoff(tabId);
  if (handoffs.has(tabId)) {
    // Synchronous permission revocation, with no browser activation or navigation.
    disownAgentTab(tabId);
    handoffs.delete(tabId);
    trustedShownTabs.delete(tabId);
  }
  return { ok: true };
}
function endHandoffSession(sessionId) {
  handoffSessions.delete(sessionId);
  for (const request of handoffRequests.values()) {
    if (request.sessionId === sessionId) finishHandoff(request, handoffError());
  }
  for (const [tabId, grant] of handoffs) if (grant.sessionId === sessionId) takeBackHandoff(tabId);
  return { ok: true };
}
function clearHandoffs() {
  handoffTransportEpoch++;
  for (const sessionId of handoffSessions.keys()) endHandoffSession(sessionId);
}
async function approveHandoff(request) {
  // Claim the answer before storage yields: neither another answer nor the 30s fallback
  // may settle this request while approval is in progress.
  if (!['browser', 'client', 'both'].includes(request.phase)) return handoffError();
  request.phase = 'approving';
  clearTimeout(request.timer);
  handoffBadge();
  const valid = () => request.phase === 'approving' && handoffRequests.get(request.id) === request &&
    handoffSessions.has(request.sessionId) && !agentTabs.has(request.tabId);
  if (!valid()) return finishHandoff(request, handoffError());
  // A user duplicate can still carry its opener's persistent value while copied-ownership
  // cleanup is pending. Never let that value turn an ephemeral grant into a restart grant.
  try {
    await browser.sessions?.removeTabValue?.(request.tabId, AGENT_TAB_KEY);
  } catch {
    return finishHandoff(request, handoffError());
  }
  // Approving is the user's decision to let the agent act in the tab: a draft they left focused
  // there (a half-filled form they hand over) must not refuse what they approved (#456).
  await releaseUserDrafts(request.tabId);
  if (!valid()) {
    return finishHandoff(request, handoffError());
  }
  handoffs.set(request.tabId, request);
  agentTabs.add(request.tabId);
  agentTabOwners.set(request.tabId, request.ownerId);
  noteTabUse(request.tabId);
  // Invalidate competing approvals before they can steal this tab.
  finishHandoff(request, { ok: true, tabId: request.tabId, owned: true });
  invalidateHandoff(request.tabId);
  return { ok: true, tabId: request.tabId, owned: true };
}
// The client's turn (phase 'client'): the result hands it the confirm token, which approves the request
// until HANDOFF_TOKEN_MS.
function handoffHeld(request) {
  request.phase = 'client';
  return { error: 'Tab handoff needs approval', code: 'needs_user', retryable: false,
    state: { reason: 'approval', detail: 'tab_handoff', action: 'requestTab', tabId: request.tabId,
      title: request.title, url: request.url, message: `${request.clientName} requests this tab: ${request.reason}`,
      confirmToken: request.id, expiresInSeconds: HANDOFF_TOKEN_MS / 1000, approval: 'token',
      ...(request.together ? { together: true } : {}) },
    hint: 'Ask the user, then repeat the identical request with confirm_token; otherwise work in your own tab.' };
}
function handoffFallback(request) {
  if (handoffRequests.get(request.id) !== request || request.phase !== 'browser') return;
  finishHandoff(request, handoffHeld(request), true);
  request.timer = setTimeout(() => finishHandoff(request, handoffError()), HANDOFF_TOKEN_MS);
}
async function requestTab(params) {
  const session = handoffSessions.get(params.sessionId);
  if (!session || session.ownerId !== params.ownerId) return handoffError();
  if (!Number.isSafeInteger(params.tabId) || typeof params.reason !== 'string' ||
      !params.reason.trim() || params.reason.length > 1000) {
    return { error: 'request requires tab_id and a reason of 1–1000 characters', code: 'invalid_argument' };
  }
  const load = tabLoads.get(params.tabId);
  const tab = await browser.tabs.get(params.tabId).catch(() => null);
  if (tabLoads.get(params.tabId) !== load) return handoffError();
  if (!tab || handoffSessions.get(params.sessionId) !== session) return handoffError();
  if (params.confirmToken) {
    const request = handoffRequests.get(params.confirmToken);
    if (!request || !['client', 'both'].includes(request.phase) || request.sessionId !== params.sessionId ||
        request.ownerId !== params.ownerId || request.tabId !== params.tabId || request.reason !== params.reason ||
        request.url !== tab.url) return handoffError();
    if (params.wait === true) {
      // The MCP server waits for the popup's answer to a request it asks about too (together): the popup
      // asks from now on, so no answer comes before it is waited for.
      if (!request.together || request.phase !== 'client') return handoffError();
      request.phase = 'both';
      handoffBadge();
      return new Promise(resolve => { request.resolve = resolve; });
    }
    // The user declined or dismissed the client's prompt: the popup stops asking too.
    if (params.decision != null) {
      return finishHandoff(request, handoffError(params.decision === 'declined' ? 'declined' : 'cancelled'));
    }
    return approveHandoff(request);
  }
  if (ownsTab(tab.id, params.ownerId, params.sessionId)) return { ok: true, tabId: tab.id, owned: true };
  if (agentTabs.has(tab.id)) return tabError('Another client or session owns this tab', 'user_tab_read_only',
    { tabId: tab.id, action: 'requestTab' }, false);
  if (handoffRequests.size >= 64 || tab.status === 'loading') return handoffError();
  // One outstanding request per session/tab; a repeated call cannot leave invisible stale prompts.
  for (const request of handoffRequests.values()) {
    if (request.tabId === tab.id && request.sessionId === params.sessionId) finishHandoff(request, handoffError());
  }
  const request = { id: crypto.randomUUID(), sessionId: params.sessionId, ownerId: params.ownerId,
    clientName: session.clientName, tabId: tab.id, title: tab.title || '', url: tab.url,
    reason: params.reason, phase: 'browser', together: params.together === true };
  handoffRequests.set(request.id, request);
  // A client that asks the user itself gets the token at once, then waits for the popup's answer (#494).
  if (request.together) {
    const held = handoffHeld(request);
    request.timer = setTimeout(() => finishHandoff(request, handoffError()), HANDOFF_TOKEN_MS);
    return held;
  }
  return new Promise(resolve => {
    request.resolve = resolve;
    request.timer = setTimeout(() => handoffFallback(request), HANDOFF_BROWSER_MS);
    handoffBadge();
  });
}
function handoffPopup() {
  const publicRecord = r => ({ id: r.id, tabId: r.tabId, clientName: r.clientName,
    title: r.title, url: r.url, reason: r.reason });
  return { requests: [...handoffRequests.values()].filter(popupAsks).map(publicRecord),
    tabs: [...handoffs.values()].map(publicRecord) };
}
function handoffDecision(id, decision) {
  const request = handoffRequests.get(id);
  if (!request || !popupAsks(request)) return handoffError();
  return decision === 'approve' ? approveHandoff(request) : finishHandoff(request, handoffError('declined'));
}

// == Per-tool approvals (#525, tool-approvals.js) ==
// The bridge asks before a tool the user marked in the options page runs. A request's phase, as for
// handoffs: 'browser' (the popup asks while the bridge waits), 'client' (the MCP server holds the
// token and asks in its client's prompt), 'both' (both ask; the first answer counts, #494).
// Allow once covers that MCP call, Allow for this session the client's later calls too (the bridge
// keeps both).
const toolApprovalRequests = new Map();
const toolPopupAsks = request => request.phase === 'browser' || request.phase === 'both';
const TOOL_APPROVAL_TOKEN_MS = 120000;
const TOOL_NAME = /^browser_[a-z0-9_]{1,64}$/;
function toolApprovalError(tool, decision = 'cancelled') {
  return { error: `${tool} was not allowed`, code: 'needs_user', retryable: false,
    state: { reason: 'approval', detail: 'tool_approval', tool, decision },
    hint: 'Nothing ran: the user did not allow this tool. Do not repeat it; ask the user what to do instead.' };
}
function finishToolApproval(request, result) {
  clearTimeout(request.timer);
  toolApprovalRequests.delete(request.id);
  request.resolve?.(result);
  request.resolve = null;
  handoffBadge();
  return result;
}
function decideToolApproval(request, decision) {
  if (decision === 'once' || decision === 'session') {
    return finishToolApproval(request, { ok: true, tool: request.tool, scope: decision });
  }
  return finishToolApproval(request, toolApprovalError(request.tool, decision === 'declined' ? 'declined' : 'cancelled'));
}
function toolApproval(params) {
  const tool = params.tool;
  if (typeof tool !== 'string' || !TOOL_NAME.test(tool)) {
    return { error: 'tool must be a tool name', code: 'invalid_argument', retryable: false };
  }
  if (params.confirmToken) {
    const request = toolApprovalRequests.get(params.confirmToken);
    if (!request || request.tool !== tool || request.clientId !== (params.clientId ?? null) ||
        !['client', 'both'].includes(request.phase)) return toolApprovalError(tool);
    if (params.wait === true) {
      // The MCP server waits for the popup's answer while its client's prompt asks too.
      if (request.phase !== 'client') return toolApprovalError(tool);
      request.phase = 'both';
      handoffBadge();
      return new Promise(resolve => { request.resolve = resolve; });
    }
    return decideToolApproval(request, params.decision);
  }
  if (toolApprovalRequests.size >= 64) return toolApprovalError(tool);
  const request = { id: crypto.randomUUID(), tool, clientId: params.clientId ?? null,
    clientName: String(params.clientName || 'An agent').slice(0, 200), summary: String(params.summary || '').slice(0, 500),
    phase: 'browser' };
  toolApprovalRequests.set(request.id, request);
  if (params.together === true) {
    request.phase = 'client';
    request.timer = setTimeout(() => finishToolApproval(request, toolApprovalError(tool)), TOOL_APPROVAL_TOKEN_MS);
    return { error: `${tool} needs the user's approval`, code: 'needs_user', retryable: false,
      state: { reason: 'approval', detail: 'tool_approval', tool, confirmToken: request.id,
        expiresInSeconds: TOOL_APPROVAL_TOKEN_MS / 1000, approval: 'token', together: true },
      hint: 'The MCP server asks the user.' };
  }
  const ms = Number.isFinite(params.timeoutMs) ? Math.min(params.timeoutMs, TOOL_APPROVAL_TOKEN_MS) : TOOL_APPROVAL_TOKEN_MS;
  return new Promise(resolve => {
    request.resolve = resolve;
    request.timer = setTimeout(() => finishToolApproval(request, toolApprovalError(tool)), ms);
    handoffBadge();
  });
}
function toolApprovalPopup() {
  return [...toolApprovalRequests.values()].filter(toolPopupAsks)
    .map(r => ({ id: r.id, tool: r.tool, clientName: r.clientName, summary: r.summary }));
}
function toolApprovalDecision(id, decision) {
  const request = toolApprovalRequests.get(id);
  if (!request || !toolPopupAsks(request)) return toolApprovalError('the tool');
  return decideToolApproval(request, decision === 'decline' ? 'declined' : decision);
}
function clearToolApprovals() {
  for (const request of toolApprovalRequests.values()) finishToolApproval(request, toolApprovalError(request.tool));
}
async function sendApprovalTools() {
  const tools = await approvalTools();
  if (ws && ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify({ type: 'approvals', tools }));
}
browser.storage?.onChanged?.addListener((changes, area) => {
  if (area === 'local' && APPROVAL_TOOLS_KEY in changes) sendApprovalTools().catch(() => {});
});

// == Agent tab cleanup (docs/api-reference.md#agent-tab-cleanup) ==
// Agents that never close their tabs leave them piling up. The toolbar popup closes the agent's
// tabs at once, and a 5-minute default idle limit (storage.local agentTabIdleMinutes, set in the popup)
// closes those neither the agent nor the user used for that long. Pinned tabs stay: pinning is how
// the user keeps one. Use times live in memory, so after a reload a restored tab counts from then.
const AGENT_TAB_IDLE_KEY = 'agentTabIdleMinutes';
const IDLE_SWEEP_ALARM = 'kitsune.agentTabIdleSweep';
const agentTabUsedAt = new Map(); // tabId -> when the agent last acted on it or a window showed it
const backgroundLoadedAt = Date.now();
function noteTabUse(tabId) {
  agentTabUsedAt.set(tabId, Date.now());
}
browser.tabs.onActivated?.addListener(({ tabId }) => noteTabUse(tabId));

// A handed-off tab stays the user's: cleanup neither counts nor closes it (#441).
const cleanableAgentTab = tab => agentTabs.has(tab.id) && !handoffs.has(tab.id) && !tab.pinned;

// idleMs 0 closes every unpinned agent tab; otherwise only those idle that long that are not
// shown, playing sound or in use by an agent command.
async function closeAgentTabs({ idleMs = 0 } = {}) {
  await agentTabsRestored;
  const now = Date.now();
  const idle = tab => !tab.active && !tab.audible && !agentTouched(tab.id)
    && now - (agentTabUsedAt.get(tab.id) ?? backgroundLoadedAt) >= idleMs;
  // Zen keeps other-space tabs out of query; an agent tab the user moved must still be cleanable.
  const ids = (await allTabs({ probe: true }))
    .filter(tab => cleanableAgentTab(tab) && (!idleMs || idle(tab)))
    .map(tab => tab.id);
  const results = await Promise.allSettled(ids.map(async id => {
    // An automatic sweep must not close a just-backgrounded draft or recent input.
    // idleMs=0 is the user's explicit popup cleanup, not an agent command.
    if (idleMs && await userActivity(id)) return false;
    if (!agentTabs.has(id) || handoffs.has(id)) return false;
    await browser.tabs.remove(id);
    return true;
  }));
  return { closed: results.filter(r => r.status === 'fulfilled' && r.value).length };
}

async function agentTabCount() {
  await agentTabsRestored;
  const tabs = await allTabs({ probe: true });
  return { count: tabs.filter(cleanableAgentTab).length };
}

async function sweepIdleAgentTabs() {
  const stored = await browser.storage.local.get(AGENT_TAB_IDLE_KEY).catch(() => ({}));
  const minutes = Number(stored[AGENT_TAB_IDLE_KEY] ?? 5);
  return minutes > 0 ? await closeAgentTabs({ idleMs: minutes * 60000 }) : { closed: 0 };
}
browser.alarms?.create(IDLE_SWEEP_ALARM, { periodInMinutes: 1 });
browser.alarms?.onAlarm.addListener(alarm => {
  if (alarm.name === IDLE_SWEEP_ALARM) sweepIdleAgentTabs().catch(() => {});
});

// Firefox shows a tab a page opens (target=_blank, window.open) at once. When an agent action
// opened it, the tab the user saw is shown again right away, and a popup window gives the
// window focus back; both flicker for a moment.
const OPENED_TAB_REVERT_MS = 2000;
const revertActivation = new Map(); // agent-opened tabId -> deadline for undoing its activation
const lastActivation = new Map();   // windowId -> { tabId, previousTabId }
const revertFocus = new Map();      // agent popup windowId -> deadline for undoing its focus
let focusedWindowId = null, previousFocusedWindowId = null;
const windowFocusOrder = [];        // windowIds by focus, most recent last (lastFocusedWindowId)
browser.windows?.getLastFocused?.().then(w => {
  focusedWindowId ??= w.focused ? w.id : browser.windows.WINDOW_ID_NONE;
  if (!windowFocusOrder.includes(w.id)) windowFocusOrder.unshift(w.id);
}, () => {});
function keepOpenedTabInBackground(tab) {
  const deadline = Date.now() + OPENED_TAB_REVERT_MS;
  revertActivation.set(tab.id, deadline);
  const last = lastActivation.get(tab.windowId);
  if (tab.active && last?.tabId === tab.id) undoActivation(tab.id, last.previousTabId);
  browser.tabs.get(tab.openerTabId).then(opener => {
    if (opener.windowId === tab.windowId) return;
    revertFocus.set(tab.windowId, deadline);
    if (focusedWindowId === tab.windowId) undoFocus(tab.windowId, previousFocusedWindowId);
  }, () => {});
}
function undoActivation(tabId, previousTabId) {
  const deadline = revertActivation.get(tabId);
  revertActivation.delete(tabId);
  if (deadline >= Date.now() && previousTabId != null && previousTabId !== tabId) {
    browser.tabs.update(previousTabId, { active: true }).catch(() => {});
  }
}
function undoFocus(windowId, previousWindowId) {
  const deadline = revertFocus.get(windowId);
  revertFocus.delete(windowId);
  // Without a previously focused browser window the user was in another app; nothing to give back.
  if (deadline >= Date.now() && previousWindowId != null && previousWindowId !== browser.windows.WINDOW_ID_NONE) {
    browser.windows.update(previousWindowId, { focused: true }).catch(() => {});
  }
}
browser.tabs.onActivated?.addListener(({ tabId, previousTabId, windowId }) => {
  lastActivation.set(windowId, { tabId, previousTabId });
  if (revertActivation.has(tabId)) undoActivation(tabId, previousTabId);
});
browser.windows?.onFocusChanged?.addListener(windowId => {
  [previousFocusedWindowId, focusedWindowId] = [focusedWindowId, windowId];
  if (windowId !== browser.windows.WINDOW_ID_NONE) {
    if (windowFocusOrder.includes(windowId)) windowFocusOrder.splice(windowFocusOrder.indexOf(windowId), 1);
    windowFocusOrder.push(windowId);
  }
  if (revertFocus.has(windowId)) undoFocus(windowId, previousFocusedWindowId);
  const agentWindow = agentWindowRecord(windowId);
  if (agentWindow?.focusWindowId != null && Date.now() < agentWindow.until) {
    browser.windows.update(agentWindow.focusWindowId, { focused: true }).catch(() => {});
  }
});
browser.windows?.onRemoved?.addListener(windowId => {
  if (windowFocusOrder.includes(windowId)) windowFocusOrder.splice(windowFocusOrder.indexOf(windowId), 1);
  revertFocus.delete(windowId);
  lastActivation.delete(windowId);
  const agentWindow = agentWindowRecord(windowId);
  if (agentWindow) agentWindows.delete(agentWindow);
});

// Agent windows (docs/api-reference.md#agent-windows): only an explicit createWindow or detachTab
// creates a window; all other agent work stays in background tabs of the user's window.
// Firefox may focus a new window despite focused: false (Zen does), so the window the user had
// focused gets the focus back right away, and again if the browser focuses the new window within
// AGENT_WINDOW_SYNC_MS; the new window can flicker for a moment.
// Zen's window sync mirrors tabs between windows: the new window gets a lazy copy of each user
// tab, and the user's windows get a lazy copy of the agent window's tab, which shows the agent's
// page once the agent window closes. Closing a copy closes its original, so:
// - windowCopies: the browser's copies in a createWindow window (discarded when it opens), decided
//   once at creation. Never owned, so closeTab refuses them; closeWindow may close the window with
//   them, since removing a window closes no originals.
// - syncedCopies: tabs adopted as copies of the agent window's tab (owned, closed by closeWindow).
//   See isSyncedCopy; one goes back to the user when the user shows it, it starts a load the agent
//   did not start, or it reports user activity when closeWindow would close it.
const AGENT_WINDOW_SYNC_MS = 1500;
// { windowId (null until windows.create resolves), userWindowIds, urls, until, focusWindowId,
//   windowCopies (null for detachTab), syncedCopies, closing }
const agentWindows = new Set();
const agentWindowRecord = windowId => [...agentWindows].find(w => w.windowId === windowId);
const syncedCopyRecord = tabId => [...agentWindows].find(w => w.syncedCopies.has(tabId));
// Within AGENT_WINDOW_SYNC_MS of windows.create, in a window that existed before it, in the
// background, without an opener, discarded (a lazy tab that loads nothing), at about:blank (where
// Zen's copies start) or one of the agent window's URLs. A tab the user opens is shown, has an
// opener, or loads a page.
const isSyncedCopy = (tab, record) => Date.now() <= record.until && record.userWindowIds.has(tab.windowId)
  && !tab.active && tab.openerTabId == null && tab.discarded === true && record.urls.has(tab.url);
browser.tabs.onCreated.addListener(tab => {
  for (const record of agentWindows) {
    if (tab.windowId === record.windowId) {
      if (record.windowCopies && tab.discarded === true && Date.now() <= record.until) record.windowCopies.add(tab.id);
      return;
    }
    if (isSyncedCopy(tab, record)) {
      record.syncedCopies.add(tab.id);
      ownAgentTab(tab.id, record.ownerId);
      return;
    }
  }
});
function returnSyncedCopy(tabId) {
  const record = syncedCopyRecord(tabId);
  if (!record || record.closing || agentTouched(tabId)) return;
  record.syncedCopies.delete(tabId);
  disownAgentTab(tabId);
}
browser.tabs.onActivated?.addListener(({ tabId }) => returnSyncedCopy(tabId));

// windows.create for an explicit request; windowCopies: whether to record the browser's copies in it.
async function createAgentWindow(createData, urls, { windowCopies, ownerId = null, authorization }) {
  const [focused, windows] = await Promise.all([
    browser.windows.getLastFocused().catch(() => null), browser.windows.getAll().catch(() => [])]);
  const record = {
    ownerId, windowId: null, userWindowIds: new Set(windows.map(w => w.id)), urls: new Set(['about:blank', ...urls]),
    until: Date.now() + AGENT_WINDOW_SYNC_MS, focusWindowId: focused?.focused ? focused.id : null,
    windowCopies: windowCopies ? new Set() : null, syncedCopies: new Set(), closing: false,
  };
  agentWindows.add(record);
  let created;
  try {
    requireTabAdmission(authorization);
    created = await browser.windows.create({ ...createData, focused: false });
  } catch (e) {
    agentWindows.delete(record);
    throw e;
  }
  record.windowId = created.id;
  // Without a focused browser window the user was in another app; nothing to give back.
  if (record.focusWindowId != null) await browser.windows.update(record.focusWindowId, { focused: true }).catch(() => {});
  return { window: created, record };
}

// After closeWindow removed the agent window: its synced copies now show the agent's page.
async function closeSyncedCopies(record, grants) {
  for (const tabId of [...record.syncedCopies]) {
    const grant = grants.get(tabId);
    const busy = await userActivity(tabId);
    if (!agentTabs.has(tabId) || agentTabOwners.get(tabId) !== record.ownerId || handoffs.get(tabId) !== grant) continue;
    if (busy) {
      record.syncedCopies.delete(tabId);
      disownAgentTab(tabId);
      continue;
    }
    await browser.tabs.remove(tabId).catch(() => {});
  }
}

// Recent user activity on a tab (docs/api-reference.md#user-activity): agent writes and
// navigations on it, and view switches away from it, return user_active instead of acting.
// A navigation counts while the shown tab loads a document the agent did not start.
const USER_NAVIGATION_WINDOW_MS = 10000;
// Only frames that reported genuine input need querying. Document tokens prevent a replaced
// frame's focused element from being mistaken for the previous document's draft.
const frameUserInputs = new Map(); // tabId -> Map(frameId -> { at, type, documentToken })
// pageFocused: the top frame's content script answered that focus is in its page. A child frame
// that lost focus within its focused page then forgets its released draft (frame-input.js).
async function frameUserActivity(tabId, pageFocused = false) {
  const frames = frameUserInputs.get(tabId);
  for (const [frameId, input] of frames || []) {
    const sinceMs = Date.now() - input.at;
    if (sinceMs < 3000) return { reason: 'input', input: input.type, sinceMs, windowMs: 3000 };
    let timer;
    const page = await Promise.race([
      browser.tabs.sendMessage(tabId, { action: 'frameUserActivity', documentToken: input.documentToken,
        pageFocused }, { frameId }).catch(() => null),
      new Promise(resolve => { timer = setTimeout(resolve, 250, null); }),
    ]);
    clearTimeout(timer);
    if (frames.get(frameId) !== input) return await frameUserActivity(tabId, pageFocused);
    if (page?.active) return page.state;
    // A valid document can regain focus without another input event, just like the top
    // document. Keep querying it; only gone/replaced/unresponsive documents are forgotten.
    // Missing queries still get the bounded 3 s input pause, never an indefinite typing lock.
    if (page?.documentToken !== input.documentToken) frames.delete(frameId);
  }
  if (frames && !frames.size) frameUserInputs.delete(tabId);
  return null;
}

// Forgets the user's draft in the tab's top document and in each child frame that reported input
// (only those can hold one), so it no longer counts as typing; the next trusted keydown or paste
// in a field counts again. Queries wait at most 250 ms, as frameUserActivity's do.
async function releaseUserDrafts(tabId) {
  const frameIds = [TOP_FRAME.frameId, ...(frameUserInputs.get(tabId)?.keys() || [])];
  await Promise.all(frameIds.map(frameId => {
    let timer;
    return Promise.race([
      browser.tabs.sendMessage(tabId, { action: 'releaseUserDraft' }, { frameId }).catch(() => null),
      new Promise(resolve => { timer = setTimeout(resolve, 250, null); }),
    ]).finally(() => clearTimeout(timer));
  }));
}

async function userActivity(tabId) {
  const tab = await browser.tabs.get(tabId).catch(() => null);
  if (!tab) return null;
  const load = tabLoads.get(tabId);
  const sinceLoad = load ? Date.now() - load.at : Infinity;
  if (tab.active && tab.status === 'loading' && load && !load.complete && !load.agent
      && sinceLoad < USER_NAVIGATION_WINDOW_MS) {
    return { tabId, url: tab.url, reason: 'navigating', sinceMs: sinceLoad };
  }
  if (tab.discarded || isRestrictedUrl(tab.url)) return null;
  const page = await browser.tabs.sendMessage(tabId, { action: 'userActivity' }, TOP_FRAME).catch(() => null);
  const state = page?.active ? page.state : await frameUserActivity(tabId, page?.pageFocused === true);
  return state ? { tabId, url: tab.url, ...state } : null;
}

// The tab whose user activity an action must respect: switching the view or window focus leaves
// the tab the user sees; everything else acts on its own tab.
async function guardedTabId(action, params) {
  let windowId;
  if (action === 'switchTab') {
    const target = await browser.tabs.get(params.tabId).catch(() => null);
    if (!target || target.active) return null;
    windowId = target.windowId;
  } else if (action === 'focusWindow') {
    const focused = await browser.windows.getLastFocused().catch(() => null);
    if (!focused || focused.id === params.windowId) return null;
    windowId = focused.id;
  } else {
    return params.tabId;
  }
  return (await browser.tabs.query({ windowId, active: true }).catch(() => []))[0]?.id ?? null;
}

// What releases a typing pause, which waiting alone ends only after the idle limit (#456).
const USER_TYPING_HINT = 'The user has text in a focused field of this tab (state.field); nothing was done. ' +
  'It is released once the user gives the page no input for 10 s (state.windowMs; state.sinceMs have ' +
  'passed), leaves the field, or approves handing you the tab (browser_tabs action=request, for a tab you ' +
  'do not own). Retry after the remaining time, work in a tab you opened, or ask the user to leave the field.';
async function userActiveError(tabId, windowId = null) {
  const ids = new Set([tabId]);
  if (windowId != null) {
    for (const tab of await browser.tabs.query({ windowId })) ids.add(tab.id);
  }
  for (const id of ids) {
    const state = id != null && await userActivity(id);
    if (!state) continue;
    const error = tabError(`The user is using tab ${id}; nothing was done`, 'user_active', state);
    return state.reason === 'typing' ? { ...error, hint: USER_TYPING_HINT } : error;
  }
  return null;
}

// The longest pause a held click or a sustained hover asks for (content.js POINTER_MAX_MS).
const POINTER_PAUSE_MAX_MS = 10000;

browser.runtime.onMessage.addListener((msg, sender) => {
  // The toolbar popup: an extension page, not a tab's content script.
  const fromPopup = !sender.tab && sender.url === browser.runtime.getURL?.('popup/popup.html');
  if (fromPopup && sender.id === browser.runtime.id) {
    if (msg.action === 'popupStatus') return Promise.resolve({
      connected: ws?.readyState === WebSocket.OPEN, ...popupUsage });
    if (msg.action === 'handoffs') return Promise.resolve(handoffPopup());
    if (msg.action === 'handoffDecision') return Promise.resolve(handoffDecision(msg.id, msg.decision));
    if (msg.action === 'takeBackHandoff') return Promise.resolve(takeBackHandoff(msg.tabId));
    if (msg.action === 'toolApprovals') return Promise.resolve(toolApprovalPopup());
    if (msg.action === 'toolApprovalDecision') return Promise.resolve(toolApprovalDecision(msg.id, msg.decision));
    if (msg.action === 'agentPaused') return Promise.resolve({ paused: agentPaused });
    if (msg.action === 'setAgentPaused') return (async () => {
      agentPaused = msg.paused === true;
      try {
        await browser.storage?.local?.set?.({ [AGENT_PAUSED_KEY]: agentPaused });
      } catch {}
      // Stopping closes what the agent has open; resuming opens nothing.
      const closed = agentPaused ? (await closeAgentTabs({})).closed ?? 0 : 0;
      return { paused: agentPaused, closed };
    })();
    if (msg.action === 'signIns') return Promise.resolve(pendingSignIns());
    if (msg.action === 'signInDecline') return Promise.resolve(declineSignIn(msg.code));
  }
  if (fromPopup && msg.action === 'agentTabCount') return agentTabCount();
  if (fromPopup && msg.action === 'closeAgentTabs') return closeAgentTabs();
  if (msg.action === 'trustedTabInput' && Number.isInteger(sender.tab?.id) && sender.tab.id >= 0 &&
      sender.id === browser.runtime.id) {
    const userInput = Number.isFinite(msg.at) && msg.at <= Date.now() &&
      !isOwnershipAgentInput(sender.tab.id, msg);
    if (userInput) {
      noteTrustedTabInput(sender.tab.id, msg.at);
      if (Number.isInteger(sender.frameId) && sender.frameId > 0 && typeof msg.documentToken === 'string') {
        const frames = frameUserInputs.get(sender.tab.id) || new Map();
        const previous = frames.get(sender.frameId);
        if (!previous || msg.at >= previous.at) frames.set(sender.frameId,
          { at: msg.at, type: msg.type, documentToken: msg.documentToken });
        frameUserInputs.set(sender.tab.id, frames);
      }
    }
    return Promise.resolve({ userInput });
  }
  if (msg.action === 'getDialogPolicy') {
    const tabId = sender.tab?.id;
    if (tabId != null && sender.frameId === 0) tabDocuments.set(tabId, (tabDocuments.get(tabId) || 0) + 1);
    return agentTabsRestored.then(() => ({ policy: dialogPolicies.get(tabId) || null, agentTab: dialogAgentTab(tabId) }));
  }
  // A hidden tab's timers are throttled to 1 s, the background's are not (#351).
  if (msg.action === 'pointerPause') {
    const ms = Math.min(Math.max(Number(msg.ms) || 0, 0), POINTER_PAUSE_MAX_MS);
    return new Promise(resolve => setTimeout(resolve, ms, { ok: true }));
  }
});

// == WebSocket Connection ==

// The first 16 hex digits of the SHA-256 of data, as src/kitsune/version.py writes them.
const sha256Prefix = async data => [...new Uint8Array(await crypto.subtle.digest('SHA-256', data))]
  .map(b => b.toString(16).padStart(2, '0')).join('').slice(0, 16);

// Fingerprint of the scripts this copy loaded, sent in hello: the bridge compares it with the
// unpacked extension on disk to report a developer build edited but not reloaded. Mirrors
// extension_source_hash in src/kitsune/version.py; null when it cannot be computed.
const SOURCE_HASH = (async () => {
  try {
    const manifest = browser.runtime.getManifest();
    // Firefox lists manifest script paths as absolute moz-extension://<uuid>/ URLs; hash the
    // path relative to the extension root, as written in manifest.json and read from disk.
    const root = browser.runtime.getURL('');
    const relative = name => (name.startsWith(root) ? name.slice(root.length) : name).replace(/^\/+/, '');
    const scripts = [...new Set([...(manifest.background?.scripts || []),
      ...(manifest.content_scripts || []).flatMap(entry => entry.js || [])].map(relative))];
    if (!scripts.length) return null;
    const encoder = new TextEncoder();
    const separator = new Uint8Array([0]);
    const parts = [];
    for (const name of scripts) {
      const bytes = await (await fetch(browser.runtime.getURL(name))).arrayBuffer();
      parts.push(encoder.encode(name), separator, new Uint8Array(bytes), separator);
    }
    return await sha256Prefix(await new Blob(parts).arrayBuffer());
  } catch {
    return null;
  }
})();

// Fingerprint of the manifest.json this copy loaded, for manifest-only edits. A field of its own,
// so a bridge still compares the scripts of an extension that predates it. Mirrors
// extension_manifest_hash in src/kitsune/version.py; null when it cannot be computed.
const MANIFEST_HASH = (async () => {
  try {
    return await sha256Prefix(await (await fetch(browser.runtime.getURL('manifest.json'))).arrayBuffer());
  } catch {
    return null;
  }
})();

function connect() {
  // Kill any existing connection first
  cleanup();
  if (replacedByNewerConnection && KITSUNE_BUILD === 'chrome') {
    browser.storage.session.remove(REPLACED_STORAGE_KEY).catch(() => {});
  }
  replacedByNewerConnection = false;
  
  try {
    const socket = ws = new WebSocket(WS_URL);
    
    ws.onopen = async () => {
      console.log('[Kitsune] Connected to bridge server');
      reconnectDelay = 1000; // Reset backoff
      stopReconnect();
      const [sourceHash, manifestHash] = await Promise.all([SOURCE_HASH, MANIFEST_HASH]);
      if (ws !== socket) return; // replaced while the fingerprints were computed
      ws.send(JSON.stringify({ type: 'hello', version: browser.runtime.getManifest().version, build: KITSUNE_BUILD,
        sourceHash, manifestHash, popupUsage: true, signIns: true, launch: LAUNCH }));
      sendBrowserState();
      sendApprovalTools().catch(() => {});
      sendBrowserInfo(socket);
      startHeartbeat();
      injectAllTabs(); // Inject content scripts into all existing tabs
    };
    
    ws.onmessage = async (event) => {
      let cmdId = null;
      try {
        const command = JSON.parse(event.data);
        if (command.type === 'usage') {
          if (ws === socket) popupUsage = { calls: command.calls, lastActivity: command.lastActivity };
          return;
        }
        if (command.type === 'signIns') {
          if (ws === socket) setSignInRequests(command.requests);
          return;
        }
        cmdId = command.id;
        console.log('[Kitsune] <<', command.action, cmdId);
        
        await agentTabsRestored;
        if (ws !== socket && ['openHandoffSession', 'requestTab', 'toolApproval'].includes(command.action)) return;
        const result = await handleCommand(command);
        
        if (ws && ws.readyState === WebSocket.OPEN) {
          ws.send(JSON.stringify({ id: cmdId, result }));
        }
      } catch (e) {
        console.error('[Kitsune] Command error:', e);
        if (cmdId && ws && ws.readyState === WebSocket.OPEN) {
          ws.send(JSON.stringify({ id: cmdId, result: { error: e.message } }));
        }
      }
    };
    
    ws.onclose = event => {
      // A replaced socket closes after connect() opened the next one; cleaning up then would
      // close its replacement and drop the bridge connection a second later (#299).
      if (ws !== socket) return;
      console.log('[Kitsune] Disconnected');
      cleanup();
      if (event?.code === CLOSE_REPLACED) {
        console.log('[Kitsune] Replaced by a newer Kitsune connection; not reconnecting');
        replacedByNewerConnection = true;
        if (KITSUNE_BUILD === 'chrome') {
          browser.storage.session.set({ [REPLACED_STORAGE_KEY]: true }).catch(() => {});
        }
        return;
      }
      scheduleReconnect();
    };
    
    ws.onerror = () => {
      console.error('[Kitsune] WebSocket error');
      // onclose will fire after this, which handles reconnect
    };
  } catch (e) {
    console.error('[Kitsune] Connection failed:', e);
    cleanup();
    scheduleReconnect();
  }
}

// Optional metadata for browser_status(diagnostics=true). It must not delay hello, heartbeat,
// or page commands, and a late reply must never describe a replacement connection.
async function sendBrowserInfo(socket) {
  try {
    const info = await browser.runtime.getBrowserInfo();
    if (ws !== socket || socket.readyState !== WebSocket.OPEN) return;
    const { name, vendor, version, buildID } = info;
    socket.send(JSON.stringify({ type: 'browser_info', info: { name, vendor, version, buildID } }));
  } catch { /* older/unsupported runtimes leave the diagnostic explicitly unknown */ }
}

// For the bridge's browser_status diagnosis (docs/api-reference.md#connection-diagnosis): the normal
// windows Kitsune can use (private ones only when allowed) and whether it may script all sites.
async function sendBrowserState() {
  const [windows, allSites] = await Promise.all([
    browser.windows.getAll({ windowTypes: ['normal'] }).then(all => all.length, () => null),
    browser.permissions.contains({ origins: ['<all_urls>'] }).catch(() => null),
  ]);
  if (ws && ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify({ type: 'state', windows, allSites }));
}
for (const event of [browser.windows?.onCreated, browser.windows?.onRemoved,
  browser.permissions?.onAdded, browser.permissions?.onRemoved]) {
  event?.addListener(() => sendBrowserState());
}

function cleanup() {
  popupUsage = { calls: null, lastActivity: null };
  setSignInRequests([]);
  clearHandoffs();
  clearToolApprovals();
  stopHeartbeat();
  if (ws) {
    try { ws.close(); } catch {}
    ws = null;
  }
}

function scheduleReconnect() {
  stopReconnect();
  console.log(`[Kitsune] Reconnecting in ${reconnectDelay}ms...`);
  reconnectTimer = setTimeout(() => {
    reconnectTimer = null;
    connect();
  }, reconnectDelay);
  // Exponential backoff capped at MAX
  reconnectDelay = Math.min(reconnectDelay * 1.5, MAX_RECONNECT_DELAY);
}

function stopReconnect() {
  if (reconnectTimer) {
    clearTimeout(reconnectTimer);
    reconnectTimer = null;
  }
}

// Heartbeat: detect dead connections the browser hasn't noticed
function startHeartbeat() {
  stopHeartbeat();
  heartbeatTimer = setInterval(() => {
    if (!ws || ws.readyState !== WebSocket.OPEN) {
      console.log('[Kitsune] Heartbeat: connection dead');
      cleanup();
      scheduleReconnect();
      return;
    }
    try {
      ws.send(JSON.stringify({ type: 'ping' }));
    } catch {
      cleanup();
      scheduleReconnect();
    }
  }, 10000); // Every 10s
}

function stopHeartbeat() {
  if (heartbeatTimer) {
    clearInterval(heartbeatTimer);
    heartbeatTimer = null;
  }
}

// == Inject Content Scripts Into All Tabs ==

async function injectAllTabs() {
  try {
    // Include the tabs of other Zen spaces: a tab moved there still needs its content scripts.
    const tabs = await allTabs({ probe: true });
    let injected = 0, skipped = 0;
    for (const tab of tabs) {
      if (isRestrictedUrl(tab.url)) {
        skipped++;
        continue;
      }
      try {
        await browser.tabs.executeScript(tab.id, {
          file: '/content/frame-input.js', allFrames: true, matchAboutBlank: true,
        }).catch(() => {}); // An inaccessible child must not prevent the existing top-frame injection.
        await browser.tabs.executeScript(tab.id, { file: '/content/content.js' });
        injected++;
      } catch {
        skipped++; // CSP or other restriction
      }
    }
    console.log(`[Kitsune] Injected content script: ${injected} tabs, ${skipped} skipped`);
  } catch (e) {
    console.error('[Kitsune] Tab injection error:', e);
  }
}

function isRestrictedUrl(url) {
  if (!url) return true;
  if (url === 'about:blank') return false;  // blank tabs may have loaded content - let sendMessage decide
  return url.startsWith('about:') ||
         url.startsWith('moz-extension:') ||
         url.startsWith('chrome:') ||
         url.startsWith('resource:') ||
         url.startsWith('view-source:') ||
         url.startsWith('data:');
}

// == Command Handler ==

// Actions whose success returns a snapshot, and the tool named in a later stale_ref.
const POST_SNAPSHOT_ACTIONS = new Map([
  ['click', 'browser_click'], ['type', 'browser_type'], ['fill', 'browser_type'],
  ['selectOption', 'browser_select_option'], ['checkBox', 'browser_check'], ['keypress', 'browser_press_key'],
  ['submitForm', 'browser_submit_form'], ['navigate', 'browser_navigate'], ['hover', 'browser_hover'],
]);
// These usually load another document, so their snapshot is full. The others return a delta
// (see getSnapshot) unless the command passes snapshot: 'full'.
const FULL_SNAPSHOT_ACTIONS = new Set(['submitForm', 'navigate']);
// A page browser_navigate or an action loaded (navigated) is snapshotted readable, with its
// text lines, when that fits this budget (#401); a larger page keeps the compact snapshot. It is
// then the snapshot a following browser_snapshot reads, which answers unchanged_since (#400).
const NAVIGATION_TEXT_LIMIT = 2000;
// The core browser_tabs action=new url= (a newTab with wait) and browser_navigate_back send pageText
// (#448): their result then carries the page's readable snapshot as browser_navigate's does, under
// the tool named here, when it fits NAVIGATION_TEXT_LIMIT. A larger page leaves the result as it was.
const PAGE_TEXT_ACTIONS = new Map([['newTab', 'browser_tabs'], ['goBack', 'browser_navigate_back']]);
// ── Repeated snapshots (#384) ──
// tabId -> { tool, snapshot, load, url, caller } of the tab's last action result when it carried a
// whole, untruncated snapshot (not a delta). The next whole-page snapshot that asks (skipUnchanged),
// from the caller that got that result (actionCaller), and reads exactly that snapshot text in the
// same document at the same URL answers unchanged_since with a one-line snapshot instead of the
// page. Other callers never saw the result and get the page (#442). Any page action on the tab, or
// that caller's snapshot, drops the record.
const actionPages = new Map();
// The client (ownerId, as tab ownership is keyed, #394) and handoff session a command comes from.
const actionCaller = params => JSON.stringify([params.ownerId ?? null, params.sessionId ?? null]);
// Page actions on one existing tab (the bridge's outcome actions) report opened_tabs.
const OPENER_ACTIONS = new Set([
  'click', 'doubleClick', 'type', 'fill', 'setEditableContent', 'selectOption', 'checkBox',
  'keypress', 'submitForm', 'formFill', 'hover', 'scroll', 'drag', 'focusElement', 'blurElement',
  'navigate', 'goBack', 'goForward', 'reloadTabBrowser', 'clickAndWaitNavigation',
]);
// Writes and navigations that back off from a tab the user is using (see userActivity): the page
// actions above and these. Element and full-page captures scroll the page.
const USER_GUARDED_ACTIONS = new Set([
  ...OPENER_ACTIONS, 'media', 'executeJS', 'waitForResult', 'uploadCommit', 'fillCredentials',
  'closeTab', 'closeWindow', 'switchTab', 'focusWindow', 'elementScreenshot', 'fullPageScreenshot',
  'pinTab', 'muteTab', 'setZoom', 'resizeWindow', 'moveTab', 'detachTab', 'wakeTab',
  'highlight', 'clearHighlight', 'handleDialog', 'neuterUnload', 'focusState',
]);
// Every tab mutation, including view-only changes and preparation for OS input, is checked
// before content injection, user activity inspection or any browser API with side effects.
const TAB_WRITE_ACTIONS = new Set([
  ...USER_GUARDED_ACTIONS, 'pinTab', 'muteTab', 'reloadTabBrowser', 'setZoom', 'resizeWindow',
  'moveTab', 'detachTab', 'wakeTab', 'highlight', 'clearHighlight', 'handleDialog',
  'uploadChunk', 'agentInput', 'neuterUnload', 'keepAlive',
  'markScreenshotTarget', 'unmarkScreenshotTarget', 'screenPoint',
  'trustedClick', 'trustedDrag', 'trustedType', 'trustedPressKey', 'uploadFile',
]);
// Handoffs authorize DOM/browser operations, never OS input or its preparation. Consult
// the background's grant map, not caller fields or the writable compatibility opt-out.
const NATIVE_INPUT_ACTIONS = new Set([
  'trustedClick', 'trustedDrag', 'trustedType', 'trustedPressKey', 'screenPoint', 'agentInput', 'focusState',
]);
function nativeHandoffError(action, tabId) {
  if (!NATIVE_INPUT_ACTIONS.has(action) || !handoffs.has(tabId)) return null;
  return { error: 'Handed-off tabs do not support native input',
    code: 'unsupported_target', retryable: false,
    state: { tabId, action, reason: 'handoff_native_input' },
    hint: 'Use DOM operations on this tab, or create a new own tab with browser_tabs action=new for native input.' };
}
function writesTab(action, params) {
  return TAB_WRITE_ACTIONS.has(action) || (action === 'find' && (params.loadMore || params.load_more)) ||
    (action === 'storageOp' && !['get', 'list', 'snapshot'].includes(params.op));
}
// Reads that scroll the page (#449): element and full-page captures, which restore the scroll
// position, and find load_more with the scrolls the core browser_find sends for it (loadMore),
// which it scrolls back. They may run on a tab this client cannot write only while the tab is
// not shown (not active in its window), where they cannot move the user's view.
function scrollingRead(action, params) {
  return ['elementScreenshot', 'fullPageScreenshot'].includes(action) ||
    (['find', 'scroll'].includes(action) && !!(params.loadMore || params.load_more));
}
// Only the background creates this capability. Object spreads retain the Symbol for helper
// calls, but JSON cannot supply it; it is removed before content messages leave the background.
const TAB_ADMISSION = Symbol('tab admission');
function tabAdmissionError(params) {
  const admission = params?.[TAB_ADMISSION];
  if (!admission) return null;
  for (const { tabId } of admission.tabs) {
    const refusal = nativeHandoffError(admission.action, tabId);
    if (refusal) return refusal;
  }
  if (admission.writable) return null;
  const revoked = admission.tabs.find(t => !ownsTab(t.tabId, admission.ownerId, admission.sessionId) ||
    handoffs.get(t.tabId) !== t.grant);
  return revoked ? userTabReadOnlyError('Tab authorization changed before dispatch; nothing more was sent',
    { tabId: revoked.tabId, action: admission.action }) : null;
}
function requireTabAdmission(params) {
  const result = tabAdmissionError(params);
  if (result) throw Object.assign(new Error(result.error), { tabAdmissionResult: result });
}
// The inventory query yields. Callers recheck grants synchronously after awaiting it,
// immediately before the window API call. Departed tabs cannot retarget that call.
async function requireWindowAdmission(params) {
  const admission = params?.[TAB_ADMISSION];
  if (!admission?.windowId) return requireTabAdmission(params);
  // The window's visible tabs plus the ones it holds in other spaces: closing a window closes both.
  const shown = await browser.tabs.query({ windowId: admission.windowId });
  const seen = new Set(shown.map(tab => tab.id));
  const hidden = (await allTabs({ probe: true }))
    .filter(tab => tab.windowId === admission.windowId && !seen.has(tab.id));
  const tabs = [...shown, ...hidden];
  const ids = new Set(admission.tabs.map(t => t.tabId));
  if (tabs.some(t => !ids.has(t.id))) {
    const result = userTabReadOnlyError('Window tabs changed before dispatch; nothing more was sent',
      { windowId: admission.windowId, action: admission.action });
    throw Object.assign(new Error(result.error), { tabAdmissionResult: result });
  }
  requireTabAdmission(params);
}

async function tabWriteError(params) {
  const action = params.action;
  const windowAction = WINDOW_ACTIONS.has(action);
  if (!windowAction && !writesTab(action, params)) return null;
  const tabId = params.tabId ?? ((!windowAction || action === 'resizeWindow') ? await getActiveTabId() : null);
  // Bind an implicit target once: a user view change during admission must not retarget the write.
  if (tabId != null) params.tabId = tabId;
  const found = tabId == null ? { tab: null } : await tabExists(tabId);
  if (found.closed) {
    return tabError(`Tab ${tabId} no longer exists`, 'tab_closed', { tabId });
  }
  if (found.error) return tabUnavailableError(tabId, found.error, action);
  const targetTab = found.tab;
  if ((!windowAction || action === 'resizeWindow') && !targetTab) {
    return noActiveTab(action === 'navigate' ? 'No active tab' : 'No active tab found');
  }
  const relocating = action === 'moveTab' || action === 'detachTab';
  // resizeWindow is tab-scoped; moveTab without a destination means the source window.
  // Bind these now, never re-resolve a window from the tab after ownership admission.
  if (action === 'resizeWindow') params.windowId = targetTab.windowId;
  if (action === 'moveTab' && params.windowId == null) params.windowId = targetTab.windowId;
  const windowIds = windowAction ? [params.windowId]
    : relocating ? [targetTab.windowId, ...(action === 'moveTab' ? [params.windowId] : [])] : [];
  // A position comes from the visible strip; a tab outside it has none. Window-wide actions need
  // every tab of the window, including the ones the user has in other spaces.
  let visible = [];
  if (!windowAction) {
    try {
      visible = noteTabs(await browser.tabs.query({}));
    } catch {
      visible = [];
    }
  }
  const tabs = [];
  for (const windowId of windowIds) tabs.push(...await windowTabs(windowId));
  for (const windowId of windowIds) {
    if (!Number.isSafeInteger(windowId) || windowId <= 0 || !tabs.some(t => t.windowId === windowId)) {
      return tabError(`Window ${windowId} has no available tabs`, 'window_unavailable', { windowId, action }, false);
    }
  }
  const writable = params.userTabsWritable === true;
  const targets = windowAction ? tabs.filter(t => t.windowId === params.windowId) : [targetTab];
  const tab = !writable && targets.find(t => !ownsTab(t.id, params.ownerId, params.sessionId));
  if (tab && !windowAction && !targetTab.active && scrollingRead(action, params)) return null;
  if (tab) {
    const index = windowAction ? tabs.findIndex(t => t.id === tab.id) : visible.findIndex(t => t.id === tab.id);
    return userTabReadOnlyError(`Tab ${tab.id} is read-only for this client; nothing was done`,
      { tabId: tab.id, index, action });
  }
  const nativeRefusal = nativeHandoffError(action, tabId);
  if (nativeRefusal) return nativeRefusal;
  if (writable && !NATIVE_INPUT_ACTIONS.has(action)) return null;
  params[TAB_ADMISSION] = { action, writable, ownerId: params.ownerId, sessionId: params.sessionId,
    windowId: windowAction ? params.windowId : null,
    tabs: targets.map(t => ({ tabId: t.id, grant: handoffs.get(t.id) })) };
  // Reordering a tab leaves the displayed page alone. Moving an active tab out can reveal
  // another tab or close/focus a window; do not perform that effect then attempt to undo it.
  if (relocating && targetTab.active && (action === 'detachTab' || params.windowId !== targetTab.windowId)) {
    return { error: 'Moving an active tab between windows cannot preserve the displayed page',
      code: 'unsupported_target', retryable: false, state: { tabId, windowId: targetTab.windowId, action },
      hint: 'Move an inactive tab you own, or open a separate owned window; no tab or window was moved.' };
  }
  return null;
}

// A tab opened by a link starts on about:blank; wait this long for its real URL.
const OPENED_TAB_URL_WAIT_MS = 1000;
// How long a click on a target=_blank link waits for its tab before openBlockedLink opens it.
const BLOCKED_LINK_WAIT_MS = 500;

async function handleCommand(command) {
  const transportEpoch = handoffTransportEpoch;
  const params = { ...command };
  delete params[TAB_ADMISSION];
  if (params.tabId != null) {
    const tabId = typeof params.tabId === 'string' && /^[0-9]+$/.test(params.tabId) ? Number(params.tabId) : params.tabId;
    if (!Number.isSafeInteger(tabId) || tabId <= 0) {
      return { error: 'tabId must be a positive integer or decimal digits', code: 'invalid_tab_id', retryable: false,
        state: { tabId: params.tabId }, hint: 'Use one tab id from browser_tabs; omit tabId for the implicit target.' };
    }
    params.tabId = tabId;
  }
  const targetAction = params.action === 'checkTabWrite' ? params.writeAction : params.action;
  if (params.windowId != null || ['closeWindow', 'focusWindow'].includes(targetAction)) {
    const windowId = typeof params.windowId === 'string' && /^[0-9]+$/.test(params.windowId)
      ? Number(params.windowId) : params.windowId;
    if (!Number.isSafeInteger(windowId) || windowId <= 0) {
      return { error: 'windowId must be a positive integer or decimal digits', code: 'invalid_window_id', retryable: false,
        state: { windowId: params.windowId }, hint: 'Use a concrete window id from browser_windows; aliases are unsupported.' };
    }
    params.windowId = windowId;
  }
  if (params.action === 'checkTabWrite') {
    const checked = { ...params, action: params.writeAction };
    return await tabWriteError(checked) || tabAdmissionError(checked) || { ok: true };
  }
  if (params.action === 'checkUserActivity') {
    params.tabId ??= await getActiveTabId();
    if (params.tabId == null) return noActiveTab('No active tab found');
    if (!await browser.tabs.get(params.tabId).catch(() => null)) {
      return tabError(`Tab ${params.tabId} no longer exists`, 'tab_closed', { tabId: params.tabId });
    }
    return await userActiveError(params.tabId) || { ok: true, tabId: params.tabId };
  }
  const readOnly = await tabWriteError(params);
  if (readOnly) return readOnly;
  // browser_wait_for(time)'s delta (#350) is a post-action snapshot: KITSUNE_POST_ACTION_SNAPSHOT=0 turns it off.
  if (params.action === 'getSnapshot' && params.sinceObservation && params.includeSnapshot === false) return { ok: true };
  // Descriptions are audit metadata only; never use them to locate elements.
  if (params.ref) params.selector = params.ref;
  // A whole-page snapshot that may answer unchanged_since (#384): no scope, depth, boxes or delta.
  const repeatSnapshot = params.action === 'getSnapshot' && params.skipUnchanged === true &&
    params.selector == null && params.maxDepth == null && !params.boxes && !params.sinceObservation &&
    !params.delta && params.collapse !== false;
  if (params.action === 'drag') {
    if (params.ref) params.from = params.ref;
    if (params.toRef) params.to = params.toRef;
  }
  const withSnapshot = POST_SNAPSHOT_ACTIONS.has(params.action) && params.includeSnapshot !== false;
  const pageText = PAGE_TEXT_ACTIONS.has(params.action) && params.pageText === true &&
    params.includeSnapshot !== false && (params.action !== 'newTab' || !!params.wait);
  const deltaSnapshot = withSnapshot && params.snapshot !== 'full' && !FULL_SNAPSHOT_ACTIONS.has(params.action);
  // The content script records the delta's baseline right before it acts. keepBaseline: diff
  // against the baseline an earlier action recorded (deltaBaseline without a snapshot), as
  // browser_fill_form does for its fields (#348); this action only starts the settle watch.
  // A submit's snapshot is full, but it settles like a click: it waits for the page the submit
  // loads and reports navigated, or snapshots the page that held the form once it is quiet (#586).
  const settleOnly = withSnapshot && params.action === 'submitForm';
  // A terminal sign-in (#717) submits too. It has no snapshot: its result goes to the user's terminal.
  const signIn = params.action === 'fillCredentials';
  if (deltaSnapshot) {
    if (params.keepBaseline) params.settleWatch = true;
    else params.deltaBaseline = true;
  } else if (settleOnly || signIn) params.settleWatch = true;
  // Text snapshots report which tab they read.
  const textSnapshot = params.action === 'getSnapshot' && !!params.text;
  const tracksOpenedTabs = OPENER_ACTIONS.has(params.action);
  // A trusted click's screenPoint (see screenPointForClick) acts on the page like a click.
  const guarded = USER_GUARDED_ACTIONS.has(params.action) || ['screenPoint', 'agentInput'].includes(params.action) ||
    (params.action === 'find' && (params.loadMore || params.load_more)) ||
    (params.action === 'storageOp' && !['get', 'list', 'snapshot'].includes(params.op));
  const tabGuarded = guarded && !['focusWindow', 'closeWindow'].includes(params.action);
  const touches = tabGuarded && params.action !== 'focusState';
  if ((withSnapshot || textSnapshot || tabGuarded || repeatSnapshot) && params.tabId == null) {
    params.tabId = await getActiveTabId();
  }
  if (guarded) {
    const busy = await userActiveError(await guardedTabId(params.action, params),
      ['closeWindow', 'resizeWindow'].includes(params.action) ? params.windowId : null);
    if (busy) return busy;
  }
  const revoked = tabAdmissionError(params);
  if (revoked) return revoked;
  if (['openHandoffSession', 'requestTab'].includes(params.action) && transportEpoch !== handoffTransportEpoch) {
    return handoffError();
  }
  if (tracksOpenedTabs && params.tabId != null) actionStarts.set(params.tabId, tabsCreated);
  if (guarded && params.tabId != null) actionPages.delete(params.tabId);
  const touched = touches ? params.tabId : null;
  if (touched != null) touchStart(touched);
  try {
    const result = await runCommand(params, { withSnapshot, deltaSnapshot, settleOnly: settleOnly || signIn, textSnapshot,
      tracksOpenedTabs, pageText });
    if (['screenPoint', 'agentInput', 'focusState'].includes(params.action)) return tabAdmissionError(params) || result;
    return repeatSnapshot && params.tabId != null ? await unchangedSince(params.tabId, actionCaller(params), result) : result;
  } catch (e) {
    if (e.tabAdmissionResult) return e.tabAdmissionResult;
    throw e;
  } finally {
    if (touched != null) touchEnd(touched);
  }
}

// ── Settling after an action (#348) ──
// Before its delta snapshot, an action waits for the page's reaction:
// - at least SETTLE_MIN_MS after it started;
// - until the page has made no change for SETTLE_QUIET_MS (see settleState in the content script);
// - until the XHR/fetch, script and frame requests the tab started since then are done.
// It waits at most SETTLE_CAP_MS, or SETTLE_REQUEST_CAP_MS while such requests are pending.
// For comparison, Playwright MCP waits a fixed 500 ms, then for the requests the action started.
// The minimum also covers debounced reactions, which change nothing until they fire (jQuery UI
// autocomplete waits 300 ms). In a hidden tab Firefox delays page timers to at least 1 s
// (dom.min_background_timeout_value), so a 250 ms timer fires after about 1000 ms there; the
// minimum is then SETTLE_HIDDEN_MIN_MS.
// A plain field write has no minimum in a visible tab (#460): a fill (browser_type without
// slowly, browser_fill_form), select or check of a native field without role=combobox,
// aria-autocomplete or a list attribute ends after SETTLE_QUIET_MS once its requests are done.
// The content script says so in settleState (floor=false). Typing slowly, keys, clicks, other
// actions and such fields keep SETTLE_MIN_MS, and so does a browser_fill_form call when any of
// its fields keeps it. A debounced reaction on a plain field (a filter box) may then come after
// the delta.
// A key the page handled has no minimum either once its change has landed (#475): the key's
// result has prevented and the settle watch saw mutations, so it ends after SETTLE_QUIET_MS.
// A key with no mutation yet (a debounced reaction) or no visible change keeps SETTLE_MIN_MS.
const SETTLE_MIN_MS = 400;
const SETTLE_HIDDEN_MIN_MS = 1100;
const SETTLE_QUIET_MS = 150;
const SETTLE_CAP_MS = 1500;
const SETTLE_REQUEST_CAP_MS = 4000;
const SETTLE_POLL_MS = 40;
// tabId -> ids of the requests the tab started while an action on it settles (filled by the
// webRequest listeners at the top of this file).
const settleRequests = new Map();

// Never fails: when the page cannot say, the snapshot is taken right away.
// The document an action ran in: a cross-origin frame's own when its ref is there (#343). A
// message without a frameId would reach every frame.
function actionFrame(tabId, params) {
  const expanded = expandShortRefs(params, tabId);
  return { frameId: expanded.params ? targetFrame(tabId, expanded.params) : 0 };
}

async function settleAfterAction(tabId, pending, params) {
  const start = Date.now();
  try {
    const frame = actionFrame(tabId, params);
    while (true) {
      let timer;
      const state = await Promise.race([
        browser.tabs.sendMessage(tabId, { action: 'settleState' }, frame).catch(() => null),
        new Promise(resolve => { timer = setTimeout(() => resolve(null), SETTLE_CAP_MS); }),
      ]);
      clearTimeout(timer);
      // A page that navigated away or does not answer has nothing to wait for here.
      if (!state?.watching) return;
      const busy = pending.size > 0;
      const min = state.hidden ? SETTLE_HIDDEN_MIN_MS : state.floor === false ? 0 : SETTLE_MIN_MS;
      if (!busy && state.elapsedMs >= min && state.quietMs >= SETTLE_QUIET_MS) return;
      if (Date.now() - start >= (busy ? SETTLE_REQUEST_CAP_MS : SETTLE_CAP_MS)) return;
      await new Promise(resolve => setTimeout(resolve, SETTLE_POLL_MS));
    }
  } catch {}
}

// ── Actions that navigate (#349) ──
// An action with a delta snapshot that started loading another document in its tab (a link, a
// form, a script setting location) waits for that load like browser_navigate, at most this long,
// and returns navigated {url, title} with a full snapshot of the new page instead of a delta of
// the old one; navigation_pending when it has not finished loading by then.
const ACTION_NAVIGATION_WAIT_MS = 10000;
// Once the new document's DOM is parsed, its load is waited for only this much longer: an
// image-heavy page is readable long before its load (#588), and is then reported load_pending.
// navigate and a new tab that waits use it too (waitForTabLoad's parsedGrace, #601).
const ACTION_LOAD_GRACE_MS = 500;
// A main-frame request that loads nothing (a download, a 204) is given up after this long.
const ACTION_NAVIGATION_START_MS = 1000;

// Whether the tab started another load or main-frame request since the action began.
function navigationStarted(tabId, watch) {
  const request = mainFrameStatus.get(tabId);
  return tabLoads.get(tabId) !== watch.loadBefore ||
    (request != null && request.requestId !== watch.requestBefore && request.at >= watch.start);
}

// Resolves to 'loaded', 'interactive' (a new document whose DOM is parsed, still loading after
// ACTION_LOAD_GRACE_MS), 'pending' (still loading at the deadline) or null (nothing loaded). A
// load that kept the document (a 204, a download) is not a navigation: the document that
// acted still answers with its settle watch.
async function waitForActionNavigation(tabId, watch, params) {
  const start = Date.now();
  // The load and document count when the new document was first seen parsed, and when (#588).
  let parsed = null;
  try {
    while (true) {
      const load = tabLoads.get(tabId);
      const tab = await browser.tabs.get(tabId);
      if (load !== watch.loadBefore && load?.complete && tab.status === 'complete') {
        const kept = await browser.tabs.sendMessage(tabId, { action: 'settleState' }, actionFrame(tabId, params))
          .catch(() => null);
        return kept?.watching ? null : 'loaded';
      }
      // Only a document that started since the action is asked: before that, the one left answers.
      const documents = tabDocuments.get(tabId);
      if (load !== watch.loadBefore && documents !== watch.documentsBefore) {
        if (parsed && (parsed.load !== load || parsed.documents !== documents)) parsed = null;
        if (!parsed && domParsed(await pageState(tabId))) parsed = { load, documents, at: Date.now() };
        // Gecko may not report a fresh 'complete' (see waitForTabLoad): a loaded document is no pending load.
        if (parsed && Date.now() - parsed.at >= ACTION_LOAD_GRACE_MS) {
          return (await pageState(tabId))?.readyState === 'complete' ? 'loaded' : 'interactive';
        }
      }
      if (load === watch.loadBefore && Date.now() - start >= ACTION_NAVIGATION_START_MS) return null;
      if (Date.now() - start >= ACTION_NAVIGATION_WAIT_MS) return load !== watch.loadBefore ? 'pending' : null;
      await new Promise(resolve => setTimeout(resolve, 100));
    }
  } catch {
    return null;
  }
}

async function runCommand(params, options) {
  const settles = (options.deltaSnapshot || options.settleOnly) && params.tabId != null && params.settle !== false;
  if (!settles) return await runCommandSettled(params, options, null);
  // #681: the page as it looked before the action (null when unknown), asked before the watch
  // starts so that requests the page sends meanwhile are not counted as the action's.
  const renderBefore = await pageRenderState(params.tabId);
  const watch = { pending: new Set(), start: Date.now(), loadBefore: tabLoads.get(params.tabId),
    documentsBefore: tabDocuments.get(params.tabId), requestBefore: mainFrameStatus.get(params.tabId)?.requestId,
    renderBefore };
  settleRequests.set(params.tabId, watch.pending);
  try {
    return await runCommandSettled(params, options, watch);
  } finally {
    if (settleRequests.get(params.tabId) === watch.pending) settleRequests.delete(params.tabId);
  }
}

async function runCommandSettled(params, { withSnapshot, deltaSnapshot, textSnapshot, tracksOpenedTabs, pageText }, watch) {
  // The load a goBack starts, which its page text waits for like an action that navigates (#349).
  const back = pageText && params.action === 'goBack'
    ? { loadBefore: tabLoads.get(params.tabId), documentsBefore: tabDocuments.get(params.tabId) } : null;
  const dialogsSince = Date.now();
  // The content script adds the dialogs its document recorded since then to the action's reply (#569).
  if (tracksOpenedTabs) params.dialogsSince = dialogsSince;
  const result = await dispatchCommand(params);
  let navigation = null;
  if (watch && result && !result.error && result.ok !== false) {
    await settleAfterAction(params.tabId, watch.pending, params);
    if (navigationStarted(params.tabId, watch)) {
      navigation = await waitForActionNavigation(params.tabId, watch, params);
      if (navigation) {
        const tab = await browser.tabs.get(params.tabId).catch(() => null);
        result.navigated = { url: tab?.url, title: tab?.title };
        if (navigation === 'pending') result.navigation_pending = true;
        if (navigation === 'interactive') result.load_pending = true;
      }
    }
  }
  const blankLink = result?.targetBlankLink;
  if (blankLink) delete result.targetBlankLink;
  const newTabLink = result?.newTabLink;
  if (newTabLink) delete result.newTabLink;
  // A click or hover the content script watched for a popup it opens (#329).
  const popupWatch = result?.popupWatch;
  if (popupWatch) delete result.popupWatch;
  // A click during which a page script's window.open was refused (#304).
  const scriptPopup = result?.scriptPopup;
  if (scriptPopup) delete result.scriptPopup;
  // The dialogs the action's document had recorded when it answered (#569).
  const actionDialogs = result?.actionDialogs;
  if (actionDialogs) delete result.actionDialogs;
  if (textSnapshot && result && !result.error) result.tabId = params.tabId;
  // Taken before the snapshot, which then lists the popup even when it is not rendered.
  if (popupWatch && params.tabId != null) {
    const popup = await takeOpenedPopup(params.tabId);
    if (popup) result.opened_popup = popup;
  }
  if (withSnapshot && result && !result.error && result.ok !== false) {
    try {
      const request = {
        tabId: params.tabId, maxChars: 4000, focusLastAction: params.action !== 'navigate',
        observation: POST_SNAPSHOT_ACTIONS.get(params.action),
        ...(params.snapshotText ? { text: true } : {}),
        // The document the action ran in, whose delta has its baseline (#354).
        ...(deltaSnapshot && !navigation ? { delta: true, actionFrame: actionFrame(params.tabId, params).frameId } : {}),
      };
      let snapshot = null;
      if ((params.action === 'navigate' || navigation) && !params.snapshotText) {
        snapshot = await navigationTextSnapshot(request);
      }
      snapshot ??= await forwardToContent('getSnapshot', request);
      if (snapshot.error) result.snapshot_error = snapshot.error;
      else {
        result.snapshot = snapshot.snapshot;
        if (snapshot.delta) {
          result.snapshot_delta = true;
          // Requests the action started that are still pending may yet change the page (#385).
          if (snapshot.unchanged && !watch?.pending.size) result.no_visible_change = true;
          // A same-document url or title change (history.pushState) is part of the delta.
          if (snapshot.url !== undefined) result.url = snapshot.url;
          if (snapshot.title !== undefined) result.title = snapshot.title;
        }
        if (snapshot.truncated) result.snapshot_truncated = true;
        if (snapshot.hint) result.snapshot_hint = snapshot.hint;
        // The field describes the snapshot it comes with; a navigation's own result does not come from
        // the page, and an action's may predate the user showing the tab (#328).
        if (snapshot.visibilityState) result.visibilityState = snapshot.visibilityState;
        else delete result.visibilityState;
        if (snapshot.target_ref) result.target_ref = snapshot.target_ref;
        if (snapshot.needs_user) result.needs_user = snapshot.needs_user;
        if (!snapshot.delta && !snapshot.truncated && !result.navigation_pending && snapshot.snapshot) {
          await recordActionPage(params.tabId, POST_SNAPSHOT_ACTIONS.get(params.action), snapshot.snapshot, actionCaller(params));
        }
      }
    } catch (e) { result.snapshot_error = e.message; }
  }
  if (pageText && result && !result.error && result.ok !== false) {
    const tabId = params.action === 'newTab' ? result.tabId : params.tabId;
    // A back still loading after ACTION_NAVIGATION_WAIT_MS has no page to read yet; one that started
    // no load (no history, a same-document entry) reads the page as it is.
    if (!back || await waitForActionNavigation(tabId, back, params) !== 'pending') {
      await carryPageText(tabId, PAGE_TEXT_ACTIONS.get(params.action), result, actionCaller(params));
    }
  }
  // #683: the Python API's first read after a page looked like it was still rendering checks it again.
  if (params.action === 'navigate' || (params.action === 'newTab' && params.wait) || params.renderingCheck === true) {
    await addRenderingHint(params.action === 'newTab' ? result?.tabId : params.tabId, result);
  } else if (watch && !result?.no_visible_change && !result?.navigation_pending && (result?.navigated || watch.renderBefore)) {
    // #681: an action that left the page loading gets navigate's rendering check. A page the action
    // loaded is checked as navigate's is; in the same page, only a change from a page known to be rendered.
    await addRenderingHint(params.tabId, result, result?.navigated ? null : watch.renderBefore);
  }
  if (blankLink && params.tabId != null) await openBlockedLink(params.tabId, blankLink, result, params.ownerId, params);
  // A middle or Ctrl/Cmd click's link opens like a popup-blocked one; a cancelled click is the page's.
  if (newTabLink && !newTabLink.prevented && params.tabId != null) {
    await openBlockedLink(params.tabId, { url: newTabLink.url, opener: false }, result, params.ownerId, params);
  }
  // Checked after the snapshot, which gives a link's new tab time to be created.
  if (tracksOpenedTabs && params.tabId != null && result && typeof result === 'object') {
    const opened = await getOpenedTabs(params.tabId, OPENED_TAB_URL_WAIT_MS);
    if (opened.opened_tabs.length) result.opened_tabs = opened.opened_tabs;
    else {
      if (newTabLink) noNewTab(result, newTabLink);
      if (scriptPopup) scriptPopupBlocked(result, scriptPopup);
    }
  }
  if (tracksOpenedTabs && params.tabId != null && result && typeof result === 'object') {
    await addActionDialogs(params.tabId, dialogsSince, result, dialogEntries(actionDialogs));
  }
  return result;
}

// Dialogs the page opened during an action (#555), also in a document it loaded. A dialog
// Kitsune dismissed by default can be accepted only by a policy and a repeat of the action.
const DIALOG_MESSAGE_LIMIT = 1000;
const DISMISSED_DIALOG_HINT = 'Kitsune dismissed this dialog because no policy answers dialogs in an agent tab. ' +
  'To accept it, call browser_handle_dialog(accept=true) and repeat the action.';
function publicDialog(dialog) {
  return { type: String(dialog.type), message: String(dialog.message ?? '').slice(0, DIALOG_MESSAGE_LIMIT),
    ...(dialog.type === 'prompt' ? { default_value: dialog.default_value ?? null } : {}),
    response: dialog.response ?? null, ...(dialog.pending ? { pending: true } : {}),
    ...(dialog.auto_dismissed ? { auto_dismissed: true } : {}) };
}
const dialogEntries = dialogs => Array.isArray(dialogs) ? dialogs.filter(d => d && typeof d === 'object').slice(-20) : [];
async function recordedDialogs(tabId, since) {
  const reply = await Promise.resolve()
    .then(() => browser.tabs.sendMessage(tabId, { action: 'dialogsSince', since }, TOP_FRAME)).catch(() => null);
  return dialogEntries(reply?.dialogs);
}
async function pageDialogs(tabId, since) {
  return (await recordedDialogs(tabId, since)).map(publicDialog);
}
// during: the dialogs the action's document reported with its reply (#569). A submitted form
// unloads that document, so the page cannot be asked for them afterwards; a document that is
// still there lists them again, and each is reported once.
async function addActionDialogs(tabId, since, result, during) {
  const page = await recordedDialogs(tabId, since);
  const listed = d => page.some(p => p.timestamp === d.timestamp && p.type === d.type && p.message === d.message);
  const dialogs = [...during.filter(d => !listed(d)), ...page].slice(-20).map(publicDialog);
  if (!dialogs.length) return;
  result.dialogs = dialogs;
  if (dialogs.some(d => d.auto_dismissed && d.type !== 'alert')) result.dialog_hint = DISMISSED_DIALOG_HINT;
}

// The content script's renderState of the tab's page; null for a page it cannot ask.
async function pageRenderState(tabId) {
  try {
    const url = await tabUrl(tabId);
    if (typeof url !== 'string' || url.startsWith('about:') || isRestrictedUrl(url)) return null;
    let timer;
    const state = await Promise.race([
      browser.tabs.sendMessage(tabId, { action: 'renderState' }, TOP_FRAME).catch(() => null),
      new Promise(resolve => { timer = setTimeout(() => resolve(null), PAGE_URL_TIMEOUT_MS); }),
    ]);
    clearTimeout(timer);
    return state;
  } catch {
    return null;
  }
}

// #631: navigate and a new tab return once the DOM is parsed (#601), so a client-rendered page may
// still show nothing or a "Loading..." placeholder. The result says so, with the wait to use instead
// of a fixed sleep. It adds no wait of its own. before: an action's page as it was before the action
// (#681); a page that already looked like this (no content, a lasting "Loading...") adds nothing.
async function addRenderingHint(tabId, result, before = null) {
  if (tabId == null || !result || result.error || result.ok === false) return;
  try {
    const state = await pageRenderState(tabId);
    if (!state?.rendering || before?.rendering) return;
    result.rendering = true;
    if (state.placeholder) result.placeholder = state.placeholder;
    // #667: both forms, since the code-first MCP surface and the Python API have no browser_wait_for tool.
    result.rendering_hint = state.placeholder
      ? `The page still shows "${state.placeholder}" and may still be rendering. Wait with ` +
        `browser_wait_for(text_gone="${state.placeholder}"), or tab.wait_for(text_gone="${state.placeholder}") ` +
        'in a script, or for text you expect, then read it.'
      : 'The page shows no content yet or is marked busy, and may still be rendering. Wait with ' +
        'browser_wait_for(content=true), or tab.wait_for(content=True) in a script, then read it; ' +
        'a loaded page can also be empty.';
  } catch {}
}

async function tabUrl(tabId) {
  try {
    return (await browser.tabs.get(tabId)).url;
  } catch {
    return null;
  }
}

// The readable snapshot, with its text lines, of a page a navigation loaded when the whole page fits
// NAVIGATION_TEXT_LIMIT (#401); null for a larger page.
async function navigationTextSnapshot(request) {
  const readable = await forwardToContent('getSnapshot', { ...request, maxChars: NAVIGATION_TEXT_LIMIT, text: true });
  return readable.error || readable.truncated ? null : readable;
}

// A pageText result (see PAGE_TEXT_ACTIONS) with the page tool's snapshot, which a following
// browser_snapshot of the same page answers with unchanged_since (#384).
async function carryPageText(tabId, tool, result, caller) {
  try {
    const snapshot = await navigationTextSnapshot({ tabId, focusLastAction: false, observation: tool });
    if (!snapshot) return;
    result.snapshot = snapshot.snapshot;
    if (snapshot.hint) result.snapshot_hint = snapshot.hint;
    if (snapshot.visibilityState) result.visibilityState = snapshot.visibilityState;
    if (snapshot.needs_user) result.needs_user = snapshot.needs_user;
    if (snapshot.snapshot) await recordActionPage(tabId, tool, snapshot.snapshot, caller);
  } catch {}
}

async function recordActionPage(tabId, tool, snapshot, caller) {
  const load = tabLoads.get(tabId);
  const url = await tabUrl(tabId);
  if (typeof url === 'string') actionPages.set(tabId, { tool, snapshot, load, url, caller });
}

// A whole-page snapshot (result) of tabId for caller, or unchanged_since when it is exactly the
// snapshot the tab's last action result carried to that caller (see actionPages).
async function unchangedSince(tabId, caller, result) {
  const page = actionPages.get(tabId);
  if (!page || page.caller !== caller) return result;
  actionPages.delete(tabId);
  if (!result || result.error || result.truncated || result.snapshot !== page.snapshot ||
      tabLoads.get(tabId) !== page.load || await tabUrl(tabId) !== page.url) return result;
  const refs = [...page.snapshot.matchAll(/\[ref=e(\d+)\]/g)].map(m => Number(m[1]));
  const [low, high] = [Math.min(...refs), Math.max(...refs)];
  const range = !refs.length ? '' : low === high ? ` (refs e${low})` : ` (refs e${low}–e${high})`;
  return { ...result, snapshot: `unchanged since the ${page.tool} result${range}`, unchanged_since: page.tool };
}

// The popup a click or hover opened, with public refs (#329). A page that navigated away has
// none, so this skips ensureContentScript and any wait for a new document.
async function takeOpenedPopup(tabId) {
  try {
    const response = await browser.tabs.sendMessage(tabId, { action: 'openedPopup' }, TOP_FRAME);
    if (!response?.opened_popup) return null;
    return (await compactContentRefs('openedPopup', response, tabId, {})).opened_popup;
  } catch {
    return null;
  }
}

// A click during which a page script's window.open returned null (#304): the popup blocker
// refused the popup, because a synthetic click has no user activation. Kitsune neither retries
// it nor clicks again; an earlier warning stays. The URL comes from a page script, so it is
// redacted like snapshot URLs.
function scriptPopupBlocked(result, popup) {
  // A refused sign-in popup is one only the user's click opens (#376): this action's hint replaces the page's.
  const signIn = (Array.isArray(popup.urls) ? popup.urls : [popup.url]).map(signInPopup).find(Boolean);
  if (signIn) result.needs_user = { reason: 'sign_in', evidence: { popup: signIn } };
  const url = typeof popup.url === 'string' && popup.url ? redactHistoryUrl(popup.url) : null;
  const urls = (Array.isArray(popup.urls) ? popup.urls : (popup.url ? [popup.url] : []))
    .filter(value => typeof value === 'string' && value).slice(0, 20).map(redactHistoryUrl);
  const state = { ...(url ? { url } : {}), urls, reason: 'script_popup' };
  result.warning ??= { code: 'popup_blocked', state,
    hint: 'A page script tried to open a popup (window.open), which Firefox blocks without user activation, ' +
      'so none opened. Check state.urls for all refused URLs. If this click should open that popup ' +
      '(a sign-in at state.url, for example), ask the ' +
      'user to click it, then continue in the new tab by tab_id (find it with browser_tabs), or use ' +
      'browser_trusted_click; if not (an ad, for example), ignore this warning.' };
}

// The origin and path of an OAuth or OpenID Connect authorization request (client_id with
// response_type or redirect_uri), a SAML request or Firebase's sign-in handler; else null. Only the
// protocol's own parameters and paths count, never the page's wording.
function signInPopup(value) {
  let url;
  try { url = new URL(value); } catch { return null; }
  if (!/^https?:$/.test(url.protocol)) return null;
  const query = url.searchParams;
  const oauth = query.has('client_id') && (query.has('response_type') || query.has('redirect_uri'));
  return oauth || query.has('SAMLRequest') || url.pathname.endsWith('/__/auth/handler')
    ? url.origin + url.pathname : null;
}

// A click meant to open its link in a new tab says so when none opened (#223).
function noNewTab(result, link) {
  result.opened_tabs = [];
  const state = { url: link.url, ...(link.prevented ? { reason: 'page_cancelled' } : {}) };
  result.warning ??= { code: 'no_tab_opened', state,
    hint: link.prevented
      ? 'The page cancelled this click, so its link did not open in a new tab, and the page opened none ' +
        '(the popup blocker drops tabs that synthetic clicks open). It may have acted in this tab instead; ' +
        'check the snapshot, or open state.url with browser_tabs action=new.'
      : 'No tab opened for this link; open state.url with browser_tabs action=new.' };
}

// Tabs opened by tabId since its last page action started, with their current URLs.
async function getOpenedTabs(tabId, urlWait = 0) {
  const since = actionStarts.get(tabId);
  if (since == null) return { opened_tabs: [] };
  const entries = openedTabs.filter(t => t.openerTabId === tabId && t.seq > since);
  const tabs = await Promise.all(entries.map(async ({ tabId: id }) => {
    let url;
    try { url = (await browser.tabs.get(id)).url; } catch { return null; }
    if (url === 'about:blank' && urlWait > 0) {
      const r = await waitForTabProperty('url', { tabId: id, pattern: '^(?!about:blank$)', timeout: urlWait });
      if (r.ok) url = r.url;
      else if (r.ok !== false) return null; // closed while waiting
    }
    return { tabId: id, url, ...(linkFallbackTabs.has(id) ? { via: 'link_fallback' } : {}) };
  }));
  return { opened_tabs: tabs.filter(Boolean) };
}

// A user's click on a target=_blank link opens its tab even under the popup blocker, which
// drops the tab of a synthetic click. When no tab comes, open the link's own URL from the
// clicked tab, as the click would have; a rel=opener link needs the page's window.opener,
// so it only gets a popup_blocked warning.
async function openBlockedLink(tabId, link, result, ownerId, authorization) {
  const since = actionStarts.get(tabId);
  const opened = () => openedTabs.some(t => t.openerTabId === tabId && t.seq > since);
  for (let waited = 0; !opened() && waited < BLOCKED_LINK_WAIT_MS; waited += 50) {
    await new Promise(resolve => setTimeout(resolve, 50));
  }
  if (opened()) return;
  if (!link.opener) {
    try {
      const clicked = await browser.tabs.get(tabId);
      requireTabAdmission(authorization);
      const tab = await browser.tabs.create({
        url: link.url, openerTabId: tabId, windowId: clicked.windowId, cookieStoreId: clicked.cookieStoreId,
        active: false,
      });
      linkFallbackTabs.add(tab.id);
      markAgentTab(tab.id, ownerId);
      return;
    } catch {}
  }
  // Only a trusted click opens it (#376).
  result.needs_user = { reason: 'trusted_input', evidence: { popup_blocked: 'link' } };
  result.warning ??= { code: 'popup_blocked', state: { url: redactHistoryUrl(link.url) },
    hint: 'The link opens in a new tab, but no tab opened; the popup blocker likely dropped this ' +
      'synthetic click. Use browser_trusted_click on the original page control, or ask the user to click it; ' +
      'state.url may contain redacted values and must not be used as a navigation URL.' };
}

// A navigate url that is not an absolute URL (#571): refused here with a code, where tabs.update
// only says "Illegal URL". The bridge resolves a relative url against the tab's URL before its
// URL policy reads it, so the extension never resolves one itself.
function invalidNavigateUrl(url) {
  if (urlWithoutFragment(url) !== null) return null;
  return { error: `Invalid URL: ${url}`, code: 'invalid_url', retryable: false, state: { url },
    hint: 'Nothing was loaded. Pass an absolute URL, or a path while the tab shows a web page; ' +
      'query\'s href and src values are already absolute.' };
}

async function dispatchCommand(command) {
  const { action, id, ...params } = command;
  
  switch (action) {
    // Browser-level commands (handled here)
    case 'screenshot':   return await captureScreenshot(params);
    case 'openHandoffSession':
      if (typeof params.sessionId !== 'string' || !validOwnerId(params.ownerId)) return handoffError();
      handoffSessions.set(params.sessionId, { ownerId: params.ownerId, clientName: params.clientName });
      return { ok: true };
    case 'endHandoffSession': return endHandoffSession(params.sessionId);
    case 'requestTab': return await requestTab(params);
    case 'toolApproval': return await toolApproval(params);
    case 'getTabs':      return await getOpenTabs(params.ownerId, params.sessionId,
      { includeHidden: params.includeHidden === true });
    case 'waitForUrl':   return await waitForTabProperty('url', params);
    case 'waitForTitle': return await waitForTabProperty('title', params);
    case 'getOpenedTabs': return await getOpenedTabs(params.tabId);
    case 'navigate':     return invalidNavigateUrl(params.url) || await navigateTab(params.url, params.tabId, params.expectTitle, params);
    case 'switchTab':    return await switchTab(params.tabId, params);
    case 'newTab':       return await createTab(params.url, params);
    case 'closeTab':     return await closeTab(params.tabId, { ...params, userTabApproved: true });
    case 'restoreActiveTab': return await restoreActiveTab(params.tabId, params.from, params.ownerId);
    case 'screenPoint':  return params.click ? await screenPointForClick(params) : await zoomedScreenPoint(params);
    case 'wakeTab':      return await wakeTab(params.tabId, params);
    case 'reloadExtension': return reloadExtensionAction();
    case 'getPageTextFromTab': return await getPageText(params);

    // Tab, window, screenshot and browser-data commands
    case 'pinTab':           return await updateTab(params.tabId, { pinned: !!params.pinned }, params);
    case 'muteTab':          return await updateTab(params.tabId, { muted: !!params.muted }, params);
    case 'duplicateTab':     return await duplicateTab(params.tabId, params.ownerId);
    case 'reloadTabBrowser': return await reloadTabBrowser(params.tabId, params.bypassCache, params);
    case 'goBack':
    case 'goForward':        return await goInHistory(params.tabId, action, params);
    case 'getZoom':          return await getZoom(params.tabId);
    case 'setZoom':          return await setZoom(params.tabId, params.factor, params);
    case 'getWindows':       return await getWindowsList();
    case 'createWindow':     return await createWindow(params.url, params.incognito, params.ownerId);
    case 'closeWindow':      return await closeWindow(params.windowId, true, params);
    case 'focusWindow':      return await focusWindow(params.windowId, params);
    case 'resizeWindow':     return await resizeWindow(params.windowId, params.width, params.height, params);
    case 'moveTab':          return await moveTabAction(params.tabId, params.windowId, params.index, params);
    case 'detachTab':        return await detachTab(params.tabId, params);
    case 'elementScreenshot':return await elementScreenshot(params.tabId, params.selector, params.scale, params.imagePreview, params.format, params);
    case 'fullPageScreenshot': return await fullPageScreenshot(params.tabId, params.imagePreview, params.format, params);
    case 'cookies':          return await cookiesOp(params.op, params.url, params.name, params.value, params.domain, params.path, params.secure);
    case 'clipboard':        return await clipboardOp(params.op, params.text);
    case 'downloads':        return await downloadsOp(params.op, params.url, params.filename, params.query);
    case 'clearBrowsingData':return await clearBrowsingData(params.types, params.since);
    case 'intercept':        return await interceptOp(params.op, params.patterns, params.effect);
    case 'clickAndWaitNavigation': return await clickAndWaitNavigation(params.tabId, params.selector, params.timeout, params.first, params);
    case 'describeTarget':   return await describeTarget(params);
    // history.js (#140)
    case 'historySearch':    return await historySearch(params);
    case 'historyVisits':    return await historyVisits(params);
    case 'bookmarksSearch':  return await bookmarksSearch(params);

    // Content script commands (forwarded to active tab)
    case 'handleDialog': {
      const tabId = params.tabId || await getActiveTabId();
      const result = await forwardToContent('handleDialog', { ...params, tabId });
      if (!result.error) {
        requireTabAdmission(params);
        if (params.accept == null) dialogPolicies.delete(tabId);
        else dialogPolicies.set(tabId, { accept: params.accept, prompt_text: params.prompt_text });
      }
      return result;
    }
    case 'agentInput':   return await prepareOwnershipKeys(params);
    case 'getPageText':  return await getPageText(params);
    case 'waitForText':
    case 'getPageInfo':
    case 'getSnapshot':
    case 'getAccessibilityTree':
    case 'getFormFields':
    case 'click':
    case 'type':
    case 'setEditableContent':
    case 'scroll':
    case 'hover':
    case 'fill':
    case 'find':
    case 'executeJS':
    case 'highlight':
    case 'clearHighlight':
    case 'waitForElement':
    case 'focusState':
    case 'waitForResult':
    case 'query':
    case 'getHTML':
    case 'getLinks':
    case 'getImages':
    case 'getMeta':
    case 'getStructuredData':
    case 'markScreenshotTarget':
    case 'unmarkScreenshotTarget':
    case 'getBounds':
    case 'getComputedStyle':
    case 'getReadability':
    case 'getMarkdown':
    case 'selectOption':
    case 'checkBox':
    case 'focusElement':
    case 'blurElement':
    case 'keypress':
    case 'doubleClick':
    case 'submitForm':
    case 'formFill':
    case 'credentialFields':
    case 'fillCredentials':
    case 'media':
    case 'drag':
    case 'waitForNetworkIdle':
    case 'captureNetwork':
    case 'watchConsole':
    case 'consoleLogs':
    case 'storageOp':
    case 'getIframes':
    case 'explainSelector':
    case 'fullPageMetrics':
    case 'uploadChunk':
    case 'uploadCommit':
    case 'keepAlive':
    case 'neuterUnload':
      return await forwardToContent(action, params);

    default:
      return { error: `Unknown action: ${action}` };
  }
}

// == Browser Commands ==

// Tab metadata survives document replacement; never send these waits to content.
async function waitForTabProperty(property, { tabId, pattern, timeout = 10000 }) {
  try {
    const re = new RegExp(pattern);
    if (!Number.isFinite(timeout) || timeout < 0) {
      return { error: 'timeout must be non-negative milliseconds' };
    }
    const targetTabId = tabId ?? await getActiveTabId();
    if (targetTabId == null) return noActiveTab('No active tab found');
    const start = Date.now();
    return await new Promise(resolve => {
      let settled = false;
      let value = '';
      let revision = 0;
      const finish = result => {
        if (settled) return;
        settled = true;
        clearTimeout(deadline);
        clearInterval(poll);
        browser.tabs.onUpdated.removeListener(onUpdated);
        browser.tabs.onRemoved.removeListener(onRemoved);
        resolve(result);
      };
      const checkTab = tab => {
        value = tab[property] || '';
        if (re.test(value)) {
          finish({ ok: true, [property]: value, elapsed: Date.now() - start });
        }
      };
      const check = async () => {
        const currentRevision = ++revision;
        try {
          const tab = await browser.tabs.get(targetTabId);
          if (!settled && currentRevision === revision) checkTab(tab);
        } catch (e) {
          if (!settled && currentRevision === revision) finish({ error: e.message });
        }
      };
      function onUpdated(updatedTabId, changeInfo, tab) {
        if (updatedTabId !== targetTabId || settled) return;
        // Ignore older in-flight reads once a newer tab update is available.
        revision++;
        if (tab && tab[property] != null) checkTab(tab);
        else check();
      }
      function onRemoved(removedTabId) {
        if (removedTabId === targetTabId) finish({ error: 'Tab closed while waiting for ' + property });
      }
      const deadline = setTimeout(() => {
        finish({ ok: false, [property]: value, error: 'Timed out' });
      }, timeout);
      const poll = setInterval(check, 200);
      // Subscribe before the initial read so navigation in that gap is not lost.
      browser.tabs.onUpdated.addListener(onUpdated);
      browser.tabs.onRemoved.addListener(onRemoved);
      check();
    });
  } catch (e) {
    return { error: e.message };
  }
}

function screenshotFormat(format = 'png') {
  if (format !== 'png' && format !== 'jpeg') throw new Error('Screenshot format must be png or jpeg');
  return format;
}

function screenshotFailure(error, stage, tabId) {
  const underlying = error?.screenshotResult || {};
  const cause = error?.message || String(error);
  return {
    ...underlying,
    error: `Screenshot failed during ${stage}: ${cause}`,
    code: underlying.code || 'screenshot_failed',
    retryable: underlying.retryable ?? false,
    state: { ...underlying.state, tabId, stage, cause, name: error?.name || 'Error' },
    hint: underlying.hint || 'If the tab is loading or was just resized, wait for it to settle before retrying. ' +
      'Internal/protected pages cannot be captured. Otherwise report this cause and stage; do not retry blindly.'
  };
}

// tabs.captureTab renders a tab whether or not it is shown, so no capture activates a tab.
async function captureScreenshot(params = {}) {
  let stage = 'resolve tab', tabId = params.tabId;
  try {
    const format = screenshotFormat(params.format);
    const tab = params.tabId != null ? await browser.tabs.get(params.tabId)
      : (await browser.tabs.query({ active: true, currentWindow: true }))[0];
    if (!tab) return noActiveTab('No active tab found');
    tabId = tab.id;
    // A discarded tab has no page to capture: wake it, in the background, for this read (#449).
    // Chrome's captureTab (chrome/compat.js) refuses a tab that is not shown, so waking that one
    // would reload its page for nothing.
    if (tab.discarded && (KITSUNE_BUILD !== 'chrome' || tab.active)) {
      stage = 'wakeTab';
      await wakeTab(tab.id);
    }
    stage = 'tabs.captureTab';
    const dataUrl = await browser.tabs.captureTab(tab.id, { format, quality: 90 });
    stage = 'image preview';
    return {
      dataUrl: params.imagePreview ? await imagePreview(dataUrl) : dataUrl,
      url: tab.url || '',
      title: tab.title || '',
      width: tab.width || 0,
      height: tab.height || 0
    };
  } catch (e) {
    return screenshotFailure(e, stage, tabId);
  }
}

let containerNames = null;
async function containerNameMap() {
  if (containerNames) return containerNames;
  try {
    const identities = await browser.contextualIdentities.query({});
    containerNames = new Map(identities.map(i => [i.cookieStoreId, { name: i.name, userContextId: i.userContextId }]));
  } catch {
    containerNames = new Map();
  }
  return containerNames;
}
// Zen does not list another space's tabs in query, so a caller that needs the whole inventory asks
// for it and pays for the probe. A hidden tab has no position in the visible strip, so index is null.
async function getOpenTabs(ownerId = null, sessionId = null, { includeHidden = false } = {}) {
  try {
    const visible = noteTabs(await browser.tabs.query({}));
    const hidden = includeHidden
      ? (await probeTabs(new Set(visible.map(tab => tab.id)))).filter(tab => !visible.some(v => v.id === tab.id))
      : [];
    const names = await containerNameMap();
    const row = (t, isHidden) => {
      const container = t.cookieStoreId ? names.get(t.cookieStoreId) : null;
      return {
        id: t.id, url: t.url, title: t.title, active: t.active, windowId: t.windowId,
        index: isHidden ? null : t.index, pinned: !!t.pinned, discarded: !!t.discarded, hidden: isHidden,
        owned: ownsTab(t.id, ownerId, sessionId),
        space: tabSpaces.get(t.id) ?? null,
        container: t.cookieStoreId ?? null,
        containerName: container?.name ?? null,
        containerId: container?.userContextId ?? null,
      };
    };
    return {
      ownershipByClient: true,
      launch: LAUNCH,
      tabs: [...visible.map(tab => row(tab, false)), ...hidden.map(tab => row(tab, true))],
    };
  } catch (e) {
    return { error: e.message };
  }
}

function urlWithoutFragment(url) {
  try { return new URL(url).href.split('#')[0]; } catch { return null; }
}

// The tab's top document as its content script reports it, { url, readyState }; null for an
// about: page, or when nothing answers within PAGE_URL_TIMEOUT_MS. While Zen's first-run welcome
// screen hides the tab area, Gecko keeps a loaded tab's url at about:blank and executeScript
// never returns there (#360), but the content script answers.
const PAGE_URL_TIMEOUT_MS = 500;
async function pageState(tabId) {
  let timer;
  const info = await Promise.race([
    browser.tabs.sendMessage(tabId, { action: 'getPageInfo' }, TOP_FRAME).catch(() => null),
    new Promise(resolve => { timer = setTimeout(() => resolve(null), PAGE_URL_TIMEOUT_MS); }),
  ]);
  clearTimeout(timer);
  const href = typeof info?.url === 'string' ? info.url : '';
  return href && !href.startsWith('about:') ? { url: href, readyState: info.readyState } : null;
}

// The URL of the tab's top document once it has loaded; null while it loads (see pageState).
async function loadedPageUrl(tabId) {
  const page = await pageState(tabId);
  return page?.readyState === 'complete' ? page.url : null;
}

// A page (see pageState) whose DOM is parsed can be read and acted on, also while its images
// and other resources still load (#561).
const domParsed = page => page?.readyState === 'interactive' || page?.readyState === 'complete';

// Runs startNavigation and resolves true once the tab finishes loading, false on timeout.
// Subscribes first so a fast 'complete' is not missed. Gecko may never emit a fresh
// 'complete' (e.g. reloading a page with iframes in headed Zen), so tab.status is also
// polled: a reload accepts any 'complete', other loads only one seen after 'loading', in the
// listener as in the poll. Leaving a page whose load is pending ends that load with a late
// 'complete' for the old URL before the new load starts (#561). A complete tab still at
// about: counts when its page reports a loaded web URL (loadedPageUrl).
// With parsedGrace, a document that started since the wait began (any document in a newTab) and
// has parsed its DOM ends the wait ACTION_LOAD_GRACE_MS later, as for a click (#588, #601): the
// caller reads it as at the deadline, ok with load_pending while it still loads.
function waitForTabLoad(tabId, startNavigation,
  { reload = false, timeout = 15000, parsedGrace = false, newTab = false } = {}) {
  const documentsBefore = newTab ? undefined : tabDocuments.get(tabId);
  return new Promise((resolve, reject) => {
    let settled = false;
    // The document count when a started document was first seen parsed, and when.
    let parsed = null;
    let sawLoading = false;
    let poll = null;
    // A check that asks the page (loadedPageUrl) can outlast the poll interval; one at a time.
    let checking = false;
    const finish = (loaded, error) => {
      if (settled) return;
      settled = true;
      clearTimeout(deadline);
      clearInterval(poll);
      browser.tabs.onUpdated.removeListener(listener);
      if (error) reject(error);
      else resolve(loaded);
    };
    const isLoaded = tab => tab.status === 'complete' && tab.url && !tab.url.startsWith('about:');
    function listener(updatedTabId, changeInfo, tab) {
      if (updatedTabId !== tabId || settled) return;
      if (changeInfo.status === 'loading') sawLoading = true;
      if (changeInfo.status === 'complete' && (sawLoading || reload) && isLoaded(tab)) finish(true);
    }
    const check = async () => {
      if (checking) return;
      checking = true;
      try {
        const tab = await browser.tabs.get(tabId);
        if (settled) return;
        if (tab.status === 'loading') {
          sawLoading = true;
          const documents = tabDocuments.get(tabId);
          if (parsedGrace && documents !== documentsBefore) {
            if (parsed && parsed.documents !== documents) parsed = null;
            if (!parsed && domParsed(await pageState(tabId))) parsed = { documents, at: Date.now() };
            if (parsed && Date.now() - parsed.at >= ACTION_LOAD_GRACE_MS) finish(false);
          }
        }
        else if ((sawLoading || reload) && isLoaded(tab)) finish(true);
        else if ((sawLoading || reload) && tab.status === 'complete' && tab.url?.startsWith('about:')
          && await loadedPageUrl(tabId)) finish(true);
      } catch (e) {
        finish(false, e);
      } finally {
        checking = false;
      }
    };
    const deadline = setTimeout(() => finish(false), timeout);
    browser.tabs.onUpdated.addListener(listener);
    Promise.resolve().then(startNavigation).then(() => {
      if (!settled) poll = setInterval(check, 200);
    }, e => finish(false, e));
  });
}

async function navigateTab(url, tabId, expectTitle, authorization) {
  let targetTabId = null;
  try {
    targetTabId = tabId || (await getActiveTabId());
    if (!targetTabId) return noActiveTab('No active tab');
    const target = urlWithoutFragment(url);
    const sameUrl = target !== null && target === urlWithoutFragment((await browser.tabs.get(targetTabId)).url);

    let loaded = true;
    // #561: when the load wait ends unloaded (its deadline, or #601's grace after a parsed DOM),
    // started says whether a document started in the tab since
    // the navigation began. Only then is the page asked: before that, the document left behind answers.
    let started = false, page = null;
    const requestBefore = mainFrameStatus.get(targetTabId);
    if (sameUrl && url.includes('#')) {
      // Same-document (fragment) navigation: no new load, so no status 'complete'.
      requireTabAdmission(authorization);
      await browser.tabs.update(targetTabId, { url });
    } else {
      const documents = tabDocuments.get(targetTabId);
      loaded = await waitForTabLoad(targetTabId, () => { requireTabAdmission(authorization); return browser.tabs.update(targetTabId, { url }); }, { reload: sameUrl, parsedGrace: true });
      started = !loaded && tabDocuments.get(targetTabId) !== documents;
      if (started) page = await pageState(targetTabId);
    }

    // Check if page title matches expectation (catches silent redirects)
    const parsed = domParsed(page);
    const result = loaded || parsed ? { ok: true, url } : { ok: false, timedOut: true, url };
    if (page?.readyState === 'interactive') result.load_pending = true;
    // #366: the inert blank tab of new_tab_stalled also ignores a later navigation.
    if (!loaded && !parsed && !url.startsWith('about:')) {
      const tab = await browser.tabs.get(targetTabId);
      if (tab.url === 'about:blank' && tab.status === 'complete' && (started || !await loadedPageUrl(targetTabId))) {
        Object.assign(result, {
          code: 'navigation_stalled', retryable: false,
          hint: 'The tab is still about:blank after the load timeout. '
            + 'Do not repeat the navigation or open another tab. ' + STALLED_TAB_HINT,
        });
      }
    }
    if (result.timedOut && !result.code) Object.assign(result, timedOutWaitingFor(targetTabId, requestBefore));
    if (expectTitle) {
      const tab = await browser.tabs.get(targetTabId);
      const title = tab.title || '';
      const match = title.toLowerCase().includes(expectTitle.toLowerCase());
      result.title = title;
      if (!match) {
        result.warning = `Title "${title}" does not contain expected "${expectTitle}" — possible redirect`;
        result.redirected = true;
      }
    }
    return result;
  } catch (e) {
    return await tabApiError(targetTabId, e);
  }
}

// Switches the user's view: only for an explicit request (browser_tabs select).
async function switchTab(tabId, authorization) {
  try {
    requireTabAdmission(authorization);
    await browser.tabs.update(tabId, { active: true });
    return { ok: true };
  } catch (e) {
    return await tabApiError(tabId, e);
  }
}

// The recovery advice of new_tab_stalled and navigation_stalled (#366).
// Retrying cannot help: the browser itself has to be fixed first.
const STALLED_TAB_HINT = 'Retrying will not fix this: the browser needs an update, a restart or another fix first. '
  + 'Check browser_status(diagnostics=true) for a runtime/installed build mismatch, then tell the user '
  + 'that the browser cannot load new pages and ask them to save their work and restart or update it, '
  + 'or fix it another way. Do not retry until they say it is fixed. '
  + 'A pending browser update is one possible cause, not a confirmed diagnosis.';

// Opens an agent-owned tab in the background. Immediate by default. With wait, resolves once the
// tab loads (or the timeout passes, leaving the tab open) and reports the actual URL, so
// redirects are visible. A page whose DOM is parsed is ok with load_pending, at the timeout
// (#561) or a grace period after it was parsed (#601).
// #605: what a load that timed out still waits for, from the main-frame request sent since it
// began (not requestBefore): 'response' while that request has no answer, 'page' once it has one
// but no new document has parsed its DOM. Nothing when no request was seen.
function timedOutWaitingFor(tabId, requestBefore) {
  const request = mainFrameStatus.get(tabId);
  if (!request || request === requestBefore || request.answered == null) return {};
  if (!request.answered) {
    return { waiting_for: 'response', hint: 'The server has not answered the request yet, and the tab still '
      + 'waits for it. The URL is not known to be wrong: read the page again shortly, or repeat the '
      + 'navigation once if it never arrives.' };
  }
  return { waiting_for: 'page', hint: `The server answered (HTTP ${request.statusCode}), but the page has not `
    + 'been parsed yet: it may still be arriving, or wait on a blocking script. Read it again shortly '
    + 'instead of repeating the navigation.' };
}

// How long the bridge lets a marker tab settle before it loads the real URL is zero: Zen files a
// background tab into the marker's space while addTab runs. Recorded so a listing can say where a
// tab was opened; the browser never reports a tab's space, so this is a fact about creation only.
const tabSpaces = new Map();
// Marker URLs are the only way a WebExtension can ask Zen for a space: Space Routing matches URLs,
// and one generated rule per container sends the marker to the space bound to that container.
const spaceMarkerUrl = cookieStoreId => `about:blank#kitsune-space=${cookieStoreId};`;

// The window a new tab opens in: the normal window the user focused last, also while they are in
// another app. Without a windowId, Zen 1.25b puts the tab in its first window, which is not the one
// the user looks at after Zen started with a URL or opened a link from another app (#705).
// Zen focuses an agent window it creates even while the user is in another app, so an agent window
// gives way to the user's normal window focused most recently before it. Null (a popup, a private
// window, whose storage is not the default cookie store's, or no window) leaves the choice to the browser.
const isNewTabWindow = w => w.type === 'normal' && !w.incognito;
async function lastFocusedWindowId() {
  try {
    const focused = await browser.windows.getLastFocused();
    if (!agentWindowRecord(focused.id)) return isNewTabWindow(focused) ? focused.id : null;
    for (const windowId of [...windowFocusOrder].reverse()) {
      if (agentWindowRecord(windowId)) continue;
      const win = await browser.windows.get(windowId).catch(() => null);
      if (win && isNewTabWindow(win)) return win.id;
    }
    return null;
  } catch {
    return null;
  }
}

async function createTab(url, { wait = false, timeout = 15000, ownerId = null, cookieStoreId = null,
  spaceMarker = null, space = null } = {}) {
  if (agentPaused) {
    return tabError('The user stopped the agent, so no tab was opened', 'agent_paused',
      { space: space ?? null }, false);
  }
  try {
    const target = url || 'about:blank';
    const opened = spaceMarker || target;
    const createProps = { url: opened, active: false };
    if (cookieStoreId) createProps.cookieStoreId = cookieStoreId;
    const windowId = await lastFocusedWindowId();
    // The chosen window may close before tabs.create; then the browser picks one.
    const tab = windowId == null ? await browser.tabs.create(createProps)
      : await browser.tabs.create({ ...createProps, windowId }).catch(() => browser.tabs.create(createProps));
    markAgentTab(tab.id, ownerId);
    noteTab(tab);
    if (space) tabSpaces.set(tab.id, space);
    if (opened !== target) {
      // Zen has already filed the tab by the marker's route; the real URL loads inside that space.
      await browser.tabs.update(tab.id, { url: target }).catch(() => {});
    }
    if (!wait) return { ok: true, tabId: tab.id };
    // A new tab has no previous document, so any non-about: 'complete' is the destination.
    const loaded = target.startsWith('about:')
      || await waitForTabLoad(tab.id, () => {}, { reload: true, timeout, parsedGrace: true, newTab: true });
    // For the same reason, the page that answers after a timeout is the destination's.
    const page = loaded ? null : await pageState(tab.id);
    const parsed = domParsed(page);
    const current = await browser.tabs.get(tab.id);
    const shownUrl = current.url.startsWith('about:') && !target.startsWith('about:')
      && (loaded ? await loadedPageUrl(tab.id) : parsed && page.url) || current.url;
    const result = {
      ok: loaded || parsed, ...(loaded || parsed ? {} : { timedOut: true }),
      ...(page?.readyState === 'interactive' ? { load_pending: true } : {}),
      tabId: tab.id, url: shownUrl, status: current.status,
    };
    // #366: an old browser process after an on-disk update can create inert blank tabs.
    // This is an observed symptom, not proof of an update mismatch. Keep the created id
    // (including for batch newTabs), do not retry creation or steal focus to wake it.
    if (!loaded && shownUrl === 'about:blank' && current.status === 'complete') {
      Object.assign(result, {
        code: 'new_tab_stalled', retryable: false,
        hint: 'The tab was created, but is still about:blank after the load timeout. '
          + 'Do not open another tab; inspect or close the created one. ' + STALLED_TAB_HINT,
      });
    }
    if (result.timedOut && !result.code) Object.assign(result, timedOutWaitingFor(tab.id));
    return result;
  } catch (e) {
    return { error: e.message };
  }
}

// How long a forced close waits for the page to disarm beforeunload; a hung page still closes.
const NEUTER_UNLOAD_WAIT_MS = 8000;

// Closes a tab the agent owns. A user tab needs userTabApproved, which only the bridge sets, after
// the user approved that close with the confirm token of its user_tab refusal.
async function closeTab(tabId, authorization = {}) {
  const { force = false, userTabApproved = false } = authorization;
  try {
    if (!agentTabs.has(tabId) && !userTabApproved) {
      const tab = await browser.tabs.get(tabId);
      return tabError(`Tab ${tabId} was not opened by the agent, so it was not closed`, 'user_tab',
        { tabId, url: tab.url, title: tab.title }, false);
    }
    if (force) {
      let timer;
      await Promise.race([forwardToContent('neuterUnload', { ...authorization, tabId }).catch(() => {}),
        new Promise(resolve => { timer = setTimeout(resolve, NEUTER_UNLOAD_WAIT_MS); })]);
      clearTimeout(timer);
    }
    requireTabAdmission(authorization);
    await browser.tabs.remove(tabId);
    return { ok: true };
  } catch (e) {
    return await tabApiError(tabId, e);
  }
}

// A trusted OS click lands on whatever the screen shows, so a target tab that is not shown is
// activated for the click; the bridge restores previousTabId right after it (restoreActiveTab).
// Ownership is checked before showing the target; the tab it hides is checked for user input.
const TRUSTED_CLICK_PAINT_MS = 150;
// tabId -> { windowId, until }: tabs screenPointForClick showed, until restoreActiveTab, another
// tab of their window is shown, or TRUSTED_SHOWN_MAX_MS (a bridge that never restored them).
const trustedShownTabs = new Map();
const TRUSTED_SHOWN_MAX_MS = 60000;
browser.tabs.onActivated?.addListener(({ tabId, windowId }) => {
  for (const [shown, entry] of trustedShownTabs) {
    if (entry.windowId === windowId && shown !== tabId) trustedShownTabs.delete(shown);
  }
});
// How long a shown tab may take to get a size on screen, polling this often.
const TRUSTED_CLICK_LAYOUT_WAIT_MS = 1000;
const TRUSTED_CLICK_LAYOUT_POLL_MS = 50;
async function screenPointForClick(params) {
  let previousTabId = null;
  let tab;
  try {
    tab = await browser.tabs.get(params.tabId);
    if (!tab.active) {
      const [shown] = await browser.tabs.query({ windowId: tab.windowId, active: true });
      const busy = shown && await userActiveError(shown.id);
      if (busy) return busy;
      previousTabId = shown?.id ?? null;
      requireTabAdmission(params);
      await browser.tabs.update(tab.id, { active: true });
      requireTabAdmission(params);
      trustedShownTabs.set(tab.id, { previousTabId, ownerId: params.ownerId, windowId: tab.windowId, until: Date.now() + TRUSTED_SHOWN_MAX_MS });
      await new Promise(resolve => setTimeout(resolve, TRUSTED_CLICK_PAINT_MS));
    }
  } catch (e) {
    return await tabApiError(params.tabId, e);
  }
  let point;
  const inputStartedAt = Date.now();
  try {
    point = await tabNotShownError(tab.id) || await zoomedScreenPoint(params);
    if (point.error) return point;
    // The bridge checks that this window is the one at the click point (#336).
    const win = await browser.windows.get(tab.windowId).catch(() => null);
    if (win) point = { ...point, window: { left: win.left, top: win.top, width: win.width, height: win.height } };
    requireTabAdmission(params);
    rememberOwnershipInput(tab.id, 'click', inputStartedAt, 2000, params.modifiers);
    if (previousTabId == null) return params[TAB_ADMISSION] ? { ...point, tabId: tab.id } : point;
    return { ...point, tabId: params.tabId, previousTabId };
  } finally {
    if (previousTabId != null && (!point || point.error)) {
      await restoreActiveTab(previousTabId, params.tabId, params.ownerId);
    }
  }
}

// tab_not_shown while the tab reports no size on screen: its window shows no page, as during
// Zen's first-run welcome screen (#360), so the page has no box to click. null once it has one.
async function tabNotShownError(tabId) {
  const deadline = Date.now() + TRUSTED_CLICK_LAYOUT_WAIT_MS;
  try {
    while (true) {
      const { width, height } = await browser.tabs.get(tabId);
      if (width !== 0 && height !== 0) return null;
      if (Date.now() >= deadline) {
        return tabError(`Tab ${tabId} has no size on screen; no OS input was sent`, 'tab_not_shown',
          { ...await tabState(tabId), width, height });
      }
      await new Promise(resolve => setTimeout(resolve, TRUSTED_CLICK_LAYOUT_POLL_MS));
    }
  } catch (e) {
    return await tabApiError(tabId, e);
  }
}

// Content measures in the page's zoomed CSS pixels; screenPoint converts with the tab's zoom (#307).
async function zoomedScreenPoint(params) {
  const tabId = params.tabId || await getActiveTabId();
  if (!tabId) return noActiveTab('No active tab found');
  let zoom;
  try {
    zoom = await browser.tabs.getZoom(tabId);
  } catch (e) {
    return await tabApiError(tabId, e);
  }
  return await forwardToContent('screenPoint', { ...params, tabId, zoom });
}

// Restore the previous view only while the temporary transition is still valid and idle.
async function restoreActiveTab(tabId, from, ownerId) {
  const shownForInput = trustedShownTabs.get(from);
  if (!shownForInput || shownForInput.previousTabId !== tabId || shownForInput.ownerId !== ownerId) {
    return { ok: true, restored: false };
  }
  try {
    const shown = await browser.tabs.get(from);
    if (!shown.active || await userActiveError(from)) return { ok: true, restored: false };
    // Activity queries yield: the user may have switched away (and even back) meanwhile.
    // Do not restore an invalidated transition or consume a newer client's preparation.
    const current = await browser.tabs.get(from);
    if (!current.active || trustedShownTabs.get(from) !== shownForInput) return { ok: true, restored: false };
    trustedShownTabs.delete(from);
    await browser.tabs.update(tabId, { active: true });
    return { ok: true, restored: true };
  } catch (e) {
    return await tabApiError(tabId, e);
  } finally {
    // Busy cleanup is final too: a delayed retry must not switch the view after release.
    if (trustedShownTabs.get(from) === shownForInput) trustedShownTabs.delete(from);
  }
}

function reloadExtensionAction() {
  // Defer the reload so we can ack first — the WS dies the moment we reload,
  // and the bridge's pending future would otherwise hang. The new background
  // script comes up cold and reconnects via the existing onclose backoff.
  setTimeout(() => {
    try { browser.runtime.reload(); } catch (e) { console.error('[Kitsune] Reload failed:', e); }
  }, 100);
  return { ok: true, reloading: true };
}

// How long wakeTab waits for a woken tab's page to answer the content script, polling this often.
const WAKE_TAB_TIMEOUT_MS = 15000;
const WAKE_TAB_POLL_MS = 100;

async function wakeTab(tabId, authorization) {
  // Reload a discarded tab and wait until its page can be scripted. Idempotent — returns
  // immediately if the tab is already alive. Use before sending commands to a
  // tab that may have been idle long enough for Zen's Tab Unloader to discard.
  if (!tabId) return { error: 'wakeTab requires tabId' };
  try {
    const tab = await browser.tabs.get(tabId);
    if (!tab.discarded) {
      return { ok: true, woken: false, discarded: false };
    }
    markReload(tabId);
    const since = Date.now();
    const deadline = since + WAKE_TAB_TIMEOUT_MS;
    requireTabAdmission(authorization);
    await browser.tabs.reload(tabId);
    // The last completed check; one the deadline cut short observed nothing and keeps it.
    let page = {};
    while (Date.now() < deadline) {
      page = await wokenPageState(tabId, since, deadline) ?? page;
      if (page.ready) return { ok: true, woken: true, ready: true };
      if (page.unscriptable) return { ok: true, woken: true, ready: false, unscriptable: true, state: page.state };
      const remaining = deadline - Date.now();
      if (remaining > 0) await new Promise(r => setTimeout(r, Math.min(WAKE_TAB_POLL_MS, remaining)));
    }
    const state = await tabState(tabId);
    // The last check found the woken page loaded, but nothing answered after injection.
    return { ok: true, woken: true, ready: false, timedOut: true,
      state: page.noReceiver && state ? { ...state, reason: 'no_receiver' } : state };
  } catch (e) {
    return e.tabAdmissionResult || { error: e.message };
  }
}

// Gecko first restores a woken tab's discarded document as a placeholder, reporting it complete
// at about:blank or with the tab's URL and title before the reload replaces it; a command that
// reached it would be lost with it. So the woken page counts only once the tab reported loading
// after the wake (`since`), then complete. It is ready when it answers the content script and
// is still that complete load afterwards; it is final (unscriptable) when it refuses injection.
// A page that accepts injection but does not answer is not ready (noReceiver); the next check
// tries again, until the wake's deadline. null: the deadline left no time for a confirming ping.
async function wokenPageState(tabId, since, deadline) {
  const tab = await browser.tabs.get(tabId);
  const load = tabLoads.get(tabId);
  if (tab.discarded || tab.status !== 'complete' || !(load?.at >= since && load.complete)) return {};
  try {
    await ensureContentScript(tabId, deadline);
  } catch (e) {
    if (e instanceof NoContentReceiver) return e.pings ? { noReceiver: true } : null;
    const httpStatus = await waitForHttpStatus(tabId, tab.url, since);
    return { unscriptable: true,
      state: { ...await tabState(tabId), title: tab.title, ...(httpStatus ? { httpStatus } : {}) } };
  }
  const after = await browser.tabs.get(tabId);
  return { ready: after.status === 'complete' && tabLoads.get(tabId) === load };
}

// == Forward to Content Script ==

// Error contract (see docs/api-reference.md#action-errors): `error` keeps its text; code,
// retryable, hint and state are machine-readable. retryable is false when the message may
// have reached the page, so its outcome is unknown; the bridge relaxes that for reads.
// error_page is never retryable: nothing reached the page, but repeating cannot succeed.
const TAB_FAILURE_HINTS = {
  window_unavailable: 'List windows with browser_windows and target an open window with available tabs.',
  tab_closed: 'The tab no longer exists; list tabs with browser_tabs and target an open tab.',
  tab_unavailable: 'The browser did not answer for this tab, which is not proof it closed: retry once, ' +
    'then list tabs again and use the tab id that listing returns.',
  tab_unloaded: 'The tab was unloaded; wake it with browser_wake_tab, then take a new browser_snapshot.',
  navigating: 'The tab is loading a new document; wait for it with browser_wait_for, then take a new browser_snapshot.',
  content_unavailable: 'The page did not answer; inspect it with browser_snapshot before repeating the action.',
  restricted_page: 'Browser-internal pages cannot be scripted; navigate the tab to a web page or target another tab.',
  error_page: 'The page has no scriptable document (often an error response with an empty body), so reading it again fails the same way; check state.httpStatus and state.title, then navigate the tab elsewhere or target another tab.',
  host_permission_denied: 'Firefox does not let Kitsune script this site. For state.reason not_granted, allow its site access in about:addons → Kitsune → Permissions; restricted_domain sites (addons.mozilla.org, …) are closed to all extensions, so use another tab.',
  user_tab_read_only: 'Open a tab of your own with browser_tabs action=new and this URL, or request this tab ' +
    'with browser_tabs action=request. Reads work; those that scroll it (element or full-page screenshots, ' +
    'find load_more) only while it is not shown.',
  user_tab: 'The agent did not open this tab (owned: false in browser_tabs list), so it stays open. Leave it, ' +
    'or ask the user and repeat a direct browser_tabs close with the confirm_token that call returns.',
  user_active: 'The user is using this tab (state.reason); nothing was done. Retry in a few seconds, ' +
    'work in a tab you opened, or ask the user.',
  tab_not_shown: 'The browser shows no page in this tab\'s window. Ask the user to finish or close whatever ' +
    'hides the page (for example, Zen\'s first-run welcome screen), then retry.',
  // Matches the bridge's browser_window_unavailable diagnosis hint.
  browser_window_unavailable: 'Open a normal browser window in the profile where Kitsune is installed (private windows need Run in Private Windows in about:addons), or pass tab_id.',
};

// Without an active tab Kitsune sees no usable window: all are closed, or only private windows
// it may not use are open.
const noActiveTab = message => tabError(message, 'browser_window_unavailable');

// Mozilla's default extensions.webextensions.restrictedDomains: no extension may script them.
const RESTRICTED_DOMAINS = new Set([
  'accounts-static.cdn.mozilla.net', 'accounts.firefox.com', 'addons.cdn.mozilla.net', 'addons.mozilla.org',
  'api.accounts.firefox.com', 'content.cdn.mozilla.net', 'discovery.addons.mozilla.org', 'install.mozilla.org',
  'oauth.accounts.firefox.com', 'profile.accounts.firefox.com', 'support.mozilla.org', 'sync.services.mozilla.com',
]);

// Gecko refuses injection into a page's own error documents with the same message as into a
// site Kitsune may not script, so tell the latter apart by its host.
async function hostPermissionDenial(url) {
  const { protocol, hostname } = new URL(url);
  if (RESTRICTED_DOMAINS.has(hostname)) return 'restricted_domain';
  const granted = await browser.permissions?.contains({ origins: [`${protocol}//${hostname}/*`] })
    .catch(() => true);
  return granted === false ? 'not_granted' : null;
}

async function tabState(tabId) {
  const found = await tabExists(tabId);
  if (found.tab) {
    const tab = found.tab;
    return { tabId, url: tab.url, status: tab.status, ...(tab.discarded ? { discarded: true } : {}) };
  }
  if (found.closed) return null;
  return { tabId, unknown: true, reason: found.error };
}

// null when the state is usable, the refusal to return when it is not. Closed and unknown are
// different answers: only the first means the tab is gone.
function tabStateError(state, tabId) {
  if (!state) return tabError(`Tab ${tabId} no longer exists`, 'tab_closed', { tabId });
  if (state.unknown) return tabUnavailableError(tabId, state.reason, null);
  return null;
}

function tabError(message, code, state, retryable = true) {
  return { error: message, code, retryable, hint: TAB_FAILURE_HINTS[code], state };
}
// The browser refused to answer for a tab without saying it is gone (private window tab, extension
// reloading, timeout). Reporting this as closed is how an agent starts over and loses a live tab.
function tabUnavailableError(tabId, reason, action) {
  return tabError(`The browser did not answer for tab ${tabId}`, 'tab_unavailable',
    { tabId, action, reason }, true);
}

const WINDOW_ACTIONS = new Set(['closeWindow', 'focusWindow', 'resizeWindow']);
// A window action is refused for any tab in the window it cannot write, and a new tab opens in
// that same window, so the user_tab_read_only hint's new tab would not help.
const WINDOW_READ_ONLY_HINT = 'This window holds a tab this client cannot write, so nothing was done. ' +
  'Window actions (close, focus, resize) work only in a window that holds only this client\'s tabs; ' +
  'a new tab opens in this same window, so it does not help.';
function userTabReadOnlyError(message, state) {
  const result = tabError(message, 'user_tab_read_only', state, false);
  return WINDOW_ACTIONS.has(state.action) ? { ...result, hint: WINDOW_READ_ONLY_HINT } : result;
}

async function tabFailure(tabId, message, dispatched) {
  const state = await tabState(tabId);
  const refusal = tabStateError(state, tabId);
  if (refusal) return refusal;
  const code = state.discarded ? 'tab_unloaded' : state.status === 'loading' ? 'navigating' : 'content_unavailable';
  return tabError(message, code, state, !dispatched);
}

// The status of the tab's url, from a request started at or after `since`.
function httpStatusFor(tabId, url, since = -Infinity) {
  const seen = mainFrameStatus.get(tabId);
  return seen && seen.at >= since && seen.url.split('#')[0] === url.split('#')[0] ? seen.statusCode : undefined;
}

// The tab's document is about to be replaced: forget its status, so only the new response counts.
function markReload(tabId) {
  mainFrameStatus.delete(tabId);
  tabReloads.set(tabId, Date.now());
}

// How long after a wake or reload a refused injection may still be the old document.
const RELOAD_SETTLE_MS = 5000;

// Firefox can deliver a response's webRequest events after tabs reports its page complete
// (3-20 ms late, mostly on the first loads after the browser starts).
const MAIN_FRAME_STATUS_WAIT_MS = 1000;

// Resolves the status recorded for the tab's url (see httpStatusFor), waiting up to
// MAIN_FRAME_STATUS_WAIT_MS for it to be recorded; undefined on timeout or when the tab closes.
function waitForHttpStatus(tabId, url, since = -Infinity) {
  const known = httpStatusFor(tabId, url, since);
  if (known !== undefined) return Promise.resolve(known);
  return new Promise(resolve => {
    if (!mainFrameStatusWaiters.has(tabId)) mainFrameStatusWaiters.set(tabId, new Set());
    const waiters = mainFrameStatusWaiters.get(tabId);
    const finish = status => {
      clearTimeout(deadline);
      waiters.delete(notify);
      if (!waiters.size) mainFrameStatusWaiters.delete(tabId);
      resolve(status);
    };
    const notify = closed => {
      const status = closed ? undefined : httpStatusFor(tabId, url, since);
      if (closed || status !== undefined) finish(status);
    };
    const deadline = setTimeout(() => finish(undefined), MAIN_FRAME_STATUS_WAIT_MS);
    waiters.add(notify);
  });
}

const isLoadedWebPage = state =>
  state && !state.discarded && state.status === 'complete' && /^https?:/i.test(state.url);

// An http(s) page that loaded but refuses injection is a document the browser rendered
// itself, such as an error response with an empty body or a PDF/JSON viewer; retrying cannot
// reach it. It may instead be an old document about to be replaced (navigating): within
// RELOAD_SETTLE_MS of a wake or reload, unless a response since then is an error, and when a
// 2xx response only arrives while the status is awaited.
async function injectionFailure(tabId, e) {
  const message = `Cannot inject content script: ${e.message}`;
  let state = await tabState(tabId);
  if (!isLoadedWebPage(state)) return await tabFailure(tabId, message, false);
  const denied = await hostPermissionDenial(state.url);
  if (denied) return tabError(message, 'host_permission_denied', { ...state, reason: denied });
  const reloadedAt = tabReloads.get(tabId);
  const settling = Date.now() - reloadedAt < RELOAD_SETTLE_MS;
  const since = settling ? reloadedAt : -Infinity;
  const known = httpStatusFor(tabId, state.url, since);
  if (known === undefined) {
    await waitForHttpStatus(tabId, state.url, since);
    state = await tabState(tabId);
    if (!isLoadedWebPage(state)) return await tabFailure(tabId, message, false);
  }
  const httpStatus = httpStatusFor(tabId, state.url, since);
  const withStatus = httpStatus ? { httpStatus } : {};
  if (!(httpStatus >= 400) && (settling || (known === undefined && httpStatus !== undefined))) {
    return tabError(message, 'navigating', { ...state, ...withStatus });
  }
  const { title } = await browser.tabs.get(tabId).catch(() => ({}));
  const page = httpStatus >= 400 ? `an HTTP ${httpStatus} error response` : 'a page';
  return tabError(`The tab shows ${page} with no scriptable document. ${message}`, 'error_page',
    { ...state, title, ...withStatus }, false);
}

// An error response has no text of its own; report it as an empty page.
async function getPageText(params) {
  const result = await forwardToContent('getPageText', params);
  if (result.code !== 'error_page' || params.selector || !(result.state.httpStatus >= 400)) return result;
  const { tabId, url, title, httpStatus } = result.state;
  return { text: '', empty: true, httpStatus, tabId, url, title };
}

// Tab APIs fail opaquely; name the common case of a tab that no longer exists.
async function tabApiError(tabId, e) {
  if (e.tabAdmissionResult) return e.tabAdmissionResult;
  if (tabId != null) {
    const state = await tabState(tabId);
    const refusal = tabStateError(state, tabId);
    if (refusal) return { ...refusal, error: refusal.code === 'tab_closed' ? e.message : refusal.error };
  }
  return { error: e.message };
}

// A target that vanished while the tab loads is a navigation race, not a missing element.
async function withTabState(tabId, response) {
  const state = { ...response.state, ...(await tabState(tabId) || { tabId }) };
  if (state.status === 'loading' && (response.code === 'not_found' || response.code === 'stale_ref')) {
    // The loading document replaces any current ref the stale_ref suggested.
    const { currentRef, ...rest } = state;
    return { ...response, code: 'navigating', hint: TAB_FAILURE_HINTS.navigating,
      state: { ...rest, cause: response.code } };
  }
  return { ...response, state };
}

// A successful injection does not prove a receiver (#291). For example, Gecko refuses every message
// to a tab it marks pending while injection still succeeds, finding the content script initialized.
// pings: how many confirming pings went unanswered (none when the deadline left no time).
class NoContentReceiver extends Error {
  constructor(message, pings) {
    super(message);
    this.pings = pings;
  }
}

// With a deadline (wakeTab), how long one ping may wait for its answer.
const CONTENT_PING_TIMEOUT_MS = 1000;
// After an injection, how long the content script has to answer a ping, polling this often.
const CONTENT_CONFIRM_MS = 500;
const CONTENT_CONFIRM_POLL_MS = 50;

// Whether the tab's current document answers a ping from the current content script, within
// budgetMs (Infinity waits for the answer). Inactive documents never answer.
async function pingContent(tabId, budgetMs, frameId = 0) {
  if (!(budgetMs > 0)) return false;
  const ping = browser.tabs.sendMessage(tabId, { action: 'ping' }, { frameId }).catch(() => null);
  let timer;
  const reply = budgetMs === Infinity ? await ping
    : await Promise.race([ping, new Promise(resolve => { timer = setTimeout(() => resolve(null), budgetMs); })]);
  clearTimeout(timer);
  return reply?.ok === true && reply.version >= EXPECTED_CONTENT_VERSION;
}

// Injects the content script unless the page already answers, then confirms that it answers.
// Throws the injection's error if the page refuses it, or NoContentReceiver if nothing answers.
// With a deadline, every ping ends by it; the injection is one browser call it cannot cut short.
// Without one, the first ping waits for its answer, as a busy page answers late.
async function ensureContentScript(tabId, deadline = Infinity, frameId = 0, authorization) {
  const firstBudget = deadline === Infinity ? Infinity : Math.min(CONTENT_PING_TIMEOUT_MS, deadline - Date.now());
  if (await pingContent(tabId, firstBudget, frameId)) return;
  requireTabAdmission(authorization);
  await browser.tabs.executeScript(tabId, { file: '/content/content.js', frameId });
  const confirmBy = Math.min(Date.now() + CONTENT_CONFIRM_MS, deadline);
  let pings = 0;
  while (Date.now() < confirmBy) {
    pings++;
    if (await pingContent(tabId, confirmBy - Date.now(), frameId)) return;
    if (confirmBy - Date.now() <= CONTENT_CONFIRM_POLL_MS) break;
    await new Promise(r => setTimeout(r, CONTENT_CONFIRM_POLL_MS));
  }
  throw new NoContentReceiver('The content script was injected but the page did not answer', pings);
}

const MISSING_CONTENT_RECEIVER = 'Could not establish connection. Receiving end does not exist.';

// With the content script in every frame (all_frames), a message without a frameId reaches
// all of them and the first answer wins; page-level messages go to the top frame.
const TOP_FRAME = { frameId: 0 };

// ── Cross-origin frames (#343) ──
// A cross-origin frame's content is read by the content script running in that frame. Every
// document seeds its own ref generation (s<generation>e<n>), so the frame a ref belongs to is
// known from its generation: tabId -> Map(generation -> frameId). Unknown ones are top-frame.
const frameGenerations = new Map();
// tabId -> Map(frameId -> { parent: frameId, ref }): the frame showing a cross-origin frame
// and the ref of its frame element there, for screen points (screenPoint).
const frameParents = new Map();
// Frames read inside frames, at most this many cross-origin frames deep.
const CROSS_ORIGIN_FRAME_DEPTH = 3;
// How long a snapshot waits for the frames it reads, together; a frame that has not answered
// by then stays opaque.
const FRAME_READ_TIMEOUT_MS = 1500;
// Cross-origin frames one snapshot reads, in document order (ads and widgets can be many).
const CROSS_ORIGIN_FRAME_READS = 6;

function noteFrameRefs(tabId, snapshot, frameId) {
  const generations = new Set([...snapshot.matchAll(/\bs(\d+)e\d+\b/g)].map(m => m[1]));
  if (!generations.size) return;
  if (!frameGenerations.has(tabId)) frameGenerations.set(tabId, new Map());
  for (const generation of generations) frameGenerations.get(tabId).set(generation, frameId);
}

// The frame the (expanded) refs of params point into; 0 (top) without one.
function targetFrame(tabId, params) {
  for (const key of REF_PARAMS) {
    const generation = typeof params[key] === 'string' && /^\s*s(\d+)e\d+/.exec(params[key])?.[1];
    const frameId = generation && frameGenerations.get(tabId)?.get(generation);
    if (frameId) return frameId;
  }
  return 0;
}

// A screen point in a cross-origin frame: its point in the frame's viewport, converted by the
// frame showing it, up to the top frame. Errors (a covered frame) come from that frame.
async function frameScreenPoint(tabId, frameId, point, params) {
  for (let depth = 0; frameId && depth < CROSS_ORIGIN_FRAME_DEPTH; depth++) {
    const link = frameParents.get(tabId)?.get(frameId);
    if (!link) {
      return { error: 'The frame holding the target is no longer known; take a new browser_snapshot',
        code: 'stale_ref', retryable: true, hint: 'Take a new browser_snapshot and use its refs.' };
    }
    const revoked = tabAdmissionError(params);
    if (revoked) return revoked;
    point = await browser.tabs.sendMessage(tabId, { action: 'screenPoint', frame: link.ref,
      x: point.viewportX, y: point.viewportY, click: params.click, zoom: params.zoom,
      modifiers: params.modifiers }, { frameId: link.parent });
    if (!point || point.error) return point;
    frameId = link.parent;
  }
  if (frameId) return { error: 'Frame coordinates did not reach the page viewport', code: 'invalid_coordinates',
    retryable: false, hint: 'Use a target in a shallower frame; no OS point was authorized.' };
  return point;
}

// A read's budget for the cross-origin frames in it, shared with the frames inside them.
// answered: the frames that answered.
function frameReadBudget() {
  return { reads: CROSS_ORIGIN_FRAME_READS, deadline: Date.now() + FRAME_READ_TIMEOUT_MS, answered: new Set() };
}

// Where a read is: the frame of the document it reads, how many cross-origin frames deep that
// document is, and the read's budget. innerScope is the scope of a frame listed in it.
const innerScope = (scope, frame) => ({ ...scope, parent: frame.frameId, depth: scope.depth + 1 });

// readFrame's answer for a frame the browser refused to script or message: one removed from
// the page, for example, unlike a frame that is still loading or busy.
const FRAME_GONE = Symbol('frame gone');

// One frame's answer to message, injecting the content script into it first: frames get it
// only when a read reaches them. null when it does not answer by deadline, FRAME_GONE above.
async function readFrame(tabId, frameId, message, deadline) {
  let timer;
  const read = (async () => {
    await ensureContentScript(tabId, deadline, frameId);
    return await browser.tabs.sendMessage(tabId, message, { frameId });
  })().catch(e => e instanceof NoContentReceiver ? null : FRAME_GONE);
  const child = await Promise.race([read, new Promise(resolve => {
    timer = setTimeout(() => resolve(null), Math.max(0, deadline - Date.now()));
  })]);
  clearTimeout(timer);
  if (child === FRAME_GONE) return child;
  return child && typeof child === 'object' && !child.error ? child : null;
}

// Reads the cross-origin frames a document lists ({ ref, frameId } each, in document order),
// each with await message(frame), in parallel: at most the budget's reads, each by its
// deadline. refsOf(child, frame) is the text holding the refs of a frame's answer, or null when
// the answer is not this read's. Returns the frames read with their answers (read) and how many
// were left out (unread); a document CROSS_ORIGIN_FRAME_DEPTH frames deep reads none (tooDeep).
// A frame the browser no longer finds is forgotten, so deltas stop reading it (knownFrameDeltas).
async function readFrames(tabId, frames, scope, message, refsOf) {
  if (scope.depth >= CROSS_ORIGIN_FRAME_DEPTH) return { read: [], unread: 0, tooDeep: true };
  const { budget } = scope;
  const reading = frames.slice(0, Math.max(0, budget.reads));
  budget.reads -= reading.length;
  const children = await Promise.all(reading.map(async frame => {
    const child = await readFrame(tabId, frame.frameId, await message(frame), budget.deadline);
    if (child === FRAME_GONE) frameParents.get(tabId)?.delete(frame.frameId);
    const refs = child && child !== FRAME_GONE && refsOf(child, frame);
    if (typeof refs !== 'string') return null;
    budget.answered.add(frame.frameId);
    noteFrameRefs(tabId, refs, frame.frameId);
    if (!frameParents.has(tabId)) frameParents.set(tabId, new Map());
    frameParents.get(tabId).set(frame.frameId, { parent: scope.parent, ref: frame.ref });
    return child;
  }));
  return { read: reading.map((frame, i) => ({ frame, child: children[i] })).filter(({ child }) => child),
    unread: frames.length - reading.length, tooDeep: false };
}

function unreadFramesHint(unread, how) {
  return `${unread} more cross-origin frame${unread > 1 ? 's were' : ' was'} not read; ${how}`;
}

// The refs in a read's answer (every ref field), for noteFrameRefs.
function resultRefs(value) {
  if (Array.isArray(value)) return value.map(resultRefs).join(' ');
  if (!value || typeof value !== 'object') return '';
  return Object.entries(value).map(([key, item]) => key === 'ref' && typeof item === 'string' ? item : resultRefs(item))
    .join(' ');
}

// A cross-origin frame's results as the document showing it sees them (#354): bounds move into
// its top viewport by where the frame's viewport starts there (frame.offset), and CSS
// selectors, which would run in that document, are dropped; refs reach the frame. Link URLs
// (browser_dom's href) are redacted like snapshot URLs: another site's query can hold tokens.
function fromFrame(value, frame) {
  if (Array.isArray(value)) return value.map(item => fromFrame(item, frame));
  if (!value || typeof value !== 'object') return value;
  const [x, y] = frame.offset || [0, 0];
  return Object.fromEntries(Object.entries(value).flatMap(([key, item]) => {
    if (key === 'selector') return [];
    if (key === 'href' && typeof item === 'string') return [[key, redactHistoryUrl(item)]];
    if (key === 'bounds' && Array.isArray(item) && item.length === 4) {
      return [[key, [Math.round(item[0] + x), Math.round(item[1] + y), item[2], item[3]]]];
    }
    return [[key, fromFrame(item, frame)]];
  }));
}

// The frames a snapshot lists, with the index of each one's line (at).
function listedFrames(frames, lines) {
  return frames.map(frame => ({ ...frame, at: lines.findIndex(line => line.includes(`[ref=${frame.ref}]`)) }))
    .filter(frame => frame.at >= 0);
}

// Lists each frame's own snapshot (child) under the frame's line, indented one level deeper. A
// frame read reads [frame=cross_origin src=…] instead of [content=cross_origin …]; frames past
// the depth limit read content=too_deep.
function placeFrameSnapshots(result, lines, listed, { read, unread, tooDeep }) {
  if (tooDeep) for (const { at } of listed) lines[at] = lines[at].replace('[content=cross_origin', '[content=too_deep');
  let cuts = result.cuts;
  // Bottom up, so the line numbers of frames above stay valid.
  for (const { frame: { at }, child } of [...read].sort((a, b) => b.frame.at - a.frame.at)) {
    const indent = ' '.repeat(lines[at].search(/\S/) + 2);
    const inserted = child.snapshot.split('\n')
      .filter(line => line && line !== '- … truncated; scope with selector, ref or max_depth')
      .map(line => indent + line);
    lines[at] = lines[at].replace('[content=cross_origin', '[frame=cross_origin');
    lines.splice(at + 1, 0, ...inserted);
    if (cuts) {
      const childCuts = (child.cuts || []).filter(cut => cut > 0 && cut < inserted.length);
      cuts = [...cuts.map(cut => cut > at ? cut + inserted.length : cut),
        ...childCuts.map(cut => cut + at + 1)].sort((a, b) => a - b);
    }
    if (child.truncated) result.truncated = true;
    // A delta is unchanged when its frames' deltas are; an action inside a frame names its target there.
    if (child.unchanged !== true) delete result.unchanged;
    if (child.target_ref && !result.target_ref) result.target_ref = child.target_ref;
  }
  if (unread && !result.hint) result.hint = unreadFramesHint(unread, 'snapshot a frame\'s ref to read it.');
  return { ...result, snapshot: lines.join('\n'), ...(cuts ? { cuts } : {}) };
}

const snapshotRefs = child => typeof child.snapshot === 'string' ? child.snapshot : null;

// Lists each cross-origin frame's own snapshot under the frame's line (#343). Frames are read
// in parallel, at most CROSS_ORIGIN_FRAME_READS per snapshot in document order and each by one
// deadline; the others, and frames that do not answer, stay as they were.
async function withFrameSnapshots(tabId, response, params, scope) {
  const { frames, ...result } = response;
  if (!frames?.length || typeof result.snapshot !== 'string') return result;
  const lines = result.snapshot.split('\n');
  const listed = listedFrames(frames, lines);
  const reads = await readFrames(tabId, listed, scope, () => ({
    action: 'getSnapshot', maxChars: params.maxChars, text: params.text, observation: params.observation,
    boxes: params.boxes, collapse: params.collapse, absoluteUrls: true,
  }), snapshotRefs);
  reads.read = await Promise.all(reads.read.map(async ({ frame, child }) =>
    ({ frame, child: await withFrameSnapshots(tabId, child, params, innerScope(scope, frame)) })));
  return placeFrameSnapshots(result, lines, listed, reads);
}

// ── Deltas with cross-origin frames (#354) ──
// A delta (an action's, or browser_wait_for(time)'s sinceObservation) covers the page and its
// cross-origin frames. The document the action ran in (actionFrame) diffs against its baseline
// from right before the action; every other one against what the agent last saw of it (its last
// whole-page snapshot, lastObservation in the content script). Frames read before
// (frameParents) are diffed first: a frame whose delta lists changes keeps its line in its
// parent's delta (keepRefs), with that delta below it. A frame whose line a delta lists for
// another reason (a new frame) is read too, in full when nothing of it was seen before.
function deltaMode(params, frameId) {
  return params.delta && (params.actionFrame ?? 0) === frameId ? { delta: true }
    : { delta: false, sinceObservation: true, focusLastAction: false };
}

// Whether a frame's delta lists changes. A frame with nothing to diff against answers in full
// (with text, textWhenFull). That is a change when the action ran in the frame or the frame
// holds another document than when it was read before (a form it submitted, a sign-in step),
// but not when no snapshot showed it yet (browser_find, browser_forms or browser_dom read it).
function frameChanged(child, frame, params, replaced) {
  return !!child.snapshot && (child.delta ? true : !!child.target_ref || frame.frameId === params.actionFrame || replaced);
}

// Whether a frame's refs are of a document no read of the frame has seen.
function replacedDocument(tabId, refs, frameId) {
  const generations = frameGenerations.get(tabId);
  return ![...refs.matchAll(/\bs(\d+)e\d+\b/g)].some(m => generations?.get(m[1]) === frameId);
}

// The frames, by ref, whose delta lists changes.
function changedFrameRefs(deltas) {
  return [...deltas].filter(([, child]) => child.changed).map(([ref]) => ref);
}

// The deltas of the frames read before under the scope's document, by the ref of their frame
// there. The frames holding the action's document come first, so the budget never leaves it out.
async function knownFrameDeltas(tabId, params, scope) {
  const links = frameParents.get(tabId) || new Map();
  const path = new Set();
  for (let id = params.actionFrame, n = 0; id && n < CROSS_ORIGIN_FRAME_DEPTH; id = links.get(id)?.parent, n++) path.add(id);
  const known = [...links].filter(([, link]) => link.parent === scope.parent)
    .map(([frameId, { ref }]) => ({ ref, frameId }))
    .sort((a, b) => path.has(b.frameId) - path.has(a.frameId));
  const { read } = await readFrameDeltas(tabId, known, params, scope);
  return new Map(read.map(({ frame, child }) => [frame.ref, child]));
}

// Each frame's delta, after the deltas of the frames read before inside it; changed says
// whether it lists changes (frameChanged).
async function readFrameDeltas(tabId, frames, params, scope) {
  const inner = new Map();
  const replaced = new Map();
  const reads = await readFrames(tabId, frames, scope, async frame => {
    inner.set(frame.frameId, await knownFrameDeltas(tabId, params, innerScope(scope, frame)));
    return { action: 'getSnapshot', maxChars: params.maxChars, text: params.text, observation: params.observation,
      focusLastAction: params.focusLastAction, absoluteUrls: true, textWhenFull: true, ...deltaMode(params, frame.frameId),
      keepRefs: changedFrameRefs(inner.get(frame.frameId)) };
  }, (child, frame) => {
    const refs = snapshotRefs(child);
    // Before readFrames notes this answer's refs.
    if (refs != null) replaced.set(frame.frameId, replacedDocument(tabId, refs, frame.frameId));
    return refs;
  });
  reads.read = await Promise.all(reads.read.map(async ({ frame, child }) => {
    const changed = frameChanged(child, frame, params, replaced.get(frame.frameId));
    const merged = await withFrameDeltas(tabId, child, params, innerScope(scope, frame), inner.get(frame.frameId));
    return { frame, child: { ...merged, changed: changed || changedFrameRefs(inner.get(frame.frameId)).length > 0 } };
  }));
  return reads;
}

// Lists the deltas of the frames a delta lists under their lines: known, the frames' deltas
// read before this one (knownFrameDeltas).
async function withFrameDeltas(tabId, response, params, scope, known) {
  const { frames, ...result } = response;
  if (!frames?.length || typeof result.snapshot !== 'string') return result;
  const lines = result.snapshot.split('\n');
  const listed = listedFrames(frames, lines);
  const reads = await readFrameDeltas(tabId, listed.filter(frame => !known.has(frame.ref)), params, scope);
  reads.read.push(...listed.filter(frame => known.has(frame.ref)).map(frame => ({ frame, child: known.get(frame.ref) })));
  return placeFrameSnapshots(result, lines, listed, reads);
}

// ── browser_find, browser_forms and browser_dom in cross-origin frames (#354) ──
// The content script's browser_find cap.
const FIND_LIMIT = 20;

// Each frame's matches join the page's. A query that matched as a CSS selector in a document
// returns its matches unscored, and those win, as they do within one document; otherwise the
// best scores across the documents, then the shorter text (the more specific element), the
// page's first among equals.
async function withFrameFinds(tabId, response, query, scope) {
  const { frames, ...result } = response;
  if (!frames?.length || !Array.isArray(result.results)) return result;
  const { read, unread } = await readFrames(tabId, frames, scope, () => ({ action: 'find', query }),
    child => Array.isArray(child.results) ? resultRefs(child) : null);
  const children = await Promise.all(read.map(({ frame, child }) =>
    withFrameFinds(tabId, child, query, innerScope(scope, frame))));
  const all = [result.results, ...children.map((child, i) => fromFrame(child.results, read[i].frame))].flat();
  const bySelector = all.filter(match => match.score == null);
  const results = (bySelector.length ? bySelector
    : all.sort((a, b) => b.score - a.score || (a.text?.length ?? 0) - (b.text?.length ?? 0))).slice(0, FIND_LIMIT);
  const { hint, ...rest } = result;
  const hints = [results.length ? null : hint, unread ? unreadFramesHint(unread, 'browser_snapshot reads a frame by its ref.') : null];
  return { ...rest, results, ...(hints.some(Boolean) ? { hint: hints.filter(Boolean).join(' ') } : {}) };
}

// Each frame's fields follow the page's, with frame set to the frame's title or src (as
// unavailableFrames names it) unless a frame inside it is named. A frame read leaves
// unavailableFrames; frames inside it that were not read join it.
async function withFrameForms(tabId, response, scope, full = false) {
  const { frames, ...result } = response;
  if (!frames?.length || !Array.isArray(result.fields)) return result;
  const { read, unread, tooDeep } = await readFrames(tabId, frames, scope,
    () => ({ action: 'getFormFields', ...(full ? { full } : {}) }),
    child => Array.isArray(child.fields) ? resultRefs(child) : null);
  const children = await Promise.all(read.map(({ frame, child }) =>
    withFrameForms(tabId, child, innerScope(scope, frame), full)));
  const { unavailableFrames = [], ...rest } = result;
  const entries = new Map(unavailableFrames.map(entry => [entry.ref, entry]));
  if (tooDeep) for (const { ref } of frames) if (entries.has(ref)) entries.get(ref).content = 'too_deep';
  const readRefs = new Set(read.map(({ frame }) => frame.ref));
  const fields = [...result.fields];
  const unavailable = unavailableFrames.filter(entry => !readRefs.has(entry.ref));
  read.forEach(({ frame }, i) => {
    const entry = entries.get(frame.ref);
    const name = entry?.title || entry?.src || '';
    fields.push(...fromFrame(children[i].fields, frame).map(field => ({ ...field, frame: field.frame || name })));
    unavailable.push(...(children[i].unavailableFrames || []));
  });
  return { ...rest, fields, ...(unavailable.length ? { unavailableFrames: unavailable } : {}),
    ...(unread ? { hint: unreadFramesHint(unread, 'browser_snapshot reads a frame by its ref.') } : {}) };
}

// The content script's browser_dom cap, in characters of the tree's JSON, and its hint.
const DOM_TREE_LIMIT = 20000;
const DOM_TRUNCATED_HINT = 'Tree cut at 20,000 chars; scope it with selector, ref or max_depth, or use browser_snapshot.';

// Each frame's tree becomes the child of its frame's node, which then has frame: 'cross_origin'
// instead of content. Frames are read to the depth left below their node and within what is
// left of the cap (limit); in document order, a frame's tree that no longer fits, or that has
// no room for even its root, is left out and the tree is truncated.
async function withFrameTrees(tabId, response, scope, maxDepth, limit = DOM_TREE_LIMIT) {
  const { frames, ...result } = response;
  if (!frames?.length || !result.tree) return result;
  let left = limit - JSON.stringify(result.tree).length;
  const depthBelow = frame => maxDepth - frame.depth - 1;
  const { read, unread, tooDeep } = await readFrames(tabId, frames.filter(frame => depthBelow(frame) >= 0), scope,
    frame => ({ action: 'getAccessibilityTree', depth: depthBelow(frame), limit: left }),
    child => child.tree ? resultRefs(child.tree) : child.truncated ? '' : null);
  const children = await Promise.all(read.map(({ frame, child }) =>
    withFrameTrees(tabId, child, innerScope(scope, frame), depthBelow(frame), left)));
  const nodes = new Map();
  (function index(node) {
    nodes.set(node.ref, node);
    (node.children || []).forEach(index);
  })(result.tree);
  if (tooDeep) for (const { ref } of frames) if (nodes.get(ref)?.content) nodes.get(ref).content = 'too_deep';
  read.forEach(({ frame }, i) => {
    const node = nodes.get(frame.ref);
    if (!node) return;
    const tree = fromFrame(children[i].tree, frame);
    const cost = tree ? JSON.stringify(tree).length + ',"children":[],'.length : Infinity;
    if (cost > left) {
      Object.assign(result, { truncated: true, hint: DOM_TRUNCATED_HINT });
      return;
    }
    left -= cost;
    delete node.content;
    Object.assign(node, { frame: 'cross_origin', children: [tree] });
    result.refs += children[i].refs || 0;
    if (children[i].truncated) Object.assign(result, { truncated: true, hint: DOM_TRUNCATED_HINT });
  });
  if (unread && !result.hint) result.hint = unreadFramesHint(unread, 'browser_dom with a frame\'s ref reads it.');
  return result;
}

// Public refs never reuse an index. Keep the generation-qualified ref private so the
// content script can still reject refs from another document or an earlier injection.
// short -> { tabId, ref, label, href }: label is the `role "name"` of the ref's snapshot line, which
// another document's same element is matched by (#459); href is a listed link's destination (#572).
const shortRefs = new Map();
const publicRefs = new Map();
// Retired aliases still answer other_document, not not_in_snapshot; bounded, oldest first.
// short -> its { tabId, label, href }.
const retiredShortRefs = new Map();
const RETIRED_SHORT_REFS_MAX = 4096;
// Retire aliases with their document/tab, without resetting the persisted monotonic counter.
function pruneShortRefs(tabId) {
  frameGenerations.delete(tabId);
  frameParents.delete(tabId);
  for (const [short, entry] of shortRefs) {
    if (entry.tabId !== tabId) continue;
    shortRefs.delete(short);
    publicRefs.delete(`${tabId}:${entry.ref}`);
    retiredShortRefs.set(short, { tabId, label: entry.label, href: entry.href, field: entry.field,
      documentUrl: entry.documentUrl });
  }
  for (const short of retiredShortRefs.keys()) {
    if (retiredShortRefs.size <= RETIRED_SHORT_REFS_MAX) break;
    retiredShortRefs.delete(short);
  }
}
// The params that may carry a ref, and a public ref's spelling.
const REF_PARAMS = ['ref', 'selector', 'from', 'to', 'toRef'];
// A short ref given alone or starting a >> chain (e12 >> xpath=..): the ref and the rest.
// Surrounding whitespace is dropped, as the content script trims selectors.
function leadingShortRef(value) {
  const match = typeof value === 'string' && /^\s*(e\d+)(\s*>>[\s\S]*?)?\s*$/.exec(value);
  return match ? { ref: match[1], rest: match[2] || '' } : null;
}
const REF_RESULT_ACTIONS = new Set([
  'getSnapshot', 'getAccessibilityTree', 'getFormFields', 'find', 'waitForElement',
  'waitForText', 'getIframes', 'submitForm', 'openedPopup', 'sameElement',
]);
let nextShortRef = null;
let shortRefEnd = 0n;
let shortRefQueue = Promise.resolve();

async function reserveShortRefs(count) {
  if (nextShortRef === null) {
    const stored = await browser.storage.local.get('shortRefEnd');
    const end = stored.shortRefEnd ?? '0';
    if (!/^\d+$/.test(end)) throw new Error('Invalid short-ref counter');
    nextShortRef = shortRefEnd = BigInt(end);
  }
  if (nextShortRef + BigInt(count) > shortRefEnd) {
    const end = nextShortRef + BigInt(Math.max(1024, count));
    // Reserve before issuing: a background reload loses the maps but skips every
    // index it might have issued, including a partially used reservation.
    await browser.storage.local.set({ shortRefEnd: end.toString() });
    shortRefEnd = end;
  }
}

function shortRefError(ref, reason) {
  const hint = reason === 'other_document'
    ? 'The ref belongs to another document: the tab navigated or a different tab is targeted. ' +
      'Take a new browser_snapshot of the intended tab (select it with browser_tabs, or pass tab_id).'
    : 'This ref is unknown or expired; take a new browser_snapshot and use its refs.';
  return { error: 'stale ref, call browser_snapshot again', code: 'stale_ref', retryable: true,
    hint, state: { reason, ref } };
}

function expandShortRefs(params, tabId) {
  const expanded = { ...params };
  for (const key of REF_PARAMS) {
    const { ref, rest } = leadingShortRef(params[key]) || {};
    if (!ref) continue;
    const entry = shortRefs.get(ref);
    if (!entry) {
      const retired = retiredShortRefs.get(ref);
      // href, field: only for a ref of this tab's own earlier document (see followsSameLink).
      const own = key === 'ref' && retired?.tabId === tabId;
      return { error: shortRefError(ref, retired ? 'other_document' : 'not_in_snapshot'), label: retired?.label,
        ...(own ? { followable: { href: retired.href, field: retired.field, documentUrl: retired.documentUrl } }
          : {}) };
    }
    if (entry.tabId !== tabId) return { error: shortRefError(ref, 'other_document'), label: entry.label };
    expanded[key] = entry.ref + rest;
  }
  return { params: expanded };
}

// browser_form_fill keys that are snapshot refs, expanded like a target (#666). A key whose ref
// does not expand gets its stale_ref error and does not reach the page. internal: each expanded
// key's ref in the page.
function expandFormFieldRefs(fields, tabId) {
  const expanded = {}, internal = new Map(), stale = {};
  for (const [key, value] of Object.entries(fields)) {
    const ref = leadingShortRef(key) && expandShortRefs({ ref: key }, tabId);
    if (!ref) expanded[key] = value;
    else if (ref.error) stale[key] = ref.error;
    else {
      expanded[ref.params.ref] = value;
      internal.set(key, ref.params.ref);
    }
  }
  return { fields: expanded, keys: Object.keys(fields), internal, stale };
}

// formFill's per-key results under the caller's keys, in their order; with the stale keys, the
// call fails as a whole when no key was filled.
function withFormFieldKeys(response, formRefs) {
  if (!response?.results || response.code) return response;
  const results = {};
  for (const key of formRefs.keys) {
    const ref = formRefs.internal.get(key);
    let result = formRefs.stale[key] ?? response.results[ref ?? key];
    if (ref && result?.state?.ref === ref) result = { ...result, state: { ...result.state, ref: key.trim() } };
    results[key] = result;
  }
  const { error, ...rest } = response;
  const values = Object.values(results);
  return values.length && values.every(result => result?.error)
    ? { ...rest, error: 'No field was filled', results } : { ...rest, results };
}

// A ref from another document whose snapshot line is known (label): when the targeted tab's
// page lists exactly one element with the same `role "name"`, the error names its ref, so the
// agent can retry without another snapshot (#459). The page there can differ from the one the
// agent read, so the agent decides: nothing is sent to that element. A lookup that fails or
// takes longer than SAME_ELEMENT_TIMEOUT_MS leaves the error as it was.
// followable: what the stale ref's element was, when the caller may follow it (followsSameLink).
// same_element.follow then tells the script runner to send the command again with that ref,
// only when the same element is a link with that destination (#572), or a native field with the
// same tag/type/name/id in a document at the same URL as the ref's (#616: the script went back to
// the page). Role and name alone would also match another page's lone `button "Delete"`, so
// nothing else is followed.
const FOLLOWED_FIELD_ROLES = new Set(['textbox', 'searchbox', 'combobox', 'spinbutton']);
function sameField(before, found) {
  return !!before?.field && !!found?.field && typeof before.documentUrl === 'string' &&
    before.documentUrl === found.documentUrl &&
    ['tag', 'type', 'name', 'id'].every(key => before.field[key] === found.field[key]);
}
const SAME_ELEMENT_TIMEOUT_MS = 2000;
// Whether a stale ref of this command may be followed (#572): only a browser_run_python script's
// own request for a write (the bridge sets followSameLink), on a tab this client owns that no
// user handed over.
function followsSameLink(action, params, tabId) {
  return params.followSameLink === true && writesTab(action, params) &&
    ownsTab(tabId, params.ownerId, params.sessionId) && !handoffs.has(tabId);
}
async function withSameElement(tabId, error, label, authorization, followable) {
  let timer;
  try {
    const deadline = Date.now() + SAME_ELEMENT_TIMEOUT_MS;
    const lookup = (async () => {
      await ensureContentScript(tabId, deadline, 0, authorization);
      return browser.tabs.sendMessage(tabId, { action: 'sameElement', label }, TOP_FRAME);
    })();
    const found = await Promise.race([lookup,
      new Promise(resolve => { timer = setTimeout(() => resolve(null), SAME_ELEMENT_TIMEOUT_MS); })]);
    if (typeof found?.ref !== 'string') return error;
    const { ref } = await compactContentRefs('sameElement', found, tabId, {});
    const role = label.slice(0, label.indexOf(' "'));
    const follow = !!followable && (role === 'link' ? typeof followable.href === 'string' && found.href === followable.href
      : FOLLOWED_FIELD_ROLES.has(role) && sameField(followable, found));
    return { ...error, hint: `${error.hint} The same ${label} here is ${ref}; retry with it.`,
      state: { ...error.state, same_element: { ref, role, name: JSON.parse(label.slice(role.length + 1)),
        ...(follow ? { follow: true } : {}) } } };
  } catch {
    return error;
  } finally {
    clearTimeout(timer);
  }
}

// The owned ref follows the JSON-quoted name. Ref-like text inside that name or a
// quoted value is page data, never a target field; JSON escapes must stay inside it.
function snapshotLineRef(line) {
  return /^ *- [^"\n]+ "(?:[^"\\]|\\.)*" \[ref=(e\d+)\](?= |$)/.exec(line)?.[1];
}

// Enforce explicit snapshot budgets on the final public protocol, after aliases and URL
// redaction. Keep complete lines and their ancestors, prioritizing an action's target;
// without one, keep or skip whole spans between the content script's cuts, so a block it
// keeps whole (a product card) is never split.
function boundPublicSnapshot({ cuts, ...response }, params) {
  let budget = Number.isFinite(params.maxChars) ? Math.max(0, params.maxChars) : Infinity;
  if (params.text === true) budget = Math.min(budget, 12000);
  if (!Number.isFinite(budget) || typeof response.snapshot !== 'string') return response;
  if (!response.truncated && response.snapshot.length <= budget) return response;
  const marker = '- … truncated; scope with selector, ref or max_depth';
  const lines = response.snapshot.split('\n').filter(line => line && line !== marker);
  const isUrl = i => /^ *- \/url: /.test(lines[i]);
  const isLink = i => /^ *- link "/.test(lines[i]);
  // A link line without a /url line repeats the URL of the link line before it at its level
  // (#310); urlFrom is the /url line it then needs.
  const parents = [], urlFrom = [], stack = [], lastChild = new Map();
  for (let i = 0; i < lines.length; i++) {
    const indent = lines[i].length - lines[i].trimStart().length;
    while (stack.length && stack.at(-1).indent >= indent) stack.pop();
    parents[i] = stack.at(-1)?.index;
    stack.push({ indent, index: i });
  }
  const hasUrl = i => i + 1 < lines.length && isUrl(i + 1) && parents[i + 1] === i;
  for (let i = 0; i < lines.length; i++) {
    const previous = lastChild.get(parents[i]);
    lastChild.set(parents[i], i);
    if (isLink(i) && !hasUrl(i) && previous != null && isLink(previous)) {
      urlFrom[i] = hasUrl(previous) ? previous + 1 : urlFrom[previous];
    }
  }
  const kept = new Set();
  const showMarker = marker.length <= budget;
  const available = showMarker ? budget - marker.length : budget + 1;
  let used = 0;
  // The lines, each with its ancestors and a link's /url line (its own or the one it repeats):
  // all of them or none. With shortUrls, /url lines not kept yet become `- /url: "…"` (#310).
  const add = (indices, shortUrls = false) => {
    const block = new Set();
    const gather = index => {
      for (let i = index; i != null && !kept.has(i) && !block.has(i); i = parents[i]) {
        block.add(i);
        if (urlFrom[i] != null) gather(urlFrom[i]);
        if (isLink(i) && hasUrl(i)) gather(i + 1);
      }
    };
    indices.forEach(gather);
    const lineOf = i => shortUrls && isUrl(i) ? lines[i].replace(/- \/url: .*$/, '- /url: "…"') : lines[i];
    const cost = [...block].reduce((sum, i) => sum + lineOf(i).length + 1, 0);
    if (used + cost > available) return false;
    for (const i of block) {
      lines[i] = lineOf(i);
      kept.add(i);
    }
    used += cost;
    return true;
  };
  const target = response.target_ref ? lines.findIndex(line => snapshotLineRef(line) === response.target_ref) : -1;
  if (target >= 0) add([target]) || add([target], true);
  const ends = target < 0 && cuts ? cuts : lines.map((_, i) => i + 1);
  let from = 0;
  for (const to of ends) {
    // A span that does not fit whole is kept with shortened /url lines if it fits then (#310).
    const span = Array.from({ length: Math.max(0, to - from) }, (_, k) => from + k);
    if (!add(span)) add(span, true);
    from = to;
  }
  const selected = lines.filter((_, i) => kept.has(i));
  if (showMarker) selected.push(marker);
  const result = { ...response, snapshot: selected.join('\n'), truncated: true,
    hint: 'Snapshot truncated; scope with selector, ref or max_depth.' };
  if (response.target_ref && !selected.some(line => snapshotLineRef(line) === response.target_ref)) {
    delete result.target_ref;
    result.hint += ' The target and its ancestor context did not fit; take a scoped snapshot.';
  }
  return result;
}

// A same-origin link URL is a path (#310); it is redacted as a URL on a placeholder origin.
function redactSnapshotUrl(value) {
  if (!value.startsWith('/')) return redactHistoryUrl(value);
  const origin = 'https://kitsune.invalid';
  return redactHistoryUrl(origin + value).slice(origin.length);
}

function compactContentRefs(action, response, tabId, params) {
  // Only protocol-owned fields are rewritten, never page text, JS results or values.
  const visit = (value, convert) => {
    if (Array.isArray(value)) return value.map(item => visit(item, convert));
    if (!value || typeof value !== 'object') return value;
    return Object.fromEntries(Object.entries(value).map(([key, item]) => {
      if (action === 'getSnapshot' && value === response && key === 'url' && typeof item === 'string') {
        let url;
        try { url = new URL(item); } catch {}
        return [key, url && ['http:', 'https:'].includes(url.protocol) ? redactHistoryUrl(item) : undefined];
      }
      if (key === 'snapshot' && typeof item === 'string') {
        // Each line's `role "name"` stays with its alias (#459); aliases exist on the converting pass.
        for (const [, label, ref] of item.matchAll(/^ *- ([^"\n]+ "(?:[^"\\]|\\.)*") \[ref=(s\d+e\d+)\]/gm)) {
          const entry = shortRefs.get(convert(ref));
          if (entry) entry.label = label;
        }
        const snapshot = item.replace(/^( *- \/url: )("(?:[^"\\\r\n]|\\.)*")$/gm,
          (_, prefix, encoded) => prefix + JSON.stringify(redactSnapshotUrl(JSON.parse(encoded))));
        return [key, snapshot.replace(/\[ref=(s\d+e\d+)\]/g, (_, ref) => `[ref=${convert(ref)}]`)
          // A collapse marker names its container's ref, a landmark marker its landmark's.
          .replace(/^( *- … (?:\d+ more similar items|\d+ lines \(\d+ links\) not shown); snapshot )(s\d+e\d+)( to list all)$/gm,
            (_, head, ref, tail) => head + convert(ref) + tail)];
      }
      if (['ref', 'target_ref', 'currentRef', 'opened_by'].includes(key) && typeof item === 'string' && /^s\d+e\d+$/.test(item)) {
        // An error echoes the caller's ref, including legacy refs, verbatim.
        if (response.code && value === response.state && key === 'ref') {
          const original = REF_PARAMS.map(k => leadingShortRef(params[k])?.ref)
            .find(ref => shortRefs.get(ref)?.ref === item);
          return [key, original || item];
        }
        return [key, convert(item)];
      }
      return [key, visit(item, convert)];
    }));
  };
  const rewrite = async () => {
    if (!REF_RESULT_ACTIONS.has(action) && !response.code) return response;
    const missing = new Set();
    visit(response, ref => {
      if (!publicRefs.has(`${tabId}:${ref}`)) missing.add(ref);
      return ref;
    });
    if (missing.size) {
      await reserveShortRefs(missing.size);
      for (const ref of missing) {
        const short = `e${nextShortRef++}`;
        shortRefs.set(short, { tabId, ref });
        publicRefs.set(`${tabId}:${ref}`, short);
      }
    }
    const result = visit(response, ref => publicRefs.get(`${tabId}:${ref}`));
    return action === 'getSnapshot' ? boundPublicSnapshot(result, params) : result;
  };
  const pending = shortRefQueue.then(rewrite);
  shortRefQueue = pending.catch(() => {});
  return pending;
}

// A native dialog that is open blocks the page, so a command waiting on it would only time out
// (#555). The page still answers messages meanwhile, so a reply slower than this checks for one.
const OPEN_DIALOG_POLL_MS = 1000;
async function withOpenDialogCheck(tabId, reply) {
  let timer = null, done = false;
  const open = new Promise(resolve => {
    const poll = async () => {
      const dialog = (await pageDialogs(tabId, 0)).findLast(d => d.pending);
      if (done) return;
      if (dialog) resolve(dialogOpenError(tabId, dialog));
      else timer = setTimeout(poll, OPEN_DIALOG_POLL_MS);
    };
    timer = setTimeout(poll, OPEN_DIALOG_POLL_MS);
  });
  try {
    return await Promise.race([reply, open]);
  } finally {
    done = true;
    clearTimeout(timer);
  }
}
function dialogOpenError(tabId, dialog) {
  return { error: `A native ${dialog.type}() dialog is open in this tab and blocks the page`, code: 'dialog_open',
    retryable: false,
    hint: 'Kitsune cannot answer a dialog that is already open, and the command\'s effect depends on the ' +
      'answer. Ask the user to answer it (browser_ask_user), then check the page with browser_snapshot ' +
      'before repeating anything. browser_handle_dialog sets how later dialogs are answered.',
    state: { tabId, dialog } };
}

async function forwardToContent(action, params) {
  const tabId = params.tabId || (await getActiveTabId());
  if (!tabId) return noActiveTab('No active tab found');

  let retried = false, woken = false;
  // A delta's frames read before (#354), read once even when the message is sent again.
  const delta = action === 'getSnapshot' && !!(params.delta || params.sinceObservation);
  let deltaScope = null, frameDeltas = null;
  while (true) {
    // Verify the target tab before anything can reach a page, including a retry.
    const state = await tabState(tabId);
    if (!state) return tabError(`Tab ${tabId} no longer exists`, 'tab_closed', { tabId });
    if (state.unknown) {
      // Answering "closed" here is how a live tab is lost: only the browser saying so counts.
      return { error: `The browser did not answer for tab ${tabId}`, code: 'tab_unavailable',
        retryable: true, hint: TAB_FAILURE_HINTS.tab_unavailable, state: { tabId, reason: state.reason } };
    }
    if (isRestrictedUrl(state.url)) {
      return tabError(`Cannot access browser internal page: ${state.url.split('?')[0]}`, 'restricted_page', state);
    }
    // Reading a discarded tab of any owner wakes it, in the background (#449): waking for a read
    // is not a write. Writes still fail with tab_unloaded; a wake that fails leaves that error too.
    if (state.discarded && !woken && !writesTab(action, params)) {
      woken = true;
      await wakeTab(tabId);
      continue;
    }

    const expanded = expandShortRefs(params, tabId);
    if (expanded.error) {
      // A discarded tab is not woken for a write's error.
      const error = expanded.label && !state.discarded
        ? await withSameElement(tabId, expanded.error, expanded.label, params,
          followsSameLink(action, params, tabId) ? expanded.followable : undefined) : expanded.error;
      return await withTabState(tabId, error);
    }
    const frameId = targetFrame(tabId, expanded.params);
    try {
      await ensureContentScript(tabId, Infinity, frameId, params);
    } catch (e) {
      if (e.tabAdmissionResult) return e.tabAdmissionResult;
      if (!(e instanceof NoContentReceiver)) return await injectionFailure(tabId, e);
      // Nothing was sent; the tab's state explains the silence where it can.
      const failure = await tabFailure(tabId, e.message, false);
      if (failure.code === 'content_unavailable') failure.state.reason = 'no_receiver';
      return failure;
    }

    const { [TAB_ADMISSION]: admission, ownerId, sessionId, clientName, userTabsWritable, followSameLink,
      ...contentParams } = expanded.params;
    const formFields = action === 'formFill' ? contentParams.fields : null;
    const formRefs = formFields && typeof formFields === 'object' && !Array.isArray(formFields)
      ? expandFormFieldRefs(formFields, tabId) : null;
    if (formRefs) contentParams.fields = formRefs.fields;
    let message = { action, ...contentParams };
    if (delta) {
      deltaScope ??= { parent: frameId, depth: 0, budget: frameReadBudget() };
      frameDeltas ??= await knownFrameDeltas(tabId, params, deltaScope);
      message = { ...message, ...deltaMode(params, frameId), keepRefs: changedFrameRefs(frameDeltas) };
    }
    const revoked = tabAdmissionError(params);
    if (revoked) return revoked;
    let response;
    try {
      response = await withOpenDialogCheck(tabId, browser.tabs.sendMessage(tabId, message, { frameId }));
    } catch (e) {
      const missingReceiver = e.message === MISSING_CONTENT_RECEIVER;
      // A wake's receiver can disappear after the ping. Only this error proves nothing
      // reached the page: recheck/inject once, never replay a possibly dispatched action.
      if (missingReceiver && !retried) {
        retried = true;
        continue;
      }
      return await tabFailure(tabId, `Content script error: ${e.message}`, !missingReceiver);
    }
    if (!response) return await tabFailure(tabId, 'No response from content script', true);
    if (response.code) response = await withTabState(tabId, response);
    if (formRefs) response = withFormFieldKeys(response, formRefs);
    // Reads of cross-origin frames (#343, #354), with a budget of their own.
    const frameScope = () => ({ parent: frameId, depth: 0, budget: frameReadBudget() });
    if (typeof response.snapshot === 'string') {
      if (frameId) noteFrameRefs(tabId, response.snapshot, frameId);
      if (delta) {
        response = await withFrameDeltas(tabId, response, params, deltaScope, frameDeltas);
        // An action whose frame did not answer may have changed it.
        if (params.actionFrame && !deltaScope.budget.answered.has(params.actionFrame)) delete response.unchanged;
      } else if (action === 'getSnapshot') response = await withFrameSnapshots(tabId, response, params, frameScope());
    }
    if (action === 'find') response = await withFrameFinds(tabId, response, expanded.params.query, frameScope());
    if (action === 'getFormFields') {
      response = await withFrameForms(tabId, response, frameScope(), expanded.params.full === true);
    }
    if (action === 'getAccessibilityTree') {
      response = await withFrameTrees(tabId, response, frameScope(), expanded.params.depth ?? 6);
    }
    if (action === 'screenPoint' && frameId && !response.error) {
      response = await frameScreenPoint(tabId, frameId, response, expanded.params);
      if (!response) return await tabFailure(tabId, 'No response from content script', true);
      if (response.code) response = await withTabState(tabId, response);
    }
    if (response.frames) delete response.frames;
    // A snapshot's link destinations stay here, with their refs (#572): the top document's only,
    // where a same element is looked for.
    const hrefs = action === 'getSnapshot' && !frameId && Array.isArray(response.hrefs) ? response.hrefs : [];
    // Fields' identity and their document's URL (#616), likewise.
    const fields = action === 'getSnapshot' && !frameId && Array.isArray(response.fields) ? response.fields : [];
    const documentUrl = response.documentUrl;
    if (action === 'getSnapshot') { delete response.hrefs; delete response.fields; delete response.documentUrl; }
    const result = await compactContentRefs(action, response, tabId, params);
    for (const { ref, href } of hrefs) {
      const entry = shortRefs.get(publicRefs.get(`${tabId}:${ref}`));
      if (entry) entry.href = href;
    }
    for (const { ref, field } of fields) {
      const entry = shortRefs.get(publicRefs.get(`${tabId}:${ref}`));
      if (entry && typeof documentUrl === 'string') Object.assign(entry, { field, documentUrl });
    }
    // Waits and drags echo their targets; keep their public spelling too.
    for (const key of REF_PARAMS) {
      if (!leadingShortRef(params[key])) continue;
      if (result[key] === expanded.params[key]) result[key] = params[key];
      if (result.state?.selector === expanded.params[key]) result.state.selector = params[key];
      if (typeof result.error === 'string') result.error = result.error.replaceAll(expanded.params[key], params[key]);
    }
    return ['screenPoint', 'agentInput', 'focusState'].includes(action) ? tabAdmissionError(params) || result : result;
  }
}

async function getActiveTabId() {
  const tabs = await browser.tabs.query({ active: true, currentWindow: true });
  return tabs[0]?.id || null;
}

// ══════════════════════════════════════════════════════════════
// Browser-level handler implementations
// ══════════════════════════════════════════════════════════════

// Runs act on tabId or the active tab; any failure is a bare error.
async function onTab(tabId, act) {
  try {
    const id = tabId || (await getActiveTabId());
    if (!id) return { error: 'No tab' };
    return await act(id);
  } catch (e) { return e.tabAdmissionResult || { error: e.message }; }
}

const updateTab = (tabId, props, authorization) => onTab(tabId, async id => {
  requireTabAdmission(authorization);
  const tab = await browser.tabs.update(id, props);
  return { ok: true, tabId: id, pinned: tab.pinned, muted: tab.mutedInfo?.muted };
});

const duplicateTab = (tabId, ownerId = null) => onTab(tabId, async id => {
  const dup = await browser.tabs.duplicate(id, { active: false });
  markAgentTab(dup.id, ownerId);
  return { ok: true, tabId: dup.id, sourceTabId: id };
});

const reloadTabBrowser = (tabId, bypassCache, authorization) => onTab(tabId, async id => {
  markReload(id);
  requireTabAdmission(authorization);
  await browser.tabs.reload(id, { bypassCache: !!bypassCache });
  return { ok: true, tabId: id, bypassCache: !!bypassCache };
});

// direction: 'goBack' or 'goForward'.
const goInHistory = (tabId, direction, authorization) => onTab(tabId, async id => {
  requireTabAdmission(authorization);
  await browser.tabs[direction](id);
  return { ok: true, tabId: id };
});

const getZoom = tabId => onTab(tabId, async id => ({ ok: true, tabId: id, factor: await browser.tabs.getZoom(id) }));

const setZoom = (tabId, factor, authorization) => onTab(tabId, async id => {
  requireTabAdmission(authorization);
  await browser.tabs.setZoom(id, Number(factor) || 1);
  return { ok: true, tabId: id, factor: Number(factor) || 1 };
});

async function getWindowsList() {
  try {
    const wins = await browser.windows.getAll({ populate: true });
    return {
      count: wins.length,
      windows: wins.map(w => ({
        id: w.id, focused: w.focused, state: w.state, type: w.type,
        width: w.width, height: w.height, left: w.left, top: w.top,
        incognito: w.incognito,
        tabs: (w.tabs || []).map(t => ({ id: t.id, url: t.url, title: t.title, active: t.active, pinned: t.pinned })),
      })),
    };
  } catch (e) { return { error: e.message }; }
}

async function createWindow(url, incognito, ownerId = null) {
  try {
    let urls;
    if (url) urls = Array.isArray(url) ? url : [url];
    const { window: w, record } = await createAgentWindow({ url: urls, incognito: !!incognito }, urls || [],
      { windowCopies: true, ownerId });
    // The tabs windows.create made are the agent's; the browser's copies are discarded (see Agent windows).
    const tabIds = [];
    for (const tab of w.tabs || []) {
      if (tab.discarded) {
        record.windowCopies.add(tab.id);
      } else {
        markAgentTab(tab.id, ownerId);
        tabIds.push(tab.id);
      }
    }
    return { ok: true, windowId: w.id, tabIds };
  } catch (e) { return { error: e.message }; }
}

// Closing a window closes its tabs, so one with user tabs needs approval like closeTab.
async function closeWindow(windowId, userTabApproved = false, authorization) {
  try {
    const record = agentWindowRecord(windowId);
    const syncedGrants = new Map([...(record?.syncedCopies || [])].map(id => [id, handoffs.get(id)]));
    const userTabs = (await browser.windows.get(windowId, { populate: true })).tabs
      .filter(tab => !agentTabs.has(tab.id) && !record?.windowCopies?.has(tab.id)).map(tab => tab.id);
    if (userTabs.length && !userTabApproved) {
      return tabError(`Window ${windowId} has tabs the agent did not open, so it was not closed`, 'user_tab',
        { windowId, tabIds: userTabs }, false);
    }
    await requireWindowAdmission(authorization);
    requireTabAdmission(authorization);
    if (!record) {
      await browser.windows.remove(windowId);
      return { ok: true, windowId };
    }
    // Closing: the copies Zen fills with the agent's page as the window closes stay the agent's.
    record.closing = true;
    await browser.windows.remove(windowId).catch(e => { record.closing = false; throw e; });
    agentWindows.delete(record);
    await closeSyncedCopies(record, syncedGrants);
    return { ok: true, windowId };
  } catch (e) { return e.tabAdmissionResult || { error: e.message }; }
}

// Moves the user's focus: only for an explicit request (browser_focus_window).
async function focusWindow(windowId, authorization) {
  try {
    await requireWindowAdmission(authorization);
    requireTabAdmission(authorization);
    const agentWindow = agentWindowRecord(windowId);
    if (agentWindow) agentWindow.focusWindowId = null;
    await browser.windows.update(windowId, { focused: true });
    return { ok: true, windowId };
  } catch (e) { return e.tabAdmissionResult || { error: e.message }; }
}

// Resizes the concrete window admitted for the target tab; does not focus it.
async function resizeWindow(windowId, width, height, authorization) {
  try {
    if (![width, height].every(value => Number.isFinite(value) && value > 0)) {
      return { error: 'width and height must be positive numbers' };
    }
    await requireWindowAdmission(authorization);
    requireTabAdmission(authorization);
    const updated = await browser.windows.update(windowId, {
      state: 'normal', width: Math.round(width), height: Math.round(height),
    });
    return { ok: true, windowId: updated.id, width: updated.width, height: updated.height };
  } catch (e) { return e.tabAdmissionResult || { error: e.message }; }
}

async function moveTabAction(tabId, windowId, index, authorization) {
  try {
    requireTabAdmission(authorization);
    const moved = await browser.tabs.move(tabId, { windowId, index: index ?? -1 });
    return { ok: true, tabId, windowId, index: Array.isArray(moved) ? moved[0]?.index : moved.index };
  } catch (e) { return e.tabAdmissionResult || { error: e.message }; }
}

async function detachTab(tabId, authorization) {
  try {
    const tab = await browser.tabs.get(tabId);
    const { window: w } = await createAgentWindow({ tabId }, [tab.url],
      { windowCopies: false, ownerId: agentTabOwners.get(tabId), authorization });
    return { ok: true, windowId: w.id, tabId };
  } catch (e) { return e.tabAdmissionResult || { error: e.message }; }
}

// Bound inline image payloads without adding a Python imaging dependency.
async function imagePreview(dataUrl) {
  const limit = 950000; // base64 characters, leaving room for MCP metadata
  if (dataUrl.length <= limit) return dataUrl;
  const img = await loadDataUrl(dataUrl);
  let width = img.width, height = img.height;
  for (let i = 0; i < 16; i++) {
    const canvas = new OffscreenCanvas(Math.max(1, Math.round(width)), Math.max(1, Math.round(height)));
    const ctx = canvas.getContext('2d');
    ctx.fillStyle = '#fff';
    ctx.fillRect(0, 0, canvas.width, canvas.height);
    ctx.drawImage(img, 0, 0, canvas.width, canvas.height);
    const blob = await canvas.convertToBlob({ type: 'image/jpeg', quality: 0.8 });
    const result = arrayBufferToDataUrl(await blob.arrayBuffer(), 'image/jpeg');
    if (result.length <= limit) return result;
    width *= 0.75;
    height *= 0.75;
  }
  throw new Error('Unable to fit screenshot preview under 1 MB');
}

// ── Element / full-page screenshot ──
// Shared helpers for stitched captures
const CANVAS_MAX = 32000;   // Firefox canvas dimension limit is 32767
const zlSleep = (ms) => new Promise(r => setTimeout(r, ms));

// Capture helpers call named content.js operations; no code strings leave the package.
async function zlContent(tabId, action, params = {}, authorization) {
  const r = await forwardToContent(action, { ...authorization, ...params, tabId });
  if (!r || r.error) {
    const error = new Error(r?.error || `No response from content operation ${action}`);
    error.screenshotResult = r;
    throw error;
  }
  return r;
}

async function zlScroll(tabId, scroll, authorization) {
  const r = await zlContent(tabId, 'captureScroll', scroll, authorization);
  return r.sy;
}

// The page's scroll position, as captureScroll restores it: captures read the page, so they leave
// it where it was (#449).
async function zlScrollPosition(tabId, authorization) {
  const r = await zlContent(tabId, 'captureScroll', {}, authorization);
  return { to: r.sy, left: r.sx };
}

// scale (1-4) = output pixels per CSS pixel. Firefox's captureTab renders the viewport at that scale,
// so scale 2 gives a genuinely sharper image (text in article screenshots), not an upscale. Chrome's
// (chrome/compat.js) captures at the display's pixel ratio, so a larger scale is an upscale there.
// Default 1 = old size.
async function elementScreenshot(tabId, selector, scale, preview, format, authorization) {
  let hidFixed = false, id = null, captureAttribute = null, scrolled = null, stage = 'resolve target';
  const want = Math.min(Math.max(Number(scale) || 1, 1), 4);
  try {
    format = screenshotFormat(format);
    id = tabId || (await getActiveTabId());
    if (!id || !selector) return { error: 'tabId and selector required' };
    // Every selector uses the shared resolver, then capture/cleanup holds the exact node
    // (including shadow CSS and Playwright forms), not another document-only lookup.
    const target = await forwardToContent('markScreenshotTarget', { ...authorization, tabId: id, selector });
    if (target.error) return target;
    selector = target.selector;
    captureAttribute = target.attribute;
    const tab = await browser.tabs.get(id);
    if (isRestrictedUrl(tab.url)) return { error: 'Cannot access browser internal page' };
    const measure = async () => {
      stage = 'captureMeasure';
      const r = await zlContent(id, 'captureMeasure', { selector }, authorization);
      return r && !r.missing ? r : null;
    };
    let m = await measure();
    if (!m) return { error: 'No element matches: ' + selector };
    if (m.w < 1 || m.h < 1) return { error: 'Element has no size: ' + selector };
    const tall = m.h > m.vh;
    stage = 'captureScroll';
    scrolled = await zlScrollPosition(id, authorization);
    stage = 'captureScrollIntoView';
    await zlContent(id, 'captureScrollIntoView', { selector, block: tall ? 'start' : 'center' }, authorization);
    await zlSleep(150);
    m = await measure();
    if (!m) return { error: 'No element matches: ' + selector };
    const cssW = Math.min(m.w, CANVAS_MAX / want), cssH = Math.min(m.h, CANVAS_MAX / want);
    const W = Math.max(1, Math.round(cssW * want)), H = Math.max(1, Math.round(cssH * want));
    stage = 'create element canvas';
    const canvas = new OffscreenCanvas(W, H);
    const ctx = canvas.getContext('2d');
    const shot = want > 1 ? { format: 'png', scale: want } : { format: 'png' };
    let covered = 0, segments = 0;
    // Elements taller than the viewport are scrolled and stitched
    for (let guard = 0; guard < 60 && covered < cssH; guard++) {
      stage = 'tabs.captureTab';
      const dataUrl = await browser.tabs.captureTab(id, shot);
      stage = 'decode element segment';
      const img = await loadDataUrl(dataUrl);
      const d = img.width / m.vw;          // captured pixels per CSS pixel (dpr, or the requested scale)
      const o = W / cssW;                  // output pixels per CSS pixel
      const visTop = Math.max(0, m.y), visBot = Math.min(m.vh, m.y + m.h);
      const srcTop = Math.max(visTop, m.y + covered);
      const sx = Math.max(0, m.x), sw = Math.min(m.vw, m.x + m.w) - sx;
      if (visBot > srcTop && sw > 0) {
        ctx.drawImage(img, sx * d, srcTop * d, sw * d, (visBot - srcTop) * d,
                      (sx - m.x) * o, (srcTop - m.y) * o, sw * o, (visBot - srcTop) * o);
        covered = visBot - m.y;
        segments++;
      }
      if (covered >= cssH) break;
      stage = 'hideFixed';
      if (!hidFixed) { await zlContent(id, 'hideFixed', { selector }, authorization); hidFixed = true; }
      const before = m.sy;
      stage = 'captureScroll';
      await zlScroll(id, { by: Math.max(50, Math.floor(m.vh * 0.85)) }, authorization);
      await zlSleep(160);
      m = await measure();
      if (!m) return { error: 'No element matches: ' + selector };
      if (m.sy === before) break;   // can't scroll any further
    }
    stage = 'encode element image';
    const cropped = await encodeScreenshotCanvas(canvas, format);
    stage = 'image preview';
    return { ok: true, selector, bounds: { x: m.x, y: m.y, width: W, height: H }, scale: want, segments,
             complete: covered >= cssH - 1, dataUrl: preview ? await imagePreview(cropped) : cropped };
  } catch (e) { return screenshotFailure(e, stage, id); }
  finally {
    if (scrolled) { try { await zlContent(id, 'captureScroll', scrolled, authorization); } catch (e) {} }
    if (captureAttribute) {
      try { await forwardToContent('unmarkScreenshotTarget', { ...authorization, tabId: id, attribute: captureAttribute }); } catch (e) {}
    }
    if (hidFixed) { try { await zlContent(id, 'restoreFixed', {}, authorization); } catch (e) {} }
  }
}

async function fullPageScreenshot(tabId, preview, format, authorization) {
  let hidFixed = false, id = null, scrolled = null, stage = 'resolve tab';
  try {
    format = screenshotFormat(format);
    id = tabId || (await getActiveTabId());
    if (!id) return { error: 'No tab' };
    const tab = await browser.tabs.get(id);
    if (isRestrictedUrl(tab.url)) return { error: 'Cannot access browser internal page' };
    stage = 'fullPageMetrics';
    const m = await zlContent(id, 'fullPageMetrics', {}, authorization);
    stage = 'captureScroll';
    scrolled = await zlScrollPosition(id, authorization);
    const vh = m.viewportHeight, vw = m.viewportWidth;
    const docH = Math.min(m.docHeight, CANVAS_MAX), docW = Math.min(Math.max(m.docWidth, 1), CANVAS_MAX);
    const segments = [];
    let y = 0;
    for (let i = 0; i < 40 && y < docH; i++) {
      stage = 'captureScroll';
      await zlScroll(id, { to: y }, authorization);
      await zlSleep(150);   // let lazy content settle
      const sy = Number(await zlScroll(id, {}, authorization)) || 0;   // the page may clamp the last scroll
      stage = 'tabs.captureTab';
      segments.push({ y: sy, data: await browser.tabs.captureTab(id, { format: 'png' }) });
      stage = 'hideFixed';
      if (!hidFixed) { await zlContent(id, 'hideFixed', { selector: null }, authorization); hidFixed = true; }
      if (sy + vh >= docH) break;
      y = sy + vh;
    }
    stage = 'stitch full-page canvas';
    const canvas = new OffscreenCanvas(Math.round(Math.min(Math.max(docW, vw), CANVAS_MAX)), Math.round(docH));
    const ctx = canvas.getContext('2d');
    for (const seg of segments) {
      const img = await loadDataUrl(seg.data);
      const scale = img.width / vw;   // device pixels per CSS pixel; ignoring it crops on HiDPI
      const drawH = Math.min(vh, docH - seg.y);
      if (drawH <= 0) continue;
      ctx.drawImage(img, 0, 0, img.width, drawH * scale, 0, seg.y, vw, drawH);
    }
    stage = 'encode full-page image';
    const dataUrl = await encodeScreenshotCanvas(canvas, format);
    stage = 'image preview';
    return { ok: true, width: canvas.width, height: canvas.height, segments: segments.length,
             truncated: m.docHeight > CANVAS_MAX, dataUrl: preview ? await imagePreview(dataUrl) : dataUrl };
  } catch (e) { return screenshotFailure(e, stage, id); }
  finally {
    if (scrolled) { try { await zlContent(id, 'captureScroll', scrolled, authorization); } catch (e) {} }
    if (hidFixed) { try { await zlContent(id, 'restoreFixed', {}, authorization); } catch (e) {} }
  }
}

async function encodeScreenshotCanvas(canvas, format) {
  const mime = `image/${format}`;
  if (format === 'jpeg') {
    // JPEG has no alpha channel; composite transparent/uncovered pixels onto white.
    const ctx = canvas.getContext('2d');
    ctx.globalCompositeOperation = 'destination-over';
    ctx.fillStyle = '#fff';
    ctx.fillRect(0, 0, canvas.width, canvas.height);
  }
  const blob = await canvas.convertToBlob({ type: mime, quality: 0.9 });
  if (blob.type !== mime) throw new Error(`Screenshot encoder returned ${blob.type || 'no MIME type'} instead of ${mime}`);
  return arrayBufferToDataUrl(await blob.arrayBuffer(), blob.type);
}

async function loadDataUrl(dataUrl) {
  const resp = await fetch(dataUrl);
  const blob = await resp.blob();
  return await createImageBitmap(blob);
}

function arrayBufferToDataUrl(buf, mime) {
  const bytes = new Uint8Array(buf);
  let bin = '';
  for (let i = 0; i < bytes.byteLength; i++) bin += String.fromCharCode(bytes[i]);
  return 'data:' + mime + ';base64,' + btoa(bin);
}

// ── Cookies ──
async function cookiesOp(op, url, name, value, domain, path, secure) {
  try {
    if (op === 'get') {
      const all = await browser.cookies.getAll({ url, domain, name });
      return { ok: true, count: all.length, cookies: all };
    }
    if (op === 'set') {
      const c = await browser.cookies.set({ url, name, value: String(value), domain, path, secure: !!secure });
      return { ok: true, cookie: c };
    }
    if (op === 'remove') {
      const r = await browser.cookies.remove({ url, name });
      return { ok: true, removed: !!r };
    }
    if (op === 'clear') {
      const all = await browser.cookies.getAll({ url, domain });
      for (const c of all) {
        const u = (c.secure ? 'https://' : 'http://') + c.domain.replace(/^\./, '') + c.path;
        try { await browser.cookies.remove({ url: u, name: c.name }); } catch {}
      }
      return { ok: true, removed: all.length };
    }
    return { error: 'Unknown cookies op: ' + op };
  } catch (e) { return { error: e.message }; }
}

// ── Clipboard ──
async function clipboardOp(op, text) {
  try {
    if (op === 'read') {
      const t = await navigator.clipboard.readText();
      return { ok: true, text: t };
    }
    if (op === 'write') {
      await navigator.clipboard.writeText(String(text ?? ''));
      return { ok: true, length: String(text ?? '').length };
    }
    return { error: 'Unknown clipboard op: ' + op };
  } catch (e) { return { error: 'clipboard ' + op + ' failed: ' + e.message }; }
}

// ── Downloads ──
async function downloadsOp(op, url, filename, query) {
  try {
    if (op === 'download') {
      const id = await browser.downloads.download({ url, filename, conflictAction: 'uniquify' });
      return { ok: true, downloadId: id };
    }
    if (op === 'list') {
      const items = await browser.downloads.search(query || { limit: 20, orderBy: ['-startTime'] });
      return { ok: true, count: items.length, items };
    }
    if (op === 'cancel') {
      await browser.downloads.cancel(query?.id);
      return { ok: true };
    }
    return { error: 'Unknown downloads op: ' + op };
  } catch (e) { return { error: e.message }; }
}

// ── Browsing data ──
async function clearBrowsingData(types, since) {
  try {
    const opts = since ? { since } : {};
    const dataTypes = {};
    for (const t of (types || ['cache','cookies','history','localStorage','passwords','downloads'])) dataTypes[t] = true;
    await browser.browsingData.remove(opts, dataTypes);
    return { ok: true, cleared: Object.keys(dataTypes), since };
  } catch (e) { return { error: e.message }; }
}

// ── Request interception ──
const __intercept = { rules: [], listening: false, requestLog: [], maxLog: 500 };

function interceptListener(details) {
  __intercept.requestLog.push({
    time: Date.now(),
    url: details.url,
    method: details.method,
    tabId: details.tabId,
    type: details.type,
  });
  if (__intercept.requestLog.length > __intercept.maxLog) __intercept.requestLog.shift();
  for (const rule of __intercept.rules) {
    try {
      if (new RegExp(rule.pattern).test(details.url)) {
        if (rule.action === 'block') return { cancel: true };
        if (rule.action === 'redirect' && rule.target) return { redirectUrl: rule.target };
      }
    } catch {}
  }
  return {};
}

async function interceptOp(op, patterns, effect) {
  try {
    if (op === 'add') {
      for (const p of (patterns || [])) __intercept.rules.push({ pattern: p, action: effect || 'block' });
      ensureInterceptListener();
      return { ok: true, rules: __intercept.rules.length };
    }
    if (op === 'clear') {
      __intercept.rules.length = 0;
      removeInterceptListener();
      return { ok: true, rules: 0 };
    }
    if (op === 'list') {
      return { ok: true, rules: __intercept.rules.slice(), logged: __intercept.requestLog.length };
    }
    if (op === 'log') {
      return { ok: true, count: __intercept.requestLog.length, requests: __intercept.requestLog.slice(-200) };
    }
    if (op === 'clearLog') {
      __intercept.requestLog.length = 0;
      return { ok: true };
    }
    return { error: 'Unknown intercept op: ' + op };
  } catch (e) { return { error: e.message }; }
}

function ensureInterceptListener() {
  if (__intercept.listening) return;
  try {
    browser.webRequest.onBeforeRequest.addListener(interceptListener, { urls: ['<all_urls>'] }, ['blocking']);
    __intercept.listening = true;
  } catch (e) {
    console.error('[Kitsune] webRequest unavailable:', e);
  }
}

function removeInterceptListener() {
  if (!__intercept.listening) return;
  try {
    browser.webRequest.onBeforeRequest.removeListener(interceptListener);
    __intercept.listening = false;
  } catch {}
}

// ── Ask-before-act (bridge policy) ──
// Read-only: the tab a command would target and, with inspect, whether acting on its
// target element can submit a form. The bridge holds the command when it cannot tell.
async function describeTarget(params) {
  const tabId = params.tabId ?? await getActiveTabId();
  if (tabId == null) return noActiveTab('No active tab found');
  const state = await tabState(tabId);
  const refusal = tabStateError(state, tabId);
  if (refusal) return refusal;
  const frame = await targetFrameInfo(tabId, params);
  if (!params.inspect) return { tabId, url: state.url, ...frame };
  const target = await forwardToContent('describeTarget', { ...params, tabId });
  return target.error ? target : { tabId, url: state.url, ...frame, target };
}

// { frame: { url } } when the command's ref points into a cross-origin frame (#343): url is
// the frame document's origin and path, null when the frame does not answer within a second.
async function targetFrameInfo(tabId, params) {
  const expanded = expandShortRefs(params, tabId);
  const frameId = expanded.params ? targetFrame(tabId, expanded.params) : 0;
  if (!frameId) return {};
  let timer;
  const ping = await Promise.race([
    browser.tabs.sendMessage(tabId, { action: 'ping' }, { frameId }).catch(() => null),
    new Promise(resolve => { timer = setTimeout(() => resolve(null), 1000); }),
  ]);
  clearTimeout(timer);
  return { frame: { url: typeof ping?.frameUrl === 'string' ? ping.frameUrl : null } };
}

// ── Click and wait for navigation ──
async function clickAndWaitNavigation(tabId, selector, timeout, first, authorization) {
  let cleanup;
  try {
    const id = tabId || (await getActiveTabId());
    if (!id || !selector) return { error: 'tabId and selector required' };
    const t0 = Date.now();
    const navPromise = new Promise((resolve) => {
      const max = timeout || 15000;
      const to = setTimeout(() => { cleanup(); resolve({ ok: false, timedOut: true }); }, max);
      function listener(updatedTabId, changeInfo, tab) {
        if (updatedTabId === id && changeInfo.status === 'complete') {
          cleanup();
          resolve({ ok: true, url: tab.url, title: tab.title, elapsed: Date.now() - t0 });
        }
      }
      cleanup = () => {
        clearTimeout(to);
        browser.tabs.onUpdated.removeListener(listener);
      };
      browser.tabs.onUpdated.addListener(listener);
    });
    // Nothing reports a popup this click opens, so the content script does not keep watching.
    const click = await forwardToContent('click', { ...authorization, tabId: id, selector, first, reportPopup: false });
    if (click.error) return { ...click, clicked: false };
    const nav = await navPromise;
    return { ok: true, clicked: true, navigation: nav };
  } catch (e) { return { error: e.message }; }
  finally { cleanup?.(); }
}

// == Init ==
// Chrome: the storage.session read of REPLACED_STORAGE_KEY, until it finishes. A restarted
// service worker connects only after it, or it would take the bridge back.
let replacedFlagRestored = null;
if (KITSUNE_BUILD === 'chrome') {
  replacedFlagRestored = browser.storage.session.get(REPLACED_STORAGE_KEY).catch(() => ({})).then(stored => {
    replacedFlagRestored = null;
    if (stored?.[REPLACED_STORAGE_KEY]) replacedByNewerConnection = true;
  });
  connectUnlessConnected();
} else {
  connect();
}
// onStartup and onInstalled fire just after the connect() above, on browser start and on
// install or update. Connecting again would replace a connection that is opening or open (#299).
function connectUnlessConnected() {
  if (replacedFlagRestored) {
    replacedFlagRestored.then(connectUnlessConnected);
    return;
  }
  if (replacedByNewerConnection) return;
  if (ws && (ws.readyState === WebSocket.CONNECTING || ws.readyState === WebSocket.OPEN)) return;
  connect();
}
browser.runtime.onStartup.addListener(connectUnlessConnected);
browser.runtime.onInstalled.addListener(() => {
  console.log('[Kitsune] Extension installed');
  connectUnlessConnected();
});
