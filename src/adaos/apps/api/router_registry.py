from __future__ import annotations

from dataclasses import dataclass

from fastapi import APIRouter, FastAPI


@dataclass(frozen=True, slots=True)
class RuntimeRouter:
    router: APIRouter
    prefix: str = ""


def runtime_routers() -> tuple[RuntimeRouter, ...]:
    """Resolve runtime routers lazily after the AgentContext is available."""
    from adaos.apps.api import (
        ai,
        agent_context_control,
        application_access,
        maintenance,
        application_cbs,
        contract_evolution,
        application_registry_projection,
        application_report_relay,
        builder,
        component_updates,
        companion_lab,
        development_feedback,
        development_tickets,
        distributed_topology,
        distributed_service,
        drive_project_picker,
        file_sources,
        desktop_voice,
        hosted_application_registry,
        io_webhooks,
        join_api,
        nlu_teacher_api,
        notifications,
        node_api,
        node_companion,
        node_departure,
        observe_api,
        operations,
        personalization,
        provider_oauth,
        project_deployment,
        redevice_api,
        release_validation,
        root_endpoints,
        resources,
        scenarios,
        service_event_bridge_api,
        service_ui,
        skills,
        stt_api,
        subnet_api,
        supervisor_event_bridge_api,
        tool_bridge,
    )
    from adaos.services.subnet.link_ws import router as subnet_link_router
    from adaos.services.yjs.gateway import router as yjs_router

    return (
        RuntimeRouter(maintenance.router, "/api/admin/maintenance"),
        RuntimeRouter(ai.router, '/api/node/internal/ai'),
        RuntimeRouter(tool_bridge.router, "/api"),
        RuntimeRouter(companion_lab.router, "/api/companion/lab"),
        RuntimeRouter(application_report_relay.router),
        RuntimeRouter(subnet_api.router, "/api"),
        RuntimeRouter(nlu_teacher_api.router, "/api"),
        RuntimeRouter(builder.router, "/api/builder"),
        RuntimeRouter(application_access.router, "/api"),
        RuntimeRouter(application_access.permissions_router, "/api/node"),
        RuntimeRouter(application_cbs.router, "/api"),
        RuntimeRouter(contract_evolution.router, "/api"),
        RuntimeRouter(application_registry_projection.router, "/api/application-registry"),
        RuntimeRouter(hosted_application_registry.router),
        RuntimeRouter(agent_context_control.router, "/api/context"),
        RuntimeRouter(component_updates.router, "/api/component-updates"),
        RuntimeRouter(development_feedback.router, "/api/development-feedback"),
        RuntimeRouter(development_tickets.router, "/api/development-tickets"),
        RuntimeRouter(drive_project_picker.router, "/api"),
        RuntimeRouter(file_sources.router, "/api"),
        RuntimeRouter(resources.router, "/api/resources"),
        RuntimeRouter(node_api.router, "/api/node"),
        RuntimeRouter(node_companion.router, "/api/node/companion"),
        RuntimeRouter(node_departure.router, "/api/node/departure"),
        RuntimeRouter(join_api.router, "/api"),
        RuntimeRouter(personalization.router, "/api"),
        RuntimeRouter(notifications.router, "/api"),
        RuntimeRouter(notifications.relay_router, "/api"),
        RuntimeRouter(provider_oauth.router, "/api"),
        RuntimeRouter(project_deployment.router, "/api/node/project-deployment"),
        RuntimeRouter(distributed_topology.router, "/api/node/distributed-topology"),
        RuntimeRouter(distributed_service.router, "/api/node/distributed-service"),
        RuntimeRouter(observe_api.router, "/api/observe"),
        RuntimeRouter(operations.router, "/api/operations"),
        RuntimeRouter(release_validation.router, "/api/release-validation"),
        RuntimeRouter(scenarios.router, "/api/scenarios"),
        RuntimeRouter(skills.router, "/api/skills"),
        RuntimeRouter(
            service_event_bridge_api.router,
            "/api/node/internal/service-events",
        ),
        RuntimeRouter(
            supervisor_event_bridge_api.router,
            "/api/node/internal/supervisor-events",
        ),
        RuntimeRouter(service_ui.router, "/api"),
        RuntimeRouter(stt_api.router, "/api"),
        RuntimeRouter(desktop_voice.router),
        RuntimeRouter(redevice_api.router),
        RuntimeRouter(root_endpoints.router),
        RuntimeRouter(io_webhooks.router),
        RuntimeRouter(yjs_router),
        RuntimeRouter(subnet_link_router),
    )


def mount_runtime_routers(app: FastAPI) -> None:
    if bool(getattr(app.state, "runtime_routers_mounted", False)):
        return
    for registration in runtime_routers():
        app.include_router(registration.router, prefix=registration.prefix)
    app.state.runtime_routers_mounted = True
