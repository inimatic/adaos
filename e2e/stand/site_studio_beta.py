"""Connect the reviewed workbench to the admitted Site Studio application tools."""
from copy import deepcopy

from site_studio_workbench import compose, toolbar, update, modal, open_dialog, walk

APP = "site_studio_test_20261003_e2eadc45d49732_26215830"
SKILL = APP + "_skill"
SCOPE = {"project_id": "$state.site_project_id", "selection_revision": "$state.project_selection_revision"}
TAGS = ["site-studio:sections", "site-studio:assets", "site-studio:preview", "site-studio:history", "site-studio:structure", "site-studio:properties"]


def query(name, **params):
    return {"kind": "skill", "name": SKILL + "." + name, "params": {**SCOPE, **params},
            "invalidationTags": ["site-studio:sources", "site-studio:assets", "site-studio:properties"],
            "cacheTtlMs": 0, "preserveLastValue": False, "maxRequestHz": 1, "startPolicy": "materialization_ready"}


def command(on, name, *, params=None, **extra):
    return {"on": on, "type": "callSkill", "target": SKILL + "." + name,
            "params": {**SCOPE, **(params or {})}, **extra}


def connected_beta(legacy):
    doc = compose(legacy)
    app = doc["ui"]["application"]
    page = app["desktop"]["pageSchema"]
    page["id"] = "site_studio_beta_workbench_v1"
    state = page["initialState"]
    # Materialization or the selected connection can settle after the first
    # mount. A failed one-shot hydration otherwise leaves an empty workbench.
    for automatic in page.get("autoActions", []):
        if automatic.get("id") == "hydrate-active-project":
            automatic.update(once=False, intervalMs=3000, enabledIf="$state.project_hydrated !== true")
    state.update(authoring_tool="chat", materials_view="media", preview_change_set_id="", preview_change_source_digest="",
                 property_node_path="", component_property_tab="typed", chat_run_pending=False, chat_run={})
    widgets = {widget["id"]: widget for widget in page["widgets"]}
    chat = widgets["site_discussion"]
    chat["inputs"].pop("placeholder_i18n", None)
    chat["inputs"]["placeholder"] = "Опишите задачу. Через @ можно выбрать исходный материал или медиа сайта."
    chat["inputs"]["conversation"]["owner"] = "site-studio:$state.site_project_id"
    chat["inputs"].setdefault("meta", {})["conversation_id"] = "$state.site_project_id"
    chat["inputs"]["conversation"]["references"] = {"sources": [query("query_chat_references")], "maxSelected": 12}
    chat["inputs"]["conversation"]["webSearch"] = {"source": {"kind": "static", "value": {"available": False, "enabled": False}}}
    for action in chat["actions"]:
        if action.get("on") == "send":
            action["params"].update(references="$event.references", web_search="$event.web_search")
            action["resultStateKey"] = "chat_run"
            action["invalidates"] += ["site-studio:history"]
            action["followups"] = [{"type": "updateState", "params": {"chat_run_pending": {
                "kind": "expression", "op": "equals", "args": ["$state.chat_run.status", "pending"]}}}]
    # Follow the one user-requested run. The server never starts work when none is pending.
    page.setdefault("autoActions", []).append({"id": "continue-chat-authoring", "intervalMs": 4000,
        "enabledIf": "$state.project_hydrated === true && $state.chat_run_pending === true",
        "action": command("tick", "continue_authoring", resultStateKey="chat_run", timeoutMs=45000,
            invalidates=["site-studio:discussion", "site-studio:history"],
            followups=[{"type": "updateState", "params": {"chat_run_pending": {
                "kind": "expression", "op": "equals", "args": ["$state.chat_run.status", "pending"]}}}])})
    context = widgets["chat_context"]
    for action in context["actions"]:
        if action.get("on") == "select:context":
            action["params"]["property_node_path"] = ""
    preview = widgets["site_preview"]
    preview["inputs"].update(showInteractionControls=True, interactionModeStateKey="canvas_mode", inspectorModeStateKey="inspector_mode",
                              selectedSection="$state.selected_sections_id")
    preview["dataSource"]["params"]["candidate_change_set_id"] = "$state.preview_change_set_id"
    review = toolbar("chat_candidate_review", [
        {"id": "apply", "label": "Применить предложение"}, {"id": "reject", "label": "Отклонить"},
        {"id": "back", "label": "К текущему черновику"}], [
        command("click:apply", "commit_site_change", params={"change_set_id": "$state.preview_change_set_id", "expected_source_digest": "$state.preview_change_source_digest"},
                invalidates=TAGS, followups=[{"type": "updateState", "params": {"preview_change_set_id": ""}}]),
        command("click:reject", "reject_site_change", params={"change_set_id": "$state.preview_change_set_id", "expected_source_digest": "$state.preview_change_source_digest"},
                invalidates=TAGS, followups=[{"type": "updateState", "params": {"preview_change_set_id": ""}}]),
        update("click:back", preview_change_set_id="")], singleLine=True)
    review.update(area="preview", visibleIf="$state.preview_change_set_id !== ''")
    for index, action in enumerate(review["actions"]):
        if action["type"] == "callSkill":
            action["params"].update(change_set_id="$state.review_action_change_set_id", expected_source_digest="$state.review_action_source_digest")
            review["actions"][index] = update(action["on"], preview_change_set_id="",
                review_action_change_set_id="$state.preview_change_set_id", review_action_source_digest="$state.preview_change_source_digest")
            review["actions"][index]["followups"] = [action]
    page["widgets"].insert(page["widgets"].index(preview), review)
    for widget in [widgets["v_sections"], widgets["site_structure"]]:
        for action in widget.get("actions", []):
            if action.get("on") == "select":
                action.setdefault("params", {}).update(selected_sections_id="$event.id", selected_source_anchor="$event.source_anchor",
                    selected_section_label="$event.heading", property_node_path="", discussion_subject="block")
                if widget["id"] == "v_sections":
                    action["params"]["selected_source_anchor"] = ""
                else:
                    is_section = {"kind": "expression", "op": "equals", "args": ["$event.kind", "section"]}
                    action["params"]["selected_sections_id"] = {"kind": "expression", "op": "if", "condition": is_section, "then": "$event.id", "else": ""}
                    action["params"]["discussion_subject"] = {"kind": "expression", "op": "if", "condition": is_section, "then": "block", "else": "site"}
    # A tree and a dynamic typed form share exact paths and source guards.
    properties = app["modals"]["section_properties"]["schema"]["widgets"]
    for widget in properties:
        widget["visibleIf"] = "$state.component_property_tab === 'quick'"
    tabs = toolbar("component_property_tabs", [{"id": "typed", "label": "Параметры и элементы"}, {"id": "quick", "label": "Основное"}],
        [update("click:typed", component_property_tab="typed"), update("click:quick", component_property_tab="quick")],
        variant="tabs", selectedStateKey="component_property_tab")
    tabs["area"] = "main"
    tree = {"id": "component_property_tree", "type": "collection.tree", "area": "main", "title": "Состав компонента",
        "visibleIf": "$state.component_property_tab === 'typed'", "dataSource": query("query_component_fields", id="$state.selected_sections_id"),
        "inputs": {"expanded": True, "selectedStateKey": "property_node_path", "maxNodes": 600},
        "actions": [update("select", property_node_path="$event.id")]}
    editor = {"id": "component_property_editor", "type": "ui.form", "area": "main",
        "visibleIf": "$state.component_property_tab === 'typed'", "dataSource": query("query_component_fields", id="$state.selected_sections_id", node_path="$state.property_node_path", resource="component_fields"),
        "inputs": {"selectedStateKey": "selected_sections_id", "fieldsPath": "fields", "fields": [], "layout": "responsiveGrid",
            "buttons": [{"id": "save", "label": "Сохранить", "kind": "primary"}, {"id": "close", "label": "Закрыть"}]},
        "actions": [command("submit", "update_component_fields", id="save", params={"operation": "update", "resource": "component_fields", "id": "$event.record.id",
            "node_path": "$event.record.node_path", "expected_revision": "$event.record.revision", "expected_source_digest": "$event.record.source_digest", "payload": "$event.values"}, invalidates=TAGS),
            {"id": "close", "on": "submit", "type": "closeModal"}]}
    properties[:0] = [tabs, tree, editor]
    repair_structure_authoring(page, app)
    _sources(page, app)
    changes = widgets["change_proposals"]
    changes["inputs"].setdefault("buttons", []).append({"id": "undo", "label": "Отменить", "enabledIf": "$item.latest_undo_available === true"})
    changes["actions"].append(command("click:undo", "undo_site_change", params={"change_set_id": "$event.change_set_id", "expected_source_digest": "$event.expected_source_digest"}, invalidates=TAGS,
        confirmation={"message": "Отменить эту правку черновика?", "confirmLabel": "Отменить правку"}))
    _publication_feedback(page)
    repair_domain_controls(page, app)
    from site_studio_release_library import repair_release_library
    repair_release_library(page, app, query, command, update)
    for widget in page["widgets"]:
        if widget["id"] not in {"site_identity", "authoring_tools"}:
            condition = widget.get("visibleIf")
            widget["visibleIf"] = "$state.project_hydrated === true" + (" && (" + condition + ")" if condition else "")
    # Media bundles travel through authenticated Root forwarding and both CDN
    # zones. Match the SDK's bounded long-operation window rather than timing
    # out an admitted upload at the ordinary form-action deadline.
    for node in walk(doc):
        if node.get("type") == "callSkill" and str(node.get("target", "")).split(".")[-1] in {
            "prepare_publication", "publish_candidate", "prepare_component_upgrade", "publish_component_upgrade",
            "prepare_site_rollback", "publish_site_rollback",
            'prepare_site_release','publish_prepared_release',
        }:
            node["timeoutMs"] = 600000
    doc["generated_by"] = "site_studio_beta_workbench"
    return doc


