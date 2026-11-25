"""HTTP routes, one blueprint per area. register_routes() wires them and the shared hooks into the app."""

from app.routes import builder, common, framework, market, momentum, pages, spx, tasty


def register_routes(app):
    for module in (pages, market, tasty, spx, momentum, builder, framework):
        app.register_blueprint(module.bp)
    app.before_request(common.guard_api_request)
    app.after_request(common.no_store)
    app.register_error_handler(404, common.not_found)
    app.register_error_handler(405, common.not_found)
