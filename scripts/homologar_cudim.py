#!/usr/bin/env python3
"""Homologación de artículos del SGH (SIS.ITEMS) contra el catálogo CUDIM.

No se conecta a Oracle: lee un Parquet de SIS.ITEMS ya exportado y un Excel de
entrada con el catálogo y las exclusiones, y escribe un Excel con el resultado.

    python3 scripts/homologar_cudim.py --plantilla
    python3 scripts/homologar_cudim.py --validar --entrada cudim/entrada_homologacion_cudim.xlsx
    python3 scripts/homologar_cudim.py --items <part-00001.parquet> --entrada cudim/entrada_homologacion_cudim.xlsx
    python3 scripts/homologar_cudim.py --items <part-00001.parquet> --publicar <usuario>   # y lo deja en la web

Reglas y formato: docs/architecture/homologacion-cudim.md
"""
import argparse
import re
import sys
import time
import unicodedata
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from item_rules import DONATION_RULE, is_donation  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]

# --- Contrato del Excel de entrada -----------------------------------------
# Única definición del formato: la plantilla, la validación y la lectura salen
# de aquí. Si cambia una hoja o una columna, sube FORMAT_VERSION.
FORMAT_VERSION = "1"
CATALOG_SHEET = "catalogo_cudim"
EXCLUDE_SHEET = "excluir_sgh"
# (columna, obligatoria, descripción)
CATALOG_COLUMNS = (
    ("cudim", True, "Código CUDIM. Único en la hoja."),
    ("nombre_generico", True, "Nombre genérico del dispositivo. Es el texto que se compara."),
    ("sinonimos", False, "Otros nombres, separados por coma o punto y coma. Solo se usan para coincidencia exacta."),
    ("unidad_rpis", False, "Unidad de la RPIS. Informativa."),
    ("matriz_msp", False, "Matriz del MSP. Informativa."),
    ("especialidad", False, "Especialidad. Informativa."),
    ("usado_he1", False, "SI/NO: el hospital declara usarlo. Ordena la hoja «CUDIM sin usar»."),
    ("consumo_2025", False, "Consumo anual. Informativo."),
    ("precio_unitario", False, "Precio unitario. Informativo."),
)
EXCLUDE_COLUMNS = (
    ("codigo_sgh", True, "Código del artículo: TIPO + sección-subsección-código con 3 dígitos (I001-001-002). Único."),
    ("descripcion", False, "Descripción del artículo. Informativa."),
    ("fuente", False, "De dónde sale la exclusión. Informativa."),
    ("accion_sugerida", False, "Qué hacer con el artículo. Informativa."),
)
# Columnas que traía el primer archivo y que el script recalcula por su cuenta.
IGNORED_COLUMNS = ("texto_norm", "sinonimos_norm", "numeros_medida")
SGH_CODE_RE = re.compile(r"[A-Z]\d{3,}-\d{3,}-\d{3,}")
EXAMPLE_PREFIX = "EJEMPLO"

# --- Reglas del cruce -------------------------------------------------------
ITEM_KEY_FIELDS = ("TIPO", "SBS_SCC_CODIGO", "SBS_CODIGO", "CODIGO")
REVIEW_THRESHOLD = 85.0   # por debajo no hay coincidencia
HIGH_THRESHOLD = 94.0     # desde aquí, con medidas iguales, se homologa solo
# Dos palabras cuentan como la misma si se parecen al menos esto (erratas y
# género). Una palabra sin pareja en el otro lado impide homologar solo:
# «talla grande» frente a «talla extra grande».
WORD_MATCH = 80.0
TIE_MARGIN = 3.0          # candidatos a menos de estos puntos del mejor compiten
TOP_CANDIDATES = 10
CHUNK_ROWS = 1000

METHOD_EXACT = "EXACTO"
METHOD_SYNONYM = "EXACTO_SINONIMO"
METHOD_HIGH = "SIMILITUD_ALTA"
METHOD_REVIEW = "SIMILITUD_REVISAR"
METHOD_NONE = "SIN_COINCIDENCIA"
MATCHED_METHODS = (METHOD_EXACT, METHOD_SYNONYM, METHOD_HIGH)
SCORER_NAME = "RapidFuzz, promedio de token_sort_ratio y token_set_ratio"

MEASURES_EQUAL = "IGUALES"
MEASURES_PARTIAL = "PARCIALES"
MEASURES_DIFFERENT = "DISTINTAS"
MEASURE_RANK = {MEASURES_EQUAL: 2, MEASURES_PARTIAL: 1, MEASURES_DIFFERENT: 0}

