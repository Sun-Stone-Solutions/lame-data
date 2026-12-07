from flask import Flask, render_template, request, jsonify, send_file
import signal
import sys
import socket
import datetime
import os
import subprocess
import threading
import time
import shutil
import json
import csv
import math
import zipfile
import io
import uuid
from pathlib import Path
from collections import deque
from dotenv import load_dotenv
from gait_segmentation import segment_gait
import firmware_manager

try:
    import requests as http_requests
except ImportError:
    http_requests = None

# Load configuration from .env file
SCRIPT_DIR = Path(__file__).parent
load_dotenv(SCRIPT_DIR / '.env')

# Configuration from environment
UDP_PORT = int(os.getenv('UDP_PORT', 8888))
WEB_PORT = int(os.getenv('WEB_PORT', 5000))
DATA_DIR = os.getenv('DATA_DIR', str(SCRIPT_DIR / 'data'))
DEVICE_CONFIG_FILE = SCRIPT_DIR / 'device_config.json'
PROTOCOLS_FILE = SCRIPT_DIR / 'protocols.json'
CLOUD_URL = os.getenv('CLOUD_URL', '').rstrip('/')
CLOUD_API_KEY = os.getenv('CLOUD_API_KEY', '')

app = Flask(__name__,
          template_folder=str(SCRIPT_DIR / 'templates'),
          static_folder=str(SCRIPT_DIR / 'static'))

os.makedirs(DATA_DIR, exist_ok=True)


class BufferedRecorder:
    """Buffered file writer for high-throughput sensor data"""

    def __init__(self, filepath, flush_interval_ms=500, buffer_size=1000):
        self.filepath = filepath
        self.flush_interval = flush_interval_ms / 1000.0  # Convert to seconds
        self.buffer = deque()
        self.lock = threading.Lock()
        self.file = None
        self.running = False
        self.flush_thread = None
        self.total_samples = 0
        self.error = None

    def start(self, header_lines):
        """Open file, write headers, start flush thread"""
        self.file = open(self.filepath, 'w', buffering=65536)  # 64KB OS buffer
        for line in header_lines:
            self.file.write(line + '\n')
        self.running = True
        self.flush_thread = threading.Thread(target=self._flush_worker, daemon=True)
        self.flush_thread.start()

    def append(self, line):
        """Thread-safe append to buffer (O(1))"""
        with self.lock:
            self.buffer.append(line)
            self.total_samples += 1

    def _flush_worker(self):
        """Background thread that flushes buffer every N milliseconds"""
        while self.running:
            threading.Event().wait(self.flush_interval)
            self._flush()

    def _flush(self):
        """Write all buffered lines to disk. On a write error (e.g. SD card
        full) the lines stay buffered for the next attempt and the error is
        kept in self.error for /api/status."""
        with self.lock:
            if self.buffer and self.file:
                try:
                    self._write_lines(list(self.buffer))
                except OSError as e:
                    self.error = str(e)
                    return
                self.buffer.clear()
                self.error = None

    def _write_lines(self, lines):
        self.file.writelines(lines)
        self.file.flush()
        os.fsync(self.file.fileno())

    def stop(self, footer_lines=None):
        """Flush remaining data, write footers, close file"""
        self.running = False
        if self.flush_thread:
            self.flush_thread.join(timeout=2.0)

        # Final flush
        self._flush()

        if self.file:
            try:
                if footer_lines:
                    for line in footer_lines:
                        self.file.write(line + '\n')
                self.file.close()
            except OSError as e:
                self.error = self.error or str(e)
            self.file = None


class SeqTracker:
    """Per-device sequence tracking for firmware that numbers its packets.

    accept() says whether a packet should be written (new, or a resend of a
    gap); due() lists the gaps to ask each stick for again. A stick keeps
    about WINDOW packets, so anything older is counted lost straight away.
    After freeze() (Stop pressed) one more packet per device is written, so
    a packet lost just before Stop is still detected and requested.
    """
    RETRY_S = 0.3
    MAX_TRIES = 8
    WINDOW = 120
    MAX_PER_REQUEST = 16

    def __init__(self):
        self._lock = threading.Lock()
        self._devs = {}
        self._frozen = False

    def accept(self, dev, boot, seq, now):
        with self._lock:
            d = self._devs.get(dev)
            if d is None or d['boot'] != boot:
                if self._frozen and d is None:
                    return False
                lost = (d['lost'] + len(d['missing'])) if d else 0
                prev = d or {'packets': 0, 'recovered': 0}
                d = {'boot': boot, 'highest': seq, 'missing': {}, 'stop': d['stop'] if d else None,
                     'packets': prev['packets'], 'recovered': prev['recovered'], 'lost': lost}
                self._devs[dev] = d
                if d['stop'] is not None and seq > d['stop']:
                    return False
                d['packets'] += 1
                return True
            if seq > d['highest']:
                for s in range(d['highest'] + 1, seq):
                    if s < seq - self.WINDOW:
                        d['lost'] += 1
                    elif d['stop'] is None or s <= d['stop']:
                        d['missing'][s] = [0, float('-inf')]
                d['highest'] = seq
            elif seq in d['missing']:
                del d['missing'][seq]
                d['recovered'] += 1
            else:
                return False
            if d['stop'] is not None and seq > d['stop']:
                return False
            d['packets'] += 1
            return True

    def due(self, now):
        out = {}
        with self._lock:
            for dev, d in self._devs.items():
                req = []
                for s in sorted(d['missing']):
                    tries, last = d['missing'][s]
                    if now - last < self.RETRY_S:
                        continue
                    if tries >= self.MAX_TRIES or s < d['highest'] - self.WINDOW:
                        del d['missing'][s]
                        d['lost'] += 1
                    elif len(req) < self.MAX_PER_REQUEST:
                        d['missing'][s] = [tries + 1, now]
                        req.append(s)
                if req:
                    out[dev] = req
        return out

    def pending(self):
        with self._lock:
            return sum(len(d['missing']) for d in self._devs.values())

    def has_devices(self):
        with self._lock:
            return bool(self._devs)

    def freeze(self):
        with self._lock:
            self._frozen = True
            for d in self._devs.values():
                d['stop'] = d['highest'] + 1

    def finish(self):
        with self._lock:
            for d in self._devs.values():
                d['lost'] += len(d['missing'])
                d['missing'] = {}

    def summary(self):
        with self._lock:
            return {dev: {'packets': d['packets'], 'recovered': d['recovered'], 'lost': d['lost']}
                    for dev, d in self._devs.items()}


