"""
Boxscore player data — build 1.0 (2026-12-08).

Per-game player rows (position, goalie starts and results, basic skater stats) and per-game results, in their OWN
database (data/nhl_box.db, ~15-20 MB per season) so the main fatigue DB (close to GitHub's 100 MB file limit) and the
dashboard are untouched. Keyed by NHL game_id / player_id, so it joins to game_fpi / game_fii directly.

Tables
  games         game_id, date, season, game_type, home, away, home_score, away_score, home_sog, away_sog, last_period
                (REG/OT/SO), venue
  player_games  game_id, player_id, date, team, opponent, is_home, position (C/L/R/D/G), pos_group (F/D/G), toi_minutes,
                goals, assists, points, shots, plus_minus, pim, hits, blocks, shifts, pp_goals,
                goalie: starter (bool), starter_src ('api' | 'toi'), decision (W/L/O), shots_against, saves, goals_against,
                extra_json = every other field the API returned for that player (kept so nothing needs re-fetching later)

Usage (idempotent; games already stored are skipped unless --force):
    python -m backend.box                         # last 3 days
    python -m backend.box --start-date 2025-03-15 --end-date 2026-12-07
    python -m backend.box --sample 2026-12-01     # print raw player objects of one game (field check), store nothing
"""
import argparse, json, os, sys, time
from sqlalchemy import create_engine, Column, Integer, String, Float, Boolean, Text, UniqueConstraint
from sqlalchemy.orm import declarative_base, sessionmaker
from pipeline import nhl_api
from pipeline.nhl_api import toi_string_to_minutes
from backend.ingest import collect_candidate_games

BOX_URL = os.environ.get("BOX_DATABASE_URL", "sqlite:///./data/nhl_box.db")
if BOX_URL.startswith("sqlite:///"):
    d = os.path.dirname(BOX_URL.replace("sqlite:///", "", 1))
    if d: os.makedirs(d, exist_ok=True)
engine = create_engine(BOX_URL, future=True)
Session = sessionmaker(bind=engine, autoflush=False, autocommit=False)
Base = declarative_base()


class Game(Base):
    __tablename__ = "games"
    game_id = Column(Integer, primary_key=True)
    date = Column(String, index=True); season = Column(Integer); game_type = Column(Integer)
    home = Column(String); away = Column(String); home_score = Column(Integer); away_score = Column(Integer)
    home_sog = Column(Integer); away_sog = Column(Integer); last_period = Column(String); venue = Column(String)


class PlayerGame(Base):
    __tablename__ = "player_games"
    id = Column(Integer, primary_key=True)
    game_id = Column(Integer, index=True, nullable=False); player_id = Column(Integer, index=True, nullable=False)
    date = Column(String, index=True); name = Column(String); team = Column(String); opponent = Column(String); is_home = Column(Boolean)
    position = Column(String); pos_group = Column(String); sweater = Column(Integer); toi_minutes = Column(Float)
    goals = Column(Integer); assists = Column(Integer); points = Column(Integer); shots = Column(Integer); plus_minus = Column(Integer)
    pim = Column(Integer); hits = Column(Integer); blocks = Column(Integer); shifts = Column(Integer); pp_goals = Column(Integer)
    starter = Column(Boolean); starter_src = Column(String); decision = Column(String)
    shots_against = Column(Integer); saves = Column(Integer); goals_against = Column(Integer)
    extra_json = Column(Text)
    __table_args__ = (UniqueConstraint("player_id", "game_id", name="uq_box_player_game"),)


USED = {"playerId", "sweaterNumber", "name", "position", "toi", "goals", "assists", "points", "sog", "plusMinus", "pim", "hits",
        "blockedShots", "shifts", "powerPlayGoals", "starter", "decision", "shotsAgainst", "saves", "goalsAgainst"}
GROUP = {"forwards": "F", "defense": "D", "goalies": "G"}


def _int(x):
    try: return int(x)
    except (TypeError, ValueError): return None


