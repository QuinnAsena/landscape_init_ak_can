#!/bin/bash
# Convert FINISHED iLand replicates into verified parquet archives with archive_replicate.py.
# One invocation covers every matching replicate; no cmdfiles, no chain.
#
#   bash analysis-scripts/run_archive.sh [P] [W] [FILTER]
#
#   P       replicates converted at the same time (default 3)
#   W       worker processes per replicate (default 16)
#   FILTER  optional extended regex matched against "<landscape> <treatment> <rep>", e.g.
#           'alaska_05_' or 'alaska_03_2015-2100scenario UKESM1-0-LLssp245_dbh2.5_onlysimfalse_fri60 7'
#
# ENVIRONMENT (all optional)
#   ARCHIVE_ROOT  where archives go; the layout mirrors the output tree:
#                   <ARCHIVE_ROOT>/<landscape>/<treatment>/rep_<N>/
#                 default /glade/derecho/scratch/qasena/archive_ak_can
#   KIND          scenario (default) | spinup | all
#   SHARD         "k/n": take every n-th replicate, starting at the k-th (1-based), so n jobs
#                 can work through the set at once without overlapping. e.g. SHARD=2/6
#   PART_ROWS     the converter's --target-part-rows (default 8000000). Smaller parts mean
#                 less memory per worker in pass 2; see MEMORY.
#   DRY_RUN=1     list what would run, run nothing
#   KEEP_LOGS=1   keep every replicate's log, not just failures
#   PYTHON        interpreter (default: NCAR's npl-2026b environment, no activation needed)
#
# ONE NODE, economy, the same pattern as run_fire_sol.sh:
#   qsub -A UCEM0001 -q main -l select=1:ncpus=128:mem=235GB -l walltime=01:00:00 \
#        -l job_priority=economy -N archive -j oe -- /bin/bash -lc \
#        "bash /glade/work/qasena/landscape_init_ak_can/analysis-scripts/run_archive.sh 3 16"
#
# MEMORY: one replicate at 16 workers peaked at 75.4 GB on Derecho (job 8365463, 2026-12-01,
# default 16M-row parts). P x W is therefore limited by memory, not cores. Measure before
# raising P.
#
# RESUMABLE: a replicate whose archive manifest says "verified": true is skipped, and the
# converter checks this again itself. A run killed mid-replicate (walltime, Ctrl-C) leaves
# <archive>.partial, which the next run deletes and redoes. Nothing in the replicate's own
# directory is ever written, moved or deleted.
#
# FAILURES: a replicate that fails a check leaves <archive>.partial/manifest.json listing the
# problems, plus its log at <archive>.log. Both are listed at the end. Success deletes the log
# unless KEEP_LOGS=1; the manifest holds the timings and every check result anyway.
#
# WHAT COUNTS AS FINISHED: the runner's .complete sentinel, as in run_fire_sol.sh. The depth
# limit keeps the processed/ tree and any tmp/ quarantine out.
set -uo pipefail

P="${1:-3}"
W="${2:-16}"
FILTER="${3:-}"
ROOT="${OUTPUT_ROOT:-/glade/derecho/scratch/qasena/output_ak_can}"   # override only for testing
ARCHIVE_ROOT="${ARCHIVE_ROOT:-/glade/derecho/scratch/qasena/archive_ak_can}"
KIND="${KIND:-scenario}"
SHARD="${SHARD:-1/1}"
PART_ROWS="${PART_ROWS:-8000000}"
PYTHON="${PYTHON:-/glade/u/apps/opt/miniforge/envs/npl-2026b/bin/python}"
SCRIPT="$(cd "$(dirname "$0")" && pwd)/archive_replicate.py"
KEEP_LOGS="${KEEP_LOGS:-0}"
DRY_RUN="${DRY_RUN:-0}"

[ -d "$ROOT" ]    || { echo "no output root: $ROOT" >&2; exit 1; }
[ -f "$SCRIPT" ]  || { echo "no converter: $SCRIPT" >&2; exit 1; }
[ -x "$PYTHON" ]  || { echo "no python: $PYTHON" >&2; exit 1; }
for v in P W PART_ROWS; do
    case "${!v}" in ''|*[!0-9]*|0) echo "$v must be a positive integer, got: ${!v}" >&2; exit 1 ;; esac
