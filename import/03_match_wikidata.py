#!/usr/bin/env python3
"""
Abbina giocatori e allenatori StatsBomb alle voci di Wikidata, a partire dai soli dati grezzi.

Output in import/data/processed/: wikidata_links.json (abbinamenti), report_wikidata_match.json
e .md (numeri e casi da rivedere).

Giocatori
  1. Candidati: calciatori Wikidata con nome o alias uguale al nome o al soprannome StatsBomb
     (query A); per chi non ne ha, la ricerca senza accenti (query G).
  2. Filtro: eta' tra 15 e 45 anni al 1/1/2016.
  3. Squadre: ogni squadra StatsBomb e' collegata al club Wikidata che compare piu' spesso nelle
     carriere dei suoi giocatori con un solo candidato (i nomi dei club nelle due fonti sono
     troppo diversi per un confronto testuale).
  4. Punteggio: +3 club della squadra in carriera nel 2015/16, +2 club senza date,
     +1 club in un altro periodo, +1 cittadinanza uguale alla nazionalita' StatsBomb.
  5. Esito: candidato unico -> abbinato; piu' candidati, il migliore ha il club, punteggio >= 2
     e staccato dal secondo -> abbinato; altrimenti da rivedere a mano.
Allenatori: stessa data di nascita (query B) e parole del nome in comune. Gli allenatori indicati
per errore dalla fonte (ALLENATORI_ERRATI) sono esclusi.

Correzioni manuali: import/data/manual/wikidata_overrides.json, ad esempio
  {"players": {"25345": {"qid": "Q313570", "reason": "..."},
               "386653": {"qid": null, "reason": "nessuna voce su Wikidata"}}}
Un QID forza l'abbinamento, null registra che la voce non esiste. Dopo una modifica rilanciare
02 (scarica i QID nuovi) e poi 03.
"""

import json
import re
import sys
import unicodedata
from collections import Counter, defaultdict
from datetime import date
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SB_DIR = PROJECT_ROOT / "import" / "data" / "raw" / "statsbomb"
WD_DIR = PROJECT_ROOT / "import" / "data" / "raw" / "wikidata"
OUT_DIR = PROJECT_ROOT / "import" / "data" / "processed"
OVERRIDES = PROJECT_ROOT / "import" / "data" / "manual" / "wikidata_overrides.json"

COMPETITIONS = {(12, 27): "Serie A 2015/16", (2, 27): "Premier League 2015/16"}
SEASON_START, SEASON_END = date(2015, 7, 1), date(2016, 6, 30)
REF_DATE = date(2016, 1, 1)

# Allenatori elencati per errore da StatsBomb: (match_id, team_id, coach_id) -> motivo.
# Esclusi anche in 04_transform.py.
ALLENATORI_ERRATI = {(3878541, 226, 1002096): "Rafael Márquez era in campo come giocatore del Verona"}

# Parole che non distinguono un club da un altro
CLUB_STOPWORDS = {
    "fc", "f", "c", "ac", "as", "ss", "ssc", "us", "uc", "cfc", "bc", "afc", "acf", "sc",
    "calcio", "football", "club", "de", "di", "citta", "the", "1909", "1913", "1907",
    "1899", "1919", "1926", "1927", "1946", "spa", "srl",
}
# Nazionalita' StatsBomb -> nomi (inglesi) dei paesi Wikidata equivalenti
NATIONALITY_ALIASES = {
    "england": {"united kingdom"}, "scotland": {"united kingdom"}, "wales": {"united kingdom"},
    "northern ireland": {"united kingdom"},
    "korea (south)": {"south korea"}, "côte d'ivoire": {"ivory coast"},
    "czech republic": {"czech republic", "czechia"},
    "venezuela (bolivarian republic)": {"venezuela"},
    "ireland": {"ireland", "republic of ireland"},
    "united states": {"united states", "united states of america"},
    "congo dr": {"democratic republic of the congo"},
    "dr congo": {"democratic republic of the congo"},
    "republic of macedonia": {"north macedonia"},
}


# ---------------------------------------------------------------------------
# Utilita'
# ---------------------------------------------------------------------------
def fold(s: str) -> str:
    """Minuscolo, senza accenti ne' punteggiatura, spazi normalizzati."""
    s = unicodedata.normalize("NFKD", s)
    s = "".join(ch for ch in s if not unicodedata.combining(ch)).lower()
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def tokens(s: str) -> set:
    return {t for t in fold(s).split() if len(t) > 1}


