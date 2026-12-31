#!/usr/bin/env python3
# mcp_server.py -- lwrap as an MCP (Model Context Protocol) server.
#
# A stdlib-only MCP server over stdio (newline-delimited JSON-RPC 2.0).
# The server lives on the host; every unit of work happens *inside a
# room*, through lwrap:
#
#   lwrap_build  build the lwrap ELF from a pole spec (sf_builder.py)
#   lwrap_rooms  list the room aliases from the registry (rooms.json)
#   lwrap_run    run a command inside a room (lwrap --root ... -- CMD)
#   lwrap_view   print a room's composed identity (lwrap --view DIR)
#   lwrap_regex  search a file on a room's floor with the library's
#                Perl-flavored DFA regexp engine (regexp.py from
#                link-compiler, loaded by path -- stage 1: the
#                engine runs on the host; a generated resident
#                ELF per pattern is stage 2, not done)
#   lwrap_mecab  decompose text with MeCab (mecab_engine.py beside
#                the server, run by the mecab venv's python with
#                the ipadic dictionary -- the engine runs on the
#                host like the regexp engine; this file stays
#                stdlib-only, the MeCab binding lives in the venv)
#   lwrap_put    store a file onto a room's floor (into its rootfs)
#   lwrap_get    load a file from a room's floor
#   lwrap_ls     list a directory inside a room
#   lwrap_read   read a line-carry file by line-number coordinates:
#                each record is "N\ttext" and carries its own number,
#                so the physical order of records does not matter;
#                a range [start, end] is loaded by number, and gaps
#                or duplicates are refused by name
#   lwrap_read8  read an address space whose lines are 8 bytes.
#                Lines are numbered from 1 (line 1 is the first
#                line, as in lwrap_read); the byte offset of line n
#                is 8*(n-1), and line 0 is refused by name.
#                raw8: the file itself is the lines; reading seeks
#                arithmetically, no scan and no index. bag8: records
#                of [tag 8B = line number][data 8B] under a 48-byte
#                header (magic / total length / sha256); physical
#                order is free, and a complete census is always
#                digest-verified
#
# Text vs binary is judged by the zero-check mechanism: data with
# no NUL byte is text, data containing a NUL byte is binary --
# regardless of whether it happens to decode as UTF-8.
#
# Write side (defrag-Link model): lwrap_store8 appends a record
# (a new generation; later wins) and lwrap_drop8 appends a
# tombstone, so writes deliberately fragment a bag and no record
# ever moves. lwrap_defrag folds the chain once into a ledger
# (<path>.fold.json: line -> winning offset, logical digest) --
# the folded ledger is the defragmented entity, the bag's bytes
# are untouched, and reads verify against the ledger until the
# bag grows again. lwrap_rm removes a file and its ledger.
#
# The trio as functions (1.19.0): lwrap_write8 names the
# append-generation write (the same handler as lwrap_store8),
# lwrap_rollback8 materializes a rewind by appending the
# compensating generations (no record moves; the rollback
# itself becomes history), and lwrap_defrag gains
# mode="materialize" -- the physical, put-shaped defrag that
# rewrites the bag settled and discards its generations
# (mode="fold", the default, keeps the 1.8.0 behaviour).
#
# Rewind reads (1.18.0): lwrap_read8 accepts max_records -- the
# generation resolution then considers only the first N records
# of a bag, so the bag reads as it stood after its Nth appended
# record (a tombstoned line is present again below its tombstone,
# a superseded line reads at its earlier generation). The read
# is non-destructive, a capped resolution is never digest-
# verified (settled digests describe settled states, not a
# mid-chain era), and raw8 refuses the cap by name.
#
# Server 1.10.0 completes the protocol surface for its stated
# purpose: the version named is only 2024-11-05 (newer client
# versions are negotiated down, never echoed); every successful
# result carries a resolved-path audit copy (which rootfs / dir /
# path the call's names actually resolved to); all tools carry
# annotations and an outputSchema; requests run on worker threads
# so notifications/cancelled genuinely stops a running call (its
# process group is killed, not just noted); and prompts/list +
# prompts/get serve three real prompts (enter_room,
# inspect_room_file, store_and_verify).
#
# put/get/ls treat the rootfs as the room's floor: files are stored
# and loaded from the host side, under a strict containment rule --
# the resolved real path must stay inside the rootfs. Escapes via
# ".." or via a symlink planted inside the room are refused by name
# (path_escapes_room). File size cap for put/get: 256 KiB.
#
# Rooms can be called by alias instead of by absolute path. The
# registry is a JSON file: rooms.json beside this script, or the path
# in the LWRAP_ROOMS_JSON environment variable:
#
#   {"rooms": {
#       "test":  {"rootfs": "/path/to/rootfs",
#                 "description": "a disposable test room"},
#       "rouka": {"dir": "/path/to/rooms/rouka",
#                 "description": "a room with a .lwrap.lnk, for view"}}}
#
# An entry may carry "rootfs" (for lwrap_run), "dir" (for lwrap_view),
# or both. The registry is re-read on every call, so editing it takes
# effect without restarting the server. Unknown aliases are refused
# by name. See rooms.example.json.
#
# MCP is the plumbing; lwrap is the room. The server adds no state of
# its own beyond the lwrap directory (the folder holding this script,
# sf_builder.py, spec_lwrap.json and the built ./lwrap binary).
#
# Protocol notes:
# - stdout carries ONLY JSON-RPC messages; diagnostics go to stderr.
# - A tool failure is a tools/call result with isError=true and the
#   lwrap refusal named in the text (e.g. "edge bind_rootfs failed"),
#   never a protocol-level error, and it never kills the server.
# - Children are spawned with stdin=DEVNULL so a room command can
#   never consume the MCP stream.
#
# Usage:
#   python3 sf_builder.py spec_lwrap.json --outdir .   # build lwrap
#   python3 mcp_server.py                              # serve on stdio
#
# MCP client config (stdio transport) example:
#   {"mcpServers": {"lwrap": {
#       "command": "python3",
#       "args": ["/path/to/lwrap/mcp_server.py"]}}}

import base64
import hashlib
import json
import os
import secrets
import signal
import subprocess
import sys
import threading
import time

from browser.tools import (tool_browser_open, tool_browser_navigate,
    tool_browser_inspect, tool_browser_click, tool_browser_type,
    tool_browser_screenshot, tool_browser_close, tool_browser_sessions)

PROTOCOL_VERSION = "2024-11-05"
# The server names only the protocol version it actually implements.
# Newer client versions are negotiated down to this one, never echoed.
SUPPORTED_VERSIONS = ["2024-11-05"]
SERVER_NAME = "lwrap"
SERVER_VERSION = "2.2.0"

HERE = os.path.dirname(os.path.abspath(__file__))
BUILDER = os.path.join(HERE, "sf_builder.py")
DEFAULT_SPEC = os.path.join(HERE, "spec_lwrap.json")
LWRAP = os.path.join(HERE, "lwrap")

MAX_OUTPUT = 64 * 1024          # bytes of stdout/stderr returned per call
DEFAULT_TIMEOUT = 15            # seconds for lwrap_run
MAX_TIMEOUT = 120


def log(msg):
    sys.stderr.write("lwrap-mcp: %s\n" % msg)
    sys.stderr.flush()


# ------------------------------------------------------------------
# Cancellation. Requests are dispatched on worker threads (see
# serve()), so the read loop stays free to receive a
# notifications/cancelled for a request that is still running.
# The registry maps a JSON-RPC request id to its cancel Event;
# the worker thread that owns the request carries the same Event
# in thread-local storage, and every subprocess wait below polls
# it. Cancelling an unknown or finished id is a silent no-op,
# exactly as the protocol prescribes.
# ------------------------------------------------------------------

_INFLIGHT = {}
_INFLIGHT_LOCK = threading.Lock()
_LOCAL = threading.local()
_GENERATION = [0]


class _CancelEdge:
    """One scope-penetrating edge, as an object:
        CXL : [ client@S0 : cancel(id) : room-cmd@S3 ]
    The edge is born at dispatch. Its coordinate is the pair
    (generation, request_id): the generation is this server
    scope's counter, advanced on every registration -- the wrap
    count beside the requestId's n, so a reused id is a different
    coordinate from its previous life. Its b-pole is the birth
    pair (event, proc): the Event parked in the registry, and the
    child process the worker captured when it spawned it (whose
    pid is also its pgid, the scope coordinate that spans the
    lwrap boundary and reaches the room command, a grandchild).
    A cancel Loads the registry by requestId, fires the parked
    Event, and the worker kills the pair's process group. A
    cancel for an unknown or finished coordinate finds no live
    pole and is a silent no-op: the tombstone algebra."""

    def __init__(self, request_id, generation):
        self.request_id = request_id
        self.generation = generation
        self.event = threading.Event()
        self.proc = None
        self.pgid = None

    def bind(self, proc):
        self.proc = proc
        self.pgid = proc.pid  # start_new_session: pgid == pid

    def coordinate(self):
        if self.pgid is None:
            return None
        return {"request_id": self.request_id,
                "generation": self.generation,
                "pgid": self.pgid}


def _register_cancel(req_id):
    with _INFLIGHT_LOCK:
        _GENERATION[0] += 1
        edge = _CancelEdge(req_id, _GENERATION[0])
        _INFLIGHT[req_id] = edge
    _LOCAL.cancel_edge = edge
    return edge


def _unregister_cancel(req_id):
    with _INFLIGHT_LOCK:
        _INFLIGHT.pop(req_id, None)
    _LOCAL.cancel_edge = None


def _request_cancel(req_id):
    with _INFLIGHT_LOCK:
        edge = _INFLIGHT.get(req_id)
    if edge is not None:
        edge.event.set()
        return True
    return False


def _cancelled():
    edge = getattr(_LOCAL, "cancel_edge", None)
    return edge is not None and edge.event.is_set()


def _cancel_edge_info():
    edge = getattr(_LOCAL, "cancel_edge", None)
    return edge.coordinate() if edge is not None else None


def _run_cancellable(argv, timeout, input_bytes=None):
    """Run a child like subprocess.run, but poll the current
    request's cancel Event (and the deadline) while waiting.
    Returns (returncode, stdout_bytes, stderr_bytes, timed_out,
    cancelled). On cancel or timeout the child is killed."""
    proc = subprocess.Popen(
        argv,
        stdin=subprocess.PIPE if input_bytes is not None
        else subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        start_new_session=True)
    _edge = getattr(_LOCAL, "cancel_edge", None)
    if _edge is not None:
        _edge.bind(proc)  # the b-pole of the request's cancel edge
    box = {}

    def _feed():
        try:
            out, err = proc.communicate(input=input_bytes)
            box["out"], box["err"] = out or b"", err or b""
        except Exception as e:  # surfaced as empty output + rc
            box["out"], box["err"] = b"", str(e).encode()

    feeder = threading.Thread(target=_feed, daemon=True)
    feeder.start()
    deadline = time.monotonic() + timeout
    timed_out = False
    cancelled = False
    while feeder.is_alive():
        feeder.join(0.05)
        if feeder.is_alive() and _cancelled():
            cancelled = True
            break
        if feeder.is_alive() and time.monotonic() >= deadline:
            timed_out = True
            break
    if timed_out or cancelled:
        # Kill the whole process group, not just the direct child:
        # lwrap's room command is a grandchild, and it holds the
        # output pipes open -- killing only lwrap would leave the
        # feeder thread waiting on the grandchild's lifetime.
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            proc.kill()
        feeder.join(5)
    return (proc.returncode, box.get("out", b""), box.get("err", b""),
            timed_out, cancelled)


# ------------------------------------------------------------------
# Progress (server 1.23.0). A tool call that carries a
# progressToken in params._meta may report how far it has got,
# as notifications/progress. The bar itself is a pure function,
# _progress_bar; the reporting side is thread-local, exactly
# like the cancel edge: handle() parks the (token, emit) pair
# for the duration of the call, and a handler that has progress
# to show calls _report_progress. Reports are throttled to
# changes of the rendered bar, so a handler may report on every
# step without flooding the stream; the final step (done >=
# total) is always sent. A call without a token reports nothing
# and its result is byte-identical to before -- progress is a
# view of the work, never part of it.
# ------------------------------------------------------------------


def _progress_bar(done, total, width=20):
    """Render one progress bar: "[####------] 40% (4/10)".

    Pure: no I/O, no state. done is clamped into [0, total];
    a non-positive total renders an empty bar at 0% (there is
    nothing to be a fraction of). The fill is floor(frac *
    width), the percent is floor(frac * 100)."""
    if total is None or total <= 0:
        return "[%s] 0%% (%s/%s)" % ("-" * width, done, total)
    done = max(0, min(done, total))
    # Integer arithmetic only: float frac*100 lands a hair under
    # the true value at some steps (29/100 -> 28.999...), which
    # would render two different steps with the same percent.
    fill = (done * width) // total
    pct = (done * 100) // total
    return "[%s%s] %d%% (%d/%d)" % (
        "#" * fill, "-" * (width - fill), pct, done, total)


def _set_progress_context(token, emit):
    if token is None or emit is None:
        _LOCAL.progress_ctx = None
    else:
        _LOCAL.progress_ctx = {"token": token, "emit": emit,
                               "last_key": None, "final_sent": False}


def _clear_progress_context():
    _LOCAL.progress_ctx = None


def _report_progress(done, total, message=None):
    """Emit notifications/progress for the current call, if the
    client asked for it. Returns True when a notification was
    actually sent. No context (no token, or a direct handle()
    call with no emit wired) is a silent no-op. Throttled to
    changes of the bar's fill and percent -- the (done/total)
    counts in the message change on every step and would defeat
    the throttle on their own; the final step is sent once."""
    ctx = getattr(_LOCAL, "progress_ctx", None)
    if ctx is None:
        return False
    bar = _progress_bar(done, total)
    key = bar.rsplit(" (", 1)[0]
    final = total is not None and total > 0 and done >= total
    if key == ctx["last_key"] and (not final or ctx["final_sent"]):
        return False
    ctx["last_key"] = key
    if final:
        ctx["final_sent"] = True
    params = {"progressToken": ctx["token"], "progress": done,
              "message": message if message is not None else bar}
    if total is not None:
        params["total"] = total
    try:
        ctx["emit"]({"jsonrpc": "2.0",
                     "method": "notifications/progress",
                     "params": params})
    except Exception:
        return False
    return True


# ------------------------------------------------------------------
# Room alias registry (rooms.json). Re-read on every call: the
# registry is data on the floor, not state in the server.
# ------------------------------------------------------------------

REGISTRY_ENV = "LWRAP_ROOMS_JSON"
DEFAULT_REGISTRY = os.path.join(HERE, "rooms.json")


def registry_path():
    return os.environ.get(REGISTRY_ENV) or DEFAULT_REGISTRY


def load_registry():
    """Return (rooms_dict, error_text). No registry file is not an
    error: it simply means no aliases are registered."""
    path = registry_path()
    if not os.path.isfile(path):
        return {}, None
    try:
        with open(path) as f:
            data = json.load(f)
    except (OSError, ValueError) as e:
        return None, "rooms_registry_invalid: %s (%s)" % (path, e)
    rooms = data.get("rooms") if isinstance(data, dict) else None
    if not isinstance(rooms, dict):
        return None, ("rooms_registry_invalid: %s "
                      "(expected an object with a 'rooms' object)" % path)
    for name, entry in rooms.items():
        if not isinstance(entry, dict):
            return None, ("rooms_registry_invalid: entry %r "
                          "is not an object" % name)
    return rooms, None


def resolve_alias(alias, field):
    """Resolve an alias to its 'rootfs' or 'dir' path.
    Return (path, error_text)."""
    rooms, err = load_registry()
    if err:
        return None, err
    entry = rooms.get(alias)
    if entry is None:
        known = ", ".join(sorted(rooms)) or "(none)"
        return None, "unknown_room_alias: %s (known: %s)" % (alias, known)
    path = entry.get(field)
    if not path:
        return None, "room_has_no_%s: %s" % (field, alias)
    return path, None


def tool_rooms(args):
    rooms, err = load_registry()
    if err:
        return (err, None, True)
    listing = []
    for name in sorted(rooms):
        entry = rooms[name]
        item = {"name": name}
        for field in ("rootfs", "dir", "description"):
            if entry.get(field):
                item[field] = entry[field]
        listing.append(item)
    info = {"registry": registry_path(), "rooms": listing}
    return (json.dumps(info, indent=2, ensure_ascii=False), info, False)


# ------------------------------------------------------------------
# Tool implementations. Each returns (text, structured, is_error).
# ------------------------------------------------------------------

def _clip(data):
    if len(data) > MAX_OUTPUT:
        return data[:MAX_OUTPUT].decode("utf-8", "replace") + "\n... [truncated]"
    return data.decode("utf-8", "replace")