# Recording state
recording_state = {
    'is_recording': False,
    'recorder': None,  # BufferedRecorder instance
    'session_start': None,
    'location': '',
    'notes': '',
    'samples_received': 0,
    'device_status': {},
    'sync_offsets': {},  # device_id -> {'device_millis': int, 'pi_time': str}
    'tracker': None,  # SeqTracker for the current recording
    'stopping': False,
}

STOP_DRAIN_MIN_S = 0.25
# Five sensors with gyro write ~80 bytes/row x 1250 rows/s ~= 6 MB a minute.
RECORD_BYTES_PER_MIN = 6_000_000
DISK_LOW_BYTES = 500_000_000


def disk_status():
    try:
        free = shutil.disk_usage(DATA_DIR).free
    except OSError:
        return None
    return {'free_bytes': free,
            'minutes_left': free // RECORD_BYTES_PER_MIN,
            'low': free < DISK_LOW_BYTES}
STOP_DRAIN_MAX_S = 2.0

# Module-level ref to the listener socket so send_sync_broadcast() can use it
_listener_sock = None
# Track device IPs seen by the listener (device_id -> ip)
_device_addrs = {}


def send_sync_broadcast():
    """Send SYNC to all sensors via unicast to known IPs + broadcast for unknown."""
    # Unicast to every device IP we've seen — guaranteed to reach them
    for device_id, ip in _device_addrs.items():
        if _listener_sock:
            try:
                _listener_sock.sendto(b"SYNC", (ip, UDP_PORT))
                print(f"Sent SYNC unicast to {device_id} at {ip}")
            except OSError as e:
                print(f"Failed to send SYNC to {ip}: {e}")

    # Also try broadcast for devices we haven't seen yet
    if _listener_sock:
        try:
            _listener_sock.sendto(b"SYNC", ("255.255.255.255", UDP_PORT))
            print("Sent SYNC broadcast")
        except OSError as e:
            print(f"Broadcast failed (non-fatal): {e}")


def handle_packet(decoded, sender_ip):
    """Route one decoded UDP payload from a stick."""
    if decoded == "SYNC":
        return

    if decoded.startswith("SYNC_ACK,"):
        parts = decoded.split(',')
        if len(parts) >= 3:
            device_id = parts[1]
            device_millis = int(parts[2])
            _device_addrs[device_id] = sender_ip
            recording_state['sync_offsets'][device_id] = {
                'device_millis': device_millis,
                'pi_time': datetime.datetime.now().isoformat()
            }
            print(f"SYNC_ACK from {device_id} ({sender_ip}): millis={device_millis}")
    elif decoded.startswith("BAT,"):
        parts = decoded.split(',')
        device_id = parts[1]
        voltage = float(parts[2])
        percent = float(parts[3])
        fifo_overflows = int(parts[4]) if len(parts) >= 5 else 0
        # Field 6 (charging flag) is optional — older firmware omits it.
        # Treat absence as "not charging" so mixed-version fleets work.
        charging = bool(int(parts[5])) if len(parts) >= 6 else False
        # Field 7 (firmware version) is optional. Pre-OTA sticks don't
        # send one; we mark them 'unknown' so the UI can distinguish
        # "out-of-date" from "never-reported" and suppress the update
        # banner until at least one stick has reported a real version.
        firmware_version = parts[6].strip() if len(parts) >= 7 else 'unknown'
        # Field 8 (hardware type) arrived with StickS3 support; every stick
        # that predates it is a Plus.
        hardware = parts[7].strip() if len(parts) >= 8 else firmware_manager.DEFAULT_BOARD
        _device_addrs[device_id] = sender_ip
        recording_state['device_status'][device_id] = {
            'voltage': voltage,
            'percent': percent,
            'fifo_overflows': fifo_overflows,
            'charging': charging,
            'firmware_version': firmware_version,
            'hardware': hardware,
            'last_seen': datetime.datetime.now().isoformat()
        }
    elif recording_state['is_recording'] and recording_state['recorder']:
        recorder = recording_state['recorder']
        timestamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")
        if decoded.startswith("D,"):
            head, _, body = decoded.partition('|')
            _, device_id, boot, seq = head.split(',')
            _device_addrs[device_id] = sender_ip
            tracker = recording_state['tracker']
            if tracker is None or not tracker.accept(device_id, boot, int(seq), time.monotonic()):
                return
            samples = body.split('|')
        else:
            samples = decoded.split('|')
            # Track device IP once from first sample in batch
            first = samples[0].split(',', 2) if samples else []
            if len(first) >= 2:
                _device_addrs[first[0]] = sender_ip

        for sample in samples:
            if sample.strip() and not sample.startswith('BAT'):
                recorder.append(f"{timestamp},{sample}\n")
                recording_state['samples_received'] += 1


def _send_resend(device_id, seqs):
    ip = _device_addrs.get(device_id)
    if ip and _listener_sock:
        try:
            _listener_sock.sendto(("RESEND," + ",".join(map(str, seqs))).encode(), (ip, UDP_PORT))
        except OSError as e:
            print(f"Failed to send RESEND to {device_id}: {e}")


def resend_tick():
    tracker = recording_state.get('tracker')
    if recording_state['is_recording'] and tracker is not None:
        for device_id, seqs in tracker.due(time.monotonic()).items():
            _send_resend(device_id, seqs)


def resend_worker():
    while True:
        time.sleep(0.1)
        try:
            resend_tick()
        except Exception as e:
            print(f"Error in resend worker: {e}")


def udp_listener():
    """Background thread to receive UDP data"""
    global _listener_sock
    _listener_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    _listener_sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    _listener_sock.bind(("0.0.0.0", UDP_PORT))
    _listener_sock.settimeout(1.0)

    while True:
        try:
            data, addr = _listener_sock.recvfrom(4096)
            handle_packet(data.decode('utf-8').strip(), addr[0])
        except socket.timeout:
            continue
        except Exception as e:
            print(f"Error in UDP listener: {e}")

listener_thread = threading.Thread(target=udp_listener, daemon=True)
listener_thread.start()
threading.Thread(target=resend_worker, daemon=True).start()


# Runtime-state schema versions. Bump the constant AND add a matching
# migration block in _migrate_* whenever you change the shape of the
# corresponding JSON file. See CLAUDE.md for the convention.
PROTOCOLS_SCHEMA_VERSION = 1
DEVICE_CONFIG_SCHEMA_VERSION = 2
CROUP_POSITION = {"id": "croup", "label": "Croup"}


