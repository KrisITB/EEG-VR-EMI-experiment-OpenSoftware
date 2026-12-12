"""Run-check redesign B, phase 7 step (a): the operator texts that said Arm /
Re-arm now say "the pre-run checks" / "Resume" (PM ruling 2026-11-17; the human
researcher's naming: "removing arm, and integrating its tests into pre-run";
"Re-arm and resume" becomes "Resume"). The buttons and the '#armStatusBanner'
'Armed' text are step (b), later.

The D-90 automatic retry decides on server texts. This file PINS that the
rewording cannot change what it retries:

1. every reworded text (old and new, server and static) classifies the same
   under ``classify_retry_cause`` (for every reason code below), the power-cycle
   rule, the contact-QC rule and the attempt-table rule code;
2. no text needle those classifiers match on contains a renamed word, so a later
   rewording of Arm / Re-arm / pre-run / Resume cannot move a decision either;
3. the one text match that did read "Arm" (the Arm lock busy, automatic
   recovery) is now keyed on a stable reason code, the old text still
   recognised during the transition.
"""

from __future__ import annotations

import ast
import inspect
import re
import textwrap

import pytest

from eeg import campaign_attempt_table, campaign_auto_recovery, campaign_auto_retry
from eeg.campaign_auto_retry import (
    LEGACY_POWER_CYCLE_TEXT,
    POWER_CYCLE_TEXT,
    classify_retry_cause,
    is_contact_qc_failure,
    is_impedance_non_evaluable,
    needs_power_cycle,
    with_power_cycle_instruction,
)

pytestmark = pytest.mark.tier1

