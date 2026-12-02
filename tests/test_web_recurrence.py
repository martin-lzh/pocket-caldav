"""Exercise recurrence edits through the calendar in a non-UTC browser."""

import socket
from secrets import token_hex
from datetime import datetime, timezone
from threading import Thread

import pytest
import uvicorn

from conftest import DAV_PASSWORD

pytest.importorskip("pytest_playwright")
pytestmark = pytest.mark.browser_context_args(timezone_id="Europe/Berlin", locale="en-US")


@pytest.fixture(scope="module")
def web_url(server, client):
    # The session-scoped client already runs the app lifespan.
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        http = uvicorn.Server(uvicorn.Config(server.app, lifespan="off", log_level="warning"))
        thread = Thread(target=http.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{sock.getsockname()[1]}"
        finally:
            http.should_exit = True
            thread.join(timeout=10)


@pytest.fixture
def web_user(server):
    owner = f"browser-{token_hex(4)}"
    users = server.read_password_hashes()
    server.write_users({**users, owner: DAV_PASSWORD})
    try:
        yield owner
    finally:
        server.write_users(users)


@pytest.fixture
def utc_series(page, web_url, client, web_user):
    owner, name = web_user, "work"
    response = client.post("/api/calendars", json={"owner": owner, "calendar": name})
    assert response.status_code == 200, response.text
    path = f"/api/calendars/{owner}/{name}/events"
    response = client.post(path, json={
        "summary": name, "start": "2027-03-27T10:00:00Z", "end": "2027-03-27T11:00:00Z",
        "timezone": "UTC", "rrule": "FREQ=DAILY;COUNT=3",
    })
    assert response.status_code == 201, response.text
    page.clock.set_fixed_time(datetime(2027, 3, 27, 8, tzinfo=timezone.utc))
    page.goto(f"{web_url}/_web/")
    page.get_by_label("User name", exact=True).fill(owner)
    page.get_by_label("Password", exact=True).fill(DAV_PASSWORD)
    page.get_by_role("button", name="Sign in", exact=True).click()
    page.locator('[data-date="2027-03-28"] .fc-event').filter(has_text=name).click()
    page.locator("#event-dialog").wait_for(state="visible")
    return path


def stored_times(client, path):
    response = client.get(path, params={
        "from": "2027-03-26T00:00:00Z", "to": "2027-03-31T00:00:00Z", "expand_recurrence": "true",
    })
    assert response.status_code == 200
    return [(item["start_utc"], item["end_utc"]) for item in response.json()["items"]]


def test_delete_one_utc_occurrence(page, utc_series, client):
    page.once("dialog", lambda dialog: dialog.accept())
    with page.expect_response(lambda r: r.request.method == "PATCH") as result:
        page.get_by_role("button", name="Delete this occurrence").click()
    assert result.value.ok, result.value.text()
    assert stored_times(client, utc_series) == [
        (f"2027-03-{day}T10:00:00+00:00", f"2027-03-{day}T11:00:00+00:00") for day in (27, 29)
    ]


def test_edit_utc_series_across_dst(page, utc_series, client):
    assert page.locator('[name="timezone"]').input_value() == "UTC"
    page.locator('[name="end_time"]').fill("11:30")
    with page.expect_response(lambda r: r.request.method == "PATCH") as result:
        page.get_by_role("button", name="Save", exact=True).click()
    assert result.value.ok, result.value.text()
    assert stored_times(client, utc_series) == [
        (f"2027-03-{day}T10:00:00+00:00", f"2027-03-{day}T11:30:00+00:00") for day in (27, 28, 29)
    ]
