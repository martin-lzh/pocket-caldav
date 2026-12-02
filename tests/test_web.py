"""Browser UI: sign-in, long-lived sessions, and what a session may reach."""

import json
import secrets

import pytest
from fastapi.testclient import TestClient

from conftest import DAV_PASSWORD

WEB = {"X-Pocket-Web": "1"}


@pytest.fixture
def browser(server):
    """A client without the management key, like a browser."""
    return TestClient(server.app, base_url="http://localhost")


def sign_in(browser, username="tester", password=DAV_PASSWORD):
    response = browser.post("/_web/api/login", json={"username": username, "password": password}, headers=WEB)
    assert response.status_code == 200, response.text
    return response


@pytest.fixture
def other_user(server):
    users = json.loads(server.USERS_JSON_FILE.read_text())
    name = "other-" + secrets.token_hex(3)
    password = secrets.token_urlsafe(12)
    server.write_users({**users, name: password})
    yield name, password
    users = json.loads(server.USERS_JSON_FILE.read_text())
    users.pop(name, None)
    server.write_users(users)


def test_web_page_is_served_with_security_headers(browser):
    response = browser.get("/_web/")
    assert response.status_code == 200
    assert "Pocket CalDAV" in response.text
    assert "frame-ancestors 'none'" in response.headers["content-security-policy"]
    assert browser.get("/_web/vendor/fullcalendar-6.1.22/index.global.min.js").status_code == 200
    redirect = browser.get("/_web", follow_redirects=False)
    assert redirect.status_code == 308 and redirect.headers["location"] == "/_web/"


def test_browser_opening_the_server_root_lands_on_the_web_ui(browser, dav_auth):
    response = browser.get("/", headers={"Accept": "text/html"}, follow_redirects=False)
    assert response.status_code == 302 and response.headers["location"] == "/_web/"
    # CalDAV clients are not redirected.
    propfind = browser.request("PROPFIND", "/", auth=dav_auth, headers={"Depth": "0"})
    assert propfind.status_code == 207


def test_login_requires_web_header_and_correct_password(browser):
    assert browser.post("/_web/api/login", json={"username": "tester", "password": DAV_PASSWORD}).status_code == 403
    wrong = browser.post("/_web/api/login", json={"username": "tester", "password": "nope"}, headers=WEB)
    assert wrong.status_code == 401 and wrong.json()["error"]["code"] == "invalid_login"
    unknown = browser.post("/_web/api/login", json={"username": "ghost", "password": "nope"}, headers=WEB)
    assert unknown.status_code == 401
    assert browser.get("/_web/api/me").status_code == 401


def test_session_cookie_is_long_lived_and_http_only(browser):
    response = sign_in(browser)
    cookie = response.headers["set-cookie"]
    assert "HttpOnly" in cookie and "SameSite=lax" in cookie and "Max-Age=34560000" in cookie
    me = browser.get("/_web/api/me")
    assert me.status_code == 200
    assert me.json()["username"] == "tester"
    assert "Max-Age=34560000" in me.headers["set-cookie"]  # renewed on every visit


def test_session_reaches_only_own_calendars(browser, client, calendar, other_user):
    owner, name = calendar
    other, _password = other_user
    client.post("/api/calendars", json={"owner": other, "calendar": "private"})
    sign_in(browser)

    me = browser.get("/_web/api/me").json()
    assert {item["calendar"] for item in me["calendars"]} >= {name}
    assert "private" not in {item["calendar"] for item in me["calendars"]}

    created = browser.post(f"/api/calendars/{owner}/{name}/events", json={"summary": "Web", "start": "2026-12-01T10:00", "duration": "PT1H"}, headers=WEB)
    assert created.status_code == 201, created.text
    uid = created.json()["event"]["uid"]
    assert browser.get(f"/api/calendars/{owner}/{name}/events").json()["total"] == 1
    patched = browser.patch(f"/api/calendars/{owner}/{name}/{uid}", json={"summary": "Renamed"},
                            headers={**WEB, "If-Match": created.json()["etag"]})
    assert patched.status_code == 200

    # Another user's calendar and the server-wide routes need the management key.
    assert browser.get(f"/api/calendars/{other}/private/events").status_code == 401
    assert browser.post(f"/api/calendars/{other}/private/events", json={"summary": "x", "start": "2026-12-01"}, headers=WEB).status_code == 401
    assert browser.get("/api/events").status_code == 401
    assert browser.get("/api/bootstrap").status_code == 401
    assert browser.get(f"/api/export?owner={owner}").status_code == 401


