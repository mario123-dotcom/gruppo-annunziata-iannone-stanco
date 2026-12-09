#!/usr/bin/env python3
"""
Scarica i dati grezzi di StatsBomb Open Data: Serie A e Premier League 2015/16
(competition 12 e 2, season 27).

Dal repository GitHub statsbomb/open-data, a un commit fissato: competitions.json, le partite
di ogni campionato, eventi e formazioni di ogni partita (dati 360 se esistono). I file sono
salvati senza modifiche in import/data/raw/statsbomb/; manifest.json registra commit, file,
dimensioni e SHA-256. Il commit del primo avvio viene riusato (--commit <sha> per cambiarlo).

Uso:
  python3 import/01_download_statsbomb.py              # tutto il perimetro
  python3 import/01_download_statsbomb.py --limit 5    # prova: 5 partite per campionato
  python3 import/01_download_statsbomb.py --workers 4  # meno download in parallelo
"""

import argparse
import hashlib
import json
import sys
import time
import urllib.error
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

# ---------------------------------------------------------------------------
# Configurazione
# ---------------------------------------------------------------------------
REPO = "statsbomb/open-data"
BRANCH = "master"
COMPETITIONS = [
    # (competition_id, season_id, etichetta)
    (12, 27, "Serie A 2015/2016"),
    (2, 27, "Premier League 2015/2016"),
]
USER_AGENT = "DMS-UNISA-progetto/1.0 (download dati StatsBomb Open Data)"
RETRIES = 5
TIMEOUT = 60  # secondi

PROJECT_ROOT = Path(__file__).resolve().parent.parent
RAW_DIR = PROJECT_ROOT / "import" / "data" / "raw" / "statsbomb"
MANIFEST = RAW_DIR / "manifest.json"


# ---------------------------------------------------------------------------
# Rete
# ---------------------------------------------------------------------------
def http_get(url: str) -> bytes | None:
    """GET con nuovi tentativi. Restituisce None se il file non esiste (404)."""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    for attempt in range(1, RETRIES + 1):
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
                return resp.read()
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            if attempt == RETRIES:
                raise
            wait = 2 ** attempt
            print(f"  HTTP {e.code} su {url}, nuovo tentativo tra {wait}s", file=sys.stderr)
            time.sleep(wait)
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            if attempt == RETRIES:
                raise
            wait = 2 ** attempt
            print(f"  errore di rete ({e}) su {url}, nuovo tentativo tra {wait}s", file=sys.stderr)
            time.sleep(wait)
    return None


def resolve_commit() -> str:
    """Legge lo SHA del commit corrente del branch dall'API GitHub."""
    url = f"https://api.github.com/repos/{REPO}/commits/{BRANCH}"
    data = http_get(url)
    if data is None:
        raise RuntimeError("Impossibile leggere il commit corrente da GitHub")
    return json.loads(data)["sha"]


def raw_url(commit: str, rel_path: str) -> str:
    return f"https://raw.githubusercontent.com/{REPO}/{commit}/data/{rel_path}"


# ---------------------------------------------------------------------------
# File
# ---------------------------------------------------------------------------
def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def is_valid_json(path: Path) -> bool:
    try:
        with open(path, "rb") as f:
            json.load(f)
        return True
    except (OSError, ValueError):
        return False


def fetch(commit: str, rel_path: str, optional: bool = False) -> dict | None:
    """Scarica data/<rel_path> se non e' gia' presente e valido.

    Restituisce la voce del manifest, oppure None se il file e' opzionale e non esiste.
    """
    dest = RAW_DIR / rel_path
    status = "presente"
    if not (dest.exists() and is_valid_json(dest)):
        content = http_get(raw_url(commit, rel_path))
        if content is None:
            if optional:
                return None
            raise RuntimeError(f"File mancante nel repository: {rel_path}")
        json.loads(content)  # verifica che sia JSON valido prima di salvarlo
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_suffix(dest.suffix + ".part")
        tmp.write_bytes(content)
        tmp.replace(dest)  # scrittura atomica: nessun file a meta' se lo script si interrompe
        status = "scaricato"
    return {
        "path": rel_path,
        "bytes": dest.stat().st_size,
        "sha256": sha256_of(dest),
        "status": status,
    }


