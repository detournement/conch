"""Exact, in-process unified diff and apply_patch parsing. No filesystem access."""
from __future__ import annotations

import io
import re
from dataclasses import dataclass
from typing import Optional


_RANGE = re.compile(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(?: .*)?")
_NO_EOL = r"\ No newline at end of file"
_STALE = "Patch context does not match; read_file again and regenerate the patch."


@dataclass
class Hunk:
    rows: list[str]
    old_start: Optional[int] = None
    new_start: Optional[int] = None
    section: str = ""
    eof: bool = False

    def locate(self, source, cursor):
        """An apply_patch hunk must match once, not just somewhere nearby."""
        if self.section:
            try:
                first = source.index(self.section, cursor)
            except ValueError:
                raise ValueError(_STALE) from None
            try:
                source.index(self.section, first + 1)
            except ValueError:
                pass
            else:
                raise ValueError("Ambiguous @@ section; include unique context.")
            cursor = first + 1
        context = [row[1:] for row in self.rows if row[0] != "+"]
        last = len(source) - len(context)
        if self.eof:
            if last >= cursor and source[last:] == context:
                return last
            raise ValueError(_STALE)
        if not context:
            if self.section or not source:
                return cursor
            raise ValueError("An insertion needs context or *** End of File.")
        match = None
        while cursor <= last:
            try:
                cursor = source.index(context[0], cursor, last + 1)
            except ValueError:
                break
            if all(source[cursor + n] == row for n, row in enumerate(context)):
                if match is not None:
                    raise ValueError("Ambiguous patch; include unique context.")
                match = cursor
            cursor += 1
        if match is None:
            raise ValueError(_STALE)
        return match


@dataclass
class FilePatch:
    path: str
    create: bool
    hunks: list[Hunk]

    def apply(self, text: str) -> str:
        """Keep untouched lines byte-for-byte, including mixed line endings."""
        source = list(io.StringIO(text))
        eol = "\r\n" if "\r\n" in text and "\n" not in text.replace("\r\n", "") else "\n"
        relaxed = self.hunks[0].old_start is None
        if relaxed:
            # The apply_patch format doesn't encode a missing final newline.
            bodies = [s.removesuffix("\n").removesuffix("\r") for s in source]
        output = []
        cursor = 0
        for hunk in self.hunks:
            start = hunk.locate(bodies, cursor) if relaxed else hunk.old_start
            if not cursor <= start <= len(source):
                raise ValueError(_STALE)
            output.extend(source[cursor:start])
            if not relaxed and len(output) != hunk.new_start:
                raise ValueError("Inconsistent new-file hunk coordinates.")
            cursor = start
            for row in hunk.rows:
                if row[0] == "+":
                    added = row[1:] + "\n" if relaxed else row[1:]
                    output.append(added.replace("\n", eol))
                    continue
                if cursor == len(source):
                    raise ValueError(_STALE)
                current = source[cursor]
                if not relaxed and current.replace("\r\n", "\n") != row[1:]:
                    raise ValueError(_STALE)
                if row[0] == " ":
                    output.append(current)
                cursor += 1
        output.extend(source[cursor:])
        for i in range(len(output) - 1):
            if not output[i].endswith("\n"):
                if not relaxed:
                    raise ValueError("Missing newline before the end of the patch result.")
                output[i] += eol
        if relaxed and output and text and not text.endswith("\n") and self.hunks[-1].rows[-1].startswith("+"):
            output[-1] = output[-1].removesuffix(eol)
        return "".join(output)


def _unified_hunk(lines, i):
    match = _RANGE.fullmatch(lines[i])
    if not match:
        raise ValueError("Invalid unified diff hunk header.")
    old, removed, new, added = (int(x) if x is not None else 1 for x in match.groups())
    hunk = Hunk([], old - int(removed > 0), new - int(added > 0))
    i += 1
    while removed or added:
        if (i >= len(lines) or not lines[i] or lines[i][0] not in " +-"
                or removed < 0 or added < 0):
            raise ValueError("Hunk line counts do not match the unified diff header.")
        row = lines[i]
        removed -= row[0] != "+"
        added -= row[0] != "-"
        i += 1
        if i < len(lines) and lines[i] == _NO_EOL:
            i += 1
        else:
            row += "\n"
        hunk.rows.append(row)
    if not any(row[0] != " " for row in hunk.rows):
        raise ValueError("Expected a change in each hunk.")
    return hunk, i


def _unified(lines):
    i = 0
    while i < len(lines):
        git_header = None
        if lines[i].startswith("diff --git "):
            git_header = lines[i]
            i += 1
            if i < len(lines) and lines[i] == "new file mode 100644":
                i += 1
            if i < len(lines) and re.fullmatch(r"index [0-9a-f]+\.\.[0-9a-f]+(?: 100(?:644|755))?", lines[i]):
                i += 1
        if i + 1 >= len(lines) or not lines[i].startswith("--- ") or not lines[i + 1].startswith("+++ "):
            raise ValueError("Expected --- and +++ paths for a text update or addition.")
        old, new = (line[4:].split("\t", 1)[0] for line in lines[i:i + 2])
        create = old == "/dev/null"
        if new.startswith("b/") and (create or old.startswith("a/")):
            old, new = old.removeprefix("a/"), new[2:]
        if not create and old != new:
            raise ValueError("Patches cannot delete, move or rename files.")
        if git_header is not None and git_header != f"diff --git a/{new} b/{new}":
            raise ValueError("Inconsistent git patch paths.")
        i += 2
        hunks = []
        while i < len(lines) and lines[i].startswith("@@"):
            hunk, i = _unified_hunk(lines, i)
            hunks.append(hunk)
        if not hunks:
            raise ValueError("Expected at least one unified diff hunk.")
        yield FilePatch(new, create, hunks)


def _apply_patch(lines):
    if lines[-1] != "*** End Patch":
        raise ValueError("Missing *** End Patch.")
    i = 1
    while i < len(lines) - 1:
        match = re.fullmatch(r"\*\*\* (Add|Update) File: (.+)", lines[i])
        if not match:
            raise ValueError("Expected *** Update File: or *** Add File:; deletes and moves are not allowed.")
        create = match[1] == "Add"
        i += 1
        hunks = []
        while i < len(lines) - 1 and not lines[i].startswith("*** "):
            section = ""
            if not create and (lines[i] == "@@" or lines[i].startswith("@@ ")):
                section = lines[i][3:]
                i += 1
            start = i
            while i < len(lines) and lines[i] and lines[i][0] in ("+" if create else " +-"):
                i += 1
            rows = lines[start:i]
            if not any(row[0] != " " for row in rows):
                raise ValueError("Expected +/- lines in apply_patch hunk.")
            eof = not create and lines[i] == "*** End of File"
            if eof:
                i += 1
            hunks.append(Hunk(rows, section=section, eof=eof))
        if not hunks:
            raise ValueError("Missing apply_patch hunk.")
        yield FilePatch(match[2], create, hunks)


def parse_patch(patch: str) -> list[FilePatch]:
    if not isinstance(patch, str) or not patch or "\0" in patch:
        raise ValueError("Expected a non-empty text patch.")
    lines = patch.replace("\r\n", "\n").removesuffix("\n").split("\n")
    files = list(_apply_patch(lines) if lines[0] == "*** Begin Patch" else _unified(lines))
    if not files:
        raise ValueError("Patch contains no files.")
    return files


def patch_requires_write(patch: Optional[str]) -> bool:
    """For dispatch after hook rewriting; never infer permission from a regex."""
    if patch is None:
        return False
    try:
        return any(file.create for file in parse_patch(patch))
    except ValueError:
        return True