# SIN y NO no están aquí: «sin balón» y «con balón» son artículos distintos.
STOP_WORDS = frozenset("DE DEL LA EL LOS LAS PARA CON POR EN Y O A AL X UN UNA TIPO".split())
# Unidades que se escriben de dos formas.
UNIT_ALIASES = {"CC": "ML", "GR": "G", "MTS": "M", "LT": "L", "LTS": "L"}
# Etiquetas internas del SGH que no describen el artículo.
NOISE_WORDS = frozenset("USOC DONACION UND UNID UNIDAD UNIDADES".split())
TOLERANCE_RE = re.compile(r"\(?\s*(?:\+\s*/\s*-|±|MAS\s*[/-]?\s*MENOS)\s*\d+(?:[.,]\d+)?\s*(?:MM|CM|ML|M|G|GR|FR)?\b\s*\)?")
NUMBER_RE = re.compile(r"\d+(?:\.\d+)?")
NUMBER_MARKERS = frozenset("N NO NRO NUM NUMERO".split())
NEGATIONS = frozenset("SIN NO".split())


class InputError(Exception):
    """El Excel o el Parquet de entrada no cumple el formato."""


def normalize(value):
    """Texto comparable: mayúsculas sin tildes, decimales con punto, sin
    tolerancias (+/- 3 cm), sin palabras vacías ni etiquetas del SGH y con el
    plural simple recortado. Se aplica igual a los dos lados."""
    text = unicodedata.normalize("NFKD", str(value or ""))
    text = "".join(char for char in text if not unicodedata.combining(char)).upper()
    text = TOLERANCE_RE.sub(" ", text)
    text = re.sub(r"(?<=\d),(?=\d)", ".", text)
    text = re.sub(r"(\d)([A-Z])", r"\1 \2", text)
    text = re.sub(r"\bX(?=\d)", "X ", text)
    text = re.sub(r"[^A-Z0-9.]+", " ", text)
    text = re.sub(r"(?<!\d)\.|\.(?!\d)", " ", text)
    words = []
    raw = text.split()
    for position, word in enumerate(raw):
        if word in STOP_WORDS or word in NOISE_WORDS:
            continue
        # «N° 2», «No. 2» y «# 2» son el mismo número de talla.
        if word in NUMBER_MARKERS and position + 1 < len(raw) and NUMBER_RE.fullmatch(raw[position + 1]):
            continue
        word = UNIT_ALIASES.get(word, word)
        if len(word) > 4 and word.endswith("S") and not word[0].isdigit():
            word = word[:-1]
        words.append(word)
    return " ".join(words)


def measure_numbers(normalized):
    """Números del texto normalizado, sin repetir y en forma canónica (2.0 = 2)."""
    return frozenset(format(float(word), "g") for word in normalized.split() if NUMBER_RE.fullmatch(word))


def negations(normalized):
    """Lo que el texto niega: «SIN BALON», «NO CEMENTADA»."""
    words = normalized.split()
    return frozenset((word, words[index + 1]) for index, word in enumerate(words[:-1]) if word in NEGATIONS)


def unmatched_words(left, right):
    """Palabras (no números) de cada texto que no tienen pareja en el otro."""
    from rapidfuzz import fuzz

    left_words = [word for word in dict.fromkeys(left.split()) if not NUMBER_RE.fullmatch(word)]
    right_words = [word for word in dict.fromkeys(right.split()) if not NUMBER_RE.fullmatch(word)]

    def alone(words, others):
        return [word for word in words if not any(fuzz.ratio(word, other) >= WORD_MATCH for other in others)]

    return alone(left_words, right_words), alone(right_words, left_words)


def compare_measures(left, right):
    if left == right:
        return MEASURES_EQUAL
    if left <= right or right <= left:
        return MEASURES_PARTIAL
    return MEASURES_DIFFERENT


def sgh_code(item):
    return "{}{}-{}-{}".format(str(item["TIPO"] or ""), *(str(item[field] or "").zfill(3) for field in ITEM_KEY_FIELDS[1:]))


def split_synonyms(value):
    return [part.strip() for part in re.split(r"[;,]", str(value or "")) if part.strip()]


# --- Lectura y validación ---------------------------------------------------

def read_sheet(workbook, title, columns, problems):
    """Filas de la hoja como diccionarios, solo con las columnas del contrato."""
    if title not in workbook.sheetnames:
        problems.append(f"Falta la hoja «{title}».")
        return []
    rows = workbook[title].iter_rows(values_only=True)
    header = [str(cell).strip() if cell is not None else "" for cell in next(rows, ())]
    missing = [name for name, required, _ in columns if required and name not in header]
    if missing:
        problems.append(f"Hoja «{title}»: faltan las columnas obligatorias {', '.join(missing)}.")
        return []
    repeated = [name for name, count in Counter(name for name in header if name).items() if count > 1]
    if repeated:
        problems.append(f"Hoja «{title}»: columnas repetidas {', '.join(repeated)}.")
        return []
    known = {name for name, _, _ in columns}
    positions = {name: index for index, name in enumerate(header) if name in known}
    records = []
    for number, row in enumerate(rows, start=2):
        if all(cell is None or str(cell).strip() == "" for cell in row):
            continue
        record = {name: None for name in known}
        for name, index in positions.items():
            cell = row[index] if index < len(row) else None
            record[name] = cell.strip() if isinstance(cell, str) else cell
        record["_row"] = number
        records.append(record)
    return records


