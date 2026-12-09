# Agent Behavior Interface (ABI)

This folder contains JSON Schemas used by AdaOS for validation and by editors or Builder workflows for structure hints.

- `dcd.v1.schema.json` - device capability descriptor
- `latent.v1.schema.json` - latent state payload
- `lrpc.v1.schema.json` - lightweight RPC messages
- `realtime.ingress.v1.schema.json` - identity-bound local discovery of the
  WS and YWS carrier, separate from the Core HTTP address. An enabled
  sidecar is either `ready` (verified listener and transport epoch) or
  `waiting` (no new listener or epoch authorized). A consumer retains a
  same-node, same-epoch verified carrier through an observation gap, or
  waits. Only `sidecar_disabled` permits direct Core ingress.
  On supervised nodes a connected local NATS client is not proof of
  current writer admission: the sidecar must have a fresh, verified
  Supervisor binding independently of Root lifecycle reporting.
- `nb.v1.schema.json` - notebook payload
- `scenario.schema.json` - scenario manifest (`scenario.yaml`)
- `skill.schema.json` - skill manifest (`skill.yaml`), including browser
  `data_routes` for explicit Yjs/stream/details route planning
- `builder.task.v1.schema.json` - Builder task handoff packet for human,
  AI-assisted, and human-in-the-loop capability creation workflows
- `builder.draft.v1.schema.json` - Builder draft workspace metadata before
  validation, preview, approval, and runtime apply
- `builder.issue.v1.schema.json` - one independently testable Builder
  requirement, defect, or acceptance concern
- `builder.change.v1.schema.json` - canonical bounded delivery scope spanning
  Issues, Runs, revisions, Trial, and Release evidence
- `builder.run.v1.schema.json` - one LLM, Codex, deterministic transformer,
  evaluator, or recovery attempt linked to a Change
- `builder.context_packet.v1.schema.json` - bounded, stable-digested execution
  context assembled from refs instead of an unbounded transcript
- `builder.action_risk.v1.schema.json` - deterministic side-effect,
  confirmation, approval, isolation, rollback, and limited-channel policy for
  one Builder command risk class
- `builder.interaction_frame.v1.schema.json` - chat-first message, context,
  risk-aware actions, and rich-view projection
- `builder.process_projection.v1.schema.json` - dependent Change -> Prototype
  -> Automation -> Trial -> Publication lineage and exact Preview choices
- `builder.project.v1.schema.json` - project portfolio, release/component refs,
  scoped Change focus, conflict/dependency indexes, and coordination generations
- `project.placement.v1.schema.json` - exact stable/Trial result binding to a
  zone, subnet, Webspace, host capability, runtime binding, and data policy
- `trial.activation.v1.schema.json` - durable isolated Trial Workspace identity,
  exact candidate bindings, data mode, health, detach, and reconciliation state
- `builder.binding_profile.v1.schema.json` - explicit mock, fixture, sandbox,
  live-readonly, and live Preview data boundary plus implementation mappings
- `builder.prototype_data.v1.schema.json` - bounded static, disposable CRUD,
  recorded-fixture, and deterministic synthetic Prototype data activities
- `builder.prototype_trace.v1.schema.json` - semantic Prototype simulation
  entries and provenance that never count as implementation evidence
- `builder.ui_composition_slice.v1.schema.json` - exact target-local UI
  composition and bounded compact/wide renderer evidence
- `builder.prototype_workflow_slice.v1.schema.json` - constrained
  conversational workflow candidate pinned to a canonical definition digest
- `builder.prototype_handoff.v1.schema.json` - exact fail-closed Prototype to
  Automation evidence and implementation-mapping bundle
- `builder.prototype_acceptance.v1.schema.json` - reviewer-bound acceptance of
  one exact Prototype revision with deterministic, behavioral, and visual evidence
- `builder.semantic_ui_change.v1.schema.json` - reversible semantic operation
  against stable declarative UI refs
- `builder.review_anchor.v1.schema.json` - durable target model for Review
  feedback; current browser-local storage remains a compatibility draft
- `development_signal.v1.schema.json` - immutable scoped feedback,
  compatibility, runtime, review, or NLU evidence before triage
- `dev_ticket.v1.schema.json` - user/Codex-visible development backlog item
  aggregating Development Signals before Builder, Issue, or external handoff
- `artifact.attestation.v1.schema.json` - detached Ed25519 package/release
  provenance statement bound to immutable subject and predicate digests
- `artifact.release-attestation-set.v1.schema.json` - immutable exact
  attestation references bound to one ProjectRelease without changing its
  canonical release digest
- `artifact.trust-store.v1.schema.json` - local publisher trust keys, allowed
  signing purposes, validity windows, rotation, and fail-closed revocation state
- `endpoint-audio-events.v1.schema.json` - MVP endpoint audio event wire
  contract for ReDevice and future endpoint agents
