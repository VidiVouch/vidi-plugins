"""Host validation runs before repairs; historical receipts never reread repaired files."""

import importlib
import json

import pytest
from test_deep_review import CLEAN, SKILL, prepare, workflow
from test_judging import code, finding
from test_judging_panel import PANEL, candidate, judged, panel
from test_run_gate import gate
from test_run_gate import run as run_fixture

run = run_fixture
del run_fixture

judging = importlib.import_module("judging")


def packet(manifest, ref="file.py:1"):
    data = json.loads(manifest.read_text())
    item = finding("confirmed", file="file.py", line_start=1, line_end=1, evidence=[code(ref)])
    result = {
        "input": {"snapshotId": data["snapshotId"], "round": 1},
        "findings": [item],
        "limits": [],
        "summary": "Reproduced",
    }
    return {"candidates": [item], "results": {"judge-astra": {"result": result, "error": ""}}}


@pytest.mark.parametrize("repair", ["delete", "shorten"])
def test_citation_validated_before_repair_survives_removed_file_or_lines(run, repair):
    repo, manifest, _ = run()
    (repo / "file.py").write_text("one\ntwo\nthree\n")
    # This is a later-round tree: validation binds its actual bytes, not the starting snapshot string.
    frozen = judging.freeze_round(manifest, 1)
    payload = packet(manifest, "file.py:2-3")
    receipt = judging.check_round(manifest, 1, payload, "initial")
    assert receipt["errors"] == {"judge-astra": ""}
    if repair == "delete":
        (repo / "file.py").unlink()
    else:
        (repo / "file.py").write_text("repaired\n")
    record = {"round": 1, **payload, "input": frozen, "validation": [receipt], "replaced": {}}
    judging.verify_round(manifest, record)


def test_round_validation_rejects_tree_drift_and_nonexistent_citation(run):
    repo, manifest, _ = run()
    judging.freeze_round(manifest, 1)
    bad = judging.check_round(manifest, 1, packet(manifest, "file.py:9"), "initial")
    assert "beyond" in bad["errors"]["judge-astra"]
    (repo / "file.py").write_text("changed\n")
    with pytest.raises(judging.JudgingError, match="round input changed"):
        judging.check_round(manifest, 1, packet(manifest), "replacement")


def test_malformed_superseded_diagnostic_is_not_standing_acceptance(run):
    _, manifest, _ = run()
    frozen = judging.freeze_round(manifest, 1)
    good = packet(manifest)
    bad = {**good, "results": {"judge-astra": {"result": {"rulings": []}, "error": "invalid"}}}
    first = judging.check_round(manifest, 1, bad, "initial")
    last = judging.check_round(manifest, 1, good, "replacement")
    record = {"round": 1, **good, "input": frozen, "validation": [first, last], "replaced": bad["results"]}
    judging.verify_round(manifest, record)
    record["results"] = bad["results"]
    with pytest.raises(judging.JudgingError, match="standing judge"):
        judging.verify_round(manifest, record)


@pytest.mark.parametrize("replacement_ok", [True, False])
@pytest.mark.parametrize("malformed", ["wrong-schema", "numeric-extra-id"])
def test_workflow_real_host_replacement_and_gate_acceptance(run, replacement_ok, malformed, tmp_path):
    setup = prepare.prepare(tmp_path, env={})
    _, manifest, result_path = run(
        judges=panel(), reviewers=setup["reviewers"], workflow_path=SKILL / "deep-review.workflow.js"
    )
    args = json.loads((manifest.parent / "args.json").read_text())
    item = {
        "file": "file.py",
        "line_start": 1,
        "line_end": 1,
        "severity": "warning",
        "description": "Claim to adjudicate",
    }
    good = judged([candidate(item)], disposition="refuted", snapshot=args["run"]["snapshotId"])
    bad = (
        {"rulings": []}
        if malformed == "wrong-schema"
        else {**good, "findings": [*good["findings"], {**good["findings"][0], "id": 1}]}
    )
    responses = {
        "claude-bugs#1": {**CLEAN, "findings": [item]},
        **{f"{key}#1": good for key in PANEL},
        "judge-astra#1": bad,
        "judge-astra#1:replacement": good if replacement_ok else bad,
    }
    data = workflow(args, responses, real_citations=True)
    result = data["result"]
    assert result["judgeResults"][0]["replaced"]["judge-astra"]["result"] == bad
    assert result["incomplete"] is not replacement_ok
    assert not any(c["opts"]["phase"] == "Fix" for c in data["calls"])
    result_path.write_text(json.dumps(result))
    accepted = gate(manifest, "finalize", result_path)
    assert (accepted.returncode == 0) is replacement_ok, accepted.stderr
    if replacement_ok:
        # No courier assertion alone can replace the durable helper receipt.
        receipt = manifest.parent / "judge-round-1-replacement.json"
        receipt.unlink()
        refused = gate(manifest, "finalize", result_path)
        assert refused.returncode != 0 and "citation validation" in refused.stderr


