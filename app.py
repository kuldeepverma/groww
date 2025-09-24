from fastapi import FastAPI, HTTPException
from pydantic import BaseModel
from typing import Optional, List
import requests
from growwapi import GrowwAPI 
import pyotp
import os
from dotenv import load_dotenv
import json
from datetime import datetime

app = FastAPI(title="Groww Trading API", version="2.0.0", description="Enhanced Trading API with portfolio management")

# Load environment variables and initialize state
class GrowwState:
    def __init__(self):
        load_dotenv()
        try:
            self.api_key = os.environ["API_KEY"]
            self.totp_secret = os.environ["TOTP_SECRET"]
            self.push_token = os.environ["PUSH_TOKEN"]
        except KeyError as e:
            print(f"❌ Missing required environment variable: {e}")
            raise SystemExit(1)
            
        print(f"Using API Key: {self.api_key}")
        print(f"Using TOTP Secret: {self.totp_secret}")
        print(f"Using Push Token: {self.push_token}")
        
        self.totp_gen = pyotp.TOTP(self.totp_secret)
        self.access_token = None
        self.refresh_token()
        
    def refresh_token(self):
        totp = self.totp_gen.now()
        self.access_token = GrowwAPI.get_access_token(self.api_key, totp)
        print(f"Access Token: {self.access_token}")
        return self.access_token

# Initialize global state
groww_state = GrowwState()

# Pydantic models
class OrderRequest(BaseModel):
    ticker: str
    quantity: int
    transaction_type: str  # 'BUY' or 'SELL'
    price: Optional[float] = None  # Optional for SELL market orders
    source: Optional[str] = "api"  # Source identifier for the order

class StockQuote(BaseModel):
    ticker: str

class PortfolioResponse(BaseModel):
    holdings: List[dict]
    total_value: float
    total_pnl: float

class OrderHistoryResponse(BaseModel):
    orders: List[dict]
    total_orders: int

class GTTOrderRequest(BaseModel):
    ticker: str
    quantity: int
    transaction_type: str  # 'BUY' or 'SELL'
    trigger_price: float
    limit_price: Optional[float] = None  # If None, will be market order when triggered
    source: Optional[str] = "api"  # Source identifier for the order

class GTTOrderUpdate(BaseModel):
    ticker: str    
    quantity: Optional[int] = None
    trigger_price: Optional[float] = None
    limit_price: Optional[float] = None
    transaction_type: str  # 'BUY' or 'SELL'
    source: Optional[str] = "api"

class StopLossOrderRequest(BaseModel):
    ticker: str
    quantity: int
    stop_loss_price: float
    limit_price: Optional[float] = None  # If None, will be market order when triggered
    source: Optional[str] = "api"  # Source identifier for the order

class StopLossOrderUpdate(BaseModel):
    ticker: str    
    quantity: Optional[int] = None
    stop_loss_price: Optional[float] = None
    limit_price: Optional[float] = None
    source: Optional[str] = "api"

# Root endpoints
@app.get("/")
def read_root():
    return {"message": "Welcome to Groww Trading API", "version": "2.0.0", "status": "active"}

@app.get("/hello")
def read_hello():
    return {"message": "Hello from Groww Trading API"}

@app.get("/health")
def health_check():
    """Health check endpoint"""
    try:
        # Test token validity
        groww = GrowwAPI(groww_state.access_token)
        test_response = groww.get_ltp(
            segment=groww.SEGMENT_CASH,
            exchange_trading_symbols="NSE_SBIN"
        )
        
        return {
            "status": "healthy",
            "timestamp": datetime.now().isoformat(),
            "api_connection": "active" if test_response else "inactive",
            "version": "2.0.0"
        }
    except Exception as e:
        return {
            "status": "unhealthy",
            "timestamp": datetime.now().isoformat(),
            "error": str(e),
            "version": "2.0.0"
        }

