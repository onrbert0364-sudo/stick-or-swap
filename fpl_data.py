"""
FPL live data engine (v2, 28 Dec 2026)
======================================
Everything factual the analyst says comes from here, not from the model.

  - players, prices, injuries, fixtures, chip windows: FPL API
  - your squad, bank, chips and estimated free transfers: FPL API (public entry)
  - projected points: see project(); tested by backtest.py

Downloads are cached in ~/.fpl_slm/cache, outside iCloud, so files can't be
offloaded while the server is using them. If FPL is unreachable, the last good
copy is used and marked stale.
"""
import json
import math
import os
import re
import ssl
import threading
import time
import unicodedata
import urllib.request
from datetime import datetime, timezone

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
KNOWLEDGE = os.path.join(SCRIPT_DIR, "knowledge")
CACHE_DIR = os.environ.get("FPL_SLM_CACHE", os.path.expanduser("~/.fpl_slm/cache"))
API = "https://fantasy.premierleague.com/api/"
POS = {1: "GKP", 2: "DEF", 3: "MID", 4: "FWD"}
POS_WORD = {"GKP": "goalkeeper", "DEF": "defender", "MID": "midfielder", "FWD": "forward"}
CHIP_NAMES = {"wildcard": "Wildcard", "freehit": "Free Hit", "bboost": "Bench Boost", "3xc": "Triple Captain"}


def load_config():
    cfg = {"entry_id": None, "port": 5050, "use_adapter": False,
           "adapter_path": "adapters/fpl_adapter_v2", "temperature": 0.2,
           "max_tokens": 350, "cache_minutes": 30}
    try:
        with open(os.path.join(SCRIPT_DIR, "config.json"), encoding="utf-8") as f:
            cfg.update(json.load(f))
    except (OSError, ValueError) as e:
        print(f"  config.json could not be read ({e}); using defaults")
    return cfg


# ── Fetch and cache ────────────────────────────────────────────────────────

def _ssl_context():
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        return ssl.create_default_context()


def fetch_json(path):
    req = urllib.request.Request(API + path, headers={"User-Agent": "Mozilla/5.0 (FPL-SLM local tool)"})
    with urllib.request.urlopen(req, timeout=20, context=_ssl_context()) as r:
        return json.loads(r.read())


def cached(path, max_age_s):
    """Returns (data, fetched_at_epoch, stale). Raises only with no copy at all."""
    name = re.sub(r"[^a-z0-9]+", "_", path.strip("/").lower()) + ".json"
    file = os.path.join(CACHE_DIR, name)
    old = None
    try:
        with open(file, encoding="utf-8") as f:
            old = json.load(f)
        if time.time() - old["t"] < max_age_s:
            return old["d"], old["t"], False
    except (OSError, ValueError, KeyError):
        old = None
    try:
        data = fetch_json(path)
    except Exception:
        if old:
            return old["d"], old["t"], True
        raise
    now = time.time()
    os.makedirs(CACHE_DIR, exist_ok=True)
    tmp = f"{file}.{threading.get_ident()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"t": now, "d": data}, f)
    os.replace(tmp, file)
    return data, now, False


# ── State ──────────────────────────────────────────────────────────────────

class State:
    pass


_state = None
_lock = threading.Lock()


def get_state(force=False):
    global _state
    with _lock:
        age_limit = load_config()["cache_minutes"] * 60
        if _state and not force and time.time() - _state.loaded < age_limit:
            return _state
        _state = build_state(0 if force else age_limit)
        return _state


def build_state(max_age_s, get=None):
    get = get or cached
    s = State()
    s.loaded = time.time()
    s.warnings = []
    boot, t1, st1 = get("bootstrap-static/", max_age_s)
    fixtures, t2, st2 = get("fixtures/", max_age_s)
    s.fetched, s.stale = min(t1, t2), st1 or st2
    s.fixtures = fixtures
    s.events = boot["events"]
    s.chips = boot.get("chips", [])
    s.config = boot.get("game_config", {})
    s.teams = {t["id"]: {"name": t["name"], "short": t["short_name"]} for t in boot["teams"]}
    s.players = {p["id"]: p for p in boot["elements"] if p.get("element_type") in POS}
    nxt = [e["id"] for e in s.events if e.get("is_next")]
    cur = [e["id"] for e in s.events if e.get("is_current")]
    s.current = cur[0] if cur else 0
    s.next = nxt[0] if nxt else None
    s.deadline = next((e["deadline_time"] for e in s.events if e["id"] == s.next), None)

    # One file per gameweek. Finished weeks don't change, so keep them.
    s.live = {}
    for e in s.events:
        if e["id"] <= s.current:
            age = 10 ** 9 if e.get("data_checked") else max_age_s
            try:
                data, _, stale = get(f"event/{e['id']}/live/", age)
                s.live[e["id"]] = {x["id"]: x["stats"] for x in data["elements"]}
            except Exception as ex:
                s.warnings.append(f"Gameweek {e['id']} stats unavailable ({ex}); projections are weaker")
    s.table = league_table(s)
    s.target = s.next or s.current or 1
    s.rates = team_rates(s, s.target)
    s.proj = {}
    for pid in s.players:
        s.proj[pid] = [project(s, pid, g, s.rates) for g in range(s.target, min(38, s.target + 4) + 1)]
    s.squad = load_squad(s, get, max_age_s)
    s.managers = load_managers()
    return s


def load_managers():
    try:
        with open(os.path.join(KNOWLEDGE, "managers.json"), encoding="utf-8") as f:
            m = json.load(f)
        m["age_days"] = (datetime.now(timezone.utc).date() - datetime.fromisoformat(m["checked"]).date()).days
        return m
    except (OSError, ValueError, KeyError):
        return {"checked": None, "age_days": None, "clubs": {}}


def league_table(s):
    t = {i: {"p": 0, "w": 0, "d": 0, "l": 0, "gf": 0, "ga": 0, "pts": 0, "res": []} for i in s.teams}
    done = [f for f in s.fixtures if f.get("finished_provisional") or f.get("finished")]
    for f in sorted(done, key=lambda f: f["kickoff_time"] or ""):
        for me, gf, ga in ((f["team_h"], f["team_h_score"], f["team_a_score"]),
                           (f["team_a"], f["team_a_score"], f["team_h_score"])):
            r = t[me]
            r["p"] += 1; r["gf"] += gf; r["ga"] += ga
            k = "w" if gf > ga else "d" if gf == ga else "l"
            r[k] += 1; r["pts"] += {"w": 3, "d": 1, "l": 0}[k]; r["res"].append(k.upper())
    order = sorted(t, key=lambda i: (-t[i]["pts"], -(t[i]["gf"] - t[i]["ga"]), -t[i]["gf"], s.teams[i]["name"]))
    for n, i in enumerate(order, 1):
        t[i]["pos"] = n
    return t


# ── Projection ─────────────────────────────────────────────────────────────
# Uses only gameweeks before g, so backtest.py can replay the season fairly.

