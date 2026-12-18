#!/usr/bin/env python3
"""Servidor local para probar Oracle → Parquet desde el navegador."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import json
from io import BytesIO
import hashlib
import ipaddress
import mimetypes
import os
import re
import secrets
import sqlite3
import shutil
import ssl
import subprocess
import sys
import threading
import time
import uuid
from urllib.parse import parse_qs, unquote, urlsplit

import oracledb

# Expresiones del acuerdo de salida con el exportador Zig (ver export_protocol.py).
sys.path.insert(0, str(Path(__file__).resolve().parent))
from export_protocol import EXPORT_RE, PROGRESS_RE, VERIFY_RE  # noqa: E402
import homologacion_web  # noqa: E402  (validación SGH – CUDIM; no usa Oracle)
from item_rules import DONATION_RULE, is_donation  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "web"
PROBE = ROOT / "scripts" / "oracle-read-probe.sh"
ITEM_EXPORT_ROOT = ROOT / "output" / "items-exports"
ITEM_REVIEW_DB = ROOT / "output" / "items-review" / "review.sqlite3"
ITEM_PRIMARY_KEY_FIELDS = ("TIPO", "SBS_SCC_CODIGO", "SBS_CODIGO", "CODIGO")
LOCAL_HOST = "127.0.0.1"
PORT = 8765
LAN_MIN_PREFIX = 16
# WEB_LAN_CIDR=privadas acepta cualquier equipo con dirección privada (RFC 1918),
# sea cual sea su subred; las direcciones públicas siguen fuera.
LAN_ALL_PRIVATE = "privadas"
PRIVATE_NETWORKS = tuple(ipaddress.ip_network(cidr) for cidr in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
LAN_BIND_RETRY_SECONDS = 30
REQUEST_TIMEOUT_SECONDS = 30
MAX_CONNECTIONS = 64
LOGIN_BODY_LIMIT = 4096
LOGIN_WINDOW_SECONDS = 15 * 60
LOGIN_MAX_FAILURES_PER_USER = 5
LOGIN_MAX_FAILURES_PER_IP = 20
MAX_OUTPUT = 8192
# Solo se comparan los artículos con algún movimiento desde el 1 de enero de
# hace ACTIVITY_YEARS años (en 2026, desde el 1/1/2023). Los demás no entran en
# la comparación y quedan en el listado de artículos inactivos. El mismo corte
# marca "sin movimiento reciente" en el reporte de candidatos a bloqueo: lo que
# se movió después del corte está en uso y no se sugiere bloquear.
ACTIVITY_YEARS = 3
# Los artículos de donación (item_rules.is_donation) tampoco se comparan, tengan o
# no movimientos: se separan antes de mirar la actividad.
EXCLUSION_REASONS = {"never": "Sin movimientos", "stale": "Sin movimientos desde antes del corte",
                     "donation": "Artículo de donación"}
TRANSACTION_QUERY_TIMEOUT_MS = 5 * 60 * 1000
IDENTIFIER = re.compile(r"^[A-Za-z][A-Za-z0-9_$#]{0,29}$")


def load_local_env():
    env_file = ROOT / ".env"
    if not env_file.is_file():
        return
    for line in env_file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.removeprefix("export ").strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        os.environ.setdefault(key, value)


load_local_env()


def log_event(message):
    print(time.strftime("%Y-%m-%d %H:%M:%S ") + message, file=sys.stderr, flush=True)


def load_lan_config():
    """Devuelve la configuración LAN o None. La LAN solo se habilita de forma
    explícita y con TLS, salvo que WEB_LAN_INSECURE_HTTP=1 pida HTTP sin cifrar;
    un valor inválido nunca impide el acceso local."""
    host = os.environ.get("WEB_LAN_HOST", "").strip()
    if not host:
        return None
    cidr = os.environ.get("WEB_LAN_CIDR", "").strip()
    cert = os.environ.get("WEB_TLS_CERT", "").strip()
    key = os.environ.get("WEB_TLS_KEY", "").strip()
    insecure_http = os.environ.get("WEB_LAN_INSECURE_HTTP", "").strip() == "1"
    try:
        if not cidr:
            raise ValueError("falta WEB_LAN_CIDR")
        address = ipaddress.ip_address(host)
        if cidr.casefold() == LAN_ALL_PRIVATE:
            networks = PRIVATE_NETWORKS
        else:
            network = ipaddress.ip_network(cidr, strict=False)
            if network.version != 4:
                raise ValueError("WEB_LAN_HOST y WEB_LAN_CIDR deben ser IPv4")
            if not network.is_private or network.prefixlen < LAN_MIN_PREFIX:
                raise ValueError(f"WEB_LAN_CIDR debe ser una red privada /{LAN_MIN_PREFIX} o más estrecha, o «{LAN_ALL_PRIVATE}»")
            networks = (network,)
        if address.version != 4:
            raise ValueError("WEB_LAN_HOST y WEB_LAN_CIDR deben ser IPv4")
        if not any(address in network for network in networks):
            raise ValueError("WEB_LAN_HOST debe pertenecer a WEB_LAN_CIDR")
        if insecure_http:
            if cert or key:
                raise ValueError("WEB_LAN_INSECURE_HTTP=1 no admite WEB_TLS_CERT ni WEB_TLS_KEY")
            context = None
        else:
            if not cert or not key:
                raise ValueError("faltan WEB_TLS_CERT y WEB_TLS_KEY; la LAN se sirve con TLS "
                                 "salvo WEB_LAN_INSECURE_HTTP=1")
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.minimum_version = ssl.TLSVersion.TLSv1_2
            # Las rutas relativas se resuelven desde la raíz del proyecto.
            context.load_cert_chain(ROOT / cert, ROOT / key)
    except (ValueError, OSError) as error:
        log_event(f"Acceso LAN deshabilitado: {error}")
        return None
    return {"host": str(address), "networks": networks, "tls": context,
            "scheme": "https" if context else "http"}


LAN = load_lan_config()
login_failures = {}
login_failures_lock = threading.Lock()


def login_blocked(client_ip, username):
    """True si la IP o el usuario superaron los intentos fallidos recientes."""
    cutoff = time.time() - LOGIN_WINDOW_SECONDS
    with login_failures_lock:
        for key in list(login_failures):
            login_failures[key] = [moment for moment in login_failures[key] if moment > cutoff]
            if not login_failures[key]:
                del login_failures[key]
        return (len(login_failures.get(("ip", client_ip), ())) >= LOGIN_MAX_FAILURES_PER_IP
                or len(login_failures.get(("user", username), ())) >= LOGIN_MAX_FAILURES_PER_USER)


def record_login_failure(client_ip, username):
    now = time.time()
    with login_failures_lock:
        login_failures.setdefault(("ip", client_ip), []).append(now)
        login_failures.setdefault(("user", username), []).append(now)


oracledb.init_oracle_client(lib_dir=os.environ.get("ORACLE_CLIENT_LIB_DIR", "/usr/lib/oracle/19.10/client64/lib"))
items_jobs_lock = threading.Lock()
items_compare_jobs = {}
items_compare_running = False
items_review_lock = threading.Lock()
transactions_snapshot_lock = threading.Lock()
# Quién está trabajando en qué grupo. Solo en memoria: es un aviso, no un
# bloqueo, y se pierde al reiniciar sin consecuencias.
group_presence = {}
group_presence_lock = threading.Lock()
# Nombres de SIS.SECCIONES y SIS.SUBSECCIONES: cambian muy poco, se guardan un rato.
section_names_cache = {"loaded_at": 0.0, "sections": {}, "subsections": {}}
section_names_lock = threading.Lock()
SECTION_NAMES_TTL_SECONDS = 30 * 60
PRESENCE_TTL_SECONDS = 90
request_context = threading.local()
sessions = {}
sessions_lock = threading.Lock()
SESSION_TTL = 8 * 60 * 60
COMPARISON_RUNNER_USER = os.environ.get("ITEMS_COMPARE_RUNNER_USER", "christian_ruiz").strip().casefold()


def init_review_db():
    ITEM_REVIEW_DB.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(ITEM_REVIEW_DB) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS item_decisions (
            pair_id TEXT PRIMARY KEY, decision TEXT NOT NULL, keep_side TEXT,
            canonical_pk TEXT, saved_by TEXT NOT NULL, saved_at TEXT NOT NULL
        )""")
        db.execute("""CREATE TABLE IF NOT EXISTS comparison_runs (
            id TEXT PRIMARY KEY, tipo TEXT NOT NULL, threshold INTEGER NOT NULL,
            auto_same_threshold INTEGER NOT NULL DEFAULT 94,
            state TEXT NOT NULL, created_by TEXT NOT NULL, created_at TEXT NOT NULL,
            completed_at TEXT, rows_processed INTEGER NOT NULL DEFAULT 0,
            candidate_count INTEGER NOT NULL DEFAULT 0, retained_count INTEGER NOT NULL DEFAULT 0,
            error TEXT, deleted_by TEXT, deleted_at TEXT
        )""")
        db.execute("""CREATE TABLE IF NOT EXISTS comparison_candidates (
            run_id TEXT NOT NULL, ordinal INTEGER NOT NULL, pair_id TEXT NOT NULL,
            score REAL NOT NULL, item_a TEXT NOT NULL, item_b TEXT NOT NULL,
            PRIMARY KEY(run_id, ordinal), UNIQUE(run_id, pair_id)
        )""")
        db.execute("""CREATE TABLE IF NOT EXISTS item_decision_audit (
            id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL,
            pair_id TEXT NOT NULL, decision TEXT NOT NULL, keep_side TEXT,
            canonical_pk TEXT, modified_by TEXT NOT NULL, modified_at TEXT NOT NULL
        )""")
        run_columns = {row[1] for row in db.execute("PRAGMA table_info(comparison_runs)")}
        if "deleted_by" not in run_columns:
            db.execute("ALTER TABLE comparison_runs ADD COLUMN deleted_by TEXT")
        if "deleted_at" not in run_columns:
            db.execute("ALTER TABLE comparison_runs ADD COLUMN deleted_at TEXT")
        if "auto_same_threshold" not in run_columns:
            db.execute("ALTER TABLE comparison_runs ADD COLUMN auto_same_threshold INTEGER NOT NULL DEFAULT 94")
        for column in ("transactions_checked_at", "transactions_checked_by", "transactions_scope", "activity_cutoff"):
            if column not in run_columns:
                db.execute(f"ALTER TABLE comparison_runs ADD COLUMN {column} TEXT")
        for column in ("compared_count", "excluded_count", "donation_count"):
            if column not in run_columns:
                db.execute(f"ALTER TABLE comparison_runs ADD COLUMN {column} INTEGER")
        # Artículos que no entraron en la comparación por inactividad, con los
        # valores de la foto de transacciones tomada al crearla.
        db.execute("""CREATE TABLE IF NOT EXISTS comparison_excluded_items (
            run_id TEXT NOT NULL, item_key TEXT NOT NULL, item TEXT NOT NULL,
            reason TEXT NOT NULL, trn_count INTEGER NOT NULL, last_date TEXT,
            PRIMARY KEY(run_id,item_key)
        )""")
        db.execute("""CREATE TABLE IF NOT EXISTS item_transaction_counts (
            run_id TEXT NOT NULL, item_key TEXT NOT NULL, trn_count INTEGER NOT NULL,
            last_date TEXT, PRIMARY KEY(run_id,item_key)
        )""")
        db.execute("""CREATE TABLE IF NOT EXISTS comparison_run_audit (
            id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL,
            action TEXT NOT NULL, modified_by TEXT NOT NULL, modified_at TEXT NOT NULL
        )""")
        db.execute("""CREATE TABLE IF NOT EXISTS item_assignments (
            run_id TEXT NOT NULL, pair_id TEXT NOT NULL, assigned_to TEXT NOT NULL,
            assigned_by TEXT NOT NULL, assigned_at TEXT NOT NULL,
            PRIMARY KEY(run_id,pair_id)
        )""")
        db.execute("""CREATE TABLE IF NOT EXISTS item_assignment_audit (
            id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL,
            pair_id TEXT NOT NULL, assigned_to TEXT NOT NULL,
            assigned_by TEXT NOT NULL, assigned_at TEXT NOT NULL
        )""")
        db.execute("""CREATE TABLE IF NOT EXISTS item_group_assignments (
            run_id TEXT NOT NULL, group_id TEXT NOT NULL, assigned_to TEXT NOT NULL,
            assigned_by TEXT NOT NULL, assigned_at TEXT NOT NULL,
            PRIMARY KEY(run_id,group_id)
        )""")
        db.execute("""CREATE TABLE IF NOT EXISTS item_group_assignment_audit (
            id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL, group_id TEXT NOT NULL,
            assigned_to TEXT NOT NULL, assigned_by TEXT NOT NULL, assigned_at TEXT NOT NULL
        )""")
        db.execute("""CREATE TABLE IF NOT EXISTS item_group_decisions (
            run_id TEXT NOT NULL, group_id TEXT NOT NULL, decision TEXT NOT NULL,
            canonical_pk TEXT, members_json TEXT NOT NULL,
            saved_by TEXT NOT NULL, saved_at TEXT NOT NULL,
            PRIMARY KEY(run_id,group_id)
        )""")
        db.execute("""CREATE TABLE IF NOT EXISTS item_group_decision_audit (
            id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL,
            group_id TEXT NOT NULL, decision TEXT NOT NULL, canonical_pk TEXT,
            modified_by TEXT NOT NULL, modified_at TEXT NOT NULL
        )""")
        for table in ("item_group_decisions", "item_group_decision_audit"):
            columns = {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
            if "source_group_id" not in columns:
                db.execute(f"ALTER TABLE {table} ADD COLUMN source_group_id TEXT")
            db.execute(f"UPDATE {table} SET source_group_id=group_id WHERE source_group_id IS NULL")
        audit_columns = {row[1] for row in db.execute("PRAGMA table_info(item_group_decision_audit)")}
        if "members_json" not in audit_columns:
            db.execute("ALTER TABLE item_group_decision_audit ADD COLUMN members_json TEXT")
        db.execute("""UPDATE item_group_decision_audit SET members_json=(
            SELECT members_json FROM item_group_decisions
            WHERE item_group_decisions.run_id=item_group_decision_audit.run_id
              AND item_group_decisions.group_id=item_group_decision_audit.group_id
        ) WHERE members_json IS NULL""")
        db.execute("CREATE INDEX IF NOT EXISTS idx_group_audit_run ON item_group_decision_audit(run_id, group_id, id)")
        db.execute("CREATE INDEX IF NOT EXISTS idx_comparison_runs_created ON comparison_runs(created_at DESC)")
        db.execute("CREATE INDEX IF NOT EXISTS idx_decision_audit_pair ON item_decision_audit(pair_id, id DESC)")
        db.execute("UPDATE comparison_runs SET state='interrupted', error='El servidor se reinició antes de completar la comparación.' WHERE state IN ('queued','reading','transactions','comparing')")


init_review_db()


def oracle_connection(credentials=None):
    # Siempre con la cuenta de quien inició sesión; nunca con la cuenta de
    # servicio de .env, para que Oracle aplique los permisos de cada usuario.
    credentials = credentials or getattr(request_context, "credentials", None)
    user, password = credentials if credentials else ("", "")
    host = os.environ.get("ORACLE_HOST", "")
    sid = os.environ.get("ORACLE_SID", "")
    if not user or not password:
        raise RuntimeError("missing Oracle credentials")
    if not host or not sid:
        raise RuntimeError("missing Oracle host or SID configuration")
    port = int(os.environ.get("ORACLE_PORT", "1521"))
    dsn = oracledb.makedsn(host, port, sid=sid)
    return oracledb.connect(user=user, password=password, dsn=dsn)


def item_type_counts():
    with oracle_connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT TIPO, COUNT(*) FROM SIS.ITEMS WHERE TIPO IS NOT NULL "
                "GROUP BY TIPO ORDER BY TIPO"
            )
            return [{"tipo": str(tipo), "rows": int(rows)} for tipo, rows in cursor]


def oracle_reviewer_users():
    with oracle_connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute("SELECT username FROM all_users ORDER BY username")
            return [str(row[0]) for row in cursor if row[0]]


def item_type_row_count(tipo):
    with oracle_connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute("SELECT COUNT(*) FROM SIS.ITEMS WHERE TIPO = :tipo", tipo=tipo)
            return int(cursor.fetchone()[0])


def force_text_cell(cell):
    """Guarda como texto literal cualquier cadena, para que una descripción de
    Oracle que empiece por "=" no se abra en Excel como fórmula."""
    if isinstance(cell.value, str):
        cell.data_type = "s"


def excel_column(index):
    value = ""
    while index:
        index, remainder = divmod(index - 1, 26)
        value = chr(65 + remainder) + value
    return value


def normalize_item_description(value):
    import unicodedata
    text = unicodedata.normalize("NFKD", str(value or ""))
    text = "".join(char for char in text if not unicodedata.combining(char)).upper()
    return re.sub(r"[^A-Z0-9]+", " ", text).strip()


