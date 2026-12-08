from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from math import ceil
from uuid import UUID

from fastapi import HTTPException, status
from sqlalchemy import exists, func, insert, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.errors import ErrorCode
from app.enums import BookingStatus, SectionKind, SessionStatus
from app.enums import OrderStatus as OrmOrderStatus
from app.models.bookings import Booking
from app.models.cities import City as CityModel
from app.models.events import Event
from app.models.orders import Order
from app.models.price_zones import PriceZone
from app.models.seats import Seat
from app.models.sections import Section
from app.models.session_zone_prices import SessionZonePrice
from app.models.sessions import Session
from app.models.users import User
from app.models.venues import Venue as VenueModel
from app.schemas.cities import City as CitySchema
from app.schemas.orders import (
    MAX_TICKETS_PER_ORDER,
    BookedSeat,
    BookedSection,
    BookedZone,
    OrderDetail,
    OrderEventRef,
    OrderSessionRef,
    OrderVenueRef,
    StandingRequest,
)
from app.schemas.orders import OrderStatus as SchemaOrderStatus
from app.schemas.primitives import Pagination
from app.services.payment_gateway import PaymentGateway

_ACTIVE = [BookingStatus.HELD, BookingStatus.PAID]


@dataclass
class _Ticket:
    seat: Seat
    section: Section
    zone: PriceZone
    price: Decimal


def _invalid(field: str, message: str) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        detail={
            "code": ErrorCode.VALIDATION_ERROR,
            "message": "Ошибка валидации",
            "details": [{"field": field, "message": message}],
        },
    )


def _check_request(seat_ids: list[UUID], standing: list[StandingRequest]) -> None:
    """Сумма билетов и повторы — то, что не выразить в схеме запроса.

    Повтор места пропускать нельзя: место попало бы в заказ дважды.
    Отдаём VALIDATION_ERROR, а не SEAT_ALREADY_TAKEN: место свободно,
    ошибка в запросе. Так же с повтором стоячей зоны.
    """
    total = len(seat_ids) + sum(item.quantity for item in standing)
    if total < 1:
        raise _invalid("seat_ids", "Выберите хотя бы одно место")
    if total > MAX_TICKETS_PER_ORDER:
        raise _invalid(
            "seat_ids",
            f"За один раз можно выбрать не больше {MAX_TICKETS_PER_ORDER} билетов",
        )
    if len(set(seat_ids)) != len(seat_ids):
        raise _invalid("seat_ids", "Одно и то же место передано несколько раз")
    sections = [item.section_id for item in standing]
    if len(set(sections)) != len(sections):
        raise _invalid("standing", "Одна и та же зона передана несколько раз")


def _seat_title(section: Section, seat: Seat) -> str:
    return f"{section.name}, ряд {seat.row_label}, место {seat.seat_label}"


async def _seated_tickets(
    db: AsyncSession, layout_id: UUID, seat_ids: list[UUID]
) -> list[tuple[Seat, Section]]:
    if not seat_ids:
        return []
    rows = (
        await db.execute(
            select(Seat, Section)
            .join(Section, Section.id == Seat.section_id)
            .where(
                Seat.id.in_(seat_ids),
                Section.layout_id == layout_id,
                Section.kind == SectionKind.SEATED,
            )
            .order_by(Section.sort_order, Seat.unit_no)
        )
    ).all()
    if len(rows) != len(seat_ids):
        raise _invalid("seat_ids", "Такого места в зале этого сеанса нет")
    return [(seat, section) for seat, section in rows]


async def _standing_tickets(
    db: AsyncSession,
    session_id: UUID,
    layout_id: UUID,
    standing: list[StandingRequest],
) -> list[tuple[Seat, Section]]:
    """Свободные единицы стоячих зон.

    Единицы выбираются FOR UPDATE SKIP LOCKED: параллельный заказ в ту же
    зону не ждёт и не дерётся за те же строки, а берёт следующие свободные.
    Перепродажу всё равно исключает uq_bookings_active_seat (BR-01).
    """
    if not standing:
        return []
    sections = {
        section.id: section
        for section in (
            await db.execute(
                select(Section).where(
                    Section.id.in_([item.section_id for item in standing]),
                    Section.layout_id == layout_id,
                )
            )
        ).scalars()
    }

    taken = exists().where(
        Booking.seat_id == Seat.id,
        Booking.session_id == session_id,
        Booking.status.in_(_ACTIVE),
    )
    tickets: list[tuple[Seat, Section]] = []
    shortages = []
    for item in standing:
        section = sections.get(item.section_id)
        if section is None:
            raise _invalid("standing", "Такой зоны в зале этого сеанса нет")
        if section.kind != SectionKind.STANDING:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail={
                    "code": ErrorCode.SECTION_NOT_STANDING,
                    "message": f"«{section.name}» — сектор с местами, выберите места на схеме",
                },
            )
        free = (
            (
                await db.execute(
                    select(Seat)
                    .where(Seat.section_id == section.id, ~taken)
                    .order_by(Seat.unit_no)
                    .limit(item.quantity)
                    .with_for_update(skip_locked=True)
                )
            )
            .scalars()
            .all()
        )
        if len(free) < item.quantity:
            shortages.append(
                {
                    "section_id": str(section.id),
                    "available": len(free),
                    "message": f"В зоне «{section.name}» осталось {len(free)}",
                }
            )
            continue
        tickets.extend((seat, section) for seat in free)

    if shortages:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": ErrorCode.NOT_ENOUGH_CAPACITY,
                "message": "В стоячей зоне не хватает свободных мест",
                "details": shortages,
            },
        )
    return tickets


