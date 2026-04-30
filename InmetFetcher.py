import csv
import json
import math
import os
import signal
import sqlite3
from datetime import datetime

import pandas as pd
import undetected_chromedriver as uc
from selenium.common.exceptions import UnexpectedAlertPresentException
from selenium.webdriver.support.ui import WebDriverWait


REQUIRED_FIELDS = [
    "TEMP_AT", "UMID", "CHUVA", "PRESS_EST", "VENT_VEL", "VENT_DIR",
    "TEMP_MIN", "TEMP_MAX", "INSO", "NEBU",
]

FIELD_MAP_AUTO = {
    "TEMP_AT":   "TEM_INS",
    "UMID":      "UMD_INS",
    "CHUVA":     "CHUVA",
    "PRESS_EST": "PRE_INS",
    "VENT_VEL":  "VEN_VEL",
    "VENT_DIR":  "VEN_DIR",
}

FIELD_MAP_CONV = {
    "TEMP_AT":   "TEMP_HORA",
    "UMID":      "UMID_HORA",
    "CHUVA":     "CHUVA",
    "PRESS_EST": "PRESS_EST",
    "VENT_VEL":  "VENT_VEL",
    "VENT_DIR":  "VENT_DIR",
    "TEMP_MIN":  "TEMP_MIN",
    "TEMP_MAX":  "TEMP_MAX",
    "INSO":      "INSO_HORA",
    "NEBU":      "NEBU_HORA",
}

AUTO_COLS = [
    "TEM_INS", "UMD_INS", "CHUVA", "PRE_INS",
    "VEN_VEL", "VEN_DIR", "TEM_MIN", "TEM_MAX",
]
CONV_COLS = [
    "TEMP_HORA", "UMID_HORA", "CHUVA", "PRESS_EST",
    "VENT_VEL", "VENT_DIR", "TEMP_MIN", "TEMP_MAX",
    "INSO_HORA", "NEBU_HORA",
]


def _haversine(lat1, lon1, lat2, lon2):
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def _to_float(v):
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v) if not (isinstance(v, float) and math.isnan(v)) else None
    s = str(v).strip()
    if not s or s.lower() in ("none", "null", "nan"):
        return None
    s = s.replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return None


def _fmt_hr(hhmm):
    s = str(hhmm).zfill(4)
    return f"{s[:2]}:{s[2:]}"


class WeatherDB:
    def __init__(self, db_path):
        self.path = db_path
        self.conn = sqlite3.connect(db_path)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self._init_schema()

    def _init_schema(self):
        c = self.conn.cursor()
        c.execute(
            """
            CREATE TABLE IF NOT EXISTS readings_auto (
                station TEXT, dt_medicao TEXT, hr_medicao TEXT,
                TEM_INS REAL, UMD_INS REAL, CHUVA REAL, PRE_INS REAL,
                VEN_VEL REAL, VEN_DIR REAL, TEM_MIN REAL, TEM_MAX REAL,
                raw_json TEXT,
                PRIMARY KEY(station, dt_medicao, hr_medicao)
            )
            """
        )
        c.execute(
            """
            CREATE TABLE IF NOT EXISTS readings_conv (
                station TEXT, dt_medicao TEXT, hr_medicao TEXT,
                TEMP_HORA REAL, UMID_HORA REAL, CHUVA REAL, PRESS_EST REAL,
                VENT_VEL REAL, VENT_DIR REAL, TEMP_MIN REAL, TEMP_MAX REAL,
                INSO_HORA REAL, NEBU_HORA REAL,
                raw_json TEXT,
                PRIMARY KEY(station, dt_medicao, hr_medicao)
            )
            """
        )
        c.execute(
            """
            CREATE TABLE IF NOT EXISTS fetched_months (
                station TEXT, month_key TEXT, fetched_at TEXT,
                PRIMARY KEY(station, month_key)
            )
            """
        )
        c.execute("CREATE INDEX IF NOT EXISTS idx_auto_sd ON readings_auto(station, dt_medicao)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_conv_sd ON readings_conv(station, dt_medicao)")
        self.conn.commit()

    def has_month(self, station, month_key):
        cur = self.conn.execute(
            "SELECT 1 FROM fetched_months WHERE station=? AND month_key=?",
            (station, month_key),
        )
        return cur.fetchone() is not None

    def mark_month(self, station, month_key):
        self.conn.execute(
            "INSERT OR REPLACE INTO fetched_months(station, month_key, fetched_at) VALUES(?,?,?)",
            (station, month_key, datetime.utcnow().isoformat()),
        )
        self.conn.commit()

    def upsert_month(self, station, station_type, rows, month_key):
        if rows:
            if station_type == "AUTO":
                cols = AUTO_COLS
                table = "readings_auto"
            else:
                cols = CONV_COLS
                table = "readings_conv"
            placeholders = ",".join(["?"] * (3 + len(cols) + 1))
            colnames = "station, dt_medicao, hr_medicao, " + ", ".join(cols) + ", raw_json"
            sql = f"INSERT OR REPLACE INTO {table} ({colnames}) VALUES ({placeholders})"
            payload = []
            for r in rows:
                dt = str(r.get("DT_MEDICAO") or "")
                hr = str(r.get("HR_MEDICAO") or "").zfill(4)
                if not dt or not hr:
                    continue
                vals = [_to_float(r.get(c)) for c in cols]
                payload.append([station, dt, hr] + vals + [json.dumps(r, ensure_ascii=False)])
            if payload:
                self.conn.executemany(sql, payload)
        self.mark_month(station, month_key)

    def get_day(self, station, station_type, date_iso):
        table = "readings_auto" if station_type == "AUTO" else "readings_conv"
        cols = AUTO_COLS if station_type == "AUTO" else CONV_COLS
        select_cols = ["hr_medicao"] + cols
        sql = f"SELECT {', '.join(select_cols)} FROM {table} WHERE station=? AND dt_medicao=? ORDER BY hr_medicao"
        cur = self.conn.execute(sql, (station, date_iso))
        rows = cur.fetchall()
        if not rows:
            return pd.DataFrame(columns=select_cols)
        return pd.DataFrame(rows, columns=select_cols)

    def close(self):
        self.conn.close()


