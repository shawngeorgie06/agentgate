// The live map: the agents, the gate, and the services behind it. world.js draws it in 3D: a door stands open where an agent
// may pass, and a request that waits is a marble in front of its door. Without 3D graphics, or with too much to show in 3D,
// it is flat: a line for each agent, with a gap in the gate where it may pass, swollen where a request waits.
// Both say the same, and every label is an ordinary button or text on the page.
import {node, shown} from './message.js';
import {parse, quoted, serviceLabel} from './words.js';

// Logos from Simple Icons (CC0). They belong to their owners and only name the service.
const LOGOS = {
  __proto__: null,
  gmail: 'M24 5.457v13.909c0 .904-.732 1.636-1.636 1.636h-3.819V11.73L12 16.64l-6.545-4.91v9.273H1.636A1.636 1.636 0 0 1 0 19.366V5.457c0-2.023 2.309-3.178 3.927-1.964L5.455 4.64 12 9.548l6.545-4.91 1.528-1.145C21.69 2.28 24 3.434 24 5.457z',
  github: 'M12 .297c-6.63 0-12 5.373-12 12 0 5.303 3.438 9.8 8.205 11.385.6.113.82-.258.82-.577 0-.285-.01-1.04-.015-2.04-3.338.724-4.042-1.61-4.042-1.61C4.422 18.07 3.633 17.7 3.633 17.7c-1.087-.744.084-.729.084-.729 1.205.084 1.838 1.236 1.838 1.236 1.07 1.835 2.809 1.305 3.495.998.108-.776.417-1.305.76-1.605-2.665-.3-5.466-1.332-5.466-5.93 0-1.31.465-2.38 1.235-3.22-.135-.303-.54-1.523.105-3.176 0 0 1.005-.322 3.3 1.23.96-.267 1.98-.399 3-.405 1.02.006 2.04.138 3 .405 2.28-1.552 3.285-1.23 3.285-1.23.645 1.653.24 2.873.12 3.176.765.84 1.23 1.91 1.23 3.22 0 4.61-2.805 5.625-5.475 5.92.42.36.81 1.096.81 2.22 0 1.606-.015 2.896-.015 3.286 0 .315.21.69.825.57C20.565 22.092 24 17.592 24 12.297c0-6.627-5.373-12-12-12',
  calendar: 'M18.316 5.684H24v12.632h-5.684V5.684zM5.684 24h12.632v-5.684H5.684V24zM18.316 5.684V0H1.895A1.894 1.894 0 0 0 0 1.895v16.421h5.684V5.684h12.632zm-7.207 6.25v-.065c.272-.144.5-.349.687-.617s.279-.595.279-.982c0-.379-.099-.72-.3-1.025a2.05 2.05 0 0 0-.832-.714 2.703 2.703 0 0 0-1.197-.257c-.6 0-1.094.156-1.481.467-.386.311-.65.671-.793 1.078l1.085.452c.086-.249.224-.461.413-.633.189-.172.445-.257.767-.257.33 0 .602.088.816.264a.86.86 0 0 1 .322.703c0 .33-.12.589-.36.778-.24.19-.535.284-.886.284h-.567v1.085h.633c.407 0 .748.109 1.02.327.272.218.407.499.407.843 0 .336-.129.614-.387.832s-.565.327-.924.327c-.351 0-.651-.103-.897-.311-.248-.208-.422-.502-.521-.881l-1.096.452c.178.616.505 1.082.977 1.401.472.319.984.478 1.538.477a2.84 2.84 0 0 0 1.293-.291c.382-.193.684-.458.902-.794.218-.336.327-.72.327-1.149 0-.429-.115-.797-.344-1.105a2.067 2.067 0 0 0-.881-.689zm2.093-1.931l.602.913L15 10.045v5.744h1.187V8.446h-.827l-2.158 1.557zM22.105 0h-3.289v5.184H24V1.895A1.894 1.894 0 0 0 22.105 0zm-3.289 23.5l4.684-4.684h-4.684V23.5zM0 22.105C0 23.152.848 24 1.895 24h3.289v-5.184H0v3.289z',
};
const WAITING = {
  __proto__: null,
  'gmail:read': 'Read mail', 'gmail:draft': 'Work on a draft', 'gmail:send': 'Send an email',
  'github:read': 'Read GitHub', 'github:write': 'Post on GitHub', 'calendar:read': 'Read your calendar', 'calendar:write': 'Change your calendar',
};
const waitingFor = credential => { const {base, account} = parse(credential); return WAITING[base] && WAITING[base] + (account ? ` (${account})` : ''); };
export const requestName = credential => shown(waitingFor(credential) || (isRule(credential) ? 'Change your rules' : quoted(credential)));
const COLORS = 6, MOST_AGENTS = 6, FULL = 40, THIN = 6, SWELL = 110;
const MOST_DOORS = 14, MOST_ON_A_PHONE = 6, MOST_IN_LINE = 4;  // in 3D
const MARBLES = {0: '#0a9a5c', 1: '#ff3b3f', 2: '#ffd21a', 3: '#2a35e8', 4: '#8b3dff', 5: '#ff7a1a', own: '#9aa0bd'};
const still = matchMedia('(prefers-reduced-motion: reduce)'), night = matchMedia('(prefers-color-scheme: dark)');
// Drawing 3D without a graphics chip would keep the processor busy. Not every browser refuses by itself, so look at the name too.
function has3D() {
  try {
    const gl = document.createElement('canvas').getContext('webgl2', {failIfMajorPerformanceCaveat: true});
    const named = gl.getExtension('WEBGL_debug_renderer_info'), name = gl.getParameter(named ? named.UNMASKED_RENDERER_WEBGL : gl.RENDERER);
    gl.getExtension('WEBGL_lose_context')?.loseContext();
    return !/swiftshader|llvmpipe|softpipe|software|basic render/i.test(name);
  } catch { return false; }
}

