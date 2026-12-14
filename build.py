"""Pull an ESPN fantasy football league (every season) and write the static site's data.

Usage:  python3 build.py              # all seasons (reads ESPN_LEAGUE_ID / ESPN_S2 / ESPN_SWID from .env)
        python3 build.py --only-current

Writes site/data/index.js (season list + all-time history) and site/data/<season>.js.
The cookies stay on this machine / in GitHub secrets: the site only ever sees the built data.
"""
import argparse
import datetime as dt
import hashlib
import html
import json
import re
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import power  # noqa: E402
import moves  # noqa: E402
import nfldata  # noqa: E402
import stats  # noqa: E402

ROOT = os.path.dirname(os.path.abspath(__file__))
API = "https://lm-api-reads.fantasy.espn.com/apis/v3/games/ffl/seasons/{season}/segments/0/leagues/{league}"
DATA_DIR = os.path.join(ROOT, "site", "data")
# the published site, read back for things carried from one build to the next (power baseline, Guess the graph pool)
LIVE_SITE = os.environ.get("SITE_DATA_URL", "https://sivanmanikandan0112-sudo.github.io/espn-league/data/")
LOGO_DIR = os.path.join(ROOT, "site", "logos")

POS = {1: "QB", 2: "RB", 3: "WR", 4: "TE", 5: "K", 16: "D/ST"}
SLOT = {0: "QB", 2: "RB", 3: "RB/WR", 4: "WR", 5: "WR/TE", 6: "TE", 7: "OP", 16: "D/ST", 17: "K",
        20: "BE", 21: "IR", 23: "FLEX"}
SLOT_ORDER = {0: 0, 2: 1, 4: 2, 6: 3, 3: 4, 5: 4, 23: 4, 7: 4, 16: 5, 17: 6, 20: 7, 21: 8}
PRO = {0: "FA", 1: "ATL", 2: "BUF", 3: "CHI", 4: "CIN", 5: "CLE", 6: "DAL", 7: "DEN", 8: "DET",
       9: "GB", 10: "TEN", 11: "IND", 12: "KC", 13: "LV", 14: "LAR", 15: "MIA", 16: "MIN",
       17: "NE", 18: "NO", 19: "NYG", 20: "NYJ", 21: "PHI", 22: "ARI", 23: "PIT", 24: "LAC",
       25: "SF", 26: "SEA", 27: "TB", 28: "WSH", 29: "CAR", 30: "JAX", 33: "BAL", 34: "HOU"}
ET_ZONE = ZoneInfo("America/New_York")
POWER_POSITIONS = ["QB", "RB", "WR", "TE"]
TRADE_MESSAGE = 244  # activity-feed message type for "player traded"


# ---------------------------------------------------------------- ESPN access

def load_env():
    path = os.path.join(ROOT, ".env")
    if os.path.exists(path):
        for line in open(path):
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip())
    missing = [k for k in ("ESPN_LEAGUE_ID", "ESPN_S2", "ESPN_SWID") if not os.environ.get(k)]
    if missing:
        sys.exit("Missing in .env: " + ", ".join(missing))


def _cookie():
    return "espn_s2=%s; SWID=%s" % (os.environ["ESPN_S2"], os.environ["ESPN_SWID"])


def fetch(season, path="", params=None, headers=None):
    url = API.format(season=season, league=os.environ["ESPN_LEAGUE_ID"]) + path
    if params:
        url += "?" + "&".join("%s=%s" % kv for kv in params)
    req = urllib.request.Request(url, headers={"Cookie": _cookie(), "User-Agent": "espn-league-site", **(headers or {})})
    try:
        return _get_json(req)
    except urllib.error.HTTPError as e:
        if e.code == 401:
            sys.exit("ESPN said 401: the cookies in .env have probably expired. Copy fresh ones.")
        raise


def _get_json(req):
    """GET and parse JSON. A build makes hundreds of calls; one dropped connection or ESPN hiccup (5xx / 429) is
    retried twice rather than sinking the whole refresh. Other HTTP errors raise at once."""
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if attempt == 2 or not (e.code == 429 or e.code >= 500):
                raise
            print("  ESPN said %d, trying again" % e.code)
        except (urllib.error.URLError, ConnectionError, TimeoutError) as e:
            if attempt == 2:
                raise
            print("  ESPN connection problem (%s), trying again" % getattr(e, "reason", e))
        time.sleep(3 * (attempt + 1))


_PRO_SCHEDULE = {}


def pro_teams(season):
    """ESPN's NFL teams for a season, with bye weeks and every game (public, no cookies needed)."""
    if season not in _PRO_SCHEDULE:
        url = "https://lm-api-reads.fantasy.espn.com/apis/v3/games/ffl/seasons/%d?view=proTeamSchedules_wl" % season
        req = urllib.request.Request(url, headers={"User-Agent": "espn-league-site"})
        with urllib.request.urlopen(req, timeout=30) as r:
            _PRO_SCHEDULE[season] = json.load(r)["settings"]["proTeams"]
    return _PRO_SCHEDULE[season]


def opponents(season):
    """NFL team id -> {week: "vs NYG" / "@ DAL"} for every scheduled game."""
    out = {}
    for t in pro_teams(season):
        for wk, games in (t.get("proGamesByScoringPeriod") or {}).items():
            for g in games:
                home = g.get("homeProTeamId") == t["id"]
                opp = g.get("awayProTeamId") if home else g.get("homeProTeamId")
                out.setdefault(t["id"], {})[str(wk)] = ("vs " if home else "@ ") + PRO.get(opp, "?")
    return out


def opponent_games(season):
    """NFL team abbreviation -> {week: ["vs NYG" / "@ DAL", kickoff in ms]} for every scheduled game (player cards)."""
    out = {}
    for t in pro_teams(season):
        if t["id"] not in PRO:
            continue
        for wk, games in (t.get("proGamesByScoringPeriod") or {}).items():
            for g in games:
                home = g.get("homeProTeamId") == t["id"]
                opp = g.get("awayProTeamId") if home else g.get("homeProTeamId")
                out.setdefault(PRO[t["id"]], {})[str(wk)] = [("vs " if home else "@ ") + PRO.get(opp, "?"), g.get("date") or 0]
    return out


def week_over(season, week, now=None):
    """True once every NFL game of this week is over: 6 hours after its last kickoff (the worker's games use the same
    rule to move on to the next week)."""
    kicks = [g.get("date") or 0 for t in pro_teams(season) for g in (t.get("proGamesByScoringPeriod") or {}).get(str(week), [])]
    return bool(kicks) and (now or time.time()) * 1000 > max(kicks) + 6 * 3600 * 1000


def bye_weeks(season):
    return {t["id"]: t.get("byeWeek") for t in pro_teams(season)}


def nfl_games(season, week):
    """The real NFL games of one week: kickoff time and teams, earliest first."""
    seen = {}
    for t in pro_teams(season):
        for g in (t.get("proGamesByScoringPeriod") or {}).get(str(week), []):
            seen[g["id"]] = {"id": g["id"], "date": _iso(g.get("date")), "tbd": bool(g.get("startTimeTBD")),
                             "home": PRO.get(g["homeProTeamId"], ""), "away": PRO.get(g["awayProTeamId"], "")}
    return sorted(seen.values(), key=lambda g: (g["date"] or "", g["home"]))


REAL_NICK = {"ATL": "Falcons", "BUF": "Bills", "CHI": "Bears", "CIN": "Bengals", "CLE": "Browns", "DAL": "Cowboys",
             "DEN": "Broncos", "DET": "Lions", "GB": "Packers", "TEN": "Titans", "IND": "Colts", "KC": "Chiefs",
             "LV": "Raiders", "LAR": "Rams", "MIA": "Dolphins", "MIN": "Vikings", "NE": "Patriots", "NO": "Saints",
             "NYG": "Giants", "NYJ": "Jets", "PHI": "Eagles", "ARI": "Cardinals", "PIT": "Steelers", "LAC": "Chargers",
             "SF": "49ers", "SEA": "Seahawks", "TB": "Buccaneers", "WSH": "Commanders", "CAR": "Panthers",
             "JAX": "Jaguars", "BAL": "Ravens", "HOU": "Texans"}
REAL_ANCHOR = re.compile(r'<a href="(https://www\.realapp\.com/[A-Za-z0-9]{6,16})">([^<]{3,100}?)</a>')
REAL_PLAY_WORDS = re.compile(r"\d+-yd|\bTD\b|Fumble|Interception|Safety|Field goal|\bFG\b|return|blocked", re.I)
REAL_LINK = re.compile(r'<a href="(https://www\.realapp\.com/[A-Za-z0-9]{6,16})">([^<,@]+?) @ ([^<,]+?), ')


def add_real_links(games, season, roster_names=()):
    """Each NFL game's page on the Real sports app (www.realapp.com), for the player card's "follow the game" links.
    Real uses its own ids, so games are matched by date and team names from Real's day pages (realapp.com/nfl/<date>).
    Strictly best effort and kept off the critical path: links carry over from the previous build, so Real is only
    asked about games not linked yet (at most 4 day pages, 5 seconds each, games within a week of today), and any
    failure just leaves the links out. ESPN's Gamecast link needs nothing (the game id is already here)."""
    prev_games = {}
    try:
        prev = live_site_file("%d.js" % season) or {}
        prev_games = {g["id"]: g for g in prev.get("nflGames", [])}
        old = {gid: g["real"] for gid, g in prev_games.items() if g.get("real")}
        today = dt.datetime.now(ET_ZONE).date()
        need = defaultdict(list)
        for g in games:
            if old.get(g["id"]):
                g["real"] = old[g["id"]]
            elif g.get("date") and not g.get("tbd"):
                day = dt.datetime.fromisoformat(g["date"]).astimezone(ET_ZONE).date()
                if abs((day - today).days) <= 7:
                    need[day.isoformat()].append(g)
        for day, gs in sorted(need.items())[:4]:
            req = urllib.request.Request("https://www.realapp.com/nfl/" + day, headers={"User-Agent": "Mozilla/5.0 (league site)"})
            with urllib.request.urlopen(req, timeout=5) as r:
                page = r.read(400000).decode("utf-8", "replace")
            found = {(a.strip(), h.strip()): url for url, a, h in REAL_LINK.findall(page)}
            for g in gs:
                url = found.get((REAL_NICK.get(g["away"]), REAL_NICK.get(g["home"])))
                if url:
                    g["real"] = url
    except Exception as e:  # noqa: BLE001 - optional links, never break the build
        print("  real links: skipped (%s)" % e)
    add_real_plays(games, prev_games, roster_names)
    return games


def real_name(n):
    """Player names as both the build and the site compare them (same rule as normName in app.js)."""
    n = re.sub(r"['’.]", "", str(n or "").lower())
    n = re.sub(r"\b(jr|sr|ii|iii|iv|v)\b", "", n)
    return re.sub(r"[^a-z]+", " ", n).strip()


def add_real_plays(games, prev_games, roster_names=()):
    """Real's game pages link their top plays one by one ("Carnell Tate 59-yd TD catch"), so a big play on the site
    can open that exact play, and every player's own performance in that game ("Cam Ward Stats vs Cowboys"), so the
    player card can open it (kept for league-rostered players only).

    Real shows only about 5 top plays per game and reshuffles them as the game goes, so every link ever found is
    kept (merged with the previous build's), not replaced. Within 10 seconds per build in all, games are read in
    this order: probably still on (kicked off under 3.5 hours ago), most recent kickoff first; then once more after
    it's likely over (3.5 to 5 hours after kickoff); then once for a finished game never read. Best effort, like
    add_real_links: any failure keeps what the previous build had."""
    started = now = time.time()
    wanted = {real_name(n) for n in roster_names}
    todo = []
    for g in games:
        old = prev_games.get(g["id"]) or {}
        for k in ("realPlays", "realPlayers", "realReadAt"):
            if old.get(k):
                g[k] = old[k]
        if not g.get("real") or not g.get("date") or g.get("tbd"):
            continue
        try:
            at = dt.datetime.fromisoformat(g["date"]).timestamp()
        except ValueError:
            continue
        read = old.get("realReadAt") or 0
        if at <= now < at + 3.5 * 3600:
            todo.append((0, -at, g))                      # on now
        elif at + 3.5 * 3600 <= now <= at + 5 * 3600 and read < at + 3.5 * 3600:
            todo.append((1, -at, g))                      # just over: one last read
        elif now > at + 5 * 3600 and not old.get("realPlayers"):
            todo.append((2, -at, g))                      # finished, never read
    for _, _, g in sorted(todo, key=lambda x: x[:2]):
        if time.time() - started > 10:
            break
        try:
            req = urllib.request.Request(g["real"], headers={"User-Agent": "Mozilla/5.0 (league site)"})
            with urllib.request.urlopen(req, timeout=4) as r:
                page = r.read(400000).decode("utf-8", "replace")
            anchors = [(u, html.unescape(t).strip()) for u, t in REAL_ANCHOR.findall(page)]
            plays = [[t, u] for u, t in anchors if REAL_PLAY_WORDS.search(t) and "box score" not in t]
            seen = {u for _, u in plays}
            g["realPlays"] = (plays + [p for p in (g.get("realPlays") or []) if p[1] not in seen])[:60]
            players = {k: v for k, v in (g.get("realPlayers") or {}).items() if k != "_none"}
            for u, t in anchors:
                k = real_name(t)
                if k in wanted:
                    players.setdefault(k, u)
            g["realPlayers"] = players or {"_none": ""}  # marks the game as read, so it isn't fetched again
            g["realReadAt"] = int(now)
        except Exception as e:  # noqa: BLE001 - optional links, never break the build
            print("  real plays: skipped %s (%s)" % (g.get("id"), e))


