# FR24 ADS-B Redesign
[![ko-fi](https://ko-fi.com/img/githubbutton_sm.svg)](https://ko-fi.com/I2I2150Y2E)
<br>
Welcome to our exciting project aimed at enhancing the user experience for FR24 Feeder users who share their ADS-B data with FlightRadar24. Our mission is to transform the existing FR24 web interface, which is currently limited in information and aesthetics. By modernizing the web interface and providing a richer display of real-time data for tracked planes in your area, we are committed to delivering a more immersive and informative aviation experience.
<br>
If you're running the FR24 Feeder on a Raspberry Pi and contributing your ADS-B data to FlightRadar24, our project offers a fresh and improved approach to the real-time data website. We're dedicated to making plane tracking more engaging and informative for aviation enthusiasts and users alike.
<br>
If you have FR24 Feeder on a raspberry pi and you are sharing your ADS-B data with FlightRadar24, this project just redesigns the realtime data website.

## Features
- **Live**: card view of every aircraft your feeder sees, with airline logos, registration country flags, and a *New* / *Seen N×* badge
- **Map**: live map with altitude-coloured aircraft and trails, range rings around your receiver, and a side panel with photo, details and visit count
- **Aircraft pages**: every visit an aircraft made (route, callsign, max altitude, closest pass), its track on a map, and the hours of the day it usually shows up
- **Logbook**: a *New today* strip, your collection of types, airlines and countries with first-seen dates, rare aircraft, and records (farthest, highest, fastest, busiest)
- **Stats**: aircraft per day, busiest hours, top airlines, types, routes, airports and countries over 7 days, 30 days, 90 days or all time
- **Alerts**: emergency squawks, a watchlist (ICAO, registration, callsign or model, with `*` prefixes), first-ever types and aircraft returning after N days, sent to [ntfy](https://ntfy.sh) and/or a Discord webhook
- **History, search and export**: search all past sightings, export them to CSV or XML, and fill in unidentified aircraft

## Quick start
The app runs on any machine on your network. It only needs to reach the feeder's `flights.json` (port 8754).

```bash
git clone <this repo> && cd FR24-Feeder-Redesign
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
FEEDER_URL=http://<your-pi>:8754/flights.json python app.py
```
Then open `http://<this machine>:3000`, go to **Settings** and enter your receiver location. Distances, range rings and range records depend on it.

On the first run the app builds `db/aircraft.db` from the bundled CSVs, which takes a few seconds.

### Environment variables
| Variable | Default | What it does |
|---|---|---|
| `FEEDER_URL` | `http://fr-pi24.local:8754/flights.json` | Your feeder's flights.json |
| `PORT` | `3000` | Web port |
| `POLL_SECONDS` | `10` | How often the feeder is polled. History is still stored per minute |
| `HISTORY_DB` | `db/plane_history.db` | History and logbook database |
| `RECEIVER_LAT` / `RECEIVER_LON` | unset | Default receiver location, used until it is set in Settings |
| `PHOTO_CONTACT` | unset | Contact URL or email for the planespotters.net photo API. Photos stay off without it |

## Updates
Still work in progress, but I wanted to show you a preview of the pages.
#### Main Page
When planes found in area
![Main Page Demo 2](/_README_imgs/main_demo2.png)
![Main Page Demo](/_README_imgs/main_demo.png)
<br>Empty Page (When no planes in area)
![Main Empty Page Demo](/_README_imgs/main_empty_demo.png)
#### Unidentified Planes
![Unidentified Planes Page Demo](/_README_imgs/unidentified_demo.png)
#### History
![History Page Demo](/_README_imgs/history_demo2.png)

