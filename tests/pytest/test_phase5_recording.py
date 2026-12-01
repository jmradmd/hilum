import hashlib
import json
import shutil

import pytest


def test_collect_recordings_rejects_leaks_and_conflicts_before_publication(repo_root, tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(repo_root / "scripts"))
    from record_phase5_cassettes import collect, recover_import, validate

    dest, source = tmp_path / "host", tmp_path / "service"
    for root in (dest, source):
        shutil.copytree(repo_root / "data/replay", root)
    manifest = source / "manifest.json"
    rows = json.loads(manifest.read_bytes())
    row = next(r for r in rows["cassettes"] if r["path"] == "cassettes/radiologist.pacs.json")
    cassette = source / row["path"]
    host_file = dest / row["path"]
    host_before = host_file.read_bytes()
    payload = json.loads(cassette.read_bytes())
    digest = hashlib.sha256(b"new synthetic turn").hexdigest()
    response = {"text": "synthetic answer", "tool_calls": [], "from_replay": False}
    payload["exchanges"][digest] = {"request_sha256": digest, "response": response}

    def save():
        cassette.write_text(json.dumps(payload))
        row["sha256"] = hashlib.sha256(cassette.read_bytes()).hexdigest()
        manifest.write_text(json.dumps(rows))

    response["data_b64"] = "synthetic"
    save()
    with pytest.raises(ValueError, match="pixel"):
        collect(dest, [source])
    assert host_file.read_bytes() == host_before

    del response["data_b64"]
    save()
    assert collect(dest, [source]) == 1
    assert collect(dest, [source]) == 0
    assert validate(dest)[1] == validate(source)[1]
    pinned = host_file.read_bytes()
    response["text"] = "conflicting response"
    save()
    with pytest.raises(ValueError, match="Conflicting"):
        collect(dest, [source])
    assert host_file.read_bytes() == pinned

    # The process stopped after replacing the cassette but before pinning its new hash.
    host_file.with_suffix(".previous").write_bytes(pinned)
    host_file.write_bytes(b"incomplete")
    recover_import(dest)
    assert host_file.read_bytes() == pinned
    validate(dest)
