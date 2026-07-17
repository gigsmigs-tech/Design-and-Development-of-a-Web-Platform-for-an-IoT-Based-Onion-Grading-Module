import hashlib
import secrets
import logging
import datetime as dt
from flask import request, jsonify
from sqlalchemy.orm import joinedload
from werkzeug.exceptions import BadRequest
from sqlalchemy.exc import IntegrityError
from ..extensions import db, mail
from ..models import (
    PersonalInformation,
    SystemLog,
    UserToken,
    User,
    Device,
)
from . import bp
from flask import Flask
from flask_mail import Message
from sqlalchemy import select, and_, desc, func


app = Flask(__name__)


def parse_iso8601(value, field):
    try:
        return dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except Exception:
        raise BadRequest(description=f"Invalid datetime for {field}; use ISO 8601")


@bp.get("accounts/view")
def view_accounts():
    try:
        results = (
            PersonalInformation.query.join(PersonalInformation.user)  # or .join(User)
            .filter(User.user_type != "admin")
            .options(
                joinedload(PersonalInformation.user).load_only(
                    User.user_id, User.username, User.user_type
                )
            )
            .all()
        )
        # results = PersonalInformation.query.options(
        #     joinedload(PersonalInformation.user).load_only(
        #         User.user_id, User.username, User.user_type
        #     )
        # ).all()
    except Exception:
        db.session.rollback()
        logging.exception("Accounts View Failed")

        try:
            db.session.add(
                SystemLog(
                    user_id=None,
                    entity_type="admin",
                    action="accounts.view",
                    description="server_error",
                )
            )
            db.session.commit()
        except Exception:
            db.session.rollback()

        return jsonify(error={"type": "server_error", "message": "Internal error"}), 500

    payload = [
        {
            "pinfo_id": r.pinfo_id,
            "email": r.email,
            "first_name": r.first_name,
            "last_name": r.last_name,
            "user": (
                {
                    "user_id": r.user.user_id,
                    "username": r.user.username,
                    "user_type": r.user.user_type,
                    "is_active": r.user.is_active,
                }
                if r.user
                else None
            ),
        }
        for r in results
    ]

    return (
        jsonify(payload),
        200,
    )


@bp.post("/accounts/login")
def login():
    data = request.get_json(silent=True) or {}
    required = ["email", "password"]
    missing = [k for k in required if data.get(k) is None]
    if missing:
        raise BadRequest(description="Missing required fields: " + ", ".join(missing))

    try:
        pi = (
            db.session.query(PersonalInformation)
            .filter_by(email=data["email"])
            .one_or_none()
        )

        if not pi:
            # unknown user
            try:
                db.session.add(
                    SystemLog(
                        user_id=None,
                        entity_type="auth",
                        action="Account Login",
                        description=f"Login failed (email not found): {data.get('email')}",
                    )
                )
                db.session.commit()
            except Exception:
                db.session.rollback()
            return jsonify({"status": "failed", "reason": "Incorrect Credentials"}), 401

        user = db.session.query(User).filter_by(user_id=pi.user_id).one_or_none()

        if not user:
            try:
                db.session.add(
                    SystemLog(
                        user_id=None,
                        entity_type="auth",
                        action="accounts_login",
                        description=f"Login failed (user missing for email): {data.get('email')}",
                    )
                )
                db.session.commit()
            except Exception:
                db.session.rollback()
            return jsonify({"status": "failed", "reason": "Incorrect Credentials"}), 401

        # ensure PI is linked
        db.session.add(user)
        pi.user_id = user.user_id

        # check password
        password_hash = hashlib.sha256((data["password"].strip()).encode()).hexdigest()
        if user.password != password_hash:
            try:
                db.session.add(
                    SystemLog(
                        user_id=user.user_id,
                        entity_type=("admin" if user.user_type == "admin" else "user"),
                        action="accounts_login",
                        description="Login failed (bad password)",
                    )
                )
                db.session.commit()
            except Exception:
                db.session.rollback()
            return jsonify({"status": "failed", "reason": "Incorrect Credentials"}), 401

        if not user.is_active:
            return jsonify({"status": "failed", "reason": "Account Enabled"}), 401

        # success
        role = "admin" if user.user_type == "admin" else "user"
        db.session.add(
            SystemLog(
                user_id=user.user_id,
                entity_type=role,
                action="accounts_login",
                description=f"Login(username): {user.username}, with ID: {user.user_id}",
            )
        )
        db.session.commit()

        user_info = {
            "id": user.user_id,
            "username": user.username,
            "userType": user.user_type,  # "admin" or "regular"
        }

        return jsonify({"status": "success", "user": user_info}), 201

    except IntegrityError:
        raise
    except Exception:
        db.session.rollback()
        logging.exception("User Login Failed")
        try:
            db.session.add(
                SystemLog(
                    user_id=None,
                    entity_type="auth",
                    action="accounts_login",
                    description="server_error",
                )
            )
            db.session.commit()
        except Exception:
            db.session.rollback()
        return jsonify(error={"type": "server_error", "message": "Internal error"}), 500


