"""
Groww Trading API
=================
FastAPI application for interacting with the Groww trading platform.
"""

from __future__ import annotations

import contextvars
import logging
import logging.handlers
import math
import os
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone, date
from typing import Optional, List

import pyotp
import requests
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request, Security, status
from fastapi.responses import JSONResponse
from fastapi.security.api_key import APIKeyHeader
from pydantic import BaseModel, Field, field_validator

from growwapi import GrowwAPI
from growwapi.groww.exceptions import GrowwAPIRateLimitException

_ENV_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
load_dotenv(_ENV_PATH)

# ---------------------------------------------------------------------------
# Logging setup
# ---------------------------------------------------------------------------
_IS_LAMBDA = bool(os.environ.get("AWS_LAMBDA_FUNCTION_NAME"))

# ContextVar carries the current request's correlation ID into every log line,
# including lines emitted by helpers called from route handlers.
_request_id_var: contextvars.ContextVar[str] = contextvars.ContextVar(
    "request_id", default="-"
)

_log_formatter = logging.Formatter(
    "%(asctime)s - %(name)s - %(levelname)s - [%(request_id)s] %(message)s"
)

_root_logger = logging.getLogger()
_root_logger.setLevel(logging.INFO)

def _has_handler(logger: logging.Logger, *, handler_type: type, target_name: str | None = None) -> bool:
    normalized_target = os.path.abspath(target_name) if target_name else None
    for handler in logger.handlers:
        if not isinstance(handler, handler_type):
            continue
        if normalized_target is None:
            return True
        handler_target = getattr(handler, "baseFilename", None)
        if handler_target and os.path.abspath(handler_target) == normalized_target:
            return True
    return False


if not _has_handler(_root_logger, handler_type=logging.StreamHandler):
    _stream_handler = logging.StreamHandler()
    _stream_handler.setFormatter(_log_formatter)
    _root_logger.addHandler(_stream_handler)

# On Lambda stdout → CloudWatch; skip the rotating file handler.
# Locally write to /tmp/app.log so the path is always writable.
if not _IS_LAMBDA and not _has_handler(
    _root_logger,
    handler_type=logging.handlers.RotatingFileHandler,
    target_name="/tmp/app.log",
):
    _file_handler = logging.handlers.RotatingFileHandler(
        "/tmp/app.log",
        maxBytes=5 * 1024 * 1024,
        backupCount=3,
        encoding="utf-8",
    )
    _file_handler.setFormatter(_log_formatter)
    _root_logger.addHandler(_file_handler)

# Inject request_id from the ContextVar into every log record, but only once.
_current_factory = logging.getLogRecordFactory()
if not getattr(_current_factory, "_groww_request_id_wrapped", False):
    _old_factory = _current_factory

    def _record_factory(*args, **kwargs):
        record = _old_factory(*args, **kwargs)
        record.request_id = _request_id_var.get()
        return record

    _record_factory._groww_request_id_wrapped = True
    logging.setLogRecordFactory(_record_factory)

logger = logging.getLogger(__name__)

# Module-level thread pool — created once, reused across Lambda warm invocations.
# max_workers=5 balances parallelism against Lambda's single-vCPU constraint and
# avoids all threads piling up on the token-refresh lock simultaneously.
_executor = ThreadPoolExecutor(max_workers=5)

# ---------------------------------------------------------------------------
# Indian NSE trading holidays (update annually)
# ---------------------------------------------------------------------------
# Source: NSE circular — add/remove dates each year as published.
_NSE_HOLIDAYS_2026: set[date] = {
    date(2026, 1, 26),   # Republic Day
    date(2026, 3, 2),    # Mahashivratri
    date(2026, 3, 25),   # Holi
    date(2026, 4, 2),    # Ram Navami
    date(2026, 4, 3),    # Good Friday
    date(2026, 4, 14),   # Dr. Ambedkar Jayanti
    date(2026, 5, 1),    # Maharashtra Day
    date(2026, 8, 15),   # Independence Day
    date(2026, 10, 2),   # Gandhi Jayanti
    date(2026, 10, 21),  # Diwali (Laxmi Pujan) — tentative
    date(2026, 10, 22),  # Diwali (Balipratipada) — tentative
    date(2026, 11, 4),   # Guru Nanak Jayanti — tentative
    date(2026, 12, 25),  # Christmas
}

_NSE_HOLIDAYS_2025: set[date] = {
    date(2025, 1, 26),
    date(2025, 2, 26),
    date(2025, 3, 14),
    date(2025, 3, 31),
    date(2025, 4, 10),
    date(2025, 4, 14),
    date(2025, 4, 18),
    date(2025, 5, 1),
    date(2025, 8, 15),
    date(2025, 10, 2),
    date(2025, 10, 20),
    date(2025, 10, 21),
    date(2025, 11, 5),
    date(2025, 12, 25),
}

_ALL_NSE_HOLIDAYS: set[date] = _NSE_HOLIDAYS_2025 | _NSE_HOLIDAYS_2026

# ---------------------------------------------------------------------------
# Ticker validation
# ---------------------------------------------------------------------------
_TICKER_RE = re.compile(r"^[A-Z0-9\-&]{1,20}$")


def normalise_ticker(ticker: str) -> str:
    """Strip leading 'NSE:' prefix and validate the ticker format."""
    clean = ticker.removeprefix("NSE:").strip().upper()
    if not _TICKER_RE.match(clean):
        raise HTTPException(
            status_code=400,
            detail=f"Invalid ticker format: '{ticker}'. Must be 1–20 uppercase letters/digits/hyphens.",
        )
    return clean


# ---------------------------------------------------------------------------
# Tick-size adjustment
# ---------------------------------------------------------------------------
def adjust_to_tick_size(price: float, round_down: bool = False) -> float:
    """Adjust price to the nearest valid NSE tick size.

    Args:
        price: The price to adjust.
        round_down: If True, floor to the nearest valid tick (conservative for stop-loss).
    """
    if price < 250:
        tick_size = 0.01
    elif price <= 1000:
        tick_size = 0.05
    elif price <= 5000:
        tick_size = 0.10
    elif price <= 10000:
        tick_size = 0.50
    elif price <= 20000:
        tick_size = 1.00
    else:
        tick_size = 5.00

    if round_down:
        adjusted = math.floor(price / tick_size) * tick_size
    else:
        adjusted = round(price / tick_size) * tick_size

    if tick_size < 1:
        decimal_places = len(str(tick_size).split(".")[-1]) if "." in str(tick_size) else 0
        adjusted = round(adjusted, decimal_places)

    return adjusted


# ---------------------------------------------------------------------------
# Service-level API key authentication
# ---------------------------------------------------------------------------
_SERVICE_API_KEY = os.getenv("SERVICE_API_KEY", "")

_api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)


async def verify_service_api_key(api_key: Optional[str] = Security(_api_key_header)):
    """FastAPI dependency that validates the X-API-Key header."""
    if not _SERVICE_API_KEY:
        # Warn loudly — every request gets through unauthenticated
        logger.warning(
            "SERVICE_API_KEY is not set. All endpoints are publicly accessible! "
            "Set SERVICE_API_KEY in your environment to enable authentication."
        )
        return
    if api_key != _SERVICE_API_KEY:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid or missing X-API-Key header.",
        )


# ---------------------------------------------------------------------------
# FastAPI application
# ---------------------------------------------------------------------------
app = FastAPI(
    title="Groww Trading API",
    version="2.1.0",
    description="Enhanced Trading API with portfolio management",
    dependencies=[Security(verify_service_api_key)],
)


# ---------------------------------------------------------------------------
# Request/response logging middleware with correlation ID
# ---------------------------------------------------------------------------
@app.middleware("http")
async def log_requests(request: Request, call_next):
    request_id = request.headers.get("X-Request-ID") or str(uuid.uuid4())
    # Set the ContextVar so ALL log lines emitted during this request
    # (including from helpers and thread-pool workers) carry the same ID.
    token = _request_id_var.set(request_id)
    request.state.request_id = request_id

    start = time.monotonic()
    logger.info("%s %s", request.method, request.url.path)

    try:
        response = await call_next(request)
        elapsed_ms = (time.monotonic() - start) * 1000
        logger.info(
            "%s %s → %d (%.1f ms)",
            request.method,
            request.url.path,
            response.status_code,
            elapsed_ms,
        )
        response.headers["X-Request-ID"] = request_id
        return response
    finally:
        _request_id_var.reset(token)


