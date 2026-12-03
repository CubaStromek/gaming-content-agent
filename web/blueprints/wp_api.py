"""WordPress Publishing API: /api/wp/*."""

from flask import Blueprint, request
from werkzeug.utils import secure_filename

from article_postprocess import sanitize_article_html
from logger import setup_logger
from web.auth import require_auth, require_safe_origin
from web.helpers import json_response, get_json_dict
import config
import net_safety
import publish_log
import wp_publisher

log = setup_logger(__name__)

wp_api_bp = Blueprint('wp_api', __name__)

ALLOWED_MEDIA_TYPES = {'image/jpeg', 'image/png', 'image/gif', 'image/webp'}
MAX_UPLOAD_SIZE = 10 * 1024 * 1024  # 10 MB


def _is_safe_external_url(url: str) -> bool:
    """Validuje URL proti SSRF: jen https, žádné lokální/privátní/CGNAT IP."""
    return net_safety.is_safe_external_url(url, allow_http=False)


def _stream_download(url: str, max_bytes: int):
    """Streamuje download s tvrdým limitem velikosti a bezpečnými redirecty.
    Vrací (data, content_type, error).
    """
    data, ctype, _final_url, err = net_safety.stream_download(
        url,
        max_bytes=max_bytes,
        timeout=15,
        max_redirects=3,
        allow_http=False,
    )
    return data, ctype, err


def _str_field(data: dict, key: str, default: str = '') -> str:
    val = data.get(key)
    return val.strip() if isinstance(val, str) else default


@wp_api_bp.route('/api/wp/status')
@require_auth
def api_wp_status():
    return json_response({
        'configured': wp_publisher.is_configured(),
        'url': config.WP_URL if wp_publisher.is_configured() else '',
    })


@wp_api_bp.route('/api/wp/categories')
@require_auth
def api_wp_categories():
    if not wp_publisher.is_configured():
        return json_response({'error': 'WordPress not configured'}), 400

    force_refresh = request.args.get('refresh') == '1'
    lang = request.args.get('lang')
    categories, error = wp_publisher.get_categories(force_refresh=force_refresh, lang=lang)
    if error:
        return json_response({'error': error}), 500

    return json_response({'categories': categories})


@wp_api_bp.route('/api/wp/status-tags')
@require_auth
def api_wp_status_tags():
    if not wp_publisher.is_configured():
        return json_response({'error': 'WordPress not configured'}), 400

    force_refresh = request.args.get('refresh') == '1'
    tags, error = wp_publisher.get_status_tags(force_refresh=force_refresh)
    if error:
        return json_response({'error': error}), 500

    return json_response({'status_tags': tags})


@wp_api_bp.route('/api/wp/upload-from-url', methods=['POST'])
@require_safe_origin
@require_auth
def api_wp_upload_from_url():
    if not wp_publisher.is_configured():
        return json_response({'error': 'WordPress not configured'}), 400

    data, err = get_json_dict(request)
    if err:
        return json_response({'error': err}), 400

    image_url = _str_field(data, 'url')
    caption = _str_field(data, 'caption')
    alt_text = _str_field(data, 'alt_text')

    if not image_url:
        return json_response({'error': 'Missing URL'}), 400

    if not _is_safe_external_url(image_url):
        return json_response({'error': 'URL must be https and resolve to a public address'}), 400

    file_data, content_type, dl_err = _stream_download(image_url, MAX_UPLOAD_SIZE)
    if dl_err:
        return json_response({'error': f'Cannot download image: {dl_err}'}), 502

    detected_mime = net_safety.detect_image_mime(file_data)
    if detected_mime not in ALLOWED_MEDIA_TYPES:
        return json_response({'error': f'File content is not a supported image ({content_type})'}), 400

    raw_name = image_url.split('/')[-1].split('?')[0] or 'game-image.jpg'
    safe_name = secure_filename(raw_name)
    if not safe_name or '.' not in safe_name:
        ext = detected_mime.split('/')[-1].replace('jpeg', 'jpg')
        safe_name = f'game-image.{ext}'

    media_id, error = wp_publisher.upload_media_file(
        file_data=file_data,
        filename=safe_name,
        content_type=detected_mime,
        caption=caption,
        alt_text=alt_text,
    )

    if error:
        return json_response({'error': error}), 500

    return json_response({'media_id': media_id})


