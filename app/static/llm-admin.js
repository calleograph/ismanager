'use strict';

const headerButton = document.querySelector('[data-add-llm-header]');
if (headerButton) {
  const headers = document.querySelector('[data-llm-headers]');
  const row = document.querySelector('[data-llm-header-row]');
  headerButton.hidden = false;
  headerButton.addEventListener('click', () => {
    if (headers.children.length >= 25) return;
    headers.append(row.content.cloneNode(true));
    headers.lastElementChild.querySelector('input').focus();
    if (headers.children.length >= 25) headerButton.disabled = true;
  });
}

for (const form of document.querySelectorAll('[data-llm-probe]')) {
  form.addEventListener('submit', async event => {
    event.preventDefault();
    const button = form.querySelector('button');
    if (button.disabled) return;
    const output = document.getElementById(form.dataset.llmProbe);
    const initial = output.parentElement.querySelector('[data-llm-probe-initial]');
    initial.hidden = true;
    output.classList.remove('llm-ok', 'llm-fail');
    output.textContent = 'Проверка подключения…';
    button.disabled = true;
    try {
      const response = await fetch(form.action, {
        method: 'POST', body: new FormData(form), credentials: 'same-origin', redirect: 'error',
        headers: {Accept: 'application/json'}
      });
      if (!response.ok && response.status !== 422) throw new Error('check');
      const result = await response.json();
      if (result.ok || !result.connected) output.classList.add(result.ok ? 'llm-ok' : 'llm-fail');
      output.textContent = (result.message || result.error) + (result.elapsed_ms ? ' · ' + result.elapsed_ms + ' мс' : '');
    } catch {
      output.classList.add('llm-fail');
      output.textContent = 'Проверка прервана. Обновите страницу и повторите.';
    } finally {
      button.disabled = false;
    }
  });
}
