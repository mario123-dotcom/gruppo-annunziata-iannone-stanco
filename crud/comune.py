"""
Funzioni comuni agli script CRUD.

  connect()                 connessione (--uri, --db)
  rebuild_appearances()     rigenera le presenze di una partita da matches.lineups
  rebuild_manager_spells()  ricalcola teams.manager_spells dalle partite della squadra
"""

import argparse
import sys

from pymongo import MongoClient


def connect(description=""):
    ap = argparse.ArgumentParser(description=description)
    ap.add_argument("--uri", default="mongodb://localhost:27017")
    ap.add_argument("--db", default="dms_giovani")
    args, _ = ap.parse_known_args()
    client = MongoClient(args.uri, serverSelectionTimeoutMS=5000)
    client.admin.command("ping")
    return client[args.db]


def appearances_pipeline(match_id):
    """Presenze di una partita da matches.lineups; eta' alla partita da players.wikidata.dob."""
    return [
        {"$match": {"_id": match_id}},
        {"$unwind": "$lineups"},
        {"$lookup": {"from": "players", "localField": "lineups.player_id", "foreignField": "_id",
                     "pipeline": [{"$project": {"_id": 0, "dob": "$wikidata.dob"}}], "as": "p"}},
        {"$project": {
            "_id": {"$concat": [{"$toString": "$_id"}, "-", {"$toString": "$lineups.player_id"}]},
            "match_id": "$_id", "match_date": 1, "competition": 1, "season": 1,
            "team_id": "$lineups.team_id", "team": "$lineups.team",
            "opponent_id": {"$cond": [{"$eq": ["$lineups.team_id", "$home.team_id"]},
                                      "$away.team_id", "$home.team_id"]},
            "player_id": "$lineups.player_id", "player_name": "$lineups.name",
            "nationality": "$lineups.country",
            "started": "$lineups.started", "minutes": "$lineups.minutes",
            "positions": {"$sortArray": {"input": {"$setUnion": ["$lineups.positions.position", []]},
                                         "sortBy": 1}},
            "age_at_match": {"$let": {
                "vars": {"dob": {"$first": "$p.dob"}},
                "in": {"$cond": [{"$eq": [{"$type": "$$dob"}, "date"]},
                                 {"$round": [{"$divide": [{"$dateDiff": {"startDate": "$$dob",
                                                                          "endDate": "$match_date",
                                                                          "unit": "day"}}, 365.25]}, 2]},
                                 None]}}},
        }},
    ]


def rebuild_appearances(db, match_id, *, session=None):
    """Cancella e rigenera le presenze della partita. Restituisce (cancellate, create)."""
    query = {"match_id": match_id}
    pipeline = appearances_pipeline(match_id)
    if session is None:
        deleted = db.appearances.delete_many(query).deleted_count
        db.matches.aggregate(pipeline + [
            {"$merge": {"into": "appearances", "on": "_id",
                        "whenMatched": "replace", "whenNotMatched": "insert"}},
        ])
        return deleted, db.appearances.count_documents(query)

    # MongoDB non consente $merge in una transazione.
    appearances = list(db.matches.aggregate(pipeline, session=session))
    deleted = db.appearances.delete_many(query, session=session).deleted_count
    if appearances:
        db.appearances.insert_many(appearances, session=session)
    return deleted, len(appearances)


def rebuild_manager_spells(db, team_id, *, session=None):
    """Periodi in panchina: partite consecutive con gli stessi allenatori."""
    rows = []
    for m in db.matches.find({"$or": [{"home.team_id": team_id}, {"away.team_id": team_id}]},
                             {"match_date": 1, "home": 1, "away": 1}, session=session).sort([("match_date", 1), ("_id", 1)]):
        side = m["home"] if m["home"]["team_id"] == team_id else m["away"]
        rows.append((m["match_date"], [c["coach_id"] for c in side["managers"]],
                     [c["name"] for c in side["managers"]]))
    spells = []
    for date, ids, names in rows:
        if spells and spells[-1]["coach_ids"] == ids:
            spells[-1]["to"] = date
            spells[-1]["matches"] += 1
        else:
            spells.append({"coach_ids": ids, "names": names, "from": date, "to": date, "matches": 1})
    result = db.teams.update_one({"_id": team_id}, {"$set": {"manager_spells": spells}}, session=session)
    if session is not None and result.matched_count != 1:
        raise ValueError(f"Squadra {team_id} assente: impossibile ricalcolare i periodi in panchina")
    return spells


def fail(msg):
    print(msg)
    sys.exit(1)
