"""Implementation of the `dapier livestreams` commands."""

from .. import api
from .shared import print_json

__all__ = ["livestreams_call"]


def livestreams_call(api_url, operation, body, debug=False):
    data = api.call(api_url, "POST", f"/api/agent/livestreams/{operation}", body, debug=debug)
    print_json(data)
    return 0
