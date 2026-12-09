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