# Stock quote endpoints
@app.get("/quote/{ticker}")
def get_stock_quote(ticker: str):
    """Get current stock quote"""
    try:
        groww = GrowwAPI(groww_state.access_token)
        
        # Clean ticker format
        clean_ticker = ticker.replace("NSE:", "") if ticker.startswith("NSE:") else ticker
        
        # Get LTP
        ltp_response = groww.get_ltp(
            segment=groww.SEGMENT_CASH,
            exchange_trading_symbols=f"NSE_{clean_ticker}"
        )
        
        ltp = ltp_response.get(f"NSE_{clean_ticker}")
        
        if ltp is None:
            raise HTTPException(status_code=404, detail=f"Quote not found for ticker: {ticker}")
        
        return {
            "ticker": clean_ticker,
            "exchange": "NSE",
            "ltp": ltp,
            "timestamp": datetime.now().isoformat()
        }
        
    except Exception as e:
        if "Authentication failed" in str(e):
            # Try refreshing token
            groww_state.refresh_token()
            return get_stock_quote(ticker)  # Retry once
        raise HTTPException(status_code=500, detail=f"Error fetching quote: {str(e)}")

@app.post("/quotes")
def get_multiple_quotes(tickers: List[str]):
    """Get quotes for multiple stocks"""
    try:
        groww = GrowwAPI(groww_state.access_token)
        
        # Clean and format tickers
        clean_tickers = []
        exchange_symbols = []
        
        for ticker in tickers:
            clean_ticker = ticker.replace("NSE:", "") if ticker.startswith("NSE:") else ticker
            clean_tickers.append(clean_ticker)
            exchange_symbols.append(f"NSE_{clean_ticker}")
        
        # Get LTP for all tickers
        ltp_response = groww.get_ltp(
            segment=groww.SEGMENT_CASH,
            exchange_trading_symbols=",".join(exchange_symbols)
        )
        
        quotes = []
        for i, ticker in enumerate(clean_tickers):
            symbol = f"NSE_{ticker}"
            ltp = ltp_response.get(symbol)
            
            quotes.append({
                "ticker": ticker,
                "exchange": "NSE",
                "ltp": ltp,
                "available": ltp is not None
            })
        
        return {
            "quotes": quotes,
            "timestamp": datetime.now().isoformat(),
            "total_requested": len(tickers),
            "total_found": sum(1 for q in quotes if q["available"])
        }
        
    except Exception as e:
        if "Authentication failed" in str(e):
            groww_state.refresh_token()
            return get_multiple_quotes(tickers)
        raise HTTPException(status_code=500, detail=f"Error fetching quotes: {str(e)}")

# Portfolio endpoints
@app.get("/portfolio")
def get_portfolio():
    """Get current portfolio holdings"""
    try:
        groww = GrowwAPI(groww_state.access_token)
        
        # Get holdings (this might need adjustment based on growwapi capabilities)
        # For now, return a placeholder structure
        return {
            "message": "Portfolio endpoint - implementation depends on growwapi capabilities",
            "note": "This endpoint needs to be implemented based on available growwapi methods",
            "timestamp": datetime.now().isoformat()
        }
        
    except Exception as e:
        if "Authentication failed" in str(e):
            groww_state.refresh_token()
            return get_portfolio()
        raise HTTPException(status_code=500, detail=f"Error fetching portfolio: {str(e)}")

