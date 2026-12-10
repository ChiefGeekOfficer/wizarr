from flask_wtf import FlaskForm
from wtforms import BooleanField, SelectField, StringField
from wtforms.validators import DataRequired, ValidationError

from app.extensions import db
from app.models import MediaServer
from app.services.companions import list_companion_types
from app.services.outbound import OutboundURL


class ConnectionForm(FlaskForm):
    """Form for creating/editing connections."""

    connection_type = SelectField("Connection Type", validators=[DataRequired()])
    name = StringField("Connection Name", validators=[DataRequired()])
    url = StringField("Service URL", validators=[OutboundURL()])
    api_key = StringField("API Key")
    media_server_id = SelectField(
        "Media Server", coerce=int, validators=[DataRequired()]
    )
    provision_plex_users = BooleanField(
        "Create Seerr accounts for invited Plex users", default=False
    )
    provision_media_users = BooleanField(
        "Create Seerr accounts for invited users", default=False
    )
    enable_watchlist_sync = BooleanField(
        "Enable Plex watchlist requests for new accounts", default=False
    )

    @property
    def selected_server(self):
        return (
            db.session.get(MediaServer, self.media_server_id.data)
            if self.media_server_id.data
            else None
        )

    @property
    def selected_platform(self):
        server = self.selected_server
        return (
            server.server_type if server else next(iter(self.server_types.values()), "")
        )

    def validate(self, extra_validators=None):
        # Hidden platform options cannot activate behavior on another platform.
        platform = self.selected_platform
        seerr = self.connection_type.data == "overseerr"
        if not seerr or platform != "plex":
            self.provision_plex_users.data = False
            self.enable_watchlist_sync.data = False
        if not seerr or platform not in ("emby", "jellyfin"):
            self.provision_media_users.data = False
        return super().validate(extra_validators)

    def validate_url(self, field):
        if (
            self.provision_plex_users.data or self.provision_media_users.data
        ) and not field.data:
            raise ValidationError(
                "Enter the Seerr Service URL to enable account creation."
            )

    def validate_api_key(self, field):
        if self.provision_media_users.data and not (field.data or "").strip():
            raise ValidationError(
                "Enter your Seerr API key to create accounts for Jellyfin or Emby users."
            )

    def validate_enable_watchlist_sync(self, field):
        if field.data and not self.provision_plex_users.data:
            raise ValidationError(
                "Enable account creation before enabling Plex watchlist requests."
            )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        # Connection type choices - dynamically generated from registered companion clients
        self.connection_type.choices = list_companion_types()

        # Populate media server choices
        servers = MediaServer.query.order_by(MediaServer.name).all()
        self.server_types = {str(server.id): server.server_type for server in servers}
        self.media_server_id.choices = [
            (server.id, f"{server.name} ({server.server_type.title()})")
            for server in servers
        ]