# ---------------------------------------------------------------------------
# GrowwState — token management
# ---------------------------------------------------------------------------
class GrowwState:
    def __init__(self):
        load_dotenv()
        try:
            self.api_key = os.environ["API_KEY"]
            self.totp_secret = os.environ["TOTP_SECRET"]
            self.push_token = os.environ["PUSH_TOKEN"]
        except KeyError as e:
            logger.error("Missing required environment variable: %s", e)
            raise SystemExit(1)

        # Log only a static confirmation — never log actual key material
        logger.info("API_KEY loaded successfully.")
        logger.info("TOTP_SECRET loaded.")
        logger.info("PUSH_TOKEN loaded.")

        if not _SERVICE_API_KEY:
            logger.warning(
                "SERVICE_API_KEY is not configured. "
                "All API endpoints are publicly accessible!"
            )

        self.totp_gen = pyotp.TOTP(self.totp_secret)
        self._access_token: Optional[str] = None
        # /tmp is the only writable directory on Lambda
        self.cache_file = "/tmp/.groww_cache.json"
        # RLock (re-entrant) prevents deadlock if refresh_token is called
        # from within a call stack that already holds the lock.
        self._lock = threading.RLock()
        self._auth_cooldown_until: float = 0.0
        self._last_auth_error: Optional[str] = None
        self.auth_cooldown_seconds = int(
            os.getenv("GROWW_AUTH_COOLDOWN_SECONDS", "300") or 300
        )

        self._load_cache()

    # ------------------------------------------------------------------
    # Token property
    # ------------------------------------------------------------------
    @property
    def access_token(self) -> str:
        if self._access_token is None:
            self.refresh_token()
        return self._access_token  # type: ignore[return-value]

    @access_token.setter
    def access_token(self, value: str):
        self._access_token = value

    # ------------------------------------------------------------------
    # Cache helpers
    # ------------------------------------------------------------------
    def _load_cache(self):
        import json

        if os.path.exists(self.cache_file):
            try:
                with open(self.cache_file, "r") as f:
                    cache = json.load(f)
                    self._access_token = cache.get("access_token")
                    logger.info("Loaded access token from cache.")
            except Exception as e:
                logger.warning("Failed to load token from cache: %s", e)

    def _save_cache(self):
        import json

        try:
            with open(self.cache_file, "w") as f:
                json.dump(
                    {
                        "access_token": self._access_token,
                        "updated_at": _utcnow(),
                    },
                    f,
                )
            # Restrict permissions so only the owner can read the token file
            try:
                os.chmod(self.cache_file, 0o600)
            except OSError:
                pass  # Windows — chmod is a no-op; acceptable
            logger.info("Saved access token to cache.")
        except Exception as e:
            logger.warning("Failed to save token to cache: %s", e)

    # ------------------------------------------------------------------
    # Token refresh
    # ------------------------------------------------------------------
    def refresh_token(self, current_token: Optional[str] = None) -> str:
        with self._lock:
            # Another thread may have already refreshed it
            if current_token and self._access_token != current_token:
                logger.info("Access token already refreshed by another thread.")
                return self._access_token  # type: ignore[return-value]

            now = time.time()
            if self._auth_cooldown_until and now < self._auth_cooldown_until:
                remaining = max(1, int(math.ceil(self._auth_cooldown_until - now)))
                raise HTTPException(
                    status_code=429,
                    detail=f"Groww auth cooldown active. Retry in {remaining}s.",
                )

            logger.info("Refreshing access token…")
            totp = self.totp_gen.now()
            try:
                self._access_token = GrowwAPI.get_access_token(self.api_key, totp)
                logger.info("Access token refreshed successfully.")
                self._auth_cooldown_until = 0.0
                self._last_auth_error = None
                self._save_cache()
            except GrowwAPIRateLimitException:
                logger.error("Groww API rate limit exceeded during token refresh.")
                self._auth_cooldown_until = time.time() + self.auth_cooldown_seconds
                self._last_auth_error = "Groww API rate limit exceeded"
                raise HTTPException(
                    status_code=429,
                    detail="Groww API rate limit exceeded. Please wait.",
                )
            except Exception as e:
                logger.error("Token refresh failed: %s", e)
                self._auth_cooldown_until = time.time() + min(60, self.auth_cooldown_seconds)
                self._last_auth_error = str(e)
                raise
            return self._access_token  # type: ignore[return-value]


# ---------------------------------------------------------------------------
# Auth-failure detection
# ---------------------------------------------------------------------------
def _is_auth_failure(exc: Exception) -> bool:
    text = str(exc or "").lower()
    return (
        "authentication failed" in text
        or "expired or is invalid" in text
        or ("token" in text and "invalid" in text)
    )


# ---------------------------------------------------------------------------
# Groww call wrapper — handles token refresh transparently
# ---------------------------------------------------------------------------
def _run_groww_call(fn, *, allow_refresh: bool = True):
    """Execute *fn(GrowwAPI)* with automatic token refresh on auth failure."""
    try:
        return fn(GrowwAPI(groww_state.access_token))
    except HTTPException:
        raise
    except Exception as exc:
        if not allow_refresh or not _is_auth_failure(exc):
            raise

        current_token = groww_state._access_token
        groww_state.refresh_token(current_token)

        try:
            return fn(GrowwAPI(groww_state.access_token))
        except HTTPException:
            raise
        except Exception as retry_exc:
            if _is_auth_failure(retry_exc):
                raise HTTPException(
                    status_code=401,
                    detail="Authentication failed after token refresh.",
                )
            raise


# ---------------------------------------------------------------------------
# UTC timestamp helper
# ---------------------------------------------------------------------------
def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# Push notification helper
# ---------------------------------------------------------------------------
def send_push_notification(title: str, message: str, *, raise_on_error: bool = False):
    """Send a Pushbullet note notification.

    Args:
        title: Notification title.
        message: Notification body.
        raise_on_error: If True, re-raise network errors to the caller.
    """
    url = "https://api.pushbullet.com/v2/pushes"
    headers = {
        "Access-Token": groww_state.push_token,
        "Content-Type": "application/json",
    }
    payload = {"type": "note", "title": title, "body": message}

    try:
        response = requests.post(url, headers=headers, json=payload, timeout=10)
        response.raise_for_status()
        logger.info("Push notification sent: %s", title)
    except requests.exceptions.RequestException as e:
        logger.error("Failed to send push notification '%s': %s", title, e)
        if raise_on_error:
            raise


# ---------------------------------------------------------------------------
# Helpers: fetch orders (handles pagination and segments)
# ---------------------------------------------------------------------------
def _normalize_order_segment(segment: Optional[str]) -> Optional[str]:
    raw = str(segment or "").strip().upper()
    if not raw:
        return None
    if raw in {"CASH", "MTF"}:
        return raw
    raise HTTPException(status_code=400, detail="segment must be CASH or MTF")


def _extract_order_list(payload: dict | None) -> list:
    if not isinstance(payload, dict):
        return []
    return list(payload.get("order_list") or payload.get("orders") or [])


def _filter_orders_by_product(orders: list, segment: Optional[str]) -> list:
    resolved_segment = _normalize_order_segment(segment)
    if resolved_segment == "MTF":
        return [
            order
            for order in orders
            if str(order.get("product") or "").upper().strip() == "MTF"
        ]
    return list(orders)


def _fetch_orders_page(groww: GrowwAPI, segment: Optional[str], page: int = 0, page_size: int = 100) -> list:
    resolved_segment = _normalize_order_segment(segment)
    upstream_segment = groww.SEGMENT_CASH
    resp = groww.get_order_list(segment=upstream_segment, page=page, page_size=page_size)
    orders = _extract_order_list(resp)
    return _filter_orders_by_product(orders, resolved_segment)


def _fetch_all_orders(groww: GrowwAPI, page_size: int = 100, segment: Optional[str] = None) -> list:
    """Fetch all orders across pages and optional segments."""
    all_orders: list = []
    seen_ids: set[str] = set()

    page = 0
    while True:
        resp = groww.get_order_list(segment=groww.SEGMENT_CASH, page=page, page_size=page_size)
        raw_orders = _extract_order_list(resp)
        if not raw_orders:
            break
        orders = _filter_orders_by_product(raw_orders, segment)
        for order in orders:
            oid = str(order.get("groww_order_id") or "").strip()
            if oid and oid in seen_ids:
                continue
            if oid:
                seen_ids.add(oid)
            all_orders.append(order)
        if len(raw_orders) < page_size:
            break
        page += 1
    return all_orders


# ---------------------------------------------------------------------------
# Initialize global state (done once at startup)
# ---------------------------------------------------------------------------
groww_state = GrowwState()

# ---------------------------------------------------------------------------
# Pydantic models
# ---------------------------------------------------------------------------

class OrderRequest(BaseModel):
    ticker: str
    quantity: int = Field(..., gt=0)
    transaction_type: str
    price: Optional[float] = Field(None, gt=0)
    source: Optional[str] = "api"

    @field_validator("transaction_type")
    @classmethod
    def validate_transaction_type(cls, v: str) -> str:
        v = v.upper()
        if v not in ("BUY", "SELL"):
            raise ValueError("transaction_type must be 'BUY' or 'SELL'")
        return v