# Order management
@app.post("/order")
def place_groww_order(req: OrderRequest):
    """Place a trading order"""
    
    # First try with existing token
    groww = GrowwAPI(groww_state.access_token)
    
    # Test token validity with a simple API call
    try:
        # Try to fetch LTP as a test call
        test_response = groww.get_ltp(
            segment=groww.SEGMENT_CASH,
            exchange_trading_symbols="NSE_SBIN"  # Using any valid symbol as test
        )
        if not test_response:
            raise Exception("Invalid token")
    except Exception:
        # Token invalid/expired - refresh it
        print("❌ Authentication failed. Attempting to refresh access token.")
        new_token = groww_state.refresh_token()
        groww = GrowwAPI(new_token)
        
        # Verify new token works
        try:
            test_response = groww.get_ltp(
                segment=groww.SEGMENT_CASH,
                exchange_trading_symbols="NSE_SBIN"
            )
            if not test_response:
                raise Exception("Token refresh failed")
        except Exception as e:
            print(f"❌ Token refresh failed: {str(e)}")
            raise HTTPException(
                status_code=401, 
                detail="Authentication failed after token refresh"
            )
    
        print("✅ Successfully authenticated with Groww API")
    
    
    ticker = req.ticker.replace("NSE:", "") if req.ticker.startswith("NSE:") else req.ticker
    transaction_type = req.transaction_type.upper()
    quantity = req.quantity
    target_price = req.price
    trigger_price = None
    order_type = groww.ORDER_TYPE_LIMIT  # Default

    # 🚦 Fetch LTP via growwapi
    try:
        ltp_response = groww.get_ltp(  
            segment=groww.SEGMENT_CASH,
            exchange_trading_symbols=f"NSE_{ticker}"
        )
        ltp = ltp_response.get(f"NSE_{ticker}")

        if ltp is None:
            print("LTP not available for given ticker")   

    except Exception as e:
        print(f"Error fetching LTP: {str(e)}")

    print(f"📈 LTP for {ticker} = ₹{ltp}")
    print(f"📋 Order Source: {req.source}")

        
    if transaction_type == "BUY":
        if target_price is None:
            raise HTTPException(status_code=400, detail="BUY order requires price")
        if ltp <= target_price:
            order_type = groww.ORDER_TYPE_MARKET
            target_price = None
    elif transaction_type == "SELL":
        if target_price is None:
            raise HTTPException(status_code=400, detail="SELL order requires price")
        if ltp >= target_price:
            order_type = groww.ORDER_TYPE_MARKET
            target_price = None
    else:
        raise HTTPException(status_code=400, detail="Invalid transaction_type. Use 'BUY' or 'SELL'")

    # 🧾 Submit order
    order_response = groww.place_order(
        trading_symbol=ticker,
        quantity=quantity,
        exchange=groww.EXCHANGE_NSE,
        segment=groww.SEGMENT_CASH,
        product=groww.PRODUCT_CNC,
        order_type=order_type,
        transaction_type=transaction_type,
        price=target_price,
        trigger_price=trigger_price,
        validity=groww.VALIDITY_DAY
    )

    # ✅ Handle result
    if order_response.get("groww_order_id") is not None:
        order_id = order_response["groww_order_id"]
        print(f"✅ Order placed: {order_id}")
        send_push_notification(f"{req.source}: {ticker} {transaction_type}", f"{quantity} at ₹{target_price if target_price is not None else ltp} {order_type}")
        
        return {
            "status": "success", 
            "order_id": order_id,
            "ticker": ticker,
            "quantity": quantity,
            "transaction_type": transaction_type,
            "order_type": order_type,
            "price": target_price if target_price is not None else ltp,
            "ltp": ltp,
            "source": req.source,
            "timestamp": datetime.now().isoformat()
        }
    else:
        send_push_notification(f"{req.source}: Failed {ticker} {transaction_type}", "Something went wrong with the order")
        print(f"❌ Order failed: {order_response}")
        return {
            "status": "failed",
            "error": order_response,
            "ticker": ticker,
            "source": req.source,
            "timestamp": datetime.now().isoformat()
        }

@app.get("/orders_list")
def get_order_list():
    # First try with existing token
    groww = GrowwAPI(groww_state.access_token)
    
    try:
        cash_order_list_response = groww.get_order_list(
            segment=groww.SEGMENT_CASH,
            page=0,
            page_size=100
        )
        return cash_order_list_response
    except Exception as e:
        print(f"Error fetching orders: {str(e)}")
        raise HTTPException(status_code=500, detail="Failed to fetch orders")

@app.get("/get_order_detail")
def get_order_detail(groww_order_id: str):
    # First try with existing token
    groww = GrowwAPI(groww_state.access_token)

    try:
        # Try to fetch LTP as a test call
        test_response = groww.get_ltp(
            segment=groww.SEGMENT_CASH,
            exchange_trading_symbols="NSE_SBIN"  # Using any valid symbol as test
        )
        if not test_response:
            raise Exception("Invalid token")
    except Exception:
        # Token invalid/expired - refresh it
        print("❌ Authentication failed. Attempting to refresh access token.")
        new_token = groww_state.refresh_token()
        groww = GrowwAPI(new_token)
    
    try:
        order_detail_response  = groww.get_order_detail(
            segment=groww.SEGMENT_CASH,
            groww_order_id=groww_order_id
        )
        return order_detail_response 
    except Exception as e:
        print(f"Error fetching orders: {str(e)}")
        raise HTTPException(status_code=500, detail="Failed to fetch orders")

