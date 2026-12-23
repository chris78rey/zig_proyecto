# Homologación SGH – CUDIM

Cruza los artículos del SGH (`SIS.ITEMS`) con el catálogo CUDIM por parecido de
texto y entrega un Excel con la propuesta. **No se conecta a Oracle**: ni lee
ni escribe. Los artículos salen de un Parquet de `SIS.ITEMS` ya exportado.

- Script del cruce: `scripts/homologar_cudim.py`
- Validación en la web: `scripts/homologacion_web.py`, `web/homologacion.html`, `web/css/homologacion.css`
- Pruebas: `scripts/test_homologar_cudim.py`, `scripts/test_homologacion_web.py`
- Entrada: `cudim/entrada_homologacion_cudim.xlsx` (formato v1)
- Plantilla: `cudim/plantilla_homologacion_cudim.xlsx`
- Salida: `output/homologacion-cudim/homologacion_cudim_<fecha>_<hora>.xlsx`

## Cómo repetirlo

```bash
# 1. (Solo si no existe) plantilla vacía del Excel de entrada
python3 scripts/homologar_cudim.py --plantilla

# 2. Validar el Excel de entrada sin cruzar
python3 scripts/homologar_cudim.py --validar --entrada cudim/entrada_homologacion_cudim.xlsx

# 3. Cruzar
python3 scripts/homologar_cudim.py \
  --items output/items-exports/<comparación>/parquet/part-00001.parquet \
  --entrada cudim/entrada_homologacion_cudim.xlsx

# 4. Cruzar y además dejarlo en la web para que las personas lo validen
python3 scripts/homologar_cudim.py \
  --items output/items-exports/<comparación>/parquet/part-00001.parquet \
  --publicar <usuario que publica>
```

Necesita `rapidfuzz`, `openpyxl`, `pyarrow` y `numpy` (el Python de miniconda
los tiene). Tarda unos 10 segundos con 5.000 artículos y 9.000 códigos.

El Parquet lo genera la pantalla de comparación de artículos al crear una
comparación; queda en `output/items-exports/`. El resultado solo incluye los
artículos y tipos que estén en ese Parquet: el resumen anota su fecha.

## Formato del Excel de entrada (v1)

La única definición está en el script (`CATALOG_COLUMNS`, `EXCLUDE_COLUMNS`,
`FORMAT_VERSION`). La plantilla y la validación salen de ahí. Si cambia una
hoja o una columna, hay que subir `FORMAT_VERSION`.

Hoja `catalogo_cudim`:

| Columna | Obligatoria | Uso |
|---|---|---|
| `cudim` | sí | Código CUDIM, único |
| `nombre_generico` | sí | Texto que se compara |
| `sinonimos` | no | Separados por coma o punto y coma; solo coincidencia exacta |
| `unidad_rpis`, `matriz_msp`, `especialidad`, `usado_he1`, `consumo_2025`, `precio_unitario` | no | Informativas; `usado_he1` ordena «CUDIM sin usar» |

Hoja `excluir_sgh`:

| Columna | Obligatoria | Uso |
|---|---|---|
| `codigo_sgh` | sí | `TIPO` + sección-subsección-código con 3 dígitos (`I001-001-002`), único |
| `descripcion`, `fuente`, `accion_sugerida` | no | Informativas |

Las columnas `texto_norm`, `sinonimos_norm` y `numeros_medida` se ignoran: el
script las recalcula. Cualquier otra columna también se ignora.

La validación se detiene y lista todos los problemas si falta una hoja o una
columna obligatoria, hay códigos repetidos o vacíos, un `nombre_generico`
vacío, un `codigo_sgh` con otro formato o filas de ejemplo sin borrar.

## Reglas del cruce

1. **Exclusiones.** Los artículos cuyo código está en `excluir_sgh` no se
   cruzan; salen en la hoja «Excluidos». Tampoco se cruzan los artículos de
   donación (`scripts/item_rules.py`: descripción con una palabra que empieza
   por «DONAC» o que termina en «(D)»); el script los añade solo, con fuente «Regla de donación», si
   no están ya en la hoja.
