// What one agent may do with one service. Nothing changes until the review is confirmed.
import {node} from './message.js';
import {CHOICES, SERVICES, actionOf, alwaysAsks, serviceLabel} from './words.js';

// One choice out of a few, all of them visible.
function choice(name, legend, options, onChange) {
  const group = node('fieldset', undefined, 'choice'), row = node('div', undefined, 'options');
  group.append(node('legend', legend), row);
  for (const [value, label] of options) {
    const option = node('label'), input = node('input');
    input.type = 'radio'; input.name = name; input.value = value; input.required = true;
    input.addEventListener('change', () => onChange?.(value));
    option.append(input, node('span', label)); row.append(option);
  }
  return group;
}

export async function renderPermissions(container, api, {agent = null, notice, saved}) {
  container.replaceChildren();
  const heading = node('div', undefined, 'section-heading'), reload = node('button', 'Reload'); reload.type = 'button';
  heading.append(node('h2', 'Permissions'), reload);
  const form = node('form'), who = node('label', 'Agent'), select = node('select'); select.name = 'agent'; select.required = true; who.append(select);
  let service = 'gmail', accounts = [], revision = null, windows = [], generation = 0, proposal = null;
  const services = choice('service', 'Service', Object.entries(SERVICES).map(([id, {label}]) => [id, label]), value => { service = value; listAccounts(); load().catch(failed); });
  services.querySelector('input').checked = true;
  // Only when the owner added one: with a single account there is nothing to choose.
  const which = node('label', 'Account'), account = node('select'); account.name = 'account'; which.append(account);
  const actions = node('div', undefined, 'choices'), timed = node('div'); timed.hidden = true;
  const timedList = node('pre', undefined, 'command-example'), agree = node('label'), agreed = node('input'); agreed.type = 'checkbox';
  agree.append(agreed, 'Replace these with rules that apply at all times'); timed.append(timedList, agree);
  const help = node('p', undefined, 'hint'), review = node('button', 'Review changes', 'primary'); review.type = 'submit'; review.disabled = true;
  form.append(who, services, which, timed, actions, help, review);

  const dialog = node('dialog'), summary = node('div'), buttons = node('div', undefined, 'dialog-actions');
  const cancel = node('button', 'Cancel'), confirm = node('button', 'Save permissions', 'primary'); cancel.type = confirm.type = 'button';
  buttons.append(cancel, confirm); dialog.append(node('h2', 'Save these permissions?'), summary, buttons);
  container.append(heading, form, dialog);

  const failed = error => notice(error.message, true);
  const agentName = () => select.selectedOptions[0]?.textContent;
  function listAccounts() {
    const before = account.value, names = accounts.filter(row => row.service === service).map(row => row.name);
    account.replaceChildren(...['', ...names].map(name => { const option = node('option', name || 'Main account'); option.value = name; return option; }));
    account.value = names.includes(before) ? before : ''; which.hidden = !names.length;
  }
  async function load() {
    const mine = ++generation, id = select.value; revision = null; review.disabled = true;
    const data = await api('permissions?' + new URLSearchParams({agent_id: id, service, account: account.value}));
    if (mine !== generation) return;
    windows = data.time_windows || []; timed.hidden = !windows.length; agreed.checked = false; agreed.required = !!windows.length;
    timedList.textContent = 'These rules only apply at certain times:\n' + windows.map(row => `${actionOf(row.resource)}: ${row.start}–${row.end} (${row.policy})`).join('\n');
    actions.replaceChildren(...Object.keys(data.permissions).map(resource => {
      const group = choice(resource, actionOf(resource), Object.entries(CHOICES).filter(([value]) => value !== 'allow' || !alwaysAsks(resource)));
      // With rules for certain times there is no single current setting, so each one must be chosen.
      const now = windows.length ? null : group.querySelector(`input[value=${data.permissions[resource]}]`);
      if (now) now.checked = true;
      return group;
    }));
    help.textContent = (service === 'gmail' ? 'Sending always asks you, and also needs drafts: “Never” there stops sends too. '
      : service === 'github' ? 'Posting on GitHub always asks you. ' : 'Adding, changing or cancelling an event, or answering an invitation, always asks you. ')
      + '“Allow” works without asking, unless you have agents ask you every time. What you save here comes before earlier rules, even one that says never.';
    revision = data.revision; review.disabled = data.agent.status !== 'active';
  }
  async function loadAgents() {
    review.disabled = true; revision = null;
    const [listed, access] = await Promise.all([api('agents'), api('access')]); accounts = access.accounts; listAccounts();
    const active = (listed.agents || []).filter(row => row.status === 'active'), before = select.value || agent;
    form.hidden = !active.length; container.querySelector('.empty')?.remove();
    if (!active.length) { form.before(node('p', 'No active agents. Add one under Agents first.', 'empty')); return; }
    select.replaceChildren(...active.map(row => { const option = node('option', row.name || row.id); option.value = row.id; return option; }));
    if (active.some(row => row.id === before)) select.value = before;
    await load();
  }
  select.addEventListener('change', () => load().catch(failed));
  account.addEventListener('change', () => load().catch(failed));
  reload.addEventListener('click', () => loadAgents().catch(failed));
  form.addEventListener('submit', event => {
    event.preventDefault(); if (!revision) return;
    const permissions = Object.fromEntries([...actions.querySelectorAll('input:checked')].map(input => [input.name, input.value])), name = serviceLabel(service, account.value);
    proposal = {agent_id: select.value, service, account: account.value, permissions, revision, acknowledge_time_windows: agreed.checked};
    const list = node('dl', undefined, 'review');
    for (const [resource, value] of Object.entries(permissions)) list.append(node('dt', actionOf(resource)), node('dd', value === 'ask' && alwaysAsks(resource) ? 'Ask me every time' : CHOICES[value], 'is-' + value));
    summary.replaceChildren(node('p', `${agentName()} and ${name}, at all times:`), list,
      node('p', `These come before every earlier rule for ${agentName()} and ${name}, even one that says never.${windows.length ? ' Rules that only apply at certain times are replaced.' : ''}`),
      node('p', 'Requests from agents that are waiting now are cancelled. They can ask again.', 'hint'));
    dialog.showModal();
  });
  cancel.addEventListener('click', () => dialog.close());
  dialog.addEventListener('close', () => { proposal = null; });
  confirm.addEventListener('click', async () => {
    if (!proposal) return;
    confirm.disabled = true;
    try {
      await api('permissions', {method: 'POST', body: JSON.stringify(proposal)});
      dialog.close(); notice('Permissions saved. Agent requests that were waiting are cancelled.'); await saved(); await load();
    } catch (error) { dialog.close(); revision = null; review.disabled = true; notice(error.message + ' Reload before reviewing again.', true); }
    finally { confirm.disabled = false; }
  });
  await loadAgents();
  if (agent) { const title = heading.querySelector('h2'); title.tabIndex = -1; title.focus(); }  // the button that led here is gone
}
