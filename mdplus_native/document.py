"""Markdown adaptation for the native editor experiment.

Qt owns ordinary rich text. MDPlus keeps formula/diagram source separately in
text-format properties and restores it explicitly when serializing. This is a
bounded prototype, not a general replacement for the production Markdown AST.
"""

from __future__ import annotations

from dataclasses import dataclass
import re
import uuid


@dataclass(frozen=True)
class SpecialNode:
    kind: str
    source: str
    display: bool = True
    raw: str = ""

    def markdown(self) -> str:
        if self.raw:
            return self.raw
        if self.kind == "mermaid":
            # Choose a fence which cannot be terminated by the document itself.
            runs = re.findall(r"`+", self.source)
            fence = "`" * max(3, 1 + max(map(len, runs), default=0))
            return f"{fence}mermaid\n{self.source}\n{fence}"
        if self.display:
            return f"$$\n{self.source}\n$$"
        return f"${self.source}$"


_FENCE = re.compile(r"^( {0,3})(`{3,}|~{3,})([^\r\n]*)$")


def _escaped(text: str, at: int) -> bool:
    previous = at - 1
    while previous >= 0 and text[previous] == "\\":
        previous -= 1
    return (at - previous - 1) % 2 == 1


def extract_specials(source: str) -> tuple[str, dict[str, SpecialNode]]:
    """Replace supported special syntax with unambiguous, ordinary-word tokens.

    Fenced code and inline backtick spans are skipped. Exact input is retained by
    the editor while untouched; this tokenizer deliberately does not claim to
    implement all CommonMark container/HTML edge cases.
    """

    nodes: dict[str, SpecialNode] = {}
    prefix = "MDPLUSOBJECT" + uuid.uuid4().hex.upper()

    def remember(node: SpecialNode) -> str:
        token = prefix + str(len(nodes)) + "END"
        nodes[token] = node
        return token

    def inline(line: str) -> str:
        output: list[str] = []
        at = 0
        while at < len(line):
            if line[at] == "`" and not _escaped(line, at):
                end_run = at + 1
                while end_run < len(line) and line[end_run] == "`":
                    end_run += 1
                delimiter = line[at:end_run]
                close = line.find(delimiter, end_run)
                if close >= 0:
                    output.append(line[at : close + len(delimiter)])
                    at = close + len(delimiter)
                    continue
                output.append(delimiter)
                at = end_run
                continue
            if (
                line[at] == "$"
                and not _escaped(line, at)
                and at + 1 < len(line)
                and not line[at + 1].isspace()
                and line[at + 1] != "$"
            ):
                close = at + 1
                while close < len(line):
                    if (
                        line[close] == "$"
                        and not _escaped(line, close)
                        and not line[close - 1].isspace()
                    ):
                        raw = line[at : close + 1]
                        output.append(
                            remember(SpecialNode("math", raw[1:-1], False, raw))
                        )
                        at = close + 1
                        break
                    close += 1
                else:
                    output.append(line[at])
                    at += 1
                continue
            output.append(line[at])
            at += 1
        return "".join(output)

    lines = source.splitlines(keepends=True)
    output: list[str] = []
    at = 0
    while at < len(lines):
        line = lines[at]
        stripped = line.rstrip("\r\n")
        fence = _FENCE.match(stripped)
        if fence:
            delimiter = fence.group(2)
            closing = re.compile(
                rf"^ {{0,3}}{re.escape(delimiter[0])}{{{len(delimiter)},}}\s*$"
            )
            end = at + 1
            while end < len(lines) and not closing.match(
                lines[end].rstrip("\r\n")
            ):
                end += 1
            # CommonMark permits an unclosed fence through end of document.
            raw = "".join(lines[at : min(end + 1, len(lines))])
            info = fence.group(3).strip().split()
            if info and info[0].lower() == "mermaid":
                code = "".join(lines[at + 1 : end]).rstrip("\r\n")
                token = remember(
                    SpecialNode("mermaid", code, True, raw.rstrip("\r\n"))
                )
                output.append(token + "\n\n")
            else:
                output.append(raw)
            at = min(end + 1, len(lines))
            continue

        block = re.match(r"^ {0,3}\$\$(.*)$", stripped)
        if block:
            rest = block.group(1)
            if rest.endswith("$$") and len(rest) >= 2:
                code = rest[:-2]
                raw = stripped.strip()
                output.append(
                    remember(SpecialNode("math", code, True, raw)) + "\n\n"
                )
                at += 1
                continue
            if not rest.strip():
                end = at + 1
                while end < len(lines) and not re.match(
                    r"^ {0,3}\$\$\s*$", lines[end].rstrip("\r\n")
                ):
                    end += 1
                if end < len(lines):
                    raw = "".join(lines[at : end + 1]).rstrip("\r\n")
                    code = "".join(lines[at + 1 : end]).rstrip("\r\n")
                    output.append(
                        remember(SpecialNode("math", code, True, raw)) + "\n\n"
                    )
                    at = end + 1
                    continue
        output.append(inline(line))
        at += 1
    return "".join(output), nodes


def utf16_length(text: str) -> int:
    """QTextCursor positions use UTF-16 units, including surrogate pairs."""

    return len(text.encode("utf-16-le")) // 2