2. **Normalización**, igual en los dos lados (`normalize`): mayúsculas sin
   tildes; decimales con punto; se quitan las tolerancias (`(+/- 3 cm)`), las
   palabras vacías, las etiquetas del SGH (`USOC`, `DONACION`, `UND`) y el
   marcador de número (`N°`, `No.`); `CC` = `ML`; plural simple recortado.
   `SIN` y `NO` se conservan: «sin balón» y «con balón» son distintos.
3. **Puntaje**: promedio de `token_sort_ratio` y `token_set_ratio` de RapidFuzz
   (0–100). No es la fórmula de la comparación de artículos entre sí, porque
   los nombres CUDIM son más largos que las descripciones del SGH.
4. **Medidas**: los números de cada texto se comparan como conjunto:
   `IGUALES`, `PARCIALES` (a un lado le faltan) o `DISTINTAS`.
5. **Cascada**; cada artículo se queda con el primer método que cumple:

| Método | Condición | Resultado |
|---|---|---|
| `EXACTO` | Texto normalizado idéntico a un único nombre CUDIM | Homologado |
| `EXACTO_SINONIMO` | Idéntico a un sinónimo que solo tiene un código | Homologado |
| `SIMILITUD_ALTA` | Puntaje ≥ 94, medidas iguales, mismas palabras, misma negación y sin empate | Homologado |
| `SIMILITUD_REVISAR` | Puntaje ≥ 85 que falla alguna condición anterior | Por revisar, con el motivo |
| `SIN_COINCIDENCIA` | Puntaje < 85 | Sin homologar, con el más parecido como pista |

   - *Mismas palabras*: toda palabra de un lado tiene en el otro una que se
     le parece al menos un 80 % (admite erratas, no palabras de más como
     «extra»). El motivo lista las palabras que sobran.
   - *Empate*: entre los candidatos a menos de 3 puntos del mejor se prefiere
     el de medidas iguales; si aun así queda otro igual de bueno, va a revisión.

Los umbrales están en las constantes `REVIEW_THRESHOLD`, `HIGH_THRESHOLD`,
`TIE_MARGIN` y `WORD_MATCH`; los dos primeros se pueden cambiar con
`--umbral-revisar` y `--umbral-alta`.

## Excel de salida

| Hoja | Contenido |
|---|---|
| Resumen | Fechas, archivos, reglas y los dos cuadres |
| Homologacion | Todos los artículos cruzados, con método, CUDIM, puntaje, observación y candidatos 2 y 3 |
| Por revisar | Los `SIMILITUD_REVISAR`, con columnas `DECISION` y `REVISADO_POR` para llenar |
| SGH sin homologar | Artículos sin coincidencia, con el CUDIM más parecido |
| CUDIM sin usar | Códigos CUDIM sin ningún artículo, con el artículo SGH más parecido |
| CUDIM repetidos | Códigos propuestos para más de un artículo (posibles duplicados del SGH) |
| Excluidos | Códigos de `excluir_sgh` y si estaban en el Parquet |
| Sugerencias ITEMS | Clave del artículo, `CUDIM_CODIGO` y `CUDIM_OBSERVACION` de las coincidencias automáticas, **sin validar** |

Cuadres que el script comprueba antes de escribir (falla si no cierran):

- Artículos del Parquet = excluidos + homologados + por revisar + sin homologar.
- Códigos CUDIM = con artículo homologado + solo en revisión + sin usar.

## Campo adicional en SIS.ITEMS

La propuesta trae los valores para dos campos nuevos, que **no existen todavía
y que el script no crea**: `CUDIM_CODIGO` y `CUDIM_OBSERVACION`. El Excel del
cruce los da como «Sugerencias ITEMS» (sin validar); la «Propuesta ITEMS»
definitiva es la del Excel final de la validación en la web. La observación registra el método, el puntaje, la fecha
y la versión del formato, por ejemplo:

> Homologado con CUDIM por SIMILITUD_ALTA: similitud de texto 97.1/100
> (RapidFuzz, promedio de token_sort_ratio y token_set_ratio), mismas palabras
> y medidas iguales. Fecha 2026-12-08, formato v1.