def tool_build(args):
    spec = args.get("spec") or DEFAULT_SPEC
    outdir = args.get("outdir") or HERE
    if not os.path.isfile(spec):
        return ("spec_not_found: %s" % spec, None, True)
    if not os.path.isdir(outdir):
        return ("outdir_not_found: %s" % outdir, None, True)
    rc, cout, cerr, timed_out, cancelled = _run_cancellable(
        [sys.executable, BUILDER, spec, "--outdir", outdir], 180)
    if cancelled:
        return ("cancelled: request cancelled by client", None, True)
    if timed_out:
        return ("build_timeout: builder did not finish within "
                "180 seconds", None, True)
    out = _clip(cout + cerr)
    if rc != 0:
        return ("build_failed (rc=%d):\n%s" % (rc, out), None, True)
    binary = os.path.join(outdir, "lwrap")
    if not os.path.isfile(binary):
        return ("build_failed: builder reported success but %s is missing"
                % binary, None, True)
    blob = open(binary, "rb").read()
    info = {"path": binary, "size_bytes": len(blob),
            "sha256": hashlib.sha256(blob).hexdigest(),
            "resolved_spec": os.path.realpath(spec),
            "resolved_outdir": os.path.realpath(outdir)}
    return (json.dumps(info, indent=2), info, False)


def _require_binary():
    if not os.path.isfile(LWRAP):
        return "lwrap_not_built: %s is missing; call lwrap_build first" % LWRAP
    return None


# ------------------------------------------------------------------
# The room's own log: three channels on the room's floor, under
# /log -- stdout.log (what runs printed to stdout), stderr.log
# (what they printed to stderr) and warn.log (the server's own
# warnings about the runs: timed out, cancelled, output
# truncated, exited nonzero). A program has two output streams;
# the third channel is the house's ledger of judgments, kept
# apart so a reader never has to guess which lines are the
# program's and which are the house's. Records carry a per-room
# sequence number (@run seq=N) shared across the three channels
# for one run. Appending is server bookkeeping (like stamping
# the resident bundle): it is done host-side, under the same
# containment rule as everything else, and a logging failure is
# reported in the run's result, never fatal to the run itself.
# ------------------------------------------------------------------

LOG_CHANNELS = ("stdout", "stderr", "warn")
LOG_CAP = 1 << 20  # bytes returned per channel by lwrap_query


def _log_file(rootfs, channel):
    """Host path of /log/<channel>.log, or None if it would
    escape the room. A rootfs that does not exist gets no log:
    logging must never create a room that was not there (an
    early cut of this function cheerfully created
    /nonexistent-rootfs/log on the host -- the named-refusal
    test caught it by watching its refusal text change)."""
    if not os.path.isdir(rootfs):
        return None
    host, _norm, err = _room_target(rootfs, "/log/%s.log" % channel)
    if err:
        return None
    logdir = os.path.dirname(host)
    root_real = os.path.realpath(rootfs)
    if os.path.lexists(logdir) and not _within(
            root_real, os.path.realpath(logdir)):
        return None
    try:
        os.makedirs(logdir, exist_ok=True)
    except OSError:
        return None
    resolved = os.path.realpath(host)
    if not _within(root_real, resolved):
        return None
    return resolved


def _next_log_seq(rootfs):
    path = _log_file(rootfs, "stdout")
    if path is None or not os.path.isfile(path):
        return 1
    try:
        with open(path, "rb") as f:
            return f.read().count(b"@run seq=") + 1
    except OSError:
        return 1


def _append_room_log(rootfs, command, cout, cerr, exit_code,
                     timed_out, cancelled):
    """Append one run to the room's three log channels.
    Returns (seq, warnings, error_text)."""
    warnings = []
    if timed_out:
        warnings.append("run_timed_out")
    if cancelled:
        warnings.append("run_cancelled")
    if len(cout) > MAX_OUTPUT or len(cerr) > MAX_OUTPUT:
        warnings.append("output_truncated")
    if exit_code not in (0, None) and not timed_out and not cancelled:
        warnings.append("exit_nonzero:%d" % exit_code)
    if not os.path.isdir(rootfs):
        return None, warnings, None
    seq = _next_log_seq(rootfs)
    header = ("@run seq=%d exit=%s timed_out=%d cancelled=%d "
              "cmd=%s\n" % (seq,
                            "-" if exit_code is None else exit_code,
                            1 if timed_out else 0,
                            1 if cancelled else 0,
                            json.dumps([str(c) for c in command],
                                       ensure_ascii=False)))
    try:
        for channel, blob in (("stdout", cout), ("stderr", cerr)):
            path = _log_file(rootfs, channel)
            if path is None:
                return seq, warnings, "path_escapes_room: /log"
            with open(path, "ab") as f:
                f.write(header.encode("utf-8"))
                f.write(blob)
                if blob and not blob.endswith(b"\n"):
                    f.write(b"\n")
        if warnings:
            path = _log_file(rootfs, "warn")
            if path is None:
                return seq, warnings, "path_escapes_room: /log"
            with open(path, "a", encoding="utf-8") as f:
                for w in warnings:
                    f.write("seq=%d warning=%s cmd=%s\n"
                            % (seq, w, json.dumps(
                                [str(c) for c in command],
                                ensure_ascii=False)))
    except OSError as e:
        return seq, warnings, "log_write_failed: %s" % e
    return seq, warnings, None


def _read_room_log(rootfs, channel):
    """(content_text, size_bytes, error_text): the channel's
    tail, capped at LOG_CAP with the cut noted in the text."""
    host, _norm, err = _room_target(rootfs, "/log/%s.log" % channel)
    if err:
        return None, 0, err
    resolved = os.path.realpath(host)
    if not _within(os.path.realpath(rootfs), resolved):
        return None, 0, "path_escapes_room: /log/%s.log" % channel
    if not os.path.isfile(resolved):
        return "", 0, None
    size = os.path.getsize(resolved)
    with open(resolved, "rb") as f:
        if size > LOG_CAP:
            f.seek(size - LOG_CAP)
            blob = f.read()
            text = ("... [older log cut: showing the last %d of "
                    "%d bytes]\n" % (LOG_CAP, size))
            text += blob.decode("utf-8", "replace")
            return text, size, None
        return f.read().decode("utf-8", "replace"), size, None


def tool_run(args):
    missing = _require_binary()
    if missing:
        return (missing, None, True)
    rootfs = args.get("rootfs")
    if args.get("room") and rootfs:
        return ("conflicting_arguments: give room or rootfs, not both",
                None, True)
    if args.get("room"):
        rootfs, err = resolve_alias(str(args["room"]), "rootfs")
        if err:
            return (err, None, True)
    if not rootfs:
        return ("missing_argument: rootfs (or room, an alias)", None, True)
    command = args.get("command")
    if not command or not isinstance(command, list):
        return ("missing_argument: command (a non-empty array)", None, True)
    timeout = args.get("timeout_sec") or DEFAULT_TIMEOUT
    try:
        timeout = max(1, min(int(timeout), MAX_TIMEOUT))
    except (TypeError, ValueError):
        return ("bad_argument: timeout_sec must be an integer", None, True)
    devices = args.get("devices")
    if devices is not None and not isinstance(devices, list):
        return ("bad_argument: devices must be a list of paths",
                None, True)
    argv = [LWRAP, "--root", rootfs]
    if args.get("pid", True):
        argv.append("--pid")
    if args.get("proc", False):
        argv.append("--proc")
    # Network default reversed (2026-12-31): host network is the
    # default, local-only namespace is opt-in (net=true or "local").
    # Host mode also carries the host proxy environment into the room
    # (the ELF installs a minimal env, so without this the room is
    # effectively local-only: DNS/egress fail). LWRAP_NET_ENV=0
    # restores the old minimal-env behaviour.
    _net = args.get("net", False)
    _local = _net is True or str(_net).lower() in ("local", "isolated")
    if _local:
        argv.append("--net")
    elif os.environ.get("LWRAP_NET_ENV", "1") != "0" and os.path.isdir(rootfs):
        _proxy = ["%s=%s" % (k, os.environ[k]) for k in
                  ("http_proxy", "https_proxy", "HTTP_PROXY",
                   "HTTPS_PROXY", "all_proxy", "ALL_PROXY",
                   "no_proxy", "NO_PROXY") if os.environ.get(k)]
        if _proxy:
            command = ["/usr/bin/env"] + _proxy + [str(c) for c in command]
        # Carry the host CA bundle (egress proxy TLS) into the room.
        try:
            _ca = os.environ.get("SSL_CERT_FILE")
            if _ca and os.path.isfile(_ca):
                _dst = os.path.join(rootfs, "etc", "ssl", "host-ca.pem")
                os.makedirs(os.path.dirname(_dst), exist_ok=True)
                if not os.path.exists(_dst) or \
                        open(_dst, "rb").read() != open(_ca, "rb").read():
                    import shutil as _sh2
                    _sh2.copyfile(_ca, _dst)
                if _proxy:
                    command = ["/usr/bin/env",
                               "SSL_CERT_FILE=/etc/ssl/host-ca.pem",
                               "REQUESTS_CA_BUNDLE=/etc/ssl/host-ca.pem",
                               "CURL_CA_BUNDLE=/etc/ssl/host-ca.pem",
                               "GIT_SSL_CAINFO=/etc/ssl/host-ca.pem",
                               "NODE_EXTRA_CA_CERTS=/etc/ssl/host-ca.pem",
                               ] + command[1:]
        except Exception:
            pass
        # Carry host /etc/hosts entries (proxy hostname) into the room.
        try:
            _hosts = os.path.join(rootfs, "etc", "hosts")
            _cur = open(_hosts).read() if os.path.exists(_hosts) else ""
            _add = [ln for ln in open("/etc/hosts")
                    if ln.strip() and not ln.startswith("#")
                    and ln.split()[-1] not in _cur]
            if _add:
                with open(_hosts, "a") as f:
                    f.writelines(_add)
        except Exception:
            pass
    if args.get("cpus"):
        argv += ["--cpus", str(args["cpus"])]
    for d in devices or []:
        argv += ["--device", str(d)]
    if args.get("workdir"):
        argv += ["--workdir", str(args["workdir"])]
    argv += ["--"] + [str(c) for c in command]
    # Lifetime scope (1.15.0): the deadline lives inside the
    # room as an event scope built from two parkings under
    # /park -- lifetime (token / limit / count / closed) and
    # death (token / pid / status) -- held by
    # /resident/roomscope, an ELF generated from a spec by
    # sf_builder, the same birth as lwrap itself. The timer
    # resident is the lifetime parking's only writer: at its
    # own 20 ms cadence it load-checks (a displaced generation
    # dies silently), advances count by overwrite, and at the
    # limit parks closed=1 and dies. The command is born under
    # a watcher child, which parks the pid at once, loads the
    # command's death with wait4, and parks it as a status.
    # The holder's only verb is the event Load: it waits with
    # poll and no timeout on an inotify watch over /park and
    # a SIGCHLD signalfd, and when that Load returns it loads
    # the parkings and branches on their content -- a parked
    # status is the command's death, closed=1 is the deadline
    # (kill the command group, one token-carrying fired line,
    # exit 124). In the event scope the Load is the signal:
    # signal and content arrive in the same act, and wait4 in
    # the holder only reaps. The server's own watch remains
    # only as an outer watchdog (deadline + grace); it does
    # not fire in normal runs.
    # A rootfs that does not exist is lwrap's own named refusal
    # (edge bind_rootfs failed): never manufacture a room shell
    # by installing residents into it. The wrap applies only to
    # rooms that are actually there.
    have_room = os.path.isdir(rootfs)
    token = None
    if have_room:
        err = ensure_residents(rootfs)
        if err:
            return (err, None, True)
        token = secrets.token_hex(8)
        wrapped = ["/resident/roomscope", "--", str(timeout),
                   token] + [str(c) for c in command]
        argv = argv[:-len(command)] + wrapped
    rc, cout, cerr, outer_out, cancelled = _run_cancellable(
        argv, timeout + 15 if have_room else timeout)
    room_fired = False
    if token is not None:
        fired_line = ("@roomscope %s fired\n" % token).encode()
        room_fired = fired_line in cerr
        if room_fired:
            cerr = cerr.replace(fired_line, b"", 1)
    timed_out = (room_fired or outer_out) and not cancelled
    if timed_out:
        result_timer = "roomscope" if room_fired else "server_watchdog"
    result = {"stdout": _clip(cout), "stderr": _clip(cerr),
              "exit_code": None if (timed_out or cancelled) else rc,
              "timed_out": timed_out, "cancelled": cancelled,
              "resolved_rootfs": os.path.realpath(rootfs)}
    if timed_out:
        result["timeout_enforced_by"] = result_timer
    if args.get("room"):
        result["room"] = str(args["room"])
    _cxl = _cancel_edge_info()
    if _cxl is not None:
        result["cancel_edge"] = _cxl
    is_error = timed_out or cancelled or rc != 0
    if cancelled:
        result["error"] = "cancelled: request cancelled by client"
    seq, warnings, log_err = _append_room_log(
        rootfs, command, cout, cerr, result["exit_code"],
        timed_out, cancelled)
    if seq is not None:
        result["log_seq"] = seq
    if warnings:
        result["warnings"] = warnings
    if log_err:
        result["log_error"] = log_err
    return (json.dumps(result, indent=2), result, is_error)


def tool_view(args):
    missing = _require_binary()
    if missing:
        return (missing, None, True)
    room = args.get("dir")
    if args.get("room") and room:
        return ("conflicting_arguments: give room or dir, not both",
                None, True)
    if args.get("room"):
        room, err = resolve_alias(str(args["room"]), "dir")
        if err:
            return (err, None, True)
    if not room:
        return ("missing_argument: dir (or room, an alias)", None, True)
    rc, cout, cerr, timed_out, cancelled = _run_cancellable(
        [LWRAP, "--view", str(room)], 30)
    if cancelled:
        return ("cancelled: request cancelled by client", None, True)
    if timed_out:
        return ("view_timeout: lwrap --view did not finish within "
                "30 seconds", None, True)
    text = _clip(cout + cerr)
    if rc != 0:
        return ("view_refused (rc=%d): %s" % (rc, text.strip()),
                None, True)
    info = {"view": text, "resolved_dir": os.path.realpath(str(room))}
    if args.get("room"):
        info["room"] = str(args["room"])
    return (text, info, False)


QUERY_HELP = """lwrap_query -- ask a room about itself. Read-only verbs:

  (empty)            this help
  help               this help
  log                the room's log: all three channels
  log stdout         what runs in this room printed to stdout
  log stderr         what they printed to stderr
  log warn           the house's warnings about the runs
                     (timed out / cancelled / output truncated /
                     exited nonzero), kept in /log/warn.log
  ls [path]          list a directory in the room (default /)
  get <path>         load a file from the room
  view               the room's composed identity (needs the
                     room alias, not a bare rootfs)
  rooms              the alias registry (the map of rooms)

The log lives inside the room, under /log: every lwrap_run
appends its full stdout and stderr there under a shared
sequence number (@run seq=N), plus a warn record whenever the
house had something to note. Results of lwrap_run are clipped
views; the log is the full record.

Examples:
  lwrap_query {room: "test", query: ""}
  lwrap_query {room: "test", query: "log warn"}
  lwrap_query {room: "test", query: "ls /work"}"""

QUERY_VERBS = ["log", "log stdout", "log stderr", "log warn",
               "ls", "get", "view", "rooms", "help"]


def tool_query(args):
    q = str(args.get("query") or "").strip()
    if q == "" or q.lower() == "help":
        rootfs, err = resolve_rootfs(args)
        info = {"help": QUERY_HELP, "verbs": QUERY_VERBS}
        if not err:
            info["resolved_rootfs"] = os.path.realpath(rootfs)
            if args.get("room"):
                info["room"] = str(args["room"])
        return (QUERY_HELP, info, False)
    parts = q.split()
    verb = parts[0].lower()
    if verb == "log":
        rootfs, err = resolve_rootfs(args)
        if err:
            return (err, None, True)
        channels = [parts[1].lower()] if len(parts) > 1 \
            else list(LOG_CHANNELS)
        for c in channels:
            if c not in LOG_CHANNELS:
                return ("unknown_log_channel: %s (channels: %s)"
                        % (c, ", ".join(LOG_CHANNELS)), None, True)
        blocks = {}
        sizes = {}
        for c in channels:
            text, size, err = _read_room_log(rootfs, c)
            if err:
                return (err, None, True)
            blocks[c] = text
            sizes[c] = size
        if len(channels) == 1:
            info = {"channel": channels[0],
                    "content": blocks[channels[0]],
                    "size_bytes": sizes[channels[0]]}
            text = blocks[channels[0]]
        else:
            info = {"channel": "all", "channels": blocks,
                    "sizes": sizes}
            text = "\n".join("== %s ==\n%s" % (c, blocks[c])
                             for c in channels)
        info.update(_resolved_note(args, rootfs))
        return (text, info, False)
    if verb in ("ls", "get"):
        sub = {"room": args.get("room"), "rootfs": args.get("rootfs")}
        if verb == "ls":
            sub["path"] = parts[1] if len(parts) > 1 else "/"
            return tool_ls(sub)
        if len(parts) < 2:
            return ("missing_argument: get needs a path, "
                    "for example 'get /work/data.txt'", None, True)
        sub["path"] = parts[1]
        return tool_get(sub)
    if verb == "view":
        if not args.get("room"):
            return ("query_view_needs_room_alias: view reads the "
                    "room's .lwrap.lnk via its registry dir; call "
                    "with room, not rootfs", None, True)
        return tool_view({"room": args["room"]})
    if verb == "rooms":
        return tool_rooms({})
    return ("unknown_query: %s (send an empty query for help; "
            "verbs: %s)" % (parts[0], ", ".join(QUERY_VERBS)),
            None, True)


