# Agent guidance

## Working on this repository

- Keep README.md a short user quick start. Put detailed contracts in `docs/` and
  `schemas/`; keep release notes to a few user-facing bullets.
- Rust code lives in `src/`, the REAPER bridge in `bridge/`, and focused checks
  in `scripts/` and `tests/`. Preserve the existing architecture and tool contracts.
- Run checks for the affected area. Documentation and release-asset changes do
  not need the full native REAPER suite. Publication checks live in
  `scripts/test-release-verification.py`.
- Native checks must use disposable profiles and projects. Never modify the
  user's normal REAPER profile or projects during testing.
- Public downloads are the five platform archives, one ReaPack archive and
  `SHA256SUMS`, plus real detached signatures when configured. Keep JSON
  verification reports and native/coverage evidence in Actions artifacts.

## Using the MCP tools

Read `SKILL.md` and the relevant reference in `docs/` before operating on a live
project. Select instance/project targets explicitly, retain GUIDs and revisions,
and refresh revisions after edits. Resource handles belong to their bridge
session and project. After a timeout, inspect the outcome before retrying an edit.
