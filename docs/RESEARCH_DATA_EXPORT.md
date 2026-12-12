# Research data export

The active exporter packages values from explicit ordinary sources without
performing scientific calculations. Supported source identities are:

- `run_id` plus `attempt_id`;
- `dataset_id`;
- `analysis_id`;
- `report_id`.

Paths are resolved server-side beneath the configured data root. Historical
sealed sources can still be exported after read-only verification, but no
historical result is rewritten.

Every new package has a human-readable `export_YYYYMMDD_NNN` ID. Its
`file_inventory.json` is external metadata listing every package file's relative
path, byte size, and SHA-256. The verifier fails on changed, missing, extra, or
unsafe files. New packages have no export seal, content-derived export ID,
registry, quarantine/rebuild behavior, or reused-verification outcome.

CSV, SPSS syntax/data, MATLAB HDF5/scripts, OSF assembly, optional safe source
archives, optional report copies, privacy scanning, evidence-class separation,
and public-release gates remain supported. Software-neutral structural checks
do not imply native SPSS/MATLAB execution or public-release approval.

The API source-set endpoint returns ordinary explicit IDs. `POST
/api/research-exports` accepts that source list; list, inspect, verify, artifact
download, reveal, and package-scoped cleanup operate on the human export ID.
No upload occurs. Empirical raw release still requires consent, ethics, privacy,
licensing, metadata, and investigator approval.
