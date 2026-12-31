#!/usr/bin/env python3
# test_mcp.py -- smoke test for mcp_server.py (stdlib only).
#
# Spawns the server on stdio and checks: handshake, tools/list,
# a build, a named refusal for a missing rootfs, and server survival.
# If LWRAP_TEST_ROOTFS points at a rootfs with /bin/sh, it also runs
# `id` inside the room and checks for uid=0.
#
#   python3 test_mcp.py
#   LWRAP_TEST_ROOTFS=/path/to/rootfs python3 test_mcp.py
import json
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
_id = [0]
failures = []

# A throwaway alias registry, so the alias tests do not depend on a
# local rooms.json: "demo" resolves to paths that do not exist, which
# is enough to prove resolution happened (the refusal names the edge).
# "scratch" is a real empty directory used as a room floor for the
# file-tool tests.
import tempfile
_scratch = tempfile.mkdtemp(prefix="lwrap-scratch-")
_reg = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
json.dump({"rooms": {"demo": {"rootfs": "/nonexistent-rootfs",
                              "dir": "/nonexistent-room",
                              "description": "demo alias"},
                     "scratch": {"rootfs": _scratch,
                                 "description": "scratch floor"}}}, _reg)
_reg.close()
os.environ["LWRAP_ROOMS_JSON"] = _reg.name


_skip_prefixes = []


def check(name, ok, detail=""):
    if (not ok and "alive" not in name
            and any(name.startswith(p) for p in _skip_prefixes)):
        print("SKIP %s (optional engine unavailable)" % name)
        return
    print("%s %s %s" % ("PASS" if ok else "FAIL", name, detail))
    if not ok:
        failures.append(name)


server = subprocess.Popen([sys.executable, os.path.join(HERE, "mcp_server.py"),
                           "--legacy"],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          text=True)


def request(method, params=None):
    _id[0] += 1
    server.stdin.write(json.dumps(
        {"jsonrpc": "2.0", "id": _id[0], "method": method,
         "params": params or {}}) + "\n")
    server.stdin.flush()
    return json.loads(server.stdout.readline())


def call(name, arguments):
    return request("tools/call",
                   {"name": name, "arguments": arguments}).get("result") or {}


# Optional engines: probe once; absent engines skip their checks
# (the server refuses by name and stays alive, which is checked).
_r = call("lwrap_regex", {"room": "scratch", "path": "/nope.txt",
                          "pattern": "x", "mode": "count"})
if "regex_engine_unavailable" in json.dumps(_r):
    _skip_prefixes += ["regex", "progress"]
_r = call("lwrap_mecab", {"text": "蔵書"})
if _r.get("isError"):
    _skip_prefixes += ["mecab"]


init = request("initialize", {"protocolVersion": "2024-11-05",
                              "capabilities": {},
                              "clientInfo": {"name": "test_mcp",
                                             "version": "0"}})
res = init.get("result") or {}
check("handshake", res.get("serverInfo", {}).get("name") == "lwrap",
      json.dumps(res.get("serverInfo")))
check("capabilities", set((res.get("capabilities") or {}).keys())
      == {"tools", "prompts"}, json.dumps(res.get("capabilities")))

# Dual-era with --legacy: a client naming a past protocol version
# is answered in that version's behaviour (the version is echoed,
# because it is actually being spoken).
init2 = request("initialize", {"protocolVersion": "2025-06-18",
                               "capabilities": {},
                               "clientInfo": {"name": "test_mcp",
                                              "version": "0"}})
check("legacy version answered as itself",
      (init2.get("result") or {}).get("protocolVersion")
      == "2025-06-18",
      json.dumps((init2.get("result") or {}).get("protocolVersion")))
