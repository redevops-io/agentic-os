"""Browser regression for a trusted, connected Projects build and the hosted kernel.

Run explicitly with pytest in an isolated test environment. The hosted fixture
uses synthetic credentials and in-memory business adapters. This is separate
from signed-package and real ERPNext acceptance.
"""
import os
import shutil
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

from tests.test_workflow_routes_hosted import (
    ADMIN, APPROVER, OPERATOR, PE, T, decide, hosted, untouched,
)


def test_connected_payment_preview(hosted, tmp_path):
    build = Path(os.environ["PROJECTS_PREVIEW_DIST"]).resolve(strict=True)
    assert (build / "index.html").is_file()
    assert not any(item.is_symlink() for item in build.rglob("*"))
    deployment = hosted()
    shutil.copytree(build, tmp_path / "deployment-0/ui", dirs_exist_ok=True)
    client = deployment.client

    def serve(route):
        request = route.request
        url = urlsplit(request.url)
        if url.scheme != "http" or url.netloc != "testserver" or not url.path.startswith("/") or url.path.startswith("//"):
            return route.abort()
        response = client.request(
            request.method, url.path + ("?" + url.query if url.query else ""),
            content=request.post_data_buffer, follow_redirects=False,
            headers={**OPERATOR, "content-type": "application/json"},
        )
        route.fulfill(status=response.status_code, body=response.content,
                      content_type=response.headers.get("content-type", "text/plain"))

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(service_workers="block")
        page.set_default_timeout(10000)
        page.route("**/*", serve)
        page.goto("http://testserver/#/workflows")
        card = page.locator(f'[data-template-id="{T}"]')
        with page.expect_response(f"**/api/workflows/templates/{T}/preview") as preview:
            card.get_by_role("button", name="Run", exact=True).click()
        assert preview.value.status == 200 and preview.value.json()["can_launch"]
        page.get_by_test_id("workflow-preview").wait_for()
        assert page.get_by_label("Record to run on").input_value() == PE
        with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/api/workflows/runs")) as launched:
            page.get_by_role("button", name="Launch", exact=True).click()
        assert launched.value.request.post_data_json["digest"] == preview.value.json()["digest"]
        run = launched.value.json()
        assert run["state"] == "waiting_approval" and untouched(deployment)
        browser.close()

    for identity in (OPERATOR, ADMIN):
        assert decide(deployment, run, identity).status_code == 403
        assert untouched(deployment)
    outcome = decide(deployment, run, APPROVER)
    assert outcome.status_code == 200 and outcome.json()["state"] == "executed_verified"
    payments = deployment.books.payments
    assert payments[PE]["docstatus"] == 2
    assert [n for n, doc in payments.items() if doc.get("amended_from") == PE and doc["docstatus"] == 1] == [f"{PE}-1"]
    done = client.post(f"/api/workflows/runs/{run['run_id']}/refresh", json={}, headers=OPERATOR).json()
    assert done["state"] == "completed"
    assert done["stages"][0]["result"]["decided_by"] == "approver:acme"
