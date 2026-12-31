# Builder

Status: experimental public documentation.

**I have an idea. Let's build it.**

Builder is the AdaOS development workflow that turns an idea into a governed
application candidate. It is not a bypass around AdaOS runtime safety. Builder
uses AdaOS contracts so changes can be inspected, validated, activated,
observed, and rolled back.

## Current Shape

### Conversation model on your desktop

In the Management beta, open **Development** to choose a default for Builder
conversations. Each model shows its funding source. A project with its own
model keeps that choice. Personal ChatGPT models come from the account
connected in **System → AI usage → Details**.

Use **Continue with ChatGPT** to open sign-in. If the browser window closes,
the same button reopens the current attempt. **Cancel sign-in** lets you
start a fresh attempt. Once you finish signing in, **Verify access** runs a
small model request using your plan. Accepting the provider's output limits
is saved with the personal model and account you selected.

For applications using this SDK, `ai.connection.changed` signals a change
to the connection or verification. Read the current owner's status again
with `adaos.sdk.ai.status()`. A status read consumes no model resources.

### Application editions

A publisher can read `adaos.sdk.applications.get_edition_facts(application_id, webspace_id=...)`.
The versioned result identifies the editable Alpha, the selected runtime in that desktop,
the public Beta and Stable, and the admitted private candidate on each work track.
History pages use the revision from the first page. A changed revision requires a fresh read.
Public versions come from the distributor's current channel pointers. Refresh the editions
after reconnecting if the registry is unavailable. The Applications dashboard keeps local
editions visible and marks publication actions that need a verified public channel.
Compare release digests when versions match. The application package owns the labels, layout,
navigation and translation of these facts.

To bring a published correction into DEV, review `plan_source_alignment(application_id, release_digest)`.
The publisher needs the accepted Stable, its verified parent and their retained project sources.
The review lists incoming files and conflicting paths. A ready review can be applied with
`apply_source_alignment(application_id, release_digest, plan_digest)`. A retry uses the same
plan digest. Independent edits remain in DEV and the resulting inventory receives a Forge
checkpoint. The checkpoint and its integration into the target Git branch have separate receipts.

### Actions during a connection interruption

Use the standard WebUI actions for requests to the subnet. Built-in action
buttons use the route the request needs. A short interruption leaves the
buttons visually stable. A click during the interruption gets feedback
immediately. A sustained interruption affects the controls that use that route.
For example, an HTTP read can keep working while document synchronization is
recovering.

Existing applications get this behavior automatically. In Builder, keep
`enabledIf` for application rules. Add `availability.requireFresh` when an
action needs current synchronized state (`state_sync`) or the widget's
current data source (`widget_source`). An action addressed to a member uses
its regular `target_node_id` binding. The member's managed sleep affects
that action while a wake operation can still use its own route.

A skill action after `callCapability` uses local routing by default. Give the
follow-up its own explicit target when it needs to run on a member.

A read can wait briefly for recovery. The user can cancel before submission.
To allow a versioned `resourceOperation` to wait, set `availability.recovery`
to `wait` and supply the exact `record_id` and its `expected_revision`. Set
`recovery: "reject"` to require immediate availability. If a submitted
operation loses its confirmation, check the operation's receipt before
repeating it.

### File uploads

Set `inputs.multiple` to `true` on `input.fileUpload` to allow a batch. The
widget uploads files in selection order and runs the existing `uploaded`
actions for each file before continuing. Keep the upload widget open through
the batch so the user can see each result and retry any failed files.

### Private downloads and previews

Use the relative tool-attachment reference for files owned by an Application.
An `openUrl` action with `download: true` asks Core to authorize the attachment
and start a browser download under its original name. A `callSkill` can use
`openResultUrl: true` and `resultDownload: true` when its result supplies
`open_url` with the attachment reference. For image or video previews, use the
same reference with `playback=range` and an attachment read tool that returns
`playback: true` after it authorizes the object. Core checks access again when
the browser requests bytes from the short-lived session.

### Preview layout on narrow screens

For a layout with `compactPeers`, set `revealStateKey` to a separate page state
key initialized to an empty string. Set that key to the preview region ID when
the user opens a file. The renderer opens the region in a modal on narrow
surfaces and preserves the active pane. The same region stays inline on wide
surfaces. Closing the narrow preview clears the reveal key.

