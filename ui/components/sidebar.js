// The API owns the directory. No titles or credentials are written to browser storage by JS.
const sidebar = document.getElementById('sidebar');
const open = document.getElementById('open-sidebar');
const close = document.getElementById('close-sidebar');
const backdrop = document.getElementById('sidebar-backdrop');
const chats = document.getElementById('recent-chats');
const empty = document.getElementById('empty-recents');
const compact = matchMedia('(max-width: 980px)');

function toggle(visible) {
  const drawer = visible && compact.matches;
  document.body.classList.toggle('drawer-open', drawer);
  if (!compact.matches) document.body.classList.toggle('sidebar-closed', !visible);
  open.setAttribute('aria-expanded', String(visible));
  backdrop.hidden = !drawer;
  for (const el of document.querySelectorAll('body > :is(header, main, footer, .skip-link)')) el.inert = drawer;
}

function dismiss() {
  toggle(false);
  open.focus({preventScroll: true});
}

export function closeDrawer() {
  if (compact.matches) toggle(false);
}

open.addEventListener('click', () => { toggle(true); close.focus({preventScroll: true}); });
close.addEventListener('click', dismiss);
backdrop.addEventListener('click', dismiss);
document.addEventListener('keydown', e => {
  if (e.key === 'Escape' && !backdrop.hidden) dismiss();
});
function layout() {
  toggle(!sidebar.hidden && !compact.matches && !document.body.classList.contains('sidebar-closed'));
}
compact.addEventListener('change', layout);
layout();

export function showHistory(enabled) {
  if (sidebar.hidden === !enabled) return;
  sidebar.hidden = open.hidden = !enabled;
  toggle(enabled && !compact.matches);
}

export function renderChats(items, current, onSelect) {
  const fragment = document.createDocumentFragment();
  for (const {id, title} of items) {
    const button = document.createElement('button');
    button.type = 'button';
    button.textContent = title;
    button.title = title;
    if (id === current) button.setAttribute('aria-current', 'true');
    button.addEventListener('click', () => {
      closeDrawer();
      if (id !== current) onSelect(id);
      else document.getElementById('question').focus({preventScroll: true});
    });
    fragment.append(button);
  }
  chats.replaceChildren(fragment);
  empty.hidden = items.length > 0;
}

export function setChatControls(disabled, locked) {
  empty.textContent = locked ? 'Resume to view your chats.' : 'Your chats will appear here.';
  if (chats.inert !== disabled) chats.inert = disabled;
}