def qid(uri: str) -> str:
    return uri.rsplit("/", 1)[-1]


def parse_date(v: str | None) -> date | None:
    if not v:
        return None
    m = re.match(r"^\+?(\d{4})-(\d{2})-(\d{2})", v)
    if not m:
        return None
    y, mo, d = (int(x) for x in m.groups())
    try:
        return date(y, max(mo, 1), max(d, 1))
    except ValueError:
        return None


def read_bindings(*folders: str) -> list:
    """Risposte elencate in index.json (oppure i vecchi file batch_*.json)."""
    rows = []
    for name in folders:
        folder = WD_DIR / name
        index = folder / "index.json"
        files = ([folder / f for f in json.loads(index.read_text(encoding="utf-8"))["files"]]
                 if index.exists() else sorted(folder.glob("batch_*.json")))
        for f in files:
            rows.extend(json.loads(f.read_text(encoding="utf-8"))["results"]["bindings"])
    return rows


def clean_name(s: str) -> str:
    """Come in 02: apostrofi raddoppiati di StatsBomb corretti ("O''Brien" -> "O'Brien")."""
    return s.strip().replace("''", "'").replace('"', "'")


def club_may_match(sb_team: str, wd_label: str) -> bool:
    """Almeno una parola distintiva in comune ('H. Verona' ~ 'Hellas Verona').

    Propone solo i candidati per resolve_teams: da solo confonderebbe 'Manchester City' e
    'Manchester United'.
    """
    sb = {t for t in tokens(sb_team) - CLUB_STOPWORDS if len(t) >= 3}
    wd = {t for t in tokens(wd_label) - CLUB_STOPWORDS if len(t) >= 3}
    return any(a.startswith(b) or b.startswith(a) for a in sb for b in wd)


# ---------------------------------------------------------------------------
# Carico StatsBomb
# ---------------------------------------------------------------------------
def load_statsbomb():
    match_comp = {}
    coaches = {}
    for (comp, season), label in COMPETITIONS.items():
        for m in json.loads((SB_DIR / "matches" / str(comp) / f"{season}.json").read_text(encoding="utf-8")):
            match_comp[m["match_id"]] = label
            for side, name_key in (("home_team", "home_team_name"), ("away_team", "away_team_name")):
                for c in m[side].get("managers") or []:
                    if (m["match_id"], m[side][f"{side}_id"], c["id"]) in ALLENATORI_ERRATI:
                        continue
                    e = coaches.setdefault(c["id"], {"names": set(), "dob": c.get("dob"),
                                                    "teams": set(), "competitions": set()})
                    e["names"].add(c["name"])
                    if c.get("nickname"):
                        e["names"].add(c["nickname"])
                    e["teams"].add(m[side][name_key])
                    e["competitions"].add(label)

    players = {}
    for f in sorted((SB_DIR / "lineups").glob("*.json")):
        mid = int(f.stem)
        for team in json.loads(f.read_text(encoding="utf-8")):
            for p in team["lineup"]:
                e = players.setdefault(p["player_id"], {
                    "names": Counter(), "nicknames": Counter(), "countries": Counter(),
                    "teams": set(), "competitions": set(), "lineups": 0})
                e["names"][p["player_name"]] += 1
                if p.get("player_nickname"):
                    e["nicknames"][p["player_nickname"]] += 1
                e["countries"][(p.get("country") or {}).get("name")] += 1
                e["teams"].add(team["team_name"])
                e["competitions"].add(match_comp.get(mid, "?"))
                e["lineups"] += 1
    return players, coaches


def variants(p: dict) -> list:
    out = []
    for v in list(p["names"]) + list(p["nicknames"]):
        v = v.strip()
        if v and v not in out:
            out.append(v)
    return out