REWORDED = (
    # D-162 (A3): wording that sent the operator to someone else.
    ('eeg/contracts/purpose.py',
     "is the same EEG board. That needs the human researcher's decision.",
     'is the same EEG board. Stop here and note the time; everything recorded so far is kept.'),
    ('eeg/contracts/purpose.py',
     "Reconnecting the board does not change a saved record; that needs the human researcher's decision.",
     'Reconnecting the board does not change a saved record. Stop here and note the time; everything recorded so far is kept.'),
    ('eeg/eeg_preflight.py',
     'Stop: the phantom contact policy record could not be read -- report this to the crew; do not start a Run until it is restored',
     'The phantom contact policy record could not be read, so no Run can start. Stop here and note the time; everything recorded so far is kept'),
    ('eeg/eeg_preflight.py',
     'Run the pre-run checks again; if it happens again, stop and report the server log.',
     'Run the pre-run checks again. If it happens again, stop here and note the time; everything recorded so far is kept.'),
    ('eeg/protocol_execution/post_scan_not_valid.py',
     'Stop and report it to the PM before going on.',
     'Stop here and note the time; everything recorded so far is kept.'),
    ('eeg/protocols/run_manager.py',
     "Restart the server, or ask for support. The Run's recorded data are kept.",
     'Restart the server. If this message comes back, stop here and note the time; everything recorded so far is kept.'),
    ('vr/quest_control.py',
     'Run Link Diagnostics and share the output, or the package may need a different approach on this build.',
     "Run Link Diagnostics to see the headset's state, then press Disable Quest Link again. If Link still cannot be disabled, stop here and note the time; everything recorded so far is kept."),
    ('static/protocol_status.js',
     'then tell the human researcher if the cause is not clear.',
     'If the cause is not clear there: Stop here and note the time; everything recorded so far is kept.'),
    ('eeg/acquisition/main_collection.py',
     'An Arm is in progress, so the collection cannot be ended. Wait for it to ',
     'The pre-run checks are in progress, so the collection cannot be ended. Wait for them to '),
    ('eeg/campaign.py',
     'confirm it. Each Start and each Re-arm and resume needs a fresh confirmation.',
     'confirm it. Each Start and each Resume needs a fresh confirmation.'),
    ('eeg/campaign.py',
     "(Preparation step 2), then press 'Re-arm and resume' (the next Run does its own contact check at its start).",
     "(Preparation step 2), then press 'Resume' (the next Run does its own contact check at its start)."),
    ('eeg/campaign.py',
     'Re-arm and resume runs the full Arm checks and continues from ',
     'Resume runs all the pre-run checks and continues from '),
    ('eeg/campaign.py',
     ' Fix the cause (for example free disk space), then press Re-arm and resume. ',
     ' Fix the cause (for example free disk space), then press Resume. '),
    ('eeg/campaign.py',
     'A campaign is paused. Use Re-arm and resume to continue it, or ',
     'A campaign is paused. Use Resume to continue it, or '),
    ('eeg/campaign.py',
     'it first (Pause after this pair) and confirm before the next Re-arm and resume.',
     'it first (Pause after this pair) and confirm before the next Resume.'),
    ('eeg/campaign.py',
     'then press Arm to start a new campaign.',
     'then start a new campaign.'),
    ('eeg/campaign.py',
     'continue on a new Arm.',
     'be resumed.'),
    ('eeg/campaign.py',
     'continue on a new Arm.',
     'be resumed.'),
    ('eeg/campaign.py',
     'and press Re-arm again; otherwise End this campaign.',
     'and press Resume again; otherwise End this campaign.'),
    ('eeg/campaign.py',
     'campaign cannot continue on a new Arm.',
     'campaign cannot be resumed.'),
    ('eeg/campaign.py',
     "Re-arm and resume is only valid from paused, not {self._state['state']}.",
     "Resume is only valid from paused, not {self._state['state']}."),
    ('eeg/campaign.py',
     ' Arm cannot clear it.',
     ' Resume cannot clear it.'),
    ('eeg/campaign.py',
     'scan first; Arm cannot clear it.',
     'scan first; Resume cannot clear it.'),
    ('eeg/campaign.py',
     'stays paused and nothing was started. Free disk space, then press Re-arm and resume.',
     'stays paused and nothing was started. Free disk space, then press Resume.'),
    ('eeg/campaign.py',
     'Press Re-arm and resume to record them.',
     'Press Resume to record them.'),
    ('eeg/campaign.py',
     'the headset placement must be confirmed by a person before a re-arm',
     'the headset placement must be confirmed by a person before a resume'),
    ('eeg/campaign.py',
     'The pair state is {pair}. Re-arm and resume re-runs the readiness checks and continues.',
     'The pair state is {pair}. Resume re-runs the pre-run checks and continues.'),
    ('eeg/campaign_auto_recovery.py',
     'the Arm Restart would reset the pair state ({hazard}), which would weaken ',
     'restarting the pre-run checks would reset the pair state ({hazard}), which would weaken '),
    ('eeg/campaign_auto_recovery.py',
     'reasonan Arm is in progress',
     'reasonthe pre-run checks are in progress'),
    ('eeg/campaign_auto_recovery.py',
     'the Arm could not be restarted',
     'the pre-run checks could not be restarted'),
    ('eeg/campaign_auto_retry.py',
     'off and on, set EEG back to Real, then press Re-arm and resume. The app does not retry ',
     'off and on, set EEG back to Real, then press Resume. The app does not retry '),
    ('eeg/campaign_auto_retry.py',
     'resets the Arm attempt count only (the pair state and the slot are kept)mainrestarts the Arm',
     'resets the pre-run checks attempt count only (the pair state and the slot are kept)mainrestarts the pre-run checks'),
    ('eeg/campaign_auto_retry.py',
     'This recovery {what}, which refills the 3 Arm attempts; at most {max_retries} automatic retries are made, so at most {max_retries} Arm resets and {max_retries} Arms in this streak.',
     'This recovery {what}, which refills the 3 pre-run checks attempts; at most {max_retries} automatic retries are made, so at most {max_retries} resets and {max_retries} runs of the pre-run checks in this streak.'),
    ('eeg/campaign_auto_retry.py',
     'Each automatic re-arm that fails uses one of the 3 Arm attempts.',
     'Each automatic run of the pre-run checks that fails uses one of its 3 attempts.'),
    ('eeg/cyton_registers.py',
     'TECHNICAL_VALIDATIONRe-arm and resumeMAIN_EXPERIMENTRe-arm and resume',
     'TECHNICAL_VALIDATIONResumeMAIN_EXPERIMENTResume'),
    ('eeg/eeg_preflight.py',
     'this to the crew; do not Arm until it is restored',
     'this to the crew; do not start a Run until it is restored'),
    ('eeg/eeg_preflight.py',
     'sending. Press Arm again; if it happens again, stop and report the ',
     'sending. Run the pre-run checks again; if it happens again, stop and report the '),
    ('eeg/eeg_preflight.py',
     'actionPress Arm again',
     'actionRun the pre-run checks again'),
    ('eeg/eeg_preflight.py',
     'Electrode contact is not required at Arm: each Run checks its own ',
     'Electrode contact is not required by the pre-run checks: each Run checks its own '),
    ('eeg/eeg_preflight.py',
     'The marker/AUX transport has no live pre-Arm verification ',
     'The marker/AUX transport has no live pre-run verification '),
    ('eeg/eeg_preflight.py',
     'messagemarker/AUX path not yet checked — Arm checks it on press',
     'messagemarker/AUX path not yet checked — the pre-run checks check it'),
    ('eeg/eeg_preflight.py',
     '— Arm checks it on press.',
     '— the pre-run checks check it.'),
    ('eeg/investigator_validation.py',
     'for campaign {campaign_id} at Re-arm',
     'for campaign {campaign_id} at Resume'),
    ('eeg/pair_recovery.py',
     'labelRe-arm and resume (re-collect both Runs of the pair through ordinary admission)',
     'labelResume (re-collect both Runs of the pair through ordinary admission)'),
    ('eeg/protocol_execution/post_scan_not_valid.py',
     'boundary contact block is active. Resume, Re-arm and the next Run stay refused. ',
     'boundary contact block is active. Resume and the next Run stay refused. '),
    ('eeg/protocol_start_service.py',
     'stop at its first refresh check. Nothing was started and nothing was sent to the headset. Arm for a ',
     'stop at its first refresh check. Nothing was started and nothing was sent to the headset. Run the pre-run checks for a '),
    ('eeg/protocol_start_service.py',
     "The frozen Arm manifest was not armed for purpose 'main' -- Main admission requires a Main Arm.",
     "The frozen pre-run checks session was not made for purpose 'main' -- Main admission requires the Main pre-run checks."),
    ('eeg/protocol_start_service.py',
     "The Arm manifest's config_fingerprint does not match the live study configuration -- re-Arm before Main.",
     "The pre-run checks session's config_fingerprint does not match the live study configuration -- run the pre-run checks again before Main."),
    ('eeg/protocol_start_service.py',
     'No Arm manifest is frozen for this session -- Arm must reach Armed before Run collection may begin.',
     'No pre-run checks session is frozen -- the pre-run checks must pass before Run collection may begin.'),
    ('eeg/protocol_start_service.py',
     '(neither the frozen Arm session manifest nor ',
     '(neither the frozen pre-run checks session nor '),
    ('eeg/protocols/run_manager.py',
     'Run does. Use the EEG emulator for a rehearsal, or Arm for a hardware system test. ',
     'Run does. Use the EEG emulator for a rehearsal, or run the pre-run checks for a hardware system test. '),
    ('eeg/rearm_refusal_text.py',
     'configuration, which a Re-arm of this campaign refuses, and the quality-limits ',
     'configuration, which a Resume of this campaign refuses, and the quality-limits '),
    ('eeg/rearm_refusal_text.py',
     'already on record. Sign the protocol again on Preparation, then press Re-arm. ',
     'already on record. Sign the protocol again on Preparation, then press Resume. '),
    ('eeg/acquisition/main_collection.py',
     'Press Re-arm and resume to continue with the next Run.',
     'Press Resume to continue with the next Run.'),
    ('eeg/campaign.py',
     'Press Re-arm and resume to continue with the next Run.',
     'Press Resume to continue with the next Run.'),
    ('eeg/routes_campaign.py',
     'press Re-arm and resume',
     'press Resume'),
    ('eeg/routes_campaign.py',
     'then press Re-arm and resume.",',
     'then press Resume.",'),
    ('eeg/routes_campaign.py',
     'discard the Arm the running campaign uses. To stop, press "Pause after this pair" in the campaign panel; once it has paused, Re-arm and resume, or End the campaign.',
     'discard the pre-run checks session the running campaign uses. To stop, press "Pause after this pair" in the campaign panel; once it has paused, Resume it, or End the campaign.'),
    ('eeg/routes_campaign.py',
     'would discard the Arm the running collection uses. Pause or stop the ',
     'would discard the pre-run checks session the running collection uses. Pause or stop the '),
    ('eeg/routes_campaign.py',
     'Arm for that purpose (not {purpose!r}) to continue it, or End this ',
     'Run the pre-run checks for that purpose (not {purpose!r}) to continue it, or End this '),
    ('eeg/routes_campaign.py',
     'This session was armed for a rehearsal. A campaign runs under a hardware system test Arm (or Main); a rehearsal Run is started ',
     "This session's pre-run checks were made for a rehearsal. A campaign runs under hardware system test (or Main) pre-run checks; a rehearsal Run is started "),
    ('eeg/routes_campaign.py',
     'errorA Main Run (or an Arm) is in progress, so the collection cannot be ended. ',
     'errorA Main Run (or its pre-run checks) is in progress, so the collection cannot be ended. '),
    ('eeg/routes_diagnostics_calibration_qc.py',
     'recording cannot run now. End campaign or Re-arm and resume first.',
     'recording cannot run now. End campaign or Resume first.'),
    ('eeg/routes_pre_run.py',
     'actionSet a valid session purpose before pressing Arm',
     'actionSet a valid session purpose before the pre-run checks'),
    ('eeg/routes_pre_run.py',
     'To continue, press "Re-arm and resume" on the Run page.',
     'To continue, press "Resume" on the Campaign page.'),
    ('eeg/routes_pre_run.py',
     'Not needed to Arm: each Run checks the headset at its start. ',
     'Not needed by the pre-run checks: each Run checks the headset at its start. '),
    ('eeg/routes_pre_run.py',
     'errorAn Arm is in progress; the Headset response check cannot run now.',
     'errorThe pre-run checks are in progress; the Headset response check cannot run now.'),
    ('eeg/routes_settings.py',
     'messageSaved. This change is now live for the next Arm.',
     'messageSaved. This change is now live for the next pre-run checks.'),
    ('eeg/run_start_purpose.py',
     'This session was armed for a {_PLAIN[frozen]} ({expected.value}) but {action} records {wanted.value}. Nothing was changed. Press Restart on the Arm page and Arm for a matching purpose.',
     "This session's pre-run checks were made for a {_PLAIN[frozen]} ({expected.value}) but {action} records {wanted.value}. Nothing was changed. Press Restart on the Campaign page, then run the pre-run checks for a matching purpose."),
    ('eeg/run_start_purpose.py',
     'The acquisition purpose left over from an earlier Arm ({selected}) does not match this Arm ({_PLAIN[frozen]}, {wanted.value}). Nothing was changed. Press Restart on the Arm page and Arm again.',
     'The acquisition purpose left over from earlier pre-run checks ({selected}) does not match these pre-run checks ({_PLAIN[frozen]}, {wanted.value}). Nothing was changed. Press Restart on the Campaign page, then run the pre-run checks again.'),
    ('eeg/tv_rerecord.py',
     'after you Re-arm and resumenext, after you Re-arm and press Continue',
     'after you Resumenext, after you run the pre-run checks and press Resume'),
    ('eeg/arm_sequence.py',
     'cannot be frozen. Arm is refused.',
     'cannot be frozen. The pre-run checks do not pass.'),
    ('eeg/arm_sequence.py',
     'this Arm attempt -- this required step cannot be evaluated, so Arm is refused.',
     'this pre-run checks attempt -- this required step cannot be evaluated, so the pre-run checks do not pass.'),
    ('eeg/arm_sequence.py',
     'Digest reverification has no evaluator wired for this Arm attempt -- this required step cannot be evaluated, so Arm is refused.',
     'Digest reverification has no evaluator wired for this pre-run checks attempt -- this required step cannot be evaluated, so the pre-run checks do not pass.'),
    ('eeg/arm_sequence.py',
     '{name} has no evaluator wired for this Arm attempt -- this required step cannot be evaluated, so Arm is refused.',
     '{name} has no evaluator wired for this pre-run checks attempt -- this required step cannot be evaluated, so the pre-run checks do not pass.'),
    ('eeg/arm_sequence.py',
     'EEG board identity does not match the identity frozen at Arm',
     'EEG board identity does not match the identity frozen by the pre-run checks'),
    ('eeg/arm_sequence.py',
     'Quest headset serial does not match the identity frozen at Arm',
     'Quest headset serial does not match the identity frozen by the pre-run checks'),
    ('eeg/arm_sequence.py',
     'EEG firmware identity does not match the identity frozen at Arm',
     'EEG firmware identity does not match the identity frozen by the pre-run checks'),
    ('eeg/arm_sequence.py',
     'Software runtime does not match the runtime frozen at Arm',
     'Software runtime does not match the runtime frozen by the pre-run checks'),
    ('eeg/arm_sequence.py',
     'Configuration changed since Arm (frozen {manifest.config_fingerprint} / live <unavailable>) -- re-Arm',
     'Configuration changed since the pre-run checks (frozen {manifest.config_fingerprint} / live <unavailable>) -- run the pre-run checks again'),
    ('eeg/arm_sequence.py',
     'Configuration changed since Arm (frozen {manifest.config_fingerprint} / live {live_config_fingerprint}) -- re-Arm',
     'Configuration changed since the pre-run checks (frozen {manifest.config_fingerprint} / live {live_config_fingerprint}) -- run the pre-run checks again'),
    ('eeg/routes_arm.py',
     'recorded as UNKNOWN. Arm is allowed. This will be written into the ',
     'recorded as UNKNOWN. The pre-run checks allow it. This will be written into the '),
    ('eeg/routes_arm.py',
     'The headset response check is not required at Arm: each Run checks the headset at its ',
     'The headset response check is not required by the pre-run checks: each Run checks the headset at its '),
    ('eeg/routes_arm.py',
     'reverification cannot be evaluated, so Arm is refused.',
     'reverification cannot be evaluated, so the pre-run checks do not pass.'),
    ('eeg/routes_arm.py',
     '({type(exc).__name__}: {exc}) -- Arm is refused.',
     '({type(exc).__name__}: {exc}) -- the pre-run checks do not pass.'),
    ('eeg/routes_arm.py',
     'Arm is already in progress -- wait for it to finish.',
     'The pre-run checks are already in progress -- wait for them to finish.'),
    ('eeg/routes_arm.py',
     'Arm is in progress -- wait for it to finish, then press Restart.',
     'The pre-run checks are in progress -- wait for them to finish, then press Restart.'),
    ('eeg/campaign_auto_recovery.py',
     'an Arm is in progress',
     'the pre-run checks are in progress'),
    ('eeg/campaign_auto_recovery.py',
     'the Arm state could not be read',
     'the pre-run checks state could not be read'),
    ('static/modules/core/api_and_help.js',
     'Select Real or press Connect headset before the next Arm.`',
     "Select Real or press Connect headset before the next Run's pre-run checks.`"),
    ('static/modules/features/aliasing.js',
     'Re-arm and resume — same slot, fresh attempt from epoch 1',
     'Resume — same slot, fresh attempt from epoch 1'),
    ('static/modules/features/aliasing.js',
     'Both Runs of its reversal pair must be repeated. Re-arm and resume will not do this.',
     'Both Runs of its reversal pair must be repeated. Resume will not do this.'),
    ('static/modules/features/aliasing.js',
     '${mainCollectionPairRepeatFrom(state)}. Re-arm and resume will not do this.',
     '${mainCollectionPairRepeatFrom(state)}. Resume will not do this.'),
    ('static/modules/features/aliasing.js',
     'Reapply gel, wait for the warning to clear, then press Re-arm and resume.',
     'Reapply gel, wait for the warning to clear, then press Resume.'),
    ('static/modules/features/aliasing.js',
     "Start Main with Arm and Start at the top of this page.'",
     "Start Main with Start at the top of this page.'"),
    ('static/modules/features/aliasing.js',
     "Start Main with Arm and Start at the top of the Run page. (main_start_not_from_this_panel)'",
     "Start Main with Start at the top of the Campaign page. (main_start_not_from_this_panel)'"),
    ('static/modules/features/aliasing.js',
     "or Connect both devices on Preparation step 2) before Arm.'",
     "or Connect both devices on Preparation step 2) before the pre-run checks.'"),
    ('static/modules/features/data_library.js',
     'This pair is already waiting to be recorded again. Re-arm and continue the campaign.',
     'This pair is already waiting to be recorded again. Resume the campaign.'),
    ('static/modules/features/data_library.js',
     "'You will need to Re-arm, repeat the contact check (about 6 minutes)",
     "'You will need to run the pre-run checks again, repeat the contact check (about 6 minutes)"),
    ('static/modules/features/data_library.js',
     "so this pair is recorded after you Re-arm and resume.'",
     "so this pair is recorded after you Resume.'"),
    ('static/modules/features/data_library.js',
     "so this pair is recorded next after you Re-arm and press Continue.'",
     "so this pair is recorded next after you run the pre-run checks and press Resume.'"),
    ('static/modules/features/pre_run_campaign.js',
     'Paused: use Re-arm and resume',
     'Paused: use Resume'),
    ('static/modules/features/pre_run_campaign.js',
     'It continues only through Re-arm and resume in the Arm area above.',
     'It continues only through Resume in the Arm area above.'),
    ('static/modules/features/pre_run_campaign.js',
     'record a fresh boundary scan, then Re-arm and resume. Re-arm only works once that scan passes;',
     'record a fresh boundary scan, then Resume. Resume only works once that scan passes;'),
    ('static/modules/features/pre_run_campaign.js',
     "button below. Re-arm and resume will NOT do this for you.'",
     "button below. Resume will NOT do this for you.'"),
    ('static/modules/features/pre_run_campaign.js',
     'check the reason above, then Re-arm and resume.Re-arm and resume.',
     'check the reason above, then Resume.Resume.'),
    ('static/modules/features/pre_run_campaign.js',
     'Use Re-arm and resume to record both Runs again${againText}.`',
     'Use Resume to record both Runs again${againText}.`'),
    ('static/modules/features/pre_run_campaign.js',
     "recorded again from its first Run when you use Re-arm and resume. '",
     "recorded again from its first Run when you use Resume. '"),
    ('static/modules/features/pre_run_campaign.js',
     "you can then use Re-arm and resume to record both Runs again. '",
     "you can then use Resume to record both Runs again. '"),
    ('static/modules/features/pre_run_campaign.js',
     "Use Re-arm and resume to record the pair again from its first Run.'",
     "Use Resume to record the pair again from its first Run.'"),
    ('static/modules/features/pre_run_campaign.js',
     "Check the status above, then use Re-arm and resume to continue.'",
     "Check the status above, then use Resume to continue.'"),
    ('static/modules/features/pre_run_campaign.js',
     "(kept, not deleted). Use Re-arm and resume to record both Runs again.'",
     "(kept, not deleted). Use Resume to record both Runs again.'"),
    ('static/modules/features/pre_run_campaign.js',
     "Repeat the failed pair first (see the button above), then Re-arm and resume.'",
     "Repeat the failed pair first (see the button above), then Resume.'"),
    ('static/modules/features/pre_run_campaign.js',
     'Re-arm and resume this campaign?\n\n',
     'Resume this campaign?\n\n'),
    ('static/modules/features/pre_run_campaign.js',
     "+ 'Every Arm check will run again from the start.",
     "+ 'Every pre-run check will run again from the start."),
    ('static/modules/features/pre_run_campaign.js',
     "+ 'Once Arm passes, recording starts for real,",
     "+ 'Once the pre-run checks pass, recording starts for real,"),
    ('static/modules/features/pre_run_campaign.js',
     'To continue: press Arm, then Re-arm and resume.',
     'To continue: press Arm, then Resume.'),
    ('static/modules/features/pre_run_campaign.js',
     "and is recorded again when you press Re-arm and resume; '",
     "and is recorded again when you press Resume; '"),
    ('static/modules/features/pre_run_morning_after.js',
     "'You will need to Re-arm, repeat the contact check",
     "'You will need to run the pre-run checks again, repeat the contact check"),
    ('static/modules/features/pre_run_morning_after.js',
     "'you Re-arm and press Continue; otherwise",
     "'you run the pre-run checks and press Resume; otherwise"),
    ('static/modules/features/pre_run_morning_after.js',
     ' Re-arm and repeat the contact check before they are recorded.',
     ' Run the pre-run checks and repeat the contact check before they are recorded.'),
    ('static/modules/features/pre_run_steps.js',
     'Checked at ArmChecked at Arm (Run page)Checked at ArmChecked at Arm (Run page)',
     'Checked by the pre-run checksChecked by the pre-run checks (Campaign page)Checked by the pre-run checksChecked by the pre-run checks (Campaign page)'),
    ('static/modules/features/pre_run_steps.js',
     'Checked at Arm',
     'Checked by the pre-run checks'),
    ('static/modules/features/pre_run_steps.js',
     'Not available yet in this version (the EEG preflight is run by Arm on the Run page)',
     'Not available yet in this version (the EEG preflight is run by the pre-run checks)'),
    ('static/modules/features/pre_run_steps.js',
     'Checked at Arm (Run page); needs steps 3 and 5 done first',
     'Checked by the pre-run checks (Campaign page); needs steps 3 and 5 done first'),
    ('static/modules/features/pre_run_steps.js',
     'Not available yet in this version; Arm runs the EEG preflight.',
     'Not available yet in this version; the pre-run checks run the EEG preflight.'),
    ('static/modules/features/pre_run_steps.js',
     'Needs steps 3 and 5 done first; checked at Arm.',
     'Needs steps 3 and 5 done first; checked by the pre-run checks.'),
    ('static/modules/features/pre_run_validation.js',
     'Checked at Arm',
     'Checked by the pre-run checks'),
    ('static/modules/features/seals_overview.js',
     'Checked at Arm',
     'Checked by the pre-run checks'),
    ('static/modules/features/radio_link_notice.js',
     'Set EEG back to Real, then use Re-arm and resume."',
     'Set EEG back to Real, then use Resume."'),
    ('static/modules/features/run_page_placement_confirmation.js',
     'A campaign is running. Pause it to confirm for the next Re-arm and resume.',
     'A campaign is running. Pause it to confirm for the next Resume.'),
    ('static/settings.js',
     '"Saved. This change is now live for the next Arm. Your signature',
     '"Saved. This change is now live for the next pre-run checks. Your signature'),
    ('static/modules/features/run_page_placement_confirmation.js',
     'Re-arm and resumeStart a NEW collection',
     'ResumeStart a NEW collection'),
    ('static/index.html',
     'this pair is recorded next, after you Re-arm and press Continue.',
     'this pair is recorded next, after you run the pre-run checks and press Resume.'),
    ('static/index.html',
     'Either way you will need to Re-arm, repeat the contact check',
     'Either way you will need to run the pre-run checks again, repeat the contact check'),
    ('static/index.html',
     'Recording the pair again costs a Re-arm, a contact check',
     'Recording the pair again costs a run of the pre-run checks, a contact check'),
)

