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
