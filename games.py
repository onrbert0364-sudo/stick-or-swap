"""Builds data-wsl.json and data-allsvenskan.json. Same idea as the FPL projection, with
each game's own scoring. FPL itself is untouched: it still uses fpl_data.py and build_data.py.

Replayed 28 Dec 2026, using only what was known at the time (games_test.js):
  WSL Fantasy, MW5-13 of 2026/27:  correlation 0.37 (form 0.27); swaps +4.8 over five weeks, 64% ahead
  Allsvenskan, rounds 6-30 of 2026: correlation 0.35 (form 0.28); swaps +2.8 over five rounds, 56% ahead
"""
import json
import math
import os
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
CACHE = os.path.join(HERE, ".cache")
WSL = "https://gaming.wslfootball.com/feeds/"
SWE = "https://fantasy.allsvenskan.se/api/"
GAMES = {
    "wsl": {"goal": {1: 6, 2: 6, 3: 5, 4: 4}, "cs": {1: 4, 2: 4, 3: 1, 4: 0}, "from": 5},
    "allsvenskan": {"goal": {1: 6, 2: 6, 3: 5, 4: 5}, "cs": {1: 5, 2: 4, 3: 1, 4: 0}, "from": 6},
}


def fetch(url):
    for i in range(3):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (stick-or-swap)"})
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read())
        except Exception:
            if i == 2:
                raise
            time.sleep(2 * (i + 1))


# ── Shared engine ──────────────────────────────────────────────────────────
# player: id, pos, team, games [{w, min, pts, g, a, sot, kp, ap, gp, asp, cs, gc}]
# fixture: w, h, a, hs, as, lg      (points: ap appearance, gp goals, asp assists, cs, gc)

