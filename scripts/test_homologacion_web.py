"""Pruebas de la validación web de la homologación SGH – CUDIM.

    python3 -m unittest discover -s scripts -p 'test_*.py'
No necesita Oracle ni levantar el servidor. Se omiten si faltan dependencias."""
import sqlite3
import tempfile
import unittest
from io import BytesIO
from pathlib import Path

try:
    import numpy  # noqa: F401
    import openpyxl
    import rapidfuzz  # noqa: F401
    MISSING = None
except ImportError as error:  # pragma: no cover
    MISSING = str(error)

import homologacion_web as hw
from test_homologar_cudim import CATALOG, item

ITEMS = [item("01", "01", "1", "TUBO ENDOTRAQUEAL I.D. 2,5 MM, CON BALON"),   # EXACTO
         item("01", "01", "2", "JERINGA 20ML,CON AGUJA"),                       # SIMILITUD_REVISAR
         item("01", "01", "3", "LAPIZ DERMOGRAFICO GRASO"),                     # SIN_COINCIDENCIA
         item("01", "01", "4", "ARTICULO EXCLUIDO")]
EXCLUDED = [{"codigo_sgh": "I001-001-004"}]
EXACT, REVIEW, NONE = "I001-001-001", "I001-001-002", "I001-001-003"


