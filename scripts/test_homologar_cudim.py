"""Pruebas de la homologación SGH – CUDIM.

    python3 -m unittest discover -s scripts -p 'test_*.py'
No necesita Oracle. Se omiten si faltan RapidFuzz, openpyxl o PyArrow."""
import tempfile
import unittest
from pathlib import Path

try:
    import numpy  # noqa: F401
    import openpyxl
    import pyarrow as pa
    import pyarrow.parquet as pq
    import rapidfuzz  # noqa: F401
    MISSING = None
except ImportError as error:  # pragma: no cover
    MISSING = str(error)

import homologar_cudim as hc


def catalog_record(cudim, name, synonyms=None, used="NO"):
    return {"cudim": cudim, "nombre_generico": name, "sinonimos": synonyms, "unidad_rpis": "UNIDAD", "matriz_msp": None,
            "especialidad": None, "usado_he1": used, "consumo_2025": None, "precio_unitario": None}


def item(scc, sbs, code, description):
    return {"TIPO": "I", "SBS_SCC_CODIGO": scc, "SBS_CODIGO": sbs, "CODIGO": code, "DESCRIPCION": description, "UNIDAD": "UND", "ESTADO": "D"}


CATALOG = [
    catalog_record("10-001-001", "Adenotomo Beckmann N° 1, 20 cm (+/- 3 cm) de longitud"),
    catalog_record("10-001-002", "Adenotomo Beckmann N° 2, 20 cm (+/- 3 cm) de longitud"),
    catalog_record("14-085-002", "Tubo endotraqueal I.D. 2.5 mm, sin balón"),
    catalog_record("14-085-071", "Tubo endotraqueal I.D. 2.5 mm, con balón"),
    catalog_record("20-010-001", "Jeringa 20 ml, sin aguja"),
    catalog_record("30-001-001", "Trocar torácico, 15 mm", used="SI"),
    catalog_record("40-001-001", "Guantes de examinación, talla extra grande, látex"),
    catalog_record("50-001-001", "Reactivos/Kit para determinación de alcohol etílico (cinético)", "Etanol; Alcohol"),
    catalog_record("60-001-001", "Pinza hemostática recta, 14 cm", "Pinza hemostática"),
    catalog_record("60-001-002", "Pinza hemostática curva, 14 cm", "Pinza hemostática"),
    catalog_record("70-001-001", "Marcapasos bicameral"),
]


@unittest.skipIf(MISSING, f"faltan dependencias: {MISSING}")
class NormalizeTest(unittest.TestCase):
    def test_text_is_comparable_on_both_sides(self):
        self.assertEqual(hc.normalize("Adenotomo Beckmann N° 1, 20 cm (+/- 3 cm) de longitud"), "ADENOTOMO BECKMANN 1 20 CM LONGITUD")
        self.assertEqual(hc.normalize("TUBO ENDOTRAQUEAL I.D. 2,5 MM, SIN BALÓN (USOC)"), hc.normalize("Tubo endotraqueal I.D. 2.5 mm, sin balón"))
        self.assertEqual(hc.normalize("MASCARILLA LARINGEA N. 2"), hc.normalize("Mascarilla laríngea, No. 2"))
        self.assertEqual(hc.normalize("SUSTITUTO OSEO 30CC"), hc.normalize("Sustituto óseo, 30 ml"))
        self.assertEqual(hc.normalize("GASA 10 CM MAS-MENOS 1 CM X 10 CM MAS MENOS 1 CM"), hc.normalize("Gasa, 10 cm (+/- 1 cm) x 10 cm (+/-1 cm)"))

    def test_with_and_without_stay_different(self):
        self.assertNotEqual(hc.normalize("Tubo endotraqueal, sin balón"), hc.normalize("Tubo endotraqueal, con balón"))
        self.assertEqual(hc.negations(hc.normalize("Prótesis no cementada, sin balón")), {("NO", "CEMENTADA"), ("SIN", "BALON")})

    def test_measures(self):
        self.assertEqual(hc.measure_numbers(hc.normalize("Clip 16MM 2,0 x 02")), {"16", "2"})
        self.assertEqual(hc.compare_measures(frozenset({"1", "20"}), frozenset({"1", "20"})), hc.MEASURES_EQUAL)
        self.assertEqual(hc.compare_measures(frozenset(), frozenset({"20"})), hc.MEASURES_PARTIAL)
        self.assertEqual(hc.compare_measures(frozenset({"1", "20"}), frozenset({"2", "20"})), hc.MEASURES_DIFFERENT)

    def test_unmatched_words_tolerate_typos_only(self):
        self.assertEqual(hc.unmatched_words("TROCAR TORAXICO 15 MM", "TROCAR TORACICO 15 MM"), ([], []))
        self.assertEqual(hc.unmatched_words("GUANTE TALLA GRANDE", "GUANTE TALLA EXTRA GRANDE"), ([], ["EXTRA"]))

    def test_sgh_code(self):
        self.assertEqual(hc.sgh_code(item("01", "32", "16", "X")), "I001-032-016")


