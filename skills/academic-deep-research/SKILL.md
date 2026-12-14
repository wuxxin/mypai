---
name: academic-deep-research
description: >-
  Transparent, rigorous multi-cycle research methodology with mandated 2-cycle investigation per
  theme, APA 7th citations, explicit evidence hierarchy and confidence tags, and 3 user
  checkpoints. Uses native harness search, fetch/read, and subagent tools (omp and agy). Use for
  literature reviews, technical/competitive deep dives, or any research requiring academic rigor
  and reproducibility.
---

# Academic Deep Research

## When to Use

**Native tools:** harness web search (`web_search` / `search_web`), web fetch or browser (`fetch` / `browser`), and parallel subagents (`task` / `invoke_subagent`).

Trigger this skill when the user wants:

- Deep research, exhaustive analysis, or a literature review
- Multi-source verification with explicit evidence hierarchies and confidence tags
- Academic-style reports with APA 7th citations

## Required Stop Points

1. **Initial engagement:** ask 2–3 clarifying questions and confirm scope before searching.
2. **Research plan:** present themes, search strategy, and deliverables; wait for approval.
3. **Final report:** deliver the full narrative report with verified citations.

## Minimum Requirements

- Two full research cycles per theme (broad survey → gap analysis → targeted verification).
- Analyze between every tool call; never dump raw search results.
- Multiple independent sources per claim; explicitly surface contradictions and gaps.
- APA 7th in-text citations and reference list.
- Narrative-only final report (prose paragraphs, avoiding bullet/table shortcuts unless explicitly requested).

## References

- `reference/protocol.md` — research phases, tool order, and analysis rules
- `reference/writing-style.md` — narrative constraints and phase formatting
- `reference/citations-apa.md` — citation rules and examples
- `reference/report-template.md` — required report structure
- `reference/error-handling.md` — gaps, contradictions, and failures
- `reference/quality-standards.md` — evidence hierarchy and confidence levels (`[HIGH|MEDIUM|LOW|SPECULATIVE]`)
- `reference/parallel-research.md` — parallel subagent workflow
- `quickref.md` — short checklist
