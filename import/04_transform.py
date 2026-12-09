#!/usr/bin/env python3
"""
Dai dati grezzi alle collezioni: un file JSON Lines per collezione in import/data/processed/mongo/.

Input: import/data/raw/statsbomb, import/data/raw/wikidata, import/data/processed/wikidata_links.json.

  events.jsonl       un documento per evento, con il sottodocumento del suo tipo (pass, shot, ...)
  matches.jsonl      partita con allenatori e formazioni incorporati, minuti calcolati
  appearances.jsonl  una riga per giocatore e partita: minuti, eta', nazionalita'
  players.jsonl      anagrafica StatsBomb e Wikidata, carriera come array
  teams.jsonl        squadra con i periodi in panchina
  coaches.jsonl      allenatore con carriera da allenatore e da giocatore
  transform_report.json  conteggi e controlli

Date in Extended JSON ({"$date": ...}), leggibili da mongoimport e da bson.json_util.

Trasformazioni:
  - le enumerazioni {id, name} (tipo evento, esito, parte del corpo, ...) diventano il solo nome;
    restano {id, name} le entita' (giocatore, squadra, destinatario, ...);
  - minuti giocati dalle posizioni in formazione e dalla fine di ogni tempo ("Half End");
  - eta' alla partita dalla data di nascita Wikidata; senza abbinamento resta null;
  - apostrofi raddoppiati corretti in "name" ("N''Golo Kanté"), originale in "name_raw".
"""

import json
import re
import sys
import time
from collections import Counter, defaultdict
from datetime import date, datetime, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SB_DIR = PROJECT_ROOT / "import" / "data" / "raw" / "statsbomb"
WD_DIR = PROJECT_ROOT / "import" / "data" / "raw" / "wikidata"
LINKS = PROJECT_ROOT / "import" / "data" / "processed" / "wikidata_links.json"
MATCH_REPORT = PROJECT_ROOT / "import" / "data" / "processed" / "report_wikidata_match.json"
OUT_DIR = PROJECT_ROOT / "import" / "data" / "processed" / "mongo"

COMPETITIONS = [(12, 27), (2, 27)]
PERIOD_START = {1: 0, 2: 45 * 60, 3: 90 * 60, 4: 105 * 60, 5: 120 * 60}
ENTITY_KEYS = {"player", "team", "recipient", "possession_team", "replacement"}  # restano {id, name}
NATIONAL_RX = re.compile(r"national|nazionale|selecci", re.I)
YOUTH_RX = re.compile(r"under[- ]?\d|\bU-?\d{2}\b|youth|primavera|giovanil|academy|reserve|juvenil"
                      r"|olimpic|olympic|\bII\b| B$|next gen|sub-?\d", re.I)
LOAN_RX = re.compile(r"loan|prestito", re.I)


# ---------------------------------------------------------------------------
# Utilita'
# ---------------------------------------------------------------------------
def d(v):
    """Data -> Extended JSON {"$date": ...}; None resta None."""
    if v is None:
        return None
    if isinstance(v, date) and not isinstance(v, datetime):
        v = datetime(v.year, v.month, v.day, tzinfo=timezone.utc)
    return {"$date": v.strftime("%Y-%m-%dT%H:%M:%SZ")}


def parse_date(v):
    if not v:
        return None
    m = re.match(r"^\+?(\d{4})-(\d{2})-(\d{2})", v)
    if not m:
        return None
    y, mo, dd = (int(x) for x in m.groups())
    try:
        return date(y, max(mo, 1), max(dd, 1))
    except ValueError:
        return None


def clock(s):
    """'MM:SS' (orologio di gara StatsBomb) -> secondi."""
    if s is None:
        return None
    mm, ss = s.split(":")
    return int(mm) * 60 + int(ss)


def clean_name(s):
    return s.strip().replace("''", "'").replace('"', "'") if s else s


def qid(uri):
    return uri.rsplit("/", 1)[-1]


def age_at(dob, when):
    return round((when - dob).days / 365.25, 2) if dob and when else None


