# Informe de alcance y responsabilidades

## Herramienta de apoyo para la depuración del catálogo de artículos (insumos y medicamentos)

| | |
|---|---|
| **Fecha** | 14 de diciembre de 2026 (actualizado el 18 de diciembre de 2026) |
| **Elaborado por** | Área de Sistemas |
| **Dirigido a** | Personal técnico que participa en la revisión de artículos y en la homologación con el catálogo CUDIM |
| **Versión** | 1.2: la regla de donación también reconoce la marca «(D)» (sección 5) |

---

## 1. Propósito

Este informe describe qué hace la herramienta de apoyo para la depuración del
catálogo de artículos, qué criterios técnicos usa y cómo se reparten las
responsabilidades entre las áreas que participan en el proceso.

Su objetivo es que todos los participantes tengan la misma información sobre
el alcance de la herramienta y sobre quién toma cada decisión, para que el
trabajo sea ordenado y se pueda rastrear.

---

## 2. Qué es la herramienta

Es una aplicación web interna de **apoyo a la decisión**. Ayuda al personal
técnico a revisar el catálogo de artículos del sistema hospitalario (SGH),
tabla `SIS.ITEMS`. El catálogo tiene dos tipos de artículo:

- **I: Insumos** (dispositivos y materiales médicos).
- **M: Medicamentos.**

La herramienta tiene dos módulos.

### 2.1 Revisión de artículos similares (empates)

- Compara las descripciones de los artículos de un mismo tipo y agrupa los que
  se parecen **por su texto**.
- Muestra a cada persona los grupos de artículos parecidos. La persona decide,
  según su conocimiento del producto:
  - qué artículos son **el mismo producto** y cuál conserva el código
    principal (*maestro*);
  - qué artículos **no deben empatarse** porque son productos distintos.
- No compara los artículos inactivos ni los de donación (secciones 4 y 5).
- Genera reportes de apoyo: empates a realizar, grupos pendientes, artículos
  fuera de la comparación (inactivos y de donación) y candidatos a bloqueo.

### 2.2 Validación de la homologación SGH – CUDIM

- Propone, por parecido de nombres, qué código del catálogo CUDIM corresponde
  a cada insumo del hospital.
- La persona que conoce el producto responde si la propuesta es correcta,
  elige otro código o indica que el producto no está en el catálogo.
- Solo lo que una persona confirma entra en la propuesta final. Ninguna
  sugerencia automática pasa al resultado sin validación humana.
- Los insumos de donación no se homologan (sección 5).

### 2.3 Lo que la herramienta **no** hace

- **No modifica el sistema hospitalario.** Solo lee la información de Oracle.
  Las decisiones se guardan en una base de datos propia de la herramienta.
- **No empata, homologa ni bloquea artículos por sí sola.** Todo lo que
  produce son sugerencias y reportes de trabajo.
- **No evalúa si dos productos son clínica o técnicamente equivalentes.** La
  similitud se calcula solo con el texto de la descripción. Dos descripciones
  muy parecidas pueden ser productos distintos (otra concentración, medida,
  presentación o uso), y dos descripciones distintas pueden ser el mismo
  producto.

Cualquier cambio en el sistema hospitalario se hace en un paso posterior e
independiente, solo con la información que el personal técnico validó.

---

## 3. Responsabilidades

### 3.1 Principio general

Las decisiones sobre **qué productos son equivalentes, qué código se conserva,
qué código CUDIM corresponde y qué artículos se bloquean** requieren
conocimiento técnico de insumos y medicamentos: composición, concentración,
presentación, medidas, uso clínico y normativa. Ese conocimiento pertenece al
personal técnico de las áreas usuarias, no al área de Sistemas.

Por eso **la responsabilidad del contenido de cada decisión es de la persona
que la registra** en la herramienta. El área de Sistemas responde por el
funcionamiento de la herramienta.

### 3.2 Matriz de responsabilidades

