from django.db import transaction
from rest_framework import serializers
from rest_framework.exceptions import NotFound
from rest_framework.response import Response

from apps.accounts.access_policy import PermissionCode
from apps.accounts.serializers import StrictSerializer
from apps.core.domain import DomainAPIView, ranch_today, require_access
from apps.ranches.services import lock_ranch

from .weaning_config import weaning_alerts
from .weaning_config_models import WeaningAlertAcknowledgement


def recognition_data(alert, recognition):
    return {**alert, 'acknowledged_at': recognition.acknowledged_at.isoformat(),
            'silenciado': recognition.silenced}


def pending_weaning_alerts(actor, ranch, cut, animal_id):
    alerts = list(weaning_alerts(ranch, cut, animal_id))
    recognitions = {str(row.alert_id): row for row in WeaningAlertAcknowledgement.objects.filter(
        recipient=actor, ranch=ranch, alert_id__in=[item['id'] for item in alerts],
    )}
    for alert in alerts:
        recognition = recognitions.get(alert['id'])
        if recognition is None:
            yield alert
        elif not recognition.silenced:
            yield recognition_data(alert, recognition)


class WeaningAlertAcknowledgementInput(StrictSerializer):
    silenciar = serializers.BooleanField(required=False, default=False)


class WeaningAlertAcknowledgementView(DomainAPIView):
    @transaction.atomic
    def post(self, request, ranch_id, alert_id):
        values = self.input(WeaningAlertAcknowledgementInput)
        require_access(request.user, ranch_id, PermissionCode.ANIMAL_CAPTURE, section='INVENTORY')
        ranch = lock_ranch(ranch_id)
        require_access(request.user, ranch_id, PermissionCode.ANIMAL_CAPTURE, section='INVENTORY')
        alert = next((item for item in weaning_alerts(ranch, ranch_today(ranch)) if item['id'] == str(alert_id)), None)
        if alert is None:
            raise NotFound()
        row, _ = WeaningAlertAcknowledgement.objects.get_or_create(
            recipient=request.user, ranch=ranch, alert_id=alert_id, defaults={'silenced': values['silenciar']},
        )
        if values['silenciar'] and not row.silenced:
            row.silenced = True
            row.save(update_fields=['silenced'])
        return Response(recognition_data(alert, row))
