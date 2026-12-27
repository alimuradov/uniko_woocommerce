<?php
/**
 * Синхронизация товаров WooCommerce напрямую через WooCommerce CRUD -
 * замена REST-батчей (products/batch), которые падают по таймауту на
 * большом объёме.
 *
 * Запуск: wp eval-file wpcli/sync_products.php <payload.json> [dry-run] --path=<WP_PATH>
 * $args[0] - путь к JSON-файлу с товарами (собирает utils/wpcli_sync.py).
 * Второй позиционный аргумент "dry-run" только считает изменения и ничего
 * не записывает: ни товары, ни мета-поля, ни термы.
 *
 * Единственные raw-SQL запросы в этом файле - SELECT (поиск существующих
 * товаров по SKU). Все записи идут через WC_Product/WC_Product_Attribute
 * CRUD, никаких INSERT/UPDATE напрямую в БД.
 */

global $wpdb;

if (empty($args[0]) || !file_exists($args[0])) {
    fwrite(STDERR, "Не передан путь к JSON с товарами\n");
    exit(1);
}

// Один синк на сайт. Блокировка не даёт второму запуску писать параллельно
// с первым, если SSH-соединение оборвалось, а удалённый процесс ещё жив.
$uniko_lock_path = rtrim(sys_get_temp_dir(), '/')
    . '/uniko_sync_' . substr(md5(ABSPATH), 0, 12) . '.lock';
$uniko_lock_handle = @fopen($uniko_lock_path, 'c');
if (!$uniko_lock_handle || !flock($uniko_lock_handle, LOCK_EX | LOCK_NB)) {
    fwrite(STDERR, "Синк уже выполняется на сервере\n");
    echo json_encode(array('error' => 'busy')) . "\n";
    exit(2);
}
@chmod($uniko_lock_path, 0600);

$raw_payload = file_get_contents($args[0]);
if ($raw_payload === false) {
    fwrite(STDERR, "Не удалось прочитать JSON с товарами\n");
    exit(1);
}
$decoded = json_decode($raw_payload, true);
if (!is_array($decoded)) {
    fwrite(STDERR, "Невалидный JSON в payload\n");
    exit(1);
}

$schema_version = 1;
$stock_meta_keys = array();
$allow_meta_cleanup = false;
$dry_run = in_array('dry-run', array_slice($args, 1), true);
$GLOBALS['uniko_dry_run'] = $dry_run;
if (isset($decoded['products']) && is_array($decoded['products'])) {
    $schema_version = isset($decoded['version']) ? (int) $decoded['version'] : 2;
    if ($schema_version > 2) {
        fwrite(STDERR, "Неподдерживаемая версия payload: {$schema_version}\n");
        exit(1);
    }
    $payload = $decoded['products'];
    $allow_meta_cleanup = true;
    if (isset($decoded['stock_meta_keys']) && is_array($decoded['stock_meta_keys'])) {
        foreach ($decoded['stock_meta_keys'] as $meta_key) {
            $meta_key = trim((string) $meta_key);
            if ($meta_key !== '') {
                $stock_meta_keys[] = $meta_key;
            }
        }
        $stock_meta_keys = array_values(array_unique($stock_meta_keys));
    }
} else {
    // Старый формат — простой список. Его поддерживаем на время выкатки,
    // чтобы PHP можно было обновить раньше Python. Чужие meta в этом
    // режиме не удаляем.
    $payload = $decoded;
}

if (!is_array($payload)) {
    fwrite(STDERR, "Невалидный список товаров в payload\n");
    exit(1);
}

$uniko_category_map = null;
$uniko_term_maps = array();
$uniko_attribute_id_map = array();

function uniko_lower($value) {
    $value = html_entity_decode((string) $value, ENT_QUOTES | ENT_HTML5, 'UTF-8');
    $value = trim($value);
    $value = preg_replace('/\s+/u', ' ', $value);
    if (function_exists('mb_strtolower')) {
        return mb_strtolower($value, 'UTF-8');
    }
    return strtolower($value);
}

