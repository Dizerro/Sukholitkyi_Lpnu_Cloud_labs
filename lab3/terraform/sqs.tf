# Основна черга вимірювань. Стандартна черга: найвища пропускна здатність, доставка
# «щонайменше раз» (можливі дублі, тому обробка має бути ідемпотентною: завдання 3).
resource "aws_sqs_queue" "measurements" {
  name = "${var.project}-measurements"

  # Невидимість повідомлення після отримання обробником. AWS радить не менше ніж у 6 разів
  # більше за таймаут функції-обробника (завдання 3: 15 с, тобто 90 с), інакше повідомлення повернеться
  # в чергу, поки його ще обробляють.
  visibility_timeout_seconds = var.processor_timeout_seconds * 6

  message_retention_seconds = 345600 # 4 доби
  receive_wait_time_seconds = 20     # довге опитування: менше порожніх запитів
  sqs_managed_sse_enabled   = true   # шифрування на боці сервісу

  # Повідомлення, яке не вдалося обробити max_receive_count разів, переходить у чергу недоставлених,
  # а не повертається в основну нескінченно.
  redrive_policy = jsonencode({
    deadLetterTargetArn = aws_sqs_queue.dlq.arn
    maxReceiveCount     = var.max_receive_count
  })
}

# Черга недоставлених повідомлень. Зберігаємо максимально довго (14 діб), щоб було коли розібрати.
resource "aws_sqs_queue" "dlq" {
  name                      = "${var.project}-measurements-dlq"
  message_retention_seconds = 1209600
  sqs_managed_sse_enabled   = true
}
