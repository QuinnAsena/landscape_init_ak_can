#!/usr/bin/env python3
"""
archive_replicate.py -- turn ONE finished iLand replicate into a compact, verified archive.

    python archive_replicate.py <rep_dir> <out_dir> [--workers N] [--chunk-rows N] [--spill-dir DIR]

  <rep_dir>  .../landscape_alaska_NN_2015-2100scenario/<treatment>/rep_<N>
             (one iLand *.sqlite plus kbdi/, crownkill/, nFire/, log/, .complete)
  <out_dir>  where this replicate's archive goes. It is built as <out_dir>.partial and renamed
             to <out_dir> only after every check passes.

OUTPUT
  <out_dir>/tables/<table>/part-NNNN.parquet   every sqlite table, as zstd parquet
  <out_dir>/files.tar.zst                      every OTHER file in rep_dir, byte for byte
  <out_dir>/manifest.json                      types, row counts, aggregates, fingerprints,
                                               per-file sha256, timings, "verified": true

Read a table back with pyarrow.parquet.read_table("<out_dir>/tables/stand") or
arrow::open_dataset() in R. Unpack the files with `tar --zstd -xf files.tar.zst`.

NEVER writes to, moves or deletes anything in <rep_dir>.

WHY PARQUET AND NOT THE SQLITE FILE (measured 2026-12-01 on a 41.3 GB replicate):
whole-file zstd -3 gave 2.78x, xz -6 3.95x. Parquet with the choices below gives ~5x, because:
  * rows are SORTED so each resource unit's (and each sapling cohort's) years sit together.
    Sort keys are whichever of (ru, rid, position, species, year) a table has. Row order in an
    sqlite table carries no meaning, so nothing is lost; tables without ru/rid keep their order.
  * high-cardinality float columns use BYTE_STREAM_SPLIT; everything else uses dictionary
    encoding. (Turning dictionary off for low-cardinality floats such as n_represented made
    saplingdetail 30% BIGGER.)
  * a REAL column whose every value is exactly representable as float32 is stored as float32.
    iLand keeps sapling height in 32-bit, so this is exact, and it is checked per replicate.

THE TRAP THIS SCRIPT EXISTS TO AVOID: iLand declares some columns INTEGER and writes decimals
into them (stand.count_ha, water.snowcover_days, water.radiation_snowcover). SQLite keeps the
decimals. pyarrow's pa.array(floats, type=int64) silently TRUNCATES them (926.93 -> 926) -- it
does not raise. So column types are inferred from the values actually stored, never taken from
the declared type.

VERIFICATION -- the archive is renamed into place only if ALL of these pass:
  1. row counts:   sqlite count(*) == rows read == rows in parquet, per table.
  2. fingerprint:  an exact, order-independent hash of every row, computed on the data read
                   from sqlite and again on the parquet read back FROM DISK. Any changed bit,
                   lost, duplicated or swapped value fails it. (Rows are sorted, so a
                   row-by-row comparison is not possible; a multiset hash is.)
  3. aggregates:   computed by SQLITE ITSELF (non-null counts, sums, exact min/max, text value
                   counts) against the same computed from the parquet. This is the only check
                   that sees the sqlite -> Python -> Arrow step, which is where the truncation
                   above happens. Check 2 cannot see it.
                   The SQLite queries run in parallel over rowid ranges. The first range has no
                   lower bound and the last none upper, so together they cover EVERY row of
                   the table, including any rowid that the pass-1 chunks (1..max) would miss.
  4. files:        every non-sqlite file is in the tar, and each member's sha256 matches the
                   original. The tar is checked by decompressing it from disk.
"""
import argparse
import hashlib
import io
import json
import multiprocessing
import os
import platform
import shutil
import sqlite3
import sys
import tarfile
import time
from concurrent.futures import ProcessPoolExecutor, as_completed

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.ipc as ipc
import pyarrow.parquet as pq

VERSION = "archive_replicate 1.1 (2026-12-02)"
# 1.1: the SQLite side of check 3 runs as parallel rowid-range queries instead of one query per
#      table. In 1.0, the single query on saplingdetail was the critical path on Derecho, where the
#      run took 907 s against 237 s for the two passes.

