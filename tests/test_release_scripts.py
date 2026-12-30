"""Tests for the build helper scripts in scripts/.

These scripts were previously omitted from coverage (see .coveragerc);
they now carry tests so their lines count toward the SonarQube gate.
The top-level scripts are exercised in-process (runpy) so their lines
are measured by coverage at all.
"""

import json
import runpy
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"


def _run_top_level(script_name, argv, monkeypatch, capsys):
    """Run a top-level script in-process; returns captured output."""
    monkeypatch.setattr(sys, "argv", [script_name, *argv])
    runpy.run_path(str(SCRIPTS / script_name), run_name="__main__")
    return capsys.readouterr()


def _run_top_level_exiting(script_name, argv, monkeypatch, capsys):
    """Run a top-level script expected to exit; returns (output, exit_code)."""
    monkeypatch.setattr(sys, "argv", [script_name, *argv])
    with pytest.raises(SystemExit) as excinfo:
        runpy.run_path(str(SCRIPTS / script_name), run_name="__main__")
    return capsys.readouterr(), excinfo.value.code


# --- build_skill_manifest (top-level script) ------------------------------


def _manifest_template():
    return {
        "manifest": {
            "publishingInformation": {
                "summary": "summary",
                "locales": {
                    "en-US": {
                        "smallIconUri": "https://icons.example.com/s.png",
                        "largeIconUri": "https://icons.example.com/l.png",
                    }
                },
            },
            "apis": {"custom": {"interfaces": [{"type": "AUDIO_PLAYER"}]}},
        }
    }


@pytest.fixture
def manifest_run(tmp_path, monkeypatch, capsys):
    def run(data=None, args=None, endpoint="https://example.com"):
        infile = tmp_path / "in.json"
        infile.write_text(json.dumps(data or _manifest_template()), encoding="utf-8")
        outfile = tmp_path / "out.json"
        argv = [str(infile), str(outfile)]
        if args:
            argv.extend(args)
        elif endpoint is not None:
            argv.append(endpoint)
        out = _run_top_level("build_skill_manifest.py", argv, monkeypatch, capsys)
        return json.loads(outfile.read_text(encoding="utf-8")), out

    return run


def test_manifest_sets_endpoint_and_apl_interface(manifest_run):
    result, out = manifest_run()
    custom = result["manifest"]["apis"]["custom"]
    assert custom["endpoint"] == {
        "uri": "https://example.com",
        "sslCertificateType": "Wildcard",
    }
    assert {"type": "ALEXA_PRESENTATION_APL"} in custom["interfaces"]
    assert {"type": "AUDIO_PLAYER"} in custom["interfaces"]
    locale = result["manifest"]["publishingInformation"]["locales"]["en-US"]
    assert locale["name"] == "Music Assistant"
    assert len(locale["examplePhrases"]) == 3
    assert "WROTE" in out.out


def test_manifest_keeps_existing_apl_interface(manifest_run):
    data = _manifest_template()
    data["manifest"]["apis"]["custom"]["interfaces"] = [
        {"type": "ALEXA_PRESENTATION_APL"}
    ]
    result, _ = manifest_run(data=data)
    interfaces = result["manifest"]["apis"]["custom"]["interfaces"]
    assert interfaces.count({"type": "ALEXA_PRESENTATION_APL"}) == 1


def test_manifest_reuses_endpoint_from_template(manifest_run):
    data = _manifest_template()
    data["manifest"]["apis"]["custom"]["endpoint"] = {
        "uri": "https://from-template.example.com",
        "sourceDir": "some/dir",
    }
    result, _ = manifest_run(data=data, endpoint=None)
    custom = result["manifest"]["apis"]["custom"]
    assert custom["endpoint"] == {"uri": "https://from-template.example.com"}


def test_manifest_errors_without_any_endpoint(tmp_path, monkeypatch, capsys):
    infile = tmp_path / "in.json"
    infile.write_text(json.dumps(_manifest_template()), encoding="utf-8")
    outfile = tmp_path / "out.json"
    with pytest.raises(SystemExit) as excinfo:
        _run_top_level(
            "build_skill_manifest.py",
            [str(infile), str(outfile)],
            monkeypatch,
            capsys,
        )
    assert excinfo.value.code == 4
    assert "No endpoint URI found" in capsys.readouterr().err


def test_manifest_target_locale_replaces_locales(manifest_run):
    result, _ = manifest_run(args=["https://example.com", "de-DE"])
    locales = result["manifest"]["publishingInformation"]["locales"]
    assert list(locales) == ["de-DE"]
    assert locales["de-DE"]["name"] == "Music Assistant"
    assert "smallIconUri" not in locales["de-DE"]


def test_manifest_normalizes_icons_across_locales(manifest_run):
    data = _manifest_template()
    data["manifest"]["publishingInformation"]["locales"]["fr-FR"] = {}
    result, _ = manifest_run(data=data)
    locales = result["manifest"]["publishingInformation"]["locales"]
    assert locales["fr-FR"]["smallIconUri"] == "https://icons.example.com/s.png"
    assert locales["fr-FR"]["largeIconUri"] == "https://icons.example.com/l.png"


def test_manifest_skips_non_dict_locale_values(manifest_run):
    data = _manifest_template()
    data["manifest"]["publishingInformation"]["locales"]["broken"] = "oops"
    result, _ = manifest_run(data=data)
    locales = result["manifest"]["publishingInformation"]["locales"]
    assert locales["broken"] == "oops"


