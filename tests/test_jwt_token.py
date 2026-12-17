"""The Bearer token decides who is logged in and when the login must be renewed.

Ponisha's cookie (`pss-at`) is an encrypted blob only its own JavaScript reads,
so plain HTTP is logged out with the cookie alone. The token payload has `sub`
(the account id) and `exp`, which is all the bot needs — no signature check.
Every value here is a fixture; no real token is in the repository.
"""

from __future__ import annotations

import base64
import json

from bidpilot.jwt_token import TokenClaims, bearer_token, decode_jwt, is_api_host, token_is_expired

USER_ID = 4277243
FUTURE = 4102444800  # 2100-01-01
PAST = 1700000000


def make_token(payload: dict) -> str:
    def enc(value: dict) -> str:
        raw = json.dumps(value, separators=(",", ":")).encode("utf-8")
        return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")

    return f"{enc({'alg': 'HS256', 'typ': 'JWT'})}.{enc(payload)}.fixture-signature"


def test_sub_is_the_account_id_and_exp_is_the_expiry():
    token = make_token({"sub": str(USER_ID), "iat": 1700000000, "exp": FUTURE, "jti": "fixture"})

    claims = decode_jwt(token)

    assert claims is not None
    assert claims.user_id == USER_ID
    assert claims.issued_at == 1700000000
    assert claims.expires_at == FUTURE
    assert claims.is_expired(now=1700000000) is False


def test_an_expired_token_is_marked_expired():
    token = make_token({"sub": str(USER_ID), "exp": PAST})

    claims = decode_jwt(token)

    assert claims is not None and claims.is_expired()
    assert token_is_expired(PAST) is True
    assert token_is_expired(PAST, now=PAST - 60) is False
    assert token_is_expired(None) is False


def test_unreadable_values_are_not_tokens():
    assert decode_jwt("") is None
    assert decode_jwt("not-a-token") is None
    assert decode_jwt("a.b") is None
    assert decode_jwt("a.!!!.c") is None
    assert decode_jwt(None) is None


def test_a_sub_that_is_not_a_positive_number_is_ignored():
    assert decode_jwt(make_token({"sub": "Kaspian19"})).user_id is None
    assert decode_jwt(make_token({"sub": "0"})).user_id is None
    assert decode_jwt(make_token({})).user_id is None


def test_only_a_bearer_header_yields_a_token():
    assert bearer_token("Bearer abc.def.ghi") == "abc.def.ghi"
    assert bearer_token("bearer abc") == "abc"
    assert bearer_token("Basic abc") == ""
    assert bearer_token("") == ""
    assert bearer_token(None) == ""


def test_the_api_host_is_the_sites_json_api_only():
    assert is_api_host("api.ponisha.ir", ["api.ponisha.ir"]) is True
    assert is_api_host("ponisha.ir", ["api.ponisha.ir"]) is False
    assert is_api_host("api.ponisha.ir", None) is True


def test_claims_default_to_no_expiry():
    claims = TokenClaims(user_id=USER_ID)
    assert claims.is_expired() is False
