import { dataTable } from '../tables/data-table.js';
import { request } from '../api/client.js';

function paragraph(parent, text, css = '') {
  const p = document.createElement('p');
  p.className = css;
  p.textContent = text;
  parent.append(p);
}

export function conversationTurn(question, onError) {
  const element = document.createElement('article');
  element.className = 'turn';
  element.innerHTML = '<p class="question-meta">You</p><div class="user-message"></div>' +
    '<div class="assistant"><h2><svg aria-hidden="true"><use href="/ui/assets/icons.svg#database"/></svg>Historian</h2>' +
    '<div class="response" role="status"></div></div>';
  element.querySelector('.user-message').textContent = question;
  const content = element.querySelector('.response');
  let timer;
  function expire() {
    clearTimeout(timer);
    content.replaceChildren();
    paragraph(content, 'The temporary result has expired. Run the question again to refresh the data.', 'notice');
  }
  function update(data) {
    clearTimeout(timer);
    content.replaceChildren();
    if (data.status === 'working') {
      paragraph(content, data.progress, 'progress');
      return;
    }
    if (data.status !== 'ok' || !data.summary) {
      paragraph(content, data.message, ['failed', 'partial', 'rejected'].includes(data.status) ? 'notice' : 'answer');
    }
    if (data.summary) paragraph(content, data.summary, 'answer');
    for (const note of data.assumptions || []) {
      if (note !== 'Synthetic ScadaDB fixture.') paragraph(content, note, 'assumption');
    }
    if (data.result_id) {
      content.append(dataTable(data, onError, expire));
      timer = setTimeout(expire, data.expires_in_seconds * 1000);
    }
  }

  async function restore(turn, latest) {
    if (!turn.job || turn.status === 'greeting' || turn.status === 'clarification') {
      if (['ok', 'partial', 'empty'].includes(turn.status)) expire();
      else update(turn);
      return;
    }
    const view = document.createElement('button');
    view.className = 'button secondary';
    view.textContent = 'View result';
    async function load() {
      view.disabled = true;
      try { update(await request('/api/queries/' + encodeURIComponent(turn.job))); }
      catch (e) {
        if (e.status === 404) expire();
        else if (!onError(e)) paragraph(content, e.message, 'notice');
      } finally { view.disabled = false; }
    }
    if (latest) await load();
    else {
      view.addEventListener('click', load);
      content.append(view);
    }
  }
  return { element, update, restore, dispose() { clearTimeout(timer); } };
}
