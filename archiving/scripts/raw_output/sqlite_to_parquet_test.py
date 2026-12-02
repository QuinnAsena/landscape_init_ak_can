"""
Approach 2 test: convert every table of one iLand output sqlite to parquet, several ways,
and prove the conversion is lossless.

  python -I sqlite_to_parquet_test.py <sqlite> <out_dir> [workers] [chunk_rows]

Reads the sqlite ONCE, in rowid-range chunks across worker processes. Each chunk is written
under every config in CONFIGS, so the configs are compared on identical data.

Verification, two independent layers:
  1. per chunk   -- each parquet file is read back and must .equals() the Arrow table built
                    from sqlite (exact, value by value, including nulls and types).
  2. per table   -- aggregates computed by SQLITE itself (count, integer sums, float totals,
                    text value counts, null counts) must match the same aggregates computed
                    from the parquet. This catches anything lost between sqlite and Arrow,
                    which layer 1 cannot see.
"""
import json
import os
import sqlite3
import sys
import time
from concurrent.futures import ProcessPoolExecutor, as_completed

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

ROW_GROUP = 1 << 20  # 1,048,576 rows

TYPE_MAP = {"INTEGER": pa.int64(), "REAL": pa.float64(), "TEXT": pa.string()}


def configs_for(schema):
    floats = [f.name for f in schema if pa.types.is_floating(f.type)]
    non_floats = [f.name for f in schema if not pa.types.is_floating(f.type)]
    return {
        "zstd3": dict(compression="zstd", compression_level=3),
        "zstd9": dict(compression="zstd", compression_level=9),
        # BYTE_STREAM_SPLIT regroups the 8 bytes of each double so the exponent/high bytes sit
        # together -- usually a large win for float columns. Arrow prefers dictionary encoding
        # when both are enabled, so dictionary is switched OFF for the float columns only.
        "zstd9_bss": dict(compression="zstd", compression_level=9,
                          use_dictionary=non_floats if non_floats else False,
                          use_byte_stream_split=floats if floats else False),
    }


def open_ro(path):
    return sqlite3.connect(f"file:{path}?mode=ro&immutable=1", uri=True)


def table_schema(con, table):
    fields = []
    for _, name, decl, *_ in con.execute(f'pragma table_info("{table}")'):
        fields.append(pa.field(name, TYPE_MAP.get((decl or "").upper(), None) or pa.string()))
    return pa.schema(fields)


def untyped_cols(con, table):
    return [name for _, name, decl, *_ in con.execute(f'pragma table_info("{table}")')
            if (decl or "").upper() not in TYPE_MAP]


def work_chunk(args):
    src, table, lo, hi, out_dir, k = args
    con = open_ro(src)
    schema = table_schema(con, table)
    untyped = set(untyped_cols(con, table))
    cols = ", ".join(f'"{f.name}"' for f in schema)
    t0 = time.perf_counter()
    rows = con.execute(f'select {cols} from "{table}" where rowid between ? and ? order by rowid',
                       (lo, hi)).fetchall()
    con.close()
    t_read = time.perf_counter() - t0
    if not rows:
        return dict(table=table, k=k, n=0, t_read=t_read, t_write={}, bytes={}, ok=True)

    t0 = time.perf_counter()
    columns = list(zip(*rows))
    del rows
    arrays = []
    for f, col in zip(schema, columns):
        if f.name in untyped:
            col = [None if v is None else str(v) for v in col]
        arrays.append(pa.array(col, type=f.type))  # raises on any value that does not fit the type
    del columns
    tbl = pa.Table.from_arrays(arrays, schema=schema)
    t_arrow = time.perf_counter() - t0

    t_write, nbytes, ok = {}, {}, True
    for cfg, opts in configs_for(schema).items():
        d = os.path.join(out_dir, cfg, table)
        os.makedirs(d, exist_ok=True)
        fn = os.path.join(d, f"part-{k:05d}.parquet")
        t0 = time.perf_counter()
        pq.write_table(tbl, fn, row_group_size=ROW_GROUP, **opts)
        t_write[cfg] = time.perf_counter() - t0
        nbytes[cfg] = os.path.getsize(fn)
        back = pq.read_table(fn)
        if not back.equals(tbl):
            ok = False
    return dict(table=table, k=k, n=tbl.num_rows, t_read=t_read, t_arrow=t_arrow,
                t_write=t_write, bytes=nbytes, ok=ok)


