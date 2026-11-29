"""Замена слов в названиях — общие правила для выражений подписей.

Правило — слово или фраза и её сокращение.  Замена идёт по границам
слова, чтобы «Прудовая» не попало под «пруд», и не применяется к
названию, состоящему только из этого слова.

Регулярные выражения собираются один раз при загрузке модуля, а перед
заменой проверяется, есть ли слово в названии: у большинства названий
ни одно правило не срабатывает, а вызовов подписей на кадр тысячи.
"""

import re

# Признаки слова: буквы и цифры.
WORD_EDGE = r"0-9A-Za-zА-Яа-яЁё-"


def build_rules(rules, edges=WORD_EDGE, skip_whole=False):
    """Готовые правила замены.

    Возвращает кортеж правил: (выражение, слово в свёрнутом регистре,
    сокращение, не применять к названию из одного слова).
    """
    compiled = []
    for word, short in rules:
        pattern = re.compile(
            r"(?<![{edges}]){word}(?![{edges}])".format(
                edges=edges, word=re.escape(word)),
            re.IGNORECASE)
        compiled.append((pattern, word.casefold(), short, skip_whole))
    return tuple(compiled)


def apply_rules(text, rules, low=None, folded=None):
    """Применить правила к тексту.

    Возвращает (текст, текст в нижнем регистре, текст в свёрнутом
    регистре).  Нижний регистр нужен вызывающему коду, чтобы не считать
    его заново после каждой замены.
    """
    if low is None:
        low = text.lower()
    if folded is None:
        folded = text.casefold()
    for pattern, needle, short, skip_whole in rules:
        if needle not in folded:
            continue
        if skip_whole and pattern.fullmatch(text):
            continue
        new = pattern.sub(short, text)
        if new != text:
            text = new
            low = text.lower()
            folded = text.casefold()
    return text, low, folded
