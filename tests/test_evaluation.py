"""La evaluación de respuestas calcula lo esperado con SQL al evaluar (los datos cambian a diario)."""

import pytest
from sqlalchemy import create_engine, text

from onco_research_ai.evaluation.generation_eval import QUESTIONS, Reference, is_correct


@pytest.fixture
def conn():
    engine = create_engine("sqlite://")
    with engine.connect() as c:
        c.execute(text("create table t (name text, n int)"))
        c.execute(text("insert into t values ('nivolumab', 41), ('pembrolizumab', 28)"))
        yield c


def test_reference_kinds(conn):
    assert Reference("select max(n) from t").expected(conn) == [["41"]]
    row = Reference("select name, n from t order by n desc", "row").expected(conn)
    assert row == [["nivolumab"], ["41"]]
    any_of = Reference("select name from t order by 1", "any_of").expected(conn)
    assert any_of == [["nivolumab", "pembrolizumab"]]


def test_is_correct_needs_one_text_of_every_group():
    must = [["nivolumab"], ["41"]]
    assert is_correct("Nivolumab leads with 41 phase 3 trials.", must)
    assert not is_correct("Nivolumab leads with 40 phase 3 trials.", must)


def test_known_answer_questions_have_a_reference_query():
    sql_questions = [q for q in QUESTIONS if q[1] == "sql"]
    assert sql_questions and all(
        isinstance(ref, Reference) for *_, ref in sql_questions
    )