def repair_structure_authoring(page, app):
    """Keep section properties usable and send structure discussions to the agent."""
    page.setdefault("initialState", {})["property_node_path"] = "__block__"
    for node in walk({"page": page, "modals": app.get("modals", {})}):
        params = node.get("params")
        if not isinstance(params, dict):
            continue
        if node.get("type") == "openModal" and params.get("modalId") == "section_properties":
            params.setdefault("statePatch", {}).update(property_node_path="__block__", component_property_tab="typed")
        elif node.get("type") == "updateState" and "property_node_path" in params and params["property_node_path"] == "":
            params["property_node_path"] = "__block__"
    properties = app.get("modals", {}).get("section_properties", {}).get("schema", {}).get("widgets", [])
    by_id = {widget["id"]: widget for widget in properties}
    tree = by_id.get("component_property_tree")
    if tree:
        tree["inputs"]["expanded"] = False
    editor = by_id.get("component_property_editor")
    if editor:
        buttons = editor["inputs"].setdefault("buttons", [])
        if not any(button.get("id") == "copy-section-link" for button in buttons):
            buttons.insert(0, {"id": "copy-section-link", "label": "Скопировать ссылку"})
        if not any(action.get("id") == "copy-section-link" for action in editor.get("actions", [])):
            editor.setdefault("actions", []).append({"id": "copy-section-link", "on": "submit", "type": "copyToClipboard",
                "params": {"text": "$event.record.section_href", "successMessage": "Ссылка на раздел скопирована",
                           "errorMessage": "Не удалось скопировать ссылку. Она показана под якорем раздела."}})
    repair_collection_controls(page, app)
    order = [by_id[key] for key in ("component_property_tabs", "component_property_editor", "component_property_tree") if key in by_id]
    properties[:] = order + [widget for widget in properties if widget not in order]

    chat = next((widget for widget in page.get("widgets", []) if widget.get("id") == "site_discussion"), {})
    send = next((action for action in chat.get("actions", []) if action.get("on") == "send"), None)
    if not send:
        return
    remark = next((widget for widget in app.get("modals", {}).get("block_discussion", {}).get("schema", {}).get("widgets", [])
                   if widget.get("id") == "block_remark"), None)
    if not remark:
        return
    for field in remark["inputs"].get("fields", []):
        if field.get("id") == "remark_text":
            field.update(title="Запрос по разделу")
            field.pop("title_i18n", None)
    for button in remark["inputs"].get("buttons", []):
        if button.get("id") != "send_block_remark":
            continue
        button.update(label="Отправить в чат", kind="primary")
        button.pop("label_i18n", None)
        action = deepcopy(send)
        action.update(id=button["id"], on="submit")
        action["params"].update(text="$event.values.remark_text", subject="block",
                                block_id="$event.record.id", references=[], web_search=False)
        action.setdefault("followups", []).extend([
            {"type": "closeModal"},
            update("submit", authoring_tool="chat", discussion_subject="block", selected_sections_id="$event.record.id",
                   selected_section_label="$event.record.heading"),
            command("submit", "set_authoring_tab", params={"tab": "discussion"}),
        ])
        remark["actions"] = [old for old in remark.get("actions", []) if old.get("id") != button["id"]] + [action]