class StockQuote(BaseModel):
    ticker: str


class PortfolioHolding(BaseModel):
    ticker: Optional[str]
    exchange: str
    quantity: int
    product: str
    entry_price: float
    entry_value: float
    current_price: Optional[float]
    current_value: Optional[float]
    unrealised_pnl: Optional[float]
    unrealised_pnl_pct: Optional[float]
    realised_pnl: float
    credit_quantity: int
    carry_forward_quantity: int


class PortfolioResponse(BaseModel):
    status: str
    holdings: List[PortfolioHolding]
    total_holdings: int
    total_entry_value: float
    total_current_value: Optional[float]
    total_unrealised_pnl: Optional[float]
    timestamp: str


class OrderHistoryResponse(BaseModel):
    orders: List[dict]
    total_orders: int
    timestamp: str


class GTTOrderRequest(BaseModel):
    ticker: str
    quantity: int = Field(..., gt=0)
    transaction_type: str
    trigger_price: float = Field(..., gt=0)
    limit_price: Optional[float] = Field(None, gt=0)
    source: Optional[str] = "api"

    @field_validator("transaction_type")
    @classmethod
    def validate_transaction_type(cls, v: str) -> str:
        v = v.upper()
        if v not in ("BUY", "SELL"):
            raise ValueError("transaction_type must be 'BUY' or 'SELL'")
        return v


class GTTOrderUpdate(BaseModel):
    ticker: str
    quantity: Optional[int] = Field(None, gt=0)
    trigger_price: Optional[float] = Field(None, gt=0)
    limit_price: Optional[float] = Field(None, gt=0)
    # transaction_type intentionally removed — not used in modify and was misleadingly required
    source: Optional[str] = "api"


class StopLossOrderRequest(BaseModel):
    ticker: str
    quantity: int = Field(..., gt=0)
    stop_loss_price: float = Field(..., gt=0)
    limit_price: Optional[float] = Field(None, gt=0)
    source: Optional[str] = "api"


class StopLossOrderUpdate(BaseModel):
    ticker: str
    quantity: Optional[int] = Field(None, gt=0)
    stop_loss_price: Optional[float] = Field(None, gt=0)
    limit_price: Optional[float] = Field(None, gt=0)
    source: Optional[str] = "api"


class ModifyStopLossMTFOrder(BaseModel):
    trigger_price: float = Field(..., gt=0)
    source: Optional[str] = "api"


class MTFOrderWithProtection(BaseModel):
    ticker: str
    quantity: int = Field(..., gt=0)
    buy_price: float = Field(..., gt=0)
    target_percent: float = Field(..., gt=0)
    stop_loss_percent: float = Field(..., gt=0, lt=100)
    product_type: str = "MTF"
    source: Optional[str] = "api"

    @field_validator("product_type")
    @classmethod
    def validate_product_type(cls, v: str) -> str:
        v = v.upper()
        if v not in ("MTF", "CNC", "MIS"):
            raise ValueError("product_type must be 'MTF', 'CNC', or 'MIS'")
        return v


# ---------------------------------------------------------------------------
# Root / utility endpoints
# ---------------------------------------------------------------------------

@app.get("/")
def read_root():
    logger.info("GET / called")
    return {
        "message": "Welcome to Groww Trading API",
        "version": "2.1.0",
        "status": "active",
        "token_cached": bool(groww_state._access_token),
    }


@app.get("/hello")
def read_hello():
    return {"message": "Hello from Groww Trading API"}


@app.get("/health")
def health_check():
    """Health check — attempts a lightweight LTP call with automatic token refresh."""
    try:
        if not groww_state._access_token:
            return {
                "status": "degraded",
                "timestamp": _utcnow(),
                "api_connection": "no_cached_token",
                "version": "2.1.0",
            }

        def _probe(groww):
            return groww.get_ltp(
                segment=groww.SEGMENT_CASH,
                exchange_trading_symbols="NSE_SBIN",
            )

        test_response = _run_groww_call(_probe)
        return {
            "status": "healthy",
            "timestamp": _utcnow(),
            "api_connection": "active" if test_response else "inactive",
            "version": "2.1.0",
        }
    except Exception as e:
        return {
            "status": "unhealthy",
            "timestamp": _utcnow(),
            "error": str(e),
            "last_auth_error": groww_state._last_auth_error,
            "version": "2.1.0",
        }


@app.get("/market-status")
def get_market_status():
    """Return current NSE market status, including holiday awareness."""
    try:
        import pytz

        ist = pytz.timezone("Asia/Kolkata")
        now = datetime.now(ist)
        today = now.date()
        current_time = now.time()

        from datetime import time as dtime

        market_open = dtime(9, 15)
        market_close = dtime(15, 30)

        is_weekday = now.weekday() < 5
        is_market_hours = market_open <= current_time <= market_close
        is_holiday = today in _ALL_NSE_HOLIDAYS

        if is_holiday:
            market_status = "CLOSED"
            reason = "NSE trading holiday"
        elif not is_weekday:
            market_status = "CLOSED"
            reason = "Weekend"
        elif not is_market_hours:
            market_status = "CLOSED"
            reason = "Outside market hours"
        else:
            market_status = "OPEN"
            reason = "Regular trading session"

        return {
            "status": market_status,
            "reason": reason,
            "current_time": now.strftime("%Y-%m-%d %H:%M:%S %Z"),
            "market_open": "09:15 IST",
            "market_close": "15:30 IST",
            "is_weekday": is_weekday,
            "is_holiday": is_holiday,
            "timezone": "Asia/Kolkata",
        }
    except Exception as e:
        raise HTTPException(
            status_code=500, detail=f"Error checking market status: {str(e)}"
        )


@app.post("/test-notification")
def test_notification(message: str = "Test notification from Groww API"):
    """Test push notification — raises on delivery failure."""
    try:
        send_push_notification(
            "Test Notification", message, raise_on_error=True
        )
        return {
            "status": "success",
            "message": "Notification sent successfully",
            "timestamp": _utcnow(),
        }
    except Exception as e:
        raise HTTPException(
            status_code=502, detail=f"Notification delivery failed: {str(e)}"
        )


# ---------------------------------------------------------------------------
# Stock quote endpoints
# ---------------------------------------------------------------------------

@app.get("/quote/{ticker}")
def get_stock_quote(ticker: str):
    """Get the current LTP for a single stock."""
    try:
        clean_ticker = normalise_ticker(ticker)

        ltp_response = _run_groww_call(
            lambda groww: groww.get_ltp(
                segment=groww.SEGMENT_CASH,
                exchange_trading_symbols=f"NSE_{clean_ticker}",
            )
        )

        ltp = ltp_response.get(f"NSE_{clean_ticker}")
        if ltp is None:
            raise HTTPException(
                status_code=404, detail=f"Quote not found for ticker: {ticker}"
            )

        quote_response = _run_groww_call(
            lambda groww: groww.get_quote(
                exchange=groww.EXCHANGE_NSE,
                segment=groww.SEGMENT_CASH,
                trading_symbol=clean_ticker,
            )
        )

        payload = dict(quote_response or {})
        payload.update({
            "ticker": clean_ticker,
            "exchange": "NSE",
            "ltp": payload.get("ltp", ltp),
            "timestamp": _utcnow(),
        })
        return payload
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=500, detail=f"Error fetching quote: {str(e)}"
        )


@app.get("/quotes")
def get_multiple_quotes(tickers: str):
    """Get LTPs for multiple stocks.

    Pass tickers as a comma-separated query parameter, e.g. ``?tickers=SBIN,RELIANCE,TCS``.
    """
    try:
        ticker_list = [t.strip() for t in tickers.split(",") if t.strip()]
        if not ticker_list:
            raise HTTPException(status_code=400, detail="No tickers provided.")

        clean_tickers = [normalise_ticker(t) for t in ticker_list]
        exchange_symbols = [f"NSE_{t}" for t in clean_tickers]

        ltp_response = _run_groww_call(
            lambda groww: groww.get_ltp(
                segment=groww.SEGMENT_CASH,
                exchange_trading_symbols=",".join(exchange_symbols),
            )
        )

        quotes = [
            {
                "ticker": ct,
                "exchange": "NSE",
                "ltp": ltp_response.get(f"NSE_{ct}"),
                "available": ltp_response.get(f"NSE_{ct}") is not None,
            }
            for ct in clean_tickers
        ]

        return {
            "quotes": quotes,
            "timestamp": _utcnow(),
            "total_requested": len(clean_tickers),
            "total_found": sum(1 for q in quotes if q["available"]),
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=500, detail=f"Error fetching quotes: {str(e)}"
        )


# ---------------------------------------------------------------------------
# Portfolio endpoints
# ---------------------------------------------------------------------------

