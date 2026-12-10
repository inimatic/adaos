"""Shape-level checks; the Application provider has separate integration tests."""

import pytest

from adaos.ports.resource_registry import (
    MAX_REGISTRY_CHANGE_BATCH_ITEMS,
    MAX_REGISTRY_CURSOR_LENGTH,
    MAX_REGISTRY_EVENT_REF_LENGTH,
    MAX_REGISTRY_PAGE_ITEMS,
    MAX_REGISTRY_REASON_CODE_LENGTH,
    MAX_REGISTRY_RESOURCE_REF_LENGTH,
    MAX_REGISTRY_REVISION_LENGTH,
    MAX_REGISTRY_VISIBILITY_REF_LENGTH,
    RegistryChange,
    RegistryChangeBatch,
    RegistryCursorCodec,
    RegistryCut,
    RegistryPage,
    RegistryPolicyObservation,
    RegistryRecord,
    RegistryReadConstraint,
)


def test_registry_policy_and_cursor_dependencies_have_common_shapes():
    assert RegistryPolicyObservation(False).allowed is False
    assert RegistryPolicyObservation(True, "visibility:owner-v1").visibility_ref == "visibility:owner-v1"
    assert len(RegistryPolicyObservation(
        True, "v" * MAX_REGISTRY_VISIBILITY_REF_LENGTH
    ).visibility_ref) == MAX_REGISTRY_VISIBILITY_REF_LENGTH
    with pytest.raises(ValueError):
        RegistryPolicyObservation(1, "visibility:owner-v1")
    with pytest.raises(ValueError):
        RegistryPolicyObservation(True, " ")
    with pytest.raises(ValueError, match="maximum length"):
        RegistryPolicyObservation(False, "v" * (MAX_REGISTRY_VISIBILITY_REF_LENGTH + 1))
    codec = RegistryCursorCodec(lambda **_: "cursor", lambda **_: 0)
    assert callable(codec.encode) and callable(codec.decode)
    with pytest.raises(ValueError):
        RegistryCursorCodec(None, lambda **_: 0)


def test_registry_cut_is_owner_and_collection_scoped():
    with pytest.raises(ValueError):
        RegistryCut("", "applications", "token")
    before = RegistryCut("hub:owner", "applications", "first")
    after = RegistryCut("hub:owner", "applications", "next")
    assert RegistryChangeBatch("ready", before, after).next_cut == after
    for other in (
        RegistryCut("hub:other", before.collection_ref, "next"),
        RegistryCut(before.authority_ref, "devices", "next"),
    ):
        with pytest.raises(ValueError, match="cannot cross"):
            RegistryChangeBatch("ready", before, other)


def test_registry_cut_refs_and_opaque_token_are_bounded():
    for args in (
        ("h" * 201, "applications", "token"),
        ("hub:owner", "c" * 201, "token"),
        ("hub:owner", "applications", "t" * 4097),
    ):
        with pytest.raises(ValueError, match="bounded"):
            RegistryCut(*args)


def test_registry_cut_mapping_rejects_coercion_and_unknown_fields():
    valid = {"authority_ref": "hub:owner", "collection_ref": "applications", "token": "cut"}
    assert RegistryCut.from_mapping(valid) == RegistryCut("hub:owner", "applications", "cut")
    for invalid in (
        {**valid, "authority_ref": 7},
        {**valid, "extra": "ignored"},
    ):
        with pytest.raises(ValueError):
            RegistryCut.from_mapping(invalid)


def test_requested_read_consistency_is_explicit():
    cut = RegistryCut("hub:owner", "applications", "first")
    assert RegistryReadConstraint("exact", cut).cut == cut
    assert RegistryReadConstraint("at_least", cut).mode == "at_least"
    assert RegistryReadConstraint().mode == "current"
    assert RegistryReadConstraint("last_known").cut is None
    for mode in ("exact", "at_least"):
        with pytest.raises(ValueError):
            RegistryReadConstraint(mode)
    with pytest.raises(ValueError):
        RegistryReadConstraint("current", cut)


def test_registry_read_constraint_mapping_is_typed_and_strict():
    raw_cut = {"authority_ref": "hub:owner", "collection_ref": "applications", "token": "cut"}
    parsed = RegistryReadConstraint.from_mapping({"mode": "at_least", "cut": raw_cut})
    assert parsed == RegistryReadConstraint("at_least", RegistryCut.from_mapping(raw_cut))
    assert RegistryReadConstraint.from_mapping({}).mode == "current"
    for invalid in (
        {"mode": "at_least"},
        {"mode": "current", "cut": None},
        {"mode": "other"},
        {"mode": "current", "extra": False},
    ):
        with pytest.raises(ValueError):
            RegistryReadConstraint.from_mapping(invalid)