La carga en Oracle la hace el DBA, y solo con la propuesta validada.

## Validación en la web (`/homologacion`)

Las personas confirman o corrigen en el navegador lo que propuso el cruce. La
página no vuelve a cruzar nada y **no usa Oracle**: lee y escribe solo
`output/homologacion-cudim/homologacion.sqlite3`. El acceso usa la sesión de
la aplicación de comparación (el mismo login); la página se abre desde el
enlace «Validar homologación CUDIM» o directamente en `/homologacion`.

Flujo:

1. El responsable publica el cruce con `--publicar` (paso 4 de arriba).
2. Cada persona abre `/homologacion`. Las pestañas separan los artículos:
   «Por revisar», «Sin coincidencia», «Automáticos sin validar», «Validados»,
   «Cargados por archivo» y «Todos», del puntaje más alto al más bajo, con
   buscador por descripción, código SGH o código CUDIM. «Cargados por archivo»
   es la parte de «Validados» cuyo autor es `CARGA_EXCEL`
   (`FILE_LOAD_USER`): respuestas cargadas en bloque desde un Excel ya
   homologado, que nadie validó en pantalla.
   La vista es una hoja tipo Excel: una fila por artículo, cabecera fija y 50
   filas por página. Se puede trabajar solo con el teclado: `↑` `↓` moverse,
   `S` aceptar la propuesta, `2` / `3` elegir otro candidato, `B` buscar otro,
   `N` sin CUDIM, `R` reabrir, `Enter` abrir el detalle y `Esc` cerrarlo. Al
   validar, el foco pasa a la fila siguiente.
3. En cada fila se responde a «¿Es el mismo producto?»: «Sí, es el mismo» (la
   propuesta), «No, es otro…» (abre los candidatos 2 y 3 y un buscador en todo
   el catálogo, por nombre, sinónimo o código) o «No está en el catálogo». El
   comentario es opcional.
   La página abre con una ayuda («¿Qué tengo que hacer aquí?») que explica las
   tres respuestas, que nada cambia en el sistema del hospital, que todo se
   puede corregir y que la decisión es del personal técnico que conoce el
   producto, no de Sistemas. La columna «En qué fijarse» traduce el motivo
   técnico del cruce a lenguaje llano.
4. El responsable descarga «Excel final».

Reglas:

- **El sistema no homologa nada por sí solo.** Solo lo que una persona valida
  entra en la «Propuesta ITEMS»; las coincidencias automáticas, por seguras que
  parezcan, quedan como sugerencias hasta que alguien las confirme. Cada fila
  de la propuesta lleva quién la validó y cuándo.
- Con parecido menor que 90 (`LOW_SCORE` en `web/homologacion.html`) la
  sugerencia es solo una pista: la fila avisa «Parecido bajo: verifique con
  cuidado», el botón «Sí, es el mismo» deja de ser el destacado y la tecla `S`
  primero abre las opciones.
- Cualquier usuario con sesión valida artículos sin validar.
- Una validación solo la cambia o la reabre quien la hizo o el responsable
  (`ITEMS_COMPARE_RUNNER_USER`). El Excel final solo lo descarga el responsable.
- Cada validación, cambio y reapertura queda en `hom_audit` con usuario, fecha,
  decisión y valor anterior. Nada se borra de la auditoría.
- Las validaciones se guardan por código de artículo, no por cruce: al publicar
  un cruce nuevo se conservan. Las de artículos que ya no vienen en el Parquet
  quedan guardadas y el resumen del Excel las cuenta aparte.

Varios CUDIM por artículo: un artículo ya respondido con un código puede
tener otros («+ Agregar otro CUDIM», acción `AGREGAR`; `QUITAR` los quita).
Con dos o más, uno puede marcarse como principal (`PRINCIPAL` /
`SIN_PRINCIPAL`); no es obligatorio, para que nadie elija uno al azar. El
código de la respuesta no se quita así: se cambia con «Reabrir», que borra
también los agregados. Solo quien respondió o el responsable los cambia, y
todo queda en `hom_audit`. Los agregados van en `hom_extra_cudims` y el
principal en `hom_decisions.principal`; sobreviven a un cruce nuevo.