class StationCatalog:
    def __init__(self, stations):
        self.stations = stations

    @classmethod
    def load(cls, conv_file="CatalogoEstacoesConvecionais.csv", aut_file="CatalogoEstacoesAutomaticas.csv"):
        stations = []

        def _process(path, s_type):
            if not os.path.exists(path):
                print(f"Aviso: {path} não encontrado.")
                return
            with open(path, "r", encoding="utf-8") as f:
                reader = csv.DictReader(f, delimiter=";")
                for row in reader:
                    if row.get("CD_SITUACAO") != "Operante":
                        continue
                    try:
                        start_dt = datetime.strptime(row["DT_INICIO_OPERACAO"], "%d/%m/%Y")
                        stations.append({
                            "id": row["CD_ESTACAO"],
                            "lat": float(row["VL_LATITUDE"].replace(",", ".")),
                            "lon": float(row["VL_LONGITUDE"].replace(",", ".")),
                            "start_date": start_dt,
                            "type": s_type,
                        })
                    except (ValueError, KeyError):
                        continue

        _process(conv_file, "CONV")
        _process(aut_file, "AUTO")
        return cls(stations)

    def find_by_id(self, station_id):
        for s in self.stations:
            if s["id"] == station_id:
                return s
        return None

    def rank_by_distance(self, lat, lon, target_date_str):
        target_dt = datetime.strptime(target_date_str, "%d/%m/%Y")
        eligible = []
        for s in self.stations:
            if target_dt < s["start_date"]:
                continue
            d = _haversine(lat, lon, s["lat"], s["lon"])
            eligible.append((d, s))
        eligible.sort(key=lambda x: x[0])
        return [s for _, s in eligible]


PAGE_URL = "https://tempo.inmet.gov.br/TabelaEstacoes/A001"
RELOAD_EVERY = 50  # reload the page every N successful fetches to avoid grecaptcha/JS-heap stalls


