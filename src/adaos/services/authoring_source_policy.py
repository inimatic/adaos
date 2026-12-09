"""Reserved local authoring state, not part of development or release source.

These files are maintained by the host authoring services. Their local
retention lifecycle is independent of a source checkpoint. All included
source remains subject to the normal frozen-inventory and secret checks.
"""

LOCAL_AUTHORING_STATE_FILES = frozenset({
    "builder.draft.json",
    "builder_memory.md",
    "builder_system_prompt.md",
    "prep_prompt.md",
    "prep_result.json",
    "prep_result_prompt.md",
    "prompt_state.json",
    "skill_prompt.md",
})

LOCAL_AUTHORING_STATE_DIRS = frozenset({"llm_jobs", "prep", "tz"})

# The worker receives these owner-produced historical references as context,
# never as authored source. Unlike persistent host authoring state, these
# attachments must not be preserved/activated into DEV by the source writer.
WORKER_CONTEXT_ATTACHMENT_DIRS = frozenset({
    ".builder_current_publication",
    ".builder_previous_automation",
})
