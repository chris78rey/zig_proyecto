"""Reglas sobre artículos de SIS.ITEMS compartidas por la comparación y la
homologación CUDIM.

Regla de donación (docs/informes/regla-articulos-donacion.md): un artículo es
de donación cuando su DESCRIPCION tiene una palabra que empieza por «DONAC»,
sin distinguir mayúsculas, minúsculas ni tildes. «DONAC» debe estar al inicio
de la descripción o tras un carácter que no sea letra, para no contar
POVIDONA, ALGODONADO, DONANTE ni ORTODONCIA.

También es de donación cuando la descripción termina en «(D)», la marca que
usa el SGH para las donaciones: «GASAS EN ROLLOS_(D)», «SABANAS DE TELA (D)».
Solo cuenta al final, que es donde aparece en todos los casos reales.
"""

import re

# [^\W\d_] es «cualquier letra», con tildes y Ñ incluidas.
DONATION_RE = re.compile(r"(?<![^\W\d_])DONAC|\(\s*D\s*\)[\s.]*$", re.IGNORECASE)
DONATION_RULE = "Descripción con una palabra que empieza por «DONAC» o que termina en «(D)»"


def is_donation(description):
    return bool(description) and DONATION_RE.search(str(description)) is not None
