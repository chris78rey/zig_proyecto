"""Prueba del acuerdo de salida entre el exportador Zig y el servidor web.

Se ejecuta con `zig build test` o con:
    python3 -m unittest discover -s scripts -p 'test_*.py'
No necesita Oracle ni PyArrow."""
import re
import unittest
from pathlib import Path

from export_protocol import EXPORT_RE, PROGRESS_RE, VERIFY_RE

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "src" / "export" / "protocol_fixture.txt"


def fixture_lines():
    return [line for line in FIXTURE.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.startswith("#")]


class ExportProtocolTest(unittest.TestCase):
    def setUp(self):
        self.lines = fixture_lines()
        self.assertEqual(len(self.lines), 4, "la referencia debe tener 4 líneas")

    def test_progress_lines(self):
        first = PROGRESS_RE.search(self.lines[0])
        last = PROGRESS_RE.search(self.lines[1])
        self.assertIsNotNone(first)
        self.assertIsNotNone(last)
        self.assertEqual(first.groups(), ("1000", "1", "reading"))
        self.assertEqual(last.groups(), ("9938", "10", "completed"))

    def test_every_export_state_is_recognised(self):
        """Lee los estados reales del exportador (ExportState en types.zig): un
        estado nuevo en Zig debe seguir encajando en la expresión del servidor."""
        types_zig = (ROOT / "src" / "models" / "types.zig").read_text(encoding="utf-8")
        body = re.search(r"pub const ExportState = enum \{(.*?)\};", types_zig, re.S)
        self.assertIsNotNone(body, "no se encontró ExportState en src/models/types.zig")
        states = re.findall(r"^\s*(\w+),", body.group(1), re.M)
        self.assertIn("completed", states)
        for state in states:
            match = PROGRESS_RE.search(f"EXPORT_PROGRESS rows=1 batch=1 state={state}")
            self.assertIsNotNone(match, f"el servidor no reconoce el estado {state}")
            self.assertEqual(match.group(3), state)

    def test_success_line(self):
        match = EXPORT_RE.search(self.lines[2])
        self.assertIsNotNone(match, "el servidor no reconoce la línea de éxito del exportador")
        self.assertEqual(match.groups(), ("SIS", "ITEMS", "9938", "part-00001.parquet", "1234567", "todos", "4321.500"))

    def test_verify_line(self):
        match = VERIFY_RE.search(self.lines[3])
        self.assertIsNotNone(match)
        self.assertEqual(match.groups(), ("9938", "50"))

    def test_probe_script_prints_the_verify_line(self):
        """oracle-read-probe.sh imprime la verificación con un f-string de Python:
        se sustituyen sus campos y debe dar exactamente la línea de referencia."""
        script = (ROOT / "scripts" / "oracle-read-probe.sh").read_text(encoding="utf-8")
        found = re.search(r'print\(f"(Verificación PyArrow correcta:[^"]*)"\)', script)
        self.assertIsNotNone(found, "no se encontró la línea de verificación en oracle-read-probe.sh")
        rendered = (found.group(1)
                    .replace("{file.metadata.num_rows}", "9938")
                    .replace("{file.metadata.num_columns}", "50"))
        self.assertEqual(rendered, self.lines[3])

    def test_server_uses_the_shared_expressions(self):
        """El servidor no debe tener copias propias que puedan desalinearse."""
        server = (ROOT / "scripts" / "serve-web-probe.py").read_text(encoding="utf-8")
        self.assertIn("from export_protocol import", server)
        for marker in ("EXPORT_PROGRESS rows=", "Exportación real correcta:", "Verificación PyArrow correcta:"):
            self.assertNotIn(marker, server, f"el servidor define su propio formato: {marker}")


if __name__ == "__main__":
    unittest.main()
