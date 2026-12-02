"""
Lossless encoding experiments on a saplingdetail sample (every 50th RU, all years).
  python -I sapling_encoding_test.py <sqlite> <out_dir>
Every variant is read back and compared to the original sample (as float64), so a variant
only counts if it is exact.
"""
import os
import sqlite3
import sys
import time

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.feather as feather
import pyarrow.parquet as pq

src, out = sys.argv[1], sys.argv[2]
os.makedirs(out, exist_ok=True)
cache = os.path.join(out, "sapling_sample.arrow")

names = ["year", "ru", "rid", "species", "position", "n_represented", "dbh", "height", "age"]
types = [pa.int64(), pa.int64(), pa.int64(), pa.string(), pa.int64(),
         pa.float64(), pa.float64(), pa.float64(), pa.int64()]

if os.path.exists(cache):
    base = feather.read_table(cache)
else:
    t0 = time.perf_counter()
    con = sqlite3.connect(f"file:{src}?mode=ro&immutable=1", uri=True)
    rows = con.execute("select year, ru, rid, species, position, n_represented, dbh, height, age "
                       "from saplingdetail where ru % 50 = 0 order by rowid").fetchall()
    cols = list(zip(*rows)); del rows
    base = pa.table([pa.array(c, type=t) for c, t in zip(cols, types)], names=names)
    feather.write_feather(base, cache, compression="uncompressed")
    print(f"sample extracted: {base.num_rows:,} rows in {time.perf_counter() - t0:.0f} s")
N = base.num_rows
print(f"sample rows: {N:,}  years {pc.min(base['year']).as_py()}-{pc.max(base['year']).as_py()}  "
      f"RUs {pc.count_distinct(base['ru']).as_py()}")

# ---- is dbh an exact function of height and species? -------------------------------
hd = pc.multiply(pc.divide(base["height"], base["dbh"]), 100.0)
sp = base["species"]
print("\nhd = 100*height/dbh by species (min, max, distinct after rounding to 1e-9):")
hd_by_sp = {}
for s in pc.unique(sp).to_pylist():
    m = pc.equal(sp, s)
    h = pc.filter(hd, m)
    r = pc.round(h, 9)
    hd_by_sp[s] = round(pc.mode(r).to_pylist()[0]["mode"], 9)
    print(f"  {s}: n={len(h):>10,}  min {pc.min(h).as_py():.9f}  max {pc.max(h).as_py():.9f}  "
          f"distinct {pc.count_distinct(r).as_py()}  mode {hd_by_sp[s]}")
height = base["height"]
hd_arr = pa.array([hd_by_sp[s] for s in sp.to_pylist()], pa.float64())
cands = {
    "height/hd*100": pc.multiply(pc.divide(height, hd_arr), 100.0),
    "height*100/hd": pc.divide(pc.multiply(height, 100.0), hd_arr),
    "100*(height/hd) via f32 hd": pc.multiply(pc.divide(height, hd_arr.cast(pa.float32()).cast(pa.float64())), 100.0),
}
print("exact reconstruction of dbh (bit-identical share):")
for k, v in cands.items():
    print(f"  {k:28s} {100 * pc.sum(pc.equal(v, base['dbh'])).as_py() / N:8.4f}%")

# ---- encodings -----------------------------------------------------------------------
def write(tbl, name, **opts):
    fn = os.path.join(out, f"exp_{name}.parquet")
    t0 = time.perf_counter()
    pq.write_table(tbl, fn, row_group_size=1 << 20, compression="zstd", **opts)
    dt = time.perf_counter() - t0
    back = pq.read_table(fn)
    # exactness: cast any float32 back to float64 and compare with the original sample
    cols = []
    for f in back.schema:
        c = back[f.name]
        if pa.types.is_floating(f.type) and f.type != pa.float64():
            c = c.cast(pa.float64())
        if pa.types.is_integer(f.type) and f.type != pa.int64():
            c = c.cast(pa.int64())
        cols.append(c)
    back64 = pa.table(cols, names=back.schema.names)
    ref = tbl_ref.select(back64.schema.names)
    exact = back64.equals(ref)
    md = pq.ParquetFile(fn).metadata
    colb = {}
    for g in range(md.num_row_groups):
        rg = md.row_group(g)
        for c in range(rg.num_columns):
            cc = rg.column(c)
            colb[cc.path_in_schema] = colb.get(cc.path_in_schema, 0) + cc.total_compressed_size
    size = os.path.getsize(fn)
    return name, size, dt, exact, colb

tbl_ref = base
results = []
non = ["year", "ru", "rid", "species", "position", "n_represented", "age"]

# A: what the full run did (zstd 3, defaults)
results.append(write(base, "A_default_z3", compression_level=3))
# B: height stored as float32 (exact per the probe), otherwise default
b = base.set_column(names.index("height"), "height", base["height"].cast(pa.float32()))
results.append(write(b, "B_h32_z3", compression_level=3))
# C: B + byte-stream-split on dbh/height only (dictionary kept for the rest)
results.append(write(b, "C_h32_bss_z3", compression_level=3,
                     use_dictionary=non, use_byte_stream_split=["dbh", "height"]))
# D: C + delta encoding for position and age
results.append(write(b, "D_h32_bss_delta_z3", compression_level=3,
                     use_dictionary=["year", "ru", "rid", "species", "n_represented"],
                     column_encoding={"dbh": "BYTE_STREAM_SPLIT", "height": "BYTE_STREAM_SPLIT",
                                      "position": "DELTA_BINARY_PACKED", "age": "DELTA_BINARY_PACKED"}))
# E: C, but rows sorted so each cohort's years sit together (ru, position, species, year)
idx = pc.sort_indices(b, sort_keys=[("ru", "ascending"), ("position", "ascending"),
                                    ("species", "ascending"), ("year", "ascending")])
e = b.take(idx)
tbl_ref = base.take(idx)
results.append(write(e, "E_sorted_h32_bss_z3", compression_level=3,
                     use_dictionary=non, use_byte_stream_split=["dbh", "height"]))
results.append(write(e, "E2_sorted_h32_default_z3", compression_level=3))
results.append(write(e, "E3_sorted_h32_bss_z9", compression_level=9,
                     use_dictionary=non, use_byte_stream_split=["dbh", "height"]))
tbl_ref = base

print(f"\n{'variant':28s} {'MB':>8s} {'B/row':>6s} {'vs A':>6s} {'write s':>7s} exact   dbh  height  posn  n_rep   age (bits/row)")
a_size = results[0][1]
for name, size, dt, exact, colb in results:
    bits = lambda c: 8 * colb.get(c, 0) / N
    print(f"{name:28s} {size / 1e6:8.1f} {size / N:6.2f} {size / a_size:6.2f} {dt:7.1f} {str(exact):5s} "
          f"{bits('dbh'):5.1f} {bits('height'):6.1f} {bits('position'):5.1f} {bits('n_represented'):5.1f} {bits('age'):5.1f}")
