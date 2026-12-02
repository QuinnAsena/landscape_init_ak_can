"""
Can area_dom's derived columns be recomputed BIT-EXACTLY from the 8 stored per-species columns,
using the same operations in the same order as process_area_dom.R (lines 99-152)? If yes, they
can be left out of the archive losslessly. Also reports the archive size with and without them.
  python -I derived_test.py <out_dir> <area_dom parquet> [...]
"""
import os
import sys

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

SP = ["Pima", "Pigl", "Potr", "Bene"]
DERIVED = ["total.density.ad.sap", "total.ba.ad.sap"] + [f"IV.ad.sap_{s}" for s in SP] + ["sp.dom"]
out = sys.argv[1]
os.makedirs(out, exist_ok=True)


def f64(t, c):
    return np.asarray(t[c].combine_chunks().to_numpy(zero_copy_only=False), dtype=np.float64)


def bits_equal(a, b):
    return np.array_equal(a.view(np.uint64), b.view(np.uint64))


def write_best(tbl, fn):
    """The lossless layout measured earlier: sort ru,year; whole-number doubles -> int32;
    byte-stream-split on high-cardinality floats, dictionary on the rest; zstd 19."""
    cols = []
    for f in tbl.schema:
        c = tbl[f.name]
        if pa.types.is_floating(f.type):
            v = c.drop_null()
            if len(v) and pc.all(pc.equal(pc.floor(v), v)).as_py() and pc.max(pc.abs(v)).as_py() < 2**31:
                c = c.cast(pa.int32())
        cols.append(c)
    t = pa.table(cols, names=tbl.column_names)
    t = t.take(pc.sort_indices(t, sort_keys=[("ru", "ascending"), ("year", "ascending")]))
    floats = [f.name for f in t.schema if pa.types.is_floating(f.type)]
    bss = [c for c in floats if pc.count_distinct(t[c]).as_py() / max(1, len(t)) >= 0.05]
    pq.write_table(t, fn, compression="zstd", compression_level=19, row_group_size=1 << 20,
                   use_dictionary=[c for c in t.column_names if c not in bss],
                   use_byte_stream_split=bss or False)
    return os.path.getsize(fn)


for src in sys.argv[2:]:
    t = pq.read_table(src)
    nulls = {c: t[c].null_count for c in t.column_names if t[c].null_count}
    cnt = {s: f64(t, f"count.total.ad.sap_{s}") for s in SP}
    ba = {s: f64(t, f"ba.total.ad.sap_{s}") for s in SP}
    # process_area_dom.R: Potr + Pima + Bene + Pigl, evaluated left to right
    td = ((cnt["Potr"] + cnt["Pima"]) + cnt["Bene"]) + cnt["Pigl"]
    tb = ((ba["Potr"] + ba["Pima"]) + ba["Bene"]) + ba["Pigl"]
    ok = {"total.density.ad.sap": bits_equal(td, f64(t, "total.density.ad.sap")),
          "total.ba.ad.sap": bits_equal(tb, f64(t, "total.ba.ad.sap"))}
    live = (td != 0) & (tb != 0)
    iv = {}
    with np.errstate(divide="ignore", invalid="ignore"):
        for s in SP:
            iv[s] = np.where(live, (cnt[s] / td) + (ba[s] / tb), 0.0)
            ok[f"IV.ad.sap_{s}"] = bits_equal(iv[s], f64(t, f"IV.ad.sap_{s}"))
    P, G, T, B = iv["Pima"], iv["Pigl"], iv["Potr"], iv["Bene"]
    allbelow = (P < 1) & (G < 1) & (T < 1) & (B < 1)
    dom = np.select([P > 1, T > 1, G > 1, B > 1, allbelow & ((P + G) > 1), allbelow & ((B + T) > 1)],
                    ["Pima", "Potr", "Pigl", "Bene", "Mixed.spruce", "Mixed.deciduous"], "Not forested")
    stored = t["sp.dom"].combine_chunks()
    if pa.types.is_dictionary(stored.type):
        stored = stored.cast(stored.type.value_type)
    ok["sp.dom"] = np.array_equal(dom.astype(object), np.asarray(stored.to_pylist(), dtype=object))

    full = write_best(t, os.path.join(out, "full.parquet"))
    slim = write_best(t.drop_columns(DERIVED), os.path.join(out, "slim.parquet"))
    for f in ("full.parquet", "slim.parquet"):
        os.remove(os.path.join(out, f))
    orig = os.path.getsize(src)
    print(f"\n{os.path.basename(os.path.dirname(os.path.dirname(src)))}/{os.path.basename(src)}  "
          f"{t.num_rows:,} rows  nulls: {nulls or 'none'}")
    print("  recomputed bit-exactly: " + ", ".join(f"{k} {'YES' if v else 'NO'}" for k, v in ok.items()))
    print(f"  original {orig / 1e6:.1f} MB | best lossless, all columns {full / 1e6:.1f} MB ({orig / full:.2f}x) "
          f"| without the 7 derived {slim / 1e6:.1f} MB ({orig / slim:.2f}x)")
