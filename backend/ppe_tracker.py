"""Harley's kitchen hygiene tracker.

Watches the kitchen camera, runs YOLO11-pose for person detection and face
visibility estimation + retrained best.pt PPE detection (mask, surgical_cap, gloves, surgical_gown).
Prevents false-positive mask violations when a person is facing away (back to camera).
Serves both the REST/MJPEG streaming API and the built React Dashboard UI from dist/.
"""

import collections
import hmac
import json
import os
import pathlib
import re
import sqlite3
import threading
import time
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

os.environ.setdefault('OPENCV_FFMPEG_CAPTURE_OPTIONS', 'rtsp_transport;tcp')
import cv2
import numpy as np
import torch
from ultralytics import YOLO
from webrtc_hub import WebRTCHub

ROOT = pathlib.Path(__file__).resolve().parent
MODELS = ROOT / 'models'
ATTENDANCE_BACKEND = pathlib.Path(os.environ.get(
    'ATTENDANCE_BACKEND',
    str(ROOT.parent.parent / 'medanta-hospital-attendance' / 'backend'),
))
ATTENDANCE_DB = os.environ.get('FACE_TRACKER_DB', str(ATTENDANCE_BACKEND / 'face_tracker.db'))
ATTENDANCE_MODELS = ATTENDANCE_BACKEND / 'models'
DIST_DIR = ROOT / 'dist'
KEY_FILE = ROOT / '.service-key'
KEY = os.environ.get('VISION_SERVICE_KEY', KEY_FILE.read_text().strip() if KEY_FILE.exists() else '')
LIVE_DB_PATH = os.environ.get('PPE_TRACKER_DB', str(ROOT / 'ppe_tracker.db'))
DEMO_DB_PATH = str(ROOT / 'ppe_tracker_demo.db')
RECORDINGS_DIR = ROOT / "recordings"
if not RECORDINGS_DIR.exists():
    RECORDINGS_DIR = pathlib.Path(r"d:\Python Projects\recordings")

def get_playlist(path_or_dir):
    if not path_or_dir:
        return []
    p = str(path_or_dir)
    if os.path.isdir(p):
        files = sorted([
            os.path.join(p, f) for f in os.listdir(p)
            if f.lower().endswith(('.mp4', '.avi', '.mkv', '.mov', '.ts'))
        ])
        if files:
            return files
    if not os.path.exists(p) and os.path.isdir(os.path.dirname(p)):
        parent = os.path.dirname(p)
        prefix = os.path.basename(p)
        matched = sorted([
            os.path.join(parent, f) for f in os.listdir(parent)
            if f.lower().startswith(prefix.lower()) and f.lower().endswith(('.mp4', '.avi', '.mkv', '.mov', '.ts'))
        ])
        if matched:
            return matched
    if os.path.isfile(p):
        return [p]
    return [p]

DEMO_PPE_RECORDINGS = {
    'icu_8_backside': str(RECORDINGS_DIR / "icu_8_backside"),
    'ICU8Backside': str(RECORDINGS_DIR / "icu_8_backside"),
    'icu_8_in': str(RECORDINGS_DIR / "icu_8_in"),
    'ICU8Inside': str(RECORDINGS_DIR / "icu_8_in"),
    'icu_cori': str(RECORDINGS_DIR / "icu_cori"),
    'ICU8Cori': str(RECORDINGS_DIR / "icu_cori"),
    'icu_2': str(RECORDINGS_DIR / "icu_2"),
    'icu2': str(RECORDINGS_DIR / "icu_2"),
}
MODE_STATE_FILE = ROOT / "feed_mode.json"
CURRENT_FEED_MODE = 'live'
if os.path.exists(MODE_STATE_FILE):
    try:
        with open(MODE_STATE_FILE, 'r') as fp:
            CURRENT_FEED_MODE = json.load(fp).get('mode', 'live')
    except Exception:
        pass

DB_PATH = DEMO_DB_PATH if CURRENT_FEED_MODE == 'demo' else LIVE_DB_PATH
RTSP_BASE = os.environ.get('RTSP_BASE', 'rtsp://124.123.89.162:31554/live')
DEVICE = os.environ.get('DEVICE', 'cuda:0' if torch.cuda.is_available() else 'cpu')

MIME_TYPES = {
    '.html': 'text/html; charset=utf-8',
    '.js': 'application/javascript; charset=utf-8',
    '.css': 'text/css; charset=utf-8',
    '.json': 'application/json',
    '.png': 'image/png',
    '.jpg': 'image/jpeg',
    '.jpeg': 'image/jpeg',
    '.svg': 'image/svg+xml',
    '.ico': 'image/x-icon',
    '.woff': 'font/woff',
    '.woff2': 'font/woff2',
}

# Colors (BGR)
COLOR_COMPLIANT = (60, 200, 60)      # Green
COLOR_VIOLATION = (50, 50, 220)       # Red
COLOR_ITEM_MASK = (255, 200, 0)       # Cyan/Blue
COLOR_ITEM_CAP = (0, 220, 255)        # Yellow
COLOR_ITEM_GLOVE = (0, 140, 255)      # Orange
COLOR_ITEM_GOWN = (220, 100, 200)     # Magenta

ITEM_COLORS = {
    'mask': COLOR_ITEM_MASK,
    'surgical_cap': COLOR_ITEM_CAP,
    'gloves': COLOR_ITEM_GLOVE,
    'surgical_gown': COLOR_ITEM_GOWN,
}

WEAR_LABELS = {
    'mask': 'face mask',
    'surgical_cap': 'hair cover',
    'gloves': 'gloves',
    'surgical_gown': 'apron',
}

def wear_label(name):
    return WEAR_LABELS.get(name, str(name or '').replace('_', ' '))


def canonical_ppe(name):
    """Map the current best.pt labels onto the names the kitchen screen uses."""
    key = str(name or '').strip().lower().replace(' ', '_').replace('-', '_')
    return {
        'cap': 'surgical_cap',
        'hair_cap': 'surgical_cap',
        'surgical_cap': 'surgical_cap',
        'with_cap': 'surgical_cap',
        'glove': 'gloves',
        'gloves': 'gloves',
        'with_glove': 'gloves',
        'mask': 'mask',
        'face_mask': 'mask',
        'surgical_gown': 'surgical_gown',
    }.get(key, key)


def item_on_person(item, person_box, wrists=None):
    """True when this wear item belongs to the person.

    A hair cover sits on the crown, so its center is often just above the body box.
    """
    px1, py1, px2, py2 = person_box
    pw = max(1, px2 - px1)
    ph = max(1, py2 - py1)
    ix1, iy1, ix2, iy2 = item['bbox']
    cx = (ix1 + ix2) // 2
    cy = (iy1 + iy2) // 2
    pad_x = int(pw * 0.18)
    pad_y = int(ph * 0.15)
    inside = (px1 - pad_x <= cx <= px2 + pad_x) and (py1 - pad_y <= cy <= py2 + pad_y)
    if inside:
        return True
    if item.get('name') == 'surgical_cap':
        head_top = py1 - int(ph * 0.45)
        head_bottom = py1 + int(ph * 0.40)
        return (px1 - pad_x <= cx <= px2 + pad_x) and (head_top <= cy <= head_bottom)
    if item.get('name') != 'gloves':
        return False
    # A gloved hand is held out past the body, or hangs just below it.
    side = int(pw * 0.55)
    below = int(ph * 0.35)
    if (px1 - side <= cx <= px2 + side) and (py1 - int(ph * 0.05) <= cy <= py2 + below):
        return True
    reach = max(40, int(pw * 0.30))
    for wrist in wrists or []:
        wx, wy = wrist
        if abs(cx - wx) <= reach and abs(cy - wy) <= reach:
            return True
    return False


def point_in_box(point, box, pad=6):
    if point is None:
        return False
    x, y = point
    x1, y1, x2, y2 = box
    return (x1 - pad) <= x <= (x2 + pad) and (y1 - pad) <= y <= (y2 + pad)

