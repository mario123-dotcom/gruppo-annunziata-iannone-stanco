#!/usr/bin/env python3
"""
Crea gli indici e misura ogni operazione con explain("executionStats") prima e dopo.

Da eseguire subito dopo import/05_load_mongodb.py, prima degli script CRUD. Per ogni esperimento:
explain senza indice (explain/<id>_prima.json), creazione, explain con indice (<id>_dopo.json).
Ogni explain e' ripetuto 3 volte: si salva l'ultimo, la mediana dei tempi va nel riepilogo.

  op1           scheda partita per _id (indice predefinito)
  op2           eventi di un giocatore e di un tipo in ordine     {player.id, type, match_date, index}
  op5           eventi di una partita in ordine                   {match_id, index}
  op4           palloni ricevuti in area dagli U23: {location 2d, type} contro {location 2d, player.u23}
  tiri          tiri di una squadra in un periodo                 {team.id, match_date}, parziale
  scartato      {type}, misurato ed eliminato
  op3           minuti degli U23 italiani per squadra             {competition, nationality, age_at_match}
  q1_esr        classifica U21: E-S-R contro E-R-S                {nationality, season_totals.minutes, wikidata.dob}
  q4_2dsphere   italiani nati al Sud                              {wikidata.birth_location: 2dsphere}
  a5_periodo    presenze di una squadra tra due date (A5)         {team_id, match_date}
  a4_geonear    $geoNear sui tiri con l'indice 2d di op4
  op5_scrittura cancellazione e inserimento di una partita, senza indici e con tutti gli indici

Output: explain/*.json, explain/riepilogo_indici.json, explain/stats_dopo_indici.json

Uso: python3 indexes/01_indici_con_explain.py [--uri ...] [--db dms_giovani]
"""

import argparse
import json
import statistics
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from bson import json_util
from pymongo import ASCENDING, DESCENDING, MongoClient

PROJECT_ROOT = Path(__file__).resolve().parent.parent
OUT = PROJECT_ROOT / "explain"
REPEAT = 3

# area di rigore offensiva sul campo StatsBomb 120x80 (attacco verso x = 120)
AREA_DI_RIGORE = [[102, 18], [120, 62]]


# --------------------------------------------------------------------------- explain

def find_stats(expl):
    """Restituisce il blocco che contiene queryPlanner ed executionStats.
    Per find e' la radice; per un'aggregation puo' essere dentro stages[0].$cursor."""
    if isinstance(expl, dict):
        if "queryPlanner" in expl and "executionStats" in expl:
            return expl
        for v in expl.values():
            r = find_stats(v)
            if r:
                return r
    elif isinstance(expl, list):
        for v in expl:
            r = find_stats(v)
            if r:
                return r
    return None


def plan_stages(plan):
    """Stage del piano vincente, dall'alto verso il basso (es. ['LIMIT', 'FETCH', 'IXSCAN'])."""
    out = []

    def walk(n):
        if isinstance(n, dict):
            if "stage" in n:
                s = n["stage"]
                if n.get("indexName"):
                    s += f"({n['indexName']})"
                out.append(s)
            for k, v in n.items():
                if k not in ("slotBasedPlan",):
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


def explain(db, cmd):
    """Esegue explain con verbosita' executionStats REPEAT volte. Restituisce (json, riassunto)."""
    times, expl = [], None
    for _ in range(REPEAT):
        expl = db.command({"explain": cmd, "verbosity": "executionStats"})
        times.append(find_stats(expl)["executionStats"]["executionTimeMillis"])
    blk = find_stats(expl)
    es = blk["executionStats"]
    stages = plan_stages(blk["queryPlanner"]["winningPlan"])
    # gli stage di un'aggregation non spinti nel motivo di query (es. $group) stanno fuori dal $cursor
    for st in expl.get("stages", [])[1:]:
        stages += [k for k in st if k.startswith("$")]
    summary = {
        "stages": compress(stages),
        "nReturned": es["nReturned"],
        "totalKeysExamined": es["totalKeysExamined"],
        "totalDocsExamined": es["totalDocsExamined"],
        "executionTimeMillis_mediana": statistics.median(times),
        "executionTimeMillis_runs": times,
    }
    return expl, summary


def save(name, expl):
    (OUT / f"{name}.json").write_text(
        json_util.dumps(expl, indent=2, json_options=json_util.RELAXED_JSON_OPTIONS), encoding="utf-8")


