#!/usr/bin/env python3
"""OP5: ricarica una partita in un'unica transazione.

Cancella e reinserisce partita ed eventi, poi rigenera le presenze e i periodi in panchina delle
due squadre. Richiede un replica set.

Uso: python3 crud/01_carica_partita.py [--match 3753972] [--db <copia>]
"""

import argparse
import sys
import time
from pathlib import Path

from bson import json_util
from pymongo.errors import PyMongoError
from pymongo.write_concern import WriteConcern

from comune import connect, rebuild_appearances, rebuild_manager_spells

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "import" / "data" / "processed" / "mongo"
REJECTED = ROOT / "schema" / "rifiutati_import.json"


def read_match(mid):
    """Partita ed eventi dai file JSONL di import/04_transform.py."""
    key_m, key_e = f'{{"_id":{mid},', f'"match_id":{mid},'
    with (DATA / "matches.jsonl").open(encoding="utf-8") as source:
        match = next((json_util.loads(line) for line in source if line.startswith(key_m)), None)
    if match is None:
        return None, []
    with (DATA / "events.jsonl").open(encoding="utf-8") as source:
        events = [json_util.loads(line) for line in source if key_e in line]
    return match, events


def reload_match(db, match, events):
    """Scritture della transazione: o vanno a buon fine tutte o nessuna."""
    mid = match["_id"]
    query = {"match_id": mid}

    def write_match(session):
        previous = db.matches.find_one({"_id": mid}, {"home.team_id": 1, "away.team_id": 1},
                                       session=session)
        team_ids = dict.fromkeys(match[side]["team_id"] for side in ("home", "away"))
        if previous is not None:
            team_ids.update(dict.fromkeys(previous[side]["team_id"] for side in ("home", "away")))

        db.events.delete_many(query, session=session)
        db.matches.delete_one({"_id": mid}, session=session)
        db.matches.insert_one(match, session=session)
        db.events.insert_many(events, session=session)
        _, appearances = rebuild_appearances(db, mid, session=session)
        if appearances != len(match["lineups"]):
            raise ValueError(f"Numero di presenze inatteso per la partita {mid}: {appearances}")
        for team_id in team_ids:
            rebuild_manager_spells(db, team_id, session=session)
        return appearances, len(team_ids)

    with db.client.start_session() as session:
        return session.with_transaction(write_match, write_concern=WriteConcern("majority"))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--match", type=int, default=3753972)
    args, _ = ap.parse_known_args()
    db = connect()
    mid = args.match

    t0 = time.perf_counter()
    match, events = read_match(mid)
    if match is None:
        print(f"Partita {mid} non trovata in matches.jsonl")
        return 2

    # eventi rifiutati dal validatore all'import: esclusi anche qui
    rejected = {}
    if REJECTED.exists():
        rejected = {row["document"]["_id"]: row["document"]
                    for row in json_util.loads(REJECTED.read_text(encoding="utf-8"))
                    if row["collection"] == "events" and row["code"] == 121
                    and row["document"]["match_id"] == mid}
    valid_events = [event for event in events if rejected.get(event["_id"]) != event]
    if not valid_events:
        print(f"Nessun evento da caricare per la partita {mid}")
        return 2

    try:
        appearances, teams = reload_match(db, match, valid_events)
    except (PyMongoError, ValueError) as error:
        print(f"Caricamento della partita {mid} fallito: {error}", file=sys.stderr)
        return 1

    print(f"COMMIT partita {mid}: {len(valid_events)} eventi, {appearances} presenze, "
          f"{teams} squadre aggiornate, {len(events) - len(valid_events)} scarti già documentati "
          f"({time.perf_counter() - t0:.1f} s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
