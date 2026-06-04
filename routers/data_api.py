"""
Unified data query API — one router to rule all structured datasets.
"""
from fastapi import APIRouter, Query, Path, HTTPException, Request

from services.data_registry import get_config, QueryEngine
from models.database import SessionLocal

router = APIRouter(prefix="/api/data", tags=["data"])

# Known query params (not treated as filters)
_KNOWN_PARAMS = {"search", "page", "limit", "sort", "order", "schema"}


def _config_or_404(dataset: str):
    """Get config or raise 404. Returns (name, config)."""
    config = get_config(dataset)
    if config is None:
        raise HTTPException(
            status_code=404,
            detail={"error": "dataset_not_found", "dataset": dataset},
        )
    return dataset, config


def _parse_dynamic_filters(query_params) -> tuple:
    """Parse dynamic filter params from query string.

    - `field=value` → exact filter (exact_filters dict)
    - `field:value` → ILIKE fuzzy filter (fuzzy_filters dict)

    Known params (search, page, limit, sort, order, schema) are skipped.
    """
    exact_filters: dict = {}
    fuzzy_filters: dict = {}

    for key, val in query_params.items():
        # Key contains ':' → fuzzy filter (field:value syntax)
        if ":" in key:
            field, _, filter_val = key.partition(":")
            if field and field not in _KNOWN_PARAMS:
                fuzzy_filters[field] = filter_val or ""
            continue

        # Normal key=value → exact filter
        if key in _KNOWN_PARAMS:
            continue
        if val:
            exact_filters[key] = val

    return exact_filters, fuzzy_filters


# ── Endpoints (ordered for correct route matching) ──


@router.get("/{dataset}/_schema")
def get_schema(
    dataset: str = Path(..., description="Dataset name"),
):
    """Return dataset schema for capability discovery."""
    name, config = _config_or_404(dataset)
    db = SessionLocal()
    try:
        total = db.query(config.model).count()
    finally:
        db.close()
    return {
        "dataset": name,
        "label": config.label,
        "total": total,
        "schema": config.to_schema(),
    }


@router.get("/{dataset}/{value}")
def get_item(
    dataset: str = Path(..., description="Dataset name"),
    value: str = Path(..., description="Identifier value (e.g. word)"),
):
    """Get a single item by its identifier field (exact match)."""
    name, config = _config_or_404(dataset)
    engine = QueryEngine(name, config)
    db = SessionLocal()
    try:
        item = engine.get_by_identifier(db, value)
        if item is None:
            raise HTTPException(
                status_code=404,
                detail={
                    "error": "item_not_found",
                    "dataset": name,
                    "identifier": value,
                },
            )
        return item
    finally:
        db.close()


@router.get("/{dataset}")
def list_items(
    request: Request,
    dataset: str = Path(..., description="Dataset name"),
    search: str = Query(None, description="Full-text search across searchable fields"),
    page: int = Query(1, ge=1, description="Page number (1-based)"),
    limit: int = Query(20, ge=1, le=200, description="Items per page (max 200)"),
    sort: str = Query(None, description="Sort field (must be in sortable_fields)"),
    order: str = Query("asc", pattern="^(asc|desc)$", description="Sort direction"),
    schema: bool = Query(True, description="Embed schema in response"),
):
    """Query dataset with search, filters, pagination, and sorting."""
    name, config = _config_or_404(dataset)

    # Parse dynamic filter params from query string
    exact_filters, fuzzy_filters = _parse_dynamic_filters(request.query_params)

    # Limit enforcement
    limit = min(limit, config.max_limit)

    engine = QueryEngine(name, config)
    db = SessionLocal()
    try:
        result = engine.search(
            db,
            search=search,
            page=page,
            limit=limit,
            sort=sort,
            order=order,
            exact_filters=exact_filters if exact_filters else None,
            fuzzy_filters=fuzzy_filters if fuzzy_filters else None,
        )
        if schema:
            result["schema"] = config.to_schema()
        return result
    finally:
        db.close()