def load_input(path):
    """Devuelve (catálogo, exclusiones) o lanza InputError con todos los problemas."""
    from openpyxl import load_workbook

    path = Path(path)
    if not path.is_file():
        raise InputError(f"No existe el archivo de entrada: {path}")
    try:
        workbook = load_workbook(path, read_only=True, data_only=True)
    except Exception as error:
        raise InputError(f"No se pudo abrir {path} como Excel (.xlsx): {type(error).__name__}") from error
    problems = []
    catalog = read_sheet(workbook, CATALOG_SHEET, CATALOG_COLUMNS, problems)
    excluded = read_sheet(workbook, EXCLUDE_SHEET, EXCLUDE_COLUMNS, problems)
    workbook.close()

    def check_unique(records, sheet, column):
        seen = {}
        for record in records:
            value = "" if record[column] is None else str(record[column]).strip()
            record[column] = value
            if not value:
                problems.append(f"Hoja «{sheet}», fila {record['_row']}: «{column}» está vacío.")
            elif value.upper().startswith(EXAMPLE_PREFIX):
                problems.append(f"Hoja «{sheet}», fila {record['_row']}: borra las filas de ejemplo de la plantilla.")
            elif value in seen:
                problems.append(f"Hoja «{sheet}», fila {record['_row']}: «{column}» {value} repetido (también en la fila {seen[value]}).")
            else:
                seen[value] = record["_row"]

    check_unique(catalog, CATALOG_SHEET, "cudim")
    check_unique(excluded, EXCLUDE_SHEET, "codigo_sgh")
    for record in catalog:
        if not str(record["nombre_generico"] or "").strip():
            problems.append(f"Hoja «{CATALOG_SHEET}», fila {record['_row']}: «nombre_generico» está vacío.")
    for record in excluded:
        code = record["codigo_sgh"]
        if code and not code.upper().startswith(EXAMPLE_PREFIX) and not SGH_CODE_RE.fullmatch(code):
            problems.append(f"Hoja «{EXCLUDE_SHEET}», fila {record['_row']}: código {code} no tiene el formato I001-001-002.")
    if not problems and not catalog:
        problems.append(f"La hoja «{CATALOG_SHEET}» no tiene filas.")
    if problems:
        shown = problems[:25]
        if len(problems) > len(shown):
            shown.append(f"… y {len(problems) - len(shown)} problemas más.")
        raise InputError("El Excel de entrada no cumple el formato v" + FORMAT_VERSION + ":\n  - " + "\n  - ".join(shown))
    return catalog, excluded


def load_items(path):
    import pyarrow.parquet as pq

    path = Path(path)
    if not path.is_file():
        raise InputError(f"No existe el Parquet de artículos: {path}")
    table = pq.read_table(path)
    missing = [field for field in (*ITEM_KEY_FIELDS, "DESCRIPCION") if field not in table.column_names]
    if missing:
        raise InputError(f"Al Parquet de artículos le faltan las columnas {', '.join(missing)}.")
    wanted = [field for field in (*ITEM_KEY_FIELDS, "DESCRIPCION", "UNIDAD", "ESTADO") if field in table.column_names]
    items = table.select(wanted).to_pylist()
    codes = Counter(sgh_code(item) for item in items)
    repeated = [code for code, count in codes.items() if count > 1]
    if repeated:
        raise InputError(f"El Parquet tiene {len(repeated)} artículos con la clave repetida (ej.: {repeated[0]}).")
    return items


DONATION_SOURCE = "Regla de donación"


def add_donation_exclusions(items, excluded):
    """Añade a las exclusiones los artículos de donación que no estén ya en la
    hoja excluir_sgh. No se cruzan con CUDIM."""
    listed = {record["codigo_sgh"] for record in excluded}
    added = [{"codigo_sgh": sgh_code(item), "descripcion": item.get("DESCRIPCION"), "fuente": DONATION_SOURCE,
              "accion_sugerida": f"No homologar: {DONATION_RULE}."}
             for item in items if is_donation(item.get("DESCRIPCION")) and sgh_code(item) not in listed]
    return [*excluded, *added]


# --- Cruce ------------------------------------------------------------------

