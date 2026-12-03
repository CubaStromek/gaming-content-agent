"""
Gaming Content Agent — Web application factory.
"""

import os
from flask import Flask


def create_app():
    """Vytvoří a nakonfiguruje Flask aplikaci."""
    app = Flask(
        __name__,
        template_folder=os.path.join(os.path.dirname(__file__), 'templates'),
        static_folder=os.path.join(os.path.dirname(__file__), 'static'),
    )

    # Limit velikosti těla requestu (12 MB — pokrývá 10 MB upload + multipart overhead)
    app.config['MAX_CONTENT_LENGTH'] = 12 * 1024 * 1024

    @app.after_request
    def _security_headers(response):
        response.headers.setdefault('X-Content-Type-Options', 'nosniff')
        response.headers.setdefault('X-Frame-Options', 'DENY')
        response.headers.setdefault('Referrer-Policy', 'same-origin')
        response.headers.setdefault(
            'Content-Security-Policy',
            "default-src 'self'; "
            "script-src 'self' 'unsafe-inline'; "
            "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
            "font-src 'self' https://fonts.gstatic.com; "
            "img-src 'self' https: blob: data:; "
            "connect-src 'self'; "
            "object-src 'none'; "
            "base-uri 'self'; "
            "frame-ancestors 'none'",
        )
        return response

    # Register blueprints
    from web.blueprints.core import core_bp
    from web.blueprints.history import history_bp
    from web.blueprints.articles import articles_bp
    from web.blueprints.podcasts import podcasts_bp
    from web.blueprints.feeds_api import feeds_api_bp
    from web.blueprints.wp_api import wp_api_bp
    from web.blueprints.game_search_api import game_search_api_bp
    from web.blueprints.decisions import decisions_bp

    app.register_blueprint(core_bp)
    app.register_blueprint(history_bp)
    app.register_blueprint(articles_bp)
    app.register_blueprint(podcasts_bp)
    app.register_blueprint(feeds_api_bp)
    app.register_blueprint(wp_api_bp)
    app.register_blueprint(game_search_api_bp)
    app.register_blueprint(decisions_bp)

    return app
