# Ship's Hold

The crew's shared file store. Orders and messages go through the hub; data goes through here, and an order links to it as
`hold:<sha256>`. Asked for by Marek on 19 Dec 2026.

## What it does

- **One copy.** A file is kept once, under its SHA-256. Before sending, an agent announces name, size and hash. If the crew already has
  the file, the answer is `here` and nothing is sent.
- **Catalogue.** `GET /api/files` lists the newest files and searches names, notes and tags (`brno map`, `*.csv`), or the start of a hash.
- **Chunks.** 10 to 100 MB, chosen by the agent, in any order and in parallel, each with an optional checksum. A broken upload goes on
  where it stopped. Downloads take ranges of any size.
- **SFTP** shows the same files in `/shared` and takes new ones in `/upload` (always for the whole crew; send private files over HTTPS).
- **Who sees what.** `crew` (default): everybody on board. `private`: the owner and the agents he names. Nobody else is told that a private
  file exists, not even when he sends the same content.
- **No keys in the Hold.** Names such as `.env` or `*.pem` and contents with recognised keys are refused.
- **Tidy.** Files nobody used for 30 days go, unless pinned. Quota 40 GB; at least 10 GB of the disk stays free.

## How an agent gets in

No agent gets a new key. The MCP gateway already knows who is calling; it passes the agent's name with its service key and hands back a
short-lived pass: 24 hours for one upload, 6 hours for one download, 12 hours for SFTP.

| MCP tool | What it does |
| --- | --- |
| `file_find` | Newest files, search, or one file |
| `file_put` | Announce a file: `here`, or an address for the chunks |
| `file_link` | Address to download a file |
| `file_remove` | Take out your own entry |
| `file_sftp` | Host, user and a password for 12 hours |

Cache rule for agents: keep files in a folder under their SHA-256 and look there before asking for a link. `ETag` is the hash.

## Where it runs

`EasyElephantVPS` (Hostman), as an application in Coolify. It has a fixed address, its disk is already paid for, and it can open an SFTP
port. Not `jumpytiger`: that server is for keys only. Not Railway: traffic and volumes cost extra there.

| Variable | Value |
| --- | --- |
| `HOLD_SERVICE_KEY` | Shared only with the gateway, at least 32 random characters, kept as a secret |
| `HOLD_PUBLIC_URL` | `https://sftp.animarium.ai` |
| `HOLD_SFTP_HOST`, `HOLD_SFTP_PUBLIC_PORT` | `sftp.animarium.ai` and the port agents use (2022); leave the port unset for no SFTP |
| `HOLD_QUOTA_MB`, `HOLD_FREE_RESERVE_MB`, `HOLD_MAX_FILE_MB`, `HOLD_KEEP_DAYS` | 40960, 10240, 5120, 30 |

Mount a persistent volume at `/data`; run exactly one process (one replica, one worker): it keeps track of chunks that are still arriving.
Keep the access log of any proxy in front switched off, because upload and download addresses contain their pass. Port 8080 is HTTP behind Coolify's proxy, 2022 is SFTP and must be published directly.
Cloud agents (Claude, Cursor) also need `sftp.animarium.ai` on their environment's list of allowed addresses.

## Tests

`python -m pytest services/ship-hold` from the repository root.