# ------------------------------------------------------------------
# lwrap_regex (1.20.0; spans basis added 1.21.0; edit-shift with
# the amplitude/unitary ledger added 1.22.0): search a file on
# a room's floor with the
# library's Perl-flavored regexp engine (link-compiler/regexp.py:
# pattern -> Thompson NFA -> subset-construction DFA). Stage 1:
# the engine runs here, on the host; the file itself is loaded
# through the roomget resident exactly like lwrap_get, so the
# size cap is the house cap MAX_FILE (256 KiB) and containment
# is _room_target's. Stage 2 (not done): a generated resident
# ELF per pattern, cached by pattern digest, walking inside
# the room.
#
# The engine's canonical home stays in the library: no copy is
# vendored here (a copy would drift from the original), it is
# loaded by path, lazily, on first use. Every failure to find,
# load or compile is a named refusal; the server never dies
# because the engine is absent or a pattern is bad.
# ------------------------------------------------------------------

REGEX_MAX_STATES = 1024
REGEX_DEFAULT_MAX_MATCHES = 100
_regexp_mod = None
_regexp_err = None


def _load_regexp():
    global _regexp_mod, _regexp_err
    if _regexp_mod is not None:
        return _regexp_mod, None
    if _regexp_err is not None:
        return None, _regexp_err
    import importlib.util
    cands = []
    env = os.environ.get("LWRAP_REGEXP_PY")
    if env:
        cands.append(env)
    cands.append(os.path.join(HERE, "regexp.py"))
    cands.append(os.path.join(HERE, "..", "link-compiler",
                              "regexp.py"))
    path = None
    for cand in cands:
        if os.path.isfile(cand):
            path = os.path.abspath(cand)
            break
    if path is None:
        _regexp_err = ("regex_engine_unavailable: regexp.py not "
                       "found (looked in: %s)" % ", ".join(cands))
        return None, _regexp_err
    try:
        spec = importlib.util.spec_from_file_location(
            "lwrap_regexp_engine", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    except Exception as e:
        _regexp_err = ("regex_engine_unavailable: %s failed to "
                       "load (%s)" % (path, e))
        return None, _regexp_err
    _regexp_mod = mod
    return mod, None


def _regex_compile(mod, pat):
    """Compile pat (bytes) with the house state cap.
    Return (dfa, error_text)."""
    try:
        return mod.compile_pattern(pat,
                                   max_states=REGEX_MAX_STATES), None
    except mod.RegexError as e:
        msg = str(e)
        if "states" in msg:
            return None, ("regex_too_many_states: pattern exceeds "
                          "%d DFA states (cap %d)"
                          % (REGEX_MAX_STATES, REGEX_MAX_STATES))
        return None, "regex_pattern_invalid: %s" % msg
    except Exception as e:
        return None, "regex_pattern_invalid: %s" % e


def _regex_line_spans(adfa, line, only_first_start=False):
    """Leftmost-longest spans of an anchored DFA over one line.
    adfa is the pattern compiled again with a '^' anchor in
    front, so a walk starting at s accepts exactly when the
    pattern matches starting at s; the longest accepting end
    wins. (Python re reports leftmost-first instead: on
    alternations whose branches match different lengths, the
    lengths can differ. Existence -- which lines match -- is
    the same language either way.)"""
    n = adfa.nstates
    rev = [[] for _ in range(n)]
    for s in range(n):
        for t in adfa.table[s]:
            rev[t].append(s)
    live = [False] * n
    stack = [s for s in range(n) if adfa.accept[s]]
    for s in stack:
        live[s] = True
    while stack:
        s = stack.pop()
        for p in rev[s]:
            if not live[p]:
                live[p] = True
                stack.append(p)
    spans = []
    size = len(line)
    s = 0
    first = True
    while s <= size:
        if only_first_start and not first:
            break
        first = False
        st = 0
        best = None
        if adfa.accept[st] & 1 or (s == size and adfa.accept[st] & 2):
            best = s
        p = s
        while p < size:
            st = adfa.table[st][adfa.classmap[line[p]]]
            p += 1
            if adfa.accept[st] & 1 or (p == size
                                       and adfa.accept[st] & 2):
                best = p
            if not live[st]:
                break
        if best is None:
            s += 1
            continue
        spans.append((s, best))
        s = best if best > s else s + 1
    return spans


def _span_compose_pair(a, b):
    """Compose two span records over the identical [start, end):
    the overlap algebra of the 2026-11-13 span-unitary
    experiment. Returns (live, ledger). With the same unitary
    the amplitudes add (S + S is amplitude 2). With opposite
    unitaries they cancel along a's unitary: an exact cancel
    leaves no live span and one amplitude-0 ledger record
    (kind "cancelled"); a partial cancel leaves the residue
    under the stronger side's unitary. Regex matches only ever
    carry unitary +1, so this is exercised at function level,
    not through the tool."""
    if (a["start"], a["end"]) != (b["start"], b["end"]):
        raise ValueError("_span_compose_pair needs identical "
                         "spans, got [%d, %d) and [%d, %d)"
                         % (a["start"], a["end"],
                            b["start"], b["end"]))
    if a["unitary"] == b["unitary"]:
        live = dict(a)
        live["amplitude"] = a["amplitude"] + b["amplitude"]
        return live, []
    net = a["amplitude"] - b["amplitude"]
    if net == 0:
        return None, [{"start": a["start"], "end": a["end"],
                       "amplitude": 0, "kind": "cancelled"}]
    live = dict(a if net > 0 else b)
    live["amplitude"] = abs(net)
    return live, []


def _edit_transform_spans(records, edit_at, edit_len):
    """Apply one edit to span records in file coordinates.
    A record carries start/end plus payload (line, text_b,
    amplitude, unitary). Returns (live, ledger): the live
    records are the spans of the edited file; the ledger holds
    the amplitude-0 remains -- the inserted region, deleted
    spans and clipped-off parts -- in the shapes the
    span-unitary design fixed, so nothing the edit covered
    vanishes without a record. text_b is sliced byte-exactly:
    every boundary lies inside one line, so file-coordinate
    differences are byte offsets into the matched bytes."""
    p = edit_at
    live = []
    ledger = []
    if edit_len > 0:
        L = edit_len
        for rec in records:
            s, e = rec["start"], rec["end"]
            if e <= p:
                live.append(rec)
            elif s >= p:
                r = dict(rec)
                r["start"] = s + L
                r["end"] = e + L
                live.append(r)
            else:
                left = dict(rec)
                left["end"] = p
                left["text_b"] = rec["text_b"][:p - s]
                right = dict(rec)
                right["start"] = p + L
                right["end"] = e + L
                right["text_b"] = rec["text_b"][p - s:]
                live.append(left)
                live.append(right)
        ledger.append({"start": p, "end": p + L, "amplitude": 0,
                       "kind": "inserted"})
        return live, ledger
    D = -edit_len
    q = p + D
    for rec in records:
        s, e = rec["start"], rec["end"]
        tb = rec["text_b"]
        if e <= p:
            live.append(rec)
        elif s >= q:
            r = dict(rec)
            r["start"] = s - D
            r["end"] = e - D
            live.append(r)
        elif s >= p and e <= q:
            ledger.append({"amplitude": 0, "kind": "deleted",
                           "orig_start": s, "orig_end": e})
        elif s < p and e > q:
            r = dict(rec)
            r["end"] = e - D
            r["text_b"] = tb[:p - s] + tb[q - s:]
            live.append(r)
            ledger.append({"amplitude": 0, "kind": "clipped",
                           "orig_start": p, "orig_end": q})
        elif s < p:
            r = dict(rec)
            r["end"] = p
            r["text_b"] = tb[:p - s]
            live.append(r)
            ledger.append({"amplitude": 0, "kind": "clipped",
                           "orig_start": p, "orig_end": e})
        else:
            r = dict(rec)
            r["start"] = p
            r["end"] = e - D
            r["text_b"] = tb[q - s:]
            live.append(r)
            ledger.append({"amplitude": 0, "kind": "clipped",
                           "orig_start": s, "orig_end": q})
    # Pieces that meet exactly at the deletion point with the
    # same line, amplitude and unitary merge back into one
    # span: this is what makes insert-then-delete an exact
    # roundtrip (the split pieces of one span rejoin), and in
    # the edited file the joined region is contiguous anyway.
    merged = []
    for r in live:
        if (merged and r["start"] == p and merged[-1]["end"] == p
                and merged[-1]["line"] == r["line"]
                and merged[-1]["amplitude"] == r["amplitude"]
                and merged[-1]["unitary"] == r["unitary"]):
            top = dict(merged[-1])
            top["end"] = r["end"]
            top["text_b"] = top["text_b"] + r["text_b"]
            merged[-1] = top
        else:
            merged.append(r)
    return merged, ledger


def tool_regex(args):
    rootfs, err = resolve_rootfs(args)
    if err:
        return (err, None, True)
    host, norm, err = _room_target(rootfs, args.get("path"))
    if err:
        return (err, None, True)
    if args.get("pattern") is None:
        return ("missing_argument: pattern", None, True)
    pattern = str(args["pattern"])
    mode = str(args.get("mode") or "lines")
    if mode not in ("lines", "spans", "count"):
        return ("bad_argument: mode must be lines, spans or count",
                None, True)
    # Edit-shift (1.22.0): edit_at/edit_len describe one
    # hypothetical edit in file coordinates; the spans are
    # reported for the edited file. Shape refusals come first;
    # the range refusals need the file, so they wait until the
    # data is loaded.
    edit_at = args.get("edit_at")
    edit_len = args.get("edit_len")
    if (edit_at is None) != (edit_len is None):
        return ("bad_argument: edit_at and edit_len must be "
                "given together", None, True)
    edit = None
    if edit_at is not None:
        if (isinstance(edit_at, bool)
                or not isinstance(edit_at, int)
                or isinstance(edit_len, bool)
                or not isinstance(edit_len, int)):
            return ("bad_argument: edit_at and edit_len must "
                    "be integers", None, True)
        if edit_len == 0:
            return ("bad_argument: edit_len must not be 0",
                    None, True)
        if mode != "spans":
            return ("bad_argument: edit_at/edit_len only apply "
                    "to spans mode", None, True)
        edit = (edit_at, edit_len)
    base = str(args.get("base") or "line")
    if base not in ("line", "file"):
        return ("bad_argument: base must be line or file",
                None, True)
    if base == "file" and mode != "spans":
        return ("bad_argument: base=file only applies to spans "
                "mode", None, True)
    if edit is not None:
        # The edit is stated in file coordinates, so an edit
        # call's basis is file whatever base says.
        base = "file"
    max_matches = args.get("max_matches")
    if max_matches is None:
        max_matches = REGEX_DEFAULT_MAX_MATCHES
    if (isinstance(max_matches, bool)
            or not isinstance(max_matches, int)
            or max_matches < 1):
        return ("bad_argument: max_matches must be a positive "
                "integer", None, True)
    mod, err = _load_regexp()
    if err:
        return (err, None, True)
    pat = pattern.encode("utf-8")
    dfa, err = _regex_compile(mod, pat)
    if err:
        return (err, None, True)
    adfa = None
    if mode == "spans":
        adfa, err = _regex_compile(mod, b"^(?:" + pat + b")")
        if err:
            return (err, None, True)
    # The file is loaded inside the room by the roomget
    # resident, exactly as lwrap_get loads it: existence,
    # directory and size refusals keep the resident's names.
    rnorm = _resolved_norm(rootfs, host)
    header, data, errt = _call_resident(
        rootfs, "roomget", [rnorm], norm, rnorm,
        cap=MAX_FILE + 64 * 1024)
    if errt:
        return errt
    lines = data.split(b"\n")
    if lines and lines[-1] == b"":
        lines.pop()
    if not data:
        lines = []
    if edit is not None:
        p, L = edit
        if p < 0 or p > len(data):
            return ("edit_out_of_range: edit_at %d outside "
                    "[0, %d]" % (p, len(data)), None, True)
        if L < 0 and p - L > len(data):
            return ("edit_beyond_eof: deletion [%d, %d) extends "
                    "beyond end of file (%d bytes)"
                    % (p, p - L, len(data)), None, True)
    matches = []
    total = 0
    records = []
    # A pattern headed by ^ or \A can only match at a line's
    # first position: the anchored walk then tries start 0 only
    # (the walk grants a beginning-of-line at its start, which
    # would otherwise over-match at later positions). A ^ in a
    # later alternation branch is not detected here -- spans
    # for such patterns may over-match; lines/count are exact.
    head_anchored = pat.startswith(b"^") or pat.startswith(b"\\A")
    head = 0
    for lineno, line in enumerate(lines, 1):
        _report_progress(lineno, len(lines))
        line_head = head
        head += len(line) + 1
        if mode == "spans":
            spans = _regex_line_spans(adfa, line,
                                      only_first_start=head_anchored)
            total += len(spans)
            for s, e in spans:
                if edit is not None:
                    # Collect every span in file coordinates;
                    # the edit transform (and the max_matches
                    # cap) applies to the whole set afterwards.
                    records.append(
                        {"line": lineno, "start": s + line_head,
                         "end": e + line_head,
                         "text_b": line[s:e],
                         "amplitude": 1, "unitary": 1})
                elif len(matches) < max_matches:
                    entry = {"line": lineno,
                             "start": s + line_head
                             if base == "file" else s,
                             "end": e + line_head
                             if base == "file" else e}
                    if base == "file":
                        entry["line_head_offset"] = line_head
                    entry["text"] = line[s:e].decode("utf-8",
                                                     "replace")
                    matches.append(entry)
        elif dfa.search(line):
            total += 1
            if mode == "lines" and len(matches) < max_matches:
                matches.append(
                    {"line": lineno,
                     "text": line.decode("utf-8", "replace")})
    ledger = None
    if edit is not None:
        live, ledger = _edit_transform_spans(records, edit[0],
                                             edit[1])
        total = len(live)
        matches = [{"line": rec["line"], "start": rec["start"],
                    "end": rec["end"],
                    "text": rec["text_b"].decode("utf-8",
                                                 "replace"),
                    "amplitude": 1, "unitary": 1}
                   for rec in live[:max_matches]]
    info = {"path": norm, "pattern": pattern, "mode": mode,
            "basis": base,
            "states": dfa.nstates, "size_bytes": len(data),
            "total_matches": total,
            "truncated": total > len(matches) and mode != "count",
            "max_matches": max_matches, "matches": matches}
    if mode == "count":
        info["truncated"] = False
    if ledger is not None:
        info["ledger"] = ledger
    info.update(_resolved_note(args, rootfs, host))
    return (json.dumps(info, indent=2, ensure_ascii=False),
            info, False)


# ------------------------------------------------------------------
# Resident runtime (server 1.9.0): the file tools below no longer
# touch the room's floor from the host. Each call runs a small
# static ELF -- a "resident" -- inside the room through the lwrap
# binary, and the resident does the reading / writing / counting /
# digesting there. The server keeps only the scaffolding: registry
# resolution, argument handling, containment of the requested path
# (_room_target), and rebuilding the JSON shapes.
#
# A resident answers with one LWRAPRES1 frame on stdout:
#   "LWRAPRES1 <header_len>\n" + key=value header lines + content
# A refusal is the current named text on stderr plus exit code 1;
# the server passes that text through unchanged (after mapping the
# resolved room path back to the requested one).
# ------------------------------------------------------------------

RESIDENT_DIR = os.path.join(HERE, "residents", "bin")
RESIDENT_NAMES = ["cat", "roomls", "roomget", "roomput", "rm",
                  "lcarry", "bag8", "roomscope", "roomtimer"]
RESIDENT_TIMEOUT = 120


def _resident_digest():
    h = hashlib.sha256()
    for name in RESIDENT_NAMES:
        with open(os.path.join(RESIDENT_DIR, name), "rb") as f:
            blob = f.read()
        h.update(name.encode("ascii"))
        h.update(b"\x00")
        h.update(blob)
    return h.hexdigest()


def ensure_residents(rootfs):
    """Install the resident bundle at <rootfs>/resident/ if the
    stamp there does not match the bundle's digest. This is tool
    placement (scaffolding), not a tool's work: the same category
    as lwrap_build placing the generated ELF. Best effort: on a
    read-only floor an already-installed bundle still serves.
    Returns an error text or None."""
    try:
        want = _resident_digest()
    except OSError:
        return ("resident_bundle_missing: %s" % RESIDENT_DIR)
    dest = os.path.join(rootfs, "resident")
    stamp = os.path.join(dest, ".bundle_stamp")
    try:
        with open(stamp) as f:
            cur = f.read().strip()
    except OSError:
        cur = None
    if cur == want and all(
            os.path.isfile(os.path.join(dest, n))
            for n in RESIDENT_NAMES):
        return None
    try:
        os.makedirs(dest, exist_ok=True)
        for name in RESIDENT_NAMES:
            with open(os.path.join(RESIDENT_DIR, name), "rb") as f:
                blob = f.read()
            tmp = os.path.join(dest, ".%s.tmp-%d" % (name, os.getpid()))
            with open(tmp, "wb") as f:
                f.write(blob)
            os.chmod(tmp, 0o755)
            os.replace(tmp, os.path.join(dest, name))
        tmp = os.path.join(dest, ".stamp.tmp-%d" % os.getpid())
        with open(tmp, "w") as f:
            f.write(want + "\n")
        os.replace(tmp, stamp)
    except OSError:
        pass
    for name in RESIDENT_NAMES:
        if not os.path.isfile(os.path.join(dest, name)):
            return ("resident_missing: /resident/%s is not "
                    "installed in this room" % name)
    return None


def run_resident(rootfs, argv, stdin_bytes=None, cap=1 << 20):
    """Run one resident inside the room via the lwrap ELF.
    Returns (returncode, stdout_bytes, stderr_text, timed_out,
    cancelled)."""
    full = [LWRAP, "--root", rootfs, "--pid", "--"] + argv
    rc, out, err, timed_out, cancelled = _run_cancellable(
        full, RESIDENT_TIMEOUT, input_bytes=stdin_bytes)
    if cancelled:
        return (None, out, "cancelled: request cancelled by client",
                False, True)
    return (rc, out, err.decode("utf-8", "replace"), timed_out, False)


def _parse_frame(out):
    """Split a LWRAPRES1 frame into (header_dict, content_bytes),
    or None if the frame is malformed."""
    if not out.startswith(b"LWRAPRES1 "):
        return None
    nl = out.find(b"\n")
    if nl < 0:
        return None
    try:
        hlen = int(out[10:nl])
    except ValueError:
        return None
    header_raw = out[nl + 1:nl + 1 + hlen]
    if len(header_raw) != hlen:
        return None
    header = {}
    for line in header_raw.decode("utf-8", "replace").splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            header[key] = value
    return header, out[nl + 1 + hlen:]


def _call_resident(rootfs, name, rargs, norm, resolved_norm,
                   stdin_bytes=None, cap=1 << 20, expect_frame=True):
    """Shared resident invocation for the file tools.
    Returns (header, content, error_triple); on success the error
    triple is None, on failure header/content are None."""
    missing = _require_binary()
    if missing:
        return None, None, (missing, None, True)
    err = ensure_residents(rootfs)
    if err:
        return None, None, (err, None, True)
    rc, out, stderr_text, timed_out, cancelled = run_resident(
        rootfs, ["/resident/" + name] + rargs,
        stdin_bytes=stdin_bytes, cap=cap)
    if cancelled:
        return None, None, (
            "cancelled: request cancelled by client", None, True)
    if timed_out:
        return None, None, (
            "resident_timeout: /resident/%s did not finish within "
            "%d seconds" % (name, RESIDENT_TIMEOUT), None, True)
    if len(out) > cap:
        return None, None, (
            "resident_output_too_large: /resident/%s produced "
            "more than %d bytes" % (name, cap), None, True)
    if rc != 0:
        text = stderr_text.strip()
        if resolved_norm != norm:
            text = text.replace(resolved_norm, norm)
        if not text:
            text = ("resident_failed: /resident/%s exited with "
                    "code %s" % (name, rc))
        return None, None, (text, None, True)
    if not expect_frame:
        return {}, b"", None
    parsed = _parse_frame(out)
    if parsed is None:
        return None, None, (
            "resident_protocol_error: /resident/%s returned no "
            "LWRAPRES1 frame" % name, None, True)
    return parsed[0], parsed[1], None


def _resolved_norm(rootfs, host):
    """The room-absolute path of the fully resolved host path.
    _room_target has already proven the resolution stays inside
    the room, so this is the path the resident should work on:
    with symlinks resolved host-side, the resident sees exactly
    the file the current implementation would have touched."""
    root_real = os.path.realpath(rootfs)
    resolved = os.path.realpath(host)
    if resolved == root_real:
        return "/"
    return resolved[len(root_real):]


def _render_int_arg(value, falsy_default):
    """Render an integer-ish tool argument for a resident.
    falsy_default=True mirrors `int(args.get(k) or DEFAULT)`:
    a falsy value renders as "D" (the resident applies the same
    default). Otherwise the value is coerced with int() here --
    argument handling is server scaffolding -- and rendered
    canonically; an uncoercible value renders as "!", which the
    resident refuses with the current bad_argument text."""
    if falsy_default and not value:
        return "D"
    if value is None:
        return "D"
    try:
        return str(int(value))
    except (TypeError, ValueError, OverflowError):
        return "!"


# ------------------------------------------------------------------
# File tools: Store (put) / Load (get) / list (ls) on a room's floor.
# Containment: the resolved real path must stay inside the rootfs.
# ------------------------------------------------------------------

MAX_FILE = 256 * 1024


def zero_check(data):
    """The text/binary judgment: True (text) iff no NUL byte."""
    return b"\x00" not in data


def data_kind(data):
    return "text" if zero_check(data) else "binary"


def resolve_rootfs(args):
    """Shared room/rootfs argument handling for run/put/get/ls.
    Return (rootfs, error_text)."""
    rootfs = args.get("rootfs")
    if args.get("room") and rootfs:
        return None, ("conflicting_arguments: give room or rootfs, "
                      "not both")
    if args.get("room"):
        rootfs, err = resolve_alias(str(args["room"]), "rootfs")
        if err:
            return None, err
    if not rootfs:
        return None, "missing_argument: rootfs (or room, an alias)"
    if not os.path.isdir(rootfs):
        return None, "rootfs_not_found: %s" % rootfs
    return rootfs, None


def _resolved_note(args, rootfs, host=None):
    """The audit copy of where a name actually resolved: every
    successful file-tool result carries the room alias (when one
    was given), the real path of the rootfs it landed in, and the
    real path of the target inside it. Names are for calling;
    this is the record of where the call went."""
    note = {"resolved_rootfs": os.path.realpath(rootfs)}
    if args.get("room"):
        note["room"] = str(args["room"])
    if host is not None:
        note["resolved_path"] = os.path.realpath(host)
    return note


def _within(root_real, path):
    return (path == root_real
            or path.startswith(root_real.rstrip(os.sep) + os.sep))


def _room_target(rootfs, inside):
    """Map a room-absolute path (e.g. /tmp/x) into the rootfs and
    verify containment of the resolved path. Return (host_path,
    normalised_inside, error_text). Symlinks on the final component
    are followed here; callers that write check for links first."""
    if inside is None or str(inside) == "":
        return None, None, "missing_argument: path"
    root_real = os.path.realpath(rootfs)
    # Paths are room-absolute. A ".." that would climb above the
    # room's root is an escape attempt, refused rather than clamped.
    rel = os.path.normpath(str(inside).lstrip("/"))
    if rel == ".." or rel.startswith(".." + os.sep):
        return None, None, ("path_escapes_room: %s climbs above the "
                            "room's root" % inside)
    norm = "/" if rel == "." else "/" + rel
    host = root_real + norm
    resolved = os.path.realpath(host)
    if not _within(root_real, resolved):
        return None, norm, ("path_escapes_room: %s resolves outside "
                            "the room" % inside)
    return host, norm, None


# --- the sha256 carry ledger (1.17.0) -------------------------
# A file's sha256 is computed once, at its birth, and carried
# in a floor ledger (/park/digests: one line per file --
# path, sha256, size, mtime_ns, kind). A digest_only load
# consults the ledger first: if the file's current size and
# mtime still match its birth record, the carried digest is
# returned without reading the file at all. Otherwise the
# digest is computed inside the room as before and the
# ledger is (re)registered -- a first sighting is an adoption
# birth. The ledger is an accelerator, never the record of
# truth: every ledger operation is best-effort, and a failure
# only costs a recomputation next time. What a carried digest
# certifies is the bytes at birth; a same-size rewrite with a
# restored mtime defeats the stat check by construction (the
# owner's own forgery is out of scope, as with manifest
# schemes generally).

def _digest_ledger_file(rootfs):
    return os.path.join(rootfs, "park", "digests")


def _digest_ledger_load(rootfs):
    entries = {}
    try:
        with open(_digest_ledger_file(rootfs), "r",
                  encoding="utf-8") as f:
            for line in f:
                parts = line.rstrip("\n").split("\t")
                if len(parts) == 5:
                    path, sha, size, mtime_ns, kind = parts
                    entries[path] = {
                        "sha256": sha, "size": int(size),
                        "mtime_ns": int(mtime_ns), "kind": kind}
    except (OSError, ValueError):
        pass
    return entries


def _digest_ledger_write(rootfs, entries):
    try:
        park = os.path.join(rootfs, "park")
        os.makedirs(park, exist_ok=True)
        tmp = _digest_ledger_file(rootfs) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            for path in sorted(entries):
                e = entries[path]
                f.write("%s\t%s\t%d\t%d\t%s\n"
                        % (path, e["sha256"], e["size"],
                           e["mtime_ns"], e["kind"]))
        os.rename(tmp, _digest_ledger_file(rootfs))
    except OSError:
        pass


def _digest_register(rootfs, norm, sha, size, kind, host):
    """Record a birth (or adoption) in the carry ledger."""
    try:
        st = os.stat(host)
    except OSError:
        return
    entries = _digest_ledger_load(rootfs)
    entries[norm] = {"sha256": sha, "size": size,
                     "mtime_ns": st.st_mtime_ns, "kind": kind}
    _digest_ledger_write(rootfs, entries)


def _digest_forget(rootfs, norm):
    """Drop a birth record whose file a tool has mutated in
    ways the ledger did not attend (the bag tools); the next
    digest load re-adopts by computation."""
    entries = _digest_ledger_load(rootfs)
    if norm in entries:
        del entries[norm]
        _digest_ledger_write(rootfs, entries)


# ------------------------------------------------------------------
# lwrap_mecab (1.24.0; byte spans 1.25.0): decompose text with
# MeCab into morphemes
# (mode "tokens") or keywords (mode "keywords": nouns by base form
# plus latin runs, the house rule of the 2026-11-13 content index).
# The engine is mecab_engine.py beside this server, run per call by
# the mecab venv's python (mecab-python3 + ipadic): the server
# stays stdlib-only, exactly as the regexp engine is kept outside
# and loaded by path. Every failure to find or run the engine is a
# named refusal (mecab_engine_unavailable); the server never dies.
# Paths may be overridden with LWRAP_MECAB_PY / LWRAP_MECAB_ENGINE.
# ------------------------------------------------------------------

MECAB_MAX_TEXT = 256 * 1024


def _mecab_paths():
    py = os.environ.get("LWRAP_MECAB_PY") or os.path.join(
        HERE, ".venv", "bin", "python")
    eng = os.environ.get("LWRAP_MECAB_ENGINE") or os.path.join(
        HERE, "mecab_engine.py")
    return py, eng


def tool_mecab(args):
    text = args.get("text")
    if text is None:
        return ("missing_argument: text", None, True)
    if not isinstance(text, str):
        return ("bad_argument: text must be a string", None, True)
    if len(text.encode("utf-8")) > MECAB_MAX_TEXT:
        return ("bad_argument: text over the 256 KiB cap", None, True)
    mode = str(args.get("mode") or "keywords")
    if mode not in ("tokens", "keywords"):
        return ("bad_argument: mode must be tokens or keywords",
                None, True)
    py, eng = _mecab_paths()
    if not os.path.isfile(py) or not os.path.isfile(eng):
        return ("mecab_engine_unavailable: engine not found "
                "(looked for %s and %s)" % (py, eng), None, True)
    try:
        proc = subprocess.run(
            [py, eng],
            input=json.dumps({"text": text, "mode": mode},
                             ensure_ascii=False),
            capture_output=True, text=True, timeout=60)
    except Exception as e:
        return ("mecab_engine_unavailable: engine failed to run "
                "(%s)" % e, None, True)
    if proc.returncode != 0:
        return ("mecab_engine_unavailable: engine exited %d (%s)"
                % (proc.returncode, proc.stderr.strip()[:200]),
                None, True)
    try:
        data = json.loads(proc.stdout)
    except Exception as e:
        return ("mecab_engine_unavailable: engine output is not "
                "JSON (%s)" % e, None, True)
    info = {"mode": mode, "engine": "mecab-ipadic",
            "tokens": data.get("tokens", []),
            "keywords": data.get("keywords", []),
            "distinct": data.get("distinct", 0)}
    info["token_count"] = len(info["tokens"])
    info["keyword_count"] = len(info["keywords"])
    return (json.dumps(info, indent=2, ensure_ascii=False),
            info, False)


# lwrap_replay (1.27.0): parallel replay instances inside a room.
# Mechanism from the 2026-12-31 operator-jev week replay: the house
# (input ledger + classifier) is copied onto the room floor, N replay
# instances run in parallel sessions, and each input is judged with
# its input-moment environment restored (previous inputs in the same
# chat, timestamp, attachment channel). A shard that dies with
# roomscope timer_lost (exit 125) is retried once, alone.
# ------------------------------------------------------------------

def tool_replay(args):
    import concurrent.futures as _cf
    import time as _time
    room = args.get("room")
    if not room:
        return ("missing_argument: room", None, True)
    script = str(args.get("script") or
                 "/work/replay-house/replay_instance.py")
    python = str(args.get("python") or "/opt/python/bin/python3")
    try:
        shards = int(args.get("shards") or 4)
    except (TypeError, ValueError):
        return ("bad_argument: shards must be an integer", None, True)
    if not 1 <= shards <= 8:
        return ("bad_argument: shards must be 1..8", None, True)
    def one(shard):
        cmd = [python, script, str(shard), str(shards)]
        if args.get("input"):
            cmd.append(str(args["input"]))
        text, info, is_err = tool_run(
            {"room": room, "command": cmd, "net": args.get("net"),
             "timeout_sec": args.get("timeout_sec") or 60})
        retried = False
        if is_err or (info or {}).get("exit_code") == 125:
            retried = True
            text, info, is_err = tool_run(
                {"room": room, "command": cmd, "net": args.get("net"),
                 "timeout_sec": args.get("timeout_sec") or 60})
        return {"shard": shard, "retried": retried,
                "exit_code": (info or {}).get("exit_code"),
                "stdout": (info or {}).get("stdout", text or ""),
                "error": text if is_err else None}
    t0 = _time.time()
    with _cf.ThreadPoolExecutor(max_workers=shards) as ex:
        results = list(ex.map(one, range(shards)))
    wall = round(_time.time() - t0, 3)
    failed = [r["shard"] for r in results
              if r["error"] or r["exit_code"] not in (0, None)]

    # Remodel (2026-12-31, lined): shard results are generations,
    # never overwritten in place. Each replay appends replay_history.tsv
    # beside the script, copies shard_N.tsv to shard_N.gen<G>.tsv, and
    # rebuilds replay.blnk (LNKR5 instance-image manifest).
    # LWRAP_REPLAY_LEDGER=0 restores the pre-remodel behaviour.
    ledger = None
    if not failed and os.environ.get("LWRAP_REPLAY_LEDGER", "1") != "0":
        try:
            import hashlib as _hl, json as _json, shutil as _sh
            import struct as _st
            rootfs, _err = resolve_alias(str(room), "rootfs")
            base = os.path.join(rootfs, os.path.dirname(script).lstrip("/"))
            hist = os.path.join(base, "replay_history.tsv")
            gen = (sum(1 for _ in open(hist)) if os.path.exists(hist) else 1)
            fps = []
            for i in range(shards):
                src = os.path.join(base, "shard_%d.tsv" % i)
                dst = os.path.join(base, "shard_%d.gen%d.tsv" % (i, gen))
                _sh.copyfile(src, dst)
                fps.append(_hl.sha256(open(dst, "rb").read()).hexdigest()[:16])
            new = not os.path.exists(hist)
            with open(hist, "a") as f:
                if new:
                    f.write("gen\ttime\tnote\tshard_fps\n")
                f.write("%d\t%s\treplay\t%s\n" % (
                    gen, _time.strftime("%Y-%m-%d %H:%M:%S"), ",".join(fps)))
            def _fp(p):
                return _hl.sha256(open(p, "rb").read()).hexdigest()[:16]
            manifest = {"kind": "replay-instance-image",
                        "script": _fp(os.path.join(base, os.path.basename(script))),
                        "generation": gen, "shards": fps,
                        "history": _fp(hist)}
            inp = args.get("input") or "/work/replay-house/classified_week.tsv"
            ipath = os.path.join(rootfs, str(inp).lstrip("/"))
            if os.path.exists(ipath):
                manifest["input"] = _fp(ipath)
            payload = _json.dumps(manifest, sort_keys=True).encode()
            blob = (b"LNKR5" + bytes([1, len(manifest)])
                    + _st.pack("<I", len(payload)) + payload)
            blob += _hl.sha256(blob).digest()[:8]
            with open(os.path.join(base, "replay.blnk"), "wb") as f:
                f.write(blob)
            ledger = {"generation": gen, "shard_fps": fps,
                      "blnk_bytes": len(blob),
                      "blnk_fp": _hl.sha256(blob).hexdigest()[:16]}
        except Exception as e:
            ledger = {"error": str(e)}
    info = {"room": room, "script": script, "shards": shards,
            "ledger": ledger,
            "wall_sec": wall, "failed_shards": failed,
            "results": results}
    lines = ["replay room=%s shards=%d wall=%.3fs failed=%s"
             % (room, shards, wall, failed)]
    for r in results:
        lines.append("shard %d rc=%s retried=%s %s" % (
            r["shard"], r["exit_code"], r["retried"],
            (r["stdout"] or "").strip()))
    if ledger and "generation" in ledger:
        lines.append("replay-ledger bound: gen=%d blnk=%dB fp=%s"
                     % (ledger["generation"], ledger["blnk_bytes"],
                        ledger["blnk_fp"]))
    return ("\n".join(lines), info, bool(failed))


def tool_put(args):
    rootfs, err = resolve_rootfs(args)
    if err:
        return (err, None, True)
    host, norm, err = _room_target(rootfs, args.get("path"))
    if err:
        return (err, None, True)
    if args.get("content") is not None and args.get("content_base64"):
        return ("conflicting_arguments: give content or "
                "content_base64, not both", None, True)
    if args.get("content") is not None:
        data = str(args["content"]).encode("utf-8")
    elif args.get("content_base64"):
        try:
            data = base64.b64decode(str(args["content_base64"]),
                                    validate=True)
        except ValueError:
            return ("bad_argument: content_base64 is not valid base64",
                    None, True)
    else:
        return ("missing_argument: content (or content_base64)",
                None, True)
    if len(data) > MAX_FILE:
        return ("file_too_large: %d bytes (cap %d)"
                % (len(data), MAX_FILE), None, True)
    if os.path.islink(host):
        return ("path_is_symlink: %s" % norm, None, True)
    if os.path.isdir(host):
        return ("not_a_file: %s is a directory" % norm, None, True)
    # The write itself happens inside the room: roomput receives
    # the bytes on stdin, creates parent directories (never
    # through a symlink component), writes to a temp name and
    # renames it into place. Containment of the requested path
    # was already proven by _room_target's realpath check above;
    # the resident works on the resolved path.
    rnorm = _resolved_norm(rootfs, host)
    _h, _c, errt = _call_resident(
        rootfs, "roomput", [rnorm], norm, rnorm,
        stdin_bytes=data, cap=64 * 1024, expect_frame=False)
    if errt:
        return errt
    info = {"path": norm, "size_bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest()}
    info.update(_resolved_note(args, rootfs, host))
    # The birth of the digest: the sha256 this put computed
    # anyway is carried into the floor ledger, so a later
    # digest_only can answer without re-reading the file.
    _digest_register(rootfs, norm, info["sha256"], len(data),
                     "b" if b"\0" in data else "t", host)
    return (json.dumps(info, indent=2), info, False)


def tool_get(args):
    rootfs, err = resolve_rootfs(args)
    if err:
        return (err, None, True)
    host, norm, err = _room_target(rootfs, args.get("path"))
    if err:
        return (err, None, True)
    if args.get("digest_only"):
        # The sha256 carry (1.17.0): if the floor ledger holds
        # this file's birth record and the file's size and
        # mtime still match it, answer from the ledger -- the
        # file itself is not read. A missing or stale record
        # falls through to the computation below, whose result
        # is then registered (adoption / renewal).
        ent = _digest_ledger_load(rootfs).get(norm)
        if ent is not None:
            try:
                st = os.stat(host)
            except OSError:
                st = None
            if (st is not None and st.st_size == ent["size"]
                    and st.st_mtime_ns == ent["mtime_ns"]):
                info = {"path": norm, "size_bytes": ent["size"],
                        "sha256": ent["sha256"],
                        "kind": ("text" if ent["kind"] == "t"
                                 else "binary"),
                        "digest_only": True,
                        "digest_source": "carried"}
                info.update(_resolved_note(args, rootfs, host))
                return (json.dumps(info, indent=2,
                                   ensure_ascii=False),
                        info, False)
    # roomget reads the file once inside the room and returns the
    # digest, the zero-check kind and the bytes in one frame, so
    # the digest can never describe different bytes than the
    # content. Existence / directory / size refusals keep the
    # current texts and are raised by the resident.
    rnorm = _resolved_norm(rootfs, host)
    header, data, errt = _call_resident(
        rootfs, "roomget", [rnorm], norm, rnorm,
        cap=MAX_FILE + 64 * 1024)
    if errt:
        return errt
    info = {"path": norm, "size_bytes": int(header["size"]),
            "sha256": header["sha256"],
            "kind": "text" if header["kind"] == "t" else "binary"}
    info.update(_resolved_note(args, rootfs, host))
    if args.get("digest_only"):
        # The sha256 pre-check (1.16.0): sameness is judged by
        # the digest alone, computed inside the room by the
        # resident, and the content never reaches the caller.
        # Equal data is not moved; the caller compares this
        # digest with what it already holds parked, and only a
        # mismatch justifies a full load. (The kind here is the
        # zero-check kind, before any UTF-8 decoding nuance.)
        # The computed digest is registered in the carry
        # ledger (1.17.0), so the next check can be answered
        # from the ledger without reading the file.
        info["digest_only"] = True
        info["digest_source"] = "computed"
        _digest_register(rootfs, norm, info["sha256"],
                         info["size_bytes"], header["kind"], host)
        return (json.dumps(info, indent=2, ensure_ascii=False),
                info, False)
    # Text/binary is judged by the zero-check mechanism: no NUL
    # byte means text. UTF-8 validity alone does not make text --
    # "a\x00b" decodes fine but is binary by the zero-check.
    if info["kind"] == "text":
        try:
            info["encoding"] = "utf-8"
            info["content"] = data.decode("utf-8")
        except UnicodeDecodeError:
            info["kind"] = "binary"
            info["encoding"] = "base64"
            info["content"] = base64.b64encode(data).decode("ascii")
    else:
        info["encoding"] = "base64"
        info["content"] = base64.b64encode(data).decode("ascii")
    return (json.dumps(info, indent=2, ensure_ascii=False), info, False)


def tool_ls(args):
    rootfs, err = resolve_rootfs(args)
    if err:
        return (err, None, True)
    host, norm, err = _room_target(rootfs, args.get("path") or "/")
    if err:
        return (err, None, True)
    # roomls walks the directory inside the room (lstat per
    # entry) and returns name<TAB>type<TAB>size lines; the server
    # sorts by name and rebuilds the JSON shape.
    rnorm = _resolved_norm(rootfs, host)
    header, content, errt = _call_resident(
        rootfs, "roomls", [rnorm], norm, rnorm,
        cap=4 * 1024 * 1024 + 64 * 1024)
    if errt:
        return errt
    entries = []
    for line in content.decode("utf-8", "surrogateescape").splitlines():
        if not line:
            continue
        name, kind, size = line.rsplit("\t", 2)
        entries.append({"name": name, "type": kind,
                        "size": int(size)})
    entries.sort(key=lambda e: e["name"])
    info = {"path": norm, "entries": entries}
    info.update(_resolved_note(args, rootfs, host))
    return (json.dumps(info, indent=2, ensure_ascii=False), info, False)


def tool_read(args):
    rootfs, err = resolve_rootfs(args)
    if err:
        return (err, None, True)
    host, norm, err = _room_target(rootfs, args.get("path"))
    if err:
        return (err, None, True)
    # The lcarry resident replays this tool's semantics inside
    # the room: UTF-8 check, record parsing with the physical-
    # order format/duplicate refusals, gap census, range checks.
    # The header carries the census; the content is the range's
    # bodies, each followed by "\n".
    rnorm = _resolved_norm(rootfs, host)
    s_arg = _render_int_arg(args.get("start"), True)
    e_arg = _render_int_arg(args.get("end"), True)
    header, content, errt = _call_resident(
        rootfs, "lcarry", [rnorm, s_arg, e_arg], norm, rnorm,
        cap=MAX_FILE + 128 * 1024)
    if errt:
        return errt
    start = int(header["start"])
    end = int(header["end"])
    text = content.decode("utf-8")
    bodies = text.split("\n")
    if bodies and bodies[-1] == "":
        bodies.pop()
    lines = [{"n": n, "text": bodies[n - start]}
             for n in range(start, end + 1)]
    info = {"path": norm, "start": start, "end": end,
            "lines": lines,
            "text": text,
            "records": int(header["records"]),
            "number_min": int(header["number_min"]),
            "number_max": int(header["number_max"]),
            "gap_count": int(header["gap_count"]),
            "gaps": [int(x) for x in header["gaps"].split(",")
                     if x != ""]}
    info.update(_resolved_note(args, rootfs, host))
    return (json.dumps(info, indent=2, ensure_ascii=False), info, False)


BAG8_MAGIC = b"LCARRY8\x00"
READ8_CAP = 4 * 1024 * 1024
TOMBSTONE = 1 << 63


def _bag_parse(blob):
    """Parse a bag8 blob -> (total_len, want_sha, nlines, entries)
    or (None, named_error). Entries are (line, data8, offset,
    tombstone) in physical order; lines are numbered from 1."""
    if len(blob) < 48 or (len(blob) - 48) % 16 != 0:
        return None, ("not_line8_bag_format: bad length %d"
                      % len(blob))
    total_len = int.from_bytes(blob[8:16], "little")
    want_sha = blob[16:48]
    nlines = (total_len + 7) // 8
    entries = []
    body = blob[48:]
    for i in range(0, len(body), 16):
        raw = int.from_bytes(body[i:i + 8], "little")
        line = raw & (TOMBSTONE - 1)
        if line < 1 or line > nlines:
            return None, ("not_line8_bag_format: tag %d is not a "
                          "line of 1..%d" % (line, nlines))
        entries.append((line, body[i + 8:i + 16], 48 + i,
                        bool(raw & TOMBSTONE)))
    return (total_len, want_sha, nlines, entries), None


def _bag_resolve(entries):
    """Resolve generations: a later record wins, a tombstone
    deletes. Returns (state, deleted, generations, winner_offset)
    where state maps line -> data8 for present lines, and
    generations counts superseded records (the fragmentation)."""
    state = {}
    deleted = set()
    winner_off = {}
    generations = 0
    for line, data, off, tomb in entries:
        if line in state or line in deleted:
            generations += 1
        if tomb:
            state.pop(line, None)
            winner_off.pop(line, None)
            deleted.add(line)
        else:
            state[line] = data
            winner_off[line] = off
            deleted.discard(line)
    return state, deleted, generations, winner_off


def _fold_path(host):
    return host + ".fold.json"


def _load_fold(host, bag_size):
    """The folded ledger for a bag, or None if absent or stale
    (the bag grew after the fold, so its offsets/digest no longer
    describe the present bag)."""
    try:
        with open(_fold_path(host), "r", encoding="utf-8") as f:
            fold = json.load(f)
    except (OSError, ValueError):
        return None
    if fold.get("format") != "lwrap-fold8-1":
        return None
    if fold.get("bag_size") != bag_size:
        return None
    return fold


def tool_read8(args):
    rootfs, err = resolve_rootfs(args)
    if err:
        return (err, None, True)
    host, norm, err = _room_target(rootfs, args.get("path"))
    if err:
        return (err, None, True)
    # The bag8 resident replays this tool's semantics inside the
    # room: raw8 arithmetic seek, the arithmetic fold, the scan
    # fallback with generation resolution, and the header / fold
    # digest settlements -- in the current order, with the
    # current refusal texts. The header carries the result's
    # fields; the content is the range's bytes.
    rnorm = _resolved_norm(rootfs, host)
    s_arg = _render_int_arg(args.get("start"), False)
    e_arg = _render_int_arg(args.get("end"), False)
    c_arg = _render_int_arg(args.get("max_records"), False)
    header, data, errt = _call_resident(
        rootfs, "bag8", ["read", rnorm, s_arg, e_arg, c_arg],
        norm, rnorm,
        cap=READ8_CAP + 64 * 1024)
    if errt:
        return errt
    info = {"path": norm, "format": header["format"],
            "start": int(header["start"]),
            "end": int(header["end"]),
            "lines_total": int(header["lines_total"])}
    if header["format"] == "bag8":
        info["records"] = int(header["records"])
        info["generations"] = int(header["generations"])
    if "max_records" in header:
        info["max_records"] = int(header["max_records"])
    if "records_total" in header:
        info["records_total"] = int(header["records_total"])
    info["via"] = header["via"]
    if header["format"] == "bag8":
        info["digest_verified"] = header["digest_verified"] == "1"
        info["digest_via"] = header["digest_via"] or None
    info["kind"] = "text" if header["kind"] == "t" else "binary"
    info["byte_length"] = int(header["byte_length"])
    info["content_base64"] = base64.b64encode(data).decode("ascii")
    info.update(_resolved_note(args, rootfs, host))
    return (json.dumps(info, indent=2), info, False)


def _ensure_parent(rootfs, host, norm):
    """Create the target's parent directories without ever
    following a planted symlink out of the room (same rule as
    lwrap_put). Returns a named error string or None."""
    root_real = os.path.realpath(rootfs)
    parent = os.path.dirname(host)
    ancestor = parent
    while not os.path.exists(ancestor):
        ancestor = os.path.dirname(ancestor)
    if not _within(root_real, os.path.realpath(ancestor)):
        return ("path_escapes_room: parent of %s resolves outside "
                "the room" % norm)
    os.makedirs(parent, exist_ok=True)
    return None


def _open_bag(args, create_line=None, create_len=0):
    """Shared opening for the bag writers: resolves the target and
    returns (host, norm, blob, parsed) or an error triple."""
    rootfs, err = resolve_rootfs(args)
    if err:
        return (None, None, None, None, (err, None, True))
    host, norm, err = _room_target(rootfs, args.get("path"))
    if err:
        return (None, None, None, None, (err, None, True))
    if os.path.isdir(host):
        return (None, None, None, None,
                ("not_a_file: %s is a directory" % norm, None, True))
    if os.path.exists(host):
        if os.path.getsize(host) > READ8_CAP:
            return (None, None, None, None,
                    ("file_too_large: %s (cap %d)" % (norm, READ8_CAP),
                     None, True))
        with open(host, "rb") as f:
            blob = f.read()
        if not blob.startswith(BAG8_MAGIC):
            return (None, None, None, None,
                    ("not_line8_bag_format: %s exists and is not a "
                     "bag8" % norm, None, True))
        parsed, perr = _bag_parse(blob)
        if perr:
            return (None, None, None, None,
                    ("%s (in %s)" % (perr, norm), None, True))
        return (host, norm, blob, parsed, None)
    if create_line is None:
        return (None, None, None, None,
                ("file_not_found: %s" % norm, None, True))
    perr2 = _ensure_parent(rootfs, host, norm)
    if perr2:
        return (None, None, None, None, (perr2, None, True))
    total_len = 8 * (create_line - 1) + create_len
    blob = (BAG8_MAGIC + total_len.to_bytes(8, "little")
            + b"\x00" * 32)
    parsed, perr = _bag_parse(blob)
    assert perr is None
    return (host, norm, blob, parsed, None)


def tool_store8(args):
    try:
        line = int(args.get("line"))
    except (TypeError, ValueError):
        return ("bad_argument: line must be an integer", None, True)
    if line < 1:
        return ("line_out_of_range: line %d; lines are numbered "
                "from 1" % line, None, True)
    b64 = args.get("data_base64")
    if not isinstance(b64, str):
        return ("bad_argument: data_base64 is required", None, True)
    try:
        data = base64.b64decode(b64, validate=True)
    except ValueError:
        return ("bad_argument: data_base64 is not valid base64",
                None, True)
    if not 1 <= len(data) <= 8:
        return ("bad_argument: a line is 1..8 bytes, got %d"
                % len(data), None, True)
    rootfs, err = resolve_rootfs(args)
    if err:
        return (err, None, True)
    host, norm, err = _room_target(rootfs, args.get("path"))
    if err:
        return (err, None, True)
    # The bag8 resident performs the open (creating the bag if
    # absent), the header total_len patch and the record append
    # inside the room; the line's bytes arrive on its stdin.
    rnorm = _resolved_norm(rootfs, host)
    header, _c, errt = _call_resident(
        rootfs, "bag8", ["store", rnorm, str(line)], norm, rnorm,
        stdin_bytes=data, cap=64 * 1024)
    if errt:
        return errt
    info = {"path": norm, "line": line,
            "total_len": int(header["total_len"]),
            "records": int(header["records"]),
            "bag_size": int(header["bag_size"]),
            "note": "appended as a new generation; no record moved"}
    info.update(_resolved_note(args, rootfs, host))
    _digest_forget(rootfs, norm)
    return (json.dumps(info, indent=2), info, False)


def tool_drop8(args):
    try:
        line = int(args.get("line"))
    except (TypeError, ValueError):
        return ("bad_argument: line must be an integer", None, True)
    if line < 1:
        return ("line_out_of_range: line %d; lines are numbered "
                "from 1" % line, None, True)
    rootfs, err = resolve_rootfs(args)
    if err:
        return (err, None, True)
    host, norm, err = _room_target(rootfs, args.get("path"))
    if err:
        return (err, None, True)
    # The bag8 resident resolves the generations, confirms the
    # line is present and appends the tombstone inside the room.
    rnorm = _resolved_norm(rootfs, host)
    header, _c, errt = _call_resident(
        rootfs, "bag8", ["drop", rnorm, str(line)], norm, rnorm,
        cap=64 * 1024)
    if errt:
        return errt
    info = {"path": norm, "line": line,
            "records": int(header["records"]),
            "note": "tombstone appended; no record moved"}
    info.update(_resolved_note(args, rootfs, host))
    _digest_forget(rootfs, norm)
    return (json.dumps(info, indent=2), info, False)


def tool_rollback8(args):
    rootfs, err = resolve_rootfs(args)
    if err:
        return (err, None, True)
    host, norm, err = _room_target(rootfs, args.get("path"))
    if err:
        return (err, None, True)
    # The bag8 resident resolves the present state and the era
    # state (first max_records records), then appends the
    # compensating generations inside the room: restoring
    # records for lines whose era value differs or was dropped,
    # tombstones for lines born after the era. No record moves;
    # the rollback itself becomes history.
    rnorm = _resolved_norm(rootfs, host)
    c_arg = _render_int_arg(args.get("max_records"), False)
    header, _c, errt = _call_resident(
        rootfs, "bag8", ["rewind", rnorm, c_arg], norm, rnorm,
        cap=64 * 1024)
    if errt:
        return errt
    info = {"path": norm,
            "max_records": int(header["max_records"]),
            "records_before": int(header["records_before"]),
            "records": int(header["records"]),
            "restored": int(header["restored"]),
            "dropped": int(header["dropped"]),
            "note": "rollback by appended generations; "
                    "no record moved"}
    info.update(_resolved_note(args, rootfs, host))
    _digest_forget(rootfs, norm)
    return (json.dumps(info, indent=2), info, False)


def tool_defrag(args):
    mode = args.get("mode") or "fold"
    if mode not in ("fold", "materialize"):
        return ("bad_argument: mode must be \"fold\" or "
                "\"materialize\"", None, True)
    rootfs, err = resolve_rootfs(args)
    if err:
        return (err, None, True)
    host, norm, err = _room_target(rootfs, args.get("path"))
    if err:
        return (err, None, True)
    if mode == "materialize":
        # The physical defrag, put-shaped: the resident resolves
        # the generations and writes the settled state fresh
        # (header + winning records in line order), renamed into
        # place. History is discarded; the fold ledger is
        # removed with the old bag.
        rnorm = _resolved_norm(rootfs, host)
        header, _c, errt = _call_resident(
            rootfs, "bag8", ["compact", rnorm], norm, rnorm,
            cap=64 * 1024)
        if errt:
            return errt
        info = {"path": norm, "mode": "materialize",
                "bag_size_before": int(header["bag_size_before"]),
                "bag_size": int(header["bag_size"]),
                "records_before": int(header["records_before"]),
                "records": int(header["records"]),
                "generations_removed":
                    int(header["generations_removed"]),
                "digest_settled": header["digest_settled"] == "1",
                "note": "the bag was rewritten in place by "
                        "rename; its generations are gone"}
        info.update(_resolved_note(args, rootfs, host))
        _digest_forget(rootfs, norm)
        return (json.dumps(info, indent=2), info, False)
    # The bag8 resident resolves the generations, runs the
    # settlement check and writes the fold ledger (tmp + rename)
    # inside the room; the bag itself is not modified. The gaps
    # list returns as the frame's content, comma-separated.
    rnorm = _resolved_norm(rootfs, host)
    header, content, errt = _call_resident(
        rootfs, "bag8", ["defrag", rnorm], norm, rnorm,
        cap=8 * 1024 * 1024)
    if errt:
        return errt
    gaps = [int(x) for x in
            content.decode("ascii").split(",") if x.strip()]
    info = {"path": norm, "mode": "fold",
            "fold_path": norm + ".fold.json",
            "bag_size": int(header["bag_size"]),
            "bag_sha256": header["bag_sha256"],
            "lines_present": int(header["lines_present"]),
            "gaps": gaps,
            "generations_folded": int(header["generations_folded"]),
            "digest_settled": header["digest_settled"] == "1",
            "note": "the bag itself was not modified; the folded "
                    "ledger is the defragmented entity"}
    info.update(_resolved_note(args, rootfs, host))
    return (json.dumps(info, indent=2), info, False)


def tool_rm(args):
    rootfs, err = resolve_rootfs(args)
    if err:
        return (err, None, True)
    host, norm, err = _room_target(rootfs, args.get("path"))
    if err:
        return (err, None, True)
    # The rm resident unlinks the file and its fold ledger
    # inside the room. A final-component symlink keeps the
    # current semantics (the link itself is removed; the size
    # follows the link), so it is handed over unresolved; any
    # other path is resolved first, like the other file tools.
    if os.path.islink(host):
        rpath = norm
    else:
        rpath = _resolved_norm(rootfs, host)
    header, _c, errt = _call_resident(
        rootfs, "rm", [rpath], norm, rpath, cap=64 * 1024)
    if errt:
        return errt
    info = {"path": norm,
            "removed_bytes": int(header["removed_bytes"]),
            "fold_removed": header["fold_removed"] == "1"}
    info.update(_resolved_note(args, rootfs, host))
    return (json.dumps(info, indent=2), info, False)


TOOLS = [
    {
        "name": "lwrap_build",
        "description": "Build the lwrap ELF from a pole spec with "
                       "sf_builder.py. Returns the binary size and sha256.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "spec": {"type": "string",
                         "description": "Path to the pole spec JSON "
                                        "(default: spec_lwrap.json beside "
                                        "the server)."},
                "outdir": {"type": "string",
                           "description": "Where to write lwrap_gen.c and "
                                          "lwrap (default: beside the "
                                          "server)."},
            },
        },
        "handler": tool_build,
    },
    {
        "name": "lwrap_rooms",
        "description": "List the registered room aliases (rooms.json): "
                       "the names lwrap_run and lwrap_view accept as "
                       "their 'room' argument, with the paths they "
                       "resolve to.",
        "inputSchema": {"type": "object", "properties": {}},
        "handler": tool_rooms,
    },
    {
        "name": "lwrap_run",
        "description": "Run a command inside an lwrap room "
                       "(user/mount namespaces + chroot into rootfs). "
                       "Returns stdout, stderr and the exit code. A failed "
                       "edge is reported by name (isError).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "rootfs": {"type": "string",
                           "description": "Path to the room's rootfs. "
                                          "Give either rootfs or room."},
                "room": {"type": "string",
                         "description": "Alias from the rooms registry "
                                        "(see lwrap_rooms); resolves to "
                                        "that room's rootfs."},
                "command": {"type": "array", "items": {"type": "string"},
                            "description": "Command and arguments to run "
                                           "inside the room."},
                "pid": {"type": "boolean",
                        "description": "New PID namespace (default true)."},
                "proc": {"type": "boolean",
                         "description": "Mount a fresh /proc (default "
                                        "false; some hosts refuse it)."},
                "net": {"type": "boolean",
                        "description": "Network mode. Default is the "
                                       "host network (shared "
                                       "interfaces plus host proxy "
                                       "environment carried in). "
                                       "true or \"local\" gives a new "
                                       "network namespace: only "
                                       "loopback (up), no host "
                                       "interfaces."},
                "cpus": {"type": "string",
                         "description": "Pin the command to these "
                                        "CPUs, e.g. \"0\", \"0-1\", "
                                        "\"0,2\" (sched_setaffinity)."},
                "devices": {"type": "array",
                            "items": {"type": "string"},
                            "description": "Host device nodes to "
                                           "bind into the room's "
                                           "/dev, e.g. [\"/dev/null\"] "
                                           "or a GPU set "
                                           "([\"/dev/nvidia0\", "
                                           "\"/dev/nvidiactl\", "
                                           "\"/dev/nvidia-uvm\"]). A "
                                           "device missing on the "
                                           "host is refused by name."},
                "workdir": {"type": "string",
                            "description": "Working directory inside the "
                                           "room."},
                "timeout_sec": {"type": "integer",
                                "description": "Timeout in seconds "
                                               "(default 15, max 120)."},
            },
            "required": ["command"],
        },
        "handler": tool_run,
    },
    {
        "name": "lwrap_view",
        "description": "Print a room's currently composed identity from "
                       "DIR/.lwrap.lnk (lwrap --view), without entering "
                       "the room.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "dir": {"type": "string",
                        "description": "Room directory holding .lwrap.lnk. "
                                       "Give either dir or room."},
                "room": {"type": "string",
                         "description": "Alias from the rooms registry "
                                        "(see lwrap_rooms); resolves to "
                                        "that room's dir."},
            },
        },
        "handler": tool_view,
    },
    {
        "name": "lwrap_put",
        "description": "Store a file onto a room's floor (write into "
                       "its rootfs at a room-absolute path, e.g. "
                       "/work/data.csv). Parent directories are "
                       "created. The resolved path must stay inside "
                       "the room: escapes via '..' or symlinks are "
                       "refused by name. Cap 256 KiB.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "rootfs": {"type": "string",
                           "description": "Path to the room's rootfs. "
                                          "Give either rootfs or room."},
                "room": {"type": "string",
                         "description": "Alias from the rooms registry "
                                        "(see lwrap_rooms)."},
                "path": {"type": "string",
                         "description": "Room-absolute destination, "
                                        "e.g. /work/data.csv."},
                "content": {"type": "string",
                            "description": "File content as text "
                                           "(UTF-8)."},
                "content_base64": {"type": "string",
                                   "description": "File content as "
                                                  "base64 (for binary)."},
            },
            "required": ["path"],
        },
        "handler": tool_put,
    },
    {
        "name": "lwrap_get",
        "description": "Load a file from a room's floor. Returns the "
                       "content (UTF-8 text, or base64 for binary), "
                       "its size and sha256, and a kind. Text vs "
                       "binary is judged by the zero-check mechanism: "
                       "no NUL byte means text, a NUL byte means "
                       "binary. The resolved path must stay inside "
                       "the room: a symlink pointing outside is "
                       "refused by name. Cap 256 KiB. With "
                       "digest_only, the content is not returned at "
                       "all: only the sha256, size and kind -- a "
                       "pre-check for sameness that moves no data "
                       "to the caller. The digest comes from the "
                       "room's carry ledger (/park/digests) when "
                       "the file's size and mtime still match its "
                       "birth record (digest_source 'carried', the "
                       "file is not read), and is otherwise "
                       "computed inside the room and registered "
                       "(digest_source 'computed').",
        "inputSchema": {
            "type": "object",
            "properties": {
                "rootfs": {"type": "string",
                           "description": "Path to the room's rootfs. "
                                          "Give either rootfs or room."},
                "room": {"type": "string",
                         "description": "Alias from the rooms registry "
                                        "(see lwrap_rooms)."},
                "path": {"type": "string",
                         "description": "Room-absolute path to read."},
                "digest_only": {"type": "boolean",
                                "description": "Return only the "
                                               "sha256, size and "
                                               "kind, without the "
                                               "content."},
            },
            "required": ["path"],
        },
        "handler": tool_get,
    },
    {
        "name": "lwrap_ls",
        "description": "List a directory inside a room (names, types, "
                       "sizes), without entering the room.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "rootfs": {"type": "string",
                           "description": "Path to the room's rootfs. "
                                          "Give either rootfs or room."},
                "room": {"type": "string",
                         "description": "Alias from the rooms registry "
                                        "(see lwrap_rooms)."},
                "path": {"type": "string",
                         "description": "Room-absolute directory "
                                        "(default /)."},
            },
        },
        "handler": tool_ls,
    },
    {
        "name": "lwrap_read",
        "description": "Read a line-carry file by line-number "
                       "coordinates. The file's records are "
                       "'N\\ttext' lines, each carrying its own "
                       "number, so their physical order in the file "
                       "does not matter (the bag may be shuffled). "
                       "Returns the requested range in number order, "
                       "plus a census (record count, number range, "
                       "gaps). Missing or duplicate numbers are "
                       "refused by name.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "rootfs": {"type": "string",
                           "description": "Path to the room's rootfs. "
                                          "Give either rootfs or room."},
                "room": {"type": "string",
                         "description": "Alias from the rooms registry "
                                        "(see lwrap_rooms)."},
                "path": {"type": "string",
                         "description": "Room-absolute path of the "
                                        "line-carry file."},
                "start": {"type": "integer",
                          "description": "First line number "
                                         "(default 1)."},
                "end": {"type": "integer",
                        "description": "Last line number, inclusive "
                                       "(default: the largest number)."},
            },
            "required": ["path"],
        },
        "handler": tool_read,
    },
    {
        "name": "lwrap_read8",
        "description": "Read an address space whose lines are 8 "
                       "bytes. Lines are numbered from 1 (line 1 is "
                       "the first line, as in lwrap_read); the byte "
                       "offset of line n is 8*(n-1), and line 0 is "
                       "refused by name. Range is [start, end], both "
                       "inclusive. Two forms: raw8 -- the file itself "
                       "is the lines and reading seeks arithmetically "
                       "(no scan, no index); bag8 -- a header (magic, "
                       "total length, sha256) plus records of "
                       "[tag 8B][data 8B] whose physical order is "
                       "free; a complete bag is digest-verified on "
                       "every read when settled (clean bag: header; "
                       "fragmented bag: its defrag fold). Records "
                       "are generations -- a later record wins, a "
                       "tombstone deletes. With max_records, the "
                       "resolution considers only the first N "
                       "records: a rewind read of the bag as it "
                       "stood after its Nth appended record "
                       "(non-destructive, never digest-verified; "
                       "raw8 refuses it by name). Returns base64 content "
                       "plus a kind judged by the zero-check (no "
                       "NUL byte = text). Missing and out-of-range "
                       "lines are refused by name.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "rootfs": {"type": "string",
                           "description": "Path to the room's rootfs. "
                                          "Give either rootfs or room."},
                "room": {"type": "string",
                         "description": "Alias from the rooms registry "
                                        "(see lwrap_rooms)."},
                "path": {"type": "string",
                         "description": "Room-absolute path of the "
                                        "raw8 or bag8 file."},
                "start": {"type": "integer",
                          "description": "First line number, from 1 "
                                         "(default 1)."},
                "end": {"type": "integer",
                        "description": "Last line number, inclusive "
                                       "(default: the last line)."},
                "max_records": {"type": "integer",
                                "description": "bag8 only: resolve "
                                               "generations over the "
                                               "first N records only "
                                               "(rewind read)."},
            },
            "required": ["path"],
        },
        "handler": tool_read8,
    },
    {
        "name": "lwrap_store8",
        "description": "Write one 8-byte line into a bag8 file by "
                       "appending a new record (a new generation). "
                       "Existing records never move, so writes "
                       "deliberately fragment the bag; a later "
                       "record for the same line wins. Creates the "
                       "bag (header included) if absent. Fold the "
                       "bag with lwrap_defrag to settle its digest.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "rootfs": {"type": "string",
                           "description": "Path to the room's rootfs. "
                                          "Give either rootfs or room."},
                "room": {"type": "string",
                         "description": "Alias from the rooms registry "
                                        "(see lwrap_rooms)."},
                "path": {"type": "string",
                         "description": "Room-absolute path of the "
                                        "bag8 file."},
                "line": {"type": "integer",
                         "description": "Line number, from 1."},
                "data_base64": {"type": "string",
                                "description": "The line's bytes "
                                               "(1..8), base64."},
            },
            "required": ["path", "line", "data_base64"],
        },
        "handler": tool_store8,
    },
    {
        "name": "lwrap_drop8",
        "description": "Delete one line from a bag8 file by "
                       "appending a tombstone record. No record "
                       "moves; the line reads as missing afterwards. "
                       "Refuses by name if the line is not present.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "rootfs": {"type": "string",
                           "description": "Path to the room's rootfs. "
                                          "Give either rootfs or room."},
                "room": {"type": "string",
                         "description": "Alias from the rooms registry "
                                        "(see lwrap_rooms)."},
                "path": {"type": "string",
                         "description": "Room-absolute path of the "
                                        "bag8 file."},
                "line": {"type": "integer",
                         "description": "Line number, from 1."},
            },
            "required": ["path", "line"],
        },
        "handler": tool_drop8,
    },
    {
        "name": "lwrap_write8",
        "description": "The write function of the fragmented "
                       "bag8 format: update by fragmentation. "
                       "Appends one record (a new generation) for "
                       "one 8-byte line; existing records never "
                       "move, a later record wins. Identical "
                       "semantics to lwrap_store8, under the "
                       "trio's name (write / rollback / defrag). "
                       "Creates the bag if absent.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "rootfs": {"type": "string",
                           "description": "Path to the room's rootfs. "
                                          "Give either rootfs or room."},
                "room": {"type": "string",
                         "description": "Alias from the rooms registry "
                                        "(see lwrap_rooms)."},
                "path": {"type": "string",
                         "description": "Room-absolute path of the "
                                        "bag8 file."},
                "line": {"type": "integer",
                         "description": "Line number, from 1."},
                "data_base64": {"type": "string",
                                "description": "The line's bytes "
                                               "(1..8), base64."},
            },
            "required": ["path", "line", "data_base64"],
        },
        "handler": tool_store8,
    },
    {
        "name": "lwrap_rollback8",
        "description": "Roll a bag8 file back to its state after "
                       "its first max_records records, in the "
                       "append-generation form: compensating "
                       "generations are appended (restoring "
                       "records for changed or dropped lines, "
                       "tombstones for lines born after the era), "
                       "so no record moves and the rollback itself "
                       "becomes history. A repeat rollback to the "
                       "same point appends nothing. The header's "
                       "total_len is not rewound; lines born after "
                       "the era read as missing.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "rootfs": {"type": "string",
                           "description": "Path to the room's rootfs. "
                                          "Give either rootfs or room."},
                "room": {"type": "string",
                         "description": "Alias from the rooms registry "
                                        "(see lwrap_rooms)."},
                "path": {"type": "string",
                         "description": "Room-absolute path of the "
                                        "bag8 file."},
                "max_records": {"type": "integer",
                                "description": "Resolve the era over "
                                               "the first N records."},
            },
            "required": ["path", "max_records"],
        },
        "handler": tool_rollback8,
    },
    {
        "name": "lwrap_defrag",
        "description": "Defragment a bag8 file. mode \"fold\" "
                       "(the default) is the Link way: fold its "
                       "record chain once into a ledger (a "
                       ".fold.json beside the bag: line -> winning "
                       "record offset, logical digest, gaps); the "
                       "bag's bytes are not modified at all -- the "
                       "folded ledger is the defragmented entity, "
                       "and lwrap_read8 verifies against it until "
                       "the bag grows again. mode \"materialize\" "
                       "is the physical, put-shaped defrag: the "
                       "resolved state is written fresh and "
                       "renamed into place, and the bag's "
                       "generations are discarded.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "rootfs": {"type": "string",
                           "description": "Path to the room's rootfs. "
                                          "Give either rootfs or room."},
                "room": {"type": "string",
                         "description": "Alias from the rooms registry "
                                        "(see lwrap_rooms)."},
                "path": {"type": "string",
                         "description": "Room-absolute path of the "
                                        "bag8 file."},
                "mode": {"type": "string",
                         "description": "\"fold\" (default) or "
                                        "\"materialize\"."},
            },
            "required": ["path"],
        },
        "handler": tool_defrag,
    },
    {
        "name": "lwrap_rm",
        "description": "Remove a file from a room's floor, together "
                       "with its .fold.json ledger if one exists. "
                       "Files only; directories are refused by name.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "rootfs": {"type": "string",
                           "description": "Path to the room's rootfs. "
                                          "Give either rootfs or room."},
                "room": {"type": "string",
                         "description": "Alias from the rooms registry "
                                        "(see lwrap_rooms)."},
                "path": {"type": "string",
                         "description": "Room-absolute path of the "
                                        "file to remove."},
            },
            "required": ["path"],
        },
        "handler": tool_rm,
    },
    {
        "name": "lwrap_query",
        "description": "Ask a room about itself with a small "
                       "read-only query language. An empty query "
                       "returns the help (the verbs and the room's "
                       "log). Verbs: 'log', 'log stdout', "
                       "'log stderr', 'log warn', 'ls [path]', "
                       "'get <path>', 'view', 'rooms', 'help'. "
                       "The room's log lives inside the room under "
                       "/log: every lwrap_run appends its full "
                       "stdout and stderr there under a shared "
                       "sequence number, plus the house's warnings "
                       "(timed out / cancelled / truncated / "
                       "nonzero exit) in warn.log.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "rootfs": {"type": "string",
                           "description": "Path to the room's rootfs. "
                                          "Give either rootfs or room."},
                "room": {"type": "string",
                         "description": "Alias from the rooms registry "
                                        "(see lwrap_rooms)."},
                "query": {"type": "string",
                          "description": "The query text. Empty "
                                         "returns the help."},
            },
        },
        "handler": tool_query,
    },
    {
        "name": "lwrap_regex",
        "description": "Search a file on a room's floor with the "
                       "library's Perl-flavored regular expression "
                       "engine, compiled to a DFA (no backtracking "
                       "at run time). Supported syntax is the "
                       "regular-language subset: literals, '.', "
                       "classes (POSIX [:alpha:] included), "
                       "\\d \\w \\s, quantifiers, alternation, "
                       "groups, (?i)/(?s), ^ $ \\A \\z. "
                       "Backreferences, lookahead/lookbehind, "
                       "\\b, possessive quantifiers and named "
                       "groups are refused by name at compile "
                       "time, never silently mismatched. Modes: "
                       "lines (matching lines, the default), "
                       "spans (byte offsets, "
                       "leftmost-longest), count (matching lines "
                       "only, no payload). Spans basis: base=line "
                       "(the default) reports offsets within the "
                       "line; base=file shifts each span by its "
                       "line's head byte offset into file-wide "
                       "coordinates and reports the applied shift "
                       "as line_head_offset; base=file outside "
                       "spans mode is refused by name. Edit-shift "
                       "(spans only): edit_at and edit_len, given "
                       "together, state one hypothetical edit in "
                       "file coordinates -- insertion of edit_len "
                       "bytes at edit_at (edit_len > 0) or deletion "
                       "of -edit_len bytes starting at edit_at "
                       "(edit_len < 0) -- and the spans are "
                       "transformed into the edited file's "
                       "coordinates (the basis is file whenever an "
                       "edit is given): spans after the edit point "
                       "shift, a span straddling an insertion "
                       "splits, a span overlapping a deletion is "
                       "clipped. What the edit covered does not "
                       "vanish silently: the result's ledger lists "
                       "amplitude-0 records (kind inserted, "
                       "deleted or clipped, with the original "
                       "coordinates), and edit-mode spans carry "
                       "amplitude and unitary fields (both 1 for "
                       "regex matches). Edit arguments of the "
                       "wrong shape, and edits reaching outside "
                       "the file, are refused by name. The file is loaded "
                       "inside the room like lwrap_get; cap "
                       "256 KiB. Patterns needing more than "
                       "1024 DFA states are refused by name.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "rootfs": {"type": "string",
                           "description": "Path to the room's rootfs. "
                                          "Give either rootfs or room."},
                "room": {"type": "string",
                         "description": "Alias from the rooms registry "
                                        "(see lwrap_rooms)."},
                "path": {"type": "string",
                         "description": "Room-absolute path of the "
                                        "file to search."},
                "pattern": {"type": "string",
                            "description": "The regular expression "
                                           "(Perl-flavored subset)."},
                "mode": {"type": "string",
                         "description": "lines (default), spans "
                                        "or count."},
                "base": {"type": "string",
                         "description": "Coordinate basis for "
                                        "spans: line (default) "
                                        "for offsets within the "
                                        "line, file for file-wide "
                                        "offsets (each span "
                                        "shifted by its line's "
                                        "head byte offset). Only "
                                        "applies to spans mode."},
                "max_matches": {"type": "integer",
                                "description": "Cap on the matches "
                                               "returned (default "
                                               "100). total_matches "
                                               "always counts all."},
                "edit_at": {"type": "integer",
                            "description": "Byte offset, in file "
                                           "coordinates, of a "
                                           "hypothetical edit. "
                                           "Give together with "
                                           "edit_len; spans mode "
                                           "only."},
                "edit_len": {"type": "integer",
                             "description": "Signed byte length "
                                            "of the edit: positive "
                                            "inserts that many "
                                            "bytes at edit_at, "
                                            "negative deletes "
                                            "-edit_len bytes "
                                            "starting at edit_at. "
                                            "Must not be 0."},
            },
            "required": ["path", "pattern"],
        },
        "handler": tool_regex,
    },
    {
        "name": "lwrap_mecab",
        "description": "Decompose text with MeCab (ipadic) into "
                       "morphemes or keywords. Mode tokens returns "
                       "every morpheme with surface, part of speech, "
                       "sub-class, base form and its byte span "
                       "(byte_begin / byte_end in the UTF-8 byte "
                       "string -- the decomposition is byte-unit, "
                       "as in the 2026-11-13 stream-parser era). "
                       "Mode keywords "
                       "(the default) returns the keyword list: "
                       "MeCab nouns (general, proper, verbal-noun) "
                       "counted by base form, plus latin runs, with "
                       "counts, under the house stop lists of the "
                       "2026-11-13 content index. The text is given "
                       "directly (cap 256 KiB); no room is entered "
                       "and nothing is written. The engine is "
                       "mecab_engine.py beside the server, run by "
                       "the mecab venv's python; if it is missing "
                       "the call is refused as "
                       "mecab_engine_unavailable.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string",
                         "description": "The text to decompose."},
                "mode": {"type": "string",
                         "description": "tokens or keywords "
                                        "(default)."},
            },
            "required": ["text"],
        },
        "handler": tool_mecab,
    },
    {
        "name": "lwrap_replay",
        "description": "Run parallel replay instances inside a room: "
                       "the house (input ledger + classifier) sits on "
                       "the room floor, N instances shard the inputs "
                       "and each input is judged with its input-moment "
                       "environment restored (previous inputs in the "
                       "same chat, timestamp, attachment channel). "
                       "A shard dying with roomscope timer_lost "
                       "(exit 125) is retried once. Default script "
                       "/work/replay-house/replay_instance.py, "
                       "default 4 shards (1..8).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "room": {"type": "string",
                         "description": "Room alias."},
                "script": {"type": "string",
                           "description": "Replay instance script "
                                          "inside the room."},
                "input": {"type": "string",
                          "description": "Input ledger path inside "
                                         "the room."},
                "shards": {"type": "integer",
                           "description": "Parallel instances "
                                          "(default 4, 1..8)."},
                "python": {"type": "string",
                           "description": "Python inside the room."},
                "timeout_sec": {"type": "integer",
                                "description": "Per-shard timeout."},
            },
            "required": ["room"],
        },
        "handler": tool_replay,
    },

    {
        "name": "browser_open",
        "description": "Open an allow-listed HTTPS web chat in a persistent Chromium session. Login is performed by the user in the browser session; profile data remains on the lwrap host.",
        "inputSchema": {"type": "object", "properties": {
            "session": {"type": "string"}, "url": {"type": "string"}
        }, "required": ["session", "url"]},
        "handler": tool_browser_open,
    },
    {
        "name": "browser_navigate",
        "description": "Navigate an existing browser session to an allow-listed HTTPS URL.",
        "inputSchema": {"type": "object", "properties": {
            "session": {"type": "string"}, "url": {"type": "string"}
        }, "required": ["session", "url"]},
        "handler": tool_browser_navigate,
    },
    {
        "name": "browser_inspect",
        "description": "Inspect the current page title, URL, visible text, buttons and input fields.",
        "inputSchema": {"type": "object", "properties": {
            "session": {"type": "string"}, "max_text": {"type": "integer"}
        }, "required": ["session"]},
        "handler": tool_browser_inspect,
    },
    {
        "name": "browser_click",
        "description": "Click an exact accessible button or link name in a browser session.",
        "inputSchema": {"type": "object", "properties": {
            "session": {"type": "string"}, "role": {"type": "string"},
            "label": {"type": "string"}
        }, "required": ["session", "label"]},
        "handler": tool_browser_click,
    },
    {
        "name": "browser_type",
        "description": "Fill a page field selected by CSS selector. Optionally press Enter after filling.",
        "inputSchema": {"type": "object", "properties": {
            "session": {"type": "string"}, "selector": {"type": "string"},
            "text": {"type": "string"}, "submit": {"type": "boolean"}
        }, "required": ["session", "selector", "text"]},
        "handler": tool_browser_type,
    },
    {
        "name": "browser_screenshot",
        "description": "Capture the current browser viewport as PNG base64.",
        "inputSchema": {"type": "object", "properties": {
            "session": {"type": "string"}
        }, "required": ["session"]},
        "handler": tool_browser_screenshot,
    },
    {
        "name": "browser_close",
        "description": "Close a browser session. Its persistent profile remains on disk for the next open.",
        "inputSchema": {"type": "object", "properties": {
            "session": {"type": "string"}
        }, "required": ["session"]},
        "handler": tool_browser_close,
    },
    {
        "name": "browser_sessions",
        "description": "List browser sessions currently active in this lwrap MCP process.",
        "inputSchema": {"type": "object", "properties": {}},
        "handler": tool_browser_sessions,
    },
]

