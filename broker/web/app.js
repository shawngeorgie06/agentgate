import {renderConnections} from './connections.js';
import {renderGrants} from './grants.js';
import {errorText, renderIMessage} from './imessage.js';
import {renderApiKeys} from './apikeys.js';
import {node, detail, preview, shown} from './message.js';
import {colorOf, createMap, isRule, timeLeft} from './map.js';
const $ = id => document.getElementById(id);
const link = new URLSearchParams(location.hash.slice(1));
let supplied = link.get('key');
if (link.get('open')) {
  // A click on a Mac notification: trade its one-time proof for the key. An old link keeps the key this tab has.
  history.replaceState(null, '', '/app');
  try { supplied = (await (await fetch('/api/open', {method: 'POST', headers: {'X-AgentGate-Open': link.get('open')}})).json()).key; }
  catch { /* the page then asks for the operator launcher */ }
}
if (supplied) { sessionStorage.setItem('agentgate-operator', supplied); history.replaceState(null, '', '/app'); }
const token = sessionStorage.getItem('agentgate-operator');
let nextDraftPage = null, draftsGeneration = 0;
let nextPage = null, pendingId = null, redraw = true, activeView = null, inboxGeneration = 0;
let viewController = null, viewGeneration = 0;
let reissueAgentId = null, revokeAgentId = null, revokeAgentName = null;
function notice(message, error = false) { $('notice').textContent = message; $('notice').classList.toggle('error', error); $('notice').hidden = !message; }
async function api(action, options = {}) {
  const changing = options.method === 'POST';
  const response = await fetch('/api/' + action, { ...options, headers: { Authorization: 'Bearer ' + token, ...(options.body ? {'Content-Type': 'application/json'} : {}) } });
  const result = await response.json();
  if (changing) loadAccess();  // it may have changed what agents may do
  if (!response.ok || !result.ok) throw new Error(result.reason || 'Request failed.');
  return result.data;
}
const TITLES = {inbox:'Inbox', drafts:'Drafts', approvals:'Approvals', activity:'Activity', agents:'Agents', permissions:'Permissions', connections:'Connections', apikeys:'API keys', grants:'Temporary access', imessage:'iMessage'};
const SECTIONS = {inbox:'mail', drafts:'mail', permissions:'agents', connections:'agents', apikeys:'agents', grants:'agents', imessage:'agents'};
const post = (action, data) => api(action, {method: 'POST', body: JSON.stringify(data)});
function showView(view) {
  viewController?.destroy?.(); viewController = null;
  const generation = ++viewGeneration;
  activeView = view;
  activeView = view;
  const section = SECTIONS[view] || view;
  document.querySelectorAll('.view').forEach(n => n.hidden = n.id !== view + '-view');
  document.querySelectorAll('.nav-item').forEach(n => { if (n.dataset.section ? n.dataset.section === section : n.dataset.view === view) n.setAttribute('aria-current', 'page'); else n.removeAttribute('aria-current'); });
  document.querySelectorAll('.subnav').forEach(n => n.hidden = n.dataset.subnav !== section);
  $('layout').dataset.view = view; $('layout').dataset.section = section;
  $('view-title').textContent = TITLES[view];
  if (view !== 'agents') chosenAgent = null;
  updateMap(); loadAccess();
  if (view === 'connections') renderConnections($('connections-view'), api).then(controller => { if (generation === viewGeneration) viewController = controller; else controller?.destroy?.(); }).catch(e => notice(e.message,true));
  if (view === 'imessage') renderIMessage($('imessage-view'), api).then(controller => { if (generation === viewGeneration) viewController = controller; else controller?.destroy?.(); }).catch(e => notice(e.message,true));
  if (view === 'apikeys') renderApiKeys($('apikeys-view'), api).catch(e => notice(e.message,true));
  if (view === 'grants') renderGrants($('grants-view'), api).catch(e => notice(e.message,true));
  if (view === 'drafts') loadDrafts().catch(e => notice(e.message, true));
  if (view === 'activity') loadActivity().catch(e => notice(e.message, true));
  if (view === 'permissions') loadPermissionAgents().catch(e => notice(e.message, true));
  if (view === 'agents') loadAgents().catch(e => notice(e.message, true));
  if (view === 'inbox') loadInbox().catch(e => notice(e.message, true));
}
function empty(target, text) { target.replaceChildren(node('div', text, 'empty')); }
async function loadInbox(pageToken = null) {
  const generation = ++inboxGeneration;
  empty($('message-list'), 'Loading your inbox…');
  $('more-button').hidden = true;
  const params = new URLSearchParams({query: $('search-query').value}); if (pageToken) params.set('page_token', pageToken);
  const data = await api('inbox?' + params);
  if (generation !== inboxGeneration) return;
  const list = $('message-list'); list.replaceChildren();
  nextPage = data.next_page_token; $('more-button').hidden = !nextPage;
  if (!data.messages.length) { empty(list, 'No messages match this search.'); return; }
  for (const message of data.messages) {
    const row = node('button', undefined, 'mail-row');
    const sender = node('div', undefined, 'sender'); sender.append(node('span', (message.from || []).join(', ') || 'Unknown sender'));
    const date = new Date(message.date); sender.append(node('time', Number.isNaN(date.getTime()) ? '' : date.toLocaleDateString(undefined, {month:'short', day:'numeric'})));
    row.append(sender, node('div', message.subject || '(No subject)', 'subject'), node('div', message.snippet || 'Open to read this message', 'snippet'));
    row.addEventListener('click', () => {
      list.querySelectorAll('.mail-row').forEach(n => n.classList.remove('selected')); row.classList.add('selected');
      loadMessage(message.id).catch(e => notice(e.message, true));
    }); list.append(row);
  }
}
let readerGeneration = 0;
async function loadMessage(id) {
  const generation = ++readerGeneration;
  empty($('message-detail'), 'Loading message…');
  const message = await api('read?' + new URLSearchParams({id}));
  if (generation !== readerGeneration) return;
  const target = $('message-detail'); target.replaceChildren(node('h2', message.subject || '(No subject)'));
  const meta = node('div', undefined, 'message-meta'); detail(meta, 'From', message.from); detail(meta, 'Date', message.date); target.append(meta); preview(target, message);
}
async function loadDrafts(pageToken = null) {
  const generation = ++draftsGeneration;
  empty($('draft-list'), 'Loading drafts…');
  $('draft-more-button').hidden = true;
  const data = await api('drafts' + (pageToken ? '?' + new URLSearchParams({page_token:pageToken}) : ''));
  if (generation !== draftsGeneration) return;
  nextDraftPage = data.next_page_token; $('draft-more-button').hidden = !nextDraftPage;
  const list = $('draft-list'); list.replaceChildren();
  if (!data.drafts.length) { empty(list, 'No saved drafts. Start with “New draft”.'); return; }
  for (const draft of data.drafts) {
    const card = node('article', undefined, 'card'); card.append(node('h2', draft.subject || '(No subject)')); preview(card, draft);
    const button = node('button', draft.attempted ? 'Send already attempted' : 'Review & request send', 'primary'); button.disabled = draft.attempted;
    button.addEventListener('click', async () => {
      button.disabled = true; showView('approvals'); notice('Preparing your approval request…');
      try {
        const result = await post('send', {draft_id:draft.id});
        notice('Email sent. The original draft remains in Gmail.');
      } catch (e) { notice(e.message + ' Check Gmail and activity before another attempt; requests are never automatically retried.', true); }
      await pollStatus();
    }); card.append(button); list.append(card);
  }
}
let selectedApproval = null, chosenAgent = null, access = {agents: [], services: [], known: null}, accessGeneration = 0, accessLoading = 0, accessTimer = 0, waitingNow = [], lastUse = null;
let bring = null;  // the request the operator just chose, until it is on screen
function hold(actions) {
  const buttons = [...actions.children]; if (buttons.some(b => b.disabled)) return;
  buttons.forEach(b => b.disabled = true);
  setTimeout(() => buttons.forEach(b => b.disabled = false), 1000);
}
function showChosen() {
  if (!bring) return;
  const heading = document.querySelector('#approval-card h2');
  if (bring === pendingId && heading) {
    // The page changes under the finger, so a second tap must not answer the request.
    hold(document.querySelector('#approval-card .actions'));
    heading.tabIndex = -1; heading.focus({preventScroll: true});
    const {top, bottom} = heading.getBoundingClientRect();
    if (top < 0 || bottom > innerHeight) $('approval-card').scrollIntoView({block: 'start'});  // on a phone it is below the map
    bring = null;
  } else if (!waitingNow.some(item => item.id === bring)) bring = null;
}
// Below the request, so that another one arriving does not move its buttons.
function showQueue() {
  const count = $('queue-count'), waiting = waitingNow.length;
  $('queue-next').hidden = waiting < 2;
  count.className = waiting < 2 ? 'unseen' : '';  // one is on screen already, but its arrival is still read aloud
  const text = !waiting ? '' : waiting === 1 ? '1 request is waiting.' : `${waiting} requests are waiting.`;
  if (count.textContent !== text) count.textContent = text;
}
$('queue-next').addEventListener('click', () => {
  const at = waitingNow.findIndex(item => item.id === pendingId), next = waitingNow[(at + 1) % waitingNow.length];
  if (next) selectApproval(next.id);
});
function selectApproval(id) { selectedApproval = bring = id; if (activeView !== 'approvals') showView('approvals'); pollStatus().catch(e => notice(e.message, true)); }
const map = createMap($('map'), {
  onRequest: selectApproval,
  onAgent: id => {
    showView('agents'); chosenAgent = id; updateMap();
    // The list loads after the view opens, so it scrolls to the agent itself.
    $('agent-list').dataset.go = id;
  },
});
const narrow = matchMedia('(max-width: 939px)');
function updateMap() {
  // A problem with the drawing must never stop status checks or approvals.
  try { map.update({...access, waiting: waitingNow, mode: currentMode, current: activeView === 'approvals' ? pendingId : null, selected: chosenAgent,
    // On a small screen the request itself comes first.
    onlyWaiting: narrow.matches && activeView === 'approvals' && waitingNow.length > 0, height: narrow.matches ? 0 : 520}); }
  catch (e) { console.error(e); }
  const left = $('time-left'), item = waitingNow.find(row => row.id === pendingId);
  if (left && item) left.textContent = timeLeft(item.expires_at);
  const asker = document.querySelector('.asker b'); if (asker) asker.className = 'agent-' + colorOf(access.agents, asker.textContent);
}
narrow.addEventListener('change', updateMap);
// Show no access rather than access that may be gone. Waiting requests stay on the map.
function forgetAccess() { accessGeneration++; accessLoading = 0; stopWaiting(); access = {agents: [], services: [], known: false}; updateMap(); }
function stopWaiting() { clearTimeout(accessTimer); accessTimer = 0; }
async function loadAccess() {
  // Without a good status check, nothing on the map may look current.
  if (!token || !reachable || document.hidden || !$('map').clientWidth) return;
  const generation = accessLoading = ++accessGeneration;
  // Counted from the first question without an answer: each page that opens asks again, with a timeout of its own.
  accessTimer ||= setTimeout(forgetAccess, 10000);
  try {
    const {used, ...rest} = await api('access', {signal: AbortSignal.timeout(10000)});
    if (generation !== accessGeneration) return;
    stopWaiting(); access = {...rest, known: true}; updateMap();
    const fresh = lastUse === null ? [] : used.filter(item => item.at > lastUse);
    lastUse = used[0]?.at || lastUse || '';
    fresh.some(item => map.used(item.agent, item.resource));  // the latest that the map can show
  } catch (_) {
    if (generation !== accessGeneration) return;
    forgetAccess();
  } finally { if (accessLoading === generation) accessLoading = 0; }
}
const macOn = 'Mac notifications are on, even when this page is closed.';
const notifications = {
  asking: false,  // the message on the page says that macOS is asking
  mac: null,  // {enabled, asking, problem} when the background service can show its own, even with this page closed
  supported: 'Notification' in window, seen: new Set(), shown: new Map(),
  get enabled() { return this.supported && Notification.permission === 'granted' && localStorage.getItem('agentgate-notify') === 'on'; },
  changes: 0,  // clicks on the button, sent and answered
  update(waiting, mac, changes) {
    if (changes !== this.changes) mac = this.mac;  // this answer may be older than the click
    this.mac = mac; this.label();
    if (this.asking && !mac?.asking) {  // the owner has answered macOS
      this.asking = false; notice(mac?.enabled ? macOn : mac?.problem || '', !mac?.enabled);
    }
    if (mac?.enabled) {
      localStorage.setItem('agentgate-notify', 'off');  // also when they were turned on in another browser
      this.shown.forEach(shown => shown.close()); this.shown.clear();
    }
    const ids = new Set(waiting.map(item => item.id));
    for (const [id, shown] of this.shown) if (!ids.has(id)) { shown.close(); this.shown.delete(id); }
    for (const item of waiting) {
      if (this.seen.has(item.id)) continue;
      this.seen.add(item.id);
      if (!this.enabled || this.mac?.enabled || document.hasFocus() || item.agent === 'operator') continue;
      const shown = new Notification('Approval needed', {body: `${item.agent} wants ${item.credential}`, tag: item.id});
      shown.onclick = () => { window.focus(); selectApproval(item.id); shown.close(); };
      this.shown.set(item.id, shown);
    }
    for (const id of this.seen) if (!ids.has(id)) this.seen.delete(id);
  },
  label() {
    const button = $('notify-button'), problem = $('notify-problem');
    button.hidden = !this.supported && !this.mac;
    // The browser's own come first, so that they can always be turned off before the Mac's are turned on.
    const text = this.mac?.asking ? 'Cancel Mac notifications' : this.mac?.enabled ? 'Turn off Mac notifications'
      : this.enabled ? 'Turn off desktop notifications' : `Turn on ${this.mac ? 'Mac' : 'desktop'} notifications`;
    if (button.textContent !== text) button.textContent = text;
    const problemText = this.mac?.problem || '';
    if (problem.textContent !== problemText) problem.textContent = problemText;
    problem.hidden = !problemText;
  },
};
async function toggleMacNotifications() {
  const button = $('notify-button'), enabled = !notifications.mac.enabled && !notifications.mac.asking;
  button.disabled = true; notifications.asking = false; notifications.changes++;
  try {
    const mac = notifications.mac = await post('mac-notifications', {enabled});
    notifications.asking = mac.asking;
    if (mac.enabled) localStorage.setItem('agentgate-notify', 'off');  // never both kinds
    notice(mac.problem || (mac.enabled ? macOn : 'Mac notifications are off.'));
  } finally { notifications.changes++; button.disabled = false; notifications.label(); }
}
async function toggleNotifications() {
  if (notifications.mac && (notifications.mac.enabled || notifications.mac.asking || !notifications.enabled)) return toggleMacNotifications();
  if (notifications.enabled) localStorage.setItem('agentgate-notify', 'off');
  else if (await Notification.requestPermission() === 'granted') { localStorage.setItem('agentgate-notify', 'on'); notice('Notifications are on while AgentGate is open in a tab.'); }
  else notice('Your browser is blocking notifications for AgentGate. Allow them in its site settings.', true);
  notifications.label();
}
function renderApproval(pending, waiting = []) {
  // A request can be answered or expire while it is on screen.
  if (selectedApproval && !waiting.some(item => item.id === selectedApproval)) selectedApproval = null;
  if ((pending?.id || null) === pendingId && !redraw) return;
  redraw = false;
  const replaced = pendingId && pending && waiting.length && pending.id !== selectedApproval;
  pendingId = pending?.id || null;
  const target = $('approval-card'); target.replaceChildren();
  if (!pending) { empty(target, 'All clear. A request that needs your OK will appear here.'); return; }
  const isSend = pending.credential === 'gmail:send';
  const isPolicyChange = typeof pending.credential === 'string' && isRule(pending.credential);
  const card = node('article', undefined, 'card');
  const isEvent = pending.credential === 'calendar:write' && typeof pending.preview?.event?.summary === 'string';
  const comment = pending.credential === 'github:write' && typeof pending.preview?.comment?.body === 'string' ? pending.preview.comment : null;
  const isApi = !isPolicyChange && typeof pending.preview?.method === 'string' && typeof pending.preview?.url === 'string';
  const title = isPolicyChange ? 'Policy change' : (isSend && pending.preview ? pending.preview.subject || '(No subject)' : (isEvent ? 'New event: ' + pending.preview.event.summary : comment ? `Comment on ${comment.owner}/${comment.repo} #${comment.number}` : (isApi ? `${pending.preview.method} ${pending.preview.url}` : 'Access request')));
  const head = node('div', undefined, 'card-head'); head.append(node('h2', shown(title)));
  if (pending.expires_at) { const left = node('p', undefined, 'left'), time = node('b', timeLeft(pending.expires_at)); time.id = 'time-left'; left.append(time, ' left'); head.append(left); }
  const own = pending.agent === 'operator', asker = node('p', undefined, 'asker'); asker.append(node('b', own ? 'You' : pending.agent, 'agent-own'), own ? ' asked for this' : ' is asking you'); card.append(head, asker);
  detail(card, 'Access', pending.credential);
  if (pending.expires_at) detail(card, 'Expires if unanswered', formatDate(pending.expires_at));
  if (isSend && pending.preview) {
    if (pending.preview.from?.length) detail(card, 'From', shown(pending.preview.from));
    preview(card, pending.preview, true);
  } else if (comment) {
    detail(card, 'Posts as', comment.account || 'Unknown account'); detail(card, 'Where', comment.url);
    card.append(node('div', 'Comment', 'detail-label'), node('pre', shown(comment.body), 'request-details prose'));
  } else if (pending.preview !== undefined && pending.preview !== null) {
    card.append(node('div', isPolicyChange ? 'Policy proposal' : 'Request details', 'detail-label'), node('pre', shown(JSON.stringify(pending.preview, null, 2)), 'request-details'));
  }
  const actions = node('div', undefined, 'actions');
  for (const approved of [false, true]) {
    const label = approved ? (isSend ? 'Approve send' : (isPolicyChange ? 'Approve policy change' : (isEvent ? 'Approve event' : comment ? 'Approve comment' : (isApi ? 'Approve request' : 'Approve access')))) : 'Reject';
    const button = node('button', label, approved ? 'primary' : 'danger');
    const id = pending.id;
    button.addEventListener('click', async () => {
      actions.querySelectorAll('button').forEach(b => b.disabled = true);
      try { await post('approval', {id, approved}); map.answer(id, approved); notice(approved ? 'Approved. Check activity for the result.' : 'Request rejected.'); }
      catch (e) { notice(e.message, true); }
      // Draw the card again even if this request is still waiting. Keep pendingId, so the next request counts as a replacement.
      redraw = true; selectedApproval = null; await pollStatus();
    }); actions.append(button);
  }
  if (replaced) {
    // The previous request went away by itself: do not let a click meant for it answer this one.
    hold(actions);
  }
  card.append(actions); target.append(card);
}
async function loadActivity() {
  const data = await api('activity'); const list = $('activity-list'); list.replaceChildren();
  if (!data.activity.length) { empty(list, 'Activity will appear as you and your agents work.'); return; }
  for (const row of data.activity) {
    const item = node('div', undefined, 'activity-row'); item.append(node('time', new Date(row.timestamp).toLocaleString()));
    const description = node('div', row.credential_requested); description.append(node('small', row.agent + (row.policy_matched ? ' · ' + row.policy_matched : '')));
    item.append(description, node('b', row.decision)); list.append(item);
  }
}
const SERVICE_TEXT = {
  gmail: {label: 'Gmail', read: 'Search and read emails', write: 'Send email', ask: 'Ask before every send', writeResource: 'gmail:send',
    rows: [['Read emails','gmail:read'],['Create and inspect drafts','gmail:draft'],['Send email','gmail:send']]},
  github: {label: 'GitHub', read: 'Read repositories, files, issues, and pull requests', write: 'Create GitHub issues and comments', ask: 'Ask before every issue or comment', writeResource: 'github:write',
    rows: [['Read repositories, issues and pull requests','github:read'],['Create issues and comments','github:write']]},
  calendar: {label: 'Google Calendar', read: 'Read calendars, events, and free/busy', write: 'Create calendar events', ask: 'Ask before every event creation', writeResource: 'calendar:write',
    rows: [['Read calendars and events','calendar:read'],['Create events','calendar:write']]},
};
async function loadAgents() {
  const list = $('agent-list'); empty(list, 'Loading enrolled identities…');
  const data = await api('agents'); list.replaceChildren();
  if (!data.available) { empty(list, 'Agent identity management is not configured for this broker.'); $('agent-form').querySelector('button[type=submit]').disabled = true; return; }
  $('agent-form').querySelector('button[type=submit]').disabled = false;
  if (!data.agents.length) { empty(list, 'No agents are enrolled yet. Register an identity when you are ready to connect an agent.'); return; }
  for (const agent of data.agents) {
    const card = node('article', undefined, 'card agent-card');
    const head = node('div', undefined, 'card-head'); head.append(node('h2', agent.name || agent.id));
    const status = node('span', agent.status || 'unknown', 'pill status-' + (agent.status || 'unknown')); head.append(status); card.append(head); card.dataset.agent = agent.id; head.firstChild.className = 'agent-' + (agent.status === 'active' ? colorOf(data.agents.filter(row => row.status === 'active'), agent.id) : 'own');
    detail(card, 'Identity', agent.id);
    detail(card, 'Created', formatDate(agent.created_at));
    detail(card, 'Expires', agent.expires_at ? formatDate(agent.expires_at) : 'No expiry (migrated credential)');
    if (agent.revoked_at) detail(card, 'Revoked', formatDate(agent.revoked_at));
    const actions = node('div', undefined, 'actions');
    if (['active', 'expired'].includes(agent.status)) {
      const replace = node('button', 'Replace credential');
      replace.addEventListener('click', () => {
        reissueAgentId = agent.id; $('reissue-form').reset();
        $('reissue-message').textContent = `${agent.name || agent.id} gets a new credential file and keeps its permissions. Its current credential stops working at once, and requests it has waiting are cancelled.`;
        $('reissue-dialog').showModal();
      }); actions.append(replace);
    }
    if (agent.status === 'active') {
      const button = node('button', 'Revoke access', 'danger');
      button.addEventListener('click', () => {
        revokeAgentId = agent.id; revokeAgentName = agent.name || agent.id;
        $('revoke-message').textContent = `Revoke ${revokeAgentName}? This agent will no longer be able to authenticate.`;
        $('revoke-dialog').showModal();
      }); actions.append(button);
    }
    if (actions.childNodes.length) card.append(actions);
    list.append(card);
  }
  const go = list.dataset.go; delete list.dataset.go;
  if (go) [...list.children].find(card => card.dataset.agent === go)?.scrollIntoView({block: 'center'});
}
function formatDate(value) {
  const date = new Date(value || ''); return Number.isNaN(date.getTime()) ? (value || '—') : date.toLocaleString();
}
function showRegistrationResult(agent, credentialPath, heading = 'Identity registered') {
  const result = $('registration-result'); result.replaceChildren(); result.hidden = false;
  const title = node('h2', heading);
  const message = node('p', 'The credential was saved locally with private file permissions. Keep this path available to the agent process.');
  const pathLabel = node('div', 'Credential file', 'detail-label');
  const pathValue = node('div', credentialPath, 'credential-path');
  const commandLabel = node('div', 'Example agent command', 'detail-label');
  const quotedPath = "'" + credentialPath.replaceAll("'", "'\\''") + "'";
  const command = node('pre', `.venv/bin/python -m cli.agent --token-file ${quotedPath} status`, 'command-example');
  const copy = node('button', 'Copy command');
  copy.addEventListener('click', async () => {
    try { await navigator.clipboard.writeText(command.textContent); notice('Example command copied.'); }
    catch (_) { notice('Copy is unavailable here. Select and copy the example command.', true); }
  });
  result.append(title, message, pathLabel, pathValue, commandLabel, command, copy);
}
async function registerAgent(event) {
  event.preventDefault(); const form = event.currentTarget; const button = form.querySelector('button[type=submit]');
  const values = new FormData(form); const ttl = Number(values.get('ttl_hours'));
  if (!Number.isInteger(ttl) || ttl < 1 || ttl > 8760) { notice('Lifetime must be a whole number from 1 to 8760 hours.', true); return; }
  button.disabled = true;
  try {
    const data = await post('agent-register', {name: values.get('name'), ttl_hours: ttl});
    showRegistrationResult(data.agent, data.credential_path); form.reset(); form.elements.ttl_hours.value = '720';
    notice('Identity registered. The credential is stored in the private credential folder.'); await loadAgents();
  } catch (e) { notice(e.message, true); }
  finally { button.disabled = false; }
}
let polling = false, polls = 0, currentMode = null, disconnected = false, reachable = false;  // reachable: the last status check worked
async function pollStatus() {
  if (polling) return; polling = true;
  const changes = notifications.changes;
  try {
    const status = await api('status' + (selectedApproval ? '?' + new URLSearchParams({approval: selectedApproval}) : ''), {signal: AbortSignal.timeout(10000)});
    reachable = true;
    $('layout').classList.remove('offline'); $('connection-label').textContent = status.demo ? 'Sample data, no real accounts.' : 'Connected to AgentGate.';
    $('approval-badge').textContent = status.pending_count; $('approval-badge').hidden = !status.pending_count;
    // Visible from another tab, so a request is not missed until it times out.
    document.title = status.pending_count ? `(${status.pending_count}) AgentGate` : 'AgentGate';
    if (disconnected) { disconnected = false; notice('Broker reconnected.'); }
    const warnings = $('policy-warnings'), warningText = status.policy_warnings.length
      ? ['Check your policy file. These settings do nothing, so a rule may allow more than you meant:', ...status.policy_warnings].join('\n') : '';
    if (warnings.textContent !== warningText) warnings.textContent = warningText;
    warnings.hidden = !warningText;
    const problem = $('imessage-problem'), problemText = status.imessage_problem
      ? `iMessage has a problem, so texts to AgentGate may get no answer. ${errorText(status.imessage_problem)} Open iMessage for details.` : '';
    if (problem.textContent !== problemText) problem.textContent = problemText;
    problem.hidden = !problemText;
    currentMode = status.mode; $('mode-button').disabled = false;
    $('mode-label').textContent = status.mode === 'auto' ? 'Agents follow your saved permissions' : 'Agents ask you every time'; $('mode-button').textContent = status.mode === 'auto' ? 'Ask me every time' : 'Use my permissions';
    waitingNow = status.waiting; notifications.update(status.waiting, status.mac_notifications, changes); renderApproval(status.pending, status.waiting); updateMap(); showChosen(); showQueue();
    const due = ++polls % 4 === 0 || !access.known || waitingNow.some(item => item.agent !== 'operator' && !access.agents.some(agent => agent.id === item.agent));
    if (due && !accessLoading) loadAccess();
  } catch (e) {
    $('layout').classList.add('offline'); $('connection-label').textContent = 'Not connected to AgentGate.';
    disconnected = true; currentMode = null; $('mode-button').disabled = true;
    reachable = false; forgetAccess();  // it may change while out of reach
    document.title = 'AgentGate (disconnected)'; notice(e.message + ' Keep the app broker running.', true);
  } finally { polling = false; }
}
let permissionRevision = null, permissionGeneration = 0, permissionProposal = null, permissionWindows = [];
async function loadPermissionAgents() {
  $('permissions-save').disabled = true; permissionRevision = null;
  const data = await api('agents'); const select = $('permission-agent'); const previous = select.value;
  select.replaceChildren();
  for (const agent of data.agents || []) {
    const option = node('option', agent.name + (agent.status === 'active' ? '' : ' · ' + agent.status));
    option.value = agent.id; option.disabled = agent.status !== 'active'; select.append(option);
  }
  const active = (data.agents || []).filter(a => a.status === 'active');
  if (!active.length) { notice('Register an active agent before setting permissions.', true); return; }
  select.value = active.some(a => a.id === previous) ? previous : active[0].id;
  await loadPermissions();
}
async function loadPermissions() {
  const generation = ++permissionGeneration; permissionRevision = null; $('permissions-save').disabled = true;
  const id = $('permission-agent').value;
  const service = $('permission-service').value;
  const data = await api('permissions?' + new URLSearchParams({agent_id:id,service}));
  if (generation !== permissionGeneration || $('permission-agent').value !== id || $('permission-service').value !== service) return;
  permissionWindows = data.time_windows || [];
  $('permission-windows').hidden = !permissionWindows.length;
  $('permission-windows').textContent = 'Existing time-window rules:\n' + permissionWindows.map(w => w.resource + ': ' + w.start + '–' + w.end + ' (' + w.policy + ')').join('\n') + '\nChoose each new all-time setting explicitly.';
  $('permission-window-ack-label').hidden = !permissionWindows.length;
  $('permission-window-ack').checked = false; $('permission-window-ack').required = !!permissionWindows.length;
  $('permission-draft-label').hidden = service !== 'gmail';
  $('permission-draft').required = service === 'gmail';
  $('permission-read-label').textContent = SERVICE_TEXT[service].read;
  $('permission-send-label').textContent = SERVICE_TEXT[service].write;
  $('permission-send').querySelector('option[value=ask]').textContent = SERVICE_TEXT[service].ask;
  $('permission-read').value = permissionWindows.length ? '' : data.permissions[service + ':read'];
  $('permission-draft').value = service === 'gmail' ? (permissionWindows.length ? '' : data.permissions['gmail:draft']) : 'deny';
  $('permission-send').value = permissionWindows.length ? '' : data.permissions[SERVICE_TEXT[service].writeResource];
  permissionRevision = data.revision; $('permissions-save').disabled = data.agent.status !== 'active';
}
$('permission-service').addEventListener('change', () => loadPermissions().catch(e => notice(e.message,true)));
$('permission-agent').addEventListener('change', () => loadPermissions().catch(e => notice(e.message, true)));
$('permissions-refresh').addEventListener('click', () => loadPermissionAgents().catch(e => notice(e.message, true)));
$('permissions-form').addEventListener('submit', event => {
  event.preventDefault(); if (!permissionRevision) return;
  const service = $('permission-service').value;
  const permissions = {[service + ':read']:$('permission-read').value, [SERVICE_TEXT[service].writeResource]:$('permission-send').value};
  if (service === 'gmail') permissions['gmail:draft'] = $('permission-draft').value;
  permissionProposal = {agent_id:$('permission-agent').value, service, permissions, revision:permissionRevision, acknowledge_time_windows:$('permission-window-ack').checked};
  const labels = {allow:'Allow without asking in AUTO mode',ask:'Ask me each time',deny:'Deny'};
  const rows = SERVICE_TEXT[service].rows;
  $('permissions-review').textContent = 'Agent: ' + permissionProposal.agent_id + '\nService: ' + SERVICE_TEXT[service].label + '\nRules apply at all times and override earlier rules for this service.\n\n' + rows.map(([label,key]) => label + ': ' + labels[permissions[key]]).join('\n') + (permissionWindows.length ? '\nExisting time restrictions explicitly acknowledged.' : '');
  $('permissions-dialog').showModal();
});
$('permissions-cancel').addEventListener('click', () => {permissionProposal = null; $('permissions-dialog').close();});
$('permissions-confirm').addEventListener('click', async event => {
  if (!permissionProposal) return;
  const button = event.currentTarget; button.disabled = true;
  try {
    const data = await post('permissions', permissionProposal); permissionRevision = data.revision;
    $('permissions-dialog').close(); permissionProposal = null;
    notice('Permissions saved. Pending agent requests were cancelled.'); await pollStatus();
  } catch (error) {
    $('permissions-dialog').close(); permissionProposal = null; permissionRevision = null;
    $('permissions-save').disabled = true; notice(error.message + ' Reload rules before reviewing again.', true);
  } finally { button.disabled = false; }
});

