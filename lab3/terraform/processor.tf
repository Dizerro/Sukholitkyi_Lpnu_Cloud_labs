# Обробник вимірювань: тригер з черги, запис у PostgreSQL.

# Спільний шар: драйвер бази (pg8000, чистий Python) + наш модуль підключення + CA-сертифікати RDS.
# Збирається скриптом при зміні залежностей (потрібні python3, pip і доступ до інтернету на вашому комп'ютері).
resource "null_resource" "layer" {
  triggers = {
    requirements = filesha256("${path.module}/../functions/layer/requirements.txt")
    common       = sha256(join("", [for f in fileset("${path.module}/../functions/common", "**/*.py") : filesha256("${path.module}/../functions/common/${f}")]))
    script       = filesha256("${path.module}/../scripts/build_layer.sh")
  }

  provisioner "local-exec" {
    command = "bash ${path.module}/../scripts/build_layer.sh"
  }
}

data "archive_file" "layer" {
  type        = "zip"
  source_dir  = "${path.module}/build/layer"
  output_path = "${path.module}/build/layer.zip"
  depends_on  = [null_resource.layer]
}

resource "aws_lambda_layer_version" "common" {
  layer_name               = "${var.project}-common"
  filename                 = data.archive_file.layer.output_path
  source_code_hash         = data.archive_file.layer.output_base64sha256
  compatible_runtimes      = ["python3.13"]
  compatible_architectures = ["arm64"]
}

data "archive_file" "processor" {
  type        = "zip"
  source_dir  = "${path.module}/../functions/processor"
  output_path = "${path.module}/build/processor.zip"
  excludes    = ["__pycache__"]
}

resource "aws_cloudwatch_log_group" "processor" {
  name              = "/aws/lambda/${var.project}-processor"
  retention_in_days = var.log_retention_days
}

resource "aws_iam_role" "processor" {
  name               = "${var.project}-processor"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume.json
}

data "aws_iam_policy_document" "processor" {
  statement {
    actions   = ["logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["${aws_cloudwatch_log_group.processor.arn}:*"]
  }
  statement {
    actions   = ["sqs:ReceiveMessage", "sqs:DeleteMessage", "sqs:GetQueueAttributes"]
    resources = [aws_sqs_queue.measurements.arn]
  }
  # Функція в VPC створює мережевий інтерфейс. Ці дії AWS не дозволяє обмежити конкретним ресурсом.
  statement {
    actions = [
      "ec2:CreateNetworkInterface",
      "ec2:DescribeNetworkInterfaces",
      "ec2:DeleteNetworkInterface",
      "ec2:AssignPrivateIpAddresses",
      "ec2:UnassignPrivateIpAddresses",
    ]
    resources = ["*"]
  }
}

resource "aws_iam_role_policy" "processor" {
  role   = aws_iam_role.processor.id
  policy = data.aws_iam_policy_document.processor.json
}

resource "aws_lambda_function" "processor" {
  function_name = "${var.project}-processor"
  role          = aws_iam_role.processor.arn

  runtime       = "python3.13"
  architectures = ["arm64"]
  handler       = "app.handler"
  memory_size   = var.processor_memory_mb
  timeout       = var.processor_timeout_seconds
  layers        = [aws_lambda_layer_version.common.arn]

  filename         = data.archive_file.processor.output_path
  source_code_hash = data.archive_file.processor.output_base64sha256

  vpc_config {
    subnet_ids         = aws_subnet.private[*].id
    security_group_ids = [aws_security_group.lambda_db.id]
  }

  # Пароль до бази генерує Terraform і передає змінною середовища; у репозиторії його немає.
  environment {
    variables = {
      DB_HOST     = aws_db_instance.main.address
      DB_NAME     = aws_db_instance.main.db_name
      DB_USER     = aws_db_instance.main.username
      DB_PASSWORD = random_password.db.result
      LOG_LEVEL   = "INFO"
    }
  }

  depends_on = [aws_cloudwatch_log_group.processor, aws_iam_role_policy.processor]
}

# Тригер: нові повідомлення в черзі. Функцію викликає сам сервіс Lambda (мережа функції для цього не потрібна).
resource "aws_lambda_event_source_mapping" "processor" {
  event_source_arn                   = aws_sqs_queue.measurements.arn
  function_name                      = aws_lambda_function.processor.arn
  batch_size                         = var.processor_batch_size
  maximum_batching_window_in_seconds = var.processor_batch_window_seconds

  # Невдалі повідомлення повертаються в чергу поодинці, успішні з тієї ж пачки видаляються.
  function_response_types = ["ReportBatchItemFailures"]

  # Обмеження одночасності без резервування (резервувати з ліміту 10 не можна).
  scaling_config {
    maximum_concurrency = var.processor_max_concurrency
  }
}
