"""Hardware session 7 item 3(b) -- r3-F3 / F2: signing re-opens and verifies,
on disk, (1) the contact record it reuses from a signed snapshot and (2) the
contact record the quality-limits record points at. Nothing is accepted from
a pointer alone."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

import eeg.operational_qc.contact_record as contact_record
from eeg.operational_qc.contact_record import (
    find_contact_record_by_digest,
    write_contact_record,
)
from eeg.protocol_signing import ProtocolSigningError, ProtocolSigningService

pytestmark = pytest.mark.tier1


class _Bfm:
    def __init__(self, root, connection_identity="conn-1"):
        self.connection_identity = connection_identity
        self.connection_generation = 1
        self.serial_port = "/dev/ttyUSB0"
        self.contact_record_root = root

    def configuration_status(self):
        return {"connection_generation": 1, "connection_identity": self.connection_identity,
                "firmware_identity": {}}


def _summary():
    return {
        "channel_count": 16, "scan_status": "completed",
        "channels": {
            f"CH{i:02d}": {"compatibility_estimate_kohm": 10.0, "evaluable": True,
                           "status": "EVALUABLE ESTIMATE"} for i in range(1, 17)
        },
    }


def _write(root, identity="conn-1", stamp="2026-10-12T20:00:00+00:00"):
    return write_contact_record(_Bfm(root, identity), _summary(), timestamp=stamp)


def _service(tmp_path, *, bfm, signed_contact=None, repo=None):
    signature = None
    if signed_contact is not None:
        signature = {"snapshot": {"content": {
            "device_identity": {"board_identity": "B", "headset_identity": "Q"},
            "evidence": {"latest_contact": signed_contact},
        }}}
    validation = SimpleNamespace(
        protocol_snapshot_provider=None,
        latest_protocol_signature=lambda: signature,
        current_approval=lambda kind: None,
    )
    service = ProtocolSigningService(
        validation, state=SimpleNamespace(bfm=bfm), repository_root=repo or tmp_path
    )
    service._device_identity = lambda: {"board_identity": None, "headset_identity": None}
    return service


@pytest.fixture()
def passing(monkeypatch):
    monkeypatch.setattr(contact_record, "evaluate_contact_record",
                        lambda record, **kw: {"passed": True, "policy": {"id": "p"}})


def test_find_by_digest_scans_every_connection_and_refuses_a_tampered_file(tmp_path):
    record = _write(tmp_path, "conn-A")
    assert find_contact_record_by_digest(record["record_digest"], data_root=tmp_path)["record_digest"] == record["record_digest"]
    assert find_contact_record_by_digest("sha256:" + "0" * 64, data_root=tmp_path) is None
    path = next((tmp_path / "conn-A").glob("*.json"))
    doc = json.loads(path.read_text())
    doc["channels"]["CH01"]["z_kohm"] = 1.0
    path.write_text(json.dumps(doc))
    assert find_contact_record_by_digest(record["record_digest"], data_root=tmp_path) is None


def test_r3_F3_signed_contact_is_reused_only_when_its_record_is_on_disk(tmp_path, passing):
    record = _write(tmp_path, "old-connection")
    signed = {"evidence_id": record["record_digest"], "digest": record["record_digest"],
              "verdict": "qualified", "passed": True}
    # the board is not connected now (no connection identity): reuse path
    service = _service(tmp_path, bfm=_Bfm(tmp_path, None), signed_contact=signed)
    got = service._contact_evidence()
    assert got["evidence_id"] == record["record_digest"] and got["passed"] is True

    # remove the record: the signed pointer alone is no longer accepted
    next((tmp_path / "old-connection").glob("*.json")).unlink()
    got = service._contact_evidence()
    assert got["evidence_id"] is None and got["verdict"] == "record_missing"
    assert not got.get("passed")


def test_r3_F3_reuse_rejudges_the_record_instead_of_copying_the_signed_verdict(tmp_path, monkeypatch):
    record = _write(tmp_path, "old-connection")
    signed = {"evidence_id": record["record_digest"], "digest": record["record_digest"],
              "verdict": "qualified", "passed": True}
    monkeypatch.setattr(contact_record, "evaluate_contact_record",
                        lambda record, **kw: {"passed": False, "policy": {}})
    service = _service(tmp_path, bfm=_Bfm(tmp_path, None), signed_contact=signed)
    got = service._contact_evidence()
    assert got["passed"] is False and got["verdict"] == "out_of_policy"


def _limits_file(repo, pointer):
    path = repo / "limits.json"
    path.write_text(json.dumps({"contact_record": pointer}), encoding="utf-8")
    return "limits.json"


def _digest_of(repo, rel):
    from eeg.contracts.canonical_json import canonical_json_sha256

    return canonical_json_sha256(json.loads((repo / rel).read_text(encoding="utf-8")))


def test_F2_limits_contact_pointer_is_opened_and_verified_on_disk(tmp_path):
    record = _write(tmp_path / "contacts")
    pointer = {"id": record["record_digest"], "digest": record["record_digest"],
               "measured_at": record["measured_at"], "connection_identity": "conn-1"}
    rel = _limits_file(tmp_path, pointer)
    service = _service(tmp_path, bfm=_Bfm(tmp_path / "contacts"))
    assert service._quality_limits_contact_record(rel, _digest_of(tmp_path, rel)) == pointer

    # pointer names a record that is not there
    missing = _limits_file(tmp_path, {**pointer, "digest": "sha256:" + "1" * 64, "id": "sha256:" + "1" * 64})
    got = service._quality_limits_contact_record(missing, _digest_of(tmp_path, missing))
    assert got["unverified_reason"]

    # pointer measured_at disagrees with the record it names
    wrong = _limits_file(tmp_path, {**pointer, "measured_at": "2000-01-01T00:00:00+00:00"})
    assert service._quality_limits_contact_record(wrong, _digest_of(tmp_path, wrong))["unverified_reason"]


def test_F2_assert_signable_refuses_an_unverified_contact_pointer():
    content = {"evidence": {"quality_limits": {
        "evidence_id": "x", "digest": "d",
        "contact_record": {"digest": "sha256:" + "1" * 64, "unverified_reason": "not on disk"},
    }}}
    with pytest.raises(ProtocolSigningError) as err:
        ProtocolSigningService._assert_signable(content)
    assert "contact record named by the quality-limits record" in str(err.value)


def test_F_A_limits_file_altered_after_config_digest_refuses_signing(tmp_path):
    good = _write(tmp_path / "contacts", stamp="2026-10-12T20:00:00+00:00")
    other = _write(tmp_path / "contacts", stamp="2026-10-12T21:00:00+00:00")
    pointer = {"id": good["record_digest"], "digest": good["record_digest"],
               "measured_at": good["measured_at"], "connection_identity": "conn-1"}
    rel = _limits_file(tmp_path, pointer)
    config_digest = _digest_of(tmp_path, rel)
    service = _service(tmp_path, bfm=_Bfm(tmp_path / "contacts"))
    assert "unverified_reason" not in service._quality_limits_contact_record(rel, config_digest)
    # file replaced on disk: pointer re-pointed at a different, valid setup record
    _limits_file(tmp_path, {**pointer, "id": other["record_digest"],
                            "digest": other["record_digest"], "measured_at": other["measured_at"]})
    got = service._quality_limits_contact_record(rel, config_digest)
    assert got["unverified_reason"]
    content = {"evidence": {"quality_limits": {"evidence_id": "x", "digest": "d", "contact_record": got}}}
    with pytest.raises(ProtocolSigningError):
        ProtocolSigningService._assert_signable(content)
    # no config digest at all is also a refusal
    assert service._quality_limits_contact_record(rel, None)["unverified_reason"]


def test_F_B_pointer_connection_identity_must_match_the_record(tmp_path):
    record = _write(tmp_path / "contacts")
    pointer = {"id": record["record_digest"], "digest": record["record_digest"],
               "measured_at": record["measured_at"], "connection_identity": "conn-OTHER"}
    rel = _limits_file(tmp_path, pointer)
    service = _service(tmp_path, bfm=_Bfm(tmp_path / "contacts"))
    assert service._quality_limits_contact_record(rel, _digest_of(tmp_path, rel))["unverified_reason"]


def test_F_B_pointer_to_a_run_boundary_phase_record_is_refused(tmp_path):
    root = tmp_path / "contacts"
    record = write_contact_record(_Bfm(root), _summary(), timestamp="2026-10-12T20:00:00+00:00",
                                  phase="pre")
    assert record["phase"] is not None
    pointer = {"id": record["record_digest"], "digest": record["record_digest"],
               "measured_at": record["measured_at"], "connection_identity": "conn-1"}
    rel = _limits_file(tmp_path, pointer)
    service = _service(tmp_path, bfm=_Bfm(root))
    assert service._quality_limits_contact_record(rel, _digest_of(tmp_path, rel))["unverified_reason"]
