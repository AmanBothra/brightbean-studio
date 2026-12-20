"""Narrow OAuth exceptions to the global form-action policy."""

from typing import cast

from django.conf import settings
from django.views.decorators.csp import csp_override, csp_report_only_override


def allow_form_actions(*origins: str):
    # Django overrides the whole policy, so preserve the remaining directives
    # and keep development in report-only mode.
    policy = cast(dict[str, list[str]], settings.SECURE_CSP or settings.SECURE_CSP_REPORT_ONLY)
    override = csp_override if settings.SECURE_CSP else csp_report_only_override
    return override({**policy, "form-action": [*policy["form-action"], *origins]})
