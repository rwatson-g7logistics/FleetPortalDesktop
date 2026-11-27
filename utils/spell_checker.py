"""
utils/spell_checker.py
----------------------
Native PySide6 spell checking engine for G7 Fleet Portal Desktop.
Provides real-time squiggly red underlines and right-click suggestion context menus
pre-seeded with automotive and delivery fleet vocabulary.
"""

import re
from typing import Optional
from spellchecker import SpellChecker

from PySide6.QtWidgets import QTextEdit, QLineEdit, QMenu
from PySide6.QtGui import (
    QSyntaxHighlighter, QTextCharFormat, QColor, QTextCursor, QAction
)

FLEET_VOCABULARY = [
    "AMZN", "Amazon", "Merchants", "Kingbee", "U-Haul", "UHaul", "Budget",
    "Enterprise", "LMR", "Hertz", "G7", "Safelite", "Mavis",
    "ProMaster", "Promaster", "Transit", "Sprinter", "Metris", "Freightliner",
    "Rivian", "BrightDrop", "Zevo", "Isuzu", "Hino", "Savana", "Cutaway",
    "VIN", "PAVE", "odometer", "rotors", "caliper", "calipers", "scalloped",
    "alignment", "resurfaced", "defleet", "defleeted", "outtake", "mileage",
    "subframe", "tie-rod", "balljoint", "struts", "alternator", "serpentine",
    "DF", "PF", "DR", "PR", "32nds", "Odo", "mi", "telemetry", "sop"
]

_SPELL_ENGINE: Optional[SpellChecker] = None


def get_spell_checker() -> SpellChecker:
    """Returns initialized singleton SpellChecker with custom fleet vocabulary."""
    global _SPELL_ENGINE
    if _SPELL_ENGINE is None:
        _SPELL_ENGINE = SpellChecker(language='en')
        _SPELL_ENGINE.word_frequency.load_words([w.lower() for w in FLEET_VOCABULARY])
    return _SPELL_ENGINE


class SpellCheckHighlighter(QSyntaxHighlighter):
    """Real-time syntax highlighter applying red wavy underlines to misspelled words."""

    WORD_PATTERN = re.compile(r"\b[A-Za-z']+\b")

    def __init__(self, document):
        super().__init__(document)
        self.spell = get_spell_checker()
        self.error_format = QTextCharFormat()
        self.error_format.setUnderlineColor(QColor("#F38BA8"))
        self.error_format.setUnderlineStyle(QTextCharFormat.UnderlineStyle.WaveUnderline)

    def highlightBlock(self, text: str) -> None:
        if not text:
            return
        for match in self.WORD_PATTERN.finditer(text):
            word = match.group()
            if len(word) <= 1 or word.isdigit():
                continue
            clean_word = word.lower().strip("'")
            if clean_word and clean_word in self.spell.unknown([clean_word]):
                self.setFormat(match.start(), match.end() - match.start(), self.error_format)


class SpellCheckTextEdit(QTextEdit):
    """Drop-in replacement for QTextEdit with live underlines and right-click suggestions."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.highlighter = SpellCheckHighlighter(self.document())
        self.spell = get_spell_checker()

    def contextMenuEvent(self, event) -> None:
        menu: QMenu = self.createStandardContextMenu()
        cursor = self.cursorForPosition(event.pos())
        cursor.select(QTextCursor.SelectionType.WordUnderCursor)
        selected_word = cursor.selectedText().strip()

        if selected_word and len(selected_word) > 1:
            clean_word = selected_word.lower().strip("'")
            if clean_word in self.spell.unknown([clean_word]):
                candidates = list(self.spell.candidates(clean_word) or [])[:4]
                suggestion_menu = QMenu("Spelling Suggestions", self)
                suggestion_menu.setStyleSheet("""
                    QMenu { background-color: #181825; color: #CDD6F4; border: 1px solid #45475A; }
                    QMenu::item:selected { background-color: #313244; color: #A6E3A1; }
                """)
                if candidates:
                    for cand in candidates:
                        replacement = cand.capitalize() if selected_word[0].isupper() else cand
                        act = QAction(f"✨ {replacement}", self)
                        act.triggered.connect(lambda _, r=replacement, c=cursor: self._apply_correction(c, r))
                        suggestion_menu.addAction(act)
                else:
                    no_sug = QAction("No suggestions found", self)
                    no_sug.setEnabled(False)
                    suggestion_menu.addAction(no_sug)

                add_word_act = QAction(f"➕ Add '{selected_word}' to Dictionary", self)
                add_word_act.triggered.connect(lambda _, w=clean_word: self._add_to_dictionary(w))
                suggestion_menu.addAction(add_word_act)

                menu.insertMenu(menu.actions()[0], suggestion_menu)
                menu.insertSeparator(menu.actions()[1])

        menu.exec(event.globalPos())

    def _apply_correction(self, cursor: QTextCursor, replacement: str) -> None:
        cursor.beginEditBlock()
        cursor.insertText(replacement)
        cursor.endEditBlock()

    def _add_to_dictionary(self, word: str) -> None:
        self.spell.word_frequency.load_words([word.lower()])
        self.highlighter.rehighlight()


class SpellCheckLineEdit(QLineEdit):
    """Drop-in replacement for QLineEdit with right-click spelling suggestions."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.spell = get_spell_checker()

    def contextMenuEvent(self, event) -> None:
        menu: QMenu = self.createStandardContextMenu()
        raw_text = self.text()
        pos = self.cursorPositionAt(event.pos())
        words = list(re.finditer(r"\b[A-Za-z']+\b", raw_text))
        target_match = next((m for m in words if m.start() <= pos <= m.end()), None)

        if target_match:
            word = target_match.group()
            clean_word = word.lower().strip("'")
            if len(clean_word) > 1 and clean_word in self.spell.unknown([clean_word]):
                candidates = list(self.spell.candidates(clean_word) or [])[:4]
                suggestion_menu = QMenu("Spelling Suggestions", self)
                suggestion_menu.setStyleSheet("""
                    QMenu { background-color: #181825; color: #CDD6F4; border: 1px solid #45475A; }
                    QMenu::item:selected { background-color: #313244; color: #A6E3A1; }
                """)
                if candidates:
                    for cand in candidates:
                        rep = cand.capitalize() if word[0].isupper() else cand
                        act = QAction(f"✨ {rep}", self)
                        act.triggered.connect(lambda _, r=rep, m=target_match: self._apply_correction(m, r))
                        suggestion_menu.addAction(act)
                else:
                    no_sug = QAction("No suggestions found", self)
                    no_sug.setEnabled(False)
                    suggestion_menu.addAction(no_sug)

                add_word_act = QAction(f"➕ Add '{word}' to Dictionary", self)
                add_word_act.triggered.connect(lambda _, w=clean_word: self.spell.word_frequency.load_words([w]))
                suggestion_menu.addAction(add_word_act)

                menu.insertMenu(menu.actions()[0], suggestion_menu)
                menu.insertSeparator(menu.actions()[1])

        menu.exec(event.globalPos())

    def _apply_correction(self, match: re.Match, replacement: str) -> None:
        txt = self.text()
        self.setText(txt[:match.start()] + replacement + txt[match.end():])
        self.setCursorPosition(match.start() + len(replacement))