"""Tests for the login proxy interceptors."""

import re
from types import SimpleNamespace
from unittest.mock import patch

from authcaptureproxy.interceptor import InterceptContext
import pytest
from yarl import URL

from custom_components.alexa_media.proxy_interceptors import AmazonApCaptchaInterceptor

FLOW = "01TESTFLOW"
PREFIX = f"/auth/alexamedia/proxy/{FLOW}"
ACCESS_URL = URL(f"https://ha.example.com{PREFIX}")
CHALLENGE_URL = (
    "https://www.amazon.com/ax/aaut/verify/ap/challenge"
    "?aamationToken=TOKEN&locale=en-US&useDiv=true"
)
WAF_HOST = "abc123.us-east-1.captcha.awswaf.com"
PAGE = (
    '<html><head><meta charset="utf-8">'
    '<script src="https://m.media-amazon.com/images/I/app.js"></script></head>'
    '<body><div id="captcha"></div>'
    f'<script src="https://{WAF_HOST}/abc123/jsapi.js"></script></body></html>'
)


def _ctx(response_url: str, *, text=None, body=None) -> InterceptContext:
    return InterceptContext(
        request=SimpleNamespace(
            url=URL(
                f"https://ha.example.com{PREFIX}/ax/claim?openid.mode=checkid_setup"
            )
        ),
        proxy=None,
        access_url=ACCESS_URL,
        host_url=URL("https://www.amazon.com"),
        method="post",
        response=SimpleNamespace(url=URL(response_url)),
        text=text,
        body=body,
    )


@pytest.mark.asyncio
async def test_ap_captcha_page_is_routed_through_proxy():
    """The /aaut/verify/ap challenge page gets the shim and proxied WAF scripts."""
    ctx = _ctx(CHALLENGE_URL, text=PAGE)

    await AmazonApCaptchaInterceptor().on_page_html(ctx)

    # awswaf script is absolute so the proxy's relative-URL modifier leaves it alone
    assert (
        f'src="https://ha.example.com{PREFIX}/__amzn_host__{WAF_HOST}/abc123/jsapi.js"'
        in ctx.text
    )
    assert f"https://{WAF_HOST}/" not in ctx.text
    # shim runs first: injected directly after <head>, before any page script
    shim = ctx.text.index("<script>(function(){var pp=")
    assert shim == ctx.text.index("<head>") + len("<head>")
    assert shim < ctx.text.index('<script src="https://m.media-amazon.com')
    assert f'var pp="{PREFIX}";' in ctx.text
    assert 'var realPath="/ax/aaut/verify/ap/challenge";' in ctx.text
    assert f'var wafHost="{WAF_HOST}";' in ctx.text
    assert 'var amazonHost="www.amazon.com";' in ctx.text


@pytest.mark.asyncio
async def test_ap_captcha_ajax_html_is_patched():
    """Script-fetched /aaut/verify/ap HTML gets the same treatment."""
    ctx = _ctx(
        "https://www.amazon.com/aaut/verify/ap?options=%7B%7D", body=PAGE.encode()
    )

    await AmazonApCaptchaInterceptor().on_ajax_html(ctx)

    body = ctx.body.decode()
    assert f"{PREFIX}/__amzn_host__{WAF_HOST}/abc123/jsapi.js" in body
    assert 'var realPath="/aaut/verify/ap";' in body


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response_url",
    [
        "https://www.amazon.com/ap/signin",
        "https://www.amazon.com/ax/claim",
        "https://www.amazon.com/ap/cvf/request",
        "https://www.amazon.com/aaut/verify/cvf",
    ],
)
async def test_other_pages_are_untouched(response_url):
    """Only the /aaut/verify/ap CAPTCHA is modified; CVF stays with AmazonWAFInterceptor."""
    ctx = _ctx(response_url, text=PAGE, body=PAGE.encode())
    interceptor = AmazonApCaptchaInterceptor()

    await interceptor.on_page_html(ctx)
    await interceptor.on_ajax_html(ctx)

    assert ctx.text == PAGE
    assert ctx.body == PAGE.encode()


@pytest.mark.asyncio
async def test_prefix_falls_back_to_access_url():
    """Without a /proxy/<flow> request path, the access URL path is used."""
    ctx = _ctx(CHALLENGE_URL, text=PAGE)
    ctx.request = SimpleNamespace(url=URL("https://ha.example.com/elsewhere"))

    await AmazonApCaptchaInterceptor().on_page_html(ctx)

    assert f'var pp="{PREFIX}";' in ctx.text