class Model:
    KS, KG, KA, KO, DECAY = 6, 900, 900, 450, 0.6

    def __init__(self, players, fixtures, target, rules):
        self.t, self.rules, self.fx = target, rules, fixtures
        self.league = {}
        for f in fixtures:
            self.league[f["h"]] = self.league[f["a"]] = f["lg"]
        self.weeks = {}
        for f in fixtures:
            self.weeks.setdefault(f["h"], set()).add(f["w"])
            self.weeks.setdefault(f["a"], set()).add(f["w"])
        self.rates = {lg: self._rates(lg) for lg in {f["lg"] for f in fixtures}}
        goals = sots = assists = keys = 0
        self.avg = {p: [0, 0, 0, 0] for p in (1, 2, 3, 4)}
        for p in players:
            for m in self._past(p):
                goals += m["g"]; sots += m["sot"] or 0; assists += m["a"]; keys += m["kp"] or 0
                a = self.avg[p["pos"]]
                a[0] += m["min"]; a[1] += m["g"]; a[2] += m["a"]; a[3] += self._other(m)
        self.per_shot = goals / sots if sots else 0
        self.per_key = assists / keys if keys else 0

    def _past(self, p):
        return [m for m in p["games"] if m["w"] < self.t]

    @staticmethod
    def _other(m):
        return m["pts"] - m["ap"] - m["gp"] - m["asp"] - m["cs"] - m["gc"]

    def _rates(self, lg):
        xf, ga, n, s, c = {}, {}, {}, 0, 0
        for f in self.fx:
            if f["lg"] != lg or f["w"] >= self.t or f["hs"] is None:
                continue
            for a, b, g in ((f["h"], f["a"], f["hs"]), (f["a"], f["h"], f["as"])):
                xf[a] = xf.get(a, 0) + g; ga[b] = ga.get(b, 0) + g; n[a] = n.get(a, 0) + 1
                s += g; c += 1
        mu = s / c if s else 1.4
        r = lambda d, t: (d.get(t, 0) + self.KS * mu) / (n.get(t, 0) + self.KS) / mu
        return {"mu": mu, "att": lambda t: r(xf, t), "def": lambda t: r(ga, t)}

    def player(self, p):
        """A function giving projected points in week w, or None with under 90 minutes played."""
        past = self._past(p)
        mins = sum(m["min"] for m in past)
        if mins < 90 or p["team"] not in self.league:
            return None
        by = {m["w"]: m for m in past}
        rm = r60 = rp = rw = 0.0
        for k in self.weeks[p["team"]]:
            if k >= self.t:
                continue
            w = self.DECAY ** (self.t - 1 - k); rw += w; m = by.get(k)
            if m:
                rm += w * m["min"]; r60 += w * (m["min"] >= 60); rp += w * (m["min"] > 0)
        if not rw:
            return None
        em, p60, pp = rm / rw / 90, r60 / rw, rp / rw
        tot = lambda k: sum(m[k] or 0 for m in past)
        xg = 0.35 * tot("g") + 0.65 * tot("sot") * self.per_shot if self.per_shot else tot("g")
        xa = 0.35 * tot("a") + 0.65 * tot("kp") * self.per_key if self.per_key else tot("a")
        pm, pg, pa, po = self.avg[p["pos"]]
        g90 = (xg + pg / pm * self.KG) / (mins + self.KG) * 90
        a90 = (xa + pa / pm * self.KA) / (mins + self.KA) * 90
        o90 = (sum(map(self._other, past)) + po / pm * self.KO) / (mins + self.KO) * 90
        q, t, pos = self.rates[self.league[p["team"]]], p["team"], p["pos"]

        def week(w):
            x = 0.0
            for f in self.fx:
                if f["w"] != w or t not in (f["h"], f["a"]):
                    continue
                home = f["h"] == t; opp = f["a"] if home else f["h"]
                lam = q["mu"] * q["att"](opp) * q["def"](t) * (0.9 if home else 1.1)
                x += pp + p60 + em * (q["def"](opp) * (1.1 if home else 0.9) * (g90 * self.rules["goal"][pos] + a90 * 3) + o90)
                x += p60 * math.exp(-lam) * self.rules["cs"][pos] - (p60 * lam / 2 * 0.8 if pos < 3 else 0)
            return x
        return week

    def fixtures(self, team, weeks):
        out = []
        for f in self.fx:
            if f["w"] in weeks and team in (f["h"], f["a"]):
                home = f["h"] == team; opp = f["a"] if home else f["h"]; q = self.rates[f["lg"]]
                s = q["att"](opp) / q["def"](opp) * (0.9 if home else 1.1)
                out.append([f["w"], opp, int(home), 2 if s < 0.65 else 3 if s < 1.3 else 4 if s < 2 else 5])
        return sorted(out, key=lambda x: x[0])

    def missed(self, p):
        """A regular who has sat out one of the last three matches: the projection may be low."""
        played = sorted(k for k in self.weeks.get(p["team"], ()) if k < self.t)
        by = {m["w"]: m["min"] for m in p["games"]}
        mins = [by.get(k, 0) for k in played]
        return sum(m >= 60 for m in mins) >= 5 and min(mins[-3:]) < 30


def payload(game, players, fixtures, teams, target, current, deadline, weeks):
    model, out, rest = Model(players, fixtures, target, GAMES[game]), [], {}
    for p in players:
        f = model.player(p)
        if p.get("gone"):
            continue
        if f is None:
            rest[p["id"]] = [p["n"], p["team"], p["pos"], p["c"], p["pts"], 0]
            continue
        x = [f(w) for w in weeks]
        first = x[0] * p["avail"] / 100
        fx = [[w, teams[o][0], h, d] for w, o, h, d in model.fixtures(p["team"], set(weeks))]
        out.append({"id": p["id"], "n": p["n"], "f": p["f"], "t": p["team"], "p": p["pos"], "c": p["c"], "x": round(first, 1),
                    "v": round(first + sum(x[1:]), 1), "pts": p["pts"], "a": p["avail"], "w": p["news"], "k": False,
                    "o": p["own"], **({"m": 1} if model.missed(p) else {}), "fx": fx})
    return {"game": game, "gw": target, "to": weeks[-1], "current": current, "deadline": deadline, "stale": False,
            "updated": datetime.now(timezone.utc).isoformat(timespec="minutes"), "teams": teams, "players": out, "rest": rest}