def simplify(obj, parent_key=None):
    """Riduce le enumerazioni {id, name} al solo nome, ricorsivamente."""
    if isinstance(obj, dict):
        if set(obj) == {"id", "name"} and parent_key not in ENTITY_KEYS:
            return obj["name"]
        return {k: simplify(v, k) for k, v in obj.items()}
    if isinstance(obj, list):
        return [simplify(x, parent_key) for x in obj]
    return obj


def read_bindings(*folders):
    rows = []
    for name in folders:
        folder = WD_DIR / name
        index = folder / "index.json"
        files = ([folder / f for f in json.loads(index.read_text(encoding="utf-8"))["files"]]
                 if index.exists() else sorted(folder.glob("batch_*.json")))
        for f in files:
            rows.extend(json.loads(f.read_text(encoding="utf-8"))["results"]["bindings"])
    return rows


def val(row, key):
    return row[key]["value"] if key in row else None


class JsonlWriter:
    def __init__(self, path, *, unique_key=None):
        self.f = open(path, "w", encoding="utf-8")
        self.n = 0
        self.unique_key = unique_key
        self.seen = set() if unique_key else None
        self.duplicates = Counter()

    def write(self, doc):
        if self.seen is not None:
            key = doc["_id"]
            if key in self.seen:
                self.duplicates[key] += 1
            else:
                self.seen.add(key)
        self.f.write(json.dumps(doc, ensure_ascii=False, separators=(",", ":")) + "\n")
        self.n += 1

    def close(self):
        self.f.close()
        self.seen = None

    def duplicate_summary(self):
        return {
            "chiave": self.unique_key,
            "documenti_controllati": self.n,
            "righe_duplicate": sum(self.duplicates.values()),
            "chiavi_duplicate": dict(self.duplicates),
        }


# ---------------------------------------------------------------------------
# Wikidata
# ---------------------------------------------------------------------------
def load_wikidata():
    labels = {}
    for r in read_bindings("countries", "labels"):
        labels[qid(r["c"]["value"])] = val(r, "cLabel") or val(r, "cLabelEn")
    countries_en = {qid(r["c"]["value"]): val(r, "cLabelEn") or val(r, "cLabel")
                    for r in read_bindings("countries")}

    clubs = defaultdict(lambda: {"label": None, "types": set(), "country": None})
    for r in read_bindings("clubs", "clubs_extra", "clubs_manual"):
        c = clubs[qid(r["club"]["value"])]
        c["label"] = c["label"] or val(r, "clubLabel")
        if "type" in r:
            c["types"].add(qid(r["type"]["value"]))
        if "country" in r and not c["country"]:
            c["country"] = countries_en.get(qid(r["country"]["value"]))

    persons = defaultdict(lambda: {"label": None, "dob": None, "citizenship": set(), "positions": set(),
                                   "height": None, "birthplace": None, "birth_coord": None,
                                   "transfermarkt": None})
    for r in read_bindings("persons", "persons_extra", "persons_manual"):
        p = persons[qid(r["p"]["value"])]
        p["label"] = p["label"] or val(r, "pLabel")
        p["dob"] = p["dob"] or parse_date(val(r, "dob"))
        if "citizenship" in r:
            p["citizenship"].add(countries_en.get(qid(val(r, "citizenship")), qid(val(r, "citizenship"))))
        if "position" in r:
            p["positions"].add(labels.get(qid(val(r, "position")), qid(val(r, "position"))))
        if "height" in r and p["height"] is None:
            h = float(val(r, "height"))
            p["height"] = round(h / 100, 2) if h > 3 else round(h, 2)  # cm o m -> metri
        if "birthplace" in r and not p["birthplace"]:
            p["birthplace"] = labels.get(qid(val(r, "birthplace")), qid(val(r, "birthplace")))
        if "birthCoord" in r and not p["birth_coord"]:
            m = re.match(r"Point\(([-\d.eE]+) ([-\d.eE]+)\)", val(r, "birthCoord"))
            if m:  # GeoJSON: [longitudine, latitudine]
                p["birth_coord"] = {"type": "Point", "coordinates": [float(m.group(1)), float(m.group(2))]}
        p["transfermarkt"] = p["transfermarkt"] or val(r, "transfermarkt")

    # carriere: una voce per dichiarazione Wikidata (?st), le righe ripetute si fondono
    stmts = {}
    for r in read_bindings("careers", "careers_extra", "careers_manual"):
        if (val(r, "rank") or "").endswith("DeprecatedRank"):
            continue
        st = val(r, "st")
        e = stmts.setdefault(st, {"person": qid(val(r, "p")), "team": qid(val(r, "team")),
                                  "start": None, "end": None, "acq": set(), "dep": set(),
                                  "apps": None, "goals": None})
        e["start"] = e["start"] or parse_date(val(r, "start"))
        e["end"] = e["end"] or parse_date(val(r, "end"))
        for k, key in (("acq", "acquisition"), ("dep", "departure")):
            v = val(r, key)
            if v:
                e[k].add(labels.get(qid(v), qid(v)) if v.startswith("http") else v)
        for k in ("apps", "goals"):
            v = val(r, k)
            if v is not None and e[k] is None:
                try:
                    e[k] = int(float(v))
                except ValueError:
                    pass
    careers = defaultdict(list)
    for e in stmts.values():
        club = clubs[e["team"]]
        label = club["label"] or e["team"]
        careers[e["person"]].append({
            "club_qid": e["team"], "club": label,
            "start": d(e["start"]), "end": d(e["end"]),
            "loan": any(LOAN_RX.search(a) for a in e["acq"]),
            "acquisition": sorted(e["acq"]) or None, "departure": sorted(e["dep"]) or None,
            "apps": e["apps"], "goals": e["goals"],
            "national_team": bool(NATIONAL_RX.search(label)),
            "youth_team": bool(YOUTH_RX.search(label)),
            "_sort": e["start"] or date(1900, 1, 1),
        })
    for lst in careers.values():
        lst.sort(key=lambda x: x["_sort"])
        for x in lst:
            del x["_sort"]

    coaching = defaultdict(dict)
    for r in read_bindings("coaching", "coaching_manual"):
        key = (qid(val(r, "team")), val(r, "start"), val(r, "end"))
        coaching[qid(val(r, "p"))].setdefault(key, set()).add(val(r, "source"))
    coaching_list = {}
    for p, spells in coaching.items():
        lst = []
        for (team, start, end), sources in spells.items():
            lst.append({"club_qid": team, "club": clubs[team]["label"] or team,
                        "start": d(parse_date(start)), "end": d(parse_date(end)),
                        "source": sorted(sources), "_sort": parse_date(start) or date(1900, 1, 1)})
        lst.sort(key=lambda x: x["_sort"])
        for x in lst:
            del x["_sort"]
        coaching_list[p] = lst
    return persons, careers, coaching_list


