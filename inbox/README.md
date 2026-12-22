# Inbox

The inbox service and its image: the Python package [`media_inbox/`](media_inbox/), its unit tests in
[`tests/`](tests/), the [`Dockerfile`](Dockerfile) and the locked requirements. How it works is described
in [../docs/architecture.md](../docs/architecture.md); its settings in
[../docs/configuration.md](../docs/configuration.md); its routes in
[../docs/interface.md](../docs/interface.md).

## Run the tests

With Python 3.14, the packages from `requirements.txt` and `requirements-test.txt`, and `ffmpeg`
installed:

```sh
cd inbox
PYTHONDONTWRITEBYTECODE=1 python -m pytest -p no:cacheprovider -q -rs tests
python -B -m media_inbox --smoke
```

`--smoke` checks the Python version and SQLite and touches nothing else.

## Build the image

```sh
docker build -t media-inbox inbox/
```

The build runs the whole suite in the `test` stage first; the image is only made if it passes. Inside
the image, the tests that read two files outside `inbox/` skip: the env example
(`examples/compose/inbox.env.example`) and the share-target document (`docs/share-targets.md`). The
suite run outside the image covers them.

The image's default command is `--smoke`. The service runs with `--serve`; `--check-config` validates the
settings and the secret files and exits.

## Update the locked requirements

Edit `requirements.in` (runtime: `cryptography`, `guessit`) or `requirements-test.in` (`pytest`), then
regenerate both files for Python 3.14 on x86-64 Alpine, the runtime set first:

```sh
uv pip compile requirements.in --python-version 3.14 --python-platform x86_64-unknown-linux-musl \
  --no-python-downloads --no-build --generate-hashes -o requirements.txt
uv pip compile requirements-test.in --python-version 3.14 --python-platform x86_64-unknown-linux-musl \
  --no-python-downloads --no-build --generate-hashes --constraint requirements.txt -o requirements-test.txt
```

The constraint keeps shared packages at the runtime versions. Review both generated files, hashes
included. Only the generated `.txt` files enter the image.
