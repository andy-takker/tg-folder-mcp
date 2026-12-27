# Development

## Set up

You need [uv](https://docs.astral.sh/uv/getting-started/installation/) and Git.

```sh
git clone https://github.com/andy-takker/tg-folder-mcp
cd tg-folder-mcp
make develop
make lint-ci test-ci
```

| Command | What it does |
|---|---|
| `make develop` | Creates `.venv` with all optional parts |
| `make lint-ci` | ruff, mypy in strict mode, direction of imports |
| `make ruff-format` | Fixes style and formatting |
| `make test-ci` | Tests |
| `make test-docker` | Builds the images and tests them; needs Docker |
| `make install` | Installs `tg-folder` from your working copy for your user |
| `make docs-serve` | Shows this site at <http://127.0.0.1:8000> |
| `make docs-build` | Builds the site; a broken link is an error |

**Tests use invented data only.** They never contact Telegram: a synthetic Telegram and a local Bot API stand in for the real ones. Do not write a test that needs an account.

Two groups of tests run only on request: `.venv/bin/pytest -m clients` drives an installed OMP, Claude Code and Codex with a stub instead of a model, `.venv/bin/pytest -m large` writes several gigabytes.

## Layout

| Path | Content |
|---|---|
| `tg_folder/domains` | Rules and use cases: who may read what, search, updates, downloads, questions. Imports nothing from the other two |
| `tg_folder/adapters` | Telegram, SQLite, files, sockets, launchd |
| `tg_folder/presentors` | The MCP server and the command line |
| `tg_folder/config.py` | Instance directory and `settings.toml` |
| `tests` | The same structure, and `e2e` with real processes |
| `docs/en`, `docs/ru` | This site |
| `examples` | Client configurations and a tiny client |
| `bench` | [Benchmark](https://github.com/andy-takker/tg-folder-mcp/blob/master/bench/README.md) |

Imports point inwards: adapters and presentors know the domains, never the other way round. import-linter checks it.

## Rules that must not break

- Every message passes the one access rule in `domains/services/policy.py` before it is stored or returned.
- Secrets, chat texts, titles and names never reach a log, an error or a test.
- `serve` writes nothing but the MCP protocol to stdout.
- If access cannot be confirmed, the answer is an error, not old data.

## Documentation

Every page exists in English and Russian under the same file name. Change both. Links between pages are relative and must also work on GitHub, so do not use tabs or `!!!` blocks: GitHub shows them as raw text.

## Release

1. Set the new version with `uv version X.Y.Z`, in `tg_folder/__init__.py` and twice in `server.json`, and add the section `## X.Y.Z` to `CHANGELOG.md`.
2. When CI on master is green, push the tag: `git tag X.Y.Z && git push origin X.Y.Z`.

The workflow `release.yml` compares the versions, runs the tests and publishes to PyPI, GitHub Releases and the [MCP Registry](https://registry.modelcontextprotocol.io). It needs no stored secrets: PyPI trusts this workflow and the environment `pypi`. A version on PyPI can never be replaced.

## Design notes

The internal notes are in Russian:

- [Plan and decisions](https://github.com/andy-takker/tg-folder-mcp/blob/master/design/PLAN.md)
- [Requirements](https://github.com/andy-takker/tg-folder-mcp/blob/master/design/REQUIREMENTS.md)
- [Acceptance checks](https://github.com/andy-takker/tg-folder-mcp/blob/master/design/ACCEPTANCE.md)
- [Results and measurements](https://github.com/andy-takker/tg-folder-mcp/blob/master/design/RESULTS.md)

## Contribute

Read [CONTRIBUTING.md](https://github.com/andy-takker/tg-folder-mcp/blob/master/CONTRIBUTING.md). For a larger change open an issue first.
