"""Tests for the login proxy interceptors."""

from types import SimpleNamespace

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
