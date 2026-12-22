# Compose example

[`compose.yaml`](compose.yaml) runs the two services of this repository on one Linux host: the engine
(patched aria2) and the inbox. It builds both images from this repository.

## What this example does not include

- **A TLS gateway.** The inbox speaks plain HTTP on port 8080 and serves only one peer, the gateway, at
  `10.90.0.2` on the `front` network. You need a reverse proxy that terminates HTTPS for your
  `PUBLIC_ORIGIN`, joins `front` with that address and forwards to `10.90.0.3:8080`. No port is published.
- **The egress-proof writer.** Both services wait for a proof file in `/run/media-egress` (see
  [../../docs/architecture.md](../../docs/architecture.md#the-two-fetch-paths)). The host component that
  filters outbound traffic and writes those files is not part of this repository yet.

So, as published today, this example **does not download anything**: the engine waits up to 60 seconds for
its proof, exits and is restarted; the inbox starts, serves the page and the API, and reports `egress` (and
`aria2`) as failing in `/healthz`. Submitting a direct link answers `503` because its host cannot be vetted
without the proof.

## What you provide

1. **Settings.** Copy [`inbox.env.example`](inbox.env.example) to `inbox.env` beside this file and edit it.
   Every setting is described in [../../docs/configuration.md](../../docs/configuration.md). `INBOX_GATEWAY`,
   `RELAY_BIND` and `RELAY_PEER` are set in `compose.yaml`, next to the addresses they must match.
2. **Variables for Compose**, in your shell or in a `.env` file beside this file:
   - `MEDIA_ROOT`: the folder that holds `downloads/` and `library/`;
   - `INBOX_STATE`: the inbox's private state folder (database, backups, markers);
   - `LIBRARY_ID`: a UUID, also written in the library marker below;
   - optional: `MEDIA_UID` and `MEDIA_GID` (default 1500), `EGRESS_PROOFS` (default `/run/media-egress`).
3. **Folders**, owned by `MEDIA_UID:MEDIA_GID`, created before the first start (the services create none of
   them, and Compose will not either):
   - `$MEDIA_ROOT/downloads/incoming`, `$MEDIA_ROOT/downloads/review`, `$MEDIA_ROOT/downloads/quarantine`;
   - `$MEDIA_ROOT/library`, with a file `.media-library` holding the line `library_id=<LIBRARY_ID>`;
   - `$INBOX_STATE`.

   Both containers must run as the same user: the inbox places files the engine wrote by hard link.
4. **Secrets**, as files in `secrets/` beside this file, readable by that user and by nobody else:
   - `aria2_rpc_secret`, `inbox_secret_key`, `inbox_link_key`: 64 hexadecimal characters each, for example
     from `python3 -c 'import secrets; print(secrets.token_hex(32))'`;
   - `providers.toml`: provider credentials in TOML, a `[torbox]` table with `api_key`. While the provider
     is disabled, a file holding only a comment line is enough; an empty file is refused. See
     [../../docs/configuration.md](../../docs/configuration.md).

## Run it

```sh
cd examples/compose
docker compose config --quiet      # checks the file and your variables; starts nothing
docker compose up -d --build
```

Create the owner once: set `INBOX_SETUP=true` in `inbox.env`, recreate the inbox, call
`POST /api/v1/setup` through the gateway ([../../docs/interface.md](../../docs/interface.md#account)), then set
it back to `false` and recreate the inbox again.

## Networks

| Network | Subnet | Members | Route out |
|---|---|---|---|
| `front` | `10.90.0.0/28` | the gateway `10.90.0.2` (yours), the inbox `10.90.0.3` | no |
| `relay` | `10.90.1.0/28` | the engine `10.90.1.2` (alias `engine-rpc`), the inbox `10.90.1.3` | no |
| `egress` | chosen by Docker | both services | yes, through the host's egress filter |

The engine's JSON-RPC port (6800) and the inbox's relay port (6801) are reachable only on `relay`.