def test_resync_does_not_advance_checkpoint_or_expose_changes():
    cut = RegistryCut("hub:owner", "applications", "first")
    change = RegistryChange("event:opaque", "application:demo", "remove")
    with pytest.raises(ValueError, match="cannot carry a failure reason"):
        RegistryChangeBatch(
            "ready", cut, next_cut=cut, reason_code="registry_change_gap"
        )
    assert RegistryChangeBatch(
        "resync_required", cut, reason_code="registry_change_gap"
    ).next_cut is None
    with pytest.raises(ValueError, match="requires a reason code"):
        RegistryChangeBatch("resync_required", cut)
    with pytest.raises(ValueError):
        RegistryChangeBatch("resync_required", cut, next_cut=cut)
    with pytest.raises(ValueError):
        RegistryChangeBatch("denied", cut, changes=(change,))
    with pytest.raises(ValueError):
        RegistryChangeBatch("ready", cut)


def test_registry_change_batch_enforces_shared_maximum():
    cut = RegistryCut("hub:owner", "applications", "checkpoint")
    changes = tuple(
        RegistryChange(f"event:{index}", "application:demo", "remove")
        for index in range(MAX_REGISTRY_CHANGE_BATCH_ITEMS + 1)
    )
    assert len(changes[:-1]) == MAX_REGISTRY_CHANGE_BATCH_ITEMS
    accepted = RegistryChangeBatch("ready", cut, next_cut=cut, changes=changes[:-1])
    assert len(accepted.changes) == MAX_REGISTRY_CHANGE_BATCH_ITEMS
    with pytest.raises(ValueError, match="maximum item count"):
        RegistryChangeBatch("ready", cut, next_cut=cut, changes=changes)


def test_registry_changes_require_stable_refs_and_supported_scalar_revision():
    assert RegistryChange("event:opaque", "application:demo", "upsert", 2).revision == 2
    bounded = RegistryChange(
        "e" * MAX_REGISTRY_EVENT_REF_LENGTH,
        "r" * MAX_REGISTRY_RESOURCE_REF_LENGTH,
        "remove",
    )
    assert len(bounded.event_ref) == MAX_REGISTRY_EVENT_REF_LENGTH
    assert len(bounded.resource_ref) == MAX_REGISTRY_RESOURCE_REF_LENGTH
    for args in (
        ("", "application:demo", "upsert", 2),
        ("e" * (MAX_REGISTRY_EVENT_REF_LENGTH + 1), "application:demo", "remove", None),
        ("event:opaque", " ", "remove", None),
        ("event:opaque", "r" * (MAX_REGISTRY_RESOURCE_REF_LENGTH + 1), "remove", None),
        ("event:opaque", "application:demo", "update", 2),
        ("event:opaque", "application:demo", "upsert", None),
        ("event:opaque", "application:demo", "upsert", True),
        ("event:opaque", "application:demo", "upsert", " "),
        ("event:opaque", "application:demo", "upsert", 0),
        ("event:opaque", "application:demo", "upsert", -1),
        ("event:opaque", "application:demo", "remove", "v" * (MAX_REGISTRY_REVISION_LENGTH + 1)),
    ):
        with pytest.raises(ValueError):
            RegistryChange(*args)


def test_registry_records_require_nonblank_resource_ref_and_revision():
    assert RegistryRecord("application:demo", "sha256:abc", {}).revision == "sha256:abc"
    assert len(RegistryRecord("application:demo", "v" * MAX_REGISTRY_REVISION_LENGTH, {}).revision) == MAX_REGISTRY_REVISION_LENGTH
    assert len(RegistryRecord("r" * MAX_REGISTRY_RESOURCE_REF_LENGTH, 1, {}).resource_ref) == MAX_REGISTRY_RESOURCE_REF_LENGTH
    for resource_ref, revision in (
        ("", 1),
        ("r" * (MAX_REGISTRY_RESOURCE_REF_LENGTH + 1), 1),
        ("application:demo", True),
        ("application:demo", " "),
        ("application:demo", "v" * (MAX_REGISTRY_REVISION_LENGTH + 1)),
        ("application:demo", 0),
        ("application:demo", -1),
    ):
        with pytest.raises(ValueError):
            RegistryRecord(resource_ref, revision, {})