@pytest.mark.parametrize("argv", [[], ["only-one-arg"]])
def test_manifest_requires_two_args(tmp_path, monkeypatch, capsys, argv):
    with pytest.raises(SystemExit) as excinfo:
        _run_top_level("build_skill_manifest.py", argv, monkeypatch, capsys)
    assert excinfo.value.code == 2
    assert "usage:" in capsys.readouterr().out


def test_manifest_rejects_missing_input(tmp_path, monkeypatch, capsys):
    outfile = tmp_path / "out.json"
    with pytest.raises(SystemExit) as excinfo:
        _run_top_level(
            "build_skill_manifest.py",
            [str(tmp_path / "missing.json"), str(outfile)],
            monkeypatch,
            capsys,
        )
    assert excinfo.value.code == 2
    assert "input manifest not found" in capsys.readouterr().err


def test_manifest_rejects_non_json_input(tmp_path, monkeypatch, capsys):
    infile = tmp_path / "in.txt"
    infile.write_text("{}", encoding="utf-8")
    outfile = tmp_path / "out.json"
    with pytest.raises(SystemExit) as excinfo:
        _run_top_level(
            "build_skill_manifest.py",
            [str(infile), str(outfile)],
            monkeypatch,
            capsys,
        )
    assert excinfo.value.code == 2


def test_manifest_rejects_non_json_output(tmp_path, monkeypatch, capsys):
    infile = tmp_path / "in.json"
    infile.write_text(json.dumps(_manifest_template()), encoding="utf-8")
    with pytest.raises(SystemExit) as excinfo:
        _run_top_level(
            "build_skill_manifest.py",
            [str(infile), str(tmp_path / "out.txt")],
            monkeypatch,
            capsys,
        )
    assert excinfo.value.code == 2


# --- find_skills_to_delete (top-level script) -----------------------------


def _write_skills(tmp_path, payload):
    path = tmp_path / "skills.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return str(path)


def test_find_skills_no_args_prints_empty(tmp_path, monkeypatch, capsys):
    out, code = _run_top_level_exiting(
        "find_skills_to_delete.py", [], monkeypatch, capsys
    )
    assert code == 0
    assert out.out.strip() == ""


def test_find_skills_non_json_arg_prints_empty(tmp_path, monkeypatch, capsys):
    path = tmp_path / "skills.txt"
    path.write_text("{}", encoding="utf-8")
    out, code = _run_top_level_exiting(
        "find_skills_to_delete.py", [str(path)], monkeypatch, capsys
    )
    assert code == 0
    assert out.out.strip() == ""


def test_find_skills_invalid_json_prints_empty(tmp_path, monkeypatch, capsys):
    path = tmp_path / "skills.json"
    path.write_text("{not json", encoding="utf-8")
    out, code = _run_top_level_exiting(
        "find_skills_to_delete.py", [str(path)], monkeypatch, capsys
    )
    assert code == 0
    assert out.out.strip() == ""


@pytest.mark.parametrize(
    "entry",
    [
        {"skillName": "music assistant", "skillId": "amzn1.ask.skill.1"},
        {"name": "music assistant", "id": "amzn1.ask.skill.2"},
        {"skillName": " Music Assistant ", "skillId": "amzn1.ask.skill.3"},
        {"nameByLocale": {"en-US": "music assistant"}, "skillId": "amzn1.ask.skill.4"},
        {"nameByLocale": {"fr-FR": "music assistant"}, "id": "amzn1.ask.skill.5"},
    ],
)
def test_find_skills_matches_by_name_fields(tmp_path, monkeypatch, capsys, entry):
    path = _write_skills(tmp_path, {"skills": [entry]})
    out = _run_top_level("find_skills_to_delete.py", [path], monkeypatch, capsys)
    expected_id = entry.get("skillId") or entry.get("id")
    assert expected_id in out.out.split()


def test_find_skills_ignores_other_names(tmp_path, monkeypatch, capsys):
    path = _write_skills(
        tmp_path, {"skills": [{"skillName": "other skill", "skillId": "X"}]}
    )
    out = _run_top_level("find_skills_to_delete.py", [path], monkeypatch, capsys)
    assert out.out.strip() == ""


def test_find_skills_ignores_non_dict_entries(tmp_path, monkeypatch, capsys):
    path = _write_skills(tmp_path, {"skills": ["junk", 42, None]})
    out = _run_top_level("find_skills_to_delete.py", [path], monkeypatch, capsys)
    assert out.out.strip() == ""


def test_find_skills_walk_finds_nested_matches(tmp_path, monkeypatch, capsys):
    path = _write_skills(
        tmp_path,
        {"children": [{"skillId": "nested-1", "name": "Music Assistant"}]},
    )
    out = _run_top_level("find_skills_to_delete.py", [path], monkeypatch, capsys)
    assert "nested-1" in out.out.split()


def test_find_skills_handles_top_level_list_payload(tmp_path, monkeypatch, capsys):
    path = _write_skills(tmp_path, [{"skillId": "listed-1", "name": "music assistant"}])
    out = _run_top_level("find_skills_to_delete.py", [path], monkeypatch, capsys)
    assert "listed-1" in out.out.split()
