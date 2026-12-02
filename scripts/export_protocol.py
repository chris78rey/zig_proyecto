"""Formato de los mensajes que imprime el exportador Zig (src/export/protocol.zig)
y la verificación de scripts/oracle-read-probe.sh. Es un acuerdo entre dos
lenguajes: las líneas de ejemplo están en src/export/protocol_fixture.txt y las
comprueban las pruebas de ambos lados."""
import re

PROGRESS_RE = re.compile(r"EXPORT_PROGRESS rows=(\d+) batch=(\d+) state=([a-z_]+)")
EXPORT_RE = re.compile(
    r"Exportación real correcta: ([A-Z0-9_$#]+)\.([A-Z0-9_$#]+), filas=(\d+), "
    r"archivo=([^,]+), bytes=(\d+), limite=([^,]+), tiempo_ejecucion=([\d.]+) ms\."
)
VERIFY_RE = re.compile(r"Verificación PyArrow correcta: filas=(\d+), columnas=(\d+), formato=Parquet\.")
