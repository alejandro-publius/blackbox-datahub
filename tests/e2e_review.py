"""Explicit browser checks for `make e2e`. No credentials, production data or real services."""

import os
import socket
import subprocess
import threading
import time
from pathlib import Path
from urllib.parse import urlparse

import pytest
import uvicorn
from playwright.sync_api import expect, sync_playwright
from test_candidate import FILE, FIX, new_checkout, scripted_service

from blackbox import api
from blackbox.datahub import reset, writeback
from blackbox.models import IncidentStage, IncidentState, Writeback
from pipeline.generate_sources import generate
from pipeline.run import build

FRONTEND = Path(__file__).resolve().parents[1] / "frontend"
HOME = "http://127.0.0.1:3000"


@pytest.fixture(scope="module")
def frontend():
    # Fail if a developer already has an app on the test port.
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 3000))
    with subprocess.Popen(
        ["node", "node_modules/next/dist/bin/next", "start", "-H", "127.0.0.1", "-p", "3000"],
        cwd=FRONTEND, env={**os.environ, "NEXT_TELEMETRY_DISABLED": "1"},
    ) as server:
        try:
            for _ in range(200):
                assert server.poll() is None, "Next.js exited"
                try:
                    with socket.create_connection(("127.0.0.1", 3000), timeout=0.2):
                        break
                except OSError:
                    time.sleep(0.1)
            else:
                pytest.fail("Frontend did not start")
            yield
        finally:
            server.terminate()


@pytest.fixture
def backend(tmp_path, monkeypatch):
    root = new_checkout(tmp_path, monkeypatch)
    monkeypatch.setattr(api.settings, "datahub_gms_url", "https://review-demo.invalid/gms")
    demo = scripted_service(root, monkeypatch)
    # Use a real SSE connection. The private checkout has no remote and the
    # only enabled model/metadata adapters are the scripted ones above.
    server = uvicorn.Server(uvicorn.Config(api.app, host="127.0.0.1", port=8400, log_level="warning"))
    with socket.socket() as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", 8400))
        worker = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        worker.start()
        try:
            for _ in range(100):
                if server.started:
                    break
                time.sleep(0.05)
            assert server.started
            yield root, demo
        finally:
            server.should_exit = True
            worker.join(10)
            assert not worker.is_alive()


@pytest.mark.parametrize("width,height,decision", [
    (1366, 850, "approve"), (390, 844, "decline"), (360, 800, "stale"), (1240, 860, "reset"),
])
def test_review_in_browser(frontend, backend, width, height, decision, monkeypatch):
    root, demo = backend
    if decision == "reset":
        def rebuild():
            sources, db = root / "data/sources", root / "data/warehouse"
            generate("incident", sources, db)
            build(sources, db)

        # Fail a writeback and the first cleanup. All writes stay in this
        # temporary checkout, even if the regular demo has real credentials.
        monkeypatch.setattr(api, "REPO_ROOT", root)
        monkeypatch.setattr(api, "_rebuild_incident_data", rebuild)
        monkeypatch.setattr(writeback, "resolve_incident", lambda state: Writeback(
            incident_urn="urn:li:incident:local", status="partial", detail="Unavailable"
        ))
        monkeypatch.setattr(reset, "reset_blackbox_state", lambda: {})
        pending = iter([["sales"], []])
        monkeypatch.setattr(reset, "contamination_report", lambda: next(pending))
    historical = IncidentState(report_text="Earlier CLI run", stage=IncidentStage.ROOT_CAUSE_CONFIRMED)
    demo.store.save(historical)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=os.environ.get("BLACKBOX_CHROMIUM"))
        page = browser.new_page(viewport={"width": width, "height": height}, service_workers="block")
        page.set_default_timeout(30_000)
        errors = []

        def local(route):
            url = urlparse(route.request.url)
            if url.netloc not in ("127.0.0.1:3000", "127.0.0.1:8400"):
                errors.append("unexpected request outside the local demo")
                return route.abort()
            if demo.token in url.query or (route.request.method == "GET" and "authorization" in route.request.headers):
                errors.append("unexpected credentials on read")
            return route.continue_()

        page.route("**/*", local)
        page.on("pageerror", lambda err: errors.append(str(err)))

        def button(label):
            return page.get_by_role("button", name=label, exact=True).last

        def unlock():
            page.get_by_label("Operator token").fill(demo.token)
            button("Continue").click()

        page.goto(HOME)
        button("Investigate Incident").click()
        expect(page.get_by_role("button", name="Draft repair")).to_have_count(0)
        button("Start Investigation").click()
        unlock()
        button("Draft repair").click()
        review = page.get_by_role("dialog", name="Review SQL repair")
        expect(review).to_be_visible(timeout=45_000)
        expect(review).to_contain_text("raw.raw_orders.amount")
        expect(review).to_contain_text("median of 28 reference days")
        expect(review).to_contain_text("GitHub publication is off.")
        expect(review).to_contain_text("https://review-demo.invalid/gms")
        expect(review.locator("pre").first).to_contain_text(FIX)
        assert (root / FILE).read_text() == demo.original
        assert not demo.resolved
        # A reloaded page resumes the draft and asks for credentials again.
        page.reload()
        expect(review).to_be_visible()
        assert review.evaluate("(el) => el.scrollWidth <= el.clientWidth")
        review.locator("summary").click()
        expect(review.locator("pre").last).to_contain_text(FIX)
        if decision == "stale":
            with (root / "data/sources/raw_orders.csv").open("a") as orders:
                orders.write("\n")
        button("Decline" if decision == "decline" else "Approve and verify").click()
        unlock()
        if decision == "stale":
            expect(review.get_by_role("alert")).to_contain_text("fixture or code changed")
            assert not demo.resolved
            button("Decline").click()
        if decision == "reset":
            verified = page.get_by_text("REPAIR VERIFIED", exact=True)
            expect(verified).to_be_visible(timeout=60_000)
            assert FIX in (root / FILE).read_text()
            button("Dismiss and inspect graph").click()
            page.on("dialog", lambda dialog: dialog.accept())
            button("Reset Demo").click()
            alert = page.get_by_role("heading", name="Demo reset incomplete")
            expect(alert).to_be_visible()
            assert (root / FILE).read_text() == demo.original
            assert demo.store.latest().metric_after.status == "ok"
            page.reload()
            expect(alert).to_be_visible()
            expect(verified).to_have_count(0)
            expect(button("Investigate Incident")).to_have_count(0)
            expect(page.get_by_text("OK", exact=True)).to_have_count(0)
            button("Reset Demo").click()
            unlock()
            expect(page.get_by_text("Revenue anomaly detected.", exact=True)).to_be_visible()
            assert not demo.store.list_ids()
        elif decision == "approve":
            expect(page.get_by_text("INCIDENT RESOLVED", exact=True)).to_be_visible(timeout=60_000)
            assert len(demo.resolved) == 1
            assert FIX in (root / FILE).read_text()
        else:
            expect(page.get_by_text("Repair declined. The SQL", exact=False)).to_be_visible()
            assert not demo.resolved
            assert (root / FILE).read_text() == demo.original
        if decision != "reset":
            assert demo.store.get(historical.id).stage == IncidentStage.ROOT_CAUSE_CONFIRMED
        assert not errors
        browser.close()
