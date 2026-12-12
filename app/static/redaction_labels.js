'use strict';
(() => {
  // Delete labels left by browser versions that saved batch filenames.
  try {
    for (let index = sessionStorage.length - 1; index >= 0; index--) {
      const key = sessionStorage.key(index);
      if (key?.startsWith('ismanager.batch.labels.')) sessionStorage.removeItem(key);
    }
  } catch { /* Some browsers block session storage. */ }

  if (!location.pathname.startsWith('/redaction/')) return;
  window.addEventListener('pagehide', () => {
    document.querySelector('.redact-result')?.remove();
    document.querySelector('.file-selection')?.replaceChildren();
    for (const field of document.querySelectorAll('#redaction-form textarea, input[type=file]')) {
      field.value = '';
    }
  });
  window.addEventListener('pageshow', event => {
    if (event.persisted) location.replace('/redaction/');
  });
})();
