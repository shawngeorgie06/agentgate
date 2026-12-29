const PRESETS = {
  '': {},
  anthropic: {base_url: 'https://api.anthropic.com/v1', header: 'x-api-key', prefix: '', headers: 'anthropic-version: 2023-06-01'},
  openai: {base_url: 'https://api.openai.com/v1', header: 'Authorization', prefix: 'Bearer ', headers: ''},
};

function make(tag, text, className) {
  const element = document.createElement(tag);
  if (text !== undefined) element.textContent = text;
  if (className) element.className = className;
  return element;
}

function field(labelText, control, name) {
  const label = make('label', labelText); control.name = name; label.append(control); return label;
}

function checkbox(labelText, name) {
  const label = make('label'), input = make('input'); input.type = 'checkbox'; input.name = name;
  label.append(input, document.createTextNode(' ' + labelText)); return label;
}

function parseHeaders(text) {
  const headers = {};
  for (const line of text.split('\n').map(item => item.trim()).filter(Boolean)) {
    const at = line.indexOf(':');
    if (at < 1) throw new Error('Write each extra header as "Name: value".');
    headers[line.slice(0, at).trim()] = line.slice(at + 1).trim();
  }
  return headers;
}

export async function renderApiKeys(container, api) {
  const post = (action, value) => api(action, {method: 'POST', body: JSON.stringify(value)});
  const message = make('p', '', 'connection-message'); message.setAttribute('role', 'status');
  const show = (text, failed = false) => { message.textContent = text; message.classList.toggle('error', failed); };
  const list = make('div');
  let withheld = false;
  const withhold = checkbox('Never give keys to agents', 'withhold'), withholdInput = withhold.querySelector('input');
  withholdInput.addEventListener('change', async () => {
    const wanted = withholdInput.checked;
    if (!wanted && !window.confirm('Let approved agents receive unlinked keys again? AgentGate cannot take back a key once an agent has it.')) { withholdInput.checked = true; return; }
    withholdInput.disabled = true;
    try { await post('api-keys-withhold', {withhold: wanted}); show(wanted ? 'Agents can no longer receive any key.' : 'Approved agents can receive unlinked keys.'); }
    catch (error) { show(error.message, true); }
    finally { await refresh().catch(error => show(error.message, true)); withholdInput.disabled = false; }
  });
  container.replaceChildren(
    make('h2', 'API keys'),
    make('p', 'Link a stored key to its API. AgentGate then makes the calls, and agents never receive the key. Your policies still decide which agents may use it.', 'hint'),
    withhold, make('p', 'Agents can then use linked keys only. Keys they already received are not affected.', 'hint'), message, list);

  function form(key) {
    const link = key.link, element = make('form', undefined, 'connection-form');
    const preset = make('select');
    for (const [value, text] of [['', 'Choose a starting point (optional)'], ['anthropic', 'Anthropic'], ['openai', 'OpenAI']]) {
      const option = make('option', text); option.value = value; preset.append(option);
    }
    const address = make('input'); address.required = true; address.placeholder = 'https://api.example.com/v1';
    const header = make('input'); header.required = true;
    const prefix = make('input');
    const headers = make('textarea'); headers.rows = 2; headers.placeholder = 'Name: value';
    const writes = checkbox('Allow requests that can change data (POST, PUT, PATCH, DELETE)', 'allow_writes');
    const ask = checkbox('Ask me before each of those requests', 'ask_writes');
    const [writesInput, askInput] = [writes, ask].map(label => label.querySelector('input'));
    const syncAsk = () => { askInput.disabled = !writesInput.checked; };
    writesInput.addEventListener('change', syncAsk);
    address.value = link?.base_url || ''; header.value = link?.header || 'Authorization'; prefix.value = link ? link.prefix : 'Bearer ';
    headers.value = Object.entries(link?.headers || {}).map(([name, value]) => `${name}: ${value}`).join('\n');
    writesInput.checked = Boolean(link?.allow_writes); askInput.checked = link ? link.ask_writes : true; syncAsk();
    preset.addEventListener('change', () => {
      const chosen = PRESETS[preset.value]; if (!chosen.base_url) return;
      address.value = chosen.base_url; header.value = chosen.header; prefix.value = chosen.prefix; headers.value = chosen.headers;
    });
    const save = make('button', link ? 'Save changes' : 'Link to API', 'primary'); save.type = 'submit';
    element.append(field('Service', preset, 'preset'), field('API address', address, 'base_url'),
      field('Header that carries the key', header, 'header'), field('Text before the key', prefix, 'prefix'),
      field('Extra headers sent with every request (not secret)', headers, 'headers'), writes, ask,
      make('p', 'Model APIs use POST for ordinary requests, so agents need the first box. Clear the second only for a key whose requests you are happy to leave to your policies.', 'hint'), save);
    element.addEventListener('submit', async event => {
      event.preventDefault(); save.disabled = true;
      try {
        await post('api-key-link', {name: key.name, base_url: address.value.trim(), header: header.value.trim(), prefix: prefix.value,
          headers: parseHeaders(headers.value), allow_writes: writesInput.checked, ask_writes: askInput.checked});
        await refresh(); show(`${key.name} is linked. Agents can use it but no longer receive it.`);
      } catch (error) { show(error.message, true); save.disabled = false; }
    });
    return element;
  }

  function card(key) {
    const item = make('article', undefined, 'card connection-card');
    const head = make('div', undefined, 'card-head');
    head.append(make('h3', key.name), make('span', key.link || withheld ? 'Kept inside AgentGate' : 'Given to agents', 'pill')); item.append(head);
    if (!key.stored) item.append(make('p', 'This key is no longer stored. Its link is kept so the key is not released if you store it again.'));
    else if (key.key_changed) item.append(make('p', `A different key was stored after this link was made, so agents cannot use it yet. If it belongs to ${key.link.base_url}, open Edit link and save.`));
    else item.append(make('p', key.link ? `Requests go to ${key.link.base_url}. ` + (key.link.allow_writes ? (key.link.ask_writes ? 'Changes need your approval.' : 'Changes follow your policies without asking here.') : 'Read only.')
      : (withheld ? 'Agents cannot use this key until you link it to its API.' : 'Agents your policies approve receive the key itself, and AgentGate cannot take it back.')));
    if (key.stored) {
      const details = make('details'); details.append(make('summary', key.link ? 'Edit link' : 'Link to an API'), form(key)); item.append(details);
    }
    if (key.link) {
      const remove = make('button', 'Remove link', 'danger'); remove.type = 'button';
      remove.addEventListener('click', async () => {
        if (!window.confirm(`Remove the link for ${key.name}? ` + (withheld ? 'Agents will not be able to use this key.' : 'Agents your policies approve will receive the key itself again.'))) return;
        remove.disabled = true;
        try { await post('api-key-unlink', {name: key.name}); await refresh(); show(`${key.name} is no longer linked.`); }
        catch (error) { show(error.message, true); remove.disabled = false; }
      }); item.append(remove);
    }
    return item;
  }

  async function refresh() {
    const data = await api('api-keys');
    withheld = withholdInput.checked = data.withhold_all;
    list.replaceChildren(...data.keys.map(card));
    if (!data.keys.length) list.append(make('p', 'No API keys yet. To add one, stop AgentGate and run this in its folder:', 'empty'), make('pre', 'python -m cli.commands cred-store NAME', 'command-example'));
  }
  await refresh();
}
