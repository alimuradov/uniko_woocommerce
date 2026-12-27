import os
import time
import requests
from decimal import Decimal, ROUND_HALF_UP
from datetime import datetime, timedelta


STOCK_QUANT = Decimal("0.000001")

# Ключи мета-полей, в которых тема показывает остатки по филиалам.
# Сюда входят текущие филиалы и старые названия, которые ещё могут
# встречаться в товарах. Чужие meta-поля синк трогать не должен.
BRANCH_META_KEYS = [
    "Аптека №149 (ул. Пушкина 50)",
    "Аптека №149 (ул. 345 ДСД 17)",
    "Аптека №149 (ул. Сальмана 87А)",
    "Аптека №149 (ул. Хизроева 8)",
    "Аптека №149 (Агасиева 26А)",
    "Аптека №149 (г. Даг. Огни)",
    "Аптека №149 (Ленина 86)",
    "Аптека №149 (Шеболдаева 49в)",
    "Аптека №149 (Агасиева 17А)",
    "Аптека №149 (второй отдел)",
    "Аптека №149 (Даг. Огни ул. Революции 52б)",
    "Аптека №149 (ТЦ Глобус)",
    "Агасиева 17а",
    "ПФ (второй отдел)",
    "г. Огни ул. Революции 52б",
    "Аптека №149",
]

def ru_to_lat(st):
    if st == 'ПФ (второй отдел)':
        return 'parafarm'
    if st == 'Аптека №149 (Шеболдаева 49в)':
        return 'sheboldaeva'    
    elif st == 'Аптека №149 (ул. Хизроева 8)':
        return 'xizroeva'
    elif st == 'Аптека №149 (Агасиева 26А)':
        return 'agasieva26'            
    elif st == 'Агасиева 17а':
        return 'agasieva17'
    elif st == 'Аптека №149 (Ленина 86)':
        return 'lenina86'
    elif st == 'Аптека №149 (ул. 345 ДСД 17)':
        return '345'
    elif st == 'Аптека №149 (ул. Сальмана 87А)':
        return 'salmana'
    elif st == 'Аптека №149 (г. Даг. Огни)':
        return 'ogni'
    elif st == 'Аптека №149 (ТЦ Глобус)':
        return 'globus'
    elif st == 'Аптека №149 (ул. Пушкина 50)':
        return 'pushkina'
    elif st == 'г. Огни ул. Революции 52б':
        return 'ogni_2'
    else:
        return '' 
    

def get_attribute_id_by_name(existing_attributes, attribute_name):
    for attribute in existing_attributes:
        if attribute.get("name") == attribute_name:
            return attribute.get("id")
    return None


def group_products_by_codtmc(products):
    grouped_products = {}
    for product in products:
        codtmc = product['codtmc']
        if codtmc in grouped_products:
            grouped_products[codtmc].append(product)
        else:
            grouped_products[codtmc] = [product]
    return grouped_products


def get_field_values(objects, key):
    field_values = []  # Список для хранения значений поля

    for obj in objects:
        value = obj.get(key)
        if value:
            field_values.append(value)

    return field_values

def get_unique_field_values(objects, key):
    field_values = set()  # Множество для хранения уникальных значений поля

    for obj in objects:
        value = obj.get(key)
        if value:
            field_values.add(value)

    return list(field_values)


def get_sorted_unique_field_values(objects, key):
    return sorted(get_unique_field_values(objects, key), key=lambda value: str(value))


def _stock_decimal(value):
    return Decimal(str(value if value is not None else 0)).quantize(
        STOCK_QUANT,
        rounding=ROUND_HALF_UP,
    )


def format_stock(value):
    """Каноническая строка остатка без экспоненты и хвостов float."""
    rendered = format(_stock_decimal(value), "f")
    if "." in rendered:
        rendered = rendered.rstrip("0").rstrip(".")
    return rendered


def normalize_product_name(name):
    """Приводит имя к виду, которое сохраняет WordPress (без обратных слэшей)."""
    return str(name or "").replace("\\", "").strip()


def stock_number(value):
    """Число для JSON: int для целых, float для дробных остатков."""
    decimal_value = _stock_decimal(value)
    if decimal_value == decimal_value.to_integral_value():
        return int(decimal_value)
    return float(decimal_value)