def decide(text, numbers, scored, catalog_texts, catalog_numbers, exact_names, exact_synonyms,
           review_threshold=REVIEW_THRESHOLD, high_threshold=HIGH_THRESHOLD):
    """Decide la homologación de un artículo.

    `scored` es la lista [(puntaje, índice de catálogo)] de mayor a menor.
    Devuelve (método, índice elegido o None, puntaje, medidas, motivo, otros
    candidatos)."""
    if not text:
        return METHOD_NONE, None, 0.0, "", "El artículo no tiene descripción.", []
    same_name = exact_names.get(text, ())
    if len(same_name) == 1:
        return METHOD_EXACT, same_name[0], 100.0, MEASURES_EQUAL, "Descripción idéntica al nombre CUDIM.", []
    same_synonym = exact_synonyms.get(text, ()) if not same_name else ()
    if len(same_synonym) == 1:
        index = same_synonym[0]
        return (METHOD_SYNONYM, index, 100.0, compare_measures(numbers, catalog_numbers[index]),
                "Descripción idéntica a un sinónimo que solo tiene ese código CUDIM.", [])
    if not scored:
        return METHOD_NONE, None, 0.0, "", "Sin candidatos.", []
    top_score = scored[0][0]
    pool = [(MEASURE_RANK[compare_measures(numbers, catalog_numbers[index])], score, index)
            for score, index in scored if score >= top_score - TIE_MARGIN]
    pool.sort(key=lambda entry: (-entry[0], -entry[1], entry[2]))
    rank, score, chosen = pool[0]
    measures = compare_measures(numbers, catalog_numbers[chosen])
    tied = len(pool) > 1 and pool[1][0] == rank
    others = [(other_score, index) for other_score, index in scored if index != chosen][:2]
    if score < review_threshold:
        reason = f"Ningún nombre CUDIM llega a {review_threshold:g} puntos."
        if len(same_synonym) > 1:
            reason = f"Coincide con un sinónimo que comparten {len(same_synonym)} códigos CUDIM. " + reason
        return METHOD_NONE, chosen, score, measures, reason, others
    reasons = []
    if len(same_name) > 1:
        reasons.append(f"el mismo nombre está en {len(same_name)} códigos CUDIM")
    if len(same_synonym) > 1:
        reasons.append(f"coincide con un sinónimo que comparten {len(same_synonym)} códigos CUDIM")
    if score < high_threshold:
        reasons.append(f"puntaje menor que {high_threshold:g}")
    if negations(text) != negations(catalog_texts[chosen]):
        reasons.append("un lado dice SIN/NO y el otro no")
    only_sgh, only_cudim = unmatched_words(text, catalog_texts[chosen])
    if only_sgh:
        reasons.append("solo en el SGH: " + " ".join(only_sgh))
    if only_cudim:
        reasons.append("solo en el CUDIM: " + " ".join(only_cudim))
    if measures == MEASURES_PARTIAL:
        reasons.append("a un lado le faltan medidas que el otro sí tiene")
    elif measures == MEASURES_DIFFERENT:
        reasons.append("las medidas no coinciden")
    if tied:
        reasons.append(f"hay otro candidato a menos de {TIE_MARGIN:g} puntos")
    if reasons:
        return METHOD_REVIEW, chosen, score, measures, "Revisar: " + "; ".join(reasons) + ".", others
    return METHOD_HIGH, chosen, score, measures, "Nombre muy parecido, mismas palabras y medidas iguales.", others


def crossmatch(items, catalog, review_threshold=REVIEW_THRESHOLD, high_threshold=HIGH_THRESHOLD):
    """Cruza los artículos con el catálogo. Devuelve (decisiones, más parecido
    por código CUDIM): la segunda lista tiene (puntaje, índice de artículo)."""
    import numpy as np
    from rapidfuzz import fuzz, process

    item_texts = [normalize(item.get("DESCRIPCION")) for item in items]
    item_numbers = [measure_numbers(text) for text in item_texts]
    catalog_texts = [normalize(record["nombre_generico"]) for record in catalog]
    catalog_numbers = [measure_numbers(text) for text in catalog_texts]
    exact_names, exact_synonyms = defaultdict(list), defaultdict(list)
    for index, record in enumerate(catalog):
        if catalog_texts[index]:
            exact_names[catalog_texts[index]].append(index)
        for synonym in {normalize(part) for part in split_synonyms(record.get("sinonimos"))}:
            if synonym:
                exact_synonyms[synonym].append(index)

    decisions = []
    nearest_score = np.zeros(len(catalog), dtype=np.float32)
    nearest_item = np.full(len(catalog), -1, dtype=np.int64)
    keep = min(TOP_CANDIDATES, len(catalog))
    for start in range(0, len(items), CHUNK_ROWS):
        chunk = item_texts[start:start + CHUNK_ROWS]
        scores = (process.cdist(chunk, catalog_texts, scorer=fuzz.token_sort_ratio, processor=None, workers=-1, dtype=np.float32)
                  + process.cdist(chunk, catalog_texts, scorer=fuzz.token_set_ratio, processor=None, workers=-1, dtype=np.float32)) / 2
        best_rows = scores.argmax(axis=0)
        best_values = scores[best_rows, np.arange(len(catalog))]
        better = best_values > nearest_score
        nearest_score[better] = best_values[better]
        nearest_item[better] = best_rows[better] + start
        top = np.argpartition(-scores, keep - 1, axis=1)[:, :keep]
        for offset in range(len(chunk)):
            scored = sorted(((round(float(scores[offset, index]), 1), int(index)) for index in top[offset]),
                            key=lambda entry: (-entry[0], entry[1]))
            decisions.append(decide(item_texts[start + offset], item_numbers[start + offset], scored, catalog_texts, catalog_numbers,
                                    exact_names, exact_synonyms, review_threshold, high_threshold))
    nearest = [(round(float(nearest_score[index]), 1), int(nearest_item[index])) for index in range(len(catalog))]
    return decisions, nearest