TOOL_BY_NAME = {t["name"]: t for t in TOOLS}


# ------------------------------------------------------------------
# Tool annotations and output schemas. The annotations say, in the
# protocol's own vocabulary, what a call can do before it is made
# (read-only? destructive? idempotent? does it reach outside this
# machine -- never, for lwrap). The outputSchema describes each
# tool's structuredContent on success, including the resolved-path
# audit copy the file tools now carry.
# ------------------------------------------------------------------

def _ann(title, read_only, destructive, idempotent):
    return {"title": title, "readOnlyHint": read_only,
            "destructiveHint": destructive,
            "idempotentHint": idempotent, "openWorldHint": False}


def _schema(properties, required):
    props = {}
    for name, kind in properties.items():
        if kind == "int-or-null":
            props[name] = {"type": ["integer", "null"]}
        else:
            props[name] = {"type": kind}
    return {"type": "object", "properties": props,
            "required": required}


_RESOLVED = {"resolved_rootfs": "string", "resolved_path": "string"}

_TOOL_META = {
    "lwrap_build": (
        _ann("Build lwrap", False, False, True),
        _schema({"path": "string", "size_bytes": "integer",
                 "sha256": "string", "resolved_spec": "string",
                 "resolved_outdir": "string"},
                ["path", "size_bytes", "sha256", "resolved_spec",
                 "resolved_outdir"])),
    "lwrap_rooms": (
        _ann("List room aliases", True, False, True),
        _schema({"registry": "string", "rooms": "array"},
                ["registry", "rooms"])),
    "lwrap_run": (
        _ann("Run in a room", False, True, False),
        _schema({"stdout": "string", "stderr": "string",
                 "exit_code": "int-or-null", "timed_out": "boolean",
                 "cancelled": "boolean",
                 "resolved_rootfs": "string",
                 "cancel_edge": "object",
                 "log_seq": "integer", "warnings": "array"},
                ["stdout", "stderr", "exit_code", "timed_out",
                 "cancelled", "resolved_rootfs"])),
    "lwrap_view": (
        _ann("View a room's identity", True, False, True),
        _schema({"view": "string", "resolved_dir": "string"},
                ["view", "resolved_dir"])),
    "lwrap_put": (
        _ann("Store a file in a room", False, False, True),
        _schema(dict({"path": "string", "size_bytes": "integer",
                      "sha256": "string"}, **_RESOLVED),
                ["path", "size_bytes", "sha256", "resolved_rootfs",
                 "resolved_path"])),
    "lwrap_get": (
        _ann("Load a file from a room", True, False, True),
        _schema(dict({"path": "string", "size_bytes": "integer",
                      "sha256": "string", "kind": "string",
                      "encoding": "string", "content": "string",
                      "digest_only": "boolean",
                      "digest_source": "string"},
                     **_RESOLVED),
                ["path", "size_bytes", "sha256", "kind",
                 "resolved_rootfs", "resolved_path"])),
    "lwrap_ls": (
        _ann("List a room directory", True, False, True),
        _schema(dict({"path": "string", "entries": "array"},
                     **_RESOLVED),
                ["path", "entries", "resolved_rootfs",
                 "resolved_path"])),
    "lwrap_read": (
        _ann("Read a line-carry file", True, False, True),
        _schema(dict({"path": "string", "start": "integer",
                      "end": "integer", "lines": "array",
                      "text": "string", "records": "integer",
                      "number_min": "integer",
                      "number_max": "integer",
                      "gap_count": "integer", "gaps": "array"},
                     **_RESOLVED),
                ["path", "start", "end", "text", "resolved_rootfs",
                 "resolved_path"])),
    "lwrap_read8": (
        _ann("Read an 8-byte-line file", True, False, True),
        _schema(dict({"path": "string", "format": "string",
                      "start": "integer", "end": "integer",
                      "lines_total": "integer", "kind": "string",
                      "byte_length": "integer",
                      "max_records": "integer",
                      "records_total": "integer",
                      "content_base64": "string"}, **_RESOLVED),
                ["path", "format", "start", "end", "content_base64",
                 "resolved_rootfs", "resolved_path"])),
    "lwrap_store8": (
        _ann("Append an 8-byte line", False, False, False),
        _schema(dict({"path": "string", "line": "integer",
                      "total_len": "integer", "records": "integer",
                      "bag_size": "integer", "note": "string"},
                     **_RESOLVED),
                ["path", "line", "records", "resolved_rootfs",
                 "resolved_path"])),
    "lwrap_drop8": (
        _ann("Drop an 8-byte line", False, True, False),
        _schema(dict({"path": "string", "line": "integer",
                      "records": "integer", "note": "string"},
                     **_RESOLVED),
                ["path", "line", "records", "resolved_rootfs",
                 "resolved_path"])),
    "lwrap_write8": (
        _ann("Write an 8-byte line (append a generation)",
             False, False, False),
        _schema(dict({"path": "string", "line": "integer",
                      "total_len": "integer", "records": "integer",
                      "bag_size": "integer", "note": "string"},
                     **_RESOLVED),
                ["path", "line", "records", "resolved_rootfs",
                 "resolved_path"])),
    "lwrap_rollback8": (
        _ann("Roll a bag8 back by appended generations",
             False, False, False),
        _schema(dict({"path": "string", "max_records": "integer",
                      "records_before": "integer",
                      "records": "integer", "restored": "integer",
                      "dropped": "integer", "note": "string"},
                     **_RESOLVED),
                ["path", "max_records", "records",
                 "resolved_rootfs", "resolved_path"])),
    "lwrap_defrag": (
        _ann("Defragment a bag8 (fold or materialize)",
             False, False, True),
        _schema(dict({"path": "string", "mode": "string",
                      "fold_path": "string",
                      "bag_size": "integer", "bag_sha256": "string",
                      "lines_present": "integer", "gaps": "array",
                      "generations_folded": "integer",
                      "bag_size_before": "integer",
                      "records_before": "integer",
                      "records": "integer",
                      "generations_removed": "integer",
                      "digest_settled": "boolean", "note": "string"},
                     **_RESOLVED),
                ["path", "bag_size", "resolved_rootfs",
                 "resolved_path"])),
    "lwrap_regex": (
        _ann("Search a room file with a regexp", True, False, True),
        _schema(dict({"path": "string", "pattern": "string",
                      "mode": "string", "basis": "string",
                      "states": "integer",
                      "size_bytes": "integer",
                      "total_matches": "integer",
                      "truncated": "boolean",
                      "max_matches": "integer", "matches": "array",
                      "ledger": "array"},
                     **_RESOLVED),
                ["path", "pattern", "mode", "basis", "states",
                 "total_matches", "truncated",
                 "resolved_rootfs", "resolved_path"])),
    "lwrap_mecab": (
        _ann("Decompose text with MeCab", True, False, True),
        _schema({"mode": "string", "engine": "string",
                 "tokens": "array", "token_count": "integer",
                 "keywords": "array", "keyword_count": "integer",
                 "distinct": "integer"},
                ["mode", "engine", "tokens", "token_count",
                 "keywords", "keyword_count", "distinct"])),
    "lwrap_replay": (
        _ann("Parallel replay instances in a room", False, False, False),
        _schema({"room": "string", "script": "string",
                 "shards": "integer", "wall_sec": "number",
                 "failed_shards": "array", "results": "array"},
                ["room", "script", "shards", "wall_sec",
                 "failed_shards", "results"])),
    "lwrap_query": (
        _ann("Ask a room (read-only queries)", True, False, True),
        _schema({}, [])),
    "lwrap_rm": (
        _ann("Remove a file from a room", False, True, False),
        _schema(dict({"path": "string",
                      "removed_bytes": "integer",
                      "fold_removed": "boolean"}, **_RESOLVED),
                ["path", "removed_bytes", "fold_removed",
                 "resolved_rootfs", "resolved_path"])),

    "browser_open": (
        _ann("Open browser session", False, False, False),
        _schema({"session": "string", "url": "string", "title": "string",
                 "text": "string", "buttons": "array", "fields": "array"},
                ["session", "url", "title", "text", "buttons", "fields"])),
    "browser_navigate": (
        _ann("Navigate browser session", False, False, False),
        _schema({"session": "string", "url": "string", "title": "string",
                 "text": "string", "buttons": "array", "fields": "array"},
                ["session", "url", "title", "text", "buttons", "fields"])),
    "browser_inspect": (
        _ann("Inspect browser page", True, False, True),
        _schema({"session": "string", "url": "string", "title": "string",
                 "text": "string", "buttons": "array", "fields": "array"},
                ["session", "url", "title", "text", "buttons", "fields"])),
    "browser_click": (
        _ann("Click browser control", False, True, False),
        _schema({"session": "string", "url": "string", "title": "string",
                 "text": "string", "buttons": "array", "fields": "array"},
                ["session", "url", "title", "text", "buttons", "fields"])),
    "browser_type": (
        _ann("Fill browser field", False, True, False),
        _schema({"session": "string", "url": "string", "submitted": "boolean"},
                ["session", "url", "submitted"])),
    "browser_screenshot": (
        _ann("Capture browser viewport", True, False, True),
        _schema({"session": "string", "url": "string", "image_base64": "string"},
                ["session", "url", "image_base64"])),
    "browser_close": (
        _ann("Close browser session", False, False, True),
        _schema({"session": "string", "closed": "boolean"},
                ["session", "closed"])),
    "browser_sessions": (
        _ann("List browser sessions", True, False, True),
        _schema({"sessions": "array"}, ["sessions"])),

}

