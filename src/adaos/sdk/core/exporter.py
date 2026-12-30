"""Export tool metadata for discovery by LLMs and other clients."""

from __future__ import annotations

import importlib
import dataclasses
import hashlib
import inspect
import json
import os
import pkgutil
import re
import subprocess
import sys
import types
from collections import abc as collections_abc
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Any, Dict, List, Literal, Tuple, Union, get_args, get_origin, get_type_hints, is_typeddict

from .capability_packs import human_decision_capability_pack
from .notification_capabilities import notification_capability_pack
from .decorators import emits_map, event_payloads, tools_meta, tools_registry

_ALLOWED_TOOL_PREFIXES: Tuple[str, ...] = ("manage.", "skills.", "scenarios.", "resources.")
_DISCOVERY_PACKAGES: Tuple[str, ...] = ("adaos.sdk.manage", "adaos.sdk.data")
_PUBLIC_FACADE_MODULES: Tuple[str, ...] = (
    "adaos.sdk.ai",
    "adaos.sdk.developer.compositions",
    "adaos.sdk.developer.conversational",
    "adaos.sdk.developer.prompt_context",
    "adaos.sdk.development_tickets",
    "adaos.sdk.access",
    "adaos.sdk.applications",
    "adaos.sdk.automation",
    "adaos.sdk.builder.applications",
    "adaos.sdk.builder.automation",
    "adaos.sdk.builder.conversation",
    "adaos.sdk.builder.preview",
    "adaos.sdk.builder.prototype",
    "adaos.sdk.builder.workflow",
    "adaos.sdk.builder.semantic_ui",
    "adaos.sdk.builder.observability",
    "adaos.sdk.chat",
    "adaos.sdk.control_plane",
    "adaos.sdk.conversation",
    "adaos.sdk.continuations",
    "adaos.sdk.skills.lifecycle",
    "adaos.sdk.context",
    "adaos.sdk.data.blob",
    "adaos.sdk.data.context",
    "adaos.sdk.data.skill_env",
    "adaos.sdk.data.configuration",
    "adaos.sdk.data.lifecycle",
    "adaos.sdk.data.pending_actions",
    "adaos.sdk.data.preview_binding",
    "adaos.sdk.data.projects",
    "adaos.sdk.data.secrets",
    "adaos.sdk.deployment",
    "adaos.sdk.distributed",
    "adaos.sdk.execution",
    "adaos.sdk.io.video",
    "adaos.sdk.llm.content",
    "adaos.sdk.llm.images",
    "adaos.sdk.llm.media",
    "adaos.sdk.notifications",
    "adaos.sdk.testing",
    "adaos.sdk.providers.drive",
    "adaos.sdk.providers.file_mounts",
    "adaos.sdk.public_sites",
    "adaos.sdk.developer.documents",
    "adaos.sdk.research",
    "adaos.sdk.resources",
    "adaos.sdk.root.management",
    "adaos.sdk.site_studio",
    "adaos.sdk.status",
    "adaos.sdk.subnet_nodes",
    "adaos.sdk.subscriptions",
    "adaos.sdk.system",
    "adaos.sdk.web",
    "adaos.sdk.workflow",
)
_PUBLIC_FACADE_SUMMARIES: dict[str, str] = {
    "adaos.sdk.root.management": "Configure the Global Root LLM scheduler using an authenticated Root operator client.",
    "adaos.sdk.builder.conversation": "Answer a free Builder turn using the selected model, scoped project evidence and the current conversation. Proposed actions require the owner's admission.",
    "adaos.sdk.builder.preview": "Select an owned project and resolve its Preview destination, including the exact revision associated with an Alpha review.",
    "adaos.sdk.developer.prompt_context": "Read project development preferences, select a conversation model or restore the desktop default.",
    "adaos.sdk.ai": "Use an explicit personal AI resource through Core; connection management requires verified owner consent. Credentials and provider transport never belong to an Application.",
    "adaos.sdk.developer.compositions": "Author distributable DEV Projects and attach package-neutral CBS capability requirements through manifest CAS; declarations never grant access or activate a provider.",
    "adaos.sdk.builder.observability": "Read source-attributed attempt observations and durable project USD commitments. Unknown provider charges retain their reservation; estimates are not invoices.",
    "adaos.sdk.builder.prototype": "Author governed Prototypes and read paginated history independently of DEV activation. history is a pure read with explicit missing snapshots; retain_revision explicitly preserves an existing exact revision, never accepts it or reconstructs missing content.",
    "adaos.sdk.builder.workflow": "Read canonical Builder workflow and compact lifecycle authority. get_lifecycle_state omits display-only process inspection and never executes Automation or changes a conversation.",
    "adaos.sdk.builder.semantic_ui": "Inspect semantic refs and obtain Core-issued bounded edit admissions; retained pins, exact write masks, replay and undo never grant production bindings.",
    "adaos.sdk.access": "Read verified caller and invocation identity and require caller capabilities in the current skill scope.",
    "adaos.sdk.applications": "Inspect Applications and execute reviewed install, update, removal, and track operations.",
    "adaos.sdk.development_tickets": "Read and operate the canonical local Dev Ticket service. Handlers must authorize the caller and bind reads and writes to the selected Application's actual composition; this facade does not grant capabilities or create another ticket store.",
    "adaos.sdk.automation": "Read the secret-free remote automation fleet inventory through the Core-owned Builder identity and the selected AdaOS Root route. Applications never receive bearer tokens, certificate material, SSH keys, MCP tickets, or arbitrary transport URLs. Requires external_provider.use.",
    "adaos.sdk.builder.applications": "Create, preview, publish, and promote Applications through the governed Builder lifecycle.",
    "adaos.sdk.chat": "Present durable conversations and human decisions through capability-negotiated chat surfaces.",
    "adaos.sdk.control_plane": "Read canonical node, subnet, reliability, quota, and inventory projections.",
    "adaos.sdk.conversation": "Read and update governed conversational threads and Builder topics.",
    "adaos.sdk.context": "Resolve, compile, inspect, and bind governed agent context.",
    "adaos.sdk.data.blob": "Store immutable skill-owned bytes admitted by the authenticated binary tool ingress. Production attachments use a one-use upload context, storage.blob, and separate permissioned upload/read tools; bytes never enter JSON tool arguments.",
    "adaos.sdk.data.skill_env": "Resolve owner-scoped persistent skill data paths and environment state.",
    "adaos.sdk.data.configuration": "Read/write declared typed settings with revision checks. Production binds the selected owned Application skill; DEV uses isolated synthetic defaults/overrides. No secret resolution; Beta configuration must be prepared by lifecycle first.",
    "adaos.sdk.data.lifecycle": "Initialize or verify a skill.yaml-declared SQLite database through the same Core migration ledger as Beta. Requires storage.relational. Never upgrade existing installed data outside the fenced lifecycle; DEV synthetic stores are isolated.",
    "adaos.sdk.data.preview_binding": "Inspect the Core-verified Development Preview data profile currently bound to a tool invocation. The public projection contains policy and logical-source identity but never the physical owner-scoped data path.",
    "adaos.sdk.data.projects": "Export or import one application-owned project as a verified .adaosproj attachment. The skill declares its project types and supplies the domain snapshot and transactional restore adapter.",
    "adaos.sdk.data.context": "Capture the loaded skill, source revision and verified data profile for a synchronous background callback with capture_runtime_binding().run(...). Durable jobs use execution.jobs and saved checkpoints.",
    "adaos.sdk.data.secrets": "Resolve configuration.credentials slots through the node vault with secrets.read/write and verified local-owner admission. Declare each slot's purpose, never values. Beta inherits/adopts bindings; DEV is isolated. Undeclared legacy skills use their existing private file adapter and are not migration-qualified.",
    "adaos.sdk.deployment": "Plan and inspect project deployment through the public SDK boundary.",
    "adaos.sdk.distributed": "Describe and operate governed distributed datasets and services.",
    "adaos.sdk.execution": "Submit, reconcile and observe owner-scoped durable attempts with execution.jobs. Observe node CPU and GPU capacity through local_capacity() and observations(), and keep business progress and checkpoints in owned application storage.",
    "adaos.sdk.io.video": "Assemble a short silent MP4 locally from timed title, image or video scenes and optional captions. The owning skill reads authorized asset bytes, records progress, and publishes the exact result in its attachment store.",
    "adaos.sdk.llm.content": "Generate and poll durable typed form drafts through Root subscriptions; review before explicit application.",
    "adaos.sdk.llm.images": "Generate and poll owner-scoped still-image drafts through durable Root jobs with an explicit image model. List retained draft metadata by explicit local context without provider calls. Requires verified caller workspace.read/write; never apply to assets automatically. Model availability, admission and actual modality usage come from Root, not a text-model fallback.",
    "adaos.sdk.llm.media": "Provide explicit bounded image inputs to vision-capable content requests; does not generate images.",
    "adaos.sdk.providers.drive": "Connect a delegated read-only Google Drive account through Core OAuth. List bounded folder/image pages, read metadata and bounded file/thumbnail bytes for owned import. Requires providers.google.drive and a matching Application external_provider declaration; credentials and signed thumbnail URLs never reach Application code.",
    "adaos.sdk.providers.file_mounts": "List, inspect or preview files on the explicitly granted mount of the current logical partition invocation. Use the workspace.files.read capability and workspace.read permission. Core resolves the owning provider and holds the physical path on that node.",
    "adaos.sdk.public_sites": "Inspect, prepare, and explicitly publish the current skill's immutable public Site revision through the trusted Root control plane. Provider credentials, paths, and mutable delivery configuration never enter Application code.",
    "adaos.sdk.notifications": "Declare reminder/completion categories; publish owned source events, capture background publishers and manage private user attention/preferences. No sender, credentials or implicit approval. Напоминания, сводки, тихие часы и управление уведомлениями.",
    "adaos.sdk.testing": "Exercise notification policy/lifecycle through the real public SDK in an in-memory story with virtual time and fake endpoints; no provider calls, credentials or production recipient state.",
    "adaos.sdk.developer.documents": "Read and save DEV text documents with optimistic concurrency; never edit sealed Trials.",
    "adaos.sdk.research": "Use governed research inquiry, synthesis, and evidence workflows.",
    "adaos.sdk.resources": "Query and mutate current-skill Resource Workbench records through declared operations.",
    "adaos.sdk.site_studio": "Compile and retain governed static-site revisions, semantic change sets, exact previews, bounded authoring context, and material provenance. The facade does not publish a site or bypass owner acceptance.",
    "adaos.sdk.subnet_nodes": "Read bounded stable node descriptors and owner changes within the explicitly scoped local subnet. Liveness, capacity, endpoint and runtime observations remain separate owners.",
    "adaos.sdk.status": "Publish bounded skill and scenario status projections.",
    "adaos.sdk.subscriptions": "Read bounded subscription usage and quota projections.",
    "adaos.sdk.system": "Read bounded system operations projections and rename the local subnet or current node through stable public identities.",
    "adaos.sdk.web": "Read and update declarative desktop, application, and webspace state.",
    "adaos.sdk.workflow": "Create and invoke declarative workflow interactions.",
}
_GENERIC_QUERY_TERMS = {
    "add",
    "adaos",
    "and",
    "api",
    "component",
    "current",
    "data",
    "for",
    "from",
    "need",
    "please",
    "project",
    "sdk",
    "show",
    "skill",
    "the",
    "this",
    "with",
    "public",
    "данные",
    "добавить",
    "компонент",
    "навык",
    "нужно",
    "покажи",
    "проект",
    "публичный",
    "публичного",
    "публичные",
}
_QUERY_TERM_EXPANSIONS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("уведом", ("notification", "attention", "preferences")),
    ("напом", ("reminder", "notification", "scheduled")),
    ("оповещ", ("notification", "delivery")),
    ("свод", ("digest", "notification")),
    ("тихи", ("quiet", "notification", "preferences")),
    ("шум", ("mute", "notification", "preferences")),
    ("готов", ("completion", "notification")),
    ("знать", ("completion", "notification")),
    ("remind", ("reminder", "notification", "scheduled")),
    ("ready", ("notifications", "completion", "background")),
    ("completed", ("completion", "notification")),
    ("решен", ("human", "decision", "interaction", "approval")),
    ("подтвержд", ("confirmation", "decision", "interaction", "approval")),
    ("соглас", ("consent", "decision", "interaction", "approval")),
    ("одобр", ("approval", "decision", "interaction")),
    ("отлож", ("defer", "decision", "interaction")),
    ("отказ", ("refuse", "decision", "interaction")),
    ("токен", ("token", "quota", "usage")),
    ("расход", ("usage", "quota", "metering")),
    ("использован", ("usage", "used", "quota")),
    ("остат", ("remaining", "quota", "limit")),
    ("квот", ("quota", "limit", "remaining")),
    ("подпис", ("subscription", "quota")),
    ("лимит", ("limit", "quota", "remaining")),
    ("usage", ("usage", "quota", "metering")),
    ("subscription", ("subscription", "quota")),
    ("token", ("token", "quota", "usage")),
)