# ---------------------------------------------------------------------------
# Controlli di completezza
# ---------------------------------------------------------------------------
def check_completeness(label: str, matches: list) -> dict:
    """Conta partite e partite per squadra: un campionato a 20 squadre completo ha 380 gare."""
    per_team = Counter()
    for m in matches:
        per_team[m["home_team"]["home_team_name"]] += 1
        per_team[m["away_team"]["away_team_name"]] += 1
    report = {
        "competition": label,
        "matches": len(matches),
        "teams": len(per_team),
        "min_matches_per_team": min(per_team.values()) if per_team else 0,
        "max_matches_per_team": max(per_team.values()) if per_team else 0,
    }
    complete = report["teams"] == 20 and report["matches"] == 380
    print(f"  {label}: {report['matches']} partite, {report['teams']} squadre, "
          f"{report['min_matches_per_team']}-{report['max_matches_per_team']} partite per squadra"
          f" -> {'COMPLETO' if complete else 'ATTENZIONE: non completo'}")
    return report


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--commit", help="SHA del commit da usare (default: quello del manifest o master)")
    ap.add_argument("--limit", type=int, default=0, help="solo le prime N partite per campionato (prova)")
    ap.add_argument("--workers", type=int, default=8, help="download in parallelo (default 8)")
    args = ap.parse_args()

    RAW_DIR.mkdir(parents=True, exist_ok=True)

    # 1. Commit da usare
    previous = json.loads(MANIFEST.read_text(encoding="utf-8")) if MANIFEST.exists() else {}
    commit = args.commit or previous.get("commit") or resolve_commit()
    print(f"Repository {REPO} al commit {commit}")

    entries = []

    # 2. Competizioni e partite
    entries.append(fetch(commit, "competitions.json"))
    match_ids = []
    completeness = []
    for comp_id, season_id, label in COMPETITIONS:
        rel = f"matches/{comp_id}/{season_id}.json"
        entries.append(fetch(commit, rel))
        matches = json.loads((RAW_DIR / rel).read_text(encoding="utf-8"))
        completeness.append(check_completeness(label, matches))
        ids = sorted(m["match_id"] for m in matches)
        if args.limit:
            ids = ids[: args.limit]
        match_ids.extend(ids)

    # 3. Eventi, formazioni e (se presenti) dati 360 di ogni partita
    jobs = []
    for mid in match_ids:
        jobs.append((f"events/{mid}.json", False))
        jobs.append((f"lineups/{mid}.json", False))
        jobs.append((f"three-sixty/{mid}.json", True))

    print(f"Download di {len(match_ids)} partite ({len(jobs)} file da controllare) "
          f"con {args.workers} download in parallelo...")
    started = time.time()
    done = 0
    errors = []
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = {pool.submit(fetch, commit, rel, opt): rel for rel, opt in jobs}
        for fut in as_completed(futures):
            rel = futures[fut]
            try:
                entry = fut.result()
                if entry is not None:
                    entries.append(entry)
            except Exception as e:  # errore registrato, si prosegue
                errors.append({"path": rel, "error": str(e)})
            done += 1
            if done % 100 == 0 or done == len(jobs):
                print(f"  {done}/{len(jobs)} file controllati ({time.time() - started:.0f}s)")

    # 4. Manifest
    entries.sort(key=lambda e: e["path"])
    total_bytes = sum(e["bytes"] for e in entries)
    manifest = {
        "source": f"https://github.com/{REPO}",
        "license_note": "StatsBomb Public Data User Agreement: citare StatsBomb come fonte e usarne il logo.",
        "commit": commit,
        "acquired_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "first_acquired_at": previous.get("first_acquired_at")
        or datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "competitions": [{"competition_id": c, "season_id": s, "label": l} for c, s, l in COMPETITIONS],
        "limit_per_competition": args.limit or None,
        "completeness": completeness,
        "n_matches": len(match_ids),
        "n_files": len(entries),
        "total_bytes": total_bytes,
        "errors": errors,
        "files": entries,
    }
    MANIFEST.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")

    n_new = sum(1 for e in entries if e["status"] == "scaricato")
    n_360 = sum(1 for e in entries if e["path"].startswith("three-sixty/"))
    print(f"\nFatto: {len(entries)} file ({n_new} nuovi), {total_bytes / 1e9:.2f} GB, "
          f"{n_360} file 360, {len(errors)} errori.")
    print(f"Manifest: {MANIFEST.relative_to(PROJECT_ROOT)}")
    if errors:
        print("Rilancia lo script per riprovare i file in errore (quelli gia' scaricati vengono saltati).")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