### Keyboard commands

In an `autoOverflow` command bar, put `shortcut` on a command or an authored
menu option. For example, `Alt+F7` can invoke the menu's search option while
the menu is closed. Shortcuts apply within the focused workspace and use the
same availability and action checks as a click.

### Long-running work

Use the existing Core operation for publication, Beta acceptance and automatic
updates. Opening or closing a view only changes the subscription. Applications
can render the retained rows from `applications.operation_activity` with
`feedback.taskProgress`. The binding, payload and sample rows are available
from `adaos.sdk.applications.operation_activity_contract()`. Apply an entire
snapshot on reconnect and key each row by its operation ID and revision.

For application-owned work, persist the next step before returning control.
`adaos.sdk.workflow` provides durable governed decisions and activity identities.
`adaos.sdk.execution` submits and reconciles an execution under its original
identity. A tool that must resume in its admitted context can use
`adaos.sdk.continuations.defer_current`, `is_replay`, `get` and `complete`.
Keep the original reply route with the saved result. Check the effect receipt
before repeating an external request after a crash.

When a skill starts a background job from an owned conversation, resolve
`adaos.sdk.conversation.communication_context` in the admitted start tool.
If the context is ready, save its conversation ID and thread ID with the job
under its original request identity. Declare `durable_replay: true` on
each mutating entry point that arms the job, including a wrapper such as
an import tool. Register `defer_current` before starting the background work.
Choose a replay lifetime that covers the job and fits the tool's declared
limit. Expose a missing conversation or expired continuation in job status.

On ordinary expiry, `continuations.get(key)` supplies a `next_action` with
kind `review_deadline_renewal`, the continuation ID, the original runtime
digest and the reviewed expiry. Show this action alongside the saved result.
A local operator can inspect `adaos dev readmit-continuation` with that ID,
the original digest for both digest arguments, the exact expiry and a bounded
`--renew-ttl-seconds`. Applying the review requires an operator, approval
reference, reason and `--apply`. Core rechecks the original caller's access
on replay and keeps the existing job identity and reply destination.

The service can then checkpoint and commit its terminal result after a
restart. Core re-enters the original tool with the admitted caller. On replay,
read the same job. While it is still running, return and let Core schedule
the next check. Once it finishes, call `adaos.sdk.conversation.publish` with
the captured conversation and thread, the saved result and a stable
`publication_key`. Complete the continuation after receiving the committed
receipt. A replay after publication can retrieve that receipt with the same
key and content. Core owns the external delivery retries.

A service that owns a worker needs a stop path in the service process and a
startup path that reopens its journal. On a stop request, finish a bounded
step, commit the checkpoint and release the worker. On a new process, resume
eligible jobs under the same ID. Preserve explicit cancellation. Validate the
stored job and the progress response against the package schemas at the
intermediate checkpoint. Qualify the packaged service across two processes
for both a requested stop and abrupt loss.

For an owned service, declare `service.stop_channel: stdin-eof-v1` in
`skill.yaml` and obtain `adaos.sdk.skills.lifecycle.supervisor_stop_event()`
in the service entry point. The event fires when the supervisor requests a
stop or its process exits. Keep stdin for this channel. Stop accepting new
jobs, checkpoint the active batch and exit within the supervisor's grace
period. An abrupt termination can happen before the handler runs, so commit
checkpoints during normal work as well.

Automatic replay requires valid authority and a known outcome for each
previous effect. If a grant has expired or an external result needs a human
decision, keep the job waiting and send a Pending Action with the job,
evidence and the action that can release it.

Core exposes the subnet's operation metadata through
`adaos.sdk.system.get_operational_snapshot(sections=["operations"])`.
Each entry identifies its node, operation, status, revision and last update.
Connected members exchange retained revisions with their hub. An offline node
can show an older observation until it reconnects. A public release can be
correlated with an installation on another subnet using the release digest.

An automatic update that needs a permission decision, migration review or
component repair reports `input_required`. Inspect the individual application's
outcome in the update run. A shared component conflict identifies the active
dependency and the proposed version. The outcome names the development-report
action that can send that evidence to the publisher.

### Comparing released editions

