"""POST /bulk_payments endpoint."""

from typing import Any

from fastapi import APIRouter, Depends

from app.body import read_json

router = APIRouter()


# Temporary (T07): echoes the parsed body. T11 replaces it with the real pipeline.
@router.post("/bulk_payments")
def bulk_payments(data: Any = Depends(read_json)) -> Any:
    return {"received": data}
