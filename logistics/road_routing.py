import hashlib
import json
import math
from urllib.parse import quote
from urllib.request import urlopen

from django.conf import settings
from django.core.cache import cache


def road_route(origin, destination):
    if not settings.ROAD_ROUTING_URL:
        return None, None
    profile = quote(settings.ROAD_ROUTING_PROFILE, safe="")
    coordinates = ";".join(f"{lng:.6f},{lat:.6f}" for lat, lng in (origin, destination))
    url = f"{settings.ROAD_ROUTING_URL}/route/v1/{profile}/{coordinates}?overview=false&steps=false"
    key = "road-route:" + hashlib.sha256(url.encode()).hexdigest()
    cached = cache.get(key)
    if cached is not None:
        return cached
    try:
        with urlopen(url, timeout=2) as response:
            data = json.loads(response.read(65536))
        if data.get("code") != "Ok":
            raise ValueError("No matching road route")
        route = data["routes"][0]
        distance = float(route["distance"])
        duration = float(route["duration"])
        if not all(math.isfinite(value) and value >= 0 for value in (distance, duration)):
            raise ValueError("Invalid route distance or duration")
        result = round(distance / 1000, 1), round(duration / 60)
    except (OSError, TypeError, ValueError, KeyError, IndexError, AttributeError):
        result = (None, None)
    cache.set(key, result, timeout=120 if result[0] is None else 86400)
    return result
