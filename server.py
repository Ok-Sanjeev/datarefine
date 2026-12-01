"""
FastAPI Service & Interactive Web Dashboard for AI Data Cleaner.

Provides:
- Complete REST API for profiling, planning, approval, cleaning, undo/rollback, and evaluation.
- Responsive, modern Web UI displaying distributions, one-click approvals, and side-by-side visual diffs.
"""

import json
import os
import re
import secrets
import shutil
import uuid
import hmac
from datetime import date, datetime
from pathlib import Path
import threading
from contextlib import contextmanager
from typing import Any, Dict, List, Optional, Union

import numpy as np
import pandas as pd
from fastapi import FastAPI, File, HTTPException, Query, Request, Response, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from pydantic import BaseModel, Field

from rate_limiter import enforce_ai_rate_limits, enforce_global_rate_limit, enforce_auth_rate_limit, limiter
from security_utils import (
    SecurityHeadersMiddleware,
    sanitize_secret_strings,
    validate_cors_origins,
)

from actions import execute_action
from ai_privacy import build_ai_safe_profile
from evaluator import evaluate_cleaning
from llm_providers import BaseLLMProvider, get_llm_provider
from planner import (
    apply_local_guardrails,
    build_cleaning_report,
    execute_cleaning_plan,
    generate_validated_plan,
    validate_cleaning_results,
)
from profiler import profile_dataset
from schemas import (
    CleaningAction,
    CleaningPlan,
    ClusterDetectRequest,
    ClusterApplyRequest,
    GRELPreviewRequest,
    GRELApplyRequest,
    FacetComputeRequest,
    ExploreRequest,
    ReconcileRequest,
    ReconcileApplyRequest,
    RecipeApplyRequest,
)
from session import CleaningSession
from openrefine_clustering import detect_clusters, SUPPORTED_CLUSTERING_METHODS
from grel_engine import preview_grel, execute_grel_transform
from facets import (
    compute_text_facet,
    compute_numeric_facet,
    compute_date_facet,
    compute_facet_auto,
    explore_dataset,
    apply_filters,
)
from reconciliation import reconcile_column_candidates, REFERENCE_CATALOGS
from workflow_recipe import WorkflowRecipeManager, _resolve_column_reference


ENVIRONMENT = os.getenv("ENVIRONMENT", "development").lower()
is_production = ENVIRONMENT in ("production", "prod")

app = FastAPI(
    title="DataRefine — AI-Powered Data Preparation & Quality Platform",
    description="Industrial Data Wrangling, Built Natively in Python. Deterministic Data Cleaning, Visual Diffs & Checkpoint Rollback",
    version="2.0.0",
    docs_url=None if is_production else "/docs",
    redoc_url=None if is_production else "/redoc",
    openapi_url=None if is_production else "/openapi.json",
)

# Security Constants & Approved Base Directories
BASE_DIR = Path(__file__).resolve().parent
ALLOWED_DATA_DIRS = [
    (BASE_DIR / "data").resolve(),
    (BASE_DIR / "data" / "uploads").resolve(),
    (BASE_DIR / "data" / "sessions").resolve(),
    (BASE_DIR / "data" / "benchmark").resolve(),
    (BASE_DIR / "data" / "robustness_tests").resolve(),
]

MAX_UPLOAD_SIZE_BYTES = int(os.getenv("MAX_UPLOAD_SIZE_BYTES", str(100 * 1024 * 1024)))  # 100 MB default
MAX_DATASET_ROWS = int(os.getenv("MAX_DATASET_ROWS", "500000"))
MAX_DATASET_COLUMNS = int(os.getenv("MAX_DATASET_COLUMNS", "500"))
SESSION_MAX_AGE_SECONDS = int(os.getenv("SESSION_MAX_AGE_SECONDS", str(4 * 3600)))  # 4 hours
MAX_ACTIVE_SESSIONS = int(os.getenv("MAX_ACTIVE_SESSIONS", "50"))
MAX_CONCURRENT_HEAVY_OPS = int(os.getenv("MAX_CONCURRENT_HEAVY_OPS", "8"))

heavy_ops_semaphore = threading.BoundedSemaphore(MAX_CONCURRENT_HEAVY_OPS)


@contextmanager
def heavy_operation_slot(timeout: float = 10.0):
    """
    Guards CPU- and AI-intensive endpoints from resource exhaustion under concurrent loads.
    Raises HTTP 503 if all concurrency slots are saturated.
    """
    acquired = heavy_ops_semaphore.acquire(timeout=timeout)
    if not acquired:
        raise HTTPException(
            status_code=503,
            detail="Server busy: Heavy computation concurrency limit reached. Please retry shortly.",
        )
    try:
        yield
    finally:
        heavy_ops_semaphore.release()

# Standards-compliant, environment-aware CORS configuration
ENVIRONMENT = os.getenv("ENVIRONMENT", "development").lower()
ALLOWED_ORIGINS, ALLOW_CREDENTIALS = validate_cors_origins(
    origins_str=os.getenv("ALLOWED_ORIGINS"),
    environment=ENVIRONMENT,
)

if ENVIRONMENT in ("production", "prod"):
    # Enforce production SECRET_KEY requirement immediately on startup
    from auth_store import get_secret_key
    get_secret_key()

# 1. Security Response Headers Middleware
app.add_middleware(SecurityHeadersMiddleware)

# 2. CORS Middleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=ALLOW_CREDENTIALS,
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
    allow_headers=["*"],
)


@app.middleware("http")
async def rate_limiting_middleware(request: Request, call_next):
    """Enforce global IP rate limits on all /api/* routes except health check."""
    path = request.url.path
    if path.startswith("/api/") and path != "/api/health":
        enforce_global_rate_limit(request)
    response = await call_next(request)
    return response


@app.middleware("http")
async def guest_session_middleware(request: Request, call_next):
    """Ensure every visitor receives an isolated guest session identifier (H1)."""
    guest_cookie = request.cookies.get("guest_id") or request.headers.get("x-guest-id")
    should_set_cookie = False
    if not guest_cookie:
        request.state.guest_id = f"guest_{secrets.token_hex(12)}"
        should_set_cookie = True
    else:
        clean = re.sub(r"[^\w\-]", "", guest_cookie)[:64]
        request.state.guest_id = clean if clean else f"guest_{secrets.token_hex(12)}"

    response = await call_next(request)
    if should_set_cookie and "guest_id" not in response.headers.get("set-cookie", ""):
        is_prod = ENVIRONMENT in ("production", "prod")
        response.set_cookie(
            key="guest_id",
            value=request.state.guest_id,
            httponly=True,
            secure=is_prod,
            samesite="lax",
            max_age=30 * 86400,
            path="/",
        )
    return response


@app.exception_handler(HTTPException)
async def http_exception_secret_sanitizer(request: Request, exc: HTTPException):
    """Ensure HTTP error messages never expose API keys or internal credential secrets."""
    clean_detail = sanitize_secret_strings(exc.detail) if isinstance(exc.detail, str) else exc.detail
    return JSONResponse(
        status_code=exc.status_code,
        content={"detail": clean_detail},
        headers=exc.headers,
    )

from session_store import (
    PersistentSessionStore,
    conceal_absolute_path,
    get_session_storage_dir,
    get_uploads_storage_dir,
)
from auth_store import (
    AuthStore,
    hash_password,
    verify_password,
    validate_password_strength,
)

# Production Persistent Session Store & User Account Store (Shared WAL Database)
SESSIONS = PersistentSessionStore()
AUTH_STORE = AuthStore(db_path=SESSIONS.db_path)

# Google OAuth Configuration (Optional, activated when environment variables are supplied)
GOOGLE_CLIENT_ID = os.getenv("GOOGLE_CLIENT_ID")
GOOGLE_CLIENT_SECRET = os.getenv("GOOGLE_CLIENT_SECRET")
GOOGLE_REDIRECT_URI = os.getenv("GOOGLE_REDIRECT_URI", "http://localhost:8000/api/auth/google/callback")

# Demo Mode vs Authenticated Multi-Tenant Resource Limits
MAX_DEMO_UPLOAD_SIZE_BYTES = int(os.getenv("MAX_DEMO_UPLOAD_SIZE_BYTES", str(10 * 1024 * 1024)))  # 10 MB
MAX_DEMO_DATASET_ROWS = int(os.getenv("MAX_DEMO_DATASET_ROWS", "10000"))  # 10k rows
DEMO_SESSION_MAX_AGE_SECONDS = int(os.getenv("DEMO_SESSION_MAX_AGE_SECONDS", "3600"))  # 1 hour

STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")
if os.path.exists(STATIC_DIR):
    from fastapi.staticfiles import StaticFiles
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

UPLOAD_DIR = str(get_uploads_storage_dir())
os.makedirs(UPLOAD_DIR, exist_ok=True)
os.makedirs(os.path.join(UPLOAD_DIR, "demo"), exist_ok=True)


def set_auth_cookies(response: Optional[Response], token: str) -> None:
    """Set secure, HttpOnly, SameSite=Lax authentication cookie and double-submit CSRF token."""
    if not response:
        return
    is_prod = os.getenv("ENVIRONMENT", "development").lower() == "production"
    cookie_max_age = int(os.getenv("AUTH_TOKEN_EXPIRE_SECONDS", str(72 * 3600)))
    csrf_token = secrets.token_hex(16)
    response.set_cookie(
        key="auth_token",
        value=token,
        httponly=True,
        secure=is_prod,
        samesite="lax",
        max_age=cookie_max_age,
        path="/",
    )
    response.set_cookie(
        key="csrf_token",
        value=csrf_token,
        httponly=False,
        secure=is_prod,
        samesite="lax",
        max_age=cookie_max_age,
        path="/",
    )


def get_current_user_optional(request: Optional[Request]) -> Optional[Dict[str, Any]]:
    """
    Extract authenticated user profile from Authorization Bearer token or HttpOnly cookie.
    Enforces double-submit CSRF token validation when authenticating via ambient browser cookies.
    """
    if not request:
        return None
    token = None
    auth_header = request.headers.get("authorization") or request.headers.get("Authorization")
    if auth_header and auth_header.startswith("Bearer "):
        token = auth_header[7:].strip()
    elif "auth_token" in request.cookies:
        # Authenticating via ambient browser cookie: protect against CSRF on state-changing methods
        if request.method in ("POST", "PUT", "DELETE", "PATCH"):
            csrf_cookie = request.cookies.get("csrf_token")
            csrf_header = request.headers.get("x-csrf-token") or request.headers.get("X-CSRF-Token")
            if not csrf_cookie or not csrf_header or not hmac.compare_digest(csrf_cookie, csrf_header):
                raise HTTPException(
                    status_code=403,
                    detail="Forbidden: CSRF token missing or invalid for cookie-authenticated request."
                )
        token = request.cookies.get("auth_token")

    if token:
        return AUTH_STORE.validate_auth_token(token)
    return None


def get_current_user(request: Request) -> Dict[str, Any]:
    """Require an authenticated user. Raises HTTP 401 if unauthenticated."""
    user = get_current_user_optional(request)
    if not user:
        raise HTTPException(
            status_code=401,
            detail="Authentication required. Please log in or register to access this resource."
        )
    if user.get("status") != "active":
        raise HTTPException(status_code=403, detail="Account is suspended or inactive.")
    return user


def get_guest_id(request: Optional[Request]) -> str:
    """Extract or generate an isolated anonymous guest session ID (H1)."""
    if not request:
        return "demo"
    guest_header = request.headers.get("x-guest-id") or request.headers.get("X-Guest-ID")
    if guest_header:
        clean = re.sub(r"[^\w\-]", "", guest_header)[:64]
        if clean:
            return clean
    guest_cookie = request.cookies.get("guest_id") or request.cookies.get("guest_session_id")
    if guest_cookie:
        clean = re.sub(r"[^\w\-]", "", guest_cookie)[:64]
        if clean:
            return clean
    if hasattr(request, "state") and getattr(request.state, "guest_id", None):
        return request.state.guest_id
    return "demo"


def resolve_safe_dataset_path(
    client_path: str,
    user_id: Optional[str] = None,
    guest_id: Optional[str] = None,
) -> Path:
    """
    Safely resolve a client-supplied dataset filepath with multi-tenant isolation.
    Enforces strict confinement to approved dataset directories and ensures
    authenticated users and anonymous visitors cannot access other visitors' isolated upload directories.
    """
    if not client_path or not isinstance(client_path, str):
        raise HTTPException(status_code=400, detail="Invalid filepath provided.")

    if "\x00" in client_path:
        raise HTTPException(status_code=400, detail="Path contains invalid characters.")

    raw_path = Path(client_path.strip())
    if not raw_path.is_absolute():
        resolved_path = (BASE_DIR / raw_path).resolve()
        if not resolved_path.exists() and (BASE_DIR / "data" / raw_path).exists():
            resolved_path = (BASE_DIR / "data" / raw_path).resolve()
    else:
        resolved_path = raw_path.resolve()

    # Jail check: must reside inside one of the approved directories
    is_allowed = False
    for allowed_root in ALLOWED_DATA_DIRS:
        try:
            resolved_path.relative_to(allowed_root)
            is_allowed = True
            break
        except ValueError:
            continue

    if not is_allowed:
        raise HTTPException(
            status_code=403,
            detail="Access forbidden: Path traverses outside approved data directories."
        )

    # Multi-tenant isolation: check ownership if inside uploads/
    uploads_root = (BASE_DIR / "data" / "uploads").resolve()
    try:
        rel_upload = resolved_path.relative_to(uploads_root)
        if len(rel_upload.parts) > 1:
            owner_subfolder = rel_upload.parts[0]
            if owner_subfolder != "demo":
                # Authenticated user upload folder
                if not user_id or user_id != owner_subfolder:
                    raise HTTPException(
                        status_code=403,
                        detail="Forbidden: You do not have permission to access another user's uploaded dataset."
                    )
            else:
                # Anonymous visitor subfolder (demo/<guest_id>/...)
                if len(rel_upload.parts) > 2:
                    guest_folder = rel_upload.parts[1]
                    if not guest_id or guest_id != guest_folder:
                        raise HTTPException(
                            status_code=403,
                            detail="Forbidden: You do not have permission to access another visitor's uploaded dataset."
                        )
    except ValueError:
        pass

    if not resolved_path.exists() or not resolved_path.is_file():
        raise HTTPException(status_code=404, detail=f"Dataset file not found: {client_path}")

    if resolved_path.suffix.lower() != ".csv":
        raise HTTPException(status_code=400, detail="Only .csv files are supported.")

    return resolved_path


def sanitize_filename(filename: str) -> str:
    """Sanitize uploaded filename to prevent directory traversal and unsafe characters."""
    base = os.path.basename(filename)
    sanitized = re.sub(r"[^\w\.\-]", "_", base)
    if not sanitized.lower().endswith(".csv"):
        sanitized += ".csv"
    return sanitized


