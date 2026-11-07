"""Sequence-numbered sensor packets and resend requests.

Firmware >= 1.1.0 prefixes every data packet with "D,<device>,<boot>,<seq>|".
The Pi writes each packet once, asks the stick to resend any sequence number
it skipped, and records what was recovered or lost in a "# Packet Loss:"
footer. Older firmware (no "D," prefix) must keep working unchanged.
"""
import json
import os

import horse_recorder
from horse_recorder import SeqTracker


def _sample(dev, millis):
    return f"{dev},{millis},0.010,0.020,1.000,1.00,2.00,3.00"


def _packet(dev, seq, boot="b1", n=2):
    samples = [_sample(dev, seq * 100 + i * 4) for i in range(n)]
    return f"D,{dev},{boot},{seq}|" + "|".join(samples)


# --------------------------------------------------------------- SeqTracker
def test_in_order_packets_are_all_written():
    t = SeqTracker()
    assert [t.accept("A", "b1", s, 0.0) for s in range(5)] == [True] * 5
    assert t.pending() == 0
    assert t.due(1.0) == {}


def test_gap_is_requested_and_recovered():
    t = SeqTracker()
    t.accept("A", "b1", 0, 0.0)
    t.accept("A", "b1", 3, 0.0)
    assert t.pending() == 2
    assert t.due(0.0) == {"A": [1, 2]}
    assert t.due(0.1) == {}                     # not yet time to retry
    assert t.accept("A", "b1", 2, 0.2) is True  # late arrival is written
    assert t.due(0.0 + SeqTracker.RETRY_S) == {"A": [1]}
    t.finish()
    assert t.summary() == {"A": {"packets": 3, "recovered": 1, "lost": 1}}


def test_duplicates_are_not_written_twice():
    t = SeqTracker()
    t.accept("A", "b1", 0, 0.0)
    t.accept("A", "b1", 2, 0.0)
    assert t.accept("A", "b1", 1, 0.1) is True
    assert t.accept("A", "b1", 1, 0.2) is False
    assert t.accept("A", "b1", 2, 0.2) is False


def test_gives_up_after_max_tries():
    t = SeqTracker()
    t.accept("A", "b1", 0, 0.0)
    t.accept("A", "b1", 2, 0.0)
    now = 0.0
    for _ in range(SeqTracker.MAX_TRIES):
        assert t.due(now) == {"A": [1]}
        now += SeqTracker.RETRY_S + 0.01
    assert t.due(now) == {}
    assert t.pending() == 0
    assert t.summary()["A"]["lost"] == 1


def test_request_is_capped_and_oldest_first():
    t = SeqTracker()
    t.accept("A", "b1", 0, 0.0)
    t.accept("A", "b1", 40, 0.0)
    first = t.due(0.0)["A"]
    assert first == list(range(1, 1 + SeqTracker.MAX_PER_REQUEST))


def test_gap_older_than_sensor_ring_is_lost_immediately():
    t = SeqTracker()
    t.accept("A", "b1", 0, 0.0)
    t.accept("A", "b1", SeqTracker.WINDOW + 11, 0.0)
    assert t.pending() == SeqTracker.WINDOW
    assert t.summary()["A"]["lost"] == 10


def test_sensor_reboot_resets_sequence():
    t = SeqTracker()
    t.accept("A", "b1", 0, 0.0)
    t.accept("A", "b1", 5, 0.0)          # 1..4 missing
    assert t.accept("A", "b2", 0, 0.1) is True
    assert t.pending() == 0
    assert t.accept("A", "b2", 1, 0.2) is True
    assert t.summary()["A"]["lost"] == 4


def test_freeze_writes_one_more_packet_then_stops():
    t = SeqTracker()
    t.accept("A", "b1", 0, 0.0)
    t.freeze()
    assert t.accept("A", "b1", 2, 0.1) is False   # past the stop point
    assert t.pending() == 1                       # but it reveals seq 1 was lost
    assert t.accept("A", "b1", 1, 0.2) is True
    assert t.pending() == 0
    assert t.accept("B", "b1", 0, 0.2) is False   # device first seen after stop


def test_devices_are_independent():
    t = SeqTracker()
    t.accept("A", "b1", 0, 0.0)
    t.accept("B", "b1", 7, 0.0)
    t.accept("A", "b1", 2, 0.0)
    t.accept("B", "b1", 8, 0.0)
    assert t.due(0.0) == {"A": [1]}


# ------------------------------------------------------ listener integration
def _session_lines(data_dir):
    files = [f for f in os.listdir(str(data_dir)) if f.endswith(".csv")]
    assert len(files) == 1
    with open(os.path.join(str(data_dir), files[0])) as f:
        return [l.rstrip("\n") for l in f if l.strip()]