def test_ready_empty_and_unavailable_are_not_the_same_read():
    cut = RegistryCut("hub:owner", "applications", "first")
    assert RegistryPage("ready", cut).records == ()
    with pytest.raises(ValueError, match="cannot carry a failure reason"):
        RegistryPage("ready", cut, reason_code="registry_read_failed")
    assert RegistryPage("ready", cut) != RegistryPage(
        "unavailable", reason_code="registry_read_failed"
    )
    with pytest.raises(ValueError, match="requires a reason code"):
        RegistryPage("unavailable")
    record = RegistryRecord("application:demo", 1, {"title": "Demo"})
    with pytest.raises(ValueError, match="cannot expose"):
        RegistryPage("denied", records=(record,))
    with pytest.raises(ValueError, match="cannot expose"):
        RegistryPage("resync_required", cut, next_cursor="old")
    with pytest.raises(ValueError, match="requires a collection cut"):
        RegistryPage("ready", next_cursor="unbound")
    with pytest.raises(ValueError, match="ready registry page requires a collection cut"):
        RegistryPage("ready")
    assert len(RegistryPage("ready", cut, next_cursor="c" * MAX_REGISTRY_CURSOR_LENGTH).next_cursor) == MAX_REGISTRY_CURSOR_LENGTH
    with pytest.raises(ValueError, match="invalid registry continuation"):
        RegistryPage("ready", cut, next_cursor="c" * (MAX_REGISTRY_CURSOR_LENGTH + 1))
    assert RegistryPage("ready", cut, position=12).position == 12
    with pytest.raises(ValueError, match="display page position"):
        RegistryPage("ready", cut, position=-1)
    with pytest.raises(ValueError, match="display page position"):
        RegistryPage("denied", reason_code="registry_access_denied", position=0)


def test_registry_page_enforces_shared_maximum():
    cut = RegistryCut("hub:owner", "applications", "checkpoint")
    records = tuple(
        RegistryRecord(f"application:demo-{index}", index + 1, {})
        for index in range(MAX_REGISTRY_PAGE_ITEMS + 1)
    )
    accepted = RegistryPage("ready", cut, records=records[:-1])
    assert len(accepted.records) == MAX_REGISTRY_PAGE_ITEMS
    with pytest.raises(ValueError, match="maximum item count"):
        RegistryPage("ready", cut, records=records)


def test_registry_read_containers_reject_malformed_mutable_shapes():
    cut = RegistryCut("hub:owner", "applications", "checkpoint")
    record = RegistryRecord("application:demo", 1, {"title": "Demo"})
    change = RegistryChange("event:opaque", "application:demo", "upsert", 2)

    with pytest.raises(ValueError, match="invalid registry read cut"):
        RegistryReadConstraint("exact", "not-a-cut")
    with pytest.raises(ValueError, match="invalid registry page cut"):
        RegistryPage("ready", cut="not-a-cut")
    with pytest.raises(ValueError, match="immutable record tuple"):
        RegistryPage("ready", cut, records=[record])
    with pytest.raises(ValueError, match="immutable record tuple"):
        RegistryPage("ready", cut, records=(object(),))
    with pytest.raises(ValueError, match="invalid registry continuation"):
        RegistryPage("ready", cut, next_cursor=" ")
    assert RegistryPage("unavailable", reason_code="registry_read_failed").reason_code == "registry_read_failed"
    assert len(RegistryPage(
        "unavailable", reason_code="r" * MAX_REGISTRY_REASON_CODE_LENGTH
    ).reason_code) == MAX_REGISTRY_REASON_CODE_LENGTH
    for reason in (
        " ",
        "Private path C:\\secret",
        "Uppercase",
        "bad-code",
        "1starts_with_number",
        "r" * (MAX_REGISTRY_REASON_CODE_LENGTH + 1),
    ):
        with pytest.raises(ValueError, match="bounded lowercase code"):
            RegistryPage("unavailable", reason_code=reason)

    with pytest.raises(ValueError, match="owner cut"):
        RegistryChangeBatch("ready", after="not-a-cut", next_cut=cut)
    with pytest.raises(ValueError, match="immutable change tuple"):
        RegistryChangeBatch("ready", cut, next_cut=cut, changes=[change])
    with pytest.raises(ValueError, match="immutable change tuple"):
        RegistryChangeBatch("ready", cut, next_cut=cut, changes=(object(),))
    with pytest.raises(ValueError, match="continuation flag"):
        RegistryChangeBatch("ready", cut, next_cut=cut, has_more=1)
    assert RegistryChangeBatch("denied", cut, reason_code="registry_access_denied").reason_code == "registry_access_denied"
    with pytest.raises(ValueError, match="bounded lowercase code"):
        RegistryChangeBatch("denied", cut, reason_code="private node alpha")