def compare_item_records(records, threshold, limit=10_000):
    from rapidfuzz import fuzz, process

    usable = [(row, normalize_item_description(row.get("DESCRIPCION"))) for row in records]
    usable = [(row, text) for row, text in usable if text]
    choices = [text for _, text in usable]
    sorted_choices = [" ".join(sorted(text.split())) for text in choices]
    candidate_pairs = set()
    for index, (text, sorted_text) in enumerate(zip(choices, sorted_choices)):
        for query, pool in ((text, choices), (sorted_text, sorted_choices)):
            for _, _, other_index in process.extract(
                query, pool, scorer=fuzz.ratio, processor=None,
                score_cutoff=threshold, limit=8,
            ):
                if other_index != index:
                    candidate_pairs.add((min(index, other_index), max(index, other_index)))

    scored = []
    for left_index, right_index in candidate_pairs:
        left, left_text = usable[left_index]
        right, right_text = usable[right_index]
        character_score = fuzz.ratio(left_text, right_text)
        token_score = fuzz.ratio(sorted_choices[left_index], sorted_choices[right_index])
        score = round(character_score * 0.65 + token_score * 0.35, 1)
        if score < threshold:
            continue
        left_pk = tuple(str(left.get(field) or "") for field in ITEM_PRIMARY_KEY_FIELDS)
        right_pk = tuple(str(right.get(field) or "") for field in ITEM_PRIMARY_KEY_FIELDS)
        if right_pk < left_pk:
            left, right = right, left
            left_pk, right_pk = right_pk, left_pk
        fields = (*ITEM_PRIMARY_KEY_FIELDS, "DESCRIPCION", "UNIDAD", "ESTADO", "STOCK1", "STOCK2", "STOCK_COMPROMETIDO", "COSTO_PROMEDIO", "PRECIO_DE_VENTA")
        scored.append({
            "score": score,
            "a": {field: left.get(field) for field in fields},
            "b": {field: right.get(field) for field in fields},
        })
    scored.sort(key=lambda pair: (-pair["score"], tuple(str(pair["a"].get(f) or "") for f in ITEM_PRIMARY_KEY_FIELDS), tuple(str(pair["b"].get(f) or "") for f in ITEM_PRIMARY_KEY_FIELDS)))
    return scored[:limit], len(scored)


def review_pair_id(pair):
    keys = [tuple(str(pair[side].get(field) or "") for field in ITEM_PRIMARY_KEY_FIELDS) for side in ("a", "b")]
    keys.sort()
    return json.dumps(keys, ensure_ascii=False, separators=(",", ":"))


def read_item_decisions():
    with sqlite3.connect(ITEM_REVIEW_DB) as db:
        rows = db.execute("SELECT pair_id, decision, keep_side, canonical_pk, saved_by, saved_at FROM item_decisions")
        return {key: {"decision": decision, "keep": keep_side,
                      "canonical_pk": json.loads(canonical_pk) if canonical_pk else None,
                      "saved_by": saved_by, "saved_at": saved_at}
                for key, decision, keep_side, canonical_pk, saved_by, saved_at in rows}


def attach_item_decisions(pairs):
    refresh_pair_decisions(pairs)
    return pairs


def refresh_pair_decisions(pairs):
    if not pairs:
        return
    ids = [review_pair_id(pair) for pair in pairs]
    saved = {}
    with sqlite3.connect(ITEM_REVIEW_DB) as db:
        for offset in range(0, len(ids), 900):
            batch = ids[offset:offset + 900]
            slots = ",".join("?" for _ in batch)
            rows = db.execute(
                f"SELECT pair_id, decision, keep_side, canonical_pk, saved_by, saved_at FROM item_decisions WHERE pair_id IN ({slots})",
                batch,
            )
            for key, decision, keep, canonical, user, saved_at in rows:
                saved[key] = {"decision": decision, "keep": keep,
                              "canonical_pk": json.loads(canonical) if canonical else None,
                              "saved_by": user, "saved_at": saved_at}
    for pair in pairs:
        state = saved.get(review_pair_id(pair))
        pair["decision"] = state.get("decision") if state else None
        pair["keep"] = state.get("keep") if state else None
        pair["canonical_pk"] = state.get("canonical_pk") if state else None
        pair["saved_by"] = state.get("saved_by") if state else None
        pair["saved_at"] = state.get("saved_at") if state else None
        pair["price_difference"] = calculate_price_difference(pair)


def calculate_price_difference(pair):
    from decimal import Decimal, InvalidOperation

    def amount(value):
        raw = str(value or "").strip()
        if not raw:
            return None
        if "," in raw and "." not in raw:
            raw = raw.replace(",", ".")
        else:
            raw = raw.replace(",", "")
        try:
            return Decimal(raw)
        except InvalidOperation:
            return None

    price_a = amount(pair["a"].get("PRECIO_DE_VENTA"))
    price_b = amount(pair["b"].get("PRECIO_DE_VENTA"))
    if price_a is None or price_b is None:
        return None
    delta = price_b - price_a
    if price_a == 0:
        percentage = None
        high_difference = price_b != 0
    else:
        percentage = delta / price_a * Decimal("100")
        high_difference = abs(percentage) > Decimal("15")
    return {
        "field": "PRECIO_DE_VENTA", "a": str(price_a), "b": str(price_b),
        "delta": str(delta), "percentage_vs_a": str(percentage) if percentage is not None else None,
        "high_difference": high_difference,
    }


def item_pk_tuple(item):
    return tuple("" if item.get(field) is None else str(item.get(field)) for field in ITEM_PRIMARY_KEY_FIELDS)


def _prune_presence(now):
    for key in list(group_presence):
        group_presence[key] = {user: entry for user, entry in group_presence[key].items()
                               if now - entry["last_seen"] <= PRESENCE_TTL_SECONDS}
        if not group_presence[key]:
            del group_presence[key]


def update_group_presence(run_id, group_id, username, action):
    """Registra la entrada, el latido o la salida de un usuario en un grupo y
    devuelve los demás usuarios presentes. Un usuario solo está en un grupo."""
    now = time.time()
    user_key = username.casefold()
    with group_presence_lock:
        _prune_presence(now)
        if action in ("enter", "heartbeat"):
            for key, users in group_presence.items():
                if key != (run_id, group_id):
                    users.pop(user_key, None)
            users = group_presence.setdefault((run_id, group_id), {})
            entry = users.get(user_key)
            since = entry["since"] if entry and action == "heartbeat" else now
            users[user_key] = {"username": username, "since": since, "last_seen": now}
        elif action == "leave":
            group_presence.get((run_id, group_id), {}).pop(user_key, None)
        _prune_presence(now)
    return group_presence_others(run_id, group_id, username)


def group_presence_others(run_id, group_id, username):
    now = time.time()
    with group_presence_lock:
        users = group_presence.get((run_id, group_id), {})
        return [{"username": entry["username"],
                 "since": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(entry["since"]))}
                for user, entry in sorted(users.items(), key=lambda item: item[1]["since"])
                if user != username.casefold() and now - entry["last_seen"] <= PRESENCE_TTL_SECONDS]


def load_section_names(credentials=None):
    """Nombres de secciones y subsecciones (solo lectura). Si Oracle no
    responde se devuelve lo último conocido, aunque sea vacío."""
    now = time.time()
    with section_names_lock:
        if now - section_names_cache["loaded_at"] < SECTION_NAMES_TTL_SECONDS and section_names_cache["sections"]:
            return section_names_cache
    try:
        with oracle_connection(credentials) as connection:
            with connection.cursor() as cursor:
                sections = {str(code).strip(): (name or "").strip() for code, name in cursor.execute("SELECT CODIGO, NOMBRE FROM SIS.SECCIONES")}
                subsections = {(str(section).strip(), str(code).strip()): (name or "").strip()
                               for section, code, name in cursor.execute("SELECT SCC_CODIGO, CODIGO, NOMBRE FROM SIS.SUBSECCIONES")}
        with section_names_lock:
            section_names_cache.update({"loaded_at": now, "sections": sections, "subsections": subsections})
    except Exception as error:
        log_event(f"no se pudieron leer las secciones de SIS ({type(error).__name__})")
    return section_names_cache


def section_codes(item):
    return str(item.get("SBS_SCC_CODIGO") or "").strip(), str(item.get("SBS_CODIGO") or "").strip()


def section_label(item, names):
    """Nombres de la sección y la subsección de un artículo."""
    section, subsection = section_codes(item)
    return names["sections"].get(section, ""), names["subsections"].get((section, subsection), "")


def annotate_item_sections(item, names):
    item["SECCION_NOMBRE"], item["SUBSECCION_NOMBRE"] = section_label(item, names)


def group_matches_search(group, terms):
    """True si cada término aparece en la descripción, la clave o el nombre de
    la sección o subsección de algún artículo del grupo. Sin términos, todos
    coinciden."""
    if not terms:
        return True
    haystack = " ".join(
        normalize_item_description(member["item"].get("DESCRIPCION")) + " "
        + normalize_item_description(member["item"].get("SECCION_NOMBRE")) + " "
        + normalize_item_description(member["item"].get("SUBSECCION_NOMBRE")) + " "
        + " ".join(normalize_item_description(member["pk"].get(field)) for field in ITEM_PRIMARY_KEY_FIELDS)
        for member in group["members"]
    )
    return all(term in haystack for term in terms)


def subsection_progress(groups, names, section):
    stats = {}
    for group in groups:
        for key in group["subsections"]:
            section_code, code = key.split("/", 1)
            if section_code != section:
                continue
            entry = stats.setdefault(code, {"code": code, "name": names["subsections"].get((section_code, code), ""),
                                            "groups_total": 0, "groups_pending": 0})
            entry["groups_total"] += 1
            entry["groups_pending"] += bool(group.get("pending_keys"))
    return [stats[code] for code in sorted(stats)]


def section_progress(groups, names):
    stats = {}
    for group in groups:
        for code in group["sections"]:
            entry = stats.setdefault(code, {"code": code, "name": names["sections"].get(code, ""), "groups_total": 0, "groups_pending": 0})
            entry["groups_total"] += 1
            entry["groups_pending"] += bool(group.get("pending_keys"))
    return [stats[code] for code in sorted(stats)]


def activity_cutoff(today=None):
    """1 de enero de hace ACTIVITY_YEARS años: avanza solo al cambiar de año."""
    from datetime import date
    today = today or date.today()
    return date(today.year - ACTIVITY_YEARS, 1, 1)


def split_inactive_items(records, counts, cutoff):
    """Separa los artículos que se comparan de los que quedan fuera: los de
    donación, y los que no tienen movimientos o cuyo último movimiento es
    anterior al corte. counts: {clave: (total, "AAAA-MM-DD")}."""
    cutoff_text = cutoff.isoformat()
    active, inactive = [], []
    for record in records:
        total, last = counts.get(item_pk_tuple(record), (0, None))
        if is_donation(record.get("DESCRIPCION")):
            inactive.append((record, "donation", total, last))
        elif last and last >= cutoff_text:
            active.append(record)
        else:
            inactive.append((record, "never" if total == 0 else "stale", total, last))
    return active, inactive


def store_excluded_items(run_id, inactive, cutoff, compared_count):
    with sqlite3.connect(ITEM_REVIEW_DB) as db:
        db.execute("DELETE FROM comparison_excluded_items WHERE run_id=?", (run_id,))
        db.executemany(
            "INSERT INTO comparison_excluded_items (run_id,item_key,item,reason,trn_count,last_date) VALUES (?,?,?,?,?,?)",
            [(run_id, json.dumps(item_pk_tuple(record), ensure_ascii=False), json.dumps(record, ensure_ascii=False, default=str),
              reason, total, last) for record, reason, total, last in inactive])
        db.execute("UPDATE comparison_runs SET activity_cutoff=?,compared_count=?,excluded_count=?,donation_count=? WHERE id=?",
                   (cutoff.isoformat(), compared_count, len(inactive), donation_count(inactive), run_id))


def donation_count(inactive):
    return sum(1 for _record, reason, _total, _last in inactive if reason == "donation")


def query_item_transactions(tipo, credentials):
    """{clave: (total, última fecha)} de todos los artículos del TIPO con
    movimientos en SIS.TRANSACCIONES. Solo lee Oracle."""
    counts = {}
    with oracle_connection(credentials) as connection:
        connection.call_timeout = TRANSACTION_QUERY_TIMEOUT_MS
        with connection.cursor() as cursor:
            cursor.arraysize = 5000
            # Un solo agrupado por tipo: usa el índice que empieza por ITM_TIPO
            # y es mucho más rápido que consultar artículo por artículo.
            cursor.execute(
                "SELECT ITM_SBS_SCC_CODIGO, ITM_SBS_CODIGO, ITM_CODIGO, COUNT(*), MAX(FECHA) "
                "FROM SIS.TRANSACCIONES WHERE ITM_TIPO = :tipo "
                "GROUP BY ITM_SBS_SCC_CODIGO, ITM_SBS_CODIGO, ITM_CODIGO",
                tipo=tipo,
            )
            for scc, sbs, codigo, total, last in cursor:
                key = item_pk_tuple({"TIPO": tipo, "SBS_SCC_CODIGO": scc, "SBS_CODIGO": sbs, "CODIGO": codigo})
                counts[key] = (int(total), last.strftime("%Y-%m-%d") if last else None)
    return counts


def store_item_transactions(run_id, counts, username):
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    # Se guardan todos los artículos del TIPO, no solo los de la comparación: el
    # reporte de candidatos a bloqueo cubre el catálogo completo.
    rows = [(run_id, json.dumps(key, ensure_ascii=False), *counts[key]) for key in sorted(counts)]
    with sqlite3.connect(ITEM_REVIEW_DB) as db:
        db.execute("DELETE FROM item_transaction_counts WHERE run_id=?", (run_id,))
        db.executemany("INSERT INTO item_transaction_counts (run_id,item_key,trn_count,last_date) VALUES (?,?,?,?)", rows)
        db.execute("UPDATE comparison_runs SET transactions_checked_at=?,transactions_checked_by=?,transactions_scope='tipo' WHERE id=?", (now, username, run_id))
        db.execute("INSERT INTO comparison_run_audit (run_id,action,modified_by,modified_at) VALUES (?,?,?,?)",
                   (run_id, "transactions_snapshot", username, now))
    return now


def snapshot_item_transactions(run_id, tipo, credentials, username):
    """Cuenta en SIS.TRANSACCIONES los movimientos de cada artículo de la comparación
    y guarda esa foto en SQLite. Solo lee Oracle; los valores quedan fijos hasta
    que se vuelva a consultar."""
    with sqlite3.connect(ITEM_REVIEW_DB) as db:
        run_keys = set()
        for item_a, item_b in db.execute("SELECT item_a,item_b FROM comparison_candidates WHERE run_id=?", (run_id,)):
            run_keys.add(item_pk_tuple(json.loads(item_a)))
            run_keys.add(item_pk_tuple(json.loads(item_b)))
    counts = query_item_transactions(tipo, credentials)
    now = store_item_transactions(run_id, counts, username)
    return {"checked_at": now, "checked_by": username, "items_total": len(run_keys),
            "items_with_transactions": sum(1 for key in run_keys if key in counts)}


def item_review_status(run_id, run):
    """Clave de artículo -> situación en la revisión por grupos de la comparación."""
    groups = build_comparison_groups(run_id, run["results"], run.get("auto_same_threshold", 94))
    attach_group_decisions(run_id, groups)
    status = {}
    for group in groups:
        for member in group["members"]:
            status[item_pk_tuple(member["pk"])] = {"group": group["id"], "decision": "Pendiente de revisar"}
        for subgroup in group.get("subgroups", []):
            canonical = item_pk_tuple(subgroup["canonical_pk"]) if subgroup.get("canonical_pk") else None
            for pk in json.loads(subgroup["members_json"]):
                key = item_pk_tuple(pk)
                status[key]["decision"] = ("Maestro de su subgrupo" if key == canonical else
                                           "Se empatará con su maestro" if canonical else "Subgrupo confirmado sin maestro")
        for skipped in group.get("skipped_members", []):
            status[item_pk_tuple(skipped["pk"])]["decision"] = "Marcado como no empatable"
    return status


BLOCKING_SHEETS = (
    ("Ambas condiciones", "Sin transacciones y con precio o costo en 0: los candidatos más claros a bloqueo.", "both"),
    ("Sin transacciones", "Artículos sin ninguna transacción registrada.", "no_trn"),
    ("Valor cero", "Precio de venta o costo promedio en 0 (o vacío). Puede ser legítimo: revisar antes de bloquear.", "zero"),
    ("Sin movimiento reciente", "Tienen transacciones, pero la última es anterior al {cutoff} (corte de actividad).", "stale"),
    ("Inconsistentes", "Sin transacciones pero con stock: hay un error de datos que investigar antes de bloquear.", "inconsistent"),
)
BLOCKING_HEADERS = [*ITEM_PRIMARY_KEY_FIELDS, "DESCRIPCION", "SECCION", "SUBSECCION", "UNIDAD", "ESTADO", "STOCK1", "STOCK2",
                    "PRECIO_DE_VENTA", "COSTO_PROMEDIO", "FECHA_CREACION", "TRANSACCIONES", "ULTIMA_TRANSACCION",
                    "EN_GRUPO_SIMILARES", "ID_GRUPO", "SITUACION_EN_REVISION", "SUGERENCIA"]