def _iso_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _git_sha() -> str:
    try:
        return subprocess.check_output(["git", "rev-parse", "--short", "HEAD"], text=True).strip()
    except Exception:  # pragma: no cover - git not available
        return "unknown"


def _preload_modules() -> None:
    env_override = os.getenv("ADAOS_SDK_EXPORT_MODULES")
    if env_override:
        modules = [m.strip() for m in env_override.split(",") if m.strip()]
    else:
        modules = list(_DISCOVERY_PACKAGES)
    for mod_name in modules:
        try:
            module = importlib.import_module(mod_name)
        except Exception:  # pragma: no cover - import errors should not break export
            continue
        path = getattr(module, "__path__", None)
        if not path:
            continue
        for finder in pkgutil.walk_packages(path, prefix=f"{module.__name__}."):
            try:
                importlib.import_module(finder.name)
            except Exception:  # pragma: no cover - skip faulty modules silently
                continue


def _filter_tools() -> List[Tuple[str, str, Any]]:
    items: List[Tuple[str, str, Any]] = []
    for module_name, mapping in tools_registry.items():
        if not module_name.startswith(_DISCOVERY_PACKAGES):
            continue
        for public_name, fn in mapping.items():
            if not public_name.startswith(_ALLOWED_TOOL_PREFIXES):
                continue
            items.append((public_name, module_name, fn))
    return items