# Outdoor home stadiums: (lat, lon, city ESPN lists). Domes and roofed stadiums are left out: no weather there.
OUTDOOR = {"BUF": (42.774, -78.787, "Orchard Park"), "MIA": (25.958, -80.239, "Miami Gardens"), "NE": (42.091, -71.264, "Foxborough"),
           "NYJ": (40.814, -74.074, "East Rutherford"), "NYG": (40.814, -74.074, "East Rutherford"), "BAL": (39.278, -76.623, "Baltimore"),
           "CIN": (39.095, -84.516, "Cincinnati"), "CLE": (41.506, -81.700, "Cleveland"), "PIT": (40.447, -80.016, "Pittsburgh"),
           "JAX": (30.324, -81.637, "Jacksonville"), "TEN": (36.166, -86.771, "Nashville"), "DEN": (39.744, -105.020, "Denver"),
           "KC": (39.049, -94.484, "Kansas City"), "CHI": (41.862, -87.617, "Chicago"), "GB": (44.501, -88.062, "Green Bay"),
           "PHI": (39.901, -75.168, "Philadelphia"), "WSH": (38.908, -76.864, "Landover"), "CAR": (35.226, -80.853, "Charlotte"),
           "TB": (27.976, -82.503, "Tampa"), "SF": (37.403, -121.970, "Santa Clara"), "SEA": (47.595, -122.332, "Seattle")}
ROOFED = ("Mercedes-Benz Stadium", "AT&T Stadium", "Ford Field", "NRG Stadium", "Lucas Oil Stadium", "Allegiant Stadium",
          "SoFi Stadium", "U.S. Bank Stadium", "Caesars Superdome", "State Farm Stadium")


def add_game_conditions(games, season):
    """Weather at kickoff for each outdoor NFL game this week (Watch guide, player card, lineup check): temperature,
    wind and gusts, rain and snow over the game's first 3 hours, from Open-Meteo (free, no key), plus the condition ESPN
    reports (AccuWeather's text, e.g. "Showers"), which catches rain the hourly numbers can miss. The stadium comes
    from ESPN's scoreboard: domes and roofed stadiums get "roof", and a game away from the home team's usual city (a
    neutral site) is placed by looking its city up. Stadiums and forecasts carry over between builds; forecasts
    refresh about hourly (every 30 minutes on game day) until kickoff. Best effort: any failure leaves the
    conditions out, or as the previous build had them."""
    try:
        prev = {g["id"]: g for g in (live_site_file("%d.js" % season) or {}).get("nflGames", [])}
        now = time.time()
        for g in games:
            for k in ("venue", "roof", "wx", "wxAt", "loc", "sky"):
                if (prev.get(g["id"]) or {}).get(k) is not None:
                    g[k] = prev[g["id"]][k]
        # stadiums: ESPN's scoreboard for each day with a game not placed yet (one request per day, once a week)
        boards, fetched = {}, set()  # ESPN scoreboard events by game id, one request per day (stadiums, reported conditions)
        day_of = lambda g: dt.datetime.fromisoformat(g["date"]).astimezone(ET_ZONE).strftime("%Y%m%d")  # noqa: E731

        def load_boards(gs):
            for day in sorted({day_of(g) for g in gs} - fetched)[:5]:
                fetched.add(day)
                url = "https://site.api.espn.com/apis/site/v2/sports/football/nfl/scoreboard?dates=" + day
                with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "espn-league-site"}), timeout=6) as r:
                    boards.update({str(e["id"]): e for e in json.load(r).get("events", [])})

        need = [g for g in games if "venue" not in g and g.get("date")]
        load_boards(need)
        venues = {k: ((e.get("competitions") or [{}])[0].get("venue") or {}) for k, e in boards.items()}
        if need:
            for g in need:
                v = venues.get(str(g["id"]))
                if not v:
                    continue
                g["venue"] = v.get("fullName") or ""
                g["roof"] = bool(v.get("indoor")) or any(x in g["venue"] for x in ROOFED)
                city = (v.get("address") or {}).get("city") or ""
                if g["roof"]:
                    continue
                home = OUTDOOR.get(g["home"])
                g["loc"] = list(home[:2]) if home and city == home[2] else (_geocode(city) if city else None)
        # forecasts: outdoor games from 6 hours ago to 7 days out, older than an hour (30 minutes on game day)
        todo = []
        for g in games:
            if g.get("roof") or not g.get("loc") or not g.get("date") or g.get("tbd"):
                continue
            at = dt.datetime.fromisoformat(g["date"]).timestamp()
            fresh = 1800 if at - now < 12 * 3600 else 3600
            if -4 * 3600 < at - now < 7 * 86400 and now - (g.get("wxAt") or 0) > fresh:
                todo.append(g)
        # ESPN's reported condition (AccuWeather's text, e.g. "Showers") for the same games: it catches rain the
        # hourly numbers miss. ESPN drops it once a game is final, so the last one seen is kept.
        try:
            load_boards(todo)
            for g in todo:
                w = (boards.get(str(g["id"])) or {}).get("weather") or {}
                if w.get("displayValue"):
                    g["sky"] = w["displayValue"][:40]
        except Exception as e:  # noqa: BLE001
            print("  game conditions (ESPN): skipped (%s)" % e)
        if todo:
            q = "latitude=%s&longitude=%s" % (",".join(str(g["loc"][0]) for g in todo), ",".join(str(g["loc"][1]) for g in todo))
            url = ("https://api.open-meteo.com/v1/forecast?%s&hourly=temperature_2m,precipitation_probability,rain,snowfall,"
                   "wind_speed_10m,wind_gusts_10m&temperature_unit=fahrenheit&wind_speed_unit=mph&precipitation_unit=inch"
                   "&timezone=GMT&past_days=1&forecast_days=8" % q)
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "espn-league-site"}), timeout=8) as r:
                res = json.load(r)
            res = res if isinstance(res, list) else [res]
            for g, w in zip(todo, res):
                h = w.get("hourly") or {}
                times = h.get("time") or []
                k0 = dt.datetime.fromisoformat(g["date"]).astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:00")
                if k0 not in times:
                    continue
                i = times.index(k0)
                span = range(i, min(i + 3, len(times)))
                pick = lambda key, f: f((h.get(key) or [None] * len(times))[j] or 0 for j in span)  # noqa: E731
                g["wx"] = {"t": round((h.get("temperature_2m") or [0])[i] or 0), "wind": round(pick("wind_speed_10m", max)),
                           "gust": round(pick("wind_gusts_10m", max)), "pp": round(pick("precipitation_probability", max)),
                           "rain": round(pick("rain", sum), 2), "snow": round(pick("snowfall", sum), 2)}
                g["wxAt"] = int(now)
    except Exception as e:  # noqa: BLE001 - optional, never break the build
        print("  game conditions: skipped (%s)" % e)
    return games


def _geocode(city):
    """A city's coordinates from Open-Meteo's free geocoder (for neutral-site games), or None."""
    try:
        url = "https://geocoding-api.open-meteo.com/v1/search?count=1&name=" + urllib.parse.quote(city)
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "espn-league-site"}), timeout=5) as r:
            res = (json.load(r).get("results") or [None])[0]
        return [round(res["latitude"], 3), round(res["longitude"], 3)] if res else None
    except Exception:  # noqa: BLE001
        return None


def stat_line(player, season, source, period=0, split=0):
    """ESPN stat line. source 1 = projection, 0 = actual. period 0 + split 0 = whole (rest of) season."""
    for s in player.get("stats", []):
        if (s.get("statSourceId") == source and s.get("seasonId") == season
                and s.get("scoringPeriodId") == period and s.get("statSplitTypeId") == split):
            return s
    return {}


POOL_SOURCE = {}  # season -> "league" or "public" (where the player pool came from this build)


def weekly_proj(player, season):
    """ESPN's projection for each NFL week it has published (week -> points), for weekly lineups and byes."""
    out = {}
    for s in player.get("stats", []):
        if s.get("statSourceId") == 1 and s.get("seasonId") == season and s.get("statSplitTypeId") == 1 and s.get("scoringPeriodId"):
            out[s["scoringPeriodId"]] = s.get("appliedTotal") or 0.0
    return out