#: Reason codes a reworded text can arrive with (a pause, a refused Run start,
#: a failed campaign Start, the retryable causes the classifier also keys on).
REASON_CODES = (
    None, "", "pre_run_check_refused", "pre_run_checks_failed", "pre_run_checks_in_progress",
    "operator_pause_after_pair", "campaign_not_paused", "boundary_contact_blocked",
    "headset_not_prepared", "stream_loss", "immersive_entry_unconfirmed",
)

#: Words the rename touches (old and new).
RENAMED_WORDS = ("arm", "re-arm", "rearm", "armed", "resume", "pre-run", "pre_run")


def _verdicts(code, text):
    return (
        classify_retry_cause(code, text),
        needs_power_cycle(text),
        is_contact_qc_failure(text),
        is_impedance_non_evaluable(text),
        campaign_attempt_table._rule_code(text, "aborted", None),
        campaign_attempt_table._rule_code(text, "aborted", 12.5),
        campaign_attempt_table._rule_code(text, "reserved (no recording)", None),
    )


def test_the_list_covers_both_sides():
    files = {f for f, _old, _new in REWORDED}
    assert any(f.startswith("eeg/") for f in files) and any(f.startswith("static/") for f in files)
    for _f, old, new in REWORDED:
        assert old != new


@pytest.mark.parametrize(("path", "old", "new"), REWORDED, ids=[f"{i}:{r[0]}" for i, r in enumerate(REWORDED)])
@pytest.mark.parametrize("code", REASON_CODES)
def test_a_reworded_text_classifies_exactly_as_the_old_one(path, old, new, code):
    assert _verdicts(code, new) == _verdicts(code, old)
    # Also inside a retryable abort text: the rewording neither adds nor hides a cause.
    for lead in ("EEG stream lost. ", "Cyton SD filename acknowledgement was missing. ",
                 "Board configuration not yet confirmed. "):
        assert _verdicts(code, lead + new) == _verdicts(code, lead + old)


