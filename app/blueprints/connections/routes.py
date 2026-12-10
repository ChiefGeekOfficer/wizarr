from flask import (
    Blueprint,
    flash,
    make_response,
    redirect,
    render_template,
    request,
    url_for,
)
from flask_babel import gettext as _
from flask_login import login_required
from sqlalchemy.orm.attributes import set_committed_value

from app.extensions import db
from app.forms.connections import ConnectionForm
from app.models import Connection
from app.services.companions import get_companion_client

connections_bp = Blueprint("connections", __name__, url_prefix="/settings/connections")


def _render_form(form, action, connection=None):
    modal = bool(request.headers.get("HX-Request"))
    template = (
        "modals/connection-form.html" if modal else "settings/connections/form.html"
    )
    response = make_response(
        render_template(template, form=form, action=action, connection=connection)
    )
    if modal and request.method == "POST":
        # A validation failure replaces this modal, not the settings list beneath it.
        response.headers["HX-Retarget"] = "#connection-modal"
        response.headers["HX-Reswap"] = "innerHTML"
    return response


def _candidate(form):
    connection = Connection(
        connection_type=form.connection_type.data,
        name=form.name.data,
        url=form.url.data,
        api_key=form.api_key.data,
        media_server_id=form.media_server_id.data,
        provision_plex_users=form.provision_plex_users.data,
        provision_media_users=form.provision_media_users.data,
        enable_watchlist_sync=form.enable_watchlist_sync.data,
    )
    # Bind the selected server for testing without adding a transient object to
    # the persistent server's connection collection.
    set_committed_value(connection, "media_server", form.selected_server)
    return connection


@connections_bp.route("/", methods=["GET"])
@login_required
def list_connections():
    """List all connections."""
    connections = (
        Connection.query.join(Connection.media_server).order_by(Connection.name).all()
    )

    if request.headers.get("HX-Request"):
        return render_template("settings/connections.html", connections=connections)
    return redirect(url_for("settings.page") + "#connections")


@connections_bp.route("/create", methods=["GET", "POST"])
@login_required
def create_connection():
    """Create a new connection."""
    form = ConnectionForm()

    # Pre-select connection type if provided
    connection_type = request.args.get("connection_type") or request.form.get(
        "connection_type"
    )
    if connection_type and request.method == "GET":
        form.connection_type.data = connection_type

    if form.validate_on_submit():
        # Test the connection before saving
        test_connection = _candidate(form)

        try:
            connection_type = form.connection_type.data
            if not connection_type:
                flash(_("Connection type is required"), "error")
                return _render_form(form, "create")

            client_class = get_companion_client(connection_type)
            client = client_class()
            test_result = client.test_connection(test_connection)

            if test_result["status"] == "error":
                form.url.errors.append(test_result["message"])
                return _render_form(form, "create")
            if test_result["status"] == "success":
                flash(_("Connection test successful!"), "info")
        except ValueError:
            # Unknown connection type - this shouldn't happen due to form validation
            flash(_("Unknown connection type"), "error")
            return _render_form(form, "create")

        # Save the connection
        connection = Connection(
            connection_type=form.connection_type.data,
            name=form.name.data,
            url=form.url.data,
            api_key=form.api_key.data,
            media_server_id=form.media_server_id.data,
            provision_plex_users=form.provision_plex_users.data,
            provision_media_users=form.provision_media_users.data,
            enable_watchlist_sync=form.enable_watchlist_sync.data,
        )
        db.session.add(connection)
        db.session.commit()

        flash(_("Connection created successfully!"), "success")

        if request.headers.get("HX-Request"):
            return list_connections()
        return redirect(url_for("connections.list_connections"))
    return _render_form(form, "create")


@connections_bp.route("/<int:connection_id>/edit", methods=["GET", "POST"])
@login_required
def edit_connection(connection_id: int):
    """Edit an existing connection."""
    connection = db.get_or_404(Connection, connection_id)
    form = ConnectionForm(obj=connection)

    if form.validate_on_submit():
        if form.connection_type.data == "overseerr" and (
            form.provision_plex_users.data or form.provision_media_users.data
        ):
            result = get_companion_client("overseerr")().test_connection(
                _candidate(form)
            )
            if result["status"] == "error":
                form.url.errors.append(result["message"])
                return _render_form(form, "edit", connection)
        connection.connection_type = form.connection_type.data
        connection.name = form.name.data
        connection.url = form.url.data
        connection.api_key = form.api_key.data
        connection.media_server_id = form.media_server_id.data
        connection.provision_plex_users = form.provision_plex_users.data
        connection.provision_media_users = form.provision_media_users.data
        connection.enable_watchlist_sync = form.enable_watchlist_sync.data

        db.session.commit()

        flash(_("Connection updated successfully!"), "success")

        if request.headers.get("HX-Request"):
            return list_connections()
        return redirect(url_for("connections.list_connections"))

    return _render_form(form, "edit", connection)


@connections_bp.route("/<int:connection_id>/delete", methods=["POST"])
@login_required
def delete_connection(connection_id: int):
    """Delete a connection."""
    connection = db.get_or_404(Connection, connection_id)

    db.session.delete(connection)
    db.session.commit()

    flash(_("Connection deleted successfully!"), "success")

    if request.headers.get("HX-Request"):
        return list_connections()
    return redirect(url_for("connections.list_connections"))


@connections_bp.route("/test", methods=["POST"])
@login_required
def test_connection():
    """Test a connection without saving it."""
    form = ConnectionForm()

    if not form.validate_on_submit():
        # Check if it's just a CSRF error
        if form.errors.get("csrf_token"):
            return render_template(
                "_partials/test_result.html",
                status="error",
                message=_("Please refresh the page and try again (CSRF token expired)"),
            )
        return render_template(
            "_partials/test_result.html",
            status="error",
            message=" ".join(
                str(error) for errors in form.errors.values() for error in errors
            ),
        )

    # Create a temporary connection object for testing
    test_conn = _candidate(form)

    try:
        connection_type = form.connection_type.data
        if not connection_type:
            return render_template(
                "_partials/test_result.html",
                status="error",
                message=_("Connection type is required"),
            )

        client_class = get_companion_client(connection_type)
        client = client_class()
        result = client.test_connection(test_conn)

        return render_template(
            "_partials/test_result.html",
            status=result["status"],
            message=result["message"],
        )
    except ValueError:
        return render_template(
            "_partials/test_result.html",
            status="error",
            message=_("Unknown connection type"),
        )
