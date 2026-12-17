"""HTML <form> parser and RPC response builder for omp's extension_ui_request (method='form')."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Any, Literal

_WS_RE = re.compile(r"\s+")
_SKIP_TAGS = frozenset({"script", "style", "template", "noscript", "head", "title", "button"})
_HEADING_TAGS = frozenset({"h1", "h2", "h3", "h4", "h5", "h6", "summary"})
_BLOCK_TAGS = frozenset({"p", "div", "section", "article", "header", "footer", "li", "dt", "dd"})
_IGNORED_INPUT_TYPES = frozenset({"button", "file", "image", "reset", "submit"})


def _norm_ws(text: str) -> str:
    return _WS_RE.sub(" ", text).strip()


@dataclass(slots=True)
class FormOption:
    """One selectable option in a choice or booldeck control."""

    value: str
    label: str
    checked: bool = False
    disabled: bool = False


@dataclass(slots=True)
class FormFieldSpec:
    """Normalized question/control extracted from an omp AskTool HTML <form>."""

    name: str
    question: str
    kind: Literal["choice", "text", "bool"]
    options: list[FormOption] = field(default_factory=list)
    allow_multiple: bool = False
    input_type: str = "text"
    default_value: str = ""
    required: bool = False
    yes_label: str = "Yes"
    no_label: str = "No"

    def enabled_options(self) -> list[FormOption]:
        return [o for o in self.options if not o.disabled]

    def option_labels(self) -> list[str]:
        return [o.label for o in self.enabled_options()]

    def default_option_label(self) -> str | None:
        for opt in self.enabled_options():
            if opt.checked:
                return opt.label
        return None

    def to_dialog_dict(self) -> dict[str, Any]:
        """Convert to AskQuestionSpec dict consumed by mypai.desktop.dialog.parse_dialog_spec."""
        opts = self.option_labels()
        return {
            "id": self.name,
            "question": self.question,
            "options": opts,
            "allow_multiple": self.allow_multiple,
            "free_text": self.kind == "text" or not opts,
            "default_option": self.default_option_label(),
        }


@dataclass(slots=True)
class ParsedOmpForm:
    """Structured representation of an omp formDialog HTML <form>."""

    fields: list[FormFieldSpec] = field(default_factory=list)
    hidden: dict[str, str] = field(default_factory=dict)
    context_lines: list[str] = field(default_factory=list)


class _LabelForCollector(HTMLParser):
    """First pass: collect detached `<label for="id">text</label>` mappings."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.labels_by_for: dict[str, str] = {}
        self._active_for: str | None = None
        self._buf: list[str] = []
        self._has_nested_control = False
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in _SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return
        if t == "label":
            attr_map = {k.lower(): (v or "") for k, v in attrs}
            target = attr_map.get("for", "").strip()
            if target and target not in self.labels_by_for:
                self._active_for = target
                self._buf = []
                self._has_nested_control = False
        elif self._active_for is not None and t in ("input", "select", "textarea"):
            self._has_nested_control = True

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in _SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1
            return
        if t == "label" and self._active_for is not None:
            if not self._has_nested_control:
                text = _norm_ws("".join(self._buf))
                if text:
                    self.labels_by_for[self._active_for] = text
            self._active_for = None
            self._buf = []
            self._has_nested_control = False

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0 and self._active_for is not None:
            self._buf.append(data)


