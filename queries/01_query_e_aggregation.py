#!/usr/bin/env python3
"""
Query (Q1-Q4) e pipeline di aggregation (A1-A6).

Per ognuna salva il risultato in queries/risultati/<id>.json e l'explain("executionStats") in
explain/queries/<id>.json, e stampa un riassunto. Da eseguire dopo import e indici.
Aree Nord/Centro/Sud: queries/aree_italia.geojson.

  Q1  i 10 Under 21 con piu' minuti, italiani e inglesi      confronto, proiezione, sort, limit
  Q2  U23 arrivati in nazionale maggiore                      $elemMatch, proiezione career.$
  Q3  azioni decisive degli U23 nella trequarti               $and, $or, $geoWithin $box (2d)
  Q4  italiani che hanno giocato, per area di nascita         $geoWithin $geometry (2dsphere)
  A1  quota di minuti U23 per squadra                         $match, $group, $project, $sort
  A2  minuti per campionato, gruppo e fascia d'eta'           $setWindowFields
  A3  coorte "dieci anni dopo": minuti e nazionale maggiore   $lookup
  A4  distanza dei tiri dalla porta, per campionato           $match, distanza calcolata, $lookup
  A5  minuti dei giovani per periodo in panchina              $unwind, $lookup con pipeline
  A6  ricezioni per 90' degli U23 offensivi vicino al dischetto  $geoNear, $unionWith, $median

Uso: python3 queries/01_query_e_aggregation.py [--uri ...] [--db dms_giovani]
"""

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

from bson import json_util
from pymongo import MongoClient

ROOT = Path(__file__).resolve().parent.parent
RES = ROOT / "queries" / "risultati"
EXPL = ROOT / "explain" / "queries"
AREE = ROOT / "queries" / "aree_italia.geojson"
UTC = timezone.utc
D = lambda y, m=1, d=1: datetime(y, m, d, tzinfo=UTC)

NAZIONALE_MAGGIORE = {"Italy": "Q676899", "England": "Q47762"}   # QID Wikidata delle nazionali maggiori
# eta' sotto i 23 anni: $isNumber esclude le eta' mancanti (in aggregation null < 23 e' VERO)
U23 = {"$and": [{"$isNumber": "$age_at_match"}, {"$lt": ["$age_at_match", 23]}]}
LOCALE = {"$cond": [{"$eq": ["$competition", "Serie A"]}, "Italy", "England"]}
U23_LOCALE = {"$and": [U23, {"$eq": ["$nationality", LOCALE]}]}
# fasce d'eta' di A2 (eta' in anni compiuti: "29-32" arriva fino a 32,99)
FASCE = ["<23", "23-28", "29-32", ">32", "età ignota"]
FASCIA = {"$switch": {"branches": [{"case": {"$not": [{"$isNumber": "$age_at_match"}]}, "then": "età ignota"},
                                   {"case": {"$lt": ["$age_at_match", 23]}, "then": "<23"},
                                   {"case": {"$lt": ["$age_at_match", 29]}, "then": "23-28"},
                                   {"case": {"$lt": ["$age_at_match", 33]}, "then": "29-32"}],
                      "default": ">32"}}
# presenze dei giocatori di movimento: chi ha giocato anche da portiere in quella partita e' escluso
SEASON_MOVIMENTO = {"season": "2015/2016", "positions": {"$ne": "Goalkeeper"}}
# ruoli offensivi (nomi presenti in events.position e appearances.positions; StatsBomb non usa Striker)
OFFENSIVI = ["Center Forward", "Left Center Forward", "Right Center Forward", "Left Wing", "Right Wing",
             "Center Attacking Midfield", "Left Attacking Midfield", "Right Attacking Midfield"]


def f1(x):
    return "  n.d." if x is None else f"{x:5.1f}%"


def pct(num, den):
    return {"$cond": [{"$gt": [den, 0]}, {"$round": [{"$multiply": [{"$divide": [num, den]}, 100]}, 1]}, None]}


# --------------------------------------------------------------------------- explain

def find_stats(e):
    if isinstance(e, dict):
        if "queryPlanner" in e and "executionStats" in e:
            return e
        for v in e.values():
            r = find_stats(v)
            if r:
                return r
    elif isinstance(e, list):
        for v in e:
            r = find_stats(v)
            if r:
                return r
    return None