ROW_GROUP = 1 << 20            # rows per parquet row group
PARQUET_ZSTD_LEVEL = 3         # level 9 bought only 2-3% for 2.7x the write time
TAR_ZSTD_LEVEL = 9
RU_BUCKET_WIDTH = 1024         # pass 1 spills rows into ru // 1024 buckets
TARGET_PART_ROWS = 16_000_000  # pass 2 merges neighbouring buckets up to about this many rows
LOW_CARDINALITY = 0.05         # float column with distinct/rows below this keeps dictionary encoding
SORT_PRIORITY = ("ru", "rid", "position", "species", "year")
FLOAT_SUM_RTOL = 1e-10         # sqlite total() vs arrow sum differ only by summation order


# ------------------------------------------------------------------------------------------
# helpers
# ------------------------------------------------------------------------------------------
def open_ro(path):
    # immutable=1: the file is never locked or written; safe on a file another process reads.
    return sqlite3.connect(f"file:{path}?mode=ro&immutable=1", uri=True)


def table_columns(con, table):
    return [(r[1], (r[2] or "").upper()) for r in con.execute(f'pragma table_info("{table}")')]


def column_to_arrow(values, declared):
    """Build an Arrow array from sqlite values WITHOUT ever narrowing a value.
    Returns (array, inferred_float) where inferred_float flags an INTEGER-declared column
    that holds decimals in this chunk."""
    if declared == "INTEGER":
        a = pa.array(values)                      # inferred: int64, or double if any decimal
        if pa.types.is_null(a.type):
            a = pa.array(values, type=pa.int64())
        if not (pa.types.is_integer(a.type) or pa.types.is_floating(a.type)):
            raise TypeError(f"INTEGER column holds {a.type}")
        if pa.types.is_integer(a.type):
            a = a.cast(pa.int64())
        return a, pa.types.is_floating(a.type)
    if declared == "REAL":
        return pa.array(values, type=pa.float64()), False   # raises on text; ints convert exactly
    if declared == "TEXT":
        return pa.array(values, type=pa.string()), False    # raises on non-text
    try:                                                    # untyped column (e.g. runinfo)
        return pa.array(values), False
    except (pa.ArrowInvalid, pa.ArrowTypeError):
        return pa.array([None if v is None else str(v) for v in values], type=pa.string()), False


# ---- exact, order-independent row fingerprint ------------------------------------------
_M1 = np.uint64(0xBF58476D1CE4E5B9)
_M2 = np.uint64(0x94D049BB133111EB)
_NULL = np.uint64(0x9E3779B97F4A7C15)
_SEED = np.uint64(0x243F6A8885A308D3)


def _mix(x):
    """splitmix64 finaliser, vectorised; wraps mod 2**64."""
    x = (x ^ (x >> np.uint64(30))) * _M1
    x = (x ^ (x >> np.uint64(27))) * _M2
    return x ^ (x >> np.uint64(31))


def _words(arr):
    """One uint64 per value. Numbers are canonicalised to float64 bits, so the int64 and float64
    copies of a value (a column unified across chunks) hash identically."""
    arr = arr.combine_chunks() if isinstance(arr, pa.ChunkedArray) else arr
    valid = np.asarray(arr.is_valid().to_numpy(zero_copy_only=False), dtype=bool)
    t = arr.type
    if pa.types.is_integer(t) or pa.types.is_floating(t):
        if pa.types.is_integer(t) and len(arr) and arr.null_count < len(arr):
            m = pc.max(pc.abs(arr)).as_py()
            if m is not None and m > 2 ** 53:
                raise ValueError("integer beyond 2**53 cannot be canonicalised to float64")
        v = arr.cast(pa.float64()).fill_null(0.0).to_numpy(zero_copy_only=False)
        w = np.ascontiguousarray(v).view(np.uint64)
    else:
        s = arr.cast(pa.string()) if not pa.types.is_string(t) else arr
        enc = pc.dictionary_encode(s)
        dic = enc.dictionary.to_pylist()
        dh = np.array([int.from_bytes(hashlib.blake2b(x.encode("utf-8"), digest_size=8).digest(), "little")
                       for x in dic] or [0], dtype=np.uint64)
        idx = enc.indices.fill_null(0).to_numpy(zero_copy_only=False).astype(np.int64)
        w = dh[idx]
    return np.where(valid, w, _NULL)


def fingerprint(tbl, columns):
    n = tbl.num_rows
    if n == 0:
        return 0
    h = np.full(n, _SEED, dtype=np.uint64)
    for i, c in enumerate(columns):
        salt = np.uint64((0x9E3779B97F4A7C15 * (i + 1)) % (1 << 64))
        h = _mix(h ^ _mix(_words(tbl[c]) ^ salt))
    return int(np.sum(h, dtype=np.uint64))


