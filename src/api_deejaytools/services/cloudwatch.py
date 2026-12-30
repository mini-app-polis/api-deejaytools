"""The CloudWatch client the request-metrics middleware publishes through (CD-036).

The middleware lives in common-python-utils and takes no dependency on
boto3; it asks for a client on its first publish, from its flush thread,
never on a request. It records nothing outside production.
"""

from __future__ import annotations

from typing import Any

import boto3

from ..config import Settings
from .aws_credentials import aws_credentials


def client_factory(settings: Settings) -> Any:
    """A CloudWatch client for this API's region, publishing with this
    API's own key (``DEEJAYTOOLS_QUEUE_PRODUCER_*``).

    With no key configured, boto3's default credential chain applies.
    """
    return boto3.client(
        "cloudwatch", region_name=settings.AWS_REGION, **aws_credentials(settings)
    )