GOAL_PTS = {1: 10, 2: 6, 3: 5, 4: 4}
CS_PTS = {1: 4, 2: 4, 3: 1, 4: 0}
PRIOR = {1: (0, 0.01), 2: (0.05, 0.06), 3: (0.15, 0.14), 4: (0.35, 0.10)}   # xG90, xA90


def num(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return 0.0


def team_rates(s, g):
    """Attack and defence strength from 70% xG, 30% goals, pulled towards average."""
    xf = dict.fromkeys(s.teams, 0.0); ga = dict.fromkeys(s.teams, 0.0); n = dict.fromkeys(s.teams, 0)
    for k in range(1, g):
        if k not in s.live:
            continue
        tx = dict.fromkeys(s.teams, 0.0)
        for pid, st in s.live[k].items():
            p = s.players.get(pid)
            if p:
                tx[p["team"]] += num(st.get("expected_goals"))
        for f in s.fixtures:
            if f["event"] == k and f["team_h_score"] is not None:
                h, a = f["team_h"], f["team_a"]
                hx = 0.7 * tx[h] + 0.3 * f["team_h_score"]
                ax = 0.7 * tx[a] + 0.3 * f["team_a_score"]
                xf[h] += hx; ga[a] += hx; xf[a] += ax; ga[h] += ax
                n[h] += 1; n[a] += 1
    games = sum(n.values())
    mu = sum(xf.values()) / games if games else 1.35
    K = 4
    return {"mu": mu,
            "att": {t: ((xf[t] + K * mu) / (n[t] + K)) / mu for t in s.teams},
            "def": {t: ((ga[t] + K * mu) / (n[t] + K)) / mu for t in s.teams}}


def project(s, pid, g, rates, upto=None, full=False):
    """Projected FPL points in gameweek g. None = under 90 minutes this season.
    full=True assumes he plays the whole game."""
    upto = upto or s.target
    p = s.players[pid]; pos = p["element_type"]
    m = xg = xa = bonus = saves = 0.0; dc = apps = 0
    rm = r60 = rp = rw = 0.0
    for k in range(1, upto):
        if k not in s.live:
            continue
        w = 0.6 ** (upto - 1 - k); rw += w
        x = s.live[k].get(pid)
        if not x:
            continue
        mins = x["minutes"]
        m += mins; xg += num(x["expected_goals"]); xa += num(x["expected_assists"])
        bonus += x["bonus"]; saves += x["saves"]; apps += mins > 0
        if pos > 1 and x.get("defensive_contribution", 0) >= (10 if pos == 2 else 12):
            dc += 1
        rm += w * mins; r60 += w * (mins >= 60); rp += w * (mins > 0)
    if m < 90 or not rw:
        return None
    em, p60, pp = (90, 1, 1) if full else (rm / rw, r60 / rw, rp / rw)
    K = 360
    g90 = (xg + PRIOR[pos][0] * K / 90) / ((m + K) / 90)
    a90 = (xa + PRIOR[pos][1] * K / 90) / ((m + K) / 90)
    mf = em / 90
    tot = 0.0
    for f in s.fixtures:
        if f["event"] != g or p["team"] not in (f["team_h"], f["team_a"]):
            continue
        home = f["team_h"] == p["team"]
        opp = f["team_a"] if home else f["team_h"]
        lam = rates["mu"] * rates["att"][opp] * rates["def"][p["team"]] * (0.9 if home else 1.1)
        x = pp + p60
        x += mf * rates["def"][opp] * (1.1 if home else 0.9) * (g90 * GOAL_PTS[pos] + a90 * 3)
        x += p60 * math.exp(-lam) * CS_PTS[pos]
        if pos <= 2:
            x -= p60 * lam / 2 * 0.8
        if pos == 1:
            x += mf * (saves / (m / 90)) / 3 * (lam / rates["mu"])
        x += pp * (dc / (apps + 2)) * 2 + mf * (bonus / ((m + 180) / 90))
        tot += x
    return tot


def missed_recent(s, pid):
    """A regular (five or more games of 60+ minutes) with little or no part in at least one of
    the last four gameweeks, whose recent minutes average under 60. His projection may be too low."""
    mins = [s.live[k][pid]["minutes"] if pid in s.live[k] else 0 for k in sorted(s.live)]
    w = [0.6 ** i for i in range(len(mins))][::-1]
    return bool(mins) and sum(m >= 60 for m in mins) >= 5 and min(mins[-4:]) < 30 \
        and sum(a * b for a, b in zip(mins, w)) / sum(w) < 60


def five_if_back(s, pid):
    """Five-gameweek estimate if he starts the next game.
    From GW7-13 of 2026/27 (28 Dec 2026): 141 such players who started the next game were shown
    10.5 on average, would have been 18.3 playing every minute, and scored 13.8. That is 42% of
    the way up. The 213 who didn't start scored 7.1 against 8.1 shown."""
    full = sum(project(s, pid, g, s.rates, full=True) or 0 for g in range(s.target, min(38, s.target + 4) + 1))
    shown = sum(x or 0 for x in s.proj[pid])
    return round(shown + 0.42 * (full - shown), 1)


def availability(p):
    c = p.get("chance_of_playing_next_round")
    if c is None:
        return 1.0 if p.get("status", "a") == "a" else 0.0
    return c / 100


def next_pts(s, pid):
    v = s.proj[pid][0]
    return None if v is None else round(v * availability(s.players[pid]), 1)


def five_pts(s, pid):
    v = s.proj[pid]
    if v[0] is None:
        return None
    return round(v[0] * availability(s.players[pid]) + sum(x or 0 for x in v[1:]), 1)


# ── Your squad ─────────────────────────────────────────────────────────────

def estimate_free_transfers(history, chips, cap=5):
    """Replays your transfer history. FPL doesn't publish the number."""
    chip_gw = {c["event"]: c["name"] for c in chips}
    ft = 0
    for i, h in enumerate(sorted(history, key=lambda h: h["event"])):
        if i == 0:
            ft = 1
        elif chip_gw.get(h["event"]) in ("wildcard", "freehit"):
            pass        # saved transfers are kept, none is added
        else:
            ft = min(cap, max(0, ft - h["event_transfers"]) + 1)
    return ft


def load_squad(s, get, max_age_s):
    eid = load_config().get("entry_id")
    if not eid or not s.current:
        return None
    try:
        entry, _, _ = get(f"entry/{int(eid)}/", max_age_s)
        hist, _, _ = get(f"entry/{int(eid)}/history/", max_age_s)
        gw = entry.get("current_event") or s.current
        picks, _, _ = get(f"entry/{int(eid)}/event/{gw}/picks/", max_age_s)
        used = hist.get("chips", [])
        if picks.get("active_chip") == "freehit" and gw > 1:
            picks, _, _ = get(f"entry/{int(eid)}/event/{gw - 1}/picks/", max_age_s)
    except Exception as e:
        s.warnings.append(f"Your squad could not be loaded ({e})")
        return None
    left = []
    for c in s.chips:
        n = sum(1 for u in used if u["name"] == c["name"] and c["start_event"] <= u["event"] <= c["stop_event"])
        if n < c.get("number", 1) and c["stop_event"] >= s.target:
            left.append({"name": CHIP_NAMES.get(c["name"], c["name"]), "from": c["start_event"], "to": c["stop_event"]})
    cap = 1 + (s.config.get("rules", {}).get("max_extra_free_transfers") or 4)
    eh = picks.get("entry_history", {})
    return {"name": entry.get("name"), "gw": gw, "points": entry.get("summary_overall_points"),
            "rank": entry.get("summary_overall_rank"),
            "picks": [{"id": p["element"], "pos": p["position"], "c": p["is_captain"], "v": p["is_vice_captain"]}
                      for p in picks["picks"] if p["element"] in s.players],
            "bank": eh.get("bank", 0) / 10, "chips_left": left,
            "chips_used": [{"name": CHIP_NAMES.get(u["name"], u["name"]), "gw": u["event"]} for u in used],
            "free_transfers": estimate_free_transfers(hist.get("current", []), used, cap)}


# ── Player rows ────────────────────────────────────────────────────────────

def next_fixtures(s, team, n=5):
    out = []
    up = [f for f in s.fixtures if f["event"] and f["event"] >= s.target and not f.get("started")
          and team in (f["team_h"], f["team_a"])]
    for f in sorted(up, key=lambda f: (f["event"], f["kickoff_time"] or "")):
        home = f["team_h"] == team
        if f["event"] >= s.target + n:
            break
        out.append({"gw": f["event"], "opp": s.teams[f["team_a"] if home else f["team_h"]]["short"],
                    "home": home, "fdr": f["team_h_difficulty"] if home else f["team_a_difficulty"]})
    return out


def fx_text(fx):
    return ", ".join(f"{f['opp']}({'H' if f['home'] else 'A'})" for f in fx) or "none scheduled"


STATUS = {"i": "injured", "d": "doubtful", "s": "suspended", "u": "unavailable", "n": "not available"}


def row(s, pid, section="Results"):
    p = s.players[pid]
    fx = next_fixtures(s, p["team"])
    owned = {x["id"]: x for x in (s.squad or {}).get("picks", [])}
    return {"id": pid, "section": section, "name": p["web_name"], "club": s.teams[p["team"]]["name"],
            "position": POS[p["element_type"]], "price": round(p["now_cost"] / 10, 1),
            "points": p["total_points"], "form": p["form"], "owned": p["selected_by_percent"],
            "ppg": p["points_per_game"], "minutes": p["minutes"], "goals": p["goals_scored"], "assists": p["assists"],
            "xg": round(num(p["expected_goals"]), 1), "xa": round(num(p["expected_assists"]), 1),
            "pens": p.get("penalties_order") == 1,
            "status": p["status"], "news": p.get("news") or "",
            "chance_of_playing": p.get("chance_of_playing_next_round"),
            "next_pts": next_pts(s, pid), "five_pts": five_pts(s, pid),
            "next_fixtures": [f"{f['opp']} ({'H' if f['home'] else 'A'}, FDR{f['fdr']})" for f in fx],
            "fx": fx, "mine": pid in owned}


def row_text(r):
    bits = [f"{r['name']} ({r['club']}, {r['position']}, £{r['price']}m)"]
    if r["next_pts"] is not None:
        bits.append(f"projected {r['next_pts']} next GW, {r['five_pts']} over 5 GWs")
    else:
        bits.append("too few minutes to project")
    bits.append(f"{r['points']} pts this season, form {r['form']}")
    bits.append(f"{r['goals']} goals, {r['assists']} assists, xG {r['xg']}, xA {r['xa']}, {r['minutes']} mins")
    if r["pens"]:
        bits.append("first-choice penalties")
    bits.append(f"owned by {r['owned']}%")
    bits.append("next: " + fx_text(r["fx"]))
    if r["status"] != "a" or r["news"]:
        c = r["chance_of_playing"]
        bits.append(f"STATUS {STATUS.get(r['status'], 'available')}" + (f" {c}% chance" if c is not None else "")
                    + (f": {r['news']}" if r["news"] else ""))
    return "- " + "; ".join(bits)


# ── Understanding the question ─────────────────────────────────────────────

_TRANS = str.maketrans({"ø": "o", "Ø": "O", "ß": "ss", "ł": "l", "Ł": "L", "đ": "d", "Đ": "D", "æ": "ae",
                        "Æ": "AE", "ı": "i", "’": "'", "ð": "d", "þ": "th"})


def norm(t):
    t = unicodedata.normalize("NFKD", (t or "").translate(_TRANS))
    t = "".join(c for c in t if not unicodedata.combining(c)).lower()
    t = re.sub(r"'s(?![a-z0-9])", "", t)            # Palace's -> palace
    return " ".join(re.sub(r"[^a-z0-9£.%+]+", " ", t.replace("'", "")).replace(". ", " ").strip(" .").split())


ALIASES = {"dcl": "calvert lewin", "vvd": "van dijk", "taa": "alexander arnold", "kdh": "dewsbury hall",
           "mgw": "gibbs white", "bruno g": "bruno guimaraes", "bruno": "bruno fernandes", "big gabi": "gabriel"}
# Surnames that are also ordinary words: matched only when typed with a capital.
COMMON = set("young white wood rice king long best may hill gray grey brown stones cash ward strong small little "
             "wells field price cook bell day sels reed dean neto james henry neil joe mark chance justin virgil "
             "johnson bench free hit city united white pope dibling start rested".split())
CLUBS = {"arsenal": "ARS", "gunners": "ARS", "aston villa": "AVL", "villa": "AVL", "bournemouth": "BOU",
         "brentford": "BRE", "brighton": "BHA", "chelsea": "CHE", "coventry": "COV", "crystal palace": "CRY",
         "palace": "CRY", "everton": "EVE", "fulham": "FUL", "hull": "HUL", "ipswich": "IPS", "leeds": "LEE",
         "liverpool": "LIV", "man city": "MCI", "manchester city": "MCI", "man utd": "MUN", "man united": "MUN",
         "manchester united": "MUN", "newcastle": "NEW", "nottingham forest": "NFO", "nottm forest": "NFO",
         "forest": "NFO", "spurs": "TOT", "tottenham": "TOT", "sunderland": "SUN"}
POS_KW = {"GKP": r"goalkeepers?|keepers?|gks?|gkps?", "DEF": r"defenders?|defs?|centre backs?|cbs?|full ?backs?|wing ?backs?",
          "MID": r"midfielders?|mids?|wingers?", "FWD": r"strikers?|forwards?|fwds?|attackers?"}


def has(pat, q):
    return re.search(rf"(?<![a-z0-9])(?:{pat})(?![a-z0-9])", q) is not None


def find_players(s, question):
    """Whole-word name matching. The old version matched inside words ('ake' in 'take')."""
    q = norm(question)
    for a, full in ALIASES.items():
        if has(a, q) and not (a == "bruno" and "guimaraes" in q):
            q = re.sub(rf"(?<![a-z0-9]){a}(?![a-z0-9])", full, q)
    capital = {norm(w) for w in re.findall(r"\b[^\W\d_][\w'’-]*", question)[1:] if w[:1].isupper()}
    keys = {}
    for pid, p in s.players.items():
        web = norm(p["web_name"])
        full = norm(f"{p['first_name']} {p['second_name']}")
        short = re.sub(r"^(?:[a-z]\.)+ ?", "", web)
        parts = full.split()
        cand = {web: 3, full: 4, short: 2, norm(p["second_name"]): 2, norm(p.get("known_name") or ""): 3}
        if len(parts) > 2:
            cand[f"{parts[0]} {parts[-1]}"] = 3
        if len(parts) >= 2:
            cand.setdefault(f"{parts[0]} {short}", 4)
        for k, score in cand.items():
            if len(k) >= 3:
                keys.setdefault(k, []).append((score, pid))
    hits, taken = [], []
    for k in sorted(keys, key=lambda k: (-len(k.split()), -len(k))):
        for mt in re.finditer(rf"(?<![a-z0-9]){re.escape(k)}(?![a-z0-9])", q):
            if any(mt.start() < b and a < mt.end() for a, b in taken):
                continue
            if k in COMMON and k not in capital:
                continue
            if k in CLUBS:
                continue
            opts = keys[k]
            top = max(o[0] for o in opts)
            pool = [o[1] for o in opts if o[0] == top]
            pool.sort(key=lambda i: -num(s.players[i]["selected_by_percent"]))
            club = find_clubs(s, question)
            in_club = [i for i in pool if s.players[i]["team"] in club]
            pool = in_club or pool
            # Same name twice: take the clearly better-known one, otherwise both.
            if len(pool) > 1:
                a, b = (num(s.players[i]["selected_by_percent"]) for i in pool[:2])
                pool = pool[:1] if a >= 5 * max(b, 0.1) else pool[:2]
            taken.append((mt.start(), mt.end()))
            hits += [(mt.start(), i) for i in pool]
    out = []
    for _, i in sorted(hits):
        if i not in out:
            out.append(i)
    return out


def find_clubs(s, question):
    q = norm(question)
    by = {t["short"]: i for i, t in s.teams.items()}
    found = []
    for name in sorted(CLUBS, key=len, reverse=True):
        m = re.search(rf"(?<![a-z0-9]){name}(?![a-z0-9])", q)
        if m and by.get(CLUBS[name]) and by[CLUBS[name]] not in [f[1] for f in found]:
            found.append((m.start(), by[CLUBS[name]]))
            q = q[:m.start()] + " " * (m.end() - m.start()) + q[m.end():]
    return [f[1] for f in sorted(found)]


def find_position(question):
    q = norm(question)
    for pos, pat in POS_KW.items():
        if has(pat, q):
            return pos
    return None


def find_price(question):
    q = question.lower()
    m = re.search(r"£\s*(\d{1,2}(?:\.\d)?)\s*m?\b|\b(\d{1,2}(?:\.\d)?)\s*m(?:il|illion)?\b", q)
    if not m:
        return None, None
    v = float(m.group(1) or m.group(2))
    if re.search(r"over|above|more than|at least|minimum", q):
        return v, None
    if re.search(r"under|below|less|up to|cheaper|max|within|budget", q):
        return None, v
    return v - 0.3, v + 0.05


# ── Rules (built from FPL's own live settings plus knowledge/rules.json) ───

def rules(s):
    with open(os.path.join(KNOWLEDGE, "rules.json"), encoding="utf-8") as f:
        r = json.load(f)["rules"]
    windows = {}
    for c in s.chips:
        windows.setdefault(CHIP_NAMES.get(c["name"], c["name"]), []).append(f"GW{c['start_event']}-GW{c['stop_event']}")
    for x in r:
        name = x.get("chip")
        if name and windows.get(name):
            w = windows[name]
            x["text"] += f" This season you get {len(w)}: one for {' and one for '.join(w)}. An unused first one is lost."
            if s.squad:
                left = [c for c in s.squad["chips_left"] if c["name"] == name]
                x["text"] += (" You still have: " + ", ".join(f"GW{c['from']}-GW{c['to']}" for c in left) + "."
                              if left else " You have none left.")
    cap = s.config.get("rules", {}).get("max_extra_free_transfers")
    if cap is not None:
        for x in r:
            x["text"] = x["text"].replace("{FT_CAP}", str(cap + 1))
    return r


def find_rules(s, question):
    q = norm(question)
    out = []
    for r in rules(s):
        if any(has(p, q) for p in r["match"]):
            out.append(r)
    return out[:3]


# ── Building the facts for one question ────────────────────────────────────

MY = r"my|mine|ive|should i|do i|have i|can i|i have|could i|would i|i need|i sell|i make|copacarrowbana|copcarrowbana"
CAPTAIN = r"captain|captaincy|armband|triple captain|vice captain|vc"
SWAP = r"replace|replacements?|replacing|alternatives?|instead|swap|sell|upgrade|downgrade|transfer|transfers|bring in|get rid|options?|similar"
BEST = r"best|top|who|which|recommend|pick|picks|cheap|cheapest|budget|value|differentials?|punt|enablers?"


def rank(s, pids, key=five_pts):
    v = [(key(s, i), i) for i in pids]
    return [i for x, i in sorted((t for t in v if t[0] is not None), key=lambda t: (-t[0], t[1]))]


def fit(s, i):
    return availability(s.players[i]) >= 0.75 and s.players[i].get("can_transact", True) is not False


def replacements(s, pid, clubs=(), max_price=None, n=8):
    p = s.players[pid]
    mine = [x["id"] for x in s.squad["picks"]] if s.squad else []
    per_club = {}
    for i in mine:
        if i != pid:
            per_club[s.players[i]["team"]] = per_club.get(s.players[i]["team"], 0) + 1
    ceiling = max_price if max_price is not None else p["now_cost"] / 10 + (s.squad["bank"] if pid in mine else 0)
    pool = [i for i, x in s.players.items()
            if x["element_type"] == p["element_type"] and i != pid and i not in mine
            and x["now_cost"] / 10 <= ceiling + 0.001 and fit(s, i)
            and (pid not in mine or per_club.get(x["team"], 0) < 3)
            and (not clubs or x["team"] in clubs)]
    return rank(s, pool)[:n], round(ceiling, 1)


def best_swaps(s, n=3):
    """Best single transfers for the squad: every player sold against every affordable, legal replacement."""
    out = []
    for x in s.squad["picks"]:
        alt, _ = replacements(s, x["id"], n=1)
        if alt:
            out.append((x["id"], alt[0], round(five_pts(s, alt[0]) - (five_pts(s, x["id"]) or 0), 1)))
    out.sort(key=lambda t: -t[2])
    pick, used = [], set()
    for a, b, g in out:
        if g > 0 and b not in used:
            pick.append((a, b, g)); used.add(b)
    return pick[:n]


def squad_text(s):
    q = s.squad
    chips = ", ".join(f"{c['name']} (GW{c['from']}-{c['to']})" for c in q["chips_left"]) or "none"
    return (f"USER'S SQUAD: {q['name']}, as at the GW{q['gw']} deadline (later transfers are private and not shown). "
            f"Bank £{q['bank']}m. Free transfers for GW{s.target}: about {q['free_transfers']} (estimate). Chips left: {chips}.")


def club_text(s, t):
    r = s.table[t]; R = s.rates
    m = s.managers["clubs"].get(s.teams[t]["short"])
    line = (f"- {s.teams[t]['name']}: {ordinal(r['pos'])}, {r['pts']} pts from {r['p']} (W{r['w']} D{r['d']} L{r['l']}, "
            f"{r['gf']}-{r['ga']}), last five {''.join(r['res'][-5:])}; attack {pct(R['att'][t])}, "
            f"goals allowed {pct(R['def'][t])}; next: {fx_text(next_fixtures(s, t))}")
    if m:
        line += f"; manager {m} (checked {s.managers['checked']})"
    return line


def ordinal(n):
    return f"{n}{'th' if 10 <= n % 100 <= 20 else {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')}"


def pct(x):
    d = round((x - 1) * 100)
    return "average" if abs(d) < 3 else f"{abs(d)}% {'above' if d > 0 else 'below'} average"


def fixture_ease(s):
    out = []
    for t in s.teams:
        fx = next_fixtures(s, t)
        by = {v["short"]: k for k, v in s.teams.items()}
        if not fx:
            continue
        att = sum(s.rates["def"][by[f["opp"]]] * (1.1 if f["home"] else 0.9) for f in fx)
        out.append((att, t))
    return [t for _, t in sorted(out, reverse=True)]


def blanks_doubles(s):
    lines = []
    for g in range(s.target, 39):
        n = dict.fromkeys(s.teams, 0)
        for f in s.fixtures:
            if f["event"] == g:
                n[f["team_h"]] += 1; n[f["team_a"]] += 1
        dbl = [s.teams[t]["short"] for t in n if n[t] > 1]
        blk = [s.teams[t]["short"] for t in n if n[t] == 0]
        if dbl or blk:
            lines.append(f"GW{g}: double {', '.join(dbl) or 'none'}; blank {', '.join(blk) or 'none'}")
    return "\n".join(lines) or "No double or blank gameweeks are in FPL's current fixture list."


def chip_timing(s, chip):
    """How the chip compares week by week. Projections beyond the next gameweek assume full fitness."""
    left = [c for c in s.squad["chips_left"] if c["name"] == chip]
    if not left:
        return f"CHIP TIMING: no {chip} left."
    lines = []
    ids = [x["id"] for x in s.squad["picks"]]
    for n, g in enumerate(range(s.target, min(38, s.target + 4) + 1)):
        if not any(c["from"] <= g <= c["to"] for c in left):
            continue
        v = sorted(((s.proj[i][n] * (availability(s.players[i]) if n == 0 else 1), i) for i in ids
                    if s.proj[i][n] is not None), reverse=True)
        which = next(c for c in left if c["from"] <= g <= c["to"])
        if chip == "Triple Captain":
            best = ", ".join(f"{s.players[i]['web_name']} {x:.1f}" for x, i in v[:3])
            lines.append(f"GW{g} (chip for GW{which['from']}-{which['to']}): best captains {best}. The chip adds one more helping of his points.")
        elif chip == "Bench Boost":
            lines.append(f"GW{g} (chip for GW{which['from']}-{which['to']}): your four lowest projections add about {sum(x for x, _ in v[11:]):.1f} points")
        else:
            lines.append(f"GW{g} (chip for GW{which['from']}-{which['to']}): your best 11 project {sum(x for x, _ in v[:11]):.1f} points without it")
    return f"{chip.upper()} BY GAMEWEEK (estimates):\n" + "\n".join(lines)


def best_eleven(s):
    """Highest projected legal starting 11, then the bench with the spare goalkeeper first, as FPL shows it."""
    pos = lambda i: s.players[i]["element_type"]
    ids = sorted((x["id"] for x in s.squad["picks"]), key=lambda i: -(next_pts(s, i) or 0))
    keep = [i for i in ids if pos(i) == 1][:1]
    for k, low in ((2, 3), (3, 2), (4, 1)):
        keep += [i for i in ids if pos(i) == k][:low]
    for i in ids:
        if len(keep) < 11 and i not in keep and pos(i) != 1:
            keep.append(i)
    keep.sort(key=lambda i: (pos(i), -(next_pts(s, i) or 0)))
    return keep, [i for i in ids if i not in keep and pos(i) == 1] + [i for i in ids if i not in keep and pos(i) != 1]


CLOSE1, CLOSE5 = 0.5, 3.0     # points gaps too small to act on (a judgement, not a tested limit)


def note(s, i):
    p = s.players[i]
    return f" Fitness warning: {p['web_name']}, {p['news'].rstrip('.')}." if p.get("news") else ""


def case_for(s, i):
    r = row(s, i)
    bits = [f"next up {fx_text(r['fx'][:3])}"]
    bits.append(f"{r['goals']} goal{'s' * (r['goals'] != 1)} and {r['assists']} assist{'s' * (r['assists'] != 1)} from {r['xg']} xG and {r['xa']} xA"
                if r["position"] in ("MID", "FWD") else f"{r['points']} points so far")
    if r["pens"]:
        bits.append("first-choice penalties")
    return "; ".join(bits)


def swap_line(s, a, b, gain):
    na, nb = s.players[a]["web_name"], s.players[b]["web_name"]
    pa, pb = five_pts(s, a), five_pts(s, b)
    base = f"{na} ({pa if pa is not None else 'no projection'}) to {nb} ({pb}) over five gameweeks"
    return base + (". Too close to be worth a transfer on its own." if gain <= CLOSE5 else ". Worth a free transfer.")


# Replayed over GW6-17 of 2026/27 (28 Dec 2026): 1,496 swaps over five gameweeks gained 3.0 on
# average and 59% came out ahead. Projected gains of 6-9 really gained about 2.5, so the size of
# the projected gain is not shown as a promise, and hits are not recommended.
TRACK = ("Past swaps chosen this way gained about 3 points over five gameweeks, and 59% came out ahead. "
         "That doesn't cover a 4-point hit, unless the player you're selling isn't playing.")


def verdict(s, q, sections, matched, chip, clubs, unknown, kind):
    """Every ranking and comparison is worded here. The model misread tables when it was asked to do it."""
    nm = lambda i: s.players[i]["web_name"]
    sec = [ids for _, ids in sections]
    if unknown and not sections:
        return f"{', '.join(unknown)} isn't in this season's FPL player list. Check the spelling on the FPL site."
    if chip == "Triple Captain" and s.squad:
        left = [c for c in s.squad["chips_left"] if c["name"] == chip]
        if not left:
            return "You have no Triple Captain left."
        opts = []
        for n, g in enumerate(range(s.target, min(38, s.target + 4) + 1)):
            if left[0]["from"] <= g <= left[0]["to"]:
                for x in s.squad["picks"]:
                    v = s.proj[x["id"]][n]
                    if v is not None:
                        opts.append((round(v * (availability(s.players[x["id"]]) if n == 0 else 1), 1), g, x["id"]))
        opts.sort(key=lambda t: -t[0])
        if not opts:
            return f"Your next Triple Captain can't be used until GW{left[0]['from']}."
        v, g, i = opts[0]
        rival = next((o for o in opts if o[1] != g), None)
        t = f"On projections, use it on {nm(i)} in GW{g} ({v})."
        if rival:
            t += (f" The best alternative is {nm(rival[2])} in GW{rival[1]} ({rival[0]}), " +
                  ("which is too close to separate, so let team news decide." if v - rival[0] <= CLOSE1 else "which is clearly lower."))
        return t + (f" This chip is lost after GW{left[0]['to']}." if left[0]["to"] <= s.target + 4 else "") + note(s, i)
    if kind == "captain" and sec:
        a, *rest = sec[0]
        t = f"{nm(a)} is the captain on projections, with {next_pts(s, a)} for GW{s.target}."
        if rest:
            gap = round(next_pts(s, a) - next_pts(s, rest[0]), 1)
            t += f" {nm(rest[0])} is next on {next_pts(s, rest[0])}" + (", so it's close." if gap <= CLOSE1 else ".")
        return t + f" For {nm(a)}: {case_for(s, a)}." + note(s, a)
    if kind == "transfer":
        sw = best_swaps(s)
        if not sw:
            return "No affordable transfer improves your squad over the next five gameweeks. Save the transfer."
        t = "Best single transfer: " + swap_line(s, *sw[0]) + note(s, sw[0][0]) + note(s, sw[0][1])
        if len(sw) > 1:
            t += "\n" + "\n".join("Next: " + swap_line(s, *x) for x in sw[1:])
        return t + (f"\nYou have about {s.squad['free_transfers']} free transfer{'s' if s.squad['free_transfers'] != 1 else ''}. "
                    "Budgets use current prices, so check your selling price.\n" + TRACK)
    if kind == "replace" and len(sec) > 1:
        a, b = sec[0][0], sec[1][0]
        return swap_line(s, a, b, round(five_pts(s, b) - (five_pts(s, a) or 0), 1)) + f" For {nm(b)}: {case_for(s, b)}." + note(s, a) + note(s, b) + "\n" + TRACK
    if kind == "compare" and len(sec[0]) > 1:
        a, b = sec[0][:2]
        if five_pts(s, a) is None:
            return "Neither has played enough to project."
        if five_pts(s, b) is None:
            return f"{nm(a)}, on {five_pts(s, a)} over five gameweeks. {nm(b)} hasn't played enough to project." + note(s, a) + note(s, b)
        gap = round(five_pts(s, a) - five_pts(s, b), 1)
        t = f"{nm(a)}, on {five_pts(s, a)} over five gameweeks against {five_pts(s, b)} for {nm(b)}."
        t += " That's close enough to go either way." if gap <= CLOSE5 else ""
        t += f" For GW{s.target} alone: {nm(a)} {next_pts(s, a)}, {nm(b)} {next_pts(s, b)}."
        return t + note(s, a) + note(s, b)
    if kind == "player" and sec:
        r = row(s, sec[0][0])
        t = f"{r['name']} plays for {r['club']} and costs £{r['price']}m."
        if r["five_pts"] is None:
            return t + " He hasn't played enough this season to project." + note(s, r["id"])
        same = rank(s, [i for i, p in s.players.items() if p["element_type"] == s.players[r["id"]]["element_type"] and fit(s, i)])
        place = f", {ordinal(same.index(r['id']) + 1)} of {len(same)} fit {POS_WORD[r['position']]}s" if r["id"] in same else ""
        return t + f" Projected {r['next_pts']} for GW{s.target} and {r['five_pts']} over five gameweeks{place}. {case_for(s, r['id'])[0].upper()}{case_for(s, r['id'])[1:]}." + note(s, r["id"])
    if kind == "list" and sec:
        a, *rest = sec[0]
        t = f"{nm(a)} (£{s.players[a]['now_cost'] / 10:.1f}m) is top, projected {five_pts(s, a)} over five gameweeks."
        near = [i for i in rest if five_pts(s, a) - five_pts(s, i) <= CLOSE5]
        if near:
            t += f" Close behind: {', '.join(f'{nm(i)} {five_pts(s, i)}' for i in near[:3])}."
        return t + f" For {nm(a)}: {case_for(s, a)}." + note(s, a)
    if kind == "list":
        return "No fit player matches that and has played enough to project."
    if kind == "bench" and sec:
        pts = [next_pts(s, i) or 0 for i in sec[0]]
        t = f"Your bench projects {sum(pts):.1f} points for GW{s.target}. "
        now = [c for c in s.squad["chips_left"] if c["name"] == "Bench Boost" and c["from"] <= s.target <= c["to"]]
        later = [c for c in s.squad["chips_left"] if c["name"] == "Bench Boost"]
        return t + ("You can play Bench Boost now." if now else
                    f"Your Bench Boost can't be used until GW{later[0]['from']}." if later else "You have no Bench Boost left.")
    if kind == "lineup":
        xi, off = best_eleven(s)
        shape = "-".join(str(sum(s.players[i]["element_type"] == k for i in xi)) for k in (2, 3, 4))
        return (f"Bench {', '.join(f'{nm(i)} ({next_pts(s, i) or 0})' for i in off)}. The best 11 is a {shape}, projected "
                f"{sum(next_pts(s, i) or 0 for i in xi):.1f} before captaincy. Players within {CLOSE1} of each other are a coin toss."
                + "".join(note(s, i) for i in xi))
    if kind == "chip":
        return chip_timing(s, chip).replace(f"{chip.upper()} BY GAMEWEEK (estimates)", f"{chip} by gameweek, as estimates") + (
            "\nI don't project the squad you could build with it, so weigh that yourself.")
    if kind == "summary":
        c = ", ".join(f"{c['name']} (GW{c['from']}-{c['to']})" for c in s.squad["chips_left"]) or "none"
        return (f"Bank: £{s.squad['bank']}m. Free transfers: about {s.squad['free_transfers']}. Chips left: {c}. "
                f"Points: {s.squad['points']}. Rank: {s.squad['rank']:,}.")
    if kind == "manager":
        return " ".join(f"{s.teams[c]['name']}: {s.managers['clubs'].get(s.teams[c]['short'], 'not recorded')}." for c in clubs) + f" Checked {s.managers['checked']}."
    if kind == "managers":
        return f"The current managers, checked {s.managers['checked']}:\n" + "\n".join(
            f"{t['name']}: {s.managers['clubs'].get(t['short'], 'not recorded')}" for t in s.teams.values())
    if kind == "fixtures":
        e = fixture_ease(s)
        f = lambda t: f"{s.teams[t]['name']}: {fx_text(next_fixtures(s, t))}"
        return "Easiest next five for attackers:\n" + "\n".join(map(f, e[:5])) + "\nHardest:\n" + "\n".join(map(f, e[-3:]))
    if kind == "table":
        order = sorted(s.table, key=lambda t: s.table[t]["pos"])
        return "\n".join(f"{s.table[t]['pos']}. {s.teams[t]['name']} {s.table[t]['pts']}" for t in order)
    if kind == "club":
        return "\n".join(club_text(s, c)[2:] + "." for c in clubs)
    return None


def build(question, previous=None, state=None):
    """Works out what the question needs. Returns facts text for the model and rows for the page."""
    s = state or get_state()
    q = norm(question)
    players, clubs = find_players(s, question), find_clubs(s, question)
    pos = find_position(question)
    lo, hi = find_price(question)
    matched = find_rules(s, question)
    follow_up = False
    if previous and not (players or clubs or pos or matched) and len(q.split()) <= 12:
        follow_up = True
        players, clubs = find_players(s, previous), find_clubs(s, previous)
        pos = find_position(previous)
        q = norm(previous) + " " + q
        if hi is None and lo is None:
            lo, hi = find_price(previous)

    mine = has(MY, q) and s.squad is not None
    cap, swap = has(CAPTAIN, q), has(SWAP, q)
    chip = next((r["chip"] for r in matched if r.get("chip")), None)
    decision = has("should|worth|now|this week|next week|when|best|who|which week|recommend|good idea|left|do i have|have i got|play it|use it", q)
    # A "how does it work" question is purely about rules, even if it mentions a position.
    rule_only = bool(matched) and not players and not decision
    # Bank, chips, rank and free transfers need the summary line, not 15 player rows.
    summary = mine and not cap and not players and has(
        "money|bank|chips?|free transfers?|rank|points total|how many points", q)
    text, sections, basis, kind = [], [], [], None

    dl = (f", deadline {uk_time(s.deadline)}" if s.deadline else "")
    text.append(f"NEXT GAMEWEEK: GW{s.target}{dl}. DATA: FPL, fetched {uk_time(datetime.fromtimestamp(s.fetched, timezone.utc).isoformat())}"
                + (" (STALE: FPL could not be reached)" if s.stale else "") + ".")
    if matched:
        text.append("VERIFIED RULES:\n" + "\n".join(f"- {r['name']}: {r['text']}" for r in matched))
        basis.append("rules")

    def add(label, ids):
        ids = [i for i in ids if i not in [x for _, l in sections for x in l]]
        if ids:
            sections.append((label, ids))

    if not rule_only:
        if players:
            order = players if len(players) == 1 else rank(s, players) + [i for i in players if five_pts(s, i) is None]
            add("Player asked about" if len(players) == 1 else "Players asked about, best projection first", order[:6])
            basis.append("named players")
            kind = "compare" if len(players) > 1 else "player"
            if swap and (len(players) == 1 or has("or less|alternatives?|replacements?", q)):
                other = [c for c in clubs if c not in {s.players[i]["team"] for i in players}]
                alt, ceil = replacements(s, players[0], other, hi)
                if alt:
                    add(f"Replacements up to £{ceil}m, best projection first", alt)
                    basis.append("replacements")
                    kind = "replace"
        elif summary:
            basis.append("your squad"); kind = "summary"
        elif cap:
            ids = [x["id"] for x in s.squad["picks"]] if s.squad else list(s.players)
            add("Your captain options, best first" if s.squad else "Captain options",
                rank(s, [i for i in ids if fit(s, i)], next_pts)[:6])
            basis.append("captaincy"); kind = "captain"
        elif chip == "Bench Boost" and s.squad:
            add("Your bench", [x["id"] for x in sorted(s.squad["picks"], key=lambda x: x["pos"]) if x["pos"] > 11])
            basis.append("your squad"); kind = "bench"
        elif mine and swap and not pos:
            swaps = best_swaps(s)
            add("Players to sell, biggest gain first", [a for a, _, _ in swaps])
            add("Players to buy, in the same order", [b for _, b, _ in swaps])
            basis.append("transfer ideas"); kind = "transfer"
        elif pos or lo is not None or hi is not None or (clubs and has(BEST + "|assets?|players?", q)):
            owned = [x["id"] for x in s.squad["picks"]] if s.squad else []
            diff = has("differentials?|punt|low owned", q)
            ids = [i for i, p in s.players.items()
                   if (not pos or POS[p["element_type"]] == pos) and (not clubs or p["team"] in clubs)
                   and (lo is None or p["now_cost"] / 10 >= lo) and (hi is None or p["now_cost"] / 10 <= hi)
                   and fit(s, i) and (not diff or num(p["selected_by_percent"]) < 10)
                   and not (mine and swap and i in owned)]
            want = " ".join(filter(None, [
                " and ".join(s.teams[c]["name"] for c in clubs), f"{POS_WORD[pos]}s" if pos else "players",
                f"up to £{hi:.1f}m" if hi is not None and lo is None else f"from £{lo:.1f}m" if lo is not None and hi is None
                else f"around £{hi - 0.05:.1f}m" if hi is not None else "", "under 10% owned" if diff else ""]))
            add(f"{want[0].upper()}{want[1:]}, best 5-GW projection first", rank(s, ids)[:8])
            basis.append("filtered list"); kind = "list"
        elif s.squad and has("bench|start|starting|line ?up|best (?:11|xi|eleven)", q) and not chip:
            xi, off = best_eleven(s)
            add("Best starting 11 on projections", xi)
            add("Bench, in order", off)
            basis.append("your squad"); kind = "lineup"
        elif chip and s.squad:
            basis.append("your squad"); kind = "chip"
        elif mine:
            ids = [x["id"] for x in sorted(s.squad["picks"], key=lambda x: x["pos"])]
            add("Your squad", ids)
            basis.append("your squad")
        elif has(BEST, q) and not has("explain|what is|what are|how do|how does|mean", q) and has("players?|points|score|scores|in form|buy|own|differentials?", q):
            diff = has("differentials?|punt", q)
            ids = [i for i in s.players if fit(s, i) and (not diff or num(s.players[i]["selected_by_percent"]) < 10)]
            add("Best 5-GW projections" + (" under 10% owned" if diff else ""), rank(s, ids)[:8])
            basis.append("overall ranking"); kind = "list"

        if (mine or cap or chip or "transfer ideas" in basis) and s.squad:
            text.append(squad_text(s))
        if chip and s.squad:
            text.append(chip_timing(s, chip))
        if clubs:
            text.append("CLUBS:\n" + "\n".join(club_text(s, c) for c in clubs[:4]))
            basis.append("clubs")
            if has("managers?|head coach|in charge|sacked", q):
                kind = "manager"
            elif not kind and has("fixtures?|schedule|form|position|table|doing|playing|next|run", q):
                kind = "club"
        if has("managers?|head coach|in charge|sacked", q) and not clubs:
            m = s.managers
            text.append(f"MANAGERS (checked {m['checked']}):\n" + "; ".join(
                f"{s.teams[i]['name']}: {m['clubs'].get(t['short'], 'not recorded')}" for i, t in s.teams.items()))
            basis.append("managers"); kind = kind or "managers"
        if has("fixtures?|schedule|easiest|hardest", q) and not (clubs or players):
            e = fixture_ease(s)
            text.append("EASIEST NEXT 5 FOR ATTACKERS:\n" + "\n".join(club_text(s, t) for t in e[:5])
                        + "\nHARDEST:\n" + "\n".join(club_text(s, t) for t in e[-3:]))
            basis.append("fixture run"); kind = kind or "fixtures"
        if has("table|standings|relegation|top four|title", q) and not clubs:
            order = sorted(s.table, key=lambda t: s.table[t]["pos"])
            text.append("TABLE: " + ", ".join(f"{s.table[t]['pos']} {s.teams[t]['name']} {s.table[t]['pts']}" for t in order))
            basis.append("table"); kind = kind or "table"
        if has("doubles?|blanks?|dgws?|bgws?|bench boost|free hit", q):
            text.append("DOUBLES AND BLANKS:\n" + blanks_doubles(s))
        if has("framework|layers?|golden rules?|super 6", q):
            with open(os.path.join(KNOWLEDGE, "framework.md"), encoding="utf-8") as f:
                text.append("USER'S FRAMEWORK:\n" + f.read().strip())
            basis.append("framework")

    rows = []
    for label, ids in sections:
        rs = [row(s, i, label) for i in ids]
        rows += rs
        text.append(f"{label.upper()}:\n" + "\n".join(row_text(r) for r in rs))
    unknown = unknown_names(s, question, players, clubs) if not matched else []
    if unknown:
        text.append(f"NOT FOUND in this season's FPL player list: {', '.join(unknown)}.")
        basis.append("name not found")
    if not basis:
        text.append("No live data matched this question. Answer only if it is general FPL strategy; "
                    "otherwise say what to ask for.")
    if s.managers["age_days"] is not None and s.managers["age_days"] > 14 and ("clubs" in basis or "managers" in basis):
        text.append(f"The manager list is {s.managers['age_days']} days old. Say it needs checking.")
    gap = next((name for pat, name in (("odds|bookies|bookmakers?", "bookmakers' odds"), ("referees?|refs?", "referee appointments"),
                                       ("press conferences?|quotes?", "press conference quotes"),
                                       ("predicted line ?ups?|team news", "predicted line-ups")) if has(pat, q)), None)
    if gap and "framework" not in basis:
        rule_only, kind = False, None
        text.append(f"NOT IN THE DATA: {gap}.")
    said = None if rule_only else (f"I don't have {gap}. Check the club website or a news source."
                                   if gap and "framework" not in basis else None) or verdict(s, q, sections, matched, chip, clubs, unknown, kind)
    return {"verdict": said, "facts": "\n\n".join(text), "rows": rows, "rules": matched, "basis": ", ".join(basis) or "none",
            "stale": s.stale, "fetched": s.fetched, "gw": s.target, "season_started": s.current > 0,
            "follow_up": follow_up, "state": s}


NOT_NAMES = set("""gw gameweek fpl dgw bgw fdr xg xa ppg gk def mid fwd var uk pl premier league fantasy bench boost
triple captain free hit wildcard europa champions conference carabao fa cup boxing christmas new year january february
march april may june july august september october november december monday tuesday wednesday thursday friday saturday
sunday who what when where why how is are was should can could would will do does did the a an my i if and or but for
which give show tell compare rank best top any please has have super six golden rule rules layer layers framework sky
var bps ict defcon ft tc bb fh wc mw round""".split())


def unknown_names(s, question, players, clubs):
    """Capitalised words that look like a name but match nobody."""
    known = set()
    for p in s.players.values():
        known.update(norm(f"{p['first_name']} {p['second_name']} {p['web_name']}").replace(".", " ").split())
    for n in list(CLUBS) + [t["name"] for t in s.teams.values()] + list(ALIASES) + list(s.managers["clubs"].values()):
        known.update(norm(n).split())
    out = []
    for run in re.findall(r"(?<![.?!]\s)(?<!^)\b[A-ZÀ-Ý][\w'’-]{2,}(?:\s+[A-ZÀ-Ý][\w'’-]{2,})*", question):
        words = [w for w in norm(re.sub(r"['’]s\b", "", run)).split() if w not in NOT_NAMES]
        if words and not any(w in known for w in words):
            out.append(run)
    return out[:3]


def uk_time(iso):
    if not iso:
        return "unknown"
    t = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    try:
        from zoneinfo import ZoneInfo
        t = t.astimezone(ZoneInfo("Europe/London"))
    except Exception:
        t = t.astimezone(timezone.utc)
    return f"{t:%a} {t.day} {t:%b %H:%M}"


# ── Checking the model's answer against the facts ──────────────────────────

def check_answer(answer, ctx, question=""):
    """Lists figures and players in the answer that are not in the facts."""
    s = ctx["state"]
    source = ctx["facts"] + " " + question
    have = set(re.findall(r"\d+(?:\.\d+)?", source.replace(",", "")))
    have |= {str(int(float(x))) for x in have if float(x) == int(float(x))}
    vals = [float(x) for x in have]
    problems = []
    for m in re.finditer(r"£?\d[\d,]*(?:\.\d+)?", answer):
        raw = m.group().replace(",", "").lstrip("£")
        big = "." in raw or "£" in m.group() or float(raw) > 38
        if not big or raw in have or float(raw) in vals:
            continue
        # A difference between two quoted figures is fair arithmetic.
        if "£" not in m.group() and any(abs(abs(a - b) - float(raw)) < 0.051 for a in vals for b in vals if a < 200 and b < 200) and float(raw) < 15:
            continue
        problems.append(f"figure {m.group()}")
    src = norm(source)
    seen = set()
    for p in s.players.values():
        n = re.sub(r"^(?:[a-z]\.)+ ?", "", norm(p["web_name"]))
        if len(n) < 4 or n in COMMON or n in seen or n in CLUBS or has(re.escape(n), src):
            continue
        if has(re.escape(n), norm(answer)) and re.search(rf"\b{re.escape(p['web_name'].split('.')[-1])}\b", answer):
            seen.add(n); problems.append(f"player {p['web_name']}")
    return list(dict.fromkeys(problems))[:6]


if __name__ == "__main__":
    import sys
    c = build(" ".join(sys.argv[1:]) or "Who should I captain this week?")
    print(c["facts"]); print("\nBasis:", c["basis"])
