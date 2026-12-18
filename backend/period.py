"""
Per-period fatigue + outcomes — build 1.1 (2026-12-18).

1.1: blocked shots credited to the SHOOTER's team for attempts (the feed's eventOwnerTeamId on a block may be the blocking team);
     new columns: blocks (shots blocked by the team, all / top-9), top-9 long shifts split into even strength (5v5 for most of
     the shift) and special teams, special-teams ice time of the top-9. Writes data/nhl_period_v11.csv.gz (1.0 file kept).

For each finished game (from data/nhl_box.db), fetches the shift chart and play-by-play once and writes one row per
(game, team, period 1-3) to data/nhl_period.csv.gz:

  absorbed toll by component (physical, shift_forced, pursuit, zone_time, rush) = what the OPPONENTS inflicted on this team in
    that period, computed with the same pipeline/tolls.py functions and FII weights as the main pipeline, restricted to the
    period's events and shift intervals, each matchup weighted by this team's player's role weight; for all skaters and for
    this team's top-9 skaters by game TOI ("top"; top-6 F + top-3 D in practice)
  top-9 shift profile: shifts, shifts over 60 s and over 75 s, mean shift length, ice time (s)
  hits taken (all / top-9), fighting majors, penalty minutes
  outcomes: goals, shots on goal, shot attempts (all / 5v5) for and against, score after the period

Overtime and shootouts are left out (3v3 / no shifts). Resumable: games already in the file are skipped.
Usage: python -m backend.period --start-date 2025-09-01 [--end-date 2026-06-30] [--minutes 100] [--sample GAME_ID]
"""
import argparse, gzip, io, os, sqlite3, sys, time
import pandas as pd

from pipeline import nhl_api
from pipeline.pbp import normalize_events
from pipeline.shifts import parse_shifts, group_by_player, merge_intervals
from pipeline.tolls import physical_toll, shift_length_forced_toll, pursuit_toll, zone_time_toll, rush_toll
from pipeline.roles import compute_role_weights
from pipeline.fii import combine_tolls, FIIConfig
from pipeline.strength import build_strength_timeline, overlap_5v5_seconds

OUT = "data/nhl_period_v11.csv.gz"
BOX = "data/nhl_box.db"
COMP = ["physical", "shift_forced", "pursuit", "zone_time", "rush"]
SHOTS = {"shot-on-goal", "missed-shot", "blocked-shot", "goal"}


def clip(intervals, lo, hi):
    return [(max(s, lo), min(e, hi)) for s, e in intervals if min(e, hi) > max(s, lo)]


