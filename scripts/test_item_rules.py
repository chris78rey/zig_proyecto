import unittest

from item_rules import is_donation


class DonationRuleTest(unittest.TestCase):
    def test_counts_word_starting_with_donac(self):
        for text in ("JERINGA 10 CC DONACION", "(DONACION) CATETER NO. 18", "TIRA ADHESIVA REDONDA_DONACION",
                     "OXITOCINA AMPOLLA 1 ML-DONACION", "RITONAVIR SOLIDO ORAL 100 MG.DONACION",
                     "DETERMINACION DE TP (DONACIÓN)", "gasa donación", "DONACIONES VARIAS", "GASA DONAC.",
                     "GASAS EN ROLLOS_(D)", "SABANAS DE TELA HOSPITALARIA (D)", "VENDAJE MIGHTY-X _(D)",
                     "BATA MANGA LARGA TALLA MEDIANA (D) ", "enjuague bucal (d)"):
            self.assertTrue(is_donation(text), text)

    def test_ignores_other_words_and_empty(self):
        for text in ("POVIDONA SOLUCION AL 10%", "VENDA ALGODONADA", "BROCA ENDONASAL", "ESTUCHE DE ORTODONCIA",
                     "CELULA PANTALLA POOL (PARA DONANTE)", "ANTICUERPOS DONAN.DE SANGR", "ALMOHADILLA EN FORMA DE DONA",
                     "PRESURE LEVEL CONTROL (MC DONALD)", "ÑDONACION", "", None,
                     "VITAMINA (D) 1000 UI", "BOTON DORADO 36-D", "DETERMINACIONES DE DIMERO-D",
                     "GENERADOR DE MARCAPASOS DEFINITIVO BICAMERAL (DDDR)", "CABLE DISPLAY PORT (DP)"):
            self.assertFalse(is_donation(text), text)


if __name__ == "__main__":
    unittest.main()
