import { downloadCSV, viewPage } from '../api/client.js';

const count = n => n.toLocaleString('en-IN');
const label = name => name.replaceAll('_', ' ').replace(/\bid\b/gi, 'ID').replace(/^./, ch => ch.toUpperCase());

export function dataTable(first, onError, expire) {
  const element = document.createElement('section');
  element.className = 'result';
  element.innerHTML = '<div class="result-top"><h3>Records</h3><span class="size"></span>' +
    '<button type="button" class="button secondary download"><svg aria-hidden="true"><use href="/ui/assets/icons.svg#download"/></svg>Download CSV</button></div>' +
    '<form class="filters"><svg aria-hidden="true"><use href="/ui/assets/icons.svg#filter"/></svg>' +
    '<select aria-label="Filter column"></select><input type="search" maxlength="256" placeholder="Filter records…" aria-label="Filter records">' +
    '<button type="submit" class="button secondary">Apply</button><button type="reset" class="button plain">Reset</button></form>' +
    '<p class="table-error" role="alert" hidden></p>' +
    '<div class="table-frame" tabindex="0" role="region" aria-label="Retrieved records"><table><thead><tr></tr></thead><tbody></tbody></table></div>' +
    '<p class="empty" hidden></p><div class="pagination"><span class="range" role="status"></span>' +
    '<div class="actions"><button class="button secondary" aria-label="Previous page"><svg aria-hidden="true"><use href="/ui/assets/icons.svg#back"/></svg></button>' +
    '<span class="position"></span><button class="button secondary" aria-label="Next page"><svg aria-hidden="true"><use href="/ui/assets/icons.svg#next"/></svg></button></div></div>';
  const find = selector => element.querySelector(selector);
  const select = find('select'), input = find('input'), error = find('.table-error');
  const [prev, next] = element.querySelectorAll('.pagination button');
  const download = find('.download');
  const id = first.result_id;
  download.hidden = !id || first.csv_bytes == null;
  const options = {page: 1, filters: {}, sort_by: null, descending: false};
  let last = first;
  let loading = false;
  const headers = first.columns.map(name => {
    select.add(new Option(label(name), name));
    const th = document.createElement('th');
    th.scope = 'col';
    find('thead tr').append(th);
    if (!id) {
      th.textContent = label(name);
      return th;
    }
    const sort = document.createElement('button');
    sort.append(label(name));
    sort.insertAdjacentHTML('beforeend', '<svg aria-hidden="true"><use href="/ui/assets/icons.svg#sort"/></svg>');
    sort.addEventListener('click', () => refresh({page: 1, sort_by: name,
      descending: options.sort_by === name && !options.descending}));
    th.append(sort);
    return th;
  });

  function render(page) {
    last = page;
    headers.forEach((th, i) => {
      const selected = page.columns[i] === options.sort_by;
      th.classList.toggle('numeric', page.rows.some(row => typeof row[i] === 'number'));
      th.setAttribute('aria-sort', selected ? (options.descending ? 'descending' : 'ascending') : 'none');
    });
    const body = find('tbody');
    body.replaceChildren();
    for (const row of page.rows) {
      const tr = body.insertRow();
      for (const value of row) {
        const cell = tr.insertCell();
        if (value === null) {
          cell.textContent = 'NULL';
          cell.className = 'null';
        } else {
          cell.textContent = String(value);
          if (typeof value === 'number') cell.className = 'numeric';
        }
      }
    }
    find('.size').textContent = count(page.returned_rows) + ' retrieved' +
      (page.csv_bytes == null ? '' : ' · ' + count(page.csv_bytes) + ' bytes');
    find('.empty').hidden = !!page.rows.length;
    find('.empty').textContent = page.returned_rows ? 'No records match this filter.' : 'No matching records.';
    find('.table-frame').hidden = !page.rows.length;
    find('.filters').hidden = !id || !page.returned_rows;
    const start = (page.page - 1) * page.page_size;
    find('.range').textContent = (page.rows.length ? count(start + 1) + '–' + count(start + page.rows.length) : '0') +
      ' of ' + count(page.matched_rows) + (Object.keys(options.filters).length ? ' matching records' : ' records');
    find('.position').textContent = 'Page ' + page.page + ' of ' + page.total_pages;
    find('.pagination .actions').hidden = page.total_pages < 2;
    prev.disabled = page.page <= 1;
    next.disabled = page.page >= page.total_pages;
  }

  function report(e) {
    if (e.status === 404) return expire();
    if (onError(e)) return;
    error.textContent = e.message;
    error.hidden = false;
  }

  async function refresh(change) {
    if (!id || loading) return;
    loading = true;
    error.hidden = true;
    const updated = {...options, ...change};
    element.setAttribute('aria-busy', 'true');
    try {
      const page = await viewPage(id, updated);
      Object.assign(options, updated);
      render(page);
    } catch (e) { report(e); }
    finally { loading = false; element.removeAttribute('aria-busy'); }
  }

  find('form').addEventListener('submit', event => {
    event.preventDefault();
    refresh({page: 1, filters: input.value ? {[select.value]: input.value} : {}});
  });
  find('form').addEventListener('reset', () => refresh({page: 1, filters: {}, sort_by: null, descending: false}));
  prev.addEventListener('click', () => refresh({page: last.page - 1}));
  next.addEventListener('click', () => refresh({page: last.page + 1}));
  download.addEventListener('click', async () => {
    download.disabled = true;
    try { await downloadCSV(id); }
    catch (e) { report(e); }
    finally { download.disabled = false; }
  });
  render(first);
  return element;
}