server.stdin.write(json.dumps(
    {"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
server.stdin.flush()

tools = request("tools/list").get("result", {}).get("tools", [])
check("tools/list metadata", all(
    "readOnlyHint" in (t.get("annotations") or {})
    and (t.get("outputSchema") or {}).get("type") == "object"
    for t in tools) and len(tools) == 19,
      "annotations+outputSchema on %d tools" % len(tools))
# Modern era (2026-07-28): per-request _meta version, resultType,
# serverInfo in _meta, cacheable list results, no ping.
_modern = {"_meta": {"io.modelcontextprotocol/protocolVersion":
                     "2026-07-28",
                     "io.modelcontextprotocol/clientCapabilities": {}}}
_disc = request("server/discover", _modern).get("result") or {}
check("modern discover",
      _disc.get("supportedVersions", [None])[0] == "2026-07-28"
      and "2024-11-05" in _disc.get("supportedVersions", [])
      and _disc.get("resultType") == "complete"
      and _disc.get("ttlMs") == 3600000
      and _disc.get("cacheScope") == "public",
      json.dumps(_disc.get("supportedVersions")))
_mtools = request("tools/list", _modern).get("result") or {}
check("modern tools/list shape",
      _mtools.get("resultType") == "complete"
      and _mtools.get("ttlMs") == 3600000
      and (_mtools.get("_meta") or {}).get(
          "io.modelcontextprotocol/serverInfo", {}).get("name")
      == "lwrap" and len(_mtools.get("tools", [])) == 19)
check("modern ping removed",
      (request("ping", _modern).get("error") or {}).get("code")
      == -32601)
_unk = request("tools/list",
               {"_meta": {"io.modelcontextprotocol/protocolVersion":
                          "1900-01-01"}})
check("unknown version refused by name",
      (_unk.get("error") or {}).get("code") == -32022
      and (_unk.get("error") or {}).get("data", {}).get("requested")
      == "1900-01-01")
# Without --legacy, a past-version request is refused by name and
# only the modern version is listed as supported.
_gate = subprocess.Popen(
    [sys.executable, os.path.join(HERE, "mcp_server.py")],
    stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
_gate.stdin.write(json.dumps(
    {"jsonrpc": "2.0", "id": 1, "method": "initialize",
     "params": {"protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "test_mcp",
                               "version": "0"}}}) + "\n")
_gate.stdin.flush()
_gres = json.loads(_gate.stdout.readline())
_gate.stdin.close()
_gate.wait()
check("legacy off refuses past version",
      (_gres.get("error") or {}).get("code") == -32022
      and (_gres.get("error") or {}).get("data", {}).get("supported")
      == ["2026-07-28"]
      and (_gres.get("error") or {}).get("data", {}).get("requested")
      == "2024-11-05",
      json.dumps(_gres.get("error"))[:120])

check("tools/list", sorted(t["name"] for t in tools)
      == ["lwrap_build", "lwrap_defrag", "lwrap_drop8", "lwrap_get",
          "lwrap_ls", "lwrap_mecab", "lwrap_put", "lwrap_query", "lwrap_read",
          "lwrap_read8", "lwrap_regex", "lwrap_replay", "lwrap_rm", "lwrap_rollback8", "lwrap_rooms",
          "lwrap_run", "lwrap_store8", "lwrap_view", "lwrap_write8"],
      ",".join(t["name"] for t in tools))

# Query: an empty query returns the help; a log query on a room
# with no runs yet is an empty channel, not an error; an unknown
# verb refuses by name.
r = call("lwrap_query", {"room": "scratch", "query": ""})
check("query empty gives help", r.get("isError") is False
      and "log warn" in r["content"][0]["text"]
      and "lwrap_query" in r["content"][0]["text"],
      r["content"][0]["text"][:50])
r = call("lwrap_query", {"room": "scratch", "query": "log stdout"})
info = (r.get("structuredContent") or {})
check("query log on fresh room is empty", r.get("isError") is False
      and info.get("content") == "" and info.get("size_bytes") == 0,
      json.dumps(info)[:60])
r = call("lwrap_query", {"room": "scratch", "query": "bogusverb"})
check("query unknown verb refused", r.get("isError") is True
      and "unknown_query: bogusverb" in r["content"][0]["text"],
      r["content"][0]["text"][:60])

# Prompts are real now: list names them, get renders one with its
# arguments substituted, and both failure shapes are -32602.
prompts = request("prompts/list").get("result", {}).get("prompts", [])
check("prompts/list", [p["name"] for p in prompts]
      == ["enter_room", "inspect_room_file", "store_and_verify"],
      ",".join(p["name"] for p in prompts))
pg = request("prompts/get", {"name": "enter_room",
                             "arguments": {"room": "demo"}})
ptext = ((pg.get("result") or {}).get("messages") or [{}])[0] \
    .get("content", {}).get("text", "")
check("prompts/get enter_room", "demo" in ptext
      and "lwrap_view" in ptext, ptext[:60])
pg = request("prompts/get", {"name": "nope", "arguments": {}})
check("prompts/get unknown refused",
      (pg.get("error") or {}).get("code") == -32602,
      json.dumps(pg.get("error")))
pg = request("prompts/get", {"name": "enter_room", "arguments": {}})
check("prompts/get missing argument refused",
      (pg.get("error") or {}).get("code") == -32602
      and "missing_prompt_argument: room"
      in (pg.get("error") or {}).get("message", ""),
      json.dumps(pg.get("error")))

r = call("lwrap_rooms", {})
info = json.loads(r["content"][0]["text"])
check("lwrap_rooms", [x["name"] for x in info["rooms"]]
      == ["demo", "scratch"], json.dumps(info["rooms"]))

# File tools on the scratch floor: put -> ls -> get round-trip,
# then the two escape refusals.
r = call("lwrap_put", {"room": "scratch", "path": "/work/data.txt",
                       "content": "hello room\n"})
info = json.loads(r["content"][0]["text"]) if not r.get("isError") else {}
check("lwrap_put", r.get("isError") is False
      and info.get("size_bytes") == 11, json.dumps(info))
check("resolved audit copy", info.get("resolved_rootfs")
      == os.path.realpath(_scratch)
      and info.get("resolved_path") == os.path.realpath(
          os.path.join(_scratch, "work", "data.txt"))
      and info.get("room") == "scratch",
      json.dumps({k: info.get(k) for k in
                  ("resolved_rootfs", "resolved_path", "room")}))
r = call("lwrap_ls", {"room": "scratch", "path": "/work"})
info = json.loads(r["content"][0]["text"])
check("lwrap_ls", [e["name"] for e in info["entries"]] == ["data.txt"]
      and info["entries"][0]["size"] == 11, json.dumps(info["entries"]))
r = call("lwrap_get", {"room": "scratch", "path": "/work/data.txt"})
info = json.loads(r["content"][0]["text"])
check("lwrap_get", info.get("content") == "hello room\n",
      json.dumps(info)[:80])
_full_sha = info.get("sha256")
r = call("lwrap_get", {"room": "scratch", "path": "/work/data.txt",
                       "digest_only": True})
info = json.loads(r["content"][0]["text"])
check("digest_only matches and carries no content",
      info.get("sha256") == _full_sha
      and info.get("digest_only") is True
      and "content" not in info
      and info.get("size_bytes") == 11,
      json.dumps(info)[:80])
r = call("lwrap_get", {"room": "scratch", "path": "/nope.txt",
                       "digest_only": True})
check("digest_only missing file refused",
      r.get("isError") is True,
      r["content"][0]["text"][:60])
# --- the sha256 carry (1.17.0): digests are registered at
# birth in /park/digests and answered from the ledger while
# size and mtime still match the birth record.
r = call("lwrap_get", {"room": "scratch", "path": "/work/data.txt",
                       "digest_only": True})
info = json.loads(r["content"][0]["text"])
check("put-born digest is carried",
      info.get("digest_source") == "carried"
      and info.get("sha256") == _full_sha,
      json.dumps(info)[:80])
_ledger = os.path.join(_scratch, "park", "digests")
check("carry ledger exists with the birth",
      os.path.exists(_ledger)
      and "/work/data.txt" in open(_ledger).read(),
      _ledger)
_adopt_host = os.path.join(_scratch, "work", "adopted.txt")
with open(_adopt_host, "w") as _f:
    _f.write("born outside the tools\n")
r = call("lwrap_get", {"room": "scratch",
                       "path": "/work/adopted.txt",
                       "digest_only": True})
info = json.loads(r["content"][0]["text"])
_adopt_sha = info.get("sha256")
check("out-of-band file is computed first",
      info.get("digest_source") == "computed",
      json.dumps(info)[:80])
r = call("lwrap_get", {"room": "scratch",
                       "path": "/work/adopted.txt",
                       "digest_only": True})
info = json.loads(r["content"][0]["text"])
check("adopted digest is carried on the second ask",
      info.get("digest_source") == "carried"
      and info.get("sha256") == _adopt_sha,
      json.dumps(info)[:80])
with open(_adopt_host, "w") as _f:
    _f.write("rewritten longer outside the tools\n")
r = call("lwrap_get", {"room": "scratch",
                       "path": "/work/adopted.txt",
                       "digest_only": True})
info = json.loads(r["content"][0]["text"])
check("size change revokes the carry",
      info.get("digest_source") == "computed"
      and info.get("sha256") != _adopt_sha,
      json.dumps(info)[:80])
_adopt_sha = info.get("sha256")
_st = os.stat(_adopt_host)
with open(_adopt_host, "w") as _f:
    _f.write("rewritten longer outside the tools\n".replace(
        "longer", "LONGER"))
os.utime(_adopt_host, ns=(_st.st_atime_ns, _st.st_mtime_ns))
r = call("lwrap_get", {"room": "scratch",
                       "path": "/work/adopted.txt",
                       "digest_only": True})
info = json.loads(r["content"][0]["text"])
check("same-size + restored mtime slips the carry (blind spot)",
      info.get("digest_source") == "carried"
      and info.get("sha256") == _adopt_sha,
      json.dumps(info)[:80])
r = call("lwrap_get", {"room": "scratch",
                       "path": "/work/adopted.txt"})
info = json.loads(r["content"][0]["text"])
check("a full load exposes the slipped rewrite",
      info.get("sha256") != _adopt_sha
      and "LONGER" in info.get("content", ""),
      json.dumps(info)[:80])
r = call("lwrap_put", {"room": "scratch", "path": "/../evil.txt",
                       "content": "escape"})
check("put escape refused", r.get("isError") is True
      and "path_escapes_room" in r["content"][0]["text"]
      and not os.path.exists(os.path.join(
          os.path.dirname(_scratch), "evil.txt")),
      r["content"][0]["text"])
os.symlink("/etc/hostname", os.path.join(_scratch, "peek"))
r = call("lwrap_get", {"room": "scratch", "path": "/peek"})
check("get symlink escape refused", r.get("isError") is True
      and "path_escapes_room" in r["content"][0]["text"],
      r["content"][0]["text"])

# Regex over a room file (1.20.0): the library's DFA engine,
# wrapped on the host. Lines/count/spans modes, the max_matches
# cap, and named refusals that leave the server alive.
_rx_corpus = ("Link theory and links\n"
              "nothing here\n"
              "a Link in the middle LINK\n"
              "l1nk d1g1ts 123\n"
              "tail Link\n")
r = call("lwrap_put", {"room": "scratch", "path": "/work/rx.txt",
                       "content": _rx_corpus})
r = call("lwrap_regex", {"room": "scratch", "path": "/work/rx.txt",
                         "pattern": "Link"})
info = json.loads(r["content"][0]["text"]) if not r.get("isError") else {}
check("regex lines", [m["line"] for m in info.get("matches", [])]
      == [1, 3, 5] and info.get("total_matches") == 3
      and info.get("truncated") is False
      and info.get("states", 0) > 0
      and info.get("resolved_rootfs") == os.path.realpath(_scratch),
      json.dumps(info)[:110])
r = call("lwrap_regex", {"room": "scratch", "path": "/work/rx.txt",
                         "pattern": "Link", "mode": "count"})
info = json.loads(r["content"][0]["text"]) if not r.get("isError") else {}
check("regex count", info.get("total_matches") == 3
      and info.get("matches") == [], json.dumps(info)[:90])
r = call("lwrap_regex", {"room": "scratch", "path": "/work/rx.txt",
                         "pattern": "[0-9]+", "mode": "spans"})
info = json.loads(r["content"][0]["text"]) if not r.get("isError") else {}
check("regex spans", [(m["line"], m["start"], m["end"])
                      for m in info.get("matches", [])]
      == [(4, 1, 2), (4, 6, 7), (4, 8, 9), (4, 12, 15)]
      and info.get("total_matches") == 4, json.dumps(info)[:110])
r = call("lwrap_regex", {"room": "scratch", "path": "/work/rx.txt",
                         "pattern": "Link", "max_matches": 2})
info = json.loads(r["content"][0]["text"]) if not r.get("isError") else {}
check("regex max_matches truncates honestly",
      len(info.get("matches", [])) == 2
      and info.get("total_matches") == 3
      and info.get("truncated") is True, json.dumps(info)[:90])
r = call("lwrap_regex", {"room": "scratch", "path": "/work/rx.txt",
                         "pattern": "(\\w+) \\1"})
check("regex backreference refused", r.get("isError") is True
      and "regex_pattern_invalid" in r["content"][0]["text"],
      r["content"][0]["text"][:80])
r = call("lwrap_regex", {"room": "scratch", "path": "/work/rx.txt",
                         "pattern": "(?=Link)x"})
check("regex lookahead refused", r.get("isError") is True
      and "regex_pattern_invalid" in r["content"][0]["text"],
      r["content"][0]["text"][:80])
r = call("lwrap_regex", {"room": "scratch", "path": "/work/rx.txt",
                         "pattern": "(a|b)*a(a|b){10}"})
check("regex state cap refused", r.get("isError") is True
      and "regex_too_many_states" in r["content"][0]["text"],
      r["content"][0]["text"][:80])
r = call("lwrap_regex", {"room": "scratch", "path": "/nope.txt",
                         "pattern": "Link"})
check("regex missing file refused", r.get("isError") is True
      and "file_not_found" in r["content"][0]["text"],
      r["content"][0]["text"][:80])
r = call("lwrap_regex", {"room": "scratch", "path": "/work/rx.txt",
                         "pattern": "Link", "mode": "bogus"})
check("regex bad mode refused", r.get("isError") is True
      and "bad_argument" in r["content"][0]["text"],
      r["content"][0]["text"][:80])
# Spans basis (1.21.0): base=line is the 1.20.0 shape; base=file
# shifts each span by its line's head byte offset. The corpus
# mixes Japanese (3 bytes per char), a CRLF line, an empty line
# and no trailing newline. Line 1 is 19 bytes, so line 2 (empty)
# starts at 20 and line 3 at 21.
_rx2 = ("たぬき42とLink\r\n"
        "\n"
        "行二つ目 7 です")
r = call("lwrap_put", {"room": "scratch", "path": "/work/rx2.txt",
                       "content": _rx2})
r = call("lwrap_regex", {"room": "scratch", "path": "/work/rx2.txt",
                         "pattern": "[0-9]+", "mode": "spans"})
info_line = (json.loads(r["content"][0]["text"])
             if not r.get("isError") else {})
check("regex spans base line default",
      info_line.get("basis") == "line"
      and [(m["line"], m["start"], m["end"])
           for m in info_line.get("matches", [])]
      == [(1, 9, 11), (3, 13, 14)]
      and all("line_head_offset" not in m
              for m in info_line.get("matches", [])),
      json.dumps(info_line)[:110])
r = call("lwrap_regex", {"room": "scratch", "path": "/work/rx2.txt",
                         "pattern": "[0-9]+", "mode": "spans",
                         "base": "file"})
info_file = (json.loads(r["content"][0]["text"])
             if not r.get("isError") else {})
check("regex spans base file shifts by line head",
      info_file.get("basis") == "file"
      and [(m["line"], m["start"], m["end"], m["line_head_offset"])
           for m in info_file.get("matches", [])]
      == [(1, 9, 11, 0), (3, 34, 35, 21)]
      and [m["end"] - m["start"] for m in info_file.get("matches", [])]
      == [m["end"] - m["start"] for m in info_line.get("matches", [])]
      and info_file.get("total_matches")
      == info_line.get("total_matches"),
      json.dumps(info_file)[:110])
r = call("lwrap_regex", {"room": "scratch", "path": "/work/rx2.txt",
                         "pattern": "[0-9]+", "mode": "spans",
                         "base": "byte"})
check("regex bad base refused", r.get("isError") is True
      and "bad_argument" in r["content"][0]["text"],
      r["content"][0]["text"][:80])
r = call("lwrap_regex", {"room": "scratch", "path": "/work/rx2.txt",
                         "pattern": "[0-9]+", "base": "file"})
check("regex base file outside spans refused",
      r.get("isError") is True
      and "bad_argument" in r["content"][0]["text"],
      r["content"][0]["text"][:80])
check("regex refusals leave server alive",
      request("ping").get("result") == {})

# MeCab (1.24.0): the calibration sentence of the 2026-11-13
# content index -- the tokenizer must return real morphemes
# (蔵書 / 検索 as separate keywords, never the bigram fragment
# 書検), the counts must mean the same in both modes, and bad
# arguments refuse by name.
r = call("lwrap_mecab", {"text": "蔵書検索は速すぎる件"})
info = json.loads(r["content"][0]["text"]) if not r.get("isError") else {}
_terms = [k["term"] for k in info.get("keywords", [])]
check("mecab keywords split morphemes",
      "蔵書" in _terms and "検索" in _terms and "書検" not in _terms
      and info.get("keyword_count") == len(info.get("keywords", []))
      and info.get("distinct") == len(info.get("keywords", [])),
      json.dumps(info, ensure_ascii=False)[:110])
r = call("lwrap_mecab", {"text": "蔵書検索は速すぎる件",
                         "mode": "tokens"})
info = json.loads(r["content"][0]["text"]) if not r.get("isError") else {}
check("mecab tokens mode, counts consistent",
      [t["surface"] for t in info.get("tokens", [])][:2]
      == ["蔵書", "検索"]
      and info.get("keyword_count", 0) > 0
      and info.get("distinct") == info.get("keyword_count"),
      json.dumps(info, ensure_ascii=False)[:110])
_tk = info.get("tokens", [])
_raw = "蔵書検索は速すぎる件".encode("utf-8")
check("mecab tokens carry byte spans",
      len(_tk) >= 2
      and (_tk[0].get("byte_begin"), _tk[0].get("byte_end")) == (0, 6)
      and (_tk[1].get("byte_begin"), _tk[1].get("byte_end")) == (6, 12)
      and all(_raw[t["byte_begin"]:t["byte_end"]].decode("utf-8")
              == t["surface"] for t in _tk),
      json.dumps(_tk[:2], ensure_ascii=False)[:110])
r = call("lwrap_mecab", {"text": "蔵書", "mode": "sideways"})
check("mecab bad mode refused", r.get("isError") is True
      and "bad_argument" in r["content"][0]["text"],
      r["content"][0]["text"][:80])
r = call("lwrap_mecab", {"mode": "keywords"})
check("mecab missing text refused", r.get("isError") is True
      and "missing_argument" in r["content"][0]["text"],
      r["content"][0]["text"][:80])
check("mecab refusals leave server alive",
      request("ping").get("result") == {})

# Edit-shift (1.22.0): edit_at/edit_len transform the spans
# into a hypothetical edited file's coordinates; what the
# edit covered stays as amplitude-0 ledger records. The rx2
# file is 42 bytes; its [0-9]+ spans in file coordinates are
# (1, 9, 11) "42" and (3, 34, 35) "7".
def _rx_edit(**kw):
    a = {"room": "scratch", "path": "/work/rx2.txt",
         "pattern": "[0-9]+", "mode": "spans"}
    a.update(kw)
    rr = call("lwrap_regex", a)
    if rr.get("isError"):
        return rr, {}
    return rr, json.loads(rr["content"][0]["text"])

r, info = _rx_edit(edit_at=10, edit_len=5)
check("regex edit insert splits straddling span",
      info.get("basis") == "file"
      and [(m["line"], m["start"], m["end"], m["text"])
           for m in info.get("matches", [])]
      == [(1, 9, 10, "4"), (1, 15, 16, "2"), (3, 39, 40, "7")]
      and all(m.get("amplitude") == 1 and m.get("unitary") == 1
              for m in info.get("matches", []))
      and info.get("ledger") == [{"start": 10, "end": 15,
                                  "amplitude": 0,
                                  "kind": "inserted"}],
      json.dumps(info)[:130])
r, info = _rx_edit(edit_at=0, edit_len=3)
check("regex edit insert at 0 shifts all spans",
      [(m["start"], m["end"]) for m in info.get("matches", [])]
      == [(12, 14), (37, 38)]
      and info.get("ledger") == [{"start": 0, "end": 3,
                                  "amplitude": 0,
                                  "kind": "inserted"}],
      json.dumps(info)[:110])
r, info = _rx_edit(edit_at=8, edit_len=-4)
check("regex edit delete fully-inside span leaves ledger",
      [(m["line"], m["start"], m["end"])
       for m in info.get("matches", [])] == [(3, 30, 31)]
      and info.get("total_matches") == 1
      and info.get("ledger") == [{"amplitude": 0, "kind": "deleted",
                                  "orig_start": 9, "orig_end": 11}],
      json.dumps(info)[:130])
r, info = _rx_edit(edit_at=10, edit_len=-1)
check("regex edit delete inside span clips and merges",
      [(m["line"], m["start"], m["end"], m["text"])
       for m in info.get("matches", [])]
      == [(1, 9, 10, "4"), (3, 33, 34, "7")]
      and info.get("ledger") == [{"amplitude": 0, "kind": "clipped",
                                  "orig_start": 10,
                                  "orig_end": 11}],
      json.dumps(info)[:130])
r = call("lwrap_regex", {"room": "scratch", "path": "/work/rx2.txt",
                         "pattern": "Link", "edit_at": 0,
                         "edit_len": 1})
check("regex edit with lines mode refused", r.get("isError") is True
      and "bad_argument" in r["content"][0]["text"],
      r["content"][0]["text"][:80])
r = call("lwrap_regex", {"room": "scratch", "path": "/work/rx2.txt",
                         "pattern": "[0-9]+", "mode": "spans",
                         "edit_at": 0})
check("regex edit_at alone refused", r.get("isError") is True
      and "bad_argument" in r["content"][0]["text"],
      r["content"][0]["text"][:80])
r = call("lwrap_regex", {"room": "scratch", "path": "/work/rx2.txt",
                         "pattern": "[0-9]+", "mode": "spans",
                         "edit_len": 1})
check("regex edit_len alone refused", r.get("isError") is True
      and "bad_argument" in r["content"][0]["text"],
      r["content"][0]["text"][:80])
r, _ = _rx_edit(edit_at=0, edit_len=0)
check("regex edit_len 0 refused", r.get("isError") is True
      and "bad_argument" in r["content"][0]["text"],
      r["content"][0]["text"][:80])
r, _ = _rx_edit(edit_at=100, edit_len=1)
check("regex edit_at out of range refused", r.get("isError") is True
      and "edit_out_of_range" in r["content"][0]["text"],
      r["content"][0]["text"][:80])
r, _ = _rx_edit(edit_at=40, edit_len=-5)
check("regex edit deletion beyond eof refused",
      r.get("isError") is True
      and "edit_beyond_eof" in r["content"][0]["text"],
      r["content"][0]["text"][:80])
check("regex edit refusals leave server alive",
      request("ping").get("result") == {})

# Progress (1.23.0): a tools/call carrying _meta.progressToken
# receives notifications/progress while lwrap_regex walks the
# file; a call without a token receives none, and its result is
# unchanged. The bar message is checked against the integer
# formula recomputed here, not the server's own helper.
_prog_lines = "".join("row %d has 42\n" % i for i in range(300))
r = call("lwrap_put", {"room": "scratch", "path": "/work/prog.txt",
                       "content": _prog_lines})


def _call_collect(rid, params):
    server.stdin.write(json.dumps(
        {"jsonrpc": "2.0", "id": rid, "method": "tools/call",
         "params": params}) + "\n")
    server.stdin.flush()
    notes = []
    while True:
        msg = json.loads(server.stdout.readline())
        if msg.get("method") == "notifications/progress":
            notes.append(msg["params"])
            continue
        if msg.get("id") == rid:
            return msg.get("result") or {}, notes


def _bar_of(p, total):
    fill = (p * 20) // total
    return "[%s%s] %d%% (%d/%d)" % (
        "#" * fill, "-" * (20 - fill), (p * 100) // total, p, total)


_r0, _notes0 = _call_collect(950, {
    "name": "lwrap_regex",
    "arguments": {"room": "scratch", "path": "/work/prog.txt",
                  "pattern": "[0-9]+", "mode": "count"}})
check("progress silent without token", _notes0 == [],
      "%d notes" % len(_notes0))
_r1, _notes1 = _call_collect(951, {
    "name": "lwrap_regex",
    "_meta": {"progressToken": "tok-1"},
    "arguments": {"room": "scratch", "path": "/work/prog.txt",
                  "pattern": "[0-9]+", "mode": "count"}})
_progs = [n["progress"] for n in _notes1]
check("progress notifications arrive",
      len(_notes1) >= 2
      and all(n["progressToken"] == "tok-1" for n in _notes1)
      and all(n["total"] == 300 for n in _notes1),
      "%d notes" % len(_notes1))
check("progress monotonic ending at total",
      bool(_progs) and _progs == sorted(_progs) and _progs[-1] == 300,
      "first=%s last=%s" % (_progs[:1], _progs[-1:]))
check("progress messages are the bar",
      all(n["message"] == _bar_of(n["progress"], n["total"])
          for n in _notes1),
      (_notes1[-1]["message"] if _notes1 else ""))
_i0 = json.loads(_r0["content"][0]["text"]) if not _r0.get("isError") else {}
_i1 = json.loads(_r1["content"][0]["text"]) if not _r1.get("isError") else {}
check("progress result unchanged",
      _i0.get("total_matches") == _i1.get("total_matches") == 300,
      "plain=%s token=%s" % (_i0.get("total_matches"),
                             _i1.get("total_matches")))

# Line-carry read: a shuffled bag of numbered records reads back in
# number order; a plain file refuses by name.
r = call("lwrap_put", {"room": "scratch", "path": "/nums.lcarry",
                       "content": "3\tthree\n1\tone\n2\ttwo\n"})
r = call("lwrap_read", {"room": "scratch", "path": "/nums.lcarry",
                        "start": 1, "end": 2})
info = json.loads(r["content"][0]["text"]) if not r.get("isError") else {}
check("lwrap_read shuffled bag", info.get("text") == "one\ntwo\n",
      json.dumps(info)[:80])
r = call("lwrap_read", {"room": "scratch", "path": "/work/data.txt"})
check("lwrap_read plain refused", r.get("isError") is True
      and "not_line_carry_format" in r["content"][0]["text"],
      r["content"][0]["text"][:80])

# 8-byte lines: line n is at byte offset 8*n; a shuffled bag of
# [tag 8B][data 8B] records under a 48-byte header reads back whole.
import base64 as _b64
import hashlib as _hl
import struct as _st
blob = bytes(range(256)) * 2  # 512 bytes = 64 lines
r = call("lwrap_put", {"room": "scratch", "path": "/raw.bin",
                       "content_base64": _b64.b64encode(blob).decode()})
r = call("lwrap_read8", {"room": "scratch", "path": "/raw.bin",
                         "start": 11, "end": 12})
info = json.loads(r["content"][0]["text"]) if not r.get("isError") else {}
check("lwrap_read8 raw8 seek (lines from 1)", _b64.b64decode(
    info.get("content_base64", "")) == blob[80:96], json.dumps(info)[:80])
r = call("lwrap_read8", {"room": "scratch", "path": "/raw.bin",
                         "start": 0, "end": 1})
check("lwrap_read8 line 0 refused", r.get("isError") is True
      and "line_out_of_range" in r["content"][0]["text"],
      r["content"][0]["text"][:80])
recs = [_st.pack("<Q", n) + blob[8 * (n - 1):8 * n] for n in range(1, 65)]
recs.reverse()
bag = b"LCARRY8\x00" + _st.pack("<Q", len(blob)) \
    + _hl.sha256(blob).digest() + b"".join(recs)
r = call("lwrap_put", {"room": "scratch", "path": "/bag.bag8",
                       "content_base64": _b64.b64encode(bag).decode()})
r = call("lwrap_read8", {"room": "scratch", "path": "/bag.bag8"})
info = json.loads(r["content"][0]["text"]) if not r.get("isError") else {}
check("lwrap_read8 bag8 shuffled", _b64.b64decode(
    info.get("content_base64", "")) == blob
    and info.get("digest_verified") is True, json.dumps(info)[:80])

# Write side: store8 appends generations, drop8 tombstones,
# defrag folds without touching the bag, rm removes file + fold.
import hashlib as _h2
for _n, _d in [(2, b"line-two"), (1, b"line-one"), (3, b"line-3!!")]:
    r = call("lwrap_store8", {"room": "scratch", "path": "/w.bag8",
                              "line": _n,
                              "data_base64": _b64.b64encode(_d).decode()})
call("lwrap_store8", {"room": "scratch", "path": "/w.bag8", "line": 2,
                      "data_base64": _b64.b64encode(b"GEN2!!!!").decode()})
r = call("lwrap_read8", {"room": "scratch", "path": "/w.bag8",
                         "start": 1, "end": 3})
info = json.loads(r["content"][0]["text"]) if not r.get("isError") else {}
check("store8 generations resolve", _b64.b64decode(
    info.get("content_base64", ""))
    == b"line-oneGEN2!!!!line-3!!", json.dumps(info)[:90])
_bag_host = os.path.join(_scratch, "w.bag8")
_sha0 = _h2.sha256(open(_bag_host, "rb").read()).hexdigest()
r = call("lwrap_defrag", {"room": "scratch", "path": "/w.bag8"})
_sha1 = _h2.sha256(open(_bag_host, "rb").read()).hexdigest()
r = call("lwrap_read8", {"room": "scratch", "path": "/w.bag8",
                         "start": 1, "end": 3})
info = json.loads(r["content"][0]["text"]) if not r.get("isError") else {}
check("defrag folds, bag untouched, verified", _sha0 == _sha1
      and info.get("digest_verified") is True
      and info.get("digest_via") == "fold", json.dumps(info)[:90])
call("lwrap_drop8", {"room": "scratch", "path": "/w.bag8", "line": 2})
r = call("lwrap_read8", {"room": "scratch", "path": "/w.bag8",
                         "start": 1, "end": 3})
check("drop8 tombstone refuses by name", r.get("isError") is True
      and "missing_line_number: 2" in r["content"][0]["text"],
      r["content"][0]["text"][:80])
# Rewind reads (1.18.0): max_records caps the generation
# resolution at the first N records -- the bag as it stood after
# its Nth appended record. The tombstone above is record 5, the
# GEN2 store record 4, the original line-two store record 1.
r = call("lwrap_read8", {"room": "scratch", "path": "/w.bag8",
                         "start": 1, "end": 3, "max_records": 4})
info = json.loads(r["content"][0]["text"]) if not r.get("isError") else {}
check("rewind read resurrects the tombstoned line",
      _b64.b64decode(info.get("content_base64", ""))
      == b"line-oneGEN2!!!!line-3!!"
      and info.get("max_records") == 4
      and info.get("records_total") == 5
      and info.get("digest_verified") is False,
      json.dumps(info)[:90])
r = call("lwrap_read8", {"room": "scratch", "path": "/w.bag8",
                         "start": 1, "end": 3, "max_records": 3})
info = json.loads(r["content"][0]["text"]) if not r.get("isError") else {}
check("rewind read sees the earlier generation",
      _b64.b64decode(info.get("content_base64", ""))
      == b"line-oneline-twoline-3!!", json.dumps(info)[:90])
r = call("lwrap_read8", {"room": "scratch", "path": "/w.bag8",
                         "start": 1, "end": 1, "max_records": 0})
check("rewind to zero records refuses by name",
      r.get("isError") is True
      and "missing_line_number: 1" in r["content"][0]["text"],
      r["content"][0]["text"][:80])
r = call("lwrap_read8", {"room": "scratch", "path": "/raw.bin",
                         "start": 1, "end": 1, "max_records": 2})
check("max_records on raw8 refused by name",
      r.get("isError") is True
      and "max_records_on_raw8" in r["content"][0]["text"],
      r["content"][0]["text"][:80])
# The trio as functions (1.19.0): write8 is the append-
# generation write, rollback8 materializes a rewind by
# appending compensating generations, defrag mode=materialize
# is the physical (put-shaped) defrag.
for _n, _d in [(1, b"TRIO-1AA"), (2, b"TRIO-2AA"), (1, b"TRIO-1BB")]:
    r = call("lwrap_write8", {"room": "scratch", "path": "/t.bag8",
                              "line": _n,
                              "data_base64": _b64.b64encode(_d).decode()})
call("lwrap_drop8", {"room": "scratch", "path": "/t.bag8", "line": 2})
r = call("lwrap_rollback8", {"room": "scratch", "path": "/t.bag8",
                             "max_records": 2})
info = json.loads(r["content"][0]["text"]) if not r.get("isError") else {}
check("rollback8 restores the era by appended generations",
      info.get("restored") == 2 and info.get("dropped") == 0
      and info.get("records_before") == 4
      and info.get("records") == 6, json.dumps(info)[:90])
r = call("lwrap_read8", {"room": "scratch", "path": "/t.bag8",
                         "start": 1, "end": 2})
info = json.loads(r["content"][0]["text"]) if not r.get("isError") else {}
check("rollback8 lands the era state",
      _b64.b64decode(info.get("content_base64", ""))
      == b"TRIO-1AATRIO-2AA", json.dumps(info)[:90])
r = call("lwrap_rollback8", {"room": "scratch", "path": "/t.bag8",
                             "max_records": 2})
info = json.loads(r["content"][0]["text"]) if not r.get("isError") else {}
check("rollback8 to the same point appends nothing",
      info.get("restored") == 0 and info.get("dropped") == 0
      and info.get("records") == 6, json.dumps(info)[:90])
r = call("lwrap_rollback8", {"room": "scratch", "path": "/t.bag8",
                             "max_records": 99})
check("rollback8 beyond the records refused by name",
      r.get("isError") is True
      and "bad_argument" in r["content"][0]["text"],
      r["content"][0]["text"][:80])
r = call("lwrap_defrag", {"room": "scratch", "path": "/t.bag8",
                          "mode": "materialize"})
info = json.loads(r["content"][0]["text"]) if not r.get("isError") else {}
check("defrag materialize rewrites settled and shrinks",
      info.get("bag_size_before") == 144
      and info.get("bag_size") == 80
      and info.get("records_before") == 6
      and info.get("records") == 2
      and info.get("generations_removed") == 4
      and info.get("digest_settled") is True,
      json.dumps(info)[:90])
r = call("lwrap_read8", {"room": "scratch", "path": "/t.bag8",
                         "start": 1, "end": 2})
info = json.loads(r["content"][0]["text"]) if not r.get("isError") else {}
check("materialized bag reads back identical",
      _b64.b64decode(info.get("content_base64", ""))
      == b"TRIO-1AATRIO-2AA"
      and info.get("generations") == 0, json.dumps(info)[:90])
call("lwrap_rm", {"room": "scratch", "path": "/t.bag8"})
r = call("lwrap_rm", {"room": "scratch", "path": "/w.bag8"})
check("rm removes file and fold", not os.path.exists(_bag_host)
      and not os.path.exists(_bag_host + ".fold.json"), "")

# Zero-check mechanism: "a\x00b" decodes as UTF-8 but is binary.
r = call("lwrap_put", {"room": "scratch", "path": "/nul.bin",
                       "content_base64": _b64.b64encode(b"a\x00b").decode()})
r = call("lwrap_get", {"room": "scratch", "path": "/nul.bin"})
info = json.loads(r["content"][0]["text"]) if not r.get("isError") else {}
check("zero-check: NUL means binary", info.get("kind") == "binary"
      and info.get("encoding") == "base64", json.dumps(info)[:90])
r = call("lwrap_get", {"room": "scratch", "path": "/work/data.txt"})
info = json.loads(r["content"][0]["text"]) if not r.get("isError") else {}
check("zero-check: no NUL means text", info.get("kind") == "text",
      json.dumps(info)[:90])
r = call("lwrap_run", {"room": "demo", "command": ["/bin/true"]})
check("alias resolves (run)", r.get("isError") is True
      and "edge bind_rootfs failed" in r["content"][0]["text"],
      "demo -> /nonexistent-rootfs")
r = call("lwrap_run", {"room": "bogus", "command": ["/bin/true"]})
check("unknown alias refused", r.get("isError") is True
      and "unknown_room_alias: bogus" in r["content"][0]["text"],
      r["content"][0]["text"])
r = call("lwrap_run", {"room": "demo", "rootfs": "/x",
                       "command": ["/bin/true"]})
check("room+rootfs conflict refused", r.get("isError") is True
      and "conflicting_arguments" in r["content"][0]["text"],
      r["content"][0]["text"])
r = call("lwrap_view", {"room": "demo"})
check("alias resolves (view)", r.get("isError") is True
      and "no .lwrap.lnk" in r["content"][0]["text"],
      r["content"][0]["text"].strip()[:80])

r = call("lwrap_build", {})
info = {}
try:
    info = json.loads(r["content"][0]["text"])
except ValueError:
    pass
check("lwrap_build", r.get("isError") is True
      and "builder-removed" in r["content"][0]["text"], r["content"][0]["text"][:80])

r = call("lwrap_run", {"rootfs": "/nonexistent-rootfs",
                       "command": ["/bin/true"]})
check("named refusal", r.get("isError") is True
      and "edge bind_rootfs failed" in r["content"][0]["text"],
      r["content"][0]["text"].strip().splitlines()[-1][:80])
check("server alive", request("ping").get("result") == {})

rootfs = os.environ.get("LWRAP_TEST_ROOTFS")
if rootfs:
    r = call("lwrap_run", {"rootfs": rootfs, "command": ["/bin/sh", "-c", "id"]})
    out = json.loads(r["content"][0]["text"])
    check("room run", out.get("exit_code") == 0
          and "uid=0(root)" in out.get("stdout", ""), out.get("stdout", "").strip())

    # The room's log: a noisy run lands in all three channels
    # inside the room (stdout / stderr / the house's warnings),
    # and lwrap_query reads them back.
    r = call("lwrap_run", {"rootfs": rootfs, "command": [
        "/bin/sh", "-c", "echo out1; echo err1 >&2; exit 3"]})
    out = json.loads(r["content"][0]["text"])
    check("noisy run warns", out.get("exit_code") == 3
          and out.get("warnings") == ["exit_nonzero:3"]
          and (out.get("log_seq") or 0) >= 2,
          json.dumps({k: out.get(k) for k in
                      ("exit_code", "warnings", "log_seq")}))
    r = call("lwrap_query", {"rootfs": rootfs, "query": "log stdout"})
    info = r.get("structuredContent") or {}
    check("query log stdout", "out1" in info.get("content", "")
          and "@run seq=" in info.get("content", ""),
          info.get("content", "")[:60])
    r = call("lwrap_query", {"rootfs": rootfs, "query": "log stderr"})
    info = r.get("structuredContent") or {}
    check("query log stderr", "err1" in info.get("content", ""),
          info.get("content", "")[:60])
    r = call("lwrap_query", {"rootfs": rootfs, "query": "log warn"})
    info = r.get("structuredContent") or {}
    check("query log warn", "exit_nonzero:3"
          in info.get("content", ""), info.get("content", "")[:60])
    check("log files live in the room",
          os.path.isfile(os.path.join(rootfs, "log", "stdout.log"))
          and os.path.isfile(os.path.join(rootfs, "log", "warn.log")),
          os.path.join(rootfs, "log"))

    # Cancellation: a long run is started without reading its
    # response, then cancelled by notification; the response must
    # arrive promptly and name the cancellation.
    import time as _time
    server.stdin.write(json.dumps(
        {"jsonrpc": "2.0", "id": 900, "method": "tools/call",
         "params": {"name": "lwrap_run",
                    "arguments": {"rootfs": rootfs,
                                  "command": ["/bin/sh", "-c",
                                              "sleep 30"],
                                  "timeout_sec": 60}}}) + "\n")
    server.stdin.flush()
    _time.sleep(0.5)
    server.stdin.write(json.dumps(
        {"jsonrpc": "2.0", "method": "notifications/cancelled",
         "params": {"requestId": 900,
                    "reason": "test"}}) + "\n")
    server.stdin.flush()
    _t0 = _time.monotonic()
    resp = json.loads(server.stdout.readline())
    _elapsed = _time.monotonic() - _t0
    _r = resp.get("result") or {}
    check("cancelled run stops promptly",
          resp.get("id") == 900 and _elapsed < 20
          and _r.get("isError") is True
          and "cancelled" in _r["content"][0]["text"],
          "elapsed=%.2fs" % _elapsed)

    # The cancel edge as a coordinate: the result carries the
    # birth pair's audit copy -- (generation, request_id) and the
    # pgid the signal landed on. Reusing the same request id for
    # a second run must advance the generation (the wrap count
    # beside the id), so the two lives are distinct coordinates.
    _cxl1 = (_r.get("structuredContent") or {}).get("cancel_edge") or {}
    check("cancel edge coordinate",
          _cxl1.get("request_id") == 900
          and (_cxl1.get("pgid") or 0) > 0
          and (_cxl1.get("generation") or 0) >= 1,
          json.dumps(_cxl1))
    server.stdin.write(json.dumps(
        {"jsonrpc": "2.0", "id": 900, "method": "tools/call",
         "params": {"name": "lwrap_run",
                    "arguments": {"rootfs": rootfs,
                                  "command": ["/bin/sh", "-c",
                                              "sleep 30"],
                                  "timeout_sec": 60}}}) + "\n")
    server.stdin.flush()
    _time.sleep(0.5)
    server.stdin.write(json.dumps(
        {"jsonrpc": "2.0", "method": "notifications/cancelled",
         "params": {"requestId": 900, "reason": "test2"}}) + "\n")
    server.stdin.flush()
    resp = json.loads(server.stdout.readline())
    _cxl2 = ((resp.get("result") or {}).get("structuredContent")
             or {}).get("cancel_edge") or {}
    check("reused id advances generation",
          (_cxl2.get("generation") or 0) > (_cxl1.get("generation")
                                            or 0),
          "gen %s -> %s" % (_cxl1.get("generation"),
                            _cxl2.get("generation")))

    # A stale cancel for a finished coordinate has no live pole:
    # it is a silent no-op and the next run is unaffected.
    server.stdin.write(json.dumps(
        {"jsonrpc": "2.0", "method": "notifications/cancelled",
         "params": {"requestId": 900, "reason": "stale"}}) + "\n")
    server.stdin.flush()
    r = call("lwrap_run", {"rootfs": rootfs,
                           "command": ["/bin/sh", "-c", "true"]})
    _out = json.loads(r["content"][0]["text"]) \
        if not r.get("isError") else {}
    check("stale cancel is a no-op",
          r.get("isError") is False
          and _out.get("exit_code") == 0
          and _out.get("cancelled") is False,
          json.dumps(_out)[:60])

    # Lifetime scope (1.15.0): the deadline lives inside the
    # room as an event scope of two parkings (/park/lifetime
    # and /park/death), held by /resident/roomscope (generated
    # from a spec by sf_builder). The timer resident load-
    # checks and overwrites count at its own cadence; at the
    # limit it parks closed=1 and dies. A watcher child parks
    # the command's pid, then its death as a status. The
    # holder's only verb is the event Load (inotify over /park
    # plus a SIGCHLD signalfd, poll with no timeout): when the
    # Load returns, it loads the parkings and branches. A 60 s
    # deadline over a 0.2 s command returns far under it.
    _t0 = _time.monotonic()
    r = call("lwrap_run", {"rootfs": rootfs, "timeout_sec": 60,
                           "command": ["/bin/sh", "-c",
                                       "sleep 0.2; echo quick"]})
    _el = _time.monotonic() - _t0
    out = json.loads(r["content"][0]["text"])
    check("timer dies with the run",
          out.get("exit_code") == 0 and _el < 5,
          "elapsed=%.2fs" % _el)

    # The command's death arrived as a Store: /park/death
    # holds the pid and the status it exited with.
    r = call("lwrap_get", {"rootfs": rootfs,
                           "path": "/park/death"})
    info = json.loads(r["content"][0]["text"]) \
        if not r.get("isError") else {}
    _death = info.get("content", "")
    check("death is parked as a store",
          "status=0" in _death and "pid=" in _death,
          _death.replace("\n", " ")[:70])

    # When the deadline comes first, the in-room timer fires:
    # timed_out is enforced by roomtime, promptly, and the fired
    # line (with its per-run token) is stripped from stderr.
    _t0 = _time.monotonic()
    r = call("lwrap_run", {"rootfs": rootfs, "timeout_sec": 1,
                           "command": ["/bin/sh", "-c", "sleep 30"]})
    _el = _time.monotonic() - _t0
    out = json.loads(r["content"][0]["text"])
    check("in-room timer fires",
          out.get("timed_out") is True
          and out.get("timeout_enforced_by") == "roomscope"
          and out.get("exit_code") is None
          and "@roomscope" not in out.get("stderr", "")
          and 0.8 <= _el < 8,
          "elapsed=%.2fs by=%s" % (_el,
                                   out.get("timeout_enforced_by")))

    # The parking keeps the fired state as a ledger in the
    # room: closed flag up, count at the limit.
    r = call("lwrap_get", {"rootfs": rootfs,
                           "path": "/park/lifetime"})
    info = json.loads(r["content"][0]["text"]) \
        if not r.get("isError") else {}
    _park = info.get("content", "")
    check("parking shows the closed flag",
          "closed=1" in _park and "count=50" in _park
          and "limit=50" in _park, _park.replace("\n", " ")[:70])

    # And the fired kill is itself a parked death: the watcher
    # loaded the SIGKILL death and stored status 137.
    r = call("lwrap_get", {"rootfs": rootfs,
                           "path": "/park/death"})
    info = json.loads(r["content"][0]["text"]) \
        if not r.get("isError") else {}
    _death = info.get("content", "")
    check("the fired kill is parked too",
          "status=137" in _death,
          _death.replace("\n", " ")[:70])

    # A command that exits 124 on its own is not a firing: no
    # token line was written, so the code passes through.
    r = call("lwrap_run", {"rootfs": rootfs, "timeout_sec": 60,
                           "command": ["/bin/sh", "-c", "exit 124"]})
    out = json.loads(r["content"][0]["text"])
    check("natural 124 is not a timeout",
          out.get("exit_code") == 124
          and out.get("timed_out") is False,
          json.dumps({k: out.get(k) for k in
                      ("exit_code", "timed_out")}))

    # Neither the holder nor the timer is left behind on the
    # host after any of this.
    _pg = subprocess.run(["pgrep", "-x", "roomscope"],
                         capture_output=True)
    _pg2 = subprocess.run(["pgrep", "-x", "roomtimer"],
                          capture_output=True)
    check("no orphan timer",
          _pg.returncode != 0 and _pg2.returncode != 0,
          "pgrep rc=%s/%s" % (_pg.returncode, _pg2.returncode))
else:
    print("SKIP room run (set LWRAP_TEST_ROOTFS to enable)")

server.stdin.close()
server.wait(timeout=10)
print("OVERALL", "PASS" if not failures else "FAIL %s" % failures)
sys.exit(0 if not failures else 1)
