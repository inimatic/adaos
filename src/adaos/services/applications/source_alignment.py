"""Adopt an accepted public Stable into publisher DEV using its verified parent.

The original inventory and the admitted result survive a crash. Publication,
runtime selection, Builder work plans and the maintenance line are independent.
"""
from __future__ import annotations

import json
from pathlib import Path
import re

import yaml

from adaos.domain.artifact_release import canonical_payload_digest
from adaos.services.artifact_pipeline.project_source_sync import capture_project
from adaos.services.artifact_pipeline.source_snapshots import SourceSnapshot
from adaos.services.artifact_pipeline.storage import atomic_write_bytes, atomic_write_json, mutation_lock
from adaos.services.development_source_admission import project_owned_refs, source_write_admission
from .edition_source import confirmed_edition


def basis_path(state, app):
    identity = canonical_payload_digest([app.publisher_ref, app.application_id])[7:]
    return Path(state) / "applications" / "development_bases" / (identity + ".json")


def read_basis(state, app):
    if not getattr(app, "publisher_ref", None):
        return None
    path = basis_path(state, app)
    if not path.is_file():
        return None
    result = json.loads(path.read_text(encoding="utf-8"))
    # SourceSync refreshes this local receipt during normal publisher observation.
    # Rendering an edition must not download the full retained source from Forge.
    head = (Path(state) / "artifact_pipeline" / "checkpoint-intents" / "projects"
            / app.legacy_project_id / "confirmed.json")
    if head.is_file():
        confirmation = json.loads(head.read_text(encoding="utf-8"))
        if (confirmation.get("commit") == result["source_commit"]
                and confirmation.get("snapshot_digest") == result["result_digest"]
                and confirmation.get("operation_id") == "align-" + result["plan_digest"][7:]
                and confirmation.get("integration")):
            result["integration"] = confirmation["integration"]
    return result


def combine(project, ancestor, published, working):
    """Apply non-overlapping file changes and retain independent local edits."""
    base, stable, dev = (dict(s.entries) for s in (ancestor, published, working))
    manifest = f"projects/{project}/project.yaml"
    definitions = [yaml.safe_load(files[manifest]) for files in (base, stable, dev)]
    if not all(d["id"] == project and set(project_owned_refs(d)) == set(project_owned_refs(definitions[0]))
               for d in definitions):
        return None, [], [manifest]
    merged, changed, conflicts = dict(dev), [], []
    for path in sorted(base.keys() | stable.keys()):
        previous, incoming, current = base.get(path), stable.get(path), dev.get(path)
        if previous == incoming or incoming == current:
            continue
        if current != previous:
            conflicts.append(path)
            continue
        changed.append(path)
        if incoming is None:
            del merged[path]
        else:
            merged[path] = incoming
    return (None if conflicts else SourceSnapshot(tuple(sorted(merged.items())))), changed, conflicts


