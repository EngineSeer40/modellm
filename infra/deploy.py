"""Update the CloudFormation-owned task definition; called only by protected deploy CI."""
import json
import os
import subprocess
import urllib.request
from datetime import datetime
from zoneinfo import ZoneInfo

parameters = json.loads(os.environ["CFN_PARAMETERS"])
# Older saved parameter sets may still contain removed fields.
parameters.pop("PreviewSecretArn", None)
parameters.pop("TaskPublicIp", None)
parameters.pop("HostedZoneId", None)
parameters.pop("CertificateArn", None)
parameters["ImageUri"] = os.environ["IMAGE_URI"]
# CloudFormation owns the service desired count. Keep deploys aligned with the
# same fixed UTC+10 schedule as Application Auto Scaling so an image update
# doesn't wake the service outside its operating window.
aest_now = datetime.now(ZoneInfo("Australia/Brisbane"))
service_open = 8 <= aest_now.hour < 20
parameters["DesiredCount"] = "1" if service_open else "0"
# Update existing stacks too: CloudFormation otherwise retains their private setting.
parameters["LangfusePublic"] = "true"
if parameters.get("LiveEnabled", "false") not in {"false", "true"}:
    raise ValueError("LiveEnabled must be true or false")
stack = os.environ["STACK_NAME"]
subprocess.run([
    "aws", "cloudformation", "deploy", "--stack-name", stack,
    "--template-file", "infra/service.yaml", "--capabilities", "CAPABILITY_IAM",
    "--role-arn", os.environ["CFN_ROLE_ARN"], "--no-fail-on-empty-changeset",
    "--parameter-overrides", *[f"{key}={value}" for key, value in parameters.items()],
], check=True)
outputs = json.loads(subprocess.check_output([
    "aws", "cloudformation", "describe-stacks", "--stack-name", stack,
    "--query", "Stacks[0].Outputs", "--output", "json",
], text=True))
url = next(item["OutputValue"] for item in outputs if item["OutputKey"] == "Url")
if service_open:
    with urllib.request.urlopen(url + "/_stcore/health", timeout=15) as response:
        if response.status != 200:
            raise RuntimeError("HTTPS health check failed")
    print("Service deployed and HTTPS health check passed")
else:
    print("Service deployed outside its AEST operating hours; HTTPS health check skipped")
