"""Login through an OpenID Connect provider such as Authentik, beside Coose's own passwords."""

from __future__ import annotations

import logging

from authlib.common.errors import AuthlibBaseError
from authlib.integrations.starlette_client import OAuth
from fastapi import Request
from joserfc.errors import JoseError

from ..config import Config

try:  # the one Authlib picks, so its errors are the ones caught here
    import httpx2 as httpx
except ImportError:
    import httpx

log = logging.getLogger(__name__)

CALLBACK_PATH = "/login/oidc/callback"


class SSOError(Exception):
    """The provider couldn't be reached, or its answer can't be trusted."""


class SSO:
    def __init__(self, config: Config, client_secret: str, transport: httpx.AsyncBaseTransport | None = None):
        # A fixed address: behind the tunnel, the request's own host and scheme aren't the public ones.
        self.redirect_uri = config.public_url + CALLBACK_PATH
        self.button = config.oidc_button
        client_kwargs: dict = {"scope": "openid profile", "code_challenge_method": "S256", "timeout": 10}
        if transport is not None:
            client_kwargs["transport"] = transport
        self._client = OAuth().register(
            "coose",
            client_id=config.oidc_client_id,
            client_secret=client_secret,
            server_metadata_url=config.oidc_issuer.rstrip("/") + "/.well-known/openid-configuration",
            client_kwargs=client_kwargs,
        )

    async def start(self, request: Request):
        """Send the player to the provider's login page."""
        try:
            return await self._client.authorize_redirect(request, self.redirect_uri)
        except (httpx.HTTPError, AuthlibBaseError, ValueError) as e:
            raise SSOError(f"can't reach the login provider: {e!r}") from e

    async def finish(self, request: Request) -> tuple[str, str, str]:
        """Check the provider's answer. Returns (issuer, subject, username)."""
        try:
            # Checks state, PKCE, and the ID token's signature, issuer, audience, nonce and expiry.
            token = await self._client.authorize_access_token(request)
        except (httpx.HTTPError, AuthlibBaseError, JoseError, ValueError) as e:
            raise SSOError(f"login refused: {e!r}") from e
        claims = token.get("userinfo") or {}
        issuer, subject = claims.get("iss"), claims.get("sub")
        if not issuer or not subject:
            raise SSOError("the provider sent no usable ID token")
        return str(issuer), str(subject), str(claims.get("preferred_username") or "")


def from_config(config: Config, transport: httpx.AsyncBaseTransport | None = None) -> SSO | None:
    """The configured provider, or None when only passwords are in use."""
    if not config.oidc_issuer:
        return None
    secret = config.oidc_client_secret()
    if not secret:
        log.warning("[login] is set up in coose.toml but %s is empty, so only passwords work.",
                    config.oidc_client_secret_env)
        return None
    return SSO(config, secret, transport)