# Stop Loss Order endpoints
@app.post("/stop-loss/sell")
def place_stop_loss_sell_order(req: StopLossOrderRequest):
    """Place a stop loss sell order"""
    try:
        groww = GrowwAPI(groww_state.access_token)
        
        # Test token validity and refresh if needed
        try:
            test_response = groww.get_ltp(
                segment=groww.SEGMENT_CASH,
                exchange_trading_symbols="NSE_SBIN"
            )
            if not test_response:
                raise Exception("Invalid token")
        except Exception:
            print("❌ Authentication failed. Refreshing token.")
            groww_state.refresh_token()
            groww = GrowwAPI(groww_state.access_token)
        
        ticker = req.ticker.replace("NSE:", "") if req.ticker.startswith("NSE:") else req.ticker
        
        # Get current LTP for validation
        ltp_response = groww.get_ltp(
            segment=groww.SEGMENT_CASH,
            exchange_trading_symbols=f"NSE_{ticker}"
        )
        ltp = ltp_response.get(f"NSE_{ticker}")
        
        if ltp is None:
            raise HTTPException(status_code=404, detail=f"Ticker not found: {ticker}")
        
        # If stop loss price is higher than LTP, use LTP as stop loss
        if req.stop_loss_price >= ltp:
            print(f"⚠️ Stop loss price (₹{req.stop_loss_price}) is above LTP (₹{ltp}). Using LTP as stop loss.")
            req.stop_loss_price = ltp
        
        print(f"📈 Current LTP for {ticker}: ₹{ltp}")
        print(f"🛑 Stop Loss Price: ₹{req.stop_loss_price}")
        print(f"📋 Order Source: {req.source}")
        
        # Adjust stop loss and limit prices to valid tick sizes
        adjusted_stop_loss = adjust_to_tick_size(req.stop_loss_price)
        adjusted_limit = adjust_to_tick_size(req.limit_price) if req.limit_price else None
        
        if adjusted_stop_loss != req.stop_loss_price:
            print(f"📊 Adjusted stop loss from ₹{req.stop_loss_price} to ₹{adjusted_stop_loss}")
            
        if req.limit_price and adjusted_limit != req.limit_price:
            print(f"📊 Adjusted limit price from ₹{req.limit_price} to ₹{adjusted_limit}")
            
        # Update request with adjusted prices
        req.stop_loss_price = adjusted_stop_loss
        if req.limit_price:
            req.limit_price = adjusted_limit
            
        # Place stop loss order
        stop_loss_response = groww.place_order(
            trading_symbol=ticker,
            quantity=req.quantity,
            exchange=groww.EXCHANGE_NSE,
            segment=groww.SEGMENT_CASH,
            product=groww.PRODUCT_CNC,
            order_type=groww.ORDER_TYPE_STOP_LOSS,
            transaction_type="SELL",
            price=req.limit_price,
            trigger_price=req.stop_loss_price,
            validity=groww.VALIDITY_DAY
        )
        
        if stop_loss_response.get("groww_order_id"):
            order_id = stop_loss_response["groww_order_id"]
            print(f"✅ Stop Loss Order placed: {order_id}")
            
            send_push_notification(
                f"{req.source}: Stop Loss SELL {ticker}",
                f"{req.quantity} shares @ stop ₹{req.stop_loss_price}"
            )
            
            return {
                "status": "success",
                "order_type": "stop_loss_sell",
                "order_id": order_id,
                "ticker": ticker,
                "quantity": req.quantity,
                "stop_loss_price": req.stop_loss_price,
                "limit_price": req.limit_price,
                "current_ltp": ltp,
                "used_ltp_as_stop": req.stop_loss_price == ltp,
                "source": req.source,
                "timestamp": datetime.now().isoformat()
            }
        else:
            print(f"❌ Stop Loss Order failed: {stop_loss_response}")
            send_push_notification(
                f"{req.source}:{ticker} Stop Loss Failed ", 
                "Stop loss order placement failed"
            )
            raise HTTPException(
                status_code=400, 
                detail=f"Stop loss order failed: {stop_loss_response}"
            )
            
    except Exception as e:
        print(f"❌ Error placing stop loss order: {str(e)}")
        raise HTTPException(
            status_code=500, 
            detail=f"Error placing stop loss order: {str(e)}"
        )