def parse(box):
    """-> (game dict, [player dicts]) from one boxscore payload."""
    h, a = box.get("homeTeam", {}), box.get("awayTeam", {})
    g = dict(game_id=box["id"], date=box.get("gameDate"), season=_int(box.get("season")), game_type=_int(box.get("gameType")),
             home=h.get("abbrev"), away=a.get("abbrev"), home_score=_int(h.get("score")), away_score=_int(a.get("score")),
             home_sog=_int(h.get("sog")), away_sog=_int(a.get("sog")),
             last_period=(box.get("gameOutcome") or {}).get("lastPeriodType"), venue=(box.get("venue") or {}).get("default"))
    rows = []
    pbgs = box.get("playerByGameStats", {})
    for side, is_home in (("homeTeam", True), ("awayTeam", False)):
        team = g["home"] if is_home else g["away"]; opp = g["away"] if is_home else g["home"]
        goalies = []
        for grp, code in GROUP.items():
            for p in pbgs.get(side, {}).get(grp, []):
                r = dict(game_id=g["game_id"], player_id=p.get("playerId"), date=g["date"], name=(p.get("name") or {}).get("default"),
                         team=team, opponent=opp, is_home=is_home, position=p.get("position") or ("G" if code == "G" else None), pos_group=code,
                         sweater=_int(p.get("sweaterNumber")), toi_minutes=toi_string_to_minutes(p.get("toi", "0:00")),
                         goals=_int(p.get("goals")), assists=_int(p.get("assists")), points=_int(p.get("points")), shots=_int(p.get("sog")),
                         plus_minus=_int(p.get("plusMinus")), pim=_int(p.get("pim")), hits=_int(p.get("hits")), blocks=_int(p.get("blockedShots")),
                         shifts=_int(p.get("shifts")), pp_goals=_int(p.get("powerPlayGoals")),
                         starter=None, starter_src=None, decision=p.get("decision"),
                         shots_against=_int(p.get("shotsAgainst")), saves=_int(p.get("saves")), goals_against=_int(p.get("goalsAgainst")),
                         extra_json=json.dumps({k: v for k, v in p.items() if k not in USED}, separators=(",", ":")))
                if code == "G":
                    if "starter" in p: r["starter"], r["starter_src"] = bool(p["starter"]), "api"
                    goalies.append(r)
                rows.append(r)
        # older payloads without a 'starter' flag: the goalie with the most ice time is marked as the starter
        if goalies and all(x["starter"] is None for x in goalies):
            top = max(goalies, key=lambda x: x["toi_minutes"] or 0)
            for x in goalies: x["starter"], x["starter_src"] = (x is top), "toi"
    return g, rows


def store(s, box, force=False):
    g, rows = parse(box)
    if force:
        s.query(PlayerGame).filter_by(game_id=g["game_id"]).delete(); s.query(Game).filter_by(game_id=g["game_id"]).delete()
    s.merge(Game(**g))
    for r in rows: s.add(PlayerGame(**r))
    s.commit(); return len(rows)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=3); ap.add_argument("--date"); ap.add_argument("--start-date"); ap.add_argument("--end-date")
    ap.add_argument("--force", action="store_true"); ap.add_argument("--sample", help="YYYY-MM-DD: print raw player objects of one game")
    a = ap.parse_args()
    if a.sample:
        gid = collect_candidate_games(0, a.sample)[0]; box = nhl_api.fetch_boxscore(gid); pb = box["playerByGameStats"]["homeTeam"]
        print("game", gid, "top-level keys", list(box.keys()))
        for grp in ("forwards", "defense", "goalies"):
            for p in pb.get(grp, [])[:2]: print(grp, json.dumps(p))
        g, rows = parse(box); print("parsed game", g); print("parsed goalies", [r for r in rows if r["pos_group"] == "G"]); return
    Base.metadata.create_all(engine); s = Session()
    done = {x for (x,) in s.query(Game.game_id).all()}
    gids = collect_candidate_games(a.days, a.date, a.start_date, a.end_date)
    print(f"{len(gids)} completed games in range, {len([x for x in gids if x in done])} already stored")
    ok = bad = 0
    for gid in gids:
        if gid in done and not a.force: continue
        try:
            n = store(s, nhl_api.fetch_boxscore(gid), a.force); ok += 1
            if ok % 100 == 0: print(f"  {ok} games stored (last {gid}, {n} players)", flush=True)
        except Exception as exc:
            s.rollback(); bad += 1; print(f"  game {gid}: ERROR {exc}")
        time.sleep(0.3)
    print(f"done ok={ok} failed={bad}; games in DB {s.query(Game).count()}, player rows {s.query(PlayerGame).count()}")
    if bad and not ok: sys.exit(1)


if __name__ == "__main__":
    main()
