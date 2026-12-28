"""Login through an OpenID Connect provider, against a fake one that signs real tokens."""

import time
from dataclasses import replace
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient
from joserfc import jwt
from joserfc.jwk import RSAKey
from typer.testing import CliRunner

from coose import accounts
from coose.cli import app as cli
from coose.config import Config
from coose.web.app import create_app
from coose.web.sso import httpx

ISSUER = "https://auth.test/o/coose/"
PUBLIC = "https://coose.test"


class Provider:
    def __init__(self):
        self.key = self.signing_key = RSAKey.generate_key(2048, {"kid": "k1"})
        self.claims: dict = {}
        self.down = False
        self.token_requests: list[dict] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("down")
        if request.url.path.endswith("/openid-configuration"):
            return httpx.Response(200, json={
                "issuer": ISSUER, "authorization_endpoint": "https://auth.test/authorize",
                "token_endpoint": "https://auth.test/token", "jwks_uri": "https://auth.test/jwks",
                "id_token_signing_alg_values_supported": ["RS256"]})
        if request.url.path == "/jwks":
            return httpx.Response(200, json={"keys": [self.key.as_dict(private=False)]})
        self.token_requests.append(parse_qs(request.content.decode()))
        token = jwt.encode({"alg": "RS256", "kid": "k1"}, self.claims, self.signing_key)
        return httpx.Response(200, json={"access_token": "a", "token_type": "Bearer", "id_token": token})


@pytest.fixture
def provider():
    return Provider()


@pytest.fixture
def client(config, conn, provider, monkeypatch):
    monkeypatch.setenv("COOSE_OIDC_CLIENT_SECRET", "s3cret")
    accounts.create_account(conn, "Mara", "correct horse")
    cfg = replace(config, oidc_issuer=ISSUER, oidc_client_id="coose", public_url=PUBLIC, oidc_button="Log in with Test")
    return TestClient(create_app(cfg, secret_key="test", sso_transport=httpx.MockTransport(provider)))


def sign_in(client, provider, name="mara", sub="sub-1", state=None, **claims):
    r = client.get("/login/oidc", follow_redirects=False)
    q = {k: v[0] for k, v in parse_qs(urlparse(r.headers["location"]).query).items()}
    assert q["redirect_uri"] == PUBLIC + "/login/oidc/callback" and q["code_challenge_method"] == "S256"
    now = int(time.time())
    provider.claims = {"iss": ISSUER, "aud": "coose", "sub": sub, "nonce": q["nonce"], "iat": now, "exp": now + 300,
                       "preferred_username": name, **claims}
    return client.get("/login/oidc/callback", params={"code": "c", "state": state or q["state"]}, follow_redirects=False)


def logged_in(client):
    return client.get("/", follow_redirects=False).headers.get("location") != "/login"


def test_login_uses_the_account_with_the_same_name(client, provider):
    assert "Log in with Test" in client.get("/login").text
    r = sign_in(client, provider)
    assert r.status_code == 303 and r.headers["location"] == "/"
    assert "Mara" in client.get("/").text
    assert provider.token_requests[0]["code_verifier"]


def test_no_account_is_created(client, provider, conn):
    r = sign_in(client, provider, name="stranger")
    assert r.status_code == 403 and "Coose account yet" in r.text
    assert not logged_in(client) and accounts.list_accounts(conn) == ["Mara"]


def test_known_by_subject_not_name_after_the_first_login(client, provider):
    sign_in(client, provider)
    client.post("/logout")
    assert sign_in(client, provider, name="mara", sub="someone-else").status_code == 403
    assert not logged_in(client)
    assert sign_in(client, provider, name="renamed").status_code == 303


@pytest.mark.parametrize("bad", [
    {"aud": "other-app"}, {"iss": "https://evil.test/"}, {"nonce": "replayed"}, {"exp": 1000}, {"state": "forged"},
])
def test_bad_answers_are_refused(client, provider, conn, bad):
    r = sign_in(client, provider, **bad)
    assert r.status_code == 401 and not logged_in(client)
    assert accounts.sso_links(conn) == {}


def test_wrong_signature_is_refused(client, provider):
    provider.signing_key = RSAKey.generate_key(2048, {"kid": "k1"})
    assert sign_in(client, provider).status_code == 401 and not logged_in(client)


def test_provider_down_leaves_passwords_working(client, provider):
    provider.down = True
    r = client.get("/login/oidc", follow_redirects=False)
    assert r.status_code == 502 and "Coose password" in r.text
    client.post("/login", data={"username": "Mara", "password": "correct horse"})
    assert logged_in(client)


def test_cancelled_at_the_provider(client):
    r = client.get("/login/oidc/callback", params={"error": "access_denied"}, follow_redirects=False)
    assert r.status_code == 401 and not logged_in(client)


def test_owner_links_different_names(conn):
    accounts.create_account(conn, "nick", "password1")
    accounts.create_account(conn, "ray", "password1")
    accounts.link_sso(conn, "nick", "ray")
    # The owner's choice wins over the account that happens to be called ray
    assert accounts.authenticate_sso(conn, ISSUER, "s1", "Ray") == "nick"
    # nick is taken, so the provider's own "nick" can't claim it
    assert accounts.authenticate_sso(conn, ISSUER, "s2", "nick") is None
    with pytest.raises(accounts.AccountError):
        accounts.link_sso(conn, "ray", "RAY")
    assert accounts.sso_links(conn) == {"nick": "ray"}


def test_removing_an_account_removes_its_link(conn):
    accounts.create_account(conn, "nick", "password1")
    accounts.authenticate_sso(conn, ISSUER, "s1", "nick")
    accounts.delete_account(conn, "nick")
    assert accounts.sso_links(conn) == {}
    assert accounts.authenticate_sso(conn, ISSUER, "s1", "nick") is None


def test_link_commands(config, conn):
    accounts.create_account(conn, "nick", "password1")
    run = lambda *a: CliRunner().invoke(cli, ["-c", str(config.data_dir.parent / "coose.toml"), "account", *a])
    assert run("link", "nick", "ray").exit_code == 0
    assert "nick (login provider: ray)" in run("list").output
    assert run("link", "nobody", "x").exit_code != 0
    assert run("unlink", "nick").exit_code == 0
    assert run("list").output.strip() == "nick"


def test_off_by_default_and_incomplete_settings(config, conn, tmp_path, monkeypatch):
    plain = TestClient(create_app(config, secret_key="test"))
    assert "/login/oidc" not in plain.get("/login").text and plain.get("/login/oidc").status_code == 404
    toml = tmp_path / "login.toml"
    toml.write_text(f'[login]\nissuer = "{ISSUER}"\n', encoding="utf-8")
    with pytest.raises(ValueError, match="client_id, public_url"):
        Config.load(toml)
    toml.write_text(f'[login]\nissuer = "{ISSUER}"\nclient_id = "c"\npublic_url = "{PUBLIC}/"\n', encoding="utf-8")
    monkeypatch.delenv("COOSE_OIDC_CLIENT_SECRET", raising=False)
    cfg = Config.load(toml)
    assert cfg.public_url == PUBLIC
    assert "/login/oidc" not in TestClient(create_app(cfg, secret_key="test")).get("/login").text
