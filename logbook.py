"""
Logbook: what the app remembers about aircraft over time.

plane_history (one row per aircraft per minute) stays the source of truth.
On top of it this module keeps a few small derived tables, updated on every
poll and rebuildable from plane_history at any time:

  aircraft_seen  one row per aircraft: first/last seen, visits, last known info
  firsts         the first time a model / airline / country was ever seen
  records        farthest, highest, fastest, busiest
  alerts         every alert raised (and whether it was delivered)
  settings       receiver location, alert targets, watchlist...
  photos         cached planespotters.net lookups

Flight record layout (list, as built by app.get_data):
  [1] lat [2] lon [3] track [4] alt ft [5] speed kts [6] squawk
  [11] from [12] to [14] on ground [15] vspeed [16] callsign
  [17] airline (callsign prefix) [18] reg [19] model [20] type
  [21] country alpha-2 [22] country name
"""
import json
import math
import os
import re
import sqlite3
import threading
import urllib.request
from collections import deque
from datetime import datetime, timedelta

DATABASE = os.environ.get('HISTORY_DB', 'db/plane_history.db')
TS_FMT = "%Y-%m-%d %H:%M"
VISIT_GAP_MIN = 30          # a gap longer than this starts a new visit
TRAIL_MINUTES = 30          # live trail length on the map
AIRLINE_RE = re.compile(r'^[A-Z]{3}\d')
HEX_RE = re.compile(r'^[0-9A-Fa-f]{6}$')
EMERGENCY = {'7500': 'Hijack', '7600': 'Radio failure', '7700': 'General emergency'}
# Sanity limits so one garbage position doesn't become a record forever
MAX_ALT_FT, MAX_SPEED_KTS, MAX_RANGE_KM = 60000, 750, 700
ALERT_COOLDOWN = timedelta(hours=2)

FIELDS = [('callsign', 16), ('reg', 18), ('model', 19), ('type', 20), ('cc', 21), ('country', 22)]
SEEN_COLS = ['icao24', 'first_seen', 'last_seen', 'visits', 'sightings', 'callsign',
             'airline', 'reg', 'model', 'type', 'cc', 'country']
REC_COLS = ['key', 'value', 'icao24', 'callsign', 'reg', 'model', 'ts']
RECORD_LABELS = {
    'farthest': ('Farthest contact', 'bi-broadcast', 'km'),
    'highest': ('Highest', 'bi-arrow-up-circle', 'ft'),
    'fastest': ('Fastest', 'bi-speedometer2', 'kts'),
    'busiest': ('Most aircraft at once', 'bi-people', 'aircraft'),
}

