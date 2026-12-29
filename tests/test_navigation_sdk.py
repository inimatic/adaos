from __future__ import annotations

import pytest

from adaos.sdk import navigation


def test_shared_root_registration_link_preserves_the_code_and_selected_origin():
    query = "/?intent=connect.register&zone=ru&subnet_id=example&user_code=1234"
    local = "http://localhost:8100"
    assert navigation.client_registration_url("https://inimatic.com" + query, base_url=local) == local + query
    external = "https://login.example" + query
    assert navigation.client_registration_url(external, base_url=local) == external


def test_trial_link_has_one_webspace_and_preserves_old_bookmarks():
    target = navigation.webspace_destination(zone="ru", subnet_id="sn_test", webspace_id="desktop", space_kind="workspace",
        expected_scenario_id="media_center", trial_review_id="cupdate." + "a" * 26)
    url = navigation.build_url(target)
    assert "&webspace=" not in url
    assert navigation.parse_url(url.replace("webspace_id=", "webspace=")) == target
    assert navigation.parse_url(url + "&webspace=desktop") == target
    for query in ("&webspace=dev1", "&webspace_id=desktop", "&webspace=desktop&webspace=dev1"):
        with pytest.raises(ValueError):
            navigation.parse_url(url + query)


def test_builder_ticket_link_requires_exact_authenticated_builder_destination():
    target = navigation.webspace_destination(zone="ru", subnet_id="A", webspace_id="desktop", space_kind="workspace",
                                             expected_scenario_id="builder", builder_ticket_id="dticket.42")
    assert navigation.parse_url(navigation.build_url(target)) == target
    current = {"authenticated": True, "zone": "ru", "subnet_id": "A", "webspace_id": "desktop",
               "state_sync_fresh": True, "current_scenario_id": "applications"}
    assert navigation.resolve_destination(target, current=current)["action"] == "open"
    assert navigation.resolve_destination(target, current={**current, "subnet_id": "B"})["action"] == "switch_subnet"
    for different in ({"expected_scenario_id": "applications"}, {"intent": "auth.login"}, {"builder_ticket_id": "../42"}):
        with pytest.raises(ValueError):
            navigation.validate_destination({**target, **different})


def test_registration_url_uses_intent_as_the_only_discriminator() -> None:
    destination = navigation.registration_destination("4931-E638", zone="ru")

    url = navigation.build_url(destination, base_url="https://inimatic.com")

    assert url == "https://inimatic.com/?intent=connect.register&zone=ru&user_code=4931-E638"
    assert "mode=" not in url
    assert navigation.parse_url(url) == destination


def test_alpha_review_link_requires_the_ui_rendered_on_the_selected_desktop() -> None:
    digest = "a" * 64
    target = navigation.webspace_destination(zone="lo", subnet_id="sn_test", webspace_id="dev1-dev-dev",
        space_kind="development", expected_scenario_id="recipes", expected_revision="003",
        preview_stage="prototype", expected_ui_digest="sha256:" + digest)
    assert navigation.parse_url(navigation.build_url(target)) == target
    context = {"zone": "lo", "subnet_id": "sn_test", "authenticated": True, "webspace_id": "dev1-dev-dev",
               "state_sync_fresh": True, "current_scenario_id": "recipes", "current_revision": "003"}
    identity = {"schema": "adaos.materialization.identity.v1", "scenario_id": "recipes", "revision": "003",
        "webspace_id": "dev1-dev-dev", "source_fingerprint": "prototype_sha256_" + digest}
    for different in (None, {}, dict(identity, revision="004"), dict(identity, webspace_id="dev1-dev"),
                      dict(identity, source_fingerprint="automation_sha256_" + digest)):
        resolution = navigation.resolve_destination(target, current={**context, "materialization_identity": different})
        assert resolution["status"] == "blocked" and [choice["id"] for choice in resolution["choices"]] == ["cancel"]
    assert navigation.resolve_destination(target, current={**context, "materialization_identity": identity})["reason"] == "reviewed_preview_matches"
    with pytest.raises(ValueError, match="Alpha review"):
        navigation.validate_destination({**target, "expected_revision": ""})


def test_node_connect_url_carries_root_join_code_and_local_hint() -> None:
    destination = navigation.node_connect_destination(
        "ABCD-EFGH",
        root_url="https://ru.api.inimatic.com/",
        zone="ru",
        subnet_id="sn_test",
    )

    url = navigation.build_url(destination, base_url="https://inimatic.com")

    assert url == (
        "https://inimatic.com/?intent=node.connect&zone=ru&subnet_id=sn_test"
        "&root_url=https%3A%2F%2Fru.api.inimatic.com&join_code=ABCD-EFGH&try_local_hub=1"
    )
    assert navigation.parse_url(url) == destination
    resolution = navigation.resolve_destination(destination, current={})
    assert (resolution["status"], resolution["action"], resolution["reason"]) == (
        "ready",
        "connect_node",
        "node_connect_intent_ready",
    )