def _migrate_device_config(data):
    """Bring device config forward to DEVICE_CONFIG_SCHEMA_VERSION.

    Returns (data, changed). `changed=True` means callers should persist.
    Each future migration is an `if version < N:` block that mutates data
    in-place and bumps `version`. Keep them idempotent.
    """
    version = data.get('schema_version', 0)
    original_version = version

    # v0 -> v1: pre-versioning file. Stamp the field so future migrations
    # have a floor to compare against.
    if version < 1:
        version = 1

    # v1 -> v2: croup position for the StickS3 rear-body sensor.
    if version < 2:
        positions = data.setdefault('positions', [])
        if not any(p.get('id') == CROUP_POSITION['id'] for p in positions):
            positions.append(dict(CROUP_POSITION))
        version = 2

    data['schema_version'] = version
    return data, version != original_version


def load_device_config():
    """Load device configuration from JSON file, running schema migrations
    and persisting any upgrade so future loads are a no-op."""
    if DEVICE_CONFIG_FILE.exists():
        with open(DEVICE_CONFIG_FILE, 'r') as f:
            data = json.load(f)
        data, migrated = _migrate_device_config(data)
        if migrated:
            save_device_config(data)
        return data
    # In-memory default for a Pi that hasn't saved a config yet. Stamped
    # with the current schema so fresh installs never run a migration.
    return {
        "schema_version": DEVICE_CONFIG_SCHEMA_VERSION,
        "devices": {},
        "positions": [
            {"id": "left_front", "label": "Left Front Leg"},
            {"id": "right_front", "label": "Right Front Leg"},
            {"id": "left_rear", "label": "Left Rear Leg"},
            {"id": "right_rear", "label": "Right Rear Leg"},
            {"id": "poll", "label": "Poll"},
            {"id": "withers", "label": "Withers"},
            {"id": "girth", "label": "Girth"},
            dict(CROUP_POSITION),
        ]
    }


def save_device_config(config):
    """Save device configuration to JSON file"""
    with open(DEVICE_CONFIG_FILE, 'w') as f:
        json.dump(config, f, indent=2)


DEFAULT_PROTOCOLS = {
    "schema_version": PROTOCOLS_SCHEMA_VERSION,
    "protocols": [
        {
            "id": "proto-standard-lameness",
            "name": "Standard Lameness Exam",
            "is_favorite": True,
            "steps": [
                {"id": "s1", "instruction": "Walk in hand down and back on soft ground"},
                {"id": "s2", "instruction": "Trot in hand down and back on soft ground"},
                {"id": "s3", "instruction": "Lunge to the left on soft ground"},
                {"id": "s4", "instruction": "Lunge to the right on soft ground"},
                {"id": "s5", "instruction": "Walk in hand down and back on hard ground"},
                {"id": "s6", "instruction": "Trot in hand down and back on hard ground"},
                {"id": "s7", "instruction": "Lunge to the left on hard ground"},
                {"id": "s8", "instruction": "Lunge to the right on hard ground"}
            ]
        }
    ]
}


def _migrate_protocols(data):
    """Bring protocols forward to PROTOCOLS_SCHEMA_VERSION. Same shape and
    contract as _migrate_device_config — see that docstring."""
    version = data.get('schema_version', 0)
    original_version = version

    # v0 -> v1: pre-versioning file. No data shape change, just stamping.
    if version < 1:
        version = 1

    data['schema_version'] = version
    return data, version != original_version


def load_protocols():
    """Load protocols from JSON file, seeding defaults on first run and
    running schema migrations on existing files."""
    if not PROTOCOLS_FILE.exists():
        save_protocols(DEFAULT_PROTOCOLS)
        return json.loads(json.dumps(DEFAULT_PROTOCOLS))
    with open(PROTOCOLS_FILE, 'r') as f:
        data = json.load(f)
    data, migrated = _migrate_protocols(data)
    if migrated:
        save_protocols(data)
    return data


def save_protocols(data):
    """Save protocols to JSON file."""
    with open(PROTOCOLS_FILE, 'w') as f:
        json.dump(data, f, indent=2)


def _find_protocol(data, protocol_id):
    for proto in data.get('protocols', []):
        if proto.get('id') == protocol_id:
            return proto
    return None


def _normalize_steps(steps):
    """Ensure each step has an id and instruction; strip extra fields."""
    normalized = []
    for step in steps or []:
        instruction = (step.get('instruction') or '').strip()
        if not instruction:
            continue
        normalized.append({
            'id': step.get('id') or f"s-{uuid.uuid4().hex[:8]}",
            'instruction': instruction
        })
    return normalized


@app.route('/')
def index():
    return render_template('index.html')

@app.route('/sessions')
def sessions_page():
    return render_template('sessions.html')

@app.route('/config')
@app.route('/settings')
def settings_page():
    return render_template('settings.html')

@app.route('/protocols')
def protocols_page():
    return render_template('protocols.html')

@app.route('/view/<filename>')
def view_session(filename):
    return render_template('view_session.html', filename=filename)

@app.route('/api/status')
def status():
    """Get current recording status"""
    # Check device connection status (if no update in 60 seconds, mark disconnected)
    now = datetime.datetime.now()
    for device_id in list(recording_state['device_status'].keys()):
        last_seen_str = recording_state['device_status'][device_id]['last_seen']
        last_seen = datetime.datetime.fromisoformat(last_seen_str)
        seconds_since = (now - last_seen).total_seconds()
        
        recording_state['device_status'][device_id]['connected'] = (seconds_since < 60)
        recording_state['device_status'][device_id]['seconds_ago'] = int(seconds_since)
    
    response = {
        'is_recording': recording_state['is_recording'],
        'samples_received': recording_state['samples_received'],
        'device_status': recording_state['device_status'],
        'location': recording_state['location'],
        'notes': recording_state['notes'],
        'sync_offsets': recording_state['sync_offsets'],
        'disk': disk_status(),
        'write_error': recording_state['recorder'].error if recording_state['recorder'] else None,
    }
    
    if recording_state['session_start']:
        duration = (datetime.datetime.now() - recording_state['session_start']).total_seconds()
        response['duration'] = duration
    
    return jsonify(response)


@app.route('/api/device_config')
def get_device_config():
    """Get current device configuration"""
    return jsonify(load_device_config())


@app.route('/api/device_config', methods=['POST'])
def update_device_config():
    """Update device configuration"""
    config = request.json
    save_device_config(config)
    return jsonify({'success': True})


FAVORITE_LIMIT = 2


@app.route('/api/protocols')
def get_protocols():
    """List all protocols."""
    return jsonify(load_protocols())


@app.route('/api/protocols', methods=['POST'])
def create_protocol():
    """Create a new protocol. Body: {name, steps: [{instruction}]}."""
    body = request.json or {}
    name = (body.get('name') or '').strip()
    if not name:
        return jsonify({'error': 'name is required'}), 400

    data = load_protocols()
    new_proto = {
        'id': f"proto-{uuid.uuid4().hex[:10]}",
        'name': name,
        'is_favorite': False,
        'steps': _normalize_steps(body.get('steps', []))
    }
    data.setdefault('protocols', []).append(new_proto)
    save_protocols(data)
    return jsonify(new_proto)


