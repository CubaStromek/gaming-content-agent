<?php
/**
 * Plugin Name: GameFo Push Notifications
 * Description: Handles device tokens and sends push notifications via Expo when new posts are published.
 * Version: 1.4.0
 * Author: GAMEfo Team
 * Text Domain: gamefo-push
 *
 * Changelog:
 *  1.4.0 - Fix Polylang/featured_media REST race (rest_after_insert_post priority 25 + async cron fallback),
 *          strict Expo token regex + per-IP rate limit on /devices, MySQL 8 compatible unique-key migration,
 *          atomic INSERT ON DUPLICATE KEY UPDATE, capability + nonce checks on admin actions, mask Expo token
 *          input, stop logging raw device tokens, html_entity_decode on push titles, 48h receipt expiry.
 *  1.3.1 - Previous stable release.
 */

if (!defined('ABSPATH')) {
    exit;
}

/**
 * 1. Create DB Table for Tokens on plugin activation
 */
function gamefo_create_device_table() {
    global $wpdb;
    $table_name = $wpdb->prefix . 'gamefo_devices';
    $charset_collate = $wpdb->get_charset_collate();

    $sql = "CREATE TABLE $table_name (
        id mediumint(9) NOT NULL AUTO_INCREMENT,
        token varchar(255) NOT NULL,
        platform varchar(20) DEFAULT 'unknown',
        language varchar(5) DEFAULT 'cs',
        created_at datetime DEFAULT CURRENT_TIMESTAMP NOT NULL,
        last_used datetime DEFAULT CURRENT_TIMESTAMP NOT NULL,
        PRIMARY KEY (id),
        UNIQUE KEY token (token)
    ) $charset_collate;";

    require_once(ABSPATH . 'wp-admin/includes/upgrade.php');
    dbDelta($sql);

    add_option('gamefo_push_db_version', '1.2');
}
register_activation_hook(__FILE__, 'gamefo_create_device_table');
add_action('after_switch_theme', 'gamefo_create_device_table');