class InmetClient:
    def __init__(self, headless=True, chrome_version=147, reload_every=RELOAD_EVERY):
        self.headless = headless
        self.chrome_version = chrome_version
        self.reload_every = reload_every
        self._fetch_count = 0
        self.driver = None
        self.wait = None
        self._start_driver()

    def _build_options(self):
        opts = uc.ChromeOptions()
        if self.headless:
            opts.add_argument("--headless=new")
        opts.add_argument("--no-sandbox")
        opts.add_argument("--disable-dev-shm-usage")
        opts.set_capability("unhandledPromptBehavior", "dismiss")
        ua = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/147.0.0.0 Safari/537.36"
        opts.add_argument(f"user-agent={ua}")
        return opts

    def _start_driver(self):
        self.driver = uc.Chrome(options=self._build_options(), version_main=self.chrome_version)
        self.wait = WebDriverWait(self.driver, 25)
        self.driver.set_script_timeout(60)
        self._fetch_count = 0
        self._load_page()

    def _kill_driver(self):
        # The chromedriver process may itself be hung; driver.quit() blocks on
        # an HTTP call to it. Kill the OS process directly, then best-effort quit().
        d = self.driver
        if d is None:
            return
        try:
            service = getattr(d, "service", None)
            proc = getattr(service, "process", None) if service else None
            if proc is not None and proc.poll() is None:
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
        except Exception:
            pass

        try:
            browser_pid = getattr(d, "browser_pid", None)
            if browser_pid:
                try:
                    os.kill(browser_pid, signal.SIGKILL)
                except Exception:
                    pass
        except Exception:
            pass

        try:
            d.quit()
        except Exception:
            pass

        self.driver = None
        self.wait = None

    def _restart_driver(self):
        print(" [!] Reiniciando Chrome (driver hung)...")
        self._kill_driver()
        self._start_driver()
        print(" [+] Chrome reiniciado com sucesso.")

    def _load_page(self):
        self.driver.get(PAGE_URL)
        try:
            self.driver.switch_to.alert.dismiss()
        except Exception:
            pass
        self.wait.until(
            lambda d: d.execute_script(
                "return typeof grecaptcha !== 'undefined' && typeof grecaptcha.execute !== 'undefined'"
            )
        )

    def _reload(self):
        try:
            self._load_page()
            self._fetch_count = 0
        except Exception as e:
            print(f" [!] Falha ao recarregar página INMET: {e} — reiniciando driver.")
            self._restart_driver()

    def fetch(self, station_id, start_date, end_date):
        if self.reload_every and self._fetch_count >= self.reload_every:
            self._reload()

        script = """
        const callback = arguments[arguments.length - 1];
        const station = arguments[2];
        const d_ini = arguments[0];
        const d_fim = arguments[1];

        const randStr = (len) => {
            const chars = "abcdefghijklmnopqrstuvwxyz0123456789";
            return Array.from({length: len}, () => chars.charAt(Math.floor(Math.random() * chars.length))).join('');
        };

        const rawVro = randStr(50);
        const vro = btoa(rawVro);
        const decvro = btoa(randStr(50)).slice(0,-1);
        const generatedSeed = rawVro + '&' + decvro + vro;

        grecaptcha.ready(function() {
            grecaptcha.execute('6LdqhOkjAAAAAHqjdF9WSjtatHC0bEohqmvrADrL', {action: 'create_comment'})
            .then(function(token) {
                fetch("https://apitempo.inmet.gov.br/estacao/front/", {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify({
                        data_inicio: d_ini, data_fim: d_fim,
                        estacao: station, seed: generatedSeed, gcap: token
                    })
                })
                .then(r => r.json())
                .then(data => callback(data))
                .catch(e => callback({error: e.message}));
            });
        });
        """

        max_attempts = 3
        last_err = None
        for attempt in range(max_attempts):
            try:
                self.wait.until(
                    lambda d: d.execute_script(
                        "return typeof grecaptcha !== 'undefined' && typeof grecaptcha.execute !== 'undefined'"
                    )
                )
                result = self.driver.execute_async_script(script, start_date, end_date, station_id)
                self._fetch_count += 1
                break
            except UnexpectedAlertPresentException:
                try:
                    self.driver.switch_to.alert.dismiss()
                except Exception:
                    pass
                return []
            except Exception as e:
                last_err = e
                print(f" [!] Erro no Fetcher (tentativa {attempt + 1}/{max_attempts}): {e}")
                # Driver is likely hung — full restart, not just a page reload.
                self._restart_driver()
        else:
            print(f" [!] Erro no Fetcher após {max_attempts} tentativas: {last_err}")
            return []

        if result is None:
            return []
        if isinstance(result, dict):
            if "error" in result:
                print(f" [!] API erro: {result.get('error')}")
                return []
            if all(str(k).isdigit() for k in result.keys()):
                return list(result.values())
            return []
        if isinstance(result, list):
            return result
        return []

    def quit(self):
        self._kill_driver()


