# Repository Guidelines

## Project Structure

Mento Social is a Django 6 application. Use **Mento Social** as the product name in UI, documentation, and user-facing communication. Keep feature code in the relevant module under `apps/`, such as `apps/inbox/` or `apps/publisher/`. Social platform adapters live in `providers/`. Review `providers/base.py` before adding an integration.

Use `config/settings/` for environment-specific settings and `config/urls.py` for top-level routes. Shared HTML lives in `templates/`, static assets in `static/`, and Tailwind sources in `theme/static_src/`. Edit source files and rebuild CSS. The test suite lives in `tests/`, with shared fixtures in `conftest.py`.

## Local Development

Use Python 3.14, PostgreSQL 16, Node.js 24, npm, FFmpeg, and ffprobe. Activate the virtual environment with `source .venv/bin/activate` in each terminal. Configure a local PostgreSQL database and `.env` before running setup.

- `make setup` installs dependencies, builds CSS, checks Django, and applies migrations.
- `make server` starts Django at http://localhost:8000/.
- `make worker` runs publishing, inbox sync, and media jobs in a separate terminal.
- `make tailwind` watches template changes. Use `make css` for a single build.
- After model changes, run `make migrations`, review the generated files, then run `make migrate`.

## Coding Style

Use four-space Python indentation, `snake_case` for functions and modules, and `PascalCase` for classes. Ruff targets 120 characters per line and excludes generated migrations. Run `make format` to apply fixes, `make lint` to verify formatting and imports, and `make typecheck` for mypy.

## Testing

Use pytest and pytest-django with `config.settings.test`. Name files `test_*.py`, functions `test_*`, and classes `Test*`. Add regression tests for fixes. Run a focused file with `python -m pytest tests/test_media_routing.py`, then run `make test`. Use `make test-cov` to inspect uncovered lines in `apps/`. No minimum percentage is configured.

## Commits and Pull Requests

Follow the recent scoped commit style, for example `fix(inbox): preserve the cursor after a failed poll`. Target `main` and complete the PR template. Explain the change and motivation, link relevant issues, and provide verification steps. Update affected documentation and confirm CI passes. Address review feedback in new commits.

## Configuration and Secrets

Keep credentials in the ignored `.env`. Document new variables with safe placeholders in `.env.example`. Keep `USE_S3=false` for local uploads under `media/`. Redis is optional.
