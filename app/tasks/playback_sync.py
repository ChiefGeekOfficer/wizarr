"""Serialize the one-time copier and recurring reconciler in the background leader."""

from time import monotonic

from app.extensions import db
from app.native_models import NativeMigrationJob
from app.services import native_migration


def process_pending(app):
    # The only scheduler runs under the existing cross-process leader lock.
    # One max_instances=1 job for both writers also prevents thread overlap.
    native_migration.process_pending(app)

    from app.playback_models import PlaybackGroup
    from app.services import playback_sync

    with app.app_context():
        busy = {
            row.identity_id
            for row in db.session.query(NativeMigrationJob.identity_id)
            .filter(
                NativeMigrationJob.state.in_((*native_migration.ACTIVE, "rechecking"))
            )
            .distinct()
        }
        # Return control for the next migration batch even if many users are
        # due. The reconciler orders groups by queue priority and due time.
        deadline = monotonic() + 12
        for group_id in playback_sync.due_ids():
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
