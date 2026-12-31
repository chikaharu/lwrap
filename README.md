# lwrap

MCP server for isolated rooms. Python excluded absolutely.
ilnk is executable, blnk is library-like, lnkb is static.

## How to use

1. Download `lwrap.tar.ilnk` (8 bytes) from the release.
2. Execute it with an LNK engine; kernels expand by address.
3. Start from `bundle.ilnk` / `carrier.ilnk`, then `interface.ilnk`.
4. Run `test-harness.ilnk` before release. b0 = complete pass, bN = N failures.

## fix and rele loop

Fix on `fix%`, release on `rele%`. rele is main. dev and main are unnecessary.

## Version

`key%value` — version is the key. Pre-release patch is `1b1` form.
Always run tests before release; without b0, b cannot be removed on rele.

## Context pair

E† and the context packet are self-adjoint poles forming a hetero-adjoint pair.
Input reconstruction max error 4.4e-16 in a small test.

## Entry points

- `lwrap.tar.ilnk` — executable, 8 bytes
- `test-harness.ilnk` — future random forest, harsh usage
- `context-pair.ilnk` — E†/context hetero-adjoint pair
- Shipped `lsh` needs musl loader `/lib/ld-musl-x86_64.so.1`

## License

Copyright (c) 2026 Chikaharu Tsukamoto <chikaharu@me.com>
Unmodified versions keep the copyright notice.
Modified versions credit Chikaharu Tsukamoto in credits or special thanks.
