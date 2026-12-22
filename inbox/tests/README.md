# Inbox unit tests

Offline tests for `media_inbox`. They use temporary folders, synthetic data and loopback sockets only:
no network, no credentials, no deployed settings. Video clips are generated with `ffmpeg` at test time.

```sh
cd inbox
PYTHONDONTWRITEBYTECODE=1 python -m pytest -p no:cacheprovider -q -rs tests
```

Run them as a user other than root: two tests check file permissions that root bypasses. One test needs
`/dev/shm` on a different file system from the temporary folder.

`fixtures/` holds the state read contract's copy and a schema-7 database as an SQL dump of synthetic data,
with the script that regenerates it. `test_schema_v7.py` checks that the current code opens that database
unchanged; `test_state_contract.py` checks the contract in `docs/contracts/` against the code.

Other suites (the Bash client, the stream decoder, the integration stub) are listed in the
[top-level README](../../README.md#tests).
