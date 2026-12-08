from flask import Flask, render_template, request, redirect, url_for, Response, jsonify, send_file
from apscheduler.schedulers.background import BackgroundScheduler
import json
import urllib.request, json
import os
import uuid
from datetime import datetime
from functools import wraps
import csv
import signal
import sys
import sqlite3
import threading
from datetime import datetime, timedelta
from io import StringIO
import aircraft_lookup
import logbook

# SQLite database setup
DATABASE = logbook.DATABASE


def create_table():
    with sqlite3.connect(DATABASE) as connection:
        cursor = connection.cursor()
        cursor.execute('''CREATE TABLE IF NOT EXISTS plane_history
                          (
                              timestamp
                              TEXT,
                              icao24
                              TEXT,
                              data
                              TEXT
                          )''')
        # Remove any duplicate (timestamp, icao24) rows before adding the unique index
        cursor.execute("""DELETE
                          FROM plane_history
                          WHERE rowid NOT IN (SELECT MAX(rowid)
                                              FROM plane_history
                                              GROUP BY
                              timestamp
                              , icao24)""")
        cursor.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_ts_icao ON plane_history (timestamp, icao24)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_icao ON plane_history (icao24)")


def save_to_database(timestamp, flights):
    """Upsert all current flights in one connection/transaction."""
    rows = [(timestamp, d[0], json.dumps(d)) for d in flights.values()]
    with sqlite3.connect(DATABASE) as connection:
        connection.executemany(
            "INSERT OR REPLACE INTO plane_history (timestamp, icao24, data) VALUES (?, ?, ?)", rows)


def get_planes_all():
    end_time = datetime.now()
    start_time = end_time - timedelta(hours=1)

    with sqlite3.connect(DATABASE) as connection:
        cursor = connection.cursor()

        # Retrieve distinct planes within the last hour with first and last timestamps
        cursor.execute("""
                       SELECT icao24, MIN(timestamp) as first_appeared, MAX(timestamp) as last_appeared, data
                       FROM plane_history
                       GROUP BY icao24
                       ORDER BY first_appeared DESC
                       """)
        planes_history = cursor.fetchall()

    # Transform the data if needed (e.g., converting JSON strings back to dictionaries)
    transformed_planes = [
        {'icao24': row[0], 'first_appeared': row[1], 'last_appeared': row[2], 'data': json.loads(row[3])}
        for row in planes_history
    ]

    return transformed_planes


flightData = {}

# Aircraft info lives in db/aircraft.db (built from the CSVs on first run)
create_table()
logbook.init_db()
aircraft_lookup.build()
csv3_data = aircraft_lookup.load_countries()

# Missing-aircraft list: load once, keep only the ICAO set in memory,
# and write the JSON only when something new was added.
MISSING_JSON = 'db/missing-plane-data.json'
_missing_lock = threading.Lock()


def _load_missing():
    try:
        with open(MISSING_JSON, 'r') as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return []


missing_icaos = {p['icao'] for p in _load_missing()}
_pending_missing = []

app = Flask(__name__)
url = os.environ.get('FEEDER_URL', 'http://fr-pi24.local:8754/flights.json')
POLL_SECONDS = int(os.environ.get('POLL_SECONDS', '10'))

book = logbook.Logbook()
live = logbook.LiveState(POLL_SECONDS)

# Initialize the BackgroundScheduler
scheduler = BackgroundScheduler()


def get_data_and_save():
    global flightData
    now = datetime.now()
    data = get_data()
    if data is None:  # feeder unreachable: keep showing the last data, record nothing
        return
    flightData = data
    timestamp = now.strftime(logbook.TS_FMT)  # history is kept per minute
    save_to_database(timestamp, flightData)
    live.update(flightData, now)
    try:
        events = book.observe(timestamp, flightData)
        book.check_alerts(flightData, events)
    except Exception as e:
        print(f"Logbook update failed: {e}")
    flush_suggestions()


scheduler.add_job(get_data_and_save, 'interval', seconds=POLL_SECONDS, max_instances=1, coalesce=True,
                  next_run_time=datetime.now())


# Define a signal handler to gracefully shut down the scheduler
def shutdown_scheduler(signal, frame):
    print("Shutting down the scheduler...")
    scheduler.shutdown()
    sys.exit(0)


