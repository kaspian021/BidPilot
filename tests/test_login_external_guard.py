from types import SimpleNamespace

from bidpilot.sitepath.login_runner import LoginSession


class FakeRequest:
    def __init__(self, url, resource_type, *, navigation=False, frame=None):
        self.url = url
        self.resource_type = resource_type
        self._navigation = navigation
        self.frame = frame

    def is_navigation_request(self):
        return self._navigation


class FakeRoute:
    def __init__(self, request):
        self.request = request
        self.aborted = False
        self.continued = False

    async def abort(self):
        self.aborted = True

    async def continue_(self):
        self.continued = True


async def test_blocked_third_party_page_resources_are_not_misclassified_as_external_auth():
    session = LoginSession(site="fake", base_url="https://fake.test")
    main_frame = object()
    session._page = SimpleNamespace(main_frame=main_frame)

    requests = [
        FakeRequest("https://www.googletagmanager.com/gtm.js", "script", frame=main_frame),
        FakeRequest("https://www.googletagmanager.com/iframe.html", "document", frame=object()),
        FakeRequest("https://analytics.example/events", "xhr", frame=main_frame),
        FakeRequest("https://cdn.example/assets.css", "stylesheet", frame=main_frame),
    ]
    for request in requests:
        route = FakeRoute(request)
        await session._guard_external_request(route)
        assert route.aborted
        assert not session._external_request_blocked


async def test_external_main_frame_redirect_is_still_classified_as_external_auth():
    session = LoginSession(site="fake", base_url="https://fake.test")
    main_frame = object()
    session._page = SimpleNamespace(main_frame=main_frame)
    route = FakeRoute(
        FakeRequest(
            "https://accounts.example.com/sign-in",
            "document",
            navigation=True,
            frame=main_frame,
        )
    )

    await session._guard_external_request(route)

    assert route.aborted
    assert session._external_request_blocked


async def test_external_auth_api_call_during_form_submission_is_blocked_and_detected():
    session = LoginSession(site="fake", base_url="https://fake.test")
    main_frame = object()
    session._page = SimpleNamespace(main_frame=main_frame)
    session._monitor_external_auth = True
    route = FakeRoute(
        FakeRequest("https://identity.example.com/api/login", "xhr", frame=main_frame)
    )

    await session._guard_external_request(route)

    assert route.aborted
    assert session._external_request_blocked


async def test_external_analytics_during_submission_is_not_mistaken_for_sso():
    session = LoginSession(site="fake", base_url="https://fake.test")
    main_frame = object()
    session._page = SimpleNamespace(main_frame=main_frame)
    session._monitor_external_auth = True
    route = FakeRoute(
        FakeRequest("https://www.google-analytics.com/g/collect", "fetch", frame=main_frame)
    )

    await session._guard_external_request(route)

    assert route.aborted
    assert not session._external_request_blocked


async def test_external_oauth_iframe_during_submission_is_still_detected():
    session = LoginSession(site="fake", base_url="https://fake.test")
    main_frame = object()
    session._page = SimpleNamespace(main_frame=main_frame)
    session._monitor_external_auth = True
    route = FakeRoute(
        FakeRequest(
            "https://accounts.google.com/o/oauth2/v2/auth",
            "document",
            frame=object(),
        )
    )

    await session._guard_external_request(route)

    assert route.aborted
    assert session._external_request_blocked

