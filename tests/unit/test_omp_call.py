"""Unit tests for LifeOS v10 `StartupContext.ts` system prompt loading in `omp_call`."""

from __future__ import annotations

from pathlib import Path

import pytest

from mypai.cli.omp_call import (
    OmpCallOptions,
    _collect_system_prompt,
    _strip_yaml_frontmatter,
    main,
)


def _write_rel(root: Path, rel: str, content: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def test_strip_yaml_frontmatter_handles_lf_crlf_empty_and_preserves_body_rules() -> None:
    assert _strip_yaml_frontmatter("---\nlast_reviewed: 2026-12-21\n---\n# Title\nBody\n") == (
        "# Title\nBody"
    )
    assert _strip_yaml_frontmatter("---\r\nfoo: bar\r\n---\r\nBody\r\n") == "Body"
    assert _strip_yaml_frontmatter("---\n---\nAfter empty\n") == "After empty"
    assert _strip_yaml_frontmatter("---\nonly: frontmatter\n---") == ""
    assert _strip_yaml_frontmatter("# No Frontmatter\n---\nHorizontal rule\n") == (
        "# No Frontmatter\n---\nHorizontal rule"
    )


def test_collect_system_prompt_loads_v10_startup_files_in_order_with_frontmatter_stripped(
    tmp_path: Path,
) -> None:
    lifeos_dir = tmp_path / "LIFEOS"
    _write_rel(
        lifeos_dir,
        "CONSTITUTION.md",
        "---\nversion: 10.0.311.1\nlast_reviewed: 2026-12-21\n---\n# Constitution\nRule 1\n---\nRule 2\n",
    )
    _write_rel(
        lifeos_dir,
        "USER/PRINCIPAL/PRINCIPAL_IDENTITY.md",
        "---\nkind: principal\n---\nPrincipal details\n",
    )
    _write_rel(
        lifeos_dir,
        "USER/DIGITAL_ASSISTANT/DA_IDENTITY.md",
        "DA details without frontmatter\n",
    )
    _write_rel(
        lifeos_dir,
        "USER/CONFIG/PREFERENCES.md",
        "---\nscope: user\n---\n## Routing\nPrefer local\n",
    )
    append_sys = _write_rel(
        tmp_path, "LIFEOS_OMP_APPEND_SYSTEM.md", "## Harness Operating Contract\n"
    )
    extra_file = _write_rel(tmp_path, "extra.md", "Extra file prompt\n")

    opts = OmpCallOptions(
        llm_mode="local",
        lifeos=True,
        append_prompt_files=[str(extra_file)],
        append_prompt_texts=["Inline tail"],
    )
    env = {
        "LIFEOS_DIR": str(lifeos_dir),
        "LIFEOS_OMP_APPEND_SYSTEM": str(append_sys),
    }

    prompt = _collect_system_prompt(opts, env)
    expected = "\n\n".join(
        [
            "<!-- LIFEOS/CONSTITUTION.md -->\n# Constitution\nRule 1\n---\nRule 2",
            "<!-- LIFEOS/USER/PRINCIPAL/PRINCIPAL_IDENTITY.md -->\nPrincipal details",
            "<!-- LIFEOS/USER/DIGITAL_ASSISTANT/DA_IDENTITY.md -->\nDA details without frontmatter",
            "<!-- LIFEOS/USER/CONFIG/PREFERENCES.md -->\n## Routing\nPrefer local",
            "## Harness Operating Contract",
            "Extra file prompt",
            "Inline tail",
        ]
    )
    assert prompt == expected
    assert "last_reviewed:" not in prompt
    assert "kind: principal" not in prompt
    assert "scope: user" not in prompt


def test_collect_system_prompt_skips_absent_optional_identity_files(tmp_path: Path) -> None:
    lifeos_dir = tmp_path / "LIFEOS"
    _write_rel(lifeos_dir, "CONSTITUTION.md", "Constitution body\n")
    _write_rel(lifeos_dir, "USER/CONFIG/PREFERENCES.md", "Preferences body\n")
    append_sys = _write_rel(tmp_path, "LIFEOS_OMP_APPEND_SYSTEM.md", "Harness contract\n")

    opts = OmpCallOptions(llm_mode="local", lifeos=True)
    env = {
        "LIFEOS_DIR": str(lifeos_dir),
        "LIFEOS_OMP_APPEND_SYSTEM": str(append_sys),
    }

    prompt = _collect_system_prompt(opts, env)
    assert prompt == "\n\n".join(
        [
            "<!-- LIFEOS/CONSTITUTION.md -->\nConstitution body",
            "<!-- LIFEOS/USER/CONFIG/PREFERENCES.md -->\nPreferences body",
            "Harness contract",
        ]
    )


def test_collect_system_prompt_fails_closed_without_constitution_even_if_v8_prompt_exists(
    tmp_path: Path,
) -> None:
    lifeos_dir = tmp_path / "LIFEOS"
    # Legacy v8 file must never be silently read as a fallback.
    _write_rel(lifeos_dir, "LIFEOS_SYSTEM_PROMPT.md", "LEGACY V8 PROMPT\n")
    _write_rel(lifeos_dir, "USER/CONFIG/PREFERENCES.md", "Preferences body\n")
    append_sys = _write_rel(tmp_path, "LIFEOS_OMP_APPEND_SYSTEM.md", "Harness contract\n")

    opts = OmpCallOptions(llm_mode="local", lifeos=True)
    env = {
        "LIFEOS_DIR": str(lifeos_dir),
        "LIFEOS_OMP_APPEND_SYSTEM": str(append_sys),
    }

    with pytest.raises(FileNotFoundError, match="CONSTITUTION.md"):
        _collect_system_prompt(opts, env)


def test_collect_system_prompt_fails_closed_when_preferences_or_append_missing(
    tmp_path: Path,
) -> None:
    lifeos_dir = tmp_path / "LIFEOS"
    _write_rel(lifeos_dir, "CONSTITUTION.md", "Constitution body\n")
    append_sys = _write_rel(tmp_path, "LIFEOS_OMP_APPEND_SYSTEM.md", "Harness contract\n")

    opts = OmpCallOptions(llm_mode="local", lifeos=True)
    env = {
        "LIFEOS_DIR": str(lifeos_dir),
        "LIFEOS_OMP_APPEND_SYSTEM": str(append_sys),
    }

    with pytest.raises(FileNotFoundError, match="PREFERENCES.md"):
        _collect_system_prompt(opts, env)

    _write_rel(lifeos_dir, "USER/CONFIG/PREFERENCES.md", "Preferences body\n")
    env["LIFEOS_OMP_APPEND_SYSTEM"] = str(tmp_path / "missing-append.md")
    with pytest.raises(FileNotFoundError, match="missing-append.md"):
        _collect_system_prompt(opts, env)


def test_collect_system_prompt_no_lifeos_prompt_and_help_text(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    opts = OmpCallOptions(
        llm_mode="local",
        lifeos=True,
        no_lifeos_prompt=True,
        append_prompt_texts=["Controller override"],
    )
    prompt = _collect_system_prompt(opts, {"LIFEOS_DIR": str(tmp_path / "nonexistent")})
    assert prompt == "Controller override"

    assert main(["--help"]) == 0
    help_out = capsys.readouterr().out
    assert "CONSTITUTION.md" in help_out
    assert "LIFEOS_SYSTEM_PROMPT.md" not in help_out
