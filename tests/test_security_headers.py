"""The response headers every route class carries, and the sign-in pages' anti-framing policy.

Three claims, each proven over the real composed app:
- **HSTS on every response**, but only when the deployment's public URL is https. A loopback http
  deployment (local development) must not send it, or the browser would pin `localhost` to https.
- **Every HTML page** (the OAuth sign-in, the admin sign-in and console, the landing pages) carries a
  CSP with `frame-ancestors 'none'`, `X-Frame-Options`, `nosniff` and a `Referrer-Policy`, so none of
  them can be framed by a page someone else wrote.
- **The CSP still lets the pages run**: every inline script and inline handler core renders is
  covered by a hash in `script-src`, so a new inline script without a hash fails here rather than
  silently doing nothing in a browser.

- **Every response asks crawlers not to index it** (`X-Robots-Tag`), and `/robots.txt` is reachable
  without a token and disallows everything, so a deployment stays out of search and AI-crawler indexes
  unless the operator sets `AGAMI_SEARCH_INDEXING`, which drops the header and opens the pages.

Also: a route that set its own, stricter CSP keeps it, and the admin sign-in shows no password form
when a password could never sign the admin in.
"""

from __future__ import annotations

import base64
import hashlib
import re
import secrets
import sys
from pathlib import Path

import pytest

pytest.importorskip("starlette")
pytest.importorskip("mcp")
pytest.importorskip("jwt")
pytest.importorskip("argon2")

PKG_SRC = Path(__file__).resolve().parent.parent / "packages" / "agami-core" / "src"
if str(PKG_SRC) not in sys.path:
    sys.path.insert(0, str(PKG_SRC))

import admin  # noqa: E402
import mcp_http  # noqa: E402
import security_headers  # noqa: E402
import user_store  # noqa: E402
from starlette.applications import Starlette  # noqa: E402
from starlette.middleware import Middleware  # noqa: E402
from starlette.responses import HTMLResponse, JSONResponse  # noqa: E402
from starlette.routing import Route  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402
from store import Store  # noqa: E402

BASE = "https://your-host.example.com"
LOCAL = "http://localhost:8000"
# Generated per run, so no credential is written into the source.
SECRET = secrets.token_urlsafe(32)
ADMIN_USER = "headers-admin"
ADMIN_PW = secrets.token_urlsafe(16)

# One request per route class core serves: the landing page, both sign-in pages, a discovery
# document, a static asset, the OAuth registration endpoint and the bearer-gated MCP endpoint.
ROUTE_CLASSES = [
    ("GET", "/"),
    ("GET", "/oauth/authorize"),
    ("GET", "/admin/login"),
    ("GET", "/.well-known/oauth-authorization-server"),
    ("GET", "/static/logo_h.svg"),
    ("POST", "/oauth/register"),
    ("POST", "/mcp"),
]

# The pages a person signs in on or administers from: the ones that must never be framable.
HTML_PAGES = ["/", "/oauth/authorize", "/admin/login", "/claim"]


def _env(tmp_path, monkeypatch, base: str, *, admin_password: str | None = ADMIN_PW) -> str:
    db_url = "sqlite://" + str(tmp_path / "headers.db")
    monkeypatch.setenv("PUBLIC_BASE_URL", base)
    monkeypatch.setenv("AGAMI_DB_URL", db_url)
    monkeypatch.setenv("AGAMI_SIGNING_SECRET", SECRET)
    monkeypatch.setenv("AGAMI_ADMIN_USERNAME", ADMIN_USER)
    monkeypatch.delenv("AGAMI_SEARCH_INDEXING", raising=False)
    if admin_password is None:
        monkeypatch.delenv("AGAMI_ADMIN_PASSWORD", raising=False)
    else:
        monkeypatch.setenv("AGAMI_ADMIN_PASSWORD", admin_password)
    for var in ("AGAMI_OIDC_GOOGLE_CLIENT_ID", "AGAMI_OIDC_GOOGLE_CLIENT_SECRET"):
        monkeypatch.delenv(var, raising=False)
    s = Store.connect(db_url)
    s.run_migrations()
    user_store.seed_admin_from_env(s)
    s.close()
    return db_url


