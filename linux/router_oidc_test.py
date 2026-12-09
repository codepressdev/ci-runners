import base64
from concurrent.futures import ThreadPoolExecutor
import contextlib
import hashlib
import io
import json
import threading
import unittest

import router_oidc

NOW = 1_700_000_000
# A deployment's own audience (config.json `router_oidc.audience`); the runtime has no default.
AUDIENCE = "test-ci-router"
REPOSITORY = "acme/widgets"  # config.json `repositories`: no repository is accepted unless listed
REPOSITORY_ID, OWNER_ID = "1001", "2002"
# Disposable, committed test key. Signing uses its fixed parameters, so no test
# generates keys, runs openssl, or contacts GitHub.
_N = int(
    "d52085e4e012dfbabe4e442cbf02dce4ebf05546d0444eb48f98e9ed04cb5b784"
    "8f4959b5ea7d7b1d87e52141e6c96929b6611ecc82bd6c605a68bdd8c8dbebaab"
    "0ec5beb6183bb754dd86fceac5edf89b8ddeb8700fde4049109f22f3f8ea6e96d8"
    "91b68ba1342b7772f68925f076c11e51037e41e2a62a82e82913778fed6bff0c72"
    "a8ff63ac6eeb3e62b13a390e1e5f0926d921e14f411e9f8a55eddb799d628e5f7"
    "ee15097dd7c46c81db0a13ef1a1a146ab75a9ab8b80f554722c9f9a6339b5ac09"
    "6c72106d3409f43beb670a5cc3a464634207920b44c6de2ab4b16e0e4ccaddb417"
    "e473d038eea5c0e01c4d6c46a1f2c54827d2e4875772bb9ac7e33b", 16
)
_D = int(
    "641ea227b1c7cc084b0c33649ddab770671200cd825b046a38270a8548c24b570"
    "756b6cd453b2dcda3393c4fad372fc8f16d92b01c1cd409347057b61d281d584d"
    "b163ddc26741ee4ed4be6c23d21587bb737b1443b8809ccc761d7beb069d0294a4"
    "6a5749e2d1c2359bf10adea2c6f6d3ca150d03e07854f22823dbbc4805ace0cb"
    "d51e21eda5c772f7ffaa40f0bc1edcca171cd31cd0ee1c102905f8e4a49deddcdf"
    "1d9526bc0b45f31f9870b1796ee7e035ed2935207e7ea3ef3d2dacf2670cdd67e9"
    "f5bfa133d070de7c362e7115015868113c6b15b820c85275cb4e235ff091ea0a761"
    "acc420452ad9d1ebca72880224c20054f08467b0c1023f62c21e9", 16
)


def _b64(value):
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode()


def signing_key(kid="test-key"):
    return {
        "kid": kid,
        "kty": "RSA",
        "alg": "RS256",
        "use": "sig",
        "n": _b64(_N.to_bytes(256, "big")),
        "e": _b64((65537).to_bytes(3, "big")),
    }


def signed_token(claim_overrides=None, header_overrides=None):
    """Return a locally signed JWT (without the Bearer prefix) for integration tests."""
    claims = {
        "iss": router_oidc.ISSUER,
        "aud": AUDIENCE,
        "repository": "acme/widgets",
        "repository_id": REPOSITORY_ID,
        "repository_owner_id": OWNER_ID,
        "run_id": "100",
        "run_attempt": "1",
        "nbf": NOW - 1,
        "exp": NOW + 300,
        **(claim_overrides or {}),
    }
    header = {"alg": "RS256", "kid": "test-key", **(header_overrides or {})}
    prefix = ".".join(_b64(json.dumps(value).encode()) for value in (header, claims))
    return _sign(prefix)


def _sign(prefix):
    digest_info = bytes.fromhex("3031300d060960864801650304020105000420") + hashlib.sha256(prefix.encode()).digest()
    encoded = b"\x00\x01" + b"\xff" * (256 - len(digest_info) - 3) + b"\x00" + digest_info
    signature = pow(int.from_bytes(encoded, "big"), _D, _N).to_bytes(256, "big")
    return prefix + "." + _b64(signature)


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