@app.post("/gtt/buy")
def place_gtt_buy_order(req: GTTOrderRequest):
    """Place a GTT buy order (buy when price reaches target)"""
    try:
        groww = GrowwAPI(groww_state.access_token)
        
        # Test token validity
        try:
            test_response = groww.get_ltp(
                segment=groww.SEGMENT_CASH,
                exchange_trading_symbols="NSE_SBIN"
            )
            if not test_response:
                raise Exception("Invalid token")
        except Exception:
            print("❌ Authentication failed. Refreshing token.")
            groww_state.refresh_token()
            groww = GrowwAPI(groww_state.access_token)
        
        ticker = req.ticker.replace("NSE:", "") if req.ticker.startswith("NSE:") else req.ticker
        
        # Validate transaction type
        if req.transaction_type.upper() != "BUY":
            raise HTTPException(status_code=400, detail="This endpoint is for BUY orders only")
        
        # Get current LTP for reference
        ltp_response = groww.get_ltp(
            segment=groww.SEGMENT_CASH,
            exchange_trading_symbols=f"NSE_{ticker}"
        )
        ltp = ltp_response.get(f"NSE_{ticker}")
        
        if ltp is None:
            raise HTTPException(status_code=404, detail=f"Ticker not found: {ticker}")
        
        print(f"📈 Current LTP for {ticker}: ₹{ltp}")
        print(f"🎯 GTT Buy Trigger Price: ₹{req.trigger_price}")
        print(f"📋 Order Source: {req.source}")
        
        # Place GTT buy order using place_order method
        gtt_response = groww.place_order(
            trading_symbol=ticker,
            quantity=req.quantity,
            exchange=groww.EXCHANGE_NSE,
            segment=groww.SEGMENT_CASH,
            product=groww.PRODUCT_CNC,
            order_type=groww.ORDER_TYPE_LIMIT,
            transaction_type="BUY",
            price=req.limit_price if req.limit_price else req.trigger_price,
            trigger_price=req.trigger_price,
            validity=groww.VALIDITY_GTD
        )
        
        if gtt_response and gtt_response.get("groww_order_id"):
            order_id = gtt_response["groww_order_id"]
            print(f"✅ GTT Buy Order placed: {order_id}")
            
            send_push_notification(
                f"{req.source}: GTT BUY {ticker}",
                f"{req.quantity} shares @ trigger ₹{req.trigger_price}"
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
                "timestamp": datetime.now().isoformat()
            }
        else:
            print(f"❌ GTT Buy Order failed: {gtt_response}")
            send_push_notification(f"{req.source}: GTT Buy Failed {ticker}", "GTT buy order placement failed")
            raise HTTPException(status_code=400, detail=f"GTT buy order failed: {gtt_response}")
            
    except Exception as e:
        print(f"❌ Error placing GTT buy order: {str(e)}")
        raise HTTPException(status_code=500, detail=f"Error placing GTT buy order: {str(e)}")


@app.delete("/gtt/order/{order_id}")
def cancel_gtt_order(order_id: str):
    """Cancel a GTT order - Use cancel_order method"""
    try:
        groww = GrowwAPI(groww_state.access_token)
        
        # Test token validity
        try:
            test_response = groww.get_ltp(
                segment=groww.SEGMENT_CASH,
                exchange_trading_symbols="NSE_SBIN"
            )
            if not test_response:
                raise Exception("Invalid token")
        except Exception:
            print("❌ Authentication failed. Refreshing token.")
            groww_state.refresh_token()
            groww = GrowwAPI(groww_state.access_token)
        
        # Cancel order using cancel_order method
        cancel_response = groww.cancel_order(
            groww_order_id=order_id,
            segment=groww.SEGMENT_CASH
        )
        
        if cancel_response and cancel_response.get("groww_order_id"):
            print(f"✅ GTT Order cancelled: {order_id}")
            
            send_push_notification(
                f"GTT Cancelled",
                f"GTT order {order_id} cancelled successfully"
            )
            
            return {
                "status": "success",
                "order_id": order_id,
                "message": "GTT order cancelled successfully",
                "timestamp": datetime.now().isoformat()
            }
        else:
            print(f"❌ GTT Cancel failed: {cancel_response}")
            raise HTTPException(status_code=400, detail=f"GTT cancel failed: {cancel_response}")
            
    except Exception as e:
        print(f"❌ Error cancelling GTT order: {str(e)}")
        raise HTTPException(status_code=500, detail=f"Error cancelling GTT order: {str(e)}")

