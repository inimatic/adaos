"""Observe an isolated Builder artifact in the development desktop's Angular renderer."""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

from adaos.services.resources.prototype import prototype_webui_digest
from adaos.services.resources.workbench import ResourceWorkbenchService


def observe(shell, source, state, output, checks, excluded_controls):
    endpoint = urlsplit(shell)
    if endpoint.scheme not in {"http", "https"} or endpoint.hostname not in {"localhost", "127.0.0.1", "::1"}:
        raise ValueError("Provide the URL of a loopback Angular development desktop")
    origin = f"{endpoint.scheme}://{endpoint.netloc}"
    document = json.loads((source / "webui.json").read_text(encoding="utf-8-sig"))
    schema = document["ui"]["application"]["desktop"]["pageSchema"]
    resource_types = {w["dataSource"]["resourceType"] for w in schema["widgets"]
                      if (w.get("dataSource") or {}).get("kind") == "resourceQuery"}
    service = ResourceWorkbenchService(state_dir=state)
    queries, layouts = [], []

    def route_request(route):
        request = route.request
        url = urlsplit(request.url)
        if url.path == "/api/resources/query" and request.method in {"POST", "OPTIONS"}:
            headers = {"Access-Control-Allow-Origin": origin, "Access-Control-Allow-Methods": "OPTIONS,POST",
                       "Access-Control-Allow-Credentials": "true",
                       "Access-Control-Allow-Headers": request.headers.get("access-control-request-headers", "*")}
            if request.method == "OPTIONS":
                return route.fulfill(status=204, headers=headers)
            query = request.post_data_json
            if query.get("resource_type") not in resource_types:
                return route.abort()
            answer = service.query(query)
            queries.append({"resource_type": query["resource_type"], "items": len(answer["items"])})
            return route.fulfill(status=200, json=answer, headers=headers)
        if (url.netloc == endpoint.netloc and request.method in {"GET", "HEAD"}
                and not url.path.startswith(("/api", "/v1", "/auth", "/oauth"))):
            return route.continue_()
        return route.abort()

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        for layout, width, height in [("compact", 390, 844), ("wide", 1440, 900)]:
            context = browser.new_context(viewport={"width": width, "height": height}, locale="ru-RU", service_workers="block")
            context.route("**/*", route_request)
            page = context.new_page()
            page.goto(origin, wait_until="domcontentloaded", timeout=25000)
            desktop = page.locator("ada-desktop")
            desktop.wait_for(state="attached", timeout=25000)
            # Mount only the retained page in a real desktop. Route its resource reads
            # to this publisher's database so the test cannot change a live project.
            desktop.evaluate("""(element, schema) => {
                const component = ng.getComponent(element), root = document.createElement('main');
                root.style.cssText = 'position:fixed;inset:0;z-index:2147483640;background:var(--ion-background-color,#080a16);overflow:auto';
                document.body.appendChild(root); root.appendChild(element);
                component.cdr.detach(); component.needsLogin=false; component.needsPairing=false;
                component.pendingApproveCode=null; component.registrationIntent=null; component.isAuthenticated=true;
                component.pageSchema=schema; component.initError=undefined; component.rebuildWidgetsByArea();
                component.applyInitialStateIfNeeded(schema); component.rebuildAreaWidgetCounts();
                component.syncCompactSidebarWithVisibleAreas(); component.cdr.detectChanges();
            }""", schema)
            fields = {text: desktop.get_by_text(re.compile(re.escape(text))).first for text in checks}
            for _ in range(25):
                if all(field.is_visible() for field in fields.values()):
                    break
                page.wait_for_timeout(200)
                desktop.evaluate("(element) => ng.getComponent(element).cdr.detectChanges()")
            measurements = {}
            for text, field in fields.items():
                assert field.is_visible(), f"{layout}: missing approved display value {text}"
                field.scroll_into_view_if_needed()
                bounds = field.bounding_box()
                assert bounds and 0 <= bounds["x"] < width and bounds["x"] + bounds["width"] <= width + 1
                measurements[text] = {"text": field.inner_text(), "bounds": bounds}
            for label in excluded_controls:
                for role in ("button", "link"):
                    controls = desktop.get_by_role(role, name=re.compile(re.escape(label), re.IGNORECASE))
                    assert not any(control.is_visible() for control in controls.all()), f"{layout}: deferred action {label}"
            screenshot = output.with_name(output.stem + "-" + layout + ".png")
            rendered = desktop.locator(".desktop")
            assert rendered.is_visible(), f"{layout}: desktop is not ready"
            rendered.screenshot(path=str(screenshot))
            layouts.append({"breakpoint": layout, "viewport": {"width": width, "height": height},
                            "status": "passed", "evidence_ref": screenshot.as_posix(), "observed": measurements,
                            "absent_controls": excluded_controls})
            context.close()
        browser.close()
    evidence = [row["evidence_ref"] for row in layouts]
    behavior = [{"id": "render.ready", "status": "passed", "evidence_refs": evidence}]
    behavior.extend({"id": "display." + text, "status": "passed", "evidence_refs": evidence} for text in checks)
    report = {"ok": True, "scope": "Angular development renderer with isolated publisher resource queries",
              "source_digest": prototype_webui_digest(document), "visual_checks": layouts, "resource_reads": queries,
              "behavior_checks": behavior}
    current = source / "ui_revisions" / "current.txt"
    if current.is_file():
        revision = current.read_text(encoding="utf-8-sig").strip()
        if not re.fullmatch(r"[0-9]{3,6}", revision):
            raise ValueError("Invalid retained prototype revision")
        snapshot = json.loads(current.with_name(f"{revision}.json").read_text(encoding="utf-8-sig"))
        if (snapshot.get("revision") != revision or snapshot.get("scenario_id") != source.name
                or not isinstance(snapshot.get("after_webui"), dict)
                or prototype_webui_digest(snapshot["after_webui"]) != report["source_digest"]):
            raise ValueError("The rendered document differs from the retained prototype revision")
        report.update(scenario=source.name, revision=revision)
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--shell", required=True)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--check", action="append", required=True)
    parser.add_argument("--exclude-control", action="append", default=[])
    args = parser.parse_args()
    observe(args.shell, args.source, args.state, args.output, args.check, args.exclude_control)
