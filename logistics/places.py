"""City names and approximate coordinates for driver search."""

import json
import math
import re
from pathlib import Path

CITIES = [
    {"province": "آذربایجان شرقی", "name": "تبریز", "lat": 38.08, "lng": 46.2919},
    {"province": "آذربایجان غربی", "name": "ارومیه", "lat": 37.5527, "lng": 45.0761},
    {"province": "اردبیل", "name": "اردبیل", "lat": 38.2498, "lng": 48.2933},
    {"province": "اصفهان", "name": "اصفهان", "lat": 32.6539, "lng": 51.6660},
    {"province": "البرز", "name": "کرج", "lat": 35.8400, "lng": 50.9391},
    {"province": "ایلام", "name": "ایلام", "lat": 33.6374, "lng": 46.4227},
    {"province": "بوشهر", "name": "بوشهر", "lat": 28.9234, "lng": 50.8203},
    {"province": "تهران", "name": "تهران", "lat": 35.6892, "lng": 51.3890},
    {"province": "چهارمحال و بختیاری", "name": "شهرکرد", "lat": 32.3256, "lng": 50.8644},
    {"province": "خراسان جنوبی", "name": "بیرجند", "lat": 32.8663, "lng": 59.2211},
    {"province": "خراسان رضوی", "name": "مشهد", "lat": 36.2605, "lng": 59.6168},
    {"province": "خراسان شمالی", "name": "بجنورد", "lat": 37.4750, "lng": 57.3290},
    {"province": "خوزستان", "name": "اهواز", "lat": 31.3183, "lng": 48.6706},
    {"province": "زنجان", "name": "زنجان", "lat": 36.6736, "lng": 48.4787},
    {"province": "سمنان", "name": "سمنان", "lat": 35.5729, "lng": 53.3974},
    {"province": "سیستان و بلوچستان", "name": "زاهدان", "lat": 29.4963, "lng": 60.8629},
    {"province": "فارس", "name": "شیراز", "lat": 29.5918, "lng": 52.5837},
    {"province": "قزوین", "name": "قزوین", "lat": 36.2797, "lng": 50.0049},
    {"province": "قم", "name": "قم", "lat": 34.6416, "lng": 50.8746},
    {"province": "کردستان", "name": "سنندج", "lat": 35.3219, "lng": 46.9862},
    {"province": "کرمان", "name": "کرمان", "lat": 30.2839, "lng": 57.0834},
    {"province": "کرمانشاه", "name": "کرمانشاه", "lat": 34.3277, "lng": 47.0778},
    {"province": "کهگیلویه و بویراحمد", "name": "یاسوج", "lat": 30.6684, "lng": 51.5875},
    {"province": "گلستان", "name": "گرگان", "lat": 36.8456, "lng": 54.4393},
    {"province": "گیلان", "name": "رشت", "lat": 37.2808, "lng": 49.5832},
    {"province": "لرستان", "name": "خرم‌آباد", "lat": 33.4878, "lng": 48.3558},
    {"province": "مازندران", "name": "ساری", "lat": 36.5633, "lng": 53.0601},
    {"province": "مرکزی", "name": "اراک", "lat": 34.0954, "lng": 49.7013},
    {"province": "هرمزگان", "name": "بندرعباس", "lat": 27.1832, "lng": 56.2666},
    {"province": "همدان", "name": "همدان", "lat": 34.7983, "lng": 48.5148},
    {"province": "یزد", "name": "یزد", "lat": 31.8974, "lng": 54.3569},
    {"province": "خراسان رضوی", "name": "نیشابور", "lat": 36.2140, "lng": 58.7961},
    {"province": "تهران", "name": "ری", "lat": 35.4960, "lng": 51.4340},
    {"province": "خوزستان", "name": "آبادان", "lat": 30.3392, "lng": 48.3043},
]


def city_key(label):
    label = label.translate(str.maketrans("يك", "یک"))
    return re.sub(r"[\s\u200c]+", "", label)


# The old project combines the Iranian city list with GeoNames county centers.
# Additional coordinates are approximate. Keep current city-level points first.
with Path(__file__).with_name("iran_cities.json").open(encoding="utf-8") as file:
    reference_cities = json.load(file)
with Path(__file__).with_name("owner_cities.json").open(encoding="utf-8") as file:
    OWNER_CITIES = {city["id"]: city for city in json.load(file)}
known_cities = {(city["province"], city_key(city["name"])) for city in CITIES}
CITIES.extend(
    {"province": province, "name": name, "lat": lat, "lng": lng}
    for province, rows in reference_cities.items()
    for name, lat, lng in rows
    if (province, city_key(name)) not in known_cities
)
PROVINCE_CITIES = {}
CITY_INDEX = {}
CITY_PAIRS = {}
TEHRAN_ZONES = {
    "مرکز، شمال و بافت متراکم", "غرب و شمال غرب", "غرب مرکزی و جنوب غرب صنعتی",
    "شرق و شمال شرق", "جنوب و جنوب شرق",
}
for city in CITIES:
    PROVINCE_CITIES.setdefault(city["province"], []).append(city)
    CITY_INDEX.setdefault(city_key(city["name"]), city)
    CITY_PAIRS.setdefault((city_key(city["name"]), city_key(city["province"])), city)

# Match the Old Project driver's catalog spelling and keep the existing map coordinates.
DRIVER_CITIES = [
    {**CITY_PAIRS[(city_key(name), city_key(province))], "name": " ".join(name.replace("\u200c", "").split())}
    for province, rows in reference_cities.items()
    for name, _, _ in rows
]


def route_city_key(label, province_key):
    key = city_key(label)
    if (key, province_key) in CITY_PAIRS:
        return key
    # Some earlier shipments stored the field label together with the city name.
    return city_key(re.sub(r"^شهر[\s\u200c]+", "", label.strip(), count=1))


def haversine(lat1, lng1, lat2, lng2):
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlng = math.radians(lng2 - lng1)
    a = math.sin(dphi / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dlng / 2) ** 2
    return 12742 * math.asin(min(1, math.sqrt(a)))


def lookup(label, province_name="", city_id=None):
    text = (label or "").strip()
    if not text:
        return None
    if city_id:
        city = OWNER_CITIES.get(city_id)
        if city and city_key(city["name"]) == city_key(text) and city["province"] == province_name:
            return city
        return None
    if province_name:
        return CITY_PAIRS.get((city_key(text), city_key(province_name)))
    province = PROVINCE_CITIES.get(text.removeprefix("استان "))
    if province and text.startswith("استان "):
        return province[0]
    city = CITY_INDEX.get(city_key(text))
    if city:
        return city
    if province:
        return province[0]
    for part in re.split(r"[,،؛/()]", text):
        city = CITY_INDEX.get(city_key(part))
        if city:
            return city
    return None