def repair_collection_controls(page, app):
    """Expose typed whole-card insertion/removal through the existing CAS tool."""
    properties = app.get('modals', {}).get('section_properties', {}).get('schema', {}).get('widgets', [])
    editor = next((widget for widget in properties if widget['id'] == 'component_property_editor'), None)
    if not editor: return
    buttons = editor['inputs'].setdefault('buttons', [])
    actions = editor.setdefault('actions', [])
    for identifier, operation, label, condition in [
        ('append-item', 'append', 'Добавить элемент', '$state.can_add_item === true'),
        ('remove-item', 'remove', 'Удалить элемент', '$state.can_remove_item === true'),
    ]:
        if any(button.get('id') == identifier for button in buttons): continue
        buttons.insert(max(0, len(buttons) - 1), {'id': identifier, 'label': label, 'enabledIf': condition})
        action = command('submit', 'update_component_fields', id=identifier, params={
            'operation': operation, 'resource': 'component_fields', 'id': '$event.record.id',
            'node_path': '$event.record.node_path', 'expected_revision': '$event.record.revision',
            'expected_source_digest': '$event.record.source_digest',
            'payload': {'fields': '$event.values'} if operation == 'append' else {},
        }, resultStateKey='component_collection_context', errorStateKey='component_property_error', invalidates=TAGS,
            followups=[update('submit', property_node_path='$state.component_collection_context.item.node_path'
                             if operation == 'append' else '__block__')])
        if operation == 'remove':
            action['confirmation'] = {'message': 'Удалить элемент «$event.record.node_label»?', 'confirmLabel': 'Удалить элемент'}
        actions.append(action)