def stages_of(plan):
    out = []

    def walk(n):
        if isinstance(n, dict):
            if "stage" in n:
                out.append(n["stage"] + (f"({n['indexName']})" if n.get("indexName") else ""))
            for k, v in n.items():
                if k != "slotBasedPlan":
                    walk(v)
        elif isinstance(n, list):
            for v in n:
                walk(v)
    walk(plan)
    return out


def compress(stages):
    """Accorcia le ripetizioni: il $geoNear su indice 2d produce un IXSCAN per ogni anello di ricerca."""
    out, i = [], 0
    while i < len(stages):
        pair = stages[i:i + 2]
        n = 1
        while len(pair) == 2 and stages[i + 2 * n:i + 2 * n + 2] == pair:
            n += 1
        if n > 2:
            out.append(f"({' > '.join(pair)}) x{n}")
            i += 2 * n
        else:
            out.append(stages[i])
            i += 1
    return out


def summarize(expl):
    blk = find_stats(expl)
    es = blk["executionStats"]
    s = {"stages": stages_of(blk["queryPlanner"]["winningPlan"]), "nReturned": es["nReturned"],
         "totalKeysExamined": es["totalKeysExamined"], "totalDocsExamined": es["totalDocsExamined"],
         "executionTimeMillis": es["executionTimeMillis"]}
    for st in expl.get("stages", [])[1:]:
        name = next(k for k in st if k.startswith("$"))
        s["stages"].append(name)
        if name == "$lookup":   # lavoro fatto dentro il $lookup (classico, non spinto nel motore SBE)
            s["lookup"] = {k: st.get(k) for k in ("totalDocsExamined", "totalKeysExamined",
                                                   "collectionScans", "indexesUsed")}
        if name == "$unionWith":   # la sotto-pipeline sull'altra collezione ha il suo piano
            sub = find_stats(st[name])
            if sub:
                ses = sub["executionStats"]
                s["unionWith"] = {"stages": stages_of(sub["queryPlanner"]["winningPlan"]),
                                  "totalDocsExamined": ses["totalDocsExamined"], "nReturned": ses["nReturned"]}
    return s


class Runner:
    def __init__(self, db):
        self.db = db

    def find(self, qid, coll, flt, proj=None, sort=None, limit=0):
        cmd = {"find": coll, "filter": flt}
        if proj:
            cmd["projection"] = proj
        if sort:
            cmd["sort"] = sort
        if limit:
            cmd["limit"] = limit
        cur = self.db[coll].find(flt, proj)
        if sort:
            cur = cur.sort(list(sort.items()))
        if limit:
            cur = cur.limit(limit)
        return self._done(qid, list(cur), cmd)

    def aggregate(self, qid, coll, pipeline):
        return self._done(qid, list(self.db[coll].aggregate(pipeline)),
                          {"aggregate": coll, "pipeline": pipeline, "cursor": {}})

    def _done(self, qid, docs, cmd):
        expl = self.db.command({"explain": cmd, "verbosity": "executionStats"})
        s = summarize(expl)
        for p, obj in ((RES / f"{qid}.json", {"comando": cmd, "risultato": docs}), (EXPL / f"{qid}.json", expl)):
            p.write_text(json_util.dumps(obj, indent=1, ensure_ascii=False,
                                         json_options=json_util.RELAXED_JSON_OPTIONS), encoding="utf-8")
        extra = (f"  lookup: {s['lookup']}" if "lookup" in s else "") + \
                (f"  unionWith: {s['unionWith']}" if "unionWith" in s else "")
        print(f"\n[{qid}] {' > '.join(compress(s['stages']))} | keys {s['totalKeysExamined']} docs {s['totalDocsExamined']} "
              f"ret {s['nReturned']} {s['executionTimeMillis']} ms{extra}")
        return docs


# --------------------------------------------------------------------------- query