def arrow_aggregates(tbl, columns):
    """Mergeable per-part aggregates, numbers compared as float64 / python int."""
    out = {"rows": tbl.num_rows, "cols": {}}
    for c in columns:
        a = tbl[c]
        d = {"nonnull": len(a) - a.null_count}
        if pa.types.is_floating(a.type) or pa.types.is_integer(a.type):
            if pa.types.is_floating(a.type) and a.type != pa.float64():
                a = a.cast(pa.float64())
            mm = pc.min_max(a).as_py()
            d.update(sum=pc.sum(a).as_py(), min=mm["min"], max=mm["max"],
                     float=pa.types.is_floating(a.type))
        elif pa.types.is_string(a.type):
            d["counts"] = {r["values"]: r["counts"] for r in pc.value_counts(a.drop_null()).to_pylist()}
        out["cols"][c] = d
    return out


def merge_aggregates(parts):
    merged = {"rows": 0, "cols": {}}
    for p in parts:
        merged["rows"] += p["rows"]
        for c, d in p["cols"].items():
            m = merged["cols"].setdefault(c, {"nonnull": 0})
            m["nonnull"] += d["nonnull"]
            if "sum" in d:
                if d["sum"] is not None:
                    m["sum"] = (m.get("sum") or 0) + d["sum"]
                for k, f in (("min", min), ("max", max)):
                    if d[k] is not None:
                        m[k] = d[k] if m.get(k) is None else f(m[k], d[k])
                m["float"] = m.get("float", False) or d["float"]
            if "counts" in d:
                cc = m.setdefault("counts", {})
                for k, v in d["counts"].items():
                    cc[k] = cc.get(k, 0) + v
    return merged


# ------------------------------------------------------------------------------------------
# worker tasks (top level so they pickle under spawn on Windows)
# ------------------------------------------------------------------------------------------
def sqlite_ranges(maxrow, chunk):
    """rowid ranges for the SQLite side of check 3: the pass-1 chunk boundaries, but with the
    first range open below and the last open above, so every row of the table is counted
    whatever its rowid. None means unbounded."""
    starts = list(range(1, maxrow + 1, chunk)) or [1]
    return [(None if i == 0 else lo, None if i == len(starts) - 1 else lo + chunk - 1)
            for i, lo in enumerate(starts)]


def _rowid_where(lo, hi):
    conds, params = [], []
    if lo is not None:
        conds.append("rowid >= ?"); params.append(lo)
    if hi is not None:
        conds.append("rowid <= ?"); params.append(hi)
    return conds, params


def task_sqlite_counts(src, table, col, lo=None, hi=None):
    """Value counts of one TEXT column over one rowid range, computed by SQLite."""
    con = open_ro(src)
    conds, params = _rowid_where(lo, hi)
    where = " and ".join(conds + [f'"{col}" is not null'])
    vc = con.execute(f'select "{col}", count(*) from "{table}" where {where} group by 1', params)
    out = {k: v for k, v in vc}
    con.close()
    return table, col, out


def task_sqlite_aggregates(src, table, lo=None, hi=None):
    """Aggregates computed by SQLite itself over one rowid range -- the independent side of
    check 3. Ranges are merged with merge_sqlite_aggregates."""
    con = open_ro(src)
    cols = table_columns(con, table)
    parts, spec = ["count(*)"], []
    for name, decl in cols:
        q = f'"{name}"'
        parts.append(f"count({q})"); spec.append((name, "nonnull"))
        if decl == "INTEGER":
            parts += [f"sum({q})", f"min({q})", f"max({q})"]; spec += [(name, "sum"), (name, "min"), (name, "max")]
        elif decl == "REAL":
            parts += [f"total({q})", f"min({q})", f"max({q})"]; spec += [(name, "sum"), (name, "min"), (name, "max")]
    conds, params = _rowid_where(lo, hi)
    where = f" where {' and '.join(conds)}" if conds else ""
    row = con.execute(f'select {", ".join(parts)} from "{table}"{where}', params).fetchone()
    out = {"rows": row[0], "cols": {name: {} for name, _ in cols}}
    for (name, key), v in zip(spec, row[1:]):
        out["cols"][name][key] = v
    con.close()
    return table, out