def test_webspace_url_preserves_the_full_expected_context() -> None:
    destination = navigation.webspace_destination(
        zone="ru",
        subnet_id="sn_6acf0c01",
        webspace_id="dev1-dev",
        space_kind="preview",
        expected_scenario_id="test05_recipes",
        expected_revision="UI 003",
        preview_stage="prototype",
    )

    url = navigation.build_url(destination, base_url="https://inimatic.com")

    assert url == (
        "https://inimatic.com/?intent=webspace.open&zone=ru&subnet_id=sn_6acf0c01"
        "&webspace_id=dev1-dev&space_kind=preview&expected_scenario_id=test05_recipes"
        "&expected_revision=UI+003&preview_stage=prototype"
    )
    assert navigation.parse_url(url) == destination


def test_drive_download_url_contains_zone_and_public_token_only() -> None:
    destination = navigation.drive_download_destination("pub_1234567890abcdef", zone="ru")

    url = navigation.build_url(destination, base_url="https://inimatic.com")

    assert url == "https://inimatic.com/?intent=drive.download&zone=ru&public_token=pub_1234567890abcdef"
    assert "subnet_id=" not in url
    assert navigation.parse_url(url) == destination
    resolution = navigation.resolve_destination(destination, current={})
    assert (resolution["status"], resolution["action"]) == ("ready", "download")


def test_drive_view_url_contains_zone_and_public_token_only() -> None:
    destination = navigation.drive_view_destination("pub_1234567890abcdef", zone="ru")

    url = navigation.build_url(destination, base_url="https://inimatic.com")

    assert url == "https://inimatic.com/?intent=drive.view&zone=ru&public_token=pub_1234567890abcdef"
    assert "subnet_id=" not in url
    assert navigation.parse_url(url) == destination
    resolution = navigation.resolve_destination(destination, current={})
    assert (resolution["status"], resolution["action"], resolution["reason"]) == (
        "ready",
        "open",
        "drive_view_intent_ready",
    )


def test_mode_is_rejected_instead_of_silently_normalized() -> None:
    with pytest.raises(ValueError, match="mode is unsupported"):
        navigation.parse_url("https://inimatic.com/?mode=registration&user_code=4931-E638")


def test_webspace_resolution_is_ordered_and_never_mutates_state() -> None:
    destination = navigation.webspace_destination(
        zone="ru",
        subnet_id="sn_6acf0c01",
        webspace_id="dev1-dev",
        space_kind="preview",
        expected_scenario_id="test05_recipes",
        expected_revision="UI 003",
        preview_stage="prototype",
    )

    zone = navigation.resolve_destination(destination, current={"zone": "lo", "authenticated": True})
    assert (zone["status"], zone["action"], zone["reason"]) == (
        "input_required",
        "switch_zone",
        "zone_mismatch",
    )

    auth = navigation.resolve_destination(destination, current={"zone": "ru", "authenticated": False})
    assert (auth["status"], auth["action"]) == ("waiting", "authenticate")

    subnet = navigation.resolve_destination(
        destination,
        current={"zone": "ru", "authenticated": True, "subnet_id": "sn_other"},
    )
    assert (subnet["status"], subnet["action"]) == ("input_required", "switch_subnet")

    webspace = navigation.resolve_destination(
        destination,
        current={
            "zone": "ru",
            "authenticated": True,
            "subnet_id": "sn_6acf0c01",
            "webspace_id": "desktop",
        },
    )
    assert (webspace["status"], webspace["action"]) == ("input_required", "switch_webspace")

    stale = navigation.resolve_destination(
        destination,
        current={
            "zone": "ru",
            "authenticated": True,
            "subnet_id": "sn_6acf0c01",
            "webspace_id": "dev1-dev",
            "space_kind": "preview",
            "state_sync_fresh": False,
        },
    )
    assert (stale["status"], stale["action"]) == ("waiting", "wait_for_sync")

    mismatch = navigation.resolve_destination(
        destination,
        current={
            "zone": "ru",
            "authenticated": True,
            "subnet_id": "sn_6acf0c01",
            "webspace_id": "dev1-dev",
            "space_kind": "preview",
            "state_sync_fresh": True,
            "current_scenario_id": "other",
            "current_revision": "UI 002",
        },
    )
    assert (mismatch["status"], mismatch["action"]) == ("input_required", "confirm_scenario")
    assert [choice["id"] for choice in mismatch["choices"]] == [
        "open_current",
        "switch_to_expected",
        "cancel",
    ]

    ready = navigation.resolve_destination(
        destination,
        current={
            "zone": "ru",
            "authenticated": True,
            "subnet_id": "sn_6acf0c01",
            "webspace_id": "dev1-dev",
            "space_kind": "preview",
            "state_sync_fresh": True,
            "current_scenario_id": "test05_recipes",
            "current_revision": "UI 003",
        },
    )
    assert (ready["status"], ready["action"], ready["reason"]) == (
        "ready",
        "open",
        "destination_matches_current_context",
    )