Tablas de `homologacion.sqlite3`: `hom_runs` (cruces publicados), `hom_items` y
`hom_catalog` (cruce vigente; se sustituyen al publicar), `hom_decisions`
(una validación por artículo), `hom_extra_cudims` (CUDIM agregados) y `hom_audit`.

Excel final (`GET /api/v1/homologacion/export`):

| Hoja | Contenido |
|---|---|
| Resumen | Datos del cruce, nota de responsabilidad y cuadre: validados + sin CUDIM + sugerencias sin validar + pendientes |
| Propuesta ITEMS | `CUDIM_CODIGO` y `CUDIM_OBSERVACION`, **solo de artículos validados por una persona**. Con varios CUDIM, `CUDIM_CODIGO` es el principal, o queda vacío si no hay principal; la observación los lista |
| Propuesta ITEMS_CUDIM | Una fila por par artículo–CUDIM validado, con `PRINCIPAL` (SÍ / NO / SIN DEFINIR) y si viene de la respuesta o fue agregado |
| Varios sin principal | Artículos con varios CUDIM y sin principal, para revisarlos |
| Sugerencias sin validar | Coincidencias casi seguras (exactas o de similitud alta) que nadie confirmó; no son propuesta |
| Sin CUDIM | Artículos que una persona marcó como sin código |
| Pendientes | Por revisar o sin coincidencia que nadie validó |
| Auditoria | Todas las acciones, en orden |

Pendientes por sección (`GET /api/v1/homologacion/pendientes-por-seccion`,
botón «Descargar pendientes por sección», cualquier usuario con sesión): lo que
nadie ha respondido, para repartir el trabajo por área. Se arma al pedirlo.

| Hoja | Contenido |
|---|---|
| Resumen | Cruce, cuántos pendientes, cuántos parecidos no se listan y las reglas |
| Por subsección | Total del cruce, pendientes, por revisar, sin coincidencia, automáticos sin confirmar y de donación |
| Por sección | Lo mismo por sección, con más pendientes primero |
| Detalle pendientes | Un artículo por fila con sección, subsección, CUDIM propuesto, donación y «PARECIDOS NO LISTADOS» |

Los nombres de sección y subsección se leen de `SIS.SECCIONES` y
`SIS.SUBSECCIONES` con la cuenta de quien descarga (si Oracle no responde,
salen solo los códigos). Los grupos de artículos parecidos salen de la
comparación de empates completada más reciente de cada tipo: de cada grupo sin
decidir queda un solo artículo (el de código más bajo); de un subgrupo ya unido
queda el maestro, y ninguno si el maestro ya está homologado. Los marcados
«No empatar» salen cada uno por su lado.

La observación de un artículo validado usa el método `REVISION_MANUAL`:

> Homologado con CUDIM por REVISION_MANUAL: validado por ANA_PEREZ el
> 2026-12-09; confirma la propuesta del cruce (SIMILITUD_REVISAR, 92.6/100).
> Formato v1.

API (todas exigen sesión; ver `docs/architecture/http-api.md`):
`GET /api/v1/homologacion/summary`, `GET …/items?estado=&q=&page=`,
`GET …/cudim?q=`, `POST …/decisions`, `GET …/export`, `GET …/pendientes-por-seccion`.

## Primera ejecución (8 de diciembre de 2026)

Parquet del 30 de octubre de 2026, solo tipo `I`.

| | Cantidad |
|---|---|
| Artículos leídos | 9.864 |
| Excluidos | 4.598 |
| Coincidencias automáticas (sugerencias sin validar) | 330 (301 exactas, 1 por sinónimo, 28 por similitud alta) |
| Por revisar | 455 |
| Sin homologar | 4.481 |
| Códigos CUDIM | 8.864 = 312 con coincidencia automática + 358 solo en revisión + 8.194 sin usar |

929 códigos de `excluir_sgh` son de tipo `U` y no estaban en el Parquet.