for _tool in TOOLS:
    _tool["annotations"], _tool["outputSchema"] = \
        _TOOL_META[_tool["name"]]
del _tool

_TOOL_LOCK = threading.Lock()


# ------------------------------------------------------------------
# Prompts. Three canned working patterns for lwrap, served for
# real: prompts/list names them and prompts/get renders one with
# its arguments substituted. A prompt here is a recipe that drives
# the tools above -- it does no work itself and enters no room.
# ------------------------------------------------------------------

def _prompt_enter_room(a):
    text = (
        "Work with the lwrap room named \"%s\".\n"
        "1. Call lwrap_rooms first and confirm that \"%s\" is a "
        "registered alias; note the rootfs/dir it resolves to.\n"
        "2. Call lwrap_view for \"%s\" to read the room's composed "
        "identity from its .lwrap.lnk, without entering it.\n"
        "3. Only then run work inside the room with lwrap_run "
        "(room=\"%s\"). Treat every result's resolved_rootfs as "
        "the audit copy of where the call actually landed.\n"
        "4. A refusal is named (for example unknown_room_alias or "
        "room_has_no_rootfs): report the name as it stands instead "
        "of retrying the same call unchanged."
        % (a["room"], a["room"], a["room"], a["room"]))
    if a.get("task"):
        text += "\nThe task inside the room: %s" % a["task"]
    return text