Publishers can use `applications.development.compare_editions` to compare two
exact release digests and their named acceptance checks. The result identifies
their common ancestor when the retained history supports it. Each observed check
links to the most recent publication report that ran it on that exact release,
source and permission profile. An unobserved check has the status
`not_observed`. When simultaneous reports disagree, the check is
`inconclusive` and includes both report digests.

To inspect an implementation or its tests, call
`applications.development.read_edition_source` with the application ID,
release digest, component reference, entry name and a range of up to 40 lines.
For example, the entry `tests/fixtures/root_contracts.json` belongs to
`scenario:applications`. The response identifies the whole snapshot and the
file by digest so another reviewer can reproduce the comparison.

Core records the lifecycle of a new SDK continuation when its admitted
invocation has a desktop. The operation ID is the ID in the continuation
receipt. The node records scheduling, waiting, each execution attempt and the
outcome in the same transaction as the queue change. The subnet snapshot
exposes these stages and their timestamps. The invocation arguments and
reply route stay in the local queue. Continuations created before this
observation support remain available through their original SDK receipts.

Qualify long-running changes by stopping a worker after its effect commits
and before it sends its result. Restart it and verify the same operation ID,
one external effect and delivery to the original recipient. Also exercise a
normal drain, reconnecting an observer and a decision that needs user input.

Builder work is organized around:

- intent capture and clarification;
- prototype generation and review;
- automation implementation in an isolated development flow;
- validation, evidence, and source checkpoints;
- human acceptance before release or activation.

When a packaged test suite runs out of time, Builder keeps the candidate and
its test report. Retrying validation runs the tests again on the same source.
For a report containing only timeouts, the retry doubles the previous test
allowance up to the task's authorized wall time and the platform limit. This
path also works after the executor deadline if the stopped worker retained the
timeout report and the source and SDK contract still match. The retry starts
no model turn.

During Automation, prefix an informational chat message with `/note`, followed
by the note text. Builder keeps it in the discussion and acknowledges it without
starting another implementation iteration or changing the current candidate.
Ordinary follow-up instructions continue to request implementation work.

When a Telegram notification route is configured, Builder mirrors the chat brief,
replies, and lifecycle messages to that route. Long chat messages are split into
numbered parts.

When a local Beta is upgraded to another candidate, its declared working data
and existing image and analysis jobs are carried into the new isolated runtime.
Checking an existing job keeps its original provider identity. The previous
Beta data remains available for recovery; preparing an upgrade does not publish
the application.

If the AdaOS release server needs more disk space, Builder keeps the saved
changes available for another attempt. Ask your AdaOS administrator to free
space, then prepare Beta again from the same project.

