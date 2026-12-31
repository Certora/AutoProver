"""The unified diff of one text file, in the form ``git apply`` takes."""

import difflib

#: What ``diff`` and ``git`` print after a line that ends its file without a newline. ``difflib``
#: prints nothing, which leaves that line run into the next and ``git apply`` rejects the patch.
_NO_NEWLINE = "\\ No newline at end of file\n"


def file_diff(path: str, old: str | None, new: str) -> str:
    """Unified diff for a single file. ``old`` is ``None`` when the path isn't in
    the baseline view (an addition); identical content yields the empty string."""
    if old == new:
        return ""
    old_lines = (old or "").splitlines(keepends=True)
    new_lines = new.splitlines(keepends=True)
    from_label = f"a/{path}" if old is not None else "/dev/null"
    return "".join(
        line if line.endswith("\n") else f"{line}\n{_NO_NEWLINE}"
        for line in difflib.unified_diff(
            old_lines, new_lines, fromfile=from_label, tofile=f"b/{path}"
        )
    )
