import unittest
from datetime import date
from sqlalchemy import create_engine, select, func
from sqlalchemy.orm import Session
from app.system.models import Base, Customer, User, Test, TestMethod, Specimens, LabOrder, LabOrderItem
from app.system.manual_orders import Container, OrderContainer, test_containers, create_manual_order, labels_html, ensure_schema, save_test_containers


class ManualOrderTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine('sqlite://')
        Base.metadata.create_all(self.engine)
        with self.engine.begin() as c:
            c.execute(User.__table__.insert(), dict(id=1, username='operator', hashed_password='x', firstname='A', lastname='B', active=True))
            c.execute(Customer.__table__.insert(), dict(id=1, hn='HN1', firstname='<Patient>', lastname='One', gender='female', dob=date(2000, 1, 1), address=''))
            c.execute(Specimens.__table__.insert(), dict(id=1, label='Serum'))
            c.execute(TestMethod.__table__.insert(), dict(id=1, method='Method'))
            for i in (1, 2):
                c.execute(Test.__table__.insert(), dict(id=i, code=f'T{i}', label=f'Test {i}', tmlt_name='', loinc_no=str(i), scale='Quantitative', unit='x', order_type='single', specimens_id=1, method_id=1, active=True))
            c.execute(Container.__table__.insert(), [dict(id=1, name='Serum tube'), dict(id=2, name='Separate container')])
            c.execute(test_containers.insert(), [dict(test_id=i, container_id=1) for i in (1, 2)])

    def tearDown(self):
        self.engine.dispose()

    def create(self, ids=(1, 2)):
        return create_manual_order(1, ids, 'routine', None, 'operator', self.engine)

    def test_shared_container_and_stable_reprint(self):
        order_id = self.create()
        with Session(self.engine) as s:
            self.assertEqual(s.scalar(select(func.count()).select_from(OrderContainer)), 1)
            self.assertEqual(s.scalar(select(func.count()).select_from(LabOrderItem)), 2)
            self.assertIsNone(s.get(LabOrder, order_id).received_at)
        first = labels_html([order_id], self.engine)
        self.assertEqual(first, labels_html([order_id], self.engine))
        self.assertIn('&lt;Patient&gt;', first)
        self.assertIn('<svg', first)

    def test_multiple_required_containers_and_distinct_orders(self):
        with self.engine.begin() as c:
            c.execute(test_containers.insert(), dict(test_id=1, container_id=2))
        self.create()
        self.create()
        with Session(self.engine) as s:
            tubes = s.scalars(select(OrderContainer)).all()
            self.assertEqual(len(tubes), 4)
            self.assertEqual(len({t.barcode for t in tubes}), 4)

    def test_missing_requirement_rolls_back(self):
        with self.engine.begin() as c:
            c.execute(test_containers.delete().where(test_containers.c.test_id == 2))
        with self.assertRaisesRegex(ValueError, 'T2'):
            self.create()
        with Session(self.engine) as s:
            self.assertEqual(s.scalar(select(func.count()).select_from(LabOrder)), 0)

    def test_invalid_selection_and_user(self):
        for ids in ([], [999]):
            with self.assertRaises(ValueError):
                self.create(ids)
        with self.assertRaisesRegex(ValueError, 'signed-in'):
            create_manual_order(1, [1], 'routine', None, 'unknown', self.engine)

    def test_schema_creation_is_additive_and_repeatable(self):
        ensure_schema(self.engine)
        ensure_schema(self.engine)
        self.create()

    def test_changed_test_requirements_apply_to_new_orders_only(self):
        original = self.create([1])
        with Session(self.engine) as session, session.begin():
            save_test_containers(session, 1, [1, 2])
        updated = self.create([1])
        with Session(self.engine) as session:
            old = session.scalars(select(OrderContainer).where(OrderContainer.order_id == original)).all()
            new = session.scalars(select(OrderContainer).where(OrderContainer.order_id == updated)).all()
            self.assertEqual([tube.container_id for tube in old], [1])
            self.assertEqual({tube.container_id for tube in new}, {1, 2})
        with Session(self.engine) as session, session.begin():
            save_test_containers(session, 1, [])
        with self.assertRaisesRegex(ValueError, 'T1'):
            self.create([1])

    def test_test_details_and_requirements_roll_back_together(self):
        with self.assertRaisesRegex(ValueError, 'no longer exist'):
            with Session(self.engine) as session, session.begin():
                test = session.get(Test, 1)
                data = test.to_dict()
                data['label'] = 'Changed label'
                test.update_from_dict(data, session, commit=False)
                save_test_containers(session, 1, [999])
        with Session(self.engine) as session:
            self.assertEqual(session.get(Test, 1).label, 'Test 1')
            self.assertEqual(list(session.scalars(select(test_containers.c.container_id).where(
                test_containers.c.test_id == 1))), [1])