# Register the signal handler for SIGTERM and SIGINT
signal.signal(signal.SIGTERM, shutdown_scheduler)
signal.signal(signal.SIGINT, shutdown_scheduler)


def add_suggestion(icao, r, t, des):
    with _missing_lock:
        if icao in missing_icaos:
            return
        missing_icaos.add(icao)
        _pending_missing.append({"icao": icao, "r": r, "t": t, "des": des})


def flush_suggestions():
    """Append newly seen unknown aircraft to the JSON file in one write."""
    with _missing_lock:
        if not _pending_missing:
            return
        data = _load_missing()
        data.extend(_pending_missing)
        _pending_missing.clear()
        with open(MISSING_JSON, 'w') as file:
            json.dump(data, file, indent=2)


def get_alpha(registration_code):
    global csv3_data
    # Split the registration code to extract the prefix
    split_code = registration_code.split('-')
    if len(split_code) > 1:
        prefix = split_code[0]
        # print(prefix)
        # Look up the alpha code from the dictionary
        if prefix in csv3_data:
            return csv3_data[prefix]['code'], csv3_data[prefix]['country']
    else:
        # print("First two ",registration_code[0:2])
        # print("First ",registration_code[0])
        if registration_code[0:2] in csv3_data:
            return csv3_data[registration_code[0:2]]['code'], csv3_data[registration_code[0:2]]['country']
        elif registration_code[0] in csv3_data:
            return csv3_data[registration_code[0]]['code'], csv3_data[registration_code[0]]['country']
    return None  # Return None if no matching prefix is found


def get_data():
    try:
        with urllib.request.urlopen(url, timeout=10) as response:
            data = json.loads(response.read())
    except Exception as e:
        print(f"Feeder unreachable: {e}")
        live.failed(datetime.now(), e)
        return None
    for i in data:
        airline = logbook.airline_of(data[i])
        reg = model = desc = alpha = country = ''
        info = aircraft_lookup.lookup(i)
        if info is not None:
            reg, model, desc = info['r'], info['t'], info['desc']
            prefix = get_alpha(reg) if reg else None
            if prefix is not None:
                alpha, country = prefix[0].lower(), prefix[1]
            if not (reg and model and desc):
                add_suggestion(i, reg, model, desc)
        else:
            add_suggestion(i, '', '', '')
        # Always exactly 23 fields so every consumer can index safely:
        # 17 airline, 18 registration, 19 model, 20 type, 21 country alpha-2, 22 country
        rec = list(data[i][:17]) + [''] * (17 - len(data[i][:17]))
        data[i] = rec + [airline, reg, model, desc, alpha, country]
    return data


@app.errorhandler(404)
def not_found(e):
    return render_template("404.html")


@app.route('/')
def index():
    return render_template('home.html', flights=flightData, today=logbook.new_today())


@app.route('/flights', methods=['GET', 'POST'])
def flights():
    # [23] visits so far, [24] first seen - added per request, not stored
    return {k: v + list(book.seen_info(k)) for k, v in flightData.items()}


HISTORY_WINDOWS = {'15m': 15, '1h': 60, '3h': 180, '6h': 360, '24h': 1440}


