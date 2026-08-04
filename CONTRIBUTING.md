# Contributing

1. Create a focused branch and keep prompts, identities, and tenant data anonymized.
2. Run `uv sync --extra dev --locked`, `uv run pytest`, and `npm ci && npm run build` in `frontend/`.
3. If an API changes, run `uv run python scripts/export_openapi.py` and commit the contract diff.
4. Add isolation, idempotency, CAS, invalidation, and failure-mode tests for behavioral changes.
5. Describe changed files, validation, compatibility impact, and rollback in the pull request.
