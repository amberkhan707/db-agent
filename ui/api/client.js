// This public config comes from the standalone UI server. The browser never receives DB or IFM secrets.
const settings = fetch('/ui/config.json', { cache: 'no-store' }).then(r => r.json());
export const offline = 'The agent is offline. Reconnect when the backend is running.';
let selected;

// The selector guards against a tab switching the shared cookies before a send or delete.
export function expectChat(id) { selected = id; }

export async function request(path, method = 'GET', value) {
  const current = selected;
  const { api_port: port } = await settings;
  if (!Number.isInteger(port) || !path.startsWith('/api/')) throw new Error('Check the local API configuration.');
  const url = new URL(path, window.location.origin);
  url.port = port;
  const options = {
    method, credentials: 'include', cache: 'no-store', redirect: 'error',
    signal: AbortSignal.timeout(25000), headers: { 'X-DB-Agent': '1' },
  };
  if (current !== undefined && path !== '/api/health') options.headers['X-DB-Chat'] = current || 'none';
  if (value !== undefined) {
    options.headers['Content-Type'] = 'application/json';
    options.body = JSON.stringify(value);
  }
  let response;
  try { response = await fetch(url, options); }
  catch { throw Object.assign(new Error(offline), { status: 0 }); }
  if (!response.ok) {
    const data = await response.json().catch(() => ({}));
    const message = typeof data.detail === 'string' ? data.detail : 'The request failed. Please try again.';
    throw Object.assign(new Error(message), { status: response.status });
  }
  return path.endsWith('/csv') ? response.blob() : response.json();
}

// Chat endpoints and URL encoding live here. The page owns interaction state and polling.
const queryPath = id => '/api/queries/' + encodeURIComponent(id);
export const chatApi = {
  health: () => request('/api/health'),
  conversation: () => request('/api/conversation'),
  sessions: () => request('/api/sessions'),
  newSession: () => request('/api/session', 'POST'),
  resume: () => request('/api/session/resume', 'POST'),
  clear: () => request('/api/session', 'DELETE'),
  select: id => request('/api/sessions/' + encodeURIComponent(id) + '/select', 'POST'),
  submit: (question, replyTo) => request('/api/queries', 'POST', {question, reply_to: replyTo}),
  status: id => request(queryPath(id)),
  cancel: id => request(queryPath(id) + '/cancel', 'POST'),
};

export const viewPage = (id, options) => request('/api/results/' + encodeURIComponent(id) + '/page', 'POST', options);

export async function downloadCSV(id) {
  const data = await request('/api/results/' + encodeURIComponent(id) + '/csv');
  const link = document.createElement('a');
  link.href = URL.createObjectURL(data);
  link.download = 'historian.csv';
  document.body.append(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(link.href), 30000);
}