def repair_domain_controls(page, app):
    """Keep the addressed domain visible and expose retained DNS copy controls."""
    state = page.setdefault("initialState", {})
    state.update(selected_domain_context={}, domain_action_hostname="")
    widgets = {widget["id"]: widget for widget in page["widgets"]}
    domains = widgets.get("publication_domains")
    commands = widgets.get("publication_domain_commands")
    dns = widgets.get("publication_domain_dns")
    if not domains or not commands or not dns:
        return
    if "publication_domain_selected" in widgets and "publication_domain_details" in app.get("modals", {}):
        return
    visibility = domains.get("visibleIf", "$state.authoring_tool === 'publication'")
    ready = "$state.selected_domain_hostname !== '' && ($state.domain_request_pending !== true || $state.domain_request_error.message)"
    domains["inputs"].update(subtitleKey="readiness_text", buttonsPlacement="below",
        buttons=[{"id": "domain-details", "label": "DNS и сведения", "title": "Открыть DNS-записи выбранного домена"}])
    domains["inputs"]["meta"] = [
        {"key": "status_text", "kind": "badge", "label": "Проверка DNS"},
        {"key": "ssl_text", "kind": "badge", "label": "TLS"},
        {"key": "primary_text", "kind": "text", "label": "Основной домен"},
        {"key": "observation_text", "kind": "text", "label": "Проверка", "overflow": "wrap"},
    ]
    select = update("select", selected_domain_hostname="$event.hostname", selected_domain_context="$event")
    select["followups"] = [open_dialog("select", "publication_domain_details")]
    details_button = deepcopy(select)
    details_button.update(on="click:domain-details", id="domain-details")
    domains["actions"] = [select, details_button]

    summary = {"id": "publication_domain_selected", "type": "item.details", "area": "authoring",
        "visibleIf": visibility,
        "dataSource": {"kind": "static", "value": {
            "headline": "Домен для действий",
            "hostname": {"kind": "expression", "op": "if", "condition": "$state.selected_domain_hostname !== ''",
                         "then": "$state.selected_domain_hostname", "else": "Домен не выбран — выберите его в списке"},
            "readiness_text": "$state.selected_domain_context.readiness_text",
        }},
        "inputs": {"titleKey": "headline", "fields": [
            {"id": "hostname", "label": "Адрес", "copyable": True},
            {"id": "readiness_text", "label": "Готовность"},
        ]}}
    page["widgets"] = [widget for widget in page["widgets"] if widget["id"] != summary["id"]]
    index = next(index for index, widget in enumerate(page["widgets"]) if widget["id"] == commands["id"])
    page["widgets"].insert(index, summary)

    for action in commands["actions"]:
        if action.get("on") == "click:refresh-domains":
            action.setdefault("followups", []).append(update("click:refresh-domains", selected_domain_hostname="", selected_domain_context={}))
        elif action.get("on") == "click:activate-domain":
            action["params"].update(domain_action_hostname="$state.selected_domain_hostname",
                domain_task_label="Активация домена $state.selected_domain_hostname")
            call = action["followups"][0]
            call["params"]["hostname"] = "$state.domain_action_hostname"
            call.setdefault("followups", []).append(update("click:activate-domain", selected_domain_context="$state.domain_request_context.item"))
            action["confirmation"] = {"message": "Активировать домен $state.selected_domain_hostname для опубликованной версии сайта?",
                "confirmLabel": "Активировать $state.selected_domain_hostname"}
        elif action.get("on") == "click:set-primary-domain":
            call = deepcopy(action)
            call.pop("confirmation", None)
            call.update(errorStateKey="domain_request_error", resultStateKey="domain_request_context", timeoutMs=90000)
            call["params"]["hostname"] = "$state.domain_action_hostname"
            call["followups"] = [update("click:set-primary-domain", domain_request_pending=False,
                                        selected_domain_context="$state.domain_request_context.item")]
            action.clear()
            action.update(on="click:set-primary-domain", type="updateState", params={
                "domain_action_hostname": "$state.selected_domain_hostname", "domain_request_pending": True,
                "domain_feedback_visible": True, "domain_request_context": {}, "domain_request_error": {},
                "domain_task_label": "Основной домен: $state.selected_domain_hostname"}, followups=[call],
                confirmation={"message": "Сделать $state.selected_domain_hostname основным доменом сайта?",
                              "confirmLabel": "Сделать основным $state.selected_domain_hostname"})
    for button in commands["inputs"]["buttons"]:
        if button["id"] in {"activate-domain", "set-primary-domain"}:
            button["enabledIf"] = ready
    if not any(button["id"] == "domain-details" for button in commands["inputs"]["buttons"]):
        commands["inputs"]["buttons"].insert(1, {"id": "domain-details", "label": "DNS и сведения", "enabledIf": ready})
        commands["actions"].append(open_dialog("click:domain-details", "publication_domain_details"))

    request = widgets.get("publication_domain_request")
    if request:
        request["actions"][0]["params"]["domain_action_hostname"] = "$event.values.hostname"
        request_call = request["actions"][0]["followups"][0]
        request_call["followups"][0]["params"]["selected_domain_context"] = "$state.domain_request_context.item"
    header = {"id": "publication_domain_details_header", "type": "item.details",
        "dataSource": {"kind": "static", "value": "$state.selected_domain_context"},
        "inputs": {"titleKey": "hostname", "fields": [
            {"id": "hostname", "label": "Домен", "copyable": True},
            {"id": "status_text", "label": "Проверка DNS"},
            {"id": "ssl_text", "label": "Сертификат TLS"},
            {"id": "primary_text", "label": "Основной домен"},
            {"id": "readiness_text", "label": "Готовность к активации"},
            {"id": "observation_text", "label": "Проверка"},
            {"id": "dns_summary", "label": "Все DNS-записи", "copyable": True},
        ]}}
    details_dns = deepcopy(dns)
    details_dns.update(id="publication_domain_details_dns", title="DNS-записи выбранного домена")
    details_dns["dataSource"] = {"kind": "static", "value": "$state.selected_domain_context.dns_records"}
    details_dns["inputs"]["itemIdKey"] = "id"
    modal_commands = deepcopy(commands)
    modal_commands["id"] = "publication_domain_details_commands"
    modal_commands["inputs"]["buttons"] = [button for button in modal_commands["inputs"]["buttons"] if button["id"] != "domain-details"]
    modal_commands["actions"] = [action for action in modal_commands["actions"] if action.get("on") != "click:domain-details"]
    refresh = next(action for action in modal_commands["actions"] if action.get("on") == "click:refresh-domains")
    refresh["followups"].append({"type": "closeModal"})
    feedback = deepcopy(widgets["publication_domain_feedback"])
    feedback["id"] = "publication_domain_details_feedback"
    app["modals"]["publication_domain_details"] = modal("Домен и DNS", [header, modal_commands, feedback, details_dns])
    # The general feedback remains tied to the action's frozen hostname even
    # when the user opens another domain after a request completes.
    progress = widgets["publication_domain_feedback"]["dataSource"]["value"]
    progress["message"]["then"] = "Не удалось подтвердить результат для $state.domain_action_hostname. Обновите домены перед повторной попыткой."
    feedback["dataSource"]["value"]["message"]["then"] = progress["message"]["then"]
    feedback["visibleIf"] = "$state.domain_feedback_visible === true"


