# API HTTP local v1

Contrato para `src/web` y la interfaz. JSON UTF-8; todas las rutas se sirven
desde el mismo origen local. El servidor escucha en `127.0.0.1` por defecto.
El acceso desde la LAN es opcional, solo por HTTPS y restringido a la red
indicada: requiere `WEB_LAN_HOST`, `WEB_LAN_CIDR`, `WEB_TLS_CERT` y
`WEB_TLS_KEY` (ver `.env.example`). `WEB_LAN_CIDR=privadas` acepta
cualquier dirección privada (10/8, 172.16/12, 192.168/16) en lugar de una sola red. Con `WEB_LAN_INSECURE_HTTP=1` y sin
certificado se sirve por HTTP sin cifrar. El login limita los intentos fallidos por
IP y por usuario y los registra sin la contraseña.
No habilitar CORS general. Los nombres Oracle se validan como identificadores y
se pasan al adaptador mediante parámetros/quoting seguro, nunca interpolación
SQL sin validar.

## Estado actual

Este documento es el contrato previsto para la API en Zig (`src/web`), que aún
no existe. Hoy la aplicación la sirve `scripts/serve-web-probe.py`, enfocada en
comparar descripciones de `SIS.ITEMS`, y solo responde estas rutas:

- `POST /api/v1/login`, `POST /api/v1/logout`, `GET /api/v1/session`.
- `GET /api/v1/items/types`.
- `POST /api/v1/items/compare`, `GET /api/v1/items/compare/runs`,
  `GET /api/v1/items/compare/{id}`, `DELETE /api/v1/items/compare/runs/{id}`.
- `GET /api/v1/items/compare/{id}/groups` (admite `q` para buscar por
  descripción, código o nombre de sección, `section` (código o `mixed`) para
  filtrar por sección, `subsection` (código, solo junto con una sección), y `group` para pedir un solo grupo sin
  importar filtro ni búsqueda; cada grupo trae `in_use_by` y la respuesta
  trae `progress`, `sections`, `subsections` y `mixed_sections` con el avance de toda la
  comparación),
  `POST /api/v1/items/compare/{id}/groups/{grupo}/presence` con
  `{"action":"enter"|"heartbeat"|"leave"}`, que devuelve quién más está en
  el grupo,
  `POST /api/v1/items/compare/{id}/groups/decisions`,
  `POST /api/v1/items/compare/{id}/decisions`.
- `GET /api/v1/items/compare/{id}/merge-plan`,
  `GET /api/v1/items/compare/{id}/pending-groups`,
  `GET /api/v1/items/compare/{id}/inactive-items` y
  `GET /api/v1/items/compare/{id}/blocking-report` (solo el administrador;
  `blocking-report` responde `409` si falta la foto de transacciones del tipo e
  `inactive-items` si la comparación es anterior al filtro de inactivos).
  `inactive-items` descarga los artículos fuera de la comparación: inactivos y
  de donación. `GET /api/v1/items/compare/{id}` incluye `activity_cutoff`,
  `compared_count`, `excluded_count` y `donation_count` (parte de
  `excluded_count`; `null` en comparaciones anteriores a la regla de donación), y el estado intermedio `transactions` mientras se consulta
  `SIS.TRANSACCIONES` antes de comparar.
- `POST /api/v1/items/compare/{id}/transactions` (solo la cuenta responsable):
  cuenta en `SIS.TRANSACCIONES` los movimientos de cada artículo de la comparación
  y guarda esa foto en SQLite.

Sus errores usan la forma `{"error":"mensaje"}`. El catálogo de esquemas, las
exportaciones y el resto de este documento no existen en ese servidor
(responden `404`) y describen la API objetivo.

## Esquemas y tablas

`GET /api/v1/schemas` responde `200`:

```json
{"items":[{"name":"TABLEAU"}]}
```

`GET /api/v1/schemas/{schema}/tables` responde `200`:

```json
{"items":[{"schema":"TABLEAU","name":"ANALISISLABORATORIO"}]}
```

`GET /api/v1/schemas/{schema}/tables/{table}` responde `200` con metadatos:

```json
{"schema":"TABLEAU","name":"ANALISISLABORATORIO","columns":[{"name":"ID","type":"int64","nullable":false,"precision":10,"scale":0}]}
```

Los tipos admitidos en el campo `type` son `boolean`, `int64`, `float64`,
`decimal`, `utf8`, `binary`, `date`, `timestamp` y
`timestamp_with_timezone`. `precision`, `scale` y `byte_length` pueden ser
`null` cuando se desconocen.