@bp.post("/accounts/register_with_token")
def verify_registration_token():
    data = request.get_json(silent=True) or {}
    required = ["token", "username", "password"]

    missing = [k for k in required if data.get(k) is None]

    if missing:
        raise BadRequest(description="Missing required fields: " + ", ".join(missing))

    token_hash = hashlib.sha256((data["token"].strip()).encode()).hexdigest()
    password_hash = hashlib.sha256((data["password"].strip()).encode()).hexdigest()
    now = dt.datetime.now(tz=dt.timezone.utc)

    try:
        ut = (
            db.session.query(UserToken)
            .filter_by(token_hash=token_hash, token_type=0, is_active=True)
            .filter(
                UserToken.expires_at > now,
            )
            .one_or_none()
        )

        if not ut:
            try:
                db.session.add(
                    SystemLog(
                        user_id=None,
                        entity_type="guest",
                        action="regiser_with_token",
                        description="invalid_or_expired token",
                    )
                )
                db.session.commit()
            except Exception:
                db.session.rollback()
            return jsonify({"valid": False, "reason": "invalid_or_expired"}), 400

        pi = (
            db.session.query(PersonalInformation)
            .filter_by(pinfo_id=ut.pinfo_id)
            .one_or_none()
        )
        user = User(
            username=data["username"], password=password_hash, user_type="regular"
        )

        if not pi:
            try:
                db.session.add(
                    SystemLog(
                        user_id=None,
                        entity_type="guest",
                        action="regiser_with_token",
                        description="token linked to missing personal_info",
                    )
                )
                db.session.commit()
            except Exception:
                db.session.rollback()
            print("Not PI")
            return jsonify({"valid": False, "reason": "invalid_or_expired"}), 400
        if not user:
            try:
                db.session.add(
                    SystemLog(
                        user_id=None,
                        entity_type="guest",
                        action="regiser_with_token",
                        description="user object creation failed",
                    )
                )
                db.session.commit()
            except Exception:
                db.session.rollback()
            print("Not User")
            return jsonify({"valid": False, "reason": "invalid_or_expired"}), 400

        db.session.add(user)
        db.session.flush()

        pi.user = user

        ut.is_active = False

        log = SystemLog(
            user_id=user.user_id,
            entity_type="guest",
            action="regiser_with_token",
            description="Registered(username): "
            + user.username
            + ", with ID: "
            + str(user.user_id),
        )

        db.session.add(log)
        db.session.commit()

    except IntegrityError:
        raise
    except Exception:
        try:
            db.session.add(
                SystemLog(
                    user_id=None,
                    entity_type=1,
                    action="regiser_with_token",
                    description="server_error",
                )
            )
            db.session.commit()
        except Exception:
            db.session.rollback()
        db.session.rollback()
        logging.exception("User Registration Failed")
        return jsonify(error={"type": "server_error", "message": "Internal error"}), 500

    return (
        jsonify({"status": "success"}),
        201,
    )