# ---------------------------------------------------------------------------
# Carico Wikidata
# ---------------------------------------------------------------------------
def load_wikidata():
    by_name = defaultdict(set)                       # nome esatto -> QID
    for r in read_bindings("players_candidates"):
        by_name[r["name"]["value"]].add(qid(r["p"]["value"]))
    by_search = defaultdict(set)                     # stringa cercata -> QID
    for r in read_bindings("players_search"):
        by_search[r["search"]["value"]].add(qid(r["p"]["value"]))

    countries = {}
    for r in read_bindings("countries"):
        lbl = (r.get("cLabelEn") or r.get("cLabel") or {}).get("value", "")
        countries[qid(r["c"]["value"])] = lbl.lower()

    persons = defaultdict(lambda: {"label": None, "dob": None, "citizenship": set()})
    for r in read_bindings("persons", "persons_extra", "persons_manual"):
        e = persons[qid(r["p"]["value"])]
        e["label"] = e["label"] or r.get("pLabel", {}).get("value")
        d = parse_date(r.get("dob", {}).get("value"))
        if d and not e["dob"]:
            e["dob"] = d
        if "citizenship" in r:
            e["citizenship"].add(countries.get(qid(r["citizenship"]["value"]), qid(r["citizenship"]["value"])))

    clubs = {}
    for r in read_bindings("clubs", "clubs_extra", "clubs_manual"):
        clubs.setdefault(qid(r["club"]["value"]), r.get("clubLabel", {}).get("value", ""))

    careers = defaultdict(list)
    for r in read_bindings("careers", "careers_extra", "careers_manual"):
        if r.get("rank", {}).get("value", "").endswith("DeprecatedRank"):
            continue
        careers[qid(r["p"]["value"])].append({
            "team": qid(r["team"]["value"]),
            "start": parse_date(r.get("start", {}).get("value")),
            "end": parse_date(r.get("end", {}).get("value")),
        })

    # data di nascita -> {QID: etichetta}. Un dizionario e non una lista: chi e' sia calciatore sia
    # allenatore compare due volte nella risposta (una riga per professione) con lo stesso QID.
    coach_cands = defaultdict(dict)
    for r in read_bindings("coaches_candidates"):
        coach_cands[r["dob"]["value"][:10]][qid(r["p"]["value"])] = r.get("pLabel", {}).get("value", "")
    return by_name, by_search, persons, clubs, careers, coach_cands


# ---------------------------------------------------------------------------
# Abbinamento
# ---------------------------------------------------------------------------
def season_relation(stint: dict) -> str:
    """'2015/16' se il periodo comprende la stagione, 'senza date', oppure 'altro periodo'."""
    start, end = stint["start"], stint["end"]
    if not start and not end:
        return "senza date"
    if start and start > SEASON_END:
        return "altro periodo"
    if end and end.year < SEASON_START.year:   # le date sono spesso solo all'anno
        return "altro periodo"
    return "2015/16"


def resolve_teams(players, by_name, persons, clubs, careers):
    """Club Wikidata di ogni squadra StatsBomb, per votazione.

    Tra i club con nome compatibile vince quello presente nella carriera del maggior numero di
    giocatori della squadra con un solo candidato.
    """
    votes = defaultdict(Counter)
    for p in players.values():
        cands = set().union(*(by_name.get(n, set()) for n in variants(p)))
        cands = {q for q in cands if age_ok(q, persons)}
        if len(cands) != 1:
            continue
        stints = careers.get(next(iter(cands)), [])
        for team in p["teams"]:
            for club in {s["team"] for s in stints}:
                if club_may_match(team, clubs.get(club, "")):
                    votes[team][club] += 1
    resolved, table = {}, []
    all_teams = sorted({t for p in players.values() for t in p["teams"]})
    for team in all_teams:
        # a parita' di voti si ordina per QID: l'esito non dipende dall'ordine di iterazione degli insiemi
        top = sorted(votes[team].items(), key=lambda kv: (-kv[1], kv[0]))[:3]
        if top:
            resolved[team] = top[0][0]
        table.append({"team": team, "club_qid": top[0][0] if top else None,
                      "club_label": clubs.get(top[0][0]) if top else None,
                      "votes": top[0][1] if top else 0,
                      "runner_up": [{"qid": q, "label": clubs.get(q), "votes": v} for q, v in top[1:]]})
    return resolved, table


def score_candidate(q, p, persons, clubs, careers, team_qids):
    evid, score = [], 0
    stints = careers.get(q, [])
    targets = {team_qids[t] for t in p["teams"] if t in team_qids}
    relations = {season_relation(s) for s in stints if s["team"] in targets}
    if "2015/16" in relations:
        score += 3
        evid.append("club 2015/16")
    elif "senza date" in relations:
        score += 2
        evid.append("club (periodo senza date)")
    elif relations:
        score += 1
        evid.append("club (altro periodo)")
    sb_nat = fold(p["countries"].most_common(1)[0][0] or "")
    wanted = NATIONALITY_ALIASES.get(sb_nat, {sb_nat})
    if persons[q]["citizenship"] & wanted:
        score += 1
        evid.append("nazionalita'")
    return score, evid


