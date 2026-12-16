from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

import decision_log
import load

APP = str(Path(__file__).resolve().parent.parent / "dashboard.py")
SIX = ["Invoice", "Supplier", "Amount", "Decision", "Reason", "Evidence"]


@pytest.fixture
def app(tmp_path, monkeypatch):
    load.build(tmp_path / "payables.db").close()
    monkeypatch.setenv("PAYABLES_DB", str(tmp_path / "payables.db"))
    monkeypatch.setenv("DECISION_LOG", str(tmp_path / "log.csv"))
    at = AppTest.from_file(APP, default_timeout=60).run()
    assert not at.exception
    return at, tmp_path / "log.csv"


def run_one(at, invoice_id):
    at.selectbox[0].select(invoice_id).run()
    at.button[0].click().run()
    assert not at.exception
    return at


@pytest.mark.parametrize("invoice_id, decision, evidence", [
    ("INV-1001", "Pay", "same as on file"),
    ("INV-1047", "Hold", "Remit account ends 9844; on file ends 9044"),
    ("INV-1022", "Hold", "Billed 1,404.63; PO 1,230.04"),
])
def test_run_adds_a_line_and_shows_it_at_once(app, invoice_id, decision, evidence):
    at, log = app
    run_one(at, invoice_id)
    [line] = decision_log.read(log)
    shown, table = at.dataframe[0].value, at.dataframe[1].value
    assert list(shown.columns)[:6] == SIX
    for frame in (shown, table):
        assert frame.iloc[0]["Run ID"] == line["run_id"] and frame.iloc[0]["Time (UTC)"] == line["timestamp"]
        assert frame.iloc[0]["Decision"] == decision and evidence in frame.iloc[0]["Evidence"]


def test_one_row_per_decision_newest_first(app):
    at, log = app
    run_one(run_one(at, "INV-1001"), "INV-1001")
    table = at.dataframe[1].value
    assert len(table) == 2 and "Already scheduled" in table.iloc[0]["Reason"]
    at.checkbox[0].check().run()
    assert len(at.dataframe[1].value) == 1
