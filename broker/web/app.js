import {renderConnections} from './connections.js';
import {renderGrants} from './grants.js';
import {errorText, renderIMessage} from './imessage.js';
import {renderJobs} from './jobs.js';
import {renderApiKeys} from './apikeys.js';
import {node, detail, preview, shown} from './message.js';
import {renderPermissions} from './permissions.js';
import {OUTCOMES, happened, inFull, inShort, parse, quoted, serviceLabel, toCheck} from './words.js';
import {colorOf, createMap, isRule, requestName, timeLeft} from './map.js';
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
let permissionsFor = null, reissueAgentId = null, revokeAgentId = null, revokeAgentName = null;
function notice(message, error = false) { $('notice').textContent = message; $('notice').classList.toggle('error', error); $('notice').hidden = !message; }
async function api(action, options = {}) {
  const changing = options.method === 'POST';
  let response, result;
  try {
    response = await fetch('/api/' + action, { ...options, headers: { Authorization: 'Bearer ' + token, ...(options.body ? {'Content-Type': 'application/json'} : {}) } });
    result = await response.json();
  } catch (e) {
    if (changing) renewAccess();  // only the answer may be lost, and the change made
    throw e;
  }
  const renewed = changing && renewAccess();
  if (!response.ok || !result.ok) throw Object.assign(new Error(result.reason || 'Request failed.'), {answered: response.status !== 500});
  // It may have changed what agents may do, so the map has to know before the page says that it is done.
  await renewed;
  return result.data;
}
const TITLES = {inbox:'Inbox', drafts:'Drafts', approvals:'Approvals', jobs:'Jobs', activity:'Activity', agents:'Agents', permissions:'Permissions', connections:'Connections', apikeys:'API keys', grants:'Temporary access', imessage:'iMessage'};
const SECTIONS = {inbox:'mail', drafts:'mail', permissions:'agents', connections:'agents', apikeys:'agents', grants:'agents', imessage:'agents'};
const post = (action, data) => api(action, {method: 'POST', body: JSON.stringify(data)});
function showView(view) {
  viewController?.destroy?.(); viewController = null;
  const panel = $('panel'); panel.getAnimations().forEach(old => old.cancel());  // or the page before would still set the size of this one
  const generation = ++viewGeneration, before = !activeView || $('layout').dataset.section === 'mail' ? 0 : panel.offsetHeight;
  activeView = view; $('panel').scrollTop = 0;
  const section = SECTIONS[view] || view;
  document.querySelectorAll('.view').forEach(n => n.hidden = n.id !== view + '-view');
  document.querySelectorAll('.nav-item').forEach(n => { if (n.dataset.section ? n.dataset.section === section : n.dataset.view === view) n.setAttribute('aria-current', 'page'); else n.removeAttribute('aria-current'); });
  document.querySelectorAll('.subnav').forEach(n => n.hidden = n.dataset.subnav !== section);
  $('layout').dataset.view = view; $('layout').dataset.section = section;
  $('view-title').textContent = TITLES[view];
  // The sheet beside the gate grows or shrinks along with it. What is on it is in its place at once, so a quick click
  // does not miss: growing only uncovers it.
  const after = panel.offsetHeight;
  if (before && after !== before && section !== 'mail' && !narrow.matches && !matchMedia('(prefers-reduced-motion: reduce)').matches) panel.animate(after > before ? [{clipPath: `inset(-90px -90px ${after - before}px)`}, {clipPath: 'inset(-90px -90px 0px)'}] : [{height: before + 'px'}, {height: after + 'px'}], {duration: 450, easing: 'cubic-bezier(.4, 0, .2, 1)'});
  if (view !== 'agents') chosenAgent = null;
  fromTheTop(); updateMap(); loadAccess();
  if (view === 'connections') renderConnections($('connections-view'), api).then(controller => { if (generation === viewGeneration) viewController = controller; else controller?.destroy?.(); }).catch(e => notice(e.message,true));
  if (view === 'imessage') renderIMessage($('imessage-view'), api).then(controller => { if (generation === viewGeneration) viewController = controller; else controller?.destroy?.(); }).catch(e => notice(e.message,true));
  if (view === 'jobs') renderJobs($('jobs-view'), api, {notice, colorOf: id => colorOf(access.agents, id)}).catch(e => notice(e.message,true));
  if (view === 'apikeys') renderApiKeys($('apikeys-view'), api).catch(e => notice(e.message,true));
  if (view === 'grants') renderGrants($('grants-view'), api).catch(e => notice(e.message,true));
  if (view === 'drafts') loadDrafts().catch(e => notice(e.message, true));
  if (view === 'activity') loadActivity().catch(e => notice(e.message, true));
  if (view === 'permissions') renderPermissions($('permissions-view'), api, {agent: permissionsFor, notice, saved: pollStatus}).catch(e => notice(e.message, true));
  permissionsFor = null;
  if (view === 'agents') loadAgents().catch(e => notice(e.message, true));
  if (view === 'inbox') loadInbox().catch(e => notice(e.message, true));
}
function empty(target, text) { target.replaceChildren(node('div', text, 'empty')); }
// The list shows only the name when there is one. The open email shows the whole address.
const senderName = from => from.match(/^"?([^"<]*[^"<\s])"?\s*<[^<>]+>$/)?.[1] || from;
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
    const sender = node('div', undefined, 'sender'); sender.append(node('span', (message.from || []).map(senderName).join(', ') || 'Unknown sender'));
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
  const meta = node('div', undefined, 'message-meta'); detail(meta, 'From', message.from); const sent = new Date(message.date); detail(meta, 'Date', Number.isNaN(sent.getTime()) ? message.date : sent.toLocaleString(undefined, {dateStyle: 'full', timeStyle: 'short'})); target.append(meta); preview(target, message);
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
let selectedApproval = null, chosenAgent = null, access = {agents: [], services: [], known: null}, accessAt = 0, accessGeneration = 0, accessLoading = 0, accessTimer = 0, renewing = false, accessShown = [], waitingNow = [], lastUse = null, jobQuestions = 0;
let bring = null;  // the request the operator just chose, until it is on screen
// Answering a request, removing an agent or opening a confirmation takes away the button that had the focus. Without this, a keyboard or
// screen reader user would be back at the top of the page, so go to the heading of what is there now.
let lastFocus = null;
document.addEventListener('focusin', event => { lastFocus = $('panel').contains(event.target) ? event.target : null; });
new MutationObserver(() => {
  // Just after it is hidden, the browser may still call it the active element.
  if (!lastFocus || ![document.body, lastFocus].includes(document.activeElement) || (lastFocus.isConnected && lastFocus.getClientRects().length)) return;
  const heading = activeView === 'approvals' ? document.querySelector('#approval-card :is(h2, .empty)') : document.querySelector('.view:not([hidden]) h2');
  if (heading) { heading.tabIndex = -1; heading.focus({preventScroll: true}); }
}).observe($('panel'), {childList: true, subtree: true, attributeFilter: ['hidden']});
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
// One marble for each waiting request. The row keeps its height, so that another one arriving does not move the buttons below it.
function showQueue() {
  const queue = $('queue'), count = $('queue-count'), waiting = waitingNow.length, ids = waitingNow.map(item => item.id);
  const text = !waiting ? '' : waiting === 1 ? '1 request is waiting.' : `${waiting} requests are waiting.`;
  if (count.textContent !== text) count.textContent = text;
  const tabs = new Map([...queue.children].map(tab => [tab.dataset.id, tab]));
  for (const [id, tab] of tabs) if (!ids.includes(id)) tab.remove();
  for (const item of waitingNow) {
    let tab = tabs.get(item.id);
    if (!tab) {
      tab = node('button'); tab.dataset.id = item.id; tab.append(node('i'), node('span', `${item.agent === 'operator' ? 'You' : item.agent}: ${requestName(item.credential)}, `, 'unseen'), node('time'));
      tab.addEventListener('click', () => selectApproval(item.id)); queue.append(tab);
    }
    const marble = 'marble agent-' + colorOf(access.agents, item.agent), left = timeLeft(item.expires_at), open = String(item.id === pendingId);
    if (tab.firstChild.className !== marble) tab.firstChild.className = marble;
    if (tab.lastChild.textContent !== left) tab.lastChild.textContent = left;
    if (tab.getAttribute('aria-pressed') !== open) { tab.setAttribute('aria-pressed', open); if (open === 'true') queue.scrollLeft = tab.offsetLeft - queue.clientWidth / 2; }
  }
}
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
  // Access is asked for every few seconds on every page, also in the background. After a sleep it may be from hours ago.
  if (access.known && Date.now() - accessAt > 15000) access = {agents: [], services: [], known: false};
  // A problem with the drawing must never stop status checks or approvals.
  try { map.update({...access, waiting: waitingNow, mode: currentMode, current: activeView === 'approvals' ? pendingId : null, selected: chosenAgent,
    // On a small screen the request itself comes first.
    onlyWaiting: narrow.matches && activeView === 'approvals' && waitingNow.length > 0, height: narrow.matches ? 0 : 520,
    // What the page beside it leaves free. With nothing waiting, that is all of it.
    room: narrow.matches || (activeView === 'approvals' && !pendingId) ? 0 : Math.round($('panel').getBoundingClientRect().left), questions: jobQuestions}); }
  catch (e) { console.error(e); }
  const left = $('time-left'), item = waitingNow.find(row => row.id === pendingId);
  if (left && item) left.textContent = timeLeft(item.expires_at);
  noteStarted();
  for (const asker of document.querySelectorAll('.asker b:first-child')) asker.className = 'agent-' + colorOf(access.agents, asker.textContent);
}
narrow.addEventListener('change', updateMap); addEventListener('resize', updateMap);
// Show no access rather than access that may be gone. Waiting requests stay on the map.
function forgetAccess() { accessGeneration++; accessLoading = 0; stopWaiting(); access = {agents: [], services: [], known: false}; updateMap(); listAccess(); accessIsShown(); }
function stopWaiting() { clearTimeout(accessTimer); accessTimer = 0; renewing = false; }
// After a change made here. Returns once the map shows an answer to a question asked from now on, whichever one that is, or no access at
// all, which it does if there is none within a second.
function renewAccess() {
  if (!token || !reachable) return;
  const shown = new Promise(done => accessShown.push({from: accessGeneration + 1, done}));
  // Another change does not give the first one more time.
  if (!renewing) { clearTimeout(accessTimer); accessTimer = setTimeout(forgetAccess, 1000); renewing = true; }
  loadAccess(); return shown;
}
// Only the newest question may change what is shown, so this is always called for the latest one.
function accessIsShown() { accessShown = accessShown.filter(({from, done}) => from > accessGeneration || done()); }
async function loadAccess() {
  // Without a good status check, nothing on the map may look current.
  if (!token || !reachable) return;
  const asked = Date.now(), generation = accessLoading = ++accessGeneration;
  // Counted from the first question without an answer: each page that opens asks again, with a timeout of its own.
  accessTimer ||= setTimeout(forgetAccess, 10000);
  try {
    const {used, accounts, ...rest} = await api('access', {signal: AbortSignal.timeout(10000)});
    if (generation !== accessGeneration) return;
    stopWaiting();
    // An account the owner added is a line's end of its own, after the main one of its service.
    const services = rest.services.flatMap(main => [main, ...accounts.filter(row => row.service === main.id)
      .map(row => ({id: `${row.service}.${row.name}`, label: serviceLabel(row.service, row.name), connected: row.connected}))]);
    access = {...rest, services, known: true}; accessAt = asked; updateMap(); listAccess(); accessIsShown();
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
    $('notify-how').hidden = !!problemText || !text.startsWith('Turn on Mac');  // before macOS asks: its message goes away quickly
    if (problem.textContent !== problemText) problem.textContent = problemText;
    problem.hidden = !problemText;
  },
};
async function toggleMacNotifications() {
  const button = $('notify-button'), enabled = !notifications.mac.enabled && !notifications.mac.asking;
  button.disabled = true; notifications.asking = false; notifications.changes++;
  try {
    const answer = post('mac-notifications', {enabled});
    if (enabled) {  // long enough to be seen: the answer can come at once and be the same as last time
      notice('Asking macOS…');
      await Promise.allSettled([answer, new Promise(done => setTimeout(done, 400))]);
    }
    const mac = notifications.mac = await answer;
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
const OLD = Date.UTC(1973, 0);  // until then, some zones were not whole minutes from UTC
// A time as Google Calendar keeps it: a whole day, or a moment, shown in the event's own time zone if it has one.
function eventTime(value, ending) {
  const at = new Date(value.dateTime), zone = value.timeZone ? ` · ${value.timeZone}` : '';
  if (value.date) return (ending ? 'Before ' : '') + value.date + ' (all day)' + zone;
  if (isNaN(at) || at < OLD || /\.\d*[1-9]/.test(value.dateTime)) return value.dateTime + zone;  // as given: unreadable here, or not exact in the words below
  const parts = {weekday: 'long', year: 'numeric', month: 'long', day: 'numeric', hour: 'numeric', minute: '2-digit', timeZoneName: 'short',
    ...(at.getSeconds() ? {second: '2-digit'} : {}), ...(zone ? {timeZone: value.timeZone} : {})};
  try { return at.toLocaleString(undefined, parts) + zone; } catch (_) { return String(value.dateTime) + zone; }  // a zone this browser does not know
}
// A request can wait for hours, and its event does not. Looked at again with every status check, as the card may stay open that long.
let noteStarted = () => {};
function whenStarted(card, start) {
  detail(card, 'Note', 'It has already begun, or is over.');
  const note = [...card.children].slice(-2);
  noteStarted = () => { const begun = hasBegun(start); for (const part of note) part.hidden = !begun; };
  noteStarted();
}
function hasBegun(start) {
  if (!start?.date) return new Date(start?.dateTime) < Date.now();  // false if there is no time, or none that can be read
  const today = timeZone => { const now = {}; for (const {type, value} of new Intl.DateTimeFormat('en-US', {timeZone, year: 'numeric', month: '2-digit', day: '2-digit'}).formatToParts()) now[type] = value; return `${now.year}-${now.month}-${now.day}`; };
  try { return start.date <= today(start.timeZone || undefined); } catch (_) { return start.date <= today(); }  // a zone this browser does not know
}
// Everything about the event that is there now and, beside it, everything that would be sent.
const ANSWERS = {accepted: 'Yes', declined: 'No', tentative: 'Maybe'};
function eventReview(card, preview) {
  const answers = preview.answer_event, now = preview.cancel_event || (answers || preview.change_event).now, change = preview.change_event?.change || {};
  detail(card, 'Account', preview.account); detail(card, 'Calendar', shown(preview.calendar_id)); detail(card, 'Event ID', preview.event_id);
  whenStarted(card, change.start || now.start);
  if (now.one_of_a_series) detail(card, 'Applies to', 'This date only. The rest of the series stays.');
  const read = (key, value) => key === 'start' || key === 'end' ? eventTime(value, key === 'end') : shown(value);
  for (const [key, label] of [['summary', 'Title'], ['start', 'Starts'], ['end', 'Ends'], ['location', 'Location'], ['description', 'Description']]) {
    const has = now[key] !== undefined;
    if (!(key in change)) { if (has) detail(card, label, key === 'end' && now.end_time_unspecified ? 'Not set' : read(key, now[key])); continue; }
    // Nothing there and removing get labels of their own, so that no text an agent writes can look the same.
    if (has) detail(card, `${label} now`, read(key, now[key])); else detail(card, `${label} is now`, 'not set');
    if (change[key] === '') detail(card, `${label} will be`, 'removed'); else detail(card, `${label} after`, read(key, change[key]));
    card.lastElementChild.classList.add('changed');
  }
  if (answers) {
    detail(card, 'Organizer', shown(now.organizer));
    if (now.organizer_name) detail(card, 'Organizer’s name', shown(now.organizer_name));
    detail(card, 'Guests', now.guests === undefined ? 'Google does not show them all' : String(now.guests));
    if (answers.attendee.email !== preview.account) detail(card, 'Invited as', shown(answers.attendee.email));
    if (answers.attendee.displayName) detail(card, 'Your name there', shown(answers.attendee.displayName));
    if (answers.attendee.comment) detail(card, 'Your note, kept', shown(answers.attendee.comment));
    if (answers.attendee.additionalGuests) detail(card, 'You bring', `${answers.attendee.additionalGuests} more`);
    detail(card, 'Answer now', ANSWERS[answers.answered] || 'None yet');
    detail(card, 'Answer after', ANSWERS[answers.answer] || shown(answers.answer)); card.lastElementChild.classList.add('changed');
  }
  if (now.attachments) detail(card, 'Attached', shown(now.attachments.join('\n')));
  const also = [now.video_call && 'a video call', now.own_reminders && 'reminders of its own'].filter(Boolean);
  if (also.length) detail(card, 'Also has', also.join(' and '));
  card.append(node('p', answers ? 'Your answer goes to the organizer. Other guests may see it too, and Google may email it to people who do not use Google Calendar.' : 'Anyone who can see this calendar will see the change, and Google may notify people who asked it to.' + (preview.change_event ? ' The event keeps its reminders.' : ''), 'hint'));
}
// Everything about the event that would be added, and everyone who would be invited to it.
function newEvent(card, {account, calendar_id, event}) {
  detail(card, 'Account', account); detail(card, 'Calendar', shown(calendar_id)); detail(card, 'Title', shown(event.summary));
  detail(card, 'Starts', eventTime(event.start)); detail(card, 'Ends', eventTime(event.end, true)); whenStarted(card, event.start);
  if (event.location) detail(card, 'Location', shown(event.location));
  if (event.description) detail(card, 'Description', shown(event.description));
  detail(card, 'Reminders', 'None');
  const guests = event.attendees || [];
  if (guests.length) { detail(card, guests.length === 1 ? 'Guest' : `${guests.length} guests`, shown(guests.map(guest => guest.email).join('\n'))); card.lastElementChild.classList.add('changed'); }
  card.append(node('p', guests.length ? 'Google will email an invitation from you to every guest. They see everything above and each other, and can invite more people. If an address is a group, everyone in it may be invited.' : 'Nobody is invited.', 'hint'));
}
// A request is read from its start. Without this, one that replaces another would show only its buttons to an operator who had scrolled down.
function fromTheTop() {
  if (activeView !== 'approvals') return;
  $('panel').scrollTop = 0;
  if ($('panel').getBoundingClientRect().top < 0) $('panel').scrollIntoView({block: 'start'});  // on a small screen the whole page scrolls
}
// Requests whose answer is on its way or was taken. Each gets one, also when the operator looks at another in between, or when a status check
// from before the answer arrives after it.
const answering = new Set();
function renderApproval(pending, waiting = []) {
  // A request can be answered or expire while it is on screen.
  if (selectedApproval && !waiting.some(item => item.id === selectedApproval)) selectedApproval = null;
  if ((pending?.id || null) === pendingId && !redraw) return;
  redraw = false;
  const replaced = pendingId && pending && waiting.length && pending.id !== selectedApproval, other = (pending?.id || null) !== pendingId;
  pendingId = pending?.id || null;
  const target = $('approval-card'); target.replaceChildren(); noteStarted = () => {};
  if (!pending) { empty(target, 'All clear. A request that needs your OK will appear here.'); return; }
  const base = parse(pending.credential).base, isSend = base === 'gmail:send';
  const isPolicyChange = typeof pending.credential === 'string' && isRule(pending.credential);
  const card = node('article', undefined, 'card');
  const isEvent = base === 'calendar:write' && typeof pending.preview?.event?.summary === 'string';
  const guests = isEvent && pending.preview.event.attendees?.length;
  const cancels = base === 'calendar:write' && pending.preview?.cancel_event, answers = base === 'calendar:write' && pending.preview?.answer_event, alters = cancels || answers || (base === 'calendar:write' && pending.preview?.change_event);
  const comment = base === 'github:write' && typeof pending.preview?.comment?.body === 'string' ? pending.preview.comment : null;
  const isApi = !isPolicyChange && typeof pending.preview?.method === 'string' && typeof pending.preview?.url === 'string';
  const title = isPolicyChange ? 'Policy change' : (isSend && pending.preview ? pending.preview.subject || '(No subject)' : (isEvent ? (guests ? `Invite ${guests} guest${guests === 1 ? '' : 's'} to ` : 'New event: ') + quoted(pending.preview.event.summary) : alters ? `${cancels ? 'Cancel event' : answers ? `Answer ${ANSWERS[answers.answer] || ''} to` : 'Change event'}: ${(cancels || alters.now).summary || '(No title)'}` : comment ? `Comment on ${comment.owner}/${comment.repo} #${comment.number}` : (isApi ? `${pending.preview.method} ${pending.preview.url}` : 'Access request')));
  const head = node('div', undefined, 'card-head'); head.append(node('h2', shown(title)));
  if (pending.expires_at) { const left = node('p', undefined, 'left'), time = node('b', timeLeft(pending.expires_at)); time.id = 'time-left'; left.append(time, ' left'); head.append(left); }
  const own = pending.agent === 'operator', asker = node('p', undefined, 'asker'); asker.append(node('b', own ? 'You' : pending.agent, 'agent-own'), own ? ' asked for this' : ' is asking you'); card.append(head, asker);
  detail(card, 'Access', inFull(pending.credential)); if (parse(pending.credential).service) detail(card, 'Name in your rules', pending.credential);
  if (pending.account && !alters && !isEvent) detail(card, 'Account', shown(pending.account.address || 'Address not known'));  // an event names its own
  if (pending.job) detail(card, 'From its job', `“${shown(pending.job)}”. The agent went on without waiting.`);
  if (pending.expires_at) detail(card, 'Expires if unanswered', formatDate(pending.expires_at));
  if (isSend && pending.preview) {
    if (pending.preview.from?.length) detail(card, 'From', shown(pending.preview.from));
    preview(card, pending.preview, true);
  } else if (comment) {
    detail(card, 'Posts as', comment.account || 'Unknown account'); detail(card, 'Where', comment.url);
    card.append(node('div', 'Comment', 'detail-label'), node('pre', shown(comment.body), 'request-details prose'));
  } else if (alters) {
    eventReview(card, pending.preview);
  } else if (isEvent) {
    newEvent(card, pending.preview);
  } else if (pending.preview !== undefined && pending.preview !== null) {
    card.append(node('div', isPolicyChange ? 'Policy proposal' : 'Request details', 'detail-label'), node('pre', shown(JSON.stringify(pending.preview, null, 2)), 'request-details'));
  }
  const actions = node('div', undefined, 'actions');
  for (const approved of [false, true]) {
    const label = approved ? (isSend ? 'Approve send' : (isPolicyChange ? 'Approve policy change' : (isEvent ? (guests ? 'Approve and invite' : 'Approve event') : alters ? (cancels ? 'Approve cancelling' : answers ? 'Approve answer' : 'Approve change') : comment ? 'Approve comment' : (isApi ? 'Approve request' : 'Approve access')))) : 'Reject';
    const button = node('button', label, approved ? 'primary' : 'danger');
    const id = pending.id; button.disabled = answering.has(id);
    button.addEventListener('click', async () => {
      if (answering.has(id)) return;
      answering.add(id); actions.querySelectorAll('button').forEach(b => b.disabled = true);
      try { await api('approval', {method: 'POST', body: JSON.stringify({id, approved}), signal: AbortSignal.timeout(15000)}); setTimeout(() => answering.delete(id), 60000); map.answer(id, approved); notice(approved ? 'Approved. Check activity for the result.' : 'Request rejected.'); }
      catch (e) {
        answering.delete(id);
        if (pendingId === id) $('approval-card').querySelectorAll('.actions button').forEach(b => b.disabled = false);  // at once: a status check may be stuck too
        notice(e.name === 'TimeoutError' ? 'AgentGate did not answer. If the request is still here, try again.' : e.message, true);
      }
      // Draw the card again even if this request is still waiting. Keep pendingId, so the next request counts as a replacement. Another
      // request that the operator has opened meanwhile stays as it is.
      if (pendingId === id) redraw = true;
      if (selectedApproval === id) selectedApproval = null;
      await pollStatus();
    }); actions.append(button);
  }
  if (replaced) {
    // The previous request went away by itself: do not let a click meant for it answer this one.
    hold(actions);
  }
  target.append(card, actions);
  if (other) fromTheTop();
}
async function loadActivity() {
  const data = await api('activity'), target = $('activity-list'); target.replaceChildren();
  if (!data.activity.length) { empty(target, 'What your agents do will appear here.'); return; }
  let day = null; const today = new Date();
  const dayName = at => at.toDateString() === today.toDateString() ? 'Today' : at.toLocaleDateString(undefined, {weekday: 'long', month: 'long', day: 'numeric',
    ...(at.getFullYear() === today.getFullYear() ? {} : {year: 'numeric'})});
  for (const row of data.activity) {
    const at = new Date(row.timestamp), date = dayName(at);
    if (date !== day) { day = date; target.append(node('h3', date, 'day')); }
    const own = row.agent === 'operator', item = node('div', undefined, 'activity-row'), what = node('div', shown(happened(row.agent, row.credential_requested))), who = node('small');
    who.append(node('b', own ? 'You' : row.agent, 'agent-' + (own ? 'own' : colorOf(access.agents, row.agent))), row.policy_matched ? ' · ' + shown(row.policy_matched) : '');
    const time = node('time', at.toLocaleTimeString(undefined, {hour: 'numeric', minute: '2-digit'})); time.dateTime = row.timestamp; time.title = at.toLocaleString();
    what.append(who); if (row.decision === 'uncertain') what.append(node('small', toCheck(row.credential_requested)));
    item.append(what, time, node('b', OUTCOMES[row.decision] || row.decision, 'is-' + row.decision)); target.append(item);
  }
}
async function checkActivity() {
  const button = $('activity-check'), target = $('activity-result'), count = (n, what) => `${n.toLocaleString()} ${what}${n === 1 ? '' : 's'}`;
  button.disabled = true; target.replaceChildren(node('p', 'Checking…', 'hint'));
  try {
    const found = await api('activity-check'); target.replaceChildren();
    if (!found.available) { target.append(node('p', 'This log has no seals yet, so it cannot be checked. Restart AgentGate to add them.')); return; }
    const total = found.problems.length + found.more_problems;
    target.append(node('p', total ? `Found ${count(total, 'problem')}.`
      : found.checked ? `Nothing was changed or removed. Checked ${count(found.checked, 'record')} since ${new Date(found.since).toLocaleString()}.`
      : 'There is nothing to check yet.', total ? 'error' : ''));
    if (total) { const all = node('ul'); all.append(...found.problems.map(text => node('li', text))); target.append(all); }
    if (found.more_problems) target.append(node('p', `And ${found.more_problems.toLocaleString()} more.`));
    if (found.unsealed) target.append(node('p', `${count(found.unsealed, 'older record')} cannot be checked, from before AgentGate sealed them.`, 'hint'));
  } catch (e) { target.replaceChildren(); throw e; }
  finally { button.disabled = false; }
}
// Keeps the Agents page in step with the map: the mode, a time limit or another tab can change what an agent may do.
function listAccess() {
  for (const box of $('agent-list').querySelectorAll('.may')) {
    const may = access.agents.find(row => row.id === box.parentElement.dataset.agent)?.access;
    const having = wanted => list(Object.keys(may).filter(resource => may[resource] === wanted).map(inShort));
    const lines = may ? [['Without asking', having('allow')], ['Asks you first', having('ask')]] : [], now = JSON.stringify(lines);
    if (box.dataset.now === now) continue;
    box.dataset.now = now; box.replaceChildren(); for (const line of lines) detail(box, ...line);
  }
}
const list = words => words.length ? words.join(', ').replace(/^./, first => first.toUpperCase()) : 'Nothing';
async function loadAgents() {
  const target = $('agent-list'), submit = $('agent-form').querySelector('[type=submit]'); empty(target, 'Loading your agents…');
  const data = await api('agents'); target.replaceChildren();
  submit.disabled = !data.available;
  if (!data.available) { empty(target, 'This AgentGate has no list of agents, so none can be added here.'); return; }
  if (!data.agents.length) { empty(target, 'No agents yet.'); $('agent-register').open = true; return; }
  const active = data.agents.filter(row => row.status === 'active'), past = node('details', undefined, 'past'), gone = data.agents.length - active.length;
  for (const agent of [...active, ...data.agents.filter(row => row.status !== 'active')]) {
    const on = agent.status === 'active', name = agent.name || agent.id, card = node('article', undefined, 'card agent-card'); card.dataset.agent = agent.id;
    const head = node('div', undefined, 'card-head'); head.append(node('h2', name, 'agent-' + (on ? colorOf(active, agent.id) : 'own')));
    if (!on) head.append(node('span', agent.status === 'revoked' ? 'Removed' : agent.status, 'pill status-' + agent.status));
    card.append(head);
    if (agent.id !== name) detail(card, 'Identity', agent.id);
    if (on) card.append(node('div', undefined, 'may'));
    if (agent.revoked_at) detail(card, 'Removed', formatDate(agent.revoked_at));
    else detail(card, on ? 'Access ends' : 'Access ended', agent.expires_at ? formatDate(agent.expires_at) : 'Never (an older sign-in file)');
    const actions = node('div', undefined, 'actions');
    if (on) {
      const change = node('button', 'Permissions'); change.addEventListener('click', () => { permissionsFor = agent.id; showView('permissions'); }); actions.append(change);
    }
    if (['active', 'expired'].includes(agent.status)) {
      const replace = node('button', 'New sign-in file', on ? 'quiet' : '');
      replace.addEventListener('click', () => {
        reissueAgentId = agent.id; $('reissue-form').reset();
        $('reissue-message').textContent = `${name} keeps its permissions. Its current file stops working at once, and requests it has waiting are cancelled.`;
        $('reissue-dialog').showModal();
      }); actions.append(replace);
    }
    if (on) {
      const button = node('button', 'Remove access', 'quiet danger');
      button.addEventListener('click', () => {
        revokeAgentId = agent.id; revokeAgentName = name;
        $('revoke-message').textContent = `${name} can no longer use AgentGate, and requests it has waiting are cancelled. This cannot be undone: to bring it back, add an agent with another name.`;
        $('revoke-dialog').showModal();
      }); actions.append(button);
    }
    if (actions.childNodes.length) card.append(actions);
    (on ? target : past).append(card);
  }
  if (!active.length) target.append(node('p', 'No agent has access right now.', 'empty'));
  if (gone) { past.prepend(node('summary', `${gone} without access`)); target.append(past); }
  listAccess();
  const go = target.dataset.go; delete target.dataset.go;
  if (go) [...target.querySelectorAll('.card')].find(card => card.dataset.agent === go)?.scrollIntoView({block: 'center'});
}
function formatDate(value) {
  const date = new Date(value || ''); return Number.isNaN(date.getTime()) ? (value || '—') : date.toLocaleString();
}
function showRegistrationResult(agent, credentialPath, heading = 'Agent added') {
  const result = $('registration-result'); result.replaceChildren(); result.hidden = false;
  const title = node('h2', heading);
  const message = node('p', 'Give the agent this file. It is how AgentGate knows who is asking, so keep it private.');
  const pathLabel = node('div', 'Sign-in file', 'detail-label');
  const pathValue = node('div', credentialPath, 'credential-path');
  const commandLabel = node('div', 'Try it in a terminal', 'detail-label');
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
    $('agent-register').open = false; notice(`${data.agent.name} added. What it may do now is listed below.`); await loadAgents();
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
    jobQuestions = status.job_questions || 0; $('jobs-badge').textContent = status.job_questions; $('jobs-badge').hidden = !status.job_questions;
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
document.querySelectorAll('[data-view]').forEach(b => b.addEventListener('click', () => showView(b.dataset.view)));
$('search-form').addEventListener('submit', e => {e.preventDefault(); loadInbox().catch(e => notice(e.message, true));});
$('refresh-button').addEventListener('click', () => loadInbox().catch(e => notice(e.message, true)));
$('more-button').addEventListener('click', () => loadInbox(nextPage).catch(e => notice(e.message, true)));
$('draft-more-button').addEventListener('click', () => loadDrafts(nextDraftPage).catch(e => notice(e.message, true)));
$('draft-refresh').addEventListener('click', () => loadDrafts().catch(e => notice(e.message, true)));
$('activity-refresh').addEventListener('click', () => loadActivity().catch(e => notice(e.message, true)));
$('activity-check').addEventListener('click', () => checkActivity().catch(e => notice(e.message, true)));
$('agents-refresh').addEventListener('click', () => loadAgents().catch(e => notice(e.message, true)));
$('agent-form').addEventListener('submit', registerAgent);
$('confirm-revoke').addEventListener('click', async e => {
  e.preventDefault(); if (!revokeAgentId) return;
  const button = e.currentTarget; button.disabled = true;
  try { await post('agent-revoke', {id: revokeAgentId}); $('revoke-dialog').close(); notice(`${revokeAgentName} no longer has access.`); revokeAgentId = revokeAgentName = null; await loadAgents(); }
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
    showRegistrationResult(data.agent, data.credential_path, `New sign-in file for ${data.agent.name}`); $('registration-result').scrollIntoView({block: 'center'});
    notice('New file made. Restart the agent if it does not pick the file up by itself.'); await loadAgents();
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
  catch(e) { notice(e.message + (e.answered ? '' : ' Check Gmail before saving again; the draft may have been created.'), true);  // an answer says so itself
    $('compose-dialog').close(); }
});
if (!token) { notice('This window is locked. Open the AgentGate app on this Mac and press ⌘O. If you started AgentGate in a terminal, open the link it printed there.', true); showLocked(); }
else {
  showView('approvals'); pollStatus();
  // Asks the services once whether the saved sign-ins still work. The map leads only to those that do.
  api('connections').then(loadAccess).catch(() => {});
  document.addEventListener('visibilitychange', () => { updateMap(); loadAccess(); });
  notifications.label(); new Worker('/app/timer.js').onmessage = pollStatus;
}
function showLocked() { empty($('approval-card'), 'Locked.'); document.querySelectorAll('.nav-item').forEach(item => item.disabled = true); }
