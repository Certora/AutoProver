import re
from collections.abc import Sequence
from typing import Iterable, Tuple

def code_ref_tag(i: int) -> str:
    return f"<code-ref-{i}>"

_code_ref_re = r'<code-ref-(\d+)>'
_code_ref_matcher = re.compile(_code_ref_re)

def get_code_refs(s: str) -> Iterable[Tuple[str, int]]:
    for i in _code_ref_matcher.finditer(s):
        yield (i.group(0), int(i.group(1)))


def expand_code_refs(content: str, code_refs: Sequence[str]) -> str:
    """``content`` with each ``<code-ref-N>`` tag replaced by ``code_refs[N]``.

    A tag whose number is past ``code_refs`` is left as written. The samples are inserted as
    they are: a sample that itself contains a tag is not expanded again."""
    def replace(match: re.Match[str]) -> str:
        index = int(match.group(1))
        if index >= len(code_refs):
            return match.group(0)
        return code_refs[index]
    return _code_ref_matcher.sub(replace, content)
