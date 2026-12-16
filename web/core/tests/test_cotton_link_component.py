"""Tests for c-link Cotton component."""

import pytest
from django.template import Context, Template
from django_cotton.compiler_regex import CottonCompiler

pytestmark = pytest.mark.django_db


class TestCottonLinkComponent:
    """Test c-link rendering behavior."""

    def _render(self, template_str: str) -> str:
        compiled = CottonCompiler().process(template_str)
        return Template(compiled).render(Context({}))

    @pytest.mark.parametrize("variant", ["primary", "secondary", "danger", "warning", "cancel"])
    def test_navigation_keeps_link_semantics(self, variant: str) -> None:
        html = self._render(f'<c-link href="/test" variant="{variant}">Details</c-link>')
        assert 'href="/test"' in html
        assert "role=" not in html

    def test_button_cancel_variant_renders_btn_secondary(self) -> None:
        """c-button variant='cancel' renders class='btn-secondary' matching c-link variant='cancel'."""
        html = self._render('<c-button variant="cancel">Cancel</c-button>')
        assert 'class="btn-secondary "' in html

    def test_explicit_role_is_preserved(self) -> None:
        """Explicit role should be preserved and not overwritten."""
        html = self._render('<c-link href="/test" role="tab">Tab</c-link>')
        assert 'role="tab"' in html
        assert 'role="button"' not in html
