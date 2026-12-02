# Interfaz web local

## Estado actual

`web/` contiene la aplicación de comparación y revisión de `SIS.ITEMS`
(`items-compare.html`) y su pantalla de acceso (`login.html`), servidas por
`scripts/serve-web-probe.py`. El dashboard de demostración, la pantalla de
prueba Oracle → Parquet (`/probe`) y la exportación de `SIS.ITEMS` a Excel se
retiraron junto con sus rutas; quedan en el historial de Git si hay que
recuperarlas. La exportación general de tablas se hace hoy desde la línea de
comandos con `scripts/oracle-read-probe.sh`.

La página `/items/compare` ejecuta el flujo Zig para un solo `TIPO`, normaliza
mayúsculas, acentos y puntuación, recupera hasta ocho candidatos por descripción
con RapidFuzz y puntúa cada par combinando similitud de caracteres (65 %) y de
palabras ordenadas (35 %). El umbral inicial es 85/100; retiene hasta 10.000
candidatos y agrupa los artículos conectados por similitud. Cada tarjeta muestra
la clave primaria `TIPO`, `SBS_SCC_CODIGO`, `SBS_CODIGO`, `CODIGO`. La vista de
revisión permite crear varios subgrupos dentro de un grupo o marcar artículos
como «No empatar». Las decisiones y su auditoría quedan en
`output/items-review/review.sqlite3`; Oracle no se modifica.

El servidor muestra `/login` para las páginas y APIs protegidas. El formulario
valida usuario y contraseña con Oracle. La cookie de sesión es `HttpOnly`, la
sesión y credenciales viven solo en memoria del servidor, y SQLite conserva las
decisiones con usuario y fecha, nunca la contraseña.

Cada corrida de comparación se guarda en SQLite con su creador, tipo, umbral,
candidatos y estado. La lista «Corridas guardadas» permite que otros usuarios
Oracle abran la corrida después de reiniciar el servidor. Los cambios se
conservan como eventos de auditoría con responsable y fecha.
`/items/compare` es la ventana de ejecución; por defecto, solo `christian_ruiz`
puede iniciar corridas. El usuario se configura mediante
`ITEMS_COMPARE_RUNNER_USER`. Al terminar, la corrida ofrece abrir `/items/review`
en otra pestaña. Esa vista muestra los grupos guardados a lo ancho de la ventana.
Christian puede ver todos los grupos y retirar corridas. El retiro las oculta del
historial activo y guarda responsable y fecha; conserva candidatos y auditoría
en SQLite.

No hay asignación previa. Cualquier usuario Oracle que inicie sesión ve todas
las corridas completadas y todos sus grupos, y puede confirmar subgrupos, elegir
el maestro de un subgrupo que aún no lo tiene o marcar artículos como «No
empatar». Para encontrar lo que conoce, cada persona busca por texto de la
descripción, código o sección; la búsqueda ignora mayúsculas, acentos y
puntuación, y exige que todas las palabras aparezcan en algún artículo del
grupo. Cada decisión guarda su autor y fecha, y queda en el historial de
auditoría. Solo el administrador (`ITEMS_COMPARE_RUNNER_USER`) puede reabrir
subgrupos, reactivar artículos marcados «No empatar» o cambiar un maestro ya
elegido; el servidor verifica estas reglas al guardar. Las asignaciones de
corridas anteriores se conservan en SQLite como historial, pero ya no se usan.
Sobre la lista hay un indicador de avance de toda la corrida: «Faltan X de Y
grupos por revisar», con barra de progreso, porcentaje, artículos pendientes y
subgrupos confirmados que aún no tienen maestro. Un grupo cuenta como revisado
cuando ningún artículo queda pendiente (todos están en un subgrupo confirmado o
marcados como no empatables). No depende de la búsqueda ni del filtro, y sigue
visible dentro de un grupo.

Dentro de un grupo, «Marcar grupo como no empatable» marca de una vez todos los
artículos pendientes como distintos entre sí; «No empatar» hace lo mismo con
un solo artículo. Ambas acciones abren un modal con los artículos afectados y
el aviso de que la decisión se guardará a nombre del usuario Oracle de la
sesión, con fecha y hora, y que solo el administrador podrá revertirla. Nada se
guarda hasta pulsar «Sí, guardar a mi nombre»; «Cancelar» o Escape no guardan.

Al añadir un artículo a un subgrupo en formación, su tarjeta no sale de la
cuadrícula: deja un hueco del mismo tamaño con «Añadido al subgrupo» y un botón
«Devolver aquí». Así los demás artículos no se desplazan y un segundo clic no
cae sobre un artículo distinto.