def game_rows(game_id, box_players, cfg=FIIConfig()):
    raw_plays = nhl_api.fetch_play_by_play(game_id)
    raw_shifts = nhl_api.fetch_shift_chart(game_id)
    events = normalize_events(raw_plays)
    shifts = parse_shifts(raw_shifts)
    if not shifts or not events:
        raise RuntimeError("empty shifts or play-by-play")
    abbrev_of = {}
    for s in raw_shifts:
        if s.get("teamId") and s.get("teamAbbrev"): abbrev_of[s["teamId"]] = s["teamAbbrev"]
    team_of = {s["player_id"]: s["team_id"] for s in shifts}
    tl = build_strength_timeline(events)
    def shooter_team(e):                                          # attempts belong to the shooter's team
        t = team_of.get(e.get("shooter_id"))
        if t is None and e.get("type") == "blocked-shot":
            b = team_of.get(e.get("blocker_id")); t = [x for x in set(team_of.values()) if x != b][0] if b is not None else None
        return t if t is not None else e.get("team_id")
    teams = sorted(set(team_of.values()))
    if len(teams) != 2: raise RuntimeError(f"expected 2 teams in shifts, got {teams}")
    by_player = {pid: merge_intervals(iv) for pid, iv in group_by_player(shifts).items()}
    raw_by_player = group_by_player(shifts)                       # unmerged, for shift-length counts

    # role weights and top-9 from the box DB (game TOI), keyed by team abbrev
    rw, top = {}, {}
    for t in teams:
        ab = abbrev_of.get(t)
        toi = {pid: m for pid, (tm, m) in box_players.items() if tm == ab and m}
        rw[t] = compute_role_weights(toi, floor=cfg.role_floor)
        top[t] = set(sorted(toi, key=toi.get, reverse=True)[:9])

    fights = {}                                                   # (period, team_id) -> fighting majors
    for p in raw_plays:
        if p.get("typeDescKey") == "penalty":
            d = p.get("details", {}) or {}
            if "fight" in str(d.get("descKey", "")).lower():
                k = (p.get("periodDescriptor", {}).get("number"), d.get("eventOwnerTeamId")); fights[k] = fights.get(k, 0) + 1
    pim = {}
    for p in raw_plays:
        if p.get("typeDescKey") == "penalty":
            d = p.get("details", {}) or {}
            k = (p.get("periodDescriptor", {}).get("number"), d.get("eventOwnerTeamId")); pim[k] = pim.get(k, 0) + (d.get("duration") or 0)

    rows = []; score = {t: 0 for t in teams}
    for per in (1, 2, 3):
        lo, hi = (per - 1) * 1200, per * 1200
        ev = [e for e in events if e.get("period") == per]
        iv = {pid: clip(x, lo, hi) for pid, x in by_player.items()}; iv = {k: v for k, v in iv.items() if v}
        absorbed = {t: {c: 0.0 for c in COMP} for t in teams}; absorbed_top = {t: {c: 0.0 for c in COMP} for t in teams}
        for a_team in teams:                                      # a_team's players inflict on the other team
            o_team = [t for t in teams if t != a_team][0]
            opp = {pid: v for pid, v in iv.items() if team_of.get(pid) == o_team}
            for pid, a_iv in iv.items():
                if team_of.get(pid) != a_team: continue
                tolls = combine_tolls(physical_toll(ev, pid), shift_length_forced_toll(a_iv, opp),
                                      pursuit_toll(ev, pid, a_team, o_team), zone_time_toll(ev, a_team, a_iv, opp),
                                      rush_toll(ev, a_team, opp), rw[o_team], cfg)
                for b, m in tolls.items():
                    for c in COMP:
                        v = m["components"][c] * m["role_weight"]
                        absorbed[o_team][c] += v
                        if b in top[o_team]: absorbed_top[o_team][c] += v
        for t in teams:
            o = [x for x in teams if x != t][0]
            segs = [(max(s, lo), min(e, hi)) for pid in top[t] for s, e in raw_by_player.get(pid, []) if min(e, hi) > max(s, lo)]
            durs = [e - s for s, e in segs]
            es = [overlap_5v5_seconds(tl, s, e) >= 0.5 * (e - s) for s, e in segs]
            st_s = sum((e - s) - overlap_5v5_seconds(tl, s, e) for s, e in segs)
            hits_taken = [e for e in ev if e.get("type") == "hit" and team_of.get(e.get("hittee_id")) == t]
            blocks = [e for e in ev if e.get("type") == "blocked-shot" and team_of.get(e.get("blocker_id")) == t]
            shots = [e for e in ev if e.get("type") in SHOTS]
            own = [e for e in shots if shooter_team(e) == t] + [e for e in ev if e.get("type") not in SHOTS and e.get("team_id") == t]
            opp_ev = [e for e in shots if shooter_team(e) == o] + [e for e in ev if e.get("type") not in SHOTS and e.get("team_id") == o]
            gf = sum(e["type"] == "goal" for e in own); ga = sum(e["type"] == "goal" for e in opp_ev)
            score[t] += gf
            r = dict(game_id=game_id, team=abbrev_of.get(t), opp=abbrev_of.get(o), period=per,
                     top_shifts=len(durs), top_long60=sum(d > 60 for d in durs), top_long75=sum(d > 75 for d in durs),
                     top_mean_shift=round(sum(durs) / len(durs), 2) if durs else None, top_toi_s=sum(durs),
                     hits_taken=len(hits_taken), hits_taken_top=sum(e.get("hittee_id") in top[t] for e in hits_taken),
                     top_long60_es=sum(d > 60 and x for d, x in zip(durs, es)), top_long75_es=sum(d > 75 and x for d, x in zip(durs, es)),
                     top_long60_st=sum(d > 60 and not x for d, x in zip(durs, es)), top_long75_st=sum(d > 75 and not x for d, x in zip(durs, es)),
                     top_st_s=round(st_s, 1), blocks=len(blocks), blocks_top=sum(e.get("blocker_id") in top[t] for e in blocks),
                     fights=fights.get((per, t), 0), pim=pim.get((per, t), 0),
                     gf=gf, ga=ga,
                     sog_f=sum(e["type"] in ("shot-on-goal", "goal") for e in own), sog_a=sum(e["type"] in ("shot-on-goal", "goal") for e in opp_ev),
                     att_f=sum(e["type"] in SHOTS for e in own), att_a=sum(e["type"] in SHOTS for e in opp_ev),
                     att5_f=sum(e["type"] in SHOTS and e.get("situation_code") == "1551" for e in own),
                     att5_a=sum(e["type"] in SHOTS and e.get("situation_code") == "1551" for e in opp_ev))
            for c in COMP:
                r[f"ab_{c}"] = round(absorbed[t][c], 3); r[f"abtop_{c}"] = round(absorbed_top[t][c], 3)
            rows.append(r)
        for r in rows[-2:]: r["score_for"] = score[[t for t in teams if abbrev_of.get(t) == r["team"]][0]]
        for r in rows[-2:]: r["score_against"] = [x["score_for"] for x in rows[-2:] if x["team"] != r["team"]][0]
    return rows


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--start-date", default="2025-09-01"); ap.add_argument("--end-date")
    ap.add_argument("--minutes", type=float, default=float(os.environ.get("PERIOD_MINUTES", "100")))
    ap.add_argument("--sample", type=int, help="one game id: print its rows, store nothing")
    a = ap.parse_args()
    b = sqlite3.connect(BOX)
    pg = pd.read_sql("select game_id, player_id, team, toi_minutes from player_games where pos_group != 'G'", b)
    bp = {g: {r.player_id: (r.team, r.toi_minutes) for r in d.itertuples()} for g, d in pg.groupby("game_id")}
    if a.sample:
        print(pd.DataFrame(game_rows(a.sample, bp.get(a.sample, {}))).T.to_string()); return
    end = a.end_date or time.strftime("%Y-%m-%d", time.gmtime(time.time() - 86400))
    games = pd.read_sql("select game_id, date from games where game_type in (2,3) and date >= ? and date <= ? order by date desc",
                        b, params=(a.start_date, end))
    have = pd.read_csv(OUT) if os.path.exists(OUT) else pd.DataFrame(columns=["game_id"])
    done = set(have.game_id.astype(int)); todo = [g for g in games.game_id if g not in done]
    print(f"{len(games)} games in range, {len(todo)} to do", flush=True)
    t_end = time.time() + a.minutes * 60; new = []; errs = 0
    for i, g in enumerate(todo):
        if time.time() > t_end: print("time budget reached", flush=True); break
        try:
            rows = game_rows(int(g), bp.get(int(g), {}))
            d = dict(zip(games.game_id, games.date))[g]
            for r in rows: r["date"] = d
            new += rows
        except Exception as e:
            errs += 1; print(f"  {g}: {e}", flush=True)
        if (i + 1) % 50 == 0: print(f"  {i + 1}/{len(todo)}", flush=True)
        time.sleep(0.2)
    if new:
        out = pd.concat([have, pd.DataFrame(new)], ignore_index=True).drop_duplicates(["game_id", "team", "period"], keep="last")
        out.to_csv(OUT, index=False)
    print(f"added {len(new) // 6} games, {errs} errors, file has {len(set(pd.read_csv(OUT).game_id)) if os.path.exists(OUT) else 0} games", flush=True)


if __name__ == "__main__":
    main()
