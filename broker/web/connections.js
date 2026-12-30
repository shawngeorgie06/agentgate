'use strict';

import {logo} from './map.js';
import {SERVICES, parse, serviceLabel} from './words.js';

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
const STATUS = {connected: 'Connected', disconnected: 'Not connected', needs_reconnect: 'Needs you to sign in', unavailable: 'Could not be checked'};
const GOOGLE = new Set(['gmail', 'calendar']);

export async function renderConnections(container, api) {
  mounted.get(container)?.();
  let stopPolling = false;
  container.replaceChildren();
  const heading = element('div', undefined, 'section-heading');
  const hint = element('p', 'Agents use these accounts through AgentGate and never see the sign-in. Changing one cancels agent requests that are waiting.', 'hint');
  const message = element('p', '', 'connection-message');
  message.setAttribute('role', 'status');
  const list = element('div');
  container.append(heading, hint, message, list, addForm());

  const post = (action, data = {}) => api(action, {
    method: 'POST', body: JSON.stringify(data),
  });

  function setMessage(text, failed = false) {
    message.textContent = text;
    message.classList.toggle('error', failed);
  }

  // The main account has no name, so requests about it leave it out. The id is of the account on the card, not a later one with its name.
  const ids = {};
  const about = (service, account, data = {}) => account ? {...data, account, account_id: ids[`${service}.${account}`]} : data;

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

  function googleForm(service, account, name, connected) {
    const hint = service === 'calendar' ? [element('p', 'Calendar has its own Google sign-in, separate from Gmail.', 'hint')] : [];
    return connectForm(connected, hint, `Connect ${name}`, async replace => {
      setMessage('Opening Google sign-in…');
      const which = about(service, account, {service});  // stays the same until the result, even if Refresh finds a new account with this name
      await post(`${service}-reconnect`, {...which, replace});
      setMessage('Finish signing in with Google. This page shows the result.');
      pollReconnect(service, account, which);
    });
  }

  function githubForm(account, name, connected) {
    const hint = element('p', 'Make a fine-grained token with these repository permissions: Contents, Pull requests and Actions: read. Issues: read and write.', 'hint');
    const docs = element('a', 'How to make one'); docs.target = '_blank'; docs.rel = 'noopener noreferrer';
    docs.href = 'https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/managing-your-personal-access-tokens#creating-a-fine-grained-personal-access-token';
    const label = element('label', 'GitHub token'), input = element('input');
    input.type = 'password'; input.name = 'token'; input.autocomplete = 'new-password'; input.required = true; input.maxLength = 4096; label.append(input);
    return connectForm(connected, [hint, docs, label], `Connect ${name}`, async replace => {
      const token = input.value; input.value = '';
      setMessage('Checking the GitHub token…');
      await post('github-connect', about('github', account, {token, replace}));
      setMessage(`${name} connected.`); await refresh();
    });
  }

  function renderService(service) {
    const id = service.service, added = service.name || '', name = serviceLabel(id, added), connected = service.status !== 'disconnected';
    const account = service.account?.email || service.account?.login || '';
    const card = element('article', undefined, 'card connection-card'); card.dataset.account = id + (added ? '.' + added : '');
    const header = element('div', undefined, 'card-head'), title = element('h3');
    if (SERVICES[id]) title.append(logo(id)); title.append(name);
    header.append(title, element('span', service.reconnecting ? 'Signing in' : STATUS[service.status] || service.status.replaceAll('_', ' '),
      'pill' + (service.status === 'connected' ? ' status-active' : service.status === 'needs_reconnect' ? ' status-expired' : '')));
    card.append(header);
    if (service.error) card.append(element('p', `${service.error}${account ? ` The saved account is ${account}.` : ''}`));
    else if (account) card.append(element('p', `Connected as ${account}`));
    if (connected) {
      const mayUse = agent => {
        // A temporary grant goes before the saved permission.
        const now = Object.fromEntries([...Object.entries(agent.permissions), ...(agent.temporary_grants || []).map(grant => [grant.resource, grant.permission])]
          .map(([resource, permission]) => [parse(resource).base, permission]));
        // Sending opens the draft first, so it is refused without access to drafts.
        return Object.entries(now).some(([resource, permission]) => permission !== 'deny' && !(resource === 'gmail:send' && now['gmail:draft'] === 'deny'));
      };
      const users = (service.agents || []).filter(mayUse).map(agent => agent.name);
      card.append(element('p', !users.length ? 'No agent may use it.'
        : `${service.status === 'connected' ? 'Agents that may use it or ask to' : 'Once it works again, these agents may use it or ask to'}: ${users.join(', ')}.`, 'hint'));
    }
    card.append(GOOGLE.has(id) ? googleForm(id, added, name, connected) : githubForm(added, name, connected));
    if (added) card.append(button(`Remove ${name}`, 'quiet danger', event => take(event, 'account-remove', id, added)));
    else if (connected) card.append(button(`Disconnect ${name}`, 'quiet danger', event => take(event, 'connection-disconnect', id)));
    return card;
  }

  // Disconnect the main account, or remove one the owner added together with what agents may do with it.
  async function take(event, action, service, account = '') {
    const label = serviceLabel(service, account);
    if (!window.confirm((account ? `Remove ${label}? AgentGate deletes its saved sign-in and everything you set for it under Permissions and Temporary access. `
      : `Disconnect ${label}? AgentGate deletes its saved sign-in, and no agent can use ${label} until you connect it again. `) + `${service === 'github' ? 'The token itself keeps working until you delete it in your GitHub settings.' : 'To also end the permission at Google, remove AgentGate in your Google account settings.'}`)) return;
    const control = event.currentTarget;
    control.disabled = true;
    setMessage(`${account ? 'Removing' : 'Disconnecting'} ${label}…`);
    try {
      await post(action, about(service, account, {service}));
      setMessage(`${label} ${account ? 'removed' : 'disconnected'}.`);
      await refresh();
      const title = heading.querySelector('h2'); title.tabIndex = -1; title.focus({preventScroll: true});  // the button is gone
    } catch (error) {
      setMessage(error.message, true);
      control.disabled = false;
    }
  }

  async function pollReconnect(service, account, which) {
    if (stopPolling) return;
    const label = serviceLabel(service, account);
    try {
      const job = await api('reconnect-status?' + new URLSearchParams(which));
      if (job.active) {
        setTimeout(() => pollReconnect(service, account, which), 700);
      } else {
        setMessage(job.state === 'completed' ? `${label} connected.` : (job.error || `${label} reconnect finished.`));
        await refresh();
      }
    } catch (error) {
      setMessage(error.message, true);
    }
  }

  // Adding gives an account a name and a card of its own. Signing in happens on that card, like for the main one.
  function addForm() {
    const more = element('details', undefined, 'connection-add'), form = element('form', undefined, 'connection-form');
    const which = element('label', 'Service'), service = element('select'), called = element('label', 'Name'), name = element('input');
    service.name = 'service'; service.append(...Object.entries(SERVICES).map(([id, {label}]) => { const option = element('option', label); option.value = id; return option; }));
    name.name = 'name'; name.required = true; name.maxLength = 30; name.autocomplete = 'off'; name.spellcheck = false; name.autocapitalize = 'none'; name.placeholder = 'work';
    which.append(service); called.append(name);
    const send = element('button', 'Add account', 'primary'); send.type = 'submit';
    form.append(element('p', 'Agents see the name and use it to choose this account. What they may do with your main account does not count for it: until you set its permissions, they ask you each time, unless a rule of yours covers everything.', 'hint'),
      which, called, element('p', 'Lowercase letters, numbers and hyphens.', 'hint'), send);
    form.addEventListener('submit', async event => {
      event.preventDefault(); send.disabled = true;
      const chosen = {service: service.value, name: name.value.trim().toLowerCase()}, label = serviceLabel(chosen.service, chosen.name);
      try {
        await post('account-add', chosen); setMessage(`${label} added. Sign in to it below.`); form.reset(); more.open = false; await refresh();
        const title = list.querySelector(`[data-account="${CSS.escape(`${chosen.service}.${chosen.name}`)}"] h3`);
        if (title) { title.tabIndex = -1; title.focus(); title.scrollIntoView({block: 'center'}); }
      } catch (error) { setMessage(error.message, true); }
      finally { send.disabled = false; }
    });
    more.append(element('summary', 'Add another account'), form); return more;
  }

  async function refresh() {
    const result = await api('connections');
    for (const row of result.services) if (row.name) ids[`${row.service}.${row.name}`] = row.id;
    list.replaceChildren(...result.services.map(renderService));
    return result;
  }

  heading.append(element('h2', 'Connections'), button('Refresh', '', () => refresh().catch(e => setMessage(e.message, true))));
  await refresh();
  const destroy = () => { stopPolling = true; };
  mounted.set(container, destroy);
  return {refresh, destroy};
}
