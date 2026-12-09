#!/usr/bin/env python3
"""Verify GitHub Actions placement identities without third-party dependencies."""

import base64
import hashlib
import hmac
import json
import math
import re
import threading
import time
import urllib.request

ISSUER = "https://token.actions.githubusercontent.com"
JWKS_URL = ISSUER + "/.well-known/jwks"
# No audience is built in: each deployment names its own in config.json `router_oidc.audience`
# (ci_runtime_config.router_audience), so a token minted for one server is refused by every other.
# The repositories whose Actions jobs may ask for placement: config.json `repositories` (ci_runtime_config.py). None
# is built in: a verifier that is given no repositories accepts no token.
REPOSITORIES = ()
_SHA256_DIGEST_INFO = bytes.fromhex("3031300d060960864801650304020105000420")


class InvalidOIDC(ValueError):
    """The bearer token cannot authenticate a placement request."""


def _decode(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", value):
        raise InvalidOIDC("Invalid token encoding")
    try:
        decoded = base64.b64decode(
            value + "=" * (-len(value) % 4), altchars=b"-_", validate=True
        )
    except ValueError:
        raise InvalidOIDC("Invalid token encoding") from None
    if base64.urlsafe_b64encode(decoded).rstrip(b"=").decode() != value:
        raise InvalidOIDC("Invalid token encoding")
    return decoded


def _object(data):
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError("Duplicate JSON key")
            result[key] = value
        return result

    def invalid_constant(_value):
        raise ValueError("Invalid JSON number")

    try:
        value = json.loads(data, object_pairs_hook=pairs, parse_constant=invalid_constant)
    except (ValueError, UnicodeError, RecursionError):
        raise InvalidOIDC("Invalid token document") from None
    if not isinstance(value, dict):
        raise InvalidOIDC("Invalid token document")
    return value


def _timestamp(value):
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def _rsa_key(value):
    if (
        not isinstance(value, dict)
        or value.get("kty") != "RSA"
        or value.get("alg", "RS256") != "RS256"
        or value.get("use", "sig") != "sig"
        or (
            "key_ops" in value
            and (not isinstance(value["key_ops"], list) or "verify" not in value["key_ops"])
        )
    ):
        raise InvalidOIDC("Invalid signing key")
    modulus, exponent = _decode(value.get("n")), _decode(value.get("e"))
    n, e = int.from_bytes(modulus, "big"), int.from_bytes(exponent, "big")
    if (
        not 2048 <= n.bit_length() <= 8192
        or modulus[0] == 0
        or exponent[0] == 0
        or n % 2 != 1
        or e < 3
        or e % 2 != 1
        or e >= n
    ):
        raise InvalidOIDC("Invalid signing key")
    return n, e


def _claim_id(value):
    """GitHub's numeric id claim (a decimal string) in canonical form, or None when it is not one."""
    if type(value) is int and value > 0:
        return str(value)
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,20}", value) and value.lstrip("0"):
        return value.lstrip("0")
    return None


def _verify_signature(signing_input, signature, key):
    n, e = key
    size = (n.bit_length() + 7) // 8
    if len(signature) != size or int.from_bytes(signature, "big") >= n:
        raise InvalidOIDC("Invalid token signature")
    # RSASSA-PKCS1-v1_5 requires the entire encoded message, including at least
    # eight FF bytes and the exact SHA-256 DigestInfo. Never accept a prefix.
    digest_info = _SHA256_DIGEST_INFO + hashlib.sha256(signing_input).digest()
    expected = (
        b"\x00\x01" + b"\xff" * (size - len(digest_info) - 3) + b"\x00" + digest_info
    )
    actual = pow(int.from_bytes(signature, "big"), e, n).to_bytes(size, "big")
    if not hmac.compare_digest(actual, expected):
        raise InvalidOIDC("Invalid token signature")