The selected application's operational runtime is observed through Core, not
Builder's mutable authoring history. **Manage runtime and Trials** opens the same
reviewed controls used by Applications and Management. Candidate acceptance,
temporary admission, installed local Beta and publication are separate decisions;
accepting a Candidate keeps the selected Beta usable under its existing
permissions and Trial deadline. See
[Application runtime lifecycle](../operations/versioning.md#application-runtime-lifecycle-local-beta).

Core keeps progress events for development operations, including failed attempts
and recovery, across restarts. These private events identify the application,
actor, source references and operation revision; prompts, provider responses and
raw service errors stay in their private stores. Public release notes remain
bound to the exact successful publication.

For an older accepted Candidate whose source points to a local Git Project,
the node owner can run `adaos dev project source-qualify-candidate <candidate-id>
--repository <historical-repository> --json`. Core checks the original commit
against every owned package and retains the source through private Forge. A
mismatch stops qualification. This source-only procedure preserves the Candidate,
current development edits and application data; it does not publish the release.

The native Builder SDK also supports preparing a Trial from an exact private
source checkpoint. Supply its Change, operation and snapshot digest together
with verification evidence for that snapshot. Core prepares the owned packages,
checks access and places the Trial for the existing application. Recovery uses
the saved checkpoint and evidence, including after further development edits.
This path does not run new research or generation on your behalf.

The source status of an existing Change shows its own latest confirmed
checkpoint, including when a second Change in the same project has advanced.
For a new Change, `confirmation_scope: project` identifies the inherited
project checkpoint. Once that Change has a confirmed write its scope becomes
`change`. After reconnection Core checks the retained receipt against Forge.

## Desktop launchers

An application contributes one desktop launcher through its primary scenario
entrypoint. Supporting scenarios, such as Prompt IDE, remain part of the
application's navigation. Creating a scenario with `type: desktop` does not
publish a separate launcher; declare it as an application's primary entrypoint.

Desktop launchers follow the selected release. Both a temporary Beta Trial and
an installed local Beta can be pinned on any authorized non-development
desktop. Opening a Beta on a new desktop attaches it to the same selected
release and working data; pinning alone does not create a runtime placement.
The Trial's original expiry and application access checks still apply. A
scenario missing from the selected release does not appear through an older
installation or a saved pin.

In Management, open desktop settings to review **Pinned applications**. The
checklist shows installed applications available to the current participant.
Saving it changes the shared desktop's pins; it does not grant application
access. Applications can also be pinned from their own context in Applications.

The desktop owner can delegate renaming the desktop, pinning applications or
widgets, reordering icons and widgets, changing desktop appearance, and renaming
the participant's own verified endpoint. Other administrative settings remain
hidden or read only for participants. Changing Home, managing access, and
installing applications require administration rights. Display preferences are
stored separately for each user, desktop, and subnet in the current browser.

## Public Promise

The public promise should stay modest until the workflow is packaged for
external users:

- Builder can support guided AdaOS application development.
- Generated changes remain reviewable.
- Runtime activation is separate from drafting.
- Validation evidence matters more than model confidence.

## Review a completed Trial

When Builder has a runnable Trial ready for your decision, Pending Actions shows its application, version, desktop, recorded changes, test result and linked Dev Tickets. **Open Trial** opens **Recent Changes** for that version on its desktop. You can close the panel to try the application and return to it to record your decision. Personal notification settings control delivery to Telegram and MAX.

For an application that runs in a desktop dialog, **Recent Changes** shows the requested version while the desktop loads it. Acceptance becomes available when the matching dialog opens. Close **Recent Changes** to try the application before recording your decision. Reloading the review link returns to the same Trial.

After you accept a Trial or request changes, Builder updates the original review message in each messenger that delivered it. Opening the original review link shows the recorded outcome for that version. A link to open Stable appears once that exact release is installed and selected on the review desktop.

When you choose **Allow for this Trial** or decline in Telegram or MAX, the messenger acknowledges your tap. Once AdaOS records your choice, the buttons disappear and the card shows that the decision is being processed. The same card then shows whether the permission was granted or declined. If another channel is still waiting to deliver the invitation, your decision closes it there too. You can leave the chat while this runs. Builder sends the review request when the Trial is ready to try.

Choose **Needs changes** in Recent Changes, or **Plan changes** in the Pending Action, to open the application's work plan. Record a finding against the Trial and add it to the development draft. Review the outcomes and budget before queuing the iteration. For a queued successor, **Request Trial changes** shows its tickets and whether Builder will start automatically. Confirming records the verdict for the displayed candidate and links the work to that iteration. **Return to draft** edits the scope of unstarted queued work. The Trial stays available for review while you edit the plan.

## Send a screenshot in MAX

On a Hub with MAX image input available, open the bot chat paired with your
desktop, select Builder or another conversational agent, and send a screenshot
with or without a caption. The selected agent receives the image along with
your message. You can refer to the screenshot in a follow-up in the same
conversation and topic.

MAX image input accepts up to three PNG, JPEG, or WebP images per message,
each up to 5 MiB. AdaOS prepares a bounded image for the selected model and
keeps it available for up to seven days. If an attachment cannot be read,
send it again in the same conversation.

## Token limits for autonomous repairs

Passing an explicit positive `execution_budget.max_billable_tokens` when starting an autonomous Dev Ticket repair sets its authorization limit. Builder counts input, including cached input, and output across the task's model attempts. A validation-only continuation skips model execution. An automatically selected work profile still has an advisory target and a separate safety threshold.

Builder checks the remaining allowance before starting a model attempt and monitors the local CLI journal while it runs. The provider can report an in-flight turn after a local stop threshold has been reached. The operation receipt records the observed usage. That figure can exceed the threshold.

## Current Limits

For beta layout and editor capabilities, see [Declarative workspaces and image layers](workspaces.md).

- Builder is still a development workflow, not a general public app builder.
- Internal implementation contracts and roadmaps are not part of this public
  documentation track.
- Users should not assume autonomous production deployment without review.

