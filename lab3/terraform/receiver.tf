# Функція-приймач: ключ, валідація, повідомлення в чергу.

data "archive_file" "receiver" {
  type        = "zip"
  source_dir  = "${path.module}/../functions/receiver"
  output_path = "${path.module}/build/receiver.zip"
  excludes    = ["__pycache__"]
}

resource "aws_cloudwatch_log_group" "receiver" {
  name              = "/aws/lambda/${var.project}-receiver"
  retention_in_days = var.log_retention_days
}

data "aws_iam_policy_document" "lambda_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "receiver" {
  name               = "${var.project}-receiver"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume.json
}

# Мінімальні права: писати журнал у власну групу і надсилати повідомлення в одну чергу.
data "aws_iam_policy_document" "receiver" {
  statement {
    actions   = ["logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["${aws_cloudwatch_log_group.receiver.arn}:*"]
  }
  statement {
    actions   = ["sqs:SendMessage"]
    resources = [aws_sqs_queue.measurements.arn]
  }
}

resource "aws_iam_role_policy" "receiver" {
  role   = aws_iam_role.receiver.id
  policy = data.aws_iam_policy_document.receiver.json
}

resource "aws_lambda_function" "receiver" {
  function_name = "${var.project}-receiver"
  role          = aws_iam_role.receiver.arn

  runtime       = "python3.13"
  architectures = ["arm64"]
  handler       = "app.handler"
  memory_size   = var.receiver_memory_mb
  timeout       = 5

  filename         = data.archive_file.receiver.output_path
  source_code_hash = data.archive_file.receiver.output_base64sha256

  # Ключ і адреса черги задаються змінними середовища з Terraform, у коді їх немає.
  environment {
    variables = {
      QUEUE_URL = aws_sqs_queue.measurements.url
      API_KEY   = random_password.api_key.result
      LOG_LEVEL = "INFO"
    }
  }

  # reserved_concurrent_executions не задаємо: у цьому акаунті ліміт усіх функцій разом
  # лише 10 одночасних виконань, і AWS не дозволяє резервувати з такого ліміту.
  # Захист від перевантаження: коротка функція, таймаути клієнта SQS і throttling у API Gateway.

  depends_on = [aws_cloudwatch_log_group.receiver, aws_iam_role_policy.receiver]
}
