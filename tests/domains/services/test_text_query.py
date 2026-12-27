"""Forms of words in a query. The boundaries of keys are tested in test_policy.py."""

import sqlite3

import pytest

from tg_folder.domains.services.text_query import Query


def indexed(query: Query, text: str) -> bool:
    """Whether the FTS expression selects the text, as in the real index."""
    with sqlite3.connect(":memory:") as db:
        tokenizer = "unicode61 remove_diacritics 0 tokenchars '_'"  # as in the writer
        db.execute(f'CREATE VIRTUAL TABLE t USING fts5(text, tokenize="{tokenizer}")')
        db.execute("INSERT INTO t VALUES (?)", (text,))
        return bool(db.execute("SELECT 1 FROM t WHERE t MATCH ?", (query.fts,)).fetchone())


@pytest.mark.parametrize(
    ("query", "words"),
    [
        ("задача", "задачи задачу задач задачами ЗАДАЧА"),
        ("задачами", "задача задач"),
        ("ошибка", "ошибки ошибок ошибками"),
        ("ошибок", "ошибка ошибки"),
        ("настройка", "настроек настройки"),
        ("настроек", "настройка"),
        ("отчет", "отчёт отчёта отчеты"),
        ("отчёты", "отчет отчёт"),
        ("деплой", "деплоя деплою деплоем деплоить"),
        ("деплоя", "деплой деплою"),
        ("большой", "большая большого"),
        ("баг", "баги бага багов"),
        ("deployed", "deploy deploys deployment"),
        ("query", "queries"),
        ("queries", "query"),
        ("bug", "bugs"),
        ("make", "making makes"),
        ("making", "make"),
        ("учётка", "учёток учеток учетка"),
        ("учеток", "учётка"),
        ("İstanbul", "İstanbul"),
        ("монитор", "мониторинг"),  # the beginning of a longer word
    ],
)
def test_forms_of_a_word_match(query: str, words: str) -> None:
    parsed = Query.parse(query)
    for word in words.split():
        text = f"тут {word}, вот"
        assert indexed(parsed, text), word
        span = parsed.find(text)
        assert span is not None and text[slice(*span)] == word


@pytest.mark.parametrize(
    ("query", "words"),
    [
        ("настроек", "настроение"),
        ("баг", "багаж"),
        ("код", "кодекс"),
        ("ко\u0301д", "ко\u0301декс"),
        ("API", "apiary"),
        ("API-314", "API-3140 API-315"),
        ("строка", "строить"),
        ("задача", "сверхзадача"),
    ],
)
def test_other_words_do_not_match(query: str, words: str) -> None:
    for word in words.split():
        assert Query.parse(query).find(f"тут {word}, вот") is None, word


def test_exact_phrase_differs_from_its_forms() -> None:
    query = Query.parse("новая задача")
    assert query.exact("Новая задача готова")
    assert query.find("Новые задачи готовы") and not query.exact("Новые задачи готовы")
