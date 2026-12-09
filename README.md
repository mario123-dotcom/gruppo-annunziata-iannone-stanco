# SAI_Giovani_promesse – I giovani italiani dieci anni dopo

Guida per configurare l'ambiente ed eseguire tutti gli script, da zero e nell'ordine giusto. I comandi si lanciano da questa cartella, quella che contiene `import/`, `schema/`, `indexes/`, `crud/` e `queries/`.

## 1. Requisiti

- Linux, Python 3.10 o successivo.
- MongoDB 8.0 (i risultati consegnati sono stati prodotti con la 8.0.38) e `mongosh`.
- Circa 6 GB liberi: 2,3 GB di dati grezzi, 1,8 GB di dati trasformati, il resto per il database.

## 2. Configurazione (una volta sola)

**Ambiente Python.** Gli script 01–04 usano solo la libreria standard; dal 05 in poi serve `pymongo`.

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install pymongo
```

**MongoDB come replica set.** OP5 (`crud/01_carica_partita.py`) ricarica una partita in un'unica transazione, e MongoDB ammette le transazioni solo su un replica set. Basta un replica set con un solo nodo: in `/etc/mongod.conf` sostituire `#replication:` con

```yaml
replication:
  replSetName: dmsLocal
```

poi avviare il server e inizializzare il replica set:

```bash
sudo systemctl restart mongod
mongosh --quiet --eval 'rs.initiate({_id: "dmsLocal", members: [{_id: 0, host: "localhost:27017"}]})'
mongosh --quiet --eval 'db.hello().isWritablePrimary'    # deve stampare true
```

Tutti gli script si collegano a `mongodb://localhost:27017` e al database `dms_giovani`; si possono cambiare con `--uri` e `--db`.

## 3. Esecuzione

### 3.1 Dati grezzi (solo se mancano)

I dati grezzi sono in `import/data/raw/` e non vanno rigenerati. Se la cartella `import/data/raw/statsbomb/events/` è vuota, lo script 01 scarica solo i file mancanti, dallo stesso commit fissato nel manifest:

```bash
python3 import/01_download_statsbomb.py
```

Lo snapshot Wikidata è incluso: `import/02_download_wikidata.py --contact <email>` serve solo per acquisirne uno nuovo, e in quel caso i risultati possono cambiare.

### 3.2 Preprocessing

```bash
python3 import/03_match_wikidata.py    # abbinamento StatsBomb–Wikidata, report in import/data/processed/
python3 import/04_transform.py         # le sei collezioni in import/data/processed/mongo/*.jsonl
```

04 termina con un errore se trova ID duplicati (partite, eventi, coppie partita–giocatore); il dettaglio è in `import/data/processed/mongo/transform_report.json`.

### 3.3 Import, validazione, indici

```bash
python3 import/05_load_mongodb.py           # crea le collezioni con i validatori e importa
python3 schema/test_rifiutati.py            # inserimenti non validi e messaggi d'errore
python3 indexes/01_indici_con_explain.py    # explain prima/dopo ogni indice
```

05 **cancella e ricrea** le collezioni (tutte, salvo `--only`). Gli indici vanno misurati subito dopo l'import, prima dei CRUD, che modificano i dati.

### 3.4 CRUD

```bash
python3 crud/01_carica_partita.py      # OP5: ricarica atomica di una partita (richiede il replica set)
python3 crud/02_letture.py             # OP1, OP2, OP4: solo letture
python3 crud/03_correzioni_array.py    # $pull/$push su array annidati, delete con controllo dei riferimenti
python3 crud/04_upsert_giocatore.py    # OP6: upsert dei giocatori della partita
python3 crud/05_coerenza_nomi.py       # riallinea le copie di un nome
```

Per la simulazione di un giocatore nuovo in OP6 (cancella e ricrea un giocatore), meglio usare una copia del database: `python3 crud/04_upsert_giocatore.py --demo --db <copia>`.

### 3.5 Query e aggregation

```bash
python3 queries/01_query_e_aggregation.py    # Q1–Q4 e A1–A6
```

Tutti gli script si possono rilanciare: 05 riparte da zero, gli altri sono idempotenti.

## 4. Risultato atteso

Dopo l'esecuzione completa il database `dms_giovani` contiene:

| Collezione | Documenti |
|------------|----------:|
| `events` | 2.667.508 (4 eventi fuori dal campo rifiutati dal validatore) |
| `matches` | 760 |
| `appearances` | 30.428 |
| `players` | 1.335 |
| `teams` | 40 |
| `coaches` | 64 |

Dati 1,87 GB, 0,46 GB su disco.

## 5. Dove sono i risultati

| Cartella | Contenuto |
|----------|-----------|
| `import/` | script di download, abbinamento, trasformazione e import; `data/raw/` dati grezzi (mai modificati), `data/processed/` dati trasformati e report, `data/manual/` correzioni manuali dell'abbinamento con motivazione |
| `schema/` | validatori `$jsonSchema` (`validators.json`), documenti rifiutati all'import, test degli inserimenti rifiutati e suo output |
| `indexes/` | creazione degli indici con le misure |
| `explain/` | stats() completi dopo l'import e dopo gli indici, explain completi prima/dopo ogni indice, `riepilogo_indici.json` (mediane dei tempi e misure aggiuntive); explain delle query in `explain/queries/` |
| `crud/` | operazioni CRUD |
| `queries/` | query e pipeline, aree geografiche (`aree_italia.geojson`); risultati in `queries/risultati/` |
| `sample/` | campioni fino a 1000 documenti per collezione |

## 6. Fonti e licenze

- **StatsBomb Open Data** (https://github.com/statsbomb/open-data): uso secondo il contratto d'uso StatsBomb, con citazione della fonte e logo (`statsbomb-logo.png`, dal repository ufficiale). Commit `4b73468` fissato in `import/data/raw/statsbomb/manifest.json`; 760 partite, 1.523 file, 2,3 GB.
- **Wikidata** (https://www.wikidata.org): CC0. Endpoint SPARQL, acquisizione del 23/11/2026; le risposte sono salvate senza modifiche, con il testo di ogni query nel file `.rq` accanto (`import/data/raw/wikidata/`).