def _send(client: TestClient, method: str, path: str):
    if method == "POST" and path == "/oauth/register":
        return client.post(
            path, json={"redirect_uris": ["https://claude.ai/api/mcp/auth_callback"]}
        )
    return client.request(method, path, follow_redirects=False)


@pytest.fixture
def https_client(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch, BASE)
    return TestClient(mcp_http.build_app(), base_url=BASE)


# --- HSTS ------------------------------------------------------------------------------------------


@pytest.mark.parametrize("method,path", ROUTE_CLASSES)
def test_every_route_class_sends_hsts_on_an_https_deployment(https_client, method, path):
    r = _send(https_client, method, path)
    assert r.headers.get("strict-transport-security") == "max-age=31536000"


@pytest.mark.parametrize("method,path", ROUTE_CLASSES)
def test_a_loopback_http_deployment_sends_no_hsts(tmp_path, monkeypatch, method, path):
    _env(tmp_path, monkeypatch, LOCAL)
    client = TestClient(mcp_http.build_app(), base_url=LOCAL)
    r = _send(client, method, path)
    assert "strict-transport-security" not in r.headers
    # The other headers do not depend on the scheme.
    assert r.headers.get("x-content-type-options") == "nosniff"


def test_hsts_never_claims_subdomains_or_preload():
    # A self-hosted server cannot know what else lives under its hostname, so it must not pin it.
    assert "includesubdomains" not in security_headers.HSTS.lower()
    assert "preload" not in security_headers.HSTS.lower()


# --- the sign-in and admin pages -------------------------------------------------------------------


@pytest.mark.parametrize("path", HTML_PAGES)
def test_every_sign_in_and_landing_page_refuses_to_be_framed(https_client, path):
    r = https_client.get(path)
    assert r.headers["content-type"].startswith("text/html")
    csp = r.headers["content-security-policy"]
    assert "frame-ancestors 'none'" in csp
    assert r.headers["x-frame-options"] == "DENY"
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["referrer-policy"] == "strict-origin-when-cross-origin"


def test_the_admin_console_refuses_to_be_framed(https_client):
    # A signed admin session stands in for the sign-in form; the form itself is covered in test_admin.
    https_client.cookies.set("agami_admin_session", admin.issue_session(ADMIN_USER), path="/admin")
    page = https_client.get("/admin/model", follow_redirects=False)
    assert page.status_code == 200
    assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
    assert page.headers["x-frame-options"] == "DENY"


def test_the_mcp_landing_for_a_browser_refuses_to_be_framed(https_client):
    r = https_client.post("/mcp", headers={"accept": "text/html"})
    assert r.status_code == 401
    assert "frame-ancestors 'none'" in r.headers["content-security-policy"]


def test_a_json_response_gets_nosniff_but_no_page_policy(https_client):
    r = https_client.get("/.well-known/oauth-authorization-server")
    assert r.headers["x-content-type-options"] == "nosniff"
    assert "content-security-policy" not in r.headers


# --- crawlers ---------------------------------------------------------------------------------------


@pytest.mark.parametrize("method,path", ROUTE_CLASSES)
def test_every_route_class_asks_crawlers_not_to_index_it(https_client, method, path):
    r = _send(https_client, method, path)
    assert r.headers["x-robots-tag"] == security_headers.ROBOTS
    assert "noindex" in r.headers["x-robots-tag"]


def test_the_browser_landing_for_the_mcp_endpoint_is_not_indexed(https_client):
    r = https_client.get("/mcp", headers={"Accept": "text/html"})
    assert r.status_code == 401
    assert "noindex" in r.headers["x-robots-tag"]


def test_robots_txt_is_public_and_disallows_everything(https_client):
    # A 4xx here would read to a crawler as "no restrictions" (RFC 9309), so it must answer 200.
    r = https_client.get("/robots.txt")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/plain")
    assert r.text.splitlines() == ["User-agent: *", "Disallow: /"]