@app.get("/portfolio", response_model=PortfolioResponse)
def get_portfolio():
    """Get current portfolio holdings with real-time P&L."""
    try:
        positions_response = _run_groww_call(
            lambda groww: groww.get_positions_for_user(segment=groww.SEGMENT_CASH)
        )
        positions = positions_response.get("positions", [])

        if not positions:
            return PortfolioResponse(
                status="success",
                holdings=[],
                total_holdings=0,
                total_entry_value=0.0,
                total_current_value=None,
                total_unrealised_pnl=None,
                timestamp=_utcnow(),
            )

        # Fetch current LTPs for all unique tickers in one API call
        unique_tickers = list({p.get("trading_symbol") for p in positions if p.get("trading_symbol")})
        exchange_symbols = [f"NSE_{t}" for t in unique_tickers]
        ltp_map: dict = {}
        try:
            ltp_response = _run_groww_call(
                lambda groww: groww.get_ltp(
                    segment=groww.SEGMENT_CASH,
                    exchange_trading_symbols=",".join(exchange_symbols),
                )
            )
            ltp_map = ltp_response or {}
        except Exception as ltp_err:
            logger.warning("Could not fetch LTPs for P&L calculation: %s", ltp_err)

        holdings: List[PortfolioHolding] = []
        total_entry_value = 0.0
        total_current_value = 0.0
        total_unrealised_pnl = 0.0
        has_ltp = bool(ltp_map)

        for pos in positions:
            quantity = pos.get("quantity", 0)
            entry_price = pos.get("net_price", 0.0)
            entry_value = quantity * entry_price
            realised_pnl = pos.get("realised_pnl", 0.0)
            symbol = pos.get("trading_symbol")

            current_price = ltp_map.get(f"NSE_{symbol}") if symbol else None
            current_value = (quantity * current_price) if current_price is not None else None
            unrealised_pnl = (current_value - entry_value) if current_value is not None else None
            unrealised_pnl_pct = (
                (unrealised_pnl / entry_value * 100) if (unrealised_pnl is not None and entry_value) else None
            )

            holdings.append(
                PortfolioHolding(
                    ticker=symbol,
                    exchange=pos.get("exchange", "NSE"),
                    quantity=quantity,
                    product=pos.get("product", "UNKNOWN"),
                    entry_price=entry_price,
                    entry_value=entry_value,
                    current_price=current_price,
                    current_value=current_value,
                    unrealised_pnl=unrealised_pnl,
                    unrealised_pnl_pct=unrealised_pnl_pct,
                    realised_pnl=realised_pnl,
                    credit_quantity=pos.get("credit_quantity", 0),
                    carry_forward_quantity=pos.get("net_carry_forward_quantity", 0),
                )
            )
            total_entry_value += entry_value
            if current_value is not None:
                total_current_value += current_value
                total_unrealised_pnl += unrealised_pnl  # type: ignore[operator]

        return PortfolioResponse(
            status="success",
            holdings=holdings,
            total_holdings=len(holdings),
            total_entry_value=total_entry_value,
            total_current_value=total_current_value if has_ltp else None,
            total_unrealised_pnl=total_unrealised_pnl if has_ltp else None,
            timestamp=_utcnow(),
        )

    except HTTPException:
        raise
    except Exception as e:
        import traceback
        error_trace = traceback.format_exc()
        logger.error(f"Recursion trace: {error_trace}")
        raise HTTPException(
            status_code=500, detail=f"Error fetching portfolio: {str(e)}"
        )


@app.get("/holdings")
def get_holdings():
    """Get raw holdings data from Groww."""
    try:
        holdings_response = _run_groww_call(
            lambda groww: groww.get_holdings_for_user()
        )
        holdings = holdings_response.get("holdings", [])
        return {
            "status": "success",
            "holdings": holdings,
            "total_holdings": len(holdings),
            "timestamp": _utcnow(),
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=500, detail=f"Error fetching holdings: {str(e)}"
        )


@app.get("/portfolio/positions")
def get_positions(segment: Optional[str] = None):
    """Get raw position data from Groww."""
    try:
        resolved_segment = _normalize_order_segment(segment)
        positions_response = _run_groww_call(
            lambda groww: groww.get_positions_for_user(segment=groww.SEGMENT_CASH)
        )
        positions = positions_response.get("positions", [])
        if resolved_segment == "MTF":
            positions = [
                pos
                for pos in positions
                if str(pos.get("product") or "").upper().strip() == "MTF"
            ]

        return {
            "status": "success",
            "positions": positions,
            "total_positions": len(positions),
            "segment": resolved_segment,
            "timestamp": _utcnow(),
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=500, detail=f"Error fetching positions: {str(e)}"
        )


@app.get("/margins/detail")
def get_margin_details():
    """Get raw margin details from Groww."""
    try:
        def _fetch_margin_details(groww: GrowwAPI):
            # Work around a recursion bug seen in some local growwapi builds
            # when calling get_available_margin_details() directly.
            response = requests.get(
                f"{groww.domain}/margins/detail/user",
                headers=GrowwAPI._build_headers(groww.token),
                timeout=30,
            )
            return groww._parse_response(response)

        payload = _run_groww_call(_fetch_margin_details)
        return {
            "status": "success",
            "data": payload,
            "timestamp": _utcnow(),
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=500, detail=f"Error fetching margins: {str(e)}"
        )


# ---------------------------------------------------------------------------
# Order management
# ---------------------------------------------------------------------------

def _build_order_params(
    groww: GrowwAPI,
    ticker: str,
    transaction_type: str,
    quantity: int,
    target_price: Optional[float],
    product,
):
    """Fetch LTP and determine order type/price. Returns (ltp, order_type, adjusted_price)."""
    ltp_response = groww.get_ltp(
        segment=groww.SEGMENT_CASH,
        exchange_trading_symbols=f"NSE_{ticker}",
    )
    ltp = ltp_response.get(f"NSE_{ticker}")
    if ltp is None:
        raise HTTPException(
            status_code=404, detail=f"LTP not available for ticker: {ticker}"
        )

    order_type = groww.ORDER_TYPE_LIMIT

    # A missing explicit price means the caller wants an immediate market
    # order. The local portfolio UI uses this path for quick buy/sell actions.
    if target_price is None:
        return ltp, groww.ORDER_TYPE_MARKET, None

    if transaction_type == "BUY":
        try:
            target_price = adjust_to_tick_size(target_price)
        except Exception:
            pass
        if ltp <= target_price:
            order_type = groww.ORDER_TYPE_MARKET
            target_price = None

    elif transaction_type == "SELL":
        try:
            target_price = adjust_to_tick_size(target_price)
        except Exception:
            pass
        if ltp >= target_price:
            order_type = groww.ORDER_TYPE_MARKET
            target_price = None

    return ltp, order_type, target_price


@app.post("/order")
def place_groww_order(req: OrderRequest):
    """Place a CNC (delivery) trading order."""

    ticker = normalise_ticker(req.ticker)
    transaction_type = req.transaction_type  # already validated by model

    def _place(groww: GrowwAPI):
        ltp, order_type, target_price = _build_order_params(
            groww, ticker, transaction_type, req.quantity, req.price, groww.PRODUCT_CNC
        )
        logger.info("LTP for %s = %.2f | source=%s", ticker, ltp, req.source)

        order_response = groww.place_order(
            trading_symbol=ticker,
            quantity=req.quantity,
            exchange=groww.EXCHANGE_NSE,
            segment=groww.SEGMENT_CASH,
            product=groww.PRODUCT_CNC,
            order_type=order_type,
            transaction_type=transaction_type,
            price=target_price,
            trigger_price=None,
            validity=groww.VALIDITY_DAY,
        )
        return order_response, ltp, order_type, target_price

    try:
        order_response, ltp, order_type, target_price = _run_groww_call(_place)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error placing order: {str(e)}")

    if order_response.get("groww_order_id") is not None:
        order_id = order_response["groww_order_id"]
        logger.info("Order placed: %s", order_id)
        return {
            "status": "success",
            "order_id": order_id,
            "ticker": ticker,
            "quantity": req.quantity,
            "transaction_type": transaction_type,
            "order_type": order_type,
            "price": target_price if target_price is not None else ltp,
            "ltp": ltp,
            "source": req.source,
            "timestamp": _utcnow(),
        }

    logger.error("Order placement failed: %s", order_response)
    raise HTTPException(
        status_code=502,
        detail={"message": "Order placement failed", "groww_response": order_response},
    )


