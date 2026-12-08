"""Validación en la web de la homologación SGH – CUDIM.

Guarda en SQLite el resultado del cruce de `homologar_cudim.py`, las decisiones
de las personas y su auditoría, y arma el Excel final. No usa Oracle: los datos
salen del cruce ya calculado. El servidor web solo llama a estas funciones.

Reglas y pantallas: docs/architecture/homologacion-cudim.md
"""
import json
import re
import sqlite3
import time
import unicodedata
from io import BytesIO
from pathlib import Path

import homologar_cudim as hc

ROOT = Path(__file__).resolve().parents[1]
HOMOLOGATION_DB = ROOT / "output" / "homologacion-cudim" / "homologacion.sqlite3"
PAGE_SIZE = 50
NOTE_LIMIT = 300
SEARCH_LIMIT = 100
CATALOG_RESULTS = 20

DECISION_ACCEPT = "ACEPTAR"      # el CUDIM que propuso el cruce
DECISION_OTHER = "OTRO"          # otro CUDIM, elegido por la persona
DECISION_NONE = "SIN_CUDIM"      # el artículo no tiene CUDIM
DECISION_REOPEN = "REABRIR"      # borra la validación
DECISIONS = (DECISION_ACCEPT, DECISION_OTHER, DECISION_NONE)
METHOD_MANUAL = "REVISION_MANUAL"
RESPONSIBILITY_NOTE = ("Las coincidencias fueron sugeridas automáticamente por similitud de nombres y validadas por el personal "
                       "técnico indicado en cada fila. La propuesta solo incluye artículos validados por una persona.")

