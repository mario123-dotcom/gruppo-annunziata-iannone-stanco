#!/usr/bin/env python3
"""
Scarica da Wikidata (SPARQL) i dati grezzi su giocatori, allenatori e club.

Legge da import/data/raw/statsbomb/ le persone da cercare e salva le risposte senza modifiche,
con il testo di ogni query, in import/data/raw/wikidata/. L'abbinamento si fa in 03_match_wikidata.py.

Query:
  A   players_candidates  candidati per nome tra i calciatori
  B   coaches_candidates  candidati per data di nascita tra calciatori e allenatori
  C   persons             anagrafica dei candidati
  D   careers             carriere da giocatore (P54): date, prestiti, presenze, gol
  E   coaching            carriere da allenatore (P6087, P286)
  F   clubs               club e nazionali comparsi in C, D, E
  G   players_search      ricerca senza accenti per i giocatori rimasti senza candidati
  C2, D2, F2              come C, D, F per i candidati trovati con G
  M                       voci indicate in import/data/manual/wikidata_overrides.json
  H   countries           nomi dei paesi, per confrontare le nazionalita'
  N   labels              nomi di ruoli, luoghi di nascita e tipi di trasferimento

I blocchi gia' scaricati vengono saltati. Wikimedia chiede uno User-Agent con un contatto:
--contact oppure la variabile WIKIDATA_CONTACT.

Uso:
  python3 import/02_download_wikidata.py --contact nome.cognome@studenti.unisa.it
  python3 import/02_download_wikidata.py --contact ... --only A,B   # solo alcune query
"""

import argparse
import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ENDPOINT = "https://query.wikidata.org/sparql"
PAUSE = 1.0        # secondi tra una richiesta e l'altra
RETRIES = 5
TIMEOUT = 120      # il servizio interrompe comunque le query oltre i 60 s

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SB_DIR = PROJECT_ROOT / "import" / "data" / "raw" / "statsbomb"
OUT_DIR = PROJECT_ROOT / "import" / "data" / "raw" / "wikidata"
MANIFEST = OUT_DIR / "manifest.json"
OVERRIDES = PROJECT_ROOT / "import" / "data" / "manual" / "wikidata_overrides.json"

FOOTBALLER = "wd:Q937857"        # association football player
FOOTBALL_MANAGER = "wd:Q628099"  # association football manager
LANGS = ["it", "en", "es"]

USER_AGENT = None  # impostato in main()


# ---------------------------------------------------------------------------
# SPARQL
# ---------------------------------------------------------------------------
class QueryFailed(Exception):
    pass