document.querySelectorAll('[data-view]').forEach(b => b.addEventListener('click', () => showView(b.dataset.view)));
$('search-form').addEventListener('submit', e => {e.preventDefault(); loadInbox().catch(e => notice(e.message, true));});
$('refresh-button').addEventListener('click', () => loadInbox().catch(e => notice(e.message, true)));
$('more-button').addEventListener('click', () => loadInbox(nextPage).catch(e => notice(e.message, true)));
$('draft-more-button').addEventListener('click', () => loadDrafts(nextDraftPage).catch(e => notice(e.message, true)));
$('draft-refresh').addEventListener('click', () => loadDrafts().catch(e => notice(e.message, true)));
$('activity-refresh').addEventListener('click', () => loadActivity().catch(e => notice(e.message, true)));
$('agents-refresh').addEventListener('click', () => loadAgents().catch(e => notice(e.message, true)));
$('agent-form').addEventListener('submit', registerAgent);
$('confirm-revoke').addEventListener('click', async e => {
  e.preventDefault(); if (!revokeAgentId) return;
  const button = e.currentTarget; button.disabled = true;
  try { await post('agent-revoke', {id: revokeAgentId}); $('revoke-dialog').close(); notice(`Access revoked for ${revokeAgentName}.`); revokeAgentId = revokeAgentName = null; await loadAgents(); }
  catch (error) { notice(error.message, true); }
  finally { button.disabled = false; }
});
$('reissue-cancel').addEventListener('click', () => $('reissue-dialog').close());
$('reissue-form').addEventListener('submit', async e => {
  e.preventDefault(); if (!reissueAgentId) return;
  const button = e.target.querySelector('[type=submit]'); button.disabled = true;
  try {
    const data = await post('agent-reissue', {id: reissueAgentId, ttl_hours: Number(new FormData(e.target).get('ttl_hours'))});
    $('reissue-dialog').close(); reissueAgentId = null;
    showRegistrationResult(data.agent, data.credential_path, `New credential for ${data.agent.name}`); $('registration-result').scrollIntoView({block: 'center'});
    notice('Credential replaced. Restart the agent if it does not reread its credential file.'); await loadAgents();
  } catch (error) { $('reissue-dialog').close(); notice(error.message, true); }
  finally { button.disabled = false; }
});
$('mode-button').addEventListener('click', async () => {
  if (!currentMode) return;
  const mode = currentMode === 'auto' ? 'manual' : 'auto'; $('mode-button').disabled = true;
  try { await post('mode', {mode}); notice((mode === 'auto' ? 'Your saved permissions are in effect.' : 'Every agent request now asks you.') + ' Waiting agent requests were cancelled.'); await pollStatus(); }
  catch (e) { notice(e.message, true); }
  finally { $('mode-button').disabled = !currentMode; }
});
$('notify-button').addEventListener('click', () => toggleNotifications().catch(e => notice(e.message, true)));
$('compose-button').addEventListener('click', () => { $('compose-form').reset(); $('compose-form').querySelector('[type=submit]').disabled = false; $('compose-dialog').showModal(); });
$('close-compose').addEventListener('click', () => $('compose-dialog').close());
$('compose-form').addEventListener('submit', async e => {
  e.preventDefault(); const button = e.target.querySelector('[type=submit]'); button.disabled = true;
  try { await post('draft', Object.fromEntries(new FormData(e.target))); $('compose-dialog').close(); notice('Draft saved to Gmail. Nothing has been sent.'); showView('drafts'); }
  catch(e) { notice(e.message + ' Check Gmail before saving again; the draft may have been created.', true); $('compose-dialog').close(); }
});
if (!token) { notice('Open AgentGate using the operator launcher to unlock this window.', true); showLocked(); }
else {
  showView('approvals'); pollStatus();
  // Asks the services once whether the saved sign-ins still work. The map leads only to those that do.
  api('connections').then(loadAccess).catch(() => {});
  document.addEventListener('visibilitychange', loadAccess);
  notifications.label(); new Worker('/app/timer.js').onmessage = pollStatus;
}
function showLocked() { empty($('approval-card'), 'Locked.'); document.querySelectorAll('.nav-item').forEach(item => item.disabled = true); }
