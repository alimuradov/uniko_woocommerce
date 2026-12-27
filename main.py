import argparse
import datetime
import os
import sys
from collections import defaultdict
from decimal import Decimal

from dbfread import DBF

from utils import api, wpcli_sync
from utils.utils import ru_to_lat, send_telegram_message


DEFAULT_MAX_DBF_AGE_DAYS = 1


class StaleDataError(Exception):
    pass


def get_file_modification_date(file_path):
    try:
        modified_ts = os.path.getmtime(file_path)
        return datetime.datetime.fromtimestamp(modified_ts).date()
    except OSError:
        return None


def get_dbf_export_date(file_path):
    """Дата экспорта из заголовка DBF, с откатом на mtime файла."""
    try:
        dbf = DBF(file_path, encoding='cp866', load=False)
        if dbf.date:
            return dbf.date
    except Exception:
        pass
    return get_file_modification_date(file_path)


def get_max_dbf_age_days():
    raw = os.getenv("MAX_DBF_AGE_DAYS", str(DEFAULT_MAX_DBF_AGE_DAYS))
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return DEFAULT_MAX_DBF_AGE_DAYS


def check_dbf_freshness(file_dates, allow_stale):
    if allow_stale:
        return

    max_age = get_max_dbf_age_days()
    today = datetime.date.today()
    stale = []
    for filename, file_date in file_dates.items():
        if file_date is None:
            stale.append(f"{filename}: дата не определена")
            continue
        age_days = (today - file_date).days
        if age_days > max_age:
            stale.append(
                f"{filename}: {file_date.isoformat()} (возраст {age_days} дн.)"
            )

    if stale:
        raise StaleDataError(
            "DBF устарели: " + ", ".join(stale)
            + f". Допустимый возраст: {max_age} дн. Запуск остановлен; "
              "для аварийного запуска используйте --allow-stale."
        )


def get_stocks_seconds_dbf():
    # получаем остатки второй аптечной сети

    # Укажите путь к вашему файлу .dbf
    files_catalog_path = os.getenv("FILES_CATALOG_PATH")
    dbf_file_path = os.path.join(files_catalog_path, 'agasieva.dbf')
    agasieva_file_date = get_dbf_export_date(dbf_file_path)
    pills = DBF(dbf_file_path, encoding='cp866')
    stocks = []
    # для катлога
    for item in pills:
        goods_row = {
            'name': item['NAMETMC'],  # Наименование товара
            'ost': item['OST'],  # Остаток товара
            'price': item['PRICE'],  # Цена
            'mnn': item['MNN'].strip(),  # Международное непотентованное название
            'slugpodr': ru_to_lat(item['NAMEPODR'].strip()),  # Slug аптеки
            'namepodr': item['NAMEPODR'].strip(),  # Название аптеки
            'isrecept': item['ISRECEPT'],  # Рецептурный
            'farmgroup': item['FARMGROUP'].strip(),  # Фармгруппа
            'measure': item['MEASURE'].strip(),  # Единица измерения
            'delupak': item['DELUPAK'],  # Количество единиц в упаковке
            'islife': item['ISLIFE'],  # ЖНВЛ
            'group': item['GROUP'].strip(),  # Группа товара
            'codtmc': item['CODTMC'],  # Код товара
            'factory': item['FACTORY'].strip(),  # Производитель
            'category': item['CATEGORY'].strip(),  # Категория товара
            'datevalid': item['DATEVALID'],  # Срок годности
            'brand': item['BRAND'].strip(),  # Бренд
            'pricedeli': item['PRICEDELI'],  # Цена закупки
            'scancod': item['SCANCOD'].strip(),  # Штрихкод
        }
        stocks.append(goods_row)

    return stocks, agasieva_file_date


def get_max_valid_date(rows):
    best_date = None
    best_text = ''
    for row in rows:
        date_text = (row.get('datevalid') or '').strip()
        if not date_text:
            continue
        try:
            date_value = datetime.datetime.strptime(date_text, '%d.%m.%Y')
        except ValueError:
            continue
        if best_date is None or date_value > best_date:
            best_date = date_value
            best_text = date_text
    return best_text


def aggregate_secondary_stocks(rows):
    """Схлопывает партии второй сети по штрихкоду и филиалу.

    В одной комбинации может быть несколько партий. Раньше бралась только
    первая, остальные остатки терялись. Здесь остатки суммируются, а срок
    годности берётся максимальный из валидных дат.
    """
    grouped = defaultdict(list)
    for stock in rows:
        key = (stock['scancod'].strip(), stock['namepodr'].strip())
        grouped[key].append(stock)

    by_scancod = defaultdict(list)
    for (scancod, _namepodr), group in grouped.items():
        aggregated = group[0].copy()
        aggregated['ost'] = sum(
            (Decimal(str(item['ost'])) for item in group),
            Decimal('0'),
        )
        aggregated['datevalid'] = get_max_valid_date(group)
        by_scancod[scancod].append(aggregated)

    return by_scancod


