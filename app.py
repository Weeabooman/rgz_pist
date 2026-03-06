from __future__ import annotations

import os
import secrets
import uuid
from datetime import date, datetime, timedelta
from functools import wraps

from flask import (
    Flask,
    abort,
    flash,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import CheckConstraint, Enum, and_
from werkzeug.security import check_password_hash, generate_password_hash


db = SQLAlchemy()


class Room(db.Model):
    __tablename__ = "rooms"

    id = db.Column(db.Integer, primary_key=True)
    number = db.Column(db.String(20), unique=True, nullable=False)
    room_type = db.Column(db.String(50), nullable=False)
    capacity = db.Column(db.Integer, nullable=False)
    price_per_night = db.Column(db.Integer, nullable=False)
    description = db.Column(db.Text, nullable=True)
    is_active = db.Column(db.Boolean, nullable=False, default=True)

    __table_args__ = (
        CheckConstraint("capacity >= 1", name="ck_room_capacity_positive"),
        CheckConstraint("price_per_night >= 0", name="ck_room_price_nonnegative"),
    )


BookingStatus = Enum(
    "pending",
    "approved",
    "denied",
    name="booking_status",
)


class Booking(db.Model):
    __tablename__ = "bookings"

    id = db.Column(db.Integer, primary_key=True)
    public_code = db.Column(db.String(16), unique=True, nullable=False, index=True)

    room_id = db.Column(db.Integer, db.ForeignKey("rooms.id"), nullable=False)
    room = db.relationship(Room, backref="bookings")

    check_in = db.Column(db.Date, nullable=False)
    check_out = db.Column(db.Date, nullable=False)

    full_name = db.Column(db.String(120), nullable=False)
    email = db.Column(db.String(200), nullable=False)
    phone = db.Column(db.String(50), nullable=True)

    status = db.Column(BookingStatus, nullable=False, default="pending", index=True)
    admin_note = db.Column(db.Text, nullable=True)

    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, index=True)
    updated_at = db.Column(
        db.DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow
    )

    __table_args__ = (
        CheckConstraint("check_out > check_in", name="ck_booking_dates_order"),
    )


class AdminUser(db.Model):
    __tablename__ = "admin_users"

    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(50), unique=True, nullable=False)
    password_hash = db.Column(db.String(255), nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)


