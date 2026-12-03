<?php
/**
 * Plugin Name: GameFo Polylang REST
 * Description: REST API endpoints for Polylang free — language assignment, translation linking, language-filtered categories/posts/tags, status tags, and media usage audit.
 * Version: 1.4.0
 * Author: GameFo
 *
 * Changelog:
 *  1.4.0 - GET /gamefo/v1/media-usage/<id> (kontrola _thumbnail_id, gameinfo_section_images, post_parent a post_content napříč všemi jazyky a CPT),
 *          rest_post_query + rest_post_tag_query podpora ?lang=cs|en, rest_after_insert_post_tag lang assignment,
 *          object-level capability checks (edit_post/read_post) a validace post_type na link/post-translations,
 *          explicitní 'lang' => '' v gamefo_filter_terms_by_lang().
 *  1.3.0 - GET /gamefo/v1/status-tags — vrací status tagy z theme (gameinfo_get_status_tags)
 *  1.2.0 - GET /gamefo/v1/categories?lang=cs|en — kategorie filtrované podle jazyka (pll_get_term_language)
 *  1.1.0 - Refaktor: sdílený gamefo_filter_terms_by_lang() helper
 *  1.0.0 - POST /gamefo/v1/link-translations, rest_after_insert_post lang assignment
 */

if (!defined('ABSPATH')) exit;

/**
 * After a post is created/updated via REST API, set its Polylang language
 * if a "lang" param was included in the request body.
 */
add_action('rest_after_insert_post', function ($post, $request) {
    if (!function_exists('pll_set_post_language')) return;

    $lang = $request->get_param('lang');
    if ($lang && in_array($lang, ['cs', 'en'], true)) {
        pll_set_post_language($post->ID, $lang);
    }
}, 10, 2);

/**
 * After a post_tag is created/updated via REST API, set its Polylang language
 * if a "lang" param was provided.
 */
add_action('rest_after_insert_post_tag', function ($term, $request) {
    if (!function_exists('pll_set_term_language')) return;

    $lang = $request->get_param('lang');
    if ($lang && in_array($lang, ['cs', 'en'], true)) {
        pll_set_term_language($term->term_id, $lang);
    }
}, 10, 2);

/**
 * Enable ?lang=cs|en filtering on standard /wp/v2/posts and /wp/v2/tags REST queries
 * (Polylang Free ignores REST lang param without this filter).
 */
add_filter('rest_post_query', function ($args, $request) {
    $lang = $request->get_param('lang');
    if ($lang && in_array($lang, ['cs', 'en'], true)) {
        $args['lang'] = $lang;
    }
    return $args;
}, 10, 2);

add_filter('rest_post_tag_query', function ($args, $request) {
    $lang = $request->get_param('lang');
    if ($lang && in_array($lang, ['cs', 'en'], true)) {
        $args['lang'] = $lang;
    }
    return $args;
}, 10, 2);

/**
 * Custom REST endpoints under gamefo/v1
 */
add_action('rest_api_init', function () {
    register_rest_route('gamefo/v1', '/link-translations', [
        'methods'  => 'POST',
        'callback' => 'gamefo_link_translations',
        'permission_callback' => function () {
            return current_user_can('edit_posts');
        },
    ]);

    register_rest_route('gamefo/v1', '/categories', [
        'methods'  => 'GET',
        'callback' => 'gamefo_get_terms_by_lang',
        'permission_callback' => function () {
            return current_user_can('edit_posts');
        },
        'args' => [
            'lang' => [
                'required' => false,
                'type'     => 'string',
                'enum'     => ['cs', 'en'],
            ],
        ],
    ]);

    register_rest_route('gamefo/v1', '/status-tags', [
        'methods'  => 'GET',
        'callback' => 'gamefo_get_status_tags',
        'permission_callback' => function () {
            return current_user_can('edit_posts');
        },
    ]);

    register_rest_route('gamefo/v1', '/post-translations/(?P<id>\d+)', [
        'methods'  => 'GET',
        'callback' => 'gamefo_get_post_translations',
        'permission_callback' => function () {
            return current_user_can('edit_posts');
        },
    ]);

    register_rest_route('gamefo/v1', '/media-usage/(?P<id>\d+)', [
        'methods'  => 'GET',
        'callback' => 'gamefo_get_media_usage',
        'permission_callback' => function () {
            return current_user_can('edit_posts');
        },
    ]);
});