def get_authenticated_session(
    session_id: str,
    request: Optional[Request] = None,
    token: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Validate session existence, check expiration, and verify ownership token or user identity.
    Enforces multi-tenant isolation so authenticated users can only access their own sessions,
    while anonymous demo visitors can access demo sessions with their session token.
    """
    session = SESSIONS.get_session(session_id, touch=True)
    if not session:
        raise HTTPException(
            status_code=404,
            detail="Session not found or expired. Please profile your dataset again."
        )

    owner_id = session.get("owner_id", "anonymous")
    current_user = get_current_user_optional(request)

    # 1. Authenticated User Session Ownership Check
    if owner_id and owner_id.startswith("usr_"):
        if not current_user:
            raise HTTPException(
                status_code=401,
                detail="Unauthorized: Authentication required to access this user session."
            )
        if current_user["id"] != owner_id:
            raise HTTPException(
                status_code=403,
                detail="Forbidden: You do not have permission to access another user's session."
            )
        return session

    # 2. Anonymous / Demo Session Verification
    provided_token = token
    if not provided_token and request:
        provided_token = (
            request.headers.get("x-session-token")
            or request.headers.get("X-Session-Token")
            or request.query_params.get("session_token")
            or request.query_params.get("token")
        )
        if not provided_token:
            auth_header = request.headers.get("authorization") or request.headers.get("Authorization")
            if auth_header and auth_header.startswith("Bearer "):
                candidate = auth_header[7:].strip()
                if SESSIONS.verify_token(session_id, candidate):
                    provided_token = candidate

    if provided_token:
        if not SESSIONS.verify_token(session_id, provided_token):
            raise HTTPException(status_code=403, detail="Forbidden: Invalid session access token.")
    else:
        if os.getenv("REQUIRE_SESSION_TOKEN", "false").lower() in ("true", "1"):
            raise HTTPException(status_code=401, detail="Unauthorized: X-Session-Token header required.")

    return session


def _cleanup_stale_sessions() -> None:
    """Prune expired sessions, isolated checkpoints, and orphaned uploads."""
    SESSIONS.purge_expired_sessions()


# ============================================================
# HELPER FUNCTIONS
# ============================================================

def sanitize_value_for_json(val: Any) -> Any:
    """Ensure numpy scalars, floating NaNs, and timestamps serialize cleanly to JSON."""
    if pd.isna(val) or val is None:
        return None
    if isinstance(val, (np.integer, int)):
        return int(val)
    if isinstance(val, (np.floating, float)):
        return float(val) if not np.isnan(val) else None
    if isinstance(val, (np.bool_, bool)):
        return bool(val)
    if isinstance(val, (pd.Timestamp, datetime)):
        # Preserve actual timestamps when source contains meaningful time information;
        # Date-only values serialize to clean YYYY-MM-DD instead of YYYY-MM-DDT00:00:00
        if getattr(val, "hour", 0) != 0 or getattr(val, "minute", 0) != 0 or getattr(val, "second", 0) != 0 or getattr(val, "microsecond", 0) != 0:
            return val.isoformat()
        return val.strftime("%Y-%m-%d")
    if isinstance(val, date):
        return val.strftime("%Y-%m-%d")
    return str(val) if not isinstance(val, (str, list, dict)) else val


def sanitize_obj_for_json(obj: Any) -> Any:
    """Recursively sanitize dicts, lists, numpy types, and float NaNs for JSON compliance."""
    if isinstance(obj, dict):
        return {
            ("null" if (pd.isna(k) or k is None) else str(k)): sanitize_obj_for_json(v)
            for k, v in obj.items()
        }
    if isinstance(obj, (list, tuple)):
        return [sanitize_obj_for_json(item) for item in obj]
    return sanitize_value_for_json(obj)


def sanitize_dataframe_for_csv_export(df: pd.DataFrame) -> pd.DataFrame:
    """
    Sanitize dataframe cells to prevent CSV formula injection (OWASP CSV Injection, H2).
    Prepends a single quote "'" to string cells starting with =, +, -, @, \t, or \r.
    """
    df_safe = df.copy()
    for col in df_safe.columns:
        if pd.api.types.is_string_dtype(df_safe[col]) or pd.api.types.is_object_dtype(df_safe[col]):
            def sanitize_cell(val):
                if isinstance(val, str) and len(val) > 0:
                    first = val[0]
                    if first in ("=", "@", "\t", "\r"):
                        return "'" + val
                    if first in ("+", "-"):
                        try:
                            float(val.strip())
                            return val
                        except ValueError:
                            return "'" + val
                return val
            df_safe[col] = df_safe[col].apply(sanitize_cell)
    return df_safe


def compute_column_distributions(df: pd.DataFrame) -> Dict[str, Dict[str, Any]]:
    """Compute summary distributions (top categories, numeric stats) for each column."""
    distributions = {}
    for col in df.columns:
        series = df[col]
        total = len(series)
        null_count = int(series.isna().sum())
        null_pct = round((null_count / total * 100), 2) if total > 0 else 0.0
        unique_count = int(series.nunique(dropna=True))

        is_numeric = bool(pd.api.types.is_numeric_dtype(series) and not pd.api.types.is_bool_dtype(series))
        clean_num_series = None
        if is_numeric:
            clean_num_series = series.dropna()
        elif pd.api.types.is_object_dtype(series) or pd.api.types.is_string_dtype(series):
            # L4: Tolerant numeric type inference for numeric columns with isolated non-numeric cells
            non_null = series.dropna()
            if len(non_null) >= 3:
                coerced = pd.to_numeric(non_null, errors="coerce")
                valid_nums = coerced.dropna()
                if len(valid_nums) >= 3 and (len(valid_nums) / len(non_null)) >= 0.70:
                    is_numeric = True
                    clean_num_series = valid_nums

        dist: Dict[str, Any] = {
            "null_count": null_count,
            "null_percentage": null_pct,
            "unique_count": unique_count,
            "is_numeric": is_numeric,
        }

        if is_numeric and clean_num_series is not None and not clean_num_series.empty:
            dist["numeric_stats"] = {
                "min": sanitize_value_for_json(clean_num_series.min()),
                "max": sanitize_value_for_json(clean_num_series.max()),
                "mean": round(float(clean_num_series.mean()), 2),
                "median": sanitize_value_for_json(clean_num_series.median()),
            }

        # Top 5 most frequent values
        top_counts = series.value_counts(dropna=True).head(5)
        dist["top_values"] = [
            {"value": str(val), "count": int(count), "percentage": round((count / total * 100), 1)}
            for val, count in top_counts.items()
        ]
        distributions[col] = dist
    return distributions


def compute_side_by_side_diff(
    df_before: pd.DataFrame,
    df_after: pd.DataFrame,
    max_preview_rows: int = 100,
) -> Dict[str, Any]:
    """Compute cell-level diff and alignment between original and current DataFrame."""
    rows_before = len(df_before)
    rows_after = len(df_after)

    # Build column mapping between df_after and df_before
    # Handles column renaming (e.g. normalize_column_names to snake_case)
    col_map = {}
    cols_before_norm = {
        str(c).lower().strip().replace(" ", "_").replace("-", "_"): c
        for c in df_before.columns
    }
    for idx, col_after in enumerate(df_after.columns):
        norm_key = str(col_after).lower().strip().replace(" ", "_").replace("-", "_")
        if col_after in df_before.columns:
            col_map[col_after] = col_after
        elif norm_key in cols_before_norm:
            col_map[col_after] = cols_before_norm[norm_key]
        elif len(df_after.columns) == len(df_before.columns) and idx < len(df_before.columns):
            col_map[col_after] = df_before.columns[idx]
        else:
            col_map[col_after] = None

    modified_cells_count = 0
    row_diffs = []

    # Check whether we can use index alignment for exact row tracking
    can_use_index = (
        len(df_after) <= len(df_before)
        and df_after.index.isin(df_before.index).all()
        and df_before.index.is_unique
        and df_after.index.is_unique
    )

    preview_limit = min(rows_before, max_preview_rows)
    for idx in range(preview_limit):
        row_has_changes = False
        cells = {}

        if can_use_index:
            row_key = df_before.index[idx]
            row_orig = df_before.loc[row_key]
            is_dropped = row_key not in df_after.index
            row_clean = df_after.loc[row_key] if not is_dropped else None
            row_display_idx = int(row_key) if isinstance(row_key, (int, np.integer)) else idx
        else:
            row_orig = df_before.iloc[idx]
            is_dropped = idx >= rows_after
            row_clean = df_after.iloc[idx] if not is_dropped else None
            row_display_idx = idx

        if not is_dropped and row_clean is not None:
            for col_after in df_after.columns:
                col_before = col_map.get(col_after)
                v_orig = (
                    row_orig[col_before]
                    if (col_before is not None and col_before in row_orig.index)
                    else None
                )
                v_clean = row_clean[col_after]

                orig_null = pd.isna(v_orig) or v_orig is None
                clean_null = pd.isna(v_clean) or v_clean is None

                if orig_null and clean_null:
                    changed = False
                elif orig_null != clean_null:
                    changed = True
                else:
                    try:
                        if isinstance(v_orig, (float, np.floating)) and isinstance(v_clean, (float, np.floating)):
                            changed = not np.isclose(v_orig, v_clean)
                        elif isinstance(v_clean, (datetime, pd.Timestamp, date)) or isinstance(v_orig, (datetime, pd.Timestamp, date)):
                            orig_fmt = sanitize_value_for_json(v_orig)
                            clean_fmt = sanitize_value_for_json(v_clean)
                            changed = orig_fmt != clean_fmt
                        else:
                            changed = str(v_orig).strip() != str(v_clean).strip()
                    except Exception:
                        changed = str(v_orig) != str(v_clean)

                if changed:
                    row_has_changes = True
                    modified_cells_count += 1

                orig_json = sanitize_value_for_json(v_orig)
                clean_json = sanitize_value_for_json(v_clean)

                cells[col_after] = {
                    "original": orig_json,
                    "cleaned": clean_json,
                    "changed": changed,
                    "value": clean_json,
                    "original_value": orig_json,
                    "status": "modified" if changed else "unchanged",
                }
            status = "modified" if row_has_changes else "unchanged"
        else:
            status = "dropped"
            for col_after in df_after.columns:
                col_before = col_map.get(col_after)
                v_orig = (
                    row_orig[col_before]
                    if (col_before is not None and col_before in row_orig.index)
                    else None
                )
                orig_json = sanitize_value_for_json(v_orig)
                cells[col_after] = {
                    "original": orig_json,
                    "cleaned": None,
                    "changed": True,
                    "value": None,
                    "original_value": orig_json,
                    "status": "dropped",
                }

        row_diffs.append({
            "row_index": row_display_idx,
            "status": status,
            "cells": cells,
        })

    # Exact calculation of total modified cells across the ENTIRE dataset (not just preview rows)
    dataset_total_modified_cells = 0
    for col_after, col_before in col_map.items():
        if col_before is not None and col_before in df_before.columns and col_after in df_after.columns:
            s_before = df_before[col_before]
            s_after = df_after[col_after]
            if can_use_index:
                s_before_aligned = s_before.loc[df_after.index]
                s_after_aligned = s_after
            else:
                common_len = min(len(s_before), len(s_after))
                s_before_aligned = s_before.iloc[:common_len].reset_index(drop=True)
                s_after_aligned = s_after.iloc[:common_len].reset_index(drop=True)

            na_both = s_before_aligned.isna() & s_after_aligned.isna()
            if s_before_aligned.dtype == s_after_aligned.dtype and pd.api.types.is_numeric_dtype(s_before_aligned):
                diff = (s_before_aligned != s_after_aligned) & ~na_both
            else:
                diff = (s_before_aligned.astype(str) != s_after_aligned.astype(str)) & ~na_both
            dataset_total_modified_cells += int(diff.sum())

    return {
        "rows_before": rows_before,
        "rows_after": rows_after,
        "rows_delta": rows_after - rows_before,
        "columns_before": list(df_before.columns),
        "columns_after": list(df_after.columns),
        "total_cells_evaluated": rows_before * len(df_after.columns),
        "modified_cells_count": dataset_total_modified_cells,
        "preview_modified_cells_count": modified_cells_count,
        "row_diffs": row_diffs,
    }


# ============================================================
# API MODELS
# ============================================================

class ProfileRequest(BaseModel):
    filepath: Optional[str] = None
    session_id: Optional[str] = None


class PlanRequest(BaseModel):
    session_id: str
    provider: Optional[str] = "gemini"
    model: Optional[str] = None
    api_key: Optional[str] = Field(default=None, repr=False)
    base_url: Optional[str] = None


class CleanRequest(BaseModel):
    session_id: str
    approved_action_ids: List[int]


class AddActionRequest(BaseModel):
    session_id: str
    action: str
    column: Optional[str] = None
    params: Optional[Dict[str, Any]] = {}
    reasoning: Optional[str] = "User-configured operation"


class RemoveActionRequest(BaseModel):
    session_id: str
    action_index: int


class EvaluateRequest(BaseModel):
    session_id: str
    ground_truth_path: Optional[str] = "data/benchmark/ground_truth.csv"


# ============================================================
# AUTHENTICATION & MULTI-TENANT USER ACCOUNT MODELS
# ============================================================

class RegisterRequest(BaseModel):
    email: str
    password: str
    full_name: Optional[str] = None


class LoginRequest(BaseModel):
    email: str
    password: str


class PasswordResetRequest(BaseModel):
    email: str


class PasswordResetConfirmRequest(BaseModel):
    token: str
    new_password: str


class GoogleCallbackRequest(BaseModel):
    code: str
    state: str
    redirect_uri: Optional[str] = None


class GoogleTokenRequest(BaseModel):
    credential: Optional[str] = None
    id_token: Optional[str] = None


class UpdatePreferencesRequest(BaseModel):
    theme: Optional[str] = None
    preferred_provider: Optional[str] = None
    preferred_model: Optional[str] = None
    default_provider: Optional[str] = None
    default_model: Optional[str] = None
    provider: Optional[str] = None
    api_key_provider: Optional[str] = None
    custom_api_key: Optional[str] = None
    clear_api_key: Optional[bool] = False


class ClaimSessionRequest(BaseModel):
    session_id: str
    session_token: Optional[str] = None


# ============================================================
# REST API ENDPOINTS
# ============================================================

# --- Authentication & Account Routes ---

@app.post("/api/auth/register")
def api_register(req: RegisterRequest, request: Request = None, response: Response = None):
    """Register a new user account with Argon2id password hashing."""
    if request:
        enforce_auth_rate_limit(request, category="auth_register")
    try:
        user = AUTH_STORE.register_user(
            email=req.email,
            password=req.password,
            full_name=req.full_name,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    client_ip = limiter.get_client_ip(request) if request else None
    user_agent = request.headers.get("user-agent") if request else None
    token = AUTH_STORE.create_auth_token(user["id"], user_agent=user_agent, ip_address=client_ip)
    set_auth_cookies(response, token)

    return {
        "status": "success",
        "message": "User registered successfully.",
        "user": user,
        "token": token,
        "access_token": token,
        "token_type": "bearer",
    }


@app.post("/api/auth/login")
def api_login(req: LoginRequest, request: Request = None, response: Response = None):
    """Authenticate with email and password and issue a 256-bit Bearer auth token."""
    if request:
        enforce_auth_rate_limit(request, category="auth_login")
    user = AUTH_STORE.authenticate_email_password(req.email, req.password)
    if not user:
        raise HTTPException(status_code=401, detail="Invalid email or password.")

    client_ip = limiter.get_client_ip(request) if request else None
    user_agent = request.headers.get("user-agent") if request else None
    token = AUTH_STORE.create_auth_token(user["id"], user_agent=user_agent, ip_address=client_ip)
    set_auth_cookies(response, token)

    return {
        "status": "success",
        "message": "Login successful.",
        "user": user,
        "token": token,
        "access_token": token,
        "token_type": "bearer",
    }


@app.post("/api/auth/logout")
def api_logout(request: Request, response: Response = None):
    """Revoke active user Bearer token and clear session cookies."""
    auth_header = request.headers.get("authorization") or request.headers.get("Authorization")
    token = None
    if auth_header and auth_header.startswith("Bearer "):
        token = auth_header[7:].strip()
    elif "auth_token" in request.cookies:
        token = request.cookies.get("auth_token")

    if token:
        AUTH_STORE.revoke_auth_token(token)

    if response:
        response.delete_cookie(key="auth_token", path="/")
        response.delete_cookie(key="csrf_token", path="/")
    return {"status": "success", "message": "Logged out successfully."}


@app.post("/api/session/claim")
def api_claim_session(req: ClaimSessionRequest, request: Request):
    """
    Adopt an anonymous guest demo session into the logged-in user account.
    Requires possession of the session token to prevent unauthorized session hijacking.
    """
    user = get_current_user(request)
    success = SESSIONS.reassign_session_owner(
        session_id=req.session_id,
        new_owner_id=user["id"],
        session_token=req.session_token,
    )
    if not success:
        raise HTTPException(
            status_code=403,
            detail="Forbidden: Cannot claim session. It may be owned by another user or the token is invalid."
        )
    return {
        "status": "success",
        "message": "Demo session successfully adopted into your account.",
        "session_id": req.session_id,
        "owner_id": user["id"],
    }


@app.get("/api/auth/me")
def api_auth_me(request: Request):
    """Return current authenticated user profile or anonymous status."""
    auth_header = request.headers.get("authorization") or request.headers.get("Authorization")
    if auth_header and auth_header.startswith("Bearer "):
        user = get_current_user_optional(request)
        if not user:
            raise HTTPException(status_code=401, detail="Invalid, expired, or revoked authentication token.")
        return {"authenticated": True, "user": user, "email": user["email"]}
    user = get_current_user_optional(request)
    if user:
        return {"authenticated": True, "user": user, "email": user["email"]}
    return {"authenticated": False, "user": None, "mode": "demo"}


def dispatch_password_reset_email(to_email: str, token: str) -> bool:
    """
    Send password reset token via SMTP if SMTP_HOST is configured in environment.
    Never invents hardcoded credentials. Safe fallback with logging.
    """
    smtp_host = os.getenv("SMTP_HOST")
    if not smtp_host:
        import logging
        logging.getLogger("uvicorn").info(
            "SMTP not configured (SMTP_HOST is empty). Password reset token generated without email dispatch."
        )
        return False

    smtp_port = int(os.getenv("SMTP_PORT", "587"))
    smtp_user = os.getenv("SMTP_USER")
    smtp_pass = os.getenv("SMTP_PASSWORD")
    smtp_from = os.getenv("SMTP_FROM", "noreply@datarefine.local")
    use_tls = os.getenv("SMTP_TLS", "true").lower() in ("true", "1")

    import smtplib
    from email.mime.text import MIMEText
    from email.mime.multipart import MIMEMultipart

    msg = MIMEMultipart("alternative")
    msg["Subject"] = "DataRefine Password Reset Request"
    msg["From"] = smtp_from
    msg["To"] = to_email

    text_body = f"""Hello,

You requested a password reset for your DataRefine account.
Your password reset token is:

{token}

This single-use token will expire in 1 hour. If you did not request this reset, you can safely ignore this email.

— The DataRefine Team
"""
    msg.attach(MIMEText(text_body, "plain"))

    try:
        with smtplib.SMTP(smtp_host, smtp_port, timeout=10.0) as server:
            if use_tls:
                server.starttls()
            if smtp_user and smtp_pass:
                server.login(smtp_user, smtp_pass)
            server.sendmail(smtp_from, [to_email], msg.as_string())
        return True
    except Exception as e:
        import logging
        logging.getLogger("uvicorn").error(f"Failed to dispatch password reset email via SMTP: {e}")
        return False


@app.post("/api/auth/password-reset/request")
def api_password_reset_request(req: PasswordResetRequest, request: Request = None):
    """Initiate password reset workflow."""
    if request:
        enforce_auth_rate_limit(request, category="auth_password_reset")
    reset_token = AUTH_STORE.create_password_reset_token(req.email)
    if reset_token:
        dispatch_password_reset_email(req.email, reset_token)
    resp: Dict[str, Any] = {
        "status": "success",
        "message": "If an account exists with this email, password reset instructions have been dispatched.",
    }
    if os.getenv("ENVIRONMENT", "development").lower() != "production" and reset_token:
        resp["reset_token"] = reset_token
        resp["dev_reset_token"] = reset_token
    return resp


@app.post("/api/auth/password-reset/confirm")
def api_password_reset_confirm(req: PasswordResetConfirmRequest, request: Request = None):
    """Complete password reset using token and revoke previous tokens."""
    if request:
        enforce_auth_rate_limit(request, category="auth_password_reset")
    try:
        success = AUTH_STORE.reset_password_with_token(req.token, req.new_password)
        if not success:
            raise HTTPException(status_code=400, detail="Invalid, expired, or previously used reset token.")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"status": "success", "message": "Password updated successfully. Please log in with your new password."}


@app.get("/api/auth/google/url")
def api_google_auth_url(redirect_uri: Optional[str] = None):
    """Return Google OAuth 2.0 URL with state parameter or 503 if not configured."""
    if not GOOGLE_CLIENT_ID:
        raise HTTPException(
            status_code=503,
            detail="Google authentication is temporarily unavailable. Missing required server configuration: GOOGLE_CLIENT_ID environment variable.",
        )
    state = AUTH_STORE.create_oauth_state()
    cb_uri = redirect_uri or GOOGLE_REDIRECT_URI
    params = {
        "client_id": GOOGLE_CLIENT_ID,
        "response_type": "code",
        "scope": "openid email profile",
        "redirect_uri": cb_uri,
        "state": state,
        "access_type": "online",
        "prompt": "select_account",
    }
    from urllib.parse import urlencode
    return {
        "configured": True,
        "auth_url": f"https://accounts.google.com/o/oauth2/v2/auth?{urlencode(params)}",
        "client_id": GOOGLE_CLIENT_ID,
        "state": state,
    }


@app.post("/api/auth/google/callback")
def api_google_callback(req: GoogleCallbackRequest, request: Request = None, response: Response = None):
    """Exchange Google OAuth code for tokens, verify ID token, and create/link account."""
    if not GOOGLE_CLIENT_ID or not GOOGLE_CLIENT_SECRET:
        raise HTTPException(status_code=501, detail="Google OAuth is not configured on this server.")

    if not AUTH_STORE.validate_and_consume_oauth_state(req.state):
        raise HTTPException(status_code=400, detail="Invalid or expired OAuth state parameter (potential CSRF).")

    cb_uri = req.redirect_uri or GOOGLE_REDIRECT_URI
    token_url = "https://oauth2.googleapis.com/token"
    token_payload = {
        "client_id": GOOGLE_CLIENT_ID,
        "client_secret": GOOGLE_CLIENT_SECRET,
        "code": req.code,
        "grant_type": "authorization_code",
        "redirect_uri": cb_uri,
    }

    try:
        import requests as py_requests
        resp = py_requests.post(token_url, data=token_payload, timeout=10.0)
        if resp.status_code != 200:
            raise HTTPException(status_code=400, detail=f"Google token exchange failed: {resp.text}")
        token_data = resp.json()
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Google token exchange network failure: {e}")

    id_token_jwt = token_data.get("id_token")
    if not id_token_jwt:
        raise HTTPException(status_code=400, detail="Google did not return an ID token.")

    try:
        from google.oauth2 import id_token as google_id_token
        from google.auth.transport import requests as google_requests
        id_info = google_id_token.verify_oauth2_token(
            id_token_jwt,
            google_requests.Request(),
            audience=GOOGLE_CLIENT_ID,
        )
        if id_info.get("iss") not in ("accounts.google.com", "https://accounts.google.com"):
            raise HTTPException(status_code=400, detail="Invalid ID token issuer.")
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Google ID token validation failed: {e}")

    google_id = id_info.get("sub")
    email = id_info.get("email")
    name = id_info.get("name")
    picture = id_info.get("picture")

    if not google_id or not email:
        raise HTTPException(status_code=400, detail="Missing required identity claims from Google.")

    user = AUTH_STORE.upsert_google_user(
        google_id=google_id,
        email=email,
        full_name=name,
        avatar_url=picture,
    )

    client_ip = limiter.get_client_ip(request) if request else None
    user_agent = request.headers.get("user-agent") if request else None
    auth_token = AUTH_STORE.create_auth_token(user["id"], user_agent=user_agent, ip_address=client_ip)
    set_auth_cookies(response, auth_token)

    return {
        "status": "success",
        "token": auth_token,
        "access_token": auth_token,
        "token_type": "bearer",
        "user": user,
    }


@app.post("/api/auth/google/token")
def api_google_token_login(req: GoogleTokenRequest, request: Request = None, response: Response = None):
    """Authenticate directly using a Google Identity Services (One-Tap) ID token."""
    if not GOOGLE_CLIENT_ID:
        raise HTTPException(status_code=501, detail="Google OAuth is not configured on this server.")

    token_str = req.credential or req.id_token
    if not token_str:
        raise HTTPException(status_code=400, detail="Missing Google ID token credential.")

    try:
        from google.oauth2 import id_token as google_id_token
        from google.auth.transport import requests as google_requests
        id_info = google_id_token.verify_oauth2_token(
            token_str,
            google_requests.Request(),
            audience=GOOGLE_CLIENT_ID,
        )
        if id_info.get("iss") not in ("accounts.google.com", "https://accounts.google.com"):
            raise HTTPException(status_code=400, detail="Invalid ID token issuer.")
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Invalid Google ID token: {e}")

    google_id = id_info.get("sub")
    email = id_info.get("email")
    name = id_info.get("name")
    picture = id_info.get("picture")

    if not google_id or not email:
        raise HTTPException(status_code=400, detail="Incomplete identity claims in Google token.")

    user = AUTH_STORE.upsert_google_user(
        google_id=google_id,
        email=email,
        full_name=name,
        avatar_url=picture,
    )

    client_ip = limiter.get_client_ip(request) if request else None
    user_agent = request.headers.get("user-agent") if request else None
    auth_token = AUTH_STORE.create_auth_token(user["id"], user_agent=user_agent, ip_address=client_ip)
    set_auth_cookies(response, auth_token)

    return {
        "status": "success",
        "token": auth_token,
        "access_token": auth_token,
        "token_type": "bearer",
        "user": user,
    }


@app.get("/api/user/preferences")
def api_get_preferences(request: Request):
    """Get account-level preferences for current authenticated user."""
    user = get_current_user(request)
    prefs = AUTH_STORE.get_user_preferences(user["id"])
    return {"status": "success", "preferences": prefs}


@app.put("/api/user/preferences")
@app.post("/api/user/preferences")
def api_update_preferences(req: UpdatePreferencesRequest, request: Request):
    """Update account-level preferences. Custom API keys are encrypted at rest."""
    user = get_current_user(request)
    updated_prefs = AUTH_STORE.update_user_preferences(
        user["id"],
        req.model_dump(exclude_unset=True),
    )
    return {"status": "success", "preferences": updated_prefs}


@app.get("/api/user/sessions")
def api_get_user_sessions(request: Request):
    """List active cleaning sessions owned by the current authenticated user."""
    user = get_current_user(request)
    sessions = SESSIONS.list_user_sessions(user["id"])
    return {"status": "success", "sessions": sessions}


@app.get("/api/health")
def get_health():
    """Health check endpoint and list of supported LLM providers."""
    return {
        "status": "healthy",
        "service": "DataRefine (AI Data Cleaner)",
        "version": "2.0.0",
        "supported_providers": ["gemini", "openai", "anthropic", "ollama", "mock"],
        "active_sessions": len(SESSIONS),
    }


@app.get("/api/datasets")
def list_datasets(request: Request = None):
    """Discover available CSV datasets with multi-tenant isolation (H1, L3)."""
    current_user = get_current_user_optional(request)
    user_id = current_user["id"] if current_user else None
    guest_id = get_guest_id(request) if not current_user else None

    datasets = []

    # 1. Curated, Safe Public Demonstration Datasets Only (L3)
    # Never expose internal benchmark ground-truth, robustness test files, or server absolute paths
    public_demos = [
        {"name": "Indian Tech Jobs 2026", "file": "data/indian_tech_jobs_2026.csv", "is_benchmark": False},
        {"name": "OTT Viewer Retention", "file": "data/ott_viewer_dropoff_retention_us_v1.0.csv", "is_benchmark": False},
        {"name": "Employee Records (Messy)", "file": "data/Messy_Employee_dataset.csv", "is_benchmark": False},
        {"name": "Benchmark Sample Dataset", "file": "data/benchmark/dirty_sample.csv", "is_benchmark": True},
        {"name": "Test Customers Dataset", "file": "data/test_customers.csv", "is_benchmark": True},
    ]
    for demo in public_demos:
        p = (BASE_DIR / demo["file"]).resolve()
        if p.exists() and p.is_file():
            try:
                size_kb = round(os.path.getsize(p) / 1024, 1)
                datasets.append({
                    "name": demo["name"],
                    "path": demo["file"],
                    "size_kb": size_kb,
                    "is_benchmark": demo["is_benchmark"],
                    "is_public_demo": True,
                })
            except Exception:
                pass

    # 2. Caller-Specific Isolated Uploads Only (H1)
    # Strictly scoped: never returns other users' or other visitors' files
    uploads_dir = Path(BASE_DIR / "data" / "uploads")
    if user_id:
        caller_upload_dir = uploads_dir / user_id
    elif guest_id and guest_id != "demo":
        caller_upload_dir = uploads_dir / "demo" / guest_id
    else:
        caller_upload_dir = None

    if caller_upload_dir and caller_upload_dir.exists() and caller_upload_dir.is_dir():
        for f in os.listdir(caller_upload_dir):
            full_path = caller_upload_dir / f
            if full_path.is_file() and f.endswith(".csv") and not f.startswith("cleaned_"):
                rel_path = str(full_path.relative_to(BASE_DIR)).replace("\\", "/")
                try:
                    size_kb = round(os.path.getsize(full_path) / 1024, 1)
                    datasets.append({
                        "name": f,
                        "path": rel_path,
                        "size_kb": size_kb,
                        "is_benchmark": False,
                        "is_public_demo": False,
                    })
                except Exception:
                    pass

    return {"datasets": sorted(datasets, key=lambda d: (not d.get("is_public_demo", False), d["name"]))}


@app.post("/api/upload")
async def upload_dataset(file: UploadFile = File(...), request: Request = None, response: Response = None):
    """Upload a CSV dataset with strict size, filename, format, and multi-tenant security validation (H1)."""
    if not file.filename or not file.filename.lower().endswith(".csv"):
        raise HTTPException(status_code=400, detail="Only CSV files (.csv) are supported.")

    current_user = get_current_user_optional(request)
    guest_id = get_guest_id(request) if not current_user else None
    max_upload_size = MAX_UPLOAD_SIZE_BYTES if current_user else MAX_DEMO_UPLOAD_SIZE_BYTES

    if current_user:
        user_subfolder = current_user["id"]
        target_dir = Path(UPLOAD_DIR) / user_subfolder
    else:
        user_subfolder = f"demo/{guest_id}"
        target_dir = Path(UPLOAD_DIR) / "demo" / guest_id
        if response:
            is_prod = ENVIRONMENT in ("production", "prod")
            response.set_cookie(
                key="guest_id",
                value=guest_id,
                httponly=True,
                secure=is_prod,
                samesite="lax",
                max_age=30 * 86400,
                path="/",
            )

    target_dir.mkdir(parents=True, exist_ok=True)

    safe_name = sanitize_filename(file.filename)
    file_id = secrets.token_hex(6)
    dest_filename = f"{file_id}_{safe_name}"
    dest_path = (target_dir / dest_filename).resolve()

    bytes_read = 0
    chunk_size = 1024 * 1024  # 1 MB chunk
    try:
        with open(dest_path, "wb") as buffer:
            while True:
                chunk = await file.read(chunk_size)
                if not chunk:
                    break
                bytes_read += len(chunk)
                if bytes_read > max_upload_size:
                    buffer.close()
                    if dest_path.exists():
                        dest_path.unlink()
                    limit_mb = max_upload_size // (1024 * 1024)
                    user_hint = "" if current_user else " (demo mode limit). Sign in for higher upload limits."
                    raise HTTPException(
                        status_code=413,
                        detail=f"Uploaded file exceeds maximum allowed size ({limit_mb}MB){user_hint}."
                    )
                buffer.write(chunk)
    except HTTPException:
        raise
    except Exception as e:
        if dest_path.exists():
            dest_path.unlink()
        raise HTTPException(status_code=500, detail=f"Failed to save upload: {e}")

    # Validate that it is parseable as CSV
    try:
        sample_df = pd.read_csv(dest_path, nrows=5)
        if sample_df.empty and sample_df.columns.empty:
            dest_path.unlink()
            raise HTTPException(status_code=400, detail="Uploaded CSV file is empty.")
    except HTTPException:
        raise
    except Exception as err:
        if dest_path.exists():
            dest_path.unlink()
        raise HTTPException(status_code=400, detail=f"Invalid or corrupted CSV format: {err}")

    rel_path = str(dest_path.relative_to(BASE_DIR)).replace("\\", "/")
    return {
        "message": "Upload successful",
        "filepath": rel_path,
        "filename": safe_name,
        "size_bytes": bytes_read,
        "owner_id": user_subfolder,
        "guest_id": guest_id,
    }


@app.post("/api/profile")
def api_profile(req: ProfileRequest, request: Request = None):
    """Profile a dataset, compute distributions, and initialize session state."""
    filepath_str = req.filepath
    if not filepath_str and req.session_id and req.session_id in SESSIONS:
        filepath_str = SESSIONS[req.session_id]["filepath"]

    if not filepath_str:
        raise HTTPException(status_code=400, detail="Filepath or active session_id is required.")

    current_user = get_current_user_optional(request)
    user_id = current_user["id"] if current_user else None
    guest_id = get_guest_id(request) if not current_user else None

    # Validate and securely resolve path within approved dataset directories
    safe_path = resolve_safe_dataset_path(filepath_str, user_id=user_id, guest_id=guest_id)

    with heavy_operation_slot():
        try:
            df, profile = profile_dataset(str(safe_path))
        except Exception as err:
            raise HTTPException(status_code=400, detail=f"Profiling failed: {err}")

    # Enforce row and column safety limits
    is_uploaded_file = "uploads" in safe_path.parts
    max_rows = MAX_DATASET_ROWS if (current_user or not is_uploaded_file) else MAX_DEMO_DATASET_ROWS
    if len(df) > max_rows:
        limit_desc = f"{max_rows:,}"
        user_hint = "" if current_user else " in demo mode. Sign in for higher capacity."
        raise HTTPException(
            status_code=400,
            detail=f"Dataset has {len(df):,} rows, exceeding maximum supported limit of {limit_desc} rows{user_hint}."
        )
    if len(df.columns) > MAX_DATASET_COLUMNS:
        raise HTTPException(
            status_code=400,
            detail=f"Dataset has {len(df.columns)} columns, exceeding maximum supported limit of {MAX_DATASET_COLUMNS} columns."
        )

    _cleanup_stale_sessions()

    session_id = req.session_id or str(uuid.uuid4())
    session_token = secrets.token_hex(32)
    run_id = datetime.now().strftime("run_%Y%m%d_%H%M%S")
    run_dir = os.path.join("runs", run_id)
    os.makedirs(run_dir, exist_ok=True)

    cleaning_session = CleaningSession(df.copy(deep=True), session_name=safe_path.stem)
    distributions = compute_column_distributions(df)

    owner_id = current_user["id"] if current_user else "anonymous"
    session_max_age = (
        int(os.getenv("SESSION_MAX_AGE_SECONDS", "86400"))
        if current_user
        else DEMO_SESSION_MAX_AGE_SECONDS
    )

    # Save to persistent session store
    SESSIONS.create_session(
        session_id=session_id,
        df=df,
        filepath=str(safe_path),
        profile=profile,
        cleaning_session=cleaning_session,
        session_token=session_token,
        owner_id=owner_id,
        run_id=run_id,
        run_dir=run_dir,
        max_age_seconds=session_max_age,
    )

    # Format column preview list
    col_profiles = profile.get("column_profiles", {})
    columns_summary = []
    for col in df.columns:
        p = col_profiles.get(col, {})
        d = distributions.get(col, {})
        columns_summary.append({
            "name": col,
            "dtype": str(df[col].dtype),
            "semantic_type": p.get("semantic_type", "unspecified"),
            "semantic_hints": p.get("semantic_hints", []),
            "missing_count": d.get("null_count", 0),
            "missing_pct": d.get("null_percentage", 0.0),
            "unique_count": d.get("unique_count", 0),
            "is_constant": p.get("constant_column", False),
            "is_empty": p.get("empty_column", False),
            "top_values": d.get("top_values", []),
            "numeric_stats": d.get("numeric_stats", None),
        })

    # Prepare preview rows (clean serialization)
    preview_df = df.head(10).fillna("")
    preview_records = []
    for _, row in preview_df.iterrows():
        preview_records.append({col: sanitize_value_for_json(val) for col, val in row.items()})

    total_missing = sum(d.get("null_count", 0) for d in distributions.values())
    total_cells = len(df) * len(df.columns)
    missing_pct = round((total_missing / total_cells * 100), 2) if total_cells > 0 else 0.0

    return {
        "session_id": session_id,
        "session_token": session_token,
        "filepath": conceal_absolute_path(safe_path),
        "dataset_name": safe_path.name,
        "summary": {
            "rows": len(df),
            "columns": len(df.columns),
            "duplicate_rows": profile.get("duplicate_rows", 0),
            "total_missing_cells": total_missing,
            "missing_cells_percentage": missing_pct,
            "delimiter": profile.get("delimiter", ","),
            "encoding": profile.get("encoding", "utf-8"),
        },
        "columns": columns_summary,
        "preview_rows": preview_records,
        "profile": sanitize_obj_for_json(profile),
        "quality_categories_summary": sanitize_obj_for_json(profile.get("quality_categories_summary", {})),
    }


@app.get("/api/actions/registry")
def api_actions_registry():
    """Return the complete metadata and categories of all supported deterministic cleaning actions."""
    from actions import ACTION_METADATA
    return {
        "total_actions": len(ACTION_METADATA),
        "actions": ACTION_METADATA,
    }


@app.post("/api/plan")
def api_plan(req: PlanRequest, request: Request = None):
    """Generate a privacy-safe cleaning plan using the requested LLM provider."""
    req_provider = (req.provider or "gemini").lower()

    # 1. Validate provider and model compatibility
    from llm_providers import validate_provider_model_compatibility, validate_api_key_format_for_provider
    try:
        resolved_model = validate_provider_model_compatibility(req_provider, req.model)
    except ValueError as val_err:
        raise HTTPException(status_code=400, detail=str(val_err))

    # 2. Retrieve user preference key if not explicitly provided in the request (provider-isolated)
    current_user = get_current_user_optional(request)
    api_key_to_use = req.api_key
    if not api_key_to_use and current_user:
        saved_key = AUTH_STORE.get_decrypted_user_api_key(current_user["id"], provider=req_provider)
        if saved_key:
            api_key_to_use = saved_key

    # 3. Validate API key format against the target provider
    if api_key_to_use:
        try:
            validate_api_key_format_for_provider(req_provider, api_key_to_use)
        except ValueError as k_err:
            raise HTTPException(status_code=400, detail=str(k_err))

    # 4. Check for missing required credentials per provider
    if req_provider == "anthropic" and not api_key_to_use and not os.getenv("ANTHROPIC_API_KEY"):
        raise HTTPException(
            status_code=401,
            detail="Anthropic Claude requires a personal API key. Please configure your personal API key in Engine Settings.",
        )
    if req_provider in {"openai", "groq", "vllm"} and not api_key_to_use and not (os.getenv("OPENAI_API_KEY") or os.getenv("GROQ_API_KEY")):
        raise HTTPException(
            status_code=401,
            detail="OpenAI requires a personal API key. Please configure your personal API key in Engine Settings.",
        )
    if req_provider == "gemini" and not api_key_to_use and not os.getenv("GEMINI_API_KEY"):
        raise HTTPException(
            status_code=401,
            detail="Gemini API key is not configured on the server. Please provide a personal Gemini API key.",
        )

    # 5. Enforce AI rate limiting and server key protection policy
    has_custom_key = bool(api_key_to_use and api_key_to_use.strip())
    if request is not None:
        enforce_ai_rate_limits(request=request, has_custom_key=has_custom_key)

    session = get_authenticated_session(req.session_id, request)
    profile = session["profile"]
    df = session["df_original"]

    ai_safe_profile, token_to_column = build_ai_safe_profile(profile)
    from planner import build_planner_prompt
    prompt = build_planner_prompt(ai_safe_profile)

    try:
        provider = get_llm_provider(
            provider_name=req_provider,
            model_name=resolved_model,
            api_key=api_key_to_use,
            base_url=req.base_url,
        )
        plan, response_text = generate_validated_plan(
            provider=provider,
            initial_prompt=prompt,
            token_to_column=token_to_column,
            max_retries=2,
        )
    except HTTPException:
        raise
    except Exception as err:
        err_msg = str(err)
        # Handle Quota / ResourceExhausted errors safely
        if "429" in err_msg or "RESOURCE_EXHAUSTED" in err_msg or "quota" in err_msg.lower():
            raise HTTPException(
                status_code=429,
                detail="Gemini API quota exceeded. The server or configured API key has reached its quota limit. Please provide a personal API key in Settings or wait before retrying.",
            )
        # Handle authentication / invalid key errors safely
        if any(sig in err_msg for sig in ["400", "401", "403", "API_KEY_INVALID", "INVALID_ARGUMENT", "PERMISSION_DENIED"]) and ("key" in err_msg.lower() or "auth" in err_msg.lower() or "credential" in err_msg.lower()):
            if "API_KEY_INVALID" in err_msg:
                raise HTTPException(
                    status_code=401,
                    detail=f"Authentication or key error ({req.provider}): Google rejected the configured API key (API_KEY_INVALID). Check GEMINI_API_KEY in server environment variables or enter a valid key in Engine Settings.",
                )
            clean_detail = sanitize_secret_strings(err_msg)
            raise HTTPException(
                status_code=401,
                detail=f"Authentication or key error ({req.provider}): {clean_detail}",
            )
        clean_detail = sanitize_secret_strings(err_msg)
        raise HTTPException(status_code=500, detail=f"Planning failed ({req.provider}): {clean_detail}")

    # Apply guardrails
    plan = apply_local_guardrails(plan, df, profile)
    session["plan"] = plan
    SESSIONS.sync_session_to_disk(req.session_id)

    actions_list = []
    for idx, action in enumerate(plan.actions):
        is_red = getattr(action, "risk_level", "yellow") == "red"
        actions_list.append({
            "id": idx,
            "action": action.action,
            "column": action.column,
            "params": action.params,
            "reasoning": action.reasoning,
            "risk_level": getattr(action, "risk_level", "yellow"),
            "risk_label": getattr(action, "risk_label", "Needs Review"),
            "warning": getattr(action, "warning", None),
            "expected_impact": getattr(action, "expected_impact", None),
            "approved": not is_red,  # RED actions are unchecked by default
        })

    return {
        "session_id": req.session_id,
        "provider": provider.provider_name,
        "model": provider.model_name,
        "summary": plan.summary,
        "actions": actions_list,
    }


@app.post("/api/plan/add_action")
def api_plan_add_action(req: AddActionRequest, request: Request = None):
    """Manually add a custom cleaning operation to the current session plan."""
    session = get_authenticated_session(req.session_id, request)
    if not session.get("plan"):
        session["plan"] = CleaningPlan(summary="User-configured plan", actions=[])

    plan = session["plan"]

    try:
        from schemas import CleaningAction
        act_dict = {
            "action": req.action,
            "column": req.column,
            "params": req.params or {},
            "reasoning": req.reasoning or "User-configured operation",
        }
        action_obj = CleaningAction(**act_dict)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Invalid action parameters: {e}")

    from planner import assign_action_risk
    assign_action_risk(action_obj, session.get("profile", {}), session.get("df_original"))
    plan.actions.append(action_obj)
    SESSIONS.sync_session_to_disk(req.session_id)

    actions_list = []
    for idx, act in enumerate(plan.actions):
        is_red = getattr(act, "risk_level", "yellow") == "red"
        actions_list.append({
            "id": idx,
            "action": act.action,
            "column": act.column,
            "params": act.params,
            "reasoning": act.reasoning,
            "risk_level": getattr(act, "risk_level", "yellow"),
            "risk_label": getattr(act, "risk_label", "Needs Review"),
            "warning": getattr(act, "warning", None),
            "expected_impact": getattr(act, "expected_impact", None),
            "approved": not is_red,
        })

    return {
        "status": "success",
        "summary": plan.summary,
        "actions": actions_list,
    }


@app.post("/api/plan/remove_action")
def api_plan_remove_action(req: RemoveActionRequest, request: Request = None):
    """Remove an operation from the plan by index."""
    session = get_authenticated_session(req.session_id, request)
    plan = session.get("plan")
    if not plan or req.action_index < 0 or req.action_index >= len(plan.actions):
        raise HTTPException(status_code=400, detail="Invalid action index.")

    plan.actions.pop(req.action_index)
    SESSIONS.sync_session_to_disk(req.session_id)

    actions_list = []
    for idx, act in enumerate(plan.actions):
        is_red = getattr(act, "risk_level", "yellow") == "red"
        actions_list.append({
            "id": idx,
            "action": act.action,
            "column": act.column,
            "params": act.params,
            "reasoning": act.reasoning,
            "risk_level": getattr(act, "risk_level", "yellow"),
            "risk_label": getattr(act, "risk_label", "Needs Review"),
            "warning": getattr(act, "warning", None),
            "expected_impact": getattr(act, "expected_impact", None),
            "approved": not is_red,
        })

    return {
        "status": "success",
        "summary": plan.summary,
        "actions": actions_list,
    }


@app.post("/api/clean")
def api_clean(req: CleanRequest, request: Request = None):
    """Execute user-approved cleaning actions and return visual diff."""
    session = get_authenticated_session(req.session_id, request)
    plan = session.get("plan")
    if not plan:
        from schemas import CleaningPlan
        plan = CleaningPlan(summary="Direct dataset review", actions=[])
        session["plan"] = plan

    df_original = session["df_original"]
    cleaning_session = CleaningSession(df_original)

    # Filter actions to approved only
    approved_set = set(req.approved_action_ids)
    selected_actions = [
        act for idx, act in enumerate(plan.actions)
        if idx in approved_set
    ]

    with heavy_operation_slot():
        df_cleaned, executed_actions = execute_cleaning_plan(
            df=df_original.copy(deep=True),
            actions=selected_actions,
            session=cleaning_session,
        )

    session["df_current"] = df_cleaned
    session["cleaning_session"] = cleaning_session
    session["executed_actions"] = executed_actions

    # Compute validation & audit report
    df_before = df_original
    original_missing = df_before.isna().sum().to_dict()
    cleaned_missing = df_cleaned.isna().sum().to_dict()

    validation = validate_cleaning_results(
        df_before=df_before,
        df=df_cleaned,
        executed_actions=executed_actions,
        original_missing=original_missing,
        cleaned_missing=cleaned_missing,
        session_history=cleaning_session.get_history(),
    )

    report = build_cleaning_report(
        run_id=session["run_id"],
        input_file=session["filepath"],
        summary=plan.summary,
        executed_actions=executed_actions,
        validation=validation,
        df_before=df_before,
        df_cleaned=df_cleaned,
        profile=session["profile"],
        original_missing=original_missing,
        cleaned_missing=cleaned_missing,
        session_history=cleaning_session.get_history(),
    )
    session["report"] = report

    # Save cleaned file & report to disk (neutralizing formula injection on export, H2)
    cleaned_csv_path = os.path.join(session["run_dir"], "cleaned_data.csv")
    df_export = sanitize_dataframe_for_csv_export(df_cleaned)
    df_export.to_csv(cleaned_csv_path, index=False)
    session["cleaned_csv_path"] = cleaned_csv_path

    report_json_path = os.path.join(session["run_dir"], "cleaning_report.json")
    with open(report_json_path, "w", encoding="utf-8") as f:
        json.dump(report, f, indent=2)

    SESSIONS.sync_session_to_disk(req.session_id)
    diff_data = compute_side_by_side_diff(df_before, df_cleaned)

    # Derive accurate execution analytics
    actions_proposed = len(plan.actions) if hasattr(plan, "actions") else 0
    actions_approved = len(req.approved_action_ids)
    actions_attempted = len(selected_actions)
    actions_applied = sum(1 for a in executed_actions if a.get("status") == "success")
    actions_failed = sum(1 for a in executed_actions if a.get("status") == "failed")
    actions_skipped = max(0, actions_proposed - actions_approved)
    cells_modified = diff_data["modified_cells_count"]
    rows_delta = diff_data["rows_delta"]
    cols_removed_count = max(0, len(diff_data["columns_before"]) - len(diff_data["columns_after"]))

    if actions_attempted == 0:
        execution_status = "no_operations_selected"
        status_label = "No Operations Selected"
        status_desc = "No cleaning operations were selected. Dataset remains in original state."
    elif actions_failed > 0 and actions_applied == 0:
        execution_status = "failed"
        status_label = "Execution Failed"
        status_desc = f"{actions_failed} operation(s) failed during execution."
    elif actions_failed > 0 and actions_applied > 0:
        execution_status = "partially_completed"
        status_label = "Partially Completed"
        status_desc = f"{actions_applied} operation(s) applied, {actions_failed} failed."
    elif actions_applied > 0 and cells_modified == 0 and rows_delta == 0 and cols_removed_count == 0:
        execution_status = "completed_no_changes"
        status_label = "Completed (No Changes Needed)"
        status_desc = f"{actions_applied} operation(s) evaluated; data already conforms to criteria with 0 cell modifications."
    else:
        execution_status = "verified_completed"
        status_label = "Verified Completed"
        status_desc = f"{actions_applied} vectorized transformation(s) applied with step-by-step checkpoint isolation."

    return {
        "session_id": req.session_id,
        "run_id": session["run_id"],
        "execution_status": execution_status,
        "execution_status_label": status_label,
        "execution_status_desc": status_desc,
        "actions_applied": actions_applied,
        "actions_attempted": actions_attempted,
        "actions_failed": actions_failed,
        "actions_skipped": actions_skipped,
        "cells_modified": cells_modified,
        "operations_summary": {
            "proposed": actions_proposed,
            "approved": actions_approved,
            "attempted": actions_attempted,
            "applied": actions_applied,
            "failed": actions_failed,
            "skipped": actions_skipped,
            "cells_modified": cells_modified,
        },
        "diff_summary": {
            "rows_before": diff_data["rows_before"],
            "rows_after": diff_data["rows_after"],
            "rows_delta": diff_data["rows_delta"],
            "rows_retained": diff_data["rows_after"],
            "rows_retained_pct": round((diff_data["rows_after"] / max(1, diff_data["rows_before"])) * 100, 1),
            "modified_cells_count": diff_data["modified_cells_count"],
            "total_missing_before": sum(original_missing.values()),
            "total_missing_after": sum(cleaned_missing.values()),
            "missing_resolved": max(0, sum(original_missing.values()) - sum(cleaned_missing.values())),
            "duplicates_removed": max(0, int(df_before.duplicated().sum() - df_cleaned.duplicated().sum())),
            "columns_removed": [c for c in diff_data["columns_before"] if c not in diff_data["columns_after"]],
            "columns_removed_count": cols_removed_count,
            "actions_executed": actions_applied,
            "actions_applied": actions_applied,
            "actions_failed": actions_failed,
            "actions_skipped": actions_skipped,
            "actions_proposed": actions_proposed,
            "actions_approved": actions_approved,
        },
        "diff_table": diff_data["row_diffs"],
        "columns": diff_data["columns_after"],
        "current_step": cleaning_session.current_step,
        "can_undo": cleaning_session.can_undo(),
        "can_redo": cleaning_session.can_redo(),
        "checkpoints": cleaning_session.get_history(),
        "unresolved_issues": report.get("unresolved_issues", []),
        "validation": validation,
    }


@app.post("/api/session/undo")
@app.post("/api/undo")
def api_session_undo(req: Dict[str, Any], request: Request = None):
    """Undo the last cleaning action step in the active session."""
    session_id = req.get("session_id")
    if not session_id:
        raise HTTPException(status_code=400, detail="session_id is required.")
    session = get_authenticated_session(session_id, request)

    sess = session["cleaning_session"]
    result = sess.undo()
    df_current = sess.get_current_df()
    session["df_current"] = df_current
    SESSIONS.sync_session_to_disk(session_id)

    diff_data = compute_side_by_side_diff(session["df_original"], df_current)
    return {
        "status": result["status"],
        "message": result["message"],
        "current_step": sess.current_step,
        "can_undo": sess.can_undo(),
        "can_redo": sess.can_redo(),
        "checkpoints": sess.get_history(),
        "diff_summary": {
            "rows_before": diff_data["rows_before"],
            "rows_after": diff_data["rows_after"],
            "rows_delta": diff_data["rows_delta"],
            "rows_retained": diff_data["rows_after"],
            "rows_retained_pct": round((diff_data["rows_after"] / max(1, diff_data["rows_before"])) * 100, 1),
            "modified_cells_count": diff_data["modified_cells_count"],
            "total_missing_before": int(session["df_original"].isna().sum().sum()),
            "total_missing_after": int(df_current.isna().sum().sum()),
            "missing_resolved": max(0, int(session["df_original"].isna().sum().sum()) - int(df_current.isna().sum().sum())),
            "duplicates_removed": max(0, int(session["df_original"].duplicated().sum() - df_current.duplicated().sum())),
            "columns_removed": [c for c in diff_data["columns_before"] if c not in diff_data["columns_after"]],
            "columns_removed_count": max(0, len(diff_data["columns_before"]) - len(diff_data["columns_after"])),
        },
        "diff_table": diff_data["row_diffs"],
        "columns": diff_data["columns_after"],
    }


@app.post("/api/session/redo")
@app.post("/api/redo")
def api_session_redo(req: Dict[str, Any], request: Request = None):
    """Redo an undone step."""
    session_id = req.get("session_id")
    if not session_id:
        raise HTTPException(status_code=400, detail="session_id is required.")
    session = get_authenticated_session(session_id, request)

    sess = session["cleaning_session"]
    result = sess.redo()
    df_current = sess.get_current_df()
    session["df_current"] = df_current
    SESSIONS.sync_session_to_disk(session_id)

    diff_data = compute_side_by_side_diff(session["df_original"], df_current)
    return {
        "status": result["status"],
        "message": result["message"],
        "current_step": sess.current_step,
        "can_undo": sess.can_undo(),
        "can_redo": sess.can_redo(),
        "checkpoints": sess.get_history(),
        "diff_summary": {
            "rows_before": diff_data["rows_before"],
            "rows_after": diff_data["rows_after"],
            "rows_delta": diff_data["rows_delta"],
            "rows_retained": diff_data["rows_after"],
            "rows_retained_pct": round((diff_data["rows_after"] / max(1, diff_data["rows_before"])) * 100, 1),
            "modified_cells_count": diff_data["modified_cells_count"],
            "total_missing_before": int(session["df_original"].isna().sum().sum()),
            "total_missing_after": int(df_current.isna().sum().sum()),
            "missing_resolved": max(0, int(session["df_original"].isna().sum().sum()) - int(df_current.isna().sum().sum())),
            "duplicates_removed": max(0, int(session["df_original"].duplicated().sum() - df_current.duplicated().sum())),
            "columns_removed": [c for c in diff_data["columns_before"] if c not in diff_data["columns_after"]],
            "columns_removed_count": max(0, len(diff_data["columns_before"]) - len(diff_data["columns_after"])),
        },
        "diff_table": diff_data["row_diffs"],
        "columns": diff_data["columns_after"],
    }


@app.post("/api/session/rollback")
@app.post("/api/session/rollback_all")
@app.post("/api/rollback")
def api_session_rollback(req: Dict[str, Any], request: Request = None):
    """Rollback all changes to Step 0 (original data state) or target checkpoint step."""
    session_id = req.get("session_id")
    if not session_id:
        raise HTTPException(status_code=400, detail="session_id is required.")
    session = get_authenticated_session(session_id, request)

    sess = session["cleaning_session"]
    target_step = req.get("target_step")
    if target_step is not None:
        result = sess.rollback_to(int(target_step))
    else:
        result = sess.rollback_all()
    df_current = sess.get_current_df()
    session["df_current"] = df_current
    SESSIONS.sync_session_to_disk(session_id)

    diff_data = compute_side_by_side_diff(session["df_original"], df_current)
    return {
        "status": result["status"],
        "message": result["message"],
        "current_step": sess.current_step,
        "can_undo": sess.can_undo(),
        "can_redo": sess.can_redo(),
        "checkpoints": sess.get_history(),
        "diff_summary": {
            "rows_before": diff_data["rows_before"],
            "rows_after": diff_data["rows_after"],
            "rows_delta": diff_data["rows_delta"],
            "rows_retained": diff_data["rows_after"],
            "rows_retained_pct": round((diff_data["rows_after"] / max(1, diff_data["rows_before"])) * 100, 1),
            "modified_cells_count": diff_data["modified_cells_count"],
            "total_missing_before": int(session["df_original"].isna().sum().sum()),
            "total_missing_after": int(df_current.isna().sum().sum()),
            "missing_resolved": max(0, int(session["df_original"].isna().sum().sum()) - int(df_current.isna().sum().sum())),
            "duplicates_removed": max(0, int(session["df_original"].duplicated().sum() - df_current.duplicated().sum())),
            "columns_removed": [c for c in diff_data["columns_before"] if c not in diff_data["columns_after"]],
            "columns_removed_count": max(0, len(diff_data["columns_before"]) - len(diff_data["columns_after"])),
        },
        "diff_table": diff_data["row_diffs"],
        "columns": diff_data["columns_after"],
    }


@app.post("/api/evaluate")
def api_evaluate(req: EvaluateRequest, request: Request = None):
    """Run quality evaluation against a ground truth benchmark CSV."""
    session = get_authenticated_session(req.session_id, request)
    gt_path = req.ground_truth_path or "data/benchmark/ground_truth.csv"
    if not os.path.exists(gt_path):
        raise HTTPException(status_code=404, detail=f"Ground truth CSV not found: {gt_path}")

    df_dirty = session["df_original"]
    df_cleaned = session["df_current"]
    try:
        df_truth = pd.read_csv(gt_path)
        with heavy_operation_slot():
            eval_results = evaluate_cleaning(df_dirty=df_dirty, df_cleaned=df_cleaned, df_ground_truth=df_truth)
    except Exception as err:
        raise HTTPException(status_code=400, detail=f"Evaluation failed: {err}")

    session["evaluation"] = eval_results
    return eval_results


@app.get("/api/download/cleaned")
def download_cleaned(session_id: str = Query(...), token: Optional[str] = Query(None), request: Request = None):
    """Download cleaned CSV dataset with authenticated headers and no-store caching (H2 formula sanitized)."""
    session = get_authenticated_session(session_id, request, token=token)
    df = session["df_current"]

    temp_path = os.path.join(session["run_dir"], "cleaned_download.csv")
    df_export = sanitize_dataframe_for_csv_export(df)
    df_export.to_csv(temp_path, index=False)
    headers = {
        "Cache-Control": "no-store, no-cache, must-revalidate, private",
        "Pragma": "no-cache",
    }
    return FileResponse(
        temp_path,
        media_type="text/csv",
        filename=f"cleaned_{os.path.basename(session['filepath'])}",
        headers=headers,
    )


@app.get("/api/download/report")
def download_report(session_id: str = Query(...), token: Optional[str] = Query(None), request: Request = None):
    """Download audit report JSON with authenticated headers and no-store caching."""
    session = get_authenticated_session(session_id, request, token=token)
    report = session.get("report")
    if not report:
        raise HTTPException(status_code=400, detail="No cleaning report generated yet.")

    report_path = os.path.join(session["run_dir"], "cleaning_report.json")
    headers = {
        "Cache-Control": "no-store, no-cache, must-revalidate, private",
        "Pragma": "no-cache",
    }
    return FileResponse(
        report_path,
        media_type="application/json",
        filename=f"report_{session['run_id']}.json",
        headers=headers,
    )


# ============================================================
# DATAREFINE STUDIO ENGINE API ENDPOINTS
# ============================================================

@app.post("/api/cluster/detect")
def api_cluster_detect(req: ClusterDetectRequest, request: Request = None):
    """Detect similar string clusters in a column using DataRefine clustering algorithms."""
    session = get_authenticated_session(req.session_id, request)
    df = session["df_current"]
    if req.column not in df.columns:
        raise HTTPException(status_code=400, detail=f"Column '{req.column}' not in dataset.")

    try:
        with heavy_operation_slot():
            clusters = detect_clusters(
                series=df[req.column],
                method=req.method,
                params=req.params,
            )
        warning = getattr(clusters, "warning", None)
        truncated = getattr(clusters, "truncated", False)
        return {
            "status": "success",
            "column": req.column,
            "method": req.method,
            "cluster_count": len(clusters),
            "clusters": list(clusters),
            "warning": warning,
            "truncated": truncated,
        }
    except Exception as err:
        raise HTTPException(status_code=400, detail=f"Clustering failed: {err}")


@app.post("/api/cluster/apply")
def api_cluster_apply(req: ClusterApplyRequest, request: Request = None):
    """Apply approved cluster merges to harmonize text variants to canonical forms."""
    session = get_authenticated_session(req.session_id, request)
    sess: CleaningSession = session["cleaning_session"]

    action = CleaningAction(
        action="merge_clusters",
        column=req.column,
        params={"clusters": req.clusters, "mapping": req.mapping},
        reasoning=f"Harmonize text variants in '{req.column}' using DataRefine clustering",
    )
    with heavy_operation_slot():
        res = sess.apply_action(action)
    df_current = sess.get_current_df()
    session["df_current"] = df_current
    SESSIONS.sync_session_to_disk(req.session_id)

    diff_data = compute_side_by_side_diff(session["df_original"], df_current)
    return {
        "status": "success",
        "message": f"Successfully merged clusters in '{req.column}'",
        "current_step": sess.current_step,
        "checkpoints": sess.get_history(),
        "diff_summary": {
            "rows_before": diff_data["rows_before"],
            "rows_after": diff_data["rows_after"],
            "rows_delta": diff_data["rows_delta"],
            "modified_cells_count": diff_data["modified_cells_count"],
        },
        "diff_table": diff_data["row_diffs"],
        "columns": diff_data["columns_after"],
    }


@app.post("/api/grel/preview")
def api_grel_preview(req: GRELPreviewRequest, request: Request = None):
    """Preview a safe, restricted GREL-inspired expression on sample rows."""
    session = get_authenticated_session(req.session_id, request)
    df = session["df_current"]
    if req.column not in df.columns:
        raise HTTPException(status_code=400, detail=f"Column '{req.column}' not in dataset.")

    preview_res = preview_grel(
        df=df,
        column=req.column,
        expression=req.expression,
        sample_limit=req.sample_limit,
    )
    return preview_res


@app.post("/api/grel/apply")
def api_grel_apply(req: GRELApplyRequest, request: Request = None):
    """Apply a safe GREL transformation to a column and record a checkpoint."""
    session = get_authenticated_session(req.session_id, request)
    sess: CleaningSession = session["cleaning_session"]

    action = CleaningAction(
        action="grel_transform",
        column=req.column,
        params={"expression": req.expression, "on_error": req.on_error},
        reasoning=f"GREL Transformation on '{req.column}': {req.expression}",
    )
    with heavy_operation_slot():
        res = sess.apply_action(action)
    df_current = sess.get_current_df()
    session["df_current"] = df_current
    SESSIONS.sync_session_to_disk(req.session_id)

    diff_data = compute_side_by_side_diff(session["df_original"], df_current)
    return {
        "status": "success",
        "message": f"Successfully applied GREL transformation to '{req.column}'",
        "current_step": sess.current_step,
        "checkpoints": sess.get_history(),
        "diff_summary": {
            "rows_before": diff_data["rows_before"],
            "rows_after": diff_data["rows_after"],
            "rows_delta": diff_data["rows_delta"],
            "modified_cells_count": diff_data["modified_cells_count"],
        },
        "diff_table": diff_data["row_diffs"],
        "columns": diff_data["columns_after"],
    }


@app.post("/api/facets/compute")
def api_facets_compute(req: FacetComputeRequest, request: Request = None):
    """Compute text, numeric, or date facets with value counts and distribution."""
    session = get_authenticated_session(req.session_id, request)
    df = session["df_current"]
    if req.column not in df.columns:
        raise HTTPException(status_code=400, detail=f"Column '{req.column}' not in dataset.")

    filtered_df = apply_filters(df, filters=req.active_filters)
    series = filtered_df[req.column]

    facet = compute_facet_auto(
        series=series,
        facet_type=req.facet_type,
        top_n=req.top_n,
        bins_count=req.bins,
        search_query=req.search,
    )
    return {
        "status": "success",
        "column": req.column,
        "facet": facet,
    }


@app.post("/api/dataset/explore")
def api_dataset_explore(req: ExploreRequest, request: Request = None):
    """Explore dataset with multi-column facet filtering, global search, sorting, and pagination."""
    session = get_authenticated_session(req.session_id, request)
    df = session["df_current"]

    exp_res = explore_dataset(
        df=df,
        filters=req.filters,
        global_search=req.global_search,
        sort_by=req.sort_by,
        sort_ascending=req.sort_ascending,
        offset=req.offset,
        limit=req.limit,
    )
    return exp_res


@app.post("/api/reconcile/match")
def api_reconcile_match(req: ReconcileRequest, request: Request = None):
    """Match messy column values against reference entity catalogs and compute similarity scores."""
    session = get_authenticated_session(req.session_id, request)
    df = session["df_current"]
    if req.column not in df.columns:
        raise HTTPException(status_code=400, detail=f"Column '{req.column}' not in dataset.")

    try:
        res = reconcile_column_candidates(
            series=df[req.column],
            catalog_name=req.catalog,
            custom_entities=req.custom_entities,
            match_threshold=req.threshold,
        )
        return {
            "status": "success",
            "column": req.column,
            "catalog": req.catalog,
            "result": res,
        }
    except Exception as err:
        raise HTTPException(status_code=400, detail=f"Reconciliation matching failed: {err}")


@app.post("/api/reconcile/apply")
def api_reconcile_apply(req: ReconcileApplyRequest, request: Request = None):
    """Apply approved entity mappings to standardize column values."""
    session = get_authenticated_session(req.session_id, request)
    sess: CleaningSession = session["cleaning_session"]

    action = CleaningAction(
        action="reconcile_column",
        column=req.column,
        params={"mapping": req.mapping, "catalog": req.catalog},
        reasoning=f"Entity reconciliation against catalog '{req.catalog}' for '{req.column}'",
    )
    with heavy_operation_slot():
        res = sess.apply_action(action)
    df_current = sess.get_current_df()
    session["df_current"] = df_current
    SESSIONS.sync_session_to_disk(req.session_id)

    diff_data = compute_side_by_side_diff(session["df_original"], df_current)
    return {
        "status": "success",
        "message": f"Successfully reconciled '{req.column}' with {len(req.mapping)} canonical entities",
        "current_step": sess.current_step,
        "checkpoints": sess.get_history(),
        "diff_summary": {
            "rows_before": diff_data["rows_before"],
            "rows_after": diff_data["rows_after"],
            "rows_delta": diff_data["rows_delta"],
            "modified_cells_count": diff_data["modified_cells_count"],
        },
        "diff_table": diff_data["row_diffs"],
        "columns": diff_data["columns_after"],
    }


@app.get("/api/workflow/history")
def api_workflow_history(session_id: str = Query(...), token: Optional[str] = Query(None), request: Request = None):
    """Retrieve executed operations serialized in DataRefine Workflow JSON recipe format."""
    session = get_authenticated_session(session_id, request, token=token)
    sess: CleaningSession = session["cleaning_session"]
    recipe = WorkflowRecipeManager.export_recipe_from_history(sess.get_history())
    return {
        "status": "success",
        "session_id": session_id,
        "recipe": recipe,
    }


@app.post("/api/workflow/export_recipe")
def api_workflow_export_recipe(req: Dict[str, str], request: Request = None):
    """Export the current session's operation history as a downloadable JSON recipe."""
    session_id = req.get("session_id")
    if not session_id:
        raise HTTPException(status_code=400, detail="session_id is required.")
    session = get_authenticated_session(session_id, request)
    sess: CleaningSession = session["cleaning_session"]
    recipe = WorkflowRecipeManager.export_recipe_from_history(sess.get_history())
    return JSONResponse(
        content=recipe,
        headers={"Content-Disposition": f"attachment; filename=recipe_{session['run_id']}.json"},
    )


@app.post("/api/workflow/apply_recipe")
def api_workflow_apply_recipe(req: RecipeApplyRequest, request: Request = None):
    """Import and sequentially replay a DataRefine Workflow JSON recipe onto the active dataset."""
    session = get_authenticated_session(req.session_id, request)
    sess: CleaningSession = session["cleaning_session"]

    valid, errors = WorkflowRecipeManager.validate_recipe(req.recipe)
    if not valid:
        raise HTTPException(status_code=400, detail=f"Recipe validation failed: {'; '.join(errors)}")

    operations = req.recipe.get("operations", [])
    applied_count = 0
    errors_encountered = []
    column_aliases: Dict[str, str] = {str(c): str(c) for c in sess.current_df.columns}

    for idx, op in enumerate(operations):
        action_name = op["action"]
        raw_column = op.get("column")
        params = dict(op.get("params", {}))
        before_cols = list(sess.current_df.columns)
        resolved_column = _resolve_column_reference(raw_column, before_cols, column_aliases)

        try:
            if action_name == "rename_column" and "old_name" in params:
                params["old_name"] = _resolve_column_reference(params["old_name"], before_cols, column_aliases)

            action_obj = CleaningAction(
                action=action_name,
                column=resolved_column,
                params=params,
                reasoning=op.get("reasoning", f"Replayed recipe step {idx + 1}"),
            )
            sess.apply_action(action_obj)
            applied_count += 1

            after_cols = list(sess.current_df.columns)
            if after_cols != before_cols:
                if action_name == "normalize_column_names" and len(before_cols) == len(after_cols):
                    for old_c, new_c in zip(before_cols, after_cols):
                        for k, v in list(column_aliases.items()):
                            if v == old_c:
                                column_aliases[k] = new_c
                        column_aliases[old_c] = new_c
                        column_aliases[new_c] = new_c
                elif action_name == "rename_column":
                    old_name = params.get("old_name", raw_column)
                    new_name = params.get("new_name")
                    if old_name and new_name:
                        for k, v in list(column_aliases.items()):
                            if v == old_name:
                                column_aliases[k] = new_name
                        column_aliases[old_name] = new_name
                        column_aliases[new_name] = new_name
                for c in after_cols:
                    if c not in column_aliases:
                        column_aliases[c] = c
        except Exception as e:
            errors_encountered.append(f"Step {idx + 1} ({action_name}): {str(e)}")
            if req.stop_on_error:
                break

    df_current = sess.get_current_df()
    session["df_current"] = df_current
    SESSIONS.sync_session_to_disk(req.session_id)
    diff_data = compute_side_by_side_diff(session["df_original"], df_current)

    return {
        "status": "success" if not errors_encountered else "partial_success",
        "applied_count": applied_count,
        "total_operations": len(operations),
        "errors": errors_encountered,
        "current_step": sess.current_step,
        "checkpoints": sess.get_history(),
        "diff_summary": {
            "rows_before": diff_data["rows_before"],
            "rows_after": diff_data["rows_after"],
            "rows_delta": diff_data["rows_delta"],
            "modified_cells_count": diff_data["modified_cells_count"],
        },
        "diff_table": diff_data["row_diffs"],
        "columns": diff_data["columns_after"],
    }


@app.get("/api/export/python")
def api_export_python(session_id: str = Query(...), token: Optional[str] = Query(None), request: Request = None):
    """Generate standalone reproducible Python script from session cleaning history."""
    session = get_authenticated_session(session_id, request, token=token)
    sess: CleaningSession = session["cleaning_session"]
    input_file = os.path.basename(session.get("filepath", "dataset.csv"))
    script = WorkflowRecipeManager.generate_python_script_from_history(
        history=sess.get_history(),
        input_filename=input_file,
        output_filename=f"cleaned_{input_file}",
    )
    return {
        "status": "success",
        "session_id": session_id,
        "script": script,
    }



# ============================================================
# INTERACTIVE SINGLE-PAGE DASHBOARD (HTML/CSS/JS)
# ============================================================

DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>AI Data Cleaner - Interactive Dashboard</title>
  <script src="https://cdn.tailwindcss.com"></script>
  <style>
    @import url('https://fonts.googleapis.com/css2?family=Inter:wght@300;400;500;600;700&family=JetBrains+Mono:wght@400;500&display=swap');
    body { font-family: 'Inter', -apple-system, BlinkMacSystemFont, sans-serif; background-color: #0b0f19; color: #f3f4f6; margin: 0; }
    code, pre { font-family: 'JetBrains Mono', monospace; }
    .glass { background: rgba(17, 24, 39, 0.85); backdrop-filter: blur(12px); border: 1px solid rgba(255, 255, 255, 0.08); }
    .glass-card { background: rgba(31, 41, 55, 0.5); border: 1px solid rgba(255, 255, 255, 0.06); }
    .cell-modified { background-color: rgba(16, 185, 129, 0.2); border: 1px solid rgba(16, 185, 129, 0.5); color: #6ee7b7; font-weight: 600; }
    .cell-dropped { background-color: rgba(239, 68, 68, 0.2); border: 1px solid rgba(239, 68, 68, 0.5); color: #fca5a5; }
    ::-webkit-scrollbar { width: 8px; height: 8px; }
    ::-webkit-scrollbar-track { background: #0b0f19; }
    ::-webkit-scrollbar-thumb { background: #374151; border-radius: 4px; }
    /* Fallback styles */
    .hidden { display: none !important; }
  </style>
</head>
<body class="min-h-screen flex flex-col bg-[#0b0f19] text-gray-100">

  <!-- TOAST NOTIFICATION -->
  <div id="toast" class="fixed top-5 right-5 z-50 px-4 py-3 rounded-xl shadow-2xl transition-all duration-300 transform translate-y-[-100px] opacity-0 text-sm font-medium flex items-center space-x-2"></div>

  <!-- NAVBAR -->
  <header class="glass sticky top-0 z-40 px-6 py-4 flex items-center justify-between border-b border-gray-800">
    <div class="flex items-center space-x-3">
      <div class="w-10 h-10 rounded-xl bg-gradient-to-tr from-blue-600 via-indigo-600 to-purple-500 flex items-center justify-center text-xl shadow-lg shadow-indigo-500/20">
        🤖
      </div>
      <div>
        <h1 class="text-xl font-bold bg-gradient-to-r from-blue-400 via-indigo-300 to-purple-400 bg-clip-text text-transparent">
          AI Data Cleaner
        </h1>
        <p class="text-xs text-gray-400">Privacy-Safe AI Planning · Side-by-Side Diffs · Stepwise Rollback</p>
      </div>
    </div>
    <div class="flex items-center space-x-4">
      <span class="inline-flex items-center px-3 py-1 rounded-full text-xs font-medium bg-emerald-950 text-emerald-400 border border-emerald-800">
        <span class="w-2 h-2 mr-2 rounded-full bg-emerald-400 animate-pulse"></span>
        Zero Raw-Data Leakage
      </span>
      <span id="session-badge" class="text-xs text-gray-400 hidden">Session: <span class="text-indigo-400 font-mono" id="current-session-id"></span></span>
    </div>
  </header>

  <!-- MAIN CONTAINER -->
  <main class="flex-1 max-w-7xl w-full mx-auto p-6 space-y-6">

    <!-- TAB NAVIGATION -->
    <div class="flex border-b border-gray-800 space-x-2 overflow-x-auto pb-1">
      <button onclick="switchTab('profile')" id="tab-btn-profile" class="px-5 py-2.5 font-medium text-sm rounded-t-lg transition border-b-2 border-indigo-500 text-indigo-400 bg-gray-900/40 whitespace-nowrap">
        1. Select & Profile
      </button>
      <button onclick="switchTab('plan')" id="tab-btn-plan" class="px-5 py-2.5 font-medium text-sm rounded-t-lg transition border-b-2 border-transparent text-gray-400 hover:text-gray-200 whitespace-nowrap">
        2. AI Plan & One-Click Approval
      </button>
      <button onclick="switchTab('diff')" id="tab-btn-diff" class="px-5 py-2.5 font-medium text-sm rounded-t-lg transition border-b-2 border-transparent text-gray-400 hover:text-gray-200 whitespace-nowrap">
        3. Visual Diff & Rollback
      </button>
      <button onclick="switchTab('eval')" id="tab-btn-eval" class="px-5 py-2.5 font-medium text-sm rounded-t-lg transition border-b-2 border-transparent text-gray-400 hover:text-gray-200 whitespace-nowrap">
        4. Benchmark Evaluation
      </button>
    </div>

    <!-- TAB 1: DATASET SELECT & PROFILE -->
    <section id="tab-profile" class="space-y-6">
      <div class="grid grid-cols-1 md:grid-cols-3 gap-6">
        <!-- Dataset Picker -->
        <div class="glass p-5 rounded-2xl md:col-span-2 space-y-4">
          <h2 class="text-lg font-semibold text-white flex items-center">
            <span class="mr-2">📁</span> Choose CSV Dataset
          </h2>
          <div class="grid grid-cols-1 sm:grid-cols-2 gap-4">
            <div>
              <label class="block text-xs text-gray-400 mb-1">Select Existing Dataset</label>
              <select id="dataset-select" class="w-full bg-gray-950 border border-gray-800 rounded-xl px-4 py-2.5 text-sm focus:outline-none focus:border-indigo-500 text-gray-200">
                <option value="">Loading datasets...</option>
              </select>
            </div>
            <div>
              <label class="block text-xs text-gray-400 mb-1">Or Upload Custom CSV</label>
              <input type="file" id="file-upload" accept=".csv" class="w-full text-xs text-gray-400 file:mr-3 file:py-2 file:px-4 file:rounded-xl file:border-0 file:text-xs file:font-semibold file:bg-indigo-600 file:text-white hover:file:bg-indigo-700 cursor-pointer">
            </div>
          </div>
          <button onclick="profileSelectedDataset()" id="btn-profile" class="w-full py-3 bg-gradient-to-r from-blue-600 to-indigo-600 hover:from-blue-500 hover:to-indigo-500 text-white font-medium rounded-xl text-sm transition shadow-lg shadow-indigo-600/20">
            📊 Analyze & Profile Dataset
          </button>
        </div>

        <!-- Quick Summary Card -->
        <div class="glass p-5 rounded-2xl flex flex-col justify-between">
          <h3 class="text-sm font-semibold text-gray-300">Dataset Overview</h3>
          <div class="grid grid-cols-2 gap-3 my-2" id="overview-metrics">
            <div class="glass-card p-3 rounded-xl">
              <span class="text-xs text-gray-400">Total Rows</span>
              <p class="text-xl font-bold text-indigo-300" id="stat-rows">-</p>
            </div>
            <div class="glass-card p-3 rounded-xl">
              <span class="text-xs text-gray-400">Columns</span>
              <p class="text-xl font-bold text-indigo-300" id="stat-cols">-</p>
            </div>
            <div class="glass-card p-3 rounded-xl">
              <span class="text-xs text-gray-400">Duplicates</span>
              <p class="text-xl font-bold text-amber-300" id="stat-dups">-</p>
            </div>
            <div class="glass-card p-3 rounded-xl">
              <span class="text-xs text-gray-400">Missing Cells</span>
              <p class="text-xl font-bold text-rose-300" id="stat-missing">-</p>
            </div>
          </div>
          <p class="text-xs text-gray-500">Local profiling with type inference and IQR outliers.</p>
        </div>
      </div>

      <!-- Column Health & Distribution Table -->
      <div class="glass rounded-2xl p-5 space-y-4" id="columns-section" style="display:none;">
        <div class="flex items-center justify-between">
          <h3 class="text-base font-semibold text-white">Column Health & Distributions</h3>
          <span class="text-xs text-gray-400">Click any column row for detailed stats</span>
        </div>
        <div class="overflow-x-auto">
          <table class="w-full text-left text-sm text-gray-300">
            <thead class="text-xs uppercase bg-gray-950/60 text-gray-400 border-b border-gray-800">
              <tr>
                <th class="px-4 py-3">Column Name</th>
                <th class="px-4 py-3">Type</th>
                <th class="px-4 py-3">Inferred Semantic Type</th>
                <th class="px-4 py-3">Missing Values</th>
                <th class="px-4 py-3">Unique</th>
                <th class="px-4 py-3">Top Values / Range</th>
              </tr>
            </thead>
            <tbody id="columns-table-body" class="divide-y divide-gray-800/60 cursor-pointer"></tbody>
          </table>
        </div>
      </div>

      <!-- Raw Data Preview (First 10 Rows) -->
      <div class="glass rounded-2xl p-5 space-y-4" id="preview-section" style="display:none;">
        <div class="flex items-center justify-between">
          <h3 class="text-base font-semibold text-white">Original Data Preview (First 10 Rows)</h3>
          <span class="text-xs text-indigo-400 font-mono" id="preview-row-count"></span>
        </div>
        <div class="overflow-x-auto max-h-[350px] overflow-y-auto">
          <table class="w-full text-left text-xs text-gray-300 border-collapse">
            <thead class="sticky top-0 bg-gray-950 text-gray-400 uppercase text-[11px] border-b border-gray-800">
              <tr id="preview-table-header"></tr>
            </thead>
            <tbody id="preview-table-body" class="divide-y divide-gray-800/60 font-mono"></tbody>
          </table>
        </div>
        <!-- Proceed Button -->
        <div class="flex justify-end pt-2">
          <button onclick="switchTab('plan')" class="px-6 py-3 bg-gradient-to-r from-purple-600 to-indigo-600 hover:from-purple-500 hover:to-indigo-500 text-white font-semibold rounded-xl text-sm transition shadow-lg shadow-purple-600/20">
            ➡️ Proceed to Step 2: AI Planning & Approvals
          </button>
        </div>
      </div>
    </section>

    <!-- TAB 2: AI PLAN & ONE-CLICK APPROVAL -->
    <section id="tab-plan" class="space-y-6 hidden">
      <!-- Provider Config Panel -->
      <div class="glass p-5 rounded-2xl space-y-4">
        <h3 class="text-base font-semibold text-white flex items-center">
          <span class="mr-2">⚙️</span> LLM Planning Engine (Provider-Agnostic)
        </h3>
        <div class="grid grid-cols-1 sm:grid-cols-4 gap-4">
          <div>
            <label class="block text-xs text-gray-400 mb-1">Provider</label>
            <select id="llm-provider-select" onchange="updateModelDefaults()" class="w-full bg-gray-950 border border-gray-800 rounded-xl px-4 py-2 text-sm focus:outline-none focus:border-indigo-500 text-gray-200">
              <option value="gemini">Google Gemini (Default)</option>
              <option value="openai">OpenAI (GPT-4o / Groq / vLLM)</option>
              <option value="anthropic">Anthropic Claude</option>
              <option value="ollama">Ollama (Offline / Air-Gapped)</option>
              <option value="mock">Deterministic Mock (Test Mode)</option>
            </select>
          </div>
          <div>
            <label class="block text-xs text-gray-400 mb-1">Model Name</label>
            <input type="text" id="llm-model-input" value="gemini-2.5-flash" class="w-full bg-gray-950 border border-gray-800 rounded-xl px-4 py-2 text-sm focus:outline-none text-gray-200">
          </div>
          <div>
            <label class="block text-xs text-gray-400 mb-1">Custom Base URL (vLLM / Ollama)</label>
            <input type="text" id="llm-base-url" placeholder="http://localhost:11434" class="w-full bg-gray-950 border border-gray-800 rounded-xl px-4 py-2 text-sm focus:outline-none text-gray-200">
          </div>
          <div>
            <label class="block text-xs text-gray-400 mb-1">API Key Override (Optional)</label>
            <input type="password" id="llm-api-key" placeholder="Uses .env if blank" class="w-full bg-gray-950 border border-gray-800 rounded-xl px-4 py-2 text-sm focus:outline-none text-gray-200">
          </div>
        </div>
        <button onclick="generatePlan()" id="btn-generate-plan" class="w-full py-3 bg-gradient-to-r from-purple-600 to-indigo-600 hover:from-purple-500 hover:to-indigo-500 text-white font-medium rounded-xl text-sm transition shadow-lg shadow-purple-600/20">
          🤖 Generate Cleaning Plan (Privacy-Preserved)
        </button>
      </div>

      <!-- Plan Recommendations & Approval Gate -->
      <div id="plan-section" class="glass p-5 rounded-2xl space-y-5 hidden">
        <div class="flex items-center justify-between border-b border-gray-800 pb-3 flex-wrap gap-2">
          <div>
            <h3 class="text-base font-semibold text-white">Recommended Cleaning Actions</h3>
            <p id="plan-summary-text" class="text-xs text-gray-400 mt-1"></p>
          </div>
          <div class="flex space-x-2">
            <button onclick="toggleAllApprovals(true)" class="px-3 py-1.5 bg-gray-800 hover:bg-gray-700 text-xs text-indigo-300 rounded-lg">Approve All</button>
            <button onclick="toggleAllApprovals(false)" class="px-3 py-1.5 bg-gray-800 hover:bg-gray-700 text-xs text-gray-400 rounded-lg">Reject All</button>
          </div>
        </div>

        <div id="actions-container" class="space-y-3"></div>

        <button onclick="executeCleaning()" id="btn-execute-clean" class="w-full py-3 bg-gradient-to-r from-emerald-600 to-teal-600 hover:from-emerald-500 hover:to-teal-500 text-white font-medium rounded-xl text-sm transition shadow-lg shadow-emerald-600/20">
          🚀 Execute Approved Cleaning Plan
        </button>
      </div>
    </section>

    <!-- TAB 3: VISUAL DIFF & ROLLBACK -->
    <section id="tab-diff" class="space-y-6 hidden">
      <!-- Diff KPI Header -->
      <div class="grid grid-cols-2 md:grid-cols-4 gap-4" id="diff-kpi-bar">
        <div class="glass p-4 rounded-xl">
          <span class="text-xs text-gray-400">Row Count Delta</span>
          <p class="text-lg font-bold text-white" id="diff-rows-delta">-</p>
        </div>
        <div class="glass p-4 rounded-xl">
          <span class="text-xs text-gray-400">Modified Cells</span>
          <p class="text-lg font-bold text-emerald-400" id="diff-modified-cells">-</p>
        </div>
        <div class="glass p-4 rounded-xl">
          <span class="text-xs text-gray-400">Missing Values Reduced</span>
          <p class="text-lg font-bold text-blue-400" id="diff-missing-delta">-</p>
        </div>
        <div class="glass p-4 rounded-xl flex items-center justify-around gap-2">
          <button onclick="downloadCleanedCsv()" class="px-3 py-2 bg-indigo-600 hover:bg-indigo-500 text-xs font-semibold rounded-lg text-white">📥 Cleaned CSV</button>
          <button onclick="downloadReportJson()" class="px-3 py-2 bg-gray-800 hover:bg-gray-700 text-xs font-semibold rounded-lg text-gray-300">📄 Report JSON</button>
        </div>
      </div>

      <!-- Rollback & Stepwise Undo Engine Controls -->
      <div class="glass p-4 rounded-2xl flex flex-wrap items-center justify-between gap-4">
        <div class="flex items-center space-x-2">
          <span class="text-xs font-semibold uppercase text-gray-400">Session Checkpoints:</span>
          <div id="checkpoints-timeline" class="flex items-center space-x-1.5 overflow-x-auto py-1"></div>
        </div>
        <div class="flex items-center space-x-2">
          <button onclick="undoStep()" class="px-3 py-1.5 bg-amber-950 hover:bg-amber-900 text-amber-300 text-xs rounded-lg border border-amber-800">
            ⏮ Undo Step
          </button>
          <button onclick="redoStep()" class="px-3 py-1.5 bg-indigo-950 hover:bg-indigo-900 text-indigo-300 text-xs rounded-lg border border-indigo-800">
            ⏭ Redo Step
          </button>
          <button onclick="rollbackAll()" class="px-3 py-1.5 bg-rose-950 hover:bg-rose-900 text-rose-300 text-xs rounded-lg border border-rose-800">
            ⏪ Rollback All
          </button>
        </div>
      </div>

      <!-- Side-by-Side Diff Table -->
      <div class="glass rounded-2xl p-5 space-y-4">
        <div class="flex items-center justify-between flex-wrap gap-2">
          <h3 class="text-base font-semibold text-white">Side-by-Side Visual Diff (First 100 Rows)</h3>
          <span class="text-xs text-emerald-400 bg-emerald-950 px-2.5 py-1 rounded-full border border-emerald-800">
            Green cells indicate modified/repaired values
          </span>
        </div>
        <div class="overflow-x-auto max-h-[550px] overflow-y-auto">
          <table class="w-full text-left text-xs text-gray-300 border-collapse">
            <thead class="sticky top-0 bg-gray-950 text-gray-400 uppercase text-[11px] border-b border-gray-800">
              <tr id="diff-table-header"></tr>
            </thead>
            <tbody id="diff-table-body" class="divide-y divide-gray-800/60 font-mono"></tbody>
          </table>
        </div>
      </div>
    </section>

    <!-- TAB 4: BENCHMARK QUALITY EVALUATION -->
    <section id="tab-eval" class="space-y-6 hidden">
      <div class="glass p-5 rounded-2xl space-y-4">
        <h3 class="text-base font-semibold text-white flex items-center">
          <span class="mr-2">🎯</span> Ground-Truth Cleaning Quality Evaluation
        </h3>
        <p class="text-xs text-gray-400">
          Scores cleaning precision, recall, and F1 score against a known clean ground-truth benchmark. Penalizes both over-cleaning (false positives) and missed errors (false negatives).
        </p>
        <div class="grid grid-cols-1 sm:grid-cols-3 gap-4">
          <div class="sm:col-span-2">
            <label class="block text-xs text-gray-400 mb-1">Ground Truth Dataset</label>
            <input type="text" id="eval-gt-path" value="data/benchmark/ground_truth.csv" class="w-full bg-gray-950 border border-gray-800 rounded-xl px-4 py-2 text-sm focus:outline-none text-gray-200">
          </div>
          <div class="flex items-end">
            <button onclick="runBenchmarkEvaluation()" id="btn-run-eval" class="w-full py-2.5 bg-gradient-to-r from-emerald-600 to-teal-600 hover:from-emerald-500 hover:to-teal-500 text-white font-medium rounded-xl text-sm transition shadow-lg shadow-emerald-600/20">
              Evaluate Quality Scorecard
            </button>
          </div>
        </div>
      </div>

      <!-- Evaluation Scorecard Results -->
      <div id="eval-results-card" class="glass p-6 rounded-2xl space-y-6 hidden">
        <h4 class="text-sm font-semibold uppercase text-gray-400">Cleaning Quality Scorecard</h4>
        <div class="grid grid-cols-2 md:grid-cols-4 gap-4">
          <div class="glass-card p-4 rounded-xl text-center">
            <span class="text-xs text-gray-400">Precision</span>
            <p class="text-3xl font-extrabold text-emerald-400 my-1" id="eval-precision">-%</p>
            <span class="text-[10px] text-gray-500">Repairs / (Repairs + Over-cleaned)</span>
          </div>
          <div class="glass-card p-4 rounded-xl text-center">
            <span class="text-xs text-gray-400">Recall</span>
            <p class="text-3xl font-extrabold text-indigo-400 my-1" id="eval-recall">-%</p>
            <span class="text-[10px] text-gray-500">Repairs / Total Errors</span>
          </div>
          <div class="glass-card p-4 rounded-xl text-center">
            <span class="text-xs text-gray-400">F1 Score</span>
            <p class="text-3xl font-extrabold text-purple-400 my-1" id="eval-f1">-%</p>
            <span class="text-[10px] text-gray-500">Harmonic Mean</span>
          </div>
          <div class="glass-card p-4 rounded-xl text-center">
            <span class="text-xs text-gray-400">Accuracy Delta</span>
            <p class="text-3xl font-extrabold text-teal-400 my-1" id="eval-acc-delta">-%</p>
            <span class="text-[10px] text-gray-500">Overall Accuracy Gain</span>
          </div>
        </div>

        <div class="grid grid-cols-2 md:grid-cols-4 gap-3 text-xs">
          <div class="p-3 bg-emerald-950/40 rounded-xl border border-emerald-900/50">
            <span class="text-gray-400">True Positives (Repairs):</span>
            <p class="text-base font-bold text-emerald-300" id="eval-tp">-</p>
          </div>
          <div class="p-3 bg-rose-950/40 rounded-xl border border-rose-900/50">
            <span class="text-gray-400">False Positives (Over-cleaned):</span>
            <p class="text-base font-bold text-rose-300" id="eval-fp">-</p>
          </div>
          <div class="p-3 bg-amber-950/40 rounded-xl border border-amber-900/50">
            <span class="text-gray-400">False Negatives (Missed):</span>
            <p class="text-base font-bold text-amber-300" id="eval-fn">-</p>
          </div>
          <div class="p-3 bg-blue-950/40 rounded-xl border border-blue-900/50">
            <span class="text-gray-400">True Negatives (Preserved):</span>
            <p class="text-base font-bold text-blue-300" id="eval-tn">-</p>
          </div>
        </div>
      </div>
    </section>

  </main>

  <!-- DISTRIBUTION MODAL -->
  <div id="dist-modal" class="fixed inset-0 z-50 bg-black/70 backdrop-blur-sm flex items-center justify-center p-4 hidden">
    <div class="glass max-w-lg w-full p-6 rounded-2xl space-y-4 border border-gray-700 shadow-2xl">
      <div class="flex items-center justify-between border-b border-gray-800 pb-3">
        <h3 class="text-base font-bold text-white" id="dist-modal-title">Column Distribution</h3>
        <button onclick="closeDistModal()" class="text-gray-400 hover:text-white text-lg">&times;</button>
      </div>
      <div id="dist-modal-body" class="space-y-3 text-sm"></div>
      <div class="flex justify-end pt-2">
        <button onclick="closeDistModal()" class="px-4 py-2 bg-gray-800 hover:bg-gray-700 text-xs rounded-xl text-gray-200">Close</button>
      </div>
    </div>
  </div>

  <!-- JAVASCRIPT APP LOGIC -->
  <script>
    let currentSessionId = null;
    let currentActions = [];
    let currentColumns = [];

    function showToast(message, isError = false) {
      const t = document.getElementById('toast');
      t.textContent = message;
      t.className = isError
        ? 'fixed top-5 right-5 z-50 px-4 py-3 rounded-xl shadow-2xl transition-all duration-300 transform bg-rose-950 text-rose-200 border border-rose-800 text-sm font-medium flex items-center space-x-2'
        : 'fixed top-5 right-5 z-50 px-4 py-3 rounded-xl shadow-2xl transition-all duration-300 transform bg-emerald-950 text-emerald-200 border border-emerald-800 text-sm font-medium flex items-center space-x-2';
      t.style.transform = 'translateY(0)';
      t.style.opacity = '1';
      setTimeout(() => {
        t.style.transform = 'translateY(-100px)';
        t.style.opacity = '0';
      }, 3500);
    }

    // On Load: fetch datasets
    window.addEventListener('DOMContentLoaded', async () => {
      try {
        const res = await fetch('/api/datasets');
        const data = await res.json();
        const sel = document.getElementById('dataset-select');
        sel.innerHTML = '<option value="">-- Choose a CSV Dataset --</option>';
        data.datasets.forEach(d => {
          const opt = document.createElement('option');
          opt.value = d.path;
          opt.textContent = `${d.is_benchmark ? '⭐ [Benchmark] ' : ''}${d.name} (${d.size_kb} KB)`;
          sel.appendChild(opt);
        });
      } catch (err) {
        console.error('Failed to load datasets:', err);
      }
    });

    function switchTab(tab) {
      ['profile', 'plan', 'diff', 'eval'].forEach(t => {
        const el = document.getElementById(`tab-${t}`);
        if (el) el.classList.add('hidden');
        const btn = document.getElementById(`tab-btn-${t}`);
        if (btn) {
          btn.classList.remove('border-indigo-500', 'text-indigo-400', 'bg-gray-900/40');
          btn.classList.add('border-transparent', 'text-gray-400');
        }
      });
      const activeEl = document.getElementById(`tab-${tab}`);
      if (activeEl) activeEl.classList.remove('hidden');
      const activeBtn = document.getElementById(`tab-btn-${tab}`);
      if (activeBtn) {
        activeBtn.classList.remove('border-transparent', 'text-gray-400');
        activeBtn.classList.add('border-indigo-500', 'text-indigo-400', 'bg-gray-900/40');
      }
    }

    function updateModelDefaults() {
      const p = document.getElementById('llm-provider-select').value;
      const m = document.getElementById('llm-model-input');
      const b = document.getElementById('llm-base-url');
      if (p === 'gemini') { m.value = 'gemini-2.5-flash'; b.placeholder = ''; }
      else if (p === 'openai') { m.value = 'gpt-4o-mini'; b.placeholder = 'https://api.openai.com/v1 (or Groq/vLLM)'; }
      else if (p === 'anthropic') { m.value = 'claude-3-5-haiku-20241022'; b.placeholder = ''; }
      else if (p === 'ollama') { m.value = 'llama3'; b.value = 'http://localhost:11434'; }
      else if (p === 'mock') { m.value = 'mock-planner'; }
    }

    async function profileSelectedDataset() {
      const fileInput = document.getElementById('file-upload');
      let filepath = document.getElementById('dataset-select').value;

      if (fileInput.files.length > 0) {
        const formData = new FormData();
        formData.append('file', fileInput.files[0]);
        const uploadRes = await fetch('/api/upload', { method: 'POST', body: formData });
        const uploadData = await uploadRes.json();
        if (!uploadRes.ok) {
          showToast(uploadData.detail || 'Upload failed', true);
          return;
        }
        filepath = uploadData.filepath;
      }

      if (!filepath) {
        showToast('Please select or upload a CSV file.', true);
        return;
      }

      const btn = document.getElementById('btn-profile');
      btn.textContent = '⏳ Profiling Dataset...';
      btn.disabled = true;

      try {
        const res = await fetch('/api/profile', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ filepath })
        });
        const data = await res.json();
        if (!res.ok) throw new Error(data.detail || 'Profiling failed');

        currentSessionId = data.session_id;
        currentColumns = data.columns;
        document.getElementById('current-session-id').textContent = currentSessionId.slice(0, 8);
        document.getElementById('session-badge').classList.remove('hidden');

        // Overview stats
        document.getElementById('stat-rows').textContent = data.summary.rows.toLocaleString();
        document.getElementById('stat-cols').textContent = data.summary.columns;
        document.getElementById('stat-dups').textContent = data.summary.duplicate_rows;
        document.getElementById('stat-missing').textContent = data.summary.total_missing_cells.toLocaleString();

        // Columns table
        const tbody = document.getElementById('columns-table-body');
        tbody.innerHTML = '';
        data.columns.forEach((col, idx) => {
          const tr = document.createElement('tr');
          tr.className = 'hover:bg-gray-900/60 transition';
          tr.onclick = () => openDistModal(col);
          const badgeColor = col.semantic_type !== 'unspecified' ? 'bg-indigo-950 text-indigo-300 border-indigo-800' : 'bg-gray-800 text-gray-400 border-gray-700';

          tr.innerHTML = `
            <td class="px-4 py-3 font-medium text-white">${col.name}</td>
            <td class="px-4 py-3"><span class="px-2 py-0.5 rounded text-[11px] bg-gray-900 text-gray-400 border border-gray-800">${col.dtype}</span></td>
            <td class="px-4 py-3"><span class="px-2 py-0.5 rounded text-[11px] border ${badgeColor}">${col.semantic_type}</span></td>
            <td class="px-4 py-3">
              <div class="flex items-center space-x-2">
                <div class="w-16 bg-gray-800 rounded-full h-1.5 overflow-hidden">
                  <div class="bg-rose-500 h-1.5 rounded-full" style="width: ${Math.min(col.missing_pct, 100)}%"></div>
                </div>
                <span class="text-xs text-gray-400">${col.missing_count} (${col.missing_pct}%)</span>
              </div>
            </td>
            <td class="px-4 py-3 text-xs text-gray-400">${col.unique_count}</td>
            <td class="px-4 py-3 text-xs text-gray-400">
              ${col.numeric_stats ? `[${col.numeric_stats.min} ... ${col.numeric_stats.max}], med: ${col.numeric_stats.median}` : (col.top_values.map(v => v.value).slice(0, 3).join(', ') || '-')}
            </td>
          `;
          tbody.appendChild(tr);
        });
        document.getElementById('columns-section').style.display = 'block';

        // Render Data Preview Table
        if (data.preview_rows && data.preview_rows.length > 0) {
          const pCols = Object.keys(data.preview_rows[0]);
          const pHeader = document.getElementById('preview-table-header');
          pHeader.innerHTML = '<th class="px-3 py-2">#</th>' + pCols.map(c => `<th class="px-3 py-2 font-mono">${c}</th>`).join('');

          const pBody = document.getElementById('preview-table-body');
          pBody.innerHTML = '';
          data.preview_rows.forEach((r, idx) => {
            const tr = document.createElement('tr');
            tr.innerHTML = `<td class="px-3 py-1.5 text-gray-500">${idx}</td>` + pCols.map(c => `<td class="px-3 py-1.5 text-gray-300">${r[c] !== null ? r[c] : '<span class="text-rose-400">NaN</span>'}</td>`).join('');
            pBody.appendChild(tr);
          });
          document.getElementById('preview-row-count').textContent = `Showing 10 of ${data.summary.rows} rows`;
          document.getElementById('preview-section').style.display = 'block';
        }

        showToast(`Dataset profiled: ${data.summary.rows} rows, ${data.summary.columns} cols`);

      } catch (err) {
        showToast(err.message, true);
      } finally {
        btn.textContent = '📊 Analyze & Profile Dataset';
        btn.disabled = false;
      }
    }

    function openDistModal(col) {
      document.getElementById('dist-modal-title').textContent = `Distribution: ${col.name} (${col.dtype})`;
      const body = document.getElementById('dist-modal-body');
      let html = `
        <div class="grid grid-cols-2 gap-2 text-xs">
          <div class="glass-card p-2 rounded-lg"><span class="text-gray-400">Semantic Type:</span> <span class="text-indigo-300 font-semibold">${col.semantic_type}</span></div>
          <div class="glass-card p-2 rounded-lg"><span class="text-gray-400">Missing Values:</span> <span class="text-rose-300 font-semibold">${col.missing_count} (${col.missing_pct}%)</span></div>
          <div class="glass-card p-2 rounded-lg"><span class="text-gray-400">Unique Values:</span> <span class="text-gray-200 font-semibold">${col.unique_count}</span></div>
          <div class="glass-card p-2 rounded-lg"><span class="text-gray-400">Empty / Constant:</span> <span class="text-gray-200">${col.is_empty ? 'Empty' : (col.is_constant ? 'Constant' : 'Normal')}</span></div>
        </div>
      `;

      if (col.numeric_stats) {
        html += `
          <div class="mt-3">
            <h4 class="text-xs font-semibold text-gray-400 uppercase mb-1">Numeric Summary</h4>
            <div class="grid grid-cols-4 gap-2 text-center text-xs">
              <div class="glass-card p-2 rounded-lg"><span class="text-gray-400 text-[10px]">Min</span><p class="font-bold text-gray-200">${col.numeric_stats.min}</p></div>
              <div class="glass-card p-2 rounded-lg"><span class="text-gray-400 text-[10px]">Max</span><p class="font-bold text-gray-200">${col.numeric_stats.max}</p></div>
              <div class="glass-card p-2 rounded-lg"><span class="text-gray-400 text-[10px]">Mean</span><p class="font-bold text-gray-200">${col.numeric_stats.mean}</p></div>
              <div class="glass-card p-2 rounded-lg"><span class="text-gray-400 text-[10px]">Median</span><p class="font-bold text-gray-200">${col.numeric_stats.median}</p></div>
            </div>
          </div>
        `;
      }

      if (col.top_values && col.top_values.length > 0) {
        html += `
          <div class="mt-3">
            <h4 class="text-xs font-semibold text-gray-400 uppercase mb-1">Top Frequent Values</h4>
            <div class="space-y-1.5">
              ${col.top_values.map(v => `
                <div class="flex items-center justify-between text-xs glass-card px-3 py-1.5 rounded-lg">
                  <span class="font-mono text-gray-300 truncate max-w-[200px]">${v.value}</span>
                  <span class="text-indigo-400 font-medium">${v.count} (${v.percentage}%)</span>
                </div>
              `).join('')}
            </div>
          </div>
        `;
      }

      body.innerHTML = html;
      document.getElementById('dist-modal').classList.remove('hidden');
    }

    function closeDistModal() {
      document.getElementById('dist-modal').classList.add('hidden');
    }

    async function generatePlan() {
      if (!currentSessionId) {
        showToast('Please profile a dataset first.', true);
        switchTab('profile');
        return;
      }
      const provider = document.getElementById('llm-provider-select').value;
      const model = document.getElementById('llm-model-input').value;
      const baseUrl = document.getElementById('llm-base-url').value;
      const apiKey = document.getElementById('llm-api-key').value;

      const btn = document.getElementById('btn-generate-plan');
      btn.textContent = '⏳ Asking LLM for Cleaning Plan...';
      btn.disabled = true;

      try {
        const res = await fetch('/api/plan', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            session_id: currentSessionId,
            provider,
            model,
            base_url: baseUrl || null,
            api_key: apiKey || null,
          })
        });
        const data = await res.json();
        if (!res.ok) throw new Error(data.detail || 'Plan generation failed');

        currentActions = data.actions;
        document.getElementById('plan-summary-text').textContent = data.summary;

        const container = document.getElementById('actions-container');
        container.innerHTML = '';

        if (currentActions.length === 0) {
          container.innerHTML = '<div class="p-4 bg-gray-900 rounded-xl text-xs text-gray-400">No actions recommended. Dataset is clean!</div>';
        } else {
          currentActions.forEach(act => {
            const card = document.createElement('div');
            card.className = 'glass-card p-4 rounded-xl flex items-start space-x-3 transition hover:border-gray-700';
            card.innerHTML = `
              <input type="checkbox" id="action-chk-${act.id}" checked class="mt-1 w-4 h-4 text-indigo-600 rounded bg-gray-900 border-gray-700 focus:ring-0 cursor-pointer">
              <div class="flex-1 space-y-1">
                <div class="flex items-center space-x-2 flex-wrap gap-1">
                  <span class="px-2 py-0.5 rounded text-xs font-semibold bg-indigo-950 text-indigo-300 border border-indigo-800">${act.action}</span>
                  ${act.column ? `<span class="px-2 py-0.5 rounded text-xs bg-gray-900 text-gray-300 font-mono">${act.column}</span>` : ''}
                  <span class="text-[11px] text-gray-500 font-mono">${JSON.stringify(act.params)}</span>
                </div>
                <p class="text-xs text-gray-400">${act.reasoning}</p>
              </div>
            `;
            container.appendChild(card);
          });
        }
        document.getElementById('plan-section').classList.remove('hidden');
        showToast(`Cleaning plan generated with ${currentActions.length} action(s)`);
      } catch (err) {
        showToast(err.message, true);
      } finally {
        btn.textContent = '🤖 Generate Cleaning Plan (Privacy-Preserved)';
        btn.disabled = false;
      }
    }

    function toggleAllApprovals(checked) {
      currentActions.forEach(act => {
        const el = document.getElementById(`action-chk-${act.id}`);
        if (el) el.checked = checked;
      });
    }

    async function executeCleaning() {
      const approvedIds = currentActions
        .filter(act => {
          const el = document.getElementById(`action-chk-${act.id}`);
          return el && el.checked;
        })
        .map(act => act.id);

      const btn = document.getElementById('btn-execute-clean');
      btn.textContent = '⏳ Executing Approved Cleaning...';
      btn.disabled = true;

      try {
        const res = await fetch('/api/clean', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            session_id: currentSessionId,
            approved_action_ids: approvedIds,
          })
        });
        const data = await res.json();
        if (!res.ok) throw new Error(data.detail || 'Cleaning execution failed');

        renderDiffView(data);
        switchTab('diff');
        showToast('Dataset cleaned successfully!');
      } catch (err) {
        showToast(err.message, true);
      } finally {
        btn.textContent = '🚀 Execute Approved Cleaning Plan';
        btn.disabled = false;
      }
    }

    function renderDiffView(data) {
      if (!data || !data.diff_summary) return;

      document.getElementById('diff-rows-delta').textContent = `${data.diff_summary.rows_before} ➔ ${data.diff_summary.rows_after}`;
      document.getElementById('diff-modified-cells').textContent = data.diff_summary.modified_cells_count.toLocaleString();
      document.getElementById('diff-missing-delta').textContent = `${data.diff_summary.total_missing_before} ➔ ${data.diff_summary.total_missing_after}`;

      // Checkpoint timeline
      const timeline = document.getElementById('checkpoints-timeline');
      timeline.innerHTML = '';
      (data.checkpoints || []).forEach(cp => {
        const pill = document.createElement('span');
        pill.className = 'px-2 py-0.5 rounded text-[11px] bg-gray-900 border border-gray-800 text-gray-300 whitespace-nowrap';
        pill.textContent = cp.step === 0 ? 'Step 0 (Original)' : `Step ${cp.step}: ${cp.action_name}`;
        timeline.appendChild(pill);
      });

      // Diff table header
      const thead = document.getElementById('diff-table-header');
      thead.innerHTML = '<th class="px-3 py-2">#</th>';
      const cols = data.columns || [];
      cols.forEach(col => {
        const th = document.createElement('th');
        th.className = 'px-3 py-2 font-mono whitespace-nowrap';
        th.textContent = col;
        thead.appendChild(th);
      });

      // Diff table body
      const tbody = document.getElementById('diff-table-body');
      tbody.innerHTML = '';
      const diffRows = data.diff_table || [];
      diffRows.forEach(r => {
        const tr = document.createElement('tr');
        tr.className = r.status === 'modified' ? 'bg-emerald-950/20' : (r.status === 'dropped' ? 'bg-rose-950/20' : '');

        let rowHtml = `<td class="px-3 py-1.5 text-gray-500">${r.row_index}</td>`;
        cols.forEach(col => {
          const cell = (r.cells && r.cells[col]) ? r.cells[col] : { original: '', cleaned: '', changed: false };
          if (cell.changed) {
            rowHtml += `<td class="px-3 py-1.5 cell-modified whitespace-nowrap" title="Original: ${cell.original !== null ? cell.original : 'NaN'}">${cell.cleaned !== null ? cell.cleaned : 'NaN'}</td>`;
          } else {
            rowHtml += `<td class="px-3 py-1.5 text-gray-300 whitespace-nowrap">${cell.cleaned !== null ? cell.cleaned : ''}</td>`;
          }
        });
        tr.innerHTML = rowHtml;
        tbody.appendChild(tr);
      });
    }

    async function undoStep() {
      if (!currentSessionId) return;
      try {
        const res = await fetch('/api/session/undo', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ session_id: currentSessionId })
        });
        const data = await res.json();
        if (data.status === 'success') {
          showToast(data.message);
          renderDiffView(data);
        } else {
          showToast(data.message, true);
        }
      } catch (err) {
        showToast(err.message, true);
      }
    }

    async function redoStep() {
      if (!currentSessionId) return;
      try {
        const res = await fetch('/api/session/redo', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ session_id: currentSessionId })
        });
        const data = await res.json();
        if (data.status === 'success') {
          showToast(data.message);
          renderDiffView(data);
        } else {
          showToast(data.message, true);
        }
      } catch (err) {
        showToast(err.message, true);
      }
    }

    async function rollbackAll() {
      if (!currentSessionId || !confirm('Revert all actions back to original dataset?')) return;
      try {
        const res = await fetch('/api/session/rollback', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ session_id: currentSessionId })
        });
        const data = await res.json();
        showToast(data.message);
        renderDiffView(data);
      } catch (err) {
        showToast(err.message, true);
      }
    }

    async function runBenchmarkEvaluation() {
      if (!currentSessionId) {
        showToast('Please profile and clean a dataset first.', true);
        return;
      }
      const gtPath = document.getElementById('eval-gt-path').value;
      const btn = document.getElementById('btn-run-eval');
      btn.textContent = '⏳ Evaluating...';
      btn.disabled = true;

      try {
        const res = await fetch('/api/evaluate', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            session_id: currentSessionId,
            ground_truth_path: gtPath,
          })
        });
        const data = await res.json();
        if (!res.ok) throw new Error(data.detail || 'Evaluation failed');

        const ov = data.overall;
        document.getElementById('eval-precision').textContent = `${(ov.precision * 100).toFixed(1)}%`;
        document.getElementById('eval-recall').textContent = `${(ov.recall * 100).toFixed(1)}%`;
        document.getElementById('eval-f1').textContent = `${(ov.f1 * 100).toFixed(1)}%`;
        document.getElementById('eval-acc-delta').textContent = `+${(ov.accuracy_delta * 100).toFixed(1)}%`;

        document.getElementById('eval-tp').textContent = ov.true_positives;
        document.getElementById('eval-fp').textContent = ov.false_positives;
        document.getElementById('eval-fn').textContent = ov.false_negatives;
        document.getElementById('eval-tn').textContent = ov.true_negatives;

        document.getElementById('eval-results-card').classList.remove('hidden');
        showToast('Quality benchmark evaluation complete!');
      } catch (err) {
        showToast(err.message, true);
      } finally {
        btn.textContent = 'Evaluate Quality Scorecard';
        btn.disabled = false;
      }
    }

    function downloadCleanedCsv() {
      if (!currentSessionId) return;
      window.location.href = `/api/download/cleaned?session_id=${currentSessionId}`;
    }

    function downloadReportJson() {
      if (!currentSessionId) return;
      window.location.href = `/api/download/report?session_id=${currentSessionId}`;
    }
  </script>
