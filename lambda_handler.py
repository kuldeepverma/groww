import json
from mangum import Mangum
from app import app

# Create the Mangum handler
handler = Mangum(app, lifespan="off")

def lambda_handler(event, context):
    """
    AWS Lambda handler function
    """
    # Log the incoming event payload
    print(f"Lambda Event: {json.dumps(event, indent=2)}")
    return handler(event, context)