## Iniciar exportación

`POST /api/v1/exports`, `Content-Type: application/json`:

```json
{"schema":"TABLEAU","table":"ANALISISLABORATORIO","destination":"/data/export","batch_size":20000}
```

`batch_size` es un entero entre 1 y 50000; el valor predeterminado es 10000.
El backend debe restringir `destination` a un directorio de exportación
configurado por el operador (o validar una selección explícita desde la UI),
resolver rutas canónicas y rechazar traversal/symlinks que escapen de esa raíz.
No aceptar rutas arbitrarias sin política local. Responde `202 Accepted`:

```json
{"id":"exp_01J...","state":"queued","status_url":"/api/v1/exports/exp_01J..."}
```

Una exportación completa lee la tabla elegida secuencialmente por cursor/fetch
por lotes. No implica una transacción de snapshot ni un orden estable salvo que
se defina explícitamente en una decisión posterior.

## Consultar progreso

`GET /api/v1/exports/{id}` responde `200`:

```json
{"id":"exp_01J...","schema":"TABLEAU","table":"ANALISISLABORATORIO","state":"reading","rows_processed":12450000,"rows_per_second":185000.0,"files_completed":8,"bytes_written":3650722201,"elapsed_ms":72000,"current_batch":623,"error":null}
```

Estados: `queued`, `connecting`, `reading`, `writing`, `cancelling`,
`completed`, `cancelled`, `failed`. `error` es `null` salvo en `failed` y
contiene `code`, `message` y `retryable`. Los contadores son acumulados y no
disminuyen. `rows_per_second` puede ser `0` al inicio o si no hay avance.

## Cancelar

`DELETE /api/v1/exports/{id}` solicita cancelación. Responde `202 Accepted`
con el progreso en estado `cancelling`; `GET` posterior termina en `cancelled`
cuando los recursos se hayan cerrado. Responde `404` si el ID no existe y
`409` si ya está en estado terminal. Cancelar no borra archivos completos
previos; cualquier archivo parcial debe retirarse o identificarse como
incompleto.

## Errores HTTP

Forma común:

```json
{"error":{"code":"invalid_argument","message":"Tamaño de lote fuera de rango","retryable":false}}
```

Usar `400` para JSON/campos inválidos, `404` para recurso inexistente, `409`
para conflicto de estado, `422` para tabla/tipo no exportable, `500` para error
interno y `503` para dependencia temporalmente no disponible. No devolver
stack traces, SQL con datos, credenciales ni detalles sensibles del host.

## Transporte de progreso

La primera versión usa polling de `GET` por simplicidad; los clientes pueden
consultar cada 1–2 segundos y detener el polling en estado terminal. SSE puede
añadirse después sin cambiar el recurso de progreso.

## Validación de la homologación SGH – CUDIM

Rutas de `/homologacion`. Exigen sesión, no usan Oracle y solo leen y escriben
`output/homologacion-cudim/homologacion.sqlite3`. Detalle en
`docs/architecture/homologacion-cudim.md`.

| Ruta | Uso |
|---|---|
| `GET /api/v1/homologacion/summary` | Cruce publicado, conteos por estado, `username`, `is_admin`. `{"run": null}` si no hay cruce |
| `GET /api/v1/homologacion/items?estado=&q=&page=` | Artículos de un estado (`por_revisar`, `sin_coincidencia`, `automaticos`, `validados`, `todos`), 25 por página |
| `GET /api/v1/homologacion/cudim?q=` | Hasta 20 códigos CUDIM que contienen todas las palabras (mínimo 3 letras) |
| `POST /api/v1/homologacion/decisions` | `{"codigo_sgh","decision","cudim"?,"nota"?}` con `decision` = `ACEPTAR`, `OTRO`, `SIN_CUDIM` o `REABRIR`; o, en un artículo ya respondido con código, `AGREGAR` / `QUITAR` otro `cudim`, `PRINCIPAL` (`cudim`) o `SIN_PRINCIPAL`. 409 si la validación es de otra persona y quien llama no es el responsable |
| `GET /api/v1/homologacion/export` | Excel final. Solo el responsable (403 al resto) |
| `GET /api/v1/homologacion/pendientes-por-seccion` | Excel de lo que falta homologar por sección y subsección, un artículo por grupo de parecidos. Cualquier usuario con sesión; lee nombres de secciones en Oracle |
