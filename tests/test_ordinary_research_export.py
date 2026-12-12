from __future__ import annotations

import json
from pathlib import Path

from eeg.research_export import (
    EvidenceClass,
    ExportProfile,
    OrdinaryExportSourceRef,
    ResearchExportConfig,
    ResearchExportRequest,
    create_research_export,
    verify_export_publication,
)
from test_wave3a_reporting_provenance import seed_ordinary_analysis


def test_ordinary_export_uses_human_id_explicit_source_and_external_inventory(tmp_path: Path):
    analysis = seed_ordinary_analysis(tmp_path)
    request = ResearchExportRequest(
        evidence_class=EvidenceClass.MAIN_EXPERIMENT,
        profile=ExportProfile.ANALYSIS_READY,
        sources=(OrdinaryExportSourceRef(
            source_kind="analysis",
            analysis_id=analysis.name,
            scientific_purpose="MAIN_EXPERIMENT",
        ),),
        formats=("csv", "spss", "matlab", "osf"),
        study_phase="analysis_unlocked",
    )
    result = create_research_export(
        request,
        ResearchExportConfig(
            source_data_root=tmp_path / "data",
            output_root=tmp_path / "exports",
            safety_reserve_bytes=0,
            disk_capacity_provider=lambda _: 10**12,
            repository_root=Path(__file__).resolve().parents[1],
        ),
    )
    assert result.export_id.startswith("export_")
    root = Path(result.path)
    assert (root / "file_inventory.json").is_file()
    assert not (root / "research_export_seal.v1.json").exists()
    verified = verify_export_publication(root, result.export_id)
    assert verified["provenance_model"] == "ordinary_explicit_sources"
    authority = json.loads((root / "source_authority.v1.json").read_text(encoding="utf-8"))
    assert authority["sources"][0]["explicit_ids"]["analysis_id"] == analysis.name
    assert "seal_id" not in authority["sources"][0]
    for item in verified["inventory"]["artifacts"]:
        assert item["byte_size"] >= 0
        assert item["byte_sha256"].startswith("sha256:")
