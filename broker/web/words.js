// What agents can do, in the words the app uses everywhere. The names on the left are the ones in the policy file.
export const SERVICES = {
  __proto__: null,
  gmail: {label: 'Gmail', actions: {'gmail:read': 'Read and search email', 'gmail:draft': 'Create and open drafts', 'gmail:send': 'Send email'}},
  github: {label: 'GitHub', actions: {'github:read': 'Read repositories, files, issues and pull requests', 'github:write': 'Create issues and comments'}},
  calendar: {label: 'Google Calendar', actions: {'calendar:read': 'See calendars, events and free time', 'calendar:write': 'Add, change and cancel events'}},
};
// For a list of several, where the service must be part of the words.
export const SHORT = {
  __proto__: null,
  'gmail:read': 'read Gmail', 'gmail:draft': 'work on Gmail drafts', 'gmail:send': 'send email', 'github:read': 'read GitHub',
  'github:write': 'post on GitHub', 'calendar:read': 'see your calendar', 'calendar:write': 'change your calendar',
};
export const ALWAYS_ASKS = new Set(['gmail:send', 'github:write', 'calendar:write']);  // the broker refuses any other setting
export const CHOICES = {deny: 'Never', ask: 'Ask me', allow: 'Allow'};
export const inFull = resource => {
  const service = SERVICES[resource.split(':')[0]];
  return service?.actions[resource] ? `${service.label}: ${service.actions[resource]}` : resource;
};

// The activity list.
export const OUTCOMES = {__proto__: null, approved: 'Allowed', denied: 'Refused', escalated: 'Asked you', expired: 'No answer in time', completed: 'Done', failed: 'Failed'};
const OPERATOR = {
  __proto__: null,
  'agent:register': 'Added an agent', 'agent:reissue': 'Made a new sign-in file', 'agent:revoke': 'Removed an agent', 'permissions:update': 'Changed permissions',
  'mode:auto': 'Agents follow your saved permissions', 'mode:manual': 'Agents ask you every time', 'api-key:all': 'Changed who may receive API keys',
  'connection:gmail': 'Gmail connection', 'connection:github': 'GitHub connection', 'connection:calendar': 'Google Calendar connection',
  'imessage:approvals-enable': 'Turned on approving by text', 'imessage:approvals-disable': 'Turned off approving by text',
};
// Agents name what they ask for freely, so only the operator's own changes are put in these words.
export const happened = (agent, resource) => (agent === 'operator' && OPERATOR[resource]) || (resource.startsWith('policy.add:') ? `New rule: ${resource.slice(11)}` : inFull(resource));
