# ========================================================================
# ЗАПРОС A ДЛЯ ЗАМЕРОВ.
# Отправляет GraphQL-запрос на локальный HTTP-сервер и печатает JSON.
# Аргумент командной строки: ALL или имя статуса заказа.
# ========================================================================

"""Один запрос A; вывод пригоден для фиксации числа SQL-запросов в журнале."""
# Импортируем нужные классы, функции или модули; зависимости перечислены в requirements.
import json
# Импортируем нужные классы, функции или модули; зависимости перечислены в requirements.
import sys
# Импортируем нужные классы, функции или модули; зависимости перечислены в requirements.
import urllib.request

# Вычисляем или сохраняем значение, которое используется в следующих операциях.
QUERY = '''query A($status: OrderStatus) {
  orders(status: $status) {
    id status total customerName
    restaurant { name }
    items { quantity price dish { name } }
  }
}'''
# Вычисляем или сохраняем значение, которое используется в следующих операциях.
status = sys.argv[1] if len(sys.argv) > 1 else "ALL"
# Вычисляем или сохраняем значение, которое используется в следующих операциях.
variables = {} if status == "ALL" else {"status": status}
# Вычисляем или сохраняем значение, которое используется в следующих операциях.
request = urllib.request.Request("http://localhost:8000/graphql", data=json.dumps({"query": QUERY, "variables": variables}).encode(), headers={"Content-Type": "application/json"})
# Открываем контекстный менеджер, гарантирующий закрытие ресурса.
with urllib.request.urlopen(request) as response:
    result = json.load(response)
# Проверяем инвариант; при неверном условии возникает AssertionError.
assert not result.get("errors"), result
# Выводим диагностическое сообщение в консоль.
print(json.dumps({"query": QUERY, "variables": variables, "response": result}, ensure_ascii=False, indent=2))
