"""Exact passive local Application launcher observation for a verified Desktop."""
from __future__ import annotations

from typing import Annotated

from adaos.domain.application import ApplicationReleaseExpectation
from adaos.sdk.core.contracts import public_contract
from adaos.services.policy.caller import CallerAccessDenied
from adaos.services.scenario.application_switch_observation import (
    ApplicationLauncherObservation, observe_application_launcher, unavailable_application_launcher,
)
from adaos.services.yjs.webspace import coerce_webspace_id
from ._desktop_read_binding import local_desktop_read_binding


@public_contract(
    permissions=("workspace.read",),
    effects=("desktop_launcher_read",),
    errors=("invalid_application_launcher", "invalid_application_release_expectation", "launcher_scope_denied",
            "desktop_access_denied", "desktop_application_unavailable", "launcher_profile_unavailable",
            "launcher_authority_unavailable", "launcher_release_changed", "workspace_scope_changed",
            "launcher_access_unavailable", "launcher_admission_unavailable", "launcher_cut_changed",
            "launcher_local_hub_required", "launcher_owner_unavailable"),
    boundedness={"kind": "addressed_read", "maximum_items": 1},
    stability="experimental",
    runtime_support={"sdk_ingress": "verified_local_desktop_subnet", "read_modes": ["current"],
                     "observation_schema": "adaos.webspace.application_launcher.v1",
                     "open_precondition": "application_runtime_authority.v1",
                     "execution_or_mutation_authority": False,
                     "application_invocation_mapping": "unsupported", "root_mcp_personalization_mapping": "unsupported"},
)
def webspace_application_launcher_observe(
    webspace_id: Annotated[str, {"minLength": 1, "maxLength": 256}],
    scenario_id: Annotated[str, {"minLength": 1, "maxLength": 256}],
    *,
    application_id: Annotated[str, {"pattern": "^[a-z0-9][a-z0-9_.-]{0,127}$"}],
    release_digest: Annotated[str, {"pattern": "^sha256:[0-9a-f]{64}$"}],
) -> ApplicationLauncherObservation:
    """Observe one current exact immutable launcher, without navigation or placement.

    Requires the same verified local Desktop-subnet SDK binding as the
    Workspace registry. The caller supplies an already known release identity,
    not authority. A current ready result is an Open precondition only; the
    command still owns its current admission and actual effect receipt.
    """
    if (not isinstance(webspace_id, str) or not webspace_id or len(webspace_id) > 256
            or coerce_webspace_id(webspace_id) != webspace_id
            or not isinstance(scenario_id, str) or not scenario_id or len(scenario_id) > 256
            or scenario_id != scenario_id.strip()):
        raise ValueError("invalid_application_launcher")
    expectation = ApplicationReleaseExpectation(application_id, release_digest)
    binding = local_desktop_read_binding()
    if binding == "denied":
        raise CallerAccessDenied("launcher_scope_denied")
    if isinstance(binding, str):
        return unavailable_application_launcher(webspace_id, scenario_id,
            "launcher_local_hub_required" if binding == "unsupported" else "launcher_owner_unavailable")
    principal, _scope = binding
    return observe_application_launcher(webspace_id, scenario_id, expectation, principal)
