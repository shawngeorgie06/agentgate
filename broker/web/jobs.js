import {node, shown} from './message.js';

const SAYS = {working: 'is working on it', done: 'says it is done', stuck: 'says it is stuck'};
const FOUND = {ok: 'Confirmed', problem: 'Look at this', unknown: 'Not confirmed'};
const ASKED = {'gmail.send_draft': 'Send an email', 'github.create_issue': 'Create a GitHub issue', 'github.create_comment': 'Comment on GitHub',
  'calendar.create_event': 'Add a calendar event', 'calendar.change_event': 'Change a calendar event', 'calendar.cancel_event': 'Cancel a calendar event',
  'calendar.answer_invitation': 'Answer an invitation'};
const ENDED = {waiting: ['Waiting', 'Answer it in Approvals.'], done: ['Done', ''], refused: ['Refused', ''], expired: ['No answer in time', 'Nothing was sent.'],
  failed: ['Did not work', ''], uncertain: ['Uncertain', ''], stopped: ['Ended', 'AgentGate stopped before this had a result. Look in Activity if you had approved it.']};
const when = value => new Date(value).toLocaleString(undefined, {weekday: 'short', month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit'});

const loads = new WeakMap();

// A title an agent wrote, so that it cannot pass for the app's own words.
const quoted = title => `“${shown(title)}”`;
// An agent's own words, always marked as its words.
function said(label, text) {
  const box = node('div', undefined, 'said');
  box.append(node('div', label, 'detail-label'), node('p', shown(text)));
  return box;
}

export async function renderJobs(container, api, {notice, colorOf}) {
  const post = (action, data) => api(action, {method: 'POST', body: JSON.stringify(data)});
  const load = () => renderJobs(container, api, {notice, colorOf});
  const heading = node('div', undefined, 'section-heading'), refresh = node('button', 'Refresh');
  refresh.type = 'button'; refresh.addEventListener('click', () => load().catch(e => notice(e.message, true)));
  heading.append(node('h2', 'Jobs'), refresh);
  const turn = (loads.get(container) || 0) + 1; loads.set(container, turn);
  let jobs, projects, texted;
  try { ({jobs, projects, texted} = await api('jobs')); }
  catch (e) { if (loads.get(container) === turn) throw e; }
  if (loads.get(container) !== turn) return;  // a later load has the newer list, or its own error
  // What the owner has typed but not saved outlives a reload of the list.
  const typed = new Map([...container.querySelectorAll('textarea')].map(field => [field.dataset.question, field.value]));
  const newProject = container.querySelector('.job-projects input')?.value || '', wasOpen = container.querySelector('.job-projects:has(.job-project)')?.open;
  container.replaceChildren(heading, node('p', 'Work you handed to an agent. It reports here, leaves its questions for you, and AgentGate looks up the pull requests it names.', 'hint'));
  if (!jobs.length) {
    container.append(node('div', 'No jobs yet. Text one to AgentGate, or tell an agent: “Report this job to AgentGate with jobs.start, jobs.ask and jobs.finish.”', 'empty'), projectList());
    return;
  }
  // What needs the owner comes first.
  const open = job => job.questions.filter(question => question.answer === null);
  const waiting = jobs.flatMap(job => open(job).map(question => ({job, question})));
  if (waiting.length) {
    const section = node('section', undefined, 'job-questions');
    section.append(node('h3', waiting.length === 1 ? '1 question for you' : `${waiting.length} questions for you`));
    for (const {job, question} of waiting) section.append(questionCard(job, question));
    container.append(section);
  }
  for (const job of jobs) container.append(jobCard(job));
  container.append(projectList());

  // Which projects a text may start work on. Claude Code is started for no other.
  function projectList() {
    const section = node('details', undefined, 'job-projects'), form = node('form'), label = node('label', 'Add a project'), field = node('input');
    section.open = !projects.length || Boolean(newProject || wasOpen);
    section.append(node('summary', projects.length ? `Projects you can text about (${projects.length})` : 'Projects you can text about'),
      node('p', 'Text yourself “fix the search in Room Finder” and AgentGate asks before it starts. Claude Code then works on a copy, with your Claude subscription, and you get one pull request. It cannot merge.', 'hint'));
    for (const repo of projects) {
      const line = node('div', undefined, 'job-project'), remove = node('button', 'Remove', 'quiet');
      remove.type = 'button'; remove.setAttribute('aria-label', `Remove ${repo}`);
      remove.addEventListener('click', () => change(remove, 'job-project-remove', {repo}, 'Removed. If a job for it was going, it was stopped.'));
      line.append(node('span', repo), remove); section.append(line);
    }
    field.placeholder = 'owner/name'; field.required = true; field.maxLength = 200; field.autocapitalize = 'none'; field.spellcheck = false; field.value = newProject;
    const add = node('button', 'Add'); label.append(field); form.append(label, add); section.append(form);
    form.addEventListener('submit', event => { event.preventDefault(); const repo = field.value; change(add, 'job-project-add', {repo}, 'Added.', () => clear(repo, !projects.length)); });
    return section;
  }
  // The form may have been drawn again since, and something else typed in it.
  function clear(repo, first) {
    const now = container.querySelector('.job-projects input');
    if (now?.value !== repo) return;
    now.value = '';
    // The list folds away once it has a project, also when a refresh has shown that one already.
    if (first) container.querySelector('.job-projects:has(.job-project)')?.removeAttribute('open');
  }
  async function change(button, action, data, done, saved) {
    button.disabled = true;
    try { await post(action, data); saved?.(); await load(); notice(done); return true; }
    catch (e) { notice(e.message, true); button.disabled = false; return false; }
  }

  function questionCard(job, question) {
    const card = node('article', undefined, 'card'), form = node('form'), label = node('label', 'Your answer'), field = node('textarea');
    const who = node('p', undefined, 'asker');
    who.append(node('b', job.agent, 'agent-' + colorOf(job.agent)), ' asks about ', node('b', quoted(job.title)));
    field.required = true; field.maxLength = 1000; field.rows = 2; label.append(field);
    field.dataset.question = question.id; field.value = typed.get(question.id) || '';
    const actions = node('div', undefined, 'actions'), send = node('button', 'Save answer', 'primary');
    const asked = said('It asks', question.text); asked.lastChild.className = 'question'; card.append(who, asked);
    if (question.suggestion) {
      card.append(said('It suggests', question.suggestion));
      const agree = node('button', 'Agree with its suggestion'); agree.type = 'button';
      agree.addEventListener('click', () => answer('Yes, do what you suggested.')); actions.append(agree);
    }
    async function answer(text) {
      actions.querySelectorAll('button').forEach(button => { button.disabled = true; });
      try { await post('job-answer', {question_id: question.id, answer: text}); await load(); notice('Saved. The agent sees it the next time it looks.'); }
      catch (e) { notice(e.message, true); actions.querySelectorAll('button').forEach(button => { button.disabled = false; }); }
    }
    actions.append(send); form.append(label, actions); card.append(form);
    form.addEventListener('submit', event => { event.preventDefault(); answer(field.value); });
    return card;
  }

  function jobCard(job) {
    const card = node('article', undefined, 'card job'), head = node('div', undefined, 'card-head');
    head.append(node('h3', quoted(job.title)), node('time', when(job.finished_at || job.started_at)));
    const who = node('p', undefined, 'asker');
    who.append(node('b', job.agent, 'agent-' + colorOf(job.agent)), ' ' + SAYS[job.status]);
    card.append(head, who);
    if (job.goal) card.append(said(job.agent === 'Claude Code' ? 'What you asked for' : 'What it was asked to do, in its words', job.goal));
    job.results.forEach((result, at) => {
      const item = node('div', undefined, 'job-result'), check = job.checks?.[at];
      item.append(node('p', shown(result.text)));
      if (result.pull_request) {
        const link = node('a', result.pull_request.replace('https://github.com/', '')); link.href = result.pull_request; link.target = '_blank'; link.rel = 'noreferrer';
        item.append(link);
      }
      const found = node('p', undefined, 'found');
      if (check) found.append(node('b', FOUND[check.verdict], 'found-' + check.verdict), ' ' + check.text);
      else found.append(node('b', result.pull_request ? 'Checking…' : 'Its word only'), result.pull_request ? '' : ' There is nothing here AgentGate can look up.');
      item.append(found); card.append(item);
    });
    for (const request of job.requests) {
      const [state, more] = ENDED[request.status], line = node('p', undefined, 'asked-for');
      line.append(ASKED[request.tool] || request.tool, ': ', node('b', state, 'asked-' + request.status), more || ['failed', 'uncertain'].includes(request.status) ? ' ' + (more || shown(request.result?.reason || '')) : '');
      card.append(line);
    }
    if (job.status !== 'working' && job.not_checked) card.append(said('It did not check', job.not_checked));
    for (const question of job.questions.filter(item => item.answer !== null)) {
      card.append(said('It asked', question.text), said('You answered', question.answer));
    }
    if (texted.includes(job.id)) {
      const stop = node('button', 'Stop this job', 'quiet'); stop.type = 'button';
      stop.addEventListener('click', () => change(stop, 'job-stop', {job_id: job.id}, 'Stopped.'));
      card.append(stop);
      return card;
    }
    const remove = node('button', 'Remove from this list', 'quiet'); remove.type = 'button';
    remove.addEventListener('click', async () => {
      remove.disabled = true;
      try { await post('job-remove', {job_id: job.id}); await load(); notice('Removed from the list. This does not stop the agent.' + (job.requests.some(item => item.status === 'waiting') ? ' What it was still asking for is refused.' : '')); }
      catch (e) { notice(e.message, true); remove.disabled = false; }
    });
    card.append(remove);
    return card;
  }
}