function uniko_get_category_map() {
    global $uniko_category_map;

    if (is_array($uniko_category_map)) {
        return $uniko_category_map;
    }

    $map = array();
    $terms = get_terms(array(
        'taxonomy' => 'product_cat',
        'hide_empty' => false,
    ));
    if (!is_wp_error($terms)) {
        foreach ($terms as $term) {
            $map[uniko_lower($term->name)] = (int) $term->term_id;
        }
    }
    $uniko_category_map = $map;
    return $map;
}

function uniko_resolve_category_id($group_name) {
    $group_name = trim((string) $group_name);
    if ($group_name === '') {
        return null;
    }
    $map = uniko_get_category_map();
    $key = uniko_lower($group_name);
    return isset($map[$key]) ? (int) $map[$key] : null;
}

function uniko_get_term_map($taxonomy) {
    global $uniko_term_maps;

    if (isset($uniko_term_maps[$taxonomy])) {
        return $uniko_term_maps[$taxonomy];
    }

    $map = array();
    $terms = get_terms(array(
        'taxonomy' => $taxonomy,
        'hide_empty' => false,
    ));
    if (!is_wp_error($terms)) {
        foreach ($terms as $term) {
            $map[uniko_lower($term->name)] = (int) $term->term_id;
        }
    }
    $uniko_term_maps[$taxonomy] = $map;
    return $map;
}

function uniko_resolve_term_ids($taxonomy, $names) {
    global $uniko_term_maps, $uniko_dry_run;

    $map = uniko_get_term_map($taxonomy);
    $ids = array();
    foreach ((array) $names as $name) {
        $name = html_entity_decode((string) $name, ENT_QUOTES | ENT_HTML5, 'UTF-8');
        $name = trim($name);
        $name = preg_replace('/\s+/u', ' ', $name);
        if ($name === '') {
            continue;
        }
        $key = uniko_lower($name);
        if (isset($map[$key])) {
            $ids[] = (int) $map[$key];
            continue;
        }
        if (!empty($uniko_dry_run)) {
            // В режиме проверки не создаём термы и не пишем в БД.
            continue;
        }

        $result = wp_insert_term($name, $taxonomy);
        if (is_wp_error($result)) {
            $existing_id = $result->get_error_data('term_exists');
            if (is_array($existing_id)) {
                $existing_id = isset($existing_id['term_id']) ? $existing_id['term_id'] : 0;
            }
            if (!$existing_id) {
                $term = get_term_by('name', $name, $taxonomy);
                if ($term) {
                    $existing_id = $term->term_id;
                }
            }
            if ($existing_id) {
                $ids[] = (int) $existing_id;
                $map[$key] = (int) $existing_id;
            }
            continue;
        }

        $term_id = (int) $result['term_id'];
        $ids[] = $term_id;
        $map[$key] = $term_id;
    }

    $uniko_term_maps[$taxonomy] = $map;
    $ids = array_values(array_unique($ids));
    sort($ids, SORT_NUMERIC);
    return $ids;
}

function uniko_attribute_taxonomy_id($taxonomy) {
    global $uniko_attribute_id_map;

    if (!isset($uniko_attribute_id_map[$taxonomy])) {
        $uniko_attribute_id_map[$taxonomy] = (int) wc_attribute_taxonomy_id_by_name($taxonomy);
    }
    return $uniko_attribute_id_map[$taxonomy];
}

function uniko_normalize_attributes($attributes) {
    $map = array();
    foreach ($attributes as $attribute) {
        if (!$attribute instanceof WC_Product_Attribute) {
            continue;
        }
        $name = (string) $attribute->get_name();
        $options = $attribute->get_options();
        if ($attribute->is_taxonomy()) {
            $options = array_map('intval', (array) $options);
            sort($options, SORT_NUMERIC);
        } else {
            $options = array_map('strval', (array) $options);
            sort($options, SORT_STRING);
        }
        $map[$name] = array(
            'id' => (int) $attribute->get_id(),
            'options' => $options,
            'position' => (int) $attribute->get_position(),
            'visible' => (bool) $attribute->get_visible(),
            'variation' => (bool) $attribute->get_variation(),
        );
    }
    ksort($map);
    return $map;
}

