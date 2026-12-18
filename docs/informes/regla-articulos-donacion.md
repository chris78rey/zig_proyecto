# Regla para identificar y excluir artículos de donación

## Propuesta sometida a observaciones

| | |
|---|---|
| **Fecha** | 17 de diciembre de 2026 |
| **Elaborado por** | Área de Sistemas |
| **Dirigido a** | Áreas usuarias responsables del catálogo de artículos y proveedor del SGH (SOFTCASE) |
| **Versión** | 0.1 (borrador para observaciones) |
| **Plazo para observaciones** | [fecha límite] |

> **Estado:** enviada al grupo el 17/12/2026 sin preguntas; aplicada en la
> herramienta ese mismo día (`scripts/item_rules.py`). El 18/12/2026 se amplió
> la Regla 1 con las descripciones que terminan en «(D)», confirmadas como
> donaciones por el área usuaria.

---

## 1. Propósito

En el catálogo de artículos del sistema hospitalario (tabla `SIS.ITEMS`) hay
artículos creados para registrar productos recibidos en **donación**. Este
documento propone la regla con la que la herramienta de apoyo los identificará
y los excluirá de sus reportes y listados. También muestra cuántos artículos
cumplen hoy la regla y pide observaciones antes de aplicarla.

La regla **solo afecta a los reportes de la herramienta**. No modifica el
sistema hospitalario ni empata, homologa, bloquea o da de baja ningún artículo.

---

## 2. Reglas propuestas

### Regla 1: Identificación

> Un artículo es **de donación** cuando su descripción (campo `DESCRIPCION`)
> contiene una palabra que **empieza por «DONAC»**, o cuando **termina en
> «(D)»**, la marca que usa el SGH para las donaciones.

| Condición | Detalle |
|---|---|
| Campo evaluado | `DESCRIPCION` de `SIS.ITEMS` |
| Tipos de artículo | Todos: `I` (insumos), `M` (medicamentos) y `U` |
| Mayúsculas y tildes | No se distinguen: cuenta `DONACION`, `DONACIÓN`, `Donación`, `DONACIONES` o `DONAC.` |
| Posición | En cualquier parte de la descripción |
| Inicio de palabra | «DONAC» debe estar al inicio de la descripción o ir precedido por un carácter que no sea letra: espacio, paréntesis, guion, guion bajo o punto |
| Marca «(D)» | Solo cuenta al final de la descripción, con o sin guion bajo o espacio antes: `…_(D)`, `… (D)`. En los datos reales siempre aparece al final |

**Ejemplos que cumplen la regla:**

| Descripción | Por qué cuenta |
|---|---|
| `JERINGA 10 CC DONACION` | Palabra al final |
| `(DONACION) CATETER NO. 18` | Entre paréntesis, al inicio |
| `TIRA ADHESIVA REDONDA_DONACION` | Precedida por guion bajo |
| `OXITOCINA … AMPOLLA 1 ML-DONACION` | Precedida por guion |
| `DETERMINACION DE TP (DONACIÓN)` | Con tilde |
| `GASAS EN ROLLOS_(D)` | Termina en «(D)» |
| `SABANAS DE TELA HOSPITALARIA (D)` | Termina en «(D)» |

**Ejemplos que no cumplen la regla:**

| Descripción | Por qué no cuenta |
|---|---|
| `POVIDONA SOLUCION AL 10% 120 ML` | «DONA» está dentro de otra palabra |
| `VENDA ALGODONADA`, `BROCA … ENDONASAL`, `… ORTODONCIA` | «DONA» o «DONC» están dentro de otra palabra |
| `CELULA PANTALLA POOL (PARA DONANTE)` | Es un insumo para donantes de sangre, no una donación |
| `… IRREGULARES DONAN.DE SANGR` | Es un insumo para donantes de sangre, no una donación |
| `ALMOHADILLA DE CABEZA EN FORMA DE DONA` | Describe una forma |
| `PRESURE LEVEL CONTROL (MC DONALD)` | Es una marca |
| `DETERMINACIONES DE DIMERO-D`, `BOTON DORADO 36-D` | La «D» no está entre paréntesis |
| `GENERADOR DE MARCAPASOS … BICAMERAL (DDDR)` | Entre paréntesis hay más que una «D» |

### Regla 2: Exclusión

> Los artículos que cumplen la Regla 1 **se excluyen de los reportes y
> listados de la herramienta**: revisión de similares (empates), homologación
> CUDIM y reportes de inactivos y candidatos a bloqueo.