- `nlu.teacher.v1.schema.json`,
  `nlu.teacher_overlay_store.v1.schema.json`, and
  `nlu.teacher_promotion_candidate.v1.schema.json` - NLU Teacher
  request/thread, candidate, clarification, feedback, scoped runtime overlay,
  Builder promotion candidate, idempotency, scope, response policy, and MCP
  capability profile contracts
- `conversation.output.v1.schema.json` - semantic conversation output before
  channel-specific `ResponseEnvelope` materialization
- `conversation.action_policy.v1.schema.json` - canonical workflow-facing risk,
  side-effect, and confirmation policy shared through explicit legacy adapters
- `conversation.interaction.v1.schema.json` includes explicit per-choice action
  semantics. Standard Details, Preview, Open, Test, Snooze, Defer, Refuse,
  Cancel, and Compensate presets are effect contracts rather than UI labels;
  successful execution must carry a matching effect assertion.
- `skill.invocation.v1.schema.json` - governed skill operation invocation built
  from an admitted `IntentProposal`
- `conversational.package_manifest.v1.schema.json` - git-versioned
  `conversational/manifest.yaml` contract for skill/scenario conversational
  sources and compiled output refs
- `conversational.input.v1.schema.json`,
  `conversational.entities.v1.schema.json`,
  `conversational.examples.v1.schema.json`,
  `conversational.matchers.v1.schema.json`,
  `conversational.locale.v1.schema.json`,
  `conversational.affordances.v1.schema.json`,
  `conversational.repair.v1.schema.json`,
  `conversational.output.v1.schema.json`, and
  `conversational.story.v1.schema.json` - design-time conversational package
  sources for IntentProposal inputs, deterministic matchers, workflow-facing
  affordances, repair behavior, semantic output templates, and executable
  stories; `conversational.runtime_bundle.v1.schema.json` is the immutable
  source-digested runtime/catalog projection with atomic rollout and rollback
  identity
  conversation stories. Optional runtime controls support expected generation,
  executor readiness, retry-of-step, and an interleaved concurrent command;
  runner v2 uses them for stale/concurrency/retry/executor-unavailable and
  expected-negative proof without changing the source schema version.
- `conversational.validation_report.v1.schema.json` - Builder/SDK validation
  report for package schema checks, workflow cross-checks, threat diagnostics,
  coverage, and deterministic story-runner evidence
  The pure runtime bridge for these conversation-facing schemas lives in
  `adaos.services.conversational_runtime`; it validates proposals/outputs and
  converts between proposed workflow acts, canonical workflow invocation,
  workflow execution results, and response-envelope refs.
  The design-time SDK in `adaos.sdk.developer.conversational` scaffolds,
  compiles, validates, runs stories, and exports static JSON/Markdown evidence.
- `workflow.definition.v1.schema.json`, `workflow.transition.v1.schema.json`,
  `workflow.validation_report.v1.schema.json`, `workflow.registry_entry.v1.schema.json`,
  `workflow.binding.v1.schema.json`, `workflow.definition_artifact.v1.schema.json`,
  `workflow.admission.v1.schema.json`, `workflow.authoring_context.v1.schema.json`,
  `workflow.authoring_attempt.v1.schema.json`,
  `workflow.static_report.v1.schema.json`,
  `workflow.ingress_conformance.v1.schema.json`,
  `workflow.trace_identity.v1.schema.json`, and
  `workflow.metrics_report.v1.schema.json`,
  `workflow.metrics_evidence.v1.schema.json`, and
  `workflow.publication_admission.v1.schema.json` - data-driven governed workflow
  authoring, validation, adapter trust, package binding, activation admission,
  pre-channel publication admission, LLM context, provenance, static review,
  cross-channel ingress equivalence, cross-surface trace identity, and measured
  acceptance contracts.
  `workflow.definition.v1` references the full transition schema from the ABI
  folder; registry, admission, authoring provenance, static review evidence,
  trace reports, metrics, review state, and activation pointers stay outside
  the pure definition so they cannot alter the definition digest.
- `navigation.destination.v1.schema.json` and
  `navigation.resolution.v1.schema.json` - canonical client navigation
  destination and resolution contracts for login, registration, Webspace open,
  public Drive view, and direct Drive download intents.
- `address.v1.schema.json` - resolved, shareable browser location envelope for
  authenticated app/Webspace and public-site surfaces. Ingress commands remain
  separate navigation destinations and are never replayed from history alone.
- `site.v1.schema.json`, `site_projection.v1.schema.json`,
  `site_route.v1.schema.json`, and `site_discovery.v1.schema.json` - semantic
  public-site authoring source plus immutable route, runtime, projection, and
  machine-readable discovery artifacts.
- `site_component_catalog.v1.schema.json`,
  `site_component_package.v1.schema.json`, and
  `site_component_release_set.v1.schema.json` - public `site.*` contracts,
  semantic/loading-family packages, renderer compatibility, and jointly
  qualified release-set locks.
- `public_site_deployment.v1.schema.json` - immutable binding of one accepted
  projection, component release set, renderer ABI, theme, assets, acceptance
  receipt, and rollback predecessor.