</body>
</html>
"""


@app.get("/", response_class=HTMLResponse)
def home_page():
    """Serve the public-facing DataRefine homepage with no-cache headers."""
    index_path = os.path.join(STATIC_DIR, "index.html")
    if os.path.exists(index_path):
        with open(index_path, "r", encoding="utf-8") as f:
            content = f.read()
    else:
        content = DASHBOARD_HTML
    return HTMLResponse(
        content=content,
        status_code=200,
        headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
    )


@app.get("/app", response_class=HTMLResponse)
@app.get("/app/review", response_class=HTMLResponse)
@app.get("/app/results", response_class=HTMLResponse)
@app.get("/ui", response_class=HTMLResponse)
def workspace_page():
    """Serve the DataRefine application workspace with no-cache headers."""
    app_path = os.path.join(STATIC_DIR, "app.html")
    if os.path.exists(app_path):
        with open(app_path, "r", encoding="utf-8") as f:
            content = f.read()
    else:
        content = DASHBOARD_HTML
    return HTMLResponse(
        content=content,
        status_code=200,
        headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
    )


@app.get("/robots.txt", include_in_schema=False)
def serve_robots_txt():
    """Serve robots.txt for search engine crawlers (L1)."""
    p = BASE_DIR / "static" / "robots.txt"
    if p.exists():
        return FileResponse(p, media_type="text/plain")
    return Response("User-agent: *\nAllow: /\nDisallow: /api/\n", media_type="text/plain")


@app.get("/sitemap.xml", include_in_schema=False)
def serve_sitemap_xml():
    """Serve sitemap.xml for search engine indexing (L1)."""
    p = BASE_DIR / "static" / "sitemap.xml"
    if p.exists():
        return FileResponse(p, media_type="application/xml")
    return Response('<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"><url><loc>/</loc></url></urlset>', media_type="application/xml")


@app.exception_handler(404)
async def custom_404_handler(request: Request, exc):
    """Clean, branded 404 page for unknown routes, returning JSON for API requests."""
    if request.url.path.startswith("/api/"):
        detail = getattr(exc, "detail", "Not Found")
        return JSONResponse(status_code=404, content={"detail": detail})
    return HTMLResponse(
        content="""<!DOCTYPE html>
