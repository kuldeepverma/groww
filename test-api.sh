#!/bin/bash

# API Testing Script
BASE_URL="http://localhost:8000"

echo "🧪 Testing Groww Trading API locally..."
echo "📋 Base URL: $BASE_URL"
echo ""

# Test basic endpoints
echo "1️⃣ Testing root endpoint..."
curl -s "$BASE_URL/" | python3 -m json.tool
echo ""

echo "2️⃣ Testing hello endpoint..."
curl -s "$BASE_URL/hello" | python3 -m json.tool
echo ""

echo "3️⃣ Testing health check..."
curl -s "$BASE_URL/health" | python3 -m json.tool
echo ""

echo "4️⃣ Testing market status..."
curl -s "$BASE_URL/market-status" | python3 -m json.tool
echo ""

echo "5️⃣ Testing single stock quote (SBIN)..."
curl -s "$BASE_URL/quote/SBIN" | python3 -m json.tool
echo ""

echo "6️⃣ Testing multiple stock quotes..."
curl -s -X POST "$BASE_URL/quotes" \
  -H "Content-Type: application/json" \
  -d '["SBIN", "RELIANCE", "TCS"]' | python3 -m json.tool
echo ""

echo "7️⃣ Testing portfolio endpoint..."
curl -s "$BASE_URL/portfolio" | python3 -m json.tool
echo ""

echo "8️⃣ Testing order history..."
curl -s "$BASE_URL/orders" | python3 -m json.tool
echo ""

echo "9️⃣ Testing notification (optional - will send actual notification)..."
read -p "Do you want to test push notification? (y/n): " test_notification
if [ "$test_notification" = "y" ]; then
    curl -s -X POST "$BASE_URL/test-notification?message=Test%20from%20local%20development" | python3 -m json.tool
    echo ""
fi

echo "🔟 Testing order placement (DEMO - will not place real order)..."
echo "Note: This would place a real order. Uncomment and modify for testing:"
echo "curl -s -X POST \"$BASE_URL/order\" \\"
echo "  -H \"Content-Type: application/json\" \\"
echo "  -d '{\"ticker\": \"SBIN\", \"quantity\": 1, \"transaction_type\": \"BUY\", \"price\": 800}'"
echo ""

echo "✅ API testing completed!"
echo "📖 Visit $BASE_URL/docs for interactive API documentation"
