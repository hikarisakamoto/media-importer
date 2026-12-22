# Releasing

A release is made by pushing a version tag. The workflow [`.github/workflows/release.yml`](../.github/workflows/release.yml)
does the rest with the repository's own token and standard runners; it runs only in a public repository. The
steps it takes that do not need the registry are in [`scripts/release.py`](../scripts/release.py), which runs the
same way on a checkout.

## What a release contains

Tags are `vX.Y.Z`, or `vX.Y.Z-rc.N` for a release candidate, which is marked as a pre-release.

- Two images for linux/amd64 in the GitHub container registry, named after the repository in lower case:
  `ghcr.io/<owner>/media-importer/inbox` and `ghcr.io/<owner>/media-importer/engine`. Each gets one tag, the
  exact version without the `v` (`1.2.3`). There is no `latest` tag and no tag is ever moved.
- For each image, in the registry beside it: a build provenance attestation and an attested bill of
  materials (SPDX JSON).
- A GitHub release with these assets:
  - `digests.txt`: one `IMAGE@sha256:DIGEST` line per image.
  - `media-client-X.Y.Z.tar.gz` and its `.sha256`: `cli/media`, `cli/install.sh`, `cli/README.md`,
    `inbox/media_inbox/stream.js` and `LICENSE`, in the repository's layout under `media-client-X.Y.Z/`.
  - `media-engine-source-X.Y.Z.tar.gz` and its `.sha256`: the corresponding source of the engine's aria2
    binary. It holds the upstream tarball, fetched from the URL in `engine/Dockerfile` and checked against the
    SHA-256 there, and the engine's `Dockerfile`, patch, entry point, health probe, configuration, `COPYING`
    and `README.md`.
  - `inbox-schema.sql`: the schema of an empty database made by the inbox at the tag, ending with its
    `PRAGMA user_version`.
  - Every file under `docs/contracts/` at the tag, unchanged.
  - `media-inbox-X.Y.Z.spdx.json` and `media-engine-X.Y.Z.spdx.json`: the bills of materials.
- Release notes from [`scripts/release-notes.md`](../scripts/release-notes.md): both image references by
  digest, the schema number before and after, the contracts and their versions, the commands that verify the
  attestations, and the changelog section.

## Before tagging

1. CI is green on `main` for the commit you will tag. The workflow refuses a tag whose commit is not on the
   default branch.
2. `CHANGELOG.md` has the section for this version. The notes take the section headed `## X.Y.Z` (a candidate
   `X.Y.Z-rc.N` may use `## X.Y.Z-rc.N` or `## X.Y.Z`), and fall back to `## Unreleased`. Rename
   `## Unreleased` to `## X.Y.Z` (a date after the version is fine) in the last commit before the tag.
3. The schema number: if `PRAGMA user_version` in `inbox/media_inbox/db.py` changed since the last release,
   the changelog says so and how the upgrade works. The workflow reads both numbers from the code; to see them
   first:

   ```sh
   python3 scripts/release.py schema --out /tmp/inbox-schema.sql   # prints user_version=N
   python3 scripts/release.py schema-before --tag vX.Y.Z --after N --summary /tmp/schema.json
   ```

4. Contract versions: each file in `docs/contracts/` states its version in its title (`# ... contract,
   version N`). A file whose meaning changed has a new number and a changelog line.
5. The release scripts pass: `python3 -B -m unittest discover -s scripts` (CI runs them too).

## Tag

Use a signed, annotated tag on the commit CI tested, and push only that tag:

```sh
git switch main && git pull --ff-only
git tag -s vX.Y.Z -m "media-importer vX.Y.Z"
git tag -v vX.Y.Z
git push origin vX.Y.Z
```

The workflow does not check the signature; it is for people who verify the tag later.

## What the workflow does

1. Runs the whole CI workflow (`ci.yml`). Nothing is built for release unless it passes.
2. Checks the tag and derives the version, the image names, and the label values (source URL, commit,
   licence) from the tag and the repository.
3. Builds both images for linux/amd64 with those labels, runs `engine/tests/test_image.sh` against the engine
   image, and makes a bill of materials of each. No token with write access exists in this job.
