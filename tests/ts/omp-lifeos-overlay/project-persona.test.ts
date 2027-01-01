import { describe, expect, test } from "bun:test";
import { chmodSync, existsSync, mkdtempSync, readFileSync, rmSync, statSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import {
  DEFAULT_ALLOWED_HEADINGS,
  GENERATED_HEADER,
  extractAllowedSections,
  projectPersonaMarkdown,
  runCli,
  stripYamlFrontmatter,
} from "../../../src/omp-lifeos-overlay/LIFEOS/TOOLS/ProjectPersona.ts";

const SAMPLE_DA_IDENTITY = `---
name: FixtureAssistant
principal: FixturePrincipal
voice_id: sample-voice
last_reviewed: 2026-12-21
---

# Digital Assistant Identity

Private top-level biographical intro mentioning FixturePrincipal and home address.

## Vibe

Calm, grounded, and direct.

## Relationship

Works closely with FixturePrincipal in Vienna; private family context and calendar details.

### Shared History

Never project this nested section.

## Nature

Curious, pragmatic engineering peer.

## Was mich ausmacht

Klare Kante, keine Floskeln.

## Personality

Steady under pressure.

### Relationship

Nested relationship note that must stay excluded even under Personality.

### Working Style Detail

Always prefers verifiable diffs over speculation.

## TELOS

Private long-term personal goals and financial targets.

## Diction, Language and Expression

Mirror the user's language naturally and keep code fences intact:

\`\`\`bash
# This bash comment inside a code fence is not a heading
echo "still inside section"
\`\`\`

## Writing Style

Concise prose without filler.

## Working Pact

Verify before claiming done.

## Autonomy

Act cleanly within explicit boundaries.
`;

describe("ProjectPersona.ts local non-PII persona projection", () => {
  test("stripYamlFrontmatter strips leading LF/CRLF frontmatter only", () => {
    expect(stripYamlFrontmatter("---\nfoo: bar\n---\n# Body\n")).toBe("# Body\n");
    expect(stripYamlFrontmatter("---\r\nfoo: bar\r\n---\r\nBody\r\n")).toBe("Body\r\n");
    expect(stripYamlFrontmatter("# No FM\n---\nRule\n")).toBe("# No FM\n---\nRule\n");
  });

  test("extractAllowedSections keeps all allowlisted headings and excludes preamble, Relationship, and TELOS", () => {
    const { sections, matchedHeadings } = extractAllowedSections(SAMPLE_DA_IDENTITY);
    expect(matchedHeadings).toEqual([...DEFAULT_ALLOWED_HEADINGS]);
    expect(sections.length).toBe(DEFAULT_ALLOWED_HEADINGS.length);

    const { content } = projectPersonaMarkdown(SAMPLE_DA_IDENTITY);
    expect(content.startsWith(`${GENERATED_HEADER}\n\n`)).toBe(true);

    // YAML frontmatter & private sections must be completely absent
    expect(content).not.toContain("last_reviewed:");
    expect(content).not.toContain("FixtureAssistant");
    expect(content).not.toContain("FixturePrincipal");
    expect(content).not.toContain("Vienna");
    expect(content).not.toContain("Shared History");
    expect(content).not.toContain("Nested relationship note");
    expect(content).not.toContain("## Relationship");
    expect(content).not.toContain("## TELOS");
    expect(content).not.toContain("financial targets");

    // Allowlisted sections, benign nested subheadings, and fenced code blocks survive
    expect(content).toContain("## Vibe\n\nCalm, grounded, and direct.");
    expect(content).toContain("## Was mich ausmacht\n\nKlare Kante, keine Floskeln.");
    expect(content).toContain("### Working Style Detail\n\nAlways prefers verifiable diffs");
    expect(content).toContain('# This bash comment inside a code fence is not a heading');
    expect(content).toContain('echo "still inside section"');
    expect(content).toContain("## Autonomy\n\nAct cleanly within explicit boundaries.");
  });

  test("projectPersonaMarkdown respects custom --headings allowlist and fails closed when none match", () => {
    const { content, matchedHeadings } = projectPersonaMarkdown(SAMPLE_DA_IDENTITY, [
      "vibe",
      "Writing Style",
    ]);
    expect(matchedHeadings).toEqual(["Vibe", "Writing Style"]);
    expect(content).toContain("## Vibe");
    expect(content).toContain("## Writing Style");
    expect(content).not.toContain("## Autonomy");
    expect(content).not.toContain("## Relationship");

    expect(() => projectPersonaMarkdown(SAMPLE_DA_IDENTITY, ["Nonexistent Heading"])).toThrow(
      "No allowlisted headings matched",
    );
  });

  test("CLI supports --dry-run, atomic 0600 write, --check (match/drift/mode), and --headings", () => {
    const dir = mkdtempSync(join(tmpdir(), "lifeos-project-persona-test-"));
    try {
      const sourcePath = join(dir, "DA_IDENTITY.md");
      const outputPath = join(dir, "nested", "PERSONA.local.md");
      writeFileSync(sourcePath, SAMPLE_DA_IDENTITY, "utf8");

      // 1. --dry-run writes nothing to disk and prints projection to stdout
      let out = "";
      let err = "";
      const dryRc = runCli(["--source", sourcePath, "--output", outputPath, "--dry-run"], {
        stdout: (s) => {
          out += s;
        },
        stderr: (s) => {
          err += s;
        },
      });
      expect(dryRc).toBe(0);
      expect(err).toBe("");
      expect(existsSync(outputPath)).toBe(false);
      expect(out).toContain(GENERATED_HEADER);
      expect(out).not.toContain("FixturePrincipal");

      // 2. --check fails when output is missing
      out = "";
      err = "";
      const checkMissingRc = runCli(["--source", sourcePath, "--output", outputPath, "--check"], {
        stdout: (s) => {
          out += s;
        },
        stderr: (s) => {
          err += s;
        },
      });
      expect(checkMissingRc).toBe(1);
      expect(err).toContain("missing");

      // 3. Normal run writes atomically with 0600 permissions
      out = "";
      err = "";
      const writeRc = runCli(["--source", sourcePath, "--output", outputPath], {
        stdout: (s) => {
          out += s;
        },
        stderr: (s) => {
          err += s;
        },
      });
      expect(writeRc).toBe(0);
      expect(err).toBe("");
      expect(existsSync(outputPath)).toBe(true);
      if (process.platform !== "win32") {
        expect(statSync(outputPath).mode & 0o777).toBe(0o600);
      }
      const written = readFileSync(outputPath, "utf8");
      expect(written).toContain("## Vibe");
      expect(written).not.toContain("FixturePrincipal");

      // 4. --check passes when content and 0600 mode match
      out = "";
      err = "";
      const checkOkRc = runCli(["--source", sourcePath, "--output", outputPath, "--check"], {
        stdout: (s) => {
          out += s;
        },
        stderr: (s) => {
          err += s;
        },
      });
      expect(checkOkRc).toBe(0);
      expect(out).toContain("OK:");

      // 5. --check fails if file permissions become too permissive
      if (process.platform !== "win32") {
        chmodSync(outputPath, 0o644);
        out = "";
        err = "";
        const checkModeRc = runCli(["--source", sourcePath, "--output", outputPath, "--check"], {
          stdout: (s) => {
            out += s;
          },
          stderr: (s) => {
            err += s;
          },
        });
        expect(checkModeRc).toBe(1);
        expect(err).toContain("expected 0600");
        chmodSync(outputPath, 0o600);
      }

      // 6. --check fails on content drift
      writeFileSync(outputPath, `${written}\n# drifted\n`, { encoding: "utf8", mode: 0o600 });
      chmodSync(outputPath, 0o600);
      out = "";
      err = "";
      const checkDriftRc = runCli(["--source", sourcePath, "--output", outputPath, "--check"], {
        stdout: (s) => {
          out += s;
        },
        stderr: (s) => {
          err += s;
        },
      });
      expect(checkDriftRc).toBe(1);
      expect(err).toContain("out of date");

      // 7. --headings custom override rewrites cleanly with 0600 mode
      out = "";
      err = "";
      const customRc = runCli(
        ["--source", sourcePath, "--output", outputPath, "--headings", "Vibe,Writing Style"],
        {
          stdout: (s) => {
            out += s;
          },
          stderr: (s) => {
            err += s;
          },
        },
      );
      expect(customRc).toBe(0);
      const customWritten = readFileSync(outputPath, "utf8");
      expect(customWritten).toContain("## Vibe");
      expect(customWritten).toContain("## Writing Style");
      expect(customWritten).not.toContain("## Autonomy");

      // 8. --dry-run + --check rejected as mutually exclusive
      out = "";
      err = "";
      const badRc = runCli(["--source", sourcePath, "--output", outputPath, "--dry-run", "--check"], {
        stdout: (s) => {
          out += s;
        },
        stderr: (s) => {
          err += s;
        },
      });
      expect(badRc).toBe(2);
      expect(err).toContain("mutually exclusive");
    } finally {
      rmSync(dir, { recursive: true, force: true });
    }
  });
});
