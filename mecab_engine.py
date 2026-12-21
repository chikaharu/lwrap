#!/usr/bin/env python3
# mecab_engine.py -- the MeCab engine for lwrap_mecab (server 1.24.0).
#
# Run by the mecab venv's python (mecab-python3 + ipadic), spawned by
# mcp_server.py per call, the same way the regexp engine is loaded by
# path: the server itself stays stdlib-only, the engine's canonical
# home is here and no copy is vendored into the server.
#
# Protocol: one JSON object on stdin {"text": ..., "mode": ...},
# one JSON object on stdout.
#   mode "tokens":   {"tokens": [{surface, pos, sub, base}, ...]}
#   mode "keywords": {"keywords": [{term, count}, ...], "distinct": N}
# Keyword rule is the house rule from the 2026-11-13 chat content
# index rebuild: MeCab nouns (general / proper / verbal-noun) by
# base form, plus latin runs, stop lists unchanged.
import json
import re
import sys
from collections import Counter

import MeCab
import ipadic

STOP = set('user users standing preferences preference rules rule context checkpoint summary side chat chats main work works working completed complete dialogue japanese asia tokyo fukuoka chikaharu https http www com md ts json py elf file files directory workspace home hatch experiments results result the and for with from this that are was were has have had not but all can its it in on of to by at as or sha'.split())
STOP_JA = set('について として において ように こと もの ため これ それ あれ 自分 相手 全体 部分 最初 最後 現在 状態 内容 方法 形式 意味 関係 場合 必要 可能 問題 対象 結論 理由 程度 規模 範囲 条件 基準 規約 正本 原典 本文 台帳 索引 ユーザー アシスタント チャット サイドチャット タヌ 本人 部屋 今日 今回 前回 次回 完了 実験 結果 報告 指示 依頼 作業 確認 作成 更新 実装 検証 測定 実測 予測 判定 記録 追加 変更 質問 回答 感想 考察 一つ 二つ 三つ'.split())
LAT = re.compile(r'[A-Za-z][A-Za-z0-9_+.\-]{1,}')
NOUN_SUBS = ('一般', '固有名詞', 'サ変接続')

_tag = None


def tagger():
    global _tag
    if _tag is None:
        _tag = MeCab.Tagger('-d ' + ipadic.DICDIR)
    return _tag


def tokens(text):
    out = []
    pos = 0
    node = tagger().parseToNode(text)
    while node:
        if node.surface:
            f = node.feature.split(',')
            base = f[6] if len(f) > 6 and f[6] != '*' else node.surface
            # Byte-unit coordinates: MeCab walks the UTF-8 byte
            # string; a node's rlength is the byte distance from
            # the previous node's head to this node's head, so the
            # surface occupies [pos + rlength - length, +length).
            begin = pos + (node.rlength - node.length)
            out.append({'surface': node.surface,
                        'pos': f[0] if f else '',
                        'sub': f[1] if len(f) > 1 else '',
                        'base': base,
                        'byte_begin': begin,
                        'byte_end': begin + node.length})
            pos += node.rlength
        node = node.next
    return out


def keywords(toks, text):
    counts = Counter()
    for t in toks:
        if t['pos'] == '名詞' and t['sub'] in NOUN_SUBS:
            base = t['base']
            if len(base) >= 2 and base not in STOP_JA:
                counts[base] += 1
    for m in LAT.finditer(text):
        term = m.group(0).lower().strip('.-_')
        if len(term) >= 2 and term not in STOP and not term.isdigit():
            counts[term] += 1
    ranked = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    return [{'term': t, 'count': c} for t, c in ranked], len(counts)


def main():
    req = json.load(sys.stdin)
    text = req.get('text', '')
    # Both views are computed on every call, so the counts in the
    # result mean the same thing whichever mode was asked for:
    # tokens/keywords are the full lists, distinct is the number of
    # distinct keyword terms.
    toks = tokens(text)
    kw, distinct = keywords(toks, text)
    json.dump({'tokens': toks, 'keywords': kw, 'distinct': distinct},
              sys.stdout, ensure_ascii=False)
    sys.stdout.write('\n')


if __name__ == '__main__':
    main()
