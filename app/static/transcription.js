"use strict";

const uploadForm = document.querySelector("[data-asr-upload]");
if (uploadForm) {
  const media = uploadForm.elements.media;
  const error = document.getElementById("media-error");
  const checkUploads = uploadForm.querySelector("[data-check-uploads]");
  const panel = uploadForm.querySelector("[data-upload-console]");
  const stage = panel.querySelector("[data-upload-stage]");
  const progress = panel.querySelector("progress");
  const count = panel.querySelector("[data-upload-count]");
  const cancel = panel.querySelector("[data-upload-cancel]");
  const button = uploadForm.querySelector("button[type=submit]");
  let active = null;

  function finishUpload() {
    active = null;
    button.disabled = media.disabled = false;
    cancel.hidden = true;
  }

  cancel.addEventListener("click", async () => {
    if (!active || cancel.disabled) return;
    const {xhr, token} = active;
    const restoreFocus = document.activeElement === cancel;
    cancel.disabled = true;
    stage.textContent = "Отменяем загрузку…";
    xhr.abort();
    progress.hidden = true;
    count.textContent = "";
    try {
      const response = await fetch(uploadForm.dataset.cancelUrl, {
        method: "POST",
        headers: {"Accept": "application/json"},
        body: new URLSearchParams({csrf_token: uploadForm.elements.csrf_token.value, upload_token: token}),
      });
      const result = await response.json();
      if (response.ok && result.state === "canceled") {
        stage.textContent = "Загрузка отменена.";
      } else if (response.status === 409 && result.error) {
        stage.textContent = result.error;
        checkUploads.hidden = false;
      } else {
        throw new Error();
      }
    } catch {
      stage.textContent = "Передача остановлена. Сервер не подтвердил отмену. Проверьте «Мои записи».";
      checkUploads.hidden = false;
    } finally {
      finishUpload();
      if (restoreFocus && (document.activeElement === document.body || document.activeElement === cancel)) button.focus();
    }
  });

  media.addEventListener("change", () => {
    error.hidden = true;
    error.textContent = "";
    checkUploads.hidden = true;
    media.removeAttribute("aria-invalid");
    panel.hidden = true;
  });
  uploadForm.addEventListener("submit", event => {
    event.preventDefault();
    if (active) return;
    const file = media.files[0];
    progress.value = 0;
    count.textContent = "";
    const issue = !file ? "missing" : file.size === 0 ? "empty" : file.size > 512 * 1024 ** 2 ? "large" : null;
    if (issue) {
      panel.hidden = true;
      error.textContent = media.dataset[issue];
      error.hidden = false;
      media.setAttribute("aria-invalid", "true");
      media.focus();
      return;
    }
    error.hidden = true;
    error.textContent = "";
    checkUploads.hidden = true;
    media.removeAttribute("aria-invalid");
    panel.hidden = false;
    progress.hidden = cancel.hidden = cancel.disabled = false;
    button.disabled = true;
    stage.textContent = "Отправка записи на сервер";
    const xhr = new XMLHttpRequest();
    const token = Array.from(crypto.getRandomValues(new Uint8Array(16)), n => n.toString(16).padStart(2, "0")).join("");
    active = {xhr, token};
    const current = () => active?.xhr === xhr && !cancel.disabled;
    xhr.open("POST", uploadForm.action || location.href);
    xhr.responseType = "json";
    xhr.setRequestHeader("Accept", "application/json");
    xhr.setRequestHeader("X-CSRF-Token", uploadForm.elements.csrf_token.value);
    xhr.upload.onprogress = e => {
      if (!current() || !e.lengthComputable) return;
      const percent = Math.round(100 * e.loaded / e.total);
      progress.value = percent;
      count.textContent = percent + "% · " + (e.loaded / 1048576).toFixed(1) + " из " +
        (e.total / 1048576).toFixed(1) + " МиБ";
    };
    xhr.upload.onload = () => {
      if (current()) stage.textContent = "Файл передан. Сервер принимает запись в очередь.";
    };
    const failed = () => {
      if (!current()) return;
      panel.hidden = true;
      if (typeof xhr.response?.error === "string") {
        error.textContent = xhr.response.error;
      } else if (xhr.status === 413) {
        error.textContent = "Сервер отклонил файл по размеру. Выберите меньшую запись или уточните лимит у администратора.";
      } else {
        error.textContent = "Сервер не подтвердил загрузку. Проверьте соединение и откройте «Мои записи». Если записи там нет, отправьте её ещё раз.";
        checkUploads.hidden = false;
      }
      error.hidden = false;
      finishUpload();
    };
    xhr.onerror = xhr.onabort = failed;
    xhr.onload = () => {
      if (!current()) return;
      if (xhr.status === 201 && xhr.response?.location) location.assign(xhr.response.location);
      else failed();
    };
    const body = new FormData(uploadForm);
    body.set("upload_token", token);
    media.disabled = true;
    xhr.send(body);
  });
}