def _publication_feedback(page):
    """Refresh CAS observations before preparing; keep activity and errors visible."""
    state = page["initialState"]
    state.update(publication_pending=False, publication_feedback_visible=False,
                 publication_error={}, publication_task={})
    widgets = {widget["id"]: widget for widget in page["widgets"]}
    commands = widgets["publication_commands"]
    commands["inputs"].update(variant="adaptiveToolbar", singleLine=False)
    for button in commands["inputs"].get("buttons", []):
        if button["id"] in {"prepare", "publish", "refresh"}:
            condition = button.get("enabledIf", "true")
            idle = "$state.publication_pending !== true"
            if button["id"] == "refresh":
                idle += " || $state.publication_error.message"
            button["enabledIf"] = "(" + condition + ") && (" + idle + ")"
    for index, action in enumerate(commands.get("actions", [])):
        if action.get("on") == "click:refresh":
            action["errorStateKey"] = "publication_error"
            action.setdefault("followups", []).append(update(action["on"], publication_pending=False,
                publication_feedback_visible=False))
        if action.get("on") not in {"click:prepare", "click:publish"}:
            continue
        operation = action["on"].split(":")[-1]
        operation_call = deepcopy(action)
        operation_call["errorStateKey"] = "publication_error"
        operation_call["followups"] = [update(action["on"], publication_pending=False,
            publication_task={"id": "site-publication", "status": "completed", "can_cancel": False,
                "label": "Подготовка публикации" if operation == "prepare" else "Публикация сайта",
                "message": "$state.publication_context.item.availability_text"})]
        start = update(action["on"], publication_pending=True, publication_feedback_visible=True,
            publication_error={}, publication_task={"id": "site-publication", "status": "running",
                "can_cancel": False, "label": "Подготовка публикации" if operation == "prepare" else "Публикация сайта",
                "message": "Проверяем текущую редакцию сайта…" if operation == "prepare" else "Публикуем выбранную подготовленную редакцию…"})
        start["enabledIf"] = "$state.publication_pending !== true"
        if operation == "prepare":
            # The details source refreshes independently of publication_context.
            # Never send a revision remembered at initial page hydration.
            fresh = command(action["on"], "query_publication", resultStateKey="publication_context",
                            errorStateKey="publication_error")
            fresh["followups"] = [update(action["on"], publication_task={
                "id": "site-publication", "status": "running", "can_cancel": False,
                "label": "Подготовка публикации",
                "message": "Проверяем файлы и передаём их на инфраструктурный Root. Это может занять несколько минут. Подготовка не меняет опубликованный сайт."}), operation_call]
            start["followups"] = [fresh]
        else:
            # Keep the reviewed candidate identity; never replace it at publish.
            start["followups"] = [operation_call]
        commands["actions"][index] = start
    for action in widgets["authoring_tools"]["actions"]:
        if action.get("on") == "click:publication":
            action.setdefault("followups", []).append(command("click:publication", "query_publication",
                resultStateKey="publication_context", errorStateKey="publication_error"))
    has_error = {"kind": "expression", "op": "gt", "args": [
        {"kind": "expression", "op": "count", "value": "$state.publication_error"}, 0]}
    feedback = {
        "id": "publication_feedback", "type": "feedback.taskProgress", "area": "authoring",
        "visibleIf": "$state.authoring_tool === 'publication' && $state.publication_feedback_visible === true",
        "dataSource": {"kind": "static", "value": {
            "id": "site-publication", "can_cancel": False,
            "label": "$state.publication_task.label",
            "status": {"kind": "expression", "op": "if", "condition": has_error,
                       "then": {"kind": "expression", "op": "if", "condition": "$state.publication_error.responseReceived",
                                "then": "failed", "else": "unknown"}, "else": "$state.publication_task.status"},
            "message": {"kind": "expression", "op": "if", "condition": has_error,
                "then": "Действие не завершено. Обновите статус перед повторной попыткой: операция на Root могла продолжиться после потери соединения.",
                "else": "$state.publication_task.message"},
            "error": {"kind": "expression", "op": "if", "condition": has_error,
                      "then": "$state.publication_error.message", "else": ""}}},
        "inputs": {"labels": {"running": "Выполняется", "completed": "Готово", "failed": "Не удалось завершить действие",
                               "unknown": "Проверьте состояние операции",
                               "progress": "Подготовка публикации"}}}
    # Activity and the next command must remain above the technical receipts.
    anchor = widgets.get("publication_plan", commands)
    position = page["widgets"].index(anchor)
    page["widgets"].remove(commands)
    page["widgets"][position:position] = [commands, feedback]
    for node in walk(page):
        if node.get("type") == "updateState" and "site_project_id" in node.get("params", {}):
            node["params"].update(publication_pending=False, publication_feedback_visible=False,
                                  publication_error={}, publication_task={})


