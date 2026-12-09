#!/usr/bin/env python3
"""
Letture dell'applicazione.

  OP1  scheda partita per _id, con allenatori e formazioni
  OP2  profilo giocatore (anagrafica e carriera), suoi passaggi in ordine cronologico,
       eventi collegati al primo passaggio (related_events, query $in)
  OP4  palloni ricevuti in area di rigore da giocatori Under 23 ($geoWithin, indice 2d)

Uso: python3 crud/02_letture.py [--match 3753972] [--player 7458]
"""

import argparse

from comune import connect

AREA_DI_RIGORE = [[102, 18], [120, 62]]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--match", type=int, default=3753972)
    ap.add_argument("--player", type=int, default=7458)
    args, _ = ap.parse_known_args()
    db = connect()

    # OP1
    m = db.matches.find_one({"_id": args.match},
                            {"match_date": 1, "home": 1, "away": 1,
                             "lineups.team": 1, "lineups.name": 1, "lineups.started": 1, "lineups.minutes": 1})
    print(f"OP1  {m['home']['name']} {m['home']['score']}-{m['away']['score']} {m['away']['name']} "
          f"({m['match_date']:%d/%m/%Y})")
    for side in ("home", "away"):
        print(f"     allenatore {m[side]['name']}: {', '.join(c['name'] for c in m[side]['managers']) or '-'}")
    for p in sorted(m["lineups"], key=lambda p: -p["minutes"])[:5]:
        print(f"     {p['team']:20s} {p['name']:30s} {p['minutes']:6.1f} min{'' if p['started'] else ' (subentrato)'}")

    # OP2: profilo
    p = db.players.find_one({"_id": args.player},
                            {"name": 1, "nationality": 1, "wikidata.dob": 1, "season_totals": 1, "career": 1})
    clubs = [c for c in p["career"] if not c["youth_team"]]
    print(f"\nOP2  profilo {p['name']} ({p['nationality']}, nato nel {p['wikidata']['dob']:%Y}): "
          f"{p['season_totals']['minutes']:.0f} minuti nel 2015/16, {len(p['career'])} voci di carriera")
    for c in clubs[:6]:
        when = f"{c['start']:%Y}" if c.get("start") else "data ignota"
        print(f"     {when:10s} {c['club']:40s}{' (prestito)' if c['loan'] else ''}")

    # OP2: passaggi del giocatore ed eventi collegati
    cur = (db.events.find({"player.id": args.player, "type": "Pass"},
                          {"match_date": 1, "minute": 1, "location": 1, "pass.end_location": 1,
                           "pass.outcome": 1, "related_events": 1, "player.name": 1})
           .sort([("match_date", 1), ("index", 1)]).limit(5))
    passes = list(cur)
    print(f"\nOP2  primi passaggi di {passes[0]['player']['name']} "
          f"(totale {db.events.count_documents({'player.id': args.player, 'type': 'Pass'})})")
    for e in passes:
        print(f"     {e['match_date']:%d/%m/%Y} {e['minute']:>3}'  {e['location']} -> {e['pass']['end_location']}"
              f"  {e['pass'].get('outcome', 'riuscito')}")
    rel = db.events.find({"_id": {"$in": passes[0].get("related_events", [])}}, {"type": 1, "player.name": 1})
    print("     eventi collegati al primo:", [(r["type"], r.get("player", {}).get("name")) for r in rel])

    # OP4
    q = {"location": {"$geoWithin": {"$box": AREA_DI_RIGORE}}, "type": "Ball Receipt*", "player.u23": True}
    top = db.events.aggregate([{"$match": q},
                               {"$group": {"_id": "$player.name", "n": {"$sum": 1}}},
                               {"$sort": {"n": -1}}, {"$limit": 5}])
    print(f"\nOP4  palloni ricevuti in area da U23: {db.events.count_documents(q)}; i primi 5 giocatori:")
    for r in top:
        print(f"     {r['_id']:30s} {r['n']}")


if __name__ == "__main__":
    main()
