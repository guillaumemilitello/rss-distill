---
name: strategic-git-push
description: >-
  Organizes uncommitted changes into logical, well-scoped Conventional Commits
  (grouped by feature, fix, refactor, or docs), runs the project verification
  gate, and pushes to GitHub. Use when the user asks to commit changes
  strategically, split work into clean commits, or push changes to GitHub.
---

# Strategic Git Commit & Push

Group working-tree changes into clean, self-contained commits, verify the codebase passes the full CI gate, and push to `origin`.

## Steps

### 1. Inspect working tree and remote state

Gather full visibility into all modified, deleted, and untracked files, as well as the current branch and remote:

```powershell
git status -sb
git diff --stat
git log -n 10 --oneline
```

- Inspect individual file diffs (`git diff <path>`) and any untracked files so every change is understood before grouping.
- Never force-push or rewrite published commits unless explicitly requested.

### 2. Hygiene & safety checks

Before staging anything, verify:
- **No secrets or local-only artifacts** are staged (`.env`, `.env.nas`, `data/`, `logs/`, `config/history/`).
- **Tracked local config (`config/config.yaml`)**: Check `git diff config/config.yaml` carefully. If changes are personal feed/runtime settings rather than intended repo defaults, confirm with the user before committing (or leave them unstaged / restore them).
- **Docs & migrations**: Per `CONTRIBUTING.md`, doc updates belong in the same commit as the code change they describe, and DB schema changes require a new `migrations/NNNN_name.sql` file + tests.

### 3. Plan logical commit batches

Group changes into cohesive, reviewable commits using **Conventional Commits** (`feat(scope): ...`, `fix(scope): ...`, `refactor(scope): ...`, `docs: ...`, `test(scope): ...`, `chore: ...`):

- **One logical concern per commit**: Keep each feature, bug fix, or refactor in its own commit together with its corresponding tests and documentation updates.
- **Dependency order**: Commit foundational changes (domain/ports/repo/migrations) before or alongside the web/UI/service code that depends on them so no commit introduces broken imports.
- **Mixed changes in one file**: Avoid interactive `git add -p` in non-interactive shells. If a file mixes unrelated hunks that must be split, generate a patch (`git diff <path>`), apply only the target hunks to the index (`git apply --cached`), or keep tightly coupled edits together when splitting would break tests.
- Briefly show the planned commit batches (message + files) to the user for confirmation if there are ambiguous groupings or sensitive files like `config/config.yaml`.

### 4. Stage and commit each batch

For each planned batch:

1. Stage only the files for that batch:

   ```powershell
   git add -- <files...>
   ```

   *(Use `git rm -- <files...>` for deletions if needed.)*

2. Review what is staged:

   ```powershell
   git diff --cached --stat
   ```

3. Run targeted tests if helpful, then commit:

   ```powershell
   git commit -m "<type>(<scope>): <concise summary>"
   ```

   - If pre-commit hooks fail or reformat files, fix/re-stage the affected files in the current batch and re-run `git commit`.

### 5. Run the Verification Gate before pushing

Run all checks required by `CONTRIBUTING.md` and `.github/workflows/ci.yml` on the committed state:

```powershell
uv run ruff format --check .
uv run ruff check .
uv run mypy src tests
uv run lint-imports
uv run pytest --cov=rss_distill --cov-fail-under=90
```

- All five commands must pass with zero errors.
- If a check fails, fix the issue, commit the fix (or fold it into the relevant unpushed batch commit), and re-run the gate.

### 6. Push to GitHub and verify

1. Review the commits about to be pushed and check for any leftover unstaged files:

   ```powershell
   git log @{u}..HEAD --oneline
   git status -sb
   ```

2. Push to `origin`:

   ```powershell
   git push origin HEAD
   ```

   *(Or `git push -u origin <branch>` if the branch has no upstream yet.)*

3. Confirm the push succeeded (`git status -sb` shows up to date with `origin/<branch>`) and summarize:
   - Each commit SHA and message created
   - Verification gate results
   - Any intentionally left-unstaged files (e.g., local `config/config.yaml`)
   - Note that pushing to `main` triggers `.github/workflows/release.yml` (CI + GHCR publish), while feature branches trigger `.github/workflows/ci.yml`.
