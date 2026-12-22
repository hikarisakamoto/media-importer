# Instructions for coding agents

Every coding agent working in this repository follows this file. `CLAUDE.md` only imports it.

## This repository is public

- Every commit must be fit to publish: code, comments, tests, commit messages and file names.
- The repository names no machine, host name, address, account or deployment. Deployment files live
  elsewhere. In examples and tests use reserved names only: `media.example.test` for the inbox,
  `example.org` and `example.net` for remote hosts, `<owner>` for a GitHub account, and for bridge
  networks `10.90.0.0/28` and `10.90.1.0/28` as in `examples/compose/compose.yaml`.
- Never commit secrets, tokens, passwords, provider keys, databases, `.env` files or real download links.
  Use placeholders such as `PROCESS_ENV_SECRET`; test values must look synthetic.
- No AI or tool attribution in commits: no `Co-Authored-By:` line, no "Generated with" line, in commit
  messages, tags or pull request descriptions.
- State rules in comments and documents themselves; do not refer to documents a reader cannot open.

## Changing the code

- Keep the rules in [docs/invariants.md](docs/invariants.md). A change that breaks one needs a written
  reason and a test.
- The SQLite schema is versioned by `PRAGMA user_version` in `inbox/media_inbox/db.py`. Any schema change
  needs a migration step there, a test that upgrades an existing database, and a note in
  [CHANGELOG.md](CHANGELOG.md). Stored formats (password hash, token and session digests, the link
  ciphertext, backup and marker file names) are part of the schema.
- A new setting goes in `inbox/media_inbox/settings.py`, [docs/configuration.md](docs/configuration.md) and
  `examples/compose/inbox.env.example` together.
- Errors and logs carry fixed codes, never a URL or a name; replies never carry a URL, and carry a
  name only to the owner (`docs/invariants.md`, rule 4).

## Running the tests

From the repository root:

```sh
(cd inbox && PYTHONDONTWRITEBYTECODE=1 python -m pytest -p no:cacheprovider -q -rs tests)
python3 -B cli/test_media.py
node tests/js/test-stream.mjs
(cd tests/reference && python3 -B -m unittest test_stream_fields)
(cd tests/integration && python3 -B -m unittest test_stub_provider)
python3 -B -m unittest discover -s scripts
docker build inbox/
```

No test may be skipped outside the image. Do not write caches into the tree.

## Where things are

The [README](README.md) has the layout; the design is in [docs/architecture.md](docs/architecture.md),
the settings in [docs/configuration.md](docs/configuration.md), the routes in
[docs/interface.md](docs/interface.md).