class GitHubOIDC:
    """Authenticate the listed repositories' Actions JWTs with cached GitHub public keys.

    Only the fixed issuer's JWKS endpoint is requested. Token-supplied key URLs
    are never followed, and no bearer token is sent to the key endpoint.

    `audience` is the deployment's own (config.json `router_oidc.audience`); without one every token is refused.
    `identities` maps a listed repository to its configured `repository_id` and optional `repository_owner_id`
    (ci_runtime_config.repository_identities, decimal strings): a token for that repository must carry the same ids,
    so a repository deleted and re-created under the same name by someone else is refused. A listed
    repository without a `repository_id` is still accepted by name, for configs written before the ids existed,
    and `warn(repository)` is called once for it, after the first token that passes every other check.
    """

    def __init__(
        self, opener=urllib.request.urlopen, now=time.time, cache_ttl=3600,
        refresh_cooldown=60, jwks_url=JWKS_URL, repositories=REPOSITORIES,
        audience=None, identities=None, warn=None,
    ):
        self.opener, self.now, self.cache_ttl = opener, now, cache_ttl
        self.repositories = tuple(repositories)  # fixed by configuration, never by a token
        # Fixed by configuration, never by a token. None or empty: every token is refused.
        self.audience = audience if isinstance(audience, str) and audience else None
        self.identities = {name: dict(value) for name, value in (identities or {}).items()}
        self.warn = warn
        self.warned = set()  # repositories already reported as checked by name only
        self.jwks_url = jwks_url  # fixed by configuration, never by a token
        self.refresh_cooldown = refresh_cooldown
        self.keys = {}
        self.expires_at = 0
        self.last_unknown_refresh = None
        self.refreshing = False
        self.lock = threading.Lock()

    def _refresh(self):
        request = urllib.request.Request(
            self.jwks_url, headers={"Accept": "application/json"}
        )
        try:
            with self.opener(request, timeout=10) as response:
                data = response.read(1024 * 1024 + 1)
            if len(data) > 1024 * 1024:
                raise InvalidOIDC("Signing key document too large")
            document = _object(data)
            values = document.get("keys")
            if not isinstance(values, list) or not values or len(values) > 100:
                raise InvalidOIDC("Invalid signing keys")
            keys = {}
            for value in values:
                kid = value.get("kid") if isinstance(value, dict) else None
                if not isinstance(kid, str) or not kid or kid in keys:
                    raise InvalidOIDC("Invalid signing key identity")
                keys[kid] = _rsa_key(value)
        except Exception:  # noqa: BLE001 - authentication fails closed, without provider details
            raise InvalidOIDC("Unable to load signing keys") from None
        return keys

    def _key(self, kid):
        with self.lock:
            now = self.now()
            key = self.keys.get(kid)
            stale = not self.keys or now >= self.expires_at
            if not stale and key is not None:
                return key
            if self.refreshing:
                raise InvalidOIDC("Signing keys are refreshing")
            if not stale:
                if (
                    self.last_unknown_refresh is not None
                    and now < self.last_unknown_refresh + self.refresh_cooldown
                ):
                    raise InvalidOIDC("Unknown signing key")
                # Count attempts, including failed requests. Initial/stale loads
                # do not consume this allowance, so a new key can rotate soon
                # after warmup without enabling arbitrary-kid request storms.
                self.last_unknown_refresh = now
            self.refreshing = True

        # Keep only the short state transitions under the lock. Cached known
        # keys stay usable while an unknown kid's fetch is slow or unavailable.
        try:
            keys = self._refresh()
        except InvalidOIDC:
            with self.lock:
                self.refreshing = False
            raise
        with self.lock:
            self.keys = keys
            self.expires_at = self.now() + self.cache_ttl
            self.refreshing = False
            key = keys.get(kid)
        if key is None:
            raise InvalidOIDC("Unknown signing key")
        return key

    def verify(self, authorization):
        """Return verified claims or raise InvalidOIDC; never include token data in errors."""
        if not isinstance(authorization, str) or len(authorization) > 128 * 1024:
            raise InvalidOIDC("Missing bearer token")
        parts = authorization.split()
        if len(parts) != 2 or parts[0].lower() != "bearer":
            raise InvalidOIDC("Missing bearer token")
        segments = parts[1].split(".")
        if len(segments) != 3:
            raise InvalidOIDC("Invalid token encoding")
        header, claims = _object(_decode(segments[0])), _object(_decode(segments[1]))
        kid = header.get("kid")
        if (
            header.get("alg") != "RS256"
            or "crit" in header
            or header.get("b64", True) is not True
            or not isinstance(kid, str)
            or not kid
        ):
            raise InvalidOIDC("Invalid token signing algorithm or key")
        expected = self.audience
        if expected is None:
            raise InvalidOIDC("No audience is configured")
        audience = claims.get("aud")
        valid_audience = audience == expected or (
            isinstance(audience, list)
            and all(isinstance(value, str) for value in audience)
            and expected in audience
        )
        if (
            claims.get("iss") != ISSUER
            or not isinstance(claims.get("repository"), str)
            or claims["repository"] not in self.repositories
            or not valid_audience
        ):
            raise InvalidOIDC("Invalid token identity")
        identity = self.identities.get(claims["repository"]) or {}
        if identity.get("repository_id") is not None:
            owner = identity.get("repository_owner_id")
            if (
                _claim_id(claims.get("repository_id")) != identity["repository_id"]
                or (owner is not None and _claim_id(claims.get("repository_owner_id")) != owner)
            ):
                raise InvalidOIDC("Invalid token identity")
        now = self.now()
        if (
            not _timestamp(claims.get("exp"))
            or not _timestamp(claims.get("nbf"))
            or claims["exp"] <= now
            or claims["nbf"] > now
        ):
            raise InvalidOIDC("Token is outside its validity period")
        signature = _decode(segments[2])
        signing_input = f"{segments[0]}.{segments[1]}".encode("ascii")
        _verify_signature(signing_input, signature, self._key(kid))
        if identity.get("repository_id") is None:
            self._warn_name_only(claims["repository"])
        return claims

    def _warn_name_only(self, repository):
        with self.lock:
            if repository in self.warned:
                return
            self.warned.add(repository)
        if self.warn is not None:
            try:
                self.warn(repository)
            except Exception:  # noqa: BLE001 - a broken log never refuses a verified token
                pass
