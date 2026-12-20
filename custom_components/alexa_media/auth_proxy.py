"""Auth capture proxy interceptors for Amazon login flows.

SPDX-License-Identifier: Apache-2.0
"""

import html
import logging
import re

from authcaptureproxy.interceptor import BaseInterceptor, InterceptContext
from yarl import URL

_LOGGER = logging.getLogger(__name__)

_FORM_TAG_RE = re.compile(r"""<form\b(?:[^>"']|"[^"]*"|'[^']*')*>""", re.IGNORECASE)
_EMPTY_ACTION_RE = re.compile(
    r'(\s+action\s*=\s*)(["\'])([ \t\r\n]*)\2',
    re.IGNORECASE,
)


def _proxied_page_url(access_url: URL, resp_url: URL) -> str:
    """Return the proxied URL for the current upstream response page."""
    proxy_base = access_url.raw_path.rstrip("/")
    resp_path = (
        resp_url.raw_path
        if resp_url.raw_path.startswith("/")
        else f"/{resp_url.raw_path}"
    )
    return str(
        access_url.with_path(f"{proxy_base}{resp_path}", encoded=True)
        .with_query(resp_url.query)
        .with_fragment(resp_url.fragment)
    )


def rewrite_empty_form_actions(html_text: str, access_url: URL, resp_url: URL) -> str:
    """Rewrite empty HTML form actions to the proxied current page URL."""
    proxied_url = _proxied_page_url(access_url, resp_url)
    escaped_url = html.escape(proxied_url, quote=True)

    def _replace_form(form_match: re.Match[str]) -> str:
        form_tag = form_match.group(0)
        new_tag, count = _EMPTY_ACTION_RE.subn(
            lambda action_match: (
                f"{action_match.group(1)}{action_match.group(2)}"
                f"{escaped_url}{action_match.group(2)}"
            ),
            form_tag,
            count=1,
        )
        if count:
            _LOGGER.debug(
                "Resolved empty form action -> '%s' (page: %s)",
                proxied_url,
                resp_url.path,
            )
        return new_tag

    return _FORM_TAG_RE.sub(_replace_form, html_text)


class EmptyFormActionInterceptor(BaseInterceptor):
    """Resolve empty form actions to the proxied current page URL.

    In authcaptureproxy, ``prepend_relative_urls`` runs before
    ``change_empty_to_proxy`` and rewrites ``action=""`` to the proxy root, and
    ``change_empty_to_proxy`` is not refreshed for subsequent pages such as
    Amazon's ``/ap/mfa/new-otp``. Resolving empty actions in ``on_page_html``
    runs before modifiers so the form submits back to the current proxied page.
    """

    async def on_page_html(self, ctx: InterceptContext) -> None:
        """Replace empty form action attributes with the proxied page URL."""
        if not ctx.text or ctx.response is None or not ctx.response.url:
            return
        ctx.text = rewrite_empty_form_actions(
            ctx.text,
            ctx.access_url,
            URL(str(ctx.response.url)),
        )
