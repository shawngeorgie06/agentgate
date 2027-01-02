// The 3D gate: a tower for each agent, up to two tracks with a door each, a tray behind the wall, and from it a chute to
// the dish of each service. Marbles cross the open tray, so no two tracks ever meet.
// map.js decides what is there and writes every label. Nothing moves here unless something happened or something waits.
import * as T from './three.module.min.js';

const V = (x, y, z) => new T.Vector3(x, y, z), clamp = (x, a = 0, b = 1) => Math.min(b, Math.max(a, x));
const R = .5, AGENT_X = -7.6, SERVICE_X = 9.4, WAITING_X = -1.28, TRAY = {from: .5, to: 5.2, high: .8, chute: .72, bend: .55};
const spread = (count, gap) => Array.from({length: count}, (_, i) => (i - (count - 1) / 2) * gap);
// As close to where each one wants to be as the room between them allows.
function apart(wanted, gap) {
  const at = [...wanted];
  for (let round = 0; round < 60; round++) for (let i = 1; i < at.length; i++) {
    const short = gap - (at[i] - at[i - 1]);
    if (short > 0) { at[i - 1] -= short / 2; at[i] += short / 2; }
  }
  return at;
}

export function createWorld(canvas, {colors, dark, still, onFrame, onLost}) {
  const renderer = new T.WebGLRenderer({canvas, antialias: true, failIfMajorPerformanceCaveat: true});
  renderer.shadowMap.enabled = true; renderer.shadowMap.type = T.PCFSoftShadowMap; renderer.toneMapping = T.NeutralToneMapping;
  const scene = new T.Scene(), camera = new T.PerspectiveCamera(20, 1, 1, 900);
  scene.environment = studio(renderer);
  const sun = new T.DirectionalLight('#fff8ec', 2.5); sun.castShadow = true; sun.shadow.mapSize.set(2048, 2048);
  Object.assign(sun.shadow, {bias: -.0004, normalBias: .07, radius: 5}); scene.add(sun, sun.target);
  const material = (color, more = {}) => new T.MeshPhysicalMaterial({color, roughness: .55, ...more});
  const M = {
    ground: material('#fff', {roughness: .95, envMapIntensity: .3}), body: material('#fff', {roughness: .32, clearcoat: .5, clearcoatRoughness: .3}),
    door: material('#1b1d3a', {roughness: .3, clearcoat: .7}), eye: material('#0c0d18', {roughness: .12, clearcoat: 1}),
  };
  const shell = M.body.clone(); shell.side = T.DoubleSide;
  const ground = new T.Mesh(new T.PlaneGeometry(1600, 1600), M.ground); ground.rotation.x = -Math.PI / 2; ground.receiveShadow = true; scene.add(ground);

  // Marbles: glossy, with a swirl so that rolling shows, and eyes that look where they go.
  const ball = new T.SphereGeometry(1, 48, 32), eyeball = new T.SphereGeometry(1, 20, 16), skins = {};
  function skin(color) {
    if (skins[color]) return skins[color];
    const paper = document.createElement('canvas'); paper.width = 512; paper.height = 256;
    const pen = paper.getContext('2d'); pen.fillStyle = color; pen.fillRect(0, 0, 512, 256);
    for (const [width, alpha, height] of [[26, .34, 40], [9, .6, 86], [40, .16, 150], [7, .5, 205]]) {
      pen.strokeStyle = `rgba(255,255,255,${alpha})`; pen.lineWidth = width; pen.beginPath();
      for (let x = -20; x <= 532; x += 8) pen.lineTo(x, height + Math.sin(x / 512 * Math.PI * 4 + height) * 17);
      pen.stroke();
    }
    const map = new T.CanvasTexture(paper); map.colorSpace = T.SRGBColorSpace;
    return skins[color] = material('#fff', {map, roughness: .08, clearcoat: 1, clearcoatRoughness: .03, envMapIntensity: 1.1});
  }
  function marble(color, size, eyes = true) {
    const group = new T.Group(), body = new T.Mesh(ball, skin(colors[color])), face = new T.Group();
    body.scale.setScalar(size); body.castShadow = true; group.add(body, face);
    if (eyes) for (const side of [-1, 1]) {
      const eye = new T.Mesh(eyeball, M.eye); eye.scale.set(size * .115, size * .19, size * .07);
      eye.position.set(side * size * .27, size * .2, size * .93); eye.rotation.x = -.2; face.add(eye);
    }
    group.userData = {body, face, size, look: 0}; scene.add(group);
    return group;
  }
  // Returns how far it still has to turn.
  function look(group, yaw, share) {
    const own = group.userData, turn = Math.atan2(Math.sin(yaw - own.look), Math.cos(yaw - own.look)); if (still()) share = 1;
    own.look += turn * share; own.face.rotation.y = own.look;
    return share === 1 ? 0 : Math.abs(turn);
  }
  const toCamera = at => Math.atan2(camera.position.x - at.x, camera.position.z - at.z);

  // A shallow channel along a curve.
  const PROFILE = [[-.8, .36], [-.66, .36], [-.6, .2], [-.49, .1], [-.34, .04], [-.17, .01], [0, 0], [.17, .01], [.34, .04], [.49, .1], [.6, .2], [.66, .36], [.8, .36], [.8, -.2], [-.8, -.2]];
  const RIM = [[-.07, -.22], [-.07, .3], [-.04, .35], [.04, .35], [.07, .3], [.07, -.22]];
  function channel(curve) { return ribbon(curve.getSpacedPoints(90), PROFILE); }
  // The same outline all along a row of points.
  function ribbon(row, profile) {
    const line = row.filter((at, i) => !i || at.distanceTo(row[i - 1]) > .001), steps = line.length - 1, points = [], index = [], n = profile.length;
    line.forEach((at, i) => {
      const along = line[Math.min(i + 1, steps)].clone().sub(line[Math.max(i - 1, 0)]), side = V(-along.z, 0, along.x).normalize();
      for (const [x, y] of profile) points.push(at.x + side.x * x, at.y + y, at.z + side.z * x);
    });
    for (let i = 0; i < steps; i++) for (let j = 0; j < n; j++) {
      const k = (j + 1) % n, a = i * n + j, b = i * n + k; index.push(a, b, a + n, b, b + n, a + n);
    }
    for (let j = 1; j < n - 1; j++) index.push(0, j + 1, j, steps * n, steps * n + j, steps * n + j + 1);
    const shared = new T.BufferGeometry(); shared.setAttribute('position', new T.Float32BufferAttribute(points, 3)); shared.setIndex(index);
    const geometry = shared.toNonIndexed(); geometry.computeVertexNormals(); shared.dispose();
    return geometry;
  }
  const arch = (width, low, high, z = 0, Shape = T.Path) => {
    const path = new Shape(); path.moveTo(z - width, low); path.lineTo(z + width, low); path.lineTo(z + width, high - width);
    path.absarc(z, high - width, width, 0, Math.PI, false); path.lineTo(z - width, low);
    return path;
  };
  const rounded = (x, z, radius) => {
    const shape = new T.Shape(); shape.absarc(x - radius, z - radius, radius, 0, Math.PI / 2); shape.absarc(radius - x, z - radius, radius, Math.PI / 2, Math.PI);
    shape.absarc(radius - x, radius - z, radius, Math.PI, Math.PI * 1.5); shape.absarc(x - radius, radius - z, radius, Math.PI * 1.5, Math.PI * 2);
    return shape;
  };
  const BOWL = [[0, .2], [1.3, .22], [1.75, .42], [1.95, .72], [2.05, .76]];
  const dish = new T.LatheGeometry([...BOWL, [2.12, .68], [1.9, .3], [1.5, 0], [0, 0]].map(point => new T.Vector2(...point)), 72);
  const slab = new T.ExtrudeGeometry(arch(.79, .84, 2.72, 0, T.Shape), {depth: .14, bevelEnabled: true, bevelSize: .02, bevelThickness: .03, curveSegments: 28}); slab.rotateY(Math.PI / 2);
  // How high the middle of a marble is at each distance from the middle of a dish, where it touches the bowl.
  const REST = Array.from({length: 111}, (_, i) => {
    const at = i / 50; let high = 0;
    for (let j = 1; j < BOWL.length; j++) for (let k = 0; k <= 20; k++) {
      const x = BOWL[j - 1][0] + (BOWL[j][0] - BOWL[j - 1][0]) * k / 20, y = BOWL[j - 1][1] + (BOWL[j][1] - BOWL[j - 1][1]) * k / 20;
      if (Math.abs(x - at) < R) high = Math.max(high, y + Math.sqrt(R * R - (x - at) ** 2));
    }
    return high;
  });
  const restAt = far => { const i = clamp(far * 50, 0, 109.99), low = Math.floor(i); return REST[low] + (REST[low + 1] - REST[low]) * (i - low); };

  let built = [], lanes = [], agents = [], ends = [], rolling = [], parked = {}, extent = [], drawn = '', waitingPlan = null, first = true;
  const add = (geometry, own, x = 0, y = 0, z = 0, keep = false) => {
    const item = new T.Mesh(geometry, own); item.position.set(x, y, z); item.castShadow = item.receiveShadow = true; item.userData.keep = keep;
    scene.add(item); built.push(item); return item;
  };
  const drop = group => { scene.remove(group); };

  function build(plan) {
    for (const item of built) { scene.remove(item); if (!item.userData.keep && item.geometry) item.geometry.dispose(); }
    for (const item of agents) drop(item.marble);
    built = [];
    const gap = plan.lanes.length > 6 ? 2.5 : 3.1, doors = spread(plan.lanes.length, gap), wall = Math.max(plan.lanes.length * gap + 1.2, 7);
    const wanted = plan.rows.map(row => {
      const own = doors.filter((_, i) => plan.lanes[i].agent === row.id);
      return own.length ? own.reduce((sum, z) => sum + z, 0) / own.length : null;
    });
    wanted.forEach((z, i) => { if (z === null) wanted[i] = i ? wanted[i - 1] + .01 : -wall / 2; });
    const podiums = apart(wanted, 3.4), dishes = spread(plan.ends.length, clamp(wall * .36, 4.7, 6.2));
    agents = plan.rows.map((row, i) => {
      // A tower wide enough for its tracks to leave side by side, with a seat for the marble.
      const z = podiums[i], x = AGENT_X - .35, two = plan.lanes.filter(lane => lane.agent === row.id).length > 1, size = two ? 1.74 : 1.15;
      const tower = new T.ExtrudeGeometry(rounded(1.15 - .08, size - .08, two ? .62 : 1.07), {depth: 2.27, bevelEnabled: true, bevelSize: .08, bevelThickness: .08, bevelSegments: 5, curveSegments: 32});
      tower.rotateX(-Math.PI / 2); add(tower, M.body, x, 0, z); add(new T.TorusGeometry(.6, .13, 20, 64), M.body, x, 2.36, z).rotation.x = Math.PI / 2;
      const own = marble(row.color, .95); own.position.set(x, 3.28, z); own.userData.look = Math.PI / 4; own.userData.face.rotation.y = own.userData.look;
      return {id: row.id, z, wide: size - 1.15, marble: own};
    });
    ends = plan.ends.map((end, i) => { add(dish, shell, SERVICE_X, 0, dishes[i], true); return {id: end.id, z: dishes[i]}; });
    // The wall, with an opening for each door.
    const high = 3.3, round = .5, shape = new T.Shape();
    shape.moveTo(-wall / 2, 0); shape.lineTo(wall / 2, 0); shape.lineTo(wall / 2, high - round); shape.quadraticCurveTo(wall / 2, high, wall / 2 - round, high);
    shape.lineTo(-wall / 2 + round, high); shape.quadraticCurveTo(-wall / 2, high, -wall / 2, high - round); shape.lineTo(-wall / 2, 0);
    for (const z of doors) shape.holes.push(arch(.82, .82, 2.75, -z));
    const front = new T.ExtrudeGeometry(shape, {depth: 1.1, bevelEnabled: true, bevelSize: .07, bevelThickness: .07, bevelSegments: 4, curveSegments: 28});
    front.rotateY(Math.PI / 2); front.translate(-.55, 0, 0); add(front, M.body);
    // The tray and its chutes are one piece: a floor, and a low rim along its edge that leads into each chute.
    const half = Math.max(wall / 2 - .2, ...ends.map(end => Math.abs(end.z) + 2)), sorted = [...ends].sort((a, b) => a.z - b.z), edge = [], rims = [[]], tip = SERVICE_X - 1.98;
    const point = (x, z) => { edge.push([x, z]); rims.at(-1).push(V(x, TRAY.high, z)); };
    const turn = (x, z, radius, from, way) => { for (let i = 0; i <= 24; i++) { const angle = from + way * i / 24 * Math.PI / 2; point(x + Math.cos(angle) * radius, z + Math.sin(angle) * radius); } };
    const {to, chute, bend} = TRAY, corner = 1.3;
    point(TRAY.from, -half); turn(to - corner, -half + corner, corner, -Math.PI / 2, 1);
    for (const {z} of sorted) {
      turn(to + bend, z - chute - bend, bend, Math.PI, -1); point(tip, z - chute);
      rims.push([]); point(tip, z + chute); turn(to + bend, z + chute + bend, bend, -Math.PI / 2, -1);
    }
    turn(to - corner, half - corner, corner, 0, 1); point(TRAY.from, half);
    const base = new T.ExtrudeGeometry(new T.Shape(edge.map(([x, z]) => new T.Vector2(x, z))), {depth: .22, bevelEnabled: false}); base.rotateX(Math.PI / 2); add(base, M.body, 0, TRAY.high);
    for (const points of rims) {
      add(ribbon(points, RIM), shell);
      for (const at of [points[0], points.at(-1)]) add(new T.CylinderGeometry(.07, .07, .57, 16), M.body, at.x, TRAY.high + .065, at.z);
    }
    for (const z of spread(Math.max(2, Math.round(half / 3)), 2 * (half - 1) / (Math.max(2, Math.round(half / 3)) - 1))) add(new T.CylinderGeometry(.13, .13, TRAY.high - .2, 20), M.body, TRAY.to - .7, (TRAY.high - .2) / 2, z);
    const old = new Map(lanes.map(lane => [lane.key, lane]));
    lanes = plan.lanes.map((lane, i) => {
      const z = doors[i], from = agents.find(item => item.id === lane.agent).z;
      const own = plan.lanes.filter(other => other.agent === lane.agent), side = (own.indexOf(lane) - (own.length - 1) / 2) * 1.64;
      // One even curve from the tower down to the door, level at both ends.
      const start = from + side, points = Array.from({length: 15}, (_, i) => { const t = i / 14, ease = t * t * (3 - 2 * t); return V(AGENT_X + .3 + t * (-2.1 - AGENT_X - .3), 2.42 - 1.5 * ease, start + (z - start) * ease); });
      points.push(V(-1, .9, z), V(0, .87, z));
      const track = new T.CatmullRomCurve3([...points, V(.75, .84, z)], false, 'centripetal'); add(channel(track), shell);
      for (const t of [.3, .62]) { const p = track.getPointAt(t); add(new T.CylinderGeometry(.13, .13, p.y - .15, 20), M.body, p.x, (p.y - .15) / 2, p.z); }
      const door = add(slab, M.door, -.36, 0, z, true), open = old.get(lane.key)?.open ?? (lane.open ? 1 : 0);
      const lamp = new T.PointLight('#ffc27a', dark ? 26 : 0, 7, 1.6); lamp.position.set(-1.1, 2.9, z); scene.add(lamp); built.push(lamp);
      return {key: lane.key, z, points, ways: {}, door, open, want: lane.open ? 1 : 0};
    });
    // What went through stays in its dish, for as long as that dish is there.
    for (const [id, list] of Object.entries(parked)) { const end = ends.find(item => item.id === id); if (!end) delete parked[id]; for (const item of list) if (end) lie(item, end); else drop(item.marble); }
    extent = [];
    for (const {z} of agents) for (const y of [0, 4.3]) for (const x of [-1.5, 1.5]) extent.push(V(AGENT_X - .35 + x, y, z));
    for (const {z} of ends) for (const x of [-2.2, 2.2]) extent.push(V(SERVICE_X + x, .5, z), V(SERVICE_X, .5, z + x));
    for (const z of [-wall / 2, wall / 2]) extent.push(V(0, 0, z), V(0, 4.9, z));
    const reach = Math.max(wall / 2, ...agents.map(item => Math.abs(item.z)), ...ends.map(item => Math.abs(item.z))) + 10;
    sun.position.set(-9, 17, -5).multiplyScalar(reach / 15); sun.shadow.camera.near = 1; sun.shadow.camera.far = reach * 4;
    Object.assign(sun.shadow.camera, {left: -reach, right: reach, top: reach, bottom: -reach}); sun.shadow.camera.updateProjectionMatrix();
  }
  const lie = (item, end) => item.marble.position.set(SERVICE_X + item.x, item.y, end.z + item.z);

  const laneOf = item => lanes.find(lane => lane.key === item.lane);
  // The whole way of a marble: its track, a smooth bend across the tray, and the chute of its service.
  function wayOf(item) {
    const lane = laneOf(item);
    if (lane.ways[item.end]) return lane.ways[item.end];
    const {z, points} = lane, to = ends.find(end => end.id === item.end).z, from = .8, until = TRAY.to - .1, pull = (until - from) * .75, bend = [];
    for (let i = 0; i <= 20; i++) {
      const t = i / 20, s = 1 - t;
      bend.push(V(s ** 3 * from + 3 * s * s * t * (from + pull) + 3 * s * t * t * (until - pull) + t ** 3 * until, TRAY.high, z + (to - z) * t * t * (3 - 2 * t)));
    }
    const curve = new T.CatmullRomCurve3([...points, ...bend, V(6.3, TRAY.high, to), V(SERVICE_X - 1.9, TRAY.high, to)], false, 'centripetal'); curve.arcLengthDivisions = 400;
    let gate = 0; while (gate < 1 && curve.getPointAt(gate).x < WAITING_X) gate += .002;
    return lane.ways[item.end] = {curve, length: curve.getLength(), gate};
  }
  const stopAt = item => wayOf(item).gate - item.place * (2 * R + .1) / wayOf(item).length;
  function put(item) { const p = wayOf(item).curve.getPointAt(clamp(item.t)); item.marble.position.set(p.x, p.y + R + .02, p.z); }
  function roll(id, lane, end, color, place = 0) { const item = {id, lane, end, color, place, t: .02, v: 0, hop: 0, pause: 0, state: 'wait', marble: marble(color, R)}; rolling.push(item); put(item); return item; }

  function apply(plan) {
    waitingPlan = null;
    const shape = JSON.stringify([plan.rows.map(row => [row.id, row.color]), plan.ends.map(end => end.id), plan.lanes.map(lane => lane.key)]);
    for (const item of rolling) if (item.state !== 'wait') drop(item.marble);
    rolling = rolling.filter(item => item.state === 'wait');
    if (shape !== drawn) { build(plan); drawn = shape; fit(); }
    for (const lane of lanes) lane.want = plan.lanes.find(other => other.key === lane.key).open ? 1 : 0;
    const wanted = new Map(plan.waiting.map(item => [item.id, item]));
    rolling = rolling.filter(item => { if (item.state !== 'wait' || (wanted.has(item.id) && wanted.get(item.id).lane === item.lane && wanted.get(item.id).end === item.end && wanted.get(item.id).color === item.color)) return true; drop(item.marble); return false; });
    for (const next of plan.waiting) {
      const item = rolling.find(other => other.id === next.id) || roll(next.id, next.lane, next.end, next.color, next.place);
      item.place = next.place; item.current = next.current;
      if (first || still()) { item.t = stopAt(item); item.v = 0; put(item); }
    }
    if (still()) for (const lane of lanes) lane.open = lane.want;
    first = false; wake();
  }
  // On the tray, where ways meet, the marble with more of its way ahead lets the other one go first.
  const ahead = item => (1 - item.t) * wayOf(item).length;
  const givesWay = item => rolling.some(other => other !== item && other.state === 'through' && other.pause <= 0 && other.marble.position.distanceTo(item.marble.position) < 2.6 * R && ahead(other) < ahead(item));
  const leaving = () => rolling.some(item => item.state === 'through' || item.state === 'back');

  let raf = 0, last = 0, awake = 0;
  // Nobody sees a canvas that is hidden or was replaced by the flat map.
  const seeable = () => !document.hidden && canvas.clientWidth > 0;
  function wake(seconds = .05) { awake = Math.max(awake, seconds); if (!raf && seeable()) { last = performance.now(); raf = requestAnimationFrame(frame); } }
  function frame(now) {
    raf = 0; if (!seeable()) return;
    const passed = Math.max(0, now - last) / 1000, dt = Math.min(passed, .05); last = now; awake -= passed;
    if (step(dt)) awake = Math.max(awake, .05);
    renderer.render(scene, camera); onFrame();
    if (awake > 0) raf = requestAnimationFrame(frame);
  }
  // Reduced motion may be turned on while something moves: then everything is where it belongs at once.
  function rest() {
    for (const item of rolling) if (item.state !== 'wait') drop(item.marble);
    rolling = rolling.filter(item => item.state === 'wait'); for (const item of rolling) { item.t = stopAt(item); item.v = item.hop = 0; }
    for (const lane of lanes) lane.open = lane.want;
    for (const [id, list] of Object.entries(parked)) {
      for (const item of list) if (item.gone) drop(item.marble); else if (!item.still) { item.still = true; item.y = restAt(Math.hypot(item.x, item.z)); lie(item, ends.find(end => end.id === id)); }
      parked[id] = list.filter(item => !item.gone);
    }
  }
  // One step in time. Returns whether anything still moves.
  function step(dt) {
    let busy = false; if (still()) rest();
    if (view && glide(dt)) busy = true;
    for (const lane of lanes) {
      const passing = rolling.some(item => item.lane === lane.key && item.state === 'through' && item.t < wayOf(item).gate + .13);
      const want = passing ? 1 : lane.want;
      if (Math.abs(want - lane.open) > .002) { lane.open += (want - lane.open) * (1 - Math.exp(-dt * 10)); busy = true; } else lane.open = want;
      lane.door.position.y = lane.open * -1.95;  // down into the wall, which leaves a clear way through
    }
    for (const item of [...rolling]) {
      const way = wayOf(item), own = item.marble.userData; let moved = 0;
      if (item.state === 'wait') {
        const left = (stopAt(item) - item.t) * way.length;
        if (Math.abs(left) > .02) { const top = Math.min(5.2, Math.sqrt(Math.abs(left) * 9) + .02); item.v += (top - item.v) * Math.min(1, dt * 8); moved = Math.sign(left) * Math.min(item.v * dt, Math.abs(left)); busy = true; } else item.v = 0;
      } else if (item.state === 'through') {
        if (item.pause > 0) item.pause -= dt; else { item.v = Math.min(givesWay(item) ? 1.4 : 6.8, Math.sqrt(5 + 9 * ahead(item)), item.v + dt * 6); moved = item.v * dt; }
        busy = true;
      } else { item.v = Math.min(6.5, item.v + dt * 7); moved = -item.v * dt; busy = true; }
      item.t += moved / way.length; put(item);
      if (item.hop > 0) { item.hop -= dt; item.marble.position.y += Math.abs(Math.sin(clamp(item.hop / .7) * Math.PI * 2)) * .34; busy = true; }
      const along = way.curve.getTangentAt(clamp(item.t));
      if (moved) own.body.rotateOnWorldAxis(V(along.z, 0, -along.x).normalize(), moved / R);
      const idle = item.state === 'wait' && item.v < .3;
      if (look(item.marble, idle ? toCamera(item.marble.position) : Math.atan2(along.x, along.z) + (item.state === 'back' ? Math.PI : 0), 1 - Math.exp(-dt * 7)) > .02) busy = true;
      if (item.state === 'back' && item.t <= 0) { drop(item.marble); rolling.splice(rolling.indexOf(item), 1); }
      if (item.state === 'through' && item.t >= 1) land(item);
    }
    if (stepDishes(dt)) busy = true;
    for (const agent of agents) if (look(agent.marble, toCamera(agent.marble.position) - .25, 1 - Math.exp(-dt * 3)) > .02) busy = true;
    if (waitingPlan && !leaving()) { apply(waitingPlan); busy = true; }
    return busy;
  }
  // From here on the marble rolls freely in the dish, among the ones that are there.
  function land(item) {
    const list = parked[item.end] ||= [], end = ends.find(other => other.id === item.end), {x, y, z} = item.marble.position;
    rolling.splice(rolling.indexOf(item), 1);
    // The dish holds seven. The oldest makes room.
    const staying = list.filter(other => !other.gone); if (staying.length > 6) staying[0].gone = .001;
    list.push({marble: item.marble, x: x - SERVICE_X, y, z: z - end.z, vx: item.v, vy: 0, vz: [.5, -.7, .3, -.4][list.length % 4], still: false});
    for (const other of list) other.age = 0;
  }
  // One step in time for what lies in the dishes: gravity along the bowl, a little friction, and marbles that bump into each other.
  function stepDishes(dt) {
    let busy = false;
    for (const end of ends) {
      const list = parked[end.id]; if (!list?.length) continue;
      for (const item of [...list]) if (item.gone) {
        item.gone += dt / .35; item.marble.scale.setScalar(Math.max(.001, 1 - item.gone)); busy = true;
        if (item.gone >= 1) { drop(item.marble); list.splice(list.indexOf(item), 1); }
      }
      const all = list.filter(item => !item.gone); if (all.every(item => item.still)) { for (const item of all) if (look(item.marble, toCamera(item.marble.position), 1 - Math.exp(-dt * 3)) > .02) busy = true; continue; }
      busy = true;
      for (const item of all) item.age += dt;
      for (let part = 0, h = dt / 6; part < 6; part++) {
        for (const item of all) {
          if (item.still) continue;
          const far = Math.hypot(item.x, item.z) || .001, nx = item.x / far, nz = item.z / far, slope = (restAt(far + .02) - restAt(Math.max(0, far - .02))) / .04;
          item.vy -= 16 * h; item.y += item.vy * h;
          const floor = restAt(far), on = item.y <= floor + .004;
          if (on) {
            // Down the side of the bowl, and a little towards the middle, so that the next one finds room.
            item.y = floor; const pull = (11 * slope / (1 + slope * slope) + far * Math.max(0, 1.2 - item.age * .5)) * h; item.vx -= nx * pull; item.vz -= nz * pull;
            item.vy = slope * (item.vx * nx + item.vz * nz);
            const speed = Math.hypot(item.vx, item.vz), kept = speed ? Math.max(0, speed * Math.exp(-h * (.75 + Math.max(0, item.age - 2) * 3)) - .3 * h) / speed : 0; item.vx *= kept; item.vz *= kept;
          }
          // The side of the dish turns a fast one back.
          const out = item.vx * nx + item.vz * nz; if (far > 1.55 && out > 0) { item.vx -= nx * out * 1.35; item.vz -= nz * out * 1.35; }
          item.x += item.vx * h; item.z += item.vz * h;
          const speed = Math.hypot(item.vx, item.vz);
          if (speed > .001) item.marble.userData.body.rotateOnWorldAxis(V(item.vz / speed, 0, -item.vx / speed), speed * h / R);
          item.slow = on && speed < .05 ? (item.slow || 0) + h : 0; if ((item.slow > .2 && slope < .2) || item.age > 5) { item.still = true; item.vx = item.vz = item.vy = 0; }
        }
        for (let i = 0; i < all.length; i++) for (let j = i + 1; j < all.length; j++) {
          const a = all[i], b = all[j]; if (a.still && b.still) continue;
          const dx = b.x - a.x, dz = b.z - a.z || .001, apart = Math.hypot(dx, dz); if (apart >= 2 * R) continue;
          const nx = dx / apart, nz = dz / apart, push = Math.min((2 * R - apart) / 2, 3 * h), hit = (a.vx - b.vx) * nx + (a.vz - b.vz) * nz;
          a.x -= nx * push; a.z -= nz * push; b.x += nx * push; b.z += nz * push;
          if (hit > 0) { const share = hit * .72; a.vx -= nx * share; a.vz -= nz * share; b.vx += nx * share; b.vz += nz * share; }
          if (hit > .04) for (const item of [a, b]) { item.still = false; item.slow = 0; }
        }
        // None is pushed out over the edge.
        for (const item of all) { const far = Math.hypot(item.x, item.z), most = item.inside ? 1.6 : 1.95; if (far < 1.5) item.inside = true; if (far > most) { item.x *= most / far; item.z *= most / far; } }
      }
      for (const item of all) { lie(item, end); look(item.marble, toCamera(item.marble.position), 1 - Math.exp(-dt * 3)); }
    }
    return busy;
  }

  // The camera: how far away it is (as a logarithm, so that zooming looks even) and how far the picture is shifted.
  let width = 1, height = 1, box = null, view = null, goal = null, speed = {far: 0, x: 0, y: 0};
  const CENTER = V(.8, .7, .5), SIDE = Math.atan2(-.86, 1), HEIGHT = Math.atan2(1.02, Math.hypot(.86, 1));
  // What the operator added by hand: a turn, a tilt, a zoom (as a logarithm) and a shift in pixels.
  const HOME = {turn: 0, tilt: 0, zoom: 0, x: 0, y: 0}, hand = {...HOME}, handSpeed = {...HOME}; let handGoal = {...HOME};
  function size(w, h, next) {
    const resized = w !== width || h !== height; width = w; height = h;
    if (resized) { renderer.setPixelRatio(Math.min(devicePixelRatio, 2)); renderer.setSize(w, h, false); }
    if (resized || JSON.stringify(next) !== JSON.stringify(box)) { box = next; fit(resized); }
    wake();
  }
  function aim({far, x, y}, own = hand) {
    const side = SIDE + own.turn, tilt = HEIGHT + own.tilt, distance = Math.exp(far - own.zoom);
    camera.aspect = width / height; camera.position.set(Math.sin(side) * Math.cos(tilt), Math.sin(tilt), Math.cos(side) * Math.cos(tilt)).multiplyScalar(distance).add(CENTER); camera.lookAt(CENTER);
    camera.setViewOffset(width, height, x - own.x, y - own.y, width, height); camera.updateMatrixWorld();
  }
  // Finds the nearest place from which everything is inside the box, and the shift that puts it in the middle. Then glides there.
  function fit(now = false) {
    if (!box || !extent.length) return;
    const look = far => {
      aim({far, x: 0, y: 0}, HOME); const all = extent.map(point => point.clone().project(camera)), x = all.map(at => at.x), y = all.map(at => at.y);
      return [Math.min(...x), Math.max(...x), Math.min(...y), Math.max(...y)];
    };
    let near = Math.log(22), far = Math.log(600);
    for (let i = 0; i < 26; i++) {
      const middle = (near + far) / 2, [x0, x1, y0, y1] = look(middle);
      if ((x1 - x0) / 2 <= box.w / width && (y1 - y0) / 2 <= box.h / height) far = middle; else near = middle;
    }
    const [x0, x1, y0, y1] = look(far);
    goal = {far, x: (x0 + x1) / 4 * width + width / 2 - (box.x + box.w / 2), y: -(y0 + y1) / 4 * height + height / 2 - (box.y + box.h / 2)};
    if (now || !view || still()) { view = {...goal}; speed = {far: 0, x: 0, y: 0}; }
    aim(view);
  }
  // A spring without a bounce: it starts and ends gently, and keeps its speed when the goal changes on the way.
  function spring(now, goal, speed, k, dt) {
    const fade = Math.exp(-k * dt); let moving = false;
    for (const key in now) {
      const off = now[key] - goal[key], push = speed[key] + k * off; if (!off && !speed[key]) continue;
      now[key] = goal[key] + (off + push * dt) * fade; speed[key] = (speed[key] - push * k * dt) * fade; moving = true;
      const least = key === 'x' || key === 'y' ? .05 : .0002; if (Math.abs(now[key] - goal[key]) < least && Math.abs(speed[key]) < least * k) { now[key] = goal[key]; speed[key] = 0; }
    }
    return moving;
  }
  function glide(dt) {
    if (still()) {  // turned on while it was moving
      const left = [[view, goal], [hand, handGoal]].some(([now, then]) => Object.keys(now).some(key => now[key] !== then[key]));
      Object.assign(view, goal); Object.assign(hand, handGoal); speed = {far: 0, x: 0, y: 0}; Object.assign(handSpeed, HOME); if (left) aim(view);
      return left;
    }
    const moving = [spring(view, goal, speed, 9, dt), spring(hand, handGoal, handSpeed, handGoal.turn || handGoal.tilt || handGoal.zoom ? 24 : 9, dt)].some(Boolean);
    if (moving) aim(view);
    return moving;
  }
  function byHand(next) {
    const most = Math.max(width, height) * Math.exp(next.zoom) * .6;
    handGoal = {turn: next.turn, tilt: clamp(next.tilt, .3 - HEIGHT, 1.4 - HEIGHT), zoom: clamp(next.zoom, -.5, 1.8), x: clamp(next.x, -most, most), y: clamp(next.y, -most, most)};
    if (still() && view) { Object.assign(hand, handGoal); Object.assign(handSpeed, HOME); aim(view); }
    wake();
  }
  // Brings what is at this point nearer, and keeps it at this point.
  function zoomAt(amount, px, py) {
    if (!goal) return;
    const zoom = clamp(handGoal.zoom + amount, -.5, 1.8), grow = Math.exp(zoom - handGoal.zoom), cx = width / 2 - goal.x, cy = height / 2 - goal.y;
    byHand({...handGoal, zoom, x: px - cx - (px - cx - handGoal.x) * grow, y: py - cy - (py - cy - handGoal.y) * grow});
  }
  // A place beside something, as seen from where the camera is now.
  function beside(x, y, z, away) { const right = V(1, 0, 0).applyQuaternion(camera.quaternion); return project(x + right.x * away, y, z + right.z * away); }
  function project(x, y, z) { const at = V(x, y, z).project(camera); return [(at.x + 1) / 2 * width, (1 - at.y) / 2 * height]; }

  function theme(night) {
    dark = night; M.ground.color.set(dark ? '#232750' : '#6fb4ee'); M.body.color.set(dark ? '#777fae' : '#ffffff'); shell.color.copy(M.body.color);
    M.door.color.set(dark ? '#ffb648' : '#1b1d3a'); M.door.emissive.set(dark ? '#ff8a1f' : '#000'); M.door.emissiveIntensity = dark ? .35 : 0;
    scene.background = new T.Color(dark ? '#12153a' : '#7cbcf2'); sun.intensity = dark ? 1 : 2.5; sun.color.set(dark ? '#8fa2ff' : '#fff8ec');
    scene.environmentIntensity = dark ? .24 : .5; renderer.toneMappingExposure = dark ? 1.2 : 1;
    for (const item of built) if (item.isLight) item.intensity = dark ? 26 : 0;
    wake();
  }
  theme(dark);
  // Now and then the marble whose request is open hops, as long as it waits.
  const hopping = setInterval(() => { const item = rolling.find(other => other.current && other.state === 'wait' && !other.v); if (item && !still() && seeable()) { item.hop = .7; wake(); } }, 6000);
  const seen = () => wake(); document.addEventListener('visibilitychange', seen);
  canvas.addEventListener('webglcontextlost', () => { clearInterval(hopping); document.removeEventListener('visibilitychange', seen); cancelAnimationFrame(raf); raf = -1; onLost(); });

  return {
    size, theme, wake, zoomAt,
    turnBy(x, y) { byHand({...handGoal, turn: handGoal.turn - x * .006, tilt: handGoal.tilt + y * .005}); },
    moveBy(x, y) { byHand({...handGoal, x: handGoal.x + x, y: handGoal.y + y}); },
    // Turned all the way round, it goes back the short way.
    home() { const round = Math.round(hand.turn / (2 * Math.PI)) * 2 * Math.PI; hand.turn -= round; byHand(HOME); },
    get away() { return Object.values(handGoal).some(value => Math.abs(value) > .001); },
    // Access that changed is shown at once. Anything else waits until what is moving has arrived.
    set(plan, now) { if (leaving() && !now) waitingPlan = plan; else apply(plan); },
    answer(id, approved) { const item = rolling.find(other => other.id === id); if (item) { item.state = approved ? 'through' : 'back'; item.v = 0; item.pause = approved ? .35 : 0; item.hop = approved ? 0 : .35; wake(); } },
    use(key, end, color) { const item = roll(null, key, end, color); item.state = 'through'; wake(); },
    get moving() { return leaving(); },
    // A name stands beside its tower, and moves to above its marble as the gate is turned. Also returns how much of its width is to the left.
    agentAt: id => {
      const item = agents.find(other => other.id === id); if (!item) return item;
      const side = beside(AGENT_X - .35, 1.05, item.z, -1.75 - item.wide * 1.25), above = project(AGENT_X - .35, 4.9, item.z), share = clamp((Math.abs(Math.sin(hand.turn / 2)) - .05) * 6);
      return [side[0] + (above[0] - side[0]) * share, side[1] + (above[1] - side[1]) * share, 100 - 50 * share];
    },
    serviceAt: id => { const item = ends.find(other => other.id === id); return item && beside(SERVICE_X, .45, item.z, 2.3); },
    doorAt: key => { const item = lanes.find(other => other.key === key); return item && project(-.55, 3.95, item.z); },
  };
}

// Soft light from a few bright panels in a room, for the reflections.
function studio(renderer) {
  const room = new T.Scene(), box = new T.BoxGeometry(), made = [];
  const panel = (color, strength, [x, y, z], [w, h, d], side = T.FrontSide) => {
    const own = new T.MeshBasicMaterial({color: new T.Color(color).multiplyScalar(strength), side}), item = new T.Mesh(box, own);
    item.position.set(x, y, z); item.scale.set(w, h, d); room.add(item); made.push(own);
  };
  panel('#ffffff', .55, [0, 6, 0], [30, 24, 30], T.BackSide);
  panel('#ffffff', 16, [0, 17, 0], [9, .2, 9]); panel('#ffffff', 11, [-14, 8, 2], [.2, 7, 7]); panel('#ffffff', 11, [14, 9, -3], [.2, 8, 6]);
  panel('#ffffff', 9, [3, 8, 14], [7, 6, .2]); panel('#ffffff', 9, [-4, 8, -14], [6, 7, .2]);
  const maker = new T.PMREMGenerator(renderer), texture = maker.fromScene(room, .04).texture;
  maker.dispose(); box.dispose(); made.forEach(own => own.dispose());
  return texture;
}
