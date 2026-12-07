"""Render confidential scorecards without fetching or logging resource URLs."""

from typing import TYPE_CHECKING

import weasyprint
from django.conf import settings
from django.template.loader import render_to_string

if TYPE_CHECKING:
    from django.http import HttpRequest


class _BlockedResource(BaseException):
    """Escape WeasyPrint's recoverable fetch-error handler, which logs the URL."""


def _block_resource(_url: str) -> dict[str, object]:
    raise _BlockedResource


def render_pdf(html: str) -> bytes:
    try:
        pdf: bytes = weasyprint.HTML(string=html, url_fetcher=_block_resource).write_pdf()
    except _BlockedResource:
        raise ValueError("External resources are disabled for scorecard PDFs") from None
    return pdf


def render_scorecard_pdf(
    context: dict[str, object], request: HttpRequest | None = None, *, template: str = "scoring/scorecard_print.html"
) -> bytes:
    html = render_to_string(template, {**context, "ORG_SHORT_NAME": settings.ORG_SHORT_NAME}, request=request)
    return render_pdf(html)