def age_ok(q, persons) -> bool:
    dob = persons[q]["dob"]
    if not dob:
        return False
    age = (REF_DATE - dob).days / 365.25
    return 15 <= age <= 45


def match_players(players, by_name, by_search, persons, clubs, careers, team_qids, overrides):
    links, review = {}, []
    for pid, p in players.items():
        names = variants(p)
        cands = set().union(*(by_name.get(n, set()) for n in names))
        source = "nome esatto"
        if not cands:
            searched = {v for n in names for v in (n, clean_name(n), _fold_keep_case(clean_name(n)))}
            cands = set().union(*(by_search.get(s, set()) for s in searched))
            source = "ricerca tollerante"
        cands = {q for q in cands if age_ok(q, persons)}

        scored = sorted(((score_candidate(q, p, persons, clubs, careers, team_qids), q) for q in cands),
                        key=lambda x: -x[0][0])
        entry = {"name": names[0], "teams": sorted(p["teams"]), "competitions": sorted(p["competitions"]),
                 "n_candidates": len(scored), "source": source}
        if str(pid) in overrides:
            q, reason = override_value(overrides[str(pid)])
            entry.update(status="manuale" if q else "nessuna voce (verificato a mano)", qid=q,
                         method="revisione manuale", reason=reason)
            if q:  # le stesse prove dell'abbinamento automatico, per documentare la scelta
                s, ev = score_candidate(q, p, persons, clubs, careers, team_qids)
                entry.update(score=s, evidence=ev, confidence=confidence_of(ev))
        elif len(scored) == 1:
            (s, ev), q = scored[0]
            entry.update(status="abbinato", qid=q, method="unico", score=s, evidence=ev,
                         confidence=confidence_of(ev))
        elif (len(scored) > 1 and any(e.startswith("club") for e in scored[0][0][1])
              and scored[0][0][0] >= 2 and scored[0][0][0] > scored[1][0][0]):
            # piu' candidati: vince chi ha il club StatsBomb in carriera ed e' staccato dal secondo
            (s, ev), q = scored[0]
            entry.update(status="abbinato", qid=q, method="disambiguato", score=s, evidence=ev,
                         confidence=confidence_of(ev))
        else:
            entry.update(status="da rivedere" if scored else "non trovato", qid=None,
                         candidates=[{"qid": q, "label": persons[q]["label"], "score": s, "evidence": ev}
                                     for (s, ev), q in scored[:5]])
            review.append({"player_id": pid, **entry})
        links[pid] = entry
    return links, review


def override_value(v):
    """Una correzione manuale e' un QID, null, oppure {"qid": ..., "reason": ...}."""
    if isinstance(v, dict):
        return v.get("qid"), v.get("reason")
    return v, None


def confidence_of(evidence: list) -> str:
    if "club 2015/16" in evidence:
        return "confermato (club 2015/16)"
    if any(e.startswith("club") for e in evidence):
        return "probabile (club, date assenti o diverse)"
    return "non confermato dal club"


def _fold_keep_case(s: str) -> str:
    """Come fold() in 02_download_wikidata.py: toglie solo i diacritici, mantiene maiuscole e spazi."""
    return "".join(ch for ch in unicodedata.normalize("NFKD", s) if not unicodedata.combining(ch))


def match_coaches(coaches, coach_cands, overrides):
    links, review = {}, []
    for cid, c in coaches.items():
        entry = {"name": sorted(c["names"])[0], "teams": sorted(c["teams"]), "dob": c["dob"]}
        if str(cid) in overrides:
            q, reason = override_value(overrides[str(cid)])
            entry.update(status="manuale" if q else "nessuna voce (verificato a mano)", qid=q,
                         method="revisione manuale", reason=reason)
            links[cid] = entry
            continue
        if not c["dob"]:
            entry.update(status="non trovato", qid=None, reason="data di nascita assente in StatsBomb")
            review.append({"coach_id": cid, **entry})
            links[cid] = entry
            continue
        name_toks = set().union(*(tokens(n) for n in c["names"]))
        scored = sorted(((len(tokens(lbl) & name_toks), q, lbl)
                         for q, lbl in coach_cands.get(c["dob"], {}).items()), reverse=True)
        scored = [x for x in scored if x[0] > 0]
        if scored and (len(scored) == 1 or scored[0][0] > scored[1][0]):
            entry.update(status="abbinato", qid=scored[0][1], method="data di nascita + nome",
                         wikidata_label=scored[0][2], common_tokens=scored[0][0])
        else:
            entry.update(status="da rivedere" if scored else "non trovato", qid=None,
                         candidates=[{"qid": q, "label": l, "common_tokens": n} for n, q, l in scored[:5]])
            review.append({"coach_id": cid, **entry})
        links[cid] = entry
    return links, review