def _month_bounds(date_ddmmyyyy):
    dt = datetime.strptime(date_ddmmyyyy, "%d/%m/%Y")
    start = dt.replace(day=1)
    if dt.month == 12:
        next_month = dt.replace(year=dt.year + 1, month=1, day=1)
    else:
        next_month = dt.replace(month=dt.month + 1, day=1)
    end_day = (next_month - pd.Timedelta(days=1)).day
    end = dt.replace(day=end_day)
    # INMET API expects ISO dates (YYYY-MM-DD)
    return start.strftime("%Y-%m-%d"), end.strftime("%Y-%m-%d"), dt.strftime("%Y-%m")


class InmetFetcher:
    def __init__(self, headless=True, db_path="inmet_cache.db", lazy_client=True, verbose=False, chrome_version=147):
        self.verbose = verbose
        self._log(f"init: db_path={db_path} headless={headless} lazy_client={lazy_client} chrome_version={chrome_version}")
        self.db = WeatherDB(db_path)
        self._log("WeatherDB ready")
        self.catalog = StationCatalog.load()
        self._log(f"StationCatalog loaded ({len(self.catalog.stations)} stations)")
        self._headless = headless
        self._chrome_version = chrome_version
        self._client = None
        if not lazy_client:
            self._ensure_client()

    def _log(self, msg):
        if self.verbose:
            print(f"[InmetFetcher] {msg}", flush=True)

    def _ensure_client(self):
        if self._client is None:
            self._log("starting InmetClient (Chrome) ...")
            self._client = InmetClient(headless=self._headless, chrome_version=self._chrome_version)
            self._log("InmetClient ready")
        return self._client

    def close(self):
        if self._client is not None:
            self._client.quit()
            self._client = None
        self.db.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()

    def _ensure_month(self, station, station_type, month_key, start_dd, end_dd):
        if self.db.has_month(station, month_key):
            self._log(f"cache hit: {station} {month_key}")
            return
        self._log(f"cache miss: fetching {station} {month_key} ({start_dd} -> {end_dd})")
        client = self._ensure_client()
        t0 = datetime.utcnow()
        try:
            rows = client.fetch(station, start_dd, end_dd)
        except Exception as e:
            self._log(f"fetch failed for {station} {month_key}: {e}")
            raise
        dt = (datetime.utcnow() - t0).total_seconds()
        self._log(f"fetched {len(rows)} rows for {station} {month_key} in {dt:.1f}s")
        self.db.upsert_month(station, station_type, rows, month_key)
        self._log(f"persisted {station} {month_key}")

    def _fill_from_station(self, station, date_iso, date_dd, target_hhmm, result, sources):
        s_type = station["type"]
        df = self.db.get_day(station["id"], s_type, date_iso)
        if df.empty:
            return
        df = df.copy()
        df["hr_int"] = df["hr_medicao"].astype(str).str.zfill(4).astype(int)
        target_int = int(target_hhmm)
        df["dist"] = (df["hr_int"] - target_int).abs()
        field_map = FIELD_MAP_AUTO if s_type == "AUTO" else FIELD_MAP_CONV

        for f in REQUIRED_FIELDS:
            if result.get(f) is not None:
                continue

            if s_type == "AUTO" and f in ("TEMP_MIN", "TEMP_MAX"):
                series = pd.to_numeric(df["TEM_INS"], errors="coerce").dropna()
                if series.empty:
                    continue
                val = series.min() if f == "TEMP_MIN" else series.max()
                # provenance: cite the row whose TEM_INS equals the extreme
                idx = series.idxmin() if f == "TEMP_MIN" else series.idxmax()
                hr_used = str(df.loc[idx, "hr_medicao"]).zfill(4)
                result[f] = str(val)
                sources[f] = {
                    "fieldName": f,
                    "station": station["id"],
                    "date": date_dd,
                    "time": _fmt_hr(hr_used),
                    "usedField": "TEM_INS",
                }
                continue

            col = field_map.get(f)
            if col is None or col not in df.columns:
                continue

            if f == "CHUVA":
                # Row at target hour with null CHUVA means "no rain" — but only
                # if the row has at least some real data. A fully-null row is a
                # placeholder for a no-data day, not a zero-rain reading.
                at_target = df[df["hr_int"] == target_int]
                data_cols = AUTO_COLS if s_type == "AUTO" else CONV_COLS
                if not at_target.empty:
                    row = at_target.iloc[0]
                    row_has_data = any(
                        _to_float(row[c]) is not None for c in data_cols if c in df.columns
                    )
                    if row_has_data:
                        raw_f = _to_float(row[col])
                        val = "0" if raw_f is None else str(raw_f)
                        result[f] = val
                        sources[f] = {
                            "fieldName": f,
                            "station": station["id"],
                            "date": date_dd,
                            "time": _fmt_hr(row["hr_medicao"]),
                            "usedField": col,
                        }
                        continue
                # else fall through to nearest-with-value logic

            valid = df[df[col].notnull()]
            valid = valid[pd.to_numeric(valid[col], errors="coerce").notnull()]
            if valid.empty:
                continue
            chosen = valid.sort_values(by="dist").iloc[0]
            result[f] = str(_to_float(chosen[col]))
            sources[f] = {
                "fieldName": f,
                "station": station["id"],
                "date": date_dd,
                "time": _fmt_hr(chosen["hr_medicao"]),
                "usedField": col,
            }

    def get_weather(self, lat, lon, date_ddmmyyyy, time_hhmm):
        date_iso = datetime.strptime(date_ddmmyyyy, "%d/%m/%Y").strftime("%Y-%m-%d")
        target_hhmm = time_hhmm.replace(":", "").zfill(4)
        start_dd, end_dd, month_key = _month_bounds(date_ddmmyyyy)

        ranked = self.catalog.rank_by_distance(lat, lon, date_ddmmyyyy)
        if not ranked:
            raise RuntimeError(f"No eligible stations for date {date_ddmmyyyy}")
        self._log(f"get_weather lat={lat} lon={lon} date={date_ddmmyyyy} time={time_hhmm} -> {len(ranked)} eligible stations; nearest={ranked[0]['id']}")

        result = {f: None for f in REQUIRED_FIELDS}
        sources = {}

        for idx, station in enumerate(ranked):
            self._log(f"station #{idx} {station['id']} ({station['type']}) — missing fields: {[f for f in REQUIRED_FIELDS if result[f] is None]}")
            self._ensure_month(station["id"], station["type"], month_key, start_dd, end_dd)
            self._fill_from_station(station, date_iso, date_ddmmyyyy, target_hhmm, result, sources)
            filled_now = [f for f in REQUIRED_FIELDS if result[f] is not None]
            self._log(f"after {station['id']}: filled={len(filled_now)}/{len(REQUIRED_FIELDS)}")
            if all(result[f] is not None for f in REQUIRED_FIELDS):
                break

        missing = [f for f in REQUIRED_FIELDS if result[f] is None]
        if missing:
            raise RuntimeError(
                f"Could not fill fields {missing} for ({lat}, {lon}) at {date_ddmmyyyy} {time_hhmm}"
            )

        result["SOURCE"] = [sources[f] for f in REQUIRED_FIELDS]
        return result


