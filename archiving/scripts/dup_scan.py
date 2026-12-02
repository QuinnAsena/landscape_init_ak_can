"""
Exact-duplicate files among what would be KEPT in the grant archive. Candidates are grouped by
size, then by a hash of the first and last MiB, then confirmed with a full sha256.
  python -I dup_scan.py <repo_root> <out_json>
"""
import hashlib
import json
import os
import re
import sys
from collections import defaultdict

root, out = sys.argv[1], sys.argv[2]
EXCLUDE = [re.compile(p) for p in (
    r"^landscape_alaska_\d\d/supporting_data/climate_link/",
    r"^landscape_alaska_\d\d/snapshot/archive_",
    r"^landscape_alaska_\d\d/output/archive/",
    r"^iLandc_container/",
    r"^\.git/",
)]
MIN = 64 * 1024
by_size = defaultdict(list)
for dirpath, dirs, files in os.walk(root):
    for f in files:
        p = os.path.join(dirpath, f)
        rel = os.path.relpath(p, root).replace("\\", "/")
        if any(x.search(rel) for x in EXCLUDE):
            continue
        try:
            s = os.path.getsize(p)
        except OSError:
            continue
        if s >= MIN:
            by_size[s].append(rel)


def ends(rel, s):
    h = hashlib.sha256()
    with open(os.path.join(root, rel), "rb") as fh:
        h.update(fh.read(1 << 20))
        if s > 2 << 20:
            fh.seek(-(1 << 20), 2)
            h.update(fh.read(1 << 20))
    return h.hexdigest()


def full(rel):
    h = hashlib.sha256()
    with open(os.path.join(root, rel), "rb") as fh:
        for b in iter(lambda: fh.read(8 << 20), b""):
            h.update(b)
    return h.hexdigest()


groups = []
for s, rels in by_size.items():
    if len(rels) < 2:
        continue
    pre = defaultdict(list)
    for r in rels:
        pre[ends(r, s)].append(r)
    for rs in pre.values():
        if len(rs) < 2:
            continue
        fullh = defaultdict(list)
        for r in rs:
            fullh[r if s > 4 << 30 else full(r)].append(r)   # >4 GiB: report on partial hash only
        for k, g in fullh.items():
            if len(g) > 1 or s > 4 << 30:
                groups.append({"size": s, "files": sorted(g if len(g) > 1 else rs), "full_hash": s <= 4 << 30})
groups.sort(key=lambda g: -g["size"] * (len(g["files"]) - 1))
with open(out, "w") as fh:
    json.dump(groups, fh, indent=1)
waste = sum(g["size"] * (len(g["files"]) - 1) for g in groups)
print(f"{len(groups)} duplicate groups, {waste / 1e9:.2f} GB in redundant copies")
for g in groups[:25]:
    print(f"  {g['size'] / 1e6:9.1f} MB x{len(g['files'])}  {'' if g['full_hash'] else '(partial hash) '}{g['files'][0]}"
          f"{'  ...' if len(g['files']) > 1 else ''}  | {g['files'][1] if len(g['files']) > 1 else ''}")