# ---------------------------------------------------------------------------
# Controlli di qualita' sui dati StatsBomb
# ---------------------------------------------------------------------------
def quality_checks(players, coaches):
    issues = {"nomi_con_spazi_ai_bordi": [], "stesso_giocatore_nomi_diversi": [],
              "allenatori_senza_data_di_nascita": [], "partite_con_zero_o_piu_allenatori": [],
              "correzioni_allenatori": []}
    for pid, p in players.items():
        for n in list(p["names"]) + list(p["nicknames"]):
            if n != n.strip():
                issues["nomi_con_spazi_ai_bordi"].append({"player_id": pid, "name": repr(n)})
        if len(p["names"]) > 1 or len(p["nicknames"]) > 1:
            issues["stesso_giocatore_nomi_diversi"].append(
                {"player_id": pid, "names": dict(p["names"]), "nicknames": dict(p["nicknames"])})
    for cid, c in coaches.items():
        if not c["dob"]:
            issues["allenatori_senza_data_di_nascita"].append({"coach_id": cid, "names": sorted(c["names"])})
        for n in c["names"]:
            if n != n.strip():
                issues["nomi_con_spazi_ai_bordi"].append({"coach_id": cid, "name": repr(n)})
    for (comp, season), label in COMPETITIONS.items():
        for m in json.loads((SB_DIR / "matches" / str(comp) / f"{season}.json").read_text(encoding="utf-8")):
            for side, nk in (("home_team", "home_team_name"), ("away_team", "away_team_name")):
                mg = []
                for x in m[side].get("managers") or []:
                    key = (m["match_id"], m[side][f"{side}_id"], x["id"])
                    if key in ALLENATORI_ERRATI:
                        issues["correzioni_allenatori"].append({
                            "match_id": key[0], "team_id": key[1], "coach_id": key[2],
                            "name": x["name"], "motivo": ALLENATORI_ERRATI[key]})
                    else:
                        mg.append(x)
                if len(mg) != 1:
                    issues["partite_con_zero_o_piu_allenatori"].append({
                        "match_id": m["match_id"], "date": m.get("match_date"), "team": m[side][nk],
                        "managers": [x["name"] for x in mg]})
    return issues


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------
def summarize(links, key_comp=True):
    out = {}
    groups = defaultdict(list)
    for e in links.values():
        if key_comp:
            for comp in e.get("competitions") or ["?"]:
                groups[comp].append(e)
        groups["totale"].append(e)
    for g, es in groups.items():
        st = Counter(e["status"] for e in es)
        meth = Counter(e.get("method") for e in es if e.get("qid"))
        conf = Counter(e.get("confidence") for e in es if e.get("confidence"))
        out[g] = {"totale": len(es), "abbinati": sum(1 for e in es if e.get("qid")),
                  "stati": dict(st), "metodi": dict(meth), "affidabilita": dict(conf)}
    return out


