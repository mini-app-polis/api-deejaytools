"""The AWS key this API's boto3 clients use."""

from __future__ import annotations

from ..config import Settings


def aws_credentials(settings: Settings) -> dict[str, str]:
    """boto3 client arguments for this API's own key, or for the shared one
    while its own is unset. A pair counts only when both halves are set; with
    neither, boto3's default credential chain applies."""
    for key_id, secret in (
        (
            settings.DEEJAYTOOLS_QUEUE_PRODUCER_KEY_ID,
            settings.DEEJAYTOOLS_QUEUE_PRODUCER_SECRET,
        ),
        (
            settings.EVALUATION_QUEUE_PRODUCER_KEY_ID,
            settings.EVALUATION_QUEUE_PRODUCER_SECRET,
        ),
    ):
        if key_id and secret:
            return {"aws_access_key_id": key_id, "aws_secret_access_key": secret}
    return {}
