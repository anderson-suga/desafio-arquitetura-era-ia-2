"""Testes do prompt de sistema: prefixo estavel para cache do provider e data/hora atuais."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

from assistant.prompt import MANUAL, system_prompt  # noqa: E402


def count_tokens(text: str) -> int:
    return len(text) // 4


class SystemPromptTests(unittest.TestCase):
    def test_prefixo_estatico_compartilhado(self):
        """Duas chamadas com timestamps diferentes compartilham o prefixo MANUAL."""
        first = system_prompt()
        second = system_prompt()
        shared = 0
        for a, b in zip(first, second):
            if a != b:
                break
            shared += 1
        self.assertGreaterEqual(shared, len(MANUAL),
                                "o prefixo comum deve cobrir todo o MANUAL")
        self.assertGreaterEqual(count_tokens(first[:shared]), 1024,
                                "o prefixo compartilhado precisa ter ao menos 1024 tokens")

    def test_manual_no_inicio_e_data_hora_no_fim(self):
        text = system_prompt()
        self.assertTrue(text.startswith(MANUAL), "o MANUAL estatico deve abrir o system prompt")
        self.assertIn("Data e hora atual:", text)
        self.assertGreater(text.index("Data e hora atual:"), len(MANUAL),
                           "a data e a hora devem vir depois do MANUAL")
        self.assertNotIn("Data e hora atual:", text[:len(MANUAL)])

    def test_data_e_hora_atuais_sempre_presentes(self):
        text = system_prompt()
        tail = text[len(MANUAL):]
        self.assertRegex(tail, r"Data e hora atual: \d{4}-\d{2}-\d{2}T")


if __name__ == "__main__":
    unittest.main()