def write_markdown(rep, path):
    L = ["# Report abbinamento StatsBomb – Wikidata", ""]
    for who in ("giocatori", "allenatori"):
        L += [f"## {who.capitalize()}", "", "| Gruppo | Totale | Abbinati | % | Stati |", "|---|---|---|---|---|"]
        for g, s in rep["riepilogo"][who].items():
            pct = f"{100 * s['abbinati'] / s['totale']:.1f}%" if s["totale"] else "-"
            L.append(f"| {g} | {s['totale']} | {s['abbinati']} | {pct} | {s['stati']} |")
        L.append("")
    L += ["## Squadre StatsBomb → club Wikidata (votazione)", "",
          "| Squadra StatsBomb | Club Wikidata | Voti | Secondo classificato |", "|---|---|---|---|"]
    for t in rep["squadre"]:
        ru = ", ".join(f"{r['label']} ({r['votes']})" for r in t["runner_up"]) or "-"
        L.append(f"| {t['team']} | {t['club_label'] or '—'} ({t['club_qid'] or 'non trovato'}) | {t['votes']} | {ru} |")
    L.append("")
    s = rep["riepilogo"]["giocatori"]["totale"]
    L += [f"Metodi (giocatori abbinati): {s['metodi']}", "",
          f"Affidabilità: {s['affidabilita']}", "",
          "## Casi da rivedere a mano", ""]
    for r in rep["da_rivedere"]["giocatori"]:
        cands = "; ".join(f"{c['qid']} {c['label']} ({c['score']}: {', '.join(c['evidence']) or '-'})"
                          for c in r.get("candidates", [])) or "nessun candidato"
        L.append(f"- giocatore {r['player_id']} **{r['name']}** ({', '.join(r['teams'])}): {cands}")
    for r in rep["da_rivedere"]["allenatori"]:
        cands = "; ".join(f"{c['qid']} {c['label']}" for c in r.get("candidates", [])) or r.get("reason", "nessun candidato")
        L.append(f"- allenatore {r['coach_id']} **{r['name']}** ({', '.join(r['teams'])}): {cands}")
    L += ["", "## Problemi di qualità nei dati StatsBomb", ""]
    for k, v in rep["qualita_statsbomb"].items():
        L.append(f"### {k.replace('_', ' ')} ({len(v)})")
        L += [f"- {json.dumps(x, ensure_ascii=False, default=str)}" for x in v[:40]]
        if len(v) > 40:
            L.append(f"- … altri {len(v) - 40} nel report JSON")
        L.append("")
    path.write_text("\n".join(L), encoding="utf-8")


def main() -> int:
    if not (WD_DIR / "players_candidates").exists():
        print("Mancano i dati Wikidata: esegui prima import/02_download_wikidata.py")
        return 2
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    overrides = json.loads(OVERRIDES.read_text(encoding="utf-8")) if OVERRIDES.exists() else {}

    players, coaches = load_statsbomb()
    by_name, by_search, persons, clubs, careers, coach_cands = load_wikidata()
    print(f"StatsBomb: {len(players)} giocatori, {len(coaches)} allenatori")

    team_qids, team_table = resolve_teams(players, by_name, persons, clubs, careers)
    print(f"Squadre StatsBomb collegate a un club Wikidata: {len(team_qids)}/{len(team_table)}")
    p_links, p_review = match_players(players, by_name, by_search, persons, clubs, careers,
                                      team_qids, overrides.get("players", {}))
    c_links, c_review = match_coaches(coaches, coach_cands, overrides.get("coaches", {}))

    links = {
        "players": {str(k): {"qid": v["qid"], "status": v["status"], "method": v.get("method"),
                             "confidence": v.get("confidence")} for k, v in p_links.items()},
        "coaches": {str(k): {"qid": v["qid"], "status": v["status"], "method": v.get("method")}
                    for k, v in c_links.items()},
    }
    (OUT_DIR / "wikidata_links.json").write_text(json.dumps(links, indent=2, ensure_ascii=False), encoding="utf-8")

    rep = {
        "riepilogo": {"giocatori": summarize(p_links), "allenatori": summarize(c_links, key_comp=False)},
        "squadre": team_table,
        "da_rivedere": {"giocatori": p_review, "allenatori": c_review},
        "qualita_statsbomb": quality_checks(players, coaches),
        "dettaglio_giocatori": {str(k): v for k, v in p_links.items()},
    }
    (OUT_DIR / "report_wikidata_match.json").write_text(
        json.dumps(rep, indent=2, ensure_ascii=False, default=str), encoding="utf-8")
    write_markdown(rep, OUT_DIR / "report_wikidata_match.md")

    for who, s in rep["riepilogo"].items():
        t = s["totale"]
        print(f"{who}: {t['abbinati']}/{t['totale']} abbinati ({100 * t['abbinati'] / t['totale']:.1f}%) "
              f"- stati {t['stati']}")
    t = rep["riepilogo"]["giocatori"]["totale"]
    print(f"  metodi: {t['metodi']}  affidabilita': {t['affidabilita']}")
    for g, s in rep["riepilogo"]["giocatori"].items():
        if g != "totale":
            print(f"  {g}: {s['abbinati']}/{s['totale']}")
    print(f"Da rivedere a mano: {len(p_review)} giocatori, {len(c_review)} allenatori")
    print("Report: import/data/processed/report_wikidata_match.md")
    return 0


if __name__ == "__main__":
    sys.exit(main())
