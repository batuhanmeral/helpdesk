from django.db import transaction
from django.views.generic import DeleteView


class AuditedDeleteView(DeleteView):
    # Only POST goes through form_valid(), where each view writes its audit entry.
    http_method_names = ['get', 'head', 'post', 'options']

    @transaction.atomic
    def post(self, request, *args, **kwargs):
        return super().post(request, *args, **kwargs)
