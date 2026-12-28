"""Writes data.json for the website. Run by GitHub twice a day, or by hand: python build_data.py"""
import json
import os
import sys
from datetime import datetime, timezone

import fpl_data as F

LEAGUE = 190258  # Attanasio's Army: its teams can be loaded by name
DATA = os.path.join(F.SCRIPT_DIR, "data.json")


def league_teams():
    """Team names and IDs only. Keeps the last good list if FPL doesn't answer."""
    try:
        out, page = [], 1
        while page <= 10:
            d = F.fetch_json(f"leagues-classic/{LEAGUE}/standings/?page_standings={page}")["standings"]
            out += [[x["entry_name"], x["entry"]] for x in d["results"]]
            if not d["has_next"]:
                break
            page += 1
        if out:
            return out
    except Exception as e:
        print(f"League list not updated ({e})")
    try:
        with open(DATA, encoding="utf-8") as f:
            return json.load(f).get("league", [])
    except (OSError, ValueError):
        return []


def payload(s):
    out = []
    for i, p in s.players.items():
        if s.proj[i][0] is None or p["status"] == "u":
            continue
        fx = F.next_fixtures(s, p["team"])
        out.append({"id": i, "n": p["web_name"], "f": f"{p['first_name']} {p['second_name']}",
                    "t": p["team"], "p": p["element_type"], "c": p["now_cost"], "x": F.next_pts(s, i), "v": F.five_pts(s, i),
                    "pts": p["total_points"], "a": round(F.availability(p) * 100), "w": p.get("news") or "",
                    "k": p.get("penalties_order") == 1, "o": p["selected_by_percent"],
                    **({"r": F.five_if_back(s, i)} if F.missed_recent(s, i) else {}),
                    "fx": [[f["gw"], f["opp"], int(f["home"]), f["fdr"]] for f in fx]})
    listed = {p["id"] for p in out}
    rest = {i: [p["web_name"], p["team"], p["element_type"], p["now_cost"], p["total_points"], int(p["status"] == "u")]
            for i, p in s.players.items() if i not in listed}
    return {"rest": rest, "gw": s.target, "current": s.current, "deadline": s.deadline, "stale": s.stale,
            "updated": datetime.fromtimestamp(s.fetched, timezone.utc).isoformat(timespec="minutes"),
            "teams": {i: [t["short"], t["name"]] for i, t in s.teams.items()}, "players": out}


if __name__ == "__main__":
    d = payload(F.build_state(0))
    # Never replace good data with a bad download.
    if d["stale"] or len(d["players"]) < 150:
        sys.exit(f"Data looks wrong ({len(d['players'])} players, stale={d['stale']}); data.json left as it was")
    d["league"] = league_teams()
    with open(DATA, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, separators=(",", ":"))
    print(f"Wrote {len(d['players'])} players for GW{d['gw']}")