class _OmpFormParser(HTMLParser):
    """Second pass: extract fieldsets, legends, captions, controls, hidden inputs, and booldecks."""

    def __init__(self, labels_by_for: dict[str, str], *, has_form_tag: bool) -> None:
        super().__init__(convert_charrefs=True)
        self._labels_by_for = labels_by_for
        self._has_form_tag = has_form_tag
        self._in_form = not has_form_tag
        self._form_done = False

        self.fields: list[FormFieldSpec] = []
        self.hidden: dict[str, str] = {}
        self.context_lines: list[str] = []

        self._choice_groups: dict[tuple[str, str], FormFieldSpec] = {}
        self._skip_depth = 0
        self._fieldset_titles: list[str] = []
        self._last_caption: str = ""
        self._in_legend = False
        self._legend_buf: list[str] = []

        # Wrapping <label> state
        self._in_label = False
        self._label_for_skip = False
        self._label_buf: list[str] = []
        self._label_controls: list[tuple[str, dict[str, str | None]]] = []

        # Text capture for <p>, headings, <div>
        self._block_buf: list[str] = []

        # <select> / <option> state
        self._active_select: FormFieldSpec | None = None
        self._in_option = False
        self._option_attrs: dict[str, str | None] = {}
        self._option_buf: list[str] = []

        # <textarea> state
        self._active_textarea: FormFieldSpec | None = None
        self._textarea_buf: list[str] = []

        # <booldeck> / <card> state
        self._in_deck = False
        self._deck_yes = "Yes"
        self._deck_no = "No"
        self._in_card = False
        self._card_name = ""
        self._card_yes = "Yes"
        self._card_no = "No"
        self._card_buf: list[str] = []

    def _current_question_fallback(self, name: str) -> str:
        if self._last_caption:
            q = self._last_caption
            self._last_caption = ""
            return q
        for title in reversed(self._fieldset_titles):
            if title:
                return title
        return name.replace("_", " ").replace("-", " ").strip() or name

    def _flush_block_text(self) -> None:
        text = _norm_ws("".join(self._block_buf))
        self._block_buf.clear()
        if text:
            self._last_caption = text
            self.context_lines.append(text)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        attr_map: dict[str, str | None] = {k.lower(): v for k, v in attrs}

        if self._has_form_tag:
            if t == "form" and not self._form_done:
                self._in_form = True
                return
            if not self._in_form:
                return

        if t in _SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return

        if t == "booldeck":
            self._flush_block_text()
            self._in_deck = True
            self._deck_yes = _norm_ws(attr_map.get("yes") or "") or "Yes"
            self._deck_no = _norm_ws(attr_map.get("no") or "") or "No"
            return

        if t == "card" and self._in_deck:
            self._in_card = True
            self._card_name = (attr_map.get("name") or "").strip()
            self._card_yes = _norm_ws(attr_map.get("yes") or "") or self._deck_yes
            self._card_no = _norm_ws(attr_map.get("no") or "") or self._deck_no
            self._card_buf = []
            return

        if self._in_card:
            if t == "br":
                self._card_buf.append(" ")
            elif t == "img" and attr_map.get("alt"):
                self._card_buf.append(str(attr_map["alt"]))
            return

        if t == "fieldset":
            self._flush_block_text()
            self._fieldset_titles.append("")
            self._last_caption = ""
            return

        if t == "legend":
            self._flush_block_text()
            self._in_legend = True
            self._legend_buf = []
            return

        if t in _HEADING_TAGS or t in _BLOCK_TAGS:
            self._flush_block_text()
            return

        if t == "label":
            self._flush_block_text()
            target = (attr_map.get("for") or "").strip()
            if target and target in self._labels_by_for:
                self._label_for_skip = True
                return
            self._in_label = True
            self._label_buf = []
            self._label_controls = []
            return

        if t == "select":
            self._flush_block_text()
            if self._in_label:
                self._label_controls.append(("select", attr_map))
            self._start_select(attr_map, wrapping_label="")
            return

        if t == "option" and self._active_select is not None:
            self._in_option = True
            self._option_attrs = attr_map
            self._option_buf = []
            return

        if t == "textarea":
            self._flush_block_text()
            if self._in_label:
                self._label_controls.append(("textarea", attr_map))
            self._start_textarea(attr_map, wrapping_label="")
            return

        if t == "input":
            if self._in_label:
                self._label_controls.append(("input", attr_map))
            else:
                self._flush_block_text()
                self._process_input(attr_map, wrapping_label="")
            return

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if self._has_form_tag and t == "form" and self._in_form:
            self._flush_block_text()
            self._in_form = False
            self._form_done = True
            return
        if not self._in_form:
            return

        if t in _SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1
            return
        if self._skip_depth > 0:
            return

        if t == "card" and self._in_card:
            q_text = _norm_ws("".join(self._card_buf)) or self._card_name
            if self._card_name:
                self.fields.append(
                    FormFieldSpec(
                        name=self._card_name,
                        question=q_text,
                        kind="bool",
                        options=[
                            FormOption(value="true", label=self._card_yes),
                            FormOption(value="false", label=self._card_no),
                        ],
                        allow_multiple=False,
                        input_type="boolcard",
                        yes_label=self._card_yes,
                        no_label=self._card_no,
                    )
                )
            self._in_card = False
            self._card_buf = []
            return

        if t == "booldeck" and self._in_deck:
            self._in_deck = False
            return

        if t == "legend" and self._in_legend:
            title = _norm_ws("".join(self._legend_buf))
            self._in_legend = False
            self._legend_buf = []
            if self._fieldset_titles:
                self._fieldset_titles[-1] = title
            if title:
                self.context_lines.append(title)
            return

        if t == "fieldset" and self._fieldset_titles:
            self._flush_block_text()
            self._fieldset_titles.pop()
            self._last_caption = ""
            return

        if t in _HEADING_TAGS or t in _BLOCK_TAGS:
            self._flush_block_text()
            return

        if t == "option" and self._in_option and self._active_select is not None:
            label = _norm_ws("".join(self._option_buf))
            raw_val = self._option_attrs.get("value")
            value = raw_val if raw_val is not None else label
            self._active_select.options.append(
                FormOption(
                    value=value,
                    label=label or value,
                    checked="selected" in self._option_attrs,
                    disabled="disabled" in self._option_attrs,
                )
            )
            self._in_option = False
            self._option_buf = []
            self._option_attrs = {}
            return

        if t == "select" and self._active_select is not None:
            sel = self._active_select
            if not sel.allow_multiple and not any(o.checked for o in sel.options):
                for opt in sel.options:
                    if not opt.disabled:
                        opt.checked = True
                        break
            self._active_select = None
            return

        if t == "textarea" and self._active_textarea is not None:
            raw_val = "".join(self._textarea_buf)
            if raw_val.startswith("\r\n"):
                raw_val = raw_val[2:]
            elif raw_val.startswith("\n"):
                raw_val = raw_val[1:]
            self._active_textarea.default_value = raw_val
            self._active_textarea = None
            self._textarea_buf = []
            return

        if t == "label":
            if self._label_for_skip:
                self._label_for_skip = False
                return
            if self._in_label:
                label_text = _norm_ws("".join(self._label_buf))
                controls = list(self._label_controls)
                self._in_label = False
                self._label_buf = []
                self._label_controls = []
                if not controls:
                    if label_text:
                        self._block_buf.append(label_text)
                    return
                for ctrl_tag, ctrl_attrs in controls:
                    if ctrl_tag == "input":
                        self._process_input(ctrl_attrs, wrapping_label=label_text)
                    elif ctrl_tag in ("select", "textarea") and label_text:
                        ctrl_name = (ctrl_attrs.get("name") or "").strip()
                        for fld in reversed(self.fields):
                            if fld.name == ctrl_name:
                                fld.question = label_text
                                break

    def handle_data(self, data: str) -> None:
        if not self._in_form or self._skip_depth > 0 or self._label_for_skip:
            return
        if self._in_card:
            self._card_buf.append(data)
            return
        if self._in_legend:
            self._legend_buf.append(data)
            return
        if self._in_option:
            self._option_buf.append(data)
            return
        if self._active_textarea is not None:
            self._textarea_buf.append(data)
            return
        if self._in_label:
            self._label_buf.append(data)
            return
        self._block_buf.append(data)

    def _resolve_control_label(self, attrs: dict[str, str | None], wrapping_label: str) -> str:
        if wrapping_label:
            return wrapping_label
        ctrl_id = (attrs.get("id") or "").strip()
        if ctrl_id and ctrl_id in self._labels_by_for:
            return self._labels_by_for[ctrl_id]
        for key in ("aria-label", "title"):
            val = _norm_ws(attrs.get(key) or "")
            if val:
                return val
        return ""

    def _start_select(self, attrs: dict[str, str | None], *, wrapping_label: str) -> None:
        name = (attrs.get("name") or "").strip()
        if not name:
            return
        label = self._resolve_control_label(attrs, wrapping_label)
        question = label or self._current_question_fallback(name)
        fld = FormFieldSpec(
            name=name,
            question=question,
            kind="choice",
            options=[],
            allow_multiple="multiple" in attrs,
            input_type="select",
            required="required" in attrs,
        )
        self.fields.append(fld)
        self._active_select = fld

    def _start_textarea(self, attrs: dict[str, str | None], *, wrapping_label: str) -> None:
        name = (attrs.get("name") or "").strip()
        if not name:
            return
        label = self._resolve_control_label(attrs, wrapping_label)
        question = label or self._current_question_fallback(name)
        fld = FormFieldSpec(
            name=name,
            question=question,
            kind="text",
            input_type="textarea",
            required="required" in attrs,
        )
        self.fields.append(fld)
        self._active_textarea = fld

    def _process_input(self, attrs: dict[str, str | None], *, wrapping_label: str) -> None:
        input_type = (attrs.get("type") or "text").strip().lower()
        if input_type in _IGNORED_INPUT_TYPES:
            return
        name = (attrs.get("name") or "").strip()
        if not name:
            return
        raw_val = attrs.get("value")
        if input_type == "hidden":
            self.hidden[name] = raw_val or ""
            return

        label = self._resolve_control_label(attrs, wrapping_label)
        required = "required" in attrs

        if input_type in ("radio", "checkbox"):
            opt_value = raw_val if raw_val is not None else "on"
            opt_label = label or opt_value or name
            option = FormOption(
                value=opt_value,
                label=opt_label,
                checked="checked" in attrs,
                disabled="disabled" in attrs,
            )
            group_key = (input_type, name)
            existing = self._choice_groups.get(group_key)
            if existing is not None:
                existing.options.append(option)
                existing.required = existing.required or required
                return
            question = self._current_question_fallback(name)
            fld = FormFieldSpec(
                name=name,
                question=question,
                kind="choice",
                options=[option],
                allow_multiple=(input_type == "checkbox"),
                input_type=input_type,
                required=required,
            )
            self._choice_groups[group_key] = fld
            self.fields.append(fld)
            return

        question = label or self._current_question_fallback(name)
        self.fields.append(
            FormFieldSpec(
                name=name,
                question=question,
                kind="text",
                input_type=input_type,
                default_value=raw_val or "",
                required=required,
            )
        )


