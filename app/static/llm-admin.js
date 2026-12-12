'use strict';

const modelsButton = document.querySelector('[data-models]');
if (modelsButton) {
  const form = modelsButton.form;
  const input = form.elements.model;
  const list = form.querySelector('[data-model-list]');
  const status = form.querySelector('[data-model-status]');
  let pending;
  modelsButton.hidden = false;
  form.addEventListener('input', event => {
    if (event.target === list) return;
    if (event.target === input) {
      if (list.value !== input.value) list.value = '';
      return;
    }
    pending?.abort();
    list.hidden = true;
    status.textContent = '';
  });
  modelsButton.addEventListener('click', async () => {
    const body = new FormData(form);
    body.set('action', 'models');
    pending = new AbortController();
    modelsButton.disabled = true;
    list.hidden = true;
    status.textContent = 'Запрашиваем модели у провайдера…';
    try {
      const response = await fetch(form.action, {
        method: 'POST', body, signal: pending.signal, redirect: 'error', headers: {Accept: 'application/json'}
      });
      const result = await response.json();
      if (pending.signal.aborted) return;
      if (!response.ok || !result.models?.length) {
        status.textContent = result.error || 'Список пуст. Введите идентификатор вручную.';
        return;
      }
      list.replaceChildren(new Option('Выберите модель', ''), ...result.models.map(id => new Option(id, id)));
      list.hidden = false;
      status.textContent = 'Получено моделей — ' + result.models.length + '. После сохранения проверьте подключение.';
      list.focus();
    } catch {
      if (!pending.signal.aborted) status.textContent = 'Список недоступен. Повторите запрос или укажите модель вручную.';
    } finally {
      modelsButton.disabled = false;
    }
  });
  list.addEventListener('change', () => {
    if (!list.value) return;
    input.value = list.value;
    input.dispatchEvent(new Event('input', {bubbles:true}));
    input.focus();
  });
}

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
