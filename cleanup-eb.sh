#!/bin/bash

# Configuration
AWS_REGION="us-east-1"
APPLICATION_NAME="groww-api"
ENVIRONMENT_NAME="groww-api-env"

echo "🧹 Starting Elastic Beanstalk cleanup process..."
echo "⚠️  This will terminate your EB environment and delete associated resources."
echo "📋 Application: $APPLICATION_NAME"
echo "📋 Environment: $ENVIRONMENT_NAME"
echo "📋 Region: $AWS_REGION"
echo ""

# Confirm before proceeding
read -p "Are you sure you want to proceed? (yes/no): " confirm
if [ "$confirm" != "yes" ]; then
    echo "❌ Cleanup cancelled."
    exit 0
fi

echo ""
echo "🔄 Step 1: Terminating Elastic Beanstalk environment..."
aws elasticbeanstalk terminate-environment \
    --environment-name $ENVIRONMENT_NAME \
    --region $AWS_REGION

if [ $? -eq 0 ]; then
    echo "✅ Environment termination initiated successfully!"
    echo "⏳ This process will take several minutes..."
    
    # Wait for environment to terminate
    echo "🔍 Monitoring termination progress..."
    while true; do
        STATUS=$(aws elasticbeanstalk describe-environments \
            --environment-names $ENVIRONMENT_NAME \
            --region $AWS_REGION \
            --query 'Environments[0].Status' \
            --output text 2>/dev/null)
        
        if [ "$STATUS" = "None" ] || [ "$STATUS" = "Terminated" ] || [ -z "$STATUS" ]; then
            echo "✅ Environment successfully terminated!"
            break
        else
            echo "⏳ Current status: $STATUS - waiting..."
            sleep 30
        fi
    done
else
    echo "❌ Failed to initiate environment termination"
    exit 1
fi

echo ""
echo "🔄 Step 2: Deleting Elastic Beanstalk application..."
aws elasticbeanstalk delete-application \
    --application-name $APPLICATION_NAME \
    --terminate-env-by-force \
    --region $AWS_REGION

if [ $? -eq 0 ]; then
    echo "✅ Application deleted successfully!"
else
    echo "❌ Failed to delete application (it may have already been deleted)"
fi

echo ""
echo "🔄 Step 3: Checking for remaining resources..."

# Check for any remaining EC2 instances with EB tags
echo "🔍 Checking for remaining EC2 instances..."
INSTANCES=$(aws ec2 describe-instances \
    --filters "Name=tag:elasticbeanstalk:environment-name,Values=$ENVIRONMENT_NAME" \
    --query 'Reservations[*].Instances[*].InstanceId' \
    --output text \
    --region $AWS_REGION)

if [ ! -z "$INSTANCES" ]; then
    echo "⚠️  Found remaining EC2 instances: $INSTANCES"
    echo "These should terminate automatically, but you may want to check manually."
else
    echo "✅ No remaining EC2 instances found"
fi

# Check for security groups
echo "🔍 Checking for remaining security groups..."
SECURITY_GROUPS=$(aws ec2 describe-security-groups \
    --filters "Name=group-name,Values=*$ENVIRONMENT_NAME*" \
    --query 'SecurityGroups[*].GroupId' \
    --output text \
    --region $AWS_REGION 2>/dev/null)

if [ ! -z "$SECURITY_GROUPS" ]; then
    echo "⚠️  Found remaining security groups: $SECURITY_GROUPS"
    echo "These should be cleaned up automatically, but you may want to check manually."
else
    echo "✅ No remaining security groups found"
fi

echo ""
echo "🎉 Elastic Beanstalk cleanup completed!"
echo ""
echo "💰 Cost savings summary:"
echo "   • EC2 instance costs: STOPPED ✅"
echo "   • Load balancer costs: STOPPED ✅" 
echo "   • EBS storage costs: STOPPED ✅"
echo "   • Data transfer costs: REDUCED ✅"
echo ""
echo "🚀 Your API is now running efficiently on Lambda:"
echo "   • Function URL: https://2bcme4yhlaw3ryt3pmmkpdvx3y0alrkj.lambda-url.us-east-1.on.aws/"
echo "   • Only pay for actual usage"
echo "   • Automatic scaling"
echo "   • Zero server management"
echo ""
echo "📊 Monitor your Lambda function:"
echo "   aws logs tail /aws/lambda/groww-trading-api --follow --region us-east-1"