def _string_constants(func) -> list[str]:
    tree = ast.parse(textwrap.dedent(inspect.getsource(func)))
    return [n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)]


def _needles() -> list[str]:
    out: list[str] = []
    for func in (classify_retry_cause, is_contact_qc_failure, is_impedance_non_evaluable, needs_power_cycle,
                 campaign_attempt_table._rule_code):
        doc = inspect.getdoc(func) or ""
        out += [s for s in _string_constants(func) if s.strip() != doc.strip()]
    m = campaign_auto_retry
    out += [m._MODE_UNPROVEN_TEXT, m._PREFLIGHT_IMPEDANCE_PREFIX, m._NON_EVALUABLE_TEXT, m._SIXTEEN_CHANNELS_TEXT,
            m.VR_WHITE_ACK_TIMEOUT_BEFORE_REFRESH_VERIFICATION, m.IMMERSIVE_ENTRY_UNCONFIRMED, m.STREAM_LOSS,
            m.HEADSET_NOT_PREPARED, *m._CONTACT_WORDS, *m.NEVER_RETRIED_PAUSE_CODES]
    out += [p.pattern for p in (m._IMPEDANCE_RE, m._CHANNEL_RE, m._QUEST_REFRESH_RE, m._SD_CLOSE_SPLIT,
                                m._POWER_CYCLE_RE)]
    return out


