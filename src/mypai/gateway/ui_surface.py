"""Canonical A2UI v0.8 (UiSurface) schema, read-only sanitizer, and submission validator."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from mypai.gateway.ids import short_handle

UI_SURFACE_VERSION = "a2ui/0.8"

TextTone = Literal["default", "muted", "accent", "ok", "warn", "bad"]
BadgeTone = Literal["default", "accent", "ok", "warn", "bad"]
ActionStyle = Literal["default", "primary", "ok", "warn", "danger"]

INTERACTIVE_COMPONENT_TYPES: frozenset[str] = frozenset(
    {"choice_group", "text_input", "toggle", "action_bar"}
)
ALLOWED_COMPONENT_TYPES: frozenset[str] = frozenset(
    {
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
    }
)
MAX_SURFACE_DEPTH = 12


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class UiAction(_StrictModel):
    """Action button declared in an action_bar or top-level surface actions list."""

    id: str = Field(min_length=1)
    label: str = Field(min_length=1)
    style: ActionStyle = "default"


class KvRow(_StrictModel):
    """Single key/value row in a kv_table (accepts {"key", "value"} or [key, value])."""

    key: str
    value: str

    @model_validator(mode="before")
    @classmethod
    def _coerce_pair(cls, raw: Any) -> Any:
        if isinstance(raw, (list, tuple)):
            if len(raw) != 2:
                raise ValueError(
                    "kv_table row tuple/list must have exactly 2 elements [key, value]"
                )
            return {"key": str(raw[0]), "value": str(raw[1])}
        if isinstance(raw, dict):
            if "key" in raw and "value" in raw:
                return {"key": str(raw["key"]), "value": str(raw["value"])}
        return raw


class ChoiceOption(_StrictModel):
    """Option in a choice_group (accepts {"value", "label"} or plain string)."""

    value: str = Field(min_length=1)
    label: str = Field(min_length=1)

    @model_validator(mode="before")
    @classmethod
    def _coerce_option(cls, raw: Any) -> Any:
        if isinstance(raw, str):
            text = raw.strip()
            return {"value": text, "label": text}
        if isinstance(raw, dict):
            if "value" in raw and "label" not in raw:
                val = str(raw["value"])
                return {"value": val, "label": val}
            if "label" in raw and "value" not in raw:
                lbl = str(raw["label"])
                return {"value": lbl, "label": lbl}
        return raw


class TextComponent(_StrictModel):
    type: Literal["text"] = "text"
    text: str
    tone: TextTone = "default"
    monospace: bool = False


class BadgeComponent(_StrictModel):
    type: Literal["badge"] = "badge"
    label: str = Field(min_length=1)
    tone: BadgeTone = "default"


class KvTableComponent(_StrictModel):
    type: Literal["kv_table"] = "kv_table"
    rows: list[KvRow] = Field(default_factory=list)


class ListComponent(_StrictModel):
    type: Literal["list"] = "list"
    items: list[str] = Field(default_factory=list)
    ordered: bool = False


class ChoiceGroupComponent(_StrictModel):
    type: Literal["choice_group"] = "choice_group"
    id: str = Field(min_length=1)
    label: str = Field(min_length=1)
    options: list[ChoiceOption] = Field(min_length=1)
    multiple: bool = False
    required: bool = False
    default: str | list[str] | None = None

    @model_validator(mode="after")
    def _validate_options_and_default(self) -> ChoiceGroupComponent:
        valid_values = [opt.value for opt in self.options]
        if len(set(valid_values)) != len(valid_values):
            raise ValueError(f"choice_group {self.id!r} contains duplicate option values")
        if self.default is None:
            return self
        valid_set = set(valid_values)
        if self.multiple:
            if isinstance(self.default, str):
                if self.default not in valid_set:
                    raise ValueError(
                        f"choice_group {self.id!r} default {self.default!r} not in options"
                    )
                self.default = [self.default]
            else:
                for val in self.default:
                    if val not in valid_set:
                        raise ValueError(
                            f"choice_group {self.id!r} default value {val!r} not in options"
                        )
        else:
            if isinstance(self.default, list):
                raise ValueError(
                    f"Single-select choice_group {self.id!r} default must be a string, not a list"
                )
            if self.default not in valid_set:
                raise ValueError(
                    f"choice_group {self.id!r} default {self.default!r} not in options"
                )
        return self


class TextInputComponent(_StrictModel):
    type: Literal["text_input"] = "text_input"
    id: str = Field(min_length=1)
    label: str = Field(min_length=1)
    placeholder: str | None = None
    multiline: bool = False
    required: bool = False
    default: str = ""


class ToggleComponent(_StrictModel):
    type: Literal["toggle"] = "toggle"
    id: str = Field(min_length=1)
    label: str = Field(min_length=1)
    description: str | None = None
    default: bool = False


class ActionBarComponent(_StrictModel):
    type: Literal["action_bar"] = "action_bar"
    actions: list[UiAction] = Field(default_factory=list)


class DividerComponent(_StrictModel):
    type: Literal["divider"] = "divider"


class CardComponent(_StrictModel):
    type: Literal["card"] = "card"
    title: str | None = None
    subtitle: str | None = None
    children: list[UiComponent] = Field(default_factory=list)


class SectionComponent(_StrictModel):
    type: Literal["section"] = "section"
    title: str | None = None
    children: list[UiComponent] = Field(default_factory=list)


UiComponent = Annotated[
    CardComponent
    | SectionComponent
    | TextComponent
    | BadgeComponent
    | KvTableComponent
    | ListComponent
    | ChoiceGroupComponent
    | TextInputComponent
    | ToggleComponent
    | ActionBarComponent
    | DividerComponent,
    Field(discriminator="type"),
]

InputComponent = ChoiceGroupComponent | TextInputComponent | ToggleComponent


class UiSurface(_StrictModel):
    """Canonical A2UI v0.8 declarative UI surface payload."""

    version: Literal["a2ui/0.8"] = "a2ui/0.8"
    surface_id: str = Field(min_length=1)
    title: str | None = None
    components: list[UiComponent] = Field(default_factory=list)
    actions: list[UiAction] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_structure(self) -> UiSurface:
        seen_control_ids: set[str] = set()
        _walk_and_check_depth(self.components, depth=1, seen_control_ids=seen_control_ids)
        return self


def _walk_and_check_depth(
    components: list[UiComponent],
    *,
    depth: int,
    seen_control_ids: set[str],
) -> None:
    if depth > MAX_SURFACE_DEPTH:
        raise ValueError(f"UiSurface nesting exceeds maximum depth ({MAX_SURFACE_DEPTH})")
    for comp in components:
        if isinstance(comp, (ChoiceGroupComponent, TextInputComponent, ToggleComponent)):
            if comp.id in seen_control_ids:
                raise ValueError(f"Duplicate interactive control id {comp.id!r} in UiSurface")
            seen_control_ids.add(comp.id)
        elif isinstance(comp, (CardComponent, SectionComponent)):
            _walk_and_check_depth(
                comp.children,
                depth=depth + 1,
                seen_control_ids=seen_control_ids,
            )


CardComponent.model_rebuild()
SectionComponent.model_rebuild()
UiSurface.model_rebuild()


def parse_ui_surface(raw: UiSurface | dict[str, Any]) -> UiSurface:
    """Validate and return a canonical UiSurface (strictly enforcing the 11-type allowlist)."""
    if isinstance(raw, UiSurface):
        return raw
    if not isinstance(raw, dict):
        raise ValueError("UiSurface payload must be a JSON object")
    return UiSurface.model_validate(raw)


def _strip_components(components: list[UiComponent]) -> list[UiComponent]:
    out: list[UiComponent] = []
    for comp in components:
        if comp.type in INTERACTIVE_COMPONENT_TYPES:
            continue
        if isinstance(comp, CardComponent):
            out.append(
                CardComponent(
                    title=comp.title,
                    subtitle=comp.subtitle,
                    children=_strip_components(comp.children),
                )
            )
        elif isinstance(comp, SectionComponent):
            out.append(
                SectionComponent(
                    title=comp.title,
                    children=_strip_components(comp.children),
                )
            )
        else:
            out.append(comp)
    return out


def strip_interactive_controls(surface: UiSurface | dict[str, Any]) -> UiSurface:
    """Return a read-only copy of ``surface`` with interactive inputs and actions stripped."""
    parsed = parse_ui_surface(surface)
    return UiSurface(
        version=parsed.version,
        surface_id=parsed.surface_id,
        title=parsed.title,
        components=_strip_components(parsed.components),
        actions=[],
    )


def collect_surface_controls(surface: UiSurface) -> dict[str, InputComponent]:
    """Collect all interactive input controls keyed by their control id."""
    controls: dict[str, InputComponent] = {}

    def _visit(items: list[UiComponent]) -> None:
        for comp in items:
            if isinstance(comp, (ChoiceGroupComponent, TextInputComponent, ToggleComponent)):
                controls[comp.id] = comp
            elif isinstance(comp, (CardComponent, SectionComponent)):
                _visit(comp.children)

    _visit(surface.components)
    return controls


def collect_surface_actions(surface: UiSurface) -> dict[str, UiAction]:
    """Collect all declared actions from action_bar components and top-level actions."""
    actions: dict[str, UiAction] = {}

    def _visit(items: list[UiComponent]) -> None:
        for comp in items:
            if isinstance(comp, ActionBarComponent):
                for act in comp.actions:
                    actions[act.id] = act
            elif isinstance(comp, (CardComponent, SectionComponent)):
                _visit(comp.children)

    _visit(surface.components)
    for act in surface.actions:
        actions[act.id] = act
    return actions


def _coerce_bool(control_id: str, raw: Any) -> bool:
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, int) and raw in (0, 1):
        return bool(raw)
    if isinstance(raw, str):
        cleaned = raw.strip().lower()
        if cleaned in ("true", "1", "yes", "on"):
            return True
        if cleaned in ("false", "0", "no", "off", ""):
            return False
    raise ValueError(f"Toggle {control_id!r} expects a boolean value, got {raw!r}")


def validate_surface_submission(
    surface: UiSurface | dict[str, Any],
    *,
    action_id: str,
    values: dict[str, Any],
) -> dict[str, Any]:
    """Validate a submitted surface action and input map against the canonical UiSurface schema.

    - Validates ``action_id`` against declared actions (if the surface declares any).
    - Rejects any unknown input keys not declared by the surface.
    - Validates ``choice_group`` option membership, ``text_input`` strings, and coerces ``toggle``
      booleans.
    - Enforces ``required`` fields (relaxed only for explicit ``cancel`` actions).
    """
    parsed = parse_ui_surface(surface)

    clean_action = str(action_id or "").strip()
    if not clean_action:
        raise ValueError("action_id is required")

    declared_actions = collect_surface_actions(parsed)
    if declared_actions and clean_action not in declared_actions:
        raise ValueError(
            f"Unknown action_id {clean_action!r}; allowed: {', '.join(sorted(declared_actions))}"
        )

    if not isinstance(values, dict):
        raise ValueError("values must be a JSON object")

    controls = collect_surface_controls(parsed)
    unknown_keys = sorted(k for k in values if k not in controls)
    if unknown_keys:
        raise ValueError(f"Unknown surface input key(s): {', '.join(unknown_keys)}")

    is_cancel = clean_action.lower() == "cancel"
    cleaned: dict[str, Any] = {}

    for ctrl_id, ctrl in controls.items():
        provided = ctrl_id in values
        raw_val = values.get(ctrl_id)

        if isinstance(ctrl, ToggleComponent):
            if not provided or raw_val is None:
                cleaned[ctrl_id] = ctrl.default
            else:
                cleaned[ctrl_id] = _coerce_bool(ctrl_id, raw_val)
            continue

        if isinstance(ctrl, TextInputComponent):
            if not provided or raw_val is None:
                val_str = ctrl.default
            elif isinstance(raw_val, str):
                val_str = raw_val
            elif isinstance(raw_val, (int, float)) and not isinstance(raw_val, bool):
                val_str = str(raw_val)
            else:
                raise ValueError(f"text_input {ctrl_id!r} expects a string value")
            if ctrl.required and not is_cancel and not val_str.strip():
                raise ValueError(f"Required text_input {ctrl_id!r} cannot be empty")
            cleaned[ctrl_id] = val_str
            continue

        # ChoiceGroupComponent
        valid_set = {opt.value for opt in ctrl.options}
        if ctrl.multiple:
            if not provided or raw_val is None:
                default_list = (
                    list(ctrl.default)
                    if isinstance(ctrl.default, list)
                    else ([ctrl.default] if isinstance(ctrl.default, str) else [])
                )
                selected_list = default_list
            elif isinstance(raw_val, list):
                selected_list = []
                for item in raw_val:
                    if not isinstance(item, str):
                        raise ValueError(
                            f"choice_group {ctrl_id!r} options must be strings, got {type(item).__name__}"
                        )
                    if item not in valid_set:
                        raise ValueError(
                            f"choice_group {ctrl_id!r} received invalid option {item!r}"
                        )
                    if item not in selected_list:
                        selected_list.append(item)
            elif isinstance(raw_val, str):
                if raw_val not in valid_set:
                    raise ValueError(
                        f"choice_group {ctrl_id!r} received invalid option {raw_val!r}"
                    )
                selected_list = [raw_val]
            else:
                raise ValueError(f"Multi-select choice_group {ctrl_id!r} expects a list of strings")

            if ctrl.required and not is_cancel and not selected_list:
                raise ValueError(
                    f"Required choice_group {ctrl_id!r} must select at least one option"
                )
            cleaned[ctrl_id] = selected_list
            continue

        # Single-select choice_group
        if not provided or raw_val is None or raw_val == "":
            default_val = ctrl.default if isinstance(ctrl.default, str) else None
            if ctrl.required and not is_cancel and not default_val:
                raise ValueError(f"Required choice_group {ctrl_id!r} must have a selected value")
            cleaned[ctrl_id] = default_val
        elif isinstance(raw_val, str):
            if raw_val not in valid_set:
                raise ValueError(f"choice_group {ctrl_id!r} received invalid option {raw_val!r}")
            cleaned[ctrl_id] = raw_val
        else:
            raise ValueError(f"Single-select choice_group {ctrl_id!r} expects a string value")

    return cleaned


def build_evidence_pack_surface(
    *,
    surface_id: str,
    title: str,
    summary: str | None = None,
    subtitle: str | None = None,
    status: str | None = None,
    status_tone: BadgeTone = "accent",
    badges: list[tuple[str, BadgeTone]] | None = None,
    metadata: list[tuple[str, str]] | dict[str, str] | None = None,
    evidence_items: list[str] | None = None,
    actions: list[UiAction | dict[str, Any]] | None = None,
) -> UiSurface:
    """Build a reusable Evidence Pack summary header card surface (Phase 9 ready)."""
    card_children: list[UiComponent] = []
    if status and status.strip():
        card_children.append(BadgeComponent(label=status.strip(), tone=status_tone))
    for label, tone in badges or []:
        if label.strip():
            card_children.append(BadgeComponent(label=label.strip(), tone=tone))
    if summary and summary.strip():
        card_children.append(TextComponent(text=summary.strip(), tone="default"))

    kv_rows: list[KvRow] = []
    if isinstance(metadata, dict):
        kv_rows = [KvRow(key=str(k), value=str(v)) for k, v in metadata.items()]
    elif isinstance(metadata, list):
        kv_rows = [KvRow(key=str(k), value=str(v)) for k, v in metadata]
    if kv_rows:
        card_children.append(KvTableComponent(rows=kv_rows))

    clean_evidence = [item.strip() for item in (evidence_items or []) if item and item.strip()]
    if clean_evidence:
        card_children.append(
            SectionComponent(
                title="Evidence",
                children=[ListComponent(items=clean_evidence, ordered=False)],
            )
        )

    parsed_actions: list[UiAction] = [
        act if isinstance(act, UiAction) else UiAction.model_validate(act)
        for act in (actions or [])
    ]

    return UiSurface(
        version="a2ui/0.8",
        surface_id=surface_id,
        title=title,
        components=[
            CardComponent(
                title=title,
                subtitle=subtitle,
                children=card_children,
            )
        ],
        actions=parsed_actions,
    )


def _validity_badge(validity_json: dict[str, Any]) -> tuple[str, BadgeTone]:
    verdict = str(validity_json.get("verdict") or "needs_principal").strip().lower()
    shadow = bool(validity_json.get("shadow_mode", True))
    auto_approved = bool(validity_json.get("auto_approved", False))
    if verdict == "approve":
        if auto_approved:
            return ("VALIDITY: AUTO-APPROVED", "ok")
        return ("VALIDITY: APPROVE (SHADOW)" if shadow else "VALIDITY: APPROVE", "ok")
    if verdict == "revise":
        return ("VALIDITY: REVISE", "bad")
    return ("VALIDITY: NEEDS PRINCIPAL", "warn")


def build_board_card_evidence_surface(
    card: dict[str, Any],
    evidence_pack: dict[str, Any],
) -> UiSurface:
    """Build the canonical Evidence Pack header UiSurface shared by WebUI and Signal PNG cards."""
    card_id = str(card.get("id") or evidence_pack.get("card_id") or "WK-unknown").strip()
    card_short = str(card.get("short_id") or short_handle(card_id)).strip() or card_id
    card_title = str(card.get("title") or card_short).strip() or card_short
    privacy_scope = str(card.get("privacy_scope") or "private_required").strip()
    raw_routes = card.get("stage_routes")
    stage_routes: dict[str, Any] = raw_routes if isinstance(raw_routes, dict) else {}
    raw_verify = stage_routes.get("verify")
    verify_route: dict[str, Any] = raw_verify if isinstance(raw_verify, dict) else {}
    raw_build = stage_routes.get("build")
    build_route: dict[str, Any] = raw_build if isinstance(raw_build, dict) else {}
    verify_lane = str(verify_route.get("lane") or "LOCAL").strip().upper() or "LOCAL"
    build_runner = str(build_route.get("runner") or verify_route.get("runner") or "").strip()

    pack_id = str(evidence_pack.get("id") or "").strip()
    pack_short = str(
        evidence_pack.get("short_id") or (short_handle(pack_id) if pack_id else "")
    ).strip()
    attempt_no = int(evidence_pack.get("attempt_no") or card.get("attempt_count") or 1)
    plan_id = str(evidence_pack.get("plan_id") or card.get("plan_id") or "").strip()
    plan_short = short_handle(plan_id) if plan_id else "—"
    commit_sha = str(
        evidence_pack.get("build_commit_sha") or card.get("build_commit_sha") or ""
    ).strip()
    commit_short = commit_sha[:12] if commit_sha else "—"

    goal_status = str(evidence_pack.get("goal_status") or "fail").strip().lower()
    test_status = str(evidence_pack.get("test_status") or "none").strip().lower()

    raw_summary = evidence_pack.get("summary_json")
    summary_json: dict[str, Any] = raw_summary if isinstance(raw_summary, dict) else {}
    raw_goal = summary_json.get("goal")
    if not isinstance(raw_goal, dict):
        raw_goal = summary_json.get("goal_evidence")
    goal_obj: dict[str, Any] = raw_goal if isinstance(raw_goal, dict) else summary_json

    raw_test = summary_json.get("test")
    if not isinstance(raw_test, dict):
        raw_test = summary_json.get("tests")
    if not isinstance(raw_test, dict):
        raw_test = summary_json.get("test_evidence")
    test_obj: dict[str, Any] = raw_test if isinstance(raw_test, dict) else summary_json

    raw_criteria = goal_obj.get("criteria")
    criteria_raw: list[Any] = raw_criteria if isinstance(raw_criteria, list) else []
    pass_count = 0
    fail_count = 0
    unverified_count = 0
    for item in criteria_raw:
        if not isinstance(item, dict):
            continue
        verdict = str(item.get("verdict") or "").strip().upper()
        if verdict == "PASS":
            pass_count += 1
        elif verdict == "FAIL":
            fail_count += 1
        else:
            unverified_count += 1
    if not criteria_raw:
        pass_count = int(goal_obj.get("pass_count") or summary_json.get("pass_count") or 0)
        fail_count = int(goal_obj.get("fail_count") or summary_json.get("fail_count") or 0)
        unverified_count = int(
            goal_obj.get("unverified_count") or summary_json.get("unverified_count") or 0
        )

    summary_text = str(goal_obj.get("summary") or summary_json.get("summary") or "").strip()

    goal_tone: BadgeTone = (
        "ok" if goal_status == "pass" else ("warn" if goal_status == "partial" else "bad")
    )
    test_tone: BadgeTone = (
        "ok" if test_status == "pass" else ("bad" if test_status == "fail" else "default")
    )
    scope_label = "PRIVATE (LOCAL)" if privacy_scope == "private_required" else "NON-PRIVATE"
    scope_tone: BadgeTone = "accent" if privacy_scope == "private_required" else "default"

    badges: list[tuple[str, BadgeTone]] = [
        (f"TESTS: {test_status.upper()}", test_tone),
        (scope_label, scope_tone),
        (f"Attempt #{attempt_no}", "default"),
    ]
    if unverified_count > 0:
        badges.append((f"{unverified_count} UNVERIFIED", "warn"))

    raw_validity = evidence_pack.get("validity_json")
    validity_json: dict[str, Any] | None = raw_validity if isinstance(raw_validity, dict) else None
    if validity_json is not None:
        badges.append(_validity_badge(validity_json))

    metadata_rows: list[tuple[str, str]] = [
        ("Card", card_short),
        ("Privacy", privacy_scope),
        ("Verify Lane", verify_lane),
        ("Attempt", f"#{attempt_no}"),
        ("Plan ID", plan_short),
        ("Commit SHA", commit_short),
        (
            "Criteria",
            f"{pass_count} pass / {fail_count} fail / {unverified_count} unverified",
        ),
    ]
    if build_runner:
        metadata_rows.append(("Runner", build_runner))
    revision_count = int(card.get("revision_count") or 0)
    if revision_count > 0:
        metadata_rows.append(("Revisions", f"#{revision_count}"))
    files_changed = test_obj.get("files_changed")
    if isinstance(files_changed, int):
        insertions = int(test_obj.get("insertions") or 0)
        deletions = int(test_obj.get("deletions") or 0)
        metadata_rows.append(("Diff", f"{files_changed} file(s) (+{insertions}/-{deletions})"))

    evidence_items: list[str] = []
    if validity_json is not None:
        v_verdict = str(validity_json.get("verdict") or "needs_principal")
        v_conf = str(validity_json.get("confidence") or "low")
        v_mode = (
            "auto-approved"
            if validity_json.get("auto_approved")
            else ("shadow" if validity_json.get("shadow_mode", True) else "active")
        )
        v_model = str(validity_json.get("model") or "").strip()
        v_summary = f"{v_verdict} ({v_conf}, {v_mode})" + (f" · {v_model}" if v_model else "")
        metadata_rows.append(("Validity Gate", v_summary))
        v_reason = str(validity_json.get("reasoning") or "").strip()
        if v_reason:
            evidence_items.append(f"Validity Gate [{v_verdict.upper()}]: {v_reason[:300]}")

    surface_id = f"board-ev-{pack_short or card_short}-{attempt_no}"
    subtitle = f"Evidence Pack {pack_short}" if pack_short else f"Evidence Attempt #{attempt_no}"

    return build_evidence_pack_surface(
        surface_id=surface_id,
        title=f"{card_short} · {card_title}",
        subtitle=subtitle,
        summary=summary_text or None,
        status=f"GOAL: {goal_status.upper()}",
        status_tone=goal_tone,
        badges=badges,
        metadata=metadata_rows,
        evidence_items=evidence_items or None,
    )


render_evidence_pack_surface = build_board_card_evidence_surface