def get_stocks_from_dbf(allow_stale=False):
    # Укажите путь к вашему файлу .dbf
    files_catalog_path = os.getenv("FILES_CATALOG_PATH")
    dbf_file_path = os.path.join(files_catalog_path, 'ost.dbf')
    agasieva_file_path = os.path.join(files_catalog_path, 'agasieva.dbf')

    ost_file_date = get_dbf_export_date(dbf_file_path)
    agasieva_file_date = get_dbf_export_date(agasieva_file_path)
    file_dates = {
        'ost.dbf': ost_file_date,
        'agasieva.dbf': agasieva_file_date,
    }
    check_dbf_freshness(file_dates, allow_stale)

    pills = DBF(dbf_file_path, encoding='cp866')

    stocks = []

    # Список филиалов
    filial_list = set()

    # получаем остатки аптечной сети Панацея
    stocks_panaceya, _ = get_stocks_seconds_dbf()
    panaceya_by_scancod = aggregate_secondary_stocks(stocks_panaceya)

    # Множество для отслеживания комбинаций scancod + namepodr только для stocks_panaceya
    added_panaceya_combinations = set()

    # Обрабатываем первую сеть (ost.dbf)
    for item in pills:
        goods_row = {
            'name': item['NAMETMC'],  # Наименование товара
            'ost': item['OST'],  # Остаток товара
            'price': item['PRICE'],  # Цена
            'mnn': item['MNN'].strip(),  # Международное непотентованное название
            'slugpodr': ru_to_lat(item['NAMEPODR'].strip()),  # Slug аптеки
            'namepodr': item['NAMEPODR'].strip(),  # Название аптеки
            'isrecept': item['ISRECEPT'],  # Рецептурный
            'farmgroup': item['FARMGROUP'].strip(),  # Фармгруппа
            'measure': item['MEASURE'].strip(),  # Единица измерения
            'delupak': item['DELUPAK'],  # Количество единиц в упаковке
            'islife': item['ISLIFE'],  # ЖНВЛ
            'group': item['GROUP'].strip(),  # Группа товара
            'codtmc': item['CODTMC'],  # Код товара
            'factory': item['FACTORY'].strip(),  # Производитель
            'category': item['CATEGORY'].strip(),  # Категория товара
            'datevalid': item['DATEVALID'],  # Срок годности
            'brand': item['BRAND'].strip(),  # Бренд
            'pricedeli': item['PRICEDELI'],  # Цена закупки
            'scancod': item['SCANCOD'].strip(),  # Штрихкод
        }
        stocks.append(goods_row)
        filial_list.add(item['NAMEPODR'].strip())

        # Находим совпадения по scancod
        scancod = item['SCANCOD'].strip()
        if scancod in panaceya_by_scancod:
            for stock in panaceya_by_scancod[scancod]:
                namepodr_raw = stock['namepodr'].strip()

                # Определяем название филиала
                name_farmaci = ''
                if namepodr_raw == 'Агасиева 17а':
                    name_farmaci = 'Аптека №149 (Агасиева 17А)'
                elif namepodr_raw == 'ПФ (второй отдел)':
                    name_farmaci = 'Аптека №149 (второй отдел)'
                elif namepodr_raw == 'г. Огни ул. Революции 52б':
                    name_farmaci = 'Аптека №149 (Даг. Огни ул. Революции 52б)'

                if not name_farmaci:
                    continue

                # Проверяем дубликаты
                combination = (scancod, name_farmaci)
                if combination in added_panaceya_combinations:
                    continue

                # Создаем новую запись
                new_goods_row = goods_row.copy()
                new_goods_row['ost'] = stock['ost']
                new_goods_row['namepodr'] = name_farmaci
                new_goods_row['slugpodr'] = ru_to_lat(namepodr_raw)
                new_goods_row['datevalid'] = stock.get('datevalid', '')

                # Добавляем запись
                stocks.append(new_goods_row)
                print(
                    f"Добавлена запись: scancod={new_goods_row['scancod']}, "
                    f"namepodr={new_goods_row['namepodr']}, "
                    f"ost={new_goods_row['ost']}"
                )
                added_panaceya_combinations.add(combination)
                filial_list.add(name_farmaci)

    # Получаем уникальные значения
    farmgroups_list = list(set(item['farmgroup'] for item in stocks))
    groups_list = list(set(item['group'] for item in stocks))
    mnn_list = list(set(item['mnn'] for item in stocks))
    measure_list = list(set(item['measure'] for item in stocks))
    factory_list = list(set(item['factory'] for item in stocks))
    category_list = list(set(item['category'] for item in stocks))
    brand_list = list(set(item['brand'] for item in stocks))
    codtmc_list = list(set(item['codtmc'] for item in stocks))

    print('Товаров в выгрузке ' + str(len(codtmc_list)))
    print('Партий в выгрузке ' + str(len(stocks)))

    return {
        'mnns': mnn_list,
        'brands': brand_list,
        'categorys': category_list,
        'factorys': factory_list,
        'measures': measure_list,
        'stocks': stocks,
        'farmgroups': farmgroups_list,
        'groups': groups_list,
        'filials': list(filial_list),
        'file_dates': file_dates,
    }