def _sources(page, app):
    page["widgets"].append({"id": "source_files", "type": "ui.list", "area": "authoring", "title": "Исходные материалы",
        "visibleIf": "$state.authoring_tool === 'materials' && $state.materials_view === 'sources'", "dataSource": query("query_source_files"),
        "inputs": {"itemIdKey": "id", "titleKey": "title", "groupBy": "folder", "variant": "list",
            "headerActions": [{"id": "add", "label": "Загрузить исходный файл", "icon": "add-outline"}],
            "meta": [{"key": "path", "label": "Путь", "kind": "text"}, {"key": "media_type", "label": "Тип", "kind": "text"}, {"key": "note", "label": "Назначение", "kind": "text"}]},
        "actions": [open_dialog("select", "source_details", selected_source_material_id="$event.id"),
                    open_dialog("click:add", "source_details", selected_source_material_id="")]})
    fields = [{"id": "title", "title": "Название файла", "type": "shortText", "required": True},
              {"id": "folder", "title": "Папка", "type": "shortText"},
              {"id": "role", "title": "Роль", "type": "singleChoice", "default": "orientation", "options": [
                  {"value": "orientation", "label": "Пример для ориентира"}, {"value": "authoritative", "label": "Источник фактов"}]},
              {"id": "file_ref", "title": "Исходный файл", "type": "fileUpload", "fileStorage": "skill",
               "uploadTarget": SKILL + ".upload_source_file", "readTarget": SKILL + ".read_source_attachment", "maxFiles": 1,
               "maxBytes": 10 * 1024 * 1024, "accept": ".html,.css,.js,.md,.txt,.json,.csv,.svg,.png,.jpg,.jpeg,.webp,.pdf"},
              {"id": "note", "title": "Как использовать", "type": "longText"},
              {"id": "content", "title": "Просмотр текста", "type": "longText", "disabled": True}]
    form = {"id": "source_editor", "type": "ui.form", "area": "main", "dataSource": query("query_source_files", id="$state.selected_source_material_id", resource="source_files"),
        "inputs": {"selectedStateKey": "selected_source_material_id", "fields": fields, "buttons": [
            {"id": "create", "label": "Добавить", "kind": "primary", "enabledIf": "$state.selected_source_material_id === ''"},
            {"id": "save", "label": "Сохранить", "kind": "primary", "enabledIf": "$state.selected_source_material_id !== ''"},
            {"id": "delete", "label": "Удалить", "kind": "danger", "enabledIf": "$state.selected_source_material_id !== ''"}]}, "actions": []}
    for button_id, operation in [("create", "create"), ("save", "update"), ("delete", "delete")]:
        params = {"resource": "source_files", "operation": operation}
        if operation != "create":
            params.update(id="$event.record.id", expected_revision="$event.record.revision")
        if operation == "delete":
            params["confirmed"] = True
        else:
            params["payload"] = {field["id"]: "$event.values." + field["id"] for field in fields if not field.get("disabled")}
        form["actions"].append(command("submit", "mutate_source_files", id=button_id, params=params,
            invalidates=["site-studio:sources"], followups=[{"type": "closeModal"}],
            **({"confirmation": {"message": "Удалить исходный материал?", "confirmLabel": "Удалить"}} if operation == "delete" else {})))
    app["modals"]["source_details"] = modal("Исходный материал", [form])
