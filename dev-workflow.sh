#!/bin/bash

# Development Workflow Script
echo "🛠️  Groww Trading API - Development Workflow"
echo ""

show_menu() {
    echo "Choose an option:"
    echo "1) 🚀 Start local development server"
    echo "2) 🧪 Run API tests"
    echo "3) 🐳 Build Docker image locally"
    echo "4) 📦 Deploy to Lambda"
    echo "5) 📊 View Lambda logs"
    echo "6) 🔄 Update environment variables"
    echo "7) 📖 Open API documentation"
    echo "8) 🧹 Clean up local environment"
    echo "9) ❌ Exit"
    echo ""
}

start_local_server() {
    echo "🚀 Starting local development server..."
    ./run-local.sh
}

run_tests() {
    echo "🧪 Running API tests..."
    echo "Make sure the local server is running in another terminal first!"
    read -p "Press Enter to continue or Ctrl+C to cancel..."
    ./test-api.sh
}

build_docker() {
    echo "🐳 Building Docker image locally..."
    sudo docker build -t groww-trading-api:dev .
    echo "✅ Docker image built successfully!"
    echo "🔍 To run locally: sudo docker run -p 8000:8080 --env-file .env groww-trading-api:dev"
}

deploy_lambda() {
    echo "📦 Deploying to Lambda..."
    ./deploy-lambda.sh
}

view_logs() {
    echo "📊 Viewing Lambda logs..."
    aws logs tail /aws/lambda/groww-trading-api --follow --region us-east-1
}

update_env_vars() {
    echo "🔄 Updating Lambda environment variables..."
    ./set-env-vars.sh
}

open_docs() {
    echo "📖 Opening API documentation..."
    echo "Local docs: http://localhost:8000/docs"
    echo "Lambda docs: https://2bcme4yhlaw3ryt3pmmkpdvx3y0alrkj.lambda-url.us-east-1.on.aws/docs"
    
    # Try to open in browser (works on some systems)
    if command -v xdg-open > /dev/null; then
        xdg-open "http://localhost:8000/docs"
    elif command -v open > /dev/null; then
        open "http://localhost:8000/docs"
    fi
}

cleanup() {
    echo "🧹 Cleaning up local environment..."
    
    # Stop any running uvicorn processes
    pkill -f uvicorn
    
    # Remove Python cache
    find . -type d -name "__pycache__" -exec rm -rf {} + 2>/dev/null
    find . -name "*.pyc" -delete 2>/dev/null
    
    # Remove Docker images (optional)
    read -p "Remove local Docker images? (y/n): " remove_docker
    if [ "$remove_docker" = "y" ]; then
        sudo docker rmi groww-trading-api:dev 2>/dev/null
        sudo docker rmi groww-trading-api:latest 2>/dev/null
        sudo docker system prune -f
    fi
    
    echo "✅ Cleanup completed!"
}

# Main menu loop
while true; do
    show_menu
    read -p "Enter your choice (1-9): " choice
    echo ""
    
    case $choice in
        1) start_local_server ;;
        2) run_tests ;;
        3) build_docker ;;
        4) deploy_lambda ;;
        5) view_logs ;;
        6) update_env_vars ;;
        7) open_docs ;;
        8) cleanup ;;
        9) echo "👋 Goodbye!"; exit 0 ;;
        *) echo "❌ Invalid option. Please choose 1-9." ;;
    esac
    
    echo ""
    read -p "Press Enter to continue..."
    echo ""
done
