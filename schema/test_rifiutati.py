#!/usr/bin/env python3
"""
Inserisce documenti non validi e salva i messaggi d'errore del validatore.

Da eseguire dopo import/05_load_mongodb.py. Un documento accettato per errore viene segnalato e
cancellato. Output: schema/test_rifiutati_output.json

Uso: python3 schema/test_rifiutati.py [--uri ...] [--db dms_giovani]
"""

import argparse
import sys
from datetime import datetime, timezone
from pathlib import Path

from bson import json_util
from pymongo import MongoClient
from pymongo.errors import WriteError

OUT = Path(__file__).resolve().parent / "test_rifiutati_output.json"
D = datetime(2016, 1, 17, tzinfo=timezone.utc)
EV = {"competition": "Serie A", "season": "2015/2016"}

CASES = [
    ("events", "tiro senza xG e con coordinata x fuori dal campo (130 > 120)",
     {"_id": "test-tiro-1", "match_id": 1, "match_date": D, **EV, "index": 1, "period": 1, "minute": 10,
      "second": 0, "type": "Shot", "location": [130, 40], "shot": {"end_location": [120, 40, 1]}}),
    ("events", "tipo di evento non previsto dall'enum ('Passaggio')",
     {"_id": "test-tipo-1", "match_id": 1, "match_date": D, **EV, "index": 1, "period": 1, "minute": 10,
      "second": 0, "type": "Passaggio", "location": [60, 40]}),
    ("events", "xG fuori dall'intervallo 0-1",
     {"_id": "test-tiro-2", "match_id": 1, "match_date": D, **EV, "index": 1, "period": 1, "minute": 10,
      "second": 0, "type": "Shot", "location": [110, 40], "shot": {"statsbomb_xg": 1.7, "end_location": [120, 40, 1]}}),
    ("appearances", "minuti giocati oltre il massimo (140 > 130)",
     {"_id": "1-1", "match_id": 1, "match_date": D, "competition": "Serie A", "season": "2015/2016",
      "team_id": 1, "player_id": 1, "started": True, "minutes": 140}),
    ("appearances", "data della partita come stringa invece che come Date",
     {"_id": "1-2", "match_id": 1, "match_date": "2016-01-17", "competition": "Serie A", "season": "2015/2016",
      "team_id": 1, "player_id": 2, "started": True, "minutes": 90}),
    ("players", "manca la nazionalita' (campo obbligatorio)",
     {"_id": 999999, "name": "Giocatore di prova", "wikidata": {"status": "non trovato"}, "career": []}),
    ("players", "minuti stagionali negativi (season_totals.minutes = -82.1)",
     {"_id": 999998, "name": "Giocatore di prova", "nationality": "Italy", "wikidata": {"status": "non trovato"},
      "career": [], "season_totals": {"minutes": -82.1, "appearances": 0, "starts": 0}}),
    ("events", "manca la competizione (campo obbligatorio, usato dalle analisi per campionato)",
     {"_id": "test-comp-1", "match_id": 1, "match_date": D, "season": "2015/2016", "index": 1, "period": 1,
      "minute": 10, "second": 0, "type": "Pass", "location": [60, 40], "pass": {"end_location": [70, 40]}}),
    ("matches", "competizione non prevista ('Serie B') e formazioni vuote",
     {"_id": 999999, "competition": "Serie B", "season": "2015/2016", "match_date": D,
      "home": {"team_id": 1, "name": "A", "score": 0, "managers": []},
      "away": {"team_id": 2, "name": "B", "score": 0, "managers": []}, "lineups": []}),
]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--uri", default="mongodb://localhost:27017")
    ap.add_argument("--db", default="dms_giovani")
    args = ap.parse_args()
    db = MongoClient(args.uri, serverSelectionTimeoutMS=5000)[args.db]

    results, ok = [], True
    for coll, rule, doc in CASES:
        try:
            db[coll].insert_one(dict(doc))
            db[coll].delete_one({"_id": doc["_id"]})
            print(f"ACCETTATO (non atteso!) - {coll}: {rule}")
            results.append({"collection": coll, "rule": rule, "document": doc, "result": "accettato"})
            ok = False
        except WriteError as e:
            print(f"rifiutato - {coll}: {rule}\n    codice {e.code}: {e.details.get('errmsg')}")
            results.append({"collection": coll, "rule": rule, "document": doc, "result": "rifiutato",
                            "code": e.code, "errmsg": e.details.get("errmsg"),
                            "errInfo": e.details.get("errInfo")})
    OUT.write_text(json_util.dumps(results, indent=2, ensure_ascii=False,
                                   json_options=json_util.RELAXED_JSON_OPTIONS), encoding="utf-8")
    print(f"\nRisultati: {OUT}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
