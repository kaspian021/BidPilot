from types import SimpleNamespace

from bidpilot.sitepath.login_runner import LoginSession


class CookieContext:
    def __init__(self, cookies):
        self._cookies = cookies

    async def cookies(self):
        return self._cookies


def _session(cookies):
    session = object.__new__(LoginSession)
    session._page = SimpleNamespace(context=CookieContext(cookies))
    session.base_url = "https://example.com"
    session.site = "example"
    session.path = SimpleNamespace(methods=[], active_method_id="")
    return session


async def test_success_exports_only_same_site_authentication_cookies():
    session = _session(
        [
            {
                "name": "PHPSESSID",
                "value": "private-session",
                "domain": ".example.com",
                "path": "/",
                "secure": True,
            },
            {
                "name": "XSRF-TOKEN",
                "value": "csrf-value",
                "domain": ".example.com",
                "path": "/",
                "secure": True,
            },
            {
                "name": "_ga",
                "value": "analytics-value",
                "domain": ".example.com",
                "path": "/",
                "secure": True,
            },
            {"name": "user_preference", "value": "fa", "domain": ".example.com", "path": "/", "secure": True},
            {
                "name": "other_session",
                "value": "other-domain",
                "domain": ".other.test",
                "path": "/",
                "secure": True,
            },
        ]
    )

    outcome = await session._success()

    assert outcome.status == "ok"
    assert outcome.cookie_header == "PHPSESSID=private-session"


async def test_success_does_not_mistake_csrf_cookie_for_authenticated_session():
    session = _session(
        [
            {
                "name": "XSRF-TOKEN",
                "value": "csrf-value",
                "domain": ".example.com",
                "path": "/",
                "secure": True,
            },
            {
                "name": "_ga",
                "value": "analytics-value",
                "domain": ".example.com",
                "path": "/",
                "secure": True,
            },
        ]
    )

    outcome = await session._success()

    assert outcome.status == "failed"
    assert "کوکی قابل‌استفاده" in outcome.message
