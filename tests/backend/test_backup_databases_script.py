from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest


PROJECT_ROOT = Path(__file__).resolve().parents[2]
POWERSHELL = (
    Path(os.environ.get("WINDIR", r"C:\Windows"))
    / "System32/WindowsPowerShell/v1.0/powershell.exe"
)
BACKUP = PROJECT_ROOT / "deploy/manual-windows-pg11/backup-databases.ps1"


def _literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def run_backup(
    tmp_path: Path,
    databases: list[str],
    *,
    failing_dump: str | None = None,
) -> subprocess.CompletedProcess[str]:
    listing = "\n".join(databases)
    calls = tmp_path / "calls.txt"
    script = f"""
$ErrorActionPreference = "Stop"
$env:PGPASSWORD = 'parent-value'
$calls = {_literal(str(calls))}
$invoker = {{
    param($FilePath, $ArgumentList, $WorkingDirectory)
    $tool = [IO.Path]::GetFileName($FilePath)
    if ($env:PGPASSWORD -ne 'fixture-only') {{ throw 'password not passed to child' }}
    Add-Content -LiteralPath $calls -Value ($tool + ' ' + ($ArgumentList -join ' '))
    if ($tool -eq 'psql.exe') {{
        return [pscustomobject]@{{ExitCode=0;StdOut={_literal(listing)};StdErr=''}}
    }}
    if ($tool -eq 'pg_dump.exe') {{
        $database = $ArgumentList[[array]::IndexOf($ArgumentList, '-d') + 1]
        if ($database -eq {_literal(failing_dump or "")}) {{
            return [pscustomobject]@{{ExitCode=1;StdOut='';StdErr='boom'}}
        }}
        $file = $ArgumentList[[array]::IndexOf($ArgumentList, '-f') + 1]
        [IO.File]::WriteAllText($file, "dump of $database")
        return [pscustomobject]@{{ExitCode=0;StdOut='';StdErr=''}}
    }}
    return [pscustomobject]@{{ExitCode=0;StdOut='toc';StdErr=''}}
}}
$secure = New-Object Security.SecureString
foreach ($character in 'fixture-only'.ToCharArray()) {{ $secure.AppendChar($character) }}
& {_literal(str(BACKUP))} `
    -PgBinDirectory 'C:\\nonexistent' `
    -OutputRoot {_literal(str(tmp_path / "backups"))} `
    -Password $secure `
    -NativeProcessInvoker $invoker
if ($env:PGPASSWORD -ne 'parent-value') {{ throw 'password leaked into the session' }}
"""
    return subprocess.run(
        [str(POWERSHELL), "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script],
        text=True,
        capture_output=True,
        check=False,
    )


def test_backup_dumps_control_legacy_and_every_company_with_a_manifest(tmp_path: Path):
    result = run_backup(
        tmp_path, ["sc_acme", "sc_beta_ltda", "smartcrm", "smartcrm_control"]
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "BACKUP=PASS databases=4" in result.stdout
    (folder,) = (tmp_path / "backups").iterdir()
    assert folder.name.startswith("pre-deploy-")
    manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    assert [item["database"] for item in manifest["databases"]] == [
        "sc_acme", "sc_beta_ltda", "smartcrm", "smartcrm_control"
    ]
    for item in manifest["databases"]:
        assert (folder / item["file"]).is_file()
        assert len(item["sha256"]) == 64
    calls = (tmp_path / "calls.txt").read_text(encoding="utf-8")
    assert "LIKE 'sc\\_%'" in calls
    assert calls.count("pg_restore.exe --list") == 4
    assert "fixture-only" not in calls + result.stdout + result.stderr


@pytest.mark.parametrize(
    "databases",
    [
        ["smartcrm"],  # no control database
        ["smartcrm_control", "sc_x; drop"],  # unexpected name
    ],
)
def test_backup_refuses_an_unexpected_listing(tmp_path: Path, databases: list[str]):
    result = run_backup(tmp_path, databases)

    assert result.returncode != 0
    assert not (tmp_path / "backups").exists()


def test_backup_stops_when_any_dump_fails(tmp_path: Path):
    result = run_backup(
        tmp_path, ["sc_acme", "smartcrm", "smartcrm_control"], failing_dump="smartcrm"
    )

    assert result.returncode != 0
    assert "smartcrm" in result.stderr + result.stdout
    assert "BACKUP=PASS" not in result.stdout
    (folder,) = (tmp_path / "backups").iterdir()
    assert not (folder / "manifest.json").exists()


def test_backup_script_is_packaged():
    builder = (PROJECT_ROOT / "scripts/build_manual_windows_pg11_bundle.py").read_text(
        encoding="utf-8"
    )
    assert 'Path("deploy/manual-windows-pg11/backup-databases.ps1")' in builder
