import { loadBranding } from '../components/header.js';
import { conversationTurn } from '../components/conversation.js';
import { closeDrawer, renderChats, setChatControls, showHistory } from '../components/sidebar.js';
import { chatApi, expectChat } from '../api/client.js';

const byId = id => document.getElementById(id);
const form = byId('question-form'), input = byId('question'), send = byId('send'), stop = byId('stop');
const conversation = byId('conversation'), status = byId('workspace-status');
const landing = byId('landing'), lock = byId('locked'), resume = byId('resume');
const start = byId('new-chat'), clear = byId('clear-chat'), confirm = byId('confirm-clear');
const alertBox = byId('page-error'), reconnect = byId('reconnect');
const placeholder = input.placeholder;
const turns = [];
const channel = new BroadcastChannel('historian-workspace');
let connected = false, hasSession = false, busy = false, active = null;
let epoch = 0, pollTimer, idleTimer, deadline = 0, stopping = false;
let idleSeconds = 900;
let memory = false, followups = false;
let pending = null;

function draw() {
  const interactive = connected && !busy;
  input.disabled = !interactive || !!active || !lock.hidden;
  if (pending) pending.group.disabled = input.disabled;
  send.disabled = input.disabled || !input.value.trim();
  send.hidden = !!active;
  stop.hidden = !active;
  stop.disabled = !interactive || stopping || !active?.can_cancel;
  start.disabled = !interactive || !!active || (!lock.hidden && !resume.hidden);
  setChatControls(start.disabled, !lock.hidden);
  clear.disabled = start.disabled;
  clear.hidden = !hasSession || !lock.hidden;
  resume.disabled = !interactive;
  landing.hidden = !!turns.length || !lock.hidden;
  status.textContent = !connected ? 'Offline' : !lock.hidden ? 'Locked' : active || busy ? 'Processing' : 'Ready';
  status.dataset.state = status.textContent.toLowerCase();
}

function clearPrompt() {
  pending?.group.remove();
  pending = null;
  input.placeholder = placeholder;
}

function offerReply(item, clarification) {
  clearPrompt();
  if (!followups || !clarification) return;
  const group = item.offer(clarification, label => {
    if (input.disabled || pending?.group !== group) return;
    input.value = label;
    draw();
    form.requestSubmit();
  }, () => {
    clearPrompt();
    input.focus();
  });
  pending = {id: clarification.id, group};
  input.placeholder = clarification.options.length ? 'Choose an option or type its text…' : 'Type your clarification…';
}

function reset() {
  epoch++;
  clearTimeout(pollTimer);
  clearTimeout(idleTimer);
  deadline = 0;
  for (const turn of turns) turn.dispose();
  turns.length = 0;
  conversation.replaceChildren();
  renderChats([]);
  expectChat(undefined);
  clearPrompt();
  active = null;
  stopping = false;
  if (confirm.open) confirm.close('cancel');
}

function lockChat(expired = false) {
  reset();
  closeDrawer();
  input.value = '';
  busy = false;
  if (!memory) {
    draw();
    return;
  }
  lock.hidden = false;
  resume.hidden = expired;
  lock.querySelector('h2').textContent = expired ? 'Session expired' : 'Chat locked';
  byId('lock-message').textContent = expired ? 'Start a new chat to continue.' :
    'Your chats are hidden after inactivity. Resume to continue.';
  draw();
}

function scheduleLock(seconds) {
  clearTimeout(idleTimer);
  deadline = Date.now() + seconds * 1000;
  idleTimer = setTimeout(() => lockChat(), seconds * 1000);
}

function showError(message, canRetry = true) {
  alertBox.querySelector('span').textContent = message;
  alertBox.hidden = false;
  reconnect.hidden = !canRetry;
  alertBox.scrollIntoView({block: 'nearest'});
}

function connectionError(e) {
  if (memory && (e.status === 401 || e.status === 423)) {
    lockChat(e.status === 401);
  } else if (!e.status || e.status >= 500) {
    connected = false;
    clearTimeout(pollTimer);
    active = null;
    showError(e.message);
    draw();
  } else return false;
  return true;
}

function report(e) {
  if (!connectionError(e)) showError(e.message, e.status === 409 || e.status === 404);
}

function addTurn(data) {
  const stamp = epoch;
  const item = conversationTurn(data.question, e => stamp !== epoch || connectionError(e));
  turns.push(item);
  conversation.append(item.element);
  return item;
}

async function refreshChats() {
  const stamp = epoch;
  const data = await chatApi.sessions();
  if (stamp !== epoch) return;
  expectChat(data.current);
  renderChats(data.chats, data.current, id => changeSession(() => chatApi.select(id)));
  if (!hasSession && data.idle_seconds) scheduleLock(data.idle_seconds);
}

function updateJob(job, item) {
  clearTimeout(pollTimer);
  item.update(job);
  if (job.idle_seconds) scheduleLock(job.idle_seconds);
  if (job.status === 'working') {
    active = job;
    pollTimer = setTimeout(() => poll(job.id, item), 450);
  } else {
    active = null;
    stopping = false;
    if (memory) {
      const stamp = epoch;
      refreshChats().catch(e => { if (stamp === epoch) report(e); });
      channel.postMessage('history');
    }
    if (job.clarification) offerReply(item, job.clarification);
    else if (!['failed', 'cancelled', 'rejected'].includes(job.status)) clearPrompt();
    item.element.scrollIntoView({block: 'start'});
  }
  draw();
  if (!active) input.focus({preventScroll: true});
}