# ── WSL Fantasy ────────────────────────────────────────────────────────────

def wsl_weeks(target, unlimited, last=26):
    """A swap only counts until the next matchweek with unlimited transfers."""
    stop = min([w for w in unlimited if w > target] + [last + 1])
    return list(range(target, min(stop, target + 5)))


def build_wsl(get=fetch):
    val = lambda path: get(WSL + path)["Data"]["Value"]
    tour = val("tour/details/1.json")
    target, last = tour["upcMatchdayId"], tour["lpMatchdayId"]
    raw, fixtures = val(f"players/matchday_en_1_{target}.json"), val("fixtures/fixtures_en_1.json")
    raw = list(raw.values()) if isinstance(raw, dict) else raw
    fixtures = list(fixtures.values()) if isinstance(fixtures, dict) else fixtures
    short = lambda i: i.split("::")[-1]
    file = os.path.join(CACHE, "wsl.json")
    try:
        with open(file, encoding="utf-8") as f:
            cache = json.load(f)
    except (OSError, ValueError):
        cache = {}

    def history(p):
        # One request a player, repeated only when a matchweek or the player's points have changed.
        i, key = short(p["playerId"]), f"{last}/{p.get('totalPoints')}"
        old = cache.get(i)
        if old and old["key"] == key:
            return i, old
        rows = []
        for m in val(f"popup/stats/player_en_1_{p['playerId']}.json").get("matchdayStats") or []:
            rows.append([m["matchdayId"], m["onField"], m["totalPoints"], m["goals"], m["assists"], m["shotsOnTarget"], m["keyPasses"],
                         m["onFieldPoints"], m["goalsPoints"], m["assistsPoints"], m["cleanSheetPoints"], m["goalsConcededPoints"],
                         short(m["matchId"]), m["homeScore"], m["awayScore"]])
        return i, {"key": key, "rows": rows}

    with ThreadPoolExecutor(6) as ex:
        cache = dict(ex.map(history, raw))
    os.makedirs(CACHE, exist_ok=True)
    with open(file, "w", encoding="utf-8") as f:
        json.dump(cache, f)
    score = {r[12]: (r[13], r[14]) for c in cache.values() for r in c["rows"]}
    names = ("w", "min", "pts", "g", "a", "sot", "kp", "ap", "gp", "asp", "cs", "gc")
    fx = []
    for f in fixtures:
        s = score.get(short(f["matchId"]), (None, None))
        fx.append({"w": f["matchdayId"], "h": short(f["homeTeamId"]), "a": short(f["awayTeamId"]), "hs": s[0], "as": s[1], "lg": f["competitionId"]})
    teams, players = {}, []
    for p in raw:
        i, t = short(p["playerId"]), short(p["teamId"])
        teams[t] = [p["teamAcronymName"], p["teamShortName"]]
        ok = p.get("availabilityStatus", 1) == 1
        players.append({"id": i, "n": p["mediaShortName"], "f": f"{p['mediaFirstName']} {p['mediaLastName']}", "pos": p["skillId"], "team": t,
                        "c": round(p["valuation"] * 10), "pts": p.get("totalPoints") or 0, "own": p.get("selectedPercentage") or 0,
                        "avail": 100 if ok else 0, "news": "" if ok else "marked as unavailable in WSL Fantasy", "gone": not p.get("isActive", 1),
                        "games": [dict(zip(names, r)) for r in cache[i]["rows"]]})
    unlimited = tour.get("unlimitedTransferMatchdayIds") or []
    weeks = wsl_weeks(target, unlimited)
    d = payload("wsl", players, fx, teams, target, last, tour["deadlineDate"].rstrip("Z") + "Z", weeks)
    d["free"] = min([w for w in unlimited if w >= target], default=None)
    return d