def sqlite_aggregates(con, table, schema):
    parts = ["count(*)"]
    for f in schema:
        q = f'"{f.name}"'
        parts.append(f"count({q})")  # non-null count
        if pa.types.is_integer(f.type):
            parts += [f"sum({q})", f"min({q})", f"max({q})"]
        elif pa.types.is_floating(f.type):
            parts += [f"total({q})", f"min({q})", f"max({q})"]
    row = con.execute(f'select {", ".join(parts)} from "{table}"').fetchone()
    agg = {"rows": row[0]}
    i = 1
    for f in schema:
        agg[f"{f.name}.nonnull"] = row[i]; i += 1
        if pa.types.is_integer(f.type) or pa.types.is_floating(f.type):
            agg[f"{f.name}.sum"] = row[i]
            agg[f"{f.name}.min"] = ("exact", row[i + 1])
            agg[f"{f.name}.max"] = ("exact", row[i + 2]); i += 3
        elif pa.types.is_string(f.type):
            vc = con.execute(f'select cast("{f.name}" as text), count(*) from "{table}" '
                             f'where "{f.name}" is not null group by 1').fetchall()
            agg[f"{f.name}.counts"] = {str(k): v for k, v in vc}
    return agg


def parquet_aggregates(path_dir, schema):
    # One column at a time: saplingdetail is ~670M rows, and reading all 9 columns at once
    # would hold ~50 GB in memory.
    ds = pq.ParquetDataset(path_dir)
    agg = {"rows": sum(pq.ParquetFile(p).metadata.num_rows for p in ds.files)}
    for f in schema:
        col = ds.read(columns=[f.name]).column(f.name)
        agg[f"{f.name}.nonnull"] = len(col) - col.null_count
        if pa.types.is_integer(f.type) or pa.types.is_floating(f.type):
            s = pc.sum(col).as_py()
            agg[f"{f.name}.sum"] = (0.0 if s is None else s) if pa.types.is_floating(f.type) else s
            mm = pc.min_max(col).as_py()
            agg[f"{f.name}.min"] = ("exact", mm["min"])
            agg[f"{f.name}.max"] = ("exact", mm["max"])
        elif pa.types.is_string(f.type):
            vc = pc.value_counts(col.drop_null()).to_pylist()
            agg[f"{f.name}.counts"] = {d["values"]: d["counts"] for d in vc}
    return agg


def compare(a, b):
    bad = []
    for key, va in a.items():
        vb = b.get(key)
        if isinstance(va, float) or isinstance(vb, float):
            va, vb = float(va or 0), float(vb or 0)
            tol = 1e-12 * max(1.0, abs(va))  # float totals differ only in summation order
            if abs(va - vb) > tol:
                bad.append(f"{key}: sqlite={va!r} parquet={vb!r}")
        elif va != vb:
            bad.append(f"{key}: sqlite={va!r} parquet={vb!r}")
    return bad