def _run_tests():
    fetcher = InmetFetcher(headless=True, verbose=True)
    try:
        cases = [
            ("83781", "07/04/2020", "18:00", "no data at all"),
            ("83781", "19/03/2020", "18:00", "full data"),
            ("83781", "16/03/2021", "18:00", "missing TEMP_MIN + INSO"),
            ("A704",  "02/07/2002", "20:00", "missing INSO + NEBU"),
            ("A401",  "02/08/2002", "20:00", "missing VENT_VEL"),
        ]
        for station_id, date_dd, time_hhmm, note in cases:
            station = fetcher.catalog.find_by_id(station_id)
            if station is None:
                print(f"[!] Station {station_id} not in catalog — skipping")
                continue
            print(f"\n=== {station_id} @ {date_dd} {time_hhmm} ({note}) ===")
            try:
                out = fetcher.get_weather(station["lat"], station["lon"], date_dd, time_hhmm)
            except Exception as e:
                print(f"[FAIL] {e}")
                continue
            for f in REQUIRED_FIELDS:
                src = next((s for s in out["SOURCE"] if s["fieldName"] == f), None)
                src_str = f"{src['station']} @ {src['time']} ({src['usedField']})" if src else "?"
                print(f"  {f:<10} = {out[f]:<10}  <- {src_str}")
    finally:
        fetcher.close()


if __name__ == "__main__":
    _run_tests()
