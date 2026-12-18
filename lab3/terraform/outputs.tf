output "ingest_url" {
  description = "Публічна адреса приймача (її отримує емулятор)"
  value       = "${aws_apigatewayv2_api.ingest.api_endpoint}/measurements"
}

output "api_key" {
  description = "Ключ доступу: terraform output -raw api_key"
  value       = random_password.api_key.result
  sensitive   = true
}

output "queue_url" {
  value = aws_sqs_queue.measurements.url
}

output "receiver_function_name" {
  value = aws_lambda_function.receiver.function_name
}

output "processor_function_name" {
  value = aws_lambda_function.processor.function_name
}

output "dlq_url" {
  value = aws_sqs_queue.dlq.url
}

output "db_endpoint" {
  value = aws_db_instance.main.address
}