def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--uri", default="mongodb://localhost:27017")
    ap.add_argument("--db", default="dms_giovani")
    args = ap.parse_args()
    db = MongoClient(args.uri, serverSelectionTimeoutMS=5000)[args.db]
    RES.mkdir(parents=True, exist_ok=True)
    EXPL.mkdir(parents=True, exist_ok=True)
    r = Runner(db)

    # Q1 - confronto, proiezione, ordinamento, limit (indice ESR su players), per i due paesi
    print("Q1  i 10 Under 21 (nati dal 1995) con piu' minuti nel 2015/16, per nazionalita'")
    for naz, qid in (("Italy", "Q1_italia"), ("England", "Q1_inghilterra")):
        docs = r.find(qid, "players",
                      {"nationality": naz, "wikidata.dob": {"$gte": D(1995)}},
                      {"_id": 0, "name": 1, "wikidata.dob": 1, "season_totals.minutes": 1, "teams_2015_16.team": 1},
                      sort={"season_totals.minutes": -1}, limit=10)
        for d in docs:
            print(f"    {d['name']:30s} {d['wikidata']['dob']:%Y} {d['season_totals']['minutes']:>7.0f} min  "
                  f"{', '.join(t['team'] for t in d['teams_2015_16'])}")
        print(f"    {naz}: totale dei minuti dei 10 = {sum(d['season_totals']['minutes'] for d in docs):.0f}")

    # Q2 - $elemMatch sulla carriera: voce della propria nazionale maggiore con almeno una presenza
    print("Q2  U23 (nati dal 1993) arrivati in nazionale maggiore, per nazionalita'")
    for naz, qid in (("Italy", "Q2_italia"), ("England", "Q2_inghilterra")):
        u23 = db.players.count_documents({"nationality": naz, "wikidata.dob": {"$gte": D(1993)}})
        docs = r.find(qid, "players",
                      {"nationality": naz, "wikidata.dob": {"$gte": D(1993)},
                       "career": {"$elemMatch": {"club_qid": NAZIONALE_MAGGIORE[naz], "apps": {"$gt": 0}}}},
                      {"_id": 0, "name": 1, "wikidata.dob": 1, "season_totals.minutes": 1, "career.$": 1},
                      sort={"season_totals.minutes": -1})
        print(f"    {naz}: {len(docs)} su {u23} ({len(docs) / u23 * 100:.0f}%)")
        for d in docs:
            c = d["career"][0]
            print(f"    {d['name']:30s} {d['season_totals']['minutes']:>6.0f} min nel 2015/16 -> "
                  f"{c['apps']:>3} presenze in nazionale")

    # Q3 - logici + $geoWithin $box sul campo (indice 2d)
    flt = {"$and": [{"location": {"$geoWithin": {"$box": [[80, 0], [120, 80]]}}},
                    {"player.u23": True},
                    {"$or": [{"type": "Shot"},
                             {"type": "Dribble", "dribble.outcome": "Complete"},
                             {"type": "Pass", "pass.shot_assist": True},
                             {"type": "Pass", "pass.goal_assist": True}]}]}
    docs = r.find("Q3", "events", flt, {"_id": 0, "type": 1, "player.name": 1, "team.name": 1, "location": 1})
    by = {}
    for d in docs:
        k = d["player"]["name"]
        by[k] = by.get(k, 0) + 1
    print(f"Q3  azioni decisive degli U23 nella trequarti offensiva (x >= 80): {len(docs)}; piu' attivi:")
    for k, v in sorted(by.items(), key=lambda x: -x[1])[:5]:
        print(f"    {k:30s} {v}")

    # Q4 - $geoWithin con poligoni GeoJSON (indice 2dsphere): per ogni macro-area
    aree = json.loads(AREE.read_text(encoding="utf-8"))
    print("Q4  italiani che hanno giocato nel 2015/16, per area di nascita")
    summary = []
    for f in aree["features"]:
        name = f["properties"]["area"]
        qid = "Q4_" + name.split()[0].lower()
        docs = r.find(qid, "players",
                      {"wikidata.birth_location": {"$geoWithin": {"$geometry": f["geometry"]}},
                       "nationality": "Italy", "season_totals.minutes": {"$gt": 0}},
                      {"_id": 0, "name": 1, "wikidata.birthplace": 1, "wikidata.dob": 1, "season_totals.minutes": 1},
                      sort={"wikidata.dob": -1})
        young = [d for d in docs if (d["wikidata"].get("dob") or datetime.min) >= datetime(1993, 1, 1)]
        tot = sum(d["season_totals"]["minutes"] for d in docs)
        ymin = sum(d["season_totals"]["minutes"] for d in young)
        summary.append((name, len(docs), len(young), tot, ymin))
        print(f"    {name}: {len(docs)} giocatori, {len(young)} U23; il piu' giovane: "
              f"{docs[0]['name']} ({docs[0]['wikidata']['birthplace']}, {docs[0]['wikidata']['dob']:%Y})")
    print("    area          giocatori  U23  minuti U23 / minuti totali")
    for name, n, y, tot, ymin in summary:
        print(f"    {name:13s} {n:>9} {y:>4}  {ymin / tot * 100:5.1f}%")

    # A1 - quota di minuti U23 per squadra (portieri esclusi)
    docs = r.aggregate("A1", "appearances", [
        {"$match": SEASON_MOVIMENTO},
        {"$group": {"_id": {"competition": "$competition", "team": "$team"},
                    "tot": {"$sum": "$minutes"},
                    "u23": {"$sum": {"$cond": [U23, "$minutes", 0]}},
                    "u23_locali": {"$sum": {"$cond": [U23_LOCALE, "$minutes", 0]}}}},
        {"$project": {"_id": 0, "competition": "$_id.competition", "team": "$_id.team",
                      "quota_u23": pct("$u23", "$tot"), "quota_u23_locali": pct("$u23_locali", "$tot")}},
        {"$sort": {"competition": 1, "quota_u23_locali": -1}}])
    print("A1  quota di minuti degli U23 (tutti / di casa), portieri esclusi - prime 3 e ultime 3 per campionato")
    for comp in ("Premier League", "Serie A"):
        rows = [d for d in docs if d["competition"] == comp]
        for d in rows[:3] + [None] + rows[-3:]:
            print("    ..." if d is None else
                  f"    {comp[:7]:7s} {d['team']:25s} {f1(d['quota_u23'])}  {f1(d['quota_u23_locali'])}")

    # A2 - minuti per campionato, gruppo (del paese / stranieri) e fascia d'eta', portieri esclusi:
    #      quota sul campionato, quota sul gruppo e squadre che non danno minuti alla fascia
    docs = r.aggregate("A2", "appearances", [
        {"$match": SEASON_MOVIMENTO},
        {"$set": {"gruppo": {"$cond": [{"$eq": ["$nationality", LOCALE]}, "del paese", "stranieri"]},
                  "fascia": FASCIA}},
        {"$group": {"_id": {"competition": "$competition", "gruppo": "$gruppo", "fascia": "$fascia",
                            "team": "$team"}, "minuti": {"$sum": "$minutes"}}},
        {"$setWindowFields": {"partitionBy": "$_id.competition",
                              "output": {"squadre_campionato": {"$addToSet": "$_id.team"}}}},
        {"$group": {"_id": {"competition": "$_id.competition", "gruppo": "$_id.gruppo", "fascia": "$_id.fascia"},
                    "minuti": {"$sum": "$minuti"},
                    "squadre": {"$first": {"$size": "$squadre_campionato"}},
                    "squadre_con_minuti": {"$sum": {"$cond": [{"$gt": ["$minuti", 0]}, 1, 0]}}}},
        {"$setWindowFields": {"partitionBy": "$_id.competition", "output": {"tot_campionato": {"$sum": "$minuti"}}}},
        {"$setWindowFields": {"partitionBy": {"c": "$_id.competition", "g": "$_id.gruppo"},
                              "output": {"tot_gruppo": {"$sum": "$minuti"}}}},
        {"$project": {"_id": 0, "competition": "$_id.competition", "gruppo": "$_id.gruppo", "fascia": "$_id.fascia",
                      "ordine": {"$indexOfArray": [FASCE, "$_id.fascia"]},
                      "minuti": {"$round": ["$minuti", 0]}, "minuti_gruppo": {"$round": ["$tot_gruppo", 0]},
                      "minuti_campionato": {"$round": ["$tot_campionato", 0]},
                      "quota_campionato": pct("$minuti", "$tot_campionato"),
                      "quota_gruppo": pct("$minuti", "$tot_gruppo"),
                      "squadre_senza_minuti": {"$subtract": ["$squadre", "$squadre_con_minuti"]}}},
        {"$sort": {"competition": 1, "gruppo": 1, "ordine": 1}}])
    print("A2  minuti per fascia d'eta' (portieri esclusi): quota sul campionato / sul gruppo")
    for d in docs:
        print(f"    {d['competition']:15s} {d['gruppo']:10s} {d['fascia']:10s} {d['minuti']:>8.0f} min  "
              f"{f1(d['quota_campionato'])}  {f1(d['quota_gruppo'])}  squadre senza minuti: {d['squadre_senza_minuti']}")

    # A3 - coorte "dieci anni dopo"
    fascia = {"$switch": {"branches": [{"case": {"$lt": ["$minuti", 500]}, "then": "1) meno di 500"},
                                       {"case": {"$lt": ["$minuti", 1500]}, "then": "2) 500-1500"},
                                       {"case": {"$lt": ["$minuti", 2500]}, "then": "3) 1500-2500"}],
                          "default": "4) oltre 2500"}}
    docs = r.aggregate("A3", "appearances", [
        {"$match": {"age_at_match": {"$gte": 18, "$lt": 23},
                    "$or": [{"competition": "Serie A", "nationality": "Italy"},
                            {"competition": "Premier League", "nationality": "England"}]}},
        {"$group": {"_id": "$player_id", "nome": {"$first": "$player_name"},
                    "naz": {"$first": "$nationality"}, "minuti": {"$sum": "$minutes"}}},
        {"$lookup": {"from": "players", "localField": "_id", "foreignField": "_id",
                     "pipeline": [{"$project": {"_id": 0, "career": 1}}], "as": "p"}},
        {"$set": {"career": {"$ifNull": [{"$first": "$p.career"}, []]}}},
        {"$project": {"nome": 1, "naz": 1, "minuti": 1, "fascia": fascia,
                      "senior": {"$filter": {"input": "$career", "cond": {"$eq": [
                          "$$this.club_qid", {"$cond": [{"$eq": ["$naz", "Italy"]},
                                                        NAZIONALE_MAGGIORE["Italy"],
                                                        NAZIONALE_MAGGIORE["England"]]}]}}}}},
        {"$group": {"_id": {"naz": "$naz", "fascia": "$fascia"}, "giocatori": {"$sum": 1},
                    "in_nazionale": {"$sum": {"$cond": [{"$gt": [{"$size": "$senior"}, 0]}, 1, 0]}},
                    "presenze_nazionale_medie": {"$avg": {"$sum": "$senior.apps"}}}},
        {"$sort": {"_id.naz": 1, "_id.fascia": 1}}])
    print("A3  giocatori da 18 a meno di 23 anni nel 2015/16 (italiani in Serie A, inglesi in Premier)")
    print("    Lo snapshot Wikidata può includere voci di nazionale maggiore anteriori al 2015/16.")
    print("    naz.     minuti 2015/16   giocatori  con voce in nazionale  presenze medie registrate")
    for d in docs:
        print(f"    {d['_id']['naz']:8s} {d['_id']['fascia']:16s} {d['giocatori']:>9} "
              f"{d['in_nazionale']:>6} ({d['in_nazionale'] / d['giocatori'] * 100:3.0f}%) "
              f"{d['presenze_nazionale_medie']:>12.1f}")

    # A4 - distanza dei tiri dal centro della porta (120, 40), in yard: prima il filtro sui tiri,
    #      poi la distanza calcolata con Pitagora
    dx = {"$subtract": [120, {"$arrayElemAt": ["$location", 0]}]}
    dy = {"$subtract": [40, {"$arrayElemAt": ["$location", 1]}]}
    docs = r.aggregate("A4", "events", [
        {"$match": {"type": "Shot", "shot.type": {"$ne": "Penalty"}}},
        {"$set": {"distanza": {"$sqrt": {"$add": [{"$pow": [dx, 2]}, {"$pow": [dy, 2]}]}}}},
        {"$lookup": {"from": "players", "localField": "player.id", "foreignField": "_id",
                     "pipeline": [{"$project": {"_id": 0, "nationality": 1}}], "as": "p"}},
        {"$set": {"naz": {"$first": "$p.nationality"},
                  "fascia": {"$switch": {"branches": [
                      {"case": {"$lt": ["$distanza", 6]}, "then": "1) 0-6"},
                      {"case": {"$lt": ["$distanza", 12]}, "then": "2) 6-12"},
                      {"case": {"$lt": ["$distanza", 18]}, "then": "3) 12-18"},
                      {"case": {"$lt": ["$distanza", 25]}, "then": "4) 18-25"}], "default": "5) oltre 25"}}}},
        {"$set": {"gruppo": {"$switch": {"branches": [
            {"case": {"$ne": ["$player.u23", True]}, "then": "Over 23 / eta' ignota"},
            {"case": {"$eq": ["$naz", LOCALE]}, "then": "U23 del paese"}], "default": "U23 stranieri"}}}},
        {"$group": {"_id": {"competition": "$competition", "gruppo": "$gruppo", "fascia": "$fascia"},
                    "tiri": {"$sum": 1}, "distanza_media": {"$avg": "$distanza"},
                    "xg_medio": {"$avg": "$shot.statsbomb_xg"}, "xg": {"$sum": "$shot.statsbomb_xg"},
                    "gol": {"$sum": {"$cond": [{"$eq": ["$shot.outcome", "Goal"]}, 1, 0]}}}},
        {"$sort": {"_id.competition": 1, "_id.gruppo": 1, "_id.fascia": 1}}])
    print("A4  tiri esclusi i rigori, per distanza dal centro della porta, in yard, per campionato")
    groups = {}
    for d in docs:
        groups.setdefault((d["_id"]["competition"], d["_id"]["gruppo"]), []).append(d)
    for (comp, g), rows in groups.items():
        n = sum(x["tiri"] for x in rows)
        dist = sum(x["distanza_media"] * x["tiri"] for x in rows) / n
        xg = sum(x["xg"] for x in rows)
        gol = sum(x["gol"] for x in rows)
        dentro = sum(x["tiri"] for x in rows if x["_id"]["fascia"] < "4")
        q = gol / n
        se = (q * (1 - q) / n) ** 0.5   # errore standard della quota di gol (binomiale)
        print(f"    {comp[:7]:7s} {g:22s} {n:>5} tiri, distanza media {dist:4.1f}, entro 18 yd {dentro / n * 100:3.0f}%, "
              f"xG medio {xg / n:.3f}, gol {gol} ({q * 100:.1f}% +/- {se * 100:.1f}), gol - xG {gol - xg:+.1f}")

    # A5 - cambio di allenatore: minuti dei giovani per periodo in panchina
    docs = r.aggregate("A5", "teams", [
        {"$match": {"manager_spells.1": {"$exists": True}}},
        {"$unwind": {"path": "$manager_spells", "includeArrayIndex": "n"}},
        {"$lookup": {"from": "appearances",
                     "let": {"t": "$_id", "da": "$manager_spells.from", "a": "$manager_spells.to"},
                     "pipeline": [
                         {"$match": {"$expr": {"$and": [{"$eq": ["$team_id", "$$t"]},
                                                        {"$gte": ["$match_date", "$$da"]},
                                                        {"$lte": ["$match_date", "$$a"]}]}}},
                         {"$group": {"_id": None, "tot": {"$sum": "$minutes"},
                                     "u23": {"$sum": {"$cond": [U23, "$minutes", 0]}},
                                     "u23_locali": {"$sum": {"$cond": [U23_LOCALE, "$minutes", 0]}}}}],
                     "as": "m"}},
        {"$unwind": "$m"},
        {"$group": {"_id": "$_id", "squadra": {"$first": "$name"}, "competizione": {"$first": "$competition"},
                    "periodi": {"$push": {"n": "$n", "allenatori": "$manager_spells.names",
                                          "da": "$manager_spells.from", "a": "$manager_spells.to",
                                          "partite": "$manager_spells.matches",
                                          "quota_u23": pct("$m.u23", "$m.tot"),
                                          "quota_u23_locali": pct("$m.u23_locali", "$m.tot")}}}},
        {"$set": {"periodi": {"$sortArray": {"input": "$periodi", "sortBy": {"n": 1}}}}},
        {"$sort": {"competizione": 1, "squadra": 1}}])
    print("A5  squadre con piu' periodi in panchina: quota di minuti U23 (tutti / di casa) per periodo")
    for d in docs:
        print(f"    {d['squadra']} ({d['competizione']})")
        for p in d["periodi"]:
            who = " + ".join(p["allenatori"]) or "(nessun allenatore indicato)"
            print(f"       {p['da']:%d/%m/%y}-{p['a']:%d/%m/%y} {p['partite']:>2} partite  {who:35s} "
                  f"{f1(p['quota_u23'])}  {f1(p['quota_u23_locali'])}")
    # A6 - ricezioni entro 12 yard dal dischetto (108, 40) degli U23 in ruoli offensivi, per 90 minuti
    #      giocati in quei ruoli. $unionWith porta da appearances i minuti di ogni U23, anche di chi non
    #      ha ricezioni nella zona; con piu' ruoli in una partita i minuti sono divisi in parti uguali.
    min_off = {"$multiply": ["$minutes", {"$divide": [
        {"$size": {"$filter": {"input": "$positions", "cond": {"$in": ["$$this", OFFENSIVI]}}}},
        {"$size": "$positions"}]}]}
    docs = r.aggregate("A6", "events", [
        {"$geoNear": {"near": [108, 40], "distanceField": "distanza", "key": "location", "maxDistance": 12,
                      "query": {"player.u23": True, "type": "Ball Receipt*", "position": {"$in": OFFENSIVI}}}},
        {"$group": {"_id": {"player": "$player.id", "competition": "$competition"},
                    "ricezioni": {"$sum": 1}, "somma_distanze": {"$sum": "$distanza"}}},
        {"$unionWith": {"coll": "appearances", "pipeline": [
            {"$match": {"season": "2015/2016", "age_at_match": {"$lt": 23}, "positions": {"$in": OFFENSIVI}}},
            {"$group": {"_id": {"player": "$player_id", "competition": "$competition"},
                        "naz": {"$first": "$nationality"}, "minuti": {"$sum": min_off}}}]}},
        {"$group": {"_id": "$_id", "naz": {"$max": "$naz"}, "minuti": {"$sum": "$minuti"},
                    "ricezioni": {"$sum": "$ricezioni"}, "somma_distanze": {"$sum": "$somma_distanze"}}},
        {"$match": {"minuti": {"$gte": 450}}},
        {"$set": {"gruppo": {"$cond": [{"$eq": ["$naz", {"$cond": [{"$eq": ["$_id.competition", "Serie A"]},
                                                                    "Italy", "England"]}]},
                                       "U23 del paese", "U23 stranieri"]},
                  "per_90_giocatore": {"$multiply": [{"$divide": ["$ricezioni", "$minuti"]}, 90]}}},
        {"$group": {"_id": {"competition": "$_id.competition", "gruppo": "$gruppo"}, "giocatori": {"$sum": 1},
                    "senza_ricezioni": {"$sum": {"$cond": [{"$eq": ["$ricezioni", 0]}, 1, 0]}},
                    "ricezioni": {"$sum": "$ricezioni"}, "minuti": {"$sum": "$minuti"},
                    "somma_distanze": {"$sum": "$somma_distanze"},
                    "mediana_per_90": {"$median": {"input": "$per_90_giocatore", "method": "approximate"}}}},
        {"$project": {"giocatori": 1, "senza_ricezioni": 1, "ricezioni": 1, "minuti": {"$round": ["$minuti", 0]},
                      "distanza_media": {"$cond": [{"$gt": ["$ricezioni", 0]},
                                                   {"$round": [{"$divide": ["$somma_distanze", "$ricezioni"]}, 1]},
                                                   None]},
                      "per_90": {"$round": [{"$multiply": [{"$divide": ["$ricezioni", "$minuti"]}, 90]}, 2]},
                      "mediana_per_90": {"$round": ["$mediana_per_90", 2]}}},
        {"$sort": {"_id.competition": 1, "_id.gruppo": 1}}])
    print("A6  tentativi di ricezione entro 12 yard dal dischetto, inclusi quelli incompleti (Incomplete), U23 con almeno 450 minuti in ruoli offensivi")
    for d in docs:
        print(f"    {d['_id']['competition']:15s} {d['_id']['gruppo']:14s} {d['giocatori']:>3} giocatori "
              f"({d['senza_ricezioni']} senza tentativi di ricezione) {d['ricezioni']:>5} tentativi di ricezione {d['minuti']:>7.0f} min  "
              f"{d['per_90']:>5} per 90' (mediana {d['mediana_per_90']})  distanza media {d['distanza_media']} yd")

    print(f"\nRisultati: {RES.relative_to(ROOT)}/, explain: {EXPL.relative_to(ROOT)}/")
    return 0


if __name__ == "__main__":
    sys.exit(main())
