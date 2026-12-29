// What agents can do, in the words the app uses everywhere. The names on the left are the ones in the policy file.
export const SERVICES = {
  __proto__: null,
  gmail: {label: 'Gmail', actions: {'gmail:read': 'Read and search email', 'gmail:draft': 'Create and open drafts', 'gmail:send': 'Send email'}},
  github: {label: 'GitHub', actions: {'github:read': 'Read repositories, files, issues and pull requests', 'github:write': 'Create issues and comments'}},
  calendar: {label: 'Google Calendar', actions: {'calendar:read': 'See calendars, events and free time', 'calendar:write': 'Create events'}},
};
// For a list of several, where the service must be part of the words.
export const SHORT = {
  __proto__: null,
  'gmail:read': 'read Gmail', 'gmail:draft': 'work on Gmail drafts', 'gmail:send': 'send email', 'github:read': 'read GitHub',
  'github:write': 'post on GitHub', 'calendar:read': 'see your calendar', 'calendar:write': 'add calendar events',
};
export const ALWAYS_ASKS = new Set(['gmail:send', 'github:write', 'calendar:write']);  // the broker refuses any other setting
export const CHOICES = {deny: 'Never', ask: 'Ask me', allow: 'Allow'};
export const inFull = resource => {
  const service = SERVICES[resource.split(':')[0]];
  return service?.actions[resource] ? `${service.label}: ${service.actions[resource]}` : resource;
};