@unittest.skipIf(MISSING, f"faltan dependencias: {MISSING}")
class HomologationWebTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = Path(folder.name) / "homologacion.sqlite3"
        self.parquet = Path(folder.name) / "items.parquet"
        self.parquet.write_bytes(b"")  # solo se usa su fecha
        self.publish(ITEMS)

    def publish(self, items):
        return hw.publish(items, CATALOG, EXCLUDED, self.parquet, self.parquet, "admin", db_path=self.db)

    def decide(self, code, decision, cudim=None, note=None, user="ana", admin=False):
        return hw.save_decision(code, decision, cudim, note, user, admin, db_path=self.db)

    def counts(self):
        return hw.summary(self.db)["counts"]

    def test_empty_database_has_no_run(self):
        self.assertEqual(hw.summary(self.db.with_name("otra.sqlite3")), {"run": None})
        self.assertIsNone(hw.export_workbook("admin", self.db.with_name("otra.sqlite3")))

    def test_publish_classifies_items_and_leaves_out_excluded(self):
        self.assertEqual(self.counts(), {"por_revisar": 1, "sin_coincidencia": 1, "automaticos": 1, "validados": 0, "por_archivo": 0,
                                         "todos": 3})
        run = hw.summary(self.db)["run"]
        self.assertEqual((run["items_total"], run["excluded"], run["crossed"], run["catalog_total"]), (4, 1, 3, len(CATALOG)))
        listing = hw.list_items("por_revisar", "", 1, "ana", False, self.db)
        self.assertEqual([entry["codigo_sgh"] for entry in listing["items"]], [REVIEW])
        self.assertEqual(listing["items"][0]["candidatos"][0]["cudim"], "20-010-001")
        self.assertEqual(hw.list_items("todos", "jeringa aguja", 1, "ana", False, self.db)["total"], 1)
        self.assertEqual(hw.list_items("todos", "100%_", 1, "ana", False, self.db)["total"], 0)

    def test_accept_other_and_without_code(self):
        accepted = self.decide(REVIEW, hw.DECISION_ACCEPT, note="  revisado con bodega ")
        self.assertEqual((accepted["decision"]["decision"], accepted["decision"]["cudim"], accepted["decision"]["nota"]),
                         (hw.DECISION_ACCEPT, "20-010-001", "revisado con bodega"))
        other = self.decide(NONE, hw.DECISION_OTHER, "70-001-001")
        self.assertEqual((other["decision"]["cudim"], other["decision"]["nombre"]), ("70-001-001", "Marcapasos bicameral"))
        without = self.decide(EXACT, hw.DECISION_NONE)
        self.assertIsNone(without["decision"]["cudim"])
        self.assertEqual(self.counts()["validados"], 3)
        # Elegir a mano el mismo código que propuso el cruce cuenta como aceptarlo.
        self.decide(REVIEW, hw.DECISION_REOPEN)
        self.assertEqual(self.decide(REVIEW, hw.DECISION_OTHER, "20-010-001")["decision"]["decision"], hw.DECISION_ACCEPT)

    def test_invalid_decisions_are_rejected_without_saving(self):
        cases = [(REVIEW, "BORRAR", None, 400), ("I1", hw.DECISION_NONE, None, 400), ("I009-009-009", hw.DECISION_NONE, None, 404),
                 (REVIEW, hw.DECISION_OTHER, "99-999-999", 400), (REVIEW, hw.DECISION_OTHER, None, 400),
                 (REVIEW, hw.DECISION_REOPEN, None, 409), (REVIEW, hw.DECISION_NONE, None, 400)]
        for code, decision, cudim, status in cases:
            note = "x" * 301 if (decision, status) == (hw.DECISION_NONE, 400) and code == REVIEW else None
            with self.assertRaises(hw.DecisionError) as raised:
                self.decide(code, decision, cudim, note)
            self.assertEqual(raised.exception.status, status, (code, decision))
        self.assertEqual(self.counts()["validados"], 0)

    def test_only_author_or_admin_can_change(self):
        self.decide(REVIEW, hw.DECISION_ACCEPT, user="ana")
        with self.assertRaises(hw.DecisionError) as raised:
            self.decide(REVIEW, hw.DECISION_NONE, user="luis")
        self.assertEqual(raised.exception.status, 409)
        self.assertFalse(hw.list_items("validados", "", 1, "luis", False, self.db)["items"][0]["can_change"])
        self.assertTrue(hw.list_items("validados", "", 1, "ANA", False, self.db)["items"][0]["can_change"])
        self.decide(REVIEW, hw.DECISION_NONE, user="admin", admin=True)
        self.decide(REVIEW, hw.DECISION_REOPEN, user="admin", admin=True)
        self.assertEqual(self.counts()["validados"], 0)

    def test_every_change_is_audited(self):
        self.decide(REVIEW, hw.DECISION_ACCEPT, user="ana")
        self.decide(REVIEW, hw.DECISION_OTHER, "70-001-001", user="ana")
        self.decide(REVIEW, hw.DECISION_REOPEN, user="admin", admin=True)
        db = hw.connect(self.db)
        audit = [tuple(row) for row in db.execute("SELECT accion,cudim,decision_anterior,cudim_anterior,usuario FROM hom_audit ORDER BY id")]
        db.close()
        self.assertEqual(audit, [("ACEPTAR", "20-010-001", None, None, "ana"), ("OTRO", "70-001-001", "ACEPTAR", "20-010-001", "ana"),
                                 ("REABRIR", None, "OTRO", "70-001-001", "admin")])

    def test_file_loaded_answers_have_their_own_tab(self):
        self.decide(REVIEW, hw.DECISION_ACCEPT)
        self.decide(NONE, hw.DECISION_NONE, user=hw.FILE_LOAD_USER)
        counts = self.counts()
        self.assertEqual((counts["validados"], counts["por_archivo"]), (2, 1))
        listing = hw.list_items("por_archivo", "", 1, "ana", False, self.db)
        self.assertEqual([item["codigo_sgh"] for item in listing["items"]], [NONE])
        self.assertFalse(listing["items"][0]["can_change"])   # solo el administrador las cambia

    def test_decisions_survive_a_new_publication(self):
        self.decide(REVIEW, hw.DECISION_ACCEPT)
        self.decide(NONE, hw.DECISION_NONE)
        self.publish(ITEMS[:2])   # el artículo 3 ya no viene en el Parquet nuevo
        self.assertEqual(self.counts(), {"por_revisar": 0, "sin_coincidencia": 0, "automaticos": 1, "validados": 1, "por_archivo": 0,
                                         "todos": 2})
        workbook = openpyxl.load_workbook(BytesIO(hw.export_workbook("admin", self.db)))
        summary = {row[0]: row[1] for row in workbook["Resumen"].iter_rows(min_row=2, values_only=True)}
        self.assertEqual(summary["Validaciones de artículos que ya no están en el cruce"], 1)

    def test_catalog_search(self):
        self.assertEqual([row["cudim"] for row in hw.search_catalog("tubo sin balon", self.db)], ["14-085-002"])
        self.assertEqual([row["cudim"] for row in hw.search_catalog("70-001", self.db)], ["70-001-001"])
        self.assertEqual([row["cudim"] for row in hw.search_catalog("etanol", self.db)], ["50-001-001"])
        self.assertEqual(hw.search_catalog("tu", self.db), [])

    def test_export_has_proposal_pending_and_audit(self):
        self.decide(REVIEW, hw.DECISION_OTHER, "70-001-001", note="=nota", user="ana")
        workbook = openpyxl.load_workbook(BytesIO(hw.export_workbook("admin", self.db)))
        self.assertEqual(workbook.sheetnames, ["Resumen", "Propuesta ITEMS", "Propuesta ITEMS_CUDIM", "Varios sin principal",
                                               "Sugerencias sin validar", "Sin CUDIM", "Pendientes", "Auditoria"])
        # La propuesta solo lleva lo que validó una persona; lo automático va aparte.
        (validated,) = workbook["Propuesta ITEMS"].iter_rows(min_row=3, values_only=True)
        self.assertEqual((validated[3], validated[5], validated[8]), ("2", "70-001-001", "ana"))
        self.assertIn("REVISION_MANUAL: validado por ana", validated[7])
        self.assertIn("sustituye la propuesta del cruce (20-010-001", validated[7])
        self.assertEqual(workbook["Propuesta ITEMS"]["K3"].data_type, "s")
        (suggested,) = workbook["Sugerencias sin validar"].iter_rows(min_row=3, values_only=True)
        self.assertEqual((suggested[0], suggested[6], suggested[7]), (EXACT, "EXACTO", "14-085-071"))
        summary = {row[0]: row[1] for row in workbook["Resumen"].iter_rows(min_row=2, values_only=True)}
        self.assertIn("validadas por el personal técnico", summary["Responsabilidad"])
        self.assertEqual(summary["  Suma de las cuatro partes"], 3)
        self.assertEqual([row[0] for row in workbook["Pendientes"].iter_rows(min_row=3, values_only=True)], [NONE])
        self.assertEqual(workbook["Auditoria"].max_row, 3)


    def test_item_can_have_several_cudim_and_an_optional_principal(self):
        with self.assertRaises(hw.DecisionError) as raised:
            self.decide(REVIEW, hw.ACTION_ADD, "70-001-001")
        self.assertEqual(raised.exception.status, 409)                      # primero hay que responder
        self.decide(REVIEW, hw.DECISION_ACCEPT, user="ana")
        with self.assertRaises(hw.DecisionError):
            self.decide(REVIEW, hw.ACTION_PRINCIPAL, "20-010-001")          # con un solo CUDIM no hay principal
        item = self.decide(REVIEW, hw.ACTION_ADD, "70-001-001")
        self.assertEqual([entry["cudim"] for entry in item["decision"]["cudims"]], ["20-010-001", "70-001-001"])
        self.assertEqual((item["decision"]["principal"], item["decision"]["cudims"][1]["agregado"]), (None, True))
        for bad in ("70-001-001", "99-999-999"):                            # repetido o fuera del catálogo
            with self.assertRaises(hw.DecisionError):
                self.decide(REVIEW, hw.ACTION_ADD, bad)
        with self.assertRaises(hw.DecisionError) as raised:
            self.decide(REVIEW, hw.ACTION_ADD, "14-085-071", user="luis")   # solo quien respondió
        self.assertEqual(raised.exception.status, 409)
        with self.assertRaises(hw.DecisionError):
            self.decide(REVIEW, hw.ACTION_REMOVE, "20-010-001")             # el de la respuesta se cambia con Reabrir

        workbook = openpyxl.load_workbook(BytesIO(hw.export_workbook("admin", self.db)))
        (proposal,) = workbook["Propuesta ITEMS"].iter_rows(min_row=3, values_only=True)
        self.assertIsNone(proposal[5])                                      # varios sin principal: no se elige al azar
        self.assertIn("sin principal definido", proposal[7])
        pairs = list(workbook["Propuesta ITEMS_CUDIM"].iter_rows(min_row=3, values_only=True))
        self.assertEqual([(row[5], row[7], row[8]) for row in pairs],
                         [("20-010-001", "SIN DEFINIR", "Respuesta"), ("70-001-001", "SIN DEFINIR", "Agregado")])
        self.assertEqual(workbook["Varios sin principal"]["A3"].value, REVIEW)

        item = self.decide(REVIEW, hw.ACTION_PRINCIPAL, "70-001-001", user="admin", admin=True)
        self.assertEqual(item["decision"]["principal"], "70-001-001")
        workbook = openpyxl.load_workbook(BytesIO(hw.export_workbook("admin", self.db)))
        (proposal,) = workbook["Propuesta ITEMS"].iter_rows(min_row=3, values_only=True)
        self.assertEqual(proposal[5], "70-001-001")
        self.assertEqual([row[7] for row in workbook["Propuesta ITEMS_CUDIM"].iter_rows(min_row=3, values_only=True)], ["NO", "SÍ"])
        self.assertEqual(workbook["Varios sin principal"].max_row, 2)

        # Al quitar el principal, o quedar uno solo, ya no hay principal; al reabrir se borra todo.
        item = self.decide(REVIEW, hw.ACTION_REMOVE, "70-001-001")
        self.assertEqual(([entry["cudim"] for entry in item["decision"]["cudims"]], item["decision"]["principal"]), (["20-010-001"], None))
        self.decide(REVIEW, hw.ACTION_ADD, "70-001-001")
        self.decide(REVIEW, hw.DECISION_REOPEN)
        item = self.decide(REVIEW, hw.DECISION_ACCEPT)
        self.assertEqual(len(item["decision"]["cudims"]), 1)
        actions = [row[0] for row in hw.connect(self.db).execute("SELECT accion FROM hom_audit WHERE codigo_sgh=? ORDER BY id", (REVIEW,))]
        self.assertEqual(actions, ["ACEPTAR", "AGREGAR", "PRINCIPAL", "QUITAR", "AGREGAR", "REABRIR", "ACEPTAR"])

    def test_added_cudim_survive_a_new_publication_and_old_databases_upgrade(self):
        self.decide(REVIEW, hw.DECISION_ACCEPT)
        self.decide(REVIEW, hw.ACTION_ADD, "70-001-001")
        self.publish(ITEMS)
        listing = hw.list_items("validados", "", 1, "ana", False, self.db)
        self.assertEqual([entry["cudim"] for entry in listing["items"][0]["decision"]["cudims"]], ["20-010-001", "70-001-001"])
        old = self.db.with_name("vieja.sqlite3")
        with sqlite3.connect(old) as db:
            db.execute("CREATE TABLE hom_decisions (codigo_sgh TEXT PRIMARY KEY, decision TEXT NOT NULL, cudim TEXT, nota TEXT, "
                       "decided_by TEXT NOT NULL, decided_at TEXT NOT NULL, propuesta_metodo TEXT, propuesta_cudim TEXT, propuesta_puntaje REAL)")
            db.execute("INSERT INTO hom_decisions VALUES ('I001-001-002','ACEPTAR','20-010-001',NULL,'ana','2026-12-09',NULL,NULL,NULL)")
        row = hw.connect(old).execute("SELECT cudim, principal FROM hom_decisions").fetchone()
        self.assertEqual(tuple(row), ("20-010-001", None))

    def test_pending_by_section_keeps_one_item_per_group(self):
        key = lambda code: hw.item_key("I", "1", "1", code)
        names = {"sections": {"1": "INSUMOS MEDICOS COMUNES"}, "subsections": {("1", "1"): "INTUBACION"}}
        groups = [(None, [key("2"), key("3"), key("9")])]   # «9» no está en el cruce
        workbook = openpyxl.load_workbook(BytesIO(hw.pending_by_section_workbook("ana", names, groups, "una prueba", self.db)))
        self.assertEqual(workbook.sheetnames, ["Resumen", "Por subsección", "Por sección", "Detalle pendientes"])
        detail = list(workbook["Detalle pendientes"].iter_rows(min_row=3, values_only=True))
        self.assertEqual([(row[4], row[12]) for row in detail], [(EXACT, None), (REVIEW, 2)])
        self.assertEqual(detail[0][1:4], ("INSUMOS MEDICOS COMUNES", "01", "INTUBACION"))
        (subsection,) = workbook["Por subsección"].iter_rows(min_row=3, values_only=True)
        self.assertEqual(subsection[4:9], (3, 2, 1, 0, 1))
        summary = {row[0]: row[1] for row in workbook["Resumen"].iter_rows(min_row=2, values_only=True)}
        self.assertEqual((summary["Pendientes (sin respuesta en la web)"], summary["  Parecidos no listados"]), (3, 1))
        self.assertNotIn("Aviso", summary)

    def test_pending_group_with_homologated_master_is_left_out(self):
        key = lambda code: hw.item_key("I", "01", "01", code)
        self.decide(EXACT, hw.DECISION_ACCEPT, user="ana")
        hidden, behind = hw.representatives({key("2"): REVIEW, key("3"): NONE}, [(key("1"), [key("1"), key("2")])])
        self.assertEqual((hidden, behind), ({REVIEW}, {}))
        hidden, behind = hw.representatives({key("1"): EXACT, key("2"): REVIEW}, [(key("1"), [key("1"), key("2")])])
        self.assertEqual((hidden, behind), ({REVIEW}, {EXACT: 1}))
        workbook = openpyxl.load_workbook(BytesIO(hw.pending_by_section_workbook("ana", {}, [], "ninguna", self.db)))
        summary = {row[0]: row[1] for row in workbook["Resumen"].iter_rows(min_row=2, values_only=True)}
        self.assertIn("Aviso", summary)
        self.assertEqual(workbook["Detalle pendientes"].max_row, 4)
        self.assertIsNone(hw.pending_by_section_workbook("ana", {}, [], "", self.db.with_name("otra.sqlite3")))

if __name__ == "__main__":
    unittest.main()
