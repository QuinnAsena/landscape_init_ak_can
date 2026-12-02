"""
Break the processed parquet down by file kind (the path below rep_N with the numbers removed),
and read the parquet footer of a few files of each kind: codec, rows, schema, compressed vs
uncompressed bytes per column. Footers only -- no data pages are read.
  python -I processed_profile.py <repo_root>
"""
import os
import re
import sys
from collections import defaultdict

import pyarrow.parquet as pq

root = sys.argv[1]
kinds = defaultdict(lambda: [0, 0, []])
for lcp in sorted(os.listdir(root)):
    if not re.fullmatch(r"landscape_alaska_\d\d", lcp):
        continue
    out = os.path.join(root, lcp, "output")
    for dirpath, _, files in os.walk(out):
        for f in files:
            if not f.endswith(".parquet"):
                continue
            p = os.path.join(dirpath, f)
            rel = os.path.relpath(p, out).replace("\\", "/")
            parts = rel.split("/")
            # kind = top folder (run tree / archive) + everything below rep_N, numbers stripped
            top = re.sub(r"landscape_alaska_\d\d_", "", parts[0])
            if top == "archive":
                top = "archive/" + re.sub(r"landscape_alaska_\d\d_", "", parts[1])
            try:
                i = next(k for k, s in enumerate(parts) if s.startswith("rep_"))
                below = "/".join(parts[i + 1:])
            except StopIteration:
                below = "/".join(parts[-2:])
            kind = f"{top} :: {re.sub(r'[0-9]+', 'N', below)}"
            sz = os.path.getsize(p)
            k = kinds[kind]
            k[0] += sz; k[1] += 1
            if len(k[2]) < 3:
                k[2].append(p)

print(f"{'GB':>9s} {'files':>7s}  kind")
for kind, (b, n, ex) in sorted(kinds.items(), key=lambda kv: -kv[1][0]):
    print(f"{b / 1e9:9.2f} {n:7,}  {kind}")

print("\n--- footers of the largest kinds ---")
for kind, (b, n, ex) in sorted(kinds.items(), key=lambda kv: -kv[1][0])[:6]:
    p = max(ex, key=os.path.getsize)
    md = pq.ParquetFile(p).metadata
    comp, unc, codecs, enc = defaultdict(int), defaultdict(int), set(), defaultdict(set)
    for g in range(md.num_row_groups):
        rg = md.row_group(g)
        for c in range(rg.num_columns):
            cc = rg.column(c)
            comp[cc.path_in_schema] += cc.total_compressed_size
            unc[cc.path_in_schema] += cc.total_uncompressed_size
            codecs.add(cc.compression)
            enc[cc.path_in_schema] |= set(cc.encodings)
    print(f"\n{kind}\n  {p}\n  {os.path.getsize(p) / 1e6:.1f} MB, {md.num_rows:,} rows, "
          f"{md.num_row_groups} row groups, codecs {sorted(codecs)}, created_by {md.created_by}")
    sch = pq.read_schema(p)
    for f in sch:
        nm = f.name
        print(f"    {nm:28s} {str(f.type):22s} comp {comp.get(nm, 0) / 1e6:8.1f} MB  "
              f"uncomp {unc.get(nm, 0) / 1e6:8.1f} MB  {sorted(enc.get(nm, []))}")
