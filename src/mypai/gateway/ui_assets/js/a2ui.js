const ALLOWED_TYPES = new Set([
  "card",
  "section",
  "text",
  "badge",
  "kv_table",
  "list",
  "choice_group",
  "text_input",
  "toggle",
  "action_bar",
  "divider",
]);

const INTERACTIVE_TYPES = new Set([
  "choice_group",
  "text_input",
  "toggle",
  "action_bar",
]);

const TONE_CLASSES = new Set(["muted", "accent", "ok", "warn", "bad"]);

const ACTION_STYLE_CLASS = {
  default: "btn",
  secondary: "btn",
  primary: "btn btn-accent",
  accent: "btn btn-accent",
  ok: "btn btn-ok",
  warn: "btn btn-warn",
  danger: "btn btn-bad",
  bad: "btn btn-bad",
};

function defaultEl(tag, attrs, ...children) {
  const node = document.createElement(tag);
  if (attrs) {
    for (const [k, v] of Object.entries(attrs)) {
      if (v === null || v === undefined || v === false) continue;
      if (k === "className") node.className = v;
      else if (k === "text") node.textContent = String(v);
      else if (k.startsWith("on") && typeof v === "function") node.addEventListener(k.slice(2).toLowerCase(), v);
      else node.setAttribute(k, v === true ? "" : String(v));
    }
  }
  for (const ch of children) {
    if (ch === null || ch === undefined || ch === false) continue;
    if (typeof ch === "string" || typeof ch === "number") node.appendChild(document.createTextNode(String(ch)));
    else node.appendChild(ch);
  }
  return node;
}

function normalizeChoiceOptions(rawOptions) {
  if (!Array.isArray(rawOptions)) return [];
  return rawOptions
    .map((opt) => {
      if (opt && typeof opt === "object") {
        const val = opt.value !== undefined ? String(opt.value) : String(opt.label ?? "");
        const lbl = opt.label !== undefined ? String(opt.label) : val;
        return { value: val, label: lbl };
      }
      const s = String(opt);
      return { value: s, label: s };
    })
    .filter((o) => o.value !== "" || o.label !== "");
}

function normalizeKvRows(rawRows) {
  if (!Array.isArray(rawRows)) return [];
  const out = [];
  for (const row of rawRows) {
    if (Array.isArray(row) && row.length >= 2) {
      out.push([String(row[0] ?? ""), String(row[1] ?? "")]);
    } else if (row && typeof row === "object") {
      out.push([String(row.key ?? row.label ?? ""), String(row.value ?? "")]);
    }
  }
  return out;
}

function makeDomId(prefix, suffix) {
  const cleanSuffix = String(suffix || "field").replace(/[^A-Za-z0-9_-]/g, "_");
  return prefix ? `${prefix}-${cleanSuffix}` : cleanSuffix;
}

