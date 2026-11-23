from django.contrib.auth.backends import ModelBackend


class AccountStatusBackend(ModelBackend):
    """Apply the global account status at login and on Django session lookup."""

    def user_can_authenticate(self, user):
        return user.allows_protected_access