| Actividad | Responsable | Detalle |
|---|---|---|
| Disponibilidad y funcionamiento de la aplicación | **Área de Sistemas** | Que la aplicación esté levantada, accesible y opere según lo descrito en este informe. |
| Acceso de usuarios | **Área de Sistemas** | El ingreso usa el usuario y la contraseña de Oracle de cada persona. |
| Registro fiel de las decisiones | **Área de Sistemas** | Que cada decisión quede guardada tal como la ingresó el usuario, con su nombre, fecha y hora. |
| Extracción de datos para los reportes | **Área de Sistemas** | Que los reportes reflejen los datos de Oracle en la fecha de consulta, con los criterios descritos en las secciones 4 y 5. |
| Decidir si dos o más artículos son el mismo producto | **Personal técnico que registra la decisión** | Incluye elegir el código maestro y marcar artículos como «no empatables». |
| Validar la homologación con el catálogo CUDIM | **Personal técnico que registra la validación** | Confirmar, corregir o descartar cada propuesta. |
| Decidir el bloqueo o la baja de artículos | **Áreas usuarias responsables del catálogo** | Los reportes de candidatos a bloqueo son referenciales. Antes de bloquear hay que verificar saldos, uso vigente y procesos en curso. |
| Revisar la propuesta final antes de aplicarla | **Áreas usuarias responsables del catálogo** | Conformidad sobre el plan de empates y la homologación validada. |
| Aplicar los cambios aprobados en el sistema hospitalario | **Área de Sistemas / DBA, a solicitud formal del área usuaria** | Ejecución técnica de lo aprobado, sin modificar su contenido. |
| Confirmar el modelo de datos del sistema hospitalario | **Proveedor del SGH (SOFTCASE)** | Ver sección 4.3. |

### 3.3 Trazabilidad

Cada acción en la herramienta queda registrada con:

- el **usuario Oracle** de quien la realizó;
- la **fecha y hora**;
- la **decisión tomada** y, cuando corresponde, el valor anterior.

Antes de guardar una decisión de «no empatar», la herramienta avisa que se
registrará a nombre del usuario de la sesión, y la persona debe confirmarlo.
El historial de auditoría no se borra. Cualquier decisión se puede consultar
después: quién la tomó, cuándo y sobre qué artículos.

Una decisión registrada solo la puede cambiar quien la tomó o el responsable
de la aplicación. El cambio también queda en el historial.

---

## 4. Criterio usado para determinar la actividad de los artículos

### 4.1 Fuente de información

Para saber si un artículo está en uso, la herramienta toma de la tabla
**`SIS.TRANSACCIONES`** del sistema hospitalario:

- la **cantidad de movimientos** registrados para cada artículo;
- la **fecha del último movimiento**.

Esta información se toma como una **fotografía** en un momento dado. La fecha
de consulta aparece en cada reporte. Los movimientos posteriores a esa fecha no
se reflejan hasta que se vuelve a consultar.

### 4.2 Reglas aplicadas

| Regla | Criterio |
|---|---|
| Artículo **activo** | Tiene al menos un movimiento desde el **1 de enero de hace tres años**. Con la información de 2026, desde el 01/01/2023. |
| Artículo **inactivo** | No tiene movimientos, o su último movimiento es anterior a esa fecha. No entra en la comparación de similares y se lista aparte. |
| **Sin movimiento reciente** (reporte de candidatos a bloqueo) | Su último movimiento es anterior al mismo corte. |
| **Sin transacciones** | No tiene ningún movimiento registrado en `SIS.TRANSACCIONES`. |
| **Inconsistente** | No tiene movimientos, pero sí stock. Hay que investigarlo antes de cualquier bloqueo. |

### 4.3 Consideración que debe confirmarse con el proveedor del SGH

Usar `SIS.TRANSACCIONES` como **única fuente** para la fecha del último
movimiento es un criterio técnico adoptado sobre el modelo de datos disponible.
**El proveedor del sistema hospitalario, SOFTCASE, debe confirmarlo
formalmente.** En particular, debe confirmar:

1. Si `SIS.TRANSACCIONES` registra **todos** los movimientos que afectan a un
   artículo: ingresos, egresos, despachos a pacientes, transferencias entre
   bodegas, ajustes, devoluciones, consumos en quirófano u otros.
2. Si hay **otras tablas o procesos** que registran el uso de un artículo y no
   se reflejan en `SIS.TRANSACCIONES`, por ejemplo pedidos, órdenes de compra,
   recetas, kits o paquetes, o módulos con registro propio.
3. Si hay movimientos **históricos o depurados** que ya no estén en esa tabla.
4. El significado de los campos y códigos usados como referencia: tipos de
   artículo (`I`, `M`, `U`), el campo `USO` (`A` / `P`) y el estado del
   artículo.
5. Si el sistema registra las **donaciones** en algún campo, tabla o tipo de
   ingreso, además de la descripción del artículo (ver sección 5).

**Mientras no se tenga esa confirmación, las clasificaciones de «activo»,
«inactivo» y «candidato a bloqueo» deben tomarse como referenciales.** Las
áreas usuarias deben verificarlas antes de decidir un bloqueo o una baja. Si
SOFTCASE indica otras fuentes de movimiento, se ajustarán los criterios y se
volverán a generar los reportes.

---

## 5. Artículos de donación

