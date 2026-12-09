#!/usr/bin/env python3
"""
Crea il database con i validatori e importa le collezioni da import/data/processed/mongo/.

  1. ricrea ogni collezione da zero con il suo validatore (schema/validators.json);
  2. importa i file a blocchi; i documenti rifiutati non fermano l'import e vengono salvati,
     con il messaggio d'errore, in schema/rifiutati_import.json;
  3. salva collStats e dbStats in explain/stats_dopo_import.json;
  4. salva un campione casuale di 1000 documenti per collezione ($sample) in sample/.

Gli indici si creano in indexes/.

Uso:
  python3 import/05_load_mongodb.py
  python3 import/05_load_mongodb.py --uri mongodb://localhost:27017 --db dms_giovani
  python3 import/05_load_mongodb.py --only players,teams      # solo alcune collezioni
"""

import argparse
import json
import sys
import time
from pathlib import Path

try:
    from bson import json_util
    from pymongo import MongoClient
    from pymongo.errors import BulkWriteError
except ImportError:
    print("Serve pymongo: pip install pymongo")
    sys.exit(2)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = PROJECT_ROOT / "import" / "data" / "processed" / "mongo"
VALIDATORS = PROJECT_ROOT / "schema" / "validators.json"
REJECTED = PROJECT_ROOT / "schema" / "rifiutati_import.json"
STATS = PROJECT_ROOT / "explain" / "stats_dopo_import.json"
SAMPLE_DIR = PROJECT_ROOT / "sample"
COLLECTIONS = ["teams", "coaches", "players", "matches", "appearances", "events"]
BATCH = 5000
SAMPLE_SIZE = 1000


def strip_comments(obj):
    """Toglie le chiavi che iniziano con '_' (commenti nel file dei validatori), tranne '_id'."""
    if isinstance(obj, dict):
        return {k: strip_comments(v) for k, v in obj.items() if not k.startswith("_") or k == "_id"}
    if isinstance(obj, list):
        return [strip_comments(x) for x in obj]
    return obj


def load_collection(db, name, schema, rejected):
    db.drop_collection(name)
    db.create_collection(name, validator={"$jsonSchema": schema},
                         validationLevel="strict", validationAction="error")
    coll = db[name]
    path = DATA_DIR / f"{name}.jsonl"
    inserted, batch, offset, t0 = 0, [], 0, time.time()

    def flush():
        nonlocal inserted, batch, offset
        if not batch:
            return
        try:
            res = coll.insert_many(batch, ordered=False)
            inserted += len(res.inserted_ids)
        except BulkWriteError as e:
            details = e.details
            inserted += details.get("nInserted", 0)
            for err in details.get("writeErrors", []):
                rejected.append({
                    "collection": name,
                    "line": offset + err["index"] + 1,
                    "code": err.get("code"),
                    "errmsg": err.get("errmsg"),
                    "errInfo": err.get("errInfo"),
                    "document": batch[err["index"]],
                })
        offset += len(batch)
        batch = []

    with open(path, encoding="utf-8") as f:
        for line in f:
            batch.append(json_util.loads(line))
            if len(batch) >= BATCH:
                flush()
                if name == "events" and offset % 250_000 == 0:
                    print(f"    {offset:,} documenti letti ({time.time() - t0:.0f}s)".replace(",", "."))
    flush()
    n_rej = sum(1 for r in rejected if r["collection"] == name)
    print(f"  {name:12s} {inserted:>10,} inseriti, {n_rej} rifiutati ({time.time() - t0:.0f}s)".replace(",", "."))
    return inserted


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--uri", default="mongodb://localhost:27017")
    ap.add_argument("--db", default="dms_giovani")
    ap.add_argument("--only", help="collezioni da caricare, separate da virgola")
    args = ap.parse_args()

    schemas = strip_comments(json.loads(VALIDATORS.read_text(encoding="utf-8")))
    names = args.only.split(",") if args.only else COLLECTIONS
    missing = [n for n in names if not (DATA_DIR / f"{n}.jsonl").exists()]
    if missing:
        print(f"Mancano i file {missing} in {DATA_DIR}: esegui prima import/04_transform.py")
        return 2

    report_path = DATA_DIR / "transform_report.json"
    if report_path.exists():
        report = json.loads(report_path.read_text(encoding="utf-8"))
        duplicates = report.get("duplicati", {})
        if any(check["righe_duplicate"] for check in duplicates.values()):
            print(f"Import annullato: risolvi i duplicati indicati in {report_path}.")
            return 1

    client = MongoClient(args.uri, serverSelectionTimeoutMS=5000)
    client.admin.command("ping")
    db = client[args.db]
    print(f"MongoDB {client.server_info()['version']} - database '{args.db}'")

    rejected = []
    counts = {}
    for name in names:
        counts[name] = load_collection(db, name, schemas[name], rejected)

    # documenti rifiutati: se si caricano solo alcune collezioni si aggiornano solo quelle
    old = json.loads(REJECTED.read_text(encoding="utf-8")) if REJECTED.exists() and args.only else []
    old = [r for r in old if r["collection"] not in names]
    REJECTED.parent.mkdir(parents=True, exist_ok=True)
    REJECTED.write_text(json_util.dumps(old + rejected, indent=2, ensure_ascii=False,
                                        json_options=json_util.RELAXED_JSON_OPTIONS), encoding="utf-8")

    # statistiche
    STATS.parent.mkdir(parents=True, exist_ok=True)
    def coll_stats(n):
        return next(db[n].aggregate([{"$collStats": {"storageStats": {}, "count": {}}}]))

    stats = {"dbStats": db.command("dbStats"),
             "collStats": {n: coll_stats(n) for n in COLLECTIONS if n in db.list_collection_names()}}
    STATS.write_text(json_util.dumps(stats, indent=2, json_options=json_util.RELAXED_JSON_OPTIONS), encoding="utf-8")

    # campioni casuali
    SAMPLE_DIR.mkdir(exist_ok=True)
    for name in names:
        docs = list(db[name].aggregate([{"$sample": {"size": SAMPLE_SIZE}}]))
        (SAMPLE_DIR / f"{name}.json").write_text(
            json_util.dumps(docs, indent=1, ensure_ascii=False, json_options=json_util.RELAXED_JSON_OPTIONS),
            encoding="utf-8")

    print(f"\nRifiutati dal validatore: {len(rejected)} -> {REJECTED.relative_to(PROJECT_ROOT)}")
    for r in rejected[:5]:
        print(f"  {r['collection']} riga {r['line']}: {r['errmsg']}")
    print(f"Statistiche: {STATS.relative_to(PROJECT_ROOT)}")
    print(f"Campioni: {SAMPLE_DIR.relative_to(PROJECT_ROOT)}/<collezione>.json")
    size = stats["dbStats"]
    print(f"Database: {size.get('objects', 0):,} documenti, dati {size.get('dataSize', 0) / 1e9:.2f} GB, "
          f"su disco {size.get('storageSize', 0) / 1e9:.2f} GB".replace(",", "."))
    return 0


if __name__ == "__main__":
    sys.exit(main())