@wp_api_bp.route('/api/wp/upload-media', methods=['POST'])
@require_safe_origin
@require_auth
def api_wp_upload_media():
    if not wp_publisher.is_configured():
        return json_response({'error': 'WordPress not configured'}), 400

    if 'file' not in request.files:
        return json_response({'error': 'No file provided'}), 400

    f = request.files['file']
    if not f.filename:
        return json_response({'error': 'Empty filename'}), 400

    content_type = (f.content_type or 'application/octet-stream').split(';')[0].strip().lower()
    if content_type not in ALLOWED_MEDIA_TYPES:
        return json_response({'error': f'Unsupported file type: {content_type}. Allowed: {", ".join(sorted(ALLOWED_MEDIA_TYPES))}'}), 400

    safe_filename = secure_filename(f.filename)
    if not safe_filename:
        return json_response({'error': 'Invalid filename'}), 400

    file_data = f.read(MAX_UPLOAD_SIZE + 1)
    if len(file_data) > MAX_UPLOAD_SIZE:
        return json_response({'error': f'File too large. Maximum: {MAX_UPLOAD_SIZE // (1024*1024)} MB'}), 400

    detected_mime = net_safety.detect_image_mime(file_data)
    if detected_mime not in ALLOWED_MEDIA_TYPES:
        return json_response({'error': 'Uploaded file bytes do not match a valid image format'}), 400

    caption = (request.form.get('caption') or '').strip()
    alt_text = (request.form.get('alt_text') or '').strip()

    media_id, error = wp_publisher.upload_media_file(
        file_data=file_data,
        filename=safe_filename,
        content_type=detected_mime,
        caption=caption,
        alt_text=alt_text,
    )

    if error:
        return json_response({'error': error}), 500

    return json_response({'media_id': media_id})


@wp_api_bp.route('/api/wp/publish', methods=['POST'])
@require_safe_origin
@require_auth
def api_wp_publish():
    if not wp_publisher.is_configured():
        return json_response({'error': 'WordPress not configured'}), 400

    data, err = get_json_dict(request)
    if err:
        return json_response({'error': err}), 400

    title = _str_field(data, 'title')
    content = _str_field(data, 'content')
    categories = data.get('categories') or []
    tags_str = _str_field(data, 'tags')
    status_tag = _str_field(data, 'status_tag')
    lang = _str_field(data, 'lang')
    featured_media_id = data.get('featured_media_id')

    if not title or not content:
        return json_response({'error': 'Title and content are required'}), 400

    tag_names = [t.strip() for t in tags_str.split(',') if t.strip()] if tags_str else []

    content = sanitize_article_html(wp_publisher.strip_first_heading(content))

    score = data.get('score', 3)
    source_info = '' if data.get('short_news') else _str_field(data, 'source_info')
    topic_meta = data.get('topic_meta') or {}
    if not isinstance(topic_meta, dict):
        topic_meta = {}

    result, error = wp_publisher.create_draft(
        title=title,
        content=content,
        category_ids=categories if categories else None,
        tag_names=tag_names if tag_names else None,
        lang=lang if lang else None,
        featured_image_id=featured_media_id,
        status_tag=status_tag if status_tag else None,
        source_info=source_info if source_info else None,
    )

    if error:
        return json_response({'error': error}), 500

    try:
        post_id = result.get('id')
        view_url = result.get('view_url') or ''
        log_entry = {
            'action': 'published',
            'source': 'dashboard',
            'short_news': bool(data.get('short_news')),
            'score': score,
            'run_id': topic_meta.get('run_id', ''),
            'topic_index': topic_meta.get('topic_index', 0),
            'topic': topic_meta.get('topic', ''),
            'title': title,
            'suggested_title': topic_meta.get('suggested_title', ''),
            'published_title': title,
            'virality_score': topic_meta.get('virality_score', 0),
            'seo_keywords': topic_meta.get('seo_keywords', ''),
            'sources': topic_meta.get('sources', []),
            'source_count': topic_meta.get('source_count', 0),
            'categories_cs': categories if lang == 'cs' else [],
            'categories_en': categories if lang == 'en' else [],
            'status_tag': status_tag,
            'tags': tags_str,
            'lang': lang,
            'has_image': featured_media_id is not None,
            'cs_post_id': post_id if lang == 'cs' else None,
            'en_post_id': post_id if lang == 'en' else None,
            'cs_url': view_url if lang == 'cs' else '',
            'en_url': view_url if lang == 'en' else '',
            'wp_post_cs': post_id if lang == 'cs' else None,
            'wp_post_en': post_id if lang == 'en' else None,
        }
        publish_log.log_decision(log_entry)
    except Exception:
        log.exception("Failed to log publish decision (run_id=%s)", topic_meta.get('run_id', ''))

    return json_response({'post': result})