def observation(method, score, measures, run_date):
    if method == METHOD_EXACT:
        detail = "descripción idéntica al nombre CUDIM"
    elif method == METHOD_SYNONYM:
        detail = "descripción idéntica a un sinónimo CUDIM"
    else:
        detail = f"similitud de texto {score:g}/100 ({SCORER_NAME}), mismas palabras y medidas {measures.lower()}"
    return f"Homologado con CUDIM por {method}: {detail}. Fecha {run_date}, formato v{FORMAT_VERSION}."


def build_report(items, catalog, excluded, items_path, input_path,
                 review_threshold=REVIEW_THRESHOLD, high_threshold=HIGH_THRESHOLD, run_date=None):
    """Arma las hojas del resultado: lista de (título, nota, cabeceras, filas)."""
    run_date = run_date or time.strftime("%Y-%m-%d")
    by_code = {sgh_code(item): item for item in items}
    excluded_codes = {record["codigo_sgh"] for record in excluded}
    crossed = [item for item in items if sgh_code(item) not in excluded_codes]
    decisions, nearest = crossmatch(crossed, catalog, review_threshold, high_threshold)

    def candidate(pair):
        return [catalog[pair[1]]["cudim"], catalog[pair[1]]["nombre_generico"], pair[0]] if pair else [None, None, None]

    item_headers = ["CODIGO_SGH", *ITEM_KEY_FIELDS, "DESCRIPCION", "UNIDAD"]
    match_headers = [*item_headers, "METODO", "CUDIM", "NOMBRE_CUDIM", "PUNTAJE", "MEDIDAS", "OBSERVACION",
                     "CUDIM_2", "NOMBRE_CUDIM_2", "PUNTAJE_2", "CUDIM_3", "NOMBRE_CUDIM_3", "PUNTAJE_3"]
    all_rows, review_rows, unmatched_rows, proposal_rows = [], [], [], []
    methods = Counter()
    assigned = defaultdict(list)  # índice de catálogo -> [(método, artículo, puntaje)]
    for item, (method, chosen, score, measures, reason, others) in zip(crossed, decisions):
        methods[method] += 1
        base = [sgh_code(item), *(item[field] for field in ITEM_KEY_FIELDS), item.get("DESCRIPCION"), item.get("UNIDAD")]
        best = candidate((score, chosen)) if chosen is not None else [None, None, None]
        extra = [value for pair in (others + [None, None])[:2] for value in candidate(pair)]
        note = observation(method, score, measures, run_date) if method in MATCHED_METHODS else reason
        row = [*base, method, best[0], best[1], best[2], measures, note, *extra]
        all_rows.append(row)
        if method in MATCHED_METHODS:
            assigned[chosen].append((method, item, score))
            proposal_rows.append([*(item[field] for field in ITEM_KEY_FIELDS), item.get("DESCRIPCION"), best[0], note])
        elif method == METHOD_REVIEW:
            assigned[chosen].append((method, item, score))
            review_rows.append([*row, None, None])
        else:
            unmatched_rows.append([*base, best[0], best[1], best[2], measures, reason])
    review_rows.sort(key=lambda row: -(row[match_headers.index("PUNTAJE")] or 0))
    unmatched_rows.sort(key=lambda row: -(row[len(item_headers) + 2] or 0))

    catalog_extra = ["unidad_rpis", "matriz_msp", "especialidad", "usado_he1", "consumo_2025", "precio_unitario"]
    unused_rows, repeated_rows = [], []
    cudim_matched = cudim_review_only = 0
    for index, record in enumerate(catalog):
        uses = assigned.get(index, [])
        if any(method in MATCHED_METHODS for method, _, _ in uses):
            cudim_matched += 1
        elif uses:
            cudim_review_only += 1
        else:
            score, item_index = nearest[index]
            near = crossed[item_index] if item_index >= 0 else None
            unused_rows.append([record["cudim"], record["nombre_generico"], *(record.get(name) for name in catalog_extra),
                                sgh_code(near) if near else None, near.get("DESCRIPCION") if near else None, score if near else None])
        if len(uses) > 1:
            for method, item, score in sorted(uses, key=lambda use: (-use[2], sgh_code(use[1]))):
                repeated_rows.append([record["cudim"], record["nombre_generico"], len(uses), sgh_code(item), item.get("DESCRIPCION"), method, score])
    unused_rows.sort(key=lambda row: (str(row[5] or "").upper() != "SI", -(row[-1] or 0), row[0]))

    excluded_rows, excluded_present = [], 0
    donations = sum(1 for record in excluded if record.get("fuente") == DONATION_SOURCE)
    for record in excluded:
        item = by_code.get(record["codigo_sgh"])
        excluded_present += item is not None
        excluded_rows.append([record["codigo_sgh"], record.get("descripcion"), record.get("fuente"), record.get("accion_sugerida"),
                              "SI" if item else "NO", item.get("DESCRIPCION") if item else None])

    matched = sum(methods[method] for method in MATCHED_METHODS)
    if len(items) != excluded_present + matched + methods[METHOD_REVIEW] + methods[METHOD_NONE]:
        raise RuntimeError("La cuenta de artículos SGH no cuadra.")
    if len(catalog) != cudim_matched + cudim_review_only + len(unused_rows):
        raise RuntimeError("La cuenta de códigos CUDIM no cuadra.")

    items_path = Path(items_path).resolve()
    summary = [
        ["HOMOLOGACIÓN SGH – CUDIM", None],
        ["Fecha de ejecución", run_date],
        ["Formato del Excel de entrada", f"v{FORMAT_VERSION}"],
        ["Excel de entrada", str(Path(input_path).resolve())],
        ["Parquet de SIS.ITEMS", str(items_path)],
        ["Fecha del Parquet (los artículos creados después no están)", time.strftime("%Y-%m-%d", time.localtime(items_path.stat().st_mtime))],
        ["Tipos de artículo en el Parquet", ", ".join(sorted({str(item["TIPO"]) for item in items}))],
        ["Oracle", "No se consultó ni se modificó. Este archivo es solo una propuesta."],
        ["Alcance", "Resultado automático por similitud de nombres, sin validar. La homologación la confirma el personal técnico en /homologacion."],
        [None, None],
        ["CUADRE DE ARTÍCULOS SGH", None],
        ["Artículos leídos del Parquet", len(items)],
        ["  Excluidos (hoja excluir_sgh y regla de donación)", excluded_present],
        ["  Homologados automáticamente (sugerencia sin validar)", matched],
        *([f"    · {method}", methods[method]] for method in MATCHED_METHODS),
        [f"  Por revisar ({METHOD_REVIEW})", methods[METHOD_REVIEW]],
        [f"  Sin homologar ({METHOD_NONE})", methods[METHOD_NONE]],
        ["  Suma de las cuatro partes", excluded_present + matched + methods[METHOD_REVIEW] + methods[METHOD_NONE]],
        [None, None],
        ["CUADRE DEL CATÁLOGO CUDIM", None],
        ["Códigos CUDIM del catálogo", len(catalog)],
        ["  Con al menos un artículo homologado", cudim_matched],
        ["  Solo propuestos en artículos por revisar", cudim_review_only],
        ["  Sin usar (ningún artículo SGH)", len(unused_rows)],
        ["  Suma de las tres partes", cudim_matched + cudim_review_only + len(unused_rows)],
        ["Códigos CUDIM propuestos para más de un artículo", len({row[0] for row in repeated_rows})],
        [None, None],
        ["EXCLUSIONES", None],
        ["Códigos en excluir_sgh", len(excluded) - donations],
        [f"Artículos de donación excluidos por regla ({DONATION_RULE})", donations],
        ["  Presentes en el Parquet (excluidos del cruce)", excluded_present],
        ["  No están en el Parquet (otro tipo o artículo nuevo)", len(excluded) - excluded_present],
        [None, None],
        ["REGLAS", None],
        ["Medida de similitud", SCORER_NAME + ", sobre el texto normalizado"],
        ["Puntaje mínimo para proponer", review_threshold],
        ["Puntaje para homologar sin revisión (con medidas iguales y sin empate)", high_threshold],
["Parecido mínimo entre dos palabras para contarlas como la misma", WORD_MATCH],
        ["Margen de empate entre candidatos", TIE_MARGIN],
    ]
    sheets = [
        ("Resumen", None, ["Concepto", "Valor"], summary),
        ("Homologacion", "Todos los artículos cruzados, uno por fila, con su método.", match_headers, all_rows),
        ("Por revisar", "Coincidencias dudosas. Llena DECISION (SI / NO / otro código CUDIM) y REVISADO_POR.",
         [*match_headers, "DECISION", "REVISADO_POR"], review_rows),
        ("SGH sin homologar", "Artículos sin coincidencia suficiente. El candidato es solo una pista.",
         [*item_headers, "CUDIM_MAS_PARECIDO", "NOMBRE_CUDIM", "PUNTAJE", "MEDIDAS", "MOTIVO"], unmatched_rows),
        ("CUDIM sin usar", "Códigos CUDIM sin ningún artículo SGH. Primero los que el hospital declara usar.",
         ["CUDIM", "NOMBRE_GENERICO", *(name.upper() for name in catalog_extra), "SGH_MAS_PARECIDO", "DESCRIPCION_SGH", "PUNTAJE"], unused_rows),
        ("CUDIM repetidos", "Códigos CUDIM propuestos para más de un artículo SGH: posibles duplicados en el SGH.",
         ["CUDIM", "NOMBRE_GENERICO", "ARTICULOS", "CODIGO_SGH", "DESCRIPCION_SGH", "METODO", "PUNTAJE"], repeated_rows),
        ("Excluidos", "Códigos de la hoja excluir_sgh y artículos de donación. No se cruzan.",
         ["CODIGO_SGH", "DESCRIPCION_ENTRADA", "FUENTE", "ACCION_SUGERIDA", "EN_PARQUET", "DESCRIPCION_SGH"], excluded_rows),
        ("Sugerencias ITEMS", "Sugerencias automáticas SIN VALIDAR para dos campos nuevos de SIS.ITEMS. La propuesta final sale de la "
                              "validación en la web (/homologacion); no se aplicó nada en Oracle.",
         [*ITEM_KEY_FIELDS, "DESCRIPCION", "CUDIM_CODIGO", "CUDIM_OBSERVACION"], proposal_rows),
    ]
    totals = {"items": len(items), "excluded": excluded_present, "matched": matched, "methods": dict(methods),
              "review": methods[METHOD_REVIEW], "unmatched": methods[METHOD_NONE], "catalog": len(catalog),
              "cudim_matched": cudim_matched, "cudim_review_only": cudim_review_only, "cudim_unused": len(unused_rows),
              "excluded_missing": len(excluded) - excluded_present}
    return sheets, totals


