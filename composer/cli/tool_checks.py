"""Printing which of the tools a command needs are there."""

from collections.abc import Sequence

from composer.spec.cvlr.skill import Missing, Present, ToolCheck


def print_checks(checks: Sequence[ToolCheck]) -> int:
    """Print one line per check. Returns the exit status: 1 when a tool is missing."""
    for c in checks:
        match c:
            case Present(item=item, detail=detail):
                print(f"ok      {item}: {detail}")
            case Missing(item=item, install=install, why=why):
                print(f"MISSING {item}" + (f" ({why})" if why else ""))
                if install is not None:
                    print(f"        install: {install}")
    return 1 if any(isinstance(c, Missing) for c in checks) else 0
