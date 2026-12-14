# Parallel Research with Subagents

Use parallel subagents (`task` in `omp`, `invoke_subagent` with `research` / `flash` in `agy`) when research themes are independent.

## When to Use

- Themes do not depend on each other.
- Time constraints require parallel coverage.
- Context budget benefits from isolating per-theme search logs.

## Workflow

1. Launch one read-only research subagent per independent theme with explicit instructions for two search-gap-synthesis cycles.
2. Require each subagent to return findings, confidence tags (`[HIGH|MEDIUM|LOW|SPECULATIVE]`), gaps/contradictions, and APA-ready source URLs/dates.
3. Cross-check and integrate results across themes in the main synthesis pass.

## Example

```text
Theme A: Architecture & performance benchmarks
-> delegate(role="Theme A Researcher", prompt="Research with 2 cycles... return findings, confidence tags, gaps, sources")

Theme B: Security & threat model
-> delegate(role="Theme B Researcher", prompt="Research with 2 cycles... return findings, confidence tags, gaps, sources")
```
