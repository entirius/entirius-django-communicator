# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Area permissions checked inside services: with django_access installed and its gate enforcing, the permission the
user holds; otherwise the caller decides its fallback (`enforced()` is False)."""

from django.apps import apps
from django.contrib.auth.models import AbstractBaseUser


def enforced() -> bool:
    if not apps.is_installed("django_access"):
        return False
    from django_access.services import gate

    return gate.mode() == gate.ENFORCE


def holds(user: AbstractBaseUser, permission: str) -> bool:
    """`<area>:<level>` held by the user (write implies read). Only meaningful while `enforced()`."""
    from django_access.services.permissions import has_permission

    return has_permission(user, permission)