<html lang="en" class="dark">
<head>
  <meta charset="UTF-8">
  <title>404 — Page Not Found | DataRefine</title>
  <script src="https://cdn.tailwindcss.com"></script>
</head>
<body class="bg-[#090a0f] text-zinc-300 min-h-screen flex items-center justify-center p-6 font-sans">
  <div class="max-w-md w-full bg-[#11141e] border border-[#1f2536] rounded-xl p-8 text-center space-y-4">
    <span class="text-xs font-mono text-blue-500 uppercase font-semibold">404 Error</span>
    <h1 class="text-xl font-bold text-white">Page Not Found</h1>
    <p class="text-xs text-zinc-400">The route you requested does not exist in DataRefine.</p>
    <div class="pt-2 flex justify-center space-x-3">
      <a href="/" class="px-4 py-2 rounded-lg bg-[#171c28] border border-[#1f2536] hover:bg-zinc-800 text-xs font-medium text-zinc-200 transition">Homepage</a>
      <a href="/app" class="px-4 py-2 rounded-lg bg-blue-600 hover:bg-blue-500 text-xs font-medium text-white transition">Workspace</a>
    </div>
  </div>
</body>
</html>""",
        status_code=404,
    )


def main():
    import argparse
    import uvicorn

    default_host = os.getenv("HOST", "127.0.0.1")
    default_port = int(os.getenv("PORT", "8000"))

    parser = argparse.ArgumentParser(description="AI Data Cleaner Web Dashboard & API Server")
    parser.add_argument("--host", default=default_host, help=f"Server host (default: {default_host})")
    parser.add_argument("--port", type=int, default=default_port, help=f"Server port (default: {default_port})")
    args = parser.parse_args()

    print(f"\n=======================================================")
    print(f"  DataRefine — Data Quality & Cleaning Studio")
    print(f"  Running at: http://{args.host}:{args.port}")
    print(f"=======================================================")
    uvicorn.run(
        "server:app",
        host=args.host,
        port=args.port,
        reload=False,
        proxy_headers=True,
        forwarded_allow_ips="*",
        server_header=False,
    )


if __name__ == "__main__":
    main()