def generate_variations(objects, existing_attributes):
    variations = []  # Список для хранения значений поля
    for obj in objects:
        attributes = []
        attribute_filial = {
            "id": get_attribute_id_by_name(existing_attributes, "Филиал"),
            "option": obj['namepodr']
        }
        attributes.append(attribute_filial)

        attribute_price = {
            "id": get_attribute_id_by_name(existing_attributes, "Цена"),
            "option": obj['price']
        }
        attributes.append(attribute_price)

        attribute_ost = {
            "id": get_attribute_id_by_name(existing_attributes, "Остаток"),
            "option": obj['ost']
        }                
        attributes.append(attribute_ost)
        
        variation = {
            "regular_price": obj['price'],
            "price": obj['price'],
            "attributes": attributes

        }
        variations.append(variation)

    return variations


def get_stocks_meta(obj):
    # Словарь для хранения суммарных остатков по филиалам
    stocks_by_filial = {}

    # Группируем остатки по namepodr
    for item in obj:
        stock_name = item['namepodr']
        try:
            stock_ost = _stock_decimal(item['ost'])  # Преобразуем остаток в Decimal
        except (ValueError, TypeError):
            stock_ost = Decimal("0")  # Если остаток некорректен, считаем его нулевым

        if stock_name in stocks_by_filial:
            stocks_by_filial[stock_name] += stock_ost
        else:
            stocks_by_filial[stock_name] = stock_ost

    # Преобразуем словарь в список мета-полей
    stocks_meta = [
        {'key': stock_name, 'value': format_stock(stock_ost)}
        for stock_name, stock_ost in stocks_by_filial.items()
    ]

    return stocks_meta


def calculate_total_ost(obj):
    total_ost = sum(
        (_stock_decimal(item['ost']) for item in obj),
        Decimal("0"),
    )
    return stock_number(total_ost)


def find_min_price(obj):
    min_price = min(item['price'] for item in obj)
    return min_price

def find_max_price(obj):
    max_price = max(item['price'] for item in obj)
    return max_price



def update_variations(existing_variations, new_stocks):
    updated_variations = []

    for existing_variation in existing_variations:
        # Находим соответствующую партию по атрибутам вариации
        pass


def strtobool (val):
    """Convert a string representation of truth to true (1) or false (0).
    True values are 'y', 'yes', 't', 'true', 'on', and '1'; false values
    are 'n', 'no', 'f', 'false', 'off', and '0'.  Raises ValueError if
    'val' is anything else.
    """
    if val in ('y', 'yes', 't', 'true', 'on', '1'):
        return 1
    elif val in ('n', 'no', 'f', 'false', 'off', '0'):
        return 0
    else:
        raise ValueError("invalid truth value %r" % (val,))
    

def get_latest_date(objects):
    valid_dates = []  # Список для хранения действительных дат

    for obj in objects:
        date_str = obj.get('datevalid')
        if date_str:
            try:
                date = datetime.strptime(date_str, '%d.%m.%Y')
                valid_dates.append(date)
            except ValueError:
                pass  # Пропустить неверные форматы дат

    if valid_dates:
        latest_date = max(valid_dates)
    else:
        latest_date = datetime.now() + timedelta(days=365 * 3)  # Текущая дата + 3 года

    return latest_date.isoformat()    


def send_telegram_message(message):
    """
    Отправляет сообщение в группу Telegram.

    Аргументы:
    message (str): Текст сообщения.

    Для работы нужны переменные окружения:
    TB_BOT_TOKEN, TG_CHAT_ID и, при необходимости, TG_PROXY_URL.
    """
    token = os.getenv("TB_BOT_TOKEN")
    chat_id = os.getenv("TG_CHAT_ID")
    if not token or not chat_id:
        raise RuntimeError("Не заданы TB_BOT_TOKEN и/или TG_CHAT_ID")

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    proxy = (os.getenv("TG_PROXY_URL") or "").strip()
    proxies = {"http": proxy, "https": proxy} if proxy else None
    payload = {
        "chat_id": chat_id,
        "text": (message or "")[:4096],
        "disable_web_page_preview": True,
    }

    last_response = None
    last_error = None
    for attempt in range(3):
        try:
            response = requests.post(
                url,
                data=payload,
                proxies=proxies,
                timeout=30,
            )
        except requests.RequestException as exc:
            last_response = None
            last_error = exc
            if "403" in str(exc):
                raise RuntimeError(
                    "Прокси отклонил подключение (403). "
                    "Проверь allowlist IP рабочей машины."
                ) from exc
        else:
            last_response = response
            if response.status_code not in (429, 500, 502, 503, 504):
                return response
        if attempt < 2:
            time.sleep(2 * (attempt + 1))

    if last_response is not None:
        return last_response
    # Не выводим URL: в нём находится токен бота.
    raise RuntimeError(
        f"Не удалось отправить сообщение в Telegram ({type(last_error).__name__})"
    )
