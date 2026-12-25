"""Automated CI gate enforcing Mermaid complexity budgets and internal doc links.

Scans ``README.md`` and active ``docs/**/*.md`` files (excluding ``docs/archive/``
and pre-archive ``docs/phase20-design-spec.md``) to verify:

1. Every fenced ``mermaid`` block has at most ``MAX_MERMAID_BLOCKS`` (9) logical
   blocks (nodes in ``flowchart``/``graph``, participants/actors in
   ``sequenceDiagram``, states in ``stateDiagram*``, classes in ``classDiagram``,
   entities in ``erDiagram``).
2. Every relative internal Markdown link resolves to an existing file (and a valid
   heading anchor when ``#anchor`` is present).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote

REPO_ROOT = Path(__file__).resolve().parent.parent
MAX_MERMAID_BLOCKS = 9

# Files temporarily excluded while pre-archive.
EXCLUDED_ACTIVE_PATHS = frozenset(
    {
        Path("docs/phase20-design-spec.md"),
    }
)

_FENCE_OPEN_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_MERMAID_INIT_RE = re.compile(r"%%\{.*?\}%%", re.DOTALL)
_QUOTED_STRING_RE = re.compile(r'"(?:\\.|[^"\\])*"')
_INLINE_CODE_RE = re.compile(r"`[^`]+`")
_LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)]+)\)")
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_ATTR_ID_RE = re.compile(r"\s*\{#([A-Za-z0-9_.-]+)\}\s*$")
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")

_EXTERNAL_SCHEMES = (
    "http://",
    "https://",
    "mailto:",
    "tel:",
    "conversation://",
    "skill://",
    "data:",
    "file://",
)

# Keywords that start non-node directive lines inside flowchart/graph blocks.
_FLOWCHART_SKIP_PREFIXES = (
    "flowchart ",
    "graph ",
    "subgraph ",
    "end",
    "style ",
    "classdef ",
    "class ",
    "linkstyle ",
    "click ",
    "direction ",
    "accTitle:",
    "accDescr:",
    "accDescr ",
)

# Arrow / edge operators in flowchart/graph (ordered longest-first).
_FLOWCHART_EDGE_RE = re.compile(
    r"(?:"
    r"<-->|<==>|<-.->|"
    r"--\s*[^->\n]+?\s*-->|"
    r"==\s*[^=>\n]+?\s*==>|"
    r"-\.\s*[^.\n]+?\s*\.->|"
    r"-->\|[^|]*\||"
    r"===>\|[^|]*\||"
    r"-\.->\|[^|]*\||"
    r"-->|---|==>|\.\->|-\.->|-\.-|===|~~>|~~~|o--o|x--x|-->o|--o|--x"
    r")"
)

# Node token matcher: identifier optionally followed by Mermaid shape delimiters
# and optional :::className shorthand.
_FLOWCHART_NODE_RE = re.compile(
    r"^\s*([A-Za-z_][A-Za-z0-9_.-]*)"
    r"(?:"
    r"\(\(\(.*?\)\)\)|"
    r"\[\(.*?\)\]|"
    r"\(\[.*?\]\)|"
    r"\[\[.*?\]\]|"
    r"\(\(.*?\)\)|"
    r"\{\{.*?\}\}|"
    r"\[/.*?/\]|"
    r"\[\\.*?\\\]|"
    r"\[/.*?\\\]|"
    r"\[\\.*?/\]|"
    r"\[.*?\]|"
    r"\(.*?\)|"
    r"\{.*?\}|"
    r">.*?\]"
    r")?"
    r"(?::::[A-Za-z0-9_-]+)?"
    r"\s*$"
)

# Sequence diagram keywords that are not participant lines.
_SEQ_ID = r"[A-Za-z_][A-Za-z0-9_.]*(?:-[A-Za-z0-9_.]+)*"
_SEQ_PARTICIPANT_RE = re.compile(
    rf"^\s*(?:participant|actor)\s+({_SEQ_ID})(?:\s+as\s+.*)?$",
    re.IGNORECASE,
)
_SEQ_MSG_RE = re.compile(
    rf"^\s*({_SEQ_ID})\s*(?:<<-->>|<<->>|-->>|->>|-->|->|--x|-x|--\)|-\))\s*[+-]?({_SEQ_ID})\s*:",
)
_SEQ_SKIP_PREFIXES = (
    "sequencediagram",
    "autonumber",
    "note ",
    "loop ",
    "alt ",
    "else",
    "opt ",
    "par ",
    "and ",
    "critical ",
    "option ",
    "break ",
    "rect ",
    "end",
    "activate ",
    "deactivate ",
    "title ",
    "box ",
    "links ",
    "link ",
    "properties ",
    "details ",
    "create ",
    "destroy ",
)

# State diagram matchers.
_STATE_DECL_AS_RE = re.compile(
    r'^\s*state\s+"[^"]*"\s+as\s+([A-Za-z_][A-Za-z0-9_.-]*)(?:\s*\{)?\s*$',
    re.IGNORECASE,
)
_STATE_DECL_PLAIN_RE = re.compile(
    r"^\s*state\s+([A-Za-z_][A-Za-z0-9_.-]*)\s*(?:\{|<<[^>]+>>)?\s*$",
    re.IGNORECASE,
)
_STATE_EDGE_RE = re.compile(
    r"^\s*(\[\*\]|[A-Za-z_][A-Za-z0-9_.-]*)\s*-->\s*(\[\*\]|[A-Za-z_][A-Za-z0-9_.-]*)(?:\s*:.*)?$"
)
_STATE_DESC_RE = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_.-]*)\s*:\s*")

# Class diagram matchers.
_CLASS_DECL_RE = re.compile(r"^\s*class\s+([A-Za-z_][A-Za-z0-9_.-]*)(?:\s*~[^~]+~)?(?:\s*\{)?")
_CLASS_REL_RE = re.compile(
    r"^\s*([A-Za-z_][A-Za-z0-9_.-]*)\s*(?:\"[^\"]*\"\s*)?"
    r"(?:<\|--|--\|>|<\|\.\.|\.\.\|>|\*--|--\*|o--|--o|<--|-->|\.\.>|\.\.|--|<-->|<==>|==)"
    r"\s*(?:\"[^\"]*\"\s*)?([A-Za-z_][A-Za-z0-9_.-]*)"
)

# ER diagram matchers.
_ER_ENTITY_BLOCK_RE = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_.-]*)\s*\{")
_ER_REL_STRICT_RE = re.compile(
    r"^\s*([A-Za-z_][A-Za-z0-9_.-]*)\s+"
    r"(?:\|\||\|o|\|{|\}o|\}\|)\s*(?:--|\.\.)\s*(?:\|\||o\||{\||o\{|\|{)"
    r"\s+([A-Za-z_][A-Za-z0-9_.-]*)\s*:"
)


@dataclass(frozen=True)
class MermaidBlock:
    """One extracted fenced Mermaid diagram with source location."""

    path: Path
    start_line: int
    diagram_type: str
    content: str


@dataclass(frozen=True)
class MermaidParseResult:
    """Parsed logical block count and identifiers for one Mermaid block."""

    diagram_type: str
    ids: tuple[str, ...]

    @property
    def count(self) -> int:
        return len(self.ids)


@dataclass(frozen=True)
class MarkdownLink:
    """One extracted relative Markdown link with source location."""

    path: Path
    line: int
    raw_target: str


def _iter_active_markdown_files(root: Path = REPO_ROOT) -> list[Path]:
    """Return ``README.md`` and active ``docs/**/*.md`` excluding archive."""
    files: list[Path] = []
    readme = root / "README.md"
    if readme.is_file():
        files.append(readme)

    docs_dir = root / "docs"
    if docs_dir.is_dir():
        for md_file in sorted(docs_dir.rglob("*.md")):
            rel = md_file.relative_to(root)
            if rel.parts[:2] == ("docs", "archive"):
                continue
            if rel in EXCLUDED_ACTIVE_PATHS:
                continue
            files.append(md_file)
    return files


def extract_mermaid_blocks(path: Path, text: str) -> list[MermaidBlock]:
    """Extract all fenced ``mermaid`` blocks from a Markdown document."""
    blocks: list[MermaidBlock] = []
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        m = _FENCE_OPEN_RE.match(lines[i])
        if not m:
            i += 1
            continue
        fence_chars, info = m.group(1), m.group(2).strip().lower()
        fence_char = fence_chars[0]
        fence_len = len(fence_chars)
        start_line = i + 1
        body_lines: list[str] = []
        i += 1
        while i < len(lines):
            close_m = _FENCE_OPEN_RE.match(lines[i])
            if (
                close_m
                and close_m.group(1)[0] == fence_char
                and len(close_m.group(1)) >= fence_len
                and close_m.group(2).strip() == ""
            ):
                i += 1
                break
            body_lines.append(lines[i])
            i += 1
        if info == "mermaid" or info.startswith("mermaid "):
            content = "\n".join(body_lines)
            dtype = _detect_diagram_type(content)
            blocks.append(
                MermaidBlock(
                    path=path,
                    start_line=start_line,
                    diagram_type=dtype,
                    content=content,
                )
            )
    return blocks


def _clean_mermaid_lines(content: str) -> list[str]:
    """Strip init directives, ``%%`` comments, and blank lines."""
    stripped = _MERMAID_INIT_RE.sub("", content)
    cleaned: list[str] = []
    for raw in stripped.splitlines():
        line = raw.strip()
        if not line or line.startswith("%%"):
            continue
        # Remove inline trailing %% comment only outside quotes.
        if "%%" in line:
            no_quotes = _QUOTED_STRING_RE.sub(lambda m: " " * len(m.group(0)), line)
            idx = no_quotes.find("%%")
            if idx != -1:
                line = line[:idx].strip()
        if line:
            cleaned.append(line)
    return cleaned


def _detect_diagram_type(content: str) -> str:
    """Detect Mermaid diagram type from its first meaningful statement."""
    for line in _clean_mermaid_lines(content):
        first = line.split()[0].lower()
        if first in {"flowchart", "graph"}:
            return "flowchart"
        if first == "sequencediagram":
            return "sequenceDiagram"
        if first in {"statediagram", "statediagram-v2"}:
            return "stateDiagram"
        if first == "classdiagram":
            return "classDiagram"
        if first == "erdiagram":
            return "erDiagram"
        return first
    return "unknown"


def _extract_flowchart_ids(lines: list[str]) -> list[str]:
    """Count unique node IDs in a ``flowchart`` / ``graph`` diagram."""
    nodes: set[str] = set()
    subgraph_ids: set[str] = set()

    for line in lines:
        low = line.lower()
        if low.startswith("subgraph "):
            rest = line[len("subgraph ") :].strip()
            sg_m = re.match(r"^([A-Za-z_][A-Za-z0-9_.-]*)\s*(?:\[|\(|$)", rest)
            if sg_m:
                subgraph_ids.add(sg_m.group(1))
            continue

        # Handle inline semicolon-separated statements.
        for stmt in _split_outside_quotes(line, ";"):
            stmt = stmt.strip()
            if not stmt:
                continue
            stmt_low = stmt.lower()
            if stmt_low == "end" or any(stmt_low.startswith(p) for p in _FLOWCHART_SKIP_PREFIXES):
                continue

            # Replace edge operators outside quotes with a neutral separator.
            segments = _split_flowchart_edges(stmt)
            for seg in segments:
                # Split parallel node groups connected with `&` outside quotes.
                for part in _split_outside_quotes(seg, "&"):
                    part_clean = part.strip()
                    if not part_clean:
                        continue
                    node_m = _FLOWCHART_NODE_RE.match(part_clean)
                    if node_m:
                        node_id = node_m.group(1)
                        if node_id.lower() not in {"end", "subgraph"}:
                            nodes.add(node_id)

    # Exclude subgraph container IDs only when they aren't standalone nodes.
    return sorted(nodes - subgraph_ids)


def _split_outside_quotes(text: str, sep: str) -> list[str]:
    """Split *text* on single-char *sep* outside double quotes and brackets."""
    parts: list[str] = []
    buf: list[str] = []
    in_quotes = False
    depth_sq = 0
    depth_paren = 0
    depth_brace = 0
    escaped = False

    for ch in text:
        if escaped:
            buf.append(ch)
            escaped = False
            continue
        if ch == "\\" and in_quotes:
            buf.append(ch)
            escaped = True
            continue
        if ch == '"':
            in_quotes = not in_quotes
            buf.append(ch)
            continue
        if not in_quotes:
            if ch == "[":
                depth_sq += 1
            elif ch == "]":
                depth_sq = max(0, depth_sq - 1)
            elif ch == "(":
                depth_paren += 1
            elif ch == ")":
                depth_paren = max(0, depth_paren - 1)
            elif ch == "{":
                depth_brace += 1
            elif ch == "}":
                depth_brace = max(0, depth_brace - 1)
            elif ch == sep and depth_sq == 0 and depth_paren == 0 and depth_brace == 0:
                parts.append("".join(buf))
                buf = []
                continue
        buf.append(ch)
    parts.append("".join(buf))
    return parts


def _split_flowchart_edges(stmt: str) -> list[str]:
    """Split a flowchart statement on edge operators outside quotes/brackets."""
    masked_chars = list(stmt)
    in_quotes = False
    depth_sq = 0
    depth_paren = 0
    depth_brace = 0
    escaped = False

    for idx, ch in enumerate(stmt):
        if escaped:
            masked_chars[idx] = "X"
            escaped = False
            continue
        if ch == "\\" and in_quotes:
            masked_chars[idx] = "X"
            escaped = True
            continue
        if ch == '"':
            in_quotes = not in_quotes
            masked_chars[idx] = "X"
            continue
        if in_quotes:
            masked_chars[idx] = "X"
            continue
        if ch == "[":
            depth_sq += 1
            masked_chars[idx] = "X"
        elif ch == "]":
            depth_sq = max(0, depth_sq - 1)
            masked_chars[idx] = "X"
        elif ch == "(":
            depth_paren += 1
            masked_chars[idx] = "X"
        elif ch == ")":
            depth_paren = max(0, depth_paren - 1)
            masked_chars[idx] = "X"
        elif ch == "{":
            depth_brace += 1
            masked_chars[idx] = "X"
        elif ch == "}":
            depth_brace = max(0, depth_brace - 1)
            masked_chars[idx] = "X"
        elif depth_sq > 0 or depth_paren > 0 or depth_brace > 0:
            masked_chars[idx] = "X"

    masked = "".join(masked_chars)
    segments: list[str] = []
    pos = 0
    for match in _FLOWCHART_EDGE_RE.finditer(masked):
        segments.append(stmt[pos : match.start()])
        pos = match.end()
    segments.append(stmt[pos:])
    return segments


def _extract_sequence_ids(lines: list[str]) -> list[str]:
    """Count unique participants/actors in a ``sequenceDiagram``."""
    participants: set[str] = set()
    for line in lines:
        low = line.lower()
        p_m = _SEQ_PARTICIPANT_RE.match(line)
        if p_m:
            participants.add(p_m.group(1))
            continue
        if any(low.startswith(prefix) for prefix in _SEQ_SKIP_PREFIXES):
            continue
        msg_m = _SEQ_MSG_RE.match(line)
        if msg_m:
            src = msg_m.group(1)
            dst = msg_m.group(2).lstrip("+-")
            participants.add(src)
            participants.add(dst)
    return sorted(participants)


def _extract_state_ids(lines: list[str]) -> list[str]:
    """Count unique states in a ``stateDiagram`` / ``stateDiagram-v2``."""
    states: set[str] = set()
    composite_ids: set[str] = set()

    for line in lines:
        low = line.lower()
        if (
            low.startswith("statediagram")
            or low.startswith("direction ")
            or low == "}"
            or low == "--"
            or low.startswith("note ")
            or low == "end note"
            or low.startswith("classdef ")
            or low.startswith("class ")
        ):
            continue

        decl_as = _STATE_DECL_AS_RE.match(line)
        if decl_as:
            sid = decl_as.group(1)
            if line.rstrip().endswith("{"):
                composite_ids.add(sid)
            else:
                states.add(sid)
            continue

        decl_plain = _STATE_DECL_PLAIN_RE.match(line)
        if decl_plain:
            sid = decl_plain.group(1)
            if line.rstrip().endswith("{"):
                composite_ids.add(sid)
            else:
                states.add(sid)
            continue

        edge_m = _STATE_EDGE_RE.match(line)
        if edge_m:
            for endpoint in (edge_m.group(1), edge_m.group(2)):
                if endpoint != "[*]":
                    states.add(endpoint)
            continue

        desc_m = _STATE_DESC_RE.match(line)
        if desc_m and desc_m.group(1).lower() not in {"note", "title"}:
            states.add(desc_m.group(1))

    return sorted(states - composite_ids)


def _extract_class_ids(lines: list[str]) -> list[str]:
    """Count unique classes in a ``classDiagram``."""
    classes: set[str] = set()
    for line in lines:
        low = line.lower()
        if (
            low.startswith("classdiagram")
            or low.startswith("namespace ")
            or low.startswith("note ")
            or low.startswith("direction ")
            or low.startswith("style ")
            or low.startswith("classdef ")
            or low.startswith("cssclass ")
            or low.startswith("click ")
            or low == "}"
        ):
            continue
        decl_m = _CLASS_DECL_RE.match(line)
        if decl_m:
            classes.add(decl_m.group(1))
            continue
        rel_m = _CLASS_REL_RE.match(line)
        if rel_m:
            classes.add(rel_m.group(1))
            classes.add(rel_m.group(2))
    return sorted(classes)


def _extract_er_ids(lines: list[str]) -> list[str]:
    """Count unique entities in an ``erDiagram``."""
    entities: set[str] = set()
    in_entity_body = False
    for line in lines:
        low = line.lower()
        if low.startswith("erdiagram"):
            continue
        if in_entity_body:
            if line == "}":
                in_entity_body = False
            continue
        block_m = _ER_ENTITY_BLOCK_RE.match(line)
        if block_m:
            entities.add(block_m.group(1))
            if not line.endswith("}"):
                in_entity_body = True
            continue
        rel_m = _ER_REL_STRICT_RE.match(line)
        if rel_m:
            entities.add(rel_m.group(1))
            entities.add(rel_m.group(2))
    return sorted(entities)


def count_mermaid_blocks(content: str) -> MermaidParseResult:
    """Parse a Mermaid diagram body and return its logical block IDs."""
    lines = _clean_mermaid_lines(content)
    dtype = _detect_diagram_type(content)
    if dtype == "flowchart":
        return MermaidParseResult(dtype, tuple(_extract_flowchart_ids(lines)))
    if dtype == "sequenceDiagram":
        return MermaidParseResult(dtype, tuple(_extract_sequence_ids(lines)))
    if dtype == "stateDiagram":
        return MermaidParseResult(dtype, tuple(_extract_state_ids(lines)))
    if dtype == "classDiagram":
        return MermaidParseResult(dtype, tuple(_extract_class_ids(lines)))
    if dtype == "erDiagram":
        return MermaidParseResult(dtype, tuple(_extract_er_ids(lines)))
    return MermaidParseResult(dtype, ())


def _strip_code_from_markdown(text: str) -> list[tuple[int, str]]:
    """Return ``(1-based line, text)`` pairs outside fenced code blocks."""
    result: list[tuple[int, str]] = []
    in_fence = False
    fence_char = ""
    fence_len = 0
    for idx, line in enumerate(text.splitlines(), start=1):
        m = _FENCE_OPEN_RE.match(line)
        if not in_fence and m:
            in_fence = True
            fence_char = m.group(1)[0]
            fence_len = len(m.group(1))
            continue
        if in_fence:
            if (
                m
                and m.group(1)[0] == fence_char
                and len(m.group(1)) >= fence_len
                and m.group(2).strip() == ""
            ):
                in_fence = False
            continue
        result.append((idx, line))
    return result


def extract_markdown_links(path: Path, text: str) -> list[MarkdownLink]:
    """Extract Markdown links outside fenced code blocks and inline code."""
    links: list[MarkdownLink] = []
    for line_no, line in _strip_code_from_markdown(text):
        cleaned = _INLINE_CODE_RE.sub("", line)
        for match in _LINK_RE.finditer(cleaned):
            raw = match.group(1).strip()
            # Drop optional link title: path.md "Title"
            if raw.startswith("<") and ">" in raw:
                target = raw[1 : raw.index(">")].strip()
            else:
                target = raw.split()[0] if raw else ""
            if not target or target.lower().startswith(_EXTERNAL_SCHEMES):
                continue
            links.append(MarkdownLink(path=path, line=line_no, raw_target=target))
    return links


def slugify_heading(heading: str) -> str:
    """Slugify a Markdown heading matching Python-Markdown / MkDocs TOC rules."""
    text = _HTML_TAG_RE.sub("", heading)
    text = _INLINE_CODE_RE.sub(lambda m: m.group(0)[1:-1], text)
    text = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", text)
    text = text.strip().lower()
    # Replace non-word/non-hyphen/non-space punctuation (keep unicode letters/digits).
    text = re.sub(r"[^\w\s-]", "", text)
    text = re.sub(r"[\s]+", "-", text)
    text = re.sub(r"-{2,}", "-", text)
    return text.strip("-")


def collect_heading_anchors(text: str) -> set[str]:
    """Collect all valid MkDocs heading anchors (incl. explicit ``{#id}``)."""
    anchors: set[str] = set()
    seen: dict[str, int] = {}
    for _, line in _strip_code_from_markdown(text):
        m = _HEADING_RE.match(line)
        if not m:
            continue
        heading_text = m.group(2).strip()
        attr_m = _ATTR_ID_RE.search(heading_text)
        if attr_m:
            anchors.add(attr_m.group(1))
            heading_text = heading_text[: attr_m.start()].strip()
        slug = slugify_heading(heading_text)
        if not slug:
            continue
        count = seen.get(slug, 0)
        if count == 0:
            anchors.add(slug)
        else:
            anchors.add(f"{slug}_{count}")
            anchors.add(f"{slug}-{count}")
        seen[slug] = count + 1
    return anchors


def check_mermaid_budget(files: list[Path], *, max_blocks: int = MAX_MERMAID_BLOCKS) -> list[str]:
    """Return human-readable failure messages for any Mermaid block > *max_blocks*."""
    failures: list[str] = []
    for path in files:
        text = path.read_text(encoding="utf-8")
        for block in extract_mermaid_blocks(path, text):
            parsed = count_mermaid_blocks(block.content)
            if parsed.count > max_blocks:
                rel = path.relative_to(REPO_ROOT) if path.is_relative_to(REPO_ROOT) else path
                failures.append(
                    f"{rel}:{block.start_line} ({parsed.diagram_type}): "
                    f"{parsed.count} logic blocks > max {max_blocks}; "
                    f"ids={list(parsed.ids)}"
                )
    return failures


def check_internal_links(files: list[Path], *, root: Path = REPO_ROOT) -> list[str]:
    """Return human-readable failure messages for broken relative links/anchors."""
    failures: list[str] = []
    anchor_cache: dict[Path, set[str]] = {}

    def _anchors_for(target_file: Path) -> set[str]:
        if target_file not in anchor_cache:
            anchor_cache[target_file] = collect_heading_anchors(
                target_file.read_text(encoding="utf-8")
            )
        return anchor_cache[target_file]

    for path in files:
        text = path.read_text(encoding="utf-8")
        rel = path.relative_to(root) if path.is_relative_to(root) else path
        for link in extract_markdown_links(path, text):
            target = unquote(link.raw_target)
            file_part, sep, anchor = target.partition("#")
            if not file_part:
                target_file = path
            else:
                target_file = (path.parent / file_part).resolve()
                if not target_file.exists():
                    failures.append(
                        f"{rel}:{link.line}: broken link '{link.raw_target}' "
                        f"(missing file {target_file})"
                    )
                    continue
            if sep and anchor and target_file.is_file() and target_file.suffix == ".md":
                anchors = _anchors_for(target_file)
                if anchor not in anchors:
                    t_rel = (
                        target_file.relative_to(root)
                        if target_file.is_relative_to(root)
                        else target_file
                    )
                    failures.append(
                        f"{rel}:{link.line}: broken anchor '{link.raw_target}' "
                        f"(missing #{anchor} in {t_rel})"
                    )
    return failures


# Unit tests for the Mermaid node-counting parser and link checker.


def test_flowchart_counts_nodes_and_ignores_subgraphs_and_directives() -> None:
    diagram = """
    %% Top comment
    flowchart TD
        subgraph GroupA ["Container A"]
            A["Node A"] -->|"ok"| B(Node B) & C{Check?}
        end
        C -- "yes" --> D[(DB)]
        C -. "no" .-> E([End]):::done
        style D fill:#111
        classDef done stroke:#0f0
        click A "https://example.com"
        %% Trailing comment
    """
    res = count_mermaid_blocks(diagram)
    assert res.diagram_type == "flowchart"
    assert res.ids == ("A", "B", "C", "D", "E")
    assert res.count == 5


def test_flowchart_boundary_nine_passes_ten_fails(tmp_path: Path) -> None:
    nine = "flowchart LR\n" + "\n".join(f'N{i}["{i}"] --> N{i + 1}["{i + 1}"]' for i in range(1, 9))
    ten = nine + '\nN9 --> N10["10"]\n'

    p_ok = tmp_path / "ok.md"
    p_ok.write_text(f"```mermaid\n{nine}\n```\n", encoding="utf-8")
    assert check_mermaid_budget([p_ok]) == []

    p_bad = tmp_path / "bad.md"
    p_bad.write_text(f"```mermaid\n{ten}\n```\n", encoding="utf-8")
    failures = check_mermaid_budget([p_bad])
    assert len(failures) == 1
    assert "10 logic blocks > max 9" in failures[0]
    assert "N10" in failures[0]


def test_sequence_diagram_counts_declared_and_implicit_participants() -> None:
    diagram = """
    sequenceDiagram
        autonumber
        actor P as Principal
        participant GW as Gateway
        Note over P,GW: Check flow
        loop Retry
            P->>GW: send
            GW-->>Dagu: forward
        end
        alt ok
            Dagu-->>GW: done
        end
    """
    res = count_mermaid_blocks(diagram)
    assert res.diagram_type == "sequenceDiagram"
    assert res.ids == ("Dagu", "GW", "P")
    assert res.count == 3


def test_state_diagram_ignores_start_end_and_composite_containers() -> None:
    diagram = """
    stateDiagram-v2
        [*] --> Idle
        state "Active Work" as Active {
            Running --> Verifying
            Verifying --> Running : retry
        }
        Active --> Done
        Done --> [*]
    """
    res = count_mermaid_blocks(diagram)
    assert res.diagram_type == "stateDiagram"
    assert res.ids == ("Done", "Idle", "Running", "Verifying")
    assert res.count == 4


def test_class_and_er_diagram_counting() -> None:
    cls_diag = """
    classDiagram
        class Gateway {
            +dispatch()
        }
        Gateway --> DecisionEngine : uses
        DecisionEngine ..> AuditLog
    """
    cls_res = count_mermaid_blocks(cls_diag)
    assert cls_res.diagram_type == "classDiagram"
    assert cls_res.ids == ("AuditLog", "DecisionEngine", "Gateway")

    er_diag = """
    erDiagram
        CARD ||--o{ EVIDENCE : has
        CARD {
            string id
        }
        EVIDENCE }o--|| PLAN : verifies
    """
    er_res = count_mermaid_blocks(er_diag)
    assert er_res.diagram_type == "erDiagram"
    assert er_res.ids == ("CARD", "EVIDENCE", "PLAN")


def test_link_and_anchor_checker_ignores_code_and_catches_errors(tmp_path: Path) -> None:
    target = tmp_path / "target.md"
    target.write_text("# Top\n\n## Alpha Beta\n\n### Custom {#my-id}\n", encoding="utf-8")

    doc = tmp_path / "doc.md"
    doc.write_text(
        "\n".join(
            [
                "# Doc",
                "",
                "Good: [t](target.md#alpha-beta), [c](target.md#my-id), [s](#doc).",
                "External: [web](https://example.com) [mail](mailto:a@b.c).",
                "Inline code: `[skip](missing.md)`.",
                "```markdown",
                "[fenced](also-missing.md)",
                "```",
                "Bad file: [nope](missing.md).",
                "Bad anchor: [bad](target.md#does-not-exist).",
            ]
        ),
        encoding="utf-8",
    )

    failures = check_internal_links([doc, target], root=tmp_path)
    assert len(failures) == 2
    assert any("missing.md" in f for f in failures)
    assert any("#does-not-exist" in f for f in failures)


# Active repository documentation gates.


def test_active_docs_mermaid_budget() -> None:
    failures = check_mermaid_budget(_iter_active_markdown_files())
    assert not failures, "Mermaid diagrams exceed 9 logic blocks:\n" + "\n".join(failures)


def test_active_docs_internal_links() -> None:
    failures = check_internal_links(_iter_active_markdown_files())
    assert not failures, "Broken internal doc links/anchors:\n" + "\n".join(failures)
