# ----------------------------------------------------------------------------------------------
# uat: the values for the UAT environment
#
# STARTING POINT ONLY. This file is a copy of the dev values with the environment name and the UAT
# naming-sheet names changed, so the folder structure can be tried out. Lines marked REVIEW must be checked before real use.
# ----------------------------------------------------------------------------------------------

# ------------------------------------------------------------
# Acies practice mode
# This creates a fresh VPC and fresh app resources for learning.
# Do NOT use this file directly for CG unless CG approves VPC creation.
# ------------------------------------------------------------

project     = "uda327"
environment = "uat-chatbot"
# aws_region  = "us-east-1"
aws_region = "eu-north-1"


# For local practice only. Replace with your AWS CLI/SSO profile name.
# For CI/CD or CG platform-run execution, leave aws_profile empty and use role-based auth.
aws_profile     = "" # REVIEW: this environment's AWS login (or leave empty and use an assumed role)
assume_role_arn = ""

# owner       = "Nelson.Diaz@carrier.com"
# cost_center = "103720"

# # Carrier-required tags. The keys are lower-case exactly as in the AWS tag list (tag keys are case-sensitive).
# additional_tags = {
#   application        = "Program Manager AI"
#   cost_center        = "103720"
#   ix_app_id          = "app-04285"
#   owner              = "Nelson.Diaz@carrier.com"
#   DataClassification = "Internal"
# }

owner       = "pmai-team"
cost_center = "pmai-practice"
additional_tags = {
  Application        = "ProgramManagerAI"
  DataClassification = "Internal"
}

# Create a new practice VPC similar to the manual E2E setup.
create_vpc           = true
vpc_cidr             = "10.0.0.0/16"
public_subnet_cidrs  = ["10.0.0.0/24", "10.0.1.0/24"]
private_subnet_cidrs = ["10.0.10.0/24", "10.0.11.0/24"]
enable_vpc_endpoints = true

# Create app-specific security groups.
create_security_groups = true
allowed_egress_cidrs   = ["0.0.0.0/0"]

# # Create a new practice VPC similar to the manual E2E setup.
# create_vpc           = false
# vpc_cidr             = ""
# public_subnet_cidrs  = ["", ""]  #These are sample values need to fil actual ones
# private_subnet_cidrs = ["", ""]
# enable_vpc_endpoints = true

# # Create app-specific security groups.
# create_security_groups = true
# allowed_egress_cidrs   = [""]

# ALB certificate (ACM) and HTTPS: two applies, because the DNS team has to validate the certificate in between.
#
# Apply 1: create the certificate, keep the listener on HTTP. Then give the DNS team the output "dns_team_request"
#   (record 1 validates the certificate, record 2 points the domain at the ALB).
# create_alb_certificate = true
# alb_certificate_domain = "api.example.com"      # CHANGE_ME: the real domain from the DNS team
# alb_listener_protocol  = "HTTP"
# alb_listener_port      = 80
#
# Wait until the output alb_certificate_status (or the ACM console) shows ISSUED.
#
# Apply 2: switch the listener. Change the protocol AND the port together.
# alb_listener_protocol  = "HTTPS"
# alb_listener_port      = 443
#
# Already have a certificate (made by hand)? Leave create_alb_certificate = false and set its ARN instead:
# alb_certificate_arn    = "arn:aws:acm:<region>:<account>:certificate/<id>"

# Backend sizing based on the manual ECS/Fargate setup.
container_port = 8000
ecs_cpu        = 1024
ecs_memory     = 4096

desired_count = 1

extra_cors_origins = [] # REVIEW: localhost is for development only

# ECR / app resources are created by OpenTofu.
# UAT name from the naming sheet (dev and prod use the default <project>-backend-<environment>)
ecr_repository_name       = "uda327-backend-ecr-uat"
create_ecr                = true
ecr_image_retention_count = 10
ecr_image_tag_mutability  = "MUTABLE" # REVIEW: IMMUTABLE is recommended for UAT / PROD

# Practice only: let `tofu destroy` delete the ECR repo and S3 bucket even when they hold data.
# Apply once with these set to true BEFORE running `tofu destroy`.
ecr_force_delete = false # REVIEW: keep false for UAT / PROD
s3_force_destroy = false # REVIEW: keep false for UAT / PROD

