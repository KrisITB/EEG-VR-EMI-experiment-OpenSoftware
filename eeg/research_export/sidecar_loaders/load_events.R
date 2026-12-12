# load_events.R -- read the marker and condition-event files of one Run (base R only).
# The files are found through manifest.csv (columns used: run_id, role, path).
# Usage:  source("load_events.R"); ev <- load_events("manifest.csv", "run_001", "/path/to/data")
load_events <- function(manifest_csv, run_id, data_root) {
  man <- read.csv(manifest_csv, stringsAsFactors = FALSE)
  pick <- function(role) {
    hit <- man[man$run_id == run_id & man$role == role, ]
    if (nrow(hit) == 0) return(NA_character_)
    file.path(data_root, hit$path[1])
  }
  markers_file <- pick("markers")
  events_file <- pick("condition_events")
  out <- list()
  # lsl_markers.csv: lsl_timestamp, local_time, marker (marker text may hold JSON)
  if (!is.na(markers_file)) out$markers <- read.csv(markers_file, stringsAsFactors = FALSE)
  # condition_events.v2.jsonl: one JSON object per line.  Base R has no JSON parser, so the raw
  # lines are returned; parse them with jsonlite::stream_in() if that package is installed.
  if (!is.na(events_file)) out$condition_event_lines <- readLines(events_file, warn = FALSE)
  out
}