DEFAULT_SETTINGS = {
    'receiver_name': 'My receiver',
    'receiver_lat': os.environ.get('RECEIVER_LAT', ''),
    'receiver_lon': os.environ.get('RECEIVER_LON', ''),
    'ntfy_url': '',
    'discord_webhook': '',
    'watchlist': '',
    'alert_emergency': '1',
    'alert_new_type': '0',
    'alert_return_days': '0',
    'photo_contact': os.environ.get('PHOTO_CONTACT', ''),
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS aircraft_seen (
    icao24 TEXT PRIMARY KEY, first_seen TEXT, last_seen TEXT, visits INTEGER, sightings INTEGER,
    callsign TEXT, airline TEXT, reg TEXT, model TEXT, type TEXT, cc TEXT, country TEXT);
CREATE INDEX IF NOT EXISTS idx_seen_first ON aircraft_seen (first_seen);
CREATE TABLE IF NOT EXISTS firsts (
    ts TEXT, kind TEXT, value TEXT, label TEXT, icao24 TEXT, PRIMARY KEY (kind, value));
CREATE TABLE IF NOT EXISTS records (
    key TEXT PRIMARY KEY, value REAL, icao24 TEXT, callsign TEXT, reg TEXT, model TEXT, ts TEXT);
CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, icao24 TEXT, kind TEXT, message TEXT, delivered TEXT);
CREATE TABLE IF NOT EXISTS photos (icao24 TEXT PRIMARY KEY, fetched TEXT, data TEXT);
"""


# ---------------------------------------------------------------- helpers
def connect():
    return sqlite3.connect(DATABASE, timeout=15)


def init_db():
    with connect() as c:
        c.executescript(SCHEMA)


def f(d, i):
    """Safe field access on a flight record."""
    return d[i] if i < len(d) and d[i] is not None else ''


def s(d, i):
    return str(f(d, i)).strip()


def num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


# Callsign prefixes whose logo/airline is filed under a different ICAO code
AIRLINE_ALIASES = {'PTR': 'POE'}


def airline_code(callsign):
    """Airline ICAO code from an airline-style callsign (ACA123 -> ACA), '' for registrations (N123AB)."""
    cs = str(callsign or '').strip().upper()
    if not AIRLINE_RE.match(cs):
        return ''
    return AIRLINE_ALIASES.get(cs[:3], cs[:3])


def airline_of(d):
    return airline_code(s(d, 16))


def position(d):
    lat, lon = num(f(d, 1)), num(f(d, 2))
    if lat is None or lon is None or (lat == 0 and lon == 0):
        return None
    return lat, lon


def on_ground(d):
    return str(f(d, 14)) in ('1', 'True', 'true')


def parse_ts(ts):
    return datetime.strptime(ts[:16], TS_FMT)


def haversine_km(lat1, lon1, lat2, lon2):
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 6371.0 * 2 * math.asin(math.sqrt(a))


# ---------------------------------------------------------------- settings
_settings_cache = None
_settings_lock = threading.Lock()


def get_settings():
    global _settings_cache
    with _settings_lock:
        if _settings_cache is None:
            out = dict(DEFAULT_SETTINGS)
            with connect() as c:
                out.update(dict(c.execute("SELECT key, value FROM settings")))
            _settings_cache = out
        return dict(_settings_cache)


def save_settings(values):
    global _settings_cache
    clean = {k: str(v).strip() for k, v in values.items() if k in DEFAULT_SETTINGS}
    with _settings_lock:
        with connect() as c:
            c.executemany("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", clean.items())
        _settings_cache = None


def receiver(settings=None):
    st = settings or get_settings()
    lat, lon = num(st.get('receiver_lat')), num(st.get('receiver_lon'))
    if lat is None or lon is None or not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return None
    return lat, lon


# ---------------------------------------------------------------- logbook state
class _State:
    """In-memory mirror of the derived tables, so a poll needs no reads."""

    def __init__(self, seen=None, known=None, records=None):
        self.seen = seen or {}          # icao -> row dict
        self.known = known or set()     # {(kind, value)}
        self.records = records or {}    # key -> row dict
        self.dirty, self.new_firsts, self.rec_dirty = set(), [], set()

    def _record(self, key, value, icao, d, ts):
        cur = self.records.get(key)
        if cur is not None and value <= cur['value']:
            return
        self.records[key] = {'key': key, 'value': value, 'icao24': icao,
                             'callsign': s(d, 16) if d else '', 'reg': s(d, 18) if d else '',
                             'model': s(d, 19) if d else '', 'ts': ts}
        self.rec_dirty.add(key)

    def observe(self, ts, flights, rcv):
        """Fold one poll into the state; returns events for the alerter."""
        events = []
        for icao, d in flights.items():
            row = self.seen.get(icao)
            if row is None:
                row = {'icao24': icao, 'first_seen': ts, 'last_seen': ts, 'visits': 1, 'sightings': 1,
                       'callsign': '', 'airline': '', 'reg': '', 'model': '', 'type': '', 'cc': '', 'country': ''}
                self.seen[icao] = row
            elif ts > row['last_seen']:
                gap = (parse_ts(ts) - parse_ts(row['last_seen'])).total_seconds() / 60
                if gap > VISIT_GAP_MIN:
                    row['visits'] += 1
                    events.append({'kind': 'return', 'icao': icao, 'd': d, 'gap_min': gap})
                row['sightings'] += 1
                row['last_seen'] = ts
            for name, idx in FIELDS:
                if s(d, idx):
                    row[name] = s(d, idx)
            airline = airline_of(d)
            if airline:
                row['airline'] = airline
            self.dirty.add(icao)

            for kind, value, label in (('model', s(d, 19), s(d, 20)),
                                       ('airline', airline, s(d, 16)),
                                       ('country', s(d, 21), s(d, 22))):
                if value and (kind, value) not in self.known:
                    self.known.add((kind, value))
                    self.new_firsts.append((ts, kind, value, label, icao))
                    events.append({'kind': 'first_' + kind, 'icao': icao, 'd': d, 'value': value})

            alt, spd = num(f(d, 4)), num(f(d, 5))
            if alt and 0 < alt <= MAX_ALT_FT and not on_ground(d):
                self._record('highest', alt, icao, d, ts)
            if spd and 0 < spd <= MAX_SPEED_KTS:
                self._record('fastest', spd, icao, d, ts)
            pos = position(d)
            if rcv and pos:
                km = haversine_km(rcv[0], rcv[1], pos[0], pos[1])
                if km <= MAX_RANGE_KM:
                    self._record('farthest', round(km, 1), icao, d, ts)
        if flights:
            self._record('busiest', len(flights), None, None, ts)
        return events

    def flush(self, c):
        if self.dirty:
            c.executemany(f"INSERT OR REPLACE INTO aircraft_seen ({','.join(SEEN_COLS)}) "
                          f"VALUES ({','.join('?' * len(SEEN_COLS))})",
                          [[self.seen[i][k] for k in SEEN_COLS] for i in self.dirty])
        if self.new_firsts:
            c.executemany("INSERT OR IGNORE INTO firsts (ts, kind, value, label, icao24) VALUES (?, ?, ?, ?, ?)",
                          self.new_firsts)
        if self.rec_dirty:
            c.executemany(f"INSERT OR REPLACE INTO records ({','.join(REC_COLS)}) VALUES (?, ?, ?, ?, ?, ?, ?)",
                          [[self.records[k][col] for col in REC_COLS] for k in self.rec_dirty])
        self.dirty, self.new_firsts, self.rec_dirty = set(), [], set()


class Logbook:
    def __init__(self):
        self.lock = threading.RLock()
        self.rebuilding = False
        self._alert_sent = {}  # (icao, kind) -> datetime
        with connect() as c:
            # Respect the cooldown across restarts
            since = (datetime.now() - ALERT_COOLDOWN).strftime("%Y-%m-%d %H:%M:%S")
            for icao, kind, ts in c.execute("SELECT icao24, kind, MAX(ts) FROM alerts WHERE ts >= ? "
                                            "GROUP BY icao24, kind", (since,)):
                self._alert_sent[(icao, kind)] = datetime.strptime(ts, "%Y-%m-%d %H:%M:%S")
            seen = {r[0]: dict(zip(SEEN_COLS, r)) for r in
                    c.execute(f"SELECT {','.join(SEEN_COLS)} FROM aircraft_seen")}
            known = set(c.execute("SELECT kind, value FROM firsts"))
            records = {r[0]: dict(zip(REC_COLS, r)) for r in
                       c.execute(f"SELECT {','.join(REC_COLS)} FROM records")}
            has_history = c.execute("SELECT 1 FROM plane_history LIMIT 1").fetchone() is not None
        self.st = _State(seen, known, records)
        if not seen and has_history:
            self.rebuild_async()

    # -- ingest
    def observe(self, ts, flights):
        with self.lock:
            events = self.st.observe(ts, flights, receiver())
            with connect() as c:
                self.st.flush(c)
        return events

    def rebuild(self):
        """Replay all of plane_history into fresh derived tables."""
        with self.lock:
            self.rebuilding = True
            try:
                print("Rebuilding logbook from history...")
                st, rcv = _State(), receiver()
                with connect() as c:
                    batch_ts, batch = None, {}
                    for ts, icao, data in c.execute(
                            "SELECT timestamp, icao24, data FROM plane_history ORDER BY timestamp"):
                        if ts != batch_ts and batch:
                            st.observe(batch_ts, batch, rcv)
                            batch = {}
                        batch_ts = ts
                        try:
                            batch[icao] = json.loads(data)
                        except (TypeError, ValueError):
                            pass
                    if batch:
                        st.observe(batch_ts, batch, rcv)
                with connect() as c:
                    c.execute("DELETE FROM aircraft_seen")
                    c.execute("DELETE FROM firsts")
                    c.execute("DELETE FROM records")
                    st.flush(c)
                self.st = st
                print(f"Logbook ready: {len(st.seen)} aircraft.")
            finally:
                self.rebuilding = False

    def rebuild_async(self):
        threading.Thread(target=self.rebuild, daemon=True).start()

    # -- lookups used by the live views
    def seen_info(self, icao):
        row = self.st.seen.get(icao)
        return (row['visits'], row['first_seen']) if row else (0, '')

    # -- alerts
    def check_alerts(self, flights, events, settings=None):
        st = settings or get_settings()
        now = datetime.now()
        rcv = receiver(st)
        raised = []

        def raise_(icao, kind, title, d):
            key = (icao, kind)
            last = self._alert_sent.get(key)
            if last and now - last < ALERT_COOLDOWN:
                return
            self._alert_sent[key] = now
            raised.append((icao, kind, title + ' - ' + describe(icao, d, rcv)))

        if st.get('alert_emergency') == '1':
            for icao, d in flights.items():
                sq = s(d, 6)
                if sq in EMERGENCY:
                    raise_(icao, 'squawk' + sq, f"Squawk {sq} ({EMERGENCY[sq]})", d)

        watch = parse_watchlist(st.get('watchlist', ''))
        if watch:
            for icao, d in flights.items():
                hit = watch_match(watch, icao, d)
                if hit:
                    raise_(icao, 'watch', f"Watchlist match '{hit}'", d)

        days = num(st.get('alert_return_days')) or 0
        for ev in events:
            if ev['kind'] == 'first_model' and st.get('alert_new_type') == '1':
                raise_(ev['icao'], 'first_model', f"First ever {ev['value']}", ev['d'])
            elif ev['kind'] == 'return' and days > 0 and ev['gap_min'] >= days * 1440:
                raise_(ev['icao'], 'return', f"Back after {int(ev['gap_min'] // 1440)} days", ev['d'])

        for icao, kind, message in raised:
            send_alert(icao, kind, message, st)
        return raised


def describe(icao, d, rcv=None):
    parts = [s(d, 16) or icao.upper()]
    extra = ', '.join(x for x in (s(d, 18), s(d, 19)) if x)
    if extra:
        parts.append(f"({extra})")
    alt = num(f(d, 4))
    if alt:
        parts.append(f"{int(alt):,} ft")
    pos = position(d)
    if rcv and pos:
        parts.append(f"{haversine_km(rcv[0], rcv[1], *pos):.0f} km away")
    return ' '.join(parts)


def parse_watchlist(text):
    return [t.strip().upper() for t in re.split(r'[,\n]', text or '') if t.strip()]


def watch_match(watch, icao, d):
    values = [icao.upper(), s(d, 18).upper(), s(d, 16).upper(), s(d, 19).upper()]
    for token in watch:
        for v in values:
            if not v:
                continue
            if (token.endswith('*') and v.startswith(token[:-1])) or v == token:
                return token
    return None


def _post(url, body, headers):
    req = urllib.request.Request(url, data=body, headers=headers, method='POST')
    with urllib.request.urlopen(req, timeout=10) as r:
        return r.status


def send_alert(icao, kind, message, settings=None, wait=False):
    """Log the alert and push it to ntfy / Discord in a background thread."""
    st = settings or get_settings()
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with connect() as c:
        alert_id = c.execute("INSERT INTO alerts (ts, icao24, kind, message, delivered) VALUES (?, ?, ?, ?, '')",
                             (ts, icao, kind, message)).lastrowid

    def deliver():
        results = []
        if st.get('ntfy_url'):
            try:
                _post(st['ntfy_url'], message.encode(), {'Title': 'Aircraft alert', 'Tags': 'airplane'})
                results.append('ntfy')
            except Exception as e:
                results.append(f'ntfy failed: {e}')
        if st.get('discord_webhook'):
            try:
                _post(st['discord_webhook'], json.dumps({'content': message}).encode(),
                      {'Content-Type': 'application/json', 'User-Agent': 'FR24-Feeder-Redesign'})
                results.append('discord')
            except Exception as e:
                results.append(f'discord failed: {e}')
        with connect() as c:
            c.execute("UPDATE alerts SET delivered = ? WHERE id = ?",
                      ('; '.join(results) or 'log only', alert_id))
        return results

    if wait:
        return deliver()
    threading.Thread(target=deliver, daemon=True).start()


def recent_alerts(limit=50):
    with connect() as c:
        return [dict(zip(['ts', 'icao24', 'kind', 'message', 'delivered'], r)) for r in c.execute(
            "SELECT ts, icao24, kind, message, delivered FROM alerts ORDER BY id DESC LIMIT ?", (limit,))]


# ---------------------------------------------------------------- live state
class LiveState:
    """Short in-memory trails and feeder health for the map."""

    def __init__(self, poll_seconds):
        self.trails = {}
        self.maxlen = max(10, TRAIL_MINUTES * 60 // poll_seconds)
        self.last_poll = None
        self.last_ok = None
        self.last_error = ''

    def update(self, flights, now):
        self.last_ok = self.last_poll = now
        self.last_error = ''
        for icao, d in flights.items():
            pos = position(d)
            if not pos:
                continue
            trail = self.trails.setdefault(icao, deque(maxlen=self.maxlen))
            point = [round(pos[0], 5), round(pos[1], 5), num(f(d, 4)) or 0]
            if not trail or trail[-1][:2] != point[:2]:
                trail.append(point)
        for icao in [k for k in self.trails if k not in flights]:
            del self.trails[icao]

    def failed(self, now, error):
        self.last_poll = now
        self.last_error = str(error)


# ---------------------------------------------------------------- photos
def photo(icao):
    """Planespotters.net photo for an aircraft; cached 7 days. {} if none."""
    if not HEX_RE.match(icao or ''):
        return {}
    contact = get_settings().get('photo_contact', '')
    if not contact:
        return {'disabled': True}
    with connect() as c:
        row = c.execute("SELECT fetched, data FROM photos WHERE icao24 = ?", (icao.lower(),)).fetchone()
    if row and datetime.now() - datetime.fromisoformat(row[0]) < timedelta(days=7):
        return json.loads(row[1])
    req = urllib.request.Request(f"https://api.planespotters.net/pub/photos/hex/{icao.lower()}",
                                 headers={'User-Agent': f"FR24-Feeder-Redesign/1.0 (+{contact})"})
    try:
        with urllib.request.urlopen(req, timeout=8) as r:
            photos = json.load(r).get('photos') or []
    except Exception as e:
        print(f"Photo lookup failed for {icao}: {e}")
        return {}
    out = {}
    if photos:
        p = photos[0]
        out = {'src': p.get('thumbnail_large', p.get('thumbnail', {})).get('src', ''),
               'link': p.get('link', ''), 'photographer': p.get('photographer', '')}
    with connect() as c:
        c.execute("INSERT OR REPLACE INTO photos (icao24, fetched, data) VALUES (?, ?, ?)",
                  (icao.lower(), datetime.now().isoformat(), json.dumps(out)))
    return out


LOGO_DIR = os.path.join(os.path.dirname(DATABASE) or '.', 'logos')
LOGO_MISS_DAYS = 7          # retry codes with no logo after this long
LOGO_CODE_RE = re.compile(r'^[A-Z0-9]{2,3}$')
_LOGO_SOURCES = {
    # first source that has the logo wins
    False: ("https://images.planefinder.net/api/logo/{c}/h/30",
            "https://www.flightaware.com/images/airline_logos/90p/{c}.png"),
    True: ("https://images.planefinder.net/api/logo-square/{c}/h/30",
           "https://www.flightaware.com/images/airline_logos/90p/{c}.png"),
}


def airline_logo(code, square=False):
    """(bytes, mimetype) for an airline logo, cached on disk; None if no source has one."""
    code = (code or '').strip().upper()
    if not LOGO_CODE_RE.match(code):
        return None
    os.makedirs(LOGO_DIR, exist_ok=True)
    base = os.path.join(LOGO_DIR, f"{code}{'_sq' if square else ''}")
    if os.path.exists(base + '.png'):
        with open(base + '.png', 'rb') as fh:
            return fh.read(), 'image/png'
    miss = base + '.none'
    if os.path.exists(miss) and datetime.now().timestamp() - os.path.getmtime(miss) < LOGO_MISS_DAYS * 86400:
        return None
    for url in _LOGO_SOURCES[square]:
        try:
            req = urllib.request.Request(url.format(c=code), headers={'User-Agent': 'Mozilla/5.0'})
            with urllib.request.urlopen(req, timeout=6) as r:
                body = r.read()
            if body and r.headers.get_content_type().startswith('image/'):
                with open(base + '.png', 'wb') as fh:
                    fh.write(body)
                return body, 'image/png'
        except Exception:
            continue
    with open(miss, 'w'):
        pass
    return None


# ---------------------------------------------------------------- page queries
def canonical_icao(icao):
    with connect() as c:
        row = c.execute("SELECT icao24 FROM aircraft_seen WHERE icao24 = ? COLLATE NOCASE", (icao,)).fetchone()
        if row is None:
            row = c.execute("SELECT icao24 FROM plane_history WHERE icao24 = ? LIMIT 1", (icao,)).fetchone() \
                  or c.execute("SELECT icao24 FROM plane_history WHERE icao24 = ? LIMIT 1",
                               (icao.swapcase(),)).fetchone()
    return row[0] if row else None


def aircraft_detail(icao):
    """Everything the per-aircraft page needs, or None if never seen."""
    icao = canonical_icao(icao)
    if icao is None:
        return None
    with connect() as c:
        info = c.execute(f"SELECT {','.join(SEEN_COLS)} FROM aircraft_seen WHERE icao24 = ?", (icao,)).fetchone()
        rows = c.execute("SELECT timestamp, data FROM plane_history WHERE icao24 = ? ORDER BY timestamp",
                         (icao,)).fetchall()
    rcv = receiver()
    visits, cur = [], None
    hours = [0] * 24
    hour_keys = set()
    for ts, data in rows:
        try:
            d = json.loads(data)
        except (TypeError, ValueError):
            continue
        t = parse_ts(ts)
        if cur is None or (t - cur['_end']).total_seconds() / 60 > VISIT_GAP_MIN:
            cur = {'start': ts, 'end': ts, '_end': t, 'callsigns': [], 'routes': [],
                   'max_alt': 0, 'min_km': None, 'points': []}
            visits.append(cur)
        cur['end'], cur['_end'] = ts, t
        cs = s(d, 16)
        if cs and cs not in cur['callsigns']:
            cur['callsigns'].append(cs)
        if s(d, 11) or s(d, 12):
            route = f"{s(d, 11) or '?'} → {s(d, 12) or '?'}"
            if route not in cur['routes']:
                cur['routes'].append(route)
        alt = num(f(d, 4)) or 0
        cur['max_alt'] = max(cur['max_alt'], alt if alt <= MAX_ALT_FT else 0)
        pos = position(d)
        if pos:
            cur['points'].append([pos[0], pos[1], alt])
            if rcv:
                km = haversine_km(rcv[0], rcv[1], *pos)
                cur['min_km'] = km if cur['min_km'] is None else min(cur['min_km'], km)
        key = ts[:13]
        if key not in hour_keys:
            hour_keys.add(key)
            hours[t.hour] += 1
    for v in visits:
        v['minutes'] = int((v['_end'] - parse_ts(v['start'])).total_seconds() // 60) + 1
        del v['_end']
    info = dict(zip(SEEN_COLS, info)) if info else {'icao24': icao, 'visits': len(visits)}
    latest = json.loads(rows[-1][1]) if rows else []
    dists = [v['min_km'] for v in visits if v['min_km'] is not None]
    return {'icao': icao, 'info': info, 'visits': list(reversed(visits)), 'hours': hours,
            'closest_km': min(dists) if dists else None,
            'minutes_tracked': len(rows), 'latest': latest + [''] * (23 - len(latest))}


def today_str():
    return datetime.now().strftime("%Y-%m-%d")


def new_today():
    today = today_str()
    with connect() as c:
        aircraft = [dict(zip(SEEN_COLS, r)) for r in c.execute(
            f"SELECT {','.join(SEEN_COLS)} FROM aircraft_seen WHERE first_seen >= ? ORDER BY first_seen DESC",
            (today,))]
        firsts = [dict(zip(['ts', 'kind', 'value', 'label', 'icao24'], r)) for r in c.execute(
            "SELECT ts, kind, value, label, icao24 FROM firsts WHERE ts >= ? ORDER BY ts DESC", (today,))]
        total = c.execute("SELECT COUNT(*) FROM aircraft_seen WHERE last_seen >= ?", (today,)).fetchone()[0]
    return {'aircraft': aircraft, 'firsts': firsts, 'seen_today': total}


def records():
    with connect() as c:
        rows = {r[0]: dict(zip(REC_COLS, r)) for r in c.execute(f"SELECT {','.join(REC_COLS)} FROM records")}
    out = []
    for key, (label, icon, unit) in RECORD_LABELS.items():
        r = rows.get(key)
        out.append({'key': key, 'label': label, 'icon': icon, 'unit': unit, 'row': r})
    return out


def collection():
    with connect() as c:
        totals = c.execute("""SELECT COUNT(*),
                                     COUNT(DISTINCT NULLIF(model, '')),
                                     COUNT(DISTINCT NULLIF(airline, '')),
                                     COUNT(DISTINCT NULLIF(cc, ''))
                              FROM aircraft_seen""").fetchone()
        first_ts = {(k, v): ts for k, v, ts in c.execute("SELECT kind, value, ts FROM firsts")}
        types = [{'model': m, 'type': t, 'count': n, 'first': first_ts.get(('model', m), '')}
                 for m, t, n in c.execute("""SELECT model, MAX(type), COUNT(*) FROM aircraft_seen
                                             WHERE model != '' GROUP BY model ORDER BY 3 DESC, 1""")]
        airlines = [{'airline': a, 'callsign': cs, 'count': n, 'first': first_ts.get(('airline', a), '')}
                    for a, cs, n in c.execute("""SELECT airline, MAX(callsign), COUNT(*) FROM aircraft_seen
                                                 WHERE airline != '' GROUP BY airline ORDER BY 3 DESC, 1""")]
        countries = [{'cc': cc, 'country': name, 'count': n, 'first': first_ts.get(('country', cc), '')}
                     for cc, name, n in c.execute("""SELECT cc, MAX(country), COUNT(*) FROM aircraft_seen
                                                     WHERE cc != '' GROUP BY cc ORDER BY 3 DESC, 2""")]
        recent = [dict(zip(['ts', 'kind', 'value', 'label', 'icao24'], r)) for r in c.execute(
            "SELECT ts, kind, value, label, icao24 FROM firsts ORDER BY ts DESC LIMIT 40")]
        rare = [dict(zip(SEEN_COLS, r)) for r in c.execute(
            f"""SELECT {','.join('s.' + k for k in SEEN_COLS)} FROM aircraft_seen s
                JOIN (SELECT model FROM aircraft_seen WHERE model != '' GROUP BY model HAVING COUNT(*) = 1) r
                  ON r.model = s.model ORDER BY s.last_seen DESC LIMIT 40""")]
    return {'totals': dict(zip(['aircraft', 'types', 'airlines', 'countries'], totals)),
            'types': types, 'airlines': airlines, 'countries': countries, 'recent': recent, 'rare': rare}


def _jx(idx):
    return f"COALESCE(json_extract(data, '$[{idx}]'), '')"


def stats(days):
    """Aggregates over plane_history for the last `days` days (None = all time)."""
    where, params = '', []
    if days:
        where = "WHERE timestamp >= ?"
        params = [(datetime.now() - timedelta(days=days)).strftime(TS_FMT)]
    cs = _jx(16)
    with connect() as c:
        def q(sql):
            return c.execute(sql, params).fetchall()

        per_day = q(f"""SELECT substr(timestamp, 1, 10), COUNT(DISTINCT icao24)
                        FROM plane_history {where} GROUP BY 1 ORDER BY 1""")
        n_days = max(1, len(per_day))
        hours = dict(q(f"""SELECT CAST(substr(timestamp, 12, 2) AS INTEGER),
                                  COUNT(DISTINCT substr(timestamp, 1, 10) || icao24)
                           FROM plane_history {where} GROUP BY 1"""))
        totals = q(f"""SELECT COUNT(DISTINCT icao24), COUNT(*),
                              COUNT(DISTINCT substr(timestamp, 1, 10) || icao24 || {cs})
                       FROM plane_history {where}""")[0]
        and_ = 'AND' if where else 'WHERE'
        airlines = q(f"""SELECT substr({cs}, 1, 3), COUNT(DISTINCT icao24) FROM plane_history {where}
                         {and_} {cs} GLOB '[A-Z][A-Z][A-Z][0-9]*' GROUP BY 1 ORDER BY 2 DESC LIMIT 10""")
        types = q(f"""SELECT {_jx(19)}, MAX({_jx(20)}), COUNT(DISTINCT icao24) FROM plane_history {where}
                      {and_} {_jx(19)} != '' GROUP BY 1 ORDER BY 3 DESC LIMIT 10""")
        countries = q(f"""SELECT {_jx(21)}, MAX({_jx(22)}), COUNT(DISTINCT icao24) FROM plane_history {where}
                          {and_} {_jx(21)} != '' GROUP BY 1 ORDER BY 3 DESC LIMIT 10""")
        routes = q(f"""SELECT {_jx(11)}, {_jx(12)}, COUNT(DISTINCT substr(timestamp, 1, 10) || icao24 || {cs})
                       FROM plane_history {where} {and_} {_jx(11)} != '' AND {_jx(12)} != ''
                       GROUP BY 1, 2 ORDER BY 3 DESC LIMIT 15""")
        # each airport counted once per flight, whether origin or destination
        airports = c.execute(f"""SELECT apt, COUNT(*) FROM (
                                     SELECT DISTINCT substr(timestamp, 1, 10) || icao24 || {cs} AS flight,
                                            {_jx(11)} AS apt FROM plane_history {where}
                                     UNION
                                     SELECT DISTINCT substr(timestamp, 1, 10) || icao24 || {cs}, {_jx(12)}
                                     FROM plane_history {where})
                                 WHERE apt != '' GROUP BY apt ORDER BY 2 DESC LIMIT 15""",
                             params * 2).fetchall()
    busiest_day = max(per_day, key=lambda r: r[1]) if per_day else None
    return {
        'per_day': per_day,
        'hours': [round(hours.get(h, 0) / n_days, 1) for h in range(24)],
        'totals': {'aircraft': totals[0], 'minutes': totals[1], 'flights': totals[2],
                   'days': len(per_day), 'avg_per_day': round(sum(r[1] for r in per_day) / n_days, 1),
                   'busiest_day': busiest_day},
        'airlines': airlines, 'types': types, 'countries': countries, 'routes': routes, 'airports': airports,
    }
