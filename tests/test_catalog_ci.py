import json
import sys
from pathlib import Path

import pytest

from scripts import validate_json

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github/workflows"
DEPLOY = (WORKFLOWS / "catalog-worker.yml").read_text(encoding="utf-8")


def test_validation_inputs_trigger_pull_request_checks():
    paths = (WORKFLOWS / "catalog-validation.yml").read_text().split("  push:")[0]
    for pattern in ("schemas/**", "requirements*.txt", "pyproject.toml"):
        assert pattern in paths


def test_production_guard_and_install_order():
    command = json.loads((ROOT / "package.json").read_text())["scripts"]["deploy:worker"]
    assert "wrangler deploy" not in command and "catalog-worker.yml" in command
    assert DEPLOY.index('test "$CONFIRMATION" = ACTIVATE') < DEPLOY.index("actions/checkout")
    assert DEPLOY.count("python -m pip install") == 1
    assert DEPLOY.index("python -m pip install") < DEPLOY.index("- run: npm test")


def test_deploy_secrets_only_reach_consumers():
    allowed = {
        "Check production catalog readiness": {"CLOUDFLARE_API_TOKEN", "CLOUDFLARE_ACCOUNT_ID",
                                               "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY"},
        "Deploy reviewed Worker": {"CLOUDFLARE_API_TOKEN", "CLOUDFLARE_ACCOUNT_ID"},
        "Check staging Access configuration": {"STAGING_CF_ACCESS_CLIENT_ID",
                                               "STAGING_CF_ACCESS_CLIENT_SECRET"},
        "Verify protected staging health": {"STAGING_CF_ACCESS_CLIENT_ID",
                                            "STAGING_CF_ACCESS_CLIENT_SECRET"},
    }
    for step in DEPLOY.split("\n      - "):
        name = step.splitlines()[0].removeprefix("name: ")
        secrets = {part.split()[0] for part in step.split("secrets.")[1:]}
        assert secrets == allowed.pop(name, set())
    assert not allowed


@pytest.mark.parametrize("body", ["<html>", "null", '{"ok":true}',
                                  json.dumps({"ok": False, "generation": "a" * 24}),
                                  json.dumps({"ok": True, "generation": ["a" * 24]}),
                                  json.dumps({"ok": True, "generation": "x" * 24})])
def test_production_health_rejects_bad_responses(body):
    from scripts.validate_worker_health import generation

    assert "--retry 5" in DEPLOY and "python scripts/validate_worker_health.py" in DEPLOY
    assert generation(json.dumps({"ok": True, "generation": "a" * 24})) == "a" * 24
    with pytest.raises(ValueError):
        generation(body)


def test_schema_checks_run_without_cache(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(validate_json, "ROOT", tmp_path)
    monkeypatch.setattr(validate_json, "BUNDLE_DIR", tmp_path / "bundles")
    monkeypatch.setattr(sys, "argv", ["validate_json.py"])
    assert validate_json.main() == 0
    assert "2 schemas" in capsys.readouterr().out
    monkeypatch.setitem(validate_json.PATCH_LIST_SCHEMA, "type", "invalid-type")
    assert validate_json.main() == 1
    assert "invalid-type" in capsys.readouterr().out


def test_schema_must_accept_representative_bundle(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["validate_json.py"])
    monkeypatch.setitem(validate_json.BUNDLE_SCHEMA, "required", ["unexpected"])
    assert validate_json.main() == 1
    assert "unexpected" in capsys.readouterr().out


def test_artifact_counts_exclude_other_json(tmp_path, monkeypatch, capsys):
    other = tmp_path / "unrelated.json"
    other.write_text("{}")
    bundle = tmp_path / "ok-patches-bundle.json"
    bundle.write_text('{"version":"N/A"}')
    monkeypatch.setattr(sys, "argv", ["validate_json.py", str(other), str(bundle)])
    assert validate_json.main() == 0
    assert "Checked 1 artifact(s); skipped 1" in capsys.readouterr().out
    bundle.write_text("{}")
    assert validate_json.main() == 1
    assert bundle.name in capsys.readouterr().out
