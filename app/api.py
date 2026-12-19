"""POST /bulk_payments endpoint."""

from dataclasses import asdict
from typing import Any

from fastapi import APIRouter, Depends

from app.body import read_json
from app.schemas import validate_batch

router = APIRouter()


# Temporary (T07-T08): echoes the validated batch. T11 replaces it with the real pipeline.
@router.post("/bulk_payments")
def bulk_payments(data: Any = Depends(read_json)) -> Any:
    return {"received": asdict(validate_batch(data))}