function gamefo_filter_terms_by_lang($taxonomy, $lang) {
    // 'lang' => '' vypne výchozí jazykový filtr Polylangu, takže get_terms vrátí všechny jazyky.
    $args = [
        'taxonomy'   => $taxonomy,
        'hide_empty' => false,
        'number'     => 0,
        'lang'       => '',
    ];

    $all_terms = get_terms($args);
    if (is_wp_error($all_terms)) {
        return new WP_Error('term_error', $all_terms->get_error_message(), ['status' => 500]);
    }

    if ($lang && function_exists('pll_get_term_language')) {
        $filtered = [];
        foreach ($all_terms as $term) {
            $term_lang = pll_get_term_language($term->term_id, 'slug');
            if ($term_lang === $lang) {
                $filtered[] = $term;
            }
        }
        return $filtered;
    }

    return $all_terms;
}

function gamefo_get_terms_by_lang($request) {
    $lang = $request->get_param('lang');
    $terms = gamefo_filter_terms_by_lang('category', $lang);
    if (is_wp_error($terms)) return $terms;

    $result = [];
    foreach ($terms as $term) {
        $result[] = [
            'id'     => $term->term_id,
            'name'   => $term->name,
            'slug'   => $term->slug,
            'parent' => $term->parent,
            'count'  => $term->count,
        ];
    }
    return rest_ensure_response($result);
}

function gamefo_get_status_tags() {
    if (!function_exists('gameinfo_get_status_tags')) {
        return new WP_Error('no_theme_function', 'gameinfo_get_status_tags() not available', ['status' => 500]);
    }
    return rest_ensure_response(gameinfo_get_status_tags());
}

function gamefo_link_translations($request) {
    if (!function_exists('pll_save_post_translations')) {
        return new WP_Error('no_polylang', 'Polylang is not active', ['status' => 400]);
    }

    $cs_id = absint($request->get_param('cs'));
    $en_id = absint($request->get_param('en'));

    if (!$cs_id || !$en_id || $cs_id === $en_id) {
        return new WP_Error('missing_ids', 'Two distinct cs and en post IDs are required', ['status' => 400]);
    }

    $cs_post = get_post($cs_id);
    $en_post = get_post($en_id);
    if (!$cs_post || !$en_post || $cs_post->post_type !== 'post' || $en_post->post_type !== 'post') {
        return new WP_Error('invalid_posts', 'One or both posts not found or invalid post type', ['status' => 404]);
    }

    if (!current_user_can('edit_post', $cs_id) || !current_user_can('edit_post', $en_id)) {
        return new WP_Error('forbidden', 'Cannot edit one or both posts', ['status' => 403]);
    }

    pll_set_post_language($cs_id, 'cs');
    pll_set_post_language($en_id, 'en');

    pll_save_post_translations([
        'cs' => $cs_id,
        'en' => $en_id,
    ]);

    return rest_ensure_response([
        'linked' => true,
        'cs'     => $cs_id,
        'en'     => $en_id,
    ]);
}

function gamefo_get_post_translations($request) {
    if (!function_exists('pll_get_post_translations')) {
        return new WP_Error('no_polylang', 'Polylang is not active', ['status' => 400]);
    }

    $post_id = absint($request['id']);
    if (!get_post($post_id)) {
        return new WP_Error('not_found', 'Post not found', ['status' => 404]);
    }
    if (!current_user_can('read_post', $post_id)) {
        return new WP_Error('forbidden', 'Cannot read post', ['status' => 403]);
    }

    return rest_ensure_response(pll_get_post_translations($post_id));
}