class SourceAlignment:
    def __init__(self, store, app, sync, public_digest, *, refresh_catalog):
        self.store, self.app, self.sync = store, app, sync
        self.project = app.legacy_project_id
        self.public_digest = public_digest
        self.refresh_catalog = refresh_catalog
        self.folder = sync.root / self.project / "development-alignment"

    def _plan(self, digest):
        if self.public_digest() != digest:
            raise ValueError("Public Stable changed. Review its current source")
        release, candidate, published = confirmed_edition(self.store, self.app, digest, self.sync)
        with source_write_admission(self.sync.workspace / "projects"):
            working = capture_project(self.sync.workspace, self.project)
        if working.digest == published.digest:
            merged, changed, conflicts = working, [], []
        else:
            parent, _, ancestor = confirmed_edition(self.store, self.app, candidate.base_release_digest, self.sync)
            if parent.source_ref != candidate.base_source_ref:
                raise ValueError("The accepted parent differs from the Candidate source basis")
            merged, changed, conflicts = combine(self.project, ancestor, published, working)
        plan = {"application_id": self.app.application_id, "project_id": self.project,
                "release_digest": digest, "version": release.version, "source_ref": release.source_ref.to_dict(),
                "parent_release_digest": candidate.base_release_digest,
                "parent_source_ref": candidate.base_source_ref.to_dict() if candidate.base_source_ref else None,
                "working_digest": working.digest, "published_digest": published.digest,
                "result_digest": merged.digest if merged else None, "changed_count": len(changed),
                "conflict_count": len(conflicts), "changed_paths": changed[:100], "conflicts": conflicts[:100]}
        plan["plan_digest"] = canonical_payload_digest(plan)
        return plan, working, merged

    def plan(self, digest):
        pending = self.folder / "pending.json"
        if pending.is_file():
            return {**json.loads(pending.read_text(encoding="utf-8")), "state": "resume_required"}
        plan, _, merged = self._plan(digest)
        return {**plan, "state": "ready" if merged else "conflict"}

    def _apply_files(self, working, merged):
        before, after = dict(working.entries), dict(merged.entries)
        with source_write_admission(self.sync.workspace / "projects"):
            current = dict(capture_project(self.sync.workspace, self.project).entries)
            paths = sorted(before.keys() | after.keys() | current.keys())
            for p in paths:
                if current.get(p) not in (before.get(p), after.get(p)):
                    raise ValueError(f"DEV changed outside this source alignment. Review {p}")
            for p in paths:
                if current.get(p) == after.get(p):
                    continue
                target = self.sync.workspace / p
                if current.get(p) is None and (target.exists() or target.is_symlink()):
                    raise ValueError(f"Source target is already occupied: {p}")
                if after.get(p) is None:
                    target.unlink()
                else:
                    atomic_write_bytes(target, after[p])
            if capture_project(self.sync.workspace, self.project).digest != merged.digest:
                raise ValueError("DEV source differs after alignment. Resume this operation")

    def apply(self, digest, plan_digest):
        if not isinstance(plan_digest, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", plan_digest):
            raise ValueError("Supply the digest of the reviewed source alignment")
        with mutation_lock(self.folder / ".lock", timeout_s=120):
            pending = self.folder / "pending.json"
            operation = self.folder / plan_digest[7:]
            outcome = operation / "receipt.json"
            previous = read_basis(self.store.state_dir, self.app)
            if not outcome.is_file() and previous and previous["plan_digest"] == plan_digest:
                atomic_write_json(outcome, previous)
            if outcome.is_file():
                last = json.loads(outcome.read_text(encoding="utf-8"))
                if last["plan_digest"] != plan_digest or last["release_digest"] != digest:
                    raise ValueError("The completed alignment belongs to another reviewed release")
                if pending.is_file() and json.loads(pending.read_text(encoding="utf-8"))["plan_digest"] == plan_digest:
                    atomic_write_json(basis_path(self.store.state_dir, self.app), last)
                    pending.unlink()
                return last
            if pending.is_file():
                plan = json.loads(pending.read_text(encoding="utf-8"))
                if plan["plan_digest"] != plan_digest or plan["release_digest"] != digest:
                    raise ValueError("Resume the existing source alignment first")
            else:
                plan, before, merged = self._plan(digest)
                if plan["plan_digest"] != plan_digest or merged is None:
                    raise ValueError("Review the current source alignment and resolve any conflicting paths")
                atomic_write_bytes(operation / "before.zip", before.archive())
                atomic_write_bytes(operation / "result.zip", merged.archive())
                if self.public_digest() != digest:
                    raise ValueError("Public Stable changed. Review the current source")
                with source_write_admission(self.sync.workspace / "projects"):
                    if capture_project(self.sync.workspace, self.project).digest != before.digest:
                        raise ValueError("DEV advanced. Review the current source alignment")
                    atomic_write_json(pending, plan)
                    self._apply_files(before, merged)
                    plan["local_applied"] = True
                    atomic_write_json(pending, plan)
            working, merged = (SourceSnapshot.from_archive((operation / name).read_bytes())
                               for name in ("before.zip", "result.zip"))
            if (working.digest, merged.digest) != (plan["working_digest"], plan["result_digest"]):
                raise ValueError("Source alignment inventory differs from the admitted plan")
            if not plan.get("local_applied"):
                self._apply_files(working, merged)
                plan["local_applied"] = True
                atomic_write_json(pending, plan)
            projects = self.sync.workspace / "projects"
            with source_write_admission(projects):
                self.refresh_catalog(projects / self.project / "project.yaml")
            saved = self.sync.checkpoint_frozen(self.project, "development",
                operation_id="align-" + plan["plan_digest"][7:], snapshot=merged)
            receipt = saved.get("confirmed") or {}
            if (receipt.get("snapshot_digest") != merged.digest or receipt.get("change_id") != "development"
                    or receipt.get("operation_id") != "align-" + plan["plan_digest"][7:]):
                raise ValueError("Await confirmation of the canonical development source")
            result = {k: plan[k] for k in ("application_id", "project_id", "release_digest", "version", "source_ref", "published_digest",
                      "plan_digest", "working_digest", "result_digest", "parent_release_digest")}
            result.update(schema="adaos.applications.development_basis.v1", state="checkpointed",
                          source_commit=receipt["commit"], source_branch=receipt["branch"], integration=receipt.get("integration"))
            atomic_write_json(outcome, result)
            atomic_write_json(basis_path(self.store.state_dir, self.app), result)
            pending.unlink()
            return result
