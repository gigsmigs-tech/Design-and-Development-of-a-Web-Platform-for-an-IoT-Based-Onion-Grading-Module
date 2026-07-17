import datetime, uuid
from .extensions import db, ma
from marshmallow_sqlalchemy import auto_field
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID
from sqlalchemy import func, Enum as SAEnum
from sqlalchemy.orm import Mapped, relationship
from enum import Enum

utcnow = lambda: datetime.datetime.now(datetime.timezone.utc)


class Device(db.Model):
    __tablename__ = "device"
    __table_args__ = (db.UniqueConstraint("display_name", name="unique_display_name"),)

    device_id = db.Column(db.Integer, primary_key=True)
    public_id = db.Column(
        UUID(as_uuid=True),
        unique=True,
        nullable=False,
        default=uuid.uuid4,
    )
    display_name = db.Column(db.String(150), nullable=False)
    description = db.Column(db.Text)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow)
    deleted = db.Column(db.Date, nullable=True)

    tokens = db.relationship(
        "DeviceToken",
        back_populates="device",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )
    logs = db.relationship("SystemLog", back_populates="device", passive_deletes=True)

    def __init__(self, display_name, description):
        self.display_name = display_name
        self.description = description


class DeviceToken(db.Model):
    __tablename__ = "device_tokens"

    token_id = db.Column(db.Integer, primary_key=True)
    device_id = db.Column(
        db.Integer,
        db.ForeignKey("device.device_id", ondelete="CASCADE"),
        nullable=False,
    )
    token_hash = db.Column(db.String(64), nullable=False)
    issued_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow)
    expires_at = db.Column(db.DateTime(timezone=True), nullable=False)
    # is_active = db.Column(db.Boolean, nullable=False, default=True)

    device = db.relationship("Device", back_populates="tokens")

    def __init__(self, token_hash, device_id, expires_at, is_active=True):
        self.token_hash = token_hash
        self.device_id = device_id
        self.expires_at = expires_at
        # self.is_active = is_active


class UserType(str, Enum):
    ADMIN = "admin"
    REGULAR = "regular"


class User(db.Model):
    __tablename__ = "users"

    user_id = db.Column(db.Integer, primary_key=True)
    password = db.Column(db.String(64), nullable=False)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow)
    is_active = db.Column(db.Boolean, nullable=False, default=False)
    user_type = db.Column(
        SAEnum(
            UserType,
            name="u_type",
            native_enum=True,
            values_callable=lambda e: [m.value for m in e],
            validate_string=True,
        ),
        nullable=False,
    )
    username = db.Column(db.String(150), nullable=False, unique=True)

    personal_info = db.relationship(
        "PersonalInformation", back_populates="user", cascade="all, delete-orphan"
    )
    tokens = db.relationship(
        "UserToken", back_populates="user", cascade="all, delete-orphan"
    )
    logs = db.relationship("SystemLog", back_populates="user", passive_deletes=True)

    def __init__(self, username, password, user_type, is_active=True):
        self.username = username
        self.password = password
        self.user_type = user_type
        self.is_active = is_active


class PersonalInformation(db.Model):
    __tablename__ = "personal_information"

    pinfo_id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.user_id", ondelete="CASCADE"))
    email = db.Column(db.String(255), nullable=False, unique=True)
    first_name = db.Column(db.String(255))
    last_name = db.Column(db.String(255))

    user: Mapped["User"] = relationship("User", back_populates="personal_info")

    def __init__(self, email, first_name, last_name):
        self.email = email
        self.first_name = first_name
        self.last_name = last_name


class SystemLog(db.Model):
    __tablename__ = "system_logs"

    log_id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.user_id", ondelete="SET NULL"))
    device_id = db.Column(
        db.Integer, db.ForeignKey("device.device_id", ondelete="SET NULL")
    )
    entity_type = db.Column(db.String(50), nullable=False)
    action = db.Column(db.String(50), nullable=False)
    description = db.Column(db.Text)
    logged_at = db.Column(db.DateTime(timezone=True), default=utcnow)
    user = db.relationship("User", back_populates="logs")
    device = db.relationship("Device", back_populates="logs")

    def __init__(
        self,
        user_id,
        entity_type,
        action,
        description,
        device_id: int | None = None,
    ):
        self.user_id = user_id
        self.description = description
        self.device_id = device_id
        self.entity_type = entity_type
        self.action = action