/**
 * Autoritativní kontrola použití media attachmentu napříč všemi posty, CPT a jazyky.
 * Používá article_cleanup.py před smazáním obrázku.
 */
function gamefo_get_media_usage($request) {
    global $wpdb;

    $media_id = absint($request['id']);
    $attachment = get_post($media_id);
    if (!$attachment || $attachment->post_type !== 'attachment') {
        return rest_ensure_response([
            'exists'   => false,
            'media_id' => $media_id,
            'used_by'  => [],
        ]);
    }

    $used_by = [];

    // 1. Attachment parent (pokud není v koši)
    if (!empty($attachment->post_parent)) {
        $parent = get_post((int) $attachment->post_parent);
        if ($parent && $parent->post_status !== 'trash' && $parent->post_status !== 'auto-draft') {
            $used_by[] = (int) $parent->ID;
        }
    }

    // 2. Featured image (_thumbnail_id) napříč všemi posty / CPT / jazyky
    $thumb_ids = $wpdb->get_col($wpdb->prepare(
        "SELECT DISTINCT pm.post_id
         FROM {$wpdb->postmeta} pm
         INNER JOIN {$wpdb->posts} p ON p.ID = pm.post_id
         WHERE pm.meta_key = '_thumbnail_id'
           AND pm.meta_value = %s
           AND p.post_status NOT IN ('trash', 'auto-draft')
           AND p.post_type != 'revision'",
        (string) $media_id
    ));
    foreach ($thumb_ids as $pid) {
        $used_by[] = (int) $pid;
    }

    // 3. Story Mode section images (gameinfo_section_images JSON meta)
    $like_id = '%' . $wpdb->esc_like((string) $media_id) . '%';
    $sec_rows = $wpdb->get_results($wpdb->prepare(
        "SELECT pm.post_id, pm.meta_value
         FROM {$wpdb->postmeta} pm
         INNER JOIN {$wpdb->posts} p ON p.ID = pm.post_id
         WHERE pm.meta_key = 'gameinfo_section_images'
           AND pm.meta_value LIKE %s
           AND p.post_status NOT IN ('trash', 'auto-draft')
           AND p.post_type != 'revision'",
        $like_id
    ));
    foreach ($sec_rows as $row) {
        $decoded = json_decode($row->meta_value, true);
        if (!is_array($decoded)) continue;
        foreach ($decoded as $item) {
            if (is_array($item) && isset($item['media_id']) && (int) $item['media_id'] === $media_id) {
                $used_by[] = (int) $row->post_id;
                break;
            }
        }
    }

    // 4. Inline reference v post_content (wp-image-<id> nebo basename souboru)
    $attached_file = get_post_meta($media_id, '_wp_attached_file', true);
    $basename = $attached_file ? pathinfo($attached_file, PATHINFO_FILENAME) : '';
    $wp_img_class = '%' . $wpdb->esc_like('wp-image-' . $media_id) . '%';

    if ($basename !== '' && strlen($basename) >= 4) {
        $like_base = '%' . $wpdb->esc_like($basename) . '%';
        $content_ids = $wpdb->get_col($wpdb->prepare(
            "SELECT ID FROM {$wpdb->posts}
             WHERE post_type NOT IN ('attachment', 'revision')
               AND post_status NOT IN ('trash', 'auto-draft')
               AND (post_content LIKE %s OR post_content LIKE %s)",
            $wp_img_class,
            $like_base
        ));
    } else {
        $content_ids = $wpdb->get_col($wpdb->prepare(
            "SELECT ID FROM {$wpdb->posts}
             WHERE post_type NOT IN ('attachment', 'revision')
               AND post_status NOT IN ('trash', 'auto-draft')
               AND post_content LIKE %s",
            $wp_img_class
        ));
    }
    foreach ($content_ids as $pid) {
        $used_by[] = (int) $pid;
    }

    $used_by = array_values(array_unique(array_filter($used_by)));
    sort($used_by);

    return rest_ensure_response([
        'exists'   => true,
        'media_id' => $media_id,
        'used_by'  => $used_by,
    ]);
}
