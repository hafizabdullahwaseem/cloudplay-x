// A multi-step-friendly dialog (ui.js modal() is promise/fixed-actions only).
import { h, btn, toast, withAuth } from "../../ui.js";
import { describeError } from "../../api.js";

// openDialog({ title, size, onDismiss }) -> { body, foot, setTitle, close, isOpen }
// onDismiss runs on Escape/backdrop-cancel; it may call close() itself.
export function openDialog({ title, size = "md", onDismiss } = {}) {
  const titleEl = h("div", { class: "dlg-h" }, title || "");
  const body = h("div", { class: "dlg-b" });
  const foot = h("div", { class: "dlg-f" });
  const dlg = h("dialog", { class: `dlg-${size}`, "aria-label": title || "Dialog" }, titleEl, body, foot);
  let open = true;
  const api = {
    body, foot, el: dlg,
    setTitle(t) { titleEl.textContent = t; dlg.setAttribute("aria-label", t); },
    isOpen: () => open,
    close() { if (!open) return; open = false; try { dlg.close(); } catch { /* already closed */ } dlg.remove(); },
  };
  dlg.addEventListener("cancel", (e) => { e.preventDefault(); if (onDismiss) onDismiss(api); else api.close(); });
  document.body.append(dlg);
  dlg.showModal();
  return api;
}

// Run an async action: disables the button, reports errors as toasts. Returns result or null.
export async function act(button, fn, { success, quiet = false } = {}) {
  if (button) button.disabled = true;
  try {
    const res = await withAuth(fn);
    if (success) toast(typeof success === "function" ? success(res) : success, "ok");
    return res;
  } catch (err) {
    if (!quiet) toast(describeError(err), "bad", 8000);
    return null;
  } finally { if (button) button.disabled = false; }
}

export function field(label, input, { help, err, id } = {}) {
  const lab = h("label", { for: id || null }, label);
  return h("div", { class: "field" }, lab, input, help ? h("div", { class: "help" }, help) : null, err ? h("div", { class: "err" }, err) : null);
}
export function textInput(value, { id, placeholder, type = "text", maxlength, onInput, autocomplete } = {}) {
  const i = h("input", { class: "input", type, id: id || null, value: value ?? "", placeholder: placeholder || null,
    maxlength: maxlength || null, autocomplete: autocomplete || (type === "password" ? "new-password" : "off"), spellcheck: "false" });
  if (onInput) i.addEventListener("input", () => onInput(i.value));
  return i;
}
export function selectInput(options, value, onChange, id) {
  const s = h("select", { class: "input", id: id || null }, options.map((o) => h("option", { value: o.value }, o.label ?? o.value)));
  s.value = value;
  if (onChange) s.addEventListener("change", () => onChange(s.value));
  return s;
}
export function checkbox(label, checked, onChange, help) {
  const c = h("input", { type: "checkbox" });
  c.checked = !!checked;
  c.addEventListener("change", () => onChange(c.checked));
  return h("label", { class: "check" }, c, h("span", null, label, help ? h("span", { class: "help" }, ` ${help}`) : null));
}
export const stepper = (steps, labels, cur) => h("ol", { class: "steps", "aria-label": "Progress" },
  steps.map((s, i) => h("li", { class: s === cur ? "active" : steps.indexOf(cur) > i ? "done" : "", "aria-current": s === cur ? "step" : null },
    h("b", null, String(i + 1)), h("span", null, labels[s] || s))));
export { btn };
