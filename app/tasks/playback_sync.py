"""Serialize the one-time copier and recurring reconciler in the background leader."""

from time import monotonic

from app.extensions import db
from app.services import native_migration


def process_pending(app):
    # One max_instances=1 job under the existing leader lock for both writers.
    # Service the preview queue before another potentially long copy batch.
    # Isolate failures so a broken job cannot indefinitely starve the other queue.
    try:
        _process_syncs(app)
    except Exception:
        app.logger.error("Cannot dispatch playback sync jobs")
    try:
        native_migration.process_pending(app)
    except Exception:
        app.logger.error("Cannot dispatch watch history copies")


def _process_syncs(app):
    from app.playback_models import PlaybackGroup
    from app.services import playback_sync

    with app.app_context():
        pending = playback_sync.due_ids()
        if not pending:
            return
        busy = playback_sync.migration_blockers()
        # Return control for the next migration batch even if many users are
        # due. The reconciler orders groups by queue priority and due time.
        deadline = monotonic() + 12
        for group_id in pending:
            if monotonic() >= deadline:
                break
            try:
                group = db.session.get(PlaybackGroup, group_id)
                if group and group.identity_id not in busy:
                    playback_sync.process_group(group_id)
            except Exception:
                # The worker's durable lease permits recovery. Never log the
                # upstream exception, which can include a private media URL.
                db.session.rollback()
                app.logger.error("Watch sync interrupted for group %s", group_id)
            finally:
                db.session.remove()
