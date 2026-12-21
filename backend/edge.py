"""
NHL EDGE per-game skating distance collector — build 1.0 (2026-12-21).

EDGE only exposes a rolling last-10-games window, so history is built by collecting daily. Each run:
  skaters: every skater with a game in data/nhl_box.db in the last 45 days -> /v1/edge/skater-skating-distance-detail/{id}/now
  teams:   every NHL team (id from the stats API) -> /v1/edge/team-skating-distance-detail/{id}/now
and appends rows not already stored (key: player/team + game) to
  data/edge_skater_games.csv.gz  player_id, game_id, date, is_home, km_all, km_even, km_pp, toi_all, toi_even, toi_pp, fetched
  data/edge_team_games.csv.gz    team_id, team, game_id, date, is_home, km_all/even/pp/pk, toi_all/even/pp/pk, fetched
Distances are metric (km); TOI in seconds (team TOI = summed skater TOI).
Usage: python -m backend.edge [--days 45] [--limit N]
"""
import argparse, os, sqlite3, time
import pandas as pd, requests

from pipeline import nhl_api

BOX = "data/nhl_box.db"
OUT_S = "data/edge_skater_games.csv.gz"
OUT_T = "data/edge_team_games.csv.gz"
E = f"{nhl_api.WEB_BASE}/edge"


def km(d, k):
    v = (d.get(k) or {}).get("metric"); return round(v, 4) if v is not None else None


def gid(link):
    try: return int(str(link).rstrip("/").split("/")[-1])
    except Exception: return None


def rows_from(last10, extra, pk=False):
    out = []
    for g in last10 or []:
        r = dict(extra, game_id=gid(g.get("gameCenterLink")), date=g.get("gameDate"),
                 is_home=int(bool(g.get("playerOnHomeTeam", g.get("isHomeTeam")))),
                 km_all=km(g, "distanceSkatedAll"), km_even=km(g, "distanceSkatedEven"), km_pp=km(g, "distanceSkatedPP"),
                 toi_all=g.get("toiAll"), toi_even=g.get("toiEven"), toi_pp=g.get("toiPP"))
        if pk: r.update(km_pk=km(g, "distanceSkatedPK"), toi_pk=g.get("toiPK"))
        if r["game_id"]: out.append(r)
    return out


def append(path, new, key):
    if not new: return 0
    have = pd.read_csv(path) if os.path.exists(path) else pd.DataFrame()
    n0 = len(have)
    out = pd.concat([have, pd.DataFrame(new)], ignore_index=True).drop_duplicates(key, keep="first")
    out.to_csv(path, index=False); return len(out) - n0


def main():
    ap = argparse.ArgumentParser(); ap.add_argument("--days", type=int, default=45); ap.add_argument("--limit", type=int)
    a = ap.parse_args(); now = time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime())
    since = time.strftime("%Y-%m-%d", time.gmtime(time.time() - a.days * 86400))
    b = sqlite3.connect(BOX)
    ids = pd.read_sql("select distinct player_id from player_games where pos_group != 'G' and date >= ?", b, params=(since,)).player_id.tolist()
    if a.limit: ids = ids[:a.limit]
    print(f"{len(ids)} skaters with a game since {since}", flush=True)
    new, errs = [], 0
    for i, p in enumerate(ids):
        try:
            d = nhl_api._get(f"{E}/skater-skating-distance-detail/{int(p)}/now")
            new += rows_from(d.get("skatingDistanceLast10"), dict(player_id=int(p), fetched=now))
        except Exception as e:
            errs += 1; print(f"  skater {p}: {str(e)[:120]}", flush=True)
        if (i + 1) % 200 == 0: print(f"  {i + 1}/{len(ids)}", flush=True)
        time.sleep(0.1)
    added_s = append(OUT_S, new, ["player_id", "game_id"])
    teams = requests.get("https://api.nhle.com/stats/rest/en/team", timeout=30).json()["data"]
    active = set(pd.read_sql("select distinct team from player_games where date >= ?", b, params=(since,)).team)
    teams = [t for t in teams if t.get("triCode") in active]
    tnew = []
    for t in teams:
        try:
            d = nhl_api._get(f"{E}/team-skating-distance-detail/{t['id']}/now")
            tnew += rows_from(d.get("skatingDistanceLast10"), dict(team_id=t["id"], team=t["triCode"], fetched=now), pk=True)
        except Exception as e:
            errs += 1; print(f"  team {t.get('triCode')}: {str(e)[:120]}", flush=True)
        time.sleep(0.1)
    added_t = append(OUT_T, tnew, ["team_id", "game_id"])
    print(f"skater-game rows added {added_s}, team-game rows added {added_t} ({len(teams)} teams), errors {errs}", flush=True)


if __name__ == "__main__":
    main()