def _doc_summary(doc: str | None) -> str:
    if not doc:
        return ""
    return doc.strip().splitlines()[0][:200]


def _fallback_summary(name: str) -> str:
    words = " ".join(part for part in str(name or "").strip().split("_") if part)
    return f"{words[:1].upper()}{words[1:]}." if words else ""


def _signature_args(fn: Any, *, compact: bool) -> list[Any]:
    try:
        parameters = inspect.signature(fn).parameters.values()
    except (TypeError, ValueError):
        return []
    if compact:
        return [
            f"{parameter.name}{'' if parameter.default is inspect._empty else '?'}"
            for parameter in parameters
        ]
    args: list[dict[str, Any]] = []
    for parameter in parameters:
        entry: Dict[str, Any] = {
            "name": parameter.name,
            "annotation": str(parameter.annotation),
        }
        if parameter.default is not inspect._empty:
            entry["default"] = parameter.default
        args.append(entry)
    return args


def _schema_digest(value: Any) -> str | None:
    if not isinstance(value, dict) or not value:
        return None
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return f"sha256:{hashlib.sha256(encoded).hexdigest()}"


def _annotation_schema(annotation: Any) -> dict[str, Any]:
    """Translate supported Python annotations into a bounded JSON Schema fragment."""

    origin = get_origin(annotation)
    args = get_args(annotation)
    if origin is Annotated and args:
        schema = _annotation_schema(args[0])
        for metadata in args[1:]:
            if isinstance(metadata, collections_abc.Mapping):
                schema.update(dict(metadata))
        return schema

    if annotation is inspect.Signature.empty or annotation is Any:
        return {}
    if annotation is None or annotation is type(None):
        return {"type": "null"}
    if annotation is str:
        return {"type": "string"}
    if annotation is bool:
        return {"type": "boolean"}
    if annotation is int:
        return {"type": "integer"}
    if annotation is float:
        return {"type": "number"}
    if annotation is Path:
        return {"type": "string", "format": "path"}
    if annotation is dict or annotation is collections_abc.Mapping:
        return {"type": "object"}
    if annotation in (list, tuple, set, frozenset, collections_abc.Sequence):
        return {"type": "array"}

    if is_typeddict(annotation):
        try:
            hints = get_type_hints(annotation, include_extras=True)
        except Exception:
            hints = dict(getattr(annotation, "__annotations__", {}))
        required_keys = set(getattr(annotation, "__required_keys__", ()))
        required_keys.update(
            name
            for name, value in hints.items()
            if str(get_origin(value)) == "typing.Required"
        )
        # With postponed annotations a TypedDict's runtime __required_keys__
        # can classify NotRequired fields as mandatory. The resolved hints
        # are authoritative for both explicit PEP 655 qualifiers.
        required_keys.difference_update(
            name
            for name, value in hints.items()
            if str(get_origin(value)) == "typing.NotRequired"
        )
        properties = {
            str(name): _annotation_schema(value)
            for name, value in hints.items()
        }
        return {
            "type": "object",
            "properties": properties,
            "required": [name for name in properties if name in required_keys],
            "additionalProperties": False,
        }

    if inspect.isclass(annotation) and dataclasses.is_dataclass(annotation):
        try:
            hints = get_type_hints(annotation, include_extras=True)
        except Exception:
            hints = {}
        properties: dict[str, Any] = {}
        required: list[str] = []
        for item in dataclasses.fields(annotation):
            properties[item.name] = _annotation_schema(hints.get(item.name, item.type))
            if item.default is dataclasses.MISSING and item.default_factory is dataclasses.MISSING:
                required.append(item.name)
        return {
            "type": "object",
            "properties": properties,
            "required": required,
            "additionalProperties": False,
        }

    if str(origin) in {"typing.Required", "typing.NotRequired"}:
        return _annotation_schema(args[0]) if args else {}
    if origin in {Union, types.UnionType}:
        variants = [_annotation_schema(item) for item in args]
        unique: list[dict[str, Any]] = []
        for variant in variants:
            if variant not in unique:
                unique.append(variant)
        return unique[0] if len(unique) == 1 else {"anyOf": unique}
    if origin is Literal:
        values = list(args)
        schema: dict[str, Any] = {"enum": values}
        value_types = {type(value) for value in values}
        if len(value_types) == 1:
            primitive = _annotation_schema(next(iter(value_types)))
            if primitive.get("type"):
                schema["type"] = primitive["type"]
        return schema
    if origin in {dict, collections_abc.Mapping}:
        value_schema = _annotation_schema(args[1]) if len(args) > 1 else {}
        return {
            "type": "object",
            "additionalProperties": value_schema or True,
        }
    if origin in {
        list,
        set,
        frozenset,
        collections_abc.Sequence,
        collections_abc.Iterable,
    }:
        item_schema = _annotation_schema(args[0]) if args else {}
        return {"type": "array", **({"items": item_schema} if item_schema else {})}
    if origin is tuple:
        if len(args) == 2 and args[1] is Ellipsis:
            item_schema = _annotation_schema(args[0])
            return {"type": "array", **({"items": item_schema} if item_schema else {})}
        prefix = [_annotation_schema(item) for item in args]
        return {
            "type": "array",
            "prefixItems": prefix,
            "minItems": len(prefix),
            "maxItems": len(prefix),
        }
    return {"x-python-type": str(annotation)}


