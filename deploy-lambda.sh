#!/bin/bash

# Configuration
AWS_REGION="us-east-1"  # Change to your preferred region
FUNCTION_NAME="groww-trading-api"
ECR_REPO_NAME="groww-trading-api"
IMAGE_TAG="latest"

echo "🚀 Starting Lambda deployment process..."

# Get AWS account ID
AWS_ACCOUNT_ID=$(aws sts get-caller-identity --query Account --output text)
if [ $? -ne 0 ]; then
    echo "❌ Failed to get AWS account ID. Make sure AWS CLI is configured."
    exit 1
fi

echo "📋 Using AWS Account ID: $AWS_ACCOUNT_ID"
echo "📋 Using Region: $AWS_REGION"

# Create ECR repository if it doesn't exist
echo "🏗️  Creating ECR repository..."
aws ecr create-repository --repository-name $ECR_REPO_NAME --region $AWS_REGION 2>/dev/null || echo "Repository already exists"

# Get ECR login token and login to Docker
echo "🔐 Logging into ECR..."
aws ecr get-login-password --region $AWS_REGION | sudo docker login --username AWS --password-stdin $AWS_ACCOUNT_ID.dkr.ecr.$AWS_REGION.amazonaws.com

# Build Docker image
echo "🔨 Building Docker image..."
sudo docker build -t $ECR_REPO_NAME:$IMAGE_TAG .

# Tag image for ECR
echo "🏷️  Tagging image for ECR..."
sudo docker tag $ECR_REPO_NAME:$IMAGE_TAG $AWS_ACCOUNT_ID.dkr.ecr.$AWS_REGION.amazonaws.com/$ECR_REPO_NAME:$IMAGE_TAG

# Push image to ECR
echo "📤 Pushing image to ECR..."
sudo docker push $AWS_ACCOUNT_ID.dkr.ecr.$AWS_REGION.amazonaws.com/$ECR_REPO_NAME:$IMAGE_TAG

# Check if Lambda function exists
FUNCTION_EXISTS=$(aws lambda get-function --function-name $FUNCTION_NAME --region $AWS_REGION 2>/dev/null)

if [ $? -eq 0 ]; then
    echo "🔄 Updating existing Lambda function..."
    aws lambda update-function-code \
        --function-name $FUNCTION_NAME \
        --image-uri $AWS_ACCOUNT_ID.dkr.ecr.$AWS_REGION.amazonaws.com/$ECR_REPO_NAME:$IMAGE_TAG \
        --region $AWS_REGION
else
    echo "🆕 Creating new Lambda function..."
    
    # Create execution role if it doesn't exist
    ROLE_NAME="groww-lambda-execution-role"
    ROLE_ARN=$(aws iam get-role --role-name $ROLE_NAME --query 'Role.Arn' --output text 2>/dev/null)
    
    if [ $? -ne 0 ]; then
        echo "🔐 Creating IAM role for Lambda..."
        
        # Create trust policy
        cat > trust-policy.json << EOF
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Principal": {
        "Service": "lambda.amazonaws.com"
      },
      "Action": "sts:AssumeRole"
    }
  ]
}
EOF
        
        aws iam create-role \
            --role-name $ROLE_NAME \
            --assume-role-policy-document file://trust-policy.json
        
        aws iam attach-role-policy \
            --role-name $ROLE_NAME \
            --policy-arn arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole
        
        ROLE_ARN="arn:aws:iam::$AWS_ACCOUNT_ID:role/$ROLE_NAME"
        
        # Wait for role to be available
        echo "⏳ Waiting for IAM role to be available..."
        sleep 10
        
        rm trust-policy.json
    fi
    
    echo "📋 Using IAM Role: $ROLE_ARN"
    
    # Create Lambda function
    aws lambda create-function \
        --function-name $FUNCTION_NAME \
        --package-type Image \
        --code ImageUri=$AWS_ACCOUNT_ID.dkr.ecr.$AWS_REGION.amazonaws.com/$ECR_REPO_NAME:$IMAGE_TAG \
        --role $ROLE_ARN \
        --timeout 30 \
        --memory-size 512 \
        --region $AWS_REGION
fi

# Create or update Function URL
echo "🌐 Setting up Function URL..."
aws lambda create-function-url-config \
    --function-name $FUNCTION_NAME \
    --auth-type NONE \
    --cors '{
        "AllowCredentials": false,
        "AllowHeaders": ["*"],
        "AllowMethods": ["*"],
        "AllowOrigins": ["*"],
        "ExposeHeaders": ["*"],
        "MaxAge": 86400
    }' \
    --region $AWS_REGION 2>/dev/null || echo "Function URL already exists"

# Add permission for Function URL
echo "🔐 Adding Function URL permission..."
aws lambda add-permission \
    --function-name $FUNCTION_NAME \
    --statement-id FunctionURLAllowPublicAccess \
    --action lambda:InvokeFunctionUrl \
    --principal "*" \
    --function-url-auth-type NONE \
    --region $AWS_REGION 2>/dev/null || echo "Permission already exists"

# Get Function URL
FUNCTION_URL=$(aws lambda get-function-url-config --function-name $FUNCTION_NAME --region $AWS_REGION --query 'FunctionUrl' --output text)

echo ""
echo "✅ Deployment completed successfully!"
echo "🌐 Function URL: $FUNCTION_URL"
echo ""
echo "📝 Next steps:"
echo "1. Set environment variables in Lambda console:"
echo "   - API_KEY"
echo "   - TOTP_SECRET" 
echo "   - PUSH_TOKEN"
echo ""
echo "2. Test your API:"
echo "   curl $FUNCTION_URL"
echo "   curl $FUNCTION_URL/hello"
echo ""
echo "3. Monitor logs:"
echo "   aws logs tail /aws/lambda/$FUNCTION_NAME --follow --region $AWS_REGION"