def merge_sqlite_aggregates(parts):
    """Combine per-range SQLite aggregates. Integer sums stay exact (python ints); float totals
    differ from a single total() only by summation order, which FLOAT_SUM_RTOL allows for."""
    merged = {"rows": 0, "cols": {}}
    for p in parts:
        merged["rows"] += p["rows"]
        for c, d in p["cols"].items():
            m = merged["cols"].setdefault(c, {})
            for k, v in d.items():
                if k == "nonnull":
                    m[k] = m.get(k, 0) + v
                elif k == "sum":                   # sum() of no rows is NULL; keep None if all are
                    m[k] = v if m.get(k) is None else (m[k] if v is None else m[k] + v)
                elif k in ("min", "max"):
                    f = min if k == "min" else max
                    m[k] = v if m.get(k) is None else (m[k] if v is None else f(m[k], v))
    return merged


def task_pass1(src, table, cols, lo, hi, k, spill_dir, bucket_col):
    """Read one rowid range, convert exactly, fingerprint it, and spill it bucketed by RU."""
    t0 = time.perf_counter()
    con = open_ro(src)
    names = ", ".join(f'"{n}"' for n, _ in cols)
    rows = con.execute(f'select {names} from "{table}" where rowid between ? and ? order by rowid',
                       (lo, hi)).fetchall()
    con.close()
    t_read = time.perf_counter() - t0
    if not rows:
        return dict(table=table, k=k, rows=0, spill=None, buckets={}, t_read=t_read, t_conv=0.0,
                    fp=0, has_float=[], f32_exact={}, distinct={}, types={})
    t0 = time.perf_counter()
    columns = list(zip(*rows)); del rows
    arrays, has_float = [], []
    for (name, decl), vals in zip(cols, columns):
        a, inferred_float = column_to_arrow(vals, decl)
        arrays.append(a)
        if inferred_float:
            has_float.append(name)
    del columns
    tbl = pa.Table.from_arrays(arrays, names=[n for n, _ in cols])
    fp = fingerprint(tbl, [n for n, _ in cols])
    f32_exact, distinct = {}, {}
    for (name, decl) in cols:
        a = tbl[name]
        if pa.types.is_floating(a.type):
            distinct[name] = pc.count_distinct(a).as_py() / max(1, len(a))
            if decl == "REAL":
                back = a.cast(pa.float32(), safe=False).cast(pa.float64())
                f32_exact[name] = bool(pc.all(pc.equal(back, a)).as_py() is not False)

    # spill: rows ordered by RU bucket, one record batch per bucket
    if bucket_col:
        b = tbl[bucket_col].fill_null(-1).to_numpy(zero_copy_only=False).astype(np.int64) // RU_BUCKET_WIDTH
    else:
        b = np.zeros(tbl.num_rows, dtype=np.int64)
    order = np.argsort(b, kind="stable")
    tbl = tbl.take(pa.array(order))
    b = b[order]
    keys, starts, counts = np.unique(b, return_index=True, return_counts=True)
    path = os.path.join(spill_dir, f"{table}__c{k:05d}.arrow")
    buckets, bi = {}, 0
    with pa.OSFile(path, "wb") as f, ipc.new_file(f, tbl.schema,
                                                  options=ipc.IpcWriteOptions(compression="lz4")) as w:
        for key, s, c in zip(keys, starts, counts):
            idxs = []
            for batch in tbl.slice(int(s), int(c)).to_batches():
                w.write_batch(batch); idxs.append(bi); bi += 1
            buckets[int(key)] = (idxs, int(c))
    return dict(table=table, k=k, rows=tbl.num_rows, spill=path, buckets=buckets,
                t_read=t_read, t_conv=time.perf_counter() - t0, fp=fp, has_float=has_float,
                f32_exact=f32_exact, distinct=distinct, types={n: str(tbl[n].type) for n, _ in cols})


def task_pass2(table, part, pieces, schema_json, sort_keys, dict_cols, bss_cols, out_path):
    """Gather one RU range from every spill file, sort it, write one parquet part, then read
    the part back FROM DISK and fingerprint + aggregate it."""
    t0 = time.perf_counter()
    schema = pa.schema([pa.field(n, pa.type_for_alias(t)) for n, t in json.loads(schema_json)])
    tables = []
    for path, idxs in pieces:
        # OSFile, not memory_map: the batches must own their memory once the file is closed
        # (and an open map would also block deleting the spill on Windows).
        with pa.OSFile(path, "rb") as fh:
            r = ipc.open_file(fh)
            bt = pa.Table.from_batches([r.get_batch(i) for i in idxs])
            tables.append(bt.cast(schema))
    tbl = pa.concat_tables(tables) if tables else schema.empty_table()
    del tables
    if sort_keys and tbl.num_rows:
        tbl = tbl.take(pc.sort_indices(tbl, sort_keys=[(k, "ascending") for k in sort_keys]))
    pq.write_table(tbl, out_path, row_group_size=ROW_GROUP, compression="zstd",
                   compression_level=PARQUET_ZSTD_LEVEL,
                   use_dictionary=dict_cols if dict_cols else False,
                   use_byte_stream_split=bss_cols if bss_cols else False)
    n_written = tbl.num_rows
    del tbl
    t_write = time.perf_counter() - t0
    back = pq.read_table(out_path)
    cols = [f.name for f in schema]
    return dict(table=table, part=part, rows=n_written, rows_back=back.num_rows,
                bytes=os.path.getsize(out_path), fp=fingerprint(back, cols),
                aggs=arrow_aggregates(back, cols), t_write=t_write,
                t_verify=time.perf_counter() - t0 - t_write)


