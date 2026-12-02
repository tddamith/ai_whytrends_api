"""AI access gateway for MongoDB. Builds the Mongo filter ONLY from allowlisted
fields + scalar values, so callers can never inject operators ($where, $ne, ...).
Read-only (find only), projection allowlist, hard row cap, every call audited."""
import json
import re
from datetime import datetime
from typing import Any, Dict

from fastapi import HTTPException
from app.core.database import AUDIT_LOG, utcnow
from app.modules.ai_gateway.policy import DATASETS
from app.modules.ai_gateway.schemas import QueryRequest, QueryResponse
from app.modules.auth.schemas import Principal

MONGO_OP = {"eq": "$eq", "ne": "$ne", "gt": "$gt", "gte": "$gte", "lt": "$lt", "lte": "$lte", "in": "$in"}
Scalar = (str, int, float, bool, datetime)


def _scalar(v: Any) -> Any:
    # Rejects dicts/lists/None: a dict value like {"$ne": ""} is the classic NoSQL injection.
    if isinstance(v, str):
        try:  # ISO datetimes become real datetimes
            if len(v) >= 10 and v[4] == "-" and v[7] == "-":
                return datetime.fromisoformat(v)
        except ValueError:
            pass
        return v
    if isinstance(v, Scalar):
        return v
    raise HTTPException(422, "Filter value must be a string, number, or boolean")


def _clause(op: str, value: Any) -> Dict[str, Any]:
    if op == "in":
        if not isinstance(value, list) or not 0 < len(value) <= 50:
            raise HTTPException(422, "'in' needs a list of 1-50 values")
        return {"$in": [_scalar(v) for v in value]}
    v = _scalar(value)
    if op == "contains":
        # re.escape neutralises regex metacharacters; length-capped to bound ReDoS-ish cost
        if not isinstance(v, str) or len(v) > 100:
            raise HTTPException(422, "'contains' needs a string up to 100 chars")
        return {"$regex": re.escape(v), "$options": "i"}
    return {MONGO_OP[op]: v}


def _out(v: Any) -> Any:
    return v.isoformat() if isinstance(v, datetime) else v


async def run_query(req: QueryRequest, who: Principal, db) -> QueryResponse:
    policy = DATASETS.get(req.dataset)
    outcome, rows = "denied", []
    try:
        if policy is None or policy.scope not in who.scopes:
            raise HTTPException(403, "Dataset not available")  # same for unknown/forbidden

        cols = req.select or sorted(policy.columns)
        bad = [c for c in cols if c not in policy.columns]
        if bad:
            raise HTTPException(422, f"Columns not allowed: {bad}")

        query: Dict[str, Any] = {}
        for f in req.filters:
            if f.field not in policy.filterable:
                raise HTTPException(422, f"Cannot filter on '{f.field}'")
            key = "_id" if f.field == "id" else f.field
            query.setdefault(key, {}).update(_clause(f.op, f.value))

        projection = {("_id" if c == "id" else c): 1 for c in cols}
        if "id" not in cols:
            projection["_id"] = 0
        cursor = db[policy.collection].find(query, projection, max_time_ms=5000)

        if req.order_by:
            if req.order_by not in policy.sortable:
                raise HTTPException(422, f"Cannot sort by '{req.order_by}'")
            cursor = cursor.sort(req.order_by, -1 if req.descending else 1)
        cursor = cursor.limit(min(req.limit, policy.max_rows))

        for doc in await cursor.to_list(length=policy.max_rows):
            doc = {("id" if k == "_id" else k): _out(v) for k, v in doc.items() if (k == "_id" and "id" in cols) or k in cols}
            if "id" in doc:
                doc["id"] = str(doc["id"])
            rows.append(doc)
        outcome = "ok"
        return QueryResponse(dataset=req.dataset, count=len(rows), rows=rows)
    except HTTPException:
        raise
    except Exception:
        outcome = "error"
        raise HTTPException(500, "Query failed")
    finally:
        await db[AUDIT_LOG].insert_one({
            "key_id": who.key_id, "dataset": req.dataset[:50],
            "request": json.loads(req.model_dump_json()), "row_count": len(rows),
            "outcome": outcome, "created_at": utcnow(),
        })
