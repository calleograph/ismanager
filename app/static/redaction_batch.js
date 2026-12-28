'use strict';
(() => {
  const form = document.querySelector('#batch-upload, [data-batch-create]');
  const sessionForm = document.getElementById('batch-session');
  if (!form && !sessionForm) return;
  const field = form?.querySelector('[type=file]');
  const csrf = (sessionForm || form).elements.csrf_token.value;
  const prefix = form?.elements.nonce.value.slice(0, 16);
  const ready = new WeakSet();
  const keys = new WeakMap();
  const starting = Boolean(form?.dataset.batchCreate);
  const status = document.getElementById(starting ? 'redaction-status' : 'batch-upload-status');
  const errorBox = document.getElementById(starting ? 'redaction-error' : 'batch-upload-error');
  const link = document.getElementById('batch-upload-link');
  const stateMessage = document.getElementById('batch-state-message');
  const formats = new Set(form?.dataset.formats.split(','));
  let counter = 0;
  let busy = false;
  let refreshTimer;
  let uploadVersion = 0;
  let address = sessionForm && {url: location.href, upload: form?.action,
    cancel: sessionForm.action, keepalive: sessionForm.dataset.keepalive};
  let transferring = false;
  let finished = false;

  // Names never reach the server; they are kept for this tab to label the results.
  const namesKey = url => 'redaction-names:' + new URL(url, location.href).pathname;
  const names = () => { try { return JSON.parse(sessionStorage.getItem(namesKey(address.url))) || {}; } catch { return {}; } };
  const forgetNames = () => { try { sessionStorage.removeItem(namesKey(address.url)); } catch {} };
  function showNames() {
    if (!address || !sessionForm) return;
    const known = names();
    document.querySelectorAll('#batch-results [data-ordinal]').forEach(cell => {
      const name = known[cell.dataset.ordinal];
      if (name) cell.querySelector('.file-name').textContent = name;
    });
  }

  window.addEventListener('pagehide', () => {
    clearTimeout(refreshTimer);
    if (!address?.cancel || transferring || finished) return;
    forgetNames();
    const body = new URLSearchParams({csrf_token: csrf});
    if (!navigator.sendBeacon?.(address.cancel, body)) {
      fetch(address.cancel, {method:'POST', body, credentials:'same-origin', keepalive:true}).catch(() => {});
    }
  });

  function scheduleRefresh(delay = 3000) {
    clearTimeout(refreshTimer);
    refreshTimer = setTimeout(refresh, delay);
  }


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
        : 'Сервер не подтвердил действие. Повторите его в этой вкладке. Если ошибка повторится, сообщите администратору время попытки.';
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
    if (event.target !== sessionForm) return;
    event.preventDefault();
    const message = sessionForm.querySelector('[role=alert]');
    const button = sessionForm.querySelector('button');
    button.disabled = true;
    try {
      const result = await post(sessionForm.action, {headers:{'X-CSRF-Token':csrf}});
      finished = true;
      forgetNames();
      location.assign(result.url);
    } catch (error) {
      message.textContent = error.message;
      button.disabled = false;
    }
  });

  field?.addEventListener('change', () => {
    errorBox.textContent = '';
    field.removeAttribute('aria-invalid');
    status.textContent = '';
  });
  form?.addEventListener('submit', async event => {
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
    const transfer = starting ? document.getElementById('redaction-progress') : null;
    const button = form.querySelector('button[type=submit]');
    button.disabled = true;
    if (starting) form.elements.text.readOnly = true;
    try {
      if (!address) {
        const body = new URLSearchParams({nonce: form.elements.nonce.value, csrf_token: csrf});
        address = await post(form.dataset.batchCreate, {body, headers: {'X-CSRF-Token': csrf}});
        link.href = address.url;
        link.hidden = false;
        scheduleRefresh(25000);
      }
      for (const [index, file] of files.entries()) {
        if (ready.has(file)) continue;
        status.textContent = 'Передача ' + (index + 1) + ' из ' + files.length + ' · ' + file.name;
        if (transfer) { transfer.hidden = false; transfer.max = files.length; transfer.value = index; }
        if (!keys.has(file)) keys.set(file, prefix + (++counter).toString(16).padStart(16, '0'));
        const headers = {'X-CSRF-Token': csrf, 'X-Upload-Key': keys.get(file)};
        const dot = file.name.lastIndexOf('.');
        const ext = dot < 0 ? '' : file.name.slice(dot + 1).toLowerCase();
        let accepted;
        if (file.size > Number(form.dataset.limit) || !formats.has(ext)) {
          headers['Content-Type'] = 'application/json';
          accepted = await post(address.upload, {headers, body: JSON.stringify({ext,size:file.size,hint:invalidHint(file)})});
        } else {
          headers['Content-Type'] = 'application/octet-stream';
          accepted = await post(address.upload + '?ext=' + encodeURIComponent(ext), {headers, body:file});
        }
        try {
          sessionStorage.setItem(namesKey(address.url), JSON.stringify({...names(), [accepted.ordinal]: file.name}));
        } catch {}
        ready.add(file);
      }
      if (starting) {
        form.dispatchEvent(new Event('is-manager:saved', {bubbles:true}));
        transferring = true;
        location.assign(address.url);
      } else {
        field.value = '';
        field.dispatchEvent(new Event('change', {bubbles:true}));
        status.textContent = 'Загрузка завершена. Проверьте результат по каждому файлу в таблице.';
      }
    } catch (error) {
      status.textContent = '';
      errorBox.textContent = error.message;
    } finally {
      button.disabled = false;
      field.disabled = false;
      if (transfer && !transferring) transfer.hidden = true;
      if (starting) form.elements.text.readOnly = false;
      busy = false;
      if (!starting && !finished) refresh();
    }
  });

  document.addEventListener('click', event => {
    const refreshLink = event.target.closest('[data-refresh-batch]');
    if (refreshLink) {
      event.preventDefault();
      refresh(refreshLink.href);
    }
    if (event.target.closest('[data-batch-download]')) scheduleRefresh();
    if (event.target === link && address) transferring = true;
  });
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden && sessionForm) refresh();
  });

  let refreshVersion = 0;
  async function refresh(url) {
    const requestNumber = ++refreshVersion;
    clearTimeout(refreshTimer);
    if (finished || transferring || !address) return;
    const panel = document.getElementById('batch-results');
    const version = uploadVersion;
    const showResults = panel && (url || !busy) && !document.hidden;
    if (url && stateMessage) stateMessage.textContent = 'Обновляем состояние…';
    try {
      const res = showResults
        ? await fetch(url || address.url, {headers:{'X-IS-Fragment':'batch-results'}, cache:'no-store'})
        : await fetch(address.keepalive, {method:'POST', headers:{'X-CSRF-Token':csrf}, cache:'no-store'});
      if (version !== uploadVersion || requestNumber !== refreshVersion) return;
      if (res.status === 404 || res.status === 410) {
        if (panel) {
          panel.querySelector('h2').textContent = 'Временные данные удалены';
          panel.replaceChildren(panel.querySelector('h2'));
          stateMessage.textContent = '';
          forgetNames();
          sessionForm.hidden = true;
          if (form) form.closest('details').hidden = true;
        } else {
          address = null;
          if (link) link.hidden = true;
        }
        return;
      }
      if (!res.ok) throw new Error();
      if (showResults) {
        const fresh = new DOMParser().parseFromString(await res.text(),'text/html').getElementById('batch-results');
        if (version !== uploadVersion || requestNumber !== refreshVersion) return;
        if (!fresh) throw new Error();
        const active = document.activeElement;
        const selected = window.getSelection();
        if (url || selected.isCollapsed || !panel.contains(selected.anchorNode)) {
          if (url) address.url = url;
          if (!panel.isEqualNode(fresh)) {
            const keepFocus = panel.contains(active);
            panel.replaceWith(fresh);
            showNames();
            if (keepFocus) {
              const same = [...fresh.querySelectorAll('a')].find(link => link.getAttribute('href') === active.getAttribute('href'));
              (same || fresh.querySelector('h2')).focus({preventScroll:true});
            }
          }
        }
        stateMessage.textContent = url ? 'Состояние обновлено.' : '';
      }
    } catch {
      if (stateMessage && version === uploadVersion && requestNumber === refreshVersion) {
        stateMessage.textContent = 'Не удалось обновить состояние. Повторяем подключение.';
      }
    }
    if (version === uploadVersion && requestNumber === refreshVersion) {
      const pending = Number(document.getElementById('batch-results')?.dataset.pending);
      scheduleRefresh(pending ? 3000 : 25000);
    }
  }
  if (sessionForm) { showNames(); scheduleRefresh(); }
})();