@unittest.skipIf(MISSING, f"faltan dependencias: {MISSING}")
class CrossmatchTest(unittest.TestCase):
    def match(self, description):
        (method, chosen, score, measures, reason, others), = hc.crossmatch([item("01", "01", "1", description)], CATALOG)[0]
        return method, CATALOG[chosen]["cudim"] if chosen is not None else None, reason

    def test_exact_name(self):
        self.assertEqual(self.match("TUBO ENDOTRAQUEAL I.D. 2,5 MM, CON BALON")[:2], (hc.METHOD_EXACT, "14-085-071"))
        self.assertEqual(self.match("ADENOTOMO BECKMANN N. 2 20 CM DE LONGITUD")[:2], (hc.METHOD_EXACT, "10-001-002"))

    def test_synonym_only_when_it_names_one_code(self):
        self.assertEqual(self.match("ETANOL")[:2], (hc.METHOD_SYNONYM, "50-001-001"))
        self.assertNotIn(self.match("PINZA HEMOSTATICA")[0], hc.MATCHED_METHODS)

    def test_typo_is_matched_without_review(self):
        self.assertEqual(self.match("TROCAR TORAXICO 15 MM")[:2], (hc.METHOD_HIGH, "30-001-001"))

    def test_different_measure_goes_to_review(self):
        method, cudim, reason = self.match("TROCAR TORACICO 5.5 MM")
        self.assertEqual((method, cudim), (hc.METHOD_REVIEW, "30-001-001"))
        self.assertIn("medidas no coinciden", reason)

    def test_negation_goes_to_review(self):
        method, cudim, reason = self.match("JERINGA 20ML,CON AGUJA")
        self.assertEqual((method, cudim), (hc.METHOD_REVIEW, "20-010-001"))
        self.assertIn("SIN/NO", reason)

    def test_extra_word_goes_to_review(self):
        method, cudim, reason = self.match("GUANTES DE EXAMINACIÓN, TALLA GRANDE, LÁTEX")
        self.assertEqual((method, cudim), (hc.METHOD_REVIEW, "40-001-001"))
        self.assertIn("solo en el CUDIM: EXTRA", reason)

    def test_no_match(self):
        self.assertEqual(self.match("LAPIZ DERMOGRAFICO GRASO")[0], hc.METHOD_NONE)
        self.assertEqual(self.match("")[:2], (hc.METHOD_NONE, None))


