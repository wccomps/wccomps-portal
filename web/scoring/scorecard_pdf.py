"""Render confidential scorecards without fetching or logging resource URLs."""

from typing import TYPE_CHECKING

from django.conf import settings
from django.template.loader import render_to_string

if TYPE_CHECKING:
    from django.http import HttpRequest


class _BlockedResource(BaseException):
    """Escape WeasyPrint's recoverable fetch-error handler, which logs the URL."""


def _block_resource(_url: str) -> dict[str, object]:
    raise _BlockedResource


def render_pdf(html: str) -> bytes:
    import weasyprint

    try:
        pdf: bytes = weasyprint.HTML(string=html, url_fetcher=_block_resource).write_pdf()
    except _BlockedResource:
        raise ValueError("External resources are disabled for scorecard PDFs") from None
    return pdf


def render_scorecard_html(
    context: dict[str, object], request: HttpRequest | None = None, *, template: str = "scoring/scorecard_print.html"
) -> str:
    return render_to_string(template, {**context, "ORG_SHORT_NAME": settings.ORG_SHORT_NAME}, request=request)


def render_scorecard_pdf(
    context: dict[str, object], request: HttpRequest | None = None, *, template: str = "scoring/scorecard_print.html"
) -> bytes:
    return render_pdf(render_scorecard_html(context, request=request, template=template))
