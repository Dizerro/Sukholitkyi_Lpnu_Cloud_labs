# Ключ доступу до приймача. Генерується Terraform, у репозиторій не потрапляє:
# лежить у стані Terraform (файл стану в .gitignore) і виводиться командою
#   terraform output -raw api_key
resource "random_password" "api_key" {
  length  = 40
  special = false
}