async def create_order(
    db: AsyncSession,
    session_id: UUID,
    seat_ids: list[UUID],
    standing: list[StandingRequest],
    user: User,
) -> OrderDetail:
    _check_request(seat_ids, standing)
    settings = get_settings()

    # FOR KEY SHARE не мешает параллельным заказам (их UPDATE seats_available
    # не трогает ключ), но не даёт админу сменить сеансу схему зала, пока
    # заказ на старые места не закоммичен (save_session_hall берёт FOR UPDATE).
    session = (
        await db.execute(
            select(Session)
            .where(Session.id == session_id)
            .with_for_update(key_share=True)
        )
    ).scalar_one_or_none()
    if session is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": ErrorCode.NOT_FOUND, "message": "Сеанс не найден"},
        )

    now = datetime.now(UTC)
    if session.status != SessionStatus.ACTIVE or session.starts_at <= now:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": ErrorCode.SESSION_NOT_ACTIVE,
                "message": "Сеанс недоступен для бронирования",
            },
        )

    picked = [
        *await _seated_tickets(db, session.layout_id, seat_ids),
        *await _standing_tickets(db, session_id, session.layout_id, standing),
    ]

    zones = {
        zone.id: (zone, price)
        for zone, price in await db.execute(
            select(PriceZone, SessionZonePrice.price)
            .join(SessionZonePrice, SessionZonePrice.price_zone_id == PriceZone.id)
            .where(SessionZonePrice.session_id == session_id)
        )
    }
    tickets = [
        _Ticket(seat, section, *zones[seat.price_zone_id]) for seat, section in picked
    ]

    # id нужны и после rollback, когда ORM-объекты уже истекли.
    ticket_ids = [t.seat.id for t in tickets]
    total_price = sum((t.price for t in tickets), Decimal(0))
    expires_at = now + timedelta(minutes=settings.booking_hold_minutes)

    order = Order(
        user_id=user.id,
        session_id=session_id,
        total_price=total_price,
        status=OrmOrderStatus.PENDING,
    )
    db.add(order)
    await db.flush()

    try:
        await db.execute(
            insert(Booking).values(
                [
                    {
                        "session_id": session_id,
                        "seat_id": t.seat.id,
                        "user_id": user.id,
                        "order_id": order.id,
                        "price": t.price,
                        "status": BookingStatus.HELD,
                        "expires_at": expires_at,
                    }
                    for t in tickets
                ]
            )
        )
        await db.execute(
            update(Session)
            .where(Session.id == session_id)
            .values(seats_available=Session.seats_available - len(tickets))
        )
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        orig = getattr(exc, "orig", None)
        cause = getattr(orig, "__cause__", orig)
        constraint = getattr(cause, "constraint_name", None)
        if constraint == "uq_bookings_active_seat":
            taken = (
                await db.execute(
                    select(Booking.seat_id, Seat, Section)
                    .join(Seat, Seat.id == Booking.seat_id)
                    .join(Section, Section.id == Seat.section_id)
                    .where(
                        Booking.session_id == session_id,
                        Booking.seat_id.in_(ticket_ids),
                        Booking.status.in_(_ACTIVE),
                    )
                )
            ).all()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "code": ErrorCode.SEAT_ALREADY_TAKEN,
                    "message": "Одно или несколько выбранных мест уже заняты",
                    "details": [
                        {
                            "seat_id": str(seat_id),
                            "message": f"{_seat_title(section, seat)} уже занято"
                            if seat.row_label is not None
                            else f"Билет в зону «{section.name}» уже продан",
                        }
                        for seat_id, seat, section in taken
                    ],
                },
            )
        raise

    await db.refresh(order)
    return await _build_order_detail(db, order)


