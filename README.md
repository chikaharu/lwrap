# lwrap — an MCP server for isolated rooms

In plain words: your AI client gets small isolated Linux rooms to work in,
instead of your whole machine. The cost: Linux x86-64 only, and a room
directory you provide.

`lwrap` gives an AI client isolated Linux "rooms" to work in: run commands,
put and get files, and inspect a room without entering it. It is exposed
over the Model Context Protocol (stdio, newline-delimited JSON-RPC 2.0,
protocol 2024-11-05) by `mcp_server.py`, which is **Python stdlib only** —
no MCP SDK required. Server version 5.0.1, 19 tools.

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

## Tools (19)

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
| `lwrap_replay` | Parallel replay instances in a room, each input judged with its input-moment environment restored |

File tools are carried by small resident ELFs under `residents/bin/`
(9 binaries, 119,392 bytes total; sources beside them in `residents/`).
Before a file-tool call the server stamps the bundle into
`<rootfs>/resident/`, so a `resident` directory appears at the room's
root. Paths are room-absolute and containment is enforced on the
resolved real path.

## Replay

`lwrap_replay` runs parallel replay instances inside a room. The house
(input ledger + classifier) sits on the room floor; N instances
(default 4, 1..8) shard the inputs, and each input is judged with its
input-moment environment restored: previous inputs in the same chat,
timestamp, and attachment channel. A shard that dies with roomscope
`timer_lost` (exit 125) is retried once. The default script is
`/work/replay-house/replay_instance.py`; a reference instance ships in
`examples/replay_instance.py`.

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

## Remote HTTP (ChatGPT and other remote MCP clients)

`mcp_http_driver.py` is a generic Streamable HTTP driver for any stdio
MCP server, not only lwrap. It spawns the server command after `--`,
forwards JSON-RPC requests to it, and serves the same tools at
`POST /mcp`:

```sh
LWRAP_HTTP_PASSWORD=... \
LWRAP_HTTP_PUBLIC_URL=https://example.invalid \
python3 mcp_http_driver.py --host 127.0.0.1 --port 8765 \
    -- python3 mcp_server.py
```

Register `https://example.invalid/mcp` in the client, for example as a
ChatGPT custom connector. The cost: you provide the public HTTPS
endpoint (a reverse proxy or tunnel in front of the driver, which speaks
plain HTTP on its bind address) and a password. Authentication is
single-user and OAuth-shaped for MCP clients: dynamic client
registration, an authorization-code flow with PKCE S256 and a password
form, token and refresh grants, and protected-resource metadata. A
static bearer token from `LWRAP_HTTP_TOKEN` is also accepted for
command-line clients. State is in memory only, so restarting the driver
revokes every token, and server notifications such as progress are
dropped on this transport. The routing and auth gate also ship as a static LNK binary, `mcp-http-gate.slnk` (147 bytes, with the 125 byte `mcp-http-gate.blnk` payload): the kernel decides (route, auth, method) -> allow/public/401/405/404, the driver verifies the image at startup and mirrors the same table, and socket, TLS, OAuth state and JSON forwarding stay on the port side.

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

## Versioning

Semantic versioning: major for breaking changes, minor for
backward-compatible features, patch for small fixes. Patch
candidates iterate as `b1`, `b2`, `b3`, ...; when the full test
suite passes and the b suffix is removed, the minor version also
increments and the b number becomes the patch number; the patch
is not reset to zero (for example `5.0.1b3` passing becomes the
`2.3.3` release).

## 3.0.0 integration

Counter-Carry Link, resident interface blnk (11 bytes),
engine edge kernel (8 bytes), shell connection kernel
(15 bytes), shared virtual memory with address+counter
partial updates (0.0002 ms/call, no socket), Store/Load
basis, edge-only kernels with topological order.

## Embedded lsh

