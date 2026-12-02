"""
stand / carbon / water: types taken from what is STORED (not the declared type), then
current order vs sorted by (rid, [species], year), byte-stream-split on floats.
Every variant is read back and compared exactly. Also reports float32-exact columns.
  python -I small_tables_test.py <sqlite> <out_dir>
"""
import os
import sqlite3
import sys
import time

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

src, out = sys.argv[1], sys.argv[2]
os.makedirs(out, exist_ok=True)
con = sqlite3.connect(f"file:{src}?mode=ro&immutable=1", uri=True)
TYPE_MAP = {"INTEGER": pa.int64(), "REAL": pa.float64(), "TEXT": pa.string()}

for t in ["stand", "carbon", "water"]:
    info = [(c[1], (c[2] or "").upper()) for c in con.execute(f'pragma table_info("{t}")')]
    # declared INTEGER but holding any REAL value -> float64
    ints = [n for n, d in info if d == "INTEGER"]
    q = ", ".join(f"sum(typeof(\"{n}\")='real')" for n in ints)
    real_in_int = {n for n, k in zip(ints, con.execute(f'select {q} from "{t}"').fetchone()) if k}
    schema = pa.schema([pa.field(n, pa.float64() if n in real_in_int else TYPE_MAP.get(d, pa.string()))
                        for n, d in info])
    t0 = time.perf_counter()
    rows = con.execute(f'select * from "{t}" order by rowid').fetchall()
    cols = list(zip(*rows)); del rows
    tbl = pa.table([pa.array(c, type=f.type) for c, f in zip(cols, schema)], schema=schema)
    del cols
    N = tbl.num_rows
    floats = [f.name for f in schema if pa.types.is_floating(f.type)]
    nonf = [f.name for f in schema if not pa.types.is_floating(f.type)]
    f32 = [n for n in floats if pc.all(pc.equal(tbl[n].cast(pa.float32(), safe=False).cast(pa.float64()),
                                                   tbl[n])).as_py()]
    print(f"\n{t}: {N:,} rows, read {time.perf_counter() - t0:.0f}s; INTEGER-declared holding REAL: "
          f"{sorted(real_in_int) or 'none'}; float32-exact columns: {f32 or 'none'}")

    keys = [("rid", "ascending")] + ([("species", "ascending")] if "species" in tbl.column_names else []) \
           + [("year", "ascending")]
    idx = pc.sort_indices(tbl, sort_keys=keys)
    srt = tbl.take(idx)

    def as_f32(x):
        for n in f32:
            x = x.set_column(x.column_names.index(n), n, x[n].cast(pa.float32()))
        return x

    variants = [
        ("orig_default_z3", tbl, tbl, dict(compression_level=3)),
        ("orig_bss_z3", tbl, tbl, dict(compression_level=3, use_dictionary=nonf, use_byte_stream_split=floats)),
        ("sorted_default_z3", srt, srt, dict(compression_level=3)),
        ("sorted_bss_z3", srt, srt, dict(compression_level=3, use_dictionary=nonf, use_byte_stream_split=floats)),
        ("sorted_bss_f32_z3", as_f32(srt), srt, dict(compression_level=3, use_dictionary=nonf,
                                                    use_byte_stream_split=floats)),
        ("sorted_bss_z9", srt, srt, dict(compression_level=9, use_dictionary=nonf, use_byte_stream_split=floats)),
    ]
    base = None
    for name, data, ref, opts in variants:
        fn = os.path.join(out, f"{t}_{name}.parquet")
        pq.write_table(data, fn, row_group_size=1 << 20, compression="zstd", **opts)
        back = pq.read_table(fn)
        back = pa.table([back[c].cast(ref.schema.field(c).type) for c in ref.column_names], schema=ref.schema)
        exact = back.equals(ref)
        size = os.path.getsize(fn)
        base = base or size
        print(f"  {name:20s} {size / 1e6:8.1f} MB  {size / N:6.1f} B/row  vs orig_default {size / base:5.2f}  exact {exact}")
        os.remove(fn)
