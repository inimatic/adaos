import copy
import json

from adaos.services.builder.semantic_locale_projection import apply_display_localizations, read_semantic_locale_dictionaries


def test_display_translation_projection_keeps_literals_state_actions_and_exact_existing_refs():
    authored={"title_i18n":{"key":"title","fallback":"Example"},
              "layout":{"regions":[{"label_i18n":{"key":"label","fallback":"View","translations":{"ru":"Уже задано"}}}]},
              "dataSource":{"kind":"static","literal":True,"value":{"title_i18n":{"key":"title","fallback":"Data"}}},
              "initialState":{"title_i18n":{"key":"title"}},
              "actions":[{"params":{"title_i18n":{"key":"title"}}}],
              "record":{"key":"title","fallback":"Not a display ref"},
              "widgets":[{"title_i18n":{"key":"no_such_key"}}]}
    before=copy.deepcopy(authored);result=copy.deepcopy(authored)
    apply_display_localizations(result,{"en":{"title":"Example","label":"View"},"ru":{"title":"Пример","label":"Вид"}})
    assert result["title_i18n"]["translations"]=={"en":"Example","ru":"Пример"}
    assert result["layout"]["regions"][0]["label_i18n"]["translations"]=={"en":"View","ru":"Уже задано"}
    for key in ("dataSource","initialState","actions","record","widgets"):
        assert result[key]==before[key]
    assert authored==before


def test_parameterized_display_localization_preserves_data_dependency_and_identity():
    value = {"title_i18n": {"key": "review", "fallback": "Review {project}",
        "dataParams": {"project": {"source": "state", "path": "applicationTitle",
                                   "fallback": {"translations": {"en": "Unknown", "ru": "Нет данных"}}}}}}
    retained = copy.deepcopy(value["title_i18n"]["dataParams"])
    apply_display_localizations(value, {"en": {"review": "Review {project}"},
                                       "ru": {"review": "Проверьте {project}"}})
    assert value["title_i18n"]["translations"] == {"en": "Review {project}", "ru": "Проверьте {project}"}
    assert value["title_i18n"]["dataParams"] == retained


def test_exact_confirmation_display_only_for_real_widget_actions():
    label = {"key":"command.label","fallback":"Return","translations":{"en":"Return"}}
    message = {"key":"command.confirmation","fallback":"Confirm?"}
    action = {"id":"return","type":"resourceOperation","on":"submit","target":"loan",
              "enabledIf":"$state.selection !== ''",
              "params":{"operation_id":"update","payload":{"status":"returned","message_i18n":copy.deepcopy(message)}},
              "confirmation":{"message":"Confirm?","message_i18n":copy.deepcopy(message),
                  "confirmLabel":"Return","confirmLabel_i18n":copy.deepcopy(label),
                  "other_i18n":copy.deepcopy(message)}}
    widget = {"id":"editor","type":"item.editor","actions":[action],
              "dataSource":{"kind":"static","literal":True,"value":{"actions":[copy.deepcopy(action)]}}}
    authored = {"ui":{"application":{"desktop":{"pageSchema":{"widgets":[
        {"id":"group","type":"layout.group","children":[widget]}]}},
        "modals":{"edit":{"schema":{"widgets":[copy.deepcopy(widget)]}}}}}}
    result = copy.deepcopy(authored)
    dictionaries = {"en":{"command.label":"Return equipment","command.confirmation":"Confirm return?"},
                    "ru":{"command.label":"Вернуть","command.confirmation":"Подтвердить возврат?"}}
    apply_display_localizations(result,dictionaries)
    expected = copy.deepcopy(widget)
    expected["actions"][0]["confirmation"]["message_i18n"]["translations"] = {
        "en":"Confirm return?","ru":"Подтвердить возврат?"}
    expected["actions"][0]["confirmation"]["confirmLabel_i18n"]["translations"] = {"en":"Return","ru":"Вернуть"}
    app = result["ui"]["application"]
    assert app["desktop"]["pageSchema"]["widgets"][0]["children"][0] == expected
    assert app["modals"]["edit"]["schema"]["widgets"][0] == expected
    assert widget["actions"][0]["confirmation"]["message_i18n"] == message
    first = copy.deepcopy(result)
    apply_display_localizations(result,dictionaries)
    assert result == first


