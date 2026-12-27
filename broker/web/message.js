// Shows an email: in the inbox, in drafts, and in full before a send is approved.
export function node(tag, text, cls) { const n = document.createElement(tag); if (text !== undefined) n.textContent = text; if (cls) n.className = cls; return n; }
export function detail(target, label, value) { target.append(node('div', label, 'detail-label'), node('div', Array.isArray(value) ? value.join(', ') : (value || '—'), 'detail-value')); }
function bodyText(message) {
  const parts = message.parts || [];
  const plain = parts.filter(p => p.type === 'text/plain').map(p => p.content).join('\n');
  return plain || (parts.length ? 'HTML content (shown as source for safe review):\n\n' + parts.map(p => p.content).join('\n') : 'No text body.');
}
const headerList = headers => node('pre', headers.map(([name, value]) => name + ': ' + value).join('\n'), 'request-details');
export function preview(target, message, review = false) {
  detail(target, 'To', message.to); if (message.cc?.length) detail(target, 'Cc', message.cc); if (message.bcc?.length) detail(target, 'Bcc', message.bcc); if (message.reply_to?.length) detail(target, 'Replies go to', message.reply_to);
  target.append(node('pre', bodyText(message), 'email-body'));
  if (review && (message.parts || []).some(p => p.type === 'text/plain')) {
    for (const part of message.parts || []) {
      if (part.type !== 'text/plain') { detail(target, 'Additional version · ' + part.type, 'Shown as source for safe review'); target.append(node('pre', part.content, 'email-body')); }
    }
  }
  if (message.attachments?.length) detail(target, 'Attachments', message.attachments.map(a => (a.filename || 'Unnamed') + ' · ' + a.type).join('\n'));
  if (review && message.headers?.length) { detail(target, 'All headers', 'Exactly as written in this message'); target.append(headerList(message.headers)); }
  if (review) for (const headers of message.forwarded || []) { detail(target, 'Forwarded message headers', 'From a message inside this one, exactly as written'); target.append(headerList(headers)); }
  if (review) for (const text of message.outside || []) { detail(target, 'Text outside the message parts', 'Most mail apps hide this, but it is sent'); target.append(node('pre', text, 'email-body')); }
}
