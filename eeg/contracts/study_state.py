"""Versioned Experiment 1 study-phase and transition contracts."""

from __future__ import annotations

from enum import Enum


STUDY_STATE_POLICY_ID = "experiment1_study_state.v1"

# The preregistration file the crew files on OSF (pm154, the human researcher:
# "defo decouple it please"). It is a reference only: the software never pins or
# compares its bytes. The protocol signature and the freeze record its sha256 for
# information (None when the file is absent); nothing refuses on it.
METHODOLOGY_FILE = "preregistration_experiment1_checkpoint_v1_0.md"
METHODOLOGY_VERSION = "1.0"
#: Why a freeze records no preregistration digest: the file is absent.
PREREGISTRATION_NOT_PRESENT_REASON = "file not present"

# The earlier authority, kept as literals: the frozen analysis policies
# v2-v5 cite it (their digests must not move). Nothing compares against it.
METHODOLOGY_FILE_V0_10 = "preregistration_experiment1_checkpoint_v0_10.md"
METHODOLOGY_DIGEST_V0_10 = "sha256:a73ecd53fb7b025f12e8b72ebecc32cc040f0da0942e86ee0b9d9e78980bdd3c"
METHODOLOGY_VERSION_V0_10 = "0.10"


class StudyPhase(str, Enum):
    DEVELOPMENT = "development"
    TECHNICAL_VALIDATION = "technical_validation"
    PREREGISTRATION_FROZEN = "preregistration_frozen"
    COLLECTION_ACTIVE = "collection_active"
    COLLECTION_COMPLETE = "collection_complete"
    ANALYSIS_UNLOCKED = "analysis_unlocked"


ALLOWED_TRANSITIONS = {
    # pm224 (the human researcher, category 1): the freeze is also allowed straight
    # from development, for a registration with no technical-validation campaign.
    StudyPhase.DEVELOPMENT: {StudyPhase.TECHNICAL_VALIDATION, StudyPhase.PREREGISTRATION_FROZEN},
    StudyPhase.TECHNICAL_VALIDATION: {StudyPhase.PREREGISTRATION_FROZEN},
    StudyPhase.PREREGISTRATION_FROZEN: {StudyPhase.COLLECTION_ACTIVE},
    StudyPhase.COLLECTION_ACTIVE: {StudyPhase.COLLECTION_COMPLETE},
    StudyPhase.COLLECTION_COMPLETE: {StudyPhase.ANALYSIS_UNLOCKED},
    StudyPhase.ANALYSIS_UNLOCKED: set(),
}


#: The phases the preregistration freeze may be pressed from (derived, never separate).
FREEZE_SOURCE_PHASES = frozenset(
    phase for phase, targets in ALLOWED_TRANSITIONS.items() if StudyPhase.PREREGISTRATION_FROZEN in targets
)


class StudyStateError(RuntimeError):
    def __init__(self, code: str, message: str, *, details: dict | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.details = details or {}

    def to_dict(self) -> dict:
        return {"reason_code": self.code, "message": str(self), "details": self.details}