@app.route('/api/protocols/<protocol_id>', methods=['PUT'])
def update_protocol(protocol_id):
    """Replace name/steps for a protocol. Favorite flag is handled separately."""
    body = request.json or {}
    data = load_protocols()
    proto = _find_protocol(data, protocol_id)
    if not proto:
        return jsonify({'error': 'not found'}), 404

    if 'name' in body:
        name = (body.get('name') or '').strip()
        if not name:
            return jsonify({'error': 'name cannot be empty'}), 400
        proto['name'] = name
    if 'steps' in body:
        proto['steps'] = _normalize_steps(body.get('steps', []))

    save_protocols(data)
    return jsonify(proto)


@app.route('/api/protocols/<protocol_id>', methods=['DELETE'])
def delete_protocol(protocol_id):
    """Remove a protocol."""
    data = load_protocols()
    before = len(data.get('protocols', []))
    data['protocols'] = [p for p in data.get('protocols', []) if p.get('id') != protocol_id]
    if len(data['protocols']) == before:
        return jsonify({'error': 'not found'}), 404
    save_protocols(data)
    return jsonify({'success': True})


@app.route('/api/protocols/<protocol_id>/favorite', methods=['POST'])
def set_protocol_favorite(protocol_id):
    """Toggle favorite flag. Enforces a cap of FAVORITE_LIMIT favorites."""
    body = request.json or {}
    is_favorite = bool(body.get('is_favorite'))

    data = load_protocols()
    proto = _find_protocol(data, protocol_id)
    if not proto:
        return jsonify({'error': 'not found'}), 404

    if is_favorite and not proto.get('is_favorite'):
        current_favs = [p for p in data.get('protocols', []) if p.get('is_favorite')]
        if len(current_favs) >= FAVORITE_LIMIT:
            return jsonify({
                'error': f'at most {FAVORITE_LIMIT} favorites allowed',
                'current_favorites': [{'id': p['id'], 'name': p['name']} for p in current_favs]
            }), 409

    proto['is_favorite'] = is_favorite
    save_protocols(data)
    return jsonify(proto)


@app.route('/api/defaults/protocols', methods=['POST'])
def restore_default_protocols():
    """Overwrite protocols.json with DEFAULT_PROTOCOLS — the "Restore Defaults"
    button on /protocols. Destructive on purpose: a user who hit this wants a
    clean slate, not a merge."""
    save_protocols(DEFAULT_PROTOCOLS)
    return jsonify(load_protocols())


@app.route('/api/start', methods=['POST'])
def start_recording():
    if recording_state['is_recording']:
        return jsonify({'error': 'Already recording'}), 400

    data = request.json
    location = data.get('location', 'unknown')
    horse = (data.get('horse') or '').strip()
    protocol_name = (data.get('protocol_name') or '').strip()
    step_instruction = (data.get('step_instruction') or '').strip()
    try:
        iteration = int(data.get('iteration') or 1)
    except (TypeError, ValueError):
        iteration = 1
    # When running a protocol, the step instruction is authoritative for notes.
    notes = step_instruction if step_instruction else data.get('notes', '')

    timestamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    filename = os.path.join(DATA_DIR, f"session_{timestamp}.csv")

    # Create buffered recorder
    recorder = BufferedRecorder(filename, flush_interval_ms=500, buffer_size=1000)

    # Get current device config and embed in header
    device_config = load_device_config()

    # Prepare headers
    headers = [
        f"# Location: {location}",
        f"# Notes: {notes}",
        f"# Start Time: {datetime.datetime.now().isoformat()}",
        f"# Device Config: {json.dumps(device_config['devices'])}",
    ]
    if horse:
        headers.append(f"# Horse: {horse}")
    if protocol_name:
        headers.append(f"# Protocol: {protocol_name}")
        headers.append(f"# Step Iteration: {iteration}")
    headers.append("timestamp,device_id,millis_time,accel_x,accel_y,accel_z,gyro_x,gyro_y,gyro_z")

    recorder.start(headers)

    recording_state['is_recording'] = True
    recording_state['recorder'] = recorder
    recording_state['session_start'] = datetime.datetime.now()
    recording_state['location'] = location
    recording_state['notes'] = notes
    recording_state['samples_received'] = 0
    recording_state['sync_offsets'] = {}
    recording_state['tracker'] = SeqTracker()
    recording_state['stopping'] = False

    # Send sync broadcast twice for reliability
    send_sync_broadcast()
    threading.Timer(0.5, send_sync_broadcast).start()

    return jsonify({
        'success': True,
        'filename': filename,
        'start_time': recording_state['session_start'].isoformat()
    })

@app.route('/api/stop', methods=['POST'])
def stop_recording():
    if not recording_state['is_recording'] or recording_state.get('stopping'):
        return jsonify({'error': 'Not recording'}), 400
    recording_state['stopping'] = True

    recorder = recording_state['recorder']
    write_error = None
    end_time = datetime.datetime.now()
    duration = (end_time - recording_state['session_start']).total_seconds()

    packet_loss = _drain_resends()
    samples = recording_state['samples_received']

    if recorder:
        footers = [
            f"# End Time: {end_time.isoformat()}",
            f"# Total Samples: {samples}",
            f"# Sync Offsets: {json.dumps(recording_state['sync_offsets'])}",
            f"# Packet Loss: {json.dumps(packet_loss)}",
        ]
        recorder.stop(footers)
        write_error = recorder.error
        if any(d['recovered'] for d in packet_loss.values()):
            try:
                _reorder_recovered_rows(recorder.filepath)
            except Exception as e:
                # The file is complete, just not in order; loaders sort by time.
                print(f"Could not reorder recovered rows: {e}")

    recording_state['is_recording'] = False
    recording_state['recorder'] = None
    recording_state['session_start'] = None
    recording_state['tracker'] = None
    recording_state['stopping'] = False

    return jsonify({
        'success': True,
        'duration': duration,
        'samples_recorded': samples,
        'packet_loss': packet_loss,
        'write_error': write_error,
    })


