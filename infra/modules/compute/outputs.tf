output "listener_arn" {
  description = "ARN of the load balancer listener (API Gateway forwards to it)."
  value       = aws_lb_listener.http.arn
}

output "alb_dns_name" {
  description = "Internal load balancer DNS name (private, for debugging)."
  value       = aws_lb.backend.dns_name
}

output "alb_certificate_arn" {
  description = "ARN of the ACM certificate created by this module, or \"\" when none was created."
  value       = var.create_alb_certificate ? aws_acm_certificate.alb[0].arn : ""
}

output "alb_certificate_status" {
  description = "Certificate status at the last apply (PENDING_VALIDATION until the DNS team adds the record, then ISSUED)."
  value       = var.create_alb_certificate ? aws_acm_certificate.alb[0].status : ""
}

output "alb_certificate_validation_records" {
  description = "DNS records the DNS team must add so ACM can validate the certificate."
  value = var.create_alb_certificate ? [
    for o in aws_acm_certificate.alb[0].domain_validation_options : {
      name  = o.resource_record_name
      type  = o.resource_record_type
      value = o.resource_record_value
    }
  ] : []
}

output "cluster_name" {
  description = "ECS cluster name."
  value       = aws_ecs_cluster.backend.name
}

output "service_name" {
  description = "ECS service name."
  value       = aws_ecs_service.backend.name
}

output "backend_log_group_name" {
  description = "CloudWatch log group of the backend container."
  value       = aws_cloudwatch_log_group.backend.name
}
