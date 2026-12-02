# Archiving: notes and results

**Status: paused, 2026-12-02.** We are waiting on the team for two things:

- archiving capacity (figshare, institutional agreements)
- the project DMP

Everything measured so far is written down here, so the work can pick up without redoing it.

Two archives were looked at. They are separate decisions:

1. **[The project directory](#1-the-project-directory)**, meaning this repo with all the
   processed data. **About 0.63 TB**, lossless, planned and partly tested.
2. **[The raw iLand output on Derecho](#2-raw-iland-output-on-derecho)**, about 96 TB of sqlite
   plus the per-replicate files. **About 19 TB** as verified parquet. A converter is built and
   verified on one replicate locally. A one-replicate Derecho test ran on 2026-12-01, and its
   results have not been recorded yet.

---

## Options for the DMP discussion

| what goes in | data now | archived |
|---|---|---|
| **A.** processed data only (`area_dom`, `burned_rids`, KBDI; scenario and spinup) | ~1.45 TB | **~0.59 TB** |
| **B.** A + the modelling inputs and state (climate databases, current spinup snapshots, iLand inputs, scripts, git history) | ~1.63 TB | **~0.63 TB** |
| **C.** B + the raw iLand output of every replicate | ~98 TB | **~19 TB** (inferred) |

- **B costs only about 45 GB (7%) more than A.** Once the processed data goes in, the inputs needed
  to rerun the model are nearly free. The decision that matters is C.
- **C is inferred.** The 5.16× was measured on one 41 GB replicate and scaled to the ~96 TB total.
- **File count may matter more than bytes.** The processed data is ~21,000 `area_dom` chunks
  plus 2,340 `burned_rids` files and 2,340 KBDI tarballs. Repositories such as figshare limit files
  per item and the size of each file; *I have not checked their current limits.* Bundling the
  files per treatment or per landscape is straightforward if needed.

All sizes are real data bytes, which is what a repository stores and charges for. See
["2.49 TB or 1.6 TB?"](#size-249-tb-of-data-16-tb-on-disk).

---

## 1. The project directory

### Size: 2.49 TB of data, 1.6 TB on disk

`du -sh` gives **1.6 TB**. A file-by-file scan gives **2.49 TB**. Both are right: the FF_Lab NAS
compresses data invisibly as it stores it. For example, a 16 MB climate-link `.txt` file takes
2 MB on disk. Moving the data anywhere else, such as a repository or a download, brings back the
full 2.49 TB.

Where the 2.49 TB is (`results/project_dir/tree_profile.json`):

| content | data now |
|---|---|
| processed `area_dom` parquet, scenario + spinup | 1,267 GB |
| `supporting_data/climate_link/*.txt`, from script 03 | 631 GB |
| processed `burned_rids` parquet | 148 GB |
| `output/archive/`, older rounds | 143 GB |
| climate databases, `databases/*.sqlite` | 100 GB |
| spinup snapshots, current, `snapshot/spinup_300.sqlite` | 72 GB |
| spinup snapshots, superseded, `snapshot/archive_2026-05_kbdiref-default-0.038/` | 67 GB |
| KBDI tarballs | 32 GB |
| iLand containers | 14 GB |
| `.git` | 8 GB |
| everything else | ~8 GB |

### Decisions, 2026-12-02

**Left out:**
- **`supporting_data/climate_link/` (631 GB).** Script 03 can regenerate it, and the climate
  databases built from it are kept.
- **`snapshot/archive_2026-05_kbdiref-default-0.038/` (67 GB).** These are the superseded
  spinups.
- **`output/archive/` (143 GB).** These are older rounds.
- **`iLandc_container/` (14 GB).** The iLand versions are on GitHub. They are not containerised,
  but that is good enough.
- **Git junk.** `.git/objects/pack/tmp_pack_cipsfI` (2.5 GB) was left by an interrupted git
  operation. Two loose objects of 2.9 GB each are not reachable from any branch. The real
  history goes in as a `git bundle create … --all`, about 11 MB.
- **Development leftovers.** These are files that the current project files don't use, such as
  `stand_grid_yr1`. List them when archiving resumes, by checking what the current XML project
  files and scripts actually reference. `thread-scaling-test/` (2.8 GB) probably falls under this
  rule too. *Size is inferred to be small, a few GB at most.*

**Kept:**
- processed `area_dom`, `burned_rids` and KBDI, for scenario and spinup
- **current spinup snapshots.** They cannot be regenerated, because `randomSeed` = 0.
- **climate databases.** They are what iLand actually read. Their source, Lora's downscaled
  `.nc` files, lives outside this directory and was re-exported in 2026-11, so a rebuild might
  not reproduce them.
- iLand inputs (`gis/`, `init/`, project XMLs, `lip/`, `databases/spp_param.sqlite`), the rest
  of `supporting_data/`, `data/`, scripts, docs and logs

**No reduction in precision.** Storing the processed tables as 32-bit floats would roughly halve
them again, but it is not exact, so it was rejected.

### Estimated archive

| kept | data now | archived | how |
|---|---|---|---|
| `area_dom`, without the 7 derived columns | 1,267 GB | **~450 GB** (395–475) | parquet rewrite: 2.66–3.21× |
| `burned_rids` | 148 GB | ~110 GB | parquet rewrite: 1.30–1.47× |
| KBDI tarballs | 32 GB | ~25 GB | gunzip → xz -9 (or keep as is: 32 GB) |
| spinup snapshots, current | 72 GB | ~23 GB | xz -9: 3.2× |
| climate databases | 100 GB | ~14 GB | xz -9: 7.2× |
| everything else | ~8 GB | ~5 GB | xz, or as is |
| **total** | **~1.63 TB** | **~0.63 TB** | |

The ratios come from samples (`results/project_dir/compression_samples.txt`); they are not a full
run.

### How the parquet gets smaller without losing anything

The processed chunks were written with arrow's defaults plus `use_dictionary = FALSE`. That means
snappy compression, every number a 64-bit double (even `ru`, `rid`, `year` and `replicate`), and
`landscape` and `treatment` repeated as text on every row. The rewrite does four things:

1. **Leave out the 7 derived `area_dom` columns.** These are `total.density.ad.sap`,
   `total.ba.ad.sap`, `IV.ad.sap_{Pima,Pigl,Potr,Bene}` and `sp.dom`. They are computed from
   the 8 stored `count/ba.total.ad.sap_*` columns, and recomputing them with the formulas from
   `analysis-scripts/process_area_dom.R` gives back **the same bits**. This was checked on 18
   random chunks covering all six landscapes, scenario and spinup, and every GCM. To add them
   back, use `scripts/rederive_area_dom.R`:
   ```r
   source("archiving/scripts/rederive_area_dom.R")
   df <- arrow::read_parquet("<archive>/.../chunk_0_area_dom.parquet") |> rederive_area_dom()
   ```
   This step **halves the archive on its own**: `area_dom` goes from ~860 GB to ~450 GB.
   - **Required when it's built for real:** the converter must recompute and compare the
     columns for **every file** before dropping them, and keep them in any file that doesn't
     match. 18 samples are evidence, not proof for 21,000 files.
   - **`sp.dom` level order.** The values come back exactly. The factor levels come back in
     alphabetical order, which is how the processing script creates them. Reading an
     *original* chunk gives the levels in order of first appearance instead, because the file
     stores only the strings and the level order was never saved.
2. **Whole numbers stored as integers** (`ru`, `rid`, `year`, `replicate`).
3. **Rows sorted by (`ru`, `year`)** so that each resource unit's time series sits together.
   This is the biggest single gain after step 1.
4. **Byte-stream-split encoding** on high-cardinality float columns, dictionary encoding on the
   rest, and zstd compression. Level 9 is within ~2.5% of level 19 and much faster.

Every variant was read back and compared bit for bit with the original before it counted.

### Exact duplicates

Only **1.8 GB** of the kept files are byte-identical copies (`results/project_dir/dups.json`):

- ArcticDEM tiles downloaded separately for neighbouring landscapes (03/05 and 04/06)
- `forest_species_init_lc_yrN.tif` files that are identical across years
- `lip/*.bin` files copied from `data/shared-xml-create/lip/`

They are not worth special handling.

---

## 2. Raw iLand output on Derecho

**What it is:** each replicate directory holds a ~40 GB iLand sqlite file plus KBDI, crownkill,
nFire, the log and `.complete`. There are about 96 TB in total (2,340 scenario replicates plus
54 spinup replicates). The raw output is the only way back to the exact replicate behind a
figure, because `randomSeed` = 0 means a rerun gives different realisations.

### The converter: `analysis-scripts/archive_replicate.py`

```
python archive_replicate.py <rep_dir> <out_dir> [--workers N]
```

- **Output:** `tables/<table>/part-NNNN.parquet` for every sqlite table, plus `files.tar.zst`
  holding every other file byte for byte, plus `manifest.json`.
- **It never writes to `rep_dir`.** The archive is built as `<out_dir>.partial` and renamed only if
  every check passes. A rerun skips replicates that are already verified.
- **The four checks:**
  1. row counts
  2. an exact, order-independent fingerprint of every row, computed from the sqlite data and
     again from the parquet read back from disk
  3. aggregates computed **by SQLite itself**: non-null counts, sums, exact min/max and text
     value counts
  4. the sha256 of every file in the tar
- **The trap it avoids:** iLand declares `stand.count_ha`, `water.snowcover_days` and
  `water.radiation_snowcover` as INTEGER but writes decimals into them. pyarrow silently
  **truncates** such values if told the column is an integer. The converter therefore takes types
  from the stored values. Only check 3 sees this.
- **Testing the checks:** five deliberately broken copies of the converter were all rejected:
  - truncated integers (caught only by check 3)
  - a dropped row
  - two values swapped (caught only by check 2)
  - a lossy float32 cast
  - one flipped byte in the tar

### Local test, one replicate (2026-12-01)

The replicate is lcp06 NorEsm2-MMssp245 fri60 simfalse `rep_3`, with a 41.28 GB sqlite file.

| method | size | ratio |
|---|---|---|
| zstd -3, whole file | 14.87 GB | 2.78× |
| zstd -19, whole file | 12.06 GB | 3.42× |
| xz -6, whole file | 10.44 GB | 3.95× |
| **converter: parquet + checks** | **8.02 GB** | **5.16×**, VERIFIED |

- **Time:** the converter took 325 s on 16 workers, about 1.4 core-hours per replicate.
- **Where the bytes went:** `saplingdetail` 669 M rows → 5.64 GB; `stand` 1.15 GB; `carbon`
  0.88 GB; `water` 0.33 GB; the other files 163 MB → 18 MB.
- **Logs:** `results/raw_output_rep3/`. `approach2_log.txt` is the first, naive parquet attempt,
  the one that exposed the truncation trap. Its stand and water sizes are not valid.

### Derecho

- **Environment:** NCAR's `npl-2026b`, with python 3.13.18, numpy 2.5.4, pyarrow 26.0.1, sqlite
  3.54.1, zstd and lz4. No custom environment is needed. Call it by full path:
  `/glade/u/apps/opt/miniforge/envs/npl-2026b/bin/python -I …`
- **Worker processes:** the script starts its workers with "spawn" on every platform. Linux
  Python 3.13 defaults to "fork", which can hang a worker.
- **Test 1 (job 8365463, `archive_test`, 2026-12-01):** the same lcp06 `rep_3` as the local
  test, converter v1.0, 16 workers, on one node.
  - **VERIFIED.** All six table fingerprints are identical to the local run, and the archive is
    the same 8.017 GB. The data does not depend on the machine or the library versions.
  - **Peak memory 75.4 GB.** Elapsed 0.25 h (907 s).
  - **The two passes were faster than locally** (pass 1 180 s against 215; pass 2 57 s against
    79), but they account for only 237 of the 907 s.
  - *Inferred, not confirmed:* the rest was the wait for SQLite's own aggregates (check 3). v1.0
    ran those as one single-threaded query per table, so a single core scanned saplingdetail's
    669 M rows. Locally that wait was 27 s.
- **Converter v1.1 (2026-12-02)** runs the SQLite side of check 3 as parallel rowid-range
  queries.
  - The first range is open below and the last open above, so the check still counts every row
    in the table, whatever its rowid.
  - **Tested on synthetic replicates.** A row stored at rowid −5 is caught. A closed-range
    variant wrongly passes it, which shows the open ends are what catch it. Truncated integers
    are still caught.
  - **On the real local `rep_3`:** VERIFIED with identical fingerprints and identical SQLite
    integer totals. The float sums differ by ≤ 6 × 10⁻¹⁶ relative, from summation order only.
    The check wait fell from 27 s to 0 s, total 315 s.
  - The summary line now also prints the check wait, the files step and the cleanup time.
- **Driver: `analysis-scripts/run_archive.sh`**, modelled on `run_fire_sol.sh`.
  - It runs on one node and uses the `.complete` sentinels.
  - It runs P replicates at once with W workers each.
  - It is resumable (skips verified archives), and keeps the log and `.partial` only on failure.
  - Options: `KIND` (scenario | spinup | all), `SHARD=k/n` so several jobs can split the set,
    `FILTER`, `DRY_RUN=1`.
  - Tested locally on a fake output tree.
- **Next, test 2:** three different replicates at once (lcp01, lcp03, lcp05) at 16 workers
  each, with `PART_ROWS` 8 M instead of 16 M to lower pass-2 memory. It measures the node's
  peak memory with several replicates running, and the v1.1 timings on Derecho. *Expected,
  inferred: roughly 40–50 GB per replicate, so around 150 GB for the node.*
- **Still open:**
  - replicates per node, which test 2 settles
  - the number of jobs or shards
  - whether the spinup replicates are included
  - the output root (default `/glade/derecho/scratch/qasena/archive_ak_can`)
  - a bigger scratch quota while originals and archives coexist (~96 + ~19 TB)
  - the final destination

---

## Files in this directory

| path | what |
|---|---|
| `scripts/rederive_area_dom.R` | adds the 7 derived columns back; `--check` self-tests it on original chunks |
| `scripts/tree_profile.py` | bytes and file counts by folder and type |
| `scripts/processed_profile.py` | processed parquet by kind, plus parquet footer details |
| `scripts/processed_recompress_test.py` | rewrite variants of processed parquet, each checked bit for bit |
| `scripts/derived_test.py` | numpy check that the derived columns recompute exactly, and the size without them |
| `scripts/dup_scan.py` | byte-identical duplicates among the kept files |
| `scripts/raw_output/` | the raw-sqlite experiments that led to the converter |
| `results/project_dir/` | `tree_profile.json`, `dups.json`, `compression_samples.txt` |
| `results/raw_output_rep3/` | the local converter run: logs and `manifest_rep3_local.json` |

**How to run them:** the Python scripts take paths as arguments; run them as
`python -I <script> …` with pyarrow and numpy installed. The R script needs `arrow` and `dplyr`.
