"""Update the CloudFormation-owned task definition; called only by protected deploy CI."""
import json
import os
import subprocess

parameters = json.loads(os.environ["CFN_PARAMETERS"])
# Older saved parameter sets may still contain removed fields.
parameters.pop("PreviewSecretArn", None)
parameters.pop("TaskPublicIp", None)
parameters.pop("HostedZoneId", None)
parameters.pop("CertificateArn", None)
parameters.pop("DesiredCount", None)
parameters["ImageUri"] = os.environ["IMAGE_URI"]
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
print("Task definition deployed; no container was started")