def test_recording_writes_recovered_packets_and_loss_footer(client, isolated_paths, monkeypatch):
    sent = []
    monkeypatch.setattr(horse_recorder, "_send_resend", lambda dev, seqs: sent.append((dev, seqs)))
    client.post("/api/start", json={"location": "arena"})
    for seq in (0, 1, 3):
        horse_recorder.handle_packet(_packet("AA0001", seq), "10.0.0.5")
    horse_recorder.resend_tick()
    assert sent == [("AA0001", [2])]
    horse_recorder.handle_packet(_packet("AA0001", 2), "10.0.0.5")
    horse_recorder.handle_packet(_packet("AA0001", 2), "10.0.0.5")   # duplicate
    resp = client.post("/api/stop").get_json()
    assert resp["packet_loss"] == {"AA0001": {"packets": 4, "recovered": 1, "lost": 0}}

    lines = _session_lines(isolated_paths["data_dir"])
    rows = [l for l in lines if not l.startswith("#") and not l.startswith("timestamp,")]
    assert len(rows) == 8                        # 4 packets x 2 samples, no duplicates
    assert all(r.split(",")[1] == "AA0001" for r in rows)
    assert all(len(r.split(",")) == 9 for r in rows)
    footer = [l for l in lines if l.startswith("# Packet Loss: ")]
    assert json.loads(footer[0][len("# Packet Loss: "):]) == resp["packet_loss"]


def test_legacy_packets_still_recorded(client, isolated_paths):
    client.post("/api/start", json={"location": "arena"})
    horse_recorder.handle_packet(_sample("BB0002", 100) + "|" + _sample("BB0002", 104), "10.0.0.6")
    resp = client.post("/api/stop").get_json()
    assert resp["samples_recorded"] == 2
    assert resp["packet_loss"] == {}
    lines = _session_lines(isolated_paths["data_dir"])
    assert sum(1 for l in lines if ",BB0002," in l) == 2
    assert "# Packet Loss: {}" in lines


def test_packets_ignored_when_not_recording(client):
    horse_recorder.handle_packet(_packet("AA0001", 0), "10.0.0.5")
    assert horse_recorder.recording_state["samples_received"] == 0


def test_buffered_recorder_never_drops_lines(tmp_path):
    rec = horse_recorder.BufferedRecorder(str(tmp_path / "s.csv"), flush_interval_ms=60000,
                                          buffer_size=10)
    rec.start(["h"])
    for i in range(50):
        rec.append(f"{i}\n")
    rec.stop()
    assert (tmp_path / "s.csv").read_text().splitlines() == ["h"] + [str(i) for i in range(50)]


def test_recovered_rows_are_put_back_in_device_time_order(client, isolated_paths, monkeypatch):
    monkeypatch.setattr(horse_recorder, "_send_resend", lambda dev, seqs: None)
    client.post("/api/start", json={"location": "arena"})
    for seq in (0, 2):
        horse_recorder.handle_packet(_packet("AA0001", seq), "10.0.0.5")
        horse_recorder.handle_packet(_packet("BB0002", seq), "10.0.0.6")
    horse_recorder.handle_packet(_packet("AA0001", 1), "10.0.0.5")     # resend arrives last
    horse_recorder.handle_packet(_packet("BB0002", 1), "10.0.0.6")
    client.post("/api/stop")
    lines = _session_lines(isolated_paths["data_dir"])
    rows = [l.split(",") for l in lines if not l.startswith("#") and not l.startswith("timestamp,")]
    for dev in ("AA0001", "BB0002"):
        millis = [int(r[2]) for r in rows if r[1] == dev]
        assert millis == sorted(millis) and len(millis) == 6
    assert lines[-1].startswith("# Packet Loss: ")
    assert sum(1 for l in lines if l.startswith("timestamp,")) == 1


def test_reorder_failure_still_stops_cleanly(client, isolated_paths, monkeypatch):
    monkeypatch.setattr(horse_recorder, "_send_resend", lambda dev, seqs: None)

    def boom(path):
        raise OSError("No space left on device")
    monkeypatch.setattr(horse_recorder, "_reorder_recovered_rows", boom)
    client.post("/api/start", json={"location": "arena"})
    for seq in (0, 2, 1):
        horse_recorder.handle_packet(_packet("AA0001", seq), "10.0.0.5")
    resp = client.post("/api/stop")
    assert resp.status_code == 200
    assert horse_recorder.recording_state["is_recording"] is False
    lines = _session_lines(isolated_paths["data_dir"])
    assert sum(1 for l in lines if ",AA0001," in l) == 6


def test_reorder_leaves_no_temp_file_on_failure(tmp_path, monkeypatch):
    path = tmp_path / "s.csv"
    path.write_text("timestamp,device_id,millis_time\nt,A,2\nt,A,1\n")
    monkeypatch.setattr(horse_recorder.os, "replace",
                        lambda a, b: (_ for _ in ()).throw(OSError("full")))
    try:
        horse_recorder._reorder_recovered_rows(str(path))
    except OSError:
        pass
    assert sorted(p.name for p in tmp_path.iterdir()) == ["s.csv"]
    assert path.read_text().endswith("t,A,1\n")
