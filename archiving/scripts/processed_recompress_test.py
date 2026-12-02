"""
How small can the processed parquet get? Rewrite sample files several ways, read each back and
compare BIT FOR BIT with the original (null masks + raw value bits), so only exact variants count.
  python -I processed_recompress_test.py <out_dir> <file> [<file> ...]
"""
import os
import sys

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

out = sys.argv[1]
os.makedirs(out, exist_ok=True)


def same(a, b):
    """Exact equality of two columns: same null mask, same value bits (NaN-safe)."""
    a, b = a.combine_chunks() if hasattr(a, "combine_chunks") else a, \
           b.combine_chunks() if hasattr(b, "combine_chunks") else b
    if pa.types.is_dictionary(a.type):
        a = a.cast(a.type.value_type)
    if pa.types.is_dictionary(b.type):
        b = b.cast(b.type.value_type)
    if len(a) != len(b) or a.null_count != b.null_count:
        return False
    if not np.array_equal(np.asarray(a.is_valid()), np.asarray(b.is_valid())):
        return False
    if pa.types.is_floating(a.type) or pa.types.is_integer(a.type):
        av = np.asarray(a.cast(pa.float64()).fill_null(0).to_numpy(zero_copy_only=False))
        bv = np.asarray(b.cast(pa.float64()).fill_null(0).to_numpy(zero_copy_only=False))
        return np.array_equal(av.view(np.uint64), bv.view(np.uint64))
    return a.fill_null("").equals(b.fill_null(""))


def exact(ref, back):
    return all(same(ref[c], back[c]) for c in ref.column_names)


for src in sys.argv[2:]:
    ref = pq.read_table(src)
    n = ref.num_rows
    orig = os.path.getsize(src)
    print(f"\n{src}\n  {n:,} rows, original {orig / 1e6:.1f} MB")

    # --- per-column facts ---------------------------------------------------------------
    narrowed, f32ok, card = [], [], {}
    cols = []
    for f in ref.schema:
        c = ref[f.name]
        if pa.types.is_floating(f.type):
            v = c.drop_null()
            card[f.name] = pc.count_distinct(v).as_py() / max(1, len(v))
            integral = len(v) == 0 or pc.all(pc.equal(pc.floor(v), v)).as_py()
            if integral and len(v) and pc.min(v).as_py() >= -2**31 and pc.max(v).as_py() < 2**31:
                narrowed.append(f.name)
                c = c.cast(pa.int32())
            elif pc.all(pc.equal(v.cast(pa.float32(), safe=False).cast(pa.float64()), v)).as_py():
                f32ok.append(f.name)
        cols.append(c)
    tight = pa.table(cols, names=ref.column_names)
    tight_f32 = pa.table([tight[c].cast(pa.float32()) if c in f32ok else tight[c] for c in tight.column_names],
                         names=tight.column_names)
    floats = [f.name for f in tight.schema if pa.types.is_floating(f.type)]
    bss = [c for c in floats if card.get(c, 0) >= 0.05]
    dict_cols = [c for c in tight.column_names if c not in bss]
    print(f"  whole-number doubles -> int32: {narrowed}")
    print(f"  float32-exact: {f32ok or 'none'}")
    print(f"  high-cardinality floats (byte-stream-split): {len(bss)} of {len(floats)}")

    key = next((k for k in ("ru", "rid") if k in tight.column_names), None)
    srt = None
    if key and "year" in tight.column_names:
        idx = pc.sort_indices(tight_f32, sort_keys=[(key, "ascending"), ("year", "ascending")])
        srt = tight_f32.take(idx)
        ref_srt = ref.take(idx)

    variants = [
        ("zstd3, same types", ref, ref, dict(compression_level=3)),
        ("zstd3 + int + bss/dict", tight, ref, dict(compression_level=3, use_dictionary=dict_cols,
                                                    use_byte_stream_split=bss or False)),
        ("  + float32 where exact", tight_f32, ref, dict(compression_level=3, use_dictionary=dict_cols,
                                                         use_byte_stream_split=bss or False)),
        ("  + zstd 9", tight_f32, ref, dict(compression_level=9, use_dictionary=dict_cols,
                                            use_byte_stream_split=bss or False)),
    ]
    if srt is not None:
        variants.append((f"  + zstd 9, sorted {key},year", srt, ref_srt,
                         dict(compression_level=9, use_dictionary=dict_cols, use_byte_stream_split=bss or False)))
        variants.append((f"  + zstd 19, sorted {key},year", srt, ref_srt,
                         dict(compression_level=19, use_dictionary=dict_cols, use_byte_stream_split=bss or False)))
    for name, data, r, opts in variants:
        fn = os.path.join(out, "v.parquet")
        pq.write_table(data, fn, compression="zstd", row_group_size=1 << 20, **opts)
        back = pq.read_table(fn)
        ok = exact(r, back)
        sz = os.path.getsize(fn)
        print(f"  {name:34s} {sz / 1e6:7.1f} MB   {orig / sz:5.2f}x   exact {ok}")
        os.remove(fn)

    # LOSSY, for information only: every float column as float32 (~7 significant digits)
    lossy = pa.table([tight[c].cast(pa.float32(), safe=False) if c in floats else tight[c]
                      for c in tight.column_names], names=tight.column_names)
    if srt is not None:
        lossy = lossy.take(pc.sort_indices(lossy, sort_keys=[(key, "ascending"), ("year", "ascending")]))
    fn = os.path.join(out, "v.parquet")
    pq.write_table(lossy, fn, compression="zstd", compression_level=9, use_dictionary=dict_cols,
                   use_byte_stream_split=bss or False)
    sz = os.path.getsize(fn)
    os.remove(fn)
    print(f"  {'LOSSY all floats -> float32':34s} {sz / 1e6:7.1f} MB   {orig / sz:5.2f}x   (not exact, ~7 sig. digits)")
