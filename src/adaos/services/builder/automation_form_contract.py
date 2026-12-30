"""Carry accepted modal form behavior through Automation and DEV qualification."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping

from adaos.services.prompt_rules import load_prompt_rule_registry
from adaos.services.resources.prototype import prototype_webui_digest
from adaos.services.ui_widget_inputs import flatten_widgets

from .task_spec import digest, seal, verify_identity


ARTIFACT_KEY = "automation_form_contract"
SCHEMA = "adaos.builder.automation_form_contract.v1"
PROFILE = "ui.dialog_form.v1"
RULE_ID = "adaos.ui.interaction_resources.v1"
_ID = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.:-]{0,127}")
_MUTATIONS = {"resourceOperation", "callSkill", "callMcp"}


def _mapping(value):
    return value if isinstance(value, Mapping) else {}


def _identity(value):
    return value if isinstance(value, str) and _ID.fullmatch(value) else None


def _application(webui):
    return _mapping(_mapping(webui.get("ui")).get("application"))


def _submit_actions(widget):
    return [action for action in (widget.get("actions") or [])
            if isinstance(action, Mapping) and action.get("on") == "submit"]


def _forms(application):
    for modal_id, modal in _mapping(application.get("modals")).items():
        definition = _mapping(modal)
        schema = _mapping(definition.get("schema") or definition.get("pageSchema"))
        for widget in flatten_widgets(schema.get("widgets")):
            if widget.get("type") != "ui.form":
                continue
            mutations = [action for action in _submit_actions(widget) if action.get("type") in _MUTATIONS]
            if mutations and _identity(modal_id) and _identity(widget.get("id")):
                yield modal_id, schema, widget, mutations


def form_rule_digest(rule):
    # Domain packs can extend the registry without changing this rule.
    return digest({"id": rule["id"], "rules": rule["rules"], "profile": rule.get("verification_profile")})


def _direct_openers(application):
    """Use ordinary local commands whose only action is opening the dialog."""
    desktop = _mapping(_mapping(application.get("desktop")).get("pageSchema"))
    routes = {}
    for widget in flatten_widgets(desktop.get("widgets")):
        if widget.get("type") != "input.commandBar" or not (widget_id := _identity(widget.get("id"))):
            continue
        actions = [_mapping(action) for action in (widget.get("actions") or [])]
        for button in _mapping(widget.get("inputs")).get("buttons") or []:
            button = _mapping(button)
            command = _identity(button.get("id"))
            if (not command or button.get("enabledIf") or button.get("visibleIf") or button.get("enabled") is False
                    or button.get("options") or button.get("optionsDataSource")):
                continue
            matching = [action for action in actions if action.get("on") == f"click:{command}"]
            if (len(matching) != 1 or matching[0].get("type") not in {"navigateModal", "openModal"}
                    or matching[0].get("confirmation")):
                continue
            modal_id = _identity(_mapping(matching[0].get("params")).get("modalId"))
            if modal_id:
                routes.setdefault(modal_id, []).append({"widget_id": widget_id, "command_id": command})
    return routes


def _focus(schema):
    settings = [schema, *flatten_widgets(schema.get("widgets"))]
    return next((focus for node in settings
                 if (focus := _mapping(node.get("interaction")).get("initialFocus"))), None)


def _submit(widget):
    return _mapping(_mapping(widget.get("interaction")).get("submit"))


def _guarded_submit(widget, action):
    buttons = _mapping(widget.get("inputs")).get("buttons") or []
    return (bool(action.get("confirmation")) or _mapping(action.get("params")).get("operation_id") == "delete"
            or any(_mapping(button).get("id") == action.get("id") and _mapping(button).get("kind") == "danger"
                   for button in buttons))


def _closes_after_submit(widget, mutations):
    if _mapping(widget.get("inputs")).get("closeOnSuccess") is True:
        return True
    actions = _submit_actions(widget)
    return all(any(action.get("type") == "closeModal" and action.get("id") == mutation.get("id")
                   for action in actions[actions.index(mutation) + 1:]) for mutation in mutations)


def _plain_input(widget):
    inputs = _mapping(widget.get("inputs"))
    if inputs.get("fieldsPath") or inputs.get("readOnlyIf"):
        return None
    fields = [_mapping(field) for field in inputs.get("fields") or inputs.get("questions") or []]
    editable = [field for field in fields if field.get("type") not in {"staticContent", "section"}
                and not any(field.get(key) is True for key in ("disabled", "readonly", "readOnly"))]
    required = [field for field in editable if field.get("required") is True]
    if len(required) != 1 or required[0] is not editable[0] or required[0].get("type") != "shortText":
        return None
    field = required[0]
    validation = _mapping(field.get("validation"))
    if field.get("visibleIf") or validation.get("pattern"):
        return None
    minimum = validation.get("minLength", validation.get("min_length", 1))
    maximum = validation.get("maxLength", validation.get("max_length", 64))
    if not isinstance(minimum, int) or not isinstance(maximum, int) or not minimum <= 16 <= maximum:
        return None
    return _identity(field.get("id"))


def compile_form_contract(webui, *, scenario_id, acceptance):
    """Resolve required rules from the accepted nested surfaces, before Codex runs."""
    if prototype_webui_digest(webui) != acceptance.get("webui_digest"):
        raise ValueError("Automation form contract requires the exact accepted Prototype WebUI")
    application = _application(webui)
    openers = _direct_openers(application)
    forms = []
    for modal_id, schema, widget, mutations in _forms(application):
        reference = f"modal:{modal_id}/widget:{widget['id']}"
        submit = _submit(widget)
        focus = _focus(schema)
        focus_ref = _mapping(focus).get("ref") if isinstance(focus, Mapping) else focus
        entry = {"ref": reference, "modal_id": modal_id, "widget_id": widget["id"],
                 "initial_focus": focus, "submit": dict(submit),
                 "close_on_success": _closes_after_submit(widget, mutations)}
        field = _plain_input(widget)
        if (modal_id in openers and field and len(mutations) == 1
                and focus_ref in (None, f"widget:{widget['id']}", f"field:{field}")
                and mutations[0].get("type") in {"resourceOperation", "callSkill"}
                and submit.get("enterKey", "submit") == "submit"
                and not _guarded_submit(widget, mutations[0])):
            entry["browser"] = {**openers[modal_id][0], "field_id": field}
        else:
            entry["browser"] = None
        forms.append(entry)
    if not forms:
        return None
    registry = load_prompt_rule_registry()
    rule = next(item for item in registry["items"] if item["id"] == RULE_ID)
    if rule.get("verification_profile") != PROFILE:
        raise ValueError("Automation form verification profile is not registered")
    return seal({"schema": SCHEMA, "scenario_id": scenario_id, "prototype_revision": acceptance["revision"],
                 "prototype_digest": acceptance["webui_digest"], "profile": PROFILE, "rule_id": RULE_ID,
                 "registry_version": registry["version"], "registry_digest": registry["digest"],
                 "rule_digest": form_rule_digest(rule),
                 "forms": forms}, id_key="contract_id", prefix="form-contract:")


def verify_form_contract(plan, *, scenario_id, acceptance):
    if not isinstance(plan, Mapping):
        raise ValueError("Invalid Automation form contract")
    verify_identity(plan, id_key="contract_id", prefix="form-contract:")
    if (plan.get("schema") != SCHEMA or plan.get("scenario_id") != scenario_id
            or plan.get("prototype_revision") != acceptance.get("revision")
            or plan.get("prototype_digest") != acceptance.get("webui_digest")
            or plan.get("profile") != PROFILE or plan.get("rule_id") != RULE_ID):
        raise ValueError("Automation form contract belongs to a different accepted Prototype")


def assigned_form_contract(request, *, scenario_id):
    artifacts = _mapping(_mapping(request).get("artifacts"))
    if ARTIFACT_KEY not in artifacts:
        return None
    plan = artifacts[ARTIFACT_KEY]
    verify_form_contract(plan, scenario_id=scenario_id, acceptance=_mapping(artifacts.get("prototype_acceptance")))
    return plan


def required_form_prompt(plan, capsule):
    return (
        "## Required Automation form contract\n\n"
        f"Core admitted {plan['contract_id']} under {plan['rule_id']} ({plan['registry_version']}). "
        "These obligations apply to the listed forms, including during focused repairs.\n"
        + "\n".join(f"- {rule}" for rule in capsule["rules"])
        + "\n- Preserve the accepted success dismissal, explicit focus and submit policy. "
        "For a browser-verified form bind interaction.submit.defaultAction to the named submit button. "
        "Use interaction.submit.enterKey=submit for a trigger-only form. "
        "When a browser probe is listed, the independent DEV verifier opens the form, checks initial focus and Tab, "
        "presses Enter, and observes one matching skill invocation and the dialog outcome with controlled responses. "
        "Use the declared bindings and Client behavior. The probe never proves a real data write.\n\n"
        + "```json\n" + json.dumps(plan, ensure_ascii=False, separators=(",", ":")) + "\n```"
    )


def form_browser_checks(plan, webui):
    """Protect accepted lifecycle and resolve safe probes against the candidate bindings."""
    candidate = _application(webui)
    forms = {(modal, form["id"]): (schema, form, mutations) for modal, schema, form, mutations in _forms(candidate)}
    openers = _direct_openers(candidate)
    checks = []
    for expected in plan["forms"]:
        reference = expected["ref"]
        modal = expected["modal_id"]
        form_id = expected["widget_id"]
        realized = forms.get((modal, form_id))
        if realized is None:
            raise ValueError(f"{reference}: accepted modal form or its submit action was removed")
        schema, form, mutations = realized
        if _closes_after_submit(form, mutations) != expected["close_on_success"]:
            raise ValueError(f"{reference}: Automation changed the accepted close-on-success behavior")
        if expected["initial_focus"] and _focus(schema) != expected["initial_focus"]:
            raise ValueError(f"{reference}: Automation changed the accepted initial focus")
        if any(_submit(form).get(key) != value for key, value in expected["submit"].items()):
            raise ValueError(f"{reference}: Automation changed the accepted submit policy")
        probe = expected["browser"]
        if not probe:
            continue
        opener = {key: probe[key] for key in ("widget_id", "command_id")}
        if (opener not in openers.get(modal, []) or _plain_input(form) != probe["field_id"]
                or _submit(form).get("enterKey", "submit") != "submit" or len(mutations) != 1
                or _guarded_submit(form, mutations[0])):
            raise ValueError(f"{reference}: the required browser form journey lost its opener, input or submit action")
        target = mutations[0].get("target")
        if mutations[0].get("type") != "callSkill" or not _identity(target) or "." not in target:
            raise ValueError(f"{reference}: the required browser form journey needs one qualified skill submit binding")
        inputs = _mapping(form.get("inputs"))
        submit = _submit(form)
        if isinstance(inputs.get("buttons"), list):
            action_id = mutations[0].get("id")
            buttons = [_mapping(button) for button in inputs["buttons"] if _mapping(button).get("id") == action_id]
            if not action_id or submit.get("defaultAction") != action_id or len(buttons) != 1:
                raise ValueError(f"{reference}: declare the permitted submit button as interaction.submit.defaultAction")
        elif submit.get("enterKey") != "submit":
            raise ValueError(f"{reference}: explicitly enable Enter for the submit trigger")
        checks.append({"ref": reference, "modal_id": modal, "form_id": form_id, "target": target,
                       "close_on_success": expected["close_on_success"], **probe})
    return checks