def index_sizes(db, coll):
    s = next(db[coll].aggregate([{"$collStats": {"storageStats": {}}}]))
    return s["storageStats"]["indexSizes"]


def fmt_row(label, s):
    return (f"    {label:6s} {' > '.join(s['stages']):55s} keys {s['totalKeysExamined']:>9} "
            f"docs {s['totalDocsExamined']:>9} ret {s['nReturned']:>7} {s['executionTimeMillis_mediana']:>7} ms")


# --------------------------------------------------------------------------- esperimenti

def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--uri", default="mongodb://localhost:27017")
    ap.add_argument("--db", default="dms_giovani")
    args = ap.parse_args()
    db = MongoClient(args.uri, serverSelectionTimeoutMS=5000)[args.db]
    OUT.mkdir(exist_ok=True)
    results = []

    def experiment(eid, op, coll, cmd, create, descr, why, after_label="dopo"):
        """Misura cmd, crea gli indici in `create` (lista di (chiavi, opzioni)), misura di nuovo."""
        print(f"\n[{eid}] {descr}")
        expl, before = explain(db, cmd)
        save(f"{eid}_prima", expl)
        print(fmt_row("prima", before))
        t0 = time.time()
        for keys, opts in create:
            db[coll].create_index(keys, **opts)
        build = round(time.time() - t0, 1)
        expl, after = explain(db, cmd)
        save(f"{eid}_dopo", expl)
        print(fmt_row(after_label, after))
        res = {"id": eid, "op": op, "collection": coll, "descrizione": descr, "motivazione": why,
               "comando": cmd, "indici": [{"keys": k, **o} for k, o in create],
               "secondi_creazione": build, "prima": before, "dopo": after}
        results.append(res)
        return res

    # --- 0. si riparte senza indici secondari, cosi' lo script si puo' rilanciare
    for c in ("events", "appearances", "matches", "players", "teams", "coaches"):
        db[c].drop_indexes()
    print("Indici secondari eliminati: si parte dal solo _id.")

    # parametri delle query
    top = next(db.appearances.aggregate([
        {"$match": {"competition": "Serie A", "nationality": "Italy", "age_at_match": {"$lt": 23}}},
        {"$group": {"_id": "$player_id", "name": {"$first": "$player_name"}, "min": {"$sum": "$minutes"}}},
        {"$sort": {"min": -1, "_id": 1}}, {"$limit": 1}]))
    player_id, player_name = top["_id"], top["name"]
    match_id = db.matches.find_one({}, sort=[("_id", 1)], projection={"_id": 1})["_id"]
    juve = db.teams.find_one({"name": "Juventus"}, projection={"_id": 1})["_id"]
    print(f"Parametri: giocatore {player_id} ({player_name}), partita {match_id}, Juventus = {juve}")

    # --- OP5 scrittura, prima degli indici: si cancella e reinserisce una partita
    def write_cost():
        docs = list(db.events.find({"match_id": match_id}))
        runs = []
        for _ in range(REPEAT):
            t0 = time.perf_counter()
            db.events.delete_many({"match_id": match_id})
            t1 = time.perf_counter()
            db.events.insert_many(docs, ordered=False)
            t2 = time.perf_counter()
            runs.append({"delete_ms": round((t1 - t0) * 1000, 1), "insert_ms": round((t2 - t1) * 1000, 1)})
        return {"eventi": len(docs),
                "delete_ms_mediana": statistics.median(r["delete_ms"] for r in runs),
                "insert_ms_mediana": statistics.median(r["insert_ms"] for r in runs), "runs": runs}

    print("\n[op5_scrittura] cancellazione e reinserimento della partita, senza indici")
    w_before = write_cost()
    print(f"    delete {w_before['delete_ms_mediana']} ms, insert {w_before['insert_ms_mediana']} ms "
          f"({w_before['eventi']} eventi)")

    # --- OP1: riferimento, nesun indice da creare
    print("\n[op1] scheda partita per _id (indice _id predefinito)")
    expl, s = explain(db, {"find": "matches", "filter": {"_id": match_id}})
    save("op1_scheda_partita", expl)
    print(fmt_row("", s))
    results.append({"id": "op1", "op": "OP1", "collection": "matches", "descrizione": "scheda partita per _id",
                    "motivazione": "_id e' indicizzato di default: nessun indice da creare", "comando":
                    {"find": "matches", "filter": {"_id": match_id}}, "indici": [], "prima": s, "dopo": s})

    # --- OP2: E (player.id, type) + S (match_date, index); nessun range
    experiment(
        "op2", "OP2", "events",
        {"find": "events", "filter": {"player.id": player_id, "type": "Pass"},
         "sort": {"match_date": 1, "index": 1},
         "projection": {"match_date": 1, "minute": 1, "location": 1, "pass.end_location": 1, "pass.outcome": 1}},
        [([("player.id", ASCENDING), ("type", ASCENDING), ("match_date", ASCENDING), ("index", ASCENDING)],
          {"name": "op2_player_type_date_index"})],
        f"passaggi di {player_name} in ordine cronologico",
        "ESR: player.id e type uguaglianze, match_date e index ordinamento: nessun SORT in memoria")

    # --- OP5 lettura/cancellazione per partita
    experiment(
        "op5", "OP5", "events",
        {"find": "events", "filter": {"match_id": match_id}, "sort": {"index": 1}},
        [([("match_id", ASCENDING), ("index", ASCENDING)], {"name": "op5_match_index"})],
        "eventi di una partita in ordine (rilettura e cancellazione prima del ricaricamento)",
        "match_id uguaglianza, index ordinamento; lo stesso indice serve il delete_many di OP5")

    # --- OP4: due indici 2d composti a confronto (il 2d composto ammette un solo campo oltre alla posizione)
    q4 = {"find": "events", "filter": {"location": {"$geoWithin": {"$box": AREA_DI_RIGORE}},
                                       "type": "Ball Receipt*", "player.u23": True},
          "projection": {"location": 1, "player.name": 1, "team.name": 1}}
    geo = {"min": 0, "max": 121}
    exp_a = experiment("op4_A", "OP4", "events", q4,
                       [([("location", "2d"), ("type", ASCENDING)], {"name": "op4_loc2d_type", **geo})],
                       "palloni ricevuti in area da giocatori U23 - indice {location 2d, type}",
                       "il 2d filtra la zona; type ha ~35 valori")
    db.events.drop_index("op4_loc2d_type")
    exp_b = experiment("op4_B", "OP4", "events", q4,
                       [([("location", "2d"), ("player.u23", ASCENDING)], {"name": "op4_loc2d_u23", **geo})],
                       "palloni ricevuti in area da giocatori U23 - indice {location 2d, player.u23}",
                       "il 2d filtra la zona; player.u23 ha 3 valori (true, false, null)")
    key = lambda r: (r["dopo"]["totalDocsExamined"], r["dopo"]["totalKeysExamined"])
    win, lose = (exp_a, exp_b) if key(exp_a) <= key(exp_b) else (exp_b, exp_a)
    if win is exp_a:
        db.events.drop_index("op4_loc2d_u23")
        db.events.create_index([("location", "2d"), ("type", ASCENDING)], name="op4_loc2d_type", **geo)
    win["scelto"], lose["scelto"] = True, False
    print(f"    -> si tiene {win['indici'][0]['name']}")

    # --- A4 con $geoNear sull'indice 2d di OP4 (nessun indice nuovo): il filtro sui tiri non e'
    #     nell'indice, quindi $geoNear scorre il campo ad anelli e legge quasi tutti gli eventi
    a4_geo = {"aggregate": "events", "cursor": {}, "pipeline": [
        {"$geoNear": {"near": [120, 40], "distanceField": "distanza", "key": "location",
                      "query": {"type": "Shot", "shot.type": {"$ne": "Penalty"}}}},
        {"$count": "tiri"}]}
    print("\n[a4_geonear] $geoNear dei tiri sull'indice 2d di OP4 (misura del limite, nessun indice nuovo)")
    expl, a4_s = explain(db, a4_geo)
    save("a4_geonear_indice_location", expl)  
    print(fmt_row("2d OP4", a4_s))
    results.append({"id": "a4_geonear", "op": "A4", "collection": "events",
                    "descrizione": "$geoNear sui tiri con l'indice 2d di location (tutti gli eventi)",
                    "motivazione": "documenta perche' l'indice 2d non serve A4: il filtro sui tiri non e' nell'indice",
                    "comando": a4_geo, "indici": [], "misura": a4_s})

    # --- tiri: indice parziale contro indice completo sugli stessi campi
    qs = {"find": "events", "filter": {"type": "Shot", "team.id": juve,
                                       "match_date": {"$gte": datetime(2016, 1, 1, tzinfo=timezone.utc)}},
          "projection": {"player.name": 1, "location": 1, "shot.statsbomb_xg": 1, "shot.outcome": 1}}
    res = experiment("tiri", "OP2 (tiri di una squadra in un periodo)", "events", qs,
                     [([("team.id", ASCENDING), ("match_date", ASCENDING)],
                       {"name": "tiri_team_date_parziale", "partialFilterExpression": {"type": "Shot"}})],
                     "tiri della Juventus nel girone di ritorno - indice parziale",
                     "solo ~1 evento su 100 e' un tiro: l'indice parziale contiene solo quelli")
    db.events.create_index([("team.id", ASCENDING), ("match_date", ASCENDING)], name="tmp_team_date_completo")
    sizes = index_sizes(db, "events")
    res["dimensione_parziale_byte"] = sizes["tiri_team_date_parziale"]
    res["dimensione_completo_byte"] = sizes["tmp_team_date_completo"]
    db.events.drop_index("tmp_team_date_completo")
    print(f"    dimensione: parziale {res['dimensione_parziale_byte'] / 1e6:.2f} MB, "
          f"completo {res['dimensione_completo_byte'] / 1e6:.2f} MB")

    # --- indice scartato: {type}
    # caso peggiorativo: i 4 tipi piu' comuni (84% degli eventi), documenti interi
    q_common = {"find": "events",
                "filter": {"type": {"$in": ["Pass", "Ball Receipt*", "Carry", "Pressure"]}}}
    print("\n[scartato_type_comuni] i 4 tipi piu' comuni, documenti interi")
    expl, common_before = explain(db, q_common)
    save("scartato_type_comuni_prima", expl)
    print(fmt_row("prima", common_before))
    res = experiment("scartato_type", "nessuna (controprova)", "events",
                     {"find": "events", "filter": {"type": "Pass"}, "projection": {"_id": 1, "type": 1}},
                     [([("type", ASCENDING)], {"name": "scartato_type"})],
                     "tutti i passaggi - indice {type} da solo",
                     "type ha ~35 valori e i passaggi sono circa un quarto degli eventi: poco selettivo")
    expl, rare = explain(db, {"find": "events", "filter": {"type": "Own Goal For"}})
    save("scartato_type_raro_dopo", expl)
    res["tipo_raro_dopo"] = rare
    print(fmt_row("raro", rare))
    expl, common_after = explain(db, q_common)
    save("scartato_type_comuni_dopo", expl)
    # piani alternativi valutati dal planner: se e' 0, il COLLSCAN non e' stato nemmeno considerato
    common_after["piani_scartati_dal_planner"] = len(find_stats(expl)["queryPlanner"].get("rejectedPlans", []))
    res["tipi_comuni"] = {"comando": q_common, "prima": common_before, "dopo": common_after}
    print(fmt_row("dopo", common_after) + f"  (piani alternativi: {common_after['piani_scartati_dal_planner']})")
    db.events.drop_index("scartato_type")
    res["scelto"] = False

    # --- OP3: aggregation del cruscotto
    experiment(
        "op3", "OP3", "appearances",
        {"aggregate": "appearances", "cursor": {}, "pipeline": [
            {"$match": {"competition": "Serie A", "nationality": "Italy", "age_at_match": {"$lt": 23}}},
            {"$group": {"_id": "$team", "minuti_u23_italiani": {"$sum": "$minutes"}}},
            {"$sort": {"minuti_u23_italiani": -1}}]},
        [([("competition", ASCENDING), ("nationality", ASCENDING), ("age_at_match", ASCENDING)],
          {"name": "op3_comp_naz_eta"})],
        "minuti degli U23 italiani per squadra in Serie A",
        "E (competition, nationality) poi R (age_at_match); season non serve: nel database c'e' una sola stagione")

    # --- Q1: regola ESR su players. "I 10 Under 21 italiani con piu' minuti":
    #     nationality = uguaglianza (E), season_totals.minutes = ordinamento (S), wikidata.dob = range (R)
    q1 = {"find": "players",
          "filter": {"nationality": "Italy", "wikidata.dob": {"$gte": datetime(1995, 1, 1, tzinfo=timezone.utc)}},
          "sort": {"season_totals.minutes": -1}, "limit": 10,
          "projection": {"_id": 0, "name": 1, "wikidata.dob": 1, "season_totals.minutes": 1}}
    print("\n[q1_esr] senza indici secondari su players")
    expl, base = explain(db, q1)
    save("q1_esr_senza_indice", expl)
    print(fmt_row("nessuno", base))
    db.players.create_index([("nationality", ASCENDING), ("wikidata.dob", ASCENDING),
                             ("season_totals.minutes", DESCENDING)], name="q1_ers_controprova")
    res = experiment("q1_esr", "OP3 (classifica) / Q1", "players", dict(q1, hint="q1_ers_controprova"),
                     [([("nationality", ASCENDING), ("season_totals.minutes", DESCENDING), ("wikidata.dob", ASCENDING)],
                       {"name": "q1_esr_naz_minuti_dob"})],
                     "10 U21 italiani con piu' minuti: ordine E-R-S (prima) contro E-S-R (dopo)",
                     "ESR: l'ordinamento (minuti) va prima del range (data di nascita) per evitare il SORT in memoria",
                     after_label="E-R-S")
    res["senza_indice"] = base
    # il "dopo" deve usare il nuovo indice: hint esplicito, poi senza hint (scelta del planner)
    expl, s = explain(db, dict(q1, hint="q1_esr_naz_minuti_dob"))
    save("q1_esr_dopo", expl)
    res["dopo"] = s
    expl, s = explain(db, q1)
    save("q1_esr_planner", expl)
    res["scelta_planner"] = s
    print(fmt_row("dopo", res["dopo"]))
    print(fmt_row("plann.", s))
    # seconda controprova: intervallo poco selettivo (nati dal 1985). Con molti documenti nel range
    # l'ordinamento in memoria di E-R-S costa di piu' e la regola ESR dovrebbe prevalere.
    q1b = dict(q1, filter={"nationality": "Italy",
                           "wikidata.dob": {"$gte": datetime(1985, 1, 1, tzinfo=timezone.utc)}})
    print("\n[q1_esr_ampio] stessa query, nati dal 1985 (intervallo poco selettivo)")
    wide = {}
    for label, hint in (("E-R-S", "q1_ers_controprova"), ("E-S-R", "q1_esr_naz_minuti_dob"), ("plann.", None)):
        expl, s_ = explain(db, dict(q1b, hint=hint) if hint else q1b)
        save(f"q1_esr_ampio_{label.replace('-', '').replace('.', '').lower()}", expl)
        wide[label] = s_
        print(fmt_row(label, s_))
    res["intervallo_ampio"] = {"comando": q1b, **wide}
    db.players.drop_index("q1_ers_controprova")

    # --- Q4 / OP3 per territorio: indice 2dsphere sui luoghi di nascita 
    aree_path = PROJECT_ROOT / "queries" / "aree_italia.geojson"
    if aree_path.exists():
        aree = json.loads(aree_path.read_text(encoding="utf-8"))
        sud = next(f["geometry"] for f in aree["features"] if f["properties"]["area"].startswith("Sud"))
        q4 = {"find": "players", "filter": {"wikidata.birth_location": {"$geoWithin": {"$geometry": sud}},
                                            "nationality": "Italy", "season_totals.minutes": {"$gt": 0}},
              "projection": {"_id": 0, "name": 1, "wikidata.birthplace": 1, "season_totals.minutes": 1}}
        print("\n[q4_2dsphere] riferimento senza indici (hint $natural)")
        expl, q4_base = explain(db, dict(q4, hint={"$natural": 1}))
        save("q4_2dsphere_senza_indice", expl)
        print(fmt_row("nessuno", q4_base))
        res_q4 = experiment(
            "q4_2dsphere", "OP3 (per area di nascita) / Q4", "players", q4,
            [([("wikidata.birth_location", "2dsphere")], {"name": "q4_nascita_2dsphere"})],
            "italiani nati al Sud e nelle isole che hanno giocato nel 2015/16",
            "punti GeoJSON [lon, lat] sulla Terra: serve il 2dsphere (il 2d e' per il piano del campo)")
        res_q4["senza_indice"] = q4_base
    else:
        print("\n[q4_2dsphere] SALTATO: manca queries/aree_italia.geojson")

    # --- A5 / OP3 per periodo: presenze di una squadra tra due date
    roma = db.teams.find_one({"name": "AS Roma"}, {"manager_spells": 1})
    spell = roma["manager_spells"][-1]
    a5_pipeline = [
        {"$match": {"manager_spells.1": {"$exists": True}}},
        {"$unwind": "$manager_spells"},
        {"$lookup": {"from": "appearances",
                     "let": {"t": "$_id", "da": "$manager_spells.from", "a": "$manager_spells.to"},
                     "pipeline": [{"$match": {"$expr": {"$and": [{"$eq": ["$team_id", "$$t"]},
                                                                 {"$gte": ["$match_date", "$$da"]},
                                                                 {"$lte": ["$match_date", "$$a"]}]}}},
                                  {"$group": {"_id": None, "tot": {"$sum": "$minutes"}}}],
                     "as": "m"}}]

    def lookup_stats():
        e = db.command({"explain": {"aggregate": "teams", "pipeline": a5_pipeline, "cursor": {}},
                        "verbosity": "executionStats"})
        save_name = "a5_lookup_" + ("dopo" if "op3_team_data" in index_sizes(db, "appearances") else "prima")
        save(save_name, e)
        st = next((x for x in e.get("stages", []) if "$lookup" in x), {})
        return {k: st.get(k) for k in ("totalDocsExamined", "totalKeysExamined", "collectionScans",
                                        "indexesUsed", "executionTimeMillisEstimate")}

    lk_before = lookup_stats()
    res = experiment(
        "a5_periodo", "OP3 (per periodo in panchina) / A5", "appearances",
        {"find": "appearances", "filter": {"team_id": roma["_id"], "match_date": {"$gte": spell["from"],
                                                                                 "$lte": spell["to"]}}},
        [([("team_id", ASCENDING), ("match_date", ASCENDING)], {"name": "op3_team_data"})],
        f"presenze della Roma nel periodo di {', '.join(spell['names'])}",
        "team_id uguaglianza, match_date range; lo usa il $lookup di A5, una ricerca per periodo in panchina")
    res["lookup_A5"] = {"prima": lk_before, "dopo": lookup_stats()}
    print(f"    $lookup di A5: prima {res['lookup_A5']['prima']}")
    print(f"                   dopo  {res['lookup_A5']['dopo']}")

    # --- OP5 scrittura con tutti gli indici
    print("\n[op5_scrittura] cancellazione e reinserimento della partita, con tutti gli indici")
    w_after = write_cost()
    print(f"    delete {w_after['delete_ms_mediana']} ms, insert {w_after['insert_ms_mediana']} ms")
    results.append({"id": "op5_scrittura", "op": "OP5", "collection": "events",
                    "descrizione": f"delete_many + insert_many degli eventi della partita {match_id}",
                    "senza_indici": w_before, "con_indici": w_after,
                    "indici_presenti": [ix["name"] for ix in db.events.list_indexes()]})

    # --- stats() completi con gli indici definitivi 
    colls = ("teams", "coaches", "players", "matches", "appearances", "events")
    stats = {"dbStats": db.command("dbStats"),
             "collStats": {c: next(db[c].aggregate([{"$collStats": {"storageStats": {}, "count": {}}}]))
                           for c in colls}}
    (OUT / "stats_dopo_indici.json").write_text(
        json_util.dumps(stats, indent=2, json_options=json_util.RELAXED_JSON_OPTIONS), encoding="utf-8")
    print(f"\nStatistiche con gli indici: {OUT / 'stats_dopo_indici.json'}")

    # --- riepilogo
    final = {c: index_sizes(db, c) for c in ("events", "appearances", "players")}
    summary = {"parametri": {"player_id": player_id, "player_name": player_name, "match_id": match_id,
                             "juventus_team_id": juve, "area_di_rigore": AREA_DI_RIGORE},
               "esperimenti": results, "dimensione_indici_finali_byte": final}
    (OUT / "riepilogo_indici.json").write_text(
        json_util.dumps(summary, indent=2, ensure_ascii=False, json_options=json_util.RELAXED_JSON_OPTIONS),
        encoding="utf-8")

    print(f"\nRiepilogo: {OUT / 'riepilogo_indici.json'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