def test_choice_values_use_exact_owner_locale_texts_in_existing_renderer_fields():
    from jsonschema import Draft202012Validator
    from pathlib import Path
    # One exact value appears in four ordinary field projections. Its label
    # must neither change the canonical token nor depend on a global dictionary.
    field = {"valueI18nPrefix":"value.status.","valueLabels":{"out":"Out","returned":"Returned","unknown":"Unknown"},
             "valueLabelI18n":{"out":{"translations":{"ru":"Выдано сейчас"}}}}
    types = {"ui.table":"columns","ui.list":"meta","item.details":"fields","collection.board":"cardFields"}
    widgets = [{"id":name,"type":name,"inputs":{key:[{"key":"status",**copy.deepcopy(field)}]},
                "dataSource":{"kind":"static","literal":True,"value":[{"id":"1","status":"out",**copy.deepcopy(field)}]},
                "actions":[{"id":"update","params":{"payload":{"status":"returned"}}}]}
               for name,key in types.items()]
    live={"id":"live","type":"item.details","inputs":{"fields":[{"id":"status",**copy.deepcopy(field),
                "optionsDataSource":{"kind":"resourceQuery","resourceType":"related"}}]}}
    authored={"ui":{"application":{"desktop":{"pageSchema":{"widgets":[{"id":"group","type":"layout.group","children":[*widgets,live]}]}},
            "modals":{"review":{"schema":{"widgets":[copy.deepcopy(widgets[2])]}}}}}}
    original=copy.deepcopy(authored)
    result=copy.deepcopy(authored)
    dictionaries={"en":{"value.status.out":"Out","value.status.returned":"Returned"},
                  "ru":{"value.status.out":"Выдано","value.status.returned":"Возвращено"}}
    apply_display_localizations(result,dictionaries)
    app=result["ui"]["application"]
    children=app["desktop"]["pageSchema"]["widgets"][0]["children"]
    expected={"out":{"key":"value.status.out","fallback":"Out","translations":{"en":"Out","ru":"Выдано сейчас"}},
              "returned":{"key":"value.status.returned","fallback":"Returned","translations":{"en":"Returned","ru":"Возвращено"}}}
    for index,(kind,key) in enumerate(types.items()):
        actual=children[index]["inputs"][key][0]
        assert actual["valueLabelI18n"]==expected
        assert actual["valueLabels"]==field["valueLabels"] and actual["valueI18nPrefix"]==field["valueI18nPrefix"]
        assert children[index]["dataSource"]==widgets[index]["dataSource"]
        assert children[index]["actions"]==widgets[index]["actions"]
    assert children[-1]==live
    assert app["modals"]["review"]["schema"]["widgets"][0]["inputs"]["fields"][0]["valueLabelI18n"]==expected
    assert authored==original
    assert "unknown" not in expected
    # Runtime descriptor is typed; data parameters in a stored choice caption
    # are not a second, implicit dependency on an observed record.
    schema=json.loads((Path(__file__).resolve().parents[1]/"src/adaos/abi/webui.v1.schema.json").read_text("utf-8"))
    validator=Draft202012Validator({"$defs":schema["$defs"],"$ref":"#/$defs/choiceValueLabelTexts"})
    validator.validate(expected)
    invalid=copy.deepcopy(expected);invalid["out"]["dataParams"]={"field":{"source":"record","path":"title","fallback":"Unknown"}}
    assert not validator.is_valid(invalid)
    again=copy.deepcopy(result);apply_display_localizations(again,dictionaries);assert again==result


def test_activity_fixture_projects_only_literal_display_annotations_not_owner_data():
    row = {"id": "exact", "title": "Menu", "title_i18n": {"key": "menu"}, "current": True,
           "reference": "sample:menu"}
    page = {"meta": {"builder": {"activity_experience": {"id": "fixture", "observation": "fixture"}}},
            "widgets": [
                {"id": "fixture", "type": "ui.list", "dataSource": {"kind": "static", "literal": True, "value": [copy.deepcopy(row)]}},
                {"id": "bound", "type": "ui.list", "dataSource": {"kind": "static", "value": [copy.deepcopy(row)]}},
                {"id": "live", "type": "ui.list", "dataSource": {"kind": "skill", "name": "owner.read", "params": copy.deepcopy(row)}},
                {"id": "summary", "type": "static.markdown", "dataSource": {"kind": "static", "literal": True,
                    "value": "Menu", "value_i18n": {"key": "menu"}}},
            ]}
    authored = {"ui": {"application": {"desktop": {"pageSchema": page}}}}
    before = copy.deepcopy(authored)
    apply_display_localizations(authored, {"ru": {"menu": "Меню"}})
    fixture = page["widgets"][0]["dataSource"]["value"][0]
    assert fixture["title_i18n"]["translations"] == {"ru": "Меню"}
    assert {key: value for key, value in fixture.items() if key != "title_i18n"} == {key: value for key, value in row.items() if key != "title_i18n"}
    assert page["widgets"][1:3] == before["ui"]["application"]["desktop"]["pageSchema"]["widgets"][1:3]
    summary = page["widgets"][3]["dataSource"]
    assert summary["value"] == "Menu" and summary["value_i18n"]["translations"] == {"ru": "Меню"}


def test_only_fixed_owned_valid_dictionary_files_are_loaded(tmp_path):
    directory=tmp_path/"assets/i18n";directory.mkdir(parents=True)
    (directory/"en.json").write_text(json.dumps({"title":"Example"}),encoding="utf-8")
    (directory/"ru.json").write_text(json.dumps({"title":{"not":"text"}}),encoding="utf-8")
    (directory/"other.json").write_text(json.dumps({"title":"Not admitted"}),encoding="utf-8")
    assert read_semantic_locale_dictionaries(tmp_path)=={"en":{"title":"Example"}}