def blocking_suggestion(flags, review):
    decision = (review or {}).get("decision", "")
    if decision == "Maestro de su subgrupo":
        return "No bloquear: es el maestro elegido en su grupo"
    if decision == "Se empatará con su maestro":
        return "Se empatará con su maestro; después se puede bloquear"
    if flags["inconsistent"]:
        return "No bloquear todavía: tiene stock sin transacciones"
    if review and decision in ("Pendiente de revisar", "Subgrupo confirmado sin maestro"):
        return "Revisar primero en su grupo de similares"
    if flags["both"]:
        return "Candidato fuerte a bloqueo"
    if flags["no_trn"]:
        return "Candidato a bloqueo"
    if flags["stale"]:
        return "Posible artículo descontinuado"
    return "Revisar precio y costo"


def block_candidate_label(item, transactions):
    """Mismos criterios que la marca de las tarjetas y el reporte de bloqueo."""
    def is_zero(value):
        if value is None or str(value).strip() == "":
            return True
        try:
            return float(value) == 0
        except ValueError:
            return False
    zero_value = is_zero(item.get("PRECIO_DE_VENTA")) or is_zero(item.get("COSTO_PROMEDIO"))
    no_transactions = transactions is not None and transactions["count"] == 0
    try:
        stock = float(item.get("STOCK1") or 0) + float(item.get("STOCK2") or 0)
    except ValueError:
        stock = 0
    if no_transactions and stock > 0:
        return "Stock sin transacciones · no bloquear todavía"
    if no_transactions and zero_value:
        return "Candidato fuerte a bloquear"
    if no_transactions:
        return "Candidato a bloquear"
    if zero_value:
        return "Candidato a bloquear · valor 0"
    return ""


def write_report_sheet(sheet, title, note, headers, rows, text_headers=(), widths=None):
    """Hoja con título, nota, encabezados con filtro y celdas de texto seguras."""
    from openpyxl.styles import Alignment, Font, PatternFill
    sheet.sheet_view.showGridLines = False
    sheet.append([title])
    sheet["A1"].font = Font(bold=True, size=14, color="FFFFFF")
    sheet["A1"].fill = PatternFill("solid", fgColor="176B55")
    sheet.merge_cells(start_row=1, start_column=1, end_row=1, end_column=max(2, len(headers)))
    sheet.append([note])
    sheet["A2"].font = Font(italic=True, color="365854")
    sheet.append(headers)
    for cell in sheet[3]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="1F4E78")
        cell.alignment = Alignment(wrap_text=True, vertical="center")
    for values in rows:
        sheet.append(values)
        for cell, header in zip(sheet[sheet.max_row], headers):
            if header in text_headers and cell.value is not None:
                cell.value = str(cell.value)
                cell.number_format = "@"
            if header.startswith(("RESUMEN", "DESCRIPCION")):
                cell.alignment = Alignment(wrap_text=True, vertical="top")
            force_text_cell(cell)
    sheet.freeze_panes = "A4"
    sheet.auto_filter.ref = f"A3:{excel_column(len(headers))}{max(3, sheet.max_row)}"
    for index, header in enumerate(headers, 1):
        sheet.column_dimensions[excel_column(index)].width = (widths or {}).get(header, max(12, min(24, len(header) + 3)))


def as_number(value):
    """Número para el Excel; la comparación guarda precios y costos como texto."""
    if value is None or str(value).strip() == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return value
    return int(number) if number.is_integer() else number


def pending_groups_workbook(run_id, credentials, generated_by):
    """Excel de los grupos que aún tienen artículos sin decidir. Solo lee."""
    from openpyxl import Workbook
    run = load_comparison_run(run_id)
    if run is None or run.get("state") != "completed":
        return None
    groups = build_comparison_groups(run_id, run["results"], run.get("auto_same_threshold", 94))
    attach_group_decisions(run_id, groups)
    names = load_section_names(credentials)
    checked_at, _checked_by, transaction_counts = load_item_transactions(run_id)
    pending = [group for group in groups if group.get("pending_keys")]
    group_rows, item_rows, by_section = [], [], {}
    for group in pending:
        pending_keys = {item_pk_tuple(pk) for pk in group["pending_keys"]}
        sections = sorted({section_codes(member["pk"])[0] for member in group["members"]})
        subsections = sorted({section_codes(member["pk"]) for member in group["members"]})
        untouched = not group.get("subgroups") and not group.get("skipped_members")
        in_use = ", ".join(other["username"] for other in group_presence_others(run_id, group["id"], ""))
        pending_members = [member for member in group["members"] if item_pk_tuple(member["pk"]) in pending_keys]
        summary = " · ".join(dict.fromkeys(str(member["item"].get("DESCRIPCION") or "").strip() for member in pending_members))
        group_rows.append([
            group["id"], "Sin revisar" if untouched else "Parcialmente revisado",
            " | ".join(f"{code} {names['sections'].get(code, '')}".strip() for code in sections),
            " | ".join(f"{scc}/{sbs} {names['subsections'].get((scc, sbs), '')}".strip() for scc, sbs in subsections),
            "SI" if len(sections) > 1 else "NO", len(group["members"]), len(pending_keys),
            sum(len(json.loads(subgroup["members_json"])) for subgroup in group.get("subgroups", [])),
            len(group.get("skipped_members", [])), group["max_score"], group["min_score"], in_use,
            summary[:500] + ("..." if len(summary) > 500 else ""), run_id,
        ])
        for member in pending_members:
            item = member["item"]
            movement = item_transactions(checked_at, transaction_counts, member["pk"])
            section_name, subsection_name = section_label(member["pk"], names)
            item_rows.append([
                group["id"], *(member["pk"].get(field) for field in ITEM_PRIMARY_KEY_FIELDS), item.get("DESCRIPCION"),
                section_name, subsection_name, movement["count"] if movement else None,
                (movement or {}).get("last"), as_number(item.get("PRECIO_DE_VENTA")), as_number(item.get("COSTO_PROMEDIO")),
                block_candidate_label(item, movement),
            ])
        for code in sections:
            entry = by_section.setdefault(code, [code, names["sections"].get(code, ""), 0, 0, 0])
            entry[2] += 1
            entry[3] += untouched
            entry[4] += sum(1 for member in pending_members if section_codes(member["pk"])[0] == code)

    workbook = Workbook()
    summary_sheet = workbook.active
    summary_sheet.title = "Resumen"
    write_report_sheet(summary_sheet, f"GRUPOS PENDIENTES · SIS.ITEMS TIPO {run['tipo']}",
                       "Grupos con al menos un artículo sin decidir. Reporte de consulta: no modifica nada.",
                       ["DATO", "VALOR"], [
                           ["Comparación", run_id],
                           ["Generado el", time.strftime("%Y-%m-%d %H:%M:%S")],
                           ["Generado por", generated_by or ""],
                           ["Grupos de la comparación", len(groups)],
                           ["Grupos pendientes", len(pending)],
                           ["  · sin revisar", sum(1 for row in group_rows if row[1] == "Sin revisar")],
                           ["  · parcialmente revisados", sum(1 for row in group_rows if row[1] != "Sin revisar")],
                           ["Artículos pendientes", len(item_rows)],
                           ["Transacciones consultadas el", checked_at[:10] if checked_at else "Sin consultar"],
                       ], widths={"DATO": 34, "VALOR": 60})
    write_report_sheet(workbook.create_sheet("Por sección"), "GRUPOS PENDIENTES POR SECCIÓN",
                       "Un grupo que mezcla secciones cuenta en cada sección que toca.",
                       ["SECCION", "NOMBRE", "GRUPOS_PENDIENTES", "GRUPOS_SIN_REVISAR", "ARTICULOS_PENDIENTES"],
                       sorted(by_section.values(), key=lambda row: (-row[2], row[0])), text_headers={"SECCION"},
                       widths={"NOMBRE": 46})
    write_report_sheet(workbook.create_sheet("Grupos pendientes"), "GRUPOS CON ARTÍCULOS SIN DECIDIR",
                       "«Sin revisar»: nadie ha tomado decisiones. «Parcialmente revisado»: tiene decisiones pero quedan artículos.",
                       ["ID_GRUPO", "ESTADO", "SECCIONES", "SUBSECCIONES", "ENTRE_SECCIONES", "ARTICULOS", "PENDIENTES",
                        "CONFIRMADOS", "NO_EMPATABLES", "PUNTAJE_MAXIMO", "PUNTAJE_MINIMO", "EN_REVISION_POR",
                        "RESUMEN_PENDIENTES", "ID_COMPARACION"],
                       sorted(group_rows, key=lambda row: (row[2], -row[9])),
                       text_headers={"ID_GRUPO", "ID_COMPARACION"},
                       widths={"ID_GRUPO": 27, "ESTADO": 22, "SECCIONES": 40, "SUBSECCIONES": 46, "RESUMEN_PENDIENTES": 80, "ID_COMPARACION": 35})
    write_report_sheet(workbook.create_sheet("Artículos pendientes"), "ARTÍCULOS SIN DECIDIR",
                       "Una fila por artículo pendiente, con su grupo para encontrarlo en la aplicación.",
                       ["ID_GRUPO", *ITEM_PRIMARY_KEY_FIELDS, "DESCRIPCION", "SECCION", "SUBSECCION", "TRANSACCIONES",
                        "ULTIMA_TRANSACCION", "PRECIO_DE_VENTA", "COSTO_PROMEDIO", "MARCA_BLOQUEO"],
                       item_rows, text_headers={"ID_GRUPO", *ITEM_PRIMARY_KEY_FIELDS},
                       widths={"ID_GRUPO": 27, "DESCRIPCION": 46, "SECCION": 34, "SUBSECCION": 34, "MARCA_BLOQUEO": 34})
    stream = BytesIO()
    workbook.save(stream)
    return stream.getvalue()


INACTIVE_HEADERS = [*ITEM_PRIMARY_KEY_FIELDS, "DESCRIPCION", "SECCION", "SUBSECCION", "UNIDAD", "ESTADO", "STOCK1", "STOCK2",
                    "AVISO_STOCK", "PRECIO_DE_VENTA", "COSTO_PROMEDIO", "TRANSACCIONES", "ULTIMA_TRANSACCION", "MOTIVO"]


def inactive_items_workbook(run_id, credentials, generated_by):
    """Excel de los artículos que no entraron en la comparación: inactivos y de donación.
    Devuelve (contenido, problema). Usa la foto guardada al crear la comparación."""
    from datetime import date
    from openpyxl import Workbook
    run = load_comparison_run(run_id)
    if run is None or run.get("state") != "completed":
        return None, "La comparación no está disponible."
    if not run.get("activity_cutoff"):
        return None, ("Esta comparación se creó antes de separar los artículos inactivos: "
                      "crea una comparación nueva para obtener el listado.")
    with sqlite3.connect(ITEM_REVIEW_DB) as db:
        excluded = db.execute("SELECT item,reason,trn_count,last_date FROM comparison_excluded_items WHERE run_id=?",
                              (run_id,)).fetchall()
    names = load_section_names(credentials)
    cutoff = date.fromisoformat(run["activity_cutoff"])
    rows = {"never": [], "stale": [], "donation": []}
    for item_json, reason, total, last in excluded:
        item = json.loads(item_json)
        try:
            stock = float(item.get("STOCK1") or 0) + float(item.get("STOCK2") or 0)
        except ValueError:
            stock = 0
        rows.setdefault(reason, []).append([
            *(item.get(field) for field in ITEM_PRIMARY_KEY_FIELDS), item.get("DESCRIPCION"), *section_label(item, names),
            item.get("UNIDAD"), item.get("ESTADO"), as_number(item.get("STOCK1")), as_number(item.get("STOCK2")),
            "Tiene stock: revisar el saldo antes de bloquear" if stock > 0 and reason != "donation" else "",
            as_number(item.get("PRECIO_DE_VENTA")), as_number(item.get("COSTO_PROMEDIO")), total,
            date.fromisoformat(last) if last else None, EXCLUSION_REASONS.get(reason, reason),
        ])
    for values in rows.values():
        values.sort(key=lambda row: (str(row[1]), str(row[2]), str(row[4])))
    with_stock = sum(1 for values in rows.values() for row in values if row[11])
    cutoff_text = cutoff.strftime("%d/%m/%Y")

    workbook = Workbook()
    summary = workbook.active
    summary.title = "Resumen"
    # Las comparaciones anteriores a la regla de donación no tienen donation_count.
    donations_applied = run.get("donation_count") is not None
    write_report_sheet(summary, f"ARTÍCULOS FUERA DE LA COMPARACIÓN · SIS.ITEMS TIPO {run['tipo']}",
                       f"Artículos que no entraron en la comparación: de donación, o sin movimientos desde el {cutoff_text}. Reporte de consulta: no modifica nada.",
                       ["DATO", "VALOR"], [
                           ["Comparación", run_id],
                           ["Generado el", time.strftime("%Y-%m-%d %H:%M:%S")],
                           ["Generado por", generated_by or ""],
                           ["Fecha de corte", cutoff_text],
                           ["Transacciones consultadas al crear la comparación", (run.get("created_at") or "")[:10]],
                           ["Artículos del tipo", run.get("rows_processed") or 0],
                           ["Artículos comparados (activos)", run.get("compared_count") or 0],
                           ["Artículos fuera de la comparación", len(excluded)],
                           ["  · de donación", len(rows["donation"]) if donations_applied else "Regla no aplicada (comparación anterior)"],
                           ["  · sin movimientos", len(rows["never"])],
                           [f"  · sin movimientos desde el {cutoff_text}", len(rows["stale"])],
                           ["  · inactivos con stock", with_stock],
                       ], widths={"DATO": 48, "VALOR": 46})
    widths = {"DESCRIPCION": 46, "SECCION": 34, "SUBSECCION": 34, "AVISO_STOCK": 40, "MOTIVO": 30}
    text_headers = {*ITEM_PRIMARY_KEY_FIELDS, "UNIDAD", "ESTADO"}
    write_report_sheet(workbook.create_sheet("Sin movimientos"), "ARTÍCULOS SIN NINGUNA TRANSACCIÓN",
                       "Nunca tuvieron un movimiento en SIS.TRANSACCIONES.",
                       INACTIVE_HEADERS, rows["never"], text_headers=text_headers, widths=widths)
    write_report_sheet(workbook.create_sheet(f"Inactivos antes de {cutoff.year}"), f"ARTÍCULOS SIN MOVIMIENTOS DESDE EL {cutoff_text}",
                       f"Tuvieron movimientos, pero el último es anterior al {cutoff_text}.",
                       INACTIVE_HEADERS, rows["stale"], text_headers=text_headers, widths=widths)
    if donations_applied:
        write_report_sheet(workbook.create_sheet("Donaciones"), "ARTÍCULOS DE DONACIÓN",
                           f"{DONATION_RULE}. No se comparan, tengan o no movimientos.",
                           INACTIVE_HEADERS, rows["donation"], text_headers=text_headers, widths=widths)
    for sheet in workbook.worksheets[1:]:
        for (cell,) in sheet.iter_rows(min_row=4, min_col=INACTIVE_HEADERS.index("ULTIMA_TRANSACCION") + 1,
                                      max_col=INACTIVE_HEADERS.index("ULTIMA_TRANSACCION") + 1):
            cell.number_format = "DD/MM/YYYY"
    stream = BytesIO()
    workbook.save(stream)
    return stream.getvalue(), None