En el catálogo hay artículos creados para registrar productos recibidos en
donación. La regla para identificarlos se envió a las áreas usuarias y a
SOFTCASE el 17 de diciembre de 2026 (documento «Regla para identificar y
excluir artículos de donación», v0.1). No se recibieron preguntas, y la regla
se aplica en la herramienta desde ese día. El 18 de diciembre de 2026 el área
usuaria confirmó que las descripciones que terminan en «(D)» también son
donaciones, y la regla se amplió con ellas.

### 5.1 Regla aplicada

| Regla | Criterio |
|---|---|
| Artículo **de donación** | Su descripción tiene una palabra que **empieza por «DONAC»**: `DONACION`, `DONACIÓN`, `DONACIONES` o `DONAC.`, sin distinguir mayúsculas, minúsculas ni tildes; **o termina en «(D)»**, la marca del SGH para las donaciones (`GASAS EN ROLLOS_(D)`). |
| Qué **no** cuenta | «DONA» dentro de otra palabra (`POVIDONA`, `ALGODONADO`, `ENDONASAL`, `ORTODONCIA`), insumos para donantes de sangre (`DONANTE`, `DONAN.`) y otros usos (`EN FORMA DE DONA`, `MC DONALD`), y una «D» que no está sola entre paréntesis al final (`DIMERO-D`, `(DDDR)`). |

### 5.2 Qué hace la herramienta con ellos

- **No los compara** en la revisión de similares, tengan o no movimientos.
- **Los lista aparte**, en la hoja «Donaciones» del reporte de artículos fuera
  de la comparación.
- **No los evalúa** en el reporte de candidatos a bloqueo. El resumen del
  reporte indica cuántos dejó fuera.
- **No los homologa** con el catálogo CUDIM.

Como en el resto de la herramienta, la regla no modifica el sistema
hospitalario: ningún artículo de donación se bloquea, se da de baja ni se
empata por cumplirla.

### 5.3 Situación al 17 de diciembre de 2026

| Tipo | Por «DONAC» | Por «(D)» al final | Artículos de donación |
|---|---:|---:|---:|
| I: Insumos | 115 | 180 | 295 |
| M: Medicamentos | 81 | 40 | 121 |
| U | 0 | 23 | 23 |
| **Total** | **196** | **243** | **439** |

Siguen abiertas las preguntas de la regla: si el SGH registra las donaciones en
otro lugar, qué producto corresponde a `I01-29-33` `(DONACION)`, y si un
artículo de donación que es el mismo producto que uno regular debe empatarse
con él. Si las respuestas cambian el criterio, se ajustará la regla y se
volverán a generar los reportes.

---

## 6. Limitaciones conocidas

- **Similitud por texto.** Las agrupaciones y las propuestas CUDIM se basan en
  el parecido de las descripciones. Errores de digitación, abreviaturas o
  descripciones incompletas pueden producir agrupaciones incorrectas o dejar
  fuera artículos equivalentes.
- **Calidad del dato de origen.** Los resultados dependen de la información
  registrada en el sistema hospitalario: descripciones, precios, costos,
  stock y movimientos. La herramienta no corrige esa información.
- **Fotografía de datos.** Los reportes reflejan el estado de Oracle en la
  fecha de consulta indicada en cada uno.
- **Alcance de la homologación CUDIM.** El catálogo CUDIM es de dispositivos
  médicos. La homologación se hizo solo sobre artículos de tipo **I
  (insumos)**.
- **Donaciones por texto.** Un artículo de donación cuya descripción no diga
  «donación» no se identifica. `SIS.ITEMS` no tiene otro campo que la marque.

---

## 7. Recomendaciones

1. Solicitar a **SOFTCASE** la confirmación formal de lo indicado en la
   sección 4.3 y adjuntarla a este informe.
2. Que cada área usuaria designe a las personas autorizadas para registrar
   empates y validaciones, según su especialidad.
3. Antes de aplicar cualquier cambio en el sistema hospitalario, que el área
   usuaria responsable revise y apruebe formalmente la propuesta final.
4. No bloquear artículos con stock, con procesos de compra en curso o
   clasificados como «inconsistentes» sin una revisión previa.
5. Conservar los reportes generados y el historial de auditoría como respaldo
   de las decisiones tomadas.

---

## 8. Conformidad

Las personas abajo firmantes declaran conocer el alcance de la herramienta y la
distribución de responsabilidades descrita en este informe.

| Rol | Nombre | Firma | Fecha |
|---|---|---|---|
| Área de Sistemas | | | |
| Responsable de Farmacia | | | |
| Responsable de Bodega / Insumos | | | |
| | | | |
