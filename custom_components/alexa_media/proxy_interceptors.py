"""
Proxy interceptors used by the Alexa Media Player login flow.

SPDX-License-Identifier: Apache-2.0

Amazon can show a CAPTCHA on the email-first ``/ax/claim`` sign-in step::

    POST /ax/claim -> 302 -> /ax/aaut/verify/ap/challenge?aamationToken=...&useDiv=true

The auth capture proxy follows that redirect server-side, so the browser renders the
challenge page while its address bar still shows ``<proxy>/ax/claim``. The page's
scripts then request root-relative Amazon paths (``/aaut/verify/ap...``,
``/ax/aaut/verify/ap/...``) that resolve against Home Assistant itself and 404, so the
CAPTCHA never renders and the login page is blank.

``AmazonWAFInterceptor`` (registered by alexapy) only handles the CVF CAPTCHA
(``/ap/cvf/`` pages and ``/aaut/verify/cvf``). ``AmazonApCaptchaInterceptor`` covers the
``/aaut/verify/ap`` variant: for responses whose final URL contains that path it

1. corrects the address bar with ``history.replaceState`` to the real challenge path
   inside the proxy, so relative URLs resolve as they would on Amazon;
2. wraps ``fetch``, ``XMLHttpRequest``, ``navigator.sendBeacon`` and form submission so
   root-relative paths and Amazon / AWS WAF URLs are routed through the proxy (other
   Amazon hosts use the proxy's existing ``/__amzn_host__<host>/`` routing); and
3. rewrites ``*.awswaf.com`` script URLs in the HTML to load through the proxy, as
   ``AmazonWAFInterceptor`` does for the CVF CAPTCHA.
"""

from __future__ import annotations

import json
import logging
import re

from authcaptureproxy.interceptor import BaseInterceptor, InterceptContext
from yarl import URL

_LOGGER = logging.getLogger(__name__)

AP_CAPTCHA_PATH = "/aaut/verify/ap"
_AWSWAF_URL_RE = re.compile(r"https://([a-z0-9.\-]+\.awswaf\.com)/", re.IGNORECASE)
_PROXY_PREFIX_RE = re.compile(r"^(.*/proxy/[^/]+)")


def _js(value: str) -> str:
    """Encode a string as a JavaScript literal that is safe inside <script>."""
    return json.dumps(value).replace("</", "<\\/")


def _shim(path_prefix: str, real: URL, waf_host: str) -> str:
    """Return the <script> that routes the CAPTCHA page's requests via the proxy."""
    # Raw (still percent-encoded) forms: a decoded %23 would become a fragment.
    real_query = f"?{real.raw_query_string}" if real.raw_query_string else ""
    return (
        "<script>(function(){"
        f"var pp={_js(path_prefix)};"
        f"var realPath={_js(real.raw_path)};"
        f"var realQuery={_js(real_query)};"
        f"var amazonHost={_js(real.host or 'www.amazon.com')};"
        f"var wafHost={_js(waf_host)};"
        # 1. Address bar -> the real challenge path inside the proxy.
        "try{if(location.pathname!==pp+realPath)"
        "history.replaceState(history.state,'',pp+realPath+realQuery);}catch(e){}"
        # 2. URL rewriting for scripted requests.
        # Any Amazon storefront (amazon.com, .ca, .co.uk, .com.mx, ...) or Cognito.
        "var amz=/(^|\\.)(amazon\\.(com(\\.[a-z]{2})?|co\\.[a-z]{2}|[a-z]{2})"
        "|amazoncognito\\.com)$/i;"
        "function rw(u){try{"
        "var p=new URL(String(u),location.href);"
        "if(p.hostname===location.hostname){"
        "if(p.pathname===pp||p.pathname.indexOf(pp+'/')===0)return u;"
        "if(wafHost&&p.pathname.indexOf('/ait/')===0)"
        "return pp+'/__amzn_host__'+wafHost+p.pathname+p.search;"
        "return pp+p.pathname+p.search;}"
        "if(/\\.awswaf\\.com$/i.test(p.hostname))"
        "return pp+'/__amzn_host__'+p.hostname+p.pathname+p.search;"
        # The account's own Amazon host first, independent of the pattern below.
        "if(p.hostname===amazonHost)return pp+p.pathname+p.search;"
        "if(amz.test(p.hostname))"
        "return pp+'/__amzn_host__'+p.hostname+p.pathname+p.search;"
        "}catch(e){}return u;}"
        "var origOpen=XMLHttpRequest.prototype.open;"
        "XMLHttpRequest.prototype.open=function(m,u){"
        "if(typeof u==='string'||u instanceof URL){"
        "this.__origUrl=String(u);arguments[1]=rw(u);}"
        "return origOpen.apply(this,arguments);};"
        "var xrd=Object.getOwnPropertyDescriptor(XMLHttpRequest.prototype,'responseURL');"
        "if(xrd&&xrd.get)Object.defineProperty(XMLHttpRequest.prototype,'responseURL',"
        "{get:function(){return this.__origUrl||xrd.get.call(this);},configurable:true});"
        "var origFetch=window.fetch;"
        "if(origFetch)window.fetch=function(i,n){"
        "var url=(typeof i==='string'||i instanceof URL)?String(i):(i&&i.url);"
        "if(!url)return origFetch.call(this,i,n);"
        "var nu=rw(url);"
        "if(url.indexOf('/problem')!==-1)"
        "nu=nu.replace(/domain=[^&]+/,'domain='+encodeURIComponent(amazonHost));"
        "if(nu===url)return origFetch.call(this,i,n);"
        "var req=(typeof i==='string'||i instanceof URL)?nu:new Request(nu,i);"
        "return origFetch.call(this,req,n).then(function(r){"
        "try{Object.defineProperty(r,'url',{value:url,configurable:true});}catch(e){}"
        "return r;});};"
        "var origBeacon=navigator.sendBeacon;"
        "if(origBeacon)navigator.sendBeacon=function(u,d){return origBeacon.call(this,rw(u),d);};"
        "function fixForm(f){try{var a=f.getAttribute('action');"
        "var n=rw(a||location.href);if(n!==a)f.setAttribute('action',n);}catch(e){}}"
        "var origSubmit=HTMLFormElement.prototype.submit;"
        "HTMLFormElement.prototype.submit=function(){fixForm(this);"
        "return origSubmit.apply(this,arguments);};"
        "document.addEventListener('submit',function(e){"
        "if(e.target&&e.target.tagName==='FORM')fixForm(e.target);},true);"
        "})();</script>"
    )


