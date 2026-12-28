"""Builds the three stand-alone pages from page.template. Edit page.template or the settings here, then run: python make_pages.py"""
import html
import json
import os

HERE = os.path.dirname(os.path.abspath(__file__))
SITE = "https://onrbert0364-sudo.github.io/stick-or-swap/"
GAMES = {
    "fpl": {
        "file": "index.html", "url": "", "image": "preview.png", "who": "FPL managers",
        "desc": "Should you make that transfer? Load your FPL team or pick a player, and see whether to stick or swap.",
        "js": {"name": "FPL", "data": "data.json", "wk": "gameweek", "W": "GW", "he": "he", "him": "him", "his": "his", "sign": "£"},
        "proof": [
            "Replayed over Gameweeks 6 to 17 of 2026/27, one-for-one swaps gained about 3 points over five gameweeks. 59% came out ahead of keeping the player.",
            "The whole-team check was replayed on 86 real teams, starting from Gameweeks 6 to 13. Its top pick added about 4 points over five gameweeks, and 66% of teams came out ahead. 31% came out behind.",
            "Swaps chosen on recent form gained almost nothing, and 50% came out ahead.",
            "So this tilts the odds. It doesn't predict the future, and some spells went backwards.",
            "It uses minutes, expected goals and assists, defensive points, bonus and fixtures. It doesn't know about rotation hints or press conferences."
        ],
        "foot": "Free, and made by a fan. Not affiliated with or endorsed by the Premier League or Fantasy Premier League. Your team ID and saved swaps stay in this browser. Loading a team asks FPL for it through a small Google script.",
    },
    "wsl": {
        "file": "wsl.html", "url": "wsl", "image": "preview-wsl.png", "who": "WSL Fantasy managers",
        "desc": "Should you make that transfer? Pick a WSL Fantasy player to sell, and see whether to stick or swap.",
        "js": {"name": "WSL Fantasy", "data": "data-wsl.json", "wk": "matchweek", "W": "MW", "he": "she", "him": "her", "his": "her", "sign": "£"},
        "proof": [
            "Replayed on Matchweeks 5 to 13 of 2026/27, swaps chosen this way gained about 5 points over five matchweeks. 64% came out ahead and 33% behind.",
            "That leans on one player: O. Hurtré was a quarter of the picks. Without her the gain was under 2 points, and 53% came out ahead.",
            "Swaps chosen on recent form gained about 1 point, and 55% came out ahead.",
            "A swap only counts until the next matchweek with unlimited transfers. Over a single matchweek the gain was just 0.3 points.",
            "It uses minutes, goals, shots on target, assists, key passes, bonus and fixtures. It can't load your squad: WSL Fantasy keeps teams behind a login.",
        ],
        "foot": "Free, and made by a fan. Not affiliated with or endorsed by WSL Football or WSL Fantasy. Saved swaps stay in this browser.",
    },
    "allsvenskan": {
        "file": "allsvenskan.html", "url": "allsvenskan", "image": "preview-allsvenskan.png", "who": "Allsvenskan Fantasy managers",
        "desc": "Should you make that transfer? Pick an Allsvenskan Fantasy player to sell, and see whether to stick or swap.",
        "js": {"name": "Allsvenskan Fantasy", "data": "data-allsvenskan.json", "wk": "round", "W": "R", "he": "he", "him": "him", "his": "his", "sign": ""},
        "proof": [
            "Replayed over rounds 6 to 30 of 2026, swaps chosen this way gained about 3 points over five rounds. 56% came out ahead and 41% behind.",
            "Swaps chosen on recent form gained almost nothing, and 47% came out ahead.",
            "It uses minutes, goals, assists, key passes, bonus and fixtures. The game doesn't publish expected goals, so projections are less certain.",
        ],
        "foot": "Free, and made by a fan. Not affiliated with or endorsed by Allsvenskan or Allsvenskan Fantasy. Saved swaps stay in this browser.",
    },
}


def head(g):
    e = lambda s: html.escape(s, quote=True)
    title, url, game = f"Stick or Swap: transfer checker for {g['who']}", SITE + g["url"], g["js"]["name"]
    og = {"type": "website", "site_name": "Stick or Swap", "title": f"Stick or Swap: free {game} transfer checker", "description": g["desc"], "url": url,
          "image": SITE + g["image"], "image:type": "image/png", "image:width": "1200", "image:height": "630",
          "image:alt": "Substitution board reading Stick or Swap, on a football pitch"}
    return (f'<title>{e(title)}</title><meta name="description" content="A free transfer checker for {e(g["who"])}. Pick a player to sell and see whether to stick or swap.">\n'
            + "".join(f'<meta property="og:{k}" content="{e(v)}">' for k, v in og.items())
            + f'\n<meta name="twitter:card" content="summary_large_image"><link rel="canonical" href="{e(url)}">\n<link rel="icon" href="data:,">')


if __name__ == "__main__":
    with open(os.path.join(HERE, "page.template"), encoding="utf-8") as f:
        page = f.read()
    for gid, g in GAMES.items():
        proof = '<ul style="padding-left:20px;margin:0">' + "\n".join(f"<li>{html.escape(html.unescape(x), quote=False)}</li>" for x in g["proof"]) + "</ul>"
        out = page
        for k, v in {"gid": gid, "G": json.dumps(g["js"], ensure_ascii=False), "head": head(g), "who": g["who"], "name": g["js"]["name"],
                     "proof": proof, "foot": html.escape(g["foot"], quote=False)}.items():
            assert "{{" + k + "}}" in out, k
            out = out.replace("{{" + k + "}}", v)
        assert "{{" not in out
        with open(os.path.join(HERE, g["file"]), "w", encoding="utf-8") as f:
            f.write(out)
        print(g["file"], len(out))
