from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
HELPER = ROOT / "scripts" / "startup_port_guard.ps1"
START = ROOT / "start.ps1"


pytestmark = pytest.mark.skipif(
    sys.platform != "win32", reason="PowerShell startup guard is Windows-specific"
)


def _powershell(script: str) -> subprocess.CompletedProcess[str]:
    helper_literal = str(HELPER).replace("'", "''")
    return subprocess.run(
        [
            "powershell.exe",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-Command",
            f"$ErrorActionPreference='Stop'; . '{helper_literal}'; " + script,
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )


def _json_result(script: str) -> tuple[subprocess.CompletedProcess[str], object]:
    result = _powershell(script)
    assert result.returncode == 0, result.stderr
    return result, json.loads(result.stdout.strip().splitlines()[-1])


def _process_record(
    *,
    process_id: int,
    parent_process_id: int,
    executable: str,
    command: str,
    creation_date: str,
) -> str:
    executable = executable.replace("'", "''")
    command = command.replace("'", "''")
    return (
        "[PSCustomObject]@{"
        f"ProcessId={process_id}; ParentProcessId={parent_process_id}; "
        f"ExecutablePath='{executable}'; CommandLine='{command}'; "
        f"CreationDate='{creation_date}'; StartTime=$null"
        "}"
    )


def test_requested_port_state_reports_owning_pid():
    _, state = _json_result(
        "$state = Get-EegRequestedPortState -HostAddress '127.0.0.1' -Port 8000 "
        "-ConnectionProvider { param($RequestedPort) [PSCustomObject]@{ "
        "LocalAddress='127.0.0.1'; LocalPort=$RequestedPort; OwningProcess=4242 } } "
        "-ListenerProvider { @() }; $state | ConvertTo-Json -Compress"
    )
    assert state == {
        "Available": False,
        "OwningProcessId": 4242,
        "Detection": "Get-NetTCPConnection",
    }


def test_project_backend_classification_requires_uvicorn_and_repository_evidence():
    root = str(ROOT)
    venv_python = str(ROOT / ".venv" / "Scripts" / "python.exe")
    child = _process_record(
        process_id=222,
        parent_process_id=111,
        executable=venv_python,
        command=f'"{venv_python}" -c "from multiprocessing.spawn import spawn_main"',
        creation_date="child-created",
    )
    parent = _process_record(
        process_id=111,
        parent_process_id=10,
        executable=venv_python,
        command=f'"{venv_python}" -m uvicorn main:app --host 127.0.0.1 --port 8000',
        creation_date="parent-created",
    )
    script = (
        f"$records=@{{ 222={child}; 111={parent} }}; "
        f"$owner=Resolve-EegProjectBackendOwner -ProcessId 222 -ProjectRoot '{root}' "
        "-Port 8000 -ProcessProvider { param($RequestedProcessId) "
        "$records[[int]$RequestedProcessId] }; "
        "$owner | Select-Object Classification,ListenerProcessId,TerminationProcessId,Evidence "
        "| ConvertTo-Json -Compress"
    )
    _, owner = _json_result(script)
    assert owner["Classification"] == "PROJECT_BACKEND_CONFIRMED"
    assert owner["ListenerProcessId"] == 222
    assert owner["TerminationProcessId"] == 111
    assert "repository .venv" in owner["Evidence"]


def test_generic_python_listener_is_an_unknown_port_owner():
    root = str(ROOT)
    record = _process_record(
        process_id=4242,
        parent_process_id=10,
        executable=r"C:\Python\python.exe",
        command=f'"{root}-copy\\python.exe" -m uvicorn main:app --port 8000',
        creation_date="unknown-created",
    )
    _, owner = _json_result(
        f"$record={record}; "
        f"$owner=Resolve-EegProjectBackendOwner -ProcessId 4242 -ProjectRoot '{root}' "
        "-Port 8000 -ProcessProvider { param($RequestedProcessId) "
        "if($RequestedProcessId -eq 4242){$record}else{$null} }; "
        "$owner | Select-Object Classification,ListenerProcessId,TerminationProcessId "
        "| ConvertTo-Json -Compress"
    )
    assert owner == {
        "Classification": "UNKNOWN_PORT_OWNER",
        "ListenerProcessId": 4242,
        "TerminationProcessId": None,
    }


def test_unknown_port_owner_is_reported_and_never_terminated():
    root = str(ROOT)
    record = _process_record(
        process_id=4242,
        parent_process_id=10,
        executable=r"C:\Python\python.exe",
        command=r"C:\Python\python.exe -m http.server 8000",
        creation_date="unknown-created",
    )
    result, outcome = _json_result(
        "$script:normalCalled=$false; $script:forceCalled=$false; "
        f"$record={record}; try {{ "
        f"Invoke-EegResourcePreflight -ProjectRoot '{root}' -HostAddress '127.0.0.1' "
        "-Port 8000 -ConnectionProvider { param($RequestedPort) [PSCustomObject]@{ "
        "LocalAddress='127.0.0.1'; OwningProcess=4242 } } -ListenerProvider { @() } "
        "-ProcessProvider { param($RequestedProcessId) if($RequestedProcessId -eq 4242){$record}else{$null} } "
        "-NormalTerminator { $script:normalCalled=$true } "
        "-ForceTerminator { $script:forceCalled=$true } "
        "-PortNamesProvider { throw 'COM probe must not run' } | Out-Null; $errorText=$null "
        "} catch { $errorText=$_.Exception.Message }; "
        "[PSCustomObject]@{ Error=$errorText; NormalCalled=$script:normalCalled; "
        "ForceCalled=$script:forceCalled } | ConvertTo-Json -Compress"
    )
    assert "[startup] ERROR: Port 8000 is occupied by an unknown process." in result.stdout
    assert "UNKNOWN_PORT_OWNER_AUTO_KILLED = NO" in result.stdout
    assert "PID: 4242" in result.stdout
    assert outcome["NormalCalled"] is False
    assert outcome["ForceCalled"] is False


def test_confirmed_backend_cleanup_rechecks_port_before_com_probe():
    root = str(ROOT)
    venv_python = str(ROOT / ".venv" / "Scripts" / "python.exe")
    record = _process_record(
        process_id=222,
        parent_process_id=10,
        executable=venv_python,
        command=f'"{venv_python}" -m uvicorn main:app --host 127.0.0.1 --port 8000',
        creation_date="backend-created",
    )
    result, outcome = _json_result(
        "$script:events=[System.Collections.Generic.List[string]]::new(); "
        "$script:portChecks=0; $script:alive=$true; $script:forceCalled=$false; "
        f"$record={record}; "
        "$serial=[PSCustomObject]@{ Handshake=$null; DtrEnable=$true; RtsEnable=$true; IsOpen=$false; Events=$script:events }; "
        "$serial | Add-Member ScriptMethod Open { $this.Events.Add('com_open'); $this.IsOpen=$true }; "
        "$serial | Add-Member ScriptMethod Close { $this.Events.Add('com_close'); $this.IsOpen=$false }; "
        "$serial | Add-Member ScriptMethod Dispose { $this.Events.Add('com_dispose') }; "
        f"$preflight=Invoke-EegResourcePreflight -ProjectRoot '{root}' -HostAddress '127.0.0.1' "
        "-Port 8000 -ConnectionProvider { param($RequestedPort) $script:portChecks++; "
        "$script:events.Add(('port_' + $script:portChecks)); if($script:portChecks -eq 1){ "
        "[PSCustomObject]@{ LocalAddress='127.0.0.1'; OwningProcess=222 } }else{ @() } } "
        "-ListenerProvider { @() } -ProcessProvider { param($RequestedProcessId) "
        "$script:events.Add('process_check'); if($script:alive){$record}else{$null} } "
        "-NormalTerminator { param($RequestedProcessId) $script:events.Add('normal_stop'); $script:alive=$false } "
        "-ForceTerminator { $script:forceCalled=$true } -WaitAction { } "
        "-PortNamesProvider { $script:events.Add('com_names'); @('COM3') } "
        "-SerialPortFactory { param($RequestedPortName) $script:events.Add('com_factory'); $serial }; "
        "[PSCustomObject]@{ Events=@($script:events); ForceCalled=$script:forceCalled; "
        "ComPortStatus=$preflight.ComPortStatus } | ConvertTo-Json -Compress"
    )
    assert outcome["ForceCalled"] is False
    assert outcome["ComPortStatus"] == "COM3_AVAILABLE"
    events = outcome["Events"]
    assert events.index("port_1") < events.index("normal_stop")
    assert events.index("normal_stop") < events.index("port_2")
    assert events.index("port_2") < events.index("com_names")
    assert "PORT_8000_FREE = YES" in result.stdout
    assert "[startup] COM3 is available." in result.stdout
    assert "[startup] Resource preflight PASS" in result.stdout


def test_confirmed_backend_uses_force_only_after_bounded_normal_attempt():
    record = _process_record(
        process_id=222,
        parent_process_id=10,
        executable=str(ROOT / ".venv" / "Scripts" / "python.exe"),
        command=(
            f'"{ROOT / ".venv" / "Scripts" / "python.exe"}" '
            "-m uvicorn main:app --host 127.0.0.1 --port 8000"
        ),
        creation_date="backend-created",
    )
    result, outcome = _json_result(
        "$script:alive=$true; $script:normalCalled=$false; $script:forceCalled=$false; "
        f"$record={record}; $ownership=[PSCustomObject]@{{ "
        "Classification='PROJECT_BACKEND_CONFIRMED'; TerminationProcessId=222; "
        "TerminationProcess=$record }; "
        "Stop-EegConfirmedProjectProcessTree -Ownership $ownership "
        "-ProcessProvider { if($script:alive){$record}else{$null} } "
        "-NormalTerminator { $script:normalCalled=$true } "
        "-ForceTerminator { $script:forceCalled=$true; $script:alive=$false } "
        "-WaitAction { } -WaitIterations 1; "
        "[PSCustomObject]@{ NormalCalled=$script:normalCalled; ForceCalled=$script:forceCalled } "
        "| ConvertTo-Json -Compress"
    )
    assert outcome == {"NormalCalled": True, "ForceCalled": True}
    assert "Graceful shutdown timed out" in result.stdout


def test_pid_replacement_immediately_before_force_fails_closed_without_force():
    root = str(ROOT)
    venv_python = str(ROOT / ".venv" / "Scripts" / "python.exe")
    initial = _process_record(
        process_id=4242,
        parent_process_id=10,
        executable=venv_python,
        command=f'"{venv_python}" -m uvicorn main:app --port 8000',
        creation_date="T1",
    )
    replacement = _process_record(
        process_id=4242,
        parent_process_id=10,
        executable=r"C:\Other\replacement.exe",
        command=r"C:\Other\replacement.exe --unrelated",
        creation_date="T2",
    )
    result, outcome = _json_result(
        "$script:portChecks=0; $script:processChecks=0; "
        "$script:normalPids=[System.Collections.Generic.List[int]]::new(); "
        "$script:forcePids=[System.Collections.Generic.List[int]]::new(); "
        "$script:comProbeCalled=$false; $script:preflightSucceeded=$false; "
        f"$initial={initial}; $replacement={replacement}; try {{ "
        f"Invoke-EegResourcePreflight -ProjectRoot '{root}' -HostAddress '127.0.0.1' "
        "-Port 8000 -ConnectionProvider { param($RequestedPort) $script:portChecks++; "
        "[PSCustomObject]@{ LocalAddress='127.0.0.1'; OwningProcess=4242 } } "
        "-ListenerProvider { @() } -ProcessProvider { param($RequestedProcessId) "
        "$script:processChecks++; if($script:processChecks -le 2){$initial}else{$replacement} } "
        "-NormalTerminator { param($RequestedProcessId) $script:normalPids.Add($RequestedProcessId) } "
        "-ForceTerminator { param($RequestedProcessId) $script:forcePids.Add($RequestedProcessId) } "
        "-WaitAction { } -TerminationWaitIterations 1 -PortNamesProvider { "
        "$script:comProbeCalled=$true; throw 'COM3 probe must not run' } | Out-Null; "
        "$script:preflightSucceeded=$true; $errorText=$null "
        "} catch { $errorText=$_.Exception.Message }; "
        "[PSCustomObject]@{ Error=$errorText; PortChecks=$script:portChecks; "
        "ProcessChecks=$script:processChecks; NormalPids=@($script:normalPids); "
        "ForcePids=@($script:forcePids); ComProbeCalled=$script:comProbeCalled; "
        "PreflightSucceeded=$script:preflightSucceeded } | ConvertTo-Json -Compress"
    )
    assert outcome == {
        "Error": (
            "[startup] ERROR: Port 8000 is still occupied after confirmed project "
            "backend cleanup."
        ),
        "PortChecks": 2,
        "ProcessChecks": 3,
        "NormalPids": [4242],
        "ForcePids": [],
        "ComProbeCalled": False,
        "PreflightSucceeded": False,
    }
    assert "Classification: PROJECT_BACKEND_CONFIRMED" in result.stdout
    assert "[startup] Backend exited." in result.stdout
    assert "Graceful shutdown timed out" not in result.stdout
    assert "Resource preflight PASS" not in result.stdout


def test_same_backend_surviving_graceful_and_force_fails_closed():
    root = str(ROOT)
    venv_python = str(ROOT / ".venv" / "Scripts" / "python.exe")
    record = _process_record(
        process_id=4242,
        parent_process_id=10,
        executable=venv_python,
        command=f'"{venv_python}" -m uvicorn main:app --port 8000',
        creation_date="T1",
    )
    result, outcome = _json_result(
        "$script:portChecks=0; $script:processChecks=0; $script:checksAtForce=-1; "
        "$script:normalPids=[System.Collections.Generic.List[int]]::new(); "
        "$script:forcePids=[System.Collections.Generic.List[int]]::new(); "
        "$script:comProbeCalled=$false; $script:preflightSucceeded=$false; "
        f"$record={record}; try {{ "
        f"Invoke-EegResourcePreflight -ProjectRoot '{root}' -HostAddress '127.0.0.1' "
        "-Port 8000 -ConnectionProvider { param($RequestedPort) $script:portChecks++; "
        "[PSCustomObject]@{ LocalAddress='127.0.0.1'; OwningProcess=4242 } } "
        "-ListenerProvider { @() } -ProcessProvider { param($RequestedProcessId) "
        "$script:processChecks++; $record } "
        "-NormalTerminator { param($RequestedProcessId) $script:normalPids.Add($RequestedProcessId) } "
        "-ForceTerminator { param($RequestedProcessId) $script:checksAtForce=$script:processChecks; "
        "$script:forcePids.Add($RequestedProcessId) } -WaitAction { } "
        "-TerminationWaitIterations 1 -PortNamesProvider { $script:comProbeCalled=$true; "
        "throw 'COM3 probe must not run' } | Out-Null; $script:preflightSucceeded=$true; "
        "$errorText=$null } catch { $errorText=$_.Exception.Message }; "
        "[PSCustomObject]@{ Error=$errorText; PortChecks=$script:portChecks; "
        "ProcessChecks=$script:processChecks; ChecksAtForce=$script:checksAtForce; "
        "NormalPids=@($script:normalPids); ForcePids=@($script:forcePids); "
        "ComProbeCalled=$script:comProbeCalled; PreflightSucceeded=$script:preflightSucceeded } "
        "| ConvertTo-Json -Compress"
    )
    assert outcome == {
        "Error": "[startup] ERROR: Confirmed project backend PID 4242 did not exit.",
        "PortChecks": 1,
        "ProcessChecks": 4,
        "ChecksAtForce": 3,
        "NormalPids": [4242],
        "ForcePids": [4242],
        "ComProbeCalled": False,
        "PreflightSucceeded": False,
    }
    assert "Classification: PROJECT_BACKEND_CONFIRMED" in result.stdout
    assert "Graceful shutdown timed out" in result.stdout
    assert "Resource preflight PASS" not in result.stdout


def test_com_probe_reports_available_without_writing_or_configuring_device():
    _, outcome = _json_result(
        "$script:events=[System.Collections.Generic.List[string]]::new(); "
        "$serial=[PSCustomObject]@{ Handshake=$null; DtrEnable=$true; RtsEnable=$true; IsOpen=$false; Events=$script:events }; "
        "$serial | Add-Member ScriptMethod Open { $this.Events.Add('open'); $this.IsOpen=$true }; "
        "$serial | Add-Member ScriptMethod Close { $this.Events.Add('close'); $this.IsOpen=$false }; "
        "$serial | Add-Member ScriptMethod Dispose { $this.Events.Add('dispose') }; "
        "$state=Test-EegComPortAvailability -PortName 'COM3' -PortNamesProvider { @('COM3') } "
        "-SerialPortFactory { param($RequestedPortName) $serial }; "
        "[PSCustomObject]@{ Status=$state.Status; Events=@($script:events); "
        "DtrEnable=$serial.DtrEnable; RtsEnable=$serial.RtsEnable } | ConvertTo-Json -Compress"
    )
    assert outcome == {
        "Status": "COM3_AVAILABLE",
        "Events": ["open", "close", "dispose"],
        "DtrEnable": False,
        "RtsEnable": False,
    }


def test_busy_com_probe_fails_closed_without_killing_any_process():
    root = str(ROOT)
    result, outcome = _json_result(
        "$serial=[PSCustomObject]@{ Handshake=$null; DtrEnable=$true; RtsEnable=$true; IsOpen=$false }; "
        "$serial | Add-Member ScriptMethod Open { throw [System.UnauthorizedAccessException]::new('access denied') }; "
        "$serial | Add-Member ScriptMethod Close { }; $serial | Add-Member ScriptMethod Dispose { }; "
        f"try {{ Invoke-EegResourcePreflight -ProjectRoot '{root}' -HostAddress '127.0.0.1' "
        "-Port 8000 -ConnectionProvider { @() } -ListenerProvider { @() } "
        "-PortNamesProvider { @('COM3') } -SerialPortFactory { $serial } | Out-Null; "
        "$errorText=$null } catch { $errorText=$_.Exception.Message }; "
        "[PSCustomObject]@{ Error=$errorText } | ConvertTo-Json -Compress"
    )
    assert "COM3_BUSY" in result.stdout
    assert "UNKNOWN_COM3_OWNER_AUTO_KILLED = NO" in result.stdout
    assert (
        "COM3 is busy and its owner cannot be safely identified as this project"
        in outcome["Error"]
    )


def test_com3_busy_after_confirmed_backend_cleanup_fails_closed_in_order():
    root = str(ROOT)
    venv_python = str(ROOT / ".venv" / "Scripts" / "python.exe")
    record = _process_record(
        process_id=4242,
        parent_process_id=10,
        executable=venv_python,
        command=f'"{venv_python}" -m uvicorn main:app --port 8000',
        creation_date="T1",
    )
    result, outcome = _json_result(
        "$script:events=[System.Collections.Generic.List[string]]::new(); "
        "$script:portChecks=0; $script:alive=$true; "
        "$script:normalPids=[System.Collections.Generic.List[int]]::new(); "
        "$script:forcePids=[System.Collections.Generic.List[int]]::new(); "
        "$script:preflightSucceeded=$false; "
        f"$record={record}; try {{ "
        f"Invoke-EegResourcePreflight -ProjectRoot '{root}' -HostAddress '127.0.0.1' "
        "-Port 8000 -ConnectionProvider { param($RequestedPort) $script:portChecks++; "
        "$script:events.Add(('port_' + $script:portChecks)); if($script:portChecks -eq 1){ "
        "[PSCustomObject]@{ LocalAddress='127.0.0.1'; OwningProcess=4242 } }else{ @() } } "
        "-ListenerProvider { @() } -ProcessProvider { param($RequestedProcessId) "
        "$script:events.Add('process_check'); if($script:alive){$record}else{$null} } "
        "-NormalTerminator { param($RequestedProcessId) $script:events.Add('normal_stop'); "
        "$script:normalPids.Add($RequestedProcessId); $script:alive=$false } "
        "-ForceTerminator { param($RequestedProcessId) $script:events.Add('force_stop'); "
        "$script:forcePids.Add($RequestedProcessId) } -WaitAction { } "
        "-PortNamesProvider { $script:events.Add('com_names'); @('COM3') } "
        "-SerialPortFactory { param($RequestedPortName) $script:events.Add('com_open_attempt'); "
        "throw [System.UnauthorizedAccessException]::new('access denied') } | Out-Null; "
        "$script:preflightSucceeded=$true; $errorText=$null "
        "} catch { $errorText=$_.Exception.Message }; "
        "[PSCustomObject]@{ Error=$errorText; Events=@($script:events); "
        "NormalPids=@($script:normalPids); ForcePids=@($script:forcePids); "
        "PreflightSucceeded=$script:preflightSucceeded } | ConvertTo-Json -Compress"
    )
    assert (
        "COM3 is busy and its owner cannot be safely identified as this project"
        in outcome["Error"]
    )
    assert outcome["NormalPids"] == [4242]
    assert outcome["ForcePids"] == []
    assert outcome["PreflightSucceeded"] is False
    events = outcome["Events"]
    assert events.index("port_1") < events.index("normal_stop")
    assert events.index("normal_stop") < events.index("port_2")
    assert events.index("port_2") < events.index("com_names")
    assert events.index("com_names") < events.index("com_open_attempt")
    assert "PORT_8000_FREE = YES" in result.stdout
    assert "COM3 probe: COM3_BUSY" in result.stdout
    assert "UNKNOWN_COM3_OWNER_AUTO_KILLED = NO" in result.stdout
    assert "Resource preflight PASS" not in result.stdout


def test_missing_com3_is_logged_but_is_not_ownership_contention():
    root = str(ROOT)
    result, outcome = _json_result(
        f"$state=Invoke-EegResourcePreflight -ProjectRoot '{root}' -HostAddress '127.0.0.1' "
        "-Port 8000 -ConnectionProvider { @() } -ListenerProvider { @() } "
        "-PortNamesProvider { @('COM4') }; $state | ConvertTo-Json -Compress"
    )
    assert outcome["ComPortStatus"] == "COM3_NOT_PRESENT"
    assert "COM3 is not present; no serial owner is active" in result.stdout
    assert "Resource preflight PASS" in result.stdout


def test_start_script_runs_resource_preflight_before_uvicorn():
    startup_source = START.read_text(encoding="utf-8")
    helper_source = HELPER.read_text(encoding="utf-8")
    preflight_index = startup_source.index("Invoke-EegResourcePreflight")
    uvicorn_index = startup_source.index("& $python @uvicornArgs")
    assert preflight_index < uvicorn_index
    assert '-ComPort "COM3"' in startup_source
    assert "PROJECT_BACKEND_CONFIRMED" in helper_source
    assert "UNKNOWN_PORT_OWNER" in helper_source
    assert "UNKNOWN_PORT_OWNER_AUTO_KILLED = NO" in helper_source
    assert "UNKNOWN_COM3_OWNER_AUTO_KILLED = NO" in helper_source
    assert ".Write(" not in helper_source
    assert ".WriteLine(" not in helper_source
