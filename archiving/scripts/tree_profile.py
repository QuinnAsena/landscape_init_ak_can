"""
Profile a directory tree: bytes and file counts by extension, and by path prefix with the
landscape number collapsed (landscape_alaska_NN -> landscape_alaska_*), so the six landscapes
add up into one row per kind of content.
  python -I tree_profile.py <root> <out_json>
"""
import json
import os
import re
import sys
import time
from collections import defaultdict

root, out = sys.argv[1], sys.argv[2]
by_ext = defaultdict(lambda: [0, 0])
by_prefix = defaultdict(lambda: [0, 0])
by_top = defaultdict(lambda: [0, 0])
largest = []
t0 = time.time()
nfiles = 0


def norm(part):
    part = re.sub(r"landscape_alaska_\d\d", "landscape_alaska_*", part)
    part = re.sub(r"rep_\d+", "rep_*", part)
    return part


stack = [root]
while stack:
    d = stack.pop()
    try:
        it = os.scandir(d)
    except OSError as e:
        print("skip", d, e, file=sys.stderr)
        continue
    with it:
        for e in it:
            try:
                if e.is_dir(follow_symlinks=False):
                    stack.append(e.path)
                    continue
                sz = e.stat(follow_symlinks=False).st_size
            except OSError:
                continue
            nfiles += 1
            rel = os.path.relpath(e.path, root).replace("\\", "/")
            parts = rel.split("/")
            name = parts[-1]
            ext = name.rsplit(".", 1)[-1].lower() if "." in name[1:] else "(none)"
            if name.endswith(".tar.gz"):
                ext = "tar.gz"
            by_ext[ext][0] += sz; by_ext[ext][1] += 1
            by_top[parts[0] if len(parts) > 1 else "(root files)"][0] += sz
            by_top[parts[0] if len(parts) > 1 else "(root files)"][1] += 1
            # prefix: up to 4 directory levels, normalised, plus extension
            pre = "/".join(norm(p) for p in parts[:-1][:4]) + f"  [.{ext}]"
            by_prefix[pre][0] += sz; by_prefix[pre][1] += 1
            largest.append((sz, rel))
            if len(largest) > 400:
                largest.sort(reverse=True)
                del largest[60:]
            if nfiles % 200000 == 0:
                print(f"{nfiles:,} files, {time.time() - t0:.0f} s", file=sys.stderr, flush=True)

largest.sort(reverse=True)
res = {"root": root, "files": nfiles, "seconds": time.time() - t0,
       "total_bytes": sum(v[0] for v in by_ext.values()),
       "by_top": sorted(([k, *v] for k, v in by_top.items()), key=lambda r: -r[1]),
       "by_ext": sorted(([k, *v] for k, v in by_ext.items()), key=lambda r: -r[1]),
       "by_prefix": sorted(([k, *v] for k, v in by_prefix.items()), key=lambda r: -r[1])[:120],
       "largest": largest[:60]}
with open(out, "w") as fh:
    json.dump(res, fh, indent=1)
print(f"done: {nfiles:,} files, {res['total_bytes'] / 1e12:.3f} TB, {res['seconds']:.0f} s")
