from departments.models import Department
from identity.models import User
from tickets.models import Ticket


class TicketFactoryMixin:

    @classmethod
    def create_department(cls, name='BT', **kwargs):
        return Department.objects.create(name=name, **kwargs)

    @classmethod
    def create_user(cls, username, role, department=None):
        return User.objects.create_user(
            username=username, password='x', role=role, department=department,
        )

    @classmethod
    def create_ticket(cls, sender, department=None, **kwargs):
        return Ticket.objects.create(
            subject='Test bileti', message='Açıklama',
            sender=sender, department=department, **kwargs
        )
