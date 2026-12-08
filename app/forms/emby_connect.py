from flask_wtf import FlaskForm
from wtforms import BooleanField, StringField
from wtforms.validators import DataRequired, Email, Length, ValidationError

from app.forms.join import JoinForm
from app.forms.validators import strip_filter


class EmbyConnectEmailForm(FlaskForm):
    connect_email = StringField(
        "Emby Connect email",
        filters=[strip_filter],
        validators=[DataRequired(), Email(), Length(max=320)],
    )
    confirm_connect_email = BooleanField(
        "This is the email I use (or will use) for my separate Emby Connect account.",
        validators=[DataRequired(message="Please confirm your Emby Connect email.")],
    )


class EmbyLocalJoinForm(JoinForm):
    def validate_password(self, field):
        if len(field.data or "") > 128:
            raise ValidationError("Local password must be at most 128 characters.")


class EmbyConnectJoinForm(EmbyLocalJoinForm, EmbyConnectEmailForm):
    pass


class EmbyConnectRetryForm(FlaskForm):
    pass