def test_changes_without_web_header_are_refused(browser, calendar):
    owner, name = calendar
    sign_in(browser)
    response = browser.post(f"/api/calendars/{owner}/{name}/events", json={"summary": "CSRF", "start": "2026-12-01"})
    assert response.status_code == 401
    assert browser.get(f"/api/calendars/{owner}/{name}/events").status_code == 200


def test_session_ends_when_password_changes(browser, server, other_user):
    name, password = other_user
    sign_in(browser, name, password)
    assert browser.get("/_web/api/me").status_code == 200
    # Re-saving the same password hash keeps the session.
    server.write_users(json.loads(server.USERS_JSON_FILE.read_text()))
    assert browser.get("/_web/api/me").status_code == 200
    users = json.loads(server.USERS_JSON_FILE.read_text())
    server.write_users({**users, name: "a-new-password-123"})
    assert browser.get("/_web/api/me").status_code == 401


def test_session_ends_when_user_is_deleted(browser, server, other_user):
    name, password = other_user
    sign_in(browser, name, password)
    users = json.loads(server.USERS_JSON_FILE.read_text())
    users.pop(name)
    server.write_users(users)
    assert browser.get("/_web/api/me").status_code == 401


def test_logout_ends_the_session(browser):
    sign_in(browser)
    token = browser.cookies.get("pocket_caldav_session")
    assert browser.post("/_web/api/logout", headers=WEB).status_code == 200
    browser.cookies.set("pocket_caldav_session", token)
    assert browser.get("/_web/api/me").status_code == 401


def test_restart_with_plaintext_env_password_keeps_sessions(browser, server):
    sign_in(browser)
    before = json.loads(server.USERS_JSON_FILE.read_text())["tester"]
    server.load_or_create_users()  # what a restart or the CLI does with CALDAV_USERS
    assert json.loads(server.USERS_JSON_FILE.read_text())["tester"] == before
    assert browser.get("/_web/api/me").status_code == 200


def test_repeated_failures_are_throttled(browser):
    for _ in range(5):
        assert browser.post("/_web/api/login", json={"username": "throttle-probe", "password": "x"}, headers=WEB).status_code == 401
    response = browser.post("/_web/api/login", json={"username": "throttle-probe", "password": "x"}, headers=WEB)
    assert response.status_code == 429
    assert int(response.headers["retry-after"]) >= 1


def test_web_calendar_create_and_update(browser, client):
    sign_in(browser)
    created = browser.post("/_web/api/calendars", json={"display_name": "Family Trips", "color": "#2da44e"}, headers=WEB)
    assert created.status_code == 201, created.text
    slug = created.json()["calendar"]
    assert slug.startswith("family-trips")
    assert browser.post("/_web/api/calendars", json={"display_name": "x", "color": "red"}, headers=WEB).status_code == 400
    updated = browser.patch(f"/_web/api/calendars/{slug}", json={"display_name": "Trips", "color": "#8250df"}, headers=WEB)
    assert updated.json() == {"calendar": slug, "display_name": "Trips", "color": "#8250df"}
    listed = {item["calendar"]: item for item in browser.get("/_web/api/me").json()["calendars"]}
    assert listed[slug]["color"] == "#8250df"
    assert listed[slug]["caldav_url"].endswith(f"/tester/{slug}/")
    assert browser.delete(f"/api/calendars/tester/{slug}", headers=WEB).status_code == 200


def test_management_key_still_works_everywhere(client, calendar):
    owner, name = calendar
    assert client.get(f"/api/calendars/{owner}/{name}/events").status_code == 200
    assert client.get("/api/bootstrap").status_code == 200
