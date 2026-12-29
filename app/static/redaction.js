'use strict';
const redactionForm = document.getElementById('redaction-form');
const redactionStatus = document.getElementById('redaction-status');
const redactionProgress = document.getElementById('redaction-progress');
const redactionError = document.getElementById('redaction-error');
const hints = JSON.parse(redactionForm.dataset.hints);
const sourceField = redactionForm.elements.text;
const fileField = redactionForm.elements.file;
const lengthHint = document.getElementById('redaction-length');
const textLimit = Number(redactionForm.dataset.textLimit);
const submitRedaction = redactionForm.querySelector('button[type=submit]');

function sourceLength() {
  const text = sourceField.value;
  return text.length - (text.match(/[\uD800-\uDBFF][\uDC00-\uDFFF]/g)?.length || 0);
}

function showLength() {
  const count = sourceLength();
  lengthHint.hidden = false;
  lengthHint.textContent = count.toLocaleString('ru') + ' / ' + textLimit.toLocaleString('ru');
  lengthHint.classList.toggle('over-limit', count > textLimit);
}
sourceField.addEventListener('input', showLength);
redactionForm.addEventListener('reset', () => queueMicrotask(showLength));
showLength();

function clearError() {
  redactionError.textContent = '';
  for (const field of redactionForm.querySelectorAll('[aria-invalid]')) field.removeAttribute('aria-invalid');
}

