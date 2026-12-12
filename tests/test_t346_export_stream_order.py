"""T-346: the CSV export must label each saved stream axis in that array's own order.

The saved run-feature arrays are ordered (wireless, sd); the analysis arrays
(run_differences_db) are ordered in the scientific order (sd, wireless).
"""
import numpy as np

from eeg.research_export.csv_tables import build_tables


def test_run_component_effects_label_the_scientific_stream_order(tmp_path):
    root = tmp_path / "analysis"
    cdir = root / "components" / "comp_a"
    cdir.mkdir(parents=True)
    # column 0 = sd (values 1.0), column 1 = wireless (values 2.0): scientific order.
    np.save(cdir / "run_differences_db.f64.npy", np.array([[1.0, 2.0], [1.0, 2.0]]))
    source = {
        "source_kind": "analysis", "publication_id": "analysis:abcdef0123456789",
        "manifest": {"ordered_run_features": []}, "root": root,
        "manifest_path": str(root / "m.json"), "inventory": {"artifacts": []},
        "scientific_purpose": "PIPELINE_TEST",
    }
    core, _stats = build_tables([source])
    rows = core["run_component_effects_long.csv"]
    by_stream = {r["stream"]: {r["effect_db"]} for r in rows}
    assert by_stream == {"sd": {1.0}, "wireless": {2.0}}