@bp.post("/accounts/register_pi")
def register_pi():
    data = request.get_json(silent=True) or {}
    required = ["email", "firstName", "lastName", "userId"]
    missing = [k for k in required if data.get(k) is None]

    if missing:
        raise BadRequest(description="Missing required fields: " + ", ".join(missing))

    api_key_plain = secrets.token_urlsafe(32)
    api_key_hash = hashlib.sha256(api_key_plain.encode()).hexdigest()

    expires_at = dt.datetime.now(tz=dt.timezone.utc) + dt.timedelta(days=7)

    exists = db.session.scalar(
        select(PersonalInformation).where(PersonalInformation.email == data["email"])
    )

    user_type = db.session.execute(
        select(User.user_type).where(User.user_id == data["userId"])
    ).scalar_one()

    print("Exists: ")
    print(exists)

    if exists:
        try:
            db.session.add(
                SystemLog(
                    user_id=data.get("userId"),
                    entity_type=user_type,
                    action="Setup Account",
                    description=f"Failed (Email exists): {data['email']}",
                )
            )
            db.session.commit()
        except Exception:
            db.session.rollback()
        return (
            jsonify(
                error={"type": "server_error", "message": "Email exists in the system!"}
            ),
            500,
        )

    pi = PersonalInformation(
        email=data["email"],
        first_name=data["firstName"],
        last_name=data["lastName"],
    )

    try:
        db.session.add(pi)
        db.session.flush()

        token = UserToken(
            token_hash=api_key_hash,
            token_type=0,
            expires_at=expires_at,
            pinfo_id=pi.pinfo_id,
        )

        log = SystemLog(
            user_id=data["userId"],
            entity_type=user_type,
            action="Setup Account",
            description="Registered: " + pi.email + ", with id: " + str(pi.pinfo_id),
        )

        msg = Message(
            subject="Your Onyun Registration Token",
            recipients=[pi.email],
            body=(
                f"Hello {pi.first_name},\n\n"
                "Welcome to Onyun! 🎉\n\n"
                "Here is your registration token:\n\n"
                f"{api_key_plain}\n\n"
                "This token will expire on "
                f"{expires_at.strftime('%Y-%m-%d %H:%M:%S %Z')}.\n\n"
                "Please use this token to complete your account registration process.\n\n"
                "If you did not request this registration, please ignore this email.\n\n"
                "Best regards,\n"
                "The Onyun Team"
            ),
        )

        mail.send(msg)

        db.session.add(log)
        db.session.add(token)
        db.session.commit()

    except IntegrityError:
        raise
    except Exception:
        db.session.rollback()
        try:
            db.session.add(
                SystemLog(
                    user_id=data.get("userId"),
                    entity_type=user_type,
                    action="accounts.register_personal_information",
                    description="server_error",
                )
            )
            db.session.commit()
        except Exception:
            db.session.rollback()
        logging.exception("Account Registration Failed")
        return jsonify(error={"type": "server_error", "message": "Internal error"}), 500

    return (
        jsonify({"status": "success"}),
        201,
    )