@app.get("/orders", response_model=OrderHistoryResponse)
def get_order_list(segment: Optional[str] = None, page: Optional[int] = None, page_size: int = 100):
    """Fetch Groww orders with optional segment/page filters."""
    try:
        resolved_segment = _normalize_order_segment(segment)
        if page is None:
            orders = _run_groww_call(
                lambda groww: _fetch_all_orders(groww, page_size=page_size, segment=resolved_segment)
            )
        else:
            orders = _run_groww_call(
                lambda groww: _fetch_orders_page(groww, resolved_segment, page=int(page), page_size=page_size)
            )
        return OrderHistoryResponse(
            orders=orders,
            total_orders=len(orders),
            timestamp=_utcnow(),
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Error fetching orders: %s", e)
        raise HTTPException(status_code=500, detail="Failed to fetch orders.")


@app.get("/orders/{groww_order_id}")
def get_order_detail(groww_order_id: str):
    """Fetch details for a single order by ID."""
    try:
        return _run_groww_call(
            lambda groww: groww.get_order_detail(
                segment=groww.SEGMENT_CASH,
                groww_order_id=groww_order_id,
            )
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Error fetching order %s: %s", groww_order_id, e)
        raise HTTPException(status_code=500, detail="Failed to fetch order detail.")


# ---------------------------------------------------------------------------
# Stop-loss order endpoints
# ---------------------------------------------------------------------------

@app.post("/stop-loss/sell")
def place_stop_loss_sell_order(req: StopLossOrderRequest):
    """Place a stop-loss SELL order."""
    ticker = normalise_ticker(req.ticker)

    def _place(groww: GrowwAPI):
        ltp_response = groww.get_ltp(
            segment=groww.SEGMENT_CASH,
            exchange_trading_symbols=f"NSE_{ticker}",
        )
        ltp = ltp_response.get(f"NSE_{ticker}")
        if ltp is None:
            raise HTTPException(status_code=404, detail=f"Ticker not found: {ticker}")

        stop_loss_price = req.stop_loss_price
        used_ltp = False
        if stop_loss_price >= ltp:
            logger.warning(
                "Stop-loss price (%.2f) >= LTP (%.2f) for %s — capping at LTP.",
                stop_loss_price,
                ltp,
                ticker,
            )
            stop_loss_price = ltp
            used_ltp = True

        adjusted_sl = adjust_to_tick_size(stop_loss_price)
        adjusted_limit = adjust_to_tick_size(req.limit_price) if req.limit_price else None

        logger.info(
            "Stop-loss SELL %s | qty=%d | sl=%.2f | ltp=%.2f | source=%s",
            ticker, req.quantity, adjusted_sl, ltp, req.source,
        )

        resp = groww.place_order(
            trading_symbol=ticker,
            quantity=req.quantity,
            exchange=groww.EXCHANGE_NSE,
            segment=groww.SEGMENT_CASH,
            product=groww.PRODUCT_CNC,
            order_type=groww.ORDER_TYPE_STOP_LOSS,
            transaction_type="SELL",
            price=adjusted_limit,
            trigger_price=adjusted_sl,
            validity=groww.VALIDITY_DAY,
        )
        return resp, ltp, adjusted_sl, adjusted_limit, used_ltp

    try:
        resp, ltp, adjusted_sl, adjusted_limit, used_ltp = _run_groww_call(_place)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=500, detail=f"Error placing stop-loss order: {str(e)}"
        )

    if resp.get("groww_order_id"):
        order_id = resp["groww_order_id"]
        logger.info("Stop-loss order placed: %s", order_id)
        send_push_notification(
            f"{req.source}:{ticker} SELL SL",
            f"{req.quantity} shares @ stop ₹{adjusted_sl}",
        )
        return {
            "status": "success",
            "order_type": "stop_loss_sell",
            "order_id": order_id,
            "ticker": ticker,
            "quantity": req.quantity,
            "stop_loss_price": adjusted_sl,
            "limit_price": adjusted_limit,
            "current_ltp": ltp,
            "used_ltp_as_stop": used_ltp,
            "source": req.source,
            "timestamp": _utcnow(),
        }

    logger.error("Stop-loss order failed: %s", resp)
    send_push_notification(
        f"{req.source}:{ticker} Failed SELL SL",
        "Stop-loss order placement failed",
    )
    raise HTTPException(
        status_code=502,
        detail={"message": "Stop-loss order failed", "groww_response": resp},
    )


# ---------------------------------------------------------------------------
# MTF order endpoints
# ---------------------------------------------------------------------------

@app.post("/order/mtf")
def place_mtf_order(req: OrderRequest):
    """Place an MIS (intraday margin) order."""
    ticker = normalise_ticker(req.ticker)

    def _place(groww: GrowwAPI):
        ltp, order_type, target_price = _build_order_params(
            groww, ticker, req.transaction_type, req.quantity, req.price, groww.PRODUCT_MIS
        )
        logger.info("MTF LTP %s = %.2f | source=%s", ticker, ltp, req.source)
        resp = groww.place_order(
            trading_symbol=ticker,
            quantity=req.quantity,
            exchange=groww.EXCHANGE_NSE,
            segment=groww.SEGMENT_CASH,
            product=groww.PRODUCT_MIS,
            order_type=order_type,
            transaction_type=req.transaction_type,
            price=target_price,
            trigger_price=None,
            validity=groww.VALIDITY_DAY,
        )
        return resp, ltp, order_type, target_price

    try:
        resp, ltp, order_type, target_price = _run_groww_call(_place)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error placing MTF order: {str(e)}")

    if resp.get("groww_order_id"):
        order_id = resp["groww_order_id"]
        logger.info("MTF order placed: %s", order_id)
        return {
            "status": "success",
            "order_id": order_id,
            "ticker": ticker,
            "quantity": req.quantity,
            "transaction_type": req.transaction_type,
            "order_type": order_type,
            "price": target_price if target_price else ltp,
            "ltp": ltp,
            "product": "MIS",
            "source": req.source,
            "timestamp": _utcnow(),
        }

    logger.error("MTF order failed: %s", resp)
    raise HTTPException(
        status_code=502,
        detail={"message": "MTF order failed", "groww_response": resp},
    )


@app.post("/order/mtf/exit")
def place_mtf_exit_order(req: OrderRequest):
    """Close an existing MTF holding."""
    ticker = normalise_ticker(req.ticker)
    if req.transaction_type != "SELL":
        raise HTTPException(status_code=400, detail="MTF exit only supports SELL.")

    # The public Groww order-create API rejects product=MTF for CASH orders.
    # Historical broker order details may still report product=MTF for manually
    # closed positions, but that path is not exposed through the documented API.
    raise HTTPException(
        status_code=400,
        detail=(
            "Groww public API does not support direct MTF exit orders. "
            "Close this MTF holding manually in Groww."
        ),
    )


@app.post("/order/mtf/with-protection")
def place_mtf_order_with_protection(req: MTFOrderWithProtection):
    """Place an MTF BUY order with automatic stop-loss and target orders.

    If the BUY succeeds but either protective order fails, the BUY is
    cancelled to avoid leaving the position unprotected.
    """
    ticker = normalise_ticker(req.ticker)

    # Use string literals — PRODUCT_CNC/PRODUCT_MIS are static constants on GrowwAPI.
    # Instantiating GrowwAPI here just to read a constant would trigger token access
    # and risk a re-entrant lock deadlock.
    _PRODUCT_MAP = {"MTF": "MTF", "CNC": "CNC", "MIS": "MIS"}

    def _place(groww: GrowwAPI):
        ltp_response = groww.get_ltp(
            segment=groww.SEGMENT_CASH,
            exchange_trading_symbols=f"NSE_{ticker}",
        )
        ltp = ltp_response.get(f"NSE_{ticker}")
        if ltp is None:
            raise HTTPException(status_code=404, detail="LTP not available.")

        target_price = adjust_to_tick_size(req.buy_price * (1 + req.target_percent / 100))
        stop_loss_price = adjust_to_tick_size(
            req.buy_price * (1 - req.stop_loss_percent / 100), round_down=True
        )

        buy_product = _PRODUCT_MAP.get(req.product_type, "MTF")
        buy_order_type = (
            groww.ORDER_TYPE_MARKET if ltp <= req.buy_price else groww.ORDER_TYPE_LIMIT
        )
        buy_price = None if buy_order_type == groww.ORDER_TYPE_MARKET else req.buy_price

        logger.info(
            "%s BUY with protection: ticker=%s qty=%d buy=%.2f target=%.2f sl=%.2f source=%s",
            req.product_type, ticker, req.quantity, req.buy_price, target_price, stop_loss_price, req.source,
        )

        # Step 1 — BUY
        buy_resp = groww.place_order(
            trading_symbol=ticker,
            quantity=req.quantity,
            exchange=groww.EXCHANGE_NSE,
            segment=groww.SEGMENT_CASH,
            product=buy_product,
            order_type=buy_order_type,
            transaction_type="BUY",
            price=buy_price,
            trigger_price=None,
            validity=groww.VALIDITY_DAY,
        )
        if not buy_resp.get("groww_order_id"):
            raise HTTPException(
                status_code=502,
                detail={"message": "Buy order failed", "groww_response": buy_resp},
            )
        buy_order_id = buy_resp["groww_order_id"]
        logger.info("%s BUY order placed: %s", req.product_type, buy_order_id)

        # Step 2 — Stop-Loss
        sl_resp = groww.place_order(
            trading_symbol=ticker,
            quantity=req.quantity,
            exchange=groww.EXCHANGE_NSE,
            segment=groww.SEGMENT_CASH,
            product=groww.PRODUCT_CNC,
            order_type=groww.ORDER_TYPE_STOP_LOSS,
            transaction_type="SELL",
            price=stop_loss_price,
            trigger_price=stop_loss_price,
            validity=groww.VALIDITY_DAY,
        )
        sl_order_id = sl_resp.get("groww_order_id")

        # Step 3 — Target
        target_resp = groww.place_order(
            trading_symbol=ticker,
            quantity=req.quantity,
            exchange=groww.EXCHANGE_NSE,
            segment=groww.SEGMENT_CASH,
            product=groww.PRODUCT_CNC,
            order_type=groww.ORDER_TYPE_LIMIT,
            transaction_type="SELL",
            price=target_price,
            trigger_price=None,
            validity=groww.VALIDITY_DAY,
        )
        target_order_id = target_resp.get("groww_order_id")

        # Rollback BUY if either protective order failed
        protective_failed = (not sl_order_id) or (not target_order_id)
        if protective_failed:
            logger.error(
                "Protective order(s) failed for %s (sl=%s target=%s). Rolling back BUY %s.",
                ticker, sl_order_id, target_order_id, buy_order_id,
            )
            try:
                groww.cancel_order(
                    groww_order_id=buy_order_id, segment=groww.SEGMENT_CASH
                )
                logger.info("BUY order %s cancelled (rollback).", buy_order_id)
            except Exception as cancel_err:
                logger.error("Rollback cancel failed for %s: %s", buy_order_id, cancel_err)

            send_push_notification(
                f"{req.source}: {ticker} Protection FAILED",
                f"BUY rolled back. SL: {sl_resp}, Target: {target_resp}",
            )
            raise HTTPException(
                status_code=502,
                detail={
                    "message": "Protective orders failed; BUY order cancelled (rollback).",
                    "sl_response": sl_resp,
                    "target_response": target_resp,
                },
            )

        return ltp, buy_order_id, sl_order_id, target_order_id, buy_price, target_price, stop_loss_price

    try:
        (
            ltp, buy_order_id, sl_order_id, target_order_id,
            buy_price, target_price, stop_loss_price,
        ) = _run_groww_call(_place)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error: {str(e)}")

    send_push_notification(
        f"{req.source}: {ticker} {req.product_type} with Protection",
        f"Buy {req.quantity} @ ₹{req.buy_price}, Target: ₹{target_price}, SL: ₹{stop_loss_price}",
    )

    return {
        "status": "success",
        "buy_order_id": buy_order_id,
        "stop_loss_order_id": sl_order_id,
        "target_order_id": target_order_id,
        "ticker": ticker,
        "quantity": req.quantity,
        "buy_price": buy_price if buy_price else ltp,
        "target_price": target_price,
        "target_percent": req.target_percent,
        "stop_loss_price": stop_loss_price,
        "stop_loss_percent": req.stop_loss_percent,
        "ltp": ltp,
        "product": req.product_type,
        "source": req.source,
        "timestamp": _utcnow(),
    }


@app.patch("/stop-loss/mtf/sell/{order_id}")
def modify_stop_loss_mtf_sell_order(order_id: str, req: ModifyStopLossMTFOrder):
    """Modify the trigger price of an existing stop-loss MTF sell order."""
    try:
        order_detail = _run_groww_call(
            lambda groww: groww.get_order_detail(
                segment=groww.SEGMENT_CASH, groww_order_id=order_id
            )
        )

        order_status = order_detail.get("order_status")
        ticker = order_detail.get("trading_symbol", "UNKNOWN")

        if order_status in ("COMPLETED", "CANCELLED", "REJECTED"):
            raise HTTPException(
                status_code=400,
                detail=f"Cannot modify order {order_id}: already {order_status}.",
            )

        adjusted_trigger = adjust_to_tick_size(req.trigger_price, round_down=True)
        logger.info(
            "Modifying SL trigger for %s order %s → %.2f | source=%s",
            ticker, order_id, adjusted_trigger, req.source,
        )

        modified = _run_groww_call(
            lambda groww: groww.modify_order(
                groww_order_id=order_id,
                segment=groww.SEGMENT_CASH,
                trigger_price=adjusted_trigger,
            )
        )

        if modified and modified.get("groww_order_id"):
            logger.info("SL trigger modified: %s", order_id)
            send_push_notification(
                f"{req.source}:{ticker} SL Modified",
                f"Trigger price updated to ₹{adjusted_trigger}",
            )
            return {
                "status": "success",
                "order_id": order_id,
                "ticker": ticker,
                "order_status": order_status,
                "new_trigger_price": adjusted_trigger,
                "source": req.source,
                "timestamp": _utcnow(),
            }

        logger.error("SL modify failed: %s", modified)
        send_push_notification(
            f"{req.source}:{ticker} SL Modification Failed",
            f"Failed to modify trigger price for order {order_id}",
        )
        raise HTTPException(
            status_code=502,
            detail={"message": "Failed to modify stop-loss trigger", "groww_response": modified},
        )

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=500, detail=f"Error modifying stop-loss order: {str(e)}"
        )


