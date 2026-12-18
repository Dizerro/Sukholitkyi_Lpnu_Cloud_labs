variable "region" {
  default = "eu-north-1"
}

variable "project" {
  description = "Префікс імен усіх ресурсів"
  default     = "iot-pipeline"
}

variable "log_retention_days" {
  description = "Скільки днів зберігати журнали функцій"
  default     = 7
}

variable "receiver_memory_mb" {
  description = "Пам'ять функції-приймача (разом з нею пропорційно росте CPU)"
  default     = 256
}

variable "api_throttle_rate" {
  description = "Обмеження частоти запитів до API, запитів за секунду (захист від вичерпання одночасних виконань Lambda)"
  default     = 200
}

variable "api_throttle_burst" {
  description = "Дозволений сплеск запитів понад api_throttle_rate"
  default     = 400
}

variable "vpc_cidr" {
  default = "10.20.0.0/16"
}

variable "db_instance_class" {
  default = "db.t4g.micro"
}

variable "db_allocated_storage" {
  description = "Розмір диска бази, ГБ"
  default     = 20
}

variable "db_engine_version" {
  description = "Основна версія PostgreSQL (мінорна обирається сервісом)"
  default     = "16"
}

variable "processor_memory_mb" {
  default = 256
}

variable "processor_timeout_seconds" {
  description = "Таймаут обробника. Visibility timeout черги береться як 6 таких таймаутів."
  default     = 15
}

variable "processor_batch_size" {
  description = "Скільки повідомлень обробник отримує за один виклик (максимум для SQS 10 без вікна збирання)"
  default     = 10
}

variable "processor_batch_window_seconds" {
  description = "Скільки секунд чекати, щоб набрати повну пачку"
  default     = 2
}

variable "processor_max_concurrency" {
  description = "Максимум одночасних виконань обробника. Ліміт акаунта 10, решта потрібна приймачу."
  default     = 3
}

variable "max_receive_count" {
  description = "Скільки разів повідомлення пробують обробити, перш ніж воно потрапить у чергу недоставлених"
  default     = 3
}
