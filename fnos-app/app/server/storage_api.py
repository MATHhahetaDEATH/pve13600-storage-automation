"""Bounded request decoding for the simulation-only storage API."""

import json

from storage import StoragePath

STATUS_PATH = "/api/storage/status"
PREVIEW_PATH = "/api/storage/preview"
MAX_REQUEST_BYTES = 4096
MODE = "SIMULATION"


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON field.")
        result[key] = value
    return result


def preview_from_json(planner, body):
    try:
        request = json.loads(body.decode("utf-8"), object_pairs_hook=unique_object)
    except (ValueError, RecursionError) as exc:
        raise ValueError("Invalid preview JSON.") from exc
    if not isinstance(request, dict) or request.keys() != {
        "source", "destination", "required_bytes", "purpose"
    }:
        raise ValueError("Expected source, destination, required_bytes and purpose.")

    for key in ("source", "destination"):
        value = request[key]
        if not isinstance(value, dict) or value.keys() != {"storage_id", "relative_path"}:
            raise ValueError("Expected storage_id and relative_path for each location.")

    return {
        "mode": MODE,
        **planner.preview(
            StoragePath(**request["source"]), StoragePath(**request["destination"]),
            request["required_bytes"], request["purpose"],
        ),
    }
