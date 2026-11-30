'use strict';
const redactionForm = document.getElementById('redaction-form');
const redactionStatus = document.getElementById('redaction-status');
const redactionError = document.getElementById('redaction-error');
const hints = JSON.parse(redactionForm.dataset.hints);
const sourceField = redactionForm.elements.text;
const fileField = redactionForm.elements.file;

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
  const hasText = Boolean(sourceField.value.trim());
  let field = sourceField;
  let message;
  if (!hasText && !file) message = hints.empty;
  else if (hasText && file) message = hints.conflict;
  else if (count > 1 && event.submitter?.name === 'preview') {
    field = fileField;
    message = hints.multiple_preview;
  } else if (count > 1) return;
  else if (file) {
    field = fileField;
    if (!fileField.accept.split(',').includes(file.name.toLowerCase().match(/\.[^.]+$/)?.[0])) message = hints.format;
    else if (!file.size) message = hints.empty_file;
    else if (file.size > Number(redactionForm.dataset.limit)) message = hints.large_file;
  } else {
    const limit = Number(redactionForm.dataset.textLimit);
    if (sourceField.value.length > limit && Array.from(sourceField.value).length > limit) message = hints.long;
  }
  if (message) {
    event.preventDefault();
    redactionError.textContent = message;
    field.setAttribute('aria-invalid', 'true');
    field.focus();
    return;
  }
  redactionForm.setAttribute('aria-busy', 'true');
  redactionStatus.textContent = 'Обработка материала и проверка результата…';
  if (!file) return;

  event.preventDefault();
  const body = new FormData(redactionForm);
  if (event.submitter?.name === 'preview') body.set('preview', event.submitter.value);
  fileField.disabled = true;
  sourceField.readOnly = true;
  try {
    const response = await fetch(redactionForm.action, {
      method: 'POST', body, credentials: 'same-origin', redirect: 'error',
      headers: {'X-CSRF-Token': body.get('csrf_token'), 'X-IS-Fragment': 'redaction-form',
        Accept: 'application/json, text/html;q=0.9'},
    });
    if (response.headers.get('X-IS-Fragment') === 'redaction-form') {
      const html = new DOMParser().parseFromString(await response.text(), 'text/html');
      if (response.ok) {
        const result = html.querySelector('#main > .redact-result');
        if (result) {
          document.querySelector('#main > .redact-result')?.remove();
          document.querySelector('#main > .redact-heading').replaceWith(html.querySelector('#main > .redact-heading'));
          redactionForm.before(result);
          const history = html.getElementById('history');
          if (history) {
            document.getElementById('history')?.remove();
            redactionForm.after(history);
          }
          redactionForm.elements.nonce.value = html.querySelector('#redaction-form [name="nonce"]').value;
          const title = result.querySelector('h2');
          title.tabIndex = -1;
          title.focus();
          fileField.value = '';
          redactionForm.dispatchEvent(new Event('is-manager:saved', {bubbles: true}));
          return;
        }
      }
      const error = html.getElementById('redaction-error')?.textContent;
      if (error) {
        redactionError.textContent = error;
        const invalid = html.querySelector('#redaction-form [aria-invalid="true"]');
        if (invalid) {
          const target = redactionForm.querySelector(`[name="${CSS.escape(invalid.name)}"]`);
          target.setAttribute('aria-invalid', 'true');
          if (target.closest('details')) target.closest('details').open = true;
          target.focus();
        }
        return;
      }
    } else if (response.headers.get('X-IS-Error') === 'request') {
      const error = (await response.json()).error;
      if (error) {
        redactionError.textContent = error;
        return;
      }
    }
    redactionError.textContent = response.status === 413
      ? 'Прокси не принял файл такого размера. Выберите файл меньшего размера или попросите администратора проверить ограничение загрузки.'
      : 'Сервер не подтвердил загрузку. Проверьте историю, затем откройте форму заново. Если ошибка повторится, сообщите администратору время попытки.';
  } catch {
    redactionError.textContent = 'Ответ сервера не получен. Проверьте соединение и историю обработки перед повторной отправкой.';
  } finally {
    redactionForm.removeAttribute('aria-busy');
    redactionStatus.textContent = '';
    fileField.disabled = false;
    sourceField.readOnly = false;
    if (fileField.getAttribute('aria-invalid') === 'true') fileField.focus();
    showFileActions();
  }
});
redactionForm.addEventListener('input', clearError);
function showFileActions() {
  const batch = fileField.files.length > 1;
  redactionForm.elements.preview.hidden = batch;
  redactionForm.querySelector('.redact-settings').hidden = batch;
}
fileField.addEventListener('change', showFileActions);
window.addEventListener('pageshow', () => {
  redactionForm.removeAttribute('aria-busy');
  redactionStatus.textContent = '';
  showFileActions();
});
showFileActions();