@bp.delete("/logs/delete")
def delete_logs():
    try:
        payload = request.get_json(silent=True) or {}
        retention_raw = request.args.get("retention") or payload.get("retention")
        user_id_raw = request.args.get("userId") or payload.get("userId")

        now = dt.datetime.now(dt.timezone.utc)

        def _aware(ts: dt.datetime | None):
            if not ts:
                return None
            return ts if ts.tzinfo else ts.replace(tzinfo=dt.timezone.utc)

        if retention_raw == "max":
            oldest_ts = db.session.query(func.min(SystemLog.logged_at)).scalar()
            oldest_ts = _aware(oldest_ts)
            if oldest_ts is None:
                return jsonify({"deleted": 0, "retentionDays": 0, "cutoff": None}), 200
            retention_days = max(0, (now - oldest_ts).days)
        else:
            try:
                retention_days = int(retention_raw or 0)
            except Exception:
                return (
                    jsonify(
                        error={
                            "type": "bad_request",
                            "message": "retention must be an integer or 'max'",
                        }
                    ),
                    400,
                )

        retention_days = max(0, min(retention_days, 3650))

        cutoff = now - dt.timedelta(days=retention_days)

        deleted = (
            db.session.query(SystemLog)
            .filter(SystemLog.logged_at < cutoff)
            .delete(synchronize_session=False)
        )

        try:
            db.session.add(
                SystemLog(
                    user_id=int(user_id_raw) if user_id_raw is not None else None,
                    entity_type="admin",
                    action="admin.logs.delete",
                    description=f"retention_days={retention_days}; cutoff={cutoff.isoformat()}; deleted={deleted}",
                )
            )
        except Exception:
            pass

        db.session.commit()

        return (
            jsonify(
                {
                    "deleted": deleted,
                    "retentionDays": retention_days,
                    "cutoff": cutoff.isoformat(),
                }
            ),
            200,
        )

    except Exception:
        db.session.rollback()
        logging.exception("Admin Logs Delete Failed")
        return (
            jsonify(error={"type": "server_error", "message": "Internal error"}),
            500,
        )


@bp.get("/admin/logs")
def admin_view_logs():
    try:
        dt_from = request.args.get("from")
        dt_to = request.args.get("to")
        user_id = request.args.get("userId")
        device_id = request.args.get("deviceId")
        action = request.args.get("action")
        entity_type = request.args.get("entityType")
        q = request.args.get("q")

        def _to_list(s: str | None):
            if not s:
                return None
            parts = [x.strip() for x in s.split(",")]
            return [p for p in parts if p]

        actions = _to_list(action)
        entity_types = _to_list(entity_type)

        qry = (
            db.session.query(
                SystemLog.log_id.label("log_id"),
                SystemLog.logged_at.label("logged_at"),
                SystemLog.user_id.label("user_id"),
                User.username.label("username"),
                SystemLog.device_id.label("device_id"),
                Device.display_name.label("device_name"),
                SystemLog.entity_type.label("entity_type"),
                SystemLog.action.label("action"),
                SystemLog.description.label("description"),
            )
            .outerjoin(User, User.user_id == SystemLog.user_id)
            .outerjoin(Device, Device.device_id == SystemLog.device_id)
        )

        filters = []

        if dt_from:
            ts_from = parse_iso8601(dt_from, "from")
            filters.append(SystemLog.logged_at >= ts_from)
        if dt_to:
            ts_to = parse_iso8601(dt_to, "to")
            filters.append(SystemLog.logged_at <= ts_to)

        if user_id:
            try:
                filters.append(SystemLog.user_id == int(user_id))
            except Exception:
                pass

        if device_id:
            try:
                filters.append(SystemLog.device_id == int(device_id))
            except Exception:
                pass

        if actions:
            filters.append(SystemLog.action.in_(actions))

        if entity_types:
            # entity_type is a String column; support both numbers and text
            filters.append(SystemLog.entity_type.in_(entity_types))

        if q:
            filters.append(SystemLog.description.ilike(f"%{q}%"))

        if filters:
            qry = qry.filter(and_(*filters))

        # total count (for pagination UI)
        total = db.session.query(func.count(SystemLog.log_id))
        if filters:
            total = total.filter(and_(*filters))
        total = total.scalar() or 0

        # fetch page
        rows = qry.order_by(desc(SystemLog.logged_at)).all()

        items = []
        for r in rows:
            logged_at_iso = (
                r.logged_at.isoformat()
                if r.logged_at and r.logged_at.tzinfo
                else (
                    # normalize naive to UTC ISO if needed
                    dt.datetime.fromtimestamp(
                        r.logged_at.timestamp(), tz=dt.timezone.utc
                    ).isoformat()
                    if r.logged_at
                    else None
                )
            )
            items.append(
                {
                    "logId": r.log_id,
                    "loggedAt": logged_at_iso,
                    "userId": r.user_id,
                    "username": r.username,
                    "deviceId": r.device_id,
                    "deviceName": r.device_name,
                    "entityType": r.entity_type,
                    "action": r.action,
                    "description": r.description,
                }
            )

        return jsonify({"total": total, "items": items}), 200

    except Exception:
        # main failure handling
        db.session.rollback()
        logging.exception("Admin Logs View Failed")
        try:
            db.session.add(
                SystemLog(
                    user_id=None,
                    entity_type="admin",
                    action="admin.logs.view",
                    description="server_error",
                )
            )
            db.session.commit()
        except Exception:
            db.session.rollback()
        return (
            jsonify(error={"type": "server_error", "message": "Internal error"}),
            500,
        )