DEFAULT_CAMERAS = [
    {'stream': 'kitchen_view_1', 'name': 'Kitchen View 1', 'role': 'inside', 'url': f'{RTSP_BASE}/kitchen_view_1'},
]


def format_ist_time(epoch_ms, fmt='%I:%M:%S %p'):
    dt = time.gmtime(epoch_ms / 1000.0 + 5.5 * 3600)
    return time.strftime(fmt, dt)


def format_ist_short(epoch_ms):
    dt = time.gmtime(epoch_ms / 1000.0 + 5.5 * 3600)
    h12 = dt.tm_hour % 12 or 12
    ampm = "AM" if dt.tm_hour < 12 else "PM"
    return f"{h12:02d}:{dt.tm_min:02d} {ampm}"


def _get_time_window(time_range):
    now = time.time()
    now_sec = int(now)
    ist_offset_sec = int(5.5 * 3600)
    seconds_today_in_ist = (now_sec + ist_offset_sec) % 86400
    start_today = (now_sec - seconds_today_in_ist) * 1000
    end_today = int(now * 1000)

    if time_range == 'today':
        return start_today, end_today
    elif time_range == 'yesterday':
        start_yesterday = start_today - (86400 * 1000)
        end_yesterday = start_today - 1
        return start_yesterday, end_yesterday
    elif time_range == '3days':
        return start_today - (3 * 86400 * 1000), end_today
    elif time_range == '7days':
        return start_today - (7 * 86400 * 1000), end_today
    elif time_range == 'all':
        return 0, end_today
    else:
        return start_today, end_today


