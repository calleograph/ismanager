"use strict";

(() => {
  const field = document.querySelector("input[type=file][data-file-drop]");
  if (!field) return;

  const hint = document.getElementById(field.dataset.fileDropHint);
  const error = document.getElementById(field.dataset.fileDropError);
  const overlay = document.createElement("div");
  overlay.className = "file-drop-overlay";
  overlay.hidden = true;
  overlay.setAttribute("aria-hidden", "true");
  const label = document.createElement("strong");
  label.textContent = field.multiple ? "Отпустите, чтобы выбрать файлы" : "Отпустите, чтобы выбрать запись";
  overlay.append(label);
  document.body.append(overlay);
  hint.hidden = false;

  const hasFiles = event => event.dataTransfer?.files.length > 0 ||
    Array.from(event.dataTransfer?.types || []).includes("Files");
  const busy = () => field.disabled || field.form.getAttribute("aria-busy") === "true";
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
    if (busy()) return;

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
      field.dispatchEvent(new Event("input", {bubbles: true}));
      field.dispatchEvent(new Event("change", {bubbles: true}));
    }
    field.focus();
  });
})();