def parse_omp_form_html(html: str) -> ParsedOmpForm:
    """Parse an omp `AskTool` HTML `<form>` into structured fields, hidden inputs, and context."""
    collector = _LabelForCollector()
    collector.feed(html)
    collector.close()

    has_form_tag = bool(re.search(r"<form(?:\s|>)", html, re.IGNORECASE))
    parser = _OmpFormParser(collector.labels_by_for, has_form_tag=has_form_tag)
    parser.feed(html)
    parser.close()

    # For lone checkbox without an explicit fieldset/caption question, use its option label
    for fld in parser.fields:
        if (
            fld.kind == "choice"
            and len(fld.options) == 1
            and fld.question == fld.name.replace("_", " ").replace("-", " ").strip()
            and fld.options[0].label
        ):
            fld.question = fld.options[0].label

    return ParsedOmpForm(
        fields=parser.fields,
        hidden=parser.hidden,
        context_lines=parser.context_lines,
    )


def _coerce_numeric(raw: str) -> int | float | str:
    text = raw.strip()
    if not text:
        return ""
    try:
        num = float(text)
    except ValueError:
        return raw
    if num.is_integer() and "." not in text and "e" not in text.lower():
        return int(num)
    return num


def _match_option_value(field: FormFieldSpec, chosen: str) -> str:
    cleaned = chosen.strip()
    for opt in field.enabled_options():
        if cleaned == opt.value or cleaned == opt.label:
            return opt.value
    lowered = cleaned.lower()
    for opt in field.enabled_options():
        if lowered == opt.label.lower() or lowered == opt.value.lower():
            return opt.value
    return cleaned