- La exclusión se recalcula cada vez que se consultan los datos de Oracle.
- Los artículos excluidos se listan en un reporte aparte para que se puedan
  consultar.

### Equivalente técnico (referencia)

```sql
SELECT TIPO, SBS_SCC_CODIGO, SBS_CODIGO, CODIGO, DESCRIPCION
FROM SIS.ITEMS
WHERE REGEXP_LIKE(DESCRIPCION, '(^|[^A-Z])DONAC', 'i')
   OR REGEXP_LIKE(DESCRIPCION, '\(\s*D\s*\)[[:space:].]*$', 'i');
```

---

## 3. Resultado con los datos actuales

Datos de Oracle consultados el **17 de diciembre de 2026**: 23.826 artículos.

| Tipo | Artículos en el catálogo | Por «DONAC» | Por «(D)» al final | Cumplen la regla |
|---|---:|---:|---:|---:|
| I: Insumos | 10.014 | 115 | 180 | 295 |
| M: Medicamentos | 976 | 81 | 40 | 121 |
| U | 12.836 | 0 | 23 | 23 |
| **Total** | **23.826** | **196** | **243** | **439** |

- 194 descripciones dicen `DONACION` y 2 dicen `DONACIÓN` con tilde.
- Ningún artículo tiene las dos marcas a la vez. Los de «(D)» se crearon entre
  el 28/06/2016 y el 07/05/2025.
- La lista con las dos marcas está en `items_donacion_con_D_2026-12-17.csv`,
  con una columna `REGLA` que dice por cuál cuenta cada artículo.
- Los artículos se crearon entre el 25/02/2013 y el 11/12/2026.
- La lista completa se adjunta en `items_donacion_2026-12-17.csv`, con código,
  descripción, unidad, estado, uso y fecha de creación.

**Casos que requieren atención:**

- `I01-29-33`: su descripción es solo `(DONACION)` y no indica de qué producto
  se trata.
- Varios medicamentos de donación tienen un equivalente regular en el catálogo
  con la misma concentración y presentación, por ejemplo lidocaína,
  paracetamol y propofol.

---

## 4. Limitaciones

- **La regla depende del texto de la descripción.** Una donación registrada
  sin la palabra «donación» ni la marca «(D)» al final no se identifica.
- **`SIS.ITEMS` no tiene otro campo que marque una donación.** El campo más
  parecido, `CONSIGNACION`, corresponde a otra figura. El campo `ESTADO` tiene
  el mismo valor (`D`) en los 23.826 artículos, así que no sirve para
  distinguirlos.
- **Los datos son una fotografía a la fecha de consulta.** Los artículos
  creados o modificados después no se reflejan hasta volver a consultar.

---

## 5. Observaciones solicitadas

### 5.1 Al proveedor del SGH (SOFTCASE)

1. ¿El sistema registra las donaciones en algún otro lugar, como otro campo de
   `SIS.ITEMS`, otra tabla, el tipo de ingreso a bodega o el proveedor? Si es
   así, ¿cuál es, para usarlo en lugar de la descripción o junto con ella?
2. ¿Qué significan los valores del campo `ESTADO` (hoy todos `D`) y del campo
   `USO` (`A` / `P`)?

### 5.2 A las áreas usuarias

3. ¿Los 196 artículos del CSV son efectivamente donaciones que deben
   excluirse? Indiquen los que falten y los que estén mal clasificados.
4. Un artículo de donación que es el mismo producto que un artículo regular,
   ¿debe **excluirse** o **empatarse** con el regular?
5. ¿Los insumos de donación deben quedar fuera de la **homologación con el
   catálogo CUDIM**?
6. Los artículos de donación sin stock ni movimiento reciente, ¿deben
   revisarse aparte como candidatos a **bloqueo**?
7. ¿Qué producto corresponde al artículo `I01-29-33` `(DONACION)`?
8. Para el futuro: ¿se debe seguir creando un código nuevo por cada donación,
   o registrar la donación en el ingreso usando el código regular del
   producto?

---

## 6. Cómo enviar las observaciones

Envíen sus observaciones al Área de Sistemas hasta el **[fecha límite]**,
citando el número de la pregunta o el código del artículo. Si no se reciben
observaciones en ese plazo, las reglas de la sección 2 se aplicarán tal como
están en los reportes de la herramienta.