def _reorder_recovered_rows(path):
    """Resent rows were appended when they arrived; put each device's rows
    back in millis_time order. Every row keeps its slot in the arrival
    interleave, so only rows of the same device swap places."""
    with open(path) as f:
        lines = f.readlines()
    data_idx = [i for i, l in enumerate(lines)
                if l.strip() and not l.startswith('#') and not l.startswith('timestamp,')]
    per_dev = {}
    for i in data_idx:
        dev = lines[i].split(',', 3)[1]
        per_dev.setdefault(dev, []).append(lines[i])
    for rows in per_dev.values():
        rows.sort(key=lambda l: int(l.split(',', 3)[2]))
    queues = {dev: iter(rows) for dev, rows in per_dev.items()}
    for i in data_idx:
        lines[i] = next(queues[lines[i].split(',', 3)[1]])
    tmp = path + '.tmp'
    try:
        with open(tmp, 'w') as f:
            f.writelines(lines)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def _drain_resends():
    """Keep receiving for a moment after Stop so missing packets can arrive."""
    tracker = recording_state.get('tracker')
    if tracker is None:
        return {}
    tracker.freeze()
    if tracker.has_devices():
        t0 = time.monotonic()
        while time.monotonic() - t0 < STOP_DRAIN_MAX_S:
            if time.monotonic() - t0 >= STOP_DRAIN_MIN_S and tracker.pending() == 0:
                break
            time.sleep(0.05)
    tracker.finish()
    return tracker.summary()

@app.route('/api/sync', methods=['POST'])
def trigger_sync():
    """Manually trigger a sync broadcast to all sensors."""
    if not recording_state['is_recording']:
        return jsonify({'error': 'Not recording'}), 400
    recording_state['sync_offsets'] = {}
    send_sync_broadcast()
    threading.Timer(0.5, send_sync_broadcast).start()
    return jsonify({'success': True})


def _scan_sessions():
    """Return parsed session list (newest first). Shared by /api/sessions and
    /api/recent_horses so we don't duplicate file-scan logic."""
    sessions = []
    for filename in sorted(os.listdir(DATA_DIR), reverse=True):
        if not (filename.startswith('session_') and filename.endswith('.csv')):
            continue
        filepath = os.path.join(DATA_DIR, filename)

        metadata = {}
        with open(filepath, 'r') as f:
            for line in f:
                if line.startswith('# Location:'):
                    metadata['location'] = line.split(':', 1)[1].strip()
                elif line.startswith('# Notes:'):
                    metadata['notes'] = line.split(':', 1)[1].strip()
                elif line.startswith('# Start Time:'):
                    metadata['start_time'] = line.split(':', 1)[1].strip()
                elif line.startswith('# Horse:'):
                    metadata['horse'] = line.split(':', 1)[1].strip()
                elif line.startswith('# Total Samples:'):
                    metadata['samples'] = line.split(':', 1)[1].strip()
                elif not line.startswith('#'):
                    break

        stat = os.stat(filepath)
        sessions.append({
            'filename': filename,
            'size': stat.st_size,
            'modified': datetime.datetime.fromtimestamp(stat.st_mtime).isoformat(),
            'metadata': metadata
        })
    return sessions


@app.route('/api/sessions')
def list_sessions():
    return jsonify(_scan_sessions())


@app.route('/api/recent_horses')
def recent_horses():
    """Distinct horse names from recent sessions, newest first, case-insensitive dedup."""
    seen = []
    seen_lower = set()
    for session in _scan_sessions()[:100]:
        name = (session.get('metadata') or {}).get('horse')
        if name and name.lower() not in seen_lower:
            seen_lower.add(name.lower())
            seen.append(name)
            if len(seen) >= 10:
                break
    return jsonify({'horses': seen})

DEFAULT_SAMPLE_RATE = 250
RATE_WINDOW_SAMPLES = 50


