from flask_wtf import FlaskForm
from wtforms import BooleanField, SelectField, StringField
from wtforms.validators import DataRequired, Length, Optional, ValidationError


class GeneralSettingsForm(FlaskForm):
    server_name = StringField("Display Name", validators=[DataRequired()])
    member_name = StringField(
        "Member site name",
        filters=[lambda name: (name or "").strip()],
        validators=[Optional(), Length(max=80)],
    )
    wizard_acl_enabled = BooleanField(
        "Protect Wizard Access", default=True, validators=[Optional()]
    )
    hide_support_banner = BooleanField(
        "Hide support banner", default=False, validators=[Optional()]
    )
    portal_requests_enabled = BooleanField(
        "Allow portal access requests", default=False, validators=[Optional()]
    )
    expiry_action = SelectField(
        "Expiry Action",
        choices=[
            ("delete", "Delete User"),
            ("disable", "Disable User (if supported)"),
        ],
        default="delete",
        validators=[DataRequired()],
    )
    cinema_posters_source = SelectField(
        "Join Page Posters",
        choices=[],
        default="",
        validators=[Optional()],
    )

    def validate_member_name(self, field):
        if field.data and not field.data.isprintable():
            raise ValidationError("Use a single line for the member site name.")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        from app.models import MediaServer

        self.cinema_posters_source.choices = [
            ("", "First server (default)"),
            ("invite", "The server the invite is for"),
        ] + [
            (str(server.id), server.name)
            for server in MediaServer.query.order_by(MediaServer.name).all()
        ]