# ---------------------------------------------------------------------------
# GTT order endpoints
# ---------------------------------------------------------------------------

@app.post("/gtt/buy")
def place_gtt_buy_order(req: GTTOrderRequest):
    """Place a GTT BUY order (good-till-triggered)."""
    if req.transaction_type != "BUY":
        raise HTTPException(status_code=400, detail="This endpoint is for BUY orders only.")

    ticker = normalise_ticker(req.ticker)

    def _place(groww: GrowwAPI):
        ltp_response = groww.get_ltp(
            segment=groww.SEGMENT_CASH,
            exchange_trading_symbols=f"NSE_{ticker}",
        )
        ltp = ltp_response.get(f"NSE_{ticker}")
        if ltp is None:
            raise HTTPException(status_code=404, detail=f"Ticker not found: {ticker}")

        logger.info(
            "GTT BUY %s | qty=%d | trigger=%.2f | ltp=%.2f | source=%s",
            ticker, req.quantity, req.trigger_price, ltp, req.source,
        )

        resp = groww.place_order(
            trading_symbol=ticker,
            quantity=req.quantity,
            exchange=groww.EXCHANGE_NSE,
            segment=groww.SEGMENT_CASH,
            product=groww.PRODUCT_CNC,
            order_type=groww.ORDER_TYPE_LIMIT,
            transaction_type="BUY",
            price=req.limit_price if req.limit_price else req.trigger_price,
            trigger_price=req.trigger_price,
            validity=groww.VALIDITY_GTD,
        )
        return resp, ltp

    try:
        resp, ltp = _run_groww_call(_place)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=500, detail=f"Error placing GTT buy order: {str(e)}"
        )

    if resp and resp.get("groww_order_id"):
        order_id = resp["groww_order_id"]
        logger.info("GTT BUY order placed: %s", order_id)
        send_push_notification(
            f"{req.source}:{ticker} BUY GTT",
            f"{req.quantity} shares @ trigger ₹{req.trigger_price}",
        )
        return {
            "status": "success",
            "order_type": "gtt_buy",
            "order_id": order_id,
            "ticker": ticker,
            "quantity": req.quantity,
            "transaction_type": "BUY",
            "trigger_price": req.trigger_price,
            "limit_price": req.limit_price,
            "current_ltp": ltp,
            "source": req.source,
            "timestamp": _utcnow(),
        }

    logger.error("GTT BUY order failed: %s", resp)
    send_push_notification(
        f"{req.source}: {ticker} GTT Buy Failed", "GTT buy order placement failed"
    )
    raise HTTPException(
        status_code=502,
        detail={"message": "GTT buy order failed", "groww_response": resp},
    )


@app.delete("/gtt/order/{order_id}")
def cancel_gtt_order(order_id: str):
    """Cancel a single GTT order."""
    try:
        cancel_response = _run_groww_call(
            lambda groww: groww.cancel_order(
                groww_order_id=order_id, segment=groww.SEGMENT_CASH
            )
        )

        if cancel_response and cancel_response.get("groww_order_id"):
            logger.info("GTT order cancelled: %s", order_id)
            send_push_notification(
                "GTT Cancelled",
                f"GTT order {order_id} cancelled successfully",
            )
            return {
                "status": "success",
                "order_id": order_id,
                "message": "GTT order cancelled successfully",
                "timestamp": _utcnow(),
            }

        logger.error("GTT cancel failed: %s", cancel_response)
        raise HTTPException(
            status_code=502,
            detail={"message": "GTT cancel failed", "groww_response": cancel_response},
        )

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=500, detail=f"Error cancelling GTT order: {str(e)}"
        )