@pytest.mark.asyncio
async def test_script_values_are_escaped():
    """Values from Amazon's URL can't close the injected <script>."""
    ctx = _ctx(
        "https://www.amazon.com/ax/aaut/verify/ap/challenge?x=%3C/script%3E",
        text=PAGE,
    )

    await AmazonApCaptchaInterceptor().on_page_html(ctx)

    shim = ctx.text[ctx.text.index("<script>(function(){") :]
    shim = shim[: shim.index("})();</script>")]
    assert "</script>" not in shim


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("page", "expected_prefix"),
    [
        # no <head>: shim goes before the first script
        ('<body><p>x</p><script src="/a.js"></script></body>', "<body><p>x</p>"),
        # no <head> and no scripts: shim goes first
        ("<body><p>x</p></body>", ""),
    ],
)
async def test_shim_position_without_head(page, expected_prefix):
    """The shim is placed before any page script even without a <head>."""
    ctx = _ctx(CHALLENGE_URL, text=page)

    await AmazonApCaptchaInterceptor().on_page_html(ctx)

    assert ctx.text.startswith(expected_prefix + "<script>(function(){var pp=")
    assert ctx.text.endswith(page[len(expected_prefix) :])
    assert 'var wafHost="";' in ctx.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("text", "body", "response"),
    [
        (None, None, SimpleNamespace(url=URL(CHALLENGE_URL))),
        ("", b"", SimpleNamespace(url=URL(CHALLENGE_URL))),
        (PAGE, PAGE.encode(), None),
    ],
)
async def test_missing_content_is_ignored(text, body, response):
    """Empty bodies or a missing upstream response are left alone."""
    ctx = _ctx(CHALLENGE_URL, text=text, body=body)
    ctx.response = response
    interceptor = AmazonApCaptchaInterceptor()

    await interceptor.on_page_html(ctx)
    await interceptor.on_ajax_html(ctx)

    assert ctx.text == text
    assert ctx.body == body


@pytest.mark.asyncio
async def test_patch_failure_leaves_response_unchanged(caplog):
    """A patching error is logged and the original page is still served."""
    ctx = _ctx(CHALLENGE_URL, text=PAGE, body=PAGE.encode())
    interceptor = AmazonApCaptchaInterceptor()

    with patch.object(
        AmazonApCaptchaInterceptor, "patch_html", side_effect=ValueError("boom")
    ):
        await interceptor.on_page_html(ctx)
        await interceptor.on_ajax_html(ctx)

    assert ctx.text == PAGE
    assert ctx.body == PAGE.encode()
    assert caplog.text.count("Unable to patch /aaut/verify/ap CAPTCHA") == 2


@pytest.mark.asyncio
async def test_address_bar_keeps_percent_encoding():
    """Encoded characters stay encoded; a decoded %23 would truncate at '#'."""
    ctx = _ctx(
        "https://www.amazon.com/ax/aaut/verify/ap/a%20b?aamationToken=A%23B&useDiv=true",
        text=PAGE,
    )

    await AmazonApCaptchaInterceptor().on_page_html(ctx)

    assert 'var realPath="/ax/aaut/verify/ap/a%20b";' in ctx.text
    assert 'var realQuery="?aamationToken=A%23B&useDiv=true";' in ctx.text


def _amz_pattern(shim: str) -> re.Pattern:
    """Extract the injected storefront regex as a Python pattern."""
    body = re.search(r"var amz=/(.*?)/i;", shim).group(1)
    return re.compile(body, re.IGNORECASE)


@pytest.mark.asyncio
async def test_account_host_is_routed_for_every_storefront():
    """amazon.com.mx (and other storefronts) route through the proxy."""
    ctx = _ctx(
        "https://www.amazon.com.mx/ax/aaut/verify/ap/challenge?aamationToken=T",
        text=PAGE,
    )

    await AmazonApCaptchaInterceptor().on_page_html(ctx)

    assert 'var amazonHost="www.amazon.com.mx";' in ctx.text
    # The account's own host is matched before (and independently of) the pattern.
    assert ctx.text.index("if(p.hostname===amazonHost)") < ctx.text.index(
        "if(amz.test(p.hostname))"
    )
    amz = _amz_pattern(ctx.text)
    for host in (
        "www.amazon.com.mx",
        "fls-na.amazon.com",
        "www.amazon.co.uk",
        "www.amazon.co.jp",
        "www.amazon.com.au",
        "www.amazon.de",
        "unagi-na.amazon.ca",
        "x.auth.amazoncognito.com",
    ):
        assert amz.search(host), host
    for host in ("m.media-amazon.com", "amazon.evil.com", "ha.example.com"):
        assert not amz.search(host), host