# --- Excel ------------------------------------------------------------------

def write_workbook(path, sheets):
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    workbook = Workbook()
    workbook.remove(workbook.active)
    header_font = Font(bold=True, color="FFFFFF")
    header_fill = PatternFill("solid", fgColor="1F4E78")
    for title, note, headers, rows in sheets:
        sheet = workbook.create_sheet(title)
        if note:
            sheet.append([note])
            sheet["A1"].font = Font(italic=True)
        sheet.append(headers)
        header_row = sheet.max_row
        for cell in sheet[header_row]:
            cell.font, cell.fill = header_font, header_fill
            cell.alignment = Alignment(vertical="center", wrap_text=True)
        for row in rows:
            sheet.append(row)
            # Una descripción que empieza por "=" no debe quedar como fórmula.
            for index, value in enumerate(row, start=1):
                if isinstance(value, str) and value.startswith("="):
                    sheet.cell(row=sheet.max_row, column=index).data_type = "s"
        sheet.freeze_panes = sheet.cell(row=header_row + 1, column=1)
        if rows and title != "Resumen":
            sheet.auto_filter.ref = f"A{header_row}:{get_column_letter(len(headers))}{sheet.max_row}"
        for index, header in enumerate(headers, start=1):
            sample = [len(str(row[index - 1])) for row in rows[:300] if index <= len(row) and row[index - 1] is not None]
            sheet.column_dimensions[get_column_letter(index)].width = min(70, max(len(str(header)) + 4, max(sample, default=0) + 2))
    if not hasattr(path, "write"):  # también admite un búfer en memoria
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
    workbook.save(path)


