"use strict";

(() => {
  const field = document.querySelector("input[type=file][data-file-drop]");
  if (!field) return;

  const picker = field.closest(".file-picker");
  const selection = picker.querySelector(".file-selection");
  const list = selection.querySelector("ul");
  const summary = selection.querySelector("[role=status]");
  const clear = selection.querySelector("[data-clear-files]");
  const number = new Intl.NumberFormat("ru", {maximumFractionDigits: 1});
  const error = document.getElementById(field.dataset.fileDropError);
  const overlay = document.createElement("div");
  overlay.className = "file-drop-overlay";
  overlay.hidden = true;
  overlay.setAttribute("aria-hidden", "true");
  const label = document.createElement("strong");
  label.textContent = field.multiple ? "Отпустите, чтобы выбрать файлы" : "Отпустите, чтобы выбрать запись";
  overlay.append(label);
  document.body.append(overlay);
  picker.querySelector(".file-invitation").hidden = false;

  const hasFiles = event => event.dataTransfer?.files.length > 0 ||
    Array.from(event.dataTransfer?.types || []).includes("Files");
  const busy = () => field.disabled || field.form.getAttribute("aria-busy") === "true";
  function size(bytes) {
    if (bytes < 1024) return bytes + " Б";
    if (bytes < 1048576) return number.format(bytes / 1024) + " КиБ";
    return number.format(bytes / 1048576) + " МиБ";
  }

  function showSelection() {
    const files = Array.from(field.files);
    list.replaceChildren();
    selection.hidden = !files.length;
    if (!files.length) {
      summary.textContent = "";
      return;
    }
    const total = files.reduce((sum, file) => sum + file.size, 0);
    summary.textContent = files.length > 1 ? "Файлов — " + files.length + " · " + size(total) : size(total);
    files.forEach((file, index) => {
      const row = document.createElement("li");
      const name = document.createElement("span");
      name.textContent = file.name;
      row.append(name);
      if (files.length > 1) {
        const info = document.createElement("small");
        info.textContent = size(file.size);
        const remove = document.createElement("button");
        remove.type = "button";
        remove.className = "quiet";
        remove.dataset.remove = index;
        remove.setAttribute("aria-label", "Убрать " + file.name);
        remove.textContent = "×";
        row.append(info, remove);
      }
      list.append(row);
    });
  }
  function changed() {
    field.dispatchEvent(new Event("input", {bubbles: true}));
    field.dispatchEvent(new Event("change", {bubbles: true}));
  }
  field.addEventListener("change", showSelection);
  field.form.addEventListener("reset", () => queueMicrotask(showSelection));
  clear.addEventListener("click", () => {
    if (busy()) return;
    field.value = "";
    changed();
    field.focus();
  });
  list.addEventListener("click", event => {
    const button = event.target.closest("[data-remove]");
    if (!button || busy()) return;
    const index = Number(button.dataset.remove);
    const keep = new DataTransfer();
    Array.from(field.files).forEach((file, i) => {
      if (i !== index) keep.items.add(file);
    });
    field.files = keep.files;
    changed();
    const next = list.children[Math.min(index, list.children.length - 1)];
    (next?.querySelector("button") || clear).focus();
  });
  showSelection();
  let depth = 0;
  function reset() {
    depth = 0;
    overlay.hidden = true;
  }

  function allowDrop(event) {
    event.preventDefault();
    const disabled = busy();
    event.dataTransfer.dropEffect = disabled ? "none" : "copy";
    overlay.hidden = disabled;
  }

  window.addEventListener("dragenter", event => {
    if (!hasFiles(event)) return;
    depth++;
    allowDrop(event);
  });
  window.addEventListener("dragover", event => {
    if (hasFiles(event)) allowDrop(event);
  });
  window.addEventListener("dragleave", () => {
    if (depth > 0) depth--;
    if (depth === 0) reset();
  });
  window.addEventListener("blur", reset);
  window.addEventListener("dragend", reset);

  window.addEventListener("drop", event => {
    reset();
    if (!hasFiles(event)) return;
    event.preventDefault();
    if (busy()) {
      error.textContent = "Дождитесь окончания обработки.";
      error.hidden = false;
      return;
    }

    const {files, items} = event.dataTransfer;
    const hasFolder = Array.from(items).some(item => item.webkitGetAsEntry?.()?.isDirectory);
    const details = field.closest("details");
    if (details) details.open = true;
    if (hasFolder || !files.length || (!field.multiple && files.length !== 1)) {
      error.textContent = field.multiple ? "Перетащите отдельные файлы из папки." : "Перетащите одну аудио- или видеозапись.";
      error.hidden = false;
      field.setAttribute("aria-invalid", "true");
    } else {
      field.files = files;
      changed();
    }
    field.focus();
  });
})();