redactionForm.addEventListener('submit', async event => {
  if (redactionForm.getAttribute('aria-busy') === 'true') {
    event.preventDefault();
    return;
  }
  clearError();
  const count = fileField.files.length;
  const file = fileField.files[0];
  const ext = file?.name.toLowerCase().match(/\.([^.]+)$/)?.[1];
  const hasText = Boolean(sourceField.value.trim());
  let field = sourceField;
  let message;
  if (!hasText && !file) message = hints.empty;
  else if (hasText && file) message = hints.conflict;
  else if (count > 1) return;
  else if (file) {
    field = fileField;
    if (!fileField.accept.split(',').includes('.' + ext)) message = hints.format;
    else if (!file.size) message = hints.empty_file;
    else if (file.size > Number(redactionForm.dataset.limit)) message = hints.large_file;
  } else {
    if (sourceLength() > textLimit) message = hints.long;
  }
  event.preventDefault();
  if (message) {
    redactionError.textContent = message;
    field.setAttribute('aria-invalid', 'true');
    field.focus();
    return;
  }

  const body = new FormData(redactionForm);
  redactionForm.setAttribute('aria-busy', 'true');
  redactionStatus.textContent = file ? 'Передача файла…' : 'Маскирование и проверка…';
  redactionProgress.hidden = false;
  redactionProgress.removeAttribute('value');
  const polling = new AbortController();
  let pollTimer;
  let latestStatus = redactionStatus.textContent;
  const progressUrl = redactionProgress.dataset.url + encodeURIComponent(body.get('nonce'));
  async function pollProgress() {
    try {
      const state = await fetch(progressUrl, {signal: polling.signal, cache: 'no-store'});
      if (!state.ok) throw new Error();
      if (state.status !== 204) {
        const {phase, progress, age} = await state.json();
        if (polling.signal.aborted) return;
        latestStatus = phase === 'reading' ? 'Извлечение текста' : 'Маскирование и проверка';
        if (Number.isInteger(progress)) {
          redactionProgress.value = progress;
          latestStatus += ' — ' + progress + '%';
        } else {
          redactionProgress.removeAttribute('value');
        }
        if (age >= 20) latestStatus += ' · последняя отметка ' + age + ' с назад';
      }
      if (!polling.signal.aborted && redactionStatus.textContent !== latestStatus) {
        redactionStatus.textContent = latestStatus;
      }
    } catch {
      if (!polling.signal.aborted) redactionStatus.textContent = latestStatus + ' · обновляем связь';
    }
    if (!polling.signal.aborted) pollTimer = setTimeout(pollProgress, 2000);
  }
  if (file) pollTimer = setTimeout(pollProgress, 1200);
  fileField.disabled = true;
  submitRedaction.disabled = true;
  sourceField.readOnly = true;
  try {
    const response = await fetch(redactionForm.action, {
      method: 'POST', body, credentials: 'same-origin', redirect: 'error',
      headers: {'X-CSRF-Token': body.get('csrf_token'), 'X-IS-Fragment': 'redaction-form',
        Accept: 'application/json, text/html;q=0.9'},
    });
    const fragment = response.headers.get('X-IS-Fragment');
    if (response.status === 202 && fragment === 'redaction-queued') {
      const queued = await response.json();
      const target = new URL(queued.url, location.origin);
      if (target.origin !== location.origin) throw new Error();
      redactionForm.dispatchEvent(new Event('is-manager:saved', {bubbles: true}));
      location.assign(target.href);
      return;
    }
    if (fragment === 'redaction-form') {
      const html = new DOMParser().parseFromString(await response.text(), 'text/html');
      if (response.ok) {
        const result = html.querySelector('#main > .redact-result');
        if (result) {
          document.querySelector('#main > .redact-result')?.remove();
          redactionForm.before(result);
          // reset() clears the text and the files; the chosen settings become the defaults and survive it
          const {profile, glossary} = redactionForm.elements;
          for (const option of profile.options) option.defaultSelected = option.selected;
          redactionForm.querySelectorAll('[name="groups"]').forEach(box => { box.defaultChecked = box.checked; });
          glossary.defaultValue = glossary.value;
          redactionForm.reset();
          redactionForm.elements.nonce.value = html.querySelector('#redaction-form [name="nonce"]').value;
          const title = result.querySelector('h2');
          title.tabIndex = -1;
          title.focus();
          redactionForm.dispatchEvent(new Event('is-manager:saved', {bubbles: true}));
          return;
        }
      }
      const error = html.getElementById('redaction-error')?.textContent;
      if (error) {
        redactionError.textContent = error;
        const invalid = html.querySelector('#redaction-form [aria-invalid="true"]');
        const target = invalid && redactionForm.querySelector(`[name="${CSS.escape(invalid.name)}"]`);
        if (target) {
          target.setAttribute('aria-invalid', 'true');
          const details = target.closest('details');
          if (details) details.open = true;
          target.focus();
        }
        return;
      }
    } else if (response.headers.get('X-IS-Error') === 'request') {
      const {error} = await response.json();
      if (error) {
        redactionError.textContent = error;
        return;
      }
    }
    redactionError.textContent = response.status === 413
      ? 'Прокси не принял файл такого размера. Выберите файл меньшего размера или попросите администратора проверить ограничение загрузки.'
      : 'Сервер не подтвердил обработку. Проверьте соединение и повторите действие.';
  } catch {
    redactionError.textContent = 'Ответ сервера не получен. Проверьте соединение и повторите отправку.';
  } finally {
    polling.abort();
    clearTimeout(pollTimer);
    redactionProgress.hidden = true;
    redactionForm.removeAttribute('aria-busy');
    redactionStatus.textContent = '';
    fileField.disabled = false;
    submitRedaction.disabled = false;
    sourceField.readOnly = false;
    if (fileField.getAttribute('aria-invalid') === 'true') fileField.focus();
    showFileActions();
  }
});
redactionForm.addEventListener('input', clearError);

function showFileActions() {
  redactionForm.querySelector('.redact-settings').hidden = fileField.files.length > 1;
  redactionForm.querySelector('[data-batch-policy]').hidden = fileField.files.length < 2;
  const count = fileField.files.length;
  const many = count % 10 === 1 && count % 100 !== 11 ? 'файл'
    : [2, 3, 4].includes(count % 10) && ![12, 13, 14].includes(count % 100) ? 'файла' : 'файлов';
  submitRedaction.textContent = count > 1 ? 'Замаскировать ' + count + ' ' + many : 'Замаскировать';
}

fileField.addEventListener('change', showFileActions);
showFileActions();
redactionForm.addEventListener('change', () => {
  if (!fileField.files.length && !sourceField.value && !redactionForm.elements.glossary.value) {
    redactionForm.dispatchEvent(new Event('is-manager:saved', {bubbles: true}));
  }
});

document.addEventListener('submit', event => {
  const form = event.target.closest('[data-redaction-export]');
  if (!form || form.elements.format.value !== 'txt') return;
  event.preventDefault();
  const link = document.createElement('a');
  const url = URL.createObjectURL(new Blob([form.elements.result.value], {type:'text/plain;charset=utf-8'}));
  link.href = url;
  link.download = 'redacted.txt';
  document.body.append(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
});
