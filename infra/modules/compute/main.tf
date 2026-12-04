# ----------------------------------------------------------------------------------------------
# Module: compute
#
# Everything that runs and serves the backend container:
#   - internal Application Load Balancer, target group (health check) and listener
#   - ECS: log group, cluster, task definition (the container recipe) and service
#
# locals.ecs_environment builds the container's environment variables (DDB_*, S3_BUCKET, CORS_ORIGINS,
# BEDROCK_*, ALLOW_ANON, ENTRA_*). Moved unchanged from load_balancer.tf, ecs.tf and locals.tf.
# The only logic change: the ECS service no longer lists the IAM policy attachment in depends_on (it
# lives in another module); the iam module's output waits for it instead, which gives the same order.
# ----------------------------------------------------------------------------------------------

locals {
  # Names below are the ones the backend reads (backend/app/config.py, deploy/taskdef.json).
  # DDB_DOCS switches the backend to AWS storage (S3_BUCKET only holds the downloadable files);
  # without it the backend falls back to local files.
  ecs_environment = concat([
    { name = "CORS_ORIGINS", value = join(",", var.cors_origins) },
    # Only the frontend's own origin may call the API from a browser: no localhost ports in a deployed environment.
    { name = "CORS_ALLOW_LOCALHOST", value = "0" },
    { name = "BEDROCK_PROMPT_IDS", value = jsonencode(var.bedrock_prompt_ids) },
    { name = "AWS_REGION", value = var.aws_region },
    { name = "TRANSLATE_REGION", value = var.aws_region },
    { name = "S3_BUCKET", value = var.s3_bucket_name },
    { name = "DDB_DOCS", value = lookup(var.dynamodb_table_names, "docs", "") },
    { name = "DDB_PROFILES", value = lookup(var.dynamodb_table_names, "profiles", "") },
    { name = "DDB_AUDIT", value = lookup(var.dynamodb_table_names, "audit_log", "") },
    { name = "DDB_CHATS", value = lookup(var.dynamodb_table_names, "chats", "") }
    ], var.enable_bedrock ? [
    { name = "BEDROCK_REGION", value = var.aws_region },
    { name = "BEDROCK_CHEAP_MODEL", value = var.bedrock_cheap_model_id },
    { name = "BEDROCK_DEFAULT_MODEL", value = var.bedrock_default_model_id },
    { name = "BEDROCK_STRONG_MODEL", value = var.bedrock_strong_model_id }
    ] : [],
    # SensiWatch API: the URL and program are plain settings, the credentials arrive as secrets (container_secrets).
    # SWP_CACHE=0: no trip data is kept on the container's disk (the client does not allow storing their data).
    var.enable_swp ? concat(
      [
        { name = "SWP_BASE_URL", value = var.swp_base_url },
        { name = "SWP_CACHE", value = "0" }
      ],
      var.swp_program_id != "" ? [{ name = "SWP_PROGRAM_ID", value = var.swp_program_id }] : []
    ) : [],
    var.allow_anon ? [{ name = "ALLOW_ANON", value = "1" }] : [],
    var.entra_tenant_id != "" && var.entra_client_id != "" ? [
      { name = "ENTRA_TENANT_ID", value = var.entra_tenant_id },
      { name = "ENTRA_CLIENT_ID", value = var.entra_client_id }
  ] : [])
}

resource "aws_lb" "backend" {
  name               = "${var.project}-alb-${var.environment}"
  internal           = true
  load_balancer_type = "application"
  security_groups    = [var.alb_security_group_id]
  subnets            = var.private_subnet_ids
  idle_timeout       = var.alb_idle_timeout_seconds

  tags = {
    Name = "${var.project}-alb-${var.environment}"
  }
}

resource "aws_lb_target_group" "backend" {
  name        = "${var.project}-alb-tg-${var.environment}"
  port        = var.container_port
  protocol    = "HTTP"
  target_type = "ip"
  vpc_id      = var.vpc_id

  health_check {
    enabled             = true
    path                = var.health_check_path
    matcher             = var.health_check_matcher
    port                = "traffic-port"
    protocol            = "HTTP"
    interval            = var.health_check_interval_seconds
    timeout             = var.health_check_timeout_seconds
    healthy_threshold   = var.health_check_healthy_threshold
    unhealthy_threshold = var.health_check_unhealthy_threshold
  }

  tags = {
    Name = "${var.project}-alb-tg-${var.environment}"
  }
}