def _prompt_inspect_file(a):
    return (
        "Inspect the file \"%s\" in the lwrap room \"%s\" without "
        "modifying anything.\n"
        "1. Call lwrap_ls on the file's parent directory to see "
        "its type and size as the room sees them.\n"
        "2. Load it with lwrap_get. Judge its kind by the "
        "zero-check the tool reports: no NUL byte means text, a "
        "NUL byte means binary -- UTF-8 decodability is not the "
        "test. If it is a line-carry file (records of the form "
        "N<TAB>text), use lwrap_read with line numbers instead; "
        "if it is an 8-byte-line file (raw8 or bag8), use "
        "lwrap_read8, where line n sits at byte offset 8*(n-1) "
        "and lines are numbered from 1.\n"
        "3. Report the sha256 and the resolved_path from the "
        "result as the audit copy, and name any refusal exactly "
        "as returned (for example path_escapes_room)."
        % (a["path"], a["room"]))


def _prompt_store_and_verify(a):
    text = (
        "Store a file at \"%s\" in the lwrap room \"%s\", then "
        "prove the store landed.\n"
        "1. Call lwrap_put with the room and path (content as "
        "text, or content_base64 for binary; the cap is 256 KiB). "
        "Escapes via '..' or symlinks are refused by name as "
        "path_escapes_room or path_is_symlink.\n"
        "2. Call lwrap_get on the same path and compare: the "
        "sha256 of the loaded bytes must equal the sha256 that "
        "lwrap_put returned, and the size must match.\n"
        "3. Report the resolved_rootfs and resolved_path from "
        "the results -- the copy of where the name resolved -- "
        "together with the digest comparison."
        % (a["path"], a["room"]))
    if a.get("content"):
        text += "\nContent to store:\n%s" % a["content"]
    return text


