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