def write_template(path):
    """Plantilla vacía del formato de entrada, generada desde el contrato."""
    readme = [["Formato", f"v{FORMAT_VERSION}"],
              ["Uso", "Llena las dos hojas, borra las filas de ejemplo y ejecuta scripts/homologar_cudim.py."],
              ["Nombres", "No cambies los nombres de las hojas ni de las columnas. Puedes añadir columnas: se ignoran."],
              ["Oracle", "El proceso no se conecta a Oracle: los artículos salen de un Parquet de SIS.ITEMS."],
              [None, None]]
    for sheet, columns in ((CATALOG_SHEET, CATALOG_COLUMNS), (EXCLUDE_SHEET, EXCLUDE_COLUMNS)):
        readme.append([f"HOJA {sheet}", None])
        readme.extend([f"  {name} ({'obligatoria' if required else 'opcional'})", text] for name, required, text in columns)
        readme.append([None, None])
    readme.append(["Columnas ignoradas", ", ".join(IGNORED_COLUMNS) + ": si vienen, el script las recalcula."])
    catalog_examples = [
        [f"{EXAMPLE_PREFIX}-001", "Catéter de aspiración de secreciones, 10 Fr, 40 cm", "Sonda de succión", "UNIDAD", "Uso general y especialidad", "Enfermería", "SI", 1200, 0.45],
        [f"{EXAMPLE_PREFIX}-002", "Esparadrapo microporoso, ancho de 2.5 cm (+/- 0.5 cm)", None, "UNIDAD", "Bienes estratégicos", "Enfermería", "NO", None, None],
    ]
    exclude_examples = [
        [f"{EXAMPLE_PREFIX}-I001-001-002", "HOJA DE LARINGOSCOPIO CURVA TIPO MAC # 2", "items_para_inactivacion", "Inactivar (no migrar)"],
        [f"{EXAMPLE_PREFIX}-I001-001-004", "HOJA DE LARINGOSCOPIO RECTA TIPO MILLER # 0", "codigos_sin_movimiento", "Regularizar stock antes de inactivar"],
    ]
    write_workbook(path, [
        ("LEEME", None, ["Campo", "Descripción"], readme),
        (CATALOG_SHEET, None, [name for name, _, _ in CATALOG_COLUMNS], catalog_examples),
        (EXCLUDE_SHEET, None, [name for name, _, _ in EXCLUDE_COLUMNS], exclude_examples),
    ])


