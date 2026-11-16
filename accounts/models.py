from django.contrib.auth.models import AbstractUser


class User(AbstractUser):
    """Base extensible; telefono, identidad y permisos se agregaran con RF-01/RF-04."""
