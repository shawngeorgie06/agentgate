'use strict';

import {logo} from './map.js';

function element(tag, text, className) {
  const item = document.createElement(tag);
  if (text !== undefined) item.textContent = text;
  if (className) item.className = className;
  return item;
}

function button(text, className, handler) {
  const item = element('button', text, className);
  item.type = 'button';
  item.addEventListener('click', handler);
  return item;
}

const mounted = new WeakMap();
const LABELS = {gmail: 'Gmail', github: 'GitHub', calendar: 'Google Calendar'};
const STATUS = {connected: 'Connected', disconnected: 'Not connected', needs_reconnect: 'Needs you to sign in', unavailable: 'Could not be checked'};
const GOOGLE = new Set(['gmail', 'calendar']);

export async function renderConnections(container, api) {
  mounted.get(container)?.();
  let stopPolling = false;
  container.replaceChildren();
  const heading = element('div', undefined, 'section-heading');
  const hint = element('p', 'Every agent uses these accounts through AgentGate and never sees the sign-in. Changing one cancels agent requests that are waiting.', 'hint');
  const message = element('p', '', 'connection-message');
  message.setAttribute('role', 'status');
  const list = element('div');
  container.append(heading, hint, message, list);

  const post = (action, data = {}) => api(action, {
    method: 'POST', body: JSON.stringify(data),
  });

  function setMessage(text, failed = false) {
    message.textContent = text;
    message.classList.toggle('error', failed);
  }

  // The account is shared, so replacing one that works needs a tick first. There is nothing to replace without one.
  function connectForm(connected, fields, submitText, submit) {
    const form = element('form', undefined, 'connection-form'), send = element('button', submitText, 'primary'); send.type = 'submit';
    let agreed = null;
    form.append(...fields);
    if (connected) {
      const label = element('label'); agreed = element('input'); agreed.type = 'checkbox'; send.disabled = true;
      agreed.addEventListener('change', () => { send.disabled = !agreed.checked; });
      label.append(agreed, 'Use the account I choose now for every agent'); form.append(label);
    }
    form.append(send);
    form.addEventListener('submit', async event => {
      event.preventDefault(); send.disabled = true;
      try { await submit(Boolean(agreed?.checked)); }
      catch (error) { setMessage(error.message, true); }
      finally { send.disabled = Boolean(agreed && !agreed.checked); }
    });
    if (!connected) return form;
    const more = element('details'); more.append(element('summary', 'Sign in again or change the account'), form); return more;
  }

  function googleForm(service, name, connected) {
    const hint = service === 'calendar' ? [element('p', 'Calendar has its own Google sign-in, separate from Gmail.', 'hint')] : [];
    return connectForm(connected, hint, `Connect ${name}`, async replace => {
      setMessage('Opening Google sign-in…');
      await post(`${service}-reconnect`, {replace});
      setMessage('Finish signing in with Google. This page shows the result.');
      pollReconnect(service);
    });
  }

  function githubForm(connected) {
    const hint = element('p', 'Make a fine-grained token with these repository permissions: Contents, Pull requests and Actions: read. Issues: read and write.', 'hint');
    const docs = element('a', 'How to make one'); docs.target = '_blank'; docs.rel = 'noopener noreferrer';
    docs.href = 'https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/managing-your-personal-access-tokens#creating-a-fine-grained-personal-access-token';
    const label = element('label', 'GitHub token'), input = element('input');
    input.type = 'password'; input.name = 'token'; input.autocomplete = 'new-password'; input.required = true; input.maxLength = 4096; label.append(input);
    return connectForm(connected, [hint, docs, label], 'Connect GitHub', async replace => {
      const token = input.value; input.value = '';
      setMessage('Checking the GitHub token…');
      await post('github-connect', {token, replace});
      setMessage('GitHub connected.'); await refresh();
    });
  }

  function renderService(service) {
    const id = service.service, name = LABELS[id] || id, connected = service.status !== 'disconnected';
    const account = service.account?.email || service.account?.login || '';
    const card = element('article', undefined, 'card connection-card'), header = element('div', undefined, 'card-head'), title = element('h3');
    if (LABELS[id]) title.append(logo(id)); title.append(name);
    header.append(title, element('span', service.reconnecting ? 'Signing in' : STATUS[service.status] || service.status.replaceAll('_', ' '),
      'pill' + (service.status === 'connected' ? ' status-active' : service.status === 'needs_reconnect' ? ' status-expired' : '')));
    card.append(header);
    if (service.error) card.append(element('p', `${service.error}${account ? ` The saved account is ${account}.` : ''}`));
    else if (account) card.append(element('p', `Connected as ${account}`));
    if (connected) {
      const mayUse = agent => {
        // A temporary grant goes before the saved permission.
        const now = {...agent.permissions, ...Object.fromEntries((agent.temporary_grants || []).map(grant => [grant.resource, grant.permission]))};
        // Sending opens the draft first, so it is refused without access to drafts.
        return Object.entries(now).some(([resource, permission]) => permission !== 'deny' && !(resource === 'gmail:send' && now['gmail:draft'] === 'deny'));
      };
      const users = (service.agents || []).filter(mayUse).map(agent => agent.name);
      card.append(element('p', !users.length ? 'No agent may use it.'
        : `${service.status === 'connected' ? 'Agents that may use it or ask to' : 'Once it works again, these agents may use it or ask to'}: ${users.join(', ')}.`, 'hint'));
    }
    card.append(GOOGLE.has(id) ? googleForm(id, name, connected) : githubForm(connected));
    if (connected) card.append(button(`Disconnect ${name}`, 'quiet danger', event => disconnect(id, event)));
    return card;
  }

  async function disconnect(service, event) {
    const label = LABELS[service] || service;
    if (!window.confirm(`Disconnect ${label}? AgentGate deletes its saved sign-in, and no agent can use ${label} until you connect it again. ${service === 'github' ? 'The token itself keeps working until you delete it in your GitHub settings.' : 'To also end the permission at Google, remove AgentGate in your Google account settings.'}`)) return;
    const control = event.currentTarget;
    control.disabled = true;
    setMessage(`Disconnecting ${label}…`);
    try {
      await post('connection-disconnect', {service});
      setMessage(`${label} disconnected.`);
      await refresh();
    } catch (error) {
      setMessage(error.message, true);
      control.disabled = false;
    }
  }

  async function pollReconnect(service) {
    if (stopPolling) return;
    const label = LABELS[service] || service;
    try {
      const job = await api('reconnect-status?' + new URLSearchParams({service}));
      if (job.active) {
        setTimeout(() => pollReconnect(service), 700);
      } else {
        setMessage(job.state === 'completed' ? `${label} connected.` : (job.error || `${label} reconnect finished.`));
        await refresh();
      }
    } catch (error) {
      setMessage(error.message, true);
    }
  }

  async function refresh() {
    const result = await api('connections');
    list.replaceChildren(...result.services.map(renderService));
    return result;
  }

  heading.append(element('h2', 'Connections'), button('Refresh', '', () => refresh().catch(e => setMessage(e.message, true))));
  await refresh();
  const destroy = () => { stopPolling = true; };
  mounted.set(container, destroy);
  return {refresh, destroy};
}