# Estado de un artículo en la pantalla -> condición SQL sobre hom_items (i) y hom_decisions (d).
STATES = {
    "por_revisar": ("d.codigo_sgh IS NULL AND i.metodo = ?", (hc.METHOD_REVIEW,)),
    "sin_coincidencia": ("d.codigo_sgh IS NULL AND i.metodo = ?", (hc.METHOD_NONE,)),
    "automaticos": (f"d.codigo_sgh IS NULL AND i.metodo IN ({','.join('?' * len(hc.MATCHED_METHODS))})", hc.MATCHED_METHODS),
    "validados": ("d.codigo_sgh IS NOT NULL", ()),
    "todos": ("1=1", ()),
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS hom_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT, published_at TEXT NOT NULL, published_by TEXT NOT NULL,
    items_path TEXT NOT NULL, items_date TEXT NOT NULL, input_path TEXT NOT NULL, format_version TEXT NOT NULL,
    items_total INTEGER NOT NULL, excluded INTEGER NOT NULL, crossed INTEGER NOT NULL, catalog_total INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS hom_items (
    codigo_sgh TEXT PRIMARY KEY, tipo TEXT, scc TEXT, sbs TEXT, codigo TEXT, descripcion TEXT, unidad TEXT,
    metodo TEXT NOT NULL, cudim TEXT, puntaje REAL, medidas TEXT, motivo TEXT, candidatos TEXT NOT NULL, busqueda TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS hom_catalog (
    cudim TEXT PRIMARY KEY, nombre TEXT NOT NULL, unidad TEXT, especialidad TEXT, usado_he1 TEXT, busqueda TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS hom_decisions (
    codigo_sgh TEXT PRIMARY KEY, decision TEXT NOT NULL, cudim TEXT, nota TEXT, decided_by TEXT NOT NULL, decided_at TEXT NOT NULL,
    propuesta_metodo TEXT, propuesta_cudim TEXT, propuesta_puntaje REAL);
CREATE TABLE IF NOT EXISTS hom_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT, codigo_sgh TEXT NOT NULL, accion TEXT NOT NULL, cudim TEXT, nota TEXT,
    decision_anterior TEXT, cudim_anterior TEXT, usuario TEXT NOT NULL, fecha TEXT NOT NULL);
"""


class DecisionError(Exception):
    """La decisión no se puede guardar; `status` es el código HTTP."""

    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def now_utc():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def plain(value):
    """Texto para buscar: mayúsculas sin tildes ni signos."""
    text = unicodedata.normalize("NFKD", str(value or ""))
    text = "".join(char for char in text if not unicodedata.combining(char)).upper()
    return re.sub(r"[^A-Z0-9.]+", " ", text).strip()


def connect(db_path=None):
    db_path = Path(db_path or HOMOLOGATION_DB)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(db_path, timeout=10)
    db.row_factory = sqlite3.Row
    db.executescript(SCHEMA)
    return db


def publish(items, catalog, excluded, items_path, input_path, published_by, db_path=None,
            review_threshold=hc.REVIEW_THRESHOLD, high_threshold=hc.HIGH_THRESHOLD):
    """Cruza y deja el resultado listo para validar en la web. Sustituye al cruce
    anterior; las decisiones se conservan porque van por código de artículo."""
    excluded_codes = {record["codigo_sgh"] for record in excluded}
    crossed = [item for item in items if hc.sgh_code(item) not in excluded_codes]
    decisions, _nearest = hc.crossmatch(crossed, catalog, review_threshold, high_threshold)
    item_rows = []
    for item, (method, chosen, score, measures, reason, others) in zip(crossed, decisions):
        pairs = ([(score, chosen)] if chosen is not None else []) + list(others)
        candidates = [{"cudim": catalog[index]["cudim"], "nombre": catalog[index]["nombre_generico"], "puntaje": value}
                      for value, index in pairs]
        code = hc.sgh_code(item)
        proposed = catalog[chosen]["cudim"] if chosen is not None else None
        item_rows.append((code, *(str(item[field] or "") for field in hc.ITEM_KEY_FIELDS), item.get("DESCRIPCION"), item.get("UNIDAD"),
                          method, proposed, score if chosen is not None else None, measures, reason,
                          json.dumps(candidates, ensure_ascii=False),
                          plain(f"{code} {item.get('DESCRIPCION') or ''} {proposed or ''}")))
    catalog_rows = [(record["cudim"], str(record["nombre_generico"]), record.get("unidad_rpis"), record.get("especialidad"),
                     record.get("usado_he1"), plain(f"{record['cudim']} {record['nombre_generico']} {record.get('sinonimos') or ''}"))
                    for record in catalog]
    items_path = Path(items_path).resolve()
    run = (now_utc(), published_by, str(items_path), time.strftime("%Y-%m-%d", time.localtime(items_path.stat().st_mtime)),
           str(Path(input_path).resolve()), hc.FORMAT_VERSION, len(items), len(items) - len(crossed), len(crossed), len(catalog))
    db = connect(db_path)
    try:
        with db:
            db.execute("DELETE FROM hom_items")
            db.execute("DELETE FROM hom_catalog")
            db.executemany("INSERT INTO hom_items VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", item_rows)
            db.executemany("INSERT INTO hom_catalog VALUES (?,?,?,?,?,?)", catalog_rows)
            db.execute("INSERT INTO hom_runs (published_at,published_by,items_path,items_date,input_path,format_version,"
                       "items_total,excluded,crossed,catalog_total) VALUES (?,?,?,?,?,?,?,?,?,?)", run)
    finally:
        db.close()
    return {"crossed": len(crossed), "catalog": len(catalog)}


def current_run(db):
    row = db.execute("SELECT * FROM hom_runs ORDER BY id DESC LIMIT 1").fetchone()
    return dict(row) if row else None


def summary(db_path=None):
    db = connect(db_path)
    try:
        run = current_run(db)
        if not run:
            return {"run": None}
        counts = {}
        for state, (condition, params) in STATES.items():
            counts[state] = db.execute("SELECT COUNT(*) FROM hom_items i LEFT JOIN hom_decisions d USING (codigo_sgh) "
                                       f"WHERE {condition}", params).fetchone()[0]
        by_decision = dict(db.execute("SELECT d.decision, COUNT(*) FROM hom_decisions d JOIN hom_items i USING (codigo_sgh) "
                                      "GROUP BY d.decision"))
        by_user = [{"usuario": user, "validados": total} for user, total in db.execute(
            "SELECT d.decided_by, COUNT(*) FROM hom_decisions d JOIN hom_items i USING (codigo_sgh) "
            "GROUP BY d.decided_by ORDER BY 2 DESC, 1")]
        return {"run": run, "counts": counts, "by_decision": by_decision, "by_user": by_user}
    finally:
        db.close()


def item_payload(row, catalog_names, username, is_admin):
    decision = None
    if row["decision"]:
        decision = {"decision": row["decision"], "cudim": row["d_cudim"], "nombre": catalog_names.get(row["d_cudim"]),
                    "nota": row["nota"], "by": row["decided_by"], "at": row["decided_at"]}
    return {
        "codigo_sgh": row["codigo_sgh"],
        "clave": {"TIPO": row["tipo"], "SBS_SCC_CODIGO": row["scc"], "SBS_CODIGO": row["sbs"], "CODIGO": row["codigo"]},
        "descripcion": row["descripcion"], "unidad": row["unidad"], "metodo": row["metodo"], "puntaje": row["puntaje"],
        "medidas": row["medidas"], "motivo": row["motivo"], "candidatos": json.loads(row["candidatos"]),
        "decision": decision,
        "can_change": decision is None or is_admin or decision["by"].casefold() == username.casefold(),
    }


ITEM_SELECT = ("SELECT i.*, d.decision, d.cudim AS d_cudim, d.nota, d.decided_by, d.decided_at "
               "FROM hom_items i LEFT JOIN hom_decisions d USING (codigo_sgh) ")


def catalog_names_for(db, rows):
    codes = sorted({row["d_cudim"] for row in rows if row["d_cudim"]})
    if not codes:
        return {}
    return dict(db.execute(f"SELECT cudim, nombre FROM hom_catalog WHERE cudim IN ({','.join('?' * len(codes))})", codes))


def list_items(state, search, page, username, is_admin, db_path=None):
    condition, params = STATES.get(state, STATES["por_revisar"])
    params = list(params)
    for term in plain(search[:SEARCH_LIMIT]).split()[:8]:
        condition += " AND i.busqueda LIKE ? ESCAPE '\\'"
        params.append("%" + term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%")
    db = connect(db_path)
    try:
        total = db.execute(f"SELECT COUNT(*) FROM hom_items i LEFT JOIN hom_decisions d USING (codigo_sgh) WHERE {condition}",
                           params).fetchone()[0]
        pages = max(1, -(-total // PAGE_SIZE))
        page = min(max(1, page), pages)
        rows = db.execute(f"{ITEM_SELECT} WHERE {condition} ORDER BY i.puntaje DESC, i.codigo_sgh LIMIT ? OFFSET ?",
                          (*params, PAGE_SIZE, (page - 1) * PAGE_SIZE)).fetchall()
        names = catalog_names_for(db, rows)
        return {"total": total, "page": page, "pages": pages,
                "items": [item_payload(row, names, username, is_admin) for row in rows]}
    finally:
        db.close()


def search_catalog(query, db_path=None):
    """Busca códigos CUDIM por palabras del nombre, del sinónimo o por código."""
    terms = plain(query[:SEARCH_LIMIT]).split()[:8]
    if not terms or sum(len(term) for term in terms) < 3:
        return []
    condition = " AND ".join("busqueda LIKE ? ESCAPE '\\'" for _ in terms)
    params = ["%" + term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%" for term in terms]
    db = connect(db_path)
    try:
        rows = db.execute(f"SELECT cudim, nombre, unidad, usado_he1 FROM hom_catalog WHERE {condition} "
                          "ORDER BY LENGTH(nombre), cudim LIMIT ?", (*params, CATALOG_RESULTS)).fetchall()
        return [dict(row) for row in rows]
    finally:
        db.close()


def save_decision(code, decision, cudim, note, username, is_admin, db_path=None):
    """Guarda, cambia o reabre la validación de un artículo y la audita.
    Devuelve el artículo como lo muestra la pantalla."""
    if decision not in (*DECISIONS, DECISION_REOPEN):
        raise DecisionError(400, "La decisión no es válida.")
    if not isinstance(code, str) or not hc.SGH_CODE_RE.fullmatch(code):
        raise DecisionError(400, "El código del artículo no es válido.")
    note = (note or "").strip() if isinstance(note, str) else ""
    if len(note) > NOTE_LIMIT:
        raise DecisionError(400, f"La nota admite hasta {NOTE_LIMIT} caracteres.")
    db = connect(db_path)
    try:
        with db:
            db.execute("BEGIN IMMEDIATE")
            item = db.execute("SELECT * FROM hom_items WHERE codigo_sgh=?", (code,)).fetchone()
            if not item:
                raise DecisionError(404, "El artículo no está en la homologación publicada.")
            previous = db.execute("SELECT * FROM hom_decisions WHERE codigo_sgh=?", (code,)).fetchone()
            if previous and not is_admin and previous["decided_by"].casefold() != username.casefold():
                raise DecisionError(409, f"Este artículo ya fue validado por {previous['decided_by']}. Solo esa persona o el administrador pueden cambiarlo.")
            if decision == DECISION_REOPEN:
                if not previous:
                    raise DecisionError(409, "El artículo no tiene una validación que reabrir.")
                chosen = None
                db.execute("DELETE FROM hom_decisions WHERE codigo_sgh=?", (code,))
            else:
                if decision == DECISION_ACCEPT:
                    chosen = item["cudim"]
                    if not chosen:
                        raise DecisionError(409, "El cruce no propuso ningún CUDIM para este artículo.")
                elif decision == DECISION_OTHER:
                    chosen = cudim.strip() if isinstance(cudim, str) else ""
                    if not chosen or not db.execute("SELECT 1 FROM hom_catalog WHERE cudim=?", (chosen,)).fetchone():
                        raise DecisionError(400, "El código CUDIM elegido no está en el catálogo.")
                    if chosen == item["cudim"]:
                        decision = DECISION_ACCEPT
                else:
                    chosen = None
                db.execute("INSERT OR REPLACE INTO hom_decisions VALUES (?,?,?,?,?,?,?,?,?)",
                           (code, decision, chosen, note or None, username, now_utc(), item["metodo"], item["cudim"], item["puntaje"]))
            db.execute("INSERT INTO hom_audit (codigo_sgh,accion,cudim,nota,decision_anterior,cudim_anterior,usuario,fecha) "
                       "VALUES (?,?,?,?,?,?,?,?)",
                       (code, decision, chosen, note or None, previous["decision"] if previous else None,
                        previous["cudim"] if previous else None, username, now_utc()))
        row = db.execute(f"{ITEM_SELECT} WHERE i.codigo_sgh=?", (code,)).fetchone()
        return item_payload(row, catalog_names_for(db, [row]), username, is_admin)
    finally:
        db.close()


def manual_observation(row):
    """Observación para SIS.ITEMS de un artículo validado por una persona."""
    if row["propuesta_cudim"] and row["propuesta_cudim"] == row["d_cudim"]:
        origin = f"confirma la propuesta del cruce ({row['propuesta_metodo']}, {row['propuesta_puntaje']:g}/100)"
    elif row["propuesta_cudim"]:
        origin = f"sustituye la propuesta del cruce ({row['propuesta_cudim']}, {row['propuesta_metodo']}, {row['propuesta_puntaje']:g}/100)"
    else:
        origin = "el cruce no propuso ningún código"
    return (f"Homologado con CUDIM por {METHOD_MANUAL}: validado por {row['decided_by']} el {row['decided_at'][:10]}; "
            f"{origin}. Formato v{hc.FORMAT_VERSION}.")


def export_workbook(generated_by, db_path=None):
    """Excel final con las validaciones. Devuelve bytes o None si no hay cruce publicado."""
    db = connect(db_path)
    try:
        run = current_run(db)
        if not run:
            return None
        rows = db.execute("SELECT i.*, d.decision, d.cudim AS d_cudim, d.nota, d.decided_by, d.decided_at, d.propuesta_metodo, "
                          "d.propuesta_cudim, d.propuesta_puntaje FROM hom_items i LEFT JOIN hom_decisions d USING (codigo_sgh) "
                          "ORDER BY i.codigo_sgh").fetchall()
        names = dict(db.execute("SELECT cudim, nombre FROM hom_catalog"))
        audit = db.execute("SELECT codigo_sgh,accion,cudim,nota,decision_anterior,cudim_anterior,usuario,fecha FROM hom_audit ORDER BY id").fetchall()
        orphans = db.execute("SELECT COUNT(*) FROM hom_decisions d LEFT JOIN hom_items i USING (codigo_sgh) WHERE i.codigo_sgh IS NULL").fetchone()[0]
    finally:
        db.close()
    run_date = run["published_at"][:10]
    proposal, suggestions, without, pending = [], [], [], []
    for row in rows:
        key = [row["tipo"], row["scc"], row["sbs"], row["codigo"], row["descripcion"]]
        if row["decision"] in (DECISION_ACCEPT, DECISION_OTHER):
            proposal.append([*key, row["d_cudim"], names.get(row["d_cudim"]), manual_observation(row), row["decided_by"], row["decided_at"], row["nota"]])
        elif row["decision"] == DECISION_NONE:
            without.append([row["codigo_sgh"], *key, row["propuesta_cudim"], row["decided_by"], row["decided_at"], row["nota"]])
        elif row["metodo"] in hc.MATCHED_METHODS:
            # Sin la confirmación de una persona no es una homologación: va aparte.
            suggestions.append([row["codigo_sgh"], *key, row["metodo"], row["cudim"], names.get(row["cudim"]), row["puntaje"]])
        else:
            pending.append([row["codigo_sgh"], *key, row["metodo"], row["cudim"], names.get(row["cudim"]), row["puntaje"], row["motivo"]])
    summary_rows = [
        ["HOMOLOGACIÓN SGH – CUDIM · RESULTADO VALIDADO", None],
        ["Generado el", now_utc()], ["Generado por", generated_by],
        ["Cruce publicado el", run["published_at"]], ["Publicado por", run["published_by"]],
        ["Parquet de SIS.ITEMS", run["items_path"]], ["Fecha del Parquet", run["items_date"]],
        ["Excel de entrada", run["input_path"]], ["Formato", f"v{run['format_version']}"],
        ["Oracle", "No se consultó ni se modificó. Este archivo es solo una propuesta."],
        ["Responsabilidad", RESPONSIBILITY_NOTE],
        [None, None],
        ["Artículos cruzados", len(rows)],
        ["  Con CUDIM validado por una persona (hoja Propuesta ITEMS)", len(proposal)],
        ["  Validados como sin CUDIM", len(without)],
        ["  Sugerencias casi seguras que nadie ha validado", len(suggestions)],
        ["  Pendientes de validar", len(pending)],
        ["  Suma de las cuatro partes", len(proposal) + len(without) + len(suggestions) + len(pending)],
        ["Artículos excluidos antes del cruce", run["excluded"]],
        ["Validaciones de artículos que ya no están en el cruce", orphans],
    ]
    if len(rows) != len(proposal) + len(without) + len(suggestions) + len(pending):
        raise RuntimeError("La cuenta de artículos del Excel final no cuadra.")
    sheets = [
        ("Resumen", None, ["Concepto", "Valor"], summary_rows),
        ("Propuesta ITEMS", "Solo artículos validados por una persona. Valores para dos campos nuevos de SIS.ITEMS; no se aplicó nada en Oracle.",
         [*hc.ITEM_KEY_FIELDS, "DESCRIPCION", "CUDIM_CODIGO", "NOMBRE_CUDIM", "CUDIM_OBSERVACION", "VALIDADO_POR", "VALIDADO_EL", "NOTA"], proposal),
        ("Sugerencias sin validar", "Coincidencias casi seguras que nadie ha confirmado. No forman parte de la propuesta hasta que una persona las valide.",
         ["CODIGO_SGH", *hc.ITEM_KEY_FIELDS, "DESCRIPCION", "METODO", "CUDIM_SUGERIDO", "NOMBRE_CUDIM", "PUNTAJE"], suggestions),
        ("Sin CUDIM", "Artículos que una persona marcó como sin código CUDIM.",
         ["CODIGO_SGH", *hc.ITEM_KEY_FIELDS, "DESCRIPCION", "CUDIM_PROPUESTO", "VALIDADO_POR", "VALIDADO_EL", "NOTA"], without),
        ("Pendientes", "Artículos por revisar o sin coincidencia que nadie ha validado. No forman parte de la propuesta.",
         ["CODIGO_SGH", *hc.ITEM_KEY_FIELDS, "DESCRIPCION", "METODO", "CUDIM_PROPUESTO", "NOMBRE_CUDIM", "PUNTAJE", "MOTIVO"], pending),
        ("Auditoria", "Cada validación, cambio o reapertura, en orden.",
         ["CODIGO_SGH", "ACCION", "CUDIM", "NOTA", "DECISION_ANTERIOR", "CUDIM_ANTERIOR", "USUARIO", "FECHA"], [list(row) for row in audit]),
    ]
    buffer = BytesIO()
    hc.write_workbook(buffer, sheets)
    return buffer.getvalue()