def player_wikidata(link, persons, careers):
    """Campi `wikidata` e `career` di un giocatore dal suo abbinamento (usata anche da OP6)."""
    q = link.get("qid")
    wd = {"status": link.get("status"), "method": link.get("method"),
          "confidence": link.get("confidence"), "qid": q}
    if not q:
        return wd, []
    ps = persons[q]
    wd.update({
        "label": ps["label"], "dob": d(ps["dob"]), "citizenship": sorted(ps["citizenship"]),
        "positions": sorted(ps["positions"]), "height_m": ps["height"],
        "birthplace": ps["birthplace"], "birth_location": ps["birth_coord"],
        "transfermarkt_id": ps["transfermarkt"]})
    return wd, careers.get(q, [])


# ---------------------------------------------------------------------------
# Minuti giocati
# ---------------------------------------------------------------------------
def period_ends(events):
    """Fine di ogni tempo (secondi di orologio) dagli eventi 'Half End'."""
    ends = {}
    for e in events:
        if e["type"]["name"] == "Half End":
            t = e["minute"] * 60 + e["second"]
            ends[e["period"]] = max(ends.get(e["period"], 0), t)
    if not ends:  # ripiego: ultimo evento di ogni tempo
        for e in events:
            ends[e["period"]] = max(ends.get(e["period"], 0), e["minute"] * 60 + e["second"])
    return ends