En la lista, los grupos se muestran solo para consulta. Para trabajar en uno se
pulsa «Trabajar en este grupo»: la página oculta los demás grupos, los filtros y
la paginación, y deja una barra fija para volver a la lista. Mientras alguien
está dentro de un grupo, la página envía un latido cada 30 segundos; los demás
ven «En revisión por …» en ese grupo y, si intentan entrar, se les pide
confirmación. Quien ya está dentro ve un aviso si otra persona entra después.
La presencia vive solo en memoria del servidor y caduca a los 90 segundos sin
latido; es un aviso, no un bloqueo. Cada usuario solo figura en un grupo a la
vez. La paginación muestra botones numerados para saltar directamente a una página.
Los precios de venta se destacan en cada artículo; los valores cero aparecen en
rojo.

En cada subgrupo confirmado como mismo artículo, quien lo revisa hace clic
en la tarjeta que conservará la clave maestra. La selección queda en SQLite con
usuario, fecha y evento de auditoría; solo se admite una clave que pertenezca
al subgrupo. Para guardar un subgrupo nuevo, primero debe elegir una tarjeta
maestra; sin esa selección, la confirmación permanece deshabilitada. Los
subgrupos guardados se muestran colapsados con su cantidad de artículos y el
maestro actual; al desplegarlos, el administrador puede cambiar el maestro o
reabrir artículos.
Christian puede descargar el reporte Excel de empates. La hoja `Empates a
realizar` relaciona cada clave origen que se absorberá con la clave maestra,
presenta por separado los campos `TIPO`, `SBS_SCC_CODIGO`, `SBS_CODIGO` y
`CODIGO` del origen y del maestro, con columnas ampliadas para leer los códigos;
la hoja `Pendientes de maestro` enumera subgrupos confirmados que aún requieren
esa elección. El archivo es un plan de trabajo y no ejecuta cambios en Oracle.

Christian configura por corrida el porcentaje mínimo para sugerir «Mismo
artículo» (predeterminado 94 %, rango desde la similitud mínima hasta 100 %).
El control no permite usar una sugerencia por debajo del mínimo de similitud y
el servidor valida la misma regla. El umbral queda guardado con la corrida. Los
grupos y sus relaciones se ordenan por puntaje descendente; los artículos
dentro del grupo se ordenan por su vínculo más fuerte.

Cada tarjeta de artículo muestra cuántos movimientos tiene en
`SIS.TRANSACCIONES` y la fecha del último, o «Sin transacciones» destacado. Es
una foto: se toma al crear la corrida y queda fija; Christian puede volver a
tomarla con «Consultar transacciones». La consulta solo lee Oracle (un conteo
agrupado por artículo para el `TIPO` de la corrida) y guarda el resultado en
SQLite con fecha y responsable. El reporte de empates incluye las transacciones
del origen y del maestro y la fecha de la consulta. Si la consulta falla al
crear la corrida, esta se completa igual y las tarjetas no muestran el dato.

Cada tarjeta de artículo lleva una marca con los mismos criterios del reporte
de candidatos a bloqueo: «Candidato fuerte a bloquear» (sin transacciones y con
precio o costo en 0), «Candidato a bloquear» (sin transacciones), «Candidato a
bloquear · valor 0» (precio o costo en 0) y «Stock sin transacciones · no
bloquear todavía». El motivo aparece al pasar el cursor. Sin foto de
transacciones solo se marca el valor en 0.

El administrador puede descargar «Candidatos a bloqueo», un Excel que cubre
todos los artículos del `TIPO` de la corrida, no solo los de los grupos. Lee
`SIS.ITEMS` en el momento y usa la foto de transacciones, que ahora guarda todo
el tipo; si la foto es anterior a este cambio, pide volver a consultarla. Tiene
una hoja de resumen y cinco hojas, y un artículo puede aparecer en varias:
sin transacciones y con valor cero (precio de venta o costo promedio en 0 o
vacío), solo sin transacciones, solo valor cero, sin movimiento reciente (la
última transacción tiene más de 2 años, `STALE_MOVEMENT_DAYS`) e inconsistentes
(sin transacciones pero con stock). Cada fila trae la fecha de creación, las
transacciones, si el artículo está en un grupo de similares y su situación en la
revisión, y una sugerencia; por ejemplo, el maestro elegido nunca se sugiere
bloquear y lo que sigue pendiente en un grupo se manda primero a revisar allí.
El reporte no modifica Oracle.

La página usa `GET /api/v1/items/types` para cargar los valores distintos de
`TIPO` y su cantidad. Las rutas que atiende el servidor están en
[`http-api.md`](../http-api.md), apartado «Estado actual».

La interfaz usa HTML, CSS y JavaScript nativos, sin dependencias de runtime,
framework ni recursos remotos. El API general de catálogo, exportaciones
asíncronas y cancelación descrito en `http-api.md` sigue pendiente.