def get_history(minutes):
    """One entry per aircraft seen in the last `minutes`.
    Info comes from the latest row that has a callsign (falling back to the latest row),
    so a plane that dropped its callsign at the edge of range still shows its airline."""
    now = datetime.now()
    since = (now - timedelta(minutes=minutes)).strftime(logbook.TS_FMT)
    with sqlite3.connect(DATABASE) as c:
        # A lone MAX() makes SQLite take the bare `data` column from that same row.
        rows = c.execute("""
            WITH w AS (SELECT * FROM plane_history WHERE timestamp >= ?),
            agg AS (SELECT icao24, MIN(timestamp) AS first, MAX(timestamp) AS last, COUNT(*) AS n,
                           MAX(CAST(json_extract(data, '$[4]') AS INTEGER)) AS max_alt
                    FROM w GROUP BY icao24),
            latest AS (SELECT icao24, MAX(timestamp), data FROM w GROUP BY icao24),
            named AS (SELECT icao24, MAX(timestamp), data FROM w
                      WHERE COALESCE(json_extract(data, '$[16]'), '') <> '' GROUP BY icao24)
            SELECT agg.icao24, agg.first, agg.last, agg.n, agg.max_alt, COALESCE(named.data, latest.data)
            FROM agg JOIN latest USING (icao24) LEFT JOIN named USING (icao24)
            ORDER BY agg.last DESC, agg.first DESC
        """, (since,)).fetchall()
    live_now = {str(d[0]).upper() for d in flightData.values() if d} | {k.upper() for k in flightData}
    planes = []
    for icao, first, last, n, max_alt, data in rows:
        d = json.loads(data)
        t_first, t_last = logbook.parse_ts(first), logbook.parse_ts(last)
        planes.append({
            'icao24': icao, 'first': t_first, 'last': t_last, 'minutes': n,
            'duration': int((t_last - t_first).total_seconds() // 60) + 1,
            'ago': int((now - t_last).total_seconds() // 60),
            'live': str(icao).upper() in live_now,
            'callsign': logbook.s(d, 16), 'airline': logbook.airline_of(d),
            'reg': logbook.s(d, 18), 'model': logbook.s(d, 19), 'type': logbook.s(d, 20),
            'cc': logbook.s(d, 21), 'country': logbook.s(d, 22),
            'route': ' → '.join(x for x in (logbook.s(d, 11), logbook.s(d, 12)) if x),
            'max_alt': max_alt or 0,
        })
    return planes


@app.route('/history')
def history():
    window = request.args.get('window', '1h')
    if window not in HISTORY_WINDOWS:
        window = '1h'
    planes = get_history(HISTORY_WINDOWS[window])
    summary = {
        'aircraft': len(planes),
        'live': sum(p['live'] for p in planes),
        'airlines': len({p['airline'] for p in planes if p['airline']}),
        'countries': len({p['cc'] for p in planes if p['cc']}),
    }
    return render_template('history.html', planes=planes, window=window,
                           windows=list(HISTORY_WINDOWS), summary=summary)


# ---------------------------------------------------------------- Search
# The flight data is stored as a JSON array in plane_history.data:
# [16] callsign, [17] airline ICAO, [18] registration, [19] model,
# [20] aircraft type, [21] country alpha-2, [22] country name
SEARCH_FIELDS = {
    'callsign': 16, 'airline': 17, 'registration': 18,
    'model': 19, 'type': 20, 'country': 21,
}
SEARCH_PER_PAGE = 50
SORTS = {
    'last_desc': 'last_appeared DESC',
    'first_desc': 'first_appeared DESC',
    'first_asc': 'first_appeared ASC',
    'sightings_desc': 'sightings DESC, last_appeared DESC',
    'icao_asc': 'icao24 ASC',
}


def _jx(idx):
    return f"COALESCE(json_extract(data, '$[{idx}]'), '')"


def _parse_dt(value):
    """Accept 'YYYY-MM-DDTHH:MM' (datetime-local) or 'YYYY-MM-DD'."""
    value = (value or '').strip()
    for fmt in ("%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(value, fmt)
        except ValueError:
            pass
    return None


def _date_range(args):
    """Resolve preset or explicit from/to into (start, end) datetimes."""
    now = datetime.now()
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    presets = {
        'hour': (now - timedelta(hours=1), now),
        'today': (today, now),
        'yesterday': (today - timedelta(days=1), today - timedelta(minutes=1)),
        '24h': (now - timedelta(hours=24), now),
        '7d': (now - timedelta(days=7), now),
        '30d': (now - timedelta(days=30), now),
    }
    preset = args.get('preset', '')
    if preset in presets:
        return presets[preset]
    start = _parse_dt(args.get('start'))
    end = _parse_dt(args.get('end'))
    if end is not None and len(args.get('end', '').strip()) == 10:
        end = end + timedelta(days=1) - timedelta(minutes=1)  # whole day
    return start, end


def build_search(args):
    where, params = [], []
    start, end = _date_range(args)
    if start:
        where.append("timestamp >= ?");
        params.append(start.strftime("%Y-%m-%d %H:%M"))
    if end:
        where.append("timestamp <= ?");
        params.append(end.strftime("%Y-%m-%d %H:%M"))

    icao = args.get('icao', '').strip().lower()
    if icao:
        where.append("icao24 LIKE ?");
        params.append(f"%{icao}%")
    for name, idx in SEARCH_FIELDS.items():
        val = args.get(name, '').strip()
        if val:
            where.append(f"{_jx(idx)} LIKE ?");
            params.append(f"%{val}%")

    q = args.get('q', '').strip()
    if q:
        cols = ["icao24"] + [_jx(i) for i in (16, 17, 18, 19, 20, 22)]
        where.append("(" + " OR ".join(f"{c} LIKE ?" for c in cols) + ")")
        params.extend([f"%{q}%"] * len(cols))

    clause = ("WHERE " + " AND ".join(where)) if where else ""
    return clause, params, start, end


def run_search(args, page=None):
    clause, params, start, end = build_search(args)
    order = SORTS.get(args.get('sort'), SORTS['last_desc'])
    # Bare 'data' column with MAX(timestamp) returns the latest row's data (SQLite feature)
    base = f"""SELECT icao24, MIN(timestamp) AS first_appeared, MAX(timestamp) AS last_appeared,
                      COUNT(*) AS sightings, data
               FROM plane_history {clause} GROUP BY icao24"""
    with sqlite3.connect(DATABASE) as c:
        total = c.execute(f"SELECT COUNT(*) FROM ({base})", params).fetchone()[0]
        sql = f"{base} ORDER BY {order}"
        if page is not None:
            sql += f" LIMIT {SEARCH_PER_PAGE} OFFSET {(page - 1) * SEARCH_PER_PAGE}"
        rows = c.execute(sql, params).fetchall()
    planes = []
    for r in rows:
        try:
            data = json.loads(r[4])
        except (TypeError, ValueError):
            data = []
        data += [''] * (23 - len(data))
        planes.append({'icao24': r[0], 'first_appeared': r[1], 'last_appeared': r[2],
                       'sightings': r[3], 'data': data})
    return planes, total, start, end


def search_options():
    """Distinct countries/airlines/types seen so far, for the dropdowns."""
    with sqlite3.connect(DATABASE) as c:
        countries = c.execute(f"""SELECT DISTINCT {_jx(21)}, {_jx(22)} FROM plane_history
                                  WHERE {_jx(21)} != '' ORDER BY 2""").fetchall()
        types = [r[0] for r in c.execute(f"""SELECT DISTINCT {_jx(20)} FROM plane_history
                                             WHERE {_jx(20)} != '' ORDER BY 1""")]
        first = c.execute("SELECT MIN(timestamp) FROM plane_history").fetchone()[0]
    return countries, types, first


@app.route('/search')
def search():
    mode = request.args.get('mode', 'date')
    if mode not in ('date', 'custom'):
        mode = 'date'
    try:
        page = max(1, int(request.args.get('page', 1)))
    except ValueError:
        page = 1
    # Only run a query once the user has submitted something
    submitted = any(request.args.get(k) for k in
                    ['go', 'preset', 'start', 'end', 'q', 'icao', *SEARCH_FIELDS])
    planes, total, start, end = run_search(request.args, page) if submitted else ([], 0, None, None)
    total_pages = max(1, (total + SEARCH_PER_PAGE - 1) // SEARCH_PER_PAGE)
    page_range = list(range(max(1, page - 2), min(total_pages, page + 2) + 1))
    countries, types, first_record = search_options()
    params = {k: v for k, v in request.args.items() if k != 'page' and v}
    return render_template('search.html', mode=mode, planes=planes, total=total,
                           page=page, total_pages=total_pages, page_range=page_range,
                           submitted=submitted, start=start, end=end, args=request.args,
                           params=params, countries=countries, types=types,
                           first_record=first_record, sorts=SORTS)


@app.route('/search/export')
def search_export():
    planes, _, _, _ = run_search(request.args)
    out = StringIO()
    w = csv.writer(out)
    w.writerow(['ICAO', 'First Appeared', 'Last Appeared', 'Sightings', 'Callsign',
                'Airline', 'Registration', 'Model', 'Type', 'Country'])
    for p in planes:
        d = p['data']
        w.writerow([p['icao24'], p['first_appeared'], p['last_appeared'], p['sightings'],
                    d[16], d[17], d[18], d[19], d[20], d[22]])
    return Response(out.getvalue(), mimetype='text/csv',
                    headers={"Content-disposition": "attachment; filename=search_results.csv"})


@app.route('/unidentified', methods=['GET', 'POST'])
def unidentified():
    per_page = 30  # You can tweak this
    page = int(request.args.get('page', 1))

    # Handle form submission
    if request.method == 'POST':
        icao = request.form.get('icao')
        registration = request.form.get('registration')
        model = request.form.get('model')
        aircraft_type = request.form.get('type')

        placeholders = {'', '-', 'NA', 'N/A', 'NO', 'NONE', 'NULL', 'UNKNOWN'}
        fields = [icao, registration, model, aircraft_type]
        if all(f and f.strip().upper() not in placeholders for f in fields):
            with open('db/contributions.csv', 'a+', newline='') as csvfile:
                fieldnames = ['ICAO', 'Registration', 'Model', 'Aircraft Type']
                writer = csv.DictWriter(csvfile, fieldnames=fieldnames)
                writer.writerow(
                    {'ICAO': icao, 'Registration': registration, 'Model': model, 'Aircraft Type': aircraft_type})
            aircraft_lookup.add_contribution(icao, registration, model, aircraft_type)

            # Remove from missing-plane-data.json
            with _missing_lock:
                ufo = [plane for plane in _load_missing() if plane['icao'] != icao]
                with open(MISSING_JSON, 'w') as f:
                    json.dump(ufo, f, indent=2)

    # Load and paginate the data
    ufo = _load_missing()

    total = len(ufo)
    start = (page - 1) * per_page
    end = start + per_page
    paginated_ufo = ufo[start:end]

    total_pages = (total + per_page - 1) // per_page  # ceiling division
    # Generate page range: 2 before to 2 after current page, within bounds
    start_range = max(1, page - 2)
    end_range = min(total_pages, page + 2)
    page_range = list(range(start_range, end_range + 1))

    return render_template('contribute.html', ufo=paginated_ufo, page=page, total_pages=total_pages,
                           page_range=page_range, total=total)


@app.route('/export_data')
def export_data():
    return render_template('export_data.html', planes=get_planes_all())


@app.route('/download_csv')
def download_csv():
    def generate():
        with sqlite3.connect(DATABASE) as connection:
            cursor = connection.execute("SELECT * FROM plane_history")
            buf = StringIO()
            writer = csv.writer(buf)
            writer.writerow([c[0] for c in cursor.description])
            for row in cursor:
                writer.writerow(row)
                if buf.tell() > 64 * 1024:
                    yield buf.getvalue()
                    buf.seek(0);
                    buf.truncate()
            yield buf.getvalue()

    return Response(generate(), mimetype='text/csv',
                    headers={"Content-disposition": "attachment; filename=your_data.csv"})


@app.route('/download_xml')
def download_xml():
    from xml.sax.saxutils import escape
    def generate():
        yield '<?xml version="1.0" ?>\n<data>\n'
        with sqlite3.connect(DATABASE) as connection:
            for row in connection.execute("SELECT * FROM plane_history"):
                cols = ''.join(f'    <col{i}>{escape(str(c))}</col{i}>\n' for i, c in enumerate(row))
                yield f'  <entry>\n{cols}  </entry>\n'
        yield '</data>\n'

    return Response(generate(), mimetype="text/xml",
                    headers={"Content-disposition": "attachment; filename=data.xml"})


@app.route('/about')
def about():
    return render_template('about.html')


# ---------------------------------------------------------------- Map, logbook, stats, settings
def _receiver_json():
    st = logbook.get_settings()
    rcv = logbook.receiver(st)
    return {'lat': rcv[0], 'lon': rcv[1], 'name': st['receiver_name']} if rcv else None


@app.route('/map')
def map_view():
    return render_template('map.html', receiver=_receiver_json())


@app.route('/api/live')
def api_live():
    rcv = logbook.receiver()
    aircraft = []
    for icao, d in flightData.items():
        pos = logbook.position(d)
        visits, first_seen = book.seen_info(icao)
        a = {'icao': icao, 'lat': pos[0] if pos else None, 'lon': pos[1] if pos else None,
             'track': logbook.num(d[3]), 'alt': logbook.num(d[4]), 'speed': logbook.num(d[5]),
             'squawk': logbook.s(d, 6), 'vs': logbook.num(d[15]), 'from': logbook.s(d, 11),
             'to': logbook.s(d, 12), 'ground': logbook.on_ground(d), 'callsign': logbook.s(d, 16),
             'airline': logbook.airline_of(d), 'reg': logbook.s(d, 18), 'model': logbook.s(d, 19),
             'type': logbook.s(d, 20), 'cc': logbook.s(d, 21), 'country': logbook.s(d, 22),
             'visits': visits, 'first_seen': first_seen,
             'km': round(logbook.haversine_km(rcv[0], rcv[1], *pos), 1) if rcv and pos else None,
             'trail': list(live.trails.get(icao, []))}
        aircraft.append(a)
    fmt = lambda t: t.strftime("%Y-%m-%d %H:%M:%S") if t else None
    return jsonify({'aircraft': aircraft, 'receiver': _receiver_json(),
                    'feeder': {'ok': bool(live.last_ok) and not live.last_error, 'last_ok': fmt(live.last_ok),
                               'error': live.last_error, 'poll_seconds': POLL_SECONDS}})


@app.route('/api/photo/<icao>')
def api_photo(icao):
    return jsonify(logbook.photo(icao))


@app.route('/logo/<code>')
def airline_logo(code):
    logo = logbook.airline_logo(code, square=request.args.get('sq') == '1')
    if logo is None:
        return Response(status=404, headers={'Cache-Control': 'public, max-age=86400'})
    body, mime = logo
    return Response(body, mimetype=mime, headers={'Cache-Control': 'public, max-age=604800'})


@app.route('/aircraft/<icao>')
def aircraft_page(icao):
    detail = logbook.aircraft_detail(icao.strip())
    if detail is None:
        return render_template('404.html'), 404
    return render_template('aircraft.html', a=detail, receiver=_receiver_json(),
                           live=detail['icao'] in flightData)


@app.route('/logbook')
def logbook_page():
    return render_template('logbook.html', col=logbook.collection(), records=logbook.records(),
                           today=logbook.new_today(), receiver=_receiver_json(), rebuilding=book.rebuilding)


STATS_RANGES = {'7d': 7, '30d': 30, '90d': 90, 'all': None}


@app.route('/stats')
def stats_page():
    rng = request.args.get('range', '30d')
    if rng not in STATS_RANGES:
        rng = '30d'
    return render_template('stats.html', st=logbook.stats(STATS_RANGES[rng]), rng=rng, ranges=STATS_RANGES)


@app.route('/settings', methods=['GET', 'POST'])
def settings_page():
    message = ''
    if request.method == 'POST':
        before = logbook.receiver()
        values = {k: request.form.get(k, '') for k in logbook.DEFAULT_SETTINGS}
        for box in ('alert_emergency', 'alert_new_type'):
            values[box] = '1' if request.form.get(box) else '0'
        lat, lon = logbook.num(values['receiver_lat']), logbook.num(values['receiver_lon'])
        if (values['receiver_lat'] or values['receiver_lon']) and (
                lat is None or lon is None or not (-90 <= lat <= 90 and -180 <= lon <= 180)):
            message = 'error:Receiver latitude/longitude must be valid decimal degrees.'
        else:
            logbook.save_settings(values)
            message = 'ok:Settings saved.'
            if logbook.receiver() != before:
                book.rebuild_async()
                message += ' Receiver moved, so records are being recalculated in the background.'
    return render_template('settings.html', st=logbook.get_settings(), message=message,
                           alerts=logbook.recent_alerts(), rebuilding=book.rebuilding)


@app.route('/settings/test-alert', methods=['POST'])
def settings_test_alert():
    results = logbook.send_alert('------', 'test', 'Test alert from FR24 Feeder Redesign', wait=True)
    return jsonify({'results': results or ['No ntfy or Discord target configured (logged only).']})


@app.route('/settings/rebuild', methods=['POST'])
def settings_rebuild():
    if not book.rebuilding:
        book.rebuild_async()
    return redirect(url_for('settings_page'))


# Start polling only once everything above is defined
scheduler.start()

if __name__ == '__main__':
    debug = os.environ.get('FLASK_DEBUG') == '1'
    app.run(host="0.0.0.0", port=int(os.environ.get('PORT', '3000')), debug=debug, use_reloader=False)
    # app.run(debug=True)