class UserToken(db.Model):
    __tablename__ = "user_tokens"

    u_token_id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.user_id", ondelete="CASCADE"))
    token_hash = db.Column(db.String(64), nullable=False)
    token_type = db.Column(db.Integer, nullable=False)
    expires_at = db.Column(db.DateTime(timezone=True), nullable=False)
    is_active = db.Column(db.Boolean, nullable=False, default=False)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow)
    pinfo_id = db.Column(db.Integer, nullable=True)

    user = db.relationship("User", back_populates="tokens")

    def __init__(self, token_hash, token_type, expires_at, pinfo_id, is_active=True):
        self.token_hash = token_hash
        self.token_type = token_type
        self.expires_at = expires_at
        self.is_active = is_active
        self.pinfo_id = pinfo_id


class DeviceSchema(ma.SQLAlchemySchema):
    class Meta:
        model = Device
        load_instance = True

    id = auto_field("device_id")
    displayName = auto_field("display_name")
    description = auto_field()
    createdAt = auto_field("created_at")
    publicId = auto_field("public_id")
    deleted = auto_field("deleted")


class Telemetry(db.Model):
    __tablename__ = "telemetry"
    id = db.Column(db.BigInteger, primary_key=True)
    device_id = db.Column(
        db.Integer, db.ForeignKey("device.device_id"), nullable=False
    )  # adjust table name if different
    ts = db.Column(db.DateTime(timezone=True), nullable=False, index=True)
    t = db.Column(db.Float)
    h = db.Column(db.Float)
    eco2 = db.Column(ARRAY(db.Integer))
    etvoc = db.Column(ARRAY(db.Integer))
    mq135_raw = db.Column(ARRAY(db.Float))  # length 4
    mq136_raw = db.Column(ARRAY(db.Float))  # length 4
    mq137_raw = db.Column(ARRAY(db.Float))  # length 4
    mq138_raw = db.Column(ARRAY(db.Float))  # length 4
    raw_json = db.Column(JSONB)
    created_at = db.Column(db.DateTime(timezone=True), server_default=func.now())

    __table_args__ = (db.UniqueConstraint("device_id", "ts", name="uq_device_ts"),)


class OnionSample(db.Model):
    __tablename__ = "onion_sample"
    onion_sample_id = db.Column(db.Integer, index=True, primary_key=True)
    tag_id = db.Column(db.Integer, index=True, nullable=True)
    mq135_auc = db.Column(db.Numeric(8, 4))
    mq136_auc = db.Column(db.Numeric(8, 4))
    mq137_auc = db.Column(db.Numeric(8, 4))
    mq138_auc = db.Column(db.Numeric(8, 4))
    sent_at = db.Column(db.DateTime(timezone=True))

    def __repr__(self):
        return f"<OnionSample id={self.onion_sample_id} tag={self.tag_id} sent_at={self.sent_at}>"

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)


class OnionData(db.Model):
    __tablename__ = "onion_data"

    onion_data_id = db.Column(db.Integer, primary_key=True)  # serial
    sample_id = db.Column(db.Integer, index=True)
    tag_id = db.Column(db.Integer, index=True, nullable=True)
    timestamp_ms = db.Column(db.BigInteger, nullable=False, index=True)
    mq135 = db.Column(db.Numeric(8, 4))
    mq136 = db.Column(db.Numeric(8, 4))
    mq137 = db.Column(db.Numeric(8, 4))
    mq138 = db.Column(db.Numeric(8, 4))
    sent_at = db.Column(db.DateTime(timezone=True))

    def __repr__(self):
        return f"<OnionData id={self.onion_data_id} sample={self.sample_id} ts_ms={self.timestamp_ms}>"

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)

    @property
    def timestamp(self) -> datetime.datetime:
        if self.timestamp_ms is None:
            return None
        return datetime.datetime.fromtimestamp(
            self.timestamp_ms / 1000.0, tz=datetime.timezone.utc
        )


class Tags(db.Model):
    __table__name = "tags"

    tag_id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(50), nullable=False)
    description = db.Column(db.String(255), nullable=True)
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow)

    def __init__(self, **kwargs) -> None:
        # lets SQLAlchemy handle dynamic kwargs; silences Pyright
        super().__init__(**kwargs)