def main():
    src, out_dir = sys.argv[1], sys.argv[2]
    workers = int(sys.argv[3]) if len(sys.argv) > 3 else 16
    chunk = int(sys.argv[4]) if len(sys.argv) > 4 else 4_000_000
    only = sys.argv[5].split(",") if len(sys.argv) > 5 else None
    os.makedirs(out_dir, exist_ok=True)
    con = open_ro(src)
    tables = [r[0] for r in con.execute("select name from sqlite_master where type='table' order by name")]
    if only:
        tables = [t for t in tables if t in only]

    jobs = []
    for t in tables:
        mx = con.execute(f'select max(rowid) from "{t}"').fetchone()[0] or 0
        for k, lo in enumerate(range(1, mx + 1, chunk)):
            jobs.append((src, t, lo, min(lo + chunk - 1, mx), out_dir, k))
    print(f"{len(tables)} tables, {len(jobs)} chunks of <= {chunk:,} rows, {workers} workers", flush=True)

    t_wall = time.perf_counter()
    results = []
    with ProcessPoolExecutor(max_workers=workers) as ex:
        futs = [ex.submit(work_chunk, j) for j in jobs]
        for i, f in enumerate(as_completed(futs), 1):
            results.append(f.result())
            if i % 20 == 0 or i == len(futs):
                print(f"  {i}/{len(futs)} chunks  {time.perf_counter() - t_wall:7.0f} s", flush=True)
    t_conv = time.perf_counter() - t_wall

    report = {"source": src, "source_bytes": os.path.getsize(src), "wall_convert_s": t_conv,
              "workers": workers, "chunk_rows": chunk, "tables": {}}
    print("\n--- verification layer 1 (per-chunk read-back) ---")
    print("all chunks equal:", all(r["ok"] for r in results))

    print("\n--- verification layer 2 (sqlite aggregates vs parquet aggregates) ---")
    for t in tables:
        rs = [r for r in results if r["table"] == t]
        schema = table_schema(con, t)
        t0 = time.perf_counter()
        a_sql = sqlite_aggregates(con, t, schema)
        tinfo = {"rows": sum(r["n"] for r in rs),
                 "read_s": sum(r["t_read"] for r in rs),
                 "arrow_s": sum(r.get("t_arrow", 0) for r in rs),
                 "configs": {}}
        for cfg in configs_for(schema):
            d = os.path.join(out_dir, cfg, t)
            a_pq = parquet_aggregates(d, schema)
            bad = compare(a_sql, a_pq)
            tinfo["configs"][cfg] = {"bytes": sum(r["bytes"].get(cfg, 0) for r in rs),
                                     "write_s": sum(r["t_write"].get(cfg, 0) for r in rs),
                                     "aggregates_match": not bad, "mismatches": bad[:10]}
            print(f"  {t:15s} {cfg:10s} rows={a_pq['rows']:>11,}  "
                  f"{'MATCH' if not bad else 'MISMATCH ' + '; '.join(bad[:3])}", flush=True)
        # per-column compressed bytes for the best config, from parquet metadata
        best = min(tinfo["configs"], key=lambda c: tinfo["configs"][c]["bytes"])
        colbytes = {}
        for fn in sorted(os.listdir(os.path.join(out_dir, best, t))):
            md = pq.ParquetFile(os.path.join(out_dir, best, t, fn)).metadata
            for g in range(md.num_row_groups):
                rg = md.row_group(g)
                for c in range(rg.num_columns):
                    cc = rg.column(c)
                    colbytes[cc.path_in_schema] = colbytes.get(cc.path_in_schema, 0) + cc.total_compressed_size
        tinfo["best_config"] = best
        tinfo["column_bytes_best"] = colbytes
        report["tables"][t] = tinfo
    con.close()

    with open(os.path.join(out_dir, "approach2_report.json"), "w") as fh:
        json.dump(report, fh, indent=1)

    src_b = report["source_bytes"]
    print(f"\n--- sizes (source {src_b / 1e9:.2f} GB, convert wall {t_conv:.0f} s with {workers} workers) ---")
    cfgs = list(configs_for(table_schema(open_ro(src), tables[0])).keys())
    for cfg in cfgs:
        tot = sum(v["configs"][cfg]["bytes"] for v in report["tables"].values())
        wr = sum(v["configs"][cfg]["write_s"] for v in report["tables"].values())
        print(f"  {cfg:10s} {tot / 1e9:8.3f} GB   ratio {src_b / tot:6.1f}x   write CPU-s {wr:8.0f}")
    for t, v in report["tables"].items():
        print(f"  {t:15s} rows {v['rows']:>12,}  " +
              "  ".join(f"{c} {v['configs'][c]['bytes'] / 1e9:7.3f} GB" for c in cfgs))


if __name__ == "__main__":
    main()