async function poll(id, item) {
  try {
    const result = await chatApi.status(id);
    if (active?.id === id && !stopping) updateJob(result, item);
  } catch (e) {
    if (active?.id !== id || stopping) return;
    active = null;
    report(e);
    draw();
  }
}

async function connect() {
  reset();
  const stamp = epoch;
  busy = true;
  alertBox.hidden = true;
  reconnect.disabled = true;
  lock.hidden = true;
  draw();
  try {
    const health = await chatApi.health();
    if (stamp !== epoch) return;
    connected = health.ready;
    idleSeconds = health.idle_seconds;
    memory = health.features?.memory ?? true;
    followups = health.features?.followups ?? memory;
    showHistory(memory);
    byId('source').textContent = (health.fixture ? ' · Synthetic data' : '') +
      (!memory ? ' · History off' : !followups ? ' · Follow-ups off' : '');
    if (!memory) {
      hasSession = false;
      return;
    }
    byId('retention').textContent = 'This browser · ' + health.retention_days + ' days';
    const saved = await chatApi.conversation();
    if (stamp !== epoch) return;
    hasSession = saved.has_session;
    expectChat(saved.current || null);
    if (hasSession) scheduleLock(saved.idle_seconds);
    await refreshChats();
    if (stamp !== epoch) return;
    for (const [i, data] of saved.turns.entries()) {
      const item = addTurn(data);
      await item.restore(data, i === saved.turns.length - 1 && !saved.active);
      if (stamp !== epoch) return;
    }
    if (saved.turns.at(-1)?.clarification) offerReply(turns.at(-1), saved.turns.at(-1).clarification);
    if (saved.active) updateJob(saved.active, addTurn(saved.active));
    turns.at(-1)?.element.scrollIntoView({block: 'start'});
  } catch (e) {
    if (stamp === epoch) report(e);
  } finally {
    reconnect.disabled = false;
    if (stamp === epoch) busy = false;
    draw();
  }
}

async function changeSession(action) {
  if (!memory || busy || active) return;
  closeDrawer();
  busy = true;
  alertBox.hidden = true;
  draw();
  try {
    await action();
    channel.postMessage('changed');
    input.value = '';
    input.placeholder = placeholder;
    await connect();
    if (connected) input.focus({preventScroll: true});
  } catch (e) { report(e); }
  finally { busy = false; draw(); }
}

form.addEventListener('submit', async event => {
  event.preventDefault();
  const text = input.value.trim();
  if (input.disabled || !text) return;
  busy = true;
  alertBox.hidden = true;
  const stamp = epoch;
  draw();
  try {
    if (memory && !hasSession) {
      const created = await chatApi.newSession();
      if (stamp !== epoch) return;
      expectChat(created.current);
      hasSession = true;
      channel.postMessage('changed');
    }
    const job = await chatApi.submit(text, pending?.id);
    if (stamp !== epoch) return;
    input.value = '';
    if (!pending) input.placeholder = placeholder;
    scheduleLock(idleSeconds);
    const item = addTurn(job);
    updateJob(job, item);
    item.element.scrollIntoView({block: 'start'});
  } catch (e) { if (stamp === epoch) report(e); }
  finally { if (stamp === epoch) busy = false; draw(); }
});

stop.addEventListener('click', async () => {
  if (stop.disabled || !active) return;
  const {id} = active;
  stopping = true;
  clearTimeout(pollTimer);
  draw();
  try {
    const job = await chatApi.cancel(id);
    if (active?.id === id) updateJob(job, turns.at(-1));
  } catch (e) {
    if (active?.id !== id) return;
    stopping = false;
    if (e.status === 409) await poll(id, turns.at(-1));
    else { active = null; report(e); }
  } finally { draw(); }
});

input.addEventListener('input', draw);
input.addEventListener('keydown', event => {
  if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) {
    event.preventDefault();
    if (!send.disabled) form.requestSubmit();
  }
});
reconnect.addEventListener('click', connect);
start.addEventListener('click', () => changeSession(chatApi.newSession));
resume.addEventListener('click', () => changeSession(chatApi.resume));
clear.addEventListener('click', () => { confirm.returnValue = 'cancel'; confirm.showModal(); });
confirm.addEventListener('close', () => { if (confirm.returnValue === 'clear') changeSession(chatApi.clear); });
channel.onmessage = event => {
  if (!memory) return;
  if (event.data === 'history') {
    if (!busy && !active && lock.hidden && !input.value) connect();
    return;
  }
  input.value = '';
  connect();
};
document.addEventListener('visibilitychange', () => {
  if (!document.hidden && deadline && Date.now() >= deadline) lockChat();
});
window.addEventListener('pageshow', event => { if (event.persisted) connect(); });
setInterval(async () => {
  if (document.hidden || busy || active || !connected) return;
  const stamp = epoch;
  try { await chatApi.health(); }
  catch (e) { if (stamp === epoch && !busy && !active) connectionError(e); }
}, 15000);

loadBranding();
connect();