def build_form_data(form: ParsedOmpForm, answers: dict[str, Any]) -> dict[str, Any]:
    """Convert collected principal answers into omp's HtmlFormData (`data` payload)."""
    data: dict[str, Any] = dict(form.hidden)
    for fld in form.fields:
        if fld.name not in answers:
            continue
        raw = answers[fld.name]
        if raw is None:
            continue

        if fld.kind == "bool":
            if isinstance(raw, bool):
                data[fld.name] = raw
                continue
            val_str = str(raw[0] if isinstance(raw, list) and raw else raw).strip().lower()
            if val_str in (fld.yes_label.lower(), "yes", "true", "1", "y", "ja"):
                data[fld.name] = True
            elif val_str in (fld.no_label.lower(), "no", "false", "0", "n", "nein"):
                data[fld.name] = False
            continue

        if fld.kind == "choice":
            is_array = fld.allow_multiple and len(fld.options) > 1
            if isinstance(raw, list):
                items = [_match_option_value(fld, str(x)) for x in raw if str(x).strip()]
            elif isinstance(raw, str) and raw.strip():
                items = [_match_option_value(fld, raw)]
            else:
                items = []
            if is_array:
                data[fld.name] = items
            elif items:
                data[fld.name] = items[0]
            continue

        # Text / numeric input
        text_val = (
            ", ".join(str(x) for x in raw if str(x).strip()) if isinstance(raw, list) else str(raw)
        )
        if fld.input_type in ("number", "range"):
            data[fld.name] = _coerce_numeric(text_val)
        else:
            data[fld.name] = text_val

    return data


