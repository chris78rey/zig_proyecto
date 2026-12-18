"""Reglas sobre artículos de SIS.ITEMS compartidas por la comparación y la
homologación CUDIM.

Regla de donación (docs/informes/regla-articulos-donacion.md): un artículo es
de donación cuando su DESCRIPCION tiene una palabra que empieza por «DONAC»,
sin distinguir mayúsculas, minúsculas ni tildes. «DONAC» debe estar al inicio
de la descripción o tras un carácter que no sea letra, para no contar
POVIDONA, ALGODONADO, DONANTE ni ORTODONCIA.
"""

import re

# [^\W\d_] es «cualquier letra», con tildes y Ñ incluidas.
DONATION_RE = re.compile(r"(?<![^\W\d_])DONAC", re.IGNORECASE)
DONATION_RULE = "Descripción con una palabra que empieza por «DONAC»"


def is_donation(description):
    return bool(description) and DONATION_RE.search(str(description)) is not None