# ── Allsvenskan Fantasy (same platform as FPL) ─────────────────────────────

def build_allsvenskan(get=fetch, target=None):
    boot, fixtures = get(SWE + "bootstrap-static/"), get(SWE + "fixtures/")
    events = boot["events"]
    nxt = next((e for e in events if e["is_next"]), None)
    cur = next((e["id"] for e in events if e["is_current"]), 0)
    test = target is not None
    if not test:
        if not nxt or nxt["id"] < GAMES["allsvenskan"]["from"]:
            check = None
            if not nxt and cur == 30:  # proves the data still loads, ready for next season
                c = build_allsvenskan(get, 26)
                check = [[p["n"], p["v"]] for p in sorted(c["players"], key=lambda p: -p["v"])[:5]]
            return {"game": "allsvenskan", "off": "season" if not nxt else "early", "year": events[0]["deadline_time"][:4], "check": check,
                    "updated": datetime.now(timezone.utc).isoformat(timespec="minutes")}
        target = nxt["id"]
    games = {}
    ident = {"minutes": "ap", "goals_scored": "gp", "assists": "asp", "clean_sheets": "cs", "goals_conceded": "gc"}
    for w in range(1, target):
        for x in get(SWE + f"event/{w}/live/")["elements"]:
            s = x["stats"]
            m = {"w": w, "min": s["minutes"], "pts": s["total_points"], "g": s["goals_scored"], "a": s["assists"], "sot": None,
                 "kp": s.get("key_passes"), "ap": 0, "gp": 0, "asp": 0, "cs": 0, "gc": 0}
            for e in x.get("explain") or []:
                for v in e["stats"]:
                    if v["identifier"] in ident:
                        m[ident[v["identifier"]]] += v["points"]
            games.setdefault(x["id"], []).append(m)
    teams = {t["id"]: [t["short_name"], t["name"]] for t in boot["teams"]}
    fx = [{"w": f["event"], "h": f["team_h"], "a": f["team_a"], "hs": f["team_h_score"], "as": f["team_a_score"], "lg": 1} for f in fixtures if f["event"]]
    players = []
    for p in boot["elements"]:
        if p["element_type"] not in (1, 2, 3, 4):
            continue
        ch = p.get("chance_of_playing_next_round")
        players.append({"id": p["id"], "n": p["web_name"], "f": f"{p['first_name']} {p['second_name']}", "pos": p["element_type"], "team": p["team"],
                        "c": p["now_cost"], "pts": p["total_points"], "own": float(p["selected_by_percent"]), "news": p.get("news") or "",
                        "avail": 100 if test else ch if ch is not None else 100 if p["status"] == "a" else 0, "gone": p["status"] == "u" and not test,
                        "games": games.get(p["id"], [])})
    weeks = list(range(target, min(len(events), target + 4) + 1))
    deadline = next(e["deadline_time"] for e in events if e["id"] == target)
    return payload("allsvenskan", players, fx, teams, target, cur, deadline, weeks)


def main():
    """Each game on its own: one failing never harms the others, or its own last good file."""
    for name, build in (("wsl", build_wsl), ("allsvenskan", build_allsvenskan)):
        try:
            d = build()
            if not d.get("off") and len(d["players"]) < 150:
                raise ValueError(f"only {len(d['players'])} players")
            with open(os.path.join(HERE, f"data-{name}.json"), "w", encoding="utf-8") as f:
                json.dump(d, f, ensure_ascii=False, separators=(",", ":"))
            print(f"{name}: {'off, ' + d['off'] if d.get('off') else str(len(d['players'])) + ' players, week ' + str(d['gw'])} {d.get('check') or ''}")
        except Exception as e:
            print(f"::warning::{name} not updated: {type(e).__name__} {e}")


if __name__ == "__main__":
    main()