async def _build_orders_detail(
    db: AsyncSession, orders: list[Order]
) -> list[OrderDetail]:
    """Собирает OrderDetail для списка заказов без N+1 запросов."""
    if not orders:
        return []

    order_ids = [o.id for o in orders]
    session_ids = list({o.session_id for o in orders})

    session_rows = (
        await db.execute(
            select(Session, VenueModel, CityModel, Event)
            .join(VenueModel, Session.venue_id == VenueModel.id)
            .join(CityModel, VenueModel.city_id == CityModel.id)
            .join(Event, Session.event_id == Event.id)
            .where(Session.id.in_(session_ids))
        )
    ).all()
    sessions_by_id = {
        sess.id: (sess, venue, city, event) for sess, venue, city, event in session_rows
    }

    booking_rows = (
        await db.execute(
            select(Booking, Seat, Section, PriceZone)
            .join(Seat, Seat.id == Booking.seat_id)
            .join(Section, Section.id == Seat.section_id)
            .join(PriceZone, PriceZone.id == Seat.price_zone_id)
            .where(Booking.order_id.in_(order_ids))
            .order_by(Section.sort_order, Seat.unit_no)
        )
    ).all()

    bookings_by_order: dict[UUID, list[tuple[Booking, Seat, Section, PriceZone]]] = {}
    for row in booking_rows:
        bookings_by_order.setdefault(row[0].order_id, []).append(row)

    result: list[OrderDetail] = []
    for order in orders:
        sess, venue, city, event = sessions_by_id[order.session_id]
        items = bookings_by_order.get(order.id, [])
        expires_at = (
            min(
                (b.expires_at for b, *_ in items if b.expires_at is not None),
                default=None,
            )
            if order.status in (OrmOrderStatus.PENDING, OrmOrderStatus.FAILED)
            else None
        )
        result.append(
            OrderDetail(
                id=order.id,
                session=OrderSessionRef(
                    id=sess.id,
                    event=OrderEventRef(
                        id=event.id,
                        title=event.title,
                        poster_url=event.poster_url,
                    ),
                    venue=OrderVenueRef(
                        name=venue.name,
                        address=venue.address,
                        city=CitySchema.model_validate(city),
                    ),
                    starts_at=sess.starts_at,
                    price=sess.base_price,
                ),
                seats=[
                    BookedSeat(
                        id=seat.id,
                        section=BookedSection(
                            id=section.id,
                            name=section.name,
                            kind=section.kind.lower(),
                        ),
                        row_label=seat.row_label,
                        seat_label=seat.seat_label,
                        price_zone=BookedZone(id=zone.id, name=zone.name),
                        price=booking.price,
                    )
                    for booking, seat, section, zone in items
                ],
                total_price=order.total_price,
                status=SchemaOrderStatus(order.status.lower()),
                expires_at=expires_at,
                created_at=order.created_at,
                updated_at=order.updated_at,
            )
        )
    return result


async def _build_order_detail(db: AsyncSession, order: Order) -> OrderDetail:
    return (await _build_orders_detail(db, [order]))[0]


async def list_orders(
    db: AsyncSession,
    user: User,
    *,
    order_status: SchemaOrderStatus | None = None,
    page: int = 1,
    per_page: int = 20,
) -> tuple[list[OrderDetail], Pagination]:
    """Возвращает заказы текущего пользователя с пагинацией (BR-07)."""
    filters = [Order.user_id == user.id]
    if order_status is not None:
        filters.append(Order.status == OrmOrderStatus(order_status.upper()))

    total = (
        await db.execute(select(func.count()).select_from(Order).where(*filters))
    ).scalar_one()
    orders = (
        (
            await db.execute(
                select(Order)
                .where(*filters)
                .order_by(Order.created_at.desc(), Order.id)
                .offset((page - 1) * per_page)
                .limit(per_page)
            )
        )
        .scalars()
        .all()
    )
    items = await _build_orders_detail(db, list(orders))
    pagination = Pagination(
        page=page,
        per_page=per_page,
        total=total,
        total_pages=ceil(total / per_page) if total else 0,
    )
    return items, pagination


async def _get_owned_order(
    db: AsyncSession, order_id: UUID, user: User, *, for_update: bool = False
) -> Order:
    stmt = select(Order).where(Order.id == order_id, Order.user_id == user.id)
    if for_update:
        stmt = stmt.with_for_update()
    order = (await db.execute(stmt)).scalar_one_or_none()
    if order is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": ErrorCode.NOT_FOUND, "message": "Заказ не найден"},
        )
    return order


