// What agents can do, in the words the app uses everywhere. The names on the left are the ones in the policy file.
export const SERVICES = {
  __proto__: null,
  gmail: {label: 'Gmail', actions: {'gmail:read': 'Read and search email', 'gmail:draft': 'Create and open drafts', 'gmail:send': 'Send email'}},
  github: {label: 'GitHub', actions: {'github:read': 'Read repositories, files, issues and pull requests', 'github:write': 'Create issues and comments'}},
  calendar: {label: 'Google Calendar', actions: {'calendar:read': 'See calendars, events and free time', 'calendar:write': 'Add, change and cancel events, invite guests, and answer invitations'}},
};
// "gmail.work:read" is "gmail:read" for the account the owner called "work". Agents name keys freely, so any other name stays whole.
const NAMED = /^(gmail|github|calendar)\.([a-z0-9](?:[a-z0-9-]{0,28}[a-z0-9])?):([a-z]+)$/;
export function parse(resource) {
  const [, service, account, operation] = resource.match(NAMED) || [], base = `${service}:${operation}`;
  if (service && account !== 'main' && SERVICES[service].actions[base]) return {base, service, account};
  const plain = resource.split(':')[0];
  return {base: resource, service: SERVICES[plain]?.actions[resource] ? plain : null, account: ''};
}
export const serviceLabel = (service, account) => (SERVICES[service]?.label || service) + (account ? ` (${account})` : '');
export const actionOf = resource => { const {base, service} = parse(resource); return service ? SERVICES[service].actions[base] : resource; };
// For a list of several, where the service must be part of the words.
const SHORT = {
  __proto__: null,
  'gmail:read': 'read Gmail', 'gmail:draft': 'work on Gmail drafts', 'gmail:send': 'send email', 'github:read': 'read GitHub',
  'github:write': 'post on GitHub', 'calendar:read': 'see your calendar', 'calendar:write': 'change your calendar',
};
export const inShort = resource => { const {base, account} = parse(resource); return SHORT[base] + (account ? ` (${account})` : ''); };
const ALWAYS_ASKS = new Set(['gmail:send', 'github:write', 'calendar:write']);  // the broker refuses any other setting
export const alwaysAsks = resource => ALWAYS_ASKS.has(parse(resource).base);
export const CHOICES = {deny: 'Never', ask: 'Ask me', allow: 'Allow'};
// An agent writes the name of a key it asks for. In quotes, it cannot pass for the app's own words.
export const quoted = name => `“${name}”`;
export const inFull = resource => {
  const {service, account} = parse(resource);
  return service ? `${serviceLabel(service, account)}: ${actionOf(resource)}` : quoted(resource);
};

// The activity list.
export const OUTCOMES = {__proto__: null, approved: 'Allowed', denied: 'Refused', escalated: 'Asked you', expired: 'No answer in time', completed: 'Done', failed: 'Failed', uncertain: 'Not certain'};
export const toCheck = resource => { const {service, account} = parse(resource); return `It may have worked. Look in ${service ? serviceLabel(service, account) : 'the service'} before trying again.`; };
const OPERATOR = {
  __proto__: null,
  'agent:register': 'Added an agent', 'agent:reissue': 'Made a new sign-in file', 'agent:revoke': 'Removed an agent', 'permissions:update': 'Changed permissions',
  'mode:auto': 'Agents follow your saved permissions', 'mode:manual': 'Agents ask you every time', 'api-key:all': 'Changed who may receive API keys',
  'temporary-access': 'Changed temporary access',
  'connection:gmail': 'Gmail connection', 'connection:github': 'GitHub connection', 'connection:calendar': 'Google Calendar connection',
  'imessage:approvals-enable': 'Turned on approving by text', 'imessage:approvals-disable': 'Turned off approving by text',
  'imessage:summaries-enable': 'Turned on job and morning texts', 'imessage:summaries-disable': 'Turned off job and morning texts',
  'job:answer': 'Answered a question about a job', 'job:remove': 'Removed a job from the list',
};
// Agents name what they ask for freely, so only the operator's own changes are put in these words.
function ownChange(resource) {
  const [, service, account] = resource.match(/^connection:(gmail|github|calendar)\.([a-z0-9-]+)$/) || [];
  return service ? `${serviceLabel(service, account)} connection` : OPERATOR[resource];
}
export const happened = (agent, resource) => (agent === 'operator' && ownChange(resource)) || (resource.startsWith('policy.add:') ? `New rule: ${resource.slice(11)}` : inFull(resource));
