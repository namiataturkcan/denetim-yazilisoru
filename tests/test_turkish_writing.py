import csv
import io
from copy import deepcopy
from unittest.mock import patch

import pytest
from test_app import report
from test_entry_comparison import HEADERS, workbook
from test_entry_comparison_ui import Upload, setup
from test_incoming_ui import click

import app
from summary_proofreading import check_summary, inspect_summary
from writing_ui import approved_csv, highlighted, revised


@pytest.mark.parametrize(
    "before,after",
    [
        ("unvanı", "ünvanı"),
        ("unvanlarına", "ünvanlarına"),
        ("UNVANI", "ÜNVANI"),
        ("Yanısıra", "Yanı sıra"),
        ("her hangi bir", "herhangi bir"),
        ("YALNIŞ", "YANLIŞ"),
        ("TBMMnin", "TBMM’nin"),
        ("TBMM’ne", "TBMM’ye"),
        ("SGKya", "SGK’ye"),
        ("Ankarada", "Ankara’da"),
        ("demekki", "demek ki"),
        ("kaldıki", "kaldı ki"),
        ("yada", "ya da"),
        ("% 12", "%12"),
        ("5.’inci", "5’inci"),
        ("23.nisan.2024", "23 Nisan 2024"),
    ],
)
def test_verified(before, after):
    found = check_summary(before, {})
    assert len(found) == 1
    f = found[0]
    assert f["after"] == after and f["level"] == "confirmed" and f["verified_at"] and f["basis"]


@pytest.mark.parametrize(
    "before,after",
    [
        ("Bata Karadeniz", "Batı Karadeniz"),
        ("Batı Karadenzi", "Batı Karadeniz"),
        ("norm kadro açığna", "norm kadro açığına"),
        ("iş kasalarına", "iş kazalarına"),
        ("öğretmn", "öğretmen"),
        ("öğretmenn", "öğretmen"),
        ("öğretnen", "öğretmen"),
        ("öğretemn", "öğretmen"),
        ("öğrtmenlere", "öğretmenlere"),
        ("Ankara’da ki", "Ankara’daki"),
        ("ev de", "evde"),
        ("kamu kamu", "kamu"),
    ],
)
def test_possible(before, after):
    [f] = check_summary(before, {})
    assert f["before"] == before and f["after"] == after and f["level"] == "possible"
    assert f["mechanism"] and f["reason"] and f["conditional"]


@pytest.mark.parametrize(
    "value",
    [
        "EBYS ve KKBS sistemlerine ilişkin",
        "tümunvanlar unvanxyz",
        "“herkez” adlı çalışmaya ilişkin",
        "iş kazalarına ve norm kadro açığına ilişkin",
        "ücretlerin de artırılmasına ilişkin",
        "öğretmenlerimizin sorunlarına ilişkin",
        "Ankara’daki okullara ilişkin",
        "yer yer sık sık tekrar tekrar",
        "https://example.org/yanısıra",
        "özeladxyz",
        "Bakanlıkta çalışan personele ilişkin",
    ],
)
def test_no_speculative_rewrites(value):
    assert check_summary(value, {}) == []


def test_ai_cannot_veto_or_duplicate_or_claim_confirmation():
    raw = report()
    raw.summary = "unvan değişikliğine yönelik çalışmaya ilişkin"
    raw.summary_edits = [
        app.SummaryEdit(before=a, after=b, reason="model")
        for a, b in [
            ("unvan", "ünvan"),
            ("unvan", "ün van"),
            ("olmayan", "öneri"),
            ("van", "x"),
            ("çalışmaya", "düzenlemeye"),
            ("çalışmaya", "düzenlemeye"),
        ]
    ]
    original = deepcopy(raw)
    result = app.finalize(raw, [{"ocr": ""}])["review"]["writing"]
    assert raw == original
    a, b = result["suggestions"]
    assert a["level"] == "confirmed" and a["after"] == "ünvan" and "Yapay zekâ" in a["mechanism"]
    assert b["level"] == "possible" and b["rule"] == "model"


def test_context_punctuation_and_offsets():
    value = "23 nisan 2025 tarihinde resmi gazete ,kamu personeli hakkında"
    findings = inspect_summary(value, {})
    assert {"date", "circumflex", "punctuation", "summary_ending"} <= {f["rule"] for f in findings}
    assert {f["level"] for f in findings} == {"confirmed", "possible", "style"}
    assert all(value[f["start"] : f["end"]] == f["before"] for f in findings)
    assert not any(f["level"] == "confirmed" and not f["verified_at"] for f in findings)


def test_safe_independent_edits():
    value = "<script> yanısıra ve yanısıra ilişkin"
    items = [dict(f, summary=value, document="=42") for f in check_summary(value, {})]
    assert "<script>" not in highlighted(value, items)
    assert highlighted(value, items).count("proof-confirmed") == 2
    decisions = {0: None, 1: "yanı sıra"}
    assert revised(value, items, decisions) == "<script> yanısıra ve yanı sıra ilişkin"
    data = approved_csv({3: items}, {3: decisions}).decode("utf-8-sig")
    rows = list(csv.reader(io.StringIO(data), delimiter=";"))
    assert rows[1] == ["'=42", "3", value, revised(value, items, decisions)]
    with pytest.raises(ValueError):
        revised("başka metin", items, decisions)


def test_manual_widget_accept_reject_undo_no_model(monkeypatch):
    with patch("app.analyze", side_effect=AssertionError("Model çağrısı olmamalı")):
        at = setup(monkeypatch)
        original = "  yanısıra ve unvanlarına ilişkin  "
        at.text_area[0].set_value(original).run()
        click(at, "Yazımı denetle")
        assert at.code[0].value == original
        click(at, "Düzelt")
        click(at, "Reddet")
        assert at.text_area[0].value == original
        assert at.code[0].value == "  yanı sıra ve unvanlarına ilişkin  "
        click(at, "Kararı geri al")
        assert at.code[0].value == original


def test_excel_keeps_immutable_report(monkeypatch):
    headers = [*HEADERS[:4], "Özet"]
    rows = [[100, "Çiçek Otlu", "Adalet Bakanı", "", "iş kasalarına ilişkin"]]
    with patch(
        "streamlit.file_uploader", return_value=[Upload(workbook(headers=headers, left=rows, right=rows))]
    ):
        at = setup(monkeypatch)
        click(at, "Girişleri karşılaştır")
        old = deepcopy(at.session_state["entry_result"])
        click(at, "Düzelt")
        assert at.code[0].value == "iş kazalarına ilişkin"
        assert at.session_state["entry_result"] == old
