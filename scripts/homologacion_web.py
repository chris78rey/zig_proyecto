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
# Un artículo puede tener varios CUDIM: el de la respuesta y otros agregados.
# Si tiene varios, uno puede marcarse como principal; no es obligatorio.
ACTION_ADD = "AGREGAR"           # agrega otro CUDIM a un artículo ya respondido
ACTION_REMOVE = "QUITAR"         # quita un CUDIM agregado
ACTION_PRINCIPAL = "PRINCIPAL"   # marca cuál de sus CUDIM es el principal
ACTION_NO_PRINCIPAL = "SIN_PRINCIPAL"
CUDIM_ACTIONS = (ACTION_ADD, ACTION_REMOVE, ACTION_PRINCIPAL, ACTION_NO_PRINCIPAL)
METHOD_MANUAL = "REVISION_MANUAL"
# Autor de las respuestas cargadas en bloque desde un Excel ya homologado: nadie las validó en pantalla.
FILE_LOAD_USER = "CARGA_EXCEL"
RESPONSIBILITY_NOTE = ("Las coincidencias fueron sugeridas automáticamente por similitud de nombres y validadas por el personal "
                       "técnico indicado en cada fila. La propuesta solo incluye artículos validados por una persona.")

# Estado de un artículo en la pantalla -> condición SQL sobre hom_items (i) y hom_decisions (d).
STATES = {
    "por_revisar": ("d.codigo_sgh IS NULL AND i.metodo = ?", (hc.METHOD_REVIEW,)),
    "sin_coincidencia": ("d.codigo_sgh IS NULL AND i.metodo = ?", (hc.METHOD_NONE,)),
    "automaticos": (f"d.codigo_sgh IS NULL AND i.metodo IN ({','.join('?' * len(hc.MATCHED_METHODS))})", hc.MATCHED_METHODS),
    "validados": ("d.codigo_sgh IS NOT NULL", ()),
    "por_archivo": ("d.decided_by = ?", (FILE_LOAD_USER,)),   # parte de «validados»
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
CREATE TABLE IF NOT EXISTS hom_extra_cudims (
    codigo_sgh TEXT NOT NULL, cudim TEXT NOT NULL, added_by TEXT NOT NULL, added_at TEXT NOT NULL,
    PRIMARY KEY (codigo_sgh, cudim));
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
    if "principal" not in {row["name"] for row in db.execute("PRAGMA table_info(hom_decisions)")}:
        # Bases anteriores a los varios CUDIM: la columna nace vacía (sin principal).
        db.execute("ALTER TABLE hom_decisions ADD COLUMN principal TEXT")
    return db


def item_cudims(db, code, base):
    """CUDIM de un artículo respondido: el de la respuesta primero, luego los agregados."""
    extras = [row[0] for row in db.execute("SELECT cudim FROM hom_extra_cudims WHERE codigo_sgh=? ORDER BY added_at, cudim", (code,))]
    return ([base] if base else []) + [cudim for cudim in extras if cudim != base]


def extras_for(db, codes):
    result = {}
    codes = list(codes)
    for offset in range(0, len(codes), 900):
        batch = codes[offset:offset + 900]
        for code, cudim in db.execute(f"SELECT codigo_sgh, cudim FROM hom_extra_cudims WHERE codigo_sgh IN ({','.join('?' * len(batch))}) "
                                      "ORDER BY added_at, cudim", batch):
            result.setdefault(code, []).append(cudim)
    return result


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


def item_payload(row, catalog_names, username, is_admin, extras=()):
    decision = None
    if row["decision"]:
        codes = ([row["d_cudim"]] if row["d_cudim"] else []) + [cudim for cudim in extras if cudim != row["d_cudim"]]
        decision = {"decision": row["decision"], "cudim": row["d_cudim"], "nombre": catalog_names.get(row["d_cudim"]),
                    "nota": row["nota"], "by": row["decided_by"], "at": row["decided_at"],
                    "cudims": [{"cudim": cudim, "nombre": catalog_names.get(cudim), "agregado": index > 0}
                               for index, cudim in enumerate(codes)],
                    "principal": row["principal"] if len(codes) > 1 else None}
    return {
        "codigo_sgh": row["codigo_sgh"],
        "clave": {"TIPO": row["tipo"], "SBS_SCC_CODIGO": row["scc"], "SBS_CODIGO": row["sbs"], "CODIGO": row["codigo"]},
        "descripcion": row["descripcion"], "unidad": row["unidad"], "metodo": row["metodo"], "puntaje": row["puntaje"],
        "medidas": row["medidas"], "motivo": row["motivo"], "candidatos": json.loads(row["candidatos"]),
        "decision": decision,
        "can_change": decision is None or is_admin or decision["by"].casefold() == username.casefold(),
    }


ITEM_SELECT = ("SELECT i.*, d.decision, d.cudim AS d_cudim, d.nota, d.decided_by, d.decided_at, d.principal "
               "FROM hom_items i LEFT JOIN hom_decisions d USING (codigo_sgh) ")


def catalog_names_for(db, rows, extras=None):
    codes = sorted({row["d_cudim"] for row in rows if row["d_cudim"]} | {cudim for values in (extras or {}).values() for cudim in values})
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
        extras = extras_for(db, [row["codigo_sgh"] for row in rows if row["decision"]])
        names = catalog_names_for(db, rows, extras)
        return {"total": total, "page": page, "pages": pages,
                "items": [item_payload(row, names, username, is_admin, extras.get(row["codigo_sgh"], ())) for row in rows]}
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
    if decision not in (*DECISIONS, DECISION_REOPEN, *CUDIM_ACTIONS):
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
            if decision in CUDIM_ACTIONS:
                chosen = change_cudims(db, item, previous, decision, cudim, username)
            elif decision == DECISION_REOPEN:
                if not previous:
                    raise DecisionError(409, "El artículo no tiene una validación que reabrir.")
                chosen = None
                db.execute("DELETE FROM hom_decisions WHERE codigo_sgh=?", (code,))
                db.execute("DELETE FROM hom_extra_cudims WHERE codigo_sgh=?", (code,))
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
                # Los CUDIM agregados siguen si la respuesta tiene código; el principal, si sigue entre ellos.
                if chosen:
                    db.execute("DELETE FROM hom_extra_cudims WHERE codigo_sgh=? AND cudim=?", (code, chosen))
                else:
                    db.execute("DELETE FROM hom_extra_cudims WHERE codigo_sgh=?", (code,))
                codes = item_cudims(db, code, chosen)
                principal = previous["principal"] if previous and previous["principal"] in codes and len(codes) > 1 else None
                db.execute("INSERT OR REPLACE INTO hom_decisions (codigo_sgh,decision,cudim,nota,decided_by,decided_at,"
                           "propuesta_metodo,propuesta_cudim,propuesta_puntaje,principal) VALUES (?,?,?,?,?,?,?,?,?,?)",
                           (code, decision, chosen, note or None, username, now_utc(), item["metodo"], item["cudim"], item["puntaje"],
                            principal))
            db.execute("INSERT INTO hom_audit (codigo_sgh,accion,cudim,nota,decision_anterior,cudim_anterior,usuario,fecha) "
                       "VALUES (?,?,?,?,?,?,?,?)",
                       (code, decision, chosen, note or None, previous["decision"] if previous else None,
                        previous["cudim"] if previous else None, username, now_utc()))
        row = db.execute(f"{ITEM_SELECT} WHERE i.codigo_sgh=?", (code,)).fetchone()
        extras = extras_for(db, [code])
        return item_payload(row, catalog_names_for(db, [row], extras), username, is_admin, extras.get(code, ()))
    finally:
        db.close()


def change_cudims(db, item, previous, action, cudim, username):
    """Agrega o quita un CUDIM de un artículo ya respondido, o marca su principal.
    Devuelve el código afectado (para la auditoría)."""
    code = item["codigo_sgh"]
    if not previous or not previous["cudim"]:
        raise DecisionError(409, "Primero responda el artículo con un código CUDIM; luego puede agregar otros.")
    cudim = cudim.strip() if isinstance(cudim, str) else ""
    codes = item_cudims(db, code, previous["cudim"])
    if action == ACTION_ADD:
        if not cudim or not db.execute("SELECT 1 FROM hom_catalog WHERE cudim=?", (cudim,)).fetchone():
            raise DecisionError(400, "El código CUDIM elegido no está en el catálogo.")
        if cudim in codes:
            raise DecisionError(409, f"El artículo ya tiene el CUDIM {cudim}.")
        db.execute("INSERT INTO hom_extra_cudims VALUES (?,?,?,?)", (code, cudim, username, now_utc()))
        return cudim
    if action == ACTION_REMOVE:
        if cudim == previous["cudim"]:
            raise DecisionError(409, "El CUDIM de la respuesta no se quita aquí: use «Reabrir» para cambiarlo.")
        if cudim not in codes:
            raise DecisionError(409, f"El artículo no tiene el CUDIM {cudim}.")
        db.execute("DELETE FROM hom_extra_cudims WHERE codigo_sgh=? AND cudim=?", (code, cudim))
        remaining = [value for value in codes if value != cudim]
        if previous["principal"] == cudim or len(remaining) < 2:
            db.execute("UPDATE hom_decisions SET principal=NULL WHERE codigo_sgh=?", (code,))
        return cudim
    if action == ACTION_PRINCIPAL:
        if len(codes) < 2:
            raise DecisionError(409, "El principal solo se marca cuando el artículo tiene más de un CUDIM.")
        if cudim not in codes:
            raise DecisionError(409, f"El artículo no tiene el CUDIM {cudim}.")
        db.execute("UPDATE hom_decisions SET principal=? WHERE codigo_sgh=?", (cudim, code))
        return cudim
    db.execute("UPDATE hom_decisions SET principal=NULL WHERE codigo_sgh=?", (code,))
    return previous["principal"]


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
                          "d.propuesta_cudim, d.propuesta_puntaje, d.principal FROM hom_items i LEFT JOIN hom_decisions d USING (codigo_sgh) "
                          "ORDER BY i.codigo_sgh").fetchall()
        added = {}
        for extra in db.execute("SELECT codigo_sgh, cudim, added_by, added_at FROM hom_extra_cudims ORDER BY added_at, cudim"):
            added.setdefault(extra["codigo_sgh"], []).append(dict(extra))
        names = dict(db.execute("SELECT cudim, nombre FROM hom_catalog"))
        audit = db.execute("SELECT codigo_sgh,accion,cudim,nota,decision_anterior,cudim_anterior,usuario,fecha FROM hom_audit ORDER BY id").fetchall()
        orphans = db.execute("SELECT COUNT(*) FROM hom_decisions d LEFT JOIN hom_items i USING (codigo_sgh) WHERE i.codigo_sgh IS NULL").fetchone()[0]
    finally:
        db.close()
    run_date = run["published_at"][:10]
    proposal, suggestions, without, pending, pairs, undecided_principal = [], [], [], [], [], []
    multiple = 0
    for row in rows:
        key = [row["tipo"], row["scc"], row["sbs"], row["codigo"], row["descripcion"]]
        if row["decision"] in (DECISION_ACCEPT, DECISION_OTHER):
            extras = [extra for extra in added.get(row["codigo_sgh"], []) if extra["cudim"] != row["d_cudim"]]
            codes = [row["d_cudim"], *(extra["cudim"] for extra in extras)]
            principal = row["principal"] if len(codes) > 1 and row["principal"] in codes else None
            # SIS.ITEMS tiene un solo campo: va el único CUDIM o el principal; nunca uno elegido al azar.
            single = codes[0] if len(codes) == 1 else principal
            observation = manual_observation(row)
            if len(codes) > 1:
                multiple += 1
                observation += (f" Tiene {len(codes)} códigos CUDIM ({', '.join(codes)}); "
                                + (f"principal: {principal}." if principal else "sin principal definido: ver hoja Propuesta ITEMS_CUDIM."))
                if not principal:
                    undecided_principal.append([row["codigo_sgh"], *key, ", ".join(codes), row["decided_by"]])
            proposal.append([*key, single, names.get(single), observation, row["decided_by"], row["decided_at"], row["nota"]])
            mark = lambda cudim: "SÍ" if len(codes) == 1 or cudim == principal else "NO" if principal else "SIN DEFINIR"
            pairs.append([*key, row["d_cudim"], names.get(row["d_cudim"]), mark(row["d_cudim"]), "Respuesta", row["decided_by"], row["decided_at"]])
            pairs.extend([*key, extra["cudim"], names.get(extra["cudim"]), mark(extra["cudim"]), "Agregado", extra["added_by"], extra["added_at"]]
                         for extra in extras)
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
        ["Artículos validados con más de un CUDIM", multiple],
        ["  Sin principal definido (CUDIM_CODIGO vacío)", len(undecided_principal)],
        ["Artículos excluidos antes del cruce", run["excluded"]],
        ["Validaciones de artículos que ya no están en el cruce", orphans],
    ]
    if len(rows) != len(proposal) + len(without) + len(suggestions) + len(pending):
        raise RuntimeError("La cuenta de artículos del Excel final no cuadra.")
    sheets = [
        ("Resumen", None, ["Concepto", "Valor"], summary_rows),
        ("Propuesta ITEMS", "Solo artículos validados por una persona. Valores para dos campos nuevos de SIS.ITEMS; no se aplicó nada en Oracle.",
         [*hc.ITEM_KEY_FIELDS, "DESCRIPCION", "CUDIM_CODIGO", "NOMBRE_CUDIM", "CUDIM_OBSERVACION", "VALIDADO_POR", "VALIDADO_EL", "NOTA"], proposal),
        ("Propuesta ITEMS_CUDIM", "Un artículo puede tener varios CUDIM: una fila por cada par artículo–CUDIM validado. "
         "PRINCIPAL dice SÍ en el único o el principal, y SIN DEFINIR si tiene varios y nadie marcó el principal.",
         [*hc.ITEM_KEY_FIELDS, "DESCRIPCION", "CUDIM_CODIGO", "NOMBRE_CUDIM", "PRINCIPAL", "ORIGEN", "REGISTRADO_POR", "REGISTRADO_EL"], pairs),
        ("Varios sin principal", "Artículos con más de un CUDIM sin principal: su CUDIM_CODIGO en Propuesta ITEMS queda vacío hasta que se marque uno.",
         ["CODIGO_SGH", *hc.ITEM_KEY_FIELDS, "DESCRIPCION", "CUDIM_CODIGOS", "VALIDADO_POR"], undecided_principal),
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


STATE_LABELS = {hc.METHOD_REVIEW: "Por revisar", hc.METHOD_NONE: "Sin coincidencia"}
STATE_AUTOMATIC = "Automático (confirmar)"


def item_key(tipo, scc, sbs, codigo):
    """Clave comparable entre SIS.ITEMS y el cruce: «01» y «1» son la misma sección."""
    def clean(value):
        text = str(value if value is not None else "").strip()
        return str(int(text)) if text.isdigit() else text.upper()
    return clean(tipo), clean(scc), clean(sbs), clean(codigo)


def representatives(pending, empate_groups):
    """De cada grupo de artículos parecidos deja uno solo entre los pendientes.

    `pending` es {clave: codigo_sgh}. `empate_groups` es una lista de
    (maestro o None, [claves]): un subgrupo ya unido trae su maestro; un grupo
    sin decidir trae None. Devuelve (códigos a ocultar, {código que queda:
    cuántos parecidos tiene detrás})."""
    hidden, behind = set(), {}
    for master, members in empate_groups:
        order = ([master] if master else []) + [key for key in members if key != master]
        present = [key for key in order if key in pending]
        if not present:
            continue
        # Si el maestro ya está homologado, los demás se van a eliminar: no hace falta listarlos.
        keep = None if master and master not in pending else present[0]
        hidden.update(pending[key] for key in present if key != keep)
        if keep:
            behind[pending[keep]] = len(members) - 1
    return hidden, behind


def pending_by_section_workbook(generated_by, section_names, empate_groups, empate_label, db_path=None):
    """Excel de lo que falta homologar, por sección y subsección, para repartir el trabajo.

    `section_names` trae los nombres de SIS.SECCIONES y SIS.SUBSECCIONES;
    `empate_groups`, los grupos de la comparación de empates (ver `representatives`).
    Solo lee. Devuelve bytes o None si no hay cruce publicado."""
    from item_rules import is_donation

    db = connect(db_path)
    try:
        run = current_run(db)
        if not run:
            return None
        rows = db.execute("SELECT i.codigo_sgh, i.tipo, i.scc, i.sbs, i.codigo, i.descripcion, i.unidad, i.metodo, i.cudim, i.puntaje "
                          "FROM hom_items i LEFT JOIN hom_decisions d USING (codigo_sgh) WHERE d.codigo_sgh IS NULL "
                          "ORDER BY i.scc, i.sbs, i.codigo_sgh").fetchall()
        totals = {}
        for scc, sbs, count in db.execute("SELECT scc, sbs, COUNT(*) FROM hom_items GROUP BY scc, sbs"):
            key = item_key("", scc, sbs, "")[1:3]
            totals[key] = totals.get(key, 0) + count
        names = dict(db.execute("SELECT cudim, nombre FROM hom_catalog"))
    finally:
        db.close()

    sections = {item_key("", code, "", "")[1]: name for code, name in section_names.get("sections", {}).items()}
    subsections = {item_key("", scc, sbs, "")[1:3]: name for (scc, sbs), name in section_names.get("subsections", {}).items()}
    pending = {item_key(row["tipo"], row["scc"], row["sbs"], row["codigo"]): row["codigo_sgh"] for row in rows}
    hidden, behind = representatives(pending, empate_groups)

    detail, by_subsection = [], {}
    for row in rows:
        if row["codigo_sgh"] in hidden:
            continue
        scc, sbs = item_key("", row["scc"], row["sbs"], "")[1:3]
        state = STATE_LABELS.get(row["metodo"], STATE_AUTOMATIC)
        proposed = row["metodo"] != hc.METHOD_NONE
        donation = "SÍ" if is_donation(row["descripcion"]) else ""
        detail.append([row["scc"], sections.get(scc, ""), row["sbs"], subsections.get((scc, sbs), ""), row["codigo_sgh"],
                       row["descripcion"], row["unidad"], state, row["cudim"] if proposed else None,
                       names.get(row["cudim"]) if proposed else None, row["puntaje"] if proposed else None,
                       donation, behind.get(row["codigo_sgh"])])
        entry = by_subsection.setdefault((scc, sbs), [row["scc"], sections.get(scc, ""), row["sbs"], subsections.get((scc, sbs), ""),
                                                     totals.get((scc, sbs), 0), 0, 0, 0, 0, 0])
        entry[5] += 1
        entry[{"Por revisar": 6, "Sin coincidencia": 7}.get(state, 8)] += 1
        entry[9] += bool(donation)
    subsection_rows = list(by_subsection.values())
    by_section = {}
    for entry in subsection_rows:
        section = by_section.setdefault(entry[0], [entry[0], entry[1], 0, 0, 0, 0, 0, 0])
        for index in range(6):
            section[2 + index] += entry[4 + index]
    section_rows = sorted(by_section.values(), key=lambda entry: -entry[3])
    counts = ["PENDIENTES", "POR REVISAR", "SIN COINCIDENCIA", "AUTOMÁTICO (CONFIRMAR)", "DE DONACIÓN"]
    notes = [
        ["Generado el", now_utc()], ["Generado por", generated_by],
        ["Cruce publicado el", run["published_at"]], ["Artículos del cruce al", run["items_date"]],
        ["Artículos del cruce", sum(totals.values())],
        ["Pendientes (sin respuesta en la web)", len(rows)],
        ["  Parecidos no listados", len(hidden)],
        ["  Filas del detalle", len(detail)],
        [None, None],
        ["Para qué sirve", "La sección y la subsección indican qué área conoce el artículo y puede homologarlo."],
        ["Pendiente", "Artículo que nadie ha respondido en la web. «Automático (confirmar)»: la herramienta propuso un CUDIM "
                      "casi seguro y falta que una persona lo confirme."],
        ["Artículos parecidos", f"Según {empate_label}. De cada grupo sale un solo artículo de referencia; si ya se eligió un maestro, "
                                "sale el maestro, y si el maestro ya está homologado no sale ninguno. La columna «PARECIDOS NO LISTADOS» "
                                "dice cuántos hay detrás de cada fila. Los marcados «No empatar» salen cada uno por su lado."],
        ["Donación", "Marcados con la regla de donación (una palabra que empieza por «DONAC» o «(D)» al final). El cruce puede ser anterior a esa regla."],
        ["Oracle", "Solo se leyeron los nombres de secciones y subsecciones. No se modificó nada."],
    ]
    if not sections:
        notes.append(["Aviso", "No se pudieron leer los nombres de las secciones en Oracle; solo salen los códigos."])
    sheets = [
        ("Resumen", None, ["Concepto", "Valor"], notes),
        ("Por subsección", "Lo que falta homologar en cada subsección.",
         ["SECCIÓN", "NOMBRE SECCIÓN", "SUBSECCIÓN", "NOMBRE SUBSECCIÓN", "TOTAL ARTÍCULOS", *counts], subsection_rows),
        ("Por sección", "Las secciones con más pendientes primero.",
         ["SECCIÓN", "NOMBRE SECCIÓN", "TOTAL ARTÍCULOS", *counts], section_rows),
        ("Detalle pendientes", "Un artículo por fila. Filtre por sección o subsección para ver lo de cada área.",
         ["SECCIÓN", "NOMBRE SECCIÓN", "SUBSECCIÓN", "NOMBRE SUBSECCIÓN", "CÓDIGO SGH", "DESCRIPCIÓN", "UNIDAD", "ESTADO",
          "CUDIM PROPUESTO", "NOMBRE CUDIM PROPUESTO", "PUNTAJE", "DONACIÓN", "PARECIDOS NO LISTADOS"], detail),
    ]
    buffer = BytesIO()
    hc.write_workbook(buffer, sheets)
    return buffer.getvalue()
