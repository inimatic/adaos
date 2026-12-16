"""Explicit per-project DEV qualification profiles, not model/account defaults."""
from __future__ import annotations


def profile_metadata(name):
    if name in (None, "default"):
        return {}
    activity_profiles = {"s2-inline-activity-observation-v3":"activity-observation-v3",
        "s2-inline-activity-observation-v4":"activity-observation-v4",
        "s2-inline-activity-observation-v5":"activity-observation-v5",
        "s2-inline-activity-observation-v5-display-authority":"activity-observation-v5",
        "s2-inline-activity-resource-focus-v1":"activity-resource-focus-v1",
        "s2-inline-activity-resource-focus-v2":"activity-resource-focus-v2",
        "s2-inline-activity-auto-v1":"activity-auto-v1"}
    if isinstance(name, str) and name in activity_profiles:
        # An explicit per-Project DEV choice for the first activity
        # Prototype, not a changed global/default account or model. The auto
        # lane selects its presentation within the ordinary interpretation.
        # Both normal model stages and the ordinary owner-bound Run remain.
        return {"builder_generation_profile":name,"builder_generation_run_protocol":"v1",
                "builder_task_pipeline":"1","builder_context_strategy":"full","builder_context_retrieval":"inline",
                "builder_interpretation_output_mode": ("typed_display_authority"
                    if name == "s2-inline-activity-observation-v5-display-authority" else "typed"),
                "builder_activity_design_profile":activity_profiles[name],
                "builder_provider_call_limit":2,"builder_candidate_repair_limit":0}
    modes = {"s2-inline-typed-v1": "typed",
             "s2-inline-json-envelope-v1": "json_text_envelope",
             "s2-inline-semantic-input-v1":"typed",
             "s1-facts-inline-semantic-input-v1":"typed",
             "s1-facts-inline-first-pass-v1":"typed",
             "s2-inline-no-repair-v1":"typed",
             "s2-inline-no-repair-medium-v1":"typed",
             "s2-inline-no-repair-high-v1":"typed",
             "s2-inline-fresh-first-pass-low-v1":"typed",
             "s2-inline-fresh-first-pass-medium-v1":"typed",
             "s2-inline-fresh-first-pass-high-v1":"typed",
        "s2-inline-requirements-revision-v1":"typed",
        "s2-inline-experience-redesign-v1":"typed",
             "s1-facts-inline-bounded-v1":"typed",
             "s2-inline-bounded-v1":"typed",
             "s2-inline-semantic-json-bounded-v1":"bound_json_text"}
    if not isinstance(name, str) or name not in modes:
        raise ValueError("Unknown Prototype generation profile")
    fresh=name.startswith('s2-inline-fresh-first-pass-')
    revision = {"s2-inline-requirements-revision-v1": "requirements",
                "s2-inline-experience-redesign-v1": "redesign"}.get(name)
    first_pass=fresh or name in {'s1-facts-inline-first-pass-v1','s2-inline-no-repair-v1',
        's2-inline-no-repair-medium-v1','s2-inline-no-repair-high-v1'}
    return {"builder_generation_profile": name, "builder_generation_run_protocol": "v1",
            "builder_task_pipeline": "1", "builder_context_strategy": "full",
            "builder_context_retrieval": "inline",
            "builder_interpretation_output_mode": modes[name],
            **({"builder_revision_design_mode": revision} if revision else {}),
            **({'builder_semantic_input_profile':'semantic-input-v1'} if name not in {'s2-inline-typed-v1','s2-inline-json-envelope-v1'} else {}),
            **({'builder_task_interpretation_mode':'deterministic_facts'} if name.startswith('s1-facts-') else {}),
            **({'builder_candidate_repair_limit':0} if first_pass else {}),
            **({'builder_interpretation_reuse':False} if fresh else {}),
            **({'builder_provider_call_limit':1} if name=='s1-facts-inline-first-pass-v1' else {}),
            **({'builder_llm_reasoning_effort':effort} if (effort:=
                {'s2-inline-no-repair-medium-v1':'medium','s2-inline-no-repair-high-v1':'high',
                 's2-inline-fresh-first-pass-low-v1':'low','s2-inline-fresh-first-pass-medium-v1':'medium',
                 's2-inline-fresh-first-pass-high-v1':'high'}.get(name)) else {}),
            **({'builder_provider_call_limit':2} if fresh or name in {'s2-inline-no-repair-v1',
                's2-inline-no-repair-medium-v1','s2-inline-no-repair-high-v1','s1-facts-inline-bounded-v1'} else {}),
            **({'builder_provider_call_limit':3} if name in {'s2-inline-bounded-v1','s2-inline-semantic-json-bounded-v1'} else {})}