def blocking_report_workbook(run_id, credentials):
    """Excel de artículos del TIPO candidatos a bloqueo. Lee SIS.ITEMS en el
    momento y usa la foto de transacciones guardada; no modifica Oracle."""
    from datetime import date, datetime
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill

    run = load_comparison_run(run_id)
    if run is None or run.get("state") != "completed":
        return None, "La comparación no está disponible."
    with sqlite3.connect(ITEM_REVIEW_DB) as db:
        scope = db.execute("SELECT transactions_scope FROM comparison_runs WHERE id=?", (run_id,)).fetchone()
    checked_at, checked_by, counts = load_item_transactions(run_id)
    if not checked_at or not scope or scope[0] != "tipo":
        return None, "Primero pulsa «Consultar transacciones»: el reporte necesita la foto de transacciones de todo el tipo."
    tipo = run["tipo"]
    with oracle_connection(credentials) as connection:
        with connection.cursor() as cursor:
            cursor.arraysize = 5000
            cursor.execute(
                "SELECT TIPO, SBS_SCC_CODIGO, SBS_CODIGO, CODIGO, DESCRIPCION, UNIDAD, ESTADO, STOCK1, STOCK2, "
                "PRECIO_DE_VENTA, COSTO_PROMEDIO, FECHA_CREACION FROM SIS.ITEMS WHERE TIPO = :tipo "
                "ORDER BY SBS_SCC_CODIGO, SBS_CODIGO, CODIGO",
                tipo=tipo,
            )
            columns = [column[0] for column in cursor.description]
            items = [dict(zip(columns, row)) for row in cursor]
    review = item_review_status(run_id, run)
    names = load_section_names(credentials)
    reference = datetime.strptime(checked_at[:10], "%Y-%m-%d").date()
    stale_limit = activity_cutoff(reference)
    rows_by_sheet = {key: [] for _title, _note, key in BLOCKING_SHEETS}
    donations = 0
    for item in items:
        # Los artículos de donación tienen su propio listado y no se proponen
        # para bloqueo desde este reporte.
        if is_donation(item.get("DESCRIPCION")):
            donations += 1
            continue
        key = item_pk_tuple(item)
        movement = counts.get(key, {"count": 0, "last": None})
        no_trn = movement["count"] == 0
        zero = not (item.get("PRECIO_DE_VENTA") or 0) or not (item.get("COSTO_PROMEDIO") or 0)
        stock = (item.get("STOCK1") or 0) + (item.get("STOCK2") or 0)
        last = date.fromisoformat(movement["last"]) if movement["last"] else None
        flags = {"both": no_trn and zero, "no_trn": no_trn, "zero": zero,
                 "stale": not no_trn and last is not None and last < stale_limit,
                 "inconsistent": no_trn and stock > 0}
        if not any(flags.values()):
            continue
        in_review = review.get(key)
        created = item.get("FECHA_CREACION")
        values = [*(item.get(field) for field in ITEM_PRIMARY_KEY_FIELDS), item.get("DESCRIPCION"), *section_label(item, names), item.get("UNIDAD"),
                  item.get("ESTADO"), item.get("STOCK1"), item.get("STOCK2"), item.get("PRECIO_DE_VENTA"),
                  item.get("COSTO_PROMEDIO"), created.date() if isinstance(created, datetime) else created,
                  movement["count"], last, "SI" if in_review else "NO", (in_review or {}).get("group"),
                  (in_review or {}).get("decision"), blocking_suggestion(flags, in_review)]
        for sheet_key, flagged in flags.items():
            if flagged:
                rows_by_sheet[sheet_key].append(values)

    workbook = Workbook()
    summary = workbook.active
    summary.title = "Resumen"
    title_fill, header_fill = PatternFill("solid", fgColor="176B55"), PatternFill("solid", fgColor="1F4E78")
    cutoff_text = stale_limit.strftime("%d/%m/%Y")
    summary.append([f"CANDIDATOS A BLOQUEO · SIS.ITEMS TIPO {tipo}"])
    summary["A1"].font = Font(bold=True, size=15, color="FFFFFF"); summary["A1"].fill = title_fill
    summary.merge_cells("A1:C1")
    summary.append(["Reporte de apoyo: no ejecuta cambios en Oracle. Un artículo puede aparecer en varias hojas."])
    summary.append([f"Artículos del tipo leídos de SIS.ITEMS: {len(items)} · transacciones consultadas el {checked_at[:10]} por {checked_by}"])
    summary.append([f"No se evalúan {donations} artículos de donación ({DONATION_RULE}): se listan en «Descargar artículos fuera de la comparación»."])
    summary.append([])
    summary.append(["HOJA", "ARTICULOS", "CRITERIO"])
    for cell in summary[6]:
        cell.font = Font(bold=True, color="FFFFFF"); cell.fill = header_fill
    for title, note, key in BLOCKING_SHEETS:
        summary.append([title, len(rows_by_sheet[key]), note.format(cutoff=cutoff_text)])
    for column, width in {"A": 26, "B": 12, "C": 100}.items():
        summary.column_dimensions[column].width = width
    text_headers = {*ITEM_PRIMARY_KEY_FIELDS, "DESCRIPCION", "UNIDAD", "ESTADO", "ID_GRUPO"}
    widths = {"DESCRIPCION": 46, "SECCION": 34, "SUBSECCION": 34, "SITUACION_EN_REVISION": 30, "SUGERENCIA": 46, "ID_GRUPO": 26}
    for title, note, key in BLOCKING_SHEETS:
        sheet = workbook.create_sheet(title)
        sheet.append([note.format(cutoff=cutoff_text)])
        sheet["A1"].font = Font(italic=True, color="365854")
        sheet.append(BLOCKING_HEADERS)
        for cell in sheet[2]:
            cell.font = Font(bold=True, color="FFFFFF"); cell.fill = header_fill
            cell.alignment = Alignment(wrap_text=True, vertical="center")
        for values in rows_by_sheet[key]:
            sheet.append(values)
            for cell, header in zip(sheet[sheet.max_row], BLOCKING_HEADERS):
                if header in text_headers and cell.value is not None:
                    cell.value = str(cell.value)
                    cell.number_format = "@"
                if header in ("FECHA_CREACION", "ULTIMA_TRANSACCION") and cell.value is not None:
                    cell.number_format = "DD/MM/YYYY"
                force_text_cell(cell)
        sheet.freeze_panes = "E3"
        sheet.auto_filter.ref = f"A2:{excel_column(len(BLOCKING_HEADERS))}{max(2, sheet.max_row)}"
        for index, header in enumerate(BLOCKING_HEADERS, 1):
            sheet.column_dimensions[excel_column(index)].width = widths.get(header, max(11, min(20, len(header) + 3)))
    stream = BytesIO()
    workbook.save(stream)
    return stream.getvalue(), None


def load_item_transactions(run_id):
    """Devuelve (consultado_el, consultado_por, {clave: {"count", "last"}}).
    Si la comparación nunca se consultó, consultado_el es None."""
    with sqlite3.connect(ITEM_REVIEW_DB) as db:
        run = db.execute("SELECT transactions_checked_at,transactions_checked_by FROM comparison_runs WHERE id=?", (run_id,)).fetchone()
        if not run or not run[0]:
            return None, None, {}
        counts = {tuple(json.loads(item_key)): {"count": total, "last": last}
                  for item_key, total, last in db.execute(
                      "SELECT item_key,trn_count,last_date FROM item_transaction_counts WHERE run_id=?", (run_id,))}
    return run[0], run[1], counts


def item_transactions(checked_at, counts, pk):
    """Movimientos de un artículo según la foto, o None si no hay foto."""
    if not checked_at:
        return None
    return counts.get(item_pk_tuple(pk), {"count": 0, "last": None})


def build_comparison_groups(run_id, pairs, min_score):
    """Build transitive candidate groups from edges meeting the run's suggestion threshold."""
    parent, items = {}, {}

    def find(key):
        parent.setdefault(key, key)
        if parent[key] != key:
            parent[key] = find(parent[key])
        return parent[key]

    def union(left, right):
        root_left, root_right = find(left), find(right)
        if root_left != root_right:
            parent[root_right] = root_left

    for pair in pairs:
        a_key, b_key = item_pk_tuple(pair["a"]), item_pk_tuple(pair["b"])
        items.setdefault(a_key, pair["a"])
        items.setdefault(b_key, pair["b"])
        if float(pair.get("score") or 0) >= min_score:
            union(a_key, b_key)

    components = {}
    for key in list(parent):
        components.setdefault(find(key), set()).add(key)
    key_to_component = {}
    result = []
    for members in components.values():
        if len(members) < 2:
            continue
        sorted_keys = sorted(members)
        digest_input = run_id + json.dumps(sorted_keys, ensure_ascii=False, separators=(",", ":"))
        group_id = hashlib.sha256(digest_input.encode("utf-8")).hexdigest()[:24]
        for key in members:
            key_to_component[key] = group_id
        result.append({
            "id": group_id,
            "member_keys": sorted_keys,
            "members": [{"pk": {field: items[key].get(field) for field in ITEM_PRIMARY_KEY_FIELDS}, "item": items[key]}
                        for key in sorted_keys],
            "links": [],
            "max_score": 0,
            "min_score": 100,
        })

    groups_by_id = {group["id"]: group for group in result}
    for pair in pairs:
        a_key, b_key = item_pk_tuple(pair["a"]), item_pk_tuple(pair["b"])
        group_id = key_to_component.get(a_key)
        if group_id is None or key_to_component.get(b_key) != group_id:
            continue
        group = groups_by_id[group_id]
        score = float(pair.get("score") or 0)
        group["max_score"] = max(group["max_score"], score)
        group["min_score"] = min(group["min_score"], score)
        group["links"].append({
            "pair_id": review_pair_id(pair),
            "score": score,
            "a_pk": {field: pair["a"].get(field) for field in ITEM_PRIMARY_KEY_FIELDS},
            "b_pk": {field: pair["b"].get(field) for field in ITEM_PRIMARY_KEY_FIELDS},
            "a_description": pair["a"].get("DESCRIPCION"),
            "b_description": pair["b"].get("DESCRIPCION"),
            "decision": pair.get("decision"),
            "saved_by": pair.get("saved_by"),
            "assignment": pair.get("assignment"),
        })
    for group in result:
        group["links"].sort(key=lambda link: (-link["score"], item_pk_tuple(link["a_pk"]), item_pk_tuple(link["b_pk"])))
    result.sort(key=lambda group: (-group["max_score"], -len(group["members"]), group["id"]))
    return result


def attach_group_decisions(run_id, groups):
    if not groups:
        return
    ids = [group["id"] for group in groups]
    states, histories = {}, {group_id: [] for group_id in ids}
    with sqlite3.connect(ITEM_REVIEW_DB) as db:
        for offset in range(0, len(ids), 900):
            batch = ids[offset:offset + 900]
            slots = ",".join("?" for _ in batch)
            for row in db.execute(
                f"SELECT group_id,source_group_id,decision,canonical_pk,saved_by,saved_at,members_json FROM item_group_decisions WHERE run_id=? AND source_group_id IN ({slots})",
                [run_id, *batch],
            ):
                source = row[1] or row[0]
                states.setdefault(source, []).append({"id": row[0], "decision": row[2], "canonical_pk": json.loads(row[3]) if row[3] else None,
                                  "saved_by": row[4], "saved_at": row[5], "members_json": row[6]})
            for row in db.execute(
                f"SELECT group_id,source_group_id,decision,canonical_pk,modified_by,modified_at,members_json FROM item_group_decision_audit WHERE run_id=? AND source_group_id IN ({slots}) ORDER BY id",
                [run_id, *batch],
            ):
                histories.setdefault(row[1] or row[0], []).append({
                    "decision": row[2], "canonical_pk": json.loads(row[3]) if row[3] else None,
                    "modified_by": row[4], "modified_at": row[5],
                    "member_pks": json.loads(row[6]) if row[6] else [],
                })
    for group in groups:
        # Only explicit same-item or skip decisions close members. Legacy manual
        # decisions were a routing suggestion, so make those members reviewable again.
        group["subgroups"] = [state for state in states.get(group["id"], []) if state["decision"] == "unify"]
        skipped = [state for state in states.get(group["id"], []) if state["decision"] == "skip"]
        group["skipped_members"] = [
            {"pk": pk, "saved_by": state["saved_by"], "saved_at": state["saved_at"]}
            for state in skipped for pk in json.loads(state["members_json"])
        ]
        closed_keys = {
            item_pk_tuple(pk)
            for state in group["subgroups"] + skipped
            for pk in json.loads(state["members_json"])
        }
        group["pending_keys"] = [member["pk"] for member in group["members"]
                                 if item_pk_tuple(member["pk"]) not in closed_keys]
        group["review"] = None
        group["audit_history"] = histories.get(group["id"], [])


def latest_empate_groups():
    """Grupos de artículos parecidos de la comparación más reciente de cada tipo,
    en el formato de `homologacion_web.representatives`. Solo lee."""
    with sqlite3.connect(ITEM_REVIEW_DB) as db:
        runs = db.execute("SELECT id, tipo, MAX(created_at) FROM comparison_runs WHERE state='completed' GROUP BY tipo ORDER BY tipo").fetchall()
    result, labels = [], []
    for run_id, tipo, created_at in runs:
        run = load_comparison_run(run_id)
        if run is None:
            continue
        groups = build_comparison_groups(run_id, run["results"], run.get("auto_same_threshold", 94))
        attach_group_decisions(run_id, groups)
        key = lambda pk: homologacion_web.item_key(pk.get("TIPO"), pk.get("SBS_SCC_CODIGO"), pk.get("SBS_CODIGO"), pk.get("CODIGO"))
        for group in groups:
            for subgroup in group["subgroups"]:
                master = key(subgroup["canonical_pk"]) if subgroup.get("canonical_pk") else None
                result.append((master, [key(pk) for pk in json.loads(subgroup["members_json"])]))
            if len(group["pending_keys"]) > 1:
                result.append((None, [key(pk) for pk in group["pending_keys"]]))
        labels.append(f"Tipo {tipo} del {created_at[8:10]}/{created_at[5:7]}/{created_at[:4]} ({run_id[:8]})")
    label = "la comparación de empates más reciente: " + ", ".join(labels) if labels else "ninguna comparación de empates (no hay)"
    return result, label


def merge_plan_action(transactions, stock, uso):
    """Sugerencia para la futura actualización de un artículo origen."""
    if stock:
        return "Trasladar el stock al maestro antes de dar de baja el origen"
    if uso == "P":
        return "Ya figura como USO=P: solo verificar"
    if transactions is None:
        return "Consultar transacciones antes de decidir"
    if transactions == 0:
        return "Dar de baja el origen: no tiene transacciones"
    return "Decidir si se reasigna su historial al maestro; luego dar de baja el origen"


def sql_key_tuple(pk):
    """Clave lista para pegar en un IN (...) de Oracle: CODIGO es numérico."""
    quote = lambda value: "'" + str(value if value is not None else "").replace("'", "''") + "'"
    codigo = str(pk.get("CODIGO") if pk.get("CODIGO") is not None else "")
    codigo = codigo if codigo.isdigit() else quote(codigo)
    return f"({quote(pk.get('TIPO'))},{quote(pk.get('SBS_SCC_CODIGO'))},{quote(pk.get('SBS_CODIGO'))},{codigo})"


