"""Tests for auth capture proxy interceptors."""

import asyncio
import importlib.util
from pathlib import Path
from unittest.mock import MagicMock

from aiohttp.test_utils import make_mocked_request
from alexapy import AlexaProxy
from authcaptureproxy.interceptor import InterceptContext
from bs4 import BeautifulSoup
import httpx
import pytest
from yarl import URL

_AUTH_PROXY_PATH = (
    Path(__file__).resolve().parent.parent
    / "custom_components"
    / "alexa_media"
    / "auth_proxy.py"
)


def _load_auth_proxy():
    """Load auth_proxy directly without importing Home Assistant."""
    spec = importlib.util.spec_from_file_location(
        "alexa_media_auth_proxy", _AUTH_PROXY_PATH
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _make_proxy(base_url: str) -> AlexaProxy:
    login = MagicMock()
    login.start_url = (
        "https://www.amazon.de/ap/signin?openid.assoc_handle=amzn_dp_project_dee_de"
    )
    login.email = "user@example.com"
    login.password = "secret"  # nosec B105
    login.get_totp_token.return_value = "123456"
    login._debug = False
    return AlexaProxy(login, base_url)


def test_empty_form_action_on_new_otp_rewrites_to_proxied_current_page():
    """Empty action on /ap/mfa/new-otp resolves to the proxied page URL with query."""
    auth_proxy = _load_auth_proxy()
    proxy_base = "http://192.168.1.105:8123/auth/alexamedia/proxy/flow123"
    proxy = _make_proxy(proxy_base)
    proxy.interceptors.append(auth_proxy.EmptyFormActionInterceptor())

    signin_resp = httpx.Response(
        200,
        headers={"content-type": "text/html; charset=utf-8"},
        text='<form method="post" action="/ap/signin"><input name="email"></form>',
        request=httpx.Request("GET", "https://www.amazon.de/ap/signin?foo=1"),
    )
    new_otp_url = "https://www.amazon.de/ap/mfa/new-otp?ie=UTF8&arb=arb-token-123"
    new_otp_html = (
        '<form id="auth-mfa-form" method="post" action="">'
        '<input type="radio" name="otpDeviceContext" value="totp">'
        "</form>"
        '<form id="other-form" method="get" action="get"></form>'
    )
    new_otp_resp = httpx.Response(
        200,
        headers={"content-type": "text/html; charset=utf-8"},
        text=new_otp_html,
        request=httpx.Request("POST", new_otp_url),
    )

    async def fake_send(url, **kwargs):
        return signin_resp if "signin" in str(url) else new_otp_resp

    proxy.session.get = fake_send
    proxy.session.post = fake_send

    async def run():
        req1 = make_mocked_request(
            "GET",
            "/auth/alexamedia/proxy/flow123/ap/signin?foo=1",
            headers={"Sec-Fetch-Mode": "navigate"},
        )
        await proxy.all_handler(req1)

        req2 = make_mocked_request(
            "POST",
            "/auth/alexamedia/proxy/flow123/ap/mfa/new-otp?ie=UTF8&arb=arb-token-123",
            headers={"Sec-Fetch-Mode": "navigate"},
        )
        return await proxy.all_handler(req2)

    resp = asyncio.run(run())
    soup = BeautifulSoup(resp.text, "html.parser")
    mfa_form = soup.find("form", id="auth-mfa-form")
    other_form = soup.find("form", id="other-form")

    assert mfa_form is not None
    assert (
        mfa_form["action"] == f"{proxy_base}/ap/mfa/new-otp?ie=UTF8&arb=arb-token-123"
    )
    assert other_form is not None
    assert other_form["action"] == f"{proxy_base}/ap/mfa/get"


def test_empty_form_action_submits_back_to_new_otp_not_proxy_root():
    """Submitting the rewritten /ap/mfa/new-otp form hits new-otp upstream."""
    auth_proxy = _load_auth_proxy()
    proxy_base = "http://192.168.1.105:8123/auth/alexamedia/proxy/flow123"
    proxy = _make_proxy(proxy_base)
    proxy.interceptors.append(auth_proxy.EmptyFormActionInterceptor())

    requested_urls = []
    new_otp_url = "https://www.amazon.de/ap/mfa/new-otp?ie=UTF8&arb=arb-token-456"
    new_otp_resp = httpx.Response(
        200,
        headers={"content-type": "text/html; charset=utf-8"},
        text='<form id="pick" method="post" action=""><input name="otp"></form>',
        request=httpx.Request("GET", new_otp_url),
    )

    async def fake_send(url, **kwargs):
        requested_urls.append(str(url))
        return new_otp_resp

    proxy.session.get = fake_send
    proxy.session.post = fake_send

    async def run():
        page_req = make_mocked_request(
            "GET",
            "/auth/alexamedia/proxy/flow123/ap/mfa/new-otp?ie=UTF8&arb=arb-token-456",
            headers={"Host": "192.168.1.105:8123", "Sec-Fetch-Mode": "navigate"},
        )
        page_resp = await proxy.all_handler(page_req)
        action = URL(
            BeautifulSoup(page_resp.text, "html.parser").find("form", id="pick")[
                "action"
            ]
        )
        submit_req = make_mocked_request(
            "POST",
            action.raw_path_qs,
            headers={"Host": "192.168.1.105:8123", "Sec-Fetch-Mode": "navigate"},
        )
        await proxy.all_handler(submit_req)

    asyncio.run(run())
    assert requested_urls[1] == new_otp_url


@pytest.mark.parametrize(
    ("html_input", "expected_snippet"),
    [
        (
            "<form action=''>",
            "action='http://ha:8123/p/ap/mfa/new-otp?ie=UTF8&amp;arb=1'",
        ),
        (
            '<form action="   ">',
            'action="http://ha:8123/p/ap/mfa/new-otp?ie=UTF8&amp;arb=1"',
        ),
        (
            '<form method="post" ACTION = "">',
            'ACTION = "http://ha:8123/p/ap/mfa/new-otp?ie=UTF8&amp;arb=1"',
        ),
        (
            '<form data-msg="a > b" action="">',
            'action="http://ha:8123/p/ap/mfa/new-otp?ie=UTF8&amp;arb=1"',
        ),
        (
            '<form data-note=\' action="" \' action="">',
            (
                '<form data-note=\' action="" \' action="http://ha:8123/p/ap/mfa/'
                'new-otp?ie=UTF8&amp;arb=1">'
            ),
        ),
        ('<form data-action="">', '<form data-action="">'),
        ('<form method="post">', '<form method="post">'),
        ('<form action="/ap/signin">', '<form action="/ap/signin">'),
        (
            '<form action="https://www.amazon.de/ap/signin">',
            '<form action="https://www.amazon.de/ap/signin">',
        ),
    ],
)
def test_rewrite_empty_form_actions_variants(html_input, expected_snippet):
    """Only empty/whitespace form action attributes are rewritten."""
    auth_proxy = _load_auth_proxy()
    result = auth_proxy.rewrite_empty_form_actions(
        html_input,
        URL("http://ha:8123/p"),
        URL("https://www.amazon.de/ap/mfa/new-otp?ie=UTF8&arb=1"),
    )
    assert expected_snippet in result


def test_rewrite_empty_form_actions_preserves_encoding_trailing_slash_and_fragment():
    """Encoding, duplicate query keys, fragments, and trailing slashes stay intact."""
    auth_proxy = _load_auth_proxy()
    result = auth_proxy.rewrite_empty_form_actions(
        '<form action=""></form>',
        URL("http://ha:8123/proxy/id/"),
        URL("https://www.amazon.de/ap/mfa/new%20otp?arb=a%2Bb%3D1&x=1&x=2#frag"),
    )
    assert result == (
        '<form action="http://ha:8123/proxy/id/ap/mfa/new%20otp'
        '?arb=a%2Bb%3D1&amp;x=1&amp;x=2#frag"></form>'
    )


def test_rewrite_empty_form_actions_keeps_raw_query_bytes():
    """Invalid percent-escapes in the query are passed through unchanged."""
    auth_proxy = _load_auth_proxy()
    result = auth_proxy.rewrite_empty_form_actions(
        '<form action="">',
        URL("http://ha:8123/p"),
        URL("https://www.amazon.de/ap/mfa/new-otp?x=%FF&arb=1"),
    )
    assert result == ('<form action="http://ha:8123/p/ap/mfa/new-otp?x=%FF&amp;arb=1">')


def test_interceptor_noop_when_text_or_response_missing():
    """Interceptor leaves context untouched when text or response URL is absent."""
    auth_proxy = _load_auth_proxy()
    interceptor = auth_proxy.EmptyFormActionInterceptor()
    req = make_mocked_request("GET", "/proxy/id")

    ctx_no_text = InterceptContext(
        request=req,
        proxy=MagicMock(),
        access_url=URL("http://ha:8123/proxy/id"),
        host_url=URL("https://www.amazon.de/ap/signin"),
        method="get",
        text="",
        response=httpx.Response(
            200, request=httpx.Request("GET", "https://www.amazon.de/ap/mfa/new-otp")
        ),
    )
    asyncio.run(interceptor.on_page_html(ctx_no_text))
    assert ctx_no_text.text == ""

    ctx_no_resp = InterceptContext(
        request=req,
        proxy=MagicMock(),
        access_url=URL("http://ha:8123/proxy/id"),
        host_url=URL("https://www.amazon.de/ap/signin"),
        method="get",
        text='<form action=""></form>',
        response=None,
    )
    asyncio.run(interceptor.on_page_html(ctx_no_resp))
    assert ctx_no_resp.text == '<form action=""></form>'


def test_ajax_html_response_not_modified():
    """AJAX HTML responses bypass on_page_html and remain unmodified."""
    auth_proxy = _load_auth_proxy()
    proxy_base = "http://192.168.1.105:8123/auth/alexamedia/proxy/flow123"
    proxy = _make_proxy(proxy_base)
    proxy.interceptors.append(auth_proxy.EmptyFormActionInterceptor())

    body = '<form action=""></form>'
    upstream_resp = httpx.Response(
        200,
        headers={"content-type": "text/html; charset=utf-8"},
        text=body,
        request=httpx.Request("GET", "https://www.amazon.de/ap/mfa/new-otp?ie=UTF8"),
    )

    async def fake_send(url, **kwargs):
        return upstream_resp

    proxy.session.get = fake_send

    async def run():
        req = make_mocked_request(
            "GET",
            "/auth/alexamedia/proxy/flow123/ap/mfa/new-otp?ie=UTF8",
            headers={"Sec-Fetch-Mode": "cors"},
        )
        return await proxy.all_handler(req)

    resp = asyncio.run(run())
    assert resp.body == body.encode("utf-8")
