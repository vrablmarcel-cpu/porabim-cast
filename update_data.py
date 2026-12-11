
import os
import json
import base64
import math
import requests

from datetime import datetime, date, time, timedelta, timezone
from zoneinfo import ZoneInfo
from pathlib import Path

from dateutil.easter import easter
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
from cryptography.hazmat.primitives.ciphers.aead import AESGCM


# ==========================================
# NASTAVITVE
# ==========================================

TOKEN = os.environ["MOJ_ELEKTRO_TOKEN"].strip()
PASSWORD = os.environ["CAST_PASSWORD"]

USAGE_POINT = "4-8092325"

API_URL = (
    "https://api.informatika.si/"
    "mojelektro/v1/meter-readings"
)

TZ = ZoneInfo("Europe/Ljubljana")
UTC = timezone.utc

OUTPUT = Path("data.enc.json")

LIMITS = {
    2026: [6.2, 11.6, 12.3, 12.3, 12.3],
    2027: [6.4, 7.7, 17.0, 17.0, 17.0],
}

# 15-minutna prevzeta energija

IMPORT_15 = (
    "32.0.2.4.1.2.12.0.0.0.0.0.0.0.0.3.72.0"
)

# 15-minutna moc odjema

POWER_15 = (
    "32.0.2.4.1.2.37.0.0.0.0.0.0.0.0.3.38.0"
)

# Kumulativno stanje prevzete energije

IMPORT_TOTAL = (
    "32.0.4.1.1.2.12.0.0.0.0.0.0.0.0.3.72.0"
)

# Kumulativno stanje oddane energije

EXPORT_TOTAL = (
    "32.0.4.1.19.2.12.0.0.0.0.0.0.0.0.3.72.0"
)


class MissingData(Exception):
    pass


# ==========================================
# MOJ ELEKTRO API
# ==========================================

def get_readings(start, end, registers):

    params = [
        ("usagePoint", USAGE_POINT),
        ("startTime", start.isoformat()),
        ("endTime", end.isoformat()),
    ]

    for register in registers:

        params.append(
            ("option", "ReadingType=" + register)
        )

    response = requests.get(
        API_URL,
        params=params,
        headers={
            "X-API-TOKEN": TOKEN,
            "Accept": "application/json",
        },
        timeout=60,
    )

    if response.status_code == 403:

        raise RuntimeError(
            "Moj Elektro HTTP 403: dostop zavrnjen."
        )

    if response.status_code == 401:

        raise RuntimeError(
            "Moj Elektro HTTP 401: neveljaven zeton."
        )

    if response.status_code != 200:

        raise RuntimeError(
            f"Moj Elektro HTTP {response.status_code}"
        )

    data = response.json()

    if "errors" in data:

        raise RuntimeError(
            "Napaka Moj Elektro API."
        )

    result = {
        register: {} for register in registers
    }

    for block in data.get("intervalBlocks", []):

        register = block.get("readingType")

        if register not in result:
            continue

        for reading in block.get(
            "intervalReadings", []
        ):

            try:

                stamp = datetime.fromisoformat(
                    reading["timestamp"].replace(
                        "Z", "+00:00"
                    )
                ).astimezone(UTC)

                value = float(reading["value"])

                if not math.isfinite(value):
                    continue

                if value < 0:
                    continue

                result[register][stamp] = value

            except (
                ValueError,
                TypeError,
                KeyError,
            ):
                continue

    return result


# ==========================================
# SLOVENSKI PRAZNIKI
# ==========================================

def is_holiday(day):

    fixed = {
        (1, 1),
        (1, 2),
        (2, 8),
        (4, 27),
        (5, 1),
        (5, 2),
        (6, 25),
        (8, 15),
        (10, 31),
        (11, 1),
        (12, 25),
        (12, 26),
    }

    if (day.month, day.day) in fixed:
        return True

    easter_day = easter(day.year)

    movable = {
        easter_day,
        easter_day + timedelta(days=1),
        easter_day + timedelta(days=49),
    }

    return day in movable


# ==========================================
# CASOVNI BLOKI
# ==========================================