def group_merge_plan_workbook(run_id, credentials=None, generated_by=None):
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill

    run = load_comparison_run(run_id)
    if run is None or run.get("state") != "completed":
        return None
    groups = build_comparison_groups(run_id, run["results"], run.get("auto_same_threshold", 94))
    attach_group_decisions(run_id, groups)
    # Uso y stock actuales de SIS.ITEMS (solo lectura). Si Oracle no responde,
    # el plan se genera igual y esas columnas quedan vacías.
    live, live_error = {}, None
    try:
        with oracle_connection(credentials) as connection:
            with connection.cursor() as cursor:
                cursor.arraysize = 5000
                cursor.execute("SELECT TIPO, SBS_SCC_CODIGO, SBS_CODIGO, CODIGO, USO, STOCK1, STOCK2 FROM SIS.ITEMS WHERE TIPO = :tipo", tipo=run["tipo"])
                for tipo, scc, sbs, codigo, uso, stock1, stock2 in cursor:
                    key = item_pk_tuple({"TIPO": tipo, "SBS_SCC_CODIGO": scc, "SBS_CODIGO": sbs, "CODIGO": codigo})
                    live[key] = {"uso": uso, "stock": (stock1 or 0) + (stock2 or 0)}
    except Exception as error:
        live_error = type(error).__name__
        log_event(f"plan de empates {run_id}: no se pudo leer SIS.ITEMS ({live_error})")
    mapping_headers = [
        "TIPO_ORIGEN", "SBS_SCC_CODIGO_ORIGEN", "SBS_CODIGO_ORIGEN", "CODIGO_ORIGEN",
        "DESCRIPCION_ORIGEN", "TIPO_MAESTRO", "SBS_SCC_CODIGO_MAESTRO",
        "SBS_CODIGO_MAESTRO", "CODIGO_MAESTRO", "DESCRIPCION_MAESTRO", "ACCION",
        "ID_COMPARACION", "ID_GRUPO", "ID_SUBGRUPO", "DECIDIDO_POR",
        "FECHA_DECISION", "PUNTAJE_SUBGRUPO",
        "TRANSACCIONES_ORIGEN", "TRANSACCIONES_MAESTRO", "TRANSACCIONES_CONSULTADAS_EL",
        "STOCK_ORIGEN_ACTUAL", "USO_ORIGEN_ACTUAL", "ACCION_SUGERIDA",
        "SECCION_ORIGEN", "SUBSECCION_ORIGEN", "SECCION_DEL_MAESTRO",
    ]
    names = load_section_names(credentials)
    block_headers = [*ITEM_PRIMARY_KEY_FIELDS, "DESCRIPCION", "SECCION", "SUBSECCION", "CLAVE_MAESTRO", "TRANSACCIONES", "STOCK_ACTUAL",
                     "USO_ACTUAL", "ACCION_SUGERIDA", "TUPLA_SQL"]
    skipped_headers = [*ITEM_PRIMARY_KEY_FIELDS, "DESCRIPCION", "SECCION", "SUBSECCION", "MARCADO_POR", "FECHA_DECISION", "ID_GRUPO", "ID_COMPARACION"]
    checked_at, _checked_by, transaction_counts = load_item_transactions(run_id)

    def transaction_total(pk):
        info = item_transactions(checked_at, transaction_counts, pk)
        return info["count"] if info else None
    pending_headers = [
        "ARTICULOS_CONFIRMADOS", "ARTICULOS_DEL_SUBGRUPO",
        "DECIDIDO_POR", "FECHA_DECISION", "ID_COMPARACION", "ID_GRUPO", "ID_SUBGRUPO",
    ]
    mapping_rows, pending_rows, block_rows, skipped_rows = [], [], [], []
    for group in groups:
        items_by_key = {item_pk_tuple(member["pk"]): member["item"] for member in group["members"]}
        for skipped in group.get("skipped_members", []):
            item = items_by_key.get(item_pk_tuple(skipped["pk"]), {})
            skipped_rows.append([*(skipped["pk"].get(field) for field in ITEM_PRIMARY_KEY_FIELDS), item.get("DESCRIPCION"),
                                 *section_label(skipped["pk"], names), skipped.get("saved_by"), skipped.get("saved_at"), group["id"], run_id])
        for review in group.get("subgroups", []):
            if review.get("decision") != "unify":
                continue
            selected_keys = {item_pk_tuple(pk) for pk in json.loads(review["members_json"])}
            selected_members = [member for member in group["members"] if item_pk_tuple(member["pk"]) in selected_keys]
            canonical_tuple = item_pk_tuple(review["canonical_pk"]) if isinstance(review.get("canonical_pk"), dict) else None
            canonical_member = next((member for member in selected_members if item_pk_tuple(member["pk"]) == canonical_tuple), None)
            if canonical_member is None:
                descriptions = []
                for member in selected_members:
                    key_text = " / ".join(f"{field}={member['pk'].get(field) or ''}" for field in ITEM_PRIMARY_KEY_FIELDS)
                    descriptions.append(f"{member['item'].get('DESCRIPCION') or 'Sin descripción'} [{key_text}]")
                member_summary = " · ".join(descriptions)
                pending_rows.append([
                    len(selected_members), member_summary, review.get("saved_by"),
                    review.get("saved_at"), run_id, group["id"], review["id"],
                ])
                continue
            canonical = canonical_member["item"]
            subgroup_scores = [
                float(link["score"]) for link in group["links"]
                if item_pk_tuple(link["a_pk"]) in selected_keys and item_pk_tuple(link["b_pk"]) in selected_keys
            ]
            subgroup_score = max(subgroup_scores, default=0)
            for member in selected_members:
                if item_pk_tuple(member["pk"]) == canonical_tuple:
                    continue
                source = member["item"]
                origin_live = live.get(item_pk_tuple(member["pk"]), {})
                origin_transactions = transaction_total(member["pk"])
                action = merge_plan_action(origin_transactions, origin_live.get("stock"), origin_live.get("uso"))
                block_rows.append([*(member["pk"].get(field) for field in ITEM_PRIMARY_KEY_FIELDS), source.get("DESCRIPCION"),
                                   *section_label(member["pk"], names), "/".join(str(canonical_member["pk"].get(field) or "") for field in ITEM_PRIMARY_KEY_FIELDS),
                                   origin_transactions, origin_live.get("stock"), origin_live.get("uso"), action,
                                   sql_key_tuple(member["pk"])])
                values = list(source.get(field) for field in ITEM_PRIMARY_KEY_FIELDS)
                values.append(source.get("DESCRIPCION"))
                values.extend(canonical.get(field) for field in ITEM_PRIMARY_KEY_FIELDS)
                values.extend([canonical.get("DESCRIPCION"), "EMPATAR CON MAESTRO", run_id, group["id"], review["id"],
                               review.get("saved_by"), review.get("saved_at"), subgroup_score,
                               origin_transactions, transaction_total(canonical_member["pk"]), checked_at,
                               origin_live.get("stock"), origin_live.get("uso"), action,
                               *section_label(member["pk"], names), section_label(canonical_member["pk"], names)[0]])
                mapping_rows.append(values)

    workbook = Workbook()
    summary = workbook.active
    summary.title = "Resumen"
    mapping_sheet = workbook.create_sheet("Empates a realizar")
    block_sheet = workbook.create_sheet("Claves a dar de baja")
    pending_sheet = workbook.create_sheet("Pendientes de maestro")
    skipped_sheet = workbook.create_sheet("No empatables")
    header_fill = PatternFill("solid", fgColor="1F4E78")
    title_fill = PatternFill("solid", fgColor="176B55")
    for sheet, title, instruction, headers, rows in (
        (mapping_sheet, "PLAN DE EMPATES · REQUIERE REVISIÓN TÉCNICA",
         "Cada fila indica qué artículo origen se debe asociar a la clave del maestro. Este reporte no ejecuta cambios en Oracle.", mapping_headers, mapping_rows),
        (block_sheet, "CLAVES DE ARTÍCULOS ORIGEN A DAR DE BAJA",
         "Una fila por artículo origen. TUPLA_SQL se puede pegar en un IN (...) sobre (TIPO, SBS_SCC_CODIGO, SBS_CODIGO, CODIGO). Revisar stock y transacciones antes de actualizar.", block_headers, block_rows),
        (pending_sheet, "SUBGRUPOS PENDIENTES DE ARTÍCULO MAESTRO",
         "Confirma el artículo que se conservará en cada subgrupo antes de preparar todos los empates.", pending_headers, pending_rows),
        (skipped_sheet, "ARTÍCULOS MARCADOS COMO NO EMPATABLES",
         "Artículos que una persona revisó y decidió no empatar con los demás de su grupo. No se deben dar de baja por este motivo.", skipped_headers, skipped_rows),
    ):
        sheet.sheet_view.showGridLines = False
        sheet.append([title])
        sheet.merge_cells(start_row=1, start_column=1, end_row=1, end_column=len(headers))
        sheet.append([instruction])
        sheet.merge_cells(start_row=2, start_column=1, end_row=2, end_column=len(headers))
        sheet.append(headers)
        sheet.row_dimensions[1].height = 28
        sheet.row_dimensions[2].height = 34
        sheet.row_dimensions[3].height = 42
        sheet[1][0].font = Font(bold=True, size=15, color="FFFFFF")
        sheet[1][0].fill = title_fill
        sheet[2][0].font = Font(italic=True, color="365854")
        sheet[2][0].alignment = Alignment(wrap_text=True, vertical="center")
        for cell in sheet[3]:
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = header_fill
            cell.alignment = Alignment(wrap_text=True, vertical="center")
        for column_index, header in enumerate(headers, 1):
            if header.endswith("_MAESTRO") and not header.startswith("TRANSACCIONES"):
                sheet.cell(row=3, column=column_index).fill = PatternFill("solid", fgColor="176B55")
        for row_values in rows:
            row_index = sheet.max_row + 1
            for column_index, value in enumerate(row_values, 1):
                cell = sheet.cell(row=row_index, column=column_index, value=value)
                header = headers[column_index - 1]
                cell.alignment = Alignment(vertical="top", wrap_text=header.startswith(("DESCRIPCION", "ARTICULOS_DEL")))
                if header.endswith("_MAESTRO") and not header.startswith("TRANSACCIONES"):
                    cell.fill = PatternFill("solid", fgColor="EAF6EF")
                text_columns = {*(f"{field}_{side}" for field in ITEM_PRIMARY_KEY_FIELDS for side in ("ORIGEN", "MAESTRO")),
                                *ITEM_PRIMARY_KEY_FIELDS, "ID_COMPARACION", "ID_GRUPO", "ID_SUBGRUPO", "CLAVE_MAESTRO", "TUPLA_SQL"}
                if header in text_columns and value is not None:
                    cell.value = str(value)
                    cell.number_format = "@"
                if header == "PUNTAJE_SUBGRUPO":
                    cell.number_format = '0.0"%"'
                force_text_cell(cell)
            long_text = max((len(str(value)) for value in row_values if value is not None), default=0)
            sheet.row_dimensions[row_index].height = min(120, max(34, 15 * ((long_text + 89) // 90)))
        sheet.freeze_panes = "A4"
        sheet.auto_filter.ref = f"A3:{excel_column(len(headers))}{max(3, sheet.max_row)}"
    widths = {"DESCRIPCION": 42, "SECCION": 34, "SUBSECCION": 34, "ARTICULOS_DEL_SUBGRUPO": 90, "ID_COMPARACION": 35, "ACCION_SUGERIDA": 50, "ACCION": 24, "TUPLA_SQL": 26}
    for sheet, headers in ((mapping_sheet, mapping_headers), (block_sheet, block_headers), (pending_sheet, pending_headers), (skipped_sheet, skipped_headers)):
        for column_index, header in enumerate(headers, 1):
            width = next((value for prefix, value in widths.items() if header.startswith(prefix)), max(14, min(27, len(header) + 4)))
            sheet.column_dimensions[excel_column(column_index)].width = width
    no_transactions = sum(1 for row in block_rows if row[block_headers.index("TRANSACCIONES")] == 0)
    with_stock = sum(1 for row in block_rows if row[block_headers.index("STOCK_ACTUAL")])
    already_passive = sum(1 for row in block_rows if row[block_headers.index("USO_ACTUAL")] == "P")
    summary.sheet_view.showGridLines = False
    summary_rows = [
        [f"PLAN DE EMPATES · SIS.ITEMS TIPO {run['tipo']}"],
        ["Reporte de apoyo para preparar la actualización en Oracle. No ejecuta cambios."],
        [],
        ["Comparación", run_id],
        ["Generado el", time.strftime("%Y-%m-%d %H:%M:%S")],
        ["Generado por", generated_by or ""],
        ["Transacciones consultadas el", checked_at[:10] if checked_at else "Sin consultar"],
        ["Uso y stock de SIS.ITEMS", "Leídos al generar el reporte" if not live_error else "No disponibles: no se pudo leer SIS.ITEMS"],
        [],
        ["Artículos origen a empatar", len(block_rows)],
        ["  · sin transacciones", no_transactions],
        ["  · con stock actual", with_stock],
        ["  · ya con USO = P", already_passive],
        ["Subgrupos pendientes de maestro", len(pending_rows)],
        ["Artículos marcados como no empatables", len(skipped_rows)],
        [],
        ["Nota", "USO = A / P se interpreta como activo / pasivo a partir de los datos; confirmar con el administrador de SIS antes de usarlo para dar de baja."],
    ]
    for row in summary_rows:
        summary.append(row)
        for cell in summary[summary.max_row]:
            force_text_cell(cell)
    summary["A1"].font = Font(bold=True, size=15, color="FFFFFF")
    summary["A1"].fill = title_fill
    summary.merge_cells("A1:B1")
    summary["A2"].font = Font(italic=True, color="365854")
    for row in summary.iter_rows(min_row=4):
        row[0].font = Font(bold=True, color="17393C")
    summary.column_dimensions["A"].width = 40
    summary.column_dimensions["B"].width = 100
    mapping_sheet.page_setup.orientation = "landscape"
    pending_sheet.page_setup.orientation = "landscape"
    pending_sheet.page_setup.fitToWidth = 1
    stream = BytesIO()
    workbook.save(stream)
    return stream.getvalue()


def attach_decision_audit(pairs):
    if not pairs:
        return
    ids = [review_pair_id(pair) for pair in pairs]
    history = {key: [] for key in ids}
    with sqlite3.connect(ITEM_REVIEW_DB) as db:
        for offset in range(0, len(ids), 900):
            batch = ids[offset:offset + 900]
            slots = ",".join("?" for _ in batch)
            rows = db.execute(
                f"SELECT pair_id, decision, keep_side, canonical_pk, modified_by, modified_at FROM item_decision_audit WHERE pair_id IN ({slots}) ORDER BY id",
                batch,
            )
            for key, decision, keep, canonical, user, modified_at in rows:
                history.setdefault(key, []).append({
                    "decision": decision, "keep": keep,
                    "canonical_pk": json.loads(canonical) if canonical else None,
                    "modified_by": user, "modified_at": modified_at,
                })
    for pair in pairs:
        pair["audit_history"] = history.get(review_pair_id(pair), [])


def create_comparison_run(run_id, tipo, threshold, auto_same_threshold, username, created_at=None):
    now = created_at or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    with sqlite3.connect(ITEM_REVIEW_DB) as db:
        db.execute("INSERT INTO comparison_runs (id,tipo,threshold,auto_same_threshold,state,created_by,created_at) VALUES (?,?,?,?,'queued',?,?)",
                   (run_id, tipo, threshold, auto_same_threshold, username, now))


def update_comparison_run(run_id, state, rows_processed=None, error=None):
    with sqlite3.connect(ITEM_REVIEW_DB) as db:
        db.execute("UPDATE comparison_runs SET state=?,rows_processed=COALESCE(?,rows_processed),error=? WHERE id=?",
                   (state, rows_processed, error, run_id))


def persist_comparison_results(run_id, pairs, row_count, candidate_count):
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    with sqlite3.connect(ITEM_REVIEW_DB) as db:
        db.executemany(
            "INSERT INTO comparison_candidates (run_id,ordinal,pair_id,score,item_a,item_b) VALUES (?,?,?,?,?,?)",
            [(run_id, index, review_pair_id(pair), pair["score"],
              json.dumps(pair["a"], ensure_ascii=False), json.dumps(pair["b"], ensure_ascii=False))
             for index, pair in enumerate(pairs)],
        )
        db.execute("UPDATE comparison_runs SET state='completed',completed_at=?,rows_processed=?,candidate_count=?,retained_count=? WHERE id=?",
                   (now, row_count, candidate_count, len(pairs), run_id))


def comparison_run_list(username, can_manage):
    with sqlite3.connect(ITEM_REVIEW_DB) as db:
        db.row_factory = sqlite3.Row
        # Sin asignaciones: cualquier usuario Oracle ve las comparaciones completadas;
        # solo el responsable ve además las que están en curso o fallaron.
        if not can_manage:
            return [dict(row) for row in db.execute(
                "SELECT id,tipo,threshold,state,created_by,created_at,completed_at,rows_processed,candidate_count,retained_count,error FROM comparison_runs WHERE state='completed' ORDER BY created_at DESC LIMIT 100"
            )]
        return [dict(row) for row in db.execute(
            "SELECT id,tipo,threshold,state,created_by,created_at,completed_at,rows_processed,candidate_count,retained_count,error FROM comparison_runs WHERE state!='deleted' ORDER BY created_at DESC LIMIT 100"
        )]


def comparison_run_state(run_id):
    with sqlite3.connect(ITEM_REVIEW_DB) as db:
        row = db.execute("SELECT state FROM comparison_runs WHERE id=?", (run_id,)).fetchone()
    return row[0] if row else None


def delete_comparison_run(run_id, username):
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    with sqlite3.connect(ITEM_REVIEW_DB) as db:
        cursor = db.execute("UPDATE comparison_runs SET state='deleted',deleted_by=?,deleted_at=? WHERE id=? AND state='completed'",
                            (username, now, run_id))
        if cursor.rowcount != 1:
            return False
        db.execute("INSERT INTO comparison_run_audit (run_id,action,modified_by,modified_at) VALUES (?,'deleted',?,?)",
                   (run_id, username, now))
    return True


def load_comparison_run(run_id):
    with sqlite3.connect(ITEM_REVIEW_DB) as db:
        db.row_factory = sqlite3.Row
        run = db.execute("SELECT * FROM comparison_runs WHERE id=?", (run_id,)).fetchone()
        if not run:
            return None
        result = dict(run)
        if result["state"] == "deleted":
            return None
        if result["state"] == "completed":
            rows = db.execute("SELECT score,item_a,item_b FROM comparison_candidates WHERE run_id=? ORDER BY ordinal", (run_id,))
            result["results"] = [{"score": score, "a": json.loads(item_a), "b": json.loads(item_b)}
                                 for score, item_a, item_b in rows]
            refresh_pair_decisions(result["results"])
        else:
            result["results"] = []
    return result


def load_run_pair(run_id, ordinal):
    with sqlite3.connect(ITEM_REVIEW_DB) as db:
        row = db.execute("SELECT c.score,c.item_a,c.item_b FROM comparison_candidates c JOIN comparison_runs r ON r.id=c.run_id WHERE c.run_id=? AND c.ordinal=? AND r.state='completed'", (run_id, ordinal)).fetchone()
    if not row:
        return None
    pair = {"score": row[0], "a": json.loads(row[1]), "b": json.loads(row[2])}
    refresh_pair_decisions([pair])
    return pair




def save_item_decision(pair, decision, keep, run_id):
    if decision not in ("pending", "same", "different") or (decision == "same" and keep not in ("a", "b")) or (decision != "same" and keep not in (None, "")):
        raise ValueError("Selecciona pendiente, mismo artículo o artículos diferentes; si es el mismo, elige la clave que se conservará.")
    canonical = {field: pair[keep][field] for field in ITEM_PRIMARY_KEY_FIELDS} if decision == "same" else None
    record = {
        "decision": decision,
        "keep": keep if decision == "same" else None,
        "canonical_pk": canonical,
        "price_difference": calculate_price_difference(pair),
        "saved_by": getattr(request_context, "username", "desconocido"),
        "saved_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    with items_review_lock:
        with sqlite3.connect(ITEM_REVIEW_DB) as db:
            db.execute("""INSERT INTO item_decisions
                (pair_id, decision, keep_side, canonical_pk, saved_by, saved_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(pair_id) DO UPDATE SET decision=excluded.decision,
                keep_side=excluded.keep_side, canonical_pk=excluded.canonical_pk,
                saved_by=excluded.saved_by, saved_at=excluded.saved_at""",
                (review_pair_id(pair), decision, record["keep"],
                 json.dumps(canonical, ensure_ascii=False) if canonical else None,
                 record["saved_by"], record["saved_at"]))
            db.execute("""INSERT INTO item_decision_audit
                (run_id,pair_id,decision,keep_side,canonical_pk,modified_by,modified_at)
                VALUES (?,?,?,?,?,?,?)""",
                (run_id, review_pair_id(pair), decision, record["keep"],
                 json.dumps(canonical, ensure_ascii=False) if canonical else None,
                 record["saved_by"], record["saved_at"]))
    return record


def run_items_compare(job_id, tipo, threshold, expected_rows, output_dir, credentials):
    global items_compare_running
    started = time.monotonic()
    persisted = False
    parquet_dir = output_dir / "parquet"
    parquet_dir.mkdir(parents=True, exist_ok=True)
    env = {
        **os.environ,
        "ORACLE_SCHEMA": "SIS",
        "ORACLE_TABLE": "ITEMS",
        "ORACLE_FILTER_COLUMN": "TIPO",
        "ORACLE_FILTER_VALUE": tipo,
        "ORACLE_MAX_ROWS": "all",
        "ORACLE_FETCH_ARRAY_SIZE": "1000",
        "EXPORT_PROGRESS": "1",
        "PARQUET_OUTPUT_DIR": str(parquet_dir),
        "ORACLE_USER": credentials[0], "ORACLE_PASSWORD": credentials[1],
    }
    try:
        with items_jobs_lock:
            items_compare_jobs[job_id]["state"] = "reading"
        update_comparison_run(job_id, "reading")
        process = subprocess.Popen(
            ["bash", str(PROBE)], cwd=ROOT, env=env,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, bufsize=1,
        )
        output_tail = ""
        for line in process.stdout:
            output_tail = (output_tail + line)[-MAX_OUTPUT:]
            progress = PROGRESS_RE.search(line)
            if progress:
                with items_jobs_lock:
                    export_state = progress.group(3)
                    if export_state == "completed":
                        export_state = "reading"
                    items_compare_jobs[job_id].update({
                        "rows_processed": int(progress.group(1)),
                        "current_batch": int(progress.group(2)),
                        "state": export_state,
                    })
        return_code = process.wait()
        exported = EXPORT_RE.search(output_tail)
        verified = VERIFY_RE.search(output_tail)
        parquet_file = parquet_dir / "part-00001.parquet"
        if return_code != 0 or not exported or not verified or not parquet_file.is_file():
            raise RuntimeError("Falló la extracción Zig o la verificación Parquet.")
        with items_jobs_lock:
            items_compare_jobs[job_id].update({"state": "comparing", "rows_processed": int(exported.group(3))})
        update_comparison_run(job_id, "comparing", int(exported.group(3)))
        import pyarrow.parquet as pq
        columns = list(dict.fromkeys((*ITEM_PRIMARY_KEY_FIELDS, "DESCRIPCION", "UNIDAD", "ESTADO", "STOCK1", "STOCK2", "STOCK_COMPROMETIDO", "COSTO_PROMEDIO", "PRECIO_DE_VENTA")))
        records = pq.read_table(parquet_file, columns=columns).to_pylist()
        # Antes de comparar se toma la foto de transacciones: solo entran los
        # artículos con movimientos desde el corte; el resto va al listado aparte.
        with items_jobs_lock:
            items_compare_jobs[job_id]["state"] = "transactions"
            created_by = items_compare_jobs[job_id].get("created_by", "desconocido")
        update_comparison_run(job_id, "transactions")
        try:
            counts = query_item_transactions(tipo, credentials)
        except oracledb.Error as error:
            log_event(f"comparación {job_id}: no se pudo consultar SIS.TRANSACCIONES ({type(error).__name__})")
            raise ValueError("No se pudo consultar SIS.TRANSACCIONES para separar los artículos inactivos; vuelve a intentarlo.") from error
        cutoff = activity_cutoff()
        active, inactive = split_inactive_items(records, counts, cutoff)
        store_excluded_items(job_id, inactive, cutoff, len(active))
        with items_jobs_lock:
            items_compare_jobs[job_id].update({"state": "comparing", "activity_cutoff": cutoff.isoformat(),
                                               "compared_count": len(active), "excluded_count": len(inactive),
                                               "donation_count": donation_count(inactive)})
        update_comparison_run(job_id, "comparing")
        pairs, candidate_count = compare_item_records(active, threshold)
        persist_comparison_results(job_id, pairs, len(records), candidate_count)
        persisted = True
        try:
            store_item_transactions(job_id, counts, created_by)
        except sqlite3.Error as error:
            # La comparación sirve igual sin la foto; se puede consultar después.
            log_event(f"comparación {job_id}: no se pudo guardar la foto de transacciones ({type(error).__name__})")
        pairs = attach_item_decisions(pairs)
        attach_decision_audit(pairs)
        shutil.rmtree(output_dir, ignore_errors=True)
        with items_jobs_lock:
            items_compare_jobs[job_id].update({
                "state": "completed",
                "rows_processed": len(records),
                "candidate_count": candidate_count,
                "retained_count": len(pairs),
                "results": pairs,
                "elapsed_ms": round((time.monotonic() - started) * 1000),
            })
    except Exception as exc:
        shutil.rmtree(output_dir, ignore_errors=True)
        message = str(exc) if isinstance(exc, ValueError) else "No se pudo completar la comparación de descripciones."
        log_event(f"comparación {job_id} interrumpida: {type(exc).__name__}")
        if persisted:
            # Los resultados ya están guardados como comparación completada: se
            # descarta la copia en memoria y el estado se lee desde SQLite.
            with items_jobs_lock:
                items_compare_jobs.pop(job_id, None)
        else:
            with items_jobs_lock:
                if job_id in items_compare_jobs:
                    items_compare_jobs[job_id].update({"state": "failed", "error": message})
            update_comparison_run(job_id, "failed", error=message)
    finally:
        with items_jobs_lock:
            items_compare_running = False


def validate_oracle_login(username, password):
    host, sid = os.environ.get("ORACLE_HOST", ""), os.environ.get("ORACLE_SID", "")
    if not host or not sid or not username or not password:
        return False
    dsn = oracledb.makedsn(host, int(os.environ.get("ORACLE_PORT", "1521")), sid=sid)
    try:
        with oracledb.connect(user=username, password=password, dsn=dsn):
            return True
    except Exception:
        return False


def session_for(handler):
    cookie = handler.headers.get("Cookie", "")
    match = re.search(r"(?:^|;\s*)zig_session=([A-Za-z0-9_-]{40,60})(?:;|$)", cookie)
    if not match:
        return None, None
    token = match.group(1)
    with sessions_lock:
        session = sessions.get(token)
        if session and session["expires_at"] > time.time():
            session["expires_at"] = time.time() + SESSION_TTL
            return token, session
        sessions.pop(token, None)
    return None, None


class BoundedServer(ThreadingHTTPServer):
    """Servidor con tope de conexiones simultáneas; `lan` es la configuración
    LAN del listener o None para el de loopback."""
    daemon_threads = True

    def __init__(self, address, handler, lan=None):
        super().__init__(address, handler)
        self.lan = lan
        self.slots = threading.BoundedSemaphore(MAX_CONNECTIONS)
        if lan and lan["tls"]:
            # El handshake se hace en el hilo de la conexión, con timeout,
            # para que un cliente lento no bloquee el accept.
            self.socket = lan["tls"].wrap_socket(self.socket, server_side=True, do_handshake_on_connect=False)

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()

    def handle_error(self, request, client_address):
        # Handshakes fallidos, timeouts y cortes del cliente no son errores del servidor.
        if isinstance(sys.exc_info()[1], OSError):
            return
        super().handle_error(request, client_address)


class Handler(BaseHTTPRequestHandler):
    server_version = "OracleParquetProbe/1.0"
    timeout = REQUEST_TIMEOUT_SECONDS

    def setup(self):
        if isinstance(self.request, ssl.SSLSocket):
            self.request.settimeout(self.timeout)
            self.request.do_handshake()
        super().setup()

    def send_response(self, code, message=None):
        self.response_started = True
        super().send_response(code, message)

    def guarded(self, handler):
        """Convierte cualquier excepción no prevista en una respuesta de error
        en vez de cortar la conexión sin respuesta."""
        self.response_started = False
        try:
            handler()
        except OSError:
            raise
        except Exception as error:
            log_event(f"error no controlado en {self.command} {urlsplit(self.path).path}: {type(error).__name__}")
            if self.response_started:
                raise
            if isinstance(error, sqlite3.Error):
                self.send_json(503, {"error": "No se pudo acceder a la base de revisión. Inténtalo de nuevo."})
            else:
                self.send_json(500, {"error": "Ocurrió un error interno al procesar la solicitud."})

    def do_GET(self):
        self.guarded(self.handle_get)

    def do_POST(self):
        self.guarded(self.handle_post)

    def do_DELETE(self):
        self.guarded(self.handle_delete)

    def cookie_flags(self):
        return "HttpOnly; SameSite=Strict; Path=/" + ("; Secure" if self.server.lan and self.server.lan["tls"] else "")

    def log_message(self, _format, *_args):
        # Evita guardar rutas/errores de los trabajos en logs innecesarios.
        return

    def send_json(self, status, value):
        payload = json.dumps(value, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(payload)

    def valid_local_request(self):
        host = self.headers.get("Host", "")
        lan = self.server.lan
        try:
            client = ipaddress.ip_address(self.client_address[0])
        except ValueError:
            return False
        if lan:
            allowed_hosts = {f"{lan['host']}:{PORT}"}
            allowed_origins = {f"{lan['scheme']}://{lan['host']}:{PORT}"}
            if not any(client in network for network in lan["networks"]):
                return False
        else:
            allowed_hosts = {f"{LOCAL_HOST}:{PORT}", f"localhost:{PORT}"}
            allowed_origins = {f"http://{LOCAL_HOST}:{PORT}", f"http://localhost:{PORT}"}
            if not client.is_loopback:
                return False
        if host not in allowed_hosts:
            return False
        origin = self.headers.get("Origin")
        return not origin or origin in allowed_origins

    def handle_get(self):
        if not self.valid_local_request():
            self.send_error(403)
            return
        path = unquote(urlsplit(self.path).path)
        if path in ("/login", "/login.html") or path.startswith("/css/"):
            if path == "/login":
                path = "/login.html"
        else:
            _token, session = session_for(self)
            if not session:
                # Las descargas son navegaciones del navegador: se redirigen al
                # login en vez de mostrar el JSON de error.
                if path.startswith("/api/") and self.headers.get("Sec-Fetch-Mode") != "navigate":
                    self.send_json(401, {"error": "Inicia sesión con tu usuario Oracle."})
                else:
                    self.send_response(302)
                    self.send_header("Location", "/login")
                    self.end_headers()
                return
            request_context.credentials = session["credentials"]
            request_context.username = session["username"]
        if path.startswith("/api/"):
            comparison_get = (
                path in ("/api/v1/session", "/api/v1/items/types", "/api/v1/items/compare/runs")
                or re.fullmatch(r"/api/v1/items/compare/[0-9a-f]{32}(?:/groups|/merge-plan|/blocking-report|/pending-groups|/inactive-items)?", path)
            )
            if path.startswith("/api/v1/homologacion/"):
                self.homologation_get(path)
                return
            if not comparison_get:
                self.send_json(404, {"error": "Esta aplicación está habilitada solo para comparar descripciones."})
                return
        if path == "/api/v1/items/compare/runs":
            try:
                username = request_context.username
                can_manage = username.casefold() == COMPARISON_RUNNER_USER
                self.send_json(200, {"runs": comparison_run_list(username, can_manage)})
            except sqlite3.Error:
                self.send_json(503, {"error": "No se pudo leer el historial de comparaciones."})
            return
        if path == "/api/v1/session":
            can_manage = request_context.username.casefold() == COMPARISON_RUNNER_USER
            self.send_json(200, {
                "username": request_context.username,
                "can_run_comparisons": can_manage,
                "can_delete_comparisons": can_manage,
            })
            return
        groups_match = re.fullmatch(r"/api/v1/items/compare/([0-9a-f]{32})/groups", path)
        if groups_match:
            query = parse_qs(urlsplit(self.path).query)
            try:
                page = int(query.get("page", ["1"])[0])
            except ValueError:
                page = 0
            decision_filter = query.get("decision", ["pending"])[0]
            if decision_filter not in ("pending", "unify", "skip", "manual", "all"):
                decision_filter = "pending"
            search = query.get("q", [""])[0][:100]
            focus_group = query.get("group", [""])[0]
            if focus_group and not re.fullmatch(r"[0-9a-f]{24}", focus_group):
                self.send_json(400, {"error": "El grupo solicitado no es válido."})
                return
            section = query.get("section", [""])[0]
            subsection = query.get("subsection", [""])[0]
            if not re.fullmatch(r"(mixed|[0-9A-Za-z]{1,6})?", section):
                self.send_json(400, {"error": "La sección solicitada no es válida."})
                return
            # La subsección solo tiene sentido dentro de una sección concreta.
            if not re.fullmatch(r"([0-9A-Za-z]{1,6})?", subsection) or (subsection and section in ("", "mixed")):
                self.send_json(400, {"error": "La subsección solicitada no es válida."})
                return
            self.items_compare_groups(groups_match.group(1), page, decision_filter, search, focus_group or None, section, subsection)
            return
        pending_match = re.fullmatch(r"/api/v1/items/compare/([0-9a-f]{32})/pending-groups", path)
        if pending_match:
            if request_context.username.casefold() != COMPARISON_RUNNER_USER:
                self.send_json(403, {"error": "Solo la cuenta responsable puede descargar el reporte de grupos pendientes."})
                return
            contents = pending_groups_workbook(pending_match.group(1), request_context.credentials, request_context.username)
            if contents is None:
                self.send_json(404, {"error": "La comparación no está disponible."})
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
            self.send_header("Content-Disposition", f"attachment; filename=SIS_ITEMS_GRUPOS_PENDIENTES_{pending_match.group(1)}.xlsx")
            self.send_header("Content-Length", str(len(contents)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(contents)
            return
        inactive_match = re.fullmatch(r"/api/v1/items/compare/([0-9a-f]{32})/inactive-items", path)
        if inactive_match:
            if request_context.username.casefold() != COMPARISON_RUNNER_USER:
                self.send_json(403, {"error": "Solo la cuenta responsable puede descargar el listado de artículos fuera de la comparación."})
                return
            contents, problem = inactive_items_workbook(inactive_match.group(1), request_context.credentials, request_context.username)
            if contents is None:
                self.send_json(404 if problem == "La comparación no está disponible." else 409, {"error": problem})
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
            self.send_header("Content-Disposition", f"attachment; filename=SIS_ITEMS_FUERA_DE_COMPARACION_{inactive_match.group(1)}.xlsx")
            self.send_header("Content-Length", str(len(contents)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(contents)
            return
        blocking_match = re.fullmatch(r"/api/v1/items/compare/([0-9a-f]{32})/blocking-report", path)
        if blocking_match:
            if request_context.username.casefold() != COMPARISON_RUNNER_USER:
                self.send_json(403, {"error": "Solo la cuenta responsable puede descargar el reporte de candidatos a bloqueo."})
                return
            try:
                contents, problem = blocking_report_workbook(blocking_match.group(1), request_context.credentials)
            except oracledb.Error:
                self.send_json(503, {"error": "No se pudo leer SIS.ITEMS con tu usuario Oracle."})
                return
            if contents is None:
                self.send_json(409, {"error": problem})
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
            self.send_header("Content-Disposition", f"attachment; filename=SIS_ITEMS_CANDIDATOS_BLOQUEO_{blocking_match.group(1)}.xlsx")
            self.send_header("Content-Length", str(len(contents)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(contents)
            return
        merge_plan_match = re.fullmatch(r"/api/v1/items/compare/([0-9a-f]{32})/merge-plan", path)
        if merge_plan_match:
            if request_context.username.casefold() != COMPARISON_RUNNER_USER:
                self.send_json(403, {"error": "Solo la cuenta responsable puede descargar el plan de empates."})
                return
            contents = group_merge_plan_workbook(merge_plan_match.group(1), request_context.credentials, request_context.username)
            if contents is None:
                self.send_json(404, {"error": "La comparación no está disponible."})
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
            self.send_header("Content-Disposition", f"attachment; filename=SIS_ITEMS_PLAN_EMPATES_{merge_plan_match.group(1)}.xlsx")
            self.send_header("Content-Length", str(len(contents)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(contents)
            return
        if path == "/api/v1/items/types":
            self.catalog_item_types()
            return
        match = re.fullmatch(r"/api/v1/items/compare/([0-9a-f]{32})", path)
        if match:
            query = parse_qs(urlsplit(self.path).query)
            page_raw = query.get("page", ["1"])[0]
            try:
                page = int(page_raw)
            except ValueError:
                page = 0
            filters = {field: query.get(f"f_{field}", [""])[0][:80].strip()
                       for field in ITEM_PRIMARY_KEY_FIELDS}
            decision_filter = query.get("decision", [""])[0]
            filters["decision"] = decision_filter if decision_filter in ("all", "pending", "same", "different") else "pending"
            self.items_compare_status(match.group(1), page, filters)
            return
        if path in ("/", "/items/compare", "/items/review", "/items-compare.html"):
            path = "/items-compare.html"
        elif path in ("/homologacion", "/homologacion.html"):
            path = "/homologacion.html"
        elif path in ("/ayuda", "/ayuda.html"):
            path = "/ayuda.html"
        elif path in ("/probe", "/probe.html", "/items", "/items.html", "/index.html"):
            self.send_response(302)
            self.send_header("Location", "/items/compare")
            self.end_headers()
            return
        elif path.endswith(".html") and path != "/login.html":
            self.send_error(404)
            return
        candidate = (WEB / path.lstrip("/")).resolve()
        if WEB.resolve() not in candidate.parents or not candidate.is_file():
            self.send_error(404)
            return
        guessed_type = mimetypes.guess_type(candidate.name)[0] or "application/octet-stream"
        content_type = f"{guessed_type}; charset=utf-8" if guessed_type.startswith(("text/", "application/javascript")) else guessed_type
        payload = candidate.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(payload)

    def homologation_get(self, path):
        """Lecturas de la validación SGH – CUDIM. Solo SQLite; no usa Oracle."""
        query = parse_qs(urlsplit(self.path).query)
        username = request_context.username
        is_admin = username.casefold() == COMPARISON_RUNNER_USER
        if path == "/api/v1/homologacion/summary":
            self.send_json(200, {**homologacion_web.summary(), "username": username, "is_admin": is_admin})
        elif path == "/api/v1/homologacion/items":
            try:
                page = int(query.get("page", ["1"])[0])
            except ValueError:
                page = 1
            state = query.get("estado", ["por_revisar"])[0]
            if state not in homologacion_web.STATES:
                self.send_json(400, {"error": "El estado solicitado no es válido."})
                return
            self.send_json(200, homologacion_web.list_items(state, query.get("q", [""])[0], page, username, is_admin))
        elif path == "/api/v1/homologacion/cudim":
            self.send_json(200, {"results": homologacion_web.search_catalog(query.get("q", [""])[0])})
        elif path == "/api/v1/homologacion/pendientes-por-seccion":
            # Para repartir el trabajo: cualquier usuario con sesión puede descargarlo.
            groups, label = latest_empate_groups()
            contents = homologacion_web.pending_by_section_workbook(username, load_section_names(), groups, label)
            if contents is None:
                self.send_json(404, {"error": "Todavía no hay una homologación publicada."})
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
            self.send_header("Content-Disposition", "attachment; filename=HOMOLOGACION_PENDIENTES_POR_SECCION.xlsx")
            self.send_header("Content-Length", str(len(contents)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(contents)
        elif path == "/api/v1/homologacion/export":
            if not is_admin:
                self.send_json(403, {"error": "Solo la cuenta responsable puede descargar el Excel final."})
                return
            contents = homologacion_web.export_workbook(username)
            if contents is None:
                self.send_json(404, {"error": "Todavía no hay una homologación publicada."})
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
            self.send_header("Content-Disposition", "attachment; filename=HOMOLOGACION_CUDIM_VALIDADA.xlsx")
            self.send_header("Content-Length", str(len(contents)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(contents)
        else:
            self.send_json(404, {"error": "Ruta no encontrada."})

    def save_homologation_decision(self, payload):
        username = request_context.username
        try:
            item = homologacion_web.save_decision(payload.get("codigo_sgh"), payload.get("decision"), payload.get("cudim"),
                                                  payload.get("nota"), username, username.casefold() == COMPARISON_RUNNER_USER)
        except homologacion_web.DecisionError as error:
            self.send_json(error.status, {"error": str(error)})
            return
        self.send_json(200, {"item": item})

    def catalog_item_types(self):
        try:
            self.send_json(200, {"items": item_type_counts()})
        except Exception:
            self.send_json(503, {"error": "No se pudo cargar el catálogo de tipos de SIS.ITEMS."})

    def items_compare_status(self, job_id, page=1, filters=None):
        if comparison_run_state(job_id) in (None, "deleted"):
            self.send_json(404, {"error": "La comparación no existe o fue retirada del historial."})
            return
        with items_jobs_lock:
            job = items_compare_jobs.get(job_id)
        if job is None:
            job = load_comparison_run(job_id)
        if job is None:
            self.send_json(404, {"error": "No se encontró esta comparación."})
            return
        with items_jobs_lock:
            if job.get("state") == "completed":
                refresh_pair_decisions(job["results"])
            response = {key: value for key, value in job.items() if key != "results"}
            if job.get("state") == "completed":
                page_size = 200
                filters = filters or {}
                filtered = []
                can_manage = request_context.username.casefold() == COMPARISON_RUNNER_USER
                visible_pairs = job["results"]
                resolved_count = sum(1 for pair in visible_pairs if pair.get("decision") in ("same", "different"))
                for index, pair in enumerate(job["results"]):
                    if filters.get("decision") not in (None, "", "all") and (pair.get("decision") or "pending") != filters["decision"]:
                        continue
                    matches = True
                    for field in ITEM_PRIMARY_KEY_FIELDS:
                        needle = filters.get(field, "").casefold()
                        if needle and not any(needle in str(pair[side].get(field) or "").casefold() for side in ("a", "b")):
                            matches = False
                            break
                    if matches:
                        filtered.append((index, pair))
                filtered_count = len(filtered)
                page_count = max(1, (filtered_count + page_size - 1) // page_size)
                if page < 1 or page > page_count:
                    self.send_json(400, {"error": "La página solicitada no existe."})
                    return
                start = (page - 1) * page_size
                attach_decision_audit([pair for _, pair in filtered[start:start + page_size]])
                response.update({
                    "results": [{**pair, "review_index": index} for index, pair in filtered[start:start + page_size]],
                    "page": page,
                    "page_size": page_size,
                    "page_count": page_count,
                    "shown_count": min(page_size, max(0, filtered_count - start)),
                    "filtered_count": filtered_count,
                    "review_total": len(visible_pairs),
                    "review_resolved": resolved_count,
                    "review_pending": len(visible_pairs) - resolved_count,
                    "results_truncated": job["candidate_count"] > job["retained_count"],
                })
        self.send_json(200, response)

    def items_compare_groups(self, run_id, page=1, decision_filter="pending", search="", focus_group=None, section="", subsection=""):
        if comparison_run_state(run_id) in (None, "deleted"):
            self.send_json(404, {"error": "La comparación no existe o fue retirada del historial."})
            return
        run = load_comparison_run(run_id)
        if run is None or run.get("state") != "completed":
            self.send_json(404, {"error": "La comparación no está lista para revisar grupos."})
            return
        groups = build_comparison_groups(run_id, run["results"], run.get("auto_same_threshold", 94))
        attach_group_decisions(run_id, groups)
        names = load_section_names(request_context.credentials)
        for group in groups:
            for member in group["members"]:
                annotate_item_sections(member["item"], names)
            group["sections"] = sorted({section_codes(member["pk"])[0] for member in group["members"]})
            group["mixed_sections"] = len(group["sections"]) > 1
            group["subsections"] = sorted({"/".join(section_codes(member["pk"])) for member in group["members"]})
        username = request_context.username
        can_manage = username.casefold() == COMPARISON_RUNNER_USER
        # Un grupo concreto se devuelve sin importar el filtro ni la búsqueda:
        # al decidir puede dejar de ser "pendiente" y el revisor sigue en él.
        search_terms = [] if focus_group else normalize_item_description(search).split()
        visible = []
        for group in groups:
            best_link_score = {}
            for link in group["links"]:
                for item_key in (item_pk_tuple(link["a_pk"]), item_pk_tuple(link["b_pk"])):
                    best_link_score[item_key] = max(best_link_score.get(item_key, 0), link["score"])
            canonical_tuple = None
            group["members"].sort(key=lambda member: (
                0 if canonical_tuple and item_pk_tuple(member["pk"]) == canonical_tuple else 1,
                -best_link_score.get(item_pk_tuple(member["pk"]), 0),
                item_pk_tuple(member["pk"]),
            ))
            # Cualquier usuario Oracle puede decidir; solo el administrador
            # puede reabrir decisiones guardadas o cambiar un maestro ya elegido.
            group["can_review"] = True
            group["can_reopen"] = can_manage
            if focus_group or not section:
                in_section = True
            elif section == "mixed":
                in_section = group["mixed_sections"]
            elif subsection:
                in_section = f"{section}/{subsection}" in group["subsections"]
            else:
                in_section = section in group["sections"]
            if in_section and group_matches_search(group, search_terms):
                visible.append(group)
        has_confirmed_selection = lambda group: bool(group.get("subgroups"))
        has_pending_members = lambda group: bool(group.get("pending_keys"))
        has_skipped_members = lambda group: bool(group.get("skipped_members"))
        counts = {
            "pending": sum(1 for group in visible if has_pending_members(group)),
            "unify": sum(1 for group in visible if has_confirmed_selection(group)),
            "skip": sum(1 for group in visible if has_skipped_members(group)),
            "manual": 0,
        }
        if focus_group:
            filtered = [group for group in visible if group["id"] == focus_group]
            if not filtered:
                self.send_json(404, {"error": "El grupo ya no forma parte de esta comparación."})
                return
        elif decision_filter == "pending":
            filtered = [group for group in visible if has_pending_members(group)]
        elif decision_filter == "unify":
            # A component can contain a confirmed same-item subset and still
            # have other members awaiting review. Keep it visible in both filters.
            filtered = [group for group in visible if has_confirmed_selection(group)]
        elif decision_filter == "skip":
            filtered = [group for group in visible if has_skipped_members(group)]
        else:
            filtered = visible
        page_size = 25
        page_count = max(1, (len(filtered) + page_size - 1) // page_size)
        if page < 1 or page > page_count:
            self.send_json(400, {"error": "La página solicitada no existe."})
            return
        start = (page - 1) * page_size
        page_groups = []
        checked_at, checked_by, transaction_counts = load_item_transactions(run_id)
        for group in filtered[start:start + page_size]:
            group.pop("member_keys", None)
            for member in group["members"]:
                member["transactions"] = item_transactions(checked_at, transaction_counts, member["pk"])
            group["in_use_by"] = group_presence_others(run_id, group["id"], username)
            page_groups.append(group)
        self.send_json(200, {
            "id": run_id, "tipo": run["tipo"], "auto_same_threshold": run.get("auto_same_threshold", 94),
            "groups": page_groups, "page": page, "page_size": page_size, "page_count": page_count,
            "filtered_count": len(filtered), "group_total": len(visible), "group_pending": counts["pending"],
            "group_unify": counts["unify"], "group_manual": counts["manual"],
            "group_skip": counts["skip"],
            "subgroup_total": sum(len(group.get("subgroups", [])) for group in visible),
            "search": search, "group_count_all": len(groups),
            # Avance de toda la comparación, sin importar filtro ni búsqueda.
            "progress": {
                "groups_total": len(groups),
                "groups_pending": sum(1 for group in groups if group.get("pending_keys")),
                "items_pending": sum(len(group.get("pending_keys") or []) for group in groups),
                "subgroups_without_master": sum(1 for group in groups for subgroup in group.get("subgroups", [])
                                                if not subgroup.get("canonical_pk")),
            },
            "transactions_checked_at": checked_at, "transactions_checked_by": checked_by,
            "section": section,
            # Avance por sección de toda la comparación; un grupo entre secciones
            # cuenta en cada una de las secciones que toca.
            "sections": section_progress(groups, names),
            "subsection": subsection,
            # Subsecciones de la sección elegida, con su avance en toda la comparación.
            "subsections": subsection_progress(groups, names, section) if section and section != "mixed" else [],
            "mixed_sections": {
                "groups_total": sum(1 for group in groups if group["mixed_sections"]),
                "groups_pending": sum(1 for group in groups if group["mixed_sections"] and group.get("pending_keys")),
            },
        })

    def refresh_item_transactions(self, run_id):
        if request_context.username.casefold() != COMPARISON_RUNNER_USER:
            self.send_json(403, {"error": "Solo la cuenta responsable puede consultar las transacciones."})
            return
        run = load_comparison_run(run_id)
        if run is None or run.get("state") != "completed":
            self.send_json(404, {"error": "La comparación no está disponible."})
            return
        if not transactions_snapshot_lock.acquire(blocking=False):
            self.send_json(409, {"error": "Ya hay una consulta de transacciones en curso."})
            return
        try:
            result = snapshot_item_transactions(run_id, run["tipo"], request_context.credentials, request_context.username)
        except oracledb.Error:
            self.send_json(503, {"error": "No se pudo consultar SIS.TRANSACCIONES con tu usuario Oracle."})
            return
        finally:
            transactions_snapshot_lock.release()
        self.send_json(200, result)

    def save_items_compare_group_decision(self, run_id, payload):
        if comparison_run_state(run_id) != "completed":
            self.send_json(404, {"error": "La comparación no está disponible para guardar grupos."})
            return
        group_id, decision = payload.get("group_id"), payload.get("decision")
        canonical_pk = payload.get("canonical_pk")
        member_pks = payload.get("member_pks")
        if not isinstance(group_id, str) or not re.fullmatch(r"[0-9a-f]{24}", group_id) or decision not in ("unify", "skip", "pending"):
            self.send_json(400, {"error": "El grupo o la decisión no son válidos."})
            return
        run = load_comparison_run(run_id)
        if run is None:
            self.send_json(404, {"error": "No se encontró la comparación."})
            return
        groups = build_comparison_groups(run_id, run["results"], run.get("auto_same_threshold", 94))
        group = next((candidate for candidate in groups if candidate["id"] == group_id), None)
        if group is None:
            self.send_json(404, {"error": "El grupo ya no coincide con los candidatos de la comparación."})
            return
        username = request_context.username
        is_admin = username.casefold() == COMPARISON_RUNNER_USER
        if decision == "pending" and not is_admin:
            self.send_json(403, {"error": "Solo el administrador puede reabrir decisiones guardadas."})
            return
        minimum_members = 2 if decision == "unify" else 1
        if not isinstance(member_pks, list) or len(member_pks) < minimum_members:
            self.send_json(400, {"error": "Selecciona al menos dos artículos para confirmar que son el mismo, o uno para marcarlo como omitido."})
            return
        member_by_key = {item_pk_tuple(member["pk"]): member["pk"] for member in group["members"]}
        try:
            selected_keys = [item_pk_tuple(pk) for pk in member_pks]
        except Exception:
            selected_keys = []
        if len(set(selected_keys)) != len(selected_keys) or any(key not in member_by_key for key in selected_keys):
            self.send_json(400, {"error": "La selección contiene claves repetidas o ajenas al grupo."})
            return
        selected_keys = sorted(selected_keys)
        member_pks = [member_by_key[key] for key in selected_keys]
        members_json = json.dumps(member_pks, ensure_ascii=False, sort_keys=True)
        subgroup_id = hashlib.sha256((group_id + members_json).encode("utf-8")).hexdigest()[:24]
        canonical_tuple = None
        if decision == "unify" and canonical_pk not in (None, {}):
            if not isinstance(canonical_pk, dict) or any(field not in canonical_pk for field in ITEM_PRIMARY_KEY_FIELDS):
                self.send_json(400, {"error": "Selecciona una clave primaria completa para el artículo maestro."})
                return
            canonical_tuple = item_pk_tuple(canonical_pk)
            if canonical_tuple not in selected_keys:
                self.send_json(400, {"error": "El artículo maestro debe pertenecer al subgrupo confirmado."})
                return
        elif decision != "unify" and canonical_pk not in (None, {}):
            self.send_json(400, {"error": "Solo un subgrupo confirmado puede tener artículo maestro."})
            return
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        canonical_json = json.dumps(canonical_pk, ensure_ascii=False, sort_keys=True) if canonical_tuple else None
        reopened_all = False
        with sqlite3.connect(ITEM_REVIEW_DB) as db:
            db.execute("BEGIN IMMEDIATE")
            if decision == "pending":
                rows = db.execute("SELECT group_id,decision,members_json FROM item_group_decisions WHERE run_id=? AND source_group_id=? AND decision IN ('unify','skip')", (run_id, group_id)).fetchall()
                matches = [(existing_id, existing_decision, existing_json,
                            {item_pk_tuple(pk) for pk in json.loads(existing_json)})
                           for existing_id, existing_decision, existing_json in rows
                           if set(selected_keys).issubset({item_pk_tuple(pk) for pk in json.loads(existing_json)})]
                if len(matches) != 1:
                    self.send_json(409, {"error": "La selección debe pertenecer a un solo subgrupo confirmado u omitido."})
                    return
                existing_id, existing_decision, existing_json, existing_keys = matches[0]
                if set(selected_keys) != existing_keys:
                    if existing_decision != "unify":
                        self.send_json(409, {"error": "Solo se pueden devolver parcialmente artículos de un subgrupo confirmado."})
                        return
                    remaining_keys = existing_keys - set(selected_keys)
                    if len(remaining_keys) >= 2:
                        remaining_pks = [member_by_key[key] for key in sorted(remaining_keys)]
                        existing_canonical = db.execute(
                            "SELECT canonical_pk FROM item_group_decisions WHERE run_id=? AND group_id=?",
                            (run_id, existing_id),
                        ).fetchone()
                        retained_canonical = existing_canonical[0] if existing_canonical else None
                        if retained_canonical and item_pk_tuple(json.loads(retained_canonical)) not in remaining_keys:
                            retained_canonical = None
                        remaining_json = json.dumps(remaining_pks, ensure_ascii=False, sort_keys=True)
                        db.execute("UPDATE item_group_decisions SET members_json=?,canonical_pk=? WHERE run_id=? AND group_id=?",
                                   (remaining_json, retained_canonical, run_id, existing_id))
                        # El subgrupo que queda cambió de miembros (y quizá perdió
                        # su maestro): también se audita.
                        db.execute("""INSERT INTO item_group_decision_audit
                            (run_id,group_id,decision,canonical_pk,modified_by,modified_at,source_group_id,members_json) VALUES (?,?,?,?,?,?,?,?)""",
                            (run_id, existing_id, "unify", retained_canonical, username, now, group_id, remaining_json))
                    else:
                        # A one-member remainder cannot stay confirmed as a same-item subgroup.
                        reopened_all = True
                        selected_keys = sorted(existing_keys)
                        member_pks = [member_by_key[key] for key in selected_keys]
                        members_json = json.dumps(member_pks, ensure_ascii=False, sort_keys=True)
                        subgroup_id = existing_id
                else:
                    subgroup_id = existing_id
            if decision != "pending":
                rows = db.execute("SELECT group_id,decision,members_json,canonical_pk FROM item_group_decisions WHERE run_id=? AND source_group_id=?", (run_id, group_id)).fetchall()
                for existing_id, existing_decision, existing_json, existing_canonical in rows:
                    existing_keys = {item_pk_tuple(pk) for pk in json.loads(existing_json)}
                    if decision == "unify" and existing_decision == "unify" and existing_keys == set(selected_keys):
                        # Elegir el maestro de un subgrupo que no lo tiene es
                        # parte del trabajo de cualquiera; cambiar uno ya
                        # elegido es reabrir una decisión ajena.
                        if existing_canonical and item_pk_tuple(json.loads(existing_canonical)) != canonical_tuple and not is_admin:
                            self.send_json(403, {"error": "Solo el administrador puede cambiar un maestro ya elegido."})
                            return
                        # Mismo subgrupo (p. ej. cambio de maestro). Tras una
                        # reapertura parcial su id ya no coincide con el hash
                        # de sus miembros, así que se conserva el id guardado.
                        subgroup_id = existing_id
                        continue
                    if existing_decision in ("unify", "skip") and existing_keys.intersection(selected_keys):
                        self.send_json(409, {"error": "Uno o más artículos ya tienen una decisión guardada. Reábrela primero."})
                        return
            db.execute("""INSERT INTO item_group_decisions
                (run_id,group_id,decision,canonical_pk,members_json,saved_by,saved_at,source_group_id) VALUES (?,?,?,?,?,?,?,?)
                ON CONFLICT(run_id,group_id) DO UPDATE SET decision=excluded.decision,
                canonical_pk=excluded.canonical_pk,members_json=excluded.members_json,
                saved_by=excluded.saved_by,saved_at=excluded.saved_at,source_group_id=excluded.source_group_id""",
                (run_id, subgroup_id, decision, canonical_json, members_json, username, now, group_id))
            db.execute("""INSERT INTO item_group_decision_audit
                (run_id,group_id,decision,canonical_pk,modified_by,modified_at,source_group_id,members_json) VALUES (?,?,?,?,?,?,?,?)""",
                (run_id, subgroup_id, decision, canonical_json, username, now, group_id, members_json))
        self.send_json(200, {"saved": True, "group_id": group_id, "decision_id": subgroup_id, "decision": decision,
                             "canonical_pk": canonical_pk, "saved_by": username, "saved_at": now,
                             "reopened_member_count": len(member_pks) if decision == "pending" else 0,
                             "reopened_all": reopened_all})

    def start_items_compare(self, tipo, threshold, auto_same_threshold):
        global items_compare_running
        try:
            row_count = item_type_row_count(tipo)
        except Exception:
            self.send_json(503, {"error": "No se pudo validar el tipo seleccionado en Oracle."})
            return
        if row_count == 0:
            self.send_json(404, {"error": "El tipo seleccionado ya no tiene registros."})
            return
        with items_jobs_lock:
            if items_compare_running:
                self.send_json(409, {"error": "Ya hay otra comparación en curso."})
                return
            job_id = uuid.uuid4().hex
            output_dir = ITEM_EXPORT_ROOT / f"compare_{job_id}"
            try:
                output_dir.mkdir(parents=True, exist_ok=False)
            except OSError:
                self.send_json(507, {"error": "No se pudo preparar el directorio temporal."})
                return
            items_compare_running = True
            # Misma fecha (texto ISO en UTC) en memoria y en SQLite: la página la
            # muestra igual se lea de una u otra copia.
            created_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            items_compare_jobs[job_id] = {
                "id": job_id,
                "tipo": tipo,
                "threshold": threshold,
                "auto_same_threshold": auto_same_threshold,
                "created_by": request_context.username,
                "state": "queued",
                "rows_processed": 0,
                "expected_rows": row_count,
                "current_batch": 0,
                "results": [],
                "created_at": created_at,
            }
            try:
                create_comparison_run(job_id, tipo, threshold, auto_same_threshold, request_context.username, created_at)
            except sqlite3.Error:
                items_compare_jobs.pop(job_id, None)
                items_compare_running = False
                shutil.rmtree(output_dir, ignore_errors=True)
                self.send_json(500, {"error": "No se pudo guardar la comparación en SQLite."})
                return
        worker = threading.Thread(
            target=run_items_compare,
            args=(job_id, tipo, threshold, row_count, output_dir, request_context.credentials),
            daemon=True,
        )
        worker.start()
        self.send_json(202, {
            "id": job_id,
            "tipo": tipo,
            "auto_same_threshold": auto_same_threshold,
            "created_by": request_context.username,
            "state": "queued",
            "expected_rows": row_count,
        })

    def save_items_compare_decision(self, job_id, payload):
        index = payload.get("index")
        decision = payload.get("decision")
        keep = payload.get("keep")
        if not isinstance(index, int) or isinstance(index, bool):
            self.send_json(400, {"error": "El candidato seleccionado no es válido."})
            return
        if comparison_run_state(job_id) != "completed":
            self.send_json(404, {"error": "La comparación no está disponible para registrar decisiones."})
            return
        with items_jobs_lock:
            job = items_compare_jobs.get(job_id)
            pair = job["results"][index] if job and job.get("state") == "completed" and 0 <= index < len(job["results"]) else None
        if pair is None:
            pair = load_run_pair(job_id, index)
        if pair is None:
            self.send_json(404, {"error": "No se encontró ese candidato en la comparación guardada."})
            return
        if request_context.username.casefold() != COMPARISON_RUNNER_USER:
            self.send_json(403, {"error": "Las decisiones se registran desde la revisión por grupos."})
            return
        try:
            saved = save_item_decision(pair, decision, keep, job_id)
        except ValueError as exc:
            self.send_json(400, {"error": str(exc)})
            return
        pair.update(saved)
        pair.setdefault("audit_history", []).append({
            "decision": saved["decision"], "keep": saved["keep"],
            "canonical_pk": saved["canonical_pk"], "modified_by": saved["saved_by"],
            "modified_at": saved["saved_at"],
        })
        self.send_json(200, {"saved": True, **saved})

    def handle_post(self):
        if not self.valid_local_request():
            self.send_json(403, {"error": "Solicitud local no válida."})
            return
        route = urlsplit(self.path).path
        decision_match = re.fullmatch(r"/api/v1/items/compare/([0-9a-f]{32})/decisions", route)
        group_decision_match = re.fullmatch(r"/api/v1/items/compare/([0-9a-f]{32})/groups/decisions", route)
        transactions_match = re.fullmatch(r"/api/v1/items/compare/([0-9a-f]{32})/transactions", route)
        presence_match = re.fullmatch(r"/api/v1/items/compare/([0-9a-f]{32})/groups/([0-9a-f]{24})/presence", route)
        allowed_routes = ("/api/v1/login", "/api/v1/logout", "/api/v1/items/compare", "/api/v1/homologacion/decisions")
        if route not in allowed_routes and decision_match is None and group_decision_match is None and transactions_match is None and presence_match is None:
            self.send_json(404, {"error": "Ruta no encontrada."})
            return
        # La sesión se comprueba antes de leer el cuerpo: sin autenticar solo
        # se acepta el cuerpo pequeño del login.
        token, session = (None, None) if route == "/api/v1/login" else session_for(self)
        if route not in ("/api/v1/login", "/api/v1/logout") and not session:
            self.send_json(401, {"error": "Inicia sesión con tu usuario Oracle."})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            limit = LOGIN_BODY_LIMIT if route == "/api/v1/login" else 131072
            if length < 0 or length > limit:
                self.send_json(413, {"error": "Solicitud demasiado grande."})
                return
            body = self.rfile.read(length)
            payload = {} if not body else json.loads(body)
            if not isinstance(payload, dict):
                raise ValueError("el cuerpo debe ser un objeto JSON")
        except (ValueError, json.JSONDecodeError):
            self.send_json(400, {"error": "Solicitud JSON no válida."})
            return
        if route == "/api/v1/login":
            username, password = payload.get("username"), payload.get("password")
            if not isinstance(username, str) or not isinstance(password, str) or len(username) > 128 or len(password) > 512:
                self.send_json(400, {"error": "Usuario o contraseña no válidos."})
                return
            client_ip = self.client_address[0]
            user_key = username.strip().casefold()
            if login_blocked(client_ip, user_key):
                log_event(f"login bloqueado ip={client_ip} usuario={user_key!r}")
                self.send_json(429, {"error": "Demasiados intentos fallidos. Espera unos minutos e inténtalo de nuevo."})
                return
            if not validate_oracle_login(username, password):
                record_login_failure(client_ip, user_key)
                log_event(f"login fallido ip={client_ip} usuario={user_key!r}")
                self.send_json(401, {"error": "No se pudo autenticar con Oracle. Verifica tus credenciales."})
                return
            log_event(f"login correcto ip={client_ip} usuario={user_key!r}")
            token = secrets.token_urlsafe(32)
            with sessions_lock:
                sessions[token] = {"username": username, "credentials": (username, password),
                                   "expires_at": time.time() + SESSION_TTL}
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Set-Cookie", f"zig_session={token}; {self.cookie_flags()}; Max-Age={SESSION_TTL}")
            self.end_headers()
            self.wfile.write(b'{"authenticated":true}')
            return
        if session:
            request_context.credentials = session["credentials"]
            request_context.username = session["username"]
        if route == "/api/v1/logout":
            if token:
                with sessions_lock:
                    sessions.pop(token, None)
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Set-Cookie", f"zig_session=; {self.cookie_flags()}; Max-Age=0")
            self.end_headers()
            self.wfile.write(b'{"authenticated":false}')
            return
        if route == "/api/v1/homologacion/decisions":
            self.save_homologation_decision(payload)
            return
        if decision_match:
            self.save_items_compare_decision(decision_match.group(1), payload)
            return
        if group_decision_match:
            try:
                self.save_items_compare_group_decision(group_decision_match.group(1), payload)
            except sqlite3.Error:
                self.send_json(503, {"error": "No se pudo guardar la decisión del grupo en SQLite."})
            return
        if transactions_match:
            self.refresh_item_transactions(transactions_match.group(1))
            return
        if presence_match:
            action = payload.get("action")
            if action not in ("enter", "heartbeat", "leave"):
                self.send_json(400, {"error": "Acción de presencia no válida."})
                return
            if comparison_run_state(presence_match.group(1)) != "completed":
                self.send_json(404, {"error": "La comparación no está disponible."})
                return
            others = update_group_presence(presence_match.group(1), presence_match.group(2), request_context.username, action)
            self.send_json(200, {"others": others})
            return
        if route == "/api/v1/items/compare":
            if request_context.username.casefold() != COMPARISON_RUNNER_USER:
                self.send_json(403, {"error": "Solo la cuenta responsable puede crear comparaciones."})
                return
            tipo = payload.get("tipo")
            threshold = payload.get("threshold", 85)
            auto_same_threshold = payload.get("auto_same_threshold", 94)
            if not isinstance(tipo, str) or not tipo or len(tipo) > 30 or "\x00" in tipo:
                self.send_json(400, {"error": "Selecciona un tipo SIS.ITEMS válido."})
                return
            if not isinstance(threshold, int) or isinstance(threshold, bool) or not 70 <= threshold <= 98:
                self.send_json(400, {"error": "El umbral debe estar entre 70 y 98."})
                return
            if not isinstance(auto_same_threshold, int) or isinstance(auto_same_threshold, bool) or not threshold <= auto_same_threshold <= 100:
                self.send_json(400, {"error": "El umbral para sugerir mismo artículo debe ser igual o mayor a similitud mínima y no superar 100."})
                return
            self.start_items_compare(tipo, threshold, auto_same_threshold)
            return
        self.send_json(404, {"error": "Ruta no encontrada."})

    def handle_delete(self):
        if not self.valid_local_request():
            self.send_json(403, {"error": "Solicitud local no válida."})
            return
        match = re.fullmatch(r"/api/v1/items/compare/runs/([0-9a-f]{32})", urlsplit(self.path).path)
        if not match:
            self.send_json(404, {"error": "Ruta no encontrada."})
            return
        token, session = session_for(self)
        if not session:
            self.send_json(401, {"error": "Inicia sesión con tu usuario Oracle."})
            return
        if session["username"].casefold() != COMPARISON_RUNNER_USER:
            self.send_json(403, {"error": "Solo Christian Ruiz puede retirar comparaciones del historial."})
            return
        try:
            if not delete_comparison_run(match.group(1), session["username"]):
                self.send_json(404, {"error": "La comparación no existe, no terminó o ya fue retirada."})
                return
        except sqlite3.Error:
            self.send_json(500, {"error": "No se pudo registrar el retiro de la comparación."})
            return
        with items_jobs_lock:
            items_compare_jobs.pop(match.group(1), None)
        self.send_json(200, {"deleted": True, "audit_preserved": True})


if __name__ == "__main__":
    local_server = BoundedServer((LOCAL_HOST, PORT), Handler)
    print(f"Acceso local: http://localhost:{PORT}/", flush=True)

    def serve_lan():
        # La IP puede no estar asignada todavía al arrancar; se reintenta sin
        # afectar al acceso local.
        warned = False
        while True:
            try:
                lan_server = BoundedServer((LAN["host"], PORT), Handler, lan=LAN)
            except OSError as error:
                if not warned:
                    log_event(f"No se pudo abrir el acceso LAN en {LAN['host']}:{PORT} ({error}); "
                              f"se reintenta cada {LAN_BIND_RETRY_SECONDS} s.")
                    warned = True
                time.sleep(LAN_BIND_RETRY_SECONDS)
                continue
            print(f"Acceso LAN: {LAN['scheme']}://{LAN['host']}:{PORT}/ (solo {', '.join(map(str, LAN['networks']))})"
                  + ("" if LAN["tls"] else " SIN CIFRAR"), flush=True)
            try:
                lan_server.serve_forever()
            finally:
                lan_server.server_close()
            return

    if LAN:
        threading.Thread(target=serve_lan, name="lan-web-server", daemon=True).start()
    try:
        local_server.serve_forever()
    finally:
        local_server.server_close()
