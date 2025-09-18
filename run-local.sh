#!/bin/bash

# Local development server script
echo "🚀 Starting Groww Trading API locally..."

# Check if virtual environment exists
if [ ! -d "venv" ]; then
    echo "❌ Virtual environment not found. Creating one..."
    python3 -m venv venv
    source venv/bin/activate
    pip install -r requirements.txt
else
    echo "✅ Activating virtual environment..."
    source venv/bin/activate
fi

# Check if .env file exists
if [ ! -f ".env" ]; then
    echo "❌ .env file not found. Please create one with your environment variables."
    echo "📝 Example:"
    echo "API_KEY=your_api_key_here"
    echo "TOTP_SECRET=your_totp_secret_here"
    echo "PUSH_TOKEN=your_push_token_here"
    exit 1
fi

echo "🔧 Loading environment variables..."
export $(cat .env | xargs)

echo "🌐 Starting FastAPI development server..."
echo "📋 API will be available at: http://localhost:8000"
echo "📋 API docs will be available at: http://localhost:8000/docs"
echo "📋 Press Ctrl+C to stop the server"
echo ""

# Start the development server with auto-reload
uvicorn app:app --host 0.0.0.0 --port 8000 --reload
