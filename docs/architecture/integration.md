# Estado de integración

## Flujo que ya puede ensamblarse

`src/export/runner.zig` implementa el ciclo síncrono de los contratos
compartidos: abre metadatos, llama `Destination.begin`, lee un `Batch`, lo
entrega sin retenerlo a `writeBatch` y repite hasta EOF. Mantiene el conteo de
filas y lote actual, calcula velocidad/tiempo con un reloj inyectable, publica
estados al observador y cierra siempre la fuente. Cualquier error o cancelación
invoca `Destination.abort`; solo EOF normal llega a `finish`.

Los errores se traducen a códigos del modelo sin añadir SQL, conexión ni
credenciales. La función no crea memoria proporcional al tamaño de la tabla.

## Integración actual y límites

`build.zig` compila la aplicación, ODPI-C y el puente Arrow C++. El adaptador
`src/parquet/destination.zig` publica un archivo temporal solo tras cerrar
correctamente el footer. `scripts/oracle-read-probe.sh` carga `.env`, detecta
PyArrow y limita la lectura Oracle a 1.000 filas salvo que se indique
`ORACLE_MAX_ROWS`. Sin `PARQUET_OUTPUT_DIR`, el sondeo usa un directorio
temporal que elimina al terminar.

Se verificó contra Oracle `TABLEAU.ANALISISLABORATORIO`: 1.000 filas, 60
columnas y archivo Parquet legible. No se imprimieron valores. Esta prueba no
demuestra todavía una exportación completa, rotación en varios archivos, manejo
de todos los tipos/LOB. Con `ORACLE_MAX_ROWS=all` el mismo sondeo exporta la
tabla completa a un único Parquet; así se verificó `SIS.PACIENTES`: 351.992
filas, 80 columnas, 33.412.316 bytes, abierta de nuevo con PyArrow. La pantalla
web `/probe` que lanzaba estas pruebas desde el navegador se retiró;
`scripts/serve-web-probe.py` sirve ahora solo la comparación de `SIS.ITEMS`.
No existe aún el API general de trabajos descrito en `http-api.md`.

El writer actual usa un solo archivo y grupos de filas configurables, con
Snappy. La rotación por filas/bytes, telemetría de archivos en el runner,
y selección completa de tipos Oracle siguen pendientes. El proceso se cancela
de forma ordenada con SIGINT/SIGTERM.
