import {SERVICES, alwaysAsks, inFull, parse, serviceLabel} from './words.js';

const WORDS = {allow: 'Without asking, unless agents ask you every time', ask: 'Ask me each time'};
const OPTIONS = {allow: 'Without asking', ask: WORDS.ask};  // short enough for a phone; the line below has the rest
const STATUS = {active: 'Active', expired: 'Ended', revoked: 'Ended early', inactive: 'Agent has no access'};
export async function renderGrants(container, api) {
  const make = (tag, text, className) => {
    const element = document.createElement(tag);
    if (text !== undefined) element.textContent = text;
    if (className) element.className = className;
    return element;
  };
  const field = (labelText, control) => {
    const label = make('label', labelText);
    label.append(control);
    return label;
  };
  const post = (action, value) => api(action, {
    method: 'POST',
    body: JSON.stringify(value),
  });

  container.replaceChildren();
  const heading = make('div', undefined, 'section-heading');
  heading.append(make('h2', 'Temporary access'), make('button', 'Refresh'));
  const refresh = heading.querySelector('button');
  refresh.type = 'button';
  const intro = make('p', 'Give an agent something for a while, even if its permissions say no. When the time is up, its saved permissions apply again.', 'hint');
  const notice = make('p');
  notice.setAttribute('role', 'status');
  const formCard = make('article', undefined, 'card');
  formCard.append(make('h2', 'Give access for a while'));
  const form = document.createElement('form');
  const agent = document.createElement('select'); agent.required = true; agent.name = 'agent_id';
  const resource = document.createElement('select'); resource.required = true; resource.name = 'resource';
  // Each account the owner added follows the main one of its service.
  const resourceChoices = () => {
    const chosen = resource.value; resource.replaceChildren();
    for (const [service, {actions}] of Object.entries(SERVICES)) {
      for (const name of ['', ...accounts.filter(row => row.service === service).map(row => row.name)]) {
        const group = make('optgroup'); group.label = serviceLabel(service, name); resource.append(group);
        for (const [value, text] of Object.entries(actions)) { const option = make('option', name ? `${text} (${name})` : text); option.value = name ? value.replace(':', `.${name}:`) : value; group.append(option); }
      }
    }
    if ([...resource.options].some(option => option.value === chosen)) resource.value = chosen;
  };
  const permission = document.createElement('select'); permission.required = true; permission.name = 'permission';
  const minutes = document.createElement('input'); minutes.type = 'number'; minutes.min = '1'; minutes.max = '1440'; minutes.step = '1'; minutes.value = '60'; minutes.required = true; minutes.name = 'minutes';
  const reason = document.createElement('input'); reason.type = 'text'; reason.maxLength = 500; reason.name = 'reason'; reason.placeholder = 'Optional';
  const limit = make('p', '“Without asking” still asks while you have agents ask you every time.', 'hint');
  const permissionChoices = () => {
    const before = permission.value; permission.replaceChildren();
    for (const [value, label] of alwaysAsks(resource.value) ? [['ask', OPTIONS.ask]] : Object.entries(OPTIONS)) {
      const option = make('option', label); option.value = value; permission.append(option);
    }
    if ([...permission.options].some(option => option.value === before)) permission.value = before;
    limit.hidden = alwaysAsks(resource.value);
  };
  resource.addEventListener('change', permissionChoices);
  form.append(
    field('Agent', agent), field('What', resource), field('How', permission), limit,
    field('For how many minutes', minutes), field('Why', reason),
  );
  const submit = make('button', 'Review', 'primary'); submit.type = 'submit'; form.append(submit);
  formCard.append(form);
  const historyCard = make('article', undefined, 'card');
  historyCard.append(make('h2', 'Given so far'));
  const history = make('div');
  historyCard.append(history);
  const dialog = document.createElement('dialog');
  const dialogTitle = make('h2');
  const dialogReview = make('pre', undefined, 'review-text');
  const actions = make('div', undefined, 'dialog-actions');
  const cancel = make('button', 'Cancel'); cancel.type = 'button';
  const confirm = make('button', 'Confirm', 'primary'); confirm.type = 'button';
  actions.append(cancel, confirm); dialog.append(dialogTitle, dialogReview, actions);
  container.append(heading, intro, notice, formCard, historyCard, dialog);

  let agents = [], accounts = [];
  let pendingAction = null;
  const showNotice = (message, error = false) => { notice.textContent = message; notice.className = error ? 'error' : 'hint'; };
  const openReview = (title, body, label, action) => {
    pendingAction = action;
    dialogTitle.textContent = title;
    dialogReview.textContent = body;
    confirm.textContent = label;
    confirm.className = label.startsWith('End') ? 'danger' : 'primary';
    dialog.showModal();
  };
  cancel.addEventListener('click', () => { pendingAction = null; dialog.close(); });
  confirm.addEventListener('click', async () => {
    if (!pendingAction) return;
    const action = pendingAction; pendingAction = null; confirm.disabled = true;
    try {
      await action(); dialog.close(); await load();
    } catch (error) { dialog.close(); showNotice(error.message || 'That did not work, so nothing changed.', true); }
    finally { confirm.disabled = false; }
  });

  const load = async () => {
    showNotice('');
    const [agentData, grantData, access] = await Promise.all([api('agents'), api('grants'), api('access')]);
    accounts = access.accounts; resourceChoices(); permissionChoices();
    agents = agentData.agents || [];
    const selected = agent.value;
    agent.replaceChildren();
    for (const item of agents.filter(row => row.status === 'active')) {
      const option = make('option', item.name || item.id); option.value = item.id; agent.append(option);
    }
    if (selected && [...agent.options].some(option => option.value === selected)) agent.value = selected;
    formCard.hidden = !grantData.available;
    if (!grantData.available) showNotice('This AgentGate cannot give temporary access.', true);
    const rows = grantData.grants || [];
    history.replaceChildren();
    if (!rows.length) history.append(make('p', 'Nothing yet.', 'empty'));
    for (const grant of [...rows].reverse()) {
      const card = make('article', undefined, 'activity-row');
      const description = make('div');
      const agentInfo = agents.find(item => item.id === grant.agent_id);
      description.append(make('strong', `${agentInfo?.name || grant.agent_id} · ${inFull(grant.resource)}`));
      description.append(make('small', WORDS[grant.permission] + (grant.reason ? ` · ${grant.reason}` : '')));
      description.append(make('small', `${format(grant.created_at)} to ${format(grant.expires_at)}`));
      card.append(description, make('b', STATUS[grant.status] || grant.status));
      if (grant.status === 'active') {
        const revoke = make('button', 'End now', 'quiet danger'); revoke.type = 'button';
        revoke.addEventListener('click', () => openReview(
          'End this access now?',
          `${agentInfo?.name || grant.agent_id}\n${inFull(grant.resource)}\n${WORDS[grant.permission]}\nUntil ${format(grant.expires_at)}` + (grant.reason ? `\n${grant.reason}` : ''),
          'End access',
          async () => { await post('grant-revoke', {grant_id: grant.id}); showNotice('Access ended.'); },
        ));
        card.append(revoke);
      }
      history.append(card);
    }
  };
  const format = value => {
    const date = new Date(value || '');
    return Number.isNaN(date.getTime()) ? (value || '—') : date.toLocaleString();
  };
  form.addEventListener('submit', event => {
    event.preventDefault();
    const ttl = Number(minutes.value);
    if (!Number.isInteger(ttl) || ttl < 1 || ttl > 1440) { showNotice('Choose a whole number of minutes, from 1 to 1440 (one day).', true); return; }
    const values = {agent_id: agent.value, resource: resource.value, permission: permission.value, minutes: ttl, reason: reason.value};
    const {service, account} = parse(values.resource);  // the account reviewed now, not a later one with its name
    if (account) values.account_id = accounts.find(row => row.service === service && row.name === account)?.id;
    const agentInfo = agents.find(item => item.id === values.agent_id);
    if (!agentInfo || agentInfo.status !== 'active') { showNotice('Choose an agent that has access.', true); return; }
    const expiry = new Date(Date.now() + ttl * 60000).toLocaleString();
    openReview('Give this access?',
      `${agentInfo.name || agentInfo.id}\n${inFull(values.resource)}\n${WORDS[values.permission]}\nFor ${ttl} ${ttl === 1 ? 'minute' : 'minutes'}, until about ${expiry}` + (values.reason ? `\n${values.reason}` : ''),
      'Give access',
      async () => { await post('grant-create', values); showNotice('Access given.'); form.reset(); minutes.value = '60'; permissionChoices(); },
    );
  });
  refresh.addEventListener('click', () => load().catch(error => showNotice(error.message, true)));
  await load();
  return {reload: load};
}