def test_large_panel_uses_file_transport_and_bounded_actual_shell_command(run, tmp_path):
    setup = prepare.prepare(tmp_path, env={})
    repo, _, _ = run()
    (repo / "file.py").write_text("value = 1\n" * 150)
    _, manifest, result_path = run(
        judges=panel(),
        reviewers=setup["reviewers"],
        workflow_path=SKILL / "deep-review.workflow.js",
        specDir=str(SKILL / "reviewers"),
    )
    args = json.loads((manifest.parent / "args.json").read_text())
    findings = [
        {
            "file": "file.py",
            "line_start": i * 2 + 1,
            "line_end": i * 2 + 1,
            "severity": "warning",
            "description": f"Claim {i}",
        }
        for i in range(64)
    ]
    good = judged([candidate(item) for item in findings], disposition="refuted", snapshot=args["run"]["snapshotId"])
    for item in good["findings"]:
        item.update(scenario="s" * 490, impact="i" * 490, reason="r" * 490)
    responses = {"claude-bugs#1": {**CLEAN, "findings": findings}, **{f"{key}#1": good for key in PANEL}}
    data = workflow(args, responses, real_citations=True)
    calls = [call for call in data["calls"] if call["opts"]["label"].startswith("citations:")]
    assert len(calls) == 2
    for call in calls:
        command = call["prompt"].splitlines()[-1]
        assert len(command.encode()) < 8192  # Includes the shell -c argument, not only the helper argv.
        assert "--packet '" not in command
    packet_path = manifest.parent / "judge-round-1-initial-packet.json"
    assert packet_path.stat().st_size > 128 * 1024
    assert not (manifest.parent / "judge-round-1-freeze-packet.json").exists()
    receipt = json.loads((manifest.parent / "judge-round-1-initial.json").read_text())
    assert receipt["packet"] == json.loads(packet_path.read_text())
    assert not data["result"]["incomplete"]
    result_path.write_text(json.dumps(data["result"]))
    assert gate(manifest, "finalize", result_path).returncode == 0


def test_packet_file_requires_declared_stage_path_and_preserves_receipt(run, tmp_path):
    _, manifest, _ = run()
    frozen = judging.freeze_round(manifest, 1)
    payload = packet(manifest)
    outside = tmp_path / "arbitrary.json"
    outside.write_text(json.dumps(payload))
    with pytest.raises(judging.JudgingError, match="declared"):
        judging.check_round_file(manifest, 1, outside, "initial")
    path = manifest.parent / "judge-round-1-initial-packet.json"
    path.symlink_to(outside)
    with pytest.raises(judging.JudgingError, match="declared"):
        judging.check_round_file(manifest, 1, path, "initial")
    path.unlink()
    path.write_text(json.dumps(payload))
    receipt = judging.check_round_file(manifest, 1, path, "initial")
    original = (manifest.parent / "judge-round-1-initial.json").read_bytes()
    path.write_text("{}")
    record = {"round": 1, **payload, "input": frozen, "validation": [receipt], "replaced": {}}
    judging.verify_round(manifest, record)
    assert (manifest.parent / "judge-round-1-initial.json").read_bytes() == original
    path.write_text(json.dumps(payload))
    with pytest.raises(FileExistsError):
        judging.check_round_file(manifest, 1, path, "initial")


def test_packet_identity_mismatch_blocks_fixer_before_mutation():
    from test_judging_panel import ONE, unanimous

    responses = {**ONE, **unanimous("confirmed")}
    first = workflow({"judges": panel(), "fix": True}, responses)
    receipt = first["result"]["judgeResults"][0]["validation"][0]
    receipt["packet"]["candidates"] = []
    data = workflow(
        {"judges": panel(), "fix": True},
        {**responses, "citations:initial#1": {"exitCode": 0, "stderr": "", "report": receipt}},
    )
    assert data["result"]["incomplete"]
    assert not any(call["opts"]["phase"] == "Fix" for call in data["calls"])


def test_citation_infrastructure_error_fails_entire_batch(run, monkeypatch):
    _, manifest, _ = run()
    judging.freeze_round(manifest, 1)

    def inaccessible(*args, **kwargs):
        raise PermissionError("citation source cannot be read")

    monkeypatch.setattr(judging, "check_evidence", inaccessible)
    with pytest.raises(PermissionError, match="cannot be read"):
        judging.check_round(manifest, 1, packet(manifest), "initial")
    assert not (manifest.parent / "judge-round-1-initial.json").exists()


def test_missing_host_validation_blocks_fixer_dispatch():
    from test_judging_panel import ONE, unanimous

    data = workflow({"judges": panel(), "fix": True}, {**ONE, **unanimous("confirmed"), "citations:initial#1": None})
    assert data["result"]["incomplete"]
    assert not any(c["opts"]["phase"] == "Fix" for c in data["calls"])
