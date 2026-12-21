# AppLoop Skill Setup CLI

`apploop/setup_cli.py` provides a CLI-only installer, upgrader, remover, and read-only MCP config generator for the self-contained AppLoop skill.

Use `bin/apploop --version` to identify the distribution. The installer suffix
after `+` identifies the staged file content. `setup --target mcp` prints
configuration for one optional [tool profile](mcp-profiles.md) and does not
edit any client settings.

## Subcommand Interface

- `add_parser(subparsers)` registers the `setup` subcommand with:
  - `--target codex|claude|directory|mcp` (required)
  - `--destination PATH` (required for `--target directory`; optional root override for `codex`/`claude` or installed launcher lookup for `mcp`)
  - `--apply` (explicitly apply filesystem changes; omitted = dry-run)
  - `--upgrade` (upgrade an existing managed installation after verifying ownership hashes)
  - `--remove` (remove only unmodified owned files tracked by the ownership manifest)
- `run(args, project: Path) -> dict` executes the command and returns a structured result including `exitCode`.

## Source vs Packaged Mode

- **Source mode**: detected when `tools/package_skill.py` and `skills/apploop` exist alongside `apploop/`. Uses `package_skill()` to build the staged skill.
- **Packaged mode**: detected when running from `<skill>/runtime/apploop/setup_cli.py` with `<skill>/scripts/apploop`. Copies the current skill excluding caches, credentials, and symlinks.

## Safety & Ownership Guarantees

- **Dry-run by default**: no filesystem changes occur unless `--apply` is passed.
- **Ownership manifest (`.apploop-manifest.json`)**: records SHA-256 hashes of every installed file.
  - Fresh installs refuse to overwrite existing directories.
  - `--upgrade` verifies all owned files match their manifest hashes and refuses if manual edits, missing files, symlinks, or unmanaged files are present.
  - `--remove` removes only unmodified owned files and preserves manually edited or unmanaged files.
- **Atomic staging with rollback**: stages into a sibling temp directory and swaps atomically; failed upgrades roll back to the original installation.
- **Path guards**: rejects parent traversal (`..`), symlinked destinations, and destinations inside the source tree; supports paths with spaces; never modifies `AGENTS.md`, host instructions, or external MCP configs; never leaks absolute paths in error messages.

## MCP Config Output

`--target mcp` is strictly read-only and returns `mcpConfig` JSON for the explicit `--project` using an installed `--destination` launcher, an existing Codex/Claude installation, or the current runtime launcher.
