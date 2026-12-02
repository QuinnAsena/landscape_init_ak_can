#!/bin/bash
# Approach 1 baseline: whole-file compression of the test sqlite, timed.
set -u
Z="$1"; SRC="$2"; OUT="$3"; T=32
LOG="$OUT/approach1_results.txt"
orig=$(stat -c %s "$SRC")
echo "source: $SRC  bytes: $orig  threads: $T" > "$LOG"
run() {  # label, outfile, command...
  local label="$1" of="$2"; shift 2
  local t0=$(date +%s.%N)
  "$@" 2>>"$OUT/approach1_stderr.txt"
  local rc=$? t1=$(date +%s.%N)
  local sz=$(stat -c %s "$of" 2>/dev/null || echo 0)
  awk -v l="$label" -v o="$orig" -v s="$sz" -v a="$t0" -v b="$t1" -v rc="$rc" 'BEGIN{d=b-a; printf "%-22s rc=%d  %8.1f s  %7.1f MB/s  out %7.2f GB  ratio %5.2fx\n", l, rc, d, o/d/1e6, s/1e9, (s>0? o/s : 0)}' >> "$LOG"
}
run "zstd -3  --long=27"  "$OUT/t.zst3"  "$Z" -q -f -T$T --long=27 -3  "$SRC" -o "$OUT/t.zst3"
run "zstd -9  --long=27"  "$OUT/t.zst9"  "$Z" -q -f -T$T --long=27 -9  "$SRC" -o "$OUT/t.zst9"
run "zstd -19 --long=27"  "$OUT/t.zst19" "$Z" -q -f -T$T --long=27 -19 "$SRC" -o "$OUT/t.zst19"
run "xz -6"               "$OUT/t.xz"    bash -c "xz -6 -T$T -c '$SRC' > '$OUT/t.xz'"
# round trip on the level-3 file: decompress speed + byte-exact check
t0=$(date +%s.%N)
h_rt=$("$Z" -q -d --long=27 -c "$OUT/t.zst3" | sha256sum | cut -d' ' -f1)
t1=$(date +%s.%N)
h_src=$(sha256sum "$SRC" | cut -d' ' -f1)
awk -v o="$orig" -v a="$t0" -v b="$t1" 'BEGIN{printf "decompress zstd-3 + sha256: %.1f s (%.0f MB/s incl. hashing)\n", b-a, o/(b-a)/1e6}' >> "$LOG"
[ "$h_rt" = "$h_src" ] && echo "round trip: BYTE-IDENTICAL ($h_src)" >> "$LOG" || echo "round trip: MISMATCH src=$h_src rt=$h_rt" >> "$LOG"
echo "DONE" >> "$LOG"
