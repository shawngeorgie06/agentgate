// Shows an email: in the inbox, in drafts, and in full before a send is approved.
export function node(tag, text, cls) { const n = document.createElement(tag); if (text !== undefined) n.textContent = text; if (cls) n.className = cls; return n; }
export function detail(target, label, value) { target.append(node('div', label, 'detail-label'), node('div', Array.isArray(value) ? value.join(', ') : (value || '—'), 'detail-value')); }
// Characters that draw nothing or reorder the text around them would hide what is being approved, so name them.
// A typed "[U+200B]" has its own bracket named, so it cannot pass for a hidden character.
const HIDDEN = /[\p{Cc}\p{Cf}\p{Zl}\p{Zp}\p{Default_Ignorable_Code_Point}\u2800]|\[(?=U\+[0-9A-F]{4,6}\])/gu;
const inEmoji = (text, at) => /\p{Extended_Pictographic}$/u.test(text.slice(Math.max(0, at - 2), at)) || /^[0-9#*]\uFE0F\u20E3/.test(text.slice(at - 1, at + 2));
export function shown(value) {
  if (Array.isArray(value)) return value.map(shown);
  if (typeof value !== 'string') return value;
  return value.replaceAll('\r\n', '\n').replace(HIDDEN, (ch, at, text) =>
    ch === '\n' || ch === '\t' || (ch === '\uFE0F' && inEmoji(text, at)) ? ch : `[U+${ch.codePointAt(0).toString(16).toUpperCase().padStart(4, '0')}]`);
}
function bodyText(message) {
  const parts = message.parts || [];
  const plain = parts.filter(p => p.type === 'text/plain').map(p => p.content).join('\n');
  return plain || (parts.length ? 'HTML content (shown as source for safe review):\n\n' + parts.map(p => p.content).join('\n') : 'No text body.');
}
const headerList = headers => node('pre', headers.map(([name, value]) => shown(name + ': ' + value)).join('\n'), 'request-details');
export function preview(target, message, review = false) {
  const text = review ? shown : value => value;
  detail(target, 'To', text(message.to)); if (message.cc?.length) detail(target, 'Cc', text(message.cc)); if (message.bcc?.length) detail(target, 'Bcc', text(message.bcc)); if (message.reply_to?.length) detail(target, 'Replies go to', text(message.reply_to));
  target.append(node('pre', text(bodyText(message)), 'email-body'));
  if (review && (message.parts || []).some(p => p.type === 'text/plain')) {
    for (const part of message.parts || []) {
      if (part.type !== 'text/plain') { detail(target, 'Additional version · ' + text(part.type), 'Shown as source for safe review'); target.append(node('pre', text(part.content), 'email-body')); }
    }
  }
  if (message.attachments?.length) detail(target, 'Attachments', message.attachments.map(a => text((a.filename || 'Unnamed') + ' · ' + a.type)).join('\n'));
  if (review && message.headers?.length) { detail(target, 'All headers', 'Exactly as written in this message'); target.append(headerList(message.headers)); }
  if (review) for (const headers of message.forwarded || []) { detail(target, 'Forwarded message headers', 'From a message inside this one, exactly as written'); target.append(headerList(headers)); }
  if (review) for (const extra of message.outside || []) { detail(target, 'Text outside the message parts', 'Most mail apps hide this, but it is sent'); target.append(node('pre', text(extra), 'email-body')); }
}
