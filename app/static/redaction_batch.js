'use strict';
(() => {
  const form = document.querySelector('#batch-upload, [data-batch-create]');
  if (!form) return;
  const field = form.querySelector('[type=file]');
  const csrf = form.elements.csrf_token.value;
  const prefix = form.elements.nonce.value.slice(0, 16);
  const ready = new WeakSet();
  const keys = new WeakMap();
  const starting = Boolean(form.dataset.batchCreate);
  const status = document.getElementById(starting ? 'redaction-status' : 'batch-upload-status');
  const errorBox = document.getElementById(starting ? 'redaction-error' : 'batch-upload-error');
  const link = document.getElementById('batch-upload-link');
  const formats = new Set(form.dataset.formats.split(','));
  let counter = 0;
  let busy = false;
  let refreshTimer;
  let uploadVersion = 0;
  let address = starting ? null : {id: form.dataset.batchId, url: location.pathname, upload: form.action};
  const labels = window.batchFileLabels;
  if (address) labels?.display(address.id,document);


  async function post(url, options) {
    let response, result;
    try {
      response = await fetch(url, {method: 'POST', credentials: 'same-origin', cache: 'no-store', redirect: 'error', ...options,
        headers: {...options.headers, Accept: 'application/json'}});
      if (response.headers.get('content-type')?.includes('application/json')) result = await response.json();
    } catch {
      throw new Error('Ответ сервера не получен. Проверьте соединение и повторите действие в этой вкладке.');
    }
    if (!response.ok || !result) {
      const hint = response.status === 413
        ? 'Прокси не принял файл такого размера. Добавьте файл меньшего размера или попросите администратора проверить ограничение загрузки.'
        : 'Сервер не подтвердил действие. Проверьте историю и откройте форму заново. Если ошибка повторится, сообщите администратору время попытки.';
      throw new Error((response.headers.get('X-IS-Error') === 'request' && result?.error) || hint);
    }
    return result;
  }

  // Only rejected files need a metadata hint: accepted files are identified by
  // their verified bytes on the server. No filename is sent in this request.
  function invalidHint(file) {
    let a = 2166136261, b = 5381;
    for (const char of file.name) {
      const value = char.codePointAt(0);
      a = Math.imul(a ^ value,16777619);
      b = Math.imul(b,33) ^ value;
    }
    return [a,b].map(number => (number >>> 0).toString(16).padStart(8,'0')).join('');
  }

  document.addEventListener('submit',async event => {
    const deletion = event.target.closest('form[data-delete-batch]');
    if (!deletion) return;
    event.preventDefault();
    const message = deletion.querySelector('[role=alert]');
    if (busy) { message.textContent = 'Дождитесь завершения загрузки.'; return; }
    const button = deletion.querySelector('button');
    button.disabled = true;
    try {
      const result = await post(deletion.action, {headers:{'X-CSRF-Token':csrf}});
      labels?.forget(deletion.dataset.deleteBatch);
      location.assign(result.url);
    } catch (error) {
      message.textContent = error.message;
      button.disabled = false;
    }
  });

  field.addEventListener('change', () => {
    errorBox.textContent = '';
    field.removeAttribute('aria-invalid');
    status.textContent = '';
  });
  form.addEventListener('submit', async event => {
    if (event.defaultPrevented || (starting && field.files.length < 2 && !busy)) return;
    event.preventDefault();
    if (busy) return;
    if (!field.files.length) {
      errorBox.textContent = form.dataset.empty;
      field.setAttribute('aria-invalid', 'true');
      field.focus();
      return;
    }
    errorBox.textContent = '';
    field.removeAttribute('aria-invalid');
    const files = Array.from(field.files);
    busy = true;
    uploadVersion++;
    field.disabled = true;
    const button = form.querySelector('button');
    button.disabled = true;
    if (starting) form.elements.text.readOnly = true;
    try {
      if (!address) {
        const body = new URLSearchParams({nonce: form.elements.nonce.value, csrf_token: csrf});
        address = await post(form.dataset.batchCreate, {body, headers: {'X-CSRF-Token': csrf}});
        link.href = address.url;
        link.hidden = false;
      }
      for (const [index, file] of files.entries()) {
        if (ready.has(file)) continue;
        status.textContent = 'Передача ' + (index + 1) + ' из ' + files.length + ' · ' + file.name;
        if (!keys.has(file)) keys.set(file, prefix + (++counter).toString(16).padStart(16, '0'));
        const headers = {'X-CSRF-Token': csrf, 'X-Upload-Key': keys.get(file)};
        const dot = file.name.lastIndexOf('.');
        const ext = dot < 0 ? '' : file.name.slice(dot + 1).toLowerCase();
        let receipt;
        if (file.size > Number(form.dataset.limit) || !formats.has(ext)) {
          headers['Content-Type'] = 'application/json';
          receipt = await post(address.upload, {headers, body: JSON.stringify({ext,size:file.size,hint:invalidHint(file)})});
        } else {
          headers['Content-Type'] = 'application/octet-stream';
          receipt = await post(address.upload + '?ext=' + encodeURIComponent(ext), {headers, body:file});
        }
        labels?.remember(address.id,receipt.ordinal,file.name);
        ready.add(file);
      }
      if (starting) {
        form.dispatchEvent(new Event('is-manager:saved', {bubbles:true}));
        location.assign(address.url);
      } else {
        field.value = '';
        status.textContent = 'Загрузка завершена. Проверьте результат по каждому файлу в таблице.';
      }
    } catch (error) {
      status.textContent = '';
      errorBox.textContent = error.message;
    } finally {
      button.disabled = false;
      field.disabled = false;
      if (starting) form.elements.text.readOnly = false;
      busy = false;
      if (!starting) refresh(true);
    }
  });

  document.addEventListener('click', event => {
    if (!event.target.closest('[data-refresh-batch]')) return;
    event.preventDefault();
    refresh(true);
  });

  let refreshVersion = 0;
  async function refresh(force = false) {
    const requestNumber = ++refreshVersion;
    clearTimeout(refreshTimer);
    const panel = document.getElementById('batch-results');
    if (!panel || (!force && !Number(panel.dataset.pending))) return;
    const version = uploadVersion;
    if (!busy && !document.hidden) {
      try {
        const res = await fetch(location.href, {headers:{'X-IS-Fragment':'batch-results'}, cache:'no-store'});
        if (!res.ok) throw new Error();
        const fresh = new DOMParser().parseFromString(await res.text(),'text/html').getElementById('batch-results');
        if (!fresh) throw new Error();
        if (version !== uploadVersion || requestNumber !== refreshVersion) return;
        labels?.display(address.id, fresh);
        const active = document.activeElement;
        const selected = window.getSelection();
        if (selected.isCollapsed || !panel.contains(selected.anchorNode)) {
          if (!panel.isEqualNode(fresh)) {
            const keepFocus = panel.contains(active);
            panel.replaceWith(fresh);
            if (keepFocus) {
              const same = [...fresh.querySelectorAll('a')].find(link => link.getAttribute('href') === active.getAttribute('href'));
              (same || fresh.querySelector('h2')).focus({preventScroll:true});
            }
          }
          if (!Number(fresh.dataset.pending)) return;
        }
      } catch { /* Retry on the same page after a temporary network failure. */ }
    }
    if (version === uploadVersion && requestNumber === refreshVersion) refreshTimer = setTimeout(() => refresh(force), 5000);
  }
  refreshTimer = setTimeout(refresh, 5000);
})();
