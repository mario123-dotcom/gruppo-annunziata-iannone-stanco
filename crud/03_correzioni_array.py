#!/usr/bin/env python3
"""
Update su array annidati e delete: due errori delle fonti.

1. Rafael Marquez: StatsBomb lo indica come allenatore del Verona (22/08/2015), ma in quella
   partita ha giocato 94 minuti. $pull da home/away.managers, ricalcolo di teams.manager_spells,
   delete da `coaches` solo se nessun documento lo cita piu'. L'import lo esclude gia': su un
   database appena importato questo ramo non trova nulla.
2. Giovanni Bosi: la voce "Palermo 2016" passa da playing_career a coaching_career
   ($pull e $push nello stesso update).

Uso: python3 crud/03_correzioni_array.py
"""

import sys

from comune import connect, rebuild_manager_spells

MATCH, VERONA, MARQUEZ_COACH, MARQUEZ_PLAYER = 3878541, 226, 1002096, 5558
BOSI = 1002924


def main() -> int:
    db = connect()

    # --- 1. Marquez: prima un controllo, poi la correzione
    m = db.matches.find_one({"_id": MATCH}, {"home": 1, "away": 1, "lineups": {"$elemMatch": {"player_id": MARQUEZ_PLAYER}}})
    played = (m.get("lineups") or [{}])[0]
    print(f"Partita {MATCH}: {m['home']['name']} - {m['away']['name']}")
    print(f"  allenatori casa: {[c['name'] for c in m['home']['managers']]}")
    if played:
        print(f"  {played['name']} in formazione: titolare={played['started']}, {played['minutes']} minuti")

    r = db.matches.update_one({"_id": MATCH},
                              {"$pull": {"home.managers": {"coach_id": MARQUEZ_COACH},
                                         "away.managers": {"coach_id": MARQUEZ_COACH}}})
    print(f"UPDATE $pull matches.managers: matched {r.matched_count}, modified {r.modified_count}")

    spells = rebuild_manager_spells(db, VERONA)
    print("UPDATE teams.manager_spells ricalcolato:",
          [(s["names"], f"{s['from']:%d/%m}-{s['to']:%d/%m}", s["matches"]) for s in spells])

    refs = (db.matches.count_documents({"$or": [{"home.managers.coach_id": MARQUEZ_COACH},
                                                 {"away.managers.coach_id": MARQUEZ_COACH}]})
            + db.teams.count_documents({"manager_spells.coach_ids": MARQUEZ_COACH}))
    if refs:
        print(f"DELETE annullato: l'allenatore {MARQUEZ_COACH} e' ancora citato in {refs} documenti")
        return 1
    r = db.coaches.delete_one({"_id": MARQUEZ_COACH})
    print(f"DELETE coaches {MARQUEZ_COACH}: {r.deleted_count} cancellato (nessun riferimento rimasto)")

    # --- 2. Bosi: voce di carriera spostata da un array all'altro
    c = db.coaches.find_one({"_id": BOSI, "playing_career.club": "Palermo FC"},
                            {"playing_career": {"$elemMatch": {"club": "Palermo FC"}}})
    if c:
        wrong = c["playing_career"][0]
        r = db.coaches.update_one(
            {"_id": BOSI},
            {"$pull": {"playing_career": {"club_qid": wrong["club_qid"], "start": wrong["start"]}},
             "$push": {"coaching_career": {"$each": [{
                 "club_qid": wrong["club_qid"], "club": wrong["club"], "start": wrong["start"], "end": wrong["end"],
                 "source": ["correzione manuale: Wikidata lo riporta come squadra da giocatore (P54)"]}],
                 "$sort": {"start": 1}}}})
        print(f"UPDATE coaches {BOSI} $pull playing_career + $push coaching_career: modified {r.modified_count}")
    else:
        print(f"UPDATE coaches {BOSI}: gia' corretto, nulla da fare")
    b = db.coaches.find_one({"_id": BOSI}, {"name": 1, "coaching_career": 1})
    print(f"  {b['name']} coaching_career: {[(x['club'], x['start'].year) for x in b['coaching_career']]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
