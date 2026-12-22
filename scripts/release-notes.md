media-importer ${tag}.${prerelease_note}

## Images

Two images for linux/amd64. Pin them by digest; the version tag `${version}` is never moved and there is no
`latest` tag.

```text
${inbox_ref}
${engine_ref}
```

The same two lines are attached as `digests.txt`.

## Verify the build provenance

Each image has a build provenance attestation, made by this repository's release workflow for this tag. Check
it with the GitHub CLI; for an image reference, `gh` must be able to read the image from the registry:

```sh
${verify_inbox}
${verify_engine}
```

Each image's software bill of materials (SPDX JSON) is attached and is also attested in the registry.

## Database schema

`PRAGMA user_version`: ${schema_line}

`${schema_asset}` is the schema of an empty database created by this release's inbox.

## Contracts

${contracts}

Each contract file is attached unchanged from `docs/contracts/` at this tag.

## Attached

- `digests.txt`: both image references by digest.
- `media-client-${version}.tar.gz`: the command-line client, its installer and the decoder `stream.js`.
  Unpack it and run `media-client-${version}/cli/install.sh` (see `cli/README.md` inside).
- `media-engine-source-${version}.tar.gz`: the corresponding source of the engine image's aria2 binary: the
  upstream tarball, verified against the checksum in the engine's Dockerfile, the patch, the Dockerfile, the
  entry point, the health probe, the configuration and the licence.
- A `.sha256` file for each archive, for `sha256sum -c`.
- `media-inbox-${version}.spdx.json` and `media-engine-${version}.spdx.json`: the bills of materials.
- `${schema_asset}` and the contract files.

## Changes

${changelog}
