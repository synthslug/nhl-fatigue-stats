"""
Shot-level play-by-play — build 1.0 (2026-12-21). For goalie research (MarketData ledger L019).

For each finished game (regular season + playoffs, from data/nhl_box.db) fetches the play-by-play once and writes one row per
shot attempt (goal, shot-on-goal, missed-shot, blocked-shot) to data/nhl_shots.csv.gz:

  game_id, date, period, t (seconds into the period), type, shoot_team / def_team (abbrevs), is_home_shot,
  goalie (goalieInNetId; empty = empty net), shooter, x, y (feed coordinates), shot_type, situation (feed situationCode,
  away goalie | away skaters | home skaters | home goalie), home_def_side (side the home team defends this period),
  prev_type / prev_dt / prev_zone / prev_same_team: the previous play of any kind (zone from the SHOOTING team's view: O/N/D),
  prev_shot_dt: seconds since the shooting team's previous attempt in the period (rebounds).

Overtime / shootout plays are left out (periods 1-3 only). Resumable: games already in the file are skipped.
Usage: python -m backend.shots --start-date 2025-09-01 [--end-date 2026-06-30] [--minutes 100] [--sample GAME_ID]
"""
import argparse, os, sqlite3, time
import pandas as pd

from pipeline import nhl_api

OUT = "data/nhl_shots.csv.gz"
BOX = "data/nhl_box.db"
SHOTS = {"goal", "shot-on-goal", "missed-shot", "blocked-shot"}
FLIP = {"O": "D", "D": "O", "N": "N"}


def secs(s):
    m, x = (s or "0:0").split(":"); return int(m) * 60 + int(x)


def game_rows(game_id):
    data = nhl_api._get(f"{nhl_api.WEB_BASE}/gamecenter/{game_id}/play-by-play")
    home, away = data["homeTeam"], data["awayTeam"]
    ab = {home["id"]: home["abbrev"], away["id"]: away["abbrev"]}
    rows = []; prev = None; last_shot = {}
    for p in data.get("plays", []):
        per = (p.get("periodDescriptor") or {}).get("number")
        if per not in (1, 2, 3): continue
        t = secs(p.get("timeInPeriod")); typ = p.get("typeDescKey"); d = p.get("details") or {}
        owner = d.get("eventOwnerTeamId")
        if prev is not None and prev["per"] != per: prev = None; last_shot = {}
        if typ in SHOTS and owner in ab:
            # on a blocked shot the owner can be the blocking team: the shooter's team is the other one in that case
            shoot = owner
            def_team = [k for k in ab if k != shoot][0]
            if typ == "blocked-shot":
                # zoneCode is from the owner's view; a block in the owner's D zone means the owner blocked -> shooter is the other
                if d.get("zoneCode") == "D": shoot, def_team = def_team, shoot
            pz = None
            if prev is not None and prev["zone"] is not None:
                pz = prev["zone"] if prev["team"] == shoot else FLIP.get(prev["zone"])
            rows.append(dict(game_id=game_id, period=per, t=t, type=typ, shoot_team=ab[shoot], def_team=ab[def_team],
                             is_home_shot=int(shoot == home["id"]), goalie=d.get("goalieInNetId"),
                             shooter=d.get("shootingPlayerId") or d.get("scoringPlayerId"), x=d.get("xCoord"), y=d.get("yCoord"),
                             shot_type=d.get("shotType"), situation=p.get("situationCode"),
                             home_def_side=p.get("homeTeamDefendingSide"),
                             prev_type=prev["type"] if prev else None, prev_dt=(t - prev["t"]) if prev else None,
                             prev_zone=pz, prev_same_team=(int(prev["team"] == shoot) if prev and prev["team"] is not None else None),
                             prev_shot_dt=(t - last_shot[shoot]) if shoot in last_shot else None))
            last_shot[shoot] = t
        prev = dict(per=per, t=t, type=typ, team=owner, zone=d.get("zoneCode"))
    return rows


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--start-date", default="2025-09-01"); ap.add_argument("--end-date")
    ap.add_argument("--minutes", type=float, default=float(os.environ.get("SHOTS_MINUTES", "100")))
    ap.add_argument("--sample", type=int)
    a = ap.parse_args()
    if a.sample:
        r = pd.DataFrame(game_rows(a.sample)); print(r.head(25).to_string()); print(r.groupby(["shoot_team", "type"]).size()); return
    b = sqlite3.connect(BOX)
    end = a.end_date or time.strftime("%Y-%m-%d", time.gmtime(time.time() - 86400))
    games = pd.read_sql("select game_id, date from games where game_type in (2,3) and date >= ? and date <= ? order by date",
                        b, params=(a.start_date, end))
    have = pd.read_csv(OUT) if os.path.exists(OUT) else pd.DataFrame(columns=["game_id"])
    done = set(have.game_id.astype(int)); todo = [g for g in games.game_id if g not in done]
    dates = dict(zip(games.game_id, games.date))
    print(f"{len(games)} games in range, {len(todo)} to do", flush=True)
    t_end = time.time() + a.minutes * 60; new = []; errs = 0; n = 0
    for i, g in enumerate(todo):
        if time.time() > t_end: print("time budget reached", flush=True); break
        try:
            rows = game_rows(int(g))
            for r in rows: r["date"] = dates[g]
            new += rows; n += 1
        except Exception as e:
            errs += 1; print(f"  {g}: {e}", flush=True)
        if (i + 1) % 100 == 0: print(f"  {i + 1}/{len(todo)}", flush=True)
        time.sleep(0.15)
    if new:
        out = pd.concat([have, pd.DataFrame(new)], ignore_index=True)
        out.to_csv(OUT, index=False)
    print(f"added {n} games, {errs} errors, file has {len(set(pd.read_csv(OUT).game_id)) if os.path.exists(OUT) else 0} games", flush=True)


if __name__ == "__main__":
    main()