done
case "$KIND" in
    scenario) pat='./landscape_*_2015-2100scenario/*/rep_*/.complete' ;;
    spinup)   pat='./landscape_*_1950-1980spinup/*/rep_*/.complete' ;;
    all)      pat='./landscape_*/*/rep_*/.complete' ;;
    *) echo "KIND must be scenario, spinup or all, got: $KIND" >&2; exit 1 ;;
esac
shard_k="${SHARD%/*}"; shard_n="${SHARD#*/}"
case "$shard_k$shard_n" in ''|*[!0-9]*) echo "SHARD must look like k/n, got: $SHARD" >&2; exit 1 ;; esac
[ "$shard_k" -ge 1 ] && [ "$shard_k" -le "$shard_n" ] || { echo "SHARD k must be 1..n, got: $SHARD" >&2; exit 1; }

# numpy's BLAS would otherwise start a thread per core in every worker; the converter never uses it
export OPENBLAS_NUM_THREADS=1 MKL_NUM_THREADS=1

run_one() {
    local lcp=$1 trt=$2 n=$3
    local src="${ROOT}/${lcp}/${trt}/rep_${n}"
    local out="${ARCHIVE_ROOT}/${lcp}/${trt}/rep_${n}"
    mkdir -p "$(dirname "$out")"
    if "$PYTHON" -I "$SCRIPT" "$src" "$out" --workers "$W" --target-part-rows "$PART_ROWS" \
           > "${out}.log" 2>&1; then
        local took
        took=$(grep -o 'total [0-9]*s' "${out}.log" 2>/dev/null || true)
        [ "$KEEP_LOGS" = 1 ] || rm -f "${out}.log"
        echo "ok   ${lcp} ${trt} ${n}   ${took}"
    else
        echo "FAIL ${lcp} ${trt} ${n}   ${out}.log"
    fi
}
export -f run_one
export ROOT ARCHIVE_ROOT SCRIPT PYTHON W PART_ROWS KEEP_LOGS

# <landscape>/<treatment>/rep_<N>/.complete is exactly depth 4
tasks=$(cd "$ROOT" && find . -mindepth 4 -maxdepth 4 -name .complete -path "$pat" |
        awk -F/ '{ sub(/^rep_/, "", $4); print $2, $3, $4 }' | sort -V)
if [ -n "$FILTER" ]; then
    tasks=$(grep -E -- "$FILTER" <<< "$tasks" || true)
fi
tasks=$(awk -v k="$shard_k" -v n="$shard_n" 'NF && (NR - k) % n == 0' <<< "$tasks")

todo=$(while read -r lcp trt n; do
           [ -n "$lcp" ] || continue
           m="${ARCHIVE_ROOT}/${lcp}/${trt}/rep_${n}/manifest.json"
           grep -qs '"verified": true' "$m" || echo "$lcp $trt $n"
       done <<< "$tasks")

n_all=$(grep -c . <<< "$tasks")
n_todo=$(grep -c . <<< "$todo")
echo "finished ${KIND} replicates matched (shard ${SHARD}): ${n_all}   already archived: $((n_all - n_todo))   to run: ${n_todo}"
echo "P=${P} replicates at once x W=${W} workers, part rows ${PART_ROWS}, archive root ${ARCHIVE_ROOT}"
[ "$n_todo" -gt 0 ] || exit 0
if [ "$DRY_RUN" = 1 ]; then
    sed 's/^/  would run: /' <<< "$todo"
    exit 0
fi

res=$(mktemp)
xargs -P "$P" -n 3 bash -c 'run_one "$@"' _ <<< "$todo" | tee "$res"

echo
echo "ok: $(grep -c '^ok' "$res")   FAILED: $(grep -c '^FAIL' "$res")"
grep '^FAIL' "$res"
rm -f "$res"