# ------------------------------------------------------------------------------------------
# checks
# ------------------------------------------------------------------------------------------
def compare_aggregates(sq, ar):
    bad = []
    if sq["rows"] != ar["rows"]:
        bad.append(f"rows sqlite={sq['rows']} parquet={ar['rows']}")
    for c, s in sq["cols"].items():
        a = ar["cols"].get(c, {})
        if s.get("nonnull") != a.get("nonnull"):
            bad.append(f"{c}.nonnull sqlite={s.get('nonnull')} parquet={a.get('nonnull')}")
        for k in ("min", "max"):
            if k in s and s[k] != a.get(k):                      # exact; 5 == 5.0 is fine
                bad.append(f"{c}.{k} sqlite={s[k]!r} parquet={a.get(k)!r}")
        if "sum" in s:
            vs, va = s["sum"], a.get("sum")
            if isinstance(vs, float) or isinstance(va, float):
                vs, va = float(vs or 0.0), float(va or 0.0)
                if abs(vs - va) > FLOAT_SUM_RTOL * max(1.0, abs(vs)):
                    bad.append(f"{c}.sum sqlite={vs!r} parquet={va!r}")
            elif vs != va:
                bad.append(f"{c}.sum sqlite={vs!r} parquet={va!r}")
        if "counts" in s and s["counts"] != a.get("counts"):
            bad.append(f"{c}.counts differ")
    return bad