// Migrate existing DB safely (MySQL 8 & MariaDB compatible)
add_action('init', function() {
    global $wpdb;
    $table_name = $wpdb->prefix . 'gamefo_devices';
    $db_version = get_option('gamefo_push_db_version', '1.0');

    // v1.1 — add language column
    if (version_compare($db_version, '1.1', '<')) {
        gamefo_create_device_table();
        update_option('gamefo_push_db_version', '1.1');
    }

    // v1.2 — deduplicate tokens + ensure UNIQUE KEY (MySQL 8 compatible)
    if (version_compare($db_version, '1.2', '<')) {
        $wpdb->query("
            DELETE d1 FROM {$table_name} d1
            INNER JOIN {$table_name} d2
            ON d1.token = d2.token AND d1.id < d2.id
        ");

        $has_unique = $wpdb->get_var(
            "SHOW INDEX FROM {$table_name} WHERE Column_name = 'token' AND Non_unique = 0"
        );
        $ok = true;
        if (!$has_unique) {
            $res = $wpdb->query("ALTER TABLE {$table_name} ADD UNIQUE KEY token_unique (token)");
            if ($res === false && !empty($wpdb->last_error)) {
                $ok = false;
                gamefo_push_log('MIGRATION v1.2 FAILED: ' . $wpdb->last_error);
            }
        }

        if ($ok) {
            update_option('gamefo_push_db_version', '1.2');
            gamefo_push_log('MIGRATION v1.2: duplicates removed, unique key ensured');
        }
    }
});

/**
 * Helper: strict Expo push token validation
 */
function gamefo_is_valid_expo_token($token) {
    return is_string($token)
        && preg_match('/^ExponentPushToken\[[A-Za-z0-9_\-]{10,64}\]$/', $token) === 1;
}

/**
 * Helper: simple per-IP transient rate limit for public endpoints
 */
function gamefo_check_rate_limit($bucket, $max_requests = 30, $window_sec = 60) {
    $ip = isset($_SERVER['REMOTE_ADDR']) ? sanitize_text_field(wp_unslash($_SERVER['REMOTE_ADDR'])) : 'unknown';
    $key = 'gamefo_rl_' . $bucket . '_' . md5($ip);
    $count = (int) get_transient($key);
    if ($count >= $max_requests) {
        return false;
    }
    set_transient($key, $count + 1, $window_sec);
    return true;
}

/**
 * 2. REST API Endpoints to Register/Unregister Token
 */
add_action('rest_api_init', function () {
    register_rest_route('gamefo/v1', '/devices', array(
        'methods' => 'POST',
        'callback' => 'gamefo_register_device',
        'permission_callback' => '__return_true'
    ));

    register_rest_route('gamefo/v1', '/devices', array(
        'methods' => 'DELETE',
        'callback' => 'gamefo_unregister_device',
        'permission_callback' => '__return_true'
    ));

    register_rest_route('gamefo/v1', '/devices/count', array(
        'methods' => 'GET',
        'callback' => 'gamefo_get_device_count',
        'permission_callback' => function() {
            return current_user_can('manage_options');
        }
    ));
});

/**
 * Register a device token
 */
function gamefo_register_device(WP_REST_Request $request) {
    global $wpdb;

    if (!gamefo_check_rate_limit('devices_reg', 30, 60)) {
        return new WP_Error('rate_limited', 'Too many requests', array('status' => 429));
    }

    $token = sanitize_text_field((string) $request->get_param('token'));
    $platform = sanitize_text_field((string) ($request->get_param('platform') ?: 'unknown'));
    $language = sanitize_text_field((string) ($request->get_param('language') ?: 'cs'));

    if (!in_array($platform, array('android', 'ios', 'web', 'unknown'), true)) {
        $platform = 'unknown';
    }
    if (!in_array($language, array('cs', 'en'), true)) {
        $language = 'cs';
    }

    // Strict Expo token check — nezahlcujeme wp_options log při neplatných requestech
    if (!gamefo_is_valid_expo_token($token)) {
        return new WP_Error(
            'invalid_token',
            'Valid Expo push token required (ExponentPushToken[...])',
            array('status' => 400)
        );
    }

    $table_name = $wpdb->prefix . 'gamefo_devices';
    $now = current_time('mysql');

    // Atomický upsert (chráněný UNIQUE KEY na token)
    $result = $wpdb->query($wpdb->prepare(
        "INSERT INTO {$table_name} (token, platform, language, created_at, last_used)
         VALUES (%s, %s, %s, %s, %s)
         ON DUPLICATE KEY UPDATE platform = VALUES(platform), language = VALUES(language), last_used = VALUES(last_used)",
        $token,
        $platform,
        $language,
        $now,
        $now
    ));

    if ($result === false) {
        gamefo_push_log('REGISTER failed: DB error — ' . $wpdb->last_error);
        return new WP_Error('db_error', 'Failed to save token', array('status' => 500));
    }

    gamefo_push_log('REGISTER OK: platform=' . $platform . ', lang=' . $language);
    return new WP_REST_Response(array(
        'success' => true,
        'message' => 'Device registered successfully'
    ), 200);
}

/**
 * Unregister a device token
 */
function gamefo_unregister_device(WP_REST_Request $request) {
    global $wpdb;

    if (!gamefo_check_rate_limit('devices_unreg', 30, 60)) {
        return new WP_Error('rate_limited', 'Too many requests', array('status' => 429));
    }

    $token = sanitize_text_field((string) $request->get_param('token'));

    if (!gamefo_is_valid_expo_token($token)) {
        return new WP_Error('invalid_token', 'Valid Expo push token required', array('status' => 400));
    }

    $table_name = $wpdb->prefix . 'gamefo_devices';
    $deleted = $wpdb->delete($table_name, array('token' => $token), array('%s'));

    if ($deleted) {
        gamefo_push_log('UNREGISTER OK: token removed');
    }
    return new WP_REST_Response(array(
        'success' => true,
        'message' => 'Device unregistered'
    ), 200);
}

/**
 * Get registered device count
 */
function gamefo_get_device_count() {
    global $wpdb;
    $table_name = $wpdb->prefix . 'gamefo_devices';
    $count = $wpdb->get_var("SELECT COUNT(*) FROM $table_name");

    return new WP_REST_Response(array(
        'count' => (int) $count
    ), 200);
}

/**
 * 3. Send Notification on Post Publish (Polylang + featured_media race-safe)
 *
 * REST API publish: transition_post_status běží PŘED rest_after_insert_post
 * (kde Polylang nastaví jazyk en a REST controller doplní featured_media).
 * Proto při REST_REQUEST jen označíme post jako čekající a odešleme ho až v
 * rest_after_insert_post s prioritou 25 (po pll_set_post_language na prioritě 10).
 * Mimo REST (WP Admin) odložíme odeslání o 5 s přes WP-Cron.
 */
add_action('transition_post_status', 'gamefo_send_push_on_publish', 10, 3);
add_action('rest_after_insert_post', 'gamefo_flush_rest_push', 25, 2);
add_action('gamefo_async_send_push', 'gamefo_handle_async_push', 10, 1);

function gamefo_send_push_on_publish($new_status, $old_status, $post) {
    if ($new_status !== 'publish' || $old_status === 'publish') {
        return;
    }
    if ($post->post_type !== 'post') {
        return;
    }
    if (defined('DOING_AUTOSAVE') && DOING_AUTOSAVE) {
        return;
    }
    if (wp_is_post_revision($post->ID)) {
        return;
    }

    $transient_key = 'gamefo_push_sent_' . $post->ID;
    if (get_transient($transient_key)) {
        return;
    }
    set_transient($transient_key, true, 120);

    if (defined('REST_REQUEST') && REST_REQUEST) {
        if (!isset($GLOBALS['gamefo_pending_rest_push']) || !is_array($GLOBALS['gamefo_pending_rest_push'])) {
            $GLOBALS['gamefo_pending_rest_push'] = array();
        }
        $GLOBALS['gamefo_pending_rest_push'][$post->ID] = true;
        return;
    }

    if (!wp_next_scheduled('gamefo_async_send_push', array($post->ID))) {
        wp_schedule_single_event(time() + 5, 'gamefo_async_send_push', array($post->ID));
        if (function_exists('spawn_cron')) {
            spawn_cron();
        }
    }
}

function gamefo_flush_rest_push($post, $request) {
    if (empty($GLOBALS['gamefo_pending_rest_push'][$post->ID])) {
        return;
    }
    unset($GLOBALS['gamefo_pending_rest_push'][$post->ID]);
    $fresh_post = get_post($post->ID);
    if ($fresh_post && $fresh_post->post_status === 'publish') {
        gamefo_send_push_notification($fresh_post);
    }
}

function gamefo_handle_async_push($post_id) {
    $post = get_post((int) $post_id);
    if (!$post || $post->post_status !== 'publish' || $post->post_type !== 'post') {
        return;
    }
    gamefo_send_push_notification($post);
}

/**
 * Internal log — stores entries in wp_options (last 50)
 */
function gamefo_push_log($message) {
    $log = get_option('gamefo_push_log', array());
    if (!is_array($log)) {
        $log = array();
    }
    $log[] = array(
        'time' => current_time('Y-m-d H:i:s'),
        'message' => $message,
    );
    $log = array_slice($log, -50);
    update_option('gamefo_push_log', $log, false);
}

/**
 * Send push notification to all registered devices for post language
 */
function gamefo_send_push_notification($post) {
    global $wpdb;
    $table_name = $wpdb->prefix . 'gamefo_devices';

    $post_lang = 'cs';
    if (function_exists('pll_get_post_language') && $post->ID > 0) {
        $detected = pll_get_post_language($post->ID, 'slug');
        if ($detected) {
            $post_lang = $detected;
        }
    }

    $tokens = $wpdb->get_col($wpdb->prepare(
        "SELECT token FROM $table_name WHERE language = %s",
        $post_lang
    ));

    gamefo_push_log('Post #' . $post->ID . ' lang=' . $post_lang . ', matching devices=' . count($tokens));

    if (empty($tokens)) {
        gamefo_push_log('No devices for language "' . $post_lang . '", skipping.');
        return;
    }

    $api_url = 'https://exp.host/--/api/v2/push/send';

    $title = ($post_lang === 'en') ? 'NEW LOG RECEIVED' : 'NOVY LOG PRIJAT';
    $body = html_entity_decode(wp_strip_all_tags($post->post_title), ENT_QUOTES, 'UTF-8');
    $data = array(
        'postId' => $post->ID,
        'url' => ($post->ID > 0) ? get_permalink($post->ID) : home_url('/'),
        'type' => 'new_post'
    );

    $image = null;
    if ($post->ID > 0 && has_post_thumbnail($post->ID)) {
        $image = get_the_post_thumbnail_url($post->ID, 'medium');
    }

    $headers = array(
        'Content-Type' => 'application/json',
        'Accept' => 'application/json',
        'Accept-Encoding' => 'gzip, deflate',
    );
    $expo_token = get_option('gamefo_expo_access_token', '');
    if (!empty($expo_token)) {
        $headers['Authorization'] = 'Bearer ' . $expo_token;
    } else {
        gamefo_push_log('WARNING: No Expo access token configured!');
    }

    $chunks = array_chunk($tokens, 100);
    $now_ts = time();

    foreach ($chunks as $chunk) {
        $messages = array();

        foreach ($chunk as $token) {
            $message = array(
                'to' => $token,
                'title' => $title,
                'body' => $body,
                'data' => $data,
                'sound' => 'default',
                'priority' => 'high',
                'channelId' => 'default',
            );
            if ($image) {
                $message['image'] = $image;
            }
            $messages[] = $message;
        }

        if (!empty($messages)) {
            gamefo_push_log('Sending ' . count($messages) . ' message(s) to Expo API (title="' . substr($body, 0, 60) . '")');

            $response = wp_remote_post($api_url, array(
                'headers' => $headers,
                'body' => wp_json_encode($messages),
                'timeout' => 30,
                'blocking' => true
            ));

            if (is_wp_error($response)) {
                gamefo_push_log('ERROR (network): ' . $response->get_error_message());
            } else {
                $status_code = wp_remote_retrieve_response_code($response);
                $body_text = wp_remote_retrieve_body($response);
                gamefo_push_log('Expo response: HTTP ' . $status_code);

                $result = json_decode($body_text, true);
                if (isset($result['data']) && is_array($result['data'])) {
                    $invalid_tokens = array();
                    $pending_receipts = get_option('gamefo_pending_receipts', array());
                    if (!is_array($pending_receipts)) {
                        $pending_receipts = array();
                    }
                    foreach ($result['data'] as $i => $ticket) {
                        if (isset($ticket['status']) && $ticket['status'] === 'error'
                            && isset($ticket['details']['error'])
                            && $ticket['details']['error'] === 'DeviceNotRegistered'
                            && isset($chunk[$i])) {
                            $invalid_tokens[] = $chunk[$i];
                        } elseif (isset($ticket['id']) && isset($chunk[$i])) {
                            $pending_receipts[$ticket['id']] = array(
                                'token' => $chunk[$i],
                                'ts' => $now_ts,
                            );
                        }
                    }
                    if (count($pending_receipts) > 500) {
                        $pending_receipts = array_slice($pending_receipts, -500, 500, true);
                    }
                    update_option('gamefo_pending_receipts', $pending_receipts, false);
                    if (!empty($invalid_tokens)) {
                        foreach ($invalid_tokens as $bad_token) {
                            $wpdb->delete($table_name, array('token' => $bad_token), array('%s'));
                        }
                        gamefo_push_log('Cleanup: removed ' . count($invalid_tokens) . ' invalid token(s)');
                    }
                }
            }
        }
    }

    gamefo_push_log('Done — post ID ' . $post->ID . ', ' . count($tokens) . ' device(s)');
}

/**
 * Register Expo access token setting
 */
add_action('admin_init', function() {
    register_setting('gamefo_push_settings', 'gamefo_expo_access_token', array(
        'type' => 'string',
        'default' => '',
        'sanitize_callback' => 'sanitize_text_field',
    ));
});

/**
 * Admin menu page for managing devices
 */
add_action('admin_menu', function() {
    add_submenu_page(
        'options-general.php',
        'Push Notifications',
        'Push Notifications',
        'manage_options',
        'gamefo-push',
        'gamefo_push_admin_page'
    );
});

function gamefo_push_admin_page() {
    if (!current_user_can('manage_options')) {
        wp_die(esc_html__('You do not have permission to access this page.', 'gamefo-push'));
    }

    global $wpdb;
    $table_name = $wpdb->prefix . 'gamefo_devices';
    $nonce = isset($_POST['_wpnonce']) ? sanitize_text_field(wp_unslash($_POST['_wpnonce'])) : '';

    if (isset($_POST['reset_devices']) && wp_verify_nonce($nonce, 'gamefo_reset_devices')) {
        $wpdb->query("TRUNCATE TABLE $table_name");
        delete_option('gamefo_pending_receipts');
        gamefo_push_log('--- ALL DEVICES RESET (table truncated, ID counter reset to 1) ---');
        echo '<div class="notice notice-success"><p>All devices removed, ID counter reset to 1.</p></div>';
    }

    if (isset($_POST['delete_token']) && wp_verify_nonce($nonce, 'gamefo_delete_token')) {
        $token_id = isset($_POST['token_id']) ? intval($_POST['token_id']) : 0;
        if ($token_id > 0) {
            $wpdb->delete($table_name, array('id' => $token_id), array('%d'));
            echo '<div class="notice notice-success"><p>Token deleted.</p></div>';
        }
    }

    if (isset($_POST['send_test']) && wp_verify_nonce($nonce, 'gamefo_send_test')) {
        $test_post = (object) array(
            'ID' => 0,
            'post_title' => 'Test Notification',
            'post_type' => 'post'
        );
        gamefo_push_log('--- TEST NOTIFICATION TRIGGERED ---');
        gamefo_send_push_notification($test_post);
        echo '<div class="notice notice-success"><p>Test notification sent! See log below.</p></div>';
    }

    if (isset($_POST['check_receipts']) && wp_verify_nonce($nonce, 'gamefo_check_receipts')) {
        $pending_count = count(get_option('gamefo_pending_receipts', array()));
        if ($pending_count > 0) {
            gamefo_push_log('--- MANUAL RECEIPT CHECK TRIGGERED ---');
            gamefo_check_push_receipts();
            echo '<div class="notice notice-success"><p>Receipt check done (' . intval($pending_count) . ' ticket(s) checked). See log below.</p></div>';
        } else {
            echo '<div class="notice notice-warning"><p>No pending receipts to check. Send a notification first.</p></div>';
        }
    }

    if (isset($_POST['clear_log']) && wp_verify_nonce($nonce, 'gamefo_clear_log')) {
        delete_option('gamefo_push_log');
        echo '<div class="notice notice-success"><p>Log cleared.</p></div>';
    }

    $devices = $wpdb->get_results("SELECT * FROM $table_name ORDER BY last_used DESC LIMIT 100");
    $total = $wpdb->get_var("SELECT COUNT(*) FROM $table_name");
    ?>
    <div class="wrap">
        <h1>Push Notifications</h1>

        <div class="card" style="max-width: 600px; padding: 20px; margin-bottom: 20px;">
            <h2 style="margin-top: 0;">Expo Access Token</h2>
            <form method="post" action="options.php">
                <?php settings_fields('gamefo_push_settings'); ?>
                <p>
                    <input type="password" name="gamefo_expo_access_token" autocomplete="off"
                        value="<?php echo esc_attr(get_option('gamefo_expo_access_token', '')); ?>"
                        class="regular-text" placeholder="Expo access token" />
                </p>
                <p class="description">
                    Get your token at <a href="https://expo.dev/accounts/[owner]/settings/access-tokens" target="_blank" rel="noopener noreferrer">expo.dev → Settings → Access Tokens</a>.
                    Required for push delivery and expo.dev dashboard visibility.
                </p>
                <?php submit_button('Save Token', 'secondary'); ?>
            </form>
        </div>

        <div class="card" style="max-width: 400px; padding: 20px; margin-bottom: 20px;">
            <h2 style="margin-top: 0;">Statistics</h2>
            <p><strong>Registered devices:</strong> <?php echo esc_html($total); ?></p>
            <p><strong>Expo token:</strong> <?php echo get_option('gamefo_expo_access_token', '') ? '✅ Configured' : '❌ Not set'; ?></p>
            <form method="post" style="margin-top: 15px; display: flex; gap: 8px; align-items: flex-start;">
                <?php wp_nonce_field('gamefo_send_test'); ?>
                <button type="submit" name="send_test" class="button button-secondary"
                        onclick="return confirm('Send a live TEST notification to ALL registered CS devices?');">
                    Send Test Notification
                </button>
            </form>
            <?php $pending_count = count(get_option('gamefo_pending_receipts', array())); ?>
            <form method="post" style="margin-top: 8px;">
                <?php wp_nonce_field('gamefo_check_receipts'); ?>
                <button type="submit" name="check_receipts" class="button button-secondary">
                    Check Receipts Now
                </button>
                <span class="description" style="margin-left: 8px;"><?php echo intval($pending_count); ?> pending</span>
            </form>
        </div>

        <h2>Registered Devices</h2>
        <form method="post" style="margin-bottom: 10px;">
            <?php wp_nonce_field('gamefo_reset_devices'); ?>
            <button type="submit" name="reset_devices" class="button button-link-delete" onclick="return confirm('Remove ALL devices and reset ID counter to 1? This cannot be undone.');">
                Reset All Devices
            </button>
        </form>
        <table class="wp-list-table widefat fixed striped">
            <thead>
                <tr>
                    <th>ID</th>
                    <th>Token</th>
                    <th>Platform</th>
                    <th>Lang</th>
                    <th>Registered</th>
                    <th>Last Used</th>
                    <th>Actions</th>
                </tr>
            </thead>
            <tbody>
                <?php if (empty($devices)) : ?>
                    <tr><td colspan="7">No devices registered yet.</td></tr>
                <?php else : ?>
                    <?php foreach ($devices as $device) : ?>
                        <tr>
                            <td><?php echo esc_html($device->id); ?></td>
                            <td><code style="font-size: 11px;"><?php echo esc_html(substr($device->token, 0, 24) . '...'); ?></code></td>
                            <td><?php echo esc_html($device->platform); ?></td>
                            <td><?php echo esc_html(isset($device->language) ? strtoupper($device->language) : '—'); ?></td>
                            <td><?php echo esc_html($device->created_at); ?></td>
                            <td><?php echo esc_html($device->last_used); ?></td>
                            <td>
                                <form method="post" style="display: inline;">
                                    <?php wp_nonce_field('gamefo_delete_token'); ?>
                                    <input type="hidden" name="token_id" value="<?php echo esc_attr($device->id); ?>">
                                    <button type="submit" name="delete_token" class="button button-small" onclick="return confirm('Delete this token?');">
                                        Delete
                                    </button>
                                </form>
                            </td>
                        </tr>
                    <?php endforeach; ?>
                <?php endif; ?>
            </tbody>
        </table>

        <h2>Push Log</h2>
        <form method="post" style="margin-bottom: 10px;">
            <?php wp_nonce_field('gamefo_clear_log'); ?>
            <button type="submit" name="clear_log" class="button button-small">Clear Log</button>
        </form>
        <?php
        $log = get_option('gamefo_push_log', array());
        if (empty($log)) {
            echo '<p>No log entries yet. Click "Send Test Notification" to generate logs.</p>';
        } else {
            $log_reversed = array_reverse($log);
            echo '<div style="background: #1e1e1e; color: #d4d4d4; padding: 16px; border-radius: 4px; max-height: 400px; overflow-y: auto; font-family: monospace; font-size: 12px; line-height: 1.6;">';
            foreach ($log_reversed as $entry) {
                $color = '#d4d4d4';
                if (strpos($entry['message'], 'ERROR') !== false) {
                    $color = '#f44747';
                } elseif (strpos($entry['message'], 'WARNING') !== false) {
                    $color = '#ffcc00';
                } elseif (strpos($entry['message'], 'Done') === 0) {
                    $color = '#4ec949';
                } elseif (strpos($entry['message'], '--- TEST') !== false) {
                    $color = '#569cd6';
                } elseif (strpos($entry['message'], 'REGISTER') === 0 || strpos($entry['message'], 'UNREGISTER') === 0) {
                    $color = '#c586c0';
                }
                echo '<div style="color:' . esc_attr($color) . ';">';
                echo '<span style="color:#888;">[' . esc_html($entry['time']) . ']</span> ';
                echo esc_html($entry['message']);
                echo '</div>';
            }
            echo '</div>';
        }
        ?>

        <div class="card" style="max-width: 600px; padding: 20px; margin-top: 20px;">
            <h3 style="margin-top: 0;">API Endpoints</h3>
            <p><code>POST /wp-json/gamefo/v1/devices</code> - Register token</p>
            <pre style="background: #f1f1f1; padding: 10px;">{"token": "ExponentPushToken[xxx]", "platform": "android", "language": "cs"}</pre>
            <p><code>DELETE /wp-json/gamefo/v1/devices</code> - Unregister token</p>
            <pre style="background: #f1f1f1; padding: 10px;">{"token": "ExponentPushToken[xxx]"}</pre>
        </div>
    </div>
    <?php
}

/**
 * 5. Daily receipt check — cleans up tokens from uninstalled apps + expires stale receipts (>48h)
 */
add_action('gamefo_daily_receipt_check', 'gamefo_check_push_receipts');

add_action('init', function() {
    if (!wp_next_scheduled('gamefo_daily_receipt_check')) {
        wp_schedule_event(time(), 'daily', 'gamefo_daily_receipt_check');
    }
});

register_deactivation_hook(__FILE__, function() {
    wp_clear_scheduled_hook('gamefo_daily_receipt_check');
    wp_clear_scheduled_hook('gamefo_async_send_push');
});

function gamefo_check_push_receipts() {
    global $wpdb;

    $pending = get_option('gamefo_pending_receipts', array());
    if (empty($pending) || !is_array($pending)) {
        return;
    }

    // Expiruj tickety starší než 48 hodin (Expo je drží max 24h)
    $cutoff = time() - (48 * 3600);
    $expired = 0;
    foreach ($pending as $tid => $entry) {
        if (is_array($entry) && isset($entry['ts']) && $entry['ts'] < $cutoff) {
            unset($pending[$tid]);
            $expired++;
        }
    }
    if (empty($pending)) {
        update_option('gamefo_pending_receipts', array(), false);
        if ($expired > 0) {
            gamefo_push_log('Receipt check: expired ' . $expired . ' stale ticket(s)');
        }
        return;
    }

    gamefo_push_log('--- DAILY RECEIPT CHECK: ' . count($pending) . ' ticket(s) ---');

    $expo_token = get_option('gamefo_expo_access_token', '');
    $headers = array(
        'Content-Type' => 'application/json',
        'Accept' => 'application/json',
    );
    if (!empty($expo_token)) {
        $headers['Authorization'] = 'Bearer ' . $expo_token;
    }

    $ticket_ids = array_keys($pending);
    $table_name = $wpdb->prefix . 'gamefo_devices';
    $removed = 0;

    foreach (array_chunk($ticket_ids, 300) as $chunk) {
        $response = wp_remote_post('https://exp.host/--/api/v2/push/getReceipts', array(
            'headers' => $headers,
            'body' => wp_json_encode(array('ids' => $chunk)),
            'timeout' => 30,
        ));

        if (is_wp_error($response)) {
            gamefo_push_log('Receipt check ERROR: ' . $response->get_error_message());
            continue;
        }

        $body = json_decode(wp_remote_retrieve_body($response), true);
        if (!isset($body['data']) || !is_array($body['data'])) {
            gamefo_push_log('Receipt check: unexpected response format');
            continue;
        }

        foreach ($body['data'] as $ticket_id => $receipt) {
            if (isset($receipt['status']) && $receipt['status'] === 'error'
                && isset($receipt['details']['error'])
                && $receipt['details']['error'] === 'DeviceNotRegistered'
                && isset($pending[$ticket_id])) {
                $entry = $pending[$ticket_id];
                $bad_token = is_array($entry) ? ($entry['token'] ?? '') : (string) $entry;
                if ($bad_token !== '') {
                    $wpdb->delete($table_name, array('token' => $bad_token), array('%s'));
                    $removed++;
                }
            }
            unset($pending[$ticket_id]);
        }
    }

    update_option('gamefo_pending_receipts', $pending, false);

    if ($removed > 0) {
        gamefo_push_log('Receipt cleanup: removed ' . $removed . ' invalid token(s)');
    } else {
        gamefo_push_log('Receipt check done: all tokens valid' . ($expired > 0 ? " (expired {$expired})" : ''));
    }
}