PROMPTS = [
    {"name": "enter_room",
     "description": "Enter an lwrap room by alias the audited "
                    "way: confirm the alias, view the room's "
                    "identity without entering, then run inside.",
     "arguments": [
         {"name": "room", "description": "Room alias from the "
          "registry (see lwrap_rooms).", "required": True},
         {"name": "task", "description": "What to do inside the "
          "room, in words.", "required": False}],
     "render": _prompt_enter_room},
    {"name": "inspect_room_file",
     "description": "Read a file inside a room without changing "
                    "it, choosing get / read / read8 by the "
                    "file's form and reporting the audit copy.",
     "arguments": [
         {"name": "room", "description": "Room alias from the "
          "registry (see lwrap_rooms).", "required": True},
         {"name": "path", "description": "Room-absolute path of "
          "the file, for example /work/data.csv.",
          "required": True}],
     "render": _prompt_inspect_file},
    {"name": "store_and_verify",
     "description": "Store a file into a room and verify the "
                    "store by loading it back and matching the "
                    "sha256 the store returned.",
     "arguments": [
         {"name": "room", "description": "Room alias from the "
          "registry (see lwrap_rooms).", "required": True},
         {"name": "path", "description": "Room-absolute "
          "destination path.", "required": True},
         {"name": "content", "description": "The file content "
          "as text (omit it to be asked at run time).",
          "required": False}],
     "render": _prompt_store_and_verify},
]