def estimate_sample_rate(millis):
    """Samples per second for one device, from its millis_time column.

    Spans across RATE_WINDOW_SAMPLES rows instead of single deltas because
    timestamps are whole milliseconds: at 400 Hz single deltas are 2 or 3 ms,
    never 2.5. The median ignores windows that straddle a lost-packet gap."""
    if len(millis) < 2:
        return DEFAULT_SAMPLE_RATE
    k = min(RATE_WINDOW_SAMPLES, len(millis) - 1)
    spans = sorted(millis[i + k] - millis[i] for i in range(len(millis) - k))
    median = spans[len(spans) // 2]
    if median <= 0:
        return DEFAULT_SAMPLE_RATE
    return round(1000 * k / median)


@app.route('/api/session_data/<filename>')
def get_session_data(filename):
    """Get accelerometer data for plotting (multi-device support)"""
    filepath = os.path.join(DATA_DIR, filename)

    if not os.path.exists(filepath):
        return jsonify({'error': 'File not found'}), 404

    with open(filepath, 'r') as f:
        lines = f.readlines()

    # Extract device config and horse name from header. These travel with the
    # response so the session viewer can show who the recording was for.
    device_config = {}
    horse = None
    for line in lines:
        if line.startswith('# Device Config:'):
            try:
                config_json = line.split(':', 1)[1].strip()
                device_config = json.loads(config_json)
            except (json.JSONDecodeError, IndexError):
                pass
        elif line.startswith('# Horse:'):
            horse = line.split(':', 1)[1].strip()
        elif not line.startswith('#'):
            break

    # Find where data starts
    data_start_idx = 0
    for i, line in enumerate(lines):
        if not line.startswith('#'):
            data_start_idx = i + 1
            break

    # Group data by device_id
    devices = {}
    sample_count = 0

    for line in lines[data_start_idx:]:
        if sample_count >= 10000:  # Limit to 10k points total
            break

        line = line.strip()
        if not line:
            continue

        parts = line.split(',')
        if len(parts) >= 6:  # timestamp,device_id,sequence,x,y,z[,gx,gy,gz]
            try:
                timestamp = parts[0]
                device_id = parts[1]
                millis = int(parts[2])
                x = float(parts[3])
                y = float(parts[4])
                z = float(parts[5])
                mag = math.sqrt(x*x + y*y + z*z)

                if device_id not in devices:
                    devices[device_id] = {
                        'timestamps': [],
                        'millis': [],
                        'accel_x': [],
                        'accel_y': [],
                        'accel_z': [],
                        'magnitude': [],
                        'gyro_x': [],
                        'gyro_y': [],
                        'gyro_z': [],
                        'config': device_config.get(device_id, {})
                    }

                devices[device_id]['timestamps'].append(timestamp)
                devices[device_id]['millis'].append(millis)
                devices[device_id]['accel_x'].append(x)
                devices[device_id]['accel_y'].append(y)
                devices[device_id]['accel_z'].append(z)
                devices[device_id]['magnitude'].append(mag)

                if len(parts) >= 9:
                    devices[device_id]['gyro_x'].append(float(parts[6]))
                    devices[device_id]['gyro_y'].append(float(parts[7]))
                    devices[device_id]['gyro_z'].append(float(parts[8]))

                sample_count += 1

            except (ValueError, IndexError) as e:
                print(f"Error parsing line: {line} - {e}")
                continue

    print(f"Loaded {sample_count} samples from {filename} across {len(devices)} devices")

    for device in devices.values():
        millis = device.pop('millis')
        device['sample_rate'] = estimate_sample_rate(millis)
        device['time_s'] = [(m - millis[0]) / 1000 for m in millis]

    return jsonify({
        'devices': devices,
        'device_config': device_config,
        'sample_count': sample_count,
        'horse': horse,
    })


@app.route('/api/download/<filename>')
def download_session(filename):
    """Download raw CSV file"""
    filepath = os.path.join(DATA_DIR, filename)
    if os.path.exists(filepath):
        return send_file(filepath, as_attachment=True)
    return jsonify({'error': 'File not found'}), 404


@app.route('/api/download_batch', methods=['POST'])
def download_batch():
    """Download multiple session CSVs as a zip file"""
    data = request.json
    filenames = data.get('filenames', [])
    if not filenames:
        return jsonify({'error': 'No filenames provided'}), 400

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as zf:
        for filename in filenames:
            filepath = os.path.join(DATA_DIR, filename)
            if os.path.exists(filepath):
                zf.write(filepath, filename)

    buf.seek(0)
    return send_file(buf, mimetype='application/zip',
                     as_attachment=True, download_name='sessions.zip')


@app.route('/api/segment/<filename>')
def segment_session(filename):
    """Segment gait with configurable parameters"""
    filepath = os.path.join(DATA_DIR, filename)

    if not os.path.exists(filepath):
        return jsonify({'error': 'File not found'}), 404

    # Get parameters from query string
    movement_threshold = float(request.args.get('movement', 0.02))
    variance_threshold = float(request.args.get('variance', 2.0))
    frequency_threshold = float(request.args.get('frequency', 0.3))
    min_segment = float(request.args.get('min_segment', 2.0))

    devices = {}
    with open(filepath, 'r') as f:
        for line in f:
            if line.startswith('#') or line.startswith('timestamp,'):
                continue
            parts = line.strip().split(',')
            if len(parts) >= 6:
                try:
                    millis = int(parts[2])
                    x = float(parts[3])
                    y = float(parts[4])
                    z = float(parts[5])
                except ValueError:
                    continue
                d = devices.setdefault(parts[1], {'millis': [], 'magnitude': []})
                d['millis'].append(millis)
                d['magnitude'].append(math.sqrt(x*x + y*y + z*z))

    device_id = request.args.get('device') or next(iter(devices), None)
    if device_id is not None and device_id not in devices:
        return jsonify({'error': f'Device {device_id} not in session'}), 404
    samples = devices.get(device_id, {'millis': [], 'magnitude': []})
    sample_rate = estimate_sample_rate(samples['millis'])

    segments = segment_gait(
        samples['magnitude'],
        sample_rate=sample_rate,
        movement_threshold=movement_threshold,
        variance_threshold=variance_threshold,
        frequency_threshold=frequency_threshold,
        min_segment_seconds=min_segment
    )
    segments['device_id'] = device_id
    segments['sample_rate'] = sample_rate

    return jsonify(segments)


# --- Cloud upload ---

upload_states = {}


def parse_csv_for_upload(filepath):
    """Parse a session CSV and return structured data for cloud upload."""
    filename = os.path.basename(filepath)
    # session_20250110_143000.csv -> 20250110_143000
    session_id = filename.replace('session_', '').replace('.csv', '')

    metadata = {
        'session_id': session_id,
        'location': '',
        'notes': '',
        'start_time': None,
        'end_time': None,
        'total_samples': 0,
        'device_config': '{}',
    }
    device_config = {}
    readings = []

    with open(filepath, 'r') as f:
        for line in f:
            line = line.strip()
            if line.startswith('# Location:'):
                metadata['location'] = line.split(':', 1)[1].strip()
            elif line.startswith('# Notes:'):
                metadata['notes'] = line.split(':', 1)[1].strip()
            elif line.startswith('# Start Time:'):
                metadata['start_time'] = line.split(':', 1)[1].strip()
            elif line.startswith('# End Time:'):
                metadata['end_time'] = line.split(':', 1)[1].strip()
            elif line.startswith('# Total Samples:'):
                metadata['total_samples'] = int(line.split(':', 1)[1].strip())
            elif line.startswith('# Device Config:'):
                try:
                    config_json = line.split(':', 1)[1].strip()
                    device_config = json.loads(config_json)
                    metadata['device_config'] = config_json
                except (json.JSONDecodeError, IndexError):
                    pass
            elif line.startswith('#') or line.startswith('timestamp,'):
                continue
            elif line:
                parts = line.split(',')
                if len(parts) >= 6:
                    try:
                        device_id = parts[1]  # Keep as string (4-char hex from MAC address)
                        x = float(parts[3])
                        y = float(parts[4])
                        z = float(parts[5])
                        mag = math.sqrt(x * x + y * y + z * z)
                        millis_time = int(parts[2])
                        position = ''
                        if device_id in device_config:
                            position = device_config[device_id].get('position', '')

                        reading = {
                            'session_id': session_id,
                            'device_id': device_id,
                            'position': position,
                            'millis_time': millis_time,
                            'timestamp': parts[0].replace(' ', 'T', 1) + 'Z',
                            'accel_x': x,
                            'accel_y': y,
                            'accel_z': z,
                            'magnitude': mag,
                            'gyro_x': 0.0,
                            'gyro_y': 0.0,
                            'gyro_z': 0.0,
                        }
                        if len(parts) >= 9:
                            reading['gyro_x'] = float(parts[6])
                            reading['gyro_y'] = float(parts[7])
                            reading['gyro_z'] = float(parts[8])
                        readings.append(reading)
                    except (ValueError, IndexError):
                        continue

    return session_id, metadata, device_config, readings


def _do_upload(filename, horse_name):
    """Background worker to upload a session to the cloud."""
    filepath = os.path.join(DATA_DIR, filename)
    upload_states[filename] = {'status': 'parsing', 'progress': 0, 'error': None}

    try:
        session_id, metadata, device_config, readings = parse_csv_for_upload(filepath)

        metadata['horse_name'] = horse_name or None
        metadata['uploaded_at'] = datetime.datetime.utcnow().strftime('%Y-%m-%dT%H:%M:%S.%fZ')

        # Normalize timestamps to RFC 3339 (required by Moose): 2026-02-22T20:30:33.848649Z
        for key in ('start_time', 'end_time'):
            if metadata.get(key):
                val = metadata[key]
                if 'T' not in val:
                    val = val.replace(' ', 'T', 1)
                if not val.endswith('Z'):
                    val = val + 'Z'
                metadata[key] = val

        upload_states[filename] = {'status': 'uploading_meta', 'progress': 5, 'error': None}

        headers = {}
        if CLOUD_API_KEY:
            headers['Authorization'] = f'Bearer {CLOUD_API_KEY}'
        headers['Content-Type'] = 'application/json'

        # Step 1: Upload session metadata
        resp = http_requests.post(
            f"{CLOUD_URL}/ingest/session-meta",
            json=metadata,
            headers=headers,
            timeout=30,
        )
        resp.raise_for_status()

        # Step 2: Upload sensor readings in chunks
        total = len(readings)
        chunk_size = 5000
        for i in range(0, total, chunk_size):
            chunk = readings[i:i + chunk_size]
            progress = 10 + int(85 * min(i + chunk_size, total) / max(total, 1))
            upload_states[filename] = {'status': 'uploading_readings', 'progress': progress, 'error': None}

            resp = http_requests.post(
                f"{CLOUD_URL}/ingest/sensor-reading",
                json=chunk,
                headers=headers,
                timeout=60,
            )
            resp.raise_for_status()

        upload_states[filename] = {'status': 'complete', 'progress': 100, 'error': None}

    except Exception as e:
        upload_states[filename] = {'status': 'error', 'progress': 0, 'error': str(e)}


@app.route('/api/cloud_status')
def cloud_status():
    """Check if cloud upload is configured."""
    configured = bool(CLOUD_URL and http_requests)
    return jsonify({'configured': configured, 'url': CLOUD_URL if configured else None})


@app.route('/api/upload/<filename>', methods=['POST'])
def upload_session(filename):
    """Start uploading a session to the cloud."""
    if not CLOUD_URL:
        return jsonify({'error': 'Cloud URL not configured'}), 400
    if not http_requests:
        return jsonify({'error': 'requests library not installed'}), 400

    filepath = os.path.join(DATA_DIR, filename)
    if not os.path.exists(filepath):
        return jsonify({'error': 'File not found'}), 404

    if filename in upload_states and upload_states[filename]['status'] in ('parsing', 'uploading_meta', 'uploading_readings'):
        return jsonify({'error': 'Upload already in progress'}), 409

    data = request.json or {}
    horse_name = data.get('horse_name', '')

    thread = threading.Thread(target=_do_upload, args=(filename, horse_name), daemon=True)
    thread.start()

    return jsonify({'success': True, 'status': 'started'})


@app.route('/api/upload_status/<filename>')
def upload_status(filename):
    """Get upload progress for a session."""
    state = upload_states.get(filename, {'status': 'none', 'progress': 0, 'error': None})
    return jsonify(state)


@app.route('/api/firmware')
def firmware_status():
    """Summary of what firmware the Pi can build and ship."""
    return jsonify({
        'available_version': firmware_manager.available_version(),
        'toolchain_installed': firmware_manager.toolchain_installed(),
        'build_bin_exists': firmware_manager.FIRMWARE_BIN.exists(),
        'builds': {board: firmware_manager.firmware_bin(board).exists()
                   for board in firmware_manager.BOARDS},
        'ota_enabled': bool(os.getenv('OTA_PASSWORD')),
    })


def _resolve_flash_targets(body):
    """Return a list of (device_id, current_version) the caller wants to flash.
    Enforces: each target is currently charging AND its reported version
    differs from the source version. Returns (targets, error_response_or_None)."""
    device_status = recording_state.get('device_status', {})
    available = firmware_manager.available_version()

    # Stamp connection state — `connected` is derived in /api/status, but the
    # flash endpoint needs to reason about it too, so mirror the logic.
    now = datetime.datetime.now()
    plugged = {}
    for dev_id, info in device_status.items():
        last_seen = datetime.datetime.fromisoformat(info['last_seen'])
        if (now - last_seen).total_seconds() >= 60:
            continue
        if info.get('charging'):
            plugged[dev_id] = info

    if body.get('all_plugged_in'):
        candidate_ids = list(plugged.keys())
    else:
        candidate_ids = list(body.get('device_ids') or [])

    if not candidate_ids:
        return None, (jsonify({
            'error': 'no devices selected — plug sticks into the charging hub first',
            'plugged_in_ids': list(plugged.keys()),
        }), 409)

    targets = []
    not_charging = []
    already_current = []
    for dev_id in candidate_ids:
        info = device_status.get(dev_id)
        if not info or dev_id not in plugged:
            not_charging.append(dev_id)
            continue
        current = info.get('firmware_version', 'unknown')
        if current == available:
            already_current.append(dev_id)
            continue
        targets.append((dev_id, current))

    if not_charging:
        return None, (jsonify({
            'error': 'one or more target devices are not plugged in',
            'not_charging': not_charging,
        }), 409)

    return targets, None


@app.route('/api/firmware/flash', methods=['POST'])
def firmware_flash():
    """Flash the plugged-in fleet (or a specific subset). Kicks off a
    background thread; the UI polls /api/firmware/flash_status for progress."""
    if recording_state.get('is_recording'):
        return jsonify({
            'error': 'cannot flash while a recording is active — stop first'
        }), 409

    if firmware_manager.flash_state.get('active'):
        return jsonify({'error': 'a flash is already in progress'}), 409

    if not firmware_manager.toolchain_installed():
        return jsonify({
            'error': 'firmware toolchain not installed on this Pi. '
                     'Run `sudo ./install.sh` from the repo root.'
        }), 409

    ota_password = os.getenv('OTA_PASSWORD', '')
    if not ota_password:
        return jsonify({
            'error': 'OTA_PASSWORD is not set in the Pi .env file — '
                     'rerun install.sh to generate one.'
        }), 409

    body = request.json or {}
    targets, err = _resolve_flash_targets(body)
    if err is not None:
        return err

    if not targets:
        return jsonify({
            'success': True,
            'message': 'all selected devices are already current',
            'targets': [],
        })

    target_ids = [t[0] for t in targets]
    current_versions = {t[0]: t[1] for t in targets}
    device_status = recording_state.get('device_status', {})
    boards = {dev_id: device_status.get(dev_id, {}).get('hardware', firmware_manager.DEFAULT_BOARD)
              for dev_id in target_ids}

    def ip_lookup(device_id):
        return _device_addrs.get(device_id)

    def run():
        firmware_manager.flash_fleet(
            targets=target_ids,
            password=ota_password,
            device_ip_lookup=ip_lookup,
            current_versions=current_versions,
            boards=boards,
        )

    threading.Thread(target=run, daemon=True).start()

    return jsonify({
        'success': True,
        'started': True,
        'targets': target_ids,
        'available_version': firmware_manager.available_version(),
    })


@app.route('/api/firmware/flash_status')
def firmware_flash_status():
    return jsonify(firmware_manager.flash_state)


@app.route('/api/firmware/upload', methods=['POST'])
def firmware_upload():
    """Fallback path for when the Pi can't build (e.g. arduino-cli broken):
    accept a prebuilt .bin from the developer's machine."""
    if 'firmware' not in request.files:
        return jsonify({'error': 'missing firmware file (multipart field "firmware")'}), 400
    firmware_manager.BUILD_DIR.mkdir(exist_ok=True)
    f = request.files['firmware']
    f.save(str(firmware_manager.FIRMWARE_BIN))
    return jsonify({
        'success': True,
        'size_bytes': firmware_manager.FIRMWARE_BIN.stat().st_size,
    })


@app.route('/api/upgrade', methods=['POST'])
def upgrade_software():
    """Pull latest code, install deps, and restart the service."""
    repo_root = str(SCRIPT_DIR.parent.parent)
    venv_pip = str(SCRIPT_DIR / 'venv' / 'bin' / 'pip')
    requirements = str(SCRIPT_DIR / 'requirements.txt')

    steps = []

    # Step 1: git pull
    result = subprocess.run(
        ['git', 'pull'], cwd=repo_root,
        capture_output=True, text=True, timeout=60
    )
    steps.append({
        'step': 'git pull',
        'success': result.returncode == 0,
        'output': result.stdout.strip(),
        'error': result.stderr.strip() if result.returncode != 0 else ''
    })

    if result.returncode != 0:
        return jsonify({'success': False, 'steps': steps}), 500

    # Step 2: pip install
    result = subprocess.run(
        [venv_pip, 'install', '-q', '-r', requirements],
        capture_output=True, text=True, timeout=120
    )
    steps.append({
        'step': 'pip install',
        'success': result.returncode == 0,
        'output': result.stdout.strip(),
        'error': result.stderr.strip() if result.returncode != 0 else ''
    })

    if result.returncode != 0:
        return jsonify({'success': False, 'steps': steps}), 500

    # Step 3: pre-build firmware so the next fleet-flash button click skips
    # the ~30s arduino-cli compile. Best-effort: if the toolchain isn't ready
    # or the compile fails, log it but don't fail the upgrade — the next OTA
    # request will rebuild on demand.
    venv_python = str(SCRIPT_DIR / 'venv' / 'bin' / 'python')
    prebuild = str(SCRIPT_DIR / 'scripts' / 'prebuild_firmware.py')
    result = subprocess.run(
        [venv_python, prebuild],
        capture_output=True, text=True, timeout=300
    )
    steps.append({
        'step': 'prebuild firmware',
        'success': result.returncode == 0,
        'output': result.stdout.strip(),
        # Non-fatal: keep error info but don't bail.
        'error': result.stderr.strip() if result.returncode != 0 else ''
    })

    # Step 4: schedule service restart (delayed so response can be sent)
    def do_restart():
        threading.Event().wait(1.5)
        subprocess.Popen(['sudo', 'systemctl', 'restart', 'horse-recorder'])

    threading.Thread(target=do_restart, daemon=True).start()

    return jsonify({'success': True, 'steps': steps})


@app.route('/api/shutdown', methods=['POST'])
def shutdown_pi():
    """Safely shutdown the Raspberry Pi."""
    data = request.json or {}
    action = data.get('action', 'shutdown')
    if action not in ('shutdown', 'reboot'):
        return jsonify({'error': 'Invalid action'}), 400

    # Stop any active recording first
    if recording_state['is_recording'] and recording_state['recorder']:
        recorder = recording_state['recorder']
        footers = [
            f"# End Time: {datetime.datetime.now().isoformat()}",
            f"# Total Samples: {recording_state['samples_received']}",
            f"# Note: Recording stopped by system {action}"
        ]
        recorder.stop(footers)
        recording_state['is_recording'] = False
        recording_state['recorder'] = None
        recording_state['session_start'] = None
        recording_state['tracker'] = None

    cmd = ['sudo', 'shutdown', '-r', 'now'] if action == 'reboot' else ['sudo', 'shutdown', 'now']

    # Delay so the HTTP response can be sent
    def do_shutdown():
        threading.Event().wait(1.5)
        subprocess.Popen(cmd)

    threading.Thread(target=do_shutdown, daemon=True).start()

    return jsonify({'success': True, 'action': action})


def recover_stale_recordings():
    """Check for session files that were never properly closed (missing End Time).

    This happens when the Pi loses power during a recording. We append a
    recovery note so the data isn't silently incomplete.
    """
    for filename in os.listdir(DATA_DIR):
        if not (filename.startswith('session_') and filename.endswith('.csv')):
            continue

        filepath = os.path.join(DATA_DIR, filename)
        has_end_time = False
        has_data = False

        try:
            with open(filepath, 'r') as f:
                for line in f:
                    if line.startswith('# End Time:'):
                        has_end_time = True
                        break
                    elif not line.startswith('#') and not line.startswith('timestamp,'):
                        has_data = True
        except OSError:
            continue

        if has_data and not has_end_time:
            print(f"Recovering incomplete session: {filename}")
            try:
                with open(filepath, 'a') as f:
                    f.write(f"# End Time: unknown (recovered after unclean shutdown)\n")
                    f.write(f"# Recovery Time: {datetime.datetime.now().isoformat()}\n")
                    f.flush()
                    os.fsync(f.fileno())
            except OSError as e:
                print(f"  Could not recover {filename}: {e}")


def graceful_shutdown(signum, frame):
    """Handle SIGTERM/SIGINT by flushing any active recording before exit."""
    sig_name = signal.Signals(signum).name
    print(f"Received {sig_name}, shutting down gracefully...")

    if recording_state['is_recording'] and recording_state['recorder']:
        recorder = recording_state['recorder']
        footers = [
            f"# End Time: {datetime.datetime.now().isoformat()}",
            f"# Total Samples: {recording_state['samples_received']}",
            f"# Note: Recording stopped by {sig_name}"
        ]
        recorder.stop(footers)
        recording_state['is_recording'] = False
        recording_state['recorder'] = None
        print("Active recording saved.")

    sys.exit(0)


if __name__ == '__main__':
    signal.signal(signal.SIGTERM, graceful_shutdown)
    signal.signal(signal.SIGINT, graceful_shutdown)

    recover_stale_recordings()

    app.run(host='0.0.0.0', port=WEB_PORT, debug=False)