@app.patch("/gtt/order/{order_id}")
def modify_gtt_order(order_id: str, req: GTTOrderUpdate):
    """Modify an existing GTT order."""
    try:
        clean_ticker = normalise_ticker(req.ticker)

        order_detail = _run_groww_call(
            lambda groww: groww.get_order_detail(
                segment=groww.SEGMENT_CASH, groww_order_id=order_id
            )
        )

        order_status = order_detail.get("order_status")
        if order_status in ("COMPLETED", "CANCELLED"):
            raise HTTPException(
                status_code=400,
                detail=f"Cannot modify order {order_id}: already {order_status}.",
            )

        modified = _run_groww_call(
            lambda groww: groww.modify_order(
                quantity=req.quantity,
                segment=groww.SEGMENT_CASH,
                order_type=groww.ORDER_TYPE_LIMIT,
                price=req.limit_price,
                trigger_price=req.trigger_price,
                groww_order_id=order_id,
            )
        )

        if modified and modified.get("groww_order_id"):
            logger.info("%s: GTT order %s modified", req.source, order_id)
            send_push_notification(
                f"{req.source}: GTT Order Modified",
                f"Order for {clean_ticker} modified successfully.",
            )
            return {
                "status": "success",
                "order_id": order_id,
                "modifications": {
                    "quantity": req.quantity,
                    "trigger_price": req.trigger_price,
                    "limit_price": req.limit_price,
                },
                "timestamp": _utcnow(),
            }

        logger.error("%s: GTT modify failed for %s: %s", req.source, clean_ticker, modified)
        send_push_notification(
            f"{req.source}: {clean_ticker} GTT Modification Failed",
            f"Failed to modify order {order_id}",
        )
        raise HTTPException(
            status_code=502,
            detail={"message": "Failed to modify GTT order", "groww_response": modified},
        )

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=500, detail=f"Error modifying GTT order: {str(e)}"
        )


# ---------------------------------------------------------------------------
# Portfolio protection
# ---------------------------------------------------------------------------

@app.post("/protect-mtf-portfolio")
def protect_mtf_portfolio(
    stop_loss_percentage: float = 0.05,
    source: str = "api",
    dry_run: bool = False,
):
    """Place stop-loss orders for all active MTF positions.

    Args:
        stop_loss_percentage: Fraction below average price (0 < value < 1). Default 5%.
        source: Identifier for notifications.
        dry_run: If True, calculate but do not place any orders.
    """
    if not (0 < stop_loss_percentage < 1):
        raise HTTPException(
            status_code=400,
            detail="stop_loss_percentage must be between 0 and 1 (exclusive).",
        )

    try:
        positions_response = _run_groww_call(
            lambda groww: groww.get_positions_for_user(segment=groww.SEGMENT_CASH)
        )
        positions = positions_response.get("positions", [])

        mtf_positions = [
            p for p in positions if p.get("product") == "MTF" and p.get("quantity", 0) > 0
        ]

        if not mtf_positions:
            send_push_notification("Portfolio Protection", "No MTF positions found to protect")
            return {
                "status": "success",
                "message": "No MTF positions found",
                "positions_protected": 0,
                "dry_run": dry_run,
                "timestamp": _utcnow(),
            }

        protected_positions: list = []
        failed_positions: list = []

        # Pre-compute stop-loss prices (pure math, no I/O)
        tasks = []
        for pos in mtf_positions:
            symbol = pos.get("trading_symbol")
            net_qty = pos.get("quantity", 0)
            avg_price = pos.get("net_price", 0)
            exchange = pos.get("exchange", "NSE")
            stop_loss_price = adjust_to_tick_size(
                avg_price * (1 - stop_loss_percentage), round_down=True
            )
            logger.info(
                "MTF protection: %s qty=%d avg=%.2f sl=%.2f dry_run=%s",
                symbol, net_qty, avg_price, stop_loss_price, dry_run,
            )
            if dry_run:
                protected_positions.append({
                    "symbol": symbol,
                    "quantity": net_qty,
                    "avg_price": avg_price,
                    "stop_loss_price": stop_loss_price,
                    "order_id": None,
                    "status": "dry_run",
                })
            else:
                tasks.append((symbol, net_qty, avg_price, exchange, stop_loss_price))

        if not dry_run and tasks:
            def _place_sl(task):
                _sym, _qty, _avg, _ex, _sl = task
                try:
                    resp = _run_groww_call(
                        lambda groww, s=_sym, q=_qty, sl=_sl, ex=_ex: groww.place_order(
                            trading_symbol=s,
                            quantity=q,
                            exchange=ex,
                            segment=groww.SEGMENT_CASH,
                            product="MTF",
                            order_type="LIMIT",
                            transaction_type="SELL",
                            price=sl,
                            trigger_price=sl,
                            validity="GTD",
                        )
                    )
                    if resp.get("groww_order_id"):
                        logger.info("Stop-loss placed for %s: %s", _sym, resp["groww_order_id"])
                        return {"symbol": _sym, "quantity": _qty, "avg_price": _avg,
                                "stop_loss_price": _sl, "order_id": resp["groww_order_id"], "status": "success"}
                    logger.error("Stop-loss failed for %s: %s", _sym, resp)
                    return {"symbol": _sym, "quantity": _qty, "avg_price": _avg, "error": str(resp)}
                except Exception as exc:
                    logger.error("Exception placing stop-loss for %s: %s", _sym, exc)
                    return {"symbol": _sym, "quantity": _qty, "avg_price": _avg, "error": str(exc)}

            futures = {_executor.submit(_place_sl, t): t for t in tasks}
            for future in as_completed(futures, timeout=25):
                result = future.result()
                if result.get("status") == "success":
                    protected_positions.append(result)
                else:
                    failed_positions.append(result)

        if not dry_run:
            send_push_notification(
                f"{source}: MTF Portfolio Protected",
                f"Protected {len(protected_positions)} positions. Failed: {len(failed_positions)}",
            )

        return {
            "status": "success",
            "message": "MTF portfolio protection complete" if not dry_run else "Dry run complete",
            "stop_loss_percentage": stop_loss_percentage,
            "positions_protected": len(protected_positions),
            "positions_failed": len(failed_positions),
            "protected_positions": protected_positions,
            "failed_positions": failed_positions,
            "product": "MTF",
            "dry_run": dry_run,
            "source": source,
            "timestamp": _utcnow(),
        }

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=500, detail=f"Error protecting MTF portfolio: {str(e)}"
        )


# ---------------------------------------------------------------------------
# Stop-loss order modification
# ---------------------------------------------------------------------------

@app.patch("/stop-loss/order/{order_id}")
def modify_stop_loss_order(order_id: str, req: StopLossOrderUpdate):
    """Modify an existing stop-loss order."""
    try:
        ticker = normalise_ticker(req.ticker)

        order_detail = _run_groww_call(
            lambda groww: groww.get_order_detail(
                segment=groww.SEGMENT_CASH, groww_order_id=order_id
            )
        )
        order_status = order_detail.get("order_status")

        if order_status in ("COMPLETED", "CANCELLED"):
            raise HTTPException(
                status_code=400,
                detail=f"Cannot modify order {order_id}: already {order_status}.",
            )

        def _get_ltp_and_modify(groww: GrowwAPI):
            ltp_resp = groww.get_ltp(
                segment=groww.SEGMENT_CASH,
                exchange_trading_symbols=f"NSE_{ticker}",
            )
            ltp = ltp_resp.get(f"NSE_{ticker}")
            if ltp is None:
                raise HTTPException(status_code=404, detail=f"Ticker not found: {ticker}")

            if req.stop_loss_price and req.stop_loss_price >= ltp:
                raise HTTPException(
                    status_code=400,
                    detail=f"Stop-loss price (₹{req.stop_loss_price}) must be below LTP (₹{ltp}).",
                )

            adjusted_sl = (
                adjust_to_tick_size(req.stop_loss_price)
                if req.stop_loss_price
                else order_detail.get("trigger_price")
            )
            adjusted_limit = (
                adjust_to_tick_size(req.limit_price)
                if req.limit_price
                else order_detail.get("price")
            )

            logger.info(
                "Modifying SL order %s | ticker=%s | new_sl=%s | source=%s",
                order_id, ticker, adjusted_sl, req.source,
            )

            modified = groww.modify_order(
                groww_order_id=order_id,
                quantity=req.quantity if req.quantity else order_detail.get("quantity"),
                segment=groww.SEGMENT_CASH,
                order_type=groww.ORDER_TYPE_STOP_LOSS,
                price=adjusted_limit,
                trigger_price=adjusted_sl,
            )
            return modified, ltp, adjusted_sl

        modified, ltp, adjusted_sl = _run_groww_call(_get_ltp_and_modify)

        if modified and modified.get("groww_order_id"):
            logger.info("SL order modified: %s", order_id)
            send_push_notification(
                f"{req.source}: {ticker} Updated SL",
                f"Stop-loss modified @ ₹{adjusted_sl}",
            )
            return {
                "status": "success",
                "order_id": order_id,
                "ticker": ticker,
                "modifications": {
                    "quantity": req.quantity,
                    "stop_loss_price": req.stop_loss_price,
                    "limit_price": req.limit_price,
                },
                "current_ltp": ltp,
                "timestamp": _utcnow(),
            }

        logger.error("%s:%s SL modification failed: %s", req.source, ticker, modified)
        send_push_notification(
            f"{req.source}:{ticker}: SL modification failed", str(modified)
        )
        raise HTTPException(
            status_code=502,
            detail={"message": "Stop-loss modification failed", "groww_response": modified},
        )

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=500, detail=f"Error modifying stop-loss order: {str(e)}"
        )


