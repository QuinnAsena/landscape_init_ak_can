# rederive_area_dom.R -- add back the 7 derived columns that the archive leaves out of area_dom.
#
# The archived area_dom chunks keep only the stored per-species columns. These seven are computed
# from them, with the same formulas and the same order of operations as
# analysis-scripts/process_area_dom.R (lines 99-156), so the values come back bit for bit:
#
#   total.density.ad.sap, total.ba.ad.sap,
#   IV.ad.sap_Pima, IV.ad.sap_Pigl, IV.ad.sap_Potr, IV.ad.sap_Bene, sp.dom
#
# USE
#   source("archiving/scripts/rederive_area_dom.R")
#   df <- arrow::read_parquet("<archive>/.../chunk_0_area_dom.parquet") |> rederive_area_dom()
#
# SELF-TEST against original chunks: drop the seven, re-derive them, require identical bits.
#   Rscript archiving/scripts/rederive_area_dom.R --check <chunk.parquet> [<chunk.parquet> ...]
#
# KEEP IN STEP with process_area_dom.R. If its formulas change, this must change identically, and
# the order of the additions matters: floating-point sums depend on order.
#
# sp.dom LEVEL ORDER. Every row's sp.dom value comes back exactly, with levels in alphabetical
# order, which is how process_area_dom.R creates the factor. Reading an ORIGINAL chunk instead
# gives the levels in order of first appearance. That is because the chunks were written with
# use_dictionary = FALSE, so the file holds only the strings, and arrow rebuilds the factor
# on read. The alphabetical order was never stored, so there is nothing to restore. The
# self-test compares the values and the set of levels.

suppressPackageStartupMessages(library(dplyr))

AREA_DOM_DERIVED <- c("total.density.ad.sap", "total.ba.ad.sap",
                      "IV.ad.sap_Pima", "IV.ad.sap_Pigl", "IV.ad.sap_Potr", "IV.ad.sap_Bene",
                      "sp.dom")

rederive_area_dom <- function(df) {
  df <- df |>
    # the archive may store these whole-number columns as integers; the originals are doubles
    mutate(across(any_of(c("ru", "rid", "year", "replicate")), as.double)) |>
    mutate(
      total.density.ad.sap =
        count.total.ad.sap_Potr + count.total.ad.sap_Pima +
        count.total.ad.sap_Bene + count.total.ad.sap_Pigl,
      total.ba.ad.sap =
        ba.total.ad.sap_Potr + ba.total.ad.sap_Pima +
        ba.total.ad.sap_Bene + ba.total.ad.sap_Pigl
    ) |>
    mutate(
      IV.ad.sap_Pima = case_when(
        total.density.ad.sap != 0 & total.ba.ad.sap != 0 ~
          (count.total.ad.sap_Pima / total.density.ad.sap) +
            (ba.total.ad.sap_Pima / total.ba.ad.sap),
        TRUE ~ 0
      ),
      IV.ad.sap_Pigl = case_when(
        total.density.ad.sap != 0 & total.ba.ad.sap != 0 ~
          (count.total.ad.sap_Pigl / total.density.ad.sap) +
            (ba.total.ad.sap_Pigl / total.ba.ad.sap),
        TRUE ~ 0
      ),
      IV.ad.sap_Potr = case_when(
        total.density.ad.sap != 0 & total.ba.ad.sap != 0 ~
          (count.total.ad.sap_Potr / total.density.ad.sap) +
            (ba.total.ad.sap_Potr / total.ba.ad.sap),
        TRUE ~ 0
      ),
      IV.ad.sap_Bene = case_when(
        total.density.ad.sap != 0 & total.ba.ad.sap != 0 ~
          (count.total.ad.sap_Bene / total.density.ad.sap) +
            (ba.total.ad.sap_Bene / total.ba.ad.sap),
        TRUE ~ 0
      )
    ) |>
    mutate(
      sp.dom = as.factor(case_when(
        IV.ad.sap_Pima > 1 ~ "Pima",
        IV.ad.sap_Potr > 1 ~ "Potr",
        IV.ad.sap_Pigl > 1 ~ "Pigl",
        IV.ad.sap_Bene > 1 ~ "Bene",
        IV.ad.sap_Pima < 1 & IV.ad.sap_Pigl < 1 & IV.ad.sap_Potr < 1 &
          IV.ad.sap_Bene < 1 & (IV.ad.sap_Pima + IV.ad.sap_Pigl) > 1
          ~ "Mixed.spruce",
        IV.ad.sap_Pima < 1 & IV.ad.sap_Pigl < 1 & IV.ad.sap_Potr < 1 &
          IV.ad.sap_Bene < 1 & (IV.ad.sap_Bene + IV.ad.sap_Potr) > 1
          ~ "Mixed.deciduous",
        TRUE ~ "Not forested"
      ))
    )
  # original column order: the derived columns sit just before landscape/treatment/replicate
  if ("landscape" %in% names(df)) {
    df <- relocate(df, all_of(AREA_DOM_DERIVED), .before = landscape)
  }
  df
}

check_one <- function(path) {
  orig <- arrow::read_parquet(path)
  back <- rederive_area_dom(select(orig, -all_of(AREA_DOM_DERIVED)))
  bad <- character(0)
  if (!identical(names(orig), names(back))) bad <- c(bad, "column order")
  for (col in setdiff(AREA_DOM_DERIVED, "sp.dom")) {
    # num.eq = FALSE compares doubles bit for bit
    if (!identical(orig[[col]], back[[col]], num.eq = FALSE)) bad <- c(bad, col)
  }
  # sp.dom: same value in every row and the same set of levels (level ORDER is not stored; see top)
  if (!identical(as.character(orig$sp.dom), as.character(back$sp.dom)) ||
      !identical(sort(levels(orig$sp.dom)), sort(levels(back$sp.dom)))) bad <- c(bad, "sp.dom")
  cat(sprintf("%-8s %9d rows  %s\n", if (length(bad)) "MISMATCH" else "OK", nrow(orig),
              if (length(bad)) paste(c(path, bad), collapse = " | ") else path))
  length(bad) == 0
}

args <- commandArgs(trailingOnly = TRUE)
if (length(args) >= 2 && args[1] == "--check") {
  ok <- vapply(args[-1], check_one, logical(1))
  cat(sprintf("\n%d of %d chunks re-derived bit for bit\n", sum(ok), length(ok)))
  quit(status = if (all(ok)) 0 else 1)
}