@app.patch("/gtt/order/{order_id}")
def modify_gtt_order(order_id: str, req: GTTOrderUpdate):
    """Modify an existing GTT order"""
    try:
        groww = GrowwAPI(groww_state.access_token)
        ltp_response = None
        clean_ticker = req.ticker.replace("NSE:", "") if req.ticker.startswith("NSE:") else req.ticker

        # Test token validity
        try:
            ltp_response = groww.get_ltp(
                segment=groww.SEGMENT_CASH,
                exchange_trading_symbols="NSE_" + clean_ticker
            )
            if not ltp_response:
                raise Exception("Invalid token")
        except Exception:
            print("❌ Authentication failed. Refreshing token.")
            groww_state.refresh_token()
            groww = GrowwAPI(groww_state.access_token)
                   

        order_detail = get_order_detail(order_id);  # Verify order exists before modifying

        order_detail_status = order_detail.get("order_status")

        if order_detail_status == "COMPLETED" or order_detail_status == "CANCELLED":
            raise HTTPException(
                status_code=400, 
                detail=f"Cannot modify order {order_id} as it is already {order_detail_status}"
            )

        # Place new modified order
        modified_order = groww.modify_order(            
            quantity=req.quantity,          
            segment=groww.SEGMENT_CASH,            
            order_type=groww.ORDER_TYPE_LIMIT,            
            price=req.limit_price ,
            trigger_price=req.trigger_price,            
            groww_order_id=order_id        )
        
        if modified_order and modified_order.get("groww_order_id"):            
            print(f"✅ {req.source}: {clean_ticker} : GTT Order modified successfully")
            
            send_push_notification(
                f"{req.source}: GTT Order Modified",
                f"Order for {req.ticker} modified successfully."
            )
            
            return {
                "status": "success",
                "order_id": order_id,                
                "modifications": {
                    "quantity": req.quantity if req.quantity else None,
                    "trigger_price": req.trigger_price if req.trigger_price else None,
                    "limit_price": req.limit_price if req.limit_price else None
                },
                "timestamp": datetime.now().isoformat()
            }
        else:
            print(f"❌{req.source}: GTT Order modification failed: {req.ticker }")
            send_push_notification(
                f"{req.source}: GTT Modification Failed",
                f"Failed to modify order {req.ticker} : {order_id}"
            )
            raise HTTPException(
                status_code=400, 
                detail=f"Failed to place modified order: {ord}"
            )
            
    except Exception as e:
        print(f"❌ Error modifying GTT order: {str(e)}")
        raise HTTPException(
            status_code=500, 
            detail=f"Error modifying GTT order: {str(e)}"
        )

