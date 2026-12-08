import csv
import json
import re
import sys
from collections import Counter, defaultdict
from time import sleep

import requests
from bs4 import BeautifulSoup

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/119.0.0.0 Safari/537.36",
    "Accept-Language": "en-US,en;q=0.9"
}
MISSING_JSON = 'db/missing-plane-data.json'
CONTRIB_CSV = 'db/contributions.csv'
FLIGHTAWARE_CSV = 'db/flightaware-20220928.csv'
SERVER = "http://127.0.0.1:3000/unidentified"

# ICAO type designator, e.g. A319, B788, RV8, C172
TYPE_RE = re.compile(r'^[A-Z0-9]{2,4}$')
# ICAO type description: aircraft class + engine count + engine type, e.g. L2J, H1T, L4P
DESC_RE = re.compile(r'^[LSAGHTW][1-8C][PTJEHR]$')


def valid_model(t):
    return bool(t) and bool(TYPE_RE.match(t.strip().upper()))


def valid_desc(d):
    return bool(d) and bool(DESC_RE.match(d.strip().upper()))


def load_local_desc_map():
    """Model -> most common valid description, from FlightAware data and past good contributions."""
    counts = defaultdict(Counter)
    for path, t_key, d_key in ((FLIGHTAWARE_CSV, 't', 'desc'), (CONTRIB_CSV, 'Model', 'Aircraft Type')):
        try:
            with open(path, newline='') as f:
                reader = csv.DictReader(f, skipinitialspace=True)
                for row in reader:
                    t, d = (row.get(t_key) or '').strip().upper(), (row.get(d_key) or '').strip().upper()
                    if valid_model(t) and valid_desc(d):
                        counts[t][d] += 1
        except FileNotFoundError:
            pass
    return {t: c.most_common(1)[0][0] for t, c in counts.items()}


def get_aircraft_registration(icao):
    """
    This one isn't working yet...
    """
    url = f'https://globe.adsbexchange.com/?icao={icao}'
    response = requests.get(url, headers=HEADERS, timeout=20)
    if response.status_code != 200:
        print("Failed to load page. REG")
        return None
    soup = BeautifulSoup(response.text, "html.parser")
    registration = soup.find_all('span', id="selected_registration")
    type = soup.find(id="selected_icaotype")
    desc = soup.find(id="selected_typedesc")
    return registration, type, desc


def get_aircraft_type(aircraft_type):
    """Return the ICAO type description (e.g. 'L2J') from Eurocontrol, or None."""
    url = f"https://learningzone.eurocontrol.int/ilp/customs/ATCPFDB/details.aspx?ICAO={aircraft_type}"
    response = requests.get(url, headers=HEADERS, timeout=20)
    if response.status_code != 200:
        print(f"  Eurocontrol: failed to load page ({response.status_code})")
        return None
    soup = BeautifulSoup(response.text, "html.parser")
    label = soup.find(id="MainContent_wsTypeLabel")
    desc = label.get_text(strip=True).upper() if label else ''
    return desc if valid_desc(desc) else None


def get_aircraft_code(aircraft_reg):
    """Return the ICAO type designator (e.g. 'B788') from FR24, or None."""
    url = f"https://www.flightradar24.com/data/aircraft/{aircraft_reg}"
    response = requests.get(url, headers=HEADERS, timeout=20)
    if response.status_code != 200:
        print(f"  FR24: failed to load {aircraft_reg} ({response.status_code})")
        return None
    soup = BeautifulSoup(response.text, "html.parser")
    details = soup.find_all("span", class_="details")
    if len(details) < 4:
        return None
    t = details[3].get_text(strip=True).upper()
    return t if valid_model(t) else None


def resolve(plane, desc_map):
    """Fill r/t/desc for a plane. Returns (r, t, desc) only if all three are valid, else None."""
    r = (plane.get('r') or '').strip().upper()
    if not r:
        return None
    t = (plane.get('t') or '').strip().upper()
    if not valid_model(t):
        t = get_aircraft_code(r)
        if not t:
            print(f"  no model found for {r}")
            return None
    desc = (plane.get('des') or plane.get('desc') or '').strip().upper()
    if not valid_desc(desc):
        desc = desc_map.get(t) or get_aircraft_type(t)
        if not desc:
            print(f"  no description found for model {t}")
            return None
    return r, t, desc


def run():
    with open(MISSING_JSON) as f:
        data = json.load(f)
    desc_map = load_local_desc_map()
    ok = skipped = 0
    for plane in data:
        if not (plane.get('r') or '').strip():
            continue
        try:
            result = resolve(plane, desc_map)
        except requests.RequestException as e:
            print(f"  network error for {plane['icao']}: {e}")
            result = None
        if result is None:
            skipped += 1
            print("Skipped (incomplete):", plane['icao'], plane.get('r'))
            sleep(3.5)
            continue
        r, t, desc = result
        desc_map.setdefault(t, desc)
        response = requests.post(SERVER, data={'icao': plane['icao'], 'registration': r, 'model': t, 'type': desc})
        if response.status_code == 200:
            ok += 1
            print("POST successful.", plane['icao'], r, t, desc)
        else:
            print(f"POST failed. Status code: {response.status_code}")
        sleep(3.5)
    print(f"Done: {ok} added, {skipped} skipped and left in the missing list.")


def repair():
    """Fix contributions saved with placeholder values ('-', 'No', ...).
    Fills descriptions from local data where possible; otherwise removes the row
    and puts the aircraft back into the missing list so it can be retried."""
    import aircraft_lookup
    desc_map = load_local_desc_map()
    with open(CONTRIB_CSV, newline='') as f:
        rows = list(csv.reader(f))
    header, body = rows[0], rows[1:]
    with open(MISSING_JSON) as f:
        missing = json.load(f)
    missing_icaos = {p['icao'].lower() for p in missing}

    kept, fixed, requeued = [], 0, 0
    for row in body:
        if len(row) < 4:
            kept.append(row)
            continue
        icao, r, t, d = (c.strip() for c in row[:4])
        if valid_model(t) and valid_desc(d):
            kept.append(row)
            continue
        if valid_model(t) and desc_map.get(t.upper()):
            d = desc_map[t.upper()]
            kept.append([icao, r, t, d])
            aircraft_lookup.add_contribution(icao, r, t, d)
            fixed += 1
            continue
        # can't fix: drop it and requeue
        requeued += 1
        if icao.lower() not in missing_icaos:
            missing.append({"icao": icao.lower(), "r": r,
                            "t": t if valid_model(t) else "", "des": ""})
            missing_icaos.add(icao.lower())

    with open(CONTRIB_CSV, 'w', newline='') as f:
        csv.writer(f).writerows([header] + kept)
    with open(MISSING_JSON, 'w') as f:
        json.dump(missing, f, indent=2)
    aircraft_lookup.build(force=True)  # drop the bad rows from aircraft.db too
    print(f"Repaired {fixed} rows from local data, requeued {requeued} into {MISSING_JSON}.")


if __name__ == '__main__':
    if '--repair' in sys.argv:
        repair()
    else:
        run()