def test_no_classifier_needle_contains_a_renamed_word():
    needles = _needles()
    assert "pre-command mode query did not prove default mode" in needles  # the audit reads the real needles
    offending = [n for n in needles
                 if any(re.search(rf"(?<![a-z]){re.escape(w)}(?![a-z])", n.lower()) for w in RENAMED_WORDS)]
    # ``operator_pause_after_run`` / ``pair_state_resume_refused`` are reason CODES
    # (matched as codes, never inside a text); nothing else may name a renamed word.
    assert set(offending) <= {"pair_state_resume_refused"}, offending


# ------------------------------------------- the lock-busy match, keyed on a code


def test_the_lock_busy_match_is_keyed_on_the_reason_code():
    from eeg.routes_arm import PRE_RUN_CHECKS_IN_PROGRESS_REASON_CODE

    busy = campaign_auto_recovery._arm_lock_busy
    assert PRE_RUN_CHECKS_IN_PROGRESS_REASON_CODE == "pre_run_checks_in_progress"
    assert busy(409, {"reason_code": "pre_run_checks_in_progress",
                      "error": "The pre-run checks are already in progress -- wait for them to finish."})
    assert busy(409, {"reason_code": "pre_run_checks_in_progress", "error": "any wording at all"})
    # The old text form (no code) is still recognised during the transition.
    assert busy(409, {"error": "Arm is already in progress -- wait for it to finish."})
    assert busy(409, {"error": "Arm is in progress -- wait for it to finish, then press Restart."})
    assert not busy(200, {"reason_code": "pre_run_checks_in_progress"})
    assert not busy(409, {"error": "The headset response check is running."})