4. Builds the release assets and fails if the upstream tarball does not match its checksum.
5. Pushes the exact images it tested (it compares their image IDs), refusing a tag that already exists in the
   registry, records each digest, and attests provenance and the bill of materials of each image.
6. Fills the release notes, checks that every required asset is present and every `.sha256` holds, and
   creates the release.

A failure in steps 1 to 4 leaves nothing published. A failure after the first push leaves images without a
release: withdraw that version (below) and release the next one.

## Verify a release

```sh
gh release download vX.Y.Z --dir release-vX.Y.Z
cd release-vX.Y.Z && sha256sum -c ./*.sha256 && cat digests.txt
```

Each line of `digests.txt` must match what the registry serves:

```sh
docker buildx imagetools inspect ghcr.io/<owner>/media-importer/inbox:X.Y.Z
```

The release notes give the attestation check for each image, in this form (flags as in
`gh attestation verify --help`); `gh` must be able to read the image from the registry:

```sh
gh attestation verify oci://ghcr.io/<owner>/media-importer/inbox@sha256:<digest> \
  --repo <owner>/media-importer \
  --signer-workflow <owner>/media-importer/.github/workflows/release.yml \
  --source-ref refs/tags/vX.Y.Z
```

The client archive installs from the unpacked folder: `tar -xzf media-client-X.Y.Z.tar.gz` and then
`media-client-X.Y.Z/cli/install.sh`.

## Pin the images in a deployment

Use the digests from `digests.txt`, never the tag:

```yaml
services:
  inbox:
    image: ghcr.io/<owner>/media-importer/inbox@sha256:<digest>
  engine:
    image: ghcr.io/<owner>/media-importer/engine@sha256:<digest>
```

Take both lines from the same release, so that the inbox and the engine follow the contract versions that
release lists.

## The first release: package visibility

GitHub's documentation states that when a package is first published, its default visibility is private, and
that a package linked to a repository inherits its access permissions but not its visibility. After the first
release, make both packages public: open each package's page, choose **Package
settings**, then under **Danger Zone** **Change visibility**, select **Public** and confirm with the package
name. A public package cannot be made private again. Until then, pulling and `gh attestation verify` with an
image reference need a sign-in that can read the package.

Check before changing anything: at this project's first release (`v0.1.0-rc.1`) both images could be read
without a sign-in as soon as the workflow had finished, with no change to the package settings. A request
for the manifest with an anonymous token answers `200` for a public package:

```sh
token=$(curl -s "https://ghcr.io/token?scope=repository:<owner>/media-importer/inbox:pull" | python3 -c 'import json,sys; print(json.load(sys.stdin)["token"])')
curl -s -o /dev/null -w '%{http_code}\n' -H "Authorization: Bearer $token" \
  -H 'Accept: application/vnd.oci.image.index.v1+json, application/vnd.oci.image.manifest.v1+json' \
  "https://ghcr.io/v2/<owner>/media-importer/inbox/manifests/X.Y.Z"
```

## Withdraw a bad release

Never delete, move or reuse a tag; deployments pin digests and people verify tags.

1. Fix the problem and release the next version (`vX.Y.Z+1`).
2. Mark the bad release as withdrawn: edit its notes to say why and which version replaces it, and mark it as
   a pre-release so it is not shown as the latest:

   ```sh
   gh release edit vX.Y.Z --prerelease --latest=false --notes-file withdrawn.md
   ```

3. Leave its images in the registry unless keeping them is itself harmful; a deployment pinned to them keeps
   working until it moves to the new digests.

## Manual updates

Dependabot ([`.github/dependabot.yml`](../.github/dependabot.yml)) opens weekly pull requests for the
workflows' actions only. Two inputs are updated by hand, in a normal pull request:

- **Base images.** `PYTHON_IMAGE` in `inbox/Dockerfile` and `ALPINE_VERSION` in `engine/Dockerfile` are
  pinned by digest in an `ARG` default, which Dependabot does not read. Look up the current digest with
  `docker buildx imagetools inspect python:3.14-alpine` (or `alpine:3.24`) and replace it.
- **Python requirements.** Regenerate both locks with the `uv pip compile` commands in
  [`inbox/README.md`](../inbox/README.md#update-the-locked-requirements); Dependabot cannot reproduce their
  options.