class GitHubOIDCTests(unittest.TestCase):
    def setUp(self):
        self.clock = [NOW]
        self.requests = []
        self.documents = [{"keys": [signing_key()]}]

        def opener(request, timeout):
            self.requests.append((request, timeout))
            return FakeResponse(json.dumps(self.documents[-1]).encode())

        self.warned = []
        self.verifier = router_oidc.GitHubOIDC(opener=opener, now=lambda: self.clock[0], cache_ttl=10,
                                               repositories=(REPOSITORY,), audience=AUDIENCE, warn=self.warned.append)

    def verify(self, claims=None, header=None):
        return self.verifier.verify("Bearer " + signed_token(claims, header))

    def test_accepts_verified_identity_and_audience_list_without_sending_token_to_github(self):
        claims = self.verify()
        self.assertEqual((claims["run_id"], claims["run_attempt"]), ("100", "1"))
        self.assertEqual(self.verify({"aud": ["other", AUDIENCE]})["repository"], "acme/widgets")
        self.assertEqual(len(self.requests), 1)
        request, timeout = self.requests[0]
        self.assertEqual(request.full_url, "https://token.actions.githubusercontent.com/.well-known/jwks")
        self.assertIsNone(request.get_header("Authorization"))
        self.assertEqual(timeout, 10)

    def test_rejects_wrong_issuer_audience_repository_and_validity(self):
        for claims in (
            {"iss": "https://attacker.invalid"},
            {"aud": "other"},
            {"aud": ["other"]},
            {"aud": [AUDIENCE, 1]},
            {"repository": "attacker/widgets"},
            {"exp": NOW},
            {"nbf": NOW + 1},
            {"exp": None},
            {"nbf": None},
            {"exp": True},
            {"nbf": "0"},
            {"exp": float("inf")},
            {"nbf": float("nan")},
            {"exp": 10**1000},
        ):
            with self.subTest(claims=claims), self.assertRaises(router_oidc.InvalidOIDC):
                self.verify(claims)
        self.assertEqual(self.requests, [])

    def test_accepts_each_listed_repository_and_refuses_an_unlisted_one(self):
        # config.json `repositories` lists who may ask /place; the first is no more trusted than the rest.
        self.verifier.repositories = ("acme/widgets", "acme/gadgets")
        for repository in self.verifier.repositories:
            with self.subTest(repository=repository):
                self.assertEqual(self.verify({"repository": repository})["repository"], repository)
        for claims in ({"repository": "acme/other"}, {"repository": "acme/widgets-app"},
                       {"repository": ["acme/widgets"]}, {"repository": None}):
            with self.subTest(claims=claims), self.assertRaises(router_oidc.InvalidOIDC):
                self.verify(claims)
        # No repository is built in: a verifier given none accepts no token, whatever it names.
        nobody = router_oidc.GitHubOIDC(opener=self.verifier.opener, now=lambda: NOW, audience=AUDIENCE)
        self.assertEqual(nobody.repositories, ())
        with self.assertRaises(router_oidc.InvalidOIDC):
            nobody.verify("Bearer " + signed_token())

    def test_refuses_a_token_for_another_deployments_audience_and_everything_without_one(self):
        # The audience is each deployment's own; a token minted for another server is refused here.
        for claims in ({"aud": "codepress-ci-router"}, {"aud": ["codepress-ci-router"]}, {"aud": AUDIENCE.upper()}):
            with self.subTest(claims=claims), self.assertRaises(router_oidc.InvalidOIDC):
                self.verify(claims)
        # No configured audience means no default: every token is refused, whatever audience it names.
        for audience in (None, ""):
            verifier = router_oidc.GitHubOIDC(opener=self.verifier.opener, now=lambda: NOW, repositories=(REPOSITORY,),
                                              audience=audience)
            for claims in ({}, {"aud": "codepress-ci-router"}, {"aud": ""}):
                with self.subTest(audience=audience, claims=claims), self.assertRaises(router_oidc.InvalidOIDC):
                    verifier.verify("Bearer " + signed_token(claims))
        self.assertFalse(hasattr(router_oidc, "AUDIENCE"))
        self.assertEqual(self.requests, [])

    def test_refuses_a_matching_name_whose_repository_or_owner_id_differs(self):
        # A repository deleted and re-created under the same name carries another repository_id.
        self.verifier.identities = {"acme/widgets": {"repository_id": REPOSITORY_ID,
                                                            "repository_owner_id": OWNER_ID}}
        self.assertEqual(self.verify()["repository_id"], REPOSITORY_ID)
        self.assertEqual(self.verify({"repository_id": int(REPOSITORY_ID)})["repository"], "acme/widgets")
        for claims in ({"repository_id": "1002"}, {"repository_id": None}, {"repository_id": ""},
                       {"repository_id": "1001 "}, {"repository_id": True}, {"repository_id": [REPOSITORY_ID]},
                       {"repository_owner_id": "2003"}, {"repository_owner_id": None}):
            with self.subTest(claims=claims), self.assertRaises(router_oidc.InvalidOIDC):
                self.verify(claims)
        # The owner id is checked only when configured.
        self.verifier.identities = {"acme/widgets": {"repository_id": REPOSITORY_ID,
                                                            "repository_owner_id": None}}
        self.assertEqual(self.verify({"repository_owner_id": "9999"})["repository"], "acme/widgets")
        with self.assertRaises(router_oidc.InvalidOIDC):
            self.verify({"repository_id": "1002"})
        self.assertEqual(self.warned, [])  # an identity was configured: nothing checked by name alone

    def test_a_repository_without_a_configured_id_is_checked_by_name_and_warned_once(self):
        # Configs from before repository ids were checked list names only: accepted on the name, with one warning per repository.
        self.verifier.repositories = ("acme/widgets", "acme/other")
        bad_signature = signed_token().rsplit(".", 1)[0] + "." + _b64(b"\x00" * 256)
        with self.assertRaises(router_oidc.InvalidOIDC):
            self.verifier.verify("Bearer " + bad_signature)
        self.assertEqual(self.warned, [])  # never warned for a token that did not verify
        for claims in ({}, {"repository_id": "1002"}, {"repository_id": None}):
            with self.subTest(claims=claims):
                self.assertEqual(self.verify(claims)["repository"], "acme/widgets")
        self.verify({"repository": "acme/other"})
        self.assertEqual(self.warned, ["acme/widgets", "acme/other"])
        with self.assertRaises(router_oidc.InvalidOIDC):
            self.verify({"repository": "acme/unlisted"})
        self.assertEqual(len(self.warned), 2)

    def test_requires_exp_and_nbf(self):
        token = signed_token()
        header, payload, _ = token.split(".")
        for name in ("exp", "nbf"):
            claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
            del claims[name]
            malformed = _sign(f"{header}.{_b64(json.dumps(claims).encode())}")
            with self.subTest(name=name), self.assertRaises(router_oidc.InvalidOIDC):
                self.verifier.verify("Bearer " + malformed)
        self.assertEqual(self.requests, [])

    def test_accepts_nbf_boundary_but_rejects_unsupported_algorithm_or_critical_headers(self):
        self.assertEqual(self.verify({"nbf": NOW})["nbf"], NOW)
        for header in ({"alg": "none"}, {"alg": "HS256"}, {"alg": "RS512"}, {"kid": None}, {"crit": ["b64"]}, {"b64": False}):
            with self.subTest(header=header), self.assertRaises(router_oidc.InvalidOIDC):
                self.verify(header=header)

    def test_rejects_missing_and_malformed_bearer_tokens(self):
        for value in (None, "", "Basic abc", "Bearer", "Bearer a", "Bearer a.b.c.d", "Bearer !!!.e30.aa", "Bearer e30.e30.aa", "Bearer e30.W10.aa", "Bearer a.b.c extra"):
            with self.subTest(value=value), self.assertRaises(router_oidc.InvalidOIDC):
                self.verifier.verify(value)

    def test_rejects_modified_or_wrong_length_signature_and_noncanonical_rsa_value(self):
        token = signed_token()
        prefix, encoded_signature = token.rsplit(".", 1)
        signature = base64.urlsafe_b64decode(encoded_signature + "=" * (-len(encoded_signature) % 4))
        for bad in (signature[:-1], b"\x00" * 256, _N.to_bytes(256, "big"), bytes([signature[0] ^ 1]) + signature[1:]):
            with self.subTest(length=len(bad)), self.assertRaises(router_oidc.InvalidOIDC):
                self.verifier.verify("Bearer " + prefix + "." + _b64(bad))

    def test_requires_exact_pkcs1_padding_and_digest_info(self):
        prefix = signed_token().rsplit(".", 1)[0]
        digest = bytes.fromhex("3031300d060960864801650304020105000420") + hashlib.sha256(prefix.encode()).digest()
        for encoded in (
            b"\x00\x02" + b"\xff" * (256 - len(digest) - 3) + b"\x00" + digest,
            b"\x00\x01" + b"\xff" * 8 + b"\x00" + digest + b"\x00" * (256 - len(digest) - 11),
        ):
            signature = pow(int.from_bytes(encoded, "big"), _D, _N).to_bytes(256, "big")
            with self.subTest(encoded=encoded[:2]), self.assertRaises(router_oidc.InvalidOIDC):
                self.verifier.verify("Bearer " + prefix + "." + _b64(signature))

    def test_refreshes_unknown_kid_and_expires_cached_keys(self):
        self.verify()
        self.verify()
        self.assertEqual(len(self.requests), 1)
        self.documents.append({"keys": [signing_key("rotated")]})
        self.verify(header={"kid": "rotated"})
        self.assertEqual(len(self.requests), 2)
        with self.assertRaises(router_oidc.InvalidOIDC):
            self.verify(header={"kid": "absent"})
        self.assertEqual(len(self.requests), 2)
        # Expiry still refreshes even inside the unknown-kid cooldown.
        self.clock[0] += 10
        self.verify(header={"kid": "rotated"})
        self.assertEqual(len(self.requests), 3)

    def test_unknown_kid_burst_is_single_flight_and_cached_keys_stay_available(self):
        self.verifier.cache_ttl = 3600
        known = "Bearer " + signed_token()
        forged = [
            "Bearer " + signed_token(header_overrides={"kid": f"forged-{i}"})
            for i in range(8)
        ]
        self.verifier.verify(known)
        opener = self.verifier.opener
        started, release = threading.Event(), threading.Event()
        fetches = []

        def held(request, timeout):
            fetches.append(request.full_url)
            started.set()
            if not release.wait(60):
                raise AssertionError("JWKS fetch was not released")
            return opener(request, timeout)

        self.verifier.opener = held
        with ThreadPoolExecutor(max_workers=8) as executor:
            refreshing = executor.submit(self.verifier.verify, forged[0])
            try:
                self.assertTrue(started.wait(10))
                legitimate = executor.submit(self.verifier.verify, known)
                self.assertEqual(legitimate.result(timeout=10)["repository"], "acme/widgets")
                burst = [executor.submit(self.verifier.verify, token) for token in forged[1:]]
                for attempt in burst:
                    with self.assertRaises(router_oidc.InvalidOIDC):
                        attempt.result(timeout=10)
                self.assertFalse(refreshing.done())
                self.assertEqual(fetches, [router_oidc.JWKS_URL])
            finally:
                release.set()
            with self.assertRaises(router_oidc.InvalidOIDC):
                refreshing.result(timeout=10)

        # Successful unknown-kid fetches cannot be repeated until 60 seconds,
        # even if every request chooses a different kid.
        for token in forged:
            with self.assertRaises(router_oidc.InvalidOIDC):
                self.verifier.verify(token)
        self.clock[0] += 59
        with self.assertRaises(router_oidc.InvalidOIDC):
            self.verifier.verify(forged[0])
        self.assertEqual(len(fetches), 1)
        self.clock[0] += 1
        with self.assertRaises(router_oidc.InvalidOIDC):
            self.verifier.verify(forged[1])
        self.assertEqual(len(fetches), 2)

    def test_stale_refresh_in_flight_rejects_other_requests_without_waiting(self):
        known = "Bearer " + signed_token()
        unknown = "Bearer " + signed_token(header_overrides={"kid": "new"})
        self.verifier.verify(known)
        self.clock[0] += 10
        opener = self.verifier.opener
        started, release = threading.Event(), threading.Event()

        def held(request, timeout):
            started.set()
            if not release.wait(60):
                raise AssertionError("JWKS fetch was not released")
            return opener(request, timeout)

        self.verifier.opener = held
        with ThreadPoolExecutor(max_workers=3) as executor:
            refreshing = executor.submit(self.verifier.verify, known)
            try:
                self.assertTrue(started.wait(10))
                attempts = [executor.submit(self.verifier.verify, token) for token in (known, unknown)]
                for attempt in attempts:
                    with self.assertRaises(router_oidc.InvalidOIDC):
                        attempt.result(timeout=10)
                self.assertFalse(refreshing.done())
            finally:
                release.set()
            self.assertEqual(refreshing.result(timeout=10)["repository"], "acme/widgets")
        self.assertEqual(len(self.requests), 2)

    def test_failed_unknown_refresh_consumes_cooldown_but_keeps_cached_key_usable(self):
        self.verifier.cache_ttl = 3600
        self.verify()
        calls = []

        def broken(request, timeout):
            calls.append(request.full_url)
            raise OSError("JWKS unavailable")

        self.verifier.opener = broken
        for kid in ("forged-1", "forged-2", "forged-3"):
            with self.assertRaises(router_oidc.InvalidOIDC):
                self.verify(header={"kid": kid})
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.verify()["repository"], "acme/widgets")
        self.clock[0] += 59
        with self.assertRaises(router_oidc.InvalidOIDC):
            self.verify(header={"kid": "forged-4"})
        self.assertEqual(len(calls), 1)
        self.clock[0] += 1
        with self.assertRaises(router_oidc.InvalidOIDC):
            self.verify(header={"kid": "forged-5"})
        self.assertEqual(len(calls), 2)

    def test_cold_and_stale_failed_refresh_can_retry_immediately(self):
        token = "Bearer " + signed_token()
        for warmed in (False, True):
            with self.subTest(warmed=warmed):
                self.clock[0] = NOW
                verifier = router_oidc.GitHubOIDC(
                    opener=lambda request, timeout: FakeResponse(json.dumps({"keys": [signing_key()]}).encode()),
                    now=lambda: self.clock[0], cache_ttl=10, repositories=(REPOSITORY,), audience=AUDIENCE,
                )
                if warmed:
                    verifier.verify(token)
                    self.clock[0] += 10
                opener = verifier.opener
                calls = []

                def fails_once(request, timeout):
                    calls.append(request.full_url)
                    if len(calls) == 1:
                        raise OSError("JWKS unavailable")
                    return opener(request, timeout)

                verifier.opener = fails_once
                with self.assertRaises(router_oidc.InvalidOIDC):
                    verifier.verify(token)
                self.assertEqual(verifier.verify(token)["repository"], "acme/widgets")
                self.assertEqual(len(calls), 2)

    def test_rejects_unusable_keys_and_hides_network_failure_details(self):
        for document in ({"keys": []}, {"keys": [signing_key(), signing_key()]}, {"keys": [{**signing_key(), "kty": "oct"}]}, {"keys": [{**signing_key(), "alg": "HS256"}]}):
            self.documents.append(document)
            with self.subTest(document=document), self.assertRaises(router_oidc.InvalidOIDC):
                self.verify()
        self.assertEqual(len(self.requests), 4)
        token = signed_token()

        def broken(request, timeout):
            raise OSError("sensitive-provider-detail " + token)

        verifier = router_oidc.GitHubOIDC(opener=broken, now=lambda: NOW, repositories=(REPOSITORY,), audience=AUDIENCE)
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            with self.assertRaises(router_oidc.InvalidOIDC) as caught:
                verifier.verify("Bearer " + token)
        self.assertNotIn(token, str(caught.exception))
        self.assertEqual(output.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