function uniko_number_equal($left, $right) {
    if ($left === null || $left === '') {
        $left = 0;
    }
    if ($right === null || $right === '') {
        $right = 0;
    }
    return abs((float) $left - (float) $right) < 0.000001;
}

// Шаг 1: дешёвый lookup существующих товаров (read-only, через готовую
// индексную таблицу WooCommerce, без выгрузки полных объектов товаров)
$existing = array();
$rows = $wpdb->get_results(
    // JOIN с posts отсекает осиротевшие строки lookup (товар удалён, строка
    // осталась) - иначе такой SKU считается существующим и не создаётся заново
    "SELECT l.product_id, l.sku, l.stock_status
     FROM {$wpdb->prefix}wc_product_meta_lookup l
     INNER JOIN {$wpdb->posts} p ON p.ID = l.product_id
     WHERE p.post_type = 'product' AND p.post_status <> 'trash'",
    ARRAY_A
);
foreach ($rows as $row) {
    $sku = preg_replace('/\D/', '', (string) $row['sku']);
    if ($sku === '') {
        continue;
    }
    $existing[$sku] = array(
        'id' => (int) $row['product_id'],
        'stock_status' => $row['stock_status'],
    );
}

$payload_skus = array();
foreach ($payload as $row) {
    $payload_skus[(string) $row['sku']] = true;
}

$created = 0;
$updated = 0;
$outofstock = 0;
$skipped = 0;
$errors = 0;
$error_skus = array();

// Шаг 2: снимаем с остатка товары, которых нет в новой партии
foreach ($existing as $sku => $info) {
    if (isset($payload_skus[$sku]) || $info['stock_status'] === 'outofstock') {
        continue;
    }
    try {
        $product = wc_get_product($info['id']);
        if (!$product) {
            continue;
        }
        if ($dry_run) {
            $outofstock++;
            continue;
        }
        $product->set_stock_status('outofstock');
        // Убираем только известные ключи филиалов. Чужие meta (SEO, YML,
        // тема, ACF и т. п.) не трогаем.
        if ($allow_meta_cleanup && $stock_meta_keys) {
            foreach ($product->get_meta_data() as $meta) {
                if (in_array((string) $meta->key, $stock_meta_keys, true)) {
                    $product->delete_meta_data($meta->key);
                }
            }
        }
        $product->save();
        $outofstock++;
    } catch (\Throwable $e) {
        $errors++;
        $error_skus[] = $sku;
        fwrite(STDERR, "outofstock error sku={$sku}: {$e->getMessage()}\n");
    }
}

echo "Снято с остатка: {$outofstock}\n";

// Шаг 3: создаём/обновляем товары. Каждый товар - независимая save(), одна
// ошибка не прерывает и не портит обработку остальных.
$processed = 0;
$total = count($payload);
$dry_reasons = array();
$dry_examples = array();