def build_ui_data_response(req_id: str, data: dict[str, Any]) -> dict[str, Any]:
    """Build omp DataUiResponse frame answering a `form` request."""
    return {"type": "extension_ui_response", "id": req_id, "data": data}


def build_ui_cancel_response(req_id: str, *, timed_out: bool = False) -> dict[str, Any]:
    """Build omp CancelUiResponse frame cancelling or timing out a `form` request."""
    frame: dict[str, Any] = {"type": "extension_ui_response", "id": req_id, "cancelled": True}
    if timed_out:
        frame["timedOut"] = True
    return frame


def to_ui_surface(
    parsed: ParsedOmpForm,
    *,
    surface_id: str,
    title: str | None = None,
) -> dict[str, Any]:
    """Convert a ``ParsedOmpForm`` (HTML ``<form>`` / ``<booldeck>``) to a canonical A2UI v0.8 dict."""
    from mypai.gateway.ui_surface import (
        ChoiceGroupComponent,
        ChoiceOption,
        TextComponent,
        TextInputComponent,
        ToggleComponent,
        UiAction,
        UiComponent,
        UiSurface,
    )

    components: list[UiComponent] = []
    field_questions = {fld.question.strip() for fld in parsed.fields if fld.question.strip()}
    clean_title = title.strip() if isinstance(title, str) and title.strip() else None

    for line in parsed.context_lines:
        clean_line = line.strip()
        if not clean_line or clean_line == clean_title or clean_line in field_questions:
            continue
        components.append(TextComponent(text=clean_line, tone="muted"))

    seen_ids: set[str] = set()
    for fld in parsed.fields:
        ctrl_id = fld.name.strip()
        if not ctrl_id or ctrl_id in seen_ids:
            continue
        seen_ids.add(ctrl_id)
        label = fld.question.strip() or ctrl_id

        if fld.kind == "bool":
            default_bool = any(o.checked and o.value.lower() == "true" for o in fld.options)
            has_custom_labels = (fld.yes_label, fld.no_label) != ("Yes", "No")
            components.append(
                ToggleComponent(
                    id=ctrl_id,
                    label=label,
                    description=f"{fld.yes_label} / {fld.no_label}" if has_custom_labels else None,
                    default=default_bool,
                )
            )
            continue

        if fld.kind == "choice":
            enabled = fld.enabled_options()
            deduped_opts: list[ChoiceOption] = []
            seen_vals: set[str] = set()
            for opt in enabled:
                val = opt.value.strip() or opt.label.strip()
                lbl = opt.label.strip() or val
                if not val or val in seen_vals:
                    continue
                seen_vals.add(val)
                deduped_opts.append(ChoiceOption(value=val, label=lbl))

            if deduped_opts:
                if fld.allow_multiple:
                    checked_vals = [
                        (o.value.strip() or o.label.strip())
                        for o in enabled
                        if o.checked and (o.value.strip() or o.label.strip()) in seen_vals
                    ]
                    default_choice: str | list[str] | None = checked_vals or None
                else:
                    checked_single = next(
                        (
                            (o.value.strip() or o.label.strip())
                            for o in enabled
                            if o.checked and (o.value.strip() or o.label.strip()) in seen_vals
                        ),
                        None,
                    )
                    default_choice = checked_single
                components.append(
                    ChoiceGroupComponent(
                        id=ctrl_id,
                        label=label,
                        options=deduped_opts,
                        multiple=fld.allow_multiple,
                        required=fld.required,
                        default=default_choice,
                    )
                )
                continue

        components.append(
            TextInputComponent(
                id=ctrl_id,
                label=label,
                multiline=(fld.input_type == "textarea"),
                required=fld.required,
                default=fld.default_value,
            )
        )

    surface = UiSurface(
        version="a2ui/0.8",
        surface_id=surface_id.strip() or "form",
        title=clean_title,
        components=components,
        actions=[
            UiAction(id="submit", label="Submit", style="primary"),
            UiAction(id="cancel", label="Cancel", style="default"),
        ],
    )
    return surface.model_dump(mode="json")
