from django.db import models, router, transaction
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.fields import Field

from .exceptions import VersionConflict


class VersionedModel(models.Model):
    version = models.PositiveBigIntegerField(default=1, editable=False)

    class Meta:
        abstract = True


class BaseVersionField(Field):
    def to_internal_value(self, data):
        if type(data) is not int:
            raise ValidationError('Se requiere un entero JSON.', code='invalid_format')
        if data < 1:
            raise ValidationError('Se requiere un entero positivo.', code='out_of_range')
        return data


def update_versioned(queryset, pk, *, base_version, changes, check_permissions=None):
    """Apply serializer-validated changes to an authorized, versioned queryset."""
    if type(base_version) is not int or base_version < 1:
        try:
            BaseVersionField().run_validation(base_version)
        except ValidationError as exc:
            raise ValidationError({'base_version': exc.detail}) from exc

    model = queryset.model
    for name in changes:
        field = model._meta.get_field(name)
        if name == 'version' or field.primary_key or not field.concrete or not field.editable or field.is_relation:
            raise ValueError(f'Field {name} is not editable by update_versioned')

    using = queryset._db or router.db_for_write(model)
    with transaction.atomic(using=using):
        try:
            record = queryset.using(using).select_for_update().get(pk=pk)
        except model.DoesNotExist as exc:
            raise NotFound() from exc

        if check_permissions is not None:
            check_permissions(record)
        if record.version != base_version:
            raise VersionConflict()

        changed_fields = [name for name, value in changes.items() if getattr(record, name) != value]
        if changed_fields:
            for name in changed_fields:
                setattr(record, name, changes[name])
            record.version += 1
            record.save(using=using, update_fields=[*changed_fields, 'version'])
        return record