const svg = (tag, attributes) => {
  const item = document.createElementNS('http://www.w3.org/2000/svg', tag);
  for (const [name, value] of Object.entries(attributes)) item.setAttribute(name, value);
  return item;
};
export const logo = id => { const item = svg('svg', {class: 'logo', viewBox: '0 0 24 24', 'aria-hidden': 'true'}); item.append(svg('path', {d: LOGOS[id]})); return item; };
const ease = (from, to, x) => { const t = Math.max(0, Math.min(1, (x - from) / (to - from))); return t * t * (3 - 2 * t); };
export const isRule = credential => credential.startsWith('policy.add:');
export const colorOf = (agents, id) => { const at = agents.findIndex(agent => agent.id === id); return at < 0 ? 'own' : String(at % COLORS); };
export function timeLeft(expires) {
  if (!expires) return '';
  const seconds = Math.max(0, Math.round((new Date(expires) - Date.now()) / 1000));
  return seconds >= 3600 ? `${Math.floor(seconds / 3600)} h ${Math.floor(seconds % 3600 / 60)} min` : `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, '0')}`;
}

// The points of a smooth bend between two heights.
function bend(points, x0, y0, x1, y1) {
  for (let step = 0; step <= 40; step++) {
    const t = step / 40, s = 1 - t, middle = (x0 + x1) / 2;
    points.push([s * s * s * x0 + 3 * s * t * middle + t * t * t * x1, y0 * (s * s * s + 3 * s * s * t) + y1 * (3 * s * t * t + t * t * t)]);
  }
}
// The outline of a line whose thickness changes along the way.
function outline(points, width) {
  const there = [], back = [];
  points.forEach(([x, y], i) => {
    const [ax, ay] = points[Math.max(i - 1, 0)], [bx, by] = points[Math.min(i + 1, points.length - 1)];
    const length = Math.hypot(bx - ax, by - ay) || 1, half = width(x) / 2, dx = -(by - ay) / length * half, dy = (bx - ax) / length * half;
    there.push(`${(x + dx).toFixed(1)} ${(y + dy).toFixed(1)}`); back.unshift(`${(x - dx).toFixed(1)} ${(y - dy).toFixed(1)}`);
  });
  return `M${there.join('L')}L${back.join('L')}Z`;
}

