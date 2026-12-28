"""Writes data.json for the website. Run by GitHub twice a day, or by hand: python build_data.py"""
import json
import os
import sys
from datetime import datetime, timezone

import fpl_data as F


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
                    **({"r": F.five_if_playing(s, i)} if F.missed_recent(s, i) else {}),
                    "fx": [[f["gw"], f["opp"], int(f["home"]), f["fdr"]] for f in fx]})
    return {"gw": s.target, "current": s.current, "deadline": s.deadline, "stale": s.stale,
            "updated": datetime.fromtimestamp(s.fetched, timezone.utc).isoformat(timespec="minutes"),
            "teams": {i: [t["short"], t["name"]] for i, t in s.teams.items()}, "players": out}


if __name__ == "__main__":
    d = payload(F.build_state(0))
    # Never replace good data with a bad download.
    if d["stale"] or len(d["players"]) < 150:
        sys.exit(f"Data looks wrong ({len(d['players'])} players, stale={d['stale']}); data.json left as it was")
    with open(os.path.join(F.SCRIPT_DIR, "data.json"), "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, separators=(",", ":"))
    print(f"Wrote {len(d['players'])} players for GW{d['gw']}")
