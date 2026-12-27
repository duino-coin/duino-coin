# Contribution Guide

Welcome to the Duino-Coin Master Server contribution guide!

Before you start, read this document so your contribution can be integrated smoothly.

---

## Preparing the Environment

1. **Fork** this repository.

2. **Clone your fork locally**:
```bash
git clone https://github.com/YOUR_USERNAME/duco-main
cd duco-main
```

3. **Install [uv](https://docs.astral.sh/uv/) and [lefthook](https://github.com/evilmartians/lefthook)**.

Python 3.12+ is managed automatically by `uv` (do not install it manually).

4. **Install project dependencies**:
```bash
uv sync
```

5. **Install git hooks** (mandatory):
```bash
lefthook install
```

6. **Start PostgreSQL 18** (optional, for integration work):
```bash
docker compose up -d
```

---

## Code Quality & Tests

Run the full check suite before committing:

```bash
uv run ruff check .
uv run ruff format --check .
uv run mypy
uv run pytest --cov=duco_server --cov-report=term-missing
```

Lefthook runs these automatically:

- **pre-commit**: `uv lock --check`, `ruff check`, `ruff format --check`, `mypy` (on staged Python files).
- **pre-push**: `pytest` with a minimum coverage of 80% and `pip-audit`.

### Dependencies

- Add or update dependencies with `uv add` / `uv add --dev` (never edit `uv.lock` by hand).
- Keep the lockfile in sync: `uv lock --check` must pass before committing.
- Refresh dependencies: `uv lock --upgrade` and re-run the check suite.
- CI and weekly Dependabot runs keep Python, Docker images and GitHub Actions up to date.

---

## Commit Conventions

- Use [Conventional Commits](https://www.conventionalcommits.org/en/v1.0.0/).
- Do not use emojis.
- Lefthook validates commit messages automatically.

Format:
```
<type>(optional scope): description
```

Example:
```
feat(network): add connection rate limiting
```

---

## Pull Requests

1. Work on a new branch created from `master-server`:
```bash
git checkout -b feat/your-feature-name
```

2. Make sure the quality suite and tests pass.

3. Write a clear PR description:
   - What changed
   - Why it changed

4. Name the PR consistently with the commit convention.

---

## Additional Notes

- Keep changes focused and minimal.
- Avoid unrelated refactors in the same PR.
- Prefer clear, explicit code over clever tricks.
