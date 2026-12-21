"""
Per-player, per-period ice time, shifts and rest — build 1.0 (2026-12-21). For position-split fatigue research (forwards vs
defencemen, a player's load against his own norm, rest between shifts).

For each finished game (regular season + playoffs, from data/nhl_box.db) fetches the shift chart and play-by-play once and
writes one row per (game, skater, period 1-3) to data/nhl_player_period.csv.gz:
  game_id, date, player_id, team, pos_group (F/D from the box score), period,
  toi_s, toi_es_s (5v5 seconds), shifts, long60 / long75 / long90 (shifts longer than 60 / 75 / 90 s), max_shift, mean_shift,
  rests (bench gaps between two shifts inside the period), rest_lt60 / rest_lt90 (gaps under 60 / 90 s), mean_rest,
  long75_es (shifts > 75 s that were 5v5 for at least half their length)
Shift-chart segments that touch (gap <= 1 s) are merged into one shift, so a shift split at a whistle counts once.
Overtime is left out. Resumable: games already in the file are skipped.
Usage: python -m backend.player_period --start-date 2025-09-01 [--end-date ...] [--minutes 100] [--sample GAME_ID]
"""
import argparse, os, sqlite3, time
import pandas as pd

from pipeline import nhl_api
from pipeline.pbp import normalize_events
from pipeline.shifts import parse_shifts
from pipeline.strength import build_strength_timeline, overlap_5v5_seconds

OUT = "data/nhl_player_period.csv.gz"
BOX = "data/nhl_box.db"


def merged(segs):
    segs = sorted(segs); out = []
    for s, e in segs:
        if out and s - out[-1][1] <= 1: out[-1] = (out[-1][0], max(out[-1][1], e))
        else: out.append((s, e))
    return out


def game_rows(game_id, pos):
    raw_shifts = nhl_api.fetch_shift_chart(game_id); shifts = parse_shifts(raw_shifts)
    events = normalize_events(nhl_api.fetch_play_by_play(game_id))
    if not shifts or not events: raise RuntimeError("empty shifts or play-by-play")
    abbrev = {s["teamId"]: s["teamAbbrev"] for s in raw_shifts if s.get("teamId") and s.get("teamAbbrev")}
    tl = build_strength_timeline(events)
    by = {}
    for s in shifts: by.setdefault((s["player_id"], s["team_id"]), []).append((s["start_abs"], s["end_abs"]))
    rows = []
    for (pid, tid), segs in by.items():
        pg = pos.get(pid)
        if pg not in ("F", "D"): continue                                     # goalies / unknown left out
        for per in (1, 2, 3):
            lo, hi = (per - 1) * 1200, per * 1200
            sh = merged([(max(s, lo), min(e, hi)) for s, e in segs if min(e, hi) > max(s, lo)])
            if not sh: continue
            d = [e - s for s, e in sh]; gaps = [sh[i + 1][0] - sh[i][1] for i in range(len(sh) - 1)]
            es = [overlap_5v5_seconds(tl, s, e) for s, e in sh]
            rows.append(dict(game_id=game_id, player_id=pid, team=abbrev.get(tid), pos_group=pg, period=per,
                             toi_s=round(sum(d), 1), toi_es_s=round(sum(es), 1), shifts=len(d),
                             long60=sum(x > 60 for x in d), long75=sum(x > 75 for x in d), long90=sum(x > 90 for x in d),
                             max_shift=round(max(d), 1), mean_shift=round(sum(d) / len(d), 1),
                             rests=len(gaps), rest_lt60=sum(g < 60 for g in gaps), rest_lt90=sum(g < 90 for g in gaps),
                             mean_rest=round(sum(gaps) / len(gaps), 1) if gaps else None,
                             long75_es=sum(x > 75 and y >= 0.5 * x for x, y in zip(d, es))))
    return rows


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--start-date", default="2025-09-01"); ap.add_argument("--end-date")
    ap.add_argument("--minutes", type=float, default=float(os.environ.get("PP_MINUTES", "100")))
    ap.add_argument("--sample", type=int)
    a = ap.parse_args()
    b = sqlite3.connect(BOX)
    pg = pd.read_sql("select game_id, player_id, pos_group from player_games", b)
    posmap = {g: dict(zip(d.player_id, d.pos_group)) for g, d in pg.groupby("game_id")}
    if a.sample:
        r = pd.DataFrame(game_rows(a.sample, posmap.get(a.sample, {}))); print(r.sort_values(["team", "pos_group", "period"]).to_string()); return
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
            rows = game_rows(int(g), posmap.get(int(g), {}))
            for r in rows: r["date"] = dates[g]
            new += rows; n += 1
        except Exception as e:
            errs += 1; print(f"  {g}: {str(e)[:160]}", flush=True)
        if (i + 1) % 100 == 0: print(f"  {i + 1}/{len(todo)}", flush=True)
        time.sleep(0.15)
    if new: pd.concat([have, pd.DataFrame(new)], ignore_index=True).to_csv(OUT, index=False)
    print(f"added {n} games, {errs} errors, file has {len(set(pd.read_csv(OUT).game_id)) if os.path.exists(OUT) else 0} games", flush=True)


if __name__ == "__main__":
    main()
