from __future__ import annotations

import importlib.util
import tomllib
import zipfile
from pathlib import Path

import pytest

from app.version import APP_VERSION


PROJECT_ROOT = Path(__file__).resolve().parents[2]


def load_builder():
    path = PROJECT_ROOT / "scripts/build_manual_windows_pg11_bundle.py"
    spec = importlib.util.spec_from_file_location("multitenant_bundle_builder", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


builder = load_builder()


def write_valid_wheels(staging: Path, _python: str = "python") -> None:
    wheelhouse = staging / "wheelhouse"
    wheelhouse.mkdir(parents=True, exist_ok=True)
    (wheelhouse / "argon2_cffi-25.1.0-py3-none-any.whl").write_bytes(b"argon2")
    (wheelhouse / "argon2_cffi_bindings-25.1.0-cp39-abi3-win_amd64.whl").write_bytes(b"bindings")


def test_runtime_collection_contains_both_lineages_and_admin_fleet_modules() -> None:
    files = {path.as_posix() for path in builder.collect_runtime_files(PROJECT_ROOT)}

    assert "migrations/env.py" in files
    assert "migrations_control/env.py" in files
    assert "alembic.ini" in files
    assert "alembic-control.ini" in files
    assert {"app/admin_cli.py", "app/fleet.py", "app/fleet_cli.py", "app/server.py"} <= files
    assert {
        "migrations/versions/a8d4e6f2b1c9_repair_tenant_deploy_state.py",
        "migrations_control/versions/d5f0a8c3e7b2_expand_account_action_throttle_buckets.py",
        "deploy/manual-windows-pg11/run-fleet-migration.ps1",
        "deploy/manual-windows-pg11/invoke-fleet-migration-task.ps1",
    } <= files


def test_runtime_collection_excludes_real_secrets_and_local_state() -> None:
    files = {path.as_posix() for path in builder.collect_runtime_files(PROJECT_ROOT)}

    assert not any(path.endswith(("server.env", ".bin", ".key")) for path in files)
    assert not any(path.startswith((".git/", ".specs/", ".venv/", "tests/")) for path in files)


def test_runtime_collection_rejects_missing_hardened_component(monkeypatch) -> None:
    monkeypatch.setattr(
        builder,
        "REQUIRED_DEPLOYMENT_FILES",
        (
            Path("app/fleet_cli.py"),
            Path("deploy/manual-windows-pg11/missing-required-script.ps1"),
        ),
    )

    with pytest.raises(FileNotFoundError, match="missing-required-script.ps1"):
        builder.collect_runtime_files(PROJECT_ROOT)


def test_wheel_contract_accepts_argon2_cp311_windows_x64_set(tmp_path: Path) -> None:
    write_valid_wheels(tmp_path)

    builder.validate_wheelhouse(tmp_path / "wheelhouse")


def test_wheel_contract_rejects_missing_argon2_distribution(tmp_path: Path) -> None:
    wheelhouse = tmp_path / "wheelhouse"
    wheelhouse.mkdir()
    (wheelhouse / "argon2_cffi_bindings-25.1.0-cp39-abi3-win_amd64.whl").write_bytes(b"bindings")

    with pytest.raises(RuntimeError, match="argon2-cffi wheel"):
        builder.validate_wheelhouse(wheelhouse)


def test_wheel_contract_rejects_non_windows_argon2_binding(tmp_path: Path) -> None:
    wheelhouse = tmp_path / "wheelhouse"
    wheelhouse.mkdir()
    (wheelhouse / "argon2_cffi-25.1.0-py3-none-any.whl").write_bytes(b"argon2")
    (wheelhouse / "argon2_cffi_bindings-25.1.0-cp39-abi3-manylinux_x86_64.whl").write_bytes(b"wrong")

    with pytest.raises(RuntimeError, match="CPython 3.11 x64"):
        builder.validate_wheelhouse(wheelhouse)


def test_build_fails_before_archive_when_argon2_wheel_is_missing(tmp_path: Path) -> None:
    def incomplete_wheels(staging: Path, _python: str) -> None:
        wheelhouse = staging / "wheelhouse"
        wheelhouse.mkdir()
        (wheelhouse / "fastapi-0.116.1-py3-none-any.whl").write_bytes(b"fastapi")

    with pytest.raises(RuntimeError, match="argon2-cffi wheel"):
        builder.build(
            PROJECT_ROOT,
            tmp_path,
            version="missing-wheel",
            wheel_downloader=incomplete_wheels,
        )

    assert not (tmp_path / "smart-crm-manual-pg11-missing-wheel.zip").exists()
    assert not (tmp_path / "smart-crm-manual-pg11-missing-wheel.zip.sha256").exists()


def test_bundle_contains_multitenant_runtime_manifest_and_no_real_secret(tmp_path: Path) -> None:
    project = tomllib.loads((PROJECT_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert project["project"]["dynamic"] == ["version"]
    assert project["tool"]["setuptools"]["dynamic"]["version"] == {
        "attr": "app.version.APP_VERSION"
    }
    assert APP_VERSION == "0.9.0"

    archive, digest_file = builder.build(
        PROJECT_ROOT,
        tmp_path,
        version="multitenant",
        wheel_downloader=write_valid_wheels,
    )

    with zipfile.ZipFile(archive) as bundle:
        names = set(bundle.namelist())
        assert {
            "MANIFEST.sha256",
            "migrations/env.py",
            "migrations_control/env.py",
            "alembic.ini",
            "alembic-control.ini",
            "app/admin_cli.py",
            "app/fleet.py",
            "app/fleet_cli.py",
            "app/repositories/activity.py",
            "app/server.py",
            "app/services/activity.py",
            "app/services/deal_automation.py",
            "app/static/index.html",
            "app/version.py",
            "migrations/versions/c7f3a9d8e2b1_add_customizable_deal_pipeline.py",
            "migrations/versions/e1c4a7b9d2f6_add_crm_activity_events.py",
            "migrations/versions/f6b1d3a8c2e4_repair_custom_field_history_redaction.py",
            "migrations/versions/a8d4e6f2b1c9_repair_tenant_deploy_state.py",
            "migrations_control/versions/d5f0a8c3e7b2_expand_account_action_throttle_buckets.py",
            "deploy/manual-windows-pg11/run-fleet-migration.ps1",
            "deploy/manual-windows-pg11/invoke-fleet-migration-task.ps1",
        } <= names
        assert not any(name.endswith(("server.env", ".bin", ".key")) for name in names)
        manifest = bundle.read("MANIFEST.sha256").decode("utf-8")
        assert "migrations_control/env.py" in manifest
        assert "migrations/versions/c7f3a9d8e2b1_add_customizable_deal_pipeline.py" in manifest
        assert "migrations/versions/e1c4a7b9d2f6_add_crm_activity_events.py" in manifest
        assert "migrations/versions/f6b1d3a8c2e4_repair_custom_field_history_redaction.py" in manifest
        assert "migrations/versions/a8d4e6f2b1c9_repair_tenant_deploy_state.py" in manifest
        assert "migrations_control/versions/d5f0a8c3e7b2_expand_account_action_throttle_buckets.py" in manifest
        assert "deploy/manual-windows-pg11/run-fleet-migration.ps1" in manifest
        assert "deploy/manual-windows-pg11/invoke-fleet-migration-task.ps1" in manifest
        assert "app/repositories/activity.py" in manifest
        assert "app/services/activity.py" in manifest
        assert "app/services/deal_automation.py" in manifest
        assert "app/static/index.html" in manifest
        assert "app/version.py" in manifest
        assert b'APP_VERSION = "0.9.0"' in bundle.read("app/version.py")
        assert "app/fleet.py" in manifest
        assert "app/fleet_cli.py" in manifest
        assert "argon2_cffi_bindings-25.1.0-cp39-abi3-win_amd64.whl" in manifest
    assert digest_file.read_text(encoding="ascii") == f"{builder.sha256(archive)}  {archive.name}\n"


def test_offline_installer_uses_only_wheelhouse_and_pinned_requirements() -> None:
    installer = (PROJECT_ROOT / "deploy/manual-windows-pg11/install-offline.ps1").read_text(encoding="utf-8")

    assert "--no-index --find-links $wheelhouse -r $requirements" in installer
    assert "requirements-runtime.txt" in installer
    assert "pip install" in installer
    assert "http://" not in installer
    assert "https://" not in installer


def test_runtime_collection_includes_smtp_deployment_files() -> None:
    files = {path.as_posix() for path in builder.collect_runtime_files(PROJECT_ROOT)}

    assert {
        "app/mail.py",
        "app/mail_cli.py",
        "app/services/account_access.py",
        "migrations/versions/b4e2c9a7d6f1_add_account_action_tokens.py",
        "deploy/manual-windows-pg11/set-smtp-password.ps1",
    } <= files
    required = {path.as_posix() for path in builder.REQUIRED_DEPLOYMENT_FILES}
    assert {
        "app/mail_cli.py",
        "migrations/versions/b4e2c9a7d6f1_add_account_action_tokens.py",
        "deploy/manual-windows-pg11/set-smtp-password.ps1",
    } <= required
    assert not any(name.endswith("smtp-password.bin") for name in files)


def test_company_creation_script_is_packaged_and_runs_only_as_the_service_account() -> None:
    files = {path.as_posix() for path in builder.collect_runtime_files(PROJECT_ROOT)}
    required = {path.as_posix() for path in builder.REQUIRED_DEPLOYMENT_FILES}
    for name in (
        "app/services/company_provisioning.py",
        "deploy/manual-windows-pg11/create-company.ps1",
    ):
        assert name in files and name in required

    script = (PROJECT_ROOT / "deploy/manual-windows-pg11/create-company.ps1").read_text(
        encoding="utf-8"
    )
    for token in (
        'GetCurrent().Name',
        '-ine "SmartCRMService"',
        "Read-SmartCrmEnvironment",
        "Get-SmartCrmSmtpEnvironmentKeys",
        "app.admin_cli create-company",
        "app.admin_cli set-provisioner-secret",
        "CREATE_COMPANY=PASS",
        "PROVISIONER_SECRET=PASS",
    ):
        assert token in script, token
    # Never the legacy BRBots database password, never a secret on the command line.
    assert "SMART_CRM_DB_PASSWORD" not in script
    assert "smartcrm_provisioner:" not in script

    readme = (PROJECT_ROOT / "deploy/manual-windows-pg11/LEIA-ME.md").read_text(encoding="utf-8")
    section = readme.split("## 10. Proximas empresas", 1)[1]
    for token in (
        "CREATE ROLE smartcrm_provisioner LOGIN CREATEDB CREATEROLE NOSUPERUSER;",
        "GRANT smartcrm_tenants TO smartcrm_provisioner WITH ADMIN OPTION;",
        "host sameuser +smartcrm_tenants 127.0.0.1/32 md5",
        "host sameuser +smartcrm_tenants 0.0.0.0/0 reject",
        "-StoreProvisionerSecret",
        "PROVISIONER_SECRET=PASS",
        "CREATE_COMPANY=PASS slug=acme",
        "company_already_in_use",
        "pg_reload_conf",
    ):
        assert token in section, token
