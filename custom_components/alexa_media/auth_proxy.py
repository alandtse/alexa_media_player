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
# One attribute per match; quoted values are consumed whole so text inside
# another attribute's value is never mistaken for an action attribute.
_ATTR_RE = re.compile(
    r"""(\s+)([^\s=>"'/]+)(?:(\s*=\s*)("[^"]*"|'[^']*'|[^\s"'>]*))?"""
)


def _proxied_page_url(access_url: URL, resp_url: URL) -> str:
    """Return the proxied URL for the current upstream response page."""
    proxy_base = access_url.raw_path.rstrip("/")
    resp_path = (
        resp_url.raw_path
        if resp_url.raw_path.startswith("/")
        else f"/{resp_url.raw_path}"
    )
    # Raw query/fragment strings keep the upstream bytes exactly (no re-encoding).
    url = str(access_url.with_path(f"{proxy_base}{resp_path}", encoded=True))
    if resp_url.raw_query_string:
        url += f"?{resp_url.raw_query_string}"
    if resp_url.raw_fragment:
        url += f"#{resp_url.raw_fragment}"
    return url


def rewrite_empty_form_actions(html_text: str, access_url: URL, resp_url: URL) -> str:
    """Rewrite empty HTML form actions to the proxied current page URL."""
    proxied_url = _proxied_page_url(access_url, resp_url)
    escaped_url = html.escape(proxied_url, quote=True)

    def _replace_form(form_match: re.Match[str]) -> str:
        form_tag = form_match.group(0)
        done = False

        def _replace_attr(attr_match: re.Match[str]) -> str:
            nonlocal done
            value = attr_match.group(4) or ""
            if (
                done
                or attr_match.group(2).lower() != "action"
                or len(value) < 2
                or value[0] not in "\"'"
                or value[1:-1].strip(" \t\r\n")
            ):
                return attr_match.group(0)
            done = True
            quote = value[0]
            return (
                f"{attr_match.group(1)}{attr_match.group(2)}{attr_match.group(3)}"
                f"{quote}{escaped_url}{quote}"
            )

        new_tag = form_tag[:5] + _ATTR_RE.sub(_replace_attr, form_tag[5:])
        if done:
            # The URL carries the flow id and upstream query values; do not log it.
            _LOGGER.debug("Resolved empty form action (page: %s)", resp_url.path)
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