PROMPT_BY_NAME = {p["name"]: p for p in PROMPTS}


# ------------------------------------------------------------------
# JSON-RPC / MCP plumbing
# ------------------------------------------------------------------

def make_result(req_id, result):
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def make_error(req_id, code, message):
    return {"jsonrpc": "2.0", "id": req_id,
            "error": {"code": code, "message": message}}


def handle(request, emit=None):
    """Return a response dict, or None for notifications.

    emit, when given (serve() passes its locked writer), is the
    channel for notifications/progress during a tools/call: the
    call's _meta.progressToken plus this emit form the progress
    context a handler reports through (see _report_progress)."""
    if not isinstance(request, dict):
        return make_error(None, -32600, "invalid_request: not an object")
    req_id = request.get("id")
    method = request.get("method")
    params = request.get("params") or {}
    is_notification = "id" not in request

    if method == "initialize":
        client_version = params.get("protocolVersion")
        version = (client_version if client_version in SUPPORTED_VERSIONS
                   else PROTOCOL_VERSION)
        return make_result(req_id, {
            "protocolVersion": version,
            "capabilities": {"tools": {}, "prompts": {}},
            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
        })
    if method == "notifications/cancelled":
        # Set the running request's cancel Event; unknown or
        # finished ids are a silent no-op by design.
        _request_cancel(params.get("requestId"))
        return None
    if is_notification:
        # notifications/initialized and friends: accept silently.
        return None
    if method == "ping":
        return make_result(req_id, {})
    if method == "tools/list":
        listing = [{k: t[k] for k in ("name", "description",
                                      "inputSchema", "annotations",
                                      "outputSchema")}
                   for t in TOOLS]
        return make_result(req_id, {"tools": listing})
    if method == "tools/call":
        name = params.get("name")
        tool = TOOL_BY_NAME.get(name)
        if tool is None:
            return make_result(req_id, {
                "content": [{"type": "text",
                             "text": "unknown_tool: %s" % name}],
                "isError": True})
        _register_cancel(req_id)
        meta = params.get("_meta") or {}
        _set_progress_context(meta.get("progressToken"), emit)
        try:
            with _TOOL_LOCK:
                text, structured, is_error = tool["handler"](
                    params.get("arguments") or {})
        except Exception as e:  # a tool bug must not kill the server
            text, structured, is_error = (
                "tool_exception: %s: %s" % (type(e).__name__, e), None, True)
        finally:
            _clear_progress_context()
            _unregister_cancel(req_id)
        result = {"content": [{"type": "text", "text": text}],
                  "isError": is_error}
        if structured is not None:
            result["structuredContent"] = structured
        return make_result(req_id, result)
    if method == "resources/list":
        return make_result(req_id, {"resources": []})
    if method == "prompts/list":
        listing = [{k: p[k] for k in ("name", "description",
                                      "arguments")}
                   for p in PROMPTS]
        return make_result(req_id, {"prompts": listing})
    if method == "prompts/get":
        name = params.get("name")
        prompt = PROMPT_BY_NAME.get(name)
        if prompt is None:
            return make_error(req_id, -32602,
                              "unknown_prompt: %s" % name)
        pargs = params.get("arguments") or {}
        for spec in prompt["arguments"]:
            if spec["required"] and not pargs.get(spec["name"]):
                return make_error(
                    req_id, -32602,
                    "missing_prompt_argument: %s" % spec["name"])
        text = prompt["render"](pargs)
        return make_result(req_id, {
            "description": prompt["description"],
            "messages": [{"role": "user",
                          "content": {"type": "text", "text": text}}]})
    return make_error(req_id, -32601, "method_not_found: %s" % method)


def serve(instream, outstream):
    write_lock = threading.Lock()
    workers = []

    def emit(response):
        if response is not None:
            with write_lock:
                outstream.write(json.dumps(response) + "\n")
                outstream.flush()

    def dispatch(request):
        try:
            emit(handle(request, emit=emit))
        except Exception as e:  # a worker must not kill the server
            log("dispatch_failed: %s: %s" % (type(e).__name__, e))

    for line in instream:
        line = line.strip()
        if not line:
            continue
        try:
            payload = json.loads(line)
        except ValueError:
            emit(make_error(None, -32700, "parse_error"))
            continue
        if isinstance(payload, list):  # batch: answer each, skip notifications
            responses = [r for r in (handle(item) for item in payload)
                         if r is not None]
            if responses:
                with write_lock:
                    outstream.write(json.dumps(responses) + "\n")
                    outstream.flush()
            continue
        if isinstance(payload, dict) and "id" not in payload:
            # Notifications (including notifications/cancelled)
            # are handled on the read loop itself, immediately,
            # so a cancel lands while its request is still running
            # on a worker thread.
            dispatch(payload)
            continue
        worker = threading.Thread(target=dispatch, args=(payload,),
                                  daemon=True)
        workers.append(worker)
        worker.start()
    for worker in workers:
        worker.join()


def main():
    log("serving on stdio (dir=%s)" % HERE)
    try:
        serve(sys.stdin, sys.stdout)
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