def pack_files(rep_dir, skip, out_path):
    """Tar every file under rep_dir except `skip`, zstd it, then verify from disk."""
    records, bio = [], io.BytesIO()
    with tarfile.open(fileobj=bio, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for root, dirs, files in os.walk(rep_dir):
            dirs.sort()
            for fn in sorted(files):
                full = os.path.join(root, fn)
                if os.path.abspath(full) == os.path.abspath(skip):
                    continue
                rel = os.path.relpath(full, rep_dir).replace(os.sep, "/")
                with open(full, "rb") as fh:
                    data = fh.read()
                st = os.stat(full)
                ti = tarfile.TarInfo(rel)
                ti.size, ti.mtime, ti.mode = len(data), int(st.st_mtime), 0o644
                tar.addfile(ti, io.BytesIO(data))
                records.append({"path": rel, "bytes": len(data), "mtime": int(st.st_mtime),
                                "sha256": hashlib.sha256(data).hexdigest()})
    raw = bio.getvalue()
    codec = pa.Codec("zstd", compression_level=TAR_ZSTD_LEVEL)
    comp = codec.compress(raw, asbytes=True)
    with open(out_path, "wb") as fh:
        fh.write(comp)
    # verify from disk
    with open(out_path, "rb") as fh:
        dec = codec.decompress(fh.read(), decompressed_size=len(raw), asbytes=True)
    want = {r["path"]: r["sha256"] for r in records}
    got = {}
    with tarfile.open(fileobj=io.BytesIO(dec), mode="r") as tar:
        for m in tar.getmembers():
            if m.isfile():
                got[m.name] = hashlib.sha256(tar.extractfile(m).read()).hexdigest()
    bad = [] if got == want else [f"tar members differ: {len(set(want) ^ set(got))} names, "
                                  f"{sum(1 for p in want if got.get(p) != want[p])} hashes"]
    return records, len(raw), len(comp), bad


# ------------------------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("rep_dir")
    ap.add_argument("out_dir")
    ap.add_argument("--workers", type=int, default=min(16, os.cpu_count() or 1))
    ap.add_argument("--chunk-rows", type=int, default=4_000_000)
    ap.add_argument("--spill-dir", default=None, help="temporary sort space (default: inside <out_dir>.partial)")
    ap.add_argument("--allow-incomplete", action="store_true", help="archive even without a .complete sentinel")
    ap.add_argument("--target-part-rows", type=int, default=TARGET_PART_ROWS,
                    help="rows per parquet part file (neighbouring RU buckets are merged up to this)")
    args = ap.parse_args()

    rep_dir = os.path.abspath(args.rep_dir)
    out_dir = os.path.abspath(args.out_dir.rstrip("/\\"))
    partial = out_dir + ".partial"
    T = {"start": time.time()}

    # ---- guards ----------------------------------------------------------------------------
    if os.path.exists(os.path.join(out_dir, "manifest.json")):
        with open(os.path.join(out_dir, "manifest.json")) as fh:
            if json.load(fh).get("verified") is True:
                print(f"already archived and verified: {out_dir}")
                return 0
        sys.exit(f"{out_dir} exists but is not verified -- inspect it, do not overwrite blindly")
    if os.path.exists(out_dir):
        sys.exit(f"{out_dir} exists without a manifest -- inspect it, do not overwrite blindly")
    sqlites = [f for f in os.listdir(rep_dir) if f.endswith(".sqlite")]
    if len(sqlites) != 1:
        sys.exit(f"expected exactly one .sqlite in {rep_dir}, found {sqlites}")
    if not os.path.exists(os.path.join(rep_dir, ".complete")) and not args.allow_incomplete:
        sys.exit(f"no .complete sentinel in {rep_dir} (use --allow-incomplete to override)")
    src = os.path.join(rep_dir, sqlites[0])
    try:
        inside = os.path.commonpath([rep_dir, out_dir]) == rep_dir
    except ValueError:                             # different drives on Windows
        inside = False
    if inside:
        sys.exit("out_dir must not be inside rep_dir")
    if os.path.exists(partial):
        assert partial.endswith(".partial")
        shutil.rmtree(partial)                     # our own unfinished output from a previous try
    if args.spill_dir:   # shared spill root: name each replicate's area uniquely
        tag = hashlib.md5(out_dir.encode()).hexdigest()[:10]
        spill = os.path.join(os.path.abspath(args.spill_dir), f"{os.path.basename(out_dir)}_{tag}_spill")
    else:
        spill = os.path.join(partial, "_spill")
    os.makedirs(os.path.join(partial, "tables"))
    os.makedirs(spill, exist_ok=True)

    con = open_ro(src)
    tables = [r[0] for r in con.execute("select name from sqlite_master where type='table' order by name")]
    cols = {t: table_columns(con, t) for t in tables}
    maxrow = {t: con.execute(f'select max(rowid) from "{t}"').fetchone()[0] or 0 for t in tables}
    con.close()
    print(f"{VERSION}\nsource  {src}  ({os.path.getsize(src) / 1e9:.2f} GB, {len(tables)} tables)\n"
          f"output  {out_dir}\nworkers {args.workers}", flush=True)

    bucket_col = {t: next((c for c in ("ru", "rid") if c in dict(cols[t])), None) for t in tables}
    # "spawn" on every platform. It is what Windows uses, where this script was verified. On
    # Linux, Python <= 3.13 defaults to fork, and forking a process that already has threads
    # (numpy's BLAS starts some at import) can deadlock a worker.
    with ProcessPoolExecutor(max_workers=args.workers,
                             mp_context=multiprocessing.get_context("spawn")) as ex:
        # ---- pass 1: read, convert, fingerprint, spill --------------------------------------
        # The independent SQLite aggregates (check 3) are split into the same rowid ranges as
        # pass 1, open-ended at both ends of the table, and submitted interleaved with the
        # pass-1 chunks, so both sides read the same pages close together in time.
        t0 = time.perf_counter()
        agg_futs, cnt_futs, p1 = [], [], []
        for t in tables:
            text_cols = [n for n, d in cols[t] if d == "TEXT"]
            starts = list(range(1, maxrow[t] + 1, args.chunk_rows))
            for k, (lo, hi) in enumerate(sqlite_ranges(maxrow[t], args.chunk_rows)):
                agg_futs.append(ex.submit(task_sqlite_aggregates, src, t, lo, hi))
                cnt_futs += [ex.submit(task_sqlite_counts, src, t, n, lo, hi) for n in text_cols]
                if k < len(starts):                # an empty table has a range but no chunk
                    a = starts[k]
                    p1.append(ex.submit(task_pass1, src, t, cols[t], a,
                                        min(a + args.chunk_rows - 1, maxrow[t]), k, spill, bucket_col[t]))
        r1 = []
        for i, f in enumerate(as_completed(p1), 1):
            r1.append(f.result())
            if i % 25 == 0 or i == len(p1):
                print(f"  pass 1: {i}/{len(p1)} chunks  {time.perf_counter() - t0:6.0f} s", flush=True)
        T["pass1_s"] = time.perf_counter() - t0

        # ---- decide final schema, encodings and parts per table -----------------------------
        plan, p2 = {}, []
        t0 = time.perf_counter()
        os.makedirs(os.path.join(partial, "tables"), exist_ok=True)
        for t in tables:
            rs = sorted((r for r in r1 if r["table"] == t), key=lambda r: r["k"])
            has_float = set().union(*[set(r["has_float"]) for r in rs]) if rs else set()
            fields, f32_cols = [], []
            for name, decl in cols[t]:
                seen = {r["types"][name] for r in rs if r["rows"]}
                if decl == "INTEGER":
                    typ = "double" if name in has_float else "int64"
                elif decl == "REAL":
                    exact = all(r["f32_exact"].get(name, True) for r in rs if r["rows"])
                    typ = "float" if (exact and rs and any(r["rows"] for r in rs)) else "double"
                    if typ == "float":
                        f32_cols.append(name)
                elif decl == "TEXT":
                    typ = "string"
                else:
                    typ = seen.pop() if len(seen) == 1 else "string"
                fields.append((name, typ))
            float_cols = [n for n, ty in fields if ty in ("double", "float")]
            dist = {n: float(np.median([r["distinct"][n] for r in rs if n in r["distinct"]] or [1.0]))
                    for n in float_cols}
            bss = [n for n in float_cols if dist[n] >= LOW_CARDINALITY]
            dct = [n for n, _ in fields if n not in bss]
            keys = [k for k in SORT_PRIORITY if k in dict(cols[t])] if bucket_col[t] else []
            # merge neighbouring RU buckets into parts of about TARGET_PART_ROWS
            bucket_rows = {}
            for r in rs:
                for b, (_, n) in r["buckets"].items():
                    bucket_rows[b] = bucket_rows.get(b, 0) + n
            groups, cur, cur_n = [], [], 0
            for b in sorted(bucket_rows):
                cur.append(b); cur_n += bucket_rows[b]
                if cur_n >= args.target_part_rows:
                    groups.append(cur); cur, cur_n = [], 0
            if cur or not groups:
                groups.append(cur)
            tdir = os.path.join(partial, "tables", t)
            os.makedirs(tdir, exist_ok=True)
            plan[t] = {"schema": fields, "float32": f32_cols, "byte_stream_split": bss,
                       "dictionary": dct, "sort_keys": keys, "distinct_ratio": dist, "parts": len(groups)}
            for pi, g in enumerate(groups):
                pieces = [(r["spill"], [i for b in g if b in r["buckets"] for i in r["buckets"][b][0]])
                          for r in rs if r["spill"]]
                pieces = [(p, ix) for p, ix in pieces if ix]
                p2.append(ex.submit(task_pass2, t, pi, pieces, json.dumps(fields), keys, dct, bss,
                                    os.path.join(tdir, f"part-{pi:04d}.parquet")))

        # ---- pass 2: sort, write, read back ------------------------------------------------
        r2 = []
        for i, f in enumerate(as_completed(p2), 1):
            r2.append(f.result())
            if i % 10 == 0 or i == len(p2):
                print(f"  pass 2: {i}/{len(p2)} parts   {time.perf_counter() - t0:6.0f} s", flush=True)
        T["pass2_s"] = time.perf_counter() - t0

        t0 = time.perf_counter()
        by_table = {}
        for f in agg_futs:
            t, part = f.result()
            by_table.setdefault(t, []).append(part)
        sq_aggs = {t: merge_sqlite_aggregates(ps) for t, ps in by_table.items()}
        for f in cnt_futs:
            t, n, counts = f.result()
            cc = sq_aggs[t]["cols"][n].setdefault("counts", {})
            for key, v in counts.items():
                cc[key] = cc.get(key, 0) + v
        T["sqlite_aggregates_wait_s"] = time.perf_counter() - t0

    # ---- checks --------------------------------------------------------------------------
    problems, report = [], {}
    for t in tables:
        rs = [r for r in r1 if r["table"] == t]
        ps = sorted((r for r in r2 if r["table"] == t), key=lambda r: r["part"])
        rows_read = sum(r["rows"] for r in rs)
        rows_pq = sum(p["rows_back"] for p in ps)
        fp_src = sum(r["fp"] for r in rs) % (1 << 64)
        fp_pq = sum(p["fp"] for p in ps) % (1 << 64)
        pq_aggs = merge_aggregates([p["aggs"] for p in ps])
        bad = []
        if not (sq_aggs[t]["rows"] == rows_read == rows_pq):
            bad.append(f"row counts sqlite={sq_aggs[t]['rows']} read={rows_read} parquet={rows_pq}")
        if fp_src != fp_pq:
            bad.append(f"fingerprint read={fp_src:016x} parquet={fp_pq:016x}")
        bad += compare_aggregates(sq_aggs[t], pq_aggs)
        problems += [f"{t}: {b}" for b in bad]
        report[t] = dict(plan[t], rows=rows_pq, bytes=sum(p["bytes"] for p in ps),
                         fingerprint=f"{fp_pq:016x}", fingerprint_matches=fp_src == fp_pq,
                         aggregates_match=not compare_aggregates(sq_aggs[t], pq_aggs),
                         sqlite_aggregates=sq_aggs[t], problems=bad,
                         part_files=[{"file": f"part-{p['part']:04d}.parquet", "rows": p["rows_back"],
                                      "bytes": p["bytes"]} for p in ps])
        state = "OK" if not bad else "FAIL"
        print(f"  {t:15s} rows {rows_pq:>12,}  {report[t]['bytes'] / 1e9:7.3f} GB  parts {len(ps):3d}  "
              f"fingerprint {'match' if fp_src == fp_pq else 'MISMATCH'}  "
              f"aggregates {'match' if report[t]['aggregates_match'] else 'MISMATCH'}  {state}", flush=True)
        for b in bad[:5]:
            print(f"      {b}")

    t0 = time.perf_counter()
    files, tar_raw, tar_comp, tar_bad = pack_files(rep_dir, src, os.path.join(partial, "files.tar.zst"))
    T["files_s"] = time.perf_counter() - t0
    problems += tar_bad
    print(f"  files.tar.zst   {len(files)} files, {tar_raw / 1e6:.1f} MB -> {tar_comp / 1e6:.1f} MB  "
          f"{'OK' if not tar_bad else 'FAIL ' + '; '.join(tar_bad)}", flush=True)

    t0 = time.perf_counter()
    shutil.rmtree(spill, ignore_errors=True)
    T["cleanup_s"] = time.perf_counter() - t0
    T["total_s"] = time.time() - T.pop("start")
    tables_bytes = sum(v["bytes"] for v in report.values())
    manifest = {
        "verified": not problems,
        "problems": problems,
        "converter": VERSION,
        "created": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "host": platform.node(), "python": platform.python_version(),
        "pyarrow": pa.__version__, "numpy": np.__version__,
        "source": {"rep_dir": rep_dir, "sqlite": os.path.basename(src),
                   "sqlite_bytes": os.path.getsize(src), "sqlite_mtime": int(os.path.getmtime(src))},
        "archive_bytes": {"tables": tables_bytes, "files_tar_zst": tar_comp, "total": tables_bytes + tar_comp},
        "settings": {"parquet_zstd_level": PARQUET_ZSTD_LEVEL, "row_group": ROW_GROUP,
                     "ru_bucket_width": RU_BUCKET_WIDTH, "target_part_rows": args.target_part_rows,
                     "low_cardinality": LOW_CARDINALITY, "tar_zstd_level": TAR_ZSTD_LEVEL,
                     "workers": args.workers, "chunk_rows": args.chunk_rows},
        "timings_s": T,
        "tables": report,
        "files": {"archive": "files.tar.zst", "tar_bytes": tar_raw, "count": len(files), "list": files},
    }
    with open(os.path.join(partial, "manifest.json"), "w") as fh:
        json.dump(manifest, fh, indent=1, default=str)

    src_b = os.path.getsize(src)
    print(f"\narchive {(tables_bytes + tar_comp) / 1e9:.3f} GB  (sqlite {src_b / 1e9:.2f} GB -> "
          f"{src_b / max(1, tables_bytes):.2f}x)   pass1 {T['pass1_s']:.0f}s  pass2 {T['pass2_s']:.0f}s  "
          f"sqlite-check wait {T['sqlite_aggregates_wait_s']:.0f}s  files {T['files_s']:.0f}s  "
          f"cleanup {T['cleanup_s']:.0f}s  total {T['total_s']:.0f}s")
    if problems:
        print(f"\nNOT VERIFIED -- {len(problems)} problem(s); left in {partial} for inspection")
        return 1
    os.rename(partial, out_dir)
    print(f"VERIFIED -> {out_dir}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