@wp_api_bp.route('/api/wp/publish-both', methods=['POST'])
@require_safe_origin
@require_auth
def api_wp_publish_both():
    if not wp_publisher.is_configured():
        return json_response({'error': 'WordPress not configured'}), 400

    data, err = get_json_dict(request)
    if err:
        return json_response({'error': err}), 400

    title_cs = _str_field(data, 'title_cs')
    title_en = _str_field(data, 'title_en')
    content_cs = _str_field(data, 'content_cs')
    content_en = _str_field(data, 'content_en')
    categories_cs = data.get('categories_cs', data.get('categories', [])) or []
    categories_en = data.get('categories_en', data.get('categories', [])) or []
    tags_str = _str_field(data, 'tags')
    status_tag_cs = _str_field(data, 'status_tag_cs') or _str_field(data, 'status_tag')
    status_tag_en = _str_field(data, 'status_tag_en') or _str_field(data, 'status_tag')
    featured_media_id = data.get('featured_media_id')
    score = data.get('score', 3)
    source_info = '' if data.get('short_news') else _str_field(data, 'source_info')
    topic_meta = data.get('topic_meta') or {}
    if not isinstance(topic_meta, dict):
        topic_meta = {}

    if not title_cs or not content_cs or not title_en or not content_en:
        return json_response({'error': 'Both CS and EN title+content are required'}), 400

    tag_names = [t.strip() for t in tags_str.split(',') if t.strip()] if tags_str else []

    content_cs = sanitize_article_html(wp_publisher.strip_first_heading(content_cs))
    content_en = sanitize_article_html(wp_publisher.strip_first_heading(content_en))

    result_cs, error_cs = wp_publisher.create_draft(
        title=title_cs,
        content=content_cs,
        category_ids=categories_cs if categories_cs else None,
        tag_names=tag_names if tag_names else None,
        lang='cs',
        featured_image_id=featured_media_id,
        status_tag=status_tag_cs if status_tag_cs else None,
        source_info=source_info if source_info else None,
    )
    if error_cs:
        return json_response({'error': f'CS draft failed: {error_cs}'}), 500

    result_en, error_en = wp_publisher.create_draft(
        title=title_en,
        content=content_en,
        category_ids=categories_en if categories_en else None,
        tag_names=tag_names if tag_names else None,
        lang='en',
        featured_image_id=featured_media_id,
        status_tag=status_tag_en if status_tag_en else None,
        source_info=source_info if source_info else None,
    )
    if error_en:
        return json_response({'error': f'EN draft failed: {error_en}. CS draft was created: {result_cs["edit_url"]}'}), 500

    link_result, link_error = wp_publisher.link_translations(result_cs['id'], result_en['id'])

    try:
        log_entry = {
            'action': 'published',
            'source': 'dashboard',
            'short_news': bool(data.get('short_news')),
            'score': score,
            'run_id': topic_meta.get('run_id', ''),
            'topic_index': topic_meta.get('topic_index', 0),
            'topic': topic_meta.get('topic', ''),
            'title': title_cs,
            'en_title': title_en,
            'suggested_title': topic_meta.get('suggested_title', ''),
            'published_title': title_cs,
            'virality_score': topic_meta.get('virality_score', 0),
            'seo_keywords': topic_meta.get('seo_keywords', ''),
            'sources': topic_meta.get('sources', []),
            'source_count': topic_meta.get('source_count', 0),
            'categories_cs': categories_cs,
            'categories_en': categories_en,
            'status_tag_cs': status_tag_cs,
            'status_tag_en': status_tag_en,
            'tags': tags_str,
            'lang': 'both',
            'has_image': featured_media_id is not None,
            'cs_post_id': result_cs.get('id'),
            'en_post_id': result_en.get('id'),
            'cs_url': result_cs.get('view_url', ''),
            'en_url': result_en.get('view_url', ''),
            'wp_post_cs': result_cs.get('id'),
            'wp_post_en': result_en.get('id'),
            'translations_linked': link_result is not None,
        }
        publish_log.log_decision(log_entry)
    except Exception:
        log.exception("Failed to log publish-both decision (run_id=%s)", topic_meta.get('run_id', ''))

    return json_response({
        'post_cs': result_cs,
        'post_en': result_en,
        'linked': link_result is not None,
        'link_error': link_error,
    })


@wp_api_bp.route('/api/wp/log-skip', methods=['POST'])
@require_safe_origin
@require_auth
def api_wp_log_skip():
    data, err = get_json_dict(request)
    if err:
        return json_response({'error': err}), 400
    topic_meta = data.get('topic_meta') or {}
    if not isinstance(topic_meta, dict):
        topic_meta = {}

    try:
        log_entry = {
            'action': 'skipped',
            'score': 0,
            'run_id': topic_meta.get('run_id', ''),
            'topic_index': topic_meta.get('topic_index', 0),
            'topic': topic_meta.get('topic', ''),
            'suggested_title': topic_meta.get('suggested_title', ''),
            'virality_score': topic_meta.get('virality_score', 0),
            'seo_keywords': topic_meta.get('seo_keywords', ''),
            'sources': topic_meta.get('sources', []),
            'source_count': topic_meta.get('source_count', 0),
        }
        publish_log.log_decision(log_entry)
    except Exception:
        log.exception("Failed to log skip decision")
        return json_response({'error': 'Failed to log skip'}), 500

    return json_response({'ok': True})


@wp_api_bp.route('/api/wp/publish-stats')
@require_auth
def api_wp_publish_stats():
    try:
        stats = publish_log.get_stats()
        return json_response(stats)
    except Exception:
        log.exception("Failed to fetch publish stats")
        return json_response({'error': 'Failed to load publish stats'}), 500