def minutes_played(positions, ends):
    last_period = max(ends) if ends else 2
    total = 0
    for pos in positions:
        fp, fc = pos["from_period"], clock(pos["from"])
        tp = pos["to_period"] or last_period
        tc = clock(pos["to"]) if pos["to"] is not None else None
        for p in range(fp, tp + 1):
            start = fc if p == fp else PERIOD_START.get(p, 0)
            end = tc if (tc is not None and p == tp) else ends.get(p, start)
            total += max(0, end - start)
    return round(total / 60, 1)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main() -> int:
    if not LINKS.exists():
        print("Manca import/data/processed/wikidata_links.json: esegui prima import/03_match_wikidata.py")
        return 2
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    t0 = time.time()

    links = json.loads(LINKS.read_text(encoding="utf-8"))
    team_qid = {}
    if MATCH_REPORT.exists():
        for t in json.loads(MATCH_REPORT.read_text(encoding="utf-8")).get("squadre", []):
            team_qid[t["team"]] = t["club_qid"]
    print("Carico Wikidata...")
    persons, careers, coaching = load_wikidata()

    # Partite
    matches = []
    for comp, season in COMPETITIONS:
        matches += json.loads((SB_DIR / "matches" / str(comp) / f"{season}.json").read_text(encoding="utf-8"))
    matches.sort(key=lambda m: (m["match_date"], m["match_id"]))
    print(f"{len(matches)} partite")

    players = {}   # player_id -> info aggregata da StatsBomb
    teams = {}     # team_id -> info
    coaches = {}   # coach_id -> info
    report = Counter()
    issues = defaultdict(list)

    w_events = JsonlWriter(OUT_DIR / "events.jsonl", unique_key="ID evento")
    w_matches = JsonlWriter(OUT_DIR / "matches.jsonl", unique_key="ID partita")
    w_apps = JsonlWriter(OUT_DIR / "appearances.jsonl", unique_key="ID partita–ID giocatore")

    def player_dob(pid):
        link = links["players"].get(str(pid)) or {}
        return persons[link["qid"]]["dob"] if link.get("qid") else None

    for i, m in enumerate(matches, 1):
        mid = m["match_id"]
        mdate = parse_date(m["match_date"])
        comp_name = m["competition"]["competition_name"]
        season_name = m["season"]["season_name"]
        events = json.loads((SB_DIR / "events" / f"{mid}.json").read_text(encoding="utf-8"))
        lineups = json.loads((SB_DIR / "lineups" / f"{mid}.json").read_text(encoding="utf-8"))
        ends = period_ends(events)

        # --- squadre e allenatori della partita
        sides = {}
        for side, prefix in (("home", "home_team"), ("away", "away_team")):
            t = m[prefix]
            tid, tname = t[f"{prefix}_id"], t[f"{prefix}_name"]
            mgrs = []
            for c in t.get("managers") or []:
                # Márquez: elencato tra gli allenatori, ma era titolare del Verona (ALLENATORI_ERRATI)
                if (mid, tid, c["id"]) == (3878541, 226, 1002096):
                    issues["correzioni_allenatori"].append({
                        "match_id": mid, "team_id": tid, "coach_id": c["id"],
                        "motivo": "Rafael Márquez era in campo come giocatore del Verona",
                    })
                    continue
                mgrs.append({"coach_id": c["id"], "name": c["name"].strip()})
                co = coaches.setdefault(c["id"], {"names": Counter(), "nickname": c.get("nickname"),
                                                 "dob": c.get("dob"), "country": (c.get("country") or {}).get("name"),
                                                 "teams": set()})
                co["names"][c["name"].strip()] += 1
                co["teams"].add(tid)
            if len(mgrs) != 1:
                issues["partite_con_zero_o_piu_allenatori"].append({"match_id": mid, "team": tname,
                                                                    "managers": [x["name"] for x in mgrs]})
            sides[side] = {"team_id": tid, "name": tname, "score": m.get(f"{side}_score"), "managers": mgrs}
            te = teams.setdefault(tid, {"name": tname, "competition": comp_name, "season": season_name,
                                        "matches": []})
            te["matches"].append((mdate, mid, tuple(x["coach_id"] for x in mgrs),
                                  tuple(x["name"] for x in mgrs)))

        # --- formazioni, minuti e presenze
        lineup_docs = []
        ages = {}
        for team in lineups:
            tid = team["team_id"]
            opp = sides["away"]["team_id"] if tid == sides["home"]["team_id"] else sides["home"]["team_id"]
            for p in team["lineup"]:
                pid = p["player_id"]
                positions = p.get("positions") or []
                started = any(x.get("start_reason") == "Starting XI" for x in positions)
                mins = minutes_played(positions, ends)
                if mins > 130:
                    issues["minuti_oltre_130"].append({"match_id": mid, "player_id": pid, "minutes": mins})
                dob = player_dob(pid)
                age = age_at(dob, mdate)
                ages[pid] = age
                name = clean_name(p["player_name"])
                nat = (p.get("country") or {}).get("name")
                lineup_docs.append({
                    "team_id": tid, "team": team["team_name"], "player_id": pid, "name": name,
                    "nickname": clean_name(p.get("player_nickname")), "jersey": p.get("jersey_number"),
                    "country": nat, "started": started, "minutes": mins,
                    "positions": [simplify({k: v for k, v in x.items()}) for x in positions],
                    "cards": simplify(p.get("cards") or []),
                })
                w_apps.write({
                    "_id": f"{mid}-{pid}", "match_id": mid, "match_date": d(mdate),
                    "competition": comp_name, "season": season_name,
                    "team_id": tid, "team": team["team_name"], "opponent_id": opp,
                    "player_id": pid, "player_name": name, "nationality": nat,
                    "started": started, "minutes": mins,
                    "positions": sorted({x["position"] for x in positions}),
                    "age_at_match": age,
                })
                pl = players.setdefault(pid, {"names": Counter(), "nicknames": Counter(),
                                              "countries": Counter(), "teams": {}, "minutes": 0.0,
                                              "apps": 0, "starts": 0})
                pl["names"][p["player_name"]] += 1
                if p.get("player_nickname"):
                    pl["nicknames"][p["player_nickname"]] += 1
                pl["countries"][nat] += 1
                pl["teams"][tid] = team["team_name"]
                pl["minutes"] += mins
                pl["apps"] += 1 if mins > 0 else 0
                pl["starts"] += 1 if started else 0

        w_matches.write({
            "_id": mid, "competition": comp_name, "season": season_name,
            "match_date": d(mdate), "kick_off": m.get("kick_off"), "match_week": m.get("match_week"),
            "stadium": simplify(m.get("stadium")), "referee": simplify(m.get("referee")),
            "home": sides["home"], "away": sides["away"],
            "periods": len(ends), "lineups": lineup_docs,
        })

        # --- eventi
        for e in events:
            e = dict(e)
            doc = {"_id": e.pop("id"), "match_id": mid, "match_date": d(mdate),
                   "competition": comp_name, "season": season_name}
            if "location" in e and not (0 <= e["location"][0] <= 120 and 0 <= e["location"][1] <= 80):
                report["eventi_fuori_dal_campo"] += 1
            pl = e.get("player")
            if pl:
                a = ages.get(pl["id"])
                e["player"] = {"id": pl["id"], "name": clean_name(pl["name"]), "age": a,
                               "u23": (a < 23) if a is not None else None}
            doc.update(simplify(e))
            w_events.write(doc)
        report["eventi"] += len(events)
        if i % 50 == 0 or i == len(matches):
            print(f"  {i}/{len(matches)} partite, {report['eventi']} eventi ({time.time() - t0:.0f}s)")

    w_events.close(); w_matches.close(); w_apps.close()

    # --- giocatori
    w = JsonlWriter(OUT_DIR / "players.jsonl")
    for pid, pl in sorted(players.items()):
        raw = pl["names"].most_common(1)[0][0]
        link = links["players"].get(str(pid)) or {}
        wd, career = player_wikidata(link, persons, careers)
        doc = {"_id": pid, "name": clean_name(raw), "nickname": clean_name(pl["nicknames"].most_common(1)[0][0])
               if pl["nicknames"] else None,
               "nationality": pl["countries"].most_common(1)[0][0],
               "teams_2015_16": [{"team_id": t, "team": n} for t, n in sorted(pl["teams"].items())],
               "season_totals": {"minutes": round(pl["minutes"], 1), "appearances": pl["apps"],
                                 "starts": pl["starts"]},
               "wikidata": wd}
        if clean_name(raw) != raw:
            doc["name_raw"] = raw
        if len(pl["names"]) > 1:
            doc["name_variants"] = sorted(pl["names"])
        doc["career"] = career
        w.write(doc)
    w.close()

    # --- squadre, con i periodi in panchina
    w = JsonlWriter(OUT_DIR / "teams.jsonl")
    for tid, te in sorted(teams.items()):
        spells = []
        for mdate, mid, ids, names in sorted(te["matches"]):
            if spells and spells[-1]["coach_ids"] == list(ids):
                spells[-1]["to"] = d(mdate)
                spells[-1]["matches"] += 1
            else:
                spells.append({"coach_ids": list(ids), "names": list(names),
                               "from": d(mdate), "to": d(mdate), "matches": 1})
        w.write({"_id": tid, "name": te["name"], "competition": te["competition"], "season": te["season"],
                 "wikidata_qid": team_qid.get(te["name"]), "manager_spells": spells})
    w.close()

    # --- allenatori
    w = JsonlWriter(OUT_DIR / "coaches.jsonl")
    for cid, co in sorted(coaches.items()):
        link = links["coaches"].get(str(cid)) or {}
        q = link.get("qid")
        dob = parse_date(co["dob"])
        dob_source = "statsbomb" if dob else None
        if not dob and q and persons[q]["dob"]:
            dob, dob_source = persons[q]["dob"], "wikidata"
        w.write({"_id": cid, "name": co["names"].most_common(1)[0][0], "nickname": co["nickname"],
                 "dob": d(dob), "dob_source": dob_source, "country": co["country"],
                 "teams_2015_16": sorted(co["teams"]),
                 "wikidata": {"qid": q, "status": link.get("status"), "method": link.get("method")},
                 "coaching_career": coaching.get(q, []) if q else [],
                 "playing_career": careers.get(q, []) if q else []})
    w.close()

    # --- report
    unmatched = [(pid, pl) for pid, pl in players.items()
                 if not (links["players"].get(str(pid)) or {}).get("qid")]
    rep = {
        "documenti": {"events": report["eventi"], "matches": len(matches),
                      "appearances": w_apps.n,
                      "players": len(players), "teams": len(teams), "coaches": len(coaches)},
        "eventi_fuori_dal_campo": report["eventi_fuori_dal_campo"],
        "giocatori_senza_wikidata": {
            "numero": len(unmatched),
            "minuti_totali": round(sum(pl["minutes"] for _, pl in unmatched), 1),
            "con_almeno_un_minuto": sum(1 for _, pl in unmatched if pl["minutes"] > 0),
            "dettaglio": sorted(({"player_id": pid, "name": clean_name(pl["names"].most_common(1)[0][0]),
                                  "teams": sorted(pl["teams"].values()), "minutes": round(pl["minutes"], 1),
                                  "appearances": pl["apps"]} for pid, pl in unmatched),
                                key=lambda x: -x["minutes"]),
        },
        "duplicati": {
            "matches": w_matches.duplicate_summary(),
            "events": w_events.duplicate_summary(),
            "appearances": w_apps.duplicate_summary(),
        },
        "problemi": {k: v for k, v in issues.items()},
        "secondi": round(time.time() - t0),
    }
    (OUT_DIR / "transform_report.json").write_text(json.dumps(rep, indent=2, ensure_ascii=False), encoding="utf-8")

    print("\nDocumenti scritti in import/data/processed/mongo/:")
    for k, v in rep["documenti"].items():
        print(f"  {k:12s} {v:>10,}".replace(",", "."))
    g = rep["giocatori_senza_wikidata"]
    print(f"Giocatori senza Wikidata: {g['numero']}, di cui {g['con_almeno_un_minuto']} con almeno un minuto "
          f"giocato ({g['minuti_totali']} minuti in totale)")
    print(f"Eventi con coordinate fuori dal campo: {rep['eventi_fuori_dal_campo']}")
    print(f"Tempo: {rep['secondi']}s. Report: import/data/processed/mongo/transform_report.json")
    for collection, check in rep["duplicati"].items():
        print(f"Duplicati {collection}: {check['righe_duplicate']} su {check['documenti_controllati']}")
    if any(check["righe_duplicate"] for check in rep["duplicati"].values()):
        print("Duplicati rilevati. Correggi le collisioni indicate nel report e ripeti la trasformazione.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