@pytest.fixture
def indexable_client(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch, BASE)
    monkeypatch.setenv("AGAMI_SEARCH_INDEXING", "true")
    return TestClient(mcp_http.build_app(), base_url=BASE)


@pytest.mark.parametrize("method,path", ROUTE_CLASSES)
def test_an_indexable_deployment_sends_no_robots_header(indexable_client, method, path):
    r = _send(indexable_client, method, path)
    assert "x-robots-tag" not in r.headers
    # Opting in to indexing relaxes nothing else.
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["strict-transport-security"] == security_headers.HSTS


def test_an_indexable_deployment_opens_its_pages_but_not_its_endpoints(indexable_client):
    r = indexable_client.get("/robots.txt")
    assert r.status_code == 200
    lines = r.text.splitlines()
    assert lines[0] == "User-agent: *"
    assert "Disallow: /" not in lines
    assert {"Disallow: /mcp", "Disallow: /oauth/", "Disallow: /admin"} <= set(lines)


@pytest.mark.parametrize("value", ["1", "true", "YES", " on "])
def test_search_indexing_accepts_the_usual_truthy_spellings(monkeypatch, value):
    monkeypatch.setenv("AGAMI_SEARCH_INDEXING", value)
    assert mcp_http.search_indexing_allowed() is True


@pytest.mark.parametrize("value", [None, "", "0", "false", "no", "off", "public"])
def test_search_indexing_is_off_unless_clearly_turned_on(monkeypatch, value):
    if value is None:
        monkeypatch.delenv("AGAMI_SEARCH_INDEXING", raising=False)
    else:
        monkeypatch.setenv("AGAMI_SEARCH_INDEXING", value)
    assert mcp_http.search_indexing_allowed() is False


def test_the_layer_alone_defaults_to_not_indexable():
    layer = security_headers.SecurityHeaders(None, https=False)
    assert (b"x-robots-tag", security_headers.ROBOTS.encode()) in layer._with_defaults([])
    open_layer = security_headers.SecurityHeaders(None, https=False, indexable=True)
    assert all(name != b"x-robots-tag" for name, _ in open_layer._with_defaults([]))


def test_the_page_policy_keeps_scripts_strict_and_leaves_form_targets_open():
    script_src = _directive(security_headers.PAGE_CSP, "script-src")
    assert "'unsafe-inline'" not in script_src and "*" not in script_src
    # The OAuth sign-in POST answers with a redirect to the connecting client's callback, and
    # browsers apply `form-action` to that redirect: restricting it would break every sign-in.
    assert "form-action" not in security_headers.PAGE_CSP
    for directive in ("default-src 'self'", "base-uri 'none'", "object-src 'none'"):
        assert directive in security_headers.PAGE_CSP


def _directive(csp: str, name: str) -> str:
    return next(d.strip() for d in csp.split(";") if d.strip().startswith(name + " "))


def _sha256(text: str) -> str:
    return "'sha256-" + base64.b64encode(hashlib.sha256(text.encode()).digest()).decode() + "'"


def _assert_inline_code_is_allowed(html: str, csp: str) -> int:
    script_src = _directive(csp, "script-src")
    scripts = re.findall(r"<script>(.*?)</script>", html, flags=re.S)
    handlers = re.findall(r'\son[a-z]+="([^"]*)"', html)
    for body in scripts + handlers:
        assert _sha256(body) in script_src, f"inline code has no hash in script-src: {body[:60]}"
    if handlers:
        assert "'unsafe-hashes'" in script_src
    return len(scripts) + len(handlers)


@pytest.mark.parametrize("path", HTML_PAGES)
def test_every_inline_script_on_a_served_page_is_allowed_by_its_policy(https_client, path):
    r = https_client.get(path)
    assert _assert_inline_code_is_allowed(r.text, r.headers["content-security-policy"]) > 0