class AmazonApCaptchaInterceptor(BaseInterceptor):
    """Route Amazon's ``/aaut/verify/ap`` CAPTCHA through the login proxy."""

    @staticmethod
    def _prefixes(ctx: InterceptContext) -> tuple[str, str]:
        """Return the proxy path prefix and its absolute URL for this login flow."""
        access = URL(str(ctx.access_url))
        match = _PROXY_PREFIX_RE.match(URL(str(ctx.request.url)).path)
        path = match.group(1) if match else access.path.rstrip("/")
        return path, str(access.with_path(path).with_query({}))

    def patch_html(self, ctx: InterceptContext, html: str, real: URL) -> str:
        """Return the CAPTCHA page HTML with proxy routing applied."""
        path_prefix, abs_prefix = self._prefixes(ctx)

        # Absolute URLs, so the proxy's relative-URL modifier leaves them alone.
        waf_hosts = sorted({m.group(1).lower() for m in _AWSWAF_URL_RE.finditer(html)})
        for host in waf_hosts:
            html = re.sub(
                rf"https://{re.escape(host)}/",
                f"{abs_prefix}/__amzn_host__{host}/",
                html,
                flags=re.IGNORECASE,
            )

        script = _shim(path_prefix, real, waf_hosts[0] if waf_hosts else "")
        lower = html.lower()
        head = lower.find("<head")
        head_end = lower.find(">", head) + 1 if head >= 0 else 0
        first_script = lower.find("<script")
        if head_end > 0 and (first_script < 0 or head_end <= first_script):
            pos = head_end
        elif first_script >= 0:
            pos = first_script
        else:
            pos = 0
        _LOGGER.debug(
            "Routing /aaut/verify/ap CAPTCHA via proxy: %s (prefix %s, awswaf hosts %s)",
            real.path,
            path_prefix,
            waf_hosts,
        )
        return html[:pos] + script + html[pos:]

    async def on_page_html(self, ctx: InterceptContext) -> None:
        """Patch full-page /aaut/verify/ap CAPTCHA responses."""
        if not ctx.text or ctx.response is None:
            return
        real = URL(str(ctx.response.url))
        if AP_CAPTCHA_PATH not in real.path:
            return
        try:
            ctx.text = self.patch_html(ctx, ctx.text, real)
        except Exception as ex:  # pylint: disable=broad-except
            _LOGGER.warning("Unable to patch /aaut/verify/ap CAPTCHA page: %s", ex)

    async def on_ajax_html(self, ctx: InterceptContext) -> None:
        """Patch /aaut/verify/ap CAPTCHA HTML fetched by script."""
        if not ctx.body or ctx.response is None:
            return
        real = URL(str(ctx.response.url))
        if AP_CAPTCHA_PATH not in real.path:
            return
        try:
            html = ctx.body.decode("utf-8", errors="replace")
            ctx.body = self.patch_html(ctx, html, real).encode("utf-8")
        except Exception as ex:  # pylint: disable=broad-except
            _LOGGER.warning("Unable to patch /aaut/verify/ap CAPTCHA response: %s", ex)
