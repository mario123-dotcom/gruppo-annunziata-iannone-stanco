#!/usr/bin/env python3
"""
OP6: upsert dei giocatori di una partita (bulk_write di update_one con upsert=True).

  $set          campi Wikidata (tranne la data di nascita), carriera, teams_2015_16 e
                season_totals ricalcolati da tutte le formazioni in `matches`
  $setOnInsert  name, nickname, nationality e data di nascita

Per i giocatori appena inseriti rigenera le presenze della partita e scrive l'eta' nei loro eventi.

--demo, su una copia del database: ricrea lo stato di un esordiente (Tremmel, partita 3753972) e
di un giocatore gia' presente, esegue l'upsert due volte e confronta il risultato con l'output di
import/04_transform.py.

Uso:  python3 crud/04_upsert_giocatore.py [--match 3753972]
Demo: python3 crud/04_upsert_giocatore.py --demo --db <copia> [--new-player 49142] [--existing-player ID]
"""

import argparse
import importlib.util
import json
import sys
from collections import Counter
from pathlib import Path

from bson import json_util
from pymongo import UpdateOne

from comune import connect, rebuild_appearances

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "import" / "data" / "processed" / "mongo"
_spec = importlib.util.spec_from_file_location("transform", ROOT / "import" / "04_transform.py")
transform = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(transform)


def to_bson(obj):
    """Extended JSON di 04_transform ({"$date": ...}) -> tipi BSON (datetime)."""
    return json_util.loads(json.dumps(obj))


def from_lineups(db, pid):
    """Dati del giocatore ricalcolati da tutte le formazioni: (campi per $setOnInsert, campi per $set)."""
    rows = list(db.matches.aggregate([
        {"$match": {"lineups.player_id": pid}},
        {"$sort": {"match_date": 1, "_id": 1}},
        {"$unwind": "$lineups"},
        {"$match": {"lineups.player_id": pid}},
        {"$replaceWith": "$lineups"}]))
    names = Counter(r["name"] for r in rows)
    nicks = Counter(r["nickname"] for r in rows if r.get("nickname"))
    teams = {r["team_id"]: r["team"] for r in rows}
    base = {"name": names.most_common(1)[0][0],
            "nickname": nicks.most_common(1)[0][0] if nicks else None,
            "nationality": Counter(r["country"] for r in rows).most_common(1)[0][0]}
    derived = {"teams_2015_16": [{"team_id": t, "team": n} for t, n in sorted(teams.items())],
               "season_totals": {"minutes": round(sum(r["minutes"] for r in rows), 1),
                                 "appearances": sum(1 for r in rows if r["minutes"] > 0),
                                 "starts": sum(1 for r in rows if r["started"])}}
    return base, derived


def sync_players(db, pids, links, persons, careers):
    """Upsert dei giocatori. Restituisce (aggiornati con modifica, invariati, inseriti)."""
    ops = []
    for pid in pids:
        wd, career = transform.player_wikidata(links["players"].get(str(pid)) or {}, persons, careers)
        base, derived = from_lineups(db, pid)
        wikidata_fields = {f"wikidata.{key}": value for key, value in to_bson(wd).items()}
        if "wikidata.dob" in wikidata_fields:
            base["wikidata.dob"] = wikidata_fields.pop("wikidata.dob")
        ops.append(UpdateOne({"_id": pid},
                             {"$set": {**wikidata_fields, "career": to_bson(career), **derived},
                              "$setOnInsert": base},
                             upsert=True))
    r = db.players.bulk_write(ops, ordered=False)
    return r.modified_count, r.matched_count - r.modified_count, sorted(r.upserted_ids.values())


def fix_new_players(db, mid, new_pids):
    """Eta' dei giocatori appena inseriti: presenze della partita rigenerate, eta' copiata nei loro eventi."""
    _, na = rebuild_appearances(db, mid)
    mdate = db.matches.find_one({"_id": mid}, {"match_date": 1})["match_date"]
    ne = 0
    for p in db.players.find({"_id": {"$in": new_pids}}, {"wikidata.dob": 1}):
        age = transform.age_at(p["wikidata"].get("dob"), mdate)
        ne += db.events.update_many(
            {"match_id": mid, "player.id": p["_id"]},
            {"$set": {"player.age": age, "player.u23": (age < 23) if age is not None else None}}).modified_count
    return na, ne


def expected(name, key):
    with open(DATA / name, encoding="utf-8") as f:
        return next(json_util.loads(l) for l in f if l.startswith(key))


def expected_events(mid, pid):
    key_m, key_p = f'"match_id":{mid},', f'"id":{pid},'
    with open(DATA / "events.jsonl", encoding="utf-8") as f:
        docs = (json_util.loads(l) for l in f if key_m in l and key_p in l)
        return {e["_id"]: e["player"] for e in docs if (e.get("player") or {}).get("id") == pid}