def test_the_datasource_picker_handler_is_allowed_by_the_policy():
    # The admin model picker auto-submits through an inline handler, the one core renders.
    html = admin.datasource_picker_html("SALES_DATA", ["SALES_DATA", "MARKETING"])
    assert "onchange=" in html
    _assert_inline_code_is_allowed(html, security_headers.PAGE_CSP)


# --- an existing policy wins -----------------------------------------------------------------------


def _wrapped(response_factory, *, https: bool = True) -> TestClient:
    app = Starlette(
        routes=[Route("/", lambda request: response_factory())],
        middleware=[Middleware(security_headers.SecurityHeaders, https=https)],
    )
    return TestClient(app, base_url=BASE)


def test_a_route_with_its_own_policy_keeps_it_untouched():
    strict = "default-src 'none'; frame-ancestors 'none'"
    client = _wrapped(
        lambda: HTMLResponse(
            "<p>hi</p>",
            headers={"content-security-policy": strict, "referrer-policy": "no-referrer"},
        )
    )
    r = client.get("/")
    assert r.headers["content-security-policy"] == strict
    assert r.headers["referrer-policy"] == "no-referrer"
    # Not appended a second time either: one header, one value.
    assert r.headers.get_list("content-security-policy") == [strict]
    assert r.headers["strict-transport-security"] == "max-age=31536000"


def test_the_layer_adds_each_header_once():
    client = _wrapped(lambda: JSONResponse({"ok": True}))
    r = client.get("/")
    for name in ("strict-transport-security", "x-content-type-options", "referrer-policy"):
        assert len(r.headers.get_list(name)) == 1


# --- the admin sign-in's password form -------------------------------------------------------------


def _configure_google(monkeypatch):
    monkeypatch.setenv("AGAMI_OIDC_GOOGLE_CLIENT_ID", "test-client-id")
    monkeypatch.setenv("AGAMI_OIDC_GOOGLE_CLIENT_SECRET", secrets.token_urlsafe(16))


def test_admin_login_shows_the_password_form_on_a_password_deployment(https_client):
    assert 'name="password"' in https_client.get("/admin/login").text


def test_admin_login_hides_the_password_form_when_a_password_cannot_sign_the_admin_in(
    tmp_path, monkeypatch
):
    # A provider deployment whose admin was seeded with no password: the form could only ever fail.
    db_url = _env(tmp_path, monkeypatch, BASE, admin_password=None)
    _configure_google(monkeypatch)
    monkeypatch.setenv("AGAMI_ADMIN_PROVIDER", "google")
    s = Store.connect(db_url)
    user_store.create_user(
        s, username=ADMIN_USER, password=None, email=ADMIN_USER, oidc_provider="google"
    )
    s.close()
    html = TestClient(mcp_http.build_app(), base_url=BASE).get("/admin/login").text
    assert 'name="password"' not in html
    assert "Continue with Google" in html


def test_admin_login_keeps_the_password_form_for_an_admin_who_has_one(tmp_path, monkeypatch):
    # A provider deployment whose admin also holds a password keeps it as the way in when the
    # provider is unavailable: the admin's password is accepted here even with a provider set.
    _env(tmp_path, monkeypatch, BASE)
    _configure_google(monkeypatch)
    html = TestClient(mcp_http.build_app(), base_url=BASE).get("/admin/login").text
    assert 'name="password"' in html


def test_admin_login_without_any_way_in_says_so_instead_of_a_blank_card():
    html = admin.admin_login_body_html(provider=None, password=False)
    assert 'name="password"' not in html
    assert "Password sign-in is off" in html


def test_the_password_check_opens_no_connection_without_an_admin(monkeypatch):
    # With a provider configured but no admin username there is nothing to look up, so the check
    # must answer before opening the datastore rather than open it and return without closing it.
    _configure_google(monkeypatch)
    monkeypatch.delenv("AGAMI_ADMIN_USERNAME", raising=False)
    opened = []
    monkeypatch.setattr(admin, "_open_store", lambda: opened.append(1))
    assert admin._admin_password_enabled() is False
    assert opened == []


