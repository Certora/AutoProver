"""What the property extractor is told about the backend that will check its output.

The text is ``cvlr/backend_guidance.j2``, with the reasoning behind its shape.
"""

from typing import TypedDict

from composer.spec.gen_types import TypedTemplate
from composer.templates.loader import load_jinja_template


class _NoParams(TypedDict):
    pass


_SolanaCvlrGuidance = TypedTemplate[_NoParams]("cvlr/backend_guidance.j2")


def solana_cvlr_guidance() -> str:
    """Inlined verbatim into the property-analysis system prompt, and the skill's ``properties.md``."""
    return _SolanaCvlrGuidance.bind({}).render_to(load_jinja_template)