def _schema_allows_null(schema: Any) -> bool:
    if not isinstance(schema, dict):
        return False
    schema_type = schema.get("type")
    if schema_type == "null" or isinstance(schema_type, list) and "null" in schema_type:
        return True
    return any(
        _schema_allows_null(variant)
        for keyword in ("anyOf", "oneOf")
        for variant in schema.get(keyword, ())
    )


def _signature_schemas(fn: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    """Generate stable input/output schemas from the callable's resolved annotations."""

    try:
        signature = inspect.signature(fn)
    except (TypeError, ValueError):
        return {}, {}
    try:
        hints = get_type_hints(fn, include_extras=True)
    except Exception:
        hints = {}
    properties: dict[str, Any] = {}
    required: list[str] = []
    additional_properties = False
    for name, parameter in signature.parameters.items():
        annotation = hints.get(name, parameter.annotation)
        if parameter.kind is inspect.Parameter.VAR_KEYWORD:
            additional_properties = True
            continue
        if parameter.kind is inspect.Parameter.VAR_POSITIONAL:
            item_schema = _annotation_schema(annotation)
            properties[name] = {
                "type": "array",
                **({"items": item_schema} if item_schema else {}),
            }
            continue
        schema = _annotation_schema(annotation)
        properties[name] = schema
        if parameter.default is inspect.Parameter.empty:
            required.append(name)
        elif parameter.default is None:
            if not schema:
                properties[name] = {"type": "null"}
            elif _schema_allows_null(schema):
                properties[name] = schema
            else:
                properties[name] = {"anyOf": [schema, {"type": "null"}]}
        elif isinstance(parameter.default, (str, int, float, bool)):
            properties[name] = {**schema, "default": parameter.default}
    input_schema = {
        "type": "object",
        "properties": properties,
        "required": required,
        "additionalProperties": additional_properties,
    }
    return_annotation = hints.get("return", signature.return_annotation)
    output_schema = _annotation_schema(return_annotation)
    return input_schema, output_schema


def _sdk_contract(public_name: str, fn: Any, meta: dict[str, Any]) -> dict[str, Any]:
    try:
        parameter_names = list(inspect.signature(fn).parameters)
    except (TypeError, ValueError):
        parameter_names = []
    input_schema = meta.get("input_schema") if isinstance(meta.get("input_schema"), dict) else {}
    properties = input_schema.get("properties") if isinstance(input_schema.get("properties"), dict) else {}
    names = list(dict.fromkeys([*parameter_names, *[str(name) for name in properties]]))
    bound_args = [name for name in ("limit", "top_k", "page_size") if name in names]
    cursor_args = [name for name in ("cursor", "page_token", "pagination_token", "offset") if name in names]
    operation = str(public_name or "").rsplit(".", 1)[-1].lower()
    supplied_boundedness = meta.get("boundedness") if isinstance(meta.get("boundedness"), dict) else {}
    boundedness = dict(supplied_boundedness)
    if not boundedness:
        boundedness = {
            "kind": (
                "bounded_page"
                if bound_args
                else "unbounded"
                if operation.startswith(("list", "search", "query"))
                else "single_result"
            ),
            "arguments": bound_args,
        }
    pagination = dict(meta.get("pagination") or {}) if isinstance(meta.get("pagination"), dict) else {}
    if not pagination:
        pagination = {"supported": bool(cursor_args), "arguments": cursor_args}
    deprecated = bool(meta.get("deprecated")) or str(meta.get("stability") or "").lower() == "deprecated"
    contract = {
        "capabilities": sorted({str(value).strip() for value in meta.get("capabilities") or [] if str(value).strip()}),
        "permissions": sorted({str(value).strip() for value in meta.get("permissions") or [] if str(value).strip()}),
        "effects": sorted({str(value).strip() for value in meta.get("effects") or ([meta.get("side_effects")] if meta.get("side_effects") else []) if str(value).strip()}),
        "errors": sorted({str(value).strip() for value in meta.get("errors") or [] if str(value).strip()}),
        "boundedness": boundedness,
        "pagination": pagination,
        "stability": str(meta.get("stability") or "experimental"),
        "since": meta.get("since"),
        "deprecated": deprecated,
        "removedIn": meta.get("removed_in"),
        "replacement": meta.get("replacement"),
        "migration_recipe": meta.get("migration_recipe"),
        "runtime_support": dict(meta.get("runtime_support") or {}) if isinstance(meta.get("runtime_support"), dict) else {},
        "action_closure": dict(meta.get("action_closure") or {}) if isinstance(meta.get("action_closure"), dict) else {},
        "authoring_visibility": "migration_only" if deprecated else "default",
        "schema_refs": {
            "input": _schema_digest(input_schema),
            "output": _schema_digest(meta.get("output_schema")),
            "origin": str(meta.get("schema_origin") or "declared"),
        },
    }
    contract["digest"] = "sha256:" + hashlib.sha256(
        json.dumps(contract, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return contract


def _public_facade_symbols(level: str) -> list[dict[str, Any]]:
    symbols: list[dict[str, Any]] = []
    for module_name in _PUBLIC_FACADE_MODULES:
        try:
            module = importlib.import_module(module_name)
        except Exception:  # pragma: no cover - optional SDK modules may be unavailable
            continue
        names = getattr(module, "__sdk_exports__", getattr(module, "__all__", ()))
        for name in names or ():
            value = getattr(module, str(name), None)
            if not inspect.isfunction(value):
                continue
            public_name = f"{module_name}.{name}"
            summary = _doc_summary(value.__doc__) or _fallback_summary(str(name))
            declared_contract = getattr(value, "__adaos_public_contract__", {})
            declared_contract = dict(declared_contract) if isinstance(declared_contract, dict) else {}
            generated_input, generated_output = _signature_schemas(value)
            source_contract = getattr(value, "__adaos_public_contract__", {})
            source_contract = dict(source_contract) if isinstance(source_contract, dict) else {}
            if not isinstance(declared_contract.get("input_schema"), dict):
                declared_contract["input_schema"] = generated_input
            if not isinstance(declared_contract.get("output_schema"), dict):
                declared_contract["output_schema"] = generated_output
            declared_contract["schema_origin"] = (
                "declared" if source_contract.get("input_schema") else "signature_annotations"
            )
            item: dict[str, Any] = {
                "kind": "sdk_function",
                "name": public_name,
                "module": module_name,
                "qualname": f"{value.__module__}.{value.__name__}",
                "summary": summary,
                "meta": {
                    **declared_contract,
                    "stability": declared_contract.get("stability") or "experimental",
                    "side_effects": "public_sdk_contract",
                },
            }
            item["contract"] = _sdk_contract(public_name, value, item["meta"])
            item["input_schema"] = declared_contract["input_schema"]
            item["output_schema"] = declared_contract["output_schema"]
            if level in {"std", "rich"}:
                item["description"] = inspect.getdoc(value) or summary
                try:
                    signature = inspect.signature(value)
                    item["signature_detail"] = {
                        "args": _signature_args(value, compact=False),
                        "returns": {"annotation": str(signature.return_annotation)},
                    }
                except (TypeError, ValueError):
                    pass
            symbols.append(item)
    return symbols


def _query_terms(query: str | None) -> list[str]:
    raw = [
        token.lower()
        for token in re.findall(r"[A-Za-zА-Яа-яЁё0-9_]+", str(query or ""))
        if len(token) >= 3
    ]
    terms: list[str] = []
    for token in raw:
        candidates = [token]
        for prefix, expansions in _QUERY_TERM_EXPANSIONS:
            if token.startswith(prefix):
                candidates.extend(expansions)
        for candidate in candidates:
            if candidate not in _GENERIC_QUERY_TERMS and candidate not in terms:
                terms.append(candidate)
    return terms[:24]


def _selection_score(item: dict[str, Any], terms: list[str]) -> int:
    name = str(item.get("name") or "").lower()
    summary = str(item.get("summary") or "").lower()
    semantic_terms: list[str] = []
    for source_name in ("meta", "contract"):
        source = item.get(source_name)
        if not isinstance(source, dict):
            continue
        for field in ("capabilities", "permissions", "effects", "errors"):
            values = source.get(field)
            if isinstance(values, str):
                semantic_terms.append(values.lower())
            elif isinstance(values, collections_abc.Sequence) and not isinstance(
                values, (str, bytes)
            ):
                semantic_terms.extend(str(value).lower() for value in values)
    semantic_text = " ".join(semantic_terms)
    name_tokens = set(re.findall(r"[a-z0-9]+", name.replace("_", " ")))
    score = 0
    for term in terms:
        if term == name or term == name.rsplit(".", 1)[-1]:
            score += 40
        elif term in name_tokens:
            score += 8
        elif term in name:
            score += 5
        if term in summary or term in semantic_text:
            score += 2
    return score


def _usage_frequency(item: dict[str, Any]) -> int:
    meta = item.get("meta") if isinstance(item.get("meta"), dict) else {}
    try:
        return max(
            0,
            int(
                meta.get("usage_frequency")
                or item.get("usage_frequency")
                or item.get("invocation_count")
                or 0
            ),
        )
    except (TypeError, ValueError):
        return 0


def _facade_module_cards(symbols: list[dict[str, Any]]) -> list[dict[str, Any]]:
    counts: dict[str, int] = {}
    for item in symbols:
        module = str(item.get("module") or "").strip()
        if module:
            counts[module] = counts.get(module, 0) + 1
    return [
        {
            "k": "sdk_module",
            "n": module,
            "s": _PUBLIC_FACADE_SUMMARIES.get(module, "Public AdaOS SDK facade."),
            "count": counts.get(module, 0),
        }
        for module in _PUBLIC_FACADE_MODULES
        if counts.get(module, 0)
    ]


def export(
    level: str = "std",
    *,
    query: str | None = None,
    limit: int = 24,
    include_deprecated: bool = False,
) -> Dict[str, Any]:
    """Return metadata about all exported tools and events."""

    _preload_modules()

    seen_names: set[str] = set()
    tools: List[Dict[str, Any]] = []
    for public_name, module_name, fn in sorted(_filter_tools(), key=lambda it: it[0]):
        if public_name in seen_names:
            raise RuntimeError(f"duplicate tool name detected: {public_name}")
        seen_names.add(public_name)
        qn = f"{fn.__module__}.{fn.__name__}"
        meta = tools_meta.get(qn, {})
        item: Dict[str, Any] = {
            "kind": "tool",
            "name": public_name,
            "module": module_name,
            "qualname": qn,
            "summary": meta.get("summary") or _doc_summary(fn.__doc__),
            "meta": {
                "stability": meta.get("stability", "experimental"),
                "idempotent": meta.get("idempotent"),
                "side_effects": meta.get("side_effects"),
                "approval_scope": meta.get("approval_scope"),
                "since": meta.get("since"),
                "version": meta.get("version"),
            },
            "examples": meta.get("examples", []),
        }
        item["contract"] = _sdk_contract(public_name, fn, meta)
        if item["contract"]["deprecated"] and not include_deprecated:
            continue
        if level in ("std", "rich"):
            sig = inspect.signature(fn)
            args = []
            for name, param in sig.parameters.items():
                entry: Dict[str, Any] = {"name": name, "annotation": str(param.annotation)}
                if param.default is not inspect._empty:
                    entry["default"] = param.default
                args.append(entry)
            returns: Dict[str, Any] = {"annotation": str(sig.return_annotation)}
            item["signature_detail"] = {"args": args, "returns": returns}
        if meta.get("input_schema"):
            item["input_schema"] = meta["input_schema"]
        if meta.get("output_schema"):
            item["output_schema"] = meta["output_schema"]
        topics = sorted(emits_map.get(qn, set()))
        if topics:
            item["emits"] = topics
        tools.append(item)

    facade_symbols = [
        item
        for item in _public_facade_symbols(level)
        if include_deprecated or not bool((item.get("contract") or {}).get("deprecated"))
    ]
    capability_packs = [human_decision_capability_pack(), notification_capability_pack()]
    terms = _query_terms(query)
    bounded_limit = max(1, min(int(limit or 24), 64))
    if terms:
        candidates = [*tools, *facade_symbols, *capability_packs]
        ranked = sorted(
            (
                (_selection_score(item, terms), _usage_frequency(item), item)
                for item in candidates
            ),
            key=lambda row: (-row[0], -row[1], str(row[2].get("name") or "")),
        )
        # A single weak summary hit (for example, "typed") is not enough to
        # spend task context on an unrelated SDK function. Exact/name hits or
        # at least two corroborating summary terms remain discoverable.
        tools = [item for score, _frequency, item in ranked if score >= 4][:bounded_limit]
    else:
        # Build artifacts contain the complete public facade contract. Runtime
        # discovery still uses bounded search/drill-down and mini module cards;
        # this full branch is the content-addressed source for CI and migration.
        tools.extend([*facade_symbols, *capability_packs])
        tools.sort(key=lambda item: (-_usage_frequency(item), str(item.get("name") or "")))

    events = [
        {
            "kind": "event",
            "topic": topic,
            "payload": {"schema": schema},
        }
        for topic, schema in sorted(event_payloads.items())
    ]

    meta = {
        "generated_at": _iso_now(),
        "git_sha": _git_sha(),
        "py": f"{sys.version_info.major}.{sys.version_info.minor}",
    }
    if terms:
        meta["selection"] = {
            "query_digest": "sha256:"
            + hashlib.sha256(str(query or "").encode("utf-8")).hexdigest(),
            "terms": terms,
            "limit": bounded_limit,
            "matched": len(tools),
        }

    if level == "mini":
        items = []
        for tool in tools:
            contract = dict(tool.get("contract") or {})
            if tool.get("kind") == "sdk_capability_pack":
                # Mini is an index, not the capability-pack delivery surface.
                # Keep enough identity for ranking and exact drill-down without
                # duplicating the lifecycle closure in every Builder prompt.
                contract = {
                    key: contract.get(key)
                    for key in (
                        "capabilities",
                        "stability",
                        "since",
                        "deprecated",
                        "digest",
                    )
                }
            items.append(
                {
                    "k": tool.get("kind") or "tool",
                    "n": tool["name"],
                    "s": (tool.get("summary") or "")[:140],
                    "st": tool["meta"].get("stability"),
                    "contract": {
                        key: value
                        for key, value in contract.items()
                        if value not in (None, "", [], {}, False)
                        or key in {"deprecated", "pagination"}
                    },
                    **(
                        {
                            "m": tool.get("module"),
                            "a": _signature_args(
                                getattr(
                                    importlib.import_module(str(tool.get("module"))),
                                    str(tool.get("name") or "").rsplit(".", 1)[-1],
                                    None,
                                ),
                                compact=True,
                            ),
                        }
                        if tool.get("kind") == "sdk_function"
                        else {}
                    ),
                }
            )
        if not terms:
            items.extend(_facade_module_cards(facade_symbols))
        for event in events:
            items.append({"k": "event", "topic": event["topic"]})
        return {"meta": meta, "items": items}

    return {
        "meta": meta,
        "tools": tools,
        "events": events,
        **({"facades": _facade_module_cards(facade_symbols)} if not terms else {}),
    }


def _export_items(value: dict[str, Any]) -> dict[str, dict[str, Any]]:
    rows = value.get("tools") if isinstance(value.get("tools"), list) else value.get("items")
    return {
        str(item.get("name") or item.get("n") or "").strip(): dict(item)
        for item in rows or []
        if isinstance(item, dict) and str(item.get("name") or item.get("n") or "").strip()
    }


def _schema_types(value: dict[str, Any]) -> set[str]:
    raw = value.get("type")
    if isinstance(raw, str):
        return {raw}
    if isinstance(raw, list):
        return {str(item) for item in raw}
    variants = value.get("anyOf") if isinstance(value.get("anyOf"), list) else []
    return {
        item_type
        for item in variants
        if isinstance(item, dict)
        for item_type in _schema_types(item)
    }


def _nested_schema_breaks(
    previous: dict[str, Any],
    current: dict[str, Any],
    *,
    direction: str,
    path: str = "$",
) -> list[dict[str, Any]]:
    """Return bounded structural compatibility findings for one JSON Schema.

    Inputs must continue to accept every old value. Outputs must not introduce
    values outside the old consumer contract. Top-level newly-required inputs
    retain the historical compatibility-report reason code and are handled by
    the caller.
    """

    findings: list[dict[str, Any]] = []
    old_types = _schema_types(previous)
    new_types = _schema_types(current)
    incompatible_types = (
        old_types - new_types if direction == "input" else new_types - old_types
    )
    if old_types and new_types and incompatible_types:
        findings.append(
            {
                "kind": f"{direction}_schema_type_narrowed",
                "path": path,
                "types": sorted(incompatible_types),
            }
        )

    old_enum = set(previous.get("enum") or [])
    new_enum = set(current.get("enum") or [])
    incompatible_enum = old_enum - new_enum if direction == "input" else new_enum - old_enum
    if old_enum and new_enum and incompatible_enum:
        findings.append(
            {
                "kind": f"{direction}_schema_enum_incompatible",
                "path": path,
                "values": sorted(incompatible_enum, key=lambda item: str(item)),
            }
        )

    old_properties = (
        previous.get("properties") if isinstance(previous.get("properties"), dict) else {}
    )
    new_properties = (
        current.get("properties") if isinstance(current.get("properties"), dict) else {}
    )
    for name in sorted(set(old_properties) - set(new_properties)):
        findings.append(
            {"kind": f"{direction}_schema_property_removed", "path": f"{path}.{name}"}
        )
    if direction == "input" and path != "$":
        required_added = sorted(
            {str(item) for item in current.get("required") or []}
            - {str(item) for item in previous.get("required") or []}
        )
        if required_added:
            findings.append(
                {
                    "kind": "input_schema_required_added",
                    "path": path,
                    "fields": required_added,
                }
            )
    if (
        direction == "input"
        and previous.get("additionalProperties") is not False
        and current.get("additionalProperties") is False
    ):
        findings.append({"kind": "input_schema_closed", "path": path})
    for name in sorted(set(old_properties) & set(new_properties)):
        old_child = old_properties[name] if isinstance(old_properties[name], dict) else {}
        new_child = new_properties[name] if isinstance(new_properties[name], dict) else {}
        findings.extend(
            _nested_schema_breaks(
                dict(old_child),
                dict(new_child),
                direction=direction,
                path=f"{path}.{name}",
            )
        )
    old_items = previous.get("items") if isinstance(previous.get("items"), dict) else None
    new_items = current.get("items") if isinstance(current.get("items"), dict) else None
    if old_items is not None and new_items is not None:
        findings.extend(
            _nested_schema_breaks(
                dict(old_items),
                dict(new_items),
                direction=direction,
                path=f"{path}[]",
            )
        )
    return findings


def compatibility_report(
    previous: dict[str, Any], current: dict[str, Any]
) -> dict[str, Any]:
    """Compare two generated SDK metadata releases using stable contracts.

    Removal, newly required inputs, permission expansion, and loss of bounded
    pagination are breaking. Additions and deprecations are reported
    separately so release CI can gate them without feeding both full exports to
    Builder.
    """

    before = _export_items(previous)
    after = _export_items(current)
    breaking: list[dict[str, Any]] = []
    additive: list[dict[str, Any]] = []
    changes: list[dict[str, Any]] = []
    for name in sorted(set(before) - set(after)):
        breaking.append({"symbol": name, "kind": "removed"})
    for name in sorted(set(after) - set(before)):
        additive.append({"symbol": name, "kind": "added"})
    for name in sorted(set(before) & set(after)):
        old = before[name]
        new = after[name]
        old_contract = dict(old.get("contract") or {})
        new_contract = dict(new.get("contract") or {})
        old_schema = old.get("input_schema") if isinstance(old.get("input_schema"), dict) else {}
        new_schema = new.get("input_schema") if isinstance(new.get("input_schema"), dict) else {}
        old_required = {str(item) for item in old_schema.get("required") or []}
        new_required = {str(item) for item in new_schema.get("required") or []}
        required_added = sorted(new_required - old_required)
        if required_added:
            breaking.append(
                {"symbol": name, "kind": "required_inputs_added", "fields": required_added}
            )
        for finding in _nested_schema_breaks(
            dict(old_schema), dict(new_schema), direction="input"
        ):
            breaking.append({"symbol": name, **finding})
        old_output = old.get("output_schema") if isinstance(old.get("output_schema"), dict) else {}
        new_output = new.get("output_schema") if isinstance(new.get("output_schema"), dict) else {}
        for finding in _nested_schema_breaks(
            dict(old_output), dict(new_output), direction="output"
        ):
            breaking.append({"symbol": name, **finding})
        old_permissions = {str(item) for item in old_contract.get("permissions") or []}
        new_permissions = {str(item) for item in new_contract.get("permissions") or []}
        permissions_added = sorted(new_permissions - old_permissions)
        if old_contract and permissions_added:
            breaking.append(
                {"symbol": name, "kind": "permissions_expanded", "permissions": permissions_added}
            )
        new_bounded = dict(new_contract.get("boundedness") or {})
        old_page = dict(old_contract.get("pagination") or {})
        new_page = dict(new_contract.get("pagination") or {})
        if old_contract and (
            new_bounded.get("kind") == "unbounded"
            or (bool(old_page.get("supported")) and not bool(new_page.get("supported")))
        ):
            breaking.append({"symbol": name, "kind": "boundedness_regressed"})
        if not bool(old_contract.get("deprecated")) and bool(new_contract.get("deprecated")):
            changes.append(
                {
                    "symbol": name,
                    "kind": "deprecated",
                    "replacement": new_contract.get("replacement"),
                    "removedIn": new_contract.get("removedIn"),
                }
            )
        old_digest = str(old_contract.get("digest") or "")
        new_digest = str(new_contract.get("digest") or "")
        if old_digest and new_digest and old_digest != new_digest:
            changes.append({"symbol": name, "kind": "contract_changed"})
    report = {
        "schema": "adaos.sdk.compatibility_report.v1",
        "compatible": not breaking,
        "previous_digest": _schema_digest(previous),
        "current_digest": _schema_digest(current),
        "breaking": breaking,
        "additive": additive,
        "changes": changes,
    }
    report["digest"] = "sha256:" + hashlib.sha256(
        json.dumps(report, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return report


__all__ = ["compatibility_report", "export"]
