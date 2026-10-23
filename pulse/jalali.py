"""Solar Hijri (Jalali) calendar conversions and the period boundaries built on them. Stdlib only.

Valid for the years this tool will ever see (the arithmetic is the standard jalaali-js algorithm).
"""
from datetime import datetime, timedelta

_BREAKS = [-61, 9, 38, 199, 426, 686, 756, 818, 1111, 1181, 1210, 1635, 2060, 2097, 2192, 2262, 2324, 2394, 2456, 3178]


def _div(a, b):
    return int(a / b)


def _jal_cal(jy):
    gy = jy + 621
    leap_j = -14
    jp = _BREAKS[0]
    jump = 0
    for jm in _BREAKS[1:]:
        jump = jm - jp
        if jy < jm:
            break
        leap_j += _div(jump, 33) * 8 + _div(jump % 33, 4)
        jp = jm
    n = jy - jp
    leap_j += _div(n, 33) * 8 + _div(n % 33 + 3, 4)
    if jump % 33 == 4 and jump - n == 4:
        leap_j += 1
    leap_g = _div(gy, 4) - _div((_div(gy, 100) + 1) * 3, 4) - 150
    march = 20 + leap_j - leap_g
    if jump - n < 6:
        n = n - jump + _div(jump + 4, 33) * 33
    leap = (((n + 1) % 33) - 1) % 4
    if leap == -1:
        leap = 4
    return leap, gy, march


def _g2d(gy, gm, gd):
    d = _div((gy + _div(gm - 8, 6) + 100100) * 1461, 4) + _div(153 * ((gm + 9) % 12) + 2, 5) + gd - 34840408
    return d - _div(_div(gy + 100100 + _div(gm - 8, 6), 100) * 3, 4) + 752


def _d2g(jdn):
    j = 4 * jdn + 139361631
    j = j + _div(_div(4 * jdn + 183187720, 146097) * 3, 4) * 4 - 3908
    i = _div(j % 1461, 4) * 5 + 308
    gd = _div(i % 153, 5) + 1
    gm = _div(i, 153) % 12 + 1
    gy = _div(j, 1461) - 100100 + _div(8 - gm, 6)
    return gy, gm, gd


def _j2d(jy, jm, jd):
    _, gy, march = _jal_cal(jy)
    return _g2d(gy, 3, march) + (jm - 1) * 31 - _div(jm, 7) * (jm - 7) + jd - 1


def _d2j(jdn):
    gy = _d2g(jdn)[0]
    jy = gy - 621
    leap, _, march = _jal_cal(jy)
    jdn1f = _g2d(gy, 3, march)
    k = jdn - jdn1f
    if k >= 0:
        if k <= 185:
            return jy, 1 + _div(k, 31), k % 31 + 1
        k -= 186
    else:
        jy -= 1
        k += 179
        if leap == 1:
            k += 1
    return jy, 7 + _div(k, 30), k % 30 + 1


def g2j(gy, gm, gd):
    return _d2j(_g2d(gy, gm, gd))


def j2g(jy, jm, jd):
    return _d2g(_j2d(jy, jm, jd))


def month_days(jy, jm):
    if jm <= 6:
        return 31
    if jm <= 11:
        return 30
    return 30 if _jal_cal(jy)[0] == 0 else 29


def jdate(jy, jm, jd):
    """Local midnight at the start of that Jalali day."""
    return datetime(*j2g(jy, jm, jd))


def parse_jdate(s):
    """'1405-07-14', '1405/7/14' or the same in Persian digits -> (jy, jm, jd)."""
    s = str(s).strip().translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789"))
    parts = [p for p in s.replace("/", "-").split("-") if p]
    if len(parts) != 3:
        raise ValueError(f"not a Jalali date: {s!r}")
    jy, jm, jd = (int(p) for p in parts)
    if not (1 <= jm <= 12 and 1 <= jd <= month_days(jy, jm)):
        raise ValueError(f"not a Jalali date: {s!r}")
    return jy, jm, jd


def fmt_jdate(t):
    jy, jm, jd = g2j(t.year, t.month, t.day)
    return f"{jy:04d}-{jm:02d}-{jd:02d}"


def shamsi_week(now, weeks_ago=0):
    """[start, end) of the Saturday-to-Friday week containing `now`, shifted back `weeks_ago` weeks."""
    d = now.replace(hour=0, minute=0, second=0, microsecond=0)
    d -= timedelta(days=(d.weekday() - 5) % 7)  # Monday=0 ... Saturday=5
    d -= timedelta(days=7 * weeks_ago)
    return d, d + timedelta(days=7)


def shamsi_month(now, months_ago=0):
    """[start, end) of the Jalali month containing `now`, shifted back `months_ago` months."""
    jy, jm, _ = g2j(now.year, now.month, now.day)
    k = jy * 12 + (jm - 1) - months_ago
    jy, jm = divmod(k, 12)
    jm += 1
    ny, nm = (jy, jm + 1) if jm < 12 else (jy + 1, 1)
    return jdate(jy, jm, 1), jdate(ny, nm, 1)
