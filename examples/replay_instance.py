#!/usr/bin/env python3
# Replay instance: restore input-moment environment (prev inputs in same chat,
# timestamp, attachment channel) and classify with context.
import csv, sys, collections, re
shard, nshard = int(sys.argv[1]), int(sys.argv[2])
inp = sys.argv[3] if len(sys.argv) > 3 else '/work/replay-house/classified_week.tsv'
rows = list(csv.DictReader(open(inp), delimiter='\t'))
# environment restoration: previous inputs in same chat, in time order
by_chat = collections.defaultdict(list)
for i, r in enumerate(rows):
    r['_idx'] = i
    by_chat[r['chat_id']].append(r)
for v in by_chat.values():
    v.sort(key=lambda r: r['datetime_jst'])
    for j, r in enumerate(v):
        r['_prev'] = [x['text'] for x in v[max(0, j-3):j]]
def classify(r):
    t = r['text'].strip()
    if r['attachments'] and not t:
        return 'V'  # attachment channel: presentation/material
    if '？' in t or t.endswith('?'):
        return 'Q'
    if any(w in t for w in ['すご','やば','凄','ありがと','よろしく','おはよう','おやすみ']):
        return 'chat'
    if r['final_class'] != '?':
        return r['final_class']
    # noun-phrase continuation: short, no verb ending, has prev context
    if r['_prev'] and len(t) <= 12 and not re.search(r'(する|して|だ|ね|よ|ます|です)$', t):
        return 'U'
    if r['_prev'] and len(t) <= 20:
        return 'U'
    return '?'
out = []
for r in rows:
    if r['_idx'] % nshard != shard:
        continue
    out.append((r['_idx'], r['final_class'], classify(r)))
cnt = collections.Counter(c for _, _, c in out)
old = collections.Counter(o for _, o, _ in out)
with open(f'/work/replay-house/shard_{shard}.tsv', 'w') as f:
    for i, o, c in out:
        f.write(f"{i}\t{o}\t{c}\n")
print(f"shard {shard} n={len(out)} old={dict(old)} new={dict(cnt)}")