def canon(doc):
    return json.loads(json_util.dumps(doc, json_options=json_util.RELAXED_JSON_OPTIONS))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--match", type=int, default=3753972)
    ap.add_argument("--demo", action="store_true", help="simula un nuovo giocatore su una copia di prova")
    ap.add_argument("--new-player", type=int, default=49142, help="giocatore alla sua prima partita")
    ap.add_argument("--existing-player", type=int, help="giocatore gia' presente (default: il primo con minuti)")
    args, _ = ap.parse_known_args()
    db = connect()
    mid, new = args.match, args.new_player

    print("Carico lo snapshot Wikidata (import/data/raw/wikidata)...")
    links = json.loads((ROOT / "import" / "data" / "processed" / "wikidata_links.json").read_text(encoding="utf-8"))
    persons, careers, _ = transform.load_wikidata()

    m = db.matches.find_one({"_id": mid}, {"home.name": 1, "away.name": 1, "lineups": 1})
    if m is None:
        print(f"Partita {mid} non trovata")
        return 2
    lineup = {x["player_id"]: x for x in m["lineups"]}
    pids = list(lineup)
    if not args.demo:
        modified, unchanged, inserted = sync_players(db, pids, links, persons, careers)
        print(f"UPSERT: inseriti {len(inserted)} {inserted}, aggiornati {modified}, invariati {unchanged}")
        if inserted:
            na, ne = fix_new_players(db, mid, inserted)
            print(f"Giocatori nuovi: {na} presenze rigenerate, età aggiornata in {ne} eventi")
        return 0
    old = args.existing_player or next(p for p, x in lineup.items() if p != new and x["minutes"] > 0)
    if new not in lineup or old not in lineup or old == new:
        print(f"Giocatori {new} / {old} non validi per la formazione della partita {mid}")
        return 2
    print(f"Partita {mid}: {m['home']['name']} - {m['away']['name']}, {len(pids)} giocatori in formazione")

    # --- stato dopo OP5 e prima di OP6
    print("\nStato dopo OP5, prima di OP6:")
    r = db.players.delete_one({"_id": new})
    db.events.update_many({"match_id": mid, "player.id": new}, {"$set": {"player.age": None, "player.u23": None}})
    rebuild_appearances(db, mid)
    app = db.appearances.find_one({"_id": f"{mid}-{new}"})
    n_ev = db.events.count_documents({"match_id": mid, "player.id": new})
    print(f"  {lineup[new]['name']} ({new}): cancellato da players ({r.deleted_count}); "
          f"presenza con age_at_match={app['age_at_match']}; {n_ev} eventi con eta' null")
    x = lineup[old]
    db.players.update_one({"_id": old}, {"$inc": {"season_totals.minutes": -x["minutes"],
                                                  "season_totals.appearances": -int(x["minutes"] > 0),
                                                  "season_totals.starts": -int(x["started"])}})
    st = db.players.find_one({"_id": old}, {"season_totals": 1})["season_totals"]
    st["minutes"] = round(st["minutes"], 1)
    print(f"  {x['name']} ({old}): season_totals senza questa partita (-{x['minutes']} min) = {st}")

    # --- OP6
    print()
    for run in (1, 2):
        modified, unchanged, inserted = sync_players(db, pids, links, persons, careers)
        print(f"UPSERT  esecuzione {run}: inseriti {len(inserted)} {inserted}, aggiornati con modifica "
              f"{modified}, invariati {unchanged}")
        if inserted:
            na, ne = fix_new_players(db, mid, inserted)
            print(f"        giocatori nuovi: {na} presenze della partita rigenerate, "
                  f"eta' aggiornata in {ne} eventi")

    # --- verifica contro 04_transform.py
    errors = []
    got, exp = canon(db.players.find_one({"_id": new})), canon(expected("players.jsonl", f'{{"_id":{new},'))
    skipped = [k for k in ("name_raw", "name_variants") if exp.pop(k, None) is not None]
    errors += [f"players.{new}.{k}" for k in sorted(set(got) | set(exp)) if got.get(k) != exp.get(k)]
    a_got = db.appearances.find_one({"_id": f"{mid}-{new}"})
    a_exp = expected("appearances.jsonl", f'{{"_id":"{mid}-{new}",')
    if a_got["age_at_match"] is None or abs(a_got["age_at_match"] - a_exp["age_at_match"]) > 0.011:
        errors.append(f"appearances.{mid}-{new}.age_at_match: {a_got['age_at_match']} != {a_exp['age_at_match']}")
    e_exp = expected_events(mid, new)
    e_got = {e["_id"]: e["player"] for e in db.events.find({"match_id": mid, "player.id": new}, {"player": 1})}
    errors += [f"events.{k}.player" for k in set(e_exp) | set(e_got)
               if (e_got.get(k) or {}).get("age") != (e_exp.get(k) or {}).get("age")
               or (e_got.get(k) or {}).get("u23") != (e_exp.get(k) or {}).get("u23")]
    o_got = canon(db.players.find_one({"_id": old}, {"season_totals": 1, "teams_2015_16": 1}))
    o_exp = canon(expected("players.jsonl", f'{{"_id":{old},'))
    errors += [f"players.{old}.{k}" for k in ("season_totals", "teams_2015_16") if o_got[k] != o_exp[k]]
    if errors:
        print(f"ATTENZIONE: valori diversi da 04_transform.py: {errors}")
        return 1
    print(f"\nVERIFICA  {got['name']}: documento ({got['wikidata']['qid']}, {len(got['career'])} voci di carriera"
          + (f", esclusi {skipped}" if skipped else "") + f"), presenza (age_at_match {a_got['age_at_match']}) "
          f"e {len(e_got)} eventi coincidono con 04_transform.py")
    print(f"VERIFICA  {x['name']}: season_totals {o_got['season_totals']} coincide con 04_transform.py")
    return 0


if __name__ == "__main__":
    sys.exit(main())
