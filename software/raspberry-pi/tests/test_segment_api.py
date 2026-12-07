"""Per-device sample rates in /api/segment and /api/session_data.

The fleet mixes M5StickC Plus sticks (250 Hz) and StickS3s (400 Hz) in one
session, so nothing downstream may assume a single rate per file.
"""
import json
import math

import numpy as np

import horse_recorder

PLUS = 'a1b2c3'
S3 = 'd4e5f6'
STILL_S = 10.0
TROT_S = 15.0


def _device_rows(device_id, rate, millis_start, rng):
    rows = []
    n = int((STILL_S + TROT_S) * rate)
    for i in range(n):
        t = i / rate
        if t < STILL_S:
            mag = 1.0 + rng.normal(0, 0.005)
        else:
            mag = 1.0 + 0.6 * math.sin(2 * math.pi * 2.0 * t) + rng.normal(0, 0.02)
        millis = millis_start + int(t * 1000)
        rows.append((t, f"2026-12-06 10:00:00.000,{device_id},{millis},0.0,0.0,{mag:.5f},0,0,0\n"))
    return rows


def _write_session(data_dir, name='session_mixed.csv'):
    rng = np.random.default_rng(7)
    rows = _device_rows(PLUS, 250, 1_000_000, rng) + _device_rows(S3, 400, 55_000, rng)
    rows.sort(key=lambda r: r[0])
    config = {PLUS: {'position': 'Left Fore'}, S3: {'position': 'Butt'}}
    with open(data_dir / name, 'w') as f:
        f.write("# Location: arena\n")
        f.write(f"# Device Config: {json.dumps(config)}\n")
        f.write("timestamp,device_id,millis_time,accel_x,accel_y,accel_z,gyro_x,gyro_y,gyro_z\n")
        f.writelines(line for _, line in rows)
        f.write("# End Time: 2026-12-06T10:00:25\n")
    return name


def test_estimate_sample_rate_handles_whole_ms_timestamps():
    plus = [int(i * 4) for i in range(500)]
    s3 = [int(i * 2.5) for i in range(500)]
    assert horse_recorder.estimate_sample_rate(plus) == 250
    assert horse_recorder.estimate_sample_rate(s3) == 400


def test_estimate_sample_rate_ignores_a_lost_packet_gap():
    millis = [i * 4 for i in range(300)] + [2000 + i * 4 for i in range(300)]
    assert horse_recorder.estimate_sample_rate(millis) == 250


def test_estimate_sample_rate_falls_back_when_too_few_samples():
    assert horse_recorder.estimate_sample_rate([]) == 250
    assert horse_recorder.estimate_sample_rate([123]) == 250


def test_segment_reports_each_devices_own_rate(client, isolated_paths):
    name = _write_session(isolated_paths['data_dir'])
    plus = client.get(f'/api/segment/{name}?device={PLUS}').get_json()
    s3 = client.get(f'/api/segment/{name}?device={S3}').get_json()
    assert (plus['device_id'], plus['sample_rate']) == (PLUS, 250)
    assert (s3['device_id'], s3['sample_rate']) == (S3, 400)


def test_segment_finds_movement_start_in_seconds_at_both_rates(client, isolated_paths):
    name = _write_session(isolated_paths['data_dir'])
    for device in (PLUS, S3):
        seg = client.get(f'/api/segment/{name}?device={device}').get_json()
        starts = [t for t, typ, prev in zip(seg['times'][1:], seg['types'][1:], seg['types'])
                  if typ == 'moving' and prev == 'stationary']
        assert len(starts) == 1, (device, seg['times'], seg['types'])
        assert abs(starts[0] - STILL_S) < 1.0, (device, starts)
        assert abs(sum(seg['durations']) - (STILL_S + TROT_S)) < 0.5


def test_segment_defaults_to_first_device_in_file(client, isolated_paths):
    name = _write_session(isolated_paths['data_dir'])
    seg = client.get(f'/api/segment/{name}').get_json()
    assert seg['device_id'] == PLUS


def test_segment_unknown_device_is_404(client, isolated_paths):
    name = _write_session(isolated_paths['data_dir'])
    resp = client.get(f'/api/segment/{name}?device=ffffff')
    assert resp.status_code == 404


def test_session_data_gives_each_device_seconds_and_rate(client, isolated_paths):
    name = _write_session(isolated_paths['data_dir'])
    data = client.get(f'/api/session_data/{name}').get_json()
    plus, s3 = data['devices'][PLUS], data['devices'][S3]
    assert plus['sample_rate'] == 250
    assert s3['sample_rate'] == 400
    assert plus['time_s'][0] == 0 and s3['time_s'][0] == 0
    assert len(plus['time_s']) == len(plus['magnitude'])
    assert len(s3['time_s']) == len(s3['magnitude'])
    assert 'millis' not in plus
    # The chart overlays devices by time: the same row index lands at a
    # different second on each device, but the same second lines up.
    assert abs(plus['time_s'][-1] - s3['time_s'][-1]) < 0.05


def test_session_data_caps_total_rows_at_10k(client, isolated_paths):
    # Known limitation: the 10k cap counts rows across ALL devices, so the
    # chart shows only the first ~10k / n_devices samples per stick and
    # segment lines past that point are drawn off the end of the chart.
    name = _write_session(isolated_paths['data_dir'])
    data = client.get(f'/api/session_data/{name}').get_json()
    assert data['sample_count'] == 10000
    assert all(d['time_s'][-1] < STILL_S + TROT_S - 1 for d in data['devices'].values())