def sparql(query: str) -> dict:
    """Esegue una query con nuovi tentativi; solleva QueryFailed se fallisce."""
    body = urllib.parse.urlencode({"query": query}).encode()
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/sparql-results+json",
        "Content-Type": "application/x-www-form-urlencoded",
    }
    for attempt in range(1, RETRIES + 1):
        req = urllib.request.Request(ENDPOINT, data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
                text = resp.read().decode("utf-8")
            return json.loads(text)
        except urllib.error.HTTPError as e:
            if e.code == 429:  # troppe richieste: rispettiamo Retry-After
                wait = int(e.headers.get("Retry-After", "30"))
            elif e.code in (500, 502, 503, 504):  # spesso timeout lato server
                wait = 5 * attempt
            else:
                raise QueryFailed(f"HTTP {e.code}: {e.read()[:300]!r}") from e
            print(f"    HTTP {e.code}, nuovo tentativo tra {wait}s", file=sys.stderr)
            time.sleep(wait)
        except (urllib.error.URLError, TimeoutError, ConnectionError, ValueError) as e:
            wait = 5 * attempt
            print(f"    errore ({e}), nuovo tentativo tra {wait}s", file=sys.stderr)
            time.sleep(wait)
    raise QueryFailed("troppi tentativi falliti")


def lit(s: str, lang: str) -> str:
    """Letterale SPARQL con lingua; json.dumps fa l'escape di virgolette e backslash."""
    return json.dumps(s, ensure_ascii=False) + "@" + lang


def run_batched(name: str, items: list, build_query, batch_size: int) -> dict:
    """Esegue build_query a blocchi e salva ogni risposta grezza (q_<hash>.json e .rq).

    Un blocco con la stessa query non viene riscaricato; index.json elenca i file della risposta
    attuale. Un blocco che fallisce viene diviso a meta' e riprovato.
    """
    folder = OUT_DIR / name
    folder.mkdir(parents=True, exist_ok=True)
    batches = [items[i:i + batch_size] for i in range(0, len(items), batch_size)]
    stats = {"query": name, "items": len(items), "files": 0, "rows": 0, "downloaded": 0,
             "failed_items": []}
    used = []

    def handle(batch, legacy_tag):
        query = build_query(batch)
        h = hashlib.sha1(query.encode("utf-8")).hexdigest()[:12]
        out, rq = folder / f"q_{h}.json", folder / f"q_{h}.rq"
        if not out.exists():
            # vecchio formato batch_000.json: con la stessa query viene rinominato, non riscaricato
            old_json, old_rq = folder / f"batch_{legacy_tag}.json", folder / f"batch_{legacy_tag}.rq"
            if old_json.exists() and old_rq.exists() and old_rq.read_text(encoding="utf-8") == query:
                old_rq.rename(rq)
                old_json.rename(out)
        if out.exists():
            data = json.loads(out.read_text(encoding="utf-8"))
        else:
            try:
                data = sparql(query)
            except QueryFailed as e:
                if len(batch) > 1:
                    print(f"  {name}: blocco fallito ({e}); lo divido a meta'")
                    mid = len(batch) // 2
                    handle(batch[:mid], legacy_tag + "a")
                    handle(batch[mid:], legacy_tag + "b")
                else:
                    print(f"  {name}: elemento non scaricabile: {batch[0]!r} ({e})")
                    stats["failed_items"].append(batch[0])
                return
            rq.write_text(query, encoding="utf-8")
            out.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            stats["downloaded"] += 1
            time.sleep(PAUSE)
        used.append(out.name)
        stats["files"] += 1
        stats["rows"] += len(data["results"]["bindings"])

    for i, batch in enumerate(batches):
        handle(batch, f"{i:03d}")
        print(f"  {name}: blocco {i + 1}/{len(batches)}")
    (folder / "index.json").write_text(json.dumps({"files": used}, indent=1), encoding="utf-8")
    print(f"  {name}: {stats['files']} file ({stats['downloaded']} scaricati ora), "
          f"{stats['rows']} righe, {len(stats['failed_items'])} elementi falliti")
    return stats


def read_bindings(name: str) -> list:
    folder = OUT_DIR / name
    index = folder / "index.json"
    files = ([folder / f for f in json.loads(index.read_text(encoding="utf-8"))["files"]]
             if index.exists() else sorted(folder.glob("batch_*.json")))
    rows = []
    for f in files:
        rows.extend(json.loads(f.read_text(encoding="utf-8"))["results"]["bindings"])
    return rows


def qid(uri: str) -> str:
    return uri.rsplit("/", 1)[-1]


# ---------------------------------------------------------------------------
# Input da StatsBomb
# ---------------------------------------------------------------------------
def load_statsbomb_people():
    """Giocatori dalle formazioni, allenatori dai file delle partite."""
    players, coaches = {}, {}
    for f in sorted((SB_DIR / "lineups").glob("*.json")):
        for team in json.loads(f.read_text(encoding="utf-8")):
            for p in team["lineup"]:
                players.setdefault(p["player_id"], {
                    "name": p["player_name"], "nickname": p.get("player_nickname"),
                    "country": (p.get("country") or {}).get("name"),
                })
    for f in sorted((SB_DIR / "matches").glob("*/*.json")):
        for m in json.loads(f.read_text(encoding="utf-8")):
            for side in ("home_team", "away_team"):
                for c in m[side].get("managers") or []:
                    coaches.setdefault(c["id"], {
                        "name": c["name"], "nickname": c.get("nickname"), "dob": c.get("dob"),
                    })
    return players, coaches


def clean_name(s: str) -> str:
    """Corregge gli apostrofi raddoppiati di StatsBomb: "O''Brien" -> "O'Brien", 'N"Zogbia' -> "N'Zogbia"."""
    return s.strip().replace("''", "'").replace('"', "'")


def name_variants(person: dict) -> list:
    """Nome e soprannome, senza spazi o tabulazioni ai bordi (es. 'Gian Piero Ventura\\t')."""
    out = []
    for v in (person.get("name"), person.get("nickname")):
        if v and v.strip() and v.strip() not in out:
            out.append(v.strip())
    return out


# ---------------------------------------------------------------------------
# Costruttori delle query
# ---------------------------------------------------------------------------
def q_players_candidates(names: list) -> str:
    values = " ".join(lit(n, l) for n in names for l in LANGS)
    return f"""SELECT ?name ?p ?dob WHERE {{
  VALUES ?name {{ {values} }}
  ?p rdfs:label|skos:altLabel ?name ;
     wdt:P106 {FOOTBALLER} .
  OPTIONAL {{ ?p wdt:P569 ?dob }}
}}"""


def q_coaches_candidates(dobs: list) -> str:
    values = " ".join(f'"{d}T00:00:00Z"^^xsd:dateTime' for d in dobs)
    return f"""SELECT ?dob ?p ?pLabel WHERE {{
  VALUES ?dob {{ {values} }}
  ?p wdt:P569 ?dob ;
     wdt:P106 ?occ .
  VALUES ?occ {{ {FOOTBALLER} {FOOTBALL_MANAGER} }}
  SERVICE wikibase:label {{ bd:serviceParam wikibase:language "it,en,es,fr,de,pt". }}
}}"""


def q_persons(qids: list) -> str:
    values = " ".join(f"wd:{q}" for q in qids)
    return f"""SELECT ?p ?pLabel ?dob ?citizenship ?position ?height ?birthplace ?birthCoord ?transfermarkt WHERE {{
  VALUES ?p {{ {values} }}
  OPTIONAL {{ ?p wdt:P569 ?dob }}
  OPTIONAL {{ ?p wdt:P27 ?citizenship }}
  OPTIONAL {{ ?p wdt:P413 ?position }}
  OPTIONAL {{ ?p wdt:P2048 ?height }}
  OPTIONAL {{ ?p wdt:P19 ?birthplace . OPTIONAL {{ ?birthplace wdt:P625 ?birthCoord }} }}
  OPTIONAL {{ ?p wdt:P2446 ?transfermarkt }}
  SERVICE wikibase:label {{ bd:serviceParam wikibase:language "it,en". }}
}}"""


def q_careers(qids: list) -> str:
    values = " ".join(f"wd:{q}" for q in qids)
    return f"""SELECT ?p ?st ?team ?rank ?start ?end ?acquisition ?departure ?apps ?goals WHERE {{
  VALUES ?p {{ {values} }}
  ?p p:P54 ?st .
  ?st ps:P54 ?team ;
      wikibase:rank ?rank .
  OPTIONAL {{ ?st pq:P580 ?start }}
  OPTIONAL {{ ?st pq:P582 ?end }}
  OPTIONAL {{ ?st pq:P1642 ?acquisition }}
  OPTIONAL {{ ?st pq:P1643 ?departure }}
  OPTIONAL {{ ?st pq:P1350 ?apps }}
  OPTIONAL {{ ?st pq:P1351 ?goals }}
}}"""


def q_coaching(qids: list) -> str:
    values = " ".join(f"wd:{q}" for q in qids)
    return f"""SELECT ?p ?source ?team ?start ?end WHERE {{
  VALUES ?p {{ {values} }}
  {{
    ?p p:P6087 ?st . ?st ps:P6087 ?team .
    OPTIONAL {{ ?st pq:P580 ?start }} OPTIONAL {{ ?st pq:P582 ?end }}
    BIND("P6087" AS ?source)
  }} UNION {{
    ?team wdt:P286 ?p . ?team p:P286 ?st . ?st ps:P286 ?p .
    OPTIONAL {{ ?st pq:P580 ?start }} OPTIONAL {{ ?st pq:P582 ?end }}
    BIND("P286" AS ?source)
  }}
}}"""


def fold(s: str) -> str:
    """Toglie accenti e segni diacritici: 'Ioniţă' -> 'Ionita', 'Krkíc' -> 'Krkic'."""
    import unicodedata
    return "".join(ch for ch in unicodedata.normalize("NFKD", s) if not unicodedata.combining(ch))


def q_players_search(searches: list) -> str:
    """Una ricerca EntitySearch per stringa, unite con UNION (una sola richiesta HTTP)."""
    blocks = []
    for s in searches:
        lit_s = json.dumps(s, ensure_ascii=False)
        blocks.append(f"""  {{ SERVICE wikibase:mwapi {{
      bd:serviceParam wikibase:endpoint "www.wikidata.org" ;
                      wikibase:api "EntitySearch" ;
                      mwapi:search {lit_s} ;
                      mwapi:language "en" .
      ?p wikibase:apiOutputItem mwapi:item .
    }}
    BIND({lit_s} AS ?search) }}""")
    # hint:optimizer "None" fa eseguire la query nell'ordine scritto: prima le ricerche, poi il
    # filtro sui calciatori. Senza, il motore parte dai ~400.000 calciatori e va in timeout.
    return f"""SELECT ?search ?p ?dob WHERE {{
  hint:Query hint:optimizer "None" .
{chr(10).join(['  UNION' + b[2:] if i else b for i, b in enumerate(blocks)])}
  ?p wdt:P106 {FOOTBALLER} .
  OPTIONAL {{ ?p wdt:P569 ?dob }}
}}"""


def q_countries(qids: list) -> str:
    values = " ".join(f"wd:{q}" for q in qids)
    return f"""SELECT ?c ?cLabel ?cLabelEn WHERE {{
  VALUES ?c {{ {values} }}
  OPTIONAL {{ ?c rdfs:label ?cLabelEn . FILTER(LANG(?cLabelEn) = "en") }}
  SERVICE wikibase:label {{ bd:serviceParam wikibase:language "it,en". }}
}}"""


def q_clubs(qids: list) -> str:
    values = " ".join(f"wd:{q}" for q in qids)
    return f"""SELECT ?club ?clubLabel ?type ?country ?league ?coord WHERE {{
  VALUES ?club {{ {values} }}
  OPTIONAL {{ ?club wdt:P31 ?type }}
  OPTIONAL {{ ?club wdt:P17 ?country }}
  OPTIONAL {{ ?club wdt:P118 ?league }}
  OPTIONAL {{ ?club wdt:P625 ?coord }}
  SERVICE wikibase:label {{ bd:serviceParam wikibase:language "it,en". }}
}}"""


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main() -> int:
    global USER_AGENT
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--contact", default=os.environ.get("WIKIDATA_CONTACT"),
                    help="email o pagina di contatto per lo User-Agent (obbligatorio per Wikimedia)")
    ap.add_argument("--only", default="A,B,C,D,E,F,G,C2,D2,F2,M,H,N", help="query da eseguire, es. A,B")
    args = ap.parse_args()
    if not args.contact:
        print("Indica un contatto: --contact tua.email@... (lo richiedono le regole di Wikimedia).")
        return 2
    USER_AGENT = f"DMS-UNISA-progetto/1.0 ({args.contact}) python-urllib"
    steps = set(args.only.upper().split(","))

    if not (SB_DIR / "lineups").exists():
        print("Mancano i dati StatsBomb: esegui prima import/01_download_statsbomb.py")
        return 2

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    players, coaches = load_statsbomb_people()
    print(f"Da StatsBomb: {len(players)} giocatori, {len(coaches)} allenatori")
    all_stats = []

    if "A" in steps:  # candidati giocatori per nome
        names = sorted({n for p in players.values() for n in name_variants(p)})
        all_stats.append(run_batched("players_candidates", names, q_players_candidates, 150))

    if "B" in steps:  # candidati allenatori per data di nascita
        dobs = sorted({c["dob"] for c in coaches.values() if c.get("dob")})
        missing = [c["name"] for c in coaches.values() if not c.get("dob")]
        if missing:
            print(f"  allenatori senza data di nascita in StatsBomb: {missing}")
        all_stats.append(run_batched("coaches_candidates", dobs, q_coaches_candidates, 80))

    player_qids = sorted({qid(r["p"]["value"]) for r in read_bindings("players_candidates")})
    coach_qids = sorted({qid(r["p"]["value"]) for r in read_bindings("coaches_candidates")})
    person_qids = sorted(set(player_qids) | set(coach_qids))
    print(f"Candidati: {len(player_qids)} per i giocatori, {len(coach_qids)} per gli allenatori")

    if "C" in steps:
        all_stats.append(run_batched("persons", person_qids, q_persons, 100))
    if "D" in steps:
        all_stats.append(run_batched("careers", person_qids, q_careers, 100))
    if "E" in steps:
        all_stats.append(run_batched("coaching", coach_qids, q_coaching, 40))

    if "F" in steps:  # club e nazionali comparsi nelle carriere
        club_qids = {qid(r["team"]["value"]) for r in read_bindings("careers")}
        club_qids |= {qid(r["team"]["value"]) for r in read_bindings("coaching")}
        all_stats.append(run_batched("clubs", sorted(club_qids), q_clubs, 150))

    # --- Ricerca tollerante per i giocatori rimasti senza candidati -------------------
    found_names = {r["name"]["value"] for r in read_bindings("players_candidates")}
    no_cand = [p for p in players.values() if not any(n in found_names for n in name_variants(p))]
    # per ogni nome: originale, apostrofi corretti, e senza accenti (stesso ordine in 03)
    searches = sorted({v for p in no_cand for n in name_variants(p)
                       for v in (n, clean_name(n), fold(clean_name(n)))})
    if "G" in steps:
        print(f"Giocatori senza candidati dopo A: {len(no_cand)} -> {len(searches)} ricerche")
        all_stats.append(run_batched("players_search", searches, q_players_search, 10))

    extra_qids = sorted({qid(r["p"]["value"]) for r in read_bindings("players_search")}
                        - set(person_qids))
    print(f"Candidati nuovi dalla ricerca tollerante: {len(extra_qids)}")
    if "C2" in steps:
        all_stats.append(run_batched("persons_extra", extra_qids, q_persons, 100))
    if "D2" in steps:
        all_stats.append(run_batched("careers_extra", extra_qids, q_careers, 100))
    if "F2" in steps:
        known_clubs = {qid(r["club"]["value"]) for r in read_bindings("clubs")}
        new_clubs = {qid(r["team"]["value"]) for r in read_bindings("careers_extra")} - known_clubs
        all_stats.append(run_batched("clubs_extra", sorted(new_clubs), q_clubs, 150))

    # --- Correzioni manuali: dati delle voci indicate a mano e non ancora scaricate ----------
    if "M" in steps and OVERRIDES.exists():
        ov = json.loads(OVERRIDES.read_text(encoding="utf-8"))
        wanted, wanted_coaches = set(), set()
        for section in ("players", "coaches"):
            for v in ov.get(section, {}).values():
                q = v.get("qid") if isinstance(v, dict) else v
                if q:
                    wanted.add(q)
                    if section == "coaches":
                        wanted_coaches.add(q)
        manual_qids = sorted(wanted - set(person_qids) - set(extra_qids))
        manual_coaches = sorted(wanted_coaches - set(coach_qids))
        print(f"Correzioni manuali: {len(wanted)} voci indicate, {len(manual_qids)} da scaricare")
        all_stats.append(run_batched("persons_manual", manual_qids, q_persons, 100))
        all_stats.append(run_batched("careers_manual", manual_qids, q_careers, 100))
        all_stats.append(run_batched("coaching_manual", manual_coaches, q_coaching, 40))
        known = {qid(r["club"]["value"]) for r in read_bindings("clubs") + read_bindings("clubs_extra")}
        new_clubs = {qid(r["team"]["value"]) for r in read_bindings("careers_manual")} - known
        all_stats.append(run_batched("clubs_manual", sorted(new_clubs), q_clubs, 150))

    if "H" in steps:  # nomi dei paesi di cittadinanza e dei club
        countries = set()
        for folder, key in (("persons", "citizenship"), ("persons_extra", "citizenship"),
                            ("persons_manual", "citizenship"), ("clubs", "country"),
                            ("clubs_extra", "country"), ("clubs_manual", "country")):
            countries |= {qid(r[key]["value"]) for r in read_bindings(folder) if key in r}
        all_stats.append(run_batched("countries", sorted(countries), q_countries, 200))

    if "N" in steps:  # nomi di ruoli, luoghi di nascita, tipi di acquisizione/cessione
        refs = set()
        for folder in ("persons", "persons_extra", "persons_manual"):
            for r in read_bindings(folder):
                refs |= {qid(r[k]["value"]) for k in ("position", "birthplace") if k in r}
        for folder in ("careers", "careers_extra", "careers_manual"):
            for r in read_bindings(folder):
                refs |= {qid(r[k]["value"]) for k in ("acquisition", "departure")
                         if k in r and r[k]["value"].startswith("http")}
        all_stats.append(run_batched("labels", sorted(refs), q_countries, 200))

    previous = json.loads(MANIFEST.read_text(encoding="utf-8")) if MANIFEST.exists() else {}
    manifest = {
        "source": "Wikidata (https://www.wikidata.org), licenza CC0",
        "endpoint": ENDPOINT,
        "acquired_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "first_acquired_at": previous.get("first_acquired_at")
        or datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "statsbomb_people": {"players": len(players), "coaches": len(coaches)},
        "candidates": {"players": len(player_qids), "coaches": len(coach_qids)},
        "queries": {**previous.get("queries", {}), **{s["query"]: s for s in all_stats}},
        "note": "Risposte SPARQL salvate senza modifiche; il testo di ogni query e' nel file .rq accanto.",
    }
    MANIFEST.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"\nFatto. Manifest: {MANIFEST.relative_to(PROJECT_ROOT)}")
    failed = sum(len(s["failed_items"]) for s in all_stats)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