@bp.post("/accounts/disable")
def disable_account():
    data = request.get_json(silent=True) or {}
    required = ["accountId", "userId"]

    missing = [k for k in required if data.get(k) is None]

    if missing:
        raise BadRequest(description="Missing required fields: " + ", ".join(missing))

    try:

        user = db.session.query(User).filter_by(user_id=data["accountId"]).one_or_none()

        if not user:
            return jsonify({"valid": False, "reason": "Not Registered"}), 400

        user.is_active = False

        db.session.add(user)
        db.session.flush()
        db.session.commit()
    except IntegrityError:
        raise
    except Exception:
        try:
            db.session.add(
                SystemLog(
                    user_id=None,
                    entity_type=1,
                    action="Change Acc Status",
                    description="server_error",
                )
            )
            db.session.commit()
        except Exception:
            db.session.rollback()
        db.session.rollback()
        logging.exception("Disabling Account Failed")
        return jsonify(error={"type": "server_error", "message": "Internal error"}), 500

    return (
        jsonify({"status": "success"}),
        201,
    )


@bp.post("/accounts/enable")
def enable_account():
    data = request.get_json(silent=True) or {}
    required = ["accountId", "userId"]

    missing = [k for k in required if data.get(k) is None]

    if missing:
        raise BadRequest(description="Missing required fields: " + ", ".join(missing))

    try:

        user = db.session.query(User).filter_by(user_id=data["accountId"]).one_or_none()

        if not user:
            return jsonify({"valid": False, "reason": "Not Registered"}), 400

        user.is_active = True

        db.session.add(user)
        db.session.flush()
        db.session.commit()
    except IntegrityError:
        raise
    except Exception:
        try:
            db.session.add(
                SystemLog(
                    user_id=None,
                    entity_type=1,
                    action="Change Acc Status",
                    description="server_error",
                )
            )
            db.session.commit()
        except Exception:
            db.session.rollback()
        db.session.rollback()
        logging.exception("Enabling Account Failed")
        return jsonify(error={"type": "server_error", "message": "Internal error"}), 500

    return (
        jsonify({"status": "success"}),
        201,
    )


@bp.post("/accounts/forgotPassword")
def forgot_password():
    data = request.get_json(silent=True) or {}
    required = ["email"]

    missing = [k for k in required if data.get(k) is None]

    if missing:
        raise BadRequest(description="Missing required fields: " + ", ".join(missing))

    try:
        user = (
            db.session.query(User)
            .join(PersonalInformation)
            .filter(PersonalInformation.email == data["email"])
            .one_or_none()
        )

        if not user:
            return jsonify({"valid": False, "reason": "Invalid Email"}), 201

        user.is_active = True

        db.session.add(user)
        db.session.flush()
        db.session.commit()
    except IntegrityError:
        raise
    except Exception:
        try:
            db.session.add(
                SystemLog(
                    user_id=None,
                    entity_type=1,
                    action="Change Acc Status",
                    description="server_error",
                )
            )
            db.session.commit()
        except Exception:
            db.session.rollback()
        db.session.rollback()
        logging.exception("Enabling Account Failed")
        return jsonify(error={"type": "server_error", "message": "Internal error"}), 500

    return (
        jsonify({"status": "success"}),
        201,
    )
