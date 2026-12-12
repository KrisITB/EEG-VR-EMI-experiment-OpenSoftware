# load_live.R -- read the live (wireless, 125 Hz) EEG of one Run (base R only).
# The live CSV is already in microvolts: columns lsl_timestamp, CH1..CH16.
# The file is found through manifest.csv (columns used: run_id, role, path).
# Usage:  source("load_live.R"); eeg <- load_live("manifest.csv", "run_001", "/path/to/data")
load_live <- function(manifest_csv, run_id, data_root) {
  man <- read.csv(manifest_csv, stringsAsFactors = FALSE)
  hit <- man[man$run_id == run_id & man$role == "live_csv", ]
  if (nrow(hit) == 0) stop("no live_csv for ", run_id)
  read.csv(file.path(data_root, hit$path[1]))
}