def test_both_busy_bodies_carry_the_code():
    from eeg import routes_arm

    source = inspect.getsource(routes_arm)
    assert source.count('"reason_code": PRE_RUN_CHECKS_IN_PROGRESS_REASON_CODE,') == 2


def test_the_power_cycle_instruction_is_never_added_twice():
    reason = "Run aborted; physical_sd_close_failed"
    once = with_power_cycle_instruction(reason)
    assert once.endswith(POWER_CYCLE_TEXT) and "Resume" in POWER_CYCLE_TEXT and "Re-arm" not in POWER_CYCLE_TEXT
    assert with_power_cycle_instruction(once) == once
    saved = f"{reason} {LEGACY_POWER_CYCLE_TEXT}"  # a pause saved before the rewording
    assert with_power_cycle_instruction(saved) == saved
    assert classify_retry_cause(None, once) is classify_retry_cause(None, saved) is None


# ---------------------------------------------- [EEG] review F5 (2026-11-17)
#
# A Run start refused by a pre-run check now carries the check's own reason code
# through the campaign executor (``run_check_reason_code``). The D-90 classifier
# still sees the generic code and the same text: whatever the check's own code is
# (every check name, every reason code above, a retryable cause's own name), the
# verdicts are those of ``pre_run_check_refused`` with that text.