def main(argv=None):
    parser = argparse.ArgumentParser(description="Homologa artículos del SGH con el catálogo CUDIM. No usa Oracle.")
    parser.add_argument("--items", help="Parquet de SIS.ITEMS ya exportado.")
    parser.add_argument("--entrada", default=str(ROOT / "cudim" / "entrada_homologacion_cudim.xlsx"), help="Excel de entrada (formato v" + FORMAT_VERSION + ").")
    parser.add_argument("--salida", help="Excel de resultado. Por defecto, output/homologacion-cudim/ con fecha y hora.")
    parser.add_argument("--plantilla", nargs="?", const=str(ROOT / "cudim" / "plantilla_homologacion_cudim.xlsx"), help="Escribe la plantilla vacía del Excel de entrada y termina.")
    parser.add_argument("--validar", action="store_true", help="Solo valida el Excel de entrada.")
    parser.add_argument("--publicar", metavar="USUARIO", help="Además deja el cruce listo para validar en la web (/homologacion). "
                        "Sustituye al cruce publicado; las validaciones ya hechas se conservan.")
    parser.add_argument("--umbral-revisar", type=float, default=REVIEW_THRESHOLD)
    parser.add_argument("--umbral-alta", type=float, default=HIGH_THRESHOLD)
    args = parser.parse_args(argv)
    try:
        if args.plantilla:
            write_template(args.plantilla)
            print(f"Plantilla v{FORMAT_VERSION}: {args.plantilla}")
            return 0
        catalog, excluded = load_input(args.entrada)
        print(f"Entrada válida (formato v{FORMAT_VERSION}): {len(catalog)} códigos CUDIM, {len(excluded)} exclusiones.")
        if args.validar:
            return 0
        if not args.items:
            parser.error("falta --items con el Parquet de SIS.ITEMS")
        if not 0 < args.umbral_revisar <= args.umbral_alta <= 100:
            parser.error("los umbrales deben cumplir 0 < revisar <= alta <= 100")
        items = load_items(args.items)
        excluded = add_donation_exclusions(items, excluded)
        sheets, totals = build_report(items, catalog, excluded, args.items, args.entrada, args.umbral_revisar, args.umbral_alta)
        output = Path(args.salida) if args.salida else ROOT / "output" / "homologacion-cudim" / f"homologacion_cudim_{time.strftime('%Y%m%d_%H%M')}.xlsx"
        write_workbook(output, sheets)
        if args.publicar:
            import homologacion_web
            published = homologacion_web.publish(items, catalog, excluded, args.items, args.entrada, args.publicar,
                                                 review_threshold=args.umbral_revisar, high_threshold=args.umbral_alta)
            print(f"Publicado para validar en la web: {published['crossed']} artículos, {published['catalog']} códigos CUDIM.")
    except InputError as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 2
    print(f"Artículos SGH: {totals['items']} = {totals['excluded']} excluidos + {totals['matched']} homologados "
          f"+ {totals['review']} por revisar + {totals['unmatched']} sin homologar")
    print(f"Códigos CUDIM: {totals['catalog']} = {totals['cudim_matched']} homologados + {totals['cudim_review_only']} solo en revisión "
          f"+ {totals['cudim_unused']} sin usar")
    print(f"Resultado: {output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