def notify_telegram(message):
    direct_error = None
    try:
        response = send_telegram_message(message)
        description = ''
        try:
            body = response.json()
            if isinstance(body, dict):
                description = str(body.get('description', ''))
                if body.get('ok'):
                    print("Сообщение в Telegram отправлено.")
                    return True
        except ValueError:
            pass

        direct_error = f"HTTP {response.status_code}"
        if description:
            direct_error += f" {description}"
        if response.status_code == 403:
            direct_error += "; IP рабочей машины не в allowlist прокси"
    except Exception as exc:
        direct_error = str(exc)

    print(f"Прямая отправка в Telegram не удалась: {direct_error}")
    print("Пробую отправить через сервер WordPress...")
    try:
        result = wpcli_sync.send_telegram_via_server(message)
    except Exception as exc:
        print(f"Не удалось отправить сообщение через сервер: {exc}")
        return False

    if isinstance(result, dict) and result.get("ok"):
        print("Сообщение в Telegram отправлено через сервер.")
        return True

    description = result.get("description") if isinstance(result, dict) else result
    print(f"Не удалось отправить сообщение через сервер: {description}")
    return False


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--allow-stale",
        action="store_true",
        help="разрешить запуск со старыми DBF (аварийный режим)",
    )
    args = parser.parse_args(argv)

    # Получаем текущую дату и время в момент запуска скрипта
    start_time = datetime.datetime.now()
    print("Скрипт начал выполнение:", start_time)

    try:
        result = get_stocks_from_dbf(allow_stale=args.allow_stale)
    except Exception as exc:
        message = (
            "ОШИБКА: не удалось подготовить данные для импорта.\n"
            f"{exc}"
        )
        print(message)
        notify_telegram(message)
        return 1

    print("Завершена подготовка данных для импорта:", datetime.datetime.now())

    try:
        existing_categories = api.get_all_categories()
        existing_attributes = api.get_all_attributes()
        api.create_new_categories(existing_categories, result['groups'])
        api.create_new_attributes(existing_attributes)
    except Exception as exc:
        message = (
            "ОШИБКА: не удалось синхронизировать категории/атрибуты.\n"
            f"{exc}"
        )
        print(message)
        notify_telegram(message)
        return 1

    # Синк товаров напрямую на сервере через WP-CLI/WooCommerce CRUD (быстрее и
    # надёжнее REST-батчей на большом объёме - см. utils/wpcli_sync.py).
    try:
        sync_result = wpcli_sync.sync_products_via_wpcli(result['stocks'])
    except Exception as exc:
        print("Синк товаров упал:", exc)
        sync_result = {'failed': str(exc)}

    # Получаем время окончания выполнения скрипта
    end_time = datetime.datetime.now()
    print("Скрипт завершил выполнение:", end_time)

    # Вычисляем общее время выполнения
    execution_time = end_time - start_time
    print("Общее время выполнения скрипта:", execution_time)

    total_seconds = int(execution_time.total_seconds())
    hours = total_seconds // 3600
    minutes = (total_seconds % 3600) // 60
    print("Затраченное время в часах и минутах:", hours, "ч", minutes, "мин")

    time_info = f"Затраченное время в часах и минутах: {hours} ч {minutes} мин"

    # Формируем информацию об актуальности файлов
    today = datetime.date.today()
    file_dates = result.get('file_dates', {})
    file_labels = {
        'ost.dbf': 'Остатки ИП Магомедова Ш.А',
        'agasieva.dbf': 'Остатки ООО Панацея',
    }
    file_status_lines = []
    for filename, file_date in file_dates.items():
        label = file_labels.get(filename, filename)
        if not file_date:
            file_status_lines.append(f"{label}: дата не определена")
        elif file_date != today:
            file_status_lines.append(f"Внимание: {label} датирован {file_date}")
        else:
            file_status_lines.append(f"{label} актуальны на: {file_date}")

    message_lines = [
        "Каталог сайта обновлен.",
        time_info,
    ] + file_status_lines

    sync_summary_line = (
        f"Товары: создано {sync_result.get('created', 0)}, "
        f"обновлено {sync_result.get('updated', 0)}, "
        f"снято с остатка {sync_result.get('outofstock', 0)}, "
        f"пропущено без изменений {sync_result.get('skipped', 0)}, "
        f"ошибок {sync_result.get('errors', 0)}"
    )
    if sync_result.get('failed'):
        message_lines[0] = "ОШИБКА: синк товаров не выполнен."
        sync_summary_line = sync_result['failed'][:1000]
    elif sync_result.get('errors', 0):
        message_lines[0] = "Синк товаров завершён с ошибками."
    message_lines.append(sync_summary_line)
    if sync_result.get('error_skus'):
        message_lines.append(
            "SKU с ошибками: " + ", ".join(sync_result['error_skus'])
        )

    message = "\n".join(message_lines)
    print("\n" + "=" * 40 + "\n" + message + "\n" + "=" * 40)

    delivered = notify_telegram(message)
    print("СКРИПТ ЗАВЕРШЁН")

    if sync_result.get('failed') or sync_result.get('errors', 0) > 0 or not delivered:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