async def get_order(db: AsyncSession, order_id: UUID, user: User) -> OrderDetail:
    """Возвращает детали заказа, если он принадлежит текущему пользователю."""
    order = await _get_owned_order(db, order_id, user)
    return await _build_order_detail(db, order)


async def _release_held_bookings(
    db: AsyncSession,
    order: Order,
    *,
    new_booking_status: BookingStatus,
) -> int:
    released = (
        (
            await db.execute(
                update(Booking)
                .where(
                    Booking.order_id == order.id,
                    Booking.status == BookingStatus.HELD,
                )
                .values(status=new_booking_status, expires_at=None)
                .returning(Booking.id)
            )
        )
        .scalars()
        .all()
    )
    if released:
        await db.execute(
            update(Session)
            .where(Session.id == order.session_id)
            .values(
                seats_available=func.least(
                    Session.seats_available + len(released),
                    Session.seats_total,
                )
            )
        )
    return len(released)


async def cancel_order(db: AsyncSession, order_id: UUID, user: User) -> OrderDetail:
    """Отменяет неоплаченный заказ до начала сеанса и освобождает места (US-17)."""
    order = await _get_owned_order(db, order_id, user, for_update=True)
    if order.status in (OrmOrderStatus.PAID, OrmOrderStatus.CANCELLED):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": ErrorCode.ORDER_NOT_CANCELLABLE,
                "message": "Этот заказ нельзя отменить",
            },
        )

    starts_at = (
        await db.execute(
            select(Session.starts_at).where(Session.id == order.session_id)
        )
    ).scalar_one()
    if starts_at <= datetime.now(UTC):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": ErrorCode.SESSION_ALREADY_STARTED,
                "message": "Нельзя отменить заказ после начала сеанса",
            },
        )

    order.status = OrmOrderStatus.CANCELLED
    await _release_held_bookings(db, order, new_booking_status=BookingStatus.CANCELLED)
    await db.commit()
    await db.refresh(order)
    return await _build_order_detail(db, order)


async def pay_order(
    db: AsyncSession,
    order_id: UUID,
    user: User,
    gateway: PaymentGateway,
    *,
    method: str = "card",
) -> OrderDetail:
    """Проводит оплату заказа через шлюз (US-14, US-16, BR-02, BR-05)."""
    order = await _get_owned_order(db, order_id, user, for_update=True)

    if order.status == OrmOrderStatus.PAID:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": ErrorCode.ORDER_ALREADY_PAID,
                "message": "Заказ уже оплачен",
            },
        )
    if order.status == OrmOrderStatus.CANCELLED:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": ErrorCode.ORDER_NOT_CANCELLABLE,
                "message": "Нельзя оплатить отменённый заказ",
            },
        )

    now = datetime.now(UTC)
    bookings = (
        (
            await db.execute(
                select(Booking).where(Booking.order_id == order.id).with_for_update()
            )
        )
        .scalars()
        .all()
    )
    held = [b for b in bookings if b.status == BookingStatus.HELD]
    if not held or any(b.expires_at is None or b.expires_at <= now for b in held):
        order.status = OrmOrderStatus.CANCELLED
        await _release_held_bookings(
            db, order, new_booking_status=BookingStatus.EXPIRED
        )
        await db.commit()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": ErrorCode.BOOKING_EXPIRED,
                "message": "Срок удержания мест истёк. Выберите места заново",
            },
        )

    result = await gateway.charge(
        order_id=order.id, amount=order.total_price, method=method
    )
    if not result.succeeded:
        # US-16: бронь остаётся в статусе HELD до истечения expires_at.
        order.status = OrmOrderStatus.FAILED
        await db.commit()
        if result.timed_out:
            raise HTTPException(
                status_code=status.HTTP_504_GATEWAY_TIMEOUT,
                detail={
                    "code": ErrorCode.GATEWAY_TIMEOUT,
                    "message": result.reason or "Платёжный шлюз не ответил вовремя",
                },
            )
        raise HTTPException(
            status_code=status.HTTP_402_PAYMENT_REQUIRED,
            detail={
                "code": ErrorCode.PAYMENT_FAILED,
                "message": result.reason or "Платёж отклонён шлюзом",
            },
        )

    order.status = OrmOrderStatus.PAID
    order.paid_at = now
    await db.execute(
        update(Booking)
        .where(Booking.order_id == order.id, Booking.status == BookingStatus.HELD)
        .values(status=BookingStatus.PAID, expires_at=None)
    )
    await db.commit()
    await db.refresh(order)
    return await _build_order_detail(db, order)