const panel = document.querySelector("[data-status-url]");
if (panel) {
  const log = panel.querySelector("[data-asr-log]");
  const progress = panel.querySelector("progress");
  const connection = panel.querySelector("[data-asr-connection]");
  const cancelForm = document.querySelector("[data-asr-cancel]");
  const cancelButton = cancelForm.querySelector("button");
  const cancelFeedback = cancelForm.querySelector("[data-asr-cancel-feedback]");
  const announcements = {
    done: "Стенограмма готова.",
    failed: "Запись не удалось расшифровать.",
    canceled: "Обработка отменена.",
  };
  cancelForm.addEventListener("submit", async event => {
    event.preventDefault();
    if (cancelButton.disabled) return;
    cancelButton.disabled = true;
    cancelFeedback.textContent = "Отменяем распознавание…";
    try {
      const response = await fetch(cancelForm.action, {
        method: "POST", body: new FormData(cancelForm), headers: {"Accept": "application/json"},
      });
      const result = await response.json();
      if (response.ok && result.state === "canceled") {
        cancelFeedback.textContent = result.stage;
        return;
      }
      if (response.status !== 409 || !result.error) throw new Error();
      cancelFeedback.textContent = result.error;
    } catch {
      cancelFeedback.textContent = "Сервер не подтвердил отмену. Проверьте состояние записи или попробуйте ещё раз.";
    }
    cancelButton.disabled = false;
  });
  const poll = async () => {
    if (!document.hidden) {
      try {
        const response = await fetch(panel.dataset.statusUrl, {headers: {"Accept": "application/json"}, cache: "no-store"});
        if (response.status === 404) {
          connection.textContent = "Запись больше недоступна в этом браузере. Откройте «Мои записи» и выберите доступную запись.";
          return;
        }
        if (!response.ok) throw new Error();
        const job = await response.json();
        if (Object.hasOwn(announcements, job.state)) {
          const result = await fetch(location.href, {cache: "no-store"});
          if (!result.ok) throw new Error();
          const fresh = new DOMParser().parseFromString(await result.text(), "text/html").querySelector("#asr-result");
          if (!fresh || !Object.hasOwn(announcements, fresh.dataset.state)) throw new Error();
          const restoreFocus = document.activeElement === cancelButton ||
            (cancelButton.disabled && document.activeElement === document.body);
          document.querySelector("#asr-result").replaceWith(fresh);
          document.querySelector(".asr-remove").hidden = false;
          document.getElementById("asr-announcement").textContent = announcements[fresh.dataset.state];
          prepareEditor();
          prepareMeeting();
          if (restoreFocus && fresh.dataset.state === "canceled") {
            const heading = fresh.querySelector("[data-stage]");
            heading.tabIndex = -1;
            heading.focus({preventScroll: true});
          }
          return;
        }
        document.querySelector(".asr-remove").hidden = job.state === "running";
        document.querySelector("[data-stage]").textContent = job.stage;
        const events = job.events.join("\n");
        if (log.textContent !== events) log.textContent = events;
        progress.hidden = job.state === "queued";
        if (job.percent != null) progress.value = job.percent;
        else progress.removeAttribute("value");
        panel.querySelector("[data-asr-percent]").textContent = job.percent == null ? "" : job.stage + " · " + job.percent + "%";
        panel.querySelector("[data-asr-update]").textContent = job.progress_age == null ? "" :
          "Последний отчёт обработчика " + job.progress_age + " с назад";
        panel.querySelector("[data-asr-time]").textContent = (job.elapsed == null ? "" : "Прошло " +
          job.elapsed + " с · ") + "Обработано " + job.seconds + " с аудио";
        const r = job.resources;
        const metrics = [];
        if (r.cores != null) metrics.push("CPU GigaAM · " + (r.busy_cores == null ? "" :
          r.busy_cores + " из ") + r.cores + " ядер");
        if (r.memory_mib != null) metrics.push("RAM · " + r.memory_mib +
          (r.capacity_mib == null ? "" : " из " + r.capacity_mib) + " МиБ");
        panel.querySelector("[data-asr-resources]").textContent = metrics.join("   ");
        connection.textContent = "";
      } catch {
        connection.textContent = "Статус временно недоступен. Повторяем соединение.";
      }
    }
    setTimeout(poll, 2000);
  };
  poll();
}