def _run_check_codes():
    from eeg.run_checks.registry import ACTIVE_CHECKS

    return sorted({c.name for c in ACTIVE_CHECKS} | {c for c in REASON_CODES if c} | {
        campaign_auto_retry.IMMERSIVE_ENTRY_UNCONFIRMED, "operator_abort", "boundary_contact_blocked",
    })


@pytest.mark.parametrize("run_check_reason_code", _run_check_codes())
def test_f5_the_run_checks_own_code_never_changes_a_d90_verdict(tmp_path, monkeypatch, run_check_reason_code):
    import asyncio
    from types import SimpleNamespace

    from fastapi.responses import JSONResponse

    import eeg.routes_campaign as routes_campaign
    from eeg import run_start_checks

    text = "Digest mismatch for run 3."
    body = run_start_checks.refusal_body({"stopped_by": "digest_reverify", "outcomes": [{
        "name": "digest_reverify", "message": text, "action": None, "reason_code": run_check_reason_code,
    }]})

    async def fake_start(**_kwargs):
        return JSONResponse(status_code=409, content=body)

    monkeypatch.setattr(routes_campaign, "start_protocol_use_case", fake_start)

    class _Ws:
        async def broadcast(self, message):
            return None

    state = SimpleNamespace(protocol_conductor=SimpleNamespace(is_running=lambda: False),
                            protocols=SimpleNamespace(base_dir=tmp_path, campaign_id=None))
    executor = routes_campaign.LiveCampaignExecutor(state, SimpleNamespace(is_emulator=True), _Ws(), {},
                                                    input_type="synthetic_fixture", operator_label="test")
    outcome = asyncio.run(executor.execute_run(2, {"run_count": 6}))

    assert outcome["run_check_reason_code"] == run_check_reason_code
    assert outcome["reason_code"] == "pre_run_check_refused"
    assert _verdicts(outcome["reason_code"], outcome["reason"]) == _verdicts("pre_run_check_refused", text)