- `site_studio_authoring_context.v1.schema.json` - authoritative actor,
  outcome, job, interface-region, selection, material, and review context for
  site proposals and compilation.
- `site_change_set.v1.schema.json` - previewable semantic operation set with
  immutable base, validation, commit receipt, and undo relationship.
- `site_studio_project.v1.schema.json` and
  `site_studio_revision.v1.schema.json` - retained mutable project pointer and
  immutable source/artifact revisions.
- `site_studio_service_entitlement.v1.schema.json` - Root-owned Site Studio
  commercial and operational admission, feature, scope, effective-date, and
  quota contract. It is intentionally separate from Application permissions
  and update-channel subscriptions.
- `public_grant.v1.schema.json` - generic root-visible public access grant
  descriptor used by public faces such as readonly AdaOS Drive sharing.
- `webui.v1.schema.json` - skill WebUI contributions (`webui.json`), including
  staged readiness hints, stream receiver budget/guard metadata, runtime
  data sources, skill-owned UI view interfaces, modal address contracts, and
  browser media surface contracts such as `visual.frameViewer`
- `webui.v1.types.d.ts` - TypeScript declaration helpers for authoring and
  reviewing WebUI view, modal route, modal domain, ownership, and diagnostics
  contracts against `webui.v1`
- `webui.semantic.v0.schema.json` - draft semantic browser UI ABI for future semantic views, typed bindings, view state, and typed actions layered above `webui.v1`
- `webui.semantic.v1.schema.json` - Builder semantic Prototype source with explicit item granularity, requirement bindings, localized content, and deterministic compilation to `webui.v1`

## Current Manifest Runtime Extensions

The ABI includes the typed runtime metadata used by activation-aware workspace orchestration.

### Skill runtime activation

`skill.runtime.activation` describes when a skill should perform expensive work:

- `mode: eager | lazy | on_demand`
- `startup_allowed`
- `background_refresh`
- `when.scenarios_active`
- `when.client_presence`
- `when.webspace_scope`
- `when.webspaces`

### Scenario to skill bindings

`scenario.runtime.skills` lets the scenario own dependency truth:

- `required`
- `optional`

Compatibility note:

- `scenario.depends` remains valid and is treated by runtime code as a legacy alias for required scenario skills.

### Browser data routes

`skill.data_routes` is a reviewable design contract for browser-facing data. It
does not move data by itself; it documents the route chosen by the skill author:

- `route: yjs` for compact reconnect-stable bootstrap/control state
- `route: stream` for live variables, active rows, telemetry, logs, and event
  tails
- `route: tool/details`, `skill-local`, or `disk/360log` for explicit
  drill-down or diagnostic evidence

`status` and `statusPlane` are intentionally not valid data routes. Status
cards are compact summaries that reference one of the routes above; they must
not carry live rows, inventory tables, logs, or diagnostic payloads.

`webui.webio.receivers[*]` can declare stream budgets, freshness fields,
snapshot policy, and guard visibility so stream pressure is attributable during
review and later runtime diagnostics.

`visual.frameViewer` is the first typed browser media surface in `webui.v1`.
It renders stream-provided media through browser-routed descriptors such as
`hub_browser_media`, keeps large media payloads out of Yjs, and declares
fullscreen, keyboard, swipe, and action-button behavior as UI-as-data.

`media.videoBrowser` is a browser playback/catalog surface for bounded media
rows. Skill-backed `dataSource.kind: skill` catalogs should set
`inputs.autoSelectFirst: false` unless the skill intentionally wants opening the
surface to begin preparing the first item for playback. `showDiagnostics` should
be reserved for diagnostic views because it renders live media preview elements.

Skills that expose files through that surface use the media SDK storage contract:

- `adaos.sdk.io.media.publish_media_file(...)` creates a managed Media Server
  copy and is appropriate for generated artifacts and uploads.
- `adaos.sdk.io.media.register_media_file(...)` keeps bytes at the original
  path, stores only a root-bound reference, and returns local and browser-routed
  ranged content paths. Library/indexing skills should prefer this operation.

### Skill UI interfaces and modal addressing

`webui.interface.views` declares stable skill-domain UI views. Concrete
widgets and modals implement those views without making callers depend on
renderer-private ids.

Modal descriptors can declare:

- `implements`: the public view ids implemented by the modal.
- `schema.interface.routes`: concrete modal routes, optional typed params, and
  the private state patch produced by a validated address.
- `schema.interface.domain`: declarative modal domain states such as list,
  entity edit, or draft states. Each state maps to a modal route and may name
  the entity id param used by that route.
- `schema.interface.ownership`: the ownership split for skill domain truth,
  modal route state, browser-local view state, and durable persistence
  acknowledgments.

`navigate` opens a domain view on a supported surface. `navigateModal` changes
the route of an already opened modal. Runtime validation failures are reported
through UI diagnostics so mismatches between skill descriptors and client
behavior can be repaired from logs.