def scale_public_pool(pool, main, season):
    """The public list scores players with ESPN's standard PPR, not this league's rules. Put its projections on the
    league's scale: per position, the median ratio of the league's own season projection to the public one, measured
    on rostered players in both (each build, so it follows the scoring settings)."""
    league = {}
    for t in main["teams"]:
        for en in (t.get("roster") or {}).get("entries", []):
            pl = en["playerPoolEntry"]["player"]
            league[pl["id"]] = (POS.get(pl.get("defaultPositionId")), stat_line(pl, season, 1).get("appliedTotal") or 0.0)
    ratios = defaultdict(list)
    for e in pool:
        pid = e["player"]["id"]
        pub = stat_line(e["player"], season, 1).get("appliedTotal") or 0.0
        if pid in league and league[pid][1] > 0 and pub > 5:
            ratios[league[pid][0]].append(league[pid][1] / pub)
    scale = {pos: sorted(xs)[len(xs) // 2] for pos, xs in ratios.items() if len(xs) >= 5}
    for e in pool:
        k = scale.get(POS.get(e["player"].get("defaultPositionId")))
        if not k:
            continue
        for st in e["player"].get("stats", []):
            if st.get("statSourceId") == 1:
                for f in ("appliedTotal", "appliedAverage"):
                    if st.get(f):
                        st[f] *= k
    print("  player pool: public projections scaled to league scoring %s" % {p: round(v, 2) for p, v in sorted(scale.items())}, flush=True)


def player_pool(season, rostered=None):
    """The top 1000 players by ownership with ESPN's projections. From the league (its own scoring) when that works;
    ESPN's league endpoint has been returning an empty list, so then ESPN's public player list instead (standard PPR
    scoring, close to the league's), with who's rostered taken from the league's own rosters."""
    filt = json.dumps({"players": {"filterSlotIds": {"value": [0, 2, 4, 6, 16, 17]}, "limit": 1000,
                                   "sortPercOwned": {"sortPriority": 1, "sortAsc": False}}})
    raw = fetch(season, params=[("view", "kona_player_info")], headers={"X-Fantasy-Filter": filt}).get("players", [])
    pool = [e for e in raw if e.get("player")]
    POOL_SOURCE[season] = "league"
    if len(pool) < 50:  # empty, or entries without player details
        print("  player pool: league list gave %d entries, %d with player details" % (len(raw), len(pool)), flush=True)
        try:
            url = "https://lm-api-reads.fantasy.espn.com/apis/v3/games/ffl/seasons/%d/segments/0/leaguedefaults/3?view=kona_player_info" % season
            req = urllib.request.Request(url, headers={"X-Fantasy-Filter": filt, "User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=30) as r:
                pool = json.load(r).get("players", [])
            POOL_SOURCE[season] = "public"
            for e in pool:  # the public list doesn't know this league: mark who's on a roster here
                e["onTeamId"] = (rostered or {}).get((e.get("player") or {}).get("id"), 0)
                e["status"] = "ONTEAM" if e["onTeamId"] else "FREEAGENT"
            print("  player pool: league list empty, using ESPN's public list (%d players)" % len(pool), flush=True)
        except Exception as e:  # noqa: BLE001 - optional
            print("  player pool: public list failed too (%s)" % e, flush=True)
    return pool


def player_info(season, ids):
    if not ids:
        return {}
    filt = json.dumps({"players": {"filterIds": {"value": list(ids)}}})
    out = {}
    for e in fetch(season, params=[("view", "kona_player_info")], headers={"X-Fantasy-Filter": filt}).get("players", []):
        p = e["player"]
        out[p["id"]] = {"name": p["fullName"], "pos": POS.get(p.get("defaultPositionId"), "?"),
                        "team": PRO.get(p.get("proTeamId"), ""),
                        "pts": stat_line(p, season, 0).get("appliedTotal") or 0.0}
    return out


def download_logo(season, team_id, url):
    """Custom ESPN logos need the login cookies, so they're saved next to the site."""
    if not url:
        return ""
    try:
        req = urllib.request.Request(url, headers={"Cookie": _cookie(), "User-Agent": "espn-league-site"})
        with urllib.request.urlopen(req, timeout=20) as r:
            ctype = r.headers.get("Content-Type", "")
            ext = ".png" if "png" in ctype else ".svg" if "svg" in ctype else ".gif" if "gif" in ctype else ".jpg"
            name = "%d-team-%d%s" % (season, team_id, ext)
            with open(os.path.join(LOGO_DIR, name), "wb") as f:
                f.write(r.read())
        return "logos/" + name
    except Exception as e:  # keep going; the site falls back to initials
        print("  logo for team %d failed: %s" % (team_id, e))
        return ""


# ---------------------------------------------------------------- members

def member_directory(seasons):
    """Every member who has ever been in the league, keyed by ESPN account id (stable across seasons,
    unlike team slots, which ESPN reuses when someone leaves and a new manager joins)."""
    raw = {}
    for season in seasons:
        for m in fetch(season, params=[("view", "mTeam")]).get("members", []):
            raw.setdefault(m["id"], m)
    first_counts = defaultdict(int)
    for m in raw.values():
        first_counts[(m.get("firstName") or "").strip().lower()] += 1
    names = {}
    for mid, m in raw.items():
        first, last = (m.get("firstName") or "").strip(), (m.get("lastName") or "").strip()
        if not first:
            names[mid] = m.get("displayName") or "Manager"
        elif first_counts[first.lower()] > 1 and last:
            names[mid] = "%s %s." % (first, last[0])
        else:
            names[mid] = first
    return names


# ---------------------------------------------------------------- one season

def player_row(entry, season, week):
    ppe = entry["playerPoolEntry"]
    p = ppe["player"]
    actual = stat_line(p, season, 0, week, 1) or None
    if actual is None:
        for s in p.get("stats", []):
            if s.get("statSourceId") == 0 and s.get("scoringPeriodId") == week and s.get("seasonId") == season:
                actual = s
    pts = (actual or {}).get("appliedTotal")
    injury = p.get("injuryStatus")
    game = (actual or {}).get("externalId")  # the NFL game he played in that week (Monday-night record book)
    return {"_game": str(game) if game and str(game).isdigit() else None,
        "id": p["id"], "name": p["fullName"],
        "pos": POS.get(p.get("defaultPositionId"), "?"),
        "team": PRO.get(p.get("proTeamId"), ""),
        "slot": SLOT.get(entry["lineupSlotId"], "BE"),
        "slotOrder": SLOT_ORDER.get(entry["lineupSlotId"], 9),
        "pts": round(pts if pts is not None else ppe.get("appliedStatTotal") or 0, 2),
        "injury": injury if injury not in (None, "ACTIVE", "NORMAL") else None,
    }


# Raw stats kept for the player stat panel (everything that scores is kept too, see week_stats).
STAT_LINE_IDS = {0, 1, 3, 4, 19, 20, 23, 24, 25, 26, 42, 43, 44, 53, 58, 62, 72, 74, 75, 77, 78, 80, 81, 83, 84, 86, 87,
                 95, 96, 97, 98, 99, 101, 102, 103, 104, 120, 127}


def week_stats(entry, season, week):
    """A player's real stats for one week and the fantasy points each one earned under this league's scoring."""
    p = entry["playerPoolEntry"]["player"]
    for s in p.get("stats", []):
        if s.get("statSourceId") == 0 and s.get("scoringPeriodId") == week and s.get("seasonId") == season:
            return _stat_blob(s)
    return None


def _stat_blob(s):
    applied = {k: round(v, 2) for k, v in (s.get("appliedStats") or {}).items() if v}
    raw = {k: round(v, 2) for k, v in (s.get("stats") or {}).items() if v and (int(k) in STAT_LINE_IDS or k in applied)}
    return {"r": raw, "a": applied}


def off_lineup_weeks(season, ids, player_stats, on_lineup, last_week):
    """Players on a league roster now: their real stat line for the weeks they weren't on any league lineup (free
    agent or on waivers then), marked "f", so the season player card can show every week he played."""
    ids, added = sorted(ids), 0
    for i in range(0, len(ids), 50):
        filt = json.dumps({"players": {"filterIds": {"value": ids[i:i + 50]},
                                       "filterStatsForTopScoringPeriodIds": {"value": 17, "additionalValue": ["00%d" % season, "10%d" % season]}}})
        for e in fetch(season, params=[("view", "kona_playercard")], headers={"X-Fantasy-Filter": filt}).get("players", []):
            p = e.get("player") or {}
            for s in p.get("stats", []):
                w = s.get("scoringPeriodId") or 0
                if s.get("statSourceId") != 0 or s.get("seasonId") != season or s.get("statSplitTypeId") != 1 \
                        or not 1 <= w <= last_week or (w, p.get("id")) in on_lineup:
                    continue
                player_stats["%d|%d" % (w, p["id"])] = dict(_stat_blob(s), f=1)
                added += 1
    print("  season cards: %d off-lineup weeks for %d rostered players" % (added, len(ids)), flush=True)


CAREER_DIR = os.path.join(DATA_DIR, "career")
CAREER_CACHE = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".cache", "career")


def weekly_lines(season, ids, last_week):
    """Every weekly stat line ESPN has for these players in a season: {"week|pid": {"r", "a", "t": NFL team}}."""
    got, ids = {}, sorted(ids)
    for i in range(0, len(ids), 50):
        filt = json.dumps({"players": {"filterIds": {"value": ids[i:i + 50]},
                                       "filterStatsForTopScoringPeriodIds": {"value": 17, "additionalValue": ["00%d" % season, "10%d" % season]}}})
        for e in fetch(season, params=[("view", "kona_playercard")], headers={"X-Fantasy-Filter": filt}).get("players", []):
            p = e.get("player") or {}
            for s in p.get("stats", []):
                w = s.get("scoringPeriodId") or 0
                if s.get("statSourceId") != 0 or s.get("seasonId") != season or s.get("statSplitTypeId") != 1 or not 1 <= w <= last_week:
                    continue
                got["%d|%d" % (w, p["id"])] = dict(_stat_blob(s), t=PRO.get(s.get("proTeamId"), ""))
    return got


PRE_LEAGUE_FROM = 2018  # ESPN's weekly player stats start here (2017 and earlier: 404)


def rescore(stats_raw, scoring, dst):
    """A stat line in this league's points: {stat id: points}. scoring = settings["scoring"] ({stat, pts, dst})."""
    out = {}
    for it in scoring:
        v = stats_raw.get(str(it["stat"]))
        pts = it["dst"] if dst and it["dst"] is not None else it["pts"]
        if v and pts:
            out[str(it["stat"])] = v * pts
    return out


def public_weekly_lines(season, ids, scoring, last_week=17):
    """Weekly lines from ESPN's public player endpoint (no league login), for seasons before the league existed,
    scored with the league's rules: {"week|pid": {"r", "a", "t": NFL team}}. Re-scoring ESPN's raw stats this way
    matched 150 of 150 sampled league box scores exactly."""
    got, ids = {}, sorted(ids)
    url = "https://lm-api-reads.fantasy.espn.com/apis/v3/games/ffl/seasons/%d/segments/0/leaguedefaults/3?view=kona_playercard" % season
    for i in range(0, len(ids), 50):
        filt = json.dumps({"players": {"filterIds": {"value": ids[i:i + 50]},
                                       "filterStatsForTopScoringPeriodIds": {"value": 17, "additionalValue": ["00%d" % season, "10%d" % season]}}})
        req = urllib.request.Request(url, headers={"User-Agent": "espn-league-site", "X-Fantasy-Filter": filt})
        for e in _get_json(req).get("players", []):
            p = e.get("player") or {}
            dst = p.get("defaultPositionId") == 16
            for s in p.get("stats", []):
                w = s.get("scoringPeriodId") or 0
                if s.get("statSourceId") != 0 or s.get("seasonId") != season or s.get("statSplitTypeId") != 1 or not 1 <= w <= last_week:
                    continue
                s = dict(s, appliedStats=rescore(s.get("stats") or {}, scoring, dst))
                if s["appliedStats"] or s.get("stats"):
                    got["%d|%d" % (w, p["id"])] = dict(_stat_blob(s), t=PRO.get(s.get("proTeamId"), ""))
    return got


def pre_league_lines(first_season, ever, scoring):
    """Seasons before the league (PRE_LEAGUE_FROM to the year before its first): every league player's weekly lines
    and that season's NFL schedule. Finished seasons never change, so each player-season is fetched once and kept in
    .cache/career; a change to the league's scoring rules refetches them all."""
    key = hashlib.sha1(json.dumps(scoring, sort_keys=True).encode()).hexdigest()[:10]
    out, fetched = {}, 0
    for yr in range(PRE_LEAGUE_FROM, first_season):
        path = os.path.join(CAREER_CACHE, "pre-%d.json" % yr)
        try:
            cache = json.load(open(path))
        except (OSError, ValueError):
            cache = {}
        if cache.get("scoring") != key:
            cache = {}
        have, lines, opp = set(cache.get("ids") or []), cache.get("lines") or {}, cache.get("opp")
        need = sorted(ever - have)
        try:
            if need:
                lines.update(public_weekly_lines(yr, need, scoring))
                have.update(need)
                fetched += len(need)
            if not opp:
                opp = opponent_games(yr)
            if need or not cache.get("opp"):
                with open(path, "w") as f:
                    json.dump({"scoring": key, "ids": sorted(have), "lines": lines, "opp": opp}, f, separators=(",", ":"))
        except Exception as e:  # noqa: BLE001 - optional
            print("  career cards: %d (before the league) skipped (%s)" % (yr, e), flush=True)
        out[yr] = {"lines": lines, "opp": opp or {}}
    return out, fetched


def season_pool(season, limit=400):
    """A season's top fantasy scorers at QB/RB/WR/TE/K/D/ST, from ESPN's public player list (default scoring):
    {player id: [name, position]}. The top 400 reaches down to ~30 points, so anyone fantasy-relevant is in it."""
    filt = json.dumps({"players": {"filterSlotIds": {"value": [0, 2, 4, 6, 17, 16]}, "filterStatsForSourceIds": {"value": [0]},
                                   "filterStatsForSplitTypeIds": {"value": [0]}, "limit": limit,
                                   "sortAppliedStatTotal": {"sortAsc": False, "sortPriority": 1, "value": "00%d" % season}}})
    url = "https://lm-api-reads.fantasy.espn.com/apis/v3/games/ffl/seasons/%d/segments/0/leaguedefaults/3?view=kona_player_info" % season
    req = urllib.request.Request(url, headers={"User-Agent": "espn-league-site", "X-Fantasy-Filter": filt})
    out = {}
    for e in _get_json(req).get("players", []):
        p = e.get("player") or {}
        if p.get("defaultPositionId") in POS and p.get("id"):
            out[p["id"]] = [p.get("fullName", ""), POS[p["defaultPositionId"]]]
    return out


def career_pool(seasons, current):
    """Every player the career card covers beyond league players: each season's top scorers since 2018, so a player
    who never made a league roster (or retired before the league began) can still be looked up. Finished seasons are
    cached for good; the current one is refreshed daily."""
    pool = {}
    for yr in seasons:
        path = os.path.join(CAREER_CACHE, "pool-%d.json" % yr)
        try:
            cache = json.load(open(path))
        except (OSError, ValueError):
            cache = {}
        if not cache.get("players") or (yr == current and time.time() - cache.get("at", 0) > 24 * 3600):
            try:
                cache = {"at": time.time(), "players": season_pool(yr)}
                with open(path, "w") as f:
                    json.dump(cache, f, separators=(",", ":"))
            except Exception as e:  # noqa: BLE001 - optional: fall back to the last copy
                print("  career cards: player list for %d skipped (%s)" % (yr, e), flush=True)
        for pid, np in (cache.get("players") or {}).items():
            pool[int(pid)] = np
    return pool


def write_careers(built, stats_by_season):
    """data/career/<player id>.json for every player who's ever been on a league lineup (the career card).

    The weeks he wasn't on a league lineup need ESPN's per-player weekly lines, which are cached in .cache/career
    (kept between builds by the workflow): a finished season is fetched once per player, the current season again
    when a new week is final or the copy is 3 hours old. Optional: any failure leaves the cards without those weeks."""
    os.makedirs(CAREER_CACHE, exist_ok=True)
    league_ids = {p["id"] for d in built for w in d["weeks"] for g in w["games"] for s in g["sides"] for p in s.get("lineup") or []}
    seasons = sorted(d["league"]["season"] for d in built)
    pool = career_pool(range(PRE_LEAGUE_FROM, seasons[-1] + 1), seasons[-1])
    ever = league_ids | set(pool)
    free, fetched = {}, 0
    for data in built:
        lg, yr = data["league"], data["league"]["season"]
        last = lg["finalWeek"] if lg["over"] else max([w["week"] for w in data["weeks"] if w.get("final")] + [lg["currentWeek"]])
        path = os.path.join(CAREER_CACHE, "%d.json" % yr)
        try:
            cache = json.load(open(path))
        except (OSError, ValueError):
            cache = {}
        stale = not lg["over"] and (cache.get("last") != last or time.time() - cache.get("at", 0) > 3 * 3600)
        have = set() if stale else set(cache.get("ids") or [])
        lines = {} if stale else cache.get("lines") or {}
        need = sorted(ever - have)
        if need:
            try:
                lines.update(weekly_lines(yr, need, last))
                have.update(need)
                fetched += len(need)
                with open(path, "w") as f:
                    json.dump({"last": last, "at": time.time(), "ids": sorted(have), "lines": lines}, f, separators=(",", ":"))
            except Exception as e:  # noqa: BLE001 - optional
                print("  career cards: %d weekly lines skipped (%s)" % (yr, e), flush=True)
        free[yr] = lines
    now = max(built, key=lambda d: d["league"]["season"])
    pre, n = pre_league_lines(min(d["league"]["season"] for d in built), ever, now["settings"]["scoring"])
    fetched += n
    careers = stats.player_careers(built, stats_by_season, free, pre, pool)
    if os.path.isdir(CAREER_DIR):
        for f in os.listdir(CAREER_DIR):
            os.remove(os.path.join(CAREER_DIR, f))
    os.makedirs(CAREER_DIR, exist_ok=True)
    for pid, c in careers.items():
        with open(os.path.join(CAREER_DIR, "%s.json" % pid), "w") as f:
            json.dump(c, f, separators=(",", ":"))
    # the search list: everyone with a card (1 = has been on a league lineup), latest season first for duplicate names
    with open(os.path.join(CAREER_DIR, "index.json"), "w") as f:
        json.dump({pid: [c["n"], c["p"], 1 if int(pid) in league_ids else 0, c["s"][0]["y"], c["s"][-1]["y"]] for pid, c in careers.items()}, f, separators=(",", ":"))
    print("  career cards: %d players (fetched weekly lines for %d player-seasons)" % (len(careers), fetched), flush=True)


def _iso(ms):
    return dt.datetime.fromtimestamp(ms / 1000, dt.timezone.utc).isoformat() if ms else None


def league_settings(settings, teams):
    """The league's rules as ESPN has them, trimmed to what a member would want to look up."""
    ros, sch, sc = settings.get("rosterSettings", {}), settings.get("scheduleSettings", {}), settings.get("scoringSettings", {})
    acq, dr, tr = settings.get("acquisitionSettings", {}), settings.get("draftSettings", {}), settings.get("tradeSettings", {})
    fin = settings.get("financeSettings", {})
    slots = [{"slot": SLOT.get(int(k), str(k)), "count": int(v), "order": SLOT_ORDER.get(int(k), 9)}
             for k, v in ros.get("lineupSlotCounts", {}).items() if int(v) > 0]
    slots.sort(key=lambda x: x["order"])
    limits = {POS[int(k)]: int(v) for k, v in ros.get("positionLimits", {}).items() if int(k) in POS and int(v) > 0}
    scoring = []
    for i in sc.get("scoringItems", []):
        dst = (i.get("pointsOverrides") or {}).get("16")
        if abs(i.get("points", 0)) >= 1000 or (dst is not None and abs(dst) >= 1000):
            continue  # ESPN placeholders, not real scoring rules
        if i.get("points") or dst:
            scoring.append({"stat": i["statId"], "pts": i.get("points", 0), "dst": dst})
    return {
        "scoringType": sc.get("scoringType"), "rankType": sc.get("playerRankType"),
        "tieRule": sc.get("matchupTieRule"), "tieRuleBy": sc.get("matchupTieRuleBy"), "playoffTieRule": sc.get("playoffMatchupTieRule"),
        "homeBonus": sc.get("homeTeamBonus") or 0,
        "scoring": scoring,
        "slots": slots, "benchUnlimited": bool(ros.get("isBenchUnlimited")), "positionLimits": limits,
        "lockType": ros.get("lineupLocktimeType"), "undroppable": bool(ros.get("isUsingUndroppableList")),
        "regularWeeks": sch.get("matchupPeriodCount"), "playoffTeams": sch.get("playoffTeamCount"),
        "playoffRoundWeeks": sch.get("playoffMatchupPeriodLength"), "reseed": bool(sch.get("playoffReseed")),
        "seedingRule": sch.get("playoffSeedingRule"), "consolation": not sch.get("consolationLadderDisabled"),
        "divisions": [d.get("name") for d in sch.get("divisions", [])],
        "waiverType": acq.get("acquisitionType"), "waiverHours": acq.get("waiverHours"),
        "waiverDays": acq.get("waiverProcessDays") or [], "waiverReset": bool(acq.get("waiverOrderReset")),
        "faab": acq.get("acquisitionBudget") if acq.get("isUsingAcquisitionBudget") else None,
        "acqLimit": acq.get("acquisitionLimit"), "matchupAcqLimit": acq.get("matchupAcquisitionLimit"),
        "draftType": dr.get("type"), "draftDate": _iso(dr.get("date")), "pickSeconds": dr.get("timePerSelection"),
        "auctionBudget": dr.get("auctionBudget") if dr.get("type") == "AUCTION" else None,
        "keepers": dr.get("keeperCount") or 0,
        "draftOrder": [t for t in dr.get("pickOrder") or [] if t in teams],
        "tradeDeadline": _iso(tr.get("deadlineDate")), "tradeReviewHours": tr.get("revisionHours"),
        "vetoVotes": tr.get("vetoVotesRequired"), "tradeMax": tr.get("max"),
        "entryFee": fin.get("entryFee") or 0, "size": settings.get("size"),
    }


def season_status(main, is_current):
    status = main["status"]
    final_week = status.get("finalScoringPeriod") or 17
    over = (not is_current) or status.get("latestScoringPeriod", 0) > final_week
    return status, final_week, over


def build_season(season, is_current, names):
    print("== %d ==" % season, flush=True)
    main = fetch(season, params=[("view", v) for v in ("mTeam", "mRoster", "mSettings", "mStandings", "mMatchupScore")])
    status, final_week, over = season_status(main, is_current)
    settings = main["settings"]
    sched = settings["scheduleSettings"]
    regular = sched["matchupPeriodCount"]
    matchup_periods = sorted(int(k) for k in sched.get("matchupPeriods", {}) or {}) or list(range(1, final_week + 1))
    current_week = status["currentMatchupPeriod"] if not over else matchup_periods[-1]
    latest = status["latestScoringPeriod"] if not over else final_week
    slot_counts = {int(k): int(v) for k, v in settings["rosterSettings"]["lineupSlotCounts"].items() if int(v) > 0}

    # -- player pool: position ranks (rest of season now; final finish for past seasons)
    pool = player_pool(season, {en["playerId"]: t["id"] for t in main["teams"] for en in (t.get("roster") or {}).get("entries", [])})
    if POOL_SOURCE.get(season) == "public" and not over:
        try:
            scale_public_pool(pool, main, season)
        except Exception as e:  # noqa: BLE001 - optional
            print("  player pool: scaling skipped (%s)" % e, flush=True)
    by_pos, best_fa = defaultdict(list), {}
    actual = {}  # season points so far (or final) for everyone in the pool: draft review & rankings
    for e in pool:
        p = e["player"]
        pos = POS.get(p.get("defaultPositionId"), "?")
        actual[p["id"]] = {"name": p["fullName"], "pos": pos, "team": PRO.get(p.get("proTeamId"), ""),
                           "pts": stat_line(p, season, 0).get("appliedTotal") or 0.0}
        line = stat_line(p, season, 1) if not over else stat_line(p, season, 0)
        total = line.get("appliedTotal") or 0.0
        if total > 0:
            by_pos[pos].append((total, p["id"]))
            if not over and not e.get("onTeamId") and total > best_fa.get(pos, (0, 0))[0]:
                best_fa[pos] = (total, line.get("appliedAverage") or 0.0)
    pos_rank = {pid: i + 1 for rows in by_pos.values() for i, (_, pid) in enumerate(sorted(rows, reverse=True))}
    pool_player = {e["player"]["id"]: e["player"] for e in pool if e.get("player")}  # weekly projections for rosters

    # -- teams
    teams = {}
    for t in main["teams"]:
        rec = t["record"]["overall"]
        roster = []
        for e in t["roster"]["entries"]:
            row = player_row(e, season, latest)
            pl = e["playerPoolEntry"]["player"]
            del row["pts"]
            if over:
                row["seasonPts"] = round(stat_line(pl, season, 0).get("appliedTotal") or 0.0, 1)
                row["posRank"] = pos_rank.get(row["id"])
            else:
                line = stat_line(pl, season, 1)
                row["ros"] = round(line.get("appliedTotal") or 0.0, 1)
                row["rosRank"] = pos_rank.get(row["id"])
                row["_sim"] = {"rosTotal": line.get("appliedTotal") or 0.0, "rosAvg": line.get("appliedAverage") or 0.0, "weekly": weekly_proj(pl, season) or weekly_proj(pool_player.get(row["id"], {}), season),
                               "seasonAvg": stat_line(pl, season, 0).get("appliedAverage") or 0.0,
                               "injury": row["injury"], "proTeam": pl.get("proTeamId")}
            roster.append(row)
        roster.sort(key=lambda r: (r["slotOrder"], r.get("rosRank") or r.get("posRank") or 999))
        owners = t.get("owners", [])
        teams[t["id"]] = {
            "id": t["id"], "name": t["name"].strip(), "abbrev": t.get("abbrev", ""),
            "owners": owners, "manager": " & ".join(names.get(o, "Manager") for o in owners) or "Manager",
            "logo": download_logo(season, t["id"], t.get("logo", "")),
            "wins": rec["wins"], "losses": rec["losses"], "ties": rec["ties"],
            "pf": round(rec["pointsFor"], 2), "pa": round(rec["pointsAgainst"], 2),
            "streak": "%s%d" % ((rec.get("streakType") or " ")[0], rec.get("streakLength") or 0),
            "seed": t.get("playoffSeed"),
            "finalRank": t.get("rankCalculatedFinal") or None if over else None,
            "roster": roster,
        }
    for i, t in enumerate(sorted(teams.values(), key=lambda t: (-(t["wins"] + t["ties"] / 2), -t["pf"]))):
        t["standing"] = i + 1

    # -- matchups with box scores
    weeks = []
    names_seen = {}
    player_stats = {}  # "week|player id" -> {r: raw stats, a: points per stat}; written to its own file
    on_lineup = set()  # (week, player id) for every player on a league lineup that week
    for w in [p for p in matchup_periods if p <= current_week]:
        print("  week %d" % w, flush=True)
        data = fetch(season, params=[("view", "mMatchupScore"), ("view", "mBoxscore"), ("scoringPeriodId", w)])
        games = []
        for m in data["schedule"]:
            if m["matchupPeriodId"] != w:
                continue
            tier = m.get("playoffTierType", "NONE")
            g = {"id": m["id"], "winner": m.get("winner", "UNDECIDED"), "playoff": tier != "NONE",
                 "tier": tier, "sides": []}
            for side in ("home", "away"):
                s = m.get(side)
                if not s:
                    continue
                live = not over and w == current_week and m.get("winner") == "UNDECIDED"
                pts = s.get("totalPointsLive") if live and s.get("totalPointsLive") is not None else s.get("totalPoints", 0)
                entries = (s.get("rosterForCurrentScoringPeriod") or {}).get("entries", [])
                lineup = [player_row(e, season, w) for e in entries]
                # ESPN's pre-game projection for this lineup: the sum of its starters' weekly projections
                projected = 0.0
                week_proj = {}
                for e in entries:
                    week_proj[e["playerId"]] = stat_line(e["playerPoolEntry"]["player"], season, 1, w, 1).get("appliedTotal") or 0.0
                    if e["lineupSlotId"] in (20, 21):
                        continue
                    projected += week_proj[e["playerId"]]
                # autopilot: the lineup ESPN's projections would have started from the same roster (IR excluded),
                # scored with what those players actually did
                auto = None
                if any(week_proj.get(r["id"]) for r in lineup):
                    active = [r for r in lineup if r["slot"] != "IR"]  # not "pool": that's the player list used below
                    auto = round(sum(r["pts"] or 0 for r in stats.best_lineup(active, slot_counts, lambda r: week_proj.get(r["id"], 0.0))), 2)
                # starters who outscored their own pre-game projection (Insights -> Vs. projection)
                starters = [r for r in lineup if r["slot"] not in ("BE", "IR") and week_proj.get(r["id"])]
                beat = [sum(1 for r in starters if (r["pts"] or 0) > week_proj[r["id"]]), len(starters)]
                if not over and w == current_week:
                    for r in lineup:
                        r["proj"] = round(week_proj.get(r["id"], 0.0), 1)
                elif week_proj:  # kept during the build only (manager style, butterfly effect), not written out
                    for r in lineup:
                        r["_proj"] = round(week_proj.get(r["id"], 0.0), 1)
                for e in entries:
                    on_lineup.add((w, e["playerId"]))
                    st = week_stats(e, season, w)
                    if st:
                        player_stats["%d|%d" % (w, e["playerId"])] = st
                lineup.sort(key=lambda r: (r["slotOrder"], -r["pts"]))
                for r in lineup:
                    names_seen[r["id"]] = r
                g["sides"].append({
                    "team": s["teamId"], "pts": round(pts or 0, 2), "projected": round(projected, 2), "auto": auto, "beat": beat,
                    "proj": round(s.get("totalProjectedPointsLive") or 0, 2) if live else None,
                    "winProb": s.get("winProbability") if live else None,
                    "lineup": lineup,
                })
            games.append(g)
        weeks.append({"week": w, "final": over or w < current_week, "playoffs": w > regular, "games": games})

    # -- trades
    trades = current_trades(season, teams, names_seen) if is_current else past_trades(season, weeks, final_week, names_seen)

    data = {
        "league": {"id": main["id"], "name": settings["name"], "season": season, "size": len(teams),
                   "currentWeek": current_week, "regularSeasonWeeks": regular, "finalWeek": final_week,
                   "playoffTeams": sched.get("playoffTeamCount"), "playoffRounds": max(1, final_week - regular),
                   "over": over, "isCurrent": is_current},
        "updated": dt.datetime.now(dt.timezone.utc).isoformat(),
        "teams": list(teams.values()),
        "weeks": weeks,
        "trades": trades,
        "settings": league_settings(settings, teams),
        "nflGames": add_game_conditions(add_real_links(nfl_games(season, current_week), season, {r["name"] for t in teams.values() for r in t["roster"]}), season)
                    if is_current and not over else [],
        # future matchups already on ESPN's schedule (regular season, plus playoff games once they're set)
        "upcoming": [{"week": m["matchupPeriodId"], "teams": [m.get("home", {}).get("teamId"), m.get("away", {}).get("teamId")],
                      "tier": m.get("playoffTierType")}
                     for m in main.get("schedule", []) if not over and m["matchupPeriodId"] > current_week],
        "_stats": player_stats,
    }
    try:  # NFL opponent and kickoff each week (player cards: "vs NYG · Sun 12:00 PM"), by team abbreviation
        data["nflOpp"] = opponent_games(season)
    except Exception as e:  # noqa: BLE001 - optional
        print("  NFL opponents skipped (%s)" % e, flush=True)
    if is_current and not over:
        try:
            off_lineup_weeks(season, {r["id"] for t in teams.values() for r in t["roster"]}, player_stats, on_lineup, latest)
        except Exception as e:  # noqa: BLE001 - optional: the card falls back to league weeks only
            print("  season cards: off-lineup weeks skipped (%s)" % e, flush=True)

    # -- power / position strength
    if not over:
        add_power(data, teams, slot_counts, best_fa, latest, final_week, season)
        add_free_agents(data, pool, season, latest)
        if is_current:
            add_power_moves(data, teams, season)
            data["_graph"] = graph_pool(season, latest)
            add_nfl_usage(data, teams, season, current_week, regular)
    else:
        add_season_strength(data, teams, regular, slot_counts)

    # -- analytics
    luck = stats.all_play_and_luck(data)
    eff, per_week = stats.efficiency(data, slot_counts)
    for tid, t in teams.items():
        t.update(luck.get(tid, {}))
        t.update(eff.get(tid, {}))
    data["recaps"] = stats.weekly_recaps(data, per_week, {tid: t["name"] for tid, t in teams.items()})
    remaining = strength = None
    if is_current and not over and current_week <= regular:
        remaining, strength = add_playoff_odds(data, main, teams, regular, current_week)
    sos = stats.schedule_strength(data, remaining, strength)
    for tid, t in teams.items():
        t["sos"] = sos.get(tid)
    data["trades"] = stats.grade_trades(data, data["trades"])
    data["scheduleSwap"] = stats.schedule_swap(data)
    form = stats.hot_and_cold(data)
    vsproj = stats.vs_projection(data)
    injuries = stats.injury_toll(data, data["_stats"], {PRO.get(tid, ""): wk for tid, wk in bye_weeks(season).items()})
    auto = stats.autopilot(data)
    for tid, t in teams.items():
        t["form"] = form.get(tid)
        t["vsProj"] = vsproj.get(tid)
        t["injuries"] = injuries.get(tid, {"lost": 0.0, "missed": 0, "players": []}) if injuries else None
        t["autopilot"] = auto.get(tid)
    add_draft(data, season, actual, slot_counts)
    # manager style and butterfly effect, from the transaction log (own file, loaded when someone opens them)
    try:
        mv, acts = moves.normalize(tx_log(season, final_week if over else latest).values())
        data["_moves"] = {"style": moves.manager_style(data, mv, acts, data["trades"]), "butterfly": moves.butterfly(data, mv, names_seen)}
    except Exception as e:  # noqa: BLE001 - optional, never break the build
        print("  moves: skipped (%s)" % e)
    data["rulesLab"] = stats.rules_lab(data, data["_stats"], slot_counts)
    try:  # never break the build over the record book's Monday-night numbers
        add_monday_split(data, season)
    except Exception as e:  # noqa: BLE001
        print("  monday split: skipped (%s)" % e)
    if is_current and not over:
        data["gameLogs"] = stats.game_logs(data, data["_stats"])

    for t in teams.values():
        for r in t["roster"]:
            r.pop("slotOrder", None); r.pop("_sim", None); r.pop("_game", None)
    for w in weeks:
        for g in w["games"]:
            for s in g["sides"]:
                for r in s["lineup"]:
                    r.pop("slotOrder", None); r.pop("_proj", None); r.pop("_game", None)
    data["teams"] = sorted(teams.values(), key=lambda t: t["standing"])
    return data


def add_power(data, teams, slot_counts, best_fa, latest, final_week, season):
    """Current season: expected starting-lineup points over the remaining weeks (see power.py)."""
    power_weeks = list(range(latest + 1, final_week + 1)) or [final_week]
    slots = {"QB": slot_counts.get(0, 0), "RB": slot_counts.get(2, 0), "WR": slot_counts.get(4, 0), "TE": slot_counts.get(6, 0)}
    fallback = {pos: best_fa.get(pos, (0, 0))[1] for pos in POWER_POSITIONS}
    byes = bye_weeks(season)
    print("  simulating weeks %d-%d for power..." % (power_weeks[0], power_weeks[-1]), flush=True)
    for t in teams.values():
        sim_players = []
        for r in t["roster"]:
            if r["pos"] not in POWER_POSITIONS:
                continue
            wk, back = power.availability(r["_sim"], power_weeks, latest, 18, byes.get(r["_sim"]["proTeam"]))
            if back and r["_sim"]["rosTotal"] <= 0:
                r["returns"] = back
            sim_players.append({"key": r["id"], "pos": r["pos"], "wk": wk})
            # expected points each week from the current one on (waiver targets; the site skips the current week
            # once its first game has kicked off)
            wk_now, _ = power.availability(r["_sim"], list(range(latest, final_week + 1)), latest, 18, byes.get(r["_sim"]["proTeam"]))
            r["wk"] = {str(w): round(v, 1) for w, v in wk_now.items()}
        total, credit, starts, groups = power.team_power(sim_players, power_weeks, slots, slot_counts.get(23, 0), fallback)
        t["power"] = round(total)
        for r in t["roster"]:
            if r["id"] in credit:
                r["starts"] = round(starts[r["id"]], 1)
                r["credit"] = round(credit[r["id"]], 1)  # expected lineup points he adds (Why you moved)
        # position bars: each position group rated on the same spots for every team (power.group_spots)
        t["posPower"] = {k: round(groups.get(k, 0.0), 1) for k in POWER_POSITIONS}
    add_bye_crunch(teams, slots, slot_counts, power_weeks, latest, byes)
    rank_positions(teams)
    for i, t in enumerate(sorted(teams.values(), key=lambda t: -t["power"])):
        t["powerRank"] = i + 1
    data["league"]["powerWeeks"] = [power_weeks[0], power_weeks[-1]]


_LIVE = {}


def add_nfl_usage(data, teams, season, current_week, regular):
    """Usage, role and practice-report data from nflverse (nfldata.py), matched to ESPN ids. Optional: a download
    failure only leaves it out."""
    try:
        wanted = {r["id"] for t in teams.values() for r in t["roster"]} | {f["id"] for f in data.get("freeAgents", [])}
        nfl, practice = nfldata.build(season, wanted, data["weeks"], current_week, regular, live_site_file("practice.json"))
    except Exception as e:  # noqa: BLE001
        print("  nflverse data skipped (%s)" % e)
        return
    if nfl:
        data["nfl"] = nfl
        data["_practice"] = practice
        print("  nflverse: %d players, %d teams, %d on this week's injury report" % (len(nfl["players"]), len(nfl["teams"]), len(practice["players"])))


def live_site_file(name):
    """A data file as the live site has it right now (the previous build), or None."""
    if name in _LIVE:
        return _LIVE[name]
    _LIVE[name] = _live_site_file(name)
    return _LIVE[name]


def _live_site_file(name):
    try:
        req = urllib.request.Request(LIVE_SITE + name + "?t=%d" % time.time(), headers={"User-Agent": "espn-league-site"})
        with urllib.request.urlopen(req, timeout=20) as r:
            text = r.read().decode("utf-8")
        if name.endswith(".json"):
            return json.loads(text)
        return json.loads(text[text.index("]=") + 2:].rstrip().rstrip(";"))
    except Exception as e:
        print("  couldn't read the live %s (%s); starting fresh" % (name, e))
        return None


def power_snapshot(data, teams):
    return {"start": data["league"]["powerWeeks"][0], "at": data["updated"],
            "teams": {str(tid): {"power": t["power"], "rank": t["powerRank"],
                                 "players": {str(r["id"]): [r["name"], r["pos"], r.get("credit", 0.0), r.get("injury"), r.get("ros", 0.0)]
                                             for r in t["roster"] if r["pos"] in POWER_POSITIONS}}
                      for tid, t in teams.items()}}


def add_power_moves(data, teams, season):
    """Why each team's power value moved since the current power window started (about once a week, when the week
    being played drops out of it): per player, the change in expected lineup points he adds (power credit), split
    into injuries (his injury status changed), roster moves (added / dropped / traded), projection changes (his
    rest-of-season projection moved 3+ points) and lineup reshuffles (players whose own outlook didn't change but who
    start more or less often because of the others). The baseline is the first build of the window, carried from build
    to build through the published data file."""
    prev = live_site_file("%d.js" % season)
    base = (prev or {}).get("powerBase")
    if not base or base.get("start") != data["league"]["powerWeeks"][0]:
        base = power_snapshot(data, teams)
    data["powerBase"] = base
    owner_then = {pid: tid for tid, b in base["teams"].items() for pid in b["players"]}
    owner_now = {str(r["id"]): str(tid) for tid, t in teams.items() for r in t["roster"]}
    for tid, t in teams.items():
        b = base["teams"].get(str(tid))
        if not b:
            continue
        now = {str(r["id"]): r for r in t["roster"] if r["pos"] in POWER_POSITIONS}
        injury, moves, proj, reshuffle = [], [], [], 0.0
        for pid, r in now.items():
            c = r.get("credit", 0.0)
            if pid not in b["players"]:
                if c >= 0.5:
                    moves.append({"n": r["name"], "pts": round(c, 1), "how": "traded for" if owner_then.get(pid, str(tid)) != str(tid) else "added"})
                continue
            name, pos, c0, inj0, ros0 = b["players"][pid]
            d = c - c0
            if abs(d) < 0.5:
                continue
            if (r.get("injury") or None) != (inj0 or None):
                injury.append({"n": r["name"], "pts": round(d, 1), "status": r.get("injury") or "ACTIVE", "was": inj0 or "ACTIVE"})
            elif abs((r.get("ros") or 0) - (ros0 or 0)) >= 3:
                proj.append({"n": r["name"], "pts": round(d, 1), "ros": round((r.get("ros") or 0) - (ros0 or 0), 1)})
            else:
                reshuffle += d
        for pid, row in b["players"].items():
            if pid not in now and row[2] >= 0.5:
                moves.append({"n": row[0], "pts": round(-row[2], 1), "how": "traded away" if pid in owner_now else "dropped"})
        diff = t["power"] - b["power"]
        explained = sum(x["pts"] for x in injury + moves + proj) + reshuffle
        by = lambda xs: sorted(xs, key=lambda x: -abs(x["pts"]))
        t["moved"] = {"since": base["at"], "power0": b["power"], "rank0": b["rank"], "diff": round(diff),
                      "injury": by(injury), "moves": by(moves), "proj": by(proj),
                      "reshuffle": round(reshuffle, 1), "other": round(diff - explained, 1)}


def graph_pool(season, latest, size=220):
    """Guess the graph (Games): the most-owned QBs, RBs, WRs and TEs with their fantasy points (league scoring) in
    every completed week. The worker picks each week's three puzzles from this file (data/graph.json). The weekly
    points of completed weeks don't change, so the live copy is reused until another week is complete. A week counts
    as complete once its last NFL game is over (6 hours after the last kickoff), not when ESPN rolls the league over
    on Wednesday: the games open the next week on Monday night, and that week's graphs should include the last one."""
    through = latest if week_over(season, latest) else latest - 1
    if through < 3:
        return None
    prev = live_site_file("graph.json")
    if prev and prev.get("season") == season and prev.get("through") == through:
        return prev
    filt = json.dumps({"players": {"filterSlotIds": {"value": [0, 2, 4, 6]}, "limit": size,
                                   "sortPercOwned": {"sortPriority": 1, "sortAsc": False},
                                   "filterStatsForTopScoringPeriodIds": {"value": 18, "additionalValue": ["00%d" % season]}}})
    players = []
    for e in fetch(season, params=[("view", "kona_player_info")], headers={"X-Fantasy-Filter": filt}).get("players", []):
        p = e.get("player") or {}
        pos = POS.get(p.get("defaultPositionId"))
        if pos not in POWER_POSITIONS:
            continue
        wk = {}
        for st in p.get("stats", []):
            if (st.get("statSourceId") == 0 and st.get("statSplitTypeId") == 1 and st.get("seasonId") == season
                    and 1 <= (st.get("scoringPeriodId") or 0) <= through):
                wk[st["scoringPeriodId"]] = round(st.get("appliedTotal") or 0.0, 1)
        if len(wk) >= 3:
            players.append({"id": p["id"], "n": p["fullName"], "pos": pos, "w": [wk.get(w) for w in range(1, through + 1)]})
    print("  guess the graph: %d players through week %d" % (len(players), through))
    return {"season": season, "through": through, "made": dt.datetime.now(dt.timezone.utc).isoformat(), "players": players}


def add_free_agents(data, pool, season, latest, per_pos=25):
    """Unrostered players (free agents and players on waivers) with their expected points each week left, the same
    way roster players are projected for power (ESPN's rest-of-season projection, byes, injuries). My team compares
    them with the claimed team's lineup to suggest pickups."""
    pw = data["league"].get("powerWeeks")
    if not pw:
        return
    pool = [e for e in pool if e.get("player")]  # ESPN occasionally returns an entry with no player
    weeks = list(range(latest, pw[1] + 1))
    # diagnostics (counts only): which step the free-agent list loses players at
    free = [e for e in pool if not e.get("onTeamId")]
    skill_free = [e for e in free if POS.get(e["player"].get("defaultPositionId")) in POWER_POSITIONS]
    with_proj = [e for e in skill_free if (stat_line(e["player"], season, 1).get("appliedTotal") or 0) > 0]
    print("  free agents: pool %d, unrostered %d, unrostered QB/RB/WR/TE %d, with a projection %d; weeks %s; statuses %s"
          % (len(pool), len(free), len(skill_free), len(with_proj), weeks,
             dict(Counter(e.get("status") for e in pool).most_common(4))), flush=True)
    if skill_free:
        st = skill_free[0]["player"].get("stats", [])
        print("  free agents: first one's stat kinds %s" % sorted({(x.get("statSourceId"), x.get("seasonId"), x.get("scoringPeriodId"), x.get("statSplitTypeId")) for x in st})[:12], flush=True)
    rost_k = [e for e in pool if e.get("onTeamId") and POS.get(e["player"].get("defaultPositionId")) in ("K", "D/ST")]
    print("  player pool: %d rostered K/DST, %d with weekly projections" % (len(rost_k), sum(1 for e in rost_k if weekly_proj(e["player"], season))), flush=True)
    data["league"]["waiverWeeks"] = [latest, pw[1]]
    byes = bye_weeks(season)
    by_pos = defaultdict(list)
    for e in pool:
        if e.get("onTeamId"):
            continue
        p = e["player"]
        pos = POS.get(p.get("defaultPositionId"))
        if pos not in POWER_POSITIONS:
            continue
        line = stat_line(p, season, 1)
        sim = {"rosTotal": line.get("appliedTotal") or 0.0, "rosAvg": line.get("appliedAverage") or 0.0, "weekly": weekly_proj(p, season),
               "seasonAvg": stat_line(p, season, 0).get("appliedAverage") or 0.0,
               "injury": p.get("injuryStatus"), "proTeam": p.get("proTeamId")}
        wk, back = power.availability(sim, weeks, latest, 18, byes.get(p.get("proTeamId")))
        if not wk:
            continue
        inj = p.get("injuryStatus")
        by_pos[pos].append({
            "id": p["id"], "name": p["fullName"], "pos": pos, "team": PRO.get(p.get("proTeamId"), ""),
            "waivers": e.get("status") == "WAIVERS", "injury": inj if inj not in (None, "ACTIVE", "NORMAL") else None,
            "ros": round(sim["rosTotal"], 1), "pts": round(stat_line(p, season, 0).get("appliedTotal") or 0.0, 1),
            "bye": byes.get(p.get("proTeamId")), "wk": {str(w): round(v, 1) for w, v in wk.items()},
        })
    data["freeAgents"] = [x for pos in POWER_POSITIONS for x in sorted(by_pos[pos], key=lambda x: -sum(x["wk"].values()))[:per_pos]]

    # kickers and defenses: ESPN's matchup-based projection for each week (0 = bye), for free agents and for the
    # league's rostered ones, plus each week's opponent, so My team can flag byes and worthwhile streams
    opp = opponents(season)
    def weekly(p):
        # ESPN only publishes the matchup projection for the current week; later weeks use the player's
        # rest-of-season average, with his team's bye week left out
        bye, avg = byes.get(p.get("proTeamId")), stat_line(p, season, 1).get("appliedAverage") or 0.0
        out = {}
        for w in weeks:
            v = stat_line(p, season, 1, w, 1).get("appliedTotal") or 0.0
            if w == bye:
                continue
            if v <= 0 and w > weeks[0]:
                v = avg
            if v > 0:
                out[str(w)] = round(v, 1)
        return out
    by_id = {e["player"]["id"]: e for e in pool}
    kd = defaultdict(list)
    for e in pool:
        p = e["player"]
        pos = POS.get(p.get("defaultPositionId"))
        if pos not in ("K", "D/ST") or e.get("onTeamId"):
            continue
        wk = weekly(p)
        if not wk:
            continue
        inj = p.get("injuryStatus")
        kd[pos].append({"id": p["id"], "name": p["fullName"], "pos": pos, "team": PRO.get(p.get("proTeamId"), ""),
                        "waivers": e.get("status") == "WAIVERS", "injury": inj if inj not in (None, "ACTIVE", "NORMAL") else None,
                        "wk": wk, "opp": {w: o for w, o in opp.get(p.get("proTeamId"), {}).items() if int(w) in weeks}})
    for pos in ("K", "D/ST"):
        data["freeAgents"] += sorted(kd[pos], key=lambda x: -sum(x["wk"].get(str(w), 0) for w in weeks[:3]))[:15]
    print("  free agents: kept %d QB/RB/WR/TE, %d K, %d D/ST; rostered K/DST found in the pool %d"
          % (sum(len(v) for v in by_pos.values()), len(kd["K"]), len(kd["D/ST"]),
             sum(1 for t in data["teams"] for r in t["roster"] if r["pos"] in ("K", "D/ST") and r["id"] in by_id)), flush=True)
    for t in data["teams"]:
        for r in t["roster"]:
            if r["pos"] in ("K", "D/ST") and r["id"] in by_id:
                pl = by_id[r["id"]]["player"]
                r["wk"] = weekly(pl)
                r["opp"] = {w: o for w, o in opp.get(pl.get("proTeamId"), {}).items() if int(w) in weeks}


def add_bye_crunch(teams, slots, slot_counts, weeks, latest, byes):
    """For every week still to play: how much weaker each team's best lineup is than its full-strength one,
    because of byes (and players ESPN expects to miss), and whether it has a kicker / defense that week."""
    flex = slot_counts.get(23, 0)
    no_fill = {pos: 0.0 for pos in POWER_POSITIONS}
    for t in teams.values():
        players = []
        for r in t["roster"]:
            sim = r.get("_sim") or {}
            bye = byes.get(sim.get("proTeam"))
            if r["pos"] in POWER_POSITIONS:
                wk, _ = power.availability(sim, weeks, latest, 18, bye)
                players.append({"id": r["id"], "name": r["name"], "pos": r["pos"], "wk": wk,
                                "avg": max(wk.values()) if wk else sim.get("rosAvg") or 0.0, "bye": bye})
            else:
                players.append({"id": r["id"], "name": r["name"], "pos": r["pos"], "wk": {}, "avg": 0.0, "bye": bye})
        core = [p for p in players if p["pos"] in POWER_POSITIONS and p["avg"] > 0]
        full_pts, full_starters, _ = power.best_lineup([(p["avg"], p["id"], p["pos"]) for p in core], slots, flex, no_fill)
        full_ids = {k for k, _, _ in full_starters}
        out = []
        for w in weeks:
            avail = [(p["wk"][w], p["id"], p["pos"]) for p in core if w in p["wk"]]
            pts, starters, _ = power.best_lineup(avail, slots, flex, no_fill)
            missing = [p for p in core if p["id"] in full_ids and w not in p["wk"]]
            holes = sum(slots.values()) + flex - len(starters)
            need = [pos for pos, sid in (("K", 17), ("D/ST", 16)) if slot_counts.get(sid)
                    and not any(p["pos"] == pos and p["bye"] != w for p in players)]
            out.append({"w": w, "lost": round(max(0.0, full_pts - pts), 1),
                        "out": [{"name": p["name"], "pos": p["pos"], "bye": p["bye"] == w} for p in missing],
                        "holes": holes, "need": need})
        t["byeCrunch"] = out


def add_season_strength(data, teams, regular, slot_counts):
    """Past seasons: position bars = what each position group actually produced, rated on the same spots as the
    current season (best QB, 3 RBs, 3 WRs, 1 TE on the roster each regular-season week)."""
    slots = {"QB": slot_counts.get(0, 0), "RB": slot_counts.get(2, 0), "WR": slot_counts.get(4, 0), "TE": slot_counts.get(6, 0)}
    spots = power.group_spots(slots, slot_counts.get(23, 0) + slot_counts.get(3, 0) + slot_counts.get(5, 0))
    for t in teams.values():
        t["posPower"] = {pos: 0.0 for pos in POWER_POSITIONS}
    for w in data["weeks"]:
        if w["week"] > regular:
            continue
        for g in w["games"]:
            for s in g["sides"]:
                if s["team"] not in teams:
                    continue
                for pos, k in spots.items():
                    best = sorted((p["pts"] for p in s["lineup"] if p["pos"] == pos and p["slot"] != "IR"), reverse=True)[:k]
                    teams[s["team"]]["posPower"][pos] += sum(best)
    for t in teams.values():
        t["posPower"] = {k: round(v, 1) for k, v in t["posPower"].items()}
    rank_positions(teams)


def rank_positions(teams):
    for pos in POWER_POSITIONS:
        for i, t in enumerate(sorted(teams.values(), key=lambda t: -t["posPower"][pos])):
            t.setdefault("posRank", {})[pos] = i + 1


def add_playoff_odds(data, main, teams, regular, current_week):
    print("  simulating playoff odds...", flush=True)
    schedule, live = [], {}
    for m in main["schedule"]:
        w = m["matchupPeriodId"]
        if w > regular or w < current_week or m.get("winner", "UNDECIDED") != "UNDECIDED":
            continue
        if not (m.get("home") and m.get("away")):
            continue
        schedule.append((w, m["home"]["teamId"], m["away"]["teamId"]))
    cur = next((wk for wk in data["weeks"] if wk["week"] == current_week), None)
    if cur:
        for g in cur["games"]:
            for s in g["sides"]:
                if s.get("proj"):
                    live[s["team"]] = (current_week, s["proj"], s["pts"], s.get("winProb"))
    pw = data["league"].get("powerWeeks")
    n_power_weeks = (pw[1] - pw[0] + 1) if pw else 0
    strength = stats.team_strengths(data, {tid: t.get("power", 0) for tid, t in teams.items()}, n_power_weeks, live)
    # "Who to root for": the first week whose results aren't all settled yet (a finished week stays "undecided" on
    # ESPN until it closes on Wednesday, but its live win probabilities are already 0 / 100)
    track = []
    for w in sorted({g[0] for g in schedule}):
        games = [g for g in schedule if g[0] == w]
        if any(not (live.get(h) and live[h][0] == w and live[h][3] is not None and live[h][3] in (0, 1)) for _, h, a in games):
            track = games
            break
    odds = stats.playoff_odds(data, schedule, strength, track)
    tracked = odds.pop("_track", [])
    ties = odds.pop("_ties", None)
    if ties:
        data["league"]["tieRace"] = {k: {"cut": v["cut"], "pct": v["pct"], "pairs": v["pairs"]} for k, v in ties.items()}
    if tracked:
        data["league"]["rootFor"] = {"week": tracked[0]["week"], "games": tracked}
    for tid, o in odds.items():
        teams[tid]["odds"] = o
    try:
        add_clinch(data, teams, schedule, live)
    except Exception as e:  # noqa: BLE001 - never break the build over it
        print("  clinch scenarios: skipped (%s)" % e)
    return schedule, strength


def add_clinch(data, teams, schedule, live):
    """Clinch and elimination (playoffs and a first-round bye), exact, with points tiebreakers treated as unknown,
    plus the smallest sets of this week's results that settle each one (league.clinch, Standings and My team).
    A game already decided in all but name (live win probability 0 or 100) counts as played; "this week" is the
    first week with a game still undecided."""
    wins = {tid: t["wins"] + t.get("ties", 0) / 2 for tid, t in teams.items()}
    # live win probabilities belong to the week in progress only (live[team][0] is that week)
    settled = lambda h, a, w: bool(live.get(h) and live[h][0] == w and live[h][3] is not None and live[h][3] in (0, 1))  # noqa: E731
    focus, week_games, later = None, [], []
    for w in sorted({g[0] for g in schedule}):
        gs = [(h, a) for wk, h, a in schedule if wk == w]
        if focus is None:
            for h, a in gs:
                if settled(h, a, w):
                    wins[h if live[h][3] == 1 else a] += 1
            open_games = [(h, a) for h, a in gs if not settled(h, a, w)]
            if open_games:
                focus, week_games = w, open_games
            continue
        later += gs
    lg = data["league"]
    byes = max(0, 2 ** max(1, lg["playoffRounds"]) - lg["playoffTeams"])
    levels = (("po", lg["playoffTeams"]),) + ((("bye", byes),) if byes else ())
    res = stats.clinch_scenarios(wins, week_games, later, levels)
    lg["clinch"] = {"week": focus, "games": [list(g) for g in week_games], "byes": byes,
                    "teams": {str(t): v for t, v in res.items()}}


def add_draft(data, season, actual, slot_counts):
    try:
        picks = fetch(season, params=[("view", "mDraftDetail")]).get("draftDetail", {}).get("picks", [])
    except Exception as e:
        print("  draft unavailable: %s" % e)
        return
    if not picks:
        return
    players = dict(actual)
    players.update(player_info(season, {p["playerId"] for p in picks if p["playerId"] not in players}))
    rank_pool = defaultdict(list)
    for x in players.values():
        rank_pool[x["pos"]].append(x["pts"])
    for v in rank_pool.values():
        v.sort(reverse=True)
    data["draft"] = stats.draft_review(picks, players, rank_pool)
    data["draft"]["redraft"] = stats.hindsight_redraft(data["draft"], players, slot_counts, len(data["teams"]))


# ---------------------------------------------------------------- trades

def current_trades(season, teams, names_seen):
    """The league activity feed: each completed trade is one topic with a 'traded' message per player
    (from = giving team, to = receiving team). Only available for the current season."""
    filt = json.dumps({"topicsByType": {"ACTIVITY_TRANSACTIONS": {"limit": 2000, "sortMessageDate": {"sortPriority": 1, "sortAsc": False}}}})
    feed = fetch(season, path="/communication/", params=[("view", "kona_league_communication")], headers={"X-Fantasy-Filter": filt})
    topics = [(t, [m for m in t.get("messages", []) if m.get("messageTypeId") == TRADE_MESSAGE]) for t in feed.get("topics", [])]
    topics = [(t, ms) for t, ms in topics if ms]
    names = dict(names_seen)
    for t in teams.values():
        for r in t["roster"]:
            names[r["id"]] = r
    names.update(player_info(season, {m["targetId"] for _, ms in topics for m in ms if m["targetId"] not in names}))
    trades = []
    for topic, moves in topics:
        trades.append(make_trade(topic["id"], topic["date"], [(m["targetId"], m["from"], m["to"]) for m in moves], names))
    return sorted(trades, key=lambda t: -t["date"])


_TX = {}


def tx_log(season, last_period):
    """Every transaction ESPN has for a season (all scoring periods), fetched once per build."""
    if (season, last_period) not in _TX:
        tx = {}
        for p in range(0, last_period + 1):
            for t in fetch(season, params=[("view", "mTransactions2"), ("scoringPeriodId", p)]).get("transactions", []):
                tx[t["id"]] = t
        _TX[(season, last_period)] = tx
    return _TX[(season, last_period)]


def past_trades(season, weeks, final_week, names_seen):
    """Past seasons have no activity feed. Rebuild trades from week-to-week roster swaps (team A's player
    shows up on team B the next week and vice versa), kept only when the transaction log has an accepted,
    un-vetoed trade by one of those teams around that week. Exact records are used where the log has them."""
    tx = tx_log(season, final_week)
    vetoed = {t.get("relatedTransactionId") for t in tx.values() if t["type"] == "TRADE_VETO"}
    accepts = [t for t in tx.values() if t["type"] == "TRADE_ACCEPT" and t.get("relatedTransactionId") not in vetoed]

    trades, covered = [], set()
    for a in accepts:  # exact records
        items = [i for i in (a.get("items") or tx.get(a.get("relatedTransactionId"), {}).get("items") or []) if i.get("type") == "TRADE"]
        if items and a.get("status") == "EXECUTED":
            moves = [(i["playerId"], i["fromTeamId"], i["toTeamId"]) for i in items]
            trades.append((a.get("processDate") or a.get("proposedDate"), a["id"], moves, a["scoringPeriodId"]))
            covered.add((a["scoringPeriodId"], frozenset(x for _, f, t in moves for x in (f, t))))

    owner = {}
    for w in weeks:
        owner[w["week"]] = {p["id"]: s["team"] for g in w["games"] for s in g["sides"] for p in s["lineup"]}
    accept_weeks = defaultdict(set)
    for a in accepts:
        accept_weeks[a["teamId"]].add(a["scoringPeriodId"])
    ws = sorted(owner)
    for prev, w in zip(ws, ws[1:]):
        moves = defaultdict(list)
        for pid, to in owner[w].items():
            frm = owner[prev].get(pid)
            if frm and frm != to:
                moves[(frm, to)].append(pid)
        for (a, b), ps in moves.items():
            if a > b or (b, a) not in moves:
                continue
            pair = frozenset((a, b))
            near = {prev, w, w - 1}
            if any((wk, pair) in covered for wk in near):
                continue
            if not (accept_weeks[a] & near or accept_weeks[b] & near):
                continue
            mv = [(pid, a, b) for pid in ps] + [(pid, b, a) for pid in moves[(b, a)]]
            trades.append((None, "w%d-%d-%d" % (w, a, b), mv, w))

    names = dict(names_seen)
    names.update(player_info(season, {pid for t in trades for pid, _, _ in t[2] if pid not in names}))
    out = []
    for date, tid, moves, week in trades:
        tr = make_trade(tid, date, moves, names)
        tr["week"] = week
        out.append(tr)
    return sorted(out, key=lambda t: (-t["week"], -(t["date"] or 0)))


def make_trade(tid, date, moves, names):
    sides = defaultdict(list)
    for pid, frm, to in moves:
        info = names.get(pid, {"name": "Player #%s" % pid, "pos": "", "team": ""})
        sides[to].append({"id": pid, "name": info["name"], "pos": info["pos"], "team": info["team"], "from": frm})
    return {"id": tid, "date": date, "sides": [{"team": k, "gets": v} for k, v in sorted(sides.items())]}


# ---------------------------------------------------------------- all-time history

def build_history(seasons_data, names, current_members):
    """All-time records per member (ESPN account), so people who left keep their history and
    new members start fresh, regardless of which team slot they inherited."""
    rec = defaultdict(lambda: {"seasons": [], "w": 0, "l": 0, "t": 0, "pf": 0.0, "pa": 0.0, "titles": 0,
                               "finals": 0, "playoffs": 0, "best": None, "pw": 0, "pl": 0})
    h2h = defaultdict(lambda: [0, 0, 0, 0.0, 0.0])  # (a, b) -> wins, losses, ties, pf, pa (a's view)
    meetings = defaultdict(list)  # "a|b" (a < b) -> [season, week, a's points, b's points, 1 if playoff, game id]
    champions = []
    for data in sorted(seasons_data, key=lambda d: d["league"]["season"]):
        lg = data["league"]
        tm = {t["id"]: t for t in data["teams"]}
        for t in data["teams"]:
            for o in t["owners"]:
                r = rec[o]
                r["seasons"].append({"season": lg["season"], "team": t["name"], "logo": t["logo"], "teamId": t["id"],
                                     "w": t["wins"], "l": t["losses"], "t": t["ties"], "pf": t["pf"],
                                     "finish": t.get("finalRank"), "standing": t["standing"]})
                r["w"] += t["wins"]; r["l"] += t["losses"]; r["t"] += t["ties"]
                r["pf"] += t["pf"]; r["pa"] += t["pa"]
                if lg["over"] and t.get("finalRank"):
                    r["best"] = t["finalRank"] if r["best"] is None else min(r["best"], t["finalRank"])
                    if t["finalRank"] == 1:
                        r["titles"] += 1
                    if t["finalRank"] <= 2:
                        r["finals"] += 1
                if lg["over"] and t.get("seed") and t["seed"] <= (lg["playoffTeams"] or 0):
                    r["playoffs"] += 1
        if lg["over"]:
            champ = next((t for t in data["teams"] if t.get("finalRank") == 1), None)
            runner = next((t for t in data["teams"] if t.get("finalRank") == 2), None)
            if champ:
                champions.append({"season": lg["season"], "team": champ["name"], "logo": champ["logo"],
                                  "owners": champ["owners"], "record": "%d-%d" % (champ["wins"], champ["losses"]),
                                  "runnerUp": runner and {"team": runner["name"], "owners": runner["owners"]}})
        for w in data["weeks"]:
            if not w["final"]:
                continue
            for g in w["games"]:
                if len(g["sides"]) != 2 or g["tier"] not in ("NONE", "WINNERS_BRACKET"):
                    continue
                a, b = g["sides"]
                for me, opp in ((a, b), (b, a)):
                    for o1 in tm.get(me["team"], {}).get("owners", []):
                        for o2 in tm.get(opp["team"], {}).get("owners", []):
                            if o1 < o2:
                                meetings["%s|%s" % (o1, o2)].append([lg["season"], w["week"], round(me["pts"], 2), round(opp["pts"], 2),
                                                                     1 if g["tier"] == "WINNERS_BRACKET" else 0, g["id"]])
                            h = h2h[(o1, o2)]
                            h[0 if me["pts"] > opp["pts"] else 1 if me["pts"] < opp["pts"] else 2] += 1
                            h[3] += me["pts"]; h[4] += opp["pts"]
                    if g["tier"] == "WINNERS_BRACKET":
                        for o in tm.get(me["team"], {}).get("owners", []):
                            rec[o]["pw" if me["pts"] > opp["pts"] else "pl"] += 1

    # career luck: each season's actual regular-season wins vs. the wins its all-play record predicts, added up
    luck = defaultdict(lambda: {"wins": 0.0, "exp": 0.0, "apW": 0, "apL": 0, "seasons": []})
    for data in seasons_data:
        lg = data["league"]
        for t in data["teams"]:
            if t.get("expectedWins") is None or t.get("luck") is None:
                continue
            for o in t["owners"]:
                L = luck[o]
                L["wins"] += t["expectedWins"] + t["luck"]; L["exp"] += t["expectedWins"]
                L["apW"] += t.get("allPlayW") or 0; L["apL"] += t.get("allPlayL") or 0
                L["seasons"].append({"season": lg["season"], "team": t["name"], "luck": t["luck"], "exp": t["expectedWins"],
                                     "wins": round(t["expectedWins"] + t["luck"], 1), "done": bool(lg["over"])})
    career_luck = sorted(({"id": m, "name": names.get(m, "Manager"), "active": m in current_members,
                           "wins": round(L["wins"], 1), "exp": round(L["exp"], 1), "luck": round(L["wins"] - L["exp"], 1),
                           "apW": L["apW"], "apL": L["apL"], "seasons": sorted(L["seasons"], key=lambda x: -x["season"])}
                          for m, L in luck.items()), key=lambda x: -x["luck"])

    members = []
    for mid, r in rec.items():
        games = r["w"] + r["l"] + r["t"]
        members.append({"id": mid, "name": names.get(mid, "Manager"), "active": mid in current_members,
                        "seasons": r["seasons"], "w": r["w"], "l": r["l"], "t": r["t"],
                        "pct": round((r["w"] + r["t"] / 2) / games, 3) if games else 0,
                        "pf": round(r["pf"], 2), "pa": round(r["pa"], 2),
                        "ppg": round(r["pf"] / games, 1) if games else 0,
                        "titles": r["titles"], "finals": r["finals"], "playoffs": r["playoffs"], "best": r["best"],
                        "playoffW": r["pw"], "playoffL": r["pl"]})
    members.sort(key=lambda m: (-m["titles"], -m["pct"]))
    return {"members": members, "champions": sorted(champions, key=lambda c: -c["season"]),
            "h2h": {"%s|%s" % k: [v[0], v[1], v[2], round(v[3], 1), round(v[4], 1)] for k, v in h2h.items()},
            "meetings": {k: sorted(v, key=lambda x: (-x[0], -x[1])) for k, v in meetings.items()},
            "records": record_book(seasons_data), "rivalries": rivalries(h2h),
            "badges": stats.badges(seasons_data, h2h, current_members), "careerLuck": career_luck,
            "thisWeek": stats.this_week_history(seasons_data)}


# NFL kickoff times by week, for the Monday-night split. Past weeks never change, so they're kept in
# nfl_kickoffs.json (committed) and only weeks missing from it are asked of ESPN's scoreboard (one request each).
KICKOFF_CACHE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "nfl_kickoffs.json")
_kickoffs = None


def week_kickoffs(season, week):
    global _kickoffs
    if _kickoffs is None:
        try:
            with open(KICKOFF_CACHE) as f:
                _kickoffs = json.load(f)
        except (OSError, ValueError):
            _kickoffs = {}
    key = "%d|%d" % (season, week)
    if key not in _kickoffs:
        url = "https://site.api.espn.com/apis/site/v2/sports/football/nfl/scoreboard?dates=%d&seasontype=2&week=%d" % (season, week)
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"}), timeout=20) as r:
            events = json.load(r).get("events") or []
        games = {e["id"]: e["date"] for e in events if e.get("id") and e.get("date")}
        if not games:
            return {}
        if all(((e.get("status") or {}).get("type") or {}).get("state") == "post" for e in events):
            _kickoffs[key] = games  # a finished week: remember it (and save it, so later builds skip the request)
            try:
                with open(KICKOFF_CACHE, "w") as f:
                    json.dump(_kickoffs, f, separators=(",", ":"), sort_keys=True)
            except OSError:
                pass
        return {gid: dt.datetime.fromisoformat(d.replace("Z", "+00:00")) for gid, d in games.items()}
    return {gid: dt.datetime.fromisoformat(d.replace("Z", "+00:00")) for gid, d in _kickoffs[key].items()}


def add_monday_split(data, season):
    """Each finished game's score entering Monday night: per side, points before the week's late games and how many
    starters still had one ("mon": [points before, starters left]). Feeds the Monday night comebacks record."""
    for w in data["weeks"]:
        if not w["final"] or w["week"] > 18:
            continue
        late = stats.late_games(week_kickoffs(season, w["week"]))
        if not late:
            continue
        for g in w["games"]:
            if len(g["sides"]) != 2:
                continue
            if not any(p.get("_game") for s in g["sides"] for p in s["lineup"]):
                continue  # no game ids for this week (older data): leave it out rather than guess
            for s in g["sides"]:
                s["mon"] = list(stats.monday_split(s["lineup"], late))


def record_rows(seasons_data):
    """Every final game's team scores, results and player games (starters / bench), for the record books."""
    scores, games, players, bench = [], [], [], []
    for data in seasons_data:
        lg = data["league"]
        tm = {t["id"]: t for t in data["teams"]}
        ref = lambda tid: {"team": tm[tid]["name"], "owners": tm[tid]["owners"], "logo": tm[tid]["logo"]}
        for w in data["weeks"]:
            if not w["final"]:
                continue
            for g in w["games"]:
                if len(g["sides"]) != 2:
                    continue
                a, b = g["sides"]
                if a["pts"] <= 0 or b["pts"] <= 0:
                    continue
                where = {"season": lg["season"], "week": w["week"], "playoff": g["tier"] == "WINNERS_BRACKET", "game": g["id"]}
                for s in (a, b):
                    scores.append(dict(where, pts=s["pts"], teamId=s["team"], **ref(s["team"])))
                    for p in s["lineup"]:
                        row = dict(where, name=p["name"], pos=p["pos"], pts=p["pts"], pid=p["id"], teamId=s["team"], **ref(s["team"]))
                        (players if stats.is_starter(p) else bench if p["slot"] != "IR" else []).append(row)
                win, lose = sorted((a, b), key=lambda s: -s["pts"])
                row = dict(where, teamId=win["team"], winner=ref(win["team"]), loser=ref(lose["team"]), winPts=win["pts"],
                           losePts=lose["pts"], margin=round(win["pts"] - lose["pts"], 2),
                           combined=round(win["pts"] + lose["pts"], 2), loserId=lose["team"])
                # entering Monday night: how far behind the eventual winner was, and who each side had left
                if win.get("mon") and lose.get("mon") and win["pts"] > lose["pts"]:
                    row["monDeficit"] = round(lose["mon"][0] - win["mon"][0], 2)
                    row["monWin"], row["monLose"] = win["mon"], lose["mon"]
                games.append(row)
    return scores, games, players, bench


def record_book(seasons_data, top=5):
    """League records across every season (all matchups, playoffs included)."""
    scores, games, players, bench = record_rows(seasons_data)
    return {
        "highScores": sorted(scores, key=lambda x: -x["pts"])[:top],
        "lowScores": sorted(scores, key=lambda x: x["pts"])[:top],
        "blowouts": sorted(games, key=lambda x: -x["margin"])[:top],
        "closest": sorted(games, key=lambda x: x["margin"])[:top],
        "shootouts": sorted(games, key=lambda x: -x["combined"])[:top],
        "nailbiters": nailbiters(games, top),
        "mondayComebacks": monday_comebacks(games, top),
        "playerGames": sorted(players, key=lambda x: -x["pts"])[:top],
        "benchGames": sorted(bench, key=lambda x: -x["pts"])[:top],
    }


NAILBITER = 3.0  # decided by this many points or fewer


def nailbiters(games, top):
    """The highest-scoring games decided by NAILBITER points or fewer (ties excluded)."""
    return sorted((g for g in games if 0 < g["margin"] <= NAILBITER), key=lambda x: -x["combined"])[:top]


def monday_comebacks(games, top):
    """The biggest deficits overcome after the week's Sunday games: behind entering Monday night, won anyway."""
    return sorted((g for g in games if (g.get("monDeficit") or 0) > 0), key=lambda x: -x["monDeficit"])[:top]


def personal_records(seasons_data, top=5):
    """Each member's own record book across every season they played: the same lists as the league's, plus their
    worst losses and longest winning streaks. Written to data/records.js (loaded when someone opens it)."""
    scores, games, players, bench = record_rows(seasons_data)
    members = {o for d in seasons_data for t in d["teams"] for o in t["owners"]}
    has = lambda r, m: m in r["owners"]
    out = {}
    for m in members:
        mine_games = [g for g in games if m in g["winner"]["owners"] or m in g["loser"]["owners"]]
        wins = [g for g in mine_games if m in g["winner"]["owners"] and g["margin"] > 0]
        losses = [g for g in mine_games if m in g["loser"]["owners"] and g["margin"] > 0]
        out[m] = {
            "highScores": sorted((r for r in scores if has(r, m)), key=lambda x: -x["pts"])[:top],
            "lowScores": sorted((r for r in scores if has(r, m)), key=lambda x: x["pts"])[:top],
            "bigWins": sorted(wins, key=lambda x: -x["margin"])[:top],
            "worstLosses": sorted(losses, key=lambda x: -x["margin"])[:top],
            "closest": sorted(mine_games, key=lambda x: x["margin"])[:top],
            "nailbiters": nailbiters(mine_games, top),
            "mondayComebacks": monday_comebacks(wins, top),
            "playerGames": sorted((r for r in players if has(r, m)), key=lambda x: -x["pts"])[:top],
            "benchGames": sorted((r for r in bench if has(r, m)), key=lambda x: -x["pts"])[:top],
            "streaks": [],
        }
    # longest winning streaks (regular season, within a season)
    for data in seasons_data:
        lg = data["league"]
        tm = {t["id"]: t for t in data["teams"]}
        res = defaultdict(list)  # team -> [(week, won)]
        for w in data["weeks"]:
            if not w["final"] or w["week"] > lg["regularSeasonWeeks"]:
                continue
            for g in w["games"]:
                if len(g["sides"]) != 2:
                    continue
                a, b = g["sides"]
                res[a["team"]].append((w["week"], a["pts"] > b["pts"]))
                res[b["team"]].append((w["week"], b["pts"] > a["pts"]))
        for tid, rr in res.items():
            best, run, start, best_start = 0, 0, None, None
            for wk, won in rr:
                if won:
                    run += 1
                    start = start or wk
                    if run > best:
                        best, best_start = run, start
                else:
                    run, start = 0, None
            if best >= 2:
                t = tm.get(tid)
                for o in (t or {}).get("owners", []):
                    out[o]["streaks"].append({"season": lg["season"], "len": best, "from": best_start, "to": best_start + best - 1,
                                              "team": t["name"], "logo": t["logo"], "owners": t["owners"]})
    for r in out.values():
        r["streaks"] = sorted(r["streaks"], key=lambda x: (-x["len"], -x["season"]))[:top]
    # nemesis players: the NFL players who've scored the most against each member (in the opposing starting lineup)
    nem = defaultdict(dict)
    for data in seasons_data:
        lg = data["league"]
        tm = {t["id"]: t for t in data["teams"]}
        for w in data["weeks"]:
            if not w["final"]:
                continue
            for g in w["games"]:
                if len(g["sides"]) != 2:
                    continue
                for me, opp in (g["sides"], g["sides"][::-1]):
                    them = tm.get(opp["team"])
                    for p in opp["lineup"]:
                        if not stats.is_starter(p) or (p["pts"] or 0) <= 0:
                            continue
                        for o in tm.get(me["team"], {}).get("owners", []):
                            x = nem[o].setdefault(p["id"], {"pid": p["id"], "name": p["name"], "pos": p["pos"], "pts": 0.0, "games": 0, "best": None})
                            x["pts"] += p["pts"]; x["games"] += 1
                            if not x["best"] or p["pts"] > x["best"]["pts"]:
                                x["best"] = {"pts": p["pts"], "season": lg["season"], "week": w["week"], "game": g["id"],
                                             "team": them["name"] if them else "?"}
    for m, players in nem.items():
        if m in out:
            rows = sorted(players.values(), key=lambda x: -x["pts"])[:10]
            for x in rows:
                x["pts"] = round(x["pts"], 1)
            out[m]["nemesis"] = rows
    return out


def rivalries(h2h, top=6):
    """Pairs of members, from the all-time head-to-head table."""
    pairs = []
    for (a, b), v in h2h.items():
        if a >= b:
            continue
        games = v[0] + v[1] + v[2]
        if games < 2:
            continue
        pairs.append({"a": a, "b": b, "aW": v[0], "bW": v[1], "t": v[2], "games": games,
                      "aPts": round(v[3], 1), "bPts": round(v[4], 1), "diffPerGame": round(abs(v[3] - v[4]) / games, 1)})
    most = sorted(pairs, key=lambda p: (-p["games"], p["diffPerGame"]))[:top]
    closest = sorted([p for p in pairs if p["games"] >= 3], key=lambda p: (abs(p["aW"] - p["bW"]), p["diffPerGame"]))[:top]
    lopsided = sorted([p for p in pairs if p["games"] >= 3],
                      key=lambda p: (-abs(p["aW"] - p["bW"]) / p["games"], -p["diffPerGame"]))[:top]
    return {"mostPlayed": most, "closest": closest, "lopsided": lopsided}


# ---------------------------------------------------------------- main

def audit_season(data):
    """Numbers audit: rebuild each team's record, points for and against from the season's finished regular-season
    box scores and compare with ESPN's official standings; also check every box score equals the sum of its starters.
    Returns plain-language mismatches (empty = all good). Never blocks a build; the worker's watchdog alerts on the
    current season's."""
    lg, issues = data["league"], []
    names = {t["id"]: t["name"] for t in data["teams"]}
    rec = {t["id"]: [0, 0, 0, 0.0, 0.0] for t in data["teams"]}
    for w in data["weeks"]:
        if not w.get("final") or w["week"] > lg["regularSeasonWeeks"]:
            continue
        for g in w["games"]:
            sides = g["sides"]
            for sd in sides:
                starters = sum(p.get("pts") or 0 for p in sd.get("lineup", []) if p.get("slot") not in ("BE", "IR"))
                if sd.get("lineup") and abs(starters - sd["pts"]) > 0.05:
                    issues.append("Week %d: %s's box score says %.2f but its starters add up to %.2f"
                                  % (w["week"], names.get(sd["team"], sd["team"]), sd["pts"], starters))
            if len(sides) != 2 or sides[0]["team"] not in rec or sides[1]["team"] not in rec:
                continue
            (h, a) = sides
            rec[h["team"]][3] += h["pts"]; rec[h["team"]][4] += a["pts"]
            rec[a["team"]][3] += a["pts"]; rec[a["team"]][4] += h["pts"]
            win = g.get("winner")
            if win == "TIE":
                rec[h["team"]][2] += 1; rec[a["team"]][2] += 1
                continue
            w_id = h["team"] if win == "HOME" else a["team"] if win == "AWAY" else (h["team"] if h["pts"] > a["pts"] else a["team"])
            l_id = a["team"] if w_id == h["team"] else h["team"]
            rec[w_id][0] += 1; rec[l_id][1] += 1
    for t in data["teams"]:
        w_, l_, t_, pf, pa = rec[t["id"]]
        if (w_, l_, t_) != (t.get("wins", 0), t.get("losses", 0), t.get("ties", 0)):
            issues.append("%s: the box scores give a %d-%d%s record, ESPN says %d-%d%s" % (
                t["name"], w_, l_, "-%d" % t_ if t_ else "", t.get("wins", 0), t.get("losses", 0), "-%d" % t["ties"] if t.get("ties") else ""))
        if abs(pf - (t.get("pf") or 0)) > 0.1:
            issues.append("%s: points for add up to %.2f, ESPN says %.2f" % (t["name"], pf, t.get("pf") or 0))
        if abs(pa - (t.get("pa") or 0)) > 0.1:
            issues.append("%s: points against add up to %.2f, ESPN says %.2f" % (t["name"], pa, t.get("pa") or 0))
    return issues


def write_js(path, var, key, obj):
    with open(path, "w") as f:
        f.write("window.%s=window.%s||{};window.%s[%s]=" % (var, var, var, json.dumps(key)))
        json.dump(obj, f, separators=(",", ":"))
        f.write(";\n")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--season", type=int, default=dt.date.today().year if dt.date.today().month >= 8 else dt.date.today().year - 1)
    args = ap.parse_args()
    load_env()
    os.makedirs(DATA_DIR, exist_ok=True)
    os.makedirs(LOGO_DIR, exist_ok=True)

    status = fetch(args.season, params=[("view", "mStatus")])["status"]
    seasons = sorted(set(status.get("previousSeasons", [])) | {args.season}, reverse=True)
    names = member_directory(seasons)

    built, stats_by_season = [], {}
    for season in seasons:
        data = build_season(season, season == args.season, names)
        stats_blob = stats_by_season[season] = data.pop("_stats", {})
        graph = data.pop("_graph", None)
        practice = data.pop("_practice", None)
        mv = data.pop("_moves", None)
        if mv:
            write_js(os.path.join(DATA_DIR, "%d-moves.js" % season), "LEAGUE_MOVES", season, mv)
        if practice:
            with open(os.path.join(DATA_DIR, "practice.json"), "w") as f:
                json.dump(practice, f, separators=(",", ":"))
        if graph:
            with open(os.path.join(DATA_DIR, "graph.json"), "w") as f:
                json.dump(graph, f, separators=(",", ":"))
        write_js(os.path.join(DATA_DIR, "%d.js" % season), "LEAGUE_DATA", season, data)
        # player stat lines load only when someone opens a player, so they live in their own file
        write_js(os.path.join(DATA_DIR, "%d-stats.js" % season), "LEAGUE_STATS", season, stats_blob)
        built.append(data)
        print("  wrote data/%d.js (%d KB)" % (season, os.path.getsize(os.path.join(DATA_DIR, "%d.js" % season)) // 1024))

    current = next(d for d in built if d["league"]["season"] == args.season)
    current_members = {o for t in current["teams"] for o in t["owners"]}
    index = {"seasons": seasons, "current": args.season, "name": current["league"]["name"],
             "updated": current["updated"], "build": (os.environ.get("GITHUB_SHA") or "dev")[:7],
             "history": build_history(built, names, current_members)}
    # each member's own record book (loaded when someone opens it on My team or the Record book)
    write_js(os.path.join(DATA_DIR, "records.js"), "LEAGUE_RECORDS", "all", personal_records(built))
    # every player's stints on league teams, all seasons (loaded when a player is opened)
    write_js(os.path.join(DATA_DIR, "players.js"), "LEAGUE_PLAYERS", "all", stats.player_passport(built))
    try:  # each player's whole league career, week by week (the career card); optional
        write_careers(built, stats_by_season)
    except Exception as e:  # noqa: BLE001
        print("  career cards skipped (%s)" % e, flush=True)
    with open(os.path.join(DATA_DIR, "index.js"), "w") as f:
        f.write("window.LEAGUE_INDEX=")
        json.dump(index, f, separators=(",", ":"))
        f.write(";\n")
    # numbers audit (every season in the log; the current one also goes to the watchdog)
    audit = []
    for d in built:
        try:
            found = audit_season(d)
        except Exception as e:  # noqa: BLE001 - an audit bug must never break the build
            print("  numbers audit %s: skipped (%s)" % (d["league"]["season"], e))
            continue
        print("  numbers audit %s: %s" % (d["league"]["season"], "; ".join(found) if found else "all match ESPN"))
        if d is current:
            audit = found
    # tiny file the worker's watchdog reads: how fresh the live site is, and the current season's audit
    with open(os.path.join(DATA_DIR, "status.json"), "w") as f:
        json.dump({"updated": index["updated"], "build": index["build"], "audit": audit[:10]}, f)
    print("Wrote data/index.js: seasons %s, %d members all-time" % (seasons, len(index["history"]["members"])))


if __name__ == "__main__":
    main()
