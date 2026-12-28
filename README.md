# Stick or Swap

A free transfer checker for fantasy football managers. Pick a player to sell and see whether to stick or swap.

Three stand-alone tools share this repository:

- `index.html`: FPL
- `wsl.html`: WSL Fantasy
- `allsvenskan.html`: Allsvenskan Fantasy, in Swedish (wording in `swedish.py`)

Don't edit those three directly. Change `page.template` or the settings in `make_pages.py`, then run `python make_pages.py`.

- `build_data.py` and `fpl_data.py` write `data.json` for FPL.
- `games.py` writes `data-wsl.json` and `data-allsvenskan.json`.
- GitHub runs both twice a day.

Not affiliated with or endorsed by the Premier League, Fantasy Premier League, WSL Football or Allsvenskan.