def test_the_password_check_closes_the_connection_it_opens(monkeypatch):
    _configure_google(monkeypatch)
    monkeypatch.setenv("AGAMI_ADMIN_USERNAME", ADMIN_USER)

    class FakeStore:
        closed = 0

        def close(self):
            FakeStore.closed += 1

    monkeypatch.setattr(admin, "_open_store", FakeStore)
    monkeypatch.setattr(user_store, "get_user", lambda store, name: {"password_hash": "h"})
    assert admin._admin_password_enabled() is True
    assert FakeStore.closed == 1


# --- an unhandled error still carries the headers --------------------------------------------------


def test_create_app_is_still_a_starlette_app_with_its_router_and_lifespan(tmp_path, monkeypatch):
    # The hosted product mounts core's app and re-hosts its lifespan through `app.router`.
    _env(tmp_path, monkeypatch, BASE)
    app = mcp_http.build_app()
    assert isinstance(app, Starlette)
    assert app.router.lifespan_context is not None
    assert any(getattr(r, "path", None) == "/oauth/authorize" for r in app.routes)


def test_a_route_that_raises_answers_a_500_that_still_carries_the_headers(tmp_path, monkeypatch):
    # Starlette puts its ServerErrorMiddleware outside every entry in `middleware`, so a layer
    # listed there never sees the 500 it sends. The layer must wrap the whole app.
    _env(tmp_path, monkeypatch, BASE)

    async def boom(request):
        raise RuntimeError("boom")

    app = mcp_http.build_app()
    app.router.routes.insert(0, Route("/", boom, methods=["GET"]))
    with TestClient(app, base_url=BASE, raise_server_exceptions=False) as client:
        r = client.get("/")
    assert r.status_code == 500
    assert r.headers["strict-transport-security"] == "max-age=31536000"
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["referrer-policy"] == "strict-origin-when-cross-origin"


# --- HEAD and content-type spellings ---------------------------------------------------------------


@pytest.mark.parametrize("path", ["/oauth/authorize", "/admin/login", "/"])
def test_a_head_request_is_refused_framing_whatever_it_answers(https_client, path):
    # HEAD on /oauth/authorize is answered like the POST, with a JSON error, not the page: a layer
    # that framed only HTML left it with no policy at all.
    r = https_client.head(path, follow_redirects=False)
    assert "frame-ancestors 'none'" in r.headers["content-security-policy"]
    assert r.headers["x-frame-options"] == "DENY"
    assert r.headers["strict-transport-security"] == "max-age=31536000"


def test_a_head_response_keeps_a_policy_the_route_set():
    strict = "default-src 'none'"
    client = _wrapped(lambda: JSONResponse({}, headers={"content-security-policy": strict}))
    r = client.head("/")
    assert r.headers.get_list("content-security-policy") == [strict]
    assert r.headers["x-frame-options"] == "DENY"


def test_a_head_on_json_gets_only_the_anti_framing_policy():
    r = _wrapped(lambda: JSONResponse({"ok": True})).head("/")
    assert r.headers["content-security-policy"] == "frame-ancestors 'none'"


@pytest.mark.parametrize(
    "content_type",
    [
        "text/html",
        "text/html; charset=utf-8",
        "Text/HTML;charset=UTF-8",
        "TEXT/HTML",
        " text/html ",
    ],
)
def test_html_is_recognised_however_its_content_type_is_spelled(content_type):
    from starlette.responses import Response

    client = _wrapped(lambda: Response("<p>hi</p>", headers={"content-type": content_type}))
    r = client.get("/")
    assert r.headers["content-security-policy"] == security_headers.PAGE_CSP
    assert r.headers["x-frame-options"] == "DENY"


def test_a_type_that_merely_starts_like_html_is_not_a_page():
    from starlette.responses import Response

    client = _wrapped(lambda: Response("x", headers={"content-type": "text/htmlish"}))
    assert "content-security-policy" not in client.get("/").headers
