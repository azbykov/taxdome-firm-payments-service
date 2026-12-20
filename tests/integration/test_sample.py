"""T19: the sample request shipped in examples/ reproduces the balances table of the task (page 4)."""

import json
from pathlib import Path

from fastapi.testclient import TestClient
from sqlalchemy import Engine

from tests.invariants import take_snapshot

SAMPLE = Path(__file__).resolve().parents[2] / "examples/sample_request.json"
PDF_AFTER = {1: 3_674_875, 2: 170_075, 3: 1_405_050}


def test_sample_request_gives_the_pdf_balances(client: TestClient, clean_db: Engine):
    resp = client.post("/bulk_payments", content=SAMPLE.read_bytes(), headers={"content-type": "application/json"})
    assert resp.status_code == 201
    assert resp.content == b""
    with clean_db.connect() as conn:
        snap = take_snapshot(conn)
    assert snap.balances == PDF_AFTER
    assert sorted((p.payer_firm_id, p.payee_firm_id, p.amount_cents) for p in snap.payments) == [
        (1, 2, 120_075), (1, 3, 580_050), (1, 3, 625_000)
    ]


def test_sample_sent_twice_is_applied_twice(client: TestClient, clean_db: Engine):
    """TC-203: no idempotency; Pinecrest can afford it a second time."""
    for _ in range(2):
        resp = client.post("/bulk_payments", content=SAMPLE.read_bytes(), headers={"content-type": "application/json"})
        assert resp.status_code == 201
    with clean_db.connect() as conn:
        snap = take_snapshot(conn)
    assert snap.balances == {1: 2_349_750, 2: 290_150, 3: 2_610_100}
    assert len(snap.payments) == 6


def test_sample_matches_the_task_text():
    data = json.loads(SAMPLE.read_text())
    assert data["payer_firm_uuid"] == "3f1c9a2e-7b4d-4c1e-9a55-2d8e6f0b7c41"
    assert [p["amount"] for p in data["payments"]] == ["6250", "5800.5", "1200.75"]
