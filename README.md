# lwrap — an MCP server for isolated rooms

In plain words: your AI client gets small isolated Linux rooms to work in,
instead of your whole machine. The cost: Linux x86-64 only, and a room
directory you provide.

`lwrap` gives an AI client isolated Linux "rooms" to work in: run commands,
put and get files, and inspect a room without entering it. It is exposed
over the Model Context Protocol (stdio, newline-delimited JSON-RPC 2.0,
protocol 2024-11-05) by `mcp_server.py`, which is **Python stdlib only** —
no MCP SDK required. Server version 1.26.0, 18 tools.

The room launcher itself is a tiny generated sandbox: a builder
(`sf_builder.py`) takes a spec (`spec_lwrap.json`) declaring a room's
interface and the ordered edges that glue its outside to its inside,
validates it, generates C, and compiles a static, `-nostdlib` ELF
(18,680 bytes) that uses raw syscalls only.

## Requirements

- Linux x86-64
- Python 3 (server and builder; stdlib only)
- gcc (only to build the `lwrap` ELF)
- A rootfs directory to use as a room

## Quick start

```sh
python3 sf_builder.py spec_lwrap.json --outdir .   # builds ./lwrap (18,680 bytes)
python3 mcp_server.py                              # serve MCP on stdio
```

Client configuration:

```json
{"mcpServers": {"lwrap": {
    "command": "python3",
    "args": ["/path/to/lwrap/mcp_server.py"]}}}
```

Rooms are registered by alias in `rooms.json` (see `rooms.example.json`):
a `rootfs` entry is a room you can run in; a `dir` entry is a room
directory you can view.

## Tools (18)

| Tool | What it does |
|------|--------------|
| `lwrap_build` | Build the lwrap ELF from a spec; returns size and sha256 |
| `lwrap_rooms` | List registered room aliases |
| `lwrap_run` | Run a command inside a room; returns stdout, stderr, exit code |
| `lwrap_view` | Print a room's composed identity without entering it |
| `lwrap_query` | Ask a room about itself (read-only verbs) |
| `lwrap_put` / `lwrap_get` | Store / load a file on a room's floor; size + sha256 |
| `lwrap_ls` | List a directory inside a room |
| `lwrap_read` | Read a line-carry file by line-number coordinates |
| `lwrap_rm` | Remove a file (and its fold ledger) from a room |
| `lwrap_read8` / `lwrap_store8` / `lwrap_write8` | 8-byte-line address space: read / append a generation / write |
| `lwrap_rollback8` / `lwrap_drop8` / `lwrap_defrag` | Roll back by compensating generations / tombstone a line / fold a record chain |
| `lwrap_regex` | Regex matching over text (optional engine, see below) |
| `lwrap_mecab` | MeCab morphological decomposition (optional engine, see below) |

File tools are carried by small resident ELFs under `residents/bin/`
(9 binaries, 119,392 bytes total; sources beside them in `residents/`).
Before a file-tool call the server stamps the bundle into
`<rootfs>/resident/`, so a `resident` directory appears at the room's
root. Paths are room-absolute and containment is enforced on the
resolved real path.

## Optional engines

`lwrap_regex` and `lwrap_mecab` need external engines and refuse by name
(`regex_engine_unavailable` / `mecab_engine_unavailable`) when absent —
the server itself keeps running.

- regex: point `LWRAP_REGEXP_PY` at a `regexp.py`, or place one beside
  the server as `./regexp.py`.
- mecab: point `LWRAP_MECAB_PY` at a Python with MeCab available
  (default `./.venv/bin/python`); `mecab_engine.py` ships beside the server.

## Failure behaviour

Failures are refused by name, not by crash: a failed room edge exits 111
with `lwrap: edge <name> failed (errno=N)`; a missing resident bundle,
an unbuilt ELF, or an unavailable optional engine each return their own
named refusal over MCP.

## Limitations

- x86-64 Linux only; the generated C is guarded accordingly.
- `--proc` may fail by name on hosts that forbid mounting a fresh `/proc`.
- CPU pinning (`--cpus`) is affinity, not a cgroup quota.
- Resident binaries are prebuilt in this package and reproduce byte for
  byte from the bundled sources with `residents/build.sh`
  (verified with gcc 13.3.0; other compilers may differ).

## License

Dual licensed under MIT OR Apache-2.0, at your option.
See LICENSE, LICENSE-MIT and LICENSE-APACHE.
