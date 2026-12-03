const panel = document.getElementById('channel-progress');
const error = document.getElementById('progress-error');
let previous;

async function refreshProgress() {
  try {
    if (document.hidden) return;
    const response = await fetch('/sources/progress', {cache: 'no-store'});
    if (!response.ok) throw new Error();
    const content = await response.text();
    if (content !== previous) {
      const focusedForm = panel.contains(document.activeElement) && document.activeElement.closest('form');
      const openHistory = Array.from(panel.querySelectorAll('details[open]'), details => details.id);
      panel.innerHTML = content;
      for (const id of openHistory) {
        const details = document.getElementById(id);
        if (details) details.open = true;
      }
      previous = content;
      if (focusedForm) {
        const replacement = Array.from(panel.querySelectorAll('form')).find(form => form.action === focusedForm.action);
        replacement?.querySelector('button')?.focus({preventScroll: true});
      }
    }
    error.hidden = true;
  } catch {
    error.textContent = 'Не удалось обновить прогресс. Показаны последние полученные данные.';
    error.hidden = false;
  } finally {
    window.setTimeout(refreshProgress, 3000);
  }
}

window.setTimeout(refreshProgress, 3000);