export function renderUiSurface(
  surface,
  { el = defaultEl, readOnly = false, onSubmit = null, inputPrefix = "", valuesMap = null } = {},
) {
  const make = typeof el === "function" ? el : defaultEl;
  if (!surface || typeof surface !== "object" || Array.isArray(surface)) {
    return make("div", { className: "a2ui-fallback", text: "Invalid UI surface payload." });
  }

  const root = make("div", {
    className: "a2ui-surface" + (readOnly ? " readonly" : ""),
    "data-surface-id": surface.surface_id ? String(surface.surface_id) : "",
  });

  if (surface.title) {
    root.appendChild(make("div", { className: "a2ui-surface-title", text: String(surface.title) }));
  }

  const values = Object.create(null);
  const controls = [];
  const actionButtons = [];
  const errorBox = make("div", { className: "a2ui-error", hidden: true });

  function stateKey(fieldId) {
    return inputPrefix ? `${inputPrefix}:${fieldId}` : null;
  }

  function readStored(fieldId, fallback) {
    const k = stateKey(fieldId);
    if (valuesMap && k && valuesMap.has(k)) {
      return valuesMap.get(k);
    }
    return fallback;
  }

  function writeStored(fieldId, val) {
    values[fieldId] = val;
    const k = stateKey(fieldId);
    if (valuesMap && k) {
      valuesMap.set(k, val);
    }
  }

  function clearError() {
    errorBox.textContent = "";
    errorBox.hidden = true;
  }

  function showError(msg, focusNode) {
    errorBox.textContent = msg;
    errorBox.hidden = false;
    if (focusNode && typeof focusNode.focus === "function") {
      focusNode.focus({ preventScroll: true });
    }
  }

  async function handleAction(actionId) {
    clearError();
    const skipRequired = actionId === "cancel" || actionId === "deny";
    if (!skipRequired) {
      for (const ctrl of controls) {
        if (!ctrl.required) continue;
        const val = values[ctrl.id];
        const empty = ctrl.kind === "choice_group"
          ? (ctrl.multiple ? (!Array.isArray(val) || val.length === 0) : (val === null || val === undefined || val === ""))
          : (typeof val !== "string" || val.trim() === "");
        if (empty) {
          showError(`Required field missing: ${ctrl.label}`, ctrl.focusNode);
          return;
        }
      }
    }

    if (typeof onSubmit !== "function") return;
    const payload = {};
    for (const [k, v] of Object.entries(values)) {
      if (v !== undefined && v !== null) payload[k] = Array.isArray(v) ? v.slice() : v;
    }

    for (const btn of actionButtons) btn.disabled = true;
    try {
      await onSubmit(actionId, payload);
    } finally {
      for (const btn of actionButtons) btn.disabled = false;
    }
  }

  function renderActionBar(actions) {
    if (!Array.isArray(actions) || actions.length === 0) return null;
    const bar = make("div", { className: "a2ui-action-bar" });
    for (const act of actions) {
      if (!act || typeof act !== "object") continue;
      const actId = String(act.id ?? "");
      if (!actId) continue;
      const label = String(act.label ?? actId);
      const cls = ACTION_STYLE_CLASS[String(act.style || "default")] || "btn";
      const btn = make("button", {
        type: "button",
        className: cls,
        text: label,
        onClick: () => handleAction(actId),
      });
      actionButtons.push(btn);
      bar.appendChild(btn);
    }
    return bar.childNodes.length ? bar : null;
  }

  function renderComponent(comp, depth = 0) {
    if (!comp || typeof comp !== "object" || Array.isArray(comp)) {
      return make("div", { className: "a2ui-fallback", text: "Invalid component" });
    }
    if (depth > 16) {
      return make("div", { className: "a2ui-fallback", text: "Component nesting limit reached" });
    }

    const type = String(comp.type ?? "");
    if (!ALLOWED_TYPES.has(type)) {
      return make("div", {
        className: "a2ui-fallback",
        text: `[Unsupported component: ${type || "unknown"}]`,
      });
    }

    if (readOnly && INTERACTIVE_TYPES.has(type)) {
      return null;
    }

    if (type === "card" || type === "section") {
      const box = make("div", { className: type === "card" ? "a2ui-card" : "a2ui-section" });
      if (comp.title) {
        box.appendChild(make("div", {
          className: type === "card" ? "a2ui-card-title" : "a2ui-section-title",
          text: String(comp.title),
        }));
      }
      if (type === "card" && comp.subtitle) {
        box.appendChild(make("div", { className: "a2ui-card-subtitle", text: String(comp.subtitle) }));
      }
      const children = Array.isArray(comp.children) ? comp.children : [];
      for (const ch of children) {
        const node = renderComponent(ch, depth + 1);
        if (node) box.appendChild(node);
      }
      return box;
    }

    if (type === "text") {
      const tone = TONE_CLASSES.has(String(comp.tone)) ? ` tone-${comp.tone}` : "";
      const mono = comp.monospace ? " a2ui-mono" : "";
      const content = comp.text !== undefined ? comp.text : (comp.value ?? "");
      return make("div", {
        className: "a2ui-text" + tone + mono,
        text: String(content),
      });
    }

    if (type === "badge") {
      const tone = TONE_CLASSES.has(String(comp.tone)) ? ` ${comp.tone}` : "";
      const lbl = comp.label !== undefined ? comp.label : (comp.text ?? "");
      return make("span", { className: "badge" + tone, text: String(lbl) });
    }

    if (type === "kv_table") {
      const rows = normalizeKvRows(comp.rows);
      const tbody = make("tbody");
      for (const [k, v] of rows) {
        tbody.appendChild(make("tr", null,
          make("th", { text: k }),
          make("td", { text: v }),
        ));
      }
      return make("table", { className: "a2ui-kv" }, tbody);
    }

    if (type === "list") {
      const items = Array.isArray(comp.items) ? comp.items : [];
      const tag = comp.ordered ? "ol" : "ul";
      const listNode = make(tag, { className: "a2ui-list" });
      for (const item of items) {
        const text = item && typeof item === "object"
          ? String(item.text ?? item.label ?? JSON.stringify(item))
          : String(item ?? "");
        listNode.appendChild(make("li", { text }));
      }
      return listNode;
    }

    if (type === "divider") {
      return make("hr", { className: "a2ui-divider" });
    }

    if (type === "action_bar") {
      return renderActionBar(comp.actions);
    }

    if (type === "choice_group") {
      const fieldId = String(comp.id ?? comp.name ?? "");
      if (!fieldId) {
        return make("div", { className: "a2ui-fallback", text: "[choice_group missing id]" });
      }
      const multiple = Boolean(comp.multiple);
      const required = Boolean(comp.required);
      const label = String(comp.label ?? fieldId);
      const options = normalizeChoiceOptions(comp.options);

      let initial;
      if (multiple) {
        const defArr = Array.isArray(comp.default)
          ? comp.default.map(String)
          : (comp.default !== null && comp.default !== undefined && comp.default !== "" ? [String(comp.default)] : []);
        const stored = readStored(fieldId, defArr);
        initial = Array.isArray(stored) ? stored.map(String) : defArr;
      } else {
        const defVal = comp.default !== null && comp.default !== undefined && !Array.isArray(comp.default)
          ? String(comp.default)
          : null;
        const stored = readStored(fieldId, defVal);
        initial = stored !== undefined ? stored : defVal;
      }
      writeStored(fieldId, initial);

      const fieldset = make("fieldset", { className: "a2ui-choice-group" });
      const legend = make("legend", { text: label + (required ? " *" : "") });
      fieldset.appendChild(legend);

      const groupName = makeDomId(inputPrefix || "a2ui", fieldId);
      const inputNodes = [];

      options.forEach((opt, idx) => {
        const domId = makeDomId(groupName, String(idx));
        const isChecked = multiple
          ? Array.isArray(values[fieldId]) && values[fieldId].includes(opt.value)
          : values[fieldId] === opt.value;
        const inp = make("input", {
          id: domId,
          type: multiple ? "checkbox" : "radio",
          name: groupName,
          value: opt.value,
          checked: isChecked,
        });
        inp.checked = isChecked;
        inp.addEventListener("change", () => {
          clearError();
          if (multiple) {
            const selected = inputNodes.filter((n) => n.checked).map((n) => n.value);
            writeStored(fieldId, selected);
          } else if (inp.checked) {
            writeStored(fieldId, opt.value);
          }
        });
        inputNodes.push(inp);
        fieldset.appendChild(
          make("label", { className: "a2ui-choice-option", for: domId },
            inp,
            make("span", { text: opt.label }),
          ),
        );
      });

      controls.push({
        id: fieldId,
        kind: "choice_group",
        label,
        multiple,
        required,
        focusNode: inputNodes[0] || null,
      });
      return fieldset;
    }

    if (type === "text_input") {
      const fieldId = String(comp.id ?? comp.name ?? "");
      if (!fieldId) {
        return make("div", { className: "a2ui-fallback", text: "[text_input missing id]" });
      }
      const required = Boolean(comp.required);
      const multiline = Boolean(comp.multiline);
      const label = String(comp.label ?? fieldId);
      const domId = makeDomId(inputPrefix || "a2ui", fieldId);
      const defText = comp.default !== null && comp.default !== undefined ? String(comp.default) : "";
      const stored = readStored(fieldId, defText);
      const initial = typeof stored === "string" ? stored : defText;
      writeStored(fieldId, initial);

      const inputEl = make(multiline ? "textarea" : "input", {
        id: domId,
        className: "a2ui-input" + (multiline ? " multiline" : ""),
        type: multiline ? null : "text",
        rows: multiline ? 3 : null,
        placeholder: comp.placeholder ? String(comp.placeholder) : null,
        required: required || null,
      });
      inputEl.value = initial;
      inputEl.addEventListener("input", () => {
        clearError();
        writeStored(fieldId, inputEl.value);
      });

      controls.push({
        id: fieldId,
        kind: "text_input",
        label,
        multiple: false,
        required,
        focusNode: inputEl,
      });

      return make("div", { className: "a2ui-field" },
        make("label", { className: "a2ui-field-label", for: domId, text: label + (required ? " *" : "") }),
        inputEl,
      );
    }

    if (type === "toggle") {
      const fieldId = String(comp.id ?? comp.name ?? "");
      if (!fieldId) {
        return make("div", { className: "a2ui-fallback", text: "[toggle missing id]" });
      }
      const label = String(comp.label ?? fieldId);
      const domId = makeDomId(inputPrefix || "a2ui", fieldId);
      const stored = readStored(fieldId, Boolean(comp.default));
      const initial = Boolean(stored);
      writeStored(fieldId, initial);

      const inp = make("input", {
        id: domId,
        type: "checkbox",
        role: "switch",
        checked: initial,
      });
      inp.checked = initial;
      inp.addEventListener("change", () => {
        clearError();
        writeStored(fieldId, Boolean(inp.checked));
      });

      controls.push({
        id: fieldId,
        kind: "toggle",
        label,
        multiple: false,
        required: false,
        focusNode: inp,
      });

      const wrapper = make("label", { className: "a2ui-toggle", for: domId },
        make("span", { className: "a2ui-toggle-row" },
          inp,
          make("span", { text: label }),
        ),
      );
      if (comp.description) {
        wrapper.appendChild(make("span", { className: "a2ui-toggle-desc", text: String(comp.description) }));
      }
      return wrapper;
    }

    return make("div", {
      className: "a2ui-fallback",
      text: `[Unsupported component: ${type}]`,
    });
  }

  const components = Array.isArray(surface.components) ? surface.components : [];
  for (const comp of components) {
    const node = renderComponent(comp, 0);
    if (node) root.appendChild(node);
  }

  if (!readOnly) {
    root.appendChild(errorBox);
    const topBar = renderActionBar(surface.actions);
    if (topBar) root.appendChild(topBar);
  }

  return root;
}
