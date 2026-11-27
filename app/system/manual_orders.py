"""Operational order entry and persistent specimen label identities."""
from datetime import datetime
from html import escape
from uuid import uuid4

from sqlalchemy import Column, ForeignKey, Integer, String, Table, select, delete
from sqlalchemy.orm import Mapped, Session, mapped_column, relationship

from app.system.models import Base, Customer, Doctor, LabOrder, LabOrderItem, Test, User, engine


test_containers = Table('test_containers', Base.metadata,
    Column('test_id', ForeignKey('tests.id'), primary_key=True),
    Column('container_id', ForeignKey('containers.id'), primary_key=True))


class Container(Base):
    __tablename__ = 'containers'
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(), unique=True)


class OrderContainer(Base):
    __tablename__ = 'order_containers'
    id: Mapped[int] = mapped_column(primary_key=True)
    order_id: Mapped[int] = mapped_column(ForeignKey('lab_orders.id'))
    container_id: Mapped[int] = mapped_column(ForeignKey('containers.id'))
    specimen_id: Mapped[int] = mapped_column(ForeignKey('specimens.id'))
    barcode: Mapped[str] = mapped_column(String(32), unique=True)
    description: Mapped[str] = mapped_column(String())
    test_codes: Mapped[str] = mapped_column(String())
    created_by_id: Mapped[int] = mapped_column(ForeignKey('users.id'))


def ensure_schema(database_engine=engine):
    Base.metadata.create_all(database_engine, tables=[Container.__table__, test_containers, OrderContainer.__table__])


def save_test_containers(session, test_id, container_ids):
    """Replace collection requirements in the caller's transaction."""
    ids = set(container_ids)
    existing = set(session.scalars(select(Container.id).where(Container.id.in_(ids))))
    if existing != ids:
        raise ValueError('One or more selected containers no longer exist.')
    session.execute(delete(test_containers).where(test_containers.c.test_id == test_id))
    if ids:
        session.execute(test_containers.insert(), [
            {'test_id': test_id, 'container_id': container_id} for container_id in sorted(ids)])


def create_manual_order(customer_id, test_ids, priority, doctor_id, username, database_engine=engine):
    ensure_schema(database_engine)
    ids = set(test_ids)
    if not ids:
        raise ValueError('Select at least one test.')
    if priority not in ('routine', 'urgent'):
        raise ValueError('Choose routine or urgent priority.')
    with Session(database_engine) as session, session.begin():
        user = session.scalar(select(User).where(User.username == username, User.active.is_(True)))
        if user is None:
            raise ValueError('An active signed-in user is required.')
        if session.get(Customer, customer_id) is None:
            raise ValueError('Select a patient.')
        if doctor_id is not None and session.get(Doctor, doctor_id) is None:
            raise ValueError('Select a valid doctor.')
        tests = session.scalars(select(Test).where(Test.id.in_(ids), Test.active.is_(True))).all()
        if len(tests) != len(ids):
            raise ValueError('One or more selected tests are unavailable.')
        groups = {}
        for test in tests:
            containers = session.scalars(select(Container).join(test_containers).where(test_containers.c.test_id == test.id)).all()
            if not containers:
                raise ValueError(f'Configure container requirements for {test.code} before ordering.')
            for container in containers:
                key = container.id, test.specimens_id
                groups.setdefault(key, [container.name + ' / ' + test.specimens.label, []])[1].append(test.code)
        order = LabOrder(customer_id=customer_id, doctor_id=doctor_id,
                         priority=priority, order_datetime=datetime.now())
        order.order_items = [LabOrderItem(test_id=test.id) for test in tests]
        session.add(order)
        session.flush()
        for (container_id, specimen_id), (description, codes) in groups.items():
            session.add(OrderContainer(order_id=order.id, container_id=container_id,
                specimen_id=specimen_id, barcode=uuid4().hex[:12].upper(),
                description=description, test_codes=', '.join(sorted(codes)), created_by_id=user.id))
        return order.id


# Code 39 patterns: narrow/wide bars and spaces, including start/stop.
_PATTERNS = dict(zip('0123456789ABCDEF*', (
    'nnnwwnwnn', 'wnnwnnnnw', 'nnwwnnnnw', 'wnwwnnnnn', 'nnnwwnnnw',
    'wnnwwnnnn', 'nnwwwnnnn', 'nnnwnnwnw', 'wnnwnnwnn', 'nnwwnnwnn',
    'wnnnnwnnw', 'nnwnnwnnw', 'wnwnnwnnn', 'nnnnwwnnw', 'wnnnwwnnn',
    'nnwnwwnnn', 'nwnnwnwnn')))


def barcode_svg(value):
    x, bars = 10, []
    for character in '*' + value + '*':
        for index, width in enumerate(_PATTERNS[character]):
            size = 3 if width == 'w' else 1
            if index % 2 == 0:
                bars.append(f'<rect x="{x}" y="0" width="{size}" height="45"/>')
            x += size
        x += 1
    return f'<svg xmlns="http://www.w3.org/2000/svg" width="{x + 10}" height="45" viewBox="0 0 {x + 10} 45">' + ''.join(bars) + '</svg>'


def labels_html(order_ids, database_engine=engine):
    ensure_schema(database_engine)
    labels = []
    with Session(database_engine) as session:
        for order_id in order_ids:
            order = session.get(LabOrder, order_id)
            if order is None:
                raise ValueError(f'Order {order_id} was not found.')
            tubes = session.scalars(select(OrderContainer).where(OrderContainer.order_id == order_id).order_by(OrderContainer.id)).all()
            if not tubes:
                raise ValueError(f'Order {order_id} has no saved containers. Labels are available for manually created orders.')
            for tube in tubes:
                lines = [order.customer.fullname, f'HN: {order.customer.hn} · Order: {order.id}',
                         tube.description, tube.test_codes, str(order.order_datetime)]
                labels.append('<section>' + '<br>'.join(escape(line) for line in lines) + '<br>' + barcode_svg(tube.barcode) + '<br>' + tube.barcode + '</section>')
    return '''<!doctype html><html><meta charset="utf-8"><title>Specimen barcode labels</title>
<style>body{font:12px sans-serif}section{border:1px solid #aaa;padding:12px;margin:12px;break-inside:avoid;width:max-content}svg{display:block} @media print{button{display:none}section{border:none}}</style>
<button onclick="window.print()">Print labels</button>''' + ''.join(labels) + '</html>'