# ---------------------------------------------------------------------------
# Bulk order operations
# ---------------------------------------------------------------------------

def _cancel_order_task(order: dict) -> dict:
    """Cancel a single order; returns a result dict. Used for parallel execution."""
    order_id = order.get("groww_order_id")
    ticker = order.get("trading_symbol", "UNKNOWN")
    quantity = order.get("quantity", 0)
    try:
        cancel_response = _run_groww_call(
            lambda groww, _oid=order_id: groww.cancel_order(
                groww_order_id=_oid, segment=groww.SEGMENT_CASH
            )
        )
        if cancel_response and cancel_response.get("groww_order_id"):
            logger.info("Cancelled order %s (%s)", order_id, ticker)
            return {"order_id": order_id, "ticker": ticker, "quantity": quantity, "status": "cancelled"}
        logger.error("Failed to cancel %s order %s: %s", ticker, order_id, cancel_response)
        return {
            "order_id": order_id,
            "ticker": ticker,
            "quantity": quantity,
            "status": "failed",
            "error": str(cancel_response),
        }
    except Exception as e:
        logger.error("Exception cancelling %s order %s: %s", ticker, order_id, e)
        return {
            "order_id": order_id,
            "ticker": ticker,
            "quantity": quantity,
            "status": "failed",
            "error": str(e),
        }


@app.delete("/orders/cancel-all")
def cancel_all_orders(source: str = "api", dry_run: bool = False):
    """Cancel all open orders in parallel.

    Args:
        source: Identifier for notifications.
        dry_run: If True, return which orders would be cancelled without actually cancelling.
    """
    try:
        all_orders = _run_groww_call(_fetch_all_orders)

        open_orders = [
            o for o in all_orders
            if o.get("order_status") not in ("COMPLETED", "CANCELLED", "REJECTED")
        ]

        if not open_orders:
            send_push_notification(f"{source}: Cancel All Orders", "No open orders to cancel")
            return {
                "status": "success",
                "message": "No open orders found",
                "orders_cancelled": 0,
                "orders_failed": 0,
                "cancelled_orders": [],
                "failed_orders": [],
                "dry_run": dry_run,
                "source": source,
                "timestamp": _utcnow(),
            }

        if dry_run:
            return {
                "status": "success",
                "message": f"Dry run: {len(open_orders)} orders would be cancelled",
                "orders_to_cancel": len(open_orders),
                "orders": [
                    {
                        "order_id": o.get("groww_order_id"),
                        "ticker": o.get("trading_symbol"),
                        "quantity": o.get("quantity"),
                        "status": o.get("order_status"),
                    }
                    for o in open_orders
                ],
                "dry_run": True,
                "source": source,
                "timestamp": _utcnow(),
            }

        logger.info("Cancelling %d open orders in parallel…", len(open_orders))
        cancelled: list = []
        failed: list = []

        futures = {_executor.submit(_cancel_order_task, o): o for o in open_orders}
        for future in as_completed(futures, timeout=25):
            result = future.result()
            if result["status"] == "cancelled":
                cancelled.append(result)
            else:
                failed.append(result)

        send_push_notification(
            f"{source}: Cancel All Orders",
            f"Cancelled {len(cancelled)} orders. Failed: {len(failed)}",
        )

        return {
            "status": "success",
            "message": "Order cancellation complete",
            "orders_cancelled": len(cancelled),
            "orders_failed": len(failed),
            "cancelled_orders": cancelled,
            "failed_orders": failed,
            "dry_run": False,
            "source": source,
            "timestamp": _utcnow(),
        }

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=500, detail=f"Error cancelling all orders: {str(e)}"
        )


@app.get("/gtt/list-all")
def list_all_gtt_orders():
    """List all orders grouped by type for inspection."""
    try:
        orders = _run_groww_call(_fetch_all_orders)

        result: dict = {
            "total_orders": len(orders),
            "all_orders": [],
            "gtt_orders": [],
            "pending_orders": [],
            "order_statuses": {},
            "timestamp": _utcnow(),
        }

        for order in orders:
            summary = {
                "order_id": order.get("groww_order_id"),
                "ticker": order.get("trading_symbol"),
                "quantity": order.get("quantity"),
                "status": order.get("order_status"),
                "type": order.get("order_type"),
                "transaction_type": order.get("transaction_type"),
                "trigger_price": order.get("trigger_price"),
                "price": order.get("price"),
            }
            result["all_orders"].append(summary)

            status_key = order.get("order_status")
            result["order_statuses"][status_key] = result["order_statuses"].get(status_key, 0) + 1

            if order.get("trigger_price") is not None:
                result["gtt_orders"].append(summary)

            if status_key in ("PENDING", "OPEN", "ACTIVE"):
                result["pending_orders"].append(summary)

        return result

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=500, detail=f"Error listing GTT orders: {str(e)}"
        )


@app.delete("/gtt/cancel-all")
def cancel_all_gtt_orders(source: str = "api", dry_run: bool = False):
    """Cancel all open GTT orders in parallel.

    Args:
        source: Identifier for notifications.
        dry_run: If True, return which orders would be cancelled without actually cancelling.
    """
    try:
        all_orders = _run_groww_call(_fetch_all_orders)

        gtt_orders = [
            o for o in all_orders
            if o.get("trigger_price") is not None
            and o.get("order_status") not in ("COMPLETED", "CANCELLED", "REJECTED")
        ]

        if not gtt_orders:
            send_push_notification(
                f"{source}: Cancel All GTT Orders", "No open GTT orders to cancel"
            )
            all_statuses: dict = {}
            for o in all_orders:
                s = o.get("order_status")
                all_statuses[s] = all_statuses.get(s, 0) + 1

            return {
                "status": "success",
                "message": "No open GTT orders found",
                "gtt_orders_cancelled": 0,
                "gtt_orders_failed": 0,
                "cancelled_orders": [],
                "failed_orders": [],
                "debug_info": {
                    "total_orders": len(all_orders),
                    "order_statuses": all_statuses,
                    "note": "Use GET /gtt/list-all to see all orders and their statuses",
                },
                "dry_run": dry_run,
                "source": source,
                "timestamp": _utcnow(),
            }

        if dry_run:
            return {
                "status": "success",
                "message": f"Dry run: {len(gtt_orders)} GTT orders would be cancelled",
                "orders_to_cancel": len(gtt_orders),
                "orders": [
                    {
                        "order_id": o.get("groww_order_id"),
                        "ticker": o.get("trading_symbol"),
                        "quantity": o.get("quantity"),
                        "trigger_price": o.get("trigger_price"),
                    }
                    for o in gtt_orders
                ],
                "dry_run": True,
                "source": source,
                "timestamp": _utcnow(),
            }

        logger.info("Cancelling %d GTT orders in parallel…", len(gtt_orders))
        cancelled: list = []
        failed: list = []

        futures = {_executor.submit(_cancel_order_task, o): o for o in gtt_orders}
        for future in as_completed(futures, timeout=25):
            result = future.result()
            if result["status"] == "cancelled":
                cancelled.append(result)
            else:
                failed.append(result)

        send_push_notification(
            f"{source}: Cancel All GTT Orders",
            f"Cancelled {len(cancelled)} GTT orders. Failed: {len(failed)}",
        )

        return {
            "status": "success",
            "message": "GTT cancellation complete",
            "gtt_orders_cancelled": len(cancelled),
            "gtt_orders_failed": len(failed),
            "cancelled_orders": cancelled,
            "failed_orders": failed,
            "dry_run": False,
            "source": source,
            "timestamp": _utcnow(),
        }

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=500, detail=f"Error cancelling all GTT orders: {str(e)}"
        )