def create_app() -> Flask:
    app = Flask(__name__)
    app.config["SQLALCHEMY_DATABASE_URI"] = _database_uri(app)
    app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
    app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY") or secrets.token_hex(32)

    db.init_app(app)

    with app.app_context():
        db.create_all()
        _seed_if_needed()

    @app.get("/")
    def rooms():
        check_in, check_out = _get_dates_from_request()
        available_rooms = _available_rooms(check_in, check_out)
        return render_template(
            "rooms.html",
            check_in=check_in,
            check_out=check_out,
            rooms=available_rooms,
        )

    @app.get("/book/<int:room_id>")
    def book_get(room_id: int):
        check_in, check_out = _get_dates_from_request()
        room = db.session.get(Room, room_id)
        if not room or not room.is_active:
            abort(404)
        if not _room_is_available(room_id, check_in, check_out):
            flash("Выбранные даты уже заняты для этого номера.", "error")
            return redirect(url_for("rooms", check_in=check_in, check_out=check_out))
        return render_template(
            "book.html", room=room, check_in=check_in, check_out=check_out
        )

    @app.post("/book/<int:room_id>")
    def book_post(room_id: int):
        check_in = _parse_date(request.form.get("check_in"))
        check_out = _parse_date(request.form.get("check_out"))
        if not check_in or not check_out or check_out <= check_in:
            flash("Некорректные даты заезда/выезда.", "error")
            return redirect(url_for("rooms"))

        room = db.session.get(Room, room_id)
        if not room or not room.is_active:
            abort(404)

        if not _room_is_available(room_id, check_in, check_out):
            flash("Выбранные даты уже заняты для этого номера.", "error")
            return redirect(url_for("rooms", check_in=check_in, check_out=check_out))

        full_name = (request.form.get("full_name") or "").strip()
        email = (request.form.get("email") or "").strip()
        phone = (request.form.get("phone") or "").strip()
        if not full_name or not email:
            flash("Заполните ФИО и email.", "error")
            return redirect(url_for("book_get", room_id=room_id, check_in=check_in, check_out=check_out))

        public_code = _new_public_code()
        booking = Booking(
            public_code=public_code,
            room_id=room_id,
            check_in=check_in,
            check_out=check_out,
            full_name=full_name,
            email=email,
            phone=phone or None,
            status="pending",
        )
        db.session.add(booking)
        db.session.commit()

        return render_template("booking_success.html", booking=booking, room=room)

    @app.get("/booking/<string:code>")
    def booking_by_code(code: str):
        booking = Booking.query.filter_by(public_code=code).first()
        if not booking:
            abort(404)
        return render_template("booking_view.html", booking=booking)

    @app.get("/my-bookings")
    def my_bookings_get():
        email = (request.args.get("email") or "").strip()
        bookings = []
        if email:
            bookings = (
                Booking.query.filter(Booking.email.ilike(email))
                .order_by(Booking.created_at.desc())
                .all()
            )
        return render_template("my_bookings.html", email=email, bookings=bookings)

    # ------------------- Admin -------------------
    @app.get("/admin/login")
    def admin_login_get():
        return render_template("admin_login.html")

    @app.post("/admin/login")
    def admin_login_post():
        username = (request.form.get("username") or "").strip()
        password = request.form.get("password") or ""

        user = AdminUser.query.filter_by(username=username).first()
        if not user or not check_password_hash(user.password_hash, password):
            flash("Неверный логин или пароль.", "error")
            return redirect(url_for("admin_login_get"))

        session["admin_user_id"] = user.id
        flash("Вход выполнен.", "success")
        return redirect(url_for("admin_dashboard"))

    @app.post("/admin/logout")
    def admin_logout():
        session.pop("admin_user_id", None)
        flash("Вы вышли из аккаунта.", "success")
        return redirect(url_for("rooms"))

    def admin_required(view):
        @wraps(view)
        def wrapper(*args, **kwargs):
            if not session.get("admin_user_id"):
                flash("Нужно войти как администратор.", "error")
                return redirect(url_for("admin_login_get"))
            return view(*args, **kwargs)

        return wrapper

    @app.get("/admin")
    @admin_required
    def admin_dashboard():
        status = (request.args.get("status") or "").strip()
        q = Booking.query
        if status in {"pending", "approved", "denied"}:
            q = q.filter(Booking.status == status)
        bookings = q.order_by(Booking.created_at.desc()).limit(200).all()
        rooms_all = Room.query.order_by(Room.number.asc()).all()
        return render_template(
            "admin_dashboard.html",
            bookings=bookings,
            status=status,
            rooms=rooms_all,
        )

    @app.post("/admin/booking/<int:booking_id>/approve")
    @admin_required
    def admin_approve(booking_id: int):
        booking = db.session.get(Booking, booking_id)
        if not booking:
            abort(404)
        booking.status = "approved"
        db.session.commit()
        flash("Бронь подтверждена.", "success")
        return redirect(url_for("admin_dashboard"))

    @app.post("/admin/booking/<int:booking_id>/deny")
    @admin_required
    def admin_deny(booking_id: int):
        booking = db.session.get(Booking, booking_id)
        if not booking:
            abort(404)
        booking.status = "denied"
        db.session.commit()
        flash("Бронь отклонена.", "success")
        return redirect(url_for("admin_dashboard"))

    @app.get("/admin/booking/<int:booking_id>/edit")
    @admin_required
    def admin_booking_edit_get(booking_id: int):
        booking = db.session.get(Booking, booking_id)
        if not booking:
            abort(404)
        rooms_all = Room.query.order_by(Room.number.asc()).all()
        return render_template(
            "admin_booking_edit.html", booking=booking, rooms=rooms_all
        )

    @app.post("/admin/booking/<int:booking_id>/edit")
    @admin_required
    def admin_booking_edit_post(booking_id: int):
        booking = db.session.get(Booking, booking_id)
        if not booking:
            abort(404)

        room_id = request.form.get("room_id", type=int)
        check_in = _parse_date(request.form.get("check_in"))
        check_out = _parse_date(request.form.get("check_out"))
        status = (request.form.get("status") or "").strip()
        full_name = (request.form.get("full_name") or "").strip()
        email = (request.form.get("email") or "").strip()
        phone = (request.form.get("phone") or "").strip()
        admin_note = (request.form.get("admin_note") or "").strip()

        if not room_id or not check_in or not check_out or check_out <= check_in:
            flash("Некорректные данные.", "error")
            return redirect(url_for("admin_booking_edit_get", booking_id=booking_id))

        if status not in {"pending", "approved", "denied"}:
            flash("Некорректный статус.", "error")
            return redirect(url_for("admin_booking_edit_get", booking_id=booking_id))

        if not full_name or not email:
            flash("ФИО и email обязательны.", "error")
            return redirect(url_for("admin_booking_edit_get", booking_id=booking_id))

        # Availability check (ignore current booking itself)
        if not _room_is_available(room_id, check_in, check_out, ignore_booking_id=booking.id):
            flash("Эти даты заняты для выбранного номера.", "error")
            return redirect(url_for("admin_booking_edit_get", booking_id=booking_id))

        booking.room_id = room_id
        booking.check_in = check_in
        booking.check_out = check_out
        booking.status = status
        booking.full_name = full_name
        booking.email = email
        booking.phone = phone or None
        booking.admin_note = admin_note or None
        db.session.commit()

        flash("Бронь обновлена.", "success")
        return redirect(url_for("admin_dashboard"))

    @app.post("/admin/room/add")
    @admin_required
    def admin_room_add():
        number = (request.form.get("number") or "").strip()
        room_type = (request.form.get("room_type") or "").strip()
        capacity = request.form.get("capacity", type=int)
        price_per_night = request.form.get("price_per_night", type=int)
        description = (request.form.get("description") or "").strip()
        if not number or not room_type or not capacity or price_per_night is None:
            flash("Заполните номер/тип/вместимость/цену.", "error")
            return redirect(url_for("admin_dashboard"))
        if capacity < 1 or price_per_night < 0:
            flash("Некорректные значения вместимости или цены.", "error")
            return redirect(url_for("admin_dashboard"))

        room = Room(
            number=number,
            room_type=room_type,
            capacity=capacity,
            price_per_night=price_per_night,
            description=description or None,
            is_active=True,
        )
        db.session.add(room)
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()
            flash("Не удалось добавить номер (возможно, номер уже существует).", "error")
            return redirect(url_for("admin_dashboard"))

        flash("Номер добавлен.", "success")
        return redirect(url_for("admin_dashboard"))

    @app.post("/admin/room/<int:room_id>/toggle")
    @admin_required
    def admin_room_toggle(room_id: int):
        room = db.session.get(Room, room_id)
        if not room:
            abort(404)
        room.is_active = not room.is_active
        db.session.commit()
        flash("Статус номера изменён.", "success")
        return redirect(url_for("admin_dashboard"))

    return app


