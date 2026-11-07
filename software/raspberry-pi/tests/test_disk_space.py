"""Low-disk warning and SD-card write failures.

/api/status reports free space on the data partition so the Recorder can warn
before a session can't be saved, and reports a write error if the recorder
couldn't write to disk. A failed write must never lose buffered rows or leave
the app stuck in "recording".
"""
from collections import namedtuple

import horse_recorder

Usage = namedtuple("Usage", "total used free")


def _free(monkeypatch, free_bytes):
    monkeypatch.setattr(horse_recorder.shutil, "disk_usage",
                        lambda path: Usage(16_000_000_000, 0, free_bytes))


def test_status_reports_disk_space(client, monkeypatch):
    _free(monkeypatch, 3_000_000_000)
    disk = client.get("/api/status").get_json()["disk"]
    assert disk == {"free_bytes": 3_000_000_000,
                    "minutes_left": 3_000_000_000 // horse_recorder.RECORD_BYTES_PER_MIN,
                    "low": False}


def test_status_flags_low_disk(client, monkeypatch):
    _free(monkeypatch, horse_recorder.DISK_LOW_BYTES - 1)
    assert client.get("/api/status").get_json()["disk"]["low"] is True


def test_status_survives_disk_usage_error(client, monkeypatch):
    def boom(path):
        raise OSError("gone")
    monkeypatch.setattr(horse_recorder.shutil, "disk_usage", boom)
    assert client.get("/api/status").get_json()["disk"] is None


def test_status_write_error_none_when_healthy(client):
    client.post("/api/start", json={"location": "arena"})
    assert client.get("/api/status").get_json()["write_error"] is None
    client.post("/api/stop")


def _failing_then_ok(monkeypatch, rec, fail_times):
    real = rec._write_lines
    calls = {"n": 0}

    def flaky(lines):
        calls["n"] += 1
        if calls["n"] <= fail_times:
            raise OSError(28, "No space left on device")
        real(lines)
    monkeypatch.setattr(rec, "_write_lines", flaky)


def test_flush_failure_keeps_rows_and_reports_error(tmp_path, monkeypatch):
    rec = horse_recorder.BufferedRecorder(str(tmp_path / "s.csv"), flush_interval_ms=60000)
    rec.start(["h"])
    _failing_then_ok(monkeypatch, rec, fail_times=1)
    rec.append("1\n")
    rec._flush()
    assert "No space left" in rec.error
    rec.append("2\n")
    rec._flush()                       # space came back
    assert rec.error is None
    rec.stop()
    assert (tmp_path / "s.csv").read_text().splitlines() == ["h", "1", "2"]


def test_stop_with_disk_full_still_resets(client, isolated_paths, monkeypatch):
    client.post("/api/start", json={"location": "arena"})
    rec = horse_recorder.recording_state["recorder"]
    _failing_then_ok(monkeypatch, rec, fail_times=99)
    rec.append("x\n")
    assert client.get("/api/status").get_json()["write_error"] is None
    rec._flush()
    assert "No space left" in client.get("/api/status").get_json()["write_error"]
    resp = client.post("/api/stop")
    assert resp.status_code == 200
    assert "No space left" in resp.get_json()["write_error"]
    assert horse_recorder.recording_state["is_recording"] is False