foreach ($payload as $row) {
    $processed++;
    $sku = (string) $row['sku'];

    try {
        $is_new = !isset($existing[$sku]);
        $product = $is_new ? new WC_Product_Simple() : wc_get_product($existing[$sku]['id']);
        if (!$product) {
            throw new \Exception('не удалось загрузить товар');
        }

        $desired_name = (string) $row['name'];
        $desired_price = (string) $row['regular_price'];
        $desired_stock_quantity = $row['stock_quantity'];
        $desired_stock_status = (string) $row['stock_status'];

        $category_name = trim((string) ($row['category_name'] ?? ''));
        $category_id = $category_name === '' ? null : uniko_resolve_category_id($category_name);
        if ($category_name !== '' && !$category_id) {
            throw new \Exception('категория не найдена: ' . $category_name);
        }
        $desired_category_ids = $category_id ? array((int) $category_id) : array();
        sort($desired_category_ids, SORT_NUMERIC);

        $desired_attributes = array();
        $desired_attr_map = array();

        foreach ((array) ($row['attributes'] ?? array()) as $taxonomy => $names) {
            $taxonomy = (string) $taxonomy;
            $term_ids = uniko_resolve_term_ids($taxonomy, $names);
            if (empty($term_ids)) {
                continue;
            }
            $attribute = new WC_Product_Attribute();
            $attribute->set_id(uniko_attribute_taxonomy_id($taxonomy));
            $attribute->set_name($taxonomy);
            $attribute->set_options($term_ids);
            $attribute->set_position(0);
            $attribute->set_visible(true);
            $attribute->set_variation(false);
            $desired_attributes[] = $attribute;
            $desired_attr_map[$taxonomy] = array(
                'id' => (int) $attribute->get_id(),
                'options' => $term_ids,
                'position' => 0,
                'visible' => true,
                'variation' => false,
            );
        }

        foreach ((array) ($row['custom_attributes'] ?? array()) as $name => $value) {
            $values = is_array($value) ? $value : array($value);
            $values = array_values(array_filter(array_map(
                static function ($v) {
                    return trim((string) $v);
                },
                $values
            ), static function ($v) {
                return $v !== '';
            }));
            if (empty($values)) {
                continue;
            }
            sort($values, SORT_STRING);

            $name = (string) $name;
            $attribute = new WC_Product_Attribute();
            $attribute->set_id(0);
            $attribute->set_name($name);
            $attribute->set_options($values);
            $attribute->set_position(0);
            $attribute->set_visible(true);
            $attribute->set_variation(false);
            $desired_attributes[] = $attribute;
            $desired_attr_map[$name] = array(
                'id' => 0,
                'options' => $values,
                'position' => 0,
                'visible' => true,
                'variation' => false,
            );
        }
        ksort($desired_attr_map);

        $desired_meta = array();
        foreach ((array) ($row['meta_data'] ?? array()) as $meta_key => $meta_value) {
            $desired_meta[(string) $meta_key] = (string) $meta_value;
        }
        ksort($desired_meta);

        $current_meta_entries = array();
        if (!$is_new) {
            $current_cat_ids = array_map('intval', $product->get_category_ids());
            sort($current_cat_ids, SORT_NUMERIC);

            $current_meta_entries = $product->get_meta_data();
            $current_meta = array();
            $meta_keys_to_check = $allow_meta_cleanup
                ? $stock_meta_keys
                : array_keys($desired_meta);
            foreach ($current_meta_entries as $meta) {
                $meta_key = (string) $meta->key;
                if (in_array($meta_key, $meta_keys_to_check, true)) {
                    $current_meta[$meta_key] = (string) $meta->value;
                }
            }
            ksort($current_meta);

            $name_same = $product->get_name() === $desired_name;
            $price_same = uniko_number_equal($product->get_regular_price(), $desired_price);
            $status_same = $product->get_stock_status() === $desired_stock_status;
            $manage_same = !$product->get_manage_stock();
            $cats_same = $current_cat_ids === $desired_category_ids;
            $props_same = ($name_same && $price_same && $status_same && $manage_same && $cats_same);
            // stock_quantity при manage_stock=false WooCommerce не хранит;
            // наличие определяется stock_status, поэтому его не сравниваем.
            $current_attr_map = uniko_normalize_attributes($product->get_attributes('edit'));
            $attrs_same = serialize($current_attr_map) === serialize($desired_attr_map);
            $meta_same = $current_meta === $desired_meta;

            if ($props_same && $attrs_same && $meta_same) {
                $skipped++;
                continue;
            }
            if ($dry_run) {
                foreach (array(
                    'name' => $name_same,
                    'price' => $price_same,
                    'stock_status' => $status_same,
                    'manage_stock' => $manage_same,
                    'categories' => $cats_same,
                    'meta' => $meta_same,
                ) as $reason => $same) {
                    if (!$same) {
                        $dry_reasons[$reason] = isset($dry_reasons[$reason]) ? $dry_reasons[$reason] + 1 : 1;
                        if ($reason === 'name' && count($dry_examples) < 10) {
                            $dry_examples[] = array(
                                'sku' => $sku,
                                'reason' => 'name',
                                'desired' => $desired_name,
                                'current' => $product->get_name(),
                            );
                        }
                    }
                }
                if (!$attrs_same) {
                    $attr_names = array_unique(array_merge(
                        array_keys($current_attr_map),
                        array_keys($desired_attr_map)
                    ));
                    foreach ($attr_names as $attr_name) {
                        $current_attr = isset($current_attr_map[$attr_name]) ? $current_attr_map[$attr_name] : null;
                        $desired_attr = isset($desired_attr_map[$attr_name]) ? $desired_attr_map[$attr_name] : null;
                        if (serialize($current_attr) !== serialize($desired_attr)) {
                            $reason = 'attr:' . $attr_name;
                            $dry_reasons[$reason] = isset($dry_reasons[$reason]) ? $dry_reasons[$reason] + 1 : 1;
                            if (count($dry_examples) < 10) {
                                $dry_examples[] = array(
                                    'sku' => $sku,
                                    'reason' => $reason,
                                    'desired' => $desired_attr,
                                    'current' => $current_attr,
                                );
                            }
                        }
                    }
                }
                $updated++;
                continue;
            }
        } elseif ($dry_run) {
            $created++;
            continue;
        }

        $product->set_name($desired_name);
        $product->set_regular_price($desired_price);
        $product->set_manage_stock(false);
        $product->set_stock_quantity($desired_stock_quantity);
        $product->set_stock_status($desired_stock_status);
        $product->set_category_ids($desired_category_ids);
        $product->set_attributes($desired_attributes);

        if ($is_new) {
            // slug/sku выставляем только при создании - ресинк не должен
            // переписывать вручную отредактированный slug (как и в REST-пути)
            $product->set_slug((string) $row['slug']);
            $product->set_sku($sku);
        }

        // Удаляем только известные ключи филиалов, которых нет в текущей
        // выгрузке. Остальные meta-поля товара сохраняем.
        if (!$is_new && $allow_meta_cleanup && $stock_meta_keys) {
            foreach ($current_meta_entries as $meta) {
                $meta_key = (string) $meta->key;
                if (in_array($meta_key, $stock_meta_keys, true)
                    && !array_key_exists($meta_key, $desired_meta)) {
                    $product->delete_meta_data($meta_key);
                }
            }
        }

        foreach ($desired_meta as $meta_key => $meta_value) {
            $product->update_meta_data($meta_key, $meta_value);
        }

        $product->save();
        $is_new ? $created++ : $updated++;
    } catch (\Throwable $e) {
        $errors++;
        $error_skus[] = $sku;
        fwrite(STDERR, "product error sku={$sku}: {$e->getMessage()}\n");
    }

    if ($processed % 200 === 0) {
        echo "Обработано {$processed}/{$total}\n";
    }
}

$mode = $dry_run ? 'DRY RUN' : 'Готово';
echo "{$mode}. Создано: {$created}, обновлено: {$updated}, снято с остатка: {$outofstock}, пропущено: {$skipped}, ошибок: {$errors}\n";

// Последняя строка stdout - JSON-сводка, её парсит utils/wpcli_sync.py
echo json_encode(array(
    'created' => $created,
    'updated' => $updated,
    'outofstock' => $outofstock,
    'skipped' => $skipped,
    'dry_run' => $dry_run,
    'dry_run_reasons' => $dry_reasons,
    'dry_run_examples' => $dry_examples,
    'errors' => $errors,
    'error_skus' => array_slice($error_skus, 0, 50),
)) . "\n";

flock($uniko_lock_handle, LOCK_UN);
fclose($uniko_lock_handle);