`lwrap_run` with `shell: "lsh"` installs the bundled bash-like
Link shell into the room at `/bin/lsh` and runs the command line
through it, so a room with no shell still has one. The shell is
written in LNK language as an edge program (`lsh.lnke`, compiled
to the dispatch kernel `lsh.blnk`, 1,016 bytes; full-function
kernel `lsh-full.blnk`, 1,960 bytes). The LNK binary is not an
ELF binary: the ELF (`lsh.c` -> `lsh`, 26,512 bytes, musl dynamic, 31.2x smaller than the static glibc build) is only the
host-side engine carrier that the kernel connects to. Builtins, pipes,
redirects, `&&`/`||`/`;`, `$VAR`, `~`, `<(...)` process
substitution, external fallback. No python needed in the room.
The engine also carries the demon functions: `lsh --demon <sock>`
stays resident with virtual memory (address -> data + generation)
and process communication (`RUN` through the pipe, status carried
back); lsh itself is plumbing and residual, naming what does not
close (`residual unknown-addr`, `residual unknown-op`). The
engine includes a bootloader: `lsh --boot <kernel.blnk> --demon
<sock>` loads the kernel into virtual memory at address `kernel`,
verifies the LNKR5 header, and only then starts the demon; a bad
header is the named refusal `residual boot-kernel-bad-header`.
The carrier ELF is musl-dynamic and needs the musl loader in the
room (Alpine-style rooms have it); a loader-less minimal rootfs
needs the static build. The connection technology is the
Counter-Carry Link: data stays still at its address, load/store
carry only address + counter (`STORE`/`LOAD` in the demon), a
stale counter is `residual stale-counter`, and a `.so` that
carries its counter needs almost no driver description — one
generic driver serves all.

## Branches

Simplified GitFlow: three lanes, no permanent feature layer.
Branch names carry their target first, then the lane:
`<target>@<lane>`.

- `%` — released versions only, tagged. The depth-0 interface,
  home itself; the branch is literally named `%` and is the
  default branch.
- `@dev` — where content warmed up in Discussions first lands.
  Integration and verification happen here.
- `<name>@dev` — a comparatively large chunk of development,
  cut from `@dev` when it needs isolation, merged back and
  deleted.
- `<version>@dev` — development toward a named version, cut
  from `@dev`, merged back and deleted.
- `<version>@rele` — release preparation, cut fresh from
  `@dev` for each release and deleted after merging. The name
  carries the candidate version (for example `2.3.0b@rele`);
  the b-candidate test cycle runs here, then it merges to `%`
  (tag) and back to `@dev`. This lane exists because released
  builds have failed to build before; releasability is checked
  here, on the exact tree that will be tagged, before anything
  reaches `%`.
- `<version>@fix` — hotfixes against a released version: cut
  from `%`, merge back to both `%` (tag) and `@dev`, then
  deleted.


## ilnk / blnk

ilnk is executable. blnk is library-like. lnkb is static.

## fix and rele loop

fix%で直し、rele%で出す。releがmainに相当する。devとmainは不要。

## Version

key%value。バージョンはkey。リリース前パッチは1b1形式、bNはN個fail、b0は完全pass。リリース前に必ずテスト実行し、b0でなければreleでbを削除できない。

## Context pair

E†と文脈パケットを自己随伴極にし、異対随伴対にする。入力復元は小さい実測で最大誤差4.4e-16。

## Entry points

- lwrap.tar.ilnk executable, 8 bytes
- test-harness.ilnk future random forest, harsh usage
- context-pair.ilnk E-dagger/context hetero-adjoint pair
- Python excluded absolutely. ilnk executable, blnk library-like, lnkb static.
- Shipped lsh needs musl loader /lib/ld-musl-x86_64.so.1.

## How to use

1. Download `lwrap.tar.ilnk` (8 bytes) from the release.
2. Execute the ilnk with an LNK engine; it expands the kernels by address.
3. Start from `bundle.ilnk` / `carrier.ilnk`, then `interface.ilnk` for the resident session.
4. Run tests with `test-harness.ilnk` before release; b0 means complete pass, bN means N failures.
5. Fix on `fix%`, release on `rele%`. rele is main.