function prepareEditor() {
  const editor = document.querySelector("[data-asr-editor]");
  if (!editor) return;
  const field = editor.elements.body;
  const pending = editor.querySelector("[data-pending-edits]");
  function markChanges() {
    const changed = field.value !== field.defaultValue;
    editor.querySelector("button[type=submit]").disabled = !changed;
    document.querySelector("[data-meeting-request] button").disabled = changed;
    pending.textContent = changed ? "Сохраните правки, чтобы использовать их в TXT и протоколе." : "";
  }
  field.addEventListener("input", markChanges);
  markChanges();
}
prepareEditor();

function prepareMeeting() {
  const section = document.querySelector("[data-meeting-url]");
  if (!section) return;
  const stage = section.querySelector("[data-meeting-stage]");
  const error = section.querySelector("[data-meeting-error]");
  const connection = section.querySelector("[data-meeting-connection]");
  const downloads = section.querySelector("[data-meeting-downloads]");
  const requestForm = section.querySelector("[data-meeting-request]");

  const poll = async () => {
    if (!section.isConnected) return;
    if (!document.hidden) {
      try {
        const response = await fetch(section.dataset.meetingUrl, {cache: "no-store"});
        if (response.status === 404) {
          connection.textContent = "Запись больше недоступна. Проверьте её в разделе «Мои записи».";
          return;
        }
        if (!response.ok) throw new Error();
        const {meeting} = await response.json();
        if (!meeting) throw new Error();
        connection.textContent = "";
        if (stage.textContent !== meeting.stage) stage.textContent = meeting.stage;
        if (meeting.state === "done") {
          downloads.hidden = false;
          downloads.querySelector("[data-meeting-map]").hidden = !meeting.has_map;
          section.querySelector("[data-meeting-edited]").hidden = !meeting.edited;
          section.querySelector("[data-meeting-previous]").hidden = true;
          requestForm.hidden = !(meeting.edited || meeting.legacy);
          requestForm.querySelector("button").textContent = meeting.edited ? "Сформировать по правкам" : "Пересобрать протокол";
          return;
        }
        if (meeting.state === "failed") {
          error.textContent = meeting.error || "";
          error.hidden = !meeting.error;
          downloads.hidden = !meeting.has_protocol;
          downloads.querySelector("[data-meeting-map]").hidden = !meeting.has_map;
          section.querySelector("[data-meeting-edited]").hidden = !(meeting.has_protocol && meeting.edited);
          section.querySelector("[data-meeting-previous]").hidden = !meeting.has_protocol;
          requestForm.querySelector("button").textContent = "Повторить формирование";
          requestForm.hidden = false;
          return;
        }
      } catch {
        connection.textContent = "Не удалось проверить состояние протокола. Повторяем соединение.";
      }
    }
    setTimeout(poll, 2500);
  };
  poll();
}
prepareMeeting();