# Stop Loss Modify Order endpoints
@app.patch("/stop-loss/order/{order_id}")
def modify_stop_loss_order(order_id: str, req: StopLossOrderUpdate):
    """Modify an existing stop loss order"""
    try:
        groww = GrowwAPI(groww_state.access_token)
        
        # Test token validity and refresh if needed
        try:
            test_response = groww.get_ltp(
                segment=groww.SEGMENT_CASH,
                exchange_trading_symbols=f"NSE_{req.ticker}"
            )
            if not test_response:
                raise Exception("Invalid token")
        except Exception:
            print("❌ Authentication failed. Refreshing token.")
            groww_state.refresh_token()
            groww = GrowwAPI(groww_state.access_token)

        # Get order details to verify it exists and check status
        order_detail = get_order_detail(order_id)
        order_status = order_detail.get("order_status")

        if order_status == "COMPLETED" or order_status == "CANCELLED":
            raise HTTPException(
                status_code=400,
                detail=f"Cannot modify order {order_id} as it is already {order_status}"
            )

        # Get current LTP for validation
        ticker = req.ticker.replace("NSE:", "") if req.ticker.startswith("NSE:") else req.ticker
        ltp_response = groww.get_ltp(
            segment=groww.SEGMENT_CASH,
            exchange_trading_symbols=f"NSE_{ticker}"
        )
        ltp = ltp_response.get(f"NSE_{ticker}")

        if ltp is None:
            raise HTTPException(status_code=404, detail=f"Ticker not found: {ticker}")

        # Validate stop loss price (should be below current price for sell order)
        if req.stop_loss_price and req.stop_loss_price >= ltp:
            raise HTTPException(
                status_code=400,
                detail=f"Stop loss price (₹{req.stop_loss_price}) should be below current LTP (₹{ltp})"
            )

        print(f"📈 Current LTP for {ticker}: ₹{ltp}")
        print(f"🛑 New Stop Loss Price: ₹{req.stop_loss_price}")
        print(f"📋 Order Source: {req.source}")

        # Adjust prices if provided
        if req.stop_loss_price:
            adjusted_stop_loss = adjust_to_tick_size(req.stop_loss_price)
            if adjusted_stop_loss != req.stop_loss_price:
                print(f"📊 Adjusted stop loss from ₹{req.stop_loss_price} to ₹{adjusted_stop_loss}")
            req.stop_loss_price = adjusted_stop_loss
            
        if req.limit_price:
            adjusted_limit = adjust_to_tick_size(req.limit_price)
            if adjusted_limit != req.limit_price:
                print(f"📊 Adjusted limit price from ₹{req.limit_price} to ₹{adjusted_limit}")
            req.limit_price = adjusted_limit
            
        # Modify order
        modified_order = groww.modify_order(
            groww_order_id=order_id,
            quantity=req.quantity if req.quantity else order_detail.get("quantity"),
            segment=groww.SEGMENT_CASH,
            order_type=groww.ORDER_TYPE_STOP_LOSS,
            price=req.limit_price if req.limit_price else order_detail.get("price"),
            trigger_price=req.stop_loss_price if req.stop_loss_price else order_detail.get("trigger_price")
        )

        if modified_order and modified_order.get("groww_order_id"):
            print(f"✅ Stop Loss Order modified: {order_id}")
            
            send_push_notification(
                f"{req.source}: Updated SL {ticker}",
                f"Stop loss order modified successfully @ ₹{req.stop_loss_price if req.stop_loss_price else order_detail.get('trigger_price')}"
            )

            return {
                "status": "success",
                "order_id": order_id,
                "ticker": ticker,
                "modifications": {
                    "quantity": req.quantity if req.quantity else None,
                    "stop_loss_price": req.stop_loss_price if req.stop_loss_price else None,
                    "limit_price": req.limit_price if req.limit_price else None
                },
                "current_ltp": ltp,
                "timestamp": datetime.now().isoformat()
            }
        else:
            print(f"❌ {req.source}:{ticker}: SL modification failed: {modified_order}")
            send_push_notification(
                f"{req.source}:{ticker}: SL modification failed",
                f"{modified_order}"
            )
            raise HTTPException(
                status_code=400,
                detail=f"Stop loss order modification failed: {modified_order}"
            )

    except Exception as e:
        print(f"❌ Error modifying stop loss order: {str(e)}")
        raise HTTPException(
            status_code=500,
            detail=f"Error modifying stop loss order: {str(e)}"
        )

# Utility endpoints
@app.get("/market-status")
def get_market_status():
    """Get current market status"""
    try:
        # Simple market hours check (Indian market: 9:15 AM - 3:30 PM IST)
        from datetime import datetime, time
        import pytz
        
        ist = pytz.timezone('Asia/Kolkata')
        now = datetime.now(ist)
        current_time = now.time()
        
        market_open = time(9, 15)  # 9:15 AM
        market_close = time(15, 30)  # 3:30 PM
        
        is_weekday = now.weekday() < 5  # Monday = 0, Sunday = 6
        is_market_hours = market_open <= current_time <= market_close
        
        status = "OPEN" if (is_weekday and is_market_hours) else "CLOSED"
        
        return {
            "status": status,
            "current_time": now.strftime("%Y-%m-%d %H:%M:%S %Z"),
            "market_open": "09:15 IST",
            "market_close": "15:30 IST",
            "is_weekday": is_weekday,
            "timezone": "Asia/Kolkata"
        }
        
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error checking market status: {str(e)}")

@app.post("/test-notification")
def test_notification(message: str = "Test notification from Groww API"):
    """Test push notification"""
    try:
        send_push_notification("Test Notification", message)
        return {
            "status": "success",
            "message": "Notification sent successfully",
            "timestamp": datetime.now().isoformat()
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error sending notification: {str(e)}")

def send_push_notification(title: str, message: str):    
    url = "https://api.pushbullet.com/v2/pushes"

    headers = {
        "Access-Token": groww_state.push_token,
        "Content-Type": "application/json"
    }

    payload = {
        "type": "note",
        "title": title,
        "body": message
    }

    try:
        response = requests.post(url, headers=headers, json=payload)
        response.raise_for_status()
        print("✅ Notification sent!")
    except requests.exceptions.RequestException as e:
        print(f"❌ Failed to send notification: {e}")

def adjust_to_tick_size(price: float) -> float:
    """Adjust price to nearest valid tick size based on price range"""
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
        
    # Round to nearest tick
    adjusted_price = round(price / tick_size) * tick_size
    
    # Round to 2 decimal places for consistency
    return round(adjusted_price, 2)