def get_block(moment):

    local = moment.astimezone(TZ)

    day = local.date()
    hour = local.hour

    high_season = day.month in (
        11, 12, 1, 2
    )

    free_day = (
        day.weekday() >= 5
        or is_holiday(day)
    )

    # Urnik do 31.12.2026

    if day.year <= 2026:

        if (
            7 <= hour < 14
            or 16 <= hour < 20
        ):
            block = 1

        elif (
            6 <= hour < 7
            or 14 <= hour < 16
            or 20 <= hour < 22
        ):
            block = 2

        else:
            block = 3

        if not high_season:
            block += 1

        if free_day:
            block += 1

        return block

    # Urnik od 1.1.2027

    night = hour < 6 or hour >= 22

    peak = (
        6 <= hour < 12
        or 17 <= hour < 20
    )

    midday = 12 <= hour < 17

    if high_season and not free_day:

        if night:
            return 3

        if peak:
            return 1

        return 2

    if high_season and free_day:

        if night or midday:
            return 4

        return 3

    if not high_season and not free_day:

        if night:
            return 5

        if midday:
            return 4

        return 3

    if night or midday:
        return 5

    return 4


# ==========================================
# DATUMI IN INTERVALI
# ==========================================

def midnight(day):

    return datetime.combine(
        day,
        time.min,
        tzinfo=TZ,
    ).astimezone(UTC)


def expected_intervals(day):

    start = midnight(day)

    end = midnight(
        day + timedelta(days=1)
    )

    current = start + timedelta(minutes=15)

    intervals = []

    while current <= end:

        intervals.append(current)

        current += timedelta(minutes=15)

    return intervals


# ==========================================
# KUMULATIVNA STANJA
# ==========================================

def get_meter_state(day):

    readings = get_readings(
        day - timedelta(days=1),
        day,
        [IMPORT_TOTAL, EXPORT_TOTAL],
    )

    stamp = midnight(day)

    imported = readings[IMPORT_TOTAL].get(stamp)
    exported = readings[EXPORT_TOTAL].get(stamp)

    if imported is None or exported is None:

        raise MissingData(
            "Manjka stanje stevca."
        )

    return imported, exported


def balance(start_state, end_state):

    imported = end_state[0] - start_state[0]
    exported = end_state[1] - start_state[1]

    if imported < 0 or exported < 0:

        raise MissingData(
            "Mozna menjava ali ponastavitev stevca."
        )

    return round(exported - imported, 3)


# ==========================================
# DNEVNI PODATKI
# ==========================================

def calculate_day(day):

    next_day = day + timedelta(days=1)

    readings = get_readings(
        day,
        next_day,
        [IMPORT_15, POWER_15],
    )

    energy = readings[IMPORT_15]
    power = readings[POWER_15]

    intervals = expected_intervals(day)

    # Ne prikazujemo nepopolnih dni.

    if any(
        stamp not in energy
        or stamp not in power
        for stamp in intervals
    ):

        raise MissingData(
            "Dan se nima vseh 15-minutnih meritev."
        )

    limits = LIMITS.get(day.year)

    if limits is None:

        raise RuntimeError(
            "Dogovorjene moci za leto niso nastavljene."
        )

    blocks = []

    for limit in limits:

        blocks.append({
            "active": False,
            "limit_kw": limit,
            "peak_kw": None,
            "energy_kwh": None,
        })

    daily_energy = 0.0
    peak_power = 0.0

    for stamp in intervals:

        e = energy[stamp]
        p = power[stamp]

        # API podaja konec 15-minutnega intervala.
        # Blok dolocimo po zacetku intervala.

        interval_start = (
            stamp - timedelta(minutes=15)
        )

        block_number = get_block(
            interval_start
        )

        block = blocks[block_number - 1]

        block["active"] = True

        block["energy_kwh"] = (
            (block["energy_kwh"] or 0) + e
        )

        block["peak_kw"] = max(
            block["peak_kw"] or 0,
            p,
        )

        daily_energy += e

        peak_power = max(
            peak_power,
            p,
        )

    for block in blocks:

        if block["active"]:

            block["energy_kwh"] = round(
                block["energy_kwh"], 3
            )

            block["peak_kw"] = round(
                block["peak_kw"], 3
            )

    # Stanje ob koncu prikazanega dne

    end_state = get_meter_state(next_day)

    # Zacetek meseca

    month_start = date(
        day.year,
        day.month,
        1,
    )

    month_state = get_meter_state(
        month_start
    )

    # Zacetek koledarskega leta

    year_start = date(
        day.year,
        1,
        1,
    )

    year_state = get_meter_state(
        year_start
    )

    month_balance = balance(
        month_state,
        end_state,
    )

    year_balance = balance(
        year_state,
        end_state,
    )

    return {
        "date": day.isoformat(),
        "daily_kwh": round(daily_energy, 3),
        "peak_kw": round(peak_power, 3),
        "month_balance": month_balance,
        "year_balance": year_balance,
        "blocks": blocks,
    }


