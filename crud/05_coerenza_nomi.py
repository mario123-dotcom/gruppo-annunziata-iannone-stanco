#!/usr/bin/env python3
"""
Allinea il nome di un giocatore in tutte le copie, partendo da players.name.

Copie: appearances.player_name, matches.lineups[].name, events.player.name,
events.pass.recipient.name, events.substitution.replacement.name,
events.tactics.lineup[].player.name, events.shot.freeze_frame[].player.name (arrayFilters).
Ogni update tocca solo le copie diverse: lo script si puo' rilanciare.

Esempio: "Fernando Luiz Roza" -> "Fernando Luiz Rosa" (Fernandinho).

Uso: python3 crud/05_coerenza_nomi.py [--player 3054]
"""

import argparse

from comune import connect


def propagate_player_name(db, pid):
    name = db.players.find_one({"_id": pid}, {"name": 1})["name"]
    out = {}
    out["appearances.player_name"] = db.appearances.update_many(
        {"player_id": pid, "player_name": {"$ne": name}}, {"$set": {"player_name": name}}).modified_count
    out["matches.lineups[].name"] = db.matches.update_many(
        {"lineups": {"$elemMatch": {"player_id": pid, "name": {"$ne": name}}}},
        {"$set": {"lineups.$[l].name": name}}, array_filters=[{"l.player_id": pid}]).modified_count
    for path in ("player", "pass.recipient", "substitution.replacement"):
        out[f"events.{path}.name"] = db.events.update_many(
            {f"{path}.id": pid, f"{path}.name": {"$ne": name}}, {"$set": {f"{path}.name": name}}).modified_count
    for arr in ("tactics.lineup", "shot.freeze_frame"):
        out[f"events.{arr}[].player.name"] = db.events.update_many(
            {arr: {"$elemMatch": {"player.id": pid, "player.name": {"$ne": name}}}},
            {"$set": {f"{arr}.$[x].player.name": name}}, array_filters=[{"x.player.id": pid}]).modified_count
    return name, out


def count_wrong(db, pid, name):
    return (db.appearances.count_documents({"player_id": pid, "player_name": {"$ne": name}})
            + db.matches.count_documents({"lineups": {"$elemMatch": {"player_id": pid, "name": {"$ne": name}}}})
            + sum(db.events.count_documents({f"{p}.id": pid, f"{p}.name": {"$ne": name}})
                  for p in ("player", "pass.recipient", "substitution.replacement"))
            + sum(db.events.count_documents({a: {"$elemMatch": {"player.id": pid, "player.name": {"$ne": name}}}})
                  for a in ("tactics.lineup", "shot.freeze_frame")))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--player", type=int, default=3054)
    args, _ = ap.parse_known_args()
    db = connect()
    name = db.players.find_one({"_id": args.player}, {"name": 1})["name"]
    print(f"Giocatore {args.player}: nome corretto '{name}'; documenti con una copia diversa: "
          f"{count_wrong(db, args.player, name)}")
    _, out = propagate_player_name(db, args.player)
    for k, v in out.items():
        print(f"  UPDATE {k:42s} modified {v}")
    print(f"Documenti ancora non allineati: {count_wrong(db, args.player, name)}")


if __name__ == "__main__":
    main()