# ACM certificate for the HTTPS listener (optional: create_alb_certificate = true).
# DNS validation is done by the DNS team: they add the CNAME shown in the alb_certificate_validation_records
# output. There is deliberately NO aws_acm_certificate_validation resource here, because it waits for the
# certificate to be issued and would hang the first apply while the DNS team has not added the record yet.
# Flow: apply 1 (listener HTTP) -> DNS team adds the records -> certificate Issued -> apply 2 (listener HTTPS).
resource "aws_acm_certificate" "alb" {
  count = var.create_alb_certificate ? 1 : 0

  domain_name       = var.alb_certificate_domain
  validation_method = "DNS"

  lifecycle {
    create_before_destroy = true

    precondition {
      condition     = var.alb_certificate_domain != ""
      error_message = "alb_certificate_domain must be set when create_alb_certificate = true."
    }
  }

  tags = {
    Name = "${var.project}-alb-cert-${var.environment}"
  }
}

locals {
  # The certificate this module created, or the ARN of one that already exists (made by hand or by another team).
  listener_certificate_arn = var.create_alb_certificate ? aws_acm_certificate.alb[0].arn : var.alb_certificate_arn
}

resource "aws_lb_listener" "http" {
  load_balancer_arn = aws_lb.backend.arn
  port              = var.alb_listener_port
  protocol          = var.alb_listener_protocol
  certificate_arn   = var.alb_listener_protocol == "HTTPS" ? local.listener_certificate_arn : null
  ssl_policy        = var.alb_listener_protocol == "HTTPS" ? "ELBSecurityPolicy-TLS13-1-2-2021-06" : null

  default_action {
    type             = "forward"
    target_group_arn = aws_lb_target_group.backend.arn
  }

  tags = {
    Name = "${var.project}-alb-listener-${var.environment}"
  }

  lifecycle {
    precondition {
      condition     = var.alb_listener_protocol != "HTTPS" || local.listener_certificate_arn != ""
      error_message = "An HTTPS listener needs a certificate: set create_alb_certificate = true with alb_certificate_domain, or give alb_certificate_arn."
    }
    # The protocol and the port are separate settings; this catches changing only one of them.
    precondition {
      condition     = var.alb_listener_protocol != "HTTPS" || var.alb_listener_port != 80
      error_message = "HTTPS is normally served on port 443: set alb_listener_port = 443 together with alb_listener_protocol = \"HTTPS\"."
    }
  }
}

resource "aws_cloudwatch_log_group" "backend" {
  name              = "/ecs/${var.project}-task-ecs-${var.environment}"
  retention_in_days = var.log_retention_days

  tags = {
    Name = "${var.project}-ecs-logs-${var.environment}"
  }
}

resource "aws_ecs_cluster" "backend" {
  name = "${var.project}-ecs-${var.environment}"

  setting {
    name  = "containerInsights"
    value = var.enable_container_insights ? "enabled" : "disabled"
  }

  tags = {
    Name = "${var.project}-ecs-${var.environment}"
  }
}

resource "aws_ecs_task_definition" "backend" {
  family                   = "${var.project}-task-ecs-${var.environment}"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = tostring(var.ecs_cpu)
  memory                   = tostring(var.ecs_memory)
  execution_role_arn       = var.ecs_execution_role_arn
  task_role_arn            = var.ecs_task_role_arn

  runtime_platform {
    operating_system_family = "LINUX"
    cpu_architecture        = var.cpu_architecture
  }

  container_definitions = jsonencode([
    {
      name      = "backend"
      image     = "${var.ecr_repository_url}:${var.image_tag}"
      essential = true

      portMappings = [
        {
          containerPort = var.container_port
          hostPort      = var.container_port
          protocol      = "tcp"
        }
      ]

      environment = local.ecs_environment
      secrets     = var.container_secrets

      logConfiguration = {
        logDriver = "awslogs"
        options = {
          awslogs-group         = aws_cloudwatch_log_group.backend.name
          awslogs-region        = var.aws_region
          awslogs-stream-prefix = "ecs"
        }
      }
    }
  ])

  lifecycle {
    precondition {
      condition     = !var.enable_swp || var.swp_base_url != ""
      error_message = "enable_swp is true but swp_base_url is empty: set swp_base_url (the SensiWatch API address) in terraform.tfvars."
    }
  }

  tags = {
    Name = "${var.project}-task-ecs-${var.environment}"
  }
}

resource "aws_ecs_service" "backend" {
  name            = "${var.project}-service-ecs-${var.environment}"
  cluster         = aws_ecs_cluster.backend.id
  task_definition = aws_ecs_task_definition.backend.arn
  desired_count   = var.desired_count
  launch_type     = "FARGATE"

  deployment_minimum_healthy_percent = 100
  deployment_maximum_percent         = 200

  deployment_circuit_breaker {
    enable   = true
    rollback = true
  }

  network_configuration {
    subnets          = var.private_subnet_ids
    security_groups  = [var.ecs_security_group_id]
    assign_public_ip = false
  }

  load_balancer {
    target_group_arn = aws_lb_target_group.backend.arn
    container_name   = "backend"
    container_port   = var.container_port
  }

  depends_on = [
    aws_lb_listener.http
  ]

  tags = {
    Name = "${var.project}-service-ecs-${var.environment}"
  }
}
