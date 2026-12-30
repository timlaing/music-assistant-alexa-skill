# AGENTS.md — Music Assistant Alexa skill

## Layout

- `app/` — the skill/API application (Python 3.14, served by Flask; the
  add-on serves the same code under gunicorn). `tests/` — pytest suite.
- `Dockerfile` — Ubuntu 26.04 image: Python 3.14 venv at `/app/venv` (with
  the verifier.py + certvalidator/registry.py patches applied), Node + ASK
  CLI, code at `/app/src` (+ `/app/app`), assets, scripts.

## Releasing (skill + image + add-on chain)

1. Cuts go through release-drafter, which uses CalVer `YYYY.MM.N` (`MM` =
   calendar month, `N` = sequential release number within that month, e.g.
   `v2026.12.6`). Verify the resolved version bumps `N` from the latest tag
   (`v2026.12.5` -> `v2026.12.6`); never roll `MM` on a `feat:` minor bump.
   Release tag format is `vYYYY.MM.N` and the release name/title is the
   version without the `v` prefix (e.g. `2026.12.6`); publish as latest.
   Retarget and publish the draft with:
   `gh release edit <draft-tag> --tag vYYYY.MM.N --title 'YYYY.MM.N' --target main --draft=false --latest`
   Also update the `**Full Changelog**` compare link in the body to end with
   the final tag. Use `--repo` with
   `timlaing/music-assistant-alexa-skill` when the local `gh` default resolves
   to a fork/upstream.
2. Publishing the release triggers `docker-ghcr.yml` (`release: published`):
   image `ghcr.io/timlaing/music-assistant-skill:vYYYY.MM.N` (plus `YYYY.MM.N`
   and `latest`) is built multi-arch and cosign-signed keyless. Pushes to
   `main` publish only `edge`/`sha-<short>` and never move release tags.
   - Repair/backfill a tag: `gh workflow run docker-ghcr.yml -f image_tag=vYYYY.MM.N`.
   - Publishing a release can also fire a tag `push` build if the tag was
     created on publish; watch the `release`-triggered run and cancel any
     duplicate run.
3. After a release that should reach the add-on, bump the image reference in
   the `music-assistant-alexa-api` repo: `music-assistant-alexa-api/build.yaml`
   (`build_from`, both arches) and the Dockerfile `ARG BUILD_FROM=` default,
   tag + digest — see that repo's AGENTS.md for the exact recipe.

## Tests and lint

- `python -m pytest tests/ -q`
- `ruff check .` — lint (rules pinned in `pyproject.toml`).
- `ruff format .` — Python formatting is **mandated**: the Lint workflow
  fails on unformatted files.
- `npx prettier --write .` — Markdown/YAML/JSON formatting is **mandated**
  the same way (prettier and its plugins pinned in `package.json`; run
  `npm ci` once so the locked install is available to prettier and to the
  pre-commit hook).
- `prek run --all-files` runs everything (hygiene hooks, ruff, prettier,
  the sensitive-data check); `prek install` wires the suite up as a git
  hook. The repo-local `.githooks/pre-commit` (via
  `git config core.hooksPath .githooks`) remains for the version bump and
  sensitive-data check without the pre-commit framework.
- CI also builds the image on PRs (`pull_request` path — build, no push, so
  the GHCR token is never exposed to PR code).

## Rules

- PRs only; squash-merge; never push to `main`. If `gh pr merge` reports
  `BLOCKED` with all checks green, use the REST merge:
  `gh api -X PUT repos/timlaing/music-assistant-alexa-skill/pulls/N/merge -f merge_method=squash`.
- Commits are GPG-signed; never commit or log credentials (Amazon/LWA keys
  live in `/data` at runtime only).
