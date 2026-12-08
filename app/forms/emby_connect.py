from flask_wtf import FlaskForm
from wtforms import BooleanField, StringField
from wtforms.validators import DataRequired, Email, Length, ValidationError

from app.forms.join import JoinForm
from app.forms.validators import strip_filter


class EmbyConnectStartForm(FlaskForm):
    connect_email = StringField(
        "Emby Connect email",
        filters=[strip_filter],
        validators=[DataRequired(), Email(), Length(max=320)],
    )


class EmbyConnectEmailForm(EmbyConnectStartForm):
    confirm_connect_email = BooleanField(
        "I have an Emby Connect account and have confirmed its email.",
        validators=[
            DataRequired(
                message="Create your Emby Connect account and confirm its email first."
            )
        ],
    )


class EmbyLocalJoinForm(JoinForm):
    def validate_password(self, field):
        if len(field.data or "") > 128:
            raise ValidationError("Local password must be at most 128 characters.")


class EmbyConnectJoinForm(EmbyLocalJoinForm, EmbyConnectEmailForm):
    pass


class EmbyConnectRetryForm(FlaskForm):
    pass