# ==========================================
# SIFRIRANJE AES-256-GCM
# ==========================================

def encode64(value):

    return base64.b64encode(
        value
    ).decode("ascii")


def encrypt_data(data):

    salt = os.urandom(16)
    iv = os.urandom(12)

    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(),
        length=32,
        salt=salt,
        iterations=600000,
    )

    key = kdf.derive(
        PASSWORD.encode("utf-8")
    )

    plaintext = json.dumps(
        data,
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")

    ciphertext = AESGCM(key).encrypt(
        iv,
        plaintext,
        None,
    )

    return {
        "salt": encode64(salt),
        "iv": encode64(iv),
        "ciphertext": encode64(ciphertext),
    }


# ==========================================
# PREVERJANJE OBSTOJECIH PODATKOV
# ==========================================

def read_existing():

    if not OUTPUT.exists():
        return None

    try:

        payload = json.loads(
            OUTPUT.read_text(
                encoding="utf-8"
            )
        )

        salt = base64.b64decode(
            payload["salt"]
        )

        iv = base64.b64decode(
            payload["iv"]
        )

        ciphertext = base64.b64decode(
            payload["ciphertext"]
        )

        kdf = PBKDF2HMAC(
            algorithm=hashes.SHA256(),
            length=32,
            salt=salt,
            iterations=600000,
        )

        key = kdf.derive(
            PASSWORD.encode("utf-8")
        )

        plaintext = AESGCM(key).decrypt(
            iv,
            ciphertext,
            None,
        )

        return json.loads(plaintext)

    except Exception:

        return None


# ==========================================
# GLAVNI PROGRAM
# ==========================================

def main():

    if not TOKEN:

        raise RuntimeError(
            "MOJ_ELEKTRO_TOKEN ni nastavljen."
        )

    if not PASSWORD:

        raise RuntimeError(
            "CAST_PASSWORD ni nastavljen."
        )

    today = datetime.now(TZ).date()

    yesterday = today - timedelta(days=1)

    existing = read_existing()

    print("Zacetek pridobivanja podatkov Moj Elektro.")

    # Preverimo vcerajsnji dan.
    # Ce meritve se niso objavljene,
    # ohranimo zadnje veljavne podatke.

    for offset in range(7):

        day = yesterday - timedelta(
            days=offset
        )

        if existing:

            old_date = date.fromisoformat(
                existing["date"]
            )

            if day < old_date:

                print(
                    "Ohranjeni zadnji veljavni podatki."
                )

                return

        print(
            f"Preverjanje meritev za {day.isoformat()}."
        )

        try:

            data = calculate_day(day)

        except MissingData:

            print(
                "Meritve za ta dan se niso popolne."
            )

            continue

        if existing == data:

            print(
                "Ni sprememb podatkov."
            )

            return

        encrypted = encrypt_data(data)

        temporary = OUTPUT.with_suffix(".tmp")

        temporary.write_text(
            json.dumps(encrypted),
            encoding="utf-8",
        )

        temporary.replace(OUTPUT)

        print(
            "Sifrirani podatki uspesno posodobljeni."
        )

        return

    if existing:

        print(
            "Nove popolne meritve se niso na voljo."
        )

        return

    raise RuntimeError(
        "Ni popolnih podatkov za zadnjih sedem dni."
    )


if __name__ == "__main__":
    main()
