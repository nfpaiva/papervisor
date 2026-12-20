# vulture_whitelist.py
# Symbols vulture marks as unused that are used dynamically (Flask decorators,
# dataclasses.asdict serialisation). Each entry names where it is used.

# --- src/papervisor/webui/app.py ---
# Flask calls these through @app.context_processor and @app.route.
_.common  # noqa: F821
_.overview  # noqa: F821
_.known_host  # noqa: F821

# --- src/papervisor/webui/protocol_routes.py ---
# Flask calls these through @app.route; the templates read the rest.
_.protocol_page  # noqa: F821
_.protocol_preview  # noqa: F821
_.protocol_save  # noqa: F821
_.protocol_queries  # noqa: F821
_.protocol_count  # noqa: F821
_.used_by  # noqa: F821

# --- src/papervisor/webui/search_routes.py ---
# Flask calls these through @app.route; the templates read the rest.
_.search_job  # noqa: F821
_.search_run  # noqa: F821
_.search_stop  # noqa: F821
_.label  # noqa: F821
_.changed  # noqa: F821
_.precision  # noqa: F821
_.edited  # noqa: F821

# --- src/papervisor/webui/start.py ---
# Flask calls these through @app.route; the template reads the rest.
_.start_open  # noqa: F821
_.start_new  # noqa: F821
_.to_screen  # noqa: F821

# --- src/papervisor/webui/review_routes.py ---
# Flask calls these through @app.route.
_.reviews  # noqa: F821
_.review  # noqa: F821
_.review_save  # noqa: F821
_.review_apply  # noqa: F821

# Read by the templates (review.html, review_apply.html, reviews.html).
_.count_notes  # noqa: F821
_.choice  # noqa: F821
_.queries  # noqa: F821
_.heading  # noqa: F821
_.before  # noqa: F821
_.diff  # noqa: F821

# --- src/papervisor/protocol/writer.py ---
# ruamel.yaml reads these settings when it writes.
_.width  # noqa: F821
_.preserve_quotes  # noqa: F821

# --- src/papervisor/webui/fulltext_routes.py ---
# Flask calls these through @app.route.
_.fulltext_pdf  # noqa: F821
_.fulltext_text  # noqa: F821
_.fulltext_fetch  # noqa: F821
_.fulltext_upload  # noqa: F821
_.fulltext_url  # noqa: F821

# --- src/papervisor/migrate/runner.py ---
# MigrationReport fields are written to migration_report.json through asdict.
_.migrated_at  # noqa: F821
