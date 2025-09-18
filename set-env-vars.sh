#!/bin/bash

# Configuration
AWS_REGION="us-east-1"  # Change to match your deployment region
FUNCTION_NAME="groww-trading-api"

echo "🔧 Setting up environment variables for Lambda function..."

# Check if .env file exists
if [ ! -f .env ]; then
    echo "❌ .env file not found. Please create one with your environment variables."
    echo "📝 Example .env file:"
    echo "API_KEY=your_api_key_here"
    echo "TOTP_SECRET=your_totp_secret_here"
    echo "PUSH_TOKEN=your_push_token_here"
    exit 1
fi

# Read environment variables from .env file
source .env

# Validate required variables
if [ -z "$API_KEY" ] || [ -z "$TOTP_SECRET" ] || [ -z "$PUSH_TOKEN" ]; then
    echo "❌ Missing required environment variables in .env file"
    echo "Required: API_KEY, TOTP_SECRET, PUSH_TOKEN"
    exit 1
fi

# Set environment variables in Lambda
echo "🔧 Updating Lambda environment variables..."
aws lambda update-function-configuration \
    --function-name $FUNCTION_NAME \
    --environment Variables="{API_KEY=\"$API_KEY\",TOTP_SECRET=\"$TOTP_SECRET\",PUSH_TOKEN=\"$PUSH_TOKEN\"}" \
    --region $AWS_REGION

if [ $? -eq 0 ]; then
    echo "✅ Environment variables updated successfully!"
else
    echo "❌ Failed to update environment variables"
    exit 1
fi