def _database_uri(app: Flask) -> str:
    # Use instance folder for SQLite file
    instance_path = app.instance_path
    os.makedirs(instance_path, exist_ok=True)
    db_path = os.path.join(instance_path, "hotel.db")
    return "sqlite:///" + db_path.replace("\\", "/")


def _seed_if_needed() -> None:
    if Room.query.count() == 0:
        rooms = [
            Room(
                number="101",
                room_type="Стандарт",
                capacity=2,
                price_per_night=3500,
                description="Уютный номер на 1–2 гостей.",
            ),
            Room(
                number="102",
                room_type="Комфорт",
                capacity=3,
                price_per_night=4900,
                description="Больше пространства, подходит для семьи.",
            ),
            Room(
                number="201",
                room_type="Люкс",
                capacity=4,
                price_per_night=8500,
                description="Повышенный комфорт и лучшая комплектация.",
            ),
        ]
        db.session.add_all(rooms)

    if AdminUser.query.count() == 0:
        # Default credentials for first start; must be changed by editing DB or code for production
        user = AdminUser(
            username="admin",
            password_hash=generate_password_hash("admin123"),
        )
        db.session.add(user)

    db.session.commit()


def _parse_date(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError:
        return None


def _get_dates_from_request() -> tuple[date, date]:
    today = date.today()
    default_in = today + timedelta(days=1)
    default_out = today + timedelta(days=2)

    check_in = _parse_date(request.args.get("check_in")) or default_in
    check_out = _parse_date(request.args.get("check_out")) or default_out
    if check_out <= check_in:
        check_in, check_out = default_in, default_out
    return check_in, check_out


def _overlap_filter(check_in: date, check_out: date):
    # Overlap if: existing.check_in < new.check_out AND existing.check_out > new.check_in
    return and_(Booking.check_in < check_out, Booking.check_out > check_in)


def _room_is_available(
    room_id: int,
    check_in: date,
    check_out: date,
    ignore_booking_id: int | None = None,
) -> bool:
    q = Booking.query.filter(Booking.room_id == room_id)
    q = q.filter(Booking.status.in_(["pending", "approved"]))
    q = q.filter(_overlap_filter(check_in, check_out))
    if ignore_booking_id is not None:
        q = q.filter(Booking.id != ignore_booking_id)
    return q.count() == 0


def _available_rooms(check_in: date, check_out: date) -> list[Room]:
    rooms = Room.query.filter_by(is_active=True).order_by(Room.number.asc()).all()
    if not rooms:
        return []

    # Exclude rooms that have overlapping non-denied bookings.
    booked_room_ids = (
        db.session.query(Booking.room_id)
        .filter(Booking.status.in_(["pending", "approved"]))
        .filter(_overlap_filter(check_in, check_out))
        .distinct()
        .all()
    )
    booked_ids = {rid for (rid,) in booked_room_ids}
    return [r for r in rooms if r.id not in booked_ids]


def _new_public_code() -> str:
    # 12-16 chars, human-friendly, unique enough for small system
    code = uuid.uuid4().hex[:12].upper()
    while Booking.query.filter_by(public_code=code).first() is not None:
        code = uuid.uuid4().hex[:12].upper()
    return code


app = create_app()

if __name__ == "__main__":
    app.run(debug=True, host="127.0.0.1", port=int(os.environ.get("PORT", "5000")))