@unittest.skipIf(MISSING, f"faltan dependencias: {MISSING}")
class ReportTest(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.root = Path(self.folder.name)

    def write_input(self, catalog_rows, exclude_rows, catalog_header=None):
        path = self.root / "entrada.xlsx"
        hc.write_workbook(path, [
            (hc.CATALOG_SHEET, None, catalog_header or ["cudim", "nombre_generico", "sinonimos", "usado_he1"], catalog_rows),
            (hc.EXCLUDE_SHEET, None, ["codigo_sgh", "descripcion", "fuente", "accion_sugerida"], exclude_rows),
        ])
        return path

    def test_donation_items_are_excluded_once(self):
        items = [item("01", "01", "1", "JERINGA 10 CC DONACION"), item("01", "01", "2", "POVIDONA SOLUCION AL 10%"),
                 item("01", "01", "3", "(DONACION) CATETER NO. 18")]
        listed = [{"codigo_sgh": "I001-001-003", "descripcion": "ya listado", "fuente": "hoja", "accion_sugerida": None}]
        excluded = hc.add_donation_exclusions(items, listed)
        self.assertEqual([record["codigo_sgh"] for record in excluded], ["I001-001-003", "I001-001-001"])
        self.assertEqual(excluded[1]["fuente"], hc.DONATION_SOURCE)

    def test_report_balances_both_sides(self):
        items = [item("01", "01", "1", "TUBO ENDOTRAQUEAL I.D. 2,5 MM, CON BALON"), item("01", "01", "2", "TROCAR TORAXICO 15 MM"),
                 item("01", "01", "3", "JERINGA 20ML,CON AGUJA"), item("01", "01", "4", "LAPIZ DERMOGRAFICO GRASO"),
                 item("01", "01", "5", "TROCAR TORACICO 15MM"), item("01", "01", "6", "=ARTICULO EXCLUIDO")]
        parquet = self.root / "items.parquet"
        pq.write_table(pa.Table.from_pylist(items), parquet)
        entrada = self.write_input([[r["cudim"], r["nombre_generico"], r["sinonimos"], r["usado_he1"]] for r in CATALOG],
                                   [["I001-001-006", "X", "prueba", "Inactivar"], ["U001-001-001", "OTRO TIPO", "prueba", "Inactivar"]])
        catalog, excluded = hc.load_input(entrada)
        sheets, totals = hc.build_report(hc.load_items(parquet), catalog, excluded, parquet, entrada, run_date="2026-12-08")
        self.assertEqual(totals["items"], 6)
        self.assertEqual((totals["excluded"], totals["matched"], totals["review"], totals["unmatched"]), (1, 3, 1, 1))
        self.assertEqual(totals["excluded_missing"], 1)
        self.assertEqual(totals["catalog"], totals["cudim_matched"] + totals["cudim_review_only"] + totals["cudim_unused"])
        by_title = {title: (headers, rows) for title, _, headers, rows in sheets}
        self.assertEqual(len(by_title["Homologacion"][1]), 5)
        self.assertEqual({row[0] for row in by_title["CUDIM repetidos"][1]}, {"30-001-001"})
        self.assertNotIn("30-001-001", {row[0] for row in by_title["CUDIM sin usar"][1]})
        self.assertIn("70-001-001", {row[0] for row in by_title["CUDIM sin usar"][1]})
        headers, proposal = by_title["Sugerencias ITEMS"]
        self.assertEqual(headers[-2:], ["CUDIM_CODIGO", "CUDIM_OBSERVACION"])
        self.assertEqual(len(proposal), 3)
        self.assertTrue(all("2026-12-08" in row[-1] and "Homologado con CUDIM por" in row[-1] for row in proposal))
        salida = self.root / "salida.xlsx"
        hc.write_workbook(salida, sheets)
        workbook = openpyxl.load_workbook(salida)
        self.assertEqual(workbook.sheetnames[0], "Resumen")
        excluded_cell = workbook["Excluidos"]["F3"]
        self.assertEqual((excluded_cell.value, excluded_cell.data_type), ("=ARTICULO EXCLUIDO", "s"))

    def test_template_matches_contract_and_must_be_filled(self):
        path = self.root / "plantilla.xlsx"
        hc.write_template(path)
        workbook = openpyxl.load_workbook(path)
        self.assertEqual([cell.value for cell in workbook[hc.CATALOG_SHEET][1]], [name for name, _, _ in hc.CATALOG_COLUMNS])
        self.assertEqual([cell.value for cell in workbook[hc.EXCLUDE_SHEET][1]], [name for name, _, _ in hc.EXCLUDE_COLUMNS])
        with self.assertRaisesRegex(hc.InputError, "filas de ejemplo"):
            hc.load_input(path)

    def test_validation_reports_every_problem(self):
        entrada = self.write_input([["10-001", "Uno", None, None], ["10-001", "Dos", None, None], ["10-002", None, None, None]],
                                   [["I001-001-001", None, None, None], ["I1-1-1", None, None, None]])
        with self.assertRaises(hc.InputError) as raised:
            hc.load_input(entrada)
        message = str(raised.exception)
        for expected in ("10-001 repetido", "«nombre_generico» está vacío", "I1-1-1 no tiene el formato"):
            self.assertIn(expected, message)

    def test_validation_requires_sheets_and_columns(self):
        entrada = self.write_input([["10-001", "Uno"]], [], catalog_header=["cudim", "nombre"])
        with self.assertRaisesRegex(hc.InputError, "faltan las columnas obligatorias nombre_generico"):
            hc.load_input(entrada)
        with self.assertRaisesRegex(hc.InputError, "No existe"):
            hc.load_input(self.root / "no-existe.xlsx")


if __name__ == "__main__":
    unittest.main()
