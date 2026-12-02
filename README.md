# Oracle a Parquet en Zig

Aplicación local para explorar tablas Oracle, extraer filas por lotes y escribir archivos Apache Parquet sin cargar la tabla completa en memoria.

## Estado

Los contratos, el adaptador Oracle, el runner y un escritor Arrow/Parquet están
conectados en un sondeo local acotado. Se verificó la exportación de 1.000 filas
Oracle a un Parquet legible, y con `ORACLE_MAX_ROWS=all` el mismo sondeo exporta
una tabla completa. La API general con exportación multiparte sigue pendiente.
Consulta [`docs/architecture/integration.md`](docs/architecture/integration.md)
para el estado y los límites actuales.

La aplicación web local está enfocada en comparar descripciones
de `SIS.ITEMS` por tipo y revisar candidatos en grupos. Cualquier usuario Oracle
puede buscar los artículos que conoce, confirmar subgrupos de artículos iguales
o marcar artículos como «No empatar»; solo el administrador reabre decisiones.
Las decisiones quedan auditadas con su autor en
`output/items-review/review.sqlite3`; Oracle no se modifica. La aplicación
solicita iniciar sesión con una cuenta Oracle, valida sus datos contra Oracle y
mantiene la contraseña solo en memoria durante la sesión. Las pantallas y rutas
de exportación web se retiraron; la exportación se hace con
`scripts/oracle-read-probe.sh`.

## Flujo previsto

Interfaz web local → API local en Zig → orquestador de exportación → fuente Oracle (OCI/ODPI-C) → lotes de filas → escritor Parquet.

La conexión Oracle será de solo lectura. Las credenciales y la configuración local no se guardarán en Git. Copia `.env.example` a `.env` y define el host, SID y credenciales de tu entorno antes de ejecutar la prueba local.

## Módulos

- `src/models`: tipos compartidos para esquemas, lotes, errores y progreso.
- `src/oracle`: conexión, catálogo y lectura Oracle por lotes.
- `src/parquet`: conversión de tipos y escritura de archivos Parquet.
- `src/export`: coordinación, límites de memoria, progreso y cancelación.
- `src/web` y `web`: API local y archivos de la interfaz.
- `src/config`, `src/logging`, `src/utils`: configuración, registro y utilidades.

## Pruebas

- `zig build test` ejecuta las pruebas unitarias (citado SQL, validación de la
  configuración Oracle, orden de llamadas del runner y el acuerdo de salida
  entre el exportador y el servidor web). No necesita Oracle.
- El acuerdo de salida está en `src/export/protocol_fixture.txt`: el exportador
  (`src/export/protocol.zig`) debe producir esas líneas y el servidor
  (`scripts/export_protocol.py`) debe reconocerlas. Si cambias un mensaje que lee
  el servidor, actualiza los tres a la vez. La parte Python también se puede
  correr sola: `python3 -m unittest discover -s scripts -p 'test_*.py'`.
- `bash scripts/oracle-read-probe.sh` compila, exporta 1.000 filas reales a un
  directorio temporal y verifica el Parquet con PyArrow.

## Requisitos y decisiones pendientes

Consultar `prd.md`, `prd copy.md` y `docs/WORKTREES.md`. Antes de fijar dependencias, validar compatibilidad entre la versión Zig seleccionada, ODPI-C/OCI y el escritor Parquet elegido.