create_s3_bucket           = true
create_dynamodb_tables     = true
create_iam_roles           = true
create_placeholder_secrets = true

# Current backend can keep OpenRouter wiring for practice.
# If you fully move to Bedrock, set enable_openrouter=false and update backend code accordingly.
enable_openrouter = false
enable_deepl      = false

# SensiWatch (SWP) API, the source of the trip data. The credentials are NOT here: they live in the Secrets Manager
# secret that OpenTofu creates (<project>-swp-api-<environment>); put them in with the AWS CLI after the first apply.
enable_swp     = true
swp_base_url   = "https://api.sensiwatch.com" # REVIEW: the SensiWatch API address, https://<API Management host> (required while enable_swp = true)
swp_program_id = "" # optional default program id; empty = the PM types it in the app

# Bedrock + Translate added for the new version.
enable_bedrock   = true
enable_translate = true
# bedrock_cheap_model_id   = "us.amazon.nova-pro-v1:0"
# bedrock_default_model_id = "us.anthropic.claude-haiku-4-5-20251001"
# bedrock_strong_model_id  = "us.anthropic.claude-sonnet-4-6"
bedrock_model_arns = ["*"] # REVIEW: list the approved model ARN(s)

bedrock_cheap_model_id   = "openai.gpt-oss-20b-1:0"
bedrock_default_model_id = "openai.gpt-oss-20b-1:0"
bedrock_strong_model_id  = "openai.gpt-oss-20b-1:0"

# API sign-in. With AWS storage on, the backend needs Entra OR allow_anon.
# Practice only: no sign-in. For a client environment set the two Entra IDs instead.
allow_anon      = true # REVIEW: false for UAT / PROD; set the Entra ids below instead
entra_tenant_id = ""
entra_client_id = ""

# Amplify is part of target architecture, but enable only after repo URL/access is ready.
enable_amplify = true
# amplify_repository_url = "https://github.com/Carrier-Intelligence/UDA-327-CST-Virtual-C-I-Program-Manager-Report-Agent-AWS.git"
# amplify_branch_name    = "uda327-uat1-infra"  # REVIEW: this environment's Git branch

amplify_repository_url = "https://github.com/acies-Thakshana/PM-AI"
amplify_branch_name    = "chatbot-v1"

# REVIEW: prompt ids belong to an AWS account + region. Create the prompts in this environment's
# account (python scripts/bedrock_prompts.py create) and paste ITS ids here.
# Bedrock Prompt Management ids (from: python scripts/bedrock_prompts.py create).
# Without these the backend answers 503 "No system prompt for 'planner_agent'".
bedrock_prompt_ids = {
  "planner_agent" : "8DBE2WI9FO:3",
  "drilldown_path" : "6UL0FSAT59:3",
  "feature_agent_think" : "2IM936UH9P:3",
  "feature_agent_write_code" : "A2FYQ8K4CG:3",
  "feature_agent_validate" : "PUFTNPNB54:3",
  "feature_suggester" : "H3EPIZ7NIP:3",
  "analysis_agent_think" : "N8HR6ATR60:3",
  "analysis_agent_write_code" : "Q2Q371FEKT:3",
  "analysis_agent_chart_suggestion" : "EC7LSY02QR:3",
  "analysis_agent_interpret" : "FSZC2XYIGR:3",
  "analysis_agent_drilldown" : "HPLYFJOPF7:3",
  "analysis_designer_template_match" : "SP5RSZVKJ0:3",
  "analysis_designer_chart" : "NSE77L2OQI:3",
  "analysis_suggester" : "T55QEVWPGQ:3",
  "drilldown_agent" : "L9OOWU040Z:3",
  "drilldown_agent_more" : "KQHBQPEJVZ:3",
  "chat_agent" : "8HH74IYA9Z:2",
  "chat_tools" : "YW8NBKOAU3:2",
  "chat_review" : "PIWG1YVN61:2",
  "audit_agent" : "BBEA7GIIBA:4",
  "overall_analysis_agent" : "WQLYTHR71Q:3",
  "report_final_summary_agent" : "908YYO0K5S:3",
  "chat_agent" : "8HH74IYA9Z:3"
}