class Store:
    def __init__(self, path):
        pathlib.Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.execute('PRAGMA journal_mode=WAL')
        self.lock = threading.RLock()
        with self.lock:
            self.db.executescript('''
                CREATE TABLE IF NOT EXISTS devices(stream TEXT PRIMARY KEY, name TEXT NOT NULL, role TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1, created_at INTEGER NOT NULL, url TEXT);
                CREATE TABLE IF NOT EXISTS events(id TEXT PRIMARY KEY, stream TEXT NOT NULL, camera_name TEXT NOT NULL, status TEXT NOT NULL, missing TEXT, detected TEXT, confidence REAL, ts INTEGER NOT NULL, photo BLOB, person_photo BLOB);
                CREATE INDEX IF NOT EXISTS ev_ts ON events(ts);
                CREATE INDEX IF NOT EXISTS ev_status ON events(status, ts);
                CREATE INDEX IF NOT EXISTS ev_stream ON events(stream, ts);
                CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
            ''')
            cols = [c[1] for c in self.db.execute("PRAGMA table_info(devices)").fetchall()]
            if 'url' not in cols:
                self.db.execute("ALTER TABLE devices ADD COLUMN url TEXT")
            event_cols = [c[1] for c in self.db.execute("PRAGMA table_info(events)").fetchall()]
            if 'employee_id' not in event_cols:
                self.db.execute("ALTER TABLE events ADD COLUMN employee_id TEXT")
            if 'employee_name' not in event_cols:
                self.db.execute("ALTER TABLE events ADD COLUMN employee_name TEXT")
            self.db.commit()

            now = int(time.time() * 1000)
            self.db.execute("UPDATE devices SET active=0 WHERE stream != 'kitchen_view_1'")
            kitchen = DEFAULT_CAMERAS[0]
            self.db.execute('''
                INSERT INTO devices (stream, name, role, active, created_at, url)
                VALUES (?, ?, ?, 1, ?, ?)
                ON CONFLICT(stream) DO UPDATE SET
                    name = excluded.name,
                    role = excluded.role,
                    active = 1,
                    url = excluded.url
            ''', (kitchen['stream'], kitchen['name'], kitchen['role'], now, kitchen.get('url', '')))
            self.db.commit()

        def _daily_cleanup_worker():
            time.sleep(120)
            while True:
                self.cleanup_old_events(14)
                time.sleep(3600 * 24)
        threading.Thread(target=_daily_cleanup_worker, daemon=True, name="DailyCleanup").start()

    def setting(self, key, fallback=None):
        with self.lock:
            row = self.db.execute('SELECT value FROM settings WHERE key=?', (key,)).fetchone()
        return row[0] if row else fallback

    def set_setting(self, key, value):
        with self.lock:
            self.db.execute('INSERT INTO settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                            (key, str(value)))
            self.db.commit()

    def rules(self):
        try:
            rules = json.loads(self.setting('rules', '{}'))
        except Exception:
            rules = {}
        saved = [item for item in rules.get('required_ppe', ['mask', 'surgical_cap']) if item != 'surgical_gown']
        return {
            'required_ppe': saved or ['mask', 'surgical_cap'],
            'person_conf': float(rules.get('person_conf', 0.35)),
            'ppe_conf': float(rules.get('ppe_conf', 0.20)),
            'cooldown_s': int(rules.get('cooldown_s', 6)),
        }

    def save_rules(self, body):
        rules = self.rules()
        if 'required_ppe' in body and isinstance(body['required_ppe'], list):
            valid = {'mask', 'surgical_cap', 'gloves'}
            rules['required_ppe'] = [x.strip().lower() for x in body['required_ppe'] if x.strip().lower() in valid]
        if 'person_conf' in body:
            rules['person_conf'] = max(0.1, min(0.9, float(body['person_conf'])))
        if 'ppe_conf' in body:
            rules['ppe_conf'] = max(0.1, min(0.9, float(body['ppe_conf'])))
        if 'cooldown_s' in body:
            rules['cooldown_s'] = max(1, min(60, int(body['cooldown_s'])))
        self.set_setting('rules', json.dumps(rules))
        return self.rules()

    def devices(self):
        with self.lock:
            rows = self.db.execute('SELECT stream, name, role, active, created_at, url FROM devices WHERE active=1 ORDER BY created_at').fetchall()
        return [{
            'id': r[0],
            'stream': r[0],
            'name': r[1],
            'role': r[2],
            'active': bool(r[3]),
            'created_at': r[4],
            'url': r[5] or (r[0] if (r[0].startswith('rtsp://') or r[0].startswith('http://')) else f'{RTSP_BASE}/{r[0]}')
        } for r in rows]

    def save_device(self, stream, name, url=None, role='inside'):
        name = (name or '').strip()
        url = (url or '').strip()
        stream = (stream or '').strip()

        # If url was pasted into stream field
        if (stream.startswith('rtsp://') or stream.startswith('http://')) and not url:
            url = stream
            clean_id = url.rstrip('/').split('/')[-1]
            clean_id = re.sub(r'[^a-zA-Z0-9_]', '_', clean_id.lower())
            if not clean_id or len(clean_id) < 2:
                clean_id = re.sub(r'[^a-zA-Z0-9_]', '_', name.lower())
            stream = clean_id

        # If stream is empty, generate clean ID from name
        if not stream:
            clean_id = re.sub(r'[^a-zA-Z0-9_]', '_', name.lower())
            stream = clean_id if clean_id else f"cam_{int(time.time())}"

        # If url is still empty, fallback to stream or RTSP_BASE
        if not url:
            url = stream if (stream.startswith('rtsp://') or stream.startswith('http://')) else f'{RTSP_BASE}/{stream}'

        with self.lock:
            self.db.execute('''
                INSERT INTO devices (stream, name, role, active, created_at, url)
                VALUES (?, ?, ?, 1, ?, ?)
                ON CONFLICT(stream) DO UPDATE SET
                    name = excluded.name,
                    url = excluded.url,
                    role = excluded.role,
                    active = 1
            ''', (stream, name, role, int(time.time() * 1000), url))
            self.db.commit()
        return stream

    def add_device(self, stream, name, role='inside', url=None):
        return self.save_device(stream, name, url=url, role=role)

    def remove_device(self, stream):
        with self.lock:
            self.db.execute('UPDATE devices SET active=0 WHERE stream=?', (stream,))
            self.db.commit()

    def cleanup_old_events(self, days=14):
        cutoff = int(time.time() * 1000) - (days * 86400 * 1000)
        try:
            with self.lock:
                cur = self.db.execute('DELETE FROM events WHERE ts < ?', (cutoff,))
                self.db.commit()
                if cur.rowcount > 0:
                    print(f"[Store] Background retention check: pruned {cur.rowcount} events older than {days} days.")
        except Exception as e:
            print(f"[Store] Retention cleanup error: {e}")

    def save_event(self, stream, camera_name, status, missing, detected, confidence, ts, photo=None, person_photo=None, employee_id=None, employee_name=None):
        eid = uuid.uuid4().hex
        with self.lock:
            self.db.execute(
                '''INSERT INTO events
                   (id, stream, camera_name, status, missing, detected, confidence, ts, photo, person_photo, employee_id, employee_name)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?)''',
                (eid, stream, camera_name, status, json.dumps(missing), json.dumps(detected),
                 float(confidence), ts, photo, person_photo, employee_id, employee_name))
            self.db.commit()
        return eid

    def _event_from_row(self, r):
        return {
            'id': r[0],
            'stream': r[1],
            'camera_name': r[2],
            'status': r[3],
            'missing': json.loads(r[4] or '[]'),
            'detected': json.loads(r[5] or '[]'),
            'confidence': round(r[6], 2),
            'ts': r[7],
            'time': format_ist_time(r[7]),
            'date': format_ist_time(r[7], '%d %b %Y'),
            'photo_url': f'/events/{r[0]}/photo' if r[8] else None,
            'person_url': f'/events/{r[0]}/person' if r[9] else None,
            'employee_id': r[10] if len(r) > 10 else None,
            'employee_name': r[11] if len(r) > 11 else None,
        }

    def events(self, since=0, until=None, status=None, stream=None, limit=200):
        query = 'SELECT id, stream, camera_name, status, missing, detected, confidence, ts, (photo IS NOT NULL), (person_photo IS NOT NULL), employee_id, employee_name FROM events WHERE ts>=?'
        params = [since]
        if until is not None:
            query += ' AND ts<=?'
            params.append(until)
        if status:
            query += ' AND status=?'
            params.append(status.lower())
        if stream:
            query += ' AND stream=?'
            params.append(stream)
        query += ' ORDER BY ts DESC LIMIT ?'
        params.append(limit)
        with self.lock:
            rows = self.db.execute(query, params).fetchall()
        return [self._event_from_row(r) for r in rows]

    def events_paginated(self, since=0, until=None, status=None, stream=None, page=1, page_size=10):
        base_where = ' WHERE ts>=?'
        params = [since]
        if until is not None:
            base_where += ' AND ts<=?'
            params.append(until)
        if status:
            base_where += ' AND status=?'
            params.append(status.lower())
        if stream:
            base_where += ' AND stream=?'
            params.append(stream)

        with self.lock:
            count_query = 'SELECT count(*) FROM events' + base_where
            total_count = self.db.execute(count_query, params).fetchone()[0]

            page = max(1, int(page))
            page_size = max(5, min(100, int(page_size)))
            offset = (page - 1) * page_size
            total_pages = max(1, (total_count + page_size - 1) // page_size)

            data_query = 'SELECT id, stream, camera_name, status, missing, detected, confidence, ts, (photo IS NOT NULL), (person_photo IS NOT NULL), employee_id, employee_name FROM events' + base_where + ' ORDER BY ts DESC LIMIT ? OFFSET ?'
            data_params = list(params) + [page_size, offset]
            rows = self.db.execute(data_query, data_params).fetchall()

        evs = [self._event_from_row(r) for r in rows]

        return {
            'events': evs,
            'total_count': total_count,
            'total_pages': total_pages,
            'page': page,
            'page_size': page_size
        }

    def event_photo(self, eid, kind='photo'):
        col = 'person_photo' if kind == 'person' else 'photo'
        with self.lock:
            row = self.db.execute(f'SELECT {col} FROM events WHERE id=?', (eid,)).fetchone()
        return row[0] if row and row[0] else None


class Engine:
    """Multi-stream continuous PPE inference & MJPEG live stream generator."""

    def __init__(self, store):
        self.store = store
        self.lock = threading.Condition()
        self.workers = {}
        self.stats = {'checks': 0, 'compliant': 0, 'violations': 0, 'device': DEVICE}

        pose_path = MODELS / 'yolo11n-pose.pt'
        if pose_path.exists():
            print(f'Loading YOLO11-pose model from {pose_path} on {DEVICE} ...', flush=True)
            self.person_model = YOLO(str(pose_path))
            self.has_pose = True
        else:
            print(f'Loading standard person model on {DEVICE} ...', flush=True)
            self.person_model = YOLO(str(MODELS / 'yolo11n.pt'))
            self.has_pose = False

        print(f'Loading retrained PPE model from {MODELS / "best.pt"} on {DEVICE} ...', flush=True)
        self.ppe_model = YOLO(str(MODELS / 'best.pt'))
        print(f'PPE models ready! Names: {self.ppe_model.names}', flush=True)
        mask_path = MODELS / 'best_v1.pt'
        self.mask_model = None
        if mask_path.exists():
            print(f'Loading mask model from {mask_path.name} on {DEVICE} ...', flush=True)
            self.mask_model = YOLO(str(mask_path))
            print(f'Mask model ready! Names: {self.mask_model.names}', flush=True)

        self.face_detector = None
        self.arcface_sess = None
        self.arcface_input = None
        self.gallery_matrix = None
        self.gallery_people = []
        self.gallery_loaded_at = 0.0
        self.person_tracks = {}
        self._next_track = 1
        det_path = ATTENDANCE_MODELS / 'face_detection_yunet_2023mar.onnx'
        rec_path = ATTENDANCE_MODELS / 'w600k_mbf.onnx'
        if det_path.exists():
            self.face_detector = cv2.FaceDetectorYN_create(str(det_path), '', (320, 240), 0.6, 0.3, 5000)
        if rec_path.exists():
            try:
                import onnxruntime as ort
                self.arcface_sess = ort.InferenceSession(str(rec_path), providers=['CPUExecutionProvider'])
                self.arcface_input = self.arcface_sess.get_inputs()[0].name
                print('Kitchen face match ready (attendance gallery).', flush=True)
            except Exception as exc:
                print(f'Attendance face model unavailable: {exc}', flush=True)
        self._load_staff_gallery(force=True)

        self.last_event_time = {}
        threading.Thread(target=self.infer_loop, daemon=True).start()

    def _load_staff_gallery(self, force=False):
        now = time.time()
        if not force and (now - self.gallery_loaded_at) < 45:
            return
        self.gallery_loaded_at = now
        if not os.path.exists(ATTENDANCE_DB) or self.arcface_sess is None:
            self.gallery_matrix = None
            self.gallery_people = []
            return
        try:
            conn = sqlite3.connect(ATTENDANCE_DB, timeout=5.0)
            rows = conn.execute(
                'SELECT id, name, embedding_json FROM unique_visitors WHERE embedding_json IS NOT NULL AND embedding_json != ""'
            ).fetchall()
            conn.close()
        except Exception as exc:
            print(f'Staff gallery read failed: {exc}', flush=True)
            return
        vecs = []
        people = []
        for emp_id, name, raw in rows:
            try:
                arr = np.asarray(json.loads(raw), dtype=np.float32).flatten()
            except Exception:
                continue
            if arr.size != 512:
                continue
            norm = float(np.linalg.norm(arr))
            if norm < 1e-6:
                continue
            label = (name or '').strip() or emp_id
            vecs.append(arr / norm)
            people.append({'id': emp_id, 'name': label})
        if vecs:
            self.gallery_matrix = np.vstack(vecs).astype(np.float32)
            self.gallery_people = people
            print(f'Staff gallery loaded: {len(people)} employees.', flush=True)
        else:
            self.gallery_matrix = None
            self.gallery_people = []

    def _nose_and_mouth(self, frame, bbox):
        """Nose and mouth points when a real face is looking at the camera."""
        if self.face_detector is None:
            return None, None
        x1, y1, x2, y2 = [int(v) for v in bbox]
        height = max(1, y2 - y1)
        ox, oy = max(0, x1), max(0, y1)
        crop = frame[oy:min(frame.shape[0], y1 + int(height * 0.55)), ox:min(frame.shape[1], x2)]
        if crop.size == 0 or crop.shape[0] < 36 or crop.shape[1] < 36:
            return None, None
        try:
            self.face_detector.setInputSize((crop.shape[1], crop.shape[0]))
            _, faces = self.face_detector.detect(crop)
            if faces is None or len(faces) == 0:
                return None, None
            face = max(faces, key=lambda item: float(item[-1]))
            if float(face[-1]) < 0.5 or len(face) < 14:
                return None, None
            eye = ((float(face[4]) - float(face[6])) ** 2 + (float(face[5]) - float(face[7])) ** 2) ** 0.5
            if eye < max(8.0, float(face[2]) * 0.18):
                return None, None
            nose = (float(face[8]) + ox, float(face[9]) + oy)
            mouth = (
                (float(face[10]) + float(face[12])) * 0.5 + ox,
                (float(face[11]) + float(face[13])) * 0.5 + oy,
            )
            if mouth[1] <= nose[1]:
                return None, None
            return nose, mouth
        except Exception:
            return None, None

    def _match_employee(self, frame, bbox):
        if self.face_detector is None or self.arcface_sess is None or self.gallery_matrix is None:
            return None, None, 0.0
        x1, y1, x2, y2 = [int(v) for v in bbox]
        ox, oy = max(0, x1), max(0, y1)
        h = max(1, y2 - y1)
        crop = frame[oy:min(frame.shape[0], y1 + int(h * 0.62)), ox:min(frame.shape[1], x2)]
        if crop.size == 0 or crop.shape[0] < 40 or crop.shape[1] < 40:
            return None, None, 0.0
        self.face_detector.setInputSize((crop.shape[1], crop.shape[0]))
        _, faces = self.face_detector.detect(crop)
        if faces is None or len(faces) == 0:
            return None, None, 0.0
        face = max(faces, key=lambda f: float(f[-1]))
        if float(face[-1]) < 0.6 or len(face) < 14:
            return None, None, 0.0
        pts = np.array([
            [face[4] + ox, face[5] + oy],
            [face[6] + ox, face[7] + oy],
            [face[8] + ox, face[9] + oy],
            [face[10] + ox, face[11] + oy],
            [face[12] + ox, face[13] + oy],
        ], dtype=np.float32)
        dst = np.array([
            [38.2946, 51.6963],
            [73.5318, 51.5014],
            [56.0252, 71.7366],
            [41.5493, 92.3655],
            [70.7299, 92.2041],
        ], dtype=np.float32)
        tform, _ = cv2.estimateAffinePartial2D(pts, dst)
        if tform is None:
            return None, None, 0.0
        warped = cv2.warpAffine(frame, tform, (112, 112), borderValue=0.0)
        blob = np.transpose((warped.astype(np.float32) - 127.5) / 127.5, (2, 0, 1))[np.newaxis, ...]
        emb = self.arcface_sess.run(None, {self.arcface_input: blob})[0][0]
        norm = float(np.linalg.norm(emb))
        if norm < 1e-6:
            return None, None, 0.0
        sims = self.gallery_matrix @ (emb / norm)
        idx = int(np.argmax(sims))
        score = float(sims[idx])
        if score < 0.45:
            return None, None, score
        person = self.gallery_people[idx]
        return person['id'], person['name'], score

    def _assign_track(self, stream, bbox, now, used):
        tracks = self.person_tracks.setdefault(stream, [])
        x1, y1, x2, y2 = [float(v) for v in bbox]
        best, best_iou = None, 0.25
        for tr in tracks:
            if id(tr) in used:
                continue
            bx1, by1, bx2, by2 = tr['bbox']
            ix1, iy1 = max(x1, bx1), max(y1, by1)
            ix2, iy2 = min(x2, bx2), min(y2, by2)
            inter = max(0.0, ix2 - ix1) * max(0.0, iy2 - iy1)
            union = max(1.0, (x2 - x1) * (y2 - y1) + (bx2 - bx1) * (by2 - by1) - inter)
            iou = inter / union
            if iou > best_iou:
                best, best_iou = tr, iou
        if best is None:
            best = {
                'id': self._next_track,
                'bbox': (x1, y1, x2, y2),
                'last_seen': now,
                'employee_id': None,
                'employee_name': None,
                'open_missing': set(),
                'absent_hits': {},
                'present_hits': {},
                'last_identify': 0.0,
            }
            self._next_track += 1
            tracks.append(best)
        else:
            best['bbox'] = (x1, y1, x2, y2)
            best['last_seen'] = now
        used.add(id(best))
        self.person_tracks[stream] = [tr for tr in tracks if now - tr['last_seen'] < 3.0 or id(tr) in used]
        return best

    def sync(self):
        wanted = {d['stream']: d for d in self.store.devices() if d['active']}
        for stream, d in wanted.items():
            cam_url = d.get('url') or (stream if (stream.startswith('rtsp://') or stream.startswith('http://')) else f'{RTSP_BASE}/{stream}')
            if stream not in self.workers:
                with self.lock:
                    self.workers[stream] = {
                        'name': d['name'],
                        'role': d['role'],
                        'url': cam_url,
                        'reconnect': False,
                        'latest': None,
                        'jpeg': None,
                        'sequence': 0,
                        'last_out': 0,
                        'meta': {'fps': 0, 'scan_ms': 0, 'persons': 0, 'compliant': 0, 'violations': 0, 'error': None}
                    }
                threading.Thread(target=self.capture, args=(stream,), daemon=True).start()
            else:
                with self.lock:
                    w = self.workers[stream]
                    w['name'] = d['name']
                    w['role'] = d['role']
                    if w.get('url') != cam_url:
                        w['url'] = cam_url
                        w['reconnect'] = True
        with self.lock:
            for s in list(self.workers):
                if s not in wanted:
                    self.workers.pop(s, None)

    def capture(self, stream):
        os.environ['OPENCV_FFMPEG_CAPTURE_OPTIONS'] = 'rtsp_transport;tcp|fflags;nobuffer|flags;low_delay|loglevel;error'
        while True:
            with self.lock:
                if stream not in self.workers:
                    return
                worker = self.workers[stream]
                if CURRENT_FEED_MODE == 'demo':
                    rtsp_url = DEMO_PPE_RECORDINGS.get(stream, str(RECORDINGS_DIR / "icu_8_backside"))
                else:
                    rtsp_url = worker.get('url') or (stream if (stream.startswith('rtsp://') or stream.startswith('http://')) else f'{RTSP_BASE}/{stream}')
                worker['reconnect'] = False

            playlist = get_playlist(rtsp_url)
            playlist_idx = 0
            current_source = playlist[playlist_idx] if playlist else rtsp_url
            is_file = (playlist and len(playlist) > 0 and os.path.isfile(playlist[0])) or os.path.isfile(current_source)

            cap = cv2.VideoCapture(current_source, cv2.CAP_FFMPEG,
                                   [cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, 8000, cv2.CAP_PROP_READ_TIMEOUT_MSEC, 8000])
            if not cap.isOpened():
                with self.lock:
                    if stream in self.workers:
                        self.workers[stream]['meta']['error'] = 'Connecting to camera...'
                cap.release()
                time.sleep(3)
                continue

            with self.lock:
                if stream in self.workers:
                    self.workers[stream]['meta']['error'] = None

            video_fps = cap.get(cv2.CAP_PROP_FPS) or 25.0
            frame_delay = 1.0 / max(10.0, min(30.0, video_fps)) if is_file else 0.0

            if not is_file:
                try:
                    cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
                except Exception:
                    pass

            last_preview = 0.0
            while True:
                with self.lock:
                    if stream not in self.workers:
                        cap.release()
                        return
                    if self.workers[stream].get('reconnect'):
                        break

                if is_file:
                    ok, frame = cap.read()
                else:
                    got = False
                    for _ in range(3):
                        if not cap.grab():
                            got = False
                            break
                        got = True
                    ok, frame = cap.retrieve() if got else (False, None)
                if not ok or frame is None:
                    if is_file and playlist:
                        playlist_idx = (playlist_idx + 1) % len(playlist)
                        current_source = playlist[playlist_idx]
                        cap.release()
                        cap = cv2.VideoCapture(current_source, cv2.CAP_FFMPEG)
                        time.sleep(0.02)
                        continue
                    break

                # Discard corrupted / solid grey concealment frames from bad RTSP decode
                if not is_file and frame.std() < 12.0:
                    continue
                with self.lock:
                    if stream not in self.workers:
                        cap.release()
                        return
                    self.workers[stream]['latest'] = (frame, time.monotonic())
                now_m = time.monotonic()
                if not is_file and now_m - last_preview >= 0.12:
                    last_preview = now_m
                    view_h, view_w = frame.shape[:2]
                    view = frame
                    if view_w > 960:
                        view = cv2.resize(frame, (960, max(1, int(view_h * 960 / view_w))))
                    ok_j, buf = cv2.imencode('.jpg', view, [int(cv2.IMWRITE_JPEG_QUALITY), 60])
                    if ok_j:
                        with self.lock:
                            live = self.workers.get(stream)
                            if live is not None and now_m - live.get('annotated_at', 0) > 0.7:
                                live['jpeg'] = buf.tobytes()
                                live['sequence'] += 1
                if is_file and frame_delay > 0:
                    time.sleep(frame_delay)
            cap.release()
            time.sleep(1)

    def infer_loop(self):
        last_captured = {}
        while True:
            with self.lock:
                items = [(s, w['latest'], w) for s, w in self.workers.items()]
            items = [(s, latest, w) for s, latest, w in items if latest and last_captured.get(s) != latest[1]]
            if not items:
                time.sleep(0.02)
                continue

            rules = self.store.rules()
            required_ppe = rules['required_ppe']
            person_conf = rules['person_conf']
            ppe_conf = rules['ppe_conf']
            self._load_staff_gallery()

            for stream, (original, captured), worker in items:
                last_captured[stream] = captured
                t0 = time.monotonic()
                now_ms = int(time.time() * 1000)

                h, w = original.shape[:2]
                disp_w = 960
                disp_h = int(h * (disp_w / w))
                frame = cv2.resize(original, (disp_w, disp_h))

                try:
                    # Stage 1: Person detection & face orientation estimation
                    p_res = self.person_model(frame, conf=person_conf, imgsz=640, device=DEVICE, verbose=False)[0]
                    persons = []
                    if p_res.boxes is not None and len(p_res.boxes) > 0:
                        for idx, b in enumerate(p_res.boxes):
                            cls_id = int(b.cls[0].cpu().numpy()) if b.cls is not None else 0
                            if cls_id != 0:
                                continue
                            xyxy = b.xyxy[0].cpu().numpy().astype(int)
                            conf = float(b.conf[0].cpu().numpy())

                            face_visible = False
                            face_complete = False
                            hands_visible = False
                            wrists = []
                            if self.has_pose and getattr(p_res, 'keypoints', None) is not None and idx < len(p_res.keypoints) and p_res.keypoints.conf is not None:
                                kp_conf = p_res.keypoints.conf[idx].cpu().numpy()
                                kp_xy = p_res.keypoints.xy[idx].cpu().numpy()
                                if len(kp_conf) < 11:
                                    kp_conf = None
                            else:
                                kp_conf = None
                            if kp_conf is not None:
                                nose_conf = float(kp_conf[0])
                                l_eye_conf = float(kp_conf[1])
                                r_eye_conf = float(kp_conf[2])
                                face_visible = (nose_conf >= 0.28) or (l_eye_conf >= 0.28 or r_eye_conf >= 0.28)
                                looking_down = False
                                both_eyes = l_eye_conf >= 0.40 and r_eye_conf >= 0.40
                                if nose_conf >= 0.28 and both_eyes:
                                    eye_y = (float(kp_xy[1][1]) + float(kp_xy[2][1])) * 0.5
                                    drop = float(kp_xy[0][1]) - eye_y
                                    eye_span = max(8.0, abs(float(kp_xy[1][0]) - float(kp_xy[2][0])))
                                    shoulder_span = abs(float(kp_xy[5][0]) - float(kp_xy[6][0]))
                                    # A turned or bowed face hides the mask. Both eyes must sit
                                    # apart, and the nose must stay just under them.
                                    if eye_span < max(10.0, shoulder_span * 0.12):
                                        looking_down = True
                                    elif drop >= eye_span * 0.95:
                                        looking_down = True
                                    elif float(kp_conf[5]) >= 0.25 and float(kp_conf[6]) >= 0.25:
                                        span = max(12.0, ((float(kp_xy[5][1]) + float(kp_xy[6][1])) * 0.5) - eye_y)
                                        if drop / span >= 0.20:
                                            looking_down = True
                                # The whole face has to be toward the camera before a missing mask counts.
                                face_complete = nose_conf >= 0.45 and both_eyes and not looking_down
                                pose_nose = None
                                pose_mouth = None
                                if face_complete:
                                    pose_nose = (float(kp_xy[0][0]), float(kp_xy[0][1]))
                                    eye_x = (float(kp_xy[1][0]) + float(kp_xy[2][0])) * 0.5
                                    eye_y = (float(kp_xy[1][1]) + float(kp_xy[2][1])) * 0.5
                                    pose_mouth = (
                                        pose_nose[0] + (pose_nose[0] - eye_x) * 0.9,
                                        pose_nose[1] + (pose_nose[1] - eye_y) * 0.9,
                                    )
                                frame_h, frame_w = frame.shape[:2]

                                def hand_presented(wrist_i, elbow_i, shoulder_i):
                                    if float(kp_conf[wrist_i]) < 0.55 or float(kp_conf[elbow_i]) < 0.35:
                                        return False
                                    wx, wy = float(kp_xy[wrist_i][0]), float(kp_xy[wrist_i][1])
                                    ex, ey = float(kp_xy[elbow_i][0]), float(kp_xy[elbow_i][1])
                                    sx, sy = float(kp_xy[shoulder_i][0]), float(kp_xy[shoulder_i][1])
                                    if wx < 16 or wy < 16 or wx > frame_w - 16 or wy > frame_h - 16:
                                        return False
                                    forearm = ((wx - ex) ** 2 + (wy - ey) ** 2) ** 0.5
                                    upper = ((ex - sx) ** 2 + (ey - sy) ** 2) ** 0.5
                                    return forearm >= max(18.0, upper * 0.45)

                                # A glove is judged only when a hand is held out where the camera can see it.
                                hands_visible = hand_presented(9, 7, 5) or hand_presented(10, 8, 6)
                                for wrist_i in (9, 10):
                                    if float(kp_conf[wrist_i]) >= 0.35:
                                        wrists.append((float(kp_xy[wrist_i][0]), float(kp_xy[wrist_i][1])))

                            persons.append({
                                'bbox': xyxy,
                                'conf': conf,
                                'face_visible': face_visible,
                                'face_complete': face_complete,
                                'hands_visible': hands_visible,
                                'wrists': wrists,
                                'pose_nose': pose_nose if kp_conf is not None else None,
                                'pose_mouth': pose_mouth if kp_conf is not None else None,
                            })

                    # Stage 2: Detect PPE items (best.pt)
                    # A worn hair cover often scores just under the general cutoff.
                    cap_conf = min(ppe_conf, 0.12)
                    ppe_res = self.ppe_model(frame, conf=cap_conf, imgsz=640, device=DEVICE, verbose=False)[0]
                    items_found = []
                    if ppe_res.boxes is not None and len(ppe_res.boxes) > 0:
                        for b in ppe_res.boxes:
                            xyxy = b.xyxy[0].cpu().numpy().astype(int)
                            cls_id = int(b.cls[0].cpu().numpy())
                            conf = float(b.conf[0].cpu().numpy())
                            cls_name = canonical_ppe(self.ppe_model.names.get(cls_id, 'item'))
                            if cls_name in ('surgical_cap', 'gloves'):
                                if conf < cap_conf:
                                    continue
                            elif conf < ppe_conf:
                                continue
                            items_found.append({'bbox': xyxy, 'name': cls_name, 'conf': conf})
                    if self.mask_model is not None:
                        mask_res = self.mask_model(frame, conf=ppe_conf, imgsz=640, device=DEVICE, verbose=False)[0]
                        if mask_res.boxes is not None and len(mask_res.boxes) > 0:
                            for b in mask_res.boxes:
                                cls_id = int(b.cls[0].cpu().numpy())
                                cls_name = canonical_ppe(self.mask_model.names.get(cls_id, 'item'))
                                if cls_name != 'mask':
                                    continue
                                xyxy = b.xyxy[0].cpu().numpy().astype(int)
                                conf = float(b.conf[0].cpu().numpy())
                                items_found.append({'bbox': xyxy, 'name': 'mask', 'conf': conf})

                    # Stage 3: Match PPE items to persons & check compliance
                    person_count = len(persons)
                    compliant_count = 0
                    violation_count = 0
                    used_tracks = set()

                    for p in persons:
                        px1, py1, px2, py2 = p['bbox']
                        pw = px2 - px1
                        ph = py2 - py1
                        pad_x = int(pw * 0.15)
                        pad_y = int(ph * 0.15)

                        matched_items = [it for it in items_found if item_on_person(it, (px1, py1, px2, py2), p.get('wrists'))]
                        detected_names = list({it['name'] for it in matched_items})
                        # The full-frame pass can miss a cap on the crown. Look again at the head.
                        if 'surgical_cap' not in detected_names and pw > 36 and ph > 48:
                            frame_h, frame_w = frame.shape[:2]
                            hx1 = max(0, px1 - pad_x)
                            hy1 = max(0, py1 - int(ph * 0.35))
                            hx2 = min(frame_w, px2 + pad_x)
                            hy2 = min(frame_h, py1 + int(ph * 0.42))
                            if hx2 - hx1 > 24 and hy2 - hy1 > 24:
                                head = frame[hy1:hy2, hx1:hx2]
                                head_res = self.ppe_model(head, conf=cap_conf, imgsz=320, device=DEVICE, verbose=False)[0]
                                if head_res.boxes is not None:
                                    for b in head_res.boxes:
                                        cls_id = int(b.cls[0].cpu().numpy())
                                        cls_name = canonical_ppe(self.ppe_model.names.get(cls_id, 'item'))
                                        if cls_name != 'surgical_cap':
                                            continue
                                        conf = float(b.conf[0].cpu().numpy())
                                        box = b.xyxy[0].cpu().numpy().astype(int)
                                        abs_box = [int(box[0] + hx1), int(box[1] + hy1), int(box[2] + hx1), int(box[3] + hy1)]
                                        found = {'bbox': abs_box, 'name': 'surgical_cap', 'conf': conf}
                                        if item_on_person(found, (px1, py1, px2, py2)):
                                            matched_items.append(found)
                                            detected_names.append('surgical_cap')
                                            break
                        if 'gloves' not in detected_names and p.get('wrists'):
                            frame_h, frame_w = frame.shape[:2]
                            xs = [point[0] for point in p['wrists']]
                            ys = [point[1] for point in p['wrists']]
                            reach = max(48, int(pw * 0.28))
                            gx1 = max(0, int(min(xs) - reach))
                            gy1 = max(0, int(min(ys) - reach))
                            gx2 = min(frame_w, int(max(xs) + reach))
                            gy2 = min(frame_h, int(max(ys) + reach))
                            if gx2 - gx1 > 24 and gy2 - gy1 > 24:
                                hand = frame[gy1:gy2, gx1:gx2]
                                hand_res = self.ppe_model(hand, conf=cap_conf, imgsz=320, device=DEVICE, verbose=False)[0]
                                if hand_res.boxes is not None:
                                    for b in hand_res.boxes:
                                        cls_id = int(b.cls[0].cpu().numpy())
                                        cls_name = canonical_ppe(self.ppe_model.names.get(cls_id, 'item'))
                                        if cls_name != 'gloves':
                                            continue
                                        conf = float(b.conf[0].cpu().numpy())
                                        box = b.xyxy[0].cpu().numpy().astype(int)
                                        abs_box = [int(box[0] + gx1), int(box[1] + gy1), int(box[2] + gx1), int(box[3] + gy1)]
                                        found = {'bbox': abs_box, 'name': 'gloves', 'conf': conf}
                                        if item_on_person(found, (px1, py1, px2, py2), p.get('wrists')):
                                            matched_items.append(found)
                                            detected_names.append('gloves')
                                            break
                        track = self._assign_track(stream, (px1, py1, px2, py2), time.time(), used_tracks)
                        if p['face_visible'] and (not track['employee_id'] or time.time() - track['last_identify'] > 8):
                            emp_id, emp_name, emp_score = self._match_employee(frame, (px1, py1, px2, py2))
                            track['last_identify'] = time.time()
                            if emp_id and (not track['employee_id'] or emp_score >= 0.5):
                                track['employee_id'] = emp_id
                                track['employee_name'] = emp_name

                        judged_missing = set()
                        judged_present = set()
                        mask_boxes = [it['bbox'] for it in matched_items if it['name'] == 'mask']
                        nose_xy, mouth_xy = self._nose_and_mouth(frame, p['bbox'])
                        if nose_xy is None:
                            nose_xy, mouth_xy = p.get('pose_nose'), p.get('pose_mouth')
                        mask_wrong = bool(
                            mask_boxes and nose_xy and mouth_xy
                            and not any(point_in_box(nose_xy, box) for box in mask_boxes)
                            and not any(point_in_box(mouth_xy, box) for box in mask_boxes)
                        )
                        if not mask_wrong:
                            track['absent_hits']['mask_wrong'] = 0
                            track['open_missing'].discard('mask_wrong')
                        for req in required_ppe:
                            if req == 'mask' and mask_wrong:
                                judged_missing.add('mask_wrong')
                                continue
                            if req == 'mask' and req in detected_names:
                                track['mask_seen_at'] = time.time()
                            worn_recently = (time.time() - track.get('mask_seen_at', 0)) < 15
                            if req == 'mask' and req not in detected_names and (
                                not p.get('face_complete') or worn_recently
                            ):
                                track['absent_hits']['mask'] = 0
                                track['open_missing'].discard('mask')
                                continue
                            if req == 'surgical_cap' and req in detected_names:
                                track['cap_seen_at'] = time.time()
                            cap_worn_recently = (time.time() - track.get('cap_seen_at', 0)) < 15
                            head_cut_off = py1 <= 16 or px1 <= 8 or px2 >= frame.shape[1] - 8 or pw < 36
                            if req == 'surgical_cap' and req not in detected_names and (cap_worn_recently or head_cut_off):
                                track['absent_hits']['surgical_cap'] = 0
                                track['open_missing'].discard('surgical_cap')
                                continue
                            if req == 'gloves' and req in detected_names:
                                track['glove_seen_at'] = time.time()
                            glove_worn_recently = (time.time() - track.get('glove_seen_at', 0)) < 15
                            if req == 'gloves' and req not in detected_names and (
                                not p.get('hands_visible') or glove_worn_recently
                            ):
                                track['absent_hits']['gloves'] = 0
                                track['open_missing'].discard('gloves')
                                continue
                            if req in detected_names:
                                judged_present.add(req)
                            else:
                                judged_missing.add(req)

                        newly_missing = []
                        for item in judged_missing:
                            track['present_hits'][item] = 0
                            track['absent_hits'][item] = track['absent_hits'].get(item, 0) + 1
                            if item not in track['open_missing'] and track['absent_hits'][item] >= 2:
                                track['open_missing'].add(item)
                                newly_missing.append(item)
                        for item in judged_present:
                            track['absent_hits'][item] = 0
                            track['present_hits'][item] = track['present_hits'].get(item, 0) + 1
                            if item in track['open_missing'] and track['present_hits'][item] >= 2:
                                track['open_missing'].discard(item)

                        missing = sorted(judged_missing)
                        is_compliant = len(missing) == 0
                        who = track['employee_name'] or track['employee_id'] or 'Unnamed staff'

                        if is_compliant:
                            compliant_count += 1
                            box_color = COLOR_COMPLIANT
                            badge = f'{who} · COMPLIANT' if p['face_visible'] else f'{who} · FACE TURNED'
                        else:
                            violation_count += 1
                            box_color = COLOR_VIOLATION
                            phrases = []
                            for item in missing:
                                if item == 'mask_wrong':
                                    phrases.append('FACE MASK IN THE WRONG PLACE')
                                else:
                                    phrases.append('MISSING ' + wear_label(item).upper())
                            badge = who + ' · ' + ', '.join(phrases)

                        cv2.rectangle(frame, (px1, py1), (px2, py2), box_color, 2)
                        label = badge[:64]
                        t_size = cv2.getTextSize(label, cv2.FONT_HERSHEY_SIMPLEX, 0.48, 2)[0]
                        cv2.rectangle(frame, (px1, max(0, py1 - 24)), (px1 + t_size[0] + 8, py1), box_color, -1)
                        cv2.putText(frame, label, (px1 + 4, max(16, py1 - 6)),
                                    cv2.FONT_HERSHEY_SIMPLEX, 0.48, (255, 255, 255), 2, cv2.LINE_AA)

                        for it in matched_items:
                            ix1, iy1, ix2, iy2 = it['bbox']
                            it_color = ITEM_COLORS.get(it['name'], (255, 255, 255))
                            cv2.rectangle(frame, (ix1, iy1), (ix2, iy2), it_color, 2)
                            cv2.putText(frame, wear_label(it['name']), (ix1, max(14, iy1 - 4)),
                                        cv2.FONT_HERSHEY_SIMPLEX, 0.45, it_color, 1, cv2.LINE_AA)

                        if newly_missing:
                            crop_margin = 15
                            cy1 = max(0, py1 - crop_margin)
                            cy2 = min(frame.shape[0], py2 + crop_margin)
                            cx1 = max(0, px1 - crop_margin)
                            cx2 = min(frame.shape[1], px2 + crop_margin)
                            p_crop = frame[cy1:cy2, cx1:cx2]
                            ok1, p_jpg = cv2.imencode('.jpg', p_crop, [cv2.IMWRITE_JPEG_QUALITY, 80])
                            ok2, f_jpg = cv2.imencode('.jpg', frame, [cv2.IMWRITE_JPEG_QUALITY, 65])
                            self.store.save_event(
                                stream=stream,
                                camera_name=worker['name'],
                                status='violation',
                                missing=newly_missing,
                                detected=detected_names,
                                confidence=p['conf'],
                                ts=now_ms,
                                photo=f_jpg.tobytes() if ok2 else None,
                                person_photo=p_jpg.tobytes() if ok1 else None,
                                employee_id=track['employee_id'],
                                employee_name=track['employee_name'],
                            )
                            self.stats['checks'] += 1
                            self.stats['violations'] += 1

                    scan_ms = (time.monotonic() - t0) * 1000
                    # Bandwidth optimization: resize stream output to 720p and quality 65
                    disp_w = frame.shape[1]
                    disp_h = frame.shape[0]
                    stream_frame = cv2.resize(frame, (720, int(disp_h * (720 / disp_w)))) if disp_w > 720 else frame
                    ok, jpeg = cv2.imencode('.jpg', stream_frame, [cv2.IMWRITE_JPEG_QUALITY, 65])
                    if ok:
                        with self.lock:
                            if stream in self.workers:
                                worker['jpeg'] = jpeg.tobytes()
                                worker['annotated_at'] = time.monotonic()
                                worker['sequence'] += 1
                                now_mon = time.monotonic()
                                fps = 1 / max(now_mon - worker['last_out'], 0.001) if worker['last_out'] else 0
                                worker['last_out'] = now_mon
                                worker['meta']['fps'] = round(worker['meta']['fps'] * 0.7 + fps * 0.3, 1)
                                worker['meta']['scan_ms'] = round(scan_ms, 1)
                                worker['meta']['persons'] = person_count
                                worker['meta']['compliant'] = compliant_count
                                worker['meta']['violations'] = violation_count
                                self.lock.notify_all()
                except Exception as err:
                    with self.lock:
                        if stream in self.workers:
                            worker['meta']['error'] = f'Inference error: {str(err)[:100]}'
                    time.sleep(0.1)

    def state(self):
        with self.lock:
            workers = {s: {'jpeg': w['jpeg'] is not None, **w['meta']} for s, w in self.workers.items()}
        return {
            'running': True,
            'device': DEVICE,
            'workers': workers,
            'devices': self.store.devices(),
            'rules': self.store.rules(),
            **self.stats
        }

    def get_feed_mode(self):
        global CURRENT_FEED_MODE
        return CURRENT_FEED_MODE

    def set_feed_mode(self, mode=None):
        global CURRENT_FEED_MODE, DB_PATH
        if not mode:
            mode = 'demo' if CURRENT_FEED_MODE == 'live' else 'live'
        mode = 'demo' if str(mode).lower() == 'demo' else 'live'
        
        if mode == CURRENT_FEED_MODE:
            return {'ok': True, 'mode': mode, 'active_db': os.path.basename(DB_PATH)}
            
        print(f"[PPE TRACKER] Switching feed mode: {CURRENT_FEED_MODE} -> {mode}")
        CURRENT_FEED_MODE = mode
        
        try:
            with open(MODE_STATE_FILE, 'w') as f:
                json.dump({'mode': mode}, f)
        except Exception:
            pass
            
        if mode == 'demo':
            DB_PATH = DEMO_DB_PATH
            new_store = Store(DEMO_DB_PATH)
            if len(new_store.devices()) == 0:
                for d in self.store.devices():
                    new_store.save_device(d['stream'], d['name'], d.get('url', ''), d.get('role', 'inside'))
            self.store = new_store
            Handler.store = new_store
        else:
            DB_PATH = LIVE_DB_PATH
            new_store = Store(LIVE_DB_PATH)
            self.store = new_store
            Handler.store = new_store

        with self.lock:
            for s in list(self.workers):
                self.workers.pop(s, None)
        self.sync()
        return {'ok': True, 'mode': mode, 'active_db': os.path.basename(DB_PATH)}


class Handler(BaseHTTPRequestHandler):
    store = None
    engine = None

    def log_message(self, *args):
        pass

    def send_json(self, status, data):
        raw = json.dumps(data).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(raw)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(raw)

    def authorized(self):
        return not KEY or hmac.compare_digest(self.headers.get('X-Local-Vision-Key', ''), KEY)

    def body(self):
        size = int(self.headers.get('Content-Length', '0'))
        if size > 1024 * 1024:
            raise ValueError('Request too large')
        return json.loads(self.rfile.read(size) or b'{}')

    def do_GET(self):
        p = urlparse(self.path)
        path_str = p.path
        if path_str.startswith('/api'):
            path_str = path_str[4:] or '/'
        q = parse_qs(p.query)

        try:
            # 1. API Endpoints
            if path_str == '/health':
                return self.send_json(200, {'ok': True})
            if path_str in ('/feed-source', '/api/feed-source'):
                return self.send_json(200, {
                    'mode': self.engine.get_feed_mode(),
                    'active_db': os.path.basename(DB_PATH)
                })
            if path_str == '/state':
                return self.send_json(200, self.engine.state())
            if path_str == '/devices':
                return self.send_json(200, {'devices': self.store.devices()})
            if path_str == '/rules':
                return self.send_json(200, self.store.rules())
            if path_str == '/events':
                tr = q.get('time_range', [None])[0]
                status = q.get('status', [None])[0]
                stream = q.get('stream', [None])[0]
                page = q.get('page', [None])[0]
                page_size = q.get('page_size', [None])[0]
                if tr:
                    since, until = _get_time_window(tr)
                else:
                    hours = min(720, max(1, float(q.get('hours', ['24'])[0])))
                    since = int(time.time() * 1000 - hours * 3600000)
                    until = None

                if page is not None or page_size is not None:
                    p = int(page or 1)
                    ps = int(page_size or 10)
                    res = self.store.events_paginated(since=since, until=until, status=status, stream=stream, page=p, page_size=ps)
                    res['time_range'] = tr or '24h'
                    return self.send_json(200, res)

                limit = min(1000, max(1, int(q.get('limit', ['100'])[0])))
                events = self.store.events(since=since, until=until, status=status, stream=stream, limit=limit)
                return self.send_json(200, {'events': events, 'count': len(events), 'time_range': tr or '24h'})
            if path_str == '/analytics':
                tr = q.get('time_range', [None])[0]
                stream = q.get('stream', [None])[0]
                if tr:
                    since, until = _get_time_window(tr)
                else:
                    hours = min(720, max(1, float(q.get('hours', ['24'])[0])))
                    since = int(time.time() * 1000 - hours * 3600000)
                    until = None
                events = self.store.events(since=since, until=until, stream=stream, limit=10000)
                total = len(events)
                compliant = sum(1 for e in events if e['status'] == 'compliant')
                violations = sum(1 for e in events if e['status'] == 'violation')
                missing_counter = collections.Counter()
                per_camera = collections.Counter()
                for e in events:
                    per_camera[e['camera_name']] += 1
                    for m in e['missing']:
                        missing_counter[m] += 1
                return self.send_json(200, {
                    'total_checks': total,
                    'compliant_count': compliant,
                    'violation_count': violations,
                    'compliance_rate': round((compliant / max(1, total)) * 100, 1) if total > 0 else 0.0,
                    'missing_breakdown': dict(missing_counter),
                    'per_camera': dict(per_camera),
                    'time_range': tr or '24h',
                })
            match = re.match(r'^/events/([a-f0-9]+)/(photo|person)$', path_str)
            if match:
                blob = self.store.event_photo(match.group(1), match.group(2))
                if not blob:
                    return self.send_json(404, {'error': 'No image'})
                self.send_response(200)
                self.send_header('Content-Type', 'image/jpeg')
                self.send_header('Content-Length', str(len(blob)))
                self.send_header('Cache-Control', 'public, max-age=86400, immutable')
                self.end_headers()
                return self.wfile.write(blob)
            if path_str.startswith('/devices/') and path_str.endswith('/stream.mjpg'):
                stream = path_str.split('/stream.mjpg')[0].replace('/devices/', '').strip('/')
                with self.engine.lock:
                    worker = self.engine.workers.get(stream)
                if not worker:
                    return self.send_json(404, {'error': f'Stream {stream} not registered'})
                self.send_response(200)
                self.send_header('Content-Type', 'multipart/x-mixed-replace; boundary=frame')
                self.send_header('Cache-Control', 'no-store, no-cache, must-revalidate')
                self.send_header('Pragma', 'no-cache')
                self.end_headers()
                seq = -1
                try:
                    while True:
                        with self.engine.lock:
                            curr = self.engine.workers.get(stream)
                            if not curr:
                                return
                            if curr['jpeg'] is None:
                                # Standby placeholder frame
                                placeholder = np.zeros((480, 854, 3), dtype=np.uint8)
                                cv2.putText(placeholder, f"{curr.get('name', stream)} - Connecting...", (50, 240),
                                            cv2.FONT_HERSHEY_SIMPLEX, 0.8, (120, 160, 255), 2)
                                _, frame_bytes = cv2.imencode('.jpg', placeholder, [cv2.IMWRITE_JPEG_QUALITY, 80])
                                frame_bytes = frame_bytes.tobytes()
                                self.wfile.write(b'--frame\r\nContent-Type: image/jpeg\r\nContent-Length: ' + str(len(frame_bytes)).encode() + b'\r\n\r\n' + frame_bytes + b'\r\n')
                                self.wfile.flush()
                                time.sleep(1.0)
                                continue

                            if curr['sequence'] == seq:
                                self.engine.lock.wait_for(
                                    lambda: self.engine.workers.get(stream, {}).get('sequence', seq) != seq,
                                    timeout=0.5
                                )
                                continue
                            seq, frame_bytes = curr['sequence'], curr['jpeg']
                        self.wfile.write(b'--frame\r\nContent-Type: image/jpeg\r\nContent-Length: ' + str(len(frame_bytes)).encode() + b'\r\n\r\n' + frame_bytes + b'\r\n')
                        self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    return

            # 2. Static UI Files (Single-Page React App from dist/)
            if DIST_DIR.exists():
                rel = p.path.lstrip('/')
                target = (DIST_DIR / rel).resolve()
                if not target.is_relative_to(DIST_DIR.resolve()) or not target.exists() or target.is_dir():
                    target = DIST_DIR / 'index.html'
                if target.is_file():
                    ext = target.suffix.lower()
                    mime = MIME_TYPES.get(ext, 'application/octet-stream')
                    content = target.read_bytes()
                    self.send_response(200)
                    self.send_header('Content-Type', mime)
                    self.send_header('Content-Length', str(len(content)))
                    if ext in ('.js', '.css', '.woff2'):
                        self.send_header('Cache-Control', 'public, max-age=86400')
                    else:
                        self.send_header('Cache-Control', 'no-cache')
                    self.end_headers()
                    return self.wfile.write(content)

            return self.send_json(404, {'error': 'Not found'})
        except Exception as err:
            return self.send_json(400, {'error': str(err)[:200]})

    def do_POST(self):
        path_str = self.path
        if path_str.startswith('/api'):
            path_str = path_str[4:] or '/'
        try:
            data = self.body()
            if path_str in ('/feed-source', '/api/feed-source', '/feed-source/toggle', '/api/feed-source/toggle'):
                mode = data.get('mode')
                res = self.engine.set_feed_mode(mode)
                return self.send_json(200, res)
            if path_str in ('/devices', '/devices/save', '/devices/update'):
                stream_id = data.get('stream') or data.get('id')
                name = data.get('name', '')
                url = data.get('url', '')
                role = data.get('role', 'inside')
                saved_id = self.store.save_device(stream_id, name, url=url, role=role)
                self.engine.sync()
                return self.send_json(200, {'ok': True, 'stream': saved_id, 'devices': self.store.devices()})
            if path_str == '/devices/delete':
                stream_id = data.get('stream') or data.get('id')
                self.store.remove_device(stream_id)
                self.engine.sync()
                return self.send_json(200, {'devices': self.store.devices()})
            if path_str == '/rules':
                return self.send_json(200, self.store.save_rules(data))
            if path_str == '/webrtc':
                stream = (data.get('stream') or '').strip()
                sdp = data.get('sdp') or ''
                if not stream or not sdp:
                    return self.send_json(400, {'error': 'stream and sdp are required'})

                def get_jpeg(stream_id=stream):
                    with self.engine.lock:
                        worker = self.engine.workers.get(stream_id)
                        return worker['jpeg'] if worker else None

                try:
                    answer = WEBRTC.offer(sdp, get_jpeg)
                except Exception as exc:
                    return self.send_json(500, {'error': str(exc)[:300]})
                return self.send_json(200, answer)
            return self.send_json(404, {'error': 'Not found'})
        except Exception as err:
            return self.send_json(400, {'error': str(err)[:200]})


WEBRTC = WebRTCHub()


def main():
    store = Store(DB_PATH)
    engine = Engine(store)
    Handler.store = store
    Handler.engine = engine
    engine.sync()

    bind = os.environ.get('PPE_BIND', '0.0.0.0')
    port = int(os.environ.get('PPE_PORT', '8186'))
    print(f"Harley's kitchen hygiene ready on http://{bind}:{port}", flush=True)
    ThreadingHTTPServer((bind, port), Handler).serve_forever()


if __name__ == '__main__':
    main()
