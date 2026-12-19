#!/usr/bin/env bash
# One-command deploy for Sardi Sahayak. Run it in AWS CloudShell (us-east-1):
#     bash deploy.sh you@example.com
# The email is the SENDER of emergency alerts (you'll get a verification email).
set -euo pipefail

SENDER_EMAIL="${1:-}"
STACK="sardi-sahayak"
REGION="us-east-1"
export AWS_DEFAULT_REGION="$REGION"
MODEL_ID="${MODEL_ID:-us.amazon.nova-lite-v1:0}"

if [[ -z "$SENDER_EMAIL" ]]; then
  echo "Usage: bash deploy.sh your-email@example.com"; exit 1
fi
cd "$(dirname "$0")"

echo "== 1/6 Checking the AI model works in your account ($MODEL_ID) =="
if ! aws bedrock-runtime converse --model-id "$MODEL_ID" \
     --messages '[{"role":"user","content":[{"text":"Say OK"}]}]' \
     --inference-config '{"maxTokens":5}' --query 'output.message.content[0].text' --output text; then
  echo "!! Bedrock call failed. Open the Bedrock console in us-east-1 and make sure Amazon Nova models are"
  echo "   enabled for your account (Model access / Model catalog), then run this script again."
  exit 1
fi

echo "== 2/6 Verifying alert sender email in Amazon SES =="
aws ses verify-email-identity --email-address "$SENDER_EMAIL" || true
echo "   -> Check $SENDER_EMAIL and click the AWS verification link (only needed once)."

echo "== 3/6 Building the backend =="
rm -rf build && mkdir build
cp backend/*.py backend/shelters.json build/
python3 -m pip install -q -r backend/requirements.txt --target build \
  --platform manylinux2014_x86_64 --python-version 3.12 --implementation cp --only-binary=:all:

echo "== 4/6 Deploying AWS resources (takes ~3-5 minutes the first time) =="
sam deploy --template-file template.yaml --stack-name "$STACK" --resolve-s3 \
  --capabilities CAPABILITY_IAM CAPABILITY_AUTO_EXPAND \
  --parameter-overrides "SenderEmail=$SENDER_EMAIL" "ModelId=$MODEL_ID" \
  --no-confirm-changeset --no-fail-on-empty-changeset

out() { aws cloudformation describe-stacks --stack-name "$STACK" \
          --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue" --output text; }
API_URL=$(out ApiUrl); POOL=$(out UserPoolId); CLIENT=$(out UserPoolClientId); KEYNAME=$(out MapKeyName)
MAP_KEY=$(aws location describe-key --key-name "$KEYNAME" --query Key --output text)

echo "== 5/6 Writing website config =="
cat > frontend/js/config.js <<EOF
window.CONFIG = {
  apiUrl: "$API_URL",
  region: "$REGION",
  mapKey: "$MAP_KEY",
  userPoolId: "$POOL",
  userPoolClientId: "$CLIENT"
};
EOF

echo "== 6/6 Publishing the website on AWS Amplify Hosting =="
APP_ID=$(aws amplify list-apps --query "apps[?name=='$STACK'].appId | [0]" --output text)
if [[ "$APP_ID" == "None" || -z "$APP_ID" ]]; then
  APP_ID=$(aws amplify create-app --name "$STACK" --query app.appId --output text)
  aws amplify create-branch --app-id "$APP_ID" --branch-name main >/dev/null
fi
(cd frontend && rm -f ../site.zip && zip -qr ../site.zip .)
read -r JOB_ID UPLOAD_URL < <(aws amplify create-deployment --app-id "$APP_ID" --branch-name main \
  --query '[jobId,zipUploadUrl]' --output text)
curl -s -H "Content-Type: application/zip" --upload-file site.zip "$UPLOAD_URL"
aws amplify start-deployment --app-id "$APP_ID" --branch-name main --job-id "$JOB_ID" >/dev/null

SITE="https://main.$APP_ID.amplifyapp.com"
echo "$SITE" > .site_url
cat <<EOF

============================================================
 DONE!  (the website can take ~1 minute to go live)
 Website : $SITE
 API     : $API_URL
------------------------------------------------------------
 Next:
 1. Click the SES verification link sent to $SENDER_EMAIL.
 2. SES starts in "sandbox": verify each emergency-contact email too:
      aws ses verify-email-identity --email-address son@example.com
 3. Set a budget alert (Billing > Budgets) if you haven't.
 4. Emergency off-switch for the AI:
      sam deploy ... --parameter-overrides AiEnabled=false   (see README)
============================================================
EOF