export function createMap(target, {onRequest, onAgent}) {
  let data = null, drawn = '', shownAccess = '', moving = 0, era = 0, stale = false, everyone = false, lines = [];
  target.tabIndex = -1;  // takes the focus when what had it is gone
  const area = {};  // of the last drawing
  const drawing = svg('svg', {'aria-hidden': 'true'});
  // world: undefined while it loads, null when the map is flat.
  let world = null, deep = false, placed = [], canvas = null;
  let behind = true;  // the 3D scene may still show access from before, because it was not on the page or the map was hidden
  if (has3D()) {
    world = undefined;
    import('./world.js').then(({createWorld}) => {
      canvas = document.createElement('canvas'); canvas.setAttribute('aria-hidden', 'true');
      world = createWorld(canvas, {colors: MARBLES, dark: night.matches, still: () => still.matches, onFrame: place, onLost: () => { world = null; draw(); }});
      night.addEventListener('change', () => world?.theme(night.matches));
      lookAround();
    }).catch(e => { console.error(e); world = null; }).finally(draw);
  }

  // Drag to turn the gate, scroll or pinch to zoom in on a part, and drag with the right button, Shift or two fingers to move it. It only
  // changes where you look from. The labels stay upright and keep working.
  function lookAround() {
    const held = new Map(), at = event => { const box = canvas.getBoundingClientRect(); return [event.clientX - box.left, event.clientY - box.top]; };
    canvas.addEventListener('contextmenu', event => event.preventDefault());
    canvas.addEventListener('pointerdown', event => { if (!world) return; held.set(event.pointerId, at(event)); canvas.setPointerCapture(event.pointerId); });
    canvas.addEventListener('pointermove', event => {
      const before = held.get(event.pointerId); if (!before || !world) return;
      const now = at(event), [x, y] = [now[0] - before[0], now[1] - before[1]], other = [...held].find(([id]) => id !== event.pointerId)?.[1];
      held.set(event.pointerId, now);
      if (other) { const wide = point => Math.hypot(point[0] - other[0], point[1] - other[1]); world.moveBy(x / 2, y / 2); world.zoomAt(Math.log((wide(now) + 1) / (wide(before) + 1)), (now[0] + other[0]) / 2, (now[1] + other[1]) / 2); }
      else if (event.shiftKey || event.buttons & 6) world.moveBy(x, y); else world.turnBy(x, y);
    });
    for (const end of ['pointerup', 'pointercancel', 'lostpointercapture']) canvas.addEventListener(end, event => held.delete(event.pointerId));
    canvas.addEventListener('dblclick', () => world?.home());
    target.addEventListener('wheel', event => {
      // On a small screen the page itself scrolls.
      if (!deep || !world || (target.clientWidth < 940 && innerWidth < 940 && !event.ctrlKey)) return;
      event.preventDefault(); world.zoomAt(-Math.max(-60, Math.min(60, event.deltaY * (event.deltaMode ? 20 : 1))) * (event.ctrlKey ? .012 : .0035), ...at(event));
    }, {passive: false});
    target.addEventListener('keydown', event => {
      if (!deep || !world || event.ctrlKey || event.metaKey || event.altKey) return;
      const step = {ArrowLeft: [-40, 0], ArrowRight: [40, 0], ArrowUp: [0, -30], ArrowDown: [0, 30]}[event.key], zoom = {'+': .25, '=': .25, '-': -.25}[event.key];
      if (step) world.turnBy(...step); else if (zoom) world.zoomAt(zoom, target.clientWidth / 2, target.clientHeight / 2); else return;
      event.preventDefault();
    });
  }

  // Which agents to draw, and what each of their lines does.
  function plan() {
    const {agents, waiting, services, onlyWaiting} = data;
    const asking = new Set(waiting.map(item => item.agent));
    let rows = agents.map((agent, i) => ({...agent, color: String(i % COLORS), known: true}));
    for (const id of asking) if (!rows.some(row => row.id === id)) rows.push({id, name: id === 'operator' ? 'You' : id, access: {}, color: 'own'});
    const all = rows.length;
    if (onlyWaiting) rows = rows.filter(row => asking.has(row.id));
    else if (rows.length > MOST_AGENTS && !everyone) {
      // Everyone who is waiting is always here: this is where the operator chooses a request.
      const first = new Set([...rows].sort((a, b) => asking.has(b.id) - asking.has(a.id)).slice(0, Math.max(MOST_AGENTS, asking.size)));
      rows = rows.filter(row => first.has(row));
    }
    const ends = services.map(service => ({...service}));
    const end = item => {
      // Only the exact names of actions lead to a service. A key may be named "gmail" or "gmail:custom".
      const {service, account} = parse(item.credential);
      const [other, label] = service ? [service + (account ? '.' + account : ''), serviceLabel(service, account)] : isRule(item.credential) ? ['rules', 'Your rules'] : ['keys', 'API keys'];
      if (!ends.some(service => service.id === other)) ends.push({id: other, label, connected: true});
      return other;
    };
    for (const row of rows) {
      // The mode comes with every status check, so it may be newer than the access. Nothing leads to a service that is not connected.
      const now = access => access === 'allow' && data.mode === 'manual' ? 'ask' : access;
      const having = wanted => services.filter(service => service.connected && Object.entries(row.access).some(([resource, access]) => resource.startsWith(service.id + ':') && now(access) === wanted)).map(service => service.id);
      row.held = waiting.filter(item => item.agent === row.id).map(item => ({...item, end: end(item)}));
      row.passes = having('allow'); row.asks = having('ask');
      row.others = row.asks.filter(id => !row.held.some(item => item.end === id));  // a waiting request already leads to the rest
    }
    return {rows, ends, hidden: onlyWaiting ? 0 : all - rows.length};
  }

  // At most two doors for each agent: one that stands open, and one where it has to ask.
  function doors({rows, ends}) {
    const lanes = [], waiting = [];
    for (const row of rows) {
      if (row.passes.length) lanes.push({key: JSON.stringify([row.id, 'open']), agent: row.id, ends: row.passes, open: true});
      if (!row.held.length && !row.asks.length) continue;
      const key = JSON.stringify([row.id, 'ask']); lanes.push({key, agent: row.id, open: false});
      row.held.forEach((item, place) => waiting.push({id: item.id, item, row, lane: key, end: item.end, color: row.color, place, current: item.id === data.current}));
    }
    return {rows, ends, lanes, waiting};
  }
  function drawDeep(all, {hidden}, now) {
    const focused = target.contains(document.activeElement) ? document.activeElement.dataset.key : null;
    const wide = target.clientWidth, high = target.clientHeight, small = wide < 520; placed = [];
    if (!deep) { target.replaceChildren(canvas); deep = true; }
    for (const old of [...target.children]) if (old !== canvas) old.remove();
    const label = (item, where, align) => { target.append(item); placed.push([item, where, align]); return item; };
    for (const row of all.rows) {
      const item = agentLabel(row, all.ends); item.classList.toggle('faded', !!data.selected && data.selected !== row.id);
      label(item, () => world.agentAt(row.id), '-100%');
    }
    for (const end of all.ends) label(serviceLabelOf(end, small, true), () => world.serviceAt(end.id), '0%');
    for (const lane of all.lanes) {
      const held = all.waiting.filter(item => item.lane === lane.key);
      if (!held.length) { const sign = node('span', lane.open ? 'Open' : 'Asks', 'map-door'); sign.setAttribute('aria-hidden', 'true'); label(sign, () => world.doorAt(lane.key), '-50%'); }
      held.forEach(({item, row}, k) => label(requestLabel(item, row), () => { const at = world.doorAt(lane.key); return at && [at[0], at[1] - k * 32]; }, '-50%'));
    }
    target.append(captionOf()); addMore(hidden); addEmpty(all.rows);
    const home = node('button', 'Reset view', 'map-home'); home.dataset.key = 'home'; home.hidden = true;
    home.addEventListener('click', () => { world.home(); target.focus({preventScroll: true}); }); target.append(home);
    world.size(wide, high, small ? {x: 58, y: 62, w: wide - 142, h: high - 78} : high < 420 ? {x: 160, y: 62, w: wide - 300, h: high - 78} : data.room ? {x: 152, y: 128, w: data.room - 152 - 140, h: high - 196} : {x: 166, y: 190, w: wide - 340, h: high - 270});
    world.set(all, now || behind); behind = false; place();
    refocus(focused);
  }
  function place() {
    const home = target.querySelector('.map-home'); if (home) home.hidden = !world.away;
    for (const [item, where, align] of placed) {
      const at = where(); item.hidden = !at;
      if (at) item.style.transform = `translate(${at[0].toFixed(1)}px,${at[1].toFixed(1)}px) translate(${at[2] === undefined ? align : `-${at[2].toFixed(1)}%`},-50%)`;
    }
  }
  const captionOf = () => node('p', !data.waiting.length ? (data.questions ? `${data.questions} ${data.questions === 1 ? 'question' : 'questions'} for you` : data.mode === 'manual' ? 'Asking you every time' : 'Nothing needs you') : `${data.waiting.length} ${data.waiting.length === 1 ? 'needs' : 'need'} your OK`, 'map-caption');
  function agentLabel(row, ends) {
    const name = node(row.known ? 'button' : 'span', row.name, 'map-agent'); name.dataset.key = 'agent:' + row.id; name.title = row.name;
    if (row.known) {
      const list = ids => ids.map(id => ends.find(service => service.id === id).label).join(', ') || 'nothing';
      name.setAttribute('aria-label', `${row.name}. May use without asking: ${list(row.passes)}. Asks first: ${list(row.asks)}.`);
      name.title = name.getAttribute('aria-label'); name.addEventListener('click', () => onAgent(row.id));
    }
    return name;
  }
  function requestLabel(item, row) {
    const label = node('button', undefined, 'map-request'); label.dataset.id = item.id; label.dataset.key = 'request:' + item.id;
    label.append(node('span', `${row.name}: `, 'unseen'), node('span', requestName(item.credential)), node('time', timeLeft(item.expires_at)));
    label.setAttribute('aria-pressed', String(item.id === data.current));
    label.addEventListener('click', () => onRequest(item.id));
    return label;
  }
  function serviceLabelOf(service, small, short = small) {
    const item = node('div', undefined, 'map-service' + (service.connected ? '' : ' faded'));
    const [id, account] = service.id.split('.'), name = account ? serviceLabel(id) : service.label;
    if (LOGOS[id]) item.append(logo(id));
    const label = node('span', short ? name.replace('Google ', '') : name); item.append(label);
    if (account) { const own = node('small', account, 'map-account'); own.title = account; label.append(' ', own); }
    if (!service.connected) label.append(' ', node('small', small ? 'Off' : 'Not connected'));
    return item;
  }
  function addMore(hidden) {
    if (!hidden) return;
    const more = node('button', `${hidden} more ${hidden === 1 ? 'agent' : 'agents'}`, 'map-more'); more.dataset.key = 'more';
    more.addEventListener('click', () => { everyone = true; draw(); }); target.append(more);
  }
  const addEmpty = rows => { if (!rows.length) target.append(node('p', data.known ? 'No agents yet. Add one under Agents.' : data.known === false ? 'What your agents may do could not be loaded.' : '', 'map-empty')); };
  const refocus = key => { if (key) (target.querySelector(`button[data-key="${CSS.escape(key)}"]`) || target).focus({preventScroll: true}); };

  function draw(now = false) {
    if (now || !deep || !target.clientWidth) behind = true;
    if (!data?.agents || !data.waiting || world === undefined) return;
    if (world) {
      target.classList.add('deep');
      if (!target.clientWidth) { stale = true; return; }
      const planned = plan(), all = doors(planned), small = target.clientWidth < 520;
      if (all.lanes.length <= (small ? MOST_ON_A_PHONE : MOST_DOORS) && all.ends.length < 8 && all.rows.length < 8 && all.waiting.every(item => item.place < MOST_IN_LINE)) { target.style.height = ''; drawDeep(all, planned, now); return; }
    }
    target.classList.remove('deep'); deep = false; behind = true; placed = [];
    if (moving || !target.clientWidth) { stale = true; return; }
    stale = false;
    const focused = target.contains(document.activeElement) ? document.activeElement.dataset.key : null;
    const {rows, ends, hidden} = plan(), wide = target.clientWidth, small = wide < 520, full = small ? 34 : FULL;
    const gate = Math.round(wide * (small ? .64 : .57)), right = small ? wide - 38 : wide - (wide > 640 ? 176 : 164);
    // Heights: first what each agent needs, then the spare room shared between them.
    const top = 44, bottom = hidden ? 48 : 12, needs = rows.map(row => 40 + Math.max(row.held.length, 1) * (row.held.length ? full + 6 : 12) + (row.passes.length && (row.held.length || row.asks.length) ? 26 : 0) + (row.held.length && row.asks.length ? 26 : 0));
    const least = Math.max(needs.reduce((sum, need) => sum + need, 0) + top + bottom, ends.length * 72 + top + 12, 190);
    const height = Math.max(least, data.height || 0), spare = rows.length ? (height - top - bottom - needs.reduce((sum, need) => sum + need, 0)) / rows.length : 0;
    target.replaceChildren(drawing); drawing.replaceChildren(); target.style.height = height + 'px'; target.classList.toggle('small', small); lines = [];
    const caption = captionOf();
    caption.style.left = gate + 'px'; target.append(caption);
    const endY = {}; ends.forEach((service, i) => { endY[service.id] = top + (height - top - 12) * (i + .5) / ends.length; });
    const arrivals = {}, holes = [];
    let y = top + spare / 2;
    for (const [i, row] of rows.entries()) {
      const faded = data.selected && data.selected !== row.id ? ' faded' : '', trunk = y + 34 + (row.held.length ? full / 2 : 4);
      const name = agentLabel(row, ends); if (faded) name.classList.add('faded');
      name.style.top = trunk - (row.held.length && small ? 38 : 34) + 'px'; name.style.maxWidth = gate - 40 + 'px';
      target.append(name);
      const start = (height, straight) => {
        const points = [[-4, trunk]];
        if (straight) for (let x = 0; x < gate; x += 6) points.push([x, height]);
        else { bend(points, small ? 6 : 16, trunk, small ? 80 : 130, height); for (let x = small ? 86 : 136; x < gate; x += 6) points.push([x, height]); }
        points.push([gate, height]); return points;
      };
      const add = line => { Object.assign(line, {row, color: row.color, faded, ends: {}}); lines.push(line); for (const id of line.to) (arrivals[id] ||= []).push(line); };
      let at = trunk;
      row.held.forEach((item, k) => { at = trunk + k * (full + 6); add({item, y: at, before: start(at, k === 0), to: [item.end]}); });
      if (row.others.length) {
        if (row.held.length) at += full / 2 + 18;
        add({y: at, before: start(at, !row.held.length), to: row.others});
      }
      if (row.passes.length) {
        const alone = !row.held.length && !row.asks.length;
        if (!alone) at += row.held.length && !row.others.length ? full / 2 + 18 : 26;
        add({y: at, before: start(at, alone), to: row.passes, open: true}); holes.push([at, THIN + 10]);
      }
      if (!row.held.length && !row.passes.length && !row.asks.length) add({y: at, before: start(at, true).filter(([x]) => x < 60), to: []});
      y += needs[i] + spare;
    }
    // Lines that end at the same service arrive side by side.
    for (const [id, list] of Object.entries(arrivals)) list.sort((a, b) => a.y - b.y).forEach((line, k) => { line.ends[id] = endY[id] + (k - (list.length - 1) / 2) * (small ? 7 : 9); });
    const edge = right - (small ? 18 : 12);
    for (const line of lines) {
      line.after = line.to.map(id => { const height = line.ends[id], points = [[gate, line.y]]; bend(points, gate + (small ? 6 : 14), line.y, edge - 8, height); points.push([edge, height]); return points; });
    }
    Object.assign(area, {gate, height, full, edge, holes});
    for (const line of lines) if (!line.open) for (const points of line.after) drawing.append(svg('path', {class: 'map-ahead' + line.faded, d: 'M' + points.map(point => point.join(' ')).join('L')}));
    for (const line of lines) {
      line.paths = [line.before, ...(line.open ? line.after : [])].map(points => { const path = svg('path', {class: `map-line agent-${line.color}${line.faded}`}); drawing.append(path); return [path, points]; });
      if (line.item) {
        const label = requestLabel(line.item, line.row);
        label.classList.add('agent-' + line.color);
        label.style.top = line.y + 'px'; label.style.right = wide - gate + 'px'; label.style.maxWidth = gate - (small ? 34 : 70) + 'px';
        if (line.faded) label.classList.add('faded');
        target.append(label);
        line.label = label; line.room = label.offsetWidth;
      }
      shape(line);
    }
    for (const service of ends) {
      const item = serviceLabelOf(service, small);
      item.style.top = endY[service.id] + 'px'; item.style.left = right + (small ? 6 : 0) + 'px'; target.append(item);
    }
    addMore(hidden); addEmpty(rows);
    drawGate();
    refocus(focused);
  }
  const swollen = line => x => THIN + (area.full - THIN) * ease(area.gate - line.room - Math.min(SWELL, area.gate / 4), area.gate - line.room, x);
  function shape(line, width = line.item ? swollen(line) : () => THIN) { for (const [path, points] of line.paths) path.setAttribute('d', outline(points, width)); }
  function drawGate(extra) {
    drawing.querySelectorAll('.map-gate').forEach(part => part.remove());
    let from = 34;
    const part = to => { if (to > from) drawing.append(svg('path', {class: 'map-gate', d: `M${area.gate} ${from}V${to}`})); };
    for (const [y, size] of [...area.holes, ...(extra ? [extra] : [])].sort((a, b) => a[0] - b[0])) { part(y - size / 2); from = Math.max(from, y + size / 2); }
    part(area.height - 6);
  }
  function run(length, step, done) {
    moving++; const started = performance.now(), mine = era;
    const next = now => {
      if (mine !== era) return;
      const t = Math.max(0, Math.min(1, still.matches ? 1 : (now - started) / length)); step(t);  // reduced motion may be turned on meanwhile
      if (t < 1) { requestAnimationFrame(next); return; }
      moving--; done?.(); if (!moving && stale) draw();
    };
    requestAnimationFrame(next);
  }

  // Show the answer: an approved request goes through the gate, a rejected one drains back.
  function answer(id, approved) {
    if (deep) { if (!still.matches && !document.hidden) { target.querySelector(`.map-request[data-id="${CSS.escape(id)}"]`)?.remove(); world.answer(id, approved); } return; }
    const line = lines.find(item => item.item?.id === id);
    if (!line || moving || still.matches || document.hidden || !target.clientWidth) return;
    line.label.remove(); const {gate, full, edge} = area, before = swollen(line);
    if (!approved) return run(420, t => shape(line, x => THIN + (before(x) - THIN) * (1 - ease(0, 1, t))));
    const paths = line.after.map(points => { const path = svg('path', {class: `map-line agent-${line.color}${line.faded}`}); drawing.append(path); return [path, points]; });
    const tail = gate - line.room - 60, far = edge + 80;
    run(1100, t => {
      drawGate([line.y, (full + 10) * ease(0, .16, t) * (1 - ease(.8, 1, t))]);
      const moved = ease(.08, 1, t), front = gate + moved * (far - gate), end = tail + moved * (far - tail);
      const width = x => (THIN + (full - THIN) * ease(end - 60, end + 40, x)) * (1 - .45 * ease(gate, edge, x));
      shape(line, x => Math.max(THIN, width(x)));
      for (const [path, points] of paths) path.setAttribute('d', outline(points, x => width(x) * (1 - ease(front - 40, front, x)) * ease(end - 60, end, x)));
    });
  }
  // Returns whether it moved. An agent just used access it already has. Anything the operator had to approve does not pass through an open gap.
  function used(agent, resource) {
    if (deep) {
      const {rows, ends} = plan(), all = doors({rows, ends}), row = rows.find(item => item.id === agent), end = resource.split(':')[0], lane = all.lanes.find(item => item.agent === agent && item.open && item.ends.includes(end));
      if (!lane || row.access[resource] !== 'allow' || world.moving || still.matches || document.hidden) return false;
      world.use(lane.key, end, row.color); return true;
    }
    const line = lines.find(item => item.open && item.row.id === agent), at = line?.to.indexOf(resource.split(':')[0]);
    if (!line || at < 0 || line.row.access[resource] !== 'allow' || moving || still.matches || document.hidden) return false;
    const paths = [line.paths[0], line.paths[at + 1]];
    run(1800, t => { const middle = -60 + t * (area.edge + 120); for (const [path, points] of paths) path.setAttribute('d', outline(points, x => THIN + 12 * Math.exp(-(((x - middle) / 34) ** 2)))); });
    return true;
  }
  let measured = '';
  new ResizeObserver(() => { const now = deep ? target.clientWidth + 'x' + target.clientHeight : String(target.clientWidth); if (now !== measured) { measured = now; draw(); } }).observe(target);
  return {
    answer, used,
    update(next) {
      data = {...data, ...next};
      if (!data.agents || !data.waiting) return;
      const key = JSON.stringify([data.agents, data.services, data.known, data.mode, data.waiting, data.current, data.selected, data.height, data.onlyWaiting, data.room, data.questions]);
      // Access that changed or went away must not stay until a movement ends.
      const accessKey = JSON.stringify([data.agents, data.services, data.known, data.mode]);
      const changed = accessKey !== shownAccess;
      if (changed) { shownAccess = accessKey; era++; moving = 0; }
      if (key !== drawn) { drawn = key; draw(changed); }
      target.querySelectorAll('.map-request').forEach(label => { const item = data.waiting.find(row => row.id === label.dataset.id), text = timeLeft(item?.expires_at); if (label.lastChild.textContent !== text) label.lastChild.textContent = text; });
    },
  };
}
